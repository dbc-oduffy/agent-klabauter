"""`held_tick` over held and owed entries opens and lists nothing on a settled pass; a changed file or a due revalidation reads and acts again."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.warm import idle_watch

HELD_ENTRIES = 12
OWED_FIRES = 12
BLOCKER = {"kind": "run_end", "ref": "ask-20261104T090000-aaaaaa"}

_AUDIT = {"on": False, "reads": []}


def _audit(event, args):
    if _AUDIT["on"] and event in ("open", "os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        _AUDIT["reads"].append(os.fsdecode(args[0]))


sys.addaudithook(_audit)


def _age(root: Path) -> None:
    aged = time.time() - 3600
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            os.utime(os.path.join(base, name), (aged, aged))
    os.utime(root, (aged, aged))


def _hold(root: Path, tag: str) -> str:
    payload = {"tool_name": "Workflow", "session_id": "sess1", "tool_use_id": tag, "tool_input": {"name": "ask", "args": {"ask": tag}}}
    return held.hold(root, payload, [BLOCKER], session_id="sess1", tool_use_id=tag)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for index in range(HELD_ENTRIES):
        _hold(root, f"tu{index}")
    spool = Path(record.spool_dir(str(root)))
    for index in range(OWED_FIRES):
        (spool / f"owed{index:03d}{drain.FIRE_RETRY_SUFFIX}").write_text(json.dumps({"next_attempt_at": 5.0}), encoding="utf-8")
    _age(root)
    idle_watch.GATE.reset_for_test()
    yield root
    idle_watch.GATE.reset_for_test()


def _pass(root: Path, kicks: list, now: float) -> dict:
    _AUDIT["reads"], _AUDIT["on"] = [], True
    try:
        busy = drain.held_tick([root], kicks.append, now=now)
    finally:
        _AUDIT["on"] = False
    return {"busy": busy, "reads": [p for p in _AUDIT["reads"] if str(root) in p]}


def _settle(root: Path, kicks: list, start: float = 1000.0) -> float:
    now = start
    for _ in range(4):
        _pass(root, kicks, now)
        now += 60.0
    return now


def test_a_settled_pass_over_held_and_due_owed_entries_reads_nothing(repo: Path) -> None:
    kicks: list = []
    now = _settle(repo, kicks)
    seen = _pass(repo, kicks, now)
    assert seen["reads"] == []
    assert seen["busy"] is True


def test_a_new_held_entry_is_read_at_the_next_tick(repo: Path) -> None:
    kicks: list = []
    now = _settle(repo, kicks)
    _hold(repo, "tu-new")
    seen = _pass(repo, kicks, now)
    assert seen["reads"] != []


def test_a_changed_owed_fire_record_is_read_at_the_next_tick(repo: Path) -> None:
    kicks: list = []
    now = _settle(repo, kicks)
    path = Path(record.spool_dir(str(repo))) / f"owed000{drain.FIRE_RETRY_SUFFIX}"
    path.write_text(json.dumps({"next_attempt_at": 5.0, "pad": "x" * 30}), encoding="utf-8")
    os.utime(path, (time.time() - 3600, time.time() - 3600))
    seen = _pass(repo, kicks, now)
    assert seen["reads"] != []


def test_a_settled_repo_is_read_again_once_the_revalidation_falls_due_and_kicks_a_due_retry_again(repo: Path) -> None:
    kicks: list = []
    now = _settle(repo, kicks)
    before = len(kicks)
    assert before >= 1
    assert _pass(repo, kicks, now + 30.0)["reads"] == []
    assert len(kicks) == before
    later = _pass(repo, kicks, now + drain.HELD_REVALIDATE_S)
    assert later["reads"] != []
    assert len(kicks) == before + 1


def test_an_owed_fire_held_by_a_quiet_window_is_read_every_tick(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drain, "_owed_waits", lambda root, sid: True)
    kicks: list = []
    now = _settle(repo, kicks)
    assert _pass(repo, kicks, now)["reads"] != []
    assert _pass(repo, kicks, now + 60.0)["reads"] != []
