"""
coordinator_core.locked_write — cross-process file-level RMW lock helper.

Purpose: provide locked_rmw(), a cross-process read-modify-write primitive
that serialises concurrent writes to any single file across processes in the same
git repository, using a stable sidecar lock file under the git common directory
so that symlinks and worktrees produce no phantom duplicates.

Platform backing: the exclusive advisory lock is taken via ``fcntl.flock`` on
POSIX and ``msvcrt.locking`` on Windows — both are kernel-enforced and released
automatically on process death (so a crashed holder leaves no stale lock). The
two paths are unified behind ``_plat_try_lock`` / ``_plat_unlock`` below; every
caller of ``locked_rmw`` is platform-agnostic.

Public surface (pinned contract — do not change without updating consumers):

    class LockTimeout(Exception): ...
    class MutateAbort(Exception): ...
    LOCK_TIMEOUT_SECS: float = 10.0
    CONTENDED_LOCK_WAIT_SECS: float = 180.0   # ceiling, narrow-only
    CONTENDED_LOCK_WAIT_ENV: str = "COORDINATOR_LOCK_WAIT_SECS"

    def contended_lock_wait_secs(default: float = CONTENDED_LOCK_WAIT_SECS) -> float: ...

    def locked_rmw(
        target: Path,
        mutate: Callable[[str], str],
        *,
        repo_root: Path,
        timeout: float = LOCK_TIMEOUT_SECS,
        missing_ok: bool = False,
    ) -> str: ...

    class LockAnchorError(ValueError): ...

    @contextmanager
    def held_lock(
        target: Path,
        *,
        anchor_root: Path | None = None,
        timeout: float = LOCK_TIMEOUT_SECS,
        holder_label: str = "",
        lock_dir: Path | None = None,  # a caller holding the git common dir passes `_lock_dir_for_common(common)`
    ) -> Iterator[None]: ...

Spec backlink: pln-ceremony-as-pipeline-2-invert--fd1b98 § C1
                state/handoffs/2026-08-07-percolate-performance-delta-sweep.md Part B
                (`held_lock` — hold-for-a-scope wrapper around the same acquire/
                release primitive `locked_rmw` uses, for callers that need to hold
                an advisory lock across a whole operation rather than a single RMW).

Negative-spec:
  - Do NOT remove the upper clamp in ``contended_lock_wait_secs``, and do NOT
    add a second env var that reaches past it. ``CONTENDED_LOCK_WAIT_SECS`` is
    a ceiling, not a starting point: the env var and the ``default`` parameter
    narrow it and nothing widens it. An op that needs a longer wait to succeed
    is contending too hard, and the fix is fewer/shorter holds, not more
    sleeping processes on a box already running 50-70 of them.
  - Do NOT use threading.Lock — must serialise ACROSS processes.
  - Do NOT place the lock file under target's directory — it must survive
    delete-and-replace of the target.
  - Do NOT use os.link / rename for the lock itself — flock on a stable sidecar
    is the correct primitive on POSIX (avoids NFS/APFS caveats with link-count games).
  - Do NOT call locked_rmw re-entrantly on the same target in the same process:
    each call opens a fresh fd via os.open, so a second LOCK_NB attempt sees the
    first fd's lock and fails repeatedly until LockTimeout fires — effectively a
    local deadlock for the duration of ``timeout``.
  - Do NOT call held_lock re-entrantly on the same target in the same process —
    identical non-reentrancy contract to locked_rmw, same reason (fresh fd per call).
  - Do NOT re-introduce a required ``repo_root``-shaped parameter on held_lock.
    The sidecar DIRECTORY is what establishes the mutual-exclusion namespace,
    so letting each caller choose it independently is what made two callers
    naming the same ``target`` silently non-exclusive (see the fragility note
    below). held_lock now derives that anchor itself, from
    ``_machine_lock_dir()`` — a per-user, per-machine rendezvous outside
    every checkout; ``anchor_root`` exists only as an explicit opt-out for
    callers that must be namespaced elsewhere (the test suite), and is
    validated on the way in.
  - Do NOT re-derive held_lock's default namespace from the checkout
    shipping this module. That was the intermediate fix, and it still gave
    two INSTALLS of this engine two namespaces for one ``target`` — the
    residual closed below.
  - Do NOT put the machine rendezvous under ``tempfile.gettempdir()``. Temp
    reapers unlink files there; a sidecar deleted between two openers hands
    them different inodes and silently drops the serialisation guarantee.
  - Do NOT derive held_lock's anchor from ``target`` — that is precisely the
    ``.git``-rename incident below, and ``_assert_anchor_outside_target`` now
    rejects it (whether reached via ``anchor_root`` or the default).
  - Do NOT make ``_assert_anchor_outside_target`` stat the filesystem. It is
    pure path arithmetic over ``os.path.realpath`` because ``target`` is
    explicitly permitted not to exist (see held_lock's docstring); an
    existence-based check would reject the primary real caller, whose
    ``target`` is a destination repo root that may not be present yet.
  - Do NOT add a timestamp-based force-steal to held_lock. A time-based steal
    would race a legitimately long-held lock (a full klabauter publish runs
    ~10 minutes) and defeat the "fail loud, don't wait forever" goal held_lock
    exists for. The sanctioned exception is a proven-death reclaim: the OS
    releases the flock on holder death only when no surviving process keeps the
    fd (an inherited fd on POSIX, a lingering handle on win32), so when the
    recorded holder's pid is gone or its ``procStart`` changed (a reused pid),
    held_lock unlinks and recreates the sidecar under the ``<sidecar>.meta``
    guard lock. Fail-closed: any doubt keeps the wait.

Holder metadata (for held_lock's fail-loud timeout message): on acquire, any
stale metadata already in the sidecar is cleared FIRST, then this process's
own PID, an opaque ``holder_label`` (e.g. the destination name), and an
ISO-8601 UTC acquire timestamp are written back in as one JSON line; on
release the sidecar is truncated back to empty (matching locked_rmw's
0-byte-sidecar convention). Clearing before writing closes the window a
killed prior holder can leave open: if that holder's release-side clear
never ran (SIGKILL, no ``finally``), its metadata bytes outlive it on disk
even though the OS has already reclaimed its flock; the very next acquirer
clears that stale-but-well-formed blob before writing its own, so a
concurrent `_describe_holder` read during the remaining sub-syscall window
between the clear and the write can only ever land on "holder unknown" —
never on a dead PID reported as if it were still live. A LockTimeout raised
by held_lock best-effort reads this metadata from a second, non-locking fd
to name the holder in the error message. The sidecar can also be corrupt or
absent — any read/parse failure (including reading zero bytes, which is what
the just-cleared-not-yet-written window looks like) degrades to "holder
unknown" rather than raising or naming a stale holder.

Backend guard: locked_rmw needs one of fcntl (POSIX) or msvcrt (Windows). If a
future platform provides neither, all public names remain importable but
locked_rmw raises RuntimeError immediately rather than silently skipping the lock.

Lock-file convention: all sidecar lock files live under
``<lock dir> / "<sha1>.lock"``. For locked_rmw the lock dir is
``<main checkout> / ".coordinator-local" / "locks"`` (a bare repo keeps
``git_common_dir / "coordinator-locks"``) — derived from the git common dir
rather than a repo-relative path, so linked worktrees share the main
checkout's lock namespace and concurrent writers across worktrees are
serialised correctly. For held_lock it is ``_machine_lock_dir()``
(``~/.coordinator/coordinator-locks``), because its ``target`` is foreign to
the caller's repo and the namespace must not vary with which install is
running (see the Fragility section).

--------------------------------------------------------------------------
Fragility, proven not hypothetical (state/subagent-share, 2026-08-07 publish
`.git`-rename incident):
--------------------------------------------------------------------------
The lock KEY (``_lock_key``) derives solely from ``target``, but the
sidecar's DIRECTORY (``_lock_dir``) derives from an anchor path. Two
processes locking the SAME ``target`` under DIFFERENT anchors land in two
different sidecar files (same key, different directory) and are therefore
NOT mutually excluded, silently — no error, no diagnostic. The convention
that kept this safe was "every caller anchors to its own checkout", which
was load-bearing and, until now, enforced by nothing but prose.

held_lock no longer takes the anchor from the caller at all: it derives the
sidecar directory from ``_machine_lock_dir()``. ``locked_rmw`` still takes
``repo_root`` — its ``target`` is always a file inside the caller's own
repo, so the anchor is not a free choice there in the way it was for
held_lock, whose ``target`` is a FOREIGN repo root.

The first fix anchored held_lock to the checkout shipping this module,
which removed caller-vs-caller disagreement but left a residual: two
callers running from two DIFFERENT installs of this engine against one
``target`` still got two namespaces, silently. That residual is now CLOSED,
by ``_machine_lock_dir()`` — a per-user, per-machine rendezvous
(``~/.coordinator/coordinator-locks``) derived from neither ``target`` nor
any checkout, so two arbitrary installs resolve to the same sidecar for the
same ``target``. This machine is exactly the topology that made the
residual live (an engine-resident checkout plus a shared install; see
``verify-publish-targets-portable-sync.py``'s docstring on multi-copy
layouts).

Crash-release dependency, named (Review: code-reviewer P2): the argument
below — a killed holder self-releases, so nothing here wedges the way the
retired ceremony-lock did — holds only because a spawned child does NOT
inherit the open lock fd and outlive its parent. That in turn rests on two
CPython/OS defaults this module does not set and has never had to: ``os.open``
sets ``O_CLOEXEC`` on the fd by default since Python 3.4 (PEP 446), and
``subprocess.Popen`` defaults ``close_fds=True``, which closes non-CLOEXEC fds
in the child pre-exec regardless. If either default is overridden by a future
caller — a ``subprocess.Popen(..., close_fds=False)`` on POSIX while a
``held_lock`` scope is open, or an inheritable Windows handle — a child
spawned inside that scope could inherit the lock fd, survive the parent's
death, and keep the kernel lock held: the exact wedge this design is built to
rule out. Proved cross-process by
``TestMachineRendezvousCrashRelease.test_grandchild_spawned_under_the_lock_does_not_inherit_it``
in ``tests/test_locked_write_held_lock.py``, which holds the lock, spawns a
plain (default-flags) child while holding it, kills the holder, and confirms
the next acquirer is not blocked by the still-running child.

Why this is not the retired machine-global lock: the mechanism killed by PM
ruling on 2026-08-07 (``coordinator_core/ops/ceremony/ceremony_lock.py``)
wedged the tree because its liveness was a holder DESCRIBING ITSELF into a
directory, with no reaper outside the holding process — a holder that died
without unwinding was unreclaimable, and only a human ``rm`` recovered it.
Nothing here depends on a holder describing itself: liveness is the kernel
lock, which ``fcntl`` (POSIX) and ``msvcrt`` (Windows) both release on
process death. A crashed or SIGKILLed holder self-clears with no reaper and
no human intervention — proved cross-process against this very directory by
``TestMachineRendezvousCrashRelease`` in
``tests/test_locked_write_held_lock.py``, on top of the pre-existing
``TestCrashSafety``. The acceptance bar for adopting it was precisely that
property, not elegance.

Residual, stated and bounded: the rendezvous is per-OS-user. Two different
OS users publishing to one destination on one machine are not mutually
excluded. That shape is out of scope (the destination's file ownership
fails first) and is not closable on Windows in any case, which has no
cross-user-writable well-known directory analogous to POSIX ``/tmp`` — and
``/tmp`` is independently unusable here because temp reapers unlink
sidecars, splitting inodes between openers.

What IS now enforced (``_assert_anchor_outside_target``): the resolved
sidecar directory must not lie inside ``target``. A caller that (as
``coordinator/bin/publish.py`` once did) passes the same path as both
``target`` and anchor gets a lock sidecar living INSIDE the tree ``target``
names, which is actively dangerous if that tree is ever renamed, replaced,
or deleted out from under the open lock-file handle (see
``coordinator/bin/publish.py``'s ``_swap_publish_staging_into_dest``, which
renames ``.git`` — a held lock keyed there previously left an open handle
inside the very directory being renamed, producing a deterministic Windows
``PermissionError`` misdiagnosed as an antivirus race before this note was
added). That call shape now raises ``LockAnchorError`` before any handle is
opened and before the offending directory is created.

Residual risk of removing the transient-rename retry (Review: code-reviewer
P3): the same incident's original fix also removed
``_rename_tolerating_transient_windows_lock``, a retry-with-backoff wrapper
around the ``os.rename`` calls in ``_swap_publish_staging_into_dest``. That
retry was diagnosed as solving the wrong problem — it was masking a
self-held handle (this module's own lock sidecar, per the fragility note
above) for an entire diagnosis cycle, not a genuine external transient
holder (antivirus, search indexer) racing the rename. Two full publishes
plus a two-pass convergence proof have since run clean on a plain
``os.rename`` with no retry. This is an explicit, not silent, decision: a
genuine external-transient failure on those renames is an accepted residual
risk going forward, and should be re-diagnosed on its own evidence rather
than answered by restoring a blind retry that would once again paper over a
self-inflicted bug if one recurs.

Orphan accumulation: the sidecar ``.lock`` files are intentionally never
unlinked after release — deletion races on POSIX can cause a late opener to
receive a different inode and silently lose the serialisation guarantee.
These files are tiny (0 bytes for locked_rmw; one short JSON line for
held_lock) and reside either inside ``.coordinator-local/locks/``, a
gitignored path that is never committed, or — for held_lock — under
``~/.coordinator/coordinator-locks/``, outside every checkout and so never
committed either.  Accumulation of one file per distinct target path is
accepted in v1.  The named fallback design for
environments that cannot tolerate any accumulation is a parent-directory
flock (one sidecar per directory rather than per file).
"""

