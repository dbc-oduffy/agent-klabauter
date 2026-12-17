"""A halt-resume over a large lineage fits the runner cap and its staged bodies are hash-verified.

Pins the interface the staging change builds: `ask_staged_prompts.MANIFEST_FILE` (the flat `{name: sha256}`
JSON under `<record_dir>/prompts/`, name without `.md`), `ask_staged_prompts.verify(record_dir)` raising
`StagedBodyRefused(name, kind)` with kind `missing` or `changed`, and
`halt_resume_build.compose_only(root, run_id, out_dir)` returning `{bytes, staged, worker_scope}`.

The over-cap trigger is the resume record's `hoisted_fragments`: a resume's composed script plus the
`resume.json` it writes must stay under the runner cap however many fragments the compose hoisted.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, halt_resume_record as hrr, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import SIZING_REL, build_size_l_plan, isolate_launch_dirs
from coordinator_core.warm.caller_context import resolve_caller_context

_SMALL_FRAGMENTS = 10
_LARGE_FRAGMENTS = 345
_LARGE_TOTAL_CHARS = 187_781
_LARGEST_FRAGMENT_CHARS = 9_091
_DELTA_BUDGET = 4096
_BASE = "a" * 40
_PLUGIN_ROOT = resolve_caller_context().plugin_root

pytestmark = pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz is unreachable")


@pytest.fixture(autouse=True)
def _production_inputs(monkeypatch):
    """Hoisting on and the installed plugin's roster: the suite-wide fixtures strip both, and a real resume has them."""
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)


