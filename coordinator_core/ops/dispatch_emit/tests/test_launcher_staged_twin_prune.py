"""The staged twin writer drops marked planning regions only when the twin carries a string-arm resume block."""

from __future__ import annotations

import hashlib

import pytest

from coordinator_core.ops.dispatch_emit import launcher_staged_twin as twin
from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

RAW = b'{"rows":[{"id":"C1"}]}'
SHA = hashlib.sha256(RAW).hexdigest()
HANDLE = {"path": "state/warp/run1/manifest.json", "sha256": SHA, "bytes": len(RAW)}
OPEN, CLOSE, SLOT = nrc.PLANNING_REGION_OPEN, nrc.PLANNING_REGION_CLOSE, nrc.STAGED_INLINE_SLOT
BODY = "function planBlitz() { return 1; }\n"
PAIRED = f"head();\n{OPEN}\n{BODY}{CLOSE}\n{SLOT}\nconst _RUN_TOKEN = 1;\nreturn 1;\n"
RESUME = {"arm": "m_plus", "sizing_rel": "s.yaml", "plan_rel": None, "tshirt": None}


def _stage(root, text, resume, monkeypatch):
    monkeypatch.setattr(twin, "_resume_block", lambda _root, _run: resume)
    path = root / "scratch" / "warp" / "run1.workflow.mjs"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    rel = twin.ensure_twin(root, "state/warp/run1/manifest.json", RAW, HANDLE, max_bytes=524288, refuse=ValueError)
    return (root / rel).read_text(encoding="utf-8"), path


def test_string_arm_drops_the_region_and_keeps_slot_and_token_lines(tmp_path, monkeypatch):
    out, src = _stage(tmp_path, PAIRED, RESUME, monkeypatch)
    assert "planBlitz" not in out and OPEN not in out and CLOSE not in out
    assert "head();\n" in out and "const _RUN_TOKEN = 1;\nreturn 1;\n" in out
    assert "const _STAGED_INLINE = {" in out and SLOT not in out
    assert "planBlitz" in src.read_text(encoding="utf-8")


def test_second_call_is_idempotent(tmp_path, monkeypatch):
    first, _ = _stage(tmp_path, PAIRED, RESUME, monkeypatch)
    second, _ = _stage(tmp_path, PAIRED, RESUME, monkeypatch)
    assert first == second


@pytest.mark.parametrize(
    "resume", [None, {**RESUME, "arm": None}, {**RESUME, "arm": 3}], ids=["no-resume", "none-arm", "non-string-arm"]
)
def test_resume_without_a_string_arm_keeps_the_full_text(tmp_path, monkeypatch, resume):
    out, _ = _stage(tmp_path, PAIRED, resume, monkeypatch)
    assert "planBlitz" in out and OPEN in out and CLOSE in out


@pytest.mark.parametrize(
    "text",
    [
        f"a();\n{OPEN}\n{BODY}{SLOT}\n",
        f"a();\n{CLOSE}\n{SLOT}\n",
        f"{OPEN}\n{OPEN}\n{BODY}{CLOSE}\n{CLOSE}\n{SLOT}\n",
        f"{OPEN}\n{BODY}{CLOSE}\n{CLOSE}\n{SLOT}\n",
        f"{OPEN}\n{BODY}{SLOT}\n{CLOSE}\n",
    ],
    ids=["unpaired-open", "stray-close", "nested", "extra-close", "region-holds-slot"],
)
def test_malformed_markers_keep_the_full_text(tmp_path, monkeypatch, text):
    out, _ = _stage(tmp_path, text, RESUME, monkeypatch)
    assert "const _STAGED_INLINE = {" in out
    assert (OPEN in out) or (CLOSE in out)


def test_no_marker_keeps_the_text(tmp_path, monkeypatch):
    out, _ = _stage(tmp_path, f"a();\n{SLOT}\nb();\n", RESUME, monkeypatch)
    assert out.startswith("a();\n") and out.endswith("b();\n")


def test_two_regions_are_both_dropped(tmp_path, monkeypatch):
    text = f"a();\n{OPEN}\nx();\n{CLOSE}\nb();\n{OPEN}\ny();\n{CLOSE}\n{SLOT}\n"
    out, _ = _stage(tmp_path, text, RESUME, monkeypatch)
    assert "x();" not in out and "y();" not in out and "a();\nb();\n" in out


def test_a_composed_launcher_child_never_calls_planblitz_once_its_planning_regions_are_dropped():
    import re
    from pathlib import Path

    from coordinator_core.benchmarks import ask_script_bytes_probe as probe
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import bind_script_literals
    from coordinator_core.temp_layout import managed_temp_dir

    patches = probe._Patches()
    try:
        probe._fixture_stack(patches, _PLUGIN_ROOT)
        probe._mask_box_terms(patches)
        with managed_temp_dir("twin-prune-planblitz-") as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            probe._twin_plan(root, 4)
            script = ask_compose.compose_ask_script(
                repo_root=root.as_posix(), prompt=None, sizing_rel=probe.TWIN_SIZING_REL, run_id=probe.TWIN_RUN_ID,
                session_id=None, script_path="scratch/warp/x.mjs", staged_out={}, launcher_child=True, chain_hop=True,
                **probe._emit_kwargs(),
            )
    finally:
        patches.undo()
    lines = bind_script_literals(script).splitlines(keepends=True)
    pruned = twin._drop_planning_regions(lines)
    assert len(pruned) < len(lines)
    refs = [line for line in pruned if re.search(r"\bplanBlitz\b", line)]
    hoisted = [re.match(r"const (\w+)=\(_pp\)=>planBlitz\(", line) for line in refs]
    assert all(hoisted), "a planBlitz reference survives the prune outside the hoisted single-baton arrow"
    for match in hoisted:
        name = match.group(1)
        uses = [line for line in pruned if re.search(rf"\b{name}\(", line) and not line.startswith(f"const {name}=")]
        assert not uses, f"{name} is called outside a planning region"
