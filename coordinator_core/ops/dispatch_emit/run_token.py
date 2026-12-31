"""Run-scoped commit authorization for a warp `--ask` Workflow's in-run terminal commit.

The emit mints one token per run and returns it in the fire args, never in the script's bytes:
the harness hands it to the run as `args.runToken`, so no file a peer or a run agent can read
carries it. The run's final stage hands it to `dispatch.terminal_commit` through a
`coordinator:git-commit-agent`. `block_subagent_commit` admits that one invocation through
`admits`, a read-only match; the op then `redeem`s the record, an atomic claim exactly one
caller wins (a racing second invocation passes the guard and is refused there). After commit_v2
the op `consume`s the claim when a commit landed, else `release`s it back to live. A token
admits one landed product commit, never two; a halted run's record-only commit redeems and
releases it. A landed grind commit passes `landed` to `consume`, which leaves a spent receipt
(`spent/<run_id>.json`: the record's digest, script and mint time plus the landed sha, rows and
paths); `spent_receipt` answers a repeat call from it and lands nothing. Accepted residual: an op
process killed between `redeem` and `release` strands the claim until its holder is dead (its pid
gone, or in the same process its thread exited); the next `redeem` then adopts it. A live holder
past any age keeps its claim: it may still be committing. Every other subagent commit stays denied.

Invariants: the record lives under `engine_record_dir` in the settings home (never the worktree,
so no commit can carry it; off the repo's drive, so a stalled drive cannot hold a write); only a
sha256 of the token is stored, except a launcher child's escrow
(`escrow/<run_id>.json`), which only the stage-time twin write reads (`escrowed`) and which dies
with the record; the record names the run's script and a token admits nothing without that
script; a record older than `TTL_SECONDS` admits nothing. In-process file I/O only: no spawn.

Removal rule: only a landed commit, an ended or refused run, or a sanctioned peer release
removes a record; a removal without a landed commit (`consume`, `discard`, a re-`mint`) first
leaves `retired/<run_id>.json`, which `halt_own_token` reads so a halted run's record-only commit
survives it; `readmit_reviewed` is the only retired->live path, and only while no live, claimed or spent record exists.
`consume` and `discard` then wake the stages parked behind the ended run (`_wake_stage_waiters`);
`release` restores a running run and wakes nothing.
`tests/test_run_token_removers_enumerated.py` names every `consume` / `discard`
caller with its condition. This module's own unlinks are the protocol and are outside that walk:
`mint` unlinks a stale claimed record, a stale halted receipt, a stale escrow
and (when no live record is replaced) a stale retired receipt, `redeem` unlinks
the live record it claims, and `consume` / `discard` unlink their targets and the escrow.
`sweep_expired_escrows` unlinks escrows older than `TTL_SECONDS`. `sweep_expired_receipts` unlinks
spent, halted and retired receipts whose mtime (the settle time) is older than `RETENTION_SECONDS`; no
receipt is removed otherwise. Admitting readers stop honouring a receipt at `TTL_SECONDS`, but
`readmit_reviewed`'s spent guard and `ask_gate`'s `token_retired` / `reservation_spent` test presence only:
a swept receipt reads as never fired, so a run id re-used past `RETENTION_SECONDS` is the residual.
`live_records` / `held_records` (non-recursive) never list a receipt.

Pointers: every write of a live, claimed or spent record puts its `run_pointers` entry first, and every removal drops
it after the unlink; `live_records`, `held_records` and `session_records` read the pointer file, never a directory
(`strict=True` still lists). A pointer is a hint: the record read by its exact path is the truth.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.ops import kept_runs
from coordinator_core.ops.dispatch_emit import run_pointers
from coordinator_core.ops.dispatch_emit.engine_record_home import (  # noqa: F401  re-export
    TTL_SECONDS,
    _CLAIMED,
    _DIR,
    _ESCROW,
    _HALTED,
    _RETIRED,
    _RUN_ID_RE,
    _SPENT,
    _common_dir,
    _under,
    engine_record_dir,
    legacy_record_dir,
)
from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_read

#: Deadline for a read of the legacy in-`.git` home (the stalling drive); a stall reads as absent.
LEGACY_READ_DEADLINE_MS = 150.0
KINDS = ("ask", "grind")
#: A legacy claim (no holder pid recorded) older than this is adopted by the next `redeem`
#: (twice the dispatcher's 30s backstop: the original op's reply is long abandoned).
CLAIM_MAX_AGE_SECONDS = 60.0
#: A same-process claim whose holder thread exited is adoptable only after this age: racing
#: redeemers that read the claim just after a fast winner exits must lose, not adopt it.
THREAD_EXIT_GRACE_SECONDS = 2.0
#: Digests of earlier tokens a `carry_prior` re-mint keeps admitting, newest first, and how many.
_PRIOR = "prior"
MAX_PRIOR = 7
#: A spent, halted or retired receipt older than this (by mtime, its settle time) is swept; well past
#: `TTL_SECONDS` because some readers test a receipt's presence with no age bound.
RETENTION_SECONDS = 7 * 24 * 3600
#: The record fields every receipt (retired, spent, halted) copies from the record it replaces.
_RECEIPT_KEYS = ("run_id", "sha256", "script_path", "minted_at", _PRIOR)
_RETIRED_IDENTITY_KEYS = ("session_id", "sizing_rel", "kind", "ask_sha256")
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


class RunInFlight(RuntimeError):
    """`mint(carry_prior=True)` found the run id held by a different live launcher: its fresh,
    unhalted record names a launcher pid that is alive. Deliberately not a ValueError, which the
    mint callers swallow. Carries `run_id`, `holder_session` and `holder_pid`."""

    def __init__(self, run_id: str, holder_session: Optional[str], holder_pid: int) -> None:
        super().__init__(f"run {run_id} is held by a live launcher (pid {holder_pid}, session {holder_session})")
        self.run_id = run_id
        self.holder_session = holder_session
        self.holder_pid = holder_pid


class TokenUnreadable(OSError):
    """A token record exists and two reads of it stalled, so nothing was decided on it and nothing was changed.
    Only a `_patient` block raises it."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"the run token record of {path.stem} could not be read; nothing was changed; call again")


#: Set on the stand-in `_read` returns for a record that exists but stalled: no digest, script or holder in it is
#: known. It counts as live until its mint time ages out. trap: never write one back, never read a missing pid as a dead holder.
UNREADABLE = "unreadable"
SECOND_READ_MS = 1500.0
_PATIENT: "contextvars.ContextVar[bool]" = contextvars.ContextVar("run_token_patient", default=False)


@contextlib.contextmanager
def _patient() -> Iterator[None]:
    """Token reads in this block get one second, longer read after a stall, inside the op's remaining budget, then
    raise `TokenUnreadable`. For a call that mints, binds, claims or settles; hooks and listings take the stand-in."""
    token = _PATIENT.set(True)
    try:
        yield
    finally:
        _PATIENT.reset(token)


def is_unreadable(record: Optional[dict]) -> bool:
    return record is not None and record.get(UNREADABLE) is True


class RecordWriteCancelled(Exception):
    """`mint` was cancelled by its `WriteGate` before the record was published; nothing was minted."""


class WriteGate:
    """Lets a caller that abandons a `mint` thread keep it from publishing its record later.

    `mint` calls `begin` before the record write and `commit` after it, just ahead of the publishing
    replace; `cancel` (the caller, on its own thread) wins unless `commit` already ran. Every
    transition is a flag flip under one lock with no I/O inside it, so `cancel` never waits on a
    stalled disk. `commit` records the run id it publishes; `published_ids` is the runs this gate's emit
    made, the only ownership a submission holds over a run it did not name itself."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "idle"
        self._published: list = []

    def begin(self) -> bool:
        with self._lock:
            if self._state == "cancelled":
                return False
            self._state = "writing"
            return True

    def commit(self, run_id: Optional[str] = None) -> bool:
        with self._lock:
            if self._state == "cancelled":
                return False
            self._state = "committed"
            if run_id and run_id not in self._published:
                self._published.append(run_id)
            return True

    def published_ids(self) -> list:
        """The run ids whose record this gate committed, in commit order; a copy."""
        with self._lock:
            return list(self._published)

    def cancel(self) -> str:
        """The state the mint was in: "writing" (record write in flight), "idle" (not reached), or
        "committed" (record published; the cancel did not take)."""
        with self._lock:
            state = self._state
            if state != "committed":
                self._state = "cancelled"
            return state


#: The gate of the emit running in this context; `mint` honours it. Unset outside the submit hook.
WRITE_GATE: "contextvars.ContextVar[Optional[WriteGate]]" = contextvars.ContextVar("run_token_write_gate", default=None)


def _record_path(
    repo_root: Path,
    run_id: str,
    *,
    claimed: bool = False,
    spent: bool = False,
    halted: bool = False,
    escrow: bool = False,
    retired: bool = False,
    home: Optional[Path] = None,
) -> Optional[Path]:
    """The record path for `run_id`; a caller looping over many ids passes `home` (from `_record_home`) to resolve it once."""
    if not _RUN_ID_RE.match(run_id or ""):
        return None
    home = home if home is not None else _record_home(repo_root)
    if home is None:
        return None
    return _under(home / _DIR, run_id, claimed, spent, halted, escrow, retired)


_HOME_MEMO: dict = {}


def _record_home(repo_root: Path) -> Optional[Path]:
    """`engine_record_dir` memoized per (root, settings home, resolver): it resolves the git common dir
    (a realpath syscall) and a sibling scan asks for it once per run. Only a found home is kept."""
    from coordinator_core import _settings_home

    key = (str(repo_root), str(_settings_home.settings_home()), engine_record_dir)
    home = _HOME_MEMO.get(key)
    if home is None:
        home = engine_record_dir(repo_root)
        if home is not None:
            if len(_HOME_MEMO) > 256:
                _HOME_MEMO.clear()
                _ROOT_BY_DIR.clear()
            _HOME_MEMO[key] = home
    if home is not None:
        _ROOT_BY_DIR[str(home / _DIR)] = repo_root
    return home


#: Token directory -> the `repo_root` its records were last resolved for; `_publish_record` takes only a path.
_ROOT_BY_DIR: dict = {}
#: `(root, claimed, run_id)` of records only the legacy home holds, found at the last reconcile.
_LEGACY_ONLY: set = set()


def _ptr_fields(record: object) -> dict:
    return {k: record.get(k) for k in run_pointers.FIELDS} if isinstance(record, dict) else {}


def _ptr_put(repo_root: Optional[Path], run_id: str, state: str, record: object) -> None:
    """Pointer for `run_id` in `state`, before its record is written. Never raises: a failed put leaves the dirty marker."""
    if repo_root is None or not isinstance(run_id, str):
        return
    try:
        run_pointers.put(repo_root, run_id, state, _ptr_fields(record))
    except Exception:  # noqa: BLE001 -- a pointer is a hint
        pass


def _ptr_drop(repo_root: Optional[Path], run_id: str, state: str) -> None:
    """Drop the pointer after the record is unlinked. Never raises."""
    if repo_root is None or not isinstance(run_id, str):
        return
    try:
        run_pointers.drop(repo_root, run_id, state)
    except Exception:  # noqa: BLE001
        pass


def _ptr_drop_if_absent(repo_root: Path, run_id: str, state: str, path: Optional[Path]) -> None:
    """Drop a pointer put for a write that did not land, unless a record is there after all."""
    if path is not None and not path.exists():
        _ptr_drop(repo_root, run_id, state)


def _kind_state(kind: dict) -> Optional[str]:
    """Pointer state of a record kind flag set; None for halted, escrow and retired records, which have no pointer."""
    if kind.get("spent"):
        return "spent"
    if kind.get("halted") or kind.get("escrow") or kind.get("retired"):
        return None
    return "claimed" if kind.get("claimed") else "live"


def _legacy_path(repo_root: Path, run_id: str, **kind: bool) -> Optional[Path]:
    """The record's pre-relocation path under the git common dir; None for a malformed id or no common dir."""
    if not _RUN_ID_RE.match(run_id or ""):
        return None
    common = legacy_record_dir(repo_root)
    if common is None:
        return None
    flags = {k: bool(kind.get(k)) for k in ("claimed", "spent", "halted", "escrow", "retired")}
    return _under(common / _DIR, run_id, **flags)


def _read_legacy(repo_root: Path, run_id: str, **kind: bool) -> Optional[dict]:
    """Legacy-home read through `bounded_read`: the old home is on the drive that stalls.

    Sunset: records are written only under `engine_record_dir`, and a record dies after
    `TTL_SECONDS`, so once one TTL has passed since this lands no live token is legacy-only;
    delete `_read_legacy`, `_read_rec`, `_drop_legacy`, `_present` and the legacy listing then."""
    path = _legacy_path(repo_root, run_id, **kind)
    if path is None:
        return None
    raw = bounded_read(path, LEGACY_READ_DEADLINE_MS)
    if not isinstance(raw, bytes):
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _read_rec(repo_root: Path, run_id: str, **kind: bool) -> Optional[dict]:
    """The record under the settings home; only when that is missing, the legacy copy (new root wins)."""
    record = _read(_record_path(repo_root, run_id, **kind))
    return record if record is not None else _read_legacy(repo_root, run_id, **kind)


def minted_at(repo_root: Path, run_id: str) -> Optional[float]:
    """Epoch seconds the run's live token record was minted, or None (no live record). Never raises."""
    try:
        value = (_read_rec(repo_root, run_id) or {}).get("minted_at")
    except Exception:
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _present(repo_root: Path, run_id: str, **kind: bool) -> bool:
    path = _record_path(repo_root, run_id, **kind)
    return (path is not None and path.exists()) or _read_legacy(repo_root, run_id, **kind) is not None


