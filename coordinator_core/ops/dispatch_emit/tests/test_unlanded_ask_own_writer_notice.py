"""The unlanded-ask sweep announces a halt only when this box's engine wrote its marker."""

from __future__ import annotations

import json

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.ops.dispatch_emit import halted_run, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    SIZING, _now, _run, _stamp, ended, gem, mail, repo,
)

MARKER = {"status": "halted", "halted": "run_failed", "reason": "boom"}


def _foreign_run(repo, now: float, tail: str, **marker) -> str:
    run_id = f"ask-{_stamp(now - 7200, tail)}"
    rd = _run(repo, run_id, now=now, stage="halted", sizing=f"{SIZING[:-5]}-{tail}.yaml", marker=MARKER)
    body = json.loads((rd / "halted.json").read_text())
    body.pop("writer_box", None)
    body.update(marker)
    (rd / "halted.json").write_text(json.dumps(body), encoding="utf-8")
    return run_id


def _announced(repo) -> set:
    return {e["run"] for e in unlanded_ask._Repo(repo).notified.values()}


def test_a_foreign_or_missing_writer_notifies_nothing_and_an_own_writer_notifies_once(repo, gem, ended, mail) -> None:
    now = _now()
    foreign = _foreign_run(repo, now, "aaaaaa", writer_box="box-deadbeef")
    missing = _foreign_run(repo, now, "bbbbbb")
    own = _foreign_run(repo, now, "cccccc", writer_box=box_registry.ensure_identity())

    unlanded_ask.tick(repo, now)

    assert _announced(repo) == {own}
    assert len(gem) == 1 and own in gem[0] and foreign not in gem[0] and missing not in gem[0]
    sent = len(gem)
    unlanded_ask.tick(repo, now + 120)
    unlanded_ask.tick(repo, now + 240)
    assert len(gem) == sent
    assert _announced(repo) == {own}


def test_a_halt_written_under_a_former_id_of_this_box_notifies(repo, gem, ended, mail) -> None:
    now = _now()
    box_registry.ensure_identity()
    copy = box_registry._identity_copy_path()
    record = json.loads(copy.read_text(encoding="utf-8"))
    copy.write_text(json.dumps({**record, "former_ids": ["box-once"]}), encoding="utf-8")
    former = _foreign_run(repo, now, "abcabc", writer_box="box-once")
    _foreign_run(repo, now, "defdef", writer_box="box-deadbeef")
    unlanded_ask.tick(repo, now)
    assert _announced(repo) == {former}


def test_a_queued_notice_for_a_run_whose_marker_is_foreign_is_dropped_unsent(repo, gem, ended) -> None:
    now = _now()
    run_id = _foreign_run(repo, now, "dddddd", writer_box="box-deadbeef")
    own_repo = unlanded_ask._Repo(repo)
    unlanded_ask._scan(own_repo, now)
    summary = own_repo.runs[run_id]
    own_repo.notified["k"] = {
        "run": run_id, "cause": "pause", "halted": "x", "line": "L", "ses": None, "own": None, "wake": None,
        "own_at": None, "ended": now, "sub": None, "gem": None, "since": now, "call": "c", "rem": 0,
    }
    assert summary["hm"] and summary["wb"] == "box-deadbeef"
    assert unlanded_ask._notify(own_repo, now) == []
    assert own_repo.notified == {} and gem == []


def test_write_halt_marker_stamps_this_boxs_writer_and_the_sweep_notifies_it_once(repo, gem, ended) -> None:
    now = _now()
    run_id = f"ask-{_stamp(now - 7200, 'eeeeee')}"
    rd = _run(repo, run_id, now=now, stage="halted")
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=SIZING, reason="boom", marker_only=True)

    assert json.loads((rd / "halted.json").read_text())[halted_run.HALT_WRITER_FIELD] == box_registry.local_box_id()
    unlanded_ask.tick(repo, now)
    assert _announced(repo) == {run_id}
    keys = set(unlanded_ask._Repo(repo).notified)
    assert len(keys) == 1
    unlanded_ask.tick(repo, now + 120)
    assert set(unlanded_ask._Repo(repo).notified) == keys


def test_a_box_with_no_identity_notifies_no_marker(repo, gem, ended, monkeypatch: pytest.MonkeyPatch) -> None:
    now = _now()
    _foreign_run(repo, now, "ffffff", writer_box="local")
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: box_registry.LOCAL_BOX_ID)
    unlanded_ask.tick(repo, now)
    assert _announced(repo) == set() and gem == []
