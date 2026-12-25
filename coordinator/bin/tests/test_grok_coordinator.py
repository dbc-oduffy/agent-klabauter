"""grok-coordinator launches grok as a child and does not shadow a bare grok."""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "grok-coordinator.py"
spec = importlib.util.spec_from_file_location("grok_coordinator", BIN)
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)


@pytest.fixture(autouse=True)
def _handbrake(monkeypatch):
    """The cases here fix the handbrake answer; `test_launch_defaults.py` covers both answers."""
    monkeypatch.setattr(gc, "_handbrake_off", lambda: True)


@pytest.fixture(autouse=True)
def _isolated_homes(tmp_path_factory, monkeypatch):
    """`main` refreshes the plugin copy; keep it off the real settings and Grok homes."""
    base = tmp_path_factory.mktemp("homes")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / "settings"))
    monkeypatch.setenv("GROK_HOME", str(base / "grok"))


@pytest.mark.parametrize("launch, argv", [
    ("run_interactive", []), ("_run_headless", ["-p", "x"]),
    ("_run_headless", ["--single", "x"]), ("_run_headless", ["--prompt-file", "f"]),
])
@pytest.mark.parametrize("fails", [False, True])
def test_each_launch_kind_refreshes_before_the_spawn_and_a_fault_never_stops_it(
    launch, argv, fails, monkeypatch, capsys,
):
    from coordinator_core.install import host_install_grok as hig

    order = []

    def refresh():
        order.append("refresh")
        if fails:
            raise RuntimeError("boom\nsecond")

    monkeypatch.setattr(hig, "refresh_managed_plugin", refresh)
    monkeypatch.setattr(gc, launch, lambda *a: order.append("spawn") or 7)
    assert gc.main(argv) == 7
    assert order == ["refresh", "spawn"]
    out, err = capsys.readouterr()
    assert out == ""
    assert err == ("grok-coordinator: plugin copy not refreshed: RuntimeError: boom second\n" if fails else "")


def test_a_failed_refresh_result_is_one_stderr_line(monkeypatch, capsys):
    from coordinator_core.install import host_install_grok as hig

    monkeypatch.setattr(hig, "refresh_managed_plugin",
                        lambda: hig.PluginApply(hig.PLUGIN_FAILED, "p", ("managed copy: no space",)))
    gc.refresh_plugin_copy()
    assert capsys.readouterr() == ("", "grok-coordinator: plugin copy not refreshed: managed copy: no space\n")


def test_an_unimportable_engine_says_the_refresh_did_not_run(monkeypatch, capsys):
    import coordinator_core.install

    monkeypatch.delattr(coordinator_core.install, "host_install_grok", raising=False)
    monkeypatch.setitem(sys.modules, "coordinator_core.install.host_install_grok", None)
    gc.refresh_plugin_copy()
    err = capsys.readouterr().err
    assert err.startswith("grok-coordinator: plugin copy refresh did not run: ") and err.count("\n") == 1


@pytest.mark.parametrize("flag", ["--help", "--version"])
def test_help_and_version_do_not_refresh(flag, monkeypatch):
    monkeypatch.setattr(gc, "refresh_plugin_copy", lambda: pytest.fail("refreshed"))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc.subprocess, "call", lambda *a, **k: 0)
    assert gc.main([flag]) == 0


def test_interactive_argv_skips_permissions_and_does_not_resume():
    from coordinator_core.agent_pipe.model_tiers import GROK_EM_EFFORT, resolve

    argv = gc.interactive_argv("grok", ["--cwd", "/tmp/work"])
    assert argv[:2] == ["grok", "--dangerously-skip-permissions"]
    assert "-p" not in argv and "-r" not in argv
    assert argv[-2:] == ["--cwd", "/tmp/work"]
    assert argv[argv.index("--model") + 1] == resolve("grok", 3)[1]
    assert argv[argv.index("--reasoning-effort") + 1] == GROK_EM_EFFORT == "medium"


def test_interactive_argv_keeps_a_caller_model():
    argv = gc.interactive_argv("grok", ["--model", "grok-4.5", "--cwd", "/tmp/work"])
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "grok-4.5"


def test_headless_argv_is_one_turn_without_resume():
    from coordinator_core.agent_pipe.model_tiers import resolve

    argv = gc.headless_argv("grok", "/work", "hello")
    assert "--dangerously-skip-permissions" in argv
    assert argv[argv.index("-p") + 1] == "hello"
    assert argv[argv.index("--cwd") + 1] == "/work"
    assert argv[argv.index("--model") + 1] == resolve("grok", 3)[1]
    assert "-r" not in argv and "--fork-session" not in argv


def test_strip_coordinator_is_not_forwarded():
    assert gc.strip_coordinator(["--coordinator", "--cwd", "/tmp/work"]) == ["--cwd", "/tmp/work"]
    assert "--coordinator" not in gc.interactive_argv("grok", gc.strip_coordinator(["--coordinator"]))


