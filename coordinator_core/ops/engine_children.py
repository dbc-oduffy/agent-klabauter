"""engine_children: a per-owner ledger of the child processes an engine builder or purge op spawned, and the reap of exactly those.

A builder sets COORDINATOR_ENGINE_CHILD_OWNER, spawns through `spawn_recorded`, and calls `reap_owner` on exit, land
or reclaim. The ledger lives at `settings_home()/engine-children/<owner>.jsonl`; `reap_owner` reads only that file and
never enumerates or scans processes. Windows children run in a named, non-kill-on-close Job Object; POSIX children run
in their own session (pgid == child pid). A child handed back to a verified shared service leaves the owner's set via
`hand_back` and survives the reap, with a receipt in `handbacks.jsonl`.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.win_portability import no_console_creationflags

OWNER_ENV = "COORDINATOR_ENGINE_CHILD_OWNER"
LEDGER_KEY = "engine-children"
HANDBACKS_FILE = "handbacks.jsonl"

# psutil create_time differs by sub-second rounding between reads of one live process.
BIRTH_TOLERANCE_S = 2.0
_TERM_GRACE_S = 1.0
_JOB_TERMINATE = 0x0008
_CREATE_SUSPENDED = 0x00000004


class EngineChildrenUnavailable(RuntimeError):
    """The `engine-children` ledger key cannot be resolved (settings home missing or unusable)."""


def owner_key() -> Optional[str]:
    """The ambient owner key from COORDINATOR_ENGINE_CHILD_OWNER, or None when unset or blank (never a self fallback)."""
    value = os.environ.get(OWNER_ENV, "").strip()
    return value or None


def adopt_self_as_owner() -> str:
    """Set COORDINATOR_ENGINE_CHILD_OWNER to this process's `pid:birth` and return that key."""
    pid = os.getpid()
    birth = process_birth(pid)
    key = f"{pid}:{birth:.3f}" if birth is not None else f"{pid}:0"
    os.environ[OWNER_ENV] = key
    return key


def process_birth(pid: int) -> Optional[float]:
    """Create time of live process `pid`; None when it is gone or unreadable."""
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - gone, denied or no psutil all read as "not provably this process"
        return None


def _alive(pid: int) -> bool:
    try:
        import psutil

        if not psutil.pid_exists(pid):
            return False
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:  # noqa: BLE001
        return False


def _safe(owner: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", owner)[:64] or "_"
    if safe == HANDBACKS_FILE.split(".")[0]:
        safe += "_"
    return safe


def ledger_dir() -> Path:
    """`settings_home()/engine-children`; raises EngineChildrenUnavailable naming the key when it cannot resolve."""
    try:
        from coordinator_core._settings_home import settings_home

        return settings_home() / LEDGER_KEY
    except Exception as exc:  # noqa: BLE001
        raise EngineChildrenUnavailable(
            f"settings-home key {LEDGER_KEY!r} unresolvable: {type(exc).__name__}: {exc}"
        ) from exc


def ledger_path(owner: str) -> Path:
    """The owner's ledger file under `ledger_dir()`."""
    return ledger_dir() / f"{_safe(owner)}.jsonl"


def _append_line(path: Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, sort_keys=True) + "\n")


def _read_entries(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("pid"), int):
            out.append(obj)
    return out


def _write_entries(path: Path, entries: list[dict]) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, path)


def _entry(proc: "subprocess.Popen", argv, **where: Any) -> dict:
    birth = process_birth(proc.pid)
    return {
        "pid": proc.pid,
        "birth": birth,
        "argv0": str(list(argv)[0]) if argv else "",
        "at": time.time(),
        **where,
    }


_WIN: Any = None


