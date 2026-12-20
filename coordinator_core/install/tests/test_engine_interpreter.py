"""Behavior pins for coordinator_core.install.engine_interpreter (DR-478)."""
from __future__ import annotations

import subprocess
import sys
import os

import pytest

from coordinator_core.install import engine_interpreter as ei
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess


@pytest.mark.parametrize("stamp", [None, "0.0", "matching"])
def test_package_import_uses_only_compatible_engine_site(tmp_path, stamp):
    site = ei.engine_site_dir(tmp_path)
    site.mkdir()
    if stamp is not None:
        minor = "%d.%d" % sys.version_info[:2] if stamp == "matching" else stamp
        (site / ".engine-site-stamp").write_text(minor + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-S", "-c",
         "import coordinator_core, sys; print(sys.argv[1] in sys.path)", str(site)],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)},
        capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.stdout.strip() == str(stamp == "matching")


def _stand_in(root: Path, name: str, version: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "__init__.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
    dist = root / f"{name}-{version}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8"
    )


_IDENTITY_PROBE = (
    "import importlib.metadata as m, importlib.util as u, json, sys\n"
    "if sys.argv[1] == 'addsitedir':\n"
    "    import site; site.addsitedir(sys.argv[2])\n"
    "def seen():\n"
    "    return [u.find_spec('shadowpkg').origin, m.version('shadowpkg')]\n"
    "before = seen()\n"
    "import coordinator_core\n"
    "import coordinator_core.install.engine_interpreter\n"
    "import onlysite\n"
    "print(json.dumps([before, seen(), onlysite.VERSION]))\n"
)


@pytest.mark.parametrize("how", ["pythonpath", "addsitedir"])
def test_a_package_the_path_already_has_keeps_its_copy_and_version_after_import(tmp_path: Path, how: str) -> None:
    import json

    project = tmp_path / "project"
    _stand_in(project, "shadowpkg", "1.0")
    engine = ei.engine_site_dir(tmp_path)
    _stand_in(engine, "shadowpkg", "2.0")
    _stand_in(engine, "onlysite", "3.0")
    (engine / ei._STAMP_NAME).write_text("%d.%d\n" % sys.version_info[:2], encoding="utf-8")
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}
    env.pop("PYTHONPATH", None)
    if how == "pythonpath":
        env["PYTHONPATH"] = str(project)
    result = subprocess.run(
        [sys.executable, "-S", "-c", _IDENTITY_PROBE, how, str(project)],
        cwd=Path(__file__).resolve().parents[3],
        env=env, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    before, after, only_site = json.loads(result.stdout.strip().splitlines()[-1])
    assert before == after
    assert after[1] == "1.0" and str(project) in after[0]
    assert only_site == "3.0"


def test_append_site_adds_once_and_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = ei.engine_site_dir(tmp_path)
    site.mkdir()
    (site / ei._STAMP_NAME).write_text("%d.%d\n" % sys.version_info[:2], encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))
    ei.append_site(tmp_path)
    ei.append_site(tmp_path)
    assert sys.path[-1] == str(site)
    assert sys.path.count(str(site)) == 1


def _fake_pip(calls, *, rc: int = 0, populate: bool = True):
    def run(argv, **kwargs) -> CompletedProcess[str]:
        calls.append(argv)
        if populate and "--target" in argv:
            target = argv[argv.index("--target") + 1]
            (ei.Path(target) / "yaml").mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="boom" if rc else "")

    return run


def test_site_dir_is_under_given_home_and_defaults_to_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ei.engine_site_dir(tmp_path) == tmp_path / "engine-site"
    monkeypatch.setattr(ei._settings_home, "settings_home", lambda: tmp_path)
    assert ei.engine_site_dir() == tmp_path / "engine-site"


def test_stamp_none_when_absent_and_zero_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "run", boom)
    assert ei.stamp(tmp_path) is None


