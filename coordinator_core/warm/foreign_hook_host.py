"""Engine side of the plugin hook hosts: long-lived processes, one per plugin or repo root,
interpreter and lane, per engine.

`submit`, `result` and `start_host` work only inside a warm engine worker and are the only code
that starts a host. Hosts of one engine are recorded under
`<settings home>/state/foreign-hook-hosts/<server pid>-<birth>/<root>-<interpreter and lane>.json`;
the host process itself (`foreign_hook_child`) exits when that server does.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import multiprocessing
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from multiprocessing.connection import Client, answer_challenge, deliver_challenge
from pathlib import Path
from typing import NamedTuple, Optional

import psutil

from coordinator_core._settings_home import settings_home
from coordinator_core.ask_spool.record import pid_create_time, pid_state
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.win_portability import no_console_creationflags

#: Hosts one engine runs at once. A cap below the number of hook roots in use makes each
#: eviction cost a Python start: the busiest box measured had 7, at about 32 MiB resident per
#: host, so 16 is over twice that for about 0.5 GiB (twice it while an engine rolls).
MAX_HOSTS = 16
IDLE_SECS = 30 * 60
#: A started script nobody has asked about for this long is ended: its door was stopped.
ABANDON_SECS = 5.0

#: The harness's hook timeout when a registration gives none.
_EVENT_TIMEOUTS = {"UserPromptSubmit": 30.0, "SessionEnd": 1.5}
_DEFAULT_TIMEOUT = 600.0

NO_ANSWER = b"no answer"
NO_ANSWER_QUEUED = b"no answer: queued"
NO_ANSWER_CAP = b"no answer: host cap"

_CHILD = Path(__file__).with_name("foreign_hook_child.py")
_BIRTH_TOLERANCE_S = 5.0
_STARTUP_GRACE_SECS = 15.0
_STATUS_WAIT_SECS = 0.5
_HANDSHAKE_SECS = 0.5
_CONNECT_SECS = 1.5
#: A call that has not started this long after it was sent is withdrawn.
_QUEUE_SECS = 0.5
#: How long `submit` waits for a started script before it answers `running`.
_REPLY_SECS = 1.0
#: `submit` waits for no script past this: it stays inside the hook lane's budget.
_SUBMIT_SECS = 1.8
#: invariant: every wait of a guard's `submit` or `result` ends by this, so both return within 400 ms.
_GUARD_SECS = 0.35
_GUARD_QUEUE_SECS = 0.15
_GUARD_REPLY_SECS = 0.2
#: invariant: a guard under this is never hosted, as a second, direct run would not fit in its row timeout.
_GUARD_MIN_TIMEOUT = 4.0
#: invariant: sits beside the server folders, never in one: those are deleted with their engine.
_OVERDUE_ROWS = "overdue-guards.jsonl"
_CLOSE_SECS = 0.5
_START_WAIT_SECS = 10.0
_POLL_SECS = 0.02
#: Environment names an interpreter reads only when it starts, so they pick the host.
_STARTUP_NAMES = ("LANG", "LC_ALL", "LC_CTYPE")

_spawned: list = []
_engine_sha: Optional[str] = None


class Answer(NamedTuple):
    """What a host says of one ticket.

    `done` carries the script's `code`, `stdout` and `stderr`. `running`: ask `result` again.
    `not_started`: the script has not run and never will under this ticket; `stderr` names why.
    `lost`: it may have started, and its host is gone.
    `overdue`: guard calls only; the host ended the script at its time limit.
    """

    state: str
    code: Optional[int] = None
    stdout: bytes = b""
    stderr: bytes = b""
    started_host: bool = False


class HookResult(NamedTuple):
    """One `run_hook` call. `code` is None when there was no answer; `stderr` then names why."""

    code: Optional[int]
    stdout: bytes
    stderr: bytes
    started_host: bool


def _in_warm_engine() -> bool:
    from coordinator_core.bash_guards._advisory_dedupe import _in_warm_engine as warm

    return warm()


def _require_warm_engine() -> None:
    if not _in_warm_engine():
        raise RuntimeError("foreign hook hosts run only under a warm engine")


def _server_identity() -> tuple[int, float]:
    """(pid, birth) of the engine server: this process's parent when it is a pool worker."""
    parent = multiprocessing.parent_process()
    pid = parent.pid if parent is not None else os.getpid()
    birth = pid_create_time(pid)
    if birth is None:
        raise OSError(f"engine server {pid} has no readable start time")
    return pid, birth


