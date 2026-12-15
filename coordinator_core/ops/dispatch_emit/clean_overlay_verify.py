"""Clean-overlay verify: run a landing set's scoped tests in ONE persistent clean mirror of the repo, moved to
the measured candidate commit (HEAD plus only the landing set), so a peer's dirty tracked file or uncommitted
module can neither fail nor falsely green the verdict.

The mirror is an `init` borrowing the source's objects (no `git clone`) under `temp_layout.coordinator_temp_root(root)`, advanced between verifies by
`diff-tree` plus `update-index --index-info` and `checkout-index` (`read-tree` re-reads every tree object: seconds) so a verify writes only the paths that differ, and serialised on a per-mirror
lock. Runs in the workflow verify stage (`python -m coordinator_core.ops.dispatch_emit.clean_overlay_verify
--run-id <run>`), never inside an engine op: it writes `overlay-verdict.json` beside the run's `measured-rev.json`,
keyed to the landing set's blob shas and the base sha. `dispatch.land_run` only calls `check_verdict`: a file read, plus one
`git diff --name-only` when the base advanced. `--export-run -- <argv>` runs a test command in the mirror at HEAD plus the run's declared paths."""

from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Collection, ContextManager, Iterator, Mapping, Optional, Sequence

from coordinator_core import run_scratch, temp_layout
from coordinator_core.git.run import _git_exe, run_git
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import repo_gate_env
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.test_count_citation import (
    CAUSE_EMPTY_ARGV,
    CAUSE_OWN_DELTA_MISSING,
    CAUSE_ZERO_TESTS,
    STALE_DETAIL,
    UNCOUNTED_CAUSES,
)
from coordinator_core.ops.dispatch_emit.interpreter_pin import (
    REMEDY,
    SOURCE_KEY,
    InterpreterPinDefect,
    is_foreign,
    resolve_test_runner_python,
)
from coordinator_core.session.record_homes import home_rel
from coordinator_core.testing import scoped_pytest, spawn_depth
from coordinator_core.timestamps import with_age
from coordinator_core import win_portability
from coordinator_core.win_portability import LaunchableRefusal, no_console_creationflags, resolve_launchable

VERDICT_FILE = "overlay-verdict.json"

MIRROR_DIRNAME = "clean-mirror"
MIRROR_SLOTS = 4
MIRROR_WAIT_S = 90.0
MIRROR_POLL_S = 0.25
SETUP_TIMEOUT_S = 60
TEST_TIMEOUT_S = 120
PYTEST_STALL_S = 120
STALL_RETRY_SCALE_MIN = 2.0
STALL_RETRY_SCALE_MAX = 8.0
# Silence allowed before pytest's first byte: a cold start (imports, conftest, collection) prints nothing, and its
# length tracks interpreter start under peer load, not test progress, so it is never measured against the stall window.
PYTEST_STARTUP_S = 120
IMPORTER_CAP = 25
_NOTE_FAILING_IDS = 8
_PYTEST_FAILED = 1
_PYTEST_INTERRUPTED = 2
_PYTEST_NO_TESTS = 5
_EMPTY_CAUSE = "\n[overlay-verify] collected zero tests serially and unnarrowed with no tier deselection\n"
_OUTPUT_TAIL = 2000
_STATE_FILE = "state.json"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_ADD_BATCH = 200


@dataclass(frozen=True)
class OverlayVerdict:
    """`verdict` is "green" (tests ran and passed), "red" (a test failed or a test file failed to collect),
    "pre_existing" (every failing test also fails at the base sha or at the repo's current HEAD: lands with an advisory),
    "environment_defect" (the pinned interpreter does not resolve, or a dependency the repo does not carry is
    not installed under the interpreter: the tests could not judge the candidate; lands with an advisory) or "inconclusive"
    (no mirror or no test ran: land_run refuses it unless `timed_out`). "missing" (no verdict was produced) is
    built by `check_verdict`: land_run lands it with an advisory. `detail` is the tail of the runner output or
    the reason. `timed_out` is True only on an "inconclusive" whose seeds pytest stalled (no output for
    `PYTEST_STALL_S`); every other inconclusive keeps it False. `failing` is the FAILED/ERROR node ids that made
    a "red" or "pre_existing" verdict (empty on every other verdict). `argv` is the pytest argv (with its
    `--basetemp`) of each run behind the verdict, one shell-joined string per run; `cause` is
    `ZERO_RUN_TEST_INFRA` when every outcome was a setup error, else `""`. `guard_refusal` is the verbatim text
    of the guard that ended or refused the run's pytest command, else `""`; a zero-run halt quotes it.
    `summaries` is each pytest invocation's own `label: summary line` when seeds and the importer shard both
    ran, else empty; `failing` is their union. `foreign_untracked` and `foreign_untracked_parked` name the
    untracked paths another run claims that were left out of the seeds (a live owner; a parked, halted or
    abandoned owner)."""

    verdict: str
    detail: str = ""
    seeds: tuple = field(default_factory=tuple)
    timed_out: bool = False
    failing: tuple = field(default_factory=tuple)
    argv: tuple = field(default_factory=tuple)
    cause: str = ""
    guard_refusal: str = ""
    summaries: tuple = field(default_factory=tuple)
    foreign_untracked: tuple = field(default_factory=tuple)
    foreign_untracked_parked: tuple = field(default_factory=tuple)

    @property
    def red(self) -> bool:
        return self.verdict == "red"


class PytestStalled(subprocess.TimeoutExpired):
    """A watched run produced no output for its stall interval; `str(exc)` names the silence and the last
    progress point. A `TimeoutExpired`, so every timeout handler of a bounded run also catches it."""

    def __init__(self, argv, stall_s: float, elapsed_s: float, progress: str, output: bytes = b"") -> None:
        super().__init__(argv, stall_s, output=output or None)
        self.progress = progress
        self._text = f"pytest stalled: no output for {stall_s:g}s (after {elapsed_s:.0f}s running); last progress: {progress}"

    def __str__(self) -> str:
        return self._text

    def after(self, first: "PytestStalled") -> "PytestStalled":
        """This stall as the retry of `first`: the text names both attempts."""
        self._text = f"pytest stalled on both attempts: attempt 1: {first}; attempt 2 (retry): {self._text}"
        return self


def stall_retry_window() -> float:
    """The no-output window of the one retry after a stall: `PYTEST_STALL_S` times the 1-minute load per core,
    clamped to `[STALL_RETRY_SCALE_MIN, STALL_RETRY_SCALE_MAX]`. `os.getloadavg` is POSIX-only, so a host
    without it (Windows) gets the minimum scale. Never below `PYTEST_STALL_S`."""
    return PYTEST_STALL_S * _load_scale()


def _load_scale() -> float:
    """The 1-minute load per core clamped to `[STALL_RETRY_SCALE_MIN, STALL_RETRY_SCALE_MAX]`; the minimum
    where `os.getloadavg` is absent (Windows)."""
    try:
        per_core = os.getloadavg()[0] / (os.cpu_count() or 1)
    except (AttributeError, OSError):
        per_core = 0.0
    return min(STALL_RETRY_SCALE_MAX, max(STALL_RETRY_SCALE_MIN, per_core))


_RESULT_LINE_RE = re.compile(r"^[.FEsxX]+(?:\s+\[\s*\d+%\])?$")


