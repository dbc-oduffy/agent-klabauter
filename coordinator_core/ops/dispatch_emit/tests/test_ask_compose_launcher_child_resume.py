"""A launcher child's render resumes past stage when its staged twin's inline slot carries a resume block.

Render-level, save the XS twin run at the foot, which needs node. The nesting falsifier is the incident test."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text, slot_gate
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401  (stage_root is an autouse fixture)
    _BLITZ_FN,
    _SIZING,
    stage_root,
)

pytestmark = pytest.mark.complete

_GUARD_OPEN ="  if (!_STAGED_RESUME) {\n  phase('size');"


def _script(monkeypatch, *, launcher_child: bool, raw: bool, arm: str = "s") -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    literal_script_text(monkeypatch)
    slot_gate(monkeypatch)
    return compose_ask_script(
        repo_root="REPO", prompt="do the thing" if raw else None, sizing_rel=None if raw else _SIZING,
        run_id="run-1", session_id=None, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True,
        launcher_child=launcher_child, **REVIEW_KW,
    )


def _label_index(script: str, label: str) -> list[int]:
    return [m.start() for m in re.finditer(r"label: '" + re.escape(label) + r"'", script)]


@pytest.mark.parametrize("raw", [True, False])
def test_a_standalone_emit_holds_no_resume_guard(monkeypatch: pytest.MonkeyPatch, raw) -> None:
    script = _script(monkeypatch, launcher_child=False, raw=raw)
    assert "_STAGED_RESUME" not in script


@pytest.mark.parametrize("raw", [True, False])
def test_a_launcher_child_emit_declares_the_resume_once_from_the_inline_slot(monkeypatch: pytest.MonkeyPatch, raw) -> None:
    script = _script(monkeypatch, launcher_child=True, raw=raw)
    assert script.count("const _STAGED_RESUME = ") == 1
    decl = script.index("const _STAGED_RESUME = ")
    assert script.index("const _STAGED_INLINE = ") < decl
    assert "s.resume" in script[decl:decl + 400]
    assert "typeof r.arm === 'string'" in script[decl:decl + 400]
    assert "_STAGED_RESUME" not in script[: script.index("const _STAGED_INLINE = ")]


def test_the_raw_ask_size_block_and_every_size_leg_sit_inside_the_resume_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch, launcher_child=True, raw=True)
    assert script.count(_GUARD_OPEN) == 1
    start = script.index(_GUARD_OPEN)
    end = script.index("  phase('gate');")
    assert start < end
    for label in ("size", "size-retry", "size-reword"):
        spots = _label_index(script, label)
        assert spots, label
        assert all(start < i < end for i in spots), label
    block = script[start:end]
    assert block.rstrip().endswith("}")
    assert not re.search(r"const (_scouted|_scoutClean|_pmExit)\b", script)
    assert "let _scouted = null;" in script[:start]


def test_the_gate_is_seeded_from_the_resume_block_and_its_leg_never_runs_on_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _script(monkeypatch, launcher_child=True, raw=True)
    assert "let _gate = _STAGED_RESUME ? { arm: _STAGED_RESUME.arm, halt: null," in raw
    sizing = _script(monkeypatch, launcher_child=True, raw=False)
    assert "let _gate = _gateUnwrap(_STAGED_RESUME ? { arm: _STAGED_RESUME.arm, halt: null," in sizing
    assert _label_index(sizing, "gate") == []
    seed = sizing.index("let _gate = _gateUnwrap(_STAGED_RESUME ?")
    assert "agent(" not in sizing[seed:sizing.index("\n", seed)]


@pytest.mark.parametrize("raw", [True, False])
def test_every_later_pre_stage_leg_is_gated_on_the_resume(monkeypatch: pytest.MonkeyPatch, raw) -> None:
    script = _script(monkeypatch, launcher_child=True, raw=raw, arm="m_plus")
    assert "if (!_halted && !_STAGED_RESUME && _gate.arm === 's') {" in script
    assert "if (!_halted && !_STAGED_RESUME && _gate.arm === 'm_plus') {" in script
    if raw:
        assert "_round < 3 && !_STAGED_RESUME && _gate.halt" in script
    for label in ("plan", "plan-review", "plan-revise", "xl-exit"):
        for i in _label_index(script, label):
            before = script[:i]
            guard = max(before.rfind("!_STAGED_RESUME &&"), before.rfind("  if (!_STAGED_RESUME) {"))
            assert guard != -1, label


def test_the_resume_seeds_the_manifest_through_the_existing_adopt_so_a_failed_verify_halts_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch, launcher_child=True, raw=True)
    seed_call = "await _adoptStageReply({ manifest_handle: _STAGED_INLINE.full_handle ?? _STAGED_INLINE.handle });"
    assert seed_call in script
    seed = script.index(seed_call)
    assert seed < script.index(_GUARD_OPEN)
    assert "stage reply sidecar does not match its handle: " in script
    for field in ("_sizingRel = _STAGED_RESUME.sizing_rel", "_planRel = _STAGED_RESUME.plan_rel"):
        assert field in script


def test_the_guard_keys_on_the_resume_block_never_on_the_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    for arm in ("xs", "s", "m_plus"):
        script = _script(monkeypatch, launcher_child=True, raw=True, arm=arm)
        assert script.count(_GUARD_OPEN) == 1
        assert not re.search(r"_STAGED_RESUME\.arm\s*===\s*'(?:xs|s|m_plus)'\s*\)\s*\{\s*phase\('size'", script)


@pytest.mark.parametrize("launcher_child", [True, False])
def test_no_composed_script_holds_a_slim_manifest_halt(monkeypatch: pytest.MonkeyPatch, launcher_child) -> None:
    assert "staged twin is slim" not in _script(monkeypatch, launcher_child=launcher_child, raw=True)


def _adopt_with_node(inline: dict, h: dict, texts: dict | None = None) -> dict | None:
    import json
    import subprocess
    import shutil

    from coordinator_core.ops.dispatch_emit import reply_sidecar
    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_PART_TEXTS_ARG

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    prog = (
        reply_sidecar.VERIFY_REPLY_JS
        + f"const _STAGED_INLINE = {json.dumps(inline)};\n"
        + f"const args = {{ {STAGED_PART_TEXTS_ARG}: {json.dumps(texts or {})} }};\n"
        + ask_compose._ADOPT_STAGED_INLINE_JS
        + f"_adoptStagedInline({json.dumps(h)}).then((r) => console.log(JSON.stringify(r)));\n"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=60, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


def _split_inline():
    """A split twin's inline slot: small keys inline, `rows` as one part; returns (inline, full handle, part texts)."""
    import hashlib
    import json

    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_PARTS_KEY, STAGED_SPILL_KEY

    rows = [{"id": "C1", "writes": ["a.py"] * 400}]
    text = json.dumps({"head_sha": "a" * 40}, sort_keys=True, separators=(",", ":"))
    part_text = json.dumps(json.dumps(rows, sort_keys=True, separators=(",", ":")))
    part = {"path": "scratch/warp/parts/x.workflow.mjs", "sha256": hashlib.sha256(part_text.encode()).hexdigest(), "bytes": len(part_text)}
    full = {"path": "state/warp/r/manifest.json", "sha256": "f" * 64, "bytes": 99999}
    own = {"path": full["path"], "sha256": hashlib.sha256(text.encode()).hexdigest(), "bytes": len(text)}
    inline = {"handle": own, "full_handle": full, STAGED_SPILL_KEY: "scratch/warp/r.staged-" + "f" * 64 + ".spill.json",
              "text": text, STAGED_PARTS_KEY: {"rows": [part]}}
    return inline, full, {part["sha256"]: part_text}


