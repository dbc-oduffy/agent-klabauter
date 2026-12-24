"""memo-lifecycle keeps the source memo open while any of its items is outstanding."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import archive_stamp
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony import memo_close_reply
from coordinator_core.ops.memo import item_coverage

MEMO_REL = "state/cross-repo/inbox/x.md"
PLAN_REL = "docs/plans/p.md"
SHA = "abcdef0123456789abcdef0123456789abcdef01"
MULTI = "| id | ask |\n|---|---|\n| F1 | a |\n| F2 | b |\n| F3 | c |\n"
ONE = "Please fix the thing.\n"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict:
    seen: dict = {"resolve": [], "reply": [], "record": [], "left": ["F2", "F3"], "record_reply": None}

    def resolve(path, *args, return_result: bool = False) -> dict:
        seen["resolve"].append(path)
        return {"exit_code": 0}

    def reply(*args):
        seen["reply"].append(args)
        return None

    def record(memo_path, coverage, run_id, sha) -> dict:
        seen["record"].append((coverage.covered, run_id, sha))
        return seen["record_reply"] or {"exit_code": 0, "outstanding": seen["left"]}

    monkeypatch.setattr(archive_stamp, "cs_resolve_memo", resolve)
    monkeypatch.setattr(memo_close_reply, "send_close_reply", reply)
    monkeypatch.setattr(item_coverage, "record_coverage", record)
    return seen


def _ctx(root: Path, body: str, declared: str | None = None, *, record: dict | None = None,
         memo_front: str = "status: open\n") -> cb.JobContext:
    memo = root / MEMO_REL
    memo.parent.mkdir(parents=True, exist_ok=True)
    memo.write_text(f"---\n{memo_front}---\n{body}", encoding="utf-8")
    plan = root / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    line = "" if declared is None else f"source_memo_items: {declared}\n"
    plan.write_text(f"---\ntitle: p\n{line}---\nbody\n", encoding="utf-8")
    full = {"plan_rel": PLAN_REL, **(record or {})}
    return cb.JobContext(root, root / ".git", "run-1", (), MEMO_REL, SHA, record=full)


def _assert_held(calls: dict, result, status: str, *needles: str) -> None:
    assert result.status == status, result.detail
    for needle in needles:
        assert needle in result.detail
    assert calls["resolve"] == [] and calls["reply"] == []


def _assert_resolved(calls: dict, result) -> None:
    assert result.status == "ran", result.detail
    assert len(calls["resolve"]) == 1 and len(calls["reply"]) == 1


def test_empty_covered_records_nothing_and_holds_even_a_one_ask_memo(tmp_path: Path, calls: dict) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, ONE, "{covered: [], open: []}"))

    _assert_held(calls, result, "ran", "covers no item")
    assert calls["record"] == []


def test_declared_with_nothing_outstanding_resolves(tmp_path: Path, calls: dict) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, MULTI, "[F1, F2, F3]"))

    _assert_resolved(calls, result)
    assert calls["record"] == []


def test_declared_with_items_outstanding_records_and_names_them(tmp_path: Path, calls: dict) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, MULTI, "[F1]"))

    _assert_held(calls, result, "ran", "covered F1", "outstanding F2, F3")
    assert calls["record"] == [(("F1",), "run-1", SHA)]


def test_long_outstanding_list_is_bounded(tmp_path: Path, calls: dict) -> None:
    calls["left"] = [f"F{n}" for n in range(500)]

    result = cb._memo_lifecycle(_ctx(tmp_path, MULTI, "[F1]"))

    _assert_held(calls, result, "ran", "outstanding F0")
    assert len(result.detail) <= cb._MEMO_HOLD_DETAIL_CAP


def test_a_concurrent_run_finishing_the_rest_resolves(tmp_path: Path, calls: dict) -> None:
    calls["left"] = []

    result = cb._memo_lifecycle(_ctx(tmp_path, MULTI, "[F1]"))

    _assert_resolved(calls, result)
    assert len(calls["record"]) == 1


def test_a_refused_recording_fails_the_leg(tmp_path: Path, calls: dict) -> None:
    calls["record_reply"] = {"exit_code": 1, "error": "memo is untracked"}

    result = cb._memo_lifecycle(_ctx(tmp_path, MULTI, "[F1]"))

    _assert_held(calls, result, "failed", "memo is untracked")


def test_undeclared_one_ask_memo_resolves(tmp_path: Path, calls: dict) -> None:
    _assert_resolved(calls, cb._memo_lifecycle(_ctx(tmp_path, ONE)))


def test_no_plan_on_the_record_counts_as_nothing_declared(tmp_path: Path, calls: dict) -> None:
    ctx = _ctx(tmp_path, MULTI, "[F1, F2, F3]", record={"plan_rel": None})

    _assert_held(calls, cb._memo_lifecycle(ctx), "ran", "not declared")


@pytest.mark.parametrize(
    "body,front",
    [(MULTI, "status: open\n"), (ONE, "status: open\ncovered_items: [F1]\n")],
)
def test_undeclared_multi_item_or_recorded_memo_holds(tmp_path: Path, calls: dict, body: str, front: str) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, body, memo_front=front))

    _assert_held(calls, result, "ran", "not declared")
    assert calls["record"] == []


def test_malformed_declaration_fails_naming_the_plan(tmp_path: Path, calls: dict) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, ONE, "{done: [F1]}"))

    _assert_held(calls, result, "failed", f"plan {PLAN_REL} is malformed")


def test_unreadable_plan_fails_naming_it(tmp_path: Path, calls: dict) -> None:
    ctx = _ctx(tmp_path, ONE, record={"plan_rel": "docs/plans/gone.md"})

    _assert_held(calls, cb._memo_lifecycle(ctx), "failed", "plan docs/plans/gone.md is unreadable")


def test_unreadable_memo_fails_naming_it(tmp_path: Path, calls: dict) -> None:
    ctx = _ctx(tmp_path, ONE)
    (tmp_path / MEMO_REL).write_bytes(b"\xff\xfe\x00bad")

    _assert_held(calls, cb._memo_lifecycle(ctx), "failed", "memo is unreadable")


@pytest.mark.parametrize(
    "record",
    [
        {"inputs": {"unlanded": ["C2"]}},
        {"inputs": {"incomplete": ["C3"]}},
        {"criterion": {"status": "not_met"}},
    ],
)
def test_unfinished_run_fails_and_records_nothing(tmp_path: Path, calls: dict, record: dict) -> None:
    result = cb._memo_lifecycle(_ctx(tmp_path, ONE, "[a]", record=record))

    _assert_held(calls, result, "failed", "left open")
    assert calls["record"] == []
    assert "memo-lifecycle" in cb.owed_on_reclose({"memo-lifecycle": result.status})


@pytest.mark.parametrize("disposition,resolves", [("coded", True), ("open", False)])
def test_a_recorded_incomplete_row_holds_only_while_the_plan_leaves_it_open(
    tmp_path: Path, calls: dict, disposition: str, resolves: bool
) -> None:
    ctx = _ctx(tmp_path, ONE, "[a]", record={"inputs": {"incomplete": ["C2"]}})
    plan = tmp_path / PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8")
        + f"\n## Tasks\n\n```yaml plan-tasks\n- id: C2\n  subject: s\n  disposition: {disposition}\n```\n",
        encoding="utf-8",
    )

    result = cb._memo_lifecycle(ctx)

    if resolves:
        _assert_resolved(calls, result)
    else:
        _assert_held(calls, result, "failed", "incomplete")
