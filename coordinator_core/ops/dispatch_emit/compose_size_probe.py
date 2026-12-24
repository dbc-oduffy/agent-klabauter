"""Probe: compose a bare relayed ask under production inputs and print each inlined component's bytes as JSON."""

from __future__ import annotations

import collections
import contextlib
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, ask_staged_prompts, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit import compose_size
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES, component_sizes
from coordinator_core.session import record_homes
from coordinator_core.warm.caller_context import resolve_caller_context

_STUB_BLITZ = dict(
    wrap_stage=lambda _t, **_k: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
    plan_blitz_text="stub",
)
_STUB_ROADMAP_TEXT = "export const meta = { name: 'rb', phases: [{ title: 'Synthesize', detail: 'x' }] };\nreturn {};"
_ASK = "Fix: a short engine-ask without context is refused as over the Workflow script cap."


def _compose(repo_root: str, ask: str = _ASK, **stubs) -> str:
    return ask_compose.compose_ask_script(
        repo_root=repo_root,
        prompt=ask,
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        script_path="x.mjs",
        ask_source="relayed",
        **stubs,
    )


def measure(repo_root: str) -> dict:
    plugin_root = resolve_caller_context().plugin_root
    assets = dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
    )
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    patched = machine_resolver.registry_get
    with (
        mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
        mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
        mock.patch.object(
            machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else patched(key)
        ),
        mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9),
    ):
        full = _compose(repo_root, **assets)
        no_blitz = _compose(repo_root, **_STUB_BLITZ, roadmap_blitz_text=assets["roadmap_blitz_text"])
        base = _compose(repo_root, **_STUB_BLITZ, roadmap_blitz_text=_STUB_ROADMAP_TEXT)
    size = lambda s: len(s.encode("utf-8"))
    pm_lines = [ln for ln in full.splitlines() if "pm_turns" in ln]
    parts = {
        "plan_blitz_stage": "x" * (size(full) - size(no_blitz)),
        "roadmap_blitz_stage": "x" * (size(no_blitz) - size(base)),
        "base_script": base,
    }
    return {
        "total": size(full),
        "cap": emit._WORKFLOW_SCRIPT_BYTE_CAP,
        "components": component_sizes(parts),
        "pm_turns_mention_lines": {"lines": len(pm_lines), "bytes": sum(size(ln) + 1 for ln in pm_lines)},
    }


PAIRED_ASK = "Fix: a short engine-ask without context is refused as over the Workflow script cap. " * 14
PAIRED_CONTEXT = ("docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md")


def shape_delta(left: str, right: str) -> dict:
    """Totals of two composed scripts, their byte delta, and the lines that differ ranked by size via `component_sizes`."""
    import difflib

    a, b = left.splitlines(), right.splitlines()
    parts: dict[str, str] = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            parts[f"left[{i1}:{i2}]->right[{j1}:{j2}]"] = "\n".join(a[i1:i2] + b[j1:j2])
    return {
        "left": len(left.encode("utf-8")),
        "right": len(right.encode("utf-8")),
        "delta": len(right.encode("utf-8")) - len(left.encode("utf-8")),
        "differing_components": component_sizes(parts)[:5],
    }


def measure_paired(repo_root: str, ask: str = PAIRED_ASK, context: tuple[str, ...] = PAIRED_CONTEXT) -> dict:
    """Compose a relayed ask with a brief carrying no context, then the same brief plus `context`; report totals and delta.

    The brief text is the same in both, so the delta is the context clause alone."""
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief, brief_decl_js

    plugin_root = resolve_caller_context().plugin_root
    assets = dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
    )
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    patched = machine_resolver.registry_get
    plain = EmBrief(text="Frame: the plan", source="inline", context=())
    with_ctx = EmBrief(text=plain.text, source="inline", context=tuple(context))
    with (
        mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
        mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
        mock.patch.object(
            machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else patched(key)
        ),
        mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9),
    ):
        bare = _compose(repo_root, ask, **assets)
        left = _compose(repo_root, ask, em_brief=plain, **assets)
        right = _compose(repo_root, ask, em_brief=with_ctx, **assets)
    out = shape_delta(left, right)
    out["bare_total"] = len(bare.encode("utf-8"))
    out["brief_framing_bytes"] = out["left"] - out["bare_total"]
    out["context_bytes"] = len(brief_decl_js(with_ctx).encode("utf-8")) - len(brief_decl_js(plain).encode("utf-8"))
    return out


