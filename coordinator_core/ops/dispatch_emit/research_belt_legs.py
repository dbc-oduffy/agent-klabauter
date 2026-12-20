"""JS legs for the plugin-declared research-belt slots, shared by every composed script.

Pure functions from `research_belts.resolve` providers to script lines. Providers of a slot run in
parallel and settle together; every failure is reported and the first in plugin order names the halt.
The script never judges their outputs: `dispatch.ask_stage` (pre-planning) and `dispatch.land_run`
(end-of-run) run the belt gate. With no provider every function returns `[]`, so the composed bytes
equal those of a script without the feature.
"""
from __future__ import annotations

import json
from typing import Iterable

from coordinator_core.ops.dispatch_emit import emit as _emit
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_RESEARCH_BELT
from coordinator_core.ops.dispatch_emit import agent_sidecar as _sidecar
from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit.ue_research_route import BAND_PROOF_KEY as _BAND_PROOF_KEY
from coordinator_core.ops.dispatch_emit.ue_research_route import ROUTING_CLAUSE as _routing_clause
from coordinator_core.ops.dispatch_emit.ue_research_route import route_for as _route_for
from coordinator_core.ops.workflow_scaffold import _js_string_literal as _lit

BLOCK_CHAR_CAP = 4000
BASIS_MARK = "## Corpus basis (cite a decision id for every implementation choice)"
FOUND_MARK = "## Research found material (re-open each cite; do not trust the summary)"

_HELPERS_JS = r"""
let _beltBasis = '';
let _beltFound = '';
let _beltReport = { thin: [], findings: [], skipped: [], issues: __ISSUES__ };
const _BELT_CAP = __CAP__;
const _beltQuote = (v) => String(typeof v === 'string' ? v : (v && v.message) ? v.message : JSON.stringify(v ?? null)).trim().slice(0, 400);
const _beltBound = (mark, body) => {
  const text = String(body ?? '').trim();
  const room = _BELT_CAP - mark.length - 2;
  if (!text || room <= 0) return '';
  let out = text;
  if (text.length > room) {
    const head = text.slice(0, room);
    let end = -1;
    for (const m of head.matchAll(/[.!?](?=\s)|\n/g)) end = m.index + m[0].length;
    out = (end > 0 ? head.slice(0, end) : head).trimEnd();
  }
  return out ? mark + '\n\n' + out : '';
};
const _beltBasisClause = (runDir) => _beltBound(__BASIS_MARK__, 'The pre-planning research basis is published by dispatch.ask_stage at ' + runDir + '/corpus-basis.md'
  + ' (on stage it is the merged provider output; the gate judges it later). If that file is absent, read ' + runDir + '/pre-planning/<plugin>/corpus-basis.md (the provider\'s staged copy, not judged by the gate).'
  + ' A structural probe returning not_found or unknown_band is a thin-corpus note to carry in the plan: it is never evidence that the basis is missing and never by itself a reason to return no ready plan.'
  + ' Name the decision id each implementation choice follows; a choice with no id is a guess.');
const _beltFoundBlock = (foundPath) => _beltBound(__FOUND_MARK__, 'Full record: ' + foundPath);
const _beltAbs = (p) => { const s = String(p); return /^(\/|[A-Za-z]:[\\/])/.test(s) ? s : String(REPO_ROOT).replace(/[\\/]+$/, '') + '/' + s.replace(/^\.\//, ''); };
async function _beltLeg(slot, providers, promptOf, opts) {
  const failures = [];
  const skipped = [];
  const order = providers.map((p) => p.plugin);
  const settled = await Promise.allSettled(providers.map(async (p) => {
    if (p.missing) return { p, cause: 'agent_missing', reason: p.agent_type + ' is declared by ' + p.plugin + ' but is not installed' };
    if (!opts.spawn) return { p, ok: true };
    let reply = null;
    try {
      reply = await agent(promptOf(p) + (typeof _beltSidecar === 'string' ? _beltSidecar : ''),
        { label: slot + ':' + p.plugin, phase: opts.phase, agentType: p.agent_type, model: p.model });
    } catch (e) { return { p, cause: 'agent_failed', reason: 'threw: ' + _beltQuote(e) }; }
    const text = typeof reply === 'string' ? reply : (reply && typeof reply.reply === 'string' ? reply.reply : (reply == null ? '' : JSON.stringify(reply)));
    if (!text.trim()) return { p, cause: 'agent_failed', reason: 'returned no reply' };
    if (/^\s*ABSTAIN\b/i.test(text)) return { p, skipped: true, reason: 'abstained: ' + _beltQuote(text) };
    return { p, ok: true, text };
  }));
  const ran = [];
  settled.forEach((s, i) => {
    const v = s.status === 'fulfilled' ? s.value : { p: providers[i], cause: 'agent_failed', reason: 'threw: ' + _beltQuote(s.reason) };
    if (v.ok) ran.push(v.p);
    else if (v.skipped) skipped.push({ slot, plugin: v.p.plugin, agent_type: v.p.agent_type, reason: v.reason });
    else failures.push({ plugin: v.p.plugin, agent_type: v.p.agent_type, cause: v.cause, reason: v.reason });
  });
  _beltReport.skipped.push(...skipped);
  if (failures.length) {
    failures.sort((a, b) => { const ia = order.indexOf(a.plugin), ib = order.indexOf(b.plugin); return (ia < 0 ? order.length : ia) - (ib < 0 ? order.length : ib); });
    const first = failures[0];
    _halted = { halted: __KIND__, kind: __KIND__, cause: first.cause, plugin: first.plugin, agent_type: first.agent_type, slot,
      reason: slot + ' research belt: ' + first.plugin + ' ' + first.cause + ': ' + first.reason,
      failures: failures.map((f) => ({ plugin: f.plugin, cause: f.cause, reason: f.reason })),
      run_id: _runId, sizing: _sizingRel,
      next_action: 'Fix the ' + slot + ' research-belt agent or its output, then refire the run.' };
    return null;
  }
  return ran.length ? { slot, ran: ran.map((p) => p.plugin) } : null;
}
"""


