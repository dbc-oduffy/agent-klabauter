"""
coordinator_core.distill.log_append — canonical distillation-log WRITER.

Purpose: agent-klabauter owns the canonical-log writer so a hand-rolled append can never drift the
format `_common.parse_distillation_log` consumes. Given (path, disposition, fate, run_id),
this module renders EXACTLY ONE canonical row —

    - <path> -> <disposition>, <fate> (run: <run_id>)

— grouped under a `## Run <run_id>` header. If the target file already has that header the
row goes at the end of its block; otherwise the header is opened at end-of-file.

Target files (layout: `log_store`): the old file takes the append only while no shard exists
and the result fits the `state/` blob limit; otherwise the rows go to the newest shard of the
current UTC month (or of a later month already on disk), opening the next number when a row
would not fit.

An append is planned (every row validated, every new file content computed and checked against
the commit gate's blob policy), then written, both under `log_lock`; `append_batch` is the way
to append. `undo_append` restores only files still holding exactly what the append wrote.

Negative-spec: this module never mutates existing rows, never reorders runs, and never
writes a disposition outside `_common.DISPOSITIONS` — a caller-supplied invalid disposition
raises ValueError rather than silently writing a row `_common`'s parser would skip. A batch
is all-or-nothing: a refused batch writes nothing. `log_lock` is not re-entrant.

Spec backlink: pln-distill-ceremony-mechanical-su-1bcb38 § C7
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.distill._common import DISPOSITIONS, _RUN_HEADER_RE
from coordinator_core.distill.log_store import (
    log_files,
    parse_shard_name,
    shard_dir,
    shard_name,
)
from coordinator_core.locked_write import LockTimeout, held_lock

__all__ = [
    "render_row",
    "append_row",
    "append_rows",
    "append_batch",
    "check_pending",
    "log_lock",
    "plan_append",
    "write_append",
    "undo_append",
    "AppendPlan",
    "LogAppendResult",
    "LogBusyError",
    "PartialLogWriteError",
]

_PENDING_MARKER = ".pending-append.json"


class LogBusyError(OSError):
    """The log lock was not acquired; nothing was written."""


class PartialLogWriteError(OSError):
    """Files still hold rows of a batch that is not wholly written or wholly undone.

    `partial_files` lists them; `conflicts` lists those another writer changed.
    """

    def __init__(
        self, partial_files: list[Path], conflicts: list[Path] | None = None, detail: str = ""
    ) -> None:
        self.partial_files = list(partial_files)
        self.conflicts = list(conflicts or [])
        message = "distillation log holds a partial batch in: " + ", ".join(map(str, self.partial_files))
        if self.conflicts:
            message += " (changed by another writer: " + ", ".join(map(str, self.conflicts)) + ")"
        if detail:
            message += f"; {detail}"
        super().__init__(message)


@contextmanager
def log_lock(log_path: Path) -> Iterator[None]:
    """Hold the cross-process lock of the log at `log_path`. Not re-entrant.

    Raises LogBusyError when it cannot be acquired.
    """
    acquired = False
    try:
        with held_lock(Path(os.path.abspath(log_path)), holder_label="distillation-log"):
            acquired = True
            yield
    except LockTimeout as exc:
        if acquired:
            raise
        raise LogBusyError(f"{log_path}: log is busy, nothing was written ({exc})") from exc


@dataclass(frozen=True)
class LogAppendResult:

    row_text: str
    header_opened: bool
    log_file: Path  # speculative: no production reader yet


@dataclass(frozen=True)
class AppendPlan:
    """A computed, not yet written, append: `(path, prior bytes or None, new bytes)` in write order."""

    writes: list[tuple[Path, bytes | None, bytes]]
    results: list[LogAppendResult]
    log_path: Path


def render_row(path: str, disposition: str, fate: str, run_id: str) -> str:
    """Render the exact canonical row text (no trailing newline) for one
    (path, disposition, fate, run_id) tuple: `- <path> -> <disposition>, <fate> (run: <run_id>)`.

    Raises ValueError if `disposition` is not one of `_common.DISPOSITIONS`, or if `path`,
    `fate`, or `run_id` is empty — a malformed row must never reach disk silently.
    """
    if disposition not in DISPOSITIONS:
        raise ValueError(
            f"render_row: disposition {disposition!r} not in {sorted(DISPOSITIONS)}"
        )
    if not path:
        raise ValueError("render_row: path must be non-empty")
    if not fate:
        raise ValueError("render_row: fate must be non-empty")
    if not run_id:
        raise ValueError("render_row: run_id must be non-empty")
    return f"- {path} -> {disposition}, {fate} (run: {run_id})"


def _line_bytes(line: str) -> int:
    return len(line.encode("utf-8")) + 1


class _LogFile:
    """One target file split once into run blocks, so each added row costs only its own size."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.prior: bytes | None = path.read_bytes()
        except FileNotFoundError:
            self.prior = None
        text = (self.prior or b"").decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        if lines[-1] == "":
            lines.pop()
        self.blocks: list[list[str]] = [[]]
        self.run_blocks: dict[str, list[str]] = {}
        self.size = 0
        self.added = False
        for line in lines:
            self._push(line)
            self.size += _line_bytes(line)

    def _push(self, line: str) -> None:
        match = _RUN_HEADER_RE.match(line)
        if match:
            self.blocks.append([line])
            self.run_blocks.setdefault(match.group("run_id"), self.blocks[-1])
        else:
            self.blocks[-1].append(line)

    def add(self, row_text: str, run_id: str, limit: int) -> bool | None:
        """Add one row: True if it opened a header, False if it joined one, None if over `limit`."""
        block = self.run_blocks.get(run_id)
        if block is not None:
            new_lines = [row_text]
        else:
            new_lines = [f"## Run {run_id}", row_text]
            if self.size:
                new_lines.insert(0, "")
        size = self.size + sum(_line_bytes(line) for line in new_lines)
        if size > limit:
            return None
        self.size = size
        self.added = True
        if block is not None:
            block.append(row_text)
            return False
        for line in new_lines:
            self._push(line)
        return True

    def new_bytes(self) -> bytes:
        return "".join(f"{line}\n" for block in self.blocks for line in block).encode("utf-8")


