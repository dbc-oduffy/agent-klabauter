"""Compose the two scripts of a source-only selected-rows run: the source script (rows, pinned tests, drain)
and the land script (review, seal, terminal commit). Neither may start a test, build or editor."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, record_dir
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY

OP_EXECUTE_SELECTED_ROWS = "dispatch.execute_selected_rows"
OP_TERMINAL_COMMIT = "dispatch.terminal_commit"

_SOURCE_HEADER = "// coordinator:source-only source"
_LAND_HEADER = "// coordinator:source-only land"
_OWED_PREFIX = "const _OWED = "
_OWED_LINE = "(owed to the EM)"
_POLL_MS = 20000
_POLL_LIMIT = 720

# A Windows folder named like a runner has a backslash and a further path part after it; an escaped quote does not count.
_RUNNER = re.compile(
    r"(?<![\w./-])(?:pytest|vitest|jest|ctest|msbuild|RunUAT|UBT|tsc)(?![\w.-]|\\+[\w.])"
    r"|-m (?:pytest|unittest)\b|\b(?:npm|pnpm|yarn)(?: run)? (?:test|build)\b|\b(?:cargo|go|dotnet) (?:test|build)\b"
    r"|\bnode --test\b|\bmake (?:test|check|build)\b|\bcmake --build\b|\bBuild\.(?:sh|bat)\b|UnrealEditor|\bcommandlet\b"
)
_RUN_TESTS_TEXT = re.compile(
    r"\b(?:re-?)?run(?:ning)?(?: (?:the|your|all|these|its))?(?: (?:scoped|affected|covering|owed|relevant))? tests?\b",
    re.IGNORECASE,
)
_REVERIFY = re.compile(r"Review re-verify|review\.reverify(?!\.(?:sample|changed_since)\b)|_reviewReverify")

#: Text the review composer emits that names the test leg or asks for tests; replaced in the land script.
_REVIEW_REWRITES = (
    ("dispatch.test_leg", "the test leg"),
    ("run the scoped tests it names or land a tests-reverify record", "leave the tests it names owed to the EM"),
)

_SOURCE_ONLY_CLAUSE = (
    "Source-only run: edit source only. Run no test, build or editor; do not stage or commit. "
    "Verification is owed to the EM."
)

_ROW_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "partial", "blocked"]},
        "paths": {"type": "array", "items": {"type": "string"}},
        "detail": {"type": "string"},
    },
    "required": ["status", "paths"],
}


def land_script_rel(run_id: str) -> str:
    """Repo-relative path the land script names as its own `script_path`."""
    return f"scratch/warp/{run_id}.source-only-land.workflow.mjs"


def _js(value: object) -> str:
    return json.dumps(value, ensure_ascii=True)


def _scrub(text: str) -> str:
    """`text` with every line that invokes a runner, a build or the editor replaced."""
    return "\n".join(
        _OWED_LINE if _RUNNER.search(line) or _RUN_TESTS_TEXT.search(line) else line for line in text.split("\n")
    )


def _head(header: str, name: str, description: str, run_id: str, binding: Mapping, owed: Mapping) -> list[str]:
    params = {"run_id": run_id, **{k: binding[k] for k in ("receipt_sha256", "manifest_sha256")}}
    return [
        f"export const meta = {{ name: {_js(name)}, description: {_js(description)} }};",
        header,
        f"const _BIND = {_js(params)};",
        _OWED_PREFIX + _js({"rows": list(owed.get("rows") or ()), "tests": list(owed.get("tests") or ())}) + ";",
        "const _ARGS = (() => { const a = typeof args === 'string' ? JSON.parse(args) : "
        "(typeof args === 'undefined' ? null : args); return a || {}; })();",
        "const _op = async (op, params, agentType) => {",
        "  if (typeof engineOp === 'function') return engineOp(op, params);",
        "  const r = await agent('Run exactly this one engine op with coordinator-invoke, from the repo root, "
        "passing these params as its JSON argument. Return its JSON reply verbatim as `reply`, and run nothing "
        "else. op: ' + op + ' params: ' + JSON.stringify(params), "
        "{ label: op, agentType: agentType || 'coordinator:executor', model: 'haiku', "
        "schema: { type: 'object', properties: { reply: { type: 'string' } }, required: ['reply'] } });",
        "  try { return JSON.parse(r.reply); } catch (_e) { return null; }",
        "};",
        f"const _step = (step, extra) => _op({_js(OP_EXECUTE_SELECTED_ROWS)}, {{ ..._BIND, step, ...extra }});",
    ]


_VERIFY_LINES = [
    "const _verified = await _step('verify');",
    "if (!_verified || _verified.ok !== true) return { ok: false, "
    "refusal: _verified?.refusal ?? 'verify returned no reply', owed_to_em: _OWED };",
]


def _row_prompt(row: Mapping, spine: Mapping, plan_path: str) -> str:
    writes = "\n".join(f"- {w}" for w in row["writes"])
    body = _scrub(str(spine.get("body") or ""))
    title = _scrub(str(spine.get("title") or ""))
    return (
        f"Row {row['id']}: {title}\nPlan: {plan_path}\n\nYou may write only these files:\n{writes}\n\n"
        f"{_SOURCE_ONLY_CLAUSE}\n\n{body}\n\nReply with status, the paths you changed and a one-line detail."
    )


def _tier_alias(row: Mapping) -> str:
    """The row's model as a Claude tier name.

    trap: a stage writes the stager's own family's model id, which no backend accepts as `model`; a tier name
    runs on the native Workflow and is mapped to the family's own model by every headless backend."""
    from coordinator_core.ops.dispatch_emit.em_family import family_model

    return family_model("claude", row["agent_type"], row["model"])


