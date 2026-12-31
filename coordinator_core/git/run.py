"""coordinator_core.git.run -- the one shared git runner, and the only two
bounds a git spawn in this tree is allowed to carry.

Purpose: the census behind
`docs/problems/2026-08-21-the-over-budget-timeout-hitlist.md` § G7 found
**60+ non-test modules each defining a private `_run_git`**, and ~90
module-private git-timeout constants spread across the values 2.0, 5, 10,
15, 20, 30, 60, 120, 180, 300, 600, 900, 1800 and 3600 -- the same
operation carrying a different number in every module. `git -C <repo>
rev-parse HEAD` measures 26.9 ms on this box (DR-344 § 4), so none of those
numbers was measured; 30 became the folklore default and was copied.

Six modules already got it right at 2.0 for the identical operation
(`git.repo_root`, `git.remote_url`, `git.divergence`,
`bash_guards._branch_set`, `bash_guards.dispatch_checks`,
`bash_guards.commit_tripwires`), which proves the number is achievable and
proves that nothing forces agreement. This module is the thing to reach
for, so that the 61st module needing a git read does not invent a 61st
number; `coordinator_core/tests/test_shared_git_runner.py` is the gate that
objects when it tries.

TWO BUDGETS AND ONE HEADROOM TERM, ALL NAMED, NONE PER-SITE.

  - `LOCAL_PLUMBING_BUDGET_SECS = 2.0` -- every local git read and write.
    Matches what `git/repo_root.py` already ships and the process-time bar
    `ipc.CEREMONY_BUDGET_SECS` holds a `ceremony.*` op to (DR-348). That bar
    is CPU, not a wall clamp; this runner is the only code that charges a
    child's CPU to the op (Windows only), and a coroutine handler is not
    measured at all. A local git call that does not fit inside this budget is
    a defect report, not a candidate for a wider dial.
  - `REMOTE_BUDGET_SECS` -- the single constant for the handful of legs
    that genuinely talk to a remote (`fetch`, `push`, `ls-remote`, `clone`).
    This is a RUNAWAY GUARD, not a budget, and the distinction is
    load-bearing: DR-349 grants network legs no standing carve-out, so a
    remote leg sitting on a budgeted path is a defect *regardless* of what
    this constant says. The constant bounds the ones that are legitimately
    off the hot path; it does not license putting one on it.
  - `_SPAWN_SCHEDULING_HEADROOM_SECS` -- NOT a budget, and the reason the
    two above can be honest ones. A budget is PROCESS time;
    `subprocess.run(timeout=)` enforces WALL CLOCK, and on a box carrying
    50-70 concurrent sessions those differ by two orders of magnitude
    purely from waiting to be scheduled. `_wall_bound` is the only place in
    the tree that converts between the axes, and it does so by ADDING this
    term. Read its docstring and the constant's before touching either
    number: this module shipped the conflated version first and it handed
    every migrating call site a >5% false-timeout rate.

DERIVING FROM A CALLER'S BUDGET. A call site on a budgeted path passes its
caller's end-to-end budget through rather than naming a number:
`run_git(args, timeout=CEREMONY_BUDGET_SECS)`, exactly the shape
`ops/ceremony/branch_resolution.py`, `ops/ceremony/resolver.py` and
`ops/ceremony/update_docs_worklist.py` already use. `timeout=` is NARROW-ONLY
here -- it is folded through `min()` against the ceiling for its lane (see
`_resolve_budget`), so a caller can always ask for less time and can
never buy more. That is DR-349 § 3's shape, and it is why this parameter is
not a dial: there is no value a call site can pass that widens anything.

IMPORT COST. `coordinator_core/git/` sits on `coordinator_core.ipc`'s
cold-start path, which is measured against a module-count ceiling in
`coordinator_core/benchmarks/import-budget-manifest.json`. `subprocess`
(and its ~10 transitive modules) is imported INSIDE `run_git`, the same
discipline `git/repo_root.py :: _spawn_rev_parse` documents -- a module
that merely imports this seam does not pay for it. Do not hoist it.

Negative-spec:
    - Does NOT raise on any failure path. A timeout, a missing `git`, or a
      non-zero exit all come back as a `GitResult` the caller branches on,
      matching what every private `_run_git` this replaces already did. A
      caller that must distinguish "clean" from "could not tell" reads
      `timed_out` / `returncode`, the way
      `git.divergence.diverging_paths(fail_loud=True)` does -- this module
      does not decide that policy for it.
    - Does NOT memoize. Repo IDENTITY is cacheable and
      `git.repo_root` already caches it; repo STATE (HEAD, status, refs) is
      not, because peer sessions commit into this shared worktree mid-run.
      A cache here would serve stale state to every caller at once. See
      `git/remote_url.py`'s "No memo" section for the same ruling made once
      already.
    - Does NOT accept `shell=True`, and takes `args` WITHOUT the leading
      `"git"`. Both are deliberate: the gate that enforces this seam keys on
      a module building its own `["git", ...]` argv, and a shell string
      would route around both the gate and the argv-quoting correctness the
      list form gives for free on Windows.
    - Does NOT accept `str` for `input`. Bytes-only, so that a `--stdin`
      caller cannot be newline-translated behind its back on Windows; see
      `run_git`'s own `input` entry for the incident. Enforced with an
      immediate `TypeError`, not the `GitResult` failure path above -- a
      wrong-typed argument is a caller bug, not something git did.
    - Does NOT implement DR-349 § 4's deadline threading (an op stamping a
      deadline at entry so stacked spawns cannot buy time by stacking).
      That is a real requirement and it is NOT built here: no caller stamps
      a deadline today, and inventing the parameter ahead of one would rest
      the design on a caller that does not exist. When the deadline exists,
      it belongs in `_resolve_budget` as one more `min()` term.
    - Does NOT replace `git.repo_root`'s parent-walk. Repo root, git dir and
      common dir are answered there WITHOUT a spawn; routing them through
      this module would trade a filesystem walk for a process.

Spec backlink: docs/problems/2026-08-21-the-over-budget-timeout-hitlist.md § G7
Decision backlink: docs/decisions/DR-349-one-budget-governs-every-constructed-op.md
Decision backlink: docs/decisions/DR-344-the-brightline-process-budget-for-agent-klabauter.md
"""

