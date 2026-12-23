"""is_headless_worker_peer: headless engine workers are told from interactive sessions by transcript."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.group_em import box_registry, read_pass


@pytest.fixture(autouse=True)
def _clear_cache():
    read_pass._HEADLESS_VERDICTS.clear()
    yield
    read_pass._HEADLESS_VERDICTS.clear()


def _claude(root: Path, sid: str, entrypoint) -> None:
    d = root / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    line = {"type": "attachment", "uuid": "u1", "timestamp": "2026-12-03T10:00:00Z", "cwd": "/x"}
    if entrypoint is not None:
        line["entrypoint"] = entrypoint
    (d / f"{sid}.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")


def _codex(root: Path, sid: str, source, thread_source="user", payload_id=None) -> None:
    d = root / "2026" / "12" / "03"
    d.mkdir(parents=True, exist_ok=True)
    meta = {
        "type": "session_meta",
        "timestamp": "2026-12-03T10:00:00Z",
        "payload": {
            "id": payload_id or sid,
            "cwd": "/x",
            "source": source,
            "thread_source": thread_source,
        },
    }
    (d / f"rollout-2026-12-03T10-00-00-{sid}.jsonl").write_text(
        json.dumps(meta) + "\n", encoding="utf-8"
    )


def _sid() -> str:
    return str(uuid.uuid4())


def _call(agent, tmp_path):
    return read_pass.is_headless_worker_peer(
        agent, projects_root=tmp_path / "claude", codex_root=tmp_path / "codex"
    )


def test_sdk_cli_is_worker(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, "sdk-cli")
    assert _call({"sessionId": sid}, tmp_path) is True
    assert _call(sid, tmp_path) is True


def test_cli_is_not_worker(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, "cli")
    assert _call({"sessionId": sid}, tmp_path) is False


def test_missing_transcript_is_unknown_and_not_cached(tmp_path):
    sid = _sid()
    assert _call(sid, tmp_path) is False
    assert sid not in read_pass._HEADLESS_VERDICTS
    _claude(tmp_path / "claude", sid, "sdk-cli")
    assert _call(sid, tmp_path) is True


def test_none_entrypoint_is_false_and_not_cached(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, None)
    assert _call(sid, tmp_path) is False
    assert sid not in read_pass._HEADLESS_VERDICTS


def test_definite_verdict_is_cached(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, "sdk-cli")
    assert _call(sid, tmp_path) is True
    (tmp_path / "claude" / "-proj" / f"{sid}.jsonl").unlink()
    assert _call(sid, tmp_path) is True


def test_codex_exec_is_worker_and_cli_is_not(tmp_path):
    worker, human = _sid(), _sid()
    _codex(tmp_path / "codex", worker, "exec")
    _codex(tmp_path / "codex", human, "cli")
    assert _call(worker, tmp_path) is True
    assert _call(human, tmp_path) is False


def test_codex_contradiction_is_false(tmp_path):
    sid = _sid()
    _codex(tmp_path / "codex", sid, "exec", payload_id=_sid())
    assert _call(sid, tmp_path) is False


def test_remote_row_and_remote_key_are_false(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, "sdk-cli")
    assert _call({"sessionId": sid, "box_id": "otherbox"}, tmp_path) is False
    assert _call(f"otherbox:{sid}", tmp_path) is False


def test_local_box_prefix_is_stripped(tmp_path):
    sid = _sid()
    _claude(tmp_path / "claude", sid, "sdk-cli")
    local = box_registry.local_box_id()
    assert _call(f"{local}:{sid}", tmp_path) is True


def test_worker_role_or_parent_marker_is_worker_without_transcript(tmp_path):
    assert _call({"sessionId": _sid(), "role": "worker_leg"}, tmp_path) is True
    assert _call({"sessionId": _sid(), "role": "subagent"}, tmp_path) is True
    assert _call({"sessionId": _sid(), "parentSessionId": _sid()}, tmp_path) is True
    assert _call({"sessionId": _sid(), "role": "em"}, tmp_path) is False


def test_agents_from_sessions_carries_worker_markers(tmp_path):
    rows = [
        {"session_id": "a", "cwd": "/r", "role": "worker_leg", "parentSessionId": "p"},
        {"session_id": "b", "cwd": "/r"},
    ]
    agents = read_pass.agents_from_sessions(rows, "/r")
    assert agents[0]["role"] == "worker_leg" and agents[0]["parentSessionId"] == "p"
    assert "role" not in agents[1] and "parentSessionId" not in agents[1]


def test_both_agent_builders_carry_the_session_age(monkeypatch):
    rows = [{"session_id": "a", "cwd": "/r", "running_seconds": 5.0}, {"session_id": "b", "cwd": "/r"}]
    built = read_pass.agents_from_sessions(rows, "/r")
    assert built[0]["runningSeconds"] == 5.0 and "runningSeconds" not in built[1]

    peers = [
        SimpleNamespace(session_id="a", status="idle", cwd="/r", name=None, role="em", running_seconds=5.0),
        SimpleNamespace(session_id="b", status="idle", cwd="/r", name=None, role="em"),
    ]
    monkeypatch.setattr(read_pass.peer_roster, "build_roster", lambda **_: peers)
    fetched = read_pass.fetch_live_agents("/r")
    assert fetched[0]["runningSeconds"] == 5.0 and "runningSeconds" not in fetched[1]


def test_unresolvable_codex_shaped_key_is_not_worker_here(tmp_path):
    assert _call("codex-example-game-workbench-repo-01a23c", tmp_path) is False


def test_junk_input_is_false(tmp_path):
    assert _call({}, tmp_path) is False
    assert _call(None, tmp_path) is False
    assert _call({"sessionId": ""}, tmp_path) is False


def test_remote_row_marked_headless_is_worker_and_unmarked_is_not(tmp_path):
    sid = _sid()
    assert _call({"sessionId": sid, "box_id": "otherbox", "headless": True}, tmp_path) is True
    assert _call({"sessionId": sid, "box_id": "otherbox"}, tmp_path) is False
    assert _call({"sessionId": sid, "box_id": "otherbox", "headless": "yes"}, tmp_path) is False


def test_remote_peer_rows_carry_headless_marker_only_when_true():
    snap = {
        "otherbox": {
            "reachable": True,
            "sessions": [
                {"session_id": "w1", "headless": True},
                {"session_id": "e1", "headless": None},
                {"session_id": "e2"},
            ],
        }
    }
    rows = {r["sessionId"]: r for r in read_pass.remote_peer_rows(snap)}
    assert rows["w1"]["headless"] is True
    assert "headless" not in rows["e1"] and "headless" not in rows["e2"]
    assert [read_pass.is_headless_worker_peer(r) for r in read_pass.remote_peer_rows(snap)] == [True, False, False]


def test_remote_worker_row_is_judged_from_roster_data_with_no_transcript_read(tmp_path, monkeypatch):
    from coordinator_core.group_em import human_entry

    def no_read(*a, **k):
        raise AssertionError("a remote row must not read a transcript")

    monkeypatch.setattr(human_entry, "earliest_cwd_entry", no_read)
    snap = {
        "gipsy": {
            "reachable": True,
            "sessions": [
                {"session_id": "w-sdk", "name": "example-game-workbench-repo-c6", "cwd": "/home/example-operator/dev/example-game-workbench-repo", "headless": True},
                {"session_id": "e-cli", "name": "example-game-workbench-repo-aa", "cwd": "/home/example-operator/dev/example-game-workbench-repo"},
            ],
        }
    }
    rows = {r["sessionId"]: r for r in read_pass.remote_peer_rows(snap)}
    assert read_pass.is_headless_worker_peer(rows["w-sdk"]) is True
    assert read_pass.is_headless_worker_peer(rows["e-cli"]) is False
