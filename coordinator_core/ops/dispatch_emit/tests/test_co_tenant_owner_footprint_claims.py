"""A live run's staged manifest footprint claims its paths even when its own-edits journal names none."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import (
    clean_overlay_verify as cov,
    co_tenant_owner,
    halted_withheld_index,
    live_run_index,
    own_edit_journal,
    run_token,
    test_reach,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

A = "ask-20261209T100000-aaaaaa"
B = "ask-20261209T101000-bbbbbb"
H = "ask-20261209T102000-cccccc"
MY_SOURCE = "coordinator/bin/mine.py"
B_TRACKED_TEST = "coordinator/bin/tests/test_b_tracked.py"
B_UNTRACKED_TEST = "coordinator/bin/tests/test_b_untracked.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(test_reach, "_tracked", lambda _root: frozenset({MY_SOURCE, B_TRACKED_TEST}))
    return root


def _live_footprint_only(repo: Path, run_id: str, footprint) -> None:
    run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=f"sess-{run_id}")
    live_run_index.stage(repo, run_id, list(footprint), time.time())


def test_a_live_peers_footprint_claims_paths_its_own_edits_journal_never_named(repo) -> None:
    _live_footprint_only(repo, B, [B_TRACKED_TEST, B_UNTRACKED_TEST])
    assert own_edit_journal.entries(record_dir(repo, B)) == {}

    claims = co_tenant_owner._claim_index(repo, A)

    assert claims[B_TRACKED_TEST] == (B,)
    assert claims[B_UNTRACKED_TEST] == (B,)
    assert co_tenant_owner._claimants_of(repo, A, B_UNTRACKED_TEST) == [B]


def test_the_overlay_excludes_a_peers_untracked_footprint_test_as_foreign_untracked(repo, monkeypatch) -> None:
    _live_footprint_only(repo, B, [B_TRACKED_TEST, B_UNTRACKED_TEST])
    seen: dict = {}

    def fake(root, run_id, sha, seeds, *rest):
        seen["seeds"] = tuple(seeds)
        return cov.OverlayVerdict("green", "ok", tuple(seeds))

    monkeypatch.setattr(cov, "_verify_seeds", fake)
    outcome = cov.verify(repo, A, "a" * 40, [B_TRACKED_TEST, B_UNTRACKED_TEST], touched=[MY_SOURCE])

    assert B_UNTRACKED_TEST not in seen["seeds"]
    assert outcome.foreign_untracked == (B_UNTRACKED_TEST,)
    found = co_tenant_owner.foreign_untracked(repo, A, [B_UNTRACKED_TEST])
    assert found == {B_UNTRACKED_TEST: {"owner": B, "state": "live", "cause": "foreign_untracked"}}


def test_the_runs_own_footprint_is_never_its_own_claim(repo) -> None:
    _live_footprint_only(repo, A, [MY_SOURCE])
    assert co_tenant_owner._claim_index(repo, A) == {}


def test_a_halted_runs_declared_footprint_alone_is_not_a_claim(repo) -> None:
    rd = record_dir(repo, H)
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"footprint": [B_UNTRACKED_TEST]}), encoding="utf-8")
    assert halted_withheld_index.entries(repo).get(H) is None
    assert co_tenant_owner._claim_index(repo, A) == {}
