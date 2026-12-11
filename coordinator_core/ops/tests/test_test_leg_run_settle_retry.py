"""`_settle` retries a still-red node once after a short delay; a node green on either attempt is a flake."""
from __future__ import annotations

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import self_correction

NODE = "tests/test_a.py::test_x"


def _settle(monkeypatch, outcomes):
    """`outcomes`: one set of still-red ids per _pytest call."""
    sleeps, seq = [], list(outcomes)
    monkeypatch.setattr(tlr.time, "sleep", sleeps.append)
    monkeypatch.setattr(tlr, "_pytest", lambda t, c, r: (1 if seq[0] else 0, ["x"]))
    monkeypatch.setattr(tlr, "_reds", lambda lines: {n: "boom" for n in seq.pop(0)})
    result = {"passed_alone": [], "pre_existing": [], "passed_at_base": [], "failing": [NODE],
              "failing_detail": [{"node_id": NODE, "message": "boom"}]}
    tlr._settle(result, [NODE], ".", None, None, None, lambda: 100.0, {})
    return result, sleeps


def test_fail_then_pass_on_retry_is_a_flake_with_both_attempts_recorded(monkeypatch):
    result, sleeps = _settle(monkeypatch, [{NODE}, set()])
    remaining, flakes = self_correction.classify_flakes(result, "r")
    assert remaining == [] and [f["node_id"] for f in flakes] == [NODE]
    assert [a["attempt"] for a in result["retry_attempts"]] == [1, 2]
    assert result["retry_attempts"][1]["failing"] == [] and sleeps == [tlr.RETRY_DELAY_S]


def test_failing_twice_stays_a_blocker(monkeypatch):
    result, sleeps = _settle(monkeypatch, [{NODE}, {NODE}])
    remaining, flakes = self_correction.classify_flakes(result, "r")
    assert remaining == [NODE] and flakes == []
    assert len(result["retry_attempts"]) == 2 and len(sleeps) == 1


def test_green_alone_first_time_is_not_retried_and_a_budgetless_leg_does_not_wait(monkeypatch):
    result, sleeps = _settle(monkeypatch, [set()])
    assert len(result["retry_attempts"]) == 1 and sleeps == []
    monkeypatch.setattr(tlr, "RETRY_DELAY_S", 500.0)
    result, sleeps = _settle(monkeypatch, [{NODE}])
    assert len(result["retry_attempts"]) == 1 and sleeps == []