@pytest.mark.parametrize("single, with_prompt", [
    ("-p", True), ("--single", True), ("--single=", True),
    ("-p", False), ("--single", False),
])
@pytest.mark.parametrize("output_format", ["streaming-json", "streaming-messages-json"])
def test_public_single_preserves_native_flags_and_tracks_streaming(
    single, with_prompt, output_format, monkeypatch, tmp_path, capsysbinary,
):
    seen = []
    recorded = []
    output = b'{"type":"text","text":"hello"}\r\n{"type":"result","session_id":"native"}\n'

    def vendor(argv, **kwargs):
        seen.append((argv, kwargs))
        return type("Child", (), {
            "stdout": io.BytesIO(output),
            "wait": lambda self: 0,
            "__enter__": lambda self: self,
            "__exit__": lambda self, *exc: None,
        })()

    session_id_from_launch = gc.load_grok_adapter().session_id_from_launch
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: type("Adapter", (), {
        "grok_home": staticmethod(lambda: tmp_path),
        "session_id_from_launch": staticmethod(session_id_from_launch),
        "record_launch": staticmethod(lambda home, stdout, cwd: recorded.append((json.loads(stdout), cwd))),
    }))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *args: 0)
    monkeypatch.setattr(gc, "_inherit_redirected_stdio", lambda: {"stdin": 0, "stdout": 1, "stderr": 2})
    monkeypatch.setattr(gc.subprocess, "Popen", vendor)
    work = tmp_path / "work with spaces"
    work.mkdir()
    prompt = 'Literal "--coordinator" and --permission-mode words\nsecond line'
    prompt_args = [single]
    if single.endswith("="):
        prompt_args[0] += prompt
    elif with_prompt:
        prompt_args.append(prompt)
    extra = [
        "--permission-mode", "plan", "--output-format", output_format,
        "--cwd", str(work), "--model", "caller-model", "--deny", "Write",
        "--disallowed-tools", "Bash", *prompt_args,
    ]
    assert gc.main(["--coordinator", *extra]) == 0
    argv, kwargs = seen[0]
    assert argv[0] == "grok" and argv[-len(extra):] == extra
    assert "--dangerously-skip-permissions" not in argv
    assert argv.count("--permission-mode") == argv.count("--output-format") == argv.count("--model") == 1
    assert kwargs["cwd"] == os.getcwd()
    assert (kwargs["stdin"], kwargs["stdout"], kwargs["stderr"]) == (0, subprocess.PIPE, 2)
    assert capsysbinary.readouterr().out == output
    assert recorded == [({"type": "result", "session_id": "native"}, str(work))]


def test_public_headless_equals_and_default_controls(monkeypatch, tmp_path, capsysbinary):
    seen = []
    recorded = []
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: type("Adapter", (), {
        "grok_home": staticmethod(lambda: tmp_path),
        "record_launch": staticmethod(lambda *args: recorded.append(args)),
    }))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *args: 0)
    monkeypatch.setattr(gc, "_inherit_redirected_stdio", lambda: {"stdin": 0, "stdout": 1, "stderr": 2})
    monkeypatch.setattr(gc.subprocess, "run", lambda argv, **kwargs: (
        seen.append((argv, kwargs)) or subprocess.CompletedProcess(argv, 23, b"out\r\n", b"err\n")
    ))
    flags = ["--single=--coordinator", "--permission-mode=plan", "--model=explicit", "--output-format=plain"]
    assert gc.main(flags) == 23
    argv, kwargs = seen[-1]
    assert argv[-len(flags):] == flags
    for flag in ("--dangerously-skip-permissions", "--model", "--output-format"):
        assert flag not in argv
    assert kwargs["stdin"] == 0 and kwargs["capture_output"] is True
    assert capsysbinary.readouterr() == (b"out\r\n", b"err\n")
    assert not recorded

    for restrictions in (
        ["--deny", "Write"], ["--disallowed-tools=Bash"], ["--tools", "Read"], ["--sandbox=read-only"],
    ):
        assert gc.main([*restrictions, "--single"]) == 23
        argv, kwargs = seen[-1]
        assert argv[-len(restrictions) - 1:] == [*restrictions, "--single"]
        assert "--dangerously-skip-permissions" not in argv
        assert kwargs["stdin"] == 0

    assert gc.main(["-p", "hello"]) == 23
    argv, _ = seen[-1]
    assert argv.count("--dangerously-skip-permissions") == 1
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--cwd") + 1] == os.getcwd()
    assert argv[-2:] == ["-p", "hello"]


def test_public_short_attached_prompt_and_model(monkeypatch):
    seen = []
    monkeypatch.setattr(gc, "run_interactive", lambda extra: pytest.fail(f"unexpected interactive argv {extra}"))
    monkeypatch.setattr(gc, "_run_headless", lambda extra, options: (
        seen.append(gc._headless_argv("grok", "/work", extra, options)) or 23
    ))
    assert gc.main(["-phello world", "-mcaller-model"]) == 23
    argv = seen[0]
    assert argv[-2:] == ["-phello world", "-mcaller-model"]
    assert "--model" not in argv


def test_public_interactive_preserves_explicit_permission_and_argument_boundaries(monkeypatch):
    seen = []
    monkeypatch.setattr(gc, "run_interactive", lambda extra: (
        seen.append(gc.interactive_argv("grok", extra)) or 23
    ))
    extra = ["--permission-mode=plan", "--rules", "--single", "--", "--coordinator", "-p"]
    assert gc.main(["--coordinator", *extra]) == 23
    assert seen[0][-len(extra):] == extra
    assert "--dangerously-skip-permissions" not in seen[0]


