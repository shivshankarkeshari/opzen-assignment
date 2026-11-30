# File upload workflow: request to searchable document

This guide traces the current code for uploading a **new file as a new document**. Each step explains what happens, why it happens, and which database rows are inserted or updated. The later sections cover failures, retries, new revisions, and reprocessing.

Source links point to the implementation in this repository. Configuration values shown as defaults come from `backend/config.py`; runtime settings can differ.

## 1. The overall path

```text
Choose file and metadata in Streamlit
    |
    v
POST /v1/documents
    |
    +-- Authenticate and validate
    +-- Reserve document, permissions, version, run, job, and audit rows
    +-- Store original bytes in MinIO
    +-- Mark version, run, and job as queued
    |
    v
HTTP 202 with document_id, version_id, run_id, and job_id
    |
    v
Background worker claims the queued job
    |
    v
LangGraph: extract -> chunk -> embed -> publish
    |           |         |         |
    |           |         |         +-- Finalize readiness and queue result invalidation
    |           |         +-- Insert embeddings
    |           +-- Insert chunks and their source spans
    +-- Save extracted artifacts and section map in MinIO
    |
    v
Mark run and ingestion job completed
    |
    v
Process invalidation job: mark existing saved results stale
```

The API handles receipt and durable queuing. A separately running worker handles the expensive conversion and indexing. Closing the upload panel after receiving the receipt does not stop the worker.

## 2. First, understand the storage and transaction boundaries

### Tables already exist before the upload

[`backend/bootstrap.py`](../backend/bootstrap.py) initializes the PostgreSQL `app` and `checkpoints` schemas, the vector extension, the application tables, LangGraph checkpoint tables, and the MinIO buckets.

Uploading a file **inserts and updates rows in existing tables**. It does not create a new SQL table for each file. `Base.metadata.create_all(...)` runs during bootstrap, not during each upload.

### PostgreSQL and MinIO store different things

| Location | What is stored there | Why |
| --- | --- | --- |
| PostgreSQL `app` schema | Document metadata, processing state, permissions, chunks, source mappings, vectors, jobs, and audit records | Supports queries, joins, authorization, and workflow coordination |
| MinIO application bucket | Original file, canonical extraction JSON, Markdown previews, table exports, picture exports, and section map | Retains file bytes and larger artifacts outside SQL rows |
| PostgreSQL `checkpoints` schema | LangGraph execution state and checkpoint data, managed by `PostgresSaver` | Allows an interrupted workflow to resume |

A MinIO reference stored in a JSONB column has this shape:

```json
{
  "bucket": "opzen-documents",
  "key": "documents/<document_id>/<version_id>/original.pdf",
  "checksum": "<SHA-256 of stored bytes>",
  "version": null
}
```

`version` contains the MinIO object version ID if one is returned. The original file bytes are not placed in `document_versions.original_object_ref`; that column contains this reference. [`storage.get()`](../backend/storage.py) verifies the configured bucket and checksum when reading an object.

### What makes a Python assignment become a database change?

[`transaction()` in `backend/db.py`](../backend/db.py) opens a SQLAlchemy `Session` and a transaction:

```python
with Session(engine(), expire_on_commit=False) as session, session.begin():
    yield session
```

- `session.add(Document(...))` schedules an `INSERT`.
- `session.get(Version, version_id)` loads an existing row.
- Assigning `version.status = "queued"` marks the loaded row for an `UPDATE`.
- `session.flush()` sends pending writes inside the current transaction; it does not commit them.
- Exiting the transaction block successfully flushes and commits its changes. An exception rolls back that transaction.

The whole upload is a sequence of transactions and MinIO writes. There is no single transaction spanning PostgreSQL, object storage, and the complete workflow. Every application model inherits `created_at` and `updated_at`; SQLAlchemy supplies the timestamp defaults and updates `updated_at` for applicable writes.

## 3. Example used throughout this guide

