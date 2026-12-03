"""Local JSON-line transport: private Unix sockets, native Windows named pipes, and file locks.

Windows serves through `PipeServer` (protected current-user-only DACL, remote clients rejected)
and connects through asyncio's Proactor pipe transports, preserving the harness's raw byte
protocol. No TCP listener, shell, authentication framing or extra proxy process is introduced.
Stdlib-only and inert on import.
"""
from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import socket
import stat
import sys
import threading
from pathlib import Path


def is_pipe(endpoint) -> bool:
    return str(endpoint).lower().startswith("\\\\.\\pipe\\")


def endpoint_exists(endpoint) -> bool:
    """Probe a pipe without opening it or sending a liveness frame; filesystem stat off Windows."""
    if not is_pipe(endpoint):
        return os.path.exists(endpoint)
    try:
        import _winapi
        _winapi.WaitNamedPipe(str(endpoint), 1)
        return True
    except OSError as exc:
        return getattr(exc, "winerror", None) in (121, 231)  # an existing busy pipe
    except ImportError:
        return False


def _pipe_call(fn, *args, **kwargs):
    """Give callers the same OSError contract as Unix socket operations."""
    import pywintypes
    try:
        return fn(*args, **kwargs)
    except pywintypes.error as exc:
        raise OSError(exc.winerror, str(exc)) from exc


FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000