def _fragment_bodies(count: int) -> dict[str, str]:
    """`count` distinct hoisted prompt fragments in the c84474 shape: ~190 KB across 345, the largest ~9 KB."""
    if count == _LARGE_FRAGMENTS:
        total, largest = _LARGE_TOTAL_CHARS, _LARGEST_FRAGMENT_CHARS
    else:
        total, largest = count * (_LARGE_TOTAL_CHARS // _LARGE_FRAGMENTS), 1_000
    sizes = [largest] + [(total - largest) // (count - 1)] * (count - 1)
    bodies: dict[str, str] = {}
    for n, size in enumerate(sizes):
        seed = f"Hoisted prompt fragment {n}: keep every capability the incumbent has and its tests green. "
        text = (seed * (size // len(seed) + 1))[:size]
        bodies["p-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]] = text
    return bodies


def _stub_arm_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The size-L fixture sizing is not a gate-valid sizing object; the resume's gate and plan lookup are not under test."""
    from coordinator_core.ops.dispatch_emit import op, sizing_fire

    monkeypatch.setattr(op, "_gate_sizing_at_emit", lambda root, sizing_rel, writes: {})
    monkeypatch.setattr(sizing_fire, "resumable_plan", lambda *a, **k: None)


def _build_with_fragments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, fragments: int):
    """Run `halt_resume_build.build` over a size-L lineage whose compose hoists `fragments` extra prompt bodies."""
    from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb

    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / name
    root.mkdir()
    repo_root, _plan_rel, run_id = build_size_l_plan(root, rows=14, plan_bytes=14 * 5_000)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, i: None)
    halted_run.write_halt_marker(record_dir(repo_root, run_id), halted="criterion", sizing_rel=SIZING_REL, run_base_sha=_BASE)
    real_compose = ask_compose.compose_ask_script
    extra = _fragment_bodies(fragments)

    def hoisting_compose(*args, **kwargs):
        script = real_compose(*args, **kwargs)
        kwargs["staged_out"].update(extra)
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", hoisting_compose)
    _stub_arm_gate(monkeypatch)
    record = hrb.build(repo_root, run_id)
    assert record is not None and record["composed_script_rel"], f"resume build produced no script: {record}"
    rd = record_dir(repo_root, run_id)
    script_bytes = (repo_root / record["composed_script_rel"]).stat().st_size
    record_bytes = (rd / hrr.RESUME_FILE).stat().st_size
    return script_bytes, record_bytes


def test_resume_script_and_record_stay_under_the_cap_as_hoisted_fragments_grow(tmp_path, monkeypatch):
    small_script, small_record = _build_with_fragments(tmp_path, monkeypatch, "small", _SMALL_FRAGMENTS)
    large_script, large_record = _build_with_fragments(tmp_path, monkeypatch, "large", _LARGE_FRAGMENTS)
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert cap == 524288
    small, large = small_script + small_record, large_script + large_record
    assert small < cap and large < cap, (
        f"resume script + resume.json is {small} bytes at {_SMALL_FRAGMENTS} fragments, "
        f"{large} at {_LARGE_FRAGMENTS} (cap {cap}; record {large_record} bytes)"
    )
    assert abs(large_script - small_script) <= _DELTA_BUDGET, (
        f"resume script is {small_script} bytes at {_SMALL_FRAGMENTS} fragments and {large_script} at {_LARGE_FRAGMENTS}"
    )


def test_resume_record_carries_hashes_not_fragment_bodies(tmp_path, monkeypatch):
    _script, record_bytes = _build_with_fragments(tmp_path, monkeypatch, "large", _LARGE_FRAGMENTS)
    assert record_bytes < _LARGE_TOTAL_CHARS // 2, f"resume.json is {record_bytes} bytes: it still carries the fragment bodies"


def _staged_dir(tmp_path: Path, bodies: dict[str, str]) -> Path:
    """A record dir holding `prompts/<name>.md` for each body and a manifest of their sha256."""
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    rd = tmp_path / "rd"
    prompts = rd / asp.PROMPTS_DIR
    prompts.mkdir(parents=True)
    for name, text in bodies.items():
        (prompts / f"{name}.md").write_text(text, encoding="utf-8", newline="\n")
    manifest = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in bodies.items()}
    (prompts / asp.MANIFEST_FILE).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8", newline="\n")
    return rd


_BODIES = {"row-C1": "Body of row C1.\n", "row-C2": "Body of row C2.\n"}


def test_verify_accepts_untouched_staged_bodies(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    assert asp.MANIFEST_FILE == "manifest.json"
    assert asp.verify(_staged_dir(tmp_path, _BODIES)) is None


def test_verify_refuses_a_changed_body_by_name(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    rd = _staged_dir(tmp_path, _BODIES)
    (rd / asp.PROMPTS_DIR / "row-C2.md").write_text("Altered.\n", encoding="utf-8", newline="\n")
    with pytest.raises(asp.StagedBodyRefused) as exc:
        asp.verify(rd)
    assert (exc.value.name, exc.value.kind) == ("row-C2", "changed")


def test_verify_refuses_a_missing_body_by_name(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    rd = _staged_dir(tmp_path, _BODIES)
    os.remove(rd / asp.PROMPTS_DIR / "row-C1.md")
    with pytest.raises(asp.StagedBodyRefused) as exc:
        asp.verify(rd)
    assert (exc.value.name, exc.value.kind) == ("row-C1", "missing")


def test_compose_only_reports_bytes_staged_and_worker_scope_under_the_cap(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb

    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    repo_root, _plan_rel, run_id = build_size_l_plan(root, rows=60, plan_bytes=60 * 5_000)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, i: None)
    halted_run.write_halt_marker(record_dir(repo_root, run_id), halted="criterion", sizing_rel=SIZING_REL, run_base_sha=_BASE)
    out = tmp_path / "out"
    _stub_arm_gate(monkeypatch)
    result = hrb.compose_only(repo_root, run_id, out)
    assert set(result) >= {"bytes", "staged", "worker_scope"}
    assert 0 < result["bytes"] < emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert not record_dir(repo_root, run_id).joinpath("prompts").exists(), "compose_only writes only under out_dir"
