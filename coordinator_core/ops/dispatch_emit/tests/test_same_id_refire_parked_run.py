"""A same-ID sizing refire (`fire:false`) of a run parked after plan leaves it resumable: its marker stays
`halted`/`parked`, its staged bodies still verify, and the supported ops resume or retire it keeping plan, lineage
and rows. Written failing at baseline; the cases pass as the fix rows land."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    abandoned_runs, ask_staged_prompts, halt_pauses, halt_resume_build, halted_run, minted_run, run_terminality,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stop_after_plan_live
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.timeout(120)


@pytest.fixture
def parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fx.Parked:
    monkeypatch.setattr(fx.hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    return fx.parked_run(tmp_path / "repo")


@pytest.fixture
def refired(parked: fx.Parked) -> fx.Refired:
    return fx.same_id_refire(parked.repo, parked.run_id)


def _stub_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def test_the_fixture_parks_the_run_before_any_refire(parked):
    assert fx.marker(parked)["status"] == "halted" and fx.marker(parked)["halted"] == "parked"
    ask_staged_prompts.verify(parked.rd)
    assert (parked.rd / "prompts" / "review-reverify.md").is_file()
    assert stop_after_plan_live(parked.rd)


def test_the_refire_mints_a_same_id_launcher_and_no_successor(refired, parked):
    assert [c.run_id for c in refired.children] == [parked.run_id], refired.envelope
    assert refired.children[0].emit_params.get("reserved_run_id") in (None, parked.run_id)


def test_the_refire_keeps_the_parked_marker_halted(refired, parked):
    assert fx.marker(parked)["status"] == "halted"
    assert fx.marker(parked)["halted"] == "parked"


def test_the_refire_leaves_the_staged_bodies_verifiable_and_unchanged(refired, parked):
    ask_staged_prompts.verify(parked.rd)
    assert ask_staged_prompts._read_manifest(parked.rd / "prompts") == parked.manifest


def test_run_terminality_reads_the_parked_run_never_resumed_by_a_successor(refired, parked):
    verdict = run_terminality._handler({"run_id": parked.run_id}, parked.repo)
    assert verdict["terminal"] is False, verdict
    assert "resumed by a successor run" not in verdict["reason"]


def test_resume_paused_composes_a_resume_of_the_refired_run(refired, parked, monkeypatch):
    _stub_compose(monkeypatch)
    reply = halt_pauses.resume_paused({"run_id": parked.run_id}, parked.repo)
    assert reply["exit_code"] == 0, reply
    assert Path(reply["script_path"]) == parked.rd / halt_resume_build.COMPOSED_SCRIPT_FILE


def test_abandon_dry_run_of_the_never_fired_same_id_launcher_is_admitted(refired, parked, monkeypatch):
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = minted_run._handler({"run_id": parked.run_id, "action": "abandon", "dry_run": True}, parked.repo)
    assert out["ok"] is True and out["refusal"] is None, out


def test_abandon_keeps_the_plan_the_run_json_lineage_and_the_staged_bodies(refired, parked, monkeypatch):
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = minted_run._handler({"run_id": parked.run_id, "action": "abandon"}, parked.repo)
    assert out["ok"] is True and out["refusal"] is None, out
    assert (parked.repo / parked.plan_rel).is_file()
    run_json = json.loads((parked.repo / "state" / "warp" / parked.run_id / "run.json").read_text(encoding="utf-8"))
    assert run_json["resumed_from"] == fx.PARENT_RUN and run_json["chain_parent"] == fx.CHAIN_PARENT
    ask_staged_prompts.verify(parked.rd)


def test_a_resumed_parked_run_consumes_its_plan_park(refired, parked, monkeypatch):
    _stub_compose(monkeypatch)
    reply = halt_pauses.resume_paused({"run_id": parked.run_id}, parked.repo)
    assert reply["exit_code"] == 0, reply
    assert not stop_after_plan_live(parked.rd)
