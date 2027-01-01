"""The foreign hook host: script fidelity, one host per root, the cap, and death with its engine.

A sleeping stand-in process plays the engine server; `_in_warm_engine` and `_server_identity`
are the only seams replaced.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

from coordinator_core.ask_spool.record import pid_create_time
from coordinator_core.warm import foreign_hook_host as host
from coordinator_core.win_portability import no_console_creationflags

REPO_ROOT = Path(__file__).resolve().parents[3]

ECHO = """
    import json, os, sys
    event = json.loads(sys.stdin.buffer.read())
    with open(os.environ["SIDE"], "a") as side:
        side.write(f"{os.getpid()}\\n")
    print("saw", event["n"], os.environ.get("MARK"), os.path.basename(os.getcwd()))
    sys.stdout.flush()
    sys.stdout.buffer.write(b"raw\\n")
    print("warn", file=sys.stderr)
    sys.exit(int(event.get("exit", 0)))
"""

SLEEP = """
    import os, sys, time
    open(os.environ["STARTED"], "w").close()
    time.sleep(60)
"""


def _script(root: Path, name: str, body: str) -> str:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return str(path)


class Engine:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            **no_console_creationflags(),
        )
        self.identity = (self.proc.pid, pid_create_time(self.proc.pid))

    def stop(self, how: str) -> None:
        if how == "crash":
            self.proc.stdin.close()
        else:
            self.proc.kill()
        self.proc.wait(timeout=10)


def socket_folders(monkeypatch) -> list[str]:
    """The socket folder of every host started from here on. A host ended by force leaves its own behind."""
    made: list[str] = []
    make = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs) -> str:
        folder = make(*args, **kwargs)
        if kwargs.get("prefix") == "fhh-":
            made.append(folder)
        return folder

    monkeypatch.setattr(host.tempfile, "mkdtemp", mkdtemp)
    return made


@pytest.fixture
def engines(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(host, "_in_warm_engine", lambda: True)
    made: list[Engine] = []
    folders = socket_folders(monkeypatch)

    def make() -> Engine:
        engine = Engine()
        made.append(engine)
        monkeypatch.setattr(host, "_server_identity", lambda: engine.identity)
        return engine

    yield make
    for engine in made:
        if engine.proc.poll() is None:
            engine.stop("kill")
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def engine(engines):
    return engines()


def _env(tmp_path: Path, **extra: str) -> dict:
    return {**os.environ, "SIDE": str(tmp_path / "side.txt"), "STARTED": str(tmp_path / "started"), **extra}


def _run(root, script, tmp_path, event=None, *, seconds=20.0, env=None):
    return host.run_hook(
        str(root),
        script,
        json.dumps(event or {"n": 1}).encode(),
        env or _env(tmp_path),
        str(tmp_path),
        time.monotonic() + seconds,
    )


def _direct(script, tmp_path, event, env):
    done = subprocess.run(
        [sys.executable, script],
        input=json.dumps(event).encode(),
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        timeout=30,
        **no_console_creationflags(),
    )
    return done.returncode, done.stdout, done.stderr


def _records(settings: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in settings.glob("state/foreign-hook-hosts/*/*.json")]


def _live(tmp_path: Path) -> list[int]:
    return [r["pid"] for r in _records(tmp_path / "settings") if host._record_alive(r)]


def _gone_within(records: list[dict], seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while any(host._record_alive(r) for r in records):
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def _wait_for(path: Path, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.02)


def _in_thread(*args, **kwargs):
    results: list = []
    thread = threading.Thread(target=lambda: results.append(_run(*args, **kwargs)))
    thread.start()
    return thread, results


CLIENT = """
import base64, json, sys, time
from coordinator_core.warm import foreign_hook_host as host
config = json.loads(sys.stdin.read())
host._in_warm_engine = lambda: True
host._server_identity = lambda: tuple(config["identity"])
out = []
for n in range(10):
    result = host.run_hook(config["root"], config["script"], json.dumps({"n": n, "exit": n % 2}).encode(),
                           config["env"], config["cwd"], time.monotonic() + 30)
    out.append([result.code, result.stdout.decode(), result.stderr.decode()])
