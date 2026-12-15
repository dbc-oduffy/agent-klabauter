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


def _halted_with_live_token(repo: Path, run_id: str, footprint) -> None:
    _live_footprint_only(repo, run_id, footprint)
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")


def _count_probes(monkeypatch: pytest.MonkeyPatch, answers=None, fixed=None) -> list:
    """Wrap `_probe_liveness`: the list receives each probed run id; the verdict is `fixed`, else the next of `answers`, else the real probe."""
    probed: list = []
    real = co_tenant_owner._probe_liveness

    def probe(root, run_id):
        probed.append(run_id)
        if fixed is not None:
            return fixed
        return answers.pop(0) if answers else real(root, run_id)

    monkeypatch.setattr(co_tenant_owner, "_probe_liveness", probe)
    return probed


def test_inside_a_scope_a_runs_liveness_is_probed_once_across_the_claim_index_and_foreign_untracked(repo, monkeypatch) -> None:
    from coordinator_core.git import call_io_scope

    _halted_with_live_token(repo, B, [B_UNTRACKED_TEST])
    probed = _count_probes(monkeypatch, fixed=co_tenant_owner.LIVE)

    with call_io_scope.call_io_scope():
        assert co_tenant_owner._claim_index(repo, A) == {B_UNTRACKED_TEST: (B,)}
        found = co_tenant_owner.foreign_untracked(repo, A, [B_UNTRACKED_TEST])
        co_tenant_owner.claimant_states(repo, [B])

    assert found[B_UNTRACKED_TEST]["owner"] == B
    assert probed == [B]


def test_outside_a_scope_every_liveness_call_probes(repo, monkeypatch) -> None:
    _halted_with_live_token(repo, B, [B_UNTRACKED_TEST])
    probed = _count_probes(monkeypatch)

    co_tenant_owner.holder_liveness(repo, B)
    co_tenant_owner.holder_liveness(repo, B)

    assert probed == [B, B]


def test_a_fresh_liveness_read_re_probes_inside_a_scope_and_a_plain_one_keeps_the_first_answer(repo, monkeypatch) -> None:
    from coordinator_core.git import call_io_scope

    probed = _count_probes(monkeypatch, [co_tenant_owner.LIVE, co_tenant_owner.NOT_LIVE])

    with call_io_scope.call_io_scope():
        assert co_tenant_owner.holder_liveness(repo, B) == co_tenant_owner.LIVE
        assert co_tenant_owner.holder_liveness(repo, B) == co_tenant_owner.LIVE
        assert co_tenant_owner.holder_liveness(repo, B, fresh=True) == co_tenant_owner.NOT_LIVE

    assert probed == [B, B]


def test_the_park_recheck_reads_liveness_fresh_so_an_owner_that_halted_after_the_first_read_is_not_waited_on(repo, monkeypatch) -> None:
    from types import SimpleNamespace

    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import stage_wait

    _halted_with_live_token(repo, B, [B_UNTRACKED_TEST])
    probed = _count_probes(monkeypatch, [co_tenant_owner.LIVE, co_tenant_owner.NOT_LIVE])
    monkeypatch.setattr(stage_wait, "park", lambda *a, **k: {"parked": True})
    monkeypatch.setattr(stage_wait, "clear", lambda *a, **k: None)
    monkeypatch.setattr(co_tenant_owner.run_token, "is_live", lambda *_a: False)
    exc = SimpleNamespace(peer=B_UNTRACKED_TEST)

    with call_io_scope.call_io_scope():
        assert co_tenant_owner.holder_liveness(repo, B) == co_tenant_owner.LIVE
        assert co_tenant_owner._park_behind(repo, A, B, exc) is False

    assert probed == [B, B]
