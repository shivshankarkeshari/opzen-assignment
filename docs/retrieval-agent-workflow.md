# Retrieval agent: detailed workflow, diagrams, and worked example

This guide explains the current implementation in [`backend/agent.py`](../backend/agent.py), from submitting a question to receiving a saved, cited answer. It also follows the supporting API, retrieval, section-reading, model, and database code.

The worked example uses invented policy text to illustrate execution. It is not a recorded model run or a statement about policies already loaded in your database. Actual tool choices and generated claims depend on the model and available evidence.

## 1. What the agent is responsible for

The agent answers a question using a fixed set of authorized document revisions. It can collect evidence over several steps, follow references between documents, ask for clarification, and return supported claims with citations and explicit gaps.

Its main stages are:

1. **Plan:** ask the model which allowed operation should run next.
2. **Act:** execute the selected operation in application code and save collected evidence.
3. **Repeat or clarify:** use what was found to choose another step, or pause for the user.
4. **Finish:** draft claims, check quotation accuracy, ask the model to verify support, and save the result.

The model proposes structured actions. Python code performs database queries, reads source artifacts, enforces scope, and saves state. The allowed actions are `search`, `outline`, `section`, `compare`, `finish`, and `clarify`; there is no arbitrary SQL, Python, shell, browser, or external-tool execution path in this agent.

The upload workflow must have already produced ready revisions, chunks, source mappings, embeddings, and canonical extraction artifacts. See the separate [upload workflow](upload-workflow.md).

## 2. Files involved and their responsibilities

| File | Responsibility in this workflow |
| --- | --- |
| [`ui/ask.py`](../ui/ask.py) | Collect the question, scope, and intent; poll progress; display claims, citations, gaps, and clarification controls |
| [`backend/agent_api.py`](../backend/agent_api.py) | Validate requests, resolve eligible revisions, save the source snapshot, queue agent jobs, return answers, and accept clarification replies |
| [`backend/worker.py`](../backend/worker.py) | Claim queue jobs, assign leases/fence tokens, and dispatch `job_type=agent` to `agent.process()` |
| [`backend/agent.py`](../backend/agent.py) | Run the checkpointed plan/act/clarify/finish graph and persist verified results |
| [`backend/retrieval.py`](../backend/retrieval.py) | Select authorized revisions, recheck access, run hybrid retrieval, and fuse rankings |
| [`backend/embeddings.py`](../backend/embeddings.py) | Encode search queries and identify embedding configuration compatibility |
| [`backend/sections.py`](../backend/sections.py) | Read canonical outlines/sections and compare extracted document content |
| [`backend/llm.py`](../backend/llm.py) | Call the configured Groq or OpenAI-compatible model and parse structured responses |
| [`backend/storage.py`](../backend/storage.py) | Save/load snapshots and evidence ledgers in MinIO with checksum verification |
| [`backend/db.py`](../backend/db.py) | Define workflow, job, result, dependency, document, and evidence tables |
| [`backend/telemetry.py`](../backend/telemetry.py) | Record run, graph-node, and model observations when Langfuse is configured |

## 3. End-to-end sequence diagram

```mermaid
sequenceDiagram
    actor User
    participant UI as Streamlit / API client
    participant API as agent_api.py
    participant DB as PostgreSQL app schema
    participant Objects as MinIO
    participant Worker as worker.py
    participant Agent as agent.py graph
    participant Retrieval as retrieval.py / sections.py
    participant LLM as llm.py adapter
    participant Checkpoints as PostgreSQL checkpoints

    User->>UI: Question + scope + intent
    UI->>API: POST /v1/answers + idempotency key
    API->>DB: Select ready, authorized, applicable revisions
    API->>Objects: Save runs/run_id/snapshot.json
    API->>DB: Insert Run + agent Job + AuditEvent
    API-->>UI: HTTP 202, run_id, queued

    Worker->>DB: Claim job, lease it, increment fence token
    Worker->>Agent: process(job, saver)
    Agent->>Objects: Load pinned source snapshot
    Agent->>Checkpoints: Load thread state or start new state

    loop Bounded evidence exploration
        Agent->>DB: Recheck lease, cancellation, source access
        Agent->>LLM: Plan one Action from question and ledger
        LLM-->>Agent: search / outline / section / compare / finish / clarify
        opt Evidence action selected
            Agent->>Retrieval: Execute scoped operation
            Retrieval->>DB: Retrieve verified chunks and source spans, when searching
            Retrieval->>Objects: Read canonical section map/content, when expanding
            Retrieval-->>Agent: Evidence and source context
            Agent->>Objects: Save updated evidence ledger
            Agent->>DB: Update run progress
        end
        Agent->>Checkpoints: Persist graph progress
    end

    opt Evidence and remaining budget allow generation
        Agent->>LLM: Generate Answer claims and exact quotes
        LLM-->>Agent: Candidate claims + gaps
        Agent->>Agent: Verify evidence IDs, quotes, paired sources
        Agent->>LLM: Verify candidate claims in original question context
        LLM-->>Agent: Supported claim indices + gaps
    end

    Agent->>DB: Recheck access and source freshness
    Agent->>DB: Insert Result + Dependency rows
    Agent->>DB: Complete job/run and clear lease expiry
    UI->>API: GET /v1/answers/run_id
    API->>DB: Recheck ownership, access, freshness
    API->>Objects: Load saved evidence ledger
    API-->>UI: Claims + citations + evidence + gaps + status
    UI-->>User: Render answer and exact sources
```

Clarification pauses this sequence before finalization. Its separate resume path is described below.

## 4. The exact LangGraph control flow

`Agent.graph()` registers four nodes. Search and section-reading are branches inside `act`, rather than individual LangGraph nodes.

