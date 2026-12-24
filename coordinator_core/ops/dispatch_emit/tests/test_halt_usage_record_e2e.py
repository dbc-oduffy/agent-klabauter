"""A halt written by write_halt_marker leaves that run's own token and USD figures in usage.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.usage import host_usage, run_record

RUN = "ask-20261113T000000-aaa111"
OTHER = "ask-20261113T000001-bbb222"
SID = "11111111-2222-3333-4444-555555555555"
SIZING = "state/sizings/2026-10-16-foo.yaml"


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(host_usage, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(hr, "_RESUME_SPAWNER", lambda root, run_id: None)


def _journal(tmp_path: Path) -> None:
    """One wf_ dir shared by two runs: two agents of RUN and one of OTHER."""
    wf = tmp_path / "cfg" / "projects" / "slug" / SID / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    events = []
    for agent_id, run_id in (("a1", RUN), ("a2", RUN), ("b1", OTHER)):
        events.append({"type": "started", "agentId": agent_id, "label": "work", "phase": f"\u25b8 warp-ask {run_id}"})
        events.append({"type": "result", "agentId": agent_id})
        usage = {"input_tokens": 1000, "output_tokens": 5, "cache_read_input_tokens": 0,
                 "cache_creation_input_tokens": 0}
        lines = [{"message": {"content": f"read state/warp/{run_id}/prompts/p.md"}},
                 {"type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": usage}}]
        (wf / f"agent-{agent_id}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    (wf / "journal.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def _record_dir(tmp_path: Path, *, session: bool = True) -> Path:
    path = tmp_path / "repo" / RECORD_DIR_ROOT / RUN
    path.mkdir(parents=True)
    if session:
        _stage(path, SID)
    return path


def _stage(record_dir: Path, session_id: str) -> None:
    """A started stage record: a halt stamp keeps its ``session_id``."""
    body = {"session_id": session_id, "stage": "executing", "started_at": "2026-11-13T00:00:00Z"}
    (record_dir / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")


def _halt(record_dir: Path, **kwargs) -> Path:
    return hr.write_halt_marker(record_dir, halted="x", sizing_rel=SIZING, **kwargs)


def _counting(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(hr, "_USAGE_SPAWNER", lambda script, args: calls.append((script, args)))
    return calls


def test_a_halt_records_the_runs_own_figures(tmp_path, monkeypatch):
    def in_process(script, args):
        assert Path(script) == Path(run_record.__file__).resolve()
        assert run_record.main(list(args)) == 0

    monkeypatch.setattr(hr, "_USAGE_SPAWNER", in_process)
    _journal(tmp_path)
    record_dir = _record_dir(tmp_path)
    _halt(record_dir)
    body = json.loads((record_dir / "usage.json").read_text(encoding="utf-8"))
    assert body["run_total"]["total_tokens"] == 2010
    assert body["run_total"]["usd"] > 0
    assert body["figures_as_of"] == "halt"
    assert sorted(a["agent_id"] for a in body["agents"]) == ["a1", "a2"]


@pytest.mark.parametrize("failure", ["returns_false", "raises"])
def test_a_failing_launch_leaves_the_marker(tmp_path, monkeypatch, failure):
    launched = []

    def spawn(*args, **kwargs):
        launched.append(args)
        if failure == "raises":
            raise OSError("no spawn")
        return False

    monkeypatch.setattr(hr, "own_repo", lambda root: True)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(detached_spawn, "spawn_detached", spawn)
    _journal(tmp_path)
    record_dir = _record_dir(tmp_path)
    assert _halt(record_dir) == record_dir / hr.HALTED_FILE
    assert len(launched) == 1
    assert json.loads((record_dir / hr.HALTED_FILE).read_text(encoding="utf-8"))["status"] == hr.STATUS_HALTED


def test_one_launch_per_first_or_resumed_halt(tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    _journal(tmp_path)
    record_dir = _record_dir(tmp_path)
    _halt(record_dir)
    assert len(calls) == 1
    _halt(record_dir)
    assert len(calls) == 1
    assert hr.mark_resumed(record_dir)
    _halt(record_dir)
    assert len(calls) == 2


def test_no_launch_for_marker_only_or_without_a_session(tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    _journal(tmp_path)
    record_dir = _record_dir(tmp_path)
    _halt(record_dir, marker_only=True)
    (record_dir / hr.HALTED_FILE).unlink()
    _stage(record_dir, "no-such-session")
    _halt(record_dir)
    assert calls == []


def test_no_launch_outside_the_warp_home(tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    _journal(tmp_path)
    elsewhere = tmp_path / "elsewhere" / RUN
    elsewhere.mkdir(parents=True)
    (elsewhere / "run-stage.json").write_text(json.dumps({"session_id": SID}), encoding="utf-8")
    _halt(elsewhere)
    assert calls == []


def test_the_launch_arguments(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(hr, "own_repo", lambda root: True)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append((a, k)) or True)
    _journal(tmp_path)
    record_dir = _record_dir(tmp_path)
    hr.write_halt_marker(record_dir, halted="x", sizing_rel=None)
    engine_root = Path(hr.__file__).resolve().parents[3]
    script = str(engine_root / "coordinator_core" / "usage" / "run_record.py")
    assert calls == [(
        (str(engine_root), script, [RUN, "--root", str(tmp_path / "repo"), "--halt"]),
        {"low_priority": True},
    )]


def _ledger(tmp_path: Path, session_id: str) -> None:
    """A host ledger holding one worker record of RUN and no Claude transcript."""
    ledger = tmp_path / "home" / "state" / "codex-usage" / f"{session_id}.jsonl"
    ledger.parent.mkdir(parents=True)
    usage = {"input_tokens": 1000, "output_tokens": 40, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    payload = {"session_id": "c1", "request_id": "q1", "run_id": RUN, "provider": "codex",
               "model": "gpt-unlisted", "usage": usage}
    record = {"type": host_usage.LEDGER_RECORD, "timestamp": "2026-11-13T00:05:00Z", "payload": payload}
    ledger.write_text(json.dumps(record) + "\n", encoding="utf-8")


def test_a_halt_with_only_ledger_records_records_them(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "_USAGE_SPAWNER", lambda script, args: run_record.main(list(args)))
    _ledger(tmp_path, SID)
    record_dir = _record_dir(tmp_path)
    _halt(record_dir)
    body = json.loads((record_dir / "usage.json").read_text(encoding="utf-8"))
    assert body["run_total"]["total_tokens"] == 1040
    assert body["run_total"]["usd"] is None
    assert body["figures_as_of"] == "halt"


def test_no_launch_for_another_sessions_ledger(tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    _ledger(tmp_path, "99999999-2222-3333-4444-555555555555")
    _halt(_record_dir(tmp_path))
    assert calls == []
