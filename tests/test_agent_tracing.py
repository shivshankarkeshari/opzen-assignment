from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException


@pytest.fixture
def tool_agent(monkeypatch):
    """Exercise real tool dispatch and section expansion without databases or models."""
    from backend import agent as module
    from backend import telemetry

    records, active = [], []
    config = SimpleNamespace(
        langfuse_public_key="public", langfuse_secret_key="secret", langfuse_capture_content=True
    )

    class Span:
        def __init__(self, values):
            self.values = values

        def __enter__(self):
            active.append(self.values)
            return self

        def __exit__(self, *args):
            active.pop()

        def update(self, **kwargs):
            self.values.update(kwargs)

    class Client:
        def start_as_current_observation(self, **kwargs):
            kwargs["parent"] = active[-1]["name"] if active else None
            records.append(kwargs)
            return Span(kwargs)

    monkeypatch.setattr(telemetry, "settings", lambda: config)
    monkeypatch.setattr(telemetry, "client", lambda: Client())
    monkeypatch.setattr(module, "transaction", lambda: nullcontext(None))
    agent = module.Agent.__new__(module.Agent)
    agent.job = {"run_id": str(uuid4())}
    agent.actor = "demo:analyst"
    agent.max_iterations = 5
    agent.config = {"context_chars": 4000}
    ledger = {"evidence": {}, "outlines": {}, "warnings": []}
    agent.ledger = lambda state: ledger
    agent.check = lambda state: True
    agent.guard = lambda session: SimpleNamespace(progress={})
    agent.save_ledger = lambda value, iteration: {"key": "synthetic-ledger"}
    versions, maps = [], {}
    for number in (7, 5):
        version = {
            "version_id": str(uuid4()),
            "document_id": str(uuid4()),
            "title": "Synthetic policy",
            "revision_number": number,
            "document_type": "policy",
            "department_code": "Finance",
            "effective_from": None,
            "effective_to": None,
            "approval_status": "approved",
        }
        versions.append(version)
        maps[version["version_id"]] = {
            "sections": [
                {
                    "section_id": "root",
                    "parent_id": None,
                    "title": "Retention",
                    "boundary": "complete",
                    "item_ids": ["item-1"],
                }
            ],
            "items": {
                "item-1": {
                    "text": f"Private synthetic evidence: retain for {number} years.",
                    "sources": [{"source_item_ref": "item-1", "page_number": 1}],
                    "section_id": "root",
                }
            },
        }
    agent.versions = versions
    agent.section_map = lambda version_id: (
        next(v for v in versions if v["version_id"] == version_id),
        maps[version_id],
    )
    monkeypatch.setattr(
        module,
        "search",
        lambda *args: {
            "items": [
                {
                    "version_id": versions[0]["version_id"],
                    "sources": [{"source_item_ref": "item-1"}],
                }
            ]
        },
    )

    def state(tool):
        return {
            "iteration": 1,
            "action": {
                "tool": tool,
                "query": "Private synthetic question",
                "version_id": versions[0]["version_id"],
                "section_id": "root",
            },
        }

    return SimpleNamespace(agent=agent, config=config, records=records, ledger=ledger, state=state)


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("tool", ["outline", "section", "compare", "search"])
def test_tool_observations_include_results_and_nested_expansion(tool_agent, capture, tool):
    from backend.telemetry import observe

    case = tool_agent
    case.config.langfuse_capture_content = capture
    with observe("agent.act", case.agent.job["run_id"]):
        result = case.agent.act(case.state(tool))
    tool_span = next(row for row in case.records if row["as_type"] == "tool")
    assert tool_span["name"] == f"tool.{tool}"
    assert tool_span["parent"] == "agent.act"
    assert result["stop_reason"] == "continue"
    assert tool_span["output"]["new_items"] == len(case.ledger["evidence"])
    assert ("Private synthetic question" in str(tool_span["input"])) is capture
    if tool != "outline":
        assert ("Private synthetic evidence" in str(tool_span["output"])) is capture
    else:
        assert ("Retention" in str(tool_span["output"])) is capture
    children = [row for row in case.records if row["name"] == "section.expand"]
    assert len(children) == {"outline": 0, "section": 1, "compare": 2, "search": 1}[tool]
    for child in children:
        assert child["as_type"] == "retriever"
        assert child["parent"] == f"tool.{tool}"
        assert child["output"] == {"new_items": 1, "coverage": "complete"}


@pytest.mark.parametrize("status", [None, 403])
def test_tool_failures_are_traced_before_existing_error_handling(tool_agent, status):
    case = tool_agent

    def fail(version_id):
        if status:
            raise HTTPException(status, "private access detail")
        raise ValueError("private source detail")

    case.agent.section_map = fail
    if status:
        with pytest.raises(HTTPException) as error:
            case.agent.act(case.state("outline"))
        assert error.value.status_code == status
    else:
        result = case.agent.act(case.state("outline"))
        assert result["stop_reason"] == "continue"
        assert case.ledger["warnings"] == ["tool_arguments_or_scope_unavailable"]
    failed = case.records[0]["output"]
    assert failed["status"] == "failed"
    assert "private" not in str(failed)


def test_repeated_actions_and_expired_budget_do_not_report_executed_tools(tool_agent):
    case = tool_agent
    state = case.state("outline")
    first = case.agent.act(state)
    case.records.clear()
    result = case.agent.act({**state, "seen": first["seen"]})
    assert result == {"stop_reason": "no_progress"}
    assert case.records == []
    case.agent.check = lambda state: False
    assert case.agent.act(state) == {"stop_reason": "deadline"}
    assert case.records == []


def test_expansion_reports_context_limit_without_adding_evidence(tool_agent):
    case = tool_agent
    case.agent.config["context_chars"] = 0
    case.agent.act(case.state("section"))
    child = next(row for row in case.records if row["name"] == "section.expand")
    assert child["output"] == {"new_items": 0, "coverage": "budget_limited"}
    assert case.ledger["evidence"] == {}
