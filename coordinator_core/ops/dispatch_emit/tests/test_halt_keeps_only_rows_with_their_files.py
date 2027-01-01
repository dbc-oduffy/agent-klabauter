"""A reply that says DONE does not make a halted run's row kept when nobody waits on it: its declared files must be recorded."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import kept_work, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.emit import _dispatch_report_path
from coordinator_core.ops.dispatch_emit.tests import test_halt_persists_consumed_returns as _persist
from coordinator_core.ops.dispatch_emit.tests import test_halt_records_kept_work as _halts
from coordinator_core.ops.dispatch_emit.tests.test_halt_persists_consumed_returns import repo as refire_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_halt_records_kept_work import WRITERS, repo  # noqa: F401

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN_DIR = f"{RECORD_DIR_ROOT}/{_halts.RUN}"
INBAND = "DONE: only the report file is missing\nREPORT-INBAND:\nearlier PARTIAL: the report could not be written"


def _halt(repo, call, rows: list, replies: dict, unwritten: tuple = ()) -> dict:
    _halts._write(repo, f"{RUN_DIR}/manifest.json", json.dumps({"rows": rows}))
    _halts._chunks(repo, {r["id"]: r["writes"] for r in rows}, {r["id"]: f"DONE: {r['id']}\n" for r in rows})
    for path in unwritten:
        _halts._write(repo, path, "v = 0\n")
    call(repo, _halts._halted(False), replies)
    return kept_work.read(repo / RUN_DIR)["chunks"]


@WRITERS
@pytest.mark.parametrize("reply", ["DONE: C2", INBAND], ids=["plain", "in-band"])
def test_a_done_row_that_never_wrote_its_file_is_not_kept(repo, call, reply):  # noqa: F811
    _halts._write(repo, "c2.py", "v = 0\n")
    _halts._git(repo, "add", "c2.py")
    _halts._git(repo, "commit", "-q", "-m", "c2 as it was")

    chunks = _halt(
        repo, call,
        [{"id": "C1", "writes": ["a.py"], "deps": []}, {"id": "C2", "writes": ["c2.py"], "deps": []}],
        {"C1": "DONE: C1", "C2": reply},
        unwritten=("c2.py",),
    )

    assert "C2" not in chunks
    assert set(chunks["C1"]["paths"]) == {"a.py"}


@WRITERS
@pytest.mark.parametrize("reply", ["DONE: C1", INBAND], ids=["plain", "in-band"])
def test_a_kept_row_whose_change_is_lost_afterwards_no_longer_holds(repo, call, reply):  # noqa: F811
    entry = _halt(repo, call, [{"id": "C1", "writes": ["a.py"], "deps": []}], {"C1": reply})["C1"]
    record = repo / RUN_DIR

    assert kept_work.still_kept(repo, entry, [], "C1", record_dir=record)
    _halts._write(repo, "a.py", "something else\n")
    assert not kept_work.still_kept(repo, entry, [], "C1", record_dir=record)


@WRITERS
@pytest.mark.parametrize("reply", ["PARTIAL: C2 half", "BLOCKED: C2 needs b.py"], ids=["partial", "blocked"])
def test_an_unfinished_reply_of_a_row_nobody_waits_on_stays_recorded_and_unkept(repo, call, reply):  # noqa: F811
    chunks = _halt(
        repo, call,
        [{"id": "C1", "writes": ["a.py"], "deps": []}, {"id": "C2", "writes": ["c2.py"], "deps": []}],
        {"C1": "DONE: C1", "C2": reply},
    )

    assert "C2" not in chunks
    assert row_returns.read(repo / RUN_DIR)["C2"]["text"] == reply


@WRITERS
def test_an_in_band_row_that_declares_no_files_is_kept_on_its_reply(repo, call):  # noqa: F811
    chunks = _halt(
        repo, call,
        [{"id": "C1", "writes": ["a.py"], "deps": []}, {"id": "C2", "writes": [], "deps": []}],
        {"C2": INBAND},
    )

    assert chunks["C2"] == {"paths": {}, "return": row_returns.digest(INBAND)}


@WRITERS
def test_a_row_the_first_run_kept_stays_kept_through_the_second_halt(repo, call):  # noqa: F811
    prior = "ask-20261014T000000-bbbbbb"
    row_returns.write(repo / RECORD_DIR_ROOT / prior, {"C2": "DONE: figures 960449 B"})

    chunks = _halt(
        repo, call,
        [{"id": "C1", "writes": ["a.py"], "deps": []}, {"id": "C2", "writes": [], "deps": [], "kept_from": prior}],
        {"C1": "DONE: C1", "C2": "DONE: C2 kept from prior (report on disk)"},
    )

    assert chunks["C2"] == {"paths": {}, "return": row_returns.digest("DONE: figures 960449 B")}


_PLAN_ROWS = (
    "- id: C1\n  title: tC1\n  change_kind: code-edit\n  surface: some/C1.py\n  disposition: open\n"
    "  writes:\n    - some/C1.py\n"
    "- id: C2\n  title: tC2\n  change_kind: code-edit\n  surface: some/C2.py\n  disposition: open\n"
    "  writes:\n    - some/C2.py\n"
    "- id: C3\n  title: tC3\n  change_kind: code-edit\n  surface: some/C3.py\n  disposition: open\n"
    "  writes:\n    - some/C3.py\n"
    "  depends_on:\n    - chunk: C1\n      gate_kind: output-consumption-runtime\n      note: reads the file\n"
)


def _refire_after_halt(repo, reply: str, c2: str | None, waits_on: str = "C1", checkpoint: bool = False) -> dict:
    """Halt a run whose C1 and C2 answered DONE and C3 never started, refire it, return the staged rows' ``kept_from``.

    ``c2`` is C2's file at the halt: its text, or None when the row deleted it. ``checkpoint`` commits it before
    the halt as this plan's checkpoint of C2."""
    rows_text = _PLAN_ROWS.replace("- chunk: C1", f"- chunk: {waits_on}")
    plan = (repo / _persist.PLAN_REL).read_text(encoding="utf-8")
    _halts._write(repo, _persist.PLAN_REL, plan.replace(_persist._ROWS, rows_text))
    _halts._write(repo, "some/C2.py", "v = 0\n")
    _halts._git(repo, "add", "some/C2.py", _persist.PLAN_REL)
    _halts._git(repo, "commit", "-q", "-m", "C2 as it was")
    built = []
    for row in ("C1", "C2"):
        report = _dispatch_report_path(_persist.PLAN_REL, row)
        _halts._write(repo, report, f"DONE: {row}\n")
        built.append(ChunkCommit(id=row, title=row, paths=(f"some/{row}.py",), report=report))
    _halts._write(repo, "some/C1.py", "v = 1\n")
    if c2 is None:
        (repo / "some/C2.py").unlink()
    else:
        _halts._write(repo, "some/C2.py", c2)
    if checkpoint:
        _halts._git(repo, "add", "some/C2.py")
        _halts._git(repo, "commit", "-q", "-m", f"C2: tC2\n\nCheckpoint-Plan: {_persist.PLAN_REL}")
    marker = render_marker(CommitRequest(chunks=tuple(built), session_id=None, repo_root=None, plan_path=None))
    _halts._write(repo, "run.mjs", f"{marker}\n")
    rows = [
        {"id": "C1", "writes": ["some/C1.py"], "deps": []},
        {"id": "C2", "writes": ["some/C2.py"], "deps": []},
        {"id": "C3", "writes": ["some/C3.py"], "deps": [waits_on]},
    ]
    _halts._write(repo, f"{RECORD_DIR_ROOT}/{_persist.RUN}/manifest.json", json.dumps({"rows": rows}))
    _persist._halt(repo, _persist.RUN, {"C1": "DONE: C1", "C2": reply})
    return {r["id"]: r.get("kept_from") for r in _persist._refire(repo)["rows"]}


