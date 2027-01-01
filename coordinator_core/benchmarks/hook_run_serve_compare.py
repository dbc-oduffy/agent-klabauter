"""`hook-run --serve` answers against one-shot `hook-run` answers, per engine state.

Each case sends one hook call both ways (same args, stdin, env and cwd) and compares code, out and err as
bytes. The launcher is copied into a temp directory as `hook-run`; the engine is a stub root with a test
pipe (Unix socket on POSIX), and settings home, runtime base and home are temp directories. Nothing reaches
the live engine, settings home or spool.

`CASES` is a list of `(name, fn)`; `fn(launcher, tmp, self_check=False)` returns the case's problems, empty
for a pass. With `self_check` both sides are one-shot, which shows a case is repeatable. `SERVE_CASES` are the
ones only serve has; `fn(launcher, tmp)` returns problems the same way.

Run: `python -m coordinator_core.benchmarks.hook_run_serve_compare [--exe PATH] [--self-check]`.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterator, Optional

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.telemetry import op_latency
from coordinator_core.warm import breadcrumb, election, skew
from coordinator_core.warm.tests.door_test_support import make_stub_engine_root, pipe_name_for
from coordinator_core.win_portability import no_console_creationflags

WINDOWS = os.name == "nt"
LAUNCHER_NAME = "hook-run.exe" if WINDOWS else "hook-run"
SETTINGS_ENV = "COORDINATOR_SETTINGS_HOME"
# invariant: above every deadline the launcher holds itself.
DEADLINE_S = 60.0
OVERSIZED_STDIN_BYTES = 1024 * 1024 + 4096
STATES = ("running", "stopped", "silent", "restarting")
ONLY_KEY = "HRSC_ONLY_IN_REQUEST"
OVERRIDE_KEY = "COORDINATOR_OVERRIDE_HRSC"
_LEGS = "guard-runaway-spawn,guard-family-stage-prompt-preamble"
_PIPE_INSTANCES = 32
_COLD_ATTEMPTS = 5
_COLD_LATE = ("no verdict in time", "no verdict within the hook deadline")
_ERROR_PIPE_CONNECTED = 535

_ECHO = (
    "import json, os, sys\n"
    "data = sys.stdin.buffer.read()\n"
    "seen = {'argv': sys.argv[1:], 'stdin_len': len(data),\n"
    f"        'only': os.environ.get({ONLY_KEY!r}, ''), 'override': os.environ.get({OVERRIDE_KEY!r}, '')}}\n"
    "sys.stdout.buffer.write(json.dumps(seen).encode('utf-8') + b'\\n')\n"
    "sys.stderr.buffer.write(('echo-cwd ' + os.getcwd() + '\\n').encode('utf-8'))\n"
)


def engine_reply(request: dict) -> bytes:
    """The test engine's default answer: allow, naming the cwd and override key it received."""
    params = request.get("params") or {}
    override = (request.get("_env") or {}).get(OVERRIDE_KEY, "")
    result = {
        "stdout": json.dumps({"systemMessage": f"engine override={override}"}) + "\n",
        "stderr": f"engine-cwd {params.get('cwd', '')}\n",
        "exit_code": 0,
    }
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8") + b"\n"


class TestEngine:
    """A warm engine stand-in serving many clients at once.

    Records each request line in `requests`. `delay_for(request)` seconds pass before a reply; with `silent`
    no reply is ever sent and the connection stays open until `close`.
    """

    __test__ = False

    def __init__(self, address: str, *, silent: bool = False,
                 delay_for: Optional[Callable[[dict], float]] = None,
                 reply_for: Callable[[dict], bytes] = engine_reply) -> None:
        self.address = address
        self.silent = silent
        self.delay_for = delay_for
        self.reply_for = reply_for
        self.requests: list[dict] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._sock: Optional[socket.socket] = None
        if WINDOWS:
            for _ in range(_PIPE_INSTANCES):
                self._start(self._serve_pipe, self._new_pipe())
        else:
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._sock.bind(address)
            self._sock.listen(_PIPE_INSTANCES)
            self._sock.settimeout(0.1)
            self._start(self._accept_socket)

    def _start(self, target: Callable, *args) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def _new_pipe(self) -> int:
        import _winapi

        return _winapi.CreateNamedPipe(
            self.address, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, _winapi.PIPE_UNLIMITED_INSTANCES,
            65536, 65536, 0, _winapi.NULL,
        )

    def _serve_pipe(self, handle: int) -> None:
        import _winapi

        while True:
            try:
                try:
                    _winapi.ConnectNamedPipe(handle, False)
                except OSError as exc:
                    if exc.winerror != _ERROR_PIPE_CONNECTED:
                        raise
                if not self._stop.is_set():
                    self._exchange(
                        lambda: _winapi.ReadFile(handle, 65536)[0],
                        lambda data: _winapi.WriteFile(handle, data),
                    )
            except OSError:
                pass
            finally:
                _winapi.CloseHandle(handle)
            if self._stop.is_set():
                return
            handle = self._new_pipe()

    def _accept_socket(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(DEADLINE_S)
            self._start(self._serve_socket, conn)

    def _serve_socket(self, conn: socket.socket) -> None:
        with conn:
            try:
                self._exchange(lambda: conn.recv(65536), conn.sendall)
            except OSError:
                pass

    def _exchange(self, read: Callable[[], bytes], write: Callable[[bytes], object]) -> None:
        received = bytearray()
        while b"\n" not in received:
            chunk = read()
            if not chunk:
                return
            received += chunk
        request = json.loads(received.split(b"\n", 1)[0].decode("utf-8", "replace"))
        with self._lock:
            self.requests.append(request)
        if self.silent:
            self._stop.wait(DEADLINE_S)
            return
        if self.delay_for is not None:
            self._stop.wait(self.delay_for(request))
        write(self.reply_for(request))

    def close(self) -> None:
        self._stop.set()
        for _ in range(_PIPE_INSTANCES * 4):
            with self._lock:
                alive = [t for t in self._threads if t.is_alive()]
            if not alive:
                break
            if WINDOWS:
                with contextlib.suppress(OSError):
                    open(self.address, "r+b", buffering=0).close()
            alive[0].join(timeout=0.2)
        if self._sock is not None:
            self._sock.close()
            with contextlib.suppress(OSError):
                os.unlink(self.address)


@dataclass
class Result:
    """One side's answer. `error` is set when there is none to compare."""

    code: Optional[int] = None
    out: bytes = b""
    err: bytes = b""
    error: str = ""
    requests: list = field(default_factory=list)


class Rig:
    """The isolated launcher copy, stub engine root, settings home, runtime base and work folder of one case."""

    # The launcher that gives the one-shot answers, when it is not the one under test.
    reference: Optional[Path] = None

    def __init__(self, launcher: Path, tmp: Path, work_name: str = "work") -> None:
        self.tmp = Path(tmp).resolve()
        self.launcher = self._install(launcher, "launcher")
        self.one_shot = self._install(self.reference, "reference") if self.reference else self.launcher
        self.root = make_stub_engine_root(self.tmp)
        (self.root / "coordinator" / "bin" / "hook-run.py").write_text(_ECHO, encoding="utf-8")
        self.echo = self.tmp / "echo.py"
        self.echo.write_text(_ECHO, encoding="utf-8")
        self.home = self.tmp / "home"
        self.settings = self.tmp / "settings-home"
        self.runtime = self._short_runtime_base()
        self.work = self.tmp / work_name

    def _install(self, launcher: Path, folder: str) -> Path:
        bin_dir = self.tmp / folder
        bin_dir.mkdir(parents=True)
        (bin_dir / "door.python.txt").write_text(sys.executable + "\n", encoding="utf-8")
        return Path(shutil.copy2(launcher, bin_dir / LAUNCHER_NAME))

    def _short_runtime_base(self) -> Path:
        if WINDOWS:
            return self.tmp / "rt"
        # external-constraint: a Unix socket path has about 100 bytes; a nested temp directory overflows it.
        from coordinator_core.temp_layout import mkdtemp_in

        return Path(mkdtemp_in("hrsc", "/tmp"))

    def env(self) -> dict[str, str]:
        """The whole environment of a call: this machine's, minus every coordinator and session name."""
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("COORDINATOR_", "CLAUDE", "GIT_", "HRSC_"))}
        env.update({
            SETTINGS_ENV: str(self.settings),
            "COORDINATOR_WARM_RUNTIME_BASE": str(self.runtime),
            "COORDINATOR_DOOR_ENGINE_ROOT": str(self.root),
            "CLAUDE_HOME": str(self.home),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
        })
        if op_latency.ORIGIN_ENV in os.environ:
            env[op_latency.ORIGIN_ENV] = os.environ[op_latency.ORIGIN_ENV]
        return env

    def wipe(self) -> None:
        """Returns every path a call writes to its first-call state."""
        for path in (self.home, self.settings, self.runtime, self.work):
            shutil.rmtree(path, ignore_errors=True)
        for path in (self.home, self.settings, self.runtime, self.work / ".git"):
            path.mkdir(parents=True, exist_ok=True)

    def _address(self) -> tuple[str, Path]:
        with fixture_settings_home(self.tmp):
            prior = os.environ.get(breadcrumb.RUNTIME_BASE_ENV)
            os.environ[breadcrumb.RUNTIME_BASE_ENV] = str(self.runtime)
            try:
                if WINDOWS:
                    address = pipe_name_for(self.root)
                else:
                    sock = election.socket_path(skew.compute_client_token(self.root), engine_clone=self.root)
                    sock.parent.mkdir(parents=True, exist_ok=True)
                    # external-constraint: the launcher refuses a socket under a group-writable directory.
                    for part in sock.parents:
                        if part == self.runtime:
                            break
                        os.chmod(part, 0o700)
                    address = str(sock)
                return address, Path(breadcrumb.svc_dir(self.root))
            finally:
                if prior is None:
                    os.environ.pop(breadcrumb.RUNTIME_BASE_ENV, None)
                else:
                    os.environ[breadcrumb.RUNTIME_BASE_ENV] = prior

    def address(self) -> str:
        """Where this root's engine listens."""
        return self._address()[0]

    def cold_guard_was_late(self) -> bool:
        """The launcher logged that its cold child missed the deadline: that call compares two speeds, not two answers."""
        log = self.settings / "state" / "door-fail-open.log"
        return log.is_file() and any(text in log.read_text(encoding="utf-8", errors="replace") for text in _COLD_LATE)

    @contextlib.contextmanager
    def engine(self, state: str, delay_for: Optional[Callable[[dict], float]] = None,
               reply_for: Callable[[dict], bytes] = engine_reply) -> Iterator[list]:
        """The engine in `state`; yields the list of requests it records."""
        if state not in STATES:
            raise ValueError(f"unknown engine state {state!r}")
        address, svc_dir = self._address()
        if state in ("running", "silent"):
            server = TestEngine(address, silent=state == "silent", delay_for=delay_for, reply_for=reply_for)
            try:
                yield server.requests
            finally:
                server.close()
        elif state == "restarting":
            with _marker_held(svc_dir / "restart.marker"):
                yield []
        else:
            yield []


