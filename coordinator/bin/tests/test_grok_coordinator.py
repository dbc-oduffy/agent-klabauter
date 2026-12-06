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


def test_interactive_posix_launch_goes_through_run_with_bar(monkeypatch, tmp_path):
    from _unimatrix import pty_bar
    seen, held = {}, []

    def fake_run(command, line_for, *, env=None, on_start=None):
        seen["command"], seen["line_for"] = command, line_for
        on_start(type("P", (), {"pid": 77})())
        return 5

    monkeypatch.setattr(gc.os, "name", "posix")
    monkeypatch.setattr(pty_bar, "run_with_bar", fake_run)
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: _bar_mod(tmp_path))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "ensure_context_window", lambda *a, **k: None)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: held.append((pid, stop)))
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: pytest.fail("plain launch used"))

    assert gc.run_interactive([]) == 5
    assert seen["command"][0] == "grok"
    assert held[0][0] == 77 and held[0][1].is_set()


def test_none_from_run_with_bar_keeps_the_plain_launch(monkeypatch, tmp_path):
    from _unimatrix import pty_bar
    child = type("C", (), {"pid": 9, "wait": lambda self: 2})()
    monkeypatch.setattr(gc.os, "name", "posix")
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda *a, **k: None)
    monkeypatch.setattr(gc, "load_grok_adapter", lambda: _bar_mod(tmp_path))
    monkeypatch.setattr(gc, "grok_binary", lambda: "grok")
    monkeypatch.setattr(gc, "ensure_stop_hook", lambda home: None)
    monkeypatch.setattr(gc, "ensure_context_window", lambda *a, **k: None)
    monkeypatch.setattr(gc, "sweep_tmp_sessions", lambda *a, **k: 0)
    monkeypatch.setattr(gc, "_hold_inbox", lambda m, pid, stop: None)
    monkeypatch.setattr(gc.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(gc, "bind_kill_on_close", lambda pid: None)
    monkeypatch.setenv("COORDINATOR_STATUS_BAR_OWNED", "1")
    assert gc.run_interactive([]) == 2
    assert "COORDINATOR_STATUS_BAR_OWNED" not in os.environ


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


def test_a_missing_unimatrix_package_keeps_the_plain_launch(monkeypatch):
    monkeypatch.setitem(sys.modules, "_unimatrix", None)
    assert gc._run_with_status_bar(object(), ["grok"], False) is None


def test_the_bar_paints_the_name_the_roster_lists_not_the_registry_address(monkeypatch, tmp_path):
    from _unimatrix import pty_bar, status_bar_line as sbl
    adapter = gc.load_grok_adapter()
    home, repo = tmp_path / "grokhome", tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "sub" / "deep"
    nested.mkdir(parents=True)
    sid = "0123abcd-4567-89ef-0123-456789abcdef"
    home.mkdir()
    (home / "active_sessions.json").write_text(
        json.dumps([{"session_id": sid, "cwd": str(nested), "pid": os.getpid()}]), encoding="utf-8")
    row = {"session_id": sid, "provider": "grok", "pid": os.getpid(), "name": "loc-14", "observed_at": 1.0}
    registry = type("R", (), {"snapshot": lambda self: {sid: row}, "lookup": lambda self, s: row})()
    monkeypatch.setattr(sbl, "_registry", lambda: registry)
    monkeypatch.setattr(sbl, "_lines", {})
    monkeypatch.setattr(sbl, "_matched", {})
    monkeypatch.setattr(sbl, "_workflow_token", lambda s: None)
    monkeypatch.setattr(adapter, "grok_home", lambda: home)
    monkeypatch.setattr(adapter, "coordinator_worker", lambda: False)
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake_run(command, line_for, *, env=None, on_start=None):
        seen["line_for"] = line_for
        return 0

    monkeypatch.setattr(gc.os, "name", "posix")
    monkeypatch.setattr(pty_bar, "run_with_bar", fake_run)
    assert gc._run_with_status_bar(adapter, ["grok"], False) == 0

    roster = adapter.discover_peers(home=home)
    assert [p["target"] for p in roster] == [sid]
    line = seen["line_for"](os.getpid())
    assert roster[0]["name"] in line
    assert "loc-14" not in line, line
    assert roster[0]["name"] == "grok-repo"


def test_the_bar_name_comes_from_a_fresh_discovery_and_is_empty_for_a_worker_row(monkeypatch, tmp_path):
    from _unimatrix import pty_bar, status_bar_line as sbl
    adapter = gc.load_grok_adapter()
    home, repo = tmp_path / "grokhome", tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    home.mkdir()
    first, second = "aaaa1111-0000-0000-0000-000000000001", "bbbb2222-0000-0000-0000-000000000002"
    (home / "active_sessions.json").write_text(json.dumps(
        [{"session_id": first, "cwd": str(repo), "pid": 11}, {"session_id": second, "cwd": str(repo), "pid": 22}]),
        encoding="utf-8")
    monkeypatch.setattr(adapter._proc, "proc_start", lambda pid: str(pid))
    monkeypatch.setattr(adapter._proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(adapter, "grok_home", lambda: home)
    monkeypatch.setattr(adapter, "native_subagent", lambda *a: False)
    monkeypatch.setattr(adapter, "_worker_pid", lambda pid: pid == 22)
    seen = {}
    monkeypatch.setattr(sbl, "line_for_pid", lambda vendor, pid, render: seen.setdefault("render", render) and "")
    monkeypatch.setattr(gc.os, "name", "posix")
    monkeypatch.setattr(pty_bar, "run_with_bar", lambda command, line_for, **k: line_for(1) or 0)
    gc._run_with_status_bar(adapter, ["grok"], False)
    render = seen["render"]
    assert render(first) == "grok-repo"
    assert render(second) == ""
    monkeypatch.setattr(adapter, "_worker_pid", lambda pid: False)
    assert render(second) == "grok-repo-2"
    monkeypatch.setattr(adapter, "_worker_pid", lambda pid: pid == 11)
    assert render(second) == "grok-repo"


@pytest.mark.parametrize("text", [
    "[example-game-repo] ping\n\nFrom agent example-game-repo, not the PM.",
    "unannounced line with no peer trailer",
])
def test_inbound_mail_waits_on_the_shown_spool_and_spawns_no_process(monkeypatch, tmp_path, text):
    import types
    import threading
    adapter = gc.load_grok_adapter()
    home, sid = tmp_path / "home", "0123abcd-4567-89ef-0123-456789abcdef"
    home.mkdir()
    (home / "active_sessions.json").write_text(
        json.dumps([{"session_id": sid, "pid": 4242, "cwd": str(tmp_path)}]), encoding="utf-8")
    inboxes = []

    class FakeInbox:
        on_text = None

        def __init__(self, *a, **k):
            inboxes.append(self)

        def start(self):
            stop.set()

        def stop(self):
            pass

    stop = threading.Event()
    mod = types.SimpleNamespace(
        grok_home=lambda: home, native_subagent=lambda *a: False, mark_resumable=lambda *a: pytest.fail("live root marked resumable"),
        AgentInbox=FakeInbox, append_shown=adapter.append_shown, shown_line=adapter.shown_line)
    spawned = []
    for name in ("run", "Popen", "check_output", "call"):
        monkeypatch.setattr(subprocess, name, lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    monkeypatch.setattr(gc, "register_host_binding", lambda s: None)

    gc._hold_inbox(mod, 4242, stop)

    inboxes[0].on_text(text)
    assert adapter.take_shown(home, sid) == "UNIMATRIX-AGENT-MAIL " + text.replace("\n", "\\n")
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
        on_text = None

        def __init__(self, *a, **k):
            inboxes.append(self)

        def start(self):
            stop.set()

        def stop(self):
            pass

    mod = types.SimpleNamespace(
        grok_home=lambda: home, native_subagent=lambda *a: False, mark_resumable=lambda *a: None,
        AgentInbox=FakeInbox, append_shown=adapter.append_shown, shown_line=adapter.shown_line)
    monkeypatch.setattr(gc, "register_host_binding", lambda s: None)
    gc._hold_inbox(mod, 4242, stop)
    inboxes[0].on_text(router.wrap_inbound("example-game-repo", "n0nce one fact"))
    shown = adapter.take_shown(home, sid)
    assert shown == "UNIMATRIX-AGENT-MAIL [example-game-repo] n0nce one fact"
