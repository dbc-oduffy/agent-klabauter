"""agy-coordinator launches agy with EM defaults and does not shadow a bare agy."""

import asyncio
import importlib.util
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1] / "agy-coordinator.py"
ALIAS = Path(__file__).resolve().parents[1] / "coordinator-agy.py"
spec = importlib.util.spec_from_file_location("agy_coordinator", BIN)
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)


@pytest.fixture(autouse=True)
def _handbrake(monkeypatch):
    """The cases here fix the handbrake answer; `test_launch_defaults.py` covers both answers."""
    monkeypatch.setattr(ac, "_handbrake_off", lambda: True)


def test_interactive_argv_skips_permissions_and_sets_em_defaults():
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, resolve

    argv = ac.interactive_argv("agy", ["--add-dir", "/tmp/work"])
    assert argv[:2] == ["agy", "--dangerously-skip-permissions"]
    assert "-p" not in argv and "-r" not in argv
    assert argv[-2:] == ["--add-dir", "/tmp/work"]
    assert argv[argv.index("--model") + 1] == resolve("agy", 3)[1]
    assert argv[argv.index("--effort") + 1] == AGY_EM_EFFORT == "medium"


def test_interactive_argv_respects_caller_overrides():
    argv = ac.interactive_argv("agy", ["--model", "gemini-4-neon", "--effort=high", "--mode", "plan"])
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--mode") + 1] == "plan"
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "gemini-4-neon"
    assert "--effort" not in argv
    assert "--effort=high" in argv

    sandbox_argv = ac.interactive_argv("agy", ["--model=gemini-4-hydrogen", "--sandbox"])
    assert "--dangerously-skip-permissions" not in sandbox_argv
    assert "--sandbox" in sandbox_argv
    assert "--model" not in sandbox_argv
    assert "--model=gemini-4-hydrogen" in sandbox_argv


@pytest.mark.parametrize("extra", [[], ["--add-dir", "/w"], ["--dangerously-skip-permissions"]])
def test_default_launch_argv_carries_the_bypass_flag_exactly_once(extra):
    for argv in (ac.interactive_argv("agy", extra), ac.headless_argv("agy", "hi", extra)):
        assert argv.count("--dangerously-skip-permissions") == 1


@pytest.mark.parametrize("extra", [["--mode", "plan"], ["--mode=accept-edits"], ["--sandbox"]])
def test_explicit_mode_or_sandbox_passes_through_without_the_bypass_flag(extra):
    for argv in (ac.interactive_argv("agy", extra), ac.headless_argv("agy", "hi", extra)):
        assert "--dangerously-skip-permissions" not in argv
        assert all(a in argv for a in extra)


def test_headless_argv_is_one_turn_without_resume():
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, resolve

    argv = ac.headless_argv("agy", "hello", ["--add-dir", "/work"])
    assert "--dangerously-skip-permissions" in argv
    assert argv[argv.index("-p") + 1] == "hello"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == resolve("agy", 3)[1]
    assert argv[argv.index("--effort") + 1] == AGY_EM_EFFORT == "medium"
    assert argv[-2:] == ["--add-dir", "/work"]
    assert "-r" not in argv and "--conversation" not in argv

    custom_fmt = ac.headless_argv("agy", "hello", ["--output-format", "text"])
    assert custom_fmt.count("--output-format") == 1
    assert custom_fmt[custom_fmt.index("--output-format") + 1] == "text"


def test_strip_coordinator_is_not_forwarded():
    assert ac.strip_coordinator(["--coordinator", "--add-dir", "/tmp/work"]) == ["--add-dir", "/tmp/work"]
    assert "--coordinator" not in ac.interactive_argv("agy", ac.strip_coordinator(["--coordinator"]))


def test_main_dispatches_interactive_and_headless(monkeypatch):
    seen = []
    monkeypatch.setattr(ac, "agy_binary", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 0)

    assert ac.main(["--coordinator", "--add-dir", "/repo"]) == 0
    assert seen[-1][0] == "/usr/local/bin/agy"
    assert "--coordinator" not in seen[-1]
    assert "-p" not in seen[-1]

    assert ac.main(["-p", "hi", "--add-dir", "/repo"]) == 0
    assert seen[-1][seen[-1].index("-p") + 1] == "hi"
    assert "--add-dir" in seen[-1]

    assert ac.main(["--print=hi-eq"]) == 0
    assert seen[-1][seen[-1].index("-p") + 1] == "hi-eq"

    assert ac.main(["-p=hi=eq", "--add-dir", "/repo"]) == 0
    assert seen[-1][seen[-1].index("-p") + 1] == "hi=eq"
    assert "-p=hi=eq" not in seen[-1]
    assert "--output-format" in seen[-1]
    assert "json" in seen[-1]
    assert "--add-dir" in seen[-1]

    with pytest.raises(SystemExit):
        ac.main(["-p"])