@contextlib.contextmanager
def _marker_held(marker: Path) -> Iterator[None]:
    """Keeps `marker` fresh, so it is held for as long as the launcher is willing to wait."""
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    done = threading.Event()

    def refresh() -> None:
        while not done.wait(1.0):
            with contextlib.suppress(OSError):
                marker.touch()

    thread = threading.Thread(target=refresh, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=5)


def _run(argv: list, data: bytes, env: dict, cwd: Path) -> tuple[Optional[int], bytes, bytes]:
    """`(code, out, err)`; code None when the process outlived `DEADLINE_S` and was killed."""
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(cwd),
        **no_console_creationflags(),
    )
    try:
        out, err = proc.communicate(data, timeout=DEADLINE_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
        return None, out, err
    return proc.returncode, out, err


def one_shot(rig: Rig, args: list[str], data: bytes, env: dict, cwd: Path) -> Result:
    code, out, err = _run([str(rig.one_shot), *args], data, env, cwd)
    if code is None:
        return Result(error=f"one-shot did not exit within {DEADLINE_S:.0f}s")
    return Result(code, out, err)


def served(rig: Rig, args: list[str], data: bytes, env: dict, cwd: Path) -> Result:
    """The answer to one request line sent to `hook-run --serve`, stdin closed after it."""
    line = json.dumps({"id": 1, "args": args, "stdin": data.decode("utf-8"), "env": env, "cwd": str(cwd)})
    code, out, err = _run([str(rig.launcher), "--serve"], line.encode("utf-8") + b"\n", rig.env(), rig.tmp)
    tail = err[-300:].decode("utf-8", "replace").strip()
    for raw in out.splitlines():
        try:
            answer = json.loads(raw)
            if answer["id"] != 1:
                continue
            result = Result(int(answer["code"]), answer["out"].encode("utf-8"), answer["err"].encode("utf-8"))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if code != 0:
            result.error = "serve did not exit 0 after stdin closed " + (
                "(killed at the deadline)" if code is None else f"(exit {code})")
        return result
    ended = "killed at the deadline" if code is None else f"exit {code}"
    return Result(error=f"missing answer: serve wrote no answer line ({ended}; stderr: {tail})")


def _comparable(request: dict) -> dict:
    """The request without the launcher's own pid, which names a different process on each side."""
    seen = dict(request)
    caller = {k: v for k, v in (seen.pop("_caller", None) or {}).items() if k != "pid"}
    if caller:
        seen["_caller"] = caller
    return seen


def compare(launcher: Path, tmp: Path, *, state: str, args: list[str], payload: Callable[[Rig], bytes],
            expect: Callable[[Result], str] = lambda _r: "", extra_env: Optional[dict] = None,
            work_name: str = "work", self_check: bool = False) -> list[str]:
    """Runs one call both ways on the same paths and returns the differences.

    `expect` names what is wrong with the one-shot answer, so that two equal but empty answers do not pass.
    An `args` item `{python}` or `{echo}` is the interpreter or the echo script.
    """
    rig = Rig(launcher, tmp, work_name)
    args = [a.replace("{python}", sys.executable).replace("{echo}", str(rig.echo)) for a in args]
    results = []
    try:
        for side in (one_shot, one_shot if self_check else served):
            for attempt in range(1, _COLD_ATTEMPTS + 1):
                rig.wipe()
                env = {**rig.env(), **(extra_env or {})}
                data = payload(rig)
                with rig.engine(state) as requests:
                    result = side(rig, args, data, env, rig.work)
                    result.requests = [_comparable(r) for r in requests]
                if not rig.cold_guard_was_late():
                    break
                print(f"     {side.__name__}: the cold guard ran past its deadline, attempt {attempt}", flush=True)
            else:
                return [f"{side.__name__}: the cold guard ran past its deadline {_COLD_ATTEMPTS} times"]
            results.append(result)
    finally:
        if not WINDOWS:
            shutil.rmtree(rig.runtime, ignore_errors=True)
    first, second = results
    if first.error:
        return [first.error]
    wrong = expect(first)
    problems = [f"one-shot answer is not the case's subject: {wrong}"] if wrong else []
    if second.error:
        problems.append(second.error)
    if second.code is None:
        return problems
    for name in ("code", "out", "err"):
        a, b = getattr(first, name), getattr(second, name)
        if a != b:
            problems.append(f"{name} differs: one-shot {a!r:.300} serve {b!r:.300}")
    if state == "running" and first.requests != second.requests:
        problems.append(f"engine requests differ: one-shot {first.requests!r:.400} serve {second.requests!r:.400}")
    return problems


def _hook_payload(command: str, rig: Rig, pad: int = 0) -> bytes:
    body = {
        "hook_event_name": "PreToolUse", "session_id": "hrsc-session", "tool_use_id": "toolu_hrsc",
        "cwd": str(rig.work), "tool_name": "Bash", "tool_input": {"command": command + " " + "a" * pad},
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _payload(command: str, pad: int = 0) -> Callable[[Rig], bytes]:
    return lambda rig: _hook_payload(command.strip(), rig, pad)


def _need(text: bytes, where: str = "out") -> Callable[[Result], str]:
    def check(result: Result) -> str:
        got = getattr(result, where)
        return "" if text in got else f"{where} lacks {text!r}: code {result.code}, {got!r:.300}"
    return check


def _silent_skip(result: Result) -> str:
    return "" if (result.code, result.out, result.err) == (0, b"", b"") else f"not skipped: {result!r:.300}"


def _state_cases(state: str) -> list[tuple[str, Callable]]:
    engine_down = state in ("stopped", "restarting")
    when = [f"--when-applies={_LEGS}", "--", "{python}", "{echo}"]
    table = {
        "dispatch": dict(args=["--stdin-hook", "hooks.dispatch_event"], payload=_payload("ls -la")),
        "advisory": dict(args=["--stdin-hook", "--advisory", "hooks.dispatch_event"], payload=_payload("ls -la")),
        "delete-refusal": dict(
            args=["--stdin-hook", "hooks.preuse_bash_dispatch"], payload=_payload("rm -rf ~"),
            expect=_need(b'"deny"') if engine_down else lambda _r: ""),
        "submit-ask": dict(
            args=["--stdin-hook", "hooks.submit_engine_ask"], payload=_payload('engine-ask submit "hi"')),
        "when-applies-skip": dict(args=["--stdin-hook", *when], payload=_payload("ls -la"), expect=_silent_skip),
        "when-applies-run": dict(
            args=["--stdin-hook", *when], payload=_payload("python3 x.py"), expect=_need(b'"stdin_len"')),
    }
    return [(f"{state}:{name}", functools.partial(compare, state=state, **kw)) for name, kw in table.items()]


def _extra_cases(state: str) -> list[tuple[str, Callable]]:
    dispatch = ["--stdin-hook", "hooks.dispatch_event"]
    when_run = ["--stdin-hook", f"--when-applies={_LEGS}", "--", "{python}", "{echo}"]
    work = "w\u00f6rk-\u00f1-\u65e5\u672c"
    cwd_shown = _need(work.encode("utf-8"), "err")
    table = {
        "non-ascii-cwd": dict(args=dispatch, payload=_payload("ls -la"), work_name=work, expect=cwd_shown),
        "non-ascii-cwd-when-applies": dict(
            args=when_run, payload=_payload("python3 x.py"), work_name=work, expect=cwd_shown),
        "request-only-env": dict(
            args=when_run, payload=_payload("python3 x.py"), extra_env={ONLY_KEY: "from-request"},
            expect=_need(b"from-request")),
        "override-env": dict(
            args=dispatch, payload=_payload("ls -la"), extra_env={OVERRIDE_KEY: "override-value"},
            expect=_need(b"override-value") if state in ("running", "stopped") else lambda _r: ""),
        "oversized-stdin": dict(
            args=dispatch, payload=_payload("ls", OVERSIZED_STDIN_BYTES), expect=_need(b"exceeded the bound")),
    }
    return [(f"{state}:{name}", functools.partial(compare, state=state, **kw)) for name, kw in table.items()]


CASES: list[tuple[str, Callable]] = [
    case for state in STATES for case in _state_cases(state)
] + [case for state in ("running", "stopped") for case in _extra_cases(state)]


# ---- What only serve has: many requests in one process, and how that process ends.

WAIT_S = 30.0
_DISPATCH = ["--stdin-hook", "hooks.dispatch_event"]
_SUBMIT = ["--stdin-hook", "hooks.submit_engine_ask"]
_TEST_CALL_S = "COORDINATOR_DOOR_TEST_CALL_S"
_TEST_CRASH = "COORDINATOR_DOOR_TEST_CRASH"
_TEST_END_MS = "COORDINATOR_DOOR_TEST_END_WAIT_MS"
_IN_FLIGHT_MAX = 32
_COST_REQUESTS = 50
_COST_LIMIT_MS = 200.0


class Serve:
    """One `--serve` process. `send` writes a request line, `answer` waits for the line with that id."""

    def __init__(self, rig: Rig, env: Optional[dict] = None, **popen) -> None:
        self.rig = rig
        self.answers: dict = {}
        self.order: list = []
        self.twice: list = []
        self.err = b""
        self._ended = 0
        self._news = threading.Condition()
        self.proc = subprocess.Popen(
            [str(rig.launcher), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**rig.env(), **(env or {})}, **no_console_creationflags(), **{"cwd": str(rig.tmp), **popen})
        self._readers = [threading.Thread(target=self._read, args=args, daemon=True)
                         for args in ((self.proc.stdout, self._take_answer), (self.proc.stderr, self._take_error))]
        for reader in self._readers:
            reader.start()

    def _read(self, stream, take: Callable[[bytes], None]) -> None:
        for raw in stream:
            with self._news:
                take(raw)
                self._news.notify_all()
        with self._news:
            self._ended += 1
            self._news.notify_all()

    def _take_answer(self, raw: bytes) -> None:
        try:
            answer = json.loads(raw)
            ident = answer["id"]
        except (ValueError, KeyError, TypeError):
            return
        (self.twice if ident in self.answers else self.order).append(ident)
        self.answers[ident] = answer

    def _take_error(self, raw: bytes) -> None:
        self.err += raw

    def write(self, line: bytes) -> None:
        with contextlib.suppress(OSError):
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def send(self, ident, args: list[str], data: bytes = b"", env: Optional[dict] = None,
             cwd: Optional[Path] = None) -> None:
        self.write(json.dumps({"id": ident, "args": args, "stdin": data.decode("utf-8"),
                               "env": {**self.rig.env(), **(env or {})},
                               "cwd": str(cwd or self.rig.work)}).encode("utf-8") + b"\n")

    def until(self, ready: Callable[[], bool], what: str) -> None:
        with self._news:
            self._news.wait_for(lambda: ready() or self._ended == 2, WAIT_S)
            if not ready():
                raise AssertionError(f"{what}; stderr {self.err[-300:]!r}")

    def answer(self, ident) -> dict:
        self.until(lambda: ident in self.answers, f"missing answer: serve wrote no answer line for {ident!r}")
        return self.answers[ident]

    def result(self, ident) -> tuple[int, bytes, bytes]:
        answer = self.answer(ident)
        return answer["code"], answer["out"].encode("utf-8"), answer["err"].encode("utf-8")

    def exit_code(self) -> Optional[int]:
        """The exit code, or None when serve outlived `WAIT_S`."""
        try:
            code = self.proc.wait(WAIT_S)
        except subprocess.TimeoutExpired:
            return None
        for reader in self._readers:
            reader.join(WAIT_S)
        return code

    def end(self) -> Optional[int]:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        return self.exit_code()

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.exit_code()


@contextlib.contextmanager
def serving(launcher: Path, tmp: Path, env: Optional[dict] = None, **popen) -> Iterator[Serve]:
    rig = Rig(launcher, tmp)
    rig.wipe()
    serve = Serve(rig, env, **popen)
    try:
        yield serve
    finally:
        serve.close()
        if not WINDOWS:
            shutil.rmtree(rig.runtime, ignore_errors=True)


def _python(code: str) -> list[str]:
    """Runs `code` as a child: no rule knows the leg, so the command always starts."""
    return ["--when-applies=no-such-leg", "--", sys.executable, "-c", code]


_SLOW = _python("import time; time.sleep(3); print('slow')")


def _expect(problems: list[str], ok: object, what: str) -> None:
    if not ok:
        problems.append(what)


def _poll(ready: Callable[[], object], what: str, limit: float = WAIT_S):
    until = time.monotonic() + limit
    while True:
        got = ready()
        if got:
            return got
        if time.monotonic() >= until:
            raise AssertionError(what)
        time.sleep(0.05)


def in_flight(launcher: Path, tmp: Path) -> list[str]:
    """16 requests with different delays: each answered once, the fastest before the slowest, no value crossing."""
    problems: list[str] = []

    def delay_for(request: dict) -> float:
        return (15 - int(request["_env"][OVERRIDE_KEY].split("-")[1])) * 0.02

    with serving(launcher, tmp) as serve:
        rig = serve.rig
        with rig.engine("running", delay_for=delay_for) as requests:
            for i in range(16):
                where = rig.work / f"d{i}"
                where.mkdir()
                serve.send(i, _DISPATCH, _hook_payload("ls", rig), env={OVERRIDE_KEY: f"value-{i}"}, cwd=where)
            for i in range(16):
                code, out, err = serve.result(i)
                _expect(problems, f'override=value-{i}"'.encode() in out, f"{i}: another request's env: {out!r:.200}")
                _expect(problems, err.split() == [b"engine-cwd", str(rig.work / f"d{i}").encode("utf-8")],
                        f"{i}: another request's cwd: {err!r:.200}")
            _expect(problems, serve.end() == 0, "serve did not exit 0")
            _expect(problems, not serve.twice, f"answered twice: {serve.twice}")
            _expect(problems, serve.order.index(15) < serve.order.index(0), f"answers waited in line: {serve.order}")
            _expect(problems, len(requests) == 16, f"the engine got {len(requests)} requests for 16")
    return problems


def children_apart(launcher: Path, tmp: Path) -> list[str]:
    """Two children at once: each has its own env, cwd and stdin, and its own exit code."""
    problems: list[str] = []
    show = _python("import os, sys, time; time.sleep(0.5); "
                   f"print(os.environ.get({ONLY_KEY!r}), os.getcwd(), sys.stdin.read(), end=''); "
                   "sys.exit(int(os.environ['HRSC_EXIT']))")
    with serving(launcher, tmp) as serve:
        other = serve.rig.tmp / "other"
        other.mkdir()
        serve.send(1, show, b"one", env={ONLY_KEY: "first", "HRSC_EXIT": "5"})
        serve.send(2, show, b"two", env={"HRSC_EXIT": "6"}, cwd=other)
        for ident, want in ((1, (5, f"first {serve.rig.work} one".encode(), b"")),
                            (2, (6, f"None {other} two".encode(), b""))):
            got = serve.result(ident)
            _expect(problems, got == want, f"{ident}: {got!r:.300}, not {want!r:.300}")
    return problems


def big_streams(launcher: Path, tmp: Path) -> list[str]:
    """A child that writes more than a pipe holds on both streams, before and after it reads a large stdin."""
    code = ("import sys; w = sys.stdout.buffer.write; e = sys.stderr.buffer.write; w(b'a' * 300000); e(b'b' * 300000); "
            "sys.stdout.flush(); n = len(sys.stdin.buffer.read()); w(b'c' * 300000); w(str(n).encode())")
    with serving(launcher, tmp) as serve:
        serve.send(1, _python(code), b"x" * 900_000)
        got = serve.result(1)
        want = (0, b"a" * 300000 + b"c" * 300000 + b"900000", b"b" * 300000)
        return [] if got == want else [f"code {got[0]}, out {len(got[1])} bytes, err {len(got[2])} bytes"]


def grandchild_holds_pipe(launcher: Path, tmp: Path) -> list[str]:
    """A grandchild that keeps the output open does not hold the answer back."""
    code = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); "
            "print('done', end='')")
    with serving(launcher, tmp) as serve:
        started = time.monotonic()
        serve.send(1, _python(code))
        got = serve.result(1)
        took = time.monotonic() - started
        return [] if got == (0, b"done", b"") and took < 6 else [f"{got!r:.200} after {took:.1f}s"]


