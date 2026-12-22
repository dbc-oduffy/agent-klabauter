"""A mid-turn (PostToolUse) refresh titles the running turn's usage over an existing endpoint only."""
from __future__ import annotations

import contextlib
import json
import re
import time
from pathlib import Path

import pytest

from coordinator_core.codex_status import hook
from coordinator_core.ops import codex_status as op

SID = "01a29eff-fd7f-7c61-a5eb-0c749b5720a7"
CHILD = "01a29f00-1111-7222-8333-944455556666"


def _meta(sid, parent=None):
    return {"type": "session_meta", "payload": {"id": sid, "parent_thread_id": parent}}


def _context():
    return {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-6.3-astra", "effort": "high"}}


def _usage(last, total):
    def counts(n):
        return {"input_tokens": n, "cached_input_tokens": 0, "output_tokens": n // 10, "total_tokens": n + n // 10}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "last_token_usage": counts(last), "total_token_usage": counts(total), "model_context_window": 475000}}}


def _append(path: Path, *rows) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture(params=["directory-port", "session-socket"])
def server(request, tmp_path, monkeypatch):
    """A loaded app-server reachable only through an existing endpoint; any proxy start fails the test."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    state = {"name": "work", "writes": [], "requests": [], "loaded": [SID, CHILD]}

    class Connection:
        def request(self, method, params, deadline):
            state["requests"].append(method)
            if method == "thread/loaded/list":
                return {"data": state["loaded"]}
            if method == "thread/read":
                return {"thread": {"id": params["threadId"], "cwd": str(tmp_path), "name": state["name"]}}
            state["name"] = params["name"]
            state["writes"].append((params["threadId"], params["name"]))
            return {}

    def connect(*args, **kwargs):
        return contextlib.nullcontext(Connection())

    def no_proxy(*args, **kwargs):
        raise AssertionError("a proxy process was started")

    port = 4321 if request.param == "directory-port" else None
    record = {"sock": "session.sock"} if request.param == "session-socket" else None
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: record)
    monkeypatch.setattr(hook.session_server, "read_directory_port", lambda cwd: port)
    monkeypatch.setattr(hook.codex_app_server, "connect_loopback", connect)
    monkeypatch.setattr(hook.codex_app_server, "connect_unix", connect)
    monkeypatch.setattr(hook.codex_app_server, "_connect", no_proxy)
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", no_proxy)
    monkeypatch.setattr(hook.host_session_registry, "preserve_task_title",
                        lambda sid, title: {"session_id": sid, "original_task_title": title})
    monkeypatch.setattr(hook, "current_workflow", lambda sid: None)
    monkeypatch.setattr(hook, "is_box_holder", lambda sid: False)
    state["cwd"] = str(tmp_path)
    state["settings"] = tmp_path / "settings"
    return state


def _refresh(server, transcript: Path, sid: str = SID) -> None:
    ack = op.refresh({"event": "PostToolUse", "session_id": sid, "cwd": server["cwd"],
                      "transcript_path": str(transcript)})
    assert ack == {"accepted": True}
    deadline = time.time() + 30
    while op._active_sessions and time.time() < deadline:
        time.sleep(0.01)
    assert not op._active_sessions


def _cost(title: str) -> float:
    return float(re.search(r"~\$(\d+\.\d+)", title).group(1))


def test_running_turn_gets_cost_and_context_and_cost_rises(server, tmp_path):
    rollout = tmp_path / f"rollout-2026-12-22T18-25-00-{SID}.jsonl"
    _append(rollout, _meta(SID), _context(), _usage(100_000, 100_000))
    _refresh(server, rollout)
    first = server["writes"][-1]
    assert first[0] == SID
    assert "gpt-6.3-astra" in first[1] and "high" in first[1] and "% win" in first[1]
    _append(rollout, _usage(200_000, 300_000))
    _refresh(server, rollout)
    assert _cost(server["writes"][-1][1]) > _cost(first[1])
    receipt = json.loads((server["settings"] / "state" / "codex-status" / f"{SID}.last-refresh.json")
                         .read_text(encoding="utf-8"))
    assert receipt["event"] == "PostToolUse" and receipt["title"] == server["writes"][-1][1]


@pytest.mark.parametrize("sid", [SID, CHILD], ids=["parent-session-id", "own-session-id"])
def test_subagent_transcript_titles_no_thread(server, tmp_path, sid):
    rollout = tmp_path / f"rollout-2026-12-22T18-30-00-{CHILD}.jsonl"
    _append(rollout, _meta(CHILD, SID), _context(), _usage(100_000, 100_000))
    _refresh(server, rollout, sid)
    assert server["requests"] == [] and server["writes"] == []
    assert not (server["settings"] / "state" / "codex-status").exists()


def test_unreadable_transcript_titles_no_thread(server, tmp_path):
    _refresh(server, tmp_path / f"rollout-missing-{CHILD}.jsonl")
    assert server["requests"] == []


def test_without_an_existing_endpoint_nothing_is_written(server, tmp_path, monkeypatch):
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: None)
    monkeypatch.setattr(hook.session_server, "read_directory_port", lambda cwd: None)
    rollout = tmp_path / f"rollout-2026-12-22T18-25-00-{SID}.jsonl"
    _append(rollout, _meta(SID), _context(), _usage(100_000, 100_000))
    _refresh(server, rollout)
    assert server["writes"] == []
