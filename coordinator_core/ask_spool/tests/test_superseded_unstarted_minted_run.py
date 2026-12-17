"""A spool the drain withdraws as superseded by an unstarted minted run tells its submitter the start route.

The drain holds no launcher for a run it did not mint, so it cannot start it: the withdrawn notice names the
`dispatch.minted_run` start. A launcher beside the run binds the spool to it instead; a started run keeps the plain notice.
"""

from __future__ import annotations

import json
import os

from coordinator_core.ask_spool import drain, notice, record
from coordinator_core.ask_spool.tests.test_drain import (
    SIZING,
    Engine,
    _live_refire,
    _notices,
    _spool_sizing,
    _withdrawn,
    _write_sizing,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, write_run_stage

_RUN = "ask-20261104T150000-eeeeee"


def _setup(tmp_path, stage):
    _write_sizing(tmp_path, plan=None)
    _live_refire(tmp_path, _RUN)
    write_run_stage(tmp_path, _RUN, stage)
    sid = _spool_sizing(tmp_path, "tuA")
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    return sid, counts


def _advice(tmp_path) -> str:
    return notice.advisory_text(str(tmp_path), "sess1")


def test_withdrawn_for_an_unstarted_minted_run_names_the_start_route(tmp_path):
    sid, counts = _setup(tmp_path, "minted")

    assert counts["withdrawn"] == 1 and _withdrawn(tmp_path, sid)["superseded_by"] == _RUN
    (n,) = _notices(tmp_path)
    assert n["status"] == "withdrawn" and n["run_id"] == _RUN and n["unstarted"] is True
    text = _advice(tmp_path)
    assert f"Run {_RUN} is minted, not started. Start it: " in text
    assert "dispatch.minted_run" in text
    assert json.dumps({"run_id": _RUN, "action": "start"}, separators=(",", ":")) in text


def test_withdrawn_for_a_started_run_keeps_the_plain_notice(tmp_path):
    sid, counts = _setup(tmp_path, "staged")

    assert counts["withdrawn"] == 1
    (n,) = _notices(tmp_path)
    assert "unstarted" not in n
    text = _advice(tmp_path)
    assert "was withdrawn: superseded" in text
    assert "Start it" not in text and "dispatch.minted_run" not in text


def test_a_run_that_started_since_the_notice_was_written_reads_plain(tmp_path):
    _setup(tmp_path, "minted")
    write_run_stage(tmp_path, _RUN, "staged")

    text = _advice(tmp_path)

    assert "was withdrawn: superseded" in text and "Start it" not in text


def test_a_launcher_beside_the_minted_run_binds_the_spool_to_it(tmp_path):
    _write_sizing(tmp_path, plan=None)
    _live_refire(tmp_path, _RUN)
    write_run_stage(tmp_path, _RUN, "minted")
    run_dir = tmp_path / RUN_DIR_ROOT / _RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "x.workflow.mjs").write_text("// probe\n", encoding="utf-8")
    sid = _spool_sizing(tmp_path, "tuA")

    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))

    assert counts["withdrawn"] == 0 and counts["coalesced"] == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["coalesced_into"] == _RUN


def test_an_unlaunched_minted_run_does_not_supersede_the_spool(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    _write_sizing(tmp_path, plan=None)
    _live_refire(tmp_path, _RUN)
    write_run_stage(tmp_path, _RUN, "minted")
    sid = _spool_sizing(tmp_path, "tuA")

    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))

    assert counts["withdrawn"] == 0, counts
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX)), counts


def test_owe_unlaunched_leaves_the_entry_unchanged_when_the_owed_fire_fails(tmp_path, monkeypatch):
    from coordinator_core import warp_live
    from coordinator_core.ask_spool.tests.test_drain import _spool

    sid = _spool(tmp_path)
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=lambda root, run_id: {"fire_id": "f1"})
    before = record.read_entry(path)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)

    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(drain, "_owe_fire", boom)
    header, payload = before
    assert drain._owe_unlaunched(tmp_path, sid, path, header, payload, header["run_id"], None, 1.0) is False
    assert record.read_entry(path) == before
