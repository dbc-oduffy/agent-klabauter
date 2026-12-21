"""workflow.revise on a minted-only, never-started run is not live because a parent holds the sizing token."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

CHILD = "warp-2026-12-20-child-20261220T204523-fa4276"
PARENT = "ask-20261220T204423-14b09d"
REL = "state/sizings/2026-12-20-parent-token.yaml"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, CHILD)
    rl.bind(tmp_path, CHILD, REL, ask_text="a raw ask")
    rl.start(tmp_path, PARENT)
    (record_dir(tmp_path, PARENT) / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "plan_started_at": "2026-12-20T20:45:06Z"}), encoding="utf-8"
    )
    (record_dir(tmp_path, CHILD) / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    return tmp_path


def _parent_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda _r, _id: True)
    monkeypatch.setattr(run_token, "is_live", lambda _r, _id: False)
    monkeypatch.setattr(run_token, "live_records", lambda _r: iter([{"run_id": PARENT, "sizing_rel": REL}]))
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)


def _revise(root: Path) -> dict:
    return rl._handler({"run_id": CHILD, "verbatim": "also cover Windows"}, repo_root=root)


def test_minted_child_with_a_started_parent_token_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _parent_token(monkeypatch)
    assert rl._run_driven(root, CHILD, REL, False, run_token) is False
    out = _revise(root)
    assert out["run_live"] is False
    assert out["next"]


def test_started_child_with_a_parent_token_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _parent_token(monkeypatch)
    (record_dir(root, CHILD) / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "plan_started_at": "2026-12-20T20:50:00Z"}), encoding="utf-8"
    )
    assert rl._run_driven(root, CHILD, REL, False, run_token) is True
    assert _revise(root)["run_live"] is True


def test_minted_child_under_a_fire_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _parent_token(monkeypatch)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, run_id: run_id == CHILD)
    assert rl._run_driven(root, CHILD, REL, False, run_token) is True