def test_adopt_rebuilds_the_manifest_from_its_parts_against_the_full_handle_and_marks_the_spill() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_SPILL_KEY

    inline, full, texts = _split_inline()
    got = _adopt_with_node(inline, full, texts)
    assert got["manifest"]["spill"] == inline[STAGED_SPILL_KEY]
    assert got["manifest"]["full_handle"] == full
    assert got["manifest"]["head_sha"] == "a" * 40
    assert got["manifest"]["rows"][0]["writes"] == ["a.py"] * 400


def test_adopt_refuses_an_inline_text_whose_bytes_do_not_match_its_own_handle() -> None:
    inline, full, texts = _split_inline()
    inline["text"] = inline["text"].replace("a" * 40, "b" * 40)
    assert "fail" in _adopt_with_node(inline, full, texts)


def test_adopt_returns_null_when_the_handle_is_not_the_full_handle() -> None:
    inline, full, texts = _split_inline()
    assert _adopt_with_node(inline, inline["handle"], texts) is None


def test_adopt_of_a_whole_inline_carries_no_spill_mark() -> None:
    import hashlib
    import json

    text = json.dumps({"rows": [{"id": "C1", "writes": ["a.py"]}]}, sort_keys=True, separators=(",", ":"))
    h = {"path": "state/warp/r/manifest.json", "sha256": hashlib.sha256(text.encode()).hexdigest(), "bytes": len(text)}
    got = _adopt_with_node({"handle": h, "text": text}, h)
    assert "spill" not in got["manifest"]