def _win_api() -> tuple:
    """ctypes bindings for named inheritable Job Objects; cached. Windows only.

    Trap: the child must inherit the job handle; once the parent closes its handle with none left open the named
    job is destroyed and a later reap cannot reach the descendants."""
    global _WIN
    if _WIN is not None:
        return _WIN
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.POINTER(SecurityAttributes), wintypes.LPCWSTR]
    k32.OpenJobObjectW.restype = wintypes.HANDLE
    k32.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    def create(name: str) -> Any:
        sa = SecurityAttributes(ctypes.sizeof(SecurityAttributes), None, True)
        job = k32.CreateJobObjectW(ctypes.byref(sa), name)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        return job

    def open_terminable(name: str) -> Any:
        return k32.OpenJobObjectW(_JOB_TERMINATE, False, name) or None

    def assign(job, proc) -> bool:
        return bool(k32.AssignProcessToJobObject(job, int(proc._handle)))

    def terminate(job) -> bool:
        return bool(k32.TerminateJobObject(job, 1))

    def resume(proc) -> None:
        if ntdll.NtResumeProcess(int(proc._handle)) != 0:
            raise OSError("NtResumeProcess failed")

    _WIN = (create, open_terminable, assign, terminate, resume, k32.CloseHandle)
    return _WIN


def _child_env(env: Optional[Mapping[str, str]]) -> dict:
    out = dict(os.environ if env is None else env)
    out.pop(OWNER_ENV, None)
    return out


def _output_passthrough_kwargs(popen_kw: dict) -> dict:
    """`popen_kw`, with stderr wired on Windows when the caller wired no std stream.

    A no-window child given no std stream writes into its own hidden console; wiring one stream makes
    CPython hand it the parent's handles.
    """
    if sys.platform != "win32" or popen_kw.keys() & {"stdin", "stdout", "stderr"}:
        return popen_kw
    try:
        os.fstat(2)
    except OSError:
        return popen_kw
    return {**popen_kw, "stderr": 2}


def spawn_recorded(argv, owner: Optional[str], *, keep_tree: bool = False, **popen_kw: Any) -> "subprocess.Popen":
    """Spawn `argv` like `subprocess.Popen(argv, **popen_kw)` and record the child under `owner`'s ledger.

    On Windows the child gets no console window unless the caller passes its own `creationflags` or
    `startupinfo`, which win. `owner` None adds nothing else: no ledger write and no job object. A recorded
    child's env never carries COORDINATOR_ENGINE_CHILD_OWNER. Returns the Popen; when the ledger cannot be
    written the child still runs and the Popen carries `engine_child_unrecorded` (the reason), else None.
    With `keep_tree` the caller must end the child with `end_tree`, which also reaches what it left running.
    """
    argv = list(argv)
    proc: Any
    popen_kw = {**no_console_creationflags(), **popen_kw}
    popen_kw = _output_passthrough_kwargs(popen_kw)
    if owner is None:
        proc = subprocess.Popen(argv, creationflags=popen_kw.pop("creationflags", 0), **popen_kw)
        setattr(proc, "engine_child_unrecorded", None)
        return proc
    try:
        path = ledger_path(owner)
    except EngineChildrenUnavailable as exc:
        proc = subprocess.Popen(argv, creationflags=popen_kw.pop("creationflags", 0), **popen_kw)
        setattr(proc, "engine_child_unrecorded", str(exc))
        return proc
    popen_kw["env"] = _child_env(popen_kw.get("env"))
    if sys.platform == "win32":
        proc = _spawn_windows(argv, owner, path, popen_kw, keep_tree)
    else:
        popen_kw["start_new_session"] = True
        proc = subprocess.Popen(argv, creationflags=popen_kw.pop("creationflags", 0), **popen_kw)
        if keep_tree:
            setattr(proc, _TREE_ATTR, proc.pid)
        _record(proc, path, _entry(proc, argv, pgid=proc.pid))
    return proc


_TREE_ATTR = "engine_child_tree"


def end_tree(proc: Any) -> bool:
    """Kill a `keep_tree` child and all it started, also after the child itself exited; False when out of reach
    (no `keep_tree`, no job, already ended)."""
    tree = proc.__dict__.pop(_TREE_ATTR, None)
    if tree is None:
        return False
    if sys.platform == "win32":
        _create, _open, _assign, terminate, _resume, close = _win_api()
        try:
            return terminate(tree)
        finally:
            close(tree)
    try:
        os.killpg(tree, signal.SIGKILL)
    except OSError:
        pass
    return True


