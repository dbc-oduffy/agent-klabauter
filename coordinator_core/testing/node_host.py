"""One long-lived node process that runs scripts in worker threads, standing in for `node ...` runs.

The host needs node 22.15, 23.5 or newer (`Module.registerHooks`). On an older one every request runs
as its own process."""

from __future__ import annotations

import base64
import collections
import io
import json
import locale
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

__all__ = ["NodeHost", "NodeHostError", "eligible", "has_node_options", "host", "run_native"]

_POPEN = subprocess.Popen
_WHICH = shutil.which
_SCRIPT = Path(__file__).with_name("node_host.js")
_MODE_VAR = "COORDINATOR_NODE_HOST"
_GRACE = 5.0
_WAIT = 300.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TEXT_KWARGS = ("text", "encoding", "errors", "universal_newlines")
_SHARED_KWARGS = frozenset(_TEXT_KWARGS + ("cwd", "env", "creationflags", "startupinfo", "stdout", "stderr"))
_RUN_KWARGS = _SHARED_KWARGS | {"input", "capture_output", "timeout", "check"}
_OPEN_KWARGS = _SHARED_KWARGS | {"stdin"}


class NodeHostError(subprocess.SubprocessError):
    """The host could not serve a request: it died, was re-entered, or got a line that is no reply."""


class _NodeTooOld(NodeHostError):
    """The installed node lacks what the host script needs."""


def _parse(argv) -> dict | None:
    """The request fields `argv` (program first) asks for, or None for a form the host does not run."""
    if isinstance(argv, (str, bytes, os.PathLike)):
        return None
    words = [os.fspath(a) for a in argv][1:]
    if not all(isinstance(w, str) for w in words):
        return None
    request = {"form": None, "source": None, "file": None, "args": [], "inputType": None}

    def take_input_type() -> bool:
        while words and words[0].startswith("--input-type="):
            request["inputType"] = words.pop(0).partition("=")[2]
        return request["inputType"] in (None, "module", "commonjs")

    if not take_input_type() or not words:
        return None
    head = words.pop(0)
    if head == "--version" and not words:
        request["form"] = "version"
    elif head == "-":
        request.update(form="stdin", args=words)
    elif head == "-e" and words:
        source = words.pop(0)
        if words[:1] == ["--"]:
            words.pop(0)
        elif words and words[0].startswith("-"):
            return None
        request.update(form="eval", source=source, args=words)
    elif head == "--check":
        if not take_input_type() or len(words) > 1:
            return None
        target = words[0] if words else "-"
        if target != "-" and target.startswith("-"):
            return None
        request.update(form="check", file=None if target == "-" else target)
    elif not head.startswith("-"):
        request.update(form="file", file=head, args=words)
    else:
        return None
    return request


def _reads_source_from_stdin(request: dict) -> bool:
    return request["form"] == "stdin" or (request["form"] == "check" and request["file"] is None)


def has_node_options(env) -> bool:
    """Whether a node started with `env` (None: this process's) reads NODE_OPTIONS, which the shared host cannot."""
    names = os.environ if env is None else env
    if os.name == "nt":
        return any(str(k).upper() == "NODE_OPTIONS" for k in names)
    return "NODE_OPTIONS" in names


def _is_text(kwargs: dict) -> bool:
    return any(kwargs.get(k) for k in _TEXT_KWARGS)


def _encoding(kwargs: dict) -> str:
    return kwargs.get("encoding") or ("utf-8" if sys.flags.utf8_mode else locale.getencoding())


def _only_hides(startupinfo) -> bool:
    """Whether `startupinfo` sets window state alone, which a script in the windowless host cannot observe."""
    if startupinfo is None:
        return True
    handles = (startupinfo.hStdInput, startupinfo.hStdOutput, startupinfo.hStdError)
    return handles == (None, None, None) and not (startupinfo.lpAttributeList or {}).get("handle_list")


def eligible(argv, kwargs) -> bool:
    """Whether `NodeHost.run(argv, **kwargs)` can stand in for `subprocess.run(argv, **kwargs)`."""
    request = _parse(argv)
    if request is None or not set(kwargs) <= _RUN_KWARGS or has_node_options(kwargs.get("env")):
        return False
    if not _only_hides(kwargs.get("startupinfo")):
        return False
    pipes = (kwargs.get("stdout"), kwargs.get("stderr"))
    if kwargs.get("capture_output"):
        if pipes != (None, None):
            return False
    elif pipes != (subprocess.PIPE, subprocess.PIPE):
        return False
    data = kwargs.get("input")
    if data is None:
        # Without input the native run would read the parent's own stdin.
        return not _reads_source_from_stdin(request)
    return isinstance(data, str) if _is_text(kwargs) else isinstance(data, (bytes, bytearray, memoryview))


