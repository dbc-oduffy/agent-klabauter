"""workflow.revise stop_after="plan": records the park marker on the run, adds no row."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_FILE, STOP_AFTER_PLAN
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import REL, _bound, _rows, repo  # noqa: F401


def _marker(repo, run_id):
    return json.loads((rl.run_dir(repo, run_id) / STOP_AFTER_FILE).read_text(encoding="utf-8"))


def test_accepts_plan_writes_marker_and_replies(repo):
    _bound(repo, "run-one", ask="first ask")
    rows = _rows(repo)
    reply = rl._handler({"run_id": "run-one", "stop_after": "plan", "from": "em-1"}, repo_root=repo)
    assert reply["ok"] is True and reply["stop_after"] == "plan" and reply["item"] is None
    marker = _marker(repo, "run-one")
    assert marker["stop_after"] == STOP_AFTER_PLAN and marker["from"] == "em-1" and marker["at"]
    assert _rows(repo) == rows


def test_marker_from_is_null_without_a_sender(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", stop_after="plan")
    assert _marker(repo, "run-one")["from"] is None


def test_other_value_refuses_and_writes_nothing(repo):
    _bound(repo, "run-one", ask="first ask")
    reply = rl._handler({"run_id": "run-one", "stop_after": "stage"}, repo_root=repo)
    assert "error" in reply and "'plan'" in reply["error"]
    assert not (rl.run_dir(repo, "run-one") / STOP_AFTER_FILE).exists()


def test_not_emitted_run_refuses_and_writes_nothing(repo):
    with pytest.raises(rl.LedgerRefused, match="emit it first"):
        rl.revise(repo, "run-never", stop_after="plan")
    assert not rl.run_dir(repo, "run-never").exists()


def _size(repo, tshirt):
    """Rewrites the fixture sizing's recorded estimate, the one fact the XS stop refusal reads."""
    path = repo / REL
    path.write_text(path.read_text(encoding="utf-8").replace("tshirt: XS", f"tshirt: {tshirt}"), encoding="utf-8")


def _staged(repo, run_id="run-one", tshirt="M"):
    _size(repo, tshirt)
    _bound(repo, run_id, ask="first ask")
    (rl.run_dir(repo, run_id) / "manifest.json").write_text("{}", encoding="utf-8")


def test_staged_xs_run_refuses_stop_after_plan_and_writes_nothing(repo):
    _staged(repo, tshirt="XS")
    rows = _rows(repo)
    with pytest.raises(rl.LedgerRefused, match="recorded XS"):
        rl.revise(repo, "run-one", stop_after="plan")
    assert _successors(repo) == []
    assert not (rl.run_dir(repo, "run-one") / STOP_AFTER_FILE).exists()
    assert _rows(repo) == rows


def test_halted_xs_run_refuses_stop_after_plan_and_writes_nothing(repo):
    from coordinator_core.ops.dispatch_emit import halted_run

    _size(repo, "XS")
    _bound(repo, "run-one", ask="first ask")
    halted_run.write_halt_marker(rl.run_dir(repo, "run-one"), halted="stalled", sizing_rel=REL)
    with pytest.raises(rl.LedgerRefused, match="recorded XS"):
        rl.revise(repo, "run-one", stop_after="plan")
    assert not (rl.run_dir(repo, "run-one") / STOP_AFTER_FILE).exists()


def test_revise_of_a_sized_xs_halt_names_the_halts_own_clear_call(repo):
    from coordinator_core.ops.dispatch_emit import halted_run

    _size(repo, "XS")
    _bound(repo, "run-one", ask="first ask")
    halted_run.write_halt_marker(
        rl.run_dir(repo, "run-one"), halted="parked", sizing_rel=REL,
        next_action={"kind": "refire", "call": "Workflow({name: \"x\", args: {\"stop_after\": \"none\"}})"},
        extra={"sized_xs": True},
    )
    call = halted_run.read_strict(rl.run_dir(repo, "run-one"))["next_action"]["call"]
    reply = rl._handler({"run_id": "run-one", "verbatim": "also cover Windows"}, repo_root=repo)
    assert reply["next"]["call"] == call and '"stop_after": "none"' in call


