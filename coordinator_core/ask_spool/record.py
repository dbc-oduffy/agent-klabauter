"""Durable engine-ask submit spool: record path, id, exclusive write, claim.

The spool holds `hooks.submit_engine_ask` payloads the hook could not hand
to a healthy warm engine. Contract (shared with the C door writer, see
docs/reference/ask-spool.md):

- spool_id = sha1_hex16(session_id + tool_use_id), or, with no tool_use_id,
  sha1_hex16(session_id + raw payload bytes). Plain byte concatenation, no
  separator, matching door_core.c :: sha1_hex16.
- file = one header line (compact JSON) + "\\n" + the raw payload bytes.
- <root>/.coordinator-local/ask-spool/<id>.json, written as
  <id>.<pid>-<nonce>.tmp (O_CREAT|O_EXCL, mode 0600) then os.replace'd, so a
  reader of the Python writer's entries never sees a partial one (the C door
  writers still write <id>.json in place); an existing .json or a fresh .tmp
  of the same id means already spooled.
- states by rename: <id>.json -> <id>.claimed -> <id>.minted. A claimer also
  writes <id>.holder (its pid); a respool of an id with a .claimed or .minted
  is a no-op, and a .claimed is reclaimed only when older than CLAIM_STALE_S
  and its holder is provably dead (unreadable or ambiguous reads as alive).
- <id>.withdrawn is a fourth terminal state (legacy name <id>.json.withdrawn is
  read as withdrawn, never renamed); `withdraw` records why in the header.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import secrets
import sys
import time
from typing import Iterator, Optional

SPOOL_RELPATH = (".coordinator-local", "ask-spool")
PENDING_SUFFIX = ".json"
CLAIMED_SUFFIX = ".claimed"
MINTED_SUFFIX = ".minted"
TMP_SUFFIX = ".tmp"
HOLDER_SUFFIX = ".holder"
WITHDRAWN_SUFFIX = ".withdrawn"
LEGACY_WITHDRAWN_SUFFIX = ".json.withdrawn"
WITHDRAW_REQUEST_SUFFIX = ".withdraw-requested"
WITHDRAW_REASON_MAX = 500
TMP_STALE_S = 60.0
CLAIM_STALE_S = 300.0
FILE_MODE = 0o600
DIR_MODE = 0o700
OP = "hooks.submit_engine_ask"


NATIVE_KEY = "engine.native_asks"


#: Set while this thread does one piece of the native engine's drain, at its order (`drain.serve`).
_FOR_NATIVE: contextvars.ContextVar = contextvars.ContextVar("ask_spool_for_native", default=False)


@contextlib.contextmanager
def for_native() -> Iterator[None]:
    token = _FOR_NATIVE.set(True)
    try:
        yield
    finally:
        _FOR_NATIVE.reset(token)


def native_owner() -> bool:
    """True when the setting `engine.native_asks` is `true`: the native engine drains this box's spools, and nothing here
    claims, starts or sweeps an entry. Settings that cannot be read count as true: an entry then waits, and is never taken twice."""
    from coordinator_core import machine_resolver

    if _FOR_NATIVE.get():
        return False
    try:
        value = machine_resolver.registry_get_strict(NATIVE_KEY)
    except machine_resolver.RegistryUnreadable:
        return True
    return (value or "").strip().lower() == "true"


def spool_dir(repo_root: str) -> str:
    return os.path.join(repo_root, *SPOOL_RELPATH)


def entry_path(repo_root: str, spool_id: str, suffix: str = PENDING_SUFFIX) -> str:
    return os.path.join(spool_dir(repo_root), spool_id + suffix)


def spool_id_for(session_id: str, tool_use_id: Optional[str], payload: bytes) -> str:
    """sha1_hex16 of session_id + tool_use_id; payload bytes when no tool_use_id."""
    tail = tool_use_id.encode("utf-8") if tool_use_id else payload
    return hashlib.sha1(session_id.encode("utf-8") + tail).hexdigest()[:16]


def _stale(path: str, after_s: float = TMP_STALE_S) -> bool:
    """True when path's mtime is older than after_s; a vanished path is not stale."""
    try:
        return time.time() - os.stat(path).st_mtime > after_s
    except OSError:
        return False


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_INVALID_PARAMETER = 87
_ERROR_ACCESS_DENIED = 5
_FILETIME_UNIX_EPOCH = 116444736000000000


