"""The registry tripwire pinned to an explicit (real) registry dir catches the temp_layout
basetemp shape and system-temp paths, and the coordinator_core conftest pins the real account home."""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import conftest as core_conftest
from coordinator_core.testing.registry_sandbox import (
    LIVE_REGISTRY_FILENAME,
    ForeignRegistryWriteWarning,
    authored_registry_additions,
    fail_on_registry_write,
    live_registry_dir,
)

_REQUEST = SimpleNamespace(node=SimpleNamespace(nodeid="tests/fake.py::test_fake"))
_ORIGINAL = b"\"repos.real_thing\" = '/srv/real/path'\n"
_LEAKED_CONTENT_ROOT = (
    "C:\\Users\\x\\AppData\\Local\\Temp\\coordinator\\repo\\pytest\\129580-a65560"
    "\\test_f2_path_prepend_uses_cano0\\clone"
)


def _pinned(tmp_path: Path) -> Path:
    reg_dir = tmp_path / "real-registry"
    reg_dir.mkdir()
    (reg_dir / LIVE_REGISTRY_FILENAME).write_bytes(_ORIGINAL)
    return reg_dir


def _drive(reg_dir: Path, appended: bytes):
    gen = fail_on_registry_write(_REQUEST, reg_dir)
    next(gen)
    with (reg_dir / LIVE_REGISTRY_FILENAME).open("ab") as fh:
        fh.write(appended)
    next(gen, None)


def test_the_conftest_pin_is_the_real_account_registry_not_the_quarantined_home():
    if core_conftest._REAL_REGISTRY_DIR is None:
        pytest.skip("real settings home unresolvable on this box")
    assert core_conftest._REAL_REGISTRY_DIR == Path(core_conftest._REAL_SETTINGS_HOME) / "machine-local"
    assert core_conftest._REAL_REGISTRY_DIR != live_registry_dir()


def test_a_temp_layout_basetemp_content_root_fails(tmp_path):
    reg_dir = _pinned(tmp_path)
    line = f"\"repos.content_root\" = '{_LEAKED_CONTENT_ROOT}'\n".encode()
    with pytest.raises(pytest.fail.Exception) as excinfo:
        _drive(reg_dir, line)
    assert "repos.content_root" in str(excinfo.value)
    assert (reg_dir / LIVE_REGISTRY_FILENAME).read_bytes() == _ORIGINAL + line


def test_a_posix_pid_hex_basetemp_content_root_fails(tmp_path):
    with pytest.raises(pytest.fail.Exception):
        _drive(
            _pinned(tmp_path),
            b"\"repos.content_root\" = '/t/coordinator/repo/pytest/129580-a65560/test_x0/clone'\n",
        )


def test_a_system_temp_path_without_a_pytest_shape_fails(tmp_path):
    value = (Path(tempfile.gettempdir()) / "leak-probe").as_posix()
    with pytest.raises(pytest.fail.Exception):
        _drive(_pinned(tmp_path), f"\"repos.content_root\" = '{value}'\n".encode())


def test_a_foreign_plain_path_change_warns_and_stands(tmp_path):
    reg_dir = _pinned(tmp_path)
    foreign = b"\"repos.peer_work\" = '/srv/peer-session-repo'\n"
    with pytest.warns(ForeignRegistryWriteWarning):
        _drive(reg_dir, foreign)
    assert (reg_dir / LIVE_REGISTRY_FILENAME).read_bytes() == _ORIGINAL + foreign


def test_session_attribution_matches_the_per_test_rule():
    leaked = _ORIGINAL + f"\"repos.content_root\" = '{_LEAKED_CONTENT_ROOT}'\n".encode()
    authored, detail = authored_registry_additions(_ORIGINAL, leaked)
    assert authored and "repos.content_root" in detail
    assert authored_registry_additions(_ORIGINAL, _ORIGINAL + b"\"repos.p\" = '/srv/p'\n")[0] == []
