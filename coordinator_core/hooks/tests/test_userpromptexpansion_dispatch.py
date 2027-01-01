"""hooks.userpromptexpansion_dispatch: verb routing, join order, per-leg fail-open, verb sets pinned to the legs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core import hooks
from coordinator_core.hooks import (
    group_em_autofire,
    handoff_segment_inject,
    mise_autofire,
    pickup_autofire,
    userpromptexpansion_dispatch as mod,
)
from coordinator_core.hooks.tests import _doe_script_parity as parity
from coordinator_core.ipc import dispatch_from_hook
from coordinator_core.warm.hook_http import FORWARDED_ENV_NAMES, payload_from_event

OP = "hooks.userpromptexpansion_dispatch"
STAMP = "[coordinator] "


def _event(verb: str) -> dict:
    return {"hook_event_name": "UserPromptExpansion", "command_name": verb, "command_args": "", "session_id": "s1"}


def _run_op(event: dict) -> dict:
    """The production doors (hook-run, warm hook_http) send the event's worktree as `_origin_worktree`."""
    hooks._eager_import_all()
    ev = {**event, "env": dict(os.environ)}
    return dispatch_from_hook(
        OP, {"payload": payload_from_event(ev, FORWARDED_ENV_NAMES)}, origin_worktree=str(Path(__file__).resolve().parents[3])
    )


@pytest.fixture
def legs(monkeypatch):
    calls: list[str] = []
    outputs: dict[str, object] = {}

    def make(name):
        def compute(payload):
            calls.append(name)
            out = outputs.get(name)
            if isinstance(out, BaseException):
                raise out
            return out

        return compute

    for module, name in (
        (pickup_autofire, "pickup-autofire"),
        (mise_autofire, "mise-autofire"),
        (handoff_segment_inject, "handoff-segment-inject"),
        (group_em_autofire, "group-em-autofire"),
    ):
        monkeypatch.setattr(module, "compute_context", make(name))
    return calls, outputs


def test_unmatched_verb_runs_no_leg_and_is_silent(legs):
    calls, _ = legs
    assert _run_op(_event("review")) == {}
    assert calls == []


def test_missing_command_name_is_silent(legs):
    calls, _ = legs
    assert _run_op({"hook_event_name": "UserPromptExpansion"}) == {}
    assert calls == []


@pytest.mark.parametrize(
    "verb,expected",
    [
        ("pickup", ["pickup-autofire"]),
        ("handoff", ["handoff-segment-inject"]),
        ("group-em", ["group-em-autofire"]),
        ("mise-en-place", ["pickup-autofire", "mise-autofire"]),
        ("coordinator:mise-en-place", ["pickup-autofire", "mise-autofire"]),
        ("/coordinator:pickup", ["pickup-autofire"]),
    ],
)
def test_verb_selects_its_legs(legs, verb, expected):
    calls, outputs = legs
    for name in expected:
        outputs[name] = "ctx-" + name
    env = _run_op(_event(verb))
    assert sorted(calls) == sorted(expected)
    assert env["hookSpecificOutput"]["hookEventName"] == "UserPromptExpansion"
    assert env["hookSpecificOutput"]["additionalContext"] == STAMP + "\n\n".join("ctx-" + n for n in expected)


def test_a_raising_leg_is_skipped_and_the_sibling_still_speaks(legs):
    _, outputs = legs
    outputs["pickup-autofire"] = RuntimeError("boom")
    outputs["mise-autofire"] = "mise-text"
    env = _run_op(_event("mise-en-place"))
    assert env["hookSpecificOutput"]["additionalContext"] == STAMP + "mise-text"


def test_blank_and_none_legs_emit_nothing(legs):
    _, outputs = legs
    outputs["pickup-autofire"] = "  \n"
    outputs["mise-autofire"] = None
    assert _run_op(_event("mise-en-place")) == {}


def test_a_single_failing_leg_is_silent(legs):
    _, outputs = legs
    outputs["handoff-segment-inject"] = RuntimeError("boom")
    assert _run_op(_event("handoff")) == {}


def test_leg_text_is_stripped(legs):
    _, outputs = legs
    outputs["group-em-autofire"] = "\n body \n"
    env = _run_op(_event("group-em"))
    assert env["hookSpecificOutput"]["additionalContext"] == STAMP + "body"


def test_registry_verbs_equal_each_legs_own_constants():
    by_id = {leg.leg_id: mod._leg_verbs(leg) for leg in mod.REGISTRY}
    assert by_id["pickup-autofire"] == frozenset(
        pickup_autofire._PICKUP_COMMAND_NAMES | pickup_autofire._BATON_GRAB_COMMAND_NAMES
    )
    assert by_id["mise-autofire"] == frozenset(mise_autofire._MISE_COMMAND_NAMES)
    assert by_id["handoff-segment-inject"] == frozenset(handoff_segment_inject._HANDOFF_COMMAND_NAMES)
    assert by_id["group-em-autofire"] == frozenset(group_em_autofire._GROUP_EM_COMMAND_NAMES)


def test_group_em_verb_is_disjoint_from_every_other_leg():
    verbs = {leg.leg_id: mod._leg_verbs(leg) for leg in mod.REGISTRY}
    group = verbs.pop("group-em-autofire")
    assert all(group.isdisjoint(other) for other in verbs.values())


def test_unmatched_verb_matches_the_doe_script_envelope(tmp_path):
    event = _event("review")
    assert _run_op(event) == parity.run_doe_script("userpromptexpansion-dispatch", event, cwd=tmp_path)