def _drop_legacy(repo_root: Path, run_id: str, **kind: bool) -> None:
    """Unlink the legacy copy of a record, only when a bounded read finds one: a removed record
    must not resurface through the read fallback."""
    if _read_legacy(repo_root, run_id, **kind) is None:
        return
    path = _legacy_path(repo_root, run_id, **kind)
    try:
        if path is not None:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _unlink_both(repo_root: Path, run_id: str, **kind: bool) -> None:
    path = _record_path(repo_root, run_id, **kind)
    if path is not None:
        path.unlink(missing_ok=True)
    _drop_legacy(repo_root, run_id, **kind)
    state = _kind_state(kind)
    if state is not None:
        _ptr_drop(repo_root, run_id, state)


def _bounded_glob(directory: Path, deadline_ms: float, *, reap: bool = False, strict: bool = False) -> list[Path]:
    """`directory`'s `*.json` modified inside one `TTL_SECONDS`, [] when the listing outlives
    `deadline_ms` or fails. An older legacy file holds an expired token: reading it (one bounded
    thread per file) cost every landing and hook ~2s CPU over ~300 dead records. `reap` deletes
    those expired files in the same pass, so the legacy dir drains instead of being statted forever;
    only the unclaimed dir reaps (a claimed record's expiry is `_claim_expirable`'s call)."""
    try:
        os.stat(directory)
    except FileNotFoundError:
        return []  # the usual legacy dir: no worker thread to start and wait on
    except OSError:
        pass
    box: list[list[Path] | OSError] = []
    done = threading.Event()

    def work() -> None:
        try:
            cutoff = time.time() - TTL_SECONDS
            kept: list[Path] = []
            listed: Optional[kept_runs.KeptPass] = None
            try:
                scan = os.scandir(directory)
            except FileNotFoundError:
                box.append([])
                return
            with scan as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    if entry.stat().st_mtime >= cutoff:
                        kept.append(Path(entry.path))
                    elif reap:
                        listed = listed or kept_runs.open_pass(directory, "run_token.legacy")
                        if listed.holds(entry.path):
                            continue
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
            box.append(sorted(kept))
        except OSError as exc:
            box.append(exc)
        finally:
            done.set()

    try:
        threading.Thread(target=work, daemon=True).start()
    except RuntimeError as exc:
        if strict:
            raise OSError(f"cannot scan token directory {directory}") from exc
        return []
    if not done.wait(deadline_ms / 1000.0):
        if strict:
            raise TimeoutError(f"token directory scan timed out: {directory}")
        return []
    if not box:
        if strict:
            raise OSError(f"token directory scan failed: {directory}")
        return []
    result = box[0]
    if isinstance(result, OSError):
        if strict:
            raise result
        return []
    return result


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _read(path: Optional[Path]) -> Optional[dict]:
    """The record at `path`, None when it is absent, denied or broken, an `_unread_record` when the read stalled.
    A read of the same file already running is waited for, not taken as a stall."""
    if path is None:
        return None
    from coordinator_core import dispatch_abandon
    from coordinator_core.ops.dispatch_emit.halt_resume_record import JSON_READ_DEADLINE_MS, STALLED, bounded_json_state

    got = bounded_json_state(path, JSON_READ_DEADLINE_MS, await_inflight=True)
    if got is STALLED and _PATIENT.get():
        left = dispatch_abandon.remaining()
        again = SECOND_READ_MS if left is None else min(SECOND_READ_MS, (left - dispatch_abandon.REPLY_MARGIN_SECS) * 1000.0)
        if again > 0:
            got = bounded_json_state(path, again, await_inflight=True)
    if got is STALLED:
        stand_in = _unread_record(path)
        if stand_in is not None and _PATIENT.get():
            raise TokenUnreadable(path)
        return stand_in
    return got if isinstance(got, dict) else None


def _unread_record(path: Path) -> Optional[dict]:
    """The `UNREADABLE` stand-in for the record at `path`: what its pointer knows, minted at the file's own time when
    the pointer has none. None when no file is there."""
    path = Path(path)
    try:
        written = path.stat().st_mtime
    except OSError:
        return None
    state = path.parent.name if path.parent.name in (_CLAIMED, _SPENT) else "live" if path.parent.name == _DIR else None
    root = _ROOT_BY_DIR.get(str(path.parent if state == "live" else path.parent.parent))
    known = run_pointers.known_fields(root, path.stem, state) if state is not None and root is not None else {}
    return {
        "run_id": path.stem, "sha256": "", "script_path": "", "minted_at": written, "session_id": None,
        "sizing_rel": None, "kind": "ask", **known, UNREADABLE: True,
    }


_RECORD_CACHE: dict = {}
_RECORD_CACHE_MAX = 4096


def _read_signed(key: str, sig: tuple, fetched: Optional[dict] = None) -> Optional[dict]:
    """The record at `key` whose stat signature is `sig`: the cached read while `sig` is unchanged, else
    `fetched[key]` (a `_read_batch` result) or one bounded read, cached. None when the file is unreadable.
    Trap: a full cache clears mid-batch, so a key that was a hit when the batch was chosen is read here.
    The returned dict is shared; copy before mutating."""
    hit = _RECORD_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    record = fetched[key] if fetched is not None and key in fetched else _read(Path(key))
    if record is None or is_unreadable(record):
        _RECORD_CACHE.pop(key, None)
        return record
    if len(_RECORD_CACHE) >= _RECORD_CACHE_MAX:
        _RECORD_CACHE.clear()
    _RECORD_CACHE[key] = (sig, record)
    return record


def read_cached(path: Optional[Path]) -> Optional[dict]:
    """`_read(path)` for the question "is this one run's token readable, and what does it say?": one stat,
    then the record cache `_cached_records` shares. An absent file costs the stat alone (no worker thread),
    an unchanged one nothing more, so a scan over many runs reads each token file once. The dict is a copy."""
    if path is None:
        return None
    key = str(path)
    try:
        st = os.stat(key)
    except OSError:
        _RECORD_CACHE.pop(key, None)
        return None
    record = _read_signed(key, (st.st_mtime_ns, st.st_size))
    return None if record is None else dict(record)


def _read_cached_many(paths: list) -> list:
    """`[read_cached(p) for p in paths]`, with every file the record cache lacks read in one `_read_batch`."""
    signed: list = []
    for path in paths:
        try:
            st = os.stat(path)
        except (OSError, TypeError):
            signed.append((str(path), None))
        else:
            signed.append((str(path), (st.st_mtime_ns, st.st_size)))
    misses = [key for key, sig in signed if sig is not None and (_RECORD_CACHE.get(key) or (None,))[0] != sig]
    fetched = {**dict.fromkeys(misses), **_read_batch(misses)} if misses else {}
    out: list = []
    for key, sig in signed:
        if sig is None:
            _RECORD_CACHE.pop(key, None)
        record = _read_signed(key, sig, fetched) if sig is not None else None
        out.append(None if record is None else dict(record))
    return out


def _scan_signed(directory: Path, *, strict: bool = False) -> tuple[list[tuple[str, tuple, dict]], bool]:
    """`directory`'s `*.json` records as `(stem, (mtime_ns, size), record)` sorted by name, and whether an
    entry could not be statted or parsed (always False under `strict`, which raises instead). One listing;
    a file is opened only when its (mtime, size) differs from the cached read."""
    records: list[tuple[str, tuple, dict]] = []
    failed = False
    try:
        try:
            scan = os.scandir(directory)
        except FileNotFoundError:
            return [], False
        with scan as it:
            entries = sorted((e for e in it if e.name.endswith(".json")), key=lambda e: e.name)
            signed = []
            for entry in entries:
                try:
                    st = entry.stat()
                except OSError:
                    if strict:
                        raise
                    failed = True
                    continue
                signed.append((entry, (st.st_mtime_ns, st.st_size)))
            misses = [e.path for e, sig in signed if (_RECORD_CACHE.get(e.path) or (None,))[0] != sig]
            fetched = {**dict.fromkeys(misses), **_read_batch(misses)} if misses else {}
            for entry, sig in signed:
                record = _read_signed(entry.path, sig, fetched)
                if strict and (record is None or is_unreadable(record)):
                    raise OSError(f"cannot read token record {entry.path}")
                if record is None or is_unreadable(record):
                    failed = True
                if record is not None:
                    records.append((entry.name[:-5], sig, record))
    except OSError:
        if strict:
            raise
        return [], True
    return records, failed


def _cached_records(directory: Path, *, strict: bool = False) -> list[tuple[str, dict]]:
    """`directory`'s `*.json` records, sorted by name. One listing; a file is opened only when its
    (mtime, size) from the listing differs from the cached read, so an unchanged token dir opens nothing.
    A write replaces the file (new mtime/size) and so invalidates its own entry."""
    records, _failed = _scan_signed(directory, strict=strict)
    return [(stem, dict(record)) for stem, _sig, record in records]