REPLIES = pytest.mark.parametrize("reply", ["DONE: C2", INBAND], ids=["plain", "in-band"])


@REPLIES
@pytest.mark.parametrize("wrote", [True, False], ids=["wrote", "wrote-nothing"])
def test_a_refire_runs_a_done_row_again_unless_its_file_is_there(refire_repo, wrote, reply):  # noqa: F811
    staged = _refire_after_halt(refire_repo, reply, "v = 1\n" if wrote else "v = 0\n")

    assert staged == {"C1": _persist.RUN, "C2": _persist.RUN if wrote else None, "C3": None}


@REPLIES
def test_a_done_row_another_row_waits_on_stays_kept_on_its_reply(refire_repo, reply):  # noqa: F811
    staged = _refire_after_halt(refire_repo, reply, "v = 0\n", waits_on="C2")

    assert staged["C2"] == _persist.RUN


@REPLIES
def test_a_refire_never_runs_a_row_again_whose_file_a_checkpoint_landed(refire_repo, reply):  # noqa: F811
    staged = _refire_after_halt(refire_repo, reply, "v = 1\n", checkpoint=True)

    assert staged == {"C1": _persist.RUN, "C3": None}


@REPLIES
def test_a_done_row_that_deleted_its_file_runs_again(refire_repo, reply):  # noqa: F811
    staged = _refire_after_halt(refire_repo, reply, None)

    assert staged == {"C1": _persist.RUN, "C2": None, "C3": None}