def test_revise_of_a_plain_halt_keeps_its_named_refire_call(repo):
    from coordinator_core.ops.dispatch_emit import halted_run

    _size(repo, "M")
    _bound(repo, "run-one", ask="first ask")
    (rl.run_dir(repo, "run-one") / "ask.md").write_text("first ask\n", encoding="utf-8")
    halted_run.write_halt_marker(rl.run_dir(repo, "run-one"), halted="stalled", sizing_rel=REL)
    reply = rl._handler({"run_id": "run-one", "verbatim": "also cover Windows"}, repo_root=repo)
    assert '"resume_run_id": "run-one"' in reply["next"]["call"]


def test_live_unstaged_xs_run_still_accepts_stop_after_plan(repo):
    _size(repo, "XS")
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", stop_after="plan")
    assert _marker(repo, "run-one")["stop_after"] == STOP_AFTER_PLAN


def test_halted_m_run_still_accepts_stop_after_plan(repo):
    from coordinator_core.ops.dispatch_emit import halted_run

    _size(repo, "M")
    _bound(repo, "run-one", ask="first ask")
    halted_run.write_halt_marker(rl.run_dir(repo, "run-one"), halted="stalled", sizing_rel=REL)
    rl.revise(repo, "run-one", stop_after="plan")
    assert _marker(repo, "run-one")["stop_after"] == STOP_AFTER_PLAN


def _successors(repo, staged="run-one"):
    return sorted(
        d.name for d in rl.run_dir(repo, staged).parent.iterdir()
        if d.name != staged and (rl.read_run(d) or {}).get("resumed_from") == staged
    )


def test_staged_run_mints_one_parked_successor_and_is_untouched(repo):
    _staged(repo)
    (rl.run_dir(repo, "run-one") / "ask.md").write_text("first ask\n", encoding="utf-8")
    outcome: dict = {}
    rl.revise(repo, "run-one", stop_after="plan", sender="em-1", outcome=outcome)
    assert not (rl.run_dir(repo, "run-one") / STOP_AFTER_FILE).exists()
    (succ,) = _successors(repo)
    assert outcome["parked_successor"] == succ
    assert _marker(repo, succ)["stop_after"] == STOP_AFTER_PLAN and _marker(repo, succ)["from"] == "em-1"
    assert rl.read_run(rl.run_dir(repo, succ))["sizing_rel"]
    assert (rl.run_dir(repo, succ) / "ask.md").read_text(encoding="utf-8") == "first ask\n"
    assert not (rl.run_dir(repo, succ) / "manifest.json").exists()


def test_staged_run_repeat_returns_the_same_successor(repo):
    _staged(repo)
    first, second = {}, {}
    rl.revise(repo, "run-one", stop_after="plan", outcome=first)
    rl.revise(repo, "run-one", stop_after="plan", outcome=second)
    assert first["parked_successor"] == second["parked_successor"] and len(_successors(repo)) == 1


def test_staged_run_without_a_sizing_still_refuses_and_writes_nothing(repo):
    rl.start(repo, "run-bare")
    (rl.run_dir(repo, "run-bare") / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(rl.LedgerRefused, match="bound to no sizing"):
        rl.revise(repo, "run-bare", stop_after="plan")
    assert not (rl.run_dir(repo, "run-bare") / STOP_AFTER_FILE).exists()
    assert _successors(repo, "run-bare") == []


def test_repeat_is_idempotent(repo):
    _bound(repo, "run-one", ask="first ask")
    rows = _rows(repo)
    rl.revise(repo, "run-one", stop_after="plan")
    rl.revise(repo, "run-one", stop_after="plan")
    assert _marker(repo, "run-one")["stop_after"] == "plan"
    assert _rows(repo) == rows


def test_adds_no_register_row_and_satisfies_the_non_empty_precondition(repo):
    _bound(repo, "run-one", ask="first ask")
    ledger, _dir, added = rl.revise(repo, "run-one", stop_after="plan")
    assert added is None and len(_rows(repo)) == 1 and len(ledger.items) == 1


def test_empty_precondition_text_lists_stop_after(repo):
    _bound(repo, "run-one", ask="first ask")
    with pytest.raises(rl.LedgerRefused, match="stop_after"):
        rl.revise(repo, "run-one")
