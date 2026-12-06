
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.housekeeping.archive_index import (
    build_index,
    revalidate,
)
from coordinator_core.housekeeping.tests.corpus_fixture import build_corpus


def _write_record(path: Path, blocker_id: str, body: str = "body\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nhandoff_id: hnd-for-{blocker_id}\nstub_id: {blocker_id}"
        f"\ndeployment_state: closed\n---\n{body}",
        encoding="utf-8",
        newline="",
    )


def _write_stateful(path: Path, blocker_id: str, state: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = "" if state is None else f"deployment_state: {state}\n"
    path.write_text(
        f"---\nstub_id: {blocker_id}\n{line}---\nbody\n", encoding="utf-8", newline=""
    )


def test_nonterminal_by_path_holds_only_the_in_flight_record(tmp_path):
    root = tmp_path / "archive"
    live = root / "a.md"
    _write_stateful(live, "x-1", "in_flight")
    _write_stateful(root / "b.md", "x-2", "shipped")
    _write_stateful(root / "c.md", "x-3", None)
    index = build_index(root)
    assert index.nonterminal_by_path == {str(live): "in_flight", str(root / "c.md"): "<absent>"}


def test_revalidate_drops_a_flipped_to_terminal_record(tmp_path):
    root = tmp_path / "archive"
    live = root / "a.md"
    _write_stateful(live, "x-1", "in_flight")
    index = build_index(root)
    assert str(live) in index.nonterminal_by_path
    _write_stateful(live, "x-1", "shipped")
    os.utime(live, ns=(1, 1))
    revalidate(index)
    assert index.nonterminal_by_path == {}


def test_revalidate_drops_a_deleted_violator(tmp_path):
    root = tmp_path / "archive"
    live = root / "a.md"
    _write_stateful(live, "x-1", "in_flight")
    index = build_index(root)
    live.unlink()
    revalidate(index)
    assert index.nonterminal_by_path == {}


def test_build_index_maps_id_to_path(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "2026-01" / "rec-0001.md"
    _write_record(p, "hnd-abc")

    index = build_index(archive_dir)
    assert index.lookup("hnd-abc") == [p]
    assert index.stat_by_path[str(p)] == (
        p.stat().st_mtime_ns,
        p.stat().st_size,
    )


def test_build_index_covers_both_nested_and_root_level(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    nested = archive_dir / "2026-02" / "nested.md"
    root_level = archive_dir / "root.md"
    _write_record(nested, "hnd-nested")
    _write_record(root_level, "hnd-root")

    index = build_index(archive_dir)
    assert index.lookup("hnd-nested") == [nested]
    assert index.lookup("hnd-root") == [root_level]


def test_build_index_missing_id_field_is_omitted_not_an_error(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "no-id.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\ndeployment_state: closed\n---\nbody\n", encoding="utf-8")

    index = build_index(archive_dir)
    assert index.lookup("anything") == []
    assert str(p) in index.stat_by_path


def test_lookup_miss_returns_empty_list(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    archive_dir.mkdir(parents=True, exist_ok=True)
    index = build_index(archive_dir)
    assert index.lookup("does-not-exist") == []


def test_build_index_onerror_receives_permission_errors(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    archive_dir.mkdir(parents=True, exist_ok=True)
    seen_errors = []

    def onerror(err: OSError) -> None:
        seen_errors.append(err)

    missing_root = tmp_path / "does-not-exist"
    index = build_index(missing_root, onerror=onerror)
    assert index.by_id == {}
    assert len(seen_errors) == 1
    assert isinstance(seen_errors[0], OSError)


def test_revalidate_detects_a_new_file(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    existing = archive_dir / "existing.md"
    _write_record(existing, "hnd-existing")
    index = build_index(archive_dir)

    added = archive_dir / "added.md"
    _write_record(added, "hnd-added")

    changed = revalidate(index)
    assert added in changed
    assert index.lookup("hnd-added") == [added]


def test_revalidate_detects_a_deleted_file(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "gone.md"
    _write_record(p, "hnd-gone")
    index = build_index(archive_dir)
    assert index.lookup("hnd-gone") == [p]

    p.unlink()

    changed = revalidate(index)
    assert p in changed
    assert index.lookup("hnd-gone") == []
    assert str(p) not in index.stat_by_path


def test_revalidate_detects_true_in_place_modify(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "modme.md"
    _write_record(p, "hnd-before", body="original body\n")
    assert p.exists(), "probe trap: target must exist before the in-place modify"

    index = build_index(archive_dir)
    before_sig = index.stat_by_path[str(p)]

    new_mtime = time.time() + 5
    _write_record(p, "hnd-after", body="original body\n")
    os.utime(p, (new_mtime, new_mtime))

    changed = revalidate(index)
    assert p in changed
    assert index.stat_by_path[str(p)] != before_sig
    assert index.lookup("hnd-before") == []
    assert index.lookup("hnd-after") == [p]


def test_revalidate_detects_in_place_modify_with_unchanged_size(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "samesize.md"
    _write_record(p, "hnd-aaaa")
    assert p.exists(), "probe trap: target must exist before the in-place modify"

    index = build_index(archive_dir)
    before_sig = index.stat_by_path[str(p)]
    before_size = p.stat().st_size

    with open(p, encoding="utf-8", newline="") as _f:
        text = _f.read().replace("hnd-aaaa", "hnd-bbbb")
    assert len(text.encode("utf-8")) == len(p.read_bytes()), (
        "test setup drifted -- replacement must not change byte length"
    )
    new_mtime = time.time() + 5
    p.write_text(text, encoding="utf-8", newline="")
    os.utime(p, (new_mtime, new_mtime))

    assert p.stat().st_size == before_size, "test setup drifted -- size must be unchanged"

    changed = revalidate(index)
    assert p in changed, "an in-place modify with unchanged size must still be detected via mtime"
    assert index.stat_by_path[str(p)] != before_sig
    assert index.lookup("hnd-aaaa") == []
    assert index.lookup("hnd-bbbb") == [p]


def test_revalidate_reports_no_change_when_nothing_changed(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "stable.md"
    _write_record(p, "hnd-stable")
    index = build_index(archive_dir)

    changed = revalidate(index)
    assert changed == set()
    assert index.lookup("hnd-stable") == [p]


def test_revalidate_id_change_removes_stale_empty_id_entry(tmp_path):
    archive_dir = tmp_path / "archive" / "handoffs"
    p = archive_dir / "rename-id.md"
    _write_record(p, "hnd-old-id")
    index = build_index(archive_dir)
    assert "hnd-old-id" in index.by_id

    new_mtime = time.time() + 5
    _write_record(p, "hnd-new-id")
    os.utime(p, (new_mtime, new_mtime))
    revalidate(index)

    assert "hnd-old-id" not in index.by_id
    assert index.lookup("hnd-new-id") == [p]


_REVALIDATE_BUDGET_MS = 5.0
_N_OUTER = 5
_K_INNER = 20
"""Windows' `time.process_time()` tick-quantises at ~15.6ms (this repo's own
documented reason for k-batching, e.g. test_archival_commit_process_budget.py's
K_INNER). A single un-batched revalidate() call is fast enough (1.95ms per the
spike verdict) to read as a full quantised tick or two by pure rounding noise,
which would fail a real, in-budget implementation -- batching K_INNER calls
inside one process_time() bracket and dividing amortises the tick away."""


_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]
"""coordinator_core/housekeeping/tests/<this file> -> parents[3] is the repo
root -- same derivation test_archival_commit_process_budget.py's own
_AGENT_KLABAUTER_ROOT uses."""


@pytest.fixture(scope="module")
def scaled_index(tmp_path_factory):
    """Builds the corpus fixture UNDER THE REPO'S OWN VOLUME
    (`<repo>/scratch/`, gitignored), never pytest's default `tmp_path`/
    `tmp_path_factory` root -- this is load-bearing, not cosmetic. (The drive
    root itself is unusable: read-only on macOS, a stray real folder on
    Windows.)
    `tmp_path_factory`'s default root sits under the system TEMP directory,
    which on this box's own measurement is a DIFFERENT NTFS volume from the
    repo's own drive with 8dot3 (short-filename) generation enabled; the
    real archive directory this leg measures lives on the repo's own
    volume. Isolated confirmation (this chunk's own investigation, not
    inherited): identical fixture content/shape, same filename length
    (`YYYY-MM_NNNNNN_fixture-archived-NNNNN.md`, matching corpus_fixture.py's
    own real-shape convention), measured names-only (no stat) enumeration at
    ~16-18ms/call under the system TEMP volume vs ~1.6-2.3ms/call under this
    repo's own drive anchor -- an 8-10x gap explained entirely by filename
    length (short 8-char names read fast on BOTH volumes) rather than file
    count, directory count, or content size. Matches
    test_archival_commit_process_budget.py's own repo-volume scratch-dir
    convention for exactly this reason -- a benchmark
    fixture must be measured on the volume that carries the real cost, not
    whichever one pytest defaults to.
    """
    dest_root = _AGENT_KLABAUTER_ROOT / "scratch" / f"_c4bench_{os.getpid()}"
    dest_root.mkdir(parents=True, exist_ok=True)
    root = dest_root / "corpus"
    fixture = build_corpus(root)
    index = build_index(fixture.archive_dir)
    yield fixture, index
    import shutil

    shutil.rmtree(dest_root, ignore_errors=True)


# Cadence tier (serial): this leg is ~1,470 stat syscalls whose kernel time is
# charged to this process, and sibling xdist workers on the same volume inflate
# it -- 2.3ms alone, 5.2-9.2ms under 7 workers (2026-10-06).
@pytest.mark.cadence
def test_revalidate_leg_budget_on_full_scale_corpus(scaled_index):
    _fixture, index = scaled_index
    assert len(index.stat_by_path) == pytest.approx(1470, rel=0.05), (
        "budget must be measured at the real corpus's ~1,470-archived-record "
        f"scale, not a toy fixture -- got {len(index.stat_by_path)}"
    )

    samples_ms = []
    for _ in range(_N_OUTER):
        start = time.process_time()
        for _inner in range(_K_INNER):
            changed = revalidate(index)
            assert changed == set(), "steady-state revalidate must report zero changes"
        elapsed_ms = (time.process_time() - start) * 1000.0 / _K_INNER
        samples_ms.append(elapsed_ms)

    samples_ms.sort()
    median_ms = samples_ms[len(samples_ms) // 2]
    assert median_ms <= _REVALIDATE_BUDGET_MS, (
        f"revalidate leg median {median_ms}ms exceeded the independent 5ms budget "
        f"at {len(index.stat_by_path)} archived files (samples: {samples_ms}ms) -- "
        "this is a real regression per this chunk's own body, not a tight budget"
    )
