"""The final spill tier: a degraded ask script still over the runner cap merges static staged-read chains and stages residual prose, or refuses with spill-tier wording."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    ask_compose_split,
    ask_phase_children,
    ask_plan_blitz,
    ask_roadmap,
    ask_staged_prompts,
    emit,
    prompt_fragments,
)
from coordinator_core.ops.dispatch_emit.acceptance_gate import DEMOTE_RED_JS, demote_red
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import compact_staging
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.warm.caller_context import resolve_caller_context

_REPO_ROOT = str(Path(ask_compose.__file__).resolve().parents[3])
_PLUGIN_ROOT = resolve_caller_context().plugin_root
_RUN_ID = "run-1"
_READ = re.compile(r"_readStagedPrompt\('([^']+)'\)")


def _staged(sink: dict, *bodies: str) -> list[str]:
    stager, _decl = compact_staging(sink, "/repo/state/warp/run")
    return [stager("x", body) for body in bodies]


def _merge(script: str, sink: dict) -> str:
    stager, _decl = compact_staging(sink, "/repo/state/warp/run")
    return ask_compose._merge_staged_read_chains(script, sink, stager)


def test_chain_of_three_static_reads_becomes_one_read():
    sink: dict = {}
    a, b, c = _staged(sink, "Alpha body. " * 8, "Beta body. " * 8, "Gamma body. " * 8)
    script = f"const p = {a} + '\\n\\n' + {b} + {c};\nrun(p);\n"

    merged = _merge(script, sink)

    assert len(_READ.findall(script)) == 3
    names = _READ.findall(merged)
    assert len(names) == 1
    assert sink[names[0]] == "Alpha body. " * 8 + "\n\n" + "Beta body. " * 8 + "Gamma body. " * 8
    assert merged.endswith(f"const p = _readStagedPrompt('{names[0]}');\nrun(p);\n")


@pytest.mark.parametrize(
    "shape",
    [
        "const p = {a};",
        "const p = {a} + {b}.length;",
        "if (x === {a} + {b}) run();",
        "const p = 2 * {a} + {b};",
        "const p = {a} + dyn + {b};",
    ],
)
def test_chains_that_must_stay_are_left_alone(shape):
    sink: dict = {}
    a, b = _staged(sink, "Alpha body. " * 8, "Beta body. " * 8)
    script = shape.format(a=a, b=b) + "\n"

    assert _merge(script, sink) == script


def test_scout_heading_chain_stays_inline():
    from coordinator_core.ops.dispatch_emit import route_preference as route_pref

    sink: dict = {}
    a, b = _staged(sink, route_pref.SCOUT_BLOCK_HEADING + " body. " * 8, "Beta body. " * 8)
    script = f"const p = {a} + {b};\n"

    assert _merge(script, sink) == script


def test_merge_is_deterministic():
    def run() -> tuple[str, dict]:
        sink: dict = {}
        a, b = _staged(sink, "Alpha body. " * 8, "Beta body. " * 8)
        return _merge(f"const p = {a} + ' ' + {b};\n", sink), sink

    assert run() == run()


def _spill_fn(calls: list[bool], *, spill_fits: bool):
    @ask_compose._overflow_tier
    def compose(*, staged_out):
        calls.append(ask_compose._SPILL.get())
        staged_out[f"n{len(calls)}"] = "staged"
        if ask_compose._SPILL.get() and spill_fits:
            return "// fits\n"
        raise ask_compose._OverCap("composed ask script is over the cap")

    return compose


def test_still_over_cap_after_the_degrade_floor_enters_the_spill_tier():
    calls: list[bool] = []
    sink = {"existing": "keep"}

    assert _spill_fn(calls, spill_fits=True)(staged_out=sink) == "// fits\n"

    assert calls[-1] is True and calls.count(True) == 1
    assert ask_compose._SPILL.get() is False


def test_spill_tier_refusal_names_the_tier_and_restores_the_sink():
    calls: list[bool] = []
    sink = {"existing": "keep"}

    with pytest.raises(ask_compose._OverCap) as exc:
        _spill_fn(calls, spill_fits=False)(staged_out=sink)

    assert str(exc.value).endswith(ask_compose.SPILL_TIER_SUFFIX)
    assert sink == {"existing": "keep"}


def test_a_compose_under_the_cap_never_enters_the_spill_tier():
    calls: list[bool] = []

    @ask_compose._overflow_tier
    def compose(*, staged_out):
        calls.append(ask_compose._SPILL.get())
        return "// small\n"

    assert compose(staged_out={}) == "// small\n"
    assert calls == [False]


def test_usable_over_ceiling_script_never_enters_the_spill_tier():
    calls: list[bool] = []

    @ask_compose._overflow_tier
    def compose(*, staged_out):
        calls.append(ask_compose._SPILL.get())
        raise ask_compose._OverCap("over the ceiling", (10, "// usable\n"))

    assert compose(staged_out={}) == "// usable\n"
    assert not any(calls)


pytestmark_integration = pytest.mark.skipif(
    not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz and roadmap-blitz are unreachable"
)


@pytest.fixture
def _production_inputs(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)


def _compose(staged_out: dict | None) -> str:
    return ask_compose.compose_ask_script(
        repo_root=_REPO_ROOT,
        prompt="Fix: a short ask.",
        sizing_rel=None,
        run_id=_RUN_ID,
        session_id=None,
        script_path="x.mjs",
        staged_out=staged_out,
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
    )


def _bytes(script: str) -> int:
    return len(ask_compose.deliver_script(script).encode("utf-8"))


def _degraded_size(spill: bool) -> int:
    tokens = (
        (ask_compose._STAGE_FLOOR, ask_compose._STAGE_FLOOR.set(ask_compose._DEGRADE_STAGE_FLOOR)),
        (ask_compose._DEGRADED, ask_compose._DEGRADED.set(True)),
        (ask_compose._SPILL, ask_compose._SPILL.set(spill)),
    )
    try:
        return _bytes(_compose({}))
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


@pytestmark_integration
def test_spill_composes_under_a_cap_the_degrade_floor_misses_and_verifies(_production_inputs, monkeypatch, tmp_path):
    degraded, spilled = _degraded_size(False), _degraded_size(True)
    assert spilled < degraded
    cap = (spilled + degraded) // 2
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)

    first: dict = {}
    script = _compose(first)
    second: dict = {}

    assert _bytes(script) <= cap
    assert _compose(second) == script and second == first
    prompts = tmp_path / ask_staged_prompts.PROMPTS_DIR
    prompts.mkdir()
    for name, text in first.items():
        (prompts / f"{name}.md").write_bytes(text.encode("utf-8"))
    ask_staged_prompts.write_manifest(prompts, ask_staged_prompts.manifest_of(first))
    ask_staged_prompts.verify(tmp_path)


@pytestmark_integration
def test_cap_below_the_spill_tiers_reach_refuses_with_spill_wording(_production_inputs, monkeypatch):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1000)
    sink: dict = {}
    with pytest.raises(ask_compose.AskComposeRefused) as exc:
        _compose(sink)
    assert "1000-byte cap" in str(exc.value)
    assert str(exc.value).endswith(ask_compose.SPILL_TIER_SUFFIX)
    assert sink == {}


_NODE = shutil.which("node")
_RECORD = "state/warp/run-1"
_RUNNER = (
    "const fs=require('fs');const AF=Object.getPrototypeOf(async function(){}).constructor;"
    "const strip=(t)=>t.replace(/^export const meta/m,'const meta');"
    "globalThis.workflow=async({scriptPath},args)=>new AF('args',strip(fs.readFileSync(scriptPath,'utf8')))(args);"
    "new AF('args',strip(fs.readFileSync(process.argv[1],'utf8')))(JSON.parse(process.argv[2])).then((r)=>console.log(r));"
)


def _flow_script(statements: int = 6, pad: int = 20_000) -> str:
    """A script with prefix state and helper, ``statements`` padded tail statements, an early-return wrapper and a final return."""
    body = [
        "export const meta = { name: 'x' };",
        "let _acc = 0;",
        "const _tag = 'ok';",
        "function _bump(n) { return n + 1; }",
    ]
    body += [f"_acc = _bump(_acc) + '{'p' * pad}'.length * 0 + {i};" for i in range(statements)]
    body += ["if (_acc > 3) { const _inner = _acc * 2; _acc = _inner; }"]
    body += ["return JSON.stringify({ acc: _acc, tag: _tag, args: typeof args });"]
    return "\n".join(body) + "\n"


def _run(path: Path, args: dict) -> str:
    done = subprocess.run(
        [_NODE, "-e", _RUNNER, str(path), json.dumps(args)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_split_over_cap_children_fit_the_ceiling_and_the_parent_fits_the_cap(monkeypatch):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    script = _flow_script()
    result = ask_compose_split.split_over_cap(script, {}, _RECORD, repo_root="/r", cap=60_000)

    assert len(result.parent.encode("utf-8")) <= 60_000 < len(script.encode("utf-8"))
    assert len(result.children) >= 2
    assert all(len(t.encode("utf-8")) <= 40_000 for t in result.children.values())
    assert all(k.startswith(f"{_RECORD}/phases/") for k in result.children)
    assert "_runPhaseChildren(_PHASE_MANIFEST" in result.parent


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_split_script_returns_what_the_whole_script_returns(monkeypatch, tmp_path):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    script = _flow_script()
    result = ask_compose_split.split_over_cap(script, {}, _RECORD, repo_root=tmp_path.as_posix(), cap=60_000)
    (tmp_path / "whole.mjs").write_text(script, encoding="utf-8")
    (tmp_path / "parent.mjs").write_text(result.parent, encoding="utf-8")
    for rel, text in result.children.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    whole = _run(tmp_path / "whole.mjs", {"repo_root": tmp_path.as_posix()})
    split = _run(tmp_path / "parent.mjs", {"repo_root": tmp_path.as_posix()})

    assert json.loads(whole)["acc"] == 42 and split == whole


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_demotion_code_staged_in_the_spill_tier_names_the_command_then_the_receipt_hint_and_no_pointer(tmp_path):
    command = "python -m pytest coordinator_core/test_machine_resolver.py -q"
    items = [{"id": "R1", "status": "met"}]
    results = [{"row_id": "C1", "register_rows": ["R1"], "command": command}]
    sink: dict = {}
    stager, decl = compact_staging(sink, "/repo/state/warp/run")
    token = ask_compose._SPILL.set(True)
    try:
        staged = ask_compose._stage_residual_runs(DEMOTE_RED_JS, stager)
    finally:
        ask_compose._SPILL.reset(token)
    program = tmp_path / "demote.js"
    program.write_text(
        f"{decl}\n{staged}\n"
        f"process.stdout.write(JSON.stringify(_demoteRed({json.dumps(items)}, {json.dumps(results)})));\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [_NODE, str(program)], capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    remaining = json.loads(done.stdout)[0]["remaining"]
    assert remaining == demote_red(items, results)[0]["remaining"]
    assert remaining == [
        f'acceptance exit unreported: {command} (EM: append evidence "acceptance-receipt: exit=<n> command=<command>")'
    ]
    assert ".md in full" not in remaining[0] and sink == {}


@pytest.mark.parametrize("floor, degraded, spill", [(None, False, False), (64, True, False), (64, True, True)])
def test_a_composed_script_carries_the_receipt_hint_inline_in_every_tier(monkeypatch, floor, degraded, spill):
    row = {"row_id": "C1", "register_rows": ["R1"], "argv": ["python", "-m", "pytest"], "command": "python -m pytest"}
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "_acceptance_rows", lambda *_: [row])
    tokens = [
        (ask_compose._DEGRADED, ask_compose._DEGRADED.set(degraded)),
        (ask_compose._SPILL, ask_compose._SPILL.set(spill)),
    ]
    if floor is not None:
        tokens.append((ask_compose._STAGE_FLOOR, ask_compose._STAGE_FLOOR.set(floor)))
    sink: dict = {}
    try:
        script = ask_compose.compose_ask_script(
            repo_root="REPO",
            prompt=None,
            sizing_rel="state/sizings/x.yaml",
            run_id=_RUN_ID,
            session_id=None,
            staged_out=sink,
            wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
            plan_blitz_text="stub",
            **REVIEW_KW,
        )
    except ask_compose._OverCap as exc:
        script = exc.script
    finally:
        for var, token in reversed(tokens):
            var.reset(token)

    assert "acceptance-receipt: exit=<n> command=<command>" in script
    assert not any(body.startswith(" (EM: append evidence") for body in sink.values())


def test_a_script_reading_a_staged_prompt_the_sink_lacks_is_refused():
    with pytest.raises(ask_compose_split.SplitRefused, match="p-gone"):
        ask_compose_split.split_over_cap("const t = _readStagedPrompt('p-gone');\n", {}, _RECORD, cap=100)


def test_one_statement_over_the_child_ceiling_refuses(monkeypatch):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 12_000)
    with pytest.raises(ask_compose_split.SplitRefused, match="child ceiling"):
        ask_compose_split.split_over_cap(_flow_script(statements=4, pad=20_000), {}, _RECORD, repo_root="/r", cap=40_000)


def test_an_over_cap_ask_is_refused_naming_the_headless_route_while_the_split_is_unproven(monkeypatch):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 60_000)
    monkeypatch.setattr(ask_compose, "SPLIT_PROVEN", False)
    monkeypatch.setattr(ask_compose, "_split_over_cap", lambda *_a, **_k: pytest.fail("an unproven split was composed"))

    @ask_compose._overflow_tier
    def compose(*, staged_out, run_id, repo_root):
        staged_out["kept"] = "body"
        raise ask_compose._OverCap("composed ask script is over the cap", None, _flow_script())

    sink = {"existing": "keep"}
    with pytest.raises(ask_compose._OverCap) as exc:
        compose(staged_out=sink, run_id="run-1", repo_root="/r")

    text = str(exc.value)
    assert "unproven" in text and '"executor": "headless"' in text and "resume_run_id" in text and text.endswith(ask_compose.SPILL_TIER_SUFFIX)
    assert sink == {"existing": "keep"}


def test_the_final_tier_files_children_in_the_sink_and_returns_the_parent(monkeypatch):
    monkeypatch.setattr(ask_compose, "SPLIT_PROVEN", True)
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 60_000)
    script = _flow_script()

    @ask_compose._overflow_tier
    def compose(*, staged_out, run_id, repo_root):
        staged_out["kept"] = "body"
        raise ask_compose._OverCap("composed ask script is over the cap", None, script)

    sink: dict = {}
    parent = compose(staged_out=sink, run_id="run-1", repo_root="/r")

    assert "_runPhaseChildren(_PHASE_MANIFEST" in parent
    assert sink["kept"] == "body" and sum("/phases/" in k for k in sink) >= 2
    assert ask_compose._SPILL.get() is False and ask_compose._DEGRADED.get() is False


def test_the_final_tier_refuses_with_an_untouched_sink_when_no_split_fits(monkeypatch):
    monkeypatch.setattr(ask_compose, "SPLIT_PROVEN", True)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 200)

    @ask_compose._overflow_tier
    def compose(*, staged_out, run_id, repo_root):
        staged_out["kept"] = "body"
        raise ask_compose._OverCap("composed ask script is over the cap", None, _flow_script())

    sink = {"existing": "keep"}
    with pytest.raises(ask_compose._OverCap) as exc:
        compose(staged_out=sink, run_id="run-1", repo_root="/r")

    assert str(exc.value).endswith(ask_compose.SPILL_TIER_SUFFIX) and "split refused" in str(exc.value)
    assert sink == {"existing": "keep"}
