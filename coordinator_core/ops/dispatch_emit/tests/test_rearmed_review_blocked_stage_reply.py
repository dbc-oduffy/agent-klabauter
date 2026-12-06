"""A re-armed review_blocked refire relays its already-staged and parked stage replies through every typed stage_reply slot."""

from __future__ import annotations

import jsonschema
import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import reply_sidecar as rs

_HANDLE = {"path": "state/warp/run1/manifest.json", "sha256": "a" * 64, "bytes": 10}

_SLOTS = {
    "gate": ask_compose._GATE_STAGED_SCHEMA["properties"]["stage_reply"],
    "plan": ask_compose._PLAN_STAGED_SCHEMA["properties"]["stage_reply"],
    "revise": ask_compose._REVISE_STAGED_SCHEMA["properties"]["stage_reply"],
    "replan": ask_compose._REPLAN_STAGED_SCHEMA["properties"]["stage_reply"],
    "blitz_read": ask_compose._BLITZ_STAGE_READ_SCHEMA["properties"]["stage_reply"],
}


def _untyped(node: dict, path: str = "stage_reply") -> list[str]:
    """Property paths whose schema node declares no `type`: a strict structured-output slot drops them."""
    found = []
    for name, sub in (node.get("properties") or {}).items():
        if "type" not in sub and "anyOf" not in sub:
            found.append(f"{path}.{name}")
        found += _untyped(sub, f"{path}.{name}")
    items = node.get("items")
    if isinstance(items, dict):
        if "type" not in items and "anyOf" not in items:
            found.append(f"{path}[]")
        found += _untyped(items, f"{path}[]")
    return found


@pytest.mark.parametrize("slot", sorted(_SLOTS))
def test_every_stage_reply_slot_types_each_member(slot: str) -> None:
    assert _untyped(_SLOTS[slot]) == []


@pytest.mark.parametrize("slot", sorted(_SLOTS))
def test_refire_already_staged_reply_validates_in_the_slot(slot: str) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt as asr

    schema = _SLOTS[slot]
    jsonschema.validate({"manifest_handle": _HANDLE, asr.ALREADY_STAGED_KEY: True}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": _HANDLE, asr.ALREADY_STAGED_KEY: False}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": _HANDLE, asr.ALREADY_STAGED_KEY: "yes"}, schema)


@pytest.mark.parametrize("slot", sorted(_SLOTS))
def test_refire_parked_reply_validates_in_the_slot(slot: str) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit import ask_stage

    schema = _SLOTS[slot]
    for parked in (ac.STOP_AFTER_PLAN, ask_stage.STAGE_WAIT_PARKED):
        jsonschema.validate({ac.PARKED_REPLY_KEY: parked, "plan_path": None}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({ac.PARKED_REPLY_KEY: "elsewhere", "plan_path": None}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({ac.PARKED_REPLY_KEY: 3, "plan_path": None}, schema)


def test_the_slot_shares_the_one_stage_reply_schema() -> None:
    props = rs.STAGE_REPLY_SCHEMA["properties"]
    assert props["already_staged"]["type"] == "boolean"
    assert props["parked"]["type"] == "string"
    assert _SLOTS["gate"]["properties"] == props
