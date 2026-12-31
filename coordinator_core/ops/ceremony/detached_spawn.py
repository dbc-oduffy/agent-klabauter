"""
coordinator_core.ops.ceremony.detached_spawn — one shared detached-CLI-spawn helper.

Purpose: `coordinator_core.hooks.auto_push.spawn_detached_push` proved the platform-correct
respawn-Popen shape (POSIX ``start_new_session=True`` / Windows detached creation flags,
``stdin=stdout=stderr=DEVNULL``, respawn by resolved absolute path, never ``-m``) for spawning
a detached housekeeping child that must outlive its parent without blocking it or holding open
its parent's pipes. C17's other chunks (C2/C5/C14) each need that exact same discipline for a
different target script; this module factors it into ONE call so the Windows-vs-POSIX flag
selection, stdio redirection, and interpreter-resolution fallback are get-right-once, not
hand-copied per call site and independently drift-prone.

GAP CLOSED 2026-08-21 (state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md): the
precedent above carries TWO more properties this module had not copied -- `script_path`
resolved against a fixed anchor rather than the calling process's own `os.getcwd()` (auto_push
uses `__file__`, itself immune to caller cwd; this module now uses `repo_root`, its own
explicit parameter, for the same reason), and the child's `PYTHONPATH` carrying that anchor's
directory so `import coordinator_core` inside the child resolves the INTENDED tree rather than
whatever this box's ambient editable install happens to be pinned to. Missing either one
produced a detached child that either could not find its own script or booted against the
wrong engine root -- both silently, both indistinguishable from success at this call site's own
`True`/`False` return. See `spawn_detached`'s and `_child_env`'s own docstrings.

Contract: `spawn_detached(script_path, args)` NEVER raises into its caller. Any failure to
resolve an interpreter, or any exception raised by `subprocess.Popen` itself, is caught and
appended to the shared housekeeping-failures log (below) — the spawn is fire-and-forget
best-effort; housekeeping is ambient, async, invisible, fail-loud only via the log, never via
an exception surfacing on the caller's (commit/session-critical) path.

Housekeeping-failures log convention (the write side; C17b builds the read/surface side
against this contract):

- Path: ``<repo_root>/state/housekeeping-failures.log`` — one shared, append-only log for
  every `spawn_detached` call site across the repo (NOT split per-caller), mirroring the
  single shared `.git/push-failures.log` precedent in `auto_push.py`.
- Format: ONE record per line, UTF-8, newline-terminated, fields in this exact order,
  space-separated, no field itself containing a raw newline (multi-line detail is escaped to
  literal ``\\n`` before being written):
  ``[<ISO-8601 UTC timestamp, %Y-%m-%dT%H:%M:%SZ>] SPAWN FAILED script=<script_path> args=<repr of the args tuple/list> :: <error class name>: <error message, \\n-escaped>``
- Example line:
  ``[2026-07-23T18:04:11Z] SPAWN FAILED script=/repo/coordinator_core/ops/foo_cli.py args=['--x', '1'] :: FileNotFoundError: [Errno 2] No such file or directory``
- Append mode (``"a"``), `encoding="utf-8"`. If the log write itself fails (e.g. `state/`
  unwritable), the failure is swallowed silently by `spawn_detached` too — this helper's
  contract is "never raise", full stop, even when its own forensics can't be recorded.

Negative-spec:
  - Does NOT convert any existing call site (`auto_push.spawn_detached_push` stays exactly
    as it is in this chunk) — helper + test only, per C17a's remit.
  - Does NOT retry a failed spawn — a failed spawn is recorded once and dropped; retry policy
    (if any) is the caller's concern, not this helper's.
  - Does NOT choose the child's own housekeeping-outcome log path or format — this module
    only defines the PARENT-side "I could not even spawn you" record. A successfully spawned
    child's own non-zero-exit/exception outcome is a separate C17b-consumed contract the
    child script itself is responsible for appending, to the SAME log path.
  - Does NOT ever become an in-process call. `spawn_detached`'s Popen is a deliberate
    isolation boundary, not an unconverted self-spawn: detachment (the child outliving the
    parent) is the entire reason this module exists. See `spawn_detached`'s own docstring and
    state/audits/2026-08-06-self-spawn-isolation-boundary-classification.md.

C17b (this module's second layer, added 2026-07-23) supplies that child-side contract plus
the read/clear half of the surfacing mechanism:

- `record_child_failure(repo_root, script_path, exit_code=..., exc=...)` — a spawned
  housekeeping CLI's own top-level error handling calls this on non-zero exit or an
  uncaught exception. Distinguishable verb ``CHILD FAILED`` (vs. the parent's
  ``SPAWN FAILED``) so a reader can tell "never even started" from "ran and failed" apart.
  Never raises; a no-op call (no exit_code, no exc) records nothing.
- `read_failures_log(repo_root)` — non-destructive peek of the log's current content, used
  by `coordinator_core.orientation.regenerate_cache.build_cache` to embed non-empty content
  into the orientation cache's ``## Housekeeping`` section (the surfacing occasion — see
  that module's docstring for why the orientation cache, not session boot's own stdout, is
  the reachable surface).
- `clear_failures_log(repo_root)` — best-effort truncate, called by EVERY orientation-cache
  write path (the CLI trampoline, the RPC handler, and `patch_pinboard_only`'s own fast-path
  write — `coordinator_core.orientation.regenerate_cache`) AFTER a successful (non-``--check``)
  write that embedded the log's content, so each failure record is delivered to the EM exactly
  once rather than repeating forever. `patch_pinboard_only` did not honour this until
  2026-07-28 (a third write path that delivered content without ever clearing — see that
  module's docstring, Defect 1 in
  cross-repo/inbox/2026-07-28-example-retrieval-repo-em-orientation-cache-housekeeping-flood.md); all
  three write paths now do.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

# Generator-provenance declaration: every write in this module targets
# state/housekeeping-failures.log, which is gitignored (.gitignore:78,
# `*.log`) -- never a tracked repo artifact.
GENERATES = []

_FAILURES_LOG_RELPATH = ("state", "housekeeping-failures.log")
_FAILURES_ARCHIVE_RELPATH = ("state", "housekeeping-failures.archive.log")

# Bound on the retained archive. Drained records are appended, then the head is dropped
# until the file fits — a ring buffer in a flat file. Sized so a month of drains on a
# 50-70-session box stays resident without the file becoming a disk-space question.
_FAILURES_ARCHIVE_MAX_BYTES = 2 * 1024 * 1024


def housekeeping_failures_log_path(repo_root: str) -> Path:
    """Return the shared housekeeping-failures log path for `repo_root`.

    Single well-known location so C17b's reader and every `spawn_detached` writer agree on
    where to look without re-deriving the join in more than one place.
    """
    return Path(repo_root, *_FAILURES_LOG_RELPATH)


def housekeeping_failures_archive_path(repo_root: str) -> Path:
    """Return the retained-history counterpart of `housekeeping_failures_log_path`.

    The live log is deliver-once and drains to empty on read (`clear_failures_log`), so on
    its own it can answer "what failed just now" but never "how often does this fail" — a
    measurement gap that left the engine-churn breakage rate unanswerable from the record
    the question's own spec named as its primary source
    (`state/handoffs/2026-08-15-engine-runs-from-builds-not-the-live-tree.md`, AC-1).
    This path is where the drain lands so the rate stays derivable after the fact.

    Negative spec: this is NOT a second delivery channel. Nothing reads it to surface
    records to an EM — `read_failures_log` deliberately does not consult it, so the
    deliver-once contract the live log carries is unchanged by its existence.
    """
    return Path(repo_root, *_FAILURES_ARCHIVE_RELPATH)


def _resolve_python_exe() -> str | None:
    """Resolve the interpreter to respawn with: `sys.executable` first, falling back to
    `python3`/`python` on PATH. Mirrors `auto_push._resolve_python_exe`'s fallback order so
    the two proven-precedent and new shared helper never silently diverge on this policy.
    """
    return sys.executable or shutil.which("python3") or shutil.which("python")


def _configured_python() -> str | None:
    """The configured pin (`COORDINATOR_PYTHON`, else machine-local `coordinator.python`)
    when it is an absolute file that can start, a Windows windowless pin as its console sibling.
    Reads the registry in-process: starts no process."""
    from coordinator_core import pyresolve

    pin = pyresolve.pinned_python_bin_in_process()
    if not pin or not (os.path.isabs(pin) and os.path.isfile(pin) and _can_start(pin)):
        return None
    return pyresolve.normalised_interpreter(pin)


def _can_start(python: str) -> bool:
    """False for an interpreter that is not executable, or a venv's whose base install is gone.
    Starts no process."""
    if os.name != "nt" and not os.access(python, os.X_OK):
        return False
    try:
        config = (Path(python).parent.parent / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return True
    homes = [value.strip() for key, _, value in (line.partition("=") for line in config.splitlines())
             if key.strip().lower() == "home"]
    return all(os.path.isdir(home) for home in homes)


def _recorded_python() -> str | None:
    """The interpreter the installed door records (settings home `bin/door.python.txt`),
    when it is an absolute existing file."""
    from coordinator_core._settings_home import settings_home

    recorded = Path((settings_home() / "bin" / "door.python.txt").read_text(encoding="utf-8").strip())
    return str(recorded) if recorded.is_absolute() and recorded.is_file() else None


def _warm_python() -> str | None:
    """The interpreter a warm script starts under: the configured pin, else the door's
    record, else None. Under a `pythonw.exe` parent, its windowless sibling. Starts no
    process. Never raises."""
    chosen = None
    for source in (_configured_python, _recorded_python):
        try:
            chosen = source()
        except Exception:  # noqa: BLE001 -- spawn_detached never raises; try the next source
            continue
        if chosen:
            break
    if not chosen or Path(sys.executable or "").name.lower() != "pythonw.exe":
        return chosen
    try:
        from coordinator_core.install.host_sampler_scheduler import _windowless_python

        return _windowless_python(chosen)
    except Exception:  # noqa: BLE001 -- spawn_detached never raises
        return chosen


def _windows_detached_flags() -> int:
    """Compose the Windows-only detached-process creation flags.

    Mirrors `auto_push._windows_detached_flags` verbatim: CREATE_NEW_PROCESS_GROUP |
    CREATE_NO_WINDOW, each looked up via `getattr` so the module
    still imports cleanly on POSIX (where these constants don't exist on `subprocess`).

    negative-spec -- DETACHED_PROCESS MUST NOT be reintroduced here, and ORing it with
    CREATE_NO_WINDOW is NOT a middle ground: Win32 documents CREATE_NO_WINDOW as IGNORED
    whenever DETACHED_PROCESS or CREATE_NEW_CONSOLE is also set. This function carried
    exactly that combination and so read as console-suppressed while behaving as bare
    DETACHED_PROCESS -- measured as 6 visible `conhost.exe` windows across 3 spawns,
    versus 0 once DETACHED_PROCESS was dropped.

    DETACHED_PROCESS leaves the child with no console, so every descendant allocates its
    own WINDOWED one; CREATE_NO_WINDOW gives it a WINDOWLESS console that the whole
    subtree inherits. Detached lifetime is unaffected and was measured, not assumed --
    see this module's `spawn_detached` docstring, whose outlive-the-parent contract this
    change preserves.

    Measurement: `state/audits/2026-08-21-detached-process-console-window-storm.md`.
    """
    flags = 0
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return flags


def _log_spawn_failure(repo_root: str, script_path: str, args: Sequence[str], exc: BaseException) -> None:
    """Best-effort append a spawn-failure record to the shared housekeeping-failures log.

    Swallows its own OSError -- this is the last-resort forensics path for a helper whose
    entire contract is "never raise"; a failure to write the log must not become a second,
    louder failure.
    """
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    detail = f"{type(exc).__name__}: {exc}".replace("\n", "\\n").replace("\r", "\\r")
    line = f"[{timestamp}] SPAWN FAILED script={script_path} args={list(args)!r} :: {detail}\n"
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except OSError:
        pass


_LIVE_TREE_ENV_VARS = ("COORDINATOR_ENGINE_ROOT",)

# Directory containing the `coordinator_core` package this module was imported from.
_ENGINE_ROOT = str(Path(__file__).resolve().parents[3])


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _child_engine_root(repo_root: str, script_path: str) -> str:
    """The tree a child's engine code comes from: this module's own, except a `coordinator_core/warm/` script
    aimed at another published engine (it carries `_engine_stamp`), which runs that engine's code. A handover
    run from a source checkout starts the engine it moved, never a pair out of the checkout."""
    target = Path(repo_root)
    if Path(script_path).parent.name == "warm" and (target / "coordinator_core" / "_engine_stamp").is_file():
        return str(target)
    return _ENGINE_ROOT


def _warm_spawn_refused_for_test(resolved_path: Path) -> bool:
    """True when a test-marked process, with no test-isolated runtime base, targets a
    `coordinator_core/warm/` script: such a spawn would become the box's warm server.
    The single choke point for the client, front door and supervisor delegates.
    """
    if resolved_path.parent.name != "warm":
        return False
    from coordinator_core.warm.client import process_is_test_marked

    return process_is_test_marked() and not os.environ.get("COORDINATOR_WARM_RUNTIME_BASE")


def _child_env(repo_root: str, env_extra: "dict | None" = None, engine_root: "str | None" = None) -> dict:
    """Build the detached child's environment: `PYTHONPATH` with the launching engine's own
    package root (`engine_root`, default `_ENGINE_ROOT`) PREPENDED, then `repo_root` (when it is a different tree),
    then anything already there; everything else inherited from this process's own `os.environ`.

    The engine root leads so `import coordinator_core` in the child resolves the engine that
    launched it, never the served repo's copy: a served tree mid-edit, or lacking a symbol the
    engine needs, must not break the engine's own child. `repo_root` stays on the path (after
    the engine) for its non-`coordinator_core` modules, and remains the child's cwd/argument.
    The `PathFinder`-before-editable-finder reasoning below holds for the engine root.

    Mirrors `auto_push._respawn_env`'s `_agent_klabauter_package_root()` injection -- the SAME
    defect class, the SAME proven fix. That precedent's own docstring names it exactly:
    "Both respawn call sites launch the child by resolved ABSOLUTE SCRIPT PATH, never
    `-m` ... Running the script directly puts only `<pkg>/hooks/` on `sys.path[0]`, so
    `coordinator_core` itself isn't importable regardless of cwd" -- fixed there by
    prepending the package's own containing directory to `PYTHONPATH`, not by switching
    to `-m`. This module's own prior form respawned by absolute script path but never
    carried this half of the precedent, which is exactly the gap this function closes:
    without it, `import coordinator_core` inside the child resolves via whichever
    finder in `sys.meta_path` answers first once `sys.path[0]` (the SCRIPT's own
    directory, not `repo_root`) comes up empty -- on this box, this box's editable
    install's own finder, unconditionally pointing at wherever `pip install -e` last
    ran, regardless of which `repo_root` this call meant to serve. `PathFinder` is
    checked before any editable-install finder in `sys.meta_path` (verified live,
    2026-08-21), so a `repo_root` reachable via `PYTHONPATH` wins the resolution before
    that finder is ever consulted -- deterministically, regardless of both the calling
    process's cwd and this box's ambient editable-install pin.

    `site_free=True` starts the child with `-S` (no site import, ~30ms saved) and appends the
    parent's purelib, platlib and user site to `PYTHONPATH`; `.pth`-based editable installs are NOT
    processed, so only enable it for a script whose imports resolve from `repo_root` plus
    site-packages.

    `env_extra` adds child-only variables. It exists so a caller can hand the child a
    value WITHOUT writing to this process's own `os.environ`: an interpreter-global env
    write outlives the call, is inherited by every later subprocess this process spawns,
    and so silently mislabels an unrelated child (`warm.client._spawn_once`'s spawn-epoch
    stamp is the live case -- a stale one inherited by a differently-routed spawn would
    have produced a FABRICATED boot measurement in the file that exists to settle how
    long boot takes). The repo's own env-leak fixture catches the write; this parameter
    is the fix it points at.

    Scrubs `COORDINATOR_WARM_BOOT_WAIT_SECS`: a detached child outlives the
    hook that spawned it, so a hook-scoped "I am a hook, do not block" value
    becomes a lie the moment it crosses this boundary. `_hook_boot.py` sets
    it to 0 deliberately and unconditionally and must stay unchanged -- that
    is correct for a hook, not for the warm server or its descendants, which
    otherwise inherit 0 for their whole lifetime (confirmed live: PID 17188
    carried both `COORDINATOR_WARM_BOOT_WAIT_SECS=0` and `CLAUDE_PLUGIN_ROOT`,
    the latter set by the harness only for hook processes). Scrub here, not
    at the setter -- `_hook_boot.py` lives in a repo agent-klabauter does not own, and
    this function's parent-dies/child-persists boundary is where the value
    stops being true.

    Pins `_LIVE_TREE_ENV_VARS` to `_ENGINE_ROOT` when the parent carries one naming a different
    tree: the child imports `_ENGINE_ROOT`'s `coordinator_core`, so an inherited override pointing
    at any other working tree makes every hook in the child's engine raise a
    provenance divergence. An unset variable stays unset; unrelated variables are untouched.
    """
    engine_root = engine_root or _ENGINE_ROOT
    env = dict(os.environ)
    env.pop("COORDINATOR_WARM_BOOT_WAIT_SECS", None)
    # A child never inherits its builder's ledger key: only an explicit `record_owner` records a spawn.
    env.pop("COORDINATOR_ENGINE_CHILD_OWNER", None)
    # A detached child outlives the pytest that spawned it; inherited test markers make a
    # box-wide warm server classify every live hook as a test (RealSettingsHomeLeakError).
    from coordinator_core.warm.client import scrub_test_env

    scrub_test_env(env)
    for var in _LIVE_TREE_ENV_VARS:
        inherited = env.get(var)
        if inherited and _canonical(inherited) != _canonical(engine_root):
            env[var] = engine_root
    existing = env.get("PYTHONPATH", "")
    roots = [engine_root]
    if _canonical(repo_root) != _canonical(engine_root):
        roots.append(repo_root)
    env["PYTHONPATH"] = os.pathsep.join(roots + ([existing] if existing else []))
    if env_extra:
        env.update(env_extra)
    return env


_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_POSIX_NICE_VALUE = 10
_CALLER_SECURITY_SESSION = 0xFFFFFFFF
_SESSION_HAS_GRAPHIC_ACCESS = 0x0010


def _darwin_lacks_graphic_session() -> bool:
    """True on macOS when the calling process's SecuritySession lacks `sessionHasGraphicAccess`
    (e.g. an off-box SSH `Background` session); False in Aqua or on any probe failure."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        lib = ctypes.util.find_library("Security")
        if not lib:
            return False
        sec = ctypes.CDLL(lib)
        sess_id = ctypes.c_uint32(0)
        attrs = ctypes.c_uint32(0)
        rc = sec.SessionGetInfo(
            ctypes.c_uint32(_CALLER_SECURITY_SESSION),
            ctypes.byref(sess_id),
            ctypes.byref(attrs),
        )
        return rc == 0 and not bool(attrs.value & _SESSION_HAS_GRAPHIC_ACCESS)
    except Exception:  # noqa: BLE001 -- never fail a spawn on an audit-session probe
        return False


