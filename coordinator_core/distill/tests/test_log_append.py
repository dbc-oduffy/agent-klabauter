"""
coordinator_core.distill.tests.test_log_append

Unit tests for coordinator_core.distill.log_append — the canonical distillation-log
WRITER (C7). Every distill-run append goes THROUGH this module so the on-disk format
can never drift from what `_common.parse_distillation_log` consumes.

Coverage:
  render_row:
    (a) renders the exact canonical row shape with ASCII "->"
    (b) raises ValueError on an invalid disposition
    (c) raises ValueError on empty path / fate / run_id
  append_row:
    (d) creates a new log file with a fresh "## Run <id>" header + row when the file
        does not exist
    (e) appends a row under an EXISTING "## Run <id>" header without duplicating it,
        when the file already has other runs before/after
    (f) opens a new "## Run <id>" header at EOF when the file exists but has no
        header for this run_id yet
    (g) multiple appends to the same run accumulate rows under one header, in order
    (h) round-trip: append via the writer, then parse back via _common's
        parse_distillation_log, and recover path/disposition/fate/run_id exactly
    (i) an invalid disposition passed to append_row raises before any write occurs
        (file is left untouched / not created)
    (j) round-trip: a fate string containing parentheses (a plausible free-text
        parenthetical aside) still round-trips exactly — regression test for the
        workflow-review P1 finding (2026-07-12): the writer previously permitted
        parenthesized fate text that _common's fate-capture group silently failed
        to parse back, dropping a legitimately DISTILLED row with no error
  append_rows (bulk, all-or-nothing):
    (k) happy path — many rows, mixed run_ids, one invocation, parse back exactly
    (l) one invalid row rejects the WHOLE batch with nothing written (fresh file
        never created; existing file byte-identical)
    (m) empty batch raises ValueError (a no-op batch is a caller bug)
  CLI (bin/distill-log-append.py):
    (n) --batch happy path over a JSON Lines file and stdin ('-'), with --run-id
        as the default for rows omitting "run_id"
    (o) --batch with one bad row exits 1 with a JSON error and writes nothing
    (p) single-row invocation shape unchanged (backward compat)

Spec backlink: pln-distill-ceremony-mechanical-su-1bcb38 § C7
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.distill import log_append, log_store
from coordinator_core.distill._common import parse_distillation_log
from coordinator_core.distill.log_append import (
    append_row,
    append_rows,
    plan_append,
    render_row,
    undo_append,
    write_append,
)
from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


# ---------------------------------------------------------------------------
# render_row
# ---------------------------------------------------------------------------


def test_render_row_exact_canonical_shape():
    row = render_row("archive/specs/foo.md", "DISTILLED", "distilled into wiki/foo.md", "run-1")
    assert row == "- archive/specs/foo.md -> DISTILLED, distilled into wiki/foo.md (run: run-1)"
    assert "->" in row
    assert "→" not in row  # never a unicode arrow


@pytest.mark.parametrize("bad_disposition", ["HARVESTED", "distilled", "", "PENDING"])
def test_render_row_rejects_invalid_disposition(bad_disposition):
    with pytest.raises(ValueError):
        render_row("archive/specs/foo.md", bad_disposition, "some fate", "run-1")


@pytest.mark.parametrize(
    "path,disposition,fate,run_id",
    [
        ("", "DISTILLED", "fate", "run-1"),
        ("archive/specs/foo.md", "DISTILLED", "", "run-1"),
        ("archive/specs/foo.md", "DISTILLED", "fate", ""),
    ],
)
def test_render_row_rejects_empty_fields(path, disposition, fate, run_id):
    with pytest.raises(ValueError):
        render_row(path, disposition, fate, run_id)


# ---------------------------------------------------------------------------
# append_row
# ---------------------------------------------------------------------------


def test_append_row_creates_new_file_with_header(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    result = append_row(log_path, "archive/specs/a.md", "DISTILLED", "into wiki/a.md", "run-1")

    assert log_path.exists()
    text = log_path.read_text(encoding="utf-8")
    assert text == "## Run run-1\n- archive/specs/a.md -> DISTILLED, into wiki/a.md (run: run-1)\n"
    assert result.header_opened is True


def test_append_row_joins_existing_header_without_duplicating(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    log_path.write_text(
        "## Run run-0\n"
        "- archive/specs/old.md -> DISTILLED, prior run (run: run-0)\n"
        "## Run run-1\n"
        "- archive/specs/a.md -> DISTILLED, into wiki/a.md (run: run-1)\n"
        "## Run run-2\n"
        "- archive/specs/later.md -> SKIP, not relevant (run: run-2)\n",
        encoding="utf-8",
    )

    result = append_row(log_path, "archive/specs/b.md", "PROMOTE", "into wiki/b.md", "run-1")

    text = log_path.read_text(encoding="utf-8")
    assert text.count("## Run run-1") == 1
    lines = text.splitlines()
    run1_idx = lines.index("## Run run-1")
    run2_idx = lines.index("## Run run-2")
    # the new row must land between the run-1 header and the run-2 header
    assert any(
        line == "- archive/specs/b.md -> PROMOTE, into wiki/b.md (run: run-1)"
        for line in lines[run1_idx:run2_idx]
    )
    assert result.header_opened is False


def test_append_row_opens_new_header_when_run_id_absent(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    log_path.write_text(
        "## Run run-0\n- archive/specs/old.md -> DISTILLED, prior run (run: run-0)\n",
        encoding="utf-8",
    )

    result = append_row(log_path, "archive/specs/new.md", "EPHEMERAL", "not distilled", "run-9")

    text = log_path.read_text(encoding="utf-8")
    assert "## Run run-9" in text
    assert text.count("## Run run-9") == 1
    assert "- archive/specs/new.md -> EPHEMERAL, not distilled (run: run-9)" in text
    assert result.header_opened is True


def test_append_row_accumulates_multiple_rows_in_order(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    append_row(log_path, "archive/specs/a.md", "DISTILLED", "fate a", "run-1")
    append_row(log_path, "archive/specs/b.md", "PROMOTE", "fate b", "run-1")
    append_row(log_path, "archive/specs/c.md", "SKIP", "fate c", "run-1")

    rows = parse_distillation_log(log_path.read_text(encoding="utf-8"))
    assert [r.path for r in rows] == [
        "archive/specs/a.md",
        "archive/specs/b.md",
        "archive/specs/c.md",
    ]
    assert all(r.run_id == "run-1" for r in rows)


@pytest.mark.parametrize(
    "path,disposition,fate,run_id",
    [
        ("archive/specs/foo.md", "DISTILLED", "distilled into wiki/foo.md", "run-1"),
        ("archive/specs/bar.md", "PROMOTE", "promoted to decision", "run-42"),
        ("archive/specs/baz.md", "EPHEMERAL", "ephemeral scratch, no capture", "run-7"),
        ("archive/specs/qux.md", "SKIP", "not yet reviewed", "run-a1b2"),
        ("archive/specs/quux.md", "PRESERVE", "kept as-is, active reference", "run-z"),
    ],
)
def test_append_then_parse_round_trip(tmp_path, path, disposition, fate, run_id):
    log_path = tmp_path / "distillation-log.md"
    append_row(log_path, path, disposition, fate, run_id)

    rows = parse_distillation_log(log_path.read_text(encoding="utf-8"))
    assert len(rows) == 1
    row = rows[0]
    assert row.path == path
    assert row.disposition == disposition
    assert row.fate == fate
    assert row.run_id == run_id


def test_append_then_parse_round_trip_fate_with_parens(tmp_path):
    # writer/parser round-trip regression guard for a
    # fate string containing parentheses (previously silently dropped by the
    # parser's parenthesis-excluding fate capture group).
    log_path = tmp_path / "distillation-log.md"
    fate = "distilled into wiki (agent-hierarchy)"
    append_row(log_path, "archive/specs/foo.md", "DISTILLED", fate, "run-1")

    rows = parse_distillation_log(log_path.read_text(encoding="utf-8"))
    assert len(rows) == 1
    row = rows[0]
    assert row.path == "archive/specs/foo.md"
    assert row.disposition == "DISTILLED"
    assert row.fate == fate
    assert row.run_id == "run-1"


def test_append_row_invalid_disposition_does_not_write(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    with pytest.raises(ValueError):
        append_row(log_path, "archive/specs/foo.md", "HARVESTED", "fate", "run-1")
    assert not log_path.exists()


def test_append_row_invalid_disposition_leaves_existing_file_untouched(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    original = "## Run run-1\n- archive/specs/a.md -> DISTILLED, fate a (run: run-1)\n"
    log_path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError):
        append_row(log_path, "archive/specs/bad.md", "NOT_A_REAL_DISPOSITION", "fate", "run-1")

    assert log_path.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# append_rows (bulk, all-or-nothing)
# ---------------------------------------------------------------------------


def test_append_rows_happy_path_mixed_run_ids(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    rows = [
        {"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"},
        {"path": "archive/specs/b.md", "disposition": "PROMOTE", "fate": "fate b", "run_id": "run-1"},
        {"path": "archive/specs/c.md", "disposition": "SKIP", "fate": "fate c", "run_id": "run-2"},
    ]
    results = append_rows(log_path, rows)

    assert len(results) == 3
    text = log_path.read_text(encoding="utf-8")
    assert text.count("## Run run-1") == 1
    assert text.count("## Run run-2") == 1

    parsed = parse_distillation_log(text)
    assert [(r.path, r.disposition, r.fate, r.run_id) for r in parsed] == [
        ("archive/specs/a.md", "DISTILLED", "fate a", "run-1"),
        ("archive/specs/b.md", "PROMOTE", "fate b", "run-1"),
        ("archive/specs/c.md", "SKIP", "fate c", "run-2"),
    ]


def test_append_rows_joins_existing_run_block(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    append_row(log_path, "archive/specs/old.md", "DISTILLED", "prior", "run-1")

    append_rows(
        log_path,
        [
            {"path": "archive/specs/a.md", "disposition": "PRESERVE", "fate": "kept", "run_id": "run-1"},
            {"path": "archive/specs/b.md", "disposition": "EPHEMERAL", "fate": "scratch", "run_id": "run-1"},
        ],
    )

    text = log_path.read_text(encoding="utf-8")
    assert text.count("## Run run-1") == 1
    parsed = parse_distillation_log(text)
    assert [r.path for r in parsed] == [
        "archive/specs/old.md",
        "archive/specs/a.md",
        "archive/specs/b.md",
    ]


def test_append_rows_one_bad_row_rejects_batch_fresh_file(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    rows = [
        {"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"},
        {"path": "archive/specs/b.md", "disposition": "HARVESTED", "fate": "fate b", "run_id": "run-1"},
        {"path": "archive/specs/c.md", "disposition": "SKIP", "fate": "fate c", "run_id": "run-1"},
    ]
    with pytest.raises(ValueError, match="row 1"):
        append_rows(log_path, rows)
    assert not log_path.exists()


def test_append_rows_one_bad_row_leaves_existing_file_untouched(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    original = "## Run run-0\n- archive/specs/old.md -> DISTILLED, prior (run: run-0)\n"
    log_path.write_text(original, encoding="utf-8")

    rows = [
        {"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"},
        {"path": "archive/specs/b.md", "disposition": "DISTILLED", "fate": "", "run_id": "run-1"},
    ]
    with pytest.raises(ValueError, match="row 1"):
        append_rows(log_path, rows)
    assert log_path.read_text(encoding="utf-8") == original


def test_append_rows_missing_key_rejects_batch(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    rows = [
        {"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"},
        {"path": "archive/specs/b.md", "disposition": "DISTILLED", "fate": "fate b"},
    ]
    with pytest.raises(ValueError, match="row 1.*run_id"):
        append_rows(log_path, rows)
    assert not log_path.exists()


def test_append_rows_empty_batch_raises(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    with pytest.raises(ValueError, match="empty batch"):
        append_rows(log_path, [])
    assert not log_path.exists()


# ---------------------------------------------------------------------------
# Size-bounded shards
# ---------------------------------------------------------------------------

_LIMIT = STATE_BLOB_MAX_BYTES


@pytest.fixture
def month(monkeypatch):
    clock = {"month": "2026-12"}
    monkeypatch.setattr(log_append, "_current_month", lambda: clock["month"])
    return clock


def _mk(path: str, run_id: str = "run-1", fate: str = "fate") -> dict[str, str]:
    return {"path": path, "disposition": "SKIP", "fate": fate, "run_id": run_id}


def _filler(size: int, run_id: str = "run-0") -> bytes:
    head = f"## Run {run_id}\n".encode()
    return head + b"x" * (size - len(head) - 1) + b"\n"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _added_bytes(row: dict[str, str]) -> int:
    text = render_row(row["path"], row["disposition"], row["fate"], row["run_id"])
    return len(f"\n## Run {row['run_id']}\n{text}\n".encode("utf-8"))


@pytest.mark.parametrize("over", [0, 1])
def test_old_file_takes_the_row_only_while_the_result_fits(tmp_path, month, over):
    log_path = tmp_path / "distillation-log.md"
    row = _mk("archive/é.md")
    original = _filler(_LIMIT - _added_bytes(row) + over)
    log_path.write_bytes(original)

    [result] = append_rows(log_path, [row])

    if over:
        assert log_path.read_bytes() == original
        assert result.log_file == tmp_path / "distillation-log" / "2026-12.md"
    else:
        assert result.log_file == log_path
        assert log_path.stat().st_size == _LIMIT
        assert not (tmp_path / "distillation-log").exists()


def test_oversize_old_file_is_left_alone_and_shard_gets_its_own_header(tmp_path, month):
    log_path = tmp_path / "distillation-log.md"
    original = _filler(_LIMIT + 1000, "run-1")
    log_path.write_bytes(original)

    result = append_row(log_path, "archive/a.md", "SKIP", "fate", "run-1")

    assert log_path.read_bytes() == original
    assert result.header_opened is True
    rows = parse_distillation_log(result.log_file.read_text(encoding="utf-8"))
    assert [(r.run_id, r.path) for r in rows] == [("run-1", "archive/a.md")]


def test_old_file_is_never_written_once_a_shard_exists(tmp_path, month):
    log_path = tmp_path / "distillation-log.md"
    (tmp_path / "distillation-log").mkdir()
    (tmp_path / "distillation-log" / "2026-11.md").write_bytes(_filler(100))

    result = append_row(log_path, "archive/a.md", "SKIP", "fate", "run-1")

    assert not log_path.exists()
    assert result.log_file.name == "2026-12.md"


def test_month_rollover_and_newest_numbered_shard(tmp_path, month):
    log_path = tmp_path / "distillation-log.md"
    directory = tmp_path / "distillation-log"
    directory.mkdir()
    (directory / "2026-12.md").write_bytes(_filler(_LIMIT - 10))
    (directory / "2026-12-02.md").write_bytes(_filler(100))

    assert append_row(log_path, "a.md", "SKIP", "f", "r").log_file.name == "2026-12-02.md"
    month["month"] = "2027-01"
    assert append_row(log_path, "b.md", "SKIP", "f", "r").log_file.name == "2027-01.md"


def test_batch_over_the_limit_splits_in_order(tmp_path, month):
    log_path = tmp_path / "distillation-log.md"
    rows = [_mk(f"p{i}.md", f"run-{i % 3}", "y" * 1000) for i in range(600)]

    plan = plan_append(log_path, rows)
    assert not list(tmp_path.iterdir())
    write_append(plan)

    names = [p.name for p, _, _ in plan.writes]
    assert names == ["2026-12.md", "2026-12-02.md", "2026-12-03.md"]
    assert all(p.stat().st_size <= _LIMIT for p, _, _ in plan.writes)
    assert not log_path.exists()
    parsed = parse_distillation_log(log_store.read_log_text(log_path))
    assert sorted(r.path for r in parsed) == sorted(r["path"] for r in rows)
    for path, _, _ in plan.writes:
        in_file = [r.log_file for r in plan.results if r.log_file == path]
        assert len(in_file) == len(parse_distillation_log(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "bad",
    [_mk("big.md", fate="z" * (_LIMIT + 1)), _mk("nul.md", fate="a\x00b")],
    ids=["unfittable", "nul"],
)
def test_refused_row_writes_nothing(tmp_path, month, bad):
    log_path = tmp_path / "distillation-log.md"
    log_path.write_bytes(_filler(100))
    before = _snapshot(tmp_path)

    with pytest.raises(ValueError):
        append_rows(log_path, [_mk("ok.md"), bad])

    assert _snapshot(tmp_path) == before


def test_failure_on_second_replacement_restores_the_first(tmp_path, month, monkeypatch):
    log_path = tmp_path / "distillation-log.md"
    directory = tmp_path / "distillation-log"
    directory.mkdir()
    (directory / "2026-12.md").write_bytes(_filler(_LIMIT - 200))
    before = _snapshot(tmp_path)
    plan = plan_append(log_path, [_mk("a.md"), _mk("b.md", fate="y" * 500)])
    assert len(plan.writes) == 2

    real = log_append.atomic_write_bytes

    def failing(target, data):
        if Path(target).name == "2026-12-02.md":
            raise OSError("disk full")
        real(target, data)

    monkeypatch.setattr(log_append, "atomic_write_bytes", failing)
    with pytest.raises(OSError, match="disk full"):
        write_append(plan)

    assert _snapshot(tmp_path) == before


def test_undo_restores_prior_bytes_and_removes_new_files(tmp_path, month):
    log_path = tmp_path / "distillation-log.md"
    directory = tmp_path / "distillation-log"
    directory.mkdir()
    (directory / "2026-12.md").write_bytes(_filler(_LIMIT - 200))
    before = _snapshot(tmp_path)

    plan = plan_append(log_path, [_mk("a.md"), _mk("b.md", fate="y" * 500)])
    write_append(plan)
    assert _snapshot(tmp_path) != before
    undo_append(plan)

    assert _snapshot(tmp_path) == before


def test_shard_of_a_later_month_takes_the_row(tmp_path, month):
    directory = tmp_path / "distillation-log"
    directory.mkdir()
    (directory / "2027-01.md").write_bytes(_filler(100))

    result = append_row(tmp_path / "distillation-log.md", "a.md", "SKIP", "f", "r")

    assert result.log_file.name == "2027-01.md"


def test_oversize_log_without_a_suffix_is_refused(tmp_path, month):
    log_path = tmp_path / "distillation-log"
    log_path.write_bytes(_filler(_LIMIT + 1))
    before = _snapshot(tmp_path)

    with pytest.raises(ValueError, match="no suffix"):
        append_rows(log_path, [_mk("a.md")])

    assert _snapshot(tmp_path) == before


def test_undo_attempts_every_file_and_then_raises(tmp_path, monkeypatch):
    first, second = tmp_path / "first.md", tmp_path / "second.md"
    first.write_bytes(b"new")
    second.write_bytes(b"new")
    plan = log_append.AppendPlan(
        writes=[(first, b"old", b"new"), (second, b"old", b"new")],
        results=[],
        log_path=tmp_path / "distillation-log.md",
    )
    real = log_append.atomic_write_bytes

    def failing(target, data):
        if Path(target) == second:
            raise OSError("disk full")
        real(target, data)

    monkeypatch.setattr(log_append, "atomic_write_bytes", failing)
    with pytest.raises(log_append.PartialLogWriteError, match="disk full") as caught:
        undo_append(plan)

    assert first.read_bytes() == b"old"
    assert caught.value.partial_files == [second]
    assert caught.value.conflicts == []
    assert str(second) in str(caught.value)


# ---------------------------------------------------------------------------
# Locking, comparing undo, interrupted and killed writes
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]
_APPEND_CLI = _REPO_ROOT / "coordinator" / "bin" / "distill-log-append.py"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _two_file_log(tmp_path: Path) -> tuple[Path, Path, Path, list[dict[str, str]]]:
    """A log whose next two-row batch spans an existing shard and a new one."""
    directory = tmp_path / "distillation-log"
    directory.mkdir()
    first = directory / "2026-12.md"
    first.write_bytes(_filler(_LIMIT - 200))
    rows = [_mk("a.md"), _mk("b.md", fate="y" * 500)]
    return tmp_path / "distillation-log.md", first, directory / "2026-12-02.md", rows


def test_undo_after_another_append_keeps_its_rows_and_names_the_file(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    plan = log_append.append_batch(log_path, [_mk("mine.md")])
    append_rows(log_path, [_mk("theirs.md", "run-2")])
    before = log_path.read_bytes()

    with pytest.raises(log_append.PartialLogWriteError) as caught:
        undo_append(plan)

    assert log_path.read_bytes() == before
    assert caught.value.partial_files == caught.value.conflicts == [log_path]
    assert str(log_path) in str(caught.value)


def test_undo_of_an_already_restored_batch_is_a_no_op(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    plan = log_append.append_batch(log_path, [_mk("a.md")])
    undo_append(plan)
    undo_append(plan)
    assert not log_path.exists()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_interrupt_between_two_replacements(tmp_path, month, monkeypatch, when, restore_fails):
    log_path, first, second, rows = _two_file_log(tmp_path)
    before = _snapshot(tmp_path)
    real = log_append.atomic_write_bytes
    interrupted = []

    def interrupting(target, data):
        target = Path(target)
        if interrupted and restore_fails and target == first:
            raise OSError("disk full")
        if target == second and not interrupted:
            interrupted.append(True)
            if when == "after":
                real(target, data)
            raise KeyboardInterrupt
        real(target, data)

    monkeypatch.setattr(log_append, "atomic_write_bytes", interrupting)
    expected = log_append.PartialLogWriteError if restore_fails else KeyboardInterrupt
    with pytest.raises(expected) as caught:
        append_rows(log_path, rows)

    if restore_fails:
        assert caught.value.partial_files == [first]
        assert isinstance(caught.value.__cause__, KeyboardInterrupt)
        assert not second.exists()
    else:
        assert _snapshot(tmp_path) == before


_KILLED_WRITER = """
import json, os, sys
from pathlib import Path
from coordinator_core.distill import log_append

