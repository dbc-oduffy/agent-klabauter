"""On Windows each host keeps today's launch and never reaches the shared pty bar; on POSIX it does.

The gates differ: Muse reads sys.platform (its `platform` parameter), Vibe, Grok, Codex and Agy read os.name.
"""

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import pty_bar  # noqa: E402


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, BIN_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


muse = _load("muse_coordinator_scope", "muse-coordinator.py")
vibe = _load("vibe_coordinator_scope", "vibe-coordinator.py")
grok = _load("grok_coordinator_scope", "grok-coordinator.py")
codex = _load("codex_coordinator_scope", "codex-coordinator.py")
agy = _load("agy_coordinator_scope", "agy-coordinator.py")

posix_only = pytest.mark.skipif(os.name == "nt", reason="the POSIX side needs a real POSIX os.name")


class BarSpy:
    """Stands in for pty_bar.run_with_bar and records each command it is handed."""

    def __init__(self, result=7):
        self.calls: list[list[str]] = []
        self.result = result

    def __call__(self, command, line_for, **kwargs):
        self.calls.append(list(command))
        return self.result


@pytest.fixture
def spy(monkeypatch):
    bar = BarSpy()
    monkeypatch.setattr(pty_bar, "run_with_bar", bar)
    monkeypatch.delenv(pty_bar.OWNED_ENV, raising=False)
    return bar


@pytest.fixture
def as_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")


def test_run_with_bar_itself_returns_none_on_windows(as_windows):
    assert pty_bar.run_with_bar(["x"], lambda pid: "") is None


def _muse_run(spy, monkeypatch, platform):
    found = types.SimpleNamespace(binary="/opt/muse", rung="test", tried=[])
    monkeypatch.setattr(muse, "resolve_muse_binary", lambda env, plat: found)
    monkeypatch.setattr(muse, "untrusted_workspace_line", lambda *a, **k: "")
    monkeypatch.setattr(muse, "pty_bar", pty_bar)
    called = []
    monkeypatch.setattr(muse.subprocess, "call", lambda cmd: called.append(list(cmd)) or 5)
    monkeypatch.setattr(muse.os, "execv", lambda path, argv: called.append(("execv", list(argv))) or None)
    return muse.main([], environ={}, platform=platform), called


def test_muse_win32_keeps_subprocess_call_and_skips_the_bar(spy, monkeypatch):
    code, called = _muse_run(spy, monkeypatch, "win32")
    assert code == 5
    assert spy.calls == []
    assert called and called[0][0] == "/opt/muse"


def test_muse_posix_runs_under_the_bar(spy, monkeypatch):
    code, called = _muse_run(spy, monkeypatch, "linux")
    assert code == 7
    assert [c[0] for c in spy.calls] == ["/opt/muse"]
    assert called == []


def test_vibe_windows_keeps_synchronous_run_and_skips_the_bar(spy, monkeypatch, as_windows):
    ran = []
    monkeypatch.setattr(vibe, "start_status_follower", lambda: False)
    monkeypatch.setattr(vibe, "_redirected_streams", lambda: {})
    monkeypatch.setattr(vibe.subprocess, "run", lambda argv, **kw: ran.append(list(argv)) or types.SimpleNamespace(returncode=4))
    assert vibe.exec_vibe(["vibe"], interactive=True) == 4
    assert spy.calls == []
    assert ran == [["vibe"]]


@posix_only
def test_vibe_posix_runs_under_the_bar(spy):
    assert vibe.exec_vibe(["vibe", "--x"], interactive=True) == 7
    assert spy.calls == [["vibe", "--x"]]


def test_grok_windows_keeps_popen_and_skips_the_bar(spy, monkeypatch, as_windows):
    launched = []

    class FakeProc:
        pid = 1

        def __init__(self, argv, **kw):
            launched.append(list(argv))

        def wait(self):
            return 6

    monkeypatch.setattr(grok, "_inherit_redirected_stdio", lambda: {})
    monkeypatch.setattr(grok, "bind_kill_on_close", lambda pid: object())
    monkeypatch.setattr(grok.subprocess, "Popen", FakeProc)
    assert grok._run_interactive(None, ["grok", "--y"], False) == 6
    assert spy.calls == []
    assert launched == [["grok", "--y"]]