def win_pid_evidence(pid: int) -> tuple[Optional[bool], str]:
    """The kernel's answer for pid and why: ``(state, reason)`` with state as ``win_pid_state`` returns it.

    Reasons: ``invalid-pid`` and ``exit-code`` (False, a positive death witness), ``still-active`` (True),
    ``access-denied-unlisted`` (False, a doubt a restricted caller also produces), ``access-denied`` and
    ``unreadable`` (None)."""
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_INVALID_PARAMETER:
                return False, "invalid-pid"
            # trap: an exited process whose object lingers answers OpenProcess with access denied.
            if err == _ERROR_ACCESS_DENIED:
                if _win_pid_listed(pid) is False:
                    return False, "access-denied-unlisted"
                return None, "access-denied"
            return None, "unreadable"
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None, "unreadable"
            if code.value == _STILL_ACTIVE:
                return True, "still-active"
            return False, "exit-code"
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - the caller applies its own doubt policy
        return None, "unreadable"


def win_pid_state(pid: int) -> Optional[bool]:
    """Windows proof of life via ctypes: True only when GetExitCodeProcess reads
    STILL_ACTIVE, False when OpenProcess says no such pid, the exit code is set, or access is
    denied to a pid absent from the system process list; None when the kernel could not be asked."""
    return win_pid_evidence(pid)[0]


def _win_pid_listed(pid: int) -> Optional[bool]:
    """Whether EnumProcesses lists pid; None when the list could not be read."""
    try:
        import ctypes
        from ctypes import wintypes

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        size = 4096
        while True:
            arr = (wintypes.DWORD * size)()
            got = wintypes.DWORD()
            if not psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(got)):
                return None
            n = got.value // ctypes.sizeof(wintypes.DWORD)
            if n < size:
                return pid in arr[:n]
            size *= 2
    except Exception:  # noqa: BLE001 - doubt is the caller's
        return None


def posix_pid_state(pid: int) -> Optional[bool]:
    """os.kill(pid, 0): False on ESRCH, None on any other failure (EPERM
    included), True when the signal is deliverable."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def pid_state(pid: int) -> Optional[bool]:
    """The one spawn-free liveness primitive: True alive, False provably gone,
    None doubt. Each caller maps None through its own policy."""
    return win_pid_state(pid) if sys.platform == "win32" else posix_pid_state(pid)


def win_pid_create_time(pid: int) -> Optional[float]:
    """Process creation instant (epoch seconds) from GetProcessTimes, or None."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            ):
                return None
            return (created.value - _FILETIME_UNIX_EPOCH) / 1e7
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def posix_pid_create_time(pid: int) -> Optional[float]:
    """Process creation instant (epoch seconds) via psutil (procfs/sysctl, no spawn), or None."""
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001
        return None


def pid_create_time(pid: int) -> Optional[float]:
    """Creation instant of pid, for a pid-reuse guard; None when unreadable."""
    return win_pid_create_time(pid) if sys.platform == "win32" else posix_pid_create_time(pid)


def _pid_alive(pid: int) -> bool:
    """Any doubt reads as alive."""
    if pid <= 0 or pid == os.getpid():
        return True
    return pid_state(pid) is not False


def _holder_dead(repo_root: str, spool_id: str) -> bool:
    """True only when <id>.holder names a pid that is provably gone."""
    try:
        with open(entry_path(repo_root, spool_id, HOLDER_SUFFIX), "rb") as fh:
            pid = int(fh.read(32).strip())
    except (OSError, ValueError):
        return False
    return not _pid_alive(pid)