from __future__ import annotations

import contextlib
import os
import sys

from typing import Mapping, NamedTuple, Optional, Sequence, Tuple

from coordinator_core.telemetry import spawn_counter
from coordinator_core.win_portability import leaf_spawn_creationflags, no_console_creationflags
from coordinator_core import request_cwd

LOCAL_PLUMBING_BUDGET_SECS: float = 2.0

REMOTE_BUDGET_SECS: float = 30.0

#: Bulk-transfer lane. A local clone that copies or alternates an object store is
#: bulk transfer, not a remote round trip and not local plumbing: DR-344 exempts
#: bulk transfer from the engine-op bar ("publish and any remote round trip run in
#: the background; their duration is never a breach"), and a cold clone under box
#: load burns the 30s remote ceiling that fire 96d3daeae's test leg measured
#: ("overlay clone failed: timed out (cold_cause=no-state)") after the 2s plumbing
#: class was retired. Selected per call site with `bulk=True`; never combined with
#: `remote=True`.
BULK_TRANSFER_BUDGET_SECS: float = 300.0

#: THE TERM THAT MAKES THE TWO ABOVE ENFORCEABLE, and the one number here
#: that is not a budget.
#:
#: `subprocess.run(timeout=)` bounds WALL CLOCK. Both budgets above are
#: PROCESS time, which is the only axis `CLAUDE.md` § brightline permits a
#: conclusion to rest on. On this box those two axes differ by two orders of
#: magnitude, and NOT because anything is slow: 50-70 concurrent sessions is
#: the design condition, so a spawn waits to be scheduled before it runs.
#: Measured 2026-08-21 by the G1 session over plain `subprocess.run`, 60
#: samples per leg, process time via
#: `benchmarks/process_time.py :: batched_process_time_ms`:
#:
#:     leg                                  process    p50 wall  p95 wall  max wall
#:     git --version                          33.6ms      1,462     2,891     4,588
#:     git -C <mirror> rev-parse --show-toplevel 33.6ms     847     2,907     4,065
#:     git -C <mirror> status --porcelain    190.6ms        791     2,524     2,841
#:
#: A bare `git --version` therefore breaches a 2.0s WALL bound in more than
#: 5% of spawns. This module shipped exactly that defect: it used the 2.0
#: budget as the wall-clock argument and clamped it with `min()` so no caller
#: could widen it, which handed every migrating call site a >5% false-timeout
#: rate -- and `GitResult.timed_out` feeds callers that pick a commit
#: MECHANISM from it (`git.divergence.DivergenceCheckFailed`), where peer
#: load would have read as "we could not tell". Found empirically by G1, not
#: by inspection: `test_percolate_round_dest_paths_exist ::
#: test_mixed_batch_with_worktree_fast_path_and_git_probe_combined` went red
#: under a concurrent suite and green in isolation.
#:
#: ADDITIVE, not a multiplier: the delay is a roughly fixed per-spawn cost of
#: sharing the box, not a scaling of the work. 10.0 is ~2.2x the worst wall
#: sample observed (4,588ms). Kept as its OWN named term rather than folded
#: into a bigger literal so that the budgets above stay citable, stay
#: ratchetable, and keep biting on a real regression -- a single fat number
#: would hide a leg that got 5x slower inside headroom meant for scheduling.
#: This is the load norm made visible, and it is the one constant here whose
#: growth means the BOX changed rather than our code. Ratchets DOWN only.
_SPAWN_SCHEDULING_HEADROOM_SECS: float = 10.0

# external-constraint: a `wall_cap` caller is a warm pool worker held by
# `warm.server.STALL_DUMP_SECS`; its kill-reap must fit inside that hold, so
# the reap is bounded here instead of by the 10s headroom.
_CAPPED_REAP_SECS: float = 0.5