from __future__ import annotations

import errno
import os
import time

# pathlib, typing and contextlib stay off the import path: `coordinator_core.ipc` imports this
# module and its cold-start module count is ceilinged.
TYPE_CHECKING = False
if TYPE_CHECKING:
    import contextlib
    from pathlib import Path
    from typing import Callable, Iterator

# ---------------------------------------------------------------------------
# Platform lock backend detection
# ---------------------------------------------------------------------------
# fcntl on POSIX, msvcrt on Windows. Both give a kernel-enforced advisory lock
# that the OS releases on process death, so a crashed holder never strands the
# lock. locked_rmw needs exactly one of them; it raises only if NEITHER exists.

try:
    import fcntl as _fcntl  # noqa: F401 — presence check only
    _FCNTL_AVAILABLE = True
except ImportError:
    _FCNTL_AVAILABLE = False

try:
    import msvcrt as _msvcrt  # noqa: F401 — presence check only
    _MSVCRT_AVAILABLE = True
except ImportError:
    _MSVCRT_AVAILABLE = False

_LOCKING_AVAILABLE = _FCNTL_AVAILABLE or _MSVCRT_AVAILABLE

# ---------------------------------------------------------------------------
# Public constants & exceptions
# ---------------------------------------------------------------------------

LOCK_TIMEOUT_SECS: float = 10.0

#: Default wait for a lock whose holder is *working*, not wedged.
#:
#: ``LOCK_TIMEOUT_SECS`` is calibrated for a single-file RMW, where ten
#: seconds of contention means the holder is stuck. A per-destination publish
#: lock is the opposite case: the holder legitimately holds it for the length
#: of a round, and on this box (§ CLAUDE.md, Load norm) peers generate rounds
#: faster than the lock frees. Timing out at ten seconds there does not
#: protect anything — it converts one sleeping process into a fresh process
#: per retry, and process creation is the cost the brightline actually counts
#: (§ DR-344). Waiting is the cheap half; giving up early is the expensive one.
#:
#: It is a CEILING, not a starting point — see ``contended_lock_wait_secs``.
#: Nothing at runtime resolves above it; the ratchet test pins that.
CONTENDED_LOCK_WAIT_SECS: float = 180.0

