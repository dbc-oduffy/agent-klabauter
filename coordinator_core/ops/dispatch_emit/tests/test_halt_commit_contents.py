"""halt_commit_contents: row closure, contents, title wording and the title readers."""

import pytest

from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc
from coordinator_core.ops.dispatch_emit.ask_contract import (
    halted_code_run_id,
    halted_record_message,
    halted_run_id,
    left_out_from_message,
)
from coordinator_core.ops.dispatch_emit.halted_run_landed import _HALT_RECORD_SUBJECT

RUN = "warp-x-20261219T000000-abcdef"
NOTE = "docs/delivery/2026-12/x.md"


def test_close_rows_withholds_whole_row_when_one_file_is_left_out():
    rows = {"C1": ["a/one.py", "a/two.py"], "C2": ["b/three.py"]}
    landing = {"a/one.py", "b/three.py"}
    changed = {"a/one.py", "a/two.py", "b/three.py"}
    kept, out = hcc.close_rows(rows, landing, changed, {"a/two.py": "peer-held"})
    assert kept == {"b/three.py"}
    assert out["a/one.py"] == "row C1 lands whole: a/two.py is left out (peer-held)"
    assert out["a/two.py"] == "peer-held"


def test_close_rows_follows_shared_file_to_fixpoint():
    rows = {"C1": ["s.py", "x.py"], "C2": ["s.py", "y.py"], "C3": ["y.py", "z.py"]}
    landing = {"s.py", "y.py", "z.py"}
    changed = {"s.py", "x.py", "y.py", "z.py"}
    kept, out = hcc.close_rows(rows, landing, changed, {"x.py": "foreign hunk"})
    assert kept == set()
    assert set(out) == {"s.py", "x.py", "y.py", "z.py"}


def test_close_rows_ignores_unchanged_and_record_paths_and_does_not_mutate():
    rows = {"C1": ["a.py", "unchanged.py", NOTE]}
    landing = ["a.py"]
    withheld = {}
    kept, out = hcc.close_rows(rows, landing, {"a.py"}, withheld)
    assert kept == {"a.py"} and out == {}
    assert landing == ["a.py"] and withheld == {}


def test_contents_lists_declared_withheld_code_only():
    got = hcc.contents(
        {"a.py", NOTE}, {"b.py": "peer", "c.py": "peer", NOTE + "2": "x", "a.py": "stale"},
        {"a.py", "b.py", NOTE + "2"}, {"C2": "waits", "C1": "left"},
    )
    assert got["holds"] == "code"
    assert got["left_out"] == {"b.py": "peer"}
    assert list(got["rows_left"]) == ["C1", "C2"]
    assert hcc.contents({NOTE}, {}, set(), {})["holds"] == "records"


def test_phrase_caps_reason_and_counts_more():
    left = {"b.py": "x" * 100, "a.py": "peer   held\nfile"}
    assert hcc.left_out_phrase({}) == ""
    assert hcc.left_out_phrase({"a.py": "peer   held\nfile"}) == "left out: a.py: peer held file"
    assert hcc.left_out_phrase(left) == "left out: a.py: peer held file, +1 more"
    assert hcc.left_out_phrase({"a.py": "y" * 100}) == "left out: a.py: " + "y" * 60


def test_body_lines():
    lines = hcc.body_lines("records", {"a.py": "r"}, {"C2": "waits"})
    assert lines == ["Holds: records only", "Left-Out: a.py: r", "Row-Left: C2: waits"]
    assert hcc.body_lines("code", {}, {}) == ["Holds: code"]


_LEFT = {"a.py": "peer-held (hunk)", "b.py": "r"}


@pytest.mark.parametrize("left", [{}, _LEFT])
@pytest.mark.parametrize("tail", ["", " (process files)"])
def test_every_title_parses_to_its_run_id(left, tail):
    code = hcc.code_subject(RUN, left) + tail
    notes = hcc.records_subject(RUN, left) + tail
    rec = f"warp: record halted {RUN} run artifacts{hcc.record_suffix(left)}{tail}"
    assert halted_code_run_id(code) == RUN
    assert halted_code_run_id(notes) == RUN
    assert halted_run_id(rec) == RUN
    assert _HALT_RECORD_SUBJECT.match(rec).group(1) == RUN
    assert halted_run_id(code) is None and halted_run_id(notes) is None
    assert halted_code_run_id(rec) is None


def test_titles_without_left_out():
    assert hcc.code_subject(RUN, {}) == f"halted: land the verified code writes of {RUN}"
    assert hcc.records_subject(RUN, {}) == f"halted: land the notes and plan files of {RUN} (records only)"
    assert hcc.record_suffix({}) == ""


def test_unsafe_ids_and_other_subjects_refused():
    assert halted_code_run_id("halted: land the notes and plan files of ../evil (records only)") is None
    assert halted_code_run_id("warp: something else") is None


def test_record_message_round_trip():
    got = hcc.contents(set(), {"a.py": "peer-held: x"}, {"a.py"}, {"C1": "left"})
    msg = halted_record_message(RUN, {"halted": "refusal", "reason": "r"}, None, got)
    paragraphs = msg.split("\n\n")
    assert paragraphs[0].startswith(f"warp: record halted {RUN} run artifacts (records only; left out: a.py")
    assert paragraphs[1].splitlines()[0] == "Holds: records only"
    assert paragraphs[-1].startswith("Halted-By: refusal")
    assert left_out_from_message(msg) == {"a.py": "peer-held: x"}
    assert halted_run_id(paragraphs[0]) == RUN


def test_record_message_unchanged_without_contents():
    msg = halted_record_message(RUN, {"halted": "refusal", "reason": "r"})
    assert msg.split("\n")[:3] == [f"warp: record halted {RUN} run artifacts", "", "Halted-By: refusal"]
