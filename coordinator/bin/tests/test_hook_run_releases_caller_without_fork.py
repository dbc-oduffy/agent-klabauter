"""Where os.fork is absent (Windows) hook-run hands the post-verdict engine ask to a detached process.

The door reads stdout to EOF and then waits for process exit, so an ask run inline spends the hook deadline.
Every case here removes `os.fork` for the process under test.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

_HOOK_RUN = Path(__file__).resolve().parents[1] / "hook-run.py"
_REPO_ROOT = _HOOK_RUN.parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("hook_run_under_test", _HOOK_RUN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hook_run(monkeypatch):
    mod = _load()
    monkeypatch.delattr(os, "fork", raising=False)
    monkeypatch.delenv("COORDINATOR_EXECUTION_ROUTE", raising=False)
    monkeypatch.setattr(mod, "_engine_is_live", lambda: False)
    return mod


@pytest.fixture()
def spawns(monkeypatch):
    calls: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append((a, k)) or True)
    return calls


@pytest.fixture()
def asks(monkeypatch):
    calls: list = []
    from coordinator_core.warm import client

    monkeypatch.setattr(client, "try_warm_dispatch", lambda request, *a, **k: calls.append(request))
    return calls


def test_the_process_entry_hands_the_ask_to_a_detached_process_and_runs_none_inline(hook_run, spawns, asks):
    hook_run._AS_PROCESS_ENTRY = True
    hook_run._ask_for_the_engine_back()
    assert asks == []
    assert len(spawns) == 1
    (root, script, args), _ = spawns[0]
    assert Path(script) == _HOOK_RUN
    assert args == ["--engine-ask"]
    assert Path(root, "coordinator_core").is_dir()


def test_an_in_process_caller_keeps_the_ask_inline_and_spawns_nothing(hook_run, spawns, asks):
    hook_run._AS_PROCESS_ENTRY = False
    hook_run._ask_for_the_engine_back()
    assert [a["method"] for a in asks] == ["ping"]
    assert spawns == []


def test_a_failed_spawn_is_logged_and_passes(hook_run, monkeypatch, asks):
    from coordinator_core.ops.ceremony import detached_spawn

    def boom(*_a, **_k):
        raise OSError("no process")

    logged: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", boom)
    monkeypatch.setattr(hook_run, "_engine_down_log", lambda *a: logged.append(a) or (None, False))
    hook_run._AS_PROCESS_ENTRY = True
    hook_run._ask_for_the_engine_back()
    assert asks == []
    assert len(logged) == 1 and "OSError: no process" in logged[0][2]


def test_the_warm_route_asks_nothing(hook_run, spawns, asks, monkeypatch):
    monkeypatch.setenv("COORDINATOR_EXECUTION_ROUTE", "warm_server")
    hook_run._AS_PROCESS_ENTRY = True
    hook_run._ask_for_the_engine_back()
    assert asks == [] and spawns == []


def test_the_detached_mode_asks_the_engine_and_neither_reads_stdin_nor_writes_stdout(
    hook_run, asks, monkeypatch, capfd
):
    monkeypatch.setattr(sys, "stdin", None)
    from coordinator_core import ipc  # noqa: F401 -- engine importable in-tree

    monkeypatch.setattr("cc_invoke.require_dispatch_engine_on_path", lambda: str(_REPO_ROOT), raising=False)
    assert hook_run.main(["hook-run", "--engine-ask"]) == 0
    assert [a["method"] for a in asks] == ["ping"]
    assert capfd.readouterr().out == ""


def _probe_world(monkeypatch, *, record, token="tok", answers=True):
    """Stub the breadcrumb record, this build's engine token and the ping; return the pings sent."""
    from coordinator_core.warm import breadcrumb, client

    pings: list = []

    def answered(endpoint, tok, **kwargs):
        pings.append((endpoint, tok, kwargs))
        return answers

    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda *a, **k: record)
    monkeypatch.setattr(breadcrumb, "endpoint_answers_request", answered)
    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda *a, **k: pytest.fail("a liveness probe is not an answer"))
    monkeypatch.setattr(client, "engine_token", lambda: token)
    return pings


@pytest.fixture()
def live(monkeypatch):
    """The real `_engine_is_live`, unstubbed, with the process-entry flag set."""
    mod = _load()
    monkeypatch.delenv("COORDINATOR_EXECUTION_ROUTE", raising=False)
    mod._AS_PROCESS_ENTRY = True
    return mod


_ENDPOINT = "/run/svc/tok.sock"


@pytest.mark.parametrize("has_fork", [False, True], ids=["detached-branch", "fork-branch"])
def test_a_live_engine_starts_no_child_on_either_branch(live, spawns, asks, monkeypatch, has_fork):
    pings = _probe_world(monkeypatch, record={"pipe": _ENDPOINT})
    forks: list = []
    if has_fork:
        monkeypatch.setattr(os, "fork", lambda: forks.append(1) or 0, raising=False)
    else:
        monkeypatch.delattr(os, "fork", raising=False)
    live._ask_for_the_engine_back()
    assert spawns == [] and asks == [] and forks == []
    assert len(pings) == 1
    endpoint, token, kwargs = pings[0]
    assert (endpoint, token) == (_ENDPOINT, "tok")
    assert kwargs["deadline_secs"] <= 0.25