def _sha() -> str:
    global _engine_sha
    if _engine_sha is None:
        from coordinator_core.warm.client import engine_token

        _engine_sha = engine_token()
    return _engine_sha


def _base_dir() -> Path:
    return settings_home() / "state" / "foreign-hook-hosts"


def _server_dir() -> Path:
    pid, birth = _server_identity()
    return _base_dir() / f"{pid}-{int(birth * 1000)}"


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _path_key(path: str) -> str:
    return _digest(os.path.normcase(os.path.realpath(path)))


def _env_value(env: dict, name: str) -> Optional[str]:
    if os.name != "nt":
        return env.get(name)
    return next((v for k, v in env.items() if k.upper() == name), None)


def _interpreter(named: Optional[str], env: dict, cwd: str) -> Optional[str]:
    """The program the registration names, else `python3` or `python`, as the caller's PATH has it."""
    search = _env_value(env, "PATH") or os.defpath
    for name in (named,) if named else ("python3", "python"):
        if os.path.dirname(name):
            name = os.path.join(cwd, os.path.expanduser(name))
        found = shutil.which(name, path=search)
        if found:
            return os.path.abspath(found)
    return None


def _record_path(folder: Path, root: str, interpreter: str, env: dict, lane: str = "") -> Path:
    startup = sorted(
        (k, v) for k, v in env.items() if k.upper().startswith("PYTHON") or k.upper() in _STARTUP_NAMES
    )
    key = [os.path.normcase(interpreter), startup, *([lane] if lane else [])]
    return folder / f"{_path_key(root)}-{_digest(json.dumps(key))}.json"


