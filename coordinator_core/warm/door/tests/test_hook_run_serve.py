"""`hook-run --serve` on Windows: a launcher built from this tree against an isolated test engine."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

import psutil
import pytest

from coordinator_core.benchmarks import hook_run_serve_compare as driver
from coordinator_core.warm.tests.door_test_support import DOOR_CORE_C, DOOR_DIR, DOOR_WINDOWS_C, pipe_name_for
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name != "nt", reason="door.c is the Windows door"),
]

_DISPATCH = ["--stdin-hook", "hooks.dispatch_event"]
_SUBMIT = ["--stdin-hook", "hooks.submit_engine_ask"]
_WAIT_S = 30.0


def _compile(out_dir: Path, *defines: str) -> Path:
    from coordinator_core.warm.door import build

    try:
        kind, compiler = build._find_compiler(None)
    except SystemExit:
        pytest.skip("no Windows C compiler available")
    out = out_dir / "hook-run.exe"
    if kind == "clang":
        cmd = [compiler, "-O1", *(f"-D{d}" for d in defines), f"-I{DOOR_DIR}", "-o", str(out),
               str(DOOR_WINDOWS_C), str(DOOR_CORE_C), "-ladvapi32", "-lshell32"]
    else:
        cmd = [compiler, "/nologo", "/O2", *(f"/D{d}" for d in defines), f"/I{DOOR_DIR}", f"/Fe:{out}",
               str(DOOR_WINDOWS_C), str(DOOR_CORE_C), "/link", "Advapi32.lib", "Shell32.lib"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(out_dir),
                          **no_console_creationflags())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


@pytest.fixture(scope="module")
def launcher(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("serve"))


@pytest.fixture(scope="module")
def test_launcher(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("serve-test"), "DOOR_TEST_BUILD")


class Serve:
    """One serve process: `send` writes a request line, `answer` waits for the line with that id."""

    def __init__(self, rig: driver.Rig, env: Optional[dict] = None) -> None:
        self.rig = rig
        self.answers: dict = {}
        self.order: list = []
        self.err = b""
        self._news = threading.Condition()
        self.proc = subprocess.Popen(
            [str(rig.launcher), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**rig.env(), **(env or {})}, cwd=str(rig.tmp), **no_console_creationflags())
        self._readers = [threading.Thread(target=self._read_answers, daemon=True),
                         threading.Thread(target=self._read_errors, daemon=True)]
        for reader in self._readers:
            reader.start()

    def _read_answers(self) -> None:
        for raw in self.proc.stdout:
            answer = json.loads(raw)
            with self._news:
                assert answer["id"] not in self.answers, "answered twice"
                self.answers[answer["id"]] = answer
                self.order.append(answer["id"])
                self._news.notify_all()

    def _read_errors(self) -> None:
        for raw in self.proc.stderr:
            with self._news:
                self.err += raw
                self._news.notify_all()

    def write(self, line: bytes) -> None:
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def send(self, ident, args: list, stdin: bytes = b"", env: Optional[dict] = None, cwd: Optional[Path] = None) -> None:
        self.write(json.dumps({"id": ident, "args": args, "stdin": stdin.decode("utf-8"),
                               "env": {**self.rig.env(), **(env or {})},
                               "cwd": str(cwd or self.rig.work)}).encode("utf-8") + b"\n")

    def until(self, ready, what: str) -> None:
        with self._news:
            assert self._news.wait_for(ready, _WAIT_S), f"{what}; stderr {self.err!r}"

    def answer(self, ident) -> dict:
        self.until(lambda: ident in self.answers, f"no answer for {ident!r}")
        return self.answers[ident]

    def dropped(self, ident, why: str) -> None:
        line = f"hook-run --serve: dropped {json.dumps(ident)}: {why}\n".encode()
        self.until(lambda: line in self.err.replace(b"\r", b""), f"no reason line for {ident!r}")
        assert ident not in self.answers

    def end(self) -> int:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        return self.exit_code()

    def exit_code(self) -> int:
        code = self.proc.wait(_WAIT_S)
        for reader in self._readers:
            reader.join(_WAIT_S)
        return code

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.exit_code()


@contextlib.contextmanager
def _serving(rig: driver.Rig, env: Optional[dict] = None) -> Iterator[Serve]:
    serve = Serve(rig, env)
    try:
        yield serve
    finally:
        serve.close()


def _rig(launcher: Path, tmp_path: Path) -> driver.Rig:
    rig = driver.Rig(launcher, tmp_path)
    rig.wipe()
    return rig


def _payload(rig: driver.Rig, command: str = "ls -la") -> bytes:
    return driver._hook_payload(command, rig)


def _python(code: str) -> list:
    """Runs `code` as a child: no rule knows the leg, so the command always starts."""
    return ["--when-applies=no-such-leg", "--", sys.executable, "-c", code]


def _one_shot(rig: driver.Rig, args: list, stdin: bytes, env: Optional[dict] = None) -> tuple:
    result = driver.one_shot(rig, args, stdin, {**rig.env(), **(env or {})}, rig.work)
    assert not result.error, result.error
    return result.code, result.out, result.err


def _bytes(answer: dict) -> tuple:
    return answer["code"], answer["out"].encode("utf-8"), answer["err"].encode("utf-8")


def test_many_requests_in_flight_are_each_answered_once(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    with rig.engine("running"), _serving(rig) as serve:
        serve.send("slow", _python("import time; time.sleep(3); print('slow')"))
        for i in range(31):
            serve.send(i, _DISPATCH, _payload(rig), env={driver.OVERRIDE_KEY: f"value-{i}"})
        for i in range(31):
            assert f"override=value-{i}\"" in serve.answer(i)["out"]
        assert serve.answer("slow")["out"].split() == ["slow"]
        assert serve.order[-1] == "slow"
        assert serve.end() == 0
        assert serve.err == b""


def test_env_cwd_and_stdin_belong_to_one_request(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    other = rig.tmp / "other"
    other.mkdir()
    show = _python("import os, sys; print(os.environ.get('HRSC_ONLY'), os.getcwd(), sys.stdin.read()); sys.exit(5)")
    with _serving(rig) as serve:
        serve.send(1, show, b"one", env={"HRSC_ONLY": "first"})
        serve.send(2, show, b"two", cwd=other)
        assert _bytes(serve.answer(1)) == (5, f"first {rig.work} one\r\n".encode(), b"")
        assert _bytes(serve.answer(2)) == (5, f"None {other} two\r\n".encode(), b"")


def test_wide_text_is_converted_as_the_c_runtime_does(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    cut, invalid = [["--stdin-hook", "hooks.foreign_hook", "--", name, "x.py"] for name in ("no-\u65e5-such", "no-\xf6-such")]
    with _serving(rig) as serve:
        serve.send(1, cut)
        assert _bytes(serve.answer(1)) == _one_shot(rig, cut, b"") == (
            127, b"", b"coordinator-door: no-?-such: command not found\r\n")
        serve.send(2, invalid)
        assert b"\xf6" in _one_shot(rig, invalid, b"")[2]
        assert serve.answer(2)["err"] == "coordinator-door: no-\ufffd-such: command not found\r\n"
        assert serve.end() == 0
        assert serve.err == b""


def test_a_malformed_line_gets_no_answer_and_harms_no_other(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    ok = _python("print(1)")
    bad = [{"id": 1}, {"id": 2, "args": ok, "cwd": "relative"}, {"id": 3, "args": ok, "cwd": str(rig.tmp / "none")},
           {"id": 4, "args": ["a" * 33000]}, {"id": 5, "args": ok, "env": {"": "x"}}, {"args": ok}]
    with _serving(rig) as serve:
        serve.write(b"not json\n" + b"".join(json.dumps(b).encode() + b"\n" for b in bad))
        serve.send("good", ok)
        serve.write(b'{"id": 6, "args": []')
        assert serve.end() == 0
        assert list(serve.answers) == ["good"]
        assert serve.err.count(b"hook-run --serve: dropped ") == 8


def test_only_a_submission_leaves_the_caller_pid_out(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    body = json.loads(_payload(rig))
    body.update(tool_name="Workflow", tool_input={"name": "coordinator:engine-ask", "args": {"ask": "x"}})
    with rig.engine("running") as requests, _serving(rig) as serve:
        for ident, args, stdin in (("other", _DISPATCH, _payload(rig)), ("ask", _SUBMIT, _payload(rig)),
                                   ("routed", _DISPATCH, json.dumps(body).encode())):
            serve.send(ident, args, stdin)
            serve.answer(ident)
        assert [r["_caller"] for r in requests] == [{"pid": str(serve.proc.pid)}, {}, {}]


def test_a_cut_off_request_does_nothing_more(test_launcher: Path, tmp_path: Path) -> None:
    rig = _rig(test_launcher, tmp_path)
    limit = {"COORDINATOR_DOOR_TEST_CALL_S": "1"}
    with rig.engine("restarting"):
        expected = _one_shot(rig, _DISPATCH, _payload(rig), env=limit)
    assert b"The op did not run" in expected[2]
    rig.wipe()
    with _serving(rig) as serve:
        with rig.engine("restarting"):
            serve.send(1, _DISPATCH, _payload(rig), env=limit)
            assert _bytes(serve.answer(1)) == expected
        with rig.engine("running") as requests:
            before = {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)}
            for marker in rig.runtime.rglob("restart.marker"):
                marker.unlink()
            time.sleep(1.5)
            assert requests == []
            assert {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)} <= before
            assert not list(rig.work.rglob("ask-spool/*"))
            serve.send(2, _DISPATCH, _payload(rig))
            assert "engine override" in serve.answer(2)["out"]
            assert len(requests) == 1


def test_an_ask_cut_off_is_spooled_once_and_never_delivered(test_launcher: Path, tmp_path: Path) -> None:
    rig = _rig(test_launcher, tmp_path)
    with _serving(rig) as serve:
        with rig.engine("restarting"):
            serve.send(1, _SUBMIT, _payload(rig), env={"COORDINATOR_DOOR_TEST_CALL_S": "1"})
            assert "SPOOLED as" in serve.answer(1)["out"]
        with rig.engine("running") as requests:
            for marker in rig.runtime.rglob("restart.marker"):
                marker.unlink()
            time.sleep(1.5)
            assert requests == []
            assert len(list(rig.work.rglob("ask-spool/*.json"))) == 1


def test_a_crash_ends_serve_with_1_and_no_further_answer(test_launcher: Path, tmp_path: Path) -> None:
    rig = _rig(test_launcher, tmp_path)
    with _serving(rig) as serve:
        serve.send("slow", _python("import time; time.sleep(3); print('slow')"))
        serve.send("crash", _DISPATCH, _payload(rig), env={"COORDINATOR_DOOR_TEST_CRASH": "1"})
        assert serve.exit_code() == 1
        assert serve.answers == {}
        assert b'dropped "crash": the request crashed' in serve.err


@pytest.mark.parametrize("how", ["renamed", "replaced"])
def test_a_new_image_ends_serve_after_what_is_in_flight(launcher: Path, tmp_path: Path, how: str) -> None:
    rig = _rig(launcher, tmp_path)
    with _serving(rig) as serve:
        serve.send("slow", _python("import time; time.sleep(3); print('slow')"))
        time.sleep(0.5)
        aside = rig.launcher.with_name("old.exe")
        rig.launcher.rename(aside)
        if how == "replaced":
            rig.launcher.write_bytes(aside.read_bytes())
        assert serve.exit_code() == 0
        assert list(serve.answers) == ["slow"]


@pytest.mark.parametrize("args", [
    [], ["start"], ["server", "more"], ["restart", "more"], [sys.executable, "-c", "open({marker!r}, 'w')"],
    ["server", sys.executable, "-c", "open({marker!r}, 'w')"]], ids=lambda args: "-".join(args[:2]).rpartition("\\")[2] or "none")
def test_the_go_between_takes_no_command(launcher: Path, tmp_path: Path, args: list) -> None:
    rig = _rig(launcher, tmp_path)
    marker = rig.tmp / "marker"
    server = rig.root / "coordinator_core" / "warm" / "server.py"
    server.parent.mkdir(parents=True, exist_ok=True)
    server.write_text(f"open({str(marker)!r}, 'w')\n", encoding="utf-8")
    refused = subprocess.run(
        [str(rig.launcher), "--serve-start-detached", *(a.replace("{marker!r}", repr(str(marker))) for a in args)],
        capture_output=True, env=rig.env(), cwd=str(rig.work), timeout=_WAIT_S, **no_console_creationflags())
    time.sleep(1)
    assert refused.returncode == 2 and refused.stdout == b""
    assert refused.stderr.splitlines() == [b"hook-run: --serve-start-detached takes only server or restart"]
    assert not marker.exists()


# The guard goes through hook mode's cold leg; the plain call hands its own streams to the child.
@pytest.mark.parametrize("step, args, why, may_start", [
    ("append", _DISPATCH, "out of memory", True),
    ("pipe", _DISPATCH, "out of pipes or threads", False),
    ("capture", _DISPATCH, "out of pipes or threads", False),
    ("capture", ["hooks.dispatch_event"], "out of pipes or threads", False),
    ("feed", ["hooks.dispatch_event"], "out of pipes or threads", False),
])
def test_a_request_that_ran_out_of_something_gets_no_answer(
        test_launcher: Path, tmp_path: Path, step: str, args: list, why: str, may_start: bool) -> None:
    rig = _rig(test_launcher, tmp_path)
    started = rig.tmp / "started"
    (rig.root / "coordinator" / "bin" / "hook-run.py").write_text(
        f"import sys\nopen({str(started)!r}, 'w').close()\nsys.stdin.read()\nprint('{{}}')\n", encoding="utf-8")
    with rig.engine("stopped"), _serving(rig) as serve:
        serve.send("lost", args, _payload(rig), env={"COORDINATOR_DOOR_TEST_FAIL": step})
        serve.dropped("lost", why)
        assert may_start or not started.exists()
        serve.send("next", args, _payload(rig))
        serve.answer("next")


@pytest.mark.parametrize("gone", ["script", "directory"])
def test_a_guard_that_cannot_be_started_is_not_an_allow(launcher: Path, tmp_path: Path, gone: str) -> None:
    rig = _rig(launcher, tmp_path)
    where = rig.tmp / "leaving"
    where.mkdir()

    def hang_up(_request: dict) -> bytes:
        where.rename(rig.tmp / "left")
        return b""

    args = ["--stdin-hook", "hooks.preuse_bash_dispatch"]
    with contextlib.ExitStack() as stack:
        if gone == "script":
            (rig.root / "coordinator" / "bin" / "hook-run.py").unlink()
            stack.enter_context(rig.engine("stopped"))
            assert b"systemMessage" in _one_shot(rig, args, _payload(rig))[1]
        else:
            stack.callback(driver.TestEngine(pipe_name_for(rig.root), reply_for=hang_up).close)
        with _serving(rig) as serve:
            serve.send(1, args, _payload(rig), cwd=where)
            serve.dropped(1, "the guard could not be started")


def test_a_full_table_drops_the_next_request_at_once(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    release = threading.Event()

    def hold(_request: dict) -> float:
        release.wait(_WAIT_S)
        return 0.0

    with rig.engine("running", delay_for=hold), _serving(rig) as serve:
        for i in range(32):
            serve.send(i, _DISPATCH, _payload(rig))
        serve.send("over", _DISPATCH, _payload(rig))
        serve.dropped("over", "32 requests are already in flight")
        release.set()
        for i in range(32):
            serve.answer(i)
        serve.send("after", _DISPATCH, _payload(rig))
        serve.answer("after")


def test_a_request_after_the_image_was_replaced_is_dropped_by_its_id(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    with rig.engine("running"), _serving(rig) as serve:
        serve.send("slow", _python("import time; time.sleep(5); print('slow')"))
        time.sleep(0.5)
        rig.launcher.rename(rig.launcher.with_name("old.exe"))
        serve.send("at once", _DISPATCH, _payload(rig))
        serve.dropped("at once", "this launcher was replaced")
        time.sleep(1.5)
        serve.send("later", _DISPATCH, _payload(rig))
        serve.dropped("later", "this launcher was replaced")
        assert serve.answers == {}
        assert serve.exit_code() == 0
        assert list(serve.answers) == ["slow"]


def test_a_decided_refusal_that_cannot_be_written_is_dropped(test_launcher: Path, tmp_path: Path) -> None:
    rig = _rig(test_launcher, tmp_path)
    question = _payload(rig, "rm -rf /")
    with rig.engine("stopped"), _serving(rig) as serve:
        serve.send("told", _DISPATCH, question)
        assert '"permissionDecision":"deny"' in serve.answer("told")["out"].replace(" ", "")
        serve.send("lost", _DISPATCH, question, env={"COORDINATOR_DOOR_TEST_FAIL": "append"})
        serve.dropped("lost", "out of memory")


def test_handles_do_not_grow_with_the_number_of_requests(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    with rig.engine("running"), _serving(rig) as serve:
        process, counts = psutil.Process(serve.proc.pid), []
        for i in range(400):
            serve.send(i, _DISPATCH, _payload(rig))
            serve.answer(i)
            if i in (99, 399):
                time.sleep(1)
                counts.append(process.num_handles())
        assert counts[1] <= counts[0] + 10


@pytest.mark.parametrize("renamed", [False, True], ids=["installed", "renamed"])
def test_a_hung_child_does_not_outlive_the_end_of_the_input(test_launcher: Path, tmp_path: Path, renamed: bool) -> None:
    rig = _rig(test_launcher, tmp_path)
    with _serving(rig, env={"COORDINATOR_DOOR_TEST_END_WAIT_MS": "1000"}) as serve:
        serve.send("hung", _python("import time; time.sleep(60)"))
        child = _wait(lambda: [p for p in psutil.Process(serve.proc.pid).children() if "python" in p.name().lower()],
                      "the child did not start")[0]
        if renamed:
            rig.launcher.rename(rig.launcher.with_name("old.exe"))
            time.sleep(3)
            assert serve.proc.poll() is None
        assert serve.end() == 0
        serve.dropped("hung", "the input ended before it finished")
        assert psutil.wait_procs([child], 5)[1] == []


def test_serve_ends_with_1_when_its_answers_cannot_be_written(launcher: Path, tmp_path: Path) -> None:
    rig = _rig(launcher, tmp_path)
    serve = subprocess.Popen([str(rig.launcher), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=rig.env(), cwd=str(rig.tmp), **no_console_creationflags())
    try:
        serve.stdout.close()
        serve.stdin.write(json.dumps({"id": 1, "args": _python("print(1)"), "env": rig.env()}).encode() + b"\n")
        serve.stdin.flush()
        assert serve.wait(_WAIT_S) == 1
    finally:
        serve.kill()
        serve.stdin.close()


def test_an_ask_whose_spool_write_is_stuck_is_not_called_lost(test_launcher: Path, tmp_path: Path) -> None:
    rig = _rig(test_launcher, tmp_path)
    slow = {"COORDINATOR_DOOR_TEST_CALL_S": "1", "COORDINATOR_DOOR_TEST_SPOOL_STALL_MS": "2500"}
    with rig.engine("restarting"), _serving(rig) as serve:
        serve.send(1, _SUBMIT, _payload(rig), env=slow)
        out = serve.answer(1)["out"]
        assert "list recent runs under state/warp before re-submitting" in out and "the run may be minted" in out
        assert not list(rig.work.rglob("ask-spool/*.json"))
        _wait(lambda: list(rig.work.rglob("ask-spool/*.json")), "the write that had begun did not finish")


# A stand-in engine: writes its pid, then answers one call after another until told to stop. It ends
# itself: a test may not kill a process that has left its tree.
_ENGINE = '''
import _winapi, json, os, threading
threading.Timer(90, os._exit, [1]).start()
with open({pid!r}, "w") as f: f.write(str(os.getpid()))
reply = json.dumps({{"jsonrpc": "2.0", "id": 1, "result": {{"stdout": "stand-in\\n", "stderr": "", "exit_code": 0}}}}).encode() + b"\\n"
while True:
    pipe = _winapi.CreateNamedPipe({name!r}, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, 255, 65536, 65536, 0, 0)
    try:
        try: _winapi.ConnectNamedPipe(pipe, False)
        except OSError as exc:
            if exc.winerror != 535: raise
        got = b""
        while b"\\n" not in got: got += _winapi.ReadFile(pipe, 65536)[0]
        if got == b"stop\\n": os._exit(0)
        _winapi.WriteFile(pipe, reply)
        try: _winapi.ReadFile(pipe, 1)
        except OSError: pass
    except OSError: pass
    finally: _winapi.CloseHandle(pipe)
'''


def _wait(ready, what: str):
    until = time.monotonic() + _WAIT_S
    while time.monotonic() < until:
        got = ready()
        if got:
            return got
        time.sleep(0.05)
    pytest.fail(what)


@contextlib.contextmanager
def _hanging_up(rig: driver.Rig) -> Iterator[None]:
    server = driver.TestEngine(pipe_name_for(rig.root), reply_for=lambda _request: b"")
    try:
        yield
    finally:
        server.close()


def _end_tree(pid: int) -> None:
    """Ends `pid` and each live descendant, one recorded pid at a time."""
    root = psutil.Process(pid)
    for process in [*root.children(recursive=True), root]:
        with contextlib.suppress(psutil.NoSuchProcess):
            process.kill()


@pytest.mark.parametrize("how", ["start", "restart"])
def test_the_engine_survives_the_end_of_serves_process_tree(launcher: Path, tmp_path: Path, how: str) -> None:
    rig = _rig(launcher, tmp_path)
    pid_file = rig.tmp / "engine.pid"
    engine = rig.root / "coordinator_core" / "warm" / "server.py"
    engine.parent.mkdir(parents=True, exist_ok=True)
    engine.write_text(_ENGINE.format(pid=str(pid_file), name=pipe_name_for(rig.root)), encoding="utf-8")
    if how == "restart":
        (rig.root / "coordinator" / "bin" / "warm-engine-stop.py").write_text(
            "import subprocess, sys\nassert sys.argv[1:] == ['--restart']\n"
            f"subprocess.Popen([sys.executable, {str(engine)!r}], creationflags=0x08000200)\n", encoding="utf-8")
        # An engine that hangs up unanswered, then a cold guard past its deadline: the door restarts it.
        (rig.root / "coordinator" / "bin" / "hook-run.py").write_text("import time\ntime.sleep(20)\n", encoding="utf-8")
    args = ["--stdin-hook", "hooks.preuse_bash_dispatch"] if how == "restart" else _DISPATCH
    pid = 0
    with _serving(rig) as serve:
        try:
            with _hanging_up(rig) if how == "restart" else rig.engine("stopped"):
                serve.send(1, args, _payload(rig))
                serve.answer(1)
                pid = int(_wait(lambda: pid_file.exists() and pid_file.read_text(), "no engine was started"))
            _wait(lambda: not [p for p in psutil.Process(serve.proc.pid).children() if p.name() == "hook-run.exe"],
                  "the go-between did not exit")
            assert pid not in {p.pid for p in psutil.Process(serve.proc.pid).children(recursive=True)}
            _end_tree(serve.proc.pid)
            serve.exit_code()
            assert psutil.pid_exists(pid), "the engine ended with serve's process tree"
            assert b"stand-in" in _one_shot(rig, _DISPATCH, _payload(rig))[1]
            assert int(pid_file.read_text()) == pid
        finally:
            if pid:
                with contextlib.suppress(OSError), open(pipe_name_for(rig.root), "r+b", buffering=0) as pipe:
                    pipe.write(b"stop\n")
                _wait(lambda: not psutil.pid_exists(pid), "the stand-in engine did not stop")


@pytest.mark.cadence
@pytest.mark.parametrize("case", [pytest.param(case, id=name) for name, case in driver.CASES + driver.SERVE_CASES])
def test_the_compare_drivers_case(case: Callable, launcher: Path, tmp_path: Path) -> None:
    assert case(launcher, tmp_path / "case") == []