def _fake_bar(monkeypatch, result):
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import pty_bar

    calls = []
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda command, line_for, **kw: calls.append((command, line_for)) or result)
    return calls


def test_interactive_launch_reaches_the_native_host_once(monkeypatch):
    calls = _fake_bar(monkeypatch, 5)
    monkeypatch.setattr(ac.os, "name", "posix")
    monkeypatch.setattr(ac, "agy_binary", lambda: "/usr/local/bin/agy")
    seen = []
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 5)

    assert ac.main(["--add-dir", "/repo"]) == 5
    assert calls == []
    assert len(seen) == 1 and seen[0][0] == "/usr/local/bin/agy" and "-p" not in seen[0]


def test_no_terminal_keeps_exec_path(monkeypatch):
    calls = _fake_bar(monkeypatch, None)
    seen = []
    monkeypatch.setattr(ac.os, "name", "posix")
    monkeypatch.setattr(ac, "agy_binary", lambda: "agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 0)

    assert ac.main([]) == 0
    assert calls == [] and seen[0][0] == "agy"


def test_headless_and_windows_skip_the_bar(monkeypatch):
    calls = _fake_bar(monkeypatch, 5)
    seen = []
    monkeypatch.setattr(ac, "agy_binary", lambda: "agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 0)

    assert ac.main(["-p", "hi"]) == 0
    monkeypatch.setattr(ac.os, "name", "nt")
    assert ac.main([]) == 0
    assert calls == [] and len(seen) == 2


def test_exec_agy_windows_names_stdio(monkeypatch):
    calls = []

    class _Done:
        returncode = 7

    monkeypatch.setattr(ac.os, "name", "nt")
    monkeypatch.setattr(ac.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)) or _Done())

    assert ac.exec_agy(["agy", "x"]) == 7
    argv, kw = calls[0]
    assert argv == ["agy", "x"]
    assert kw == {"stdin": ac.sys.stdin, "stdout": ac.sys.stdout, "stderr": ac.sys.stderr, "creationflags": 0}


def test_coordinator_agy_alias_delegates():
    assert ALIAS.is_file()
    assert "agy-coordinator.py" in ALIAS.read_text(encoding="utf-8")


def _adapter():
    from _unimatrix.adapters import agy
    return agy


def _planner_row(content):
    return json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": content}) + "\n"


def test_await_reply_has_no_deadline_parameter_and_waits_while_the_host_lives(tmp_path):
    import asyncio
    import inspect

    agy = _adapter()
    assert "timeout" not in inspect.signature(agy.await_reply).parameters
    transcript = tmp_path / "t.jsonl"
    polls = []

    def alive():
        polls.append(1)
        if len(polls) == 5:
            transcript.write_text(_planner_row("late"), encoding="utf-8")
        return True

    assert asyncio.run(agy.await_reply(transcript, 0, alive, interval=0.01)) == "late"
    assert len(polls) == 5


def test_await_reply_ends_with_no_reply_once_the_host_is_proven_gone(tmp_path):
    import asyncio

    agy = _adapter()
    assert asyncio.run(agy.await_reply(tmp_path / "absent.jsonl", 0, lambda: False, interval=0.01)) == agy.NO_REPLY