_CREATE_SUSPENDED = 0x00000004

# Child CPU, Windows only. Inside a dispatch (the `ipc._op_cpu_secs_var` bucket is bound)
# each spawn starts suspended, joins its own Job object before it runs a single
# instruction, is resumed with one `NtResumeProcess`, and the Job's user+kernel time is
# charged through `ipc.charge_op_cpu_secs` on every exit path. Attribution is by
# construction: a Job holds only this spawn's process tree. Post-spawn assignment loses the
# children that finish first. POSIX charges no child CPU: `RUSAGE_CHILDREN` is
# process-wide and would bill an op for its siblings' children. `ctypes` loads only here,
# never at import. `ipc` is reached through `sys.modules` so this module never adds it to
# its import closure.
_win32 = None


def _win32_api():
    global _win32
    if _win32 is None:
        import ctypes
        from ctypes import wintypes

        class _BasicAccounting(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_longlong),
                ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
        ]
        k32.QueryInformationJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        _win32 = (ctypes, k32, ntdll, _BasicAccounting)
    return _win32


def _open_charging_job():
    """A fresh Job handle when a dispatch is in flight on Windows, else None."""
    if sys.platform != "win32":
        return None
    ipc = sys.modules.get("coordinator_core.ipc")
    if ipc is None or ipc._op_cpu_secs_var.get() is None:
        return None
    try:
        _, k32, _, _ = _win32_api()
        return k32.CreateJobObjectW(None, None) or None
    except Exception:
        return None


def _assign_and_resume(job, proc) -> bool:
    """Put the suspended `proc` in `job` and resume it; False only if it could not be resumed.

    A failed assignment still resumes the child, which then charges nothing.
    """
    try:
        _, k32, ntdll, _ = _win32_api()
        handle = int(proc._handle)
        k32.AssignProcessToJobObject(job, handle)
        return ntdll.NtResumeProcess(handle) >= 0
    except Exception:
        return False


def _charge_and_close_job(job) -> None:
    try:
        ctypes, k32, _, accounting = _win32_api()
        try:
            info = accounting()
            if k32.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
                ipc = sys.modules.get("coordinator_core.ipc")
                if ipc is not None:
                    ipc.charge_op_cpu_secs((info.TotalUserTime + info.TotalKernelTime) / 1e7)
        finally:
            k32.CloseHandle(job)
    except Exception:
        pass


#: Answers "can this git argv spawn a console-subsystem descendant?" A subcommand named here
#: is leaf only when `_is_leaf_argv` also accepts its flags. CLOSED list: a class is leaf only
#: if it cannot spawn, never because it usually does not. Config-driven spawns (log.showSignature,
#: partial-clone lazy fetch) are an accepted residual. Measured in
#: `docs/research/2026-10-14-run-git-console-flag-spike.md`; every other subcommand (commit,
#: status, ls-files, diff, show, fetch, ...) can reach a hook, filter, textconv, fsmonitor or
#: transport child and keeps CREATE_NO_WINDOW.
_LEAF_CONSOLE_SUBCOMMANDS = frozenset({
    "rev-parse", "rev-list", "merge-base", "symbolic-ref", "show-ref", "for-each-ref",
    "ls-tree", "config", "cat-file", "log",
})

_CONFIG_READ_FLAGS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l"})
_CAT_FILE_MODES = frozenset({"-e", "-t", "-s", "-p"})
_LOG_PLAIN_FLAGS = frozenset({
    "--oneline", "-z", "--first-parent", "--no-merges", "--max-count", "-n", "--skip",
})
_LOG_VALUE_PREFIXES = ("--format=", "--pretty=", "--max-count=", "--skip=")


def _is_leaf_argv(args: Sequence[str]) -> bool:
    """True when the literal `args` provably cannot start a git descendant.

    Skips leading `-C <path>` pairs and `--no-optional-locks`; any other global option (`-c`
    can set core.fsmonitor, a pager or an alias) makes the argv non-leaf.
    """
    argv = list(args)
    i = 0
    while i < len(argv):
        if argv[i] == "-C" and i + 1 < len(argv):
            i += 2
        elif argv[i] == "--no-optional-locks":
            i += 1
        else:
            break
    if i >= len(argv) or argv[i] not in _LEAF_CONSOLE_SUBCOMMANDS:
        return False
    sub, rest = argv[i], argv[i + 1:]
    flags = []
    positionals = []
    for a in rest:
        if a == "--":
            break
        if a.startswith("-"):
            flags.append(a)
        else:
            positionals.append(a)
    if sub == "symbolic-ref":
        # The write forms fire the reference-transaction hook, a console-subsystem child.
        return len(positionals) <= 1 and not any(f in ("-d", "--delete") for f in flags)
    if sub == "config":
        return any(f in _CONFIG_READ_FLAGS for f in flags) and not any(
            f in ("--edit", "-e") for f in flags
        )
    if sub == "cat-file":
        return len(flags) == 1 and flags[0] in _CAT_FILE_MODES
    if sub == "log":
        # `%G?` / `%GS` ... placeholders run gpg, a console-subsystem child.
        if any("%G" in f for f in flags):
            return False
        return all(
            f in _LOG_PLAIN_FLAGS
            or f.startswith(_LOG_VALUE_PREFIXES)
            or (f.startswith("-") and f[1:].isdigit())
            or (f.startswith("-n") and f[2:].isdigit())
            for f in flags
        )
    return True