real = log_append.atomic_write_bytes
log_append._current_month = lambda: "2026-12"

def killing(target, data):
    real(target, data)
    if Path(target).suffix == ".md":
        os._exit(9)

log_append.atomic_write_bytes = killing
log_append.append_batch(Path(sys.argv[1]), json.loads(sys.argv[2]))
"""


def test_killed_multi_file_write_makes_the_next_append_refuse(tmp_path, month):
    log_path, first, _second, rows = _two_file_log(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-c", _KILLED_WRITER, str(log_path), json.dumps(rows)],
        cwd=_REPO_ROOT, capture_output=True, text=True, creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 9, proc.stderr
    before = _snapshot(tmp_path)

    with pytest.raises(log_append.PartialLogWriteError) as caught:
        append_rows(log_path, [_mk("next.md")])
    assert caught.value.partial_files == [first]
    assert ".pending-append.json" in str(caught.value)
    assert _snapshot(tmp_path) == before

    cli = _run_append_cli(["--log-path", str(log_path), "--batch", "-"], json.dumps(_mk("next.md")))
    assert cli.returncode == 1
    assert json.loads(cli.stdout)["partial_files"] == [first.as_posix()]
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("state", ["new", "prior"])
def test_leftover_marker_over_a_whole_or_absent_batch_is_removed(tmp_path, month, state):
    log_path, _first, _second, rows = _two_file_log(tmp_path)
    plan = plan_append(log_path, rows)
    marker = tmp_path / "distillation-log" / ".pending-append.json"
    marker.write_text(
        json.dumps(
            {
                "files": [
                    {"name": p.name, "prior": log_append._digest(prior), "new": log_append._digest(new)}
                    for p, prior, new in plan.writes
                ]
            }
        ),
        encoding="utf-8",
    )
    if state == "new":
        for path, _prior, new in plan.writes:
            path.write_bytes(new)

    append_rows(log_path, [_mk("next.md")])

    assert not marker.exists()
    assert "next.md" in log_store.read_log_text(log_path)


@pytest.fixture
def held_elsewhere(monkeypatch):
    """Returns a context manager that holds a log's lock, with a short wait for everyone else."""
    real = log_append.held_lock
    monkeypatch.setattr(
        log_append, "held_lock", lambda target, **kw: real(target, **{**kw, "timeout": 0.2})
    )
    return lambda log_path: real(Path(log_path).absolute())