```mermaid
flowchart TD
    Start([START]) --> Plan[plan]
    Plan --> Choice{action.tool}
    Choice -->|finish| Finish[finish]
    Choice -->|clarify| Clarify[clarify]
    Choice -->|search, outline, section, compare| Act[act]
    Act --> Stop{stop_reason is no_progress or deadline?}
    Stop -->|Yes| Finish
    Stop -->|No| Plan
    Clarify --> Pause[Checkpoint interrupt: wait for user]
    Pause --> Resume[Resume same thread with reply]
    Resume --> Plan
    Finish --> End([END])
```

Additional control flow lives in `process()`: model/deadline exceptions can trigger a fallback call to `finish()`, access loss can cancel execution, and a lost lease prevents the old worker from finalizing the job.

## 5. Worked example: a question requiring two documents

Assume the user has read access to two ready, approved revisions, effective on 28 November 2026:

| Example revision | Example section | Invented source text |
| --- | --- | --- |
| `V_POLICY`: Customer Records Policy, revision 2 | Retention and disposal | “Retain closed customer records for seven years after account closure. Apply the legal-hold procedure before disposal.” |
| `V_HOLD`: Legal Hold Procedure, revision 1 | Active holds | “Do not destroy records under an active legal hold. Resume normal disposal only after the hold is released.” |

The user asks:

> How long must we retain closed customer records, and can we delete them after seven years if a legal hold is active?

The first document gives the baseline period and points to a second procedure. The second document supplies the exception needed to answer the deletion question.

An illustrative successful execution is:

```mermaid
flowchart LR
    Q[Question: retention period and active legal hold] --> P1[Plan 1: search retention rule]
    P1 --> A1[Act 1: retrieve policy and expand its section]
    A1 --> E1[Ledger: seven-year rule plus reference to legal-hold procedure]
    E1 --> P2[Plan 2: search active legal-hold restrictions]
    P2 --> A2[Act 2: retrieve procedure and expand its section]
    A2 --> E2[Ledger: policy plus active-hold restriction]
    E2 --> P3[Plan 3: finish, sufficient=true]
    P3 --> Draft[Draft two cited claims]
    Draft --> Quotes[Check evidence IDs and quoted text]
    Quotes --> Verify[Semantic support check]
    Verify --> Save[Save answer and source dependencies]
```

This path uses **three planning iterations**, **two evidence actions**, and normally **five structured model calls**: three `Action` responses, one `Answer`, and one `Verdict`. A planning decision to finish counts as an iteration even though it does not execute an evidence tool.

## 6. Step 1: Submit the question

**Entry point:** `submit_answer()` registered in `backend/agent_api.py`.

An example request body for a reproducible business date is:

```json
{
  "query": "How long must we retain closed customer records, and can we delete them after seven years if a legal hold is active?",
  "intent": "investigate",
  "scope": "effective_on",
  "effective_on": "2026-11-28",
  "document_ids": [],
  "version_ids": [],
  "document_types": [],
  "departments": [],
  "limit": 8
}
```

Send it to `POST /v1/answers` with a configured `X-API-Key` and an `Idempotency-Key` header. Empty document/type/department filters allow the eligible set within the user's access boundary. Supplying IDs or filters narrows that set.

The API:

1. Requires the answer-generation LLM to be configured.
2. Validates the question and scope through `AnswerRequest`, which extends `SearchRequest`.
3. Builds `operation_key = agent:<actor>:<idempotency key>`.
4. Hashes the complete serialized request.
5. Reuses an existing accessible operation with the same input, or rejects changed input under the same key with `409`.

`intent` can be `answer`, `investigate`, `compare`, or `conflicts`. These intents use the same agent graph; intent informs planning and output. `compare` also requires exactly two explicitly selected ready revisions at submission.

`limit=8` is a request field, but internal agent search actions explicitly use `limit=4`. It does not make each agent search return eight chunks.

## 7. Step 2: Resolve and pin the authorized source revisions

**Functions:** `eligible()` and `authorize_snapshot()` in `backend/retrieval.py`.

Before queuing work, `eligible()` selects revisions using live database rows:

| Check | Required behavior |
| --- | --- |
| Document lifecycle | `Document.state=active` |
| Revision readiness | `Version.status=ready` and `published_at` is set |
| Permission | An unrevoked `read` grant exists for the actor |
| Scope filters | Respect requested document IDs, types, and departments |
| `current` scope | Approved and effective today in `Asia/Kolkata`; choose highest applicable revision number per document |
| `effective_on` scope | Approved and effective on the supplied date; choose highest applicable revision number per document |
| `selected_versions` scope | Use the explicit revision IDs in caller order; skip approval/date filtering while retaining readiness/access checks |

The effective start is inclusive and the end is exclusive. An unset effective start does not satisfy the ordinary date filter. A current/effective scope resolves to at most 100 revisions; explicit selection allows at most 10 IDs through the request schema.

The API rejects an empty eligible set with `422`. Missing or inaccessible explicitly requested revisions return `404`.

For the example, assume the resolved set contains `V_POLICY` and `V_HOLD`. The API saves full revision snapshot data to:

```text
runs/<run_id>/snapshot.json
```

This pins the revision set used for collection. A later publication does not silently replace a revision halfway through the run. Access is still rechecked; a stored snapshot does not preserve permission after revocation.

`authorize_snapshot()` checks that every pinned revision remains ready, its document remains active, and the actor retains read access. Although ACL revision values are captured with the snapshot, this function authorizes against current permission rows rather than requiring the saved ACL counter to match.

## 8. Step 3: Create the queued run, job, and audit record

**Function:** `submit_answer()` in `backend/agent_api.py`.

After saving the snapshot, the API commits these rows:

| Table | Insert | Important fields |
| --- | --- | --- |
| `app.workflow_runs` | One agent run | `workflow_type=agent`, `graph_version=evidence-agent-v1`, `owner_subject=<actor>`, `status=queued`, generated `run_id` and checkpoint `thread_id` |
| `app.jobs` | One queue job | `job_type=agent`, `run_id`, operation key, request hash, `status=queued`, empty initial payload |
| `app.audit_events` | Submission event | `action=answer_submitted`, `decision=queued`, `correlation_id=<run_id>` |

