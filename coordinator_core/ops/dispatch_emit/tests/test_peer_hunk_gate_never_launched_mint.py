"""A run minted and never launched, with no live owner, holds no co-declared path; a live run or live owner still holds."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_token, sibling_claims
from coordinator_core.ops.dispatch_emit.tests.test_peer_hunk_gate import OWN, PATH, SELF, _declare, repo  # noqa: F401 - fixture and helpers

pytestmark = pytest.mark.spawns_process

PEER = "run-b"


GONE = "9a9a0000-0000-4000-8000-00000000dead"


def _owned_peer(repo: Path, owner: str = SELF) -> None:
    rdir = _declare(repo, PEER, PATH)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": owner}), encoding="utf-8")
    run_token.mint(repo, PEER, "b.mjs", session_id=owner)


def test_a_launched_peer_still_holds(repo, monkeypatch) -> None:
    _owned_peer(repo)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: False)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, PEER)]


def test_a_never_launched_peer_with_a_live_owner_still_holds(repo, monkeypatch) -> None:
    _owned_peer(repo)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    assert sibling_claims.never_launched_unowned(repo, PEER) is False
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, PEER)]


def test_a_never_launched_peer_with_no_live_owner_holds_nothing(repo, monkeypatch) -> None:
    _owned_peer(repo, GONE)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    assert sibling_claims.never_launched_unowned(repo, PEER) is True
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []
