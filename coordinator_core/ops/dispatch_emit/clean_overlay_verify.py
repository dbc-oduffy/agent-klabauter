"""Clean-overlay verify: run a landing set's scoped tests in the live working tree on the current branch (no copy,
clone or mirror). A red in a file the run never touched is attributed to its live owner
(`retest_targeted.classify_real_tree_reds`, `co_tenant_owner`) and is `pre_existing`, never a run failure.

Runs in the workflow verify stage (`python -m coordinator_core.ops.dispatch_emit.clean_overlay_verify
--run-id <run>`), never inside an engine op: it writes `overlay-verdict.json` beside the run's `measured-rev.json`,
keyed to the landing set's blob shas and the base sha. `dispatch.land_run` only calls `check_verdict`: a file read, plus one
`git diff --name-only` when the base advanced. `--export-run -- <argv>` runs a test command in the working tree."""

from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import importlib.util
import itertools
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

from coordinator_core import pyresolve, run_scratch, temp_layout
from coordinator_core.git.run import _git_exe, run_git
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import own_delta_index, repo_gate_env, verify_red_detail
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.halt_remedy_class import PACK_READ_STALL_HALT_KIND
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
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_SPARSE_EXCLUDE = tuple(home_rel(k) + "/" for k in ("warp", "plan-blitz", "queue-grind", "cross-repo")) + ("archive/",)
_LS_TREE_ARGV_CHARS = 16000
_GITLINK_MODE = "160000"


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
    `ZERO_RUN_TEST_INFRA` when every outcome was a setup error (`pack-read-stall` when a pack read deadline
    raised it), else `""`. `red_details` is one `node_id`/`exception_type`/`tail` record per `failing` id;
    `leg_env` records the last pytest launch's environment (empty when none launched) and `env_mismatch` its
    unexpected differences from the host; `red_class` is `classify_red_verdict`'s answer. `guard_refusal` is the verbatim text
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
    red_details: tuple = ()
    leg_env: dict = field(default_factory=dict)
    env_mismatch: tuple = ()
    red_class: str = ""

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
    every `finally`. No wall on the child."""

    def __init__(self, root: Path, run_id: str, deadline_s: float, parent_pid: int) -> None:
        self.root, self.run_id, self.deadline_s, self.parent_pid = root, run_id, deadline_s, parent_pid
        self.command: tuple = ()
        self.phase = ""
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
                + (f"; phase: {self.phase}" if self.phase else "")
                + (f"; command: {shlex.join(self.command)}" if self.command else "")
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
        _note_child_priority(proc.pid)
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
    _note_child_priority(proc.pid)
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
MIRROR_WHOLE_TREE_REASON = "mirror worktree of HEAD (tests import from the whole repo)"
_WHOLE_TREE_READS: list = []
_CHILD_PRIORITIES: dict = {}


def _note_child_priority(pid: int) -> None:
    """Record the live child's CPU priority, read back, for the scan report."""
    from coordinator_core.testing.scan_report import read_priority

    _CHILD_PRIORITIES.setdefault(read_priority(pid), None)


def _carried_names(root: Path, names: Collection[str]) -> frozenset:
    """The subset of `names` the repo carries as a directory component or a `.py` stem at any depth.

    Asks the index only, with a pathspec per name. The untracked listing walks the working tree whatever the
    pathspec, so it runs only when no name is tracked, and is recorded in `_WHOLE_TREE_READS`. A git failure
    (exception, non-zero exit, timeout) returns every name as carried: nothing is reported missing on a guess."""
    wanted = sorted(set(names))
    specs = [spec for n in wanted for spec in (f":(glob)**/{n}.py", f":(glob)**/{n}/**")]

    def listing(*flags: str) -> Optional[list]:
        try:
            done = run_git(["ls-files", "-z", *flags, "--", *specs], cwd=str(root), timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.timed_out or done.returncode != 0:
            return None
        return [p for p in done.stdout.split("\0") if p]

    def found_in(paths: Sequence[str]) -> frozenset:
        hit: set = set()
        for path in paths:
            parts = path.split("/")
            hit.update(n for n in wanted if n in parts[:-1] or parts[-1] == f"{n}.py")
        return frozenset(hit)

    tracked = listing("--cached")
    if tracked is None:
        return frozenset(wanted)
    carried = found_in(tracked)
    if carried or not wanted:
        return carried
    _WHOLE_TREE_READS.append(f"untracked lookup of {', '.join(wanted)}")
    untracked = listing("--others", "--exclude-standard")
    return frozenset(wanted) if untracked is None else found_in(untracked)


def _print_scan_report(declared: Sequence[str], needs: Sequence[str], whole_tree: Sequence[str]) -> None:
    """One `scan_report.render` line on stderr: what the check read, what it needs, why any read was whole-tree."""
    from coordinator_core.testing.scan_report import render

    priority = ", ".join(_CHILD_PRIORITIES) or None
    print(render("clean-overlay-verify", declared, needs, "; ".join(dict.fromkeys(whole_tree)) or None, priority), file=sys.stderr)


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
    return [] if _carried_names(root, names) else sorted(names)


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
_RAISED_OR_INTERNAL_RE = re.compile(r"^(?:E\s|INTERNALERROR>)")


def zero_run_cause(output: str) -> str:
    """The cause of a run that completed no test: `pack-read-stall` when a raised-exception line of `output`
    names a pack read deadline, else `ZERO_RUN_TEST_INFRA`. Quoted source lines do not count."""
    from coordinator_core.git.git_objects import PACK_READ_STALLED_ADVISORY

    marks = ("PackReadDeadline", "PackReadStalled", PACK_READ_STALLED_ADVISORY)
    for line in output.splitlines():
        if _RAISED_OR_INTERNAL_RE.match(line) and any(m in line for m in marks):
            return PACK_READ_STALL_HALT_KIND
    return ZERO_RUN_TEST_INFRA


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


def _ls_tree(dest: Path, sha: str, paths: Sequence[str]) -> list:
    """`(path, mode, oid)` of each of `paths` that is a blob under `sha`'s tree; gitlinks are left out. One
    `ls-tree -r -z` per `_LS_TREE_ARGV_CHARS` of pathspec. `ExportError` when git fails."""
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
            raise ExportError(f"ls-tree {sha[:12]} failed: {out.stderr.strip()[-_OUTPUT_TAIL:]}")
        for rec in out.stdout.split("\0"):
            head, tab, path = rec.partition("\t")
            fields = head.split()
            if tab and len(fields) == 3 and fields[1] == "blob":
                found.append((path, fields[0], fields[2]))
    return found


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


def _timeout_error(exc: subprocess.TimeoutExpired, step: str = "") -> ExportError:
    """A timed-out export step as the `ExportError` naming it: the `step`, with
    the budget and where that budget comes from."""
    budget = float(exc.timeout) if isinstance(exc.timeout, (int, float)) else None
    where = f" in step {step}" if step else ""
    err = ExportError(f"clean export timed out after {_timeout_text(exc)}{where} ({budget_source(budget)}): {exc}")
    cmd = exc.cmd if isinstance(exc.cmd, str) else " ".join(str(a) for a in (exc.cmd or ()))
    #: the named flag a consumer reads instead of a bare zero-test result
    err.export_unavailable = {"step": step, "command": cmd,
                              "timeout_s": budget}
    return err


@contextmanager
def clean_export(
    root: Path, run_id: str, paths: Sequence[str], leg: LegHook = _no_leg, argv: Sequence[str] = (),
    overrides: Optional[Mapping[str, bytes]] = None, members: Sequence[str] = (), targeted_only: bool = False,
    fill: Optional[dict] = None,
) -> Iterator[Path]:
    """Yield `root`, the live worktree on the current branch: no copy, clone or overlay is made. The declared
    `paths` are validated (`ExportError` on an absolute or escaping path); every other argument is accepted for
    caller compatibility and unused. A `fill` dict receives `full` True."""
    _declared(paths)
    if fill is not None:
        fill["full"] = True
    yield root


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
        declared = frozenset(run_write_set_full(root, run_id, "", peer_held=False)[0]) | frozenset(in_run_widen.widened_paths(record_dir(root, run_id)))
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
    written = [p for p in dict.fromkeys([*printed, *journaled]) if p and not p.startswith("scratch/")]
    ignored = _ignored_untracked(root, written)
    return [p for p in written if p not in ignored]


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

        chain = _own_chain_ids(root, run_id)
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
    except (ExportError, OSError, subprocess.SubprocessError):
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
    """The run's own write-set paths (`_own_write_set`, `_printed_writes`, plus the resumed chain's `_chain_own_paths`) that are files in the worktree,
    absent from HEAD (untracked or staged-new) and from `sha`'s tree: new modules and tests the candidate commit
    does not carry, which reach the mirror only as overlay. A path HEAD holds is never named (a peer's dirty hunks stay at HEAD),
    nor a peer's untracked file the run did not write. [] with no run id or no readable write set."""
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
    except (ExportError, OSError, subprocess.SubprocessError):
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
    copy holds HEAD's bytes counts too: the mirror dropped the run's edit. A path HEAD already holds as the run's
    own record (`_own_paths_split`'s already-landed side) is never missing. [] with no run id."""
    return _own_paths_split(root, dest, run_id)[0]


def _own_paths_split(root: Path, dest: Path, run_id: str) -> tuple:
    """`(missing, already_landed)`: `already_landed` holds the paths `own_paths_missing` would otherwise name
    whose HEAD blob is the run's own recorded blob (an earlier commit of the run landed them), or that sit under
    `co_declared_settle.PER_RUN_ARTIFACT_DIRS` (a run's delivery note) and that HEAD holds."""
    if not run_id:
        return [], []
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import run_write_prints

    deleted = {p for p, blob in (run_write_prints.read(root, run_id) or {}).items() if blob is None}
    owned = [
        rel for rel in dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id), *sorted(_chain_own_paths(root, run_id))])
        if rel and rel not in deleted and not rel.endswith("/") and not rel.startswith(("scratch/", "/", *_SPARSE_EXCLUDE))
        and ".." not in PurePosixPath(rel).parts and not PureWindowsPath(rel).drive and not (root / rel).is_dir()
    ]
    if not owned:
        return [], []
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
    if not missing:
        return [], []
    landed = _run_landed_blobs(measured_rev_record_path(root, run_id).parent)
    from coordinator_core.ops.dispatch_emit.co_declared_settle import PER_RUN_ARTIFACT_DIRS

    done = [
        rel for rel in missing
        if rel in at_head and (rel.startswith(PER_RUN_ARTIFACT_DIRS) or _same_blob_content(root, landed.get(rel), at_head[rel][1]))
    ]
    return [rel for rel in missing if rel not in done], done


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
                data = _recorded_own_untracked(root, owner_of(target), target)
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
                    recorded = _recorded_own_untracked(root, owner_of(target), target) if heads[target] is None else None
                    if recorded is not None and name in _defined_names(recorded):
                        continue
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


