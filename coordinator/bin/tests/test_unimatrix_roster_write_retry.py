"""write_json_atomic retries a transient PermissionError on os.replace; a persistent one still raises."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def roster():
    spec = importlib.util.spec_from_file_location("unimatrix_roster_wretry", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _flaky_replace(fail_times, calls):
    real = os.replace

    def replace(src, dst):
        calls.append(1)
        if len(calls) <= fail_times:
            raise PermissionError(5, "Access is denied")
        return real(src, dst)

    return replace


def test_transient_permission_error_still_yields_the_write(roster, tmp_path, monkeypatch):
    target = tmp_path / "1.json"
    target.write_text("{}")
    calls = []
    monkeypatch.setattr(roster.os, "replace", _flaky_replace(3, calls))
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    roster.write_json_atomic(str(target), {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert len(calls) == 4


def test_persistent_permission_error_raises_after_bounded_attempts(roster, tmp_path, monkeypatch):
    target = tmp_path / "1.json"
    target.write_text('{"old":1}')
    calls = []
    slept = []
    monkeypatch.setattr(roster.os, "replace", _flaky_replace(10 ** 6, calls))
    monkeypatch.setattr(roster.time, "sleep", slept.append)
    with pytest.raises(PermissionError):
        roster.write_json_atomic(str(target), {"a": 1})
    assert len(calls) == roster.REPLACE_ATTEMPTS
    assert sum(slept) < 0.5
    assert json.loads(target.read_text()) == {"old": 1}
