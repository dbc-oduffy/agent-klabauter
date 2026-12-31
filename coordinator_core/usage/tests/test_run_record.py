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
        "as_of": "halt", "unsettled": [], "usage_reason": "no session recorded for the run",
        "fire_id": "unknown", "fires_complete": False, "fires": [], "engine_receipts": [], "engine_head": "unknown",
        "source_stamp": "unknown", "plugin_version": "unknown",
        "identity_provenance": {"run_id": RUN, "repo_scope": str((tmp_path / "repo").resolve())}}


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


def _identity_registry(tmp_path):
    from coordinator_core.session_hub_path import hub_for_root

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    registry = hub_for_root(str(repo)) / "workflow-fires"
    registry.mkdir(parents=True)
    return repo, registry


def _fire(registry, repo, fire_id, **fields):
    path = registry / f"{fire_id}.json"
    path.write_text(json.dumps({"fire_id": fire_id, "repo_root": str(repo), **fields}), encoding="utf-8")
    return path


def _receipts(record_dir, *rows):
    (record_dir / "engine-identity.jsonl").write_text(
        "".join(json.dumps({"run_id": RUN, **row}) + "\n" for row in rows), encoding="utf-8")


def test_identity_refresh_preserves_figures_and_close_precedence(tmp_path, monkeypatch):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _wf(tmp_path, "wf_1", [("a1", RUN)])
    _record(tmp_path)
    before = _body(rd)
    _fire(registry, repo, "fire1", run_id=RUN)
    _receipts(rd, {"stage_id": "work:C1", "engine_head": "a" * 40, "source_stamp": None})
    assert not _record(tmp_path, as_of="halt")["written"]
    assert _body(rd) == before

    original_replace = run_record.replace_text

    def inspect_replace(target, text):
        assert _body(rd) == before
        original_replace(target, text)

    monkeypatch.setattr(run_record, "replace_text", inspect_replace)
    assert _record(tmp_path, as_of="manual")["written"]
    after = _body(rd)
    assert after["fire_id"] == "fire1"
    assert after["fires"] == [{"fire_id": "fire1", "engine_head": "unknown",
                               "source_stamp": "unknown", "plugin_version": "unknown"}]
    assert after["engine_receipts"] == [{"stage_id": "work:C1", "engine_head": "a" * 40,
                                         "source_stamp": "unknown", "plugin_version": "unknown"}]
    assert all(after[key] == before[key] for key in
               ("agents", "run_total", "unsettled", "figures_as_of", "unattributed_agents"))


def test_previous_usage_cannot_supply_loaded_versions(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    fire = _fire(registry, repo, "fire1", run_id=RUN)
    _receipts(rd, {"stage_id": "work:C1", "fire_id": "fire1", "engine_head": "a" * 40,
                   "source_stamp": "e" * 40, "plugin_version": "1.2.3"})
    _record(tmp_path, as_of="halt")
    prior = _body(rd)
    assert prior["fires"][0]["engine_head"] == "a" * 40
    assert prior["fires"][0]["plugin_version"] == "unknown"
    prior["engine_receipts"][0]["plugin_version"] = "1.2.3"
    (rd / "usage.json").write_text(json.dumps(prior), encoding="utf-8")
    (rd / "engine-identity.jsonl").unlink()

    _record(tmp_path, as_of="manual")
    body = _body(rd)
    assert body["engine_receipts"] == []
    assert body["fires"] == [{"fire_id": "fire1", "engine_head": "unknown",
                              "source_stamp": "unknown", "plugin_version": "unknown"}]
    _fire(registry, repo, fire.stem, run_id=OTHER)
    _record(tmp_path, as_of="manual")
    assert _body(rd)["engine_receipts"] == []
    assert _body(rd)["fires"] == []


@pytest.mark.parametrize("bad", [{"fire_id": "other", "run_id": RUN}, None, "malformed"])
def test_unverifiable_registry_never_proves_a_unique_fire(tmp_path, bad):
    repo, registry = _identity_registry(tmp_path)
    _fire(registry, repo, "verified", run_id=RUN)
    (registry / "other.json").write_text(json.dumps(bad), encoding="utf-8")
    rd = _record_dir(tmp_path)
    _record(tmp_path)
    identity = _body(rd)
    assert identity["fire_id"] == "unknown"
    assert [entry["fire_id"] for entry in identity["fires"]] == ["verified"]


@pytest.mark.parametrize("limit", ["_MAX_REGISTRY_ENTRIES", "_REGISTRY_CPU_NS"])
def test_verified_hint_survives_incomplete_history(tmp_path, monkeypatch, limit):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "other", run_id=RUN)
    _fire(registry, repo, "direct", run_id=RUN)
    (rd / "fire-intake.json").write_text(json.dumps({"run_id": RUN, "fire_id": "direct"}), encoding="utf-8")
    monkeypatch.setattr(run_record.run_locate, limit, 0, raising=False)
    _record(tmp_path)
    identity = _body(rd)
    assert identity["fire_id"] == "direct" and not identity["fires_complete"]
    assert [entry["fire_id"] for entry in identity["fires"]] == ["direct"]


