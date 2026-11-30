"""
grind_stages — the queue-grind engine's stage library: one composer per
stage kind (§ Design § Stage library,
docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md's C5 row).

Purpose: each ``compose_*`` function is a pure function of its arguments
that returns the JS text of ONE ``agent(...)`` call -- prompt, options
object, everything -- for one row of the stage-library table (``triage``,
``refute-close``, ``fix``, ``verify`` in both its agent and op forms,
``commit``, and the drain's ``ledger-sweep``, which also writes the run record; the sizing
assemble rides the size scout's prompt and the ``undo`` rides the verify stage's, in a
reject mode of ``verify-op``). No
function here writes to disk, derives a graph, or schedules a batch --
``grind_compose.py`` (C7) is the sole caller that stitches these calls into
one script's edge interpreter.

This module owns the trap text every stage-kind prompt must carry:
- trap 2: only the committer stages -- every non-commit composer states the
  positive rule ("you do not stage; only the committer does") and never
  names the forbidden git verbs;
- trap 3: the grind's terminal commit composer carries one bare
  ``coordinator-invoke dispatch.land_run --params-file`` segment and the
  params block, never JSON typed by the agent; the review-fix committer never
  names a ``state/queue-grind/`` ledger in either path list;
- trap 4: the review-fix committer's prompt carries the -32004 reconcile clause
  (run ``reconcile_command`` once) and never retries blind;
- trap 5: the fix composer's prompt pre-checks its locked files for peer
  dirt (``PEER_DIRTY``) before doing any work;
- the triage schema carries the t-shirt size and tradeoff-statement fields
  the engine's size/tradeoff routing gate (DR-404 § Run authority) reads.

A call of a DoE-defined agent type takes its model from ``emit._AGENT_MODELS``
through ``emit.resolve_agent_model``, which refuses a run ``models`` override
that changes it. A general-purpose stage takes ``STAGE_MODELS`` (keyed by
stage), overridable per run by a ``models`` mapping.

Every prompt is a pure function of its arguments: no counters, no spend, no
wall-clock time read anywhere in this module. A run stamp, when a prompt
needs one, arrives as a caller-supplied argument -- this module never calls
``time.time()``/``datetime.now()`` itself.

Negative-spec: this module owns no graph traversal, no admission/budget
logic, no manifest handling, and no disk writes -- those are
``grind_compose.py`` (C7) and ``backlog_grind_assemble/grind_rows.py``'s
row verbs. It composes call text only.

Spec backlink: docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md
§ Design § Stage library, Tasks § C5.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Mapping, Optional, Sequence

from coordinator_core.bug_blitz.contract import (
    CLI_NAME as RUNNER_CLI_NAME,
    OUTCOME_FOREIGN_UNCOMMITTED,
    OUTCOMES as RUNNER_OUTCOMES,
    tests_record_rel,
)
from coordinator_core.contract.grind_vocab import (
    OP_RUNNER_AGENT_TYPE,
    TRIAGE_RECORD_FIELDS,
    TSHIRT_SIZES,
)
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASSEMBLE_SCHEMA,
    SCOUT_RETURN_CLAUSE,
    SCOUT_SCHEMA,
    SIZING_SCOUT_AGENT_TYPE,
    scout_assemble_flags_js,
)
from coordinator_core.ops.dispatch_emit.grind_commit_contract import (
    ALREADY_LANDED_KEY,
    DECISIONS_FLAG,
    DECLARED_FLAG,
    DECLARED_LEN_FLAG,
    DECLARED_SHA256_FLAG,
    HISTORICAL_RECORD_PREFIXES,
    IMAGE_VERB,
    QUEUE_FLAG,
    RECORD_FROM_TRANSCRIPT_FLAG,
    RECORD_OPEN_PREFIX,
    RECORD_CLOSE_PREFIX,
    RELAY_CORRUPT_HEAD,
    SWEEP_FLAG,
    UNLANDED_KEY,
)
from coordinator_core.ops.dispatch_emit.land_run_grind import CLOSE_REFUSED_KEY
from coordinator_core.ops.dispatch_emit.emit import (
    _AGENT_MODELS,
    _COMMIT_AGENT_TYPE,
    _INDETERMINATE_RECONCILE_CLAUSE,
    _INVOKE_LITERAL_CLAUSE,
    _TEST_AGENT_TYPE,
    _degrade_agent_type,
    resolve_agent_model,
)
from coordinator_core.ops.dispatch_emit.record_paths import evidence_rel
from coordinator_core.grind_triage.contract import CHECKPOINT_PERCENTS
from coordinator_core.ops.dispatch_emit.grind_admission import TOTAL_PER_OUTPUT_CENTI
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME, RECONCILE_CLAUSE
from coordinator_core.ops.dispatch_emit.agent_sidecar import sidecar_clause, sidecar_dir
from coordinator_core.ops.workflow_scaffold import _js_string_literal

#: Agent-reported stance of a row's ``pm_ruling`` on the tradeoff; routing reads it only
#: alongside an engine-read ruling.
RULING_ON_TRADEOFF = ("accepts", "rejects", "silent", "no-ruling")

#: ``OP_RUNNER_AGENT_TYPE`` (imported above) is the op-runner type: its spec runs
#: ``coordinator-invoke <op>`` and refuses any other command, so a call that also carries a
#: ``backlog-grind-assemble`` command (undo, drain) never rides it.
GENERAL_PURPOSE_AGENT_TYPE = "general-purpose"
COMMIT_AGENT_TYPE = _COMMIT_AGENT_TYPE
#: The routing verify judges a verdict and what the row cites, which the test-runner's role refuses
#: as review work; the premise-checker resolves citations against the tree and can run the ledger command.
ROUTING_VERIFY_AGENT_TYPE = "coordinator:premise-checker"

#: Routing-verify nodes whose pass or fail is seen next by a human or a central run, so a cheaper model
#: judges them; every other pre-fix verify node (fix, discard) stays on the premise-checker's pin.
#: The one named carve-out from that pin; ``resolve_agent_model`` still refuses a run override for the type.
ROUTING_VERIFY_HAND_BACK_NODES: frozenset[str] = frozenset({
    "verify-routing-universal",
    "verify-routing-doe-escalation",
    "verify-routing-direction-call",
    "verify-routing-malformed",
})
ROUTING_VERIFY_HAND_BACK_MODEL = _AGENT_MODELS[_TEST_AGENT_TYPE]

#: Stages that dispatch a DoE-defined agent type: their model is that type's
#: ``emit._AGENT_MODELS`` entry and no run ``models`` entry may change it.
STAGE_AGENT_TYPES: dict[str, str] = {
    "size": SIZING_SCOUT_AGENT_TYPE,
    "verify": _TEST_AGENT_TYPE,
    "verify-routing": ROUTING_VERIFY_AGENT_TYPE,
    "verify-op": OP_RUNNER_AGENT_TYPE,
    "commit": COMMIT_AGENT_TYPE,
}

#: The grind size scout's return: the shared scout fields plus its closing sizing chain's result.
SIZE_SCOUT_SCHEMA = {
    **SCOUT_SCHEMA,
    "properties": {
        **SCOUT_SCHEMA["properties"],
        **ASSEMBLE_SCHEMA["properties"],
        "reason": {"type": "string", "description": "the cause you ran no size-chain command; omit when you ran it"},
    },
}

_SIZE_RETRY_NOTE = (
    "\n\nYour previous reply carried no exit_code: you ran neither the size-chain command nor the "
    "fail command. Run the size-chain command now, and return its exit code as exit_code. If you "
    "cannot, run the fail command and return the same <why> as reason."
)

#: Model per stage. General-purpose stages carry their own default (a run's
#: ``models`` mapping overrides it); every other stage reads the engine's
#: agent-type table.
STAGE_MODELS: dict[str, str] = {
    "triage": "haiku",
    "refute-close": "sonnet",
    "fix": "sonnet",
    "adjudicate": "sonnet",
    # The drain runs `backlog-grind-assemble`, which the op-runner's spec refuses (it runs
    # `coordinator-invoke <op>` only), so it rides a general-purpose agent like the other grind-row legs.
    # Retypes the percent-encoded run record verbatim, piece by piece: fidelity, not speed.
    "ledger-sweep": "haiku",
    **{stage: _AGENT_MODELS[t] for stage, t in STAGE_AGENT_TYPES.items()},
}

_NO_STAGING_CLAUSE = (
    "You do not stage or commit anything. Only the committer stage does "
    "that."
)

#: Brief for a verify node that runs before any fix (routing verify). Its pass edge leads to a
#: fix, refute-close or hand-back, so the fix-on-disk question does not apply.
_ROUTING_VERIFY_CLAUSE = (
    "Judge the routing only: are the triage verdict and target right for this row? "
    "Read the row and what it cites. Report pass if both are right; report fail, "
    "with the reason, if either is wrong. Do not ask whether a fix landed and do not "
    "require any change on disk. You are read-only: do not edit any file. "
    + _NO_STAGING_CLAUSE
)

_COVERED_CLOSE_VERIFY_CLAUSE = (
    "If the row was closed as a dedupe (already covered by a wiki page or doc) or as a refuted/not-live "
    "defect, nothing is expected to have changed: an empty touched list, no diff and no commit are not "
    "grounds to reject. Judge instead whether the covering artifact the evidence cites exists at HEAD and "
    "states what the row claims, or whether the defect is truly not live; fail only if the artifact is "
    "missing or does not cover the claim."
)

_GREEN_RUN_PASSES_CLAUSE = (
    "A green targeted run of the named tests passes the row: a fix-plan gate such as `after APM ruling` "
    "with no `pm_ruling` recorded on the row is not a reason to fail a recoverable fix. Fail on a red or "
    "missing run, on a fix that does not do what the evidence names, or on a recorded `pm_ruling` that "
    "rejects the fix."
)

_COVERED_BY_CLAUSE = (
    " If the row's claim is already covered by an existing artifact (a wiki page, doc, code or test), "
    "report fail and set `covered_by` to that artifact as `path:line`; set `covered_by` for no other failure."
)

#: Brief for a routing verify at a node where a `dedupe` or `discard` verdict enters: a covering artifact
#: confirms the verdict, so it is never a fail.
_RETIRE_VERIFY_CLAUSE = (
    "Judge the retire verdict only: does the artifact the triage evidence cites exist at HEAD and state what "
    "the row claims? Read the row and that artifact. Report pass if it does; report fail, with the reason, "
    "only if the artifact is missing or does not cover the claim. If the evidence cites no artifact, judge "
    "whether the stated reason for retiring the row holds instead. Do not require any change on disk. "
    "You are read-only: do not edit any file. "
    + _NO_STAGING_CLAUSE
)

_COVERED_BY_LEDGER_CLAUSE = " When you set `covered_by`, pass `--verdict dedupe` in that command."

_TRIAGE_COVERED_CLAUSE = (
    "A row whose rule is already stated at HEAD gets a retire verdict (`discard`), never a fix verdict: "
    "cite the covering `path:line` in `evidence`. "
    "Never declare the row's own file (the lesson row you are triaging) as a target: a target is the "
    "artifact the rule belongs in. "
)

#: Routing-only: coverage anywhere at HEAD retires the row even when triage's target was wrong; an
#: uncovered row with a wrong target reroutes once via `right_home`.
_ROUTING_COVERED_ANYWHERE_CLAUSE = (
    " Search beyond triage's target: if ANY artifact at HEAD already states the rule, even one outside "
    "the declared target, report fail and set `covered_by` to it as `path:line`. If the target is wrong "
    "and nothing at HEAD covers the rule, report fail and set `right_home` to the correct file path; set "
    "`right_home` for no other failure."
)

_FIX_COVERED_CLAUSE = (
    "Before editing anything, if the row's rule is already stated at HEAD, edit nothing and run no close "
    "command: report outcome `done`, an empty `touched_files`, and `covered_by` as that artifact's `path:line`. "
)

_COVERED_BY_HEAD_CLAUSE = (
    " `covered_by` must cite an artifact committed at HEAD, never a file this row's fix touched or created: "
    "the fix's own edit is not prior coverage."
)

_ROUTING_VERIFY_RUNNER_CLAUSE = (
    " Run no tests: return `tests_record` as an empty string and `tests_outcome` as `nothing-to-run`."
)

_RETIRE_RERUN_CLAUSE = (
    " A row that names failing node ids is retired only while those tests pass at committed HEAD: run them "
    "only through "
)
_RETIRE_RERUN_TAIL = (
    " and return the record path as `tests_record`, its `outcome` as `tests_outcome` and its `failing_ids` as "
    "`tests_failing_ids`; any outcome but `passed` or `nothing-to-run` keeps the row open."
)

_JUDGE_AGAINST_HEAD_CLAUSE = (
    "If `git status --porcelain -- <path>` shows a file you are judging as "
    "modified, judge its `git show HEAD:<path>` content instead, because "
    "peers share this checkout."
)

#: A run anchored on its own clone (`WORK_ROOT`): no peer holds the tree the agent edits.
_JUDGE_IN_CLONE_CLAUSE = "Your clone holds only HEAD plus this run's edits: judge a file by its content there."

#: Run-clone expression `grind_compose` binds from the fire-time `args.work_root`; equal to `REPO_ROOT` when absent.
WORK_ROOT_JS = "WORK_ROOT"


SIDECAR_WORKFLOW = "grind"

#: Run key for a caller that supplies none; ``compose_grind_script`` always passes the run dir's name.
DEFAULT_RUN_KEY = "grind"


def _schema_opt(schema: dict) -> str:
    return f"schema: {json.dumps(schema, sort_keys=True)}"


def _agent_call(
    prompt: str,
    *,
    stage: str,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    agent_type: str,
    agent_type_host: Optional[str],
    effort: str,
    schema: dict,
    is_expr: bool = False,
    run_key: str = DEFAULT_RUN_KEY,
    carve_out_model: Optional[str] = None,
) -> str:
    """Compose one ``const ... = await agent(...)`` call's text. Shared by
    every ``compose_*`` function below -- the only thing that varies per
    stage kind is the prompt, the label, the agentType, the effort and the
    schema; the option-object shape and the literal model are identical
    everywhere (module docstring above).

    ``prompt`` is plain prompt TEXT by default, escaped here via
    ``_js_string_literal``. When a caller has already built a JS
    EXPRESSION that evaluates to the prompt at run time (``is_expr=True`` --
    ``_join_prompt_parts``'s output: static, escaped literal pieces
    concatenated with a live runtime expression via ``+``), it is emitted
    verbatim instead.

    A ``agent_type`` in ``emit._AGENT_MODELS`` takes that entry; a ``models``
    entry naming another model raises ``MalformedAgentOverrideError``. Any
    other type takes ``models[stage]`` when present, else ``STAGE_MODELS[stage]``;
    ``ValueError`` names a ``stage`` or a ``models`` key that ``STAGE_MODELS``
    lacks. ``carve_out_model`` names a model that replaces a pinned type's entry for this one call
    (``ROUTING_VERIFY_HAND_BACK_MODEL``); the type's pin still refuses a ``models`` override."""
    if stage not in STAGE_MODELS:
        raise ValueError(f"unknown stage {stage!r}; known: {sorted(STAGE_MODELS)}")
    if models:
        unknown = sorted(k for k in models if k not in STAGE_MODELS)
        if unknown:
            raise ValueError(f"unknown stage model key(s) {unknown}; known: {sorted(STAGE_MODELS)}")
    override = (models or {}).get(stage)
    if carve_out_model:
        resolve_agent_model(agent_type, override)  # called for its refusal of a run override; result unused
        model = carve_out_model
    elif agent_type in _AGENT_MODELS:
        model = resolve_agent_model(agent_type, override)
    else:
        model = override or STAGE_MODELS[stage]
    clause = sidecar_clause(sidecar_dir(SIDECAR_WORKFLOW, run_key, label))
    prompt_text = f"{prompt} + {_js_string_literal(clause)}" if is_expr else _js_string_literal(prompt + clause)
    return (
        "  await agent("
        f"{prompt_text}, "
        "{ "
        f"label: {_js_string_literal(label)}, "
        f"phase: {_js_string_literal(phase_title)}, "
        f"agentType: {_js_string_literal(_degrade_agent_type(agent_type, agent_type_host))}, "
        f"model: {_js_string_literal(model)}, "
        f"effort: {_js_string_literal(effort)}, "
        f"{_schema_opt(schema)} "
        "});"
    )