def _drop_holder(repo_root: str, spool_id: str) -> None:
    try:
        os.unlink(entry_path(repo_root, spool_id, HOLDER_SUFFIX))
    except OSError:
        pass


def _live_claim(repo_root: str, spool_id: str) -> bool:
    """True when <id>.claimed exists and is not a provably dead claimer's leftover;
    a dead one lets a respool recreate <id>.json so claim() can reclaim it."""
    claimed = entry_path(repo_root, spool_id, CLAIMED_SUFFIX)
    if not os.path.exists(claimed):
        return False
    return not (_stale(claimed, CLAIM_STALE_S) and _holder_dead(repo_root, spool_id))


def _tmp_fresh_peer(directory: str, spool_id: str) -> bool:
    """Reap orphaned tmps of this id (each writer's tmp name is unique, so only
    age proves orphanhood); True when a fresh tmp, i.e. a live writer, remains."""
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return False
    fresh = False
    for name in names:
        if not name.endswith(TMP_SUFFIX):
            continue
        stem = name[: -len(TMP_SUFFIX)]
        if stem != spool_id and not stem.startswith(spool_id + "."):
            continue
        path = os.path.join(directory, name)
        if _stale(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        elif os.path.exists(path):
            fresh = True
    return fresh


def _live_remint(repo_root: str, derived: str) -> Optional[str]:
    """The id of a live (pending, claimed or minted) entry whose header names `derived`
    as its `remint_of`, else None; a repeated submit then dedupes onto it."""
    try:
        names = sorted(os.listdir(spool_dir(repo_root)))
    except FileNotFoundError:
        return None
    for name in names:
        for suffix in (PENDING_SUFFIX, CLAIMED_SUFFIX, MINTED_SUFFIX):
            if not name.endswith(suffix):
                continue
            try:
                header, _ = read_entry(os.path.join(spool_dir(repo_root), name))
            except (OSError, ValueError):
                break
            if header.get("remint_of") == derived:
                return name[: -len(suffix)]
            break
    return None


def _submit_id(repo_root: str, derived: str) -> str:
    """The id a fresh submission is written under: `derived`, unless only a withdrawn
    marker holds it, in which case a fresh random id (never one a marker or entry holds)."""
    withdrawn = (
        os.path.exists(entry_path(repo_root, derived, WITHDRAWN_SUFFIX))
        or os.path.exists(entry_path(repo_root, derived, LEGACY_WITHDRAWN_SUFFIX))
    )
    if not withdrawn:
        return derived
    if (
        os.path.exists(entry_path(repo_root, derived))
        or _live_claim(repo_root, derived)
        or os.path.exists(entry_path(repo_root, derived, MINTED_SUFFIX))
        or _tmp_fresh_peer(spool_dir(repo_root), derived)
    ):
        return derived
    existing = _live_remint(repo_root, derived)
    if existing:
        return existing
    while True:
        fresh = secrets.token_hex(8)
        if not any(
            os.path.exists(entry_path(repo_root, fresh, suffix))
            for suffix in (
                PENDING_SUFFIX, CLAIMED_SUFFIX, MINTED_SUFFIX,
                WITHDRAWN_SUFFIX, LEGACY_WITHDRAWN_SUFFIX,
            )
        ):
            return fresh


def spool_ask(
    repo_root: str,
    payload: bytes,
    *,
    session_id: str,
    tool_use_id: Optional[str] = None,
    reason: str,
    op: str = OP,
    spooled_at: Optional[float] = None,
    header_extra: Optional[dict] = None,
) -> tuple[str, bool]:
    """Write one entry; return (spool_id, created). created False = already spooled.

    `header_extra` keys join the header in the same atomic replace; a key the base header
    already carries is never overridden."""
    derived = spool_id_for(session_id, tool_use_id, payload)
    spool_id = _submit_id(repo_root, derived)
    header = {
        "spool_id": spool_id,
        "op": op,
        "reason": reason,
        "spooled_at": time.time() if spooled_at is None else spooled_at,
        "session_id": session_id,
        "repo_root": repo_root,
    }
    if spool_id != derived:
        header["remint_of"] = derived
    for key, value in (header_extra or {}).items():
        header.setdefault(key, value)
    body = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + payload
    os.makedirs(spool_dir(repo_root), mode=DIR_MODE, exist_ok=True)
    final = entry_path(repo_root, spool_id)
    if (
        os.path.exists(final)
        or _live_claim(repo_root, spool_id)
        or os.path.exists(entry_path(repo_root, spool_id, MINTED_SUFFIX))
        or os.path.exists(entry_path(repo_root, spool_id, WITHDRAWN_SUFFIX))
        or os.path.exists(entry_path(repo_root, spool_id, LEGACY_WITHDRAWN_SUFFIX))
        or _tmp_fresh_peer(spool_dir(repo_root), spool_id)
    ):
        return spool_id, False
    tmp = entry_path(
        repo_root, spool_id, f".{os.getpid()}-{secrets.token_hex(4)}{TMP_SUFFIX}"
    )
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return spool_id, False
    try:
        try:
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)
        if os.path.exists(final):
            os.unlink(tmp)
            return spool_id, False
        try:
            os.replace(tmp, final)
        except FileNotFoundError:
            return spool_id, False
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return spool_id, True