def _read_batch(keys: list) -> dict:
    """`{path: record}` for the token files at `keys`, all read on ONE bounded worker thread (a thread per
    small file is the cost of a cold token dir). The wait is `JSON_READ_DEADLINE_MS` plus 1ms per file; a
    file that is absent, denied, oversize or not a JSON object is absent from the result; one the worker has
    not reached by then is its `_unread_record`. The worker is left to finish after a stall."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import (
        DENIED_RETRY_S, JSON_READ_DEADLINE_MS, JSON_READ_MAX_BYTES, NOT_THERE,
    )

    got: list = []
    settled: set = set()
    done = threading.Event()

    def work() -> None:
        try:
            left = list(keys)
            for pause_s in (*DENIED_RETRY_S, None):
                denied = []
                for key in left:
                    try:
                        with open(key, "rb") as fh:
                            # Sized from fstat: `read(JSON_READ_MAX_BYTES + 1)` allocates the whole cap per file.
                            size = os.fstat(fh.fileno()).st_size
                            got.append((key, fh.read(min(size, JSON_READ_MAX_BYTES) + 1)))
                    except NOT_THERE:
                        pass
                    except OSError:
                        denied.append(key)
                        continue
                    settled.add(key)
                left = denied
                if not left or pause_s is None:
                    break
                time.sleep(pause_s)
            settled.update(left)
        finally:
            done.set()

    try:
        threading.Thread(target=work, daemon=True).start()
    except RuntimeError:
        return {key: rec for key in keys if (rec := _unread_record(Path(key))) is not None}
    out: dict = {}
    if not done.wait((JSON_READ_DEADLINE_MS + len(keys)) / 1000.0):
        out = {key: rec for key in keys if key not in settled and (rec := _unread_record(Path(key))) is not None}
    for key, raw in list(got):
        if len(raw) > JSON_READ_MAX_BYTES:
            continue
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            out[key] = parsed
    return out


def _fresh(record: dict) -> bool:
    minted = record.get("minted_at")
    return isinstance(minted, (int, float)) and time.time() - minted <= TTL_SECONDS


_ASK_RUN_ID_RE = re.compile(r"^ask-\d{8}T\d{6}-[0-9a-f]{6}\Z")


def new_ask_run_id() -> str:
    """A fresh raw-ask run id, `ask-<YYYYmmddTHHMMSS>-<hex6>`."""
    return f"ask-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"


def is_ask_run_id(value: object) -> bool:
    return isinstance(value, str) and _ASK_RUN_ID_RE.match(value) is not None


def mint(
    repo_root: Path,
    run_id: str,
    script_path: str,
    *,
    session_id: Optional[str] = None,
    sizing_rel: Optional[str] = None,
    kind: str = "ask",
    marker: bool = False,
    carry_prior: bool = False,
    ask_sha256: Optional[str] = None,
    retired_cause: Optional[dict] = None,
    launcher_pid: Optional[int] = None,
    launcher_id: Optional[str] = None,
) -> str:
    """Write the run's record and return the token. Raises ValueError when no git dir resolves,
    the run id is malformed, `script_path` is empty or `kind` is not one of `KINDS`: an unbound
    token is never minted.

    `session_id` and `sizing_rel` (None for a raw ask until its gate binds the sizing it minted,
    `bind_sizing`) let `run_owns_sizing` tell an in-flight run's sizing from an abandoned one.
    `kind` ("ask" raw-ask run, "grind" queue-grind run) is recorded as `"kind"`; a record without
    it reads as "ask". Raises `RecordWriteCancelled` when the context's `WRITE_GATE` was cancelled
    before the record published, and `TokenUnreadable` before any write when the record it replaces stalls.

    `carry_prior=True` is a re-emit of a run id that may already be running (a resume or refire
    onto the same id): when the live record it replaces is fresh, its
    digests stay admitted on the new record, each for its own script only, so the token a running script already holds
    does not die with the re-mint. Still one record, so still one landed commit. Default False: a
    re-mint retires every earlier token.

    `marker=True` is the submit hook's pre-answer mint of a brand-new run id: one record write through
    the `WRITE_GATE`, no prior-record read, no stale-twin sweep, no live-index update. The run's own
    emit re-mints the id in full.

    `ask_sha256` is the normalized hash of a raw ask's text (`extant_work.normalized_ask_hash`),
    recorded so a refire of the same ask finds this run. A full mint passing None keeps the key of
    the record it replaces.

    `retired_cause` ({by_run_id, matching_key}) is recorded on the receipt of the record this mint
    replaces, with the caller's `module:function` as `path`.

    `launcher_pid` (default: this process, none inside the warm server or its pool) is recorded on a full record as the launcher instance that
    holds the run. A `carry_prior` mint over a fresh record that was not minted before a halt marker,
    and whose recorded `launcher_pid` is a different, live process, raises `RunInFlight` before any
    write: two launchers never hold one run id. The holder's own re-emit carries as before; a record
    with no `launcher_pid` (a marker mint, an older record) names no holder and is not refused. A
    replaced record that predates a `halted` marker is carried, so the halted launcher can still land; one that
    predates a landed, closed or superseded marker is not.

    `launcher_id` (the launcher's run-parent id, `resume-<run>-<hex>`) is recorded on a full record. A
    `carry_prior` mint presenting the same `launcher_id` as the live holder is that launcher's own nested
    emit and is never refused; a different or absent id, and any session id, never matches.

    A mint under `COORDINATOR_EXECUTION_ROUTE=warm_server` records `minted_route: warm_server` and no
    `launcher_pid`, even when the caller passes one. A record with `minted_route: warm_server` and no
    `launcher_id` names an engine process, not a launcher: its pid is never a holder."""
    cause_path = _frame_path(sys._getframe(1))
    if not isinstance(script_path, str) or not script_path.strip():
        raise ValueError("run token: script_path is required")
    if kind not in KINDS:
        raise ValueError(f"run token: kind must be one of {KINDS}, got {kind!r}")
    path = _record_path(repo_root, run_id)
    if path is None:
        raise ValueError(f"run token: no git common dir under {repo_root} or a malformed run id {run_id!r}")
    from dataclasses import asdict
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        DeadlineRefused, bind_issued_run, current_issued_deadline, issued_run_binding,
    )

    context_bound = current_issued_deadline()
    durable_bound = issued_run_binding(repo_root, run_id=run_id)
    if context_bound is not None and durable_bound is not None and context_bound != durable_bound:
        raise DeadlineRefused("binding-mismatch")
    effective_bound = context_bound or durable_bound
    if effective_bound is not None:
        effective_bound.remaining_ns()
    token = secrets.token_hex(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "sha256": _digest(token),
        "script_path": script_path,
        "minted_at": time.time(),
        "session_id": session_id,
        "sizing_rel": sizing_rel,
        "kind": kind,
    }
    if effective_bound is not None:
        record["issued_deadline"] = asdict(effective_bound)
    if ask_sha256:
        record["ask_sha256"] = ask_sha256
    if marker:
        _publish_record(path, json.dumps(record, sort_keys=True), issued_deadline=effective_bound)
        if effective_bound is not None:
            bind_issued_run(repo_root, run_id, script_path, effective_bound)
        return token
    # Receipt first: unlinking first would erase the remint case's receipt. The spent receipt stays:
    # it matches only the landed token's digest, so a re-mint still answers that token already_landed.
    with _patient():
        replaced = _read_rec(repo_root, run_id)
        _read_rec(repo_root, run_id, retired=True)  # `_write_retired` folds it in below; a stall must refuse before any write
    if not ask_sha256 and replaced is not None and isinstance(replaced.get("ask_sha256"), str):
        record["ask_sha256"] = replaced["ask_sha256"]
    own_launcher_id = launcher_id if isinstance(launcher_id, str) and launcher_id else None
    from_warm_server = os.environ.get(_ROUTE_ENV) == _WARM_SERVER_ROUTE
    if from_warm_server:
        record["minted_route"] = _WARM_SERVER_ROUTE
        mine = None
    else:
        mine = launcher_pid if isinstance(launcher_pid, int) and launcher_pid > 0 else _own_launcher_pid()
    if mine is not None:
        record["launcher_pid"] = mine
    if own_launcher_id is not None:
        record["launcher_id"] = own_launcher_id
    replaced_halted = replaced is not None and _predates_halt(repo_root, replaced)
    halt_carry = replaced_halted and _predates_halt(repo_root, replaced, (_halted_status(),))
    if carry_prior and replaced is not None and _fresh(replaced) and not replaced_halted:
        holder = replaced.get("launcher_pid")
        is_own_launcher = own_launcher_id is not None and replaced.get("launcher_id") == own_launcher_id
        is_engine_minted = replaced.get("minted_route") == _WARM_SERVER_ROUTE and not replaced.get("launcher_id")
        if (
            isinstance(holder, int) and holder > 0 and holder != mine and not is_own_launcher
            and not is_engine_minted and _holder_alive(holder)
        ):
            session = replaced.get("session_id")
            raise RunInFlight(run_id, session if isinstance(session, str) else None, holder)
    if (
        carry_prior and replaced is not None and _fresh(replaced) and (not replaced_halted or halt_carry)
        and isinstance(replaced.get("sha256"), str) and isinstance(replaced.get("script_path"), str)
    ):
        carried = _prior_entries(replaced, include_own=True)
        record[_PRIOR] = [{"sha256": d, "script_path": sc} for d, sc in carried][:MAX_PRIOR]
    if replaced is not None:
        _write_retired(repo_root, run_id, replaced, _cause(cause_path, retired_cause))
    else:
        _unlink_both(repo_root, run_id, retired=True)
    for stale in ({"claimed": True}, {"halted": True}, {"escrow": True}):
        _unlink_both(repo_root, run_id, **stale)
    # A params file left by the prior mint carries its token; a no-prompt-block land_run would
    # read it back and be refused as "spent, expired or not the one minted". A carry_prior record
    # still admits that token, so its params file stays. A re-mint over recorded product params
    # rebinds them to the new token below instead of leaving the run with none for land to read.
    # Deferred: the channel module imports this one.
    rebind_from = None
    if not record.get(_PRIOR):
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as _chan

        rebind_from = _chan.recorded_land_params(repo_root, run_id)
        for stale_params in (_chan.params_path(repo_root, run_id), _chan.land_params_path(repo_root, run_id)):
            if stale_params is not None:
                stale_params.unlink(missing_ok=True)
    _publish_record(path, json.dumps(record, sort_keys=True), issued_deadline=effective_bound)
    if rebind_from is not None:
        target = _chan.params_path(repo_root, run_id)
        if target is not None:
            _chan.materialize(target, {**rebind_from, "run_token": token, "script_path": script_path})
    if effective_bound is not None:
        bind_issued_run(repo_root, run_id, script_path, effective_bound)
    _drop_legacy(repo_root, run_id)
    _index("index_mint", repo_root, run_id, record["minted_at"])
    return token


def _assert_creatable(directory: str) -> None:
    """Raises the PermissionError of a denied create in `directory` on the first try.
    Trap: `tempfile.mkstemp` on Windows treats a PermissionError in a directory `os.access` calls writable
    (every ACL-denied one, as a sandbox leaves it) as a name collision and retries 10000 times, minutes of
    CPU before it raises, so the denial would reach the submit hook as a stall."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    probe = os.path.join(directory, f".mint-probe.{secrets.token_hex(6)}")
    os.close(os.open(probe, flags, 0o600))
    os.remove(probe)


def _publish_record(path: Path, text: str, *, issued_deadline: object = None) -> None:
    """Write `text` to a sibling temp file and replace `path` with it, unless the context's `WriteGate`
    was cancelled meanwhile: a write that outlives its abandoned caller leaves no record, only a
    removed temp file. Raises `RecordWriteCancelled` then."""
    from coordinator_core.atomic_replace import _replace_with_retry

    gate = WRITE_GATE.get()
    if gate is not None and not gate.begin():
        raise RecordWriteCancelled(path.stem)
    if issued_deadline is None:
        from coordinator_core.ops.workflow_fire.issued_deadline import current_issued_deadline

        issued_deadline = current_issued_deadline()
    if issued_deadline is not None:
        issued_deadline.remaining_ns()
    _assert_creatable(str(path.parent))
    fd, tmp = tempfile.mkstemp(prefix=".mint.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if issued_deadline is not None:
            issued_deadline.remaining_ns()
        if gate is not None and not gate.commit(path.stem):
            raise RecordWriteCancelled(path.stem)
        _put_pointer_for(path, text)
        _replace_with_retry(tmp, str(path))
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _put_pointer_for(path: Path, text: str) -> None:
    """The pointer of the live, claimed or spent record about to be published at `path`; the one seam for every
    publisher (`mint`, `minted_run._restore_token`). Skips a path whose token directory no `_record_path` resolved."""
    base = path.parent if path.parent.name == _DIR else path.parent.parent
    state = {_DIR: "live", _CLAIMED: "claimed", _SPENT: "spent"}.get(path.parent.name)
    root = _ROOT_BY_DIR.get(str(base))
    if state is None or root is None or base.name != _DIR:
        return
    try:
        record = json.loads(text)
    except ValueError:
        return
    _ptr_put(root, path.stem, state, record)


def _frame_path(frame: object) -> str:
    """`module:function` of a caller frame; the public entry reads `sys._getframe(1)` itself, so the
    name is the caller's, never this module's."""
    try:
        return f"{frame.f_globals.get('__name__', '?')}:{frame.f_code.co_name}"  # type: ignore[attr-defined]
    except AttributeError:
        return "?:?"


def _cause(path: str, retired_cause: Optional[dict]) -> dict:
    """The `retired_cause` a receipt carries: the caller `path` plus any `by_run_id` / `matching_key`."""
    cause = {"path": path}
    if isinstance(retired_cause, dict):
        cause.update({k: v for k, v in retired_cause.items() if k != "path"})
    return cause


def _write_retired(repo_root: Path, run_id: str, record: Optional[dict], cause: Optional[dict] = None) -> None:
    """Leave `retired/<run_id>.json` (`_RECEIPT_KEYS` plus the record's `session_id`, `sizing_rel`, `kind`,
    `ask_sha256`, then `retired_at` and `retired_cause`) for a record about to be removed without a landed
    commit. `cause` is the dict `_cause` built from the public entry's caller frame. Never raises: a missing
    receipt only costs the halt admit."""
    target = _record_path(repo_root, run_id, retired=True)
    if record is None or target is None:
        return
    from coordinator_core.atomic_replace import atomic_write_bytes

    receipt = {k: record.get(k) for k in _RECEIPT_KEYS if record.get(k) is not None}
    for key in _RETIRED_IDENTITY_KEYS:
        if record.get(key) is not None:
            receipt[key] = record[key]
    receipt["retired_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1e6) % 1000000:06d}Z"
    if cause is not None:
        receipt["retired_cause"] = cause
    chain = _retired_chain(record, _read_rec(repo_root, run_id, retired=True))
    if chain:
        receipt[_PRIOR] = chain
    else:
        receipt.pop(_PRIOR, None)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, json.dumps(receipt, sort_keys=True).encode("utf-8"), preserve_mode=False)
    except OSError:
        pass


def _prior_entries(record: dict, *, include_own: bool = False) -> list[tuple[str, str]]:
    """`(sha256, script_path)` pairs a record admits besides its own digest, newest first, with the
    record's own pair first when `include_own`. An entry is `{sha256, script_path}`; a legacy bare
    digest is bound to the record's own script. Malformed entries are dropped, never admitted."""
    script = record.get("script_path")
    out: list[tuple[str, str]] = []
    if include_own and isinstance(record.get("sha256"), str) and isinstance(script, str) and script:
        out.append((record["sha256"], script))
    for entry in record.get(_PRIOR) or ():
        if isinstance(entry, str):
            digest, bound = entry, script
        elif isinstance(entry, dict):
            digest, bound = entry.get("sha256"), entry.get("script_path")
        else:
            continue
        if isinstance(digest, str) and isinstance(bound, str) and bound:
            out.append((digest, bound))
    return out


def _retired_chain(record: dict, earlier: Optional[dict]) -> list[dict]:
    """The `{sha256, script_path}` entries a retired receipt keeps admitting besides its own
    `sha256`, newest first and at most `MAX_PRIOR`: the record's `_PRIOR`, then the earlier receipt's
    own pair and `_PRIOR`. An earlier receipt is folded in at any age (a launch outlives `TTL_SECONDS`);
    each entry keeps its own script, so one overwrite never drops a token the run still holds."""
    own = record.get("sha256")
    chain = _prior_entries(record)
    if earlier is not None:
        chain.extend(_prior_entries(earlier, include_own=True))
    seen: set[tuple[str, str]] = set()
    kept: list[dict] = []
    for digest, bound in chain:
        if digest != own and (digest, bound) not in seen:
            seen.add((digest, bound))
            kept.append({"sha256": digest, "script_path": bound})
    return kept[:MAX_PRIOR]


def _index(fn: str, repo_root: Path, *args) -> None:
    """Keep the live-run index in step with the records. Deferred import: the index module
    imports this one."""
    from coordinator_core.ops.dispatch_emit import live_run_writes

    getattr(live_run_writes, fn)(repo_root, *args)


def escrow(repo_root: Path, run_id: str, token: str) -> bool:
    """Keep `token` in plaintext at `escrow/<run_id>.json` so the stage-time twin write can read it
    back without an agent. False when no record dir resolves or the run id is malformed.

    Trap: the plaintext token sits on disk from emit, not from stage. It lives under the settings
    home (never the worktree, never the script's bytes), so the invariant that no commit or script
    carries the token still holds; do not move it into the script."""
    path = _record_path(repo_root, run_id, escrow=True)
    if path is None or not isinstance(token, str):
        return False
    from coordinator_core.atomic_replace import atomic_write_bytes

    record = {"run_id": run_id, "token": token, "minted_at": time.time()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode("utf-8"), preserve_mode=False)
    except OSError:
        return False
    return True


def escrowed(repo_root: Path, run_id: str) -> Optional[str]:
    """Read-only: the escrowed token while it is TOKEN_RE-shaped and the run's live (unclaimed)
    record is fresh with a matching sha256; else None. Never raises. A claimed record never
    admits (`redeem` dropped the plaintext twins; a later write must not re-create one); a
    `release` restores the live record, so the token is readable again."""
    try:
        return _escrowed(repo_root, run_id)
    except Exception:  # noqa: BLE001 -- a peek never fails its caller
        return None


def _escrowed(repo_root: Path, run_id: str) -> Optional[str]:
    held = _read_rec(repo_root, run_id, escrow=True)
    token = held.get("token") if held else None
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return None
    live = _read_rec(repo_root, run_id)
    if live is None or not _fresh(live):
        return None
    if not hmac.compare_digest(str(live.get("sha256") or ""), _digest(token)):
        return None
    return token


def escrow_unknown(repo_root: Path, run_id: str) -> bool:
    """True when `escrowed` answers None only because a record stalled: ask it before retiring a token on that None."""
    try:
        with _patient():
            _escrowed(repo_root, run_id)
    except TokenUnreadable:
        return True
    except Exception:  # noqa: BLE001 -- as `escrowed`
        pass
    return False


def _escrow_in_claim(repo_root: Path, run_id: str, script_rel: str) -> Optional[str]:
    """The escrowed token while a commit started since the run's last halt holds its claim, else None."""
    # trap: `mint` deletes the claim, so a re-mint here would void a landing in progress.
    path = _record_path(repo_root, run_id, claimed=True)
    claim = _read_rec(repo_root, run_id, claimed=True)
    if claim is None or path is None or _claim_expirable(claim, path):
        return None
    if _predates_halt(repo_root, {**claim, "minted_at": claim.get("claimed_at")}):
        return None
    token = (_read_rec(repo_root, run_id, escrow=True) or {}).get("token")
    return token if _matches(claim, run_id, token, script_rel, repo_root) else None


@_patient()
def bind_resume_token(
    repo_root: Path,
    run_id: str,
    script_rel: str,
    *,
    session_id: Optional[str] = None,
    sizing_rel: Optional[str] = None,
) -> Optional[str]:
    """The token a run's resume script is to be launched with, bound to `script_rel`: the escrowed token
    while `admits` it for that script (fresh, minted after any halt marker), else a `carry_prior` re-mint
    bound to `script_rel` and escrowed. None when no record or escrow can be written, which leaves the
    resumed run to refuse its commit stage. Raises `TokenUnreadable`, nothing changed, when a record it must judge stalls.

    Trap: a re-mint bound to a new script retires the token a script already running on the old one holds
    (`mint` keeps prior digests only for the same script), so call this before the script launches and hand
    the returned token to it as `args.runToken`; the escrow alone never reaches the script."""
    landing = _escrow_in_claim(repo_root, run_id, script_rel)
    if landing:
        return landing
    held = _escrowed(repo_root, run_id)
    if held and admits(repo_root, run_id, held, script_rel):
        return held
    prior = _read_rec(repo_root, run_id) or {}
    fields = {
        "session_id": session_id or prior.get("session_id"),
        "sizing_rel": sizing_rel or prior.get("sizing_rel"),
        "carry_prior": True,
    }
    try:
        try:
            token = mint(repo_root, run_id, script_rel, **fields)
        except RunInFlight as holder:
            # The run's own recompose re-binding under its live launcher: the holder keeps the hold.
            token = mint(repo_root, run_id, script_rel, launcher_pid=holder.holder_pid, **fields)
    except TokenUnreadable:
        raise
    except (OSError, ValueError, RunInFlight):
        return None
    return token if escrow(repo_root, run_id, token) else None


def _retry_key(session_id: str, digest: str) -> str:
    return "workflow-retry-" + _digest(json.dumps([session_id, digest]))


def _keep_refused(repo_root: Path, run_id: str, record: dict) -> bool:
    """Index the original private escrow by owner and ask. The index contains no token."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    if not escrowed(repo_root, run_id):
        return False
    key = _retry_key(record["session_id"], record["ask_sha256"])
    hint = _record_path(repo_root, key, escrow=True)
    if hint is None:
        return False
    try:
        atomic_write_bytes(hint, json.dumps(record, sort_keys=True).encode(), preserve_mode=False)
        return True
    except OSError:
        return False


def _retry_expired(record: dict, now: float) -> bool:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.abandoned_runs import TOKENLESS_QUIET_SECONDS

    minted = record.get("minted_at")
    sid = record.get("session_id")
    if not sid or type(minted) not in (float, int) or not 0 <= now - minted < TOKENLESS_QUIET_SECONDS:
        return True
    exited = warp_live._codex_owner_exited(sid, minted)
    return warp_live._owner_exited(sid, None) if exited is None else exited


def refused_workflow(repo_root: Path, session_id: str, digest: str) -> Optional[tuple[dict, str]]:
    """Private to an explicit retry. A hint cannot admit a stale, replaced or differently retired run."""
    record = _read_rec(repo_root, _retry_key(session_id, digest), escrow=True)
    if not record or record.get("session_id") != session_id or record.get("ask_sha256") != digest:
        return None
    rid = record.get("run_id")
    if not is_ask_run_id(rid) or _retry_expired(record, time.time()):
        return None
    retired = _read_rec(repo_root, rid, retired=True) or {}
    cause = retired.get("retired_cause") or {}
    if (not isinstance(cause, dict) or cause.get("reason") != "workflow-refused"
            or any(retired.get(k) != record.get(k) for k in _RECEIPT_KEYS + _RETIRED_IDENTITY_KEYS if k != _PRIOR)
            or any(_present(repo_root, rid, **kind) for kind in ({}, {"claimed": True}, {"spent": True}, {"halted": True}))):
        return None
    token = (_read_rec(repo_root, rid, escrow=True) or {}).get("token")
    if (isinstance(token, str) and TOKEN_RE.fullmatch(token)
            and _matches(record, rid, token, record.get("script_path"), repo_root)):
        return record, token
    return None


def sweep_expired_escrows(repo_root: Path, now: Optional[float] = None) -> int:
    """Unlink escrow files older than `TTL_SECONDS` (a run that died without consume/discard);
    return the count. Age is the escrow's own `minted_at`, else file mtime. Never raises. Sweeps the
    settings-home dir only: a legacy escrow ages out with its record and is never listed."""
    home = engine_record_dir(repo_root)
    if home is None:
        return 0
    cutoff = (time.time() if now is None else now) - TTL_SECONDS
    removed = 0
    try:
        paths = list((home / _DIR / _ESCROW).glob("*.json"))
    except OSError:
        return 0
    kept = kept_runs.open_pass(repo_root, "run_token.escrows")
    for path in paths:
        if kept.holds(path):
            continue
        try:
            item = _read(path) or {}
            if (path.name.startswith("workflow-retry-") and not is_unreadable(item)
                    and item.get("ask_sha256") and item.get("session_id")
                    and path.stem == _retry_key(item["session_id"], item["ask_sha256"])):
                if _retry_expired(item, time.time() if now is None else now):
                    rid = item.get("run_id")
                    if is_ask_run_id(rid) and not _present(repo_root, rid):
                        token = (_read_rec(repo_root, rid, escrow=True) or {}).get("token")
                        if isinstance(token, str) and TOKEN_RE.fullmatch(token) and _digest(token) == item.get("sha256"):
                            _unlink_both(repo_root, rid, escrow=True)
                    path.unlink()
                    removed += 1
                continue
            minted = item.get("minted_at")
            stamp = minted if isinstance(minted, (int, float)) else path.stat().st_mtime
            if stamp < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def sweep_expired_receipts(repo_root: Path, now: Optional[float] = None) -> int:
    """Unlink `spent/`, `halted/` and `retired/` receipts whose mtime is older than `RETENTION_SECONDS`;
    return the count. Age is the file mtime, the settle time: `minted_at` alone would sweep a run that
    settles long after minting on arrival. Also unlinks live records whose mtime is older than `TTL_SECONDS`
    (expired, admitting nothing) and drops the pointers of what it removes. Never touches claimed records,
    escrow or the live-run index. Never raises; one listing per subdir, no spawn."""
    home = engine_record_dir(repo_root)
    if home is None:
        return 0
    stamp = time.time() if now is None else now
    removed = 0
    kept = kept_runs.open_pass(repo_root, "run_token.receipts")
    for sub, limit, state in ((_SPENT, RETENTION_SECONDS, "spent"), (_HALTED, RETENTION_SECONDS, None),
                              (_RETIRED, RETENTION_SECONDS, None), (None, TTL_SECONDS, "live")):
        cutoff = stamp - limit
        aged: list[tuple[str, str]] = []
        try:
            with os.scandir(home / _DIR / sub if sub else home / _DIR) as entries:
                for e in entries:
                    try:
                        if e.name.endswith(".json") and e.is_file() and e.stat().st_mtime < cutoff:
                            aged.append((e.path, e.name[:-5]))
                    except OSError:
                        continue
        except OSError:
            continue
        for path, run_id in aged:
            if kept.holds(path):
                continue
            try:
                os.unlink(path)
                removed += 1
            except OSError:
                continue
            if state is not None:
                _ptr_drop(repo_root, run_id, state)
    return removed


def _canonical_script(repo_root: Optional[Path], script: str) -> str:
    """`script` as one real absolute path: a relative one is read from the checkout `repo_root` (a
    worktree root or its `.git`) and symlinks and case are resolved, so two spellings of one file agree."""
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    if repo_root is not None and base.name == ".git":
        base = base.parent
    return os.path.normcase(os.path.realpath(os.path.join(str(base), script)))


def _engine_spellings(repo_root: Optional[Path], run_id: object) -> frozenset:
    """Canonical paths of the two scripts the engine runs `run_id` under: `scratch/warp/<run>.workflow.mjs`
    and the record dir's `resume-script.workflow.mjs`. Empty for an unsafe or missing run id."""
    if repo_root is None or not isinstance(run_id, str) or not run_id:
        return frozenset()
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
        from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE

        base = Path(repo_root)
        base = base.parent if base.name == ".git" else base
        resume = record_dir(base, run_id) / RESUME_SCRIPT_FILE
        return frozenset(
            _canonical_script(repo_root, str(p))
            for p in (base / RUN_DIR_ROOT / f"{run_id}.workflow.mjs", resume)
        )
    except (OSError, ValueError):
        return frozenset()


def _same_script(repo_root: Optional[Path], recorded: str, script_path: object, run_id: object = None) -> bool:
    """True when `script_path` names the script the record was minted for: the identical string, a
    spelling that resolves to the same file, or (given `run_id`) the other of that run's two engine
    spellings. A different file, or another run's script, never matches."""
    if not isinstance(script_path, str):
        return False
    if script_path == recorded:
        return True
    want = _canonical_script(repo_root, script_path)
    have = _canonical_script(repo_root, recorded)
    if want == have:
        return True
    spellings = _engine_spellings(repo_root, run_id)
    return want in spellings and have in spellings


def _matches(
    record: Optional[dict],
    run_id: object,
    token: object,
    script_path: object,
    repo_root: Optional[Path] = None,
    *,
    any_age: bool = False,
    engine_spellings: bool = False,
) -> bool:
    """`any_age` skips the `TTL_SECONDS` test; only `halt_own_token` passes it. `engine_spellings`
    also accepts the run's other engine script (scratch script vs resume script); only `halt_own_token` passes it."""
    if record is None or record.get("run_id") != run_id or not (any_age or _fresh(record)):
        return False
    want = _digest(str(token))
    for digest, bound in _prior_entries(record, include_own=True):
        if hmac.compare_digest(digest, want) and _same_script(
            repo_root, bound, script_path, run_id if engine_spellings else None
        ):
            return True
    return False


def _well_formed(run_id: object, token: object, script_path: object) -> bool:
    return (
        isinstance(run_id, str) and isinstance(token, str) and bool(TOKEN_RE.match(token))
        and isinstance(script_path, str) and bool(script_path)
    )


def admits(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: True while the run's live record is fresh, `token` and `script_path` match
    it, and the record was not minted before a `halted` marker (a halted launcher is dead to every
    admit; a refire's newer mint admits). Claims nothing, so a guard that admits a command whose op
    then fails to parse strands no record; two racing invocations can both pass here and `redeem` refuses the loser.
    An admit is real run activity: it also throttle-stamps the run's `last_activity_at`
    (`ask_contract.touch_run_activity_deferred`, off the caller's path); that heartbeat never fails the admit."""
    if not _well_formed(run_id, token, script_path):
        return False
    record = _read_rec(repo_root, run_id)
    admitted = _matches(record, run_id, token, script_path, repo_root) and not _predates_halt(
        repo_root, record, (_halted_status(),),
    )
    if admitted:
        _heartbeat(repo_root, run_id)
    return admitted


def claim_admits(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: `admits` under the script `redeem_claim` will bind, so a host check ahead of the claim
    refuses nothing the claim accepts. Still the run's own fresh, unhalted record and its own token."""
    return admits(repo_root, run_id, token, _bound_script(repo_root, run_id, token, script_path))


def _heartbeat(repo_root: Path, run_id: str) -> None:
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import touch_run_activity_deferred
        from coordinator_core.session import record_homes

        touch_run_activity_deferred(Path(record_homes.home_dir(str(repo_root), "warp")) / run_id)
    except Exception:  # noqa: BLE001 -- a heartbeat must never fail an admit
        pass


def halt_admits(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: True when `token` and `script_path` match the run's live, claimed or retired
    record and it is inside `TTL_SECONDS`. For a halted run's record-only commit, which spends
    nothing; a product commit still needs `admits`. Claims nothing."""
    if not _well_formed(run_id, token, script_path):
        return False
    return any(
        _matches(_read_rec(repo_root, run_id, **kind), run_id, token, script_path, repo_root)
        for kind in ({}, {"claimed": True}, {"retired": True})
    )


def halt_own_token(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: True when `token` is one this run minted, in any terminal state and at any age.

    The halt-commit token gate (`land_run_halt.land`, `halted_record_commit`). A run's
    own token is admitted from its live, claimed, retired, spent or halted-landing record (each past
    `TTL_SECONDS` too) or its escrow; another
    run's token, a forged one, or a script other than the recorded one never matches. Spends and
    claims nothing, and `admits` (the product-commit gate) is untouched.

    Trap: an escrow holds no script, so it admits only when the run has no record at all (a
    record that exists is decisive, else the escrow would bypass the script binding); that
    escrow-only run is matched on the plaintext token alone; the token is a 128-bit secret only that run holds."""
    if not _well_formed(run_id, token, script_path):
        return False
    recorded = False
    for kind in ({}, {"claimed": True}, {"retired": True}, {"spent": True}, {"halted": True}):
        record = _read_rec(repo_root, run_id, **kind)
        recorded = recorded or record is not None
        if _matches(record, run_id, token, script_path, repo_root, any_age=True, engine_spellings=True):
            return True
    if recorded:
        return False
    held = _read_rec(repo_root, run_id, escrow=True)
    plain = held.get("token") if held else None
    return isinstance(plain, str) and hmac.compare_digest(plain, str(token))


def refire_own_token(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: True when `token` is one this run minted and `script_path` names the script its newest
    refire launched (`halt_resume_record.latest_launcher`), though the record was minted for the run's own
    `scratch/warp/<run>.workflow.mjs`. A refire's commit prompt names the launched resume script; `halt_own_token`
    binds the recorded one and refuses it.

    Trap: only the token's digest on this run's own record (any state, any age) and the run's own
    newest launcher script open this; another run's token, a forged one, or any other script never match.
    Spends and claims nothing."""
    if not _well_formed(run_id, token, script_path):
        return False
    try:
        from coordinator_core.ops.dispatch_emit import halt_resume_record
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        launcher = halt_resume_record.latest_launcher(record_dir(Path(repo_root), str(run_id)))
    except (OSError, ValueError):
        return False
    if launcher is None or not _same_script(repo_root, launcher["script_path"], script_path):
        return False
    for kind in ({}, {"claimed": True}, {"retired": True}, {"spent": True}, {"halted": True}):
        record = _read_rec(repo_root, run_id, **kind)
        recorded = record.get("script_path") if record else None
        if isinstance(recorded, str) and _matches(record, run_id, token, recorded, repo_root, any_age=True):
            return True
    return False


def _bound_script(repo_root: Path, run_id: object, token: object, script_path: object) -> object:
    """The script the run's record was minted for when `script_path` is its newest refire launcher script
    and `token` is the run's own (`refire_own_token`), else `script_path` unchanged. The op's claim,
    release and pending checks bind the recorded script; a refire's commit names the launched one. The
    run's other engine spelling (scratch script vs resume script) binds the recorded one too.

    Trap: a carried token matches under its own script, not the re-mint's; rebinding it would refuse a
    claim `admits` had passed, so a match as presented is returned unchanged."""
    if not _well_formed(run_id, token, script_path):
        return script_path
    if _matches(_read_rec(repo_root, run_id), run_id, token, script_path, repo_root):
        return script_path
    for kind in ({}, {"claimed": True}):
        record = _read_rec(repo_root, run_id, **kind)
        recorded = record.get("script_path") if record else None
        if isinstance(recorded, str) and recorded and not _same_script(repo_root, recorded, script_path):
            if _same_script(repo_root, recorded, script_path, run_id) or refire_own_token(
                repo_root, run_id, token, script_path
            ):
                return recorded
    return script_path


@_patient()
def readmit_reviewed(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Restore the run's retired receipt to a live record so `redeem` can claim it. True only for
    the caller that created the live record.

    Requires no live, claimed or spent record for the run (any token) and a retired receipt that
    `_matches`, so at most one commit lands per token. The caller decides the review is recorded.
    Trap: the receipt keeps only `_RECEIPT_KEYS`, so the record has no session_id, sizing_rel or
    kind and `session_holds_run` never matches it; the redeem that follows claims it at once.
    Removes nothing."""
    if not _well_formed(run_id, token, script_path):
        return False
    live = _record_path(repo_root, run_id)
    if live is None or any(_present(repo_root, run_id, **k) for k in ({}, {"claimed": True}, {"spent": True})):
        return False
    receipt = _read_rec(repo_root, run_id, retired=True)
    if not _matches(receipt, run_id, token, script_path, repo_root):
        return False
    record = {k: receipt.get(k) for k in _RECEIPT_KEYS if receipt.get(k) is not None}
    record["readmitted_at"] = time.time()
    _ptr_put(repo_root, run_id, "live", record)
    try:
        live.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(live, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        _ptr_drop_if_absent(repo_root, run_id, "live", live)
        return False
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(record, fh, sort_keys=True)
    _index("index_mint", repo_root, run_id, record["minted_at"])
    return True


def redeem(
    repo_root: Path, run_id: object, token: object, script_path: object, *, budget_secs: Optional[float] = None
) -> bool:
    """The op's atomic claim: True for exactly one caller whose `token` and `script_path` match
    the live record. The claim is an exclusive create of the claimed record (a rename of one
    source can succeed for several racing callers on Windows). The claimed record stays until
    `consume` (the commit landed) or `release` (it did not). `budget_secs` stamps the claim's
    `deadline`; see `redeem_claim`."""
    return redeem_claim(repo_root, run_id, token, script_path, budget_secs=budget_secs) is not None


@_patient()
def redeem_claim(
    repo_root: Path, run_id: object, token: object, script_path: object, *, budget_secs: Optional[float] = None, report_denial: bool = False
) -> Optional[dict]:
    """`redeem`, returning the winning claim's identity `{claimed_at, pid, thread}` plus its `deadline`
    when stamped (None when this call did not win); pass it to `holds_claim` to learn whether a later
    caller adopted the claim. A positive `budget_secs` records `deadline` = claimed_at + budget_secs:
    past it the claim is adoptable by a later call even while its holder lives. Raises `TokenUnreadable`, nothing
    claimed, when a record it must judge stalls."""
    if not _well_formed(run_id, token, script_path):
        return None
    script_path = _bound_script(repo_root, run_id, token, script_path)
    live = _record_path(repo_root, run_id)
    claimed = _record_path(repo_root, run_id, claimed=True)
    if live is None or claimed is None:
        return None
    record = _read_rec(repo_root, run_id)
    if not _matches(record, run_id, token, script_path, repo_root):
        held = _read_rec(repo_root, run_id, claimed=True)
        if held is None:
            return None
        identity, aside = _adopt_expired_claim(claimed, held, run_id, token, script_path, budget_secs, repo_root)
        if aside is not None:
            aside.unlink(missing_ok=True)
        return identity
    _ptr_put(repo_root, str(run_id), "claimed", record)
    try:
        claimed.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(claimed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except PermissionError:
        _ptr_drop_if_absent(repo_root, str(run_id), "claimed", claimed)
        if report_denial:
            raise
        return None
    except OSError:
        _ptr_drop_if_absent(repo_root, str(run_id), "claimed", claimed)
        return None
    identity = _write_claim(fd, record, budget_secs)
    for _ in range(50):
        try:
            live.unlink(missing_ok=True)
            break
        except PermissionError:  # a racing reader holds the live record open (Windows)
            time.sleep(0.005)
    _ptr_drop(repo_root, str(run_id), "live")
    _drop_legacy(repo_root, run_id)
    _drop_staged_twins(repo_root, run_id)
    return identity


def holds_claim(repo_root: Path, run_id: object, token: object, script_path: object, identity: object) -> bool:
    """Read-only: True while the claimed record matches `token` and `script_path` and still carries
    `identity` (from `redeem_claim`); an adopter's re-created claim carries its own, and `consume` or
    `release` removes it. Never raises."""
    if not isinstance(identity, dict) or not _well_formed(run_id, token, script_path):
        return False
    try:
        with _patient():
            script_path = _bound_script(repo_root, run_id, token, script_path)
            record = _read_rec(repo_root, run_id, claimed=True)
    except TokenUnreadable:
        return False
    return _matches(record, run_id, token, script_path, repo_root) and all(
        record.get(k) == identity.get(k) for k in _IDENTITY_KEYS
    )


_IDENTITY_KEYS = ("claimed_at", "pid", "thread")


def _write_claim(fd: int, record: dict, budget_secs: Optional[float] = None) -> dict:
    identity: dict = {"claimed_at": time.time(), "pid": os.getpid(), "thread": threading.get_ident()}
    if isinstance(budget_secs, (int, float)) and budget_secs > 0:
        identity["deadline"] = identity["claimed_at"] + budget_secs
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({**record, **identity}, fh, sort_keys=True)
    return identity


_ROUTE_ENV = "COORDINATOR_EXECUTION_ROUTE"
_WARM_SERVER_ROUTE = "warm_server"


def _own_launcher_pid() -> Optional[int]:
    """This process's pid as a run's launcher, or None inside the warm server or one of its pool workers.

    Trap: a warm process outlives every run it serves, so recording its pid made `_holder_alive` hold the
    run forever and every resume refused `RunInFlight` (bug 2026-12-10-minted-run-launcher-is-warm-pool-worker).
    """
    import multiprocessing

    from coordinator_core.session.core import in_warm_served_request

    if in_warm_served_request() or multiprocessing.parent_process() is not None:
        return None
    return os.getpid()


def _holder_alive(pid: object) -> bool:
    """False only for a pid that is provably gone; any doubt reads as alive."""
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        from coordinator_core.session.core import pid_alive

        return bool(pid_alive(pid))
    except Exception:  # noqa: BLE001 -- liveness is advisory; age still expires the claim
        return True


def _claim_expirable(record: dict, path: Path) -> bool:
    """True when the claim's holder is provably dead: its pid gone, or, in this process, its thread
    exited; or when the claim is past its recorded `deadline` (the op budget), since a warm op past
    its budget is abandoned, not stopped, and its late settle is a no-op (`holds_claim`). Age alone
    never expires a claim whose holder is recorded without a `deadline`. A legacy claim without `pid`
    ages by `claimed_at` or the file mtime. An `UNREADABLE` one names no holder and holds until its mint time ages out."""
    if is_unreadable(record):
        return not _fresh(record)
    deadline = record.get("deadline")
    if isinstance(deadline, (int, float)) and time.time() > deadline:
        return True
    pid = record.get("pid")
    if isinstance(pid, int) and pid > 0:
        if pid == os.getpid():
            thread = record.get("thread")
            if not isinstance(thread, int) or thread in {t.ident for t in threading.enumerate()}:
                return False
            made = record.get("claimed_at")
            return not isinstance(made, (int, float)) or time.time() - made > THREAD_EXIT_GRACE_SECONDS
        return not _holder_alive(pid)
    stamp = record.get("claimed_at")
    if not isinstance(stamp, (int, float)):
        try:
            stamp = path.stat().st_mtime
        except OSError:
            return False
    return time.time() - stamp > CLAIM_MAX_AGE_SECONDS


def landing_held(repo_root: Path, run_id: str) -> bool:
    """True while the run has a claimed record whose holder is not provably gone (`_claim_expirable`
    without the record's `deadline`: a landing past its op budget is late, not finished). False when
    the record is absent or unreadable. Never raises."""
    try:
        record = _read_rec(repo_root, run_id, claimed=True)
        path = _record_path(repo_root, run_id, claimed=True)
        if record is None or path is None:
            return False
        return not _claim_expirable({k: v for k, v in record.items() if k != "deadline"}, path)
    except Exception:  # noqa: BLE001 -- unknown reads as not held
        return False


def _adopt_expired_claim(
    claimed: Path,
    record: dict,
    run_id: object,
    token: object,
    script_path: object,
    budget_secs: Optional[float] = None,
    repo_root: Optional[Path] = None,
) -> tuple[Optional[dict], Optional[Path]]:
    """Take over a matching, expirable claim: the rename out of `claimed` has exactly one winner,
    who re-creates the claim under its own pid, time and `budget_secs` deadline. Returns (the new
    claim identity or None, the renamed-aside file the caller unlinks)."""
    if not _matches(record, run_id, token, script_path, repo_root) or not _claim_expirable(record, claimed):
        return None, None
    aside = claimed.with_name(f"{claimed.name}.adopt.{os.getpid()}")
    try:
        os.replace(claimed, aside)
    except OSError:
        return None, None
    _ptr_put(repo_root, str(run_id), "claimed", record)
    try:
        fd = os.open(claimed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        _ptr_drop_if_absent(repo_root, str(run_id), "claimed", claimed)
        return None, aside
    unclaimed = {k: v for k, v in record.items() if k not in (*_IDENTITY_KEYS, "deadline")}
    identity = _write_claim(fd, unclaimed, budget_secs)
    return identity, aside


def _drop_staged_twins(repo_root: Path, run_id: object) -> None:
    """A won claim drops the run's staged twins (they carry the plaintext token): the one seam for every
    redeeming caller. Never fails the redeem; an in-process unlink, no spawn."""
    from coordinator_core.ops.dispatch_emit import launcher_staged_twin

    try:
        launcher_staged_twin.remove_twins(repo_root, run_id)
    except Exception:  # noqa: BLE001 -- cleanup must not fail the claim
        pass


def release(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Return the record this invocation claimed to live after a commit that landed nothing.
    True when restored; False when the claim is gone (`consume`d, re-minted) or a live record
    already exists, so a release never revives a spent token or overwrites a fresh mint."""
    if not _well_formed(run_id, token, script_path):
        return False
    live = _record_path(repo_root, run_id)
    claimed = _record_path(repo_root, run_id, claimed=True)
    if live is None or claimed is None:
        return False
    try:
        with _patient():
            script_path = _bound_script(repo_root, run_id, token, script_path)
            held = _read_rec(repo_root, run_id, claimed=True)
    except TokenUnreadable:
        return False
    if not _matches(held, run_id, token, script_path, repo_root) or live.exists():
        return False
    _ptr_put(repo_root, run_id, "live", held)
    try:
        os.replace(claimed, live)
    except OSError:
        _ptr_drop_if_absent(repo_root, run_id, "live", live)
        return False
    _ptr_drop(repo_root, run_id, "claimed")
    return True


def release_own_ended_claim(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """`release` for a matching claim recorded by this very process and thread: a thread runs one call
    at a time, so a new call there finds the claiming call over (its settle never ran). False for a
    claim any other thread or process holds, however live, and for no matching claim."""
    if not _well_formed(run_id, token, script_path):
        return False
    record = _read_rec(repo_root, run_id, claimed=True)
    if (
        not _matches(record, run_id, token, script_path, repo_root)
        or record.get("pid") != os.getpid()
        or record.get("thread") != threading.get_ident()
    ):
        return False
    return release(repo_root, run_id, token, script_path)


def is_live(repo_root: Path, run_id: str) -> bool:
    """True while the run's record is unclaimed and inside its TTL."""
    record = _read_rec(repo_root, run_id)
    return record is not None and _fresh(record)


def _listed(repo_root: Path, *, claimed: bool) -> list[dict]:
    """Records in the settings-home dir (`claimed/` or the live dir), then those only the legacy
    dir holds (bounded listing; sunset per `_read_legacy`). A run id in both reads from the new root.
    Inside `listing_snapshot` one listing per (root, claimed) is replayed."""
    snapshot = _LISTING_SNAPSHOT.get()
    if snapshot is None:
        return _list_records(repo_root, claimed=claimed)
    key = (str(repo_root), claimed)
    if key not in snapshot:
        snapshot[key] = _list_records(repo_root, claimed=claimed)
    return [dict(r) for r in snapshot[key]]


def _list_records(repo_root: Path, *, claimed: bool, strict: bool = False) -> list[dict]:
    """The new root's records sorted by file name, then those only the legacy home holds. Non-strict reads the
    pointer file and each record by its exact path (no directory listing after the root's first read); `strict`
    lists both directories and raises on an incomplete scan."""
    home = _record_home(repo_root)
    if home is None:
        return []
    if not strict:
        return _pointed_records(repo_root, home, claimed, None)
    sub = (_CLAIMED,) if claimed else ()
    new_dir = (home / _DIR).joinpath(*sub)
    listed = _cached_records(new_dir, strict=True)
    records = [r for _stem, r in listed]
    seen = {stem for stem, _r in listed}
    common = legacy_record_dir(repo_root)
    if common is not None:
        legacy_dir = (common / _DIR).joinpath(*sub)
        for path in _bounded_glob(legacy_dir, LEGACY_READ_DEADLINE_MS, strict=True):
            if path.stem not in seen:
                legacy = _read_legacy(repo_root, path.stem, claimed=claimed)
                if legacy is not None:
                    records.append(legacy)
                else:
                    raise OSError(f"cannot read legacy token record {path}")
    return records


def _record_names(directory: Path) -> set:
    """Stems of `directory`'s `*.json` files, by name alone; empty when it cannot be listed."""
    try:
        return {name[:-5] for name in os.listdir(directory) if name.endswith(".json")}
    except OSError:
        return set()


def _pointer_lister(root: Path) -> list[tuple]:
    """Every live, claimed and spent record on disk the pointer file does not name yet, as `(state, run_id, fields)`:
    the one listing a root's pointer file is rebuilt from. A named record is not opened. Legacy-home records are
    included (those the new root lacks are noted in `_LEGACY_ONLY`, and expired unclaimed legacy files are reaped)."""
    home = _record_home(root)
    if home is None:
        return []
    known = run_pointers.pointed(root)
    out: list[tuple] = []
    for state, sub in (("live", ()), ("claimed", (_CLAIMED,)), ("spent", (_SPENT,))):
        claimed = state == "claimed"
        directory = (home / _DIR).joinpath(*sub)
        seen = _record_names(directory)
        unnamed = {str(directory / f"{stem}.json"): stem for stem in sorted(seen) if (state, stem) not in known}
        fetched = _read_batch(list(unnamed)) if unnamed else {}
        for key, stem in unnamed.items():
            if key in fetched:
                out.append((state, stem, _ptr_fields(fetched[key])))
            else:
                seen.discard(stem)
        common = legacy_record_dir(root) if state != "spent" else None
        if common is None:
            continue
        for path in _bounded_glob((common / _DIR).joinpath(*sub), LEGACY_READ_DEADLINE_MS, reap=state == "live"):
            if path.stem in seen:
                continue
            legacy = _read_legacy(root, path.stem, claimed=claimed)
            if legacy is not None:
                _LEGACY_ONLY.add((str(root), claimed, path.stem))
                out.append((state, path.stem, _ptr_fields(legacy)))
    return out


def _pointed_records(repo_root: Path, home: Path, claimed: bool, session_id: Optional[str]) -> list[dict]:
    """The records the pointer file names in the live (or claimed) state, each read by its exact path and
    skipped when absent: new-root records in file-name order, then legacy-only ones. `session_id` keeps the
    pointers naming that session."""
    pointers = run_pointers.held(repo_root, ("claimed",) if claimed else ("live",), lister=_pointer_lister)
    new: list[dict] = []
    legacy: list[dict] = []
    run_ids = [
        p["run_id"] for p in sorted(pointers, key=lambda p: f"{p['run_id']}.json")
        if session_id is None or p.get("session_id") == session_id
    ]
    records = _read_cached_many([_record_path(repo_root, r, claimed=claimed, home=home) for r in run_ids])
    for run_id, record in zip(run_ids, records):
        if record is not None:
            new.append(record)
        elif (str(repo_root), claimed, run_id) in _LEGACY_ONLY:
            held = _read_legacy(repo_root, run_id, claimed=claimed)
            if held is not None:
                legacy.append(held)
    return new + legacy


_LISTING_SNAPSHOT: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("run_token_listing_snapshot", default=None)


class listing_snapshot:
    """Within this block `live_records` lists the token dirs once per root and replays that listing.
    Trap: a token minted, claimed or expired inside the block is not seen by it; wrap one read, never a write."""

    __slots__ = ("_cache", "_token")

    def __init__(self, cache: Optional[dict] = None) -> None:
        self._cache = cache

    def __enter__(self) -> None:
        outer = _LISTING_SNAPSHOT.get()
        self._token = _LISTING_SNAPSHOT.set(self._cache if self._cache is not None else ({} if outer is None else outer))

    def __exit__(self, *exc_info: object) -> None:
        _LISTING_SNAPSHOT.reset(self._token)


def live_record(repo_root: Path, run_id: str) -> Optional[dict]:
    """Read the exact unclaimed token while fresh, without listing either token directory."""
    record = read_cached(_record_path(repo_root, run_id)) or _read_rec(repo_root, run_id)
    if record is not None and record.get("run_id") == run_id and _fresh(record):
        return record
    return None


def live_records(repo_root: Path) -> Iterator[dict]:
    """Every unclaimed, unexpired record, new root first then legacy-only ones."""
    for record in _listed(repo_root, claimed=False):
        if isinstance(record.get("run_id"), str) and _fresh(record):
            yield record


def session_records(repo_root: Path, session_id: str) -> list[dict]:
    """The rows of `live_records(repo_root)` whose record names `session_id`, in the same order.

    Taken from the pointers naming `session_id`, each record read by its exact path: no directory is listed
    after the root's first read, and a mint between two calls costs none. Freshness is read at call time.
    Inside a `listing_snapshot` the snapshot's listing is filtered instead."""
    if _LISTING_SNAPSHOT.get() is not None:
        return [r for r in live_records(repo_root) if r.get("session_id") == session_id]
    home = _record_home(repo_root)
    if home is None:
        return []
    return [
        r for r in _pointed_records(repo_root, home, False, session_id)
        if r.get("session_id") == session_id and isinstance(r.get("run_id"), str) and _fresh(r)
    ]


def _halted_status() -> str:
    from coordinator_core.ops.dispatch_emit import halted_run

    return halted_run.STATUS_HALTED


def _predates_halt(repo_root: Path, record: dict, statuses: Optional[tuple] = None) -> bool:
    """True when `record` is the token its run minted before the run's ended marker (`halted`,
    `superseded`, `landed` or `closed`) was written: the run stopped, so the token holds nothing and no
    driver is left behind it. A refire's re-mint is newer than the marker and holds. Only the listing hides it: `halt_own_token`, `escrowed` and `readmit_reviewed` read the
    record directly, so the refire still reclaims. Unknown (no marker, unreadable) is not halted.
    `statuses` narrows the markers that count (default: all four)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        directory = record_dir(Path(repo_root), record["run_id"])
        marker = halted_run.read_strict(directory)
        counted = statuses or (
            halted_run.STATUS_HALTED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED,
        )
        if not marker or marker.get("status") not in counted:
            return False
        minted = record.get("minted_at")
        return isinstance(minted, (int, float)) and (directory / halted_run.HALTED_FILE).stat().st_mtime >= minted
    except Exception:  # noqa: BLE001 -- unknown: the token holds
        return False


def held_records(repo_root: Path, *, strict: bool = False) -> list[dict]:
    """Every record a run still holds: each fresh unclaimed one (`live_records`) plus every
    claimed one (a run mid terminal-commit). Read from the pointer file: no listing after the root's first read; no spawn. A claimed
    record is not freshness-checked here. An unclaimed record its run minted before halting
    (`_predates_halt`) is not listed: a halted run holds nothing.
    `strict=True` bypasses snapshots and raises OSError on an incomplete scan."""
    if strict:
        live = _list_records(repo_root, claimed=False, strict=True)
        claimed = _list_records(repo_root, claimed=True, strict=True)
        for record in live + claimed:
            if not isinstance(record.get("run_id"), str) or not isinstance(record.get("minted_at"), (int, float)):
                raise OSError("invalid token record")
        return [r for r in live if _fresh(r) and not _predates_halt(repo_root, r)] + claimed
    records = [r for r in live_records(repo_root) if not _predates_halt(repo_root, r)]
    records.extend(
        r for r in _listed(repo_root, claimed=True) if isinstance(r.get("run_id"), str) and (not is_unreadable(r) or _fresh(r))
    )
    return records


def held_run_ids(repo_root: Path) -> list[str]:
    """Run ids with a live or claimed pointer, sorted; reads no token record. A superset of the run ids
    `held_records` returns: freshness and halt filters need the record."""
    if _record_home(repo_root) is None:
        return []
    return sorted({p["run_id"] for p in run_pointers.held(repo_root, ("live", "claimed"), lister=_pointer_lister)})


def held_records_for(
    repo_root: Path,
    *,
    ask_sha256: Optional[str] = None,
    sizing_rel: Optional[str] = None,
    run_ids: Optional[frozenset] = None,
) -> list[dict]:
    """The rows of `held_records(repo_root)` whose pointer carries `ask_sha256` and, when given, the same normalized
    `sizing_rel`, and whose run id is in `run_ids` when given; each is read by its exact path, so a caller reads the
    records of its key and no others. Same freshness and halt filters, same order (live, then claimed)."""
    home = _record_home(repo_root)
    if home is None:
        return []
    want = normalize_sizing_rel(repo_root, sizing_rel) if sizing_rel else None
    out: list[dict] = []
    for state in ("live", "claimed"):
        claimed = state == "claimed"
        for pointer in sorted(run_pointers.held(repo_root, (state,), lister=_pointer_lister), key=lambda p: f"{p['run_id']}.json"):
            if run_ids is not None and pointer["run_id"] not in run_ids:
                continue
            if ask_sha256 is not None and pointer.get("ask_sha256") != ask_sha256:
                continue
            if want is not None and not (
                isinstance(pointer.get("sizing_rel"), str) and normalize_sizing_rel(repo_root, pointer["sizing_rel"]) == want
            ):
                continue
            run_id = pointer["run_id"]
            record = read_cached(_record_path(repo_root, run_id, claimed=claimed, home=home))
            if record is None and (str(repo_root), claimed, run_id) in _LEGACY_ONLY:
                record = _read_legacy(repo_root, run_id, claimed=claimed)
            if record is None or not isinstance(record.get("run_id"), str):
                continue
            if not claimed and not (_fresh(record) and not _predates_halt(repo_root, record)):
                continue
            if is_unreadable(record) and not _fresh(record):
                continue
            out.append(record)
    return out


def spent_receipt(repo_root: Path, run_id: object, token: object, script_path: object) -> Optional[dict]:
    """Read-only: the `landed` dict (sha, rows, paths) that `consume(landed=...)` recorded for this
    run, when `token` and `script_path` match the receipt and it is inside its TTL; else None
    (wrong token or script, expired, re-minted since, never landed). Claims nothing, lists nothing."""
    if not _well_formed(run_id, token, script_path):
        return None
    receipt = _read_rec(repo_root, run_id, spent=True)
    if not _matches(receipt, run_id, token, script_path, repo_root):
        return None
    landed = receipt.get("landed")
    return landed if isinstance(landed, dict) else None


def claim_pending(repo_root: Path, run_id: object, token: object, script_path: object) -> bool:
    """Read-only: True while a `redeem`ed claim for this `token` and `script_path` is neither
    consumed nor released and its holder is live and in budget, i.e. a terminal commit is running.
    An expirable claim (`_claim_expirable`) is not pending: `redeem` adopts it. Claims nothing."""
    if not _well_formed(run_id, token, script_path):
        return False
    script_path = _bound_script(repo_root, run_id, token, script_path)
    path = _record_path(repo_root, run_id, claimed=True)
    record = _read_rec(repo_root, run_id, claimed=True)
    if is_unreadable(record):
        return _fresh(record)
    return _matches(record, run_id, token, script_path, repo_root) and not _claim_expirable(record, path)


HALT_WRITE_DEADLINE_MS = 150.0


class HaltWriteIndeterminate(Exception):
    """The halt-landing receipt write outlived `HALT_WRITE_DEADLINE_MS`."""

    def __init__(self, path: str, landed: dict, started: bool = True) -> None:
        super().__init__(path)
        self.path = path
        self.landed = landed
        self.started = started


def note_halt_landing(
    repo_root: Path, run_id: object, token: object, script_path: object, landed: dict, *, raise_on_stall: bool = False
) -> None:
    """Record the landed halted-run record commit (`landed`: sha, paths, halted kind) beside the
    token without spending it: the live record stays, so the resumed run's product commit can
    still redeem. Writes nothing when the token no longer matches the live record. The halt frees the stages
    parked behind the run (`_wake_stage_waiters`). A write past
    `HALT_WRITE_DEADLINE_MS` raises `HaltWriteIndeterminate` when `raise_on_stall`, else is left running."""
    if not _well_formed(run_id, token, script_path):
        return
    record = _read_rec(repo_root, run_id)
    target = _record_path(repo_root, run_id, halted=True)
    if not _matches(record, run_id, token, script_path, repo_root) or target is None:
        return
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    receipt = {k: record.get(k) for k in _RECEIPT_KEYS if record.get(k) is not None}
    receipt["landed"] = landed
    admitted = halt_resume_record.write_admitted(target)
    try:
        stalled = halt_resume_record.bounded_write(
            target, json.dumps(receipt, sort_keys=True).encode("utf-8"), HALT_WRITE_DEADLINE_MS, preserve_mode=False
        )
    except OSError:  # the commit already landed; a missing receipt only costs the repeat-call answer
        stalled = None
    _wake_stage_waiters(repo_root, str(run_id))
    if stalled is halt_resume_record.STALLED and raise_on_stall:
        raise HaltWriteIndeterminate(str(target), landed, started=admitted)


def halt_landing(repo_root: Path, run_id: object, token: object, script_path: object) -> Optional[dict]:
    """Read-only: the `landed` dict `note_halt_landing` recorded, under the same match and TTL
    rule as `spent_receipt`; else None."""
    if not _well_formed(run_id, token, script_path):
        return None
    receipt = _read_rec(repo_root, run_id, halted=True)
    if not _matches(receipt, run_id, token, script_path, repo_root):
        return None
    landed = receipt.get("landed")
    return landed if isinstance(landed, dict) else None


def _settled_record(repo_root: Path, run_id: str, **kind: bool) -> Optional[dict]:
    """The record as read by a `_patient` read, None when it is absent or stays unreadable: for a caller that writes
    from it and must not write an `UNREADABLE` stand-in."""
    try:
        with _patient():
            return _read_rec(repo_root, run_id, **kind)
    except TokenUnreadable:
        return None


def consume(
    repo_root: Path, run_id: str, *, landed: Optional[dict] = None, retired_cause: Optional[dict] = None,
    refused_workflow: bool = False,
) -> None:
    """Remove the run's live and claimed records (the commit landed, or the run ended); a
    missing record is already consumed, and nothing is left for `release` to restore.

    `landed` (a dict: sha, rows, paths) first writes the spent receipt `spent_receipt` reads, from
    the claimed record (else the live one). No record to copy, no receipt."""
    cause_path = _frame_path(sys._getframe(1))
    claimed = _settled_record(repo_root, run_id, claimed=True)
    record = claimed or _settled_record(repo_root, run_id)
    if landed is None:
        cause = _cause(cause_path, retired_cause)
        if claimed is not None:
            cause["was_claimed"] = True
        _write_retired(repo_root, run_id, record, cause)
    else:
        spent = _record_path(repo_root, run_id, spent=True)
        if record is not None and spent is not None:
            from coordinator_core.atomic_replace import atomic_write_bytes

            receipt = {k: record.get(k) for k in _RECEIPT_KEYS if record.get(k) is not None}
            receipt["landed"] = landed
            _ptr_put(repo_root, run_id, "spent", record)
            try:
                spent.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(spent, json.dumps(receipt, sort_keys=True).encode("utf-8"), preserve_mode=False)
            except OSError:  # the commit already landed; a missing receipt only costs the repeat-call answer
                pass
    keep = (refused_workflow and landed is None and not claimed and record is not None
            and _keep_refused(repo_root, run_id, record))
    for claimed in (False, True):
        _unlink_both(repo_root, run_id, claimed=claimed)
    if not keep:
        _unlink_both(repo_root, run_id, escrow=True)
    _index("index_remove", repo_root, run_id)
    _wake_stage_waiters(repo_root, run_id)


def _wake_stage_waiters(repo_root: Path, ended_run_id: str) -> None:
    """The end of `ended_run_id` (`consume`, `discard`; never `release`, which restores a running
    run) frees every stage parked behind it (`stage_wait.wake_on_end`). Each freed waiter's token is
    retired, so the spool's live-token coalescing cannot swallow its refire, then its
    `engine-ask {sizing, resume_run_id}` refire is spooled for the warm server's own drain; no
    drain, mint or spawn runs inside this call. A never-fired minted waiter keeps its token (see
    `_refire_stage_waiter`). Honors `run.hold`: a waiter whose run has an active or unreadable
    `held.json` spools nothing and keeps its token and wait record (`_refire_stage_waiter` answers `REFIRE_HELD`),
    and the first sweep after the clear refires it once. Never raises: a failure is a logged advisory."""
    import logging

    log = logging.getLogger(__name__)
    try:
        from coordinator_core.ops.dispatch_emit import stage_wait

        waiters = stage_wait.wake_on_end(repo_root, ended_run_id)
    except Exception:  # noqa: BLE001 -- a wake must never fail the blocker's own removal
        log.warning("stage wake after %s ended failed", ended_run_id, exc_info=True)
        return
    _resume_woken(repo_root, waiters, ended_run_id)
    sweep_terminal_waiters(repo_root, terminal_only=True)


def _resume_woken(repo_root: Path, waiters: list, ended_run_id: Optional[str]) -> None:
    import logging

    log = logging.getLogger(__name__)
    for waiter in waiters:
        try:
            sha = None
            if waiter.get("resume_action") == "close_landed":
                landed_run = ended_run_id or next(
                    (b["ref"] for b in waiter.get("typed_blockers") or () if b.get("kind") == "run_landed"), None
                )
                sha = _landed_sha(repo_root, landed_run) if landed_run else None
            _resume_stage_waiter(repo_root, waiter, sha=sha)
        except Exception:  # noqa: BLE001
            log.warning("stage resume of %s after %s ended failed", waiter.get("run_id"), ended_run_id, exc_info=True)


def sweep_terminal_waiters(repo_root: Path, *, terminal_only: bool = False) -> list[dict]:
    """Start and resume every parked stage whose blockers already read terminal-cleared
    (`stage_wait.sweep_terminal`); returns the started waiters. Spool only, like `_wake_stage_waiters`;
    never raises: a failure is a logged advisory and an empty list."""
    import logging

    try:
        from coordinator_core.ops.dispatch_emit import stage_wait

        waiters = stage_wait.sweep_terminal(repo_root, terminal_only=terminal_only)
    except Exception:  # noqa: BLE001 -- a sweep must never fail its caller
        logging.getLogger(__name__).warning("stage-wait terminal sweep failed", exc_info=True)
        return []
    _resume_woken(repo_root, waiters, None)
    return waiters


def _landed_sha(repo_root: Path, run_id: str) -> Optional[str]:
    """The 40-hex sha of the run's landed marker, None when it holds none."""
    from coordinator_core.ops.dispatch_emit import blocker_check

    return blocker_check._run_landed(Path(repo_root), run_id).payload.get("sha")


def _stamp_resume(repo_root: Path, run_id: str, fields: dict) -> None:
    """Merge `fields` into the run's stage-wait record."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    path = stage_wait._path(repo_root, run_id)
    if path is None:
        return
    with stage_wait._lock, stage_wait._record_lock(path):
        record = stage_wait.read(repo_root, run_id)
        if record is not None:
            record.update(fields)
            stage_wait._write_quiet(path, record)


def _resume_close_landed(repo_root: Path, waiter: dict, sha: Optional[str]) -> Optional[bool]:
    """Retire the waiter's token and ship its batons at the blocker's landed-marker `sha` through the
    `dispatch.ship_hand_landed_batons` handler; True when shipped, None when held for the PM (no sha, or the
    handler refused). An escrowed launcher child is left untouched, as `_refire_stage_waiter` does."""
    from coordinator_core.ops.dispatch_emit import run_close_hand_landed

    run_id = waiter["run_id"]
    if escrowed(repo_root, run_id) is not None or escrow_unknown(repo_root, run_id):
        return False
    from coordinator_core.ops.dispatch_emit import stranded_wait

    if not sha:
        stranded_wait.hold_close_landed(repo_root, waiter, sha, "no landed-marker sha")
        return None
    discard(repo_root, run_id)
    try:
        reply = run_close_hand_landed._handler({"run_id": run_id, "sha": sha}, repo_root=Path(repo_root))
    except Exception as exc:  # noqa: BLE001 -- a raising handler is a refusal, never a resume
        reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if reply.get("ok"):
        return True
    stranded_wait.hold_close_landed(repo_root, waiter, sha, str(reply.get("error")))
    return None


def _resume_notify(repo_root: Path, waiter: dict) -> bool:
    """Tell the live Group EM the wait ended; the session's start notice went out when the record started."""
    from coordinator_core.ops.dispatch_emit.halt_split_tree import send_live_gem

    return send_live_gem(Path(repo_root), f"stage wait of {waiter['run_id']} ended: its blockers cleared (resume_action notify)")


def _resume_stage_waiter(repo_root: Path, waiter: dict, sha: Optional[str] = None) -> bool:
    """Run the waiter's recorded `resume_action` (`refire`, `close_landed` at `sha`, `notify`) and stamp the
    record `resumed_by` (`engine`, or `pm` after an attention flag), `session: null`, `action`, `sha`,
    `resumed_at`; True when the action did its work. A refused `close_landed` is held as attention, unstamped.
    A spooled refire has started nothing: it is stamped `woken_at`, with no `resumed_by` or `resumed_at`."""
    spooled = False
    action = waiter.get("resume_action")
    if action == "close_landed":
        done = _resume_close_landed(repo_root, waiter, sha)
    elif action == "notify":
        done = _resume_notify(repo_root, waiter)
    else:
        from coordinator_core.ops.dispatch_emit.auto_resume_gate import OWNER_TEXT

        action = "refire"
        outcome = _refire_stage_waiter(repo_root, waiter)
        if outcome in (REFIRE_OBSTRUCTED, REFIRE_HELD):
            from coordinator_core.ops.dispatch_emit import stage_wait

            stage_wait.reopen_start(repo_root, waiter["run_id"])
            _notify_retryable_refire(repo_root, waiter, outcome)
        elif outcome in OWNER_TEXT:
            _notify_retryable_refire(repo_root, waiter, outcome)
        elif outcome == REFIRE_NO_SIZING:
            _stamp_resume(repo_root, waiter["run_id"], {
                "status": "attention",
                "attention": {"kind": "no_sizing", "ref": waiter["run_id"], "flagged_at": time.time()},
            })
        done = True if outcome in (REFIRE_SPOOLED, REFIRE_ESCROW) else None
        spooled = outcome == REFIRE_SPOOLED
    _stamp_resume(repo_root, waiter["run_id"], {"settled_start": waiter.get("started_at")})
    if done is not None:
        now = time.time()
        by = "pm" if waiter.get("pm_resolved") else "engine"
        fields = {"session": None, "action": action, "sha": sha if action == "close_landed" else None}
        if spooled:
            fields["woken_at"] = now
        else:
            fields.update(resumed_by=by, resumed_at=now)
        if by == "engine":
            fields["em_notice"] = _notify_resume_owner(repo_root, waiter, action, now, spooled=spooled)
        _stamp_resume(repo_root, waiter["run_id"], fields)
    return bool(done)


def _notify_resume_owner(repo_root: Path, waiter: dict, action: str, now: float, *, spooled: bool = False) -> dict:
    """Tell the waiter's owning session that the engine resumed its run, or, for a `spooled` refire, woke it with
    nothing started yet and the call that starts it: one bridge message, walking the waiter's own `session_id` then
    `unlanded_ask._live_repo_ems`; an ended session passes to the next, a failed delivery stops the walk. Returns
    `em_notice` `{target, sent_at}`, both None when nobody was told. Never the Group EM."""
    waited = max(0.0, now - float(waiter.get("parked_at") or now))
    run_id = waiter["run_id"]
    if spooled:
        from coordinator_core.ops.dispatch_emit.stage_wait_status import _start_call

        call = _start_call(Path(repo_root), run_id)
        entry = {
            "line": f"run {run_id} woken by the engine after {int(waited)}s: refire spooled, not started"
            + ("; if no launch follows, start it with the call below" if call else ""),
            "call": call or "none",
        }
    else:
        entry = {"line": f"run {run_id} resumed by the engine (action {action}) after {int(waited)}s", "call": "none"}
    target = _wake_resume_owner(repo_root, waiter, entry)
    return {"target": target, "sent_at": now if target else None}


def _wake_resume_owner(repo_root: Path, waiter: dict, entry: dict) -> Optional[str]:
    """Deliver `entry` through the owner walk (the waiter's `session_id`, then `unlanded_ask._live_repo_ems`): the
    first target that takes it, None when nobody did. An ended session passes to the next; a failed delivery stops
    the walk."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    targets: list = []
    for candidate in [waiter.get("session_id"), *unlanded_ask._live_repo_ems(repo_root)]:
        if isinstance(candidate, str) and candidate and candidate not in targets:
            targets.append(candidate)
    for target in targets:
        sent = unlanded_ask._wake(target, entry)
        if sent:
            return target
        if sent is None:
            break
    return None


def _notify_retryable_refire(repo_root: Path, waiter: dict, outcome: str) -> None:
    """Tell the waiter's owner once per (run id, outcome) that its refire is retryable (`obstructed`, `held`), or barred
    for good (`auto_resume_gate.OWNER_TEXT`): a held
    waiter is reopened and re-picked every sweep, so the outcome is stamped `retry_notice` and a repeat is skipped.
    The line names the run and the outcome; its call is the run's resume command. Never raises."""
    import logging

    try:
        from coordinator_core.ops.dispatch_emit import halt_pauses, stage_wait
        from coordinator_core.ops.dispatch_emit.auto_resume_gate import OWNER_TEXT

        run_id = waiter["run_id"]
        current = stage_wait.read(repo_root, run_id) or waiter
        stamped = current.get("retry_notice")
        if isinstance(stamped, dict) and stamped.get("outcome") == outcome:
            return
        entry = {
            "line": f"stage-wait refire of run {run_id}: {OWNER_TEXT[outcome]}" if outcome in OWNER_TEXT
            else f"stage-wait refire of run {run_id} is {outcome}; the engine retries on its next sweep",
            "call": halt_pauses.resume_command_for(run_id),
        }
        target = _wake_resume_owner(repo_root, waiter, entry)
        _stamp_resume(repo_root, run_id, {"retry_notice": {"outcome": outcome, "target": target, "sent_at": time.time()}})
    except Exception:  # noqa: BLE001 -- an owner notice never fails the wake
        logging.getLogger(__name__).warning("stage-wait retry notice failed", exc_info=True)


REFIRE_SPOOLED = "spooled"
REFIRE_ESCROW = "escrow"
REFIRE_LANDED = "landed"
REFIRE_NO_SIZING = "no_sizing"
REFIRE_OBSTRUCTED = "obstructed"
REFIRE_HELD = "held"
REFIRE_TERMINAL = "terminal"


def _stranded_minted(repo_root: Path, run_id: str) -> bool:
    """True when the run never left stage minted, has no live emit holder or fire, and is past the minted
    launch grace: its escrow parks no launcher child, so the wake spools its refire. Never raises."""
    try:
        from coordinator_core import warp_live

        return bool(warp_live.minted_only_stranded(Path(repo_root), run_id))
    except Exception:  # noqa: BLE001 -- unknown keeps the escrow branch
        return False


def _ask_dir_sizing(repo_root: Path, run_id: str) -> Optional[str]:
    """The `sizing_rel` the waiter's own record dir (`run.json`) names; an ask-id waiter carries it there
    when its token record and wait record hold none. None when absent or unreadable. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object, record_dir

        sizing = (_read_json_object(record_dir(Path(repo_root), run_id) / "run.json") or {}).get("sizing_rel")
        return sizing if isinstance(sizing, str) and sizing.strip() else None
    except Exception:  # noqa: BLE001 -- unknown stays no sizing
        return None


def _never_fired_minted(repo_root: Path, run_id: str) -> bool:
    """True when the run never left stage minted and its live record names a written script: a submit of its
    sizing starts it under its own id only while that token is held."""
    from coordinator_core.ops.dispatch_emit import op, stage_wait_status

    root = Path(repo_root)
    record = _read_rec(root, run_id)
    return (
        record is not None
        and stage_wait_status._minted_unstarted(root, run_id)
        and op._script_written(root, record)
    )


def _start_barred(repo_root: Path, run_id: str) -> Optional[str]:
    """`REFIRE_HELD`, or the cause of `auto_resume_gate.barred`, when `auto_resume_gate` bars an automatic start of the waiter, else None."""
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    if auto_resume_gate.held(repo_root, run_id):
        return REFIRE_HELD
    return auto_resume_gate.barred(repo_root, run_id)


def _refire_stage_waiter(repo_root: Path, waiter: dict) -> str:
    """Retire the waiter's token and spool its refire; one of the `REFIRE_*` outcomes. A never-fired minted
    run (`_never_fired_minted`) keeps its token and spools its sizing alone, with no `resume_run_id`.

    A cause of `auto_resume_gate.barred` starts nothing, keeps the token and is told to the owner once. `spooled` and `escrow` (the start notice woke the launcher child) are done; `landed`, `terminal` (the
    run's halt marker is superseded, closed or an accepted abandon) and `no_sizing` are terminal with no
    entry; `obstructed` (the spool write failed, or the token record stalled: untouched) and `held` (the run has an active `run.hold`; token and
    wait record untouched) are retryable.

    A launcher child (a live escrow) is left untouched and spools nothing: its parked script holds in
    place and re-stages itself once woken, and the staged twin that script writes reads the token back
    from escrow. Trap: retiring it here unlinks the escrow, so the twin is tokenless and the child halts
    at its commit stage with no run token."""
    import logging

    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    run_id = waiter["run_id"]
    barred = _start_barred(Path(repo_root), run_id)
    if barred:
        return barred
    held = _read_rec(repo_root, run_id)
    if is_unreadable(held) or escrow_unknown(repo_root, run_id):
        return REFIRE_OBSTRUCTED
    if escrowed(repo_root, run_id) is not None and not _stranded_minted(repo_root, run_id):
        return REFIRE_ESCROW
    sizing_rel = (held or {}).get("sizing_rel") or waiter.get("sizing_rel") or _ask_dir_sizing(
        repo_root, run_id
    )
    minted = _never_fired_minted(repo_root, run_id)
    if not minted:
        discard(repo_root, run_id, wake=False)
    if not (isinstance(sizing_rel, str) and sizing_rel):
        logging.getLogger(__name__).warning("stage-wait %s has no sizing to refire; its token is retired", run_id)
        return REFIRE_NO_SIZING
    if _run_landed(repo_root, run_id):
        logging.getLogger(__name__).warning("stage-wait %s already landed; no refire spooled", run_id)
        return REFIRE_LANDED
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if halted_run.marker_is_terminal(record_dir(Path(repo_root), run_id)):
        logging.getLogger(__name__).warning("stage-wait %s has a terminal halt marker; no refire spooled", run_id)
        return REFIRE_TERMINAL
    # An absolute `repo` pins the drain to the run's own root; without it the drain launches
    # against the waiting session's anchor repo.
    payload = {
        "tool_name": "Workflow",
        "tool_input": {
            "name": "coordinator:engine-ask",
            "args": {
                "sizing": sizing_rel,
                **({} if minted else {RESUME_RUN_ID_ARG: run_id}),
                "repo": str(Path(repo_root).resolve()),
            },
        },
    }
    session = waiter.get("session_id") or "stage-wait"
    tool_use_id = f"stage-wait-{run_id}-{int(waiter.get('started_at') or 0)}"
    payload.update(session_id=session, tool_use_id=tool_use_id)
    try:
        spool.spool_ask(
            str(repo_root),
            json.dumps(payload, sort_keys=True).encode("utf-8"),
            session_id=session,
            tool_use_id=tool_use_id,
            reason="stage-wait: blocker ended",
        )
    except OSError:
        logging.getLogger(__name__).warning("stage-wait %s refire spool write failed; start claim reopens", run_id, exc_info=True)
        return REFIRE_OBSTRUCTED
    return REFIRE_SPOOLED


def _run_landed(repo_root: Path, run_id: str) -> bool:
    """True when the run's `halted.json` marker reads `landed`; an unreadable marker is not landed."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(Path(repo_root), run_id))
    except (OSError, ValueError):
        return False
    return bool(marker) and marker.get("status") == halted_run.STATUS_LANDED


def discard(
    repo_root: Path, run_id: str, *, wake: bool = True, retired_cause: Optional[dict] = None
) -> Optional[dict]:
    """Peer-facing release: remove the run's unclaimed record only and return what it held (None
    when absent or the id is malformed). `wake=False` leaves the stage waiters behind this run parked: a
    refire retires the token of a run that is not over. The claimed path is never touched, so a terminal
    commit in flight keeps its claim. No liveness check: discarding a genuinely running run's record
    leaves its later terminal commit nothing to redeem. Not atomic against a concurrent `redeem`:
    a record claimed between the read and the unlink is still reported."""
    cause_path = _frame_path(sys._getframe(1))
    path = _record_path(repo_root, run_id)
    if path is None:
        return None
    record = _read_rec(repo_root, run_id)
    _write_retired(repo_root, run_id, record, _cause(cause_path, retired_cause))
    _unlink_both(repo_root, run_id)
    _unlink_both(repo_root, run_id, escrow=True)
    _index("index_remove", repo_root, run_id)
    if wake:
        _wake_stage_waiters(repo_root, run_id)
    return record


def bind_sizing(repo_root: Path, run_id: str, sizing_rel: str) -> bool:
    """Record the sizing a raw ask's run minted on its live record (the gate calls this once the
    sizing exists). A record naming another sizing is rebound to the newer one: the run's ledger
    binding (`run.json`) decides when the run has one, else the newer `sizing_stamp` wins; the
    older never displaces it. True on a write."""
    path = _record_path(repo_root, run_id)
    record = _settled_record(repo_root, run_id)
    if path is None or record is None or not _fresh(record):
        return False
    held = record.get("sizing_rel")
    if held and normalize_sizing_rel(repo_root, str(held)) == normalize_sizing_rel(repo_root, sizing_rel):
        return False
    stamp = sizing_stamp(repo_root, sizing_rel)
    if held:
        ledger_bound = _ledger_bound(repo_root, run_id)
        if ledger_bound:
            if normalize_sizing_rel(repo_root, ledger_bound) != normalize_sizing_rel(repo_root, sizing_rel):
                return False
        else:
            kept = record.get("sizing_stamp")
            if stamp < (kept if isinstance(kept, int) else sizing_stamp(repo_root, str(held))):
                return False
    from coordinator_core.atomic_replace import atomic_write_bytes

    record["sizing_rel"] = sizing_rel
    record["sizing_stamp"] = stamp
    _ptr_put(repo_root, run_id, "live", record)
    atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode("utf-8"), preserve_mode=False)
    return True


def bind_launcher(repo_root: Path, run_id: str, launcher_id: str) -> bool:
    """Record `launcher_id` (a launcher's run-parent id) on the run's live record this process holds, so that
    launcher's own nested emit is never refused as a second launcher. True on a write.

    Trap: only a fresh record whose `launcher_pid` is this process's launcher pid (`_own_launcher_pid`) and that
    names no launcher yet is bound; a record another live launcher holds keeps its identity."""
    path = _record_path(repo_root, run_id)
    record = _settled_record(repo_root, run_id)
    if path is None or record is None or not _fresh(record) or not isinstance(launcher_id, str) or not launcher_id:
        return False
    if record.get("launcher_id") or record.get("launcher_pid") != _own_launcher_pid():
        return False
    from coordinator_core.atomic_replace import atomic_write_bytes

    record["launcher_id"] = launcher_id
    atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode("utf-8"), preserve_mode=False)
    return True


def sizing_stamp(repo_root: Path, sizing_rel: str) -> int:
    """The sizing file's mtime in ns, 0 when it is absent: the order two sizings were minted in.
    A bind takes it before it writes the sizing's register."""
    try:
        return (Path(repo_root) / sizing_rel).stat().st_mtime_ns
    except OSError:
        return 0


def _ledger_bound(repo_root: Path, run_id: str) -> str:
    """The sizing the run's ledger (`run.json`) is bound to, '' when it has none."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        data = json.loads((record_dir(Path(repo_root), run_id) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    bound = data.get("sizing_rel") if isinstance(data, dict) else None
    return bound if isinstance(bound, str) else ""


def normalize_sizing_rel(repo_root: Path, sizing_path: str) -> str:
    """`sizing_path` as a repo-relative forward-slash path: absolute, `./`-prefixed and
    backslash spellings name the same sizing. A path outside the repo is returned in posix form."""
    text = (sizing_path or "").replace("\\", "/")
    if not text:
        return ""
    p = Path(text)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(Path(repo_root).resolve()).as_posix()
        except (ValueError, OSError):
            return text
    return os.path.normpath(text).replace("\\", "/")


def run_owns_sizing(repo_root: Path, session_id: str, sizing_rel: str) -> bool:
    """True when a live run this session emitted names `sizing_rel`: from its emit (a `--sizing`
    run) or from its gate's bind (a raw ask). A sizing the session merely wrote while a raw ask
    was being sized is not the run's until the gate binds it. Reads only the token dir."""
    if not session_id or not sizing_rel:
        return False
    want = sizing_rel.replace("\\", "/")
    return any(
        record.get("session_id") == session_id
        and str(record.get("sizing_rel") or "").replace("\\", "/") == want
        for record in live_records(repo_root)
    )


def session_holds_run(repo_root: Path, session_id: str) -> bool:
    """True when a run this session minted is held in `repo_root`: a fresh live record or a fresh
    claimed one (a run mid terminal-commit still writes and commits) carries `session_id`.
    Ownership is the engine-minted token record, never a caller value. `held_records` does not
    age claimed records, so they are checked with `_fresh` here: an orphaned claim admits nothing
    past `TTL_SECONDS`. One directory listing each; no spawn; never raises."""
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        return any(
            record.get("session_id") == session_id and _fresh(record)
            for record in held_records(Path(repo_root))
        )
    except (OSError, ValueError, TypeError):
        return False


def holds_grind_run_record(repo_root: Path, run_id: object) -> bool:
    """True when `repo_root` holds a live, claimed or spent session-less `kind="grind"` record for `run_id`.

    Record presence only: it admits nothing by itself (the caller still checks the token and
    script). Names the repo a queue-grind run minted in, whose mint carries no session; a
    session-owned record never qualifies. One to three record reads; no spawn; never raises."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        return False
    try:
        for kind in ({}, {"claimed": True}, {"spent": True}):
            record = _read_rec(Path(repo_root), run_id, **kind)
            if record is not None and record.get("kind") == "grind" and not record.get("session_id"):
                return True
        return False
    except (OSError, ValueError, TypeError):
        return False


def token_params_from_command(raw_cmd: str) -> Optional[dict]:
    """`{run_id, run_token, script_path}` from a `dispatch.land_run` (or legacy
    `dispatch.terminal_commit`) command line's JSON
    params (inline argument or `--params-file -` heredoc body), else None. Text parse only."""
    start = raw_cmd.find("{")
    end = raw_cmd.rfind("}")
    if start < 0 or end <= start:
        return None
    body = raw_cmd[start:end + 1].replace("'\\''", "'")
    try:
        params = json.loads(body)
    except ValueError:
        return None
    if not isinstance(params, dict):
        return None
    return {k: params.get(k) for k in ("run_id", "run_token", "script_path")}
