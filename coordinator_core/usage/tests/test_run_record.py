"""run_record: one run's figures reach its usage.json from a halt, a close and a manual run."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.usage import host_usage, run_record

RUN = "ask-20261113T000000-aaa111"
OTHER = "ask-20261113T000001-bbb222"
SID = "11111111-2222-3333-4444-555555555555"
SID2 = "66666666-7777-8888-9999-000000000000"


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(host_usage, "settings_home", lambda: tmp_path / "home")


def _wf(tmp_path: Path, name: str, agents: list, *, settled: bool = True, model: str = "claude-sonnet-5-5",
        session: str = SID) -> Path:
    """One wf_ dir; ``agents`` is ``(agent_id, run_id)``, each run in its own child-workflow phase."""
    wf = tmp_path / "cfg" / "projects" / "slug" / session / "subagents" / "workflows" / name
    wf.mkdir(parents=True)
    events = []
    for agent_id, run_id in agents:
        events.append({"type": "started", "agentId": agent_id, "label": "work", "phase": f"\u25b8 warp-ask {run_id}"})
        if settled:
            events.append({"type": "result", "agentId": agent_id})
        usage = {"input_tokens": 1000, "output_tokens": 5, "cache_read_input_tokens": 0,
                 "cache_creation_input_tokens": 0}
        lines = [{"message": {"content": f"read state/warp/{run_id}/prompts/p.md"}},
                 {"type": "assistant", "message": {"model": model, "usage": usage}}]
        (wf / f"agent-{agent_id}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    (wf / "journal.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return wf


def _record_dir(tmp_path: Path, run_id: str = RUN, *, sessions: tuple = (SID,)) -> Path:
    path = tmp_path / "repo" / RECORD_DIR_ROOT / run_id
    path.mkdir(parents=True)
    stage = {"session_id": sessions[0], "driver_session_ids": list(sessions[1:])}
    (path / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    return path


def _body(record_dir: Path) -> dict:
    return json.loads((record_dir / "usage.json").read_text(encoding="utf-8"))


def _record(tmp_path: Path, run_id: str = RUN, as_of: str = "close", **kwargs) -> dict:
    return run_record.record(tmp_path / "repo", run_id, figures_as_of=as_of, **kwargs)


def _ids(record_dir: Path) -> list:
    return sorted(a["agent_id"] for a in _body(record_dir)["agents"])


def test_runs_sharing_a_journal_are_recorded_alone(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN), ("a2", RUN), ("b1", OTHER)])
    mine, theirs = _record_dir(tmp_path), _record_dir(tmp_path, OTHER)
    result = _record(tmp_path)
    _record(tmp_path, OTHER)
    assert result["written"] and result["reason"] == "" and result["scan"]["run_total"]["input_tokens"] == 2000
    assert _ids(mine) == ["a1", "a2"] and _ids(theirs) == ["b1"]


def test_halt_then_close_replaces_the_figures(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    record_dir = _record_dir(tmp_path)
    _record(tmp_path, as_of="halt")
    assert (_body(record_dir)["figures_as_of"], _body(record_dir)["as_of"]) == ("halt", "halt")
    _wf(tmp_path, "wf_2", [("a2", RUN)])
    _record(tmp_path)
    assert _body(record_dir)["figures_as_of"] == "close" and _ids(record_dir) == ["a1", "a2"]


def test_close_then_halt_changes_nothing(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    record_dir = _record_dir(tmp_path)
    _record(tmp_path)
    before = (record_dir / "usage.json").read_bytes()
    _wf(tmp_path, "wf_2", [("a2", RUN)])
    assert _record(tmp_path, as_of="halt") == {"written": False, "reason": "", "scan": None}
    assert (record_dir / "usage.json").read_bytes() == before
    assert "as_of" not in _body(record_dir)


def test_terminal_commit_as_of_survives_halt_and_close(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    record_dir = _record_dir(tmp_path)
    (record_dir / "usage.json").write_text(json.dumps({"as_of": "terminal-commit"}), encoding="utf-8")
    _record(tmp_path, as_of="halt")
    assert _body(record_dir)["as_of"] == "terminal-commit"
    _record(tmp_path)
    assert _body(record_dir)["as_of"] == "terminal-commit"


class _Clock:
    def __init__(self, on_sleep=None):
        self.now, self.sleeps, self.on_sleep = 0.0, 0, on_sleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep()


def test_as_of_stamped_during_the_halt_wait_survives(tmp_path, monkeypatch):
    wf = _wf(tmp_path, "wf_1", [("a1", RUN)], settled=False)
    record_dir = _record_dir(tmp_path)

    def land():
        (record_dir / "usage.json").write_text(json.dumps({"as_of": "terminal-commit"}), encoding="utf-8")
        with open(wf / "journal.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "result", "agentId": "a1"}) + "\n")

    clock = _Clock(land)
    monkeypatch.setattr(run_record, "time", clock)
    _record(tmp_path, as_of="halt", wait_s=90)
    body = _body(record_dir)
    assert clock.sleeps == 1 and body["as_of"] == "terminal-commit" and body["unsettled"] == []
    assert body["figures_as_of"] == "halt"


def test_an_agent_that_never_settles_is_recorded_as_unsettled(tmp_path, monkeypatch):
    _wf(tmp_path, "wf_1", [("a1", RUN)], settled=False)
    record_dir = _record_dir(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(run_record, "time", clock)
    _record(tmp_path, as_of="halt", wait_s=90)
    assert clock.now == 90 and _body(record_dir)["unsettled"] == ["a1"]
    assert _body(record_dir)["run_total"]["total_tokens"] > 0


def test_resumed_run_counts_both_workflow_dirs_across_sessions(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    _wf(tmp_path, "wf_2", [("a2", RUN)], session=SID2)
    record_dir = _record_dir(tmp_path, sessions=(SID, SID2))
    _record(tmp_path)
    assert _ids(record_dir) == ["a1", "a2"]


def test_ledger_records_of_every_session_count_each_child_once(tmp_path):
    ledger_dir = tmp_path / "home" / "state" / "codex-usage"
    ledger_dir.mkdir(parents=True)
    for session, children in ((SID, ["c-1"]), (SID2, ["c-1", "c-2"])):
        rows = [{"type": "coordinator_usage", "timestamp": "2026-11-14T12:00:00+00:00", "payload": {
            "session_id": child, "request_id": "r1", "provider": "codex", "model": "gpt-5.5", "run_id": RUN,
            "usage": {"input_tokens": 700, "output_tokens": 50, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}}} for child in children]
        (ledger_dir / f"{session}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    record_dir = _record_dir(tmp_path, sessions=(SID, SID2))
    _record(tmp_path)
    assert _ids(record_dir) == ["c-1", "c-2"] and _body(record_dir)["run_total"]["input_tokens"] == 1400


def test_unpriced_only_run_has_null_usd(tmp_path):
    _wf(tmp_path, "wf_1", [("a1", RUN)], model="claude-fable-5-3")
    record_dir = _record_dir(tmp_path)
    _record(tmp_path)
    total = _body(record_dir)["run_total"]
    assert total["usd"] is None and total["unpriced_tokens"] == total["total_tokens"] > 0


def test_rescan_that_finds_no_agents_keeps_the_figures(tmp_path, capsys):
    wf = _wf(tmp_path, "wf_1", [("a1", RUN)])
    record_dir = _record_dir(tmp_path)
    _record(tmp_path, as_of="halt")
    total = _body(record_dir)["run_total"]
    (wf / "journal.jsonl").write_text("", encoding="utf-8")
    result = _record(tmp_path, as_of="manual")
    body = _body(record_dir)
    assert result["scan"] is None and body["run_total"] == total and body["usage_reason"] == result["reason"]
    assert body["figures_as_of"] == "halt"
    assert run_record.main([RUN, "--root", str(tmp_path / "repo")]) == 0
    assert result["reason"] in capsys.readouterr().err


def test_an_unkeyed_child_in_two_session_ledgers_is_unattributed_once(tmp_path):
    ledger_dir = tmp_path / "home" / "state" / "codex-usage"
    ledger_dir.mkdir(parents=True)
    row = {"type": "coordinator_usage", "timestamp": "2026-11-14T12:00:00+00:00", "payload": {
        "session_id": "c-1", "request_id": "r1", "provider": "codex", "model": "gpt-5.5",
        "usage": {"input_tokens": 7, "output_tokens": 1, "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 0}}}
    for session in (SID, SID2):
        (ledger_dir / f"{session}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    record_dir = _record_dir(tmp_path, sessions=(SID, SID2))
    assert _record(tmp_path)["reason"] == "no agent usage found for the run (1 unattributed)"
    assert _body(record_dir)["usage_reason"].endswith("(1 unattributed)")


def test_no_session_and_absent_record_dir_are_reasons(tmp_path):
    assert _record(tmp_path)["reason"] == "usage not recorded: run record dir absent"
    record_dir = tmp_path / "repo" / RECORD_DIR_ROOT / RUN
    record_dir.mkdir(parents=True)
    _record(tmp_path, as_of="halt")
    assert _body(record_dir) == {
        "as_of": "halt", "unsettled": [], "usage_reason": "no session recorded for the run"}


def test_cli_exit_codes_and_output(tmp_path, capsys):
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    record_dir = _record_dir(tmp_path)
    assert run_record.main([RUN, "--root", str(tmp_path / "repo")]) == 0
    assert json.loads(capsys.readouterr().out)["input_tokens"] == 1000
    assert _body(record_dir)["figures_as_of"] == "manual"
    assert run_record.main([OTHER, "--root", str(tmp_path / "repo")]) == 1
    assert "run record dir absent" in capsys.readouterr().err
    assert run_record.main(["..", "--root", str(tmp_path / "repo")]) == 1
    assert "bad run id" in capsys.readouterr().err


def test_usage_window_is_bounded_by_the_run_stamp_and_now():
    before = datetime.now(timezone.utc)
    start, end = run_record._usage_window(RUN)
    assert start == datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
    assert before <= end <= datetime.now(timezone.utc)
    assert run_record._usage_window("warp-usage-nostamp") is None


@pytest.mark.parametrize("family", ["muse", "grok", "mistral"])
def test_a_family_stage_worker_is_in_its_runs_usage(tmp_path, monkeypatch, family):
    from types import SimpleNamespace

    from coordinator_core.codex_runner import workflow
    from coordinator_core.ops.dispatch_emit import family_invoke

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))
    child = "00000000-0000-4000-8000-000000000002"
    tokens = {"input_tokens": 1000, "output_tokens": 40}
    events = {
        "muse": [{"payload_type": "run.usage", "stream": {"kind": "session", "id": child},
                  "payload": {"models": [{"model": "muse-wonder-1.0", "cached_tokens": 250, **tokens}]}},
                 {"payload_type": "run.completed", "stream": {"kind": "session", "id": child},
                  "payload": {"text": "done"}}],
        "grok": [{"type": "usage", "sessionId": child,
                  "usage": {"cache_read_input_tokens": 250, "cache_creation_input_tokens": 0, **tokens}},
                 {"text": "done", "stopReason": "end_turn"}],
        "mistral": [{"role": "assistant", "content": "done"}],
    }[family]
    export = {"session_id": child, "usage": {"cached_input_tokens": 250, **tokens}}

    def execute(argv, prompt, *, stdout, artifact_dir, **kwargs):
        stdout.write("".join(json.dumps(e) + "\n" for e in events).encode())
        if family == "mistral":
            (artifact_dir / "vibe-export").mkdir(exist_ok=True)
            (artifact_dir / "vibe-export" / "export.json").write_text(json.dumps(export), encoding="utf-8")
        return SimpleNamespace(pid=7, returncode=0)

    monkeypatch.setattr(workflow, "_run_admitted", execute)
    monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok-x"])
    monkeypatch.setattr(workflow, "_resolve_family_cli", lambda backend: ["/bin/muse-x"])
    record_dir, other_dir = _record_dir(tmp_path), _record_dir(tmp_path, OTHER)
    (tmp_path / "repo" / "brief.md").write_text("do it", encoding="utf-8")
    family_invoke.invoke(tmp_path / "repo", RUN, "C1", family, "review", "brief.md", session_id=SID)

    ledger = tmp_path / "home" / "state" / "codex-usage" / f"{SID}.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["payload"]["run_id"] for r in rows if r["type"] == "coordinator_usage"] == [RUN]
    _record(tmp_path, as_of="manual")
    _record(tmp_path, OTHER, as_of="manual")
    assert _ids(record_dir) == [child] and _body(record_dir)["run_total"]["output_tokens"] == 40
    assert "run_total" not in _body(other_dir)
    # muse and mistral report the total prompt; the cache read is billed once, not twice.
    assert _body(record_dir)["run_total"]["input_tokens"] == (1000 if family == "grok" else 750)