def _direct_only(folder: Path, script: str) -> bool:
    """True when a host marked `script`, unchanged since, as one it cannot run again."""
    try:
        stat = os.stat(script)
        stamp = json.loads((folder / "direct-only" / _path_key(script)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return stamp == [stat.st_mtime_ns, stat.st_size]


def _mark_direct_only(folder: Path, script: str) -> None:
    with contextlib.suppress(OSError):
        stat = os.stat(script)
        (folder / "direct-only").mkdir(parents=True, exist_ok=True, mode=0o700)
        (folder / "direct-only" / _path_key(script)).write_text(
            json.dumps([stat.st_mtime_ns, stat.st_size]), encoding="utf-8"
        )


def _read(path: Path) -> Optional[dict]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and "pid" in record else None


def _write(path: Path, record: dict) -> None:
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    for attempt in range(20):
        try:
            os.replace(temp, path)
            return
        except PermissionError:  # Windows: a reader holds the old file
            if attempt == 19:
                raise
            time.sleep(_POLL_SECS)


def _alive(pid: int, birth: Optional[float]) -> bool:
    for proc in list(_spawned):
        if proc.poll() is not None:
            with contextlib.suppress(ValueError):  # another thread removed it
                _spawned.remove(proc)
    if pid_state(pid) is False:
        return False
    current = pid_create_time(pid)
    if current is not None and birth is not None and abs(current - birth) > _BIRTH_TOLERANCE_S:
        return False
    if os.name != "nt":
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.Error:
            return True
    return True


def _record_alive(record: dict) -> bool:
    return _alive(record["pid"], record.get("birth"))


def _wait_gone(record: dict, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while _record_alive(record):
        if time.monotonic() >= end:
            return False
        time.sleep(_POLL_SECS)
    return True


def _left(end: float) -> float:
    return max(0.0, end - time.monotonic())


def _kill(record: dict, wait: float = 5.0) -> bool:
    """Kill a host and everything it started. True once the host is gone, waiting up to `wait`."""
    if _record_alive(record):
        try:
            host = psutil.Process(record["pid"])
            for proc in [*host.children(recursive=True), host]:
                with contextlib.suppress(psutil.Error):
                    proc.kill()
        except psutil.Error:
            pass
    return _wait_gone(record, wait)


class _Timed:
    """A connection whose handshake reads give up at `end`."""

    def __init__(self, conn, end: float) -> None:
        self._conn, self._end = conn, end
        self.send_bytes = conn.send_bytes

    def recv_bytes(self, maxlength: Optional[int] = None) -> bytes:
        if not self._conn.poll(max(0.0, self._end - time.monotonic())):
            raise TimeoutError("foreign hook host handshake")
        return self._conn.recv_bytes(maxlength)


def _connect(record: dict, timeout: float = _HANDSHAKE_SECS) -> object:
    conn = Client(record["address"], record["family"])
    try:
        timed = _Timed(conn, time.monotonic() + timeout)
        key = bytes.fromhex(record["key"])
        answer_challenge(timed, key)
        deliver_challenge(timed, key)
    except BaseException:
        conn.close()
        raise
    return conn


def _receive(conn, seconds: float) -> Optional[dict]:
    """The next message, or None when none came in `seconds`. Raises when the host hung up."""
    if not conn.poll(max(0.0, seconds)):
        return None
    return json.loads(conn.recv_bytes())


def _connect_within(record: dict, end: float) -> object:
    """trap: a busy pipe holds `_connect` past its handshake limit, so it runs on a thread
    here and this returns or raises by `end`."""
    made: list = []
    gave_up = threading.Event()
    lock = threading.Lock()

    def connect() -> None:
        try:
            got: object = _connect(record, _left(end))
        except Exception as exc:  # noqa: BLE001 -- raised again in the caller
            got = exc
        with lock:
            if not gave_up.is_set():
                made.append(got)
                return
        if not isinstance(got, Exception):
            got.close()

    thread = threading.Thread(target=connect, daemon=True)
    thread.start()
    thread.join(_left(end))
    with lock:
        gave_up.set()
    if not made:
        raise TimeoutError("foreign hook host connect")
    if isinstance(made[0], Exception):
        raise made[0]
    return made[0]


def _ask(
    record: dict, request: dict, seconds: float = _STATUS_WAIT_SECS, *, within: bool = False
) -> Optional[dict]:
    """One control request to a listening host; None when it does not answer."""
    end = time.monotonic() + seconds
    try:
        made = _connect_within(record, end) if within else _connect(record, seconds)
        with contextlib.closing(made) as conn:
            conn.send_bytes(json.dumps(request).encode())
            reply = _receive(conn, end - time.monotonic())
            if reply and reply.get("state") == "done":
                conn.send_bytes(b"ack")
            return reply
    except (OSError, EOFError, ValueError, multiprocessing.AuthenticationError):
        return None


def _drop_dead_server_folders(current: Path) -> None:
    for folder in _base_dir().iterdir():
        pid_text, _, birth_text = folder.name.partition("-")
        if folder == current or not (pid_text.isdigit() and birth_text.isdigit()):
            continue
        if not _alive(int(pid_text), int(birth_text) / 1000):
            shutil.rmtree(folder, ignore_errors=True)


def _running(folder: Path) -> list:
    """(path, record) for every live host of this engine; dead hosts' records are removed."""
    live = []
    for path in folder.glob("*.json"):
        record = _read(path)
        if record is not None and _record_alive(record):
            live.append((path, record))
        else:
            path.unlink(missing_ok=True)
    return live


def _close_idle_host(hosts: list, limit: Optional[float] = None) -> bool:
    """Close the least recently used idle host, all within `_CLOSE_SECS`. True once one is gone."""
    end = time.monotonic() + _CLOSE_SECS
    if limit is not None:
        end = min(end, limit)
    idle: list = []

    def status(path: Path, record: dict) -> None:
        reply = _ask(record, {"op": "status"}, _CLOSE_SECS / 2)
        if reply is not None and reply.get("busy") == 0:
            idle.append((reply["last_used"], str(path), path, record))

    threads = [threading.Thread(target=status, args=host, daemon=True) for host in hosts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    for _, _, path, record in sorted(list(idle), key=lambda item: item[:2]):
        left = end - time.monotonic()
        if left <= 0:
            break
        reply = _ask(record, {"op": "close"}, left, within=limit is not None)
        if reply and reply.get("closing"):
            if _wait_gone(record, _left(end) / 2) or _kill(record, 5.0 if limit is None else _left(end)):
                path.unlink(missing_ok=True)
                return True
    return False


def _spawn(root: str, interpreter: str, env: dict, folder: Path, path: Path, lane: str) -> dict:
    server_pid, server_birth = _server_identity()
    if os.name == "nt":
        family = "AF_PIPE"
        address = rf"\\.\pipe\coordinator-foreign-hook-{secrets.token_hex(16)}"
    else:
        family = "AF_UNIX"
        address = os.path.join(tempfile.mkdtemp(prefix="fhh-"), "s")  # mkdtemp is 0700
    key = secrets.token_hex(32)
    config = {
        "root": root,
        "family": family,
        "address": address,
        "key": key,
        "server_pid": server_pid,
        "server_birth": server_birth,
        "idle_secs": IDLE_SECS,
        "abandon_secs": ABANDON_SECS,
        "marks": str(folder / "direct-only"),
        "overdue_rows": str(_base_dir() / _OVERDUE_ROWS),
    }
    kwargs = no_console_creationflags()
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [interpreter, str(_CHILD)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=tempfile.gettempdir(),
        env=env,
        close_fds=True,
        **kwargs,
    )
    _spawned.append(proc)
    try:
        proc.stdin.write(json.dumps(config).encode())
        proc.stdin.close()
        record = {
            "family": family,
            "address": address,
            "key": key,
            "pid": proc.pid,
            "birth": pid_create_time(proc.pid),
            "sha": _sha(),
            "lane": lane,
            "started": time.time(),
        }
        _write(path, record)
    except BaseException:
        proc.kill()
        raise
    return record


def _ensure(
    root: str,
    interpreter: str,
    env: dict,
    end: float,
    *,
    may_close: bool,
    lane: str = "",
    limit: Optional[float] = None,
) -> tuple[Optional[dict], bool]:
    """(record, started) for the host; (None, False) when the cap leaves no room by `end`."""
    folder = _server_dir()
    path = _record_path(folder, root, interpreter, env, lane)
    while True:
        record = _read(path)
        if record is not None and record.get("sha") == _sha() and _record_alive(record):
            return record, False
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with held_lock(folder / "start", timeout=max(0.05, end - time.monotonic())):
            record = _read(path)
            if record is not None and _record_alive(record):
                if record.get("sha") == _sha():
                    return record, False
                if not _kill(record, 5.0 if limit is None else _left(limit)):
                    return None, False
            path.unlink(missing_ok=True)
            _drop_dead_server_folders(folder)
            hosts = _running(folder)
            if len(hosts) < MAX_HOSTS:
                return _spawn(root, interpreter, env, folder, path, lane), True
        if may_close and _close_idle_host(hosts, limit):
            continue
        if not may_close or time.monotonic() >= end:
            return None, False
        time.sleep(_POLL_SECS)


def start_host(
    root: str,
    interpreter: Optional[str] = None,
    env: Optional[dict] = None,
    scripts: Sequence[str] = (),
    *,
    lane: str = "",
) -> bool:
    """Start the host of `root`, `interpreter` and `lane` if none is running, without waiting for
    it to listen. True if started.

    Never closes another host to make room, and starts none when every one of `scripts` is direct-only.
    """
    _require_warm_engine()
    if env is None:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    exe = _interpreter(interpreter, env, str(root))
    if exe is None:
        return False
    if scripts and all(_direct_only(_server_dir(), os.path.abspath(s)) for s in scripts):
        return False
    try:
        _, started = _ensure(
            str(root), exe, env, time.monotonic() + _START_WAIT_SECS, may_close=False, lane=lane
        )
    except LockTimeout:
        return False
    return started


def _discard(record: dict, path: Path, wait: float = 5.0) -> None:
    """Kill a host and remove its record, unless the record already names a successor."""
    if _kill(record, wait):
        current = _read(path)
        if current is not None and current.get("key") == record["key"]:
            path.unlink(missing_ok=True)


def _retire(record: dict, path: Path) -> None:
    """Keep a leaving host findable by `result`, and out of the way of the next `submit`."""
    current = _read(path)
    if current is not None and current.get("key") == record["key"]:
        with contextlib.suppress(OSError):
            os.replace(path, path.with_name(f"{path.stem}.retired-{record['pid']}.json"))


def _connect_until(record: dict, end: float) -> object:
    """A connection to the host, waiting while it starts; None if it is gone or `end` passes."""
    while True:
        try:
            return _connect(record)
        except (OSError, EOFError, multiprocessing.AuthenticationError):
            if not _record_alive(record) or time.monotonic() >= end:
                return None
            time.sleep(_POLL_SECS)


def _done(reply: dict, started_host: bool) -> Answer:
    return Answer(
        "done",
        reply["code"],
        base64.b64decode(reply["stdout"]),
        base64.b64decode(reply["stderr"]),
        started_host,
    )


def _not_started(why: bytes, started_host: bool = False) -> Answer:
    return Answer("not_started", stderr=why, started_host=started_host)


def _overdue(ticket: str) -> bool:
    """True when a host recorded that it ended this ticket's script at its time limit."""
    return (_server_dir() / "tickets" / f"{ticket}.overdue").exists()


def _removed(record: dict, path: Path) -> bool:
    current = _read(path)
    return current is None or current.get("key") != record["key"]


def _converse(
    record: dict,
    path: Path,
    conn,
    payload: bytes,
    ticket: str,
    started_host: bool,
    reply_end: float,
    limit: Optional[float] = None,
) -> Optional[Answer]:
    """Send one call and follow it. None: it did not run, and another host may be tried."""

    def withdraw() -> Optional[dict]:
        request = {"op": "withdraw", "ticket": ticket}
        if limit is None:
            return _ask(record, request)
        return _ask(record, request, _left(limit), within=True)

    try:
        conn.send_bytes(payload)
    except (OSError, ValueError):
        return None  # a partial message is never run
    started = False
    try:
        queue_secs = _QUEUE_SECS if limit is None else min(_GUARD_QUEUE_SECS, _left(limit))
        first = _receive(conn, queue_secs)
        if first is None:
            reply = withdraw()
            if reply is not None and reply.get("withdrawn"):
                # invariant: a guard answers NO_ANSWER_QUEUED only after its whole queue wait.
                cut_short = limit is not None and queue_secs < _GUARD_QUEUE_SECS
                return _not_started(NO_ANSWER if cut_short else NO_ANSWER_QUEUED, started_host)
            # Unconfirmed: it may start yet. A guard's caller starts it directly on `lost`;
            # any other asks `result` which.
            return Answer("running" if limit is None else "lost", started_host=started_host)
        if first.get("type") == "closing":
            _retire(record, path)
            return None
        if first.get("type") != "started":
            return _not_started(b"ticket refused", started_host)
        started = True
        wait = _REPLY_SECS if limit is None else _GUARD_REPLY_SECS
        reply = _receive(conn, min(wait, reply_end - time.monotonic()))
        if reply is None:
            return Answer("running", started_host=started_host)
        if reply.get("retire"):
            _retire(record, path)
        with contextlib.suppress(OSError):
            conn.send_bytes(b"ack")
        return _done(reply, started_host)
    except (OSError, EOFError, ValueError):
        # A host sends "started" before the script's first line, so a host that is gone without
        # having sent it never ran the script.
        gone = _wait_gone(
            record, _STATUS_WAIT_SECS if limit is None else min(_STATUS_WAIT_SECS, _left(limit))
        )
        if started:
            if limit is not None and (gone or _removed(record, path)) and _overdue(ticket):
                return Answer("overdue", started_host=started_host)
            return Answer("lost" if gone else "running", started_host=started_host)
        if gone:
            return None
        reply = withdraw()
        if reply is not None and reply.get("withdrawn"):
            return _not_started(NO_ANSWER_QUEUED if limit is None else NO_ANSWER, started_host)
        return Answer("running" if limit is None else "lost", started_host=started_host)


def submit(
    root: str,
    interpreter: Optional[str],
    script: str,
    args: Sequence[str],
    event: bytes,
    env: dict,
    cwd: str,
    timeout: Optional[float],
    ticket: str,
    *,
    lane: str = "",
    no_direct: bool = False,
    abandon: Optional[float] = None,
    guard: bool = False,
) -> Answer:
    """Hand `script` to its host, to run as `interpreter script.py *args` would, under `ticket`.

    `env` is the script's whole environment. `timeout` is the registration's, in seconds; None takes
    the harness's default for the event. The caller makes `ticket`, unique per call. Returns within
    a few seconds: a script still running is `running`, and `result` has its answer.

    Each `lane` has its own host, so a call in one never queues behind another's; pass the same
    `lane` to `result`. `no_direct` is for a caller with no direct start to fall back on: a script
    that blocks or leaves its host unfit is not marked direct-only. A script that never started
    still is. `abandon` is how long the script may run with nobody asking for it, in seconds;
    None takes `ABANDON_SECS`.

    `guard` is for a hook that can block and has a caller that starts it directly on any miss.
    Returns within 400 ms and never waits for a host that is not listening yet. A `timeout` under
    4 s is `not_started`. The script gets the whole `timeout`; one ended at it is `overdue`. A run
    longer than a third of it makes the script direct-only; a deny marks nothing. Only a call that
    waited out its queue time is `not_started` with `NO_ANSWER_QUEUED`.
    """
    _require_warm_engine()
    started_host = False
    limit = time.monotonic() + _GUARD_SECS if guard else None
    try:
        root, script, env = str(root), os.path.abspath(script), dict(env)
        exe = _interpreter(interpreter, env, str(cwd))
        if exe is None:
            return _not_started(b"no interpreter")
        if timeout is None:
            try:
                name = json.loads(event).get("hook_event_name")
            except (ValueError, AttributeError):
                name = None
            timeout = _EVENT_TIMEOUTS.get(name, _DEFAULT_TIMEOUT)
        if guard and timeout < _GUARD_MIN_TIMEOUT:
            return _not_started(b"timeout under 4 s")
        payload = json.dumps(
            {
                "op": "run",
                "ticket": ticket,
                "script": script,
                "args": list(args),
                "event": base64.b64encode(event).decode(),
                "env": env,
                "cwd": str(cwd),
                "timeout": timeout,
                "no_direct": no_direct,
                "abandon": abandon,
                **({"guard": True} if guard else {}),
            }
        ).encode()
        folder = _server_dir()
        path = _record_path(folder, root, exe, env, lane)
        end = limit if limit is not None else time.monotonic() + _CONNECT_SECS
        reply_end = limit if limit is not None else time.monotonic() + _SUBMIT_SECS
        for attempt in (0, 1):
            if _direct_only(folder, script):
                return _not_started(b"direct only", started_host)
            try:
                record, fresh = _ensure(root, exe, env, end, may_close=True, lane=lane, limit=limit)
            except LockTimeout:
                break
            if record is None:
                return _not_started(NO_ANSWER_CAP, started_host)
            started_host = started_host or fresh
            if limit is None:
                conn = _connect_until(record, end)
            elif fresh:
                break
            else:
                try:
                    conn = _connect_within(record, limit)
                except (OSError, EOFError, multiprocessing.AuthenticationError) as exc:
                    if not _record_alive(record) and time.monotonic() < limit:
                        continue
                    # trap: a timeout may be only this call's short budget, so it condemns no host.
                    if (
                        not isinstance(exc, TimeoutError)
                        and time.time() - record["started"] > _STARTUP_GRACE_SECS
                    ):
                        _discard(record, path, _left(limit))
                    break
            if conn is None:
                if fresh and not _record_alive(record):  # it died at start
                    _mark_direct_only(folder, script)
                    return _not_started(b"direct only", started_host)
                if time.monotonic() < end:
                    continue  # the host is gone: the next pass starts another
                if _record_alive(record) and time.time() - record["started"] > _STARTUP_GRACE_SECS:
                    _discard(record, path)
                break
            with contextlib.closing(conn):
                answer = _converse(record, path, conn, payload, ticket, started_host, reply_end, limit)
            if answer is not None:
                return answer
        return _not_started(NO_ANSWER_QUEUED if limit is None else NO_ANSWER, started_host)
    except Exception as exc:  # noqa: BLE001 -- `_converse` answers for everything after the send
        return _not_started(f"{type(exc).__name__}: {exc}".encode("utf-8", "replace"), started_host)


def result(root: str, ticket: str, *, lane: str = "", guard: bool = False) -> Answer:
    """What became of a ticket `submit` answered `running` in `lane`. Asking keeps the script alive.

    Pass the `guard` given to `submit`: it returns within 400 ms and can answer `overdue`."""
    _require_warm_engine()
    limit = time.monotonic() + _GUARD_SECS if guard else None
    unheard = False
    for path in _server_dir().glob(f"{_path_key(str(root))}-*.json"):
        record = _read(path)
        if record is None or record.get("lane", "") != lane or not _record_alive(record):
            continue
        request = {"op": "result", "ticket": ticket}
        if limit is None:
            reply = _ask(record, request)
        else:
            reply = _ask(record, request, _left(limit), within=True)
        if reply is None:
            unheard = unheard or _record_alive(record)
            continue
        state = reply.get("state")
        if state == "done":
            if reply.get("retire"):
                _retire(record, path)
            return _done(reply, False)
        if state == "running":
            return Answer("running")
        if state == "refused":
            return _not_started(NO_ANSWER_QUEUED)
    if unheard:
        return Answer("running")
    return Answer("overdue" if guard and _overdue(ticket) else "lost")


def run_hook(root: str, script: str, event_bytes: bytes, env: dict, cwd: str, deadline: float) -> HookResult:
    """`submit` and `result` for a caller that waits, until the `time.monotonic()` `deadline`."""
    ticket = secrets.token_hex(16)
    answer = submit(
        root, None, script, (), event_bytes, env, cwd, max(0.0, deadline - time.monotonic()) + 1.0, ticket
    )
    started_host = answer.started_host
    while answer.state == "running" and time.monotonic() < deadline:
        time.sleep(_POLL_SECS)
        answer = result(root, ticket)
    if answer.state == "done":
        return HookResult(answer.code, answer.stdout, answer.stderr, started_host)
    why = NO_ANSWER
    if answer.state == "not_started":
        why = answer.stderr
    return HookResult(None, b"", why, started_host)
