"""`unimatrix-send.py --gem` prints a reach hint naming the invoked launcher's basename for the host, never a fixed script name.

Default path: `us.main(["--gem"])` over a stubbed gem_holder with `sys.argv[0]` set to the launcher; no router is contacted.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_reach_hint", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

LIVE = [{"name": "group-em-31", "address": "", "box": "machine-a", "evidence": "record"}]


def _gem(monkeypatch, argv0, windows):
    monkeypatch.setattr(sys, "argv", [argv0, "--gem"])
    monkeypatch.setattr(us, "_windows", lambda: windows)
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(us, "_router", lambda: (_ for _ in ()).throw(AssertionError("router contacted")))
    monkeypatch.setattr(us._core_module("gem_holder"), "resolve", lambda rows, **kw: {"state": "live", "candidates": LIVE})


@pytest.mark.parametrize("argv0,windows,expected", [
    ("/c/tools/unimatrix-send.exe", True, "unimatrix-send.exe"),
    ("/home/u/bin/unimatrix-send.py", True, "unimatrix-send.exe"),
    ("/home/u/bin/unimatrix-send.py", False, "unimatrix-send.py"),
    ("/usr/local/bin/unimatrix-send", False, "unimatrix-send"),
])
def test_reach_hint_names_the_invoked_launcher_basename(monkeypatch, capsys, argv0, windows, expected) -> None:
    _gem(monkeypatch, argv0, windows)
    assert us.main(["--gem"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == f"reach: {expected} --to group-em-31 '<message>'"


def test_foreign_argv0_falls_back_to_the_script_name(monkeypatch, capsys) -> None:
    _gem(monkeypatch, "pytest", False)
    assert us.main(["--gem"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "reach: unimatrix-send.py --to group-em-31 '<message>'"
