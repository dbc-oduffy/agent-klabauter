"""A markerless successor still planning (run-stage `minted` + `plan_started_at`) or under a live fire counts as live for revise."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_revise_superseded_resolves_successor import (  # noqa: F401
    NEW, OLD, _repo, _runner_not_disproven, _supersede,
)


def _stage(root: Path, stage: dict) -> None:
    (record_dir(root, NEW) / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def test_minted_successor_with_plan_started_at_is_live(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _supersede(root, (NEW,))
    _stage(root, {"stage": "minted", "plan_started_at": "2026-12-18T11:08:52Z"})
    assert rl._superseded_successor(root, OLD) == (NEW, None)


def test_minted_shell_successor_is_not_live(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _supersede(root, (NEW,))
    _stage(root, {"stage": "minted"})
    succ, refusal = rl._superseded_successor(root, OLD)
    assert succ is None and "no active successor" in refusal


def test_minted_successor_under_a_live_fire_is_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _supersede(root, (NEW,))
    _stage(root, {"stage": "minted"})
    monkeypatch.setattr(halted_run, "fire_live", lambda _r, name, since=None: name == NEW)
    assert rl._superseded_successor(root, OLD) == (NEW, None)
