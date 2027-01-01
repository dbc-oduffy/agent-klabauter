"""Shared bounded JSONL journals for Unimatrix delivery and receipt writers."""

from __future__ import annotations
import json
import os
import tempfile
import time
from pathlib import Path

from _unimatrix.transport import lock_file

KEEP = 500
REPLACE_ATTEMPTS = 5
REPLACE_BACKOFF_SECONDS = 0.02
LOCK_WAIT_SECONDS = 0.45


def _tail(file, limit):
    end = file.seek(0, os.SEEK_END)
    chunks = []
    newlines = 0
    while end and newlines <= limit:
        start = max(0, end - 16384)
        file.seek(start)
        chunk = file.read(end - start)
        chunks.append(chunk)
        newlines += chunk.count(b"\n")
        end = start
    return b"".join(reversed(chunks)).splitlines(keepends=True)[-limit:]


def _stamp(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def replace(path, rows, data):
    """Publish `rows` then `data` as the whole of `path`, atomically and owner-only; a failure leaves the old file and no temp."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.writelines(rows)
            out.write(data)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # a reader holding the target open blocks the replace on some systems
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_BACKOFF_SECONDS * (attempt + 1))
    finally:
        Path(tmp).unlink(missing_ok=True)


def append(path, row, keep=KEEP):
    """Keep the latest 'keep' records after exceeding twice that count; readers see complete replacements."""
    path = Path(path)
    data = (json.dumps(row) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    # invariant: this lock inode survives journal replacement. Its count is only a checked cache.
    fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as guard:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while not lock_file(guard, windows=os.name == "nt"):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"journal busy: {path.name}")
            time.sleep(.001)
        guard.seek(1)
        try:
            cached = json.loads(guard.read(256))
        except ValueError:
            cached = None
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        compact = None
        with os.fdopen(fd, "a+b") as journal:
            stat = os.fstat(fd)
            if (isinstance(cached, list) and len(cached) == 2 and cached[0] == _stamp(stat)
                    and type(cached[1]) is int and cached[1] >= 0):
                count = cached[1]
            else:
                rows = _tail(journal, 2 * keep)
                if rows and not rows[-1].endswith(b"\n"):
                    last = rows[-1]
                    try:
                        json.loads(last)
                    except ValueError:
                        journal.truncate(stat.st_size - len(last))
                        rows.pop()
                    else:
                        journal.write(b"\n")
                        journal.flush()
                count = len(rows)
            if count >= 2 * keep:
                compact = _tail(journal, keep - 1) if keep > 1 else []
            else:
                journal.write(data)
                journal.flush()
                stamp = _stamp(os.fstat(fd))
                count += 1
        if compact is not None:
            replace(path, compact, data)
            stamp, count = _stamp(path.stat()), len(compact) + 1
        try:
            guard.seek(1)
            guard.write(json.dumps([stamp, count]).encode("ascii"))
            guard.truncate()
        except OSError:
            pass
