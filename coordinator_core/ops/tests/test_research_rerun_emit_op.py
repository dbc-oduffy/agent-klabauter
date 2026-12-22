"""research.rerun_emit: recomputes the dispatch.emit call from the run's recorded emit input, writes nothing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import research_rerun_emit_op as op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

SIZING = "state/sizings/2026-12/2026-12-20-goalnet-independent-evidence-audit-adf6d9.yaml"
RUN = "pipeline-research-20261220T011024-ead2b3"
OTHER = "pipeline-research-20261220T031000-3f6417"
PARENT = "ask-20261220T071623-9ac7ac"
_BAKED_PIPELINE_FORM = {"pipeline": "repo", "brief": "x/ask.md", "scratch_dir": "/old", "target_root": "/old"}


def _emit_run(root: Path, run_id: str, sizing: str = SIZING, baked: dict | None = None) -> None:
    base = root / RUN_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    close = {"sizing": sizing, "run_id": run_id, "rerun_emit": baked or _BAKED_PIPELINE_FORM}
    (base / f"{run_id}.workflow.mjs").write_text(f"close({json.dumps(close)})", encoding="utf-8")
    receipt = {
        "brief": f"{RUN_DIR_ROOT}/{run_id}/ask.md",
        "segments": [{"flags": {}, "lists": {}, "pipeline": "repo", "segment": "repo"}],
    }
    (base / f"{run_id}.workflow.mjs.emitted.json").write_text(json.dumps(receipt), encoding="utf-8")


def _journal(registry: Path, fire: str, run_id: str, emit_input: dict, mtime: float) -> None:
    import os

    path = registry / "headless" / fire / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    prompt = f"Run `coordinator-invoke dispatch.emit '{json.dumps(emit_input)}'` once."
    lines = [
        {"type": "agent", "id": "5", "prompt": prompt},
        {"type": "agent-response", "id": "5", "result": {"path": "p", "run_id": run_id}},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _hold(root: Path, run_id: str) -> None:
    rec = root / RECORD_DIR_ROOT / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "held.json").write_text(json.dumps({"holder_session": "s1"}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    registry = tmp_path / "fires"
    monkeypatch.setattr(op, "_fire_registry", lambda _root: registry)
    return tmp_path


def _call(root: Path, run_id: str = RUN) -> dict:
    return op._handler({"run_id": run_id}, root)


def test_registered_in_the_live_registry() -> None:
    import coordinator_core.ops  # noqa: F401
    from coordinator_core.ipc import _REGISTRY

    assert op.OP_KEY in _REGISTRY


def test_held_run_with_subjects_empty_returns_the_research_route_ignoring_the_baked_form(repo: Path) -> None:
    _emit_run(repo, RUN)
    _hold(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING, "subjects": [], "target_root": repo.as_posix()}, 1000)
    reply = _call(repo)
    assert reply["ok"] is True and reply["op"] == "dispatch.emit"
    assert reply["params"]["from_sizing"] == SIZING
    assert "pipeline" not in reply["params"] and reply["params"]["scratch_dir"].endswith(f"{RUN_DIR_ROOT}/{RUN}")
    assert reply["params"]["target_root"] == repo.as_posix()


def test_halted_run_is_eligible(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_run

    _emit_run(repo, RUN)
    pipeline_run.mark_halted(repo, RUN, "belt")
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING}, 1000)
    assert _call(repo)["params"]["from_sizing"] == SIZING


def test_run_neither_halted_nor_held_is_refused_and_unemitted_is_refused(repo: Path) -> None:
    _emit_run(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING}, 1000)
    with pytest.raises(CallerFacingValidationError, match="neither halted nor held"):
        _call(repo)
    with pytest.raises(CallerFacingValidationError, match="not an emitted"):
        _call(repo, "pipeline-research-20261220T000000-aaaaaa")
    with pytest.raises(CallerFacingValidationError, match="pipeline-research"):
        _call(repo, "ask-20261220T000000-aaaaaa")


def test_two_fires_under_one_parent_recompute_the_older_childs_own_input(repo: Path) -> None:
    for run in (RUN, OTHER):
        _emit_run(repo, run)
        _hold(repo, run)
    _journal(repo / "fires", "old", RUN, {"from_sizing": SIZING, "ask": "older ask", "chain_parent": PARENT}, 1000)
    _journal(repo / "fires", "new", OTHER, {"from_sizing": SIZING, "ask": "newer ask", "chain_parent": PARENT}, 2000)
    assert _call(repo, RUN)["params"]["ask"] == "older ask"
    assert _call(repo, OTHER)["params"]["ask"] == "newer ask"


def test_no_journal_naming_the_run_refuses_and_never_borrows_a_siblings_input(repo: Path) -> None:
    _emit_run(repo, RUN)
    _hold(repo, RUN)
    _journal(repo / "fires", "new", OTHER, {"from_sizing": SIZING, "chain_parent": PARENT}, 2000)
    with pytest.raises(CallerFacingValidationError, match="no fire journal records"):
        _call(repo)


def test_sizing_comes_from_the_childs_own_input_and_a_disagreeing_close_sizing_refuses(repo: Path) -> None:
    retry = "state/sizings/2026-12/2026-12-20-goalnet-midterm-evidence-audit-adf6d9.yaml"
    _emit_run(repo, RUN)
    _hold(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING}, 1000)
    assert _call(repo)["params"]["from_sizing"] == SIZING
    _journal(repo / "fires", "f1", RUN, {"from_sizing": retry}, 1000)
    with pytest.raises(CallerFacingValidationError, match="disagree"):
        _call(repo)


def test_subject_bearing_emit_has_no_rerun_form(repo: Path) -> None:
    _emit_run(repo, RUN)
    _hold(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING, "subjects": ["a"]}, 1000)
    with pytest.raises(CallerFacingValidationError, match="no re-run form"):
        _call(repo)


def test_the_owner_inputs_are_declared_and_a_run_with_no_sizing_refuses_them(repo: Path) -> None:
    assert {"revision_kinds", "question_source"} <= set(op._SCHEMA["properties"])
    _emit_run(repo, RUN, sizing="")
    _hold(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"ask": "x"}, 1000)
    with pytest.raises(CallerFacingValidationError, match="need a run emitted from a sizing"):
        op._handler({"run_id": RUN, "revision_kinds": {"revision-1": "question"}}, repo)


def test_the_op_writes_nothing(repo: Path) -> None:
    _emit_run(repo, RUN)
    _hold(repo, RUN)
    _journal(repo / "fires", "f1", RUN, {"from_sizing": SIZING}, 1000)
    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    _call(repo)
    assert sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*")) == before
