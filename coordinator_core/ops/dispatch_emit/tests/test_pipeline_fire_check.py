"""A manifest stage marked fire_check gets the fire's backend and halts the run before any scout."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script, compose_pipeline_script
from coordinator_core.ops.dispatch_emit.pipeline_contract import FIRE_BACKEND_MARK, PipelineEmitRefused, PipelineInputs
from coordinator_core.ops.dispatch_emit.pipeline_manifest import load_manifest, validate

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_node = pytest.mark.skipif(shutil.which("node") is None, reason="node absent")

GATE_SCHEMA = {
    "type": "object",
    "required": ["ok", "remedy"],
    "properties": {"ok": {"type": "boolean"}, "remedy": {"type": "array", "items": {"type": "string"}}},
}

_DRIVER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8').replace(/^export const meta/m, 'const meta');
const sc = JSON.parse(process.argv[3]);
const calls = [];
const agent = async (prompt, opts) => {
  const label = (opts && opts.label) || '';
  calls.push({ label, prompt });
  if (label === 'check') {
    const backend = (/Backend is (\S+?)\./.exec(prompt) || [])[1];
    if (sc.verdict === 'throw') throw new Error('check died');
    if (sc.verdict === 'none') return null;
    if (sc.verdict === 'nonbool') return { ok: 'yes', remedy: [] };
    if ((sc.refuse || []).includes(backend)) return { ok: false, remedy: sc.remedy === undefined ? ['use another backend'] : sc.remedy };
    return { ok: true, remedy: [] };
  }
  return 'digest';
};
const parallel = async (fns) => Promise.all(fns.map((f) => (typeof f === 'function' ? f() : f)));
const engineOp = sc.mode === 'engine' ? Object.assign(() => {}, sc.backend === undefined ? {} : { fireBackend: sc.backend }) : undefined;
const budget = sc.mode === 'budget' ? { total: 1, spent: () => 0, remaining: () => 1 } : undefined;
const run = new Function('agent', 'parallel', 'phase', 'log', 'engineOp', 'budget', 'return (async () => {' + src + '\n})();');
run(agent, parallel, () => {}, () => {}, engineOp, budget).then((ret) => {
  console.log(JSON.stringify({ ret, calls }));
}, (e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _stage(sid, **over):
    base = {
        "id": sid, "agent_type": "coordinator:research-scout", "model": "haiku",
        "template": "t.md", "output": "{{scratch_dir}}/" + sid + ".md", "fan_out": "none",
    }
    base.update(over)
    return base


def _check(**over):
    return _stage("check", template="t-check.md", fire_check=True, halts_unless="ok", schema=GATE_SCHEMA, **over)


def _scout(**over):
    base = {"depends_on": ["check"], "fan_out": {"over": "inputs.questions"}, "template": "t-scout.md"}
    return _stage("scout", **{**base, **over})


def _load(tmp_path: Path, stages: list[dict], pipeline="scouts", templates=None, doc_extra=None):
    root = tmp_path / "content" / "pipelines" / "dr"
    root.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1, "pipeline": pipeline,
        "inputs": {"brief": "required", "lists": {"questions": {"kind": "strings"}}}, "stages": stages,
        **(doc_extra or {}),
    }
    (root / f"{pipeline}.manifest.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    files = {"t.md": "work from {{brief}} in {{scratch_dir}}", "t-check.md": "Backend is {{fire_backend}}. Say ok.",
             "t-scout.md": "research {{item}} in {{scratch_dir}}", **(templates or {})}
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    return load_manifest(tmp_path / "content", pipeline)


def _inputs(**over):
    base = dict(brief="state/ask.md", subjects=(), scratch_dir="scratch/run", flags={}, lists={"questions": ("Q one?", "Q two?")})
    return PipelineInputs(**{**base, **over})


def _segment(tmp_path, stages, **kwargs):
    manifest = _load(tmp_path, stages, **kwargs)
    inputs = _inputs()
    return manifest, inputs, validate(manifest, inputs)


def _refusal(tmp_path, stages, **kwargs) -> str:
    with pytest.raises(PipelineEmitRefused) as caught:
        _segment(tmp_path, stages, **kwargs)
    return str(caught.value)


def _drive(script: str, tmp_path: Path, **scenario) -> dict:
    (tmp_path / "driver.js").write_text(_DRIVER, encoding="utf-8")
    (tmp_path / "script.js").write_text(script, encoding="utf-8")
    out = subprocess.run(
        ["node", str(tmp_path / "driver.js"), str(tmp_path / "script.js"), json.dumps(scenario)],
        capture_output=True, text=True, creationflags=_NOWIN,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _plain(tmp_path, **kwargs) -> str:
    manifest, inputs, schedule = _segment(tmp_path, [_check(), _scout()])
    return compose_pipeline_script(manifest, inputs, schedule, run_id="r1", agent_type_host=None, **kwargs)


def _scouts(run) -> list[str]:
    return [c["label"] for c in run["calls"] if c["label"].startswith("scout")]


def _check_prompt(run) -> str:
    return next(c["prompt"] for c in run["calls"] if c["label"] == "check")


@_node
def test_a_refusing_check_halts_before_any_scout_and_returns_the_remedy(tmp_path):
    run = _drive(_plain(tmp_path), tmp_path, mode="engine", backend="codex", refuse=["codex"])
    assert not _scouts(run)
    assert run["ret"]["halted"] == "scouts.check"
    assert run["ret"]["decision_required"] == ["use another backend"]


@_node
def test_a_refusing_check_in_a_research_leg_records_the_remedy_in_segment_halts(tmp_path):
    seg = _segment(tmp_path, [_check(), _scout()])
    script = compose_chain_script([seg], run_id="r1", agent_type_host=None, legs={"scouts": "leg"})
    run = _drive(script, tmp_path, mode="engine", backend="codex", refuse=["codex"])
    assert not _scouts(run)
    halt = run["ret"]["segment_halts"][0]
    assert halt["halted"] == "scouts.check" and halt["decision_required"] == ["use another backend"]


@_node
def test_a_passing_check_dispatches_every_scout(tmp_path):
    run = _drive(_plain(tmp_path), tmp_path, mode="engine", backend="claude", refuse=["codex"])
    assert _scouts(run) == ["scout:1", "scout:2"]
    assert not isinstance(run["ret"], dict)


@_node
@pytest.mark.parametrize("verdict, reason", [
    ("throw", "returned no verdict"), ("none", "returned no verdict"), ("nonbool", "returned no verdict"),
])
def test_a_check_with_no_boolean_verdict_halts_naming_the_stage_and_the_backend(tmp_path, verdict, reason):
    run = _drive(_plain(tmp_path), tmp_path, mode="engine", backend="grok", verdict=verdict)
    assert not _scouts(run)
    assert run["ret"]["decision_required"] == [f"stage check: fire backend grok {reason}"]


@_node
def test_a_refusal_with_an_empty_remedy_says_it_refused_without_a_reason(tmp_path):
    run = _drive(_plain(tmp_path), tmp_path, refuse=["agy"], remedy=[], mode="engine", backend="agy")
    assert not _scouts(run)
    assert run["ret"]["decision_required"] == ["stage check: fire backend agy refused without a reason"]


@_node
@pytest.mark.parametrize("scenario, expected", [
    ({"mode": "budget"}, "claude"),
    ({"mode": "engine", "backend": "mistral"}, "mistral"),
    ({"mode": "engine"}, "unknown"),
    ({"mode": "none"}, "unknown"),
])
def test_the_check_prompt_names_the_backend_the_script_resolved(tmp_path, scenario, expected):
    run = _drive(_plain(tmp_path), tmp_path, **scenario)
    assert f"Backend is {expected}." in _check_prompt(run)
    assert FIRE_BACKEND_MARK not in _check_prompt(run)


@_node
def test_a_rerun_script_still_runs_the_check(tmp_path):
    manifest, inputs, schedule = _segment(tmp_path, [_check(), _scout()])
    script = compose_pipeline_script(manifest, inputs, schedule, run_id="r1", agent_type_host=None, rerun_labels=("scout:2",))
    run = _drive(script, tmp_path, mode="engine", backend="claude")
    assert [c["label"] for c in run["calls"]].count("check") == 1
    assert _scouts(run) == ["scout:2"]
    halted = _drive(script, tmp_path, mode="engine", backend="codex", refuse=["codex"])
    assert not _scouts(halted) and halted["ret"]["halted"] == "scouts.check"


def test_a_manifest_with_no_fire_check_stage_emits_no_check_and_no_marker(tmp_path):
    manifest, inputs, schedule = _segment(tmp_path, [_stage("gate", halts_unless="ok", schema=GATE_SCHEMA), _scout(depends_on=["gate"])])
    script = compose_pipeline_script(manifest, inputs, schedule, run_id="r1", agent_type_host=None)
    assert "FIRE_BACKEND" not in script and FIRE_BACKEND_MARK not in script and "fire-backend" not in script


def test_the_pinned_const_is_declared_once_ahead_of_the_stages(tmp_path):
    script = _plain(tmp_path)
    decl = "const FIRE_BACKEND = typeof engineOp === 'function' ? (engineOp.fireBackend || 'unknown') : (typeof budget === 'object' && budget !== null && typeof budget.spent === 'function' ? 'claude' : 'unknown');"
    assert script.count(decl) == 1
    assert script.index(decl) < script.index("agent(")


def test_a_chain_declares_the_const_once_for_all_segments(tmp_path):
    first = _segment(tmp_path, [_check(), _scout()], pipeline="scouts")
    second = _segment(tmp_path, [_stage("work")], pipeline="other")
    script = compose_chain_script([first, second], run_id="r1", agent_type_host=None)
    assert script.count("const FIRE_BACKEND =") == 1


@pytest.mark.parametrize("stage, needle", [
    (_stage("check", template="t-check.md", fire_check=True, schema=GATE_SCHEMA), "fire_check needs halts_unless"),
    (_check(fan_out={"over": "inputs.questions"}), "not legal with a fan_out"),
    (_check(when={"flag": "go"}), "not legal with a when"),
    (_check(optional=True), "not legal with optional"),
    (_stage("check", template="t-validator.md", fire_check=True, halts_unless="ok", schema=GATE_SCHEMA), "{{validator}}"),
    (_stage("check", template="t-check.md", fire_check="yes", halts_unless="ok", schema=GATE_SCHEMA), "fire_check must be true or false"),
])
def test_a_fire_check_stage_that_could_be_skipped_is_refused_at_load(tmp_path, stage, needle):
    text = _refusal(
        tmp_path, [stage, _scout()],
        templates={"t-validator.md": "Backend is {{fire_backend}}. Run {{validator}}."},
        doc_extra={"inputs": {"brief": "required", "flags": {"go": [True, False]}, "lists": {"questions": {"kind": "strings"}}}},
    )
    assert needle in text


def test_a_second_fire_check_stage_is_refused(tmp_path):
    second = _stage("check2", template="t-check.md", fire_check=True, halts_unless="ok", schema=GATE_SCHEMA, depends_on=["check"])
    text = _refusal(tmp_path, [_check(), second, _scout(depends_on=["check2"])])
    assert "'check2'" in text and "already carries it" in text and "'check'" in text


def test_the_placeholder_is_refused_in_any_other_template_and_in_every_output(tmp_path):
    text = _refusal(
        tmp_path, [_check(), _stage("plain", template="t-plain.md", depends_on=["check"]), _scout()],
        templates={"t-plain.md": "backend {{fire_backend}}"},
    )
    assert "stage 'plain' template" in text and "legal only in the template of the fire_check stage" in text
    out = _refusal(tmp_path, [_check(output="{{scratch_dir}}/{{fire_backend}}.md"), _scout()])
    assert "stage 'check' output" in out


def test_a_fire_check_sharing_a_level_with_another_stage_is_refused_naming_both(tmp_path):
    text = _refusal(tmp_path, [_check(), _stage("other"), _scout(depends_on=["check", "other"])])
    assert "'check'" in text and "'other'" in text and "alone in its level" in text


@pytest.mark.parametrize("earlier", [
    _stage("scout-web"),
    _stage("work", fan_out={"over": "inputs.questions"}, template="t-scout.md"),
])
def test_a_fire_check_after_a_scout_or_fan_out_stage_is_refused_naming_both(tmp_path, earlier):
    text = _refusal(tmp_path, [earlier, _check(depends_on=[earlier["id"]]), _scout()])
    assert "'check'" in text and f"'{earlier['id']}'" in text and "fan-out or scout stage" in text


def test_a_fire_check_outside_the_pre_scope_is_refused(tmp_path):
    manifest = _load(tmp_path, [_stage("each", fan_out="per_subject"), _check(depends_on=["each"])], doc_extra={"inputs": {"brief": "required"}})
    inputs = replace(_inputs(), subjects=("a",), lists={})
    with pytest.raises(PipelineEmitRefused) as caught:
        validate(manifest, inputs)
    assert "'check'" in str(caught.value) and "pre scope" in str(caught.value)
