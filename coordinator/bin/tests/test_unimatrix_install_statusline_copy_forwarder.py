"""The Windows statusline-copy.cmd forwarder lands in settings_home/bin on install and checks clean afterwards."""
import importlib.util
import os
import types
from pathlib import Path

_BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_install_statusline_copy", _BIN / "unimatrix-install.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)


def _windows_os():
    shim = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})
    shim.name = "nt"
    return shim


def _setup(monkeypatch, tmp_path):
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(ui, "os", _windows_os())
    return home, tmp_path / "dest"


def test_install_writes_the_cmd_forwarder_and_freshness_reports_no_entry_for_it(monkeypatch, tmp_path):
    home, dest = _setup(monkeypatch, tmp_path)
    ui.install_scripts(_BIN, dest)
    forwarder = home / "bin" / "statusline-copy.cmd"
    assert forwarder.is_file()
    assert forwarder.read_bytes().startswith(b"@rem Unimatrix statusline-copy\r\n")
    stale = ui.installed_freshness(_BIN, dest)
    assert [p for p, _ in stale if Path(p).name == "statusline-copy.cmd"] == []


def test_missing_forwarder_is_still_reported_before_install(monkeypatch, tmp_path):
    home, dest = _setup(monkeypatch, tmp_path)
    ui.install_scripts(_BIN, dest)
    (home / "bin" / "statusline-copy.cmd").unlink()
    reported = [(Path(p).name, why) for p, why in ui.installed_freshness(_BIN, dest)]
    assert ("statusline-copy.cmd", "missing") in reported
    ui.install_scripts(_BIN, dest)
    assert (home / "bin" / "statusline-copy.cmd").is_file()


def test_a_foreign_forwarder_is_left_alone_and_not_reported(monkeypatch, tmp_path):
    home, dest = _setup(monkeypatch, tmp_path)
    (home / "bin").mkdir(parents=True)
    foreign = home / "bin" / "statusline-copy.cmd"
    foreign.write_bytes(b"@echo mine\r\n")
    ui.install_scripts(_BIN, dest)
    assert foreign.read_bytes() == b"@echo mine\r\n"
    assert [p for p, _ in ui.installed_freshness(_BIN, dest) if Path(p).name == "statusline-copy.cmd"] == []
