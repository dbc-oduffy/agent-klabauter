"""Pure composer for the dispatch.emit pipeline route: a validated manifest and schedule to one Workflow script.

`compose_pipeline_script(manifest, inputs, schedule, *, run_id, agent_type_host, agent_types=None)` spawns nothing and does
no I/O beyond the example-retrieval-repo-serving check on a given `repo_root`. Every stage becomes exactly one literal `agent(` call site inside its own
`phase()`, so the foreign-emission hook sees real agentType literals. Prompts and outputs are
filled at compose time, one `re.sub` pass per string, and a substituted value is never re-scanned.
Pre-loop and post-loop stages run once; per-subject stages run in a sequential `for` loop with a
per-subject try/catch. `{{subject}}` is filled per subject into the `subjects` const; a stage whose
element list is known at emit time (`over: subject.<field>` or `over: inputs.<list>`) gets one
pre-filled prompt per element, with `{{item}}` / `{{item.<field>}}` filled from that element. A stage
fanned over a prior return fills `{{item}}` at run time. Under `subjects_mode: sequential` every
stage runs per subject and `{{scratch_dir}}` is that subject's own directory.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Callable, Mapping, Sequence

from coordinator_core.agent_types import substitute_agent_type
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.emit import (
    _AGENT_MODELS,
    _EXECUTOR_AGENT_TYPE,
    _REPO_ROOT,
    _degrade_agent_type,
    _em_family,
    _in_family,
    resolve_agent_model,
)
from coordinator_core.ops.dispatch_emit.pipeline_contract import (
    FAN_OUT_OVER,
    FAN_OUT_PER_SUBJECT,
    FIRE_BACKEND_MARK,
    FIRE_BACKEND_TOKEN,
    ITEM_MARK,
    PIPELINE_RELAY_CLAUSE,
    PLACEHOLDER_RE,
    RUN_DIR_ROOT,
    SCOPE_POST,
    SCOPE_PRE,
    SCOPE_SUBJECT,
    VALIDATOR_TOKEN,
    Manifest,
    PipelineEmitRefused,
    PipelineInputs,
    Schedule,
    Stage,
    WHEN_FLAG,
    WHEN_NONEMPTY,
    WORKFLOW_SCRIPT_CAP_BYTES,
    segment_name,
    stage_phase,
    subject_key,
    subject_slug,
)
from coordinator_core.ops.dispatch_emit.agent_sidecar import sidecar_clause_js
from coordinator_core.ops.dispatch_emit.fanout_cost import (
    FANOUT_GROUP_MODES,
    RUNTIME_GROUP_JS,
    RUNTIME_GROUP_MAX_ITEMS,
    FanoutCost,
    Unit,
    group_prompt,
    propose_groups,
    with_fanout,
)
from coordinator_core.ops import _research_contract as _rc
from coordinator_core.ops.dispatch_emit.chatty import EM_MAILBOX
from coordinator_core.ops.dispatch_emit.pipeline_run import (
    REVISIONS_MARKER,
    finished_rel,
    revisions_rel,
    run_name,
)
from coordinator_core.ops.dispatch_emit import rag_prefetch as _rag_prefetch
from coordinator_core.ops.dispatch_emit import research_belt_legs as _belt_legs
from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit import stage_family as _stage_family
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt as _ue_mandatory
from coordinator_core.ops.dispatch_emit.code_lookup import ENGINE_CORPUS_ONLY, CodeLookup, brief_line
from coordinator_core.ops.dispatch_emit.rag_use import (
    HALT_PROJECT_RAG_CADENCE,
    HALT_PROJECT_RAG_NOT_SERVING,
    HALT_PROJECT_RAG_UNUSED,
    HALT_UE_CORPUS_GAP,
)

_RAG_HALT_KINDS = (
    HALT_PROJECT_RAG_UNUSED, HALT_PROJECT_RAG_CADENCE, HALT_PROJECT_RAG_NOT_SERVING, HALT_UE_CORPUS_GAP,
)
from coordinator_core.ops.workflow_scaffold import _js_string_literal

__all__ = [
    "compose_pipeline_script", "compose_chain_script", "compose_chain_parts", "ChainPart",
    "ResearchBelts", "resolve_research_belts",
]

#: `(manifest.pipeline, stage.id)` -> family, for the stages routed to `coordinator:family-stage-runner`.
StageFamilies = Mapping[tuple[str, str], str]

_FAN_TRAILER = (
    "const fanTrailer = (item, i, n, out) => "
    "`\\n\\nFan-out item ${i} of ${n}: ${JSON.stringify(item)}"
    "\\nWrite this item's output under ${out}/item-${i}/`;"
)

_FAN_OUT = """const fanOut = (items, run) => parallel(items.map((item, i) => () => run(item, i)));"""

_IN_CHUNKS = """async function inChunks(items, run, size) {
  const out = [];
  for (let i = 0; i < items.length; i += size) {
    out.push(...await parallel(items.slice(i, i + size).map((item, j) => () => run(item, i + j))));
  }
  return out;
}"""

_WITH_ITEM = """const withItem = (text, item) => text.split(ITEM_MARK).join(String(item));"""

_PRODUCED = """const produced = async (label, call) => {
  const value = await call;
  const text = typeof value === 'string' ? value.trim() : value == null ? '' : JSON.stringify(value);
  if (text === '' || text === '{}' || text === '[]') throw new Error(`stage ${label} produced nothing`);
  return value;
};"""

_FIRE_BACKEND_DECL = (
    "const FIRE_BACKEND = typeof engineOp === 'function' ? (engineOp.fireBackend || 'unknown') : "
    "(typeof budget === 'object' && budget !== null && typeof budget.spent === 'function' ? 'claude' : 'unknown');"
)

_RELAY_DECL = f"const RELAY = {_js_string_literal(PIPELINE_RELAY_CLAUSE)};"


def _anchored_rel(repo_root: str | None, rel: str) -> str:
    """`rel` joined under `repo_root` (POSIX) so a worker in any cwd reaches the run repo; `rel` itself when no root is given."""
    return rel if repo_root is None else f"{repo_root.rstrip('/')}/{rel}"


def _apart_from_run_dir(name: str, scratch_dir: str | None) -> bool:
    """True when `scratch_dir` is a directory other than the run's own `RUN_DIR_ROOT/<name>` dir."""
    if scratch_dir is None:
        return False
    return not scratch_dir.rstrip("/").endswith(f"{RUN_DIR_ROOT}/{name}")


def _engine_only(code_lookup: CodeLookup | None) -> bool:
    return code_lookup is not None and code_lookup.mode == ENGINE_CORPUS_ONLY


def _revisions_decl(
    name: str, repo_root: str | None = None, rag_root: str | None = None, scratch_dir: str | None = None,
    code_lookup: CodeLookup | None = None,
) -> str:
    """The script's one `REVISIONS` const: the stage-start read of the run's revisions file, spliced after `RELAY`.

    Carries the example-retrieval-repo-first line when example-retrieval-repo serves `rag_root`, so every worker prompt
    (all of which splice `REVISIONS`) states it; an unserved or absent root adds nothing. A given
    `scratch_dir` adds the one `Working scratch:` binding and the run-id line; when it is not the run's
    own dir the revisions line also says it is the run's own file, not the working scratch.
    An engine-corpus-only `code_lookup` states its own line instead, served or not.
    """
    from coordinator_core.ops.dispatch_emit.emit import _example_retrieval_repo_brief_line
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import ue_citation_clause

    own = " (the run's own file, not the working scratch)" if _apart_from_run_dir(name, scratch_dir) else ""
    revisions = (
        f"\n\n{REVISIONS_MARKER} Revisions file: {_anchored_rel(repo_root, revisions_rel(name))}{own} "
        "(read it if it exists; a later revision governs)."
    )
    if scratch_dir is not None:
        revisions += (
            f"\n\nWorking scratch: {scratch_dir}. Read and write every stage input and output under the working "
            "scratch; never derive a path from the run id."
            f"\n\nRun id: {name} (this run's own files: revisions.md, finished.md under {_anchored_rel(repo_root, f'{RUN_DIR_ROOT}/{name}')}/)."
        )
    rag_line = brief_line(code_lookup) if _engine_only(code_lookup) else _example_retrieval_repo_brief_line(rag_root)
    if rag_line:
        revisions += f"\n\n{rag_line}"
    if rag_root:
        citation = ue_citation_clause(str(rag_root))
        if citation:
            revisions += f"\n\n{citation}"
    # json.dumps, not _js_string_literal: the marker's apostrophe must stay verbatim for reads_revisions.
    return f"const REVISIONS = {json.dumps(revisions)};"


def _finish_decl(name: str, repo_root: str | None = None, scratch_dir: str | None = None) -> str:
    """The script's `FINISH` const: the final stage's instruction to write the run's terminal marker."""
    own = " (the run's own file, not the working scratch)" if _apart_from_run_dir(name, scratch_dir) else ""
    clause = (
        f"\n\nOn finishing, write one line, this stage's label, to {_anchored_rel(repo_root, finished_rel(name))}{own}."
    )
    return f"const FINISH = {json.dumps(clause)};"


RAG_PREFETCH_PHASE = "rag-prefetch"
RAG_PREFETCH_AGENT_TYPE = "coordinator:research-scout"

#: Appended to every stage prompt of a served run: empty until the opening prefetch stage returns.
_RAG_SPLICE = "(_ragBlock ? '\\n\\n' + _ragBlock : '')"

_RAG_BOUND_JS = """const _ragBound = (text) => {
  const body = String(text ?? '').split(_RAG_MARK).join('').trim();
  if (!body) return '';
  if (/^BLOCKED\\b/.test(body) || !/[\\w.-]+[\\/\\\\][\\w.-]+|\\b[\\w-]+\\.(?:py|ts|tsx|js|md|json|toml|ya?ml|cpp|hpp|h|cs|rs|sh|ps1)\\b/.test(body)) {
    log('rag-prefetch reply dropped, a blocked or citation-less lookup: ' + body.slice(0, 120));
    return '';
  }
  const room = _RAG_CAP - _RAG_MARK.length - 2;
  if (room <= 0) return '';
  let out = body;
  if (body.length > room) {
    const head = body.slice(0, room);
    let end = -1;
    for (const m of head.matchAll(/[.!?](?=\\s)|\\n/g)) end = m.index + m[0].length;
    out = (end > 0 ? head.slice(0, end) : head).trimEnd();
  }
  return out ? _RAG_MARK + '\\n\\n' + out : '';
};"""

_RAG_PREFETCH_TASK = (
    "You are the run's opening project-rag researcher. Your duty: call project-rag (project_semantic_search, "
    "project_symbol, project_subsystem_profile, and the ue-addon corpus tools when this session has them) at least once "
    "for the work below, before any Grep, Glob or web search. A failed call is still an attempt: retry once with a "
    "narrower query. Return plain text only: up to 15 citations, one per line, each a file path (with line when known) "
    "and a one-line finding, then at most three sentences naming gaps the corpus did not answer. Stay under 3500 "
    "characters; every later stage of this run reads your reply as its first context. Work: "
)


def _rag_prefetch_lines(
    name: str, manifest: Manifest, inputs: PipelineInputs, agent_type_host: str | None, repo_root: str | None,
) -> list[str]:
    """The script's `_ragBlock` state and the one opening `rag-prefetch` agent call that fills it.

    A failed or empty prefetch leaves `_ragBlock` empty: it logs and never blocks the run.
    """
    options = ", ".join([
        "label: 'rag-prefetch'",
        f"agentType: {_js_string_literal(_degrade_agent_type(RAG_PREFETCH_AGENT_TYPE, agent_type_host))}",
        f"model: {_js_string_literal(resolve_agent_model(RAG_PREFETCH_AGENT_TYPE))}",
    ])
    task = _js_string_literal(f"{_RAG_PREFETCH_TASK}the research brief at {inputs.brief}")
    sidecar = sidecar_clause_js("pipeline", manifest.pipeline, "'rag-prefetch'")
    return [
        f"const _RAG_MARK = {json.dumps(_rag_prefetch.PREFETCH_BLOCK_MARK)};",
        f"const _RAG_CAP = {_rag_prefetch.PREFETCH_BLOCK_CHAR_CAP};",
        "let _ragBlock = '';",
        _RAG_BOUND_JS,
        "",
        f"phase({_js_string_literal(RAG_PREFETCH_PHASE)});",
        "try {",
        f"  const _ragReply = await agent((RELAY + REVISIONS + '\\n\\n' + {task} + {sidecar}), {{ {options} }});",
        "  _ragBlock = _ragBound(typeof _ragReply === 'string' ? _ragReply : (_ragReply?.reply ?? ''));",
        "} catch (err) {",
        "  log('rag-prefetch failed, run continues without the block: ' + String(err && err.message || err));",
        "}",
        "",
    ]


