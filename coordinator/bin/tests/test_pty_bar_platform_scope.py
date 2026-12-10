"""Count fallback and installed native status surfaces across launcher platforms."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import conpty_bar, pty_bar  # noqa: E402


def load(filename):
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_"), BIN_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PlatformOS:
    """Override the launcher's os.name without turning pytest's Path into a WindowsPath."""

    def __init__(self, name):
        self.name = name

    def __getattr__(self, key):
        return getattr(os, key)


class ExecReplacedProcess(Exception):
    pass


FOOTER = ["thread-name"]
NATIVE_HOSTS = ("claude", "codex", "agy", "grok")


def installed_config(host, home, platform, monkeypatch):
    installer = load("unimatrix-install.py")
    monkeypatch.setattr(installer, "os", PlatformOS(platform))
    monkeypatch.setattr(installer, "settings_home", lambda: home / "settings-home")
    config = home / ("settings.json" if host in ("agy", "claude") else "config.toml")
    if host == "codex":
        installer.seed_codex_status_line(config)
    elif host == "claude":
        command = installer._tui_status_command("claude", platform=platform)
        config.write_text(json.dumps({"statusLine": {"type": "command", "command": command}}), encoding="utf-8")
    else:
        installer.seed_host_status_line(config, host)
    return config


def has_native_status(host, config):
    if config is None or not config.exists():
        return False
    if host in ("agy", "claude"):
        line = json.loads(config.read_text(encoding="utf-8")).get("statusLine", {})
        return line.get("command", "").endswith(f" {host}")
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    if host == "codex":
        return parsed.get("tui", {}).get("status_line") == FOOTER
    line = parsed.get("ui", {}).get("status_line", {})
    if line.get("type") != "command":
        return False
    command = line.get("command", "")
    if command.endswith(".cmd"):
        return 'statusline.exe" grok' in Path(command).read_text(encoding="utf-8")
    return command.endswith(" grok")


class Surfaces(list):
    """The surfaces a launch activated, plus whether a native host's child inherited a relay-owned bar."""

    leaked_owner = False


def launch(host, platform, monkeypatch, tmp_path, *, seed=True, extra_bar=False, args=None, batch=False,
           owned=False):
    if owned:
        monkeypatch.setenv(pty_bar.OWNED_ENV, "1")
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(True, "ADMIT %s" % key, key, peak))
    mod = load(f"{host}-coordinator.py")
    platform_os = PlatformOS(platform)
    code_boundaries = mod
    if host == "codex":
        code_boundaries = mod.load_launcher()
        monkeypatch.setattr(mod, "load_launcher", lambda: code_boundaries)
    monkeypatch.setattr(code_boundaries, "os", platform_os)
    config = installed_config(host, tmp_path, platform, monkeypatch) if seed and host in NATIVE_HOSTS else None
    seen = Surfaces()
    in_relay = []
    binary_path = tmp_path / "Programs" / "muse" / "muse.cmd" if batch else (
        tmp_path / (f"{host}.exe" if platform == "nt" else host)
    )
    binary_path.parent.mkdir(parents=True, exist_ok=True)
    binary_path.touch()
    binary = str(binary_path)

    muse_hook_args = []
    if host == "muse" and not args:
        from coordinator_core.install import host_install_muse

        installed = host_install_muse.apply(home=tmp_path, env={}, catalog_root=None, dest=BIN_DIR,
                                            platform="win32" if platform == "nt" else "linux")
        hooks = json.loads(installed.config_path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        command = next(hook["command"] for group in hooks for hook in group["hooks"]
                       if hook["command"].endswith(mod.ROW_START_FLAG))
        assert mod.__file__ in command and command.endswith(mod.ROW_START_FLAG)
        muse_hook_args = [command.rsplit(maxsplit=1)[-1]]
        monkeypatch.setattr(mod, "_has_console", lambda: True)
        monkeypatch.setattr(mod, "_host_pid", lambda: 42)
        monkeypatch.setattr(mod, "_row_pidfile", lambda sid, directory: tmp_path / f"{sid}.pid")
        monkeypatch.setattr(mod, "_under_relay", lambda *a: False)

        def spawn_follower(argv, **kwargs):
            assert argv[2:] == [mod.ROW_FOLLOW_FLAG, "muse-session", "42"]
            seen.append("follower")

        monkeypatch.setattr(subprocess, "Popen", spawn_follower)

    def child(argv):
        assert argv[0] == binary
        if has_native_status(host, config):
            seen.append("native")
            if os.environ.get(pty_bar.OWNED_ENV) and not in_relay:
                seen.leaked_owner = True
        if muse_hook_args:
            with monkeypatch.context() as hook:
                hook.setattr(sys, "platform", "win32" if platform == "nt" else "linux")
                hook.setattr(sys, "stdin", io.StringIO('{"session_id":"muse-session"}'))
                assert mod.main(muse_hook_args) == 0
        return 0

    def record(kind):
        def run(command, line_for, **kwargs):
            seen.append(kind)
            with monkeypatch.context() as relay:
                relay.setenv(pty_bar.OWNED_ENV, "1")
                in_relay.append(kind)
                return child(command)
        return run

    def exec_host(path, argv):
        child(argv)
        raise ExecReplacedProcess

    monkeypatch.setattr(pty_bar, "run_with_bar", record("pty"))
    monkeypatch.setattr(conpty_bar, "run_with_bar", record("conpty"))
    monkeypatch.setattr(platform_os, "execv", exec_host)
    monkeypatch.setattr(platform_os, "execvp", exec_host)
    if host != "claude":
        monkeypatch.setattr(code_boundaries.subprocess, "call", lambda argv, **kw: child(argv))
    if host in ("agy", "vibe"):
        def run(argv, **kwargs):
            assert platform == "nt", "exec should have replaced the launcher on POSIX"
            return SimpleNamespace(returncode=child(argv))

        monkeypatch.setattr(code_boundaries.subprocess, "run", run)
    if host == "codex":
        monkeypatch.setattr(code_boundaries.shutil, "which", lambda name: binary)
        monkeypatch.setattr(code_boundaries, "ensure_engine_on_path", lambda filename: None)
        monkeypatch.setattr(code_boundaries, "interactive_terminal", lambda: False)
        monkeypatch.setattr(code_boundaries, "select_model", lambda args: (args, "test-model"))
    elif host == "agy":
        monkeypatch.setattr(mod, "agy_binary", lambda: binary)
        if extra_bar:
            def with_extra_bar(argv):
                return pty_bar.run_with_bar(argv, lambda pid: "")

            monkeypatch.setattr(mod, "exec_agy", with_extra_bar)
    elif host == "grok":
        monkeypatch.setenv("GROK_HOME", str(tmp_path))
        monkeypatch.setattr(mod, "grok_binary", lambda: binary)
        monkeypatch.setattr(mod, "_hold_inbox", lambda *a: None)
        monkeypatch.setattr(mod, "bind_kill_on_close", lambda pid: 1)
        monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: SimpleNamespace(pid=42, wait=lambda: child(argv)))
    elif host == "claude":
        monkeypatch.setattr(mod, "_load_author", lambda: SimpleNamespace(main=lambda argv: child([binary, *argv])))
    elif host == "muse":
        import functools
        env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""} if batch else {"MUSE_BIN": binary}
        main = functools.partial(mod.main, environ=env,
                                 platform="win32" if platform == "nt" else "linux")
    else:
        monkeypatch.setattr(mod, "vibe_binary", lambda: binary)
        monkeypatch.setattr(mod, "_stamp_identity", lambda: None)
        monkeypatch.setattr(mod, "start_status_follower", lambda: pytest.fail("unexpected second surface"))

    if host != "muse":
        main = mod.main
    try:
        assert main(args or []) == 0
    except ExecReplacedProcess:
        pass
    return seen