def _recorded_own_untracked(root: Path, run_id: str, rel: str) -> Optional[bytes]:
    """Bytes of an own untracked module from the blob the run chain's `withheld-own-delta.json` records for it,
    the run's own record first; `None` when no record names it or the blob is unreadable. Never raises."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

        chain = _own_chain_ids(root, run_id)
        blob = next((b for b in (recorded_own_delta(root, name).get(rel) for name in chain) if b), None)
        obj = read_object(resolve_git_common_dir(root), blob) if blob else None
        return obj[1] if obj is not None and obj[0] == "blob" else None
    except Exception:  # noqa: BLE001 -- an unreadable record leaves the module absent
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


def _host_parity(env: dict) -> dict:
    """`env` with every key outside `ISOLATION_KEYS` put back to its `os.environ` value, or dropped when the
    host lacks it."""
    fold = str.upper if os.name == "nt" else str
    keep = {fold(k) for k in ISOLATION_KEYS}
    out = {k: v for k, v in env.items() if fold(k) in keep}
    out.update({k: v for k, v in os.environ.items() if fold(k) not in keep})
    return out


def _pytest_env(
    tmp: Path, dest: Path, selection: Sequence[str], *, root: Optional[Path] = None, expected: Optional[set] = None,
) -> dict:
    """The mirror env of a pytest child: depth-stamped and per-run tmp. `OSError` naming the refusal when the
    nesting depth or a selection that collects the calling test forbids the spawn. With `root` (the live repo)
    the repo's declared gate env is applied last; `RepoGateEnvRefused` propagates. An `expected` set receives
    the keys the leg is meant to differ from the host in."""
    refusal = spawn_depth.refusal_for_spawn(os.environ) or spawn_depth.selection_includes_spawner(
        selection, os.environ, str(dest)
    )
    if refusal:
        raise OSError(refusal)
    env = _host_parity(_mirror_env(spawn_depth.child_env(scoped_pytest.tmp_env(os.environ, tmp)), dest))
    if expected is not None:
        expected.update(ISOLATION_KEYS)
    if root is not None:
        gated = repo_gate_env.gate_env_for(env, root, _gate_python(root))
        if expected is not None:
            expected.update(k for k in {*env, *gated} if env.get(k) != gated.get(k))
        env = gated
    return {**env, **_child_scratch_pins(tmp)}


def _child_scratch_pins(tmp: Path) -> dict:
    """invariant: the child's scratch and build roots sit inside the run's `tmp` from interpreter start."""
    pins: dict = {}
    for kind, pin_env in ((run_scratch.SCRATCH, run_scratch.SCRATCH_PIN_ENV), (run_scratch.BUILD, run_scratch.BUILD_PIN_ENV)):
        path = str(Path(tmp) / "child-scratch" / kind)
        pins[run_scratch.root_env_name(kind)] = path
        pins[pin_env] = path
    return pins


#: Env keys the leg sets on purpose; every other key reaches the pytest child as the host has it.
ISOLATION_KEYS = frozenset({
    "PYTHONPATH", pyresolve.ENGINE_ROOT_ENV, "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "PYTEST_ADDOPTS",
    "TEMP", "TMP", "TMPDIR",
    spawn_depth.ENV_KEY, spawn_depth.CURRENT_TEST_KEY, spawn_depth.COUNTED_KEY, *spawn_depth.BLAS_THREAD_KEYS,
    run_scratch.root_env_name(run_scratch.SCRATCH), run_scratch.SCRATCH_PIN_ENV,
    run_scratch.root_env_name(run_scratch.BUILD), run_scratch.BUILD_PIN_ENV,
})


EXPORT_RUN_STALL_ENV = "COORDINATOR_EXPORT_RUN_STALL_S"


def _silent_exit_line(argv: Sequence[str], returncode: int) -> str:
    """The stderr line for a child that exited nonzero with no output: names its argv and its exit or signal."""
    how = f"killed by signal {-returncode}" if returncode < 0 else f"exit {returncode}"
    return f"{EXPORT_INFRA_LINE} [run]: clean export test command ended with no output ({how}): {shlex.join(list(argv))}"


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
                            # trap: `skip` reads the run records; most candidates (stdlib names x anchors) are no file at all
                            if not (root / cand).is_file():
                                continue
                            seen.add(cand)
                            if skip is not None and skip(cand):
                                continue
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
    sources = [
        p.replace("\\", "/") for p in touched
        if p.endswith(".py") and not _is_test_path(p.replace("\\", "/"))
    ]
    stems = sorted(
        {PurePosixPath(p).stem for p in sources} - {"__init__", "__main__", "conftest"}
    )
    stems = [s for s in stems if re.fullmatch(r"[A-Za-z0-9_]+", s)]
    if not stems:
        return seeds, ""
    # An importer names the module on an import line; a bare word elsewhere (a comment, a string) is no importer.
    argv = [
        _git_exe(), "grep", "-l", "-z", "-w", "-E",
        "-e", r"^[[:space:]]*(from|import)[[:space:]].*(" + "|".join(stems) + ")",
        "-e", r"^[[:space:]]+(" + "|".join(stems) + r"),?[[:space:]]*(#.*)?$",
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
    source_dirs = [PurePosixPath(p).parent.parts for p in sources]

    def nearness(name: str) -> int:
        parts = PurePosixPath(name).parent.parts
        return -max((sum(1 for _ in itertools.takewhile(lambda ab: ab[0] == ab[1], zip(parts, d))) for d in source_dirs), default=0)

    kept = sorted(extra, key=lambda n: (nearness(n), n))[:IMPORTER_CAP]
    note = f"importer cap {IMPORTER_CAP}: {len(extra) - len(kept)} importing test file(s) not run" if len(extra) > len(kept) else ""
    return (*seeds, *kept), note


def collecting_paths(output: str) -> tuple:
    """The distinct paths of `output`'s `ERROR collecting <path>` sections, in order, as posix strings."""
    found = (n.strip().replace("\\", "/") for n in _COLLECTING_RE.findall(output.replace("\r\n", "\n")))
    return tuple(dict.fromkeys(found))


def outside_collection_paths(output: str, touched: Collection[str]) -> tuple:
    """The `ERROR collecting` paths of `output` that are not in `touched` (the run's write set and its seed files)."""
    have = {t.replace("\\", "/") for t in touched}
    return tuple(p for p in collecting_paths(output) if p not in have)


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
    """Scratch segment of the overlay holder and its identity log: `<repo>.overlay`, kept out of
    `<scratch_root>/<repo>/`, which the consumer repo itself sweeps."""
    return (re.sub(r"[^A-Za-z0-9_.-]", "-", Path(root).resolve().name) or "repo") + ".overlay"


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
    if mark.get("pid") != me or (recorded and now and now.isdigit() and recorded != now):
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


