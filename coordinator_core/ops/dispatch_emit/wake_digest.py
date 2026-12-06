"""
coordinator_core.ops.dispatch_emit.wake_digest — the wake-digest contract.

Purpose: the single loader/generator for `coordinator_core/contract/wake-digest.schema.json`
(§ Design D1, docs/plans/2026-09-27-emitter-dag-terminal-commit-wake-digest.md). Everything
that reads or emits the schema goes through this module — no caller re-parses the JSON file
or hand-writes a `$defs` literal.

Pure module: `load_schema` does exactly one file read (cached); `completion_return_js` and
`stage_schema_literal` do no I/O of their own; `validate_digest` lazily imports `jsonschema`
so importing this module never pulls in a validator dependency for callers that only need
the JS generator (the emitted Workflow script itself never imports Python).

completion_return_js's field table is declarative and covers exactly the schema's required
properties, recursively (AC13) — `_required_paths` walks the schema itself so the table can
never silently drift from the contract it renders. Every string-typed leaf is wrapped in
`_cap(expr, n)` with `n` read from that leaf's own `maxLength`, so a cap here can never
diverge from the schema's cap.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.ops.dispatch_emit.gate_owed import GATE_OWED_VAR

#: JS const the integration phase binds: true when its min_tshirt gate kept the stage from running.
INTEGRATION_NOT_RUN_VAR = "_integrationNotRun"

_SCHEMA_PATH = Path(__file__).resolve().parent.parent.parent / "contract" / "wake-digest.schema.json"

# The script-level arrays and flag C12 declares; completion_return_js references only
# these (plus stage-result bindings and emitter literals) — never an executor's own reply.
#: Emitted only by a script composed with an operator hold: `{row id: reason}`.
HELD_VAR = "_heldRows"
#: {row id: halt reason} for rows their plan's halt kept from starting.
PLAN_HELD_VAR = "_planHeld"
#: {chunk id: one-line reason} the row helper records for each non-done row.
CHUNK_REASON_VAR = "_chunkReason"

#: Emitted only by a script composed with a seam leg: `[{wave, class, plans, path}]`, one per blocking finding; `failed` replaces `class` for a leg that returned no verdict.
SEAM_DRIFT_VAR = "_seamDrift"
#: {'wave N commit': 'wave N: <verbatim refusal>'} for a wave commit that did not land; the wave's dependents are held, no seam verdict exists.
COMMIT_REFUSED_VAR = "_commitRefused"

RUNTIME_VARS = (
    "_incompleteChunks",
    "_unansweredBriefs",
    "_stoppedBy",
    "_notStarted",
    "_halted",
    "_verifications",
    "_blockedChunks",
    "_falsifierBroken",
    "_routedOut",
    "_reviews",
    "_runBase",
    GATE_OWED_VAR,
)

# An observation that says the criterion is not met, or that what matched was the
# baseline (pre-change) state. A JS regex literal, rendered into the emitted script.
_CRITERION_CONTRADICTION_RE_JS = (
    r"/\bnot (?:yet )?met\b|\bbaseline (?:still )?match(?:es|ed)\b|\bmatch(?:es|ed)? (?:the )?baseline\b/i"
)

#: Every script that renders `next_action_parts` or `completion_return_js` must emit this.
CAP_HELPER_JS = (
    "function _cap(s, n) { "
    "if (s === null || s === undefined) return null; "
    "s = String(s); "
    "return s.length > n ? s.slice(0, n) : s; "
    "}"
)

#: trap: splice `STRUCTURED_REPLY_FAILURE_HELPER_JS` beside `RECOVERED_COMMIT_HELPER_JS`, never inside it; the
#: composer drops that helper from a script that never recovers a reply, and `_testRelayRecord` still calls this one.
STRUCTURED_REPLY_FAILURE_RE_JS = r"/StructuredReplyInvalid|structured reply|schema|JSON|Expecting|Unexpected token|column \d+/i"
#: `_rpcRefusal(e)`: the JSON-RPC error envelope (`jsonrpc` plus an `error` object) a thrown reply carries, as
#: `{ code, message, remedy }` (`remedy` from `error.data` remedy/reconcile/next_action text, else null), or null.
#: An envelope is an engine refusal, never a malformed reviewer reply, so `_isStructuredReplyFailure` is false for it.
JSONRPC_REFUSAL_HELPER_JS = (
    "  function _rpcRefusal(e) {\n"
    "    for (const v of [e, e?.message, e?.raw, e?.rawReply, e?.reply, e?.text, e?.output]) {\n"
    "      let o = null;\n"
    "      if (v && typeof v === 'object') o = v;\n"
    "      else if (typeof v === 'string') {\n"
    "        const k = v.indexOf('\"jsonrpc\"'); const a = k < 0 ? -1 : v.lastIndexOf('{', k); const z = v.lastIndexOf('}');\n"
    "        if (a >= 0 && z > a) { try { o = JSON.parse(v.slice(a, z + 1)); } catch (x) {} }\n"
    "      }\n"
    "      if (!o || o.jsonrpc == null || !o.error || typeof o.error !== 'object') continue;\n"
    "      const d = o.error.data;\n"
    "      const r = (d && typeof d === 'object') ? (d.remedy ?? d.reconcile ?? d.next_action ?? null) : (typeof d === 'string' ? d : null);\n"
    "      return { code: o.error.code ?? null, message: String(o.error.message ?? ''), "
    "remedy: r == null ? null : (typeof r === 'string' ? r : JSON.stringify(r)) };\n"
    "    }\n"
    "    return null;\n"
    "  }\n"
)
STRUCTURED_REPLY_FAILURE_HELPER_JS = JSONRPC_REFUSAL_HELPER_JS + (
    "  function _isStructuredReplyFailure(e) {\n"
    "    if (_rpcRefusal(e)) return false;\n"
    "    const msg = String(e?.name ? e.name + ': ' : '') + String(e?.message ?? e ?? '');\n"
    f"    return !_USAGE_LIMIT_RE.test(msg) && {STRUCTURED_REPLY_FAILURE_RE_JS}.test(msg);\n"
    "  }\n"
)

#: `_recordedCommit(e)`: the commit a schema-invalid reply's raw text already records (`committed`
#: true plus a hex `sha`), or null. `_recoverStructuredReply(e, redo)`: that commit, else one re-ask
#: through `redo` (a non-function `redo` re-asks nothing) when `e` is a reply-parse failure (a
#: usage-limit text is not), else `e` rethrown; a second failure keeps its own recorded commit or
#: rethrows. A recovered commit carries `recovered: true`.
RECOVERED_COMMIT_HELPER_JS = (
    "  function _replyRawText(e) {\n"
    "    const p = [];\n"
    "    for (const v of [e?.message, e?.raw, e?.rawReply, e?.reply, e?.text, e?.output, e]) {\n"
    "      if (v == null) continue;\n"
    "      try { p.push(typeof v === 'string' ? v : JSON.stringify(v)); } catch (x) {}\n"
    "    }\n"
    "    return p.join('\\n');\n"
    "  }\n"
    "  function _recordedCommit(e) {\n"
    "    const t = _replyRawText(e);\n"
    "    if (!/\\b[\"']?committed[\"']?\\s*[:=]\\s*true\\b/.test(t)) return null;\n"
    "    const m = /[\"']?sha[\"']?\\s*[:=]\\s*[\"']?([0-9a-f]{7,40})\\b/i.exec(t);\n"
    "    return m ? { committed: true, sha: m[1], recovered: true, already_landed: null, error: null, refused: null } : null;\n"
    "  }\n"
    "  async function _recoverStructuredReply(e, redo) {\n"
    "    const rc = _recordedCommit(e);\n"
    "    if (rc) return rc;\n"
    "    if (!_isStructuredReplyFailure(e)) throw e;\n"
    "    if (typeof redo !== 'function') throw e;\n"
    "    try { return await redo(); } catch (e2) { const rc2 = _recordedCommit(e2); if (rc2) return rc2; throw e2; }\n"
    "  }"
)


#: One pasteable line: `--from-task-output '<path>'` hands the CLI the run's own task-output file,
#: whose `next_action.params` it reads. No `<`, `>` or `&` appears (a heredoc's `<<` and JSON free
#: text arrive HTML-escaped on a reader's surface). The path is `p.task_output_path` when the params
#: carry one; the script cannot see its own output file, so otherwise the bare token
#: `TASK_OUTPUT_PATH` stands for the wake notification's output path. Python port:
#: `sibling_split._cli`; keep them identical.
#: A Windows path stays literal inside the single quotes, so no escape such as `\u005c` is needed. The in-run commit stage does not use this helper: it runs `--params-file <path>`.
TERMINAL_COMMIT_CLI_HELPER_JS = (
    "function _terminalCommitCli(p) { "
    "if (!p) return null; "
    "const t = (typeof p.task_output_path === 'string' && p.task_output_path "
    + r"""&& !/[<>&'\r\n]/.test(p.task_output_path)) ? "'" + p.task_output_path + "'" : 'TASK_OUTPUT_PATH'; """
    "return 'coordinator-invoke dispatch.terminal_commit --from-task-output ' + t; "
    "}"
)