def test_held_lock_gives_log_busy_and_no_write(tmp_path, held_elsewhere):
    log_path = tmp_path / "distillation-log.md"
    with held_elsewhere(log_path):
        with pytest.raises(log_append.LogBusyError, match="nothing was written"):
            append_rows(log_path, [_mk("a.md")])
    assert not log_path.exists()


def test_lock_timeout_raised_inside_log_lock_is_not_log_busy(tmp_path):
    with pytest.raises(log_append.LockTimeout):
        with log_append.log_lock(tmp_path / "distillation-log.md"):
            raise log_append.LockTimeout("another lock")


def test_undo_against_a_held_lock_names_every_file(tmp_path, month, held_elsewhere):
    log_path, first, second, rows = _two_file_log(tmp_path)
    plan = log_append.append_batch(log_path, rows)
    before = _snapshot(tmp_path)

    with held_elsewhere(log_path):
        with pytest.raises(log_append.PartialLogWriteError) as caught:
            undo_append(plan)

    assert caught.value.partial_files == [first, second]
    assert _snapshot(tmp_path) == before


def _run_append_cli(
    args: list[str], stdin_text: str | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_APPEND_CLI), *args],
        input=stdin_text, cwd=cwd, capture_output=True, text=True, creationflags=_NO_WINDOW,
    )