Assume the analyst uploads `leave-policy.pdf` with:

```json
{
  "title": "Leave policy",
  "document_type": "policy",
  "department_code": "HR",
  "approval_status": "approved",
  "effective_from": "2026-01-01",
  "effective_to": null,
  "recorded_author": "HR team",
  "share_with": ["reviewer"]
}
```

We will use these placeholders for generated UUIDs:

| Placeholder | Meaning |
| --- | --- |
| `D1` | The stable document ID |
| `V1` | Its first revision ID |
| `R1` | The ingestion workflow run ID |
| `J1` | The ingestion queue job ID |

These are explanatory labels, not literal IDs accepted by UUID API parameters.

## 4. Step 1: Streamlit builds the upload request

**Code:** [`upload_dialog()` in `ui/app.py`](../ui/app.py), [`Api` in `ui/client.py`](../ui/client.py).

1. You choose a PDF, DOCX, PNG, or JPEG and enter metadata.
2. The UI builds a metadata JSON object, including sharing and effective dates.
3. It fingerprints the file bytes, metadata, filename, and optional existing document ID.
4. It keeps a UUID idempotency key for that fingerprint in Streamlit session state. Retrying the same input in that session reuses the key.
5. It sends a multipart request to `POST /v1/documents` with the file and metadata.

Request headers include:

```text
X-API-Key: <configured key for the selected identity>
Idempotency-Key: <stable UUID for this upload request>
```

**Database changes:** none yet. Selecting multiple files sends a separate upload request for each file.

## 5. Step 2: The API authenticates and validates

**Code:** [`identity()` and `upload()` in `backend/api.py`](../backend/api.py), [`Metadata` and `validate_file()` in `backend/intake.py`](../backend/intake.py).

The API resolves the configured API key to a subject such as `demo:analyst`. It then checks the idempotency header and parses the metadata.

Metadata validation checks field limits, supported document types and approval states, sharing identities, and that an effective end date is later than the start date when both are supplied.

File validation checks:

- The file is not empty and does not exceed the configured size limit; the Python default is 25 MB.
- PDF, PNG, and JPEG file signatures match their extensions.
- A DOCX is a readable ZIP archive containing `word/document.xml`, with an expanded size no greater than 100 MB.

This is intake validation. Full document parsing happens later in the worker. For example, the PDF page-count limit is checked during conversion preparation, not here.

**Database changes:** no application rows are created for an ordinary invalid new-file request. Invalid credentials return `401`; missing or invalid input generally returns `422`; a file exceeding the upload-size limit returns `413`.

## 6. Step 3: Calculate content and request fingerprints

**Code:** [`submit()` in `backend/intake.py`](../backend/intake.py).

The backend calculates:

```text
checksum      = SHA-256(file bytes)
request_hash  = SHA-256(sorted JSON containing metadata, checksum,
                       document_id, filename, and reprocess_from)
operation_key = "upload:" + subject + ":" + SHA-256(idempotency key)
```

The checksum identifies the bytes. The request hash identifies the complete upload input. The operation key identifies this caller's idempotent operation.

**Database changes:** none from calculating the fingerprints. The next step queries `jobs.operation_key`.

Uploading identical bytes with a different idempotency key can create a separate document. The checksum alone does not globally deduplicate new-document uploads.

## 7. Step 4: Reserve the document and its processing rows

**Code:** the nested `reserve()` function in [`submit()`](../backend/intake.py).

This reservation happens inside one PostgreSQL transaction. First, it looks for an existing job with the same `operation_key`.

- Same operation key and same request hash: check the caller's current manage permission and reuse the existing job.
- Same operation key with different inputs: return `409`.
- No existing operation: generate `D1`, `V1`, `R1`, and `J1` and insert the following rows.

