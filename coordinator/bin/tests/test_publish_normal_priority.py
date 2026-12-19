"""A publish round runs at the priority it was started with: `publish.main` never lowers it.

Run: python -m pytest coordinator/bin/tests/test_publish_normal_priority.py -q
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish():
    spec = importlib.util.spec_from_file_location("publish_normal_priority_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _priority() -> int:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        kernel32.GetPriorityClass.restype = ctypes.c_uint32
        return kernel32.GetPriorityClass(kernel32.GetCurrentProcess())
    return os.getpriority(os.PRIO_PROCESS, 0)


def test_the_round_body_runs_at_the_callers_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    publish = _load_publish()
    seen = []
    monkeypatch.setattr(publish, "_reap_dead_publish_temps", lambda: None)
    monkeypatch.setattr(publish, "_reap_dead_rounds", lambda: None)
    monkeypatch.setattr(publish, "_install_staging_signal_cleanup", lambda: (lambda: None))
    monkeypatch.setattr(publish, "_remove_minted_staging_dirs", lambda: None)
    monkeypatch.setattr(publish, "_close_round", lambda: None)
    monkeypatch.setattr(publish, "_main", lambda argv: seen.append(_priority()) or 0)
    # a no-op nice would hide a regression on a shell already at nice 19, so record the call too
    monkeypatch.setattr(os, "nice", lambda n: seen.append(("nice", n)), raising=False)
    before = _priority()
    assert publish.main([]) == 0
    assert seen == [before]


def test_publish_names_no_priority_lowering_call() -> None:
    source = (_BIN_DIR / "publish.py").read_text(encoding="utf-8")
    for call in ("SetPriorityClass", "os.nice(", "setpriority(", "setiopolicy_np", "BELOW_NORMAL", "low_priority=True"):
        assert call not in source, call