def _final_stage(schedule: Schedule) -> tuple[str, str] | None:
    """(scope, stage id) of the stage a run executes last, or None when nothing runs.

    Trap: FINISH rides each fan-out item of that stage and the last subject only, so a sibling item or
    subject still running can see the run as finished early.
    """
    for scope in (SCOPE_POST, SCOPE_SUBJECT, SCOPE_PRE):
        for level in reversed(schedule.levels.get(scope, ())):
            if level:
                return scope, level[-1]
    return None


_RETURN_NAME = {SCOPE_PRE: "pre", SCOPE_SUBJECT: "ret", SCOPE_POST: "post"}


_ITEM_SLOT = "<item>"


def _fill(
    template: str,
    *,
    manifest: Manifest,
    inputs: PipelineInputs,
    stages: Mapping[str, Stage],
    subject: str | None,
    errors: list[str],
    item: Mapping | str | None = None,
    scratch: str | None = None,
    brief: str | None = None,
    run_id: str | None = None,
    _seen: tuple[str, ...] = (),
) -> str:
    """One `re.sub` pass; an unresolvable token is recorded in `errors` and left in place."""

    def value(match) -> str:
        token = match.group(1)
        if token == "run_id":
            if run_id is None:
                errors.append("{{run_id}} used where the run id is not bound")
                return match.group(0)
            return run_id
        if token == "brief":
            return inputs.brief if brief is None else brief
        if token == VALIDATOR_TOKEN:
            return inputs.validator
        if token == FIRE_BACKEND_TOKEN:
            return FIRE_BACKEND_MARK
        if token == "scratch_dir":
            return scratch if scratch is not None else inputs.scratch_dir
        if token == "item":
            if not isinstance(item, str):
                errors.append("{{item}} used outside a list fan-out, or the element is an object (use {{item.<field>}})")
                return match.group(0)
            return item
        if token == "subject":
            if subject is None:
                errors.append(f"{{{{subject}}}} used outside a per-subject stage")
                return match.group(0)
            return subject
        if token.startswith("item."):
            name = token[len("item."):]
            if item == _ITEM_SLOT:
                return f"<{token}>"
            if not isinstance(item, Mapping) or name not in item:
                errors.append(f"{{{{{token}}}}} used outside a subject fan-out or missing from the item")
                return match.group(0)
            return str(item[name])
        if token.startswith("flags."):
            name = token[len("flags."):]
            if name in inputs.flags:
                raw = inputs.flags[name]
                return str(raw).lower() if isinstance(raw, bool) else str(raw)
            spec = manifest.flags.get(name)
            if spec is not None and spec.default is not None:
                return str(spec.default).lower() if isinstance(spec.default, bool) else str(spec.default)
            errors.append(f"flag {name!r} has no value and no default")
            return match.group(0)
        parts = token.split(".")
        if len(parts) == 3 and parts[0] == "stage" and parts[2] == "output" and parts[1] in stages:
            if parts[1] in _seen:
                errors.append(f"output of stage {parts[1]!r} refers to itself")
                return match.group(0)
            return _fill(
                stages[parts[1]].output,
                manifest=manifest,
                inputs=inputs,
                stages=stages,
                subject=subject,
                errors=errors,
                item=_ITEM_SLOT if stages[parts[1]].fan_out.kind == FAN_OUT_OVER else item,
                scratch=scratch,
                brief=brief,
                run_id=run_id,
                _seen=_seen + (parts[1],),
            )
        errors.append(f"unknown placeholder {{{{{token}}}}}")
        return match.group(0)

    return PLACEHOLDER_RE.sub(value, template)


def _returns(source_id: str, scope: str, stages: Mapping[str, Stage], schedule: Schedule) -> tuple[str, bool]:
    """JS expression for a stage's recorded return(s) as seen from `scope`, and whether it is a list of returns."""
    source = stages[source_id]
    source_scope = schedule.scope[source.id]
    key = _js_string_literal(source.id)
    if source_scope == SCOPE_SUBJECT and scope == SCOPE_POST:
        return f"subjRets.flatMap((r) => r[{key}] || [])", True
    return f"{_RETURN_NAME[source_scope]}[{key}]", source.fan_out.kind == FAN_OUT_OVER


def _source_list(stage: Stage, scope: str, stages: Mapping[str, Stage], schedule: Schedule) -> str:
    """JS expression for the de-duplicated list an `over` stage fans out across."""
    return _list_field(stage.fan_out.source, stage.fan_out.field, scope, stages, schedule)


def _list_field(source_id: str, name: str, scope: str, stages: Mapping[str, Stage], schedule: Schedule) -> str:
    returns, many = _returns(source_id, scope, stages, schedule)
    field = _js_string_literal(name)
    if many:
        return f"[...new Set({returns}.flatMap((r) => (r && r[{field}]) || []))]"
    return f"(({returns} && {returns}[{field}]) || [])"


def _when_condition(stage: Stage, scope: str, stages: Mapping[str, Stage], schedule: Schedule) -> str:
    """JS condition of a run-time `when` (return boolean or non-empty return list)."""
    when = stage.when
    if when.kind == WHEN_NONEMPTY:
        return f"{_list_field(when.stage, when.field, scope, stages, schedule)}.length > 0"
    returns, many = _returns(when.stage, scope, stages, schedule)
    field = _js_string_literal(when.field)
    want = json.dumps(when.equals)
    if many:
        return f"{returns}.some((r) => r && r[{field}] === {want})"
    return f"({returns} && {returns}[{field}]) === {want}"


def _stage_model(stage: Stage, agent_type: str) -> str:
    """Stage-declared model held to the invoking EM's family, else the agent table's pin; a type with no pin (general-purpose) takes the executor's pin. The Workflow model guard needs every agent() to set one."""
    if stage.model:
        return _in_family(_em_family.em_family(_REPO_ROOT), agent_type or _EXECUTOR_AGENT_TYPE, stage.model)
    if agent_type in _AGENT_MODELS:
        return resolve_agent_model(agent_type)
    return resolve_agent_model(_EXECUTOR_AGENT_TYPE)


_GENERAL_PURPOSE = "general-purpose"
_LEAN_PREFIX = "coordinator:lean-"
_NOTEBOOKLM_PIPELINES = frozenset({"notebooklm", _rc.PREFLIGHT_PIPELINE})
_RESEARCH_WORKER = "coordinator:research-worker"
_SPIKE_WORKER = "coordinator:spike-worker"


@dataclass(frozen=True)
class AgentTypes:
    """The agent types the emitting session can spawn: `loaded` is None when its transcript proves nothing, `on_disk` the installed plugin's `coordinator:<stem>` definitions."""

    loaded: frozenset[str] | None
    on_disk: frozenset[str]
    plugin_root: str | None = None


def _narrow_type(agent_type: str, pipeline: str, agent_types: AgentTypes | None) -> str:
    """The narrow type a stage runs as: general-purpose becomes the NotebookLM worker or the spike worker; with `agent_types` given, a lean type the session has not loaded becomes a loaded one, never enricher."""
    if agent_type == _GENERAL_PURPOSE:
        return _RESEARCH_WORKER if pipeline in _NOTEBOOKLM_PIPELINES else _SPIKE_WORKER
    if agent_types is not None and agent_type.startswith(_LEAN_PREFIX):
        return substitute_agent_type(
            agent_type, on_disk=agent_types.on_disk, loaded=agent_types.loaded, plugin_root=agent_types.plugin_root
        ) or agent_type
    return agent_type


def _narrow_segment(
    manifest: Manifest, inputs: PipelineInputs, agent_types: AgentTypes | None
) -> tuple[Manifest, PipelineInputs]:
    """The manifest and inputs with every stage and roster agent type narrowed; a stage that changes type keeps the model its original type resolved to."""
    known = agent_types
    stages = []
    for stage in manifest.stages:
        narrowed = _narrow_type(stage.agent_type, manifest.pipeline, known) if stage.agent_type else None
        if narrowed != stage.agent_type:
            stage = replace(stage, agent_type=narrowed, model=_stage_model(stage, stage.agent_type))
        stages.append(stage)
    lists = {
        name: tuple(
            {**entry, "agent_type": _narrow_type(entry["agent_type"], manifest.pipeline, known)}
            if isinstance(entry, Mapping) and entry.get("agent_type") else entry
            for entry in entries
        ) if name in {s.agent_type_from.split(".", 1)[1] for s in stages if s.agent_type_from} else entries
        for name, entries in inputs.lists.items()
    }
    return replace(manifest, stages=tuple(stages)), replace(inputs, lists=lists)


def _agent_options(stage: Stage, manifest: Manifest, agent_type: str, agent_type_host: str | None) -> str:
    options = [f"agentType: {_js_string_literal(_degrade_agent_type(agent_type, agent_type_host))}"]
    options.append(f"model: {_js_string_literal(_stage_model(stage, agent_type))}")
    if stage.effort is not None:
        options.append(f"effort: {_js_string_literal(stage.effort)}")
    if stage.schema is not None:
        options.append(f"schema: {json.dumps(manifest.schemas[stage.schema], sort_keys=True)}")
    return ", ".join(options)


def _family_role(stage_id: str) -> str:
    """The binding role a family-routed stage runs as: a scout stage is `scout`, any other mapped stage `research`. Must agree with `pipeline_stage_roles.ROLE_BY_STAGE`, which resolves the family from the same role."""
    return "scout" if "scout" in stage_id else "research"


def _family_of(stage_families: StageFamilies | None, manifest: Manifest, stage: Stage) -> str | None:
    """The non-claude family `stage` is routed to, or None when it stays an ordinary `agent(` call."""
    if not stage_families:
        return None
    family = _stage_family.resolve(stage_families.get((manifest.pipeline, stage.id)))
    return None if family == _stage_family.FALLBACK else family


#: Emitted JS `_fallbackCause(v, objOk)`: '' when the claude fallback reply is a DONE one, else the cause
#: (missing, non-text, empty, or the PARTIAL/BLOCKED status with its gate-blocker or status line).
#: `objOk` lets a schema'd object reply count as DONE. Shared by both family fallback emitters.
FALLBACK_CAUSE_JS = r"""function _fallbackCause(v, objOk) {
  if (v === null || v === undefined) return 'reply missing (dispatch returned nothing)';
  if (typeof v !== 'string') return objOk ? '' : 'reply was not text (' + typeof v + ')';
  if (v.trim() === '') return 'reply was empty';
  const m = /(^|\n)\s*[*_`]{0,2}(PARTIAL|BLOCKED)[*_`]{0,2}:[^\n]*/.exec(v);
  if (!m) return '';
  const g = /(^|\n)[\s>*_`-]*gate-blocker[*_`]{0,2}:\s*([^\n]+)/i.exec(v);
  return ('replied ' + (g ? m[2] + ', gate-blocker: ' + g[2].trim() : m[0].trim())).slice(0, 300);
}
"""