| Table / model | Rows inserted for this example | Important values and purpose |
| --- | --- | --- |
| `app.documents` / `Document` | 1 | `document_id=D1`, `owner_subject=demo:analyst`, `display_filename=leave-policy.pdf`; defaults include `source_kind=upload`, a unique `source_key`, `state=active`, `acl_revision=1` |
| `app.document_permissions` / `Permission` | 3 | Owner receives separate `read` and `manage` grants; `demo:reviewer` receives a `read` grant; `granted_by=demo:analyst`, `revoked_at=NULL` |
| `app.document_versions` / `Version` | 1 | `version_id=V1`, `document_id=D1`, `revision_number=1`, `revision_kind=content`, checksum, MIME type, byte size, title and business metadata, `recorded_by=demo:analyst`, `status=uploading` |
| `app.workflow_runs` / `Run` | 1 | `run_id=R1`, `document_id=D1`, `owner_subject=demo:analyst`, `workflow_type=ingestion`, `status=uploading`, `input_json={"version_id": "V1"}`, unique `thread_id`, `graph_version=ingestion-v1` |
| `app.jobs` / `Job` | 1 | `job_id=J1`, `run_id=R1`, `job_type=ingestion`, operation key, request hash, `status=uploading`, payload containing `version_id`, `document_id`, and `.pdf` extension |
| `app.audit_events` / `AuditEvent` | 1 | `action=upload_reserved`, `decision=allowed`, document and version references, `correlation_id=R1` |

With no shared users there are two permission rows. Each distinct additional shared identity adds one read-permission row.

The version also captures:

- `metadata_snapshot`: submitted metadata plus the filename, including `recorded_author`.
- `processing_config`: conversion, chunking, tokenizer, and embedding settings, the installed Docling version, schema version, and chunking strategy.
- `Run.config_snapshot`: the processing configuration for the run.

For a new upload, object-reference and manifest dictionaries initially default to `{}`. `published_at` and `superseded_at` are unset. The job starts with `attempt_count=0`, `fence_token=0`, and no lease.

**Why reserve first?** A durable job and stable IDs exist before object storage is attempted. A client can retry the same request without reserving another document. If concurrent reservations conflict on a unique constraint, `submit()` retries reservation once so an identical request can find the winning job.

## 8. Step 5: Store the original in MinIO

**Code:** [`submit()`](../backend/intake.py), [`storage.put()`](../backend/storage.py).

After reservation commits, the backend loads the job and version in a separate transaction. If the job has already moved beyond `uploading`, it returns the existing receipt.

Otherwise it writes the original bytes to:

```text
documents/D1/V1/original.pdf
```

`storage.put()` returns the bucket, object key, SHA-256 checksum, and optional object version ID.

**Database changes during the MinIO write:** none. At this point the reserved rows are still `uploading`. If storage fails, those committed rows remain, and the upload route normally returns `503` with instructions to retry using the same request key.

## 9. Step 6: Attach the original reference and queue work

**Code:** the final transaction in [`submit()`](../backend/intake.py).

The backend locks `J1` with `SELECT ... FOR UPDATE`, verifies that it is still `uploading`, and rechecks manage access.

| Table | Row | Fields updated |
| --- | --- | --- |
| `app.document_versions` | `V1` | `original_object_ref=<MinIO reference>`, `status=queued` |
| `app.jobs` | `J1` | `status=queued` |
| `app.workflow_runs` | `R1` | `status=queued`, `progress={"stage": "Waiting for worker"}` |

After commit, the API returns HTTP `202`:

```json
{
  "document_id": "<D1 UUID>",
  "version_id": "<V1 UUID>",
  "run_id": "<R1 UUID>",
  "job_id": "<J1 UUID>",
  "status": "queued"
}
```

This receipt means the file has been accepted and queued. Extraction and embeddings have not necessarily run. An identical request retried later returns the same IDs with the run's then-current status.

## 10. Step 7: A worker claims the job

**Code:** [`main()`, `claim()`, and `process()` in `backend/worker.py`](../backend/worker.py).