#: JS twin of `_shq_literal`: a single-quoted shell token, `'` as `'\\''`.
SHQ_JS = "const _shq = (s) => \"'\" + String(s).replace(/'/g, \"'\\\\''\") + \"'\";"


def _shq_literal(text: str) -> str:
    """One single-quoted shell token; spaces, backslashes and `'` survive."""
    return "'" + text.replace("'", "'\\''") + "'"


_EVIDENCE_APPEND_NOTE = (
    "Write that file before the command; if a stage already wrote it, append a "
    "section headed with your stage name and never truncate it. "
)


def _evidence_path_parts(
    profile: str, run_id_part: tuple[str, str], row_id_part: tuple[str, str], kind: str
) -> list[tuple[str, str]]:
    """Parts spelling the evidence path for ``--evidence-file``: the run id and
    row id parts sit inside the ``evidence_rel`` template."""
    head, rest = evidence_rel(profile, "\0", "\1", kind).split("\0")
    mid, tail = rest.split("\1")
    return [("lit", head), run_id_part, ("lit", mid), row_id_part, ("lit", tail)]


RUNNER_CMD = f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}}/bin/{RUNNER_CLI_NAME}"'

_FOREIGN_UNCOMMITTED_CLAUSE = (
    f"`{OUTCOME_FOREIGN_UNCOMMITTED}` means it is live at HEAD and passes only on another "
    "holder's uncommitted edits: never already-fixed; quote the record's `foreign_holders` "
    "in `evidence`."
)

_BASE_SHA_CLAUSE = (
    "A `passed` outcome, and any NOT_REPRODUCED or already-fixed verdict resting on it, quotes "
    "the record's `base_sha` in `evidence`: it names the commit the verdict judged."
)

#: Outcomes that force a verify `fail`; `passed` and `nothing-to-run` keep the agent verdict.
RUNNER_FAIL_OUTCOMES: tuple[str, ...] = tuple(
    o for o in RUNNER_OUTCOMES if o not in ("passed", "nothing-to-run")
)


def _runner_record_parts(
    profile: str, run_id_part: tuple[str, str], row_id_part: tuple[str, str]
) -> list[tuple[str, str]]:
    head, rest = tests_record_rel(profile, "\0", "\1").split("\0")
    mid, tail = rest.split("\1")
    return [("lit", head), run_id_part, ("lit", mid), row_id_part, ("lit", tail)]


def _runner_invocation_parts(
    *,
    profile: str,
    row_path_part: tuple[str, str],
    touched_parts: Sequence[tuple[str, str]],
    run_id_part: tuple[str, str],
    row_id_part: tuple[str, str],
    repo_root_js: str,
    committed_head: bool = False,
) -> list[tuple[str, str]]:
    """The one sanctioned test route: the runner runs only tests covering touched files,
    so it never trips the suite guards. Never a bare test command. ``committed_head``
    appends ``--committed-head``: judge committed HEAD with no uncommitted overlay."""
    return [
        ("lit", "`" + RUNNER_CMD + " --repo "),
        _shq_part(repo_root_js),
        ("lit", " --row "),
        row_path_part,
        ("lit", " --touched "),
        *touched_parts,
        ("lit", " --record "),
        *_runner_record_parts(profile, run_id_part, row_id_part),
        ("lit", " --committed-head`" if committed_head else "`"),
    ]


def _shq_part(js_expr: str) -> tuple[str, str]:
    """A prompt part that quotes the runtime path ``js_expr`` as one shell token."""
    return ("expr", f"_shq({js_expr})")


def _join_prompt_parts(parts: Sequence[tuple[str, str]]) -> str:
    """Build a JS EXPRESSION (string literal(s) concatenated with ``+``)
    that evaluates, at RUN time, to a full prompt -- letting a caller splice
    a live JS expression (e.g. ``row.declaredFiles.join(', ')``) between
    static text segments. Each part is ``("lit", text)`` (escaped through
    ``_js_string_literal``, the existing escaper) or ``("expr", js_expr)``
    (emitted verbatim, parenthesised). Runtime interpolation support for
    ``compose_fix_call``/``compose_verify_op_call``/
    ``compose_ledger_sweep_call`` -- fixes the break-class defect
    where a static per-row manifest path stood in for the live triage-
    declared/fixer-touched file list a real committer/undoer needs."""
    pieces: list[str] = []
    for kind, text in parts:
        if kind == "lit":
            if text:
                pieces.append(_js_string_literal(text))
        elif kind == "expr":
            pieces.append(f"({text})")
        else:
            raise ValueError(f"grind_stages._join_prompt_parts: unknown part kind {kind!r}")
    return " + ".join(pieces) if pieces else "''"


#: The bare name is not on an agent's PATH; name the settings-home shim.
ASSEMBLE_CMD = "${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/backlog-grind-assemble"

#: A dispatched agent inherits the firing session's cwd, which need not be the
#: emitted repo. `REPO_ROOT` is the script's fire-time `args.repo_root`.
_REPO_ANCHOR_PARTS: tuple[tuple[str, str], ...] = (
    ("lit", "Your repo is `"),
    ("expr", "REPO_ROOT"),
    ("lit", "`: `cd` there before any command and resolve every relative path against it. "),
)


def _repo_anchor_parts(repo_root_js: str) -> list[tuple[str, str]]:
    """`_REPO_ANCHOR_PARTS` over ``repo_root_js``: the worker's cwd is the run clone when a stage is anchored on it."""
    if repo_root_js == "REPO_ROOT":
        return list(_REPO_ANCHOR_PARTS)
    return [_REPO_ANCHOR_PARTS[0], ("expr", repo_root_js), _REPO_ANCHOR_PARTS[2]]