def test_streaming_headless_writes_and_flushes_a_line_before_the_child_emits_the_next(monkeypatch, tmp_path):
    go = tmp_path / "go"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import pathlib, sys, time\n"
        "go = pathlib.Path(sys.argv[1])\n"
        "print('first', flush=True)\n"
        "deadline = time.time() + 20\n"
        "while not go.exists() and time.time() < deadline:\n"
        "    time.sleep(0.02)\n"
        "print('second-after-go' if go.exists() else 'second-without-go', flush=True)\n",
        encoding="utf-8",
    )

    class Sink:
        def __init__(self):
            self.chunks = []
            self.pending = []

        def write(self, data):
            self.pending.append(data)

        def flush(self):
            self.chunks.extend(self.pending)
            if self.pending and not go.exists():
                go.write_text("x", encoding="utf-8")
            self.pending = []

    sink = Sink()
    monkeypatch.setattr(gc.sys, "stdout", type("Out", (), {"buffer": sink})())
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: type("Adapter", (), {
        "grok_home": staticmethod(lambda: tmp_path),
        "session_id_from_launch": staticmethod(lambda line: None),
        "record_launch": staticmethod(lambda *args: None),
    }))
    monkeypatch.setattr(gc, "grok_binary", lambda: sys.executable)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *args: 0)
    monkeypatch.setattr(gc, "_inherit_redirected_stdio", lambda: {})
    monkeypatch.setattr(gc, "_headless_argv", lambda *a: [sys.executable, str(child_script), str(go)])
    assert gc._run_headless(["-p", "x"], {"--output-format": "streaming-json"}) == 0
    assert [c.strip() for c in sink.chunks] == [b"first", b"second-after-go"]


def test_stop_hook_file_names_the_script(tmp_path):
    path = gc.ensure_stop_hook(tmp_path, command="/engine/bin/unimatrix-grok-stop.py")
    body = path.read_text(encoding="utf-8")
    assert path.parent.name == "hooks"
    assert "/engine/bin/unimatrix-grok-stop.py" in body
    assert "Stop" in body


def test_the_hook_file_registers_stop_and_post_tool_use_on_one_command(tmp_path):
    path = gc.ensure_stop_hook(tmp_path, command="/engine/bin/unimatrix-grok-stop.py")
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert set(hooks) == {"Stop", "PostToolUse"}
    for event in hooks.values():
        assert event[0]["hooks"][0]["command"] == "/engine/bin/unimatrix-grok-stop.py"
        assert event[0]["hooks"][0]["timeout"] == 5


def test_the_windows_hook_file_points_both_events_at_the_cmd_wrapper(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "os", type("OS", (), {"name": "nt", "__getattr__": lambda self, n: getattr(os, n)})())
    path = gc.ensure_stop_hook(tmp_path)
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    commands = {e: hooks[e][0]["hooks"][0]["command"] for e in ("Stop", "PostToolUse")}
    assert commands["Stop"] == commands["PostToolUse"] == str(tmp_path / "hooks" / gc.STOP_HOOK_CMD)
    assert (tmp_path / "hooks" / gc.STOP_HOOK_CMD).is_file()


@pytest.mark.parametrize("extra, armed", [
    ([], True),
    (["--cwd", "/work"], True),
    (["--model", "grok-4.5"], True),
    (["do the thing"], False),
    (["--cwd", "/work", "do the thing"], False),
    (["-r", "abc"], False),
    (["--resume", "abc"], False),
    (["-c"], False),
    (["--continue"], False),
    (["--", "x"], False),
    (["agents"], False),
])
def test_the_arming_prompt_is_added_only_to_a_bare_interactive_launch(extra, armed):
    argv = gc.interactive_argv("grok", extra, enroll=True, tty=True)
    assert (argv[-1] == gc.ARMING_PROMPT) is armed
    assert argv[:-1] == gc.interactive_argv("grok", extra) if armed else argv == gc.interactive_argv("grok", extra)


@pytest.mark.parametrize("enroll, tty", [(False, True), (True, False), (False, False)])
def test_a_worker_or_a_redirected_launch_gets_no_arming_prompt(enroll, tty):
    assert gc.ARMING_PROMPT not in gc.interactive_argv("grok", [], enroll=enroll, tty=tty)


def test_run_interactive_passes_enroll_and_the_terminal_check(monkeypatch, tmp_path):
    seen = []
    child = type("C", (), {"pid": 1, "wait": lambda self: 0})()
    for worker, tty in ((False, True), (True, True), (False, False)):
        for stream in ("__stdin__", "__stdout__"):
            monkeypatch.setattr(sys, stream, type("S", (), {"isatty": lambda self, t=tty: t})())
        monkeypatch.setattr(gc, "load_grok_adapter", lambda w=worker: type("M", (), {
            "grok_home": staticmethod(lambda: tmp_path), "coordinator_worker": staticmethod(lambda: w)}))
        monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
        monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
        monkeypatch.setattr(gc, "ensure_context_window", lambda *a, **k: None)
        monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
        monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: None)
        monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: None)
        monkeypatch.setattr(gc.subprocess, "Popen", lambda argv, **k: seen.append(argv) or child)
        gc.run_interactive([])
    assert [a[-1] == gc.ARMING_PROMPT for a in seen] == [True, False, False]


