"""coordinator_core.warm.breadcrumb — the spawn-debounce breadcrumb.

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C18

WHAT THE BREADCRUMB IS -- a SPAWN DEBOUNCE, never a wait gate (corrected
after staff-eng review finding 4; an earlier plan draft read "waits",
which contradicts C15's no-wait rule -- see `warm.client`'s module
docstring, "NO CLIENT EVER WAITS FOR A SERVER TO BOOT"). `<svc dir>/
warm.json` records the most recent spawn this engine clone has seen, so a
client arriving in the window between one client's spawn trigger and that
spawned server's own election finishing can look at this file, see a
recent, still-alive spawn, and skip spawning a second one -- it goes cold
this call instead, exactly as it would on any other cold-path outcome.
It is a HINT: correctness never depends on it, and total breadcrumb
failure (missing, corrupt, or simply never written) costs at most N
short-lived redundant processes across the box, never N servers -- the
kernel-enforced named-pipe election (`warm.election`) is the actual
correctness mechanism; this module only bounds how many client processes
pay a spawn attempt during one cold-start burst.

THE DEBOUNCE CHECK, `should_spawn()`: a breadcrumb younger than
`SPAWN_DEBOUNCE_SECS` (2.0 -- the retired `client.READ_DEADLINE_SECS`-
adjacent `START_DEADLINE` constant's OLD value, reused here for a
DIFFERENT job now that no client ever waits on it) whose `pid` passes
`session.core.stable_pid_alive` (pid PLUS the stored psutil birth
instant, so a recycled pid reads dead rather than falsely alive) means a
spawn is already in flight or has just completed -- `should_spawn()`
returns False and the caller goes cold without spawning. Any other
combination (no breadcrumb, unreadable/corrupt breadcrumb, breadcrumb
older than the debounce window, or a pid that no longer passes
`stable_pid_alive`) returns True: nothing currently vouches for an
in-flight spawn, so the caller's own spawn trigger should proceed.

WIRING NOTE (scope boundary, not a gap in this module): this row's
`writes:` is exactly `{breadcrumb.py, warm-engine-stop.py, this module's
own test file}`. Binding `should_spawn()` into `warm.client._spawn_once`
and binding `write_breadcrumb()` into `warm.server.main`'s boot sequence
are both edits to files OUTSIDE that list (`warm/client.py`, `warm/
server.py`) and are therefore NOT made by this chunk -- this module
supplies the debounce's storage and decision primitives; wiring either
call site is a follow-up chunk's job, exactly as `warm.server`'s own
docstring already flags ("breadcrumb -> C18, not yet landed ...
`_ctx_shutdown` below is a documented no-op pending that chunk").

SVC DIR RESOLUTION -- a user-local, per-clone runtime directory OUTSIDE
the engine clone, keyed by a hash of the resolved clone path. NOT
`<engine_root>/state/warm/`, which is what this resolved until
2026-08-19; `svc_dir` below carries the PM ruling that moved it and the
rationale the original resolution was reasoning from. `engine_root` defaults to THIS
module's own resolved clone root, `engine_root.current_engine_clone()`
(the single shared definition every former local copy now calls -- plan
2026-08-19-an-engine-root-is-a-stamped-build § C3) -- so on the klabauter box, running
this module's functions from the klabauter clone resolves the
KLABAUTER clone's own runtime directory, never one keyed to whatever
repo happens to be the caller's cwd. `warm-engine-stop.py` relies on exactly this: it is a
runnable script shipped inside each clone, and resolves the breadcrumb
of the clone IT WAS INVOKED FROM.

Negative-spec:
  - Does NOT write the breadcrumb from a server boot -- no live call site
    exists yet (see WIRING NOTE).
  - Does NOT gate `warm.client`'s spawn trigger -- same reason.
  - Does NOT treat a missing/corrupt breadcrumb as an error -- every read
    path degrades to "no information," never raises, per the module's own
    "it is a HINT" contract.
"""

from __future__ import annotations

import calendar
import functools
try:
    from _sha1 import sha1 as _sha1  # CPython's builtin SHA-1: no _hashlib/OpenSSL load
except ImportError:  # pragma: no cover
    from hashlib import sha1 as _sha1
import json
import os
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from coordinator_core import locked_write
from coordinator_core._settings_home import settings_home
from coordinator_core.session.core import stable_pid_alive
from coordinator_core.warm.engine_root import current_engine_clone

__all__ = [
    "SPAWN_DEBOUNCE_SECS",
    "BOOT_CLAIM_MAX_SECS",
    "BOOT_CLAIM_RELEASED_GRACE_SECS",
    "RUNTIME_BASE_ENV",
    "BREADCRUMB_FILENAME",
    "TRANSPORT_PIPE",
    "TRANSPORT_UNIX",
    "runtime_base",
    "svc_dir",
    "breadcrumb_path",
    "write_breadcrumb",
    "read_breadcrumb",
    "unlink_breadcrumb",
    "should_spawn",
    "PIPE_LIVENESS_PROBE_TIMEOUT_MS",
    "pipe_is_alive",
    "boot_lock_path",
    "try_claim_boot",
    "should_spawn_decision",
    "CAUSE_RECORD_PRESENT",
    "CAUSE_RECORD_ABSENT",
    "CAUSE_RECORD_UNREADABLE",
    "CAUSE_RECORD_UNPARSEABLE",
    "CAUSE_RECORD_MALFORMED",
    "READ_CAUSES",
    "READ_RETRY_BUDGET_SECS",
    "read_record_with_cause",
    "PUBLISH_MARKER_FILENAME",
    "PUBLISH_MARKER_MAX_AGE_SECS",
    "publish_marker_path",
    "publish_marker_held",
    "publish_marker_blocks_boot",
    "publish_holder_env",
    "holder_successor_spawn",
    "PUBLISH_HOLDER_TOKEN_ENV",
    "hold_publish_marker",
    "HANDOVER_PENDING_FILENAME",
    "HANDOVER_PENDING_TTL_SECS",
    "handover_pending_path",
    "handover_pending_remaining_secs",
    "handover_pending_held",
    "hold_handover_pending",
    "STAGE_ADMISSION_BOUND_S",
    "STAGE_ADMISSION_POLL_S",
    "await_stage_admission",
    "DRAIN_WAIT_SECS",
    "wait_for_publish_release",
    "wait_for_publish_swap",
    "wait_for_new_pair_ready",
    "wait_for_successor_answer",
    "endpoint_answers_request",
    "publish_marker_wedged",
    "publish_wedge_remedy",
]

# The old `client.START_DEADLINE` value, reused for a different job now
# that no client ever waits on it -- see module docstring.
SPAWN_DEBOUNCE_SECS = 2.0

#: How long a CLAIMED boot vouches for itself (`try_claim_boot`) before a
#: denied caller treats the claim as abandoned and re-stamps. Its own
#: constant, not `SPAWN_DEBOUNCE_SECS` reused for a second meaning
#: (code-reviewer Finding 3, 2026-09-02): the two answer related but
#: distinct questions -- `SPAWN_DEBOUNCE_SECS` is "is a just-published record
#: still fresh", `BOOT_CLAIM_MAX_SECS` is "has an in-flight boot had long
#: enough to publish one" -- and sharing a number meant a boot that
#: legitimately overran it under the box's own stated load (50-70 concurrent
#: sessions, § Load norm) got treated as failed and re-triggered a spawn.
#: The divergence that constant invited has now been measured
#: (`server-boot.jsonl`, 318 rows): 0.16-1.0s to listener, 0.7-3.4s to ready.
#: 30s is roughly 10x the slowest boot this package has ever recorded, so a
#: genuinely slow boot on a loaded box is never cut off, and the failure
#: direction is deliberately asymmetric -- too LOW costs one redundant spawn,
#: which the freshly-published record then debounces; too HIGH costs the
#: 20-hour box-wide outage `try_claim_boot` describes.
BOOT_CLAIM_MAX_SECS = 30.0

#: How long a claim stamp vouches for its boot after its claimer has EXITED
#: and released the lock (a hook or CLI process spawns the server, waits for
#: it, exits). Sized above the measured slowest ready (3.4s, `server-boot.
#: jsonl`) so a successor publishing its breadcrumb is never raced by a
#: second claimer; a claimer that crashed before spawning delays the next
#: spawn by at most this much.
BOOT_CLAIM_RELEASED_GRACE_SECS = 3.5

#: Byte 0 of a boot-lock file is the LOCK BYTE and never carries data:
#: `msvcrt.locking` is MANDATORY on Windows, so a denied caller cannot read
#: the region the holder locked. The claim stamp therefore starts at byte 1,
#: outside every lock this module takes, and is readable by a denied caller
#: on both platforms through one code path.
_CLAIM_STAMP_OFFSET = 1

BREADCRUMB_FILENAME = "warm.json"

