"""A minted run a live run still holds is offered no start by the session notices."""

from __future__ import annotations

import json

import pytest

from coordinator_core import warp_live
from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import (
    ask_contract, blocker_check, live_run_writes, run_token, stage_wait,
)

_SID = "sess-held"
_RUN = "ask-20261222T163609-67271c"
_HOLDER = "warp-h-20261222T162222-ee61a2"
_HELD = "held by %s, not startable yet" % _HOLDER


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    rec = ask_contract.record_dir(root, _RUN)
    rec.mkdir(parents=True)
    ask_contract.write_run_stage_at(rec, "minted", session_id=_SID)
    script = root / ask_contract.RUN_DIR_ROOT / (_RUN + ".workflow.mjs")
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("", encoding="utf-8")
    return root


def _hold(root):
    run_token.mint(root, _HOLDER, "x.mjs", marker=True, session_id="s-h", sizing_rel="state/sizings/h.yaml")
    ask_contract.record_dir(root, _HOLDER).mkdir(parents=True, exist_ok=True)
    ask_contract.write_run_stage(root, _HOLDER, "staged")
    manifest = {"rows": [{"writes": ["a.py"]}]}
    staged = root / ask_contract.RUN_DIR_ROOT / _HOLDER
    staged.mkdir(parents=True, exist_ok=True)
    (staged / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(root, _HOLDER, manifest)
    stage_wait.park(root, _RUN, [_HOLDER], ["a.py"])


@pytest.mark.parametrize("held", [True, False])
def test_the_per_turn_reminder(repo, held):
    if held:
        _hold(repo)
    notice.append_unstarted_notice(str(repo), _SID, _RUN)
    notice.advisory_text(str(repo), _SID, "turn-1")

    text = notice.advisory_text(str(repo), _SID, "turn-2")

    assert _RUN in text
    assert (_HELD in text) is held
    assert ("Start it:" in text) is not held


@pytest.mark.parametrize("held", [True, False])
def test_the_unstarted_notice_line(repo, held):
    if held:
        _hold(repo)

    text = notice._line({"run_id": _RUN, "status": "unstarted"}, str(repo))

    assert (_HELD in text) is held
    assert ("Start it:" in text) is not held


@pytest.mark.parametrize("notice_row", [
    {"status": "unstarted", "start_unproven": True, "script_path": "x.mjs"},
    {"status": "withdrawn", "spool_id": "sp", "reason": "r", "unstarted": True},
    {"status": "minted", "spool_id": "sp", "unstarted": True},
], ids=["start_unproven", "withdrawn", "drain_minted"])
def test_every_other_start_site_withholds_a_held_start(repo, notice_row):
    _hold(repo)

    text = notice._line({"run_id": _RUN, **notice_row}, str(repo))

    assert _HELD in text
    assert "Start it:" not in text


@pytest.mark.parametrize("failure", ["footprint_read", "hold_read_raises", "record_unreadable"])
def test_a_failed_hold_read_offers_no_start(repo, monkeypatch, failure):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, parked_overlap

    def boom(*args, **kwargs):
        raise OSError("unreadable")

    stage_wait.park(repo, _RUN, [_HOLDER], ["a.py"])
    if failure == "footprint_read":
        monkeypatch.setattr(co_tenant_owner, "_live_footprints", boom)
        monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict("cleared", {}))
    elif failure == "hold_read_raises":
        monkeypatch.setattr(parked_overlap, "held_by", boom)
    else:
        stage_wait._path(repo, _RUN).write_text("{", encoding="utf-8")

    text = notice._line({"run_id": _RUN, "status": "unstarted"}, str(repo))

    assert "overlap with live runs unread, not startable yet" in text
    assert "Start it:" not in text


def test_a_run_with_no_wait_record_does_no_overlap_read(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import parked_overlap

    monkeypatch.setattr(parked_overlap, "held_by", lambda *a, **k: pytest.fail("overlap read without a wait"))

    assert "Start it:" in notice._line({"run_id": _RUN, "status": "unstarted"}, str(repo))
