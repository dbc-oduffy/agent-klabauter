"""Private, same-boot deadline and identity contracts for host-issued submits."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import errno
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from uuid import UUID


MEMBER = "issued-deadline.json"
TEARDOWN_RESERVE_NS = 200_000_000
# Upper bounds only: each wait returns as soon as its condition holds, and a loaded host needs seconds.
_CUSTODIAN_HANDSHAKE_S = 30.0
_SIGTERM_GRACE_S = 0.12
_SIGKILL_WAIT_S = 5.0
_MAX_MEMBER_BYTES = 4096
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CURRENT_DEADLINE: ContextVar["IssuedDeadline | None"] = ContextVar("issued_submit_deadline", default=None)


class DeadlineRefused(ValueError):
    """A private deadline could not be authenticated or is no longer usable."""

    def __init__(self, code: str):
        self.code = f"issued-deadline-{code}"
        super().__init__(self.code)


@cache
def _darwin_clock():
    import ctypes as c

    class Timebase(c.Structure):
        _fields_ = [("numer", c.c_uint32), ("denom", c.c_uint32)]

    system = c.CDLL(None, use_errno=True)
    ticks = system.mach_continuous_time
    ticks.argtypes = []
    ticks.restype = c.c_uint64
    timebase = Timebase()
    system.mach_timebase_info.argtypes = [c.POINTER(Timebase)]
    system.mach_timebase_info.restype = c.c_int
    if system.mach_timebase_info(c.byref(timebase)) or not (timebase.numer and timebase.denom):
        raise OSError("invalid Darwin clock timebase")

    boot = c.create_string_buffer(37)
    size = c.c_size_t(len(boot))
    sysctl = system.sysctlbyname
    sysctl.argtypes = [c.c_char_p, c.c_void_p, c.POINTER(c.c_size_t), c.c_void_p, c.c_size_t]
    sysctl.restype = c.c_int
    if sysctl(b"kern.bootsessionuuid", boot, c.byref(size), None, 0) or size.value != len(boot):
        raise OSError("Darwin boot identity unavailable")
    return str(UUID(boot.value.decode("ascii"))), ticks, timebase.numer, timebase.denom


def boot_clock() -> tuple[str, int]:
    """Return Darwin boot UUID and continuous nanoseconds, including time asleep."""
    if sys.platform != "darwin":
        raise DeadlineRefused("clock-unavailable")
    try:
        boot_id, ticks, numer, denom = _darwin_clock()
        return boot_id, ticks() * numer // denom
    except (AttributeError, OSError, ValueError) as exc:
        raise DeadlineRefused("clock-unavailable") from exc


def request_digest(params: dict) -> str:
    """Digest the canonical HostSubmit request before adding derived caller fields."""
    encoded = json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class IssuedDeadline:
    """Host-selected approval carried unchanged across the issued submit path."""

    allocation_id: str
    request_sha256: str
    boot_id: str
    expires_ns: int

    def __post_init__(self):
        if (not isinstance(self.allocation_id, str) or not _ID.fullmatch(self.allocation_id)
                or not isinstance(self.request_sha256, str) or not _DIGEST.fullmatch(self.request_sha256)
                or type(self.expires_ns) is not int or not 0 < self.expires_ns < 2**64):
            raise DeadlineRefused("invalid")
        try:
            if not isinstance(self.boot_id, str) or str(UUID(self.boot_id)) != self.boot_id:
                raise ValueError("expected canonical boot UUID")
        except ValueError as exc:
            raise DeadlineRefused("invalid") from exc

    def remaining_ns(self) -> int:
        """Return remaining launch time or raise a typed cutoff refusal."""
        boot_id, now = boot_clock()
        if self.boot_id != boot_id:
            raise DeadlineRefused("wrong-boot")
        remaining = self.expires_ns - now
        if remaining <= 0:
            raise DeadlineRefused("expired")
        return remaining

    def remaining_s(self) -> float:
        return self.remaining_ns() / 1_000_000_000

    def work_remaining_s(self, reserve_ns: int = TEARDOWN_RESERVE_NS) -> float:
        remaining = self.remaining_ns()
        reserved = min(reserve_ns, remaining // 2)
        return max(0.001, (remaining - reserved) / 1_000_000_000)


def _unique_members(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise DeadlineRefused("invalid")
    return result


def approval_from_fd(fd: int) -> IssuedDeadline:
    if type(fd) is not int or fd < 3:
        raise DeadlineRefused("invalid-approval-fd")
    import fcntl

    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
                raise DeadlineRefused("invalid-approval-fd")
            data = os.pread(stream.fileno(), _MAX_MEMBER_BYTES + 1, 0)
    except OSError as exc:
        raise DeadlineRefused("invalid-approval-fd") from exc
    if len(data) > _MAX_MEMBER_BYTES:
        raise DeadlineRefused("invalid")
    try:
        return IssuedDeadline(**json.loads(data, object_pairs_hook=_unique_members))
    except DeadlineRefused:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise DeadlineRefused("invalid") from exc


def snapshot_at(directory_fd: int, *, approved: IssuedDeadline | None,
                request_sha256: str) -> IssuedDeadline | None:
    """Read the private member under a trusted open directory. Approval comes from the host."""
    try:
        directory = os.fstat(directory_fd)
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
                or directory.st_mode & 0o077):
            raise DeadlineRefused("private-directory-required")
        try:
            fd = os.open(MEMBER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError as exc:
            if approved is None:
                return None
            raise DeadlineRefused("missing") from exc
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or not info.st_mode & stat.S_IRUSR):
                raise DeadlineRefused("private-member-required")
            data = stream.read(_MAX_MEMBER_BYTES + 1)
    except (AttributeError, NotImplementedError, OSError) as exc:
        raise DeadlineRefused("unreadable") from exc
    if approved is None:
        raise DeadlineRefused("unexpected-member")
    if len(data) > _MAX_MEMBER_BYTES:
        raise DeadlineRefused("invalid")
    try:
        bound = IssuedDeadline(**json.loads(data, object_pairs_hook=_unique_members))
    except DeadlineRefused:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise DeadlineRefused("invalid") from exc
    if bound != approved or bound.request_sha256 != request_sha256:
        raise DeadlineRefused("binding-mismatch")
    bound.remaining_ns()
    return bound


@dataclass(frozen=True)
class QualifiedFire:
    """Exact identity shared by the durable reservation and its terminal witness."""

    allocation_id: str
    run_id: str
    script_sha256: str
    fire_id: str

    def __post_init__(self):
        if (any(not isinstance(value, str) or not _ID.fullmatch(value)
                for value in (self.allocation_id, self.run_id, self.fire_id))
                or not isinstance(self.script_sha256, str) or not _DIGEST.fullmatch(self.script_sha256)):
            raise DeadlineRefused("invalid-fire-binding")


@dataclass(frozen=True)
class TerminalWitness:
    """Custody owner's evidence for a single qualified fire."""

    fire: QualifiedFire
    outcome: str
    evidence: str

    def __post_init__(self):
        if (not isinstance(self.fire, QualifiedFire)
                or self.outcome not in ("verified-not-started", "verified-gone", "incomplete")
                or not isinstance(self.evidence, str) or not self.evidence.strip()):
            raise DeadlineRefused("invalid-terminal-witness")

    @property
    def verified(self) -> bool:
        """Whether the custody owner positively reconciled the exact fire."""
        return self.outcome != "incomplete"


