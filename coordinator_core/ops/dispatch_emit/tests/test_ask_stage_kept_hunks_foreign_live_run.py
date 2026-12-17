"""A kept path a second live run edited (own-edits journal) is foreign: it stages, stays untouched, and is never restored."""

from __future__ import annotations

import json
import time
from pathlib import Path

from coordinator_core.ops.dispatch_emit import live_run_index, own_edit_journal, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_kept_review_hunks import (
    HUNKS,
    KEPT_RUN,
    PLAN_REL,
    _kept_review,
    _notes,
    _plan,
    _record,
    _request,
    _stage,
)


def _live_peer_journaling(tmp_path: Path, monkeypatch, path: str, *, live: bool = True) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    if live:
        run_token.mint(tmp_path, "peer", "s.mjs", marker=True, session_id="sess-peer", sizing_rel=None)
        live_run_index.stage(tmp_path, "peer", ["docs/unrelated/elsewhere.md"], time.time())
    own_edit_journal.append(record_dir(tmp_path, "peer"), path, "write", "", "peer bytes", run_id="peer")


def test_a_path_a_live_run_journaled_stages_untouched_and_is_noted_foreign(tmp_path, monkeypatch):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _live_peer_journaling(tmp_path, monkeypatch, HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("peer edit", encoding="utf-8")
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert tuple(chunk.paths) == (HUNKS[0], HUNKS[2])
    assert (tmp_path / HUNKS[1]).read_text(encoding="utf-8") == "peer edit"
    (note,) = [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]
    assert note["kept_shared_drift"] == HUNKS[1] and note["owner_run"] == "peer"


def test_a_journal_of_a_run_that_is_not_live_does_not_excuse_the_drift(tmp_path, monkeypatch):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _live_peer_journaling(tmp_path, monkeypatch, HUNKS[1], live=False)
    (tmp_path / HUNKS[1]).write_text("drift", encoding="utf-8")
    reply = _stage(tmp_path)
    assert reply["error"].startswith("kept-hunks-drifted:")
    assert HUNKS[1] in reply["error"]


def _record_with_plan(tmp_path: Path, *, plan_in_scope: bool) -> None:
    from coordinator_core.ops.dispatch_emit import kept_work

    _plan(tmp_path)
    blobs = _record(tmp_path, KEPT_RUN)
    blobs[PLAN_REL] = kept_work.fingerprint(tmp_path, PLAN_REL)
    rdir = tmp_path / "state/warp" / KEPT_RUN
    kept_work.write(rdir, {}, None, post_checkpoint=blobs)
    if plan_in_scope:
        scope = {p: b for p, b in blobs.items()}
        (rdir / "manifest.json").write_text(json.dumps({"write_baseline": scope}), encoding="utf-8")


def _peer_edits_plan(tmp_path: Path) -> str:
    edited = (tmp_path / PLAN_REL).read_text(encoding="utf-8") + "\npeer plan edit\n"
    (tmp_path / PLAN_REL).write_text(edited, encoding="utf-8", newline="\n")
    return edited


def test_a_plan_file_a_live_run_journaled_stages_untouched_and_is_noted_foreign(tmp_path, monkeypatch):
    _record_with_plan(tmp_path, plan_in_scope=True)
    _live_peer_journaling(tmp_path, monkeypatch, PLAN_REL)
    edited = _peer_edits_plan(tmp_path)
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    assert (tmp_path / PLAN_REL).read_text(encoding="utf-8") == edited
    (note,) = [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]
    assert note["kept_shared_drift"] == PLAN_REL and note["owner_run"] == "peer"


def test_a_plan_file_outside_the_checkpoint_write_scope_stages_untouched_as_foreign(tmp_path):
    _record_with_plan(tmp_path, plan_in_scope=False)
    edited = _peer_edits_plan(tmp_path)
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    assert (tmp_path / PLAN_REL).read_text(encoding="utf-8") == edited
    (note,) = [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]
    assert note["kept_shared_drift"] == PLAN_REL and note["owner_run"] == "unclaimed"


def test_unclassified_plan_drift_inside_the_checkpoint_write_scope_still_refuses(tmp_path):
    _record_with_plan(tmp_path, plan_in_scope=True)
    _peer_edits_plan(tmp_path)
    reply = _stage(tmp_path)
    assert reply["error"].startswith("kept-hunks-drifted:")
    assert PLAN_REL in reply["error"]


def test_the_remedy_never_names_a_live_runs_path_and_still_names_an_own_one(tmp_path, monkeypatch):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _live_peer_journaling(tmp_path, monkeypatch, HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("peer edit", encoding="utf-8")
    (tmp_path / HUNKS[2]).write_text("own drift", encoding="utf-8")
    error = _stage(tmp_path)["error"]
    assert error.startswith("kept-hunks-drifted:")
    assert HUNKS[2] in error and HUNKS[1] not in error
    assert (tmp_path / HUNKS[1]).read_text(encoding="utf-8") == "peer edit"
