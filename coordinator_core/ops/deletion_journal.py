"""The one journal every automatic deleter calls around a deletion, and the Codex-worker check.

``before`` writes the rows ahead of the deletion, ``after`` records a failure, ``finish`` reports.
A log that cannot be written never stops a deletion: rows are held in memory and retried.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from coordinator_core.ops import deletion_log
from coordinator_core.ops.deletion_citations import Citations, tracked_scratch_citations
from coordinator_core.ops.deletion_tracked import TrackedFiles, fold_path

_SCRATCH_ROOTS = ("scratch", "state/scratch")
_MAX_NAMED = 5
_START_SLACK_SECS = 5.0
# A blocked log is tried again after this many times what the last try took, so retries stay a
# small share of the run however many rows are held.
_RETRY_COST_FACTOR = 10
_RETRY_MIN_SECS = 1.0

_WRITTEN, _QUEUED, _FAILED = "written", "queued", "failed"

_TRIGGER: ContextVar[Optional[str]] = ContextVar("deletion_trigger", default=None)

PathArg = Union[str, "os.PathLike[str]"]


@contextlib.contextmanager
def trigger_scope(name: str) -> Iterator[None]:
    """Name what started the deletions made inside the block, for journals given no trigger."""
    token = _TRIGGER.set(name)
    try:
        yield
    finally:
        _TRIGGER.reset(token)


def current_trigger() -> Optional[str]:
    """The name set by the enclosing ``trigger_scope``, or None."""
    return _TRIGGER.get()


_INTERPRETERS = ("python", "pypy", "bash", "sh", "zsh", "dash", "node", "pwsh", "powershell", "ruby", "perl")
_VALUE_FLAGS = ("-X", "-W", "-o", "-ExecutionPolicy")
_SCRIPT = re.compile(r"[^\s]+\.(?:py|pyw|sh|ps1|js|mjs|cjs|rb|pl)", re.IGNORECASE)
_MODULE = re.compile(r"[A-Za-z_][\w.]*")


def _script_name(argv: "list[str]") -> Optional[str]:
    """Base name of the script or program ``argv`` runs; inline code and arguments are never returned."""
    if not argv:
        return None
    head = argv[0]
    # trap: a rewritten process title puts the whole command line in argv[0].
    if " " in head and not os.path.exists(head):
        head = head.split()[0] if head.split() else ""
    program = os.path.basename(head)

    def script(value: str) -> str:
        name = os.path.basename(value)
        return name if _SCRIPT.fullmatch(name) else program

    if not program.lower().startswith(_INTERPRETERS):
        return program
    rest = iter(argv[1:])
    for arg in rest:
        if arg == "-m" and program.lower().startswith(("python", "pypy")):
            module = next(rest, "")
            return module if _MODULE.fullmatch(module) else program
        if arg in _VALUE_FLAGS:
            next(rest, None)
        elif arg.lower() == "-file":
            return script(next(rest, ""))
        elif arg.startswith(("--eval", "--print", "--command")):
            return program
        elif arg.startswith("-"):
            if not arg.startswith("--") and ("c" in arg.lower() or arg[1:2] in ("e", "E", "p")):
                return program
        else:
            return script(arg)
    return program


def _caller() -> dict:
    caller: dict = {"session": None, "pid": None, "command": None}
    try:
        from coordinator_core.group_em import read_pass

        caller["session"] = read_pass.caller_session_id()
    except Exception:
        pass
    try:
        from coordinator_core.warm import entry_seam

        caller["pid"] = entry_seam.isolated_caller_pid()
    except Exception:
        pass
    if caller["pid"] is not None:
        try:
            import psutil

            parent = psutil.Process(caller["pid"]).parent()
            if parent is not None:
                caller["command"] = _script_name(parent.cmdline()) or parent.name()
        except Exception:
            pass
    return caller


def _under_scratch(rel: str) -> bool:
    return fold_path(rel).startswith(tuple(root + "/" for root in _SCRATCH_ROOTS))


def _entry_of(key: str) -> str:
    """The scratch entry ``key`` belongs to: the run for ``scratch/warp/<run>/...``."""
    parts = key.split("/")
    head = 2 if parts[0] == "state" else 1
    depth = head + (2 if parts[head : head + 1] == ["warp"] else 1)
    return "/".join(parts[:depth])


class DeletionJournal:
    """One deleter's record of one run. No method raises.

    ``repo_root`` is None for a deleter working outside any repo. ``roots`` are the repo-relative
    folders the deleter cleans, read from the git index in one pass.
    """

    def __init__(
        self,
        repo_root: Optional[PathArg],
        deleter: str,
        trigger: Optional[str] = None,
        roots: Iterable[str] = (),
    ) -> None:
        self._repo = None if repo_root is None else Path(repo_root)
        self._deleter = deleter
        self._trigger = trigger or _TRIGGER.get() or f"unlabelled:{deleter}"
        self._roots = tuple(roots)
        self._tracked_files: Optional[TrackedFiles] = None
        self._citations: Optional[Citations] = None
        self._caller: Optional[dict] = None
        self._rows: "dict[str, dict]" = {}
        self._held: "list[dict]" = []
        self._blocked = False
        self._retried = False
        self._next_try = 0.0
        self._named: "dict[str, list[str]]" = {}
        self._tracked: "dict[str, tuple]" = {}
        self._failed: "set[str]" = set()
        self._unwritable: "list[str]" = []
        self.lookup_secs = 0.0

    def before(self, entries: "Iterable[tuple[PathArg, Optional[int]]]") -> None:
        """Record ``(path, bytes)`` entries about to be deleted, in one append."""
        try:
            rows = []
            for path, size in entries:
                row = self._build(path, size)
                self._rows[row["path"]] = row
                rows.append(row)
            if rows:
                self._send(rows)
        except Exception:
            pass

    def after(self, path: PathArg, error: object = None) -> None:
        """Call when the deletion of ``path`` ends; ``error`` is what it raised, if it failed."""
        try:
            if error is not None:
                stored = self._locate(path)[0]
                row = self._rows.get(stored) or self._build(path, None)
                self._failed.add(stored)
                number = error if isinstance(error, int) else getattr(error, "errno", None)
                failed = dict(row, event="failed", errno=number)
                if not self._held:
                    self._send([failed])
                    return
                self._held.append(failed)
            if self._held and (not self._retried or time.monotonic() >= self._next_try):
                self._retried = True
                self._retry()
        except Exception:
            pass

    def finish(self) -> dict:
        """Retry what is still held, fall back to the settings-home log, then to the one in the git
        dir, then to stderr, and report ``{named_inputs, tracked_deleted, log_unwritable}``."""
        try:
            self._retry()
            if self._held:
                self._unwritable = list(dict.fromkeys(self._unwritable + [r["path"] for r in self._held]))
                held, self._held = self._held, []
                self._fall_back(held)
        except Exception:
            pass
        return {
            "named_inputs": [{"path": p, "named_by": n} for p, n in self._named.items()],
            "tracked_deleted": self._tracked_report(),
            "log_unwritable": list(self._unwritable),
        }

    def _fall_back(self, held: "list[dict]") -> None:
        if self._repo is not None:
            rows = [dict(r, late=True, repo=os.path.abspath(self._repo)) for r in held]
            for append in (deletion_log.append_rows, deletion_log.append_unlogged):
                try:
                    if append(None if append is deletion_log.append_rows else self._repo, rows):
                        return
                except Exception:
                    continue
        for row in held:
            print(f"{self._deleter}: deletion not logged: {row['path']}", file=sys.stderr)

    def _tracked_report(self) -> "list[dict]":
        report = []
        for path, (tracked, changed) in self._tracked.items():
            if path in self._failed and isinstance(tracked, list):
                # trap: a failed deletion can be partial, so report only what is actually gone.
                tracked = [name for name in tracked if not os.path.lexists(os.path.join(self._repo or "", name))]
                changed = [name for name in changed if name in tracked]
                if not tracked:
                    continue
            report.append({"path": path, "tracked": tracked, "tracked_changed": changed})
        return report

    def _write(self, rows: "list[dict]") -> str:
        try:
            return _WRITTEN if deletion_log.append_rows(self._repo, rows) else _QUEUED
        except Exception:
            return _FAILED

    def _send(self, rows: "list[dict]") -> None:
        if self._blocked and time.monotonic() < self._next_try:
            self._held.extend(rows)
            return
        # trap: rows held from before a recovery go first, or a kill before ``finish`` loses them.
        if self._attempt([dict(row, late=True) for row in self._held] + rows):
            self._held = []
        else:
            self._held.extend(rows)

    def _attempt(self, rows: "list[dict]") -> bool:
        start = time.monotonic()
        written = self._write(rows) == _WRITTEN
        now = time.monotonic()
        self._blocked = not written
        self._next_try = 0.0 if written else now + max(_RETRY_MIN_SECS, _RETRY_COST_FACTOR * (now - start))
        if written:
            self._retried = False
        return written

    def _retry(self) -> None:
        if not self._held:
            return
        if self._attempt([dict(row, late=True) for row in self._held]):
            self._held = []

    def _locate(self, path: PathArg) -> "tuple[str, Optional[str]]":
        """``(path as logged, repo-relative posix path or None when outside the repo)``."""
        raw = os.fspath(path)
        if self._repo is None:
            return raw, None
        try:
            full = os.path.abspath(os.path.join(self._repo, raw))
            # trap: resolving the last component would follow a symlink entry away from what is deleted.
            full = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
            rel = Path(os.path.relpath(full, os.path.realpath(self._repo))).as_posix()
        except (OSError, ValueError):
            return raw, None
        if rel == "." or rel == ".." or rel.startswith("../"):
            return raw, None
        return rel, rel

    def _build(self, path: PathArg, size: Optional[int]) -> dict:
        stored, rel = self._locate(path)
        if self._caller is None:
            self._caller = _caller()
        row = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "deleting",
            "late": False,
            "deleter": self._deleter,
            "trigger": self._trigger,
            "caller": self._caller,
            "path": stored,
            "bytes": size,
            "named_by": [],
            "lookup_error": None,
            "tracked": [],
            "tracked_changed": [],
        }
        if rel is None:
            return row
        if _under_scratch(rel):
            row["named_by"], row["lookup_error"] = self._named_by(rel)
            if row["named_by"]:
                self._named[stored] = row["named_by"]
        try:
            if self._tracked_files is None:
                self._tracked_files = TrackedFiles(self._repo, self._roots)
            row["tracked"], row["tracked_changed"] = self._tracked_files.entry(rel)
        except Exception:
            row["tracked"] = "unknown"
        if row["tracked"]:
            self._tracked[stored] = (row["tracked"], row["tracked_changed"])
        return row

    def _named_by(self, rel: str) -> "tuple[list[str], Optional[str]]":
        if self._citations is None:
            start = time.monotonic()
            try:
                self._citations = tracked_scratch_citations(self._repo)
            except Exception as exc:
                self._citations = Citations({}, f"lookup failed: {type(exc).__name__}")
            self.lookup_secs = time.monotonic() - start
        key = rel.lower()
        by_entry = self._citations.by_entry
        entry = _entry_of(key)
        names = list(by_entry.get(entry, ()))
        if entry == key:
            prefix = key + "/"
            for other, cites in by_entry.items():
                if other.startswith(prefix):
                    names += cites
        return list(dict.fromkeys(names))[:_MAX_NAMED], self._citations.error


def codex_scratch_in_use(repo_root: PathArg) -> bool:
    """True while a live Codex worker's cwd is ``repo_root`` or under it.

    A worker that cannot be verified counts as live: keeping a folder is recoverable.
    """
    try:
        import psutil

        from coordinator_core.codex_runner import roster

        if roster.has_unreadable_live_record():
            return True
        root = fold_path(os.path.normcase(os.path.realpath(repo_root)))
        for record in roster.live_records():
            cwd = record.get("cwd")
            if not isinstance(cwd, str) or not cwd:
                continue
            here = fold_path(os.path.normcase(os.path.realpath(cwd)))
            if here != root and not here.startswith(os.path.join(root, "")):
                continue
            try:
                started = psutil.Process(int(record["pid"])).create_time()
                # trap: a reused pid reads as live; its process is younger than the record.
                if started > float(record["start_epoch"]) + _START_SLACK_SECS:
                    continue
            except psutil.NoSuchProcess:
                continue
            except Exception:
                pass
            return True
        return False
    except Exception:
        return True
