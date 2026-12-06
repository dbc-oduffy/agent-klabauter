"""JS legs for the plugin-declared research-belt slots, shared by every composed script.

Pure functions from `research_belts.resolve` providers to script lines. Providers of a slot run in
parallel and settle together, then `dispatch.research_belt_gate` judges their outputs once; every
failure is reported and the first in plugin order names the halt. With no provider every function
returns `[]`, so the composed bytes equal those of a script without the feature.
"""
from __future__ import annotations

import json
from typing import Iterable

from coordinator_core.ops.dispatch_emit import emit as _emit
from coordinator_core.ops.dispatch_emit.ask_contract import (
    BELT_CAUSE_AGENT_FAILED,
    BELT_CAUSE_AGENT_MISSING,
    BELT_CAUSE_DECLARATION_MISSING,
    BELT_CAUSE_KNOWLEDGE_GAP,
    BELT_CAUSE_OUTPUT_MALFORMED,
    BELT_CAUSE_OUTPUT_MISSING,
    HALT_RESEARCH_BELT,
)
from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit.ue_research_route import BAND_PROOF_KEY as _BAND_PROOF_KEY
from coordinator_core.ops.dispatch_emit.ue_research_route import ROUTING_CLAUSE as _routing_clause
from coordinator_core.ops.dispatch_emit.ue_research_route import route_for as _route_for
from coordinator_core.ops.workflow_scaffold import _js_string_literal as _lit

OP_RESEARCH_BELT_GATE = "dispatch.research_belt_gate"
BLOCK_CHAR_CAP = 4000
BASIS_MARK = "## Corpus basis (cite a decision id for every implementation choice)"
FOUND_MARK = "## Research found material (re-open each cite; do not trust the summary)"
_RELAY_AGENT_TYPE = "coordinator:op-relay"
_RELAY_EFFORT = "low"
_RESEARCH_AGENT_TYPE = "coordinator:research-specialist"
_RESEARCH_MODEL = "sonnet"
RESEARCH_BATCH = 8
_RESEARCH_HEAD = (
    "You answer one commission the pre-planning research belt raised. Research it and cite what you found; do not plan or build.\n\n"
)
_RESEARCH_TAIL = (
    '\nWrite one JSON file at output_path: {"schema": "research-answer", "commission_id": "<the full commission id from the commission line, plugin prefix included, verbatim>", '
    '"answer": "<text>", "cites": ["<path:line or URL>", ...]} with at least one cite. With no source given, search the topic; '
    "degraded semantic search (census_in_progress) is not a reason to answer low: use structural and file reads. "
    "Reply DONE with the path, or ABSTAIN with the reason you could not."
)
_CAUSES = (
    BELT_CAUSE_AGENT_MISSING,
    BELT_CAUSE_AGENT_FAILED,
    BELT_CAUSE_OUTPUT_MISSING,
    BELT_CAUSE_OUTPUT_MALFORMED,
    BELT_CAUSE_KNOWLEDGE_GAP,
)

