"""One idle tick pays a bounded share of the unlanded-ask pass, and every repo still gets its turn."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask
from coordinator_core.warm import idle_watch

REPOS = [f"/made-up/{name}" for name in "abcde"]


@pytest.fixture
def ticked(monkeypatch):
    clock, seen = [0.0], []

    def tick(root, now=None):
        seen.append(root.name)
        clock[0] += 0.09
        idle_watch.note_unknown()
        return []

    monkeypatch.setattr(unlanded_ask, "tick", tick)
    monkeypatch.setattr(stranded_wait.time, "thread_time", lambda: clock[0])
    monkeypatch.setattr(stranded_wait, "_unlanded_next", [])
    return seen


def test_the_pass_stops_at_its_limit_and_the_next_goes_on_from_there(ticked):
    passes = []
    for turn in range(4):
        ticked.clear()
        stranded_wait._unlanded_pass(list(REPOS), 1000.0 + 20 * turn)
        passes.append("".join(ticked))
    assert passes == ["abc", "dea", "bcd", "eab"]


def test_a_repo_that_left_the_roster_does_not_hold_the_place(ticked):
    stranded_wait._unlanded_pass(list(REPOS), 1000.0)
    ticked.clear()
    stranded_wait._unlanded_pass([r for r in REPOS if not r.endswith("d")], 1020.0)
    assert "".join(ticked) == "abc"