SID = "01a1c000-0000-7000-8000-00000000c5c5"


def _stop_module():
    spec = importlib.util.spec_from_file_location("unimatrix_grok_stop_c5", BIN.with_name("unimatrix-grok-stop.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def armed_home(tmp_path, monkeypatch):
    from _unimatrix import proc

    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "active_sessions.json").write_text(
        json.dumps([{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)}]), encoding="utf-8")
    state = {"argv": ["/home/u/.grok/bin/grok", "--dangerously-skip-permissions"], "start": "t1"}
    monkeypatch.setattr(proc, "_process_argv", lambda pid: state["argv"])
    monkeypatch.setattr(proc, "proc_start", lambda pid, platform=None: state["start"])
    return tmp_path, state


def _stop(mod, home, **extra):
    return mod.decide({"promptId": "p1", "session_id": SID, **extra}, home=home)


def test_a_stop_with_no_live_watcher_returns_the_arming_instruction_once_per_process(armed_home):
    home, state = armed_home
    mod = _stop_module()
    first = _stop(mod, home)
    assert first["decision"] == "block"
    assert "monitor" in first["reason"] and "persistent" in first["reason"]
    assert f"--watch --session-id {SID}" in first["reason"]
    assert _stop(mod, home) is None
    state["start"] = "t2"  # the session resumed in a new process
    assert _stop(mod, home)["decision"] == "block"


def test_a_stop_with_a_live_watcher_and_no_mail_returns_nothing(armed_home):
    home, _ = armed_home
    root = home / "unimatrix-inbox" / SID
    root.mkdir(parents=True)
    (root / "watch.json").write_text(json.dumps({"pid": os.getpid(), "ts": 1.0}), encoding="utf-8")
    assert _stop(_stop_module(), home) is None
    assert not (root / "armed.json").exists()


def test_a_dead_watcher_pid_does_not_count_as_live(armed_home):
    home, _ = armed_home
    root = home / "unimatrix-inbox" / SID
    root.mkdir(parents=True)
    (root / "watch.json").write_text(json.dumps({"pid": 2 ** 22 + 12345, "ts": 1.0}), encoding="utf-8")
    assert _stop(_stop_module(), home)["decision"] == "block"


@pytest.mark.parametrize("flag", [["-p", "hi"], ["--single", "hi"], ["--prompt-file", "f"],
                                  ["--prompt-json", "{}"], ["-r", "abc", "-p", "x"], ["-phello"]])
def test_a_headless_stop_never_returns_the_arming_instruction(armed_home, flag):
    home, state = armed_home
    state["argv"] = ["/x/grok", "--cwd", "/w", *flag]
    assert _stop(_stop_module(), home) is None


def test_a_stop_whose_process_arguments_are_unreadable_or_not_grok_does_not_arm(armed_home):
    home, state = armed_home
    mod = _stop_module()
    state["argv"] = None
    assert _stop(mod, home) is None
    state["argv"] = ["/usr/bin/python3", "-m", "pytest"]
    assert _stop(mod, home) is None


def test_mail_and_arming_due_at_one_stop_share_one_reason(armed_home):
    from _unimatrix.adapters import grok as pg

    home, _ = armed_home
    pending = pg.inbox_root(home, SID) / "pending"
    pending.mkdir(parents=True)
    (pending / f"{'b' * 32}.json").write_text(json.dumps(
        {"msg_id": "b" * 32, "role": "agent", "text": "hello", "sender": "peer", "queued_at": 1.0}), encoding="utf-8")
    reason = _stop(_stop_module(), home)["reason"]
    assert "hello" in reason and "monitor" in reason


def test_a_continuing_stop_is_not_asked_to_arm(armed_home):
    home, _ = armed_home
    assert _stop(_stop_module(), home, stopHookActive=True) is None


@pytest.mark.skipif(os.name != "nt", reason="Grok runs Windows hooks through PowerShell")
def test_windows_stop_hook_runs_without_a_py_file_association(tmp_path):
    path = gc.ensure_stop_hook(tmp_path)
    command = json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert command.endswith(".cmd") and '"' not in command
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("no PowerShell on this box")
    # Spawn it as Grok does: the command string through PowerShell, the hook payload on stdin.
    proc = subprocess.run([shell, "-NoProfile", "-Command", command], input="{}",
                          capture_output=True, text=True, timeout=60)
    assert "file type" not in (proc.stdout + proc.stderr)
    assert proc.returncode == 0, proc.stderr


def test_tmp_sessions_sweep_removes_dead_empty_dirs_only(tmp_path):
    root = tmp_path / "tmp" / "sessions"
    (root / "dead" / "sub").mkdir(parents=True)
    (root / "live").mkdir()
    (root / "has-file").mkdir()
    (root / "has-file" / "keep.txt").write_text("x")
    assert gc.sweep_tmp_sessions(tmp_path / "work", {"live"}, drive_root=tmp_path) == 1
    assert not (root / "dead").exists()
    assert (root / "live").is_dir() and (root / "has-file" / "keep.txt").is_file()


