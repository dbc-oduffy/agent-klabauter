"""codex-coordinator launches codex as a coordinator EM and does not shadow a bare codex."""

import importlib.util
import os
import subprocess
import types
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
BIN = BIN_DIR / "codex-coordinator.py"
ALIAS = BIN_DIR / "coordinator-codex.py"
spec = importlib.util.spec_from_file_location("codex_coordinator", BIN)
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

BYPASS = "--dangerously-bypass-approvals-and-sandbox"
CONCURRENCY = "agents.max_concurrent_threads_per_session=8"
EXPECTED_ENV = "COORDINATOR_CODEX_EXPECTED_MODEL"


def test_help_describes_windows_app_server_and_embedded_concurrency(capsys):
    assert cc.main(["--help"]) == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Windows TUI attaches to the loopback app-server for its launch directory" in help_text
    assert "Embedded and non-terminal launches pass the cap to the client" in help_text


def test_interactive_argv_leads_with_bypass_then_the_callers_args():
    argv = cc.interactive_argv("codex", ["--cd", "/work"])
    assert argv == ["codex", BYPASS, "--cd", "/work"]
    assert "--model" not in argv and "-m" not in argv


@pytest.mark.parametrize("extra", [["--yolo"], [BYPASS], ["--yolo", BYPASS, "--yolo"], ["--cd", "/w", "--yolo"]])
def test_a_caller_yolo_or_bypass_folds_into_exactly_one_bypass(extra):
    argv = cc.interactive_argv("codex", extra)
    assert argv.count(BYPASS) == 1 and "--yolo" not in argv
    assert argv[1] == BYPASS
    assert argv[2:] == [a for a in extra if a not in (BYPASS, "--yolo")]


def test_a_yolo_after_the_option_terminator_is_the_callers_prompt_text():
    argv = cc.interactive_argv("codex", ["--", "--yolo"])
    assert argv == ["codex", BYPASS, "--", "--yolo"]


@pytest.mark.parametrize("extra", [
    ["-c", "agents.max_concurrent_threads_per_session=3"],
    ["--config", "agents.max_concurrent_threads_per_session=3"],
    ["--config=agents.max_concurrent_threads_per_session=3"],
    ["-cagents.max_concurrent_threads_per_session=3"],
])
def test_a_caller_config_for_the_concurrency_key_is_kept_as_given(extra):
    argv = cc.interactive_argv("codex", extra)
    assert argv == ["codex", BYPASS, *extra]
    assert CONCURRENCY not in argv


def test_a_caller_config_for_another_key_adds_no_concurrency_default():
    argv = cc.interactive_argv("codex", ["-c", "model_reasoning_effort=high"])
    assert argv == ["codex", BYPASS, "-c", "model_reasoning_effort=high"]


def test_a_config_flag_after_the_option_terminator_stays_prompt_text():
    argv = cc.interactive_argv("codex", ["--", "-c", "agents.max_concurrent_threads_per_session=3"])
    assert argv == ["codex", BYPASS, "--", "-c", "agents.max_concurrent_threads_per_session=3"]


@pytest.mark.parametrize("extra", [
    ["--sandbox", "read-only"], ["--sandbox=read-only"], ["-s", "read-only"], ["-sread-only"],
    ["--ask-for-approval", "never"], ["-a", "never"], ["--profile", "p"], ["-p", "p"], ["-pp"],
    ["--full-auto"], ["-c", "approval_policy=never"], ["--config=sandbox_mode=read-only"],
    ["-c", "sandbox_workspace_write.network_access=true"], ["-cprofile=p"], ["-c", "default_permissions=x"],
])
def test_a_callers_explicit_policy_is_kept_with_no_bypass(extra):
    argv = cc.interactive_argv("codex", ["--cd", "/w", *extra])
    assert argv == ["codex", "--cd", "/w", *extra]


def test_an_explicit_policy_keeps_the_callers_yolo_untouched_and_the_callers_concurrency():
    extra = ["--yolo", "-s", "read-only", "-c", "agents.max_concurrent_threads_per_session=2"]
    assert cc.interactive_argv("codex", extra) == ["codex", *extra]


@pytest.mark.parametrize("extra", [
    ["--cd", "/w"], ["-c", "model_reasoning_effort=high"], ["--", "--sandbox", "read-only"],
    ["--", "-c", "approval_policy=never"],
])
def test_no_policy_or_a_policy_after_the_terminator_keeps_the_bypass_default(extra):
    argv = cc.interactive_argv("codex", extra)
    assert argv[:2] == ["codex", BYPASS]
    assert argv[2:] == extra


