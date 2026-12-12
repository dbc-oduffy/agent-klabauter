"""The running-job handoff guard. Verdicts are injected; nothing is spawned."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.write_guards import refuse_session_child_running_custody as guard

_REFUSED = "REFUSED session-child"
_CLEAR = "NOT-A-CHILD"


def _write(tmp_path: Path, rel: str, content: str, *, tool: str = "Write") -> dict:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tool_input = {"file_path": str(target)}
    if tool == "Write":
        tool_input["content"] = content
    else:
        tool_input["new_string"] = content
    return {"tool_name": tool, "tool_input": tool_input, "cwd": str(tmp_path)}


def _reason(result) -> str:
    assert result is not None
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def test_handoff_without_the_phrase_is_allowed(tmp_path: Path) -> None:
    payload = _write(tmp_path, "state/handoffs/h.md", "the cook finished\n")
    assert guard.check(payload, verdict=lambda pid: _REFUSED) is None


def test_writer_refused_with_no_pids_is_denied(tmp_path: Path) -> None:
    payload = _write(tmp_path, "state/handoffs/h.md", "the job is running\n")
    result = guard.check(payload, verdict=lambda pid: _REFUSED)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _reason(result) == guard.DENY_REASON


def test_detached_pid_not_a_child_is_allowed(tmp_path: Path) -> None:
    text = "---\ndetached_job_pids: [4242]\n---\nthe job is running\n"

    def verdict(pid: int) -> str:
        assert pid == 4242
        return _CLEAR

    assert guard.check(_write(tmp_path, "state/handoffs/h.md", text), verdict=verdict) is None


def test_listed_pid_refused_is_denied(tmp_path: Path) -> None:
    text = "---\ndetached_job_pids:\n  - 4242\n  - 100\n---\njob is running\n"

    def verdict(pid: int) -> str:
        return _REFUSED if pid == 4242 else _CLEAR

    result = guard.check(_write(tmp_path, "state/handoffs/h.md", text, tool="Edit"), verdict=verdict)
    assert _reason(result) == guard.DENY_REASON


def test_detached_pid_allows_even_when_the_writer_would_be_refused(tmp_path: Path) -> None:
    text = "---\ndetached_job_pids: [4242]\n---\njob is running\n"

    def verdict(pid: int) -> str:
        if pid == 4242:
            return _CLEAR
        return _REFUSED

    assert guard.check(_write(tmp_path, "state/handoffs/h.md", text), verdict=verdict) is None


def test_empty_pid_list_uses_the_writer(tmp_path: Path) -> None:
    text = "---\ndetached_job_pids: []\n---\njob is running\n"
    denied = guard.check(_write(tmp_path, "state/handoffs/h.md", text), verdict=lambda pid: _REFUSED)
    assert _reason(denied) == guard.DENY_REASON
    allowed = guard.check(_write(tmp_path, "state/handoffs/h.md", text), verdict=lambda pid: _CLEAR)
    assert allowed is None


def test_phrase_outside_state_handoffs_is_allowed(tmp_path: Path) -> None:
    payload = _write(tmp_path, "docs/notes.md", "job is running\n")
    assert guard.check(payload, verdict=lambda pid: _REFUSED) is None


def test_claude_handoffs_tree_is_not_this_guard(tmp_path: Path) -> None:
    payload = _write(tmp_path, ".claude/handoffs/h.md", "job is running\n")
    assert guard.check(payload, verdict=lambda pid: _REFUSED) is None


def test_phrase_inside_a_sentence_is_denied(tmp_path: Path) -> None:
    text = 'handoff must refuse "job is running" custody while the job is a child\n'
    payload = _write(tmp_path, "state/handoffs/h.md", text)
    result = guard.check(payload, verdict=lambda pid: _REFUSED)
    assert _reason(result) == guard.DENY_REASON


def test_unparseable_pid_list_is_denied(tmp_path: Path) -> None:
    text = "---\ndetached_job_pids: [nope]\n---\njob is running\n"
    result = guard.check(_write(tmp_path, "state/handoffs/h.md", text), verdict=lambda pid: _CLEAR)
    assert _reason(result) == guard.DENY_REASON
    flow = "---\ndetached_job_pids:\n  - nope\n---\njob is running\n"
    flow_result = guard.check(_write(tmp_path, "state/handoffs/h.md", flow), verdict=lambda pid: _CLEAR)
    assert _reason(flow_result) == guard.DENY_REASON


def test_multiedit_phrase_line_is_denied(tmp_path: Path) -> None:
    target = tmp_path / "state" / "handoffs" / "h.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "tool_name": "MultiEdit",
        "cwd": str(tmp_path),
        "tool_input": {
            "file_path": str(target),
            "edits": [{"old_string": "x", "new_string": "job is running\n"}],
        },
    }
    result = guard.check(payload, verdict=lambda pid: _REFUSED)
    assert _reason(result) == guard.DENY_REASON
