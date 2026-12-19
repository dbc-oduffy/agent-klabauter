"""stage_ancestry: snapshot/restore/retain/find over a run record dir."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import stage_ancestry as sa


def _seed(rec, manifest=b'{"m":1}', run_stage=b'{"stage":"staged"}', receipt=b'{"r":1}'):
    rec.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        (rec / "manifest.json").write_bytes(manifest)
    if run_stage is not None:
        (rec / "run-stage.json").write_bytes(run_stage)
    if receipt is not None:
        (rec / "stage-receipt.json").write_bytes(receipt)


def test_snapshot_reads_bytes_and_none_when_absent(tmp_path):
    _seed(tmp_path / "r", receipt=None)
    snap = sa.snapshot(tmp_path / "r")
    assert snap.manifest == b'{"m":1}'
    assert snap.run_stage == b'{"stage":"staged"}'
    assert snap.receipt is None


def test_restore_is_byte_identical_and_deletes_files_absent_at_snapshot(tmp_path):
    rec = tmp_path / "r"
    _seed(rec, receipt=None)
    snap = sa.snapshot(rec)
    (rec / "manifest.json").write_bytes(b"changed")
    (rec / "run-stage.json").unlink()
    (rec / "stage-receipt.json").write_bytes(b"new receipt")
    sa.restore(rec, snap)
    assert (rec / "manifest.json").read_bytes() == b'{"m":1}'
    assert (rec / "run-stage.json").read_bytes() == b'{"stage":"staged"}'
    assert not (rec / "stage-receipt.json").exists()


def test_retain_then_find_round_trips_and_dedupes(tmp_path):
    rec = tmp_path / "r"
    _seed(rec)
    snap = sa.snapshot(rec)
    path = sa.retain(rec, snap)
    assert path.parent.name == "stage-ancestry"
    assert path.name == f"{snap.manifest_sha256[:12]}.json"
    sa.retain(rec, snap)
    assert len(list(path.parent.glob("*.json"))) == 1
    got = sa.find(rec, snap.manifest_sha256[:12])
    assert got is not None
    assert (got.manifest, got.run_stage, got.receipt) == (snap.manifest, snap.run_stage, snap.receipt)


def test_find_at_twelve_or_more_characters_reads_one_file_and_lists_nothing(tmp_path, monkeypatch):
    rec = tmp_path / "r"
    _seed(rec)
    snap = sa.snapshot(rec)
    sa.retain(rec, snap)
    sa.retain(rec, sa.Snapshot(b'{"m":2}', None, None))
    monkeypatch.setattr(Path, "glob", lambda *a, **k: pytest.fail("the ancestry folder was listed"))
    for n in (12, 40, 64):
        got = sa.find(rec, snap.manifest_sha256[:n])
        assert got is not None and got.manifest == snap.manifest
    assert sa.find(rec, "0" * 12) is None
    assert sa.find(rec, "../" + snap.manifest_sha256[:12]) is None


def test_find_under_twelve_characters_lists_only_that_runs_folder(tmp_path):
    rec = tmp_path / "r"
    other = tmp_path / "other"
    _seed(rec)
    _seed(other, manifest=b'{"m":9}')
    snap = sa.snapshot(rec)
    sa.retain(rec, snap)
    sa.retain(other, sa.snapshot(other))
    got = sa.find(rec, snap.manifest_sha256[:6])
    assert got is not None and got.manifest == snap.manifest
    other_sha = sa.snapshot(other).manifest_sha256
    assert sa.find(rec, other_sha[:6]) is None


def test_find_refuses_unknown_and_short_prefix_and_retain_refuses_no_manifest(tmp_path):
    rec = tmp_path / "r"
    _seed(rec)
    snap = sa.snapshot(rec)
    sa.retain(rec, snap)
    assert sa.find(rec, "ffffffffffff") is None
    assert sa.find(rec, snap.manifest_sha256[:2]) is None
    assert sa.find(tmp_path / "none", "abcdef") is None
    try:
        sa.retain(rec, sa.Snapshot(None, None, None))
    except ValueError:
        pass
    else:
        raise AssertionError("retain accepted a snapshot with no manifest")


def test_hold_is_the_run_stage_lock_and_reentrant(tmp_path):
    rec = tmp_path / "r"
    _seed(rec)
    from coordinator_core.ops.dispatch_emit import ask_contract

    with sa.hold(rec):
        ask_contract.write_run_stage_at(rec, "staged")  # re-entrant: no deadlock
        other = threading.Thread(target=lambda: sa.snapshot(rec))
        other.start()
        other.join(0.3)
        assert other.is_alive()  # a peer is held out while we hold the lock
    other.join(5)
    assert not other.is_alive()
