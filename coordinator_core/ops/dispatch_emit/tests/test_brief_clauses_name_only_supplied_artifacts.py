"""An engine command a brief clause names resolves, and no clause names an export the worker must hand-make."""

from __future__ import annotations

import importlib.util
import re

import pytest

from coordinator_core.ops.dispatch_emit import emit

SHA = "c" * 40
_CMD = re.compile(r"python3? -m (coordinator_core(?:\.\w+)+)")


def _clauses() -> dict:
    seam = emit.SeamLeg((), {}, (), {}, ())
    seam_js = "\n".join(
        emit._seam_leg_js(
            seam, None, plan_path=None, run_base_sha=SHA, js=emit._js_string_literal,
            head="", repo_flag="", sidecar_js="''", repo_root=None,
        )
    )
    return {
        "foreign_red": emit._foreign_red_clause(),
        "arm": emit._isolated_arm_build_clause(),
        "baseline_context": emit._baseline_context_clause(SHA, ["coordinator_core/x.py"]),
        "seam": seam_js,
    }


@pytest.mark.parametrize("name", ["foreign_red", "arm", "baseline_context", "seam"])
def test_no_clause_requires_an_export_the_worker_must_supply(name):
    text = _clauses()[name]
    assert "--base-export" not in text and "<run-base export>" not in text and "run-base export" not in text


@pytest.mark.parametrize("name", ["foreign_red", "arm", "baseline_context"])
def test_a_worker_rule_names_no_engine_command(name):
    assert not _CMD.findall(_clauses()[name])


def test_the_command_the_seam_leg_names_is_an_engine_module():
    modules = set(_CMD.findall(_clauses()["seam"]))
    assert modules, "the seam leg names no engine command"
    assert all(importlib.util.find_spec(module) for module in modules), modules
