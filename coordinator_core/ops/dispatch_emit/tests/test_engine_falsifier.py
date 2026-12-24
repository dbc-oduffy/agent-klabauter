"""`dispatch.record_falsifier` and `apply_engine_verdict`, driven through real child processes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import engine_falsifier as ef

pytestmark = pytest.mark.spawns_process

ASK = "ask-20260101T000000-abc123"
WARP = "warp-thing-20260101T000100-def456"
PLAN_RUN = "plan-run"


def _dir(root: Path, run_id: str) -> Path:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(root: Path, run_id: str, name: str, doc: dict) -> None:
    (_dir(root, run_id) / name).write_text(json.dumps(doc), encoding="utf-8")


def _flag_how() -> str:
    """Exits 0 once `flag` exists, else 1."""
    return "`python3 -c 'import os,sys; sys.exit(0 if os.path.exists(\"flag\") else 1)'`"


def _record(root: Path, run_id: str = ASK, kind: str = "criterion", **over) -> dict:
    params = {"run_id": run_id, "kind": kind, "authored_by": "scout", "how": _flag_how(), "expected_when_true": "0"}
    params.update(over)
    return ef._handler(params, repo_root=root)


def _review(status: str = "met", **falsifier) -> dict:
    return {"criterion": {"status": status, "falsifier": {"verdict": "pass", "output": "judge says", **falsifier}}}


def _apply(root: Path, review: dict, run_id: str = ASK, xs: bool = False, plan=None) -> tuple[dict, dict]:
    engine = ef.apply_engine_verdict(root, run_id, plan, review, xs)
    return engine, review["criterion"]


def test_judge_pass_over_a_still_failing_command_closes_not_met(tmp_path):
    assert _record(tmp_path)["recorded"] is True
    engine, criterion = _apply(tmp_path, _review())
    assert engine["status"] == "fail"
    assert criterion["status"] == "not_met"
    assert criterion["falsifier"]["verdict"] == "fail"
    assert criterion["falsifier"]["exit_code"] == 1
    assert criterion["falsifier"]["output"] != "judge says"


def test_passing_command_keeps_met_and_never_upgrades(tmp_path):
    _record(tmp_path)
    (tmp_path / "flag").write_text("x", encoding="utf-8")
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"]) == ("pass", "met")
    assert criterion["falsifier"]["output"] == "exit 0 (no output)"
    for held in ("not_met", "indeterminate"):
        assert _apply(tmp_path, _review(held))[1]["status"] == held


def test_agent_supplied_engine_run_is_dropped(tmp_path):
    _record(tmp_path)
    _engine, criterion = _apply(tmp_path, _review(engine_run={"status": "pass"}))
    assert criterion["falsifier"]["engine_run"]["status"] == "fail"


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"how": "no command here"}, "backticked"),
        ({"how": "`definitely-not-a-program-xyz`"}, "indeterminate"),
        ({"how": "`python3 -c 'pass'`"}, "already passes"),
        ({"authored_by": " "}, "authored_by"),
        ({"run_id": "../x"}, "run_id"),
    ],
)
def test_refusals_write_nothing(tmp_path, over, needle):
    reply = _record(tmp_path, **over)
    assert reply["recorded"] is False and needle in reply["error"]
    assert not list(tmp_path.rglob(ef.RECORD_FILE))


def test_write_once_and_staged_rules(tmp_path):
    assert _record(tmp_path)["recorded"]
    assert "write-once" in _record(tmp_path)["error"]
    _write(tmp_path, WARP, "run.json", {"chain_parent": ASK})
    _write(tmp_path, WARP, "manifest.json", {})
    assert "staged" in _record(tmp_path, WARP)["error"]
    assert "lineage" in _record(tmp_path, WARP, "xs_none", reason="r")["error"]
    other = "warp-other-20260101T000200-aaaaaa"
    _write(tmp_path, other, "manifest.json", {})
    assert _record(tmp_path, other, "xs_none", reason="docs only")["recorded"]


def test_successor_of_a_staged_run_cannot_record_a_criterion_late(tmp_path):
    _write(tmp_path, ASK, "run.json", {"continued_by": WARP})
    _write(tmp_path, WARP, "manifest.json", {})
    assert "staged" in _record(tmp_path)["error"]


@pytest.mark.parametrize("link", ["resumed_from", "chain_parent"])
def test_record_is_read_from_ancestors_only(tmp_path, link):
    _record(tmp_path)
    _write(tmp_path, WARP, "run.json", {link: ASK})
    assert _apply(tmp_path, _review(), WARP)[0]["record_run_id"] == ASK
    sibling = "warp-sib-20260101T000300-bbbbbb"
    _write(tmp_path, sibling, "run.json", {"sizing_rel": "s.yaml", "falsifier_step": True})
    assert _apply(tmp_path, _review(), sibling)[0]["reason"] == "no recorded falsifier"


@pytest.fixture
def step_emitted(tmp_path):
    _write(tmp_path, ASK, "run.json", {"falsifier_step": True})


def _plan(root: Path, how: str) -> str:
    fm = f"---\nprime_exit_criterion:\n  falsifier:\n    how: {json.dumps(how)}\n---\nbody\n"
    (root / "plan.md").write_text(fm, encoding="utf-8")
    return "plan.md"


def test_plan_falsifier_is_read_for_a_non_ask_run_only(tmp_path, step_emitted):
    plan = _plan(tmp_path, _flag_how())
    engine, criterion = _apply(tmp_path, _review(), PLAN_RUN, plan=plan)
    assert (engine["status"], criterion["status"]) == ("fail", "not_met")
    engine, criterion = _apply(tmp_path, _review(), ASK, plan=plan)
    assert (engine["status"], criterion["status"]) == ("indeterminate", "indeterminate")


@pytest.mark.parametrize("attested, status", [(("receipt", None), "not_applicable"), ((None, "no attestation"), "indeterminate")])
def test_operator_mode_plan_never_runs_how_for_a_non_ask_run(tmp_path, monkeypatch, attested, status):
    monkeypatch.setattr("coordinator_core.ops.operator_attestation.attested", lambda *a, **k: attested)
    monkeypatch.setattr(ef, "run_recorded_falsifier", lambda *a, **k: pytest.fail("operator how was run"))
    plan = _plan(tmp_path, "`false`")
    engine, _ = _apply(tmp_path, _review(), run_id="plain-run", plan=plan)
    assert engine["status"] == status


def test_ask_run_ignores_the_plan_operator_mode(tmp_path, monkeypatch, step_emitted):
    monkeypatch.setattr("coordinator_core.ops.operator_attestation.attested", lambda *a, **k: ("receipt", None))
    engine, _ = _apply(tmp_path, _review(), plan=_plan(tmp_path, "`false`"))
    assert engine["status"] == "indeterminate" and engine["reason"] == "no recorded falsifier"


def test_non_ask_run_with_nothing_recorded_is_not_applicable(tmp_path):
    engine, criterion = _apply(tmp_path, _review(), PLAN_RUN)
    assert (engine["status"], criterion["status"]) == ("not_applicable", "met")
    assert criterion["falsifier"]["output"] == "judge says"


def test_a_run_emitted_before_the_step_keeps_the_judges_met(tmp_path):
    _write(tmp_path, ASK, "run.json", {"sizing_rel": "s.yaml"})
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"]) == ("not_applicable", "met")
    assert "without the step" in engine["reason"]


@pytest.mark.parametrize("link", ["resumed_from", "chain_parent", "supersedes"])
def test_a_marked_ancestor_makes_the_record_owed(tmp_path, step_emitted, link):
    _write(tmp_path, WARP, "run.json", {link: ASK})
    engine, criterion = _apply(tmp_path, _review(), WARP)
    assert (engine["status"], criterion["status"]) == ("indeterminate", "indeterminate")


def test_an_unreadable_record_of_an_unmarked_run_stays_indeterminate(tmp_path):
    _write(tmp_path, ASK, "run.json", {"sizing_rel": "s.yaml"})
    assert _record(tmp_path)["recorded"]
    _write(tmp_path, ASK, ef.RECORD_FILE, {**json.loads((_dir(tmp_path, ASK) / ef.RECORD_FILE).read_text()), "how": ""})
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"]) == ("indeterminate", "indeterminate")


@pytest.mark.parametrize("ctx, marked", [
    ({}, True), ({"stop_after": "plan"}, False), ({"rebound": True}, False), ({"resumes_ask": WARP}, False),
    ({"resumed_from": WARP}, False),
])
def test_only_a_fresh_emit_marks_the_step(tmp_path, monkeypatch, ctx, marked):
    from coordinator_core.ops.dispatch_emit import op

    monkeypatch.setattr(op, "_resume_halt_marker", lambda *a, **k: False)
    monkeypatch.setattr(op, "_seed_run_base", lambda *a, **k: None)
    monkeypatch.setattr(op, "write_resume_park_cut", lambda *a, **k: None)
    op._start_requirements({"root": tmp_path, "run_id": ASK, "sizing_rel": None, **ctx}, all_of_pm_ask=False)
    assert (json.loads((_dir(tmp_path, ASK) / "run.json").read_text()).get("falsifier_step") is True) is marked


def test_a_restart_of_a_marked_run_keeps_the_mark(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    rl.start(tmp_path, ASK, falsifier_step=True)
    rl.start(tmp_path, ASK)
    assert rl.read_run(_dir(tmp_path, ASK))["falsifier_step"] is True


def test_no_record_at_xs_names_both_ways(tmp_path, step_emitted):
    engine, criterion = _apply(tmp_path, _review(), xs=True)
    assert criterion["status"] == "indeterminate"
    assert "xs_test" in engine["reason"] and "xs_none" in engine["reason"]


def test_xs_non_code_run_without_record_is_not_possible(tmp_path):
    _write(tmp_path, WARP, "run.json", {"sizing_rel": "s.yaml", "falsifier_step": True})
    _write(tmp_path, WARP, "manifest.json", {"review_code_paths": [], "test_targets": []})
    engine, criterion = _apply(tmp_path, _review(), WARP, xs=True)
    assert (engine["status"], criterion["status"]) == ("not_possible", "met")
    assert criterion["falsifier"]["output"] == engine["reason"]
    assert _apply(tmp_path, _review(), WARP)[0]["status"] == "indeterminate"
    _write(tmp_path, WARP, "manifest.json", {"review_code_paths": ["a.py"]})
    assert _apply(tmp_path, _review(), WARP, xs=True)[0]["status"] == "indeterminate"


def test_xs_none_keeps_status_at_xs_and_is_ignored_above(tmp_path, step_emitted):
    assert _record(tmp_path, kind="xs_none", reason="text-only edit")["recorded"]
    engine, criterion = _apply(tmp_path, _review(), xs=True)
    assert (engine["status"], criterion["status"]) == ("not_possible", "met")
    assert criterion["falsifier"]["output"] == criterion["falsifier_not_possible"] == "text-only edit"
    assert _apply(tmp_path, _review())[1]["status"] == "indeterminate"


def test_xs_none_needs_a_reason(tmp_path):
    assert "reason" in _record(tmp_path, kind="xs_none", reason="  ")["error"]


def _xs_how(name: str) -> str:
    return f"`python3 -m pytest {name} -q -p no:cacheprovider`"


@pytest.mark.parametrize(
    "body, needle",
    [
        ("import nope_not_a_module\n", "not 2"),
        ("def test_a():\n    pass\n", "already passes"),
    ],
)
def test_xs_test_refuses_anything_but_a_failing_test(tmp_path, body, needle):
    (tmp_path / "test_x.py").write_text(body, encoding="utf-8")
    assert needle in _record(tmp_path, kind="xs_test", how=_xs_how("test_x.py"))["error"]
    assert "not 4" in _record(tmp_path, kind="xs_test", how=_xs_how("test_missing.py"))["error"]
    assert "must be pytest" in _record(tmp_path, kind="xs_test")["error"]


@pytest.mark.parametrize(
    "after, expected",
    [
        ("def test_a():\n    pass\n", ("pass", "met")),
        ("import pytest\ndef test_a():\n    pytest.skip('x')\n", ("fail", "not_met")),
    ],
)
def test_xs_test_pass_needs_a_passed_test(tmp_path, after, expected):
    test = tmp_path / "test_x.py"
    test.write_text("def test_a():\n    assert False\n", encoding="utf-8")
    assert _record(tmp_path, kind="xs_test", how=_xs_how("test_x.py"))["recorded"]
    test.write_text(after, encoding="utf-8")
    for stale in tmp_path.rglob("*.pyc"):
        stale.unlink()
    engine, criterion = _apply(tmp_path, _review(), xs=True)
    assert (engine["status"], criterion["status"]) == expected


def test_timeout_at_close_is_indeterminate(tmp_path, monkeypatch):
    _record(tmp_path)
    monkeypatch.setattr(ef, "_timeout_s", lambda: 0.001)
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"]) == ("indeterminate", "indeterminate")


def test_record_and_close_each_spawn_exactly_one_child(tmp_path, monkeypatch):
    spawns = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawns.append(a) or real(*a, **k))
    _record(tmp_path)
    assert len(spawns) == 1
    _apply(tmp_path, _review())
    assert len(spawns) == 2


def test_a_slow_command_does_not_spend_the_landing_budget(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_deadline

    _record(tmp_path)
    clock = [100.0]
    monkeypatch.setattr(land_deadline, "_now", lambda: clock[0])

    def slow(how, *, repo_root, timeout_s):
        clock[0] += land_deadline.LAND_BUDGET_SECS + 2
        return ef.FalsifierObservation(ran=True, exit_code=0, output="ok", passed=True)

    monkeypatch.setattr(ef, "run_recorded_falsifier", slow)
    with land_deadline.scope():
        assert _apply(tmp_path, _review())[0]["status"] == "pass"
        land_deadline.check("land_run.next_leg")


def test_the_run_is_capped_by_the_ops_remaining_time(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from coordinator_core.ops.dispatch_emit import land_deadline

    _record(tmp_path)
    left = [12.0]

    @contextmanager
    def excepted():
        yield left[0]

    monkeypatch.setattr(land_deadline, "excepted", excepted)
    bounds = []

    def ran(how, *, repo_root, timeout_s):
        bounds.append(timeout_s)
        return ef.FalsifierObservation(ran=True, exit_code=0, output="ok", passed=True)

    monkeypatch.setattr(ef, "run_recorded_falsifier", ran)
    assert _apply(tmp_path, _review())[0]["status"] == "pass"
    assert bounds == [12.0 - ef._LANDING_HEADROOM_S]
    left[0] = ef._LANDING_HEADROOM_S
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"], len(bounds)) == ("indeterminate", "indeterminate", 1)


def test_one_op_call_runs_the_command_once(tmp_path, monkeypatch):
    _record(tmp_path)
    ran = []
    monkeypatch.setattr(
        ef, "run_recorded_falsifier",
        lambda *a, **k: ran.append(1) or ef.FalsifierObservation(ran=True, exit_code=1, output="no", passed=False),
    )
    with ef.one_run_per_call():
        first = _apply(tmp_path, _review())
        with ef.one_run_per_call():
            second = _apply(tmp_path, _review())
    assert len(ran) == 1 and first == second
    _apply(tmp_path, _review())
    assert len(ran) == 2


@pytest.mark.parametrize("observed", [None, {}, {"exit_code": 0}, {"exit_code": None}])
def test_a_record_with_no_observed_failure_never_runs(tmp_path, monkeypatch, observed):
    _write(tmp_path, ASK, ef.RECORD_FILE, {"kind": "criterion", "how": "`python3 -c pass`", "observed": observed})
    monkeypatch.setattr(ef, "run_recorded_falsifier", lambda *a, **k: pytest.fail("ran"))
    engine, criterion = _apply(tmp_path, _review())
    assert (engine["status"], criterion["status"]) == ("indeterminate", "indeterminate")


def test_an_undecided_run_above_xs_names_the_hand_close(tmp_path, step_emitted):
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_summary

    engine = _apply(tmp_path, _review(), plan="docs/plans/p.md")[0]
    assert "stamp-implemented --plan docs/plans/p.md" in engine_run_summary(engine)["next"]
    assert "next" not in _apply(tmp_path, _review(), xs=True)[0]


@pytest.mark.parametrize("status, owed", [("fail", True), ("indeterminate", True), ("pass", False), ("not_possible", False)])
def test_a_failed_or_undecided_job_result_is_run_again(status, owed):
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_owed

    assert engine_run_owed({"inputs": {"engine_run": {"status": status}}}) is owed
    assert engine_run_owed({"inputs": {}}) is True
