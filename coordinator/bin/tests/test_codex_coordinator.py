"""codex-coordinator launches codex as a coordinator EM and does not shadow a bare codex."""

import importlib.util
import json
import os
import subprocess
import sys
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


class _OsNamed:
    """`os` with another `name`, for one module's binding; the process-global `os` is untouched."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str) -> object:
        return getattr(os, attr)


@pytest.fixture(autouse=True)
def _handbrake(monkeypatch):
    """The cases here fix the handbrake answer; `test_launch_defaults.py` covers both answers."""
    monkeypatch.setattr(cc, "_handbrake_off", lambda: True)


@pytest.fixture(autouse=True)
def _disposable_codex_home(monkeypatch, tmp_path):
    """main() reads, heals and records app-server ports under the Codex home: never the operator's."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


OLD_PACKAGE = "OpenAI.Codex_26.1209.5187.0_x64__2p2nqsd0c76g0"
NEW_PACKAGE = "OpenAI.Codex_26.1215.5372.0_x64__2p2nqsd0c76g0"


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsApps paths carry a drive letter")
@pytest.mark.parametrize("server", ["none", "stale"])
def test_windows_coordinator_heals_before_the_first_spawn_and_replaces_a_stale_server(monkeypatch, tmp_path, server):
    import json
    import tomllib

    from coordinator_core.install import codex_windowsapps_heal as heal_mod

    apps = tmp_path / "WindowsApps"
    old, new = apps / OLD_PACKAGE, apps / NEW_PACKAGE
    (new / "app").mkdir(parents=True)
    for name in ("node.exe", "cua.exe", "cua-repl.mjs"):
        (new / "app" / name).write_text("")
    config = tmp_path / "config.toml"
    config.write_text("".join(
        f"[mcp_servers.{repl}]\ncommand = {json.dumps(str(old / 'app' / exe))}\nargs = {json.dumps(args)}\n"
        for repl, exe, args in (("node_repl", "node.exe", []),
                                ("cua_repl", "cua.exe", [str(old / "app" / "cua-repl.mjs")]))), encoding="utf-8")
    monkeypatch.setattr(heal_mod, "resolve_install_location", lambda: str(new))

    launcher = cc.load_launcher()
    monkeypatch.setattr(cc, "load_launcher", lambda: launcher)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "codex-bin")
    monkeypatch.setattr(launcher, "interactive_terminal", lambda: True)
    spawns, up = [], set()

    def record(argv):
        servers = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]
        paths = [servers["node_repl"]["command"], servers["cua_repl"]["command"], *servers["cua_repl"]["args"]]
        spawns.append((argv, all(os.path.exists(p) for p in paths)))

    def popen(argv, **kw):
        record(argv)
        up.add(int(argv[-1].rsplit(":", 1)[1]))

    port_file = launcher.ws_port_file(tmp_path, os.getcwd())
    if server == "stale":
        up.add(5555)
        port_file.parent.mkdir(parents=True)
        port_file.write_text("5555")
    real = launcher.ensure_ws_daemon
    monkeypatch.setattr(launcher, "ensure_ws_daemon", lambda codex, pf, **k: real(
        codex, pf, popen=popen, live=lambda p: p in up, sleep=lambda s: None, alloc=lambda: 6666, **k))
    monkeypatch.setattr(launcher.subprocess, "call", lambda argv, **kw: record(argv) or 0)

    assert cc.main([]) == 0
    assert [healed for _, healed in spawns] == [True, True]
    assert spawns[0][0][1] == "app-server"
    assert "ws://127.0.0.1:6666" in spawns[1][0]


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
    monkeypatch.setattr(mod, "main", lambda args: seen.setdefault("launcher_args", args) and 0)
    cc.main([])
    assert seen["launcher_args"] == [BYPASS]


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
    assert argv[:4] == ["codex-bin", "-c", CONCURRENCY, "--profile"] and argv[5] == BYPASS
    assert argv.count(BYPASS) == 1 and "--coordinator" not in argv
    assert argv.count("-c") == 1
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == resolve("codex", 3)[1]
    assert os.environ[EXPECTED_ENV] == resolve("codex", 3)[1]
    assert "timeout" not in kw and kw["creationflags"] == 0
    assert "stdout" not in kw and "stderr" not in kw and "stdin" not in kw