def measure_inputs() -> dict:
    """Raw bytes of each compose input read from disk or state, and which one explains the bare-vs-context gap.

    Only the workflow assets grow between releases; the rest are fixed-size configs. The bare form carries
    no `_EM_BRIEF` prefix, so it is smaller than a context-list form by the brief framing alone."""
    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    plugin_root = resolve_caller_context().plugin_root
    size = lambda v: len((v if isinstance(v, str) else json.dumps(v, default=str)).encode("utf-8"))
    fragment, schemas = _load_review_inputs("plan")
    plan_blitz = ask_plan_blitz.load_plan_blitz_text(plugin_root)
    roadmap = ask_roadmap.load_roadmap_blitz_text(plugin_root)
    inputs = {
        "plan-blitz.mjs (raw)": size(plan_blitz),
        "roadmap-blitz.mjs (raw)": size(roadmap),
        "review roster fragment": size(fragment),
        "review stage schemas": size(schemas),
        "plan_blitz_args": size(op._resolve_plan_blitz_args(None)),
    }
    return {
        "inputs": inputs,
        "asset_cap": ask_compose.STAGE_ASSET_BYTE_CAP,
        "growing_input": max(inputs, key=inputs.get),
        "bare_vs_context": "bare omits the _EM_BRIEF framing; see brief_framing_bytes in the paired measurement",
    }


_LITERAL_RE = re.compile(r"'(?:[^'\\\n]|\\.){40,}'|\"(?:[^\"\\\n]|\\.){40,}\"|`(?:[^`\\]|\\.){40,}`", re.S)


def repeated_literals(script: str, top: int = 20) -> list[dict]:
    """The `top` string literals of 40+ chars that occur more than once, ranked by bytes x count."""
    counts = collections.Counter(m.group(0) for m in _LITERAL_RE.finditer(script))
    rows = [
        {"bytes": len(lit.encode("utf-8")), "count": n, "total": len(lit.encode("utf-8")) * n, "head": lit[:80]}
        for lit, n in counts.items()
        if n > 1
    ]
    return sorted(rows, key=lambda r: (-r["total"], r["head"]))[:top]


def measure_headroom(repo_root: str) -> dict:
    """Raw ask and launcher-child (staged refire twin, slot unfilled) composed at default arguments with production assets.

    Reports totals, percent of `emit._WORKFLOW_SCRIPT_BYTE_CAP`, the `measure` component split and the top 20 repeated literals."""
    plugin_root = resolve_caller_context().plugin_root
    assets = dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
    )
    with mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9):
        raw = _compose(repo_root, **assets)
        twin = _compose(repo_root, launcher_child=True, **assets)
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    size = lambda s: len(s.encode("utf-8"))
    return {
        "raw_total": size(raw),
        "staged_refire_total": size(twin),
        "cap": cap,
        "raw_pct": round(100 * size(raw) / cap, 2),
        "staged_pct": round(100 * size(twin) / cap, 2),
        "components": measure(repo_root)["components"],
        "top_repeated_literals": repeated_literals(raw),
    }


_REFUSAL_RE = re.compile(r"(\d+) bytes(?:; largest inlined component (.+?) \((\d+) bytes\))?")
_ROADMAP_SIZING_REL = record_homes.home_rel("sizings") + "/probe-roadmap.yaml"


def parse_cap_refusal(text: str) -> dict:
    """`total` (and the largest inlined component, when named) out of a `compose_size.cap_refusal` message."""
    m = _REFUSAL_RE.search(text.split("byte cap:", 1)[-1])
    if m is None:
        raise ValueError(f"not a cap refusal: {text[:120]}")
    out = {"total": int(m.group(1)), "refused": True}
    if m.group(2):
        out["largest_component"] = {"name": m.group(2), "bytes": int(m.group(3))}
    return out


def compose_bytes(compose) -> dict:
    """Run `compose()` and report its bytes: `len(script.encode("utf-8"))`, or the total a cap refusal names."""
    try:
        script = compose()
    except ask_compose.AskComposeRefused as exc:
        return parse_cap_refusal(str(exc))
    return {"total": len(ask_staged_prompts.deliver_script(script).encode("utf-8")), "refused": False}