#: The digest property that reads `next_action.params` back as a command line; a getter so
#: the params expression is emitted once.
TERMINAL_COMMIT_CLI_PROPERTY_JS = (
    "get terminal_commit_cli() { return _terminalCommitCli(this.next_action.params); },"
)


@functools.cache
def load_schema() -> dict:
    """The wake-digest schema, read from disk exactly once per process."""
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def stage_schema_literal(name: str) -> str:
    """One of the schema's own `$defs` entries, rendered as a JS object literal.

    Used as an `agent()` call's `schema:` value so the test-runner and falsifier stages
    are pinned to exactly the shapes this contract defines — never a hand-restated copy.
    """
    schema = load_schema()
    defs = schema.get("$defs", {})
    if name not in defs:
        raise KeyError(f"wake-digest schema has no $defs entry {name!r}")
    return json.dumps(defs[name], sort_keys=True)


def _resolve_ref(root: dict, node: dict) -> dict:
    ref = node.get("$ref")
    if not ref:
        return node
    if not ref.startswith("#/"):
        raise ValueError(f"wake-digest schema carries an unsupported $ref {ref!r}")
    target = root
    for part in ref[2:].split("/"):
        target = target[part]
    return target


def _object_candidates(root: dict, node: dict) -> list:
    """The object-shaped schema(s) a (possibly nullable / $ref'd) node resolves to."""
    node = _resolve_ref(root, node)
    if "anyOf" in node:
        out = []
        for cand in node["anyOf"]:
            cand = _resolve_ref(root, cand)
            if cand.get("type") == "null":
                continue
            out.extend(_object_candidates(root, cand))
        return out
    if "properties" in node:
        return [node]
    return []


def _required_paths_for_node(root: dict, node: dict, prefix: str) -> list:
    node = _resolve_ref(root, node)
    if node.get("type") == "array":
        items = node.get("items", {})
        return _required_paths_for_node(root, items, f"{prefix}[]")
    paths: list = []
    for obj in _object_candidates(root, node):
        for name in obj.get("required", []):
            full = f"{prefix}.{name}"
            paths.append(full)
            paths.extend(_required_paths_for_node(root, obj["properties"][name], full))
    return paths


def _required_paths(schema: dict) -> list:
    """Every required property path in the schema, recursively, dot-joined with
    `[]` marking an array's items. Declaration order, depth-first — matches the
    order `completion_return_js`'s field table is written in.
    """
    paths: list = []
    for name in schema.get("required", []):
        paths.append(name)
        paths.extend(_required_paths_for_node(schema, schema["properties"][name], name))
    return paths


def _maxlength(schema: dict, path: str) -> int:
    node = schema
    for part in path.split("."):
        arr = part.endswith("[]")
        key = part[:-2] if arr else part
        node = _resolve_ref(schema, node)
        candidates = node.get("anyOf")
        if candidates:
            node = next(
                (c for c in (_resolve_ref(schema, c) for c in candidates) if c.get("type") != "null"),
                candidates[0],
            )
        node = node["properties"][key]
        if arr:
            node = _resolve_ref(schema, node)["items"]
    node = _resolve_ref(schema, node)
    if "anyOf" in node:
        node = next(
            (c for c in (_resolve_ref(schema, c) for c in node["anyOf"]) if c.get("type") != "null"),
            node,
        )
    if "maxLength" not in node:
        raise ValueError(f"wake-digest schema leaf {path!r} carries no maxLength to cap against")
    return node["maxLength"]


