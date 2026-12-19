"""The router's registry read opens a session file only when it changed: its scan runs every few seconds over
every session file on the box, dead ones included."""
import builtins
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def pr():
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    spec = importlib.util.spec_from_file_location("peer_router_rows_reread_t", BIN / "unimatrix-peer-router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _row(directory, sid, name) -> Path:
    path = directory / f"{sid}.json"
    path.write_text(json.dumps({"sessionId": sid, "name": name}), encoding="utf-8")
    return path


def test_an_unchanged_session_file_is_opened_once(pr, tmp_path, monkeypatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for i in range(4):
        _row(sessions, f"s{i}", f"n{i}")
    router = object.__new__(pr.Router)
    router.sessions_dir = sessions
    monkeypatch.setattr(pr.Router, "_minted_rows", lambda self, rows, *, record=False: rows)
    opened = []
    real = builtins.open

    def counting(file, *args, **kwargs):
        if str(file).startswith(str(sessions)):
            opened.append(str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(pr, "open", counting, raising=False)
    first = router._session_rows()
    assert {r["name"] for r in first} == {"n0", "n1", "n2", "n3"} and len(opened) == 4
    first[0]["name"] = "a caller's edit"
    assert {r["name"] for r in router._session_rows()} == {"n0", "n1", "n2", "n3"}
    assert len(opened) == 4

    path = _row(sessions, "s1", "m1")
    stamp = path.stat().st_mtime_ns + 1_000_000
    os.utime(path, ns=(stamp, stamp))
    (sessions / "s2.json").unlink()
    assert {r["name"] for r in router._session_rows()} == {"n0", "m1", "n3"}
    assert len(opened) == 5


def test_a_strict_read_still_raises_on_an_unparseable_file(pr, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pr.Router, "_minted_rows", lambda self, rows, *, record=False: rows)
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    router = object.__new__(pr.Router)
    router.sessions_dir = tmp_path
    assert router._session_rows() == []
    with pytest.raises(ValueError):
        router._session_rows(strict=True)
