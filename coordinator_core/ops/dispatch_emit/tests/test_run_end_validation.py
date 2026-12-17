"""Tests for run_end_validation: the run-end validation block and its one-line rendering."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import run_end_validation as rev
from coordinator_core.ops.dispatch_emit.run_close import check_path_hygiene

pytestmark = pytest.mark.complete

SIZING = """\
schema: sizing-object
intent: make the run end tell the EM to validate
exit_criterion:
  statement: the notice lists what ran
  accepted:
    pm_quote: yes
    on: '2026-11-30'
    mode: ceo
"""


def test_keys_task_and_criterion_verbatim() -> None:
    block = rev.build_validation(SIZING, ran=["review: ran"], not_checked=["close-commit: queued"])
    assert tuple(block) == rev.KEYS
    assert block["stated_task"] == "make the run end tell the EM to validate"
    assert block["exit_criterion"] == "the notice lists what ran"
    assert block["ran"] == ["review: ran"]
    assert block["not_checked"] == ["close-commit: queued"]
    assert "confirm" in block["em_duty"].lower() and "stated task" in block["em_duty"]
    assert "run succeeded" not in block["em_duty"]


def test_engine_size_rule_criterion_is_marked_unaccepted() -> None:
    text = SIZING.replace("pm_quote: yes", "source: engine-size-rule")
    block = rev.build_validation(text)
    assert block["exit_criterion"] == "the notice lists what ran" + rev.UNACCEPTED
    assert rev.build_validation(SIZING.replace("accepted:", "accepted_x:"))["exit_criterion"].endswith(
        rev.UNACCEPTED
    )


@pytest.mark.parametrize("text", [None, "", "   ", "{{ not yaml", "- a\n- b\n", "intent: ''\n"])
def test_missing_task_and_criterion_are_named_not_held(text: object) -> None:
    block = rev.build_validation(text)  # type: ignore[arg-type]
    assert block["stated_task"] == rev.NOT_HELD
    assert block["exit_criterion"] == rev.NOT_HELD


def test_empty_evidence_is_named_not_an_empty_list() -> None:
    block = rev.build_validation(SIZING, ran=[], not_checked=["", "  "])
    assert block["ran"] == [rev.NOTHING_RAN]
    assert block["not_checked"] == [rev.NOTHING_UNCHECKED]
    line = rev.render_line(block)
    assert "Ran: nothing recorded as run." in line


def test_hostile_paths_are_scrubbed_and_repo_paths_kept(tmp_path) -> None:
    posix = "/" + "home-dir/x/secret"
    drive = "C" + ":\\" + "dir\\x\\f"
    hostile = f"see {posix} and {drive} and a\\b plus " + str(tmp_path / "docs" / "a.md")
    text = f"schema: sizing-object\nintent: {hostile!r}\n"
    block = rev.build_validation(text, ran=[hostile], not_checked=[hostile], root=tmp_path)
    for value in block.values():
        for item in value if isinstance(value, list) else [value]:
            check_path_hygiene(item)
    assert "docs/a.md" in block["stated_task"]
    assert posix not in rev.render_line(block) and drive not in rev.render_line(block)
    check_path_hygiene(rev.render_line(block))


def test_over_long_text_and_lists_stay_bounded() -> None:
    long = "word " * 2000
    text = f"schema: sizing-object\nintent: {long}\nexit_criterion:\n  statement: {long}\n"
    items = [long] * 50
    block = rev.build_validation(text, ran=items, not_checked=items)
    assert len(block["stated_task"]) <= rev.TEXT_CAP
    assert len(block["exit_criterion"]) <= rev.TEXT_CAP
    assert len(block["ran"]) == rev.MAX_ITEMS + 1 and block["ran"][-1] == "+44 more"
    assert all(len(i) <= rev.ITEM_CAP for i in block["ran"] + block["not_checked"])
    assert "\n" not in rev.render_line(block)
    assert len(rev.render_line(block)) <= rev.LINE_CAP


def test_render_line_is_one_line_with_every_field() -> None:
    line = rev.render_line(rev.build_validation(SIZING, ran=["a"], not_checked=["b", "c"]))
    assert line.startswith("Validation: " + rev.EM_DUTY)
    assert "Task: make the run end tell the EM to validate." in line
    assert "Criterion: the notice lists what ran." in line
    assert "Ran: a." in line and "Not checked: b; c." in line


@pytest.mark.parametrize("block", [None, {}, "x", {"ran": "x", "not_checked": 3}])
def test_render_line_tolerates_older_or_malformed_blocks(block: object) -> None:
    line = rev.render_line(block)
    assert "Task: not held" in line and "Criterion: not held" in line
    assert "Ran: not held" in line and "Not checked: not held" in line


def test_bare_drive_token_in_intent_is_prose_not_a_path() -> None:
    text = "schema: sizing-object\nintent: \"which drive, E: or F:, holds the stores\"\n"
    block = rev.build_validation(text, ran=["checked E: today"])
    assert "E:" in block["stated_task"] and "F:" in block["stated_task"]
    assert block["ran"] == ["checked E: today"]


@pytest.mark.parametrize("path", ["E:/x/y", "E:\\x\\y", "/abs/x", "E:rel", "a\\b"])  # abs-path-ok: refusal fixtures
def test_real_paths_still_never_reach_the_block(path: str) -> None:
    text = f"schema: sizing-object\nintent: 'see {path} now'\n"
    block = rev.build_validation(text, ran=[path])
    for value in block.values():
        for item in value if isinstance(value, list) else [value]:
            check_path_hygiene(item)
    assert path not in block["stated_task"] and path not in block["ran"][0]


def test_hygiene_miss_in_a_block_is_withheld_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rev, "scrub_detail", lambda text, root=None: text)
    text = "schema: sizing-object\nintent: 'see /abs/x now'\n"  # abs-path-ok: refusal fixture
    block = rev.build_validation(text, ran=["wrote /abs/y"])  # abs-path-ok: refusal fixture
    assert block["stated_task"] == rev.PATH_WITHHELD
    assert block["ran"] == [rev.PATH_WITHHELD]
    check_path_hygiene(rev.render_line(block))


_SHA = "0123456789abcdef0123456789abcdef01234567"


def test_landed_line_names_the_full_sha_and_the_verifying_targets() -> None:
    line = rev.landed_line(_SHA, ["tests/test_a.py", "tests/test_b.py::test_x"], "pass", 7)
    assert line == f"landed {_SHA}; verified by tests/test_a.py, tests/test_b.py::test_x (pass, 7 run)"
    assert _SHA in line and "\n" not in line


def test_landed_line_with_no_targets_says_so_rather_than_omitting_the_clause() -> None:
    assert rev.landed_line(_SHA, [], "pass", 3) == f"landed {_SHA}; verified by: no test ids recorded"
    assert rev.landed_line(_SHA, ["", "  "], None, None) == f"landed {_SHA}; verified by: no test ids recorded"


def test_landed_line_cuts_targets_never_the_sha_and_stays_under_its_cap() -> None:
    targets = [f"coordinator_core/ops/dispatch_emit/tests/test_case_{n}.py" for n in range(30)]
    line = rev.landed_line(_SHA, targets, "pass", 90)
    assert len(line) <= rev.LANDED_LINE_CAP
    assert line.startswith(f"landed {_SHA}; verified by coordinator_core/")
    assert ", +" in line and line.endswith(" more (pass, 90 run)")
    assert rev.landed_line(_SHA, ["x" * 500], "fail", 1) == f"landed {_SHA}; verified by +1 more (fail, 1 run)"


def test_landed_line_dedupes_targets_and_reads_a_missing_sha_as_not_recorded() -> None:
    assert rev.landed_line(None, ["t.py", "t.py"], "pass", 1) == "landed sha not recorded; verified by t.py (pass, 1 run)"


def test_a_landed_line_in_the_ran_list_is_not_clipped_to_the_item_cap() -> None:
    line = rev.landed_line(_SHA, ["tests/test_a.py", "tests/test_b.py"], "pass", 7)
    assert len(line) > rev.ITEM_CAP
    block = rev.build_validation(SIZING, ran=[line, "x" * 200])
    assert block["ran"][0] == line
    assert len(block["ran"][1]) <= rev.ITEM_CAP
    assert line in rev.render_line(block)


def test_the_landed_formats_carry_the_prefix_and_the_cap_passes_the_item_cap() -> None:
    assert rev.LANDED_LINE_CAP > rev.ITEM_CAP
    assert rev.LANDED_LINE.startswith(rev.LANDED_PREFIX) and rev.LANDED_NO_TEST_IDS.startswith(rev.LANDED_PREFIX)


def test_only_a_landed_prefixed_ran_item_gets_the_landed_cap() -> None:
    landed = "landed " + "a" * 200
    other = "lande " + "a" * 200
    block = rev.build_validation(SIZING, ran=[landed, other])
    assert len(block["ran"][0]) > rev.ITEM_CAP and len(block["ran"][0]) <= rev.LANDED_LINE_CAP
    assert len(block["ran"][1]) <= rev.ITEM_CAP
