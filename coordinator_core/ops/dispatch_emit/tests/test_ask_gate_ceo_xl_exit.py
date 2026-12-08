"""ask_gate: an open XL exit takes the engine's recommended exit and gates past the room, in every mode."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401


@pytest.mark.parametrize("mode", ["ceo", "pm", "hands-on"])
def test_open_xl_exit_records_the_default_and_never_halts_room(repo, mode):  # noqa: F811
    (repo / ".git").mkdir()
    _put(repo, tshirt="XL", route="pm-decision", mode=mode)
    halt = gate(repo, REL).halt
    assert halt is None or halt["kind"] != "room"


def test_shape_and_goal_setting_stay_rooms(repo):  # noqa: F811
    (repo / ".git").mkdir()
    for route in ("shape", "goal-setting"):
        _put(repo, tshirt="XXL", route=route, mode="ceo")
        assert gate(repo, REL).halt["kind"] == "room"


def test_ceo_recorded_multi_session_exit_proceeds_past_the_room(repo):  # noqa: F811
    (repo / ".git").mkdir()
    _put(repo, tshirt="XL", route="pm-decision", mode="ceo", xl_exit="accept_multi_session")
    halt = gate(repo, REL).halt
    assert halt is None or halt["kind"] != "room"


def test_recorded_split_halts_with_kind_split_never_an_arm(repo):  # noqa: F811
    _put(repo, tshirt="XL", route="pm-decision", mode="ceo", xl_exit="split")
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "split"


@pytest.mark.parametrize("mode", ["ceo", "pm", "hands-on"])
def test_xl_exit_stage_opens_for_pm_decision_in_every_mode(repo, mode):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.ask_compose import _xl_exit_open

    _put(repo, tshirt="XL", route="pm-decision", mode=mode)
    assert _xl_exit_open(str(repo), REL) is True