The worker loop first handles a queued invalidation job, then looks for eligible ingestion or agent jobs. It can claim a queued/retrying job whose `available_at` has arrived, or recover a leased job whose lease has expired.

`FOR UPDATE SKIP LOCKED` allows workers to avoid claiming the same locked row concurrently.

For the initial claim of `J1`, it updates:

```text
jobs.status        = leased
jobs.lease_owner   = <worker hostname and UUID>
jobs.attempt_count = 1
jobs.fence_token   = 1
jobs.lease_until   = now + configured lease_seconds
```

The Python lease default is 600 seconds. A heartbeat attempts to extend it every 15 seconds while ingestion runs. The job remains `leased` through extraction, chunking, embedding, and publication.

Before guarded writes, the worker checks that its fence token still matches, the job is leased, the run has not requested cancellation, the document is active, and the run owner still has read permission. A worker with an obsolete claim cannot commit guarded writes after another worker has reclaimed the job.

**Other tables:** claiming itself does not set `Run.status=running`; the first extraction progress update does that.

## 11. Step 8: Start or resume the LangGraph workflow

**Code:** [`Ingestion.__init__()`, `graph()`, and `process()`](../backend/worker.py).

The worker loads the version's saved processing configuration and original reference, along with the run's `thread_id`. It builds this graph:

```text
START -> extract -> chunk -> embed -> publish -> END
```

`PostgresSaver` persists graph checkpoints in the separate `checkpoints` schema. If saved graph state exists, `process()` invokes the graph to resume it; otherwise it starts with `{"version_id": "V1"}`.

**Database effects:** LangGraph writes its own checkpoint state as the graph executes. These tables are library-managed and are not model classes in `backend/db.py`. They supplement the application rows that show user-visible progress.

## 12. Step 9: Extract the document and save artifacts

**Code:** [`Ingestion.extract()`](../backend/worker.py), [`batches()` and `convert_batch()`](../backend/converter.py), [`build_map()`](../backend/sections.py).

First, a guarded progress transaction sets:

```text
workflow_runs[R1].status   = running
workflow_runs[R1].progress = {"stage": "Extracting source structure"}
document_versions[V1].status = extracting
```

The worker checks that the installed Docling version matches the captured configuration. It downloads and checksum-verifies the original, then writes a temporary local file.

For a PDF, `batches()` checks the page limit and splits the file into page batches. Python defaults are 200 maximum pages and 20 pages per batch. A non-PDF is passed to conversion as one batch. Each conversion runs in a subprocess with a configured timeout.

Docling extracts structured content. PDF/image options include configured OCR, table structure, and picture generation. Outputs can include:

| Artifact | Stored in MinIO as | How it helps |
| --- | --- | --- |
| Canonical document JSON | `.../batch-0/canonical.json` | Retains structured text, document items, and provenance for chunking |
| Batch Markdown | `.../batch-0/preview.md` | Provides a readable batch preview |
| Table export | `.../batch-0/table-0.json` | Retains table Markdown, rows, caption, and source reference when export succeeds |
| Picture export | `.../batch-0/picture-0.png` | Retains extracted picture images when available |
| Combined Markdown | `.../preview.md` | Combines batch previews for the version |
| Section map | `.../sections.json` | Maps headings and document items to sections and source locations |

For this first worker claim, the `...` prefix is:

```text
documents/D1/V1/attempt-1
```

The attempt suffix is the fence token. References to already committed artifacts may be reused after recovery.

**Database updates:**

1. `workflow_runs.progress` is updated for batch progress, including `processed_pages`.
2. After each converted batch, `document_versions.artifact_manifest` is updated with artifact references, batch namespace, page offset/count, conversion status, and warnings.
3. After the combined preview and section map are saved, the complete manifest is stored.
4. `document_versions.quality_report` receives `warnings` and `schema_version=1`.

No `chunks` or `embeddings` rows are inserted during extraction. The section map is a MinIO JSON artifact referenced by `artifact_manifest`, not a separate SQL table.