def _judge_parts(repo_root_js: str, before: str, after: str) -> list[tuple[str, str]]:
    """``before`` + the judge-against-HEAD clause + ``after``. Over a stage anchored on a run clone
    (``repo_root_js`` other than `REPO_ROOT`) the clause is picked at run time: the clone's own wording when
    the fire args supplied a clone, the shared-checkout wording when `WORK_ROOT` fell back to `REPO_ROOT`."""
    if repo_root_js == "REPO_ROOT":
        return [("lit", before + _JUDGE_AGAINST_HEAD_CLAUSE + after)]
    clause = (
        f"({repo_root_js} !== REPO_ROOT ? {_js_string_literal(_JUDGE_IN_CLONE_CLAUSE)}"
        f" : {_js_string_literal(_JUDGE_AGAINST_HEAD_CLAUSE)})"
    )
    return [("lit", before), ("expr", clause), ("lit", after)]


def _preamble_parts(preamble_expr: Optional[str], repo_root_js: str = "REPO_ROOT") -> list[tuple[str, str]]:
    """The run-wide posture block, as ``_join_prompt_parts`` parts
    prepended ahead of a stage's own prompt text -- a bare runtime
    expression (``PREAMBLE``, the const ``grind_compose.py`` declares ONCE
    when ``--preamble`` is given), never the literal text inlined here.
    Empty when ``preamble_expr`` is ``None``."""
    anchor = _repo_anchor_parts(repo_root_js)
    if not preamble_expr:
        return anchor
    return [("expr", preamble_expr), ("lit", "\n\n"), *anchor]


def _list_parts(files: Sequence[str], files_js: Optional[str]) -> list[tuple[str, str]]:
    if files_js:
        return [("expr", f"({files_js}).join(', ')")]
    return [("lit", ", ".join(files) if files else "(none)")]


def compose_triage_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    run_dir: str,
    profile: str = "",
    batch_id: str = "",
    triage_depth: str = "",
    verdicts: Sequence[str] = (),
    batch_id_js: Optional[str] = None,
    triage_depth_js: Optional[str] = None,
    rows_js: Optional[str] = None,
    script_path_js: Optional[str] = None,
    run_id_js: Optional[str] = None,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    repo_root_js: str = "REPO_ROOT",
    preamble_expr: Optional[str] = None,
    targeted_runner: bool = False,
) -> str:
    batch_id_part: tuple[str, str] = ("expr", batch_id_js) if batch_id_js else ("lit", batch_id)
    depth_part: tuple[str, str] = ("expr", triage_depth_js) if triage_depth_js else ("lit", triage_depth)
    rows_part: tuple[str, str] = ("expr", rows_js) if rows_js else ("lit", "[]")
    run_id_part: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
    parts: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        ("lit", "You are the triage stage. Your rows (row_id/path/digest) are: "),
        rows_part,
        ("lit", ". Run `" + ASSEMBLE_CMD + " grind-row check --manifest "),
        _shq_part(script_path_js) if script_path_js else ("lit", "<script>"),
        ("lit", " --batch "),
        batch_id_part,
        ("lit", " --repo-root "),
        _shq_part(repo_root_js),
        (
            "lit",
            "` first, and list any row it reports as `stale` "
            "or `vanished` in `stale` rather than skipping it silently. "
            "Return `row` as each row's row_id exactly as given above -- "
            "never its path -- e.g. {\"row\": \"row3\", \"verdict\": ...}. "
            "A row's `pm_ruling` field is a binding ruling, not context: read "
            "it before the body, follow it, and quote it in that row's "
            "`evidence`. When the ruling says to skip, keep parked, or names "
            "what unblocks the row, and that condition still holds, the verdict "
            "follows the ruling and the evidence says so -- never re-derive a "
            "fresh verdict from the body alone. "
            "For every remaining row, decide a verdict from exactly this "
            f"list, verbatim, and no other value: {sorted(verdicts)}. Cite the "
            "evidence for it, size the row XS through XXL with the evidence for "
            "that size, and write a fix plan. Set `has_tradeoff` to true only "
            "when the fix genuinely carries a tradeoff, and describe it in "
            "`tradeoff`; otherwise set `has_tradeoff` to false and leave "
            "`tradeoff` empty. "
            "Set `ruling_on_tradeoff` to `no-ruling` when the row carries no "
            "`pm_ruling`; otherwise `accepts`, `rejects`, or `silent` by whether "
            "that ruling accepts, rejects, or does not address the tradeoff you "
            "report. "
            "A row's `pm_ruling` field, when present, is a binding APM/PM ruling: "
            "read it before the row body, cite it in `evidence`, and never issue "
            "a fresh park or no-action verdict against it. If the ruled step "
            "cannot be done here, say so against the ruling. "
            + _TRIAGE_COVERED_CLAUSE +
            "Name every file your triage declares the row touches. Fill `items` "
            "({title, evidence, declared_files} each) only when the row lists "
            "several independent failures; leave it out otherwise. Failures that "
            "share one root cause stay one row: leave `items` out, and size the "
            "row by the depth of the fix, never by how many tests fail. As you finish "
            "each row, run `" + ASSEMBLE_CMD + " grind-row append --profile "
            f"{profile} --row-id <its row_id> --digest <its digest> --stage "
            "triage --verdict <its verdict> --outcome <its verdict> "
            "--evidence-file ",
        ),
        *_evidence_path_parts(profile, run_id_part, ("lit", "<its row_id>"), "verify"),
        (
            "lit",
            ". " + _EVIDENCE_APPEND_NOTE + "Then pass --run-stamp ",
        ),
        run_id_part,
        ("lit", " --repo-root "),
        _shq_part(repo_root_js),
        (
            "lit",
            "` immediately (idempotent under a retried agent -- an identical "
            "line already appended is not re-appended) and write the "
            f"per-batch triage record to {run_dir}/records/",
        ),
        batch_id_part,
        ("lit", ".json. Triage depth for this batch is '"),
        depth_part,
    ]
    if not targeted_runner:
        parts.extend(_judge_parts(repo_root_js, "'. ", " " + _NO_STAGING_CLAUSE))
    else:
        parts.append(("lit", "'. "))
        parts.append((
            "lit",
            "To learn whether a row's defect is already fixed, run its tests only through ",
        ))
        parts.extend(_runner_invocation_parts(
            profile=profile,
            row_path_part=("lit", "<its path>"),
            touched_parts=[("lit", "<its surface>")],
            run_id_part=run_id_part,
            row_id_part=("lit", "<its row_id>"),
            repo_root_js=repo_root_js,
            committed_head=True,
        ))
        parts.append((
            "lit",
            " and cite its `outcome` and, for `passed`, its `base_sha` in `evidence`: `passed` means the defect is "
            "already fixed at that sha; `failed` means it is live. Run no other test command. ",
        ))
        parts.extend(_judge_parts(repo_root_js, "", " " + _NO_STAGING_CLAUSE))
    row_schema = {
        "type": "object",
        "required": list(TRIAGE_RECORD_FIELDS) + ["has_tradeoff", "ruling_on_tradeoff"],
        "properties": {
            "row": {
                "type": "string",
                "description": "the row_id exactly as given in this batch's rows, never the row's path",
            },
            "verdict": {"type": "string", "enum": list(verdicts)},
            "evidence": {"type": "string"},
            "tshirt_size": {"type": "string", "enum": sorted(TSHIRT_SIZES)},
            "sizing_evidence": {"type": "string"},
            "has_tradeoff": {"type": "boolean"},
            "tradeoff": {"type": "string"},
            "ruling_on_tradeoff": {"type": "string", "enum": list(RULING_ON_TRADEOFF)},
            "declared_files": {"type": "array", "items": {"type": "string"}},
            "fix_plan": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["title"],
                    "properties": {
                        "title": {"type": "string"},
                        "evidence": {"type": "string"},
                        "declared_files": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
        },
    }
    schema = {
        "type": "object",
        "required": ["rows"],
        "properties": {
            "rows": {"type": "array", "items": row_schema},
            "stale": {"type": "array", "items": {"type": "string"}},
        },
    }
    return _agent_call(
        _join_prompt_parts(parts),
        stage="triage",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema=schema,
        is_expr=True,
    )


def compose_refute_close_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    profile: str = "",
    profile_dir: str = "",
    profile_dir_js: Optional[str] = None,
    proposals_js: Optional[str] = None,
    run_id_js: Optional[str] = None,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    repo_root_js: str = "REPO_ROOT",
    preamble_expr: Optional[str] = None,
) -> str:
    proposals_part: tuple[str, str] = ("expr", proposals_js) if proposals_js else ("lit", "[]")
    profile_dir_part: tuple[str, str] = _shq_part(profile_dir_js) if profile_dir_js else ("lit", _shq_literal(profile_dir))
    run_id_part: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
    parts: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        ("lit", "You are the refute-close stage. Your close proposals (row_id/path/digest/evidence/origin) are: "),
        proposals_part,
        (
            "lit",
            ". For each one, actively try to refute it -- look for evidence the "
            "row is not actually resolved. For every proposal that survives "
            "that attempt, run `" + ASSEMBLE_CMD + " grind-row close --profile-dir ",
        ),
        profile_dir_part,
        (
            "lit",
            f" --profile {profile} --row <its path> --digest "
            "<its digest> --verdict refute-close --evidence-file ",
        ),
        *_evidence_path_parts(profile, run_id_part, ("lit", "<its row_id>"), "verify"),
        (
            "lit",
            ". " + _EVIDENCE_APPEND_NOTE + "Then pass --closed-by refute-close --run-stamp ",
        ),
        run_id_part,
        ("lit", " --repo-root "),
        _shq_part(repo_root_js),
        (
            "lit",
            "`, and report the `{old,new}` path pair it prints as that "
            "row's `new_path`. If `backlog-grind-assemble grind-row close` exits 3 (digest mismatch "
            "-- the row changed since the manifest was emitted), put that "
            "row's id in `stale` instead. Report every proposal you refuted "
            "along with why, and never run `backlog-grind-assemble grind-row close` for one of "
            "those. In every one of `confirmed`/`refuted`/`stale`, return `row` "
            "as the row_id exactly as given in the proposals above, never the "
            "row's path -- e.g. {\"row\": \"row3\", \"new_path\": \"archive/2026-09/row3.yaml\"}. "
            "Each proposal also carries its own `origin` -- where it came from -- "
            "for your own reference; it does not change how you judge it. ",
        ),
        *_judge_parts(repo_root_js, "", " " + _NO_STAGING_CLAUSE),
    ]
    schema = {
        "type": "object",
        "required": ["confirmed", "refuted"],
        "properties": {
            "confirmed": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["row", "new_path"],
                    "properties": {
                        "row": {
                            "type": "string",
                            "description": "the row_id exactly as given in the proposals above, never the row's path",
                        },
                        "new_path": {"type": "string"},
                    },
                },
            },
            "refuted": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["row", "reason"],
                    "properties": {
                        "row": {
                            "type": "string",
                            "description": "the row_id exactly as given in the proposals above, never the row's path",
                        },
                        "reason": {"type": "string"},
                    },
                },
            },
            "stale": {"type": "array", "items": {"type": "string"}},
        },
    }
    return _agent_call(
        _join_prompt_parts(parts),
        stage="refute-close",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="medium",
        schema=schema,
        is_expr=True,
    )