def _record(proc: Any, path: Path, entry: dict) -> None:
    try:
        _append_line(path, entry)
        proc.engine_child_unrecorded = None
    except OSError as exc:
        proc.engine_child_unrecorded = f"ledger write failed: {exc}"


def _spawn_windows(argv: list, owner: str, path: Path, popen_kw: dict, keep_tree: bool = False) -> "subprocess.Popen":
    create, _open, assign, _term, resume, close = _win_api()
    popen_kw = _output_passthrough_kwargs(popen_kw)
    flags = int(popen_kw.pop("creationflags", 0))
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    name = f"coordinator-engine-child-{_safe(owner)}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    job = None
    try:
        job = create(name)
    except Exception:  # noqa: BLE001 - no job: plain spawn, recorded by root pid only
        job = None
    if job is None:
        proc = subprocess.Popen(argv, creationflags=flags, **popen_kw)
        _record(proc, path, _entry(proc, argv))
        return proc
    info = popen_kw.get("startupinfo") or subprocess.STARTUPINFO()
    attrs = dict(getattr(info, "lpAttributeList", None) or {})
    attrs["handle_list"] = list(attrs.get("handle_list", [])) + [int(job)]
    info.lpAttributeList = attrs
    popen_kw["startupinfo"] = info
    try:
        proc = subprocess.Popen(argv, creationflags=flags | _CREATE_SUSPENDED, **popen_kw)
    except BaseException:
        close(job)
        raise
    kept = False
    try:
        assigned = assign(job, proc)
        if assigned:
            _record(proc, path, _entry(proc, argv, job_name=name))
        else:
            _record(proc, path, _entry(proc, argv))
        resume(proc)
        if keep_tree and assigned:
            # trap: the child holds the only other handle, so once it exits the job's name no longer opens.
            setattr(proc, _TREE_ATTR, job)
            kept = True
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        if not kept:
            close(job)
    return proc


def record_child(owner: str, proc: "subprocess.Popen") -> bool:
    """Record an already-running Popen under `owner` by root pid and birth (and its own process group on POSIX).

    Returns False when the ledger cannot be resolved or written. A Windows child recorded this way has no job, so a
    reap terminates the root only.
    """
    try:
        path = ledger_path(owner)
        where: dict = {}
        if sys.platform != "win32":
            try:
                if os.getpgid(proc.pid) == proc.pid:
                    where["pgid"] = proc.pid
            except OSError:
                pass
        _append_line(path, _entry(proc, proc.args if isinstance(proc.args, (list, tuple)) else [proc.args], **where))
        return True
    except (EngineChildrenUnavailable, OSError):
        return False


def hand_back(owner: str, pid: int, new_owner: str, verification: Mapping[str, Any]) -> dict:
    """Move `pid` out of `owner`'s ledger to `new_owner` when `verification` positively names that pid and start time.

    `verification` is the receiving service's own reply: a mapping with `pid` equal to `pid` and `birth` (or
    `start_time`) within tolerance of the ledgered birth. Returns `{"ok", "reason", "receipt"}`; a refusal leaves
    the child reapable and writes nothing.
    """
    refuse = lambda reason: {"ok": False, "reason": reason, "receipt": None}  # noqa: E731
    if not new_owner or not isinstance(verification, Mapping) or not verification:
        return refuse("no_verification")
    try:
        path = ledger_path(owner)
        hb_path = ledger_dir() / HANDBACKS_FILE
    except EngineChildrenUnavailable as exc:
        return refuse(str(exc))
    entries = _read_entries(path)
    match = next((e for e in entries if e["pid"] == pid), None)
    if match is None:
        return refuse("not_in_ledger")
    claimed_birth = verification.get("birth", verification.get("start_time"))
    try:
        ok = (
            verification.get("pid") == pid
            and match.get("birth") is not None
            and abs(float(claimed_birth) - float(match["birth"])) <= BIRTH_TOLERANCE_S
        )
    except (TypeError, ValueError):
        ok = False
    if not ok:
        return refuse("verification_does_not_name_pid_and_start_time")
    receipt = {
        "owner": owner,
        "child_pid": pid,
        "birth": match["birth"],
        "new_owner": new_owner,
        "verification": dict(verification),
        "at": time.time(),
    }
    _append_line(hb_path, receipt)
    _write_entries(path, [e for e in entries if e is not match])
    return {"ok": True, "reason": "handed_back", "receipt": receipt}