def _current_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _render_batch(rows: list[dict[str, str]]) -> list[tuple[str, str]]:
    if not rows:
        raise ValueError("append_rows: empty batch — at least one row is required")

    rendered: list[tuple[str, str]] = []
    for idx, row in enumerate(rows):
        try:
            missing = [k for k in ("path", "disposition", "fate", "run_id") if k not in row]
            if missing:
                raise ValueError(f"missing key(s): {', '.join(missing)}")
            row_text = render_row(row["path"], row["disposition"], row["fate"], row["run_id"])
            row_text.encode("utf-8")
            rendered.append((row_text, str(row["run_id"])))
        except ValueError as exc:
            raise ValueError(f"append_rows: row {idx}: {exc}") from exc
    return rendered


def _fill_old_file(
    log_path: Path, rendered: list[tuple[str, str]], limit: int
) -> tuple[list[_LogFile], list[LogAppendResult]] | None:
    target = _LogFile(log_path)
    results: list[LogAppendResult] = []
    for row_text, run_id in rendered:
        opened = target.add(row_text, run_id, limit)
        if opened is None:
            return None
        results.append(LogAppendResult(row_text, opened, log_path))
    return [target], results


def _fill_shards(
    log_path: Path, shards: list[Path], rendered: list[tuple[str, str]], limit: int
) -> tuple[list[_LogFile], list[LogAppendResult]]:
    directory = shard_dir(log_path)
    if directory == log_path:
        raise ValueError(f"{log_path}: over the state blob limit and has no suffix to shard under")
    # A later month already on disk (another box's clock is ahead) wins, so append order holds.
    on_disk = filter(None, (parse_shard_name(path.name) for path in shards))
    month, number = max([(_current_month(), 1), *on_disk])

    targets = [_LogFile(directory / shard_name(month, number))]
    results: list[LogAppendResult] = []
    for idx, (row_text, run_id) in enumerate(rendered):
        opened = targets[-1].add(row_text, run_id, limit)
        if opened is None and targets[-1].size:
            number += 1
            targets.append(_LogFile(directory / shard_name(month, number)))
            opened = targets[-1].add(row_text, run_id, limit)
        if opened is None:
            raise ValueError(f"append_rows: row {idx}: does not fit an empty shard of {limit} bytes")
        results.append(LogAppendResult(row_text, opened, targets[-1].path))
    return targets, results


def plan_append(log_path: Path, rows: list[dict[str, str]]) -> AppendPlan:
    """Validate `rows` and compute every file's new content. Writes nothing.

    Raises ValueError, naming the row or file, for a bad row, a row that fits no shard, or a
    result the `state/` blob policy refuses.
    """
    from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES, state_blob_violations

    rendered = _render_batch(rows)
    shards = [path for path in log_files(log_path) if path != log_path]
    filled = None if shards else _fill_old_file(log_path, rendered, STATE_BLOB_MAX_BYTES)
    if filled is None:
        filled = _fill_shards(log_path, shards, rendered, STATE_BLOB_MAX_BYTES)
    targets, results = filled

    writes: list[tuple[Path, bytes | None, bytes]] = []
    for target in targets:
        if not target.added:
            continue
        data = target.new_bytes()
        # The `state/` prefix makes the policy apply wherever --log-path points.
        violations = state_blob_violations([f"state/{target.path.name}"], lambda _path: data)
        if violations:
            raise ValueError(f"{target.path}: refused by the state blob policy ({violations[0]})")
        writes.append((target.path, target.prior, data))
    return AppendPlan(writes=writes, results=results, log_path=log_path)