PUBLISH_MARKER_FILENAME = "publish.marker"
#: A crashed publisher's marker stops blocking after this.
PUBLISH_MARKER_MAX_AGE_SECS = 3600
HANDOVER_PENDING_FILENAME = "handover.pending"
#: Longest a handover-pending hold gates mints; covers the ~14 min staging phase
#: with margin, and bounds the wedge a crashed publisher can leave.
HANDOVER_PENDING_TTL_SECS = 1800.0
#: Longest a stage-leg or mint start queues behind a pending handover. Equals
#: `live_runs.HOLD_BOUND_S` (this module must not import it; a test pins the equality).
STAGE_ADMISSION_BOUND_S = 120.0
STAGE_ADMISSION_POLL_S = 2.0
#: A live holder refreshes its marker's mtime this often (daemon thread).
PUBLISH_HEARTBEAT_SECS = 2.0
#: A heartbeating marker untouched this long is wedged (~7 missed beats).
PUBLISH_HEARTBEAT_STALE_SECS = 15.0
#: Longest an op waits on a live holder whose heartbeat still ticks: >5x the
#: measured 170 s hold (docs/research/2026-11-02-publish-swap-duration.md).
PUBLISH_SWAP_BACKSTOP_SECS = 900.0
#: Longest a caller queues behind a held marker; under the 2s load norm.
DRAIN_WAIT_SECS = 0.5
DRAIN_POLL_SECS = 0.02
#: Poll cadence of `wait_for_publish_swap` once a swap outlasts a second.
DRAIN_SWAP_POLL_SECS = 0.25
#: Poll cadence of `wait_for_new_pair_ready`.
NEW_PAIR_POLL_SECS = 0.05

#: `transport` field values -- what shape the `pipe` field's endpoint is.
#: See `write_breadcrumb` for why the field that carries the endpoint is
#: still called `pipe` on both platforms.
TRANSPORT_PIPE = "pipe"
TRANSPORT_UNIX = "unix"


def endpoint_token(endpoint: str) -> str:
    """The engine-token segment of a breadcrumb's `pipe` endpoint.

    Windows records `<prefix>.<token>`; POSIX records a socket path
    `<svc dir>/<token>.sock`. Splitting on the last dot alone returns the
    literal `sock` for the latter, which never equals a computed token.
    """
    if endpoint.endswith(".sock"):
        return endpoint[: -len(".sock")].replace("\\", "/").rsplit("/", 1)[-1]
    return endpoint.rsplit(".", 1)[-1]


def _default_engine_clone() -> Path:
    """This module's own resolved clone root -- collapsed onto the single
    shared definition, `engine_root.current_engine_clone()` (plan
    2026-08-19-an-engine-root-is-a-stamped-build § C3)."""
    return current_engine_clone()