def compose_size_call(
    *,
    label: str,
    phase_title: str,
    row_js: str,
    evidence_js: str,
    fix_plan_js: str,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    repo_root_js: str = "REPO_ROOT",
    preamble_expr: Optional[str] = None,
    models: Optional[Mapping[str, str]] = None,
    retry_js: Optional[str] = None,
) -> str:
    """One sizing-scout call for one backlog row. ``retry_js``, when given, is a JS boolean
    expression that appends the re-dispatch note to the prompt. ``row_js`` evaluates at run
    time to ``{row_id, path, digest}``; ``evidence_js`` and ``fix_plan_js`` to
    strings. The prompt never carries triage's size verdict. The scout's last
    act is the row's sizing-assemble chain (``SIZE_ASSEMBLE_JS``'s
    ``_sizeChainTemplate``/``_sizeAssembleWhen`` must be in scope), whose exit
    code it returns beside its sizing fields."""
    parts: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        (
            "lit",
            "Size the work of resolving one backlog row, afresh. Judge first; "
            "write no file except through your closing command. \"The ask\" is "
            "resolving this one row. The row (row_id/path/digest) is: ",
        ),
        ("expr", f"JSON.stringify({row_js})"),
        ("lit", ". Triage's evidence on it: "),
        ("expr", evidence_js),
        ("lit", ". Triage's fix plan: "),
        ("expr", fix_plan_js),
        (
            "lit",
            ". " + SCOUT_RETURN_CLAUSE + " Name the row's path in premise_evidence, so "
            "the sizing records the row it came from. ",
        ),
        *_judge_parts(repo_root_js, "", " " + _NO_STAGING_CLAUSE + " Your closing act, once your fields are settled: "),
        ("expr", "_sizeAssembleWhen()"),
        (
            "lit",
            " the one command below as ONE Bash call, replacing each <field> with your own value "
            "(the quotes around it stay; an embedded ' is written '\\''), <name> being lowercase "
            "kebab-case ([a-z0-9-] only):\n\n",
        ),
        ("expr", f"_sizeChainTemplate({row_js})"),
        (
            "lit",
            "\n\nAdd --jtbd-unclear after its ` --` when jtbd_unclear is true and "
            "--well-trodden-step-change when well_trodden_step_change is true. Return its exit code "
            "as exit_code, its stdout verbatim as stdout and its stderr as stderr. Do not edit, "
            "retry or repair it. When you run no command, run this once instead, replacing <why> with the "
            "cause (the quotes around it stay; an embedded ' is written '\\''), return that cause as reason and "
            "return no exit_code:\n\n",
        ),
        ("expr", f"_sizeFailTemplate({row_js})"),
    ]
    if retry_js:
        parts.append(("expr", f"({retry_js} ? {_js_string_literal(_SIZE_RETRY_NOTE)} : '')"))
    return _agent_call(
        _join_prompt_parts(parts),
        stage="size",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=SIZING_SCOUT_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="medium",
        schema=SIZE_SCOUT_SCHEMA,
        is_expr=True,
    )


#: Needs `_shq`, `REPO_ROOT`, `PROFILE_NAME`, `RUN_ID` in scope; `_sizeChainTemplate` and
#: `_sizeAssembleWhen` also read `_sizingPathFor`, `_TSHIRT_ORDER`, `PLAN_WEIGHT_FLOOR_RANK`,
#: `SIZE_FIX_TARGET` and `ROUTING`, at call time. sizing-assemble has no --repo-root, so its --write
#: path is absolute; `sizingPath` stays repo-relative elsewhere. Every `const _size*` stays one line:
#: the integration test lifts them by pattern. The chain is one `grind-row size-chain` command: the
#: superseded-predecessor skip, the assemble/baton/mark steps and the fixed sizing-assemble flags live
#: in the verb, so the prompt carries no shell construct.
SIZE_ASSEMBLE_JS = (
    "const _sizeChainCmd = (scouted, row, sizingPath) => "
    + _js_string_literal(ASSEMBLE_CMD + " grind-row size-chain")
    + " + ' --profile ' + _shq(PROFILE_NAME) + ' --row-id ' + _shq(row.row_id)"
    " + ' --digest ' + _shq(row.digest) + ' --sizing ' + _shq(sizingPath)"
    " + ' --run-stamp ' + _shq(RUN_ID) + ' --repo-root ' + _shq(REPO_ROOT) + ' --'"
    + scout_assemble_flags_js("scouted", "_shq")
    + ";\n"
    "const _SIZE_SLOTS = { tshirt: '<tshirt>', intent: '<intent>', name: '<name>', premise_provenance: '<premise_provenance>',"
    " premise_evidence: '<premise_evidence>', exit_criterion: '<exit_criterion>' };\n"
    "const _sizeChainTemplate = (row) => _sizeChainCmd(_SIZE_SLOTS, row, _sizingPathFor('<name>', row.row_id));\n"
    "const _sizeFailTemplate = (row) => "
    + _js_string_literal(ASSEMBLE_CMD + " grind-row size-fail")
    + " + ' --profile ' + _shq(PROFILE_NAME) + ' --row-id ' + _shq(row.row_id)"
    " + ' --digest ' + _shq(row.digest) + ' --run-stamp ' + _shq(RUN_ID)"
    " + ' --repo-root ' + _shq(REPO_ROOT) + ' --reason ' + \"'<why>'\";\n"
    "const _sizeAssembleWhen = () => (SIZE_FIX_TARGET && ROUTING[SIZE_FIX_TARGET])"
    " ? 'Only when your tshirt is ' + _TSHIRT_ORDER.slice(PLAN_WEIGHT_FLOOR_RANK).join(', ') + ' (plan weight or larger), run'"
    " : 'Run';"
)


def _image_command_parts(
    phase: str,
    paths_expr: str,
    run_id_part: tuple[str, str],
    row_id_part: tuple[str, str],
    repo_root_js: str,
) -> list[tuple[str, str]]:
    """The fenced `grind-row image` command recording a row's `phase` blobs over the JS array `paths_expr`."""
    return [
        ("lit", f"```\n{ASSEMBLE_CMD} grind-row {IMAGE_VERB} --phase {phase} --run-id "),
        run_id_part,
        ("lit", " --row-id "),
        row_id_part,
        ("lit", " --paths-urlenc '"),
        ("expr", f"encodeURIComponent(JSON.stringify({{paths: {paths_expr}}})).replace(/'/g, '%27')"),
        ("lit", "' --repo-root "),
        _shq_part(repo_root_js),
        ("lit", "\n```"),
    ]


def _declared_delete_clause_parts(
    run_id_part: tuple[str, str], row_id_part: tuple[str, str]
) -> list[tuple[str, str]]:
    """The declared-delete marker clause as prompt parts, empty while the channel is dormant.

    The clause text comes from ``brief_clause`` so the grind route and the execute-plan route
    cannot drift; sentinels stand in for the run and row ids so each can be a runtime JS expression.
    """
    from coordinator_core.bash_guards import _declared_delete_license as lic
    guard = sys.modules.get("coordinator_core.bash_guards.block_subagent_destructive_action")
    if not getattr(guard, "_DECLARED_DELETE_CHANNEL_LIVE", lic.DECLARED_DELETE_CHANNEL_LIVE):
        return []
    run_s, row_s = "@@RUN@@", "@@ROW@@"
    parts: list[tuple[str, str]] = [("lit", " ")]
    for chunk in re.split("(" + run_s + "|" + row_s + ")", lic.brief_clause(run_s, row_s)):
        if chunk == run_s:
            parts.append(run_id_part)
        elif chunk == row_s:
            parts.append(row_id_part)
        elif chunk:
            parts.append(("lit", chunk))
    return parts