#: Per-invocation override for ``contended_lock_wait_secs()``, NARROWING ONLY.
#: Named on the environment rather than passed down every call chain because
#: the acquire site is several process boundaries away from the session that
#: wants a shorter, fail-fast wait.
CONTENDED_LOCK_WAIT_ENV: str = "COORDINATOR_LOCK_WAIT_SECS"


def contended_lock_wait_secs(default: float = CONTENDED_LOCK_WAIT_SECS) -> float:
    """Resolve the contended-lock wait, honouring ``CONTENDED_LOCK_WAIT_ENV``.

    The env var and the *default* parameter may both LOWER the wait; neither
    can raise it above ``CONTENDED_LOCK_WAIT_SECS``. Both clamps are ``min``,
    matching the shape at ``coordinator_core.ipc :: _timeout_for`` — the knob
    that would otherwise be the escape hatch is the thing the clamp sits after.

    A malformed or non-positive value falls back to the ceiling rather than
    raising: the env var is an operator convenience on a hot path, and a typo
    in it must not be the reason a publish round refuses to run.

    Why the direction is one-way (2026-08-21 PM ruling, DR-344 § the
    brightline): the failure this closes is a session that hits contention,
    exports a bigger number, and re-runs — so the box carries a process asleep
    for as long as the number says, on a machine where 50-70 peers are already
    queued behind it. A wait that must be raised to succeed is a contention
    defect, not a dial position. Raising the ceiling is a PM-sized change to
    ``CONTENDED_LOCK_WAIT_SECS`` itself, guarded by
    ``coordinator_core/tests/test_contended_lock_wait_ratchet.py``.
    """
    ceiling = min(default, CONTENDED_LOCK_WAIT_SECS)
    raw = os.environ.get(CONTENDED_LOCK_WAIT_ENV, "").strip()
    if not raw:
        return ceiling
    try:
        parsed = float(raw)
    except ValueError:
        return ceiling
    if not parsed > 0:
        # `not parsed > 0` rather than `parsed <= 0`: `float("nan")` parses
        # cleanly and fails BOTH comparisons, and `min(nan, ceiling)` returns
        # the nan — an unorderable timeout handed straight to `_acquire_flock`.
        return ceiling
    return min(parsed, ceiling)


class LockTimeout(Exception):
    """Raised when locked_rmw cannot acquire the flock within ``timeout`` seconds.

    Fail-closed: no read, no mutate, no write has occurred.

    ``holder`` is the contended lock's recorded ``{"pid", "holder", "acquired_at"}`` when `held_lock`
    could read it, else None.
    """

    def __init__(self, *args: object, holder: "dict | None" = None) -> None:
        super().__init__(*args)
        self.holder = holder


class LockAnchorError(ValueError):
    """Raised when a lock's sidecar directory would land INSIDE ``target``.

    A caller bug, not a runtime condition: it means the anchor that decides
    the sidecar's location was derived from the very resource being locked,
    so the lock would hold an open handle inside a tree the caller is about
    to rename or replace. Fail-closed and loud — raised before any lock file
    is opened or created.
    """


class MutateAbort(Exception):
    """Raised by a ``mutate`` callable to signal: do not write; propagate this error.

    The lock is released cleanly; the target file is left unchanged.
    Carry the op's error dict or message as the exception's args so the caller
    can map it to _err(...).
    """


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_MAX_LINK_HOPS = 40


def _on_disk_name(parent: str, name: str) -> str:
    """Windows: *name* as *parent*'s listing spells it; *name* unchanged when it lists no match."""
    try:
        names = os.listdir(parent)
    except OSError:
        return name
    if name in names:
        return name
    folded = name.lower()
    for entry in names:
        if entry.lower() == folded:
            return entry
    if "~" in name:
        # An 8.3 alias is not listed; only resolving the file names it.
        return os.path.basename(os.path.realpath(os.path.join(parent, name)))
    return name


def _key_path(target: str) -> str:
    """Canonical path of *target* that does not come from resolving an open *target*, so replacing it changes nothing.

    A symlink or junction is followed by reading it; then the parent is resolved and the final name joined.
    The exception is a Windows name holding `~` that the parent does not list (see `_on_disk_name`)."""
    path = target
    for _ in range(_MAX_LINK_HOPS):
        parent, name = os.path.split(path)
        if not name and parent != path:
            path = parent
            continue
        if name in ("", ".", ".."):
            return os.path.realpath(path)
        parent = os.path.realpath(parent or os.curdir)
        candidate = os.path.join(parent, name)
        try:
            # Not `islink`: it is False for a junction.
            link = os.readlink(candidate)
        except (OSError, ValueError):
            link = ""
        if link.startswith("\\\\?\\"):
            link = "\\\\" + link[8:] if link.startswith("\\\\?\\UNC\\") else link[4:]
        # A volume mount point reads back as `Volume{...}`, which is not a path.
        if not link or link.startswith("Volume{"):
            return os.path.join(parent, _on_disk_name(parent, name)) if os.name == "nt" else candidate
        path = os.path.join(parent, link)
    return os.path.realpath(target)


def _lock_key(target: Path) -> str:
    """Return a stable hex identifier for the canonical form of *target*.

    sha1 of `_key_path(target)`, so symlinks, junctions and relative spellings
    resolve to one key whether or not the target can be opened right now. For an
    existing file named as on disk this equals sha1(realpath(target)), so an
    older installed engine takes the same lock.
    """
    # Function-local: this module sits on `coordinator_core.ipc`'s cold-start
    # import path, which is measured against a module-count ceiling
    # (`coordinator_core/benchmarks/import-budget-manifest.json`). Do not hoist.
    import hashlib

    return hashlib.sha1(_key_path(str(target)).encode()).hexdigest()


def _lock_dir_path(anchor_root: Path) -> Path:
    """Return where lock sidecars live for *anchor_root*, WITHOUT creating it.

    Split out from _lock_dir so held_lock can validate the anchor (see
    _assert_anchor_outside_target) before anything is written to disk — a
    mis-anchored call must not leave the very directory it is being rejected
    for behind on the filesystem.

    Derives from the git common dir of the repository that *anchor_root* belongs
    to, so worktrees share the same lock space as the main checkout. A normal
    repo's sidecars live in ``<main checkout>/.coordinator-local/locks`` (outside
    ``.git``, which a sandboxed child cannot write); a bare repo keeps
    ``<common dir>/coordinator-locks``.

    Uses coordinator_core.lifecycle.git_common_dir (lru_cache'd) to avoid
    spawning a subprocess on every call.
    """
    from coordinator_core.lifecycle import git_common_dir  # local import avoids cycles
    return _lock_dir_for_common(git_common_dir(anchor_root))


def _lock_dir_for_common(common: Path) -> Path:
    """The sidecar directory for a repo whose git common dir is *common*: the one mapping
    ``_lock_dir_path`` and a caller that already holds the common dir (``held_lock(lock_dir=...)``)
    share, so both resolve the same lock files. Pure path arithmetic, no git resolution."""
    if common.name == ".git":
        return common.parent / ".coordinator-local" / "locks"
    return common / "coordinator-locks"


def _legacy_lock_dir_path(anchor_root: Path) -> "Path | None":
    """Return the pre-relocation sidecar dir (``<common dir>/coordinator-locks``) for a
    normal repo, or None for a bare repo (whose sidecar dir never moved)."""
    from coordinator_core.lifecycle import git_common_dir  # local import avoids cycles

    common = git_common_dir(anchor_root)
    if common.name != ".git":
        return None
    legacy = common / "coordinator-locks"
    # One sidecar through two fds self-deadlocks under msvcrt, so a primary dir that
    # resolves to the legacy one (a pinned or overridden _lock_dir_path) has no legacy.
    if os.path.normcase(os.path.abspath(legacy)) == os.path.normcase(
        os.path.abspath(_lock_dir_path(anchor_root))
    ):
        return None
    return legacy