def _read_or_none(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _restore(writes: list[tuple[Path, bytes | None, bytes]]) -> PartialLogWriteError | None:
    """Put back each file that holds exactly the new bytes. Unlocked; every file is attempted."""
    partial: list[Path] = []
    conflicts: list[Path] = []
    errors: list[str] = []
    for path, prior, new in reversed(writes):
        try:
            current = _read_or_none(path)
            if current == new:
                if prior is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, prior)
            elif current != prior:
                partial.append(path)
                conflicts.append(path)
        except OSError as exc:
            partial.append(path)
            errors.append(f"{path}: {exc}")
    if not partial:
        return None
    return PartialLogWriteError(partial, conflicts, "; ".join(errors))


def write_append(plan: AppendPlan) -> None:
    """Replace each planned file atomically, in order. The caller holds `log_lock`.

    On any exception, restores what was replaced and re-raises it; raises PartialLogWriteError
    from it when the restore is not clean. A multi-file write keeps a pending marker so that a
    killed process is detected by the next append.
    """
    marker = shard_dir(plan.log_path) / _PENDING_MARKER if len(plan.writes) > 1 else None
    attempted = 0
    try:
        if marker is not None:
            files = [
                {"name": path.name, "prior": _digest(prior), "new": _digest(new)}
                for path, prior, new in plan.writes
            ]
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(marker, json.dumps({"files": files}).encode("utf-8"))
        for path, prior, new in plan.writes:
            attempted += 1
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, new)
            if prior is None:
                # The atomic primitive creates a new file 0600; a log file is world-readable.
                with suppress(OSError):
                    os.chmod(path, 0o644)
        if marker is not None:
            marker.unlink()
    except BaseException as exc:
        failure = _restore(plan.writes[:attempted])
        if failure is not None:
            raise failure from exc
        if marker is not None:
            with suppress(OSError):
                marker.unlink()
        raise


def undo_append(plan: AppendPlan) -> None:
    """Restore the files `plan` wrote, under `log_lock`, leaving any another writer changed.

    Raises PartialLogWriteError naming the files that still hold rows of the batch.
    """
    try:
        with log_lock(plan.log_path):
            failure = _restore(plan.writes)
    except OSError as exc:
        paths = [path for path, _prior, _new in plan.writes]
        raise PartialLogWriteError(paths, detail=f"nothing was undone: {exc}") from exc
    if failure is not None:
        raise failure


def _check_pending(log_path: Path) -> None:
    directory = shard_dir(log_path)
    if directory == log_path:
        return
    marker = directory / _PENDING_MARKER
    raw = _read_or_none(marker)
    if raw is None:
        return
    try:
        files = [(directory / f["name"], f["prior"], f["new"]) for f in json.loads(raw)["files"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise PartialLogWriteError(
            [marker], detail=f"unreadable pending marker; check the log, then delete {marker}"
        ) from exc
    states = []
    for path, prior, new in files:
        current = _digest(_read_or_none(path))
        states.append((path, "new" if current == new else "prior" if current == prior else "other"))
    if {state for _path, state in states} in ({"new"}, {"prior"}):
        marker.unlink()
        return
    raise PartialLogWriteError(
        [path for path, state in states if state != "prior"],
        [path for path, state in states if state == "other"],
        f"an earlier append did not finish and nothing was written now; repair, then delete {marker}",
    )


def check_pending(log_path: Path) -> None:
    """Refuse if an earlier multi-file append was left partly written.

    Raises PartialLogWriteError for a partial batch, LogBusyError when the log is locked.
    """
    with log_lock(log_path):
        _check_pending(log_path)


def append_batch(log_path: Path, rows: list[dict[str, str]]) -> AppendPlan:
    """Plan and write `rows` as one batch under `log_lock`; returns the plan that was written."""
    with log_lock(log_path):
        _check_pending(log_path)
        plan = plan_append(log_path, rows)
        write_append(plan)
    return plan


def append_row(
    log_path: Path,
    path: str,
    disposition: str,
    fate: str,
    run_id: str,
) -> LogAppendResult:
    """Append one row; raises ValueError on a refused row. See `plan_append`."""
    render_row(path, disposition, fate, run_id)
    row = {"path": path, "disposition": disposition, "fate": fate, "run_id": run_id}
    return append_rows(log_path, [row])[0]


def append_rows(
    log_path: Path,
    rows: list[dict[str, str]],
) -> list[LogAppendResult]:
    """`append_batch`, returning one result per row, in input order."""
    return append_batch(log_path, rows).results