def run_native(
    argv, *, input=None, capture_output=False, timeout=None, check=False, **kwargs
) -> subprocess.CompletedProcess:
    """`subprocess.run` on a real process, unaffected by a wrapped `subprocess.run`."""
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with _POPEN(argv, **kwargs) as process:
        try:
            out, err = process.communicate(input, timeout=timeout)
        except BaseException:
            process.kill()
            raise
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, argv, out, err)
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _exit_code(code: int) -> int:
    return code & (0xFFFFFFFF if os.name == "nt" else 0xFF)


def _payload(argv, kwargs: dict, request: dict, streaming: bool) -> dict:
    env = kwargs.get("env")
    cwd = os.path.abspath(os.fspath(kwargs.get("cwd") or os.getcwd()))
    if not os.path.isdir(cwd):
        kind = NotADirectoryError if os.path.exists(cwd) else FileNotFoundError
        raise kind(f"node host: cwd is not a directory: {cwd!r}")
    return {
        **request,
        "op": "run",
        "streaming": streaming,
        "cwd": cwd,
        "env": dict(os.environ if env is None else env),
        "input": None,
    }


class _Process:
    """One started host process with its reader threads."""

    def __init__(self, node: str) -> None:
        env = {k: v for k, v in os.environ.items() if k.upper() != "NODE_OPTIONS"}
        self.popen = _POPEN(
            [node, "--experimental-vm-modules", "--no-warnings", str(_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(_SCRIPT.parent),
            env=env,
            creationflags=_NO_WINDOW,
        )
        self.replies: queue.Queue = queue.Queue()
        self._errors: collections.deque = collections.deque(maxlen=200)
        self._write_lock = threading.Lock()
        self._readers = [
            threading.Thread(target=self._read_replies, daemon=True),
            threading.Thread(target=self._read_errors, daemon=True),
        ]
        for thread in self._readers:
            thread.start()

    def _read_replies(self) -> None:
        for line in self.popen.stdout:
            try:
                reply = json.loads(line)
                reply["id"], reply["type"]
            except (ValueError, KeyError, TypeError):
                reply = {"id": None, "type": "bad", "line": line.decode("utf-8", "replace")}
            self.replies.put(reply)
        self.replies.put(None)

    def _read_errors(self) -> None:
        for line in self.popen.stderr:
            self._errors.append(line)

    def error_text(self) -> str:
        self._readers[1].join(_GRACE)
        return b"".join(self._errors).decode("utf-8", "replace")

    def send(self, message: dict) -> bool:
        data = json.dumps(message).encode("ascii") + b"\n"
        with self._write_lock:
            try:
                self.popen.stdin.write(data)
                self.popen.stdin.flush()
            except (OSError, ValueError):
                return False
        return True

    def stop(self) -> None:
        with self._write_lock:
            try:
                self.popen.stdin.close()
            except OSError:
                pass
        try:
            self.popen.wait(_GRACE)
        except subprocess.TimeoutExpired:
            self.kill()
        for thread in self._readers:
            thread.join(_GRACE)
        for pipe in (self.popen.stdout, self.popen.stderr):
            pipe.close()

    def kill(self) -> None:
        self.popen.kill()
        self.popen.wait()


class NodeHost:
    """Runs eligible `node` argv in one lazily started process; requests are served one at a time."""

    def __init__(self, node: str | None = None) -> None:
        self.starts = 0
        self._node = node
        self._process: _Process | None = None
        self._lock = threading.Lock()
        self._owner: int | None = None
        self._next_id = 0
        self._too_old = False

    def _acquire(self) -> None:
        """Take the host for one request; NodeHostError when another thread keeps it past the wait."""
        if self._owner == threading.get_ident():
            raise NodeHostError(
                "node host: this thread already has a script open through open(); "
                "finish or kill it before the next request"
            )
        if not self._lock.acquire(timeout=_WAIT):
            raise NodeHostError(f"node host: another thread's script held the host for {_WAIT:g}s")
        self._owner = threading.get_ident()

    def _release(self) -> None:
        self._owner = None
        self._lock.release()

    def _submit(self, payload: dict) -> tuple[_Process, int]:
        process = self._process
        if process is None or process.popen.poll() is not None:
            if process is not None:
                process.stop()
            node = self._node or _WHICH("node")
            if node is None:
                raise FileNotFoundError("node host: node is not on PATH")
            self._process = None
            process = _Process(node)
            self.starts += 1
            self._greet(process)
            self._process = process
        self._next_id += 1
        payload["id"] = self._next_id
        process.send(payload)
        return process, self._next_id

    def _greet(self, process: _Process) -> None:
        """Wait for the host's first line, which says whether this node can run it."""
        try:
            hello = process.replies.get(timeout=_WAIT)
        except BaseException as error:
            self._discard(process)
            if isinstance(error, queue.Empty):
                raise NodeHostError(f"node host: no answer within {_WAIT:g}s of its start") from None
            raise
        if hello is None:
            raise self._died(process)
        if hello["type"] != "hello":
            self._discard(process)
            raise NodeHostError(f"node host: unexpected first line {hello!r}")
        if not hello["able"]:
            self._too_old = True
            self._discard(process)
            raise _NodeTooOld("node host: needs node 22.15, 23.5 or newer")

    def _discard(self, process: _Process) -> None:
        process.kill()
        process.stop()
        if self._process is process:
            self._process = None

    def _died(self, process: _Process) -> NodeHostError:
        error = NodeHostError(f"node host died during the request; its stderr:\n{process.error_text()}")
        self._discard(process)
        return error

    def _abandon(self, process: _Process, ident: int) -> dict | None:
        """Terminate request `ident`, returning its final reply; kill the host if it will not end."""
        process.send({"op": "kill", "id": ident})
        deadline = time.monotonic() + _GRACE
        while True:
            try:
                reply = process.replies.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if reply is None:
                break
            if reply["id"] == ident and reply["type"] == "done":
                return reply
            if reply["type"] == "bad" and f'{{"id":{ident},"type":"done"' in reply["line"]:
                return None
        self._discard(process)
        return None

    def _exchange(self, payload: dict, argv, timeout) -> tuple[int, bytes, bytes]:
        process, ident = self._submit(payload)
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                wait = None if deadline is None else max(0.0, deadline - time.monotonic())
                try:
                    reply = process.replies.get(timeout=wait)
                except queue.Empty:
                    last = self._abandon(process, ident)
                    out, err = (
                        (base64.b64decode(last["stdout"]), base64.b64decode(last["stderr"]))
                        if last
                        else (b"", b"")
                    )
                    raise subprocess.TimeoutExpired(argv, timeout, out, err) from None
                if reply is None:
                    raise self._died(process)
                if reply["type"] == "bad":
                    if f'{{"id":{ident},"type":"done"' not in reply["line"]:
                        self._abandon(process, ident)
                    raise NodeHostError(
                        "node host: the script wrote to the host's own stdout: " + repr(reply["line"][:500])
                    )
                if reply["id"] == ident and reply["type"] == "done":
                    return (
                        _exit_code(reply["code"]),
                        base64.b64decode(reply["stdout"]),
                        base64.b64decode(reply["stderr"]),
                    )
        except subprocess.SubprocessError:
            raise
        except BaseException:
            # An interrupted wait leaves the script running: the next request must not share the host with it.
            self._discard(process)
            raise

    def run(self, argv, **kwargs) -> subprocess.CompletedProcess:
        """`subprocess.run(argv, **kwargs)` for an `eligible` call; ValueError for any other."""
        if not eligible(argv, kwargs):
            raise ValueError(f"node host cannot run {argv!r} with {sorted(kwargs)}")
        if self._too_old:
            return run_native(argv, **kwargs)
        request = _parse(argv)
        payload = _payload(argv, kwargs, request, streaming=False)
        text, data = _is_text(kwargs), kwargs.get("input")
        encoding, errors = _encoding(kwargs), kwargs.get("errors") or "strict"
        if data is not None:
            if text:
                data = data.replace("\n", os.linesep).encode(encoding, errors)
            payload["input"] = _b64(bytes(data))
        self._acquire()
        try:
            code, out, err = self._exchange(payload, argv, kwargs.get("timeout"))
        except _NodeTooOld:
            return run_native(argv, **kwargs)
        finally:
            self._release()
        if text:
            out, err = (
                b.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n") for b in (out, err)
            )
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, argv, out, err)
        return subprocess.CompletedProcess(argv, code, out, err)

    def open(self, argv, **kwargs) -> _Child | subprocess.Popen:
        """A Popen-like object for a script driven over live pipes; it holds the host until it ends.

        With COORDINATOR_NODE_HOST set to `native` or `count`, NODE_OPTIONS set, or a node too old, this is a
        real `subprocess.Popen`."""
        if self._too_old or os.environ.get(_MODE_VAR) in ("native", "count") or has_node_options(kwargs.get("env")):
            return _POPEN(argv, **kwargs)
        request = _parse(argv)
        if (
            request is None
            or request["form"] not in ("eval", "file")
            or not set(kwargs) <= _OPEN_KWARGS
            or not _only_hides(kwargs.get("startupinfo"))
            or kwargs.get("stdin") != subprocess.PIPE
            or kwargs.get("stdout") != subprocess.PIPE
            or kwargs.get("stderr") not in (subprocess.PIPE, subprocess.DEVNULL)
        ):
            raise ValueError(f"node host cannot open {argv!r} with {sorted(kwargs)}")
        payload = _payload(argv, kwargs, request, streaming=True)
        self._acquire()
        try:
            process, ident = self._submit(payload)
        except _NodeTooOld:
            self._release()
            return _POPEN(argv, **kwargs)
        except BaseException:
            self._release()
            raise
        return _Child(self, process, ident, argv, kwargs)

    def close(self) -> None:
        """End the host process; a later request starts a new one."""
        process, self._process = self._process, None
        if process is not None:
            process.stop()


class _Feed(io.RawIOBase):
    """Unbounded in-memory read pipe, so an unread stream never stalls the other."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._ended = False
        self._changed = threading.Condition()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        with self._changed:
            self._changed.wait_for(lambda: self._data or self._ended)
            count = min(len(buffer), len(self._data))
            buffer[:count] = self._data[:count]
            del self._data[:count]
            return count

    def feed(self, data: bytes) -> None:
        with self._changed:
            self._data += data
            self._changed.notify_all()

    def end(self) -> None:
        with self._changed:
            self._ended = True
            self._changed.notify_all()


class _Sink(io.RawIOBase):
    """The script's stdin."""

    def __init__(self, process: _Process, ident: int) -> None:
        self._host, self._ident = process, ident

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        data = bytes(data)
        self._host.send({"op": "stdin", "id": self._ident, "data": _b64(data)})
        return len(data)

    def close(self) -> None:
        if not self.closed:
            self._host.send({"op": "stdin_end", "id": self._ident})
        super().close()


class _Child:
    """The part of `subprocess.Popen` a caller driving a script over its pipes uses."""

    def __init__(self, owner: NodeHost, process: _Process, ident: int, argv, kwargs: dict) -> None:
        self.args = argv
        self.returncode: int | None = None
        self._owner, self._host, self._ident = owner, process, ident
        self._finished = threading.Event()
        self._killed = False
        self._feeds = {"stdout": _Feed()}
        if kwargs.get("stderr") == subprocess.PIPE:
            self._feeds["stderr"] = _Feed()
        sink: io.IOBase = io.BufferedWriter(_Sink(process, ident))
        readers = {name: io.BufferedReader(feed) for name, feed in self._feeds.items()}
        if _is_text(kwargs):
            codec = {"encoding": _encoding(kwargs), "errors": kwargs.get("errors")}
            sink = io.TextIOWrapper(sink, write_through=True, **codec)
            readers = {name: io.TextIOWrapper(reader, **codec) for name, reader in readers.items()}
        self.stdin = sink
        self.stdout = readers["stdout"]
        self.stderr = readers.get("stderr")
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        code, noise = 1, b""
        while True:
            reply = self._host.replies.get()
            if reply is None:
                noise = f"node host died:\n{self._host.error_text()}".encode("utf-8")
                self._owner._discard(self._host)
                break
            if reply["type"] == "bad":
                noise = f"node host: stray line on the host's stdout: {reply['line']}".encode("utf-8")
                if f'{{"id":{self._ident},"type":"done"' not in reply["line"]:
                    self._owner._abandon(self._host, self._ident)
                break
            if reply["id"] != self._ident:
                continue
            if reply["type"] == "out":
                feed = self._feeds.get(reply["stream"])
                if feed is not None:
                    feed.feed(base64.b64decode(reply["data"]))
                continue
            code = _exit_code(reply["code"])
            noise = base64.b64decode(reply["stderr"])
            break
        if noise and "stderr" in self._feeds:
            self._feeds["stderr"].feed(noise)
        if self._killed:
            code = 1 if os.name == "nt" else -9
        self.returncode = code
        self._owner._release()
        for feed in self._feeds.values():
            feed.end()
        self._finished.set()

    def poll(self) -> int | None:
        return self.returncode if self._finished.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        if not self._finished.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def kill(self) -> None:
        if self._finished.is_set():
            return
        self._killed = True
        self._host.send({"op": "kill", "id": self._ident})
        if not self._finished.wait(_GRACE):
            self._host.kill()
            self._finished.wait(_GRACE)


_shared: NodeHost | None = None
_shared_lock = threading.Lock()


def host() -> NodeHost:
    """The one `NodeHost` of this process; its node starts on the first request."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = NodeHost()
        return _shared