def _ordered(rows: Sequence[Mapping]) -> list[Mapping]:
    """Manifest rows with each row after the selected rows it waits on."""
    by_id = {r["id"]: r for r in rows}
    done: dict[str, Mapping] = {}

    def _add(rid: str, seen: frozenset) -> None:
        if rid in done or rid not in by_id or rid in seen:
            return
        for dep in by_id[rid].get("deps") or ():
            _add(dep, seen | {rid})
        done[rid] = by_id[rid]

    for rid in by_id:
        _add(rid, frozenset())
    return list(done.values())


def compose_source(
    manifest: Mapping, spine_rows: Sequence[Mapping], owed: Mapping, *,
    run_id: str, plan_path: str, binding: Mapping, exact_tests: Sequence[str],
) -> str:
    """The source script: verify, one executor per manifest row, the pinned test list if any, drain.

    `binding` holds `receipt_sha256` and `manifest_sha256`. The test reply ends the poll when its `done`
    is true or its `ok` is not."""
    spine = {str(r.get("id")): r for r in spine_rows if isinstance(r, Mapping)}
    lines = _head(_SOURCE_HEADER, f"source-only-{run_id}", "Source-only execute of selected rows", run_id, binding, owed)
    lines += _VERIFY_LINES
    lines += [
        "phase('Execute');",
        f"const _ROW_SCHEMA = {_js(_ROW_SCHEMA)};",
        "const _rows = {};",
        "const _runRow = (id, deps, prompt, opts) => (async () => {",
        "  const before = await Promise.all(deps.map((d) => _rows[d]));",
        "  if (before.some((r) => r.status !== 'done')) return { id, status: 'blocked', paths: [], detail: 'a dependency did not finish' };",
        "  try { const r = await agent(prompt, { ...opts, schema: _ROW_SCHEMA }); "
        "return { id, status: r?.status ?? 'blocked', paths: r?.paths ?? [], detail: r?.detail ?? '' }; }",
        "  catch (e) { return { id, status: 'blocked', paths: [], detail: String(e) }; }",
        "})();",
    ]
    ordered = _ordered(manifest.get("rows") or ())
    selected = {r["id"] for r in ordered}
    for row in ordered:
        rid = str(row["id"])
        opts = {"label": rid, "phase": "Execute", "agentType": row["agent_type"], "model": _tier_alias(row)}
        if row.get("effort"):
            opts["effort"] = row["effort"]
        deps = [d for d in row.get("deps") or () if d in selected]
        prompt = _row_prompt(row, spine.get(rid) or {}, plan_path)
        lines.append(f"_rows[{_js(rid)}] = _runRow({_js(rid)}, {_js(deps)}, {_js(prompt)}, {_js(opts)});")
    lines.append("const _outcomes = await Promise.all(Object.values(_rows));")
    if exact_tests:
        lines += [
            f"const _EXACT = {_js(list(exact_tests))};",
            "let _testJob = null;",
            f"for (let i = 0; i < {_POLL_LIMIT}; i++) {{",
            "  _testJob = await _step('test');",
            "  if (!_testJob || _testJob.ok !== true || _testJob.done === true) break;",
            f"  await new Promise((r) => typeof sleep === 'function' ? sleep({_POLL_MS}).then(r) : "
            f"typeof setTimeout === 'function' ? setTimeout(r, {_POLL_MS}) : r());",
            "}",
        ]
    lines += [
        "const _drain = await _step('drain', { rows: _outcomes });",
        "return { ...(_drain ?? { refusal: 'drain returned no reply' }), ok: _drain?.drained === true, "
        "owed_to_em: _OWED, tests_status: 'owed' };",
    ]
    script = "\n".join(lines) + "\n"
    assert_source_only(script)
    return script