def _family_stage_js(stage_families: StageFamilies) -> str:
    """JS declaring `_familyStage(family, role, prompt, label, opts)`: one family attempt through the runner agent, then one claude fallback when that attempt is BLOCKED, FAILED or unresolved.

    `opts` are the stage's own claude agent options, used by the fallback only. The stage record
    (`stage_family.stage_record`'s shape: attempts, reported_family, the fallback tagged
    `fallback_for`) is logged; the fallback is never reported as the family's result.
    """
    schema = json.dumps(
        {
            "type": "object",
            "required": list(_stage_family._RESULT_KEYS),
            "properties": {
                "family": {"type": "string", "enum": list(_stage_family.FAMILIES)},
                "stage": {"type": "string"},
                "exit_code": {"type": "integer"},
                "output_path": {"type": "string"},
                "verdict": {"type": "string", "enum": ["OK", "WARN", *_stage_family.FALLBACK_VERDICTS]},
                "blocked_reason": {"type": "string"},
            },
        },
        sort_keys=True,
    )
    pairs = sorted({(fam, _family_role(sid)) for (_, sid), fam in stage_families.items() if fam != _stage_family.FALLBACK})
    briefs = {
        f"{fam}:{role}": _stage_family.runner_brief(fam, role, "inline, below this header", "scratch/family-stage")
        for fam, role in pairs
    }
    runner = _stage_family.RUNNER_AGENT
    model = resolve_agent_model(runner if runner in _AGENT_MODELS else _EXECUTOR_AGENT_TYPE)
    failed = " || ".join(f"fam.verdict === {_js_string_literal(v)}" for v in _stage_family.FALLBACK_VERDICTS)
    fallback = _js_string_literal(_stage_family.FALLBACK)
    return (
        f"const _FAMILY_BRIEFS = {json.dumps(briefs, sort_keys=True)};\n"
        f"const _FAMILY_RESULT_SCHEMA = {schema};\n"
        + FALLBACK_CAUSE_JS
        + "async function _familyStage(family, role, prompt, label, opts) {\n"
        "  let fam = null;\n"
        f"  try {{ const fr = await agent(_FAMILY_BRIEFS[family + ':' + role] + '\\n' + prompt, "
        f"{{ label: label, agentType: {_js_string_literal(runner)}, model: {_js_string_literal(model)}, "
        "schema: _FAMILY_RESULT_SCHEMA });\n"
        "    if (fr && typeof fr === 'object' && typeof fr.verdict === 'string' && typeof fr.family === 'string') fam = fr;\n"
        "  } catch (e) { fam = null; }\n"
        "  if (!fam) fam = { family: family, stage: role, exit_code: -1, output_path: '', "
        "verdict: 'FAILED', blocked_reason: 'family-stage-runner reply missing or unparseable' };\n"
        f"  if (!({failed})) {{\n"
        "    log(label + ': ' + fam.family + ' attempt ' + fam.verdict + ' ' + "
        "JSON.stringify({ stage_role: role, attempts: [fam], reported_family: fam.family }));\n"
        "    return 'DONE: ' + label + ' via ' + fam.family + ' (output ' + (fam.output_path || 'unrecorded') + ')';\n"
        "  }\n"
        "  if (!fam.blocked_reason) fam = { ...fam, blocked_reason: 'family-stage-runner reported ' + fam.verdict + ' without a reason' };\n"
        "  let fbValue = null;\n"
        "  let fbCause = '';\n"
        "  try { fbValue = await agent(prompt, { ...opts, label: label + ':fallback' }); } "
        "catch (e) { fbValue = null; fbCause = 'dispatch threw: ' + String((e && e.message) || e).slice(0, 300); }\n"
        "  if (!fbCause) fbCause = _fallbackCause(fbValue, true);\n"
        "  const fbOk = fbCause === '';\n"
        f"  const fb = {{ family: {fallback}, stage: role, exit_code: fbOk ? 0 : 1, output_path: '', "
        "verdict: fbOk ? 'OK' : 'FAILED' };\n"
        f"  if (!fbOk) fb.blocked_reason = {_js_string_literal(_stage_family.FALLBACK + ' fallback ')} + fbCause;\n"
        "  const rec = { stage_role: role, attempts: [fam, { ...fb, fallback_for: fam.family }], "
        f"reported_family: {fallback} }};\n"
        "  log(label + ': ' + fam.family + ' attempt ' + fam.verdict + ' (' + fam.blocked_reason + '); rerunning on ' + "
        f"{fallback} + ' ' + JSON.stringify(rec));\n"
        "  if (!fbOk) throw new Error('stage ' + label + ' BLOCKED after ' + fam.family + ' ' + fam.verdict + ' and a failed '"
        f" + {fallback} + ' fallback: ' + fbCause);\n"
        "  return fbValue;\n"
        "}"
    )


def _agent_call(
    stage: Stage, manifest: Manifest, inputs: PipelineInputs, agent_type_host: str | None,
    prompt: str, label: str, slug: str, finish: str = "",
    stage_families: StageFamilies | None = None,
    rag_block: bool = False,
) -> str:
    """One `produced(` expression, which rejects an empty return; a roster-typed stage gets one literal call site per roster agent type. Every prompt resolves to the script's `RELAY` clause plus its template.

    A stage `stage_families` routes to a non-claude family wraps `_familyStage(...)` in the same `produced(` instead of `agent(`.
    `rag_block` appends the run's `_ragBlock` (empty until the opening prefetch stage returns) after the template;
    a string is the JS splice expression to append instead (the rag block and the research-belt blocks).
    """
    sidecar = sidecar_clause_js("pipeline", manifest.pipeline, label)
    rag = f" + {_RAG_SPLICE if rag_block is True else rag_block}" if rag_block else ""
    prompt = f"(RELAY + REVISIONS + '\\n\\n' + {prompt}{rag} + {sidecar}{finish})"
    family = _family_of(stage_families, manifest, stage)

    def call(p: str, l: str, options: str) -> str:
        if family is None:
            return f"agent({p}, {{ label: {l}, {options} }})"
        return f"_familyStage({_js_string_literal(family)}, {_js_string_literal(_family_role(stage.id))}, {p}, {l}, {{ {options} }})"

    if stage.agent_type_from is None:
        return f"produced({label}, {call(prompt, label, _agent_options(stage, manifest, stage.agent_type, agent_type_host))})"
    name = stage.agent_type_from.split(".", 1)[1]
    types = list(dict.fromkeys(entry["agent_type"] for entry in inputs.lists[name]))
    if stage.fan_out.kind == FAN_OUT_PER_SUBJECT:
        return f"produced({label}, {call(prompt, label, _agent_options(stage, manifest, types[0], agent_type_host))})"
    chain = "".join(
        f"t === {_js_string_literal(t)} ? {call('p', 'l', _agent_options(stage, manifest, t, agent_type_host))} : "
        for t in types
    )
    chain += "Promise.reject(new Error(`no roster agent type for ${l}`))"
    return f"produced({label}, ((p, l, t) => {chain})({prompt}, {label}, rosterTypes[{_js_string_literal(name)}][{slug}]))"


def _roster_guard(stage: Stage) -> str:
    """Drops each runtime slug the roster lacks, logging it by name, before any agent spawns.

    The slugs arrive from an upstream return (mail addressed by name); an invented name must not
    lose the on-roster agents' work, nor reject one agent at a time as an anonymous per-item null.
    Reassigns `items`, so the caller declares it with `let`.
    """
    if stage.agent_type_from is None:
        return ""
    roster = f"rosterTypes[{_js_string_literal(stage.agent_type_from.split('.', 1)[1])}]"
    return (
        f"      const unknown = items.filter((x) => !Object.hasOwn({roster}, x));\n"
        f"      if (unknown.length) {{\n"
        f"        log({_js_string_literal(stage.id)} + "
        f"': dropped slug(s) not on the roster: ' + unknown.join(', ') + "
        f"' (roster: ' + Object.keys({roster}).join(', ') + ')');\n"
        f"        items = items.filter((x) => Object.hasOwn({roster}, x));\n"
        f"        if (items.length === 0) return [];\n"
        f"      }}\n"
    )


def _has_item(text: str) -> bool:
    return "item" in PLACEHOLDER_RE.findall(text)


def _uses_item(stage: Stage, manifest: Manifest) -> bool:
    return _has_item(manifest.templates.get(stage.template, "")) or _has_item(stage.output)


def _member_prompt_chain(prompt: str, sizes: Sequence[int]) -> str:
    """JS expression building a group item's prompt from `item.members`, one `group_prompt` per group size present; members are positional (M1, M2, ...) because the header is fixed per call site."""
    built = [
        group_prompt(
            [f"(item.members[{k}].prompt ?? withItem({prompt}, item.members[{k}].slug))" for k in range(n)],
            [f"M{k + 1}" for k in range(n)],
        )
        for n in sizes
    ]
    expr = f"({built[-1]})"
    for n, text in zip(reversed(sizes[:-1]), reversed(built[:-1])):
        expr = f"(item.members.length === {n} ? ({text}) : {expr})"
    return expr


def _split_rerun_label(label: str, nested: frozenset[str]) -> tuple[str, str]:
    """`(segment, bare label)` of a rerun label: `<segment>/<label>` names a nested segment, any other label is the root segment's (`""`)."""
    head, sep, rest = label.partition("/")
    return (head, rest) if sep and head in nested else ("", label)


def _segment_rerun_labels(rerun_labels: tuple[str, ...], name: str, nested: frozenset[str]) -> tuple[str, ...]:
    """The bare labels of `rerun_labels` that belong to the segment `name` (nested segments carry their own prefix, the root segment none)."""
    want = name if name in nested else ""
    return tuple(bare for prefix, bare in (_split_rerun_label(x, nested) for x in rerun_labels) if prefix == want)


def rerun_label_shape_ok(label: str) -> bool:
    """True when `label` (after any `<segment>/` prefix) has the fan-out agent shape `[<subject>:]<stage>:<n>`; a single-agent stage label (`rag-prefetch`, `synthesize`) never does, so `_check_rerun_labels` always refuses it."""
    parts = label.rpartition("/")[2].split(":")
    return len(parts) >= 2 and bool(parts[-2]) and parts[-1].isdigit() and int(parts[-1]) >= 1


def _check_rerun_labels(
    rerun_labels: tuple[str, ...], counts_by_segment: Mapping[str, Mapping[str, int | None]],
    nested: frozenset[str] = frozenset(),
) -> None:
    """Refuse a rerun label that no fan-out agent of the script can carry (`[<segment>/]<stage>:<n>` or `[<segment>/]<subject>:<stage>:<n>`); a stage whose item count is known at compose time (None = unknown) also bounds `<n>`.

    `counts_by_segment` maps a segment (`""` for the root) to its fan-out stage counts; a label whose segment is not
    in this script (it sits in another part of a split chain) is checked by that part.
    """
    bad = []
    for label in rerun_labels:
        prefix, bare = _split_rerun_label(label, nested)
        fan_out_counts = counts_by_segment.get(prefix)
        if fan_out_counts is None:
            continue
        parts = bare.split(":")
        ok = rerun_label_shape_ok(bare) and parts[-2] in fan_out_counts
        if ok:
            limit = fan_out_counts[parts[-2]]
            ok = limit is None or int(parts[-1]) <= limit
        if not ok:
            bad.append(label)
    if bad:
        stages = sorted({stage for counts in counts_by_segment.values() for stage in counts})
        raise PipelineEmitRefused([f"labels {bad!r} match no fan-out agent; fan-out stages: {stages}"])


def _fan_out_counts(parts) -> dict[str, int | None]:
    """Stage id -> the most items one agent set of the stage can have, or None when the items are only known at run time."""
    counts: dict[str, int | None] = {}
    for _, inputs, (_, _, act) in parts:
        for stage in act:
            fan = stage.fan_out
            if fan.kind != FAN_OUT_OVER:
                continue
            if not fan.emit_time:
                size = None
            elif fan.over_subject:
                size = max((len(subject[fan.field]) for subject in inputs.subjects), default=0)
            else:
                size = len(inputs.lists[fan.inputs])
            seen = counts.get(stage.id, 0)
            counts[stage.id] = None if size is None or seen is None else max(seen, size)
    return counts


def _only_rerun(call: str, item_label: str, rerun_labels: tuple[str, ...] | None) -> str:
    """`call` unchanged without `rerun_labels`; with them, a fan-out agent whose label is unlisted resolves to null instead of spawning."""
    if rerun_labels is None:
        return call
    return f"(RERUN_LABELS.includes({item_label}) ? {call} : Promise.resolve(null))"