If there are no batches, a batch did not succeed, or warnings remain, extraction raises `ReviewRequired`. The normal chunk/embed/publish path stops and the retained artifacts can be inspected.

## 13. Step 10: Create chunks and source mappings

**Code:** [`Ingestion.chunk()`](../backend/worker.py), [`chunk_document()`](../backend/chunking.py).

A progress transaction sets `document_versions.status=chunking`; the run stays `running` and its stage becomes `Creating source-aware chunks`.

The worker loads the canonical batches and section map. Docling's `HybridChunker` creates structure-aware chunks, preserves provenance, repeats table headers, and contextualizes text with headings. A custom merge step packs compatible short chunks within the token budget. The Python defaults are a 450-token maximum and a 100-token minimum target; not every chunk can necessarily reach the minimum target.

For each chunk, the code collects body text, contextualized text, hashes, token count, headings, content kind, and source locations. Chunks without resolvable sources or exceeding the input budget cause review to be required.

All new chunk rows, source-span rows, and the associated version updates are written in one transaction:

| Table | Inserts or updates | Important fields |
| --- | --- | --- |
| `app.chunks` | Insert one row per chunk | `chunk_id`, `version_id=V1`, zero-based `ordinal`, `chunk_kind`, `section_ref`, `heading_path`, `body_text`, `context_text`, both hashes, `token_count`, default `quality_state=verified` |
| `app.chunks` | Set the full-text column during insertion | `search_vector=to_tsvector('english', context_text)`; the table's GIN index supports keyword search |
| `app.chunk_sources` | Insert one row per source span for each chunk | `chunk_id`, zero-based `span_order`, namespaced `source_item_ref`, optional original `page_number`, structured `source_locator`; defaults are `span_role=body`, `mapping_status=verified` |
| `app.document_versions` | Update `quality_report` | Add chunking strategy and token-count statistics |
| `app.document_versions` | Set `readiness_manifest` | `{"chunks": N, "source_maps_validated": true}` |

A chunk can have multiple source spans, including spans on multiple pages. Source locators retain the batch namespace and page offset so citations can resolve back to the original document.

The uniqueness constraint on `(version_id, ordinal)` prevents duplicate ordinal positions. On recovery, if the stored expected chunk count matches the existing count, this stage reuses those rows instead of inserting them again.

## 14. Step 11: Generate and store embeddings

**Code:** [`Ingestion.embed()`](../backend/worker.py), [`backend/embeddings.py`](../backend/embeddings.py).

If embeddings are configured, progress sets `document_versions.status=indexing`, keeps the run `running`, and reports `Embedding validated chunks` with counts.

The worker calculates an embedding configuration signature covering backend, model, revision, dimensions, endpoint, and tokenizer. It selects chunks that do not already have an embedding for that signature, then processes groups of up to 32.

The vector input is **`Chunk.context_text`**. Supported adapters are a local Hugging Face model and an OpenAI-compatible embedding endpoint. The Docker Compose configuration uses Hugging Face `BAAI/bge-base-en-v1.5` with 768 dimensions.

After validating response counts, dimensions, and finite numeric components, each group is inserted in its own guarded transaction:

| Table | Inserted fields | Purpose |
| --- | --- | --- |
| `app.embeddings` | `embedding_id`, `chunk_id`, `model_name`, `config_hash`, `input_hash`, `input_text`, `input_token_count`, `dimensions`, `vector` | Connects each semantic-search vector to its chunk and exact embedding input/configuration |

`(chunk_id, config_hash)` is unique. A retry skips compatible existing embeddings, so already committed groups can be reused.

If embedding configuration is absent, this node returns `indexed=false` without inserting embeddings or setting the version to `indexing`. Publication then finalizes the version as `chunked`.

The upload workflow does not call the answer-generation LLM. Extraction, chunking, and embedding are distinct from the later question-answering workflow.

