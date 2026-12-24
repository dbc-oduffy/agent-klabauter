import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.ops import deletion_log


def _ts(age_days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()


def _row(path="scratch/x", **over) -> dict:
    row = {
        "ts": _ts(),
        "event": "deleting",
        "late": False,
        "deleter": "d",
        "trigger": "t",
        "caller": {"session": None, "pid": 1, "command": None},
        "path": path,
        "bytes": 2,
        "named_by": ["tools/run.py:1"],
        "lookup_error": None,
        "tracked": [],
        "tracked_changed": [],
    }
    row.update(over)
    return row


def _files(repo):
    return sorted((repo / ".coordinator-local").glob("deletions*.jsonl"))


def _all_lines(repo):
    return [line for f in _files(repo) for line in f.read_bytes().splitlines() if line]


def test_every_field_round_trips(tmp_path):
    row = _row("scratch/é", tracked=["scratch/é/a"], tracked_changed=["scratch/é/a"])
    assert deletion_log.append_rows(tmp_path, [row]) is True
    assert deletion_log.log_path(tmp_path) == tmp_path / ".coordinator-local" / "deletions.jsonl"
    assert deletion_log.read_notices(tmp_path) == [row]


def test_empty_batch_writes_nothing(tmp_path):
    assert deletion_log.append_rows(tmp_path, []) is True
    assert not (tmp_path / ".coordinator-local").exists()


def test_rotation_keeps_three_rotated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(deletion_log, "MAX_LOG_BYTES", 1)
    for i in range(7):
        deletion_log.append_rows(tmp_path, [_row(f"scratch/{i}")])
    files = _files(tmp_path)
    assert len(files) == 4
    assert sorted(json.loads(line)["path"] for line in _all_lines(tmp_path)) == [
        f"scratch/{i}" for i in (3, 4, 5, 6)
    ]


def test_below_the_bound_does_not_rotate(tmp_path):
    for i in range(3):
        deletion_log.append_rows(tmp_path, [_row(f"scratch/{i}")])
    assert len(_files(tmp_path)) == 1


def test_two_writers_racing_a_rotation_lose_no_row(tmp_path, monkeypatch):
    size = len(deletion_log._encode(_row("scratch/a-00")))
    # trap: a smaller bound rotates often enough to prune, which drops rows by design.
    monkeypatch.setattr(deletion_log, "MAX_LOG_BYTES", size * 30)
    start = threading.Barrier(2)

    def write(name):
        start.wait()
        for i in range(25):
            deletion_log.append_rows(tmp_path, [_row(f"scratch/{name}-{i:02d}")])

    threads = [threading.Thread(target=write, args=(n,)) for n in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_files(tmp_path)) > 1
    assert sorted(json.loads(line)["path"] for line in _all_lines(tmp_path)) == sorted(
        f"scratch/{n}-{i:02d}" for n in "ab" for i in range(25)
    )


def test_refused_rename_is_skipped_and_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(deletion_log, "MAX_LOG_BYTES", 1)
    deletion_log.append_rows(tmp_path, [_row("scratch/0")])

    def refuse(src, dst):
        raise PermissionError("sharing violation")

    with monkeypatch.context() as patched:
        patched.setattr(deletion_log.os, "rename", refuse)
        assert deletion_log.append_rows(tmp_path, [_row("scratch/1")]) is True
    assert len(_files(tmp_path)) == 1
    deletion_log.append_rows(tmp_path, [_row("scratch/2")])
    assert len(_files(tmp_path)) == 2


def test_a_failed_append_raises(tmp_path):
    (tmp_path / ".coordinator-local" / "deletions.jsonl").mkdir(parents=True)
    with pytest.raises(OSError):
        deletion_log.append_rows(tmp_path, [_row()])


def test_row_after_a_torn_line_is_read_back(tmp_path):
    path = deletion_log.log_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"ts":"' + _ts().encode() + b'","named_by":["a:1')
    row = _row()
    deletion_log.append_rows(tmp_path, [row])
    assert deletion_log.read_notices(tmp_path) == [row]


def test_no_repo_means_the_settings_home_log(tmp_path):
    assert deletion_log.append_rows(None, [_row(repo=str(tmp_path))]) is True
    path = deletion_log.log_path(None)
    assert path == deletion_log.settings_home() / "logs" / "deletions.jsonl"
    assert path.is_file()


def test_settings_home_rows_for_this_repo_only(tmp_path):
    mine = _row("scratch/mine", named_by=[], repo=str(tmp_path))
    other = _row("scratch/other", repo=str(tmp_path / "other"))
    deletion_log.append_rows(None, [mine, other])
    assert deletion_log.read_notices(tmp_path) == [mine]


def test_reader_keeps_only_rows_with_something_to_tell(tmp_path):
    quiet = _row("scratch/quiet", named_by=[])
    tracked = _row("scratch/tracked", named_by=[], tracked=["scratch/tracked"])
    unknown = _row("scratch/unknown", named_by=[], tracked="unknown")
    failed_lookup = _row("scratch/lookup", named_by=[], lookup_error="timeout")
    deletion_log.append_rows(tmp_path, [quiet, tracked, unknown, failed_lookup])
    assert sorted(r["path"] for r in deletion_log.read_notices(tmp_path)) == [
        "scratch/lookup", "scratch/tracked", "scratch/unknown",
    ]


def test_reader_skips_torn_and_old_rows_and_orders_newest_first(tmp_path):
    old = _row("scratch/old", ts=_ts(8))
    older = _row("scratch/six", ts=_ts(6))
    new = _row("scratch/new")
    deletion_log.append_rows(tmp_path, [old, older, new])
    with open(deletion_log.log_path(tmp_path), "ab") as handle:
        handle.write(b'{"named_by":["x:1"],"ts"\n\xff\xfe "named_by":["\n')
    assert [r["path"] for r in deletion_log.read_notices(tmp_path)] == ["scratch/new", "scratch/six"]


def test_reader_reads_rotated_files_inside_the_window_only(tmp_path, monkeypatch):
    monkeypatch.setattr(deletion_log, "MAX_LOG_BYTES", 1)
    deletion_log.append_rows(tmp_path, [_row("scratch/0")])
    deletion_log.append_rows(tmp_path, [_row("scratch/1")])
    assert len(deletion_log.read_notices(tmp_path)) == 2
    rotated = [f for f in _files(tmp_path) if f.name != "deletions.jsonl"][0]
    stale = (datetime.now(timezone.utc) - timedelta(days=9)).timestamp()
    os.utime(rotated, (stale, stale))
    assert [r["path"] for r in deletion_log.read_notices(tmp_path)] == ["scratch/1"]


def test_one_row_per_time_and_path(tmp_path):
    row = _row()
    deletion_log.append_rows(tmp_path, [row, dict(row, late=True)])
    deletion_log.append_rows(None, [dict(row, repo=str(tmp_path))])
    assert deletion_log.read_notices(tmp_path) == [row]


def test_missing_log_reads_empty(tmp_path):
    assert deletion_log.read_notices(tmp_path) == []


def test_a_failed_row_marks_its_entry_failed(tmp_path):
    row = dict(_row("scratch/x"), event="deleting", named_by=["a.py:1"])
    deletion_log.append_rows(tmp_path, [row, dict(row, event="failed")])
    (got,) = deletion_log.read_notices(tmp_path)
    assert got["event"] == "failed"


_RACER = """
import json, sys
from coordinator_core.ops import deletion_log
deletion_log.MAX_LOG_BYTES = int(sys.argv[3])
sys.stdin.readline()
for i in range(25):
    deletion_log.append_rows(sys.argv[1], [dict(json.loads(sys.argv[4]), path=f"scratch/{sys.argv[2]}-{i:02d}")])
"""


def test_two_processes_racing_a_rotation_lose_no_row(tmp_path):
    row = _row("scratch/a-00")
    bound = len(deletion_log._encode(row)) * 30
    root = str(Path(deletion_log.__file__).resolve().parents[2])
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _RACER, str(tmp_path), name, str(bound), json.dumps(row)],
            stdin=subprocess.PIPE, env={**os.environ, "PYTHONPATH": root}, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for name in "ab"
    ]
    for child in children:
        child.stdin.write("go\n")
        child.stdin.flush()
    for child in children:
        child.communicate(timeout=120)
        assert child.returncode == 0
    assert sorted(json.loads(line)["path"] for line in _all_lines(tmp_path)) == sorted(
        f"scratch/{n}-{i:02d}" for n in "ab" for i in range(25)
    )
