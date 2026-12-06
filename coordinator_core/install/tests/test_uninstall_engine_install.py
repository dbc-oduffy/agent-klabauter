"""Engine-uninstall leg: discovery and removal of the editable install per interpreter, driven
through the module's public entry points and the leg registry against fake interpreter trees."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import uninstall_engine_install as uei
from coordinator_core.install import uninstall_legs


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.delenv(uei.INTERPRETERS_ENV, raising=False)


def _fake_python(root: Path, minor: str = "3.14") -> tuple[Path, Path]:
    """A prefix with bin/python<minor> and lib/python<minor>/site-packages; returns (exe, site)."""
    bin_dir = root / "bin"
    site = root / "lib" / f"python{minor}" / "site-packages"
    bin_dir.mkdir(parents=True)
    site.mkdir(parents=True)
    exe = bin_dir / f"python{minor}"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe, site


def _seed_editable(site: Path) -> list[Path]:
    paths = [
        site / "__editable__.coordinator_core-0.1.0.pth",
        site / "__editable___coordinator_whoami_0_1_0_finder.py",
        site / "coordinator_core.egg-link",
    ]
    for p in paths:
        p.write_text("/repo\n")
    dist = site / "coordinator_core-0.1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: coordinator_core\n")
    return paths + [dist]


def test_find_reports_the_interpreter_that_holds_the_install_and_not_the_other(tmp_path):
    held_exe, held_site = _fake_python(tmp_path / "framework")
    clean_exe, clean_site = _fake_python(tmp_path / "brew")
    (clean_site / "yaml").mkdir()
    artifacts = _seed_editable(held_site)

    found = uei.find_editable_installs([str(clean_exe), str(held_exe)])

    assert [f.interpreter for f in found] == [str(held_exe)]
    assert found[0].site_dir == held_site
    assert set(found[0].artifacts) == set(artifacts)


def test_unrelated_site_packages_entries_are_not_reported(tmp_path):
    exe, site = _fake_python(tmp_path / "py")
    (site / "__editable__.other_pkg-1.0.pth").write_text("/x\n")
    (site / "coordinator_core_extras-1.0.dist-info").mkdir()
    (site / "yaml").mkdir()
    assert uei.find_editable_installs([str(exe)]) == []


def test_a_non_editable_install_with_a_real_package_dir_is_left_alone(tmp_path):
    exe, site = _fake_python(tmp_path / "py")
    (site / "coordinator_core").mkdir()
    (site / "coordinator_core-0.1.0.dist-info").mkdir()
    assert uei.find_editable_installs([str(exe)]) == []
    assert uei.holds_engine_install(str(exe)) is True


def test_discovery_spawns_nothing(tmp_path, monkeypatch):
    exe, site = _fake_python(tmp_path / "py")
    _seed_editable(site)

    def boom(*a, **k):
        raise AssertionError("discovery spawned a process")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    assert uei.find_editable_installs([str(exe)])


def test_a_site_directory_shared_by_two_interpreters_is_reported_once(tmp_path):
    exe, site = _fake_python(tmp_path / "py")
    alias = tmp_path / "py" / "bin" / "python3"
    alias.symlink_to(exe)
    _seed_editable(site)
    found = uei.find_editable_installs([str(exe), str(alias)])
    assert len(found) == 1


def test_candidates_come_from_the_env_override_deduplicated_by_realpath(tmp_path):
    exe, _ = _fake_python(tmp_path / "py")
    alias = tmp_path / "py" / "bin" / "python3"
    alias.symlink_to(exe)
    other, _ = _fake_python(tmp_path / "other")
    env = {uei.INTERPRETERS_ENV: os.pathsep.join([str(exe), str(alias), str(other)]), "PATH": "/nonexistent"}
    assert uei.candidate_interpreters(env) == [str(exe), str(other)]


def test_candidates_without_override_are_sys_executable_plus_path_pythons(tmp_path):
    exe, _ = _fake_python(tmp_path / "py")
    shim = tmp_path / "py" / "bin" / "python3"
    shim.symlink_to(exe)
    got = uei.candidate_interpreters({"PATH": str(tmp_path / "py" / "bin")})
    assert got[0] == sys.executable
    assert str(shim) in got


def test_remove_deletes_the_artifacts_from_the_holding_interpreter_only(tmp_path, capsys):
    held_exe, held_site = _fake_python(tmp_path / "framework")
    clean_exe, clean_site = _fake_python(tmp_path / "brew")
    (held_site / "yaml").mkdir()
    artifacts = _seed_editable(held_site)

    assert uei.remove_editable_installs([str(clean_exe), str(held_exe)]) is True

    assert not any(p.exists() for p in artifacts)
    assert (held_site / "yaml").is_dir()
    assert uei.find_editable_installs([str(held_exe)]) == []
    out = capsys.readouterr().out
    assert f"interpreter {held_exe}" in out and "removed" in out


def test_remove_with_nothing_found_succeeds_and_says_so(tmp_path, capsys):
    exe, _ = _fake_python(tmp_path / "py")
    assert uei.remove_editable_installs([str(exe)]) is True
    assert "no editable" in capsys.readouterr().out


def test_remove_reports_a_failed_deletion_and_returns_false(tmp_path, monkeypatch, capsys):
    exe, site = _fake_python(tmp_path / "py")
    _seed_editable(site)

    def deny(path):
        raise PermissionError("denied")

    monkeypatch.setattr(uei, "_remove", deny)
    assert uei.remove_editable_installs([str(exe)]) is False
    assert "could not remove" in capsys.readouterr().err


def test_kill_switch_deletes_nothing_and_prints_the_manual_command(tmp_path, monkeypatch, capsys):
    exe, site = _fake_python(tmp_path / "py")
    artifacts = _seed_editable(site)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")

    assert uei.remove_editable_installs([str(exe)]) is True

    assert all(p.exists() for p in artifacts)
    out = capsys.readouterr().out
    assert "cannot-reverse-safely" in out and "rm -rf" in out


def test_remove_reads_candidates_from_the_env_override(tmp_path, monkeypatch):
    exe, site = _fake_python(tmp_path / "py")
    artifacts = _seed_editable(site)
    monkeypatch.setenv(uei.INTERPRETERS_ENV, str(exe))
    assert uei.remove_editable_installs() is True
    assert not any(p.exists() for p in artifacts)


def test_resolve_engine_interpreter_picks_the_stamped_minor_that_holds_the_install(tmp_path, monkeypatch):
    from coordinator_core.install import engine_interpreter

    wrong_exe, wrong_site = _fake_python(tmp_path / "a", "3.9")
    _seed_editable(wrong_site)
    right_exe, right_site = _fake_python(tmp_path / "b", "3.14")
    _seed_editable(right_site)
    bare_exe, _ = _fake_python(tmp_path / "c", "3.14")
    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: (3, 14))

    assert uei.resolve_engine_interpreter([str(bare_exe), str(wrong_exe), str(right_exe)]) == str(right_exe)


def test_resolve_engine_interpreter_is_none_when_nothing_holds_the_engine(tmp_path, monkeypatch):
    from coordinator_core.install import engine_interpreter

    exe, _ = _fake_python(tmp_path / "py")
    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: (3, 14))
    monkeypatch.setattr(uei, "holds_engine_install", lambda interpreter: False)
    assert uei.resolve_engine_interpreter([str(exe)]) is None


def test_remove_engine_install_leg_is_registered_and_resolves_to_the_leg():
    spec = next(s for s in uninstall_legs.FULL_REMOVE_LEGS if s.name == "remove-engine-install")
    assert uninstall_legs._resolve_leg(spec) is uei.remove_editable_installs
    assert spec.modes == ("full-remove",)