def _stage_expression(
    stage: Stage,
    scope: str,
    manifest: Manifest,
    inputs: PipelineInputs,
    stages: Mapping[str, Stage],
    schedule: Schedule,
    agent_type_host: str | None,
    group_sizes: Sequence[int] = (),
    final: bool = False,
    runtime_group: bool = False,
    stage_families: StageFamilies | None = None,
    rag_block: bool = False,
    rerun_labels: tuple[str, ...] | None = None,
) -> str:
    finish = ""
    if final:
        finish = " + (s === subjects[subjects.length - 1] ? FINISH : '')" if scope == SCOPE_SUBJECT else " + FINISH"
    holder = "s" if scope == SCOPE_SUBJECT else "common"
    prompt = f"{holder}.prompts[{_js_string_literal(stage.id)}]"
    output = f"{holder}.outputs[{_js_string_literal(stage.id)}]"
    label = _js_string_literal(f":{stage.id}" if scope == SCOPE_SUBJECT else stage.id)
    if scope == SCOPE_SUBJECT:
        label = f"s.subject + {label}"
    fanned = stage.fan_out.kind == FAN_OUT_OVER
    size = f", {stage.max_concurrent}" if stage.max_concurrent is not None else ""
    fan = "inChunks" if stage.max_concurrent is not None else "fanOut"
    item_label = (
        f"s.subject + {_js_string_literal(f':{stage.id}:')} + (i + 1)"
        if scope == SCOPE_SUBJECT
        else f"{_js_string_literal(f'{stage.id}:')} + (i + 1)"
    )
    if stage.fire_check:
        filled = f"{prompt}.split({json.dumps(FIRE_BACKEND_MARK)}).join(FIRE_BACKEND)"
        expr = _agent_call(stage, manifest, inputs, agent_type_host, filled, label, "item", finish, None, rag_block) + ".catch(() => null)"
    elif not fanned:
        expr = _agent_call(stage, manifest, inputs, agent_type_host, prompt, label, "item", finish, stage_families, rag_block)
    elif stage.fan_out.emit_time:
        item_prompt = f"(item.prompt ?? withItem({prompt}, item.slug))"
        if group_sizes:
            item_prompt = f"(item.members ? {_member_prompt_chain(prompt, group_sizes)} : {item_prompt})"
        call = _agent_call(stage, manifest, inputs, agent_type_host, item_prompt, item_label, "item.slug", finish, stage_families, rag_block)
        call = _only_rerun(call, item_label, rerun_labels)
        expr = (
            "(async () => {\n"
            f"      const items = {holder}.items[{_js_string_literal(stage.id)}];\n"
            f"      return {fan}(items, (item, i) =>\n"
            f"        {call}{size});\n"
            "    })()"
        )
    else:
        items = _source_list(stage, scope, stages, schedule)

        def fill_at(index: str) -> str:
            text = f"withItem({prompt}, item)" if _uses_item(stage, manifest) else prompt
            if not _has_item(stage.output):
                text += f" + fanTrailer(item, {index} + 1, items.length, {output})"
            return text

        if runtime_group:
            n = RUNTIME_GROUP_MAX_ITEMS
            stage_id = _js_string_literal(f"{stage.id}:")
            members = f"chunk.map((item, j) => {fill_at('(i + j)')})"
            ids = f"chunk.map((_, j) => {stage_id} + (i + j + 1))"
            both = f"(chunk.length === 1 ? {fill_at('i')} : groupPromptOf({ids}, {members}))"
            call = _agent_call(stage, manifest, inputs, agent_type_host, both, item_label, "item", finish, stage_families, rag_block)
            call = _only_rerun(call, item_label, rerun_labels)
            expr = (
                "(async () => {\n"
                f"      const items = {items};\n"
                "      if (items.length === 0) return [];\n"
                "      const chunks = [];\n"
                f"      for (let c = 0; c < items.length; c += {n}) chunks.push(items.slice(c, c + {n}));\n"
                f"      return {fan}(chunks, (chunk, k) => {{\n"
                f"        const i = k * {n};\n"
                "        const item = chunk[0];\n"
                f"        return {call};\n"
                f"      }}{size});\n"
                "    })()"
            )
        else:
            call = _agent_call(stage, manifest, inputs, agent_type_host, fill_at("i"), item_label, "item", finish, stage_families, rag_block)
            call = _only_rerun(call, item_label, rerun_labels)
            expr = (
                "(async () => {\n"
                f"      {'let' if stage.agent_type_from else 'const'} items = {items};\n"
                "      if (items.length === 0) return [];\n"
                f"{_roster_guard(stage)}"
                f"      return {fan}(items, (item, i) =>\n"
                f"        {call}{size});\n"
                "    })()"
            )
    empty = "[]" if fanned else "null"
    if stage.when is not None and stage.when.kind != WHEN_FLAG:
        condition = _when_condition(stage, scope, stages, schedule)
        expr = f"({condition} ? {expr} : Promise.resolve({empty}))"
    if stage.optional:
        message = _js_string_literal(f"optional stage {stage.id} failed: ")
        expr = (
            "(async () => {\n"
            f"      try {{ return await {expr}; }} catch (err) {{\n"
            f"        log({message} + String(err && err.message || err));\n"
            f"        return {empty};\n"
            "      }\n"
            "    })()"
        )
    return expr


def _level_lines(
    scope: str,
    manifest: Manifest,
    inputs: PipelineInputs,
    schedule: Schedule,
    stages: Mapping[str, Stage],
    agent_type_host: str | None,
    indent: str,
    tag: str = "",
    segment: tuple[str, str] | None = None,
    group_sizes: Mapping[str, Sequence[int]] | None = None,
    final_stage: tuple[str, str] | None = None,
    fanout_group: str = "auto",
    stage_families: StageFamilies | None = None,
    rag_block: bool = False,
    rerun_labels: tuple[str, ...] | None = None,
) -> list[str]:
    target = _RETURN_NAME[scope]
    lines: list[str] = []
    for level in schedule.levels.get(scope, ()):
        for title in dict.fromkeys(stage_phase(stages[i]) for i in level):
            lines.append(f"{indent}phase({_js_string_literal(title)});")
        for stage_id in level:
            producer = stages[stage_id].requires_output
            if producer is None or producer in schedule.skipped:
                continue
            holder = "s" if schedule.scope.get(producer) == SCOPE_SUBJECT else "common"
            w_cond = (
                _when_condition(stages[stage_id], scope, stages, schedule)
                if stages[stage_id].when is not None and stages[stage_id].when.kind != WHEN_FLAG
                else None
            )
            lines += _halt_lines(
                stages[stage_id], scope, manifest.pipeline, inputs, indent, tag, segment, segment_name(manifest, inputs),
                escalate=_escalate_options(stages[stage_id], manifest, agent_type_host),
                prereq=(f"{holder}.outputs[{_js_string_literal(producer)}]", _prerequisite_options(agent_type_host)),
                when_cond=w_cond,
            )
        exprs = [
            _stage_expression(
                stages[i], scope, manifest, inputs, stages, schedule, agent_type_host, (group_sizes or {}).get(i, ()),
                final_stage == (scope, i),
                _runtime_grouped(stages[i], manifest, fanout_group),
                stage_families,
                rag_block,
                rerun_labels,
            )
            for i in level
        ]
        if len(level) == 1:
            lines.append(f"{indent}{target}[{_js_string_literal(level[0])}] = await {exprs[0]};")
        else:
            thunks = ",\n".join(f"{indent}  () => {e}" for e in exprs)
            lines.append(f"{indent}{{")
            lines.append(f"{indent}  const level = await parallel([\n{thunks}\n{indent}  ]);")
            for k, stage_id in enumerate(level):
                lines.append(f"{indent}  {target}[{_js_string_literal(stage_id)}] = level[{k}];")
            lines.append(f"{indent}}}")
        for stage_id in level:
            w_cond = (
                _when_condition(stages[stage_id], scope, stages, schedule)
                if stages[stage_id].when is not None and stages[stage_id].when.kind != WHEN_FLAG
                else None
            )
            lines += _halt_lines(
                stages[stage_id], scope, manifest.pipeline, inputs, indent, tag, segment, segment_name(manifest, inputs),
                escalate=_escalate_options(stages[stage_id], manifest, agent_type_host),
                when_cond=w_cond,
            )
            if inputs.probe_checks and _is_probe_stage(stages[stage_id]) and scope != SCOPE_SUBJECT:
                lines += _halt_lines(
                    stages[stage_id], scope, manifest.pipeline, inputs, indent, tag, segment, segment_name(manifest, inputs),
                    gate=lambda block, st=stages[stage_id]: _probe_gate_lines(
                        st, scope, manifest, inputs, stages, agent_type_host, block, indent, stage_families, rag_block, rerun_labels,
                    ),
                    when_cond=w_cond,
                )
        lines.append("")
    return lines


def _escalate_options(stage: Stage, manifest: Manifest, agent_type_host: str | None) -> str | None:
    """Agent options of the escalate call a preflight halt makes, else None."""
    if manifest.pipeline != _rc.PREFLIGHT_PIPELINE:
        return None
    return _agent_options(replace(stage, schema=None, effort=None), manifest, stage.agent_type, agent_type_host)


_PREREQ_SCHEMA = {
    "type": "object",
    "required": ["missing"],
    "properties": {"missing": {"type": "array", "items": {"type": "string"}}},
}


def _prerequisite_options(agent_type_host: str | None) -> str:
    """Agent options of the read-only relay call that probes a stage's required prior output."""
    return ", ".join([
        f"agentType: {_js_string_literal(_degrade_agent_type(CLOSE_AGENT_TYPE, agent_type_host))}",
        f"model: {_js_string_literal(resolve_agent_model(CLOSE_AGENT_TYPE))}",
        "effort: 'low'",
        f"schema: {json.dumps(_PREREQ_SCHEMA, sort_keys=True)}",
    ])


def _prerequisite_lines(
    stage: Stage, prereq: tuple[str, str], block: Callable[[str, str], list[str]], indent: str
) -> list[str]:
    """JS probing `stage.requires_output`'s output file, halting through `block` when it is absent or empty.

    The script has no filesystem, so one read-only relay call does the look. A probe that returns
    no verdict halts the run as well: an unchecked output is not a present one.
    """
    output_ref, options = prereq
    tail = re.sub(r"\W", "_", stage.id)
    want, need = f"want_{tail}", f"need_{tail}"
    producer = stage.requires_output
    ask = (
        _js_string_literal(
            "Using one read-only command, check that this file exists and is not empty, and change nothing: "
        )
        + f" + {want} + "
        + _js_string_literal(
            ". Return missing as an array holding that exact path when it is absent or empty, else an empty array."
        )
    )
    lead = _js_string_literal(f"stage {producer} left no output at ")
    after = _js_string_literal(
        f" (stage {stage.id} requires it); fix stage {producer} and re-run, nothing downstream ran"
    )
    unchecked = _js_string_literal(
        f"stage {stage.id}: could not check stage {producer}'s output before dispatch; re-run, nothing downstream ran"
    )
    return [
        f"{indent}const {want} = {output_ref};",
        f"{indent}const {need} = await agent({ask}, {{ label: {_js_string_literal('prereq:' + stage.id)}, {options} }}).catch(() => null);",
        *block(
            f"!{need} || !Array.isArray({need}.missing)",
            f"[{unchecked}]",
        ),
        *block(f"{need}.missing.length > 0", f"[{lead} + {want} + {after}]"),
    ]


_PROBE_GATE_JS = """{
  const checks = @DATA@;
  const look = async (list, label) => {
    const said = await agent(@ASK_HEAD@ + list.map((c) => c.path).join('; ') + @ASK_TAIL@, { label, @CHECK_OPTIONS@ }).catch(() => null);
    return said && Array.isArray(said.missing) ? list.filter((c) => said.missing.includes(c.path)) : list;
  };
  let lacking = await look(checks, 'probe-check');
  const retry = lacking.filter((c) => c.need === 'required');
  if (retry.length > 0) {
    const redo = new Set(retry.map((c) => c.slug));
    const again = common.items[@STAGE@].flatMap((it) => it.members ?? [it]).filter((it) => redo.has(it.slug));
    await parallel(again.map((item, i) => () => @RETRY_CALL@.catch(() => null)));
    const still = await look(retry, 'probe-check:retry');
    lacking = lacking.filter((c) => c.need !== 'required' || still.some((s) => s.slug === c.slug));
  }
  const dead = lacking.filter((c) => c.need === 'required');
  const unresearched = lacking.filter((c) => c.need !== 'required');
  @TARGET@['probe-check'] = {
    retried: retry.map((c) => c.slug),
    not_researched: lacking.map((c) => ({ probe: c.refs.join(', '), path: c.path, need: c.need, questions: c.questions })),
  };
@HALT@
  if (unresearched.length > 0) {
    const section = @NOTE_TITLE@ + unresearched.flatMap((c) => c.questions.map((q) => '- ' + q + ' (not researched: local probe ' + c.refs.join(', ') + ' left no file at ' + c.path + ')')).join('\\n') + '\\n';
    await agent(@NOTE_HEAD@ + section, { label: 'probe-note', @NOTE_OPTIONS@ }).catch(() => null);
  }
}"""


