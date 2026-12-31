"""The stranded-wait roster is parsed once per file stat; an edited roster is read again."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import stranded_wait


@pytest.fixture(autouse=True)
def _clean_memo():
    stranded_wait._ROSTER_MEMO.clear()
    yield
    stranded_wait._ROSTER_MEMO.clear()


def _aged(path) -> None:
    aged = time.time() - 600
    os.utime(path, (aged, aged))


def test_an_unchanged_roster_is_parsed_once(tmp_path, monkeypatch):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps({"repos": ["a", "b"]}), encoding="utf-8")
    _aged(path)
    loads = []
    real = json.loads
    monkeypatch.setattr(stranded_wait.json, "loads", lambda text, *a, **k: loads.append(1) or real(text, *a, **k))
    assert stranded_wait._recorded_repos(path) == {"a", "b"}
    assert stranded_wait._recorded_repos(path) == {"a", "b"}
    assert stranded_wait._recorded_repos(path) == {"a", "b"}
    assert len(loads) == 1


def test_an_edited_roster_is_read_again(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps({"repos": ["a"]}), encoding="utf-8")
    _aged(path)
    assert stranded_wait._recorded_repos(path) == {"a"}
    path.write_text(json.dumps({"repos": ["a", "bb"]}), encoding="utf-8")
    _aged(path)
    assert stranded_wait._recorded_repos(path) == {"a", "bb"}


def test_a_roster_written_this_second_is_never_trusted_from_the_memo(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps({"repos": ["a"]}), encoding="utf-8")
    assert stranded_wait._recorded_repos(path) == {"a"}
    st = path.stat()
    path.write_text(json.dumps({"repos": ["b"]}), encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert stranded_wait._recorded_repos(path) == {"b"}


def test_a_missing_or_malformed_roster_reads_as_empty(tmp_path):
    path = tmp_path / "roster.json"
    assert stranded_wait._recorded_repos(path) == set()
    path.write_text("{", encoding="utf-8")
    assert stranded_wait._recorded_repos(path) == set()


# --- the per-repo wait sweep through idle_watch.GATE: skipped only while every wait record is started ---

from pathlib import Path  # noqa: E402

from coordinator_core.ops.dispatch_emit import stage_wait  # noqa: E402
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head  # noqa: E402
from coordinator_core.warm import idle_watch  # noqa: E402


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    idle_watch.GATE.reset_for_test()
    stranded_wait._RECORDS.clear()
    yield root
    idle_watch.GATE.reset_for_test()


def _wait_dir(root: Path) -> Path:
    directory = stage_wait._wait_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _started_record(root: Path, run_id: str) -> Path:
    path = _wait_dir(root) / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "started": True, "blockers": []}), encoding="utf-8")
    old = time.time() - 600
    os.utime(path, (old, old))
    os.utime(path.parent, (old, old))
    return path


def _sweeps(monkeypatch) -> list:
    calls: list = []
    real = stranded_wait.sweep
    monkeypatch.setattr(stranded_wait, "sweep", lambda root, now=None: calls.append(root) or real(root, now))
    monkeypatch.setattr(stranded_wait.recovery_roots, "eligible", lambda *a, **k: True)
    monkeypatch.setattr(stranded_wait, "automatic_recovery_held", lambda root: False)
    monkeypatch.setattr(stranded_wait, "_unlanded_pass", lambda repos, now: False)
    monkeypatch.setattr(stranded_wait, "_roster", lambda served, registered: served)
    return calls


def test_a_repo_whose_waits_are_all_started_is_not_swept_again_until_a_record_changes(repo, monkeypatch):
    _started_record(repo, "ask-20261123T084702-aaaaaa")
    calls = _sweeps(monkeypatch)
    for tick in range(4):
        assert stranded_wait.on_idle_tick([repo], now=1000.0 + tick) is False
    assert len(calls) == 1


def test_a_new_wait_record_is_swept_on_the_next_tick(repo, monkeypatch):
    _started_record(repo, "ask-20261123T084702-aaaaaa")
    calls = _sweeps(monkeypatch)
    stranded_wait.on_idle_tick([repo], now=1000.0)
    stranded_wait.on_idle_tick([repo], now=1001.0)
    assert len(calls) == 1
    _started_record(repo, "ask-20261123T084702-bbbbbb")
    stranded_wait.on_idle_tick([repo], now=1002.0)
    assert len(calls) == 2


def test_a_record_rewritten_in_place_is_swept_on_the_next_tick(repo, monkeypatch):
    path = _started_record(repo, "ask-20261123T084702-aaaaaa")
    calls = _sweeps(monkeypatch)
    stranded_wait.on_idle_tick([repo], now=1000.0)
    path.write_text(json.dumps({"run_id": "ask-20261123T084702-aaaaaa", "started": True, "blockers": [], "x": 1}), encoding="utf-8")
    stranded_wait.on_idle_tick([repo], now=1001.0)
    assert len(calls) == 2


def test_an_unstarted_wait_is_swept_again_only_when_its_revalidation_falls_due(repo, monkeypatch):
    path = _wait_dir(repo) / "ask-20261123T084702-cccccc.json"
    path.write_text(json.dumps({"run_id": "ask-20261123T084702-cccccc", "started": False, "blockers": []}), encoding="utf-8")
    old = time.time() - 600
    os.utime(path, (old, old))
    os.utime(path.parent, (old, old))
    calls = _sweeps(monkeypatch)
    for tick in range(3):
        stranded_wait.on_idle_tick([repo], now=1000.0 + tick)
    assert len(calls) == 1
    stranded_wait.on_idle_tick([repo], now=1000.0 + stranded_wait.REVALIDATE_S + 10)
    assert len(calls) == 2


def test_a_settled_sweep_opens_no_record_file(repo, monkeypatch):
    _started_record(repo, "ask-20261123T084702-aaaaaa")
    _sweeps(monkeypatch)
    stranded_wait.on_idle_tick([repo], now=1000.0)
    opened: list = []
    real_open = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: opened.append(str(self)) or real_open(self, *a, **k))
    stranded_wait.on_idle_tick([repo], now=1001.0)
    assert opened == []