def _reap_entry(entry: dict) -> dict:
    """Reap one ledger entry; returns `{pid, outcome, ...}` with outcome reaped or skipped."""
    pid = entry["pid"]
    recorded = entry.get("birth")
    live = process_birth(pid)
    if recorded is None:
        return {"pid": pid, "outcome": "skipped", "reason": "birth_unrecorded"}
    if live is not None and abs(live - float(recorded)) > BIRTH_TOLERANCE_S:
        return {"pid": pid, "outcome": "skipped", "reason": "birth_mismatch", "live_birth": live}
    if sys.platform == "win32":
        return _reap_windows(entry, live)
    return _reap_posix(entry, live)


def _reap_windows(entry: dict, live: Optional[float]) -> dict:
    pid, name = entry["pid"], entry.get("job_name")
    _create, open_terminable, _assign, terminate, _resume, close = _win_api()
    if name:
        job = open_terminable(name)
        if job:
            try:
                terminate(job)
            finally:
                close(job)
            return {"pid": pid, "outcome": "reaped", "via": "job"}
    if live is None:
        return {"pid": pid, "outcome": "skipped", "reason": "root_gone_descendants_unreachable"}
    try:
        import psutil

        psutil.Process(pid).kill()
    except Exception as exc:  # noqa: BLE001
        return {"pid": pid, "outcome": "skipped", "reason": f"kill_failed: {exc}"}
    return {"pid": pid, "outcome": "reaped", "via": "root_pid", "descendants_unreachable": bool(name)}


def _reap_posix(entry: dict, live: Optional[float]) -> dict:
    pid, pgid = entry["pid"], entry.get("pgid")
    if live is None or not _alive(pid):
        reason = "root_gone_group_unreachable" if pgid else "root_gone"
        return {"pid": pid, "outcome": "skipped", "reason": reason}
    try:
        killpg = getattr(os, "killpg")
        sigkill = getattr(signal, "SIGKILL")
        if pgid:
            killpg(pgid, signal.SIGTERM)
            deadline = time.monotonic() + _TERM_GRACE_S
            while _alive(pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            try:
                killpg(pgid, sigkill)
            except ProcessLookupError:
                pass
            except PermissionError:
                # macOS: a group holding only an unwaited zombie answers EPERM.
                if _alive(pid):
                    raise
            return {"pid": pid, "outcome": "reaped", "via": "pgid"}
        os.kill(pid, sigkill)
        return {"pid": pid, "outcome": "reaped", "via": "root_pid"}
    except OSError as exc:
        return {"pid": pid, "outcome": "skipped", "reason": f"kill_failed: {exc}"}


def reap_owner(owner: str) -> dict:
    """Terminate the children `owner` recorded (never a process outside its ledger), then delete the ledger file.

    Returns `{owner, reaped: [...], skipped: [...], refused}`. An entry whose root pid now has a different birth is
    skipped and reported, never killed. Handed-back children are no longer in the ledger and survive. Never raises.
    """
    result: dict = {"owner": owner, "reaped": [], "skipped": [], "refused": None}
    try:
        path = ledger_path(owner)
    except EngineChildrenUnavailable as exc:
        result["refused"] = str(exc)
        return result
    for entry in _read_entries(path):
        try:
            outcome = _reap_entry(entry)
        except Exception as exc:  # noqa: BLE001 - one bad entry never strands the rest
            outcome = {"pid": entry["pid"], "outcome": "skipped", "reason": f"error: {exc}"}
        result["reaped" if outcome["outcome"] == "reaped" else "skipped"].append(outcome)
    try:
        path.unlink()
    except OSError:
        pass
    return result