#: Spliced after the git binary in every spawned argv so auto-gc cannot start inside an engine
#: landing, whatever the repo config says. Argv, not GIT_CONFIG_COUNT env:
#: `scoped_worktree_status` gates on that env var being set. Leaf classification reads the
#: caller's `args`, never this prefix (a global `-c` would make every argv non-leaf).
_GC_AUTO_OFF = ("-c", "gc.auto=0")

# git 2.54's default `geometric` maintenance ignores gc.auto, so porcelain that triggers it also turns it off.
_AUTO_MAINTENANCE_VERBS = frozenset({"commit", "merge", "fetch", "pull", "rebase", "am", "cherry-pick", "revert"})


def _gc_off(args: Sequence[str]) -> Tuple[str, ...]:
    if _AUTO_MAINTENANCE_VERBS.isdisjoint(args):
        return _GC_AUTO_OFF
    return (*_GC_AUTO_OFF, "-c", "maintenance.auto=false")

_GIT_EXE: Optional[str] = None


def _git_exe() -> str:
    """The git binary to spawn: on Windows the real one behind Git for Windows' `cmd/git.exe`.

    That `cmd` redirector starts the real git as a child, so a bare `git` costs two extra
    processes per call (measured 5.0 vs 3.0 job processes for `rev-parse HEAD`). Falls back to
    `"git"` when no sibling real binary exists.
    """
    global _GIT_EXE
    if _GIT_EXE is None:
        found = "git"
        if sys.platform == "win32":
            import shutil

            on_path = shutil.which("git")
            if on_path:
                found = on_path
                root = os.path.dirname(os.path.dirname(on_path))
                if os.path.basename(os.path.dirname(on_path)).lower() == "cmd":
                    for sub in ("ucrt64", "mingw64", "clangarm64", "mingw32"):
                        real = os.path.join(root, sub, "bin", "git.exe")
                        if os.path.isfile(real):
                            found = real
                            break
        _GIT_EXE = found
    return _GIT_EXE


def _console_flags(args: Sequence[str]) -> dict:
    return leaf_spawn_creationflags() if _is_leaf_argv(args) else no_console_creationflags()


class GitResult(NamedTuple):
    """One git invocation's outcome, with the three failure kinds kept
    distinct rather than collapsed onto a single falsy value.

    `returncode` -- git's own exit status; `-1` for a timeout and `127` when
        the process never ran (no `git` on PATH, bad cwd). Both sentinels
        match what the private `_run_git` bodies this seam replaces already
        returned, so a migrating call site's existing `rc != 0` branch keeps
        its meaning.
    `timed_out` -- True ONLY for a genuine `TimeoutExpired`. A caller
        deciding a commit MECHANISM (rather than printing an advisory) needs
        "we could not tell" to be distinguishable from "git said no"; see
        `git.divergence.DivergenceCheckFailed` for the incident that
        distinction closes.
    `stdout` / `stderr` -- decoded text, never `None`; empty strings on a
        timeout or a failed spawn.
    `stdout_bytes` -- git's stdout as the bytes it actually wrote, populated
        ONLY when the call ran in binary mode (`binary=True`, or `input`,
        which implies it). `b""` otherwise, and `b""` on a timeout or a
        failed spawn. It is a SECOND view of the same stream rather than a
        replacement for `stdout`: a `-z` reader needs the undecoded bytes
        (see `run_git`'s `binary` entry), while everything around it -- error
        messages, `git_out`, existing call sites -- keeps reading text, and
        neither should have to know which the other wanted. Last field and
        defaulted, so the four-field keyword constructions in this tree's
        test doubles keep working untouched.
    """

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    stdout_bytes: bytes = b""

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def cause(self) -> str:
        """Why this result is not ok: "timeout" (wall cap hit), "spawn" (127 with
        no output: the process never ran or was not assigned its job), "killed"
        (terminated by signal, or a Windows NTSTATUS exit), "exit" (git's own
        non-zero status), or "ok"."""
        if self.timed_out:
            return "timeout"
        if self.returncode == 0:
            return "ok"
        if self.returncode == 127 and not self.stderr.strip():
            return "spawn"
        if self.returncode < 0 or self.returncode >= 0xC0000000:
            return "killed"
        return "exit"


def _as_bytes(raw) -> bytes:
    return raw if isinstance(raw, bytes) else b""


