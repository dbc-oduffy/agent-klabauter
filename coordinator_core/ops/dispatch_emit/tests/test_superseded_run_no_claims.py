"""sibling_run_claims: a superseded run claims nothing; the same run claims before supersession."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import halted_hold_release, run_token, sibling_claims
from coordinator_core.session import core as session_core

SELF = "5e1f0000-0000-4000-8000-0000000000b1"
OWN = "ask-own"
PATH = "other/b.py"


def _stamped(tag: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{tag}"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    return root


def _halted(repo: Path, run_id: str, status: str = "halted") -> Path:
    rdir = repo / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [PATH]}], "doc_writes": []}), encoding="utf-8"
    )
    target = repo / PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("dirty\n", encoding="utf-8")
    marker = {"status": status, "run_artifacts": {"withheld": {PATH: "left in tree"}}}
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    return rdir


def test_halted_run_claims_before_supersession_and_not_after(repo):
    run_id = _stamped("aaaaaa")
    rdir = _halted(repo, run_id)
    assert halted_hold_release.supersession_reason(repo, run_id) is None
    assert sibling_claims.sibling_run_claims(repo, OWN, [PATH]) == {PATH: run_id}
    marker = json.loads((rdir / "halted.json").read_text(encoding="utf-8"))
    marker["status"] = "superseded"
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert halted_hold_release.supersession_reason(repo, run_id) is not None
    assert sibling_claims.sibling_run_claims(repo, OWN, [PATH]) == {}
    assert run_id not in sibling_claims._unlanded_run_ids(repo, OWN)


def test_superseded_run_with_live_token_is_not_a_claimant(repo):
    run_id = _stamped("bbbbbb")
    _halted(repo, run_id, status="superseded")
    run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    assert run_id not in sibling_claims._unlanded_run_ids(repo, OWN)
    assert sibling_claims.sibling_run_claims(repo, OWN, [PATH]) == {}


def test_live_halted_peer_still_claims_alongside_superseded_one(repo):
    sup, live = _stamped("cccccc"), _stamped("dddddd")
    _halted(repo, sup, status="superseded")
    _halted(repo, live)
    assert sibling_claims.sibling_run_claims(repo, OWN, [PATH]) == {PATH: live}