def test_oversized_member_cannot_establish_version_or_unique_membership(tmp_path, monkeypatch):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    _fire(registry, repo, "huge", run_id=RUN, padding="x" * 4096)
    _receipts(rd, {"stage_id": "work:C1", "fire_id": "direct", "engine_head": "a" * 40,
                   "data": "x" * 4096})
    monkeypatch.setattr(run_record.run_locate, "_MAX_RECORD_BYTES", 2048, raising=False)
    _record(tmp_path)
    identity = _body(rd)
    assert identity["fire_id"] == "unknown"
    assert identity["engine_receipts"] == []
    assert identity["fires"][0]["engine_head"] == "unknown"


@pytest.mark.parametrize("origin", ["fire-intake.json", "run-stage.json"])
def test_verified_hint_survives_an_unrelated_malformed_record(tmp_path, origin):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    _fire(registry, repo, "large", run_id=OTHER, padding="a" * (2 << 20))
    (registry / "broken.json").write_text("{", encoding="utf-8")
    (rd / origin).write_text(json.dumps({"run_id": RUN, "fire_id": "direct"}), encoding="utf-8")
    _record(tmp_path)
    identity = _body(rd)
    assert identity["fire_id"] == "direct"
    assert identity["fires_complete"] is False


def test_large_other_record_allows_complete_unhinted_identity(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    _fire(registry, repo, "large", run_id=OTHER, padding="a" * (2 << 20))
    identity = run_record.run_locate.run_identity(repo, _record_dir(tmp_path), RUN)
    assert identity["fires_complete"] is True
    assert identity["fire_id"] == "direct"


@pytest.mark.parametrize("owner", ["foreign", "missing", "same"])
def test_hint_distinguishes_foreign_unowned_and_same_run_conflicts(tmp_path, owner):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    (rd / "run-stage.json").write_text(json.dumps({"fire_id": "direct"}), encoding="utf-8")
    if owner == "foreign":
        foreign = tmp_path / "foreign"
        (foreign / ".git").mkdir(parents=True)
        _fire(registry, foreign, "second", run_id=RUN)
    elif owner == "missing":
        (registry / "second.json").write_text(
            json.dumps({"fire_id": "second", "run_id": RUN}), encoding="utf-8")
    else:
        _fire(registry, repo, "second", run_id=RUN)
    identity = run_record.run_locate.run_identity(repo, rd, RUN)
    assert identity["fire_id"] == ("direct" if owner == "foreign" else "unknown")
    assert identity["fires_complete"] is (owner == "same")


def test_unregistered_hint_is_not_a_fire_receipt(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    (rd / "fire-intake.json").write_text(json.dumps({"run_id": RUN, "fire_id": "ghost"}), encoding="utf-8")
    registry.rmdir()
    identity = run_record.run_locate.run_identity(repo, rd, RUN)
    assert identity["fire_id"] == "unknown" and identity["fires"] == []
    assert identity["fires_complete"] is False


def test_unhinted_scan_checks_newest_first_and_reports_partial_history(tmp_path, monkeypatch):
    import os

    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    old = _fire(registry, repo, "old", run_id=OTHER)
    os.utime(old, (1, 1))
    _fire(registry, repo, "recent", run_id=RUN)
    locate = run_record.run_locate
    original = locate._identity_json
    reads = []

    def read(path, *args):
        if Path(path).parent == registry:
            reads.append(Path(path).name)
        return original(path, *args)

    monkeypatch.setattr(locate, "_identity_json", read)
    monkeypatch.setattr(locate.time, "thread_time_ns", lambda: len(reads) * locate._REGISTRY_CPU_NS)
    identity = locate.run_identity(repo, rd, RUN)
    assert reads == ["recent.json"]
    assert identity["fire_id"] == "unknown" and identity["fires_complete"] is False
    assert [f["fire_id"] for f in identity["fires"]] == ["recent"]


def test_readable_unrelated_fire_is_skipped_before_parsing(tmp_path, monkeypatch):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    _fire(registry, repo, "unrelated", run_id=OTHER, padding="a" * (2 << 20))
    original = json.loads

    def loads(raw, *args, **kwargs):
        if isinstance(raw, (bytes, str)) and len(raw) > (2 << 20):
            pytest.fail("decoded an unrelated fire")
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)
    identity = run_record.run_locate.run_identity(repo, rd, RUN)
    assert identity["fire_id"] == "direct" and identity["fires_complete"] is True


def test_escaped_run_name_does_not_hide_another_match(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    path = _fire(registry, repo, "second", run_id=RUN)
    path.write_text(path.read_text().replace(RUN, r"\u0061" + RUN[1:]), encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({"fire_id": "direct"}), encoding="utf-8")
    identity = run_record.run_locate.run_identity(repo, rd, RUN)
    assert identity["fire_id"] == "unknown" and identity["fires_complete"] is True
    assert [entry["fire_id"] for entry in identity["fires"]] == ["direct", "second"]


def test_run_identity_does_not_spawn(tmp_path, monkeypatch):
    import subprocess

    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("identity lookup created a process")

    monkeypatch.setattr(subprocess, "Popen", unexpected_spawn)
    body = {}
    run_record._enrich_identity(repo, rd / "usage.json", RUN, body)
    assert body["fire_id"] == "direct"


def test_conflicting_intake_never_selects_a_different_fire(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "old", run_id=OTHER)
    _fire(registry, repo, "other", run_id=RUN)
    (rd / "fire-intake.json").write_text(json.dumps({"run_id": RUN, "fire_id": "old"}), encoding="utf-8")
    _record(tmp_path)
    assert _body(rd)["fire_id"] == "unknown"


def test_unbounded_child_lists_cannot_prove_membership(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "direct", run_id=RUN)
    _fire(registry, repo, "huge", run_id=OTHER, child_workflows=["other"] * 128 + [f"scratch/warp/{RUN}.workflow.mjs"])
    _record(tmp_path)
    assert _body(rd)["fire_id"] == "unknown"


def test_identity_multiple_fires_exact_membership(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    original = _fire(registry, repo, "old", run_id=RUN, plugin_dir="/installed/4.2")
    import os

    os.utime(original, (1, 1))
    for n in range(70):
        _fire(registry, repo, f"other{n}", run_id=OTHER)
    script = repo / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    _fire(registry, repo, "child", run_id=OTHER, child_workflows=[script.as_posix().replace("/", "\\")])
    _fire(registry, repo, "collision", run_id=OTHER,
          child_workflows=[str(repo / "unrelated" / script.name)])
    foreign = tmp_path / "foreign"
    (foreign / ".git").mkdir(parents=True)
    _fire(registry, foreign, "foreign", run_id=RUN)
    _receipts(rd, {"stage_id": "work:C1", "engine_head": "a" * 40, "source_stamp": "b" * 40},
              {"stage_id": "work:C2", "engine_head": "c" * 40, "source_stamp": "b" * 40},
              {"run_id": OTHER, "stage_id": "work:C3", "engine_head": "d" * 40})
    _record(tmp_path, as_of="halt")
    body = _body(rd)
    assert body["fire_id"] == "unknown"
    assert [row["fire_id"] for row in body["fires"]] == ["child", "old"]
    assert [row["engine_head"] for row in body["engine_receipts"]] == ["a" * 40, "c" * 40]
    assert body["engine_head"] == body["plugin_version"] == "unknown"


def test_identity_explicit_fire_receipts_do_not_bleed_across_fires(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    for fire_id in ("f1", "f2"):
        _fire(registry, repo, fire_id, run_id=RUN)
    _receipts(rd, {"stage_id": "work:C1", "fire_id": "f1", "engine_head": "a" * 40,
                   "source_stamp": "b" * 40},
              {"stage_id": "work:C1", "fire_id": "f1", "engine_head": "c" * 40,
                   "source_stamp": "b" * 40},
              {"stage_id": "work:C1", "fire_id": "f2", "engine_head": "d" * 40})
    _record(tmp_path, as_of="halt")
    first, second = _body(rd)["fires"]
    assert first["engine_head"] == "unknown" and first["source_stamp"] == "b" * 40
    assert second["engine_head"] == "d" * 40 and second["source_stamp"] == "unknown"


@pytest.mark.parametrize("failure", ["figures", "identity", "malformed"])
def test_identity_is_best_effort_on_terminal_writes(tmp_path, monkeypatch, failure):
    repo, registry = _identity_registry(tmp_path)
    rd = _record_dir(tmp_path)
    _fire(registry, repo, "fire1", run_id=RUN)

    def boom(*args):
        raise RuntimeError("test error")

    if failure == "figures":
        monkeypatch.setattr(run_record, "_figures", boom)
    elif failure == "identity":
        monkeypatch.setattr(run_record.run_locate, "run_identity", boom)
    else:
        (rd / "engine-identity.jsonl").write_bytes(b"\xff")
    result = _record(tmp_path, as_of="halt")
    body = _body(rd)
    assert result["written"] and body["usage_reason"] == result["reason"]
    assert body["as_of"] == "halt" and body["engine_head"] == "unknown"
    assert body["fire_id"] == ("unknown" if failure == "identity" else "fire1")
    if failure == "figures":
        assert "usage scan failed" in body["usage_reason"]


def test_identity_linked_worktree_and_distinct_clone(tmp_path):
    repo, registry = _identity_registry(tmp_path)
    linked = tmp_path / "linked"
    linked.mkdir()
    private = repo / ".git" / "worktrees" / "linked"
    private.mkdir(parents=True)
    (private / "commondir").write_text("../..", encoding="utf-8")
    (linked / ".git").write_text(f"gitdir: {private}", encoding="utf-8")
    _fire(registry, repo, "fire1", run_id=RUN)
    for root, expected in ((linked, "fire1"), (tmp_path / "clone", "unknown")):
        rd = root / RECORD_DIR_ROOT / RUN
        rd.mkdir(parents=True)
        if root != linked:
            (root / ".git").mkdir()
        run_record.record(root, RUN, figures_as_of="halt")
        assert _body(rd)["fire_id"] == expected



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