def test_tmp_sessions_sweep_removes_the_emptied_tmp_root(tmp_path):
    (tmp_path / "tmp" / "sessions" / "dead").mkdir(parents=True)
    gc.sweep_tmp_sessions(tmp_path, set(), drive_root=tmp_path)
    assert not (tmp_path / "tmp").exists()


def test_register_host_binding_adopts_the_session_through_the_engine(monkeypatch):
    from coordinator_core.session import external_registry

    seen = []
    monkeypatch.setattr(external_registry, "adopt_grok_session",
                        lambda sid, env=None, *a, **k: seen.append((sid, env)) or {"role": "em"})
    sid = "01a21334-b3fa-70b0-b317-abd3a378a142"
    assert gc.register_host_binding(sid) is True
    assert seen == [(sid, {"GROK_SESSION_ID": sid})]


def test_register_host_binding_is_false_without_evidence(monkeypatch):
    from coordinator_core.session import external_registry

    monkeypatch.setattr(external_registry, "adopt_grok_session", lambda *a, **k: None)
    assert gc.register_host_binding("01a21334-b3fa-70b0-b317-abd3a378a142") is False


def test_run_interactive_binds_the_child_to_a_kill_on_close_job(monkeypatch, tmp_path):
    bound = []
    child = type("C", (), {"pid": 4242, "wait": lambda self: 3})()
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: type("M", (), {
        "grok_home": staticmethod(lambda: tmp_path / "home"), "coordinator_worker": staticmethod(lambda: False)}))
    monkeypatch.setattr(gc, "grok_binary", lambda: "bin/grok.exe")
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: None)
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: bound.append(pid))

    assert gc.run_interactive([]) == 3
    assert bound == [4242]


def test_default_entry_keeps_the_native_terminal_and_delivers_child_mail(monkeypatch, tmp_path):
    import threading
    from types import SimpleNamespace

    from _unimatrix import conpty_bar, pty_bar

    adapter = gc.load_grok_adapter()
    target = "0123abcd-4567-89ef-0123-456789abcdef"
    sibling = "fedcba98-7654-3210-fedc-ba9876543210"
    pid = 4242
    (tmp_path / "active_sessions.json").write_text(json.dumps([
        {"session_id": sibling, "pid": pid + 1}, {"session_id": target, "pid": pid},
    ]), encoding="utf-8")
    listening = threading.Event()
    stopped = []
    bound = []
    launches = []

    class Inbox:
        def __init__(self, home, session_id, *, on_line):
            self.session_id = session_id

        def start(self):
            pending = adapter.inbox_root(tmp_path, self.session_id) / "pending"
            pending.mkdir(parents=True)
            (pending / f"{'a' * 32}.json").write_text(
                json.dumps({"role": "agent", "text": "scope-2 nonce"}), encoding="utf-8")
            listening.set()

        def stop(self):
            stopped.append(self.session_id)

    def wait_for_child():
        assert listening.wait(1), "the launcher did not start the native child's inbox"
        return 17

    def launch(argv, **kwargs):
        launches.append((argv, kwargs))
        return SimpleNamespace(pid=pid, wait=wait_for_child)

    for bar in (pty_bar, conpty_bar):
        monkeypatch.setattr(bar, "run_with_bar", lambda *a, **k: pytest.fail("duplicate footer relay"))
    for stream in ("__stdin__", "__stdout__", "__stderr__"):
        monkeypatch.setattr(sys, stream, SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "argv", [str(BIN)])
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: SimpleNamespace(
        grok_home=lambda: tmp_path, coordinator_worker=lambda: False,
        native_subagent=lambda *a: False, AgentInbox=Inbox,
    ))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "ensure_context_window", lambda *a: None)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a: 0)
    monkeypatch.setattr(gc, "register_host_binding", bound.append)
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda child_pid: 1)
    monkeypatch.setattr(gc.subprocess, "Popen", launch)

    assert gc.main() == 17
    assert launches == [(gc.interactive_argv("grok", [], enroll=True, tty=True), {"creationflags": 0})]
    assert launches[0][0][-1] == gc.ARMING_PROMPT
    assert bound == stopped == [target]
    assert [p.name for p in (adapter.inbox_root(tmp_path, target) / "pending").glob("*.json")] == [f"{'a' * 32}.json"]
    assert not (adapter.inbox_root(tmp_path, target) / "shown.jsonl").exists()
    assert not adapter.inbox_root(tmp_path, sibling).exists()


def test_version_query_shares_the_invoking_console(monkeypatch):
    seen = []
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "_inherit_redirected_stdio", lambda: {})
    monkeypatch.setattr(gc.subprocess, "call", lambda argv, **kw: seen.append((argv, kw)) or 0)
    assert gc.main(["--version"]) == 0
    assert seen == [(["grok", "--version"], {"creationflags": 0})]


