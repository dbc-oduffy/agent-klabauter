#!/usr/bin/env python3
"""agy-side leg: run BY agy (its run_command, backgrounded) so it inherits agy's own
ANTIGRAVITY_CSRF_TOKEN / ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CONVERSATION_ID. The token never
leaves this process: it is not logged, written, or forwarded.

Without a token the leg runs pending (a SessionStart hook has none): it binds the endpoint, appends
each inbound {"text"} to <conv>.queue.jsonl beside the log (0600), and answers {"ok": true,
"queued": true}. A live leg (token present) drains that spool in order through send() before it
binds, keeping any line it could not hand to send() or parse.

Listens on <sock> (an AF_UNIX socket; on Windows a named pipe, owner-only, served from a thread);
each connection carries one JSON line {"text": ...}. The leg POSTs it to the
live language server's SendUserCascadeMessage for agy's own conversation and answers one JSON
line {"ok", "status", "body"}.

The leg exits, unlinking its endpoint, once its agy session is gone: unimatrix-liveness's
agy_session_state reads "dead" (presence lock unheld and $AGY_LEG_PARENT_PID, when set, dead; with no
pid, unheld past the grace after the leg started). A leg with $AGY_LEG_ROUTER_STARTED set exits only
after it has seen the presence lock held and then released; no pid ever ends a leg on a live conversation.
A router-started leg whose conversation never holds the lock exits after ROUTER_UNHELD_MAX_SECS.

Usage (agy runs this): nohup python3 unimatrix-agy-leg.py <sock> > unimatrix-agy-leg.out 2>&1 &
The log path is $AGY_LEG_LOG else <settings home>/unimatrix/agy-legs/<conversation id>.log.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows: the spool is locked through msvcrt on a sidecar file
    fcntl = None
import contextlib
import functools
import importlib.util
import json
import os
import socket
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from pathlib import Path

@functools.lru_cache(maxsize=1)
def _delivery():
    folder = str(Path(__file__).resolve().parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    from _unimatrix import agy_spool
    return agy_spool

LOG = None  # explicit override; None resolves through log_path() at call time
LOG_MAX_BYTES = 1024 * 1024
METHOD = "/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage"


def log_path() -> str:
    """The leg log: the LOG override, else $AGY_LEG_LOG, else <settings home>/unimatrix/agy-legs/<conversation id>.log.

    The default creates its parent directory; an unset settings home raises the roster's MissingSettingsError."""
    explicit = LOG or os.environ.get("AGY_LEG_LOG")
    if explicit:
        return explicit
    legs = _roster().settings_home() / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True, exist_ok=True)
    return str(legs / f"{os.environ.get('ANTIGRAVITY_CONVERSATION_ID') or 'unimatrix-agy-leg'}.log")


def log(*a):
    """Append one line to the leg log; callers pass no token (it is never a log argument)."""
    append_log(log_path(), " ".join(str(x) for x in a))


def append_log(path, message, *, allow_create=None):
    """Append a capped log line, evaluating optional creation permission under the log lock."""
    line = (time.strftime("%H:%M:%S ") + message).encode("utf-8", errors="replace")
    if len(line) >= LOG_MAX_BYTES:
        line = line[:LOG_MAX_BYTES - 1].decode("utf-8", errors="ignore").encode("utf-8")
    line += b"\n"
    with _delivery()._locked(path):
        if allow_create is not None and not os.path.lexists(path):
            if os.path.getsize(f"{path}.lock") > 1 or not allow_create():
                return
        with open(path, "ab") as stream:
            if os.fstat(stream.fileno()).st_size + len(line) > LOG_MAX_BYTES:
                stream.truncate(0)
            stream.write(line)


def mark_child_log_retired(path):
    """Record retirement in the held log lock file, beyond the Windows lock byte."""
    with open(f"{path}.lock", "r+b", buffering=0) as lock:
        lock.seek(1)
        lock.write(b"\x01")


def base_urls():
    """Candidate HTTP bases: the exported LS address first, then the HTTP port override."""
    out = []
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    if addr:
        out.append(addr if "://" in addr else f"http://{addr}")
    if os.environ.get("AGY_LS_HTTP"):
        out.append(f"http://{os.environ['AGY_LS_HTTP']}")
    return out