def _run_chain_loop(pending: dict, chain_path: str = "/r/scratch/warp/ask-r1.workflow.mjs") -> dict:
    """Run the chain resume loop in node against a stubbed workflow(); returns {chained, why, calls}."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    code = (
        "const REPO_ROOT = '/r';\n"
        "const calls = [];\n"
        f"const PENDING = {json.dumps({'stage_pending': pending})};\n"
        "const workflow = async (o) => { calls.push(o.scriptPath); return { done: true }; };\n"
        "(async () => {\n  let _why = null; let _chained = PENDING;\n"
        f"  const _chainPath = {json.dumps(chain_path)};\n"
        + ask_compose._chain_stage_loop_js()
        + "\n  console.log(JSON.stringify({ chained: _chained, why: _why, calls }));\n})();\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_restaged_twin_named_by_the_reply_is_started_not_the_stale_handle_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    got = _run_chain_loop({"handle": {"sha256": "3c" * 32}, "twin_path": staged_twin_rel("ask-r1", "2d" * 32)})
    assert got["why"] is None and got["calls"] == ["/r/" + staged_twin_rel("ask-r1", "2d" * 32)]


def test_a_reply_that_names_no_twin_still_resumes_from_the_handle_sha() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    got = _run_chain_loop({"handle": {"sha256": "ab" * 32}})
    assert got["why"] is None and got["calls"] == ["/r/" + staged_twin_rel("ask-r1", "ab" * 32)]


def _adopt_launcher_reply(reply: dict, recovered: dict | None) -> dict:
    """Run the launcher-child stage-reply adopter in node on `reply`; `recovered` is the stage-recover return (None: none wired)."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    code = (
        "(async () => {\n"
        "let _stagedManifest = null, _stageRefusal = null, _relayGap = null, _parked = null, _diskHalt = null;\n"
        "let _stageRecoverCalls = 0;\n"
        "const _adoptStagedInline = () => null; const _wholeManifestGap = () => null;\n"
        + ask_compose._ADOPT_STAGE_REPLY_HEAD_JS
        + (
            f"  _stageRecover = async () => {{ _stageRecoverCalls++; return {{ stage_reply: {json.dumps(recovered)} }}; }};\n"
            if recovered is not None else ""
        )
        + ask_compose._ADOPT_STAGE_REPLY_LAUNCHER_JS
        + ask_compose._ADOPT_STAGE_REPLY_TAIL_JS
        + f"\n  await _adoptStageReply({json.dumps(reply)});\n"
        "  console.log(JSON.stringify({ pending: _stagePending, calls: _stageRecoverCalls }));\n"
        "})();\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


_H_OLD = {"path": "state/warp/r/manifest.json", "sha256": "6f" * 32, "bytes": 10}
_H_NEW = {"path": "state/warp/r/manifest.json", "sha256": "89" * 32, "bytes": 11}


def test_a_replayed_reply_without_a_twin_path_takes_the_twin_from_a_fresh_stage_op_reply() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    twin = staged_twin_rel("ask-r1", "89" * 32)
    got = _adopt_launcher_reply({"manifest_handle": _H_OLD}, {"manifest_handle": _H_NEW, "twin_path": twin})
    assert got["pending"] == {"handle": _H_NEW, "twin_path": twin} and got["calls"] == 1


def test_a_reply_that_names_its_twin_path_is_still_replaced_by_the_fresh_stage_op_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    old = staged_twin_rel("ask-r1", "6f" * 32)
    new = staged_twin_rel("ask-r1", "89" * 32)
    got = _adopt_launcher_reply({"manifest_handle": _H_OLD, "twin_path": old}, {"manifest_handle": _H_NEW, "twin_path": new})
    assert got["pending"] == {"handle": _H_NEW, "twin_path": new} and got["calls"] == 1


def test_a_recover_reply_that_names_no_twin_leaves_the_replayed_handle() -> None:
    got = _adopt_launcher_reply({"manifest_handle": _H_OLD}, {"manifest_handle": _H_NEW})
    assert got["pending"] == {"handle": _H_OLD} and got["calls"] == 1