@pytest.mark.parametrize(
    "world",
    [
        {"record": None},
        {"record": {}},
        {"record": {"pipe": _ENDPOINT}, "answers": False},
        {"record": {"pipe": _ENDPOINT}, "token": "another-build"},
    ],
    ids=["absent", "no-endpoint", "wedged", "foreign-token"],
)
def test_an_absent_wedged_or_foreign_engine_keeps_the_detached_ask(live, spawns, asks, monkeypatch, world):
    pings = _probe_world(monkeypatch, **world)
    monkeypatch.delattr(os, "fork", raising=False)
    live._ask_for_the_engine_back()
    assert asks == [] and len(spawns) == 1
    if world.get("token"):
        assert pings == [], "a ping under a foreign token would evict the server"


@pytest.mark.parametrize("world", [{"record": None}, {"record": {"pipe": _ENDPOINT}, "answers": False}], ids=["absent", "wedged"])
def test_an_absent_or_wedged_engine_keeps_the_fork_branch(live, spawns, asks, monkeypatch, world):
    _probe_world(monkeypatch, **world)
    forks: list = []

    class _ParentExit(Exception):
        pass

    def parent_exit(code):
        forks.append(("exit", code))
        raise _ParentExit

    monkeypatch.setattr(os, "fork", lambda: forks.append("fork") or 1, raising=False)
    monkeypatch.setattr(os, "_exit", parent_exit)
    with pytest.raises(_ParentExit):
        live._ask_for_the_engine_back()
    assert forks == ["fork", ("exit", 0)] and spawns == []


def test_a_probe_that_raises_is_not_live(live, monkeypatch):
    from coordinator_core.warm import breadcrumb

    def boom(*_a, **_k):
        raise RuntimeError("probe broke")

    monkeypatch.setattr(breadcrumb, "read_breadcrumb", boom)
    assert live._engine_is_live() is False


_DRIVER = textwrap.dedent(
    """
    import importlib.util, os, sys
    spec = importlib.util.spec_from_file_location("hook_run_under_test", sys.argv[1])
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, sys.argv[2])
    spec.loader.exec_module(mod)
    del os.fork
    mod._engine_is_live = lambda: False
    mod._AS_PROCESS_ENTRY = True
    mod.__file__ = sys.argv[3]
    sys.stdout.write("{}\\n")
    sys.stdout.flush()
    mod._ask_for_the_engine_back()
    """
)

_LINGERING_CHILD = textwrap.dedent(
    """
    import os, sys, time
    stop = sys.argv[0] + ".stop"
    open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))
    end = time.monotonic() + 40
    while time.monotonic() < end and not os.path.exists(stop):
        time.sleep(0.1)
    """
)


@pytest.mark.deliberate_wall_clock(reason="the child runs on; the caller must not wait for it")
@pytest.mark.spawns_process
def test_the_caller_sees_eof_while_the_detached_child_is_still_running(tmp_path):
    child = tmp_path / "lingering_child.py"
    child.write_text(_LINGERING_CHILD, encoding="utf-8")
    stop, pid_file = Path(str(child) + ".stop"), Path(str(child) + ".pid")
    proc = subprocess.Popen(
        [sys.executable, "-c", _DRIVER, str(_HOOK_RUN), str(_REPO_ROOT), str(child)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=str(tmp_path), env={**os.environ, "COORDINATOR_WARM_SERVER_AUTOSTART": "0"},
    )
    started = time.perf_counter()
    try:
        out = proc.communicate(timeout=30)[0]
        eof_s = time.perf_counter() - started
        assert proc.wait(timeout=5) == 0
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "the detached child never started"
        child_pid = int(pid_file.read_text())
        os.kill(child_pid, 0)
    finally:
        stop.write_text("stop", encoding="utf-8")
        proc.kill()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"detached child {child_pid} still running after its stop file")
    assert json.loads(out.decode("utf-8")) == {}
    assert eof_s < 5, f"stdout closed after {eof_s:.1f}s: the caller waited on the detached child"


_BURST_CHILD = textwrap.dedent(
    """
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from coordinator_core.warm import client
    go, spool = sys.argv[2], sys.argv[3]
    client.spawn_detached = lambda *a, **k: open(spool, "a").write("%d\\n" % os.getpid())
    while not os.path.exists(go):
        time.sleep(0.005)
    client._spawn_once()
    """
)


@pytest.mark.spawns_process
def test_a_burst_of_cold_hooks_spawns_exactly_one_server(tmp_path):
    """The ask a cold hook makes reaches `client._spawn_once`; its cross-process claim lets one of N
    simultaneous callers spawn. Neither side is vacuous: a lone caller spawns, a burst spawns once."""
    go, spool, base = tmp_path / "go", tmp_path / "spawns", tmp_path / "rt"
    env = {
        **{k: v for k, v in os.environ.items() if k != "COORDINATOR_WARM_SERVER_AUTOSTART"},
        "COORDINATOR_WARM_RUNTIME_BASE": str(base),
    }

    def burst(count: int) -> list:
        spool.unlink(missing_ok=True)
        go.unlink(missing_ok=True)
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _BURST_CHILD, str(_REPO_ROOT), str(go), str(spool)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
            )
            for _ in range(count)
        ]
        time.sleep(1.5)
        go.write_text("go", encoding="utf-8")
        try:
            errs = [p.communicate(timeout=60)[1] for p in procs]
        finally:
            for p in procs:
                p.kill()
        assert all(p.returncode == 0 for p in procs), errs
        return spool.read_text(encoding="utf-8").split() if spool.exists() else []

    assert len(burst(1)) == 1
    shutil.rmtree(base, ignore_errors=True)
    assert len(burst(12)) == 1