def _probe_gate_lines(
    stage: Stage, scope: str, manifest: Manifest, inputs: PipelineInputs, stages: Mapping[str, Stage],
    agent_type_host: str | None, block: Callable[[str, str], list[str]], indent: str,
    stage_families: StageFamilies | None, rag_block: bool, rerun_labels: tuple[str, ...] | None,
) -> list[str]:
    """JS run after the probe stage: is each probe's output file there, is it required, which command was due.

    The script has no filesystem, so one read-only relay agent looks. A required probe whose file is
    missing or empty (or whose check returns no verdict) is re-dispatched once, alone, then halts the run
    through `block` naming the probe ref, the file and the allowlist command, before the next stage. An
    optional one is recorded in the returned `probe-check` entry and appended to the brief as not researched.
    Under `rerun_labels` only the probes being re-run are checked. Returns [] when nothing is to check.
    """
    probes = list(inputs.lists.get(_rc.PROBES_LIST, ()))
    data = []
    for check in inputs.probe_checks:
        at = probes.index(check.slug) if check.slug in probes else -1
        if rerun_labels is not None and f"{stage.id}:{at + 1}" not in rerun_labels:
            continue
        path = _fill(stage.output, manifest=manifest, inputs=inputs, stages=stages, subject=None, errors=[], item=check.slug)
        data.append({
            "slug": check.slug, "path": path, "need": check.need, "refs": list(check.refs),
            "commands": list(check.commands), "questions": list(check.questions),
        })
    if not data:
        return []
    holder = _RETURN_NAME[scope]
    retry_call = _agent_call(
        stage, manifest, inputs, agent_type_host,
        f"(item.prompt ?? withItem(common.prompts[{_js_string_literal(stage.id)}], item.slug))",
        f"{_js_string_literal(f'{stage.id}:retry:')} + item.slug", "item.slug", "", stage_families, rag_block,
    )
    lead = _js_string_literal("required probe ")
    middle = _js_string_literal(" left no file at ")
    cmd = _js_string_literal(" after one retry; command due: ")
    tail = _js_string_literal(
        f"; fix the probe and re-run, stage {_next_stage_names(stage, stages)} did not run"
    )
    remedy = (
        f"dead.map((c) => {lead} + c.refs.join(', ') + {middle} + c.path + {cmd} + c.commands.join(' ; ') + {tail})"
    )
    note_options = _agent_options(replace(stage, schema=None, effort=None), manifest, stage.agent_type, agent_type_host)
    values = {
        "@DATA@": json.dumps(data, ensure_ascii=True),
        "@ASK_HEAD@": _js_string_literal(
            "Using one read-only command, check that each of these files exists and is not empty, and change nothing: "
        ),
        "@ASK_TAIL@": _js_string_literal(
            ". Return missing as an array holding the exact path of each one that is absent or empty, else an empty array."
        ),
        "@CHECK_OPTIONS@": _prerequisite_options(agent_type_host),
        "@STAGE@": _js_string_literal(stage.id),
        "@RETRY_CALL@": retry_call,
        "@TARGET@": holder,
        "@NOTE_TITLE@": _js_string_literal("## Not researched (probe left no file)\n\n"),
        "@NOTE_HEAD@": _js_string_literal(
            f"Append exactly the text after the colon to the end of the file {inputs.brief}, change nothing else there, then reply done: "
        ),
        "@NOTE_OPTIONS@": note_options,
        "@HALT@": "\n".join(block("dead.length > 0", remedy)),
    }
    text = re.sub(r"@[A-Z_]+@", lambda m: values.get(m.group(0), m.group(0)), _PROBE_GATE_JS)
    return [f"{indent}{line}" if line else line for line in text.split("\n")]


def _is_probe_stage(stage: Stage) -> bool:
    """The stage fanning out over the `probes` list: its output files are the ones `ProbeCheck` checks."""
    return stage.fan_out.over_inputs and stage.fan_out.inputs == _rc.PROBES_LIST


def _next_stage_names(stage: Stage, stages: Mapping[str, Stage]) -> str:
    """The stage ids that depend on `stage`, `/`-joined, for a halt's text."""
    return "/".join(s.id for s in stages.values() if stage.id in s.depends_on) or "downstream"


def _halt_lines(
    stage: Stage, scope: str, pipeline: str, inputs: PipelineInputs, indent: str, tag: str,
    segment: tuple[str, str] | None = None, name: str | None = None, escalate: str | None = None,
    prereq: tuple[str, str] | None = None,
    gate: Callable[[Callable[[str, str], list[str]]], list[str]] | None = None,
    when_cond: str | None = None,
) -> list[str]:
    """The early exits of a stage's halts, each ending the run (or, given `segment`, its leg) before the next stage.

    Given `gate` (a function of the halt-block builder), returns the lines it builds from it, ahead of the next stage.

    Given `prereq` (the producer's output path expression, the probe's agent options), returns only
    the `requires_output` check, to run before `stage` dispatches.

    Given `escalate` (agent options; the preflight's), a halt first appends an escalate line to the
    run's EM mailbox and then ends the whole run, not just its leg: a source the PM named is required.

    `name` is the segment's name in `segment_halts` (default: the pipeline); the `halted` literal
    always carries the pipeline.

    `halts_unless` trusts the stage's own boolean; `halts_unless_nonempty` and `halts_unless_count`
    compare structured return fields against the emit-time roster, with a remedy composed here.
    `segment` is (block label, leg name): the halt records itself in `segment_halts` and breaks
    to the label instead of returning.
    """
    ref = f"{_RETURN_NAME[scope]}[{_js_string_literal(stage.id)}]"
    push = (
        f"results.push({{ subject: s.subject, returns: ret{tag} }});"
        if scope == SCOPE_SUBJECT
        else f"results.push({{ scope: {_js_string_literal(scope)}, returns: {_RETURN_NAME[scope]}{tag} }});"
    )
    halted = _js_string_literal(f"{pipeline}.{stage.id}")

    def block(condition: str, remedy: str) -> list[str]:
        if when_cond:
            condition = f"({when_cond}) && ({condition})"
        if escalate is not None:
            # The mailbox line is written by a model call (best-effort, failure swallowed): the
            # emitted script has no file primitive.
            mail = f"{inputs.scratch_dir.rstrip('/')}/mail/{EM_MAILBOX}"
            who = _js_string_literal(f"{pipeline}.{stage.id}")
            instruction = _js_string_literal(
                "Append exactly this one JSON line (and nothing else) to the file named below, creating the file "
                f"and its directory if absent, then reply done. File: {mail} Line: "
            )
            record = (
                f"JSON.stringify({{ from: {who}, escalate: true, text: {who} + "
                "' halted the run before any spend (a required source is unavailable): ' + remedy.join('; ') })"
            )
            lines = [
                f"{indent}if ({condition}) {{",
                f"{indent}  {push}",
                f"{indent}  const remedy = {remedy};",
                f"{indent}  await agent({instruction} + {record}, {{ label: 'escalate', {escalate} }}).catch(() => null);",
            ]
            if segment is not None:
                lines.append(
                    f"{indent}  segment_halts.push({{ segment: {_js_string_literal(name or pipeline)}, "
                    f"leg: {_js_string_literal(segment[1])}, halted: {halted}, decision_required: remedy }});"
                )
            tail = ", segment_halts" if segment is not None else ""
            lines += [
                f"{indent}  return {{ halted: {halted}, decision_required: remedy, results{tail} }};",
                f"{indent}}}",
            ]
            return lines
        if segment is not None:
            label, leg = segment
            return [
                f"{indent}if ({condition}) {{",
                f"{indent}  {push}",
                f"{indent}  segment_halts.push({{ segment: {_js_string_literal(name or pipeline)}, "
                f"leg: {_js_string_literal(leg)}, halted: {halted}, decision_required: {remedy} }});",
                f"{indent}  break {label};",
                f"{indent}}}",
            ]
        return [
            f"{indent}if ({condition}) {{",
            f"{indent}  {push}",
            f"{indent}  return {{ halted: {halted}, decision_required: {remedy}, results }};",
            f"{indent}}}",
        ]

    if gate is not None:
        return gate(block)
    if prereq is not None:
        return _prerequisite_lines(stage, prereq, block, indent)
    if stage.fire_check:
        field = _js_string_literal(stage.halts_unless)
        head = _js_string_literal(f"stage {stage.id}: fire backend ")
        verdict = (
            f"({ref} && {ref}[{field}] === false ? ' refused without a reason' : ' returned no verdict')"
        )
        return block(
            f"!{ref} || {ref}[{field}] !== true",
            f"(Array.isArray({ref}?.remedy) && {ref}.remedy.length > 0 ? {ref}.remedy : [{head} + FIRE_BACKEND + {verdict}])",
        )
    lines: list[str] = []
    if stage.halts_unless is not None:
        field = _js_string_literal(stage.halts_unless)
        head = _js_string_literal(f"stage {stage.id}: gate ")
        tail = _js_string_literal(f"; the stage must return {stage.halts_unless}: true, nothing downstream ran")
        case = (
            f"(!{ref} || typeof {ref} !== 'object' ? 'returned no result' : "
            f"{ref}[{field}] === undefined ? 'returned no {stage.halts_unless} field' : "
            f"{ref}[{field}] === false ? 'reported {stage.halts_unless}: false' : "
            f"'returned a non-boolean {stage.halts_unless}')"
        )
        lines += block(
            f"!{ref} || typeof {ref} !== 'object' || {ref}[{field}] !== true",
            f"(Array.isArray({ref}?.remedy) && {ref}.remedy.length > 0 ? {ref}.remedy : [{head} + {case} + {tail}])",
        )
    if stage.halts_unless_nonempty is not None:
        field = _js_string_literal(stage.halts_unless_nonempty)
        message = _js_string_literal(
            f"stage {stage.id} returned no {stage.halts_unless_nonempty}; "
            f"fix the stage's inputs and re-run, nothing downstream ran"
        )
        lines += block(
            f"!{ref} || typeof {ref} !== 'object' || !Array.isArray({ref}[{field}]) || {ref}[{field}].length === 0",
            f"[{message}]",
        )
    if stage.halts_unless_count is not None:
        count = stage.halts_unless_count
        size = len(inputs.lists[count.equals])

        def value(name: str) -> str:
            cell = f"{ref}[{_js_string_literal(name)}]"
            return f"(Array.isArray({cell}) ? {cell}.length : {cell})"

        mismatch = " || ".join(f"{value(f)} !== {size}" for f in count.fields)
        seen = " + ', ' + ".join(
            f"{_js_string_literal(f + '=')} + String({ref}[{_js_string_literal(f)}] === undefined ? 'missing' : {value(f)})"
            for f in count.fields
        )
        lead = _js_string_literal(f"stage {stage.id} disagrees with the {size}-entry {count.equals} roster (")
        tail = _js_string_literal("); reconcile them and re-run, nothing downstream ran")
        lines += block(f"!{ref} || {mismatch}", f"[{lead} + {seen} + {tail}]")
    return lines


def _element_value(element: object) -> object:
    """What `{{item}}` binds for one list element: a roster entry binds its slug."""
    return element["slug"] if isinstance(element, dict) and "slug" in element else element


def _unit_part(text: str) -> str:
    """`text` reduced to characters that cannot trip the meta pure-literal check."""
    return re.sub(r"[^\w./+-]", "_", text)


def _unit_ids(prefix: str, slugs: Sequence[str | None]) -> list[str]:
    """One unique unit id per element, `prefix` + its slug (its position when it has none)."""
    seen: set[str] = set()
    out: list[str] = []
    for i, slug in enumerate(slugs):
        uid = prefix + (_unit_part(slug) if slug else str(i + 1))
        if uid in seen:
            uid = f"{uid}#{i + 1}"
        seen.add(uid)
        out.append(uid)
    return out


def _shares_prompt(stage: Stage, manifest: Manifest) -> bool:
    """A fan-out stage whose agents can share a prompt: no schema, no roster type, and
    nothing reads its returns (another stage's `when` or `over` source, its own halts)."""
    if stage.schema is not None or stage.agent_type_from is not None or stage.produces_brief:
        return False
    if stage.halts_unless or stage.halts_unless_nonempty or stage.halts_unless_count is not None:
        return False
    return not any(
        other.id != stage.id
        and ((other.when is not None and other.when.stage == stage.id) or other.fan_out.source == stage.id)
        for other in manifest.stages
    )


def _groupable(stage: Stage, manifest: Manifest) -> bool:
    """An emit-time fan-out stage whose agents can share a prompt."""
    return stage.fan_out.emit_time and _shares_prompt(stage, manifest)


def _runtime_groupable(stage: Stage, manifest: Manifest) -> bool:
    """A fan-out over a run-time list whose agents can share a prompt."""
    return stage.fan_out.kind == FAN_OUT_OVER and not stage.fan_out.emit_time and _shares_prompt(stage, manifest)


def _runtime_grouped(stage: Stage, manifest: Manifest, fanout_group: str) -> bool:
    """Whether the composed script gives a run-time list one agent per `RUNTIME_GROUP_MAX_ITEMS` items."""
    return fanout_group == "auto" and _runtime_groupable(stage, manifest)


Segment = tuple[Manifest, PipelineInputs, Schedule]