def test_a_refire_twin_staged_under_an_earlier_stamp_is_started_and_another_warp_run_falls_back() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    path = "/r/scratch/warp/warp-plan-20261031T120809-5a6216.workflow.mjs"
    own = staged_twin_rel("warp-plan-20261030T010101-aaaaaa", "2d" * 32)
    got = _run_chain_loop({"handle": {"sha256": "2d" * 32}, "twin_path": own}, path)
    assert got["why"] is None and got["calls"] == ["/r/" + own]
    other = staged_twin_rel("warp-other-20261030T010101-aaaaaa", "2d" * 32)
    got = _run_chain_loop({"handle": {"sha256": "2d" * 32}, "twin_path": other}, path)
    fallback = "/r/" + staged_twin_rel("warp-plan-20261031T120809-5a6216", "2d" * 32)
    assert got["why"] is None and got["calls"] == [fallback]


def test_a_truncated_sha_named_twin_falls_back_to_the_handle_sha_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    sha = "8dff616215ddb27aa76848e0e3323440d424bac62d716c0156a55327f6f95346"
    bad = "scratch/warp/ask-r1.staged-" + sha[:56] + ".workflow.mjs"
    got = _run_chain_loop({"handle": {"sha256": sha}, "twin_path": bad})
    assert got["why"] is None and len(got["calls"]) == 1 and got["calls"][0].endswith("/" + staged_twin_rel("ask-r1", sha))


def test_a_named_twin_of_another_run_falls_back_to_the_handle_sha_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    got = _run_chain_loop({"handle": {"sha256": "2d" * 32}, "twin_path": staged_twin_rel("ask-other", "2d" * 32)})
    assert got["why"] is None and len(got["calls"]) == 1


_REPLAN_SHARE_BODY = ask_compose._share_body_blocks
_REPLAN_SHARE_ARROWS = ask_compose._share_arrow_clones
_REPLAN_RUNNER_CAP = emit._WORKFLOW_SCRIPT_BYTE_CAP
_REPLAN_OVERFLOW_CAP = ask_compose._OVERFLOW_TEXT_BYTES


def _replan_jsc(source, config, chain):
    """Execute the rendered child and its parent's pending consumer with offline host callbacks."""
    import json

    gi = pytest.importorskip("gi")
    gi.require_version("JavaScriptCore", "4.1")
    from gi.repository import JavaScriptCore

    driver = r"""
const calls = [], twins = [];
let replanned = false, outcome;
const agent = async (prompt, opts) => {
  const label = opts.label;
  calls.push(label);
  if (label === 'ledger-replan') {
    replanned = true; return cfg.replan;
  }
  if (label.startsWith('blitz-stage-read')) {
    return {stage_reply: replanned ? cfg.recovered : cfg.gate.stage_reply};
  }
  if (label.startsWith('work:')) return 'DONE';
  if (label === 'halt-commit' || label === 'commit') return {committed: true, sha: 'abc1234'};
  if (label === 'verify') return {items: [], late_rows: []};
  return {};
};
const engineOp = async (op) => {
  calls.push(op);
  if (op === 'dispatch.ask_gate') return cfg.gate;
  if (op === 'workflow.staged_late_rows') {
    return {late_rows: []};
  }
  return {};
};
engineOp.stagedLateRows = true;
const workflow = async (o) => { twins.push(o.scriptPath); return {done: true}; };
const run = new (Object.getPrototypeOf(async function(){}).constructor)(
  'args', 'agent', 'parallel', 'pipeline', 'phase', 'log', 'engineOp', 'workflow', source);
(async () => {
  const result = await run({runToken: '0123456789abcdef0123456789abcdef'}, agent,
    async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, () => {}, engineOp, workflow);
  let _chained = result, _why = null;
  const REPO_ROOT = 'REPO', _chainPath = 'REPO/scratch/warp/run-1.workflow.mjs';
  CHAIN
  outcome = {result, calls, twins, why: _why};
})().catch(e => { outcome = {error: String(e.stack || e), message: String(e), calls}; });
"""
    ctx = JavaScriptCore.Context.new()
    program = (
        "const cfg = " + json.dumps(config) + ";\nconst source = "
        + json.dumps(source.replace("export const meta", "const meta", 1)) + ";\n"
        + driver.replace("CHAIN", chain)
    )
    ctx.evaluate(program, -1)
    assert ctx.get_exception() is None, ctx.get_exception()
    value = ctx.evaluate("JSON.stringify(outcome)", -1).to_string()
    assert value != "undefined", "workflow promise did not settle"
    result = json.loads(value)
    assert "error" not in result, result
    return result