def _resolve_budget(timeout: Optional[float], remote: bool, bulk: bool = False) -> float:
    """The PROCESS-time budget for one call: the lane's ceiling, narrowed by
    an explicit `timeout` and never widened by one.

    This is DR-349 § 3's `min()`-after-resolution shape, the same one
    `ipc._timeout_for` already applies to `ceremony.*`. A caller passing
    `timeout=CEREMONY_BUDGET_SECS` lands on the budget; a caller passing 30
    for a local read lands on 2.0 and gets no say in it. There is no
    parameter, env var, or call-site argument that resolves above the
    ceiling -- that is the whole reason this function exists rather than
    `timeout or DEFAULT`.

    `bulk=True` selects the bulk-transfer lane, the one ceiling whose size is
    not an engine-op claim: bulk transfer is brightline-exempt, so its budget
    bounds only how long a background leg may run, not box-occupancy. It wins
    over `remote`; a call site passing both is a defect.

    What this value is NOT is the number handed to `subprocess.run` -- see
    `_wall_bound`.
    """
    ceiling = (BULK_TRANSFER_BUDGET_SECS if bulk
               else REMOTE_BUDGET_SECS if remote
               else LOCAL_PLUMBING_BUDGET_SECS)
    if timeout is None:
        return ceiling
    return min(float(timeout), ceiling)


def _wall_bound(timeout: Optional[float], remote: bool, bulk: bool = False) -> float:
    """The WALL-CLOCK argument for `subprocess.run(timeout=)`: this call's
    process-time budget plus the shared box's scheduling cost.

    The two axes are not interchangeable and this function is the only place
    the tree converts between them. See `_SPAWN_SCHEDULING_HEADROOM_SECS`
    for the measurements, and for the defect this split repairs.

    Consequence worth stating, because it is the actual fix: a `timed_out`
    result now means the leg exceeded its budget AND every second of
    scheduling headroom -- i.e. genuinely wedged, not merely queued behind
    peers. That is what makes `GitResult.timed_out` safe for
    `git.divergence.DivergenceCheckFailed`'s caller to treat as
    indeterminate rather than as noise.

    Accepted consequence, stated rather than hidden: a caller narrowing to
    `timeout=0.25` still waits up to 10.25s of wall before giving up. There
    is no way to fail faster on the wall axis without failing on peer load,
    which is the measurement CLAUDE.md forbids acting on. A caller that
    genuinely must bound wall clock is asking a scheduling question, not a
    git question, and does not belong on this seam -- with one sanctioned
    exception: `run_git(wall_cap=)`, for a pool worker whose hold is itself
    a wall bound (`governed_by.governing_commits`). It only shortens the
    wall argument, never a budget.

    Negative-spec: do NOT "simplify" this by folding the headroom into the
    budget constants. The budgets are cited by DR-344's brightline and
    ratcheted against it; a single fat number would let a leg get five times
    slower inside room that was allocated for the scheduler.
    """
    return _resolve_budget(timeout, remote, bulk) + _SPAWN_SCHEDULING_HEADROOM_SECS


