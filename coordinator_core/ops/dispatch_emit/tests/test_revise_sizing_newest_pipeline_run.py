"""workflow.revise {sizing} resolves to the sizing's newest pipeline-research run and keeps a halted run's note for the refire."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT as DIR
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER, revisions_rel

SIZING = "state/sizings/2026-12/x.yaml"
OLDER = "pipeline-research-20261201T152428-a4edbd"
NEWER = "pipeline-research-20261201T210745-a4edbd"
REFIRE = "pipeline-research-20261201T220000-4ea1fb"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _emit(root: Path, run_id: str, mtime: int) -> None:
    d = root / DIR
    d.mkdir(parents=True, exist_ok=True)
    script = d / f"{run_id}.workflow.mjs"
    script.write_text(f'// {MARKER}\nresearch.close({{"sizing": {json.dumps(SIZING)}}})\n', encoding="utf-8")
    (d / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    os.utime(script, (mtime, mtime))


def _halt_through_gate(root: Path, run_id: str) -> None:
    reply = gate._handler(
        {"run_id": run_id, "slot": "pre-planning", "sizing": SIZING,
         "providers": [{"plugin": "game-dev", "agent_type": "game-dev:x", "missing": True}]},
        repo_root=root,
    )
    assert reply["verdict"] == "research_belt"
    assert (root / DIR / run_id / "halted.md").is_file()


def _finish(root: Path, run_id: str) -> None:
    (root / DIR / run_id).mkdir(parents=True, exist_ok=True)
    (root / DIR / run_id / "finished.md").write_text("done", encoding="utf-8")


def _revise(root: Path, **params) -> dict:
    return rl._handler({"sizing": SIZING, **params}, repo_root=root)


def test_halted_newest_run_wins_over_unmarked_older_run(repo: Path) -> None:
    _emit(repo, OLDER, 1000)
    _emit(repo, NEWER, 2000)
    _halt_through_gate(repo, NEWER)
    reply = _revise(repo, note="halt diagnosis")
    assert reply["ok"] is True and reply["run_id"] == NEWER
    assert reply["run_live"] is False and reply["delivered"] is False
    assert reply["pipeline_kept_for_refire"] is True and reply["next"]["kind"] == "refire"
    assert "halt diagnosis" in (repo / revisions_rel(NEWER)).read_text(encoding="utf-8")
    assert not (repo / revisions_rel(OLDER)).exists()


def test_finished_newest_run_replies_not_live_not_delivered(repo: Path) -> None:
    _emit(repo, OLDER, 1000)
    _emit(repo, NEWER, 2000)
    _finish(repo, NEWER)
    reply = _revise(repo, note="late note")
    assert reply["ok"] is True and reply["run_id"] == NEWER
    assert reply["run_live"] is False and reply["delivered"] is False
    assert "pipeline_kept_for_refire" not in reply
    assert not (repo / revisions_rel(NEWER)).exists() and not (repo / revisions_rel(OLDER)).exists()


def test_newer_live_run_gets_the_revision_never_the_older(repo: Path) -> None:
    _emit(repo, OLDER, 1000)
    _emit(repo, NEWER, 2000)
    reply = _revise(repo, note="narrow to cell A")
    assert reply["ok"] is True and reply["run_id"] == NEWER and reply["delivered"] is True
    assert reply["revisions"] == revisions_rel(NEWER)
    assert "narrow to cell A" in (repo / revisions_rel(NEWER)).read_text(encoding="utf-8")
    assert not (repo / revisions_rel(OLDER)).exists()


def test_halted_note_is_carried_into_the_refire_revisions_file(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit.op import _carry_halted_revisions_once
    from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
    from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _structured

    _emit(repo, OLDER, 1000)
    _emit(repo, NEWER, 2000)
    _halt_through_gate(repo, NEWER)
    assert _revise(repo, note="belt cap diagnosis")["pipeline_kept_for_refire"] is True
    manifest, inputs, schedule = _structured()
    compose_chain_script(
        [(manifest, inputs, schedule)], run_id=REFIRE, agent_type_host=None,
        next_action={"op": "research.close", "params": {"sizing": SIZING}}, repo_root=str(repo),
    )
    assert not (repo / revisions_rel(REFIRE)).exists()
    _carry_halted_revisions_once(repo, SIZING, manifest.pipeline, REFIRE)
    carried = (repo / revisions_rel(REFIRE)).read_text(encoding="utf-8")
    assert f"carried from {NEWER}" in carried and "belt cap diagnosis" in carried