@pytest.mark.parametrize(("case", "unlanded"), [
    *((case, True) for case in (
        "added", "retired", "staged", "empty", "error", "missing", "null", "string", "malformed",
        "stale_recovery", "pivot", "unclaimed", "unserved",
    )),
    *((case, pending) for case in ("blank", "needless_error", "junk", "echo") for pending in (False, True)),
])
def test_replan_stage_pending_replacement(monkeypatch, tmp_path, case, unlanded):
    import hashlib
    import json
    from coordinator_core.ops.dispatch_emit import prompt_fragments
    from unittest.mock import patch
    import subprocess
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setattr(ask_compose, "_share_body_blocks", _REPLAN_SHARE_BODY)
    monkeypatch.setattr(ask_compose, "_share_arrow_clones", _REPLAN_SHARE_ARROWS)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _REPLAN_RUNNER_CAP)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", _REPLAN_OVERFLOW_CAP)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    old = {"rows": [{"id": "C1", "brief_path": "b/C1.md", "agent_type": "coordinator:executor",
                    "model": "sonnet", "writes": ["a.py"], "deps": [], "wave": 0,
                    "register_rows": ["R1"]}],
           "head_sha": "a" * 40, "review_declared_paths": ["a.py"], "test_targets": [],
           "run_dir": "d", "plan_id": "p", "marker_path": "m"}
    raw = json.dumps(old, sort_keys=True, separators=(",", ":"))
    h1 = {"path": "state/warp/run-1/manifest.json", "sha256": hashlib.sha256(raw.encode()).hexdigest(),
          "bytes": len(raw)}
    h2 = {**h1, "sha256": "b" * 64, "bytes": len(raw) + 1}
    reply1 = {"manifest_handle": h1, "twin_path": staged_twin_rel("run-1", h1["sha256"])}
    reply2 = {"manifest_handle": h2}
    fresh = {**reply2, "twin_path": staged_twin_rel("run-1", "c" * 64)}
    ledger = {"plan": "docs/plans/p.md", "unlanded": ["C1"], "blocking": ["R2"],
              "remaining": {"R2": {"remaining": ["a.py"]}}}
    gate = {"run_id": "run-1", "arm": "m_plus", "tshirt": "M", "halt": None, "resume_ledger": ledger, "stage_reply": reply1}
    replan = {"plan_rel": ledger["plan"], "added_rows": ["C2"], "stage_reply": reply2}
    if not unlanded:
        ledger["unlanded"] = []
    ignored = {"blank": {}, "needless_error": {"error": "unused"}, "junk": "noise", "echo": reply1}
    if case in ignored:
        replan.update(added_rows=[], stage_reply=ignored[case])
    elif case in ("unclaimed", "unserved"):
        ledger[case + "_rows"] = ["R2"]
        replan.update(added_rows=[])
    elif case == "pivot":
        ledger["pivot"] = True
        replan.update(added_rows=[], stage_reply={"error": "replacement refused"})
    elif case in ("null", "string"):
        replan["stage_reply"] = None if case == "null" else "truncated"
    elif case == "retired":
        replan.update(added_rows=[], retired_rows=["C1"])
    elif case == "staged":
        replan.update(added_rows=[])
    elif case == "empty":
        replan.update(added_rows=[], stage_reply=None)
    elif case == "error":
        replan["stage_reply"] = {"error": "replacement refused"}
    elif case == "missing":
        replan.pop("stage_reply")
    elif case == "malformed":
        replan["stage_reply"] = {"manifest_handle": {"sha256": "bad"}}

    kwargs = dict(
        repo_root=str(tmp_path), prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/run-1.workflow.mjs", in_run_commit=True, launcher_child=True,
        gate_reply=gate, **REVIEW_KW,
    )
    with patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected spawn")):
        script = ask_compose.deliver_script(compose_ask_script(**kwargs, staged_out={}))
    # Trap: a recovery can still return the old receipt after a replan.
    recovered = fresh if case in ("added", "retired", "staged") else reply1
    out = _replan_jsc(script, {"gate": gate, "replan": replan, "recovered": recovered},
                      ask_compose._chain_stage_loop_js())
    result = out["result"]
    rows = [label for label in out["calls"] if label.startswith("work:")]
    if case in ("added", "retired", "staged"):
        assert result.get("stage_pending") == {"handle": h2, "twin_path": fresh["twin_path"]}, out
        assert out["twins"] == ["REPO/" + fresh["twin_path"]]
        assert out["why"] is None
    elif case == "empty" or case in ignored:
        assert sum(label.startswith("blitz-stage-read") for label in out["calls"]) == 1, out
        assert result.get("stage_pending") == {"handle": h1, "twin_path": reply1["twin_path"]}, out
        assert out["twins"] == ["REPO/" + reply1["twin_path"]]
    else:
        halted = result["halted_by"]
        assert halted.get("kind", halted.get("halted")) == "refusal" and not result.get("stage_pending"), out
        assert out["twins"] == [] and "commit" not in out["calls"] and "verify" not in out["calls"], out
        reason = result["halted_by"]["reason"]
        if case in ("missing", "null", "string"):
            assert reason.startswith("no folded stage manifest"), out
            assert "coordinator:engine-ask" in result["halted_by"]["next_action"]["call"], out
        elif case in ("unclaimed", "unserved"):
            assert case in reason, out
        else:
            assert ("replacement refused" if case in ("error", "pivot") else "invalid replan") in reason, out
    assert not rows, out


