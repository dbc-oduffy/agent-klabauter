"""The router's registry read opens a session file only when it changed: its scan runs every few seconds over
every session file on the box, dead ones included."""
import builtins
import importlib.util
import json
import os
import sys
import time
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
    _set_age(path, 60)
    return path


def _set_age(path, seconds) -> None:
    stamp = time.time_ns() - int(seconds * 1e9)
    os.utime(path, ns=(stamp, stamp))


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

    _set_age(_row(sessions, "s1", "m1"), 30)
    (sessions / "s2.json").unlink()
    assert {r["name"] for r in router._session_rows()} == {"n0", "m1", "n3"}
    assert len(opened) == 5


def test_a_same_length_rewrite_that_keeps_the_stamp_is_seen(pr, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pr.Router, "_minted_rows", lambda self, rows, *, record=False: rows)
    path = _row(tmp_path, "s0", "n0")
    _set_age(path, 0)
    before = path.stat()
    router = object.__new__(pr.Router)
    router.sessions_dir = tmp_path
    assert [r["name"] for r in router._session_rows()] == ["n0"]

    path.write_text(json.dumps({"sessionId": "s0", "name": "m0"}), encoding="utf-8")
    os.utime(path, ns=(before.st_mtime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (before.st_ino, before.st_mtime_ns, before.st_size)
    assert [r["name"] for r in router._session_rows()] == ["m0"]


@pytest.fixture(scope="module")
def roster():
    spec = importlib.util.spec_from_file_location("roster_rows_reread_t", BIN / "unimatrix-roster.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _leg_names(roster, path):
    return [rec["name"] for _conv, rec in roster._pending_leg_records(path.parent)]


@pytest.mark.parametrize("read", [
    lambda roster, path: [roster.read_session_json(str(path))["name"]],
    _leg_names,
], ids=["session", "leg"])
def test_the_roster_sees_a_same_length_rewrite_that_keeps_the_mtime(roster, tmp_path, read) -> None:
    path = tmp_path / "s0.json"
    row = {"conversation": "c", "mode": "pending", "name": "n0"}
    roster.write_json_atomic(str(path), row)
    before = path.stat()
    assert read(roster, path) == ["n0"]
    roster.write_json_atomic(str(path), {**row, "name": "m0"})
    os.utime(path, ns=(before.st_mtime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert read(roster, path) == ["m0"]


def test_an_atomic_replacement_of_a_settled_file_is_seen(pr, roster, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pr.Router, "_minted_rows", lambda self, rows, *, record=False: rows)
    path = _row(tmp_path, "s0", "n0")
    settled = path.stat().st_mtime_ns
    router = object.__new__(pr.Router)
    router.sessions_dir = tmp_path
    path.write_text(json.dumps({"name": "n0"}, separators=(",", ":")), encoding="utf-8")
    os.utime(path, ns=(settled, settled))
    assert [r["name"] for r in router._session_rows()] == ["n0"] == [roster.read_session_json(str(path))["name"]]
    roster.write_json_atomic(str(path), {"name": "m0"})
    os.utime(path, ns=(settled, settled))
    assert [r["name"] for r in router._session_rows()] == ["m0"] == [roster.read_session_json(str(path))["name"]]


def test_a_strict_read_still_raises_on_an_unparseable_file(pr, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pr.Router, "_minted_rows", lambda self, rows, *, record=False: rows)
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    router = object.__new__(pr.Router)
    router.sessions_dir = tmp_path
    assert router._session_rows() == []
    with pytest.raises(ValueError):
        router._session_rows(strict=True)
