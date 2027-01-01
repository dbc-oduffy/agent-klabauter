"""`hooks.foreign_hook` through a door compiled from this tree: whatever the engine does short of
delivering the script's answer, the door starts the script itself, once, and the caller sees exactly
what a plain start of the command would show.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_EVENT = b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"echo \xc4\x8d"}}'
_GUARD = (
    "import os, sys, time\n"
    "data = sys.stdin.buffer.read()\n"
    "open('%s.%d.%d' % (os.environ['FH_RUNS'], os.getpid(), time.time_ns()), 'x').close()\n"
    "time.sleep(float(os.environ.get('FH_SLEEP', '0')))\n"
    "sys.stdout.buffer.write(data)\n"
    "sys.stderr.write('refused: ' + os.environ['CALLER_ONLY'] + ' ' + os.path.basename(os.getcwd()))\n"
    "sys.exit(2)\n"
)


def _result(state: str, code: int = 0, stdout: str = "", stderr: str = "") -> bytes:
    result = {"state": state, "exit_code": code, "stdout": stdout, "stderr": stderr}
    return (json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}) + "\n").encode()


def _error(code: int) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": "no"}}) + "\n").encode()


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("door")
    if os.name == "nt":
        image = out / "hook-run.exe"
        flags = [str(_DOOR_DIR / "door.c"), "-ladvapi32", "-lshell32", "-luser32"]
    else:
        image = out / "hook-run"
        flags = ["-std=c11", f'-DPYTHON_BIN="{sys.executable}"', str(_DOOR_DIR / "door_posix.c")]
    built = subprocess.run(
        [cc, "-O1", "-o", str(image), *flags, str(_DOOR_DIR / "door_core.c")],
        capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert built.returncode == 0, built.stderr
    return image


class _Engine:
    """A stub engine that answers each connection with the next reply (the last one repeats). An
    empty reply reads the request and closes."""

    def __init__(self, root: Path, replies: list) -> None:
        self.requests: list = []
        self._replies = replies
        self._done = False
        if os.name == "nt":
            self._start_windows(root)
        else:
            self._start_posix(root)

    def _next(self, request: bytes) -> bytes:
        self.requests.append(json.loads(request))
        reply = self._replies[min(len(self.requests), len(self._replies)) - 1]
        return reply() if callable(reply) else reply

    def _start_windows(self, root: Path) -> None:
        import _winapi

        from coordinator_core.warm.tests.door_test_support import pipe_name_for

        name = pipe_name_for(root)

        def create():
            return _winapi.CreateNamedPipe(
                name, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, _winapi.PIPE_UNLIMITED_INSTANCES,
                65536, 65536, 0, _winapi.NULL,
            )

        first = create()

        def serve() -> None:
            handle = first
            while not self._done:
                following = None
                try:
                    try:
                        _winapi.ConnectNamedPipe(handle, False)
                    except OSError as exc:
                        if exc.winerror != 535:  # ERROR_PIPE_CONNECTED: the client is already there
                            raise
                    data = b""
                    while not data.endswith(b"\n"):
                        data += _winapi.ReadFile(handle, 65536)[0]
                    following = create()
                    reply = self._next(data)
                    if reply:
                        _winapi.WriteFile(handle, reply)
                        _winapi.ReadFile(handle, 1)
                except OSError:
                    pass  # this client left; the next one is served all the same
                following = following or create()
                _winapi.CloseHandle(handle)
                handle = following

        threading.Thread(target=serve, daemon=True).start()

    def _start_posix(self, root: Path) -> None:
        import socket
        import tempfile

        from coordinator_core.warm.tests.test_door_read_deadline_posix import (
            _make_socket_dir,
            _socket_path_for,
        )

        # external-constraint: a unix socket path holds about 100 bytes, fewer than tmp_path can take.
        self.socket_dir = Path(tempfile.mkdtemp(prefix="fh-", dir="/tmp"))
        address = _socket_path_for(self.socket_dir, root)
        _make_socket_dir(address)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(address))
        server.listen(32)

        def serve() -> None:
            while not self._done:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    if data.endswith(b"\n"):
                        conn.sendall(self._next(data))

        threading.Thread(target=serve, daemon=True).start()
        self._server = server

    def close(self) -> None:
        self._done = True
        if os.name != "nt":
            self._server.close()
            shutil.rmtree(self.socket_dir, ignore_errors=True)


@pytest.fixture
def box(door, tmp_path):
    from coordinator_core.warm.tests.door_test_support import make_stub_engine_root

    if os.name != "nt":
        from coordinator_core.warm.tests.test_door_read_deadline_posix import _make_stub_engine_root

        make_stub_engine_root = _make_stub_engine_root
    root = make_stub_engine_root(tmp_path)
    installed = root / door.name
    shutil.copy2(door, installed)
    work = tmp_path / "work"
    work.mkdir()
    script = tmp_path / "guard.py"
    script.write_text(_GUARD, encoding="utf-8")
    runs = tmp_path / "runs"
    engines: list = []

    def env(sleep: float = 0, engine_root: "Path | None" = None) -> dict:
        built = dict(os.environ)
        built.pop("COORDINATOR_WARM", None)
        built.update(
            FH_RUNS=str(runs),
            FH_SLEEP=str(sleep),
            CALLER_ONLY="only-the-caller",
            COORDINATOR_DOOR_ENGINE_ROOT=str(engine_root or root),
            COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings"),
        )
        if engines and os.name != "nt":
            built["COORDINATOR_WARM_RUNTIME_BASE"] = str(engines[-1].socket_dir)
        return built

    def serve(*replies: bytes) -> _Engine:
        engines.append(_Engine(root, list(replies)))
        return engines[-1]

    def run(words=None, sleep: float = 0, engine_root=None, payload: bytes = _EVENT, advisory: bool = True):
        flags = ["--advisory"] if advisory else []
        return subprocess.run(
            [str(installed), *flags, "--stdin-hook", "hooks.foreign_hook", *(words or [str(script)])],
            input=payload, capture_output=True, env=env(sleep, engine_root), cwd=str(work),
            timeout=90, **no_console_creationflags(),
        )

    def plain(payload: bytes = _EVENT):
        done = subprocess.run(
            [sys.executable, str(script)], input=payload, capture_output=True, env=env(), cwd=str(work),
            timeout=60, **no_console_creationflags(),
        )
        for mark in tmp_path.glob("runs.*"):
            mark.unlink()
        return done

    def ran() -> int:
        # one file per run: concurrent appends to one file lose bytes on Windows
        return len(list(tmp_path.glob("runs.*")))

    yield type("Box", (), {
        "tmp": tmp_path, "script": script, "serve": staticmethod(serve), "run": staticmethod(run),
        "plain": staticmethod(plain), "ran": staticmethod(ran),
    })
    for engine in engines:
        engine.close()


def _same(done, plain) -> None:
    assert (done.returncode, done.stdout, done.stderr) == (plain.returncode, plain.stdout, plain.stderr)


# One row per way the engine can fail to hand the call to a host. Host cap, host spawn failure and an
# unregistered script all reach the door as `not_started`.
_NOT_STARTED = {
    "engine-down": None,
    "not-started": [_result("not_started")],
    "no-such-op": [_error(-32601)],
    "token-skew": [_error(-32011)],
}


@pytest.mark.parametrize("case", sorted(_NOT_STARTED))
def test_a_call_no_host_took_is_a_plain_start(box, case):
    plain = box.plain()
    if _NOT_STARTED[case] is not None:
        box.serve(*_NOT_STARTED[case])
    _same(box.run(), plain)
    assert box.ran() == 1


def test_no_engine_root_is_a_plain_start(box):
    plain = box.plain()
    _same(box.run(engine_root=box.tmp / "nowhere"), plain)
    assert box.ran() == 1


def test_the_interpreter_form_runs_the_named_interpreter(box):
    plain = box.plain()
    _same(box.run(words=["--", sys.executable, str(box.script)]), plain)


def test_stdin_over_the_bound_reaches_the_script_whole(box):
    payload = _EVENT + b" " * (1024 * 1024 + 4096)
    plain = box.plain(payload)
    _same(box.run(payload=payload), plain)
    assert box.ran() == 1


def test_ten_calls_behind_one_slow_script_each_run_it_once(box):
    engine = box.serve(_result("not_started"))
    results: dict = {}

    def one(n: int) -> None:
        results[n] = box.run(sleep=1, payload=json.dumps({"call": n}).encode())

    threads = [threading.Thread(target=one, args=(n,)) for n in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    asked = {json.loads(request["params"]["stdin"])["call"] for request in engine.requests}
    calls = [
        (n, "asked" if n in asked else "direct", done.returncode, done.stderr)
        for n, done in sorted(results.items())
    ]
    assert [code for _, _, code, _ in calls] == [2] * 10, calls
    assert box.ran() == 10, calls


@pytest.mark.skipif(os.name != "nt", reason="named pipe stub")
def test_the_stub_engine_answers_a_client_that_connected_before_the_accept(box, monkeypatch):
    import _winapi

    accept = _winapi.ConnectNamedPipe

    def late(handle, overlapped):
        time.sleep(0.5)
        return accept(handle, overlapped)

    monkeypatch.setattr(_winapi, "ConnectNamedPipe", late)
    engine = box.serve(_result("done", 0, "", ""))
    done = box.run()
    assert done.returncode == 0, done.stderr
    assert len(engine.requests) == 1 and box.ran() == 0


def test_a_busy_engine_on_the_first_ask_is_a_plain_start(box):
    plain = box.plain()
    engine = box.serve(_result("held"))
    _same(box.run(), plain)
    assert box.ran() == 1 and len(engine.requests) == 1


def test_a_busy_engine_on_a_later_ask_is_asked_again_and_nothing_starts(box):
    box.serve(_result("running"), _result("held"), _result("held"), _result("done", 2, "", "why"))
    done = box.run()
    assert (done.returncode, done.stderr) == (2, b"why")
    assert box.ran() == 0


def test_a_done_answer_is_the_scripts_own_and_the_request_carries_the_environment(box):
    engine = box.serve(_result("done", 2, "out", "why"))
    done = box.run()
    assert (done.returncode, done.stdout, done.stderr) == (2, b"out", b"why")
    assert box.ran() == 0
    params = engine.requests[0]["params"]
    assert engine.requests[0]["method"] == "hooks.foreign_hook"
    assert params["env"]["CALLER_ONLY"] == "only-the-caller"
    assert params["words"] == [str(box.script)]
    assert params["stdin"].encode("utf-8") == _EVENT


def test_a_running_script_is_asked_again_with_the_same_ticket(box):
    engine = box.serve(_result("running"), _result("running"), _result("done", 0, "ok"))
    done = box.run()
    assert (done.returncode, done.stdout) == (0, b"ok")
    assert len({r["params"]["ticket"] for r in engine.requests}) == 1
    assert len(engine.requests) == 3 and box.ran() == 0


@pytest.mark.parametrize("replies", [[_result("lost")], [b"", b""], [_result("running"), _error(-32011)]])
def test_a_lost_host_is_a_crashed_hook_and_nothing_starts(box, replies):
    box.serve(*replies)
    done = box.run()
    assert done.returncode == 1 and done.stdout == b""
    assert done.stderr.count(b"\n") == 1 and b"host was lost" in done.stderr
    assert box.ran() == 0


def test_a_cut_connection_is_asked_once_more(box):
    engine = box.serve(b"", _result("done", 2, "", "why"))
    done = box.run()
    assert (done.returncode, done.stderr) == (2, b"why")
    assert len(engine.requests) == 2 and box.ran() == 0


def test_a_missing_script_ends_as_the_interpreter_ends_it(box):
    done = box.run(words=["--", sys.executable, str(box.tmp / "gone.py")], advisory=False)
    assert done.returncode == 2 and b"gone.py" in done.stderr


def _guard_run(box, *scripts, **kwargs):
    words = [str(s) for s in scripts or (box.script,)] + ["--repeatable"]
    return box.run(words=words, advisory=False, **kwargs)


def _named(box, name: str, body: str) -> Path:
    script = box.tmp / name
    script.write_text(body, encoding="utf-8")
    return script


def _asked(engine) -> list:
    return [request["params"]["words"] for request in engine.requests]


def test_a_line_with_neither_word_never_reaches_a_host(box):
    plain = box.plain()
    engine = box.serve(_result("lost"))
    _same(box.run(advisory=False), plain)
    assert engine.requests == [] and box.ran() == 1


def test_a_guard_line_takes_the_hosted_answer_and_says_it_is_a_guard(box):
    engine = box.serve(_result("done", 2, "out", "why"))
    done = _guard_run(box)
    assert (done.returncode, done.stdout, done.stderr) == (2, b"out", b"why")
    assert box.ran() == 0
    assert _asked(engine) == [[str(box.script)]]
    assert engine.requests[0]["params"]["guard"] is True


def test_the_advisory_word_is_unchanged_by_repeatable(box):
    engine = box.serve(_result("done"))
    box.run(words=[str(box.script), "--repeatable"])
    assert _asked(engine) == [[str(box.script), "--repeatable"]]
    assert "guard" not in engine.requests[0]["params"]


def test_several_words_that_are_not_all_scripts_are_as_without_the_word(box):
    other = _named(box, "other.txt", "")
    plain = box.plain()
    engine = box.serve(_result("lost"))
    _same(_guard_run(box, box.script, other), plain)
    assert engine.requests == [] and box.ran() == 1


@pytest.mark.parametrize("case", ["engine-down", "not-started", "no-such-op", "token-skew", "held", "lost", "cut",
                                  "garbage"])
def test_a_guard_no_host_answered_is_a_plain_start(box, case):
    plain = box.plain()
    replies = {**_NOT_STARTED, "held": [_result("held")], "lost": [_result("lost")], "cut": [b""],
               "garbage": [b"nonsense\n"]}[case]
    engine = box.serve(*replies) if replies is not None else None
    _same(_guard_run(box), plain)
    assert box.ran() == 1 and (engine is None or len(engine.requests) == 1)


def test_a_guard_whose_host_is_silent_is_a_plain_start(box):
    plain = box.plain()

    def late() -> bytes:
        time.sleep(1.5)
        return _result("done")

    box.serve(late)
    _same(_guard_run(box), plain)
    assert box.ran() == 1


def test_a_running_guard_is_polled_with_its_ticket_until_it_answers(box):
    engine = box.serve(_result("running"), _result("running"), _result("done", 2, "", "why"))
    done = _guard_run(box)
    assert (done.returncode, done.stderr) == (2, b"why")
    assert len({r["params"]["ticket"] for r in engine.requests}) == 1
    assert len(engine.requests) == 3 and box.ran() == 0


@pytest.mark.parametrize("then", [_result("lost"), _result("held"), b""])
def test_a_guard_lost_while_running_is_a_plain_start(box, then):
    plain = box.plain()
    box.serve(_result("running"), then)
    _same(_guard_run(box), plain)
    assert box.ran() == 1


def test_an_overdue_guard_ends_with_1_and_is_not_started_again(box):
    box.serve(_result("overdue"))
    done = _guard_run(box)
    assert done.returncode == 1 and done.stdout == b"" and box.ran() == 0
    assert done.stderr.count(b"\n") == 1 and b"ran past its time limit" in done.stderr
    assert b"guard.py" in done.stderr


def test_several_guards_are_asked_one_at_a_time_and_a_refusal_wins(box):
    advice = _named(box, "advice.py", "")
    engine = box.serve(_result("done", 0), _result("done", 2, "", "no"))
    done = _guard_run(box, advice, box.script)
    assert done.returncode == 2 and b"no" in done.stderr
    assert _asked(engine) == [[str(advice)], [str(box.script)]] and box.ran() == 0


@pytest.mark.parametrize("first", [_result("lost"), _result("not_started")])
def test_a_guard_the_host_gave_up_on_does_not_stop_the_next_ask(box, first):
    second = _named(box, "second.py", "")
    engine = box.serve(first, _result("done", 0))
    done = _guard_run(box, box.script, second)
    assert done.returncode == 2 and b"refused" in done.stderr
    assert len(engine.requests) == 2 and box.ran() == 1


def test_after_a_held_answer_the_rest_start_directly_without_asking(box):
    second = _named(box, "second.py", box.script.read_text(encoding="utf-8"))
    engine = box.serve(_result("held"))
    done = _guard_run(box, box.script, second)
    assert done.returncode == 2 and b"refused" in done.stderr
    assert len(engine.requests) == 1 and box.ran() == 2


@pytest.mark.deliberate_wall_clock(reason="the slow guard sleeps on; a refusal must end the call")
def test_a_refusal_ends_a_slow_direct_guard_and_names_it(box):
    slow = _named(box, "slow.py", "import time\ntime.sleep(30)\n")
    started = time.monotonic()
    done = _guard_run(box, slow, box.script)
    assert time.monotonic() - started < 15
    assert done.returncode == 2 and b"refused" in done.stderr
    assert b"slow.py was cut short after a refusal" in done.stderr


def test_stdin_over_the_bound_reaches_every_guard_whole(box):
    counting = "import sys\nsys.stderr.write('got %d' % len(sys.stdin.buffer.read()))\nsys.exit(2)\n"
    first, second = _named(box, "first.py", counting), _named(box, "second.py", counting)
    engine = box.serve(_result("done"))
    payload = _EVENT + b" " * (1024 * 1024 + 4096)
    done = _guard_run(box, first, second, payload=payload)
    assert done.returncode == 2 and b"got %d" % len(payload) in done.stderr
    assert engine.requests == []


def test_a_dying_hook_ends_non_blocking_on_both_routes(box):
    box.script.write_text("import os\nos._exit(1)\n", encoding="utf-8")
    direct = box.run(advisory=False)
    box.serve(_result("lost"))
    hosted = box.run()
    assert direct.returncode == hosted.returncode == 1


def test_the_hooks_own_advisory_argument_does_not_host_it(box):
    engine = box.serve(_result("lost"))
    done = box.run(words=["--", sys.executable, str(box.script), "--advisory"], advisory=False)
    assert done.returncode == 2 and engine.requests == [] and box.ran() == 1


@pytest.mark.parametrize("options", [["-u"], ["-I"], ["-B"], ["-X", "utf8"]])
def test_interpreter_options_run_the_hook_and_are_never_hosted(box, options):
    engine = box.serve(_result("lost"))
    done = box.run(words=["--", sys.executable, *options, str(box.script)])
    assert done.returncode == 2 and engine.requests == [] and box.ran() == 1


def test_a_bare_python_is_never_taken_from_the_working_directory(box):
    word = "python" if os.name == "nt" else "python3"
    name = "python.exe" if os.name == "nt" else word
    (box.tmp / "work" / name).write_bytes(b"not an interpreter")
    done = box.run(words=["--", word, str(box.script)], advisory=False)
    assert done.returncode == 2 and box.ran() == 1


@pytest.mark.skipif(os.name != "nt", reason="a Windows program lookup")
@pytest.mark.parametrize("as_path", [False, True])
def test_a_program_with_a_dot_in_its_name_is_found(box, monkeypatch, as_path):
    tools = box.tmp / "tools"
    tools.mkdir()
    shutil.copy2(os.environ["COMSPEC"], tools / "guard3.11.exe")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    named = str(tools / "guard3.11") if as_path else "guard3.11"
    done = box.run(words=["--", named, "/c", "exit", "2"], advisory=False)
    assert done.returncode == 2, done.stderr


@pytest.mark.skipif(os.name != "nt", reason="a Windows program lookup")
def test_an_earlier_command_file_does_not_beat_a_later_program(box, monkeypatch):
    early = box.tmp / "early"
    early.mkdir()
    (early / "python.cmd").write_bytes(b"@exit /b 7\r\n")
    later = os.path.dirname(sys.executable)
    monkeypatch.setenv("PATH", os.pathsep.join([str(early), later, os.environ["PATH"]]))
    done = box.run(words=["--", "python", str(box.script)], advisory=False)
    assert done.returncode == 2, done.stderr


def test_a_program_that_cannot_be_found_says_so(box):
    done = box.run(words=["--", "nothing3.11", str(box.script)], advisory=False)
    assert done.returncode == 127 and b"nothing3.11" in done.stderr and box.ran() == 0
