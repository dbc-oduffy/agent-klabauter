"""A sessions-file sharing violation (winerror 32/33) is retried by read_session_json, not surfaced."""
import builtins
import importlib.util
import json
import os
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]


def _load(filename: str, modname: str):
    spec = importlib.util.spec_from_file_location(modname, _BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _locked(winerror: int) -> PermissionError:
    err = PermissionError(13, "sharing violation")
    err.winerror = winerror
    return err


def _fail_open(monkeypatch: pytest.MonkeyPatch, target: Path, errors: list) -> list:
    """Make builtins.open raise each of `errors` in turn for `target`, then behave normally."""
    real_open, calls = builtins.open, []

    def fake(file, *a, **kw):
        if os.fspath(file) == os.fspath(target):
            calls.append(file)
            if len(calls) <= len(errors):
                raise errors[len(calls) - 1]
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", fake)
    return calls


@pytest.fixture
def roster(monkeypatch: pytest.MonkeyPatch):
    mod = _load("unimatrix-roster.py", "unimatrix_roster_retry_t")
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return mod


@pytest.fixture
def send(roster, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load("unimatrix-send.py", "unimatrix_send_retry_t")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(tmp_path))
    monkeypatch.setattr(mod, "_sibling", lambda f, m: roster)
    return mod


@pytest.mark.parametrize("winerror", [32, 33])
def test_sharing_violation_is_retried_and_row_returned(roster, send, monkeypatch, tmp_path, winerror):
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"name": "live", "pid": os.getpid()}))
    calls = _fail_open(monkeypatch, path, [_locked(winerror), _locked(winerror)])
    assert roster.read_session_json(str(path))["name"] == "live"
    assert len(calls) == 3
    roster._SESSION_JSON.clear()
    calls.clear()
    _fail_open(monkeypatch, path, [_locked(winerror), _locked(winerror)])
    assert [e["name"] for e in send._session_entries()] == ["live"]


def test_exhaustion_raises_from_reader_and_entries_skips_with_stderr(roster, send, monkeypatch, tmp_path, capsys):
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"name": "live", "pid": os.getpid()}))
    calls = _fail_open(monkeypatch, path, [_locked(32)] * 50)
    with pytest.raises(PermissionError):
        roster.read_session_json(str(path))
    assert len(calls) == roster._SHARING_RETRY_ATTEMPTS
    capsys.readouterr()
    assert send._session_entries() == []
    assert str(path) in capsys.readouterr().err


def test_non_sharing_oserror_is_not_retried(roster, monkeypatch, tmp_path):
    path = tmp_path / "a.json"
    path.write_text("{}")
    denied = PermissionError(13, "denied")
    calls = _fail_open(monkeypatch, path, [denied] * 50)
    with pytest.raises(PermissionError):
        roster.read_session_json(str(path))
    assert len(calls) == 1


def test_roster_session_entries_retries(roster, monkeypatch, tmp_path):
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"name": "live", "pid": 1}))
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(tmp_path))
    _fail_open(monkeypatch, path, [_locked(32)])
    assert [d["name"] for d in roster.session_entries()] == ["live"]