def send(text):
    """POST `text` into agy's own conversation; the CSRF token is read here and used only as a header."""
    token = os.environ["ANTIGRAVITY_CSRF_TOKEN"]
    conv = os.environ["ANTIGRAVITY_CONVERSATION_ID"]
    body = json.dumps({"cascadeId": conv, "items": [{"text": text}]}).encode()
    last = None
    for base in base_urls():
        req = urllib.request.Request(base.rstrip("/") + METHOD, data=body, method="POST", headers={
            "Content-Type": "application/json", "x-codeium-csrf-token": token, "x-antigravity-csrf-token": token})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = {"ok": True, "status": r.status, "base": base, "body": r.read(2000).decode("utf-8", "replace")}
        except urllib.error.HTTPError as e:
            resp = {"ok": False, "status": e.code, "base": base, "body": e.read(2000).decode("utf-8", "replace")}
        except OSError as e:
            resp = {"ok": False, "status": None, "base": base, "body": str(e)}
        log("send", {k: v for k, v in resp.items()})
        if resp["ok"]:
            return resp
        last = resp
    return last or {"ok": False, "status": None, "body": "no LS address in env"}


def spool_path():
    """The pending-message spool: the AGY_LEG_SPOOL env var, else the conversation's queue.jsonl beside the leg log."""
    return os.environ.get("AGY_LEG_SPOOL") or os.path.join(
        os.path.dirname(os.path.abspath(log_path())), f"{os.environ['ANTIGRAVITY_CONVERSATION_ID']}.queue.jsonl")


SPOOL_MAX_BYTES = 1 << 20
NT_LOCK_TIMEOUT_SECS = 15


@contextlib.contextmanager
def nt_spool_lock(path):
    """Hold an msvcrt byte lock on `<path>.lock`, a sidecar that is never replaced.

    The spool itself cannot carry the lock: drain() os.replace()s it, which Windows refuses while any
    handle is open. Raises TimeoutError when another holder keeps the lock past NT_LOCK_TIMEOUT_SECS.
    """
    import errno
    import msvcrt
    with open(f"{path}.lock", "a+b") as lock:
        deadline = time.monotonic() + NT_LOCK_TIMEOUT_SECS
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"spool lock timed out: {path}") from exc
                time.sleep(0.02)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def doorbell_dir() -> str:
    """`<conv>.doorbell` beside the spool: the doorbell script's drop dir (AGY_LEG_SPOOL moves both)."""
    return os.path.join(os.path.dirname(os.path.abspath(spool_path())),
                        f"{os.environ['ANTIGRAVITY_CONVERSATION_ID']}.doorbell")


