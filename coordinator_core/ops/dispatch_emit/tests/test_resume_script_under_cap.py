"""Measure the delivered size of a resume with carried revise notes."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT, _padded_plan_blitz_text

_RUNNER_CAP = 524288


@pytest.fixture
def _refire_inputs(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    token = ask_compose._STAGE_FLOOR.set(600)
    yield
    ask_compose._STAGE_FLOOR.reset(token)


def _refire_compose(root, sink):
    from coordinator_core.benchmarks.ask_script_bytes_probe import REFIRE_PRIOR_RUN_IDS, refire_notes

    _write_sizing(root)
    return ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out=sink,
        launcher_child=True, chain_hop=True, in_run_commit=True, restore_evicted_run=True,
        carried_notes=refire_notes(24), prior_run_ids=REFIRE_PRIOR_RUN_IDS,
    )


def test_a_refire_with_revise_notes_composes_under_the_runner_cap_and_a_tighter_cap_stages_more(
    _refire_inputs, monkeypatch, tmp_path
):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _RUNNER_CAP)
    first: dict = {}
    base = len(_refire_compose(tmp_path / "a", first).encode("utf-8"))
    assert base <= _RUNNER_CAP

    tight = base - 1
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", tight)
    second: dict = {}
    script = _refire_compose(tmp_path / "b", second)
    assert len(script.encode("utf-8")) <= tight
    assert len(second) > len(first)

    with pytest.raises(ask_compose.AskComposeRefused):
        _refire_compose(tmp_path / "c", None)


def test_the_cap_binds_the_delivered_script_not_the_portable_form(_refire_inputs, monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    with monkeypatch.context() as baseline:
        baseline.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
        base = len(_refire_compose(tmp_path / "a", {}).encode("utf-8"))
    growth = 3000
    monkeypatch.setattr(ask_staged_prompts, "bind_script_literals", lambda js: js + "\n// " + "x" * growth)
    cap = base + growth // 3
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    script = _refire_compose(tmp_path / "b", {})
    assert len(ask_staged_prompts.deliver_script(script).encode("utf-8")) <= cap


def test_large_carried_requirements_stay_in_the_run_prompt_file(_refire_inputs, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script

    body = "\n".join(f"Requirement paragraph {i:04}: " + "x" * 110 for i in range(1100))
    monkeypatch.setattr(ask_compose, "_revise_register_rows", lambda *args: [{"id": "R901", "text": body}])
    sink: dict = {}
    script = _refire_compose(tmp_path, sink)
    assert len(deliver_script(script).encode("utf-8")) <= _RUNNER_CAP
    assert "revise-requirements.md" in script and "R901" in script
    assert "Requirement paragraph 0000" not in script
    assert body.splitlines()[0] in sink["revise-requirements"]
    assert body.splitlines()[-1] in sink["revise-requirements"]
