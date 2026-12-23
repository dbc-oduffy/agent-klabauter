"""The link pass moves supervisors onto replaced code, and the relay loads the roster once per version."""
import importlib.util
import os
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_replaced", BIN / f"unimatrix-{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Roster:
    def __init__(self, sdir):
        self.sdir, self.asked = sdir, []

    def stop_request_path(self, pid):
        return self.sdir / f"stop-{pid}.json"

    def request_stop(self, pid, start, role, remote):
        self.asked.append((pid, role, remote))
        self.stop_request_path(pid).write_text("{}", encoding="utf-8")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    autolink = _load("autolink")
    rec = {"bridge": {"pid": 11, "procStart": "a"}, "inbox": {"pid": 12, "procStart": "b"}}
    monkeypatch.setattr(autolink, "record_files", lambda sdir: [("me@far", tmp_path / "rec.json")])
    monkeypatch.setattr(autolink, "read_record", lambda path: rec if Path(path).name == "rec.json" else {})
    monkeypatch.setattr(autolink, "supervisor_live", lambda roster, entry: bool(entry))
    return autolink, _Roster(tmp_path), tmp_path


def test_a_supervisor_older_than_its_code_is_asked_once(rig):
    autolink, roster, sdir = rig
    born = {11: 100.0, 12: 500.0}
    args = dict(code_since=300.0, started=born.get)
    assert autolink.stop_replaced_code_supervisors(roster, sdir, lambda m: None, 1000.0, **args) == ["me@far"]
    assert roster.asked == [(11, "bridge", "me@far")]
    assert autolink.stop_replaced_code_supervisors(roster, sdir, lambda m: None, 1000.0, **args) == []
    assert len(roster.asked) == 1


@pytest.mark.parametrize("since,born", [(300.0, 300.0), (300.0, 299.0), (300.0, None), (2000.0, 100.0), (0.0, 100.0)])
def test_no_stop_without_proof_of_older_code(rig, since, born):
    autolink, roster, sdir = rig
    assert autolink.stop_replaced_code_supervisors(
        roster, sdir, lambda m: None, 1000.0, code_since=since, started=lambda pid: born) == []
    assert roster.asked == []


def test_code_since_is_the_newest_replacement(rig, tmp_path):
    autolink = rig[0]
    assert autolink.supervisor_code_since(tmp_path / "absent") == 0.0
    for name in autolink.SUPERVISOR_CODE:
        (tmp_path / name).write_text("x", encoding="utf-8")
    future = os.stat(tmp_path / autolink.SUPERVISOR_CODE[0]).st_mtime + 50
    os.utime(tmp_path / autolink.SUPERVISOR_CODE[1], (future, future))
    assert autolink.supervisor_code_since(tmp_path) == pytest.approx(future)


def test_supervisor_code_names_shipped_files():
    assert all((BIN / name).is_file() for name in _load("autolink").SUPERVISOR_CODE)


def test_the_relay_loads_the_roster_once_per_version(monkeypatch):
    relay = _load("relay")
    first = relay.load_roster()
    assert relay.load_roster() is first
    relay._ROSTER[0] = ("older",)
    assert relay.load_roster() is not first
