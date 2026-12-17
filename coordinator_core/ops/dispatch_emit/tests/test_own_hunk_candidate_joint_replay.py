"""A coarse file no run recorded whole is settled when the recorded edits of the run and its peers rebuild it exactly."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_stuck_run_a4eff4_coarse_scaffold_stale_halt import (  # noqa: F401
    PATH,
    PEER,
    RUN,
    _body,
    repo,
)

pytestmark = pytest.mark.spawns_process

OWN = ("\nm_10 = 10\n", "\nm_10 = 'own'\n")
THEIRS = ("\nm_200 = 200\n", "\nm_200 = 'peer'\n")


def _journal(root, run_id, *edits):
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    rows = [
        {"path": PATH, "kind": "edit", "old": old, "new": new, "replace_all": False, "run_id": run_id, "agent_id": "a"}
        for old, new in edits
    ]
    (rdir / "own-edits.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _apply(data, *edits):
    for old, new in edits:
        assert data.count(old.encode()) == 1
        data = data.replace(old.encode(), new.encode())
    return data


@pytest.fixture
def coarse(repo, monkeypatch):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import run_hunk_claims

    monkeypatch.setattr(run_hunk_claims, "exceeds_match_bound", lambda *_a: True)
    return repo[0]


def test_recorded_edits_that_rebuild_the_file_settle_who_owns_what(coarse):
    _journal(coarse, RUN, OWN)
    _journal(coarse, PEER, THEIRS)
    res = ohc.candidate(coarse, RUN, PATH, _body(), _apply(_body(), OWN, THEIRS), declared=True)
    assert res["bytes"] == _apply(_body(), OWN)
    assert res["excluded"] == [{"lines": "all", "owner": PEER}]


def test_a_runs_own_recorded_edits_alone_are_its_whole_file(coarse):
    _journal(coarse, RUN, OWN)
    tree = _apply(_body(), OWN)
    assert ohc.candidate(coarse, RUN, PATH, _body(), tree, declared=True) == {"bytes": tree, "excluded": []}


def test_an_edit_nobody_recorded_still_refuses(coarse):
    _journal(coarse, RUN, OWN)
    _journal(coarse, PEER, THEIRS)
    tree = _apply(_body(), OWN, THEIRS, ("\ntail_5 = 5\n", "\ntail_5 = 'hand'\n"))
    assert ohc.candidate(coarse, RUN, PATH, _body(), tree, declared=True)["refused"] == ohc.COARSE


def test_a_run_with_no_recorded_edit_still_refuses(coarse):
    _journal(coarse, PEER, THEIRS)
    res = ohc.candidate(coarse, RUN, PATH, _body(), _apply(_body(), THEIRS), declared=True)
    assert res["refused"] == ohc.COARSE