class _Starts:
    """Counts the processes a serve process has started. Nothing short-lived is missed."""

    def __init__(self, serve: Serve) -> None:
        self._pid = serve.proc.pid
        self._log = serve.rig.tmp / "starts.log"
        if WINDOWS:
            import ctypes

            self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel.CreateJobObjectW.restype = ctypes.c_void_p
            self._job = ctypes.c_void_p(self._kernel.CreateJobObjectW(None, None))
            if not self._kernel.AssignProcessToJobObject(self._job, ctypes.c_void_p(int(serve.proc._handle))):
                raise OSError(ctypes.get_last_error(), "serve could not be put in a job object")
        else:
            for script in ("coordinator/bin/hook-run.py", "coordinator_core/warm/server.py"):
                path = serve.rig.root / script
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"open({str(self._log)!r}, 'a').write('x')\n", encoding="utf-8")

    def count(self) -> int:
        """On Linux: also the page faults of ended children, which any child adds to."""
        if WINDOWS:
            import ctypes

            info = (ctypes.c_uint32 * 12)()
            if not self._kernel.QueryInformationJobObject(self._job, 1, info, ctypes.sizeof(info), None):
                raise OSError(ctypes.get_last_error(), "the job object could not be read")
            return info[9]
        started = len(self._log.read_text(encoding="utf-8")) if self._log.exists() else 0
        stat = Path(f"/proc/{self._pid}/stat")
        return started + (int(stat.read_text().rsplit(")", 1)[1].split()[8]) if stat.exists() else 0)

    def close(self) -> None:
        if WINDOWS:
            self._kernel.CloseHandle(self._job)


