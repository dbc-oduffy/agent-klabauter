"""dispatch.ask_stage judges the pre-planning research belt in process before it stages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.ask_stage_blocks import AskStageError
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_stage import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _plugin
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _basis, _found

RUN = "warp-2026-12-04-belt-fold-aaaaaa"
SIZING = "state/sizings/s.yaml"
STAGED = "staged-sentinel"
PROVIDER = "alpha-plug"
FOUND_AGENT = f"{PROVIDER}:scout"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / "state/sizings").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / SIZING).write_text("estimate:\n  tshirt: M\n", encoding="utf-8")
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: False)

    def _stage(*_a, **_k):
        raise AskStageError(STAGED)

    monkeypatch.setattr(ask_stage, "stage", _stage)
    return root


def _declare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path / "plugins", PROVIDER)])


def _stage_call(repo: Path) -> dict:
    params = {"run_id": RUN, "sizing_path": SIZING, "writes": ["Source/Hook.cpp"]}
    return ask_stage._handler(params, repo_root=repo)


def _put_output(repo: Path, *, found: bool, basis: bool = True) -> None:
    base = repo / "state/warp" / RUN / "pre-planning" / PROVIDER
    base.mkdir(parents=True, exist_ok=True)
    if found:
        (base / "research-found-material.json").write_text(json.dumps(_found(agent=FOUND_AGENT, sizing=SIZING)))
    if basis:
        (base / "corpus-basis.md").write_text(_basis())


def test_missing_provider_basis_halts_the_stage_with_output_missing(repo, tmp_path, monkeypatch):
    _declare(monkeypatch, tmp_path)
    _put_output(repo, found=True, basis=False)
    reply = _stage_call(repo)
    belt = reply["research_belt"]
    assert belt["verdict"] == "research_belt" and reply["error"] == belt["message"]
    assert belt["cause"] == "output_missing" and belt["plugin"] == PROVIDER
    assert STAGED not in json.dumps(reply)
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker and marker["status"] == halted_run.STATUS_HALTED


def test_absent_found_material_is_the_gates_skipped_row_not_a_halt(repo, tmp_path, monkeypatch):
    _declare(monkeypatch, tmp_path)
    _put_output(repo, found=False, basis=False)
    assert _stage_call(repo) == {"error": STAGED}


def test_valid_provider_output_publishes_the_basis_and_stages(repo, tmp_path, monkeypatch):
    _declare(monkeypatch, tmp_path)
    _put_output(repo, found=True)
    reply = _stage_call(repo)
    assert reply == {"error": STAGED}
    assert (repo / "state/warp" / RUN / "corpus-basis.md").is_file()


def test_no_provider_and_no_mandatory_slot_goes_straight_to_staging_and_writes_nothing(repo, monkeypatch):
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    reply = _stage_call(repo)
    assert reply == {"error": STAGED}
    assert not (repo / "state/warp" / RUN / "corpus-basis.md").exists()
    assert not (record_dir(repo, RUN) / halted_run.HALTED_FILE).exists()


def test_a_mandatory_slot_with_no_provider_halts_declaration_missing(repo, monkeypatch):
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    monkeypatch.setattr(ue_mandatory_belt, "mandatory_slots", lambda *_a, **_k: {research_belts.SLOT_PRE_PLANNING})
    reply = _stage_call(repo)
    belt = reply["research_belt"]
    assert belt["verdict"] == "research_belt" and belt["cause"] == "declaration_missing"
    assert belt["slot"] == research_belts.SLOT_PRE_PLANNING