def ring(msg_id, text) -> None:
    """Drop `<id>.msg` (temp + os.replace) for an armed doorbell; best effort, the spool line is the backstop."""
    ddir = doorbell_dir()
    try:
        os.makedirs(ddir, exist_ok=True)
        tmp = os.path.join(ddir, f"{msg_id}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"id": msg_id, "text": text}, f)
        os.replace(tmp, os.path.join(ddir, f"{msg_id}.msg"))
    except OSError as e:
        log("ring-failed", str(e))


def _marker_live(path, name, lv) -> bool:
    """True when the `armed.<pid>` marker's pid is alive and, when the marker records a procStart, still has it."""
    try:
        pid = int(name[len("armed."):])
    except ValueError:
        return False
    if not lv.pid_alive(pid):
        return False
    try:
        with open(path, encoding="utf-8") as fh:
            want = json.load(fh).get("procStart")
    except (OSError, ValueError, AttributeError):
        return True  # a legacy pid-only marker
    if want is None:
        return True
    try:
        return lv.proc_start(pid) == want
    except OSError:
        return True


def doorbell_armed() -> bool:
    """True when an `armed.<pid>` marker names a live doorbell process in this conversation's doorbell dir."""
    ddir = doorbell_dir()
    try:
        names = os.listdir(ddir)
    except OSError:
        return False
    lv = _liveness()
    return any(n.startswith("armed.") and _marker_live(os.path.join(ddir, n), n, lv) for n in names)


def enqueue(text) -> str:
    """Append one message to the spool as a single O_APPEND write of one newline-terminated line, then ring.

    The line carries a fresh uuid4-hex id, returned; the doorbell `.msg` shares it. Raises OSError when
    the spool already holds SPOOL_MAX_BYTES, so the sender sees ok:false.
    """
    msg_id = uuid.uuid4().hex
    directory = Path(doorbell_dir())
    directory.mkdir(parents=True, exist_ok=True)
    with _delivery()._locked(directory / "publish"):
        if os.environ.get("AGY_LEG_ROUTER_STARTED"):
            Path(spool_path()).with_suffix(".wake").touch()  # invariant: survives the leg's record, so claim_spool still drains
        _append({"id": msg_id, "text": text})
        ring(msg_id, text)
    return msg_id


def _append(row, path=None) -> None:
    path = path or spool_path()
    line = (json.dumps(row, separators=(",", ":")) + "\n").encode()

    def write(fd):
        if os.fstat(fd).st_size + len(line) > SPOOL_MAX_BYTES:
            raise OSError("spool full")
        os.write(fd, line)

    if fcntl is None:
        with nt_spool_lock(path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            try:
                write(fd)
            finally:
                os.close(fd)
        return
    while True:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # serialises with drain()'s rewrite, which would drop this line
            # A drain that won the lock replaced the file: this fd is the unlinked old inode, so reopen.
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                write(fd)
                return
        finally:
            os.close(fd)


def drain():
    """Hand the spool to send() in order; a line that fails to parse or send stays.

    The drain stops at the first failed send so order holds. Bytes appended while draining survive.
    """
    path = spool_path()
    if not os.path.isfile(path):
        return
    directory = Path(path).parent / (os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "unknown") + ".doorbell")
    with _delivery().delivery_lock(directory):
        _drain_claimed(path, directory)


def _drain_claimed(path, directory):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return
    keep, failed = [], False
    delivered = []
    for line in data.splitlines(keepends=True):
        if failed or not line.strip():
            if line.strip():
                keep.append(line)
            continue
        try:
            row = json.loads(line)
            text = row["text"]
        except (ValueError, KeyError, TypeError):
            keep.append(line)
            continue
        marker = _delivery().delivery_marker(directory, row)
        if _delivery().already_delivered(marker):
            delivered.append(marker)
            continue
        if send(text).get("ok"):
            _delivery().finish_delivery(marker)
            if marker is not None:
                delivered.append(marker)
        else:
            failed = True
            keep.append(line)
    if fcntl is None:
        with nt_spool_lock(path):  # held through os.replace: no append lands in between
            retired = _rewrite_spool(path, data, keep)
    else:
        with open(path, "rb") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)  # held through os.replace: no append lands in between
            retired = _rewrite_spool(path, data, keep)
    if retired:
        _delivery().retire_deliveries(directory, delivered)
        if not keep:
            Path(path).with_suffix(".wake").unlink(missing_ok=True)
    log("drain", {"kept": len(keep)})


def _rewrite_spool(path, data, keep):
    """Replace the spool with the kept lines plus whatever was appended after `data` was read."""
    with open(path, "rb") as g:
        current = g.read()
        if not current.startswith(data):
            return
        rest = current[len(data):]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(b"".join(keep) + rest)
    os.replace(tmp, path)
    return True


PARENT_POLL_SECS = 5.0
_STARTED = None  # time.time() at main() entry: the session's age origin, never this process's start


def _parent_poll_secs() -> float:
    """Seconds between checks that the session still lives; $AGY_LEG_POLL_SECS overrides the default."""
    return float(os.environ.get("AGY_LEG_POLL_SECS") or PARENT_POLL_SECS)


def _liveness() -> "types.ModuleType":
    """The liveness module, loaded via _unimatrix.proc; $AGY_LEG_GRACE_SECS overrides its session grace."""
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
    import importlib
    lv = importlib.import_module("_unimatrix.proc")
    try:
        lv.AGY_SESSION_GRACE_SECONDS = float(os.environ["AGY_LEG_GRACE_SECS"])
    except (KeyError, ValueError):
        pass
    return lv


def _roster():
    """The unimatrix-roster module, loaded on first use."""
    roster = sys.modules.get("unimatrix_roster")
    if roster is None:
        spec = importlib.util.spec_from_file_location(
            "unimatrix_roster", os.path.join(os.path.dirname(os.path.abspath(__file__)), "unimatrix-roster.py"))
        roster = importlib.util.module_from_spec(spec)
        sys.modules["unimatrix_roster"] = roster
        spec.loader.exec_module(roster)
    return roster


_PID_STARTS: dict = {}


def _env_pid(name) -> "int | None":
    """The positive int in the env var `name`, else None."""
    try:
        pid = int(os.environ[name])
    except (KeyError, ValueError):
        return None
    return pid if pid > 0 else None


