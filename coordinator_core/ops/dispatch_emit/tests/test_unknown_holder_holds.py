"""A holder that cannot be told reads as held, never as nobody: unknown run list, damaged marker, lost index marker."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_holder_lookup as lookup
from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index, land_run
from coordinator_core.git.commit import checkin_blob_sha
from coordinator_core.ops.dispatch_emit import (
    eviction_foreign, hunk_provenance, live_run_index, live_write_guard, measured_rev, peer_hunk_gate, run_hunk_claims, sibling_claims,
)
from coordinator_core.ops.dispatch_emit.halt_resume_record import STALLED

PATH = "pkg/held.py"
ASKER = "warp-x-20260101T000000-0a0a0a"


@pytest.fixture(autouse=True)
def _no_background_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "_start_rebuild", lambda root: None)


def _repo(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / PATH).write_text("dirty\n", encoding="utf-8")
    return root


def _name(n: int) -> str:
    return f"warp-x-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{n:06x}"


def _run(root: Path, n: int, path: str = PATH, status: str = "halted") -> str:
    run_id = _name(n)
    home = root / "state" / "warp" / run_id
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(json.dumps({"rows": [{"writes": [path]}]}), encoding="utf-8")
    halted_run._write(home, {"status": status, "run_artifacts": {"withheld": {path: "left in tree"}}})
    return run_id


def _corrupt(root: Path, n: int) -> str:
    run_id = _name(n)
    (root / "state" / "warp" / run_id).mkdir(parents=True)
    (root / "state" / "warp" / run_id / "halted.json").write_text("{not json", encoding="utf-8")
    return run_id


def _held(root: Path) -> dict:
    return land_run.foreign_halted_withheld(root, ASKER, None, [PATH])


def test_an_unknown_run_list_holds_the_path_until_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    root = _repo(tmp_path / "repo")
    holder = _run(root, 1)
    halted_withheld_index.rebuild(root)
    with monkeypatch.context() as patch:
        patch.setattr(live_run_index, "read", lambda *a, **k: STALLED)
        assert _held(root) == {PATH: land_run.UNREADABLE_HALT_RECORD}
        told: dict = {}
        held = land_run.foreign_halted_withheld(root, ASKER, None, [PATH], told)
    assert told == {land_run.HOLD_REASON: land_run.HOLDERS_UNKNOWN}
    # Bytes equal to the measured record free a named run's hold, never an unknown one.
    measured = {"blobs": {PATH: checkin_blob_sha(root, PATH)}}
    assert land_run._measured_released_holds(root, measured, held, told) == {}
    assert f"{land_run.HOLDERS_UNKNOWN}: {PATH}" in caplog.text
    assert _held(root) == {PATH: holder}


def test_terminal_commit_still_asks_for_live_holders_when_the_run_list_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda _r, _i, _p, paths: {p: land_run.UNREADABLE_HALT_RECORD for p in paths})
    monkeypatch.setattr(peer_hunk_gate, "unchanged_declared", lambda *a: set())
    monkeypatch.setattr(peer_hunk_gate, "_scan_holds", lambda *a: [])
    monkeypatch.setattr(peer_hunk_gate, "_co_tenant_holds", lambda *a: {})
    monkeypatch.setattr(peer_hunk_gate, "_live_sibling_holds", lambda _r, _i, _p, paths, *a: {p: "live-peer" for p in paths})
    held = peer_hunk_gate._landing_holds(root, None, ASKER, None, [PATH], [], [PATH], [PATH], None, [])
    assert held == {PATH: "live-peer"}


def test_eviction_keeps_known_holders_when_the_run_list_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    holder = _run(root, 1)
    monkeypatch.setattr(live_run_index, "read", lambda *a, **k: STALLED)
    assert eviction_foreign._claimant_ids(root, ASKER, PATH, {holder: True}) == [holder]


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("index_built", [True, False])
def test_the_full_scan_names_a_run_that_died_before_its_index_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index_built: bool,
) -> None:
    root = _repo(tmp_path / "repo")
    index = halted_withheld_index._dir(root)
    if index_built:
        (root / "state" / "warp").mkdir(parents=True)
        halted_withheld_index.rebuild(root)
    else:  # the index folder is there and no run ever was, so no rebuild can finish
        index.mkdir(parents=True)
        past = time.time() - 60
        os.utime(index, (past, past))
        assert halted_withheld_index.entries(root) == {}
    assert (index / halted_withheld_index.SENTINEL).exists() is index_built

    def killed(*_a, **_k) -> None:
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(halted_run, "_index_call", killed)
        patch.setattr(halted_withheld_index, "record_claim", killed)
        with pytest.raises(_Killed):
            _run(root, 1)
    [run_id] = os.listdir(root / "state" / "warp")
    assert _held(root) == {PATH: run_id}


def test_a_damaged_marker_without_a_token_holds_at_the_terminal_gate(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    bad = _corrupt(root, 1)
    assert bad not in sibling_claims._unlanded_run_ids(root, ASKER, None)
    assert peer_hunk_gate._live_sibling_holds(root, ASKER, None, [PATH], [PATH], None) == {}  # no later check holds it
    held = peer_hunk_gate._landing_holds(root, None, ASKER, None, [PATH], [], [PATH], [PATH], None, [])
    assert held == {PATH: land_run.UNREADABLE_HALT_RECORD}


def test_the_hold_of_a_damaged_marker_names_the_file_and_the_way_out(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    bad = _corrupt(root, 1)
    told: dict = {}
    land_run.foreign_halted_withheld(root, ASKER, None, [PATH], told)
    assert bad in told[land_run.HOLD_REASON] and "repair or restore it, then repeat" in told[land_run.HOLD_REASON]
    (root / "state" / "warp" / bad / "halted.json").write_text('{"status": "landed"}', encoding="utf-8")
    assert _held(root) == {}


def test_a_target_whose_by_path_marker_is_lost_is_not_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "repo")
    holder = _run(root, 1)
    halted_withheld_index.rebuild(root)
    (halted_withheld_index._marker_dir(root, PATH) / holder).unlink()
    monkeypatch.setattr(halted_hold_release, "still_held_by_index", lambda root, holders, *a, **k: dict(holders))
    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: {})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    assert land_run._split_free_targets(
        root, {PATH}, barred=(), session_id="s", rid=ASKER, script_path=None, plan_rel=None, run_base=None,
        minted_before=None, own_run_ids=(ASKER, None),
    ) == ([], {PATH: holder})


def test_an_unknown_run_list_lets_no_leg_drop_a_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(live_run_index, "read", lambda *a, **k: STALLED)
    monkeypatch.setattr(live_write_guard, "_head_lines", lambda *a: [b"a\n", b"b\n"])
    monkeypatch.setattr(run_hunk_claims, "_claimant_delta", lambda *a, absent_claims_all=False, **k: [(0, 1 << 62)] if absent_claims_all else None)
    monkeypatch.setattr(run_hunk_claims, "_foreign_spans", lambda *a: [])
    peers = live_write_guard._declaring_peers(root, ASKER, PATH)
    assert peers == [sibling_claims.LIVE_INDEX_UNAVAILABLE]
    merged, refusal = live_write_guard.merge_or_refuse(root, ASKER, PATH, b"a\nMINE\n", live_bytes=b"a\nPEER\n", peers=peers)
    assert merged is None and "overlaps 1 unlanded hunk" in refusal


def test_measured_rev_refuses_with_a_repeat_when_the_run_list_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(live_run_index, "read", lambda *a, **k: STALLED)
    monkeypatch.setattr(hunk_provenance, "_peer_owner", lambda *a: None)
    monkeypatch.setattr(hunk_provenance, "_parked_holder", lambda *a: None)
    monkeypatch.setattr(hunk_provenance.RunInvariants, "foreign_at_baseline", lambda self: {})
    with pytest.raises(measured_rev.MeasuredRevRefused, match="holder list unavailable, repeat"):
        measured_rev._undetermined_writers(root, ASKER, [PATH])