def _segment(
    manifest: Manifest,
    inputs: PipelineInputs,
    schedule: Schedule,
    agent_type_host: str | None,
    errors: list[str],
    *,
    chained: bool,
    segment: tuple[str, str] | None = None,
    skip_guard: bool = False,
    fanout_group: str = "auto",
    tally: list | None = None,
    final: bool = False,
    stage_families: StageFamilies | None = None,
    rag_block: bool = False,
    rerun_labels: tuple[str, ...] | None = None,
    run_label: str | None = None,
) -> tuple[list[str], list[str], list[Stage]]:
    """A segment's data consts, its body lines and its active stages; a chained segment leaves `results` to the chain and tags its result entries with the pipeline.

    `segment` is (block label, leg) for a scoped segment; `skip_guard` opens it with the check that
    skips it once an earlier segment of its leg has halted. `tally` collects one
    `(units, agents, run_time, groups)` entry per stage a script run reaches.
    """
    stages = {stage.id: stage for stage in manifest.stages}
    group_sizes: dict[str, tuple[int, ...]] = {}
    if (
        ITEM_MARK in inputs.brief
        or ITEM_MARK in (inputs.validator or "")
        or any(ITEM_MARK in json.dumps(sub) for sub in inputs.subjects)
    ):
        errors.append("the brief, the validator or a subject carries the reserved item marker")
    first = manifest.stages[0] if manifest.stages else None
    rebinds = first is not None and first.produces_brief and first.id not in schedule.skipped

    def fill_stage(stage: Stage, subject: str | None, item: Mapping | str | None = None) -> tuple[str, str]:
        template = manifest.templates[stage.template]
        scratch = (
            f"{inputs.scratch_dir.rstrip('/')}/{subject_slug(subject)}"
            if manifest.subjects_mode and subject is not None else None
        )
        kwargs = dict(
            manifest=manifest, inputs=inputs, stages=stages, subject=subject, errors=errors,
            item=item, scratch=scratch, run_id=run_label,
        )
        if rebinds and stage.id != first.id:
            kwargs["brief"] = _fill(first.output, **{**kwargs, "item": None})
        return _fill(template, **kwargs), _fill(stage.output, **kwargs)

    def scoped(scope: str, subject: str | dict | None) -> dict[str, dict]:
        name = None if subject is None else subject_key(subject)
        prompts, outputs, items = {}, {}, {}
        for stage in manifest.stages:
            if schedule.scope.get(stage.id) != scope:
                continue
            if stage.fan_out.emit_time:
                elements = subject[stage.fan_out.field] if stage.fan_out.over_subject else inputs.lists[stage.fan_out.inputs]
                items[stage.id] = []
                for element in elements:
                    value = _element_value(element) if stage.fan_out.over_inputs else element
                    prompt, output = fill_stage(stage, name, value)
                    items[stage.id].append(
                        {"prompt": prompt, "output": output, "slug": value if isinstance(value, str) else None}
                    )
                full = items[stage.id]
                # One shared prompt when every item's prompt differs only by its slug (a roster
                # entry's slug, or a string element itself): N copies of a multi-KB template
                # otherwise ride in the script.
                if elements and (
                    all(isinstance(e, dict) and "slug" in e for e in elements)
                    or all(isinstance(e, str) for e in elements)
                ):
                    seen = len(errors)
                    shared, _ = fill_stage(stage, name, ITEM_MARK)
                    probe_failed = len(errors) > seen
                    del errors[seen:]
                    if not probe_failed and all(e["prompt"] == shared.replace(ITEM_MARK, e["slug"]) for e in full):
                        prompts[stage.id] = shared
                        items[stage.id] = [{"slug": e["slug"]} for e in full]
                prefix = f"{_unit_part(name)}/{stage.id}:" if name is not None else f"{stage.id}:"
                ids = _unit_ids(prefix, [e["slug"] for e in full])
                if _groupable(stage, manifest):
                    groups = propose_groups(
                        [Unit(uid, stage.id, len(e["prompt"].encode("utf-8"))) for uid, e in zip(ids, full)],
                        fanout_group,
                    )
                else:
                    groups = tuple((uid,) for uid in ids)
                if any(len(g) > 1 for g in groups):
                    at = {uid: i for i, uid in enumerate(ids)}
                    base = items[stage.id]
                    items[stage.id] = [
                        base[at[g[0]]] if len(g) == 1 else {
                            "slug": "+".join(full[at[u]]["slug"] or u for u in g),
                            "members": [base[at[u]] if "prompt" not in base[at[u]] else
                                        {"prompt": base[at[u]]["prompt"], "slug": base[at[u]]["slug"]} for u in g],
                        }
                        for g in groups
                    ]
                    group_sizes[stage.id] = tuple(sorted({*group_sizes.get(stage.id, ()), *(len(g) for g in groups if len(g) > 1)}))
                if tally is not None:
                    tally.append((len(elements), len(groups), False, groups))
            else:
                runtime_item = ITEM_MARK if stage.fan_out.kind == FAN_OUT_OVER else None
                prompts[stage.id], outputs[stage.id] = fill_stage(stage, name, runtime_item)
                if tally is not None:
                    tally.append((1, 1, stage.fan_out.kind == FAN_OUT_OVER, ()))
        return {"prompts": prompts, "outputs": outputs, **({"items": items} if items else {})}

    has_subject_stage = any(v == SCOPE_SUBJECT for v in schedule.scope.values())
    subject_data = [
        {
            "subject": subject_key(sub),
            **(scoped(SCOPE_SUBJECT, sub) if has_subject_stage else {}),
        }
        for sub in inputs.subjects
    ]
    common = {
        scope: scoped(scope, None) for scope in (SCOPE_PRE, SCOPE_POST)
    }
    active = [stage for stage in manifest.stages if stage.id not in schedule.skipped]
    has_common = any(common[s]["prompts"] or common[s].get("items") for s in common)
    roster_names = sorted({
        s.agent_type_from.split(".", 1)[1] for s in active
        if s.agent_type_from is not None and s.fan_out.kind == FAN_OUT_OVER
    })
    data = []
    if skip_guard:
        label, leg = segment
        data.append(
            f"if (segment_halts.some((h) => h.leg === {_js_string_literal(leg)})) {{ "
            f"segment_halts.push({{ segment: {_js_string_literal(segment_name(manifest, inputs))}, "
            f"leg: {_js_string_literal(leg)}, skipped: true }}); break {label}; }}"
        )
    data.append(f"const subjects = {json.dumps(subject_data, ensure_ascii=True, indent=1)};")
    if has_common:
        merged = {
            "prompts": {**common[SCOPE_PRE]["prompts"], **common[SCOPE_POST]["prompts"]},
            "outputs": {**common[SCOPE_PRE]["outputs"], **common[SCOPE_POST]["outputs"]},
        }
        merged_items = {**common[SCOPE_PRE].get("items", {}), **common[SCOPE_POST].get("items", {})}
        if merged_items:
            merged["items"] = merged_items
        data.append(f"const common = {json.dumps(merged, ensure_ascii=True, indent=1)};")
    if roster_names:
        roster = {n: {e["slug"]: e["agent_type"] for e in inputs.lists[n]} for n in roster_names}
        data.append(f"const rosterTypes = {json.dumps(roster, ensure_ascii=True, indent=1)};")

    final_stage = _final_stage(schedule) if final else None
    tag = f", pipeline: {_js_string_literal(manifest.pipeline)}" if chained else ""
    if chained and inputs.segment_key:
        tag += f", segment: {_js_string_literal(inputs.segment_key)}"
    body = ["const pre = {};", "const post = {};", "const subjRets = [];"]
    if not chained:
        body.append("const results = [];")
    body.append("")
    body += _level_lines(SCOPE_PRE, manifest, inputs, schedule, stages, agent_type_host, "", tag, segment, group_sizes=group_sizes, final_stage=final_stage, fanout_group=fanout_group, stage_families=stage_families, rag_block=rag_block, rerun_labels=rerun_labels)
    body += ["for (const s of subjects) {", "  const ret = {};", "  subjRets.push(ret);", "  try {"]
    body += _level_lines(SCOPE_SUBJECT, manifest, inputs, schedule, stages, agent_type_host, "    ", tag, segment, group_sizes=group_sizes, final_stage=final_stage, fanout_group=fanout_group, stage_families=stage_families, rag_block=rag_block, rerun_labels=rerun_labels)
    body += [
        f"    results.push({{ subject: s.subject, returns: ret{tag} }});",
        "  } catch (err) {",
        f"    results.push({{ subject: s.subject, returns: ret, error: String(err && err.message || err){tag} }});",
        "  }",
        "}",
        "",
    ]
    body += _level_lines(SCOPE_POST, manifest, inputs, schedule, stages, agent_type_host, "", tag, segment, group_sizes=group_sizes, final_stage=final_stage, fanout_group=fanout_group, stage_families=stage_families, rag_block=rag_block, rerun_labels=rerun_labels)
    for scope in (SCOPE_PRE, SCOPE_POST):
        if schedule.levels.get(scope):
            body.append(f"results.push({{ scope: {_js_string_literal(scope)}, returns: {_RETURN_NAME[scope]}{tag} }});")
    return data, body, active


RESEARCH_CLOSE_OP = "research.close"

_CLOSE_SCHEMA = {
    "type": "object",
    "required": ["exit_code", "reply"],
    "properties": {"exit_code": {"type": "integer"}, "reply": {"type": "string"}},
}


# op-relay, not the queue-grind op-runner: the op-runner's contract admits only `--params-file
# <run_dir>/records/<batch>.json` and refuses the inline-JSON call closeInRun sends.
CLOSE_AGENT_TYPE = "coordinator:op-relay"


def _close_agent_options(agent_type_host: str | None) -> str:
    return ", ".join([
        f"agentType: {_js_string_literal(_degrade_agent_type(CLOSE_AGENT_TYPE, agent_type_host))}",
        f"model: {_js_string_literal(resolve_agent_model(CLOSE_AGENT_TYPE))}",
        f"schema: {json.dumps(_CLOSE_SCHEMA, sort_keys=True)}",
    ])


#: Turns a close reply's pre-commit example-retrieval-repo halt (`halted_by.halted` one of the four rag kinds) into the
#: run's `halted_by`, carrying the reply's `rag_use` and `next_action`; the close committed nothing.
_RAG_HALT_JS = (
    f"const _ragHaltKinds = {json.dumps(list(_RAG_HALT_KINDS))};\n"
    """const ragHaltOf = (c) => {
  const hb = c?.halted_by;
  if (!hb || typeof hb !== 'object' || !_ragHaltKinds.includes(hb.halted)) return {};
  const halted = { ...hb, rag_use: c.rag_use ?? hb.rag_use ?? null, next_action: c.next_action ?? hb.next_action };
  results.push({ scope: 'close', halted });
  return { halted_by: halted };
};"""
)


#: A close reply halted `criterion_not_met` (the sizing still owes register rows; its archive is committed) returns as
#: `halted_by` carrying the reply's own refire `next_action`, never as a bare green `closed`. Any other close that ran
#: and refused (committed not true, or a non-zero exit_code, a throw included) returns `halted_by` naming the
#: `research-close` leg; a `closed` of null means no close ran and adds nothing.
_CLOSE_HALT_JS = (
    "const closeHalt = closed?.halted === 'criterion_not_met' && closed.committed === true"
    " && !(typeof closed.exit_code === 'number' && closed.exit_code !== 0) ? { halted_by: closed }"
    " : (closed && typeof closed === 'object' && (closed.committed !== true"
    " || (typeof closed.exit_code === 'number' && closed.exit_code !== 0)))"
    " ? { halted_by: { ...(closed.halted === 'criterion_not_met' ? closed : {}),"
    " leg: 'research-close', halted: closed.halted ?? 'close_refused',"
    " exit_code: closed.exit_code ?? null, committed: closed.committed === true,"
    " reply: closed.reply ?? closed.threw ?? null } }"
    " : {};"
)

_CLOSE_RETURN_HALT_JS = (
    _CLOSE_HALT_JS,
    _RAG_HALT_JS,
    "const ragHalt = ragHaltOf(closed);",
    """if (ragHalt.halted_by && closeHalt.halted_by?.leg) {
  const { leg, exit_code, committed, reply } = closeHalt.halted_by;
  Object.assign(ragHalt.halted_by, { leg, exit_code, committed, reply });
}""",
)


