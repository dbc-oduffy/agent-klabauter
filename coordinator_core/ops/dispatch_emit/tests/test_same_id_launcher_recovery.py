"""A run whose same-ID launcher never fired and left its marker `resumed` (stage `staged`, no fire, no successor) reads
resumable, `dispatch.resume_paused` re-arms it, and `dispatch.minted_run` abandon retires the launcher only, keeping
the plan, `run.json` lineage and the staged bodies."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import (
    ask_staged_prompts, halt_pauses, halt_resume_build, halt_resume_record, halted_run, minted_run, run_terminality,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.timeout(120)


def _age(rd: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(rd / halted_run.HALTED_FILE, (stamp, stamp))


@pytest.fixture
def wedged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fx.Parked:
    monkeypatch.setattr(fx.hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    parked = fx.parked_run(tmp_path / "repo")
    assert halted_run.mark_resumed(parked.rd)
    write_run_stage_at(parked.rd, "staged", session_id=fx.SESSION)
    halt_resume_record.stage_refire_record(parked.rd, parked.rd / "launcher.mjs", "launcher", None, time.time())
    _age(parked.rd, warp_live.MINTED_RUNNER_GRACE_SECONDS + 60)
    return parked


def _stub_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def test_a_self_resumed_run_with_no_fire_and_no_successor_reads_wedged_though_a_session_holds_it(wedged):
    assert halted_run.resumed_marker_is_wedged(wedged.rd, wedged.repo) is True


def test_the_wedge_waits_out_the_launch_grace(wedged):
    _age(wedged.rd, 5)
    assert halted_run.self_resumed_never_fired(wedged.rd, wedged.repo) is False


def test_a_live_fire_is_not_a_wedge(wedged, monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert halted_run.self_resumed_never_fired(wedged.rd, wedged.repo) is False


def test_a_fire_attached_stage_is_not_a_wedge(wedged):
    stage = json.loads((wedged.rd / "run-stage.json").read_text(encoding="utf-8"))
    stage["fire_id"] = "fire-1"
    (wedged.rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    assert halted_run.self_resumed_never_fired(wedged.rd, wedged.repo) is False


def test_a_launched_successor_is_not_a_wedge(wedged):
    successor = "warp-2026-12-17-samid-20261217T020000-bbbbbb"
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    ledger.start(wedged.repo, successor, resumed_from=wedged.run_id)
    write_run_stage_at(record_dir(wedged.repo, successor), "staged", session_id=fx.SESSION)
    assert halted_run.self_resumed_never_fired(wedged.rd, wedged.repo) is False


def test_run_terminality_reads_it_resumable_never_resumed_by_a_successor(wedged):
    verdict = run_terminality._handler({"run_id": wedged.run_id}, wedged.repo)
    assert verdict["resumable"] is True and verdict["terminal"] is False, verdict
    assert "successor" not in verdict["reason"]


def test_resume_paused_re_arms_the_halt_keeping_plan_and_lineage(wedged, monkeypatch):
    _stub_compose(monkeypatch)
    reply = halt_pauses.resume_paused({"run_id": wedged.run_id}, wedged.repo)
    assert reply["exit_code"] == 0, reply
    marker = fx.marker(wedged)
    assert marker["status"] == "halted" and marker["halted"] == "parked" and marker["plan"] == wedged.plan_rel


def test_abandon_dry_run_is_admitted_and_writes_nothing(wedged):
    out = minted_run._handler({"run_id": wedged.run_id, "action": "abandon", "dry_run": True}, wedged.repo)
    assert out["ok"] is True and out["refusal"] is None, out
    assert fx.marker(wedged)["status"] == "resumed"


def test_abandon_retires_the_launcher_and_keeps_plan_lineage_bodies_and_the_run(wedged):
    out = minted_run._handler({"run_id": wedged.run_id, "action": "abandon"}, wedged.repo)
    assert out["ok"] is True and out["refusal"] is None, out
    assert "launcher" in out["note"]
    assert not (wedged.rd / halt_resume_record.REFIRE_PENDING_FILE).exists()
    assert fx.marker(wedged)["status"] == "halted" and fx.marker(wedged)["halted"] == "parked"
    assert (wedged.repo / wedged.plan_rel).is_file()
    run_json = json.loads((wedged.rd / "run.json").read_text(encoding="utf-8"))
    assert run_json["resumed_from"] == fx.PARENT_RUN and run_json["chain_parent"] == fx.CHAIN_PARENT
    ask_staged_prompts.verify(wedged.rd)


def test_abandon_of_a_run_a_fire_hosts_is_still_refused(wedged, monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    out = minted_run._handler({"run_id": wedged.run_id, "action": "abandon", "dry_run": True}, wedged.repo)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED), out