print(json.dumps(out))
"""


def test_two_client_processes_share_one_host_and_match_python(engine, tmp_path):
    root = tmp_path / "plugin"
    script = _script(root, "echo.py", ECHO)
    env = _env(tmp_path, MARK="m")
    config = json.dumps(
        {"identity": engine.identity, "root": str(root), "script": script, "env": env, "cwd": str(tmp_path)}
    )
    clients = [
        subprocess.Popen(
            [sys.executable, "-c", CLIENT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=str(REPO_ROOT),
            **no_console_creationflags(),
        )
        for _ in range(2)
    ]
    answers = [json.loads(c.communicate(config, timeout=90)[0]) for c in clients]
    ran = (tmp_path / "side.txt").read_text().split()

    assert len(set(ran)) == 1, answers
    # (exit code, stderr) per call: a call no host answered has no code, and stderr names why
    assert len(ran) == 20, [[(code, err) for code, _, err in got] for got in answers]
    direct_env = {**env, "SIDE": str(tmp_path / "direct.txt")}
    for got in answers:
        for n, (code, out, err) in enumerate(got):
            want = _direct(script, tmp_path, {"n": n, "exit": n % 2}, direct_env)
            assert (code, out.encode(), err.encode()) == want


@pytest.mark.parametrize("how", ["crash", "kill"])
def test_host_ends_with_its_engine_even_mid_script(engine, tmp_path, how):
    root = tmp_path / "plugin"
    script = _script(root, "sleep.py", SLEEP)
    thread, results = _in_thread(root, script, tmp_path, seconds=40)
    _wait_for(tmp_path / "started")
    records = _records(tmp_path / "settings")

    engine.stop(how)

    assert _gone_within(records)
    thread.join(timeout=20)
    assert results[0].code is None


def test_roll_keeps_the_new_engines_host_and_drops_the_old(engines, tmp_path, monkeypatch):
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", SLEEP)
    echo = _script(root, "echo.py", ECHO)
    old = engines()
    thread, results = _in_thread(root, sleeper, tmp_path, seconds=40)
    _wait_for(tmp_path / "started")
    old_records = _records(tmp_path / "settings")

    engines()
    assert _run(root, echo, tmp_path).code == 0
    new_records = [r for r in _records(tmp_path / "settings") if r["pid"] != old_records[0]["pid"]]
    assert host._record_alive(old_records[0]), "a new engine never kills the old one's host"

    old.stop("kill")

    assert _gone_within(old_records)
    assert host._record_alive(new_records[0])
    thread.join(timeout=20)
    assert results[0].code is None


def test_cap_closes_the_least_recently_used_idle_host(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "MAX_HOSTS", 2)
    pids = []
    for name in ("a", "b", "c"):
        script = _script(tmp_path / name, "echo.py", ECHO)
        assert _run(tmp_path / name, script, tmp_path).code == 0
        pids.append(int((tmp_path / "side.txt").read_text().split()[-1]))
        assert len(_live(tmp_path)) <= 2

    assert host.start_host(str(tmp_path / "d")) is False, "start_host makes no room"
    assert len(_live(tmp_path)) == 2
    assert not host._alive(pids[0], None) and host._alive(pids[1], None)


def _submit(
    root, script, tmp_path, *, args=(), event=None, env=None, timeout=30.0, interpreter=sys.executable, **options
):
    ticket = uuid.uuid4().hex
    answer = host.submit(
        str(root),
        interpreter,
        script,
        args,
        json.dumps(event or {"n": 1}).encode(),
        env or _env(tmp_path),
        str(tmp_path),
        timeout,
        ticket,
        **options,
    )
    return ticket, answer


def _finish(root, ticket, answer, seconds: float = 20.0, *, lane: str = ""):
    end = time.monotonic() + seconds
    while answer.state == "running":
        assert time.monotonic() < end, "still running"
        time.sleep(0.1)
        answer = host.result(str(root), ticket, lane=lane)
    return answer


def test_queued_calls_behind_a_sleeping_script_are_withdrawn_and_never_run(engine, tmp_path):
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", "import os, time\nopen(os.environ['STARTED'], 'w').close()\ntime.sleep(4)\n")
    echo = _script(root, "echo.py", ECHO)
    ticket, first = _submit(root, sleeper, tmp_path)
    assert first.state == "running"
    answers: list = []

    def call() -> None:
        began = time.monotonic()
        answer = _submit(root, echo, tmp_path)[1]
        answers.append((answer.state, time.monotonic() - began))

    threads = [threading.Thread(target=call) for _ in range(9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert [state for state, _ in answers] == ["not_started"] * 9
    assert max(took for _, took in answers) < 1.0, answers
    assert _finish(root, ticket, first).state == "done"
    assert _submit(root, echo, tmp_path)[1].state == "done"
    assert len((tmp_path / "side.txt").read_text().split()) == 1, "a withdrawn call ran"


def test_changed_module_beside_a_script_outside_the_root_is_read_afresh(engine, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    _script(elsewhere, "beside.py", "VALUE = 'one'\n")
    script = _script(elsewhere, "use.py", "import beside\nprint(beside.VALUE)\n")

    assert (done := _run(tmp_path / "plugin", script, tmp_path)).stdout.strip() == b"one", (done.code, done.stderr)
    _script(elsewhere, "beside.py", "VALUE = 'three'\n")
    assert _run(tmp_path / "plugin", script, tmp_path).stdout.strip() == b"three"


def test_two_scripts_with_a_same_named_helper_each_get_their_own(engine, tmp_path):
    scripts = []
    for name in ("first", "second"):
        _script(tmp_path / name, "helper.py", f"NAME = '{name}'\n")
        scripts.append(_script(tmp_path / name, "use.py", "import helper\nprint(helper.NAME)\n"))

    got = [_run(tmp_path / "plugin", script, tmp_path).stdout.strip() for script in scripts]

    assert got == [b"first", b"second"]


def test_a_daemon_thread_writes_nothing_into_the_next_call(engine, tmp_path):
    root = tmp_path / "plugin"
    leaver = _script(
        root,
        "leave.py",
        """
        import os, sys, threading, time
        def chatter():
            while True:
                os.write(1, b"late\\n")
                time.sleep(0.01)
        threading.Thread(target=chatter, daemon=True).start()
        print("left")
        """,
    )
    slow = _script(root, "slow.py", "import time\ntime.sleep(0.3)\nprint('clean')\n")

    first = _run(root, leaver, tmp_path)
    second = _run(root, slow, tmp_path)

    assert first.code == 0 and b"left" in first.stdout
    assert second.stdout.split() == [b"clean"]
    assert second.started_host, "the host with a live thread took another call"
    again = _submit(root, leaver, tmp_path)[1]
    assert (again.state, again.stderr) == ("not_started", b"direct only")
    assert host.start_host(str(root), sys.executable, _env(tmp_path), [leaver]) is False
    _script(root, "leave.py", "print('stays')\n")
    assert _submit(root, leaver, tmp_path)[1].stdout.strip() == b"stays"


def test_a_compiled_extension_outside_the_stdlib_makes_the_script_direct_only(engine, tmp_path):
    for name in ("_uuid", "_lzma", "_bz2", "_decimal"):
        origin = getattr(importlib.util.find_spec(name), "origin", None)
        if origin and origin.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)):
            break
    else:
        pytest.skip("no copyable extension module")
    root = tmp_path / "plugin"
    root.mkdir()
    shutil.copy2(origin, root / os.path.basename(origin))
    script = _script(root, "ext.py", f"import {name}\nprint('ok')\n")

    assert _submit(root, script, tmp_path)[1].stdout.strip() == b"ok"
    assert _submit(root, script, tmp_path)[1].stderr == b"direct only"


def test_process_state_a_script_changes_is_restored(engine, tmp_path):
    root = tmp_path / "plugin"
    script = _script(
        root,
        "state.py",
        """
        import logging, signal, socket, sys, warnings
        print(socket.getdefaulttimeout(), hasattr(sys, "mine"), signal.getsignal(signal.SIGINT).__name__,
              warnings.filters[0][0], len(logging.getLogger("mine").handlers), len(sys.argv))
        socket.setdefaulttimeout(3)
        sys.mine = 1
        signal.signal(signal.SIGINT, lambda *a: None)
        warnings.simplefilter("error")
        logging.getLogger("mine").addHandler(logging.NullHandler())
        """,
    )

    first = _run(root, script, tmp_path)
    second = _run(root, script, tmp_path)

    assert first.code == 0 and first.stdout == second.stdout


def test_args_environment_and_interpreter_are_the_callers(engine, tmp_path):
    root = tmp_path / "plugin"
    script = _script(root, "seen.py", "import json, os, sys\nprint(json.dumps([sys.argv[1:], sorted(os.environ)]))\n")
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
    env["ONLY"] = "this"

    answer = _submit(root, script, tmp_path, args=("a", "b c"), env=env, interpreter=None)[1]

    args, names = json.loads(answer.stdout)
    assert args == ["a", "b c"]
    direct = subprocess.run(
        [sys.executable, script], env=env, capture_output=True, **no_console_creationflags()
    )
    # external-constraint: an interpreter may add names at its own start (LC_CTYPE, a site hook).
    assert "ONLY" in names and names == [n for n in json.loads(direct.stdout)[1] if n in env]
    missing = _submit(root, script, tmp_path, interpreter="no-such-python")[1]
    assert missing.state == "not_started"


@pytest.mark.parametrize("why", ["timeout", "abandoned"])
def test_an_overdue_script_is_ended_with_the_processes_it_started(engine, tmp_path, monkeypatch, why):
    if why == "abandoned":
        monkeypatch.setattr(host, "ABANDON_SECS", host._REPLY_SECS + 1.0)  # past submit's own wait
    root = tmp_path / "plugin"
    script = _script(
        root,
        "spawns.py",
        """
        import os, subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with open(os.environ["STARTED"] + ".tmp", "w") as out:
            out.write(str(child.pid))
        os.replace(os.environ["STARTED"] + ".tmp", os.environ["STARTED"])
        time.sleep(60)
        """,
    )
    ticket, answer = _submit(root, script, tmp_path, timeout=3.0 if why == "timeout" else 60.0)
    assert answer.state == "running"
    _wait_for(tmp_path / "started")
    child = int((tmp_path / "started").read_text())
    records = _records(tmp_path / "settings")

    assert _gone_within(records, 10.0)
    assert _gone_within([{"pid": child}], 5.0)
    assert host.result(str(root), ticket).state == "lost"


def test_cap_with_every_host_busy_answers_host_cap(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "MAX_HOSTS", 1)
    sleeper = _script(tmp_path / "a", "sleep.py", SLEEP)
    echo = _script(tmp_path / "b", "echo.py", ECHO)
    thread, results = _in_thread(tmp_path / "a", sleeper, tmp_path, seconds=8)
    _wait_for(tmp_path / "started")
    before = _live(tmp_path)

    result = _run(tmp_path / "b", echo, tmp_path, seconds=1.0)

    assert (result.code, result.stderr) == (None, host.NO_ANSWER_CAP)
    assert _live(tmp_path) == before
    thread.join(timeout=20)


def test_hanging_script_loses_its_host_and_the_next_call_starts_another(engine, tmp_path):
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", SLEEP)
    echo = _script(root, "echo.py", ECHO)
    thread, results = _in_thread(root, sleeper, tmp_path, seconds=3)
    _wait_for(tmp_path / "started")
    old = _records(tmp_path / "settings")
    thread.join(timeout=20)

    assert (results[0].code, results[0].stderr) == (None, host.NO_ANSWER)
    assert _gone_within(old)
    again = _run(root, echo, tmp_path)
    assert again.code == 0 and again.started_host


def test_call_that_times_out_in_the_queue_leaves_the_host_alone(engine, tmp_path):
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", SLEEP)
    echo = _script(root, "echo.py", ECHO)
    thread, _ = _in_thread(root, sleeper, tmp_path, seconds=8)
    _wait_for(tmp_path / "started")
    before = _live(tmp_path)

    queued = _run(root, echo, tmp_path, seconds=1.0)

    assert (queued.code, queued.stderr) == (None, host.NO_ANSWER_QUEUED)
    assert _live(tmp_path) == before
    assert not (tmp_path / "side.txt").exists()
    thread.join(timeout=20)


def test_each_call_starts_fresh(engine, tmp_path):
    root = tmp_path / "plugin"
    _script(root, "sibling.py", "VALUE = 'one'\n")
    script = _script(
        root,
        "use.py",
        """
        import os, sibling
        print(sibling.VALUE, os.environ.get("LEAK"), os.path.basename(os.getcwd()))
        sibling.VALUE = "dirty"
        os.environ["LEAK"] = "leaked"
        os.chdir(os.path.dirname(__file__))
        """,
    )
    where = tmp_path.name.encode()
    for _ in range(2):
        assert _run(root, script, tmp_path).stdout.split() == [b"one", b"None", where]

    _script(root, "sibling.py", "VALUE = 'three'\n")
    assert _run(root, script, tmp_path).stdout.split()[0] == b"three"

    _script(root, "use.py", "print('changed')\n")
    assert _run(root, script, tmp_path).stdout.strip() == b"changed"


@pytest.mark.parametrize(
    "body",
    [
        "import sys; sys.stderr.write('blocked\\n'); sys.exit(2)",
        "raise ValueError('boom')",
        "import sys; sys.exit('said no')",
        "import atexit; atexit.register(print, 'bye'); print('hi')",
        "import os, sys; print('x', flush=True); os._exit(3)",
        "import os; os.write(1, b'fd\\n')",
        "import os, sys\nif not os.path.exists('.marker-repo'):\n    sys.exit(0)\nprint('served')",
    ],
)
def test_exit_and_output_match_python(engine, tmp_path, body):
    root = tmp_path / "plugin"
    script = _script(root, "hook.py", body)
    env = _env(tmp_path)

    got = _run(root, script, tmp_path, env=env)
    code, out, err = _direct(script, tmp_path, {"n": 1}, env)

    assert (got.code, got.stdout) == (code, out)
    assert got.stderr.splitlines()[-1:] == err.splitlines()[-1:]


def test_dead_hosts_leftover_record_is_replaced(engine, tmp_path):
    root = tmp_path / "plugin"
    script = _script(root, "echo.py", ECHO)
    assert _run(root, script, tmp_path).code == 0
    record = _records(tmp_path / "settings")[0]
    assert host._kill(record)

    again = _run(root, script, tmp_path)

    assert again.code == 0 and again.started_host
    assert len(_records(tmp_path / "settings")) == 1


def test_host_whose_engine_already_exited_leaves(engine, tmp_path):
    engine.stop("kill")

    host.start_host(str(tmp_path / "plugin"))

    assert _gone_within(_records(tmp_path / "settings"))


def test_racing_callers_start_one_host(engine, tmp_path):
    started: list[bool] = []
    threads = [
        threading.Thread(target=lambda: started.append(host.start_host(str(tmp_path)))) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(started) == [False, True]
    assert len(_records(tmp_path / "settings")) == 1


def test_outside_a_warm_engine_no_host_is_started(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "_in_warm_engine", lambda: False)

    with pytest.raises(RuntimeError):
        host.start_host(str(tmp_path))
    with pytest.raises(RuntimeError):
        _run(tmp_path, "x.py", tmp_path)

    assert not _records(tmp_path / "settings")


@pytest.mark.parametrize(
    "code,out,blocks",
    [
        (2, b"", True),
        (0, b'{"hookSpecificOutput":{"permissionDecision":"deny"}}', True),
        (0, b'{"decision":"block"}', True),
        (0, b'{"systemMessage":"x"}', False),
        (1, b"not json", False),
    ],
)
def test_a_blocking_result_is_recognised(code, out, blocks):
    from coordinator_core.warm import foreign_hook_child

    assert foreign_hook_child._blocks(code, out) is blocks


def test_a_patched_stdlib_function_is_seen(monkeypatch):
    from coordinator_core.warm import foreign_hook_child

    before = foreign_hook_child._stdlib_callables()
    assert not foreign_hook_child._patched(before)
    monkeypatch.setattr(json, "load", lambda *a, **k: None)
    assert foreign_hook_child._patched(before)


def test_a_registry_that_is_os_environs_own_storage_is_not_a_patch(monkeypatch) -> None:
    from coordinator_core.warm import foreign_hook_child

    fake = types.ModuleType("fake_posix")
    fake.environ = os.environ._data
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    is_stdlib = foreign_hook_child._is_stdlib
    monkeypatch.setattr(
        foreign_hook_child, "_is_stdlib", lambda name, *a: name == fake.__name__ or is_stdlib(name, *a)
    )
    before = foreign_hook_child._stdlib_callables()
    monkeypatch.setenv("FAKE_POSIX_WRITTEN", "1")
    assert not foreign_hook_child._patched(before)


def test_a_host_that_dies_at_start_leaves_the_hook_to_a_direct_start(engine, tmp_path, monkeypatch):
    dead = tmp_path / "dead_child.py"
    dead.write_text("raise SystemExit(1)\n", encoding="utf-8")
    monkeypatch.setattr(host, "_CHILD", dead)
    monkeypatch.setattr(host, "_CONNECT_SECS", 30.0)  # a loaded box is slow to see it exit
    script = _script(tmp_path / "root", "hook.py", "print(1)\n")
    _, answer = _submit(tmp_path / "root", script, tmp_path)
    assert (answer.state, answer.stderr) == ("not_started", b"direct only")
    assert host._direct_only(host._server_dir(), os.path.abspath(script))


def _job(script: str, tmp_path: Path, sent: list):
    from coordinator_core.warm import foreign_hook_child as child

    class Conn:
        def send_bytes(self, data):
            sent.append(json.loads(data)["type"])

    request = {"script": script, "args": [], "event": "", "env": dict(os.environ), "cwd": str(tmp_path), "timeout": 5}
    return child.Job(Conn(), request)


def test_a_host_that_cannot_prepare_never_says_started_and_marks_the_hook(tmp_path, monkeypatch):
    from coordinator_core.warm import foreign_hook_child as child

    def broken():
        raise AttributeError("no such thing on this Python")

    class Exited(BaseException):
        pass

    def leave(code):
        raise Exited

    made = child.Host({"key": "00", "idle_secs": 1, "abandon_secs": 5, "marks": str(tmp_path / "marks")})
    monkeypatch.setattr(child, "_stdlib_callables", broken)
    monkeypatch.setattr(child.os, "_exit", leave)
    script = _script(tmp_path / "root", "hook.py", "print(1)\n")
    sent: list = []
    with pytest.raises(Exited):
        made.handle(_job(script, tmp_path, sent))
    assert sent == [] and len(list((tmp_path / "marks").iterdir())) == 1


def test_the_stdlib_is_recognised_without_the_3_10_name_list(monkeypatch):
    from coordinator_core.warm import foreign_hook_child as child

    monkeypatch.delattr(sys, "stdlib_module_names")
    before = child._stdlib_callables()
    assert any(saved.get("__name__") == "json" for _, saved in before if isinstance(saved, dict))
    monkeypatch.setattr(json, "load", lambda *a, **k: None)
    assert child._patched(before)


_CARRIED = {
    "added-attribute": "import json\njson.my_setting = 1\n",
    "class-attribute": "import json\njson.JSONEncoder.my_setting = 1\n",
    "patched-instance": "import json\njson._default_encoder.ensure_ascii = False\n",
    "changed-global": "import shutil\nshutil.COPY_BUFSIZE = 7\n",
    "changed-container": "import keyword\nkeyword.kwlist.append('x')\n",
}


@pytest.mark.parametrize("case", sorted(_CARRIED))
def test_state_a_script_leaves_in_the_stdlib_replaces_the_host(engine, tmp_path, case):
    import urllib.parse  # noqa: F401

    preload = "import json.encoder, urllib.parse\n"
    root = tmp_path / "root"
    warm = _script(root, "warm.py", preload)
    dirty = _script(root, "dirty.py", preload + _CARRIED[case])
    assert _run(root, warm, tmp_path).code == 0
    first = _live(tmp_path)
    assert _run(root, dirty, tmp_path).code == 0
    assert _gone_within([r for r in _records(tmp_path / "settings") if r["pid"] in first])


DENY = """
    import os
    with open(os.environ["SIDE"], "a") as side:
        side.write(f"{os.getpid()}\\n")
    print('{"hookSpecificOutput":{"permissionDecision":"deny"}}')