def no_process_and_cost(launcher: Path, tmp: Path) -> list[str]:
    """Requests the running engine answers start no process, stay under the time limit and leave nothing behind."""
    import psutil

    problems: list[str] = []
    with serving(launcher, tmp) as serve:
        starts = _Starts(serve)
        try:
            serve.write(b"not a request\n")
            serve.until(lambda: b"dropped -" in serve.err, "no reason line for a malformed request")
            process = psutil.Process(serve.proc.pid)
            open_count = process.num_handles if WINDOWS else process.num_fds
            before = starts.count()
            with serve.rig.engine("running") as requests:
                spent = 0.0
                for i in range(_COST_REQUESTS):
                    if i == 10:
                        time.sleep(0.5)
                        threads, handles = process.num_threads(), open_count()
                        spent = sum(process.cpu_times()[:2])
                    serve.send(i, _DISPATCH, _hook_payload("ls", serve.rig))
                    serve.answer(i)
                spent = (sum(process.cpu_times()[:2]) - spent) * 1000 / (_COST_REQUESTS - 10)
                _expect(problems, len(requests) == _COST_REQUESTS, f"the engine answered {len(requests)}")
            _expect(problems, starts.count() == before, f"{starts.count() - before} more on the process count")
            _expect(problems, spent < _COST_LIMIT_MS, f"{spent:.1f} ms of process time per request")
            print(f"     serve: {spent:.2f} ms process time per request, {threads} threads, {handles} open handles")
            _poll(lambda: process.num_threads() <= threads and open_count() <= handles,
                  f"left behind: threads {threads} to {process.num_threads()}, handles {handles} to {open_count()}", 5)
        finally:
            starts.close()
    return problems


def caller_pid(launcher: Path, tmp: Path) -> list[str]:
    """Only a submission goes to the engine without serve's pid."""
    with serving(launcher, tmp) as serve:
        rig = serve.rig
        routed = json.loads(_hook_payload("ls", rig))
        routed.update(tool_name="Workflow", tool_input={"name": "coordinator:engine-ask", "args": {"ask": "x"}})
        with rig.engine("running") as requests:
            for ident, args, data in (("other", _DISPATCH, _hook_payload("ls", rig)),
                                      ("ask", _SUBMIT, _hook_payload("ls", rig)),
                                      ("routed", _DISPATCH, json.dumps(routed).encode("utf-8"))):
                serve.send(ident, args, data)
                serve.answer(ident)
            got = [r.get("_caller") or {} for r in requests]
        want = [{"pid": str(serve.proc.pid)}, {}, {}]
        return [] if got == want else [f"_caller {got}, not {want}"]


