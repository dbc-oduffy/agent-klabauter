"""Size-bounded JSONL record of what the automatic deleters remove.

The log is ``<repo>/.coordinator-local/deletions.jsonl``, or
``<settings home>/logs/deletions.jsonl`` for a deleter working outside any repo.
A row is a JSON object; a row written to the settings-home log on a repo's behalf
carries ``repo``, set by the caller. When both fail, such a row goes to
``<git dir>/coordinator-deletions/deletions.jsonl``. Removing an emptied folder is not logged.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_append import append_line
from coordinator_core.git.git_dir import resolve_git_dir

LOG_RELPATH = ".coordinator-local/deletions.jsonl"
MAX_LOG_BYTES = 1_000_000
KEEP_GENERATIONS = 3

_SETTINGS_LOG_RELPATH = "logs/deletions.jsonl"
_UNLOGGED_RELPATH = "coordinator-deletions/deletions.jsonl"
_ROTATED_GLOB = "deletions.*.jsonl"
_APPEND_WAIT_SECS = 2.0
# invariant: the needles match `_encode`'s compact separators.
_NOTICE_NEEDLES = (b'"named_by":["', b'"tracked":["', b'"tracked":"unknown"', b'"lookup_error":"')
_SETTINGS_NEEDLES = (b'"repo":',)

RepoRoot = Optional[Union[str, Path]]


def log_path(repo_root: RepoRoot) -> Path:
    """The live log file for ``repo_root``, or the settings-home one for ``None``."""
    if repo_root is None:
        return settings_home() / _SETTINGS_LOG_RELPATH
    return Path(repo_root) / LOG_RELPATH


def unlogged_path(repo_root: Union[str, Path]) -> Path:
    """The last-resort log, on the repo's own volume and outside ``.coordinator-local``."""
    return resolve_git_dir(Path(repo_root)) / _UNLOGGED_RELPATH


def _encode(row: dict) -> bytes:
    return (json.dumps(row, separators=(",", ":")) + "\n").encode("ascii")


def _rotate(path: Path) -> None:
    """Move a full live log aside and drop all but the newest rotated files. A refused
    rename leaves the file for the next append."""
    try:
        if path.stat().st_size < MAX_LOG_BYTES:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        rotated = path.with_name(f"deletions.{stamp}-{os.getpid()}.jsonl")
        # trap: size is read again here so a racing run's fresh file is not rotated.
        if path.stat().st_size < MAX_LOG_BYTES:
            return
        os.rename(path, rotated)
    except OSError:
        return
    for old in sorted(path.parent.glob(_ROTATED_GLOB), reverse=True)[KEEP_GENERATIONS:]:
        try:
            old.unlink()
        except OSError:
            pass


def _ends_mid_line(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except FileNotFoundError:
        return False
    except OSError:
        return False


def append_rows(repo_root: RepoRoot, rows: Iterable[dict]) -> bool:
    """Append ``rows`` in one write.

    True when written; False when still queued, in which case it lands by itself
    later; raises `OSError` when it failed.
    """
    return _append(log_path(repo_root), rows)


def append_unlogged(repo_root: Union[str, Path], rows: Iterable[dict]) -> bool:
    """``append_rows`` for ``unlogged_path``; `OSError` when the repo has no ``.git``."""
    if not (Path(repo_root) / ".git").exists():
        raise OSError(f"no .git in {repo_root}")
    return _append(unlogged_path(repo_root), rows)


def _append(path: Path, rows: Iterable[dict]) -> bool:
    payload = b"".join(_encode(row) for row in rows)
    if not payload:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate(path)
    # trap: a full disk cuts a row short, and the next row would join it and be lost.
    if _ends_mid_line(path):
        payload = b"\n" + payload
    try:
        return append_line(path, payload, wait_secs=_APPEND_WAIT_SECS) is True
    except RuntimeError as exc:
        raise OSError(str(exc)) from exc


def _parse_ts(value: object) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _recent_rows(live: Path, cutoff: datetime, needles: "tuple[bytes, ...]") -> "Iterator[tuple[datetime, dict]]":
    """``(time, row)`` of every readable row newer than ``cutoff`` whose line holds a needle."""
    files = []
    for path in [live, *live.parent.glob(_ROTATED_GLOB)]:
        try:
            if path != live and path.stat().st_mtime < cutoff.timestamp():
                continue
        except OSError:
            continue
        files.append(path)
    for path in files:
        try:
            with open(path, "rb") as handle:
                for line in handle:
                    if not any(needle in line for needle in needles):
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    when = _parse_ts(row.get("ts"))
                    if when is not None and when >= cutoff:
                        yield when, row
        except OSError:
            continue


def _same_dir_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def read_notices(repo_root: Union[str, Path], max_age_days: float = 7) -> "list[dict]":
    """Rows the repo must hear about, newest first, one per ``(ts, path)``.

    From the repo's log: rows with a non-empty ``named_by``, a non-empty or
    ``"unknown"`` ``tracked``, or a ``lookup_error``. From the settings-home log:
    and the last-resort log: every row whose ``repo`` is this repo. A row whose
    deletion failed has ``event`` ``"failed"``.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    found = [
        (when, row)
        for when, row in _recent_rows(log_path(repo_root), cutoff, _NOTICE_NEEDLES)
        if row.get("named_by") or row.get("tracked") or row.get("lookup_error")
    ]
    here = _same_dir_key(str(repo_root))
    elsewhere = [log_path(None)]
    try:
        elsewhere.append(unlogged_path(repo_root))
    except Exception:
        pass
    found += [
        (when, row)
        for live in elsewhere
        for when, row in _recent_rows(live, cutoff, _SETTINGS_NEEDLES)
        if isinstance(row.get("repo"), str) and _same_dir_key(row["repo"]) == here
    ]
    unique: dict = {}
    for when, row in found:
        key = (row.get("ts"), str(row.get("path")))
        kept = unique.setdefault(key, (when, row))[1]
        if row.get("event") == "failed" and kept.get("event") != "failed":
            unique[key] = (when, dict(kept, event="failed"))
    return [row for _, row in sorted(unique.values(), key=lambda pair: pair[0], reverse=True)]
