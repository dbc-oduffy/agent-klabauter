"""The m_plus compositions production emits, parent and chain-hop child, stay under the runner cap with a grown plan-blitz.

Both are measured staged (`staged_out`, as `dispatch.emit` always passes) over a known m_plus sizing: that shape
carries the plan-blitz block and no in-run size stage. The unsized `_known_arm`-patched fixture in
test_ask_script_byte_headroom composes a script production never emits, so it is not the m_plus measure.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_plan_blitz import load_plan_blitz_text
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import bind_script_literals
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT, _padded_plan_blitz_text

_LIMIT = ASK_SCRIPT_CEILING_BYTES


@pytest.fixture
def _production_inputs(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def staged_m_plus(root: Path, **shape) -> tuple[str, dict]:
    """The production m_plus script (known sizing, `staged_out` sink) over the 279005-byte padded plan-blitz."""
    _write_sizing(root)
    assert ask_compose._known_arm(str(root), _SIZING_REL) == "m_plus"
    sink: dict = {}
    script = ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out=sink, **shape,
    )
    return script, sink


def test_a_known_m_plus_parent_carries_plan_blitz_under_the_cap(tmp_path, _production_inputs):
    script, sink = staged_m_plus(tmp_path)
    n = len(script.encode("utf-8"))
    assert sink, "the stager is on in production: a staged script holds at least one prompt pointer"
    assert "async function planBlitz(" in script
    assert n <= _LIMIT, f"m_plus parent is {n} bytes; limit is {_LIMIT} (shared ask ceiling)"


_TOUCH_POINTS = (
    "coordinator_core/ops/dispatch_emit/ask_compose.py",
    "coordinator_core/ops/dispatch_emit/ask_staged_prompts.py",
    "coordinator_core/ops/dispatch_emit/tests/test_m_plus_production_shapes_under_cap.py",
)


def _write_three_touch_point_sizing(root: Path) -> None:
    """The known m_plus sizing with a three-row requirement register, one row per touch point."""
    _write_sizing(root)
    path = root / _SIZING_REL
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["requirement_register"] = {
        "rows": [
            {"id": f"R{i}", "source_text": f"Change {tp} so the chained script stays under the cap.", "anchor": "relayed",
             "surface": "internal", "status": "open", "claimed_by": []}
            for i, tp in enumerate(_TOUCH_POINTS, 1)
        ]
    }
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def _bound_chain_child_bytes(root: Path, plan_blitz_text: str) -> tuple[str, int]:
    _write_three_touch_point_sizing(root)
    assert ask_compose._known_arm(str(root), _SIZING_REL) == "m_plus"
    script = ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=plan_blitz_text, staged_out={},
        launcher_child=True, chain_hop=True, in_run_commit=True,
    )
    return script, len(bind_script_literals(script).encode("utf-8"))


def test_an_m_plus_chain_hop_child_carries_plan_blitz_under_the_cap(tmp_path, _production_inputs):
    script, _ = staged_m_plus(tmp_path, launcher_child=True, chain_hop=True, in_run_commit=True)
    n = len(script.encode("utf-8"))
    assert "async function planBlitz(" in script
    assert n <= _LIMIT, f"m_plus chain child is {n} bytes; limit is {_LIMIT} (shared ask ceiling)"


def test_a_three_touch_point_m_plus_chain_hop_child_is_under_the_ceiling_on_bound_bytes(tmp_path, _production_inputs):
    """The figure the runner cap binds, over the padded plan-blitz floor."""
    script, n = _bound_chain_child_bytes(tmp_path, _padded_plan_blitz_text())
    assert "async function planBlitz(" in script
    assert n <= _LIMIT, f"padded m_plus chain child is {n} bound bytes; limit is {_LIMIT}"


def test_a_three_touch_point_m_plus_chain_hop_child_with_the_real_plan_blitz_is_under_the_ceiling(tmp_path, _production_inputs):
    """The plugin-root plan-blitz.mjs as read, unpadded."""
    script, n = _bound_chain_child_bytes(tmp_path, load_plan_blitz_text(_PLUGIN_ROOT))
    assert "async function planBlitz(" in script
    assert n <= _LIMIT, f"real-text m_plus chain child is {n} bound bytes; limit is {_LIMIT}"


def test_residual_window_refuses_an_unmatched_backtick_and_a_short_run_and_cuts_on_sentence_ends():
    sentence = "Run the scoped command `python -m pytest x` and report the result in full. "
    long_text = sentence * 8
    assert ask_compose._residual_window(long_text + "`", False, False) is None
    assert ask_compose._residual_window("Short one. Short two.", False, False) is None
    a, b = ask_compose._residual_window(long_text, True, True)
    assert 0 < a and b < len(long_text)
    assert long_text[:a].count("`") % 2 == 0 and long_text[:b].count("`") % 2 == 0
    assert ask_compose._residual_window(long_text, False, False) == (0, len(long_text))