_HELPERS_JS = r"""
let _beltBasis = '';
let _beltFound = '';
let _beltReport = { thin: [], findings: [], skipped: [], issues: __ISSUES__ };
const _BELT_CAUSES = __CAUSES__;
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
const _beltIds = (v) => (Array.isArray(v) ? v : []).map((x) => String(x)).filter(Boolean);
const _beltQuestions = (reply) => (Array.isArray(reply && reply.commissions) ? reply.commissions : [])
  .filter((c) => c && typeof c === 'object' && c.question).map((c) => String(c.id ?? '') + ': ' + String(c.question));
const _beltBasisClause = (reply, basisPath) => {
  const ids = _beltIds(reply && reply.decision_ids);
  const asks = _beltQuestions(reply);
  const open = asks.length ? 'Open research questions the belt carried forward; answer them in your research stages: ' + asks.join('; ') + '. ' : '';
  const answered = _beltIds(reply && reply.answered_ids);
  const done = answered.length ? 'Research answers: ' + answered.join(', ') + ' at ' + String(reply.answers_dir ?? '') + '; cite the answer id for each choice that rests on it. ' : '';
  if (!ids.length) return (open || done) ? _beltBound(__BASIS_MARK__, (done + open).trim()) : '';
  const low = _beltIds(reply.low_confidence_ids);
  const gaps = _beltIds(reply.gap_ids);
  return _beltBound(__BASIS_MARK__, 'The pre-planning research is at ' + basisPath + '. Decision ids: ' + ids.join(', ') + '. '
    + (low.length ? 'Low-confidence ids, ground these before you build on them: ' + low.join(', ') + '. ' : '')
    + (gaps.length ? 'Gap ids: ' + gaps.join(', ') + '. ' : '')
    + done
    + open
    + 'Name the id each implementation choice follows; a choice with no id is a guess.');
};
const _beltFoundBlock = (reply, foundPath) => {
  const rows = (Array.isArray(reply && reply.findings) ? reply.findings : []).filter((f) => f && typeof f === 'object');
  if (!rows.length) return '';
  const lines = rows.map((f) => '- ' + [f.tool, f.query, f.cite].filter((x) => x !== undefined && x !== null && String(x) !== '').map(String).join(' | ')
    + ((f.summary ?? f.claim ?? f.finding) ? ' :: ' + String(f.summary ?? f.claim ?? f.finding) : ''));
  return _beltBound(__FOUND_MARK__, 'Full record: ' + foundPath + '\n' + lines.join('\n'));
};
const _beltWithReply = (reason, cause, text, expected) => {
  const where = expected && cause === 'output_missing' ? ' (expected file: ' + expected + ')' : '';
  return text && (cause === 'output_missing' || cause === 'output_malformed')
    ? reason + where + ' (provider reply: ' + _beltQuote(text) + ')' : reason + where;
};
const _beltNextAction = (f, slot) => {
  if (f.cause !== 'knowledge_gap') return 'Fix the ' + slot + ' research-belt agent or its output, then refire the run.';
  const rows = (Array.isArray(f.commissions) ? f.commissions : []).map((c) => {
    if (typeof c === 'string') return c;
    if (!c || typeof c !== 'object') return '';
    return [c.id, c.decision_id ? '(decision ' + c.decision_id + ')' : '', c.question ? ': ' + c.question : ''].filter((x) => x !== undefined && x !== null && x !== '').join(' ').replace(' :', ':');
  }).filter(Boolean);
  return 'The research leg could not answer ' + (rows.length ? rows.join('; ') : 'the commissions the gate names') + ' (raised by the ' + f.plugin + ' provider). Answer them out of run, then refire the run.';
};
const _beltCut = (v) => {
  const s = typeof v === 'string' ? v : (v && typeof v === 'object' && typeof v.stdout === 'string' ? v.stdout : '');
  if (!/^\s*\{/.test(s)) return false;
  try { JSON.parse(s); return false; } catch (e) { return true; }
};
const _beltUnwrap = (v) => {
  let cur = v;
  for (let i = 0; i < 4; i++) {
    if (typeof cur === 'string') { try { cur = JSON.parse(cur); } catch (e) { return null; } }
    if (!cur || typeof cur !== 'object' || Array.isArray(cur)) return null;
    if (typeof cur.verdict !== 'string' && typeof cur.stdout === 'string') { cur = cur.stdout; continue; }
    if (typeof cur.verdict === 'string' && /^\s*\{/.test(cur.verdict)) { cur = cur.verdict; continue; }
    if (typeof cur.verdict === 'string' && !/^\s*[a-z_]+\s*$/.test(cur.verdict)) {
      const a = cur.verdict.indexOf('{'), b = cur.verdict.lastIndexOf('}');
      if (a < 0 || b <= a) return null;
      cur = cur.verdict.slice(a, b + 1); continue;
    }
    if (typeof cur.verdict !== 'string' && cur.result !== undefined && cur.result !== null) { cur = cur.result; continue; }
    if (typeof cur.verdict !== 'string' && cur.error !== undefined) return null;
    return cur;
  }
  return null;
};
const _beltQ = (v) => "'" + String(v).replace(/'/g, "'\\''") + "'";
const _beltOpCmd = (op, p) => 'coordinator-invoke ' + op + ' ' + _beltQ(JSON.stringify(p)) + ' --repo ' + _beltQ(REPO_ROOT);
async function _beltGate(params, phase) {
  if (typeof engineOp === 'function') return await engineOp(__OP__, params);
  const r = await agent(__RELAY_HEAD__ + _beltOpCmd(__OP__, params) + __RELAY_TAIL__ + (typeof _beltSidecar === 'string' ? _beltSidecar : ''),
    { label: 'research-belt-gate', phase, agentType: __RELAY_TYPE__, __RELAY_MODEL__, effort: __RELAY_EFFORT__, op_id: __OP__,
      schema: { type: 'object', properties: {
        verdict: { type: 'string', description: "the command's JSON field verdict, copied exactly" },
        cause: { type: ['string', 'null'] }, plugin: { type: ['string', 'null'] }, headers_skipped: { type: 'integer' }, reason: { type: 'string' }, message: { type: 'string' },
        slot: { type: 'string' },
        decision_ids: { type: 'array', items: { type: 'string' } }, low_confidence_ids: { type: 'array', items: { type: 'string' } },
        gap_ids: { type: 'array', items: { type: 'string' } }, answered_ids: { type: 'array', items: { type: 'string' } },
        answers_dir: { type: 'string' }, written: { type: 'array', items: { type: 'string' } }, ok: { type: 'boolean' }, error: { type: 'string' },
        carried: { type: 'array', items: { type: 'object', additionalProperties: true } },
        commissions: { type: 'array', items: { type: 'object', additionalProperties: true } },
        thin: { type: 'array', items: { type: 'object', additionalProperties: true } },
        findings: { type: 'array', items: { type: 'object', additionalProperties: true } },
        skipped: { type: 'array', items: { type: 'object', additionalProperties: true } },
        stdout: { type: 'string', description: 'the command stdout, byte for byte' } },
        required: ['verdict'], additionalProperties: true } });
  return r;
}
const _beltRead = (raw) => {
  const gate = _beltUnwrap(raw);
  if (typeof engineOp === 'function') return gate !== null ? gate : raw;
  return gate !== null && typeof gate.verdict === 'string' && gate.verdict ? gate : { relay_unparseable: true, raw };
};
const _beltSafe = (id) => String(id).split('/').join('__');
const _beltAbs = (p) => { const s = String(p); return /^(\/|[A-Za-z]:[\\/])/.test(s) ? s : String(REPO_ROOT).replace(/[\\/]+$/, '') + '/' + s.replace(/^\.\//, ''); };
const _beltResearchPrompt = (c, dir) => __RESEARCH_HEAD__ + 'repo_root: ' + REPO_ROOT + '\n'
  + 'commission: ' + c.id + (c.decision_id ? ' (decision ' + c.decision_id + ')' : '') + '\n'
  + 'question: ' + c.question + '\n'
  + (Array.isArray(c.suggested_sources) && c.suggested_sources.length ? 'suggested_sources: ' + c.suggested_sources.join(', ') + '\n' : '')
  + 'output_path: ' + dir + '/' + _beltSafe(c.id) + '.json\n' + __RESEARCH_TAIL__;
async function _beltResearch(gate, params, opts) {
  const rows = (Array.isArray(gate.commissions) ? gate.commissions : []).filter((c) => c && typeof c === 'object' && c.id);
  const dir = String(opts.runDir) + '/pre-planning/research-leg';
  for (let i = 0; i < rows.length; i += __BATCH__) {
    await Promise.allSettled(rows.slice(i, i + __BATCH__).map((c) => agent(_beltResearchPrompt(c, dir) + (typeof _beltSidecar === 'string' ? _beltSidecar : ''),
      { label: 'research-leg:' + c.id, phase: opts.phase, agentType: __RESEARCH_TYPE__, __RESEARCH_MODEL__ })));
  }
  return _beltRead(await _beltGate({ ...params, answers: true }, opts.phase));
}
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
  const texts = {};
  settled.forEach((s, i) => {
    const v = s.status === 'fulfilled' ? s.value : { p: providers[i], cause: 'agent_failed', reason: 'threw: ' + _beltQuote(s.reason) };
    if (v.ok) { ran.push(v.p); texts[v.p.plugin] = v.text; }
    else if (v.skipped) skipped.push({ slot, plugin: v.p.plugin, agent_type: v.p.agent_type, reason: v.reason });
    else failures.push({ plugin: v.p.plugin, agent_type: v.p.agent_type, cause: v.cause, reason: v.reason });
  });
  _beltReport.skipped.push(...skipped);
  let gate = null;
  let _beltNoOp = false;
  if (__GATE_ON__) {
    const params = { run_id: _runId, slot, sizing: _sizingRel, repo_root: REPO_ROOT, research: !!opts.research,
      providers: ran.map((p) => ({ plugin: p.plugin, agent_type: p.agent_type, ...(p.output_contract ? { output_contract: p.output_contract } : {}) }))__TSHIRT_PARAM__,
      ...(Array.isArray(opts.writes) ? { writes: opts.writes.map(String) } : {}) };
    try {
      gate = _beltRead(await _beltGate(params, opts.phase));
      if (slot === 'pre-planning' && gate && gate.verdict === 'research_leg') gate = await _beltResearch(gate, params, opts);
    }
    catch (e) {
      if (typeof engineOp !== 'function' && /^engineOp unavailable/.test(String(e && e.message))) { _beltNoOp = true; log('research-belt gate: advisory: this runner binds no engineOp, so the belt output is not judged; the run continues'); }
      else failures.push({ plugin: __LEAD__.plugin, agent_type: __LEAD__.agent_type, cause: 'gate_failed', reason: 'the research-belt gate threw: ' + _beltQuote(e) }); }
    if (!_beltNoOp && (gate !== null || !failures.length)) {
      const verdict = gate && typeof gate === 'object' ? gate.verdict : null;
      if (gate && gate.relay_unparseable) {
        failures.push({ plugin: __LEAD__.plugin, agent_type: __LEAD__.agent_type, cause: 'relay_unparseable', reason: (_beltCut(gate.raw)
          ? 'the op-relay reply was cut off mid-JSON (relay truncation), so no gate verdict was read; re-run the op or re-dispatch the relay: '
          : 'the op-relay reply could not be read as the gate verdict: ') + _beltQuote(gate.raw) });
      } else if (typeof verdict !== 'string' || !verdict) {
        failures.push({ plugin: __LEAD__.plugin, agent_type: __LEAD__.agent_type, cause: 'gate_failed', reason: 'the research-belt gate returned no verdict: ' + _beltQuote(gate) });
      } else if (verdict !== 'ok') {
        const cause = _BELT_CAUSES.includes(gate.cause) ? gate.cause : 'output_malformed';
        const hit = ran.find((p) => p.plugin === gate.plugin) ?? __LEAD__;
        failures.push({ plugin: hit.plugin, agent_type: hit.agent_type, cause, commissions: gate.commissions,
          reason: _beltWithReply(String(gate.reason ?? gate.message ?? ('the gate refused with verdict ' + verdict)).slice(0, 400), cause, texts[hit.plugin],
            slot === 'pre-planning' && opts.runDir ? _beltAbs(opts.runDir) + '/pre-planning/' + hit.plugin + '/research-found-material.json' : '') });
      }
    }
  }
  if (gate && typeof gate === 'object') {
    if (Array.isArray(gate.thin)) _beltReport.thin.push(...gate.thin);
    if (Array.isArray(gate.findings) && slot === 'end-of-run') _beltReport.findings.push(...gate.findings);
  }
  if (failures.length) {
    failures.sort((a, b) => { const ia = order.indexOf(a.plugin), ib = order.indexOf(b.plugin); return (ia < 0 ? order.length : ia) - (ib < 0 ? order.length : ib); });
    const first = failures[0];
    _halted = { halted: __KIND__, kind: __KIND__, cause: first.cause, plugin: first.plugin, agent_type: first.agent_type, slot,
      reason: slot + ' research belt: ' + first.plugin + ' ' + first.cause + ': ' + first.reason,
      failures: failures.map((f) => ({ plugin: f.plugin, cause: f.cause, reason: f.reason })),
      commissions: first.commissions ?? null, run_id: _runId, sizing: _sizingRel,
      next_action: _beltNextAction(first, slot) };
    return null;
  }
  return gate;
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
    mandatory: bool = False,
    native_stage_and_land: bool = False,
) -> list[str]:
    """Shared state and helpers both legs call; `[]` when neither slot has a provider.

    Declares `_beltBasis`, `_beltFound` (the capped clause and block the legs set), `_beltReport`
    (`thin`, aligner `findings`, abstained-provider `skipped`, declaration `issues`; the composed
    script returns it as `research_belt` in the run result) and the functions `_beltBasisClause`,
    `_beltFoundBlock`, `_beltGate` and `_beltLeg`. Expects the script's `_halted`, `_runId`,
    `_sizingRel`, `REPO_ROOT` and `agent`; a `_beltSidecar` string, when declared, is appended to prompts.
    With `mandatory` the prelude is emitted for empty provider lists too and `_beltLeg` calls the gate with
    no provider (carrying `opts.tshirt`) so the gate halts a slot no plugin declares; without it the bytes are unchanged.
    """
    if not (list(pre_providers) or list(end_providers) or mandatory):
        return []
    relay_head = (
        "Run exactly this one command. Its stdout is one JSON object: copy each of its top-level fields into the field of the same name in your "
        "structured reply (verdict first; arrays and objects whole, never summarized or shortened, however long), and put the stdout byte for byte in the stdout field: "
    )
    relay_tail = f" {_emit._INVOKE_LITERAL_CLAUSE} {_emit._INDETERMINATE_RECONCILE_CLAUSE}"
    causes = [*_CAUSES, BELT_CAUSE_DECLARATION_MISSING] if mandatory else list(_CAUSES)
    gate_on = "ran.length || (opts.mandatory && !failures.length && !skipped.length)" if mandatory else "ran.length"
    if native_stage_and_land:
        gate_on = f"typeof engineOp === 'function' && ({gate_on})"
    text = (
        _HELPERS_JS.replace("__GATE_ON__", gate_on)
        .replace("        slot: { type: 'string' },\n", "        slot: { type: 'string' },\n" if mandatory else "")
        .replace("__TSHIRT_PARAM__", ", tshirt: opts.tshirt ?? null" if mandatory else "")
        .replace("__LEAD__", "(ran[0] ?? { plugin: slot, agent_type: '' })" if mandatory else "ran[0]")
        .replace("__RESEARCH_HEAD__", _lit(_RESEARCH_HEAD))
        .replace("__RESEARCH_TAIL__", _lit(_RESEARCH_TAIL))
        .replace("__RESEARCH_TYPE__", _lit(_RESEARCH_AGENT_TYPE))
        .replace("__RESEARCH_MODEL__", _emit._model_opt(_RESEARCH_AGENT_TYPE, _RESEARCH_MODEL))
        .replace("__BATCH__", str(RESEARCH_BATCH))
        .replace("__CAUSES__", json.dumps(causes))
        .replace("__CAP__", str(BLOCK_CHAR_CAP))
        .replace("__BASIS_MARK__", _lit(BASIS_MARK))
        .replace("__FOUND_MARK__", _lit(FOUND_MARK))
        .replace("__RELAY_HEAD__", _lit(relay_head))
        .replace("__RELAY_TAIL__", _lit(relay_tail))
        .replace("__RELAY_TYPE__", _lit(_RELAY_AGENT_TYPE))
        .replace("__RELAY_MODEL__", _emit._model_opt(_RELAY_AGENT_TYPE))
        .replace("__RELAY_EFFORT__", _lit(_RELAY_EFFORT))
        .replace("__OP__", _lit(OP_RESEARCH_BELT_GATE))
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


def _pre_prompt_js(repo_root: str, ask_text: str, run_dir_js: str) -> str:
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
        f"        + 'sizing (repo-relative to repo_root): ' + _sizingRel + '\\n'\n"
        f"        + 'ask: ' + {_lit(ask_text)} + '\\n'\n"
        "        + (p.output_contract === 'json-only' ? '' : 'output_path: ' + dir + '/corpus-basis.md\\n')\n"
        "        + 'output_dir: ' + dir + '\\n'\n"
        "        + 'found_path: ' + dir + '/research-found-material.json\\n\\n'\n"
        "        + (p.output_contract === 'json-only'\n"
        "          ? 'Write research-found-material.json at found_path, inside output_dir. Reply DONE with the path you wrote, or ABSTAIN with the reason you could not.'\n"
        "          : 'Write corpus-basis.md at output_path and research-found-material.json at found_path, inside output_dir. An agent that writes only the json '\n"
        "            + 'writes it there and no corpus-basis.md. Reply DONE with the path you wrote, or ABSTAIN with the reason you could not.')\n"
        "        + ' Create output_dir first if it does not exist (mkdir -p). Both paths are absolute: use them exactly, never a path relative to your working directory. '\n"
        "        + 'The gate reads found_path and nowhere else; a file written to another directory is reported missing.'\n"
        f"        + {_lit(spray)};\n"
        "    }"
    )


def _end_prompt_js(repo_root: str, ask_text: str, run_dir_js: str, changed_js: str) -> str:
    ask_text = _bounded_ask(ask_text)
    head = (
        "You are the plugin-declared end-of-run research aligner for this run. Check the changed paths against the research the run "
        "found, and record findings. You record; you never block and never edit the changed files."
    )
    return (
        "(p) => {\n"
        f"      const found = {run_dir_js} + '/research-found-material.json';\n"
        f"      return {_lit(head + chr(10) + chr(10))} + 'repo_root: ' + {_lit(repo_root)} + '\\n'\n"
        f"        + 'sizing (repo-relative to repo_root): ' + _sizingRel + '\\n'\n"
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


def _mandatory_opts(mandatory: bool, tshirt_js: str) -> str:
    return f", mandatory: true, tshirt: {tshirt_js}" if mandatory else ""


def _leg(call: str) -> list[str]:
    return ["if (!_halted && _runId) {", f"  {call}", "}"]


def pre_planning_leg_js(
    providers: Iterable[dict],
    *,
    repo_root: str,
    ask_text: str,
    phase: str = "Plan",
    research: bool = False,
    spawn: bool = True,
    run_dir_js: str = "(REPO_ROOT + '/state/warp/' + _runId)",
    mandatory: bool = False,
    tshirt_js: str = "_gate?.tshirt ?? null",
) -> list[str]:
    """The pre-planning leg: every provider's agent runs in parallel, the gate settles once, and a failure sets `_halted`.

    On a pass it sets `_beltBasis` and `_beltFound` from the gate reply. `spawn=False` is the staged twin:
    the gate alone rebuilds both from the run dir, and a missing provider still halts. `[]` with no provider
    unless `mandatory`, which composes the gate call alone, carrying the `tshirt_js` expression.
    """
    provs = [p for p in providers if isinstance(p, dict)]
    if not provs and not mandatory:
        return []
    call = (
        "const _beltPre = await _beltLeg('pre-planning', "
        f"{_providers_js(provs)}, {_pre_prompt_js(repo_root, ask_text, run_dir_js)}, "
        f"{{ phase: {_lit(phase)}, research: {'true' if research else 'false'}, spawn: {'true' if spawn else 'false'}, runDir: {run_dir_js}{_mandatory_opts(mandatory, tshirt_js)} }});\n"
        "  if (_beltPre && !_halted) {\n"
        f"    _beltBasis = _beltBasisClause(_beltPre, {run_dir_js} + '/corpus-basis.md');\n"
        f"    _beltFound = _beltFoundBlock(_beltPre, {run_dir_js} + '/research-found-material.json');\n"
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
    mandatory: bool = False,
    tshirt_js: str = "_gate?.tshirt ?? null",
) -> list[str]:
    """The end-of-run leg: aligner agents run in parallel, the gate settles once, and a failure sets `_halted`.

    Aligner findings are carried on `_beltReport.findings` and never halt (a belt-self row, or any row on a diff with no UE path, carries halting false; the leg passes the changed paths to the gate); a gate failure (agent_failed, output_missing, output_malformed) does. `changed_paths_js` is a JS
    array expression of the final changed paths. `[]` with no provider unless `mandatory`
    (the gate call alone, carrying the `tshirt_js` expression).
    """
    provs = [p for p in providers if isinstance(p, dict)]
    if not provs and not mandatory:
        return []
    call = (
        "await _beltLeg('end-of-run', "
        f"{_providers_js(provs)}, {_end_prompt_js(repo_root, ask_text, run_dir_js, changed_paths_js)}, "
        f"{{ phase: {_lit(phase)}, research: false, spawn: true, writes: {changed_paths_js}{_mandatory_opts(mandatory, tshirt_js)} }});"
    )
    return _leg(call)


#: JS expressions that append the basis clause / found-material block to a prompt; empty when the leg set none.
BASIS_SPLICE = "(_beltBasis ? '\\n\\n' + _beltBasis : '')"
FOUND_SPLICE = "(_beltFound ? '\\n\\n' + _beltFound : '')"