def _roadmap_assets(plugin_root: str | None) -> dict:
    """The compose inputs dispatch.emit passes a roadmap ask, read from the installed plugin."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    fragment, schemas = _load_review_inputs("plan")
    return dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
        review_roster_fragment=fragment,
        review_stage_schemas=schemas,
        run_base_sha="a" * 40,
    )


@contextlib.contextmanager
def fixed_rag_state() -> Iterator[None]:
    """example-retrieval-repo reads as serving and healthy, whatever this box's server does.

    trap: a compose reads that state live. Served text takes the script over the runner cap and through the spill pass, unserved
    text stays just under it, so the same input composes to two sizes and two sets of staged prompts."""
    from coordinator_core.bash_guards import _rag_serving
    from coordinator_core.ops.dispatch_emit import rag_health

    with (
        mock.patch.object(_rag_serving, "serves_repo", lambda *_: True),
        mock.patch.object(_rag_serving, "rag_repo_key", lambda *_: "repos.probe"),
        mock.patch.object(rag_health, "repo_verdict", lambda *_, **__: None),
    ):
        yield


def compose_roadmap_in_run(repo_root: str, **extra: Any) -> str:
    """The in-run M+ roadmap ask with production assets, hoisting on and the live cap in force; pass `staged_out` for the staged shape dispatch.emit writes."""
    plugin_root = resolve_caller_context().plugin_root
    with (
        mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
        mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
        mock.patch.object(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS),
        fixed_rag_state(),
    ):
        return ask_compose.compose_ask_script(
            repo_root=repo_root, prompt="add a thing", sizing_rel=None,
            run_id="probe-2", session_id=None, in_run_commit=True, **{**_roadmap_assets(plugin_root), **extra},
        )


def measure_roadmap_fanout(repo_root: str) -> dict:
    """Standalone roadmap-fanout and in-run M+ re-fire composed with production assets and the real cap.

    The cap is left in force, so an over-cap variant reports the total its refusal names. Totals differ
    from the stub-asset ratchet; this answers which component grew."""
    import os
    from pathlib import Path

    import yaml

    from coordinator_core.temp_layout import managed_temp_dir

    plugin_root = resolve_caller_context().plugin_root
    assets = _roadmap_assets(plugin_root)
    doc = {
        "schema": "sizing-object", "name": "rm", "intent": "an XL job",
        "estimate": {"tshirt": "XL", "provisional": True}, "route": "roadmap",
        "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "probe"},
        "deliverable_id": "dlv-probe-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-02", "mode": "pm"}},
    }
    cwd = os.getcwd()
    with managed_temp_dir("compose-size-probe-") as tmp:
        sizing = Path(tmp) / _ROADMAP_SIZING_REL
        sizing.parent.mkdir(parents=True)
        sizing.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
        os.chdir(tmp)
        try:
            with (
                mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
                mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
            ):
                standalone = compose_bytes(
                    lambda: ask_compose.compose_ask_script(
                        repo_root=Path(tmp).as_posix(), prompt=None, sizing_rel=_ROADMAP_SIZING_REL,
                        run_id="probe-1", session_id=None, **assets,
                    )
                )
                in_run = compose_bytes(lambda: compose_roadmap_in_run(repo_root))
        finally:
            os.chdir(cwd)
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    ceiling = ASK_SCRIPT_CEILING_BYTES
    return {"cap": cap, "ceiling": ceiling, "standalone": standalone, "in_run": in_run}


_REFIRE_DEFAULTED_KWARGS = ("carried_notes", "prior_run_ids", "plan_blitz_args", "baton", "em_brief", "writes", "ask_source")


_REFIRE_PROBE_RUN_ID = "probe-sizing-refire"
_REPRODUCTION_TOLERANCE = 0.05
_POOL_LINE_BYTE_CAP = 4096


def _utf8(text: str) -> int:
    return len(text.encode("utf-8"))


def resume_byte_parts(repo_root: str, resumed_from: str | None, plan_blitz_text: str, with_state: int | None, without_state: int | None) -> dict:
    """Bytes per script part of a resume of `resumed_from`, from the run state the live resume reads on `repo_root`.

    `plan_blitz`, `authoring_constraints` and `ruling_clause` are the asset text each adds; `revise_notes` is the
    carried-notes brief block plus the checklist the notes and the predecessors' revise register rows render;
    `ledger_rows` is those register rows as JSON. `prior_run_carry` is the whole script growth the predecessor's
    state causes (`with_state - without_state`, None when either compose was refused without a total), and
    `prior_run_carry_other` that growth less `revise_notes`. `largest` names the biggest of the measured parts."""
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import run_notes
    from coordinator_core.ops.dispatch_emit.op import _live_carried_notes

    notes: list[dict] = []
    rows: list[dict] = []
    if resumed_from:
        notes = _live_carried_notes(Path(repo_root), _REFIRE_PROBE_RUN_ID, resumed_from)
        rows = ask_compose._revise_register_rows(repo_root, _REFIRE_PROBE_RUN_ID, (resumed_from,))
    parts = {
        "plan_blitz": _utf8(plan_blitz_text),
        "authoring_constraints": _utf8(ask_compose._authoring_constraints_part()),
        "ruling_clause": _utf8(ask_compose._KEEP_THE_ASK),
        "ledger_rows": _utf8(json.dumps(rows)),
        "revise_notes": _utf8(run_notes.brief_block(notes)) + _utf8(ask_compose._revise_checklist_js(notes, rows)),
    }
    carry = None if with_state is None or without_state is None else with_state - without_state
    out: dict = {"parts": parts, "carried_notes": len(notes), "revise_rows": len(rows), "prior_run_carry": carry}
    out["prior_run_carry_other"] = None if carry is None else carry - parts["revise_notes"]
    out["largest"] = max(parts, key=lambda k: parts[k])
    return out


def _mint_plan_blitz_args(repo_root: str, sizing_rel: str) -> dict | None:
    """The `plan_blitz_args` the real mint passes: `op._resolve_plan_blitz_args` for an M+ or roadmap sizing, else None."""
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit.op import _resolve_plan_blitz_args

    arm = ask_compose._known_arm(Path(repo_root).as_posix(), sizing_rel)
    if arm not in (ask_compose.ARM_M_PLUS, ask_compose.ARM_ROADMAP):
        return None
    return _resolve_plan_blitz_args((Path(repo_root) / sizing_rel).as_posix())


def _body_ranks(body: tuple | None) -> tuple[list[dict], dict[str, int]]:
    """`(components, by_source)` of one composed body: `ask_compose._body_components` ranks (largest first) and the `other body lines` pool's `pool_source` split in bytes. Empty when no body was composed."""
    if body is None:
        return [], {}
    b, description, phase_titles, chatty = body
    meta = ask_compose.with_fanout(
        ask_compose._emit._meta_block("warp-ask", description, phase_titles, chatty=chatty), ask_compose.composed_fanout(b)
    )
    prefix = compose_size.POOL_SOURCE_PREFIX
    ranks = ask_compose._body_components(meta, b)
    components = [{"name": n, "bytes": v} for n, v in ranks if not n.startswith(prefix)]
    by_source = {n[len(prefix):]: v for n, v in ranks if n.startswith(prefix)}
    return components, by_source