def _close_in_run_js(options: str) -> list[str]:
    """Emit one relay call for research.close, retaining stdout and exit status on refusal."""
    return [
        r"""const closeInRun = async (action) => {
  const cmd = 'coordinator-invoke ' + action.op + " '" + String(JSON.stringify(action.params)).replace(/'/g, "'\\''") + "'";
  try {
    const r = await agent('Run this single command and return its exit code and its stdout verbatim as reply. Run nothing else.\n\n' + cmd, { label: 'research-close', """
        + options
        + r""" });
    const text = String(r?.reply ?? '');
    const tryParse = (s) => { try { return JSON.parse(s); } catch (e) { return null; } };
    let parsed = tryParse(text);
    if (parsed === null) {
      const a = text.indexOf('{'), b = text.lastIndexOf('}');
      if (a >= 0 && b > a) parsed = tryParse(text.slice(a, b + 1));
    }
    let exitCode = r?.exit_code ?? null;
    let reply = parsed;
    for (let i = 0; i < 3 && reply && typeof reply === 'object' && typeof reply.committed !== 'boolean'; i++) {
      if (!exitCode && typeof reply.exit_code === 'number') exitCode = reply.exit_code;
      const inner = reply.result ?? reply.reply;
      reply = typeof inner === 'string' ? tryParse(inner) : inner;
    }
    if (reply && typeof reply === 'object' && typeof reply.committed === 'boolean') {
      if (!exitCode && typeof reply.exit_code === 'number') exitCode = reply.exit_code;
      if (reply.committed && (exitCode === null || exitCode === 0)) return reply;
      return { ...reply, exit_code: exitCode, reply: reply.reply ?? r?.reply ?? null };
    }
    return { committed: false, exit_code: exitCode, reply: r?.reply ?? null };
  } catch (e) {
    return { committed: false, exit_code: null, reply: null, threw: String(e?.message ?? e) };
  }
};"""
    ]


BELT_PRE_PHASE = "pre-planning-research"
BELT_END_PHASE = "end-of-run-research"
PRE_RUN, PRE_GATE_ONLY = "run", "gate"


@dataclass(frozen=True)
class ResearchBelts:
    """The resolved research-belt providers of a run and the facts the two legs need.

    `pre_mode` is `PRE_RUN` (spawn the agents, then gate) or `PRE_GATE_ONLY` (a later split part rebuilds
    the basis and found-material blocks from the run dir); `run_end` says whether this script runs the
    end-of-run leg. `sizing_rel` is repo-relative and `repo_root` POSIX. `mandatory` marks a UE-repo run
    at M or above that owes both belts even with no provider; `tshirt` is the size the gate op judges it by.
    """

    pre: tuple[dict, ...] = ()
    end: tuple[dict, ...] = ()
    issues: tuple[str, ...] = ()
    repo_root: str = ""
    sizing_rel: str = ""
    ask_text: str = ""
    research: bool = True
    pre_mode: str = PRE_RUN
    run_end: bool = True
    mandatory: bool = False
    tshirt: str = ""

    @property
    def active(self) -> bool:
        return bool(self.pre or self.end)

    @property
    def tshirt_js(self) -> str:
        return _js_string_literal(self.tshirt) if self.tshirt else "null"


def resolve_research_belts(
    repo_root: str,
    *,
    sizing_rel: str = "",
    tshirt: str | None = None,
    ask_text: str = "",
    writes: Sequence[str] = (),
    research: bool = True,
    roots: Sequence | None = None,
    defs: object = None,
    code_lookup: CodeLookup | None = None,
) -> ResearchBelts | None:
    """Every installed declaration of both slots that matches `writes` and the sizing's size, or None when none does.

    A research run has no writes of its own: `writes` is the sizing's cited paths and the run's output
    paths. A provider runs when it is `any_size`, declares `research_items_any_size`, or `tshirt` is at
    or above its `min_sizing`; with no `tshirt` the size is unknown and only the first two pass. A
    provider whose agent is missing is kept so the leg halts on it. In a UE repo at M or above (or at an
    unknown size) the result is active with no provider at all, so the legs call the gate and it halts.
    An engine-corpus-only `code_lookup` owes no belt: the result is None.
    """
    if _engine_only(code_lookup):
        return None
    owed = _ue_mandatory.mandatory_slots(repo_root, tshirt)

    owed_here = owed if research else _ue_mandatory.mandatory_slots(repo_root, tshirt, list(writes))

    def pick(slot: str) -> tuple[list[dict], list[str]]:
        if slot in owed_here:
            got = _belts.resolve(slot, repo_root, writes=[], roots=roots, defs=defs)
        else:
            got = _belts.resolve(slot, repo_root, writes=list(writes), roots=roots, defs=defs)
        if research and slot not in owed_here and _belts.declared_ue(repo_root) is True:
            wide = _belts.resolve(slot, repo_root, writes=[], roots=roots, defs=defs)
            by_plugin = {p["plugin"]: p for p in [*got["providers"], *wide["providers"]]}
            got = {
                "providers": [by_plugin[k] for k in sorted(by_plugin)],
                "issues": list(dict.fromkeys([*got["issues"], *wide["issues"]])),
            }
        kept = [
            p for p in got["providers"]
            if p.get("research_items_any_size") or ((bool(tshirt) or slot in owed or p.get("any_size")) and _belts.size_allows(p, tshirt, owed=slot in owed))
        ]
        return kept, got["issues"]

    pre, pre_issues = pick(_belts.SLOT_PRE_PLANNING)
    end, end_issues = pick(_belts.SLOT_END_OF_RUN)
    mandatory = bool(owed)
    if not (pre or end):
        return None
    return ResearchBelts(
        pre=tuple(pre), end=tuple(end), issues=tuple(dict.fromkeys([*pre_issues, *end_issues])),
        repo_root=str(repo_root).replace("\\", "/"), sizing_rel=sizing_rel, ask_text=ask_text, research=research,
        mandatory=mandatory, tshirt=str(tshirt or "").strip(),
    )


def _belt_halt_return(scoped: bool) -> str:
    return "return { ..._halted, results: [], " + ("segment_halts: [], " if scoped else "") + "research_belt: _beltReport };"


def _belt_head(belts: ResearchBelts, run_id: str, changed: Sequence[str], scoped: bool) -> list[str]:
    """Shared state, then the pre-planning leg and its halt return; `[]` for an inactive `belts`."""
    prelude = _belt_legs.prelude_js(belts.pre, belts.end, issues=belts.issues)
    if not prelude:
        return []
    out = [
        "let _halted = null;",
        f"const _runId = {_js_string_literal(run_id)};",
        f"const _sizingRel = {_js_string_literal(belts.sizing_rel)};",
        f"const REPO_ROOT = {_js_string_literal(belts.repo_root)};",
        # Changed paths are repo-relative identity; scratch dirs arrive absolute.
        f"const _changedPaths = {json.dumps([p.removeprefix(belts.repo_root.rstrip('/') + '/') for p in changed])};",
        *prelude,
    ]
    pre = _belt_legs.pre_planning_leg_js(
        belts.pre, repo_root=belts.repo_root, ask_text=belts.ask_text, phase=BELT_PRE_PHASE,
        spawn=belts.pre_mode == PRE_RUN,
    )
    if pre:
        out += [*pre, f"if (_halted) {_belt_halt_return(scoped)}", ""]
    return out


def _belt_end(belts: ResearchBelts, scoped: bool, leg_count: int) -> list[str]:
    """The end-of-run leg and its halt return, placed before the close; `[]` when this script runs none."""
    if not (belts.end and belts.run_end):
        return []
    leg = _belt_legs.end_of_run_leg_js(
        belts.end, repo_root=belts.repo_root, ask_text=belts.ask_text, phase=BELT_END_PHASE,
    )
    if scoped:
        leg = [f"if (new Set(segment_halts.map((h) => h.leg)).size < {leg_count}) {{", *[f"  {l}" for l in leg], "}"]
    ret = "return { ..._halted, results, " + ("segment_halts, " if scoped else "") + "research_belt: _beltReport };"
    return [*leg, f"if (_halted) {ret}", ""]