def read_entry(path: str) -> tuple[dict, bytes]:
    """Return (header, raw payload bytes); ValueError on a malformed entry."""
    with open(path, "rb") as fh:
        data = fh.read()
    head, sep, payload = data.partition(b"\n")
    if not sep:
        raise ValueError(f"ask-spool entry has no header line: {path}")
    try:
        header = json.loads(head)
    except json.JSONDecodeError as exc:
        raise ValueError(f"ask-spool entry header is not JSON: {path}") from exc
    if not isinstance(header, dict) or "spool_id" not in header:
        raise ValueError(f"ask-spool entry header lacks spool_id: {path}")
    return header, payload


def list_pending(repo_root: str) -> list[str]:
    """Spool ids with a pending <id>.json, oldest name-order first."""
    try:
        names = os.listdir(spool_dir(repo_root))
    except FileNotFoundError:
        return []
    return sorted(n[: -len(PENDING_SUFFIX)] for n in names if n.endswith(PENDING_SUFFIX))


def claim(repo_root: str, spool_id: str) -> Optional[str]:
    """Rename <id>.json to <id>.claimed; the claimed path, None if another drainer won or the native engine drains."""
    if native_owner():
        return None
    src = entry_path(repo_root, spool_id)
    dst = entry_path(repo_root, spool_id, CLAIMED_SUFFIX)
    for _ in range(2):
        try:
            os.rename(src, dst)
        except FileNotFoundError:
            return None
        except PermissionError as exc:
            if os.path.exists(src):
                print(f"ask_spool.claim: permission denied renaming {src}: {exc}", file=sys.stderr)
            return None
        except FileExistsError:
            if not _reclaim_stale_claimed(repo_root, spool_id, dst):
                return None
        else:
            try:
                os.utime(dst)
                fd = os.open(
                    entry_path(repo_root, spool_id, HOLDER_SUFFIX),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    FILE_MODE,
                )
                with os.fdopen(fd, "w") as fh:
                    fh.write(str(os.getpid()))
            except OSError:
                pass
            return dst
    return None