def malformed(launcher: Path, tmp: Path) -> list[str]:
    """Each malformed line gets a reason line and no answer; the good one between them is answered."""
    problems: list[str] = []
    ok = _python("print(1)")
    with serving(launcher, tmp) as serve:
        gone = str(serve.rig.tmp / "none")
        bad = [{"id": 1}, {"id": 2, "args": ok, "cwd": "relative"}, {"id": 3, "args": ok, "cwd": gone},
               {"id": 4, "args": ok, "env": {"": "x"}}, {"args": ok}]
        serve.write(b"not json\n" + b"".join(json.dumps(b).encode("utf-8") + b"\n" for b in bad))
        serve.send("good", ok)
        serve.write(b'{"id": 6, "args": []')
        _expect(problems, serve.end() == 0, "serve did not exit 0")
        _expect(problems, list(serve.answers) == ["good"], f"answered: {list(serve.answers)}")
        dropped = serve.err.count(b"hook-run --serve: dropped ")
        _expect(problems, dropped == 7, f"{dropped} reason lines for 7 malformed ones: {serve.err!r:.600}")
    return problems


def build_launcher(out_dir: Path, *, test_build: bool = True) -> Path:
    """This tree's launcher, with its test hooks when `test_build`; raises when no compiler is found."""
    from coordinator_core.warm.tests.door_test_support import DOOR_CORE_C, DOOR_DIR, DOOR_WINDOWS_C

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / LAUNCHER_NAME
    hooks = ["-DDOOR_TEST_BUILD"] if test_build else []
    if WINDOWS:
        from coordinator_core.warm.door import build

        try:
            kind, compiler = build._find_compiler(None)
        except SystemExit as exc:
            raise LookupError("no compiler for the launcher") from exc
        cmd = ([compiler, "-O1", *hooks, f"-I{DOOR_DIR}", "-o", str(out), str(DOOR_WINDOWS_C),
                str(DOOR_CORE_C), "-ladvapi32", "-lshell32"] if kind == "clang" else
               [compiler, "/nologo", "/O2", *hooks, f"/I{DOOR_DIR}", f"/Fe:{out}", str(DOOR_WINDOWS_C),
                str(DOOR_CORE_C), "/link", "Advapi32.lib", "Shell32.lib"])
    else:
        compiler = next((found for name in ("cc", "clang", "gcc") if (found := shutil.which(name))), None)
        if compiler is None:
            raise LookupError("no compiler for the launcher")
        cmd = [compiler, "-std=c11", "-O2", *hooks, f'-DPYTHON_BIN="{sys.executable}"', "-o", str(out),
               str(DOOR_DIR / "door_posix.c"), str(DOOR_CORE_C), "-pthread"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(out_dir),
                          **no_console_creationflags())
    if proc.returncode != 0:
        raise LookupError(f"the launcher did not compile: {(proc.stdout + proc.stderr)[-600:]}")
    return out


def _unblock(rig: Rig) -> None:
    for marker in rig.runtime.rglob("restart.marker"):
        marker.unlink()


def cut_off(launcher: Path, tmp: Path) -> list[str]:
    """A request past its deadline answers as one-shot does, then does nothing more."""
    import psutil

    problems: list[str] = []
    limit = {_TEST_CALL_S: "1"}
    with serving(build_launcher(Path(tmp) / "build"), Path(tmp) / "case") as serve:
        rig = serve.rig
        rig.one_shot = rig.launcher  # any other build ignores the short test limit
        data = _hook_payload("ls", rig)
        with rig.engine("restarting"):
            first = one_shot(rig, _DISPATCH, data, {**rig.env(), **limit}, rig.work)
        _expect(problems, b"The op did not run" in first.err, f"one-shot was not cut off: {first!r:.300}")
        rig.wipe()
        with rig.engine("restarting"):
            serve.send(1, _DISPATCH, data, env=limit)
            got = serve.result(1)
            _expect(problems, got == (first.code, first.out, first.err), f"serve {got!r:.300}, one-shot {first!r:.300}")
            serve.send("ask", _SUBMIT, data, env=limit)
            _expect(problems, "SPOOLED as" in serve.answer("ask")["out"], f"ask: {serve.answers['ask']!r:.300}")
        spooled = sorted(rig.work.rglob("ask-spool/*.json"))
        with rig.engine("running") as requests:
            children = {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)}
            _unblock(rig)
            time.sleep(1.5)
            _expect(problems, requests == [], f"a cut-off request reached the engine: {requests!r:.200}")
            after = {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)}
            _expect(problems, after <= children, "a cut-off request started a child")
            _expect(problems, len(spooled) == 1 and sorted(rig.work.rglob("ask-spool/*.json")) == spooled,
                    f"the spool holds {len(spooled)} asks for one")
            serve.send(2, _DISPATCH, data)
            _expect(problems, b"engine override" in serve.result(2)[1], "the next request was not answered")
    return problems


def crash(launcher: Path, tmp: Path) -> list[str]:
    """After a crash nothing more is answered, not even what was in flight, and serve ends with 1."""
    problems: list[str] = []
    with serving(build_launcher(Path(tmp) / "build"), Path(tmp) / "case") as serve:
        serve.send("slow", _SLOW)
        serve.send("crash", _DISPATCH, _hook_payload("ls", serve.rig), env={_TEST_CRASH: "1"})
        code = serve.exit_code()
        _expect(problems, code == 1, f"exit {code}, not 1")
        _expect(problems, not serve.answers, f"answered: {list(serve.answers)}")
        _expect(problems, b"the request crashed" in serve.err, f"stderr {serve.err!r:.300}")
    return problems


def _dropped(problems: list[str], serve: Serve, ident: object, why: str) -> None:
    line = f"hook-run --serve: dropped {json.dumps(ident)}: {why}".encode("utf-8")
    serve.until(lambda: line in serve.err or ident in serve.answers, f"no answer and no reason for {ident}")
    _expect(problems, ident not in serve.answers, f"{ident} was answered: {serve.answers.get(ident)!r:.300}")
    _expect(problems, line in serve.err, f"no {line!r} in {serve.err!r:.300}")


def deleted_cwd(launcher: Path, tmp: Path) -> list[str]:
    """No guard can start in a directory that is gone, so there is no answer. An answer would pass the call."""
    problems: list[str] = []
    where = Path(tmp) / "gone"
    where.mkdir(parents=True)
    with serving(launcher, Path(tmp) / "case", cwd=str(where)) as serve:
        rig = serve.rig
        serve.send("started", _python("print(1)"))
        serve.answer("started")
        where.rmdir()
        for ident, args in enumerate((_DISPATCH, ["--stdin-hook", "--advisory", "hooks.dispatch_event"],
                                      ["--stdin-hook", *_python("print(1)")],
                                      ["--stdin-hook", "hooks.foreign_hook", "--", sys.executable, "-c", "print(1)"])):
            serve.write(json.dumps({"id": ident, "args": args, "env": rig.env(),
                                    "stdin": _hook_payload("ls", rig).decode("utf-8")}).encode("utf-8") + b"\n")
            _dropped(problems, serve, ident, "the guard could not be started")
        serve.send("ok", _DISPATCH, _hook_payload("ls", rig))
        _expect(problems, "stdin_len" in serve.answer("ok")["out"], f"the next one: {serve.answers['ok']!r:.300}")
    return problems