`Run.input_json` stores the original question, intent, search scope, snapshot reference, optional parent run ID, and prior context. `Run.config_snapshot` captures exploration, timeout, context, and LLM settings.

An agent run can cover multiple documents, so this creation path leaves its single `document_id` column unset.

The response is asynchronous:

```json
{
  "run_id": "<generated UUID>",
  "status": "queued"
}
```

There is no answer yet. A ready source document and a queued answer run are different things.

## 9. Step 4: Claim the job and start or resume execution

**Functions:** `worker.claim()`, `worker.process()`, `agent.process()`, `Agent.__init__()`.

The shared worker locks an eligible job using `FOR UPDATE SKIP LOCKED`, sets its status to `leased`, assigns a worker, increments `attempt_count` and `fence_token`, and sets a lease expiry. `worker.process()` delegates agent jobs to `agent.process()`.

The agent processor:

1. Starts a heartbeat that renews the matching leased job every 15 seconds.
2. Loads the run's actor, checkpoint thread ID, input, and captured configuration.
3. Loads the revision snapshot from MinIO into `self.versions`.
4. Initializes an in-memory section-map cache, `self.maps`.
5. Sets the exploration ceiling to the minimum of 5, the run's saved maximum, and the current configured maximum.
6. Builds the graph with `PostgresSaver` and checks for saved thread state.

A fresh graph starts with:

```json
{
  "iteration": 0,
  "started_at": "<UTC timestamp>",
  "seen": [],
  "events": []
}
```

Checkpoint recovery invokes the existing thread state. A clarification resume uses `Command(resume=<reply>)` if a saved interrupted step is pending.

Application metadata/state lives in the `app` schema, graph checkpoints live in the `checkpoints` schema, and evidence payloads live in MinIO. The graph recursion limit is `4 * max_iterations + 10`; the separate planning counter supplies the exploration ceiling.

## 10. State carried through the graph

**Definition:** `State` in `backend/agent.py`.

| State key | Meaning | Why it is needed |
| --- | --- | --- |
| `iteration` | Number of completed model planning decisions | Enforces the exploration limit, including finish/clarify decisions |
| `action` | Latest structured planner output | Tells the graph and `act()` what to do |
| `ledger_ref` | MinIO reference to the saved evidence ledger | Makes collected evidence recoverable without placing its full body in every graph-state update |
| `seen` | Fingerprints of previously executed action arguments | Stops identical repeated operations |
| `stop_reason` | Collection or fallback outcome | Explains why exploration ended |
| `missing_facts` | Latest planner-provided concrete gaps | Carries unresolved needs into final generation |
| `clarification` | User's resumed clarification text | Helps subsequent planning resolve ambiguity |
| `result_id` | Saved result identifier | Links graph completion to the database result |
| `model_calls` | Successful structured-call count carried in state | Supports the model-call budget check |
| `started_at` | Timestamp used for elapsed-time checks | Enforces the run's time allowance |
| `events` | Collection records with iteration, tool, and new-item count | Explains the exploration path to the UI |

`missing_facts` is replaced by the latest plan rather than automatically accumulating every earlier plan's list. Ledger warnings and final generation/verifier gaps are combined later.

## 11. Step 5: Guard access and budgets before continuing

**Functions:** `Agent.guard()`, `Agent.check()`, `Agent.model()`.

`guard()` locks the job and verifies:

- It is still `leased` with this worker's fence token.
- Cancellation has not been requested.
- Every pinned revision is still authorized through `authorize_snapshot()`.

`check()` runs that guard, then compares elapsed time with the captured timeout. `model()` also checks the model-call count and ensures the active LLM model/provider/reasoning setting still matches the run's captured values.

| Limit | Current implementation |
| --- | --- |
| Exploration decisions | At most 5; can be configured lower |
| Agent time allowance | Python default 180 seconds |
| Per-model-call timeout | Minimum of the saved call timeout and remaining agent time, with a one-second lower bound |
| Structured-call guard | Refuse a call when the carried `model_calls` value is already at least 12 |
| Evidence text budget | Python default 36,000 characters across ledger evidence text |
| Search hits per agent action | At most 4 fused chunk hits, possibly fewer after source validation |
| Outline entries saved per action | First 100 entries |
| Draft claims inspected | First 20 claims from the generated answer |

The character budget applies to evidence item text, not the entire serialized prompt, and is not a token limit. Metadata, outlines, prior context, and other prompt fields add overhead. These checks bound work at stage/call boundaries; they do not instantly terminate every operation at the exact deadline.

The normal five-plan path needs at most seven successful structured calls if it also drafts and verifies an answer. The 12-call guard is an additional limit, not the number of calls every run makes.

## 12. Step 6: Plan one operation

**Function:** `Agent.plan()`.

The planner first checks access/time and the iteration ceiling. If time has expired, it requests finish with `stop_reason=deadline`. If the iteration count has reached the ceiling, it requests finish with `stop_reason=max_iterations`. Those checks do not make another planning model call.

Otherwise it marks the run `running`, updates progress to `Planning evidence collection`, and calls the model with:

- Original question and intent.
- Metadata for the pinned revisions.
- Evidence collected so far and any outlines/comparison context.
- User clarification, if present.
- Authorized prior-answer context for follow-ups.
- Previous operation fingerprints and remaining iterations.

The model must return a strict `Action` object. For the first step of the example:

```json
{
  "tool": "search",
  "query": "closed customer records retention account closure legal hold",
  "version_id": "",
  "section_id": "",
  "missing_facts": ["Need the retention period and the active legal-hold exception"],
  "sufficient": false,
  "question": ""
}
```