def _pool_top(body: tuple | None, n: int = 8) -> list[dict]:
    """The `n` largest lines of the `other body lines` pool, as `{source, bytes, head}`, naming the generator text of each."""
    if body is None:
        return []
    carried = tuple(head for _n, head in ask_compose._CARRIED_CONTEXT_COMPONENTS)
    lines = [ln for ln in body[0] if not ln.lstrip().startswith(carried) and len(ln) <= _POOL_LINE_BYTE_CAP]
    top = sorted(lines, key=lambda ln: -len(ln.encode("utf-8")))[:n]
    return [{"source": compose_size.pool_source(ln), "bytes": _utf8(ln), "head": ln.strip()[:70]} for ln in top]


def _bare_pool_bytes(plugin_root: str | None, repo_root: str) -> int | None:
    """Bytes of the `other body lines` pool of a bare prompt ask with no sizing, None when it cannot compose. An upper reference, not a like-for-like baseline: the bare arm pools sizing-scout intake lines a refire never composes."""
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    fragment, schemas = _load_review_inputs("plan")
    finished: list[tuple] = []
    real_finish = ask_compose._finish_script

    def finishing(b: list[str], manifest_rel: str, description: str, phase_titles: list[str], chatty: bool = False, *rest: Any, **kw: Any) -> str:
        finished.append((list(b), description, phase_titles, chatty))
        return real_finish(b, manifest_rel, description, phase_titles, chatty, *rest, **kw)

    with (
        mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
        mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
        mock.patch.object(ask_compose, "_finish_script", finishing),
        mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9),
    ):
        try:
            ask_compose.compose_ask_script(
                staged_out={},
                repo_root=Path(repo_root).as_posix(),
                prompt=_ASK,
                sizing_rel=None,
                run_id=_REFIRE_PROBE_RUN_ID,
                session_id=None,
                ask_source="relayed",
                in_run_commit=True,
                review_roster_fragment=fragment,
                review_stage_schemas=schemas,
                plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
                roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
            )
        except ask_compose.AskComposeRefused:
            return None
    if not finished:
        return None
    _components, by_source = _body_ranks(finished[-1])
    return sum(by_source.values())


