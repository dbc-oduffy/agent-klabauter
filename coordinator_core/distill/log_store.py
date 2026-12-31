"""The one reader of the distillation log: the old file plus its monthly shards. Read-only.

For a log at `<dir>/<stem>.md` the shards are `<dir>/<stem>/<YYYY-MM>.md`, then `<YYYY-MM>-02.md`
and so on. Row readers go through these functions; the writer is `log_append`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from coordinator_core.distill._common import _ROW_RE, _RUN_HEADER_RE, NO_RUN_MARKER
from coordinator_core.session.record_homes import home_rel

__all__ = [
    "CANONICAL_LOG_RELPATH",
    "SHARD_DIR_RELPATH",
    "shard_dir",
    "shard_name",
    "parse_shard_name",
    "log_files",
    "read_log_text",
    "log_signature",
    "is_log_path",
]

SHARD_DIR_RELPATH = home_rel("distillation-log")
CANONICAL_LOG_RELPATH = f"{SHARD_DIR_RELPATH}.md"

_SHARD_NAME_RE = re.compile(r"([0-9]{4}-(?:0[1-9]|1[0-2]))(?:-([0-9]{2,}))?\.md")


def shard_dir(log_path: Path) -> Path:
    """The shard directory beside `log_path`."""
    return log_path.with_suffix("")


def shard_name(month: str, number: int) -> str:
    """File name of shard `number` (1-based) of `month` (`YYYY-MM`)."""
    return f"{month}.md" if number == 1 else f"{month}-{number:02d}.md"


def parse_shard_name(name: str) -> tuple[str, int] | None:
    """`(month, number)` for a shard file name, or None for a name `shard_name` never makes."""
    match = _SHARD_NAME_RE.fullmatch(name)
    if match is None:
        return None
    month, number = match.group(1), int(match.group(2) or 1)
    return (month, number) if shard_name(month, number) == name else None


def _exists(path: Path) -> bool:
    # Path.exists() can report an unreadable file as absent; only a missing file is absent here.
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    return True


def log_files(log_path: Path) -> list[Path]:
    """The files that make up the log, in append order: the old file if present, then the shards.

    Shards sort by (month, number). Any other file there is not part of the log: a conflicted copy
    holds stale rows, and a stale row can let clean-up delete an unread run. A missing shard
    directory means no shards; any other listing error propagates.
    """
    files = [log_path] if _exists(log_path) else []
    directory = shard_dir(log_path)
    if directory == log_path:
        return files
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return files
    shards = sorted((parsed, name) for name in names if (parsed := parse_shard_name(name)) is not None)
    return files + [directory / name for _parsed, name in shards]


def _has_row_before_a_header(text: str) -> bool:
    for line in text.splitlines():
        if _RUN_HEADER_RE.match(line):
            return False
        if _ROW_RE.match(line):
            return True
    return False


def read_log_text(log_path: Path, errors: str = "strict") -> str | None:
    """The text of every log file, newline-joined, or None only when no file exists.

    A shard with rows ahead of its first run header is preceded by `NO_RUN_MARKER`, so those rows
    do not join the last run of the file before it.
    An unreadable, undecodable or vanished file raises. A vanished one raises a plain OSError,
    never FileNotFoundError, so no caller mistakes it for an absent log.
    """
    files = log_files(log_path)
    if not files:
        return None
    parts: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors=errors)
        except FileNotFoundError as exc:
            raise OSError(f"log file vanished while being read: {path}") from exc
        if parts and _has_row_before_a_header(text):
            parts.append(NO_RUN_MARKER)
        parts.append(text)
    return "\n".join(parts)


def log_signature(log_path: Path) -> list:
    """`[newest mtime_ns, total size, [[name, mtime_ns, size], ...]]`, or `[]` when no file exists.

    JSON-stable, for cache keys. A file that vanishes mid-call raises a plain OSError.
    """
    entries: list[list] = []
    for path in log_files(log_path):
        try:
            st = os.stat(path)
        except FileNotFoundError as exc:
            raise OSError(f"log file vanished while being read: {path}") from exc
        entries.append([path.name, st.st_mtime_ns, st.st_size])
    if not entries:
        return []
    return [max(e[1] for e in entries), sum(e[2] for e in entries), entries]


def is_log_path(rel: str) -> bool:
    """True when repo-relative `rel` is the old log file or a shard directly in its shard directory."""
    path = PurePosixPath(str(rel).replace("\\", "/"))
    if path.as_posix() == CANONICAL_LOG_RELPATH:
        return True
    return path.parent.as_posix() == SHARD_DIR_RELPATH and parse_shard_name(path.name) is not None