## 15. Step 12: Finalize and publish the revision

**Code:** [`Ingestion.publish()`](../backend/worker.py).

The worker verifies its claim and locks the parent document row while finalizing. If the revision is already finalized, it returns the recorded outcome without creating another publication event or invalidation job.

### With embeddings

In one transaction:

1. Set `document_versions[V1].status=ready`.
2. Verify the revision's embedding count equals the graph's chunk count.
3. Set `document_versions[V1].published_at=now()`.
4. Add `indexed=true` and `finalized=true` to `readiness_manifest`.
5. Set `workflow_runs[R1].progress` to `{"stage": "Ready", "chunks": N}`.
6. Insert another `app.jobs` row with `job_type=invalidate_results`, `status=queued`, `operation_key=invalidate:<V1 UUID>`, `request_hash=<file checksum>`, and `payload={"document_id": "D1"}`. Its `run_id` is unset.
7. Insert an `app.audit_events` row with `action=published`, `decision=completed`, the version reference, and `correlation_id=R1`.

The document lock coordinates publication; successful ingestion does not change `Document.acl_revision`, rewrite permissions, or update the document's display filename. This method also does not set older revisions' `superseded_at` values. Applicable revisions are selected when data is read.

### Without embeddings

The version becomes `chunked`, with `indexed=false` and `finalized=true`. `published_at` stays unset, run progress explains that the embedding model is not configured, and an audit event records `action=extracted`. No invalidation job is inserted.

### Does `ready` guarantee the revision appears in current search?

[`eligible()` in `backend/retrieval.py`](../backend/retrieval.py) also requires an active document, current read permission, `status=ready`, and a non-null publication time. For ordinary current/effective-date search, the revision must be approved and have an applicable effective interval; the highest applicable revision number is selected per document.

API metadata defaults to `approval_status=draft` and no effective start date. A successfully indexed upload using those defaults is not automatically eligible for current search. The UI supplies an effective start date, but approval still needs to be selected. Explicit `selected_versions` search skips the approval/date filters while retaining readiness and access checks.

## 16. Step 13: Finish the ingestion run and release the lease

**Code:** the final transaction in [`process()`](../backend/worker.py).

After the graph returns successfully, the worker rechecks the job's fence token and lease state, then updates:

| Table | Row | Final successful values |
| --- | --- | --- |
| `app.jobs` | `J1` | `status=completed`, `error_code=NULL`, `lease_until=NULL` |
| `app.workflow_runs` | `R1` | `status=completed`, `finished_at=now()` |
| `app.document_versions` | `V1` | Retains the `ready` or `chunked` outcome set by publication |

`lease_owner`, `attempt_count`, and `fence_token` are retained. Completion clears the lease expiry, not every lease-related field.

Publication and final run completion are separate commits. A version can briefly be `ready` while its run still reports `running`. The finalizer also recognizes a previously committed finalized version when handling a later framework/checkpoint error and restores a completed outcome.

## 17. Step 14: Mark saved results stale

**Code:** [`invalidate()`](../backend/worker.py).

On a worker-loop pass, the queued `invalidate_results` job is locked and processed in one transaction:

```text
UPDATE app.results SET freshness_state = 'stale';
UPDATE app.jobs SET status = 'completed' WHERE job_id = <invalidation job ID>;
```

The current implementation conservatively marks **all existing saved result rows** stale, even though the job payload contains a document ID. It does not narrow this update using `result_dependencies`. This also accounts for a new document becoming relevant to an answer that previously had no dependency on it.

For a fresh system with no saved results, the results update affects zero rows. Uploading does not create an answer/result row; it prepares evidence for later workflows.

## 18. Status timeline

These are the normal states for a first upload with embeddings configured:

