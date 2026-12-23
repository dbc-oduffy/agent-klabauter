"""A cut-off engine-ask or bug-blitz submission is told in the same call, whichever op carried it.

Only an engine-ask that named its own submit op is denied; every other route and every bug-blitz
gets the message alone. The door for this platform is compiled from this tree and driven against a
stub engine; the committed door image is not used. `hook-run.py` never denies.
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_BIN = _DOOR_DIR.parents[2] / "coordinator" / "bin"
_OPS = ["hooks.dispatch_event", "hooks.preuse_workflow_dispatch", "submit"]
_NAMES = ["engine-ask", "coordinator:engine-ask", "bug-blitz", "coordinator:bug-blitz"]
_ROUTES = ["no-engine", "cut", "server-error"]
_SERVER_ERROR = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32004,"message":"warm dispatch indeterminate"}}\n'
_SILENT_COLD = "import sys\nsys.stdin.read()\nsys.exit(1)\n"


def _payload(repo: Path, name: str) -> bytes:
    return json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "sess-1",
            "tool_use_id": "toolu_1",
            "cwd": str(repo),
            "tool_name": "Workflow",
            "tool_input": {"name": name, "args": {"ask": "x"}},
        }
    ).encode()


def _op(op: str, name: str) -> str:
    if op != "submit":
        return op
    return "hooks.submit_bug_blitz" if name.endswith("bug-blitz") else "hooks.submit_engine_ask"


def _decision(stdout: "bytes | str") -> "str | None":
    return json.loads(stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision")


def _assert_told(stdout: "bytes | str", name: str) -> None:
    said = json.loads(stdout)
    kind = name.rsplit(":", 1)[-1]
    text = said["systemMessage"]
    assert "SPOOLED" in text or kind in text, text
    hso = said["hookSpecificOutput"]
    assert hso.get("additionalContext") or hso.get("permissionDecisionReason")


@pytest.fixture
def hook_run(monkeypatch):
    spec = importlib.util.spec_from_file_location("hook_run_under_test", _BIN / "hook-run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.syspath_prepend(str(_BIN))
    monkeypatch.syspath_prepend(str(_BIN / "lib"))
    monkeypatch.setattr(module, "_ask_for_the_engine_back", lambda: None)
    return module


def _serve(hook_run, monkeypatch, capsys, op: str, name: str, route: str) -> str:
    import cc_invoke

    from coordinator_core import ipc

    repo = _DOOR_DIR
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(_payload(repo, name).decode()))

    def unreachable():
        raise RuntimeError("no dispatch engine on this path")

    def fail(*args, **kwargs):
        raise ipc.HookDispatchError(_op(op, name), -32004, route)

    if route == "no-engine":
        monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", unreachable)
    else:
        monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: None)
        monkeypatch.setattr(ipc, "dispatch_from_hook", fail)
    assert hook_run.main(["hook-run", _op(op, name)]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("op", _OPS)
@pytest.mark.parametrize("route", _ROUTES)
def test_hook_run_tells_a_cut_off_submission_and_never_denies(hook_run, monkeypatch, capsys, op, name, route):
    out = _serve(hook_run, monkeypatch, capsys, op, name, route)

    _assert_told(out, name)
    assert _decision(out) is None


@pytest.mark.parametrize("name", ["other", "my-bug-blitz", "engine-ask-2"])
@pytest.mark.parametrize("route", _ROUTES)
def test_hook_run_leaves_another_workflow_name_alone(hook_run, monkeypatch, capsys, name, route):
    out = _serve(hook_run, monkeypatch, capsys, "hooks.dispatch_event", name, route)

    assert _decision(out) is None
    assert "submit" not in json.loads(out or "{}").get("systemMessage", "")


def test_a_malformed_bug_blitz_submission_is_still_refused_by_the_dispatch_handler(tmp_path):
    module = importlib.import_module("coordinator_core.hooks.preuse_workflow_dispatch")
    payload = json.loads(_payload(tmp_path, "bug-blitz"))
    payload["tool_input"]["args"] = {"unknown": 1}

    answer = module._handler({"payload": payload})

    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("door")
    if os.name == "nt":
        image = out / "coordinator-invoke.exe"
        flags = [str(_DOOR_DIR / "door.c"), "-ladvapi32", "-lshell32", "-luser32"]
    else:
        image = out / "coordinator-invoke"
        flags = ["-std=c11", '-DPYTHON_BIN="python3"', str(_DOOR_DIR / "door_posix.c")]
    built = subprocess.run(
        [cc, "-O1", "-o", str(image), *flags, str(_DOOR_DIR / "door_core.c")],
        capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert built.returncode == 0, built.stderr
    return image


def _run_windows(door: Path, tmp_path: Path, op: str, name: str, route: str) -> subprocess.CompletedProcess:
    import _winapi

    from coordinator_core.warm.tests.door_test_support import (
        ReplyingServer,
        make_stub_engine_root,
        pipe_name_for,
    )

    class Cut(ReplyingServer):
        """Reads the request and closes without a reply."""

        def _serve(self) -> None:
            super()._serve()
            _winapi.CloseHandle(self._handle)

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(_SILENT_COLD, encoding="utf-8")
    installed = root / door.name
    shutil.copy2(door, installed)
    env = dict(os.environ)
    env.update(
        COORDINATOR_DOOR_ENGINE_ROOT=str(root),
        COORDINATOR_DOOR_STDIN_MODE="hook",
        COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings"),
    )
    server = None
    if route == "server-error":
        server = ReplyingServer(pipe_name_for(root), _SERVER_ERROR)
    elif route == "cut":
        server = Cut(pipe_name_for(root), b"")
    try:
        return subprocess.run(
            [str(installed), _op(op, name)], input=_payload(repo, name), env=env, cwd=str(repo),
            capture_output=True, timeout=60, **no_console_creationflags(),
        )
    finally:
        if server is not None:
            server.close()


def _run_posix(door: Path, tmp_path: Path, op: str, name: str, route: str) -> subprocess.CompletedProcess:
    from coordinator_core.warm.tests.test_door_read_deadline_posix import (
        _make_socket_dir,
        _make_stub_engine_root,
        _ReplyingServer,
        _socket_path_for,
        _WedgedServer,
        runtime_base_scope,
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    root = _make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(_SILENT_COLD, encoding="utf-8")
    with runtime_base_scope() as runtime:
        env = dict(os.environ)
        env.update(
            COORDINATOR_ENGINE_ROOT=str(root),
            COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings"),
            XDG_RUNTIME_DIR=str(runtime),
        )
        server = None
        if route != "no-engine":
            path = _socket_path_for(runtime, root)
            _make_socket_dir(path)
            server = _ReplyingServer(path, _SERVER_ERROR) if route == "server-error" else _WedgedServer(path)
        try:
            return subprocess.run(
                [str(door), "--stdin-hook", _op(op, name)], input=_payload(repo, name), env=env,
                cwd=str(repo), capture_output=True, timeout=60, **no_console_creationflags(),
            )
        finally:
            if server is not None:
                server.close()


def _run_door(door: Path, tmp_path: Path, op: str, name: str, route: str) -> subprocess.CompletedProcess:
    run = _run_windows if sys.platform == "win32" else _run_posix
    return run(door, tmp_path, op, name, route)


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("op", _OPS)
@pytest.mark.parametrize("route", _ROUTES)
def test_door_tells_a_cut_off_submission(door, tmp_path, op, name, route):
    done = _run_door(door, tmp_path, op, name, route)

    assert done.returncode == 0, done.stderr
    _assert_told(done.stdout, name)
    own_ask = op == "submit" and name.endswith("engine-ask")
    assert _decision(done.stdout) == ("deny" if own_ask else None), done.stdout


@pytest.mark.skipif(os.name != "nt", reason="drives door.c's watchdog thread through a named pipe")
@pytest.mark.parametrize("delivered", [True, False], ids=["delivered", "undelivered"])
def test_the_watchdog_tells_an_ask_and_spools_an_undelivered_one(tmp_path, monkeypatch, delivered):
    from coordinator_core.warm import breadcrumb
    from coordinator_core.warm.tests.door_test_support import ReplyingServer, make_stub_engine_root, pipe_name_for

    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    root = make_stub_engine_root(tmp_path)
    image = root / "coordinator-invoke.exe"
    built = subprocess.run(
        [cc, "-O1", "-DDOOR_TEST_BUILD", "-o", str(image), str(_DOOR_DIR / "door.c"),
         str(_DOOR_DIR / "door_core.c"), "-ladvapi32", "-lshell32", "-luser32"],
        capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert built.returncode == 0, built.stderr
    base = tmp_path / "runtime-base"
    base.mkdir()
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(base))
    env = dict(os.environ)
    env.update(
        COORDINATOR_DOOR_ENGINE_ROOT=str(root),
        COORDINATOR_DOOR_STDIN_MODE="hook",
        COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings"),
        COORDINATOR_DOOR_TEST_CALL_S="1",
    )
    class Wedged(ReplyingServer):
        """Reads the request, then holds the pipe open without a reply."""

        def _serve(self) -> None:
            self._winapi.ConnectNamedPipe(self._handle, False)
            while b"\n" not in self.request:
                chunk, _ = self._winapi.ReadFile(self._handle, 65536)
                self.request += chunk
            threading.Event().wait(30)

    server = None
    if delivered:
        server = Wedged(pipe_name_for(root), b"")
    else:
        # A held restart marker with no pipe keeps the door waiting, past the watchdog, before delivery.
        svc = breadcrumb.svc_dir(root)
        svc.mkdir(parents=True)
        (svc / "restart.marker").write_text("{}", encoding="utf-8")
    try:
        done = subprocess.run(
            [str(image), "hooks.submit_engine_ask"], input=_payload(repo, "engine-ask"), env=env, cwd=str(repo),
            capture_output=True, timeout=60, **no_console_creationflags(),
        )
    finally:
        if server is not None:
            server.close()

    assert done.returncode == 0, done.stderr
    assert _decision(done.stdout) is None, done.stdout
    said = json.loads(done.stdout)["systemMessage"]
    spooled = list((repo / ".coordinator-local" / "ask-spool").glob("*.json"))
    if delivered:
        assert "list recent runs" in said and not spooled
    else:
        assert len(spooled) == 1 and f"SPOOLED as {spooled[0].stem}" in said, said


@pytest.mark.parametrize("op", ["hooks.dispatch_event", "hooks.preuse_workflow_dispatch"])
@pytest.mark.parametrize("route", _ROUTES)
def test_door_leaves_another_workflow_name_alone(door, tmp_path, op, route):
    done = _run_door(door, tmp_path, op, "my-bug-blitz", route)

    assert _decision(done.stdout) is None, done.stdout