def _reclaim_stale_claimed(repo_root: str, spool_id: str, claimed: str) -> bool:
    """Drop a dead claimer's leftover <id>.claimed (Windows rename refuses to
    overwrite it); rename-aside first so one reclaimer wins. False unless the
    claim is older than CLAIM_STALE_S and its holder is provably dead."""
    if not _stale(claimed, CLAIM_STALE_S) or not _holder_dead(repo_root, spool_id):
        return False
    aside = f"{claimed}.reclaim-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        os.rename(claimed, aside)
    except OSError:
        return True
    try:
        os.unlink(aside)
    except OSError:
        pass
    _drop_holder(repo_root, spool_id)
    return True


def release(repo_root: str, spool_id: str) -> None:
    """Return a claimed entry to pending after a failed mint, so it is retried.

    A pending entry of the same id already present means the retry is queued:
    the claimed copy is dropped instead of raising.
    """
    claimed = entry_path(repo_root, spool_id, CLAIMED_SUFFIX)
    _drop_holder(repo_root, spool_id)
    try:
        os.rename(claimed, entry_path(repo_root, spool_id))
    except FileExistsError:
        try:
            os.unlink(claimed)
        except FileNotFoundError:
            pass


def coalesce_key(payload: dict) -> Optional[str]:
    """Which sizing or run an entry asks for: "sizing:<rel>", "run:<id>", or None for a bare ask.

    Read from payload["tool_input"]["args"]; a string args (free-text ask) has no key.
    """
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    args = tool_input.get("args") if isinstance(tool_input, dict) else None
    if not isinstance(args, dict):
        return None
    sizing = args.get("sizing")
    if isinstance(sizing, str) and sizing.strip():
        rel = sizing.strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        return "sizing:" + rel
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    run_id = args.get(RESUME_RUN_ID_ARG)
    if isinstance(run_id, str) and run_id.strip():
        return "run:" + run_id.strip()
    return None


def raw_ask_text(payload: dict) -> Optional[str]:
    """The free-text ask a bare entry carries: a string `args`, or a dict `args["ask"]`."""
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    args = tool_input.get("args") if isinstance(tool_input, dict) else None
    if isinstance(args, dict):
        args = args.get("ask")
    return args if isinstance(args, str) and args.strip() else None


def same_ask(a: dict, b: dict) -> bool:
    """True when two spooled/submitted payloads ask for the same thing: the same sizing or resumed
    run key, or, with no key on either, the same normalized free-text ask."""
    key_a, key_b = coalesce_key(a), coalesce_key(b)
    if key_a or key_b:
        return key_a == key_b
    text_a, text_b = raw_ask_text(a), raw_ask_text(b)
    if not (text_a and text_b):
        return False
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash

    return normalized_ask_hash(text_a) == normalized_ask_hash(text_b)


def _same_issued_scope(repo_root: str, spool_id: str, header: dict, payload: bytes,
                       expected: Optional[dict]) -> bool:
    from coordinator_core.ops.workflow_fire import queue_grant

    spec = header.get("fire")
    spec = spec if isinstance(spec, dict) else None
    current = spec.get("issued_deadline") if spec else None
    return expected == current and queue_grant.issued_spool_verified(repo_root, spool_id, payload, spec)


def pending_duplicate(repo_root: str, payload: dict, *, issued_deadline: Optional[dict] = None) -> Optional[str]:
    """The id of a pending entry that asks what `payload` asks (`same_ask`), else None. One listing plus a read
    per pending entry; no spawn. An unreadable entry is skipped."""
    if not (coalesce_key(payload) or raw_ask_text(payload)):
        return None
    for spool_id in list_pending(repo_root):
        try:
            header, raw = read_entry(entry_path(repo_root, spool_id))
            other = json.loads(raw)
        except (OSError, ValueError):
            continue
        if (isinstance(other, dict) and same_ask(payload, other)
                and _same_issued_scope(repo_root, spool_id, header, raw, issued_deadline)):
            return spool_id
    return None