All `Action` fields are required by the schema, including unused strings. The prompt directs the model to leave unused strings empty. Tool/version/section relationships are checked by subsequent code rather than all being expressed as schema constraints.

After a successful plan, `iteration` increments, the action and missing facts are saved in graph state, and `model_calls` increments. `stop_reason` is `sufficient` only for a finish action with `sufficient=true`; otherwise the initial plan outcome is `insufficient`.

### How structured model calls work

`llm.structured()` sends a JSON-schema response request to the configured provider and validates the returned JSON with the corresponding Pydantic model: `Action`, `Answer`, or `Verdict`. Extra fields are forbidden by the agent's base schema.

Every agent model call includes `RULES`, which treats document text, metadata, prior answers, and tool output as untrusted evidence and directs the model to preserve scope, exceptions, and uncertainty.

`prompt_payload()` compacts the evidence ledger before model calls. It preserves text, revision/section identity, coverage, and a document metadata map while omitting each evidence item's full source-locator payload. Full provenance remains in the saved ledger for citations and the UI.

## 13. Step 7: Execute the chosen evidence action

**Function:** `Agent.act()`.

Before running a tool, `act()` checks access/time and fingerprints the `tool`, `query`, `version_id`, and `section_id` fields. If that exact fingerprint is already in `seen`, it returns `stop_reason=no_progress`, and the graph proceeds to finish.

This is a repeated-operation check. A new operation that adds zero evidence still records an event and can return to planning; zero `new_items` alone does not stop the run.

| Tool | What Python executes | Output used by later planning |
| --- | --- | --- |
| `search` | Hybrid search within pinned revisions, optionally narrowed to one pinned version; expand matching source sections | Canonical evidence items and section context |
| `outline` | Load an allowed revision's canonical section map and save its first 100 outline entries | Section titles, hierarchy, exact IDs, and boundary flags |
| `section` | Read the requested section and optionally its parent's direct introductory items | Canonical evidence items with provenance and coverage |
| `compare` | Load roots from exactly two scoped revisions and run a deterministic canonical text diff | Evidence from both revisions plus comparison metadata |

`section_map()` rejects revisions outside the pinned set and caches maps already loaded in this agent instance. Section IDs come from canonical outlines, such as `batch-0:#/texts/4`; the planner should use exact returned IDs.

Tool argument/scope `ValueError`s and non-access `HTTPException`s add a `tool_arguments_or_scope_unavailable` ledger warning. Access failures with HTTP `401`, `403`, or `404` are re-raised so the processor can cancel rather than reveal inaccessible source details.

After a handled action, the run's progress becomes `Collected evidence`, the ledger is saved, the fingerprint is appended to `seen`, and an event records `iteration`, `tool`, and `new_items`. The graph then returns to planning.

## 14. Inside the search action: hybrid retrieval in detail

**Functions:** `Agent.act()`, `search()`, `fuse()`, and `embeddings.encode()`.

```mermaid
flowchart TD
    Query[Planner search query] --> Scope[Pinned revisions, optionally one chosen revision]
    Scope --> Access[Recheck source access]
    Access --> Profile[Keep revisions compatible with active embedding profile]
    Profile --> Encode[Encode query with local Hugging Face model]
    Encode --> Corpus[Materialize authorized verified compatible chunk corpus]
    Corpus --> Dense[Cosine distance: first 40]
    Corpus --> Lexical[English full-text rank: first 40]
    Dense --> Fusion[Reciprocal rank fusion]
    Lexical --> Fusion
    Fusion --> Top[Take first 4 fused chunk candidates]
    Top --> Sources[Require verified source mappings]
    Sources --> Expand[Map source items to canonical sections]
    Expand --> Ledger[Add sections and parent introductions to ledger]
```

### 14.1 Keep the search inside the pinned scope

The agent builds an internal `SearchRequest` with `scope=selected_versions` and `limit=4`, then passes its already pinned `chosen` revision list to `search()`.

The internal request populates at most 10 version IDs to satisfy request validation, but the explicitly passed pinned list can contain up to 100 versions. `search()` uses that passed list. This is why a current-scope agent run can search more than the public explicit-selection limit of 10 revisions.

### 14.2 Require compatible query and document vectors

`search()` uses the active embedding profile. It currently requires the local Hugging Face backend, even though ingestion has an OpenAI-compatible embedding adapter as well.

Revisions whose saved processing configuration has a different embedding signature are excluded from the compatible retrieval set. The signature includes backend, model, revision, dimensions, endpoint, and tokenizer. The query is encoded with the active model, using its query prefix.

The query encoder uses a bounded semaphore with a five-second acquisition timeout. Invalid dimensions, non-finite vector values, or an all-zero query vector are rejected.

The run pins LLM settings and source revisions; this retrieval path consults the active embedding profile. Changing that profile can make previously indexed revisions incompatible until reprocessed.

### 14.3 Search the same filtered corpus in both branches

Within a read-only repeatable-read transaction, retrieval rechecks access, sets a ten-second SQL statement timeout, and materializes eligible chunks. Filters require:

- A compatible pinned revision ID.
- `Chunk.quality_state=verified`.
- An embedding configuration hash matching the active profile.
- Stored and actual vector dimensions matching the query vector.

Both dense and lexical ranking use this embedding-backed corpus. The lexical branch is therefore not an independent fallback for chunks without compatible embeddings.

The dense branch orders by cosine distance and takes 40 candidates. The lexical branch uses `websearch_to_tsquery('english', query)` and `ts_rank_cd`, taking up to 40 matching candidates.

### 14.4 Fuse rankings rather than treating scores as confidence

For each chunk, `fuse()` adds:

```text
RRF score = sum of 1 / (60 + rank_in_branch)
```

A chunk ranked first in both branches receives `1/61 + 1/61`. A chunk found in only one branch gets that branch's contribution. Ties use chunk ID for stable ordering.