def _provider_js(provider: dict) -> str:
    """One provider as a JS object literal; its `model` is validated and escaped by `emit._model_opt`."""
    agent_type = str(provider["agent_type"])
    model_opt = _emit._model_opt(agent_type, provider.get("model") or None)
    parts = [
        f"plugin: {_lit(str(provider['plugin']))}",
        f"agent_type: {_lit(agent_type)}",
        model_opt,
        f"missing: {'true' if provider.get('missing') else 'false'}",
    ]
    if provider.get("output_contract") in _belts.OUTPUT_CONTRACTS:
        parts.append(f"output_contract: {_lit(str(provider['output_contract']))}")
    return "{ " + ", ".join(parts) + " }"


def _providers_js(providers: Iterable[dict]) -> str:
    return "[" + ", ".join(_provider_js(p) for p in providers) + "]"


def _indent(block: str, pad: str = "  ") -> list[str]:
    return [pad + line if line else line for line in block.strip("\n").split("\n")]


def prelude_js(
    pre_providers: Iterable[dict],
    end_providers: Iterable[dict],
    *,
    issues: Iterable[str] = (),
) -> list[str]:
    """Shared state and helpers both legs call; `[]` when neither slot has a provider.

    Declares `_beltBasis`, `_beltFound` (the capped pointer clause and block the pre-planning leg sets),
    `_beltReport` (abstained-provider `skipped`, declaration `issues`; the composed script returns it as
    `research_belt` in the run result) and the functions `_beltBasisClause`, `_beltFoundBlock` and `_beltLeg`.
    Expects the script's `_halted`, `_runId`, `_sizingRel` (an inventory script rebinds it per plan), `REPO_ROOT` and `agent`; a `_beltSidecar` string,
    when declared, is appended to prompts.
    """
    if not (list(pre_providers) or list(end_providers)):
        return []
    text = (
        _HELPERS_JS.replace("__CAP__", str(BLOCK_CHAR_CAP))
        .replace("__BASIS_MARK__", _lit(BASIS_MARK))
        .replace("__FOUND_MARK__", _lit(FOUND_MARK))
        .replace("__KIND__", _lit(HALT_RESEARCH_BELT))
        .replace("__ISSUES__", json.dumps(list(dict.fromkeys(str(i) for i in issues))))
    )
    return _indent(text)


