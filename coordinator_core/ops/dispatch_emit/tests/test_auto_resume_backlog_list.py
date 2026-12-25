"""Runs that halted before a box switched automatic resume on: one list per owner, none of them started."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import auto_resume_gate, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import PLAN, _run, _stamp, ended, gem, live, mail, repo  # noqa: F401

pytestmark = pytest.mark.auto_resume_live


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _halted(root, n: int, now: float, *, session: str, ago: float) -> str:
    """A made-up halted run of its own sizing that stopped `ago` seconds before `now`."""
    sizing = f"state/sizings/2026-12/2026-12-25-made-up-{n}.yaml"
    (root / sizing).parent.mkdir(parents=True, exist_ok=True)
    (root / sizing).write_text(f'status: routed\nplan: "{PLAN}"\n', encoding="utf-8")
    run = f"ask-{_stamp(now - ago - 60, f'{n:06x}')}"
    marker = {"status": "halted", "halted": "ledger-check", "reason": "boom", "halted_at": _iso(now - ago)}
    _run(root, run, now=now, stage="halted", marker=marker, session=session, sizing=sizing)
    return run


@pytest.fixture
def switched_on(tmp_path, monkeypatch):
    """The box switched automatic resume on 700 seconds ago; every made-up run counts as recent enough to list."""
    now = time.time()
    path = (tmp_path / "settings").joinpath(*auto_resume_gate.SINCE_PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"since": _iso(now - 700)}), encoding="utf-8")
    monkeypatch.setattr(auto_resume_gate, "LISTED_SINCE", now - 86400)
    return now


def test_each_owner_gets_one_list_and_nothing_from_before_starts(repo, mail, switched_on) -> None:
    now = switched_on
    mine = [_halted(repo, n, now, session="sess-1", ago=3600 + n) for n in range(3)]
    theirs = _halted(repo, 7, now, session="sess-2", ago=7200)
    ancient = _halted(repo, 8, now, session="sess-1", ago=90000)
    for step in range(4):
        unlanded_ask.tick(repo, now + step * 2000)
    first, second = ([text for to, text in mail if to == who] for who in ("sess-1", "sess-2"))
    assert len(first) == 1 and len(second) == 1
    assert all(run in first[0] for run in mine) and theirs not in first[0] and ancient not in first[0]
    assert theirs in second[0] and PLAN in second[0] and str(repo) in second[0] and "engine_ask.submit" in second[0]
    assert spool.list_pending(str(repo)) == []


def test_the_owners_that_are_gone_make_one_list_for_the_group_em(repo, mail, ended, gem, switched_on) -> None:
    now = switched_on
    runs = [_halted(repo, n, now, session=f"gone-{n}", ago=3600 + n) for n in range(4)]
    for step in range(3):
        unlanded_ask.tick(repo, now + step * 2000)
    assert mail == [] and len(gem) == 1 and all(run in str(gem[0]) for run in runs)


def test_a_restart_does_not_send_the_list_again(repo, mail, switched_on) -> None:
    now = switched_on
    _halted(repo, 1, now, session="sess-1", ago=3600)
    unlanded_ask.tick(repo, now)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 4000)
    assert len(mail) == 1


def test_a_run_that_halts_after_the_switch_on_resumes_and_is_not_listed(repo, mail, switched_on) -> None:
    now = switched_on
    run = _halted(repo, 1, now, session="sess-1", ago=300)
    unlanded_ask.tick(repo, now)
    assert len(spool.list_pending(str(repo))) == 1
    assert not [text for _, text in mail if "before this box began" in text and run in text]
