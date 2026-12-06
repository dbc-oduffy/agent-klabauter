"""`chained_child` finds a chained run live or not; `live_chained_child` keeps its liveness filter; `chain_start_handoff` shapes the start handoff."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.session import record_homes

PARENT = "ask-20261204T003000-aaaaaa"
CHILD = "warp-20261204-f5e729-20261204T003707-435a19"


def _child(repo: Path, name: str = CHILD, chain_parent: str = PARENT) -> None:
    home = Path(record_homes.home_dir(str(repo), "warp"))
    (home / name).mkdir(parents=True, exist_ok=True)
    d = repo / RECORD_DIR_ROOT / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"chain_parent": chain_parent}), encoding="utf-8")


def _script(repo: Path, name: str = CHILD, text: str = "// launcher child\n") -> str:
    rel = f"{RUN_DIR_ROOT}/{name}{minted_run.RUN_SCRIPT_SUFFIX}"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    return rel


def test_minted_unfired_child_is_found_but_not_live(tmp_path):
    _child(tmp_path)
    assert minted_run.chained_child(tmp_path, PARENT) == CHILD
    assert minted_run.live_chained_child(tmp_path, PARENT) is None


def test_live_child_still_found_by_live_chained_child(tmp_path, monkeypatch):
    _child(tmp_path)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, name: name == CHILD)
    assert minted_run.live_chained_child(tmp_path, PARENT) == CHILD
    assert minted_run.chained_child(tmp_path, PARENT) == CHILD


def test_no_child_returns_none(tmp_path):
    _child(tmp_path, chain_parent="ask-20261204T003000-bbbbbb")
    assert minted_run.chained_child(tmp_path, PARENT) is None
    assert minted_run.live_chained_child(tmp_path, PARENT) is None
    assert minted_run.chained_child(tmp_path / "empty", PARENT) is None


def test_handoff_shape_for_emitted_script(tmp_path):
    rel = _script(tmp_path)
    handoff = minted_run.chain_start_handoff(tmp_path, CHILD)
    assert handoff == {
        "status": "start_handoff", "run_id": CHILD, "script_path": rel,
        "fire_args": {"repoRoot": tmp_path.as_posix()},
    }


def test_handoff_prefers_reader_holding_script(tmp_path):
    rel = _script(tmp_path, text="const r = await workflow({});\n")
    assert minted_run.chain_start_handoff(tmp_path, CHILD)["script_path"] == rel


def test_handoff_none_without_script(tmp_path):
    assert minted_run.chain_start_handoff(tmp_path, CHILD) is None


def test_pending_child_is_minted_unfired_or_live_never_a_staged_dead_one(tmp_path, monkeypatch):
    _child(tmp_path)
    assert minted_run.pending_chained_child(tmp_path, PARENT) == CHILD
    (tmp_path / RECORD_DIR_ROOT / CHILD / "run-stage.json").write_text(
        json.dumps({"stage": "sizing", "staged_at": "2026-12-04T00:40:00Z"}), encoding="utf-8")
    assert minted_run.pending_chained_child(tmp_path, PARENT) is None
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, name: name == CHILD)
    assert minted_run.pending_chained_child(tmp_path, PARENT) == CHILD