def _script_starts(script: str | None) -> bool | None:
    """True when `node --check` accepts `script` as an async function body; None with no script or no `node`.

    invariant: the runner permits top-level `return`, `await` and the `export const meta` header, so the check wraps the body and drops `export`."""
    import os
    import shutil
    import subprocess
    import tempfile

    node = shutil.which("node")
    if script is None or node is None:
        return None
    fd, path = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("(async function () {\n" + script.replace("export const meta", "const meta", 1) + "\n});\n")
        try:
            done = subprocess.run(
                [node, "--check", path],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return None
        return done.returncode == 0
    finally:
        os.unlink(path)


def measure_sizing_refire(
    repo_root: str, sizing_rel: str, resumed_from: str | None = None, witness_bytes: int | None = None
) -> dict:
    """Compose `{sizing}` as a full-pass refire at the real `emit._WORKFLOW_SCRIPT_BYTE_CAP` with a staged-prompt sink.

    Reports `total_bytes` (the returned script, or the total a cap refusal names), `refused`, the `staged_*`
    counts and `floor`, the staging floor behind the returned script. `starts` is `node --check` of that delivered script
    (None when refused or without `node`); `components` and `by_source` rank the lifted-cap body (`_body_ranks`). Kwargs `dispatch.emit` derives
    from ask context that a probe cannot know stay at defaults and are named in `defaulted_kwargs`. Pure compose.

    `resumed_from` names the halted predecessor: its live carried notes and run ids reach the compose as `dispatch.emit`
    passes them, and `byte_parts` (`resume_byte_parts`) breaks the bound total down by script part.

    `witness_bytes` is a recorded over-cap total to reproduce: `witness` reports it against `last_floor_total_bytes`
    (the lifted-cap compose at the last overflow floor, the one a refusal reports) as `gap_bytes` and `reproduced`
    (within 5%). `pool_top` names the largest `other body lines` generators; `pool_bare_bytes` is the pool a bare ask
    composes with no sizing, so a pool near it is composer code and not what the plan inflated."""
    import time
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.dispatch_emit.op import _live_carried_notes

    plugin_root = resolve_caller_context().plugin_root
    fragment, schemas = _load_review_inputs("plan")
    assets = dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
        review_roster_fragment=fragment,
        review_stage_schemas=schemas,
    )
    state_kwargs: dict = {}
    blitz_args = _mint_plan_blitz_args(repo_root, sizing_rel)
    if blitz_args:
        state_kwargs["plan_blitz_args"] = blitz_args
    if resumed_from:
        state_kwargs = dict(
            state_kwargs,
            carried_notes=_live_carried_notes(Path(repo_root), _REFIRE_PROBE_RUN_ID, resumed_from),
            prior_run_ids=(resumed_from,),
        )

    original = ask_compose.stage_literal_runs

    real_finish = ask_compose._finish_script

    def run(force_floor: int | None = None, lift_cap: bool = False, no_state: bool = False) -> dict:
        staged: dict[str, str] = {}
        seen: list[int] = []
        finished: list[tuple] = []
        delivered: list[str] = []

        def finishing(b: list[str], manifest_rel: str, description: str, phase_titles: list[str], chatty: bool = False, *rest: Any, **kw: Any) -> str:
            finished.append((list(b), description, phase_titles, chatty))
            return real_finish(b, manifest_rel, description, phase_titles, chatty, *rest, **kw)

        def watching(js: str, name: str, stager: Any, **kw: Any) -> str:
            if force_floor is not None:
                kw["floor"] = force_floor
            seen.append(kw.get("floor", ask_staged_prompts.MIN_STAGE_BYTES))
            return original(js, name, stager, **kw)

        started = time.process_time()
        with (
            mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
            mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
            mock.patch.object(ask_compose, "stage_literal_runs", watching),
            mock.patch.object(ask_compose, "_finish_script", finishing),
            mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9 if lift_cap else emit._WORKFLOW_SCRIPT_BYTE_CAP),
        ):
            try:
                script = ask_compose.compose_ask_script(
                    staged_out=staged,
                    repo_root=Path(repo_root).as_posix(),
                    prompt=None,
                    sizing_rel=sizing_rel,
                    run_id=_REFIRE_PROBE_RUN_ID,
                    session_id=None,
                    in_run_commit=True,
                    **state_kwargs if not no_state else {},
                    **assets,
                )
                delivered.append(ask_staged_prompts.deliver_script(script))
                out = {"total_bytes": len(delivered[0].encode("utf-8")), "refused": False}
            except ask_compose.AskComposeRefused as exc:
                try:
                    out = {"total_bytes": parse_cap_refusal(str(exc))["total"], "refused": True}
                except ValueError:
                    out = {"total_bytes": None, "refused": True, "refusal": str(exc)[:160]}
        out["compose_ms"] = round((time.process_time() - started) * 1000)
        out["staged_count"] = len(staged)
        out["staged_bytes"] = sum(len(t.encode("utf-8")) for t in staged.values())
        out["floor"] = seen[-1] if seen else None
        out["_delivered"] = delivered[0] if delivered else None
        out["_body"] = finished[-1] if finished else None
        return out

    real = run()
    default_floor = run(force_floor=ask_staged_prompts.MIN_STAGE_BYTES, lift_cap=True)
    components, by_source = _body_ranks(default_floor["_body"])
    last_floor = ask_compose._OVERFLOW_STAGE_FLOORS[-1]
    last_floor_total = run(force_floor=last_floor, lift_cap=True)["total_bytes"]
    witness = None
    if witness_bytes is not None:
        gap = None if last_floor_total is None else witness_bytes - last_floor_total
        witness = {
            "bytes": witness_bytes,
            "gap_bytes": gap,
            "reproduced": gap is not None and abs(gap) <= witness_bytes * _REPRODUCTION_TOLERANCE,
        }
    byte_parts = None
    if resumed_from:
        bare = run(lift_cap=True, no_state=True)["total_bytes"]
        bound = real["total_bytes"] if not real["refused"] else run(lift_cap=True)["total_bytes"]
        byte_parts = resume_byte_parts(repo_root, resumed_from, assets["plan_blitz_text"], bound, bare)
    return {
        "byte_parts": byte_parts,
        "cap": emit._WORKFLOW_SCRIPT_BYTE_CAP,
        "total_bytes": real["total_bytes"],
        "refused": real["refused"],
        "staged_count": real["staged_count"],
        "staged_bytes": real["staged_bytes"],
        "floor": real["floor"],
        "compose_ms": real["compose_ms"],
        "default_floor_total_bytes": default_floor["total_bytes"],
        "starts": _script_starts(real["_delivered"]),
        "components": components,
        "by_source": by_source,
        "pool_top": _pool_top(default_floor["_body"]),
        "pool_bare_bytes": _bare_pool_bytes(plugin_root, repo_root),
        "last_floor_total_bytes": last_floor_total,
        "witness": witness,
        "defaulted_kwargs": [
            k
            for k in _REFIRE_DEFAULTED_KWARGS
            if not (resumed_from and k in ("carried_notes", "prior_run_ids"))
            and not (blitz_args and k == "plan_blitz_args")
        ],
    }