def _last_progress(raw: bytes) -> str:
    """Where a pytest `-q` run's output stopped: the count of test results reported (dots, F, E, s, x) and
    the last output line, or "no output yet" when it never printed."""
    lines = [ln.strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        return "no output yet (still starting or collecting)"
    done = sum(len(ln.split("[")[0].strip()) for ln in lines if _RESULT_LINE_RE.match(ln))
    return f"{done} test result(s) reported, last output line {lines[-1][-200:]!r}"


_now = time.monotonic  # the stall clock's seam: tests swap it to cross a stall window without waiting


def _watched(proc, close, argv: list, stall_s: float) -> subprocess.CompletedProcess:
    """Drain `proc`'s stdout and stderr on reader threads until it exits; any new output, or a change in the
    tree's CPU time (`close.tree_cpu_s`, where readable), resets the stall clock.
    A silence of `stall_s` (`collect_startup_s()` if longer, before the first byte) with an idle tree closes the
    tree and raises `PytestStalled`. Output is read in whatever chunks the pipe
    holds (pytest `-q` prints dots with no newline), so a slow test file that keeps reporting never stalls.
    Collection prints no count to a pipe, so tree CPU is the collect-progress signal: a collecting tree burns
    CPU and keeps extending the window. Where `tree_cpu_s` is absent or returns None the window is wall-clock."""
    arrived: list = []
    streams: tuple = ([], [])
    clock = [_now()]
    started = clock[0]
    startup_s = collect_startup_s()

    def drain(index: int, pipe) -> None:
        try:
            while True:
                chunk = pipe.read1(65536) if hasattr(pipe, "read1") else pipe.read(65536)
                if not chunk:
                    return
                streams[index].append(chunk)
                arrived.append(chunk)
                clock[0] = _now()
        except (OSError, ValueError):
            return

    readers = [threading.Thread(target=drain, args=(i, p), daemon=True) for i, p in enumerate((proc.stdout, proc.stderr))]
    for reader in readers:
        reader.start()
    tick = min(0.5, max(stall_s / 4, 0.01))
    cpu_of = getattr(close, "tree_cpu_s", None)
    last_cpu = None
    try:
        while True:
            try:
                proc.wait(timeout=tick)
                break
            except subprocess.TimeoutExpired:
                if cpu_of is not None:
                    try:
                        cpu = cpu_of()
                    except Exception:
                        cpu = None
                    if cpu is not None:
                        if last_cpu is not None and cpu != last_cpu:
                            clock[0] = _now()
                        last_cpu = cpu
                window = stall_s if arrived else max(stall_s, startup_s)
                if _now() - clock[0] >= window:
                    progress = _last_progress(b"".join(arrived))
                    close()
                    proc.wait()
                    raise PytestStalled(argv, window, _now() - started, progress, b"".join(arrived))
    finally:
        close()
        for reader in readers:
            reader.join(timeout=5)
    out, err = (b"".join(s).decode("utf-8", errors="replace") for s in streams)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


EXPORT_GUARD_POLL_S = 2.0
_CLAIMED_EXIT_WAIT_S = 5.0  # the longest a main thread yields to a guard that has decided to exit 2
_EXPORT_GUARD: "Optional[_ExportGuard]" = None  # the running `--export-run` leg's guard; `_run` publishes the test child to it


class _ExportGuard:
    """Daemon watcher of one `--export-run` leg. Every `EXPORT_GUARD_POLL_S` it reads the run's `halted.json` and
    probes the launching parent's pid; it also bounds the pre-child phase by `deadline_s`. When the run turns
    halted (a marker already halted at start never fires; it arms once the marker reads anything else), the
    parent is gone, or no test child exists past the deadline, it closes the published child's tree, prints a typed
    `EXPORT_INFRA_LINE` and `os._exit(2)`s, because the main thread may sit in a CPU-bound loop and `os._exit` skips
    every `finally`: the mirror slot is released only by `_mirror_lock`'s dead-holder reclaim. No wall on the child."""

    def __init__(self, root: Path, run_id: str, deadline_s: float, parent_pid: int) -> None:
        self.root, self.run_id, self.deadline_s, self.parent_pid = root, run_id, deadline_s, parent_pid
        self._lock = threading.Lock()
        self._close: Optional[Callable[[], object]] = None
        self._child_seen = False
        self._stop = threading.Event()
        self._claimed = threading.Event()
        self._started = time.monotonic()
        self._armed = self._halted() is False
        self._reason_failed = False

    def _halted(self) -> Optional[bool]:
        """True when the run's marker reads halted, False when it reads otherwise or is absent, None when unreadable."""
        from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

        try:
            record = halted_run.read_strict(ask_contract.record_dir(self.root, self.run_id))
        except (ValueError, OSError):
            return None
        return bool(record) and record.get("status") == halted_run.STATUS_HALTED

    def child_started(self, close: Callable[[], object]) -> None:
        with self._lock:
            self._close, self._child_seen = close, True

    def child_ended(self) -> None:
        self._await_claimed_exit()
        with self._lock:
            self._close = None

    def _await_claimed_exit(self) -> None:
        """Once `_reason` has decided the leg stops, a main-thread `child_ended`/`stop` waits for the exit instead of
        racing the guard for the lock and letting the leg run on past a halt."""
        if self._claimed.is_set() and not self._stop.is_set():
            time.sleep(_CLAIMED_EXIT_WAIT_S)

    def stop(self) -> None:
        self._await_claimed_exit()
        with self._lock:
            self._stop.set()

    def _reason(self) -> Optional[tuple]:
        """The stop decision (see `_decide`); a decision to stop is claimed before it is returned."""
        found = self._decide()
        if found is not None:
            self._claimed.set()
        return found

    def _decide(self) -> Optional[tuple]:
        from coordinator_core.group_em.session_registry import pid_alive

        halted = self._halted()
        if halted is False:
            self._armed = True
        elif halted and self._armed:
            return HALTED_STAGE, f"run {self.run_id} was marked halted; the leg and its child stop"
        if not pid_alive(self.parent_pid):
            return ORPHAN_STAGE, f"launching parent pid {self.parent_pid} is gone; the leg and its child stop"
        elapsed = time.monotonic() - self._started
        if not self._child_seen and elapsed > self.deadline_s:
            return OVERLAY_STAGE, (
                f"clean export pre-child deadline: overlay build ran {elapsed:.0f}s with no test child "
                f"(budget {self.deadline_s:g}s, {budget_source(self.deadline_s)})"
            )
        return None

    def _watch(self, poll_s: float) -> None:
        while not self._stop.wait(poll_s):
            try:
                found = self._reason()
            except Exception as exc:
                if not self._reason_failed:
                    self._reason_failed = True
                    print(f"export-run guard: stop check failed ({exc!r}); retrying each poll", file=sys.stderr, flush=True)
                continue
            if found is None:
                continue
            self._fire(*found)

    def _fire(self, tag: str, detail: str) -> None:
        """Close the child's tree and exit 2 while holding the lock: the main thread's `stop` and `child_ended` block
        on it, so a killed child cannot let the interpreter finalize against this exit (a crash, exit 0xC0000409).
        Returns only when `stop` already ran."""
        self._lock.acquire()
        if self._stop.is_set():
            self._lock.release()
            return
        if self._close is not None:
            try:
                self._close()
            except Exception:
                pass
        print(f"{EXPORT_INFRA_LINE} [{tag}]: {detail}", file=sys.stderr, flush=True)
        sys.stdout.flush()
        os._exit(2)

    def start(self) -> "_ExportGuard":
        threading.Thread(target=self._watch, args=(EXPORT_GUARD_POLL_S,), daemon=True, name="export-run-guard").start()
        return self


def _close_once(close: Callable[[], object]) -> Callable[[], object]:
    """`close` made safe across threads: the first caller runs it, any other (the guard's `_fire` against
    `_watched`'s exit path) returns at once. The capped job's own close is not re-entrant."""
    taken = threading.Lock()
    done = [False]

    def once() -> None:
        with taken:
            if done[0]:
                return None
            done[0] = True
        close()

    for name in ("tree_cpu_s", "cap_unsupported"):
        if hasattr(close, name):
            setattr(once, name, getattr(close, name))
    return once


_PATHSPEC_BATCH_CHARS = 16000  # argv characters of pathspecs per `diff` spawn, under the Windows command-line limit
_PLAIN_GIT = frozenset({"diff", "ls-tree", "update-index", "diff-tree", "write-tree", "add", "grep"})


def _plain_git_args(args: Sequence[str]) -> bool:
    """`args` (after `git`) run a `_PLAIN_GIT` subcommand, past any leading global option."""
    return next((a for a in args if not a.startswith("-")), "") in _PLAIN_GIT


def _run(
    argv: list, cwd: Path, timeout: Optional[float], env: Optional[dict] = None, stdin_text: Optional[str] = None,
    *, stall_s: Optional[float] = None,
) -> subprocess.CompletedProcess:
    """Run `argv` in a capped job (a killpg session off Windows); the tree is closed on every exit, so a
    stalled or timed-out pytest leaves no grandchild. `stdin_text` (NUL-terminated records, no newline) feeds
    stdin. With `stall_s` the run has no total wall: it ends when it exits, or raises `PytestStalled` after
    `stall_s` seconds of silence (stdin is closed and the child runs unbuffered, because a piped pytest holds its
    dots until exit and would read as silent; `timeout` is ignored). Otherwise raises
    `subprocess.TimeoutExpired` at `timeout`. A short git plumbing call (`_PLAIN_GIT`) goes through `run_git`
    instead: the capped job costs ~230ms of process time per spawn, and git plumbing holds no grandchild."""
    if stall_s is None and env is None and len(argv) > 1 and argv[0] == _git_exe() and _plain_git_args(argv[1:]):
        done = run_git(
            argv[1:], cwd=str(cwd), input=None if stdin_text is None else stdin_text.encode("utf-8", "surrogateescape"),
        )
        if done.timed_out:
            raise subprocess.TimeoutExpired(argv, TEST_TIMEOUT_S if timeout is None else timeout)
        return subprocess.CompletedProcess(argv, done.returncode, done.stdout, done.stderr)
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job

    if stall_s is not None:
        proc, close = spawn_in_capped_job(
            argv,
            popen_kwargs=dict(
                cwd=str(cwd), env={**(os.environ if env is None else env), "PYTHONUNBUFFERED": "1"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **no_console_creationflags(),
            ),
            background=True,
        )
        close = _close_once(close)
        guard = _EXPORT_GUARD
        if guard is not None:
            guard.child_started(close)
        try:
            return _watched(proc, close, argv, stall_s)
        finally:
            if guard is not None:
                guard.child_ended()
    proc, close = spawn_in_capped_job(
        argv,
        popen_kwargs=dict(
            cwd=str(cwd), env=env, stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", **no_console_creationflags(),
        ),
        background=True,
    )
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        close()
        proc.communicate()
        raise
    finally:
        close()
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _gate_python(root: Path) -> str:
    """The interpreter the repo's test gate pins (same ladder as `retest_targeted`), via the shared
    `coordinator_core.pyresolve.pytest_python` the review test leg also uses.
    Raises `InterpreterPinDefect` for a foreign root without a usable pin; `verify` returns an environment defect first."""
    from coordinator_core.pyresolve import pytest_python

    return pytest_python(root)


ENV_DEFECT = "environment_defect"

_MISSING_MODULE_RE = re.compile(r"\b(?:ModuleNotFoundError|ImportError): No module named ['\"]([\w.]+)['\"]")
_WALK_SKIP = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", "site-packages"})


def _repo_module_names(root: Path) -> frozenset:
    """Every top-level-importable name the repo carries (each directory component and each `.py` stem of
    every tracked or untracked path), from one `git ls-files` listing; one `os.walk` when git fails."""
    names: set = set()
    try:
        out = run_git(
            ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=str(root), timeout=30,
        ).stdout
        paths = [p for p in out.split("\0") if p]
    except (OSError, subprocess.SubprocessError):
        paths = []
    if not paths:
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in _WALK_SKIP]
            names.update(dirs)
            names.update(f[:-3] for f in files if f.endswith(".py"))
        return frozenset(names)
    for path in paths:
        parts = path.split("/")
        names.update(parts[:-1])
        if parts[-1].endswith(".py"):
            names.add(parts[-1][:-3])
    return frozenset(names)


_SUMMARY_LINE_RE = re.compile(r"^(?:FAILED|ERROR) .*$", re.MULTILINE)


def _is_non_import_failure(line: str) -> bool:
    """A pytest FAILED/ERROR summary line that is not an import failure; a bare `ERROR <file>` (a collection
    error pytest prints without its message) is not counted, its message sits in the output body."""
    if "ImportError" in line or "No module named" in line:
        return False
    return line.startswith("FAILED") or " - " in line


def _missing_dependencies(output: str, root: Path) -> list:
    """Top-level modules the test output reports as not installed that the repo does not carry, sorted; empty
    when nothing is missing, any missing module belongs to the repo (a red), or any FAILED/ERROR summary
    line is not an import failure (a real red the missing module would otherwise mask)."""
    names = {m.split(".")[0] for m in _MISSING_MODULE_RE.findall(output)}
    if not names:
        return []
    if any(_is_non_import_failure(ln) for ln in _SUMMARY_LINE_RE.findall(output)):
        return []
    carried = _repo_module_names(root)
    return [] if names & carried else sorted(names)


_TEST_OUTCOME_RE = re.compile(
    r"\b\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed)\b|\bno tests ran\b|\bcollected \d+ items?\b"
)


def guard_exit(returncode: int, output: str) -> bool:
    """True when a non-zero pytest exit never ran a test: no failing node id, no outcome count, no
    collection error and no teardown-only error, i.e. a repo conftest or plugin guard (an interpreter or
    dependency check) ended the process before any test was collected."""
    if returncode == 0 or failing_ids(output) or _TEST_OUTCOME_RE.search(output):
        return False
    return not (collection_error(returncode, output) or teardown_only_error(returncode, output))


def engine_python_command(root: Path) -> str:
    """`_gate_python(root)` as a token safe to paste into a Bash command: an absolute path is posix-slashed
    and double-quoted when it holds whitespace; a pinned bare name or launcher clause is returned as declared.
    Never a bare `python`: an agent's PATH `python` can lack `coordinator_core`."""
    try:
        py = _gate_python(root)
    except InterpreterPinDefect:
        from coordinator_core.pyresolve import _console_sibling

        py = _console_sibling(sys.executable) or sys.executable
    if Path(py).is_absolute():
        py = Path(py).as_posix()
        return f'"{py}"' if any(c.isspace() for c in py) else py
    return py


_PASSED_RE = re.compile(r"\b\d+ passed\b")
_NOT_PASSED_RE = re.compile(r"\b\d+ (?:failed|errors?)\b|^(?:FAILED|ERROR) ", re.MULTILINE)
_TEARDOWN_MARKERS = ("pytest_sessionfinish", "pytest_unconfigure", "cleanup_dead_symlinks", "pytest_terminal_summary")
_PYTEST_INTERNAL_ERROR = 3
_MODULE_MISSING = "ModuleNotFoundError"
_COLLECTION_RE = re.compile(r"\berrors? during collection\b|^ERROR collecting ", re.MULTILINE)


def teardown_only_error(returncode: int, output: str) -> bool:
    """True when a non-zero pytest exit is only a session-teardown error: the run reports passed tests, no
    failed or errored test, and an INTERNALERROR (or a failure exit) whose trace sits in a sessionfinish-time
    hook. A failed test, a collection error or an INTERNALERROR with no teardown frame is not."""
    if returncode not in (_PYTEST_FAILED, _PYTEST_INTERNAL_ERROR) or not _PASSED_RE.search(output):
        return False
    if _NOT_PASSED_RE.search(output) or "INTERNALERROR" not in output:
        return False
    return any(marker in output for marker in _TEARDOWN_MARKERS)


_FORCED_EXIT_RE = re.compile(r"^\[forced-exit\] rc=\d+: (.*)$", re.MULTILINE)
_RESIDUE_CAUSE = "left in session Temp"


def temp_residue_lines(output: str) -> list:
    """The `[forced-exit]` and `managed-temp:` lines of `output` when every forced exit names a session-Temp
    residue, else `[]`."""
    causes = _FORCED_EXIT_RE.findall(output)
    if not causes or any(_RESIDUE_CAUSE not in c for c in causes):
        return []
    return [ln.strip() for ln in output.splitlines() if ln.startswith(("[forced-exit]", "managed-temp:"))]


def temp_residue_only(returncode: int, output: str) -> bool:
    """True when a pytest exit 1 is only a managed-temp residue: the run reports passed tests, no failed or
    errored test, no INTERNALERROR or collection error, and every forced exit is a session-Temp residue."""
    if returncode != _PYTEST_FAILED or not _PASSED_RE.search(output):
        return False
    if _NOT_PASSED_RE.search(output) or "INTERNALERROR" in output or _COLLECTION_RE.search(output):
        return False
    return bool(temp_residue_lines(output))


def hygiene_only_exit(returncode: int, output: str) -> bool:
    """True when a non-zero pytest exit over passed tests is only session teardown or a temp residue."""
    return teardown_only_error(returncode, output) or temp_residue_only(returncode, output)


def collection_error(returncode: int, output: str) -> bool:
    """True when pytest stopped at exit 2 because a test file failed to collect (an import error such as a
    module only a peer's worktree carries): a red of the run's own tree, never an inconclusive run."""
    return returncode == _PYTEST_INTERRUPTED and _COLLECTION_RE.search(output) is not None


_FAILED_ID_RE = re.compile(r"^(?:FAILED|ERROR) (.+?)(?: - |$)", re.MULTILINE)


_NODE_FILE_RE = re.compile(r"^[\w@./+:\\-]+\.\w+$")


def _node_id_shaped(entry: str) -> bool:
    """True when ``entry`` leads with a test file path (``a/test_x.py``, ``a/test_x.py::t[p q]``); a count line
    such as ``all 13 failed + 1 setup error`` has no file part."""
    return _NODE_FILE_RE.match(re.split(r"::| > ", entry, maxsplit=1)[0].strip()) is not None


def failing_ids(output: str) -> tuple:
    """The node ids a pytest short summary reports as FAILED or ERROR, in order, without duplicates; a
    FAILED/ERROR line whose remainder is not node-id-shaped (a summary or count line) yields none."""
    found = (m.strip() for m in _FAILED_ID_RE.findall(output))
    return tuple(dict.fromkeys(i for i in found if _node_id_shaped(i)))


_SUMMARY_COUNT_RE = re.compile(r"\d+ (?:failed|passed|errors?|skipped|xfailed|xpassed|deselected)\b")


def summary_line(output: str) -> str:
    """The last pytest summary line of `output` (`13 failed, 749 passed in 12s`), without its `=` frame; `""`
    when none."""
    for line in reversed(output.splitlines()):
        text = line.strip().strip("=").strip()
        if _SUMMARY_COUNT_RE.match(text) and " in " in text:
            return text
    return ""


def partial_counts(output: object) -> str:
    """`partial counts (timed out): 12 passed, 1 failed` read from the result glyphs a stalled pytest `-q` run
    printed before it was closed: `.` passed, `F` failed, `E` error. A run that printed none says so. Output is
    bytes, str or None; the count is of results reported, never a finished tally."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    glyphs = "".join(
        ln.strip().split("[")[0].strip() for ln in (output or "").splitlines() if _RESULT_LINE_RE.match(ln.strip())
    )
    found = [(glyphs.count(g), word) for g, word in ((".", "passed"), ("F", "failed"), ("E", "error")) if glyphs.count(g)]
    if not found:
        return "partial counts (timed out): no test result reported"
    return "partial counts (timed out): " + ", ".join(f"{n} {word}" for n, word in found)


def invocation_summaries(runs: Sequence[tuple]) -> tuple:
    """`label: summary` per `(label, output)` pytest invocation, in run order; `()` unless two or more ran.
    Trap: the verdict detail tail is the concatenated output and ends with the last invocation's summary, so a
    count read from it describes that invocation alone, while `failing` is the union over every invocation."""
    if len(runs) < 2:
        return ()
    return tuple(f"{label}: {summary_line(out) or 'no summary line'}" for label, out in runs)


_SETUP_ERROR_RE = re.compile(r"^_+ ERROR (?:at setup of|collecting) (.+?) _+$", re.MULTILINE)
_SECTION_END_RE = re.compile(r"^(?:_+ .* _+|={3,} .* ={3,})$", re.MULTILINE)
_SETUP_HEAD_LINES = 6
_SETUP_CAUSE_LINES = 6


_CONFTEST_LOAD_RE = re.compile(r"^ImportError while loading conftest '.+'\.?$", re.MULTILINE)
_CONFTEST_SPAN_LINES = 30


_RAISED_RE = re.compile(r"^E\s+([A-Za-z_][\w.]*(?:Error|Exception|Exit|Warning))\b")


def _raised_class(span: Sequence[str]) -> str:
    """The exception class of the last `E   <Class>: ...` line of a traceback span, `""` when none: the class
    the traceback raised, whatever header pytest framed it under (`ImportError while importing test module`
    heads an `AttributeError` raised at import time)."""
    found = [m.group(1) for m in map(_RAISED_RE.match, span) if m]
    return found[-1] if found else ""


def _setup_text(parts: Sequence[str], span: Sequence[str]) -> str:
    raised = _raised_class(span)
    lead = f"raised {raised} | " if raised else ""
    return "first setup ERROR: " + (lead + " | ".join(ln.strip() for ln in parts))[:_OUTPUT_TAIL]


def _conftest_load_error(output: str) -> str:
    """The `ImportError while loading conftest '<path>'` header and its first `E` cause lines (pytest exit 4, no
    `ERROR collecting` section), naming the conftest that zeroed the run; `""` when `output` holds none."""
    head = _CONFTEST_LOAD_RE.search(output)
    if head is None:
        return ""
    span = output[head.start():].splitlines()[:_CONFTEST_SPAN_LINES]
    cause = [ln for ln in span[1:] if ln.startswith("E ")][:_SETUP_CAUSE_LINES]
    return _setup_text((span[0], *cause), span)


def first_setup_error(output: str) -> str:
    """The head of the first `ERROR at setup of` or `ERROR collecting` traceback in `output`: its header, its
    first lines and its `E` cause lines, so a verdict detail cut to the output tail still names the failure
    that errored every test behind it; `""` when the output holds none."""
    output = output.replace("\r\n", "\n")
    start = _SETUP_ERROR_RE.search(output)
    if start is None:
        return _conftest_load_error(output)
    end = _SECTION_END_RE.search(output, start.end())
    section = output[start.start():end.start() if end else len(output)].strip().splitlines()
    cause = [ln for ln in section[_SETUP_HEAD_LINES:] if ln.startswith("E ")][:_SETUP_CAUSE_LINES]
    return _setup_text((*section[:_SETUP_HEAD_LINES], *cause), section)


_COLLECTING_RE = re.compile(r"^_+ ERROR collecting (.+?) _+$", re.MULTILINE)


def collection_traceback(output: str) -> str:
    """The first `ERROR collecting` section of `output` whole (header, traceback frames, `E` lines), cut to
    `_OUTPUT_TAIL` keeping its header and its end (the raising frame and the exception line); `""` when the
    output holds no collection error. A further collection error adds a count line."""
    text = output.replace("\r\n", "\n")
    starts = list(_COLLECTING_RE.finditer(text))
    if not starts:
        return ""
    end = _SECTION_END_RE.search(text, starts[0].end())
    section = text[starts[0].start():end.start() if end else len(text)].strip()
    if len(section) > _OUTPUT_TAIL:
        head = section.splitlines()[0]
        section = f"{head}\n...\n{section[-(_OUTPUT_TAIL - len(head) - 5):]}"
    more = len(starts) - 1
    return f"{section}\n(+{more} more collection error{'s' * (more > 1)})" if more else section


def run_owned_collection_path(output: str, owned: Collection[str]) -> str:
    """The first `ERROR collecting <path>` path in `output` that is in the run's write set `owned`; `""` when none."""
    for name in _COLLECTING_RE.findall(output.replace("\r\n", "\n")):
        rel = name.strip().replace("\\", "/")
        if rel in owned:
            return rel
    return ""


def kept_collection_traceback(output: str, tail: str) -> str:
    """`collection_traceback(output)` as a verdict-detail prefix (`"collection traceback:\\n<tb>\\n--\\n"`) when the
    output tail `tail` does not already hold it whole; `""` when there is none or the tail carries it."""
    found = collection_traceback(output)
    if not found or found in tail.replace("\r\n", "\n"):
        return ""
    return f"collection traceback:\n{found}\n--\n"


#: Zero-run cause for a pytest run whose every outcome is a setup error (no test completed): the harness, not a test, failed.
ZERO_RUN_TEST_INFRA = "test_infra_failure"
ZERO_RUN_OWNED_COLLECTION = "run_owned_collection_failure"
#: Cause of a zero-run red whose run-touched file keeps a peer's hunk the run's own hunks cannot be separated from;
#: the detail names the file, the peer hunk lines, the owning run and a next action. Mirrored by `ask_compose.OVERLAY_INSEPARABLE_CAUSE`.
OVERLAY_INSEPARABLE = "overlay_inseparable"
#: Cause of a red whose failing tests read an untracked live file the overlay lacks (an undeclared run input); the
#: detail names each path. Mirrored by `ask_compose.OVERLAY_INCOMPLETE_CAUSE`; counted by no receipt (`UNCOUNTED_CAUSES`).
OVERLAY_INCOMPLETE = "overlay_incomplete"
#: Re-runs of a 0-test `test_infra_failure` outcome (retest_targeted pass, test_leg_run leg); a second one is reported.
TEST_INFRA_RETRY_LIMIT = 1
#: Stderr prefix of the one typed line `--export-run` prints for a co-tenant refusal; the verify halt routes on it.
CO_TENANT_LINE = "co_tenant_dependency"
#: Stderr prefix of the typed line `--export-run` prints when the missing name lives in a path of the run's own fix footprint nobody has written.
OWN_FOOTPRINT_UNWRITTEN_LINE = "own_footprint_unwritten"
#: invariant: acceptance_gate matches this prefix to derive a result's stage; change both together.
EXPORT_INFRA_LINE = "clean export infra"
#: Stage of an `EXPORT_INFRA_LINE` whose overlay build overran its own budget; acceptance_gate.INFRA_STAGES carries it.
OVERLAY_STAGE = "overlay"
#: Stage of an `EXPORT_INFRA_LINE` printed when the run was marked halted under the leg; acceptance_gate.INFRA_STAGES carries it.
HALTED_STAGE = "halted"
#: Stage of an `EXPORT_INFRA_LINE` printed when the launching parent died; acceptance_gate.INFRA_STAGES carries it.
ORPHAN_STAGE = "orphan"
#: Verdict cause of an overlay build that could not finish inside its budget: the overlay, never a zero-test product failure.
CAUSE_OVERLAY_BUDGET = "overlay_budget"
#: Verdict cause of a failing run whose own tests read an untracked live file the overlay lacks: the overlay is
#: incomplete (an undeclared run input), never a product failure. Mirrored by `halt_remedy_class`.
CAUSE_OVERLAY_INCOMPLETE = "overlay_incomplete"
_SUMMARY_COUNTS_RE = re.compile(r"^\W*((?:\d+ [a-z]+(?:, )?)+) in \d+(?:\.\d+)?s", re.MULTILINE)
_SETUP_ERROR_LINE_RE = re.compile(r"^ERROR (\S+::.+)$", re.MULTILINE)
_COMPLETED_KINDS = ("passed", "failed", "xfailed", "xpassed")


def infra_setup_error(output: str) -> str:
    """The first setup error's text when `output` is a pytest run that completed no test and reported only
    setup errors (`248 errors in 7.78s`, an `ERROR at setup of` section or an `ERROR <id>::<test>` line, no
    `ERROR collecting`); `""` otherwise. Never empty for a run it types."""
    text = output.replace("\r\n", "\n")
    kinds: dict = {}
    for body in _SUMMARY_COUNTS_RE.findall(text):
        for n, kind in re.findall(r"(\d+) ([a-z]+)", body):
            kinds[kind] = kinds.get(kind, 0) + int(n)
    if not (kinds.get("error", 0) + kinds.get("errors", 0)) or any(kinds.get(k) for k in _COMPLETED_KINDS):
        return ""
    if re.search(r"^_+ ERROR collecting ", text, re.MULTILINE):
        return ""
    found = first_setup_error(text)
    if found:
        return found
    line = _SETUP_ERROR_LINE_RE.search(text)
    return f"first setup ERROR: {line.group(1).strip()}"[:_OUTPUT_TAIL] if line else ""


def completed_a_test(output: str) -> bool:
    """True when pytest's terminal summary in `output` counts a passed, failed, xfailed or xpassed test."""
    text = output.replace("\r\n", "\n")
    return any(
        kind in _COMPLETED_KINDS and int(n)
        for body in _SUMMARY_COUNTS_RE.findall(text)
        for n, kind in re.findall(r"(\d+) ([a-z]+)", body)
    )


_PROCESS_ARGV_CAP = 1500
_UNRUN_FILES_CAP = 12


def process_facts(proc: "subprocess.CompletedProcess", cwd: object, files: Optional[Sequence[str]] = None) -> str:
    """The pytest process behind a zero-test or process-error verdict as one `pytest process:` clause: its exit
    code, interpreter (argv[0]), cwd and argv, plus (when `files` is given) the test files that never ran. A
    halt detail carrying it lets a refire start from the failing command instead of guessing."""
    raw = proc.args if isinstance(proc.args, (list, tuple)) else [proc.args]
    argv = [str(a) for a in raw]
    text = (
        f"pytest process: exit={proc.returncode}; interpreter={argv[0] if argv else ''}; cwd={cwd}; "
        f"argv={shlex.join(argv)[:_PROCESS_ARGV_CAP]}"
    )
    if files is None:
        return text
    named = list(dict.fromkeys(str(f).split("::", 1)[0] for f in files))
    shown = ", ".join(named[:_UNRUN_FILES_CAP]) + (f" (+{len(named) - _UNRUN_FILES_CAP} more)" if len(named) > _UNRUN_FILES_CAP else "")
    return f"{text}; unrun test files: {shown or 'none named'}"


_MISSING_FILE_RE = re.compile(r"^E?\s*(?:\w+\.)*FileNotFoundError:.*?(['\"])(.+?)\1\s*$", re.MULTILINE)


_MISSING_MODULE_RE = re.compile(r"ModuleNotFoundError: No module named ['\"]([\w.]+)['\"]")


def _missing_rels(text: str, dest: Path) -> list:
    """The paths a `FileNotFoundError` in `text` names, repo-relative to the mirror `dest` (a path under `dest` is
    stripped to its tail; backslashes read as slashes), in order of appearance."""
    base = dest.resolve().as_posix().rstrip("/").lower() + "/"
    out: list = []
    for match in _MISSING_FILE_RE.finditer(text):
        raw = match.group(2).replace("\\\\", "/").replace("\\", "/")
        out.append(raw[len(base):] if raw.lower().startswith(base) else raw.removeprefix("./"))
    return out


def live_sibling_missing_file(
    output: str, dest: Path, root: Path, tracked: Collection[str], run_id: str,
) -> Optional["CoTenantDependency"]:
    """A `CoTenantDependency` for the first `FileNotFoundError` path in `output` that is untracked, present in the
    live worktree `root`, absent from the mirror `dest` and held by a live sibling run's footprint; `None` when no
    named path qualifies (a path no live run holds stays the caller's real failure). Runs only on a failing verify."""
    if not run_id:
        return None
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    for rel in dict.fromkeys(_missing_rels(output.replace("\r\n", "\n"), dest)):
        if not rel or rel in tracked or (dest / rel).exists() or not (root / rel).is_file():
            continue
        if co_tenant_owner.owner_of(root, rel, exclude_run_id=run_id).get("run_id"):
            return CoTenantDependency("clean export", rel, rel, "untracked file absent from the clean export", missing="module")
    return None


def undeclared_run_inputs(output: str, dest: Path, root: Path, tracked: Collection[str]) -> list:
    """The repo-relative paths a `FileNotFoundError` in `output` names that are untracked, present in the live
    worktree `root` and absent from the overlay `dest`: inputs the run's tests read that no declared write carried."""
    found: list = []
    for rel in _missing_rels(output.replace("\r\n", "\n"), dest):
        if not rel or rel in found or rel in tracked or rel.startswith("/") or ".." in rel.split("/"):
            continue
        if not (dest / rel).exists() and (root / rel).is_file():
            found.append(rel)
    return found


def mirror_gap(
    output: str, dest: Path, tracked: Collection[str], root: Optional[Path] = None, owned: Collection[str] = (),
) -> str:
    """`mirror_gap_paths` as a `mirror gap` text; `""` when there is no gap."""
    gaps = mirror_gap_paths(output, dest, tracked, root, owned)
    return f"mirror gap: path(s) absent from the mirror: {', '.join(gaps)}" if gaps else ""


def mirror_gap_paths(
    output: str, dest: Path, tracked: Collection[str], root: Optional[Path] = None, owned: Collection[str] = (),
) -> list:
    """The repo-relative paths a collection failure in `output` names that `dest` (the mirror worktree) does not
    hold; `[]` when none is both named and absent (a file the code itself failed to create is not a gap).
    A `FileNotFoundError` path is a gap when tracked and absent from `dest`; `tracked` is the index view in hand.
    With `root` (the live worktree), an untracked `FileNotFoundError` path that `root` holds and `dest` lacks is a
    gap too, as is a `ModuleNotFoundError` naming a module whose file exists in `root` but not in `dest`, and an
    `AttributeError: module 'm' has no attribute 'n'` whose module file in `root` defines `n` while `dest` lacks the
    file or the definition (independent of `owned`): collection failures the mirror caused, not verdicts on the run.
    With `owned` (the run's own write set), an `ImportError: cannot import name` naming a module in `owned`
    (the submodule `from pkg import mod` imports, or the module that should define the name) that `root` holds
    and `dest` lacks or holds without the name is a gap: the run's own delta never reached the mirror."""
    gaps: list = []
    text = output.replace("\r\n", "\n")
    for rel in _missing_rels(text, dest):
        if rel in gaps or (dest / rel).exists():
            continue
        in_root = (
            root is not None and bool(rel) and not rel.startswith("/") and ".." not in rel.split("/")
            and (root / rel).is_file()
        )
        if rel in tracked or in_root:
            gaps.append(rel)
    if root is not None:
        for match in _MISSING_MODULE_RE.finditer(text):
            stem = match.group(1).replace(".", "/")
            for rel in (f"{stem}.py", f"{stem}/__init__.py"):
                if (root / rel).is_file() and not (dest / rel).exists() and rel not in gaps:
                    gaps.append(rel)
        for module, attr in dict.fromkeys(_MISSING_ATTR_RE.findall(text)):
            stem = module.replace(".", "/")
            defn = _definition_re(attr)
            for rel in (f"{stem}.py", f"{stem}/__init__.py"):
                if rel in gaps:
                    continue
                try:
                    live = (root / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                try:
                    mirrored = (dest / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    mirrored = ""
                if defn.search(live) and not defn.search(mirrored):
                    gaps.append(rel)
    if root is not None and owned:
        for symbol, module in dict.fromkeys(_MISSING_NAME_RE.findall(text)):
            stem = module.replace(".", "/")
            defn = _definition_re(symbol)
            for rel in (f"{stem}/{symbol}.py", f"{stem}/{symbol}/__init__.py", f"{stem}.py", f"{stem}/__init__.py"):
                if rel not in owned or rel in gaps or not (root / rel).is_file():
                    continue
                submodule = rel.rsplit("/", 1)[-1] == f"{symbol}.py" or rel.endswith(f"/{symbol}/__init__.py")
                try:
                    mirrored = (dest / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    mirrored = None
                if mirrored is None or (not submodule and not defn.search(mirrored)):
                    gaps.append(rel)
    return gaps


_MISSING_NAME_RE = re.compile(r"ImportError: cannot import name '([^']+)' from '([\w.]+)'")
_MISSING_ATTR_RE = re.compile(r"AttributeError: module '([\w.]+)' has no attribute '([^']+)'")


def _definition_re(symbol: str) -> "re.Pattern[str]":
    return re.compile(
        rf"^\s*(?:async\s+def|def|class)\s+{re.escape(symbol)}(?!\w)|^{re.escape(symbol)}\s*[:=]"
        rf"|^\s*(?:from\s+\S+\s+)?import\s+[^\n]*\b{re.escape(symbol)}\b",
        re.MULTILINE,
    )


def foreign_import_source(output: str, root: Path, dest: Path, owned: Collection[str]) -> str:
    """The repo-relative path of the module a collection `ImportError: cannot import name` in `output` names,
    when the live worktree `root` defines that name there and the mirror `dest` does not: a peer's uncommitted
    hunk the mirror never carries. `""` when the name is defined in the mirror, defined nowhere, or its module
    is in `owned` (the run's own recorded write set: its own delta is missing, no peer's)."""
    for symbol, module in dict.fromkeys(_MISSING_NAME_RE.findall(output.replace("\r\n", "\n"))):
        stem = module.replace(".", "/")
        defn = _definition_re(symbol)
        for rel in (f"{stem}.py", f"{stem}/__init__.py"):
            if rel in owned:
                continue
            try:
                live = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            try:
                mirrored = (dest / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                mirrored = ""
            if defn.search(live) and not defn.search(mirrored):
                return rel
    return ""


LegHook = Callable[[str], ContextManager]


def _no_leg(_name: str) -> ContextManager:
    return nullcontext()


def _note(extra, **fields) -> None:
    """Hand `fields` to the leg hook when it yielded a dict (a `LegMeter`); a hook yielding None ignores them."""
    if isinstance(extra, dict):
        extra.update(fields)


class NoTargetedClosure(Exception):
    """A targeted-only export has no test seed, so only a full fill remains; never a refusal of the run."""


class ExportError(Exception):
    """The clean mirror could not be prepared; `str(exc)` is the reason, a timeout naming its budget."""


class ForeignSplitError(ExportError):
    """A clean export would leave `importer` importing `missing` names that `target` no longer defines.

    Ownership-agnostic: the caller decides which side is a peer's. `str(exc)` is the message callers match."""

    def __init__(self, importer: str, target: str, missing: Sequence[str]) -> None:
        self.importer = importer
        self.target = target
        self.missing = list(missing)
        super().__init__(f"clean export would split dirty imports: {importer} needs {target}: {', '.join(self.missing)}")


class MirrorBusy(ExportError):
    """Every mirror slot stayed held through `MIRROR_WAIT_S`: a wait to resume, not a defect in the export.
    `holders` lists each live holder as `{slot, pid, holder, acquired_at}` (`holder` is its label)."""

    def __init__(self, message: str = "", holders: Sequence[Mapping] = ()) -> None:
        super().__init__(message)
        self.holders = [dict(h) for h in holders]


class MeasuredCommitMissing(ExportError):
    """The mirror cannot resolve the measured commit and neither the bounded fetch from the source nor the source's
    object store as an alternate supplied it. A test-infra halt naming the sha and the remedy; never a zero-test pass."""

    def __init__(self, sha: str, source: Path, mirror: Path, why: str) -> None:
        self.sha = sha
        super().__init__(
            f"test_infra: overlay mirror cannot resolve measured commit {sha} ({why}); remedy: confirm the commit exists "
            f"in the source repo ({source}) then re-run, or delete the mirror slot {mirror.parent} so it is rebuilt"
        )


class ColdCause(str, Enum):
    """Why `_prepare` fills a slot from empty instead of advancing it."""

    NO_STATE = "no-state"
    NO_CLONE = "no-clone"
    CLOSURE_UNREADABLE = "closure-unreadable"
    CLOSURE_TO_FULL = "closure-to-full"
    REBUILD_AFTER_STALE = "rebuild-after-stale"
    SPARSE_CHANGED = "sparse-changed"


class CoTenantDependency(ExportError):
    """A run file needs `symbol` from `peer`, which exists only in another session's uncommitted edit. Advisory and
    typed: the peer's dirt is never exported, so the run waits for the peer's commit."""

    def __init__(self, importer: str, peer: str, symbol: str, why: str, module: str = "", missing: str = "symbol") -> None:
        self.importer, self.peer, self.symbol = importer, peer, symbol
        self.module, self.missing = module, missing
        needed = symbol if missing == "module" else f"{module}.{symbol}" if module else symbol
        super().__init__(f"co_tenant_dependency: {importer} needs {needed} from {peer} ({why}; uncommitted in a peer session)")


_CAUSE_OWN_DELTA = "own_delta"  # invariant: equals co_tenant_owner.CAUSE_OWN_DELTA; local so this file never needs that hunk


class OwnDeltaMissing(ExportError):
    """The name a run's overlay needs is absent from a path in that run's own recorded write set: the run's own
    delta is gone from the tree, which no peer's commit can supply. Typed and never parked behind a peer."""

    def __init__(self, run_id: str, path: str, name: str) -> None:
        self.run_id, self.path, self.name = run_id, path, name
        super().__init__(f"own_delta_missing: run {run_id} recorded delta to {path} ({name}) is absent from the tree")


class HunkPinError(ExportError):
    """A path the run adopted by hunk (`run_add_writes.read_hunk_pins`) cannot be built as HEAD plus exactly its
    pinned hunks. Names the path and the hunk; the path never falls back to its worktree bytes."""

    def __init__(self, path: str, hunk: str, why: str) -> None:
        self.path, self.hunk, self.why = path, hunk, why
        super().__init__(f"hunk_pin_unappliable: {path} hunk {hunk}: {why}")


class _MirrorStale(Exception):
    """The mirror's recorded state no longer matches its worktree; the caller rebuilds it once."""


_SPARSE_EXCLUDE = tuple(home_rel(k) + "/" for k in ("warp", "plan-blitz", "queue-grind", "cross-repo")) + ("archive/",)


def _sparse_text() -> str:
    return "/*\n" + "".join(f"!/{p}\n" for p in _SPARSE_EXCLUDE)


def _sparse_stale(dest: Path) -> bool:
    """A full mirror whose `info/sparse-checkout` differs from the current patterns was built under an older
    exclude set and lacks tracked files a test may read. A mirror with no such file (scoped, or unwritten) is not stale."""
    try:
        return (dest / ".git" / "info" / "sparse-checkout").read_text(encoding="utf-8") != _sparse_text()
    except OSError:
        return False


def _write_sparse(dest: Path) -> None:
    """Keep the run-artifact trees out of the mirror's worktree: the clone's config and
    `info/sparse-checkout` are written directly, so `read-tree -u` needs no extra spawn or flag.
    Best effort: on any OSError the mirror is a full checkout."""
    try:
        git_dir = dest / ".git"
        (git_dir / "info").mkdir(exist_ok=True)
        (git_dir / "info" / "sparse-checkout").write_text(_sparse_text(), encoding="utf-8", newline="\n")
        with open(git_dir / "config", "a", encoding="utf-8", newline="\n") as fh:
            fh.write("[core]\n\tsparseCheckout = true\n\tsparseCheckoutCone = false\n")
    except OSError:
        pass


def _slot_base(root: Path, slot: int) -> Path:
    """The slot's generation-less path: `<coordinator_temp_root>/clean-mirror/<8-hex of the resolved repo path>`
    (slot 0) or `<that>-<slot>`."""
    resolved = root.resolve()
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return temp_layout.coordinator_temp_root(resolved) / MIRROR_DIRNAME / (key if slot == 0 else f"{key}-{slot}")


def _gen_file(base: Path) -> Path:
    return base.with_name(base.name + ".gen")


def _slot_generation(base: Path) -> int:
    """The slot's current generation (0 when never reclaimed), read from the `.gen` file beside the pool."""
    try:
        return max(0, int(_gen_file(base).read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return 0


def mirror_root(root: Path, slot: int = 0) -> Path:
    """The persistent mirror's holder for `root` and pool `slot`: `<coordinator_temp_root>/clean-mirror/<8-hex
    of the resolved repo path>` (slot 0) or `<that>-<slot>`, outside the repo, plus `.g<N>` once the slot was
    reclaimed from a dead holder's inherited lock (N is the slot's current generation; generation 0 has no
    suffix). The worktree is `<holder>/<repo dir name>` (tests derive the repo identity from that basename);
    `state.json` beside it records the commit or tree the worktree reflects. The name matches no `temp_layout`
    managed-dir shape, so the dead-owner reap never touches it."""
    base = _slot_base(root, slot)
    gen = _slot_generation(base)
    return base if gen == 0 else base.with_name(f"{base.name}.g{gen}")


def _advance_generation(root: Path, slot: int, seen: int) -> Path:
    """Move `slot` past generation `seen` (monotone: never backwards) and return its current holder, a path no
    inheritor of the old generation's lock holds."""
    base = _slot_base(root, slot)
    target = max(_slot_generation(base), seen + 1)
    gen_file = _gen_file(base)
    tmp = gen_file.with_name(f"{gen_file.name}.{os.getpid()}.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(str(target), encoding="utf-8", newline="\n")
    os.replace(tmp, gen_file)
    return mirror_root(root, slot)


def _reap_old_generations(root: Path, slot: int) -> None:
    """Delete each superseded generation of `slot` whose lock is now free (its inheritor is gone); a still-held one
    is left for a later pass."""
    base = _slot_base(root, slot)
    current = mirror_root(root, slot)
    old = [base, *sorted(base.parent.glob(f"{base.name}.g[0-9]*"))] if base.parent.is_dir() else []
    for path in old:
        if path == current or not path.is_dir():
            continue
        try:
            _refuse_source_targets(root, path)
            with held_lock(path, timeout=0, holder_label="clean-overlay-reap"):
                _drop(path)
        except (LockTimeout, OSError, ExportError):
            continue


def _state_read(mroot: Path) -> Optional[str]:
    try:
        data = json.loads((mroot / _STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    at = data.get("at") if isinstance(data, dict) else None
    return at if isinstance(at, str) and at else None


_KEEP = object()
_CLOSURE_FILE = "closure.json"


def _closure_digest(paths: Collection[str]) -> str:
    return hashlib.sha256("\0".join(sorted(paths)).encode("utf-8")).hexdigest()[:16]


def _state_digest(mroot: Path) -> Optional[str]:
    try:
        data = json.loads((mroot / _STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    digest = data.get("closure_digest") if isinstance(data, dict) else None
    return digest if isinstance(digest, str) and digest else None


def _state_write(mroot: Path, at: Optional[str], closure=_KEEP) -> None:
    """Record what the mirror reflects; `None` marks it mid-mutation, so a crash leaves it to be rebuilt.
    `closure` is the tracked paths a scoped mirror holds (recorded as a digest in state.json beside `at`, the
    list in closure.json); `None` records a full mirror and the default keeps what state.json already says.
    Every verify ends with a write, which keeps the idle-age Temp pruners off a mirror in use."""
    mroot.mkdir(parents=True, exist_ok=True)
    if closure is _KEEP:
        digest = _state_digest(mroot)
    elif closure is None:
        digest = None
    else:
        digest = _closure_digest(closure)
        (mroot / _CLOSURE_FILE).write_text(json.dumps(sorted(closure)), encoding="utf-8", newline="\n")
    state = {"at": at, **({"closure_digest": digest} if digest else {})}
    (mroot / _STATE_FILE).write_text(json.dumps(state), encoding="utf-8", newline="\n")


def _mirror_closure(mroot: Path) -> Optional[frozenset]:
    """The paths a scoped mirror holds, `None` for a full mirror. `_MirrorStale` when the recorded digest
    does not match the closure file: the mirror cannot say what it holds."""
    digest = _state_digest(mroot)
    if digest is None:
        return None
    try:
        items = json.loads((mroot / _CLOSURE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _MirrorStale(f"scoped mirror closure unreadable: {exc}") from exc
    if not isinstance(items, list) or _closure_digest(items) != digest:
        raise _MirrorStale("scoped mirror closure does not match its recorded digest")
    return frozenset(items)


def _drop(mroot: Path) -> None:
    try:
        temp_layout._rmtree_strict(mroot)
    except FileNotFoundError:
        pass
    except OSError:
        shutil.rmtree(mroot, ignore_errors=True)


def _refuse_source_targets(root: Path, *targets: Path) -> None:
    """Raise `SourceRootTargetError` when any of `targets` equals or contains `root` or a registered repo root;
    called before every mirror write or delete."""
    from coordinator_core.install.rag_fleet_registration import fleet_repo_roots
    from coordinator_core.percolate.output_root_guard import refuse_source_root

    roots = [root, *fleet_repo_roots().values()]
    for target in targets:
        refuse_source_root(target, roots=roots)


def _slot_rank(mroot: Path) -> int:
    """0 for a warm full slot, 1 for a warm scoped one, 2 for a cold one (no recorded commit); read from state.json."""
    if _state_read(mroot) is None:
        return 2
    return 0 if _state_digest(mroot) is None else 1


class _HeldSlot:
    """This process's one slot for a repo: the thread that owns it, its nesting depth, and its mirror holder (`None`
    while the owner is still acquiring)."""

    def __init__(self, thread: int) -> None:
        self.thread = thread
        self.depth = 1
        self.mroot: Optional[Path] = None


_HELD_SLOTS: dict = {}  # (resolved repo root, pid) -> _HeldSlot
_HELD_CV = threading.Condition()
_HOLDER_START = re.compile(r" start=(\S+)$")


def _holder_gap(holder: Optional[Mapping]) -> str:
    """A note when a held slot's recorded holder (`LockTimeout.holder`) is gone or was reused (its pid is dead, or
    its start time no longer matches the one stamped in the holder label), else `""`. Such a slot is held by a
    process the record does not name (an inheritor of the dead holder's lock handle), so the pool reclaims it onto
    a new generation; the inheritor is never touched."""
    if not holder:
        return ""
    pid = holder.get("pid")
    if not run_scratch.pid_alive(pid):
        return f"recorded holder pid {pid} is dead yet the slot is held (a live process inherited its lock handle)"
    stamped = _HOLDER_START.search(str(holder.get("holder") or ""))
    now = run_scratch.proc_start(pid) if stamped else None
    if stamped and now is not None and now != stamped.group(1):
        return f"recorded holder pid {pid} was reused (start {now} != recorded {stamped.group(1)}) yet the slot is held"
    return ""


def _stamped(label: str) -> str:
    """`label` plus this process's start token, so a later reader can tell a reused pid from the holder."""
    start = run_scratch.proc_start(os.getpid())
    return f"{label} start={start}" if start else label


def _live_holder(slot: int, holder: Optional[Mapping]) -> Optional[dict]:
    """The `MirrorBusy.holders` entry for a held slot's recorded holder, `None` when none is recorded."""
    if not holder or holder.get("pid") is None:
        return None
    label = _HOLDER_START.sub("", str(holder.get("holder") or ""))
    return {"slot": slot, "pid": holder.get("pid"), "holder": label, "acquired_at": holder.get("acquired_at")}


def _enter_slot(root: Path, slot: int, stamped: str, stack: ExitStack) -> Path:
    """Take `slot`'s lock without waiting into `stack` and return its mirror holder. A slot held under a record
    naming a dead or reused holder is moved to a fresh generation (its old directory is left to the inheritor)
    and that one is taken instead; `LockTimeout` when the slot's holder is live."""
    mroot = mirror_root(root, slot)
    seen = _slot_generation(_slot_base(root, slot))
    try:
        stack.enter_context(held_lock(mroot, timeout=0, holder_label=stamped))
        return mroot
    except LockTimeout as exc:
        gap = _holder_gap(exc.holder)
        if not gap:
            raise
        fresh = _advance_generation(root, slot, seen)
        print(f"clean mirror: reclaimed slot {slot} from {mroot.name} to {fresh.name}: {gap}", file=sys.stderr, flush=True)
        stack.enter_context(held_lock(fresh, timeout=0, holder_label=stamped))
        _reap_old_generations(root, slot)
        return fresh


@contextmanager
def _take_slot(root: Path, label: str, deadline: float) -> Iterator[Path]:
    """Hold one free slot of `root`'s pool for the scope, polling every `MIRROR_POLL_S` until `deadline`. Slots are
    tried warm full, warm scoped, then cold (slot number within each), each without waiting."""
    stamped = _stamped(label)
    with ExitStack() as stack:
        while True:
            live: list = []
            last: Optional[LockTimeout] = None
            for slot in sorted(range(MIRROR_SLOTS), key=lambda s: _slot_rank(mirror_root(root, s))):
                try:
                    mroot = _enter_slot(root, slot, stamped, stack)
                except LockTimeout as exc:
                    last = exc
                    entry = _live_holder(slot, exc.holder)
                    if entry:
                        live.append(entry)
                    continue
                break
            else:
                if time.monotonic() >= deadline:
                    named = "; ".join(
                        f"slot {h['slot']} held by pid {h['pid']} ({h['holder'] or 'unlabelled'}, since {with_age(h['acquired_at'])})"
                        for h in live
                    )
                    raise MirrorBusy(
                        f"clean mirror busy: all {MIRROR_SLOTS} mirror slots are held after {MIRROR_WAIT_S:g}s: {last}"
                        + (f"; {named}" if named else ""),
                        live,
                    ) from last
                time.sleep(MIRROR_POLL_S)
                continue
            break
        yield mroot


@contextmanager
def _mirror_lock(root: Path, label: str = "clean-overlay") -> Iterator[Path]:
    """Hold one free slot's lock of the repo's mirror pool for the scope and yield that slot's mirror holder.
    A process holds at most one slot per repo: the thread holding it gets that same slot back when nested, and
    any other thread of the process waits (up to `MIRROR_WAIT_S`) for it rather than taking a second. The slot is
    released when the outermost scope exits. With every slot held the pass repeats every `MIRROR_POLL_S` until
    `MIRROR_WAIT_S` elapses and takes the first slot to free. A slot whose recorded holder is dead or a reused pid
    is reclaimed on that call onto a new generation (`mirror_root`); a live holder is waited on, never broken. Every
    reader of a mirror holds its slot from advance through its last read. A pool still full after the wait is a
    `MirrorBusy` carrying each live holder in `.holders`."""
    try:
        key = (str(Path(root).resolve()), os.getpid())
        mirror_root(root, 0)
    except ValueError as exc:
        raise ExportError(f"clean mirror has no home for this repo: {exc}") from exc
    me = threading.get_ident()
    deadline = time.monotonic() + MIRROR_WAIT_S
    with _HELD_CV:
        while True:
            held = _HELD_SLOTS.get(key)
            if held is None:
                held = _HELD_SLOTS[key] = _HeldSlot(me)
                nested = False
                break
            if held.thread == me:
                held.depth += 1
                nested = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MirrorBusy(
                    f"clean mirror busy: this process (pid {os.getpid()}) already holds its one slot for the repo "
                    f"on another thread after {MIRROR_WAIT_S:g}s",
                    [{"slot": None, "pid": os.getpid(), "holder": label, "acquired_at": None}],
                )
            _HELD_CV.wait(remaining)
    if nested:
        try:
            yield held.mroot
        finally:
            with _HELD_CV:
                held.depth -= 1
        return
    try:
        with _take_slot(root, label, deadline) as mroot:
            held.mroot = mroot
            yield mroot
    finally:
        with _HELD_CV:
            _HELD_SLOTS.pop(key, None)
            _HELD_CV.notify_all()


def mirror_slot_free(root: Path) -> bool:
    """True when at least one slot of the repo's mirror pool can be taken now (probed without waiting and released
    at once), a slot held under a dead or reused holder's record counting as takable; a repo with no mirror home
    is never busy."""
    try:
        holders = [mirror_root(root, slot) for slot in range(MIRROR_SLOTS)]
    except ValueError:
        return True
    for mroot in holders:
        try:
            with held_lock(mroot, timeout=0, holder_label="mirror-slot-probe"):
                return True
        except LockTimeout as exc:
            if _holder_gap(exc.holder):
                return True
    return False


def reset_mirror(root: Path) -> None:
    """Delete every slot of the repo's mirror pool, each under its own lock, so the next verify is a cold build
    (the measurement harness). A slot held past `export_step_timeout_s()` is an `ExportError`."""
    for slot in range(MIRROR_SLOTS):
        mroot = mirror_root(root, slot)
        if not mroot.exists():
            continue
        _refuse_source_targets(root, mroot)
        wait = export_step_timeout_s()
        try:
            with held_lock(mroot, timeout=wait, holder_label="clean-overlay-reset"):
                _drop(mroot)
        except LockTimeout as exc:
            raise ExportError(
                f"clean mirror busy: slot {slot} was not free within {wait:g}s ({budget_source(wait)}): {exc}"
            ) from exc
    for slot in range(MIRROR_SLOTS):
        _reap_old_generations(root, slot)


def _read_head(root: Path) -> str:
    """`HEAD`'s commit sha from `root/.git/HEAD` plus the branch's loose ref or `packed-refs`; `""` when `.git`
    is not a plain directory or the ref is anywhere else (reftable, symbolic ref chain)."""
    gdir = root / ".git"
    try:
        text = (gdir / "HEAD").read_text(encoding="utf-8").strip() if gdir.is_dir() else ""
        if _FULL_SHA.fullmatch(text):
            return text
        if not text.startswith("ref: refs/"):
            return ""
        ref = text[5:]
        try:
            loose = (gdir / ref).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            loose = ""
        if _FULL_SHA.fullmatch(loose):
            return loose
        for line in (gdir / "packed-refs").read_text(encoding="utf-8").splitlines():
            sha, _, name = line.partition(" ")
            if name == ref and _FULL_SHA.fullmatch(sha):
                return sha
    except (OSError, ValueError):
        pass
    return ""


def _commit_sha(root: Path, rev: str) -> str:
    """`rev` as a full commit sha: a full sha passes through, `HEAD` is read from a plain `.git` directory
    without a spawn when it names a loose or packed branch, anything else is resolved by `git rev-parse` in
    `root`."""
    if _FULL_SHA.fullmatch(rev):
        return rev
    if rev == "HEAD":
        head = _read_head(root)
        if head:
            return head
    out = run_git(["rev-parse", "--verify", "-q", f"{rev}^{{commit}}"], cwd=str(root))
    sha = out.stdout.strip()
    if out.returncode or not _FULL_SHA.fullmatch(sha):
        raise ExportError(f"{rev!r} does not resolve to a commit in {root.name}")
    return sha


def _written(names: Sequence[str]) -> int:
    """Paths of `names` the mirror's sparse patterns leave on disk."""
    return sum(1 for n in names if n and not n.startswith(_SPARSE_EXCLUDE))


def _build(root: Path, mroot: Path, leg: LegHook, scoped: bool = False) -> Path:
    """A fresh `git init` of the mirror worktree `<mroot>/<repo name>` borrowing `root`'s object store as an
    alternate (no `git clone`); a full mirror (`scoped` False) keeps the run-artifact trees out of its worktree."""
    dest = mroot / root.resolve().name
    _refuse_source_targets(root, mroot, dest)
    _drop(mroot)
    mroot.mkdir(parents=True, exist_ok=True)
    with leg("clone"):
        # Bulk lane (BULK_TRANSFER_BUDGET_SECS): a cold init on a loaded box does not fit LOCAL_PLUMBING_BUDGET_SECS.
        made = run_git(["init", "-q", str(dest)], cwd=str(root), bulk=True)
        if not made.returncode:
            src_objects = run_git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], cwd=str(root))
            objects = Path(src_objects.stdout.strip()) if src_objects.returncode == 0 and src_objects.stdout.strip() else root / ".git" / "objects"
            alternates = dest / ".git" / "objects" / "info" / "alternates"
            try:
                alternates.parent.mkdir(parents=True, exist_ok=True)
                alternates.write_bytes(f"{objects.resolve()}\n".encode("utf-8"))
            except (OSError, UnicodeError) as exc:
                raise ExportError(f"overlay mirror cannot borrow the source objects: {type(exc).__name__}") from exc
            probe = run_git(["count-objects"], cwd=str(dest))
            if "unable to normalize alternate object path" in probe.stderr:
                # A restricted process cannot traverse the source's ancestors; `_ensure_commit` fetches the objects instead.
                alternates.unlink(missing_ok=True)
    if made.returncode:
        why = "timed out" if made.timed_out else made.stderr.strip()[-_OUTPUT_TAIL:]
        raise ExportError(f"overlay mirror init failed: {why}")
    if not scoped:
        _write_sparse(dest)
    return dest


_LS_TREE_ARGV_CHARS = 16000
_GITLINK_MODE = "160000"


def _blob_records(stdout: str, gitlinks: bool = False) -> Iterator[tuple]:
    """`(path, mode, oid)` of each blob record in `ls-tree -r -z` output; gitlinks are left out unless `gitlinks`."""
    for rec in stdout.split("\0"):
        head, tab, path = rec.partition("\t")
        fields = head.split()
        if tab and len(fields) == 3 and (fields[1] == "blob" or (gitlinks and fields[0] == _GITLINK_MODE)):
            yield path, fields[0], fields[2]


def _ls_tree(dest: Path, sha: str, paths: Sequence[str]) -> list:
    """`(path, mode, oid)` of each of `paths` that is a blob under `sha`'s tree; gitlinks are left out. One
    `ls-tree -r -z` per `_LS_TREE_ARGV_CHARS` of pathspec: git descends only the trees the paths name, where a
    whole-tree listing walks and prints every tracked path. `_MirrorStale` when git fails."""
    batches: list = [[]]
    size = 0
    for p in paths:
        if size + len(p) + 1 > _LS_TREE_ARGV_CHARS and batches[-1]:
            batches.append([])
            size = 0
        batches[-1].append(p)
        size += len(p) + 1
    found: list = []
    for batch in batches:
        if not batch:
            continue
        out = _run([_git_exe(), "ls-tree", "-r", "-z", sha, "--", *batch], dest, export_step_timeout_s(len(batch)))
        if out.returncode:
            raise _MirrorStale(f"ls-tree {sha[:12]} failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
        found.extend(_blob_records(out.stdout))
    return found


def _raw_checkout_env() -> dict:
    """The environment a mirror checkout runs in: `core.autocrlf=false`, so a HEAD-seeded path lands as its raw
    blob bytes (LF), never through the box's checkout smudge, matching the override and overlay writes."""
    raw = os.environ.get("GIT_CONFIG_COUNT", "0") or "0"
    n = int(raw) if raw.isdigit() else 0
    return {**os.environ, "GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "core.autocrlf", f"GIT_CONFIG_VALUE_{n}": "false"}


def _stage_and_write(dest: Path, put: Sequence[tuple], budget: Optional[float] = None, hidden: Collection[str] = ()) -> None:
    """Index `put` (`(path, mode, oid)`) by `update-index --index-info` and write them by `checkout-index`:
    two spawns, whatever the count. A directory or file in a path's way is removed first. `budget` replaces the
    per-path step budget; a `hidden` path is indexed and marked `--skip-worktree` but never written."""
    if not put:
        return
    recs = "".join(f"{mode} {oid}\t{p}\0" for p, mode, oid in put)
    budget = export_step_timeout_s(len(put)) if budget is None else budget
    _must(_run([_git_exe(), "update-index", "-z", "--add", "--index-info"], dest, budget, stdin_text=recs))
    names = [p for p, _, _ in put if p not in hidden]
    if hidden:
        _must(_run([_git_exe(), "update-index", "-z", "--skip-worktree", "--stdin"], dest, budget, stdin_text="".join(f"{p}\0" for p, _, _ in put if p in hidden)))
    if not names:
        return
    for p in names:
        target = dest / p
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        for anc in target.parents:
            if anc == dest:
                break
            if anc.is_file():
                anc.unlink()
    _must(_run([_git_exe(), "checkout-index", "-f", "-u", "-z", "--stdin"], dest, budget, env=_raw_checkout_env(), stdin_text="".join(f"{p}\0" for p in names)))


def _fill(dest: Path, mroot: Path, sha: str, closure: Optional[Collection[str]] = None) -> int:
    """First checkout of a fresh mirror. A `closure` fills index-free: one `ls-tree -r -z` of `sha`, the entries
    the closure names, then `_stage_and_write` (no tree-walk write of the repo). `None` is the full fill:
    `read-tree -m -u <sha>` into the empty index. Returns the file count.
    Bulk transfer, not local plumbing: it runs under the overlay's pytest bound, not run_git's 2s budget."""
    _state_write(mroot, None)
    if closure is not None:
        put = _ls_tree(dest, sha, sorted(closure))
        _stage_and_write(dest, put)
        _state_write(mroot, sha, frozenset(closure))
        return len(put)
    out = _run([_git_exe(), "read-tree", "-m", "-u", sha], dest, export_step_timeout_s(), env=_raw_checkout_env())
    if out.returncode:
        raise ExportError(f"overlay checkout failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
    listing = _run([_git_exe(), "ls-tree", "-r", "--name-only", "-z", sha], dest, export_step_timeout_s())
    _state_write(mroot, sha, None)
    return _written(listing.stdout.split("\0")) if not listing.returncode else 0


def _extend(dest: Path, mroot: Path, sha: str, have: Optional[frozenset], want: Optional[Collection[str]]) -> int:
    """Materialise the paths of `want` a scoped mirror (`have`) does not hold, from `sha`'s tree, and record the
    wider closure. A full mirror (`have` None) already holds everything. Returns the files written."""
    if have is None or want is None:
        return 0
    missing = sorted(set(want) - have)
    if not missing:
        return 0
    listing = _ls_tree(dest, sha, missing)
    at = _state_read(mroot)
    _state_write(mroot, None)
    _stage_and_write(dest, listing)
    _state_write(mroot, at, have | frozenset(want))
    return len(listing)


def _widen_to_full(dest: Path, mroot: Path, sha: str, have: frozenset) -> int:
    """Make a scoped mirror (`have`) a full one in place: the entries of `sha` outside `have` come from one
    whole-tree `ls-tree` and are staged by `_stage_and_write` at the flat budget, sparse-excluded paths and gitlinks
    included in the index, the excluded ones `--skip-worktree` and unwritten. State is null until the mirror is
    recorded full. Returns the files written."""
    budget = export_step_timeout_s()
    out = _run([_git_exe(), "ls-tree", "-r", "-z", sha], dest, budget)
    if out.returncode:
        raise _MirrorStale(f"ls-tree {sha[:12]} failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
    put = [r for r in _blob_records(out.stdout, gitlinks=True) if r[0] not in have]
    at = _state_read(mroot)
    _state_write(mroot, None)
    _stage_and_write(dest, put, budget, frozenset(p for p, _, _ in put if p.startswith(_SPARSE_EXCLUDE)))
    _write_sparse(dest)
    _state_write(mroot, at, None)
    return _written([p for p, _, _ in put])


def _restore_missing(dest: Path, mroot: Path, scope: Optional[Collection[str]] = None) -> int:
    """Write back every file the mirror's index lists that its worktree lacks, by one `checkout-index` of just
    those paths; no listing: no write, no state change. `scope` None (a full mirror) finds them with the
    whole-index `ls-files -d` (which leaves skip-worktree paths out); a `scope` (a scoped mirror's closure)
    finds them by an in-process existence check of each member under `dest`, with no `ls-files` spawn, and
    `checkout-index` passes over a member marked skip-worktree and a scoped one tolerates a member the index
    lacks. Returns the files written."""
    budget = export_step_timeout_s()
    if scope is None:
        out = _run([_git_exe(), "ls-files", "-d", "-z"], dest, budget)
        if out.returncode:
            raise _MirrorStale(f"ls-files -d failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
        gone = [p for p in out.stdout.split("\0") if p]
    else:
        gone = sorted(p for p in scope if not os.path.lexists(dest / p))
    if not gone:
        return 0
    at = _state_read(mroot)
    _state_write(mroot, None)
    for p in gone:
        for anc in (dest / p).parents:
            if anc == dest:
                break
            if anc.is_file():
                anc.unlink()
    done = _run([_git_exe(), "checkout-index", "-f", "-u", "-z", "--stdin"], dest, export_step_timeout_s(len(gone)), env=_raw_checkout_env(), stdin_text="".join(f"{p}\0" for p in gone))
    if scope is None or not all(ln.endswith(("is not in the cache", "is not in the index")) for ln in done.stderr.splitlines() if ln.strip()):
        _must(done)
    _state_write(mroot, at)
    return len(gone) if scope is None else sum(1 for p in gone if os.path.lexists(dest / p))


def _verify_blobs(dest: Path, sha: str, closure: Optional[Collection[str]]) -> None:
    """`git diff --name-only -z <sha>`: the mirror's index and worktree bytes equal `sha`'s tree for every
    `closure` path (a full mirror, `closure` None, carries no pathspec; a scoped one batches its literal
    pathspecs under the command-line limit, one spawn for any usual closure). `_MirrorStale("stale_mirror_blob:
    ...")` naming the first differing path when any differs; a git failure is `_MirrorStale` too."""
    head = [_git_exe(), "--literal-pathspecs", "diff", "--name-only", "-z", sha]
    if closure is None:
        batches: list = [[]]
    else:
        batches, size = [], 0
        for path in sorted(closure):
            if not batches or size + len(path) + 1 > _PATHSPEC_BATCH_CHARS:
                batches.append([])
                size = 0
            batches[-1].append(path)
            size += len(path) + 1
    differ: list = []
    for batch in batches:
        out = _run([*head, "--", *batch] if batch else head, dest, export_step_timeout_s(max(len(batch), 1)))
        if out.returncode:
            raise _MirrorStale(f"diff --name-only {sha[:12]} failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
        differ += [p for p in out.stdout.split("\0") if p]
    if differ:  # first path in sorted-closure batch order
        more = f" (+{len(differ) - 1} more)" if len(differ) > 1 else ""
        raise _MirrorStale(f"stale_mirror_blob: {differ[0]}{more}")


def _rederive_closure(dest: Path, mroot: Path) -> frozenset:
    """Re-record a scoped mirror's closure (closure.json and the state digest) from its index. `_MirrorStale`
    when the index does not read or lists nothing (a missing index lists nothing at exit 0)."""
    out = _run([_git_exe(), "ls-files", "-z"], dest, export_step_timeout_s())
    held = frozenset(p for p in out.stdout.split("\0") if p) if not out.returncode else frozenset()
    if not held:
        raise _MirrorStale(f"slot index unreadable: {out.stderr.strip()[-_OUTPUT_TAIL:] or 'empty listing'}")
    _state_write(mroot, _state_read(mroot), held)
    return held


def _resumable(mroot: Path, dest: Path) -> bool:
    """A full slot a killed advance left at `at: null`: no closure digest, and both `.git/index` and
    `.git/info/sparse-checkout` present (a scoped or never-indexed slot has neither pair)."""
    git_dir = dest / ".git"
    return _state_digest(mroot) is None and (git_dir / "index").is_file() and (git_dir / "info" / "sparse-checkout").is_file()


def _resume_full(dest: Path, mroot: Path, sha: str) -> int:
    """Bring a `_resumable` slot to `sha` with one `read-tree --reset -u` (it rewrites only files whose stat
    differs) and `clean -ffdxq`, at the flat budget, then record it full. `_MirrorStale` when git refuses. The
    rewritten-file count is not known, so it returns 0."""
    budget = export_step_timeout_s()
    try:
        (dest / ".git" / "index.lock").unlink()
    except OSError:
        pass
    _must(_run([_git_exe(), "read-tree", "--reset", "-u", sha], dest, budget, env=_raw_checkout_env()))
    _must(_run([_git_exe(), "clean", "-ffdxq"], dest, budget))
    _state_write(mroot, sha, None)
    return 0


_PLAIN_MODES = ("100644", "100755")


def _apply_diff(dest: Path, raw: str, closure: Optional[Collection[str]] = None) -> Optional[list]:
    """Apply `diff-tree -r --raw -z --no-renames` output to the mirror's index and worktree without walking the
    tree (`read-tree -m` re-reads every tree object of the repo: seconds, however few paths differ). With a
    `closure` (a scoped mirror) only its members are applied: the diff of a recorded overlay tree lists every
    out-of-closure path as added, and none of them is ever written. Returns the changed names, or `None` when
    an entry is not a plain file (symlink, submodule, type change), which the caller moves by `read-tree`
    instead."""
    toks = raw.split("\0")
    gone: list = []
    put: list = []
    i = 0
    while i + 1 < len(toks) and toks[i].startswith(":"):
        meta = toks[i][1:].split()
        status, path = meta[4][0], toks[i + 1]
        i += 2
        if closure is not None and path not in closure:
            continue
        new_mode, new_oid = meta[1], meta[3]
        if status == "D":
            if meta[0] not in _PLAIN_MODES:
                return None
            gone.append(path)
        elif status in "AM" and new_mode in _PLAIN_MODES and (status == "A" or meta[0] in _PLAIN_MODES):
            put.append((path, new_mode, new_oid))
        else:
            return None
    if gone:
        _must(_run([_git_exe(), "update-index", "-z", "--force-remove", "--stdin"], dest, export_step_timeout_s(len(gone)), stdin_text="".join(f"{p}\0" for p in gone)))
        for p in gone:
            try:
                (dest / p).unlink()
            except OSError:
                pass
    if put:
        recs = "".join(f"{mode} {oid}\t{p}\0" for p, mode, oid in put)
        _must(_run([_git_exe(), "update-index", "-z", "--add", "--index-info"], dest, export_step_timeout_s(len(put)), stdin_text=recs))
        hidden = [] if closure is not None else [p for p, _, _ in put if p.startswith(_SPARSE_EXCLUDE)]
        shown = [p for p, _, _ in put if p not in hidden]
        if hidden:
            _must(_run([_git_exe(), "update-index", "-z", "--skip-worktree", "--stdin"], dest, export_step_timeout_s(len(hidden)), stdin_text="".join(f"{p}\0" for p in hidden)))
        for p in shown:
            target = dest / p
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            for anc in target.parents:
                if anc == dest:
                    break
                if anc.is_file():
                    anc.unlink()
        if shown:
            _must(_run([_git_exe(), "checkout-index", "-f", "-u", "-z", "--stdin"], dest, export_step_timeout_s(len(shown)), env=_raw_checkout_env(), stdin_text="".join(f"{p}\0" for p in shown)))
    return [*gone, *(p for p, _, _ in put)]


def _must(out: subprocess.CompletedProcess) -> None:
    if out.returncode:
        raise _MirrorStale(f"{' '.join(out.args[1:3])} failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")


def _advance(dest: Path, mroot: Path, sha: str, closure: Optional[Collection[str]] = None) -> int:
    """Move the mirror from its recorded state to `sha`'s tree: one `diff-tree` names the paths that differ
    (none: no write at all), after `_restore_missing` has written back any indexed file the worktree lost
    among `restore_scope` (default `closure`; both None: the whole index),
    and `_apply_diff` rewrites only those (a scoped mirror's `closure` members only);
    a non-plain-file change falls back to `read-tree -u -m <old> <sha>` on a full mirror and is `_MirrorStale`
    on a scoped one (a whole-tree read would write outside the closure). Returns the path count. Raises
    `_MirrorStale` when the mirror cannot be advanced (it is left marked for rebuild)."""
    old = _state_read(mroot)
    if old is None:
        raise _MirrorStale("mirror state unknown")
    restored = _restore_missing(dest, mroot, closure)
    diff = _run([_git_exe(), "diff-tree", "-r", "--raw", "-z", "--no-renames", old, sha], dest, export_step_timeout_s())
    if diff.returncode:
        raise _MirrorStale(f"diff-tree {old[:12]}..{sha[:12]} failed: {diff.stderr.strip()[-_OUTPUT_TAIL:]}")
    if not diff.stdout.strip("\0"):
        return restored
    _state_write(mroot, None)
    names = _apply_diff(dest, diff.stdout, closure)
    if names is None:
        if closure is not None:
            raise _MirrorStale(f"non-plain-file change {old[:12]}..{sha[:12]} in a scoped mirror")
        moved = _run([_git_exe(), "read-tree", "-m", "-u", old, sha], dest, export_step_timeout_s(), env=_raw_checkout_env())
        if moved.returncode:
            raise _MirrorStale(f"read-tree {old[:12]}..{sha[:12]} failed: {moved.stderr.strip()[-_OUTPUT_TAIL:]}")
        names = [t for t in diff.stdout.split("\0") if t and not t.startswith(":")]
    _state_write(mroot, sha)
    return restored + (len(names) if closure is not None else _written(names))


def _declared(paths: Sequence[str]) -> tuple:
    """The declared repo-relative paths, normalised to posix and deduplicated; `ExportError` on one that is
    absolute, drive-qualified, climbs out of the repo or enters `.git`."""
    out: dict = {}
    for rel in paths:
        parts = PurePosixPath(rel.replace("\\", "/")).parts
        if (
            not rel or not parts or rel.startswith(("/", "\\")) or Path(rel).is_absolute() or PureWindowsPath(rel).drive
            or ".." in parts or parts[0].lower() == ".git"
        ):
            raise ExportError(f"declared path {rel!r} is not a plain repo-relative path")
        out[PurePosixPath(*parts).as_posix()] = None
    return tuple(out)


def _expand_dirs(root: Path, rels: Sequence[str]) -> tuple:
    """`rels` with each directory entry replaced by the files under it: every worktree file (untracked
    included; `.git` and `__pycache__` skipped), plus the tracked files the index holds under it that the worktree
    lacks (so a deleted directory or a deleted file in one exports as deletions). A file entry passes through."""
    from coordinator_core.ops.dispatch_emit import test_reach

    out: dict = {}
    tracked_all = None
    for rel in rels:
        src = root / rel
        if src.is_file():
            out[rel] = None
            continue
        if src.is_dir():
            for base, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
                for name in files:
                    out[(Path(base) / name).relative_to(root).as_posix()] = None
        else:
            out[rel] = None
        if tracked_all is None:
            tracked_all = test_reach._tracked(root)
        prefix = f"{rel}/"
        for tracked in tracked_all:
            if tracked.startswith(prefix):
                out[tracked] = None
    return tuple(out)


def _overlay(
    root: Path, dest: Path, mroot: Path, sha: str, rels: Sequence[str],
    closure: Optional[Collection[str]] = None, overrides: Optional[Mapping[str, bytes]] = None,
) -> tuple:
    """Put the worktree bytes of each declared path of `root` into the mirror (a path in `overrides` takes those
    bytes instead: HEAD plus the run's own hunks), staging only the paths whose bytes
    differ (a path absent from the worktree is a deletion); nothing else of the worktree is read. On a full
    mirror, paths under its sparse-excluded trees are skipped. Returns `(paths written, the mirror's new tree
    sha)`; no write leaves the state at `sha`. A scoped mirror's recorded tree holds only its closure, which
    `_advance` filters by. Raises `_MirrorStale` when git cannot record the overlay."""
    _refuse_source_targets(root, dest)
    todo: list = []
    for rel in rels:
        if closure is None and rel.startswith(_SPARSE_EXCLUDE):
            continue
        src, out = root / rel, dest / rel
        if overrides and rel in overrides:
            data = overrides[rel]
            if not (out.is_file() and out.read_bytes() == data):
                todo.append((rel, data))
        elif src.is_file():
            data = src.read_bytes()
            if not (out.is_file() and out.read_bytes() == data):
                todo.append((rel, data))
        elif not src.exists() and out.is_file():
            todo.append((rel, None))
    if not todo:
        return 0, sha
    _reject_removed_imports(root, dest, sha, dict(todo), closure)
    _state_write(mroot, None)
    for rel, data in todo:
        out = dest / rel
        if data is None:
            out.unlink()
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
    names = [rel for rel, _ in todo]
    for i in range(0, len(names), _ADD_BATCH):
        batch = names[i:i + _ADD_BATCH]
        added = _run([_git_exe(), "--literal-pathspecs", "add", "-f", "-A", "--", *batch], dest, export_step_timeout_s(len(batch)))
        if added.returncode:
            raise _MirrorStale(f"staging the overlay failed: {added.stderr.strip()[-_OUTPUT_TAIL:]}")
    tree = _run([_git_exe(), "write-tree"], dest, export_step_timeout_s(len(names)))
    at = tree.stdout.strip()
    if tree.returncode or not _FULL_SHA.fullmatch(at):
        raise _MirrorStale(f"recording the overlay tree failed: {tree.stderr.strip()[-_OUTPUT_TAIL:]}")
    _state_write(mroot, at)
    return len(names), at


def _defined_names(data: bytes) -> set[str]:
    import ast

    try:
        tree = ast.parse(data)
    except SyntaxError:
        return set()
    names: set[str] = set()

    def bound(target) -> None:
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                bound(element)
        elif isinstance(target, ast.Starred):
            bound(target.value)

    def walk(body) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    bound(target)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, (ast.If, ast.With, ast.AsyncWith)):
                walk(node.body)
                walk(getattr(node, "orelse", ()))
            elif isinstance(node, ast.Try):
                for block in (node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)):
                    walk(block)

    walk(tree.body)
    return names


def _reject_removed_imports(
    root: Path, dest: Path, sha: str, writes: dict[str, bytes | None],
    closure: Optional[Collection[str]] = None,
) -> None:
    """Check surviving importers when an overlay removes a declared Python definition."""
    from coordinator_core.ops.dispatch_emit import test_reach

    removed = {}
    for rel, data in writes.items():
        before = dest / rel
        if not rel.endswith(".py") or not before.is_file():
            continue
        after = _defined_names(data) if data is not None else set()
        if "__getattr__" in after:
            # trap: a module-level __getattr__ serves names no static read sees (ask_compose._INVOKE).
            continue
        missing = _defined_names(before.read_bytes()) - after
        if missing:
            removed[rel] = missing
    if not removed:
        return

    names = sorted(set().union(*removed.values()))
    candidates = set(writes)
    if closure is None:
        patterns = [arg for name in names for arg in ("-e", name)]
        probe = run_git(
            ["grep", "--threads=1", "-l", "-z", "-F", *patterns, sha, "--", "*.py"],
            cwd=str(root), binary=True,
        )
        if probe.returncode not in (0, 1):
            raise ExportError("could not verify importers of Python definitions removed by clean export")
        candidates.update(
            raw.decode("utf-8", "surrogateescape").partition(":")[2]
            for raw in probe.stdout_bytes.split(b"\0") if raw
        )
    else:
        candidates.update(closure)
    encoded = tuple(name.encode("utf-8") for name in names)
    modules = test_reach._module_map(removed.keys())
    for importer in sorted(candidates):
        if not importer.endswith(".py"):
            continue
        path = dest / importer
        if importer in writes:
            data = writes[importer]
        else:
            data = path.read_bytes() if path.is_file() else None
        if data is None or not any(name in data for name in encoded):
            continue
        current = test_reach.module_name_for_file(importer)
        for record in test_reach._scan_imports(data.decode("utf-8", errors="replace")):
            module = record.module
            if record.level:
                module = test_reach.resolve_relative_module(
                    module, record.level, current, path.name == "__init__.py",
                )
            if module in modules:
                target = modules[module]
                missing = sorted(removed[target].intersection(record.names))
                if missing:
                    raise ForeignSplitError(importer, target, missing)


def _mirror_has(dest: Path, sha: str) -> bool:
    """One git probe: the mirror resolves `sha` to a commit and its tree."""
    return run_git(["cat-file", "-e", f"{sha}^{{tree}}"], cwd=str(dest)).returncode == 0


def _ensure_commit(root: Path, dest: Path, sha: str) -> None:
    """Make the mirror resolve the measured `sha` before any unpack. A hit costs one probe. A miss fetches that
    one sha from the source into the mirror (no refs, no tags, no reclone), under `export_step_timeout_s`; when the
    fetch cannot supply it, the source's object store is appended to the mirror's `objects/info/alternates`.
    `MeasuredCommitMissing` when the mirror still cannot resolve it."""
    if _mirror_has(dest, sha):
        return
    try:
        fetched = _run(
            [_git_exe(), "fetch", "-q", "--no-tags", "--no-auto-gc", "--no-write-fetch-head", str(root), sha],
            dest, export_step_timeout_s(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        why = f"fetch from the source failed: {type(exc).__name__}"
    else:
        if fetched.returncode == 0 and _mirror_has(dest, sha):
            return
        why = f"fetch from the source failed: {fetched.stderr.strip()[-_OUTPUT_TAIL:] or fetched.returncode}"
    src_objects = run_git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], cwd=str(root))
    objects = Path(src_objects.stdout.strip()) if src_objects.returncode == 0 and src_objects.stdout.strip() else root / ".git" / "objects"
    if objects.is_dir():
        info = dest / ".git" / "objects" / "info"
        alternates = info / "alternates"
        try:
            info.mkdir(parents=True, exist_ok=True)
            known = alternates.read_text(encoding="utf-8").splitlines() if alternates.exists() else []
            line = str(objects.resolve())
            if line not in known:
                alternates.write_bytes("".join(f"{k}\n" for k in [*known, line]).encode("utf-8"))
        except (OSError, UnicodeError) as exc:
            why += f"; cannot update mirror alternates: {type(exc).__name__}"
        else:
            if _mirror_has(dest, sha):
                return
            why += "; the source object store as an alternate did not resolve it"
    else:
        why += "; the source has no object store to use as an alternate"
    raise MeasuredCommitMissing(sha, root, dest, why)


def _prepare(
    root: Path, mroot: Path, sha: str, leg: LegHook, overlay: Sequence[str] = (), closure: Optional[Collection[str]] = None,
    overrides: Optional[Mapping[str, bytes]] = None,
) -> Path:
    """The mirror worktree at commit `sha` plus the `overlay` paths' worktree bytes (`overrides` bytes where given), under the held lock. A first
    use clones (leg "clone") and fills; later uses advance by `_advance` (leg "checkout", which also covers the
    overlay and reports `files_written`). A `closure` scopes the mirror to those tracked paths: a cold fill and a
    warm advance write only them, a warm mirror missing some of them gains them (`_extend`), and a full mirror
    already holds them. `closure` None wants a full mirror: a warm scoped one is advanced under its own closure and
    widened in place (`_widen_to_full`), never refilled. An unreadable closure is re-derived from the slot index
    (`_rederive_closure`); a full slot left at `at: null` with a readable index is resumed (`_resume_full`). Each
    repair notes `warm_repair` on the checkout leg and a timeout of it names it. A mirror that cannot advance is
    rebuilt once; a failure on the fresh build is an `ExportError`. A cold fill notes its `ColdCause` on the
    checkout leg (`cold_cause`) and carries it into every `ExportError` it raises, a timeout included; a timeout of
    the warm advance names its step."""
    for rebuilt in (False, True):
        cause: Optional[ColdCause] = None
        have: Optional[frozenset] = None
        repairs: list = []
        step = "advance"
        resume = False
        try:
            if rebuilt:
                cause = ColdCause.REBUILD_AFTER_STALE
            elif _state_read(mroot) is None:
                if closure is None and _resumable(mroot, mroot / root.resolve().name):
                    resume = True
                    repairs.append(ColdCause.NO_STATE.value)
                else:
                    cause = ColdCause.NO_STATE
            elif not (mroot / root.resolve().name / ".git").exists():
                cause = ColdCause.NO_CLONE
            else:
                try:
                    have = _mirror_closure(mroot)
                except _MirrorStale:
                    step = f"warm_repair={ColdCause.CLOSURE_UNREADABLE.value}"
                    try:
                        have = _rederive_closure(mroot / root.resolve().name, mroot)
                        repairs.append(ColdCause.CLOSURE_UNREADABLE.value)
                    except _MirrorStale:
                        cause = ColdCause.CLOSURE_UNREADABLE
                if cause is None and closure is None and have is not None:
                    repairs.append(ColdCause.CLOSURE_TO_FULL.value)
                if cause is None and have is None and _sparse_stale(mroot / root.resolve().name):
                    cause = ColdCause.SPARSE_CHANGED
            if repairs:
                step = f"warm_repair={','.join(repairs)}"
            if cause is not None:
                with _cold_named(cause):
                    dest = _build(root, mroot, leg, scoped=closure is not None)
            else:
                dest = mroot / root.resolve().name
            ahead = step
            step = "ensure_commit"
            _ensure_commit(root, dest, sha)
            step = ahead
            try:
                with leg("checkout") as extra:
                    if cause is not None:
                        _note(extra, cold_cause=cause.value)
                        with _cold_named(cause):
                            written = _fill(dest, mroot, sha, closure)
                    else:
                        if repairs:
                            _note(extra, warm_repair=",".join(repairs))
                        if resume:
                            written = _resume_full(dest, mroot, sha)
                        else:
                            written = _advance(dest, mroot, sha, have) + _extend(dest, mroot, sha, have, closure)
                            if closure is None and have is not None:
                                written += _widen_to_full(dest, mroot, sha, have)
                    at = sha
                    _verify_blobs(dest, sha, closure)
                    if overlay:
                        wrote, at = _overlay(root, dest, mroot, sha, overlay, closure, overrides)
                        written += wrote
                    _note(extra, files_written=written)
            except _MirrorStale as exc:
                if cause is not None:
                    raise ExportError(f"clean mirror unusable after a rebuild (cold_cause={cause.value}): {exc}") from exc
                _drop(mroot)
                continue
        except subprocess.TimeoutExpired as exc:
            raise _timeout_error(exc, cause.value if cause is not None else None, step) from exc
        _state_write(mroot, at)
        return dest
    raise AssertionError("unreachable: the second pass is cold and either returns or raises")


@contextmanager
def _cold_named(cause: ColdCause) -> Iterator[None]:
    """Append `cold_cause=<cause>` to a plain `ExportError` raised inside the scope; a typed subclass or a text
    that already names a cause passes unchanged."""
    try:
        yield
    except ExportError as exc:
        if type(exc) is not ExportError or "cold_cause=" in str(exc):
            raise
        raise ExportError(f"{exc} (cold_cause={cause.value})") from exc


def _timeout_error(exc: subprocess.TimeoutExpired, cold_cause: Optional[str] = None, step: str = "") -> ExportError:
    """A timed-out export step as the `ExportError` naming it: the cold cause of a fill, else the `step`, with
    the budget and where that budget comes from."""
    budget = float(exc.timeout) if isinstance(exc.timeout, (int, float)) else None
    where = f" filling a cold slot (cold_cause={cold_cause})" if cold_cause else f" in step {step}" if step else ""
    err = ExportError(f"clean export timed out after {_timeout_text(exc)}{where} ({budget_source(budget)}): {exc}")
    cmd = exc.cmd if isinstance(exc.cmd, str) else " ".join(str(a) for a in (exc.cmd or ()))
    #: the named flag a consumer reads instead of a bare zero-test result
    err.export_unavailable = {"step": step or (f"cold_fill:{cold_cause}" if cold_cause else ""), "command": cmd,
                              "timeout_s": budget}
    return err


def _past_head_overrides(root: Path, overlay: Sequence[str], overrides: Optional[Mapping[str, bytes]]) -> Sequence[str]:
    """`overlay` without the paths whose override equals their HEAD blob: the mirror holds them at HEAD, so their
    worktree imports are no dependency. `overlay` whole when HEAD cannot be read."""
    if not overrides:
        return overlay
    try:
        heads = _head_sources(root, [rel for rel in overlay if rel in overrides])
    except Exception:  # noqa: BLE001 -- HEAD unreadable: check every path
        return overlay
    return [rel for rel in overlay if heads.get(rel) is None or heads[rel] != overrides.get(rel)]


def _prepare_guarded(
    root: Path, mroot: Path, sha: str, leg: LegHook, overlay: Sequence[str] = (), closure: Optional[Collection[str]] = None,
    overrides: Optional[Mapping[str, bytes]] = None, *, run_id: str = "", members: Sequence[str] = (),
) -> Path:
    """`_prepare` with a timeout or OS failure named as an `ExportError`."""
    try:
        _check_overlay_imports(
            root, _past_head_overrides(root, overlay, overrides),
            **({"run_id": run_id} if run_id else {}), **({"members": members} if members else {}),
            **({"overrides": overrides} if overrides else {}),
        )
        return _prepare(root, mroot, sha, leg, overlay, closure, overrides)
    except subprocess.TimeoutExpired as exc:
        raise _timeout_error(exc) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExportError(f"clean export did not complete: {type(exc).__name__}: {exc}") from exc


def _names_a_path(root: Path, token: str) -> bool:
    """`token` can name a test file or directory: a separator, a `.py` suffix, a node id, or an existing path.
    A flag or a bare word (`python`, `pytest`) cannot, and `test_closure` scans the whole index for each token
    it cannot place."""
    return not token.startswith("-") and (
        "/" in token or "\\" in token or token.endswith(".py") or "::" in token or os.path.lexists(root / token)
    )


def _closure_for(
    root: Path, declared: Sequence[str], argv: Sequence[str], targeted_only: bool = False
) -> Optional[frozenset]:
    """The tracked paths the test command `argv` needs (`export_closure.test_closure`), or `None` for a full
    fill: no `argv`, no test seed in it or the declared paths, or a closure that cannot be computed. A full fill
    says why on stderr; a closure failure never refuses the export. `targeted_only` keeps an unproven closure
    or a directory argv targeted (see `test_closure`)."""
    if not argv:
        return None
    from coordinator_core.ops.dispatch_emit.export_closure import test_closure

    try:
        found = test_closure(root, declared, [t for t in argv if _names_a_path(root, t)], targeted_only=targeted_only)
    except Exception as exc:  # the closure only narrows the fill; any failure to compute it is a full fill
        print(f"[clean-export] closure not computed ({type(exc).__name__}: {exc}); full fill", file=sys.stderr)
        return None
    if found.paths is None:
        print(f"[clean-export] {found.note}", file=sys.stderr)
        return None
    return found.paths | _seed_data(root, found.seeds)


def _seed_data(root: Path, seeds: Sequence[str]) -> frozenset:
    """The tracked non-Python files under each seed's directory: a test reads its data files by path, which no
    import closure names. A seed at the repo root brings only the root's own files."""
    from coordinator_core.ops.dispatch_emit import test_reach

    dirs = {PurePosixPath(s).parent.as_posix() for s in seeds}
    prefixes = tuple(f"{d}/" for d in dirs if d != ".")
    at_root = "." in dirs
    return frozenset(
        p for p in test_reach._tracked(root)
        if not p.endswith(".py") and (p.startswith(prefixes) or (at_root and "/" not in p))
    )


@contextmanager
def clean_export(
    root: Path, run_id: str, paths: Sequence[str], leg: LegHook = _no_leg, argv: Sequence[str] = (),
    overrides: Optional[Mapping[str, bytes]] = None, members: Sequence[str] = (), targeted_only: bool = False,
    fill: Optional[dict] = None,
) -> Iterator[Path]:
    """Yield the mirror worktree at HEAD plus the worktree bytes of the declared `paths` only (`overrides` bytes
    for a path shared with a peer), never any other
    worktree dirt: a peer's dirty file exports at its HEAD bytes. A dirty Python overlay needing a name absent from that HEAD copy raises `CoTenantDependency`. With the test command
    `argv` the worktree holds only that command's test closure (see `_closure_for`); without it, every tracked
    path. The mirror lock is held until the `with` exits; the mirror persists. `members` (a joint export) are the
    run ids whose own paths are credited, each read from its own record and unioned; `run_id` is then only the lock
    label and never a record key. `targeted_only` raises `NoTargetedClosure` instead of a full fill; a `fill`
    dict receives `full` (True for a full fill). Raises `ExportError` (a timeout names its budget)."""
    rels = _expand_dirs(root, _declared(paths))
    closure = _closure_for(root, rels, argv, targeted_only)
    if targeted_only and closure is None:
        raise NoTargetedClosure("no test seed for a targeted-only closure")
    if fill is not None:
        fill["full"] = closure is None
    with _mirror_lock(root, f"clean-export {run_id}") as mroot:
        yield _prepare_guarded(
            root, mroot, _commit_sha(root, "HEAD"), leg, rels, closure, overrides, run_id=run_id, members=members,
        )


def _head_sources(root: Path, rels: Collection[str]) -> dict[str, Optional[bytes]]:
    """HEAD blob bytes per path, `None` for a path HEAD does not hold as a regular file. Reads loose and packed
    objects in-process (`head_blobs` + `read_object`), so it adds no git spawn per file."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_blobs

    heads = head_blobs(root, sorted(rels))
    common = resolve_git_common_dir(root)
    out: dict[str, Optional[bytes]] = {}
    for rel in rels:
        entry = heads.get(rel)
        obj = read_object(common, entry[1]) if entry and entry[0] in (0o100644, 0o100755) else None
        out[rel] = obj[1] if obj is not None and obj[0] == "blob" else None
    return out


def _own_write_set(root: Path, run_id: str) -> frozenset:
    """The run's whole recorded write set, peer-held paths included (`run_write_set_full`, not the split
    forms, which drop a shared path). Empty when `run_id` is unset or the record is unreadable."""
    if not run_id:
        return frozenset()
    from coordinator_core.ops.dispatch_emit import in_run_widen
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.run_write_set import run_write_set_full

    try:
        declared = frozenset(run_write_set_full(root, run_id, "")[0]) | frozenset(in_run_widen.widened_paths(record_dir(root, run_id)))
    except Exception:  # an unknown write set keeps the peer diagnosis
        return frozenset()
    return declared - _ignored_untracked(root, declared)


def _ignored_untracked(root: Path, paths: Collection[str]) -> frozenset:
    """The `paths` git ignores that the index does not track: a per-machine file never reaches the mirror. A
    path in the index stays whatever .gitignore says; an undecided verdict or unreadable index drops nothing."""
    from coordinator_core.git.git_state import read_index_paths
    from coordinator_core.git.ignore_match import IgnoreMatcher

    try:
        indexed = read_index_paths(root)
        matcher = IgnoreMatcher(root)
        return frozenset(p for p in paths if p not in indexed and matcher.ignored(p.replace("\\", "/"), False) is True)
    except Exception:  # noqa: BLE001 -- keep every path
        return frozenset()


def _printed_writes(root: Path, run_id: str) -> list:
    """The paths the run's agents wrote, from their per-write blob prints (`run_write_prints`): fix-leg and
    undeclared writes, untracked non-test modules included, which no manifest or snapshot names. Scratch paths
    drop; a deleted path (print None) stays, so its deletion reaches the mirror. A path in the run's own-edits
    journal is its own write too, so a `reads_at_head` path the run edited reaches the mirror as the run's
    bytes, never HEAD's. [] with no record."""
    if not run_id:
        return []
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    printed = dict.fromkeys(run_write_prints.read(root, run_id) or {})
    try:
        journaled = own_edit_journal.entries(record_dir(root, run_id))
    except (OSError, ValueError):
        journaled = {}
    return [p for p in dict.fromkeys([*printed, *journaled]) if p and not p.startswith("scratch/")]


def _kept_paths(root: Path, run_id: str) -> list:
    """The paths of the run's own landed blobs (`_run_landed_blobs`); [] with no `run_id`."""
    if not run_id:
        return []
    return [p for p in _run_landed_blobs(measured_rev_record_path(root, run_id).parent) if p and not p.startswith("scratch/")]


def _unreadable_record(home: Path) -> Optional[Path]:
    """The first of `home`'s `kept.json` / `evicted.json` that is present but is not a JSON object, else None."""
    for name in ("kept.json", "evicted.json"):
        path = home / name
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return path
        if not isinstance(doc, dict):
            return path
    return None


def _own_recorded(root: Path, run_id: str) -> dict[str, tuple[str, Path]]:
    """`{path: (own blob sha, record dir)}` of the kept and evicted blobs of the run and its `resumed_from`
    predecessors (an evicted blob outranks a kept one). Raises `OSError` naming a present `kept.json` / `evicted.json` that does not parse: an unreadable
    record is never an empty own set."""
    if not run_id:
        return {}
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    own_home = measured_rev_record_path(root, run_id).parent
    homes = [own_home] + [measured_rev_record_path(root, pred).parent for pred in _resumed_chain(root, run_id) if safe_id(pred)]
    out: dict[str, tuple[str, Path]] = {}
    for home in homes:
        bad = _unreadable_record(home)
        if bad is not None:
            raise OSError(f"unreadable chain record {bad}")
        for rel, blob in {**_kept_blobs(home), **_evicted_blobs(home)}.items():
            out.setdefault(rel, (blob, home))
    return {p: v for p, v in out.items() if p and not p.startswith("scratch/")}


def _recorded_bytes(root: Path, blob: str, home: Path) -> Optional[bytes]:
    """The bytes of own blob `blob` from the record's `withheld-blobs`, else the git object store; None when neither has them."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    try:
        data = (home / "withheld-blobs" / blob).read_bytes()
        if blob_sha(data) == blob:
            return data
    except OSError:
        pass
    obj = read_object(resolve_git_common_dir(root), blob)
    return obj[1] if obj is not None and obj[0] == "blob" else None


def _recorded_state(root: Path, recorded: Mapping[str, tuple]) -> tuple:
    """`(live, heads)`: each recorded path's worktree blob sha (None when absent) and its HEAD `(mode, sha)` entry
    map; `heads` is None when HEAD cannot be read, which no path then equals."""
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    live: dict = {}
    for rel in recorded:
        try:
            live[rel] = blob_sha((root / rel).read_bytes())
        except OSError:
            live[rel] = None
    try:
        heads: Optional[dict] = head_blobs(root, sorted(recorded))
    except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: a present worktree file counts as off-head
        print(f"[clean-export] advisory: HEAD blobs of own recorded paths not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        heads = None
    return live, heads


def _chain_own_paths(root: Path, run_id: str) -> frozenset:
    """The recorded own paths (`_own_recorded`) whose live bytes still match the record, equal HEAD, or are absent: any
    other bytes are a foreign rewrite and no longer the run's own. Empty, with an advisory, when a record or HEAD
    is unreadable: an unreadable record never credits a path."""
    try:
        recorded = _own_recorded(root, run_id)
        if not recorded:
            return frozenset()
        live, heads = _recorded_state(root, recorded)
    except Exception as exc:  # noqa: BLE001 -- no path is credited own on an unreadable record
        print(f"[clean-export] advisory: own recorded paths not credited ({type(exc).__name__}: {exc})", file=sys.stderr)
        return frozenset()
    return frozenset(
        rel for rel, (blob, _home) in recorded.items()
        if live[rel] is None or live[rel] == blob or (heads is not None and live[rel] == (heads.get(rel) or (0, None))[1])
    )


_STALE_CLOCK_SLACK_SECS = 2


def _record_epoch(home: Path, blob: str) -> Optional[float]:
    """When the record at `home` withheld `blob`: its `withheld-blobs` file's mtime, else the newest `kept.json` /
    `evicted.json` mtime; None when none is readable."""
    times = []
    for name in (Path("withheld-blobs") / blob, Path("kept.json"), Path("evicted.json")):
        try:
            times.append((home / name).stat().st_mtime)
        except OSError:
            continue
        if name.parts[0] == "withheld-blobs":
            return times[-1]
    return max(times) if times else None


def _head_moved_past(root: Path, rel: str, home: Path, blob: str) -> bool:
    """True when HEAD's last commit touching `rel` is newer than the record that withheld `blob`: the blob was cut
    against a base HEAD has since replaced. False when either time is unknown."""
    since = _record_epoch(home, blob)
    if since is None:
        return False
    out = run_git(["-C", str(root), "log", "-1", "--format=%ct", "HEAD", "--", rel])
    stamp = out.stdout.strip()
    return out.returncode == 0 and stamp.isdigit() and int(stamp) > since + _STALE_CLOCK_SLACK_SECS


def _own_delta_blob_bytes(root: Path, run_id: str, rel: str) -> Optional[bytes]:
    """The bytes of the blob the run chain's `withheld-own-delta.json` records for `rel` (HEAD plus only the run's
    change; the run's own record wins over a `resumed_from` predecessor's); None when none names it or it is
    unreadable. Never raises."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

        chain = [run_id, *(r for r in _resumed_chain(root, run_id) if safe_id(r))]
        blob = next((b for b in (recorded_own_delta(root, name).get(rel) for name in chain) if b), None)
        obj = read_object(resolve_git_common_dir(root), blob) if blob else None
        return obj[1] if obj is not None and obj[0] == "blob" else None
    except Exception:  # noqa: BLE001 -- an unreadable own-delta record names no bytes
        return None


def _peer_held_own_bytes(root: Path, run_id: str, rel: str, head: Optional[bytes], recorded: Optional[bytes]) -> Optional[bytes]:
    """HEAD plus only the run's own hunks for the peer-held tracked `rel` whose worktree no longer carries them: the
    run's own-delta blob, else `recorded` (its evicted blob) trimmed of the peers' blocks against `head`; None
    when neither yields bytes. Never raises."""
    data = _own_delta_blob_bytes(root, run_id, rel)
    if data is not None or recorded is None or head is None:
        return data
    try:
        return _peer_trimmed(root, run_id, rel, head, recorded)
    except Exception as exc:  # noqa: BLE001 -- an unjudged record keeps the path at HEAD
        print(f"[clean-export] advisory: peer hunks of {rel} not trimmed from its record ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def own_recorded_overrides(
    root: Path, run_id: str, paths: Collection[str], peer_shared: Collection[str] = (),
) -> dict[str, bytes]:
    """`{path: bytes}` of the recorded own blob for each of `paths` whose worktree is absent or at HEAD's bytes. A tracked
    path in `peer_shared` never takes its recorded blob whole, which may carry a peer's hunks: it takes HEAD plus the
    run's own hunks (`_peer_held_own_bytes`), also when only the own-delta record names it. A tracked path whose HEAD
    bytes were committed after the record withheld the blob is left out: the stale blob would replace newer landed
    bytes. Never raises."""
    try:
        recorded = {p: v for p, v in _own_recorded(root, run_id).items() if p in paths}
        held_only = [p for p in paths if p in peer_shared and p not in recorded]
        if not recorded and not held_only:
            return {}
        no_recorded_blob = ("", Path())  # own-delta-only path: no recorded blob or home, so state resolves to HEAD
        live, heads = _recorded_state(root, {**recorded, **dict.fromkeys(held_only, no_recorded_blob)})
        out: dict[str, bytes] = {}
        for rel in [*recorded, *held_only]:
            blob, home = recorded.get(rel, ("", None))
            head = (heads.get(rel) or (0, None))[1] if heads is not None else None
            if blob and live[rel] == blob or (live[rel] is not None and (heads is None or live[rel] != head)):
                continue
            if rel in peer_shared and (heads is None or head is not None):
                if heads is None:
                    continue
                head_bytes = _head_sources(root, [rel]).get(rel)
                held = _recorded_bytes(root, blob, home) if blob else None
                own = _peer_held_own_bytes(root, run_id, rel, head_bytes, held)
                if own is not None and own != head_bytes:
                    out[rel] = own
                continue
            if blob and head is not None and head != blob and _head_moved_past(root, rel, home, blob):
                continue
            data = _recorded_bytes(root, blob, home) if blob else None
            if data is not None:
                out[rel] = data
        return out
    except Exception as exc:  # noqa: BLE001 -- an unreadable record leaves the worktree overlay as it was
        print(f"[clean-export] advisory: own recorded blobs not applied ({type(exc).__name__}: {exc})", file=sys.stderr)
        return {}


def _recorded_own_bytes(root: Path, run_id: str, paths: Collection[str]) -> dict[str, bytes]:
    """`{path: bytes}` of the recorded own blob for each of `paths` (a peer-shared path whose own hunks could not be
    split) that HEAD does not hold: a new file has no HEAD bytes to split, so its recorded blob is the run's own.
    A tracked path is never named. Never raises."""
    if not paths:
        return {}
    try:
        from coordinator_core.git.git_state import head_blobs

        recorded = {p: v for p, v in _own_recorded(root, run_id).items() if p in set(paths)}
        if not recorded:
            return {}
        tracked = head_blobs(root, sorted(recorded))
        out: dict[str, bytes] = {}
        for rel, (blob, home) in recorded.items():
            if rel in tracked:
                continue
            data = _recorded_bytes(root, blob, home)
            if data is not None:
                out[rel] = data
        return out
    except Exception as exc:  # noqa: BLE001 -- an unreadable record leaves the worktree overlay as it was
        print(f"[clean-export] advisory: recorded own bytes of shared paths not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        return {}


_OVERLAID_NOTE_CAP = 8


def _own_worktree_files(root: Path, run_id: str) -> list:
    """The run's own write-set paths, plus its resumed chain's recorded paths still at their recorded bytes, that are
    files inside the worktree; [] when the write record is unreadable. A chain path is the lineage's delta: it
    reaches the mirror as tree bytes, so the dirty-import check never calls it absent."""
    try:
        owned = dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id), *sorted(_chain_own_paths(root, run_id))])
    except (OSError, ValueError):  # an unreadable write record overlays nothing; any other error is a bug and surfaces
        return []
    wanted = []
    for rel in owned:
        parts = PurePosixPath(rel).parts
        if rel.startswith(_SPARSE_EXCLUDE) or ".." in parts or rel.startswith("/") or PureWindowsPath(rel).drive:
            continue
        if (root / rel).is_file():
            wanted.append(rel)
    return wanted


def own_dirty_tracked_writes(root: Path, run_id: str, sha: str) -> tuple:
    """`(paths, overrides)` of the run's own dirty tracked writes `sha` lacks; a peer-named path carries only its own hunks when split,
    else its worktree bytes (own and live siblings' hunks), never `sha`'s."""
    wanted = _own_worktree_files(root, run_id)
    if not wanted:
        return [], {}
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    tracked = [rel for rel in wanted if rel in head_blobs(root, wanted)]
    if not tracked:
        return [], {}
    try:
        carried = {p: oid for p, _, oid in _ls_tree(root, sha, tracked)}
    except (_MirrorStale, OSError, subprocess.SubprocessError):
        return [], {}
    differing = []
    for rel in tracked:
        try:
            if rel in carried and blob_sha((root / rel).read_bytes()) != carried[rel]:
                differing.append(rel)
        except OSError:
            continue
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits

    try:
        sibling = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
    except Exception:  # noqa: BLE001 -- peers unknown: every path is treated as shared and split where it can be
        sibling = set(tracked)

    def peer_named(rel: str) -> bool:
        if rel in sibling:
            return True
        try:
            return bool(co_tenant_owner.peer_hunk_runs(root, rel, exclude_run_id=run_id))
        except Exception:  # noqa: BLE001 -- peers unknown: the path is treated as shared and split where it can be
            return True

    at_sha = [rel for rel in tracked if rel in carried and rel not in differing]
    peer_shared = {rel for rel in tracked if peer_named(rel)}
    restored = _restored_own_paths(root, run_id, at_sha, carried, peer_shared)
    if not differing and not restored:
        return [], {}
    shared = [rel for rel in differing if rel in peer_shared]
    split = own_hunk_overrides(root, run_id, shared)
    paths = [*differing, *restored]
    _name_sibling_hunk_mismatch(root, run_id, [rel for rel in shared if rel not in split])
    overrides = {**own_recorded_overrides(root, run_id, set(paths), peer_shared=peer_shared), **split}
    return paths, {rel: data for rel, data in overrides.items() if rel in paths}


def _restored_own_paths(
    root: Path, run_id: str, at_sha: Sequence[str], carried: Mapping[str, str], peer_shared: Collection[str] = (),
) -> list:
    """The tracked own paths of `at_sha` (worktree bytes equal `sha`'s) whose recorded own blob (kept or evicted) differs
    from `carried`'s blob: the worktree lost the run's edit (restored to HEAD), so the record is the only source of
    its bytes, delivered through `own_recorded_overrides`. [] when none."""
    if not at_sha:
        return []
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    recorded = own_recorded_overrides(root, run_id, set(at_sha), peer_shared=peer_shared)
    return [rel for rel in at_sha if rel in recorded and blob_sha(recorded[rel]) != carried[rel]]


def _name_sibling_hunk_mismatch(root: Path, run_id: str, unsplit: Sequence[str]) -> None:
    """Print `SIBLING_HUNK_MISMATCH <path>` on stderr for each of `unsplit` that `checkpoint_own_blobs` withholds
    (own hunks not separable from a live sibling's); a path wholly the run's own or equal to HEAD is silent. Never raises."""
    if not unsplit:
        return
    try:
        from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs

        _blobs, withheld = checkpoint_own_blobs(root, run_id, list(unsplit))
    except Exception:  # noqa: BLE001 -- unknown split state: stay silent, the worktree bytes are overlaid either way
        return
    for rel in withheld:
        print(
            f"[clean-export] advisory: SIBLING_HUNK_MISMATCH {rel}: own hunks not split from a live sibling's; "
            "the worktree bytes are overlaid whole",
            file=sys.stderr,
        )


def own_untracked_writes(root: Path, run_id: str, sha: str) -> list:
    """The run's own write-set paths (`_own_write_set`, `_printed_writes`) that are files in the worktree,
    absent from HEAD (untracked or staged-new) and from `sha`'s tree: new modules and tests the candidate commit
    does not carry, which reach the mirror only as overlay. A path HEAD holds is never named (a peer's dirty hunks stay at HEAD),
    nor a peer's untracked file the run did not write. [] with no run id or no readable write set."""
    try:
        owned = dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id)])
    except (OSError, ValueError):  # an unreadable write record overlays nothing; any other error is a bug and surfaces
        return []
    wanted = []
    for rel in owned:
        parts = PurePosixPath(rel).parts
        if rel.startswith(_SPARSE_EXCLUDE) or ".." in parts or rel.startswith("/") or PureWindowsPath(rel).drive:
            continue
        if (root / rel).is_file():
            wanted.append(rel)
    if wanted:
        from coordinator_core.git.git_state import head_blobs

        # invariant: HEAD, not the index, decides "tracked": a staged-new file is in the index yet absent from
        # HEAD and from `sha`, so the index view dropped the run's own new test and the mirror never held it
        at_head = head_blobs(root, wanted)
        wanted = [rel for rel in wanted if rel not in at_head]
    if not wanted:
        return []
    try:
        carried = {p for p, _, _ in _ls_tree(root, sha, wanted)}
    except (_MirrorStale, OSError, subprocess.SubprocessError):
        carried = set()
    return [rel for rel in wanted if rel not in carried]


def _worktree_blob(root: Path, rel: str) -> Optional[str]:
    """The git blob sha of the worktree file `rel`; None when it is not a readable file."""
    try:
        data = (root / rel).read_bytes()
    except OSError:
        return None
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def own_paths_missing(root: Path, dest: Path, run_id: str) -> list:
    """The run-written paths absent from HEAD that are not files under `dest` (the prepared mirror): a run-owned
    new file the worktree lost or the mirror never received. A path HEAD holds, a deletion print, a scratch,
    unsafe or directory path never counts. A tracked path whose write print differs from HEAD but whose mirror
    copy holds HEAD's bytes counts too: the mirror dropped the run's edit. [] with no run id."""
    if not run_id:
        return []
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import run_write_prints

    deleted = {p for p, blob in (run_write_prints.read(root, run_id) or {}).items() if blob is None}
    owned = [
        rel for rel in dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id)])
        if rel and rel not in deleted and not rel.endswith("/") and not rel.startswith(("scratch/", "/", *_SPARSE_EXCLUDE))
        and ".." not in PurePosixPath(rel).parts and not PureWindowsPath(rel).drive and not (root / rel).is_dir()
    ]
    if not owned:
        return []
    at_head = head_blobs(root, owned)
    missing = [rel for rel in owned if rel not in at_head and not (dest / rel).is_file()]
    printed = run_write_prints.read(root, run_id) or {}
    for rel in owned:
        entry, run_blob = at_head.get(rel), printed.get(rel)
        if entry is not None and not run_blob:
            run_blob = _worktree_blob(root, rel)
        if entry is None or not run_blob or run_blob == entry[1] or rel in missing:
            continue
        try:
            data = (dest / rel).read_bytes()
        except OSError:
            continue
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == entry[1]:
            missing.append(rel)
    missing.extend(_journaled_head_in_mirror(root, dest, run_id, at_head, set(missing)))
    return missing


def _journaled_head_in_mirror(root: Path, dest: Path, run_id: str, at_head: Mapping, skip: Collection[str]) -> list:
    """The tracked paths whose own-edits journal replays to bytes other than HEAD's while the mirror copy holds
    HEAD's bytes (a `reads_at_head` path the run edited, overlaid from HEAD): the typed `own_delta_missing` the
    caller names. A journal that does not read or replay, or a path with no mirror file, is not named."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        journaled = own_edit_journal.entries(record_dir(root, run_id))
    except (OSError, ValueError):
        return []
    gone: list = []
    for rel, path_entries in journaled.items():
        entry = at_head.get(rel)
        if entry is None or rel in skip or rel.startswith("scratch/"):
            continue
        try:
            data = (dest / rel).read_bytes()
        except OSError:
            continue
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != entry[1]:
            continue
        image = own_edit_journal.replay(data, path_entries)
        if image is not None and image != data.replace(b"\r\n", b"\n"):
            gone.append(rel)
    return gone


def _overlaid_note(paths: Sequence[str]) -> str:
    """`overlaid own path(s): ...` for a verdict note; `""` with no paths."""
    if not paths:
        return ""
    shown = ", ".join(paths[:_OVERLAID_NOTE_CAP])
    more = f" (+{len(paths) - _OVERLAID_NOTE_CAP} more)" if len(paths) > _OVERLAID_NOTE_CAP else ""
    return f"overlaid own path(s): {shown}{more}"


def _own_credit(root: Path, run_id: str) -> frozenset:
    """One run's own paths for the dirty-import check: its write set, kept blobs and chain-recorded paths."""
    try:
        kept = _kept_paths(root, run_id)
    except Exception as exc:  # noqa: BLE001 -- an unreadable kept record credits no path
        print(f"[clean-export] advisory: own kept paths not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        kept = []
    return _own_write_set(root, run_id) | frozenset(kept) | _chain_own_paths(root, run_id)


def _check_overlay_imports(
    root: Path, overlay: Sequence[str], *, run_id: str = "", members: Sequence[str] = (),
    overrides: Optional[Mapping[str, bytes]] = None,
) -> None:
    """The export holds a peer's dirty module at its HEAD bytes, so a declared dirty Python file is refused only
    when it needs a name (or a whole module) that HEAD's copy of that peer module lacks: the run would test
    against code the landing commit never contains. Peer dirt the run does not reach never refuses.
    A declared path with an `overrides` entry is read from those bytes (the run's own committed copy), so a
    foreign hunk left in the tree is no dependency; a path without one is read from the worktree.
    Raises `CoTenantDependency`, or `OwnDeltaMissing` when the needed target is in `run_id`'s own write set."""
    if not any(rel.endswith(".py") for rel in overlay):
        return
    from coordinator_core.ops.dispatch_emit import test_reach
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import changed_python_paths

    changed = changed_python_paths(root)
    if changed is None:
        print("[clean-export] advisory: worktree status unreadable; dirty-import check skipped (the run's own tests surface a missing name)", file=sys.stderr)
        return
    declared = set(overlay)
    outside = changed - declared
    if outside and run_id:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        parked = {p for p, v in co_tenant_owner.foreign_untracked(root, run_id, sorted(outside), own=declared).items() if v["state"] == "parked"}
        outside = outside - parked
    if not outside:
        return
    modules = test_reach._module_map(outside)
    needs: list[tuple[str, str, str, tuple]] = []
    importers = changed & declared
    if overrides:
        importers.update(rel for rel in declared & overrides.keys() if rel.endswith(".py"))
    for rel in sorted(importers):
        own_bytes = overrides.get(rel) if overrides else None
        records = (
            test_reach._scan_imports(own_bytes.decode("utf-8", "replace")) if own_bytes is not None
            else test_reach._records_for(root, rel)
        )
        for base, names in test_reach._resolved_imports(rel, records):
            if "*" in names:
                continue
            if (target := modules.get(base)) is not None:
                needs.append((rel, target, base, tuple(names)))
            for name in names:
                if (sub := modules.get(f"{base}.{name}")) is not None:
                    needs.append((rel, sub, f"{base}.{name}", ()))
    if not needs:
        return
    heads = _head_sources(root, {target for _, target, _, _ in needs})
    owners = {m: _own_credit(root, m) for m in (tuple(members) or (run_id,))}
    own = frozenset().union(*owners.values())

    def owner_of(target: str) -> str:
        return next((m for m, paths in owners.items() if target in paths), run_id)

    defined: dict[str, set[str]] = {}
    for rel, target, module, names in needs:
        data = heads[target]
        if data is None and target in own:
            data = _present_own_untracked(root, target, overrides)
        if data is None:
            if target in own:
                raise OwnDeltaMissing(owner_of(target), target, module)
            raise CoTenantDependency(rel, target, module, "not in HEAD", module=module, missing="module")
        have = defined.setdefault(target, _defined_names(data))
        if "__getattr__" in have:
            # trap: a module-level __getattr__ serves names no static read sees (ask_contract.SIZING_ASSEMBLE_CMD).
            continue
        for name in names:
            if (
                name not in have
                and modules.get(f"{module}.{name}") is None
                and not _clean_submodule(root, module, name, changed)
                and not _declared_submodule(module, name, declared)
            ):
                if target in own:
                    raise OwnDeltaMissing(owner_of(target), target, name)
                raise CoTenantDependency(rel, target, name, "absent at HEAD", module=module, missing="symbol")


def _present_own_untracked(root: Path, rel: str, overrides: Optional[Mapping[str, bytes]]) -> Optional[bytes]:
    """Bytes of an own path HEAD lacks (an untracked new module) read from the run's override or the worktree;
    `None` when neither holds it, so the caller still raises `OwnDeltaMissing` for a truly absent file."""
    if overrides and rel in overrides:
        return overrides[rel]
    try:
        return (root / rel).read_bytes()
    except OSError:
        return None


def _declared_submodule(package: str, name: str, declared: Collection[str]) -> bool:
    """`from package import name` where `name` is a submodule the run itself declares: the export carries the
    run's own bytes for it, so the dirty package `__init__` never had to define it.

    Trap: without this, a run that edits a submodule while a peer dirties the package `__init__` halted
    co_tenant_dependency on its own file (6b81b0: `from coordinator_core.hooks import platform_localize`)."""
    stem = package.replace(".", "/") + "/" + name
    return f"{stem}.py" in declared or f"{stem}/__init__.py" in declared


def _clean_submodule(root: Path, package: str, name: str, changed: Collection[str]) -> bool:
    """`from package import name` where `name` is a submodule on disk with no dirt: the export holds it at its
    HEAD bytes, so the dirty package `__init__` never had to define it.

    Trap: without this, any dirt in a package `__init__` refused every importer of a sibling submodule
    (bf2f0d f4e08e: `from coordinator_core.ops import method_step` read as a name ops/__init__.py lacks)."""
    stem = package.replace(".", "/") + "/" + name
    return any(
        rel not in changed and (root / rel).is_file() for rel in (f"{stem}.py", f"{stem}/__init__.py")
    )


def _mirror_env(env: dict, dest: Path) -> dict:
    """`env` with `coordinator_core` resolved from the mirror alone: PYTHONPATH is the mirror root (the caller's
    repo is not on it), and no bytecode is written, so a same-size same-second edit never runs a stale module.

    Trap: `COORDINATOR_ENGINE_ROOT` is the mirror too. A `coordinator/bin` script a test imports front-inserts
    the env-named engine root onto `sys.path`, ahead of PYTHONPATH, so an inherited root (the editable-install
    checkout) rebinds `coordinator_core` away from the mirror (f68bc7: `_launcher_head` AttributeError)."""
    from coordinator_core import pyresolve
    from coordinator_core.testing import nested_session_guard

    out = {
        **env, "PYTHONPATH": str(dest), "PYTHONDONTWRITEBYTECODE": "1",
        pyresolve.ENGINE_ROOT_ENV: str(dest),
    }
    # trap: an inherited `-p` plugin the mirror cannot import ends pytest at exit 4 before any test runs
    # (a scoped-pytest leg exports the nested-session guard); keep it only where the mirror carries it.
    plugin = nested_session_guard.PLUGIN_MODULE
    if plugin in out.get("PYTEST_ADDOPTS", "") and not (dest / (plugin.replace(".", "/") + ".py")).is_file():
        kept = out["PYTEST_ADDOPTS"].replace(f"-p {plugin}", "").split()
        if kept:
            out["PYTEST_ADDOPTS"] = " ".join(kept)
        else:
            out.pop("PYTEST_ADDOPTS")
    return out


def _pytest_env(tmp: Path, dest: Path, selection: Sequence[str], *, root: Optional[Path] = None) -> dict:
    """The mirror env of a pytest child: depth-stamped and per-run tmp. `OSError` naming the refusal when the
    nesting depth or a selection that collects the calling test forbids the spawn. With `root` (the live repo)
    the repo's declared gate env is applied last; `RepoGateEnvRefused` propagates."""
    refusal = spawn_depth.refusal_for_spawn(os.environ) or spawn_depth.selection_includes_spawner(
        selection, os.environ, str(dest)
    )
    if refusal:
        raise OSError(refusal)
    env = _mirror_env(spawn_depth.child_env(scoped_pytest.tmp_env(os.environ, tmp)), dest)
    if root is not None:
        env = repo_gate_env.gate_env_for(env, root, _gate_python(root))
    return {**env, **_child_scratch_pins(tmp)}


def _child_scratch_pins(tmp: Path) -> dict:
    """invariant: the child's scratch and build roots sit inside the run's `tmp` from interpreter start."""
    pins: dict = {}
    for kind, pin_env in ((run_scratch.SCRATCH, run_scratch.SCRATCH_PIN_ENV), (run_scratch.BUILD, run_scratch.BUILD_PIN_ENV)):
        path = str(Path(tmp) / "child-scratch" / kind)
        pins[run_scratch.root_env_name(kind)] = path
        pins[pin_env] = path
    return pins


EXPORT_RUN_STALL_ENV = "COORDINATOR_EXPORT_RUN_STALL_S"


def export_run_stall_s() -> float:
    """The export run's no-output window: `COORDINATOR_EXPORT_RUN_STALL_S` when set to a positive number, else
    `PYTEST_STALL_S`. An unparsable or non-positive value falls back to the default."""
    raw = os.environ.get(EXPORT_RUN_STALL_ENV, "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    return value if value > 0 else float(PYTEST_STALL_S)


EXPORT_TIMEOUT_ENV = "COORDINATOR_EXPORT_TIMEOUT_S"
COLLECT_STARTUP_ENV = "COORDINATOR_COLLECT_STARTUP_S"
# Seconds of git work per exported path under load. Sized from the 1416-file export, whose git steps
# (ls-tree, update-index, checkout-index, add) ran ~60-80s of process time together on a loaded box: 0.05s * 1416 = 71s.
EXPORT_STEP_S_PER_PATH = 0.05


def _positive_env_float(name: str) -> float:
    """`name` parsed as a positive float; 0.0 when unset, unparsable or non-positive."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        return 0.0
    return value if 0 < value < float("inf") else 0.0


def export_step_timeout_s(n_paths: int = 0) -> float:
    """How long one export git step may take for `n_paths`: `TEST_TIMEOUT_S` times the load scale plus
    `EXPORT_STEP_S_PER_PATH` per path, never below `TEST_TIMEOUT_S`. The path term carries the budget where the
    load term is inert (Windows). `COORDINATOR_EXPORT_TIMEOUT_S` can only narrow it, never raise it."""
    computed = max(float(TEST_TIMEOUT_S), TEST_TIMEOUT_S * _load_scale() + EXPORT_STEP_S_PER_PATH * max(0, n_paths))
    override = _positive_env_float(EXPORT_TIMEOUT_ENV)
    return min(override, computed) if override else computed


def overlay_budget_s(n_dirty: int = 0) -> float:
    """The whole overlay build's wall (export, prepare, fill, extend, overlay, import check) for `n_dirty` dirty
    paths: `export_step_timeout_s(n_dirty)`, scaled by the path count and narrowable by `COORDINATOR_EXPORT_TIMEOUT_S`.
    It bounds only the pre-child phase; the test leg's clock starts at child spawn and never draws on it."""
    return export_step_timeout_s(n_dirty)


def dirty_path_count(root: Path) -> int:
    """Tracked-modified plus untracked-unignored paths under `root`; 0 when git cannot answer inside 30s."""
    total = 0
    for args in (["diff", "--name-only", "-z", "HEAD"], ["ls-files", "-z", "--others", "--exclude-standard"]):
        try:
            out = _run([_git_exe(), *args], root, 30)
        except (OSError, subprocess.SubprocessError):
            return 0
        if out.returncode == 0:
            total += sum(1 for name in (out.stdout or "").split("\0") if name)
    return total


def overlay_overran(exc: BaseException) -> bool:
    """True when `exc` is an export step that timed out inside the overlay build."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return not isinstance(exc, PytestStalled)
    return isinstance(exc, ExportError) and "timed out" in str(exc)


def budget_source(budget: Optional[float] = None) -> str:
    """Where the export step budget `budget` came from: `COORDINATOR_EXPORT_TIMEOUT_S` only when that env is set
    and its value is `budget`, else the computed formula."""
    override = _positive_env_float(EXPORT_TIMEOUT_ENV)
    if override and budget is not None and abs(budget - override) < 1e-9:
        return f"{EXPORT_TIMEOUT_ENV}={override:g} narrows the step budget"
    return "budget is TEST_TIMEOUT_S x load scale + per-path"


def _timeout_text(exc: subprocess.TimeoutExpired) -> str:
    """The budget `exc` expired at, as `<seconds>s`."""
    return f"{float(exc.timeout):g}s" if isinstance(exc.timeout, (int, float)) else "its budget"


def collect_startup_s() -> float:
    """The silence allowed before pytest's first byte: `COORDINATOR_COLLECT_STARTUP_S` when positive, else
    `PYTEST_STARTUP_S`."""
    return _positive_env_float(COLLECT_STARTUP_ENV) or float(PYTEST_STARTUP_S)


def argv_named_untracked(
    root: Path, argv: Sequence[str], owned: Collection[str] = (), run_id: str = "", foreign_out: Optional[dict] = None,
) -> list:
    """Repo-relative `.py` files `argv` names (node ids cut at `::`) that are files in the worktree and tracked
    nowhere: a test the run wrote that no declared or own-written set carries reaches the mirror only through
    the command that runs it. A tracked file is never named here (a peer's dirty tracked hunks stay at HEAD),
    nor a path outside `root` or under the sparse-excluded trees, nor, with `run_id`, an untracked file another
    run claims that this run never touched (`co_tenant_owner.foreign_untracked`; `foreign_out` receives it). In
    process: one index read, no spawn."""
    from coordinator_core.ops.dispatch_emit import test_reach
    from coordinator_core.ops.dispatch_emit.export_closure import _norm

    tracked = None
    out: dict = {}
    for token in argv:
        if not token or token.startswith("-"):
            continue
        rel = _norm(token.split("::", 1)[0], root)
        if not rel.endswith(".py") or rel.startswith(_SPARSE_EXCLUDE) or ".." in PurePosixPath(rel).parts:
            continue
        try:
            if PureWindowsPath(rel).drive or rel.startswith("/") or not (root / rel).is_file():
                continue
        except (OSError, ValueError):
            continue
        if tracked is None:
            tracked = test_reach._tracked(root)
        if rel not in tracked:
            out[rel] = None
    skip = None
    if run_id and out:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        found = co_tenant_owner.foreign_untracked(root, run_id, list(out), own=owned)
        for rel in found:
            out.pop(rel, None)
        if foreign_out is not None:
            foreign_out.update(found)

        def skip(rel: str) -> bool:
            return bool(co_tenant_owner.foreign_untracked(root, run_id, [rel], own=owned))

    if out and owned and tracked is not None:
        with _claim_scope():
            imports = _untracked_imports(root, list(out), tracked, owned, skip)
        for rel in imports:
            out[rel] = None
    return list(out)


def _claim_scope() -> ContextManager[None]:
    """A per-call read cache for the import walk's `foreign_untracked` probes: one claim index per walk, not one per candidate import. An already open scope is kept."""
    from coordinator_core.git import call_io_scope

    return nullcontext() if call_io_scope.scope_open() else call_io_scope.call_io_scope()


_UNTRACKED_IMPORT_CAP = 200


def _untracked_imports(
    root: Path, seeds: Sequence[str], tracked: Collection[str], owned: Collection[str], skip: Optional[Callable[[str], bool]] = None,
) -> list:
    """Repo `.py` files tracked nowhere that `seeds` import, transitively (each import resolved against the
    directories above its importer; capped at `_UNTRACKED_IMPORT_CAP`), limited to the `owned` paths: a module
    the run wrote beside its new test travels with the test, while a peer's untracked module stays out of the
    mirror. A tracked, unowned, unreadable or `skip`ped (a foreign untracked) import is skipped."""
    from coordinator_core.pyimports import collect_imports

    found: dict = {}
    todo = list(seeds)
    seen = set(todo)
    while todo and len(found) < _UNTRACKED_IMPORT_CAP:
        cur = todo.pop()
        try:
            tree = ast.parse((root / cur).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            continue
        records, _ = collect_imports(tree)
        parts = cur.split("/")[:-1]
        for rec in records:
            if rec.level:
                if rec.level - 1 > len(parts):
                    continue
                anchors = ["/".join(parts[: len(parts) - (rec.level - 1)])]
            else:
                anchors = ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]
            base = rec.module or ""
            mods = [base, *(f"{base}.{n}" if base else n for n in rec.names if n != "*")]
            for anchor in anchors:
                for mod in filter(None, mods):
                    segs = mod.split(".")
                    for i in range(1, len(segs) + 1):
                        stem = "/".join(([anchor] if anchor else []) + segs[:i])
                        for cand in (f"{stem}.py", f"{stem}/__init__.py"):
                            if cand in seen or cand in tracked or cand not in owned or cand.startswith(_SPARSE_EXCLUDE):
                                continue
                            if skip is not None and skip(cand):
                                continue
                            if (root / cand).is_file():
                                seen.add(cand)
                                found[cand] = None
                                todo.append(cand)
    return list(found)


class _AnyPath:
    """A collection every path belongs to."""

    def __contains__(self, _item: object) -> bool:
        return True


def _overlaid_untracked_imports(root: Path, run_id: str, paths: Sequence[str], owned: Collection[str]) -> list:
    """Untracked repo `.py` modules the overlaid `.py` `paths` import, transitively: an overlaid file brings the new
    module it imports or the mirror raises ModuleNotFoundError. A module another run claims
    (`co_tenant_owner.foreign_untracked`, unless `owned`) stays out. In process; `[]` when the index is unreadable."""
    from coordinator_core.ops.dispatch_emit import test_reach

    seeds = [p for p in paths if p.endswith(".py") and (root / p).is_file()]
    if not seeds:
        return []
    try:
        tracked = test_reach._tracked(root)
    except Exception:  # noqa: BLE001 -- an unreadable index carries nothing extra
        return []
    skip = None
    if run_id:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        def skip(rel: str) -> bool:
            return rel not in owned and bool(co_tenant_owner.foreign_untracked(root, run_id, [rel], own=owned))

    with _claim_scope():
        return _untracked_imports(root, seeds, tracked, _AnyPath(), skip)


def run_in_export(
    root: Path, run_id: str, paths: Sequence[str], argv: Sequence[str], overrides: Optional[Mapping[str, bytes]] = None,
    targeted_only: bool = False,
) -> subprocess.CompletedProcess:
    """Run `argv` in the clean export of `paths` plus the untracked test files `argv` names (cwd and PYTHONPATH
    the mirror) under the mirror lock; the lock is held across the command. `ExportError` when the export fails;
    `PytestStalled` (a `TimeoutExpired`) after `export_run_stall_s()` of silence. The result carries `full_fill`
    (True when the export was a full fill); `targeted_only` raises `NoTargetedClosure` rather than fill fully.

    Trap: no total wall. A flat cap halted every run whose test leg is legitimately longer (example-game-repo 2da5dc needs
    ~660s); the stall watchdog fails only a command that stops making progress."""
    owned = frozenset([*_own_write_set(root, run_id), *_printed_writes(root, run_id), *_chain_own_paths(root, run_id)])
    foreign: dict = {}
    named = [p for p in argv_named_untracked(root, argv, owned, run_id, foreign) if p not in paths]
    if foreign:
        print(f"[clean-export] excluded {', '.join(sorted(foreign))}: untracked, claimed by another run (foreign_untracked)", file=sys.stderr)
    paths = list(dict.fromkeys([*paths, *named]))
    paths = list(dict.fromkeys([*paths, *_overlaid_untracked_imports(root, run_id, paths, owned)]))
    if named and (extra := own_recorded_overrides(root, run_id, set(named))):
        overrides = {**extra, **(overrides or {})}
    with clean_export(root, run_id, paths, argv=argv, overrides=overrides) as dest:
        env = repo_gate_env.gate_env_for(_mirror_env(dict(os.environ), dest), root, str(argv[0]))
        ran = _run(list(argv), dest, None, env=env, stall_s=export_run_stall_s())
        if ran.returncode:
            ran = _with_incomplete_line(ran, dest, root)
        return ran


def _with_incomplete_line(ran: subprocess.CompletedProcess, dest: Path, root: Path) -> subprocess.CompletedProcess:
    """`ran` with an `overlay_incomplete: undeclared run input: <paths>` line on stderr when its output names a
    `FileNotFoundError` on an untracked live file the export lacks; `ran` unchanged otherwise or when the tracked set is unreadable."""
    try:
        from coordinator_core.ops.dispatch_emit import test_reach

        found = undeclared_run_inputs(f"{ran.stdout or ''}\n{ran.stderr or ''}", dest, root, test_reach._tracked(root))
    except Exception:  # noqa: BLE001 -- an unreadable index names nothing
        return ran
    if not found:
        return ran
    line = (
        f"{OVERLAY_INCOMPLETE}: undeclared run input: {', '.join(found)}; next action: declare the path(s) in the row's writes or track them\n"
    )
    return subprocess.CompletedProcess(ran.args, ran.returncode, ran.stdout, f"{ran.stderr or ''}{line}")


def _is_test_path(rel: str) -> bool:
    name = PurePosixPath(rel).name
    return name.startswith("test_") or name.endswith("_test.py")


def _foreign_untracked_among(root: Path, run_id: str, names: Sequence[str], own: Collection[str] = ()) -> dict:
    """`co_tenant_owner.foreign_untracked` over `names` for `run_id`; {} with no run id."""
    if not run_id:
        return {}
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    return co_tenant_owner.foreign_untracked(root, run_id, names, own=own)


def _with_importers(
    dest: Path, seeds: tuple, touched: Sequence[str], sha: Optional[str] = None,
    skip: Optional[Callable[[Sequence[str]], Collection[str]]] = None,
) -> tuple:
    """`seeds` plus the tracked test files that mention a touched module's name (one `git grep -l` in the
    mirror: over `sha`'s tree when given, so a scoped mirror's worktree never limits the scan, else over the
    worktree), capped at `IMPORTER_CAP`; returns `(set, note)`. A failed scan runs the seeds alone. `skip` names
    the hits to drop (foreign untracked files another run claims)."""
    stems = sorted(
        {
            PurePosixPath(p.replace("\\", "/")).stem for p in touched
            if p.endswith(".py") and not _is_test_path(p.replace("\\", "/"))
        } - {"__init__", "__main__", "conftest"}
    )
    if not stems:
        return seeds, ""
    argv = [
        _git_exe(), "grep", "-l", "-z", "-w", "-F", *(a for s in stems for a in ("-e", s)),
        *([sha] if sha else []), "--", ":(glob)**/test_*.py", ":(glob)**/*_test.py",
    ]
    found = _run(argv, dest, export_step_timeout_s())
    if found.returncode not in (0, 1):
        return seeds, "importer scan failed: ran the touched tests only"
    prefix = f"{sha}:" if sha else ""
    hits = (n[len(prefix):] if prefix and n.startswith(prefix) else n for n in found.stdout.split("\0") if n)
    extra = sorted(n for n in hits if n not in seeds)
    if skip is not None and extra:
        dropped = set(skip(extra))
        extra = [n for n in extra if n not in dropped]
    kept = extra[:IMPORTER_CAP]
    note = f"importer cap {IMPORTER_CAP}: {len(extra) - len(kept)} importing test file(s) not run" if len(extra) > len(kept) else ""
    return (*seeds, *kept), note


def _widen(root: Path, dest: Path, mroot: Path, sha: str, picks: Sequence[str]) -> None:
    """Add each picked importer test's own closure to a scoped mirror (`_extend`, at `sha`); a full mirror
    already holds it. `ExportError` when the mirror cannot be widened."""
    try:
        have = _mirror_closure(mroot)
        if have is None:
            return
        wanted: set = set()
        for pick in picks:
            found = _closure_for(root, (), [pick])
            wanted |= found if found is not None else {pick}
        _extend(dest, mroot, sha, have, wanted)
    except _MirrorStale as exc:
        raise ExportError(f"clean mirror could not take the importer tests: {exc}") from exc


def _base_failing(
    dest: Path, mroot: Path, root: Path, run_id: str, base_sha: str, ids: Sequence[str], leg: LegHook = _no_leg,
) -> frozenset:
    """The subset of `ids` that also fail with `base_sha`'s tree in the mirror. Any setup problem or timeout
    yields the empty set: an unmeasured base never excuses a red. The whole re-run is one `leg("base_rerun")`."""
    with leg("base_rerun") as extra:
        return _base_failing_body(dest, mroot, root, run_id, base_sha, ids, extra)


def collecting_paths(output: str) -> tuple:
    """The distinct paths of `output`'s `ERROR collecting <path>` sections, in order, as posix strings."""
    found = (n.strip().replace("\\", "/") for n in _COLLECTING_RE.findall(output.replace("\r\n", "\n")))
    return tuple(dict.fromkeys(found))


def outside_collection_paths(output: str, touched: Collection[str]) -> tuple:
    """The `ERROR collecting` paths of `output` that are not in `touched` (the run's write set and its seed files)."""
    have = {t.replace("\\", "/") for t in touched}
    return tuple(p for p in collecting_paths(output) if p not in have)


def _collection_failing_at_base(
    dest: Path, mroot: Path, root: Path, run_id: str, base_sha: str, paths: Sequence[str], extra,
) -> frozenset:
    """The subset of `paths` that still fail to collect with `base_sha`'s tree in the mirror. Any setup problem or
    timeout yields the empty set: an unmeasured base never excuses a collection error."""
    run_holder = None
    try:
        try:
            _note(extra, files_written=_advance(dest, mroot, base_sha, _mirror_closure(mroot)))
        except _MirrorStale:
            return frozenset()
        run_holder, basetemp, tmp = _claim_run_dirs(root, f"{run_id}-base")
        ran = _run(
            _pytest_argv(root, dest, basetemp, paths), dest, None, stall_s=PYTEST_STALL_S,
            env=_pytest_env(tmp, dest, paths, root=root),
        )
    except (OSError, subprocess.SubprocessError, repo_gate_env.RepoGateEnvRefused):
        return frozenset()
    finally:
        if run_holder is not None:
            _finish_holder(run_holder, root, f"{run_id}-base", "collection_base")
    return frozenset(collecting_paths(ran.stdout + ran.stderr)) & frozenset(paths)


def _head_apart_from(root: Path, head: str, sha: str) -> bool:
    """True when `head` is not the candidate `sha` and does not carry it as an ancestor: only then can a red at
    `head` be foreign to the candidate. A failed ancestry probe counts as carried."""
    if head == sha:
        return False
    return run_git(["merge-base", "--is-ancestor", sha, head], cwd=str(root)).returncode == 1


RUN_HOLDER_KIND = "overlay-run"
#: `cause` of a verdict whose pytest never started because the run's claim parent was missing or another process's.
CLAIM_LOST_CAUSE = "claim_lost"


class ClaimLost(Exception):
    """The run's claim parent (or its basetemp / tmp) is missing or carries another process's holder mark."""


def _repo_segment(root: Path) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", Path(root).resolve().name) or "repo"


def _identity_record(root: Path, run_id: str = "", site: str = "") -> Callable[[dict], None]:
    """The `record` callback of every overlay claim, finish and sweep: a bounded `overlay-run.identity.jsonl` beside the
    claim kind dir, each line one actor (pid + start token), action, path and UTC time, plus the run id and call site
    when given, so a lost claim names its deleter."""
    kind_dir = run_scratch.kind_dir_for(_repo_segment(root), RUN_HOLDER_KIND)
    write = run_scratch.identity_recorder(kind_dir.parent / f"{RUN_HOLDER_KIND}.identity.jsonl")
    extra = {k: v for k, v in (("runId", run_id), ("site", site)) if v}
    return lambda rec: write({**rec, **extra})


_HOLDER_FIELDS = ("pid", "procStart", "procStartScheme")


def _record_holder_mark(root: Path, holder: Path, run_id: str, site: str) -> dict:
    """Record the holder's mark as it stands immediately before a pytest spawn and return it as
    ``{pid, procStart, procStartScheme}`` (a field the mark lacks is None); the log line carries run id and call site."""
    mark = run_scratch.read_mark(holder) or {}
    recorded = {field_name: mark.get(field_name) for field_name in _HOLDER_FIELDS}
    _identity_record(root, run_id, site)(
        {
            **run_scratch.identity("spawn_mark", holder, run_id=run_id, site=site),
            "holder_pid": recorded["pid"], "holder_start": recorded["procStart"], "holder_scheme": recorded["procStartScheme"],
        },
    )
    return recorded


def _post_exit_gap(holder: Path, recorded: Mapping[str, object]) -> str:
    """"" when `holder` still carries exactly the `recorded` mark; else the absent holder or the first differing field,
    named. Read-only: never recreates anything."""
    if not holder.is_dir():
        return f"claim parent missing: {holder}"
    mark = run_scratch.read_mark(holder)
    if mark is None:
        return f"claim parent carries no holder mark: {holder}"
    for field_name in _HOLDER_FIELDS:
        if mark.get(field_name) != recorded.get(field_name):
            return (
                f"claim parent {holder} is held by pid {mark.get('pid')} ({field_name} {mark.get(field_name)!r}), "
                f"not the spawn-recorded pid {recorded.get('pid')} ({field_name} {recorded.get(field_name)!r})"
            )
    return ""


def _claim_gap(holder: Path, basetemp: Path, tmp: Path) -> str:
    """"" when `holder` is this process's claim (mark pid and start token) and `basetemp` and `tmp` exist; else the
    first missing or foreign path, named. Never recreates anything."""
    if not holder.is_dir():
        return f"claim parent missing: {holder}"
    mark = run_scratch.read_mark(holder)
    if mark is None:
        return f"claim parent carries no holder mark: {holder}"
    me = os.getpid()
    recorded, now = mark.get("procStart"), run_scratch.proc_start(me)
    if mark.get("pid") != me or (recorded and now and recorded != now):
        return f"claim parent {holder} is held by pid {mark.get('pid')} (start {recorded}), not this process {me}"
    for directory in (basetemp, tmp):
        if not directory.is_dir():
            return f"claim directory missing: {directory}"
    return ""


def _require_claim(holder: Path, basetemp: Path, tmp: Path) -> None:
    """Raise `ClaimLost` naming the path when `_claim_gap` finds the claim lost: the pytest run is not launched."""
    gap = _claim_gap(holder, basetemp, tmp)
    if gap:
        raise ClaimLost(gap)


def _finish_holder(holder: Path, root: Path, run_id: str = "", site: str = "") -> None:
    """End this process's claim; a holder another process's mark owns is left alone."""
    mark = run_scratch.read_mark(holder)
    record = _identity_record(root, run_id, site)
    if mark is not None and mark.get("pid") != os.getpid():
        record({**run_scratch.identity("finish_refused", holder), "holder_pid": mark.get("pid")})
        return
    run_scratch.finish(holder, record=record)


_INFRA_ERROR_RE = re.compile(
    r"^.*(?:\[WinError \d+\]|\b(?:OSError|FileNotFoundError|PermissionError|NotADirectoryError)\b|INTERNALERROR).*$", re.MULTILINE,
)


def _infra_error_line(output: str) -> str:
    """The first OS-level or INTERNALERROR line of a pytest output, bounded; `""` when none."""
    found = _INFRA_ERROR_RE.search(output)
    return found.group(0).strip()[:300] if found else ""


def _relocate_holder(holder: Path, root: Path, run_id: str = "") -> Path:
    """trap: pytest refuses a `--basetemp` inside the target repo; the in-tree claim is deleted and re-homed with its owner mark."""
    kind_dir = scoped_pytest.per_run_root(root) / RUN_HOLDER_KIND
    kind_dir.mkdir(parents=True, exist_ok=True)
    run_scratch.sweep_kind(
        kind_dir, run_scratch.KEEP_DEFAULT, run_scratch.CLAIM_SWEEP_CAP, record=_identity_record(root, run_id, "relocate_holder"),
    )
    moved = kind_dir / holder.name
    moved.mkdir(exist_ok=True)
    mark = holder / run_scratch.MARK_FILE
    if mark.is_file():
        shutil.copy2(mark, moved / run_scratch.MARK_FILE)
    run_scratch.finish(holder, record=_identity_record(root, run_id, "relocate_holder"))
    return moved


def _claim_run_dirs(root: Path, slug: str) -> tuple:
    """(holder, basetemp, tmp), created: the holder is a run_scratch scratch claim of this process."""
    holder = run_scratch.claim(
        _repo_segment(root), RUN_HOLDER_KIND, re.sub(r"[^A-Za-z0-9_.-]", "-", slug) or "run", record=_identity_record(root, slug, "claim_run_dirs"),
    )
    if scoped_pytest.inside_repo(holder, root):
        holder = _relocate_holder(holder, root, slug)
    basetemp, tmp = holder / "bt", holder / "tmp"
    basetemp.mkdir()
    tmp.mkdir()
    return holder, basetemp, tmp


def _ensure_run_dirs(holder: Path) -> None:
    """Recreate this run's vanished holder (marked as this process's claim) and its `bt` / `tmp`; an existing
    holder keeps its mark, so a peer-marked holder still fails `_claim_gap`."""
    run_scratch.ensure_claim(holder)
    (holder / "bt").mkdir(exist_ok=True)
    (holder / "tmp").mkdir(exist_ok=True)


def _base_failing_body(
    dest: Path, mroot: Path, root: Path, run_id: str, base_sha: str, ids: Sequence[str], extra,
) -> frozenset:
    run_holder = None
    try:
        try:
            _note(extra, files_written=_advance(dest, mroot, base_sha, _mirror_closure(mroot)))
        except _MirrorStale:
            return frozenset()
        run_holder, basetemp, tmp = _claim_run_dirs(root, f"{run_id}-base")
        _ensure_run_dirs(run_holder)
        ran = _run(
            _pytest_argv(root, dest, basetemp, ids), dest, None, stall_s=PYTEST_STALL_S,
            env=_pytest_env(tmp, dest, ids, root=root),
        )
    except (OSError, subprocess.SubprocessError, repo_gate_env.RepoGateEnvRefused):
        return frozenset()
    finally:
        if run_holder is not None:
            _finish_holder(run_holder, root, f"{run_id}-base", "base_failing_body")
    text = ran.stdout + ran.stderr
    if not completed_a_test(text):
        return frozenset()
    return frozenset(failing_ids(text)) & frozenset(ids)


def _run_pytest_retrying(argv: list, dest: Path, env: dict) -> subprocess.CompletedProcess:
    """Run a watched pytest; a stall is inconclusive, not a verdict, so it is re-run exactly once under
    `stall_retry_window()`. A second stall raises `PytestStalled` naming both attempts."""
    try:
        return _run(argv, dest, None, env=env, stall_s=PYTEST_STALL_S)
    except PytestStalled as first:
        try:
            return _run(argv, dest, None, env=env, stall_s=stall_retry_window())
        except PytestStalled as second:
            raise second.after(first) from None


TIER_EXCLUDED = ("cadence", "complete", "pending_fix", "designed_red")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)


def _marker_name(line: str) -> str:
    """The marker name of a registration line: the text before ':', cut at any '(' or whitespace."""
    head = line.split(":", 1)[0].strip()
    return re.split(r"[\s(]", head, maxsplit=1)[0] if head else ""


def _markers_from_value(value: object) -> set:
    """Marker names of a `markers` config value: a list of lines or a newline-separated string."""
    lines = value if isinstance(value, (list, tuple)) else str(value).splitlines()
    return {n for n in (_marker_name(str(line)) for line in lines) if n}


@functools.lru_cache(maxsize=64)
def _registered_markers_at(resolved: str, stamp: tuple = ()) -> frozenset:
    import configparser
    import tomllib

    root = Path(resolved)
    names: set = set()
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        names |= _markers_from_value(data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("markers", ()))
    except (OSError, ValueError, AttributeError):
        pass
    for name, section in (("pytest.ini", "pytest"), ("setup.cfg", "tool:pytest"), ("tox.ini", "pytest")):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string((root / name).read_text(encoding="utf-8"))
            names |= _markers_from_value(parser.get(section, "markers", fallback=""))
        except (OSError, ValueError, configparser.Error):
            continue
    try:
        tree = ast.parse((root / "conftest.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return frozenset(names)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "addinivalue_line"
            and len(node.args) >= 2 and isinstance(node.args[0], ast.Constant) and node.args[0].value == "markers"
            and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
        ):
            name = _marker_name(node.args[1].value)
            if name:
                names.add(name)
    return frozenset(names)


def registered_markers(root: Path) -> frozenset:
    """Marker names `root` registers: pyproject `[tool.pytest.ini_options].markers`, pytest.ini / setup.cfg /
    tox.ini `markers`, and root conftest.py `addinivalue_line("markers", "<literal>")`. An unreadable or malformed
    config contributes no names. Memoised per resolved root and config-file mtimes."""
    resolved = Path(root).resolve()
    stamp = []
    for name in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "conftest.py"):
        try:
            stamp.append((resolved / name).stat().st_mtime_ns)
        except OSError:
            stamp.append(None)
    return _registered_markers_at(str(resolved), tuple(stamp))


def tier_marker_expr(root: Optional[Path] = None) -> str:
    """The `-m` expression of a land's verify: the tiers a land never gates on (`TIER_EXCLUDED`) are deselected.
    With `root`, only the tiers that repo registers are named ("" when none): a strict-markers repo exits 4 on an
    unknown marker before collecting a test. Without `root`, all four."""
    registered = TIER_EXCLUDED if root is None else registered_markers(root)
    return " and ".join(f"not {m}" for m in TIER_EXCLUDED if m in registered)


def _xdist_known_present(py: str) -> bool:
    """True only when `py` is this engine's own interpreter (or its console sibling) and xdist is importable here;
    a pinned gate interpreter's xdist is not probed, and `-n` to one without it is a pytest usage error (exit 4)."""
    from coordinator_core.pyresolve import _console_sibling

    return py in {sys.executable, _console_sibling(sys.executable)} and importlib.util.find_spec("xdist") is not None


def _literal_names(path: Path, names: Collection[str]) -> dict:
    """`{name: list of str}` of module-level literal assignments to `names` in the python file `path`, read by
    `ast` (never imported); {} when the file is absent or does not parse."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return {}
    out: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in names:
                try:
                    value = ast.literal_eval(node.value)
                except ValueError:
                    continue
                if isinstance(value, (list, tuple)):
                    out[node.targets[0].id] = [v for v in value if isinstance(v, str)]
    return out


def _repo_testpaths(root: Path) -> list:
    """The `testpaths` of the first pytest config at `root` that declares them (`pytest.ini`, `pyproject.toml`
    `[tool.pytest.ini_options]`, `tox.ini`, `setup.cfg`), as repo-relative posix prefixes; [] when none does."""
    import configparser

    for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
        cfg = root / name
        if not cfg.is_file():
            continue
        try:
            if name == "pyproject.toml":
                import tomllib

                raw = tomllib.loads(cfg.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths")
            else:
                parser = configparser.ConfigParser(interpolation=None)
                parser.read(cfg, encoding="utf-8")
                section = {"tox.ini": "pytest", "setup.cfg": "tool:pytest"}.get(name, "pytest")
                raw = parser.get(section, "testpaths", fallback=None)
        except (OSError, ValueError, configparser.Error):
            continue
        if isinstance(raw, str):
            raw = raw.split()
        if isinstance(raw, list) and raw:
            return [PurePosixPath(str(p).replace("\\", "/")).as_posix().strip("/") for p in raw if str(p).strip("./ ")]
    return []


def _declares_pytest_config(directory: Path) -> bool:
    """True when `directory` holds a pytest config of its own: `pytest.ini`, or `pyproject.toml` with
    `[tool.pytest.ini_options]`, `tox.ini` with `[pytest]`, `setup.cfg` with `[tool:pytest]`."""
    import configparser

    if (directory / "pytest.ini").is_file():
        return True
    pyproject = directory / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib

            if "ini_options" in tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {}):
                return True
        except (OSError, ValueError):
            pass
    for name, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        cfg = directory / name
        if cfg.is_file():
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read(cfg, encoding="utf-8")
            except (OSError, configparser.Error):
                continue
            if parser.has_section(section):
                return True
    return False


def config_excluded_seeds(root: Path, seeds: Sequence[str]) -> tuple:
    """`(kept, excluded)` split of `seeds` by the target repo's own collection config: a seed outside the root
    `testpaths` (unless it lies under a nested directory with a pytest config or a `conftest.py` of its own, whose root the
    root `testpaths` do not govern), or matched by a `collect_ignore` / `collect_ignore_glob` of the conftest in any directory from the
    repo root down to the seed, is excluded. pytest bypasses both for an explicit path argument, so an excluded
    path never reaches argv. Config is read from the worktree at `root`; a repo with no such config keeps every seed."""
    import fnmatch

    testpaths = _repo_testpaths(root)
    conftests: dict = {}

    def ignores(directory: Path) -> tuple:
        if directory not in conftests:
            found = _literal_names(directory / "conftest.py", ("collect_ignore", "collect_ignore_glob"))
            conftests[directory] = (found.get("collect_ignore", []), found.get("collect_ignore_glob", []))
        return conftests[directory]

    kept: list = []
    excluded: list = []
    for seed in seeds:
        rel = PurePosixPath(seed.split("::", 1)[0].replace("\\", "/")).as_posix().lstrip("/")
        parts = PurePosixPath(rel).parts
        drop = bool(testpaths) and not any(rel == t or rel.startswith(t + "/") for t in testpaths if t not in ("", "."))
        if testpaths and "." in testpaths:
            drop = False
        if drop and any(
            _declares_pytest_config(d) or (d / "conftest.py").is_file()
            for d in (root.joinpath(*parts[:depth]) for depth in range(1, len(parts)))
        ):
            drop = False
        for depth in range(len(parts)):
            if drop:
                break
            directory = root.joinpath(*parts[:depth])
            sub = "/".join(parts[depth:])
            plain, globs = ignores(directory)
            for pat in plain:
                target = PurePosixPath(pat.replace("\\", "/")).as_posix().rstrip("/")
                if sub == target or sub.startswith(target + "/"):
                    drop = True
            for pat in globs:
                full = (directory / pat).as_posix()
                if fnmatch.fnmatchcase((root / rel).as_posix(), full) or fnmatch.fnmatchcase(sub, pat):
                    drop = True
        (excluded if drop else kept).append(seed)
    return kept, excluded


def _pytest_argv(root: Path, dest: Path, basetemp: Path, targets: Sequence[str], marker: Optional[str] = None) -> list:
    """`--rootdir` is the symlink-resolved mirror: pytest roots node ids at the realpath of each test file, so a
    rootdir behind a symlink (macOS /var -> /private/var) loses the prefix match and every id becomes a file-less
    `../../..::name`. Every flag precedes `--rootdir`; the targets follow `--basetemp`. `marker` replaces the tier
    `-m` expression (the empty string selects every marker). Never a worker count above 0: when xdist is importable
    `-n 0` overrides a consumer addopts `-n`; `-p no:xdist` would make that addopts an unrecognized argument."""
    py = _gate_python(root)
    from coordinator_core.bash_guards._test_run_admission import scoped_leg_argv

    expr = tier_marker_expr(root) if marker is None else marker
    return scoped_leg_argv(py, [
        "-q", "-p", "no:cacheprovider", *(["-m", expr] if marker is not None or expr else []),
        *(["-n", "0"] if _xdist_known_present(py) else []), "--rootdir", str(dest.resolve()),
        "--basetemp", str(basetemp), *targets,
    ])


def _test_spans(source: str) -> Optional[list]:
    """`(node id suffix, first line, last line)` of each module-level `test_*` function and each `test_*` method
    of a module-level `Test*` class (decorators included); None when `source` does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    def span(node) -> tuple:
        return min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.end_lineno

    spans: list = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            spans.append((node.name, *span(node)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            spans.extend(
                (f"{node.name}::{sub.name}", *span(sub)) for sub in node.body
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test")
            )
    return spans


def _changed_test_ids(rel: str, source: str, hunks: Sequence[tuple]) -> Optional[list]:
    """The node ids of `rel`'s tests whose lines `hunks` (new-side `(start, count)`) changed. None, meaning run
    the whole file, when a hunk is a pure deletion or changes a code line outside every test (a fixture, helper,
    import or class body), or when the source does not parse. Blank and comment lines outside a test are inert."""
    spans = _test_spans(source)
    if spans is None or not hunks:
        return None
    lines = source.splitlines()
    chosen: dict = {}
    for start, count in hunks:
        if count == 0:
            return None
        for ln in range(start, start + count):
            hit = next((s for s in spans if s[1] <= ln <= s[2]), None)
            if hit is not None:
                chosen[hit[0]] = None
            elif ln <= len(lines) and lines[ln - 1].strip() and not lines[ln - 1].lstrip().startswith("#"):
                return None
    return [f"{rel}::{name}" for name, _a, _b in spans if name in chosen]


def narrow_touched_tests(root: Path, dest: Path, base: Optional[str], post: str, targets: Sequence[str], touched: Sequence[str]) -> tuple:
    """`targets` with each touched test file replaced by the node ids of the tests the `base`..`post` diff changed
    (one `git diff -U0` for all of them). A file whose diff is unknown or reaches code outside a test, and every
    target not touched, stays whole; an unavailable base or failed diff narrows nothing."""
    rels = {t.replace("\\", "/") for t in touched}
    files = [t for t in dict.fromkeys(targets) if t in rels and _is_test_path(t) and t.endswith(".py")]
    if not files or not base or base == post:
        return tuple(targets)
    out = _run([_git_exe(), "diff", "-U0", "--no-color", "--no-ext-diff", base, post, "--", *files], root, export_step_timeout_s(len(files)))
    if out.returncode != 0:
        return tuple(targets)
    per_file: dict = {}
    for chunk in re.split(r"(?m)^diff --git ", out.stdout)[1:]:
        name = _DIFF_FILE_RE.search(chunk)
        if name:
            per_file[name.group(1)] = [(int(a), int(b) if b else 1) for a, b in _HUNK_RE.findall(chunk)]
    narrowed: dict = {}
    for rel in files:
        try:
            source = (dest / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        ids = _changed_test_ids(rel, source, per_file.get(rel, ()))
        if ids:
            narrowed[rel] = ids
    return tuple(dict.fromkeys(i for t in targets for i in narrowed.get(t, (t,))))


def tier_deselected_only(proc: subprocess.CompletedProcess) -> bool:
    """True when pytest exited 5 because the tier markers deselected every test it collected."""
    return proc.returncode == 5 and "deselected" in proc.stdout + proc.stderr


def _rerun_tier_deselected(
    root: Path, dest: Path, basetemp: Path, targets: Sequence[str], env: dict, proc: subprocess.CompletedProcess,
    marker: Optional[str] = None,
) -> tuple:
    """`(proc, argv)`: `proc` unchanged (argv None) unless every collected test was marker-deselected, else the
    same `targets` re-run once with `marker` (the empty string, selecting every marker, when None) in place of
    the tier expression, the re-run's own outcome prefixed with the tier note."""
    if not tier_deselected_only(proc):
        return proc, None
    argv = _pytest_argv(root, dest, basetemp, targets, "" if marker is None else marker)
    again = _run_pytest_retrying(argv, dest, env)
    note = f"every collected test is in an excluded tier ({', '.join(m for m in TIER_EXCLUDED if m in registered_markers(root))}); re-ran with -m {marker or 'none'!r}:\n"
    return subprocess.CompletedProcess(again.args, again.returncode, note + again.stdout, again.stderr), argv


def _tier_empty_as_green(proc: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    """`proc` as a clean exit when `tier_deselected_only`: a land touching only slow-tier tests has nothing a
    land verify may gate on, and its detail says so."""
    if not tier_deselected_only(proc):
        return proc
    names = TIER_EXCLUDED
    args = proc.args
    if isinstance(args, (list, tuple)) and "-m" in args and args.index("-m") + 1 < len(args):
        named = tuple(m for m in TIER_EXCLUDED if f"not {m}" in str(args[args.index("-m") + 1]).split(" and "))
        names = named or names
    return subprocess.CompletedProcess(
        proc.args, 0, f"every collected test is in an excluded tier ({', '.join(names)}): {proc.stdout.strip()[-200:]}\n", proc.stderr,
    )


def _settle_empty_collection(
    root: Path, dest: Path, basetemp: Path, run_seeds: Sequence[str], seeds: Sequence[str], env: dict, proc: subprocess.CompletedProcess,
) -> subprocess.CompletedProcess:
    """`proc` unchanged unless it is an exit 5 whose output names no deselection: the run is
    repeated over the whole `seeds` instead of the narrowed `run_seeds`. An exit 5 that survives returns with
    `_EMPTY_CAUSE` appended to its output."""
    if proc.returncode != _PYTEST_NO_TESTS or "deselected" in proc.stdout + proc.stderr:
        return proc
    if tuple(run_seeds) != tuple(seeds):
        proc = _run_pytest_retrying(_pytest_argv(root, dest, basetemp, seeds), dest, env)
        if proc.returncode != _PYTEST_NO_TESTS or "deselected" in proc.stdout + proc.stderr:
            return proc
    return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout + _EMPTY_CAUSE, proc.stderr)


def _unclaimed_dirty_test_seeds(root: Path, run_id: str, seeds: Sequence[str], touched: Sequence[str] = ()) -> tuple:
    """The `seeds` whose file is a test path, is a tracked file differing in the live worktree from HEAD (an
    untracked new test file is not seen), and is neither in the run's own write set nor in `touched`: a peer's
    uncommitted test bytes, which only a mirror at the candidate blob may run. `()` when the status is unreadable."""

    def _file(seed: str) -> str:
        return seed.split("::", 1)[0].replace("\\", "/")

    files = {_file(s) for s in seeds if _is_test_path(_file(s))}
    if not files:
        return ()
    try:
        found = _run([_git_exe(), "diff", "--name-only", "-z", "HEAD", "--", *sorted(files)], root, export_step_timeout_s())
    except (OSError, subprocess.SubprocessError):
        return ()
    if found.returncode != 0:
        return ()
    dirty = {n for n in found.stdout.split("\0") if n}
    own = {*_own_write_set(root, run_id), *_printed_writes(root, run_id), *_chain_own_paths(root, run_id), *touched}
    return tuple(s for s in seeds if _file(s) in dirty - own)


def _real_tree_verdict(
    root: Path, run_id: str, seeds: Sequence[str], marker: Optional[str], source: str, launched: Sequence[str],
) -> Optional[OverlayVerdict]:
    """The verdict of `seeds` run in the live worktree `root`, for an overlay that ran zero tests because it
    could not import `source`, a peer's uncommitted module (never carried into the mirror or the commit). Reds
    are classified by `retest_targeted.classify_real_tree_reds`: green when none, "red" naming the run's own
    reds, "pre_existing" (the landing's non-blocking token) when every red is attributed to a peer: a foreign
    verdict by attribution, not measured at base, and its detail says so. `None` when the real tree ran no
    test either (a genuine infra failure keeps the overlay's own verdict) or could not be launched."""
    from coordinator_core.ops.dispatch_emit import retest_targeted

    run_holder, basetemp, tmp = _claim_run_dirs(root, run_id)
    try:
        argv = _pytest_argv(root, root, basetemp, seeds, marker)
        _ensure_run_dirs(run_holder)
        ran = _run_pytest_retrying(argv, root, _pytest_env(tmp, root, seeds, root=root))
        text = ran.stdout + ran.stderr
        if not completed_a_test(text):
            return None
        log = tmp / "real-tree.log"
        log.write_text(text, encoding="utf-8", errors="replace", newline="\n")
        own, foreign = retest_targeted.classify_real_tree_reds(
            log, root, sorted({*_own_write_set(root, run_id), *_printed_writes(root, run_id)}),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        _finish_holder(run_holder, root, run_id, "real_tree_verdict")
    argv_all = (*launched, shlex.join(argv))
    lead = f"real-tree run: the overlay could not import {source} (a peer's uncommitted hunk)"
    tail = text.strip()[-_OUTPUT_TAIL:]
    if ran.returncode == 0 or hygiene_only_exit(ran.returncode, text):
        return OverlayVerdict("green", f"{lead}; every selected test passed in the real tree: {tail}", tuple(seeds), argv=argv_all)
    if own or not foreign:
        return OverlayVerdict(
            "red", f"{lead}; own red(s): {', '.join(own) or 'pytest exit ' + str(ran.returncode)}; foreign red(s): "
            f"{', '.join(foreign) or 'none'}: {tail}", tuple(seeds), failing=tuple(own), argv=argv_all,
        )
    return OverlayVerdict(
        "pre_existing", f"{lead}; foreign: every red is attributed to a peer's dirt, none names the run's writes, "
        f"and none was measured at base: {', '.join(foreign)}: {tail}", tuple(seeds),
        failing=tuple(foreign), argv=argv_all,
    )


def verify(
    root: Path, run_id: str, candidate_sha: str, seeds: Sequence[str], base_sha: Optional[str] = None,
    leg: LegHook = _no_leg, touched: Sequence[str] = (), marker: Optional[str] = None,
) -> OverlayVerdict:
    """`_verify_seeds` over the seeds that are not untracked files another run claims and this run never touched
    (`co_tenant_owner.foreign_untracked`); the excluded paths ride on the verdict as `foreign_untracked` (live
    owner) and `foreign_untracked_parked` (parked, halted or abandoned owner). A seed set that is all foreign is
    "inconclusive" with `cause` `CAUSE_EMPTY_ARGV`: no pytest argv is launched."""
    seeds = tuple(seeds)
    found: dict = {}
    if seeds and run_id:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        found = co_tenant_owner.foreign_untracked(root, run_id, seeds, own=touched)
    withheld: set = set()
    if seeds and run_id:
        withheld = _foreign_withheld_only(
            root, run_id, [s.split("::", 1)[0] for s in seeds if s.split("::", 1)[0].replace("\\", "/") not in found], own=touched,
        )
    kept = tuple(
        s for s in seeds
        if (path := s.split("::", 1)[0].replace("\\", "/")) not in found and path not in withheld
    )
    fields = co_tenant_owner.receipt_fields(found) if found else {}
    named = {
        "foreign_untracked": tuple(fields.get("foreign_untracked", ())),
        "foreign_untracked_parked": tuple(fields.get("foreign_untracked_parked", ())),
    }
    if seeds and not kept:
        return OverlayVerdict(
            "inconclusive",
            f"every seed is another run's: untracked file(s) it claims or halted withheld hunks "
            f"({', '.join(sorted({*found, *withheld}))}); no pytest argv was launched",
            seeds, cause=CAUSE_EMPTY_ARGV, **named,
        )
    outcome = _verify_seeds(root, run_id, candidate_sha, kept, base_sha, leg, touched, marker)
    return replace(outcome, **named) if found else outcome


def _verify_seeds(
    root: Path, run_id: str, candidate_sha: str, seeds: Sequence[str], base_sha: Optional[str] = None,
    leg: LegHook = _no_leg, touched: Sequence[str] = (), marker: Optional[str] = None,
) -> OverlayVerdict:
    """Advance `root`'s persistent mirror to `candidate_sha`, run pytest over `seeds` there with `coordinator_core`
    resolved from the mirror (pytest runs the scoped files in sequence in one process, no workers, no grant), then a second pytest over the test files that mention a `touched` module (the
    importer shard), and hold the mirror lock across pytest and the base re-run. Each pytest run has no total
    wall: it continues while its output advances and ends after `PYTEST_STALL_S` of silence, then is re-run
    once under `stall_retry_window()`. An importer shard that stalls twice or does not complete is a note on the
    seeds' verdict; a seeds that stall twice are "inconclusive" with `timed_out` and a detail naming both
    attempts and the last progress point. A red whose
    every failing node id (both shards) also fails at `base_sha` (re-run in the same mirror, those ids only) or,
    for the ids the base does not cover, at the repo's current HEAD (a second re-run, skipped when HEAD is the
    candidate, carries it, or is the base; an unmeasured HEAD excuses nothing) is "pre_existing": the run did
    not cause it. A test file that fails to collect is red. Never raises: a setup
    failure, a busy mirror, a timeout or a run that collected nothing is "inconclusive". `leg(name)` is a
    context-manager factory entered around the "clone" (cold mirror only), "checkout", "pytest" and
    "base_rerun" and "head_rerun" legs and may yield a dict to receive `files_written` (see `overlay_verify_measure`); the
    default is a no-op."""
    seeds = tuple(seeds)
    if not seeds:
        return OverlayVerdict("inconclusive", "the landing set has no test seeds", seeds)
    seeds, config_excluded = (tuple(part) for part in config_excluded_seeds(root, seeds))
    if not seeds:
        return OverlayVerdict(
            "inconclusive",
            f"every seed is excluded by the repo's testpaths or collect_ignore: {', '.join(config_excluded)}; no pytest argv was launched",
            config_excluded, cause=CAUSE_EMPTY_ARGV,
        )
    pin = resolve_test_runner_python(root)
    if pin.command and pin.defect is not None:
        return OverlayVerdict(
            ENV_DEFECT, f"interpreter defect: the repo pins `{SOURCE_KEY}: {pin.command}` (from {pin.source}) but {pin.defect}", seeds,
        )
    if is_foreign(root) and not pin.command:
        return OverlayVerdict(ENV_DEFECT, str(InterpreterPinDefect(root, pin)), seeds)
    run_dirs: list = []
    launched: list = []
    in_seeds = False
    foreign_src = ""
    lost = ""
    seeds_gap = ""
    shard_gap = ""
    try:
        with _mirror_lock(root, f"clean-overlay {run_id}") as mroot:
            sha = _commit_sha(root, candidate_sha)
            own_new = own_untracked_writes(root, run_id, sha) if run_id else []
            own_dirty, own_over = own_dirty_tracked_writes(root, run_id, sha) if run_id else ([], {})
            own_overlay = [*own_new, *own_dirty]
            dest = _prepare_guarded(
                root, mroot, sha, leg, own_overlay, _closure_for(root, [*touched, *own_overlay], seeds), own_over,
                run_id=run_id,
            )
            gone = own_paths_missing(root, dest, run_id)
            if gone:
                return OverlayVerdict(
                    "inconclusive", f"{CAUSE_OWN_DELTA_MISSING}: {', '.join(gone)}", seeds, argv=tuple(launched),
                    cause=CAUSE_OWN_DELTA_MISSING,
                )
            picked, scan_note = _with_importers(
                dest, seeds, touched, sha,
                skip=lambda names: {
                    *_foreign_untracked_among(root, run_id, names, touched),
                    *(_foreign_withheld_only(root, run_id, names, own=touched) if run_id else ()),
                },
            )
            extras = picked[len(seeds):]
            if extras:
                _widen(root, dest, mroot, sha, extras)
            run_seeds = narrow_touched_tests(root, dest, base_sha, sha, seeds, touched)
            run_holder, basetemp, tmp = _claim_run_dirs(root, run_id)
            run_dirs.append(run_holder)
            env = _pytest_env(tmp, dest, [*run_seeds, *extras], root=root)
            shard_note = ""
            shard: Optional[subprocess.CompletedProcess] = None
            with leg("pytest"):
                in_seeds = True
                _ensure_run_dirs(run_holder)
                _require_claim(run_holder, basetemp, tmp)
                seeds_mark = _record_holder_mark(root, run_holder, run_id, "seeds_spawn")
                seeds_argv = _pytest_argv(root, dest, basetemp, run_seeds)
                launched.append(shlex.join(seeds_argv))
                ran = _run_pytest_retrying(seeds_argv, dest, env)
                seeds_gap = _post_exit_gap(run_holder, seeds_mark)
                _ensure_run_dirs(run_holder)
                ran = _settle_empty_collection(root, dest, basetemp, run_seeds, seeds, env, ran)
                in_seeds = False
                _ensure_run_dirs(run_holder)
                ran, again = _rerun_tier_deselected(root, dest, basetemp, run_seeds, env, ran, marker)
                if again:
                    launched.append(shlex.join(again))
                seeds_gap = seeds_gap or _post_exit_gap(run_holder, seeds_mark)
                if extras and not seeds_gap:
                    shard_note = f"importer shard timed out: {len(extras)} file(s) unverified"
                    try:
                        _ensure_run_dirs(run_holder)
                        _require_claim(run_holder, basetemp, tmp)
                        shard_mark = _record_holder_mark(root, run_holder, run_id, "shard_spawn")
                        shard_argv = _pytest_argv(root, dest, basetemp, extras)
                        launched.append(shlex.join(shard_argv))
                        shard_ran = _run_pytest_retrying(shard_argv, dest, env)
                        shard_gap = _post_exit_gap(run_holder, shard_mark)
                        _ensure_run_dirs(run_holder)
                        shard, again = _rerun_tier_deselected(root, dest, basetemp, extras, env, shard_ran, marker)
                        if again:
                            launched.append(shlex.join(again))
                        shard_gap = shard_gap or _post_exit_gap(run_holder, shard_mark)
                        shard_note = ""
                    except PytestStalled as exc:
                        shard_note = f"importer shard stalled: {len(extras)} file(s) unverified ({exc})"
                    except subprocess.TimeoutExpired:
                        pass
                    except (OSError, subprocess.SubprocessError) as exc:
                        shard_note = f"importer shard did not complete (infrastructure, {type(exc).__name__}: {exc}): {len(extras)} file(s) unverified"
            lost = seeds_gap or shard_gap or _claim_gap(run_holder, basetemp, tmp)
            runs = [ran] if shard is None else [ran, shard]
            full = "".join(r.stdout + r.stderr for r in runs)
            tail = full.strip()[-_OUTPUT_TAIL:]
            shard_out = "" if shard is None else shard.stdout + shard.stderr
            shard_unfinished = shard is not None and shard.returncode not in (0, _PYTEST_FAILED) and not (
                collection_error(shard.returncode, shard_out) or hygiene_only_exit(shard.returncode, shard_out)
            )
            shard_summaryless = shard is not None and shard.returncode == _PYTEST_FAILED and not (
                completed_a_test(shard_out) or failing_ids(shard_out) or collection_error(shard.returncode, shard_out)
            )
            shard_lost = shard is not None and bool(lost)
            if lost:
                _identity_record(root, run_id, "post_exit")({**run_scratch.identity("post_exit_gap", run_holder), "gap": lost})
            if shard_unfinished or shard_summaryless or shard_lost:
                cause_text = "; ".join(p for p in (lost, _infra_error_line(shard_out)) if p)
                shard_note = (
                    f"importer shard did not complete (pytest exit {shard.returncode}"
                    f"{', infrastructure: ' + cause_text if (shard_summaryless or shard_lost) and cause_text else ''}): {len(extras)} file(s) unverified"
                )
                runs = [ran]
                full = ran.stdout + ran.stderr
                tail = full.strip()[-_OUTPUT_TAIL:]
            notes = "; ".join(n for n in (_overlaid_note(own_overlay), scan_note, shard_note) if n)
            bad = [r for r in runs if r.returncode != 0 and not hygiene_only_exit(r.returncode, r.stdout + r.stderr)]
            if pin.source != SOURCE_KEY and any(_MODULE_MISSING in r.stdout + r.stderr for r in bad):
                notes = "; ".join(n for n in (f"ModuleNotFoundError under an undeclared interpreter: {REMEDY}", notes) if n)
            ids = tuple(dict.fromkeys(i for r in runs for i in failing_ids(r.stdout + r.stderr)))
            if notes:
                tail = f"{notes}: {tail}"
                if ids:
                    tail = f"failing: {', '.join(ids[:_NOTE_FAILING_IDS])}; {tail}"
                elif bad:
                    cause = "collection error" if any(collection_error(r.returncode, r.stdout + r.stderr) for r in bad) else f"pytest exit {bad[0].returncode}"
                    tail = f"{cause}; {tail}"
            summaries = invocation_summaries(list(zip(("seeds", "importer shard"), (r.stdout + r.stderr for r in runs))))
            at_base: frozenset = frozenset()
            at_head: frozenset = frozenset()
            head = ""
            kept = kept_collection_traceback("".join(r.stdout + r.stderr for r in bad), tail)
            collected = any(collection_error(r.returncode, r.stdout + r.stderr) for r in bad)
            failed = collected or any(r.returncode == _PYTEST_FAILED for r in bad)
            owned = (
                frozenset([*_own_write_set(root, run_id), *_printed_writes(root, run_id), *_chain_own_paths(root, run_id)])
                if bad else frozenset()
            )
            if bad and not completed_a_test(full):
                foreign_src = foreign_import_source(full, root, dest, owned)
            if ran.returncode == _PYTEST_NO_TESTS:
                return OverlayVerdict(
                    "inconclusive",
                    f"engine fault: pytest exit 5 over {len(seeds)} non-empty seed(s) ({', '.join(seeds)}); "
                    f"{_EMPTY_CAUSE.strip()}; {process_facts(ran, dest, seeds)}: {tail}",
                    seeds, argv=tuple(launched), cause=CAUSE_ZERO_TESTS,
                )
            if bad:
                absent = _missing_dependencies("".join(r.stdout + r.stderr for r in bad), root)
                if absent:
                    return OverlayVerdict(
                        ENV_DEFECT,
                        f"interpreter defect: {pin.command or 'the undeclared gate interpreter'} lacks module(s) {', '.join(absent)}"
                        f"{' (the repo declares no resolvable pin)' if not pin.command else ''}: {kept}{tail}",
                        seeds, argv=tuple(launched),
                    )
                if pin.source != SOURCE_KEY and not lost and any(guard_exit(r.returncode, r.stdout + r.stderr) for r in bad):
                    return OverlayVerdict(
                        ENV_DEFECT,
                        f"verify could not run: a repo guard ended pytest (exit {bad[0].returncode}) before any test ran under "
                        f"{pin.command or 'the undeclared gate interpreter'}; {REMEDY}; {process_facts(bad[0], dest, seeds)}: {kept}{tail}",
                        seeds, argv=tuple(launched),
                        guard_refusal="\n".join(s for s in (bad[0].stdout.strip(), bad[0].stderr.strip()) if s)[:1500],
                    )
            infra = infra_setup_error(full) if failed else ""
            if failed and not infra:
                from coordinator_core.ops.dispatch_emit import test_reach

                tracked_now = test_reach._tracked(root)
                inputs = undeclared_run_inputs(full, dest, root, tracked_now)
                if inputs:
                    return OverlayVerdict(
                        "inconclusive",
                        f"{OVERLAY_INCOMPLETE}: undeclared run input: {', '.join(inputs)} (absent from the overlay); "
                        f"the run's own tests read untracked file(s) no declared write carried, so their failures are "
                        f"not counted as product failures; declare the path(s) as run writes or pin them as clean "
                        f"inputs: {kept}{tail}",
                        seeds, argv=tuple(launched), summaries=summaries, cause=CAUSE_OVERLAY_INCOMPLETE,
                    )
                infra = mirror_gap(full, dest, tracked_now, root, owned)
                if not infra:
                    waiting = live_sibling_missing_file(full, dest, root, tracked_now, run_id)
                    if waiting is not None:
                        raise waiting
            if failed and ids and not infra and not foreign_src and completed_a_test(full):
                if isinstance(base_sha, str) and base_sha and base_sha != sha:
                    at_base = _base_failing(dest, mroot, root, run_id, base_sha, ids, leg)
                left = tuple(i for i in ids if i not in at_base)
                if left:
                    head = _commit_sha(root, "HEAD")
                    if head != base_sha and _head_apart_from(root, head, sha):
                        with leg("head_rerun") as extra:
                            at_head = _base_failing_body(dest, mroot, root, run_id, head, left, extra)
    except CoTenantDependency as exc:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        resolved = co_tenant_owner.resolve(root, run_id, exc)
        if resolved.get("cause") == _CAUSE_OWN_DELTA:
            return OverlayVerdict(
                "inconclusive", str(OwnDeltaMissing(run_id, exc.peer, exc.symbol)), seeds, argv=tuple(launched), cause="own_delta_missing",
            )
        return OverlayVerdict(
            "inconclusive", str(exc), seeds, argv=tuple(launched), cause=resolved.get("parked") or resolved.get("cause") or "",
        )
    except OwnDeltaMissing as exc:
        return OverlayVerdict("inconclusive", str(exc), seeds, argv=tuple(launched), cause="own_delta_missing")
    except ClaimLost as exc:
        return OverlayVerdict(
            "inconclusive", f"infrastructure: claim_lost: {exc}; the pytest run was not launched", seeds, argv=tuple(launched),
            cause=CLAIM_LOST_CAUSE,
        )
    except ExportError as exc:
        return OverlayVerdict(
            "inconclusive", str(exc), seeds, argv=tuple(launched), cause=CAUSE_OVERLAY_BUDGET if overlay_overran(exc) else "",
        )
    except subprocess.TimeoutExpired as exc:
        why = str(exc) if isinstance(exc, PytestStalled) else f"overlay verify timed out after {_timeout_text(exc)}: {type(exc).__name__}: {exc}"
        partial = (f"seeds: {partial_counts(exc.output)}",) if in_seeds else ()
        cause = CAUSE_OVERLAY_BUDGET if not in_seeds and overlay_overran(exc) else ""
        return OverlayVerdict("inconclusive", why, seeds, timed_out=in_seeds, argv=tuple(launched), summaries=partial, cause=cause)
    except (OSError, subprocess.SubprocessError) as exc:
        return OverlayVerdict("inconclusive", f"overlay verify did not complete: {type(exc).__name__}: {exc}", seeds, argv=tuple(launched))
    finally:
        for run_dir in run_dirs:
            _finish_holder(run_dir, root, run_id, "verify")
    argv = tuple(launched)
    if not any(a.strip() for a in argv):
        return OverlayVerdict(
            "inconclusive", "no pytest argv was launched: nothing was measured", seeds, cause=CAUSE_EMPTY_ARGV,
        )
    if foreign_src:
        unclaimed = _unclaimed_dirty_test_seeds(root, run_id, seeds, touched)
        live_seeds = tuple(s for s in seeds if s not in unclaimed)
        fallback = _real_tree_verdict(root, run_id, live_seeds, marker, foreign_src, argv) if live_seeds else None
        if fallback is not None:
            if unclaimed:
                names = ", ".join(sorted({s.split("::", 1)[0] for s in unclaimed}))
                fallback = replace(
                    fallback, detail=f"unclaimed dirty test file(s) kept out of the real-tree run (mirror blob only): {names}; {fallback.detail}",
                )
            return fallback
    if not bad and seeds_gap:
        return OverlayVerdict(
            "inconclusive",
            f"infrastructure: {CLAIM_LOST_CAUSE}: {seeds_gap}; the holder changed after the seeds pytest exited: {tail}",
            seeds, argv=argv, summaries=summaries, cause=CLAIM_LOST_CAUSE,
        )
    if not bad:
        if any(r.returncode for r in runs):
            codes = ", ".join(str(r.returncode) for r in runs if r.returncode)
            residue = [ln for r in runs for ln in temp_residue_lines(r.stdout + r.stderr)]
            if residue:
                return OverlayVerdict(
                    "green", f"managed-temp residue after every test passed (exit {codes}): {'; '.join(residue)}: {tail}", seeds,
                    argv=argv, summaries=summaries,
                )
            return OverlayVerdict(
                "green", f"pytest teardown error after every test passed (exit {codes}): {tail}", seeds, argv=argv,
                summaries=summaries,
            )
        return OverlayVerdict("green", tail, seeds, argv=argv, summaries=summaries)
    if failed:
        zero_ran = not completed_a_test(full)
        if seeds_gap or (lost and zero_ran) or (not ids and not collected):
            named = "; ".join(p for p in (f"claim_lost: {lost}" if lost else "", _infra_error_line(full)) if p)
            return OverlayVerdict(
                "red",
                "; ".join(p for p in (
                    "infrastructure: " + (named or "pytest ended with no failed test id"),
                    "no test ran" if zero_ran else "", process_facts(bad[0], dest, seeds), tail,
                ) if p),
                seeds, failing=ids, argv=argv, summaries=summaries, cause=ZERO_RUN_TEST_INFRA,
            )
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ruled_pre_existing_ids

        ruled_ids = ruled_pre_existing_ids(root, run_id, ids) if ids else frozenset()
        if ids and frozenset(ids) <= at_base | at_head | ruled_ids and completed_a_test(full):
            where = " or ".join(
                p for p in (
                    f"fails at base {str(base_sha)[:12]}" if at_base else "", f"fails at HEAD {head[:12]}" if at_head else "",
                    f"is ruled pre_existing by the EM ({', '.join(sorted(ruled_ids))})" if ruled_ids else "",
                ) if p
            )
            return OverlayVerdict(
                "pre_existing", f"every failing test also {where}: {', '.join(ids)}: {tail}", seeds,
                failing=ids, argv=argv, summaries=summaries,
            )
        if collected and not infra and not foreign_src and isinstance(base_sha, str) and base_sha:
            outside = outside_collection_paths(full, [*owned, *(s.split("::", 1)[0] for s in seeds)])
            if outside and len(outside) == len(collecting_paths(full)):
                with leg("collection_base") as extra:
                    at_base_collect = _collection_failing_at_base(dest, mroot, root, run_id, base_sha, outside, extra)
                if frozenset(outside) <= at_base_collect:
                    return OverlayVerdict(
                        "pre_existing",
                        f"every collection error is in a path the run never touched and also fails at base {base_sha[:12]}: "
                        f"{', '.join(outside)}: {tail}",
                        seeds, failing=outside, argv=argv, summaries=summaries,
                    )
        setup = infra or first_setup_error(full)
        body = f"test collection failed: {tail}" if collected else tail
        zero = not completed_a_test(full)
        facts = process_facts(bad[0], dest, seeds) if zero else ""
        own_path = ""
        if collected and zero and not infra:
            from coordinator_core.git.git_state import head_blobs

            created = [p for p in owned if p not in head_blobs(root, sorted(owned))]
            own_path = run_owned_collection_path(full, created)
        lead = f"run-owned collection failure: {own_path}" if own_path else ""
        return OverlayVerdict(
            "red", "; ".join(p for p in (lead, "no test ran" if zero else "", setup, facts, f"{kept}{body}") if p), seeds, failing=ids, argv=argv,
            summaries=summaries, cause=ZERO_RUN_TEST_INFRA if infra else ZERO_RUN_OWNED_COLLECTION if own_path else "",
        )
    if not completed_a_test(full):
        return OverlayVerdict(
            "red",
            "; ".join(p for p in (
                "pytest process error: no test ran", f"claim_lost: {lost}" if lost else "", _infra_error_line(full) or first_setup_error(full),
                process_facts(bad[0], dest, seeds), f"{kept}{tail}",
            ) if p),
            seeds, argv=argv, cause=ZERO_RUN_TEST_INFRA,
        )
    return OverlayVerdict(
        "inconclusive", f"pytest exit {bad[0].returncode}: {process_facts(bad[0], dest)}: {tail}", seeds, argv=argv,
    )


def overlay_candidate(measured: dict) -> Optional[str]:
    """The commit the overlay checks out: `overlay_sha` (declared paths carrying a peer's hunks split down to
    the run's own) when `measured_rev` recorded one, else the whole-file candidate `sha`."""
    sha = measured.get("overlay_sha") or measured.get("sha")
    return sha if isinstance(sha, str) else None


def name_peer_owners(outcome: OverlayVerdict, measured: dict) -> OverlayVerdict:
    """`outcome` with the peer hunks of the measured record named. A path whose peer hunks were split out is
    noted on any verdict; a path whose peer hunks could not be split turns a red into "inconclusive" (the
    red may be the peer's, so it is never a caused red) naming the owning run."""
    peers = measured.get("peer_hunks")
    if not isinstance(peers, dict) or not peers:
        return outcome
    kept = {p: v for p, v in peers.items() if isinstance(v, dict) and v.get("split")}
    left = {p: v for p, v in peers.items() if isinstance(v, dict) and not v.get("split")}
    def _named(group: dict) -> str:
        return "; ".join(f"{p} (run {v.get('owner')}, lines {v.get('lines')})" for p, v in sorted(group.items()))
    notes = []
    if kept:
        notes.append(f"peer hunks split out of the overlay candidate: {_named(kept)}")
    verdict = outcome.verdict
    if left:
        notes.append(f"peer hunks that could not be split out stay in the candidate: {_named(left)}")
        if outcome.red:
            verdict = "inconclusive"
            notes.append("the red may belong to that run's hunks, not this run: re-run once the owner lands or releases them")
    return OverlayVerdict(
        verdict, f"{'; '.join(notes)}: {outcome.detail}", outcome.seeds, outcome.timed_out, outcome.failing,
        outcome.argv, outcome.cause, outcome.guard_refusal, outcome.summaries, outcome.foreign_untracked,
        outcome.foreign_untracked_parked,
    )


def keyed_components(measured: dict) -> dict:
    """What the overlay verdict is bound to, from a `measured_rev` record: `base_sha`, the landing set's
    path names, and the run's own content per path (`own_blobs` for a peer-split path, else the whole-file
    blob). A path in `peer_hunks` whose hunks could not be split carries the peer's bytes in its whole-file
    blob, so it is keyed by name only. Not keyed: peer edits to such a path, and the candidate `sha` (a
    function of these components)."""
    blobs, own, peers = (v if isinstance(v, dict) else {} for v in (measured.get("blobs"), measured.get("own_blobs"), measured.get("peer_hunks")))
    return {
        "base_sha": measured.get("base_sha"),
        "paths": sorted(blobs),
        "own_blobs": {p: own.get(p) or b for p, b in blobs.items() if p in own or p not in peers},
    }


def landing_key(measured: dict) -> str:
    """Digest of `keyed_components(measured)`: a change to the base sha, the landing set's paths, or the
    run's own content changes the key; peer churn confined to unsplittable shared paths does not."""
    payload = json.dumps(keyed_components(measured), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verdict_path(root: Path, run_id: str) -> Path:
    return measured_rev_record_path(root, run_id).with_name(VERDICT_FILE)


def utc_stamp() -> str:
    """The current UTC time as an ISO-8601 string: the `measured_at` a verdict records."""
    return datetime.now(timezone.utc).isoformat()


def write_verdict(root: Path, run_id: str, measured: dict, outcome: OverlayVerdict, measured_at: Optional[str] = None) -> Path:
    """Write the run's `overlay-verdict.json`. `measured_at` is the stamp taken before the pytest spawn (now when
    the caller took none); `check_verdict` calls the verdict stale once a run-owned path is newer."""
    path = verdict_path(root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "verdict": outcome.verdict, "detail": outcome.detail, "seeds": list(outcome.seeds),
                "timed_out": outcome.timed_out, "failing_ids": list(outcome.failing), "key": landing_key(measured), "base_sha": measured.get("base_sha"), "sha": measured.get("sha"),
                "keyed": keyed_components(measured), "argv": list(outcome.argv), "measured_at": measured_at or utc_stamp(),
                **({"zero_run_cause": outcome.cause} if outcome.cause else {}),
                **({"guard_refusal": outcome.guard_refusal} if outcome.guard_refusal else {}),
                **({"summaries": list(outcome.summaries)} if outcome.summaries else {}),
                **({"foreign_untracked": list(outcome.foreign_untracked)} if outcome.foreign_untracked else {}),
                **({"foreign_untracked_parked": list(outcome.foreign_untracked_parked)} if outcome.foreign_untracked_parked else {}),
            },
            indent=2, sort_keys=True,
        ),
        encoding="utf-8",
        newline="\n",
    )
    return path


def _touched_left(root: Path, run_id: str, measured: dict) -> list:
    """Run-touched paths the measured landing set (`blobs` plus `removed`) omits. The run's touched
    set is `measured["touched"]` when the record carries one, else `measured_rev`'s measured-paths
    file; neither (or an unreadable file) means unknown, and unknown is not leftover."""
    touched = measured.get("touched")
    if not isinstance(touched, list):
        from coordinator_core.ops.dispatch_emit.measured_rev import touched_record_path

        try:
            touched = json.loads(touched_record_path(root, run_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(touched, list):
            return []
    from coordinator_core.ops.dispatch_emit.run_leftovers import run_touched_left

    blobs = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
    removed = measured.get("removed") if isinstance(measured.get("removed"), list) else []
    return run_touched_left(touched, frozenset(touched), [*blobs, *removed], {})


def _base_advance_clear(git_root: Path, stored_base: object, current_base: object, watched: set) -> bool:
    """True when HEAD moved from the verified base to the current one without touching a path the verdict
    rests on (the landing set or a seed test file). One `git diff --name-only`; any failure is False."""
    if not (isinstance(stored_base, str) and isinstance(current_base, str) and stored_base and current_base):
        return False
    if stored_base == current_base:
        return True
    changed = _diff_names(git_root, stored_base, current_base)
    return changed is not None and not (changed & watched)


def _diff_names(git_root: Path, a: object, b: object) -> Optional[set]:
    """Paths differing between commits `a` and `b` (one `git diff --name-only`); None when unreadable."""
    if not (isinstance(a, str) and isinstance(b, str) and a and b):
        return None
    try:
        out = run_git(["diff", "--name-only", "-z", a, b], cwd=str(git_root))
    except OSError:
        return None
    return None if out.returncode else set(filter(None, out.stdout.split("\0")))


def legacy_landing_key(measured: dict) -> str:
    """The digest verdicts carried before they recorded `keyed` components: whole-file blobs, base sha and
    candidate sha (plus `own_blobs` when present). Used only to prove a stored `measured-rev.json` is the
    record a legacy verdict was keyed to."""
    blobs = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
    keyed = {"blobs": blobs, "base_sha": measured.get("base_sha"), "sha": measured.get("sha")}
    if isinstance(measured.get("own_blobs"), dict) and measured["own_blobs"]:
        keyed["own_blobs"] = measured["own_blobs"]
    return hashlib.sha256(json.dumps(keyed, sort_keys=True).encode("utf-8")).hexdigest()


def _run_landed_blobs(record_dir: Path) -> dict:
    """`{path: raw blob sha}` of the run's own latest bytes per path: `kept.json` chunk blobs, post-checkpoint blobs,
    then the latest write prints (later wins), then the halt's `evicted.json` blobs, which outrank all of them for
    their path (the halt's newest own bytes)."""
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import printed_blobs

    found = _kept_blobs(record_dir)
    found.update(printed_blobs(record_dir))
    found.update(_evicted_blobs(record_dir))
    return found


def _kept_blobs(record_dir: Path) -> dict[str, str]:
    """`{path: raw blob sha}` of `kept.json`'s chunk blobs, then its post-checkpoint blobs (later wins)."""
    from coordinator_core.ops.dispatch_emit import kept_work

    kept = kept_work.read(record_dir)
    found: dict = {}
    for recorded in [*(e.get("paths") for e in kept["chunks"].values() if isinstance(e, dict)), kept[kept_work.POST_CHECKPOINT_KEY]]:
        for rel, blob in (recorded.items() if isinstance(recorded, dict) else ()):
            if isinstance(blob, str) and blob:
                found[rel] = blob
    return found


def _evicted_blobs(record_dir: Path) -> dict[str, str]:
    """`{path: raw blob sha}` of `evicted.json`'s own parked blobs; `{}` when the index is absent or unreadable."""
    try:
        evicted = json.loads((record_dir / "evicted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        rel: entry["blob"]
        for rel, entry in (evicted.items() if isinstance(evicted, dict) else ())
        if isinstance(entry, dict) and isinstance(entry.get("blob"), str) and entry["blob"]
    }


def _same_blob_content(git_root: Path, a: object, b: object) -> bool:
    """True when blobs `a` and `b` are one sha, or hold the same bytes up to CRLF/LF (a kept blob is the
    raw write, a verified blob the checked-in form). Reads the object store in process; any unreadable
    blob is False."""
    if not (isinstance(a, str) and isinstance(b, str) and a and b):
        return False
    if a == b:
        return True
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    try:
        gitdir = resolve_git_common_dir(git_root)
        objs = [read_object(gitdir, sha) for sha in (a, b)]
    except (OSError, ValueError):
        return False
    if any(o is None or o[0] != "blob" for o in objs):
        return False
    return objs[0][1].replace(b"\r\n", b"\n") == objs[1][1].replace(b"\r\n", b"\n")


def _legacy_clear(root: Path, git_root: Path, run_id: str, data: dict, measured: dict) -> bool:
    """True when a legacy verdict (no recorded components, so unkeyed) still holds for the run's declared
    paths. The verified blobs are the stored `measured-rev.json`'s, trusted only while it hashes to the
    verdict's `key`. Each declared path passes when its current blob is the verified one, or when the run's
    own landed bytes (`_run_landed_blobs`, compared in checkin form) are the verified content, whatever
    peer hunks the current worktree file carries; a path with no verified blob or no recorded landed
    bytes does not (unknown is not own). Paths the run never declared are never read. Zero spawns."""
    record = measured_rev_record_path(root, run_id)
    try:
        stored = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    declared = stored.get("paths") if isinstance(stored, dict) else None
    if not isinstance(declared, list) or legacy_landing_key(stored) != data.get("key"):
        return False
    verified = stored.get("blobs") if isinstance(stored.get("blobs"), dict) else {}
    now, own = (v if isinstance(v, dict) else {} for v in (measured.get("blobs"), measured.get("own_blobs")))
    landed = None
    for rel in declared:
        want = verified.get(rel)
        if not isinstance(want, str) or not want:
            return False
        if (own.get(rel) or now.get(rel)) == want:
            continue
        if landed is None:
            landed = _run_landed_blobs(record.parent)
        if not _same_blob_content(git_root, landed.get(rel), want):
            return False
    return True


def _newer_than_measured(root: Path, run_id: str, measured_at: object) -> str:
    """`<path> written after measured_at` for the run-owned worktree path whose mtime is newest past the
    verdict's `measured_at` stamp, `measured_at absent or unreadable` when the stamp cannot be read, `""` when
    no run-owned path is newer."""
    try:
        stamp = datetime.fromisoformat(str(measured_at)).timestamp() if measured_at else None
    except ValueError:
        stamp = None
    if stamp is None:
        return "measured_at absent or unreadable"
    newest, newest_at = "", stamp
    for rel in dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id)]):
        try:
            mtime = (root / rel).stat().st_mtime
        except (OSError, ValueError):
            continue
        if mtime > newest_at:
            newest, newest_at = rel, mtime
    return f"{newest} written after measured_at" if newest else ""


def check_verdict(root: Path, run_id: str, measured: dict, git_root: Optional[Path] = None) -> OverlayVerdict:
    """Read the run's overlay verdict for the `measured` record. File reads, plus one `git diff --name-only`
    (in `git_root`, default `root`) only when the base sha advanced: a base advance that touches neither the
    landing set nor a seed test file keeps the verdict. A legacy verdict (no recorded components, unkeyed)
    is checked by `_legacy_clear` against the run's declared paths only, with no spawn. "green" or "red"
    (or "inconclusive", which land_run refuses unless `timed_out` is True, / "pre_existing", which it lands with an advisory) when a verdict
    keyed to exactly this landing set and base sha exists; otherwise "missing" (no file or an unreadable one,
    which land_run lands with an advisory) or
    "mismatch" (keyed to a different landing set or base sha; `detail` says which side moved). A run-touched
    path the `measured` landing set (`blobs` plus `removed`) omits is "mismatch" before any verdict is read
    (a verdict over half the run's work is not this run's verdict); no recorded touched set is never a
    mismatch on this account."""
    left = _touched_left(root, run_id, measured)
    if left:
        return OverlayVerdict("mismatch", f"the landing set omits run-touched path(s): {', '.join(left)}")
    try:
        data = json.loads(verdict_path(root, run_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return OverlayVerdict("missing", "no overlay verdict was written for this run")
    except (OSError, ValueError) as exc:
        return OverlayVerdict("missing", f"overlay verdict unreadable: {type(exc).__name__}: {exc}")
    if not isinstance(data, dict):
        return OverlayVerdict("missing", "overlay verdict unreadable: not an object")
    seeds = tuple(data.get("seeds") or ())
    current = keyed_components(measured)
    stored = data.get("keyed")
    moved = None
    if not isinstance(stored, dict):
        if not _legacy_clear(root, git_root or root, run_id, data, measured):
            moved = "keying (no recorded components)"
    elif stored.get("paths") != current["paths"]:
        moved = "landing set paths"
    elif stored.get("own_blobs") != current["own_blobs"]:
        moved = "landing set blobs"
    elif stored.get("base_sha") != current["base_sha"]:
        watched = set(current["paths"]) | {str(s).split("::", 1)[0] for s in seeds}
        if not _base_advance_clear(git_root or root, stored.get("base_sha"), current["base_sha"], watched):
            moved = "base sha"
    elif data.get("key") != landing_key(measured):
        moved = "landing set blobs"
    if moved:
        return OverlayVerdict("mismatch", f"the overlay verdict was keyed to a different {moved}", seeds)
    if isinstance(stored, dict):
        newer = _newer_than_measured(root, run_id, data.get("measured_at"))
        if newer:
            return OverlayVerdict("mismatch", f"{STALE_DETAIL}: {newer}", seeds)
    verdict = data.get("verdict")
    cause = str(data.get("zero_run_cause") or "")
    if verdict == "inconclusive":
        return OverlayVerdict(
            "inconclusive", str(data.get("detail", "")), seeds, data.get("timed_out") is True,
            argv=tuple(data.get("argv") or ()), cause=cause, summaries=tuple(data.get("summaries") or ()),
        )
    if verdict not in ("green", "red", "pre_existing", ENV_DEFECT):
        return OverlayVerdict("missing", f"overlay verdict was {verdict!r}: {data.get('detail', '')}", seeds)
    if cause in UNCOUNTED_CAUSES or (verdict != ENV_DEFECT and seeds and not any(str(a).strip() for a in data.get("argv") or ())):
        return OverlayVerdict(
            "missing", f"overlay verdict {verdict!r} measured nothing ({cause or CAUSE_EMPTY_ARGV}): {data.get('detail', '')}", seeds,
            cause=cause or CAUSE_EMPTY_ARGV,
        )
    return OverlayVerdict(
        verdict, str(data.get("detail", "")), seeds, failing=tuple(data.get("failing_ids") or ()),
        argv=tuple(data.get("argv") or ()), cause=str(data.get("zero_run_cause") or ""),
        guard_refusal=str(data.get("guard_refusal") or ""), summaries=tuple(data.get("summaries") or ()),
    )


#: Step name and cap of the one verdict read plus detached spawn; `reverify_on_mismatch` ends in
#: `land_deadline.LandDeadlineExceeded(REVERIFY_STEP, step=True)` and the landing parks. The child
#: writes its verdict, which the re-sent landing reads.
REVERIFY_STEP = "clean_overlay_verify.reverify_on_mismatch"
REVERIFY_STEP_SECS = 8.0
#: Seconds a parked landing's resume entry waits before the drain re-sends it: the detached overlay
#: it launched is still running, and a re-send inside that window only parks again.
REVERIFY_RESUME_DELAY_SECS = 30.0


INFLIGHT_FILE = "overlay-inflight"
#: Path count the in-flight marker's TTL budgets for: a step of this many paths is the largest the marker must outlive.
INFLIGHT_PATH_BOUND = 5000
#: Load- and clock-independent upper bound (scale at its maximum), so an import under a quiet box never undercuts a later loaded step.
INFLIGHT_TTL_S = 3 * (TEST_TIMEOUT_S * STALL_RETRY_SCALE_MAX + EXPORT_STEP_S_PER_PATH * INFLIGHT_PATH_BOUND)


def _inflight_path(root: Path, run_id: str) -> Path:
    return verdict_path(root, run_id).with_name(INFLIGHT_FILE)


#: Seconds a marker may carry no child pid before it is read as an unstarted child's: the child
#: records its pid as its first act, so a pidless marker past this window never had a child.
INFLIGHT_START_GRACE_S = 20.0


def _record_child_pid(root: Path, run_id: str) -> None:
    """The detached child writes its own pid into the claimed marker; a marker it no longer finds
    (released or replaced) is not recreated."""
    path = _inflight_path(root, run_id)
    try:
        if path.is_file():
            path.write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def _inflight_held(path: Path) -> bool:
    """True when the marker proves a child that is running or still inside its start grace: a recorded
    pid that is alive, or no pid yet and younger than `INFLIGHT_START_GRACE_S`. A dead pid, a pidless
    marker past the grace, and any marker older than `INFLIGHT_TTL_S` (pid reuse bound) are not held."""
    age = time.time() - path.stat().st_mtime
    if age >= INFLIGHT_TTL_S:
        return False
    try:
        pid = int(path.read_text(encoding="ascii").strip() or 0)
    except FileNotFoundError:
        raise
    except (OSError, ValueError):
        pid = 0
    if pid <= 0:
        return age < INFLIGHT_START_GRACE_S
    from coordinator_core.group_em.session_registry import pid_alive

    return pid_alive(pid)


def _claim_inflight(root: Path, run_id: str) -> bool:
    """Create the run's in-flight marker exclusively: False when a detached overlay that is provably
    alive (`_inflight_held`) already holds it; a dead or never-started child's marker is replaced."""
    path = _inflight_path(root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return True
        except FileExistsError:
            try:
                if _inflight_held(path):
                    return False
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return False
        except OSError:
            return True
    return False


def _release_inflight(root: Path, run_id: str) -> None:
    try:
        _inflight_path(root, run_id).unlink()
    except OSError:
        pass


def reverify_on_mismatch(
    root: Path, run_id: str, measured: dict, stale: OverlayVerdict, *, spawn=None, git_root: Optional[Path] = None,
) -> OverlayVerdict:
    """Re-run the overlay for a "mismatch" `stale` verdict over the current `measured` candidate. Reads
    the verdict file once: a green, red or pre_existing verdict keyed to this landing is returned. With none,
    this module's CLI is launched detached (the overlay's git and pytest children never run inside the
    engine op) and the landing parks by raising `land_deadline.LandDeadlineExceeded(REVERIFY_STEP,
    step=True)`; the op never waits on the child. Any other `stale`, no recorded seeds, no candidate, an
    inconclusive fresh verdict or a failed launch returns `stale` unchanged. An `overlay-inflight` marker
    (claimed before the launch, pid-stamped and released by the child) keeps a re-sent landing from
    launching a second overlay while a live one runs: it parks without spawning. A marker whose pid is
    dead, or that carries none past `INFLIGHT_START_GRACE_S`, is an unstarted child's and is replaced."""
    if stale.verdict != "mismatch" or not stale.seeds or overlay_candidate(measured) is None:
        return stale
    if spawn is None:
        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached as spawn
    from coordinator_core.ops.dispatch_emit import land_deadline

    engine = Path(__file__).resolve().parents[3]
    argv = ["--run-id", run_id, "--repo-root", str(root)]
    with land_deadline.step(REVERIFY_STEP, REVERIFY_STEP_SECS):
        fresh = check_verdict(root, run_id, measured, git_root)
        if fresh.verdict in ("green", "red", "pre_existing", ENV_DEFECT):
            return fresh
        if fresh.verdict == "inconclusive":
            return stale
        if _claim_inflight(root, run_id):
            if not spawn(str(engine), str(Path(__file__).resolve()), argv):
                _release_inflight(root, run_id)
                return stale
        raise land_deadline.LandDeadlineExceeded(
            REVERIFY_STEP, land_deadline.leg_costs(), land_deadline.BOUND_STEP, step=True
        )


def remedy_call(run_id: Optional[str], root: Optional[Path] = None) -> str:
    py = engine_python_command(root) if root is not None else Path(sys.executable).as_posix()
    return f"{py} -m coordinator_core.ops.dispatch_emit.clean_overlay_verify --run-id {run_id or '<run_id>'} --repo-root <repo_root>"


def _manifest_declared_paths(manifest: Path) -> Optional[list]:
    """The run manifest's `review_declared_paths` list, or None when the manifest is unreadable or carries no list."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    declared = data.get("review_declared_paths") if isinstance(data, dict) else None
    if not isinstance(declared, list) or not all(isinstance(p, str) for p in declared):
        return None
    return declared


def _own_written(root: Path, run_id: str) -> list:
    """The paths the run's own review agents wrote that `review_reverify` classes as own (`created`,
    `outside_declared`), read from the run's pre-review snapshots; [] when no session or snapshot answers."""
    from coordinator_core.ops import review_reverify
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import pinned_run_base
    from coordinator_core.session.core import resolve_session_id

    sessions = land_run._firing_sessions(root, run_id, resolve_session_id(str(root)) or None)
    return review_reverify.own_written_paths(root, run_id, pinned_run_base(root, run_id), sorted(sessions))


def _snapshot_scope(root: Path, run_id: str) -> list:
    """The paths the run's review-prep snapshots froze (their manifests' `files`, the reverify's `edited`
    source): a module the run created that no declared write names reaches the mirror only through them.
    [] when no session or snapshot answers; a path escaping the worktree is dropped."""
    from coordinator_core.ops import review_reverify
    from coordinator_core.ops.dispatch_emit import land_run, review_edits
    from coordinator_core.ops.review_slice_id import RUN_PREP_PLAN_STEM
    from coordinator_core.session.core import resolve_session_id
    from coordinator_core.session.machinery_paths import share_dir

    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    out: dict[str, None] = {}
    for session in sorted(s for s in land_run._firing_sessions(root, run_id, resolve_session_id(str(root)) or None) if s):
        if re.search(r"[\\/]|\.\.", session):
            continue
        share = Path(share_dir(str(root), session))
        for snap in share.glob(f"{RUN_PREP_PLAN_STEM}-{safe}-*-prep{review_reverify._PRE_REVIEW_SUFFIX}"):
            for raw in (review_reverify._read_manifest(snap) or {}).get("files", ()):
                path = review_edits.norm(raw)
                if path and not review_edits.out_of_worktree(path):
                    out[path] = None
    return list(out)


def own_hunk_overrides(root: Path, run_id: str, paths: Sequence[str]) -> dict:
    """`{path: bytes}` of HEAD plus only the run's own hunks, for each of `paths` whose worktree also carries a
    peer's hunks (`checkpoint_hunks.checkpoint_own_blobs`). A path it cannot split, or wholly the run's own, is
    absent. Never raises: an unreadable blob or attribution leaves the path out."""
    if not paths:
        return {}
    try:
        from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object

        from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits

        def peer_holds(rel: str) -> bool:
            try:
                if rel in {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}:
                    return True
                return bool(co_tenant_owner.owner_of(root, rel, exclude_run_id=run_id).get("run_id"))
            except Exception:  # noqa: BLE001 -- peers unknown: the path keeps the conservative split
                return True

        # No live run holds the path (a halted peer writes nothing after the run's last print): its edits after
        # that print are the run's own.
        free = [p for p in paths if not peer_holds(review_edits.norm(p))]
        held = [p for p in paths if p not in free]
        blobs: dict = {}
        for group, later in ((free, True), (held, False)):
            if group:
                got, _withheld = checkpoint_own_blobs(root, run_id, list(group), later_own_edits=later)
                blobs.update(got)
        common = resolve_git_common_dir(root)
        out: dict = {}
        for rel, sha in blobs.items():
            obj = read_object(common, sha)
            if obj is not None and obj[0] == "blob":
                out[rel] = obj[1]
        try:
            heads = _head_sources(root, list(out)) if out else {}
        except Exception:  # noqa: BLE001 -- HEAD unreadable: keep every own blob rather than drop them all
            heads = {}
        # Own hunks that reduce a diffed path to HEAD's bytes would put the pre-edit source in the mirror.
        return {rel: data for rel, data in out.items() if heads.get(rel) != data}
    except Exception as exc:  # noqa: BLE001 -- an unsplit path falls back to its HEAD bytes
        print(f"[clean-export] advisory: own hunks not split ({type(exc).__name__}: {exc})", file=sys.stderr)
        return {}


def _worktree_heads(root: Path, rels: Sequence[str]) -> dict[str, Optional[bytes]]:
    """`{path: HEAD blob bytes, or None when HEAD lacks it}` for each of `rels` that is a regular file in the worktree
    and inside it; one batched in-process HEAD read."""
    from coordinator_core.ops.dispatch_emit import review_edits

    files = [rel for rel in rels if not review_edits.out_of_worktree(rel) and (root / rel).is_file()]
    return _head_sources(root, files) if files else {}


def _prints_unread(root: Path, run_id: str) -> bool:
    """True when the run's write-prints file exists but does not read; an absent file is an empty record."""
    from coordinator_core.ops.dispatch_emit import run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        present = (record_dir(Path(root), run_id) / run_write_prints.PRINTS_FILE).exists()
    except ValueError:
        return True
    return present and run_write_prints.read(root, run_id) is None


def _own_blocks_of(root: Path, common: Path, path: str, head_keys: list, rids: Sequence[str]) -> dict:
    """The run chain's own blocks of `path` against HEAD: `lineage` (kept and touched blobs), `recorded` (lineage plus
    latest prints), `logged` (ledger prints), `spans` (`(i1, i2, block)` of each recorded blob) and `coarse` (the same
    for each span past the match bound, recorded or logged, which proves no block), `first` (earliest
    ledger print per block), `shas` and `unreadable` (recorded blob shas, and whether any is not a readable blob)."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    lineage_shas: set = set()
    printed_shas: set = set()
    logged: list = []
    for rid in rids:
        lineage, printed = ohc._record_parts(record_dir(root, rid), path)
        lineage_shas |= lineage
        if printed:
            printed_shas.add(printed)
        logged += ohc._logged(root, common, rid, path, head_keys)
    shas = sorted(lineage_shas | printed_shas)

    def found(group) -> list:
        return [
            (i1, i2, (tuple(head_keys[i1:i2]), tuple(keys[j1:j2])), ohc.is_coarse_span(i1, i2, j1, j2))
            for keys, i1, i2, j1, j2 in ohc._opcodes(root, common, path, head_keys, group)
        ]

    in_lineage = found(sorted(lineage_shas))
    in_printed = found(sorted(printed_shas - lineage_shas))
    spans = [span[:3] for span in in_lineage + in_printed if not span[3]]
    coarse = [span[:3] for span in in_lineage + in_printed if span[3]] + [
        span for _entry, held in logged for span in held if ohc.is_coarse_span(0, len(span[2][0]), 0, len(span[2][1]))
    ]
    lineage = {span[2] for span in in_lineage}
    objects = [git_objects.read_object(common, sha) for sha in shas]
    return {
        "lineage": lineage, "recorded": lineage | {span[2] for span in in_printed}, "spans": spans, "coarse": coarse,
        "shas": shas,
        "logged": {span[2] for _entry, held in logged for span in held}, "first": ohc._earliest(logged, "own"),
        "unreadable": any(obj is None or obj[0] != "blob" for obj in objects),
        "readable": any(obj is not None and obj[0] == "blob" for obj in objects),
    }


def _journal_own_spans(root: Path, chain: Sequence[str], path: str, head: bytes, head_keys: list, tree: bytes) -> list:
    """`(i1, i2, block)` of each changed span of `path` in the run chain's own-edits journal, replayed onto HEAD
    (`own_edit_journal`; the worktree's lines stand inside a journaled block). The journal is the run's own record of
    the file, whatever a peer's later whole-file print also names. [] when no journal claims the path or none replays."""
    from coordinator_core.ops.dispatch_emit import own_delta_live, own_edit_journal
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.kept_work import checkin_form

    key = own_edit_journal.norm_path(path)
    spans: list = []
    for rid in chain:
        try:
            entries = own_edit_journal.entries(record_dir(root, rid)).get(key)
        except (OSError, ValueError):
            continue
        if not entries:
            continue
        image, _why = own_delta_live._journal_image(root, key, head, entries, tree)
        if image is None:
            continue
        lifted = checkin_form(root, path, image)
        image_keys = ohc._key(image if lifted is None else lifted)
        for _tag, i1, i2, j1, j2 in ohc.split_opcodes(head_keys, image_keys):
            spans.append((i1, i2, (tuple(head_keys[i1:i2]), tuple(image_keys[j1:j2]))))
    return spans


def _peer_trimmed(
    root: Path, run_id: str, path: str, head: bytes, tree: bytes, kept_whole: Optional[list] = None,
) -> Optional[bytes]:
    """`path` as HEAD plus every worktree block not proven a peer's, in check-in form; None when no block is dropped
    or the blocks cannot be judged (an advisory names why). A span past the match bound, and a block overlapping an
    own span past it, keeps its worktree bytes with an advisory. A block is dropped when a peer's record names it and the
    run's record and earlier prints do not, or the peer's earliest print provably precedes the run's; or, for a halted
    run, when it is not in the run's own record and that record is readable or a live run holds the path. A block that
    overlaps an own recorded block and shares one of its non-blank added lines stays whole. When `kept_whole` is a
    list, each worktree line span `(first, last, kind)` (1-based; kind "coarse" or "merged") left whole is appended to it."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
    from coordinator_core.ops.dispatch_emit.kept_work import checkin_form
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    lifted = checkin_form(root, path, tree)
    if lifted is None:
        print(f"[clean-export] advisory: {path} worktree bytes not lifted to check-in form; peer hunks not excluded", file=sys.stderr)
        return None
    head_keys, tree_keys = ohc._key(head), ohc._key(lifted)
    hunks = ohc.split_opcodes(head_keys, tree_keys)
    if not hunks:
        return None
    common = resolve_git_common_dir(root)
    chain = [run_id, *(r for r in _resumed_chain(root, run_id) if safe_id(r))]
    own = _own_blocks_of(root, common, path, head_keys, chain)
    journaled = _journal_own_spans(root, chain, path, head, head_keys, tree)
    if journaled:
        blocks = {span[2] for span in journaled}
        own = {**own, "lineage": own["lineage"] | blocks, "recorded": own["recorded"] | blocks, "spans": [*own["spans"], *journaled]}
    dirs = {name: rdir for name, rdir in ohc._peer_dirs(root, run_id, path).items() if name not in chain}
    peers = ohc._peer_owners(root, common, run_id, path, head_keys, dirs)
    peer_first: dict = {}
    for name in sorted(dirs):
        for block, held in ohc._earliest(ohc._logged(root, common, name, path, head_keys), name).items():
            if block not in peer_first or held["at"] < peer_first[block]["at"]:
                peer_first[block] = held
    halted = co_tenant_owner._halted_marker(root, run_id) is not None and not run_token.is_live(root, run_id)
    holder = None
    if halted and not own["readable"]:
        try:
            holder = co_tenant_owner.owner_of(root, path, exclude_run_id=run_id).get("run_id")
        except Exception:  # noqa: BLE001 -- no holder known: the halted run's unreadable record keeps worktree bytes
            holder = None
    h_lines, t_lines = head.splitlines(True), lifted.splitlines(True)
    out: list = []
    pos = 0
    dropped = 0
    for _tag, i1, i2, j1, j2 in hunks:
        block = (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2]))
        out += h_lines[pos:i1]
        pos = i2
        if ohc.is_coarse_span(i1, i2, j1, j2):
            print(f"[clean-export] advisory: {path} lines {j1 + 1}-{j2} past the match bound; kept whole", file=sys.stderr)
            if kept_whole is not None and block not in own["recorded"]:
                kept_whole.append((j1 + 1, j2, "coarse"))
            out += t_lines[j1:j2]
            continue
        if any(ohc._touches((i1, i2, block), span) for span in own["coarse"]):
            print(f"[clean-export] advisory: {path} lines {j1 + 1}-{j2} overlap an own span past the match bound; kept whole", file=sys.stderr)
            if kept_whole is not None:
                kept_whole.append((j1 + 1, j2, "coarse"))
            out += t_lines[j1:j2]
            continue
        named = block in peers and not own["unreadable"]
        by_peer = named and block not in own["recorded"] and block not in own["logged"]
        by_order = (
            named and not by_peer and block not in own["lineage"]
            and ohc._order(own["first"].get(block), peer_first.get(block)) == "peer"
        )
        by_halt = halted and block not in own["recorded"] and (own["readable"] or bool(holder))
        merged = any(
            span[2] != block and ohc._touches((i1, i2, block), span)
            and any(ln.strip() and ln in block[1] for ln in span[2][1])
            for span in own["spans"]
        ) if by_peer or by_order or by_halt else False
        if (by_peer or by_order or by_halt) and not merged:
            out += h_lines[i1:i2]
            dropped += 1
            continue
        if merged:
            print(f"[clean-export] advisory: {path} lines {j1 + 1}-{j2} merge own and peer lines; kept whole", file=sys.stderr)
            if kept_whole is not None:
                kept_whole.append((j1 + 1, j2, "merged"))
        out += t_lines[j1:j2]
    out += h_lines[pos:]
    return b"".join(out) if dropped else None


def _base_diff_images(root: Path, run_id: str, paths: Sequence[str], declared: Collection[str]) -> dict[str, bytes]:
    """`{path: bytes}` of the run's own image over its run base for each declared `paths` entry the base-diff rule
    names (one `derive_own_delta` call); `{}` when none or on any failure. Never raises."""
    if not paths:
        return {}
    try:
        from coordinator_core.ops.dispatch_emit import own_delta_live

        derived = own_delta_live.derive_own_delta(root, run_id, paths, declared=declared)
        return {
            p: d.image for p, d in derived.items()
            if d.image is not None and d.source == own_delta_live.SOURCE_BASE_DIFF
        }
    except Exception as exc:  # noqa: BLE001 -- unreadable: the path stays at HEAD
        print(f"[clean-export] advisory: base-diff own delta not derived ({type(exc).__name__}: {exc})", file=sys.stderr)
        return {}


def _peer_trimmed_overrides(root: Path, run_id: str, heads: Mapping[str, Optional[bytes]], paths: Sequence[str]) -> dict:
    """`{path: bytes}` of `_peer_trimmed` for each of `paths` it trims. Never raises: an unreadable side keeps the
    path's worktree bytes (advisory)."""
    out: dict = {}
    for rel in paths:
        try:
            trimmed = _peer_trimmed(root, run_id, rel, heads[rel] or b"", (root / rel).read_bytes())
        except Exception as exc:  # noqa: BLE001 -- an unreadable side keeps worktree bytes
            print(f"[clean-export] advisory: peer hunks of {rel} not excluded ({type(exc).__name__}: {exc})", file=sys.stderr)
            continue
        if trimmed is None:
            trimmed = _recorded_delta_bytes(root, run_id, rel, heads[rel] or b"")
        if trimmed is not None:
            out[rel] = trimmed
    return out


def _delta_blocks_in_worktree(root: Path, path: str, head: bytes, delta: bytes, tree: bytes) -> bool:
    """True when every block of `delta` against `head` appears whole among the blocks of `tree` against `head`
    (check-in form): the recorded delta is not stale against the current HEAD."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
    from coordinator_core.ops.dispatch_emit.kept_work import checkin_form

    lifted, delta_form = checkin_form(root, path, tree), checkin_form(root, path, delta)
    if lifted is None or delta_form is None:
        return False
    h = head.splitlines(keepends=True)

    def blocks(other: bytes) -> set:
        lines = other.splitlines(keepends=True)
        return {(tuple(h[i1:i2]), tuple(lines[j1:j2])) for _t, i1, i2, j1, j2 in ohc.split_opcodes(h, lines)}

    own = blocks(delta_form)
    return bool(own) and own <= blocks(lifted)


def _recorded_delta_bytes(root: Path, run_id: str, path: str, head: bytes) -> Optional[bytes]:
    """The run's own image of `path` (HEAD plus only the run's own change): `derive_own_delta` over the live tree
    first, else the bytes of the blob the run chain's `withheld-own-delta.json` records for it (the run's own
    record wins over a `resumed_from` predecessor's); None when neither names it, the
    blob is unreadable, or a block of it is absent from the worktree bytes (stale against `head`). The
    fallback for a peer-shared path whose blocks cannot be split. Never raises."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.ops.dispatch_emit import own_delta_live
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

        derived = own_delta_live.derive_own_delta(root, run_id, [path]).get(own_delta_live._norm(path))
        if derived is not None and derived.image is not None and derived.image != head:
            print(f"[clean-export] advisory: {path} peer hunks cannot be split; verified as HEAD plus the run's own delta derived from the live tree ({derived.source})", file=sys.stderr)
            return derived.image
        chain = [run_id, *(r for r in _resumed_chain(root, run_id) if safe_id(r))]
        blob = next((b for b in (recorded_own_delta(root, name).get(path) for name in chain) if b), None)
        if not blob:
            return None
        obj = read_object(resolve_git_common_dir(root), blob)
        if obj is None or obj[0] != "blob":
            print(f"[clean-export] advisory: recorded own delta blob of {path} unreadable; worktree bytes kept", file=sys.stderr)
            return None
        if not _delta_blocks_in_worktree(root, path, head, obj[1], (root / path).read_bytes()):
            print(f"[clean-export] advisory: recorded own delta of {path} is stale against HEAD; worktree bytes kept", file=sys.stderr)
            return None
        print(f"[clean-export] advisory: {path} peer hunks cannot be split; verified as HEAD plus the run's recorded own delta", file=sys.stderr)
        return obj[1]
    except Exception as exc:  # noqa: BLE001 -- an unreadable record keeps the worktree bytes
        print(f"[clean-export] advisory: recorded own delta of {path} not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def _same_kept_as_peer(root: Path, run_id: str, path: str) -> Optional[bytes]:
    """The check-in form of the blob the run chain keeps for `path` when a peer run keeps the same content
    (`_same_blob_content`); None otherwise, or when either side keeps no blob or the blob is unreadable."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.kept_work import checkin_form
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    chain = [run_id, *(r for r in _resumed_chain(root, run_id) if safe_id(r))]
    mine: dict = {}
    for name in reversed(chain):
        mine.update(_kept_blobs(record_dir(root, name)))
    blob = mine.get(path)
    if not blob:
        return None
    peers = [rdir for name, rdir in ohc._peer_dirs(root, run_id, path).items() if name not in chain]
    if not any(_same_blob_content(root, blob, _kept_blobs(rdir).get(path)) for rdir in peers):
        return None
    obj = read_object(resolve_git_common_dir(root), blob)
    if obj is None or obj[0] != "blob":
        return None
    lifted = checkin_form(root, path, obj[1])
    return obj[1] if lifted is None else lifted


def _same_kept_overrides(root: Path, run_id: str, paths: Sequence[str]) -> dict:
    """`{path: bytes}` of `_same_kept_as_peer` for each of `paths` it answers. Never raises: an unreadable side
    leaves the path to the split."""
    out: dict = {}
    for rel in paths:
        try:
            kept = _same_kept_as_peer(root, run_id, rel)
        except Exception as exc:  # noqa: BLE001 -- an unreadable side leaves the path to the split
            print(f"[clean-export] advisory: kept blob of {rel} not compared with peers ({type(exc).__name__}: {exc})", file=sys.stderr)
            continue
        if kept is not None:
            out[rel] = kept
    return out


def _restore_kept_peers(
    shared: Sequence[str], cut: Collection[str], dirty: Collection[str], peer_names: Callable[[str], Collection[str]],
) -> set:
    """The subset of `cut` (shared paths whose override drops peer hunks) that must keep worktree bytes: a peer
    whose hunks stay whole in any dirty shared path outside `cut` is no peer of the other paths either, repeated to a
    fixed point so no overlay path splits out hunks another path keeps."""
    active = set(cut)
    restored: set = set()
    while True:
        kept = {n for p in shared if p not in active and p in dirty for n in peer_names(p)}
        drop = {p for p in active if kept.intersection(peer_names(p))}
        if not drop:
            return restored
        for p in sorted(drop):
            print(f"[clean-export] advisory: {p} keeps worktree bytes; a peer's hunks it names stay whole in another overlay path", file=sys.stderr)
        active -= drop
        restored |= drop


def _unproven_recorded(root: Path, run_id: str, recorded: Sequence[str]) -> set:
    """The run's own recorded paths (`recorded`, from `_own_recorded`) whose own blob no record or object store holds:
    the run's own bytes for them cannot be proven. Never raises."""
    from coordinator_core.ops.dispatch_emit import review_edits

    try:
        have = _own_recorded(root, run_id)
        return {
            review_edits.norm(p) for p in recorded
            if p in have and _recorded_bytes(root, have[p][0], have[p][1]) is None
        }
    except Exception:  # noqa: BLE001 -- an unreadable record proves nothing missing
        return set()


def inseparable_peer_hunks(root: Path, run_id: str, paths: Sequence[str], merged_only: bool = False) -> list[dict]:
    """`[{path, lines, run}]` for each of `paths` the run touched whose worktree carries a peer's hunk the run's own hunks
    cannot be separated from: `_peer_trimmed` keeps a block whole that merges own and peer lines (a coarse block past the
    match bound too, unless `merged_only`), or `checkpoint_own_blobs` withholds the path (not under `merged_only`). `lines` is
    `"a-b"`, `run` the owning peer run id(s). `[]` when none, or on any read failure (a path judged unreadable is never
    named). Never raises."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits

    found: list = []
    try:
        wanted = list(dict.fromkeys(review_edits.norm(p) for p in paths))
        heads = _worktree_heads(root, wanted)
    except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: nothing is named
        print(f"[clean-export] advisory: peer hunks not read ({type(exc).__name__}: {exc}); the zero-run red stays generic", file=sys.stderr)
        return []
    for rel in wanted:
        head = heads.get(rel)
        try:
            tree = (root / rel).read_bytes()
            peers = tuple(co_tenant_owner.peer_hunk_runs(root, rel, exclude_run_id=run_id))
            if head is None or tree == head or not peers:
                continue
            kept: list = []
            _peer_trimmed(root, run_id, rel, head, tree, kept_whole=kept)
            spans = [(a, b) for a, b, kind in kept if kind == "merged" or not merged_only]
            if not spans and not merged_only:
                from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs

                if rel not in checkpoint_own_blobs(root, run_id, [rel])[1]:
                    continue
                from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

                keys = (ohc._key(head), ohc._key(tree))
                spans = [(j1 + 1, j2) for _t, _i1, _i2, j1, j2 in ohc.split_opcodes(*keys)]
        except Exception as exc:  # noqa: BLE001 -- an unreadable side names nothing
            print(f"[clean-export] advisory: peer hunks of {rel} not read ({type(exc).__name__}: {exc}); it is not named inseparable", file=sys.stderr)
            continue
        if spans:
            found.append({
                "path": rel, "lines": f"{min(a for a, _ in spans)}-{max(b for _, b in spans)}", "run": ", ".join(peers),
            })
    return found


def inseparable_detail(found: Sequence[Mapping]) -> str:
    """The `overlay_inseparable` detail for `found` (`inseparable_peer_hunks`): per file, the peer hunk lines, the owning run and the next action."""
    return " | ".join(
        f"{e['path']}: peer hunk lines {e['lines']} (run {e['run']}); next action: land or release that run's hunks, then resume this run"
        for e in found
    )


def _zero_run_red(verdict: OverlayVerdict) -> bool:
    return verdict.red and (verdict.cause == ZERO_RUN_TEST_INFRA or (not verdict.cause and "no test ran" in verdict.detail))


def unresolved_peer_hunk_detail(found: Sequence[Mapping]) -> str:
    """One `unresolved peer hunk: <file> lines <a-b> (run <id>)` clause per entry of `found` (`inseparable_peer_hunks`), `"; "`-joined."""
    return "; ".join(f"unresolved peer hunk: {e['path']} lines {e['lines']} (run {e['run']})" for e in found)


def _list_unresolved_peer_hunks(root: Path, run_id: str, verdict: OverlayVerdict, touched: Sequence[str]) -> OverlayVerdict:
    """`verdict` with the peer hunks `inseparable_peer_hunks` still finds in a run-touched file listed in its detail; unchanged when none."""
    found = inseparable_peer_hunks(root, run_id, touched)
    if not found:
        return verdict
    return replace(verdict, detail=f"{verdict.detail}; {unresolved_peer_hunk_detail(found)}")


def name_inseparable(root: Path, run_id: str, verdict: OverlayVerdict, touched: Sequence[str]) -> OverlayVerdict:
    """`verdict` as cause `OVERLAY_INSEPARABLE` naming the file and peer hunks when it is a zero-run red and a run-touched
    path of `touched` keeps a peer hunk the run's own cannot be separated from; `verdict` unchanged otherwise."""
    if verdict.cause == OVERLAY_INCOMPLETE:
        return _list_unresolved_peer_hunks(root, run_id, verdict, touched)
    if not _zero_run_red(verdict):
        return verdict
    found = inseparable_peer_hunks(root, run_id, touched)
    if not found:
        return verdict
    return replace(verdict, detail=f"{inseparable_detail(found)}: {verdict.detail}", cause=OVERLAY_INSEPARABLE)


def own_delta(root: Path, run_id: str, seed: Sequence[str]) -> tuple:
    """`(paths, overrides)` of `own_delta_detail`."""
    paths, overrides, _excluded = own_delta_detail(root, run_id, seed)
    return paths, overrides


def _live_held(root: Path, run_id: str, paths: Sequence[str]) -> set:
    """The subset of `paths` a live run (`co_tenant_owner.owner_of`, never a recency window) holds uncommitted."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    held: set = set()
    for p in paths:
        try:
            if co_tenant_owner.owner_of(root, p, exclude_run_id=run_id).get("run_id"):
                held.add(p)
        except Exception as exc:  # noqa: BLE001 -- owner unknown: the path keeps today's split
            print(f"[clean-export] advisory: owner of {p} not read ({type(exc).__name__}: {exc}); its sibling hunks are cut", file=sys.stderr)
            continue
    return held


def _byte_lines(data: bytes) -> list:
    """`data` split after each LF only (git's line unit), terminators kept."""
    return re.findall(rb"[^\n]*\n|[^\n]+", data)


def _pin_matches(pin: Mapping, live: Mapping) -> bool:
    """True when `live` has `pin`'s HEAD range and body: the pin's sha is recomputed over the live body under the
    pin's own header, so a foreign hunk above that moved the new side does not unmatch it."""
    keys = ("old_start", "old_len", "new_start", "new_len")
    if live["old_start"] != pin.get("old_start") or live["old_len"] != pin.get("old_len") or live["new_len"] != pin.get("new_len"):
        return False
    if not all(isinstance(pin.get(k), int) for k in keys):
        return False
    from coordinator_core.ops.dispatch_emit import run_add_writes

    text = run_add_writes.format_header(*(pin[k] for k in keys)) + "\n" + live["text"].split("\n", 1)[1]
    return hashlib.sha256(text.encode("utf-8")).hexdigest() == pin.get("sha")


def pinned_overrides(root: Path, run_id: str) -> dict:
    """`{path: bytes}` of HEAD plus exactly the run's pinned hunks, for each path admitted by hunk.

    Each pin is matched to a live hunk of `git diff -U0 HEAD` by content sha and old range (HEAD coordinates, never
    the new-side header) and applied to the HEAD lines from the bottom up; the added lines are the worktree's own
    bytes at the live hunk's new range. The worktree is only read. Raises `HunkPinError` naming path and hunk when a
    pin is unmatched, HEAD or the worktree file is unreadable, or a range does not fit; `{}` when no path is pinned."""
    from coordinator_core.ops.dispatch_emit import review_edits, run_add_writes
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rdir = record_dir(Path(root), run_id)
    except ValueError:
        return {}
    pins = run_add_writes.read_hunk_pins([rdir])
    out: dict = {}
    for raw, pinned in pins.items():
        path = review_edits.norm(raw)
        first = str(pinned[0].get("header") or "?")
        try:
            head = _head_sources(root, [path]).get(path)
        except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: the pinned path is never left at worktree bytes
            raise HunkPinError(path, first, f"HEAD bytes not read ({type(exc).__name__}: {exc})") from exc
        if head is None:
            raise HunkPinError(path, first, "HEAD holds no regular file at the path")
        try:
            work = (Path(root) / path).read_bytes()
        except OSError as exc:
            raise HunkPinError(path, first, f"worktree file not read ({type(exc).__name__}: {exc})") from exc
        res = run_git(["diff", "-U0", "--no-color", "--no-ext-diff", "HEAD", "--", path], cwd=str(root))
        if res.returncode:
            raise HunkPinError(path, first, "live diff against HEAD not read")
        live = run_add_writes.live_hunks(res.stdout)
        chosen = []
        for pin in pinned:
            hit = next((h for h in live if _pin_matches(pin, h)), None)
            if hit is None:
                raise HunkPinError(path, str(pin.get("header") or "?"), "no live hunk has the pinned content and HEAD range")
            chosen.append(hit)
        lines, added = _byte_lines(head), _byte_lines(work)
        for h in sorted(chosen, key=lambda x: x["old_start"], reverse=True):
            at = h["old_start"] if h["old_len"] == 0 else h["old_start"] - 1
            new = added[h["new_start"] - 1:h["new_start"] - 1 + h["new_len"]] if h["new_len"] else []
            if at < 0 or at + h["old_len"] > len(lines) or len(new) != h["new_len"]:
                raise HunkPinError(path, h["header"], "hunk range does not fit the HEAD or worktree lines")
            lines[at:at + h["old_len"]] = new
        out[path] = b"".join(lines)
    return out


def own_delta_detail(root: Path, run_id: str, seed: Sequence[str]) -> tuple:
    """`_own_delta_unpinned` with every hunk-pinned path of the run (`pinned_overrides`) set to HEAD plus exactly its
    pinned hunks and added to `paths`; the pinned bytes win over any other override. Raises `HunkPinError` (an
    `ExportError`) when a pin cannot be applied, never leaving the path at worktree bytes."""
    from coordinator_core.git.call_io_scope import call_io_scope, scope_open

    if not scope_open():
        # invariant: one scope per call, so the per-run owner checks below share one registry read.
        with call_io_scope():
            return own_delta_detail(root, run_id, seed)
    paths, overrides, excluded = _own_delta_unpinned(root, run_id, seed)
    pinned = pinned_overrides(root, run_id)
    if not pinned:
        return paths, overrides, excluded
    return [*paths, *(p for p in pinned if p not in paths)], {**overrides, **pinned}, excluded


def _own_delta_unpinned(root: Path, run_id: str, seed: Sequence[str]) -> tuple:
    """`(paths, overrides, excluded)`: `seed` plus the run's own delta it lacks (the manifest's `review_declared_paths`
    and `_own_written`; the run's whole recorded write set `_own_write_set`, untracked new modules included, joins
    it), and `{path: bytes}` for the paths whose mirror bytes are not their worktree bytes. The overlay is HEAD plus
    the run's own delta:
    - a tracked seed or snapshot-only path the run never declared or wrote whose worktree differs from HEAD is
      overridden to its HEAD blob, a co-tenant's hunk included, unless `own_hunk_overrides` split it;
    - a path the run declared (tracked, worktree differing) or that a peer shares (`peer_hunk_runs`, halted
      included) is overridden to HEAD plus only the run's own hunks; one claims cannot split is HEAD plus every
      worktree block not proven a peer's (`_peer_trimmed`), and keeps its worktree bytes only where that cannot be judged;
    - a dirty shared path a LIVE run holds (`_live_held`) that the split or trim could not separate keeps its worktree
      bytes; one the split or trim separated is never popped back to worktree bytes: it holds HEAD plus only the
      run's own hunks, the live sibling's hunks staying in the worktree, never in the mirror, and named in `excluded`;
    - `excluded` is `{path: peer run ids}` for each path still overridden away from its worktree bytes while a peer
      names it: the named exclusion a verdict reports, so a red absent on the live tree reads overlay-only;
    - an untracked seed path the run neither declared nor snapshotted has no HEAD blob and leaves `paths`;
    - a path the run's own or a `resumed_from` predecessor's `kept.json` / `evicted.json` records is the run's own
      (`_own_recorded`): a worktree absent or at HEAD's bytes takes the recorded blob, a peer-shared tracked path
      only HEAD plus the run's own hunks.
    A path only a peer declares is never added. Never raises. When an own-write source cannot be read, or all
    name no path, a path outside the delta may be the run's own: the HEAD override and the drop are skipped
    (advisory) and it keeps its worktree bytes. The mirror's git HEAD is the clone base and stays stale by
    design; `state.json` holds the advanced tree, so a HEAD that predates the run is not itself a missing-file cause."""
    from coordinator_core.ops.dispatch_emit import review_edits

    have = {review_edits.norm(p) for p in seed}
    unread: list = []

    def read(label: str, source) -> list:
        # One unreadable source never discards what the others name: the run's declared source must not drop to HEAD with it.
        try:
            return list(source())
        except Exception as exc:  # the own delta only widens the seed; an unreadable source never refuses the export
            unread.append(label)
            print(f"[clean-export] advisory: run's own delta not read ({label}: {type(exc).__name__}: {exc}); that source skipped", file=sys.stderr)
            return []

    def manifest_paths() -> list:
        paths = _manifest_declared_paths(measured_rev_record_path(root, run_id).with_name("manifest.json"))
        if paths is None:
            raise OSError("manifest unreadable or carries no review_declared_paths list")
        return paths

    def printed() -> list:
        got = _printed_writes(root, run_id)
        if not got and _prints_unread(root, run_id):
            raise OSError("write prints exist but do not read")
        return got

    manifest = read("manifest", manifest_paths)
    adopted = {review_edits.norm(p) for p in read("adopted draft", lambda: _adopted_draft_paths(root, run_id))}
    own_edits = [*read("own written", lambda: _own_written(root, run_id)), *read("write prints", printed)]
    recorded_own = read("chain kept/evicted blobs", lambda: _own_recorded(root, run_id))
    written = [*own_edits, *recorded_own, *adopted]
    owned = [*manifest, *read("write set", lambda: _own_write_set(root, run_id)), *written]
    edited = {review_edits.norm(p) for p in written}
    snapshot = read("snapshot", lambda: _snapshot_scope(root, run_id))
    extra = [p for p in (*owned, *snapshot) if review_edits.norm(p) not in have]
    if not extra and not seed:
        return list(seed), {}, {}
    try:
        sibling = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
    except Exception as exc:  # peers unknown: only paths the run itself owns join, never a snapshot-only path
        print(f"[clean-export] advisory: peer declarations not read ({type(exc).__name__}: {exc}); own paths only", file=sys.stderr)
        sibling = set()
        snapshot = []
        extra = [p for p in owned if review_edits.norm(p) not in have]
    # The review snapshot measures dirt, it does not declare ownership: a snapshot-only path a peer declared
    # is the peer's and stays at HEAD. A path the run itself declared or wrote stays even when shared.
    declared = {review_edits.norm(p) for p in owned}
    wanted = [p for p in dict.fromkeys(review_edits.norm(p) for p in extra) if p not in sibling or p in declared]
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    def peer_named(p: str) -> bool:
        if p in sibling:
            return True
        try:
            return bool(co_tenant_owner.peer_hunk_runs(root, p, exclude_run_id=run_id))
        except Exception:  # noqa: BLE001 -- peers unknown: the path is not split
            return False

    candidates = list(dict.fromkeys([*(review_edits.norm(s) for s in seed), *wanted]))
    shared = [p for p in candidates if p not in adopted and peer_named(p)]
    try:
        heads = _worktree_heads(root, candidates)
    except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: today's behaviour, no HEAD override
        print(f"[clean-export] advisory: HEAD bytes not read ({type(exc).__name__}: {exc}); shared paths split only", file=sys.stderr)
        heads = None
    def _differs(p: str, head: bytes) -> bool:
        try:
            return (root / p).read_bytes() != head
        except OSError:
            return False

    dirty = {p for p, head in (heads or {}).items() if head is not None and _differs(p, head)}
    same = _same_kept_overrides(root, run_id, shared)
    split_in = [p for p in dict.fromkeys([*shared, *(p for p in candidates if p in declared and p in dirty and p not in adopted)]) if p not in same]
    split = own_hunk_overrides(root, run_id, split_in)
    overrides = {p: split[p] for p in split_in if p in split}
    reached = {review_edits.norm(p) for p in (*seed, *wanted)}
    unsplit = [p for p in shared if p not in split and p not in same]
    trimmed = _peer_trimmed_overrides(
        root, run_id, heads or {}, [p for p in unsplit if p in declared and p in dirty and (heads or {}).get(p) is not None],
    )
    peers_of: dict = {}

    def peer_names(p: str) -> tuple:
        if p not in peers_of:
            try:
                peers_of[p] = tuple(co_tenant_owner.peer_hunk_runs(root, p, exclude_run_id=run_id))
            except Exception:  # noqa: BLE001 -- peers unknown: the path names none
                peers_of[p] = ()
        return peers_of[p]

    live_held = _live_held(root, run_id, [p for p in shared if p in dirty and p in declared])
    restored = _restore_kept_peers(shared, {*trimmed, *overrides} - declared, dirty, peer_names)
    live_held = live_held - {*trimmed, *overrides}
    restored |= live_held
    overrides = {
        **own_recorded_overrides(root, run_id, reached, peer_shared=shared), **_recorded_own_bytes(root, run_id, unsplit),
        **trimmed, **overrides, **same,
    }
    for p in restored:
        overrides.pop(p, None)
    if heads is not None and not unread:
        kept_whole = {n for p in restored - live_held for n in peer_names(p)}
        unproven = _unproven_recorded(root, run_id, recorded_own) - {review_edits.norm(p) for p in (*own_edits, *adopted)}
        head_restore = [
            p for p in shared
            if (
                p in declared and p in dirty and (p not in edited or (p in unproven and p in live_held)) and p not in overrides and heads.get(p) is not None
                and (p in live_held or (peer_names(p) and not kept_whole.intersection(peer_names(p))))
            )
        ]
        images = _base_diff_images(root, run_id, head_restore, declared)
        for p in head_restore:
            image = images.get(p)
            if image is not None and image != heads[p]:
                print(f"[clean-export] advisory: {p} own delta from run base (base-diff)", file=sys.stderr)
                overrides[p] = image
            else:
                overrides[p] = heads[p]
            restored.discard(p)

    if heads is not None:
        dir_entries = [p for p in dict.fromkeys([*(review_edits.norm(x) for x in seed), *declared]) if (root / p).is_dir()]
        if dir_entries:
            try:
                under = [
                    review_edits.norm(p) for p in _expand_dirs(root, dir_entries)
                    if review_edits.norm(p) not in declared and review_edits.norm(p) not in edited and p not in overrides
                ]
                foreign = sorted(_foreign_withheld_only(root, run_id, under, own=owned)) if under else []
                for p, head in (_worktree_heads(root, foreign) if foreign else {}).items():
                    if head is not None:
                        overrides[p] = head
            except Exception as exc:  # noqa: BLE001 -- a directory entry that cannot be expanded cuts nothing extra
                print(f"[clean-export] advisory: directory entries not checked for halted hunks ({type(exc).__name__}: {exc})", file=sys.stderr)

    def excluded() -> dict:
        return {p: list(peer_names(p)) for p in sorted(overrides) if p in dirty and peer_names(p)}

    if heads is None:
        return [*seed, *wanted], overrides, excluded()
    if unread or not any(owned):
        print("[clean-export] advisory: run's own delta incomplete; paths outside it keep their worktree bytes", file=sys.stderr)
        for p in _foreign_withheld_only(root, run_id, [p for p in candidates if p not in declared and p not in overrides], own=owned):
            overrides[p] = heads[p]
        return [*seed, *wanted], overrides, excluded()
    for p in candidates:
        if p in dirty and p not in declared and p not in overrides and p not in restored:
            overrides[p] = heads[p]
    snapshotted = {review_edits.norm(p) for p in snapshot}
    gone = {p for p in have if p in heads and heads[p] is None and p not in declared and p not in snapshotted}
    return [p for p in (*seed, *wanted) if review_edits.norm(p) not in gone], overrides, excluded()


def _adopted_draft_paths(root: Path, run_id: str) -> list:
    """The paths the run's ask adopted as its own draft (`adopted_draft`); their worktree bytes are never split by hunk ownership; `[]` is not an error."""
    from coordinator_core.ops.dispatch_emit.adopted_draft import adopted_paths

    return sorted(adopted_paths(root, run_id))


def _foreign_withheld_only(
    root: Path, run_id: str, paths: Sequence[str], own: Collection[str] = (),
    held: Optional[Mapping[str, str]] = None, holders_out: Optional[dict] = None,
) -> set:
    """The tracked `paths` whose worktree bytes differ from HEAD, that `run_id` never owned (not in `own`, its write
    set, write prints, chain-credited blobs, adopted draft or manifest), and that another still-halted run
    withholds (`land_run.foreign_halted_withheld`): their only difference from HEAD is that run's withheld delta,
    so they take HEAD bytes in the candidate. Provenance, never a refusal: an unreadable own source or hold record
    cuts or keeps nothing extra (advisory). An empty `run_id` has no own paths: every halted holder is foreign.
    `held` is a precomputed `foreign_halted_withheld` answer; `holders_out` receives `{path: holding run id}`."""
    from coordinator_core.ops.dispatch_emit import review_edits
    from coordinator_core.ops.dispatch_emit.land_run import UNREADABLE_HALT_RECORD, foreign_halted_withheld

    wanted = [p for p in dict.fromkeys(str(p).replace("\\", "/") for p in paths) if p]
    try:
        heads = _worktree_heads(root, wanted)
        dirty = []
        for p, head in heads.items():
            try:
                if head is not None and (root / p).read_bytes() != head:
                    dirty.append(p)
            except OSError:
                continue
    except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: nothing is attributed to a peer
        print(f"[clean-export] advisory: foreign withheld paths not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        return set()
    if not dirty:
        return set()
    owned = {review_edits.norm(p) for p in own}
    if run_id:
        sources = (
            ("write set", lambda: _own_write_set(root, run_id)), ("write prints", lambda: _printed_writes(root, run_id)),
            ("chain kept/evicted blobs", lambda: _chain_own_paths(root, run_id)),
            ("adopted draft", lambda: _adopted_draft_paths(root, run_id)),
            ("manifest", lambda: _manifest_declared_paths(measured_rev_record_path(root, run_id).with_name("manifest.json")) or ()),
        )
        for label, source in sources:
            try:
                owned |= {review_edits.norm(p) for p in source()}
            except Exception as exc:  # noqa: BLE001 -- an unreadable own source never refuses the export
                print(f"[clean-export] advisory: own paths not read ({label}: {type(exc).__name__}: {exc})", file=sys.stderr)
    candidates = [p for p in dirty if review_edits.norm(p) not in owned]
    if not candidates:
        return set()
    if held is None:
        try:
            held = foreign_halted_withheld(root, run_id or None, None, candidates)
        except Exception as exc:  # noqa: BLE001 -- the hold cannot be computed: nothing is cut
            print(f"[clean-export] advisory: halted withheld set not read ({type(exc).__name__}: {exc})", file=sys.stderr)
            return set()
    found = {p: rid for p, rid in held.items() if p in candidates and rid != UNREADABLE_HALT_RECORD}
    if holders_out is not None:
        holders_out.update(found)
    return set(found)


def run_own_delta(root: Path, run_id: str, seed: Sequence[str]) -> list:
    """The paths of `own_delta`: `seed` plus the run's own delta it lacks; an adopted-draft path is in it."""
    return own_delta(root, run_id, seed)[0]


def live_seeds(root: Path, seeds: Sequence[str], base_sha: Optional[str]) -> list:
    """`seeds` without the files the run deleted (in `base_sha`'s tree, gone from `root`'s worktree, not
    renamed): a deleted test file is no seed. A seed absent for any other reason stays, so its absence is judged."""
    from coordinator_core.ops.dispatch_emit.landing_dropped_targets import run_deleted_targets_since

    absent = [s for s in seeds if not (root / s).exists()]
    if not absent or not base_sha:
        return list(seeds)
    try:
        gone = set(run_deleted_targets_since(root, _commit_sha(root, base_sha), absent))
    except (ExportError, OSError):
        return list(seeds)
    return [s for s in seeds if s not in gone]


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Verify-stage entry: read the run's `measured-rev.json`, run the overlay over the landing set's test
    seeds and write the verdict. Exit 0 on green, 1 on red, 2 when inconclusive or unmeasured.
    `--export-run -- <argv>` instead runs `argv` in the clean export (HEAD plus the run's own delta: its
    declared paths and the own-written paths `run_own_delta` adds, never a peer's declared path) under
    the mirror lock and exits with its status; a failed export or a timed-out command exits 2 with the cause
    on stderr."""
    global _EXPORT_GUARD
    from coordinator_core.ops.dispatch_emit.landing_reach import seeds_for_landing

    raw = list(sys.argv[1:] if argv is None else argv)
    command: list = []
    if "--" in raw:
        cut = raw.index("--")
        raw, command = raw[:cut], raw[cut + 1:]
    parser = argparse.ArgumentParser(prog="clean_overlay_verify")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument(
        "--export-run", action="store_true",
        help="run the command after `--` in the clean export (HEAD plus the run's declared paths)",
    )
    args = parser.parse_args(raw)
    if not safe_id(args.run_id):
        parser.error(f"--run-id {args.run_id!r} is not a plain run id")
    if args.export_run and not command:
        parser.error("--export-run needs the test command after `--`")
    if command and not args.export_run:
        parser.error("a command after `--` needs --export-run")
    root = Path(args.repo_root).resolve()
    if args.export_run:
        try:
            launchable = resolve_launchable(command[0])
        except LaunchableRefusal as exc:
            print(f"{EXPORT_INFRA_LINE} [launch]: clean export test command did not start: {exc}", file=sys.stderr)
            return 2
        if launchable and win_portability._is_windows():
            command[0] = launchable
    record = measured_rev_record_path(root, args.run_id)
    try:
        measured = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        declared = _manifest_declared_paths(record.with_name("manifest.json"))
        if declared is None:
            print(
                f"no readable measured-rev record ({record}) and no manifest review_declared_paths "
                f"({record.with_name('manifest.json')}) for {args.run_id}: {exc}", file=sys.stderr,
            )
            return 2
        measured = {"paths": declared}
        if not args.export_run:
            from coordinator_core.ops.dispatch_emit.measured_rev import _handler as measure_op

            measured = measure_op({"run_id": args.run_id, "paths": declared}, root)
            if measured.get("refused"):
                print(f"measured-rev from the manifest's declared paths refused: {measured.get('error')}", file=sys.stderr)
                return 2
    paths = measured.get("paths") or []
    if args.export_run:
        overlay_budget = overlay_budget_s(max(len(paths), dirty_path_count(root)))
        _EXPORT_GUARD = guard = _ExportGuard(root, args.run_id, overlay_budget, os.getppid()).start()
        try:
            with _claim_scope():
                delta, overrides = own_delta(root, args.run_id, paths)
                ran = run_in_export(root, args.run_id, delta, command, overrides)
        except CoTenantDependency as exc:
            from coordinator_core.ops.dispatch_emit import co_tenant_owner

            resolved = {**co_tenant_owner.resolve(root, args.run_id, exc), "peer": exc.peer}
            if resolved.get("cause") == _CAUSE_OWN_DELTA:
                print(str(OwnDeltaMissing(args.run_id, exc.peer, exc.symbol)), file=sys.stderr)
                return 2
            line = OWN_FOOTPRINT_UNWRITTEN_LINE if resolved.get("cause") == co_tenant_owner.CAUSE_OWN_FOOTPRINT_UNWRITTEN else CO_TENANT_LINE
            print(f"{line}: {json.dumps(resolved, sort_keys=True)}", file=sys.stderr)
            return 2
        except OwnDeltaMissing as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ExportError as exc:
            stage = OVERLAY_STAGE if overlay_overran(exc) else "export"
            print(f"{EXPORT_INFRA_LINE} [{stage}]: clean export failed: {exc}", file=sys.stderr)
            return 2
        except subprocess.TimeoutExpired as exc:
            print(
                f"{EXPORT_INFRA_LINE} [export]: clean export test command stalled: {exc} "
                f"(window: {EXPORT_RUN_STALL_ENV})", file=sys.stderr,
            )
            return 2
        except OSError as exc:
            print(
                f"{EXPORT_INFRA_LINE} [launch]: clean export test command did not start: "
                f"{type(exc).__name__}: {exc}", file=sys.stderr,
            )
            return 2
        finally:
            guard.stop()
            _EXPORT_GUARD = None
        sys.stdout.write(ran.stdout or "")
        sys.stderr.write(ran.stderr or "")
        zero_run = bool(ran.returncode) and not completed_a_test(f"{ran.stdout or ''}\n{ran.stderr or ''}")
        found = inseparable_peer_hunks(root, args.run_id, delta, merged_only=not zero_run)
        if found:
            print(f"{OVERLAY_INSEPARABLE}: {inseparable_detail(found)}", file=sys.stderr)
            return 2
        return ran.returncode
    sha = overlay_candidate(measured)
    if sha is None:
        print("measured-rev record carries no candidate sha", file=sys.stderr)
        return 2
    _record_child_pid(root, args.run_id)
    measured_at = utc_stamp()
    try:
        landing_seeds = seeds_for_landing(root, paths)
        live = live_seeds(root, landing_seeds, measured.get("base_sha"))
        if landing_seeds and not live:
            verdict = OverlayVerdict("green", "every test seed of the landing set was deleted by the run", ())
        else:
            verdict = verify(
                root, args.run_id, sha, live, base_sha=measured.get("base_sha"), touched=paths,
            )
        outcome = name_peer_owners(name_inseparable(root, args.run_id, verdict, paths), measured)
        written = write_verdict(root, args.run_id, measured, outcome, measured_at)
    finally:
        _release_inflight(root, args.run_id)
    print(f"overlay verdict: {outcome.verdict}")
    if outcome.verdict != "green":
        print(f"detail: {written}")
    if outcome.verdict == ENV_DEFECT:
        print(outcome.detail, file=sys.stderr)
    return {"green": 0, "pre_existing": 0, ENV_DEFECT: 0, "red": 1}.get(outcome.verdict, 2)


if __name__ == "__main__":
    raise SystemExit(main())