@pytest.mark.skipif(os.name != "nt", reason="job objects are Windows-only")
def test_grok_child_dies_when_its_python_parent_is_killed(tmp_path):
    """A hidden parent binds a hidden sleeper; killing the parent must take the sleeper with it."""
    import subprocess
    import sys
    import time

    hidden = subprocess.CREATE_NO_WINDOW
    script = tmp_path / "parent.py"
    script.write_text(
        "import importlib.util, subprocess, sys, time\n"
        f"s = importlib.util.spec_from_file_location('g', {str(BIN)!r})\n"
        "g = importlib.util.module_from_spec(s); s.loader.exec_module(g)\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags=%d)\n"
        "job = g.bind_kill_on_close(c.pid)\n"
        "print(c.pid, job is not None, flush=True)\n"
        "time.sleep(60)\n" % hidden,
        encoding="utf-8",
    )
    parent = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, creationflags=hidden)
    child_pid = None
    try:
        pid_text, bound = parent.stdout.readline().split()
        child_pid = int(pid_text)
        assert bound == "True"
        parent.kill()
        parent.wait()
        deadline = time.time() + 10
        while time.time() < deadline and _pid_alive(child_pid):
            time.sleep(0.1)
        assert not _pid_alive(child_pid)
    finally:
        parent.kill()
        if child_pid and _pid_alive(child_pid):
            subprocess.run(["taskkill", "/F", "/PID", str(child_pid)], capture_output=True, creationflags=hidden)


def _pid_alive(pid: int) -> bool:
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return k32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0x102  # WAIT_TIMEOUT
    finally:
        k32.CloseHandle(ctypes.c_void_p(handle))


def _grok_home(tmp_path, windows=(256000, 500000), config="[models]\ndefault = \"grok-4.7\"\n"):
    home = tmp_path / "grokhome"
    home.mkdir()
    (home / "config.toml").write_text(config, encoding="utf-8")
    (home / "models_cache.json").write_text(
        json.dumps({"models": {"grok-4.7": {"info": {"context_windows": list(windows)}}}}), encoding="utf-8")
    return home


def test_default_launch_selects_the_500k_window(tmp_path):
    import tomllib

    home = _grok_home(tmp_path)
    assert gc.ensure_context_window(home, ["--model", "grok-4.7"], environ={}) is True
    cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert cfg["model"]["grok-4.7"]["context_window"] == 500000
    assert cfg["models"]["default"] == "grok-4.7"
    assert gc.ensure_context_window(home, ["--model", "grok-4.7"], environ={}) is False


def test_headless_and_interactive_launches_both_ensure_the_window(monkeypatch, tmp_path):
    seen = []
    mod = type("M", (), {"grok_home": staticmethod(lambda: tmp_path), "record_launch": staticmethod(lambda *a: None),
                         "coordinator_worker": staticmethod(lambda: False)})
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: mod)
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_context_window", lambda home, argv, environ=None: seen.append(list(argv)))
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
    monkeypatch.setattr(gc.subprocess, "run",
                        lambda *a, **k: type("P", (), {"stdout": "", "stderr": "", "returncode": 1})())
    gc.run_headless("hi")
    child = type("C", (), {"pid": 1, "wait": lambda self: 0})()
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: None)
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: None)
    gc.run_interactive(["--model", "grok-4.5"])
    assert len(seen) == 2 and "--model" in seen[0] and seen[1].count("--model") == 1
    assert seen[1][seen[1].index("--model") + 1] == "grok-4.5"


def test_a_window_already_in_config_wins(tmp_path):
    cfg = '[models]\ndefault = "grok-4.7"\n\n[model."grok-4.7"]\ncontext_window = 256000\n'
    home = _grok_home(tmp_path, config=cfg)
    assert gc.ensure_context_window(home, [], environ={}) is False
    assert (home / "config.toml").read_text(encoding="utf-8") == cfg


def test_env_default_skips_and_env_size_must_be_listed(tmp_path):
    home = _grok_home(tmp_path)
    before = (home / "config.toml").read_text(encoding="utf-8")
    assert gc.ensure_context_window(home, [], environ={gc.CONTEXT_WINDOW_ENV: "default"}) is False
    assert gc.ensure_context_window(home, [], environ={gc.CONTEXT_WINDOW_ENV: "1000000"}) is False
    assert gc.ensure_context_window(home, [], environ={gc.CONTEXT_WINDOW_ENV: "junk"}) is False
    assert (home / "config.toml").read_text(encoding="utf-8") == before
    assert gc.ensure_context_window(home, [], environ={gc.CONTEXT_WINDOW_ENV: "256000"}) is True


def test_a_model_without_500k_is_left_on_its_default(tmp_path):
    home = _grok_home(tmp_path, windows=(256000,))
    before = (home / "config.toml").read_text(encoding="utf-8")
    assert gc.ensure_context_window(home, [], environ={}) is False
    assert (home / "config.toml").read_text(encoding="utf-8") == before


def test_missing_cache_or_unknown_model_never_fails_the_launch(tmp_path):
    home = _grok_home(tmp_path)
    assert gc.ensure_context_window(home, ["--model", "grok-9"], environ={}) is False
    (home / "models_cache.json").unlink()
    assert gc.ensure_context_window(home, [], environ={}) is False
    assert gc.ensure_context_window(tmp_path / "nohome", [], environ={}) is False


