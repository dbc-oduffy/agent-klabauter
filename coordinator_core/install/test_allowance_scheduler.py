"""The scheduled subscription-allowance job: its files, its setup step and its removal."""

from __future__ import annotations

import inspect
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import allowance_scheduler as als
from coordinator_core.install import install_root_scope, pruner_scheduler, uninstall_legs

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import setup as setup_mod  # noqa: E402


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A scratch home whose service manager records what it is asked."""
    asked: list[tuple[str, ...]] = []
    loaded = {"now": False}

    def launchctl(*args):
        asked.append(args)
        if args[0] == "bootstrap":
            loaded["now"] = True
        if args[0] == "bootout":
            loaded["now"] = False
        return subprocess.CompletedProcess(args, 0 if args[0] != "print" or loaded["now"] else 113, "", "")

    exe = tmp_path / "settings" / "subscriptions" / "bin" / "subscription-allowance"
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([
        "/tools & more/bin", "/u/.local/state/fnm_multishells/7_1/bin", "/u/.local/share/fnm/node-versions/v24.18.0/installation/bin",
        "/u/.nvm/versions/node/v22.1.0/bin", "/tools & more/bin"]))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(als, "_IS_WINDOWS", False)
    monkeypatch.setattr(als, "_systemd_user_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(als, "redirected_install_reason", lambda: None)
    monkeypatch.setattr(als.program, "install", lambda: exe)
    monkeypatch.setattr(pruner_scheduler, "_run_launchctl", launchctl)
    monkeypatch.setattr(pruner_scheduler, "_uid", lambda: 501)
    return tmp_path, exe, asked, monkeypatch


def test_macos_job_runs_the_program_with_this_path_and_is_not_restarted_when_unchanged(box):
    home, exe, asked, monkeypatch = box
    monkeypatch.setattr(als.sys, "platform", "darwin")
    assert als.register_allowance_job(REPO) is True
    plist = plistlib.loads((home / "Library/LaunchAgents" / f"{als.PLIST_LABEL}.plist").read_bytes())
    assert plist["ProgramArguments"] == [str(exe), "sample"]
    assert plist["EnvironmentVariables"]["PATH"] == "/tools & more/bin"
    assert plist["StartInterval"] == 1200
    assert ("bootstrap", "gui/501", str(home / "Library/LaunchAgents" / f"{als.PLIST_LABEL}.plist")) in asked
    asked.clear()
    assert als.register_allowance_job(REPO) is True
    assert [a[0] for a in asked] == ["print"]
    assert als.unregister_allowance_job() is True
    assert not list((home / "Library/LaunchAgents").iterdir())
    assert als.unregister_allowance_job() is True


def test_linux_job_is_a_timer_that_starts_at_login(box):
    home, exe, _asked, monkeypatch = box
    monkeypatch.setattr(als.sys, "platform", "linux")
    assert als.register_allowance_job(REPO) is True
    service = (home / "units" / als._SERVICE).read_text()
    assert f"ExecStart={exe} sample\n" in service
    assert 'Environment="PATH=/tools & more/bin"\n' in service
    assert "OnUnitActiveSec=20min" in (home / "units" / als._TIMER).read_text()
    assert (home / "units" / "timers.target.wants" / als._TIMER).resolve() == (home / "units" / als._TIMER).resolve()
    assert als.unregister_allowance_job() is True
    assert [p.name for p in (home / "units").rglob("*")] == ["timers.target.wants"]


def test_windows_job_starts_the_windowless_program(box):
    _home, _exe, _asked, monkeypatch = box
    seen = {}

    def schtasks(*args):
        seen["args"] = args
        if "/XML" in args:
            seen["xml"] = Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(als, "_IS_WINDOWS", True)
    monkeypatch.setattr(als, "_run_schtasks", schtasks)
    monkeypatch.setattr(als.program, "install", lambda: Path("C:/a & b/subscription-allowance-w.exe"))
    assert als.register_allowance_job(REPO) is True
    assert "a &amp; b" in seen["xml"] and "subscription-allowance-w.exe</Command>" in seen["xml"]
    assert "<Arguments>" not in seen["xml"]
    assert als.unregister_allowance_job() is True
    assert seen["args"] == ("/Delete", "/TN", als.TASK_NAME, "/F")


@pytest.mark.parametrize("why", ["switch", "redirected", "no program", "copy fails"])
def test_nothing_is_registered_when_it_must_not_or_cannot_be(box, capsys, why):
    home, _exe, asked, monkeypatch = box

    def fails():
        raise OSError("disk full")

    if why == "switch":
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    elif why == "redirected":
        monkeypatch.setattr(als, "redirected_install_reason", lambda: "elsewhere")
    else:
        monkeypatch.setattr(als.program, "install", fails if why == "copy fails" else lambda: None)
    assert als.register_allowance_job(REPO) is False
    assert "[ADVISORY]" in capsys.readouterr().out
    assert asked == [] and list(home.iterdir()) == []


def test_setup_runs_the_step_for_the_registered_clone_only(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(als, "register_allowance_job", lambda root: calls.append(root) or True)
    monkeypatch.setattr(install_root_scope, "redirected_install_reason", lambda: None)
    monkeypatch.setattr(install_root_scope, "unregistered_clone_reason", lambda root: None)
    monkeypatch.setattr(setup_mod, "_note_change", lambda *a, **k: None)
    setup_mod.install_allowance_job(tmp_path, REPO)
    assert calls == [tmp_path]
    monkeypatch.setattr(install_root_scope, "unregistered_clone_reason", lambda root: "not the registered clone")
    setup_mod.install_allowance_job(tmp_path, REPO)
    assert calls == [tmp_path]
    assert "subscription-allowance job not registered" in capsys.readouterr().out
    assert "\n        install_allowance_job(" in inspect.getsource(setup_mod.main)


def test_the_uninstaller_removes_the_job():
    legs = {leg.name: leg for leg in uninstall_legs.FULL_REMOVE_LEGS}
    assert "allowance_scheduler:unregister_allowance_job" in repr(legs["unregister-allowance-job"])
