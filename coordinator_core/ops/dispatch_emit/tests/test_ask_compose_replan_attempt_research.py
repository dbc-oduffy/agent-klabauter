"""compose_ask_script: a pull re-plans or patches; a pull repeating an earlier pull's blocking set dispatches research."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_RESEARCH
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.conftest import compose_ask_script


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


@pytest.fixture(autouse=True)
def _m_plus_arm(m_plus_known_arm):
    """Only a known M+ arm embeds plan-blitz, so every test here composes as an M+ re-fire."""


@pytest.fixture(autouse=True)
def _no_runner_byte_cap(monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)


def _script() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1",
        session_id=None, wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW,
    )


def _pulled_block() -> str:
    script = _script()
    return script[script.index("_pulledEntry = ") : script.index("if (!_planRel) { const _pulledPivot")]


def test_research_is_dispatched_on_a_repeated_blocking_set_not_on_a_count():
    block = _pulled_block()
    assert "_replanCapped = _pullRepeats() > 0;" in block
    assert "_pullAttempts" not in block


def test_below_the_cap_unsaveable_revises_and_other_pulls_patch():
    block = _pulled_block()
    gate = block.index("if (!_replanCapped) {")
    revise = block.index("if (_unsaveable) { _revised = await")
    patch = block.index("else { _revised = await")
    assert gate < revise < patch
    assert block.count("label: 'plan-revise'") == 1
    assert block.count("label: 'plan-patch'") == 1


def test_at_the_cap_no_further_reblitz_and_research_halt_carries_the_findings():
    script = _script()
    block = _pulled_block()
    assert "if (!_planRel && !_pullSplit && !_replanCapped) {" in block
    assert block.index("if (!_replanCapped) {") < block.index("await planBlitz(")
    start = script.index("if (_replanCapped && !_pullSplit && !_halted.next_action)")
    clause = script[start : script.index("\n", start)]
    assert f"halted: '{HALT_RESEARCH}'" in clause
    assert "fire: [_researchFire()]" in clause
    assert "blocking: _pullFindings" in clause
    fire = script[script.index("const _researchFire"): start]
    assert "JSON.stringify(_pullFindings ?? [])" in fire


_A = {"planPath": "p", "blocking": ["a", "b"]}


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
@pytest.mark.parametrize(
    "regate,pulled,capped",
    [
        ([], [dict(_A)], False),
        ([dict(_A)], [dict(_A)], True),
        ([{"planPath": "p", "blocking": ["b", "a"]}], [dict(_A)], True),
        ([{"planPath": "p", "blocking": ["c"]}], [dict(_A)], False),
        ([{"planPath": "other", "blocking": ["a", "b"]}], [dict(_A)], False),
        ([{"planPath": "p", "blocking": []}], [{"planPath": "p", "blocking": []}], False),
        ([dict(_A), dict(_A), dict(_A)], [dict(_A)], True),
    ],
)
def test_capped_only_when_an_earlier_pull_carried_the_same_blocking_set(regate, pulled, capped):
    block = _pulled_block()
    start = block.index("const _blockKey")
    decl = block[start : block.index("_pullFindings =", start)]
    js = (
        f"const _blitz = {json.dumps({'regate': {'pulled': regate}, 'pulled': pulled})};"
        "const _pulledEntry = _blitz.pulled[0];"
        f"{decl}\nconsole.log(JSON.stringify(_pullRepeats() > 0));"
    )
    out = subprocess.run(
        ["node", "-"], input=js, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    assert json.loads(out) is capped