def test_session_for_pid_matches_only_the_child():
    rows = [{"session_id": "aaa", "pid": 5}, {"session_id": "bbb", "pid": 9}]
    assert gc.session_for_pid(rows, 9)["session_id"] == "bbb"
    assert gc.session_for_pid(rows, 3) is None
    assert gc.session_for_pid({"nope": True}, 5) is None


def test_session_for_pid_keeps_the_latest_row_when_the_pid_is_shared():
    older = {"session_id": "old", "pid": 5, "opened_at": "2026-11-27T23:12:47Z"}
    newer = {"session_id": "new", "pid": 5, "opened_at": "2026-11-27T23:48:53Z"}
    assert gc.session_for_pid([older, newer], 5)["session_id"] == "new"
    assert gc.session_for_pid([newer, older], 5)["session_id"] == "new"
    assert gc.session_for_pid(
        [{"session_id": "a", "pid": 5}, {"session_id": "b", "pid": 5}], 5)["session_id"] == "b"


def _peer_home(tmp_path, monkeypatch, *, new, legacy, override=None):
    home = tmp_path / "home"
    home.mkdir()
    for flag, name in ((new, ".agent-coordinator-settings"), (legacy, ".coordinator-claude-settings")):
        if flag:
            peer = home / name / "unimatrix"
            peer.mkdir(parents=True)
            (peer / "unimatrix-peer-grok.py").write_text(f"WHERE = {name!r}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(gc, "__file__", str(tmp_path / "bin" / "grok-coordinator.py"))
    if override is None:
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    else:
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(override))
    return home


def test_peer_adapter_prefers_new_settings_home(tmp_path, monkeypatch):
    _peer_home(tmp_path, monkeypatch, new=True, legacy=True)
    assert gc.load_grok_adapter().WHERE == ".agent-coordinator-settings"


def test_peer_adapter_falls_back_to_legacy_only_when_new_is_absent(tmp_path, monkeypatch):
    _peer_home(tmp_path, monkeypatch, new=False, legacy=True)
    assert gc.load_grok_adapter().WHERE == ".coordinator-claude-settings"


def test_peer_adapter_honours_override_but_not_a_legacy_override_when_new_exists(tmp_path, monkeypatch):
    custom = tmp_path / "custom"
    (custom / "unimatrix").mkdir(parents=True)
    (custom / "unimatrix" / "unimatrix-peer-grok.py").write_text("WHERE = 'custom'\n", encoding="utf-8")
    _peer_home(tmp_path, monkeypatch, new=True, legacy=True, override=custom)
    assert gc.load_grok_adapter().WHERE == "custom"
    home = tmp_path / "home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home / ".coordinator-claude-settings"))
    assert gc.load_grok_adapter().WHERE == ".agent-coordinator-settings"


def _bar_mod(tmp_path):
    return type("M", (), {"grok_home": staticmethod(lambda: tmp_path / "home"),
                          "coordinator_worker": staticmethod(lambda: False)})


def test_interactive_posix_launch_holds_the_native_child_inbox(monkeypatch, tmp_path):
    from _unimatrix import pty_bar
    seen, held = {}, []

    def popen(command, **kwargs):
        seen["command"] = command
        return type("P", (), {"pid": 77, "wait": lambda self: 5})()

    monkeypatch.setattr(gc.os, "name", "posix")
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda *a, **k: pytest.fail("duplicate bar"))
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: _bar_mod(tmp_path))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "ensure_context_window", lambda *a, **k: None)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: held.append((pid, stop)))
    monkeypatch.setattr(gc.subprocess, "Popen", popen)

    assert gc.run_interactive([]) == 5
    assert seen["command"][0] == "grok"
    assert held[0][0] == 77 and held[0][1].is_set()


def test_windows_launch_never_calls_run_with_bar(monkeypatch, tmp_path):
    from _unimatrix import pty_bar
    child = type("C", (), {"pid": 9, "wait": lambda self: 4})()
    monkeypatch.setattr(gc, "os", type("OS", (), {"name": "nt", "__getattr__": lambda self, n: getattr(os, n)})())
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda *a, **k: pytest.fail("bar used on Windows"))
    monkeypatch.setattr(gc, "_inherit_redirected_stdio", lambda: {})
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: _bar_mod(tmp_path))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "ensure_context_window", lambda *a, **k: None)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: None)
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: 1)
    assert gc.run_interactive([]) == 4


def test_interactive_grok_uses_only_the_native_host(monkeypatch):
    from _unimatrix import conpty_bar, pty_bar
    from types import SimpleNamespace

    for bar in (conpty_bar, pty_bar):
        monkeypatch.setattr(bar, "run_with_bar", lambda *a, **k: pytest.fail("second status surface"))
    launches = []
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: 1)
    monkeypatch.setattr(gc.subprocess, "Popen",
                        lambda argv, **k: launches.append(argv) or SimpleNamespace(pid=42, wait=lambda: 5))
    assert gc._run_interactive(None, ["grok"], False) == 5
    assert launches == [["grok"]]


