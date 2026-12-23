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
the commit gate's blob policy), then written; `undo_append` restores what was there before.

Negative-spec: this module never mutates existing rows, never reorders runs, and never
writes a disposition outside `_common.DISPOSITIONS` — a caller-supplied invalid disposition
raises ValueError rather than silently writing a row `_common`'s parser would skip. A batch
is all-or-nothing: a refused batch writes nothing.

Spec backlink: pln-distill-ceremony-mechanical-su-1bcb38 § C7
"""

from __future__ import annotations

import os
from contextlib import suppress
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

__all__ = [
    "render_row",
    "append_row",
    "append_rows",
    "plan_append",
    "write_append",
    "undo_append",
    "AppendPlan",
    "LogAppendResult",
]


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
    return AppendPlan(writes=writes, results=results)


def write_append(plan: AppendPlan) -> None:
    """Replace each planned file atomically, in order. On OSError restore those already replaced and re-raise."""
    for idx, (path, prior, new) in enumerate(plan.writes):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, new)
            if prior is None:
                # The atomic primitive creates a new file 0600; a log file is world-readable.
                with suppress(OSError):
                    os.chmod(path, 0o644)
        except OSError:
            undo_append(AppendPlan(writes=plan.writes[:idx], results=[]))
            raise


def undo_append(plan: AppendPlan) -> None:
    """Put every planned file back: restore its prior bytes, or unlink one that did not exist.

    Every file is attempted; the first OSError is raised afterwards.
    """
    failure: OSError | None = None
    for path, prior, _new in reversed(plan.writes):
        try:
            if prior is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, prior)
        except OSError as exc:
            failure = failure or exc
    if failure is not None:
        raise failure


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
    """Plan then write `rows` as one batch; one result per row, in input order."""
    plan = plan_append(log_path, rows)
    write_append(plan)
    return plan.results