| Moment | `document_versions.status` | `workflow_runs.status` | Ingestion `jobs.status` |
| --- | --- | --- | --- |
| Reservation committed | `uploading` | `uploading` | `uploading` |
| Original stored and queue transaction committed | `queued` | `queued` | `queued` |
| Worker claimed job, before first progress update | `queued` | `queued` | `leased` |
| Extracting | `extracting` | `running` | `leased` |
| Chunking | `chunking` | `running` | `leased` |
| Embedding | `indexing` | `running` | `leased` |
| Publication committed | `ready` | `running` | `leased` |
| Worker finalization committed | `ready` | `completed` | `completed` |

Without embeddings, skip the indexing row and replace final version `ready` with `chunked`. Processing still completes, but the revision is not eligible for normal retrieval.

## 19. Final row counts for the example

Assume extraction succeeds, there are `N` chunks and `M` total source spans, embeddings are enabled, and this is the first document in the database.

| Table | New rows | Updated later in this workflow? |
| --- | --- | --- |
| `documents` | 1 | No business-field update on the normal successful path |
| `document_permissions` | 3 for the example's owner and one shared reviewer | No |
| `document_versions` | 1 | Yes: object reference, status, manifests, quality, publication time |
| `workflow_runs` | 1 | Yes: status, progress, completion time |
| `jobs` | 2: ingestion plus result invalidation | Yes: queue, lease, and completion fields as applicable |
| `audit_events` | 2: `upload_reserved` plus `published` | No; separate events are inserted |
| `chunks` | `N` | No normal post-insert update |
| `chunk_sources` | `M` | No normal post-insert update |
| `embeddings` | `N` for this configuration | No normal post-insert update |
| `results` | 0 | Existing rows, if any, are marked stale by invalidation |
| `result_dependencies` | 0 | No |
| `feedback` | 0 | No |

LangGraph checkpoint writes occur separately in `checkpoints`; their row count depends on graph execution and recovery. Temporary conversion files are removed when the worker leaves its temporary-directory context; retained MinIO artifacts remain accessible through their references.

## 20. What happens if something fails?

| Situation | Database outcome | How to continue |
| --- | --- | --- |
| Invalid credentials, metadata, or file intake checks | No normal new-document reservation | Correct the request and submit it |
| Same idempotency key with changed input | Existing reservation is retained; request returns `409` | Use a new key for a different upload |
| Original storage fails after reservation | Version, run, and job can remain `uploading` | Retry the identical upload with the same key; this is an HTTP upload retry |
| Worker process disappears | Job remains leased until expiry; committed artifacts/rows remain | A running worker can reclaim the expired lease and resume checkpoints with a new fence token |
| Unexpected conversion, model, or processing error | Normally job/run/version become `failed`; job records a safe error message and run receives `finished_at` | Diagnose the failure, then use the run retry endpoint |
| Extraction warnings, incomplete extraction, or invalid chunk provenance | Job becomes `completed`, run becomes `partial`, version becomes `review_required`; artifacts are retained | Inspect artifacts and use a new processing revision when appropriate; the ordinary retry endpoint rejects this completed job |
| Cancellation request, inactive document, or lost read permission detected by a guard | Normally job/run/version become `cancelled` when the worker handles it | A failed/cancelled job can be retried if required access is available |
| Old worker tries to write after its job is reclaimed | Guard raises `LostLease`; the old worker returns without finalizing the newer claim | The worker with the current fence token continues |

Failed and cancelled runs are not automatically requeued by the exception handler. `claim()` recognizes `retrying` jobs, but ordinary ingestion failures are set to `failed`; the provided retry endpoint explicitly sets them back to `queued`.

`POST /v1/runs/{run_id}/retry` reuses the same run and job, clears the run's cancellation/completion timestamps, sets run and job to `queued`, clears the job error, and sets `available_at=now()`. It does not create a new document/version or immediately reset the version's status; a resumed stage updates it as work proceeds. Manage access is required for ingestion retries.

`POST /v1/runs/{run_id}/cancel` records `Run.cancel_requested_at`. Cancellation is cooperative: an in-flight conversion or model call may finish before the next guarded step notices it.