def supersede_pending(repo_root: str, payload: dict, run_id: str, *, issued_deadline: Optional[dict] = None) -> list:
    """Retire every pending entry of `repo_root`'s spool that asks what `payload` asked, as superseded
    by `run_id` (named in the header). A claimed entry is left to the drain. Returns the retired ids.
    Reads entries only when `payload` names a key or a free-text ask."""
    if not (coalesce_key(payload) or raw_ask_text(payload)):
        return []
    retired = []
    for spool_id in list_pending(repo_root):
        try:
            header, raw = read_entry(entry_path(repo_root, spool_id))
            other = json.loads(raw)
            if not (isinstance(other, dict) and same_ask(payload, other)
                    and _same_issued_scope(repo_root, spool_id, header, raw, issued_deadline)):
                continue
            if withdraw(
                repo_root, spool_id, f"superseded by {run_id}", by="hook", superseded_by=run_id
            )["withdrawn"]:
                retired.append(spool_id)
        except (OSError, ValueError):
            continue
    return retired


def _run_cannot_fire(repo_root: str, run_id: object, caller_session: Optional[str] = None) -> bool:
    """True when `run_id` has a halt marker (any status), no live fire, and no live owner: nothing will fire it. Never raises.

    When `caller_session` is the run stage's own owner, its liveness is not a live owner (it is the one asking
    to retire); a live fire for the run still refuses."""
    if not isinstance(run_id, str) or not run_id:
        return False
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
        from coordinator_core.warm.live_runs import run_owner_holds

        root = Path(repo_root)
        if halted_run.read_strict(record_dir(root, run_id)) is None:
            return False
        if halted_run.fire_live(root, run_id):
            return False
        stage_owner = (read_run_stage(root, run_id) or {}).get("session_id")
        if caller_session and stage_owner == caller_session:
            return True
        return not run_owner_holds(root, run_id)
    except Exception:  # noqa: BLE001 - unknown means the run may still fire: the entry stays
        return False


def _unrecorded_recovery_run(repo_root: str, header: dict) -> bool:
    """True when the entry's run is a recovery retry this entry minted that never started (no stage, no halt, no live
    fire): only this entry can fire it. Never raises."""
    run_id = header.get("run_id")
    if not isinstance(run_id, str) or not run_id or header.get("recovery_minted_run") != run_id:
        return False
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

        root = Path(repo_root)
        if read_run_stage(root, run_id) or halted_run.read_strict(record_dir(root, run_id)) is not None:
            return False
        return not halted_run.fire_live(root, run_id)
    except Exception:  # noqa: BLE001 - unknown means the run may still fire: the entry stays
        return False


def _is_run_owner(repo_root: str, header: dict, caller_session: str) -> bool:
    """True when `caller_session` submitted the entry or owns its run's stage."""
    if caller_session == header.get("session_id"):
        return True
    retried = ((header.get("recovery_event") or {}).get("clearing_witness") or {}).get("ref")
    runs = [r for r in (header.get("run_id"), retried) if isinstance(r, str) and r]
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        return any((read_run_stage(Path(repo_root), r) or {}).get("session_id") == caller_session for r in runs)
    except Exception:  # noqa: BLE001 - no readable owner: not the owner
        return False