def test_replan_preserves_ordinary_first_pending(monkeypatch):
    import json

    gi = pytest.importorskip("gi")
    gi.require_version("JavaScriptCore", "4.1")
    from gi.repository import JavaScriptCore

    source = (
        "let result; (async () => {"
        "let _stagedManifest = null, _stageRefusal = null, _relayGap = null, _parked = null, _diskHalt = null;"
        "const _adoptStagedInline = async () => null; const _wholeManifestGap = () => null;"
        + ask_compose._ADOPT_STAGE_REPLY_LAUNCHER_CHILD_JS
        + f"await _adoptStageReply({json.dumps({'manifest_handle': _H_OLD})});"
        + f"await _adoptStageReply({json.dumps({'manifest_handle': _H_NEW})});"
        + "result = _stagePending; })();"
    )
    ctx = JavaScriptCore.Context.new()
    ctx.evaluate(source, -1)
    assert ctx.get_exception() is None
    assert json.loads(ctx.evaluate("JSON.stringify(result)", -1).to_string()) == {"handle": _H_OLD}


@pytest.mark.spawns_process
@pytest.mark.parametrize("launcher_child", [True, False])
def test_a_native_xs_run_reaches_its_executor_and_commit_with_no_engine_op(monkeypatch, stage_root, launcher_child) -> None:
    import json
    import os
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_INLINE_SLOT
    from coordinator_core.ops.dispatch_emit.tests._node_support import fill_gate, payload_file
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as stage

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    slot_gate(monkeypatch)
    composed: list = []
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="scratch/warp/x.mjs",
        in_run_commit=True, launcher_child=launcher_child, xs_native=True, composed_xs=composed,
        writes=["pkg/f0.py"], **REVIEW_KW,
    )
    assert composed
    manifest = stage.big_manifest(1)
    reply = stage.stage_reply(manifest)
    gate = {"arm": "xs", "halt": None, "baton": None, "resume_ledger": None, "tshirt": "XS",
            "route": "spec-dispatch", "stage_reply": reply}
    script = fill_gate(script, gate)
    if launcher_child:
        assert script.count(STAGED_INLINE_SLOT) == 1
        inline = json.dumps({"handle": reply["manifest_handle"], "text": stage.sidecar_text(manifest)})
        script = script.replace(STAGED_INLINE_SLOT, "const _STAGED_INLINE = " + inline + ";")
    cfg = {"token": stage._TOKEN, "verify": {"items": stage._MET["items"]}, "commit": stage._LANDED,
           "replies": {"blitz-stage-read": {"fast": "true", "verify": json.dumps({"items": stage._MET["items"], "late_rows": []})}}, **stage.readers_cfg()}
    proc = subprocess.run(
        [node, "-"], input=stage._NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert "minimal route" not in json.dumps(out["result"])
    labels = [c["label"] for c in out["calls"]]
    assert any(label and label.startswith(("work:", "C")) for label in labels), (labels, out["result"].get("halted_by"))
    assert "commit" in labels, (labels, out["result"].get("halted_by"))
