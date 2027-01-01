"""Ratchet: every ask composition shape from the probe stays at or under ASK_SCRIPT_CEILING_BYTES (90% of the runner cap).

Shapes come from `all_shape_bytes()` as the single source.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, interpreter_pin, prompt_fragments
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.benchmarks.ask_script_bytes_probe import ALL_SHAPE_NAMES, all_shape_bytes
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES, cap_refusal
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

# Resolved at import, before the per-test home quarantine hides the real plugin install.
_PLUGIN_ROOT = resolve_plugin_root()


def ratchet_breaches(table: dict) -> dict[str, int]:
    """Shapes in an `all_shape_bytes()` table whose size is over its ceiling, name -> bytes."""
    return {name: n for name, n in table["shapes"].items() if n > table["ceiling"]}


@pytest.fixture(scope="module")
def table(tmp_path_factory) -> dict:
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    with pytest.MonkeyPatch.context() as mp:
        # trap: a module's fixture runs before each test gets a home of its own.
        mp.setattr(interpreter_pin, "_capability_cache_path", lambda: tmp_path_factory.getbasetemp() / "capable.json")
        return all_shape_bytes(_PLUGIN_ROOT)


def test_table_names_every_shape_and_its_max(table: dict) -> None:
    assert tuple(table["shapes"]) == ALL_SHAPE_NAMES
    assert table["max_bytes"] == max(table["shapes"].values())
    assert table["ceiling"] == ASK_SCRIPT_CEILING_BYTES
    assert table["margin"] == table["ceiling"] - table["max_bytes"]


def breach_message(shape: str, n: int) -> str:
    """Failure text for a shape over the shared ceiling; the ready-restage shape names its largest inlined component."""
    if shape != "plan_blitz_ready_restage":
        return f"{shape} is {n} bytes; ceiling is {ASK_SCRIPT_CEILING_BYTES}"
    from coordinator_core.benchmarks.ask_script_bytes_probe import ready_restage_table

    components = [(c["name"], c["bytes"]) for c in ready_restage_table()["components"]]
    return cap_refusal(n, ASK_SCRIPT_CEILING_BYTES, components)


def test_ready_restage_shape_is_in_the_ratchet_table(table: dict) -> None:
    assert "plan_blitz_ready_restage" in ALL_SHAPE_NAMES
    assert "plan_blitz_ready_restage" in table["shapes"]


@pytest.mark.parametrize("shape", ALL_SHAPE_NAMES)
def test_shape_stays_under_ninety_percent_of_the_runner_cap(table: dict, shape: str) -> None:
    n = table["shapes"][shape]
    # An unhoisted objective shape is the literal-text form only composer tests compose (production hoists); it keeps the runner cap, not the 90% headroom.
    unhoisted = shape.startswith("objective_") and not shape.endswith("_hoisted")
    if unhoisted:
        cap = ask_compose._emit._WORKFLOW_SCRIPT_BYTE_CAP
        assert n <= cap, f"{shape} is {n} bytes; ceiling is {cap}"
    elif n > ASK_SCRIPT_CEILING_BYTES:
        pytest.fail(breach_message(shape, n))


def test_ready_restage_breach_message_names_the_largest_component() -> None:
    msg = breach_message("plan_blitz_ready_restage", ASK_SCRIPT_CEILING_BYTES + 1)
    assert f"{ASK_SCRIPT_CEILING_BYTES + 1} bytes" in msg
    assert "largest inlined component" in msg


def test_ratchet_check_reports_a_shape_padded_past_the_ceiling(table: dict) -> None:
    ceiling = table["ceiling"]
    padded = {**table, "shapes": {**table["shapes"], "bare": ceiling + 1}}
    assert ratchet_breaches(padded)["bare"] == ceiling + 1


def test_ratchet_check_accepts_a_shape_exactly_at_the_ceiling(table: dict) -> None:
    ceiling = table["ceiling"]
    at_ceiling = {"shapes": {"bare": ceiling}, "ceiling": ceiling}
    assert ratchet_breaches(at_ceiling) == {}


_RUN_IDS = ("ask-aaaaaaaaaaaa", "warp-2026-12-04-x-5a693c-20261204T125259-8665e8", "ask-20261204T130940-a315d2")


@pytest.mark.parametrize("run_id", _RUN_IDS)
def test_memoised_hoist_never_splits_a_slot_marker_in_staged_prompt_paths(monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})

    def compose() -> str:
        return ask_compose.compose_ask_script(
            repo_root="/repo", prompt="p", sizing_rel=None, run_id=run_id, session_id="sess-1", staged_out={}, **REVIEW_KW
        )

    fresh, memo_hit = compose(), compose()
    assert "\u2063" not in fresh and "\u2063" not in memo_hit
    assert fresh == memo_hit
    assert "/prompts/" in fresh


def test_prose_like_keeps_a_command_flag_inline_and_stages_sentence_prose() -> None:
    assert ask_compose._prose_like("Read the whole file and report back to the lead.")
    assert not ask_compose._prose_like("run the tool with --flag value and then exit")