def _put_withdrawn(repo_root: str, tmp: str, dst: str, body: bytes, header: dict, payload: bytes) -> None:
    """Replace `dst` with the retired entry through `tmp`, and tell the halts index."""
    from coordinator_core.ops.dispatch_emit import halts_index

    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            stamp = halts_index.stamp_of(fh.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    halts_index.note_entry(repo_root, dst, stamp, header, payload)


def _retire_minted(repo_root: str, spool_id: str, reason: str, caller_session: Optional[str]) -> bool:
    """Retire a `.minted` entry whose run cannot fire to `.withdrawn` (`withdrawn_by` "owner") and drop its `.fireretry`.

    False, entry untouched, unless `caller_session` owns the entry, it never fired, and its run is halted with no live owner."""
    src = entry_path(repo_root, spool_id, MINTED_SUFFIX)
    if not caller_session:
        return False
    try:
        header, _ = read_entry(src)
    except (OSError, ValueError):
        return False
    if header.get("fired") or not _is_run_owner(repo_root, header, caller_session):
        return False
    if not (_run_cannot_fire(repo_root, header.get("run_id"), caller_session)
            or _unrecorded_recovery_run(repo_root, header)):
        return False
    dst = entry_path(repo_root, spool_id, WITHDRAWN_SUFFIX)
    try:
        os.rename(src, dst)
    except OSError:
        return False
    header, payload = read_entry(dst)
    header.update({"withdraw_reason": reason, "withdrawn_by": "owner", "withdrawn_at": time.time()})
    body = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + payload
    tmp = entry_path(repo_root, spool_id, f".{os.getpid()}-{secrets.token_hex(4)}{TMP_SUFFIX}")
    _put_withdrawn(repo_root, tmp, dst, body, header, payload)
    try:
        os.unlink(entry_path(repo_root, spool_id, ".fireretry"))
    except OSError:
        pass
    return True


def withdraw(
    repo_root: str, spool_id: str, reason: str, *, by: str = "em", superseded_by: Optional[str] = None,
    caller_session: Optional[str] = None,
) -> dict:
    """Retire one entry by rename to <id>.withdrawn and record why in its header.

    by="em" or "hook" retires a pending <id>.json only; by="drain" retires the <id>.claimed
    the caller holds. `superseded_by` names the run that made the entry redundant (header
    `superseded_by`). `caller_session`, the calling session, also lets by="em" retire a `.minted` entry (and
    its `.fireretry`) it owns whose run is halted with no live owner (header `withdrawn_by` "owner"); a live run
    or a foreign caller stays "minted". Returns {"spool_id", "state", "withdrawn"}; state names the
    entry's state when it is not retired ("claimed", "minted", "absent") and
    "withdrawn" when it is. ValueError on an empty reason.
    """
    if by not in ("em", "drain", "hook"):
        raise ValueError("ask_spool withdraw: by must be 'em', 'drain' or 'hook'")
    reason = (reason or "").strip()[:WITHDRAW_REASON_MAX]
    if not reason:
        raise ValueError("ask_spool withdraw requires a non-empty reason")
    dst = entry_path(repo_root, spool_id, WITHDRAWN_SUFFIX)
    result = {"spool_id": spool_id, "state": "withdrawn", "withdrawn": True}
    if os.path.exists(dst) or os.path.exists(entry_path(repo_root, spool_id, LEGACY_WITHDRAWN_SUFFIX)):
        result["withdrawn"] = False
        return result
    src = entry_path(repo_root, spool_id, CLAIMED_SUFFIX if by == "drain" else PENDING_SUFFIX)
    try:
        os.rename(src, dst)
    except OSError:
        if os.path.exists(entry_path(repo_root, spool_id, MINTED_SUFFIX)):
            if by == "em" and _retire_minted(repo_root, spool_id, reason, caller_session):
                return result
            state = "minted"
        elif os.path.exists(entry_path(repo_root, spool_id, CLAIMED_SUFFIX)):
            state = "claimed"
            if by != "drain":
                requested = _request_withdraw(repo_root, spool_id, reason)
                return {"spool_id": spool_id, "state": state, "withdrawn": False, "requested": requested}
        else:
            state = "absent"
        return {"spool_id": spool_id, "state": state, "withdrawn": False}
    _drop_holder(repo_root, spool_id)
    header, payload = read_entry(dst)
    header["withdraw_reason"] = reason
    header["withdrawn_by"] = by
    header["withdrawn_at"] = time.time()
    if superseded_by:
        header["superseded_by"] = superseded_by
    body = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + payload
    tmp = entry_path(repo_root, spool_id, f".{os.getpid()}-{secrets.token_hex(4)}{TMP_SUFFIX}")
    _put_withdrawn(repo_root, tmp, dst, body, header, payload)
    return result


def _request_withdraw(repo_root: str, spool_id: str, reason: str) -> bool:
    """Leave <id>.withdraw-requested beside a claimed entry so the drainer holding it retires it
    (`apply_withdraw_request`) instead of minting. True when the marker is written; an unwritable one is
    not raised and returns False."""
    tmp = entry_path(repo_root, spool_id, f".{os.getpid()}-{secrets.token_hex(4)}{TMP_SUFFIX}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w") as fh:
            json.dump({"reason": reason, "requested_at": time.time()}, fh)
        os.replace(tmp, entry_path(repo_root, spool_id, WITHDRAW_REQUEST_SUFFIX))
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def apply_withdraw_request(repo_root: str, spool_id: str) -> bool:
    """Retire the `<id>.claimed` the caller holds when a withdraw was requested while it was claimed.

    True when the entry is now `.withdrawn`; False when no request is pending or the retire failed
    (the request stays). Never raises."""
    marker = entry_path(repo_root, spool_id, WITHDRAW_REQUEST_SUFFIX)
    try:
        with open(marker, "r", encoding="utf-8") as fh:
            reason = str(json.load(fh).get("reason") or "")
    except (OSError, ValueError, AttributeError):
        if not os.path.exists(marker):
            return False
        reason = ""
    try:
        done = withdraw(
            repo_root, spool_id, f"withdrawn while claimed: {reason}" if reason else "withdrawn while claimed",
            by="drain",
        )["withdrawn"]
    except (OSError, ValueError):
        return False
    if done:
        try:
            os.unlink(marker)
        except OSError:
            pass
    return done


def minted_run_ids(repo_root: str, session_id: str, tool_use_id: Optional[str], payload: bytes) -> list[str]:
    """The run ids a `.minted` entry of this submission names (header `run_id`, `run_ids`), sorted; [] when
    the submission's entry is not minted or unreadable. Matches the entry id the submission derives, or a
    remint of it. Never raises."""
    try:
        derived = spool_id_for(session_id, tool_use_id, payload)
        names = [derived + MINTED_SUFFIX]
        try:
            names += sorted(n for n in os.listdir(spool_dir(repo_root)) if n.endswith(MINTED_SUFFIX) and n not in names)
        except OSError:
            pass
        for name in names:
            try:
                header, _ = read_entry(os.path.join(spool_dir(repo_root), name))
            except (OSError, ValueError):
                continue
            if header.get("spool_id") != derived and header.get("remint_of") != derived:
                continue
            found = set()
            if isinstance(header.get("run_id"), str) and header["run_id"].strip():
                found.add(header["run_id"].strip())
            listed = header.get("run_ids")
            if isinstance(listed, list):
                found.update(i.strip() for i in listed if isinstance(i, str) and i.strip())
            if found:
                return sorted(found)
        return []
    except Exception:  # noqa: BLE001 - a diagnostic re-read never blocks the caller's reply
        return []


def mark_minted(repo_root: str, spool_id: str) -> str:
    """Rename <id>.claimed to <id>.minted after the run is minted."""
    from coordinator_core.ops.dispatch_emit import halts_index

    dst = entry_path(repo_root, spool_id, MINTED_SUFFIX)
    claimed = entry_path(repo_root, spool_id, CLAIMED_SUFFIX)
    stamp = None
    try:
        with open(claimed, "rb") as fh:
            header, payload = read_entry(claimed)
            stamp = halts_index.stamp_of(fh.fileno())
    except (OSError, ValueError):
        pass
    os.rename(claimed, dst)
    if stamp is not None:
        halts_index.note_entry(repo_root, dst, stamp, header, payload)
    _drop_holder(repo_root, spool_id)
    try:
        os.unlink(entry_path(repo_root, spool_id, WITHDRAW_REQUEST_SUFFIX))
    except OSError:
        pass
    return dst
