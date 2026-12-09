"""The emitted engine-ask script runs belt providers natively and carries no research-belt gate step."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _compose_default, _plugin

pytestmark = pytest.mark.spawns_process

_SCRIPT_TOKENS = ("_beltGate", "dispatch.research_belt_gate", "relay_unparseable")


def test_the_default_emitted_script_runs_belt_providers_natively_with_no_gate_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose_default(monkeypatch, [_plugin(tmp_path, "alpha-plug")])

    assert "_beltLeg('pre-planning'" in script and "_beltLeg('end-of-run'" in script
    for token in _SCRIPT_TOKENS:
        assert token not in script, token
    start = script.index("let _beltBasis")
    end = script.index("\n}\n", script.index("async function _beltLeg")) + 3
    helpers = script[start:end]
    assert "async function _beltLeg" in helpers and "agent(" in helpers
    for token in ("engineOp", "coordinator:op-relay", *_SCRIPT_TOKENS):
        assert token not in helpers, token