def _reclaiming_lost_holder(root: Path, run_id: str, run_dirs: list, launch: Callable) -> tuple:
    """`(result, lost_twice)`: `launch(holder, basetemp, tmp, marks)` under the holder `run_dirs[-1]`, run once more
    under a fresh holder (appended to `run_dirs`) when the claim was lost while pytest was live, whatever pytest
    returned or raised. `launch` appends each spawn mark to `marks` right before spawning and returns
    `(result, gap)`. `lost_twice` is both gaps when the re-run lost its holder too, else `()`; a launch that
    raised with its holder lost gives the exception as `result`, one that raised otherwise raises."""
    gaps: list = []
    while True:
        holder = run_dirs[-1]
        marks: list = []
        try:
            result, gap = launch(holder, holder / "bt", holder / "tmp", marks)
        except (OSError, subprocess.SubprocessError) as exc:
            gap = _post_exit_gap(holder, marks[-1]) if marks else ""
            if not gap:
                raise
            result = exc
        if not gap:
            return result, ()
        _identity_record(root, run_id, "post_exit")({**run_scratch.identity("post_exit_gap", holder), "gap": gap})
        gaps.append(gap)
        if len(gaps) == 2:
            return result, tuple(gaps)
        run_dirs.append(_claim_run_dirs(root, run_id)[0])


def _lost_detail(gaps: Sequence[str]) -> str:
    return f"infrastructure: {CLAIM_LOST_CAUSE}: {gaps[0]}; lost again on the retry: {gaps[1]}"


def _lost_tail(result: object) -> str:
    """The bounded output of a lost launch: the process's streams, or the text of the exception it raised."""
    if isinstance(result, subprocess.CompletedProcess):
        return (result.stdout + result.stderr).strip()[-_OUTPUT_TAIL:]
    return str(result)[-_OUTPUT_TAIL:]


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


def _pytest_argv(root: Path, dest: Path, basetemp: Path, targets: Sequence[str],
                 marker: Optional[str] = None, *, python: Optional[str] = None) -> list:
    """`--rootdir` is the symlink-resolved mirror: pytest roots node ids at the realpath of each test file, so a
    rootdir behind a symlink (macOS /var -> /private/var) loses the prefix match and every id becomes a file-less
    `../../..::name`. Every flag precedes `--rootdir`; the targets follow `--basetemp`. `marker` replaces the tier
    `-m` expression (the empty string selects every marker). Never a worker count above 0: when xdist is importable
    `-n 0` overrides a consumer addopts `-n`; `-p no:xdist` would make that addopts an unrecognized argument."""
    py = python or _gate_python(root)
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


def _own_blob_text(root: Path, post: str, rel: str) -> Optional[str]:
    """`rel` as the run's own candidate `post` holds it, None when that blob cannot be read."""
    shown = _run([_git_exe(), "show", f"{post}:{rel}"], root, export_step_timeout_s())
    return shown.stdout if shown.returncode == 0 else None


def _own_blob_test_ids(rel: str, own: str, live: str) -> Optional[list]:
    """The node ids of every test the run's own blob `own` of `rel` holds, when the live file `live` (carrying
    a peer's uncommitted hunks) still holds each of them; else None, meaning run the whole file. The diff's
    line numbers are the own blob's, so they cannot select tests in `live`; the own blob's whole test set can."""
    own_spans, live_spans = _test_spans(own), _test_spans(live)
    if not own_spans or live_spans is None:
        return None
    present = {name for name, _a, _b in live_spans}
    names = [name for name, _a, _b in own_spans]
    return [f"{rel}::{n}" for n in names] if present.issuperset(names) else None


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
        own = _own_blob_text(root, post, rel)
        if own is not None and own.replace("\r\n", "\n") != source.replace("\r\n", "\n"):
            ids = _own_blob_test_ids(rel, own, source)
        else:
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


def _peer_attributed_reds(root: Path, run_id: str, output: str, tmp: Path) -> frozenset:
    """The failing node ids of `output` that `retest_targeted.classify_real_tree_reds` attributes to a peer's
    uncommitted dirt in the working tree (none names a run write); `frozenset()` when the log cannot be written
    or the run has no recorded write set: ownership is never granted away without a record."""
    from coordinator_core.ops.dispatch_emit import retest_targeted

    write_set = sorted({*_own_write_set(root, run_id), *_printed_writes(root, run_id)}) if run_id else []
    if not write_set:
        return frozenset()
    try:
        log = tmp / "verify-reds.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(output, encoding="utf-8", errors="replace", newline="\n")
        return frozenset(retest_targeted.classify_real_tree_reds(log, root, write_set)[1])
    except OSError:
        return frozenset()


def _observe_launch(observed: dict, argv: Sequence[str], cwd: Path, basetemp: Path, env: Mapping, expected: set) -> None:
    """Record the facts of a pytest launch in `observed`; the env is the one `_run` hands the child."""
    observed.update(
        interpreter=str(argv[0]), cwd=str(cwd), basetemp=str(basetemp), env={**env, "PYTHONUNBUFFERED": "1"},
        expected=expected,
    )


