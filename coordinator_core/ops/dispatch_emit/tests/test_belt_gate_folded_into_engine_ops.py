"""The emitted engine-ask script runs belt providers natively and calls the belt gate only to publish staged bases."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _compose_default, _plugin

pytestmark = pytest.mark.spawns_process

_SCRIPT_TOKENS = ("_beltGate", "relay_unparseable")


def test_the_default_emitted_script_runs_belt_providers_natively_with_no_gate_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose_default(monkeypatch, [_plugin(tmp_path, "alpha-plug")])

    assert "_beltLeg('pre-planning'" in script and "_beltLeg('end-of-run'" in script
    for token in _SCRIPT_TOKENS:
        assert token not in script, token
    gate_calls = [ln for ln in script.splitlines() if "dispatch.research_belt_gate" in ln]
    assert len(gate_calls) == 1 and "publish_staged" in gate_calls[0]
    start = script.index("let _beltBasis")
    end = script.index("\n}\n", script.index("async function _beltLeg")) + 3
    helpers = script[start:end]
    assert "async function _beltLeg" in helpers and "agent(" in helpers
    for token in ("engineOp", "coordinator:op-relay", "dispatch.research_belt_gate", *_SCRIPT_TOKENS):
        assert token not in helpers, token