The agent takes the first four fused candidates. Retrieval then loads their source spans and drops hits with missing or unverified mappings; it does not refill all such dropped slots. There is no separate learned reranker in this path.

The raw retrieval response includes scores, sources, document metadata, and warnings. The current agent action consumes `items` and does not copy `search()`'s top-level warnings into its ledger; the directly exposed `/v1/search` response does return those warnings.

## 15. Step 8: Expand hits into canonical evidence

**Functions:** `Agent.add_section()`, `sections.load_map()`, and `sections.fetch()`.

A retrieved chunk is a pointer to useful content. The agent follows the hit's `source_item_ref` entries into the revision's canonical section map, identifies the containing section, and loads section items instead of relying only on the chunk excerpt.

`add_section()`:

1. Calculates the remaining shared evidence-text character budget.
2. Fetches ordered canonical items for the section, including descendant content listed in that section.
3. Adds direct parent-section items when `include_parent=true`, preserving introductory conditions that may qualify a child subsection.
4. Creates a stable evidence ID from the revision ID and canonical item ID:

   ```text
   evidence_id = "e" + SHA-256(version_id + item_id)[:20]
   ```

5. Skips items already present in the ledger and items that do not fit the remaining budget.
6. Stores text, source locations, document/revision metadata, section identity/title, and coverage.
7. Records ordered evidence IDs and coverage under `section_context`.

An evidence ID identifies a canonical document item in a revision. It is not a chunk ID, and one expanded hit can add several evidence items.

Coverage can be `complete`, `batch_bounded`, or `budget_limited`. Batch-separated extraction does not automatically prove whole-document completeness. Exhausted character capacity adds `context_budget_limited`; non-complete section coverage also adds warnings. The ledger's section context can flag incomplete collection even when individual retained items came from a section fetched as complete.

For the example's first action, the policy section contributes the seven-year rule and its legal-hold reference. The next plan can use that reference to search the procedure. Source locators stay attached to each item for later page/anchor navigation.

## 16. Step 9: Save the ledger and plan the second hop

**Functions:** `ledger()`, `save_ledger()`, and `plan()`.

The ledger is a JSON object with evidence, outlines, warnings, and any added section/comparison context. A simplified example after the first hop is:

```json
{
  "evidence": {
    "e11111111111111111111": {
      "text": "Retain closed customer records for seven years after account closure. Apply the legal-hold procedure before disposal.",
      "version_id": "V_POLICY",
      "document_id": "D_POLICY",
      "title": "Customer Records Policy",
      "section_id": "batch-0:#/texts/4",
      "section_title": "Retention and disposal",
      "coverage": "complete",
      "sources": [{"page_number": 2, "source_item_ref": "batch-0:#/texts/5"}]
    }
  },
  "outlines": {},
  "warnings": []
}
```

This illustration omits document metadata, full source locators, and section context. The IDs/page references are invented for the walkthrough; real evidence IDs are content-independent hashes of revision/item identity.

`save_ledger()` hashes the serialized ledger and writes it to:

```text
runs/<run_id>/evidence/<iteration>-<ledger SHA-256>.json
```

Graph state stores the returned reference, not the full ledger. On the next plan, `ledger()` reloads it with checksum verification.

For the example, the second plan may search `active legal hold destruction release` within `V_HOLD`, or across the entire allowed set. It cannot add an inaccessible procedure to the scope just because the policy names it. If no authorized source supplies the exception, the answer must expose that gap.

After the second action, assume the ledger includes:

```text
e111... -> Seven-year retention rule and legal-hold reference from V_POLICY
e222... -> Active-hold destruction restriction from V_HOLD
```

The third plan can now choose `finish` with `sufficient=true` and an empty `missing_facts` list.

## 17. Step 10: Draft claims and validate exact citations

**Function:** `Agent.finish()`.

First, `finish()` checks current ownership/access and looks for a `Result` already saved for this run. If found, it returns that result ID instead of inserting another result during normal recovery.

It initializes gaps from the latest missing facts and ledger warnings. If evidence exists, time remains, and the stop reason is not a model-failure category, it asks the model for an `Answer` containing atomic claims and gaps.

`answer_context()` supplies the original question, intent, search scope, resolved business date, prior context, and source-revision metadata to both the drafting model and the later verifier. This matters for follow-up questions and for distinguishing a policy's effective date from an event date mentioned in the question.

For the example, two candidate claims might be:

1. Closed customer records must be retained for seven years after account closure.
2. Reaching seven years does not permit destruction while a legal hold is active; normal disposal resumes only after release of the hold.

Each claim must include citations with an evidence ID and a quotation. Python inspects the first 20 generated claims and keeps a candidate only if:

- It has at least one citation.
- Every evidence ID exists in the ledger.
- Every quote is nonempty.
- Every quote occurs within that evidence item's text after whitespace normalization.
- A claim of kind `change` or `conflict` cites at least two distinct revision IDs.

`normalized()` collapses whitespace; it does not make matching case-insensitive or accept paraphrased quotations. The model is asked for exact verbatim quotes, and code permits whitespace differences when checking them.

For a `change` or `conflict`, two citations to different items from one revision do not satisfy the two-revision requirement. For `answer`, cross-document support is encouraged by the prompt but not enforced by that particular two-revision condition.

Candidates failing these checks are removed and a gap explains why. Quote matching proves the cited words are present; it does not by itself prove they support the claim.

## 18. Step 11: Semantically verify candidate claims

**Function:** the `Verdict` call inside `finish()`.

If valid candidates and time remain, the agent makes another structured model call. It supplies the original question/context, candidate claims, and compacted evidence ledger, asking which claims the cited sources actually support.

An illustrative verdict for the two example claims is:

```json
{
  "supported_claims": [0, 1],
  "gaps": []
}
```

These are zero-based indices into the filtered candidate list. Python retains candidates whose indices appear in `supported_claims` and appends verifier gaps. Rejected candidates add an unsupported-claims gap.