def svc_dir(engine_root: Optional[Path] = None) -> Path:
    """The breadcrumb's containing directory: a per-user, per-clone runtime
    directory OUTSIDE the engine clone.

    NOT `<engine_root>/state/warm/`, which is what this resolved until
    2026-08-19. PM ruling that day: **`state/` is for active repos, and must
    not exist in a publish mirror.** The engine runs out of the klabauter
    publish clone, so writing runtime state under its `state/` put a
    directory there that a publish repo is not supposed to have at all.

    It also broke publishing to that clone. The publish round's end-of-run
    unscanned-published check walks the FILESYSTEM, not git, so a gitignored
    `state/warm/warm.json` is invisible to `git status` and fatal to the
    round: all nine rows synced and the round still refused
    (`state/warm/warm.json is published but was never visited by any row's
    content-transform sweep`). Stopping the server cleared it, which made
    "stop the engine before publishing to it" an unwritten operator
    precondition discovered by tripping over it.

    The original rationale was sound for the repo it reasoned about --
    `state/` IS this repo's documented substrate for per-machine, gitignored
    single-file artifacts (`state/doctor-last-run.json`,
    `state/housekeeping-liveness.json`) and for concern-scoped
    subdirectories (`state/subagent-share/`, `state/peer-notices/`). What it
    missed is that the warm engine is the one component that runs from a
    PUBLISH clone rather than an active one, where none of those precedents
    apply.

    PER-CLONE KEYING IS PRESERVED, which is the property the old resolution
    actually bought. The directory is keyed by a hash of the resolved clone
    path, in the same derivation `election.pipe_name` already uses to keep
    two clones' pipes distinct -- so the klabauter clone and a live working
    tree still get separate breadcrumbs and separate telemetry, and
    `warm-engine-stop.py` (which passes its own containing clone's root)
    still resolves exactly the directory its clone's server writes.

    Per-USER isolation comes from the base directory being user-local
    (`%LOCALAPPDATA%`), matching `pipe_name`'s own SID scoping. The base is
    deliberately a LOCAL app-data path, never a synced or settings-home one:
    a resident server's breadcrumb describes a pid on THIS machine and must
    never follow the user to another (see the cross-machine-sync hazard the
    coordinator settings root exists to avoid).

    `engine_root` defaults to this module's own resolved clone root, exactly
    as before.
    """
    root = Path(engine_root) if engine_root is not None else _default_engine_clone()
    clone_hash = _sha1(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return _runtime_base() / "coordinator" / "warm" / clone_hash


RUNTIME_BASE_ENV = "COORDINATOR_WARM_RUNTIME_BASE"

#: Settings-home `machine-local/` file naming the runtime base (one line, an
#: absolute path). Second rung after `RUNTIME_BASE_ENV`; door.c
#: `door_svc_dir_w` and door_posix.c `runtime_base_candidates` read the same
#: file in the same order -- change all three together.
RUNTIME_BASE_KEY_FILE = ".coordinator-warm-runtime-base"


def _machine_local_runtime_base() -> str:
    """The base named by settings-home `machine-local/<RUNTIME_BASE_KEY_FILE>`;
    empty when absent, unreadable, blank or not absolute (a relative value
    would resolve against whatever cwd the engine has, so it reads as unset)."""
    try:
        key_path = settings_home() / "machine-local" / RUNTIME_BASE_KEY_FILE
    except ValueError:
        return ""
    return _read_runtime_base_key(str(key_path))


@functools.lru_cache(maxsize=8)
def _read_runtime_base_key(key_path: str) -> str:
    """invariant: read once per key path per process -- `svc_dir` is on every request's path, the
    key file lives on the settings-home drive that may be the contended one, and a live server's
    runtime base must not move under it."""
    try:
        text = Path(key_path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text if text and Path(text).is_absolute() else ""


def _runtime_base() -> Path:
    r"""User-local, non-synced base for warm runtime state.

    `%LOCALAPPDATA%` on Windows, falling back to `~/.cache` so this
    module stays importable and testable on any platform rather than
    raising at import or resolution time. That `~/.cache` fallback,
    written before anything ran off Windows, is now the REAL POSIX
    answer: `election.socket_path` binds the server's unix socket under
    the directory this function resolves.

    NO `$XDG_RUNTIME_DIR` BRANCH, DELIBERATELY, AND IT IS A CONTRACT NOT
    A PREFERENCE. On the merits XDG is the better home on Linux --
    tmpfs, per-user, already 0700, cleared at logout, which would sweep a
    socket corpse for free. It is still not consulted here, because this
    function is one half of a two-implementation agreement: the C door
    (`warm/door/`) recomputes this path independently to find the server,
    and a socket path the binder and the door disagree about produces NO
    ERROR ANYWHERE -- the door finds nothing, falls through to cold
    dispatch forever, and every surface stays green while the warm engine
    is silently unreachable. An XDG branch added on one side only is
    exactly that failure. PM-locked 2026-08-21 to the three candidates
    below, matching what the door shipped. Changing it means changing
    both halves in one move.

    `RUNTIME_BASE_ENV` overrides both, and exists for ONE reason: test
    isolation. Passing a `tmp_path` as `engine_root` varies only the
    clone-hash component -- the base stays the operator's real one, so
    every warm test run minted a fresh REAL directory under
    `%LOCALAPPDATA%\coordinator\warm\` that nothing ever removed
    (measured 2026-08-20: 1027 clone-key directories, 244 of them
    holding obviously synthetic fixture content). The fix is a seam
    here rather than a sweeper: a sweeper deletes what the next suite
    run immediately re-creates.

    Read at CALL time, never cached, so a fixture's `monkeypatch.setenv`
    is honoured by code that imported this module earlier. Unset (the
    operator's real case) leaves the resolution exactly as it was.
    Setting it in a real shell would move a live server's breadcrumb and
    telemetry with it, and a warm-served handler reads the SERVER's
    environment rather than the caller's -- it is a test seam, not an
    operator knob.
    """
    override = os.environ.get(RUNTIME_BASE_ENV, "").strip()
    if override:
        return Path(override)
    configured = _machine_local_runtime_base()
    if configured:
        return Path(configured)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local)
    return Path.home() / ".cache"


def runtime_base() -> Path:
    """Public read of `_runtime_base()` -- the base directory every warm
    runtime artifact hangs under.

    Exists for ONE caller: `election.ensure_private_dir` needs to know
    where the operator's own directory ends and OURS begins, so it can
    apply an ownership check to every directory this package creates
    (`coordinator/`, `warm/`, `<clone-hash>/`) and to none of the ones it
    does not own. `~/.cache` at 0755 is the user's business; a 0755
    `~/.cache/coordinator/warm` is a substitution vector.

    A public accessor rather than a reach into `_runtime_base` from a
    sibling module: this is a real boundary question two modules share,
    not the one-off private-symbol reach `server._create_pipe_instance`
    documents against `election._build_security_attributes`.
    """
    return _runtime_base()


def breadcrumb_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/warm.json` for `engine_root` (see `svc_dir`)."""
    return svc_dir(engine_root) / BREADCRUMB_FILENAME


def write_breadcrumb(
    *,
    pipe: str,
    pid: int,
    stable_pid_start_epoch: int,
    engine_sha: Optional[str],
    started_at: Optional[str] = None,
    engine_root: Optional[Path] = None,
    transport: Optional[str] = None,
) -> None:
    """Write the breadcrumb under `locked_write.held_lock`, replacing any
    prior content -- this is a snapshot of the current boot, not an
    append log; the only reader that matters (`should_spawn`, and the
    stop script) wants the LATEST spawn, never a history.

    `started_at` defaults to the current UTC wall time in the same
    `%Y-%m-%dT%H:%M:%SZ` ISO-8601 shape `detached_spawn`'s own failure
    log uses, for consistency across this package's on-disk timestamps.
    Creates `svc_dir()` if it does not yet exist. Never raises past a
    lock timeout (`locked_write.LockTimeout`) or an `OSError` writing the
    file itself -- both propagate, since a caller that asked this module
    to RECORD a spawn needs to know if that recording failed, unlike the
    read side (module docstring's "it is a HINT" applies to CONSUMERS of
    the breadcrumb, not to a writer's own request to persist one).

    `pipe` IS THE ENDPOINT, whatever shape this platform's endpoint takes
    -- a `\\\\.\\pipe\\...` name on Windows, an absolute `.sock` path on
    POSIX. The field kept its Windows-era name because every reader pins
    it (`should_spawn` here, `coordinator/bin/warm-engine-stop.py`, and
    the benchmark gate), and renaming it would have been a breaking
    change to on-disk shape bought for nothing: a breadcrumb is
    machine-local and per-clone, so its writer and its readers are always
    the same platform. `transport` is the explicit companion --
    `TRANSPORT_PIPE` or `TRANSPORT_UNIX`, defaulted from the writing
    platform -- so a reader can name what it is holding instead of
    inferring it from the string, without any reader being REQUIRED to
    look (every one of them keys off `pipe` today and still works).

    `python` records the WRITING process's interpreter, so only the server
    itself may call this.
    """
    if started_at is None:
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if transport is None:
        transport = TRANSPORT_PIPE if os.name == "nt" else TRANSPORT_UNIX

    record = {
        "pipe": pipe,
        "transport": transport,
        "pid": pid,
        "stable_pid_start_epoch": stable_pid_start_epoch,
        "engine_sha": engine_sha,
        "started_at": started_at,
        "python": sys.executable,
    }
    path = breadcrumb_path(engine_root)
    path.parent.mkdir(parents=True, exist_ok=True)

    with locked_write.held_lock(path, holder_label="warm.breadcrumb"):
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8", newline="\n")


def read_breadcrumb(engine_root: Optional[Path] = None) -> Optional[dict]:
    """Read and parse the breadcrumb, or return None if it is absent,
    unreadable, or not a well-formed JSON object -- never raises. See
    module docstring's "it is a HINT": every consumer of this function
    must treat None as "no information," not as an error condition."""
    path = breadcrumb_path(engine_root)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        record = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    return record


def unlink_breadcrumb(
    engine_root: Optional[Path] = None,
    *,
    owner_pid: Optional[int] = None,
) -> None:
    """Best-effort remove the breadcrumb file. Never raises -- mirrors
    every other best-effort cleanup in this package (`detached_spawn`'s
    log writers, `warm.lifecycle`'s ctx-shutdown contract this function
    is meant to eventually back, per that module's own "unlinking the
    breadcrumb" step-3 language -- not yet wired, see module docstring's
    WIRING NOTE).

    `owner_pid` makes the unlink OWNERSHIP-CHECKED: the file is removed
    only if the breadcrumb on disk still names that pid. There is exactly
    ONE breadcrumb per clone and every winning server overwrites it at
    boot, so a departing server is NOT necessarily the server the current
    breadcrumb describes -- a superseded generation exiting would
    otherwise delete its LIVE SUCCESSOR's breadcrumb:

        A boots (pid 1111)          -> breadcrumb names 1111
        publish; B boots (pid 2222) -> breadcrumb names 2222, A's clobbered
        A exits, unconditional unlink -> breadcrumb GONE while B still serves

    The consequences are not cosmetic: `should_spawn` reads a missing
    breadcrumb as "no spawn in flight" and returns True, so the debounce
    this file exists to provide silently stops debouncing, and
    `coordinator/bin/warm-engine-stop.py` -- which identifies its target
    solely from this file -- reports "nothing to stop" for a server that
    is in fact still running.

    This is why the check is keyed on the RECORDED pid rather than on the
    caller merely believing it owns the file. `warm.skew`'s token
    rotation makes generational overlap ordinary rather than exceptional,
    and `warm.idle`'s superseded-generation arm retires a predecessor
    within one watchdog poll of its successor binding -- i.e. exactly
    when the successor's breadcrumb is freshest.

    Omitted (the default), the unlink is unconditional: correct for a
    caller that has ALREADY established ownership by other means, which
    is `warm-engine-stop.py`'s case -- it stops the pid this same file
    named and then clears it.
    """
    path = breadcrumb_path(engine_root)
    if owner_pid is not None:
        current = read_breadcrumb(engine_root)
        # An absent/corrupt breadcrumb (None) leaves nothing to remove; a
        # breadcrumb naming a DIFFERENT pid belongs to another generation
        # and is not this caller's to delete. Both are no-ops rather than
        # a forced unlink -- an ownership check that falls back to
        # deleting on doubt is not a check.
        if current is None or current.get("pid") != owner_pid:
            return
    try:
        path.unlink()
    except OSError:
        pass


#: Timeout for `_pipe_is_alive`'s `WaitNamedPipeW` probe, milliseconds.
#: Small on purpose: a healthy server answers near-instantly (it keeps a
#: pending-listener pool -- `server.py`'s `PENDING_LISTENER_POOL_SIZE` --
#: so an instance is normally already waiting: measured 0.014ms on this
#: box). A genuinely absent pipe answers just as fast (measured 0.157ms
#: -- the kernel already knows there is nothing to wait for). Only a
#: pipe that exists but currently has no free instance pays the full
#: timeout, and measured cost there is ~15ms regardless of this constant
#: (Windows' ~15.6ms scheduler-tick quantisation floors any wait shorter
#: than one tick -- `benchmarks.process_time`'s own docstring names the
#: same floor). Either way this is milliseconds, in place of the
#: multi-second-to-30s cost of finding out the hard way over the real
#: request pipe (see `warm.client`'s read-deadline machinery, which this
#: check never touches or replaces).
PIPE_LIVENESS_PROBE_TIMEOUT_MS = 5


def _pipe_is_alive(pipe: str, timeout_ms: int = PIPE_LIVENESS_PROBE_TIMEOUT_MS) -> bool:
    """Cheap, ENDPOINT-proving liveness check -- deliberately distinct from
    `stable_pid_alive`, which proves only that the PROCESS a breadcrumb
    names is running, not that it is actually serving. A process can be
    alive and wedged (accepted no new connections since some earlier
    failure) while its breadcrumb still reads as young and alive by pid
    alone; this function is what tells the two apart, in milliseconds
    rather than the read-deadline's seconds.

    Name retained from its Windows-only origin (`should_spawn` and this
    module's own test suite pin it) -- it is no longer pipe-exclusive: on
    POSIX the recorded endpoint is a unix socket path and the probe is a
    connect, per `_unix_socket_is_alive`.

    Windows: `WaitNamedPipeW` connects to nothing and exchanges no data --
    it asks the kernel whether an instance of the named pipe is currently
    listening and available, and returns within `timeout_ms` either way.
    It therefore carries none of `warm.client`'s mutation-safety concerns
    (no request is sent, so there is nothing to double-execute) and
    touches no code on that module's read-deadline path.

    Fails OPEN (returns True) on any error: a missing `kernel32` symbol,
    an unanticipated `OSError`, or a platform with no probe at all all
    degrade to "the process-only answer stands," rather than a
    caller-visible failure or a wrongly-triggered respawn.
    """
    if os.name != "nt":
        return _unix_socket_is_alive(pipe, timeout_ms=timeout_ms)
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        return bool(kernel32.WaitNamedPipeW(pipe, int(timeout_ms)))
    except Exception:
        return True


def pipe_is_alive(pipe: str, timeout_ms: int = PIPE_LIVENESS_PROBE_TIMEOUT_MS) -> bool:
    """Public endpoint-liveness probe for callers outside this module: True when `pipe` is being
    served, and also when the probe itself errors (fails open). Sends no request."""
    return _pipe_is_alive(pipe, timeout_ms=timeout_ms)


def _unix_socket_is_alive(
    endpoint: str, timeout_ms: int = PIPE_LIVENESS_PROBE_TIMEOUT_MS
) -> bool:
    """POSIX arm of `_pipe_is_alive`: is a server listening on `endpoint`?

    NOT THE SAME COST AS THE WINDOWS ARM, and the difference is worth
    knowing before reading this as a like-for-like port.
    `WaitNamedPipeW` asks the kernel a question and connects to nothing;
    POSIX offers no such call, so this genuinely CONNECTS and immediately
    closes. A live server therefore accepts one connection per probe,
    reads EOF from it, and drops it -- a real (if trivial) round through
    its accept/queue/worker path. It still sends no request, so it
    inherits the Windows arm's whole mutation-safety argument unchanged:
    there is nothing to double-execute.

    `ECONNREFUSED` (the path exists, nothing is listening) and a missing
    path both read DEAD -- the two shapes a hard-killed server leaves
    behind, and the pair `warm.election.probe_endpoint` distinguishes
    when it has to decide whether to unlink. Here they collapse: the
    caller only asked whether anything is serving.

    Fails OPEN on any other error, matching the Windows arm.
    """
    try:
        import socket

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(max(timeout_ms, 1) / 1000.0)
        try:
            sock.connect(endpoint)
        except (ConnectionRefusedError, FileNotFoundError, NotADirectoryError):
            return False
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return True
    except Exception:
        return True


#: Why a discovery-record read produced no record. The distinctions
#: `read_record_with_cause`'s control flow already draws, named so they
#: survive the return instead of collapsing into a single `None`.
CAUSE_RECORD_PRESENT = "record_present"
CAUSE_RECORD_ABSENT = "record_absent"
CAUSE_RECORD_UNREADABLE = "record_unreadable"
CAUSE_RECORD_UNPARSEABLE = "record_unparseable"
CAUSE_RECORD_MALFORMED = "record_malformed"

READ_CAUSES = frozenset(
    {
        CAUSE_RECORD_PRESENT,
        CAUSE_RECORD_ABSENT,
        CAUSE_RECORD_UNREADABLE,
        CAUSE_RECORD_UNPARSEABLE,
        CAUSE_RECORD_MALFORMED,
    }
)

#: The reader's budget, far smaller than any writer's: it sits on the hook
#: path, so a contended read must resolve in single-digit milliseconds or
#: give up and let the caller fall open. Covers one rename, not one write.
READ_RETRY_BUDGET_SECS = 0.05
READ_RETRY_SLEEP_SECS = 0.001


def read_record_with_cause(path: Path) -> "tuple[Optional[dict], str]":
    """Read one JSON discovery record, returning it AND why, when there is
    none to return.

    ONE READER FOR BOTH HTTP TRANSPORTS. `supervisor` and `front_door` each
    carried a byte-identical copy of this body, differing only in which
    `discovery_path` they called -- the same triplication C4 retired for
    `should_spawn`, and retired here for the same reason: each publishes a
    DISTINCT record, which justifies distinct paths, never distinct
    algorithms. The path is the parameter; the retry policy is not.

    WHY THE CAUSE IS RETURNED AT ALL. This control flow already tells "no
    listener ever published here" apart from "a rename beat me to the open"
    apart from "I read a half-written record" apart from "valid JSON, but not
    an object" -- and a bare `return None` throws all four away one frame
    below. Downstream that single bit became DoE's forwarder's `no_backend`
    counter, which is why the 2026-09-01 incident (~38 minutes of no-backend
    against a listener answering 200 on the port its own record named) could
    not diagnose itself from its own dial file.

    RETRIES ONLY ON FAILURE, so the happy path pays NOTHING -- a first read
    that parses returns immediately. A missing file is NOT retried:
    `FileNotFoundError` is a real answer available now, and spinning on it
    would put the retry cost on the genuinely-cold path where it buys
    nothing. Only a contended read and a torn parse are retried.

    Never raises: every caller must treat a `None` record as "no
    information", never as an error -- `read_breadcrumb`'s HINT contract,
    unchanged.
    """
    deadline: Optional[float] = None
    last_cause = CAUSE_RECORD_UNREADABLE
    while True:
        retryable = False
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, CAUSE_RECORD_ABSENT
        except OSError:
            retryable = True
            last_cause = CAUSE_RECORD_UNREADABLE
            text = ""
        if not retryable:
            try:
                record = json.loads(text)
            except json.JSONDecodeError:
                retryable = True
                last_cause = CAUSE_RECORD_UNPARSEABLE
                record = None
            if not retryable:
                if isinstance(record, dict):
                    return record, CAUSE_RECORD_PRESENT
                # Parsed, but not an object. Distinct from a torn read:
                # retrying cannot help, because this is what the writer wrote.
                return None, CAUSE_RECORD_MALFORMED

        # Fail OPEN once the budget is spent -- a caller that cannot read the
        # record must be told "no information", never made to wait or raise.
        now = time.monotonic()
        if deadline is None:
            deadline = now + READ_RETRY_BUDGET_SECS
        elif now >= deadline:
            return None, last_cause
        time.sleep(READ_RETRY_SLEEP_SECS)


def boot_lock_path(record_path: Path) -> Path:
    """The boot-in-flight lock sidecar for `record_path` -- same directory,
    `.boot.lock` suffix appended, never read for content and never a second
    discovery/breadcrumb shape; only ever locked. Mirrors `warm.election.
    _acquire_election_lock`'s own `LOCK_SUFFIX` convention (a sidecar beside
    the resource it guards, not inside it)."""
    return Path(str(record_path) + ".boot.lock")


def _write_claim_stamp(fd: int, now: Optional[float]) -> None:
    """Record a claim instant in an already-open boot-lock fd, at
    `_CLAIM_STAMP_OFFSET` so it never overlaps the lock byte.

    Best-effort: a stamp that cannot be written degrades this claim to the
    mtime fallback `_claim_has_expired` already implements, never to an
    exception on a path whose whole contract is that it fails open.

    Concurrent callers can both find the claim expired and both re-stamp
    (intentional -- see `_claim_has_expired`'s docstring); those two writes
    race unsynchronized, since a caller only reaches here after being DENIED
    the exclusive lock. That can interleave into a stamp that fails to parse
    as a float (code-reviewer Finding 4, 2026-09-02). Named explicitly so a
    reader doesn't have to re-derive it: a torn re-stamp degrades to the same
    mtime fallback as an unwritable one, never to a crash.
    """
    payload = f"{time.time() if now is None else now:.3f}\n".encode("ascii")
    try:
        os.lseek(fd, _CLAIM_STAMP_OFFSET, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, _CLAIM_STAMP_OFFSET + len(payload))
    except OSError:
        pass


def _read_claim_stamp(fd: int) -> Optional[float]:
    """The claim instant stamped in this boot-lock fd, or None when the file
    carries no parseable stamp (a never-claimed lock, or a torn write)."""
    try:
        os.lseek(fd, _CLAIM_STAMP_OFFSET, os.SEEK_SET)
        return float(os.read(fd, 32).decode("ascii").strip())
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _claim_has_expired(fd: int, now: Optional[float]) -> bool:
    """Whether the claim stamped in this boot-lock fd has aged past
    `BOOT_CLAIM_MAX_SECS` -- the question a caller DENIED the lock asks
    before concluding that a boot is genuinely in flight.

    An age outside `(-BOOT_CLAIM_MAX_SECS, BOOT_CLAIM_MAX_SECS)` reads as
    expired. A stamp FURTHER ahead than one window is a clock that moved, not
    a boot still running, and treating it as vouching would wedge every
    caller until the clock caught up. A stamp slightly ahead is the ordinary
    case, not an anomaly, and the window is two-sided for exactly that
    reason: the writer stamps `time.time()` microseconds after a concurrent
    reader sampled its own, so a one-sided `0 <= age` guard read a live
    winner's claim as expired and let the whole burst through (measured:
    7 of 8 racers spawning, 2026-09-02).

    Falls back to the file's mtime when no stamp parses (see `try_claim_boot`
    for the two cases that produces), and returns False -- "the holder still
    vouches" -- if even that cannot be read, keeping False the answer for
    every outcome where a holder is demonstrably present.
    """
    raw = b""
    try:
        os.lseek(fd, _CLAIM_STAMP_OFFSET, os.SEEK_SET)
        raw = os.read(fd, 32)
    except OSError:
        raw = b""

    try:
        stamp = float(raw.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError):
        try:
            stamp = os.fstat(fd).st_mtime
        except OSError:
            return False

    age = (time.time() if now is None else now) - stamp
    return not (-BOOT_CLAIM_MAX_SECS < age < BOOT_CLAIM_MAX_SECS)


def try_claim_boot(lock_path: Path, *, now: Optional[float] = None) -> bool:
    """Non-blocking attempt to become the sole owner of an in-flight boot
    when NOTHING in the discovery/breadcrumb record vouches for one -- the
    exact succession window `should_spawn_decision` used to hand unconditional
    `True` out for (see that function's own docstring, and C4's chunk body,
    `state/dispatch-briefs/2026-09-01-a-guard-that-cannot-reach-warmth-still-r/
    C4.md`: "All three should_spawn implementations return True
    unconditionally when their record is absent ... Absence is exactly the
    succession window, so during it there is no debounce at all").

    Returns True iff this call becomes the owner (the caller should proceed
    to spawn) OR the primitive itself could not be evaluated (fail-open, see
    below); False iff another caller currently owns it.

    THE PRIMITIVE IS A BARE KERNEL FILE LOCK, NOT A SECOND ELECTION AND NOT A
    TTL. `fcntl.flock` (POSIX) / `msvcrt.locking` (Windows) are already this
    package's proven crashed-holder-releases mechanism --
    `coordinator_core.locked_write`'s own `TestCrashSafety` /
    `TestMachineRendezvousCrashRelease` measure it cross-process on this exact
    box, and `warm.election._acquire_election_lock` already leans on the
    identical property for its own non-blocking claim. Reusing it here rather
    than reaching for a Windows-only `CreateMutexW` / `WAIT_ABANDONED` pair
    buys the SAME "a crashed starter releases automatically, no TTL to choose
    wrong" guarantee on BOTH platforms with one code path, which is the
    multi-OS requirement C4's chunk body names -- and there is no TTL to get
    wrong: choosing one would invert a burst that should self-resolve in
    seconds into a box-wide outage lasting until the TTL (or a human) frees
    the primitive, exactly the failure this chunk must not create.

    THE LOCK IS NOT RELEASED ON THE CLAIMED PATH; THE CLAIM STILL EXPIRES.
    The acquired fd is deliberately leaked for the rest of THIS process's
    life -- that is what makes the OS reclaim the lock the moment this
    process exits, orderly or crashed, so the very next caller succeeds with
    no reaper and no human intervention (`flock`/`msvcrt.locking` are
    per-open-file-description, not per-process, so even a second call in this
    same process is denied the lock rather than silently re-winning it).

    BUT HOLDING THE LOCK IS NOT THE SAME AS VOUCHING FOR A BOOT, corrected
    2026-09-02 on measured evidence. The original form had no expiry at all:
    a claim vouched for exactly as long as the claiming process lived. That
    is right for the short-lived hook process this primitive was designed
    around and WRONG for a long-lived one, and long-lived callers exist --
    `warm.server` and DoE's `http_hook_forwarder.py` both reach
    `supervisor.ensure_listener`, and both run for hours. MEASURED on this
    box 2026-09-02: `http_hook_forwarder.py` (pid 16555, alive 1h+) held
    `warm-http.json.boot.lock`, so `supervisor.should_spawn` answered False
    in EVERY process on the machine, no HTTP listener could be spawned by
    anyone, and `ensure_listener` returned None indefinitely. One process's
    single claim had become the box-wide outage this primitive's own
    docstring forbids creating -- unbounded, because nothing expired it.

    So the winner STAMPS its claim instant into the lock file (at
    `_CLAIM_STAMP_OFFSET`, never over the lock byte), and a denied caller
    reads that stamp: a claim younger than `BOOT_CLAIM_MAX_SECS` still
    vouches (False), an older one has expired and this caller proceeds
    (True) even though the holder still holds the lock. The expiry bound is
    the boot window, not a TTL chosen for this primitive -- a claim exists to
    cover ONE boot, and a boot that has published no record within the window
    has failed. A dead or exited holder's lock is free, but its stamp still
    vouches for `BOOT_CLAIM_RELEASED_GRACE_SECS`: a claimer that spawned a
    server and exited must not hand the next caller a second spawn while
    that boot publishes. A winner of a free lock with an older stamp proceeds.

    A caller that proceeds past an EXPIRED claim re-stamps the file, so the
    window restarts. Without that, every subsequent call past an expired
    claim would return True and spawn -- trading a permanent block for a
    permanent herd. Concurrent callers can both re-stamp and both proceed;
    the burst is bounded at one window's worth, which is the same bound the
    lock itself gives.

    An empty or unparseable stamp falls back to the lock file's mtime. That
    covers a lock file written by a build older than this stamp (its holder
    is by definition one of the wedged processes above) and the microscopic
    window between a winner taking the lock and writing its stamp -- in which
    the file was just created, so its mtime is fresh and the caller is
    correctly denied.

    FAILS OPEN on every outcome this function cannot resolve -- an
    uncreatable sidecar directory, a missing lock backend, any error other
    than "the lock is held right now" -- returning True rather than wedging
    every future caller behind a primitive that cannot itself be evaluated.
    Only the one unambiguous "someone else holds it" outcome
    (`BlockingIOError` on POSIX, `EACCES`/`EDEADLOCK` on Windows) returns
    False -- and only while that holder's stamped claim is still inside
    `BOOT_CLAIM_MAX_SECS`.

    `now` is an injectable `time.time()`-shaped clock, matching
    `should_spawn_decision`'s own: the comparison is inherently cross-process
    (one process stamps, another reads), so a monotonic clock would be the
    wrong choice here for the same reason it is there.
    """
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return True

    claimed = True
    locked = False
    try:
        if os.name == "nt":
            import errno
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EDEADLOCK):
                    claimed = False
            else:
                locked = True
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                claimed = False
    except Exception:  # noqa: BLE001 -- fail open: an unreadable primitive must not wedge a caller
        claimed = True
        locked = False

    if claimed and locked:
        # The lock is free, but a claimer that spawned a server and exited
        # releases it while its boot is still publishing: a prior stamp inside
        # the grace still vouches for that boot.
        prior = _read_claim_stamp(fd)
        current = time.time() if now is None else now
        if prior is not None and -BOOT_CLAIM_RELEASED_GRACE_SECS < current - prior < BOOT_CLAIM_RELEASED_GRACE_SECS:
            try:
                os.close(fd)
            except OSError:
                pass
            return False

    if claimed:
        _write_claim_stamp(fd, now)
        # `fd` is deliberately leaked -- see the docstring's "THE LOCK IS NOT
        # RELEASED ON THE CLAIMED PATH" section.
        return True

    expired = _claim_has_expired(fd, now)
    if expired:
        _write_claim_stamp(fd, now)
    try:
        os.close(fd)
    except OSError:
        pass
    return expired


def publish_marker_path(engine_root: Optional[Path] = None) -> Path:
    """`svc_dir(engine_root) / PUBLISH_MARKER_FILENAME`."""
    return svc_dir(engine_root) / PUBLISH_MARKER_FILENAME


def _read_marker(path: Path) -> "tuple[Optional[dict], float]":
    """The marker's parsed JSON object (None if unparseable/non-object) and
    its mtime. Raises OSError if the file cannot be stat'ed or read."""
    mtime = path.stat().st_mtime
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, mtime
    return (record if isinstance(record, dict) else None), mtime


def publish_marker_held(svc: Path, *, now: Optional[float] = None) -> bool:
    """Whether a publish is copying into the engine root whose runtime dir
    is `svc`: nothing may spawn a warm process into it while this is True.

    True iff `svc/PUBLISH_MARKER_FILENAME` exists AND either its JSON names
    a holder pid that `stable_pid_alive` confirms with a `started_at`
    younger than `PUBLISH_MARKER_MAX_AGE_SECS`, or it is unparseable and its
    mtime is that young. Absent, dead holder or aged out -> False.

    TRAP: this runs on the hook path via `supervisor.ensure_listener`, so it
    must stay read-only and spawn-free: one `os.stat`, never a subprocess,
    never an unlink of a stale marker. Never raises; any error reads False.
    """
    current = time.time() if now is None else now
    path = svc / PUBLISH_MARKER_FILENAME
    try:
        record, mtime = _read_marker(path)
    except OSError:
        return False
    try:
        if record is None:
            return 0 <= current - mtime < PUBLISH_MARKER_MAX_AGE_SECS
        started_at = record.get("started_at")
        pid = record.get("pid")
        if not isinstance(started_at, str) or not isinstance(pid, int):
            return False
        started_epoch = calendar.timegm(time.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ"))
        if not (-PUBLISH_MARKER_MAX_AGE_SECS < current - started_epoch < PUBLISH_MARKER_MAX_AGE_SECS):
            return False
        stored = record.get("stable_pid_start_epoch")
        return bool(stable_pid_alive(pid, stored_start_epoch=str(stored) if stored is not None else ""))
    except Exception:  # noqa: BLE001 -- a hint reader never raises
        return False


#: Env var carrying the marker's `holder_token` to the holder's own successor spawn.
PUBLISH_HOLDER_TOKEN_ENV = "COORDINATOR_PUBLISH_HOLDER_TOKEN"


def _marker_holder_token(svc: Path) -> "tuple[Optional[str], Optional[int]]":
    """`(holder_token, holder_pid)` from the marker record; `(None, None)` when unreadable."""
    try:
        record, _ = _read_marker(svc / PUBLISH_MARKER_FILENAME)
    except OSError:
        return None, None
    if record is None:
        return None, None
    token = record.get("holder_token")
    pid = record.get("pid")
    return (token if isinstance(token, str) and token else None), (pid if isinstance(pid, int) else None)


_successor_scope = threading.local()


@contextmanager
def holder_successor_spawn() -> Iterator[None]:
    """Scope in which the publish holder (this process, holding the marker)
    may spawn its own successor pair under the held marker. Outside it a held
    marker refuses every spawn, the holder's included. Nests."""
    depth = getattr(_successor_scope, "depth", 0)
    _successor_scope.depth = depth + 1
    try:
        yield
    finally:
        _successor_scope.depth = depth


def _in_successor_scope() -> bool:
    return getattr(_successor_scope, "depth", 0) > 0


def publish_holder_env(engine_root: Optional[Path] = None) -> "dict[str, str]":
    """`{PUBLISH_HOLDER_TOKEN_ENV: token}` iff THIS process is the live holder of
    the marker for `engine_root` and is inside `holder_successor_spawn`, else
    `{}`. The holder merges it into the environment of its successor spawn so
    that spawn passes the boot gates. Read-only, spawn-free, never raises."""
    try:
        if not _in_successor_scope():
            return {}
        svc = svc_dir(engine_root)
        if not publish_marker_held(svc):
            return {}
        token, pid = _marker_holder_token(svc)
        if token and pid == os.getpid():
            return {PUBLISH_HOLDER_TOKEN_ENV: token}
    except Exception:  # noqa: BLE001 -- a hint reader never raises
        pass
    return {}


def publish_marker_blocks_boot(svc: Path, *, now: Optional[float] = None) -> bool:
    """Whether a boot gate must refuse to start a pair into `svc`'s engine root.

    `publish_marker_held`, minus the publish holder's own successor: the live
    holder inside `holder_successor_spawn`, or a process carrying the marker's
    `holder_token` (`PUBLISH_HOLDER_TOKEN_ENV`). Every other boot, including
    the holder outside the scope and one carrying a token of an earlier hold,
    still refuses. Read-only, spawn-free, never raises.
    """
    if not publish_marker_held(svc, now=now):
        return False
    token, pid = _marker_holder_token(svc)
    if token is None:
        return True
    if pid == os.getpid():
        return not _in_successor_scope()
    return os.environ.get(PUBLISH_HOLDER_TOKEN_ENV) != token


def wait_for_publish_release(
    engine_root: Optional[Path] = None,
    max_secs: float = DRAIN_WAIT_SECS,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Drain gate: block a caller up to `max_secs` (clamped to
    `DRAIN_WAIT_SECS`) while a publish marker is held. True iff the marker is
    not held on return (immediately, or released during the wait); False if
    still held at the deadline.

    TRAP: hook-path reader. Polls `publish_marker_held` only -- no
    subprocess, no unlink, never raises.
    """
    svc = svc_dir(engine_root)
    budget = max(0.0, min(float(max_secs), DRAIN_WAIT_SECS))
    deadline = clock() + budget
    while True:
        if not publish_marker_held(svc):
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(DRAIN_POLL_SECS, remaining))


def publish_marker_wedged(svc: Path, *, now: Optional[float] = None) -> bool:
    """True iff the marker belongs to a heartbeating holder (its record carries
    `heartbeat_secs`) whose mtime is older than `PUBLISH_HEARTBEAT_STALE_SECS`.
    A marker without the field (older publisher) is never wedged by this test.
    Read-only, spawn-free, never raises; any error reads False."""
    current = time.time() if now is None else now
    try:
        record, mtime = _read_marker(svc / PUBLISH_MARKER_FILENAME)
        if record is None or "heartbeat_secs" not in record:
            return False
        return current - mtime > PUBLISH_HEARTBEAT_STALE_SECS
    except Exception:  # noqa: BLE001 -- a hint reader never raises
        return False


def publish_wedge_remedy(engine_root: Optional[Path] = None) -> str:
    """One runnable line naming the holder to kill so the marker frees (a dead
    holder stops blocking at once). Never raises."""
    path = publish_marker_path(engine_root)
    try:
        record, _ = _read_marker(path)
        pid = record.get("pid") if record else None
    except Exception:  # noqa: BLE001
        pid = None
    if isinstance(pid, int):
        kill = f"taskkill /F /PID {pid}" if os.name == "nt" else f"kill -9 {pid}"
        return f"publish holder pid {pid} is wedged (marker {path}); run `{kill}` then retry"
    return f"publish marker {path} is stuck; delete it, then retry"


def wait_for_publish_swap(
    engine_root: Optional[Path] = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> bool:
    """Op-path drain gate: block a caller for the swap window, i.e. until the
    publish marker is released or its holder dies. True iff the marker is not
    held on return; False when the holder is wedged (heartbeat stale past
    `PUBLISH_HEARTBEAT_STALE_SECS`) or the backstop
    `PUBLISH_SWAP_BACKSTOP_SECS` elapses; the caller names
    `publish_wedge_remedy`.

    An op must never run cold while a healthy marker is held: the cold
    interpreter imports the tree being overwritten. A healthy swap lasts as
    long as the publisher's round (~170 s measured), so only a stale heartbeat
    frees a waiter early; `DRAIN_WAIT_SECS` bounds only the hook path.

    TRAP: not for hook-path callers (use `wait_for_publish_release`, <=0.5s).
    Read-only, spawn-free, never unlinks, never raises.
    """
    svc = svc_dir(engine_root)
    started = clock()
    deadline = started + PUBLISH_SWAP_BACKSTOP_SECS
    while True:
        if not publish_marker_held(svc):
            return True
        if publish_marker_wedged(svc, now=wall()):
            return False
        now = clock()
        remaining = deadline - now
        if remaining <= 0:
            return False
        poll = DRAIN_POLL_SECS if now - started < 1.0 else DRAIN_SWAP_POLL_SECS
        sleep(min(poll, remaining))


def _breadcrumb_pair_answers(engine_root: Optional[Path]) -> bool:
    """Whether the breadcrumb names a live server pid whose endpoint accepts a
    connection. Sends no request: a request with a wrong engine token evicts
    the server it reaches."""
    record = read_breadcrumb(engine_root)
    if record is None:
        return False
    pid = record.get("pid")
    pipe = record.get("pipe")
    if not isinstance(pid, int) or not isinstance(pipe, str) or not pipe:
        return False
    stored = record.get("stable_pid_start_epoch")
    if not stable_pid_alive(pid, stored_start_epoch=str(stored) if stored is not None else ""):
        return False
    return _pipe_is_alive(pipe)


def wait_for_new_pair_ready(
    engine_root: Optional[Path] = None,
    max_secs: float = DRAIN_WAIT_SECS,
    *,
    ping: Optional[Callable[[], bool]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    backoff_cap_secs: Optional[float] = None,
) -> bool:
    """Swap-side gate: poll up to `max_secs` until the engine pair for
    `engine_root` answers. True on the first answered probe (at least one
    probe is made even for `max_secs <= 0`); False if none answers by the
    deadline.

    `ping` overrides the probe (default: the breadcrumb names a live server
    pid and its endpoint accepts a connection). `backoff_cap_secs` doubles the
    poll interval from `NEW_PAIR_POLL_SECS` up to that cap; None keeps the fixed interval.

    TRAP: spawn-free and read-only -- it waits for a pair someone else started
    and never starts one, so a caller that needs the pair up spawns it first.
    Never raises; a probe that raises reads as unanswered.
    """
    probe = ping if ping is not None else (lambda: _breadcrumb_pair_answers(engine_root))
    deadline = clock() + max(0.0, float(max_secs))
    interval = NEW_PAIR_POLL_SECS
    while True:
        try:
            if probe():
                return True
        except Exception:  # noqa: BLE001 -- a hint reader never raises
            pass
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(interval, remaining))
        if backoff_cap_secs is not None:
            interval = min(interval * 2.0, max(NEW_PAIR_POLL_SECS, float(backoff_cap_secs)))


#: Poll-interval cap for `wait_for_successor_answer`'s backoff.
SUCCESSOR_POLL_BACKOFF_CAP_SECS = 1.0

#: Read deadline for the request-level successor probe; a booting server answers in well under this.
SUCCESSOR_PROBE_DEADLINE_SECS = 2.0


#: Reply bar for the warm-op successor probe: an attempt that answers later does not count, and the
#: gate polls again, so a successor whose pool is cold never passes.
WARM_OP_PROBE_DEADLINE_SECS = 0.5

#: The hook-lane op the handover gate sends: the guard evaluation every hook frame runs, so the
#: successor's guard worker has imported the guard stack before clients are flipped onto it.
WARM_OP_PROBE_METHOD = "warm_guard.evaluate"

#: A benign `PreToolUse` frame body for `WARM_OP_PROBE_METHOD`.
WARM_OP_PROBE_PARAMS = {
    "payload": {
        "hook_event_name": "PreToolUse",
        "session_id": "handover-probe",
        "tool_name": "Bash",
        "tool_input": {"command": "echo ok"},
        "cwd": "",
    }
}


#: The unanswered probe of the `wait_for_successor_answer` running on this thread, if any. A probe
#: that missed its deadline is still queued on the successor's guard pool; sending another every
#: poll stacks guard evaluations behind each other until a fresh one can never reply in time.
_PROBE_FLIGHT = threading.local()


def endpoint_answers_request(
    endpoint: str,
    token: str,
    *,
    deadline_secs: float = SUCCESSOR_PROBE_DEADLINE_SECS,
    method: str = "ping",
    params: Optional[dict] = None,
) -> bool:
    """True iff a real `method` request (default `ping`, which no pool worker evaluates) sent to
    `endpoint` under `token` comes back with a result.

    Unlike `_breadcrumb_pair_answers` this proves the server can EVALUATE a request, not that its
    listener accepts. TRAP: `token` must be the generation the endpoint was bound with; a wrong
    token evicts the server it reaches. Never raises.

    The exchange thread owns the handle and closes it: a buffered `close()` from this thread would
    take the lock `readline` holds and block until the server replies, defeating `deadline_secs`.
    """
    flight = getattr(_PROBE_FLIGHT, "slot", None)
    if flight and flight[0].is_alive():
        return False
    try:
        from coordinator_core.warm import client

        fh = client._open_pipe(endpoint)
    except Exception:  # noqa: BLE001 -- an unreachable endpoint reads as unanswered
        return False
    result: dict = {}

    def _exchange() -> None:
        try:
            request = {"jsonrpc": "2.0", "id": "successor-probe", "method": method, "params": dict(params or {}), "_engine_token": token}
            fh.write(json.dumps(request).encode("utf-8") + b"\n")
            fh.flush()
            result["line"] = fh.readline()
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass

    worker = threading.Thread(target=_exchange, name="successor-probe", daemon=True)
    worker.start()
    if flight is not None:
        flight[:] = [worker]
    worker.join(max(0.0, deadline_secs))
    if worker.is_alive():
        return False
    line = result.get("line")
    try:
        reply = json.loads(line) if line else None
    except ValueError:
        return False
    return isinstance(reply, dict) and "result" in reply and "error" not in reply


def endpoint_answers_warm_op(endpoint: str, token: str, *, deadline_secs: float = WARM_OP_PROBE_DEADLINE_SECS) -> bool:
    """True iff `WARM_OP_PROBE_METHOD`, the hook-lane guard evaluation a guard-pool worker runs, comes
    back with a result inside `deadline_secs`. Proves the successor serves the hook path, not a ping.
    Never raises."""
    return endpoint_answers_request(
        endpoint, token, deadline_secs=deadline_secs, method=WARM_OP_PROBE_METHOD, params=WARM_OP_PROBE_PARAMS
    )


def wait_for_successor_answer(
    engine_root: Optional[Path],
    *,
    token: str,
    superseded_pid: Optional[int],
    max_secs: float,
    request_probe: Callable[[str, str], bool] = endpoint_answers_warm_op,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[dict]:
    """Make-before-break gate: poll up to `max_secs` for a breadcrumb that names a live server
    other than `superseded_pid` whose endpoint answers a warm op (`endpoint_answers_warm_op`) under `token`. Returns that
    breadcrumb record, or None when no successor answers by the deadline (the superseded pair
    must then be left running).

    TRAP: read the superseded pair's pid and pipe BEFORE the successor boots; its breadcrumb
    overwrites the old one. Spawn-free, read-only, never raises.

    A breadcrumb identity (pid, pipe, start epoch) whose liveness check failed is not re-checked while
    the breadcrumb is unchanged. A live pid that fails the warm op is re-asked every tick: a booting
    successor fails it until its pool imports, and the poll backoff alone bounds that rate.
    """
    found: dict = {}
    rejected: set = set()

    def _probe() -> bool:
        record = read_breadcrumb(engine_root)
        if record is None:
            return False
        pid, pipe = record.get("pid"), record.get("pipe")
        if not isinstance(pid, int) or pid == superseded_pid or not isinstance(pipe, str) or not pipe:
            return False
        stored = record.get("stable_pid_start_epoch")
        identity = (pid, pipe, str(stored))
        if identity in rejected:
            return False
        if not stable_pid_alive(pid, stored_start_epoch=str(stored) if stored is not None else ""):
            rejected.add(identity)
            return False
        if not request_probe(pipe, token):
            return False
        found.update(record)
        return True

    _PROBE_FLIGHT.slot = []
    try:
        wait_for_new_pair_ready(
            engine_root, max_secs, ping=_probe, sleep=sleep, clock=clock,
            backoff_cap_secs=SUCCESSOR_POLL_BACKOFF_CAP_SECS,
        )
    finally:
        _PROBE_FLIGHT.slot = None
    return dict(found) or None


def _is_ancestor_pid(pid: int) -> bool:
    """Whether `pid` is a strict ancestor of this process. In-process
    psutil walk, no spawn; any failure reads False."""
    try:
        from coordinator_core.session.core import _psutil

        ps = _psutil()
        if ps is None:
            return False
        return any(p.pid == pid for p in ps.Process(os.getpid()).parents())
    except Exception:  # noqa: BLE001
        return False


def _live_ancestor_holds(path: Path) -> bool:
    """True iff `path` is a marker `publish_marker_held` still honours (live
    holder inside `PUBLISH_MARKER_MAX_AGE_SECS`), names another pid, and that
    pid is an ancestor of this process."""
    try:
        record, _ = _read_marker(path)
    except OSError:
        return False
    if record is None:
        return False
    pid = record.get("pid")
    if not isinstance(pid, int) or pid == os.getpid():
        return False
    if not publish_marker_held(path.parent):
        return False
    return _is_ancestor_pid(pid)


@contextmanager
def hold_publish_marker(engine_root: Path, *, holder: str) -> Iterator[Path]:
    """Hold the publish marker for `engine_root` while a copy runs.

    Writes `{pid, stable_pid_start_epoch, started_at, holder}` atomically
    (temp file + `locked_write.replace_with_retry`) under `svc_dir`,
    creating it; yields the marker path; on exit unlinks it only if it
    still names `os.getpid()`, so a marker another publisher rewrote is left
    in place.

    NESTING: a marker this process already holds (pid AND start epoch match)
    or a live ANCESTOR holds is yielded untouched; the outer hold owns the release.
    percolate-round.py spawns publish.py holding no marker, so that child is the sole holder;
    round.run_round holds it in-process via _quiesced_dest and spawns no publish.py.
    The ancestor branch guards a caller that nests.
    TRAP: a pid match alone would pass a dead predecessor that reused the pid.
    """
    path = publish_marker_path(engine_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _live_ancestor_holds(path):
        yield path
        return
    from coordinator_core.session.core import _win_create_time_epoch

    # TRAP: a zero epoch makes `stable_pid_alive` read the holder as dead, so
    # the marker would block nothing; refuse to hold rather than hold inertly.
    epoch = _win_create_time_epoch(os.getpid())
    if not epoch:
        raise OSError("could not establish publish-marker holder identity (no process start time)")
    try:
        existing, _ = _read_marker(path)
    except OSError:
        existing = None
    if (
        existing is not None
        and existing.get("pid") == os.getpid()
        and str(existing.get("stable_pid_start_epoch")) == str(epoch)
    ):
        yield path
        return
    record = {
        "pid": os.getpid(),
        "stable_pid_start_epoch": epoch,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "holder": holder,
        "holder_token": secrets.token_hex(8),
        "heartbeat_secs": PUBLISH_HEARTBEAT_SECS,
    }
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8", newline="\n")
    if not locked_write.replace_with_retry(str(tmp), str(path)):
        try:
            tmp.unlink()
        except OSError:
            pass
        raise OSError(f"could not publish marker {path}")
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(PUBLISH_HEARTBEAT_SECS):
            try:
                os.utime(path)
            except OSError:
                pass

    beat = threading.Thread(target=_beat, name="publish-marker-heartbeat", daemon=True)
    beat.start()
    try:
        yield path
    finally:
        stop.set()
        try:
            current, _ = _read_marker(path)
            if current is not None and current.get("pid") == os.getpid():
                path.unlink()
        except OSError:
            pass


def handover_pending_path(engine_root: Optional[Path] = None) -> Path:
    """`svc_dir(engine_root) / HANDOVER_PENDING_FILENAME`."""
    return svc_dir(engine_root) / HANDOVER_PENDING_FILENAME


def handover_pending_remaining_secs(
    engine_root: Optional[Path] = None, *, now: Optional[float] = None,
) -> float:
    """Seconds left on a handover-pending hold for `engine_root`; 0.0 when none is held.

    TRAP: reader on the mint path -- one read, no subprocess, no unlink of a
    stale file, never raises; unreadable, malformed or expired reads 0.0.
    """
    current = time.time() if now is None else now
    try:
        record = json.loads(handover_pending_path(engine_root).read_text(encoding="utf-8"))
        expires_at = record["expires_at"]
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            return 0.0
        return max(0.0, min(float(expires_at) - current, HANDOVER_PENDING_TTL_SECS))
    except Exception:  # noqa: BLE001 -- a hint reader never raises
        return 0.0


def handover_pending_held(engine_root: Optional[Path] = None, *, now: Optional[float] = None) -> bool:
    """Whether a publish handover is pending for `engine_root`: new mints hold until it clears."""
    return handover_pending_remaining_secs(engine_root, now=now) > 0.0


def await_stage_admission(
    engine_root: Optional[Path] = None,
    *,
    bound_s: Optional[float] = None,
    poll_s: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    """Queue a stage-leg or mint start behind a pending handover: True once none is pending, False if
    `bound_s` (default `STAGE_ADMISSION_BOUND_S`) lapses first.

    TRAP: client-side only -- a server op that slept here would itself be the in-flight request the
    handover waits on. One breadcrumb read per poll, no subprocess, never raises.
    """
    bound = STAGE_ADMISSION_BOUND_S if bound_s is None else bound_s
    poll = STAGE_ADMISSION_POLL_S if poll_s is None else poll_s
    start = monotonic()
    while True:
        if handover_pending_remaining_secs(engine_root) <= 0.0:
            return True
        waited = monotonic() - start
        if waited >= bound:
            return False
        sleep(min(poll, max(bound - waited, 0.0)))


@contextmanager
def hold_handover_pending(engine_root: Optional[Path] = None) -> Iterator[Path]:
    """Mark a publish handover pending for `engine_root` while the body runs.

    Writes `{pid, token, started_at, expires_at}` atomically; yields the path; on
    exit unlinks it only if it still carries this hold's token. `expires_at` is
    `HANDOVER_PENDING_TTL_SECS` ahead, so a crashed publisher cannot wedge mints.
    A hold this process already owns is yielded untouched (the outer hold releases).
    """
    path = handover_pending_path(engine_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = None
    if (
        isinstance(existing, dict)
        and existing.get("pid") == os.getpid()
        and handover_pending_held(engine_root)
    ):
        yield path
        return
    token = secrets.token_hex(8)
    now = time.time()
    record = {
        "pid": os.getpid(),
        "token": token,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expires_at": now + HANDOVER_PENDING_TTL_SECS,
    }
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8", newline="\n")
    if not locked_write.replace_with_retry(str(tmp), str(path)):
        try:
            tmp.unlink()
        except OSError:
            pass
        raise OSError(f"could not write handover-pending breadcrumb {path}")
    try:
        yield path
    finally:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(current, dict) and current.get("token") == token:
                path.unlink()
        except (OSError, ValueError):
            pass


def should_spawn_decision(
    record: Optional[dict],
    *,
    now: Optional[float] = None,
    lock_path: Path,
    extra_liveness: Optional[Callable[[dict], bool]] = None,
) -> bool:
    """The ONE debounce-decision body every `should_spawn` wrapper in this
    package calls -- `breadcrumb.should_spawn`, `supervisor.should_spawn`,
    `front_door.should_spawn`. Each wrapper differs only in WHICH record it
    reads and WHICH lock file it names; the decision logic itself, including
    the boot-in-flight fallback, is this one function.

    RETIRES THE PRIOR "duplicated rather than parameterized" RATIONALE.
    `supervisor.should_spawn` used to justify its own copy of this logic by
    naming `breadcrumb.py` as outside ITS chunk's `writes:` -- true then, and
    retired now: this chunk's own `writes:` names all three modules plus this
    file, so the reason to keep three bodies is gone (Kira finding #4, EM
    adjudication: "unify, don't merely share a primitive"). "Each publishes a
    distinct record" justifies distinct records, not distinct algorithms --
    the record-reader was already the caller's job before this change, and is
    exactly the parameter (`record`) this function now takes.

    True iff nothing currently vouches for an in-flight boot: `record` is
    `None`, malformed, aged past `SPAWN_DEBOUNCE_SECS`, names a dead pid, or
    (when `extra_liveness` is supplied) fails that additional proof -- in
    every one of those cases the record itself has nothing left to say, and
    this function falls through to `try_claim_boot` rather than returning
    `True` unconditionally (the bug this chunk exists to close: absence is
    exactly the succession window, and during it there was previously no
    debounce at all).

    False iff `record` is young (`age` in `[0, SPAWN_DEBOUNCE_SECS)`) AND its
    `pid` is alive AND (when `extra_liveness` is supplied) that predicate
    returns True -- a live record fully vouches, no lock is ever touched.

    `extra_liveness`, when supplied and the record's `pid` is otherwise
    alive-and-young, vouches directly when it passes. When it fails (a
    live-but-wedged process, `_pipe_is_alive`), a spawn is needed NOW, and
    `try_claim_boot` elects the one caller that makes it.

    `now` is an injectable clock for tests (`time.time()`-shaped: unix epoch
    seconds), matching `started_at`'s wall-clock provenance -- unlike
    `warm.lifecycle`'s `time.monotonic()` clocks, this comparison is
    inherently cross-process (one process's `started_at`, another process's
    `now`), so a monotonic clock (meaningless across processes) would be the
    wrong choice here.
    """
    if record is not None:
        started_at = record.get("started_at")
        started_epoch: Optional[int] = None
        if isinstance(started_at, str):
            try:
                started_epoch = calendar.timegm(time.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                started_epoch = None

        if started_epoch is not None:
            current = time.time() if now is None else now
            age = current - started_epoch
            if 0 <= age < SPAWN_DEBOUNCE_SECS:
                pid = record.get("pid")
                if isinstance(pid, int):
                    stored_epoch = record.get("stable_pid_start_epoch")
                    stored_epoch_str = str(stored_epoch) if stored_epoch is not None else ""
                    try:
                        alive = stable_pid_alive(pid, stored_start_epoch=stored_epoch_str)
                    except Exception:
                        # `stable_pid_alive` can raise `MissingPsutilError` -- a
                        # HINT consumer must not let that propagate; treat as
                        # "cannot vouch for this record."
                        alive = False
                    if alive:
                        if extra_liveness is None:
                            return False
                        try:
                            fully_alive = bool(extra_liveness(record))
                        except Exception:
                            fully_alive = False
                        if fully_alive:
                            return False
                        # A failed probe on a young live record is a spawn
                        # trigger every concurrent caller sees at once: elect
                        # one through the claim, never one spawn per caller.
                        if publish_marker_blocks_boot(lock_path.parent, now=now):
                            return False
                        return try_claim_boot(lock_path, now=now)

    # No record, or nothing in it currently vouches for an in-flight boot:
    # this is exactly the succession window this chunk closes. Absence used
    # to mean unconditional True here; it now means "ask the boot-in-flight
    # primitive," which is the fix.
    if publish_marker_blocks_boot(lock_path.parent, now=now):
        return False
    return try_claim_boot(lock_path, now=now)


def should_spawn(
    engine_root: Optional[Path] = None,
    *,
    now: Optional[float] = None,
) -> bool:
    """The debounce decision for THIS module's own breadcrumb file --
    delegates to `should_spawn_decision`, this package's one shared body (see
    that function's docstring for the full contract and why it replaced three
    separate copies).

    A young, alive breadcrumb is vouched for ONLY if its pipe also proves
    live (`_pipe_is_alive`, passed as `extra_liveness` below) -- pid-liveness
    alone means the PROCESS is running, not that it is serving. Without this
    second proof, a server that is alive but has stopped accepting
    connections (wedged) would debounce every caller's spawn for the whole
    `SPAWN_DEBOUNCE_SECS` window on pid-liveness alone, exactly the
    process-vs-pipe confusion this check exists to close.
    """
    record = read_breadcrumb(engine_root)

    def _pipe_extra_liveness(rec: dict) -> bool:
        pipe = rec.get("pipe")
        if not isinstance(pipe, str) or not pipe:
            # No pipe recorded to prove -- fall back to the pid-only answer,
            # i.e. this predicate does not further disprove liveness.
            return True
        return _pipe_is_alive(pipe)

    return should_spawn_decision(
        record,
        now=now,
        lock_path=boot_lock_path(breadcrumb_path(engine_root)),
        extra_liveness=_pipe_extra_liveness,
    )