def compose_fix_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    row_id: str = "",
    row_id_js: Optional[str] = None,
    locked_files: Sequence[str] = (),
    locked_files_js: Optional[str] = None,
    feedback_js: Optional[str] = None,
    close_note_js: Optional[str] = None,
    refute_note_js: Optional[str] = None,
    ruling_note_js: Optional[str] = None,
    profile: str = "",
    profile_dir_js: Optional[str] = None,
    row_path_js: Optional[str] = None,
    digest_js: Optional[str] = None,
    run_id_js: Optional[str] = None,
    repo_root_js: str = "REPO_ROOT",
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    preamble_expr: Optional[str] = None,
    targeted_runner: bool = False,
) -> str:
    """`fix` (general-purpose, sonnet, high). Holds the lock on its files
    plus `ledger:<row-id>`. Pre-checks its locked files for peer dirt
    (trap 5, `PEER_DIRTY`) before doing any work. Returns
    `NEEDS_WIDER_SCOPE` with the extra files, or `NEEDS_PLAN` (engine-mapped
    to `baton`), or a non-empty tradeoff statement (engine-mapped to
    `needs-judgment`). Otherwise fixes, tests, reports every file it
    touched AND created, and runs `backlog-grind-assemble grind-row close` when they pass,
    reporting the `{old,new}` path pair it prints as `close_result`.

    ``locked_files_js``/``row_id_js``/``feedback_js`` name JS expressions
    (a row's runtime triage-declared-files array, its own id, and -- on a
    verify-failure retry -- the verifier's own reason) to interpolate at
    RUN time instead of the static ``locked_files``/``row_id`` -- letting
    ONE composed call site serve every row, with real, live-declared lock
    keys rather than a static approximation (§ Design § Stage library,
    "Fix locks cover the TRIAGE-DECLARED files"), and the verifier's
    feedback fed back on a retry (DR-404: fail routes back to FIX with
    feedback, never a blind re-verify). ``refute_note_js`` names a JS
    expression that, on a row revived after a refute-close refutation,
    evaluates to a clause stating the refuter judged the defect live at
    HEAD and gives the refuter's own reason verbatim (design item 2,
    docs/plans/2026-09-22-port-the-remaining-bug-backlog-grind-les.md)."""
    row_id_part: tuple[str, str] = ("expr", row_id_js) if row_id_js else ("lit", row_id)
    fix_run_id_part: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
    tail = (
        "] plus `ledger:"
    )
    parts: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        ("lit", "You are the fix stage for row "),
        row_id_part,
        ("lit", ". You hold the lock on ["),
    ]
    parts.extend(_list_parts(locked_files, locked_files_js))
    parts.append(("lit", tail))
    parts.append(row_id_part)
    parts.append(("lit", "`. Before doing any work, first run this exactly as written, as ONE Bash call:\n"))
    parts.extend(_image_command_parts(
        "pre",
        locked_files_js or json.dumps(list(locked_files)),
        fix_run_id_part,
        row_id_part,
        repo_root_js,
    ))
    parts.append(
        (
            "lit",
            "\nA row without images lands only files no peer holds. Then "
            "pre-check every locked file for peer dirt -- if a locked file has "
            "changed under you since the lock was acquired, stop and report "
            "PEER_DIRTY rather than fixing over it. If the fix needs files "
            "beyond your locked set, stop and report NEEDS_WIDER_SCOPE with the "
            "extra files, and take no other action. If the fix needs a plan "
            "before it can proceed, report NEEDS_PLAN. Set `has_tradeoff` to "
            "true only when your fix genuinely carries a tradeoff triage did "
            "not catch, and describe it in `tradeoff`. Choosing a test-side "
            "or code-side fix within the locked files is your call: name the "
            "reason in your report and never set `has_tradeoff` for it; otherwise set "
            "`has_tradeoff` to false and leave `tradeoff` empty. "
            "Set `ruling_on_tradeoff` to `no-ruling` when the row carries no "
            "`pm_ruling`; otherwise `accepts`, `rejects`, or `silent` by whether "
            "that ruling accepts, rejects, or does not address the tradeoff you "
            "report. "
            "Never write the published mirror (any publish destination) or "
            "`publish.mirrors.*` config for an engine-subject row: both are out "
            "of bounds, and a fix that needs them is NEEDS_WIDER_SCOPE. "
            "Never write a historical record -- any path under "
            + ", ".join(f"`{p}`" for p in HISTORICAL_RECORD_PREFIXES)
            + ": a fix that needs one is NEEDS_WIDER_SCOPE. "
            "Every write stays inside the repo root; a fix that needs a file outside it "
            "(a sibling repo, an absolute path, a `..` escape) is NEEDS_WIDER_SCOPE, never a write. "
            + _FIX_COVERED_CLAUSE +
            "Otherwise, fix the row, "
            + ("" if targeted_runner else "run its tests, ")
            + "report every file you touched and every file you created -- "
            "paths inside this repo relative to the repo root, any file outside it "
            "by its absolute path -- and "
            "before any close, run the same image command with `--phase post` and one "
            "`--path <file>` per locked file (edited or not) and per file you created, in place of "
            "`--paths-urlenc`; a pre image with no post image drops that path; "
            "when they pass and `has_tradeoff` is false run `" + ASSEMBLE_CMD + " grind-row close --profile-dir ",
        )
    )
    _manifest_stale_note = (
        " If `backlog-grind-assemble grind-row close` exits 3 (digest mismatch -- the row changed "
        "since the manifest was emitted), report MANIFEST_STALE and stop."
    )
    parts.append(_shq_part(profile_dir_js) if profile_dir_js else ("lit", "<profile dir>"))
    parts.append(("lit", f" --profile {profile} --row "))
    parts.append(("expr", row_path_js) if row_path_js else ("lit", "<row path>"))
    parts.append(("lit", " --digest "))
    parts.append(("expr", digest_js) if digest_js else ("lit", "<row digest>"))
    parts.append(("lit", " --verdict fix --evidence-file "))
    parts.extend(_evidence_path_parts(profile, fix_run_id_part, row_id_part, "done"))
    parts.append((
        "lit",
        ", written before the command; pass --closed-by fix --run-stamp ",
    ))
    parts.append(fix_run_id_part)
    parts.append(("lit", " --repo-root "))
    parts.append(_shq_part(repo_root_js))
    parts.append((
        "lit",
        "`, reporting the `{{old,new}}` path pair it prints as "
        f"`close_result`.{_manifest_stale_note} When `has_tradeoff` is true, "
        "do not run `backlog-grind-assemble grind-row close`: the row must stay "
        "at its path for the adjudicator, and a subagent cannot edit a row once "
        "it is archived. Exception: when the row carries a `pm_ruling` and "
        "`ruling_on_tradeoff` is `accepts`, run that close command.",
    ))
    if targeted_runner:
        parts.append(("lit", " Run the row's tests only through "))
        parts.extend(_runner_invocation_parts(
            profile=profile,
            row_path_part=("expr", row_path_js) if row_path_js else ("lit", "<row path>"),
            touched_parts=[("lit", "<every file you touched>")],
            run_id_part=fix_run_id_part,
            row_id_part=row_id_part,
            repo_root_js=repo_root_js,
        ))
        parts.append((
            "lit",
            " -- never any other test command. The tests pass when its `outcome` is `passed` "
            "or `nothing-to-run`; on any other outcome they do not pass, so do not close the row. "
            + _FOREIGN_UNCOMMITTED_CLAUSE
            + " "
            + _BASE_SHA_CLAUSE
            + " Before reporting NOT_REPRODUCED, run it again with the same arguments and "
            "`--committed-head` (judges committed HEAD, no uncommitted file counts): report "
            "NOT_REPRODUCED only when that `outcome` is `passed`; `failed` means the defect is "
            "live at HEAD, so fix it.",
        ))
    if feedback_js:
        parts.append(("expr", feedback_js))
    if close_note_js:
        parts.append(("expr", close_note_js))
    if refute_note_js:
        parts.append(("expr", refute_note_js))
    if ruling_note_js:
        parts.append(("expr", ruling_note_js))
    parts.extend(_declared_delete_clause_parts(fix_run_id_part, row_id_part))
    parts.extend(_judge_parts(repo_root_js, " ", " " + _NO_STAGING_CLAUSE))
    schema = {
        "type": "object",
        "required": ["outcome", "has_tradeoff", "ruling_on_tradeoff"],
        "properties": {
            "outcome": {
                "type": "string",
                "enum": [
                    "done",
                    "NEEDS_WIDER_SCOPE",
                    "PEER_DIRTY",
                    "NOT_REPRODUCED",
                    "NEEDS_PLAN",
                    "MANIFEST_STALE",
                ],
            },
            "extra_files": {"type": "array", "items": {"type": "string"}},
            "touched_files": {"type": "array", "items": {"type": "string"}},
            "created_files": {"type": "array", "items": {"type": "string"}},
            "close_result": {
                "type": "object",
                "properties": {"old": {"type": "string"}, "new": {"type": "string"}},
            },
            "has_tradeoff": {"type": "boolean"},
            "tradeoff": {"type": "string"},
            "ruling_on_tradeoff": {"type": "string", "enum": list(RULING_ON_TRADEOFF)},
            "covered_by": {"type": "string"},
        },
    }
    return _agent_call(
        _join_prompt_parts(parts),
        stage="fix",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="medium",
        schema=schema,
        is_expr=True,
    )


def compose_verify_agent_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    row_id_js: Optional[str] = None,
    row_path_js: Optional[str] = None,
    touched_files_js: Optional[str] = None,
    evidence_js: Optional[str] = None,
    fix_plan_js: Optional[str] = None,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    preamble_expr: Optional[str] = None,
    targeted_runner: bool = False,
    profile: str = "",
    run_id_js: Optional[str] = None,
    repo_root_js: str = "REPO_ROOT",
    final_js: Optional[str] = None,
    undo_paths_js: Optional[str] = None,
    routing: bool = False,
    digest_js: Optional[str] = None,
    hand_back: bool = False,
    retire: bool = False,
) -> str:
    """The `verify` agent call. ``retire`` (routing only) is the node a `dedupe`/`discard` verdict enters: the
    brief asks only whether the cited artifact exists and covers the claim, and carries no report-fail-on-covered
    clause. With ``digest_js`` the verifier records every `fail` -- the check, what it
    expected, what it saw -- as a ledger line and returns the same text as `reason`. With ``undo_paths_js`` (and ``final_js``) the verifier also runs the undo
    op on the row's final verification when its own verdict is `fail`, and returns the result as `undo`.
    ``routing`` swaps the post-fix brief for the routing brief (no fix has run: judge the triage verdict and
    target, require nothing on disk, no undo) and dispatches ``ROUTING_VERIFY_AGENT_TYPE``; its reply may
    carry ``covered_by`` (``path:line``), the structured "already covered" outcome. ``hand_back`` (routing only)
    runs the call on ``ROUTING_VERIFY_HAND_BACK_MODEL`` instead of the agent type's pinned model."""
    head: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        ("lit", "You are the verify stage for row "),
        ("expr", row_id_js) if row_id_js else ("lit", "<row id>"),
        ("lit", " at "),
        ("expr", row_path_js) if row_path_js else ("lit", "<row path>"),
    ]
    parts: list[tuple[str, str]] = [
        ("lit", ". The fixer touched: ["),
    ]
    parts.extend(_list_parts((), touched_files_js))
    parts.append(("lit", "]. Triage evidence: "))
    parts.append(("expr", evidence_js) if evidence_js else ("lit", "(none)"))
    parts.append(("lit", ". The fix plan was: "))
    parts.append(("expr", fix_plan_js) if fix_plan_js else ("lit", "(none)"))
    parts.append(
        (
            "lit",
            ". Try to reject the fix you are handed -- "
            "look for a way it fails, not a reason to wave it through. You are "
            "read-only apart from running the named tests: do not edit any "
            "file. Report pass only if your attempt to reject it failed. "
            + _NO_STAGING_CLAUSE,
        )
    )
    parts.append(("lit", " " + _COVERED_CLOSE_VERIFY_CLAUSE + " " + _GREEN_RUN_PASSES_CLAUSE))
    fail_record: list[tuple[str, str]] = []
    if digest_js:
        row_id_part_fr: tuple[str, str] = ("expr", row_id_js) if row_id_js else ("lit", "<row id>")
        run_id_part_fr: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
        fail_record = [
            (
                "lit",
                " When your outcome is fail, write the failing check, what it expected and what you saw "
                "to the evidence file below (append a section if it exists), return that text as `reason`, "
                "and run `" + ASSEMBLE_CMD + f" grind-row append --profile {profile} --row-id ",
            ),
            row_id_part_fr,
            ("lit", " --digest "),
            ("expr", digest_js),
            ("lit", " --stage verify --verdict fail --outcome fail --evidence-file "),
            *_evidence_path_parts(profile, run_id_part_fr, row_id_part_fr, "verify"),
            ("lit", " --run-stamp "),
            run_id_part_fr,
            ("lit", " --repo-root "),
            _shq_part(repo_root_js),
            ("lit", "`."),
        ]
        if routing and not retire:
            fail_record.append(("lit", _COVERED_BY_LEDGER_CLAUSE))
    schema = {
        "type": "object",
        "required": ["outcome"],
        "properties": {
            "outcome": {"type": "string", "enum": ["pass", "fail"]},
            "reason": {"type": "string"},
        },
    }
    if targeted_runner:
        row_id_part: tuple[str, str] = ("expr", row_id_js) if row_id_js else ("lit", "<row id>")
        parts.append(("lit", " Before judging, run the row's tests only through "))
        parts.extend(_runner_invocation_parts(
            profile=profile,
            row_path_part=("expr", row_path_js) if row_path_js else ("lit", "<row path>"),
            touched_parts=[("expr", f"({touched_files_js}).map(_shq).join(' ')")]
            if touched_files_js else [("lit", "<the touched files>")],
            run_id_part=("expr", run_id_js) if run_id_js else ("lit", "<run-id>"),
            row_id_part=row_id_part,
            repo_root_js=repo_root_js,
        ))
        parts.append((
            "lit",
            " -- never any other test command -- and return the record path as `tests_record` and "
            "the record's `outcome` as `tests_outcome`, with its `failing_ids` as `tests_failing_ids`.",
        ))
        schema["required"] = ["outcome", "tests_record", "tests_outcome"]
        schema["properties"]["tests_record"] = {"type": "string"}
        schema["properties"]["tests_outcome"] = {"type": "string", "enum": list(RUNNER_OUTCOMES)}
        schema["properties"]["tests_failing_ids"] = {"type": "array", "items": {"type": "string"}}
    if undo_paths_js and not routing:
        fail_when = (
            "When your outcome is fail"
            + (
                ", or the tests' `outcome` is neither `passed` nor `nothing-to-run`,"
                if targeted_runner
                else ","
            )
        )
        parts.append(_undo_fold_clause(
            final_js=final_js or "false",
            condition=[("lit", fail_when)],
            paths_js=undo_paths_js,
            repo_root_js=repo_root_js,
        ))
        schema["properties"]["undo"] = _UNDO_SCHEMA
    if routing:
        parts = [
            ("lit", ". No fix has run for this row and none is expected. Triage evidence: "),
            ("expr", evidence_js) if evidence_js else ("lit", "(none)"),
            (
                "lit",
                ". " + (
                    _RETIRE_VERIFY_CLAUSE if retire
                    else _ROUTING_VERIFY_CLAUSE + _COVERED_BY_CLAUSE + _ROUTING_COVERED_ANYWHERE_CLAUSE
                ),
            ),
        ]
        if targeted_runner and retire:
            parts.append(("lit", _RETIRE_RERUN_CLAUSE))
            parts.extend(_runner_invocation_parts(
                profile=profile,
                row_path_part=("expr", row_path_js) if row_path_js else ("lit", "<row path>"),
                touched_parts=[("lit", "<the row's surface>")],
                run_id_part=("expr", run_id_js) if run_id_js else ("lit", "<run-id>"),
                row_id_part=row_id_part,
                repo_root_js=repo_root_js,
                committed_head=True,
            ))
            parts.append(("lit", _RETIRE_RERUN_TAIL))
        elif targeted_runner:
            parts.append(("lit", _ROUTING_VERIFY_RUNNER_CLAUSE))
    else:
        parts.append(("lit", _COVERED_BY_CLAUSE + _COVERED_BY_HEAD_CLAUSE))
    schema["properties"]["covered_by"] = {"type": "string"}
    if routing and not retire:
        schema["properties"]["right_home"] = {"type": "string"}
    parts = [*head, *parts, *fail_record]
    return _agent_call(
        _join_prompt_parts(parts),
        stage="verify-routing" if routing else "verify",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=ROUTING_VERIFY_AGENT_TYPE if routing else _TEST_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="medium",
        schema=schema,
        is_expr=True,
        carve_out_model=ROUTING_VERIFY_HAND_BACK_MODEL if routing and hand_back else None,
    )