def assert_surface(seen, expected):
    assert seen == [expected], f"expected exactly one {expected} status surface, observed {seen!r}"


SURFACE_MATRIX = [
    ("claude", "posix", "native"), ("claude", "nt", "native"),
    ("codex", "posix", "native"), ("codex", "nt", "native"),
    ("agy", "posix", "native"), ("agy", "nt", "native"),
    ("grok", "posix", "native"), ("grok", "nt", "native"),
    ("muse", "posix", "pty"), ("muse", "nt", "conpty"),
    ("vibe", "posix", "pty"), ("vibe", "nt", "conpty"),
]


@pytest.mark.parametrize(("host", "platform", "expected"), SURFACE_MATRIX)
def test_default_launch_has_one_status_surface(host, platform, expected, monkeypatch, tmp_path):
    monkeypatch.delenv(pty_bar.OWNED_ENV, raising=False)
    assert_surface(launch(host, platform, monkeypatch, tmp_path), expected)


@pytest.mark.parametrize(("host", "platform", "expected"), SURFACE_MATRIX)
def test_inherited_bar_ownership_never_adds_or_removes_a_surface(host, platform, expected, monkeypatch, tmp_path):
    seen = launch(host, platform, monkeypatch, tmp_path, owned=True)
    assert_surface(seen, expected)
    assert not seen.leaked_owner, f"{host} handed its native child an inherited {pty_bar.OWNED_ENV}"


@pytest.mark.parametrize("host", NATIVE_HOSTS)
def test_a_native_host_launch_activates_no_relay_bar(host, monkeypatch, tmp_path):
    seen = launch(host, "posix", monkeypatch, tmp_path, owned=True)
    assert "pty" not in seen and "conpty" not in seen


@pytest.mark.parametrize("inherited_owner", [False, True])
def test_windows_muse_batch_launch_has_one_follower(monkeypatch, tmp_path, inherited_owner):
    monkeypatch.delenv(pty_bar.OWNED_ENV, raising=False)
    if inherited_owner:
        monkeypatch.setenv(pty_bar.OWNED_ENV, "1")
    assert_surface(launch("muse", "nt", monkeypatch, tmp_path, batch=True), "follower")


@pytest.mark.parametrize(("seed", "extra_bar"), [(False, False), (True, True)])
def test_counter_rejects_zero_or_two_surfaces(seed, extra_bar, monkeypatch, tmp_path):
    seen = launch("agy", "posix", monkeypatch, tmp_path, seed=seed, extra_bar=extra_bar)
    assert len(seen) == (2 if extra_bar else 0)
    with pytest.raises(AssertionError, match="exactly one native"):
        assert_surface(seen, "native")


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize(("host", "args"), [("muse", ["exec", "prompt"]), ("vibe", ["-p", "prompt"])])
def test_headless_launch_has_no_fallback(host, args, platform, monkeypatch, tmp_path):
    assert launch(host, platform, monkeypatch, tmp_path, args=args) == []