@posix_only
def test_grok_posix_runs_under_the_bar(spy):
    assert grok._run_with_status_bar(None, ["grok", "--y"], False) == 7
    assert spy.calls == [["grok", "--y"]]


def test_agy_windows_keeps_synchronous_run_and_skips_the_bar(spy, monkeypatch, as_windows):
    ran = []
    monkeypatch.setattr(agy.subprocess, "run", lambda argv, **kw: ran.append(list(argv)) or types.SimpleNamespace(returncode=3))
    monkeypatch.setattr(agy.os, "execvp", lambda *a: pytest.fail("execvp is the POSIX path"), raising=False)
    assert agy.run_interactive(["agy", "--z"]) == 3
    assert spy.calls == []
    assert ran == [["agy", "--z"]]


@posix_only
def test_agy_posix_runs_under_the_bar(spy):
    assert agy.run_interactive(["agy", "--z"]) == 7
    assert spy.calls == [["agy", "--z"]]


def test_codex_windows_returns_none_so_the_private_launch_runs_unchanged(spy, as_windows):
    launcher = types.SimpleNamespace(_ALWAYS_EMBEDDED=(), _NON_INTERACTIVE=(), first_positional=lambda args: None)
    assert codex.run_under_bar(launcher, []) is None
    assert spy.calls == []


def test_codex_windows_main_hands_args_to_the_launcher_main(spy, monkeypatch, as_windows):
    seen = []
    launcher = types.SimpleNamespace(
        _ALWAYS_EMBEDDED=(), _NON_INTERACTIVE=(), first_positional=lambda args: None,
        main=lambda args: seen.append(list(args)) or 9)
    monkeypatch.setattr(codex, "load_launcher", lambda: launcher)
    assert codex.main(["--cd", "w"]) == 9
    assert spy.calls == []
    assert seen and seen[0][-2:] == ["--cd", "w"]


@posix_only
def test_codex_posix_wraps_the_private_launch_command_in_the_bar(spy):
    launcher = codex.load_launcher()
    assert codex.run_under_bar(launcher, []) == 7
    command = spy.calls[0]
    assert command[0] == sys.executable
    assert Path(command[1]).name == "unimatrix-codex-launch.py"


@posix_only
def test_codex_posix_bar_command_is_the_private_remote_launch_and_registers_the_root_thread(spy, monkeypatch):
    from coordinator_core.codex_status import session_server

    launcher = codex.load_launcher()
    starts, execed, bound = [], [], []
    sock = "/tmp/codex-sess-x/s"  # abs-path-ok: synthetic socket path fixture, never opened
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "/bin/codex")
    monkeypatch.setattr(launcher, "interactive_terminal", lambda: True)
    monkeypatch.setattr(launcher, "ensure_daemon", lambda *a, **k: pytest.fail("the shared daemon is not the private launch"))
    monkeypatch.setattr(session_server, "start", lambda *a: starts.append(a) or sock)
    monkeypatch.setattr(launcher.os, "execv", lambda path, argv: execed.append(list(argv)))
    monkeypatch.setattr(launcher, "select_model", lambda args: (["--model", "sol", *args], "sol"))

    def run_the_wrapped_command(command, line_for, **kwargs):
        spy.calls.append(list(command))
        return launcher.main(command[2:])

    monkeypatch.setattr(pty_bar, "run_with_bar", run_the_wrapped_command)
    assert codex.run_under_bar(launcher, []) == 0
    assert Path(spy.calls[0][1]).name == "unimatrix-codex-launch.py"
    assert len(starts) == 1 and starts[0][1] == os.getpid()
    assert execed[0][:3] == ["/bin/codex", "--remote", f"unix://{sock}"]

    class Publisher:
        def bind_thread(self, payload, proc):
            bound.append((payload, proc))

    thread = {"id": "t-root", "sessionId": "s-root", "cwd": "/w", "path": "/w/t.jsonl", "parentThreadId": None}
    monkeypatch.setattr(session_server, "write_record", lambda *a: None)
    session_server.register_root(thread, sock, starts[0][1], "start-1", Publisher())
    assert bound[0][0]["session_id"] == "s-root" and bound[0][1]["codexPid"] == os.getpid()