def descriptor_limit(launcher: Path, tmp: Path) -> list[str]:
    """Too few descriptors for a guard: no answer. A low soft limit alone is raised, and the guard runs."""
    import resource

    problems: list[str] = []
    for hard in (8, 4096):
        case = Path(tmp) / str(hard)
        with serving(launcher, case, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (8, hard))) as serve:
            serve.send(1, _DISPATCH, _hook_payload("ls", serve.rig))
            if hard == 8:
                serve.until(lambda: 1 in serve.answers or b"dropped 1: " in serve.err, "no answer and no reason")
                _expect(problems, 1 not in serve.answers, f"answered with no descriptors: {serve.answers.get(1)!r:.300}")
            else:
                _expect(problems, "stdin_len" in serve.answer(1)["out"], f"no guard ran: {serve.answers[1]!r:.300}")
            _expect(problems, serve.end() == 0, "serve did not exit 0")
    return problems


def stdout_closed(launcher: Path, tmp: Path) -> list[str]:
    """An answer that cannot be written ends serve with 1, with stdin still open."""
    rig = Rig(launcher, tmp)
    rig.wipe()
    proc = subprocess.Popen([str(rig.launcher), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=rig.env(), cwd=str(rig.tmp), **no_console_creationflags())
    try:
        proc.stdout.close()
        proc.stdin.write(json.dumps({"id": 1, "args": _python("print(1)")}).encode("utf-8") + b"\n")
        proc.stdin.flush()
        code = proc.wait(WAIT_S)
        return [] if code == 1 else [f"exit {code}, not 1"]
    except subprocess.TimeoutExpired:
        return ["serve runs on after an answer it could not write"]
    finally:
        proc.kill()
        proc.wait()
        with contextlib.suppress(OSError):
            proc.stdin.close()
        if not WINDOWS:
            shutil.rmtree(rig.runtime, ignore_errors=True)


def full_table(launcher: Path, tmp: Path) -> list[str]:
    """32 hung commands: the next request is dropped at once, and the end of stdin still ends serve and them."""
    import psutil

    problems: list[str] = []
    hung = ["--when-applies=no-such-leg", "--", *(["ping", "-n", "120", "127.0.0.1"] if WINDOWS else ["sleep", "120"])]
    with serving(build_launcher(Path(tmp) / "build"), Path(tmp) / "case", env={_TEST_END_MS: "1000"}) as serve:
        for i in range(_IN_FLIGHT_MAX):
            serve.send(i, hung)
        process = psutil.Process(serve.proc.pid)
        children = _poll(lambda: len(got := process.children()) >= _IN_FLIGHT_MAX and got, "the commands did not start")
        started = time.monotonic()
        serve.send(99, _DISPATCH, _hook_payload("ls", serve.rig))
        _dropped(problems, serve, 99, f"{_IN_FLIGHT_MAX} requests are already in flight")
        _expect(problems, time.monotonic() - started < 5, "the drop waited")
        code = serve.end()
        _expect(problems, code == 0, f"exit {code}, not 0")
        _expect(problems, not serve.answers, f"answered: {serve.answers!r:.300}")
        ended = serve.err.count(b": the input ended before it finished")
        _expect(problems, ended == _IN_FLIGHT_MAX, f"{ended} reason lines for {_IN_FLIGHT_MAX}")
        _expect(problems, not psutil.wait_procs(children, 5)[1], "a command outlived serve")
    return problems


def grandchildren_end(launcher: Path, tmp: Path) -> list[str]:
    """At the end limit a command ends with everything it started, or a second run would overlap it."""
    import psutil

    problems: list[str] = []
    with serving(build_launcher(Path(tmp) / "build"), Path(tmp) / "case", env={_TEST_END_MS: "500"}) as serve:
        shell = ["sh", "-c", "sleep 120 & sleep 120; :"]
        serve.send("applies", ["--when-applies=no-such-leg", "--", *shell])
        serve.send("foreign", ["--stdin-hook", "hooks.foreign_hook", "--", *shell], _hook_payload("ls", serve.rig))
        process = psutil.Process(serve.proc.pid)
        started = _poll(lambda: len(got := [p for p in process.children(recursive=True) if p.name() == "sleep"]) >= 4
                        and got, "the commands did not start")
        _expect(problems, serve.end() == 0, "serve did not exit 0")
        _expect(problems, not psutil.wait_procs(started, 5)[1], "a grandchild outlived serve")
    return problems


def last_line_whole(launcher: Path, tmp: Path) -> list[str]:
    """An answer that is being written at the end limit is not cut in the middle when its reader is only slow."""
    rig = Rig(build_launcher(Path(tmp) / "build"), Path(tmp) / "case")
    rig.wipe()
    request = {"id": 1, "args": _python("print('x' * 300000)"), "stdin": "", "env": rig.env(), "cwd": str(rig.work)}
    process = subprocess.Popen([str(rig.launcher), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env={**rig.env(), _TEST_END_MS: "500"}, **no_console_creationflags())
    try:
        process.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
        process.stdin.flush()
        time.sleep(1)  # the pipe is full now, the rest of the line waits
        process.stdin.close()
        time.sleep(1)
        out = process.stdout.read()
        code = process.wait(WAIT_S)
    finally:
        process.kill()
        process.wait()
        shutil.rmtree(rig.runtime, ignore_errors=True)
    problems: list[str] = []
    _expect(problems, code == 0, f"exit {code}, not 0")
    _expect(problems, out.endswith(b"}\n") and len(out) > 300000, f"{len(out)} bytes, ending {out[-20:]!r}")
    return problems


def non_utf8_output(launcher: Path, tmp: Path) -> list[str]:
    """Bytes that are not UTF-8 are replaced in the text fields and carried exactly in the base64 ones. A dropped
    answer would make the caller run the command again."""
    code = ("import sys; sys.stdout.buffer.write(b'a\\xffb\\xc3\\xa9\\xe6\\xbc'); "
            "sys.stderr.buffer.write(b'\\x80'); sys.exit(3)")
    with serving(launcher, tmp) as serve:
        serve.send(1, _python(code))
        got = serve.answer(1)
    want = {"id": 1, "code": 3, "out": "a\ufffdb\u00e9\ufffd\ufffd", "err": "\ufffd",
            "out_b64": "Yf9iw6nmvA==", "err_b64": "gA=="}
    return [] if got == want else [f"{got!r}, not {want!r}"]


def go_between_refuses(launcher: Path, tmp: Path) -> list[str]:
    """`--serve-start-detached` starts no command it is given."""
    problems: list[str] = []
    rig = Rig(launcher, tmp)
    rig.wipe()
    marker = rig.tmp / "marker"
    foreign = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    try:
        for words in (foreign, ["server", *foreign], ["restart", *foreign], [str(rig.echo)], []):
            code, _out, _err = _run([str(rig.launcher), "--serve-start-detached", *words], b"", rig.env(), rig.tmp)
            _expect(problems, code == 2, f"exit {code}, not 2, for {words}")
        time.sleep(1.5)
        _expect(problems, not marker.exists(), "a foreign command ran")
    finally:
        if not WINDOWS:
            shutil.rmtree(rig.runtime, ignore_errors=True)
    return problems


def ends_after_in_flight(launcher: Path, tmp: Path, how: str = "closed") -> list[str]:
    """stdin closed, or the image renamed or replaced: what is in flight is answered, then exit 0. A request that
    comes after the image went is dropped by its id."""
    problems: list[str] = []
    with serving(launcher, tmp) as serve:
        serve.send("slow", _SLOW)
        time.sleep(0.5)
        if how == "closed":
            code = serve.end()
        else:
            image = serve.rig.launcher
            aside = image.with_name("aside-" + LAUNCHER_NAME)
            image.rename(aside)
            if how == "replaced":
                shutil.copy(aside, image)
            for ident in ("at once", "later"):
                serve.send(ident, _DISPATCH, _hook_payload("ls", serve.rig))
                _dropped(problems, serve, ident, "this launcher was replaced")
                time.sleep(1.2)
            code = serve.exit_code()
        _expect(problems, code == 0, f"exit {code}, not 0")
        _expect(problems, list(serve.answers) == ["slow"], f"answered: {list(serve.answers)}; {serve.err!r:.300}")
        _expect(problems, serve.answers.get("slow", {}).get("out", "").split() == ["slow"], "a different answer")
    return problems


_STAND_IN = """import os, sys, time
sys.path.insert(0, {repo!r})
open({pid!r}, "w").write(str(os.getpid()))
from coordinator_core.benchmarks import hook_run_serve_compare as driver
while not driver.WINDOWS and os.path.exists({address!r}):
    time.sleep(0.05)
engine = driver.TestEngine({address!r})
open({pid!r} + ".ready", "w").write(str(os.getpid()))
until = time.monotonic() + 120
while time.monotonic() < until and os.path.exists({pid!r}):
    time.sleep(0.05)
os._exit(0)
"""


def _end_tree(pid: int) -> None:
    """Ends `pid` and each live descendant, one recorded pid at a time."""
    import psutil

    root = psutil.Process(pid)
    for process in [*root.children(recursive=True), root]:
        with contextlib.suppress(psutil.NoSuchProcess):
            process.kill()


def engine_survives(launcher: Path, tmp: Path, how: str = "start") -> list[str]:
    """An engine that serve started or restarted answers after serve's whole process tree has ended."""
    import psutil

    problems: list[str] = []
    with serving(launcher, tmp) as serve:
        rig = serve.rig
        pid_file = rig.tmp / "engine.pid"
        engine = rig.root / "coordinator_core" / "warm" / "server.py"
        engine.parent.mkdir(parents=True, exist_ok=True)
        engine.write_text(_STAND_IN.format(repo=str(Path(__file__).resolve().parents[2]), pid=str(pid_file),
                                           address=rig.address()), encoding="utf-8")
        if how == "restart":
            flags = "creationflags=0x08000200" if WINDOWS else "start_new_session=True"
            (rig.root / "coordinator" / "bin" / "warm-engine-stop.py").write_text(
                "import subprocess, sys\nassert sys.argv[1:] == ['--restart']\n"
                f"subprocess.Popen([sys.executable, {str(engine)!r}], {flags})\n", encoding="utf-8")
            (rig.root / "coordinator" / "bin" / "hook-run.py").write_text(
                "import time\ntime.sleep(20)\n", encoding="utf-8")
        pid = 0
        try:
            # invariant: a restart follows an engine that takes the call and hangs up, then a cold guard past its deadline.
            with rig.engine("running" if how == "restart" else "stopped", reply_for=lambda _request: b""):
                serve.send(1, ["--stdin-hook", "hooks.preuse_bash_dispatch"], _hook_payload("ls", rig))
                serve.answer(1)
                pid = int(_poll(lambda: pid_file.exists() and pid_file.read_text(), "no engine was started"))
            _poll(lambda: not [p for p in psutil.Process(serve.proc.pid).children() if p.name() == LAUNCHER_NAME],
                  "the go-between did not exit")
            tree = {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)}
            _expect(problems, pid not in tree, "the engine is a descendant of serve")
            _end_tree(serve.proc.pid)
            serve.exit_code()
            _expect(problems, psutil.pid_exists(pid), "the engine ended with serve's process tree")
            # invariant: the one-shot call below starts an engine of its own when none listens yet.
            ready = pid_file.with_name(pid_file.name + ".ready")
            _poll(lambda: ready.exists() and ready.read_text() == str(pid), "the engine never listened")
            _poll(lambda: b"engine override" in one_shot(
                rig, _DISPATCH, _hook_payload("ls", rig), rig.env(), rig.work).out, "the engine does not answer")
            _expect(problems, int(pid_file.read_text()) == pid, "another engine answered")
        finally:
            # invariant: the engine is outside this process's tree, so it ends itself once its pid file is gone.
            pid_file.unlink(missing_ok=True)
            if pid:
                _poll(lambda: not psutil.pid_exists(pid), "the engine did not end")
    return problems


# ---- Deletes the launcher judges itself. Each command is only ever text in a question: the engine and the cold
# guard here are stand-ins that run nothing.

_REPLIES: dict[str, Callable[[dict], dict]] = {
    "engine-refuses": lambda _r: {"stdout": json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "engine"}}) + "\n",
        "stderr": "", "exit_code": 0},
    "guard-did-not-run": lambda _r: {"stdout": json.dumps({"systemMessage": "coordinator: guard did not run. x"}) + "\n",
                                     "stderr": "", "exit_code": 0},
    "failed-empty": lambda _r: {"stdout": "", "stderr": "", "exit_code": 1},
}
_REPLIES["busy-then-refuses"] = _REPLIES["engine-refuses"]
_DELETE_ENGINES = ("stopped", "silent", "dead-worker", *_REPLIES)
# Under the launcher's wait for a live engine, and over the one it gives an engine it cannot see.
_BUSY_S = 2.5