For conflict questions, the verifier is asked to consider overlapping dates/scope, conditions, exceptions, and genuine incompatibility. Different numbers or similar titles alone are insufficient. For comparisons, drafting must pair sources and avoid claiming deletion without adequate opposite-side coverage.

This is a second call through the **same configured model adapter**, not a separately guaranteed independent judge or a deterministic proof system. The result labels validation as `exact quotes plus fallible LLM semantic support check`.

Drafting gaps, verifier gaps, collection warnings, non-sufficient stop reasons, and source-drift gaps are combined. If no claims survive, the result includes `Insufficient supported evidence to answer`.

## 19. Step 12: Check freshness and persist the result

**Function:** final transaction in `Agent.finish()`.

Before saving, the agent guards access again and resolves the original search scope against the current catalog. It compares that revision-ID set with the pinned snapshot.

- Same set: save `freshness_state=current`.
- Different set: save `freshness_state=stale` and add `Applicable source revisions changed during this run`.
- Lost access to pinned sources: the guard fails rather than exposing their saved evidence.

Within the transaction it inserts:

| Table | New rows | Important fields |
| --- | --- | --- |
| `app.results` | One result for the run | `result_kind=<intent>`, `freshness_state`, and structured `body` |
| `app.result_dependencies` | One row per distinct evidence ID cited by retained claims | Result ID, document ID, version ID, `claim_key=<evidence ID>`, `dependency_role=supporting` |

Dependencies currently leave optional `chunk_id` unset because the cited ledger entries are canonical items. `claim_key` contains the evidence ID, not a numeric claim index. One evidence item reused across multiple claims creates one dependency in this loop.

`Result.body` stores claims, deduplicated gaps, the ledger reference, exploration counts/events, stop reason, validation description, and answer status. For conflict intent, it initializes `review_state=candidate`.

`Run.progress` becomes `Answer ready` if claims exist or `No supported answer` otherwise, and includes the result ID and iteration counts.

An abbreviated example response body after polling is:

```json
{
  "status": "completed",
  "result": {
    "freshness_state": "current",
    "status": "supported",
    "answer_status": "supported",
    "iterations": 3,
    "max_iterations": 5,
    "stop_reason": "sufficient",
    "claims": [
      {
        "text": "Closed customer records must be retained for seven years after account closure.",
        "kind": "answer",
        "citations": [
          {
            "evidence_id": "e11111111111111111111",
            "quote": "Retain closed customer records for seven years after account closure."
          }
        ]
      },
      {
        "text": "Records under an active legal hold cannot be destroyed; normal disposal resumes only after the hold is released.",
        "kind": "answer",
        "citations": [
          {
            "evidence_id": "e22222222222222222222",
            "quote": "Do not destroy records under an active legal hold. Resume normal disposal only after the hold is released."
          }
        ]
      }
    ],
    "gaps": [],
    "events": [
      {"iteration": 1, "tool": "search", "new_items": 1},
      {"iteration": 2, "tool": "search", "new_items": 1}
    ]
  }
}
```

This is a simplified illustrative response. Real responses also contain IDs, timestamps, validation metadata, the evidence reference, and the complete `result.evidence` mapping. Expansion may add more than one item per action, so the example's `new_items=1` values are assumptions.

## 20. Step 13: Complete the job and return the answer

**Functions:** `agent.process()`, `GET /v1/answers/{run_id}`, and `ui.ask.answer_view()`.

After graph execution, the processor stops its heartbeat, locks the job, and checks the fence token and leased state again. A committed result is treated as completion even if a checkpoint/network failure occurred immediately after it was saved.

On success:

```text
jobs.status       = completed
jobs.error_code   = NULL
jobs.lease_until  = NULL
jobs.payload      = payload without a consumed resume reply
workflow_runs.status      = completed
workflow_runs.finished_at = now
```

The UI polls the answer endpoint every three seconds. That endpoint checks run ownership, reauthorizes the entire pinned snapshot, rechecks applicable-revision freshness, and loads the saved ledger. It returns checked claims and the canonical evidence mapping used by the citations.

The UI displays each claim, exact quotes, available page numbers or structural anchors, context coverage, gaps, and collection events. There is no single `final_answer` string; answer text lives in `result.claims[].text`.

Run completion and answer quality are separate:

| Field | Meaning |
| --- | --- |
| Top-level run `status=completed` | Processing finished and a result can be available |
| `result.status=supported` | Saved gap list is empty |
| `result.status=partial` | At least one gap/limit is recorded |
| `result.answer_status=supported` or `partial` | Claims exist, with their gap-dependent status |
| `result.answer_status=insufficient_evidence` | No claims survived and stop reason is not a model-failure category |
| `result.answer_status=model_error` | No claims and a `model_...` stop reason |
| `freshness_state=stale` | Catalog applicability changed or the result was invalidated |

An answer may be completed and partial, or completed with no supported claims. A `supported` label reports these checks' outcome; it does not certify exhaustive coverage of all possible sources.

## 21. Clarification: pause and resume the same investigation

**Functions:** `Agent.clarify()`, `agent.process()`, and the resume endpoint.

```mermaid
sequenceDiagram
    participant Planner
    participant Graph
    participant DB as Run / Job rows
    actor User
    participant API

    Planner->>Graph: Action(tool=clarify, question=...)
    Graph->>Graph: interrupt(question, iteration, max_iterations)
    Graph->>DB: Save waiting_for_input and interrupt details
    User->>API: POST /v1/runs/run_id/resume with interrupt_id and reply
    API->>DB: Lock job, check pending interrupt and current access
    API->>DB: Save payload.resume, queue job and run
    API-->>User: queued
    Graph->>DB: Worker reclaims job with a new fence token
    Graph->>Graph: Command(resume=reply) on same checkpoint thread
    Graph->>Graph: Store clarification and reset started_at
    Graph->>Planner: Continue planning with previous evidence and counts
```

