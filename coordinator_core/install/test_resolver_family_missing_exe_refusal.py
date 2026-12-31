"""A Windows-shaped settings home lacking resolve-coordinator-clone.exe: one typed infrastructure refusal, named in census."""
from __future__ import annotations

import subprocess
import asyncio
import os
from pathlib import Path

from coordinator_core.install import resolver_family, substrate
from coordinator_core.ops import content_root_resolve as crr

_NAME = "resolve-coordinator-clone"


def _windows_home(tmp_path: Path, *, with_exe: bool) -> Path:
    home = tmp_path / "sh"
    (home / "bin").mkdir(parents=True)
    for form in (".cmd", "") + ((".exe",) if with_exe else ()):
        (home / "bin" / f"{_NAME}{form}").write_text("x")
    return home


def _run_op(monkeypatch, home: Path) -> dict:
    monkeypatch.setattr(crr, "_is_windows", lambda: True)
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory",
        lambda: (str(home), f"advisory: settings-home resolver family missing: {_NAME}.exe; remedy: r"),
    )
    return asyncio.run(crr._content_root_resolve({}, None))


def test_missing_exe_yields_one_typed_refusal_naming_the_path(tmp_path, monkeypatch):
    home = _windows_home(tmp_path, with_exe=False)
    out = _run_op(monkeypatch, home)
    refusal = out["refusal"]
    expected = str(home / "bin" / f"{_NAME}.exe")
    assert refusal["kind"] == "infrastructure_refusal"
    assert refusal["reason"] == "missing_launcher"
    assert [launcher["path"] for launcher in refusal["launchers"]] == [expected]
    assert expected in refusal["message"]
    assert "coordinator_core.install.substrate" in refusal["remedy"]
    assert refusal["remedy"] in refusal["message"]
    assert not any(k.startswith("premise") for k in out)


def test_present_exe_yields_no_refusal(tmp_path, monkeypatch):
    out = _run_op(monkeypatch, _windows_home(tmp_path, with_exe=True))
    assert "refusal" not in out


def test_posix_host_never_requires_the_exe(tmp_path, monkeypatch):
    home = _windows_home(tmp_path, with_exe=False)
    monkeypatch.setattr(crr, "_is_windows", lambda: False)
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(home), ""))
    assert "refusal" not in asyncio.run(crr._content_root_resolve({}, None))


def test_launcher_refusal_is_a_runtime_error_with_records(tmp_path):
    bin_dir = _windows_home(tmp_path, with_exe=False) / "bin"
    exc = resolver_family.launcher_refusal(bin_dir, [_NAME], is_windows=True, engine_root=None)
    assert isinstance(exc, resolver_family.ResolverLauncherMissing)
    assert isinstance(exc, RuntimeError)
    assert [m.form for m in exc.missing] == [".exe"]
    assert resolver_family.launcher_refusal(bin_dir, [_NAME], is_windows=False, engine_root=None) is None


def test_check_only_family_plan_names_the_missing_exe(tmp_path, monkeypatch, capsys):
    bin_dir = _windows_home(tmp_path, with_exe=False) / "bin"
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: True)
    substrate._print_check_only_family_plan(bin_dir, None, frozenset({f"{_NAME}.cmd"}))
    out = capsys.readouterr().out
    assert f"resolver family {_NAME}.exe: missing ({bin_dir / (_NAME + '.exe')})" in out
    assert f"resolver family {_NAME}.cmd: present" in out
    assert not list(bin_dir.glob("*.tmp"))


def test_observed_census_records_pid_birth_and_command_per_process():
    rows = resolver_family.observed_process_census({"COORDINATOR_SETTINGS_HOME": "/x/legacy-nope"})
    me = rows[0]
    assert me["label"] == "this-process" and me["pid"] == os.getpid()
    assert me["birth_time"] and me["command"] and me["image"]
    assert me["raw_home"] == "/x/legacy-nope" and me["attribution"] == "override"
    assert {r["label"] for r in rows} <= {"this-process", "client", "worker"}


def test_observed_census_reports_a_worker_from_its_own_process():
    import subprocess
    import sys

    child_env = dict(os.environ, COORDINATOR_SETTINGS_HOME="/own/worker/home")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=child_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        rows = resolver_family.observed_process_census()
        workers = [r for r in rows if r["label"] == "worker" and r["pid"] == proc.pid]
        assert len(workers) == 1
        assert workers[0]["environ_readable"] is False or workers[0]["raw_home"] == "/own/worker/home"
        assert workers[0]["command"] and workers[0]["birth_time"]
    finally:
        proc.kill()
        proc.wait()


def test_check_only_census_lines_carry_pid_and_birth():
    lines = resolver_family.child_path_census_lines({"PATH": ""})
    home = [ln for ln in lines if ln.startswith("process home this-process")]
    assert len(home) == 1 and "pid=" in home[0] and "born=" in home[0]