def _is_scratch(folder: str, env: dict) -> bool:
    """Whether the launcher takes `folder` for a throwaway place, where deleting a repository is allowed."""
    path = Path(folder)
    return any(part.lower() in ("tmp", "temp", "scratch") for part in path.parts) or any(
        env.get(name) and path.is_relative_to(env[name]) for name in ("TMPDIR", "TEMP", "TMP"))


def _delete_questions(rig: Rig, repo: str) -> list[tuple[str, str, Optional[bool]]]:
    """`(tool, command, must refuse)`; None: the launcher leaves this one to the engine, so only the sides must agree."""
    home, parent = rig.home.as_posix(), rig.tmp.as_posix()
    of_repo = None if _is_scratch(repo, rig.env()) else True
    refuse = ["rm -rf /", "rm -rf /*", "sudo rm -rf /", "rm -rf ~", "rm -rf ~/*", "rm -rf $HOME", 'rm -rf "$HOME"/*',
              f"rm -rf {home}", f"rm -rf {rig.settings.as_posix()}", f"rm -rf {rig.settings.as_posix()}/state",
              f"rm -rf {parent}", f"rm -rf {parent}/*", "rm -rf ..", "rm -rf ../*", "find / -delete", "cd / && rm -rf *", f"rm -rf build {home}"]
    allow = ["rm -rf build", "rm -rf ./some-folder/cache", "rm -rf ~/some-ordinary-folder", "rm -f ~/some-file.txt",
             f"rm -rf {home}/some-ordinary-folder/*", "cd some-folder && rm -rf ./*", "ls -la"]
    shell = ["Remove-Item -Recurse -Force ~", "Remove-Item -Recurse -Force $HOME"]
    if WINDOWS:
        shell += ["Remove-Item -Recurse -Force C:\\", "rd /s /q C:\\"]
    whole = [f"rm -rf {repo}", "rm -rf .", "rm -rf ./*", "rm -rf *"]
    return ([("Bash", c, True) for c in refuse] + [("Bash", c, of_repo) for c in whole] + [("PowerShell", c, True) for c in shell] +
            [("Bash", c, False) for c in allow] + [("Bash", "find build -delete", False)])