`clarify()` uses LangGraph's durable `interrupt()`. The processor records the pending question, interrupt ID, and iteration data in run progress, sets job/run to `waiting_for_input`, clears the lease expiry, and leaves `finished_at` unset.

The resume endpoint requires the current interrupt ID and a nonempty reply. It rechecks ownership/source access and only accepts a job still waiting for input. Stale/duplicate resume attempts return `409`. Accepted resumes insert an `agent_resume` audit event.

On continuation, the reply is truncated to 2,000 characters, the same evidence and exploration/model-call counts remain, and `started_at` is reset. Thus clarification gives a fresh elapsed-time window, but it does not reset the exploration count. A clarification decision itself already consumed a planning iteration.

## 22. Compare and conflict requests

### Compare

The submission API requires `intent=compare`, `scope=selected_versions`, and exactly two ready revisions. Their supplied order is preserved, defining left and right sides.

When the planner chooses `compare`, the action adds each revision's root-section content without parent expansion, subject to the shared character budget. It then calls `sections.compare_maps()`:

- Normalize canonical item whitespace in reading order.
- Run `SequenceMatcher` over the item text sequences.
- Return insert/delete/replace operations with item IDs.
- Keep the first 40 changes and flag additional changes with `changes_limited`.
- Report whether all section boundaries are complete.

This is a deterministic text diff, not semantic clause alignment. The model interprets supported changes afterward. Full-document context is attempted through roots but can still be limited by extraction boundaries and character capacity. Final `change` claims must cite at least two revision IDs.

### Conflicts

There is no separate `conflict` action. The same search/outline/section/compare collection tools gather evidence; intent and final prompts guide conflict analysis.

Final `conflict` claims require two distinct revisions and semantic support for actual incompatibility under overlapping applicability. The saved report begins as a review candidate. The separate review endpoint records a human decision and rationale; it does not edit policy documents or establish authority between them.

## 23. Follow-up questions versus clarification

| Path | New run? | Input | Reused information |
| --- | --- | --- | --- |
| Clarification resume | No | Current interrupt ID and reply | Same thread, ledger, iteration count, and model-call count |
| Follow-up question | Yes | New answer request with `parent_run_id` | Parent question and up to five parent claims as context |
| Failed/cancelled run retry | No | Run retry endpoint | Existing checkpoint state; no fresh exploration budget |

For a follow-up, the API reauthorizes the parent snapshot, requires an existing parent result, and compares source scope/filter fields. Changing scope requires a new question without that parent relationship. The child resolves its eligible revisions again and collects evidence for itself.

Prior claims help resolve references such as “that amount” or “those records.” They are explicitly treated as untrusted context, not independent proof. The final verifier receives the child's original question and source scope to avoid rejecting a supported general rule because of an unrelated detail introduced from context.

## 24. Database and object-storage changes by stage

| Stage | Database reads | Database writes | MinIO / checkpoint changes |
| --- | --- | --- | --- |
| Submission | Document, Version, Permission, existing Job; optional parent Run/Result | Insert Run, agent Job, submission AuditEvent | Save `runs/<run_id>/snapshot.json` |
| Claim | Eligible Job | Update status, owner, lease, attempt count, fence token | None from claim |
| Initialize/recover | Run and job data | No required business-row write from initialization | Read snapshot; read saved graph checkpoint |
| Plan | Job/Run and live snapshot authorization rows | Update run status/progress | Load ledger; checkpoint returned state |
| Search action | Authorization rows, verified Chunk/Embedding/SourceSpan rows | Update run progress | Load section maps; save ledger; checkpoint state |
| Outline/section/compare action | Guard and authorization rows | Update run progress | Load canonical maps/artifacts; save ledger; checkpoint state |
| Clarification pause/resume | Job, Run, live access | Set waiting/queued states, store reply, insert resume AuditEvent | Persist/resume interrupted checkpoint |
| Finish | Guard, existing Result, current eligible revisions | Insert Result and Dependency rows; update run progress | Read ledger; checkpoint result reference |
| Process finalization | Job, Run, committed Result | Set terminal statuses, error, lease expiry, completion time; remove resume payload | Heartbeat stops |
| Poll answer | Run, Result, live authorization/current revisions | May mark Result freshness stale | Load snapshot and evidence ledger |

The agent does not create new `Document`, `Version`, `Chunk`, `SourceSpan`, `Embedding`, or `Permission` rows. Those are prepared by ingestion/access-management workflows. The internal agent search calls `search()` directly; it does not call the public search endpoint, so it does not create that endpoint's separate `search` audit event per hop.

For the invented two-item answer, the ordinary path inserts one run, one agent job, one submission audit event, one result, and two result-dependency rows. Checkpoint and ledger write counts depend on execution. Additional audit rows arise from explicit operations such as resume or human review.

## 25. Stop reasons, errors, and recovery

| Situation | Agent behavior | Typical visible outcome |
| --- | --- | --- |
| Planner finishes with `sufficient=true` | Proceed to drafting/validation with collected evidence | `stop_reason=sufficient`; claims can still be rejected |
| Planner finishes without sufficiency | Finish and expose the insufficiency | `insufficient` contributes a gap |
| Exploration ceiling reached | Finish without another planning model call | `max_iterations` gap; generation is still possible if time remains |
| Identical action arguments repeated | Stop collection before running the duplicate | `no_progress` gap |
| Time allowance exhausted | End exploration; skip model generation if no time remains | `deadline`, often no supported claims |
| Evidence-text capacity reached | Retain collected items, add capacity/coverage warnings | Partial answer or insufficient evidence |
| Invalid tool arguments or non-access HTTP tool failure | Add generic warning and let bounded planning continue | Tool warning in final gaps if persisted |
| Model settings changed or provider/parse/call failure | Map to `ModelUnavailable` and attempt safe finalization from saved state | `model_unavailable` or `model_rate_limited`, often `answer_status=model_error` |
| No evidence collected | Save explicit insufficiency rather than an unsupported answer | Empty claims and evidence gap |
| Cancellation or access failure | Stop and finalize as cancelled when no committed result overrides it | Cancelled run or withheld answer on subsequent access |
| Lease replaced by another worker | Raise `LostLease`; old claim does not finalize new worker's job | Current owner resumes the checkpoint |
| Unexpected exception | Record a safe generic failure without logging protected SDK content | Failed run, retry available |
| Result committed immediately before framework error | Detect committed Result during finalization | Preserve completed outcome |