def compose_verify_routing_batch_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    rows_js: str,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    preamble_expr: Optional[str] = None,
    targeted_runner: bool = False,
    profile: str = "",
    run_id_js: Optional[str] = None,
    repo_root_js: str = "REPO_ROOT",
    hand_back: bool = False,
    retire: bool = False,
) -> str:
    """The routing `verify` call for one brief kind over many rows. ``rows_js`` is a JS expression for an array
    of row objects carrying ``rowId``, ``path``, ``evidence``, ``fixPlan`` and ``digest``; the reply is
    ``{verdicts: [{row_id, outcome, reason, covered_by?, right_home?}]}``, one entry per row. ``hand_back`` and
    ``retire`` carry the per-row call's model pin and brief: ``hand_back`` runs on
    ``ROUTING_VERIFY_HAND_BACK_MODEL``; ``retire`` judges only that the cited artifact covers the claim and
    never sets ``right_home``. With ``profile`` the verifier records each `fail` as a ledger line for that row."""
    run_id_part: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
    row_lines = (
        f"({rows_js}).map(r => JSON.stringify({{row_id: r.rowId, path: r.path, evidence: r.evidence, "
        "fixPlan: r.fixPlan, digest: r.digest})).join('\\n')"
    )
    parts: list[tuple[str, str]] = [
        *_preamble_parts(preamble_expr, repo_root_js),
        (
            "lit",
            "You are the routing verify stage for a batch of rows. No fix has run for any of them and none is "
            "expected. Each line below is one row as JSON (row_id, path, triage evidence, fix plan, digest). "
            "Judge every row independently and return exactly one verdict per row, keyed by its `row_id` "
            "verbatim. ",
        ),
        (
            "lit",
            (
                _RETIRE_VERIFY_CLAUSE if retire
                else _ROUTING_VERIFY_CLAUSE + _COVERED_BY_CLAUSE + _ROUTING_COVERED_ANYWHERE_CLAUSE
            ),
        ),
    ]
    item_props: dict = {
        "row_id": {"type": "string", "description": "the row_id exactly as given on its line"},
        "outcome": {"type": "string", "enum": ["pass", "fail"]},
        "reason": {"type": "string"},
        "covered_by": {"type": "string"},
    }
    item_required = ["row_id", "outcome", "reason"]
    if not retire:
        item_props["right_home"] = {"type": "string"}
    if targeted_runner and retire:
        parts.append(("lit", _RETIRE_RERUN_CLAUSE))
        parts.extend(_runner_invocation_parts(
            profile=profile,
            row_path_part=("lit", "<row path>"),
            touched_parts=[("lit", "<the row's surface>")],
            run_id_part=run_id_part,
            row_id_part=("lit", "<row_id>"),
            repo_root_js=repo_root_js,
            committed_head=True,
        ))
        parts.append(("lit", _RETIRE_RERUN_TAIL + " Return them on that row's verdict."))
        item_required += ["tests_record", "tests_outcome"]
        item_props["tests_record"] = {"type": "string"}
        item_props["tests_outcome"] = {"type": "string", "enum": list(RUNNER_OUTCOMES)}
        item_props["tests_failing_ids"] = {"type": "array", "items": {"type": "string"}}
    elif targeted_runner:
        parts.append(("lit", _ROUTING_VERIFY_RUNNER_CLAUSE))
    if profile:
        parts.extend([
            (
                "lit",
                " For each row whose outcome is fail, write the failing check, what it expected and what you saw "
                "to that row's evidence file below (append a section if it exists), return that text as its "
                "`reason`, and run `" + ASSEMBLE_CMD + f" grind-row append --profile {profile} --row-id <row_id> "
                "--digest <digest> --stage verify --verdict fail --outcome fail --evidence-file ",
            ),
            *_evidence_path_parts(profile, run_id_part, ("lit", "<row_id>"), "verify"),
            ("lit", " --run-stamp "),
            run_id_part,
            ("lit", " --repo-root "),
            _shq_part(repo_root_js),
            ("lit", "`, with that row's own values for the angle-bracket fields."),
        ])
        if not retire:
            parts.append(("lit", _COVERED_BY_LEDGER_CLAUSE))
    parts.append(("lit", "\n\nRows:\n"))
    parts.append(("expr", row_lines))
    schema = {
        "type": "object",
        "required": ["verdicts"],
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {"type": "object", "required": item_required, "properties": item_props},
            },
        },
    }
    return _agent_call(
        _join_prompt_parts(parts),
        stage="verify-routing",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=ROUTING_VERIFY_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="medium",
        schema=schema,
        is_expr=True,
        carve_out_model=ROUTING_VERIFY_HAND_BACK_MODEL if hand_back else None,
    )


def _verify_op_record_parts(
    *, profile: str, row_id_js: str, row_path_js: str, digest_js: str,
    run_id_js: Optional[str], repo_root_js: str,
) -> list[tuple[str, str]]:
    """The ledger-append clause of an op-mode verify: one `grind-row append --stage verify` per row,
    verdict from the same failing-row rule `_verifyCall` applies to the op's output."""
    row_id_part: tuple[str, str] = ("expr", row_id_js)
    run_id_part: tuple[str, str] = ("expr", run_id_js) if run_id_js else ("lit", "<run-id>")
    return [
        ("lit", " Then record this row once: it passes on exit 0, or when `failing_ids` is a non-empty list "
                "naming neither `"),
        ("expr", row_id_js),
        ("lit", "` nor `"),
        ("expr", row_path_js),
        ("lit", "`; else it fails. Write the output JSON verbatim to the --evidence-file path, then run `"
                + ASSEMBLE_CMD + f" grind-row append --profile {profile} --row-id "),
        row_id_part,
        ("lit", " --digest "),
        ("expr", digest_js),
        ("lit", " --stage verify --verdict <pass|fail> --outcome <pass|fail> --evidence-file "),
        *_evidence_path_parts(profile, run_id_part, row_id_part, "verify"),
        ("lit", " --run-stamp "),
        run_id_part,
        ("lit", " --repo-root "),
        _shq_part(repo_root_js),
        ("lit", "`."),
    ]


def compose_verify_op_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    run_dir: str,
    op: str = "",
    op_js: Optional[str] = None,
    batch_id: str = "",
    batch_id_js: Optional[str] = None,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    row_id_js: Optional[str] = None,
    row_path_js: Optional[str] = None,
    final_js: Optional[str] = None,
    undo_paths_js: Optional[str] = None,
    repo_root_js: str = "REPO_ROOT",
    reject_paths_js: Optional[str] = None,
    reject_reason_js: Optional[str] = None,
    digest_js: Optional[str] = None,
    profile: str = "",
    run_id_js: Optional[str] = None,
) -> str:
    """The `verify-op` op-runner call. With ``digest_js`` (plus ``row_id_js``/``row_path_js``) the runner
    also appends the row's verify verdict, pass or fail, to the row ledger through `grind-row append`.
    The batch-level exit code and the failing-row rule are the script's ``_verifyCall`` twin. With ``undo_paths_js`` (and ``row_id_js``/``row_path_js``/
    ``final_js``) the runner also runs the undo op on the row's final verification when the batch
    fails that row, and returns its result as `undo`; the failing-row rule twins the script's
    ``_pass`` in ``_verifyCall``.

    With ``reject_paths_js`` the call is the reject mode: the composer already rejected the row, so
    the runner skips the verify op and runs only `grind-row undo` over that runtime paths expression
    (``reject_reason_js`` is an optional runtime expression naming why), returning `undo`."""
    if reject_paths_js:
        reject_parts: list[tuple[str, str]] = [
            *_repo_anchor_parts(repo_root_js),
            ("lit", "This row is rejected. Skip the verify op: do not run it. "),
        ]
        if reject_reason_js:
            reject_parts += [("lit", "Reason: "), ("expr", reject_reason_js), ("lit", ". ")]
        reject_parts += [
            ("lit", "Run this exactly as written, as ONE Bash call:\n"),
            *_undo_command_parts(reject_paths_js, repo_root_js),
            (
                "lit",
                "\nReturn its result as `undo`: outcome `undone` when it exits 0, else `undo-failed` with "
                "the verbatim stderr in `reason`. " + _NO_STAGING_CLAUSE,
            ),
        ]
        return _agent_call(
            _join_prompt_parts(reject_parts),
            stage="verify-op",
            models=models,
            label=label,
            phase_title=phase_title,
            agent_type=GENERAL_PURPOSE_AGENT_TYPE,
            agent_type_host=agent_type_host,
            run_key=run_key,
            effort="low",
            is_expr=True,
            schema={"type": "object", "required": ["undo"], "properties": {"undo": _UNDO_SCHEMA}},
        )
    op_part: tuple[str, str] = ("expr", op_js) if op_js else ("lit", op)
    batch_id_part: tuple[str, str] = ("expr", batch_id_js) if batch_id_js else ("lit", batch_id)
    parts: list[tuple[str, str]] = [
        ("lit", "Run `coordinator-invoke "),
        op_part,
        ("lit", f" --params-file {run_dir}/records/"),
        batch_id_part,
        (
            "lit",
            ".json` and return its JSON output "
            "verbatim. Exit 0 means the batch passes. A non-zero exit means the "
            "JSON output names the failing row ids -- return it unchanged "
            "either way; do not summarize or reinterpret it. " + _NO_STAGING_CLAUSE,
        ),
    ]
    if digest_js and row_id_js and row_path_js:
        parts.extend(_verify_op_record_parts(
            profile=profile, row_id_js=row_id_js, row_path_js=row_path_js, digest_js=digest_js,
            run_id_js=run_id_js, repo_root_js=repo_root_js,
        ))
    schema = {
        "type": "object",
        "required": ["exit_code", "output"],
        "properties": {
            "exit_code": {"type": "integer"},
            "output": {"type": "object"},
        },
    }
    if undo_paths_js:
        parts.append(_undo_fold_clause(
            final_js=final_js or "false",
            condition=[
                ("lit", "When the exit code is non-zero, unless the output's `failing_ids` is a non-empty list naming neither `"),
                ("expr", row_id_js or "''"),
                ("lit", "` nor `"),
                ("expr", row_path_js or "''"),
                ("lit", "`,"),
            ],
            paths_js=undo_paths_js,
            repo_root_js=repo_root_js,
        ))
        schema["properties"]["undo"] = _UNDO_SCHEMA
    return _agent_call(
        _join_prompt_parts(parts),
        stage="verify-op",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE if undo_paths_js else OP_RUNNER_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        is_expr=True,
        schema=schema,
    )