def _review_blocks(
    manifest: Mapping, fence: list, *, repo_root: Path, run_id: str, plan_path: str, run_base_sha: str,
    review_roster_fragment: Mapping, review_stage_schemas: Mapping,
) -> tuple[str, bool]:
    from coordinator_core.ops.review_mint.execute_review import TEST_LEG_AGENT_TYPE, compose_execute_review
    from coordinator_core.ops.review_mint.roster import parse_execute_review

    review = parse_execute_review(review_roster_fragment)
    review = replace(review, review_wave=[a for a in review.review_wave if a.agent_type != TEST_LEG_AGENT_TYPE])
    needs_rows = any(
        getattr(agent, "executor_rows_per_reviewer", None) for agent in getattr(review, "review_wave", ())
    )
    phases = compose_execute_review(
        review,
        stage_schemas=review_stage_schemas,
        # `review.prep` in run mode cuts each slice from work entry; it takes the manifest as `plan_path`.
        plan_path=(record_dir(repo_root, run_id) / "manifest.json").relative_to(repo_root).as_posix(),
        prep_run_id=run_id,
        prep_in_wave=True,
        run_base_sha=run_base_sha,
        declared_paths=fence,
        run_key=run_id,
        repo_root=str(repo_root),
        prompt_head=f"{_SOURCE_ONLY_CLAUSE}\nThe plan this run executes: {plan_path}",
        **({"executor_rows": len(manifest.get("rows") or ())} if needs_rows else {}),
    )
    text = "\n".join(block for _, block in phases)
    for old, new in _REVIEW_REWRITES:
        text = text.replace(old, new)
    return text, review.integration is not None