def measure_resume_mint(
    repo_root: str, sizing_rel: str, run_id: str = _REFIRE_PROBE_RUN_ID, plan_rel: str | None = None
) -> dict:
    """`{sizing}` composed as a halted run's resume script (`resume_script`, staged sink, mint `plan_blitz_args`) at the real cap.

    Reports `total_bytes`, `refused`, `headroom` (cap less total; None when refused without a total), `staged_count`
    and `resume_rows`, the ids `{plan_rel}`'s `resume-snapshot.json` hands the stage (empty with no plan or snapshot)."""
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import resume_snapshot
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    plugin_root = resolve_caller_context().plugin_root
    fragment, schemas = _load_review_inputs("plan")
    staged: dict[str, str] = {}
    with (
        mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
        mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
    ):
        try:
            script = ask_compose.compose_ask_script(
                staged_out=staged,
                repo_root=Path(repo_root).as_posix(),
                prompt=None,
                sizing_rel=sizing_rel,
                run_id=run_id,
                session_id=None,
                plan_blitz_args=_mint_plan_blitz_args(repo_root, sizing_rel),
                in_run_commit=True,
                resume_script=True,
                run_base_sha="a" * 40,
                review_roster_fragment=fragment,
                review_stage_schemas=schemas,
                roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
                plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
            )
            out: dict = {"total_bytes": len(ask_staged_prompts.deliver_script(script).encode("utf-8")), "refused": False}
        except ask_compose.AskComposeRefused as exc:
            try:
                out = {"total_bytes": parse_cap_refusal(str(exc))["total"], "refused": True}
            except ValueError:
                out = {"total_bytes": None, "refused": True, "refusal": str(exc)[:160]}
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    out["cap"] = cap
    out["headroom"] = None if out["total_bytes"] is None else cap - out["total_bytes"]
    out["staged_count"] = len(staged)
    snap = resume_snapshot.read(Path(repo_root), run_id, plan_rel) if plan_rel else None
    out["resume_rows"] = sorted(snap.resume_rows) if snap is not None else []
    return out


def flag_text(argv: list[str], flag: str) -> "str | None":
    """The token after `flag` in `argv`; None when the flag is absent, last, or followed by another flag."""
    if flag not in argv:
        return None
    i = argv.index(flag) + 1
    return argv[i] if i < len(argv) and not argv[i].startswith("--") else None