def parse_issued_deadline(raw: object) -> IssuedDeadline:
    if isinstance(raw, IssuedDeadline):
        return raw
    if not isinstance(raw, dict):
        raise DeadlineRefused("invalid")
    try:
        return IssuedDeadline(**raw)
    except DeadlineRefused:
        raise
    except (TypeError, ValueError) as exc:
        raise DeadlineRefused("invalid") from exc


@contextmanager
def bind_issued_deadline(deadline: IssuedDeadline | None):
    token = _CURRENT_DEADLINE.set(deadline)
    try:
        yield deadline
    finally:
        _CURRENT_DEADLINE.reset(token)


def current_issued_deadline() -> IssuedDeadline | None:
    return _CURRENT_DEADLINE.get()


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_fsync(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _fsync_dir(path.parent)
    finally:
        Path(temp).unlink(missing_ok=True)


def _atomic_link_binding(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError as exc:
            try:
                existing = json.loads(path.read_bytes())
            except (OSError, ValueError) as read_exc:
                raise DeadlineRefused("binding-mismatch") from read_exc
            if not isinstance(existing, dict) or existing.get("issued_deadline") != value["issued_deadline"]:
                raise DeadlineRefused("binding-mismatch") from exc
        else:
            _fsync_dir(path.parent)
    finally:
        Path(temp).unlink(missing_ok=True)


def _normalized_worktree(repo_root: str | Path) -> str:
    resolved = Path(os.path.realpath(repo_root))
    return str(resolved.parent if resolved.name == ".git" else resolved)


def _issued_runs_dir() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "state" / "issued-runs"


def _run_binding_path(repo_root: str | Path, run_id: str) -> Path:
    digest = hashlib.sha256(_canonical_json([_normalized_worktree(repo_root), run_id])).hexdigest()
    return _issued_runs_dir() / "by-run" / f"{digest}.json"


def _script_binding_path(script_path: str | Path) -> Path:
    digest = hashlib.sha256(os.path.realpath(script_path).encode("utf-8")).hexdigest()
    return _issued_runs_dir() / "by-script" / f"{digest}.json"


def bind_issued_run(
    repo_root: str | Path, run_id: str, script_path: str | Path, deadline: IssuedDeadline
) -> None:
    worktree = _normalized_worktree(repo_root)
    script = Path(script_path)
    real_script = os.path.realpath(Path(worktree) / script if not script.is_absolute() else script)
    payload = {
        "run_id": run_id,
        "repo_root": worktree,
        "script_path": real_script,
        "issued_deadline": asdict(deadline),
    }
    _atomic_link_binding(_run_binding_path(worktree, run_id), payload)
    _atomic_link_binding(_script_binding_path(real_script), payload)


def issued_run_binding(
    repo_root: str | Path | None = None,
    *,
    run_id: str | None = None,
    script_path: str | Path | None = None,
) -> IssuedDeadline | None:
    candidates: list[Path] = []
    if repo_root is not None and isinstance(run_id, str) and run_id.strip():
        candidates.append(_run_binding_path(repo_root, run_id.strip()))
    if isinstance(script_path, (str, Path)) and str(script_path).strip():
        script = Path(script_path)
        if not script.is_absolute() and repo_root is not None:
            script = Path(_normalized_worktree(repo_root)) / script
        candidates.append(_script_binding_path(script))
    found: IssuedDeadline | None = None
    for path in candidates:
        try:
            raw = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise DeadlineRefused("unreadable") from exc
        if not isinstance(raw, dict) or "issued_deadline" not in raw:
            raise DeadlineRefused("invalid")
        parsed = parse_issued_deadline(raw["issued_deadline"])
        if found is not None and parsed != found:
            raise DeadlineRefused("binding-mismatch")
        found = parsed
    return found


@cache
def _darwin_proc_api():
    import ctypes as c

    system = c.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    words_t = c.c_uint32 * 8
    pidinfo = system.proc_pidinfo
    pidinfo.argtypes = (c.c_int, c.c_int, c.c_uint64, c.c_void_p, c.c_int)
    pidinfo.restype = c.c_int
    task_name = system.task_name_for_pid
    task_name.argtypes = (c.c_uint32, c.c_int, c.POINTER(c.c_uint32))
    task_name.restype = c.c_int
    task_info = system.task_info
    task_info.argtypes = (c.c_uint32, c.c_int, c.c_void_p, c.POINTER(c.c_uint32))
    task_info.restype = c.c_int
    dealloc = system.mach_port_deallocate
    dealloc.argtypes = (c.c_uint32, c.c_uint32)
    dealloc.restype = c.c_int
    sig_tok = getattr(system, "proc_signal_with_audittoken", None)
    if sig_tok is not None:
        sig_tok.argtypes = (c.POINTER(words_t), c.c_int)
        sig_tok.restype = c.c_int
    return c, system, words_t, pidinfo, task_name, task_info, dealloc, sig_tok


def darwin_unique_identity(pid: int) -> tuple[int, int] | None:
    if sys.platform != "darwin" or type(pid) is not int or pid <= 1:
        return None
    try:
        c, _, _, pidinfo, _, _, _, _ = _darwin_proc_api()
        buf = c.create_string_buffer(56)
        c.set_errno(0)
        if pidinfo(pid, 17, 0, buf, len(buf)) != len(buf):
            return None
        unique_id, _parent, version = struct.unpack_from("=QQI", buf, 16)
        return int(unique_id), int(version)
    except (AttributeError, OSError):
        return None


def _darwin_signal_exact(pid: int, recorded_unique: int | None, sig: int) -> bool:
    if sys.platform != "darwin" or recorded_unique is None:
        return False
    identity_before = darwin_unique_identity(pid)
    if identity_before is None or identity_before[0] != recorded_unique:
        return False
    try:
        c, system, words_t, _, task_name, task_info, dealloc, sig_tok = _darwin_proc_api()
        if sig_tok is None:
            return False
        self_task = c.c_uint32.in_dll(system, "mach_task_self_").value
        port = c.c_uint32()
        if task_name(self_task, pid, c.byref(port)) != 0:
            return False
        try:
            words = words_t()
            count = c.c_uint32(len(words))
            if task_info(port.value, 15, c.byref(words), c.byref(count)) != 0:
                return False
            identity_after = darwin_unique_identity(pid)
            if (identity_after != identity_before or count.value != len(words)
                    or words[5] != pid or (recorded_unique, words[7]) != identity_after):
                return False
            return sig_tok(c.byref(words), sig) == 0
        finally:
            dealloc(self_task, port.value)
    except (AttributeError, OSError):
        return False


def _pid_birth(pid: int) -> float | None:
    import psutil

    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return proc.create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _same_process_alive(pid: int, unique_id: int | None, birth: float | None) -> bool:
    import psutil

    if type(pid) is not int or pid <= 1 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        now_birth = proc.create_time()
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        now_birth = None
    if sys.platform == "darwin" and unique_id is not None:
        ident = darwin_unique_identity(pid)
        return ident is not None and ident[0] == unique_id
    if birth is None or now_birth is None:
        return False
    return abs(now_birth - birth) <= 1.0


def _pgid_alive(pgid: int) -> bool:
    if os.name != "posix" or type(pgid) is not int or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def record_owned_subsession(artifact_dir: str | Path, pid: int) -> None:
    if type(pid) is not int or pid <= 1:
        return
    ident = darwin_unique_identity(pid)
    entry = {
        "pid": pid,
        "birth": _pid_birth(pid),
        "unique_id": ident[0] if ident else None,
        "pgid": os.getpgid(pid) if os.name == "posix" else None,
    }
    path = Path(artifact_dir) / "owned-subsessions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")


def _owned_subsessions(artifacts: Path) -> list[dict]:
    path = artifacts / "owned-subsessions.jsonl"
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _terminate_exact_entry(entry: dict, sig: int) -> None:
    pid = entry.get("pid")
    unique_id = entry.get("unique_id")
    birth = entry.get("birth")
    if not _same_process_alive(pid, unique_id, birth):
        return
    if _darwin_signal_exact(pid, unique_id, sig):
        return
    if _same_process_alive(pid, unique_id, birth):
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _teardown_owned_group(
    pgid: int | None, worker_entry: dict | None, subsessions: list[dict], *, reap=None
) -> bool:
    targets = ([worker_entry] if worker_entry else []) + list(subsessions)
    for sig, wait_s in ((signal.SIGTERM, _SIGTERM_GRACE_S), (signal.SIGKILL, _SIGKILL_WAIT_S)):
        if reap is not None:
            reap()
        if os.name == "posix" and isinstance(pgid, int) and pgid > 1 and _pgid_alive(pgid):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        for item in targets:
            if os.name == "posix" and isinstance(item.get("pgid"), int) and item["pgid"] > 1 and item["pgid"] != pgid:
                try:
                    os.killpg(item["pgid"], sig)
                except OSError:
                    pass
            _terminate_exact_entry(item, sig)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if reap is not None:
                reap()
            group_live = os.name == "posix" and isinstance(pgid, int) and pgid > 1 and _pgid_alive(pgid)
            item_live = any(_same_process_alive(t.get("pid"), t.get("unique_id"), t.get("birth")) for t in targets)
            if not group_live and not item_live:
                return True
            time.sleep(0.005)
    if reap is not None:
        reap()
    group_live = os.name == "posix" and isinstance(pgid, int) and pgid > 1 and _pgid_alive(pgid)
    item_live = any(_same_process_alive(t.get("pid"), t.get("unique_id"), t.get("birth")) for t in targets)
    return not group_live and not item_live


def read_terminal_witness(artifacts_or_record: str | Path) -> TerminalWitness | None:
    target = Path(artifacts_or_record)
    path = target / "terminal-witness.json" if target.is_dir() else target
    try:
        raw = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise DeadlineRefused("invalid-terminal-witness") from exc
    if not isinstance(raw, dict):
        raise DeadlineRefused("invalid-terminal-witness")
    return TerminalWitness(
        QualifiedFire(**raw["fire"]),
        raw["outcome"],
        raw["evidence"],
    )


def reconcile_issued_fire(artifacts: Path, record_path: Path | None = None) -> TerminalWitness | None:
    existing = read_terminal_witness(artifacts)
    if existing is not None and existing.verified:
        return existing
    owner_path = artifacts / "custody-owner.json"
    try:
        owner = json.loads(owner_path.read_bytes())
    except FileNotFoundError:
        return existing
    except (OSError, ValueError):
        return existing
    fire_identity = QualifiedFire(**owner["fire"])
    worker = owner.get("worker") or {}
    pgid = worker.get("pgid")
    gone = _teardown_owned_group(pgid, worker, _owned_subsessions(artifacts))
    started = (artifacts / "execution.guard").exists() or (artifacts / "start").exists()
    if not gone:
        witness = TerminalWitness(fire_identity, "incomplete", "owned process group or subsession survived SIGKILL")
    elif not started:
        witness = TerminalWitness(fire_identity, "verified-not-started", "start gate never opened and worker group is gone")
    else:
        witness = TerminalWitness(fire_identity, "verified-gone", "exact worker process group and subsessions reconciled gone")
    _atomic_write_fsync(
        artifacts / "terminal-witness.json",
        {"fire": asdict(witness.fire), "outcome": witness.outcome, "evidence": witness.evidence},
    )
    if record_path is not None and record_path.is_file():
        _stamp_reconciled_record(record_path, witness)
    return witness


def _stamp_reconciled_record(record_path: Path, witness: TerminalWitness, reason: str | None = None) -> None:
    from coordinator_core.ops.workflow_fire import fire as fire_mod

    try:
        current = fire_mod._read_record(record_path)
    except OSError:
        return
    if not isinstance(current, dict):
        return
    updated = dict(current)
    updated["terminal_witness"] = {
        "fire": asdict(witness.fire),
        "outcome": witness.outcome,
        "evidence": witness.evidence,
    }
    if updated.get("state") != "exited":
        now = time.time()
        not_started = witness.outcome == "verified-not-started"
        updated.update(
            state="exited",
            exit_code=1,
            ended_at=now,
            status_checked_at=now,
            execution_started=False if not_started else updated.get("execution_started"),
            outcome="failed",
            error=updated.get("error") or reason or "issued-deadline-expired",
            outcome_basis="issued custodian reconciled fire",
            notify_owner_released=True,
            _annotation_version=fire_mod._ANNOTATION_VERSION,
        )
        try:
            from coordinator_core.ops.workflow_fire.headless import _release_admission

            _release_admission(updated)
        except Exception:
            pass
    try:
        from coordinator_core.ops.workflow_fire.headless import _save_record

        _save_record(record_path, updated)
    except Exception:
        try:
            fire_mod._write_record(record_path, updated)
        except OSError:
            pass


class CustodiedWorker:
    def __init__(self, *, pid: int, pid_birth: float | None, unique_id: int | None,
                 owner_sock: socket.socket, artifacts: Path, record_path: Path):
        self.pid = pid
        self.pid_birth = pid_birth
        self.unique_id = unique_id
        self._owner_sock = owner_sock
        self._artifacts = artifacts
        self._record_path = record_path
        self._released = False

    def release_gate(self) -> None:
        if not self._released:
            self._owner_sock.sendall(b"G")
            self._owner_sock.close()
            self._released = True

    def abort_before_gate(self) -> None:
        if not self._released:
            try:
                self._owner_sock.sendall(b"A")
            except OSError:
                pass
            self._owner_sock.close()
            self._released = True

    def poll(self) -> int | None:
        for candidate, key in ((self._artifacts / "process.json", "exit_code"),
                               (self._artifacts / "terminal-witness.json", "worker_returncode")):
            try:
                data = json.loads(candidate.read_bytes())
                if type(data.get(key)) is int:
                    return data[key]
            except (OSError, ValueError):
                pass
        if _same_process_alive(self.pid, self.unique_id, self.pid_birth):
            return None
        deadline = time.monotonic() + 0.05
        while time.monotonic() < deadline:
            for candidate, key in ((self._artifacts / "process.json", "exit_code"),
                                   (self._artifacts / "terminal-witness.json", "worker_returncode")):
                try:
                    data = json.loads(candidate.read_bytes())
                    if type(data.get(key)) is int:
                        return data[key]
                except (OSError, ValueError):
                    pass
            time.sleep(0.005)
        return 1

    def kill(self) -> None:
        self.abort_before_gate()
        reconcile_issued_fire(self._artifacts, self._record_path)

    def wait(self, timeout: float | None = None) -> int:
        code = self.poll()
        return 1 if code is None else code


def launch_issued_custodian(
    *,
    qualified: QualifiedFire,
    deadline: IssuedDeadline,
    command: list[str],
    cwd: str | Path,
    env: dict[str, str],
    log_path: Path,
    artifacts: Path,
    record_path: Path,
    spawn_fn,
) -> CustodiedWorker:
    deadline.remaining_ns()
    spec_path = artifacts / "custodian-spec.json"
    _atomic_write_fsync(
        spec_path,
        {
            "qualified_fire": asdict(qualified),
            "issued_deadline": asdict(deadline),
            "command": list(command),
            "cwd": str(cwd),
            "log_path": str(log_path),
            "record_path": str(record_path),
        },
    )
    owner_sock, lease_sock = socket.socketpair()
    try:
        custodian_cmd = [
            sys.executable, "-P", "-m", "coordinator_core.ops.workflow_fire.issued_deadline",
            "--custodian", str(lease_sock.fileno()), str(artifacts),
        ]
        spawn_fn(custodian_cmd, cwd=str(cwd), env=env, pass_fds=(lease_sock.fileno(),) if os.name == "posix" else ())
    except BaseException:
        owner_sock.close()
        raise
    finally:
        lease_sock.close()
    owner_sock.settimeout(_CUSTODIAN_HANDSHAKE_S)
    try:
        raw_line = b""
        while b"\n" not in raw_line and len(raw_line) < 8192:
            chunk = owner_sock.recv(1024)
            if not chunk:
                break
            raw_line += chunk
        prepared = json.loads(raw_line.splitlines()[0].decode("utf-8")) if raw_line else {}
    except BaseException:
        owner_sock.close()
        raise
    if not prepared.get("started"):
        owner_sock.close()
        code = str(prepared.get("refused") or "custodian-refused").removeprefix("issued-deadline-")
        raise DeadlineRefused(code)
    return CustodiedWorker(
        pid=int(prepared["pid"]),
        pid_birth=prepared.get("pid_birth"),
        unique_id=prepared.get("unique_id"),
        owner_sock=owner_sock,
        artifacts=artifacts,
        record_path=record_path,
    )


def _custodian_run(lease_fd: int, artifacts: Path) -> int:
    spec = json.loads((artifacts / "custodian-spec.json").read_bytes())
    qualified = QualifiedFire(**spec["qualified_fire"])
    deadline = parse_issued_deadline(spec["issued_deadline"])
    record_path = Path(spec["record_path"])
    log_path = Path(spec["log_path"])
    from coordinator_core.ops.workflow_fire.headless import _spawn_worker

    with ExitStack() as stack:
        lease = stack.enter_context(socket.socket(fileno=lease_fd))
        try:
            deadline.remaining_ns()
        except DeadlineRefused as exc:
            witness = TerminalWitness(qualified, "verified-not-started", f"refused before worker spawn: {exc.code}")
            _atomic_write_fsync(
                artifacts / "terminal-witness.json",
                {"fire": asdict(qualified), "outcome": witness.outcome, "evidence": witness.evidence,
                 "reason": exc.code, "worker_returncode": 1},
            )
            lease.sendall((json.dumps({"started": False, "refused": exc.code}) + "\n").encode("utf-8"))
            return 0
        with log_path.open("ab") as log_out:
            worker = _spawn_worker(spec["command"], cwd=spec["cwd"], env=dict(os.environ), stdout=log_out)
        ident = darwin_unique_identity(worker.pid)
        worker_entry = {
            "pid": worker.pid,
            "birth": _pid_birth(worker.pid),
            "unique_id": ident[0] if ident else None,
            "pgid": worker.pid if os.name == "posix" else None,
        }
        owner_doc = {
            "fire": asdict(qualified),
            "issued_deadline": asdict(deadline),
            "worker": worker_entry,
            "custodian": {"pid": os.getpid(), "birth": _pid_birth(os.getpid())},
        }
        _atomic_write_fsync(artifacts / "custody-owner.json", owner_doc)
        lease.sendall((json.dumps({
            "started": True,
            "pid": worker.pid,
            "pid_birth": worker_entry["birth"],
            "unique_id": worker_entry["unique_id"],
            "pgid": worker_entry["pgid"],
        }) + "\n").encode("utf-8"))

        def wait_before_gate() -> str:
            try:
                rem_s = deadline.remaining_s()
            except DeadlineRefused as exc:
                return exc.code
            ready = select.select([lease], [], [], rem_s)[0]
            if not ready:
                return "issued-deadline-expired"
            cmd = lease.recv(1)
            if cmd == b"G":
                try:
                    deadline.remaining_ns()
                except DeadlineRefused as exc:
                    return exc.code
                return "released"
            return "caller-aborted-before-gate"

        gate_state = wait_before_gate()
        if gate_state != "released":
            (artifacts / "start").unlink(missing_ok=True)
            gone = _teardown_owned_group(
                worker_entry["pgid"], worker_entry, _owned_subsessions(artifacts), reap=worker.poll
            )
            try:
                worker.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=_SIGKILL_WAIT_S)
            outcome = "incomplete" if not gone else "verified-not-started"
            witness = TerminalWitness(qualified, outcome, f"pre-gate {gate_state}")
            _atomic_write_fsync(
                artifacts / "terminal-witness.json",
                {"fire": asdict(qualified), "outcome": witness.outcome, "evidence": witness.evidence,
                 "reason": gate_state, "worker_returncode": worker.returncode if worker.returncode is not None else 1},
            )
            _stamp_reconciled_record(record_path, witness, reason=gate_state)
            return 0

        reason = "driver-exited"
        kq = select.kqueue() if hasattr(select, "kqueue") else None
        if kq is not None:
            stack.callback(kq.close)
            try:
                kq.control([select.kevent(
                    worker.pid, filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT,
                )], 0, 0)
            except ProcessLookupError:
                pass
        while worker.poll() is None:
            try:
                rem_s = deadline.remaining_s()
            except DeadlineRefused as exc:
                reason = exc.code
                break
            if kq is not None:
                kq.control(None, 1, min(rem_s, 0.25))
            else:
                time.sleep(min(rem_s, 0.02))

        gone = _teardown_owned_group(
            worker_entry["pgid"], worker_entry, _owned_subsessions(artifacts), reap=worker.poll
        )
        if worker.poll() is None:
            try:
                worker.kill()
            except OSError:
                pass
        try:
            worker.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            gone = False
        outcome = "verified-gone" if gone else "incomplete"
        witness = TerminalWitness(qualified, outcome, f"post-gate {reason}")
        _atomic_write_fsync(
            artifacts / "terminal-witness.json",
            {"fire": asdict(qualified), "outcome": witness.outcome, "evidence": witness.evidence,
             "reason": reason, "worker_returncode": worker.returncode if worker.returncode is not None else 1},
        )
        _stamp_reconciled_record(record_path, witness, reason=reason if reason != "driver-exited" else None)
        return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--custodian":
        raise SystemExit(_custodian_run(int(sys.argv[2]), Path(sys.argv[3])))
    raise SystemExit(2)
