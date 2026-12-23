"""The run-record merge rule: symmetric halted.json resolution and whole conflict-set resolution."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.halted_run import HALT_HISTORY_MAX
from coordinator_core.ops.dispatch_emit.run_record_merge import is_run_record, resolve_halted, resolve_set

HALTED = "state/warp/r1/halted.json"
KEPT = "state/warp/r1/kept.json"
PLAN = "docs/plans/2026-12/p.md"


def _bytes(record: dict) -> bytes:
    return json.dumps(record, indent=2).encode("utf-8")


def _halt(halted: str, fire: str, at: str | None = None, **extra) -> dict:
    record = {"status": "halted", "halted": halted, "reason": f"r-{halted}", "fire_id": fire, "plan": PLAN, **extra}
    if at:
        record["halted_at"] = at
    return record


EARLY, LATE = "2026-12-01T00:00:00.000000+00:00", "2026-12-02T00:00:00.000000+00:00"

# (ours, theirs, expected winner's fire_id)
PAIRS = {
    "supersession_status": (_halt("a", "f1", EARLY, status="superseded"), _halt("b", "f2", LATE), "f1"),
    "supersession_by": (_halt("a", "f1", EARLY, superseded_by="r2"), _halt("b", "f2", LATE), "f1"),
    "containment_over_stamp": (
        _halt("b", "f2", EARLY, history=[_halt("a", "f1", LATE)]), _halt("a", "f1", LATE), "f2",
    ),
    "timestamp": (_halt("a", "f1", EARLY), _halt("b", "f2", LATE), "f2"),
    "unstamped_is_oldest": (_halt("a", "f1"), _halt("b", "f2", EARLY), "f2"),
    "tie": (_halt("a", "f1", EARLY), _halt("b", "f2", EARLY), None),
}


@pytest.mark.parametrize("name", PAIRS)
def test_resolve_halted_is_symmetric_and_keeps_both_halts(name):
    ours, theirs, winner = PAIRS[name]
    merged = resolve_halted(_bytes(ours), _bytes(theirs))
    assert merged == resolve_halted(_bytes(theirs), _bytes(ours))
    out = json.loads(merged)
    if winner:
        assert out["fire_id"] == winner
    assert {out["fire_id"], *(h["fire_id"] for h in out["history"])} == {"f1", "f2"}


def test_resolve_halted_history_is_deduplicated():
    shared = _halt("z", "f0", EARLY)
    ours = _halt("a", "f1", EARLY, history=[shared])
    theirs = _halt("b", "f2", LATE, history=[shared])
    out = json.loads(resolve_halted(_bytes(ours), _bytes(theirs)))
    assert [h["fire_id"] for h in out["history"]] == ["f0", "f1"]


def test_resolve_halted_history_is_capped_and_keeps_the_losing_halt():
    ours = _halt("a", "f1", EARLY, history=[_halt("z", f"a{n}", EARLY) for n in range(HALT_HISTORY_MAX)])
    theirs = _halt("b", "f2", LATE, history=[_halt("z", f"b{n}", EARLY) for n in range(HALT_HISTORY_MAX)])
    out = json.loads(resolve_halted(_bytes(ours), _bytes(theirs)))
    assert len(out["history"]) == HALT_HISTORY_MAX
    assert out["history"][-1]["fire_id"] == "f1"


def test_identical_records_with_different_key_order_resolve_to_one_byte_string():
    record = _halt("a", "f1", EARLY)
    other = dict(reversed(list(record.items())))
    assert resolve_halted(_bytes(record), _bytes(other)) == resolve_halted(_bytes(other), _bytes(record))
    assert "history" not in json.loads(resolve_halted(_bytes(record), _bytes(other)))


def test_resolve_halted_refuses_a_non_object_side():
    with pytest.raises(ValueError):
        resolve_halted(b"[]", _bytes(_halt("a", "f1")))


def test_is_run_record_is_the_cross_box_set_only():
    assert is_run_record(HALTED) and is_run_record(KEPT)
    assert not is_run_record(PLAN)
    assert not is_run_record("state/warp/r1/sub/halted.json")


class _Reader:
    def __init__(self, sides: dict):
        self.sides, self.calls = sides, []

    def __call__(self, rels):
        self.calls.append(list(rels))
        return {r: self.sides[r] for r in rels if r in self.sides}


def _sides(ours: dict, theirs: dict) -> dict:
    return {
        HALTED: (_bytes(ours), _bytes(theirs)),
        KEPT: (b'{"side": "ours"}', b'{"side": "theirs"}'),
        PLAN: (b"ours plan", b"theirs plan"),
    }


@pytest.mark.parametrize("superseded_side", [0, 1])
def test_resolve_set_kept_and_plan_follow_the_halted_winner(superseded_side):
    records = [_halt("done", "f2", LATE), _halt("a", "f1", EARLY, superseded_by="r2")]
    if superseded_side == 0:
        records.reverse()
    reader = _Reader(_sides(*records))
    out = resolve_set([HALTED, KEPT, PLAN], reader)
    side = ["ours", "theirs"][superseded_side]
    assert out[KEPT] == f'{{"side": "{side}"}}'.encode()
    assert out[PLAN] == f"{side} plan".encode()
    assert json.loads(out[HALTED])["superseded_by"] == "r2"
    assert reader.calls == [[HALTED, KEPT], [PLAN]]


def test_resolve_set_kept_without_a_halted_conflict_is_symmetric():
    a, b = b'{"n": 1}', b'{"n": 2}'
    assert resolve_set([KEPT], _Reader({KEPT: (a, b)})) == resolve_set([KEPT], _Reader({KEPT: (b, a)}))


def test_resolve_set_plan_claimed_by_two_runs_takes_the_newest_halt():
    other = "state/warp/r2/halted.json"
    sides = _sides(_halt("a", "f1", EARLY), _halt("b", "f2", "2026-12-01T01:00:00+00:00"))
    sides[other] = (_bytes(_halt("c", "f3", LATE)), _bytes(_halt("d", "f4", EARLY)))
    for order in ([HALTED, other, PLAN], [other, HALTED, PLAN]):
        assert resolve_set(order, _Reader(sides))[PLAN] == b"ours plan"


@pytest.mark.parametrize("paths", [
    ["src/x.py"],
    [HALTED, "src/x.py"],
    [HALTED, "docs/plans/2026-12/unnamed.md"],
    [PLAN],
    [KEPT, PLAN],
])
def test_resolve_set_refuses_any_path_outside_the_set(paths):
    reader = _Reader(_sides(_halt("a", "f1", EARLY), _halt("b", "f2", LATE)))
    assert resolve_set(paths, reader) is None


def test_resolve_set_refuses_a_non_markdown_plan_field():
    sides = {
        HALTED: (_bytes(_halt("a", "f1", EARLY, plan="src/x.py")), _bytes(_halt("b", "f2", LATE, plan="src/x.py"))),
        "src/x.py": (b"1", b"2"),
    }
    assert resolve_set([HALTED, "src/x.py"], _Reader(sides)) is None


@pytest.mark.parametrize("pair", [(None, b"{}"), (b"{}", None), (b"not json", b"{}")])
def test_resolve_set_refuses_a_deleted_or_unreadable_record(pair):
    assert resolve_set([HALTED], _Reader({HALTED: pair})) is None