def desktop_session_refused() -> bool:
    """True when a warm server spawned from here would never run: macOS refuses `launchctl asuser` ("Could not switch
    to audit session") to an SSH Background session, and the refusal reaches only the child's discarded stderr."""
    if not _darwin_lacks_graphic_session():
        return False
    launchctl = _darwin_launchctl_exe()
    if launchctl is None or not hasattr(os, "getuid"):
        return False
    try:
        return subprocess.run(
            [launchctl, "asuser", str(os.getuid()), "/usr/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return True


def _darwin_launchctl_exe() -> str | None:
    cand = shutil.which("launchctl") or os.path.join(os.sep, "bin", "launchctl")
    return cand if os.path.isfile(cand) and (os.name == "nt" or os.access(cand, os.X_OK)) else None


def _posix_nice_exe() -> str | None:
    """Absolute path of the POSIX `nice` utility, or None when it is not installed."""
    for cand in (os.path.join(os.sep, "usr", "bin", "nice"), shutil.which("nice")):
        if cand and os.path.isfile(cand) and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand
    return None


def spawn_detached(
    repo_root: str,
    script_path: str,
    args: Sequence[str] | None = None,
    env_extra: "dict | None" = None,
    site_free: bool = False,
    stderr_path: "str | os.PathLike | None" = None,
    *,
    low_priority: bool = False,
    record_owner: "str | None" = None,
) -> bool:
    """Spawn `script_path` as a detached child process, fully disowned from the parent's
    stdio, on both POSIX and Windows -- the shared shape C17's other chunks (C2/C5/C14)
    reuse instead of hand-copying `auto_push.spawn_detached_push`'s Popen block.

    `record_owner`, when set, spawns through `engine_children.spawn_recorded` so the child (and, on Windows,
    its job's descendants) is recorded under that owner's ledger and reaped by `reap_owner(record_owner)`.
    Only an explicit keyword records: the ambient COORDINATOR_ENGINE_CHILD_OWNER is scrubbed from every child
    env. A ledger that cannot be written still spawns, and the spawn is logged unrecorded.

    `low_priority=True` starts a CPU-bound child below the parent's priority so it cannot
    starve a latency-sensitive caller: Windows ORs BELOW_NORMAL_PRIORITY_CLASS into the
    creation flags; POSIX prefixes the target argv with `nice -n 10`, so the child exec
    chain lowers its own priority before the target runs (no post-spawn `setpriority`
    that can EPERM, and no `preexec_fn`, unsafe in a multithreaded parent). Without a
    `nice` binary the child runs at normal priority and the spawn still succeeds.

    `stderr_path`, when given, receives the child's stderr (file truncated per spawn) so a
    death before the child's own guard leaves a tail; an unopenable path falls back to DEVNULL.

    A `coordinator_core/warm/` script starts under the configured `coordinator.python`, else
    the installed door's record (`_warm_python`); every other script, and any `site_free`
    spawn, under this one.

    Respawns by the RESOLVED ABSOLUTE interpreter path against `script_path` (never `-m`),
    matching the proven precedent: a module-relative import can silently fail to resolve
    depending on the caller's cwd, and a detached child's failure is invisible, so the
    respawn form itself must not be the thing that breaks.

    THE FIX THIS ROW CARRIES (found 2026-08-21, state/handoffs/2026-08-21_103635_
    reaching-the-warm-engine.md): `script_path` is now resolved against `repo_root`
    (`Path(repo_root) / script_path` when relative; unchanged when already absolute --
    `Path.__truediv__` discards the left operand for an absolute right one, so this is a
    no-op for a caller that already passes an absolute path), NEVER against this
    process's own `os.getcwd()`. A relative `script_path` resolved via bare
    `os.path.abspath` depends on whichever cwd the CALLING process happens to have --
    for `warm.client._spawn_once` and `ops.session.warm_start.warm_start`, that is
    whichever of ~20 fleet repos the session issuing the call happens to be in, almost
    never `repo_root` itself. Confirmed live: from an unrelated cwd, the prior form
    resolved to a nonexistent path and the spawned interpreter exited(2) "can't open
    file" before a single line of this repo's code ran -- silently, because a detached
    child's stdio is DEVNULL'd by design and its exit code is never read (see this
    docstring's own "NEVER raises" paragraph). `cwd=repo_root` is now also passed to
    `Popen` explicitly, so the child's OWN relative-path assumptions (state/ writes,
    breadcrumbs) are anchored the same deterministic way, never to whatever cwd this
    process inherited. See `_child_env`'s own docstring for the second half of this
    fix (the `PYTHONPATH` injection) -- resolving the script path alone is not enough;
    even a correctly-found script still imported the WRONG `coordinator_core` without it
    (confirmed live: the resolved-path fix in isolation still fell through to this box's
    ambient editable-install pin and raised `UnstampedEngineRootError`).

    NEVER raises. Returns True if `Popen` was invoked without raising (the child's own
    eventual exit code is NOT observed here -- this call only asserts the spawn itself
    didn't fail), False if interpreter resolution, the resolved script's own existence, or
    `Popen` itself failed; every one of those three is appended to the shared
    housekeeping-failures log before returning False -- the script-existence check is new
    with this row (a single `Path.exists()` stat, paid once per spawn attempt, never on
    the warm dispatch hot path this function is not called from) and exists because the
    prior code had no way to distinguish "found the file, spawned it" from "resolved to
    nothing, spawned a doomed interpreter anyway" -- both returned `True`.

    Deliberate isolation boundary -- MUST NOT be converted to an in-process
    call, ever, under any future refactor of this arm. Mechanism: detached
    lifetime -- the entire point of this function is that the child MUST
    outlive the parent process (start_new_session on POSIX / an own-process-group,
    windowless spawn on Windows -- see `_windows_detached_flags` for why that is
    NOT DETACHED_PROCESS, stdio redirected to DEVNULL). An in-process call cannot
    outlive the interpreter that made it: the parent process exiting (or the
    caller's own process being reaped) would take the "detached" work down
    with it, defeating the reason this function exists. See
    state/audits/2026-08-06-self-spawn-isolation-boundary-classification.md.
    """
    args = list(args) if args is not None else []
    engine_root = _child_engine_root(repo_root, script_path)
    resolved_path = Path(repo_root) / script_path
    if not Path(script_path).is_absolute():
        engine_copy = Path(engine_root) / script_path
        if engine_copy.is_file():
            resolved_path = engine_copy
    script_path = str(resolved_path)
    if _warm_spawn_refused_for_test(resolved_path):
        return False
    python_exe = None
    # `site_free` appends this interpreter's own purelib, so it must keep this interpreter.
    if resolved_path.parent.name == "warm" and not site_free:
        python_exe = _warm_python()
    python_exe = python_exe or _resolve_python_exe()
    if not python_exe:
        _log_spawn_failure(
            repo_root, script_path, args, RuntimeError("no python interpreter resolvable")
        )
        return False
    if not resolved_path.is_file():
        _log_spawn_failure(
            repo_root, script_path, args,
            FileNotFoundError(f"resolved script does not exist: {resolved_path}"),
        )
        return False

    popen_kwargs: dict = {}
    posix = hasattr(os, "fork")
    if posix:
        # POSIX: start_new_session=True detaches the child from the parent's session so it
        # survives the parent returning -- the fork-free equivalent of os.setsid().
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = _windows_detached_flags()
        if low_priority:
            popen_kwargs["creationflags"] |= _BELOW_NORMAL_PRIORITY_CLASS

    argv = [python_exe, script_path, *args]
    child_env = _child_env(repo_root, env_extra, engine_root)
    if site_free:
        # `-S` skips site import; never `-I`, which would drop the PYTHONPATH above. The
        # parent's package folders are appended so third-party imports still resolve.
        import site
        import sysconfig

        argv.insert(1, "-S")
        paths = sysconfig.get_paths()
        # trap: `pip install --user` puts packages in the user site alone, and `-S` drops that too.
        user_site = [site.getusersitepackages()] if site.ENABLE_USER_SITE else []
        for key in dict.fromkeys((paths["purelib"], paths["platlib"], *user_site)):
            child_env["PYTHONPATH"] += os.pathsep + key
    if low_priority and posix:
        nice_exe = _posix_nice_exe()
        if nice_exe is not None:
            argv = [nice_exe, "-n", str(_POSIX_NICE_VALUE), *argv]
    if resolved_path.parent.name == "warm" and _darwin_lacks_graphic_session():
        launchctl = _darwin_launchctl_exe()
        if launchctl is not None and hasattr(os, "getuid"):
            # external-constraint: off-box SSH lands in Darwin's Background session without Keychain
            # access (errSecInteractionNotAllowed); `launchctl asuser <uid>` adopts the user's
            # bootstrap and security audit session while preserving cwd and env.
            argv = [launchctl, "asuser", str(os.getuid()), *argv]

    stderr_target: object = subprocess.DEVNULL
    stderr_fh = None
    if stderr_path is not None:
        try:
            Path(stderr_path).parent.mkdir(parents=True, exist_ok=True)
            stderr_fh = open(stderr_path, "wb")
            stderr_target = stderr_fh
        except OSError:
            stderr_fh = None
    try:
        if record_owner:
            from coordinator_core.ops import engine_children

            spawn = engine_children.spawn_recorded
            popen_args: tuple = (argv, record_owner)
        else:
            spawn = subprocess.Popen
            popen_args = (argv,)
        proc = spawn(
            *popen_args,
            cwd=repo_root,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            close_fds=True,
            **popen_kwargs,
        )
        unrecorded = getattr(proc, "engine_child_unrecorded", None) if record_owner else None
        if isinstance(unrecorded, str) and unrecorded:
            _log_spawn_failure(repo_root, script_path, args, RuntimeError(f"spawned but not recorded: {unrecorded}"))
    except Exception as exc:  # noqa: BLE001 -- helper contract is "never raise into caller"
        _log_spawn_failure(repo_root, script_path, args, exc)
        return False
    finally:
        if stderr_fh is not None:
            stderr_fh.close()
    return True


def record_child_failure(
    repo_root: str,
    script_path: str,
    *,
    exit_code: int | None = None,
    exc: BaseException | None = None,
) -> None:
    """Best-effort append a CHILD-side outcome record to the shared housekeeping-failures
    log — the counterpart to `_log_spawn_failure`'s parent-side "I could not even spawn
    you" record (module docstring). A spawned housekeeping CLI calls this from its own
    top-level error handling when IT (not its parent's spawn attempt) exits non-zero or
    raises, so a failure downstream of a successful spawn is not silently lost.

    Distinguishable from the parent-side record by its own ``CHILD FAILED`` verb (vs.
    ``SPAWN FAILED``) so a reader — human or the orientation-cache surfacing pass — can
    tell "never even started" from "ran and failed" apart at a glance.

    No-op (records nothing) if neither a non-zero `exit_code` nor `exc` is supplied —
    nothing to record. NEVER raises, matching this module's whole-file contract.
    """
    if exc is None and not exit_code:
        return
    script_path = os.path.abspath(script_path)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if exc is not None:
        detail = f"{type(exc).__name__}: {exc}".replace("\n", "\\n").replace("\r", "\\r")
    else:
        detail = f"non-zero exit {exit_code}"
    line = f"[{timestamp}] CHILD FAILED script={script_path} :: {detail}\n"
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except OSError:
        pass


#: Per-reader delivery cursor, one file per session, beside the log it tracks.
#: `.log`-suffixed so the existing `*.log` gitignore rule (.gitignore:78) covers
#: it without a second rule to keep in sync.
_CURSOR_RELPATH_TEMPLATE = ("state", "housekeeping-cursor-{key}.log")


def housekeeping_cursor_path(repo_root: str, cursor_key: str) -> Path:
    """Delivery cursor for one reader of the shared failures log."""
    safe = "".join(c for c in cursor_key if c.isalnum() or c in "-_")[:64] or "unkeyed"
    return Path(repo_root, _CURSOR_RELPATH_TEMPLATE[0],
                _CURSOR_RELPATH_TEMPLATE[1].format(key=safe))


def read_failures_log(repo_root: str, cursor_key: "str | None" = None) -> str:
    """Non-destructive peek of the shared housekeeping-failures log's content.

    Returns "" if the log is absent or unreadable. Never raises. Used by the
    orientation-cache regen (C17b's surfacing occasion) to decide whether a
    ``## Housekeeping`` section is warranted, WITHOUT clearing anything itself — a
    ``--check`` dry run must stay a true dry run.

    ``cursor_key``, when supplied, makes delivery PER-READER: only the bytes
    appended since that key last called `advance_failures_cursor` are returned.

    Why this exists rather than the drain it replaces: the log is one shared file
    and ~50 sessions read it, but the old contract cleared it on delivery, so the
    first session to regenerate its orientation cache consumed every record and
    the other ~49 never saw them. "Deliver each record exactly once" was written
    for one reader and deployed against fifty, which made surfacing a lottery —
    a record was almost always cleared by a session other than the one that would
    have displayed it. Per-reader cursors deliver each record exactly once TO EACH
    READER, which is what the contract meant, and the shared file stops being
    destructively read at all.
    """
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        raw = log_path.read_bytes()
    except OSError:
        return ""
    if cursor_key is None:
        return raw.decode("utf-8", errors="replace")

    offset = _read_cursor(repo_root, cursor_key)
    # A shorter log than the cursor means it was trimmed (or replaced) underneath
    # us; restart from the beginning rather than silently delivering nothing --
    # over-delivering a record is arguable to a reader, a vanished one is not.
    if offset > len(raw):
        offset = 0
    return raw[offset:].decode("utf-8", errors="replace")


def _read_cursor(repo_root: str, cursor_key: str) -> int:
    try:
        return max(0, int(housekeeping_cursor_path(repo_root, cursor_key).read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return 0


def advance_failures_cursor(repo_root: str, cursor_key: str) -> None:
    """Mark the log delivered up to its current end for `cursor_key`.

    The delivery-completes-here half, and the exact counterpart of the drain this
    replaces: called only after a successful, non-``--check`` write that has
    already embedded the content into that reader's own cache. Best-effort — a
    cursor that fails to advance re-delivers, which is the safe direction.
    """
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        size = log_path.stat().st_size
    except OSError:
        return
    cursor = housekeeping_cursor_path(repo_root, cursor_key)
    try:
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_text(f"{size}\n", encoding="utf-8", newline="\n")
    except OSError:
        pass


#: Live-log cap. Past it the log is archived and emptied. Retention is now a SIZE
#: question rather than a delivery one: a record has to outlive every reader's next
#: orientation regen, and a cap does that where clear-on-delivery did not.
_FAILURES_LOG_MAX_BYTES = 256 * 1024


def trim_failures_log(repo_root: str) -> None:
    """Archive and empty the live log once it exceeds `_FAILURES_LOG_MAX_BYTES`.

    Replaces the delivery-triggered drain as the live log's only bound. Under the
    cap this is a stat call and nothing else, so it is safe to invoke from the
    orientation write path on the same 200ms budget.

    Never raises. A trim that does not happen costs disk, not correctness.
    """
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        if log_path.stat().st_size <= _FAILURES_LOG_MAX_BYTES:
            return
    except OSError:
        return
    clear_failures_log(repo_root)


def clear_failures_log(repo_root: str) -> None:
    """Best-effort drain the shared housekeeping-failures log to empty, retaining history.

    NO LONGER A DELIVERY MECHANISM. It is the reset/trim primitive
    (`trim_failures_log` is its only routine caller); delivery is per-reader via
    `read_failures_log`'s `cursor_key` and `advance_failures_cursor`. Calling this
    to "deliver" records again would restore the lottery those two exist to end —
    see `read_failures_log`.

    Called by an orientation-cache write path ONLY after a successful, non-``--check``
    write that has already embedded the log's content into the cache (C17b) — delivers
    each failure record to the EM exactly once rather than repeating it at every future
    regen. There are THREE such call sites as of 2026-07-28 (the CLI trampoline, the RPC
    handler, and `patch_pinboard_only`'s own fast-path write in
    `coordinator_core.orientation.regenerate_cache`) — all honouring the identical
    contract. Never raises; a failure to clear is not itself logged (would be circular).

    The drained content is appended to `housekeeping_failures_archive_path` before the live
    log is emptied. Deliver-once is a property of DELIVERY, not of retention: truncating
    without retaining meant the log had no history at all, so no failure-rate question
    could ever be answered from it. Archive-append failure never blocks the clear — the
    deliver-once contract outranks retention when the two cannot both be honoured.
    """
    log_path = housekeeping_failures_log_path(repo_root)
    try:
        drained = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        drained = ""
    if drained.strip():
        try:
            _append_to_failures_archive(repo_root, drained)
        except Exception as exc:
            # Belt to the archive helper's own braces: retention must never be able to
            # keep the live log from draining, whatever the failure mode.
            print(f"skip: failures-archive append failed: {exc!r}", file=sys.stderr)
    try:
        log_path.write_text("", encoding="utf-8", newline="\n")
    except OSError:
        pass


def _append_to_failures_archive(repo_root: str, drained: str) -> None:
    """Append `drained` to the retained failures archive, trimming it back under the cap.

    Best-effort throughout: this is instrumentation, and instrumentation that can fail a
    ceremony is worse than instrumentation that occasionally loses a record. Never raises.
    """
    archive_path = housekeeping_failures_archive_path(repo_root)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    block = f"--- drained {stamp} ---\n{drained.rstrip()}\n"
    try:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        with archive_path.open("a", encoding="utf-8") as handle:
            handle.write(block)
    except OSError:
        return
    try:
        if archive_path.stat().st_size <= _FAILURES_ARCHIVE_MAX_BYTES:
            return
        retained = archive_path.read_text(encoding="utf-8", errors="replace")
        retained = retained[-_FAILURES_ARCHIVE_MAX_BYTES:]
        # Drop the partial leading block so the file always starts on a drain header.
        marker = retained.find("--- drained ")
        if marker > 0:
            retained = retained[marker:]
        archive_path.write_text(retained, encoding="utf-8", newline="\n")
    except OSError:
        pass