def _as_text(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw


# Trap: a remote leg that cannot authenticate silently makes Git Credential
# Manager raise an interactive account picker, and a retrying caller re-raises
# it every few seconds on the operator's desktop. Remote legs fail fast instead.
_NON_INTERACTIVE_CREDENTIALS = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


_POSIX_PACKAGE_BIN_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/local/sbin")


def _with_package_bin_dirs(path_value: str) -> str:
    """Append each existing package-manager bin dir that PATH lacks, so a bare `gh` helper resolves."""
    present = path_value.split(os.pathsep) if path_value else []
    missing = [d for d in _POSIX_PACKAGE_BIN_DIRS if d not in present and os.path.isdir(d)]
    return os.pathsep.join(present + missing) if missing else path_value


def _remote_env(env: Optional[Mapping[str, str]]) -> "dict[str, str]":
    merged = dict(os.environ if env is None else env)
    merged.update(_NON_INTERACTIVE_CREDENTIALS)
    if sys.platform != "win32":
        merged["PATH"] = _with_package_bin_dirs(merged.get("PATH", ""))
    return merged


def run_git(
    args: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    remote: bool = False,
    bulk: bool = False,
    env: Optional[Mapping[str, str]] = None,
    input: Optional[bytes] = None,
    binary: bool = False,
    wall_cap: Optional[float] = None,
) -> GitResult:
    """Run `git <args>` under this seam's bound and return a `GitResult`.

    `args` carries the subcommand and its arguments WITHOUT a leading
    `"git"` -- `run_git(["rev-parse", "HEAD"])`, not
    `run_git(["git", "rev-parse", "HEAD"])`.

    `cwd` -- the directory to run in. A caller that already holds a repo
    root may prefer `["-C", root, ...]` in `args`; both reach the same repo,
    and `-C` additionally survives a cwd that is deleted underneath a
    long-lived process.

    `timeout` -- a PROCESS-time budget, narrow-only, see `_resolve_budget`.
    It is not the wall-clock bound handed to `subprocess.run`; that is this
    value plus `_SPAWN_SCHEDULING_HEADROOM_SECS`, per `_wall_bound`. Omit it
    for ordinary local plumbing; pass the caller's own end-to-end budget
    (`ipc.CEREMONY_BUDGET_SECS`) on a budgeted path so the subprocess bound
    cannot drift from the op that issued it.

    `remote` -- True only for a leg that actually contacts a remote. It
    raises the ceiling to `REMOTE_BUDGET_SECS`, and it is the one flag in
    this module a reviewer should be suspicious of: a `remote=True` call on
    a session, commit, or ceremony path is the defect DR-349 names, not a
    configuration.

    `input` -- BYTES fed to git's stdin, for the `--stdin` forms
    (`check-ignore -z --stdin`, `cat-file --batch-check`, `update-index
    --index-info`). Bytes-only, and that is the whole point: passing `input`
    switches this call to BINARY mode, because Python's text-mode stdin
    wrapper is created with `newline=None` and therefore translates every
    `\\n` you write into `os.linesep` -- `\\r\\n` on Windows. A caller that
    NUL-delimits with `-z` and then has its delimiters silently rewritten
    gets paths git echoes back C-quoted, matching nothing. That is not
    hypothetical: `coordinator/bin/percolate-round.py` carries the scar, and
    the failure surfaced between a publish round's real run and its commit.
    So there is no `str` overload to reach for -- build the bytes yourself
    (`b"\\0".join(...)`) and what git reads is what you wrote. Passing a
    `str` here raises `TypeError` immediately, before any subprocess is
    spawned -- a caller-contract violation, not a git-side failure, so it is
    outside the negative-spec's "never raises" promise (that promise covers
    what git itself can do: time out, be absent, exit non-zero; it was never
    a promise to swallow a wrong-typed argument silently).

    Consequence of binary mode, stated because it is an asymmetry rather
    than a detail: with `input`, `stdout`/`stderr` are decoded here (utf-8,
    `errors="replace"`) WITHOUT universal-newline translation, so a `\\r\\n`
    in git's output survives as `\\r\\n`. Without `input`, text mode
    translates it to `\\n` as it always has. A `--stdin` caller is asking a
    byte-exactness question on both directions of the pipe; every other
    caller keeps the behaviour it has today.

    `--stdin` is also the standard way to keep a BATCHED git call under the
    Windows argv cap, which is the shape
    `tests/test_no_unbatched_per_item_git_spawn.py` pushes modules toward.
    This parameter is what stops that gate and this one from pulling in
    opposite directions.

    `binary` -- capture stdout/stderr UNDECODED and publish them on
    `GitResult.stdout_bytes`. `input` already implies it; this flag is for
    the readers that need byte-exact OUTPUT without having anything to write,
    which is the whole `-z` family (`ls-files -z`, `status --porcelain -z`,
    `check-attr -z`) plus `cat-file --batch`. The reason it must exist is the
    same one that makes `input` bytes-only, pointed the other way: `stdout`
    decodes with `errors="replace"`, so a path byte git cannot decode comes
    back as U+FFFD. For a caller whose entire predicate is "are these bytes
    what the declaration says they are" (`ops/eol/census.py`, deleted with the eol family at K-064 — kept as the clearest worked example of the shape, not as a file to open), that
    substitution IS the bug it is looking for, and for
    a corpus-wide byte probe it is the reason such a helper exists. Text
    mode would also universal-newline-translate a `
` inside a blob,
    which is precisely the difference `ops/eol/repair.py` reads `cat-file
    --batch` to measure. `stdout` stays populated (decoded, `replace`) in
    binary mode too, so an error path can still print something readable.

    An absent wall_cap is `warm.pool_hold.ceiling()` (None off a pool worker); an explicit
    one is min'd with it. A wall_cap shortens the wall-clock timeout to the caller's remaining budget,
    and bounds the post-kill reap to `_CAPPED_REAP_SECS` without waiting on the child at
    pipe close (a git stuck in an uninterruptible read survives SIGKILL).

    Never raises for a git-side failure -- see the module's negative spec.
    Raises `TypeError` immediately if `input` is passed as `str`: that is a
    caller-contract violation, checked before any subprocess is spawned, not
    a failure path this function is promising to swallow.
    """
    if input is not None and not isinstance(input, bytes):
        raise TypeError(
            f"run_git(input=...) is bytes-only, got {type(input).__name__}; "
            "encode it yourself (e.g. b'\\0'.join(...)) -- see this "
            "function's `input` docstring entry for why there is no str "
            "overload."
        )

    import subprocess

    if input is not None:
        mode_kwargs = {"input": input}
    elif binary:
        mode_kwargs = {"stdin": subprocess.DEVNULL}
    else:
        mode_kwargs = {
            "encoding": "utf-8",
            "errors": "replace",
            "stdin": subprocess.DEVNULL,
        }

    # The brightline's second axis, FALLBACK ONLY. `spawn_counter`'s audit hook
    # counts the `subprocess.run` below along with every other spawn in the
    # process, so bumping here unconditionally would double every git call. This
    # site survives for the interpreter that refused the hook: it keeps the
    # git-spawn count that was the counter's whole coverage before the hook
    # existed, rather than dropping to silence. Bumped BEFORE the spawn, not
    # after: process creation is the cost being counted, and a `git` that raises
    # still paid it — counting only on the success path would hide exactly the
    # timeouts worth finding.
    if not spawn_counter.audit_hook_installed():
        spawn_counter.bump()

    # HAND-ROLLED OVER `Popen`, deliberately -- and this comment used to say
    # the exact opposite, for a reason that was half right.
    #
    # What it said: "`subprocess.run`'s own timeout path kills the child and
    # -- on Windows -- re-drains it with a second `communicate()` before
    # re-raising, and `Popen.__exit__` then closes every pipe." Every clause
    # of that is TRUE (`Lib/subprocess.py:556`, under `if _mswindows:`). The
    # conclusion drawn from it was wrong: that second `communicate()` takes
    # NO timeout. Windows accumulates output on reader threads and drains
    # them by joining, so if a reader never reaches EOF the join never
    # returns -- and `kill()` does not close a pipe whose write end a
    # grandchild inherited. `run()` therefore hangs FOREVER on the very path
    # that exists to enforce the bound, and `timeout=` becomes advisory on
    # the platform this repo calls first-class.
    #
    # MEASURED, not reasoned: caught live 2026-08-31 with
    # `faulthandler.dump_traceback_later(60)`, main thread parked at
    # `subprocess.py:556` beneath `subagent_sandbox.engine ::
    # _resolve_git_root_uncached` (`timeout=2.0`) on the PreToolUse(Bash)
    # chain. An external `timeout 600` could not reap it either: SIGTERM
    # cannot land while the main thread sits in `Thread.join()`. Intermittent
    # -- it depends on whether the spawned `git` left an inherited handle
    # open, not on anything here.
    # -> state/bug-backlog/2026-08-31-subprocess-run-s-timeout-does-not-bound-466bceff0ba5.yaml
    #
    # Windows now uses owned regular files below: closing a buffered PIPE in
    # Popen.__exit__ can itself wait on the blocked reader thread. POSIX keeps
    # the existing context-managed communicate path. Both discard output on
    # timeout and return timed_out=True, rather than re-draining after a kill.
    # `mode_kwargs` was built for `subprocess.run`, whose `input=` has no
    # `Popen` equivalent: fed stdin becomes `stdin=PIPE` at construction plus
    # the bytes at `communicate`. Split here rather than reshaping the block
    # above, so the mode/DEVNULL reasoning it carries stays in one place.
    fed_input = mode_kwargs.pop("input", None)
    if fed_input is not None:
        mode_kwargs["stdin"] = subprocess.PIPE
    wall = _wall_bound(timeout, remote, bulk)
    reap_wait = _SPAWN_SCHEDULING_HEADROOM_SECS
    from coordinator_core.warm import pool_hold

    hold = pool_hold.ceiling()
    if hold is not None:
        wall_cap = hold if wall_cap is None else min(float(wall_cap), hold)
    if wall_cap is not None:
        wall = min(wall, float(wall_cap))
        reap_wait = _CAPPED_REAP_SECS
    job = _open_charging_job()
    spawn_flags = _console_flags(args)
    if job is not None:
        spawn_flags = {"creationflags": spawn_flags.get("creationflags", 0) | _CREATE_SUSPENDED}
    # ONE `Popen` site serves both platforms: the budget pins count spawn sites
    # per enclosing function, so a second site doubles every op's live count.
    # Windows hands git owned regular files (a PIPE reader can block behind an
    # inherited writer, including inside Popen.__exit__; files have no reader
    # thread or EOF dependency -- not process-tree containment, the job below
    # only charges CPU); POSIX keeps PIPEs under a context-managed Popen.
    on_windows = sys.platform == "win32"
    try:
        with contextlib.ExitStack() as owned:
            try:
                if on_windows:
                    import tempfile

                    stdout_file = owned.enter_context(tempfile.TemporaryFile(mode="w+b"))
                    stderr_file = owned.enter_context(tempfile.TemporaryFile(mode="w+b"))
                    stdin_file = subprocess.DEVNULL
                    if fed_input is not None:
                        stdin_file = owned.enter_context(tempfile.TemporaryFile(mode="w+b"))
                        stdin_file.write(fed_input)
                        stdin_file.seek(0)
                    io_kwargs = {"stdin": stdin_file, "stdout": stdout_file, "stderr": stderr_file}
                else:
                    io_kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, **mode_kwargs}
                proc = subprocess.Popen(
                    [_git_exe(), *_gc_off(args), *args], cwd=request_cwd.or_bound(cwd),
                    env=_remote_env(env) if remote else (dict(env) if env is not None else None),
                    **io_kwargs,
                    **spawn_flags,
                )
                if not on_windows:
                    if wall_cap is None:
                        owned.enter_context(proc)
                    else:
                        # trap: Popen.__exit__ ends in an untimed wait(); a capped caller closes pipes only.
                        for pipe in (proc.stdin, proc.stdout, proc.stderr):
                            if pipe is not None:
                                owned.callback(pipe.close)
                if job is not None and not _assign_and_resume(job, proc):
                    proc.kill()
                    try:
                        proc.wait(timeout=reap_wait)
                    except subprocess.TimeoutExpired:
                        pass
                    return GitResult(returncode=127, stdout="", stderr="", timed_out=False)
                try:
                    if on_windows:
                        proc.wait(timeout=wall)
                    else:
                        stdout, stderr = proc.communicate(input=fed_input, timeout=wall)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=reap_wait)
                    except subprocess.TimeoutExpired:
                        pass
                    return GitResult(returncode=-1, stdout="", stderr="", timed_out=True)
                if not on_windows:
                    return GitResult(
                        returncode=proc.returncode,
                        stdout=_as_text(stdout),
                        stderr=_as_text(stderr),
                        timed_out=False,
                        stdout_bytes=_as_bytes(stdout),
                    )
                stdout_file.seek(0)
                stderr_file.seek(0)
                raw_stdout, raw_stderr = stdout_file.read(), stderr_file.read()
                stdout, stderr = _as_text(raw_stdout), _as_text(raw_stderr)
                if input is None and not binary:
                    # Preserve Popen text mode's universal-newline contract.
                    stdout = stdout.replace("\r\n", "\n").replace("\r", "\n")
                    stderr = stderr.replace("\r\n", "\n").replace("\r", "\n")
                return GitResult(proc.returncode, stdout, stderr, False,
                                 raw_stdout if input is not None or binary else b"")
            finally:
                # Account/close before releasing any inherited I/O handles.
                # Closing this accounting job does NOT kill descendants.
                if job is not None:
                    _charge_and_close_job(job)
    except OSError:
        return GitResult(returncode=127, stdout="", stderr="", timed_out=False)


