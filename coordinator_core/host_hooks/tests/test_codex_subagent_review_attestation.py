"""A Codex SubagentStop for a named reviewer role writes one attested sidecar; any other role writes none."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.host_hooks import codex_lifecycle as life

PARENT = "3b0e7c2a-6f1d-4a57-9c1e-0d4b7a9e5f21"
CHILD = "01a28782-ad74-74d0-9878-b4e82fd905a3"
STARTED = "2026-12-18T04:56:57.991Z"


@pytest.fixture(autouse=True)
def no_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(life, "refresh_status", lambda *a, **k: True)


def _rollout(tmp_path: Path, role) -> str:
    meta = {"timestamp": STARTED, "source": {"subagent": {"thread_spawn": {
        "agent_path": "/root/code-reviewer", "agent_nickname": "code-reviewer", "agent_role": role}}}}
    path = tmp_path / "child.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8")
    return str(path)


def _payload(tmp_path: Path, role=None, **over) -> dict:
    payload = {"hook_event_name": "SubagentStop", "session_id": PARENT, "agent_id": CHILD,
               "cwd": str(tmp_path), "agent_transcript_path": _rollout(tmp_path, role),
               "last_assistant_message": "Verdict: Ready\n- severity: minor; note: rename x"}
    payload.update(over)
    return payload


def _sidecars(tmp_path: Path) -> list[Path]:
    root = tmp_path / ".coordinator-local" / "subagent-share" / PARENT
    return sorted(root.glob("*.md")) if root.is_dir() else []


def test_a_rollout_reviewer_role_yields_one_sidecar_with_both_blocks(tmp_path: Path) -> None:
    assert life.handle(_payload(tmp_path, "code-reviewer"), {}) == {}
    (path,) = _sidecars(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert text.count("\nreview_receipt:\n") == 1 and text.count("\nreview_completion:\n") == 1
    assert STARTED in text


def test_the_payload_agent_type_names_the_role(tmp_path: Path) -> None:
    life.handle(_payload(tmp_path, None, agent_type="coordinator:code-reviewer"), {})
    assert len(_sidecars(tmp_path)) == 1


def test_a_repeat_stop_writes_no_second_sidecar(tmp_path: Path) -> None:
    payload = _payload(tmp_path, "code-reviewer")
    life.handle(payload, {})
    life.handle(payload, {})
    assert len(_sidecars(tmp_path)) == 1


@pytest.mark.parametrize("role", ["worker", None, "default", "coordinator:executor"])
def test_an_unproven_or_other_role_writes_nothing(tmp_path: Path, role) -> None:
    assert life.handle(_payload(tmp_path, role), {}) == {}
    assert _sidecars(tmp_path) == []


def test_a_role_in_the_nickname_or_path_alone_proves_nothing(tmp_path: Path) -> None:
    life.handle(_payload(tmp_path, None, agent_path="/root/code-reviewer", agent_nickname="code-reviewer"), {})
    assert _sidecars(tmp_path) == []


def test_an_empty_final_message_writes_nothing(tmp_path: Path) -> None:
    life.handle(_payload(tmp_path, "code-reviewer", last_assistant_message="  "), {})
    assert _sidecars(tmp_path) == []


def test_an_attestation_failure_leaves_the_hook_output_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(life, "attest_subagent_review", boom)
    assert life.handle(_payload(tmp_path, "code-reviewer"), {}) == {}