"""


def test_two_lanes_of_one_root_use_two_hosts(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "echo.py", ECHO)

    assert host.start_host(str(root), sys.executable, _env(tmp_path), lane="guard") is True
    assert host.start_host(str(root), sys.executable, _env(tmp_path), lane="guard") is False
    for lane in ("guard", "effect"):
        ticket, answer = _submit(root, script, tmp_path, lane=lane)
        assert _finish(root, ticket, answer, lane=lane).code == 0

    assert len(set((tmp_path / "side.txt").read_text().split())) == 2
    assert len(_live(tmp_path)) == 2
    env = _env(tmp_path)
    folder = host._server_dir()
    bare = host._record_path(folder, str(root), sys.executable, env)
    assert host._record_path(folder, str(root), sys.executable, env, "") == bare
    assert not bare.exists(), "a lane shares no host with the laneless call"


def test_a_call_in_one_lane_returns_while_the_other_lane_runs(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    slow = _script(root, "slow.py", "import os, time\nopen(os.environ['STARTED'], 'w').close()\ntime.sleep(3)\n")
    echo = _script(root, "echo.py", ECHO)
    ticket, first = _submit(root, slow, tmp_path, lane="effect")
    _wait_for(tmp_path / "started")

    other, answer = _submit(root, echo, tmp_path, lane="guard")
    assert _finish(root, other, answer, lane="guard").code == 0
    assert first.state == "running"
    assert host.result(str(root), ticket, lane="effect").state == "running"
    assert _finish(root, ticket, first, lane="effect").state == "done"


@pytest.mark.parametrize("no_direct", [True, False])
def test_a_denying_script_is_marked_only_without_no_direct(engine, tmp_path, no_direct) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "deny.py", DENY)

    ticket, answer = _submit(root, script, tmp_path, no_direct=no_direct)
    assert b"deny" in _finish(root, ticket, answer).stdout
    ticket, answer = _submit(root, script, tmp_path, no_direct=no_direct)
    again = _finish(root, ticket, answer)

    marks = host._server_dir() / "direct-only"
    if no_direct:
        assert again.state == "done" and b"deny" in again.stdout
        assert len((tmp_path / "side.txt").read_text().split()) == 2
        assert not marks.exists(), "neither mark is written"
    else:
        assert (again.state, again.stderr) == ("not_started", b"direct only")
        assert (marks / "wrongly-declared.jsonl").exists()


@pytest.mark.parametrize("no_direct", [True, False])
def test_a_patched_stdlib_replaces_the_host_and_marks_only_without_no_direct(engine, tmp_path, no_direct) -> None:
    root = tmp_path / "plugin"
    script = _script(
        root,
        "dirty.py",
        "import os, json\nwith open(os.environ['SIDE'], 'a') as s:\n    s.write(f'{os.getpid()}\\n')\n"
        "json.my_setting = 1\n",
    )
    # trap: the host judges only modules loaded before the call, so another script loads json first
    warm = _script(root, "warm.py", "import json\n")

    def call(path: str) -> host.Answer:
        ticket, answer = _submit(root, path, tmp_path, no_direct=no_direct)
        return _finish(root, ticket, answer)

    assert call(warm).code == 0
    assert call(script).state == "done"
    assert call(warm).code == 0
    again = call(script)

    pids = (tmp_path / "side.txt").read_text().split()
    if no_direct:
        assert again.state == "done" and len(set(pids)) == 2
    else:
        assert (again.state, again.stderr) == ("not_started", b"direct only")
        assert len(pids) == 1


def test_a_script_with_its_own_abandon_time_outlives_an_unasked_wait(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(
        root,
        "slow.py",
        "import os, time\nopen(os.environ['STARTED'], 'w').close()\ntime.sleep(8)\nprint('sent')\n",
    )
    ticket, answer = _submit(root, script, tmp_path, abandon=30.0)
    assert answer.state == "running"
    _wait_for(tmp_path / "started")

    time.sleep(7)

    done = _finish(root, ticket, answer)
    assert (done.state, done.stdout.strip()) == ("done", b"sent")


def test_a_script_with_no_abandon_time_is_still_ended(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "sleep.py", SLEEP)
    ticket, answer = _submit(root, script, tmp_path, timeout=60.0)
    assert answer.state == "running"
    _wait_for(tmp_path / "started")
    records = _records(tmp_path / "settings")

    assert _gone_within(records, host.ABANDON_SECS + 5.0)
    assert host.result(str(root), ticket).state == "lost"


def _guard_finish(root, ticket, answer, seconds: float = 20.0) -> host.Answer:
    end = time.monotonic() + seconds
    while answer.state == "running":
        assert time.monotonic() < end, "still running"
        time.sleep(0.05)
        answer = host.result(str(root), ticket, guard=True)
    return answer


def _guard_call(root, script, tmp_path, **options) -> host.Answer:
    ticket, answer = _submit(root, script, tmp_path, guard=True, **options)
    return _guard_finish(root, ticket, answer)


def _guard_host(root, tmp_path) -> None:
    """Return once a guard call of `root` is answered by its host."""
    warm = _script(root, "warm.py", "import json\n")
    end = time.monotonic() + 20.0
    while _guard_call(root, warm, tmp_path).state == "not_started":
        assert time.monotonic() < end, "no host"
        time.sleep(0.1)


@pytest.mark.deliberate_wall_clock(reason="the host is still starting; the guard must not wait for it")
def test_a_guard_leaves_a_starting_host_and_does_not_wait_for_it(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "echo.py", ECHO)

    began = time.monotonic()
    answer = _submit(root, script, tmp_path, guard=True)[1]

    assert (answer.state, answer.started_host) == ("not_started", True)
    assert answer.stderr == host.NO_ANSWER, "a starting host is no queue wait"
    assert time.monotonic() - began < 1.0, "the start of the host process is all it may cost"
    assert not (tmp_path / "side.txt").exists()
    _guard_host(root, tmp_path)
    assert _guard_call(root, script, tmp_path).state == "done"


@pytest.mark.deliberate_wall_clock(reason="the host is busy or silent; the wait must be short")
def test_a_guard_waits_shortly_for_a_busy_or_silent_host(engine, tmp_path, monkeypatch) -> None:
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", "import os, time\nopen(os.environ['STARTED'], 'w').close()\ntime.sleep(3)\n")
    echo = _script(root, "echo.py", ECHO)
    _guard_host(root, tmp_path)

    began = time.monotonic()
    ticket, first = _submit(root, sleeper, tmp_path, guard=True)
    ran_for = time.monotonic() - began
    _wait_for(tmp_path / "started")
    began = time.monotonic()
    queued = _submit(root, echo, tmp_path, guard=True)[1]
    queued_for = time.monotonic() - began

    assert (first.state, ran_for < 0.5) == ("running", True), ran_for
    assert (queued.state, queued.stderr) == ("not_started", host.NO_ANSWER_QUEUED)
    assert queued_for < 0.5, queued_for
    assert _guard_finish(root, ticket, first).state == "done"
    assert not (tmp_path / "side.txt").exists(), "a withdrawn call ran"

    connect = host._connect
    before = _live(tmp_path)
    monkeypatch.setattr(host, "_connect", lambda *a: time.sleep(2) or connect(*a))
    monkeypatch.setattr(host, "_STARTUP_GRACE_SECS", 0.0)
    began = time.monotonic()
    silent = _submit(root, echo, tmp_path, guard=True)[1]

    assert (silent.state, time.monotonic() - began < 0.5) == ("not_started", True)
    assert silent.stderr == host.NO_ANSWER
    assert _live(tmp_path) == before, "a short budget condemns no host"


def test_a_guard_ended_at_its_timeout_is_overdue_leaves_a_row_and_is_direct_only(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "sleep.py", SLEEP)
    _guard_host(root, tmp_path)
    records = _records(tmp_path / "settings")

    began = time.monotonic()
    ticket, answer = _submit(
        root, script, tmp_path, timeout=4.0, event={"hook_event_name": "PreToolUse"}, guard=True
    )
    assert _gone_within(records, 10.0)
    took = time.monotonic() - began

    assert 3.9 <= took < 5.5, took
    if answer.state == "running":
        answer = host.result(str(root), ticket, guard=True)
    assert answer.state == "overdue"
    assert host.result(str(root), ticket).state == "lost", "overdue is for guard calls only"

    again = _submit(root, script, tmp_path, guard=True)[1]
    assert (again.state, again.stderr) == ("not_started", b"direct only")

    rows_file = tmp_path / "settings" / "state" / "foreign-hook-hosts" / "overdue-guards.jsonl"
    server_folder = host._server_dir()
    engine.stop("kill")
    host._drop_dead_server_folders(server_folder.with_name("1-1"))
    assert not server_folder.exists()
    [row] = [json.loads(line) for line in rows_file.read_text(encoding="utf-8").splitlines()]
    assert (row["root"], row["script"], row["event"], row["timeout"]) == (str(root), script, "PreToolUse", 4.0)
    assert row["time"] > 0


def test_a_guard_with_a_timeout_under_four_seconds_is_not_started(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "echo.py", ECHO)

    answer = _submit(root, script, tmp_path, timeout=3.9, guard=True)[1]
    session_end = _submit(
        root, script, tmp_path, timeout=None, event={"hook_event_name": "SessionEnd"}, guard=True
    )[1]

    for refused in (answer, session_end):
        assert (refused.state, refused.stderr, refused.started_host) == (
            "not_started",
            b"timeout under 4 s",
            False,
        )
    assert not _records(tmp_path / "settings")
    ticket, advisory = _submit(root, script, tmp_path, timeout=3.9)
    assert _finish(root, ticket, advisory).state == "done", "advisory has no floor"
    _guard_host(root, tmp_path)
    assert _guard_call(root, script, tmp_path, timeout=4.0).state == "done"


def test_a_guard_run_over_a_third_of_its_timeout_is_direct_only_until_the_file_changes(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    body = "import time\ntime.sleep(2.0)\nprint('ran')\n"
    slow = _script(root, "slow.py", body)
    within = _script(root, "within.py", body)
    advisory = _script(root, "advisory.py", body)
    _guard_host(root, tmp_path)

    assert _guard_call(root, slow, tmp_path, timeout=4.5).stdout.strip() == b"ran"
    again = _submit(root, slow, tmp_path, timeout=4.5, guard=True)[1]
    assert (again.state, again.stderr) == ("not_started", b"direct only")

    for _ in range(2):
        assert _guard_call(root, within, tmp_path, timeout=30.0).state == "done"

    ticket, answer = _submit(root, advisory, tmp_path, timeout=4.5)
    assert _finish(root, ticket, answer).state == "done"
    assert not host._direct_only(host._server_dir(), advisory)

    _script(root, "slow.py", "print('quick')\n")
    assert _guard_call(root, slow, tmp_path, timeout=4.5).stdout.strip() == b"quick"


def test_a_guard_refusal_in_the_last_second_of_its_timeout_is_answered(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "late.py", "import sys, time\ntime.sleep(3.6)\nsys.exit(2)\n")
    _guard_host(root, tmp_path)

    answer = _guard_call(root, script, tmp_path, timeout=4.5)

    assert (answer.state, answer.code) == ("done", 2)


def test_an_unconfirmed_withdrawal_is_lost_for_a_guard(engine, tmp_path, monkeypatch) -> None:
    root = tmp_path / "plugin"
    sleeper = _script(root, "sleep.py", SLEEP)
    echo = _script(root, "echo.py", ECHO)
    _guard_host(root, tmp_path)
    assert _submit(root, sleeper, tmp_path, guard=True)[1].state == "running"
    _wait_for(tmp_path / "started")
    records = _records(tmp_path / "settings")
    ask = host._ask

    def unheard(record: dict, request: dict, *a: object, **k: object) -> object:
        return None if request["op"] == "withdraw" else ask(record, request, *a, **k)

    monkeypatch.setattr(host, "_ask", unheard)

    ticket, answer = _submit(root, echo, tmp_path, guard=True)

    assert answer.state == "lost"
    assert host._kill(records[0])
    assert host.result(str(root), ticket, guard=True).state == "lost"


def test_an_abandoned_guard_is_lost_not_overdue(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "sleep.py", SLEEP)
    _guard_host(root, tmp_path)
    records = _records(tmp_path / "settings")

    ticket, answer = _submit(root, script, tmp_path, timeout=60.0, abandon=1.0, guard=True)
    assert answer.state == "running"

    assert _gone_within(records, 10.0)
    assert host.result(str(root), ticket, guard=True).state == "lost"


@pytest.mark.parametrize("guard", [True, False])
def test_a_host_gone_after_started_is_overdue_only_for_a_marked_guard(engine, tmp_path, guard) -> None:
    replies = [json.dumps({"type": "started"}).encode()]

    class Conn:
        def send_bytes(self, data) -> None:
            pass

        def poll(self, seconds) -> bool:
            return True

        def recv_bytes(self) -> bytes:
            if replies:
                return replies.pop()
            raise EOFError

    gone = subprocess.Popen([sys.executable, "-c", "pass"], **no_console_creationflags())
    gone.wait(timeout=30)
    record = {"pid": gone.pid, "birth": None, "key": "00"}
    folder = host._server_dir() / "tickets"
    folder.mkdir(parents=True)
    (folder / "t.overdue").touch()
    end = time.monotonic() + 5.0

    answer = host._converse(
        record, tmp_path / "none.json", Conn(), b"{}", "t", False, end, end if guard else None
    )

    assert answer.state == ("overdue" if guard else "lost")


def test_a_guard_denies_twice_on_one_host(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(root, "deny.py", DENY)
    _guard_host(root, tmp_path)

    answers = [_guard_call(root, script, tmp_path) for _ in range(2)]

    assert [(a.state, b"deny" in a.stdout) for a in answers] == [("done", True)] * 2
    pids = (tmp_path / "side.txt").read_text().split()
    assert len(pids) == 2 and len(set(pids)) == 1
    assert not (host._server_dir() / "direct-only").exists(), "a deny writes neither mark"


def test_a_guard_that_patches_the_stdlib_is_direct_only_from_its_next_call(engine, tmp_path) -> None:
    root = tmp_path / "plugin"
    script = _script(
        root, "dirty.py", "import json\njson.my_setting = 1\nprint('{\"decision\":\"block\"}')\n"
    )
    # trap: the host judges only modules loaded before the call; this helper's script loads json.
    _guard_host(root, tmp_path)

    first = _guard_call(root, script, tmp_path)
    again = _submit(root, script, tmp_path, guard=True)[1]

    assert first.state == "done" and b"block" in first.stdout
    assert (again.state, again.stderr) == ("not_started", b"direct only")
    assert not (host._server_dir() / "direct-only" / "wrongly-declared.jsonl").exists()


def test_an_ordinary_script_keeps_its_host(engine, tmp_path):
    body = """
        import datetime, hashlib, json, mimetypes, pathlib, platform, re, shutil, subprocess, sys
        import tempfile, urllib.parse, uuid
        json.dumps({"at": str(datetime.datetime.now())}); re.match("a+", "aaa"); uuid.uuid4()
        mimetypes.guess_type("a.txt"); platform.system(); shutil.which("git"); tempfile.gettempdir()
        urllib.parse.urlparse("http://x/y"); pathlib.Path(".").resolve(); hashlib.sha1(b"x")
        subprocess.run([sys.executable, "-I", "-c", "pass"], capture_output=True, check=True)
    """
    root = tmp_path / "root"
    script = _script(root, "hook.py", body)
    assert _run(root, script, tmp_path).code == 0
    first = _live(tmp_path)
    for _ in range(2):
        assert _run(root, script, tmp_path).code == 0
    assert first and _live(tmp_path) == first