@pytest.mark.parametrize("text", [
    "[example-game-repo] ping\n\nFrom agent example-game-repo, not the PM.",
    "unannounced line with no peer trailer",
])
def test_inbound_mail_waits_in_pending_and_spawns_no_process(monkeypatch, tmp_path, text):
    import types
    import threading
    adapter = gc.load_grok_adapter()
    home, sid = tmp_path / "home", "0123abcd-4567-89ef-0123-456789abcdef"
    home.mkdir()
    (home / "active_sessions.json").write_text(
        json.dumps([{"session_id": sid, "pid": 4242, "cwd": str(tmp_path)}]), encoding="utf-8")
    inboxes = []

    class FakeInbox:
        def __init__(self, *a, **k):
            inboxes.append(self)

        def start(self):
            stop.set()

        def stop(self):
            pass

    stop = threading.Event()
    mod = types.SimpleNamespace(
        grok_home=lambda: home, native_subagent=lambda *a: False, mark_resumable=lambda *a: pytest.fail("live root marked resumable"),
        AgentInbox=FakeInbox)
    spawned = []
    for name in ("run", "Popen", "check_output", "call"):
        monkeypatch.setattr(subprocess, name, lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    monkeypatch.setattr(gc, "register_host_binding", lambda s: None)

    gc._hold_inbox(mod, 4242, stop)

    assert not hasattr(inboxes[0], "on_text")
    pending = adapter.inbox_root(home, sid) / "pending"
    pending.mkdir(parents=True)
    (pending / f"{'b' * 32}.json").write_text(json.dumps({"role": "agent", "text": text}), encoding="utf-8")
    assert adapter.offer_mail(home, sid, "p1") == "UNIMATRIX-AGENT-MAIL " + text.replace("\n", "\\n")
    assert not (adapter.inbox_root(home, sid) / "shown.jsonl").exists()
    assert spawned == []


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_inbound_wrapped_mail_shows_sender_and_body_only(monkeypatch, tmp_path, platform):
    import types
    import threading
    adapter = gc.load_grok_adapter()
    router_spec = importlib.util.spec_from_file_location(
        "router_for_grok_seam", Path(gc.__file__).parent / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(router_spec)
    router_spec.loader.exec_module(router)
    monkeypatch.setattr(router.sys, "platform", platform)
    home, sid = tmp_path / "home", "0123abcd-4567-89ef-0123-456789abcdef"
    home.mkdir()
    (home / "active_sessions.json").write_text(
        json.dumps([{"session_id": sid, "pid": 4242, "cwd": str(tmp_path)}]), encoding="utf-8")
    inboxes = []
    stop = threading.Event()

    class FakeInbox:
        def __init__(self, *a, **k):
            inboxes.append(self)

        def start(self):
            stop.set()

        def stop(self):
            pass

    mod = types.SimpleNamespace(
        grok_home=lambda: home, native_subagent=lambda *a: False, mark_resumable=lambda *a: None,
        AgentInbox=FakeInbox)
    monkeypatch.setattr(gc, "register_host_binding", lambda s: None)
    gc._hold_inbox(mod, 4242, stop)
    pending = adapter.inbox_root(home, sid) / "pending"
    pending.mkdir(parents=True)
    wrapped = router.wrap_inbound("example-game-repo", "n0nce one fact")
    (pending / f"{'c' * 32}.json").write_text(json.dumps({"role": "agent", "text": wrapped}), encoding="utf-8")
    shown = adapter.offer_mail(home, sid, "p1")
    assert shown == "UNIMATRIX-AGENT-MAIL [example-game-repo] n0nce one fact"


def test_grok_delivery_carries_no_turn_deadline(monkeypatch, tmp_path):
    import asyncio
    import importlib

    grok = importlib.import_module("_unimatrix.adapters.grok")

    def post(home, target, text, sender=None):
        assert (home, target, text, sender) == (tmp_path, "grok-root", "hello", None)
        return {"written": True}

    monkeypatch.setattr(grok, "worker_target", lambda *_: False)
    monkeypatch.setattr(grok, "post_agent_mail", post)
    peer = {"target": "grok-root", "cwd": str(tmp_path), "grok_home": tmp_path}
    adapter = grok.GrokAdapter()
    receipt = {"written": True}
    assert asyncio.run(adapter.deliver(peer, "hello")) == receipt
    assert asyncio.run(adapter.deliver(peer, "hello", timeout=0)) == receipt
    assert asyncio.run(adapter.deliver(peer, "hello", 0, None, None, tmp_path)) == receipt

    args = (peer["target"], peer["cwd"], "hello")
    assert asyncio.run(grok.deliver(*args, timeout=0, home=tmp_path)) == receipt
    assert asyncio.run(grok.deliver(*args, 0, None, None, tmp_path)) == receipt


def test_interactive_launch_is_held_when_admission_refuses(monkeypatch, capsys):
    spawn_admission = gc._spawn_admission()
    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(False, "HOLD %s" % key, key, peak))
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert gc._run_interactive(object(), ["grok"], False) == 1
    assert spawned == []
    assert "not admitted: HOLD grok-coordinator-session" in capsys.readouterr().err