def _acquire_legacy_sidecar(
    repo_root: Path, filename: str, flags: int, deadline: float,
    open_deadline: "float | None" = None,
) -> "int | None":
    """Open and lock the legacy sidecar so a locked_rmw from before the relocation still
    excludes this one. Returns the locked fd, or None when the repo is bare or its .git
    refuses the open (a sandboxed child). LockTimeout propagates, the fd closed."""
    legacy = _legacy_lock_dir_path(repo_root)
    if legacy is None:
        return None

    def _mkdir() -> "Path":
        legacy.mkdir(parents=True, exist_ok=True)
        return legacy

    try:
        fd = _open_sidecar_bounded(
            _mkdir, filename, flags, 0, denial_final=True, deadline=open_deadline
        )
    except (PermissionError, LockTimeout):
        return None
    except OSError as exc:
        if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
            return None
        raise
    try:
        _acquire_flock(fd, max(0.0, deadline - time.monotonic()))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock_dir(repo_root: Path) -> Path:
    """Return the directory that holds all coordinator lock sidecars, creating it."""
    lock_dir = _lock_dir_path(repo_root)
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir


MACHINE_LOCK_ROOT_ENV = "COORDINATOR_LOCK_ROOT"
"""Env var that relocates the machine rendezvous root (test isolation only).

Exactly the same status as ``held_lock``'s ``anchor_root``: an explicit
opt-OUT of the shared namespace, present so the test suite can get
per-``tmp_path`` isolation without writing into the real user home. Setting
it in a production environment for only some processes reintroduces the
split-namespace defect ``_machine_lock_dir`` exists to remove.
"""


def _machine_lock_dir() -> Path:
    """Return held_lock's machine-scoped rendezvous directory, WITHOUT creating it.

    ``held_lock``'s ``target`` is a FOREIGN path (a destination repo root),
    so the sidecar's directory cannot come from ``target`` (that is the
    ``.git``-rename incident below) and cannot come from the caller's own
    checkout either (two installs of this engine then get two namespaces and
    are silently not mutually excluded). The only namespace two arbitrary
    installs both resolve to for one ``target`` is one derived from neither:
    a per-user, per-machine directory.

    ``Path.home()`` is the derivation because it is the same value for one
    operator regardless of which checkout the engine was loaded from, takes
    no input the two callers could answer differently, and is not a
    sweep target (unlike ``tempfile.gettempdir()``, whose reapers can unlink
    a sidecar between two openers and hand them different inodes — the
    classic lock-file inode split).

    Scope, stated: the namespace is per-OS-user. Two different OS users
    publishing to one destination on one machine are not mutually excluded
    here — an out-of-scope shape (the destination's file ownership breaks
    first), and unclosable on Windows anyway, where there is no
    cross-user-writable well-known directory analogous to POSIX ``/tmp``.

    This is NOT the mechanism retired in
    ``coordinator_core/ops/ceremony/ceremony_lock.py``. That one wedged
    because its liveness came from a holder describing itself into a
    directory with no reaper outside the holding process, so a holder that
    died without unwinding was unreclaimable. Here liveness IS the kernel
    lock: ``fcntl.flock`` and ``msvcrt.locking`` are both released by the OS
    when the holding process dies, so a crashed or SIGKILLed holder
    self-clears with no reaper and no human ``rm`` (proved cross-process, in
    this very directory, by ``TestMachineRendezvousCrashRelease`` in
    ``tests/test_locked_write_held_lock.py``). The residue a dead holder can
    leave is the informational metadata blob, which the next acquirer
    overwrites.
    """
    from pathlib import Path

    override = os.environ.get(MACHINE_LOCK_ROOT_ENV)
    if override:
        return Path(override).expanduser() / "coordinator-locks"
    return Path.home() / ".coordinator" / "coordinator-locks"


# Past this the anchor check falls back to abspath, which cannot see symlink/junction nesting.
_ANCHOR_REALPATH_DEADLINE_SECS = 0.15

# WHY 256: the warm engine is long-lived, so the memo must not grow with every
# distinct (target, lock_dir) ever locked; one entry is two short path tuples,
# and 256 covers the working set of a busy fire while capping memory.
_ANCHOR_MEMO_MAX = 256
# A plain dict is insertion-ordered, so pop+reinsert is the LRU touch; each op is
# GIL-atomic and a lost race only costs one redundant resolve. No threading/collections
# import: the cold-start module count is ceilinged.
_anchor_memo: "dict[tuple[str, str], tuple[Path, Path]]" = {}


def _assert_anchor_outside_target(target: Path, lock_dir: Path) -> None:
    """Reject an anchor whose sidecar directory would live inside *target*.

    Pure path arithmetic over os.path.realpath — deliberately never stats, so
    it stays correct for the non-existent ``target`` held_lock explicitly
    permits (a destination repo root that has not been created yet). realpath
    normalises a missing path rather than failing, and Path comparison is
    case-insensitive on Windows, so both platforms compare canonically.
    """
    from pathlib import Path

    from coordinator_core.bounded_io import run_bounded

    def _resolve(resolver) -> "tuple[Path, Path]":
        return (Path(resolver(str(target))), Path(resolver(str(lock_dir))))

    # A successful resolution is memoised per process. A junction/symlink
    # created after the first resolution is not re-seen: the anchor sidecar
    # location for a given (target, lock_dir) is fixed when first locked, so a
    # later re-link would be a separate hazard this check never covered at
    # write time. A stalled (None) result is never cached, so a recovered
    # filesystem is re-resolved on the next call.
    key = (os.path.abspath(str(target)), os.path.abspath(str(lock_dir)))
    resolved = _anchor_memo.pop(key, None)
    if resolved is not None:
        _anchor_memo[key] = resolved
    else:
        resolved = run_bounded(
            f"anchor_realpath:{target}|{lock_dir}",
            lambda: _resolve(os.path.realpath),
            deadline=_ANCHOR_REALPATH_DEADLINE_SECS,
            default=None,
        )
        if resolved is not None:
            _anchor_memo[key] = resolved
            while len(_anchor_memo) > _ANCHOR_MEMO_MAX:
                _anchor_memo.pop(next(iter(_anchor_memo)), None)
    if resolved is None:
        import sys

        sys.stderr.write(
            "locked_write: realpath stalled, anchor check degraded to abspath "
            "(symlink/junction nesting not detected)\n"
        )
        resolved = _resolve(os.path.abspath)
    real_target, real_lock_dir = resolved
    if real_lock_dir == real_target or real_target in real_lock_dir.parents:
        raise LockAnchorError(
            f"refusing to lock {target}: the lock sidecar would live at "
            f"{real_lock_dir}, inside the very path being locked. The anchor "
            f"deciding the sidecar's location must be a checkout OUTSIDE "
            f"`target` (omit `anchor_root` to use the default, which is), "
            f"never `target` itself — a held lock keyed there leaves an open "
            f"handle inside a tree callers rename or replace."
        )


def _plat_try_lock(fd: int) -> bool:
    """Attempt one non-blocking exclusive lock on *fd*.

    Returns True if the lock was acquired, False if another holder currently
    holds it (the would-block case). Any other error propagates.

    POSIX: ``fcntl.flock(LOCK_EX | LOCK_NB)`` — would-block raises BlockingIOError.
    Windows: ``msvcrt.locking(LK_NBLCK, 1)`` locks a 1-byte range from offset 0;
    would-block raises OSError with errno EACCES(13) or EDEADLOCK(36). Locking a
    single byte at a fixed offset makes the whole file mutually exclusive for our
    purposes (every caller locks the same byte). The sidecar is a 0-byte file;
    Windows permits locking a range at/beyond EOF.
    """
    if _FCNTL_AVAILABLE:
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    else:  # Windows msvcrt backend
        import errno
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLOCK):
                return False
            raise


def _plat_unlock(fd: int) -> None:
    """Release the exclusive lock held on *fd* (platform-dispatched)."""
    if _FCNTL_AVAILABLE:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:  # Windows: unlock the same 1-byte range from offset 0
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


#: Ceiling on the sidecar mkdir + open. A kernel-blocked create here (defrag pass, 2026-11-02)
#: pinned the caller for minutes before any lock was taken.
SIDECAR_OPEN_DEADLINE_SECS: float = 1.0