def measure_chain_hop(repo_root: str | None = None) -> dict:
    """Production m_plus chain-hop child (known sizing, `staged_out` sink, `launcher_child`, `chain_hop`, `in_run_commit`) composed with the plugin's real blitz texts, then bound.

    Reports `pre_bind_bytes`, `bound_bytes` (`len(bind_script_literals(script).encode("utf-8"))`, the figure
    `op._emit_script_file` checks against the cap), the staged sink size, `components` largest first
    (`ask_stage_budget.stage_bytes` of the bound script plus its inline literal runs) and the top 15 runs.
    The cap is lifted during compose so an over-cap child is measured, not refused."""
    import yaml

    from coordinator_core.benchmarks.ask_script_bytes_probe import _template_runs, inline_literal_runs
    from coordinator_core.ops.dispatch_emit import ask_stage_budget as asb
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import bind_script_literals
    from coordinator_core.temp_layout import managed_temp_dir
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    plugin_root = resolve_caller_context().plugin_root
    plan_blitz = ask_plan_blitz.load_plan_blitz_text(plugin_root)
    roadmap_blitz = ask_roadmap.load_roadmap_blitz_text(plugin_root)
    fragment, schemas = _load_review_inputs("plan")
    sizing_rel = record_homes.home_rel("sizings") + "/probe-chain-hop.yaml"
    doc = {"estimate": {"tshirt": "M"}, "route": "plan", "status": "routed", "intent": "chain-hop probe"}
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    patched = machine_resolver.registry_get
    with managed_temp_dir("compose-size-probe-") as tmp:
        sizing = Path(tmp) / sizing_rel
        sizing.parent.mkdir(parents=True)
        sizing.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
        sink: dict = {}
        with (
            mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
            mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
            mock.patch.object(
                machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else patched(key)
            ),
            mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9),
        ):
            arm = ask_compose._known_arm(Path(tmp).as_posix(), sizing_rel)
            script = ask_compose.compose_ask_script(
                repo_root=Path(tmp).as_posix(), prompt=None, sizing_rel=sizing_rel, run_id="probe-chain-1",
                session_id=None, script_path="scratch/warp/probe.mjs", plan_blitz_text=plan_blitz,
                roadmap_blitz_text=roadmap_blitz, staged_out=sink, launcher_child=True, chain_hop=True,
                in_run_commit=True, review_roster_fragment=fragment, review_stage_schemas=schemas,
                run_base_sha="a" * 40,
            )
    bound = bind_script_literals(script)
    size = lambda s: len(s.encode("utf-8"))
    wrapped = asb.stage_texts(plan_blitz_text=plan_blitz, roadmap_text=roadmap_blitz)
    stages = asb.stage_bytes(bound, wrapped)
    runs = inline_literal_runs(bound, wrapped, top=10**9)
    parts = {f"stage:{k}": "x" * v for k, v in stages.items() if k != "core" and v}
    parts["inline_literal_runs"] = "x" * sum(int(r["bytes"]) for r in runs)
    parts["core_other"] = "x" * max(0, stages["core"] - size(parts["inline_literal_runs"]))
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    return {
        "arm": arm,
        "cap": cap,
        "ceiling": ASK_SCRIPT_CEILING_BYTES,
        "pre_bind_bytes": size(script),
        "bound_bytes": size(bound),
        "over_cap": size(bound) > cap,
        "sink_files": len(sink),
        "sink_bytes": sum(size(v) for v in sink.values()),
        "components": component_sizes(parts),
        "top_inline_literal_runs": runs[:15],
        "template_literals": _template_runs(bound),
    }


def runner_scope_accepts(bound_bytes: int, headless: bool) -> tuple[bool, int]:
    """Whether a script of `bound_bytes` is admitted under the headless or Workflow-tool scope, with the tool cap judged against."""
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    return (True if headless else bound_bytes <= cap), cap


_ADA_ROADMAP_DOC = {
    "schema": "sizing-object", "name": "ada", "intent": "an XL job",
    "estimate": {"tshirt": "XL", "provisional": True}, "route": "roadmap",
    "detents": [], "fork": None, "xl_exit": None, "status": "sized",
    "premise": {"provenance": "not-applicable", "evidence": "probe"},
    "deliverable_id": "dlv-probe-abc123", "interaction_mode": "pm",
    "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-02", "mode": "pm"}},
}