@pytest.mark.parametrize("extra", [["resume", "--last"], ["--yolo", "resume", "--last"], [BYPASS, "resume"]])
def test_resume_carries_no_bypass_and_no_model(extra):
    argv = cc.interactive_argv("codex", extra, resuming=True)
    assert BYPASS not in argv and "--yolo" not in argv
    assert "--model" not in argv and "-m" not in argv
    assert argv == ["codex", *[a for a in extra if a not in (BYPASS, "--yolo")]]


def test_a_fresh_launch_still_leads_with_bypass_when_not_resuming():
    assert cc.interactive_argv("codex", ["--cd", "/w"], resuming=False)[1] == BYPASS


def test_main_resume_hands_the_launcher_no_bypass_and_no_model(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    cc.main(["resume", "--last"])
    (argv, _), = calls["call"]
    assert BYPASS not in argv and "--model" not in argv
    assert argv[-2:] == ["resume", "--last"]
    assert EXPECTED_ENV not in os.environ


def test_main_hands_the_launcher_no_concurrency_cap_for_it_to_apply(monkeypatch):
    mod = cc.load_launcher()
    monkeypatch.setattr(cc, "load_launcher", lambda: mod)
    seen = {}
    monkeypatch.setattr(cc, "run_under_bar", lambda launcher, args: seen.setdefault("args", args) and None)
    monkeypatch.setattr(mod, "main", lambda args: seen.setdefault("launcher_args", args) and 0)
    cc.main([])
    assert "-c" not in seen["args"] and CONCURRENCY not in seen["args"]


def test_strip_coordinator_drops_only_that_flag():
    assert cc.strip_coordinator(["--coordinator", "--cd", "/w", "--coordinator"]) == ["--cd", "/w"]


def _launcher(monkeypatch, *, nt: bool):
    """The real unimatrix-codex-launch module with its os/subprocess seen as a mocked platform."""
    mod = cc.load_launcher()
    monkeypatch.setattr(cc, "load_launcher", lambda: mod)
    calls = {"call": [], "execv": []}

    def fake_call(argv, **kw):
        calls["call"].append((argv, kw))
        return 7

    mod.subprocess = types.SimpleNamespace(call=fake_call, DEVNULL=subprocess.DEVNULL, run=None, Popen=None)
    mod.os = types.SimpleNamespace(**{**vars(os), "name": "nt" if nt else "posix",
                                      "execv": lambda path, argv: calls["execv"].append((path, argv))})
    monkeypatch.setattr("shutil.which", lambda name: "codex-bin")
    monkeypatch.setenv(EXPECTED_ENV, "stale")
    return calls


def test_main_on_windows_inherits_the_console_with_one_model_and_the_env_set(monkeypatch):
    from coordinator_core.agent_pipe.model_tiers import resolve

    calls = _launcher(monkeypatch, nt=True)
    tty = types.SimpleNamespace(isatty=lambda: True, write=len, flush=lambda: None)
    for name in ("stdin", "stdout", "stderr"):
        monkeypatch.setattr("sys." + name, tty)
    assert cc.main(["--coordinator", "--yolo", "--cd", "/w"]) == 7
    assert calls["execv"] == []
    (argv, kw), = calls["call"]
    assert argv[:4] == ["codex-bin", "-c", CONCURRENCY, BYPASS]
    assert argv.count(BYPASS) == 1 and "--coordinator" not in argv
    assert argv.count("-c") == 1
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == resolve("codex", 3)[1]
    assert os.environ[EXPECTED_ENV] == resolve("codex", 3)[1]
    assert "timeout" not in kw and "creationflags" not in kw
    assert "stdout" not in kw and "stderr" not in kw and "stdin" not in kw


def test_main_on_windows_with_a_policy_and_a_subcommand_puts_the_model_before_it(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    cc.main(["-s", "read-only", "exec", "hi"])
    (argv, _), = calls["call"]
    assert BYPASS not in argv
    assert argv[argv.index("exec") - 2] == "--model"
    assert argv[argv.index("-s") + 1] == "read-only"


def test_main_on_posix_execs_codex_with_one_model_and_the_env_set(monkeypatch):
    from coordinator_core.agent_pipe.model_tiers import resolve

    calls = _launcher(monkeypatch, nt=False)
    cc.main(["--yolo"])
    assert calls["call"] == []
    (path, argv), = calls["execv"]
    assert path == "codex-bin"
    assert argv[:4] == ["codex-bin", "-c", CONCURRENCY, BYPASS]
    assert argv.count("--model") == 1
    assert os.environ[EXPECTED_ENV] == resolve("codex", 3)[1]


def test_a_callers_own_model_is_not_doubled_and_clears_the_verifier_env(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    cc.main(["--model", "custom"])
    (argv, _), = calls["call"]
    assert argv.count("--model") == 1 and argv[argv.index("--model") + 1] == "custom"
    assert EXPECTED_ENV not in os.environ


def _bar(monkeypatch, *, nt: bool, result=5):
    """The real launcher module, with the shared pty helper recording what it is asked to run."""
    mod = cc.load_launcher()
    from _unimatrix import pty_bar

    monkeypatch.setattr(cc, "load_launcher", lambda: mod)
    runs = []
    launched = []
    monkeypatch.setattr(mod, "main", lambda args: launched.append(args) or 9)
    monkeypatch.setattr(pty_bar, "run_with_bar",
                        lambda command, line_for, **kw: runs.append((command, line_for)) or result)
    monkeypatch.setattr(cc, "os", types.SimpleNamespace(name="nt" if nt else "posix"))
    return runs, launched


def test_a_posix_tui_launch_runs_the_launcher_script_as_the_proxied_child(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=False)
    assert cc.main(["--cd", "/w"]) == 5
    (command, line_for), = runs
    assert command[:2] == [cc.sys.executable, str(BIN_DIR / "unimatrix-codex-launch.py")]
    assert command[2:] == cc.interactive_argv("codex", ["--cd", "/w"])[1:]
    assert launched == []
    assert callable(line_for)


def test_none_from_run_with_bar_keeps_the_plain_launch_with_the_mark_dropped(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=False, result=None)
    monkeypatch.setenv("COORDINATOR_STATUS_BAR_OWNED", "1")
    assert cc.main(["--cd", "/w"]) == 9
    assert len(runs) == 1 and len(launched) == 1
    assert "COORDINATOR_STATUS_BAR_OWNED" not in os.environ


@pytest.mark.parametrize("argv", [["resume"], ["fork", "abc"], ["resume", "--last"]])
def test_resume_and_fork_get_the_bar(monkeypatch, argv):
    runs, launched = _bar(monkeypatch, nt=False)
    assert cc.main(argv) == 5
    assert len(runs) == 1 and launched == []


@pytest.mark.parametrize("argv", [["exec", "hi"], ["login"], ["-s", "read-only", "exec", "hi"], ["--version"], ["mcp", "list"]])
def test_non_tui_subcommands_never_get_the_bar(monkeypatch, argv):
    runs, launched = _bar(monkeypatch, nt=False)
    assert cc.main(argv) == 9
    assert runs == [] and len(launched) == 1


def test_a_none_result_keeps_the_launchers_own_path(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=False, result=None)
    assert cc.main(["--cd", "/w"]) == 9
    assert len(runs) == 1 and len(launched) == 1


def test_windows_tui_launch_runs_under_the_conpty_host_with_the_codex_line(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=True)
    from _unimatrix import conpty_bar, status_bar_line

    conpty_runs = []
    monkeypatch.setattr(conpty_bar, "run_with_bar",
                        lambda command, line_for, **kw: conpty_runs.append((command, line_for)) or 6)
    monkeypatch.setattr(status_bar_line, "line_for_pid", lambda kind, pid: f"{kind}:{pid}")
    assert cc.main(["--cd", "/w"]) == 6
    (command, line_for), = conpty_runs
    assert command[:2] == [cc.sys.executable, str(BIN_DIR / "unimatrix-codex-launch.py")]
    assert line_for(42) == "codex:42"
    assert runs == [] and launched == []


def test_windows_none_from_the_conpty_host_keeps_the_plain_launch(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=True)
    from _unimatrix import conpty_bar

    monkeypatch.setattr(conpty_bar, "run_with_bar", lambda command, line_for, **kw: None)
    assert cc.main(["--cd", "/w"]) == 9
    assert runs == [] and len(launched) == 1


def test_windows_non_tui_subcommand_never_reaches_the_conpty_host(monkeypatch):
    runs, launched = _bar(monkeypatch, nt=True)
    from _unimatrix import conpty_bar

    monkeypatch.setattr(conpty_bar, "run_with_bar", lambda *a, **k: pytest.fail("exec is not a TUI"))
    assert cc.main(["exec", "hi"]) == 9
    assert runs == [] and len(launched) == 1


def test_alias_delegates_to_codex_coordinator_through_runpy():
    text = ALIAS.read_text(encoding="utf-8")
    assert "runpy.run_path" in text and 'with_name("codex-coordinator.py")' in text
    assert BIN.is_file()