ASK_PROMPT_CHAR_CAP = 2000


def _bounded_ask(ask_text: str) -> str:
    """`ask_text` cut to `ASK_PROMPT_CHAR_CAP` characters, so a long ask cannot push a composed script over the byte cap."""
    text = str(ask_text or "")
    return text if len(text) <= ASK_PROMPT_CHAR_CAP else text[:ASK_PROMPT_CHAR_CAP].rstrip() + " [ask cut]"


UE_STORE_QUERY_CLAUSE = (
    " This repo declares Unreal Engine: query the example-retrieval-repo UE store (project_engine_* and the UE-addon tools) "
    "whatever the ask text says, a blank ask included, and a miss is a result, never a reason to ABSTAIN. "
    "Write ue-store-queries.json in output_dir: a list of {tool, query, envelope} rows holding each query you "
    "actually issued and the result envelope it returned, empty or miss envelopes included."
)


BAND_PROOF_CLAUSE = (
    f"research-found-material.json owes a {_BAND_PROOF_KEY} object proving the UE bands were searched: "
    "{source: \"unreal\", bands: [<each band id you queried>], queries: <integer count of UE-band queries issued, at least 1>}; "
    "a thin_corpus row or a knowledge gap without it is refused."
)
BLANK_ASK_NOTE = "(no task text was supplied; the example-retrieval-repo queries below still run)"
SPRAY_CLAUSE = (
    "You always run, on any ask: a blank, short or out-of-domain ask is never a reason to ABSTAIN; ABSTAIN only when example-retrieval-repo itself is unreachable. "
    "You are a example-retrieval-repo query worker. First spray example-retrieval-repo queries at your declared corpus across its whole surface "
    "(for the UE addon: engine source, API and symbols, runtime and editor, docs, examples), built from the ask, the sizing and the repo; "
    "then run the same questions against the project itself (project_semantic_search, project_symbol, project_file). "
    "Record every query you actually issued with its result envelope (the tool, the query, hit count or error) in research-found-material.json, a clean miss included: "
    "a hit is a findings row whose summary carries the envelope, what from it influences the work and why; a miss is a thin_corpus row {topic, owner, note} "
    "whose note carries the query and its envelope. Never leave both empty, and never skip the project pass because the corpus pass missed. "
    "The planner reads this record and continues from it."
)


