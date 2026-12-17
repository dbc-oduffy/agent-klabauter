"""co_tenant_owner.peer_hunk_runs names a resumed, unlanded peer declaring the path, drops a landed one and chain kin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token

PATH = "naked-vs-coordinator/config.py"
OTHER = "naked-vs-coordinator/arms.py"
RUN = "warp-model-pin-20261210T110000-bb2656"
PEER = "warp-coordinator-lean-arm-20261210T112452-6514f9"
SIZING = "state/sizings/2026-12/lean-arm-6514f9.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _resumed(repo: Path, run_id: str, writes=(PATH,), sizing: str = "") -> None:
    """A run re-armed after a halt: a fresh token, marker `resumed`, a staged manifest declaring `writes`."""
    run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=f"sess-{run_id}", sizing_rel=sizing or None)
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": list(writes)}]}), encoding="utf-8")


def _land(repo: Path, run_id: str) -> None:
    status = repo / "scratch" / "warp" / run_id / "sibling-status.json"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"status": "landed", "sha": "a" * 40}), encoding="utf-8")


def test_resumed_unlanded_peer_declaring_the_path_is_named(repo) -> None:
    _resumed(repo, PEER)
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=RUN) == (PEER,)


def test_resumed_peer_not_declaring_the_path_is_not_named(repo) -> None:
    _resumed(repo, PEER, writes=(OTHER,))
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=RUN) == ()


def test_resumed_peer_with_a_landed_sha_is_not_named(repo) -> None:
    _resumed(repo, PEER)
    _land(repo, PEER)
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=RUN) == ()


def test_chain_kin_resumed_peer_is_not_named_and_a_foreign_one_is(repo) -> None:
    kin = "warp-model-pin-20261210T113000-cc1234"
    run_token.mint(repo, RUN, "s.mjs", marker=True, session_id="sess-run", sizing_rel=SIZING)
    _resumed(repo, kin, sizing=SIZING)
    _resumed(repo, PEER)
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=RUN) == (PEER,)
