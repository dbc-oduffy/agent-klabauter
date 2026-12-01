"""agy-coordinator launches agy with EM defaults and does not shadow a bare agy."""

import importlib.util
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "agy-coordinator.py"
ALIAS = Path(__file__).resolve().parents[1] / "coordinator-agy.py"
spec = importlib.util.spec_from_file_location("agy_coordinator", BIN)
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)


def test_interactive_argv_skips_permissions_and_sets_em_defaults():
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, model_for_role

    argv = ac.interactive_argv("agy", ["--add-dir", "/tmp/work"])
    assert argv[:2] == ["agy", "--dangerously-skip-permissions"]
    assert "-p" not in argv and "-r" not in argv
    assert argv[-2:] == ["--add-dir", "/tmp/work"]
    assert argv[argv.index("--model") + 1] == model_for_role("agy", "em")
    assert argv[argv.index("--effort") + 1] == AGY_EM_EFFORT


def test_interactive_argv_respects_caller_overrides():
    argv = ac.interactive_argv("agy", ["--model", "gemini-4-neon", "--effort=medium", "--mode", "plan"])
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--mode") + 1] == "plan"
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "gemini-4-neon"
    assert "--effort" not in argv
    assert "--effort=medium" in argv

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
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, model_for_role

    argv = ac.headless_argv("agy", "hello", ["--add-dir", "/work"])
    assert "--dangerously-skip-permissions" in argv
    assert argv[argv.index("-p") + 1] == "hello"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == model_for_role("agy", "em")
    assert argv[argv.index("--effort") + 1] == AGY_EM_EFFORT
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

    with pytest.raises(SystemExit):
        ac.main(["-p"])


def _fake_bar(monkeypatch, result):
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import pty_bar

    calls = []
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda command, line_for, **kw: calls.append((command, line_for)) or result)
    return calls


def test_interactive_launch_runs_under_the_shared_bar(monkeypatch):
    calls = _fake_bar(monkeypatch, 5)
    monkeypatch.setattr(ac.os, "name", "posix")
    monkeypatch.setattr(ac, "agy_binary", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: pytest.fail("interactive terminal launch must use run_with_bar"))
    monkeypatch.setenv("COORDINATOR_STATUS_BAR_OWNED", "1")

    assert ac.main(["--add-dir", "/repo"]) == 5
    command, line_for = calls[0]
    assert command[0] == "/usr/local/bin/agy" and "-p" not in command
    assert "COORDINATOR_STATUS_BAR_OWNED" not in ac.os.environ
    assert callable(line_for)


def test_no_terminal_keeps_exec_path(monkeypatch):
    calls = _fake_bar(monkeypatch, None)
    seen = []
    monkeypatch.setattr(ac.os, "name", "posix")
    monkeypatch.setattr(ac, "agy_binary", lambda: "agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 0)
    monkeypatch.setenv("COORDINATOR_STATUS_BAR_OWNED", "1")

    assert ac.main([]) == 0
    assert len(calls) == 1 and seen[0][0] == "agy"
    assert "COORDINATOR_STATUS_BAR_OWNED" not in ac.os.environ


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
    assert kw == {"stdin": ac.sys.stdin, "stdout": ac.sys.stdout, "stderr": ac.sys.stderr}


def test_coordinator_agy_alias_delegates():
    assert ALIAS.is_file()
    assert "agy-coordinator.py" in ALIAS.read_text(encoding="utf-8")
