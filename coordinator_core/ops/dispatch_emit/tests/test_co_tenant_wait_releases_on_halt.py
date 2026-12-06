"""A co-tenant wait never parks behind a run that holds a halt marker, even one whose token is still live."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, live_run_index, run_token, stage_wait

pytestmark = pytest.mark.complete

PEER = "coordinator_core/ops/dispatch_emit/run_order.py"
WAITER = "ask-20261121T100000-aaaaaa"
OWNER = "ask-20261121T101000-bbbbbb"
SIZING = "state/sizings/2026-11/x-aaaaaa.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _exc():
    return SimpleNamespace(importer="a.py", peer=PEER, symbol="run_order", module="coordinator_core.run_order", missing="module")


def _live_owner(repo: Path) -> None:
    run_token.mint(repo, OWNER, "s.mjs", marker=True, session_id="sess-owner")
    live_run_index.stage(repo, OWNER, [PEER], time.time())


def _mark(repo: Path, status: str) -> None:
    rd = repo / "state" / "warp" / OWNER
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")


@pytest.mark.parametrize("status", ["halted", "superseded"])
def test_a_path_owned_only_by_a_halted_run_never_parks_the_needer(repo, status: str) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    _live_owner(repo)
    _mark(repo, status)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and "parked" not in out
    assert stage_wait.read(repo, WAITER) is None


def test_a_live_unhalted_owner_still_parks_the_needer(repo) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    _live_owner(repo)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["parked"] == co_tenant_owner.PARKED and out["owner"] == OWNER
    assert [b for b in stage_wait.read(repo, WAITER)["blockers"]] == [OWNER]


def test_a_resumed_marker_still_parks_the_needer(repo) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    _live_owner(repo)
    _mark(repo, "resumed")
    assert co_tenant_owner.resolve(repo, WAITER, _exc())["parked"] == co_tenant_owner.PARKED
