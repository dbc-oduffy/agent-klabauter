"""Counts that pin the warm compose's repeated work: one EM-family resolution per compose, one hoist per script shape,
one delivery compaction per raw submit."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose as ac
from coordinator_core.ops.dispatch_emit import ask_staged_prompts as staged
from coordinator_core.ops.dispatch_emit import em_family, op


def _script(run_id: str, stem: str, baton_id: str, staged: str) -> str:
    return (
        f"const _runId = '{run_id}';\n"
        f"// description: Plan from accepted sizing {stem}.\n"
        f'const _reply = {{"baton": {{"id": "{baton_id}", "path": "state/handoffs/{stem}.md"}}}};\n'
        f"const _next = _readStagedPrompt('{staged}');\n"
    )


@pytest.fixture
def hoist_calls(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(ac, "_hoist_stage_passes", lambda script: calls.append(script) or script + "// hoisted\n")
    monkeypatch.setattr(ac, "_STAGE_MEMO", {})
    return calls


def _hoist(script: str, run_id: str, stem: str, baton_id: str):
    values = (run_id, "sess-1", None, f"state/sizings/{stem}.yaml", f"scratch/warp/{run_id}.mjs", "/repo")
    token = ac._RUN_VALUES.set(values + (stem,))
    gate = ac._COMPOSED_GATE_BATON.set((None, baton_id, f"state/handoffs/{stem}.md"))
    try:
        return ac._hoist_stage(script)
    finally:
        ac._COMPOSED_GATE_BATON.reset(gate)
        ac._RUN_VALUES.reset(token)


def test_second_compose_of_one_shape_with_new_run_values_runs_no_hoist_passes(hoist_calls):
    first = _hoist(_script("warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1", "p-" + "a" * 16), "warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1")
    assert len(hoist_calls) == 1
    second_in = _script("warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c", "p-" + "b" * 16)
    second = _hoist(second_in, "warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c")
    assert len(hoist_calls) == 1, "a new run id, sizing stem, baton and staged-body name is a memo hit"
    assert second == second_in + "// hoisted\n"
    assert "aaaaaa111111" not in second and "p-" + "a" * 16 not in second
    assert first.endswith("// hoisted\n")


def test_a_script_of_another_shape_still_runs_the_hoist(hoist_calls):
    _hoist(_script("warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1", "p-" + "a" * 16), "warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1")
    other = _script("warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c", "p-" + "b" * 16) + "const _extra = 1;\n"
    _hoist(other, "warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c")
    assert len(hoist_calls) == 2


def test_two_staged_names_that_coincide_in_one_run_and_not_in_another_do_not_share_a_hoist(hoist_calls):
    same = _script("warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1", "p-" + "a" * 16) + "const _two = _readStagedPrompt('p-" + "a" * 16 + "');\n"
    differ = _script("warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c", "p-" + "b" * 16) + "const _two = _readStagedPrompt('p-" + "c" * 16 + "');\n"
    _hoist(same, "warp-run-aaaaaa111111", "2026-12-22-probe-2", "hnd-probe-2-1f1bd1")
    _hoist(differ, "warp-run-bbbbbb222222", "2026-12-23-probe-3", "hnd-probe-3-30d10c")
    assert len(hoist_calls) == 2


def _probe():
    path = Path(__file__).resolve().parents[4] / "scripts" / "measure_submit_path_cpu.py"
    spec = importlib.util.spec_from_file_location("measure_submit_path_cpu", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_raw_submit_whose_agent_types_are_rewritten_compacts_once(tmp_path, monkeypatch):
    probe = _probe()
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", probe.SESSION_ID)
    monkeypatch.setattr(ac, "_read_plan_blitz", lambda: probe.BLITZ_STUB)
    monkeypatch.setattr(op, "resolve_script_agent_types", lambda script, **kw: (script + "log('swapped');\n", None))
    root = probe.build_repo(tmp_path / "repo", foreign_runs=0)
    probe.write_plan(root, "# plan\n")
    staged.compact_delivered.cache_clear()
    row = probe.run_submit(root, "raw", "", run=1, plan_text_new=False, raw_only=True)[0]
    assert row["answered_in_place"], row
    assert staged.compact_delivered.cache_info().misses == 1, "compose measures the bytes the writer delivers"


def test_delivered_size_measures_the_written_form_only_inside_measured_as():
    text = "const a = 1;\n"
    plain = staged.delivered_size(text)
    bound = staged.measured_as(lambda s: s + "const longer = 2;\n", lambda: str(staged.delivered_size(text)))()
    assert int(bound) > plain
    assert staged.delivered_size(text) == plain


def test_em_family_resolves_once_per_scope_and_not_across_scopes(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(em_family, "_resolve_em_family", lambda root: calls.append(root) or "claude")
    with em_family.family_scope():
        assert [em_family.em_family("/r") for _ in range(50)] == ["claude"] * 50
        with em_family.family_scope():
            assert em_family.em_family("/r") == "claude"
        assert em_family.em_family("/other") == "claude"
    assert calls == ["/r", "/other"]
    assert em_family.em_family("/r") == "claude"
    assert len(calls) == 3, "outside a scope every call resolves"