def _js_lit(value) -> str:
    """A Python literal (str/int/bool/None/list-of-str) rendered as JS source."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_js_lit(v) for v in value) + "]"
    raise TypeError(f"no JS literal rendering for {value!r}")


#: JS predicate over `v`: a pass that skipped tests. A bare `pass` that still
#: lists skips is demoted, so the agent forgetting the enum value cannot hide them.
_SKIPS_PRED_JS = (
    "v && (v.status === 'pass-with-skips' || "
    "(v.status === 'pass' && (v.skipped ?? []).length > 0))"
)
_SKIP_CAP = 20


def _skips_list_js(owner: str, schema_cap: int = 300) -> str:
    """JS expression: `owner.skipped` as at most `_SKIP_CAP` `{test, reason}` pairs."""
    return (
        f"({owner}.skipped ?? []).slice(0, {_SKIP_CAP}).map(s => "
        f"({{ test: _cap((s && s.test) ?? '', {schema_cap}), reason: _cap((s && s.reason) ?? '', {schema_cap}) }}))"
    )


#: The stage's fail set is `caused` + `unverified` (DoE test-runner-baseline-attribution): a
#: failing run whose export-measured baseline puts every failure in `pre_existing` or `foreign`
#: (re-ran in an export of the run base or of the landing tree) passes.
#: A heuristic baseline never clears -- its ids are all `unverified` by contract.
#: A `caused`/`unverified` id the sandbox's `.baseline-reds.json` lists (`_isBaselineRed`, declared at
#: script scope by `baseline_reds.manifest_js`) counts as cleared whatever the baseline method; the
#: export-method requirement stays for the pre_existing/foreign buckets, and each such id must also be in
#: `baseline.evidence` (or the manifest) with a `baseline.base_log` named behind it (the Python mirror re-reads the log): an attributed id with no baseline-leg evidence blocks the clear.
#: No helper in scope: no clearing.
_BASELINE_CLEARS_JS = (
    "((t) => { const b = t && t.baseline; if (!(t.status === 'fail' && b)) return false; "
    "const isB = typeof _isBaselineRed === 'function' ? _isBaselineRed : () => false; "
    "const idOf = (e) => (e && typeof e === 'object') ? e.id : e; "
    "const open = [...(b.caused ?? []), ...(b.unverified ?? [])]; "
    "const rest = open.filter(e => !isB(idOf(e), null)).length; if (rest > 0) return false; "
    "const m = open.length; const exp = t.baseline_method === 'export'; "
    "const ev = new Set((Array.isArray(b.evidence) && typeof b.base_log === 'string' && b.base_log !== '' ? b.evidence : []).map(idOf)); "
    "const att = exp ? [...(b.pre_existing ?? []), ...(b.foreign ?? [])].map(idOf) : []; "
    "if (att.some(i => !(ev.has(i) || isB(i, null)))) return false; "
    "const cleared = m + att.length; "
    "return cleared > 0 && cleared >= (t.tests_failed ?? 0); })"
)


def _tests_status_expr(test_var: Optional[str], verification_var: str, test_absent_status: str) -> str:
    """JS expression for the run's tests status: any failed row verification wins; a
    pass that skipped tests (run-level or any row) is `pass-with-skips`, never `pass`."""
    base = f"({test_var} ? ({_BASELINE_CLEARS_JS}({test_var}) ? 'pass' : {test_var}.status) : {_js_lit(test_absent_status)})" if test_var is not None else _js_lit(test_absent_status)
    run_skips = f"({test_var} && ({test_var}.status === 'pass-with-skips' || ({test_var}.status === 'pass' && ({test_var}.skipped ?? []).length > 0)))" if test_var is not None else "false"
    return (
        f"({verification_var}.some(v => v && v.status === 'fail') ? 'fail' : "
        f"(({run_skips} || ({base} === 'pass' && {verification_var}.some(v => {_SKIPS_PRED_JS}))) "
        f"? 'pass-with-skips' : {base}))"
    )


def _criterion_status_expr(falsifier_var: Optional[str]) -> str:
    """JS expression for the criterion status. `met` is COMPUTED from the agent's required
    boolean `differs_from_baseline` (it stamps a plan implemented), never trusted from its
    self-reported `status`; a result without the boolean falls back to that status, demoted
    when its own observation contradicts it."""
    if falsifier_var is None:
        return "'not_run'"
    return (
        f"({falsifier_var} ? ({falsifier_var}.differs_from_baseline === true ? 'met' : "
        f"({falsifier_var}.differs_from_baseline === false ? 'not_met' : "
        f"(({falsifier_var}.status === 'met' && "
        + _CRITERION_CONTRADICTION_RE_JS
        + f".test({falsifier_var}.observation ?? '')) ? 'not_met' : {falsifier_var}.status))) : 'not_run')"
    )


def _unmet_met_on_final_tree_js(integration_var: str, falsifier_var: Optional[str], criterion_status_expr: str) -> str:
    """JS boolean: the closing criterion judge (run on the final tree) is `met` and names every
    integration `brief_conformance.unmet` row `met` in its `register_rows`. A test re-verify or
    a missing judge never satisfies it; an unmet entry that is not a string id keeps the hold."""
    if falsifier_var is None:
        return "false"
    unmet = f"{integration_var}.brief_conformance.unmet"
    return (
        f"({criterion_status_expr} === 'met' && Array.isArray({unmet}) && {unmet}.length > 0 "
        f"&& Array.isArray({falsifier_var}.register_rows) "
        f"&& {unmet}.every(u => typeof u === 'string' && "
        f"{falsifier_var}.register_rows.some(r => r && r.id === u && r.status === 'met')))"
    )


def _verified_conformance_js(integration_var: str, session_id: str, stem_expr: str) -> str:
    unmet = f"{integration_var}?.brief_conformance?.unmet"
    return (
        "let _finalReviewVerified = false; "
        f"if (typeof engineOp === 'function' && Array.isArray({unmet}) && {unmet}.length) {{ "
        "try { const _proof = await engineOp('dispatch.review_conformance', "
        f"{{ session_id: {_js_lit(session_id)}, record_stem: {stem_expr}, rows: {unmet} }}); "
        "_finalReviewVerified = _proof?.verified === true; } catch {} }\n"
    )


def _judge_fields_js(judge_var: str, schema: dict) -> tuple:
    """`(completion_summary, lesson_candidates)` JS expressions off the criterion judge's
    result. Carried only when `authored_by === 'terminal-judge'`; an absent field reads null,
    never a reject, since the judge may not return them yet."""
    gate = f"{judge_var}?.authored_by === 'terminal-judge'"
    summary = (
        f"({gate} ? _cap({judge_var}.completion_summary ?? null, "
        f"{_maxlength(schema, 'criterion.completion_summary')}) : null)"
    )
    caps = {
        f: _maxlength(schema, f"criterion.lesson_candidates[].{f}")
        for f in ("title", "body", "change_kind", "target_wiki")
    }
    max_items = schema["properties"]["criterion"]["properties"]["lesson_candidates"]["maxItems"]
    item = ", ".join(f"{f}: _cap(c?.{f} ?? null, {n})" for f, n in caps.items())
    lessons = (
        f"({gate} && Array.isArray({judge_var}.lesson_candidates) ? "
        f"{judge_var}.lesson_candidates.slice(0, {max_items}).map(c => ({{ {item} }})) : null)"
    )
    return summary, lessons


def incomplete_ids_js(predispatch: bool) -> str:
    """JS source for the de-duplicated id list terminal_commit receives as `incomplete_chunks`."""
    spread = ", ..." + RUNTIME_VARS[8] if predispatch else ""
    return "[...new Set([..." + RUNTIME_VARS[0] + ", ..." + RUNTIME_VARS[3] + spread + "])]"


def bad_incomplete_ids_js(predispatch: bool) -> str:
    """JS boolean source: true when any id headed for `incomplete_chunks` is not a non-empty string."""
    return "(" + incomplete_ids_js(predispatch) + ".some((x) => typeof x !== 'string' || !x))"


BAD_CHUNK_ID_REASON = "refusal: incomplete_chunks carries a non-string chunk id"


def next_action_parts(
    *,
    has_commit_request: bool,
    review_vars: Optional[dict],
    test_var: Optional[str],
    falsifier_var: Optional[str],
    verification_var: str,
    test_absent_status: str,
    script_path: Optional[str] = None,
    session_id: Optional[str] = None,
    anchor_plan_path: Optional[str] = None,
    predispatch: bool = False,
    held: bool = False,
    targeted_test_paths: Optional[Sequence[str]] = None,
) -> tuple:
    """`(kind, op, params)` JS source for a script's `next_action`; the one composer both the
    plan route's wake-digest and the ask script's return render, so the params are
    `dispatch.terminal_commit` verbatim on either."""
    def review_field(name: str, default: str = "null") -> str:
        if not review_vars:
            return default
        return review_vars.get(name, default)

    prep_var = review_field("prep")
    wave_var = review_field("wave")
    delivery_var = review_field("delivery")
    integration_var = review_field("integration")
    test_present = test_var is not None
    falsifier_present = falsifier_var is not None
    tests_status_expr = _tests_status_expr(test_var, verification_var, test_absent_status)
    criterion_status_expr = _criterion_status_expr(falsifier_var)
    judge_summary_js, judge_lessons_js = (
        _judge_fields_js(falsifier_var, load_schema()) if falsifier_present else ("null", "null")
    )

    # A run with no marker (verify-only rows write no product file) still owes its
    # PASS review a fresh `Inline-Review` anchor commit: `terminal_commit` lands one
    # from `plan_path` + `inline_review`. Any other no-marker verdict stays `none`.
    anchor_only = not has_commit_request and bool(anchor_plan_path) and bool(review_vars)
    anchor_cond = (
        f"({delivery_var} && {delivery_var}.verdict === 'PASS' && !({delivery_var}.product_files > 0))"
        if anchor_only
        else "false"
    )
    if anchor_only:
        next_action_kind = f"({anchor_cond} ? 'terminal_commit' : 'none')"
        next_action_op = f"({anchor_cond} ? 'dispatch.terminal_commit' : null)"
    else:
        next_action_kind = "'terminal_commit'" if has_commit_request else "'none'"
        next_action_op = "'dispatch.terminal_commit'" if has_commit_request else "null"
    if has_commit_request or anchor_only:
        # C11's integration stage result (`_reviewIntegration`) carries no
        # `integration_stem`/`slices` of its own post-review-integrator-
        # retirement -- only `fixes_applied`. `integration_stem` is derived
        # here from the integration sidecar path the result DOES carry
        # (`sidecar_path`, basename minus `.md` -- what `review_stamp._
        # resolve_terminal_commit`'s `applies <stem>` trailer match expects,
        # § `_find_sidecar_by_stem`); `slices` comes from the prep stage's
        # own `.slices.length` (the same value `review.slices` above uses),
        # never from the integration result. Example-retrieval-repo EM memo
        # 2026-09-28-example-retrieval-repo-em-terminal-commit-inline-review-trailer-none.
        #
        # Zero-integration-stage path (2026-09-28 PM order, step b' -- no
        # `_reviewIntegration` binding exists at all): `inline_review` points
        # at the mechanical bookkeeping record instead
        # (`review_mint.wave_bookkeeping.bookkeep_wave`'s one write), named by
        # a stem the emitter already knows at compose time
        # (`review_vars["bookkeeping_stem"]`, a JS string literal) -- no
        # runtime sidecar_path derivation needed since the record's location
        # is deterministic, not agent-chosen. `slices`/`fixes` are computed
        # here from the review-wave results directly (the same source the
        # bookkeeping step itself reads), since the record does not exist
        # yet at the point this script computes its own return value.
        # The run record `dispatch.terminal_commit` writes and `review_stamp.
        # mint` reads: every stage's schema-validated RETURN, never a field an
        # agent was trusted to copy into its own sidecar frontmatter.
        record_fields_expr = ""
        record_skips = (
            "(" + test_var + " ? " + _skips_list_js(test_var) + " : [])" if test_present else "[]"
        )
        if review_vars:
            test_num = lambda field: f"({test_var} ? {test_var}.{field} ?? null : null)" if test_present else "null"
            record_fields_expr = (
                ", plan_id: " + review_vars.get("plan_id_literal", "null")
                + ", wave_sidecar_paths: "
                + f"(Array.isArray({wave_var}) ? {wave_var}.map(r => r && r.sidecar_path).filter(Boolean) : [])"
                + ", wave_reviews: "
                + f"(Array.isArray({wave_var}) ? {wave_var}.filter(r => r && r.sidecar_path)"
                + ".map(r => ({ agent_type: r.agent_type ?? null, sidecar_path: r.sidecar_path, "
                + "verdict: r.verdict ?? null })) : [])"
                + ", prep: "
                + f"({prep_var} ? {{ run_base_sha: {prep_var}.run_base_sha ?? null, "
                + f"product_files: {prep_var}.product_files ?? null, "
                + f"foreign_claims: {prep_var}.foreign_claims ?? [], "
                + f"slice_files: (Array.isArray({prep_var}.slices) ? {prep_var}.slices : []).flatMap(s => (s && s.files) || []) }} : null)"
                + ", delivery: "
                + f"({delivery_var} ? {{ verdict: {delivery_var}.verdict ?? null, "
                + f"product_files: {delivery_var}.product_files ?? null, "
                + f"claims_unbacked: ({delivery_var}.claims_unbacked ?? []).length, "
                + f"unbacked: ({delivery_var}.claims_unbacked ?? []).map(c => ({{ claim: c && c.claim, anchor: c && c.anchor }})) }} : null)"
                + (
                    f", delivery_not_run: ({review_vars['delivery_not_run']} ?? null)"
                    if "delivery_not_run" in review_vars
                    else ""
                )
                + (
                    f", wave_not_run: (Array.isArray({review_vars['wave_not_run']}) ? {review_vars['wave_not_run']} : [])"
                    if "wave_not_run" in review_vars
                    else ""
                )
                + f", tests: {{ status: ({tests_status_expr} === 'pass-with-skips' ? 'pass' : {tests_status_expr}), "
                + "skipped: " + record_skips + f", run: {test_num('tests_run')}, "
                + f"failed: {test_num('tests_failed')}, sidecar: {test_num('sidecar_path')}"
                + (f", ...({test_var}?.overlay ? {{ overlay: {test_var}.overlay, test_leg: {test_var}.test_leg, "
                   f"failed: {test_var}.test_leg.failed }} : {{}})" if test_present else "") + " }"
                + ", criterion: "
                + (
                    f"({falsifier_var} ? {{ "
                    f"...({falsifier_var}.authored_by === 'terminal-judge' ? {{ "
                    f"authored_by: {falsifier_var}.authored_by, judge_at_verification: {falsifier_var}, "
                    f"clauses: {falsifier_var}.clauses, observed: {falsifier_var}.observed }} : {{}}), "
                    f"status: {criterion_status_expr}, "
                    f"observation: {falsifier_var}.observation ?? null, "
                    f"reason: _cap({falsifier_var}.reason ?? null, {_maxlength(load_schema(), 'criterion.reason')}), "
                    f"sidecar: {falsifier_var}.sidecar_path ?? null, "
                    f"completion_summary: {judge_summary_js}, "
                    f"lesson_candidates: {judge_lessons_js}, "
                    f"register_rows: {falsifier_var}.register_rows ?? null, "
                    f"withheld_clauses: {falsifier_var}.withheld_clauses ?? null }} "
                    ": { status: 'not_run', observation: null, reason: null, sidecar: null, "
                    "completion_summary: null, lesson_candidates: null })"
                    if falsifier_present
                    else "{ status: 'not_run', observation: null, reason: null, sidecar: null, "
                    "completion_summary: null, lesson_candidates: null }"
                )
            )
            if "reverify" in review_vars:
                from coordinator_core.ops.dispatch_emit.landing_targeted_tests import REVERIFY_KEY
                from coordinator_core.ops.dispatch_emit.self_correction import FOREIGN_FIELD

                rv = review_vars["reverify"]
                record_fields_expr += (
                    f", {REVERIFY_KEY}: ({rv} ? {{ status_before: {rv}.status_before ?? null, "
                    f"status_after: {rv}.status_after ?? null, reverify_error: {rv}.reverify_error ?? null, failing: {rv}.failing ?? [], "
                    f"pre_existing: {rv}.pre_existing ?? [], {FOREIGN_FIELD}: {rv}.{FOREIGN_FIELD} ?? [], "
                    f"reverted: ({rv}.reverted ?? []).map(v => ({{ path: v.path, tests: v.tests ?? [] }})) }} : null)"
                )
        shared_record = bool(review_vars and review_vars.get("integration") and review_vars.get("bookkeeping_stem") and record_fields_expr)
        record_spread = ", ..._irRec()" if shared_record else record_fields_expr

        def bookkeeping_form() -> str:
            # review-stage 1.3.0: the prep agent returns its own sidecar path. Absent on an
            # older prep agent, it is null and bookkeeping resolves the real file itself.
            prep_sidecar_expr = f"(({prep_var} && {prep_var}.sidecar_path) ?? null)"
            return (
                "(" + wave_var + " ? { integration_stem: " + review_vars["bookkeeping_stem"] + ", "
                "slices: " + wave_var + ".length, "
                "fixes: " + wave_var + ".reduce((n, r) => n + ((r && r.applied) || 0), 0), "
                "prep_sidecar: " + prep_sidecar_expr
                + record_spread
                + " } : null)"
            )

        if review_vars and review_vars.get("integration"):
            # The trailer names the engine's record (`bookkeeping_stem`), not
            # the integrator's own sidecar: that sidecar's frontmatter is
            # agent-written and carried none of what `mint` reads.
            integration_stem_expr = review_vars.get("bookkeeping_stem") or (
                "(" + integration_var + "?.sidecar_path ? "
                "String(" + integration_var + ".sidecar_path).split('/').pop().replace(/\\.md$/, '') : null)"
            )
            slices_count_expr = f"({prep_var} ? (Array.isArray({prep_var}.slices) ? {prep_var}.slices.length : 0) : null)"
            # Integration gated off (not owed): the zero-slice bookkeeping record, so the
            # commit is not refused `unreviewed`. A gate that let the stage run and got null
            # stays null.
            not_run_fallback = (
                f"((typeof {INTEGRATION_NOT_RUN_VAR} !== 'undefined' && {INTEGRATION_NOT_RUN_VAR}"
                f" && {wave_var}) ? {bookkeeping_form()} : null)"
                if review_vars.get("bookkeeping_stem")
                else "null"
            )
            inline_review_expr = (
                "(" + integration_var + " ? { integration_stem: " + integration_stem_expr + ", "
                "slices: " + slices_count_expr + ", fixes: " + integration_var + ".fixes_applied"
                + record_spread
                + ", integration: { sidecar: " + integration_var + ".sidecar_path ?? null, "
                "unresolved: " + integration_var + ".unresolved ?? [], "
                "confinement_violations: " + integration_var + ".confinement_violations ?? 0 }"
                " } : " + not_run_fallback + ")"
            )
            if shared_record:
                inline_review_expr = f"((_irRec) => {inline_review_expr})(() => ({{ {record_fields_expr[2:]} }}))"
        elif review_vars and review_vars.get("bookkeeping_stem"):
            # Zero-stage `inline_review` carries everything
            # `review_mint.wave_bookkeeping.bookkeep_wave` needs (PM
            # follow-up, 2026-09-28): `dispatch.terminal_commit` runs
            # `bookkeep_wave` FIRST on this path (keyed off
            # `integration_stem` being a bookkeeping stem, i.e. no matching
            # sidecar of its own), using these very params, before it builds
            # the commit -- so the record lands in the same commit as the
            # code it reviews.
            inline_review_expr = bookkeeping_form()
        else:
            inline_review_expr = "null"
        # `script_path`/`session_id` make the params `dispatch.terminal_commit`
        # takes verbatim; either is omitted, never emitted null, when unknown.
        # A row a halt kept from starting never landed either: terminal_commit
        # stamps every row NOT named here as coded.
        params_expr = (
            "{ incomplete_chunks: " + incomplete_ids_js(predispatch)
            + ", "
            + (f"script_path: {_js_lit(script_path)}, " if script_path else "")
            + (f"session_id: {_js_lit(session_id)}, " if session_id else "")
            + (f"plan_path: {_js_lit(anchor_plan_path)}, " if anchor_only else "")
            + "inline_review: " + inline_review_expr
            # {row id: reason} for rows an operator hold kept out of this script.
            + ", held: Object.entries({ "
            + (f"...{HELD_VAR}, " if held else "")
            + f"...{PLAN_HELD_VAR} }}).map(([chunk, reason]) => ({{ chunk, reason }}))"
            # [{plan, tells}] for each plan the pre-dispatch review called BROKEN.
            # terminal_commit reads it to withhold that plan's `implemented` stamp.
            + (
                f", falsifier_broken: [...{RUNTIME_VARS[7]}.entries()]"
                ".map(([plan, tells]) => ({ plan, tells }))"
                if predispatch else ""
            )
            + (
                f", targeted_test_paths: {_js_lit(list(targeted_test_paths))}"
                if targeted_test_paths else ""
            )
            + " }"
        )
        if anchor_only:
            params_expr = f"({anchor_cond} ? {params_expr} : null)"
        # A non-string id is refused, never filtered: dropping it would let
        # terminal_commit stamp the unrun row coded. The reason rides decision_required.
        bad_ids = bad_incomplete_ids_js(predispatch)
        next_action_kind = f"({bad_ids} ? 'none' : {next_action_kind})"
        next_action_op = f"({bad_ids} ? null : {next_action_op})"
        params_expr = f"({bad_ids} ? null : {params_expr})"
    else:
        params_expr = "null"
    return next_action_kind, next_action_op, params_expr


def completion_return_js(
    *,
    chunks,
    width: dict,
    plan_path,
    deliverable_id,
    run_base_sha,
    test_var: Optional[str],
    test_absent_status: str,
    test_absent_note,
    verification_var: str,
    skipped_rows,
    falsifier_var: Optional[str],
    review_vars: Optional[dict],
    has_commit_request: bool,
    script_path: Optional[str] = None,
    session_id: Optional[str] = None,
    anchor_plan_path: Optional[str] = None,
    predispatch: Optional[dict] = None,
    held: bool = False,
    seam: bool = False,
    run_base_runtime: bool = False,
    targeted_test_paths: Optional[Sequence[str]] = None,
) -> str:
    """The emitted script's terminal `return { ... };`, plus the `_cap` helper it uses.

    Built from one declarative field table (`_TABLE` below) mapping every schema-required
    path to a JS source expression. `_TABLE`'s key set is asserted equal to
    `_required_paths(load_schema())` on every call (AC13) — the table cannot silently
    drift from the contract it renders. Expressions reference only `RUNTIME_VARS`,
    stage-result bindings the caller passes in (`test_var`, `verification_var`,
    `falsifier_var`, `review_vars`), and emitter-computed literals (`chunks`, `width`,
    `plan_path`, ...) — never an executor's own free-text reply, except the one-line
    reason the row helper extracts into `_chunkReason`, capped here to the schema.

    `predispatch` (non-None is the only signal; its content is unread) is passed only by a script that composed
    the falsifier-integrity phase: its digest block, the `routed_out` deviation
    kind and the terminal-commit `incomplete_chunks` spread then read the pre-phase
    bindings. Absent, the block renders `null` and no pre-phase binding is referenced.
    """
    schema = load_schema()

    def review_field(name: str, default: str = "null") -> str:
        if not review_vars:
            return default
        return review_vars.get(name, default)

    prep_var = review_field("prep")
    wave_var = review_field("wave")
    delivery_var = review_field("delivery")
    integration_var = review_field("integration")
    conformance_check = (
        _verified_conformance_js(integration_var, session_id, review_vars["bookkeeping_stem"])
        if session_id and review_vars and review_vars.get("bookkeeping_stem") else ""
    )
    conformance_guard = "&& !_finalReviewVerified " if conformance_check else ""
    review_status_expr = (
        f"({integration_var} ? 'integrated' : "
        f"((typeof {INTEGRATION_NOT_RUN_VAR} !== 'undefined' && {INTEGRATION_NOT_RUN_VAR}) ? 'not_run' : "
        f"(({prep_var} || {wave_var} || {delivery_var}) ? 'unstructured' : 'not_run')))"
        if review_vars
        else "'not_run'"
    )

    test_present = test_var is not None
    tests_status_expr = _tests_status_expr(test_var, verification_var, test_absent_status)

    falsifier_present = falsifier_var is not None
    criterion_status_expr = _criterion_status_expr(falsifier_var)

    next_action_kind, next_action_op, params_expr = next_action_parts(
        has_commit_request=has_commit_request,
        review_vars=review_vars,
        test_var=test_var,
        falsifier_var=falsifier_var,
        verification_var=verification_var,
        test_absent_status=test_absent_status,
        script_path=script_path,
        session_id=session_id,
        anchor_plan_path=anchor_plan_path,
        predispatch=predispatch is not None,
        held=held,
        targeted_test_paths=targeted_test_paths,
    )

    routed_out_var = RUNTIME_VARS[8]
    routed_out_or = f" || {routed_out_var}.length" if predispatch is not None else ""
    gate_owed_var = RUNTIME_VARS[11]
    owed_ids_js = f"Object.keys({gate_owed_var})"
    owed_unverified_js = (
        f"({owed_ids_js}.length && !({test_var} && {test_var}.build_clean === true))"
        if test_var is not None
        else f"{owed_ids_js}.length"
    )
    seam_drift_expr = (
        f"(Object.keys({COMMIT_REFUSED_VAR}).length ? 'wave commit failed, dependents held (the terminal commit lands the wave): ' "
        f"+ Object.values({COMMIT_REFUSED_VAR}).join('; ') "
        # The ' [an unedited Workflow resume' prefix is the delimiter halt_refire.commit_retry_from_reason splits on.
        "+ ' [an unedited Workflow resume replays this cached refusal; to re-attempt, re-emit the plan with dispatch.emit (it pins the Checkpoint-Base and the refusal from this halt), then resume]' "
        f"+ ({SEAM_DRIFT_VAR}.length ? '; seam drift also recorded: ' + {SEAM_DRIFT_VAR}.length + ' finding(s)' : '') : "
        f"({SEAM_DRIFT_VAR}.length ? (() => {{ const g = new Map(); {SEAM_DRIFT_VAR}.forEach(d => {{ "
        "const k = [d.wave, d.class || '', d.failed || '', d.plans.join(',')].join('|'); "
        "const e = g.get(k); if (e) e.n++; else g.set(k, { d, n: 1 }); }); "
        "return [...g.values()].map(({ d, n }) => d.failed ? 'seam check failed at wave ' + d.wave + ': ' + d.failed + ' (' + d.plans.join(', ') + ')' : "
        "d.class + ': ' + d.plans.join(' and ') + (d.path ? ' at ' + d.path : '') + (n > 1 ? ' x' + n : '') + ' (wave ' + d.wave + ')').join('; '); })() : "
        if seam
        else ""
    )
    decision_required_expr = (
        f"({RUNTIME_VARS[4]} ? {RUNTIME_VARS[4]} : "
        + (
            f"({bad_incomplete_ids_js(predispatch is not None)} ? {_js_lit(BAD_CHUNK_ID_REASON)} : "
            if has_commit_request or anchor_plan_path
            else "("
        )
        + seam_drift_expr
        + (
            f"({delivery_var} && {delivery_var}.verdict === 'FAIL' ? 'review delivery verdict FAIL"
            + ("; landed rows are UNCOMMITTED: next_action dispatch.terminal_commit commits them" if has_commit_request else "")
            + "' : "
            if review_vars
            else "("
        )
        + (
            f"({criterion_status_expr} === 'not_met' || {criterion_status_expr} === 'indeterminate' ? "
            f"'falsifier ' + ({criterion_status_expr} === 'not_met' ? 'not met' : 'indeterminate') "
            f"+ ({falsifier_var}?.reason ? ': ' + {falsifier_var}.reason : '') : "
            if falsifier_present
            else "("
        )
        + f"({tests_status_expr} === 'fail' || {tests_status_expr} === 'error' ? 'tests failed' : "
        + (f"({integration_var} && {integration_var}.unresolved && {integration_var}.unresolved.length ? 'unresolved review notes' : " if review_vars else "(")
        + (f"({integration_var} && {integration_var}.rebuild_decision ? 'rebuild decision raised' : " if review_vars else "(")
        + (
            f"({integration_var} && {integration_var}.brief_conformance && {integration_var}.brief_conformance.unmet "
            + (
                conformance_guard
                if conformance_check
                else f"&& !{_unmet_met_on_final_tree_js(integration_var, falsifier_var, criterion_status_expr)} "
            )
            + "? 'brief items unmet' : "
            if review_vars
            else "("
        )
        + f"({RUNTIME_VARS[0]}.length ? 'incomplete chunks' : "
        + f"({owed_unverified_js} ? 'owed build gate unverified: ' + {owed_ids_js}.join(', ') : "
        + f"({RUNTIME_VARS[1]}.length ? 'unanswered briefs: ' + {RUNTIME_VARS[1]}.join(', ') : null)))"
        + "))))))))"
        + ("))" if seam else "")
    )

    outcome_expr = (
        f"({RUNTIME_VARS[4]} ? 'halted' : "
        f"(({RUNTIME_VARS[0]}.length || {RUNTIME_VARS[1]}.length || {RUNTIME_VARS[3]}.length{routed_out_or} || {owed_unverified_js} || {decision_required_expr}) ? 'incomplete' : 'completed'))"
    )
    completed_expr = f"({outcome_expr} === 'completed')"

    # A row an executor reported PARTIAL/BLOCKED (or answered without a status)
    # has WRITTEN files; only a row the halt kept from starting never did. Each
    # id is deduped (an unanswered row rides both arrays) and named by what
    # happened to it, never blanket `not_started`.
    pre_ids = (
        f", ...{routed_out_var}" if predispatch is not None else ""
    )
    deviation_ids_expr = (
        f"[...new Set([...{RUNTIME_VARS[0]}, ...{RUNTIME_VARS[1]}, ...{RUNTIME_VARS[3]}{pre_ids}, ...{owed_ids_js}])]"
    )
    deviation_kind_expr = (
        f"({RUNTIME_VARS[3]}.includes(id) ? 'not_started' : "
        f"({RUNTIME_VARS[2]}.includes(id) ? 'stop_rule' : "
        f"({RUNTIME_VARS[1]}.includes(id) ? 'no_answer' : "
        f"({RUNTIME_VARS[6]}.includes(id) ? 'blocked' : 'partial'))))"
    )
    if predispatch is not None:
        deviation_kind_expr = (
            f"({routed_out_var}.includes(id) ? 'routed_out' : {deviation_kind_expr})"
        )
    deviation_kind_expr = f"({gate_owed_var}[id] !== undefined ? 'gate_owed' : {deviation_kind_expr})"
    deviation_anchor_expr = (
        f"({gate_owed_var}[id] !== undefined ? _cap({gate_owed_var}[id], "
        f"{_maxlength(schema, 'deviations[].anchor')}) : '')"
    )
    # A row its plan's halt kept from starting -- a seam drift at a wave gate,
    # or a sibling row's stop rule -- is held, and names the halt; not
    # `not_started`, which reads as a run that ran out.
    deviation_kind_expr = f"({PLAN_HELD_VAR}[id] !== undefined ? 'held' : {deviation_kind_expr})"
    deviation_anchor_expr = (
        f"({PLAN_HELD_VAR}[id] !== undefined ? _cap({PLAN_HELD_VAR}[id], "
        f"{_maxlength(schema, 'deviations[].anchor')}) : {deviation_anchor_expr})"
    )
    if held:
        deviation_kind_expr = f"({HELD_VAR}[id] !== undefined ? 'held' : {deviation_kind_expr})"
        deviation_anchor_expr = (
            f"({HELD_VAR}[id] !== undefined ? _cap({HELD_VAR}[id], "
            f"{_maxlength(schema, 'deviations[].anchor')}) : {deviation_anchor_expr})"
        )
    deviation_reason_expr = (
        f"_cap(({CHUNK_REASON_VAR}[id] ?? '') || {deviation_anchor_expr} || '', "
        f"{_maxlength(schema, 'deviations[].reason')})"
    )
    reviews_var = RUNTIME_VARS[9]

    table = {
        "schema": "'wake-digest'",
        "version": "1",
        "plan.path": _js_lit(plan_path),
        "plan.deliverable_id": _js_lit(deliverable_id),
        "outcome": outcome_expr,
        "completed": completed_expr,
        "halted": f"({RUNTIME_VARS[4]} ? _cap({RUNTIME_VARS[4]}, {_maxlength(schema, 'halted')}) : null)",
        "chunks": _js_lit(list(chunks)),
        "criterion.status": criterion_status_expr,
        "criterion.observation": (
            f"_cap({falsifier_var}?.observation ?? null, {_maxlength(schema, 'criterion.observation')})"
            if falsifier_present
            else "null"
        ),
        "criterion.sidecar": (
            f"_cap({falsifier_var}?.sidecar_path || null, {_maxlength(schema, 'criterion.sidecar')})"
            if falsifier_present
            else "null"
        ),
        "criterion.reason": (
            f"_cap({falsifier_var}?.reason || null, {_maxlength(schema, 'criterion.reason')})"
            if falsifier_present
            else "null"
        ),
        "criterion.completion_summary": (
            _judge_fields_js(falsifier_var, schema)[0] if falsifier_present else "null"
        ),
        "criterion.lesson_candidates": (
            _judge_fields_js(falsifier_var, schema)[1] if falsifier_present else "null"
        ),
        "tests.status": tests_status_expr,
        "tests.run": f"({test_var} ? {test_var}.tests_run : null)" if test_present else "null",
        "tests.failed": f"({test_var} ? {test_var}.tests_failed : null)" if test_present else "null",
        "tests.build_clean": f"({test_var} ? {test_var}.build_clean : null)" if test_present else "null",
        "tests.note": (
            f"({test_var} ? _cap({test_var}.summary ?? null, {_maxlength(schema, 'tests.note')}) : {_js_lit(test_absent_note)})"
            if test_present
            else _js_lit(test_absent_note)
        ),
        "tests.sidecar": (
            f"({test_var} ? _cap({test_var}.sidecar_path ?? null, {_maxlength(schema, 'tests.sidecar')}) : null)"
            if test_present
            else "null"
        ),
        "tests.per_row.verified": f"{verification_var}.length",
        "tests.per_row.passed": f"{verification_var}.filter(v => v && v.status === 'pass' && !({_SKIPS_PRED_JS})).length",
        "tests.per_row.pass_with_skips": (
            f"{verification_var}.filter(v => {_SKIPS_PRED_JS}).slice(0, {_SKIP_CAP})"
            f".map(v => ({{ chunk: v.chunk, skipped: {_skips_list_js('v')} }}))"
        ),
        "tests.skipped": (
            f"({test_var} ? {_skips_list_js(test_var)} : [])" if test_present else "[]"
        ),
        "tests.per_row.failed[].chunk": f"{verification_var}.filter(v => v && v.status !== 'pass' && !({_SKIPS_PRED_JS})).map(v => v.chunk)[0]",
        "tests.per_row.failed[].anchor": (
            f"_cap({verification_var}.filter(v => v && v.status !== 'pass' && !({_SKIPS_PRED_JS}))"
            f".map(v => v.sidecar_path ?? null)[0], "
            f"{_maxlength(schema, 'tests.per_row.failed[].anchor')})"
        ),
        "tests.per_row.unstructured": f"{RUNTIME_VARS[5]}.filter(v => v === null || v === undefined).map((v, i) => i)",
        "tests.per_row.skipped": _js_lit(list(skipped_rows)),
        "review.status": review_status_expr,
        "review.slices": f"({prep_var} ? (Array.isArray({prep_var}.slices) ? {prep_var}.slices.length : 0) : null)" if review_vars else "null",
        "review.fixes_applied": f"({integration_var} ? {integration_var}.fixes_applied : null)" if review_vars else "null",
        "review.em_may_think_differently[].line": (
            f"_cap(({integration_var}?.em_may_think_differently ?? []).map(x => x.line)[0], "
            f"{_maxlength(schema, 'review.em_may_think_differently[].line')})" if review_vars else "null"
        ),
        "review.em_may_think_differently[].anchor": (
            f"_cap(({integration_var}?.em_may_think_differently ?? []).map(x => x.anchor)[0], "
            f"{_maxlength(schema, 'review.em_may_think_differently[].anchor')})" if review_vars else "null"
        ),
        "review.unresolved[].line": (
            f"_cap(({integration_var}?.unresolved ?? []).map(x => x.line)[0], "
            f"{_maxlength(schema, 'review.unresolved[].line')})" if review_vars else "null"
        ),
        "review.unresolved[].anchor": (
            f"_cap(({integration_var}?.unresolved ?? []).map(x => x.anchor)[0], "
            f"{_maxlength(schema, 'review.unresolved[].anchor')})" if review_vars else "null"
        ),
        "review.overflow": f"({integration_var}?.overflow ?? 0)" if review_vars else "0",
        "review.brief_conformance.items": (
            f"({integration_var}?.brief_conformance?.items ?? null)" if review_vars else "null"
        ),
        "review.brief_conformance.met": (
            f"({integration_var}?.brief_conformance?.met ?? null)" if review_vars else "null"
        ),
        "review.brief_conformance.unmet": (
            f"({integration_var}?.brief_conformance?.unmet ?? null)" if review_vars else "null"
        ),
        "review.rebuild_decision.line": (
            f"_cap({integration_var}?.rebuild_decision?.line ?? null, "
            f"{_maxlength(schema, 'review.rebuild_decision.line')})" if review_vars else "null"
        ),
        "review.rebuild_decision.anchor": (
            f"_cap({integration_var}?.rebuild_decision?.anchor ?? null, "
            f"{_maxlength(schema, 'review.rebuild_decision.anchor')})" if review_vars else "null"
        ),
        "review.delivery.verdict": f"({delivery_var}?.verdict ?? 'not_run')" if review_vars else "'not_run'",
        "review.delivery.product_files": f"({delivery_var}?.product_files ?? null)" if review_vars else "null",
        "review.delivery.claims_unbacked": (
            f"({delivery_var}?.claims_unbacked?.length ?? null)" if review_vars else "null"
        ),
        "review.integration_sidecar": (
            f"_cap({integration_var}?.sidecar_path ?? null, {_maxlength(schema, 'review.integration_sidecar')})"
            if review_vars
            else "null"
        ),
        "deviations[].chunk": f"{deviation_ids_expr}[0]",
        "deviations[].kind": deviation_kind_expr,
        # Schema types anchor as a string: no anchor is '', never null.
        "deviations[].anchor": deviation_anchor_expr,
        "deviations[].reason": deviation_reason_expr,
        "run_base_sha": RUNTIME_VARS[10] if run_base_runtime else _js_lit(run_base_sha),
        "width.rows": _js_lit(width["rows"]),
        "width.max_concurrent_rows": _js_lit(width["max_concurrent_rows"]),
        "width.critical_path_rows": _js_lit(width["critical_path_rows"]),
        "predispatch.reviews[].plan": (
            f"_cap(r.plan, {_maxlength(schema, 'predispatch.reviews[].plan')})"
        ),
        "predispatch.reviews[].verdict": "r.verdict",
        "predispatch.reviews[].tells": (
            f"r.tells.map(t => _cap(t, {_maxlength(schema, 'predispatch.reviews[].tells[]')}))"
        ),
        "width.runtime_cap": "'min(16, CPUs-2)'",
        "width.runtime_cap_on_emitting_host": _js_lit(width["runtime_cap_on_emitting_host"]),
        "decision_required": f"_cap({decision_required_expr}, {_maxlength(schema, 'decision_required')})",
        "next_action.kind": next_action_kind,
        "next_action.op": next_action_op,
        "next_action.params": params_expr,
        "next_action.params.incomplete_chunks": _js_lit([]),
        "next_action.params.inline_review": "null",
        "next_action.params.inline_review.integration_stem": "null",
        "next_action.params.inline_review.slices": "null",
        "next_action.params.inline_review.fixes": "null",
    }

    required_list = _required_paths(schema)
    required = set(required_list)
    # A composite (object/array) path is discharged by its own leaves being present in
    # the table, not by a table entry of its own — e.g. "tests.per_row" needs no direct
    # entry once "tests.per_row.verified" etc. are covered. Fold every such ancestor out
    # of the coverage check.
    composite = {
        p for p in required_list
        if any(other != p and other.startswith(p + ".") or other.startswith(p + "[]") for other in required_list)
    }
    leaves = required - composite
    missing = leaves - set(table)
    if missing:
        raise AssertionError(f"completion_return_js field table missing schema paths: {sorted(missing)}")

    lines = [CAP_HELPER_JS, TERMINAL_COMMIT_CLI_HELPER_JS, conformance_check]
    lines.append("return {")
    # First properties: the harness truncates a large return from the tail, and the driver's
    # one relay step reads `next_action`.
    lines.append(
        "  next_action: { kind: %s, op: %s, params: %s },"
        % (table["next_action.kind"], table["next_action.op"], table["next_action.params"])
    )
    lines.append(f"  {TERMINAL_COMMIT_CLI_PROPERTY_JS}")
    lines.append(f"  schema: {table['schema']},")
    lines.append(f"  version: {table['version']},")
    lines.append("  plan: { path: %s, deliverable_id: %s }," % (table["plan.path"], table["plan.deliverable_id"]))
    lines.append(f"  outcome: {table['outcome']},")
    lines.append(f"  completed: {table['completed']},")
    lines.append(f"  halted: {table['halted']},")
    lines.append(f"  chunks: {table['chunks']},")
    lines.append(
        "  criterion: { status: %s, observation: %s, sidecar: %s, reason: %s, "
        "completion_summary: %s, lesson_candidates: %s },"
        % (
            table["criterion.status"], table["criterion.observation"], table["criterion.sidecar"],
            table["criterion.reason"], table["criterion.completion_summary"],
            table["criterion.lesson_candidates"],
        )
    )
    lines.append("  tests: {")
    lines.append(f"    status: {table['tests.status']},")
    lines.append(f"    run: {table['tests.run']},")
    lines.append(f"    failed: {table['tests.failed']},")
    lines.append(f"    build_clean: {table['tests.build_clean']},")
    lines.append(f"    note: {table['tests.note']},")
    lines.append(f"    sidecar: {table['tests.sidecar']},")
    lines.append(f"    skipped: {table['tests.skipped']},")
    lines.append("    per_row: {")
    lines.append(f"      verified: {table['tests.per_row.verified']},")
    lines.append(f"      passed: {table['tests.per_row.passed']},")
    lines.append(
        "      failed: (%s !== undefined ? [{ chunk: %s, anchor: %s }] : [])."
        % (table["tests.per_row.failed[].chunk"], table["tests.per_row.failed[].chunk"], table["tests.per_row.failed[].anchor"])
        + "filter(x => x.chunk !== undefined),"
    )
    lines.append(f"      unstructured: {table['tests.per_row.unstructured']},")
    lines.append(f"      skipped: {table['tests.per_row.skipped']},")
    lines.append(f"      pass_with_skips: {table['tests.per_row.pass_with_skips']},")
    lines.append("    },")
    lines.append("  },")
    lines.append("  review: {")
    lines.append(f"    status: {table['review.status']},")
    lines.append(f"    slices: {table['review.slices']},")
    lines.append(f"    fixes_applied: {table['review.fixes_applied']},")
    lines.append(
        "    em_may_think_differently: (%s !== undefined ? [{ line: %s, anchor: %s }] : [])."
        % (
            table["review.em_may_think_differently[].line"],
            table["review.em_may_think_differently[].line"],
            table["review.em_may_think_differently[].anchor"],
        )
        + "filter(x => x.line !== undefined && x.line !== null),"
    )
    lines.append(
        "    unresolved: (%s !== undefined ? [{ line: %s, anchor: %s }] : [])."
        % (table["review.unresolved[].line"], table["review.unresolved[].line"], table["review.unresolved[].anchor"])
        + "filter(x => x.line !== undefined && x.line !== null),"
    )
    lines.append(f"    overflow: {table['review.overflow']},")
    lines.append(
        "    brief_conformance: (%s !== null ? { items: %s, met: %s, unmet: %s } : null),"
        % (
            table["review.brief_conformance.items"],
            table["review.brief_conformance.items"],
            table["review.brief_conformance.met"],
            table["review.brief_conformance.unmet"],
        )
    )
    lines.append(
        "    rebuild_decision: (%s !== null ? { line: %s, anchor: %s } : null),"
        % (table["review.rebuild_decision.line"], table["review.rebuild_decision.line"], table["review.rebuild_decision.anchor"])
    )
    lines.append(
        "    delivery: { verdict: %s, product_files: %s, claims_unbacked: %s },"
        % (table["review.delivery.verdict"], table["review.delivery.product_files"], table["review.delivery.claims_unbacked"])
    )
    lines.append(f"    integration_sidecar: {table['review.integration_sidecar']},")
    lines.append("  },")
    lines.append(
        "  deviations: %s.map(id => ({ chunk: id, kind: %s, anchor: %s, reason: %s })),"
        % (
            deviation_ids_expr,
            table["deviations[].kind"],
            table["deviations[].anchor"],
            table["deviations[].reason"],
        )
    )
    lines.append(f"  run_base_sha: {table['run_base_sha']},")
    lines.append(
        "  width: { rows: %s, max_concurrent_rows: %s, critical_path_rows: %s, "
        "runtime_cap: %s, runtime_cap_on_emitting_host: %s },"
        % (
            table["width.rows"],
            table["width.max_concurrent_rows"],
            table["width.critical_path_rows"],
            table["width.runtime_cap"],
            table["width.runtime_cap_on_emitting_host"],
        )
    )
    if predispatch is None:
        lines.append("  predispatch: null,")
    else:
        lines.append(
            "  predispatch: { reviews: %s.map(r => ({ plan: %s, verdict: %s, tells: %s })) },"
            % (
                reviews_var,
                table["predispatch.reviews[].plan"],
                table["predispatch.reviews[].verdict"],
                table["predispatch.reviews[].tells"],
            )
        )
    lines.append(f"  decision_required: {table['decision_required']},")
    lines.append("};")
    return "\n".join(lines)


def validate_digest(obj: dict) -> list:
    """Validate `obj` against the wake-digest schema; returns a list of error strings
    (empty when valid). Lazy `jsonschema` import — only paid by callers that validate.
    """
    import jsonschema

    validator_cls = jsonschema.validators.validator_for(load_schema())
    validator_cls.check_schema(load_schema())
    validator = validator_cls(load_schema())
    return [str(err) for err in validator.iter_errors(obj)]


_DOE_SCHEMA_PATH = _SCHEMA_PATH.with_name("doe-wake-digest.schema.json")


@functools.cache
def load_doe_schema() -> dict:
    """The vendored DoE wake-digest schema (the kind plan/close digest), read once per process."""
    return json.loads(_DOE_SCHEMA_PATH.read_text(encoding="utf-8"))


def validate_doe_digest(obj: dict) -> list:
    """Validate a plan/close wake digest (carrying `rag_use`, `rag_degraded`, `halted_by`) against the
    vendored DoE schema; returns error strings, empty when valid.
    """
    import jsonschema

    schema = load_doe_schema()
    validator_cls = jsonschema.validators.validator_for(schema)
    return [str(err) for err in validator_cls(schema).iter_errors(obj)]