def test_cli_takes_a_relative_log_path(tmp_path):
    proc = _run_append_cli(
        ["--log-path", "log.md", "--batch", "-", "--run-id", "r"],
        json.dumps({"path": "a.md", "disposition": "SKIP", "fate": "f"}),
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "a.md" in (tmp_path / "log.md").read_text(encoding="utf-8")


_TERMINATED_CLI = """
import os, runpy, signal, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
from coordinator_core.distill import log_append

real = log_append.atomic_write_bytes
log_append._current_month = lambda: "2026-12"
sent = []

def terminating(target, data):
    real(target, data)
    if Path(target).suffix == ".md" and not sent:
        sent.append(True)
        os.kill(os.getpid(), signal.SIGTERM)

log_append.atomic_write_bytes = terminating
script = sys.argv[1]
sys.argv = [script, "--log-path", sys.argv[2], "--batch", sys.argv[3]]
runpy.run_path(script, run_name="__main__")
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
def test_cli_terminated_between_replacements_restores_the_log(tmp_path):
    log_path, _first, _second, rows = _two_file_log(tmp_path)
    batch = tmp_path / "rows.jsonl"
    batch.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    before = _snapshot(tmp_path)

    proc = subprocess.run(
        [sys.executable, "-c", _TERMINATED_CLI, str(_APPEND_CLI), str(log_path), str(batch)],
        cwd=_REPO_ROOT, capture_output=True, text=True, creationflags=_NO_WINDOW,
    )

    assert proc.returncode == 128 + 15, proc.stdout + proc.stderr
    assert _snapshot(tmp_path) == before


_WRITER = """
import contextlib, io, json, runpy, sys, time
from pathlib import Path
cli, log_path, name, gate = sys.argv[1:]
sys.path.insert(0, str(Path(cli).parent))
main = runpy.run_path(cli)["main"]

def row(i):
    return {"path": f"{name}-{i}.md", "disposition": "SKIP", "fate": "f", "run_id": name}

batch = Path(gate).parent / f"{name}.jsonl"
batch.write_text("".join(json.dumps(row(i)) + "\\n" for i in range(40, 60)), encoding="utf-8")
Path(gate).with_name(f"ready-{name}").touch()
deadline = time.monotonic() + 60
while not Path(gate).exists() and time.monotonic() < deadline:
    time.sleep(0.005)
with contextlib.redirect_stdout(io.StringIO()) as out:
    for i in range(40):
        r = row(i)
        code = main(["--log-path", log_path, "--path", r["path"], "--disposition", "SKIP",
                     "--fate", "f", "--run-id", name])
        assert code == 0, out.getvalue()
    assert main(["--log-path", log_path, "--batch", str(batch)]) == 0, out.getvalue()
"""


@pytest.mark.parametrize("prefill", [0, _LIMIT - 1500], ids=["small", "rollover"])
def test_two_concurrent_writer_processes_keep_every_row(tmp_path, prefill):
    log_path = tmp_path / "distillation-log.md"
    if prefill:
        log_path.write_bytes(_filler(prefill))
    gate = tmp_path / "go"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(_APPEND_CLI), str(log_path), name, str(gate)],
            cwd=_REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            creationflags=_NO_WINDOW,
        )
        for name in ("w1", "w2")
    ]
    ready = [tmp_path / f"ready-{name}" for name in ("w1", "w2")]
    deadline = time.monotonic() + 60
    while not all(p.exists() for p in ready) and time.monotonic() < deadline:
        time.sleep(0.005)
    gate.touch()
    for proc in procs:
        _out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err

    rows = parse_distillation_log(log_store.read_log_text(log_path))
    wanted = [f"{name}-{i}.md" for name in ("w1", "w2") for i in range(60)]
    assert sorted(r.path for r in rows) == sorted(wanted)
    assert (len(log_store.log_files(log_path)) > 1) == bool(prefill)


# ---------------------------------------------------------------------------
# CLI (bin/distill-log-append.py)
# ---------------------------------------------------------------------------

_CLI = Path(__file__).resolve().parents[3] / "bin" / "distill-log-append.py"


def _run_cli(args: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_CLI), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_new_log_file_is_world_readable_and_an_existing_mode_is_kept(tmp_path):
    fresh = tmp_path / "fresh.md"
    log_append.append_row(fresh, "a.md", "SKIP", "gone", "r1")
    assert fresh.stat().st_mode & 0o777 == 0o644
    fresh.chmod(0o600)
    log_append.append_row(fresh, "b.md", "SKIP", "gone", "r1")
    assert fresh.stat().st_mode & 0o777 == 0o600


def test_cli_batch_file_happy_path(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    batch = tmp_path / "rows.jsonl"
    batch.write_text(
        json.dumps({"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"})
        + "\n"
        + json.dumps({"path": "archive/specs/b.md", "disposition": "SKIP", "fate": "fate b", "run_id": "run-1"})
        + "\n",
        encoding="utf-8",
    )

    proc = _run_cli(["--log-path", str(log_path), "--batch", str(batch)])

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["rows_appended"] == 2
    parsed = parse_distillation_log(log_path.read_text(encoding="utf-8"))
    assert [r.path for r in parsed] == ["archive/specs/a.md", "archive/specs/b.md"]


def test_cli_batch_stdin_with_default_run_id(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    stdin_text = (
        json.dumps({"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a"})
        + "\n"
        + json.dumps({"path": "archive/specs/b.md", "disposition": "PRESERVE", "fate": "fate b", "run_id": "run-9"})
        + "\n"
    )

    proc = _run_cli(
        ["--log-path", str(log_path), "--batch", "-", "--run-id", "run-1"],
        stdin_text=stdin_text,
    )

    assert proc.returncode == 0, proc.stderr
    parsed = parse_distillation_log(log_path.read_text(encoding="utf-8"))
    assert [(r.path, r.run_id) for r in parsed] == [
        ("archive/specs/a.md", "run-1"),
        ("archive/specs/b.md", "run-9"),
    ]


def test_cli_batch_bad_row_exits_1_writes_nothing(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    batch = tmp_path / "rows.jsonl"
    batch.write_text(
        json.dumps({"path": "archive/specs/a.md", "disposition": "DISTILLED", "fate": "fate a", "run_id": "run-1"})
        + "\n"
        + json.dumps({"path": "archive/specs/b.md", "disposition": "HARVESTED", "fate": "fate b", "run_id": "run-1"})
        + "\n",
        encoding="utf-8",
    )

    proc = _run_cli(["--log-path", str(log_path), "--batch", str(batch)])

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert "error" in payload
    assert not log_path.exists()


def test_cli_batch_mutually_exclusive_with_single_row_flags(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    proc = _run_cli(
        [
            "--log-path", str(log_path),
            "--batch", "-",
            "--path", "archive/specs/a.md",
        ]
    )
    assert proc.returncode == 2  # argparse usage error
    assert not log_path.exists()


def test_cli_oversize_old_file_writes_shard_and_reports_it(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    original = _filler(_LIMIT + 1)
    log_path.write_bytes(original)

    proc = _run_cli(
        ["--log-path", str(log_path), "--batch", "-", "--run-id", "run-1"],
        stdin_text=json.dumps({"path": "a.md", "disposition": "SKIP", "fate": "f"}) + "\n",
    )

    assert proc.returncode == 0, proc.stderr
    [written] = json.loads(proc.stdout)["written_paths"]
    assert Path(written).parent == tmp_path / "distillation-log"
    assert log_path.read_bytes() == original


def test_cli_unfittable_row_exits_1_and_creates_nothing(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    proc = _run_cli(
        ["--log-path", str(log_path), "--batch", "-"],
        stdin_text=json.dumps(_mk("a.md", fate="z" * (_LIMIT + 1))) + "\n",
    )

    assert proc.returncode == 1
    assert "error" in json.loads(proc.stdout)
    assert not list(tmp_path.iterdir())


def test_cli_single_row_shape_unchanged(tmp_path):
    log_path = tmp_path / "distillation-log.md"
    proc = _run_cli(
        [
            "--log-path", str(log_path),
            "--path", "archive/specs/a.md",
            "--disposition", "DISTILLED",
            "--fate", "into wiki/a.md",
            "--run-id", "run-1",
        ]
    )

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["row"] == "- archive/specs/a.md -> DISTILLED, into wiki/a.md (run: run-1)"
    assert payload["header_opened"] is True
    assert log_path.read_text(encoding="utf-8") == (
        "## Run run-1\n- archive/specs/a.md -> DISTILLED, into wiki/a.md (run: run-1)\n"
    )