def _stamp_pid_starts() -> None:
    """Stamp the watched pid's process start so a recycled pid reads dead."""
    pid = _env_pid("AGY_LEG_PARENT_PID")
    if pid is None:
        return
    try:
        _PID_STARTS["AGY_LEG_PARENT_PID"] = _liveness().proc_start(pid)
    except OSError:
        pass


_SEEN_HELD = False
ROUTER_UNHELD_MAX_SECS = 1800


def session_gone() -> bool:
    """True when this conversation's agy session is provably dead.

    liveness's agy_session_state reads the presence lock, the pid in $AGY_LEG_PARENT_PID (matched
    against its stamped start), and the leg's own start time for the grace, so a leg whose
    conversation is live outlives its spawning parent. A router-started leg ($AGY_LEG_ROUTER_STARTED)
    has no grace exit: it reads gone only once it has seen the presence lock held and then released.
    Probes are in-process."""
    global _SEEN_HELD
    if os.environ.get("AGY_LEG_ROUTER_STARTED"):
        if _liveness().agy_presence_held(os.environ.get("ANTIGRAVITY_CONVERSATION_ID")):
            _SEEN_HELD = True
            return False
        return _SEEN_HELD or time.time() - (_STARTED or time.time()) > ROUTER_UNHELD_MAX_SECS
    rec = {"ts": _STARTED or time.time()}
    parent = _env_pid("AGY_LEG_PARENT_PID")
    if parent is not None:
        rec["agy_pid"] = parent
        if _PID_STARTS.get("AGY_LEG_PARENT_PID"):
            rec["agy_proc_start"] = _PID_STARTS["AGY_LEG_PARENT_PID"]
    return _liveness().agy_session_state(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"), rec) == "dead"


def stamp_proc_start():
    """Record this leg's process start in its leg record (`<AGY_LEG_LOG stem>.json`) once the hook has written it.

    The router shows a leg live only when pid and procStart both match. Best effort and idempotent:
    a record not yet written, or rewritten by the hook without the stamp, is retried by the poll loop.
    """
    log_file = os.environ.get("AGY_LEG_LOG")
    if not log_file:
        return
    path = os.path.splitext(log_file)[0] + ".json"
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        if rec.get("pid") != os.getpid() or rec.get("procStart") is not None:
            return
        roster = _roster()
        rec["procStart"] = roster.proc_start(os.getpid())
        roster.write_json_atomic(path, rec)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


_PENDING = True  # set once in main: a pending leg queues every send to its spool


def respond(buf) -> bytes:
    """The one-line JSON answer to one request line: queue it while pending, else hand it to the live turn."""
    try:
        text = json.loads(buf)["text"]
    except (ValueError, KeyError, TypeError):
        return b'{"ok":false,"body":"bad request"}\n'
    if _PENDING:
        try:
            msg_id = enqueue(text)
        except OSError as e:
            return (json.dumps({"ok": False, "body": f"spool error: {e}"}) + "\n").encode()
        if doorbell_armed():
            return (json.dumps({"ok": True, "queued": True, "rung": True, "msg_id": msg_id}) + "\n").encode()
        return (json.dumps({"ok": True, "queued": True, "msg_id": msg_id}) + "\n").encode()
    return (json.dumps(send(text)) + "\n").encode()


def _pipe_security():
    """SECURITY_ATTRIBUTES granting the pipe to the current user only."""
    import pywintypes
    import win32api
    import win32con
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, sid)
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, acl, 0)
    sd.SetSecurityDescriptorControl(win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED)
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    return sa