@pytest.fixture
def agy_turn_env(tmp_path, monkeypatch):
    from coordinator_core.session import external_registry

    agy = _adapter()
    state = tmp_path / "agy-legs"
    state.mkdir()
    monkeypatch.setattr(agy.paths, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(external_registry, "host_gone", lambda sid: False)
    transcript = agy.transcript_path("conv1")
    transcript.parent.mkdir(parents=True)
    return agy, state / "conv1.json", transcript


@pytest.mark.parametrize("witness", ["mismatch", "unavailable", "unstamped", "gone"])
def test_accepted_turn_distinguishes_host_loss_from_an_indeterminate_probe(
    agy_turn_env, monkeypatch, witness
):
    agy, record, transcript = agy_turn_env
    binding = {"agy_pid": 41}
    if witness != "unstamped":
        binding["agy_proc_start"] = "original"
    record.write_text(json.dumps(binding), encoding="utf-8")

    def start(pid):
        if witness == "unavailable":
            raise PermissionError("birth unavailable")
        if witness == "gone":
            raise ProcessLookupError(pid)
        return "replacement"

    def send(*args):
        # The accepting turn still belongs to the original process.
        record.write_text(json.dumps({"agy_pid": 42, "agy_proc_start": "replacement"}), encoding="utf-8")
        return {"ok": True}

    async def next_poll(_):
        assert witness in {"unavailable", "unstamped"}, "the original host is proven gone"
        transcript.write_text(_planner_row("eventual"), encoding="utf-8")

    monkeypatch.setattr(agy._proc, "pid_alive", lambda pid: pid != 41 or witness not in {"gone", "unstamped"})
    monkeypatch.setattr(agy._proc, "proc_start", start)
    monkeypatch.setattr(agy.turn_liveness.asyncio, "sleep", next_poll)
    result = asyncio.run(agy.agy_turn("route", transcript, "hello", sender=send))
    assert result == ("eventual" if witness in {"unavailable", "unstamped"} else agy.NO_REPLY)


def test_processless_turn_waits_through_missing_state_and_a_failed_probe(agy_turn_env, monkeypatch):
    from coordinator_core.session import external_registry

    agy, record, transcript = agy_turn_env
    checks = []

    def host_gone(sid):
        checks.append(sid)
        if len(checks) == 1:
            raise OSError("probe unavailable")
        return False

    async def next_poll(_):
        if len(checks) == 1:
            record.write_text('{"mode":"pending","spooled":true}', encoding="utf-8")
        else:
            transcript.write_text(_planner_row("eventual"), encoding="utf-8")

    monkeypatch.setattr(external_registry, "host_gone", host_gone)
    monkeypatch.setattr(agy.turn_liveness.asyncio, "sleep", next_poll)
    result = asyncio.run(agy.agy_turn("missing", transcript, "hello", sender=lambda *_: {"ok": True}))
    assert result == "eventual"
    assert checks == ["conv1", "conv1"]


@pytest.mark.parametrize("reply", [False, True])
def test_processless_delivered_turn_observes_socket_removal(agy_turn_env, monkeypatch, reply):
    agy, _, transcript = agy_turn_env
    if agy.sys.platform == "win32":
        pytest.skip("Unix socket pathname identity")
    with tempfile.TemporaryDirectory() as sockdir, socket.socket(socket.AF_UNIX) as leg:
        endpoint = Path(sockdir) / "leg"
        with monkeypatch.context() as short_path:
            short_path.chdir(sockdir)
            leg.bind("leg")

        def send(*args):
            endpoint.unlink()
            return {"ok": True}

        lstat = os.lstat

        def probe(path, *args, **kwargs):
            if path == endpoint and reply and not endpoint.exists():
                transcript.write_text(_planner_row("final"), encoding="utf-8")
            return lstat(path, *args, **kwargs)

        async def unexpected_poll(_):
            pytest.fail("the established route has been removed")

        monkeypatch.setattr(agy.os, "lstat", probe)
        monkeypatch.setattr(agy.turn_liveness.asyncio, "sleep", unexpected_poll)
        result = asyncio.run(agy.agy_turn(endpoint, transcript, "hello", sender=send))
    assert result == ("final" if reply else agy.NO_REPLY)


def test_processless_pipe_waits_through_probe_failure_until_the_route_is_gone(
    agy_turn_env, monkeypatch
):
    agy, _, transcript = agy_turn_env
    endpoint = r"\\.\pipe\agy-leg-conv1"
    checks = []

    def wait_named_pipe(path, _):
        assert path == endpoint
        checks.append(path)
        if len(checks) == 1:
            raise PermissionError("probe unavailable")
        raise FileNotFoundError(path)

    async def next_poll(_):
        assert len(checks) == 1

    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(WaitNamedPipe=wait_named_pipe))
    monkeypatch.setattr(agy.turn_liveness.asyncio, "sleep", next_poll)
    result = asyncio.run(agy.agy_turn(endpoint, transcript, "hello", sender=lambda *_: {"ok": True}))
    assert result == agy.NO_REPLY
    assert len(checks) == 2