class PipeServer:
    """Byte-mode named pipes with a protected DACL granting only the current user access.

    Remote clients are rejected. The default Windows loop serves overlapped handles on its
    completion port. Legacy synchronous reader subclasses use blocking Win32 threads.
    Leading `{"type":"auth"}` frames are consumed.
    """

    def __init__(self, endpoint, handler, limit=1 << 22):
        self.endpoint, self.handler, self.limit = endpoint, handler, limit
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.pending = None
        self.security = self._security()
        self.proactor = getattr(self.loop, "_proactor", None)
        self.accepting = None
        if self.proactor is not None and type(self)._read is PipeServer._read:
            self._accept_overlapped(first=True)
        else:
            self.proactor = None
            self.pending = self._new_pipe()
            threading.Thread(target=self._accept, daemon=True).start()

    @staticmethod
    def _security():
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
        security = pywintypes.SECURITY_ATTRIBUTES()
        security.SECURITY_DESCRIPTOR = sd
        return security

    def _new_pipe(self, flags=0):
        import win32pipe
        return _pipe_call(
            win32pipe.CreateNamedPipe, self.endpoint, win32pipe.PIPE_ACCESS_DUPLEX | flags,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT
            | getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 8),
            win32pipe.PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, self.security)

    def _overlapped_handle(self, first):
        from asyncio.windows_utils import PipeHandle
        import win32file
        flags = win32file.FILE_FLAG_OVERLAPPED | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        return PipeHandle(self._new_pipe(flags).Detach())

    def _accept_overlapped(self, first=False):
        self.pending = self._overlapped_handle(first)
        try:
            self.accepting = self.proactor.accept_pipe(self.pending)
        except BaseException:
            self.pending.close()
            self.pending = None
            raise
        self.accepting.add_done_callback(self._accepted)

    def _accepted(self, future):
        if self.closed:
            if not future.cancelled():
                future.exception()
            return
        handle, self.pending = self.pending, None
        try:
            future.result()
            self._accept_overlapped()
            reader = asyncio.StreamReader(limit=self.limit)
            protocol = asyncio.StreamReaderProtocol(reader, self._serve_stream)
            self.loop._make_duplex_pipe_transport(handle, protocol)
        except asyncio.CancelledError:
            handle.close()
            self.close()
        except (BrokenPipeError, ConnectionResetError):
            handle.close()
            if self.pending is None:
                try:
                    self._accept_overlapped()
                except OSError as exc:
                    self._accept_failed(exc)
        except Exception as exc:
            handle.close()
            self._accept_failed(exc)

    def _accept_failed(self, error):
        self.close()
        self.loop.call_exception_handler({"message": "named pipe accept failed", "exception": error})

    async def _serve_stream(self, stream, writer):
        raw, token, size = bytearray(), None, 0
        try:
            while True:
                chunk = await stream.read(65536)
                size += len(chunk)
                if not chunk or size > self.limit:
                    return
                raw.extend(chunk)
                while b"\n" in raw:
                    first, rest = raw.split(b"\n", 1)
                    frame = json.loads(first)
                    if isinstance(frame, dict) and frame.get("type") == "auth":
                        token, raw = frame.get("token"), rest
                        continue
                    reader = asyncio.StreamReader(limit=self.limit)
                    reader.auth_token = token
                    reader.feed_data(raw)
                    reader.feed_eof()
                    await self.handler(reader, writer)
                    return
        except (OSError, ValueError):
            pass
        finally:
            writer.close()

    def _accept(self):
        import pywintypes
        import win32pipe
        while True:
            handle = self.pending
            try:
                try:
                    win32pipe.ConnectNamedPipe(handle, None)
                except pywintypes.error as exc:
                    if exc.winerror != 535:  # client connected before ConnectNamedPipe
                        raise
                if self.closed:
                    handle.Close()
                    return
                self.pending = self._new_pipe()
                threading.Thread(target=self._read, args=(handle,), daemon=True).start()
            except (OSError, pywintypes.error):
                if not self.closed:
                    self.loop.call_exception_handler({"message": "named pipe accept failed"})
                return

    def _read(self, handle) -> None:
        import win32file
        import pywintypes
        try:
            raw, token = bytearray(), None
            while True:
                raw.extend(win32file.ReadFile(handle, 65536)[1])
                if len(raw) > self.limit:
                    return
                while b"\n" in raw:
                    first, rest = raw.split(b"\n", 1)
                    # Auth headers can be separate writes or share a write with the user frame.
                    parsed = json.loads(first)
                    if isinstance(parsed, dict) and parsed.get("type") == "auth":
                        token, raw = parsed.get("token"), bytearray(rest)
                        continue
                    break
                else:
                    continue
                break
            reader = asyncio.StreamReader(limit=self.limit, loop=self.loop)
            # The handler never sees the consumed auth line, so the token rides on the reader;
            # a face reads it here, and without it every authenticated delivery is refused.
            reader.auth_token = token
            reader.feed_data(bytes(raw))
            reader.feed_eof()

            class Writer:
                def __init__(self):
                    self.pending = bytearray()

                def write(self, data):
                    self.pending.extend(data)

                async def drain(self):
                    data, self.pending = bytes(self.pending), bytearray()
                    if data:
                        await asyncio.to_thread(_pipe_call, win32file.WriteFile, handle, data)

                def close(self):
                    pass

            asyncio.run_coroutine_threadsafe(self.handler(reader, Writer()), self.loop).result()
        except (OSError, ValueError, pywintypes.error):
            pass
        finally:
            handle.Close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.proactor is not None:
            if self.accepting is not None:
                self.accepting.cancel()
            if self.pending is not None:
                self.pending.close()
                self.pending = None
            return
        # Wake the synchronous accept; its thread owns and closes the pending handle.
        import win32file
        import pywintypes
        try:
            handle = win32file.CreateFile(
                self.endpoint,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0, None, win32file.OPEN_EXISTING, 0, None,
            )
            handle.Close()
        except (OSError, pywintypes.error):
            pass


def _remove_stale_socket(endpoint, *, probe_timeout=0.1):
    """Unlink only an unchanged, refused Unix socket. Return whether this call removed it."""
    try:
        before = os.lstat(endpoint)
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(before.st_mode):
        raise FileExistsError(f"local endpoint is not a socket: {endpoint}")
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(probe_timeout)
        try:
            probe.connect(endpoint)
        except ConnectionRefusedError:
            pass
        except FileNotFoundError:
            return False
        else:
            raise FileExistsError(f"local endpoint already has a listener: {endpoint}")
    try:
        after = os.lstat(endpoint)
    except FileNotFoundError:
        return False
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise FileExistsError(f"local endpoint changed during stale check: {endpoint}")
    os.unlink(endpoint)
    return True