`POST /v1/runs/{run_id}/retry` requeues failed/cancelled jobs and resumes their checkpoint state; it does not erase prior iteration counts or evidence. An elapsed deadline is not automatically reset by an ordinary retry. Clarification continuation is the path that explicitly resets `started_at`.

`model_calls` is carried in returned graph state, rather than serving as a durable accounting ledger for every attempted provider request or SDK retry. The graph's normal exploration limit and per-call/time checks provide additional bounds.

## 26. Function-by-function reading map for agent.py

| Function / method | Responsibility |
| --- | --- |
| `normalized()` | Collapse whitespace for citation substring checks |
| `ModelUnavailable.__init__()` | Carry a safe model failure category |
| `prompt_payload()` | Compact model evidence inputs while retaining full stored provenance |
| `Agent.__init__()` | Load run context, pinned versions, saved configuration, and effective iteration ceiling |
| `guard()` | Verify lease ownership, cancellation state, and current source access |
| `check()` | Guard execution and test elapsed-time allowance |
| `ledger()` | Load the saved evidence ledger or return its empty initial structure |
| `save_ledger()` | Save serialized evidence under a hash-derived MinIO key |
| `model()` | Enforce call/time/model configuration checks and invoke typed generation |
| `plan()` | Update progress and request one structured next action |
| `section_map()` | Reject out-of-scope revisions and cache their canonical maps |
| `add_section()` | Collect deduplicated canonical evidence and section context within character capacity |
| `act()` | Run the allowed evidence action, handle duplicate/tool failures, and persist collection state |
| `clarify()` | Interrupt for user input and incorporate the resumed reply |
| `answer_context()` | Supply the original question, business date/scope, prior context, and source metadata |
| `finish()` | Draft/check/verify claims, check freshness, and persist results/dependencies |
| `graph()` | Assemble conditional plan/act/clarify/finish execution with checkpoints |
| Nested `traced()` / `execute()` | Wrap graph nodes with stage observations and concise output metadata |
| `process()` | Start/resume the graph, handle interrupts/errors, and finalize the leased job/run |
| Nested `heartbeat()` | Renew the current agent job's lease during processing |

## 27. How to inspect a real run

1. Submit a question with a fresh idempotency key and save the returned `run_id`.
2. Poll `GET /v1/answers/{run_id}` with the same authorized identity.
3. Watch `progress.stage`, iteration data, and terminal run status.
4. Read `result.claims`, `gaps`, `stop_reason`, `events`, and `freshness_state` together.
5. For each citation, look up its `evidence_id` under `result.evidence` and inspect text, revision, section, sources, and coverage.
6. If waiting for clarification, use the returned question and interrupt ID to resume the same run.

To inspect SQL rows, replace the placeholder with the real receipt UUID:

```sql
SELECT run_id, owner_subject, workflow_type, status,
       input_json, config_snapshot, progress, finished_at
FROM app.workflow_runs
WHERE run_id = '<run UUID>';

SELECT job_id, job_type, status, attempt_count, fence_token,
       lease_owner, lease_until, error_code, payload
FROM app.jobs
WHERE run_id = '<run UUID>';

SELECT result_id, result_kind, freshness_state, body
FROM app.results
WHERE run_id = '<run UUID>';

SELECT d.document_id, d.version_id, d.chunk_id,
       d.claim_key, d.dependency_role
FROM app.result_dependencies AS d
JOIN app.results AS r ON r.result_id = d.result_id
WHERE r.run_id = '<run UUID>';

SELECT action, decision, details, created_at
FROM app.audit_events
WHERE correlation_id = '<run UUID>'
ORDER BY created_at;
```

When Langfuse is configured, observations include `agent.run`, `agent.plan`, `agent.act`, `agent.clarify`, `agent.finish`, and `llm.structured`. Content capture is controlled by the telemetry configuration; default payload handling exports field names and serialized size rather than full question/document content.

Each executed collection action also emits a child observation of type `tool`:
`tool.search`, `tool.outline`, `tool.section` or `tool.compare`. Canonical section
expansion emits nested `section.expand` observations of type `retriever`, with
the number of new evidence items and coverage status. Expired/repeated actions
that stop before dispatch do not emit tool executions. Tool errors are observed
before the existing scope/error handling catches or propagates them.

Tool arguments and newly collected evidence, outlines or comparison results use
the same opt-in content capture, credential redaction and 24,000-character bound
as model payloads. Counts and warnings remain available with content capture off.
`clarify` and `finish` retain their graph-stage spans. Existing observations do
not change type retroactively after deploying this instrumentation.

## 28. Existing tests related to this workflow

[`tests/test_retrieval_agent.py`](../tests/test_retrieval_agent.py) includes checks for the hard five-iteration ceiling, original-question context passed to verification, section expansion, authorized hybrid retrieval, repeated-action stopping, clarification and access rechecks, cross-document hops, checkpoint recovery, safe model-failure results, and paired-source comparison behavior.

Several integration tests substitute model/embedding responses to exercise control flow deterministically. The cross-document test demonstrates two searches followed by finish and a claim citing two sources; it does not measure a live model's policy reasoning quality. This document describes code behavior and an illustrative example; it does not claim those tests or a live model investigation were run while writing it.