def _real_tree_verdict(
    root: Path, run_id: str, seeds: Sequence[str], marker: Optional[str], source: str, launched: Sequence[str],
    observed: Optional[dict] = None,
) -> Optional[OverlayVerdict]:
    """The verdict of `seeds` run in the live worktree `root`, for an overlay that ran zero tests because it
    could not import `source`, a peer's uncommitted module (never carried into the mirror or the commit). Reds
    are classified by `retest_targeted.classify_real_tree_reds`: green when none, "red" naming the run's own
    reds, "pre_existing" (the landing's non-blocking token) when every red is attributed to a peer: a foreign
    verdict by attribution, not measured at base, and its detail says so. `None` when the real tree ran no
    test either (a genuine infra failure keeps the overlay's own verdict) or could not be launched. A holder lost
    while pytest was live is re-run once; lost twice is "inconclusive" `CLAIM_LOST_CAUSE`, never `None`."""
    from coordinator_core.ops.dispatch_emit import retest_targeted

    run_dirs: list = [_claim_run_dirs(root, run_id)[0]]
    argvs: list = []

    def launch(holder: Path, basetemp: Path, tmp: Path, marks: list) -> tuple:
        argv = _pytest_argv(root, root, basetemp, seeds, marker)
        _ensure_run_dirs(holder)
        marks.append(_record_holder_mark(root, holder, run_id, "real_tree_spawn"))
        argvs.append(shlex.join(argv))
        expected: set = set()
        env = _pytest_env(tmp, root, seeds, root=root, expected=expected)
        if observed is not None:
            _observe_launch(observed, argv, root, basetemp, env, expected)
        done = _run_pytest_retrying(argv, root, env)
        return done, _post_exit_gap(holder, marks[-1])

    try:
        ran, lost_twice = _reclaiming_lost_holder(root, run_id, run_dirs, launch)
        if lost_twice:
            return OverlayVerdict(
                "inconclusive", f"{_lost_detail(lost_twice)}: {_lost_tail(ran)}", tuple(seeds),
                argv=(*launched, *argvs), cause=CLAIM_LOST_CAUSE,
            )
        text = ran.stdout + ran.stderr
        if observed is not None:
            observed["output"] = text
        if not completed_a_test(text):
            return None
        log = run_dirs[-1] / "tmp" / "real-tree.log"
        log.write_text(text, encoding="utf-8", errors="replace", newline="\n")
        own, foreign = retest_targeted.classify_real_tree_reds(
            log, root, sorted({*_own_write_set(root, run_id), *_printed_writes(root, run_id)}),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        for run_dir in run_dirs:
            _finish_holder(run_dir, root, run_id, "real_tree_verdict")
    argv_all = (*launched, *argvs)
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
    observed: dict = {}
    outcome = _verify_seeds(root, run_id, candidate_sha, kept, base_sha, leg, touched, marker, observed)
    outcome = _with_observed(outcome, observed)
    return replace(outcome, **named) if found else outcome


def _with_observed(outcome: OverlayVerdict, observed: Mapping) -> OverlayVerdict:
    """`outcome` with the leg's environment against this host's, and a record per failing id, from what the
    launches left in `observed`; unchanged when no pytest launched."""
    if "env" not in observed:
        return outcome
    record = verify_red_detail.leg_env(
        observed["interpreter"], observed["cwd"], observed["basetemp"], observed["env"], os.environ,
        verify_red_detail.plugins_of(observed["interpreter"]), observed["expected"],
    )
    return replace(
        outcome, leg_env=record,
        env_mismatch=verify_red_detail.env_mismatch(record, sys.executable, verify_red_detail.plugins_of(sys.executable)),
        red_details=verify_red_detail.red_details(observed.get("output", ""), outcome.failing) if outcome.failing else (),
    )


def _verify_seeds(
    root: Path, run_id: str, candidate_sha: str, seeds: Sequence[str], base_sha: Optional[str] = None,
    leg: LegHook = _no_leg, touched: Sequence[str] = (), marker: Optional[str] = None, observed: Optional[dict] = None,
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
    not cause it. A test file that fails to collect is red. A pytest whose holder was lost while it was live is
    re-run once in a fresh holder; a second loss of the seeds, or of the shard after passing seeds, is
    "inconclusive" `CLAIM_LOST_CAUSE`. Never raises: a setup
    failure, a busy mirror, a timeout or a run that collected nothing is "inconclusive". `leg(name)` is a
    context-manager factory entered around the "pytest" leg and may yield a dict to receive `files_written` (see `overlay_verify_measure`); the
    default is a no-op. An `observed` dict receives the last launch's facts and the output behind the verdict."""
    observed = {} if observed is None else observed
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
    shard_lost_twice: tuple = ()
    try:
        with clean_export(root, run_id, ()) as dest:
            sha = _commit_sha(root, candidate_sha)
            gone = own_paths_missing(root, dest, run_id)
            if gone:
                return OverlayVerdict(
                    "inconclusive", f"{CAUSE_OWN_DELTA_MISSING}: {', '.join(gone)}", seeds,
                    cause=CAUSE_OWN_DELTA_MISSING,
                )
            own_overlay: list = []
            picked, scan_note = _with_importers(
                dest, seeds, touched, None,
                skip=lambda names: {
                    *_foreign_untracked_among(root, run_id, names, touched),
                    *(_foreign_withheld_only(root, run_id, names, own=touched) if run_id else ()),
                },
            )
            extras = picked[len(seeds):]
            run_seeds = narrow_touched_tests(root, dest, base_sha, sha, seeds, touched)
            run_dirs.append(_claim_run_dirs(root, run_id)[0])
            shard_note = ""
            shard: Optional[subprocess.CompletedProcess] = None

            def seeds_launch(holder: Path, basetemp: Path, tmp: Path, marks: list) -> tuple:
                nonlocal in_seeds
                expected: set = set()
                env = _pytest_env(tmp, dest, [*run_seeds, *extras], root=root, expected=expected)
                in_seeds = True
                _ensure_run_dirs(holder)
                _require_claim(holder, basetemp, tmp)
                marks.append(_record_holder_mark(root, holder, run_id, "seeds_spawn"))
                argv = _pytest_argv(root, dest, basetemp, run_seeds)
                launched.append(shlex.join(argv))
                _observe_launch(observed, argv, dest, basetemp, env, expected)
                done = _run_pytest_retrying(argv, dest, env)
                gap = _post_exit_gap(holder, marks[-1])
                if gap:
                    return done, gap
                done = _settle_empty_collection(root, dest, basetemp, run_seeds, seeds, env, done)
                in_seeds = False
                gap = _post_exit_gap(holder, marks[-1])
                if gap:
                    return done, gap
                done, again = _rerun_tier_deselected(root, dest, basetemp, run_seeds, env, done, marker)
                if again:
                    launched.append(shlex.join(again))
                return done, _post_exit_gap(holder, marks[-1])

            def shard_launch(holder: Path, basetemp: Path, tmp: Path, marks: list) -> tuple:
                expected: set = set()
                env = _pytest_env(tmp, dest, [*run_seeds, *extras], root=root, expected=expected)
                _ensure_run_dirs(holder)
                _require_claim(holder, basetemp, tmp)
                marks.append(_record_holder_mark(root, holder, run_id, "shard_spawn"))
                argv = _pytest_argv(root, dest, basetemp, extras)
                launched.append(shlex.join(argv))
                _observe_launch(observed, argv, dest, basetemp, env, expected)
                done = _run_pytest_retrying(argv, dest, env)
                gap = _post_exit_gap(holder, marks[-1])
                if gap:
                    return done, gap
                done, again = _rerun_tier_deselected(root, dest, basetemp, extras, env, done, marker)
                if again:
                    launched.append(shlex.join(again))
                return done, _post_exit_gap(holder, marks[-1])

            with leg("pytest"):
                ran, seeds_lost_twice = _reclaiming_lost_holder(root, run_id, run_dirs, seeds_launch)
                if seeds_lost_twice:
                    return OverlayVerdict(
                        "inconclusive", f"{_lost_detail(seeds_lost_twice)}: {_lost_tail(ran)}", seeds,
                        argv=tuple(launched), cause=CLAIM_LOST_CAUSE,
                    )
                in_seeds = False
                if extras:
                    shard_note = f"importer shard timed out: {len(extras)} file(s) unverified"
                    try:
                        done, shard_lost_twice = _reclaiming_lost_holder(root, run_id, run_dirs, shard_launch)
                        shard = done if isinstance(done, subprocess.CompletedProcess) else None
                        shard_note = ""
                        if shard_lost_twice and shard is None:
                            shard_note = (
                                f"importer shard did not complete ({type(done).__name__}, infrastructure: {CLAIM_LOST_CAUSE}: "
                                f"{shard_lost_twice[1]}): {len(extras)} file(s) unverified"
                            )
                    except PytestStalled as exc:
                        shard_note = f"importer shard stalled: {len(extras)} file(s) unverified ({exc})"
                    except subprocess.TimeoutExpired:
                        pass
                    except (OSError, subprocess.SubprocessError) as exc:
                        shard_note = f"importer shard did not complete (infrastructure, {type(exc).__name__}: {exc}): {len(extras)} file(s) unverified"
            run_holder = run_dirs[-1]
            tmp = run_holder / "tmp"
            shard_gap = shard_lost_twice[1] if shard_lost_twice else ""
            lost = shard_gap or _claim_gap(run_holder, run_holder / "bt", tmp)
            seeds_lost = "" if shard_gap else lost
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
            if lost and not shard_gap:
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
            observed["output"] = full
            notes = "; ".join(n for n in (_overlaid_note(own_overlay), scan_note, shard_note) if n)
            bad = [r for r in runs if r.returncode != 0 and not hygiene_only_exit(r.returncode, r.stdout + r.stderr)]
            if shard_lost_twice and not bad:
                return OverlayVerdict(
                    "inconclusive",
                    f"{_lost_detail(shard_lost_twice)}; importer shard did not complete"
                    f"{'' if shard is None else f' (pytest exit {shard.returncode})'}: {len(extras)} file(s) unverified: "
                    f"{', '.join(extras)}: {_lost_tail(ran)}",
                    seeds, argv=tuple(launched), cause=CLAIM_LOST_CAUSE,
                )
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
                if pin.source != SOURCE_KEY and not seeds_lost and any(guard_exit(r.returncode, r.stdout + r.stderr) for r in bad):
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
                at_base = _peer_attributed_reds(root, run_id, full, tmp)
                if not frozenset(ids) <= at_base:
                    from coordinator_core.ops import test_leg_run

                    landing = test_leg_run.failing_at_commit(root, ids, sha, TEST_TIMEOUT_S, own=owned)
                    if landing is not None:
                        dirt = [i for i in ids if i not in landing]
                        ids = tuple(sorted(landing))
                        if dirt:
                            tail = f"red only with uncommitted edits of others, green at the landing's bytes: {', '.join(dirt)}: {tail}"
                        if not ids:
                            return OverlayVerdict("green", tail, seeds, argv=tuple(launched), summaries=summaries)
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
        real: dict = {}
        fallback = _real_tree_verdict(root, run_id, live_seeds, marker, foreign_src, argv, real) if live_seeds else None
        if fallback is not None:
            observed.update(real)
            if unclaimed:
                names = ", ".join(sorted({s.split("::", 1)[0] for s in unclaimed}))
                fallback = replace(
                    fallback, detail=f"unclaimed dirty test file(s) kept out of the real-tree run (mirror blob only): {names}; {fallback.detail}",
                )
            return fallback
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
        if (seeds_lost and zero_ran) or (not ids and not collected):
            named = "; ".join(p for p in (f"claim_lost: {seeds_lost}" if seeds_lost else "", _infra_error_line(full)) if p)
            return OverlayVerdict(
                "red",
                "; ".join(p for p in (
                    "infrastructure: " + (named or "pytest ended with no failed test id"),
                    "no test ran" if zero_ran else "", process_facts(bad[0], dest, seeds), tail,
                ) if p),
                seeds, failing=ids, argv=argv, summaries=summaries,
                cause=zero_run_cause(full) if zero_ran else ZERO_RUN_TEST_INFRA,
            )
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ruled_pre_existing_ids

        ruled_ids = ruled_pre_existing_ids(root, run_id, ids) if ids else frozenset()
        if ids and frozenset(ids) <= at_base | at_head | ruled_ids and completed_a_test(full):
            where = " or ".join(
                p for p in (
                    "is attributed to a live peer's uncommitted dirt in the working tree (not measured at base)" if at_base else "",
                    f"is ruled pre_existing by the EM ({', '.join(sorted(ruled_ids))})" if ruled_ids else "",
                ) if p
            )
            return OverlayVerdict(
                "pre_existing", f"every failing test also {where}: {', '.join(ids)}: {tail}", seeds,
                failing=ids, argv=argv, summaries=summaries,
            )
        setup = infra or first_setup_error(full)
        body = f"test collection failed: {tail}" if collected else tail
        zero = not completed_a_test(full)
        facts = process_facts(bad[0], dest, seeds) if zero else ""
        stalled = zero and zero_run_cause(full) == PACK_READ_STALL_HALT_KIND
        own_path = ""
        if collected and zero and not infra and not stalled:
            from coordinator_core.git.git_state import head_blobs

            created = [p for p in owned if p not in head_blobs(root, sorted(owned))]
            own_path = run_owned_collection_path(full, created)
        lead = f"run-owned collection failure: {own_path}" if own_path else ""
        return OverlayVerdict(
            "red", "; ".join(p for p in (lead, "no test ran" if zero else "", setup, facts, f"{kept}{body}") if p), seeds, failing=ids, argv=argv,
            summaries=summaries,
            cause=PACK_READ_STALL_HALT_KIND if stalled
            else ZERO_RUN_TEST_INFRA if infra else ZERO_RUN_OWNED_COLLECTION if own_path else "",
        )
    if not completed_a_test(full):
        return OverlayVerdict(
            "red",
            "; ".join(p for p in (
                "pytest process error: no test ran", f"claim_lost: {seeds_lost}" if seeds_lost else "", _infra_error_line(full) or first_setup_error(full),
                process_facts(bad[0], dest, seeds), f"{kept}{tail}",
            ) if p),
            seeds, argv=argv, cause=zero_run_cause(full),
        )
    return OverlayVerdict(
        "inconclusive", f"pytest exit {bad[0].returncode}: {process_facts(bad[0], dest)}: {tail}", seeds, argv=argv,
    )


def overlay_candidate(measured: dict) -> Optional[str]:
    """The commit the overlay checks out: `overlay_sha` (declared paths carrying a peer's hunks split down to
    the run's own) when `measured_rev` recorded one, else the whole-file candidate `sha`."""
    sha = measured.get("overlay_sha") or measured.get("sha")
    return sha if isinstance(sha, str) else None


def _is_infrastructure(outcome: OverlayVerdict) -> bool:
    return (
        outcome.cause in (CLAIM_LOST_CAUSE, ZERO_RUN_TEST_INFRA, PACK_READ_STALL_HALT_KIND)
        or outcome.detail.startswith("infrastructure:")
    )


def name_peer_owners(outcome: OverlayVerdict, measured: dict, root: Optional[Path] = None) -> OverlayVerdict:
    """`outcome` with the peer hunks of the measured record named. A path whose peer hunks were split out is
    noted on any verdict; a path whose peer hunks could not be split turns a red into "inconclusive" (the
    red may be the peer's, so it is never a caused red) naming the owning run. An infrastructure outcome keeps
    its verdict and cause, its detail leads, and the peer facts follow with no claim about whose red it is.
    Given `root`, an owner that is halted also carries its release call."""
    peers = measured.get("peer_hunks")
    if not isinstance(peers, dict) or not peers:
        return outcome
    kept = {p: v for p, v in peers.items() if isinstance(v, dict) and v.get("split")}
    left = {p: v for p, v in peers.items() if isinstance(v, dict) and not v.get("split")}

    def _release(path: str, owner: object) -> str:
        if root is None or not isinstance(owner, str):
            return ""
        from coordinator_core.ops.dispatch_emit.release_halted_path import _release_suffix

        return _release_suffix(root, owner, path)

    def _named(group: dict) -> str:
        return "; ".join(
            f"{p} (run {v.get('owner')}, lines {v.get('lines')}{_release(p, v.get('owner'))})" for p, v in sorted(group.items())
        )
    notes = []
    if kept:
        notes.append(f"peer hunks split out of the overlay candidate: {_named(kept)}")
    verdict = outcome.verdict
    infrastructure = _is_infrastructure(outcome)
    if left:
        notes.append(f"peer hunks that could not be split out stay in the candidate: {_named(left)}")
        if outcome.red and not infrastructure:
            verdict = "inconclusive"
            notes.append("the red may belong to that run's hunks, not this run: re-run once the owner lands or releases them")
    if infrastructure:
        return replace(outcome, detail="; ".join([outcome.detail, *notes]))
    return replace(outcome, verdict=verdict, detail=f"{'; '.join(notes)}: {outcome.detail}")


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
                **({"leg_env": outcome.leg_env, "env_mismatch": list(outcome.env_mismatch)} if outcome.leg_env else {}),
                **({"red_details": list(outcome.red_details)} if outcome.red_details else {}),
                **({"red_class": outcome.red_class} if outcome.red_class else {}),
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


def _newer_than_measured(root: Path, run_id: str, measured_at: object, verified: Optional[dict] = None) -> str:
    """`<path> written after measured_at` for the run-owned worktree path whose mtime is newest past the
    verdict's `measured_at` stamp, `measured_at absent or unreadable` when the stamp cannot be read, `""` when
    no run-owned path is newer. Session-local files (a reviewer's sidecar) and the run's own records (its plan,
    delivery doc, state/ files) are not under test and never stale it: Example-Game-Repo f71e47's landing rewrote its plan
    doc on every attempt, so a green verdict read stale forever and each re-send spawned another overlay.
    Content, not mtime, decides for a footprint path: a path whose current blob is the one the verdict was keyed
    to (`verified`, `{path: blob}`) is unchanged however newly a halt's park or restore rewrote it, and a file
    under the run's own record dir is the run's record, never under test."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_record_commit import is_halt_record_path

    verified = verified or {}
    try:
        record_rel = record_dir(root, run_id).resolve().relative_to(root.resolve()).as_posix() + "/"
    except (OSError, ValueError):
        record_rel = None

    try:
        stamp = datetime.fromisoformat(str(measured_at)).timestamp() if measured_at else None
    except ValueError:
        stamp = None
    if stamp is None:
        return "measured_at absent or unreadable"
    newest, newest_at = "", stamp
    for rel in dict.fromkeys([*_own_write_set(root, run_id), *_printed_writes(root, run_id)]):
        if rel.startswith(".coordinator-local/") or is_halt_record_path(rel) or rel in verified:
            continue
        if record_rel and rel.replace("\\", "/").startswith(record_rel):
            continue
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
        newer = _newer_than_measured(root, run_id, data.get("measured_at"), current["own_blobs"])
        if newer:
            return OverlayVerdict("mismatch", f"{STALE_DETAIL}: {newer}", seeds)
    verdict = data.get("verdict")
    cause = str(data.get("zero_run_cause") or "")
    recorded = {
        "red_details": tuple(data.get("red_details") or ()), "leg_env": dict(data.get("leg_env") or {}),
        "env_mismatch": tuple(data.get("env_mismatch") or ()), "red_class": str(data.get("red_class") or ""),
    }
    if verdict == "inconclusive":
        return OverlayVerdict(
            "inconclusive", str(data.get("detail", "")), seeds, data.get("timed_out") is True,
            argv=tuple(data.get("argv") or ()), cause=cause, summaries=tuple(data.get("summaries") or ()), **recorded,
        )
    if verdict not in ("green", "red", "pre_existing", ENV_DEFECT):
        return OverlayVerdict("missing", f"overlay verdict was {verdict!r}: {data.get('detail', '')}", seeds, **recorded)
    if cause in UNCOUNTED_CAUSES or (verdict != ENV_DEFECT and seeds and not any(str(a).strip() for a in data.get("argv") or ())):
        return OverlayVerdict(
            "missing", f"overlay verdict {verdict!r} measured nothing ({cause or CAUSE_EMPTY_ARGV}): {data.get('detail', '')}", seeds,
            cause=cause or CAUSE_EMPTY_ARGV, **recorded,
        )
    return OverlayVerdict(
        verdict, str(data.get("detail", "")), seeds, failing=tuple(data.get("failing_ids") or ()),
        argv=tuple(data.get("argv") or ()), cause=str(data.get("zero_run_cause") or ""),
        guard_refusal=str(data.get("guard_refusal") or ""), summaries=tuple(data.get("summaries") or ()), **recorded,
    )


#: Step name and cap of the verdict read, detached spawn and verdict wait; a verdict still missing at
#: the cap ends `reverify_on_mismatch` in `land_deadline.LandDeadlineExceeded(REVERIFY_STEP,
#: step=True)` and the landing parks. The child writes its verdict, which the re-sent landing reads.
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


def _verdict_stat(root: Path, run_id: str) -> Optional[tuple]:
    """`(st_mtime_ns, st_size)` of the run's verdict file; None when it is absent."""
    try:
        st = verdict_path(root, run_id).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _restore_own_delta_before_verify(root: Path, run_id: str) -> None:
    """Put the run's parked own delta back (idempotent) before the overlay reads the tree. A `skipped`
    path is left as is and stays a verify input; a failed restore never fails the verify."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import restore_own_delta

    try:
        restore_own_delta(root, record_dir(root, run_id), run_id)
    except Exception:  # noqa: BLE001 -- verify proceeds over the tree as it stands
        pass


def reverify_on_mismatch(
    root: Path, run_id: str, measured: dict, stale: OverlayVerdict, *, spawn=None, git_root: Optional[Path] = None,
) -> OverlayVerdict:
    """Re-run the overlay for a "mismatch" `stale` verdict over the current `measured` candidate. Reads
    the verdict file once: a green, red or pre_existing verdict keyed to this landing is returned. With none,
    this module's CLI is launched detached (the overlay's git and pytest children never run inside the
    engine op), then the step polls the verdict file (one stat per poll, `check_verdict` only when the
    file changed) until a keyed verdict arrives or the step deadline passes; a verdict that has not
    arrived by then parks the landing by raising `land_deadline.LandDeadlineExceeded(REVERIFY_STEP,
    step=True)`. A live marker's child is waited on the same way, without a second spawn. Any other `stale`,
    no recorded seeds, no candidate, an inconclusive fresh verdict or a failed launch returns `stale` unchanged. An `overlay-inflight` marker
    (claimed before the launch, pid-stamped and released by the child) keeps a re-sent landing from
    launching a second overlay while a live one runs: it parks without spawning. A marker whose pid is
    dead, or that carries none past `INFLIGHT_START_GRACE_S`, is an unstarted child's and is replaced."""
    if stale.verdict != "mismatch" or not stale.seeds or overlay_candidate(measured) is None:
        return stale
    if spawn is None:
        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached as spawn
    from coordinator_core.ops.dispatch_emit import land_deadline

    _restore_own_delta_before_verify(root, run_id)
    engine = Path(__file__).resolve().parents[3]
    argv = ["--run-id", run_id, "--repo-root", str(root)]
    with land_deadline.step(REVERIFY_STEP, REVERIFY_STEP_SECS):
        fresh = check_verdict(root, run_id, measured, git_root)
        if fresh.verdict in ("green", "red", "pre_existing", ENV_DEFECT):
            return fresh
        if fresh.verdict == "inconclusive":
            return stale
        seen = _verdict_stat(root, run_id)
        if _claim_inflight(root, run_id):
            if not spawn(str(engine), str(Path(__file__).resolve()), argv):
                _release_inflight(root, run_id)
                return stale

        def probe() -> Optional[OverlayVerdict]:
            nonlocal seen
            now = _verdict_stat(root, run_id)
            if now is None or now == seen:
                return None
            seen = now
            got = check_verdict(root, run_id, measured, git_root)
            if got.verdict in ("green", "red", "pre_existing", ENV_DEFECT):
                return got
            if got.verdict == "mismatch" and not _inflight_path(root, run_id).exists():
                # invariant: the child writes its verdict, then releases the marker; a verdict that arrived with the
                # marker gone is final, so a still-mismatching key can never match this record by waiting.
                return replace(
                    got, detail=f"{got.detail}; the re-run overlay finished and its verdict cannot match this landing: "
                    f"re-measure it (dispatch.measured_rev) before re-sending",
                )
            return stale if got.verdict == "inconclusive" else None

        waited = land_deadline.wait_in_step(probe)
        if waited is not None:
            return waited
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


def own_hunk_overrides(root: Path, run_id: str, paths: Sequence[str], held: Optional[Collection[str]] = None) -> dict:
    """`{path: bytes}` of HEAD plus only the run's own hunks, for each of `paths` whose worktree also carries a
    peer's hunks (`checkpoint_hunks.checkpoint_own_blobs`). A path it cannot split, or wholly the run's own, is
    absent. `held` is the caller's precomputed set of `paths` a live peer holds (the own-delta index's peer view);
    without it each path asks `live_sibling_declared` / `owner_of`. Never raises: an unreadable blob or attribution
    leaves the path out."""
    if not paths:
        return {}
    try:
        from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object

        from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits

        if held is None:
            from coordinator_core.ops.dispatch_emit import own_delta_index as odi

            named = [review_edits.norm(p) for p in paths]
            held = {*odi.live_named(root, run_id, named), *odi.live_holders(root, run_id, named)}
        held_set = {review_edits.norm(p) for p in held}

        def peer_holds(rel: str) -> bool:
            return rel in held_set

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


class _LazyHeads(Mapping):
    """`_worktree_heads` without the HEAD reads: keys are the regular worktree files among `rels`; whether a path is
    tracked and whether its worktree differs from HEAD come from HEAD's tree entry (`head_blobs`) and the worktree
    blob sha, and a path's HEAD bytes are read (`_head_sources`) only when `[]`/`get` asks for them."""

    def __init__(self, root: Path, rels: Sequence[str]) -> None:
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import review_edits

        self._root = root
        self._files = [rel for rel in dict.fromkeys(rels) if not review_edits.out_of_worktree(rel) and (root / rel).is_file()]
        self._entries = head_blobs(root, sorted(self._files)) if self._files else {}
        self._loaded: dict = {}

    def __iter__(self) -> Iterator[str]:
        return iter(self._files)

    def __len__(self) -> int:
        return len(self._files)

    def __contains__(self, rel: object) -> bool:
        return rel in self._files

    def _head_sha(self, rel: str) -> Optional[str]:
        entry = self._entries.get(rel)
        return entry[1] if entry and entry[0] in (0o100644, 0o100755) else None

    def __getitem__(self, rel: str) -> Optional[bytes]:
        if rel not in self._files:
            raise KeyError(rel)
        if rel not in self._loaded:
            if self._head_sha(rel) is None:
                self._loaded[rel] = None
            else:
                try:
                    self._loaded[rel] = _head_sources(self._root, [rel]).get(rel)
                except Exception as exc:  # noqa: BLE001 -- HEAD unreadable for this path: it reads as untracked
                    print(f"[clean-export] advisory: HEAD bytes of {rel} not read ({type(exc).__name__}: {exc})", file=sys.stderr)
                    self._loaded[rel] = None
        return self._loaded[rel]

    def tracked(self, rel: str) -> bool:
        """True when HEAD holds `rel` as a regular file; no blob is read."""
        return self._head_sha(rel) is not None

    def dirty(self, rel: str) -> bool:
        """True when `rel` is tracked and its worktree blob sha is not HEAD's; no blob is read."""
        head = self._head_sha(rel)
        return head is not None and _worktree_blob(self._root, rel) not in (None, head)


def _last_written_blobs(root: Path, run_id: str) -> dict:
    """`{path: blob sha}` of each path whose latest write-time entry (write print or whole-file journal write, the
    resumed chain oldest first) carries a blob: the bytes the run itself last wrote. A path whose latest entry is
    an edit, a deletion or carries no blob is absent. No blob is opened."""
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi
    from coordinator_core.ops.dispatch_emit import review_edits

    entries, _unread = odi.write_time_entries(root, run_id)
    last: dict = {}
    for entry in entries:
        if entry.kind in ("written", "deleted"):
            last[review_edits.norm(entry.path)] = entry.blob
    return {p: blob for p, blob in last.items() if blob}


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


def _own_chain_ids(root: Path, run_id: str) -> list:
    """`[run_id, *resumed_from predecessors, *parent ask ids]`: the run ids whose records are this run's own. The parent ask
    id (`hunk_provenance.parent_ask_ids`) records the run's own hunks, so it is self, never a peer. Never raises."""
    from coordinator_core.ops.dispatch_emit.hunk_provenance import parent_ask_ids
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    chain = [run_id, *(r for r in _resumed_chain(root, run_id) if safe_id(r))]
    return list(dict.fromkeys([*chain, *parent_ask_ids(root, run_id)]))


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
    chain = _own_chain_ids(root, run_id)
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
        chain = _own_chain_ids(root, run_id)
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

    chain = _own_chain_ids(root, run_id)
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
    `"a-b"`, `run` the owning peer run id(s), `release` (only when a named run is halted) its release calls. A path the
    run owns whole is never listed, nor is a non-live peer whose recorded hunks are not in the file. `[]` when none, or
    on any read failure (a path judged unreadable is never named). Never raises."""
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
            from coordinator_core.ops.dispatch_emit import hunk_provenance

            own_ids = set(hunk_provenance.parent_ask_ids(root, run_id))
            peers = tuple(p for p in co_tenant_owner.peer_hunk_runs(root, rel, exclude_run_id=run_id) if p not in own_ids)
            if head is None or tree == head or not peers or hunk_provenance.owned_whole(root, run_id, rel):
                continue
            peers = tuple(p for p in peers if hunk_provenance._still_holds_hunks(root, p, rel))
            if not peers:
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
        except FileNotFoundError:  # a deleted file holds no peer hunk
            continue
        except Exception as exc:  # noqa: BLE001 -- an unreadable side names nothing
            print(f"[clean-export] advisory: peer hunks of {rel} not read ({type(exc).__name__}: {exc}); it is not named inseparable", file=sys.stderr)
            continue
        if spans:
            entry = {
                "path": rel, "lines": f"{min(a for a, _ in spans)}-{max(b for _, b in spans)}", "run": ", ".join(peers),
            }
            from coordinator_core.ops.dispatch_emit.release_halted_path import _release_suffix, release_call

            calls = [c for c in (release_call(root, p, rel) for p in peers) if c]
            if calls:
                entry["release"] = calls
                entry["release_suffix"] = "".join(_release_suffix(root, p, rel) for p in peers)
            found.append(entry)
    return found


def inseparable_detail(found: Sequence[Mapping]) -> str:
    """The `overlay_inseparable` detail for `found` (`inseparable_peer_hunks`): per file, the peer hunk lines, the owning run and the next action."""
    return " | ".join(
        f"{e['path']}: peer hunk lines {e['lines']} (run {e['run']}); next action: land or release that run's hunks, then resume this run"
        f"{e.get('release_suffix', '')}"
        for e in found
    )


def _zero_run_red(verdict: OverlayVerdict) -> bool:
    return verdict.red and (verdict.cause == ZERO_RUN_TEST_INFRA or (not verdict.cause and "no test ran" in verdict.detail))


def unresolved_peer_hunk_detail(found: Sequence[Mapping]) -> str:
    """One `unresolved peer hunk: <file> lines <a-b> (run <id>)` clause per entry of `found` (`inseparable_peer_hunks`), `"; "`-joined."""
    return "; ".join(
        f"unresolved peer hunk: {e['path']} lines {e['lines']} (run {e['run']}){e.get('release_suffix', '')}" for e in found
    )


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


_RERUN_ARGV_CHARS = 30000  # under the Windows command-line length
_RERUN_HELD_CONSTANT = (
    "rerun of the failing ids in the working tree without the leg's temp, scratch, depth and thread settings; "
    "same interpreter, PYTHONPATH, engine root and gate env; environments compared, not a clean copy"
)


def classify_red_verdict(root: Path, run_id: str, outcome: OverlayVerdict, paths: Sequence[str]) -> OverlayVerdict:
    """A red `outcome` with `red_class` set from a rerun of its failing ids outside the leg's environment and the
    answer appended to `detail`; any other verdict is returned as is. The verdict itself never changes and this
    never raises: a rerun that cannot tell is "unclassified" with the reason."""
    if not outcome.red:
        return outcome

    def classed(red_class: str, why: str) -> OverlayVerdict:
        return replace(outcome, red_class=red_class, detail=f"{outcome.detail}; red_class={red_class} ({why})")

    if outcome.cause == PACK_READ_STALL_HALT_KIND:
        return classed("unclassified", "the pack read stalled: nothing was rerun")
    if not outcome.failing:
        return classed("unclassified", "the red names no failing test id")
    try:
        from coordinator_core.bash_guards._test_run_admission import scoped_leg_argv

        delta, overrides = own_delta(root, run_id, paths)
        py = _gate_python(root)
        ids = list(outcome.failing)
        flags = [
            "-q", "-p", "no:cacheprovider", "-m", "", "--rootdir", str(root.resolve()),
            *(["-n", "0"] if _xdist_known_present(py) else []),
        ]
        argv = scoped_leg_argv(py, [*flags, *ids])
        if len(subprocess.list2cmdline(argv)) > _RERUN_ARGV_CHARS:
            argv = scoped_leg_argv(py, [*flags, *dict.fromkeys(i.split("::", 1)[0] for i in ids)])
        ran = run_in_export(root, run_id, delta, argv, overrides)
        output = (ran.stdout or "") + (ran.stderr or "")
        failed = failing_ids(output)
        red_class = verify_red_detail.classify_red(ran.returncode, output, failed, ids)
    except Exception as exc:  # noqa: BLE001 - LockTimeout is no OSError; no failure here may cost the red verdict
        return classed("unclassified", f"the rerun could not run: {type(exc).__name__}: {exc}")
    again = verify_red_detail.failed_again(failed, ids)
    return classed(
        red_class, f"{_RERUN_HELD_CONSTANT}: pytest exit {ran.returncode}, failed again: {', '.join(again) or 'none'}",
    )


def own_delta(root: Path, run_id: str, seed: Sequence[str]) -> tuple:
    """`(paths, overrides)` of `own_delta_detail`."""
    paths, overrides, _excluded = own_delta_detail(root, run_id, seed)
    return paths, overrides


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
    """`_own_delta_from_index` with every hunk-pinned path of the run (`pinned_overrides`) set to HEAD plus exactly its
    pinned hunks and added to `paths`; the pinned bytes win over any other override. Raises `HunkPinError` (an
    `ExportError`) when a pin cannot be applied, never leaving the path at worktree bytes."""
    from coordinator_core.git.call_io_scope import call_io_scope, scope_open

    if not scope_open():
        # invariant: one scope per call, so the per-run owner checks below share one registry read.
        with call_io_scope():
            return own_delta_detail(root, run_id, seed)
    paths, overrides, excluded = _own_delta_from_index(root, run_id, seed)
    pinned = pinned_overrides(root, run_id)
    if not pinned:
        return paths, overrides, excluded
    return [*paths, *(p for p in pinned if p not in paths)], {**overrides, **pinned}, excluded


_SEED_RECORD_FILES = (
    "manifest.json", "run.json", "kept.json", "evicted.json", "withheld-own-delta.json", "halted.json",
    "leg-footprint.json", "credit.jsonl", "withhold.jsonl", "add_writes.jsonl", "widen_row.jsonl", "widened-paths.jsonl",
)


def _seed_signature(root: Path, run_id: str) -> str:
    """Digest of the static record files (`_SEED_RECORD_FILES`) of the run and its `resumed_from` chain: the seed
    document is current while it is unchanged. Per-write facts (prints, journal) reach the index by append, never here."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    homes = [measured_rev_record_path(root, run_id).parent]
    try:
        homes += [record_dir(root, rid) for rid in _resumed_chain(root, run_id)]
    except (OSError, ValueError):
        pass
    digest = hashlib.sha256()
    for home in homes:
        for name in _SEED_RECORD_FILES:
            try:
                st = os.stat(home / name)
            except OSError:
                continue
            digest.update(f"{home.name}/{name}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
    return digest.hexdigest()


def _carried_writes(root: Path, run_id: str) -> list:
    """Paths the halted or superseded, unlanded `resumed_from` predecessors of `run_id` wrote whose worktree bytes
    still differ from HEAD (a deletion included): their edits are this run's to verify and commit."""
    from coordinator_core.ops.dispatch_emit.hunk_provenance import carried_predecessors, chain_recorded_own_delta

    carried = carried_predecessors(root, run_id) if run_id else []
    if not carried:
        return []
    paths = [p for pred in carried for p in (*_printed_writes(root, pred), *_own_write_set(root, pred))]
    paths = [p for p in dict.fromkeys([*paths, *chain_recorded_own_delta(root, run_id)]) if p and not p.startswith("scratch/")]
    heads = _head_sources(root, paths)
    out: list = []
    for rel in paths:
        try:
            work: Optional[bytes] = (root / rel).read_bytes()
        except FileNotFoundError:
            work = None
        if work != heads.get(rel):
            out.append(rel)
    return out


def seed_own_delta_index(root: Path, run_id: str) -> "own_delta_index.Index":
    """Fold the run's own-delta sources once into its seed document (`own_delta_index.write_seed`) and return the
    index read back. Each source is read as the former per-call fold read it (manifest, adopted draft, own written,
    write prints and journal, kept/evicted chain, write set, snapshot); one that cannot be read is named in the
    document's `unread` list, never discarded silently and never refusing. A seed that cannot be written is
    returned in memory. Safe to call at any time and again: the document is replaced whole."""
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi
    from coordinator_core.ops.dispatch_emit import review_edits
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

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

    recorded = {}
    try:
        recorded = _own_recorded(root, run_id)
    except Exception as exc:  # the own delta only widens the seed; an unreadable source never refuses the export
        unread.append("chain kept/evicted blobs")
        print(f"[clean-export] advisory: run's own delta not read (chain kept/evicted blobs: {type(exc).__name__}: {exc}); that source skipped", file=sys.stderr)
    entries: list = []

    def add(kind: str, source: str, paths, blobs: Optional[Mapping] = None) -> None:
        for p in paths:
            n = review_edits.norm(p)
            if n:
                entries.append(odi.Entry(path=n, kind=kind, blob=(blobs or {}).get(n), source=f"seed:{source}"))

    add("declared", "manifest", read("manifest", manifest_paths))
    add("declared", "write-set", sorted(read("write set", lambda: _own_write_set(root, run_id))))
    add("adopted", "adopted-draft", read("adopted draft", lambda: _adopted_draft_paths(root, run_id)))
    add("written", "own-written", read("own written", lambda: _own_written(root, run_id)))
    add("written", "write-prints", read("write prints", printed))
    add("written", "halted-predecessors", read("halted predecessors' writes", lambda: _carried_writes(root, run_id)))
    add("recorded", "chain", list(recorded), {review_edits.norm(p): v[0] for p, v in recorded.items()})
    add("snapshot", "snapshot", read("snapshot", lambda: _snapshot_scope(root, run_id)))
    sig = _seed_signature(root, run_id)
    try:
        home = record_dir(root, run_id)
    except ValueError:
        home = measured_rev_record_path(root, run_id).parent
    fresh = odi.write_seed(home, sig, entries, unread)
    got = odi.read(home) if fresh else odi.Index()
    if got.unread:
        by_path: dict = {}
        for entry in entries:
            by_path.setdefault(entry.path, []).append(entry)
        got = odi.Index(entries_by_path=by_path, state=odi.STATE_READ if by_path else odi.STATE_EMPTY, seed_sig=sig, unread_sources=tuple(sorted(set(unread))))
    return got


def _own_index(root: Path, run_id: str) -> "own_delta_index.Index":
    """The run's own-delta index (`own_delta_index.read`), seeded by `seed_own_delta_index` when it has no seed document
    or its static record files changed since the seed."""
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        home = record_dir(root, run_id)
    except ValueError:
        return seed_own_delta_index(root, run_id)
    got = odi.read(home)
    if got.seed_sig is not None and got.seed_sig == _seed_signature(root, run_id):
        return got
    return seed_own_delta_index(root, run_id)


def own_touched_paths(root: Path, run_id: str) -> list:
    """The run's own-delta index paths a commit names (`own_delta_index.touched_paths`): declared, written, adopted and
    recorded, sorted; snapshot-only entries excluded. Raises what the index read raises."""
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi

    return odi.touched_paths(_own_index(root, run_id))


def _own_delta_from_index(root: Path, run_id: str, seed: Sequence[str]) -> tuple:
    """`(paths, overrides, excluded)`: `seed` plus the run's own delta it lacks (the run's own-delta index: the
    manifest's `review_declared_paths`, own written, the whole recorded write set, untracked new modules included), and
    `{path: bytes}` for the paths whose mirror bytes are not their worktree bytes. Peers are named by
    `own_delta_index` (live token listing and halted index; no liveness probe). The overlay is HEAD plus
    the run's own delta:
    - a tracked seed or snapshot-only path the run never declared or wrote whose worktree differs from HEAD is
      overridden to its HEAD blob, a co-tenant's hunk included, unless `own_hunk_overrides` split it;
    - a path the run declared (tracked, worktree differing) or that a peer shares (`peer_hunk_runs`, halted
      included) is overridden to HEAD plus only the run's own hunks; one claims cannot split is HEAD plus every
      worktree block not proven a peer's (`_peer_trimmed`), and keeps its worktree bytes only where that cannot be judged;
    - a dirty shared path a LIVE run holds (`own_delta_index.live_holders`) that the split or trim could not separate keeps its worktree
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
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi
    from coordinator_core.ops.dispatch_emit import review_edits

    have = {review_edits.norm(p) for p in seed}
    index = _own_index(root, run_id)
    unread = list(index.unread_sources)
    def indexed(*kinds: str) -> list:
        return [p for p in index.paths(*kinds) if not p.startswith("scratch/")]

    manifest = indexed("declared", "widened")
    adopted = set(indexed("adopted"))
    own_edits = indexed("written", "deleted")
    recorded_own = indexed("recorded")
    written = [*own_edits, *recorded_own, *adopted]
    owned = [*manifest, *written]
    edited = {review_edits.norm(p) for p in written}
    snapshot = indexed("snapshot")
    extra = [p for p in (*owned, *snapshot) if review_edits.norm(p) not in have]
    if not extra and not seed:
        return list(seed), {}, {}
    universe = list(dict.fromkeys(review_edits.norm(p) for p in (*seed, *extra)))
    try:
        sibling = set(odi.live_named(root, run_id, universe))
    except Exception:  # noqa: BLE001 -- peers unknown: every path is treated as shared and split where it can be
        sibling = set(universe)
    # The review snapshot measures dirt, it does not declare ownership: a snapshot-only path a peer declared
    # is the peer's and stays at HEAD. A path the run itself declared or wrote stays even when shared.
    declared = {review_edits.norm(p) for p in owned}
    wanted = [p for p in dict.fromkeys(review_edits.norm(p) for p in extra) if p not in sibling or p in declared]
    candidates = list(dict.fromkeys([*(review_edits.norm(s) for s in seed), *wanted]))
    named = odi.peers(root, run_id, candidates)
    shared = [p for p in candidates if p not in adopted and (p in sibling or p in named)]
    # A path no peer names whose worktree is exactly the run's last write-time blob is wholly the run's own: no HEAD
    # bytes, no hunk split and no recorded blob are read for it.
    last_written = _last_written_blobs(root, run_id)
    whole = {p for p in candidates if p in last_written and p not in shared and _worktree_blob(root, p) == last_written[p]}
    try:
        heads: Optional[_LazyHeads] = _LazyHeads(root, [p for p in candidates if p not in whole])
    except Exception as exc:  # noqa: BLE001 -- HEAD unreadable: today's behaviour, no HEAD override
        print(f"[clean-export] advisory: HEAD bytes not read ({type(exc).__name__}: {exc}); shared paths split only", file=sys.stderr)
        heads = None

    dirty = {p for p in (heads or {}) if heads is not None and heads.dirty(p)}
    same = _same_kept_overrides(root, run_id, shared)
    split_in = [p for p in dict.fromkeys([*shared, *(p for p in candidates if p in declared and p in dirty and p not in adopted)]) if p not in same]
    split = own_hunk_overrides(root, run_id, split_in, held={*sibling, *odi.live_holders(root, run_id, split_in)})
    overrides = {p: split[p] for p in split_in if p in split}
    reached = {review_edits.norm(p) for p in (*seed, *wanted)} - whole
    unsplit = [p for p in shared if p not in split and p not in same]
    trimmed = _peer_trimmed_overrides(
        root, run_id, heads or {}, [p for p in unsplit if p in declared and p in dirty and (heads or {}).get(p) is not None],
    )
    def peer_names(p: str) -> tuple:
        return tuple(named.get(p, ()))

    live_held = set(odi.live_holders(root, run_id, [p for p in shared if p in dirty and p in declared]))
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
        for p in head_restore:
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
    from coordinator_core.git.git_objects import PackReadDeadline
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
    _WHOLE_TREE_READS.clear()
    _CHILD_PRIORITIES.clear()
    if args.export_run:
        overlay_budget = overlay_budget_s(max(len(paths), dirty_path_count(root)))
        _EXPORT_GUARD = guard = _ExportGuard(root, args.run_id, overlay_budget, os.getppid()).start()
        guard.command = tuple(command)
        try:
            with _claim_scope():
                guard.phase = "own_delta"
                delta, overrides = own_delta(root, args.run_id, paths)
                guard.phase = "clean export"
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
                f"{EXPORT_INFRA_LINE} [export]: clean export test command killed after a stall: {exc} "
                f"(window: {EXPORT_RUN_STALL_ENV}); command: {shlex.join(list(command))}", file=sys.stderr,
            )
            return 2
        except OSError as exc:
            print(
                f"{EXPORT_INFRA_LINE} [launch]: clean export test command did not start: "
                f"{type(exc).__name__}: {exc}; command: {shlex.join(list(command))}", file=sys.stderr,
            )
            return 2
        finally:
            guard.stop()
            _EXPORT_GUARD = None
            _print_scan_report(paths, [], [MIRROR_WHOLE_TREE_REASON, *_WHOLE_TREE_READS])
        if ran.returncode < 0 and not (ran.stdout or "").strip() and not (ran.stderr or "").strip():
            print(_silent_exit_line(command, ran.returncode), file=sys.stderr)
            return 2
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
    live: list = []
    mirrored = False
    try:
        try:
            landing_seeds = seeds_for_landing(root, paths)
            live = live_seeds(root, landing_seeds, measured.get("base_sha"))
            if landing_seeds and not live:
                verdict = OverlayVerdict("green", "every test seed of the landing set was deleted by the run", ())
            else:
                mirrored = True
                verdict = verify(
                    root, args.run_id, sha, live, base_sha=measured.get("base_sha"), touched=paths,
                )
            verdict = classify_red_verdict(root, args.run_id, verdict, paths)
            outcome = name_peer_owners(name_inseparable(root, args.run_id, verdict, paths), measured, root=root)
        except PackReadDeadline as exc:
            outcome = OverlayVerdict(
                "inconclusive", f"{type(exc).__name__}: {exc}", tuple(live), cause=PACK_READ_STALL_HALT_KIND,
            )
        written = write_verdict(root, args.run_id, measured, outcome, measured_at)
    finally:
        _release_inflight(root, args.run_id)
        _print_scan_report(paths, live, [*([MIRROR_WHOLE_TREE_REASON] if mirrored else []), *_WHOLE_TREE_READS])
    print(f"overlay verdict: {outcome.verdict}")
    if outcome.verdict != "green":
        print(f"detail: {written}")
    if outcome.verdict == ENV_DEFECT:
        print(outcome.detail, file=sys.stderr)
    return {"green": 0, "pre_existing": 0, ENV_DEFECT: 0, "red": 1}.get(outcome.verdict, 2)


if __name__ == "__main__":
    raise SystemExit(main())