def measure_ada_launcher_child(fixture_dir: str) -> dict:
    """The Ada `launcher_child` carry composed unbound and sizing-bound, each judged under both runner scopes.

    `unbound` is the carry as deferred (no sizing); `bound` is the roadmap-arm re-emit, bound through
    `_bind_chain_carry` and restored by `_prepare_chain_carry`, composed under the scope the prepared
    `headless_runner` sets. Bytes are `len(bind_script_literals(script).encode("utf-8"))`; the cap is lifted
    during compose and acceptance is judged against the real cap afterwards."""
    import json
    import shutil
    from pathlib import Path

    import yaml

    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import bind_script_literals
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.temp_layout import managed_temp_dir

    fixture = Path(fixture_dir)
    carry = json.loads(next(fixture.glob("*.carry.json")).read_text(encoding="utf-8"))
    brief_rel = carry["ask_brief_file"]
    plugin_root = resolve_caller_context().plugin_root
    plan_blitz = ask_plan_blitz.load_plan_blitz_text(plugin_root)
    roadmap_blitz = ask_roadmap.load_roadmap_blitz_text(plugin_root)
    fragment, schemas = _load_review_inputs("plan")
    sizing_rel = _ROADMAP_SIZING_REL
    owner, carry_id = "ask-20261203T210713-8b6792", "defer-5e0d6b6dae07"
    size = lambda text: len(text.encode("utf-8"))

    with managed_temp_dir("compose-size-probe-") as tmp:
        root = Path(tmp)
        brief = root / brief_rel
        brief.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(next(fixture.glob("*.md")), brief)
        sizing = root / sizing_rel
        sizing.parent.mkdir(parents=True, exist_ok=True)
        sizing.write_text(yaml.safe_dump(_ADA_ROADMAP_DOC), encoding="utf-8", newline="\n")
        (Path(record_homes.home_dir(str(root), "warp")) / owner).mkdir(parents=True)

        def compose(prepared: dict, sizing_arg: str | None) -> tuple[str, str | None]:
            em_brief = EmBrief(text=brief.read_text(encoding="utf-8"), source=prepared["ask_brief_file"], context=())
            token = emit._HEADLESS_RUNNER.set(prepared.get("headless_runner") is True)
            try:
                with (
                    mock.patch.object(prompt_fragments, "HOIST_ENABLED", True),
                    mock.patch.dict("os.environ", {"CLAUDE_PLUGIN_ROOT": plugin_root or ""}),
                    mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9),
                ):
                    script = ask_compose.compose_ask_script(
                        repo_root=root.as_posix(), prompt=None if sizing_arg else _ASK, sizing_rel=sizing_arg,
                        run_id="probe-ada-1", session_id=None, script_path="scratch/warp/probe.mjs",
                        plan_blitz_text=plan_blitz, roadmap_blitz_text=roadmap_blitz, em_brief=em_brief,
                        staged_out={}, launcher_child=True, review_roster_fragment=fragment,
                        review_stage_schemas=schemas, run_base_sha="a" * 40,
                    )
                    arm = ask_compose._known_arm(root.as_posix(), sizing_arg)
            finally:
                emit._HEADLESS_RUNNER.reset(token)
            return bind_script_literals(script), arm

        unbound_script, _ = compose({**carry, "ask_brief_file": brief_rel}, None)
        unbound_bytes = size(unbound_script)
        tool_ok, tool_cap = runner_scope_accepts(unbound_bytes, False)
        unbound = {
            "bytes": unbound_bytes, "ceiling": ASK_SCRIPT_CEILING_BYTES, "tool_cap": tool_cap,
            "tool_accepted": tool_ok, "headless_accepted": runner_scope_accepts(unbound_bytes, True)[0],
        }

        params = {
            "target_root": root.as_posix(), "launcher_child": True, "ask_brief_file": brief_rel,
            "em_context_digest": carry.get("em_context_digest"), "headless_runner": True,
        }
        op._bind_chain_carry(params, {"run_id": owner, "fire_args": {"repoRoot": root.as_posix()}}, carry_id)
        prepared = op._prepare_chain_carry({"target_root": root.as_posix()}, {"id": carry_id, "owner": owner})
        headless = prepared.get("headless_runner") is True
        bound_script, arm = compose(prepared, sizing_rel)
        bound_bytes = size(bound_script)
        cap = None if headless else tool_cap
        bound = {
            "arm": arm, "bytes": bound_bytes, "headless_runner": headless, "cap": cap,
            "accepted": cap is None or bound_bytes <= cap, "tool_cap": tool_cap,
            "tool_accepted": runner_scope_accepts(bound_bytes, False)[0],
        }
    return {"unbound": unbound, "bound": bound}


def main() -> int:
    from pathlib import Path

    root = str(Path(ask_compose.__file__).resolve().parents[3])
    argv = sys.argv[1:]
    if "--sizing-refire" in argv:
        i = argv.index("--sizing-refire")
        if len(argv) < i + 3:
            print("usage: --sizing-refire <repo_root> <sizing_rel> [--resumed-from <run_id>] [--witness-bytes <n>]", file=sys.stderr)
            return 2
        prior = flag_text(argv[i:], "--resumed-from")
        witness = flag_text(argv[i:], "--witness-bytes")
        if witness and not witness.isdigit():
            print("--witness-bytes takes a non-negative integer byte count", file=sys.stderr)
            return 2
        print(json.dumps(measure_sizing_refire(argv[i + 1], argv[i + 2], prior, int(witness) if witness else None)))
        return 0
    if "--resume-mint" in argv:
        i = argv.index("--resume-mint")
        if len(argv) < i + 3:
            print("usage: --resume-mint <repo_root> <sizing_rel> [--run-id <id>] [--plan <plan_rel>]", file=sys.stderr)
            return 2
        print(json.dumps(measure_resume_mint(
            argv[i + 1], argv[i + 2], flag_text(argv, "--run-id") or _REFIRE_PROBE_RUN_ID, flag_text(argv, "--plan")
        )))
        return 0
    if "--ada-carry" in argv:
        fixture = flag_text(argv, "--ada-carry")
        if fixture is None:
            print("usage: --ada-carry <fixture dir>", file=sys.stderr)
            return 2
        print(json.dumps(measure_ada_launcher_child(fixture)))
        return 0
    if "--chain-hop" in argv:
        print(json.dumps(measure_chain_hop(root)))
        return 0
    if "--roadmap-fanout" in sys.argv[1:]:
        print(json.dumps(measure_roadmap_fanout(root)))
        return 0
    if "--headroom" in sys.argv[1:]:
        print(json.dumps(measure_headroom(root)))
        return 0
    print(json.dumps(measure(root)))
    paired = measure_paired(root)
    print(json.dumps(paired))
    print(json.dumps(measure_inputs()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
