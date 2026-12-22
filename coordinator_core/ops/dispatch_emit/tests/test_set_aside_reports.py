"""set_aside_reports: the five restore verdicts, both adoption proofs and the record's refusals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import kept_work, requirements_ledger, row_returns
from coordinator_core.ops.dispatch_emit import set_aside_reports as sar

REPORT = ".coordinator-local/reports/p/C1.md"
ARCHIVE = ".coordinator-local/reports/p/C1.prior.md"
DONE = b"DONE: C1\r\n"


def _record_dir(root: Path, run_id: str = "r1") -> Path:
    path = root / "state/warp" / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _archive(root: Path, data: bytes = DONE) -> Path:
    path = root / ARCHIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _restore(root: Path, *dirs: Path, kept: bool = True) -> sar.Restored:
    return sar.restore(root, dirs, "C1", REPORT, kept=kept)


def _entry(rdir: Path) -> dict:
    return json.loads((rdir / sar.FILE).read_text(encoding="utf-8"))["rows"]["C1"]


def test_a_recorded_archive_is_restored_byte_for_byte_and_kept(tmp_path):
    rdir = _record_dir(tmp_path)
    archive = _archive(tmp_path)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    assert _restore(tmp_path, rdir)[:2] == ("restored", ARCHIVE)
    assert (tmp_path / REPORT).read_bytes() == DONE
    assert archive.read_bytes() == DONE


def test_a_recorded_non_done_report_is_restored(tmp_path):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path, b"BLOCKED: C1")
    sar.record(rdir, "C1", REPORT, ARCHIVE, b"BLOCKED: C1")
    assert _restore(tmp_path, rdir).verdict == "restored"


def test_a_live_report_is_never_overwritten(tmp_path):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    (tmp_path / REPORT).write_bytes(b"newer")
    assert _restore(tmp_path, rdir).verdict == "live"
    assert (tmp_path / REPORT).read_bytes() == b"newer"


def test_a_changed_archive_is_refused(tmp_path):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path, b"DONE: edited")
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    assert _restore(tmp_path, rdir)[:2] == ("changed", ARCHIVE)
    assert not (tmp_path / REPORT).exists()


def test_a_recorded_archive_that_is_gone_is_missing(tmp_path):
    rdir = _record_dir(tmp_path)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    assert _restore(tmp_path, rdir)[:2] == ("missing", ARCHIVE)


def test_a_row_never_set_aside_is_missing_with_no_archive(tmp_path):
    assert _restore(tmp_path, _record_dir(tmp_path))[:2] == ("missing", "")


def test_an_unproven_archive_is_unrecorded(tmp_path):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path)
    assert _restore(tmp_path, rdir)[:2] == ("unrecorded", ARCHIVE)
    assert not (tmp_path / REPORT).exists()
    assert not (rdir / sar.FILE).exists()


def _kept_proof(root: Path, rdir: Path) -> None:
    (root / "a.py").write_bytes(b"x = 1\n")
    kept_work.write(rdir, {"C1": {"paths": {"a.py": kept_work.fingerprint(root, "a.py")}}}, None)


def _return_proof(root: Path, rdir: Path) -> None:
    row_returns.write(rdir, {"C1": "DONE: figures"})


@pytest.mark.parametrize("proof", [_kept_proof, _return_proof])
def test_an_unhashed_done_archive_is_adopted_on_lineage_proof_then_verified(tmp_path, proof):
    this_run, prior_run = _record_dir(tmp_path, "r2"), _record_dir(tmp_path, "r1")
    proof(tmp_path, prior_run)
    archive = _archive(tmp_path)
    assert _restore(tmp_path, this_run, prior_run).verdict == "restored"
    assert _entry(this_run)["adopted"] is True
    (tmp_path / REPORT).unlink()
    archive.write_bytes(b"DONE: edited")
    assert _restore(tmp_path, this_run, prior_run).verdict == "changed"


def test_an_unhashed_archive_that_is_not_done_is_not_adopted(tmp_path):
    rdir = _record_dir(tmp_path)
    _return_proof(tmp_path, rdir)
    _archive(tmp_path, b"PARTIAL: C1")
    assert _restore(tmp_path, rdir).verdict == "unrecorded"


def test_the_first_dir_with_an_entry_wins(tmp_path):
    this_run, prior_run = _record_dir(tmp_path, "r2"), _record_dir(tmp_path, "r1")
    _archive(tmp_path, b"DONE: later")
    sar.record(prior_run, "C1", REPORT, ARCHIVE, DONE)
    sar.record(this_run, "C1", REPORT, ARCHIVE, b"DONE: later")
    assert _restore(tmp_path, this_run, prior_run).verdict == "restored"


def test_an_unreadable_record_is_reported_and_never_adopted_over(tmp_path):
    rdir = _record_dir(tmp_path)
    _return_proof(tmp_path, rdir)
    _archive(tmp_path)
    (rdir / sar.FILE).write_text("{", encoding="utf-8")
    got = _restore(tmp_path, rdir)
    assert got.verdict == "unrecorded" and sar.FILE in got.detail
    with pytest.raises(sar.SetAsideUnreadable):
        sar.not_run(rdir)
    with pytest.raises(sar.SetAsideUnreadable):
        sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)


def test_an_escaping_archive_in_the_record_is_missing(tmp_path):
    root = tmp_path / "repo"
    rdir = _record_dir(root)
    (tmp_path / "outside.md").write_bytes(DONE)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    doc = json.loads((rdir / sar.FILE).read_text(encoding="utf-8"))
    doc["rows"]["C1"]["archive"] = "../outside.md"
    (rdir / sar.FILE).write_text(json.dumps(doc), encoding="utf-8")
    assert _restore(root, rdir).verdict == "missing"
    assert not (root / REPORT).exists()


@pytest.mark.parametrize(
    "row_id, report", [("../C1", REPORT), ("C1", "../C1.md"), ("C1", "/abs/C1.md")]
)
def test_record_refuses_an_unsafe_id_or_path(tmp_path, row_id, report):
    with pytest.raises(ValueError):
        sar.record(_record_dir(tmp_path), row_id, report, ARCHIVE, DONE)


def test_mark_not_run_replaces_the_set_and_keeps_the_rows(tmp_path):
    rdir = _record_dir(tmp_path)
    assert sar.not_run(rdir) == frozenset()
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    sar.mark_not_run(rdir, ["C1", "C2"])
    sar.mark_not_run(rdir, ["C2"])
    assert sar.not_run(rdir) == frozenset({"C2"})
    assert _entry(rdir)["archive"] == ARCHIVE


def test_lineage_dirs_follows_resumed_from_and_stops_on_a_cycle(tmp_path):
    for run_id, prior in (("r3", "r2"), ("r2", "r1"), ("r1", "r3")):
        run_file = _record_dir(tmp_path, run_id) / requirements_ledger.RUN_FILE
        run_file.write_text(json.dumps({requirements_ledger.RESUMED_FROM_FIELD: prior}), encoding="utf-8")
    assert [d.name for d in sar.lineage_dirs(tmp_path, "r3")] == ["r3", "r2", "r1"]


def test_a_hash_alone_never_credits_a_row_the_stage_did_not_prove_kept(tmp_path):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    assert _restore(tmp_path, rdir, kept=False).verdict == "unrecorded"
    assert not (tmp_path / REPORT).exists()
    _return_proof(tmp_path, rdir)
    assert _restore(tmp_path, rdir, kept=False).verdict == "restored"


def test_a_kept_entry_whose_file_changed_since_is_no_proof(tmp_path):
    relaunched, finished = _record_dir(tmp_path, "r2"), _record_dir(tmp_path, "r1")
    _return_proof(tmp_path, finished)
    _kept_proof(tmp_path, finished)
    _archive(tmp_path)
    sar.record(relaunched, "C1", REPORT, ARCHIVE, DONE)
    (tmp_path / "a.py").write_bytes(b"half an edit\n")
    assert _restore(tmp_path, relaunched, finished, kept=False).verdict == "unrecorded"


def test_a_newer_partial_return_outranks_an_older_done(tmp_path):
    newer, older = _record_dir(tmp_path, "r2"), _record_dir(tmp_path, "r1")
    row_returns.write(newer, {"C1": "PARTIAL: half"})
    _return_proof(tmp_path, older)
    _archive(tmp_path)
    assert _restore(tmp_path, newer, older).verdict == "unrecorded"


def test_a_report_written_during_the_restore_is_not_overwritten(tmp_path, monkeypatch):
    rdir = _record_dir(tmp_path)
    _archive(tmp_path)
    sar.record(rdir, "C1", REPORT, ARCHIVE, DONE)
    real = sar._create

    def _raced(path, data):
        path.write_bytes(b"newer")
        return real(path, data)

    monkeypatch.setattr(sar, "_create", _raced)
    assert _restore(tmp_path, rdir).verdict == "live"
    assert (tmp_path / REPORT).read_bytes() == b"newer"
    assert not list((tmp_path / REPORT).parent.glob("*.tmp"))


def test_concurrent_records_lose_no_entry(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    rdir = _record_dir(tmp_path)
    ids = [f"C{i}" for i in range(12)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda i: sar.record(rdir, i, REPORT, ARCHIVE, DONE), ids))
    assert set(json.loads((rdir / sar.FILE).read_text(encoding="utf-8"))["rows"]) == set(ids)


def test_lineage_dirs_adds_a_kept_run_the_chain_does_not_name(tmp_path):
    _record_dir(tmp_path, "r2")
    assert [d.name for d in sar.lineage_dirs(tmp_path, "r2", ["r1", "r2"])] == ["r2", "r1"]