def deletes(launcher: Path, tmp: Path, engine: str) -> list[str]:
    """Serve refuses the deletes one-shot refuses, for the home, settings home and folder of the request, not its own."""
    problems: list[str] = []
    rig = Rig(launcher, tmp)
    state = engine if engine in STATES else "running"

    def reply_for(request: dict) -> bytes:
        if engine not in _REPLIES:
            return b""
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": _REPLIES[engine](request)}).encode("utf-8") + b"\n"

    delay_for = (lambda _request: _BUSY_S) if engine == "busy-then-refuses" else None
    # Many at once where a call only waits; few where each one starts a cold guard.
    at_once = 24 if engine in ("silent", "busy-then-refuses") else 8
    other = rig.tmp / "other-home"
    # A name for the test repository that is not below a temp folder, where the launcher allows deleting one.
    held = os.open(rig.tmp.parent, os.O_RDONLY) if sys.platform == "linux" else None
    repo = rig.work.as_posix() if held is None else f"/proc/{os.getpid()}/fd/{held}/{rig.tmp.name}/{rig.work.name}"
    calls = []
    for op in ("hooks.dispatch_event", "hooks.preuse_bash_dispatch"):
        for tool, command, refused in _delete_questions(rig, repo):
            data = {"hook_event_name": "PreToolUse", "session_id": f"q{len(calls)}", "cwd": repo,
                    "tool_name": tool, "tool_input": {"command": command}}
            calls.append((["--stdin-hook", op], json.dumps(data).encode("utf-8"), rig.env(), refused, f"{op} {command}"))
    # The same words from another home, in flight with the first ones.
    moved = {name: str(other) for name in ("HOME", "USERPROFILE", "CLAUDE_HOME")}
    for command in (f"rm -rf {rig.home.as_posix()}", f"rm -rf {other.as_posix()}"):
        for env in ({}, moved):
            data = {"hook_event_name": "PreToolUse", "session_id": f"q{len(calls)}", "cwd": str(rig.work),
                    "tool_name": "Bash", "tool_input": {"command": command}}
            calls.append((["--stdin-hook", "hooks.dispatch_event"], json.dumps(data).encode("utf-8"),
                          {**rig.env(), **env}, None, f"home {env.get('HOME', 'own')}: {command}"))

    # Folders the request names only relatively, or not at all in the payload.
    for command in ("rm -rf .", "rm -rf ..", f"rm -rf {rig.settings.as_posix()}", "rm -rf ~"):
        for env in ({}, {SETTINGS_ENV: os.path.relpath(rig.settings, rig.work)}):
            data = {"hook_event_name": "PreToolUse", "session_id": f"q{len(calls)}",
                    "tool_name": "Bash", "tool_input": {"command": command}}
            calls.append((["--stdin-hook", "hooks.dispatch_event"], json.dumps(data).encode("utf-8"),
                          {**rig.env(), **env}, None, f"no cwd, settings {env.get(SETTINGS_ENV, 'own')}: {command}"))

    def ask_one_shot() -> list[tuple]:
        with ThreadPoolExecutor(at_once) as pool:
            answers = pool.map(lambda call: one_shot(rig, *call[:3], rig.work), calls)
            return [(r.code, r.out, r.err) for r in answers]

    def ask_served() -> list[tuple]:
        serve = Serve(rig, env={name: str(rig.tmp / "serve-home") for name in (*moved, SETTINGS_ENV)})
        try:
            got = []
            for start in range(0, len(calls), at_once):
                batch = range(start, min(start + at_once, len(calls)))
                for i in batch:
                    args, data, env, _refused, _name = calls[i]
                    serve.write(json.dumps({"id": i, "args": args, "stdin": data.decode("utf-8"), "env": env,
                                            "cwd": str(rig.work)}).encode("utf-8") + b"\n")
                got += [serve.result(i) for i in batch]
            _expect(problems, serve.end() == 0, "serve did not exit 0")
            return got
        finally:
            serve.close()

    try:
        sides = []
        for ask in (ask_one_shot, ask_served):
            for attempt in range(1, _COLD_ATTEMPTS + 1):
                rig.wipe()
                other.mkdir(exist_ok=True)
                (rig.work / ".git" / "objects").mkdir()
                (rig.work / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                with rig.engine(state, delay_for=delay_for, reply_for=reply_for):
                    got = ask()
                if not rig.cold_guard_was_late():
                    break
                print(f"     {ask.__name__}: the cold guard ran past its deadline, attempt {attempt}", flush=True)
            else:
                return [f"{ask.__name__}: the cold guard ran past its deadline {_COLD_ATTEMPTS} times"]
            sides.append(got)
    finally:
        if held is not None:
            os.close(held)
        if not WINDOWS:
            shutil.rmtree(rig.runtime, ignore_errors=True)
    for (args, _data, _env, refused, name), first, second in zip(calls, *sides):
        if first != second:
            problems.append(f"{name}: one-shot {first!r:.300} serve {second!r:.300}")
        denied = b'"permissionDecision":"deny"' in second[1].replace(b" ", b"")
        if refused is not None and denied != (refused or engine.endswith("-refuses")):
            problems.append(f"{name}: {'not ' if refused else ''}refused: {second!r:.300}")
    return problems


SERVE_CASES: list[tuple[str, Callable]] = [
    *[(f"delete:{engine}", functools.partial(deletes, engine=engine)) for engine in _DELETE_ENGINES],
    ("serve:in-flight", in_flight),
    ("serve:children-apart", children_apart),
    ("serve:big-streams", big_streams),
    ("serve:grandchild-holds-pipe", grandchild_holds_pipe),
    ("serve:no-process-and-cost", no_process_and_cost),
    ("serve:caller-pid", caller_pid),
    ("serve:malformed", malformed),
    ("serve:cut-off", cut_off),
    ("serve:crash", crash),
    ("serve:stdout-closed", stdout_closed),
    ("serve:full-table", full_table),
    ("serve:non-utf8-output", non_utf8_output),
    ("serve:go-between-refuses", go_between_refuses),
    # external-constraint: Windows deletes no directory a process stands in, and has no descriptor limit or process group.
    *([] if WINDOWS else [("serve:deleted-cwd", deleted_cwd), ("serve:descriptor-limit", descriptor_limit),
                            ("serve:grandchildren-end", grandchildren_end), ("serve:last-line-whole", last_line_whole)]),
    *[(f"serve:stdin-or-image-{how}", functools.partial(ends_after_in_flight, how=how))
      for how in ("closed", "renamed", "replaced")],
    *[(f"serve:engine-survives-{how}", functools.partial(engine_survives, how=how)) for how in ("start", "restart")],
]


def default_launcher() -> Path:
    """The installed `hook-run`; refuses, naming the key, when the settings home is not set."""
    home = os.environ.get(SETTINGS_ENV)
    if not home:
        raise LookupError(f"{SETTINGS_ENV} is not set; set it or pass --exe")
    return Path(home) / "bin" / LAUNCHER_NAME


def run_cases(launcher: Path, base: Path, self_check: bool = False) -> bool:
    """Runs `CASES`, and without `self_check` `SERVE_CASES`, under `base`, printing one PASS or FAIL line per case; True when every case passed."""
    passed = True
    runs = [(name, functools.partial(case, self_check=self_check)) for name, case in CASES]
    for index, (name, case) in enumerate(runs if self_check else runs + SERVE_CASES):
        tmp = base / f"c{index}"
        try:
            problems = case(launcher, tmp)
        except Exception as exc:  # noqa: BLE001 -- a broken case is that case's FAIL, not the run's end
            problems = [f"{type(exc).__name__}: {exc}"]
        print(f"{'FAIL' if problems else 'PASS'} {name}" + (": " + "; ".join(problems) if problems else ""),
              flush=True)
        passed = passed and not problems
        shutil.rmtree(tmp, ignore_errors=True)
    return passed


def main(argv: Optional[list[str]] = None) -> int:
    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--exe", type=Path, default=None, help=f"launcher (default: {SETTINGS_ENV}/bin)")
    parser.add_argument("--reference", type=Path, default=None, help="launcher for the one-shot answers (default: --exe)")
    parser.add_argument("--self-check", action="store_true", help="compare one-shot against one-shot")
    args = parser.parse_args(argv)
    try:
        launcher = args.exe or default_launcher()
    except LookupError as exc:
        print(f"serve-compare: refused: {exc}", file=sys.stderr)
        return 2
    for path in filter(None, (launcher, args.reference)):
        if not path.is_file():
            print(f"serve-compare: refused: no launcher at {path}", file=sys.stderr)
            return 2
    Rig.reference = args.reference.resolve() if args.reference else None
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    from coordinator_core.temp_layout import mkdtemp_in

    base = Path(mkdtemp_in("hrsc", None if WINDOWS else "/tmp")).resolve()
    try:
        passed = run_cases(launcher.resolve(), base, args.self_check)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print(f"serve-compare: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
