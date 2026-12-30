"""setup.py --check verifies each install fact against live state and fails on any miss."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import setup_check
from coordinator_core.install.setup_check import CheckItem
from coordinator_core.win_portability import no_console_creationflags

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_exit_code_nonzero_on_any_fail():
    assert setup_check.exit_code([CheckItem("a", True, ""), CheckItem("b", False, "")]) == 1
    assert setup_check.exit_code([CheckItem("a", True, "")]) == 0


def test_command_head_skips_env_prefix():
    assert setup_check.command_head('COORDINATOR_DOOR_STDIN_MODE=hook "/x/bin/hook-run" a b') == "/x/bin/hook-run"
    assert setup_check.command_head("python3 -m foo") == "python3"


def test_repo_pointers_report_each_key(tmp_path):
    reg = {"repos.a": str(tmp_path), "repos.b": str(tmp_path / "gone")}
    items = setup_check.check_repo_pointers(["repos.a", "repos.b", "repos.c"], reg.get)
    assert [i.ok for i in items] == [True, False, False]


def _write_settings(claude_dir: Path, payload: dict) -> None:
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps(payload), encoding="utf-8")


def test_statusline_pass_and_fail(tmp_path):
    assert not setup_check.check_statusline(tmp_path).ok
    _write_settings(tmp_path, {})
    assert not setup_check.check_statusline(tmp_path).ok
    script = tmp_path / "sl.py"
    script.write_text("")
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": f'FOO=1 "{script}"'}})
    assert setup_check.check_statusline(tmp_path).ok
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": str(tmp_path / "missing")}})
    assert not setup_check.check_statusline(tmp_path).ok


def test_command_head_skips_a_leading_command_substitution_assignment():
    command = 'S="$(cat "$HOME/.claude/.coordinator-plugin-root" 2>/dev/null)/bin/statusline.py"; python3 "$S" || python "$S"'
    assert setup_check.command_head(command) == "python3"


def test_statusline_passes_on_the_healthy_substitution_form(tmp_path):
    interpreter = tmp_path / "py"
    interpreter.write_text("")
    command = f'S="$(cat "$HOME/.claude/.coordinator-plugin-root" 2>/dev/null)/bin/statusline.py"; "{interpreter}" "$S"'
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": command}})
    assert setup_check.check_statusline(tmp_path).ok
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": command.replace(str(interpreter), str(tmp_path / "gone"))}})
    assert not setup_check.check_statusline(tmp_path).ok


def test_statusline_accepts_the_launcher_form_only_with_the_launcher_present(tmp_path, monkeypatch):
    command = "python ~/.claude/statusline-launch.py || python3 ~/.claude/statusline-launch.py"
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": command}})
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: "x" if name == "python3" else None)
    assert not setup_check.check_statusline(tmp_path).ok
    (tmp_path / "statusline-launch.py").write_text("")
    assert setup_check.check_statusline(tmp_path).ok
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: None)
    assert not setup_check.check_statusline(tmp_path).ok


def test_statusline_launcher_form_expands_a_tilde_claude_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: "x")
    command = "python ~/.claude/statusline-launch.py || python3 ~/.claude/statusline-launch.py"
    _write_settings(home / ".claude", {"statusLine": {"type": "command", "command": command}})
    tilde_dir = Path("~/.claude")
    assert not setup_check.check_statusline(tilde_dir).ok
    (home / ".claude" / "statusline-launch.py").write_text("")
    assert setup_check.check_statusline(tilde_dir).ok


def test_statusline_fails_on_a_pinned_plugin_cache_copy(tmp_path):
    stale = ('S="$(ls -d "$HOME"/.claude/plugins/cache/coordinator-claude/coordinator/*/bin/'
             'statusline.py | sort -V | tail -1)"; python3 "$S"')
    _write_settings(tmp_path, {"statusLine": {"type": "command", "command": stale}})
    item = setup_check.check_statusline(tmp_path)
    assert not item.ok and "live plugin" in item.detail


def _tilde_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "sh" / "bin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home / "sh" / "bin" / "statusline"


def test_statusline_resolves_a_leading_tilde_head(tmp_path, monkeypatch):
    target = _tilde_home(tmp_path, monkeypatch)
    claude = tmp_path / "claude"
    _write_settings(claude, {"statusLine": {"type": "command", "command": "~/sh/bin/statusline"}})
    assert not setup_check.check_statusline(claude).ok
    target.write_text("")
    assert setup_check.check_statusline(claude).ok


def test_statusline_resolves_an_env_var_head(tmp_path, monkeypatch):
    target = _tilde_home(tmp_path, monkeypatch)
    claude = tmp_path / "claude"
    _write_settings(claude, {"statusLine": {"type": "command", "command": "$HOME/sh/bin/statusline"}})
    assert not setup_check.check_statusline(claude).ok
    target.write_text("")
    assert setup_check.check_statusline(claude).ok


def test_guards_resolve_a_leading_tilde_hook_head(tmp_path, monkeypatch):
    target = _tilde_home(tmp_path, monkeypatch)
    root = tmp_path / "root"
    (root / "coordinator_core" / "bash_guards").mkdir(parents=True)
    (root / "coordinator_core" / "bash_guards" / "dispatch.py").write_text("")
    claude = tmp_path / "claude"
    hook = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "~/sh/bin/statusline"}]}]}}
    _write_settings(claude, hook)
    assert not setup_check.check_guards(root, claude).ok
    target.write_text("")
    assert setup_check.check_guards(root, claude).ok


def test_unresolvable_tilde_user_falls_through_to_which(monkeypatch):
    def boom(_):
        raise RuntimeError("no such user")

    monkeypatch.setattr(setup_check.os.path, "expanduser", boom)
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: "x")
    assert setup_check._resolves("~nobody/bin/x")
    monkeypatch.setattr(setup_check.shutil, "which", lambda name: None)
    assert not setup_check._resolves("~nobody/bin/x")


def test_guards_flag_unresolvable_hook_command(tmp_path):
    root = tmp_path / "root"
    (root / "coordinator_core" / "bash_guards").mkdir(parents=True)
    (root / "coordinator_core" / "bash_guards" / "dispatch.py").write_text("")
    claude = tmp_path / "claude"
    hook = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": str(tmp_path / "nope")}]}]}}
    _write_settings(claude, hook)
    assert not setup_check.check_guards(root, claude).ok
    _write_settings(claude, {})
    assert setup_check.check_guards(root, claude).ok
    assert not setup_check.check_guards(tmp_path / "empty", claude).ok


def test_heavy_admission_flags_an_unseeded_key():
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_SESSION_HEAVY_CAP
    from coordinator_core.bash_guards._heavy_admission_seed import derive_defaults

    seeded = {k: str(v) for k, v in derive_defaults(setup_check._KEY_SET_PROBE_MB).items()}
    assert setup_check.check_heavy_admission(seeded.get).ok
    partial = dict(seeded, **{KEY_SESSION_HEAVY_CAP: "0"})
    item = setup_check.check_heavy_admission(partial.get)
    assert not item.ok and KEY_SESSION_HEAVY_CAP in item.detail


def test_door_fails_when_not_installed(tmp_path):
    assert not setup_check.check_door(tmp_path).ok


def _blocked_runner(exc=None, rc=0, output=""):
    def run(argv, timeout):
        if exc is not None:
            raise exc
        return rc, output
    return run


def _bin_with(tmp_path, *names):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in names:
        (bin_dir / name).write_text("x", encoding="utf-8")
    return bin_dir


@pytest.mark.parametrize(
    "runner",
    [
        _blocked_runner(exc=OSError(0, "blocked", None, 4551)),
        _blocked_runner(rc=126, output="bash: coordinator-invoke: Permission denied"),
    ],
)
def test_forwarder_launch_fails_naming_sac_on_a_blocked_launch(tmp_path, runner):
    from coordinator_core.install.door_launch_probe import probe_launch

    _bin_with(tmp_path, "coordinator-invoke.cmd")
    item = setup_check.check_forwarder_launch(tmp_path, probe=lambda image: probe_launch(image, runner=runner))
    assert not item.ok and "Smart App Control" in item.detail


def test_forwarder_launch_passes_when_the_forwarder_launches(tmp_path):
    from coordinator_core.install.door_launch_probe import probe_launch

    _bin_with(tmp_path, "coordinator-invoke.cmd")
    item = setup_check.check_forwarder_launch(tmp_path, probe=lambda image: probe_launch(image, runner=_blocked_runner(rc=0)))
    assert item.ok and not item.warn


def test_forwarder_launch_probes_exe_before_cmd_before_bare(tmp_path):
    _bin_with(tmp_path, "coordinator-invoke", "coordinator-invoke.cmd", "coordinator-invoke.exe")
    seen = []
    setup_check.check_forwarder_launch(tmp_path, probe=lambda image: (seen.append(image.name), (True, "ok"))[1])
    assert seen == ["coordinator-invoke.exe"]


def test_forwarder_launch_warns_when_no_forwarder_exists(tmp_path):
    item = setup_check.check_forwarder_launch(tmp_path, probe=lambda image: pytest.fail("probed"))
    assert item.ok and item.warn


def test_run_checks_carries_the_launch_item(tmp_path, monkeypatch):
    ok = CheckItem("x", True, "")
    monkeypatch.setattr(setup_check, "check_forwarders", lambda *a: ok)
    monkeypatch.setattr(setup_check, "check_door", lambda *a: ok)
    monkeypatch.setattr(setup_check, "check_guards", lambda *a: ok)
    monkeypatch.setattr(setup_check, "check_heavy_admission", lambda *a: ok)
    monkeypatch.setattr(setup_check, "check_statusline", lambda *a: ok)
    monkeypatch.setattr(setup_check, "check_execution_policy", lambda: [])
    monkeypatch.setattr(setup_check, "check_python3", lambda: ok)
    _bin_with(tmp_path, "coordinator-invoke.exe")
    blocked = lambda image: (False, "Smart App Control blocked it")
    items = setup_check.run_checks(tmp_path, tmp_path, tmp_path, [], lambda k: None, launch_probe=blocked)
    launch = [i for i in items if i.name == "forwarder-launch"]
    assert len(launch) == 1 and not launch[0].ok and "Smart App Control" in launch[0].detail
    assert setup_check.exit_code(items) == 1


@pytest.fixture
def native_release(tmp_path, monkeypatch):
    """An engine root whose routes.txt names a program, and the settings home that may hold it."""
    from coordinator_core.install import native_engine

    monkeypatch.delenv("COORDINATOR_NATIVE", raising=False)
    monkeypatch.setattr(native_engine, "target", lambda: "linux-x64")
    sha = hashlib.sha256(b"program").hexdigest()
    carried = tmp_path / "root" / "coordinator_core" / "native" / "linux-x64"
    carried.mkdir(parents=True)
    (carried / "routes.txt").write_text(f"sha256 {sha}\nsource abc\nserve\n", encoding="utf-8")
    home = tmp_path / "settings"
    kept = home / "native" / sha
    kept.mkdir(parents=True)
    return tmp_path / "root", home, kept / "engine"


def test_native_engine_fails_when_the_program_is_missing_or_damaged(native_release):
    root, home, program = native_release
    missing = setup_check.check_native_engine(root, home)
    assert not missing.ok and "not installed" in missing.detail and "--native-programs" in missing.detail
    program.write_bytes(b"damaged")
    assert not setup_check.check_native_engine(root, home).ok
    program.write_bytes(b"program")
    assert setup_check.check_native_engine(root, home).line() == "PASS [native-engine] installed, on"


def test_native_engine_switched_off_warns(native_release):
    root, home, program = native_release
    program.write_bytes(b"program")
    (home / "native" / "DISABLED").touch()
    item = setup_check.check_native_engine(root, home)
    assert item.ok and item.warn


def test_native_engine_passes_where_the_release_has_none(native_release, monkeypatch, tmp_path):
    from coordinator_core.install import native_engine

    root, home, _ = native_release
    assert setup_check.check_native_engine(tmp_path, home).ok
    monkeypatch.setattr(native_engine, "target", lambda: None)
    assert setup_check.check_native_engine(root, home).ok


def test_native_engine_fails_on_unreadable_routes(native_release):
    root, home, _ = native_release
    (root / "coordinator_core" / "native" / "linux-x64" / "routes.txt").write_text("source abc\n", encoding="utf-8")
    assert not setup_check.check_native_engine(root, home).ok


def test_run_checks_carries_the_native_engine_item(native_release):
    root, home, _ = native_release
    items = setup_check.run_checks(root, home, home, [], lambda k: None, launch_probe=lambda image: (True, ""))
    assert [i.ok for i in items if i.name == "native-engine"] == [False]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_setup_check_cli_fails_on_a_bare_settings_home(tmp_path):
    engine_root = tmp_path / "engine"
    (engine_root / "coordinator_core").mkdir(parents=True)
    (engine_root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    env = {
        "PATH": __import__("os").environ["PATH"],
        "HOME": str(tmp_path),
        "CLAUDE_HOME": str(tmp_path / "home"),
        "MACHINE_LOCAL_REGISTRY_DIR": str(tmp_path / "reg"),
    }
    proc = subprocess.run(
        ["python3", str(REPO_ROOT / "scripts" / "setup.py"), "--check", "--agent-klabauter-live-root", str(engine_root)],
        capture_output=True, text=True, env=env, timeout=120, check=False, **no_console_creationflags(),
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "FAIL [door]" in proc.stdout
    assert "FAIL [statusline]" in proc.stdout


def test_statusline_resolves_an_extensionless_head_through_pathext_on_windows(tmp_path, monkeypatch):
    target = _tilde_home(tmp_path, monkeypatch)
    claude = tmp_path / "claude"
    _write_settings(claude, {"statusLine": {"type": "command", "command": "~/sh/bin/statusline"}})
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(setup_check, "_is_windows", lambda: True)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    assert not setup_check.check_statusline(claude).ok
    exe = target.with_name("statusline.exe")
    exe.write_text("")
    assert not target.exists()
    assert setup_check.check_statusline(claude).ok


def test_statusline_does_not_try_pathext_off_windows(tmp_path, monkeypatch):
    target = _tilde_home(tmp_path, monkeypatch)
    claude = tmp_path / "claude"
    _write_settings(claude, {"statusLine": {"type": "command", "command": "~/sh/bin/statusline"}})
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(setup_check, "_is_windows", lambda: False)
    exe = target.with_name("statusline.exe")
    exe.write_text("")
    assert not setup_check.check_statusline(claude).ok
    target.write_text("")
    assert setup_check.check_statusline(claude).ok