def test_main_on_windows_with_a_policy_and_a_subcommand_puts_the_model_before_it(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    cc.main(["-s", "read-only", "exec", "hi"])
    (argv, _), = calls["call"]
    assert BYPASS not in argv
    assert argv[argv.index("exec") - 2] == "--model"
    assert argv[argv.index("-s") + 1] == "read-only"


def test_windows_headless_exec_waits_for_the_child_without_a_timeout(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    assert cc.main(["exec", "hi"]) == 7
    (argv, kw), = calls["call"]
    assert argv[-2:] == ["exec", "hi"]
    assert "timeout" not in kw


def test_main_on_posix_execs_codex_with_one_model_and_the_env_set(monkeypatch):
    from coordinator_core.agent_pipe.model_tiers import resolve

    calls = _launcher(monkeypatch, nt=False)
    cc.main(["--yolo"])
    assert calls["call"] == []
    (path, argv), = calls["execv"]
    assert path == "codex-bin"
    assert argv[:6] == ["codex-bin", "-c", CONCURRENCY, "-c", 'model_reasoning_effort="medium"', BYPASS]
    assert argv.count("--model") == 1
    assert os.environ[EXPECTED_ENV] == resolve("codex", 3)[1]


def test_a_callers_own_model_is_not_doubled_and_clears_the_verifier_env(monkeypatch):
    calls = _launcher(monkeypatch, nt=True)
    cc.main(["--model", "custom"])
    (argv, _), = calls["call"]
    assert argv.count("--model") == 1 and argv[argv.index("--model") + 1] == "custom"
    assert EXPECTED_ENV not in os.environ


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize(("argv", "launcher_args"), [
    ([], [BYPASS]),
    (["resume", "--last"], ["resume", "--last"]),
    (["fork", "abc"], [BYPASS, "fork", "abc"]),
    (["exec", "hi"], [BYPASS, "exec", "hi"]),
])
def test_main_uses_direct_launcher_without_a_second_status_surface(monkeypatch, platform, argv, launcher_args):
    launcher = cc.load_launcher()
    from _unimatrix import conpty_bar, pty_bar

    launched = []
    monkeypatch.setattr(cc, "load_launcher", lambda: launcher)
    monkeypatch.setattr(launcher, "main", lambda args: launched.append(args) or 9)
    for bar in (pty_bar, conpty_bar):
        monkeypatch.setattr(bar, "run_with_bar", lambda *a, **kw: pytest.fail("Codex already has a native footer"))
    with monkeypatch.context() as platform_patch:
        platform_patch.setattr(cc, "os", _OsNamed(platform))
        result = cc.main(argv)
    assert result == 9
    assert launched == [launcher_args]


def test_alias_delegates_to_codex_coordinator_through_runpy():
    text = ALIAS.read_text(encoding="utf-8")
    assert "runpy.run_path" in text and 'with_name("codex-coordinator.py")' in text
    assert BIN.is_file()


@pytest.mark.parametrize(("case", "expected"), [
    ("fresh", "bound"), ("worker-marker", "worker"), ("worker-row", "not-em"),
    ("missing-thread", "missing-thread"), ("foreign-thread", "unverified-thread"),
    ("foreign-caller", "unverified-thread"), ("stale", "unverified-thread"),
    ("inherited-session", "caller-mismatch"),
])
def test_hosted_thread_check(case, expected, monkeypatch, tmp_path, capsys):
    import psutil
    from coordinator_core.session import core, host_session_registry

    thread = "00000000-0000-4000-8000-0000000000aa"
    foreign = "00000000-0000-4000-8000-0000000000bb"
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "COORDINATOR_SESSION_ID",
                 "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    if case != "missing-thread":
        monkeypatch.setenv("CODEX_THREAD_ID", foreign if case == "foreign-thread" else thread)
    if case == "worker-marker":
        monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    if case == "inherited-session":
        monkeypatch.setenv("COORDINATOR_SESSION_ID", foreign)
    monkeypatch.setattr(host_session_registry, "_search_dirs", lambda directory: [tmp_path])
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **kw: case != "stale")
    host = types.SimpleNamespace(
        pid=4242, name=lambda: "codex", cmdline=lambda: ["codex"], create_time=lambda: 1_700_000_000
    )
    monkeypatch.setattr(psutil, "Process", lambda pid: types.SimpleNamespace(
        parents=lambda: [] if case == "foreign-caller" else [host]
    ))
    row = {
        "schema_version": 1, "provider": "codex", "session_id": thread, "cwd": str(tmp_path),
        "pid": host.pid, "start_epoch": host.create_time(), "observed_at": 1.0,
        "role": "worker" if case == "worker-row" else "em",
    }
    (tmp_path / f"{thread}.json").write_text(json.dumps(row), encoding="utf-8")
    monkeypatch.setattr(cc, "load_launcher", lambda: pytest.fail("the hosted check must not launch Codex"))

    assert cc.main(["--check-hosted-thread"]) == (0 if expected == "bound" else 1)
    reply = json.loads(capsys.readouterr().out)
    assert reply["status"] == expected
    assert reply["session_id"] == (thread if expected == "bound" else None)
