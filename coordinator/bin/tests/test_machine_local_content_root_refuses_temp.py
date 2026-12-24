"""`machine-local set repos.content_root` refuses a throwaway (temp or pytest basetemp)
value when the registry dir is not itself a throwaway location."""
from __future__ import annotations

import argparse
import importlib.util
import tempfile
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_KEY = "repos.content_root"


@pytest.fixture
def ml():
    spec = importlib.util.spec_from_file_location("_machine_local_refuse_temp", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def reg(tmp_path, monkeypatch):
    d = tmp_path / "reg"
    d.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(d))
    return d


def _set(ml, key, value):
    return ml.cmd_set(
        argparse.Namespace(key=key, value=value, dry_run=False, write_global=False, concern=None)
    )


def _as_live(ml, monkeypatch, reg: Path):
    original = ml._is_throwaway_path
    monkeypatch.setattr(ml, "_is_throwaway_path", lambda p: False if p == str(reg) else original(p))


def _bytes(reg: Path):
    f = reg / "registry.local.toml"
    return f.read_bytes() if f.exists() else None


def _system_temp_value() -> str:
    return str(Path(tempfile.gettempdir()) / "leak-probe")


@pytest.mark.parametrize(
    "value",
    [
        "C:\\Users\\x\\AppData\\Local\\Temp\\pytest-of-x\\pytest-3\\t0\\clone",
        "/var/x/pytest-12/test_a0/clone",
        "C:\\t\\coordinator\\repo\\pytest\\129580-a65560\\test_f2_x0\\clone",
        "/t/coordinator/repo/pytest/129580-a65560/test_f2_x0/clone",
    ],
)
def test_pytest_shapes_are_refused_for_a_live_registry(ml, reg, monkeypatch, capsys, value):
    _as_live(ml, monkeypatch, reg)
    before = _bytes(reg)
    assert _set(ml, _KEY, value) == ml.EXIT_OPERATIONAL
    assert _KEY in capsys.readouterr().err
    assert _bytes(reg) == before


def test_system_temp_value_is_refused_for_a_live_registry(ml, reg, monkeypatch, capsys):
    _as_live(ml, monkeypatch, reg)
    before = _bytes(reg)
    assert _set(ml, _KEY, _system_temp_value()) == ml.EXIT_OPERATIONAL
    err = capsys.readouterr().err
    assert _KEY in err and "leak-probe" in err
    assert _bytes(reg) == before


def test_a_plain_repo_path_still_sets(ml, reg, monkeypatch):
    _as_live(ml, monkeypatch, reg)
    assert _set(ml, _KEY, "/srv/work/coordinator-content-repo") == 0
    assert "/srv/work/coordinator-content-repo" in _bytes(reg).decode()


def test_other_keys_under_temp_still_set(ml, reg, monkeypatch):
    _as_live(ml, monkeypatch, reg)
    assert _set(ml, "repos.other_repo", _system_temp_value()) == 0
    assert "leak-probe" in _bytes(reg).decode()


def test_a_throwaway_value_into_a_throwaway_registry_still_sets(ml, reg, tmp_path, monkeypatch):
    # A runner may put --basetemp outside TMPDIR, so tmp_path is not temp-rooted on its own.
    monkeypatch.setattr(ml.tempfile, "gettempdir", lambda: str(tmp_path))
    assert ml._is_throwaway_path(str(reg))
    assert _set(ml, _KEY, _system_temp_value()) == 0
    assert "leak-probe" in _bytes(reg).decode()


def test_a_throwaway_value_is_refused_through_cmd_set_for_a_non_throwaway_registry_dir(
    ml, tmp_path, monkeypatch, capsys
):
    live = Path(tmp_path.anchor) / "no-such-live-registry-dir"
    assert not ml._is_throwaway_path(str(live))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(live))
    assert _set(ml, _KEY, _system_temp_value()) == ml.EXIT_OPERATIONAL
    assert _KEY in capsys.readouterr().err
    assert not live.exists()