def compose_land(
    manifest: Mapping, owed: Mapping, result: Mapping, *, repo_root: Path, run_id: str, plan_path: str,
    run_base_sha: str, session_id: str, binding: Mapping, review_roster_fragment: Mapping,
    review_stage_schemas: Mapping, script_path: str = "",
) -> str:
    """The land script: verify, code review with no re-verify, seal, the fenced terminal commit.

    `script_path` defaults to `land_script_rel(run_id)`; the caller writes the script there."""
    from coordinator_core.ops.review_mint.wave_bookkeeping import review_wave_bookkeeping_stem

    root = Path(repo_root)
    fence = list(manifest.get(FENCE_KEY) or sorted((result.get("paths") or {})))
    review_js, integrated = _review_blocks(
        manifest, fence, repo_root=root, run_id=run_id, plan_path=plan_path, run_base_sha=run_base_sha,
        review_roster_fragment=review_roster_fragment, review_stage_schemas=review_stage_schemas,
    )
    manifest_rel = (record_dir(root, run_id) / "manifest.json").resolve().relative_to(root.resolve()).as_posix()
    stem = _js(review_wave_bookkeeping_stem(run_id, session_id))
    lines = _head(_LAND_HEADER, f"source-only-land-{run_id}", "Review and land a source-only run", run_id, binding, owed)
    lines.insert(2, ASK_MANIFEST_MARKER + manifest_rel)
    lines += _VERIFY_LINES
    lines.append(review_js)
    integration = "_reviewIntegration" if integrated else "null"
    lines += [
        "const _seal = await _step('seal');",
        "if (!_seal || _seal.ok !== true) return { ok: false, "
        "refusal: _seal?.refusal ?? 'seal returned no reply', owed_to_em: _OWED };",
        f"const _integration = {integration};",
        "const _slices = Array.isArray(_reviewPrep?.slices) ? _reviewPrep.slices : [];",
        "const _wave = Array.isArray(_reviewWave) ? _reviewWave.filter((r) => r && r.sidecar_path) : [];",
        "const _inline = {",
        "  integration_stem: _integration?.sidecar_path ? "
        f"String(_integration.sidecar_path).split('/').pop().replace(/\\.md$/, '') : {stem},",
        "  slices: _slices.length, fixes: _integration?.fixes_applied ?? 0,",
        "  wave_sidecar_paths: _wave.map((r) => r.sidecar_path),",
        "  wave_reviews: _wave.map((r) => ({ agent_type: r.agent_type ?? null, sidecar_path: r.sidecar_path, verdict: r.verdict ?? null })),",
        "  prep: _reviewPrep ? { run_base_sha: _reviewPrep.run_base_sha ?? null, product_files: _reviewPrep.product_files ?? null, "
        "foreign_claims: _reviewPrep.foreign_claims ?? [], slice_files: _slices.flatMap((s) => s?.files || []) } : null,",
        "  delivery: typeof _deliveryVerdict === 'undefined' || !_deliveryVerdict ? null : "
        "{ verdict: _deliveryVerdict.verdict ?? null, product_files: _deliveryVerdict.product_files ?? null },",
        "  wave_not_run: typeof _waveNotRun !== 'undefined' && Array.isArray(_waveNotRun) ? _waveNotRun : [],",
        "  tests: { status: 'owed', owed_to: 'em', rows: _OWED.rows, tests: _OWED.tests, measured: _seal.measured ?? null },",
        "};",
        f"const _commit = await _op({_js(OP_TERMINAL_COMMIT)}, {{ script_path: {_js(script_path or land_script_rel(run_id))}, "
        f"run_id: {_js(run_id)}, run_token: _ARGS.runToken ?? null, session_id: {_js(session_id)}, "
        "incomplete_chunks: [], inline_review: _inline }, 'coordinator:git-commit-agent');",
        "return { ok: !!_commit && !_commit.error && !_commit.refused, commit: _commit, owed_to_em: _OWED, "
        "measured: _seal.measured ?? null };",
    ]
    script = "\n".join(lines) + "\n"
    assert_source_only(script)
    return script


def assert_source_only(script: str) -> None:
    """Raise ValueError when a finished script holds a step a source-only run forbids.

    The owed-list line is data, not a step, and is not scanned."""
    lines = script.split("\n")
    text = "\n".join(ln for ln in lines if not ln.startswith(_OWED_PREFIX)).replace("\\n", "\n")
    source, land = _SOURCE_HEADER in lines, _LAND_HEADER in lines
    found = [name for name in ("host_test_leg", "dispatch.test_leg") if name in text]
    for label, pattern in (("test or build invocation", _RUNNER), ("request to run tests", _RUN_TESTS_TEXT),
                           ("re-verify phase", _REVERIFY)):
        hit = pattern.search(text)
        if hit:
            found.append(f"{label} {hit.group(0)!r}")
    steps = text.count("_step('test')") + len(re.findall(r"step: ['\"]test['\"]", text))
    if steps > 1:
        found.append("a second test step")
    if steps and land:
        found.append("a test step in the land script")
    elif steps and not re.search(r'^const _EXACT = \["', text, re.MULTILINE):
        found.append("a test step with no exact list")
    if source and OP_TERMINAL_COMMIT in text:
        found.append("a terminal commit in the source script")
    if source and ("phase('Review" in text or "coordinator:code-reviewer" in text):
        found.append("a review call in the source script")
    if found:
        raise ValueError(f"source-only script holds a forbidden step: {'; '.join(found)}")


__all__ = ["assert_source_only", "compose_land", "compose_source", "land_script_rel"]
