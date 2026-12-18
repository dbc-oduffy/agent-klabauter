"""A takeover fire of a minted launcher script resolves to the emitted child run's token and route."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.ops.dispatch_emit.requirements_ledger import RoutingUnresolved
from coordinator_core.ops.workflow_fire import op

CHILD = "ask-20261217T140651-76e41a"
OTHER = "ask-20261217T150000-aaaaaa"
PARENT = "ask-parent-20261217T140000-123456"
ROUTE = {"version": 1, "session_id": "original-em", "provider": "codex"}


def _launcher(tmp_path, name, children=None):
    script = tmp_path / "scratch" / "warp" / name
    script.parent.mkdir(parents=True, exist_ok=True)
    body = "export const meta = {};\n"
    if children is not None:
        body += "const CHILDREN = " + json.dumps([{"run_id": c, "sizing_rel": "s", "emit": {}} for c in children]) + ";\n"
    script.write_text(body, encoding="utf-8")
    return script


def _defaults(script, tmp_path, **params):
    plan = op._fire_plan({"script_path": str(script), **params}, tmp_path)
    return op._family_defaults(params, plan, tmp_path)


def _start(tmp_path, *runs):
    for run in runs:
        ledger.start(tmp_path, run, verified_em_route=ROUTE)


def test_resume_launcher_resolves_to_the_child_named_in_its_stem(tmp_path):
    _start(tmp_path, CHILD)
    script = _launcher(tmp_path, f"resume-{CHILD}-6b47d8.launcher.workflow.mjs")
    _, plan = _defaults(script, tmp_path)
    assert plan["run_id"] == CHILD
    assert plan["verified_em_route"]["provider"] == "codex"


def test_single_child_parent_launcher_resolves_to_its_child(tmp_path):
    _start(tmp_path, CHILD)
    script = _launcher(tmp_path, f"{PARENT}.launcher.workflow.mjs", [CHILD])
    _, plan = _defaults(script, tmp_path)
    assert plan["run_id"] == CHILD
    assert plan["verified_em_route"]["session_id"] == "original-em"


def test_multi_child_parent_launcher_resolves_to_the_claimed_child(tmp_path):
    _start(tmp_path, CHILD, OTHER)
    script = _launcher(tmp_path, f"{PARENT}.launcher.workflow.mjs", [CHILD, OTHER])
    _, plan = _defaults(script, tmp_path, run_id=OTHER)
    assert plan["run_id"] == OTHER


def test_multi_child_parent_launcher_without_a_claim_refuses_naming_launcher_and_children(tmp_path):
    _start(tmp_path, CHILD, OTHER)
    script = _launcher(tmp_path, f"{PARENT}.launcher.workflow.mjs", [CHILD, OTHER])
    with pytest.raises(RoutingUnresolved) as exc:
        _defaults(script, tmp_path)
    assert f"{PARENT}.launcher.workflow.mjs" in str(exc.value)
    assert CHILD in str(exc.value) and OTHER in str(exc.value)


def test_unreadable_parent_launcher_refuses(tmp_path):
    script = _launcher(tmp_path, f"{PARENT}.launcher.workflow.mjs")
    with pytest.raises(RoutingUnresolved, match="none readable"):
        _defaults(script, tmp_path)


def test_claimed_run_differing_from_the_launcher_child_still_refuses(tmp_path):
    _start(tmp_path, CHILD, OTHER)
    script = _launcher(tmp_path, f"resume-{CHILD}-6b47d8.launcher.workflow.mjs")
    with pytest.raises(RoutingUnresolved, match=f"Script belongs to issued run {CHILD}, not {OTHER}"):
        _defaults(script, tmp_path, run_id=OTHER)


def test_workflow_fire_op_fires_the_child_not_the_launcher(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import authority

    _start(tmp_path, CHILD)
    script = _launcher(tmp_path, f"resume-{CHILD}-6b47d8.launcher.workflow.mjs")
    calls = []
    monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **k: None)
    monkeypatch.setattr(op, "_fire_authorized", lambda *a, _plan, **k: calls.append(_plan) or {})
    assert op._workflow_fire({"script_path": str(script)}, tmp_path) == {}
    assert [(p["run_id"], p["backend"]) for p in calls] == [(CHILD, "codex")]


def test_backslash_launcher_path_names_the_same_child(tmp_path):
    script = _launcher(tmp_path, f"resume-{CHILD}-6b47d8.launcher.workflow.mjs")
    windows_form = str(script).replace("/", "\\")
    assert op._launcher_child(type(script)(windows_form), None) == CHILD
