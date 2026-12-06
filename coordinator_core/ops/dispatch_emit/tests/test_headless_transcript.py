from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.headless_transcript import read_headless_evidence


_FIRE = "1" * 32


def _stream(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def _make_fire(root, backend, events, *, complete=True):
    registry = root / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    directory = registry / "headless" / _FIRE
    journal = [
        {"type": "agent", "id": "2", "options": {
            "label": "review", "phase": "review", "agentType": "coordinator:reviewer",
        }},
        {"type": "event", "event": "agent-start", "label": "review", "phase": "review"},
    ]
    if complete:
        journal.append({"type": "event", "event": "agent-complete", "label": "review", "phase": "review"})
    _stream(directory / "journal.jsonl", journal)
    _stream(directory / "agents" / "2" / "stdout.jsonl", events)
    (registry / f"{_FIRE}.json").write_text(json.dumps({
        "run_id": "run", "backend": backend, "artifact_dir": str(directory),
    }), encoding="utf-8")


def _codex_call(item_id, *, server="project-rag", failure=None):
    item = {
        "type": "mcp_tool_call", "id": item_id, "server": server, "tool": "project_symbol",
        "arguments": {"name": "subject"}, "status": "in_progress", "error": None, "result": None,
    }
    done = {**item, "status": "failed" if failure else "completed",
            "error": {"message": failure} if failure else None,
            "result": None if failure else {"content": [], "structured_content": None}}
    return [{"type": "item.started", "item": item}, {"type": "item.completed", "item": done}]


def _vibe_call(status="completed", name="mcp_example_retrieval_repo.project_symbol"):
    state = {
        "completed": {"status": "completed", "output": {"type": "success", "content": []}},
        "failed": {"status": "failed", "error": {"message": "connection refused"}},
        "skipped": {"status": "skipped", "reason": "tool skipped"},
    }[status]
    return {
        "type": "effect", "toolCallId": "call-1", "generationStatus": "completed",
        "detail": {"kind": "tool", "toolName": name, "input": {"name": "subject"}},
        "state": state,
    }


def _read(root):
    evidence = read_headless_evidence(root, "run")
    assert evidence.reason is None
    row, = evidence.rows
    return row


def test_a_bound_fire_disambiguates_retries_and_still_checks_the_run(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    (registry / f"{'c' * 32}.json").write_text('{"run_id":"run"}', encoding="utf-8")
    assert read_headless_evidence(tmp_path, "run").reason == "multiple matching headless fires"
    selected = read_headless_evidence(tmp_path, "run", expected_fire=_FIRE)
    assert selected.fire_id == _FIRE and selected.rows[0]["rag_calls"] == 0
    wrong = read_headless_evidence(tmp_path, "another-run", expected_fire=_FIRE)
    assert wrong.reason == "headless fire does not name the requested run" and not wrong.rows


def test_codex_attempts_dedup_and_match_successful_subjects(tmp_path):
    call = _codex_call("item_1")
    events = [
        {"type": "thread.started"}, {"type": "turn.started"},
        *call, call[1], *_codex_call("item_2", failure="call timed out"),
        *_codex_call("item_3", server="other"),
        {"type": "item.completed", "item": {"type": "agent_message", "id": "item_4", "text": "Report"}},
        {"type": "turn.completed"},
    ]
    _make_fire(tmp_path, "codex", events)
    row = _read(tmp_path)
    assert row["agent_id"] == f"{_FIRE}:2"
    assert row["request_id"] == "2"
    assert row["tool_calls"] == 3
    assert row["rag_calls"] == row["structural_calls"] == 2
    assert row["rag_failed"] == row["rag_timeouts"] == 1
    assert row["rag_positions"] == [0, 1]
    assert row["rag_evidence"] == ({"tool": "project_symbol", "arguments": {"name": "subject"}},)
    assert len(row["tool_evidence"]) == 2
    assert row["tool_evidence_complete"]
    assert row["final_text"] == "Report"


@pytest.mark.parametrize("status,failed", [("completed", 0), ("failed", 1), ("skipped", 1)])
def test_vibe_installed_projection_shape(tmp_path, status, failed):
    event = _vibe_call(status)
    _make_fire(tmp_path, "mistral", [
        event, event, {"type": "message", "role": "assistant", "generationStatus": "completed",
                      "content": [{"type": "text", "text": "Report"}]},
    ])
    row = _read(tmp_path)
    assert row["rag_calls"] == 1
    assert row["rag_failed"] == failed
    assert len(row["rag_evidence"]) == 1 - failed
    assert row["final_text"] == "Report"


@pytest.mark.parametrize(
    "backend,events,complete,reason",
    [
        ("codex", [_codex_call("item_1")[0], {"type": "turn.completed"}], True, "completion is unverified"),
        ("mistral", [_vibe_call(name="mcp_another.project_symbol")], True, "attribution is unverified"),
        ("mistral", [_vibe_call()], False, "worker completion is unverified"),
        ("mistral", [_vibe_call(), _vibe_call("failed")], True, "conflicting headless tool"),
    ],
)
def test_incomplete_or_unattributable_evidence_stays_unknown(tmp_path, backend, events, complete, reason):
    _make_fire(tmp_path, backend, events, complete=complete)
    row = _read(tmp_path)
    assert row["rag_calls"] is None
    assert not row["tool_evidence_complete"]
    assert reason in row["reason"]