async def start_server(callback, endpoint, limit):
    """Bind a harness-compatible endpoint; socket mode is private from creation."""
    if is_pipe(endpoint):
        return PipeServer(endpoint, callback, limit)
    os.makedirs(os.path.dirname(endpoint) or ".", mode=0o700, exist_ok=True)
    _remove_stale_socket(endpoint)
    old = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(callback, path=endpoint, limit=limit)
    finally:
        os.umask(old)
    os.chmod(endpoint, 0o600)
    return server


async def _pipe_exchange(endpoint, data, timeout, reply_timeout):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 22)
    protocol = asyncio.StreamReaderProtocol(reader)
    async with asyncio.timeout(timeout):
        transport, _ = await loop.create_pipe_connection(lambda: protocol, endpoint)
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        try:
            writer.write(data)
            await writer.drain()
            if reply_timeout is None:
                return await reader.readline()
            try:
                return await asyncio.wait_for(reader.readline(), reply_timeout)
            except asyncio.TimeoutError:
                return b""  # harness sessions may accept without a response line
        finally:
            writer.close()


def pipe_exchange(endpoint, data, timeout, reply_timeout=None):
    """One raw newline request/reply, called off the router's event-loop thread.

    Raises OSError off Windows: a pipe address has no route there."""
    if sys.platform != "win32":
        raise OSError(f"Windows pipe endpoint unreachable off Windows: {endpoint}")
    return asyncio.run(_pipe_exchange(endpoint, data, timeout, reply_timeout))


def json_line_roundtrip(endpoint, payload, timeout=40):
    """Send one JSON-line request over UDS or Win32 named pipe and return parsed JSON dict."""
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    if sys.platform == "win32" and str(endpoint).startswith("\\\\"):
        box = {}

        def _run():
            try:
                with open(endpoint, "r+b", buffering=0) as pipe:
                    pipe.write(raw)
                    box["r"] = json.loads(pipe.readline() or b'{"ok":false,"body":"closed"}')
            except Exception as exc:
                box["r"] = {"ok": False, "body": f"transport error: {exc}"}

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout)
        return box.get("r", {"ok": False, "body": "timed out"})
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(str(endpoint))
        s.sendall(raw)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf or b'{"ok":false,"body":"closed"}')


def live_owned_endpoints(state_root, pid_alive_fn, router_endpoint=None) -> set[str]:
    """Return resolved endpoint paths owned by live non-Claude Unimatrix daemons (Agy legs & peer router).

    Used by stale-socket reaping so non-Claude endpoints are never deleted while their owner lives.
    """
    keep = set()
    root = Path(state_root)
    legs_dir = root / "agy-legs"
    if legs_dir.is_dir():
        for rec_path in legs_dir.glob("*.json"):
            try:
                rec = json.loads(rec_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            pid = rec.get("pid")
            ep = rec.get("endpoint")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid_alive_fn(pid) and isinstance(ep, str) and ep:
                keep.add(os.path.realpath(ep))
                keep.add(ep)
    if router_endpoint:
        router_pid_file = root / "router" / "router.pid.json"
        try:
            rrec = json.loads(router_pid_file.read_text(encoding="utf-8"))
            rpid = rrec.get("pid") if isinstance(rrec, dict) else None
        except (OSError, ValueError):
            rpid = None
        if isinstance(rpid, int) and not isinstance(rpid, bool) and pid_alive_fn(rpid):
            keep.add(os.path.realpath(str(router_endpoint)))
            keep.add(str(router_endpoint))
    return keep


def install_stop_handlers(stop):
    """Proactor loops lack add_signal_handler; the main thread's signal API remains usable."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


def lock_file(file, *, windows=None):
    """Take one nonblocking process lock; False means another holder owns it.

    Only contention errnos (EACCES, EAGAIN, EDEADLK) read as held; any other OSError propagates.
    """
    file.seek(0)
    use_windows = sys.platform == "win32" if windows is None else windows
    try:
        if use_windows:
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def unlock_file(file, *, windows=None):
    file.seek(0)
    use_windows = sys.platform == "win32" if windows is None else windows
    if use_windows:
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)
