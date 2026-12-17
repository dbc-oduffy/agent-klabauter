"""Edits logged as misses go back to the run whose workflow made them, read from the agent's own transcript."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, own_edit_recover, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PATH = "src/shared.py"
SESSION = "11111111-2222-3333-4444-555555555555"
RUN = "warp-2026-12-17-x-aaaaaa-20261217T052903-a4eff4"
PEER = "warp-2026-12-17-y-bbbbbb-20261217T063300-f3e1de"


def _line(kind, **block):
    return json.dumps({"message": {"content": [{"type": kind, **block}]}}) + "\n"


def _edit(call, old, new, path):
    return _line("tool_use", id=call, name="Edit", input={"file_path": str(path), "old_string": old, "new_string": new})


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    root = tmp_path / "repo"
    for run in (RUN, PEER):
        rdir = root / RECORD_DIR_ROOT / run
        rdir.mkdir(parents=True)
        (rdir / "run-stage.json").write_text(
            json.dumps({"session_id": SESSION, "submitter_session_id": SESSION}), encoding="utf-8"
        )
    folder = run_write_prints._session_workflows_dir(root, SESSION) / "wf_1"
    folder.mkdir(parents=True)

    def miss(run, agent):
        row = {"miss": "own-edit-miss", "path": PATH, "agent_id": agent, "reason": "unattributed: run ambiguous", "at": 1.0}
        with open(root / RECORD_DIR_ROOT / run / "own-edit-misses.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    def transcript(agent, prompt, *lines):
        head = json.dumps({"message": {"content": prompt}}) + "\n"
        (folder / f"agent-{agent}.jsonl").write_text(head + "".join(lines), encoding="utf-8")

    return root, miss, transcript


def _held(root, run):
    return [(e["old"], e["new"]) for e in journal.entries(root / RECORD_DIR_ROOT / run).get(PATH, [])]


def test_a_miss_logged_only_to_a_peer_goes_to_the_run_that_made_the_edit(box):
    root, miss, transcript = box
    miss(PEER, "a1")
    transcript("a1", f"run {RUN}", _edit("t1", "x = 1", "x = 2", root / PATH), _line("tool_result", tool_use_id="t1"))
    assert own_edit_recover.recover(root, RUN, [PATH]) == {RUN: 1}
    assert _held(root, RUN) == [("x = 1", "x = 2")] and _held(root, PEER) == []


def test_a_second_pass_adds_nothing(box):
    root, miss, transcript = box
    miss(RUN, "a1")
    transcript("a1", f"run {RUN}", _edit("t1", "x = 1", "x = 2", root / PATH), _line("tool_result", tool_use_id="t1"))
    own_edit_recover.recover(root, RUN, [PATH])
    assert own_edit_recover.recover(root, RUN, [PATH]) == {}
    assert len(_held(root, RUN)) == 1


def test_a_failed_edit_and_another_file_are_left_out(box):
    root, miss, transcript = box
    miss(RUN, "a1")
    transcript(
        "a1", f"run {RUN}",
        _edit("t1", "x = 1", "x = 2", root / PATH), _line("tool_result", tool_use_id="t1", is_error=True),
        _edit("t2", "y = 1", "y = 2", root / "src/other.py"), _line("tool_result", tool_use_id="t2"),
        _edit("t3", "z = 1", "z = 2", root / PATH),
    )
    assert own_edit_recover.recover(root, RUN, [PATH]) == {}


def test_an_agent_whose_workflow_names_two_runs_adds_nothing(box):
    root, miss, transcript = box
    miss(RUN, "a1")
    transcript("a1", f"{RUN} and {PEER}", _edit("t1", "x = 1", "x = 2", root / PATH), _line("tool_result", tool_use_id="t1"))
    assert own_edit_recover.recover(root, RUN, [PATH]) == {}