## 21. How a new revision or reprocessing differs

| Operation | Endpoint | Reused identity/data | New rows |
| --- | --- | --- | --- |
| New document | `POST /v1/documents` | None required | Document, initial permissions, first version, run, ingestion job, audit events, chunks, source spans, embeddings, and optional invalidation job |
| Changed file for an existing document | `POST /v1/documents/{document_id}/versions` | Existing document and permissions | Next version, run, ingestion job, audit events, new evidence rows, and optional invalidation job |
| Same original with current processing settings | `POST /v1/versions/{version_id}/reprocess` | Existing document, permissions, original object reference, and potentially compatible extraction artifacts | Next version with `revision_kind=reprocess` and `replaces_version_id` set, plus its run, jobs, audit events, and new evidence rows |

For an existing document, intake checks manage access and locks the document while allocating `max(revision_number) + 1`. It does not insert a new document or apply new sharing grants from that revision's metadata.

Reprocessing can reuse a warning-free, successful extraction manifest when the captured Docling version, OCR setting, and PDF batch size match. It still creates chunks and embeddings for the new revision; embedding reuse is checked by the new chunk IDs and configuration signature. Earlier revisions and their evidence are retained.

## 22. Inspect one upload as it progresses

Use the IDs returned in the receipt with these authenticated API reads:

| Endpoint | What to inspect |
| --- | --- |
| `GET /v1/runs/{run_id}` | `status`, `progress`, cancellation time, completion time, and captured run data |
| `GET /v1/documents/{document_id}/versions` | Revision status, original reference, manifests, quality report, publication time, and processing configuration |
| `GET /v1/versions/{version_id}/chunks` | Chunk text, headings, token counts, and source spans; the response is paginated |
| `GET /v1/versions/{version_id}/artifacts` | Version status, artifact manifest, and quality report |
| `GET /v1/versions/{version_id}/content?kind=original` | Retained original file |
| `GET /v1/versions/{version_id}/content?kind=markdown` | Combined extracted Markdown preview |

The UI's activity fragment refreshes runs every three seconds. These reads enforce access checks; a shared reader can read accessible version content, while run inspection is limited to the run owner.

For direct database inspection, replace the placeholders below with real receipt UUIDs:

```sql
SELECT document_id, owner_subject, display_filename, state, acl_revision
FROM app.documents
WHERE document_id = '<document UUID>';

SELECT subject_id, action, revoked_at
FROM app.document_permissions
WHERE document_id = '<document UUID>';

SELECT version_id, revision_number, status, published_at,
       original_object_ref, readiness_manifest, quality_report
FROM app.document_versions
WHERE version_id = '<version UUID>';

SELECT run_id, status, progress, finished_at
FROM app.workflow_runs
WHERE run_id = '<run UUID>';

SELECT job_id, job_type, status, attempt_count, fence_token,
       lease_owner, lease_until, error_code
FROM app.jobs
WHERE run_id = '<run UUID>'
   OR operation_key = 'invalidate:<version UUID>';

SELECT COUNT(*) AS chunk_count
FROM app.chunks
WHERE version_id = '<version UUID>';

SELECT COUNT(*) AS source_span_count
FROM app.chunk_sources AS s
JOIN app.chunks AS c ON c.chunk_id = s.chunk_id
WHERE c.version_id = '<version UUID>';

SELECT COUNT(*) AS embedding_count
FROM app.embeddings AS e
JOIN app.chunks AS c ON c.chunk_id = e.chunk_id
WHERE c.version_id = '<version UUID>';

SELECT action, decision, resource_refs, created_at
FROM app.audit_events
WHERE correlation_id = '<run UUID>'
ORDER BY created_at;
```

For a successful first indexed revision, `chunk_count` equals `embedding_count`, the version is `ready`, `published_at` is set, `readiness_manifest.finalized` is true, and the ingestion run and job eventually report `completed`.
