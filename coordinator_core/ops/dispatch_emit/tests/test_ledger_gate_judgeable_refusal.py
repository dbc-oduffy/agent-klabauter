"""`_ledger_gate` refuses `ledger-row-judgeable` for omitted rows recorded before the reopen closed."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import land_refusal_registry as reg
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl

_JUDGEABLE = {"id": "R2", "reason": rl.JUDGEABLE_REASON, "judgeable": True}
_UNJUDGED = {"id": "R3", "reason": rl.UNJUDGED_REASON}


def test_every_failure_judgeable_refuses_typed_with_ids() -> None:
    out = tcl._judgeable_refusal([_JUDGEABLE, {**_JUDGEABLE, "id": "R4"}])
    assert out["refused"] == "ledger-row-judgeable"
    assert out["judgeable_ids"] == ["R2", "R4"]
    assert rl.UNJUDGED_REASON not in out["error"]


def test_a_given_judge_call_is_quoted_in_the_error() -> None:
    call = 'Workflow({name: "x", args: {"sizing": "s.yaml"}})'
    assert call in tcl._judgeable_refusal([_JUDGEABLE], judge_call=call)["error"]
    assert call not in tcl._judgeable_refusal([_JUDGEABLE])["error"]


def test_a_mixed_failure_set_is_not_a_judgeable_refusal() -> None:
    assert tcl._judgeable_refusal([_JUDGEABLE, _UNJUDGED]) is None
    assert tcl._judgeable_refusal([_UNJUDGED]) is None
    assert tcl._judgeable_refusal([]) is None


def test_the_unmet_message_drops_judgeable_ids() -> None:
    message = tcl._unmet_message([_JUDGEABLE, _UNJUDGED])
    assert "R3" in message and "R2" not in message


def test_the_refusal_is_registered() -> None:
    assert "ledger-row-judgeable" in reg._CLASSES
