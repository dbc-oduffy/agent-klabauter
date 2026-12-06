"""research_belt_legs: the emitted JS legs run under node against stubbed `agent` and `engineOp`, and the
unenumerated-agent guard admits a provider agent from an installed plugin in both install layouts."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import coordinator_core.hooks.block_unenumerated_agent_type as guard
from coordinator_core.ops.dispatch_emit import research_belt_legs as legs
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import installed_plugin_roots

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

REPO = "/repo"
ASK = "wire the grapple hook"


def _prov(plugin: str, agent: str = "worker", *, missing: bool = False, model: str = "sonnet") -> dict:
    return {
        "plugin": plugin, "agent_type": f"{plugin}:{agent}", "model": model, "min_sizing": "M",
        "research_items_any_size": False, "any_size": False, "missing": missing,
    }


def _run(tmp_path: Path, body: list[str], stubs: str, *, issues=(), pre=(), end=(), native=False) -> dict:
    script = "\n".join(
        [
            "(async () => {",
            "let _halted = null; const _runId = 'r1'; const _sizingRel = 'state/sizings/s.yaml'; const REPO_ROOT = " + json.dumps(REPO) + ";",
            "const _changedPaths = ['Source/A.cpp', 'Source/B.h']; const calls = [];",
            stubs,
            *legs.prelude_js(pre, end, issues=issues, native_stage_and_land=native),
            *body,
            "console.log(JSON.stringify({ halted: _halted, basis: _beltBasis, found: _beltFound, report: _beltReport, calls }));",
            "})().catch((e) => { console.error(e); process.exit(1); });",
        ]
    )
    path = tmp_path / "leg.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_OK_GATE = {
    "verdict": "ok", "plugin": None, "decision_ids": ["D1", "D2"], "low_confidence_ids": ["D2"], "gap_ids": ["G1"],
    "commissions": [], "thin": [{"owner": "ue-addon", "topic": "t"}],
    "findings": [{"tool": "project_rag", "query": "grapple", "cite": "Engine/X.h:1", "summary": "uses a cable"}],
}


def _stubs(gate: dict | str = _OK_GATE, replies: dict | None = None, *, engine_op: bool = True) -> str:
    replies = replies or {}
    return (
        f"const _replies = {json.dumps(replies)}; const _gate = {json.dumps(gate)};\n"
        "const log = () => {};\n"
        "const agent = async (prompt, opts) => { calls.push({ kind: 'agent', opts, prompt });\n"
        "  if (opts.label === 'research-belt-gate') return _gate;\n"
        "  const r = _replies[opts.label]; if (r && r.throw) throw new Error(r.throw);\n"
        "  return r === undefined ? 'DONE ' + opts.label : r.value; };\n"
        + ("const engineOp = async (op, params) => { calls.push({ kind: 'op', op, params }); return _gate; };\n" if engine_op else "")
    )


def _run_mandatory(tmp_path: Path, body: list[str], provs: list[dict], replies: dict) -> dict:
    script = "\n".join(
        [
            "(async () => {",
            "let _halted = null; const _runId = 'r1'; const _sizingRel = 'state/sizings/s.yaml'; const REPO_ROOT = " + json.dumps(REPO) + ";",
            "const calls = [];",
            _stubs(replies=replies),
            *legs.prelude_js(provs, (), mandatory=True),
            *body,
            "console.log(JSON.stringify({ halted: _halted, report: _beltReport, calls }));",
            "})().catch((e) => { console.error(e); process.exit(1); });",
        ]
    )
    path = tmp_path / "mandatory.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _pre(provs, **kw) -> list[str]:
    return legs.pre_planning_leg_js(provs, repo_root=REPO, ask_text=ASK, **kw)


def _end(provs, **kw) -> list[str]:
    return legs.end_of_run_leg_js(provs, repo_root=REPO, ask_text=ASK, **kw)


def test_no_provider_emits_nothing() -> None:
    assert legs.prelude_js([], [], issues=["ignored"]) == []
    assert _pre([]) == []
    assert _end([]) == []


@needs_node
def test_two_providers_both_run_and_the_gate_runs_once(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    agents = [c for c in out["calls"] if c["kind"] == "agent"]
    ops = [c for c in out["calls"] if c["kind"] == "op"]
    assert [a["opts"]["agentType"] for a in agents] == ["alpha:worker", "beta:other"]
    assert len(ops) == 1 and ops[0]["op"] == legs.OP_RESEARCH_BELT_GATE
    assert ops[0]["params"]["slot"] == "pre-planning"
    assert [p["plugin"] for p in ops[0]["params"]["providers"]] == ["alpha", "beta"]
    assert out["halted"] is None
    assert "D1, D2" in out["basis"] and "D2" in out["basis"] and "G1" in out["basis"]
    finding = _OK_GATE["findings"][0]
    assert "{tool} | {query} | {cite} :: {summary}".format(**finding) in out["found"]
    assert out["report"]["thin"] == _OK_GATE["thin"]


@needs_node
def test_research_belt_runs_with_the_dotted_codex_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(legs._emit._em_family, "em_family", lambda _root: "codex")
    provs = [_prov("example-retrieval-repo-ue-addon", "ue-research-belt", model="gpt-6.2-sol")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    assert out["halted"] is None
    assert out["calls"][0]["opts"]["model"] == "gpt-6.2-sol"


@pytest.mark.parametrize("model", ["gpt-6..2-sol", "gpt-6.2-sol.", "gpt-6.2-sol\n", "gpt-6.2-sol';"])
def test_research_belt_refuses_malformed_model_tokens(model: str) -> None:
    provs = [_prov("example-retrieval-repo-ue-addon", "ue-research-belt", model=model)]
    with pytest.raises(legs._emit.MalformedAgentOverrideError):
        _pre(provs)


@needs_node
def test_native_ask_runs_both_providers_without_a_separate_gate_relay(tmp_path: Path) -> None:
    pre, end = [_prov("alpha")], [_prov("beta")]
    out = _run(tmp_path, _pre(pre) + _end(end), _stubs(engine_op=False), pre=pre, end=end, native=True)
    assert out["halted"] is None
    assert [call["opts"]["agentType"] for call in out["calls"]] == ["alpha:worker", "beta:worker"]


@needs_node
def test_the_provider_prompt_instructs_rag_degraded_and_a_thin_row_and_keeps_the_not_low_rule(tmp_path: Path) -> None:
    provs = [_prov("example-retrieval-repo-ue-addon", "ue-research-belt")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert '"rag_degraded": "<the health line>"' in prompt
    assert "thin_corpus row" in prompt and "{topic, owner, note}" in prompt
    assert "never leave findings and thin_corpus both empty" in prompt
    assert "not a reason to mark a decision low" in prompt


@needs_node
def test_the_prompt_names_output_path_dir_sizing_root_and_ask(tmp_path: Path) -> None:
    provs = [_prov("example-retrieval-repo-ue-addon", "ue-research-belt")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    run_dir = f"{REPO}/state/warp/r1"
    assert f"output_path: {run_dir}/pre-planning/example-retrieval-repo-ue-addon/corpus-basis.md" in prompt
    assert f"output_dir: {run_dir}/pre-planning/example-retrieval-repo-ue-addon\n" in prompt
    assert "state/sizings/s.yaml" in prompt and f"repo_root: {REPO}" in prompt and ASK in prompt


@needs_node
def test_end_of_run_prompt_names_changed_paths_and_the_found_material_path(tmp_path: Path) -> None:
    provs = [_prov("alpha", "aligner")]
    out = _run(tmp_path, _end(provs), _stubs(), end=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert "changed paths: Source/A.cpp, Source/B.h" in prompt
    assert f"research-found-material.json: {REPO}/state/warp/r1/research-found-material.json" in prompt
    assert f"output_path: {REPO}/state/warp/r1/end-of-run/alpha.md" in prompt
    assert "never put PASS, FINDING or MISS on a section header" in prompt
    assert "Label any other observation minor or disclosed" in prompt
    assert out["halted"] is None


@needs_node
def test_a_missing_provider_halts_agent_missing_with_no_spawn(tmp_path: Path) -> None:
    provs = [_prov("alpha", missing=True), _prov("beta")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    assert [c["opts"]["agentType"] for c in out["calls"] if c["kind"] == "agent"] == ["beta:worker"]
    assert out["halted"]["halted"] == "research_belt"
    assert (out["halted"]["cause"], out["halted"]["plugin"]) == ("agent_missing", "alpha")


@needs_node
@pytest.mark.parametrize(
    "reply, fragment",
    [
        ({"value": None}, "returned no reply"),
        ({"throw": "boom"}, "threw: boom"),
    ],
)
def test_a_null_or_throwing_agent_is_agent_failed_quoting_it(tmp_path: Path, reply: dict, fragment: str) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs), _stubs(replies={"pre-planning:alpha": reply}), pre=provs)
    assert out["halted"]["cause"] == "agent_failed"
    assert fragment in out["halted"]["reason"]
    assert not [c for c in out["calls"] if c["kind"] == "op"]


@needs_node
def test_every_failure_is_reported_and_the_first_in_plugin_order_names_the_halt(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta")]
    gate = {"verdict": "halt", "cause": "output_missing", "plugin": "alpha", "reason": "alpha wrote nothing"}
    replies = {"pre-planning:beta": {"throw": "boom"}}
    out = _run(tmp_path, _pre(provs), _stubs(gate, replies), pre=provs)
    halted = out["halted"]
    assert (halted["cause"], halted["plugin"]) == ("output_missing", "alpha")
    assert [(f["plugin"], f["cause"]) for f in halted["failures"]] == [("alpha", "output_missing"), ("beta", "agent_failed")]
    gated = [c for c in out["calls"] if c["kind"] == "op"][0]["params"]["providers"]
    assert [p["plugin"] for p in gated] == ["alpha"]


@needs_node
def test_a_gate_reply_with_no_verdict_is_a_halt_never_a_pass(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    for gate in ({}, None, "text"):
        out = _run(tmp_path, _pre(provs), _stubs(gate), pre=provs)
        assert out["halted"]["cause"] == "gate_failed", gate
        assert out["basis"] == ""


_PROSE = "coordinator-invoke dispatch.research_belt_gate ran once (PowerShell, no reconcile needed) with params {\"slot\": \"pre-planning\"}"


@needs_node
def test_relay_prose_without_a_verdict_halts_relay_unparseable_quoting_the_relay_never_the_provider(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    replies = {"pre-planning:alpha": {"value": "DONE provider wrote corpus-basis"}}
    for bad in (_PROSE, {"stdout": _PROSE}, {"verdict": _PROSE}, {"foo": "bar"}, {"verdict": "see " + json.dumps({"slot": "pre-planning"})}):
        out = _run(tmp_path, _pre(provs), _stubs(bad, replies, engine_op=False), pre=provs)
        halted = out["halted"]
        assert halted["cause"] == "relay_unparseable", bad
        assert "ran once" in halted["reason"] or "foo" in halted["reason"] or "slot" in halted["reason"], bad
        assert "provider reply" not in halted["reason"] and "DONE provider" not in halted["reason"], bad
        assert all(f["cause"] != "output_malformed" for f in halted["failures"]), bad


@needs_node
def test_a_throwing_gate_halts_gate_failed_and_quotes_no_provider_reply(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    replies = {"pre-planning:alpha": {"value": "DONE provider wrote corpus-basis"}}
    stubs = _stubs(replies=replies).replace("return _gate; };", "throw new Error('engineOp unavailable'); };")
    out = _run(tmp_path, _pre(provs), stubs, pre=provs)
    halted = out["halted"]
    assert halted["cause"] == "gate_failed"
    assert "engineOp unavailable" in halted["reason"]
    assert "provider reply" not in halted["reason"] and "DONE provider" not in halted["reason"]


@needs_node
def test_a_gate_refusal_naming_a_plugin_still_attributes_to_that_plugin(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    gate = {"verdict": "halt", "cause": "output_malformed", "plugin": "beta", "reason": "bad json"}
    out = _run(tmp_path, _pre(provs), _stubs(gate, engine_op=False), pre=provs)
    assert (out["halted"]["plugin"], out["halted"]["cause"]) == ("beta", "output_malformed")


@needs_node
def test_a_knowledge_gap_names_each_commission_row_the_raising_plugin_and_the_refire(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    gate = {
        "verdict": "halt", "cause": "knowledge_gap", "plugin": "alpha", "reason": "D2 is low",
        "commissions": [{"id": "C1", "decision_id": "D2", "question": "how does the cable constrain?"}],
    }
    out = _run(tmp_path, _pre(provs), _stubs(gate), pre=provs)
    action = out["halted"]["next_action"]
    assert out["halted"]["cause"] == "knowledge_gap"
    assert "C1 (decision D2): how does the cable constrain?" in action
    assert "raised by the alpha provider" in action and "refire" in action


@needs_node
def test_every_provider_abstaining_is_a_recorded_skip_never_a_halt(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    replies = {"pre-planning:alpha": {"value": "ABSTAIN: not UE research"}, "pre-planning:beta": {"value": "  abstain"}}
    out = _run(tmp_path, _pre(provs), _stubs(replies=replies), pre=provs)
    assert out["halted"] is None
    assert not [c for c in out["calls"] if c["kind"] == "op"]
    skipped = out["report"]["skipped"]
    assert [(s["plugin"], s["slot"]) for s in skipped] == [("alpha", "pre-planning"), ("beta", "pre-planning")]
    assert "not UE research" in skipped[0]["reason"]
    assert out["basis"] == "" and out["found"] == ""


def test_mandatory_with_no_provider_emits_both_legs_carrying_tshirt_and_without_it_nothing() -> None:
    for leg in (_pre([], mandatory=True), _end([], mandatory=True)):
        text = "\n".join(leg)
        assert "mandatory: true, tshirt: _gate?.tshirt ?? null" in text
    assert "tshirt: opts.tshirt ?? null" in "\n".join(legs.prelude_js([], [], mandatory=True))
    assert "tshirt" not in "\n".join(legs.prelude_js([_prov("alpha")], []))
    assert _pre([], mandatory=False) == [] and _end([], mandatory=False) == []
    assert legs.prelude_js([], [], mandatory=False) == []


@needs_node
def test_a_mandatory_leg_with_no_provider_calls_the_gate_with_the_tshirt(tmp_path: Path) -> None:
    body = _pre([], mandatory=True)
    out = _run_mandatory(tmp_path, body, [], {})
    ops = [c for c in out["calls"] if c["kind"] == "op"]
    assert len(ops) == 1 and ops[0]["op"] == legs.OP_RESEARCH_BELT_GATE
    assert ops[0]["params"]["providers"] == [] and "tshirt" in ops[0]["params"]


@needs_node
def test_a_mandatory_leg_whose_providers_all_abstain_does_not_call_the_gate(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    body = legs.pre_planning_leg_js(provs, repo_root=REPO, ask_text=ASK, mandatory=True)
    script_pre = "\n".join(legs.prelude_js(provs, (), mandatory=True))
    assert "!skipped.length" in script_pre
    out = _run_mandatory(tmp_path, body, provs, {"pre-planning:alpha": {"value": "ABSTAIN: not UE research"}})
    assert out["halted"] is None
    assert not [c for c in out["calls"] if c["kind"] == "op"]
    assert len(out["report"]["skipped"]) == 1


@needs_node
def test_one_abstaining_provider_is_skipped_and_the_gate_sees_only_the_succeeding_one(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    replies = {"pre-planning:alpha": {"value": "ABSTAIN: not UE research"}}
    out = _run(tmp_path, _pre(provs), _stubs(replies=replies), pre=provs)
    assert out["halted"] is None
    gated = [c for c in out["calls"] if c["kind"] == "op"][0]["params"]["providers"]
    assert [p["plugin"] for p in gated] == ["beta"]
    assert [s["plugin"] for s in out["report"]["skipped"]] == ["alpha"]
    assert out["basis"]


@needs_node
def test_a_json_only_provider_is_never_briefed_for_corpus_basis_and_a_default_one_is(tmp_path: Path) -> None:
    only = {**_prov("alpha", "belt"), "output_contract": "json-only"}
    both = {**_prov("beta", "other"), "output_contract": "json-and-basis"}
    plain = _prov("gamma", "third")
    provs = [only, both, plain]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompts = {c["opts"]["label"]: c["prompt"] for c in out["calls"] if c["kind"] == "agent"}
    assert "corpus-basis" not in prompts["pre-planning:alpha"]
    assert "research-found-material.json" in prompts["pre-planning:alpha"]
    for label in ("pre-planning:beta", "pre-planning:gamma"):
        assert "Write corpus-basis.md at output_path" in prompts[label]
    gated = [c for c in out["calls"] if c["kind"] == "op"][0]["params"]["providers"]
    assert [p.get("output_contract") for p in gated] == ["json-only", "json-and-basis", None]


@needs_node
def test_an_output_missing_halt_quotes_the_provider_reply_and_a_gap_halt_does_not(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    replies = {"pre-planning:alpha": {"value": "DONE but python -m example_retrieval_repo_ue_addon.research_belts emit was denied"}}
    for cause, quoted in (("output_missing", True), ("output_malformed", True), ("knowledge_gap", False)):
        gate = {"verdict": "halt", "cause": cause, "plugin": "alpha", "reason": "no json"}
        out = _run(tmp_path, _pre(provs), _stubs(gate, replies), pre=provs)
        assert out["halted"]["cause"] == cause
        assert ("provider reply: DONE but python -m example_retrieval_repo_ue_addon" in out["halted"]["reason"]) is quoted, cause


@needs_node
def test_without_engine_op_one_op_relay_agent_runs_the_gate(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs), _stubs(engine_op=False), pre=provs)
    relays = [c for c in out["calls"] if c["kind"] == "agent" and c["opts"]["label"] == "research-belt-gate"]
    assert len(relays) == 1 and relays[0]["opts"]["agentType"] == "coordinator:op-relay"
    assert f"coordinator-invoke {legs.OP_RESEARCH_BELT_GATE}" in relays[0]["prompt"]
    assert f" --repo '{REPO}'" in relays[0]["prompt"]
    assert out["halted"] is None and out["basis"]


def _clip_inside_thin(gate: dict) -> str:
    full = json.dumps({**gate, "thin": [{"owner": "ue-addon", "topic": "t" * 400} for _ in range(6)]})
    return full[: full.index('"thin"') + 700]


@needs_node
def test_a_gate_reply_clipped_mid_json_is_named_relay_truncation_never_read_as_a_verdict(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    ok_clipped = _clip_inside_thin({k: v for k, v in _OK_GATE.items() if k not in ("thin", "findings")})
    gap = {"verdict": "research_belt", "cause": "knowledge_gap", "plugin": "alpha", "reason": "thin"}
    leg = json.dumps({"verdict": "research_leg", "commissions": [{"id": "alpha/G1", "question": "q" * 900}]})
    for bad in (ok_clipped, {"stdout": ok_clipped}, _clip_inside_thin(gap), leg[:60], '{"verdict": "o'):
        with pytest.raises(ValueError):
            json.loads(bad if isinstance(bad, str) else bad["stdout"])
        out = _run(tmp_path, _pre(provs), _stubs(bad, engine_op=False), pre=provs)
        assert out["halted"]["cause"] == "relay_unparseable", bad
        assert "relay truncation" in out["halted"]["reason"] and "re-run the op" in out["halted"]["reason"], bad


@needs_node
def test_an_unparseable_reply_that_is_not_cut_json_is_not_named_truncation(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs), _stubs("not json at all", engine_op=False), pre=provs)
    assert out["halted"]["cause"] == "relay_unparseable"
    assert "relay truncation" not in out["halted"]["reason"]


@needs_node
def test_a_json_rpc_envelope_from_the_relay_is_unwrapped_and_an_unreadable_reply_has_its_own_cause(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    gap = {"verdict": "research_belt", "cause": "knowledge_gap", "plugin": "alpha", "reason": "thin",
           "commissions": [{"id": "alpha/G1", "question": "q"}]}
    envelopes = {
        "object": {"jsonrpc": "2.0", "id": 1, "result": _OK_GATE},
        "string": json.dumps({"jsonrpc": "2.0", "id": 1, "result": _OK_GATE}),
        "in_verdict": {"verdict": json.dumps({"jsonrpc": "2.0", "id": 1, "result": _OK_GATE})},
        "stdout": {"stdout": json.dumps({"jsonrpc": "2.0", "id": 1, "result": _OK_GATE})},
        "prose_around_json": {"verdict": "coordinator-invoke dispatch.research_belt_gate returned JSON-RPC result (id 1): "
                              + json.dumps({"jsonrpc": "2.0", "id": 1, "result": _OK_GATE}) + " so the verdict is ok."},
    }
    for name, env in envelopes.items():
        out = _run(tmp_path, _pre(provs), _stubs(env, engine_op=False), pre=provs)
        assert out["halted"] is None and "D1, D2" in out["basis"], name
    wrapped = _run(tmp_path, _pre(provs), _stubs({"jsonrpc": "2.0", "id": 1, "result": gap}, engine_op=False), pre=provs)
    assert wrapped["halted"]["cause"] == "knowledge_gap" and wrapped["halted"]["commissions"] == gap["commissions"]
    for bad in ("not json at all", {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "boom"}},
                {"verdict": "the gate refused with verdict coordinator-invoke dispatch.research_belt_gate returned "
                            "JSON-RPC result (id 1), verdict: research_leg"}):
        out = _run(tmp_path, _pre(provs), _stubs(bad, engine_op=False), pre=provs)
        assert out["halted"]["cause"] == "relay_unparseable" and out["halted"]["cause"] != "output_malformed"


@needs_node
def test_carried_commissions_reach_the_research_stage_prompt_as_questions(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    gate = {**_OK_GATE, "commissions": [{"id": "alpha/G1", "decision_id": "alpha/D2", "question": "how does netphysics replicate"}]}
    out = _run(tmp_path, _pre(provs, research=True), _stubs(gate), pre=provs)
    assert out["halted"] is None
    assert "alpha/G1: how does netphysics replicate" in out["basis"]
    bare = _run(tmp_path, _pre(provs, research=True), _stubs({"verdict": "ok", "commissions": [{"id": "a/G1", "question": "q1"}]}), pre=provs)
    assert "a/G1: q1" in bare["basis"]


@needs_node
def test_the_staged_twin_calls_the_gate_alone(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs, spawn=False), _stubs(), pre=provs)
    assert not [c for c in out["calls"] if c["kind"] == "agent"]
    assert len([c for c in out["calls"] if c["kind"] == "op"]) == 1
    assert out["basis"]
    missing = _run(tmp_path, _pre([_prov("alpha", missing=True)], spawn=False), _stubs(), pre=[_prov("alpha")])
    assert missing["halted"]["cause"] == "agent_missing"


@needs_node
def test_aligner_findings_are_carried_and_never_halt(tmp_path: Path) -> None:
    provs = [_prov("alpha", "aligner")]
    gate = {"verdict": "ok", "findings": [{"id": "F1", "line": "FINDING x"}], "thin": []}
    out = _run(tmp_path, _end(provs), _stubs(gate), end=provs)
    assert out["halted"] is None
    assert out["report"]["findings"] == gate["findings"]


@needs_node
def test_a_halted_run_runs_no_leg_and_declaration_issues_ride_the_report(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    body = ["_halted = { halted: 'earlier' };", *_pre(provs)]
    out = _run(tmp_path, body, _stubs(), issues=["x: bad", "x: bad"], pre=provs)
    assert not out["calls"] and out["halted"] == {"halted": "earlier"}
    assert out["report"]["issues"] == ["x: bad"]


@needs_node
def test_a_basis_clause_is_capped_and_cut_at_a_sentence(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    gate = {"verdict": "ok", "decision_ids": [f"D{i}" for i in range(1200)], "findings": []}
    out = _run(tmp_path, _pre(provs), _stubs(gate), pre=provs)
    assert out["basis"].startswith(legs.BASIS_MARK) and len(out["basis"]) <= legs.BLOCK_CHAR_CAP
    assert out["found"] == ""


@needs_node
def test_the_emitted_legs_parse_as_one_script(tmp_path: Path) -> None:
    pre, end = [_prov("alpha")], [_prov("beta", "aligner", missing=True)]
    body = ["(async () => {", *legs.prelude_js(pre, end), *_pre(pre), *_end(end), "})();"]
    path = tmp_path / "parse.js"
    path.write_text("\n".join(body), encoding="utf-8")
    proc = subprocess.run(
        [NODE, "--check", str(path)], capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr


def _plugin_agent(root: Path, name: str) -> None:
    path = root / "agents" / "worker.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: worker\nmodel: sonnet\n---\nbody {name}\n", encoding="utf-8")


def _home_with(tmp_path: Path, key: str, install: Path) -> Path:
    home = tmp_path / "home"
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {key: [{"scope": "user", "installPath": str(install)}]}}), encoding="utf-8"
    )
    return home


def _marketplace(root: Path, plugin: str, source: str) -> Path:
    claude = root / ".claude-plugin"
    claude.mkdir(parents=True)
    (claude / "marketplace.json").write_text(
        json.dumps({"name": "m", "plugins": [{"name": plugin, "source": source}]}), encoding="utf-8"
    )
    nested = (root / source).resolve()
    _plugin_agent(nested, plugin)
    return nested


@pytest.mark.parametrize("layout", ["direct", "marketplace-nested"])
def test_the_guard_admits_a_provider_agent_from_an_installed_plugin(tmp_path: Path, layout: str) -> None:
    install = tmp_path / "installs" / "fixture-belt"
    if layout == "direct":
        _plugin_agent(install, "fixture-belt")
    else:
        _marketplace(install, "fixture-belt", "./plugin/fixture-belt")
    home = _home_with(tmp_path, "fixture-belt@fixture-market", install)
    plugins_root = home / ".claude" / "plugins"

    assert "fixture-belt:worker" in guard._manifest_style_plugin_roster(plugins_root)
    assert "fixture-belt:worker" in guard._load_plugin_roster(str(home))
    candidates = guard._plugin_definition_candidates(plugins_root, "fixture-belt", "worker")
    assert any(c.is_file() for c in candidates)
    assert guard.plugin_agent_model("fixture-belt:worker", home=str(home))[0] == "sonnet"


def test_the_guard_still_refuses_an_agent_the_nested_plugin_does_not_ship(tmp_path: Path) -> None:
    install = tmp_path / "installs" / "fixture-belt"
    _marketplace(install, "fixture-belt", "./plugin/fixture-belt")
    home = _home_with(tmp_path, "fixture-belt@fixture-market", install)
    roster = guard._load_plugin_roster(str(home))
    assert "fixture-belt:ghost" not in roster
    assert "other-plugin:worker" not in roster


def test_a_marketplace_source_escaping_its_root_is_not_followed(tmp_path: Path) -> None:
    install = tmp_path / "installs" / "fixture-belt"
    outside = tmp_path / "outside"
    _plugin_agent(outside, "escape")
    claude = install / ".claude-plugin"
    claude.mkdir(parents=True)
    (claude / "marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "fixture-belt", "source": "../../outside"}]}), encoding="utf-8"
    )
    home = _home_with(tmp_path, "fixture-belt@fixture-market", install)
    assert "fixture-belt:worker" not in guard._load_plugin_roster(str(home))


def test_resolver_roots_and_guard_roster_agree_on_a_nested_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = tmp_path / "installs" / "fixture-belt"
    nested = _marketplace(install, "fixture-belt", "./plugin/fixture-belt")
    home = _home_with(tmp_path, "fixture-belt@fixture-market", install)
    assert nested in [r.resolve() for r in installed_plugin_roots(home / ".claude")]
    assert "fixture-belt:worker" in guard._load_plugin_roster(str(home))


@pytest.mark.parametrize("domain_word", ["unreal", "ue5", "ue4", "engine", "cpp", "blueprint", "game", "example-game-repo"])
def test_neither_leg_head_names_a_domain(domain_word: str) -> None:
    run_dir = "(REPO_ROOT + '/state/warp/' + _runId)"
    for script in (
        legs._pre_prompt_js(REPO, "", run_dir),
        legs._end_prompt_js(REPO, "", run_dir, "_changedPaths"),
    ):
        head = script.split("repo_root: ")[0].lower()
        assert "plugin-declared" in head
        assert domain_word not in head


def test_a_long_ask_is_cut_in_both_leg_prompts() -> None:
    long_ask = "x" * (legs.ASK_PROMPT_CHAR_CAP * 3)
    pre = "\n".join(legs.pre_planning_leg_js([_prov("alpha")], repo_root=REPO, ask_text=long_ask))
    end = "\n".join(legs.end_of_run_leg_js([_prov("alpha")], repo_root=REPO, ask_text=long_ask))
    for script in (pre, end):
        assert "x" * legs.ASK_PROMPT_CHAR_CAP in script and "x" * (legs.ASK_PROMPT_CHAR_CAP + 1) not in script
        assert "[ask cut]" in script
    short = "\n".join(legs.pre_planning_leg_js([_prov("alpha")], repo_root=REPO, ask_text=ASK))
    assert "[ask cut]" not in short and ASK in short


_GAP_HALT = {"verdict": "research_belt", "cause": "knowledge_gap", "plugin": "alpha", "reason": "D2 is low",
             "commissions": [{"id": "alpha/G1", "decision_id": "alpha/D2", "question": "how does the cable constrain?"}]}


@needs_node
def test_an_engine_op_reply_carrying_a_gap_halt_as_a_json_string_keeps_its_cause(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    for reply in ({"verdict": json.dumps(_GAP_HALT)}, json.dumps(_GAP_HALT), {"result": _GAP_HALT}):
        out = _run(tmp_path, _pre(provs), _stubs(reply), pre=provs)
        assert out["halted"]["cause"] == "knowledge_gap", reply
        assert out["halted"]["commissions"] == _GAP_HALT["commissions"]


def _leg_stubs(first: dict, second: dict) -> str:
    return (
        f"const _first = {json.dumps(first)}; const _second = {json.dumps(second)};\n"
        "const log = () => {};\n"
        "const agent = async (prompt, opts) => { calls.push({ kind: 'agent', opts, prompt }); return 'DONE ' + opts.label; };\n"
        "const engineOp = async (op, params) => { calls.push({ kind: 'op', op, params }); return params.answers ? _second : _first; };\n"
    )


_LEG_REPLY = {
    "verdict": "research_leg", "cause": None, "decision_ids": ["alpha/D2"], "low_confidence_ids": ["alpha/D2"], "gap_ids": [],
    "commissions": [
        {"id": "alpha/G1", "plugin": "alpha", "question": "q1", "suggested_sources": ["Engine/X.h"]},
        {"id": "alpha/ground-D2", "plugin": "alpha", "decision_id": "alpha/D2", "question": "Ground decision alpha/D2: census_in_progress_retry"},
    ],
    "thin": [], "findings": [],
}


@needs_node
def test_a_research_leg_reply_spawns_one_specialist_per_commission_then_regates_with_answers(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    answered = {**_OK_GATE, "answered_ids": ["alpha/G1", "alpha/ground-D2"], "answers_dir": "/repo/state/warp/r1/pre-planning/research-leg"}
    out = _run(tmp_path, _pre(provs), _leg_stubs(_LEG_REPLY, answered), pre=provs)
    assert out["halted"] is None
    specialists = [c for c in out["calls"] if c["kind"] == "agent" and c["opts"]["agentType"] == "coordinator:research-specialist"]
    assert [c["opts"]["label"] for c in specialists] == ["research-leg:alpha/G1", "research-leg:alpha/ground-D2"]
    first = specialists[0]["prompt"]
    assert "output_path: /repo/state/warp/r1/pre-planning/research-leg/alpha__G1.json" in first
    assert "commission: alpha/G1" in first and "plugin prefix included, verbatim" in first
    assert "question: q1" in first and "suggested_sources: Engine/X.h" in first and "census_in_progress" in first
    ops = [c for c in out["calls"] if c["kind"] == "op"]
    assert len(ops) == 2 and "answers" not in ops[0]["params"] and ops[1]["params"]["answers"] is True
    order = [c["kind"] + ":" + (c["opts"]["agentType"] if c["kind"] == "agent" else "gate") for c in out["calls"]]
    assert order.index("agent:alpha:worker") < order.index("op:gate") < order.index("agent:coordinator:research-specialist")
    assert "Research answers: alpha/G1, alpha/ground-D2 at /repo/state/warp/r1/pre-planning/research-leg" in out["basis"]
    assert "cite the answer id" in out["basis"]


@needs_node
def test_the_research_leg_runs_commissions_in_batches_of_eight(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    many = {**_LEG_REPLY, "commissions": [{"id": f"alpha/G{i}", "plugin": "alpha", "question": "q"} for i in range(10)]}
    stubs = (
        f"const _first = {json.dumps(many)}; const _second = {json.dumps(_OK_GATE)}; let live = 0; let peak = 0;\n"
        "const log = () => {};\n"
        "const agent = async (prompt, opts) => { calls.push({ kind: 'agent', opts, prompt });\n"
        "  if (!opts.label.startsWith('research-leg:')) return 'DONE';\n"
        "  live++; peak = Math.max(peak, live); await new Promise((r) => setTimeout(r, 5)); live--; calls.push({ kind: 'peak', peak }); return 'DONE'; };\n"
        "const engineOp = async (op, params) => { calls.push({ kind: 'op', op, params }); return params.answers ? _second : _first; };\n"
    )
    out = _run(tmp_path, _pre(provs), stubs, pre=provs)
    assert out["halted"] is None
    assert max(c["peak"] for c in out["calls"] if c["kind"] == "peak") == 8
    assert len([c for c in out["calls"] if c["kind"] == "agent" and c["opts"]["label"].startswith("research-leg:")]) == 10


@needs_node
def test_an_unanswered_commission_halts_knowledge_gap_naming_it_and_never_says_fix_the_agent(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    halt = {**_GAP_HALT, "reason": "unanswered: alpha/G1"}
    out = _run(tmp_path, _pre(provs), _leg_stubs(_LEG_REPLY, halt), pre=provs)
    assert out["halted"]["cause"] == "knowledge_gap" and out["basis"] == ""
    action = out["halted"]["next_action"]
    assert "alpha/G1 (decision alpha/D2): how does the cable constrain?" in action
    assert "Fix the" not in action and "research leg could not answer" in action


@needs_node
def test_a_failing_specialist_leaves_the_verdict_to_the_gate(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    stubs = _leg_stubs(_LEG_REPLY, _GAP_HALT).replace(
        "calls.push({ kind: 'agent', opts, prompt }); return",
        "calls.push({ kind: 'agent', opts, prompt }); if (opts.label.startsWith('research-leg:')) throw new Error('boom'); return",
    )
    out = _run(tmp_path, _pre(provs), stubs, pre=provs)
    assert out["halted"]["cause"] == "knowledge_gap"
    assert [c["params"].get("answers") for c in out["calls"] if c["kind"] == "op"] == [None, True]


@needs_node
def test_the_end_of_run_slot_never_runs_the_research_leg(tmp_path: Path) -> None:
    provs = [_prov("alpha", "aligner")]
    out = _run(tmp_path, _end(provs), _leg_stubs(_LEG_REPLY, _OK_GATE), end=provs)
    assert not [c for c in out["calls"] if c["kind"] == "agent" and c["opts"]["agentType"] == "coordinator:research-specialist"]
    assert out["halted"]["cause"] == "output_malformed"


_CONDENSED = "The gate ran and printed a long JSON report (about 110 lines) covering the decisions, thin spots and findings; it looks fine overall."


def _schema_bound_relay_stubs(gate: dict) -> str:
    """A relay that fills only the fields its schema declares; a field the schema omits is condensed into stdout prose."""
    return (
        f"const _gate = {json.dumps(gate)}; const _condensed = {json.dumps(_CONDENSED)};\n"
        "const log = () => {};\n"
        "const agent = async (prompt, opts) => { calls.push({ kind: 'agent', opts, prompt });\n"
        "  if (opts.label !== 'research-belt-gate') return 'DONE ' + opts.label;\n"
        "  const props = (opts.schema && opts.schema.properties) || {}; const out = { stdout: _condensed };\n"
        "  for (const k of Object.keys(_gate)) if (props[k]) out[k] = _gate[k];\n"
        "  return out; };\n"
    )


@needs_node
def test_a_long_gate_reply_with_verdict_ok_reaches_the_engine_as_schema_fields_not_condensed_stdout(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    big = {**_OK_GATE, "findings": [{"tool": "project_rag", "query": f"q{i}", "cite": f"Engine/X.h:{i}", "summary": "s" * 40} for i in range(120)]}
    out = _run(tmp_path, _pre(provs), _schema_bound_relay_stubs(big), pre=provs)
    assert out["halted"] is None, out["halted"]
    assert "D1, D2" in out["basis"]
    relay = [c for c in out["calls"] if c["kind"] == "agent" and c["opts"]["label"] == "research-belt-gate"][0]
    assert relay["opts"]["schema"]["required"] == ["verdict"]
    assert "stdout" not in relay["opts"]["schema"]["required"]


@needs_node
def test_a_condensed_relay_reply_with_no_verdict_field_still_halts_relay_unparseable(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs), _stubs({"stdout": _CONDENSED}, engine_op=False), pre=provs)
    assert out["halted"]["cause"] == "relay_unparseable"


def _gate_reply_fields() -> set[str]:
    import ast

    from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate_op

    tree = ast.parse(Path(gate_op.__file__).read_text(encoding="utf-8"))
    fields: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"_reply", "_halt"}:
            fields |= {k.arg for k in node.keywords if k.arg}
        if isinstance(node, ast.FunctionDef) and node.name == "_reply":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Dict):
                    fields |= {k.value for k in sub.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    return fields - {"extra"}


def test_the_relay_schema_declares_every_top_level_field_the_gate_can_reply_with() -> None:
    import re

    src = legs._HELPERS_JS
    block = src[src.index("schema: { type: 'object', properties: {"):src.index("required: ['verdict']")]
    declared = set(re.findall(r"(?:^|[{,]\s*)([a-z_]+):\s*\{\s*type:", block, re.M))
    gate_fields = _gate_reply_fields()
    assert {"verdict", "written", "carried", "answered_ids", "answers_dir", "commissions"} <= gate_fields
    assert gate_fields - declared == set(), gate_fields - declared


@needs_node
def test_the_provider_prompt_asks_for_sha_pinned_cites_and_a_bearing_mark(tmp_path: Path) -> None:
    provs = [_prov("example-retrieval-repo-ue-addon", "ue-research-belt")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert "@<sha>" in prompt and '"bearing": false' in prompt


def test_the_end_of_run_leg_passes_the_changed_paths_to_the_gate_and_asks_for_belt_self_labels() -> None:
    script = "\n".join(_end([_prov("alpha")], changed_paths_js="_diffPaths"))
    assert "writes: _diffPaths" in script
    assert "belt-self:" in script
    assert "writes: opts.writes.map(String)" in legs._HELPERS_JS
    assert "writes:" not in "\n".join(_pre([_prov("alpha")])).split("_beltLeg('pre-planning'", 1)[1].split("await", 1)[0]


def _fold_the_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    prelude = legs.prelude_js
    monkeypatch.setattr(legs, "prelude_js", lambda *a, **k: ask_compose._fold_belt_gate_relay(prelude(*a, **k)))


def _finalised(tmp_path: Path, stubs: str, provs: list[dict]) -> dict:
    from coordinator_core.ops.dispatch_emit import halt_refire as hr

    fin = hr.refire_next_action_js(json.dumps("Workflow({name: \"coordinator:engine-ask\", args: {\"sizing\": \"s\"}})"),
                                   "_halted.next_action", "_halted.halted", "'why'", host=None)
    return _run(tmp_path, [*_pre(provs), fin, "_refireNextAction();"], stubs, pre=provs)["halted"]


@needs_node
def test_a_folded_gate_with_no_engine_op_logs_an_advisory_and_the_run_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire as hr

    _fold_the_relay(monkeypatch)
    provs = [_prov("alpha")]
    fin = hr.refire_next_action_js(json.dumps("Workflow({name: \"coordinator:engine-ask\", args: {\"sizing\": \"s\"}})"),
                                   "_halted.next_action", "_halted.halted", "'why'", host=None)
    out = _run(tmp_path, [*_pre(provs), fin, "_refireNextAction();"], _stubs(engine_op=False), pre=provs)
    assert not out.get("halted")


@needs_node
def test_a_throwing_engine_op_keeps_gate_failed_and_the_workflow_refire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire as hr

    _fold_the_relay(monkeypatch)
    provs = [_prov("alpha")]
    stubs = _stubs().replace("return _gate; };", "throw new Error('engineOp unavailable'); };")
    halted = _finalised(tmp_path, stubs, provs)
    assert halted["cause"] == "gate_failed"
    action = halted["next_action"]
    assert action["kind"] == hr.REFIRE_KIND and "Workflow(" in action["call"]