def _sidecar_denial_message(path: str, exc: BaseException) -> str:
    """Name why the sidecar open kept failing with EACCES: a recorded holder, else access denied.

    Windows reports both a competing handle and a denied create/write right as EACCES, and the
    open alone cannot tell them apart; the holder metadata `held_lock` writes can.
    """
    holder = _describe_holder(path)  # type: ignore[arg-type]
    if not holder.startswith("holder unknown"):
        return (
            f"Could not open coordinator lock sidecar {path} within "
            f"{SIDECAR_OPEN_DEADLINE_SECS}s (held by: {holder}): {exc}"
        )
    return (
        f"Could not open coordinator lock sidecar {path} within "
        f"{SIDECAR_OPEN_DEADLINE_SECS}s: access denied, no holder recorded: {exc}"
    )


def _os_open(path: str, flags: int, share_delete: bool = False) -> int:
    """``os.open(path, flags, 0o600)``; with ``share_delete`` on win32, a CreateFileW open that
    also grants FILE_SHARE_DELETE so a surviving holder's open handle does not refuse an unlink.

    The CRT open grants no FILE_SHARE_DELETE, so without this a reclaimer's `os.unlink` of a
    sidecar another process still has open is refused. Opens read-write (the flock backend never
    needs write-only on win32); creation follows O_CREAT.
    """
    if not share_delete or os.name != "nt":
        return os.open(path, flags, 0o600)
    # Function-local — see `_lock_key`'s note on this module's cold-start budget.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    writable = bool(flags & (os.O_WRONLY | os.O_RDWR))
    access, share_all = (0xC0000000 if writable else 0x80000000), 0x7
    open_existing, open_always, attr_normal = 3, 4, 0x80
    handle = k32.CreateFileW(
        path, access, share_all, None,
        open_always if flags & os.O_CREAT else open_existing, attr_normal, None,
    )
    if handle is None or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise ctypes.WinError(err)
    try:
        return msvcrt.open_osfhandle(
            handle, (os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
        )
    except BaseException:
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(handle)
        raise


def _open_sidecar_bounded(
    make_dir: "Callable[[], Path]",
    filename: str,
    flags: int,
    timeout: float,
    denial_final: bool = False,
    deadline: "float | None" = None,
    share_delete: bool = False,
) -> int:
    """mkdir + open the lock sidecar on a daemon thread; return the fd.

    ``share_delete`` opens with FILE_SHARE_DELETE on win32 (see `_os_open`).

    Raises LockTimeout past ``deadline`` (default ``SIDECAR_OPEN_DEADLINE_SECS``): nothing has been read,
    mutated or written, so the refusal is exact. "filesystem stalled" means the open itself never
    returned; an open that kept returning EACCES is refused naming the holder or the denial
    (`_sidecar_denial_message`). Any other error propagates unchanged. An fd
    opened after the caller gave up is closed by the worker, never leaked. Threading is imported
    here, not at module top, to keep the cold-start import ceiling.
    """
    import threading

    box: dict = {}
    guard = threading.Lock()
    done = threading.Event()
    wait = SIDECAR_OPEN_DEADLINE_SECS if deadline is None else deadline

    def _work() -> None:
        # Windows reports a sharing violation from a concurrent holder as EACCES on open: that
        # is contention, retried inside the same open deadline. POSIX EACCES is a real refusal.
        # denial_final callers (the optional legacy sidecar) retry only briefly: a sandboxed
        # denial must skip fast, a Windows sharing violation clears within it.
        retry_until = time.monotonic() + (0.25 if denial_final else wait)
        sleep_for = 0.005
        while True:
            try:
                sidecar_path = make_dir() / filename
                box["path"] = str(sidecar_path)
                fd = _os_open(str(sidecar_path), flags, share_delete)
                break
            except PermissionError as exc:
                if _FCNTL_AVAILABLE or box.get("abandoned"):
                    box["err"] = exc
                else:
                    # Recorded each pass so a caller that times out mid-retry names the cause.
                    box["denied"] = (str(exc.filename or filename), exc)
                    if time.monotonic() >= retry_until:
                        box["err"] = LockTimeout(_sidecar_denial_message(*box["denied"]))
                    else:
                        time.sleep(sleep_for)
                        sleep_for = min(sleep_for * 1.5, 0.1)
                        continue
                done.set()
                return
            except BaseException as exc:  # noqa: BLE001 -- handed to the waiting caller
                box["err"] = exc
                done.set()
                return
        with guard:
            if box.get("abandoned"):
                os.close(fd)
                return
            box["fd"] = fd
        done.set()

    threading.Thread(target=_work, name="lock-sidecar-open", daemon=True).start()
    # Never min(timeout, ...): a try-once caller passes timeout=0 for lock *contention*, and an
    # open is not contention -- a 0s wait refused every such lock as a stalled filesystem.
    if not done.wait(wait):
        with guard:
            if "fd" not in box and "err" not in box:
                box["abandoned"] = True
                if "denied" in box:
                    raise LockTimeout(_sidecar_denial_message(*box["denied"]))
                named = box.get("path") or f"{filename} (directory not yet resolved)"
                raise LockTimeout(
                    f"Could not open coordinator lock sidecar {named} within {wait}s (filesystem stalled); "
                    "recovery: check the volume holding it responds, then retry"
                )
    if "err" in box:
        raise box["err"]
    return box["fd"]


def _acquire_flock(fd: int, timeout: float) -> None:
    """Acquire an exclusive lock on *fd*, polling with backoff up to *timeout* seconds.

    Raises LockTimeout if the lock cannot be obtained within *timeout* seconds.
    Uses a non-blocking poll so we can honour the timeout without blocking the
    process indefinitely. The name is historical (flock); the backend is
    platform-dispatched via _plat_try_lock.
    """
    deadline = time.monotonic() + timeout
    interval = 0.005  # 5 ms initial back-off
    max_interval = 0.1
    while True:
        if _plat_try_lock(fd):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockTimeout(
                f"Could not acquire coordinator lock within {timeout}s"
            )
        sleep_time = min(interval, remaining)
        time.sleep(sleep_time)
        interval = min(interval * 1.5, max_interval)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# Windows refuses `os.replace` with WinError 5 (ERROR_ACCESS_DENIED) while ANY
# other handle is open on the destination -- including a plain reader that took
# no lock. The exclusive lock below excludes other WRITERS and does nothing
# about readers, so every atomic-publish site in this repo has a window where a
# concurrent read turns a successful write into a raised PermissionError.
#
# Not theoretical on this box: `hooks/track_touched_files.py` and
# `hooks/track_dispatched_agents.py` write through `locked_rmw` on the hook
# path, firing on every tool call across 50-70 concurrent sessions.
#
# Retrying past the reader's (very short) handle lifetime costs nothing on the
# uncontended path -- the first `os.replace` wins and returns.
#
# Provenance: found and paid for three passes deep in `warm/supervisor.py`'s
# discovery-record publish (2026-08-25), then lifted here rather than left as a
# one-site fix, because the bug is a SHAPE -- any atomic publish whose readers
# take no lock has it -- and a second hand-rolled copy would drift from this one.
REPLACE_RETRY_BUDGET_SECS = 0.25
REPLACE_RETRY_SLEEP_SECS = 0.002


def replace_with_retry(
    tmp_path: str,
    target: str,
    *,
    budget_secs: float = REPLACE_RETRY_BUDGET_SECS,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """`os.replace` with a bounded retry on the Windows sharing-violation path.

    Returns True if the replace won, False if the budget expired. NEVER raises
    `PermissionError` -- the caller decides what losing means, because the right
    answer genuinely differs by site:

      - A general read-modify-write (`locked_rmw`) must FAIL, since it returns
        `new_text` to a caller who will then believe it is on disk.
      - A published availability record (`warm.supervisor.write_discovery`) must
        FALL BACK to an in-place write, because raising there leaves the clone
        with no record at all -- strictly worse than one torn read.

    Any other `OSError` propagates unchanged: a cross-device link error or a
    vanished temp file is a real fault, not contention, and retrying it would
    turn a loud failure into a slow one.
    """
    deadline = time.monotonic() + budget_secs
    while True:
        try:
            os.replace(tmp_path, target)
            return True
        except PermissionError:
            if time.monotonic() >= deadline:
                return False
            sleep(REPLACE_RETRY_SLEEP_SECS)


def locked_rmw(
    target: Path,
    mutate: Callable[[str], str],
    *,
    repo_root: Path,
    timeout: float = LOCK_TIMEOUT_SECS,
    missing_ok: bool = False,
    sidecar_open_deadline: "float | None" = None,
) -> str:
    """Read-modify-write *target* under an exclusive cross-process flock.

    Algorithm
    ---------
    1. Canonicalise key: `_lock_key(target)` (stable while the target is replaced).
    2. Lock sidecar: _lock_dir_path(repo_root) / "<sha1>.lock", i.e.
       <main checkout>/.coordinator-local/locks (bare repo: <common dir>/coordinator-locks).
       (repo_root is the caller's repo; git_common_dir resolves worktrees transparently.)
    2b. On a normal repo also lock the legacy <common dir>/coordinator-locks sidecar after
       the first and release it first; skipped when .git refuses the open.
    3. Acquire fcntl.LOCK_EX on the sidecar, poll-with-backoff up to *timeout* seconds
       (one deadline covers both sidecars).
       Raises LockTimeout on expiry (fail-closed: nothing has been read or written).
    4. Read *target* (or "" if missing_ok is True and the file is absent).
    5. Call mutate(old_text) -> new_text.
       - If mutate raises MutateAbort: release the lock, do NOT write, re-raise.
       - Any other exception propagates after the lock is released.
    6. If new_text is byte-identical to old_text: skip the write entirely (no mtime churn).
       Otherwise: atomic write via mkstemp + os.replace in target's directory.
    7. Return new_text.

    Non-reentrant: do NOT call locked_rmw while already holding the lock for the same
    target in the same process — each call opens a fresh fd via os.open; a second
    LOCK_NB attempt sees the first fd's lock held and fails repeatedly until
    LockTimeout fires (effectively a local deadlock for the duration of ``timeout``).

    Parameters
    ----------
    target:
        Path to the file to read-modify-write.  Need not exist if missing_ok=True.
    mutate:
        Pure function str -> str.  Receives current file text (or "" for absent),
        returns desired new text.  Raise MutateAbort to abort the write cleanly.
    repo_root:
        Any path inside the target file's git repository (worktree root or .git dir).
        Used to locate the git common dir and thus the lock sidecar directory.
    timeout:
        Maximum seconds to wait for the flock.  Default: LOCK_TIMEOUT_SECS (10 s).
    missing_ok:
        If True and *target* does not exist, mutate receives "".  If False (default)
        and *target* is absent, FileNotFoundError is raised before calling mutate.
    sidecar_open_deadline:
        Seconds to wait for the sidecar open before LockTimeout; None keeps
        SIDECAR_OPEN_DEADLINE_SECS.

    Returns
    -------
    str
        The new file text after mutation (same as what was written, or old text on
        no-op).

    Side effect: a real write to a sizings-home target is recorded via
    `declared_writes.declare_write` (no-op outside an open collection).
    """
    if not _LOCKING_AVAILABLE:
        raise RuntimeError(
            "locked_rmw requires a file-lock backend (fcntl on POSIX, msvcrt on "
            "Windows); neither is available on this platform"
        )

    key = _lock_key(target)

    # Open (or create) the stable sidecar lock file.  Concurrent create is safe —
    # whichever process wins the kernel race just truncates an already-empty file,
    # harmless for a lock sidecar. Windows' msvcrt.locking needs read+write access
    # to lock a byte range, so open O_RDWR there; POSIX flock is content-agnostic
    # and keeps the historical O_WRONLY.
    _open_flags = os.O_CREAT | (os.O_WRONLY if _FCNTL_AVAILABLE else os.O_RDWR)
    lock_fd = _open_sidecar_bounded(
        lambda: _lock_dir(repo_root), f"{key}.lock", _open_flags, timeout,
        deadline=sidecar_open_deadline,
    )
    try:
        deadline = time.monotonic() + timeout
        _acquire_flock(lock_fd, timeout)
        # Second lock, always after the first: the pre-relocation sidecar, so a peer still
        # locking there is excluded too. None when bare or .git is write-denied.
        legacy_fd = _acquire_legacy_sidecar(
            repo_root, f"{key}.lock", _open_flags, deadline,
            open_deadline=None if sidecar_open_deadline is None else sidecar_open_deadline / 2,
        )
        # Locks are held from here through the write (or abort).
        try:
            # --- Read ---
            # Resolve symlinks so reads and writes go to the canonical file,
            # not through the symlink.  _lock_key follows links too, so the
            # lock sidecar is keyed to this same canonical file.
            from pathlib import Path

            target_path = Path(os.path.realpath(str(target)))
            if not target_path.exists():
                if missing_ok:
                    old_text = ""
                else:
                    raise FileNotFoundError(f"locked_rmw: target not found: {target}")
            else:
                old_text = target_path.read_text(encoding="utf-8")

            # --- Mutate ---
            # Removed dead try/except that re-raised
            # unconditionally from both arms; lock is released by the finally clause
            # regardless, so the try/except had no effect.
            new_text = mutate(old_text)

            # --- Write (skip if identical) ---
            if new_text == old_text:
                return new_text

            # Atomic write: mkstemp in the same directory so os.replace is
            # guaranteed to be same-filesystem (avoids cross-device link errors).
            # Function-local, and the single largest saving on this module's
            # cold-start path: `tempfile` drags in `shutil` -> `bz2`/`lzma`,
            # which on Python 3.14 route through the new `compression` package
            # (`compression.zstd` included) — ~20 modules for one `mkstemp`.
            # Ceiling: `coordinator_core/benchmarks/import-budget-manifest.json`
            # `/entrypoints/coordinator_core.ipc`. Do not hoist.
            import tempfile

            target_dir = target_path.parent
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp_fd, tmp_path = tempfile.mkstemp(dir=str(target_dir))
            try:
                try:
                    os.write(tmp_fd, new_text.encode("utf-8"))
                finally:
                    os.close(tmp_fd)
                if not replace_with_retry(tmp_path, str(target_path)):
                    # Contended past the budget. RAISE rather than fall back to
                    # a non-atomic write: this function returns `new_text` to a
                    # caller who will believe it reached disk, and a torn write
                    # here corrupts an arbitrary caller's file rather than one
                    # well-understood record.
                    raise OSError(
                        "locked_rmw: could not atomically replace %s within %.3fs -- "
                        "another process held the destination open for the whole "
                        "window" % (target_path, REPLACE_RETRY_BUDGET_SECS)
                    )
                tmp_path = None  # claimed; don't unlink in finally
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        # Best-effort cleanup of the stray tempfile after an upstream
                        # failure (os.replace didn't run); must not raise here and
                        # mask the original exception already propagating.
                        pass

            # Only the sizings home declares: a generic declaration would make
            # every locked_rmw caller claim shared files. Function-local imports
            # are budgeted by `coordinator_core/benchmarks/import-budget-manifest.json`.
            from coordinator_core.session import record_homes

            if record_homes.home_pattern("sizings").search(str(target_path)):
                from coordinator_core.session import declared_writes

                declared_writes.declare_write(target_path)

            return new_text

        finally:
            # Explicit unlock — releasing before close minimises the hold window.
            # Closing the fd alone would also release the lock, but the explicit
            # unlock makes the release point unambiguous for code readers.
            # The sidecar file is NOT deleted — deletion races can cause a new
            # opener to get a different inode and lose the serialisation guarantee
            # (classic POSIX lock-file pitfall).
            # Reverse of acquisition: legacy first, then the primary.
            try:
                if legacy_fd is not None:
                    try:
                        _plat_unlock(legacy_fd)
                    finally:
                        os.close(legacy_fd)
            finally:
                _plat_unlock(lock_fd)

    finally:
        os.close(lock_fd)


# ---------------------------------------------------------------------------
# held_lock — scope-held advisory lock (Part B: concurrent-publish guard)
# ---------------------------------------------------------------------------

_METADATA_OFFSET = 1
"""Byte offset the JSON holder blob starts at, not 0.

`_plat_try_lock` locks a 1-byte range at offset 0 (msvcrt backend). Windows'
`msvcrt.locking` is a MANDATORY range lock — unlike POSIX `flock`, it also
blocks other processes' plain `read()` calls into that byte range, not just
competing `locking()` calls. A reader in `_describe_holder` opening a fresh
fd while the lock is held would therefore get a read error at offset 0 on
Windows and always degrade to "holder unknown", defeating the whole
fail-loud-with-a-name point of held_lock. Reserving byte 0 as an untouched
sentinel and writing the metadata from offset 1 keeps it outside the locked
range on Windows, and is harmless on POSIX (flock has no byte-range
semantics to begin with).
"""


def _write_holder_metadata(lock_fd: int, holder_label: str) -> None:
    """Write this process's holder metadata into *lock_fd* as one JSON line.

    Called only while the caller already holds the exclusive lock on lock_fd,
    so this write cannot race a concurrent holder. Writes from
    `_METADATA_OFFSET` (see its docstring) and truncates to the exact new
    length so a shorter payload never leaves trailing bytes from a longer
    previous one (defends the "corrupt sidecar" read path).
    """
    # Function-local — see `_lock_key`'s note on this module's cold-start budget.
    import json
    from datetime import datetime, timezone

    from coordinator_core import run_scratch

    payload = json.dumps(
        {
            "pid": os.getpid(),
            "procStart": run_scratch.proc_start(os.getpid()),
            "holder": holder_label,
            "acquired_at": datetime.now(timezone.utc).isoformat(),
        }
    ).encode("utf-8")
    os.lseek(lock_fd, _METADATA_OFFSET, os.SEEK_SET)
    os.write(lock_fd, payload)
    os.ftruncate(lock_fd, _METADATA_OFFSET + len(payload))


def _clear_holder_metadata(lock_fd: int) -> None:
    """Truncate the sidecar's metadata back to empty on release.

    Truncates to `_METADATA_OFFSET` rather than 0 so the reserved sentinel
    byte the lock range covers is left in place; matches locked_rmw's
    "sidecar shrinks back down, never deleted" convention.
    """
    os.ftruncate(lock_fd, _METADATA_OFFSET)


def _read_holder(lock_path: Path) -> "tuple[dict | None, str]":
    """Best-effort read of another process's holder metadata: `(record, "")`, or `(None, reason)`.

    Opens a fresh, non-locking fd — never attempts to acquire the lock — so this
    is safe to call while a different process holds it. Reads from
    `_METADATA_OFFSET` (see its docstring re: Windows mandatory range locks).
    Any failure (file missing, unreadable, truncated mid-write, not valid
    JSON, wrong shape) degrades to `(None, reason)` rather than raising; the
    metadata is informational only and must never itself become a new
    failure mode.
    """
    try:
        fd = _os_open(str(lock_path), os.O_RDONLY, True)
    except OSError:
        return None, "holder unknown"
    try:
        os.lseek(fd, _METADATA_OFFSET, os.SEEK_SET)
        raw = os.read(fd, 4096)
    except OSError:
        return None, "holder unknown"
    finally:
        os.close(fd)
    if not raw:
        return None, "holder unknown"
    import json

    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or "pid" not in data:
            raise KeyError("pid")
    except (ValueError, KeyError, UnicodeDecodeError, TypeError):
        return None, "holder unknown (corrupt lock metadata)"
    return data, ""


def _holder_proven_dead(record: "dict | None") -> bool:
    """True only on proof the recorded holder is gone; any doubt is False (fail-closed).

    Proof is an int pid that `run_scratch.pid_alive` reports dead, or a live pid whose
    `run_scratch.proc_start` is a non-empty string differing from a non-empty recorded
    ``procStart``. An unreadable record, a missing ``procStart`` on a live pid, or an
    unreadable start is not proof. Mirrors `coordinator/bin/_unimatrix/proc.py::holder_proven_dead`.
    """
    if not isinstance(record, dict):
        return False
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    # Function-local — see `_lock_key`'s note on this module's cold-start budget.
    from coordinator_core import run_scratch

    if not run_scratch.pid_alive(pid):
        return True
    recorded = record.get("procStart")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        current = run_scratch.proc_start(pid)
    except OSError:
        return False
    return isinstance(current, str) and bool(current) and current != recorded


_GUARD_WAIT_SECS = 0.25
"""Bounded try for the ``<sidecar>.meta`` guard; live code holds it for microseconds."""


def _guard_acquire(meta_path: Path, wait: float) -> "tuple[int | None, str]":
    """Lock the ``<sidecar>.meta`` guard: ``(fd, "held")``, ``(None, "busy")`` or ``(None, "unavailable")``.

    "unavailable" means the guard file cannot be opened at all (a restricted caller sharing a
    provisioned sidecar): the caller then runs unguarded and never reclaims.
    """
    try:
        fd = os.open(str(meta_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None, "unavailable"
    try:
        _acquire_flock(fd, wait)
    except LockTimeout:
        os.close(fd)
        return None, "busy"
    except OSError:
        os.close(fd)
        return None, "unavailable"
    return fd, "held"


def _guard_release(fd: "int | None") -> None:
    """Unlock and close a guard fd from `_guard_acquire`; a None fd is a no-op."""
    if fd is None:
        return
    try:
        _plat_unlock(fd)
    finally:
        os.close(fd)


def _reclaim_dead_holder(
    lock_path: Path, meta_path: Path, fd_box: "list[int]", reopen: "Callable[[], int]"
) -> "tuple[str, bool]":
    """Replace the sidecar of a proven-dead holder: ``(note, reclaimed)``.

    ``fd_box[0]`` is the caller's open sidecar fd (-1 when none). Under the guard, reads the
    record; when proven dead, closes that fd, unlinks the sidecar and reopens (recreating it)
    via *reopen*, storing the new fd in ``fd_box[0]``. ``reclaimed`` is True only when the unlink
    landed; a refused unlink (PermissionError) reopens the same file and returns a note for the
    timeout message. Guard not obtained, or holder not proven dead: nothing changes.
    """
    guard_fd, _status = _guard_acquire(meta_path, _GUARD_WAIT_SECS)
    if guard_fd is None:
        return "", False
    try:
        record, _ = _read_holder(lock_path)
        if not _holder_proven_dead(record):
            return "", False
        os.close(fd_box[0])
        fd_box[0] = -1
        try:
            os.unlink(str(lock_path))
            reclaimed, note = True, ""
        except FileNotFoundError:
            reclaimed, note = True, ""
        except PermissionError:
            reclaimed, note = False, "recorded holder is dead; sidecar unlink refused"
        fd_box[0] = reopen()
        return note, reclaimed
    finally:
        _guard_release(guard_fd)


def _sidecar_replaced(fd: int, lock_path: Path) -> bool:
    """True when *fd* no longer names the file at *lock_path* (a reclaimer replaced it)."""
    try:
        held, current = os.fstat(fd), os.stat(str(lock_path))
    except OSError:
        return True
    return (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)


def _describe_holder(lock_path: Path) -> str:
    """The holder record of `_read_holder` rendered for an error message."""
    data, reason = _read_holder(lock_path)
    if data is None:
        return reason
    pid = data["pid"]
    holder = data.get("holder") or "(unlabelled)"
    acquired_at = data.get("acquired_at", "unknown time")
    # Function-local — see `_lock_key`'s note on this module's cold-start budget.
    from coordinator_core import timestamps

    return (
        f"pid={pid} holder={holder!r} "
        f"acquired_at={timestamps.with_age(acquired_at)}"
    )


def held_lock(
    target: Path,
    *,
    anchor_root: "Path | None" = None,
    timeout: float = LOCK_TIMEOUT_SECS,
    holder_label: str = "",
    lock_dir: "Path | None" = None,
) -> "contextlib.AbstractContextManager[None]":
    from contextlib import contextmanager

    return contextmanager(_held_lock_gen)(
        target, anchor_root=anchor_root, timeout=timeout, holder_label=holder_label, lock_dir=lock_dir
    )


def _held_lock_gen(
    target: Path,
    *,
    anchor_root: "Path | None" = None,
    timeout: float = LOCK_TIMEOUT_SECS,
    holder_label: str = "",
    lock_dir: "Path | None" = None,
) -> "Iterator[None]":
    """Hold an exclusive advisory lock on *target* for the duration of a scope.

    Purpose: exposes the same acquire/release primitive `locked_rmw` uses
    (`_lock_key`, `_lock_dir`, `_acquire_flock`, `_plat_try_lock`/`_plat_unlock`)
    to callers that need to hold a lock across a whole multi-step operation
    (e.g. a publish run) rather than a single read-modify-write. *target* need
    not be an existing file — it is only ever used to derive the lock key
    (`_lock_key`) and is never read or written; a convenient stable path that
    names the resource being protected (e.g. a destination repo root) is
    sufficient.

    Anchoring (enforced, not conventional)
    --------------------------------------
    Mutual exclusion comes from two callers resolving the same sidecar, and
    the sidecar's DIRECTORY comes from an anchor while its NAME comes from
    *target*. An anchor the caller supplies is therefore an anchor two
    callers can answer differently, silently losing exclusion — and so is an
    anchor derived from the caller's own checkout, once two installs of this
    engine are on one machine (which is routine here). So this function
    derives it from neither: ``_machine_lock_dir()``, a per-user,
    per-machine rendezvous outside every checkout, which two arbitrary
    installs both resolve to for the same *target*. The correct call is the
    short one: pass *target* and nothing else.

    ``anchor_root`` remains available as an explicit opt-out for callers that
    must be namespaced elsewhere. Passing it opts OUT of the shared namespace:
    a caller that passes one only some of the time for the SAME *target* has
    reintroduced exactly the defect this parameter's default exists to remove.

    Two legitimate opt-out classes, both required to pass it EVERY time for
    their target:

    1. The test suite, which needs per-``tmp_path`` isolation.
    2. The ``touched.txt`` writers — ``session/scope.py::touch()`` and
       ``session/claims.py::atomic_dedup_append`` (C2/C6,
       ``docs/plans/2026-08-14-cli-authored-writes-get-claimed.md``). Their
       *target* is a file inside the caller's OWN repo, not a foreign repo
       root, so the reasoning above (an anchor two installs answer
       differently) does not apply to them. They MUST anchor at the repo
       root, because the third writer of that same file —
       ``hooks/track_touched_files.py`` — locks it via ``locked_rmw``, whose
       sidecar resolves through ``_lock_dir_path``/``git_common_dir``. A
       default-anchored ``held_lock`` here would land in
       ``_machine_lock_dir()`` and exclude that writer not at all, silently.
       Do NOT "simplify" those call sites to the short form: it compiles,
       it runs, it locks, and it stops serialising the one writer it most
       needs to serialise against.

    Either way the resolved anchor is validated: if the sidecar directory
    would land inside *target* (the ``anchor_root == target`` shape
    ``coordinator/bin/publish.py`` once used), ``LockAnchorError`` is raised
    before any file is opened or created. See the module docstring's
    "Fragility" section for the incident.

    Raises LockTimeout, naming the current holder's PID/label/acquire time
    when that metadata is readable (see module docstring's "Holder metadata"
    section), if the lock cannot be acquired within *timeout* seconds.
    Fail-closed: on LockTimeout nothing in the `with` block ever runs.

    Non-reentrant: see module docstring's negative-spec — do not nest calls
    for the same target in the same process.

    Spec backlink: state/handoffs/2026-08-07-percolate-performance-delta-sweep.md Part B
    """
    if not _LOCKING_AVAILABLE:
        raise RuntimeError(
            "held_lock requires a file-lock backend (fcntl on POSIX, msvcrt on "
            "Windows); neither is available on this platform"
        )

    # _assert_anchor_outside_target's realpath
    # comparison resolves a relative or Windows drive-relative path (e.g.
    # `C:foo`, no separator) against the process cwd, which could produce a
    # false NEGATIVE (an anchor wrongly judged safe). Both real call sites
    # already pass absolute paths; this makes that a checked precondition
    # rather than an unstated one, before any path arithmetic runs.
    if not os.path.isabs(str(target)):
        raise ValueError(f"held_lock: target must be an absolute path, got {target!r}")
    if anchor_root is not None and not os.path.isabs(str(anchor_root)):
        raise ValueError(
            f"held_lock: anchor_root must be an absolute path, got {anchor_root!r}"
        )

    if lock_dir is None:
        lock_dir = (
            _machine_lock_dir() if anchor_root is None else _lock_dir_path(anchor_root)
        )
    _assert_anchor_outside_target(target, lock_dir)

    key = _lock_key(target)
    lock_path = lock_dir / f"{key}.lock"

    def _mkdir_lock_dir() -> "Path":
        # A restricted caller can share a provisioned sidecar without directory access.
        if not lock_path.is_file():
            lock_dir.mkdir(parents=True, exist_ok=True)
        return lock_dir

    _open_flags = os.O_CREAT | (os.O_WRONLY if _FCNTL_AVAILABLE else os.O_RDWR)
    meta_path = lock_path.with_name(lock_path.name + ".meta")
    deadline = time.monotonic() + timeout

    def _open_sidecar() -> int:
        return _open_sidecar_bounded(
            _mkdir_lock_dir, f"{key}.lock", _open_flags, timeout, share_delete=True
        )

    fd_box = [-1]
    try:
        fd_box[0] = _open_sidecar()
        while True:
            note = ""
            if not _plat_try_lock(fd_box[0]):
                note, _ = _reclaim_dead_holder(lock_path, meta_path, fd_box, _open_sidecar)
                if not _plat_try_lock(fd_box[0]):
                    try:
                        _acquire_flock(fd_box[0], max(0.0, deadline - time.monotonic()))
                    except LockTimeout:
                        late_note, _ = _reclaim_dead_holder(
                            lock_path, meta_path, fd_box, _open_sidecar
                        )
                        note = note or late_note
                        if not _plat_try_lock(fd_box[0]):
                            record, _ = _read_holder(lock_path)
                            raise LockTimeout(
                                f"Could not acquire lock for {target} within {timeout}s "
                                f"(held by: {_describe_holder(lock_path)})"
                                + (f"; {note}" if note else ""),
                                holder=record,
                            ) from None

            # Lock held. The meta guard serialises this clear + write + inode check against a
            # reclaimer's read + unlink, so a dead pid in the record under the guard means no live
            # holder has passed its re-validation. Clearing first means a concurrent
            # _describe_holder read sees "holder unknown", never a dead PID as the live holder.
            guard_fd, guard_status = _guard_acquire(
                meta_path, max(_GUARD_WAIT_SECS, deadline - time.monotonic())
            )
            if guard_status == "busy":
                raise LockTimeout(
                    f"Could not acquire lock for {target} within {timeout}s "
                    f"(sidecar metadata guard {meta_path} busy)"
                )
            try:
                _clear_holder_metadata(fd_box[0])
                _write_holder_metadata(fd_box[0], holder_label)
                replaced = _sidecar_replaced(fd_box[0], lock_path)
            finally:
                _guard_release(guard_fd)
            if not replaced:
                break
            # A reclaimer replaced the file under this acquirer: retry on the new one.
            os.close(fd_box[0])
            fd_box[0] = -1
            if time.monotonic() >= deadline:
                raise LockTimeout(
                    f"Could not acquire lock for {target} within {timeout}s "
                    f"(sidecar replaced by a reclaim while acquiring)"
                )
            fd_box[0] = _open_sidecar()

        try:
            yield
        finally:
            _clear_holder_metadata(fd_box[0])
            _plat_unlock(fd_box[0])
    finally:
        if fd_box[0] >= 0:
            os.close(fd_box[0])


held_lock.__doc__ = _held_lock_gen.__doc__
