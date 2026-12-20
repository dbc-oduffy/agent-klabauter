"""research_belt_legs: the emitted JS legs run under node against a stubbed `agent` with no `engineOp`, and the
unenumerated-agent guard admits a provider agent from an installed plugin in both install layouts."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import coordinator_core.hooks.block_unenumerated_agent_type as guard
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import research_belt_legs as legs
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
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


def _run(tmp_path: Path, body: list[str], stubs: str, *, issues=(), pre=(), end=(), alias: bool = False, resize_to: str | None = None) -> dict:
    sizing_decl = "let" if resize_to else "const"
    script = "\n".join(
        [
            "(async () => {",
            *([ASK_MANIFEST_MARKER] if alias else []),
            "let _halted = null; const _runId = 'r1'; " + sizing_decl + " _sizingRel = 'state/sizings/s.yaml'; const REPO_ROOT = " + json.dumps(REPO) + ";",
            "const _changedPaths = ['Source/A.cpp', 'Source/B.h']; const calls = [];",
            stubs,
            *legs.prelude_js(pre, end, issues=issues),
            *([f"_sizingRel = {json.dumps(resize_to)};"] if resize_to else []),
            *body,
            "console.log(JSON.stringify({ halted: _halted, basis: _beltBasis, found: _beltFound, report: _beltReport, calls }));",
            "})().catch((e) => { console.error(e); process.exit(1); });",
        ]
    )
    if alias:
        minified = ask_compose._script_minify.minify_code(script, ask_compose._minify_protected)
        script = ask_compose._join_code_lines(ask_compose._alias_code_idioms(minified))
        assert "typeof _beltSidecar===" in script
    path = tmp_path / "leg.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _stubs(replies: dict | None = None) -> str:
    return (
        f"const _replies = {json.dumps(replies or {})};\n"
        "const log = () => {};\n"
        "const agent = async (prompt, opts) => { calls.push({ kind: 'agent', opts, prompt });\n"
        "  const r = _replies[opts.label]; if (r && r.throw) throw new Error(r.throw);\n"
        "  return r === undefined ? 'DONE ' + opts.label : r.value; };\n"
    )


def _pre(provs, **kw) -> list[str]:
    return legs.pre_planning_leg_js(provs, repo_root=REPO, ask_text=ASK, **kw)


def _end(provs, **kw) -> list[str]:
    return legs.end_of_run_leg_js(provs, repo_root=REPO, ask_text=ASK, **kw)


def test_no_provider_emits_nothing() -> None:
    assert legs.prelude_js([], [], issues=["ignored"]) == []
    assert _pre([]) == []
    assert _end([]) == []


def test_the_prelude_carries_no_gate_step_relay_or_engine_op_binding() -> None:
    prelude = "\n".join(legs.prelude_js([_prov("alpha")], [_prov("beta", "aligner")]))
    legs_text = "\n".join([*_pre([_prov("alpha")]), *_end([_prov("beta", "aligner")])])
    for text in (prelude, legs_text):
        for token in (
            "_beltGate", "_beltRead", "_beltResearch", "engineOp", "coordinator:op-relay", "relay_unparseable",
            "engine_op_unavailable", "research-belt-gate", "dispatch.research_belt_gate", "workflow.fire", "tshirt", "mandatory",
        ):
            assert token not in text, token
    assert not hasattr(legs, "_RELAY_AGENT_TYPE") and not hasattr(legs, "OP_RESEARCH_BELT_GATE")


@needs_node
def test_two_providers_both_run_natively_and_the_basis_points_at_the_files_ask_stage_publishes(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    assert [c["opts"]["agentType"] for c in out["calls"]] == ["alpha:worker", "beta:other"]
    assert out["halted"] is None
    assert out["basis"].startswith(legs.BASIS_MARK) and f"{REPO}/state/warp/r1/corpus-basis.md" in out["basis"]
    assert "dispatch.ask_stage" in out["basis"]
    assert f"{REPO}/state/warp/r1/pre-planning/<plugin>/corpus-basis.md" in out["basis"]
    assert "unknown_band" in out["basis"] and "never evidence that the basis is missing" in out["basis"]
    assert out["found"].startswith(legs.FOUND_MARK) and f"{REPO}/state/warp/r1/research-found-material.json" in out["found"]
    assert out["report"]["thin"] == [] and out["report"]["findings"] == []


@needs_node
def test_an_idiom_aliased_leg_with_no_sidecar_declared_runs_without_a_reference_error(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs, alias=True)
    assert out["halted"] is None, out["halted"]
    assert [c["opts"]["agentType"] for c in out["calls"]] == ["alpha:worker"]


@needs_node
def test_research_belt_runs_with_the_dotted_codex_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(legs._emit._em_family, "em_family", lambda _root: "codex")
    provs = [_prov("project-rag-ue-addon", "ue-research-belt", model="gpt-6.2-sol")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    assert out["halted"] is None
    assert out["calls"][0]["opts"]["model"] == "gpt-6.2-sol"


@pytest.mark.parametrize("model", ["gpt-6..2-sol", "gpt-6.2-sol.", "gpt-6.2-sol\n", "gpt-6.2-sol';"])
def test_research_belt_refuses_malformed_model_tokens(model: str) -> None:
    provs = [_prov("project-rag-ue-addon", "ue-research-belt", model=model)]
    with pytest.raises(legs._emit.MalformedAgentOverrideError):
        _pre(provs)


@needs_node
def test_the_provider_prompt_instructs_rag_degraded_and_a_thin_row_and_keeps_the_not_low_rule(tmp_path: Path) -> None:
    provs = [_prov("project-rag-ue-addon", "ue-research-belt")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert '"rag_degraded": "<the health line>"' in prompt
    assert "thin_corpus row" in prompt and "{topic, owner, note}" in prompt
    assert "never leave findings and thin_corpus both empty" in prompt
    assert "not a reason to mark a decision low" in prompt


@needs_node
def test_the_prompt_names_output_path_dir_sizing_root_and_ask(tmp_path: Path) -> None:
    provs = [_prov("project-rag-ue-addon", "ue-research-belt")]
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
    assert out["basis"] == ""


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
    out = _run(tmp_path, _pre(provs), _stubs({"pre-planning:alpha": reply}), pre=provs)
    assert out["halted"]["cause"] == "agent_failed"
    assert fragment in out["halted"]["reason"]
    assert out["basis"] == ""


@needs_node
def test_every_failure_is_reported_and_the_first_in_plugin_order_names_the_halt(tmp_path: Path) -> None:
    provs = [_prov("alpha", missing=True), _prov("beta")]
    out = _run(tmp_path, _pre(provs), _stubs({"pre-planning:beta": {"throw": "boom"}}), pre=provs)
    halted = out["halted"]
    assert (halted["cause"], halted["plugin"]) == ("agent_missing", "alpha")
    assert [(f["plugin"], f["cause"]) for f in halted["failures"]] == [("alpha", "agent_missing"), ("beta", "agent_failed")]
    assert "provider reply" not in halted["reason"]


@needs_node
def test_every_provider_abstaining_is_a_recorded_skip_never_a_halt(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    replies = {"pre-planning:alpha": {"value": "ABSTAIN: not UE research"}, "pre-planning:beta": {"value": "  abstain"}}
    out = _run(tmp_path, _pre(provs), _stubs(replies), pre=provs)
    assert out["halted"] is None
    skipped = out["report"]["skipped"]
    assert [(s["plugin"], s["slot"]) for s in skipped] == [("alpha", "pre-planning"), ("beta", "pre-planning")]
    assert "not UE research" in skipped[0]["reason"]
    assert out["basis"] == "" and out["found"] == ""


@needs_node
def test_one_abstaining_provider_is_skipped_and_the_other_still_sets_the_basis(tmp_path: Path) -> None:
    provs = [_prov("alpha"), _prov("beta", "other")]
    out = _run(tmp_path, _pre(provs), _stubs({"pre-planning:alpha": {"value": "ABSTAIN: not UE research"}}), pre=provs)
    assert out["halted"] is None
    assert [s["plugin"] for s in out["report"]["skipped"]] == ["alpha"]
    assert out["basis"]


@needs_node
def test_the_staged_twin_spawns_no_agent_and_a_missing_provider_still_halts(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    out = _run(tmp_path, _pre(provs, spawn=False), _stubs(), pre=provs)
    assert not [c for c in out["calls"] if c["kind"] == "agent"]
    assert out["basis"]
    missing = _run(tmp_path, _pre([_prov("alpha", missing=True)], spawn=False), _stubs(), pre=[_prov("alpha")])
    assert missing["halted"]["cause"] == "agent_missing"


@needs_node
def test_aligner_reports_never_halt_and_the_leg_reads_no_gate_verdict(tmp_path: Path) -> None:
    provs = [_prov("alpha", "aligner")]
    out = _run(tmp_path, _end(provs), _stubs(), end=provs)
    assert out["halted"] is None and out["report"]["findings"] == []


@needs_node
@pytest.mark.parametrize("lines", [40, 41, 110, 400])
def test_a_provider_reply_over_the_relay_line_cap_still_sets_the_basis_and_never_halts(tmp_path: Path, lines: int) -> None:
    long_reply = "\n".join(f"finding line {n}: {{\"verdict\": \"ok\"}}" for n in range(lines))
    pre = [_prov("alpha"), _prov("beta", "other")]
    out = _run(tmp_path, _pre(pre), _stubs({"pre-planning:alpha": {"value": long_reply}}), pre=pre)
    assert out["halted"] is None
    assert out["basis"].startswith(legs.BASIS_MARK)
    assert out["found"].startswith(legs.FOUND_MARK)
    assert out["report"]["skipped"] == [] and out["report"]["findings"] == []
    assert [c["opts"]["agentType"] for c in out["calls"]] == ["alpha:worker", "beta:other"]
    end = [_prov("gamma", "aligner")]
    end_out = _run(tmp_path, _end(end), _stubs({"end-of-run:gamma": {"value": long_reply}}), end=end)
    assert end_out["halted"] is None and end_out["report"]["findings"] == []
    for text in (out["basis"], out["found"]):
        assert "relay_unparseable" not in text


@needs_node
def test_a_provider_reply_of_any_length_is_still_agent_failed_when_null(tmp_path: Path) -> None:
    pre = [_prov("alpha")]
    out = _run(tmp_path, _pre(pre), _stubs({"pre-planning:alpha": {"value": None}}), pre=pre)
    assert out["halted"]["cause"] == "agent_failed" and out["basis"] == ""


@needs_node
def test_a_halted_run_runs_no_leg_and_declaration_issues_ride_the_report(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    body = ["_halted = { halted: 'earlier' };", *_pre(provs)]
    out = _run(tmp_path, body, _stubs(), issues=["x: bad", "x: bad"], pre=provs)
    assert not out["calls"] and out["halted"] == {"halted": "earlier"}
    assert out["report"]["issues"] == ["x: bad"]


@needs_node
def test_a_run_with_only_the_staged_pre_planning_basis_is_pointed_at_it_and_told_unknown_band_is_not_missing(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "state" / "warp" / "ask-20261212T233345-a7a59b"
    staged = run_dir / "pre-planning" / "project-rag-ue-addon" / "corpus-basis.md"
    staged.parent.mkdir(parents=True)
    staged.write_text("# basis\n", encoding="utf-8")
    assert staged.is_file() and not (run_dir / "corpus-basis.md").exists()
    run_dir_posix = run_dir.as_posix()
    provs = [_prov("project-rag-ue-addon")]
    out = _run(tmp_path, _pre(provs, run_dir_js=json.dumps(run_dir_posix)), _stubs(), pre=provs)
    basis = out["basis"]
    assert f"{run_dir_posix}/corpus-basis.md" in basis
    assert f"{run_dir_posix}/pre-planning/<plugin>/corpus-basis.md" in basis
    assert "not judged by the gate" in basis and "staged copy" in basis
    assert "not_found or unknown_band is a thin-corpus note" in basis
    assert "never evidence that the basis is missing" in basis
    assert "never by itself a reason to return no ready plan" in basis
    assert len(basis) <= legs.BLOCK_CHAR_CAP


@needs_node
def test_a_long_run_dir_pointer_is_capped_at_the_block_limit(tmp_path: Path) -> None:
    provs = [_prov("alpha")]
    body = _pre(provs, run_dir_js="'" + "d" * 5000 + "/' + _runId")
    out = _run(tmp_path, body, _stubs(), pre=provs)
    assert len(out["basis"]) <= legs.BLOCK_CHAR_CAP and len(out["found"]) <= legs.BLOCK_CHAR_CAP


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


@needs_node
@pytest.mark.parametrize("contract", ["json-only", "json-and-basis", None])
def test_the_prompt_names_the_exact_found_file_the_gate_reads_so_a_provider_that_wrote_it_is_not_output_missing(
    tmp_path: Path, contract: str | None,
) -> None:
    from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

    prov = {**_prov("game-dev", "ue-corpus-checker"), **({"output_contract": contract} if contract else {})}
    out = _run(tmp_path, _pre([prov]), _stubs(), pre=[prov])
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    line = next(ln for ln in prompt.split("\n") if ln.startswith("found_path: "))
    named = line[len("found_path: "):]
    assert named == f"{REPO}/state/warp/r1/pre-planning/game-dev/research-found-material.json"
    assert "research-found-material.json at found_path" in prompt
    root = tmp_path / "root"
    target = root / Path(named).relative_to(REPO)
    miss = gate._gate({"run_id": "r1", "slot": "pre-planning", "sizing": "state/sizings/s.yaml", "providers": [prov]}, root)
    assert [x["cause"] for x in miss["skipped"]] == ["found_missing"] and "pre-planning/game-dev" in miss["skipped"][0]["message"]
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({
        "schema": "research-found-material", "schema_version": 1, "producer": prov["agent_type"],
        "sizing": "state/sizings/s.yaml", "findings": [], "thin_corpus": [{"topic": "t", "owner": "o", "note": "n"}],
    }), encoding="utf-8")
    got = gate._gate({"run_id": "r1", "slot": "pre-planning", "sizing": "state/sizings/s.yaml", "providers": [prov], "research": True}, root)
    assert got.get("cause") != "output_missing", got


@needs_node
def test_a_resized_run_prompt_names_only_the_new_sizing_and_orders_a_stale_found_file_rewritten(tmp_path: Path) -> None:
    provs = [_prov("game-dev", "ue-corpus-checker")]
    new = "state/sizings/2026-12/new-sizing.yaml"
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs, resize_to=new)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert f"sizing (repo-relative to repo_root): {new}\n" in prompt
    assert "state/sizings/s.yaml" not in prompt
    assert "as the sizing field" in prompt and "rewrite it under this one" in prompt


@needs_node
def test_the_provider_prompt_asks_for_sha_pinned_cites_and_a_bearing_mark(tmp_path: Path) -> None:
    provs = [_prov("project-rag-ue-addon", "ue-research-belt")]
    out = _run(tmp_path, _pre(provs), _stubs(), pre=provs)
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert "@<sha>" in prompt and '"bearing": false' in prompt


@needs_node
@pytest.mark.parametrize("ask", ["", "   ", ASK])
def test_a_declared_ue_repo_pre_planning_prompt_orders_a_example_retrieval_repo_spray_that_records_queries_and_envelopes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ask: str
) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: True)
    provs = [_prov("project-rag-ue-addon", "ue-research-belt")]
    body = legs.pre_planning_leg_js(provs, repo_root=REPO, ask_text=ask)
    prompt = next(c["prompt"] for c in _run(tmp_path, body, _stubs(), pre=provs)["calls"] if c["kind"] == "agent")
    assert legs.SPRAY_CLAUSE in prompt
    assert "project-rag" in prompt and "engine source" in prompt and "the project itself" in prompt
    assert "never a reason to ABSTAIN" in prompt and "result envelope" in prompt and "a clean miss included" in prompt
    assert "what from it influences the work and why" in prompt
    if ask.strip():
        assert f"ask: {ask}\n" in prompt and legs.BLANK_ASK_NOTE not in prompt
    else:
        assert f"ask: {legs.BLANK_ASK_NOTE}\n" in prompt


@needs_node
def test_an_undeclared_repo_pre_planning_prompt_carries_no_spray(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: False)
    provs = [_prov("alpha")]
    body = legs.pre_planning_leg_js(provs, repo_root=REPO, ask_text=ASK)
    prompt = next(c["prompt"] for c in _run(tmp_path, body, _stubs(), pre=provs)["calls"] if c["kind"] == "agent")
    assert legs.SPRAY_CLAUSE not in prompt and f"ask: {ASK}\n" in prompt


@needs_node
def test_a_relative_run_dir_reaches_the_agent_as_an_absolute_found_path_and_the_prompt_orders_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import agent_sidecar

    monkeypatch.setattr(agent_sidecar, "_host_is_windows", lambda: False)
    prov = _prov("game-dev", "ue-corpus-checker")
    out = _run(tmp_path, _pre([prov], run_dir_js="'state/warp/' + _runId"), _stubs(), pre=[prov])
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    lines = {ln.split(": ", 1)[0]: ln.split(": ", 1)[1] for ln in prompt.split("\n") if ln.startswith(("found_path: ", "output_dir: "))}
    assert lines["found_path"] == f"{REPO}/state/warp/r1/pre-planning/game-dev/research-found-material.json"
    assert lines["output_dir"] == f"{REPO}/state/warp/r1/pre-planning/game-dev"
    assert "Create output_dir first if it does not exist (mkdir -p)" in prompt
    absolute = _run(tmp_path, _pre([prov]), _stubs(), pre=[prov])
    assert f"found_path: {REPO}/state/warp/r1/" in next(c["prompt"] for c in absolute["calls"] if c["kind"] == "agent")


@needs_node
def test_a_windows_host_pre_planning_prompt_has_no_heredoc_or_mkdir_and_reaches_the_agent_with_the_clause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import agent_sidecar

    monkeypatch.setattr(agent_sidecar, "_host_is_windows", lambda: True)
    prov = _prov("game-dev", "ue-corpus-checker")
    body = _pre([prov], run_dir_js="'state/warp/' + _runId")
    out = _run(tmp_path, body, _stubs(), pre=[prov])
    prompt = next(c["prompt"] for c in out["calls"] if c["kind"] == "agent")
    assert "mkdir -p" not in prompt and "<<" not in prompt
    assert "(the Write tool creates it)" in prompt
    clause = agent_sidecar.sidecar_clause(agent_sidecar.sidecar_dir("ask", "r1", "pre-planning"))
    assert "<<" not in clause and "Write tool" in clause and "REPORT-INBAND:" in clause


def test_compose_ask_script_on_a_windows_host_composes_the_pre_planning_brief_without_heredoc_or_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import agent_sidecar
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_research_belts as belts

    def compose() -> str:
        return belts._compose(monkeypatch, [belts._plugin(tmp_path, "alpha-plug", end=False)])

    monkeypatch.setattr(agent_sidecar, "_host_is_windows", lambda: False)
    posix = compose()
    assert "Create output_dir first if it does not exist (mkdir -p)" in posix

    monkeypatch.setattr(agent_sidecar, "_host_is_windows", lambda: True)
    windows = compose()
    assert "Create output_dir first if it does not exist (the Write tool creates it)" in windows
    assert "Create output_dir first if it does not exist (mkdir -p)" not in windows
    assert "REPORT-INBAND:" in windows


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


def test_a_ue_repo_pre_planning_prompt_carries_the_routing_clause_and_names_the_band_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: True)
    monkeypatch.setattr("coordinator_core.ue_project_detection.is_ue_repo", lambda _root: True)
    monkeypatch.setattr(legs, "_route_for", lambda _root: {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"})
    prompt = legs._pre_prompt_js("REPO", "task", "RUNDIR")
    assert "example-retrieval-repo-ue-addon:ue-research-belt" in prompt and "source=unreal" in prompt
    assert "ue_bands_searched" in prompt and "research-found-material.json owes" in prompt


def test_a_ue_repo_with_no_addon_provider_prompt_carries_the_refusal_not_a_web_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: True)
    monkeypatch.setattr("coordinator_core.ue_project_detection.is_ue_repo", lambda _root: True)
    monkeypatch.setattr(legs, "_route_for", lambda _root: "UE repo research cannot route: install it, never fall back to the web")
    prompt = legs._pre_prompt_js("REPO", "task", "RUNDIR")
    assert "UE repo research cannot route" in prompt and "ue_bands_searched" not in prompt


def test_a_repo_with_a_root_uproject_and_no_declaration_is_asked_for_the_band_proof_the_gate_demands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(legs, "_route_for", lambda _root: {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"})
    prompt = legs._pre_prompt_js(str(tmp_path), "task", "RUNDIR")
    assert "ue_bands_searched" in prompt


def test_a_non_ue_repo_pre_planning_prompt_carries_no_routing_clause_or_band_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: False)
    monkeypatch.setattr(legs, "_route_for", lambda _root: pytest.fail("route_for must not run in a non-UE repo"))
    prompt = legs._pre_prompt_js("REPO", "task", "RUNDIR")
    assert "ue_bands_searched" not in prompt and "source=unreal" not in prompt


def test_the_spray_clause_keeps_to_the_found_material_schema_the_gate_accepts() -> None:
    from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

    assert "thin_corpus row {topic, owner, note}" in legs.SPRAY_CLAUSE and "findings row" in legs.SPRAY_CLAUSE
    assert set(gate._THIN_KEYS) == {"topic", "owner", "note"}


def test_the_end_of_run_leg_asks_for_belt_self_labels_and_passes_no_paths_to_a_gate() -> None:
    script = "\n".join(_end([_prov("alpha")], changed_paths_js="_diffPaths"))
    assert "belt-self:" in script and "_diffPaths" in script
    assert "writes:" not in script
