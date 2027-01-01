"""workflow.revise run_live needs a live owner: an unexpired token with no live session or fire is not live."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase
from coordinator_core.warm import live_runs

RUN = "ask-20261203T153551-55add3"
REL = "state/sizings/2026-12-03-needs-owner.yaml"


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
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    assert stamp_plan_phase(tmp_path, RUN)
    return tmp_path


def _own_token(monkeypatch: pytest.MonkeyPatch, *, session_id: object) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda _r, run_id: run_id == RUN)
    monkeypatch.setattr(run_token, "live_records", lambda _r: iter(()))
    monkeypatch.setattr(run_token, "_read_rec", lambda _r, run_id, **_k: {"run_id": run_id, "session_id": session_id})
    monkeypatch.setattr(rl, "_token_not_a_runner", lambda _r, _id: False)


def _revise(root: Path) -> dict:
    return rl._handler({"run_id": RUN, "verbatim": "also cover Windows"}, repo_root=root)


def test_unexpired_token_whose_session_is_dead_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _own_token(monkeypatch, session_id="dead-session")
    monkeypatch.setattr(live_runs, "owner_live", lambda _sid, memo=None: False)
    assert _revise(root)["run_live"] is False


def test_unexpired_token_with_no_session_witness_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _own_token(monkeypatch, session_id=None)
    assert _revise(root)["run_live"] is False


def test_unexpired_token_whose_session_is_live_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _own_token(monkeypatch, session_id="live-session")
    monkeypatch.setattr(live_runs, "owner_live", lambda sid, memo=None: sid == "live-session")
    assert _revise(root)["run_live"] is True