def test_ensure_installs_with_one_pip_target_spawn_and_stamps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_pip(calls))
    out = ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    assert out == tmp_path / "engine-site"
    assert len(calls) == 1
    assert calls[0][:3] == [sys.executable, "-m", "pip"]
    assert calls[0][3:5] == ["install", "--target"]
    assert calls[0][6:] == ["PyYAML>=6"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["engine-site"]
    assert "--break-system-packages" not in calls[0]
    assert (out / "yaml").is_dir()
    assert ei.stamp(tmp_path) == tuple(sys.version_info[:2])


def test_ensure_is_idempotent_with_zero_spawn_when_stamp_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_pip(calls))
    ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    assert len(calls) == 1


def test_ensure_reprovisions_when_stamp_names_another_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_pip(calls))
    site = ei.engine_site_dir(tmp_path)
    site.mkdir()
    (site / "stale.so").write_text("x")
    (site / ".engine-site-stamp").write_text("2.7\n" + ei._specs_digest(["PyYAML>=6"]) + "\n")
    assert ei.stamp(tmp_path) == (2, 7)
    ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    assert len(calls) == 1
    assert not (site / "stale.so").exists()
    assert ei.stamp(tmp_path) == tuple(sys.version_info[:2])


def test_ensure_reprovisions_when_declared_specs_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_pip(calls))
    ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    ei.ensure(sys.executable, ["PyYAML>=6", "psutil"], tmp_path)
    assert len(calls) == 2


def test_ensure_failure_raises_and_leaves_no_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_pip([], rc=1, populate=False))
    with pytest.raises(RuntimeError, match="engine-site install failed"):
        ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    assert ei.stamp(tmp_path) is None


def test_ensure_failure_keeps_the_prior_engine_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = ei.engine_site_dir(tmp_path)
    (site / "yaml").mkdir(parents=True)
    (site / ".engine-site-stamp").write_text("2.7\nold\n")
    monkeypatch.setattr(subprocess, "run", _fake_pip([], rc=1, populate=False))
    with pytest.raises(RuntimeError, match="engine-site install failed"):
        ei.ensure(sys.executable, ["PyYAML>=6"], tmp_path)
    assert (site / "yaml").is_dir()
    assert ei.stamp(tmp_path) == (2, 7)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["engine-site"]


def test_ensure_probes_a_foreign_interpreter_version_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="3.9\n", stderr="")
        return _fake_pip([])(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    ei.ensure(str(tmp_path / "other-python"), ["PyYAML>=6"], tmp_path)
    assert ei.stamp(tmp_path) == (3, 9)


def _stamped(tmp_path, minor, *, with_yaml: bool = True) -> None:
    """Write an engine-site stamp for ``minor`` (and a yaml dir unless told not to)."""
    site = ei.engine_site_dir(tmp_path)
    site.mkdir(parents=True)
    (site / ".engine-site-stamp").write_text(f"{minor}\nabc\n")
    if with_yaml:
        (site / "yaml").mkdir()


def _interp(tmp_path, name) -> str:
    path = tmp_path / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("")
    return str(path)


def test_health_ok_mismatch_missing_yaml_absent_unknown_with_zero_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    py315 = _interp(tmp_path, "python3.15")
    assert ei.health(py315, tmp_path).status == "missing"
    _stamped(tmp_path, "3.15")
    got = ei.health(py315, tmp_path)
    assert (got.status, got.stamp_minor, got.interp_minor) == ("ok", (3, 15), (3, 15))
    assert got.remedy == "python3 scripts/setup.py"
    assert ei.health(_interp(tmp_path, "python3.13"), tmp_path).status == "stamp-mismatch"
    assert ei.health(_interp(tmp_path, "python.exe"), tmp_path).status == "unknown"


def test_health_yaml_absent_when_stamp_matches_but_dir_gone(tmp_path: Path) -> None:
    _stamped(tmp_path, "3.15", with_yaml=False)
    assert ei.health(_interp(tmp_path, "python3.15"), tmp_path).status == "yaml-absent"


def test_health_reads_minor_through_a_symlink_realpath(tmp_path: Path) -> None:
    real = _interp(tmp_path, "python3.15")
    link = tmp_path / "python3"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks need privilege here")
    _stamped(tmp_path, "3.13")
    got = ei.health(str(link), tmp_path)
    assert (got.status, got.interp_minor) == ("stamp-mismatch", (3, 15))
