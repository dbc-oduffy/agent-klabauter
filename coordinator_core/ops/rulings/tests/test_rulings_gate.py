"""rulings.gate dispatched through coordinator_core.ipc at default arguments."""
from __future__ import annotations

import asyncio
import subprocess
from datetime import date, timedelta

import pytest

from coordinator_core import ipc
from coordinator_core.ops.rulings import gate  # noqa: F401  (registers the op)
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    store.append(
        tmp_path,
        Ruling(
            id="no-pending-pm",
            pm_turn="state/sizings/x.yaml R2",
            scope=("plan.prep_gate",),
            text="a pending PM ruling is not a state",
            recorded="2026-11-21",
        ),
    )
    monkeypatch.setattr(ipc, "_STAMP_GATE_ARMED", False)
    # Scope table entry is the op-catalog leg's; setitem is a no-op once it lands.
    monkeypatch.setitem(ipc._OP_KEY_SCOPE, "rulings.gate", "common_dir")

    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    return tmp_path


def _call(root, params):
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "rulings.gate",
        "params": params,
        "_origin_worktree": str(root),
    }
    return asyncio.run(ipc.dispatch_message(msg))


DEFERRING = "plan.prep_gate scope is pending a PM ruling on thresholds?"


def test_defer_refuses_and_names_route(root):
    res = _call(root, {"body": DEFERRING})["result"]
    assert res["verdict"] == "refuse"
    assert res["deferred"] == ["no-pending-pm"]
    assert res["route"] == "coordinator:apm"


OVERRIDE_TURN = "pm: this overrides the earlier call; a pending ruling is a state now."


def test_newer_pm_turn_passes(root):
    (root / "turn.md").write_text(OVERRIDE_TURN, encoding="utf-8")
    body = DEFERRING + "\npm_turn: turn.md 2026-11-22 no-pending-pm\n"
    assert _call(root, {"body": body})["result"]["verdict"] == "pass"


def test_newer_turn_rule_is_relative_to_the_recorded_date_not_the_clock(root):
    recorded = date.fromisoformat(next(r for r in store.load(root) if r.id == "no-pending-pm").recorded)
    (root / "turn.md").write_text(OVERRIDE_TURN, encoding="utf-8")

    def verdict(turn_date: date) -> str:
        body = DEFERRING + f"\npm_turn: turn.md {turn_date.isoformat()} no-pending-pm\n"
        return _call(root, {"body": body})["result"]["verdict"]

    assert verdict(recorded + timedelta(days=1)) == "pass"
    assert verdict(recorded) == "refuse"
    assert verdict(recorded - timedelta(days=1)) == "refuse"


def test_contradicting_body_refuses(root):
    res = _call(root, {"body": "We withdraw no-pending-pm."})["result"]
    assert res["verdict"] == "refuse"
    assert res["contradicted"] == ["no-pending-pm"]


def test_path_param_reads_one_file_and_escape_is_refused(root, tmp_path):
    (root / "plan.md").write_text(DEFERRING, encoding="utf-8")
    assert _call(root, {"path": "plan.md"})["result"]["deferred"] == ["no-pending-pm"]
    assert "error" in _call(root, {"path": "../outside.md"})


def test_exactly_one_of_body_or_path(root):
    assert "error" in _call(root, {})
    assert "error" in _call(root, {"body": "x", "path": "plan.md"})
    assert "error" in _call(root, {"body": "x", "extra": 1})


def test_reraising_a_settled_licence_gate_is_refused(root):
    store.append(
        root,
        Ruling(
            id="private-repo-stop-relitigating",
            pm_turn="state/sizings/x.yaml R5",
            scope=("licence", "license", "publication", "private"),
            text="this is a private repo; stop relitigating",
            recorded="2026-11-21",
        ),
    )
    raised = _call(root, {"body": "Whether a licence gate applies is pending a PM ruling: public or private?"})
    assert raised["result"]["deferred"] == ["private-repo-stop-relitigating"]
    unrelated = _call(root, {"body": "Logo colour is pending a PM ruling: red or blue?"})
    assert unrelated["result"]["verdict"] == "pass"


def test_empty_register_passes_a_named_question(root):
    for f in (root / "state" / "pm-rulings").glob("*.yaml"):
        f.unlink()
    assert _call(root, {"body": "Logo colour pending a PM ruling: red or blue?"})["result"][
        "verdict"
    ] == "pass"


def test_follow_up_exit_refuses_and_carries_the_ruling_text(root):
    res = _call(root, {"body": "plan.prep_gate threshold: is it settled? Left to a follow-up ask."})["result"]
    assert res["verdict"] == "refuse"
    assert res["deferred"] == ["no-pending-pm"]
    assert res["pm_verbatims"] == {"no-pending-pm": "a pending PM ruling is not a state"}


def test_follow_up_exit_cleared_by_a_plan_tasks_row_citing_the_id(root):
    body = (
        "plan.prep_gate threshold left to a follow-up ask.\n\n"
        "```yaml plan-tasks\n- id: C1\n  traces_to_brief: no-pending-pm\n  body: apply it\n```\n"
    )
    assert _call(root, {"body": body})["result"]["verdict"] == "pass"


def test_refusal_carries_locations_and_a_pass_does_not(root):
    body = "---\ntitle: t\n---\n\n" + DEFERRING + "\n\nplan.prep_gate: This is awaiting the PM.\n"
    res = _call(root, {"body": body})["result"]
    assert [(loc["kind"], loc["line"], loc["phrase"]) for loc in res["locations"]] == [
        ("unnamed", 7, "awaiting the PM"),
        ("deferred", 5, "pending a PM ruling"),
    ]
    assert res["deferred"] == ["no-pending-pm"] and res["unnamed_deferrals"]
    passed = _call(root, {"body": "plan.prep_gate: never ask the PM to approve it."})["result"]
    assert passed["verdict"] == "pass"
    assert "locations" not in passed


def test_closed_stage_parenthetical_keeps_other_ruling_checks(root):
    evidence = "Incident history: 605b1a child emit (stage parked), 58ea8c adopted owner/token mismatch."
    assert _call(root, {"body": evidence})["result"]["verdict"] == "pass"

    res = _call(root, {"body": evidence + "\nWe withdraw no-pending-pm."})["result"]
    assert res["deferred"] == [] and res["unnamed_deferrals"] == []
    assert res["contradicted"] == ["no-pending-pm"]
    assert [(loc["kind"], loc["line"]) for loc in res["locations"]] == [("contradicted", 2)]

    res = _call(root, {"body": "Park the plan.prep_gate threshold until the PM can decide."})["result"]
    assert res["deferred"] == ["no-pending-pm"]
    assert [(loc["kind"], loc["line"]) for loc in res["locations"]] == [("unnamed", 1), ("deferred", 1)]
