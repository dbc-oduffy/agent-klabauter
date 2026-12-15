"""A scope-drifted staged halt is committed with a scope_drift flag, never failed; the flag keeps '<ExcType>: <message>'."""
import pytest

from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401  (fixture)
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ops.workflow_fire.tests import test_fire_wait

CAUSE_CAP = 300


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("damage", ["scope", "scope-caught"])
def test_scope_drift_is_flagged_not_failed(repo, tmp_path, monkeypatch, damage):  # noqa: F811
    journaled = []
    original = headless._journal_event

    def capture(event):
        shaped = original(event)
        journaled.append(shaped)
        return shaped

    monkeypatch.setattr(headless, "_journal_event", capture)
    # The wrapped fixture asserts the committed outcome and its scope_drift flag (check and cause).
    test_fire_wait.test_staged_product_refusal_dispatches_only_verified_halt(repo, tmp_path, monkeypatch, damage)

    assert not [event for event in journaled
                if event.get("type") == "failed" and "FinalizerRefused" in str(event.get("error", ""))], journaled
    assert not [event for event in journaled
                if event.get("type") == "agent-response" and "halt-scope-pin" in str(event.get("error", ""))]


def test_verify_halt_contract_scope_drift_is_a_flag_not_a_refusal(monkeypatch):
    from coordinator_core.ops.workflow_fire import finalizer

    binding = {"depth": 1}
    monkeypatch.setattr(headless, "_is_staged_commit_binding", lambda *args: True)

    def drifted(*args, **kwargs):
        raise finalizer.FinalizerRefused("x" * 400)

    monkeypatch.setattr(finalizer, "verify_contract", drifted)
    refused, drift = headless.verify_halt_contract({"binding": binding}, ".", None, binding, {}, None, binding)
    assert refused is None
    assert drift["check"] == "verify_contract"
    exc_name, sep, message = drift["cause"].partition(": ")
    assert sep and exc_name == "FinalizerRefused" and message
    assert len(drift["cause"]) <= CAUSE_CAP


def test_verify_halt_contract_drift_does_not_mask_root_pin_refusal(monkeypatch):
    from coordinator_core.ops.workflow_fire import finalizer

    binding = {"depth": 1}
    monkeypatch.setattr(headless, "_is_staged_commit_binding", lambda *args: True)
    monkeypatch.setattr(finalizer, "verify_contract", lambda *a, **k: (_ for _ in ()).throw(ValueError("drift")))
    assert headless.verify_halt_contract(
        {"binding": binding}, ".", {"script_path": "p"}, binding, {}, None, binding) == ('halt-root-pin', None)


def test_verify_halt_contract_still_refuses_when_staged_binding_differs(monkeypatch):
    monkeypatch.setattr(headless, "_is_staged_commit_binding", lambda *args: False)
    assert headless.verify_halt_contract({"binding": {}}, ".", None, {}, {}, None, {}) == ('halt-staged-binding', None)