def compose_chain_script(
    segments: Sequence[Segment],
    *,
    run_id: str,
    agent_type_host: str | None,
    next_action: Mapping | None = None,
    legs: Mapping[str, str] | None = None,
    nest_scratch: bool = True,
    fanout_group: str = "auto",
    stage_families: StageFamilies | None = None,
    repo_root: str | None = None,
    rag_root: str | None = None,
    agent_types: AgentTypes | None = None,
    belts: ResearchBelts | None = None,
    rerun_labels: tuple[str, ...] | None = None,
    rerun_nested: frozenset[str] | None = None,
    code_lookup: CodeLookup | None = None,
) -> str:
    """One Workflow script running `segments` in order; each segment keeps its own stores in its own block, and every segment after the first, and every keyed segment, writes under `{{scratch_dir}}/<segment name>/`.

    Scoped means more than one segment or `legs` given: a halt then ends only its leg (the segment
    plus later segments sharing the leg name `legs` maps, default the segment's own name), recorded
    in `segment_halts`. A scoped run returns `{results, segment_halts}`, plus `next_action` while any
    leg did not halt; with halts its `params.halted_segments` names every segment of every halted
    leg. A one-segment script without `legs` returns at the halt, byte-identical to the plain script.
    `nest_scratch=False` takes each segment's `scratch_dir` as final (split parts). `repo_root` (POSIX)
    anchors the run's revisions and finished-marker paths, which are repo-relative by contract.
    `rag_root` names the repo example-retrieval-repo may serve: when it does, every worker prompt carries the
    example-retrieval-repo-first line. A caller that omits it spawns workers without the line.
    `agent_types` is what the emitting session can spawn; omitted, a lean stage type stays as named for the emission-time rewrite.
    `belts` carries the resolved research-belt providers: the pre-planning leg runs before the first stage
    and its blocks ride every stage prompt, the end-of-run leg runs before the close, and a halt returns
    its typed cause without closing. Omitted or provider-less, the script is unchanged.
    `rerun_labels` (None = every agent runs) spawns only the listed fan-out agents; in a chain a label
    names its segment as `<segment>/<label>` and a bare label is the root segment's. `rerun_nested` names the
    segments that sit under their own `<scratch>/<name>/` dir when the caller split the chain (default: by chain position).
    An engine-corpus-only `code_lookup` replaces the example-retrieval-repo line and drops the prefetch and both belt legs.
    """
    if not segments:
        raise PipelineEmitRefused(["a chain needs at least one segment"])
    _check_fanout_group(fanout_group)
    engine_only = _engine_only(code_lookup)
    belts = belts if belts is not None and belts.active and not engine_only else None
    prefetch = not engine_only and _rag_prefetch.prefetch_applies(rag_root)
    chained = len(segments) > 1
    scoped = chained or legs is not None
    leg_of = [(legs or {}).get(segment_name(m, i), segment_name(m, i)) for m, i, _ in segments]
    splice = " + ".join(
        ([_RAG_SPLICE] if prefetch else []) + ([_belt_legs.BASIS_SPLICE, _belt_legs.FOUND_SPLICE] if belts and belts.pre else [])
    )
    errors: list[str] = []
    parts = []
    tally: list = []
    nested_names = rerun_nested if rerun_nested is not None else frozenset(
        segment_name(m, i) for index, (m, i, _) in enumerate(segments)
        if nest_scratch and ((chained and index > 0) or i.segment_key)
    )
    for index, (manifest, inputs, schedule) in enumerate(segments):
        manifest, inputs = _narrow_segment(manifest, inputs, agent_types)
        if nest_scratch and ((chained and index > 0) or inputs.segment_key):
            inputs = replace(inputs, scratch_dir=f"{inputs.scratch_dir.rstrip('/')}/{segment_name(manifest, inputs)}")
        label = (f"segment{index + 1}", leg_of[index]) if scoped else None
        segment_rerun = (
            _segment_rerun_labels(rerun_labels, segment_name(manifest, inputs), nested_names)
            if rerun_labels is not None and scoped else rerun_labels
        )
        data, body, act = _segment(
            manifest, inputs, schedule, agent_type_host, errors, chained=scoped,
            segment=label, skip_guard=scoped and leg_of[index] in leg_of[:index],
            fanout_group=fanout_group, tally=tally, final=index == len(segments) - 1,
            stage_families=stage_families, rag_block=splice or False, rerun_labels=segment_rerun,
            run_label=run_name(manifest.pipeline, run_id),
        )
        if scoped and segment_rerun is not None:
            data = [f"const RERUN_LABELS = {json.dumps(list(segment_rerun))};", *data]
        parts.append((manifest, inputs, (data, body, act)))
    if errors:
        raise PipelineEmitRefused(sorted(set(errors)))

    manifest, inputs, _ = parts[0]
    name = run_name(manifest.pipeline, run_id)
    active = [stage for _, _, (_, _, act) in parts for stage in act]
    if rerun_labels is not None:
        _check_rerun_labels(rerun_labels, {
            (segment_name(m, i) if segment_name(m, i) in nested_names else ""): _fan_out_counts([(m, i, act)])
            for m, i, act in parts
        }, nested_names)
    belt_pre_runs = belts is not None and bool(belts.pre)
    belt_end_runs = belts is not None and bool(belts.end) and belts.run_end
    titles = (
        ([BELT_PRE_PHASE] if belt_pre_runs else [])
        + ([RAG_PREFETCH_PHASE] if prefetch else [])
        + [stage_phase(s) for s in active]
        + ([BELT_END_PHASE] if belt_end_runs else [])
    )
    phases = ", ".join(_js_string_literal(title) for title in dict.fromkeys(titles))
    description = manifest.description or f"Pipeline {manifest.pipeline} over {len(inputs.subjects)} subject(s), run sequentially"
    cost = FanoutCost(
        units=sum(t[0] for t in tally),
        agents=sum(t[1] for t in tally),
        basis="lower-bound" if any(t[2] for t in tally) else "exact",
        groups=tuple(g for t in tally for g in t[3]),
    )
    meta = "\n".join([
        "export const meta = {",
        f"  name: {_js_string_literal(name)},",
        f"  description: {_js_string_literal(description)},",
        f"  phases: [{phases}],",
        "};",
    ])
    out = [
        with_fanout(meta, cost),
        "",
        f"const ITEM_MARK = {json.dumps(ITEM_MARK)};",
        _RELAY_DECL,
        _revisions_decl(name, repo_root, rag_root, inputs.scratch_dir, code_lookup),
        _finish_decl(name, repo_root, inputs.scratch_dir),
    ]
    if any(stage.fire_check for stage in active):
        out.append(_FIRE_BACKEND_DECL)
    if rerun_labels is not None and not scoped:
        out.append(f"const RERUN_LABELS = {json.dumps(list(rerun_labels))};")
    if belts is not None:
        out += _belt_head(belts, run_id, [i.scratch_dir for _, i, _ in parts], scoped)
    if prefetch:
        out += _rag_prefetch_lines(name, manifest, inputs, agent_type_host, repo_root)
    if not scoped:
        out += parts[0][2][0]
    fanned = [(m, s) for m, _, (_, _, act) in parts for s in act if s.fan_out.kind == FAN_OUT_OVER]
    if any(s.max_concurrent is None for _, s in fanned):
        out += ["", _FAN_OUT]
    if any(s.max_concurrent is not None for _, s in fanned):
        out += ["", _IN_CHUNKS]
    if any(s.fan_out.emit_time or _uses_item(s, m) for m, s in fanned):
        out += ["", _WITH_ITEM]
    if any(_runtime_grouped(s, m, fanout_group) for m, s in fanned):
        out += ["", RUNTIME_GROUP_JS.rstrip("\n")]
    out += ["", _PRODUCED, "", _FAN_TRAILER, ""]
    if stage_families:
        out += [_family_stage_js(stage_families), ""]
    if scoped:
        out += ["const results = [];", "const segment_halts = [];", ""]
        for index, (_, _, (data, body, _)) in enumerate(parts):
            out += [f"segment{index + 1}: {{"] + data + body + ["}", ""]
    else:
        out += parts[0][2][1]
    closes = next_action is not None and next_action.get("op") == RESEARCH_CLOSE_OP
    belt_tail = ", research_belt: _beltReport" if belts is not None else ""
    if belts is not None:
        out += _belt_end(belts, scoped, len(set(leg_of)))
    if not scoped:
        if next_action is None:
            out += [f"return {{ results{belt_tail} }};" if belts is not None else "return results;", ""]
        elif closes:
            out += [
                f"const NEXT_ACTION = {json.dumps(dict(next_action), sort_keys=True)};",
                *_close_in_run_js(_close_agent_options(agent_type_host)),
                "const closed = await closeInRun(NEXT_ACTION);",
                *_CLOSE_RETURN_HALT_JS,
                "return { results, closed, ...(closed?.committed === true ? {} : { next_action: NEXT_ACTION }), ...closeHalt, ...ragHalt" + belt_tail + " };",
                "",
            ]
        else:
            out += [f"return {{ results, next_action: {json.dumps(dict(next_action), sort_keys=True)}{belt_tail} }};", ""]
    elif next_action is None:
        out += [f"return {{ results, segment_halts{belt_tail} }};", ""]
    else:
        pairs = json.dumps([[segment_name(m, i), leg] for (m, i, _), leg in zip(segments, leg_of)])
        out += [
            f"const NEXT_ACTION = {json.dumps(dict(next_action), sort_keys=True)};",
            f"const SEGMENT_LEGS = {pairs};",
            "const haltedLegs = new Set(segment_halts.map((h) => h.leg));",
            "const delivered = SEGMENT_LEGS.some(([, leg]) => !haltedLegs.has(leg));",
            "const haltedSegments = SEGMENT_LEGS.filter(([, leg]) => haltedLegs.has(leg)).map(([name]) => name);",
        ]
        if closes:
            out += [
                "const effective = haltedLegs.size === 0 ? NEXT_ACTION : "
                "{ ...NEXT_ACTION, params: { ...NEXT_ACTION.params, halted_segments: [...new Set(haltedSegments)] } };",
                *_close_in_run_js(_close_agent_options(agent_type_host)),
                "const closed = delivered ? await closeInRun(effective) : null;",
                *_CLOSE_RETURN_HALT_JS,
                "return {",
                "  results,",
                "  segment_halts,",
                "  closed,",
                "  ...(delivered && closed?.committed !== true ? { next_action: effective } : {}),",
                "  ...closeHalt,",
                "  ...ragHalt,",
                *(["  research_belt: _beltReport,"] if belts is not None else []),
                "};",
                "",
            ]
        else:
            out += [
                "return {",
                "  results,",
                "  segment_halts,",
                "  ...(delivered ? { next_action: haltedLegs.size === 0 ? NEXT_ACTION : "
                "{ ...NEXT_ACTION, params: { ...NEXT_ACTION.params, halted_segments: [...new Set(haltedSegments)] } } } : {}),",
                *(["  research_belt: _beltReport,"] if belts is not None else []),
                "};",
                "",
            ]
    text = "\n".join(out)
    size = len(text.encode("utf-8"))
    if size > WORKFLOW_SCRIPT_CAP_BYTES:
        sizes = {
            segment_name(m, i): len("\n".join(data + body).encode("utf-8")) for m, i, (data, body, _) in parts
        }
        largest = max(sizes, key=sizes.__getitem__)
        raise _ScriptCapRefused([
            f"the script is {size} bytes, over the Workflow cap of {WORKFLOW_SCRIPT_CAP_BYTES}; "
            f"largest segment: {largest} ({sizes[largest]} bytes)"
        ])
    return text


def scouts_at_depth(segments: Sequence[Segment], depth: str) -> list[Segment]:
    """`segments` with the scouts pipeline's question fan-out stage raised from Haiku to Sonnet when `depth` is not `standard`.

    Only a stage fanning out over `inputs.questions` that the manifest pins to haiku changes; probe
    and grounding stages keep their own model. Callers pair this with `fanout_group="split"`: a
    deeper scout owns one question, never a group of them.
    """
    if depth == "standard":
        return list(segments)
    out: list[Segment] = []
    for manifest, inputs, schedule in segments:
        if manifest.pipeline == "scouts":
            stages = tuple(
                replace(s, model="sonnet")
                if s.model == "haiku" and s.fan_out.inputs == "questions" else s
                for s in manifest.stages
            )
            manifest = replace(manifest, stages=stages)
        out.append((manifest, inputs, schedule))
    return out


def _check_fanout_group(fanout_group: str) -> None:
    if fanout_group not in FANOUT_GROUP_MODES:
        raise PipelineEmitRefused([f"fanout_group must be one of {list(FANOUT_GROUP_MODES)}, got {fanout_group!r}"])


class _ScriptCapRefused(PipelineEmitRefused):
    """The composed script exceeds the Workflow cap; the only refusal a per-pipeline split can cure."""


@dataclass(frozen=True)
class ChainPart:
    """One Workflow script of a research emit and the segment names it runs, in chain order (the pipeline name for an unkeyed segment)."""

    pipelines: tuple[str, ...]
    script: str


def compose_chain_parts(
    segments: Sequence[Segment],
    *,
    run_id: str,
    agent_type_host: str | None,
    next_action: Mapping | None = None,
    legs: Mapping[str, str] | None = None,
    fanout_group: str = "auto",
    stage_families: StageFamilies | None = None,
    repo_root: str | None = None,
    rag_root: str | None = None,
    agent_types: AgentTypes | None = None,
    belts: ResearchBelts | None = None,
    rerun_labels: tuple[str, ...] | None = None,
    code_lookup: CodeLookup | None = None,
) -> tuple[ChainPart, ...]:
    """The chain as one script when it fits the cap, else one script per leg, ordered by each leg's first segment.

    A split segment after the first keeps the `<scratch>/<pipeline>` layout the chained script uses,
    set by its index in the full chain; every split part is scoped, so a halt ends only its leg and
    a part returns `segment_halts`. Only the last part carries `next_action`. A part still over the
    cap raises PipelineEmitRefused. With `belts`, the first split part runs the pre-planning leg, later
    parts call the gate alone to rebuild the blocks, and the last part runs the end-of-run leg.
    `rerun_labels` spawns only the listed fan-out agents (`<segment>/<label>`; a bare label is the root segment's).
    """
    _check_fanout_group(fanout_group)
    try:
        script = compose_chain_script(
            segments, run_id=run_id, agent_type_host=agent_type_host, next_action=next_action, legs=legs,
            fanout_group=fanout_group, stage_families=stage_families, repo_root=repo_root,
            rag_root=rag_root, agent_types=agent_types, belts=belts, rerun_labels=rerun_labels,
            code_lookup=code_lookup,
        )
    except _ScriptCapRefused:
        if len(segments) < 2:
            raise
    else:
        # invariant: `dispatch.emit` refuses on delivered bytes, so the split decision measures those, not the composed text.
        if len(segments) < 2 or len(deliver_script(script).encode("utf-8")) <= WORKFLOW_SCRIPT_CAP_BYTES:
            return (ChainPart(tuple(segment_name(m, i) for m, i, _ in segments), script),)
    nested = [
        (manifest, replace(inputs, scratch_dir=f"{inputs.scratch_dir.rstrip('/')}/{segment_name(manifest, inputs)}")
         if index > 0 or inputs.segment_key else inputs, schedule)
        for index, (manifest, inputs, schedule) in enumerate(segments)
    ]
    by_leg: dict[str, list[Segment]] = {}
    for segment in nested:
        name = segment_name(segment[0], segment[1])
        by_leg.setdefault((legs or {}).get(name, name), []).append(segment)
    groups = list(by_leg.values())
    split_nested = frozenset(
        segment_name(m, i) for index, (m, i, _) in enumerate(segments) if index > 0 or i.segment_key
    )

    def part_belts(index: int) -> ResearchBelts | None:
        if belts is None:
            return None
        return replace(
            belts, pre_mode=PRE_RUN if index == 0 else PRE_GATE_ONLY, run_end=index == len(groups) - 1
        )

    return tuple(
        ChainPart(tuple(segment_name(m, i) for m, i, _ in group), compose_chain_script(
            group, run_id=run_id, agent_type_host=agent_type_host,
            next_action=next_action if index == len(groups) - 1 else None,
            legs=legs or {}, nest_scratch=False, fanout_group=fanout_group, stage_families=stage_families,
            repo_root=repo_root, rag_root=rag_root, agent_types=agent_types, belts=part_belts(index),
            rerun_labels=rerun_labels, rerun_nested=split_nested, code_lookup=code_lookup,
        ))
        for index, group in enumerate(groups)
    )


def compose_pipeline_script(
    manifest: Manifest,
    inputs: PipelineInputs,
    schedule: Schedule,
    *,
    run_id: str,
    agent_type_host: str | None,
    fanout_group: str = "auto",
    stage_families: StageFamilies | None = None,
    repo_root: str | None = None,
    rag_root: str | None = None,
    agent_types: AgentTypes | None = None,
    belts: ResearchBelts | None = None,
    rerun_labels: tuple[str, ...] | None = None,
    code_lookup: CodeLookup | None = None,
) -> str:
    """The Workflow script text for `manifest` run over `inputs` on `schedule`; deterministic for fixed arguments.

    `rerun_labels` (None = every agent runs, script unchanged): only the fan-out agents carrying a listed label
    are spawned, even when their output exists; every other fan-out agent resolves to null and its kept output stands.
    """
    return compose_chain_script(
        [(manifest, inputs, schedule)], run_id=run_id, agent_type_host=agent_type_host,
        fanout_group=fanout_group, stage_families=stage_families, repo_root=repo_root, rag_root=rag_root,
        agent_types=agent_types, belts=belts, rerun_labels=rerun_labels, code_lookup=code_lookup,
    )