_COMMIT_SCHEMA = {
    "type": "object",
    "required": ["outcome"],
    "properties": {
        "outcome": {"type": "string", "enum": ["committed", "commit-failed"]},
        "sha": {"type": "string"},
        "reason": {"type": "string"},
    },
}

#: The committer's sanctioned route (agents/git-commit-agent.md, shape 1). `--repo` is
#: the only anchor `ceremony.commit_v2` honours; omitted, the commit resolves the
#: dispatching session's cwd -- a sibling repo when that session has hopped.
_COMMIT_TAIL_PARTS: tuple[tuple[str, str], ...] = (
    (
        "lit",
        " Then commit via `\"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}"
        "/bin/coordinator-invoke\" ceremony.commit_v2 --repo ",
    ),
    _shq_part("REPO_ROOT"),
    (
        "lit",
        " '{\"paths\":[...],\"deleted_paths\":[...],\"message\":\"<subject>\",\"drop_ignored\":true}'` -- the only committer route. Raw `git commit` "
        "is refused by the block-subagent-commit guard and is NOT a route."
        + _INVOKE_LITERAL_CLAUSE
        + " `drop_ignored` drops gitignored scratch paths from the list and commits the rest; "
        "put any `dropped_ignored` paths the result names in `reason`."
        " " + _INDETERMINATE_RECONCILE_CLAUSE
        + " When an indeterminate reply carries no reconcile_command, read `git log` and "
        "`git status` before anything else -- never retry blind."
        " On commit-failed, put the verbatim refusal or the divergence you found in `reason`.",
    ),
)


def _compose_commit_agent_call(
    parts: list[tuple[str, str]],
    *,
    label: str,
    phase_title: str,
    agent_type_host: Optional[str],
    models: Optional[Mapping[str, str]] = None,
    schema: Optional[dict] = None,
    run_key: str = DEFAULT_RUN_KEY,
) -> str:
    return _agent_call(
        _join_prompt_parts(parts),
        stage="commit",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=COMMIT_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema=schema or _COMMIT_SCHEMA,
        is_expr=True,
    )


_TERMINAL_COMMIT_SCHEMA = {
    "type": "object",
    "required": ["committed"],
    "properties": {
        "committed": {"type": "boolean"},
        "sha": {"type": ["string", "null"]},
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "outcome": {"type": "string"},
                    "sha": {"type": ["string", "null"]},
                },
            },
        },
        "dropped": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "path": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        "error": {"type": ["string", "null"]},
        "refused": {"type": ["string", "null"]},
        ALREADY_LANDED_KEY: {"type": ["boolean", "null"]},
        UNLANDED_KEY: {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        CLOSE_REFUSED_KEY: {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}


def compose_grind_terminal_commit_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    params_file_js: str,
    params_js: str,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    run_id_js: str = "RUN_ID",
    repo_root_js: str = "REPO_ROOT",
) -> str:
    """The grind's one terminal `commit` (`coordinator:git-commit-agent`, haiku, low): runs
    `grind-row prewrite-commit-params` (the rows' fix-path records only), then
    `dispatch.land_run --params-file <path>`, and returns the land_run reply verbatim.

    Trap: the land_run command stays one bare `coordinator-invoke` segment, which is all the
    `block_subagent_commit` run-token leg admits. The params ride in the prompt's fenced block;
    the SubagentStart leg writes the params file from it before the agent's first tool call, so
    the prompt never asks the agent to write it. Command 1 stays only because the fix-path
    records are a second job that leg cannot do; its own params write is an idempotent repeat.
    The agent types only the forward-slash file path, never JSON. ``params_file_js`` and ``params_js`` name JS
    expressions evaluated at RUN time."""
    parts: list[tuple[str, str]] = [
        *_REPO_ANCHOR_PARTS,
        (
            "lit",
            "This is a queue grind's one terminal commit stage. Run exactly these two commands, in "
            "order, each as its own Bash call: no `cd &&`, no wrapper, no env prefix, no edit to "
            f"either. `{OP_NAME}` derives the paths from the grind's finished rows, so no "
            "`paths` array is owed.\n\n"
            "Command 1, which records the rows' fix-path files (the engine already wrote the params file):\n```\n"
            f"{ASSEMBLE_CMD} grind-row prewrite-commit-params --repo-root ",
        ),
        _shq_part(repo_root_js),
        ("lit", " --run-id "),
        ("expr", run_id_js),
        (
            "lit",
            "\n```\nIf command 1 exits non-zero, still run command 2.\n\n"
            f"Command 2:\ncoordinator-invoke {OP_NAME} --params-file ",
        ),
        ("expr", params_file_js),
        ("lit", "\n\nThe engine already wrote the params block below to that file. Do not copy, edit or pass it.\n\n"),
        ("expr", f"_terminalCommitParamsBlock({params_js})"),
        (
            "lit",
            "\n\nReturn from command 2's JSON reply committed, sha, rows, dropped, error, refused, "
            f"{ALREADY_LANDED_KEY}, {UNLANDED_KEY} and {CLOSE_REFUSED_KEY}, verbatim (null where absent). "
            + RECONCILE_CLAUSE
            + " Run nothing else.",
        ),
    ]
    return _compose_commit_agent_call(
        parts,
        label=label,
        phase_title=phase_title,
        agent_type_host=agent_type_host,
        models=models,
        schema=_TERMINAL_COMMIT_SCHEMA,
        run_key=run_key,
    )


def compose_review_fix_commit_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    touched_files_js: str,
    label: str,
    phase_title: str,
    profile: str = "",
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    trailers: Sequence[str] = (),
) -> str:
    """`commit` for reviewer edits: stages exactly the run-time
    `touched_files_js` list and commits. Takes no row id and never settles a
    ledger; nothing staged is a no-op, not a failure."""
    parts: list[tuple[str, str]] = [
        *_REPO_ANCHOR_PARTS,
        ("lit", "You are the committer for the review wave's fixes. You are the only stage that stages or commits anything. Stage exactly this touched list: ["),
        *_list_parts((), touched_files_js),
        (
            "lit",
            "]. Never name a state/queue-grind/ path in either commit path list. "
            "If the list is empty, or nothing ends up staged, commit nothing and report a no-op. "
            f"Use commit subject `grind({profile}): review fixes` and a commit body naming the reviewed work.",
        ),
    ]
    if trailers:
        parts.append(
            (
                "lit",
                " End the commit message with exactly these trailer lines, verbatim and in order "
                "(JSON-quoted list): " + json.dumps(list(trailers)) + ".",
            )
        )
    parts.extend(_COMMIT_TAIL_PARTS)
    return _compose_commit_agent_call(
        parts, label=label, phase_title=phase_title, agent_type_host=agent_type_host, models=models,
        run_key=run_key,
    )


#: Percent-encodes the characters `encodeURIComponent` leaves that a shell reads (`!'()*~`), so an
#: urlenc payload is a shell-inert word that needs no quoting.
_URLENC_SHELL_INERT_JS = ".replace(/[!'()*~]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase())"

#: Windows Git Bash cuts a `bash -c` command string at ~8191 characters, so a run record past that
#: arrives as "unexpected EOF while looking for matching `''". Every Bash call stays under this cap.
BASH_COMMAND_CAP = 8000

_PIECE_CHARS = 5000

#: A relay that stopped part-way reports it, never a bare `swept: false`. Enforcement point: the verb's
#: digest check refuses a truncated record.
RELAY_INCOMPLETE_CLAUSE = (
    "if a command fails or you cannot run them all, stop and return `record-failed` with `reason` naming "
    "the first command you did not complete, and leave `swept` unset; return `recorded` only when the last "
    "command exited 0."
)


def _piece_blocks_part(enc_js: str, file_js: str) -> tuple[str, str]:
    """A prompt part: one fenced `printf %s <piece> >> file` Bash call per ``_PIECE_CHARS`` of the
    shell-inert payload ``enc_js``, so no single command nears ``BASH_COMMAND_CAP``."""
    return (
        "expr",
        f"({enc_js}).replace(/.{{1,{_PIECE_CHARS}}}/g, "
        f"c => '```\\nprintf %s ' + c + ' >> ' + ({file_js}) + '\\n```\\n')",
    )


def compose_work_clone_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    work_root_js: str = WORK_ROOT_JS,
) -> str:
    """The run's one worker-clone provision: a Bash-only call to `targeted-test-run provision`, fired once before
    the first stage reads `work_root_js`. Returns `exit_code` and `stderr` of that command; the script throws on a
    non-zero exit, so no stage edits the shared checkout when the clone cannot be made."""
    parts: list[tuple[str, str]] = [
        *_REPO_ANCHOR_PARTS,
        ("lit", "Run exactly this one command as ONE Bash call with the Bash timeout set to 600000 ms, with no wrapper and no edit to it:\n```\n"
                + RUNNER_CMD + " provision --repo "),
        _shq_part("REPO_ROOT"),
        ("lit", " --run-id "),
        _shq_part("RUN_ID"),
        ("lit", " --work-root "),
        _shq_part(work_root_js),
        ("lit", "\n```\nReturn its exit code as `exit_code` and its stderr verbatim as `stderr`. "
                "Do not retry or repair it. " + _NO_STAGING_CLAUSE),
    ]
    schema = {
        "type": "object",
        "required": ["exit_code"],
        "properties": {"exit_code": {"type": "integer"}, "stderr": {"type": "string"}},
    }
    return _agent_call(
        _join_prompt_parts(parts),
        stage="ledger-sweep",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema=schema,
        is_expr=True,
    )