@contextlib.contextmanager
def run_git_stream(
    args: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    remote: bool = False,
    bulk: bool = False,
    env: Optional[Mapping[str, str]] = None,
    stderr=None,
    text: bool = False,
):
    """Yield a `Popen` for `git <args>` with `stdout=PIPE`, read incrementally by the caller.

    For output that must not be buffered whole (`git archive` into a tar reader). Same
    console flags, spawn accounting and Windows job charging as `run_git`.
    `stderr` is passed to `Popen` as given; the default is DEVNULL because an unread PIPE
    deadlocks a streaming reader. `timeout=None` sets no deadline; a number arms a wall
    watchdog of `_wall_bound(timeout, remote)` that kills the child, after which the reader
    sees EOF and the caller reads `proc.returncode`.

    On exit the child is killed if still running, reaped, its pipes closed and its job
    charged, on every path including an exception in the body. Raises `OSError` when git
    cannot be spawned, unlike `run_git`: there is no result object to carry it.
    """
    import subprocess
    import threading

    if not spawn_counter.audit_hook_installed():
        spawn_counter.bump()
    job = _open_charging_job()
    spawn_flags = _console_flags(args)
    if job is not None:
        spawn_flags = {"creationflags": spawn_flags.get("creationflags", 0) | _CREATE_SUSPENDED}
    timer = None
    try:
        with subprocess.Popen(
            [_git_exe(), *_gc_off(args), *args],
            cwd=request_cwd.or_bound(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if stderr is None else stderr,
            env=_remote_env(env) if remote else (dict(env) if env is not None else None),
            text=text,
            **spawn_flags,
        ) as proc:
            try:
                if job is not None and not _assign_and_resume(job, proc):
                    proc.kill()
                    raise OSError("git could not be resumed inside its charging job")
                if timeout is not None:
                    timer = threading.Timer(_wall_bound(timeout, remote, bulk), proc.kill)
                    timer.daemon = True
                    timer.start()
                yield proc
            finally:
                if timer is not None:
                    timer.cancel()
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=_SPAWN_SCHEDULING_HEADROOM_SECS)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        if job is not None:
            _charge_and_close_job(job)


def git_ok(args: Sequence[str], **kwargs) -> bool:
    return run_git(args, **kwargs).ok


def git_out(args: Sequence[str], **kwargs) -> Optional[str]:
    """Stripped stdout of a SUCCESSFUL `git <args>`, else None.

    `None` means "no answer" (git failed, timed out, or never ran). A
    successful call with empty stdout returns the EMPTY STRING, not `None`
    -- `git rev-parse --show-prefix` at the repo toplevel legitimately emits
    nothing, and collapsing that onto the failure value is the bug
    `git/repo_root.py`'s "Negative caching" section records having shipped
    once already.
    """
    result = run_git(args, **kwargs)
    if not result.ok:
        return None
    return result.stdout.strip()