def _pre_prompt_js(repo_root: str, ask_text: str, run_dir_js: str, sizing_js: str = "_sizingRel") -> str:
    from coordinator_core.ue_project_detection import declared_ue, is_ue_repo

    ask_text = _bounded_ask(ask_text)
    if not ask_text.strip():
        ask_text = BLANK_ASK_NOTE
    ue_declared = declared_ue(repo_root) is True
    ue_clause = UE_STORE_QUERY_CLAUSE if ue_declared else ""
    spray = " " + SPRAY_CLAUSE if ue_declared else ""
    if is_ue_repo(repo_root):
        route = _route_for(repo_root)
        if isinstance(route, dict):
            spray += " " + _routing_clause(route) + " " + BAND_PROOF_CLAUSE
        elif isinstance(route, str):
            spray += " " + route
    mkdir_note = "the Write tool creates it" if _sidecar._host_is_windows() else "mkdir -p"
    head = (
        "You are the plugin-declared pre-planning research agent for this run. Research the facts the work below "
        "depends on from your corpus before any plan is written, and record the decisions it needs. Do not plan or build. "
        "Degraded semantic search (census_in_progress) is not a reason to mark a decision low: use structural and file reads, "
        "and name a commission for what stays unanswered. "
        "When semantic search reports census_in_progress or 0 files indexed and structural reads also yield nothing, "
        "write \"rag_degraded\": \"<the health line>\" in research-found-material.json and one thin_corpus row "
        "{topic, owner, note}; never leave findings and thin_corpus both empty without it. "
        "Pin each findings cite to the commit it was read at by appending @<sha> (path:line@<sha>). "
        "Add \"bearing\": false to a findings row that does not bear on the change the ask names; the gate drops it before publishing."
        + ue_clause
    )
    return (
        "(p) => {\n"
        f"      const dir = _beltAbs({run_dir_js}) + '/pre-planning/' + p.plugin;\n"
        f"      return {_lit(head + chr(10) + chr(10))} + 'repo_root: ' + {_lit(repo_root)} + '\\n'\n"
        f"        + 'sizing (repo-relative to repo_root): ' + {sizing_js} + '\\n'\n"
        f"        + 'ask: ' + {_lit(ask_text)} + '\\n'\n"
        "        + (p.output_contract === 'json-only' ? '' : 'output_path: ' + dir + '/corpus-basis.md\\n')\n"
        "        + 'output_dir: ' + dir + '\\n'\n"
        "        + 'found_path: ' + dir + '/research-found-material.json\\n\\n'\n"
        "        + (p.output_contract === 'json-only'\n"
        "          ? 'Write research-found-material.json at found_path, inside output_dir. Reply DONE with the path you wrote, or ABSTAIN with the reason you could not.'\n"
        "          : 'Write corpus-basis.md at output_path and research-found-material.json at found_path, inside output_dir. An agent that writes only the json '\n"
        "            + 'writes it there and no corpus-basis.md. Reply DONE with the path you wrote, or ABSTAIN with the reason you could not.')\n"
        f"        + ' Create output_dir first if it does not exist ({mkdir_note}). Both paths are absolute: use them exactly, never a path relative to your working directory. '\n"
        "        + 'The gate reads found_path and nowhere else; a file written to another directory is reported missing.'\n"
        "        + ' Write the sizing path above verbatim as the sizing field; when found_path already holds a file naming another sizing, '\n"
        "        + 'it is from an earlier sizing of this run, so rewrite it under this one and never leave it or abstain because it exists.'\n"
        f"        + {_lit(spray)};\n"
        "    }"
    )


def _end_prompt_js(repo_root: str, ask_text: str, run_dir_js: str, changed_js: str, sizing_js: str = "_sizingRel") -> str:
    ask_text = _bounded_ask(ask_text)
    head = (
        "You are the plugin-declared end-of-run research aligner for this run. Check the changed paths against the research the run "
        "found, and record findings. You record; you never block and never edit the changed files."
    )
    return (
        "(p) => {\n"
        f"      const found = {run_dir_js} + '/research-found-material.json';\n"
        f"      return {_lit(head + chr(10) + chr(10))} + 'repo_root: ' + {_lit(repo_root)} + '\\n'\n"
        f"        + 'sizing (repo-relative to repo_root): ' + {sizing_js} + '\\n'\n"
        f"        + 'ask: ' + {_lit(ask_text)} + '\\n'\n"
        f"        + 'changed paths: ' + ({changed_js}).join(', ') + '\\n'\n"
        "        + 'research-found-material.json: ' + found + ' (when no such file exists say so in the report and record the missing input)\\n'\n"
        f"        + 'output_path: ' + {run_dir_js} + '/end-of-run/' + p.plugin + '.md\\n\\n'\n"
        "        + 'Write the report at output_path with one PASS, FINDING or MISS rubric line per check; never put PASS, FINDING or MISS on a section header. '\n"
        "        + 'Use MISS, or a FINDING that says unsourced or undisclosed, only for a UE claim in the changed paths that cites no source and is not disclosed as unsourced. '\n"
        "        + 'Start a line with belt-self: when it is about the research material itself (a cite with no sha pin, a cite that does not bear on the change, a probe that was not run) rather than about the changed paths. '\n"
        "        + 'Label any other observation minor or disclosed. Reply DONE with the path, or ABSTAIN with the reason.';\n"
        "    }"
    )