def compose_ledger_sweep_call(
    *,
    models: Optional[Mapping[str, str]] = None,
    label: str,
    phase_title: str,
    profile: str,
    queue_dirs: Sequence[str] = (),
    repo_root_js: str = "REPO_ROOT",
    profile_dir_js: str = "PROFILE_DIR",
    agent_type_host: Optional[str] = None,
    run_key: str = DEFAULT_RUN_KEY,
    run_id_js: str,
    record_js: str,
    declared_js: str,
    decisions_js: str,
) -> str:
    """The drain's `ledger-sweep` op-runner call, and the run close: the declared paths are appended to a
    scratch file in sub-``BASH_COMMAND_CAP`` Bash calls, then ONE `grind-row run-record --sweep`
    command settles, out of band, every ledger whose row left the named queues, then writes the
    run record whole and lands it -- the verb records a failed sweep instead of skipping the record.
    The run record is never relayed by the agent: the prompt carries it once between run-unique markers,
    behind a ``<len> <sha256>`` line the script computed, and the command passes only the open marker;
    the verb reads the segment and checks it against that digest, both from the agent's own transcript.
    ``record_js``/``declared_js`` name runtime expressions for
    the record object and the declared-paths array; ``decisions_js`` names the decisions.json path, and the
    `--decisions-file` flag is omitted when it evaluates empty. ``queue_dirs`` must be the FULL queue set
    the manifest was selected from: a queue left out reads as closed and its live rows' ledgers are
    settled. With no ``queue_dirs`` the sweep flag is omitted and the reply reports ``swept: true``.
    Returns `recorded` or `record-failed` plus ``swept`` and ``sweep_reason``. This op-runner stages and
    commits nothing. Each payload is encoded once and digested; the declared paths' command carries
    ``--declared-len``/``--declared-sha256`` so the verb refuses a damaged read. Needs `_shq` and `_sha256Ascii`
    in scope. Trap: the record segment rides the prompt, so it must be ASCII and contain neither marker."""
    queue_flags = "".join(f" --{QUEUE_FLAG} {q}" for q in queue_dirs)
    sweep_flags = f" --{SWEEP_FLAG} --profile-dir " if queue_dirs else ""
    dec_file: list[tuple[str, str]] = [("lit", "scratch/run-record-"), ("expr", run_id_js), ("lit", ".dec")]
    dec_file_js = f"'scratch/run-record-' + ({run_id_js}) + '.dec'"
    open_marker_js = f"'{RECORD_OPEN_PREFIX}' + ({run_id_js})"
    close_marker_js = f"'{RECORD_CLOSE_PREFIX}' + ({run_id_js})"
    parts: list[tuple[str, str]] = [
        *_REPO_ANCHOR_PARTS,
        (
            "lit",
            f"The Bash tool drops any command longer than {BASH_COMMAND_CAP} characters, so the declared paths "
            "travel in pieces. Run each command below, in order, exactly as written, as its OWN Bash call, "
            "and run every one: " + RELAY_INCOMPLETE_CLAUSE + "\n```\n"
            "mkdir -p scratch && : > ",
        ),
        *dec_file,
        ("lit", "\n```\n"),
        _piece_blocks_part("_decEnc", dec_file_js),
        ("lit", f"```\n{ASSEMBLE_CMD} grind-row run-record{sweep_flags}"),
    ]
    if queue_dirs:
        parts.append(_shq_part(profile_dir_js))
    parts += [
        ("lit", f" --profile {profile}{queue_flags} --run-id "),
        ("expr", run_id_js),
        ("lit", f" --{RECORD_FROM_TRANSCRIPT_FLAG} "),
        ("expr", open_marker_js),
        ("lit", f' --{DECLARED_FLAG} "$(cat '),
        *dec_file,
        ("lit", f')" --{DECLARED_LEN_FLAG} '),
        ("expr", "_decEnc.length"),
        ("lit", f" --{DECLARED_SHA256_FLAG} "),
        ("expr", "_sha256Ascii(_decEnc)"),
        ("expr", f"({decisions_js}) ? ' --{DECISIONS_FLAG} ' + _shq({decisions_js}) : ''"),
        ("lit", " --repo-root "),
        _shq_part(repo_root_js),
        # No trailing rm: the subagent-destructive guard denies the whole chain, so the
        # record never lands. The scratch pieces are truncated by `: >` on the next run.
        (
            "lit",
            "\n```\nThe last command's JSON output carries `swept` and `sweep_reason`. Return "
            "`recorded` when it exits 0, else `record-failed` with the verbatim stderr in `reason`; return "
            "`swept` and `sweep_reason` from its JSON output (`swept` true and `sweep_reason` empty when it "
            "prints none). If its stderr starts with `" + RELAY_CORRUPT_HEAD + "`, return `record-failed` "
            "with that stderr verbatim in `reason` and do not retry by hand. " + _NO_STAGING_CLAUSE
            + "\nThe run record and its digest are the text between the two marker lines below. Never copy, "
            "retype or edit them: the command reads them from this prompt.\n",
        ),
        ("expr", open_marker_js + " + '\\n'"),
        ("expr", "_recEnc.length + ' ' + _sha256Ascii(_recEnc) + '\\n'"),
        ("expr", "_recEnc + '\\n'"),
        ("expr", close_marker_js),
    ]
    schema = {
        "type": "object",
        "required": ["outcome"],
        "properties": {
            "outcome": {"type": "string", "enum": ["recorded", "record-failed"]},
            "swept": {"type": "boolean"},
            "sweep_reason": {"type": "string"},
            "reason": {"type": "string"},
        },
    }
    rec_enc_js = f"encodeURIComponent({record_js}){_URLENC_SHELL_INERT_JS}"
    dec_enc_js = f"encodeURIComponent(JSON.stringify({{paths: {declared_js}}})){_URLENC_SHELL_INERT_JS}"
    return _agent_call(
        f"((_recEnc, _decEnc) => {_join_prompt_parts(parts)})({rec_enc_js}, {dec_enc_js})",
        stage="ledger-sweep",
        models=models,
        label=label,
        phase_title=phase_title,
        agent_type=GENERAL_PURPOSE_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema=schema,
        is_expr=True,
    )


_UNDO_SCHEMA = {
    "type": "object",
    "required": ["outcome"],
    "properties": {
        "outcome": {"type": "string", "enum": ["undone", "undo-failed"]},
        "reason": {"type": "string"},
    },
}


def _undo_command_parts(paths_expr: str, repo_root_js: str) -> list[tuple[str, str]]:
    """The fenced `grind-row undo` command, ending on the closing fence. The encoder expression
    must stay the twin of ``grind_vocab.encode_undo_paths``."""
    return [
        ("lit", "```\n"),
        ("lit", f"{ASSEMBLE_CMD} grind-row undo --paths-urlenc '"),
        ("expr", f"encodeURIComponent(JSON.stringify({{paths: {paths_expr}}})).replace(/'/g, '%27')"),
        ("lit", "' --repo-root "),
        _shq_part(repo_root_js),
        ("lit", "\n```"),
    ]


def _undo_fold_clause(
    *, final_js: str, condition: Sequence[tuple[str, str]], paths_js: str, repo_root_js: str
) -> tuple[str, str]:
    """A prompt part that, on the row's final verification (``final_js`` truthy at run time), tells the
    verifying agent to run the undo op itself when ``condition`` holds and return its result as `undo`."""
    clause = _join_prompt_parts([
        ("lit", " This is this row's final verification. "),
        *condition,
        ("lit", " also run this exactly as written, as ONE Bash call:\n"),
        *_undo_command_parts(paths_js, repo_root_js),
        (
            "lit",
            "\nand return its result as `undo`: outcome `undone` when it exits 0, else `undo-failed` with the "
            "verbatim stderr in `reason`. Run it on no other outcome.",
        ),
    ])
    return ("expr", f"({final_js}) ? {clause} : ''")


def compose_spent_total_js() -> str:
    """The one run-spend reading: ``budget.spent()`` counts output only, so total (input + output) tokens
    are the output delta times ``TOTAL_PER_OUTPUT_CENTI`` / 100, rounded up. The in-run stop, the
    checkpoint ledger and ``_spend()`` all read it, so BUDGET_TOKENS is charged in admission's unit.
    Needs ``budget`` and ``_startSpent`` in scope when called."""
    return (
        f"const TOTAL_PER_OUTPUT_CENTI = {TOTAL_PER_OUTPUT_CENTI};\n"
        "function _spentTotal() {\n"
        "  return Math.ceil((budget.spent() - _startSpent) * TOTAL_PER_OUTPUT_CENTI / 100);\n"
        "}"
    )


def compose_checkpoint_js() -> str:
    """Top-level JS defining ``_checkpoint()``: logs one report per 25/50/75% mark, fired by whichever of rows
    settled (handed back or queued to commit) or budget spent crosses it first, and records it in
    ``_checkpointsReported``.

    Marks come from ``grind_triage.contract.CHECKPOINT_PERCENTS``; each fires once. A report carries rows
    closed by script (``by_script``, from ``QUEUE_GRIND_MANIFEST.triaged``), rows sent to agents (``total``,
    the survivors), rows committed, rows handed back and spend so far. It is a ``log`` line plus the hand-back's ``checkpoints`` list, never a session
    wake and never a ``progress.jsonl`` write: the composed script has no engine channel but its agents.
    Needs ``QUEUE_GRIND_MANIFEST``, ``RUN_ID``, ``_handedBack`` and ``_settled`` in scope when called;
    ``_spentTotal`` (``compose_spent_total_js``) and ``BUDGET_TOKENS`` too."""
    return (
        f"const CHECKPOINT_PERCENTS = {json.dumps(list(CHECKPOINT_PERCENTS))};\n"
        "const _checkpointsReported = [];\n"
        "function _checkpoint() {\n"
        "  const total = QUEUE_GRIND_MANIFEST.entries.length;\n"
        "  const settled = _handedBack.length + _settled.length;\n"
        "  const spent = _spentTotal();\n"
        "  for (const [i, percent] of CHECKPOINT_PERCENTS.entries()) {\n"
        "    const byRows = settled * 100 >= percent * total;\n"
        "    if (!byRows && !(BUDGET_TOKENS > 0 && spent * 100 >= percent * BUDGET_TOKENS)) continue;\n"
        "    if (_checkpointsReported.length > i) continue;\n"
        "    const r = { percent, trigger: byRows ? 'rows' : 'budget', settled, total,\n"
        "      by_script: (QUEUE_GRIND_MANIFEST.triaged || []).filter((t) => t.closed).length, committed: _settled.length, handed_back: _handedBack.length, spent };\n"
        "    _checkpointsReported.push(r);\n"
        "    log('grind checkpoint ' + JSON.stringify(r));\n"
        "  }\n"
        "}"
    )
