"""Deferred-abandon markers live in `<engine_record_dir>/deferred-abandons/<run_id>.json`; an older engine's run-dir marker is still read and is adopted by name."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "warp-2026-12-01-home-20261201T120000-cccccc"
OTHER = "warp-2026-12-01-home-20261201T130000-dddddd"
SIZING = "state/sizings/2026-12-01-home.yaml"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / RECORD_DIR_ROOT / RUN).mkdir(parents=True)
    return tmp_path


def test_write_lands_in_the_marker_dir_not_the_run_dir(tmp_path):
    root = _repo(tmp_path)
    assert minted_run._write_deferred_abandon(root, RUN, "live-workflow", None)
    home = minted_run._deferred_dir(root)
    assert (home / f"{RUN}.json").is_file()
    assert not (root / RECORD_DIR_ROOT / RUN / minted_run.DEFERRED_MARKER).exists()
    assert minted_run.read_deferred_abandon(root, RUN)["witness"] == "live-workflow"


def test_clear_removes_the_file_then_the_empty_dir_and_keeps_a_dir_with_another_marker(tmp_path):
    root = _repo(tmp_path)
    minted_run._write_deferred_abandon(root, RUN, "live-workflow", None)
    minted_run._write_deferred_abandon(root, OTHER, "live-workflow", None)
    home = minted_run._deferred_dir(root)
    minted_run._clear_deferred_abandon(root, RUN)
    assert home.is_dir() and not (home / f"{RUN}.json").exists()
    minted_run._clear_deferred_abandon(root, OTHER)
    assert not home.exists()


def test_an_older_engines_run_dir_marker_is_read_then_adopted(tmp_path):
    root = _repo(tmp_path)
    old = root / RECORD_DIR_ROOT / RUN / minted_run.DEFERRED_MARKER
    old.write_text(json.dumps({"run_id": RUN, "witness": "live-emit-holder", "sizing_rel": SIZING}), encoding="utf-8")
    assert minted_run.read_deferred_abandon(root, RUN)["witness"] == "live-emit-holder"
    assert minted_run.adopt_legacy_deferred(root, [RUN, OTHER]) == 1
    assert not old.exists()
    assert (minted_run._deferred_dir(root) / f"{RUN}.json").is_file()
    assert minted_run.read_deferred_abandon(root, RUN)["witness"] == "live-emit-holder"
    assert minted_run.adopt_legacy_deferred(root, [RUN]) == 0


def test_a_marker_with_no_sizing_still_matches_every_sizing(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    home = minted_run._deferred_dir(root)
    home.mkdir(parents=True)
    (home / f"{RUN}.json").write_text(json.dumps({"run_id": RUN, "witness": "live-workflow"}), encoding="utf-8")
    monkeypatch.setattr(minted_run, "_stage_live", lambda r, run_id: True)
    held = minted_run.unreconciled_deferred_abandon_of_sizing(root, SIZING)
    assert held is not None and held["run_id"] == RUN
