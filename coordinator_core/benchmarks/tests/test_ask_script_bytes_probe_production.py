"""`ask_script_bytes_probe --production`: every script production emits, its bytes against the ceiling less 8192, compose CPU, saved bodies and a restored environment."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.benchmarks import ask_script_bytes_probe as probe

# invariant: imported at collection, before the per-test home quarantine, because it resolves the plugin root at import.
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_raw_script_under_cap  # noqa: F401

_REQUIRED = (
    "bare", "relayed", "m_plus_parent", "m_plus_chain_child", "m_plus_em_brief", "standalone_m_plus",
    "m_plus_refire_1_notes", "m_plus_refire_24_notes",
    "launcher_child_refire_e56ee1_base", "launcher_child_refire_e56ee1_twin",
    "launcher_child_refire_c3fbf1_base", "launcher_child_refire_c3fbf1_twin",
    "split_production", "research_belt", "plan_blitz_ready_restage", "fresh_l_plan",
    "objective_xs_hoisted", "objective_s_hoisted", "objective_m_plus_hoisted",
)


@pytest.fixture(scope="module")
def production(tmp_path_factory) -> dict:
    """One `--production` run saved under a temp dir, with the state a compose reads captured before and after."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments

    watched = (
        (ask_compose, "compose_ask_script"), (prompt_fragments, "HOIST_ENABLED"), (emit, "_WORKFLOW_SCRIPT_BYTE_CAP"),
    )
    before = [getattr(m, n) for m, n in watched], os.environ.get("CLAUDE_PLUGIN_ROOT")
    out = tmp_path_factory.mktemp("production")
    result = probe.production_table(out=out)
    after = [getattr(m, n) for m, n in watched], os.environ.get("CLAUDE_PLUGIN_ROOT")
    return {"result": result, "out": out, "before": before, "after": after}


def test_every_production_shape_is_present_and_composed(production) -> None:
    shapes = production["result"]["shapes"]
    assert set(_REQUIRED) <= set(shapes)
    assert set(probe.PRODUCTION_SHAPES) == set(_REQUIRED)
    assert {n: s["error"] for n, s in shapes.items() if "error" in s} == {}


def test_target_is_the_imported_ceiling_less_8192_and_margin_is_against_it(production) -> None:
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES

    result = production["result"]
    assert result["ceiling"] == ASK_SCRIPT_CEILING_BYTES
    assert result["target"] == ASK_SCRIPT_CEILING_BYTES - 8192
    for name, row in result["shapes"].items():
        assert row["target"] == result["target"], name
        assert row["margin"] == row["target"] - row["bytes"], name
        assert row["bytes"] > 100_000, name
        assert row["margin"] >= 0, name


def test_cpu_is_a_median_of_five_for_relayed_and_standalone_and_a_profile_is_printed(production) -> None:
    shapes = production["result"]["shapes"]
    for name in probe.PRODUCTION_MEDIAN_SHAPES:
        samples = shapes[name]["compose_process_time_samples_s"]
        assert len(samples) == probe.PRODUCTION_CPU_SAMPLES, name
        assert sorted(samples)[len(samples) // 2] == shapes[name]["compose_process_time_s"] > 0, name
    profile = production["result"]["profile_standalone_m_plus"]
    assert len(profile) == probe.PRODUCTION_PROFILE_TOP
    assert [r["own_time_s"] for r in profile] == sorted((r["own_time_s"] for r in profile), reverse=True)


def test_out_saves_each_composed_script_and_its_staged_bodies(production) -> None:
    out = production["out"]
    for name in _REQUIRED:
        if name.endswith("_twin"):
            continue
        assert (out / name / "script.mjs").stat().st_size == production["result"]["shapes"][name]["raw_bytes"], name
    assert any((out / "relayed" / "staged").iterdir())


def test_the_environment_is_restored(production) -> None:
    assert production["after"] == production["before"]


def test_a_composer_that_fails_is_reported_as_an_error_row_and_the_environment_is_still_restored(monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    real = ask_compose.compose_ask_script
    monkeypatch.setattr(probe, "PRODUCTION_CPU_SAMPLES", 1)

    def refuse(*args, **kwargs):
        raise ask_compose.AskComposeRefused("probe refusal")

    monkeypatch.setattr(ask_compose, "compose_ask_script", refuse)
    monkeypatch.setattr(probe, "_padded_blitz_from", lambda _root: "")
    result = probe.production_table(plugin_root="unused")
    assert result["shapes"]["relayed"]["error"].startswith("AskComposeRefused")
    assert ask_compose.compose_ask_script is refuse
    monkeypatch.setattr(ask_compose, "compose_ask_script", real)


def test_main_prints_the_production_table_as_json(capsys, monkeypatch) -> None:
    monkeypatch.setattr(probe, "production_table", lambda out=None: {"ceiling": 1, "shapes": {}, "out": str(out)})
    assert probe.main(["--production", "--out", "somewhere"]) == 0
    assert json.loads(capsys.readouterr().out)["out"] == "somewhere"