def serve_pipe(endpoint) -> threading.Thread:
    """Bind the named pipe `endpoint` and serve it from a daemon thread; the thread is returned.

    The first instance exists when this returns, and the next instance is created before a
    connection is served, so a client never meets an endpoint-less gap.
    """
    import pywintypes
    import win32file
    import win32pipe
    security = _pipe_security()

    def new_instance():
        return win32pipe.CreateNamedPipe(
            endpoint, win32pipe.PIPE_ACCESS_DUPLEX,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT
            | getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 8),
            win32pipe.PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, security)

    def serve(h) -> None:
        try:
            buf = b""
            try:
                while not buf.endswith(b"\n"):
                    chunk = win32file.ReadFile(h, 65536)[1]
                    if not chunk:
                        break
                    buf += chunk
                win32file.WriteFile(h, respond(buf))
                win32file.FlushFileBuffers(h)  # disconnecting first would drop the unread answer
            except pywintypes.error:
                pass
        finally:
            try:
                win32pipe.DisconnectNamedPipe(h)
            except pywintypes.error:
                pass
            win32file.CloseHandle(h)

    def accept(h):
        while True:
            try:
                try:
                    win32pipe.ConnectNamedPipe(h, None)
                except pywintypes.error as exc:
                    if exc.winerror != 535:  # ERROR_PIPE_CONNECTED: the client beat ConnectNamedPipe
                        raise
                nxt = new_instance()
            except pywintypes.error as exc:
                log("exit", {"reason": f"pipe accept failed: {exc}"})
                return
            threading.Thread(target=serve, args=(h,), daemon=True).start()
            h = nxt

    t = threading.Thread(target=accept, args=(new_instance(),), daemon=True)
    t.start()
    return t


def _sock_inode(sock):
    try:
        return os.stat(sock).st_ino
    except OSError:
        return None


def _socket_live(sock) -> bool:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(0.2)
    try:
        s.connect(sock)
        return True
    except OSError:
        return False
    finally:
        s.close()


def _bind_unix(sock):
    os.makedirs(os.path.dirname(os.path.abspath(sock)), exist_ok=True)
    if os.path.exists(sock):
        os.unlink(sock)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(sock)
    os.chmod(sock, 0o600)
    srv.listen(4)
    srv.settimeout(_parent_poll_secs())
    return srv, _sock_inode(sock)


def _gone_detail() -> dict:
    """Why session_gone read true: the presence lock and the watched agy pid, for the exit line."""
    detail = {"presence_held": False}
    parent = _env_pid("AGY_LEG_PARENT_PID")
    if parent is not None:
        detail["agy_pid"] = parent
        detail["agy_pid_alive"] = _liveness().pid_alive(parent)
    detail["conversation"] = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    return detail


def _log_gone() -> None:
    log("exit", {"reason": "agy session gone", **_gone_detail()})


def main(sock) -> None:
    global _STARTED, _PENDING
    _STARTED = time.time()
    _stamp_pid_starts()
    _PENDING = pending = not os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    log("start", {"pid": os.getpid(), "ls_address": os.environ.get("ANTIGRAVITY_LS_ADDRESS"),
                  "conversation": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
                  "mode": "pending" if pending else "live"})
    if not os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        sys.exit("missing env: ['ANTIGRAVITY_CONVERSATION_ID']")
    if not pending:
        drain()
    if sys.platform == "win32":
        t = serve_pipe(sock)
        if not pending:
            drain()  # second pass: lines a client queued while the pipe was still binding
        while t.is_alive():
            stamp_proc_start()
            time.sleep(_parent_poll_secs())
            if session_gone():
                _log_gone()
                return
        return
    srv, sock_ino = _bind_unix(sock)
    if not pending:
        drain()  # a pending leg SIGTERMed mid-append can land a line after the first drain
    while True:
        try:
            c, _ = srv.accept()
        except socket.timeout:
            stamp_proc_start()
            if session_gone():
                _log_gone()
                srv.close()
                if sock_ino is None or _sock_inode(sock) == sock_ino:
                    try:
                        os.unlink(sock)
                    except FileNotFoundError:
                        pass
                return
            if sock_ino is not None and _sock_inode(sock) != sock_ino:
                if os.path.exists(sock) and _socket_live(sock):
                    log("exit", {"reason": "endpoint replaced by live listener"})
                    srv.close()
                    return
                log("socket-lost", {"sock": sock})
                srv.close()
                try:
                    srv, sock_ino = _bind_unix(sock)
                except OSError as exc:
                    log("exit", {"reason": f"socket rebind failed: {exc}"})
                    return
            continue
        c.setblocking(True)
        with c:
            c.settimeout(30)
            buf = b""
            try:
                while not buf.endswith(b"\n"):
                    chunk = c.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            except OSError:
                continue
            try:
                c.sendall(respond(buf))
            except OSError:
                pass


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-agy-leg [-h]\nAntigravity leg; usage: unimatrix-agy-leg <session-id> (needs ANTIGRAVITY_CONVERSATION_ID)")
        raise SystemExit(0)
    main(sys.argv[1])
