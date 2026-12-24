"""compose_ask_script: an existing XS sizing with no writes gets one footprint leg ahead of the gate agent."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _compose(**over):
    kw = dict(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


@pytest.fixture
def arm(monkeypatch):
    def _set(value):
        monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: value)

    return _set


def test_xs_with_no_writes_composes_one_footprint_leg_before_the_gate(arm):
    arm("xs")
    script = _compose(writes=(), baton={"path": "state/handoffs/b.md", "deliverable_id": "dlv-1"})
    assert script.count("label: 'footprint'") == 1
    assert "writes: _writes" in script[script.index("label: 'footprint'") :]
    assert "_xsNoLeg" not in script and "_xsNoAgent" not in script
    assert "state/handoffs/b.md" in script[script.index("label: 'footprint'") - 2500 : script.index("label: 'footprint'")]
    assert "_writes = (Array.isArray(_fp?.writes)" in script
    assert "&& !_writes.length) { const _fp = await" in script


def test_xs_with_writes_composes_no_footprint_leg(arm):
    arm("xs")
    script = _compose(writes=["a.py"])
    assert "label: 'footprint'" not in script
    assert "_xsNoAgent(" in script


def test_non_xs_or_unknown_arm_composes_no_footprint_leg(arm):
    for value in ("m_plus", "s", None):
        arm(value)
        assert "label: 'footprint'" not in _compose(writes=())


def test_footprint_prompt_is_quoted_and_carries_the_shared_head(arm):
    arm("xs")
    script = _compose(writes=(), baton={"path": "state/handoffs/b.md", "deliverable_id": "dlv-1"})
    call = script[script.index("const _fp = await agent(") + len("const _fp = await agent(") :]
    call = call[: call.index("label: 'footprint'")]
    # The footprint prose is a JS string literal, never raw text spliced into the script.
    assert "'Read the XS sizing at " in call or '"Read the XS sizing at ' in call, call[:200]
    assert "_agentDefsClause()" in call or "_agentHead" in call, call[:200]
    if "_agentHead" in call:
        assert "const _agentHead" in script and "_agentDefsClause()" in script.split("const _agentHead", 1)[1].split("\n", 1)[0]