def _leg(call: str) -> list[str]:
    return ["if (!_halted && _runId) {", f"  {call}", "}"]


def pre_planning_leg_js(
    providers: Iterable[dict],
    *,
    repo_root: str,
    ask_text: str,
    phase: str = "Plan",
    spawn: bool = True,
    run_dir_js: str = "(REPO_ROOT + '/state/warp/' + _runId)",
    sizing_js: str = "_sizingRel",
) -> list[str]:
    """The pre-planning leg: every provider's agent runs in parallel and a failure sets `_halted`.

    On a pass it sets `_beltBasis` and `_beltFound` to pointers at the files `dispatch.ask_stage` publishes
    after judging the outputs. `spawn=False` is the staged twin: no agent runs, and a missing provider still
    halts. `sizing_js` is the JS expression the agent prompt names as the sizing (an inventory script
    passes the plan's own). `[]` with no provider.
    """
    provs = [p for p in providers if isinstance(p, dict)]
    if not provs:
        return []
    call = (
        "const _beltPre = await _beltLeg('pre-planning', "
        f"{_providers_js(provs)}, {_pre_prompt_js(repo_root, ask_text, run_dir_js, sizing_js)}, "
        f"{{ phase: {_lit(phase)}, spawn: {'true' if spawn else 'false'} }});\n"
        "  if (_beltPre && !_halted) {\n"
        f"    _beltBasis = _beltBasisClause({run_dir_js});\n"
        f"    _beltFound = _beltFoundBlock({run_dir_js} + '/research-found-material.json');\n"
        "  }"
    )
    return _leg(call)


def end_of_run_leg_js(
    providers: Iterable[dict],
    *,
    repo_root: str,
    ask_text: str,
    changed_paths_js: str = "_changedPaths",
    phase: str = "Review",
    run_dir_js: str = "(REPO_ROOT + '/state/warp/' + _runId)",
    sizing_js: str = "_sizingRel",
) -> list[str]:
    """The end-of-run leg: aligner agents run in parallel and a failure of one sets `_halted`.

    Their reports are judged by `dispatch.land_run`, which carries aligner findings on its reply.
    `changed_paths_js` is a JS array expression of the final changed paths. `[]` with no provider.
    """
    provs = [p for p in providers if isinstance(p, dict)]
    if not provs:
        return []
    call = (
        "await _beltLeg('end-of-run', "
        f"{_providers_js(provs)}, {_end_prompt_js(repo_root, ask_text, run_dir_js, changed_paths_js, sizing_js)}, "
        f"{{ phase: {_lit(phase)}, spawn: true }});"
    )
    return _leg(call)


#: JS expressions that append the basis clause / found-material block to a prompt; empty when the leg set none.
BASIS_SPLICE = "(_beltBasis ? '\\n\\n' + _beltBasis : '')"
FOUND_SPLICE = "(_beltFound ? '\\n\\n' + _beltFound : '')"


def plan_splices(plan_js: str) -> tuple[str, str]:
    """`(basis, found)` splice expressions reading the clause and block an inventory script's pre-planning leg
    stored for the plan `plan_js` (a JS expression); each is empty when that plan's leg set none.
    Needs the script's `_beltBasisByPlan` and `_beltFoundByPlan` objects."""
    return (
        f"(_beltBasisByPlan[{plan_js}] ? '\\n\\n' + _beltBasisByPlan[{plan_js}] : '')",
        f"(_beltFoundByPlan[{plan_js}] ? '\\n\\n' + _beltFoundByPlan[{plan_js}] : '')",
    )
