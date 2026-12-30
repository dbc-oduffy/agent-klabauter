"""The one-refire halt envelope: builder, validator and the emitted JS finaliser body.

Leaf module: no I/O, no git, and it never imports ask_compose (ask_compose imports it).
A halt's `next_action` names exactly one engine call and never a hand edit; a decision the
refire reads rides under `input`.
"""

from __future__ import annotations

import contextvars
import json
import re

from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_DESIGN_REVIEW
from coordinator_core.ops.dispatch_emit.phase_ledger import (
    BRIEF_ABSENT_HALT_PREFIX,
    HALT_PHASE,
    NO_SLICES_HALT_PREFIX,
    PHASES,
    REVIEW_BRIEF_ABSENT_HALT,
    REVIEW_NO_SLICES_HALT,
    halt_kind_of,
)
from coordinator_core.ops.dispatch_emit.write_baseline import (
    DIRTY_BEFORE_RUN_KEY,
    MEANT_TO_LAND_KEY,
    NO_CHANGE_REFUSAL,
    NON_REFIRE_REFUSALS,
)
from coordinator_core.ops.dispatch_emit.run_truth_contract import MutationReply

REFIRE_KIND = "refire"
APPLIED_KEY = "applied"
# The `halted` kind whose refire lands the cycle's runs jointly; equals `halted_run.CO_TENANT_HALT_BY_CAUSE["co_tenant_cycle"]`.
CO_TENANT_CYCLE_HALT = "co_tenant_cycle"
REFUSED_KEY = "refused"
EXIT_KIND = "exit"
ROUTE_REVIEW_ONLY = "review-only"
ROUTE_REVISE = "revise"
ROUTE_ADOPT = "adopt"
ROUTE_LANDED = "landed"
ROUTE_ABANDON = "abandon"
# `dispatch.resume_paused`, then `workflow.fire` on its reply: a halted run that already holds an emitted resume script.
ROUTE_RESUME = "resume"
EXIT_ROUTES = (ROUTE_REVIEW_ONLY, ROUTE_REVISE, ROUTE_ADOPT, ROUTE_LANDED, ROUTE_ABANDON, ROUTE_RESUME)
# Halt field naming a cause a same-sizing refire re-derives unchanged (XS run with no scoped test target); its value is the cause text.
REFIRE_FUTILE_KEY = "refire_futile"
# plan-blitz's `agentIncidents[].kind` for a roster it could not read: a refire re-enters the same read.
ROSTER_UNREADABLE_KIND = "roster-unreadable"
# plan-blitz `trackAgent` labels and incident kinds of a reviewer reply with no usable verdict; a refire can clear it,
# so it never joins the unchanged-cause set (`_causeUnchangedByRefire` stays roster-only).
REVIEWER_UNREADY_ROLES = ("reviewer", "readiness-host")
REVIEWER_UNREADY_KINDS = ("missing-tldr", "null-return", "errored")
REVIEW_ONLY_CALL = (
    "emit-dispatch-workflow --inventory <inv> --review-only --rows <DONE ids> --run-base <sha>"
)
OP_ENGINE_ASK = "engine-ask"
OP_WORKFLOW_RESUME = "workflow-resume"
OPS = (OP_ENGINE_ASK, OP_WORKFLOW_RESUME)

# `stage` is the resume handle from halt-keeps-work (hnd for 05b3e6-1-halt-keeps-work). This
# module does not know its shape: it is copied as-is from the `stage` argument and never read.
RESUME_KEYS = ("run_id", "sizing", "halted", "stage")
# Optional beside RESUME_KEYS: halts recorded before it existed lack it, and a halt kind outside
# HALT_PHASE omits it (a full pass).
RESUME_PHASE_KEY = "phase"

# A halt whose fix lies outside the plan's frozen footprint: a refire replays the same plan and halts again, so
# the envelope names the replan (resume phase `plan`) and carries the scope the replan must mint rows for.
REPLAN_KIND = "replan"
HALT_PREMISE_WIDENED = "premise_widened"
HALT_OUTSIDE_FOOTPRINT = "outside_footprint"
REPLAN_HALTS = (HALT_PREMISE_WIDENED, HALT_OUTSIDE_FOOTPRINT)
# ask_stage's `PREMISE-WIDENED:` refusal prefix, spelled out because this leaf must not import ask_stage.
PREMISE_WIDENED_MARKER = "PREMISE-WIDENED:"
OUTSIDE_FOOTPRINT_BLOCKER = r"gate-blocker:\s*outside-footprint"
# `self_correction.status` of a halt-fix loop that needed a path outside the run footprint.
SELF_CORRECTION_SCOPE_STATUS = "scope"
SELF_CORRECTION_KEY = "self_correction"
HALT_TEXT_KEYS = ("reason", "error", "detail")

INPUT_KINDS = ("rule", "repin", "touchpoint", "em-discharge", "wait", REPLAN_KIND)
LEGACY_INPUT_KIND = {
    "rule_and_refire": "rule",
    "rule_on_blocking_rows": "rule",
    "repin_register": "repin",
}

# ask_compose's HALT_USAGE_LIMIT, spelled out because this module must not import ask_compose.
HALT_USAGE_LIMIT = "usage_limit"
HALT_STAGE_AGENT_REFUSED = "stage_agent_refused"
NO_REPLAN_HALTS = (HALT_USAGE_LIMIT, HALT_STAGE_AGENT_REFUSED)
INPUT_BY_HALT = {HALT_DESIGN_REVIEW: "touchpoint", HALT_USAGE_LIMIT: "wait"}

ENVELOPE_EXEMPT_KINDS = ("parked", "no-op", "partial-delivery")
FANNED_KINDS = ("split", "research")

HAND_REPAIR_MARKERS = (
    "fix the",
    "hand-finish",
    "hand-repair",
    "edit the",
    "apply the unapplied",
)

ALL_OWED_PREFIX = "Everything left is EM or operator work:"
# A PARTIAL holder whose needed row waits on the holder's own dependents: only an EM discharge ends the hold.
NEEDS_DOWNSTREAM_PREFIX = "Held rows need a row downstream of them:"

EM_RULE_KEY = "em_rule"
# Per-run record file mapping each withheld path to the blob of HEAD plus only the run's own LF change.
WITHHELD_OWN_DELTA_FILE = "withheld-own-delta.json"
# The one rule for when the EM may act after a halt; the halt next_action emits it verbatim (same text, no paraphrase).
EM_ACTION_AFTER_HALT_RULE = (
    "Route repairs and follow-ups through the engine: after a halt, a refire or workflow.revise resumes the run "
    "with the work already done kept. Direct EM hand-work on product paths is denied, except under confirmed "
    "terminal engine-failure recovery once no fire remains live; then land this run's withheld paths through the "
    f"scoped commit route (`{COMMIT_ROUTE}`). "
    f"Land a withheld path's `blob` from the run record's {WITHHELD_OWN_DELTA_FILE} (HEAD plus only this run's "
    "LF change); the raw worktree or kept.json blob can carry a peer's hunks and CRLF."
)


def refire_next_action(
    *,
    call: str,
    run_id: str,
    sizing: str,
    halted: str,
    op: str = OP_ENGINE_ASK,
    input: dict | None = None,
    detail: str | None = None,
    stage=None,
    host: str | None = None,
    stop_after: str | None = None,
) -> dict:
    """The envelope `{kind, op, call, resume, input, detail}`; `stage` is copied unchanged.

    `resume.phase` is HALT_PHASE[halted] and absent for a kind that map does not name. `host` defaults to
    `detect_host()`; an engine-ask `call` is rendered host-native by `host_native_call`. A `halted` in
    REPLAN_HALTS makes the envelope `kind` REPLAN_KIND; every other field keeps the refire shape.
    A `stop_after` on an engine-ask refire is put into the call's args and into the envelope's `stop_after` key;
    absent, neither carries it.
    """
    native_host = detect_host() if host is None else host
    stamped = bool(stop_after) and op == OP_ENGINE_ASK
    if stamped:
        call = call_with_stop_after(call, stop_after)
    rendered = host_native_call(call, native_host) if op == OP_ENGINE_ASK else call
    if rendered != call and (refusal := identity_refusal(native_host)):
        detail = refusal if detail is None else f"{refusal} | {detail}"
    call = rendered
    resume = {"run_id": run_id, "sizing": sizing, "halted": halted, "stage": stage}
    phase = HALT_PHASE.get(halt_kind_of(halted))
    if phase is not None:
        resume[RESUME_PHASE_KEY] = phase
    envelope = {
        "kind": REPLAN_KIND if halted in REPLAN_HALTS else REFIRE_KIND,
        "op": op,
        "call": call,
        "resume": resume,
        "input": input,
        "detail": detail,
        APPLIED_KEY: refire_applied(run_id, halted, phase),
        REFUSED_KEY: [],
    }
    if stamped:
        envelope[STOP_AFTER_ENVELOPE_KEY] = stop_after
    return envelope


STOP_AFTER_ENVELOPE_KEY = "stop_after"


def call_with_stop_after(call: str, stop_after: str) -> str:
    """`call` with `"stop_after": <stop_after>` appended to its engine-ask args object; unchanged when it already
    names `stop_after` or is neither the `Workflow({... args: {...}})` form nor the CLI submit form."""
    if '"stop_after"' in call:
        return call
    arg = f', "stop_after": {json.dumps(stop_after)}'
    if _ENGINE_ASK_WORKFLOW_CALL.fullmatch(call):
        return call[: -len("}})")] + arg + "}})"
    if call.startswith(INVOKE_SUBMIT) and call.endswith("}'"):
        return call[: -len("}'")] + arg + "}'"
    return call


def refire_applied(run_id: str, halted: str, phase: str | None) -> list[str]:
    """What the refire re-arms: the halted run, its halt kind and the phase it resumes at. A `co_tenant_cycle` halt
    is not re-armed: its refire starts the joint landing of the cycle."""
    if halted == CO_TENANT_CYCLE_HALT:
        return [f"start the joint landing of the {halted} halt of run {run_id}"]
    where = f" at phase {phase}" if phase is not None else " as a full pass"
    verb = "replan" if halted in REPLAN_HALTS else "re-arm"
    return [f"{verb} {halted} halt of run {run_id}{where}"]


def replan_halt_kind(halted: object) -> str | None:
    """HALT_PREMISE_WIDENED or HALT_OUTSIDE_FOOTPRINT when `halted` (a halt record) is replan-class, else None.

    Replan-class: a `PREMISE-WIDENED:` stage refusal in `reason`/`error`/`detail`, a `self_correction` that
    ended `scope`, or a `gate-blocker: outside-footprint` line in those fields. Twin of `_replanKind` in the
    emitted finaliser.
    """
    if not isinstance(halted, dict):
        return None
    texts = [halted[k] for k in HALT_TEXT_KEYS if isinstance(halted.get(k), str)]
    if any(PREMISE_WIDENED_MARKER in t for t in texts):
        return HALT_PREMISE_WIDENED
    sc = halted.get(SELF_CORRECTION_KEY)
    if isinstance(sc, dict) and sc.get("status") == SELF_CORRECTION_SCOPE_STATUS:
        return HALT_OUTSIDE_FOOTPRINT
    if any(re.search(OUTSIDE_FOOTPRINT_BLOCKER, t) for t in texts):
        return HALT_OUTSIDE_FOOTPRINT
    return None


ADD_WRITES_CALL_HEAD = "coordinator-invoke workflow.revise '"
ADD_WRITES_REASON = "EM revise note asked for it"
ADD_WRITES_UNKNOWN_CHUNK = "?"


def replan_input(halted: object, noted_paths=(), run_id: str = "") -> dict:
    """The `input` of a replan envelope: `added_scope` (the widened-premise reason text) and `needs_paths`.

    `needs_paths` is the halt's self-correction `needs_paths`, strings only; the replan mints rows for them.
    An outside-footprint halt whose `needs_paths` a run note named (`noted_paths`) also carries
    `revise: {call}`, the `workflow.revise` `add_writes` call that admits them to the halting chunk
    (`halted["chunk"]`, else `?`); the call is named, never run.
    """
    rec = halted if isinstance(halted, dict) else {}
    sc = rec.get(SELF_CORRECTION_KEY)
    paths = sc.get("needs_paths") if isinstance(sc, dict) else None
    scope = []
    for key in HALT_TEXT_KEYS:
        text = rec.get(key)
        if isinstance(text, str) and PREMISE_WIDENED_MARKER in text:
            scope.append(text.split(PREMISE_WIDENED_MARKER, 1)[1].strip())
            break
    needs = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
    out = {"kind": REPLAN_KIND, "added_scope": scope, "needs_paths": needs}
    noted = set(noted_paths)
    asked = [p for p in needs if p in noted]
    if asked and run_id and replan_halt_kind(halted) == HALT_OUTSIDE_FOOTPRINT:
        from coordinator_core.ops.dispatch_emit import run_add_writes

        chunk = rec.get("chunk") if isinstance(rec.get("chunk"), str) and rec["chunk"] else ADD_WRITES_UNKNOWN_CHUNK
        out["revise"] = {
            "call": run_add_writes.add_writes_call(
                run_id, [{"chunk": chunk, "path": p, "reason": ADD_WRITES_REASON} for p in asked]
            )
        }
    return out


def with_add_writes_route(envelope: object, noted_paths=()) -> object:
    """`envelope` with `input.revise.call` set when it is an outside-footprint replan whose `input.needs_paths` a
    run note named; any other envelope is returned unchanged."""
    if not isinstance(envelope, dict) or envelope.get("kind") != REPLAN_KIND:
        return envelope
    resume, inp = envelope.get("resume"), envelope.get("input")
    if not isinstance(resume, dict) or not isinstance(inp, dict) or resume.get("halted") != HALT_OUTSIDE_FOOTPRINT or "revise" in inp:
        return envelope
    needs = inp.get("needs_paths")
    probe = {SELF_CORRECTION_KEY: {"status": SELF_CORRECTION_SCOPE_STATUS, "needs_paths": needs if isinstance(needs, list) else []}}
    revise = replan_input(probe, noted_paths, str(resume.get("run_id") or "")).get("revise")
    return {**envelope, "input": {**inp, "revise": revise}} if revise else envelope


PREDECESSOR_FIELD = "predecessor"
_INHERITED_LINE_FILES = ("notes.jsonl", "own-edits.jsonl")


def refire_target_run_id(halted_run_id: str, minted_successor: str | None = None) -> str:
    """The run a refire of `halted_run_id` resumes: the halted run itself, unless `minted_successor` was deliberately minted."""
    return minted_successor or halted_run_id


def inherit_predecessor_state(root, run_id: str, predecessor: str) -> dict:
    """Carry `predecessor`'s requirements ledger, completed rows, own-edits and provenance into the minted successor `run_id`.

    Copies `requirements.md` when the successor has none, adds each DONE row return and each journal line
    (`notes.jsonl`, `own-edits.jsonl`) the successor lacks, records `predecessor` on the successor's `run.json`
    (with the predecessor's `register_baseline` and `all_of_pm_ask` when unset), then marks the predecessor
    superseded by `run_id`. Idempotent; never overwrites a successor entry. Reply `{ok, inherited: [..], superseded}`
    or `{ok: False, error}`."""
    import json
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, requirements_ledger as ledger, row_returns

    root = Path(root)
    if run_id == predecessor:
        return {"ok": False, "error": f"{run_id} cannot inherit from itself"}
    try:
        mine, theirs = ask_contract.record_dir(root, run_id), ask_contract.record_dir(root, predecessor)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not theirs.is_dir() or not mine.is_dir():
        return {"ok": False, "error": "both run records must exist"}
    try:
        run = json.loads((mine / "run.json").read_text(encoding="utf-8"))
        prev = json.loads((theirs / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "error": "a run.json is missing or unreadable"}
    if not isinstance(run, dict) or not isinstance(prev, dict):
        return {"ok": False, "error": "a run.json is not an object"}
    updates = {key: prev[key] for key in ("register_baseline", "all_of_pm_ask", "em_family")
               if key in prev and key not in run}
    updates[PREDECESSOR_FIELD] = predecessor
    try:
        route = ledger.route_from_lineage(root, run_id, predecessor)
        if route is not None:
            ledger.bind_verified_route(root, run_id, route, updates=updates)
        else:
            from coordinator_core.locked_write import held_lock

            with held_lock(mine / "run.json", timeout=0.1):
                latest = ledger.read_run(mine) or {}
                if ledger.verified_route(latest) is not None:
                    updates.pop("em_family", None)
                ledger._replace_run(mine, {**latest, **updates})
    except ledger.RoutingUnresolved as exc:
        return {"ok": False, "error": str(exc), "refused": exc.code}
    inherited: list = []
    for name in _INHERITED_LINE_FILES:
        try:
            have = (mine / name).read_text(encoding="utf-8").splitlines() if (mine / name).is_file() else []
            lines = (theirs / name).read_text(encoding="utf-8").splitlines() if (theirs / name).is_file() else []
        except OSError:
            continue
        fresh = [ln for ln in lines if ln and ln not in have]
        if fresh:
            # The predecessor's lines are the older edits: they precede the successor's own, so a replay applies them in order.
            (mine / name).write_text("\n".join([*fresh, *have]) + "\n", encoding="utf-8")
            inherited.append(name)
    done = {row: entry for row, entry in row_returns.read(theirs).items() if row_returns.is_done(entry["text"])}
    kept = row_returns.read(mine)
    added = {row: entry for row, entry in done.items() if row not in kept}
    if added:
        (mine / "returns.json").write_text(json.dumps({**kept, **added}, sort_keys=True), encoding="utf-8")
        inherited.append("returns.json")
    skipped = _inherit_view(root, run_id, mine, theirs, inherited)
    inherited.append("run.json")
    from datetime import datetime, timezone

    superseded = halted_run.mark_superseded_by_refire(
        theirs, prior_engine=None, engine=None, at=datetime.now(timezone.utc).isoformat(), successor=run_id
    )
    reply = {"ok": True, "inherited": inherited, "superseded": superseded}
    if skipped:
        reply["skipped"] = skipped
    return reply


def _inherit_view(root, run_id: str, mine, theirs, inherited: list) -> list:
    """Render the successor's requirements view, else copy the predecessor's when it is no shell and within
    the successor's limit. Returns the `{file, reason}` skips; appends to `inherited` a file newly created."""
    from coordinator_core.distill.run_shell import is_shell
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    name = ledger.LEDGER_VIEW_FILE
    had = (mine / name).is_file()
    try:
        found = ledger.read_ledger(root, mine)
    except ledger.LedgerRefused:
        found = None
    # An unbound successor with no queued row has nothing to render: a view would hide the predecessor's rows.
    if found is not None and (found.sizing_rel or found.items):
        ledger._write_view(root, mine, run_id)
        if not had and (mine / name).is_file():
            inherited.append(name)
        return []
    if had or not (theirs / name).is_file():
        return []
    data = (theirs / name).read_bytes()
    if is_shell(data):
        return [{"file": name, "reason": "the predecessor's file is a distilled shell"}]
    loads = ledger._whole_loads(root, mine, run_id, None, ledger.carried_notes(root, run_id))
    limit = ledger._view_limit(sum(size for _, size in loads))
    if len(data) > limit:
        return [{"file": name, "reason": f"the predecessor's file is {len(data)} bytes, over the limit {limit}"}]
    (mine / name).write_bytes(data)
    inherited.append(name)
    return []


def refire_reply(envelope: dict) -> MutationReply:
    """The MutationReply for a refire envelope: its `applied`/`refused` lists, `target` the halted run."""
    resume = envelope.get("resume") if isinstance(envelope, dict) else None
    target = resume.get("run_id") if isinstance(resume, dict) else None
    return MutationReply(
        applied=tuple(envelope.get(APPLIED_KEY) or ()) if isinstance(envelope, dict) else (),
        refused=tuple(envelope.get(REFUSED_KEY) or ()) if isinstance(envelope, dict) else (),
        target=target,
    )


WAVE_COMMIT_FAILED_HEAD = "wave commit failed, dependents held ("
_WAVE_COMMIT_FAILED_TAIL = "): "
_WAVE_REFUSAL_END = " [an unedited Workflow resume"
_WAVE_SEAM_NOTE = "; seam drift also recorded"
_WAVE_SPLIT = re.compile(r"; (?=wave \d+: )")
_WAVE_SEGMENT = re.compile(r"wave (\d+): .*", re.S)


def commit_retry_from_reason(reason: object) -> dict:
    """``{wave: verbatim refusal}`` parsed from a halt marker's ``reason`` that records failed wave commits.

    The text is the one the emitted finaliser writes (``wave commit failed, dependents held (...): wave N: <why>; ...``);
    any other reason, or one with no ``wave N:`` segment, yields ``{}``.
    """
    if not isinstance(reason, str) or not reason.startswith(WAVE_COMMIT_FAILED_HEAD):
        return {}
    _, sep, body = reason.partition(_WAVE_COMMIT_FAILED_TAIL)
    if not sep:
        return {}
    body = body.split(_WAVE_REFUSAL_END, 1)[0].split(_WAVE_SEAM_NOTE, 1)[0]
    out: dict = {}
    for segment in _WAVE_SPLIT.split(body):
        match = _WAVE_SEGMENT.fullmatch(segment.strip())
        if match:
            out[int(match.group(1))] = match.group(0)
    return out


def legacy_input(legacy: dict) -> dict:
    """Nest a legacy judgment next_action under `input`, fields intact, legacy kind kept."""
    out = dict(legacy)
    legacy_kind = legacy.get("kind")
    out["kind"] = LEGACY_INPUT_KIND.get(legacy_kind, legacy_kind)
    out["legacy_kind"] = legacy_kind
    return out


def _carries_hand_repair(text: object) -> bool:
    if not isinstance(text, str):
        return False
    low = text.lower()
    return any(marker in low for marker in HAND_REPAIR_MARKERS)


INVOKE_SUBMIT = "coordinator-invoke engine_ask.submit"
# `Workflow(...)` has no counterpart on a host without the Workflow tool; the engine-ask refire there is the CLI submit.
_ENGINE_ASK_WORKFLOW_CALL = re.compile(r'Workflow\(\{name: "coordinator:engine-ask", args: (\{.*\})\}\)', re.S)


def detect_host(env: dict | None = None) -> str | None:
    """The submitting host's vendor when it has no `Workflow` tool (codex, agy, grok), else None.

    Reads the launcher identity the codex_runner contract carries (`identity_env.IDENTITY_ENV`), through
    `agent_provenance`; a Claude session or an unrecognised env is None.
    """
    import os

    from coordinator_core.git.agent_provenance import detect_agent_provenance
    from coordinator_core.warp_fire import NO_WORKFLOW_HOSTS

    prov = detect_agent_provenance(os.environ if env is None else env)
    return prov.vendor if prov is not None and prov.vendor in NO_WORKFLOW_HOSTS else None


#: The composing session's id: a resume command printed for a Workflow-less host carries it, as the op requires.
RESUME_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("resume_session_id", default=None)


def _env_session_id(host: str | None) -> str | None:
    """The composing session's own id from the host identity env (the source `detect_host` reads), else None."""
    import os

    from coordinator_core.git.agent_provenance import UNKNOWN, detect_agent_provenance

    prov = detect_agent_provenance(os.environ)
    if prov is None or (host is not None and prov.vendor != host) or not prov.session or prov.session == UNKNOWN:
        return None
    return prov.session


def composing_session_id(host: str | None, session_id: str | None = None) -> str | None:
    """`session_id`, else the bound `RESUME_SESSION_ID`, else the host identity env's session; None when none resolves."""
    return session_id or RESUME_SESSION_ID.get() or _env_session_id(host)


def identity_refusal(host: str | None) -> str | None:
    """The typed refusal naming the missing `session_id` key when no session resolves for `host`, else None."""
    if composing_session_id(host):
        return None
    return (
        f"identity-unresolved: session_id missing for the {host} submit; set COORDINATOR_AGENT_SESSION "
        "(or CODEX_THREAD_ID / ANTIGRAVITY_CONVERSATION_ID) or add session_id to the printed call"
    )


def native_identity(host: str, session_id: str | None = None) -> dict:
    """The `session_id` (when resolvable) and `caller` a CLI submit on `host` must carry to be runnable as printed."""
    sid = composing_session_id(host, session_id)
    return {**({"session_id": sid} if sid else {}), "caller": f"{host}-em"}


def host_native_call(call: str, host: str | None, session_id: str | None = None) -> str:
    """`call` as the host runs it: an engine-ask `Workflow(...)` call becomes the CLI submit on a Workflow-less host.

    Any other call, or a Claude host, comes back unchanged. `resume_run_id` rides into the submit
    (`engine_ask_submit._EXTRA_KEYS`), which resumes the halted run; `session_id` and `caller` ride with it.
    """
    from coordinator_core.warp_fire import NO_WORKFLOW_HOSTS

    match = _ENGINE_ASK_WORKFLOW_CALL.fullmatch(call) if host in NO_WORKFLOW_HOSTS else None
    if match is None:
        return call
    try:
        args = json.loads(match.group(1))
    except ValueError:
        return call
    if not isinstance(args, dict):
        return call
    args = {**args, **native_identity(host, session_id)}
    return f"{INVOKE_SUBMIT} '{json.dumps(args, separators=(',', ':'))}'"


def _call_is_one_engine_call(op: str, call: str, host: str | None = None) -> bool:
    if op == OP_ENGINE_ASK:
        if call.count(INVOKE_SUBMIT) == 1 and "Workflow" not in call:
            return True
        return host is None and call.count("Workflow(") == 1
    return "resumeFromRunId" in call and call.count("Workflow") <= 1


def is_refire_next_action(obj: object, host: str | None = None) -> bool:
    """True only for an envelope naming one engine call and no hand-repair step; a replan envelope qualifies.

    `host` names a Workflow-less submitter (see `detect_host`): its engine-ask call must be the CLI submit.
    `input` is not scanned: it carries reviewer and ruling text verbatim.
    """
    if not isinstance(obj, dict) or obj.get("kind") not in (REFIRE_KIND, REPLAN_KIND):
        return False
    op = obj.get("op")
    if op not in OPS:
        return False
    call = obj.get("call")
    if not isinstance(call, str) or not call.strip() or not _call_is_one_engine_call(op, call, host):
        return False
    resume = obj.get("resume")
    if not isinstance(resume, dict) or set(resume) - {RESUME_PHASE_KEY} != set(RESUME_KEYS):
        return False
    if RESUME_PHASE_KEY in resume and resume[RESUME_PHASE_KEY] not in PHASES:
        return False
    if not isinstance(resume.get("run_id"), str) or not resume["run_id"]:
        return False
    inp = obj.get("input")
    if inp is not None and (not isinstance(inp, dict) or inp.get("kind") not in INPUT_KINDS):
        return False
    return not (_carries_hand_repair(call) or _carries_hand_repair(obj.get("detail")))


def exit_next_action(*, reason: str, route: str, call: str) -> dict:
    """The exit object `{kind, reason, route, call}` a halt records instead of a same-sizing refire."""
    return {"kind": EXIT_KIND, "reason": reason, "route": route, "call": call}


def is_exit_next_action(obj: object) -> bool:
    """True only for an exit object whose `call` is not an engine-ask/Workflow refire."""
    if not isinstance(obj, dict) or obj.get("kind") != EXIT_KIND or set(obj) != {"kind", "reason", "route", "call"}:
        return False
    call, reason = obj.get("call"), obj.get("reason")
    return (
        obj.get("route") in EXIT_ROUTES
        and isinstance(reason, str)
        and bool(reason.strip())
        and isinstance(call, str)
        and bool(call.strip())
        and "Workflow" not in call
    )


def reviewer_unready_js(blitz_js: str, retry_re_js: str) -> str:
    """JS boolean expression: true when `[blitz, blitz.regate]` shows a reviewer that returned no usable verdict.

    That is an `agentIncidents` entry whose role (text before any ':') is in REVIEWER_UNREADY_ROLES and kind in
    REVIEWER_UNREADY_KINDS, or a `pulled` entry whose `String(reason) + String(prepGateReport)` matches
    `retry_re_js` (a JS regex literal). `blitz_js` is a JS expression; pure, no I/O.
    """
    j = json.dumps
    return (
        f"([{blitz_js}, ({blitz_js}) && ({blitz_js}).regate].some((_b) => _b && ("
        f"(Array.isArray(_b.agentIncidents) && _b.agentIncidents.some((_i) => _i && "
        f"{j(list(REVIEWER_UNREADY_ROLES))}.includes(String(_i.role).split(':')[0]) && "
        f"{j(list(REVIEWER_UNREADY_KINDS))}.includes(_i.kind))) || "
        f"(Array.isArray(_b.pulled) && _b.pulled.some((_p) => _p && {retry_re_js}.test(String(_p.reason) + String(_p.prepGateReport)))))))"
    )


def _exit_route_js(run_id_js: str, sizing_js: str = "_sizingRel") -> str:
    """JS `_exitRoute(refused)` for a NON_REFIRE refusal, plus the cause-unchanged exit `_rosterExit`."""
    j = json.dumps
    return "\n".join(
        [
            "  const _exitRoute = (_ref) => {",
            "    const _list = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === 'string') : []);",
            f"    const _meant = _list(_halted[{j(MEANT_TO_LAND_KEY)}]);",
            f"    const _dirty = _list(_halted[{j(DIRTY_BEFORE_RUN_KEY)}]);",
            f"    if (_ref === {j(NO_CHANGE_REFUSAL)} && _dirty.length) {{",
            f"      return {{ kind: {j(EXIT_KIND)}, route: {j(ROUTE_REVIEW_ONLY)}, call: {j(REVIEW_ONLY_CALL)},",
            "        reason: 'The declared files are on disk and uncommitted (they were already there before this run): ' + _dirty.join(', ') + '. A refire reproduces the refusal: land exactly them review-only.' };",
            "    }",
            f"    if (_ref === {j(NO_CHANGE_REFUSAL)}) {{",
            f"      return {{ kind: {j(EXIT_KIND)}, route: {j(ROUTE_REVISE)},",
            f"        call: 'workflow.revise {{run_id: ' + {run_id_js} + ', note: <name the undelivered rows>}}',",
            "        reason: 'The executor wrote nothing for ' + (_meant.length ? _meant.join(', ') : 'its declared paths') + '. A refire reproduces the refusal: revise the run to name the undelivered rows.' };",
            "    }",
            f"    return {{ kind: {j(EXIT_KIND)}, route: {j(ROUTE_REVIEW_ONLY)}, call: {j(REVIEW_ONLY_CALL)},",
            "      reason: 'The run produced no review, so its commit refuses as unreviewed. A refire reproduces the refusal: re-emit it review-only.' };",
            "  };",
            "  const _causeUnchangedByRefire = () => [_halted.blitz, _halted.blitz && _halted.blitz.regate].some((_b) =>",
            f"    _b && Array.isArray(_b.agentIncidents) && _b.agentIncidents.some((_i) => _i && _i.kind === {j(ROSTER_UNREADABLE_KIND)}));",
            "  const _rosterExit = () => ({",
            f"    kind: {j(EXIT_KIND)}, route: {j(ROUTE_REVISE)},",
            f"    call: 'workflow.revise {{run_id: ' + {run_id_js} + ', note: <name the plan_review roster fix>}}',",
            "    reason: 'plan-blitz read no reviewer roster although this script passed its plan_review block. A refire reproduces the refusal: revise the run to repair the roster fragment.' });",
        ]
    )


# A `{sizing}` refire call of a run that carries a footprint names it as `writes`: the XS arm refuses a
# sizing without one. `_writes` is the script's footprint; a script without it leaves the call as built.
# A halt whose `revised_at` is after the run's mint stamp leaves the call without writes: the footprint
# was recorded at emission, so the refire re-derives it from the revised sizing.
# A refused landing's `paths` join `writes`; where `writes` cannot be rewritten they travel as `add_writes`,
# never as `writes`, which would replace the plan's write set with the refused paths alone.
_WITH_FOOTPRINT_JS = "\n".join(
    [
        "function _withFootprint(_call) {",
        "  if (typeof _call !== 'string') return _call;",
        "  let _refused = [];",
        "  try { if (_commit && _commit.committed !== true && _commit.refused && Array.isArray(_commit.paths)) _refused = _commit.paths.filter((_p) => typeof _p === 'string' && _p); } catch (_e) {}",
        "  const _foot = typeof _writes !== 'undefined' && Array.isArray(_writes) ? _writes : [];",
        "  const _ms = typeof _runId === 'string' ? /(\\d{4})(\\d{2})(\\d{2})T(\\d{2})(\\d{2})(\\d{2})/.exec(_runId) : null;",
        "  const _rev = typeof _halted === 'object' && _halted && typeof _halted.revised_at === 'string' ? _halted.revised_at : '';",
        "  const _revised = !!(_ms && _rev && _rev > _ms[1] + '-' + _ms[2] + '-' + _ms[3] + 'T' + _ms[4] + ':' + _ms[5] + ':' + _ms[6] + 'Z');",
        "  if (_foot.length && !_revised && !_call.includes('\"writes\"')) {",
        "    const _all = _refused.length ? [...new Set([..._foot, ..._refused])] : _foot;",
        "    const _out = _call.replace(/(args: \\{\"sizing\": \"[^\"]*\")\\}\\}\\)$/, (_m, _head) => _head + ', \"writes\": ' + JSON.stringify(_all) + '}})');",
        "    if (_out !== _call) return _out;",
        "  }",
        "  if (!_refused.length || _call.includes('\"add_writes\"')) return _call;",
        "  return _call.replace(/(args: \\{\"sizing\": .*)\\}\\}\\)$/, (_m, _head) => _head + ', \"add_writes\": ' + JSON.stringify([...new Set(_refused)]) + '}})');",
        "}",
    ]
)


# JS twin of `call_with_stop_after`; `_withFootprint` runs first, so the key lands after `writes`.
_WITH_STOP_AFTER_JS = "\n".join(
    [
        "function _withStopAfter(_call, _sa) {",
        "  if (typeof _call !== 'string' || typeof _sa !== 'string' || !_sa || _call.includes('\"stop_after\"')) return _call;",
        "  return _call.replace(/\\}\\}\\)$/, ', \"stop_after\": ' + JSON.stringify(_sa) + '}})');",
        "}",
    ]
)


def _replan_js(run_id_js: str = "_runId") -> str:
    """JS twins of `replan_halt_kind` and `replan_input`: `_replanKind(_h)` and `_replanInput(_h)`.

    `_replanInput` reads the script's `_notedPaths` (an array of run-note paths) when one is declared;
    no emitted script declares one yet, so the live route is `with_add_writes_route` on the halted-run envelope.
    """
    j = json.dumps
    return "\n".join(
        [
            "function _replanKind(_h) {",
            "  if (!_h || typeof _h !== 'object') return null;",
            f"  const _t = {j(list(HALT_TEXT_KEYS))}.map((_k) => _h[_k]).filter((_v) => typeof _v === 'string');",
            f"  if (_t.some((_v) => _v.includes({j(PREMISE_WIDENED_MARKER)}))) return {j(HALT_PREMISE_WIDENED)};",
            f"  const _sc = _h[{j(SELF_CORRECTION_KEY)}];",
            f"  if (_sc && typeof _sc === 'object' && _sc.status === {j(SELF_CORRECTION_SCOPE_STATUS)}) return {j(HALT_OUTSIDE_FOOTPRINT)};",
            f"  if (_t.some((_v) => new RegExp({j(OUTSIDE_FOOTPRINT_BLOCKER)}).test(_v))) return {j(HALT_OUTSIDE_FOOTPRINT)};",
            "  return null;",
            "}",
            "function _replanInput(_h) {",
            f"  const _sc = _h[{j(SELF_CORRECTION_KEY)}];",
            "  const _scope = [];",
            f"  for (const _k of {j(list(HALT_TEXT_KEYS))}) {{",
            f"    if (typeof _h[_k] === 'string' && _h[_k].includes({j(PREMISE_WIDENED_MARKER)})) {{ _scope.push(_h[_k].split({j(PREMISE_WIDENED_MARKER)}).slice(1).join({j(PREMISE_WIDENED_MARKER)}).trim()); break; }}",
            "  }",
            "  const _needs = (_sc && Array.isArray(_sc.needs_paths) ? _sc.needs_paths : []).filter((_p) => typeof _p === 'string');",
            f"  const _out = {{ kind: {j(REPLAN_KIND)}, added_scope: _scope, needs_paths: _needs }};",
            "  const _noted = typeof _notedPaths !== 'undefined' && Array.isArray(_notedPaths) ? _notedPaths : [];",
            "  const _asked = _needs.filter((_p) => _noted.includes(_p));",
            f"  if (_asked.length && {run_id_js} && _replanKind(_h) === {j(HALT_OUTSIDE_FOOTPRINT)}) {{",
            f"    const _chunk = typeof _h.chunk === 'string' && _h.chunk ? _h.chunk : {j(ADD_WRITES_UNKNOWN_CHUNK)};",
            f"    _out.revise = {{ call: {j(ADD_WRITES_CALL_HEAD)} + JSON.stringify({{ run_id: {run_id_js}, add_writes: _asked.map((_p) => ({{ chunk: _chunk, path: _p, reason: {j(ADD_WRITES_REASON)} }})) }}).replace(/'/g, \"'\\\\''\") + \"'\" }};",
            "  }",
            "  return _out;",
            "}",
        ]
    )


_HOST_NATIVE_NEEDLE = "JSON.stringify(_a)"


def _host_native_js(host: str) -> str:
    """`_HOST_NATIVE_JS` with the composing session's identity (`native_identity`) merged into the printed submit's args."""
    ident = json.dumps(native_identity(host))
    if _HOST_NATIVE_NEEDLE not in _HOST_NATIVE_JS:
        raise ValueError(f"_HOST_NATIVE_JS no longer carries {_HOST_NATIVE_NEEDLE!r}; the identity merge has nowhere to land")
    return _HOST_NATIVE_JS.replace(_HOST_NATIVE_NEEDLE, f"JSON.stringify(Object.assign(_a, {ident}))")


# JS twin of `host_native_call`, emitted only for a Workflow-less submitter so a Claude script is unchanged.
_HOST_NATIVE_JS = "\n".join(
    [
        "function _hostNativeCall(_call) {",
        "  const _m = typeof _call === 'string' && /^Workflow\\(\\{name: \"coordinator:engine-ask\", args: (\\{[\\s\\S]*\\})\\}\\)$/.exec(_call);",
        "  if (!_m) return _call;",
        "  let _a;",
        "  try { _a = JSON.parse(_m[1]); } catch (_e) { return _call; }",
        "  if (!_a || typeof _a !== 'object' || Array.isArray(_a)) return _call;",
        f"  return {json.dumps(INVOKE_SUBMIT + ' ')} + \"'\" + JSON.stringify(_a) + \"'\";",
        "}",
    ]
)


def refire_next_action_js(
    call_js: str,
    legacy_js: str,
    kind_js: str,
    detail_js: str,
    stage_js: str = "null",
    run_id_js: str = "_runId",
    sizing_js: str = "_sizingRel",
    host: str | None = None,
    stop_after_js: str = "null",
) -> str:
    """JS source of `function _refireNextAction()`, which finalises `_halted.next_action` in place.

    Every argument is a JS expression: `call_js` the one engine call string, `legacy_js` the
    halt's current next_action, `kind_js` its halted kind, `detail_js` the default detail,
    `stage_js` the resume handle rendered into `resume.stage`. Idempotent; leaves exempt and
    already-fanned halts alone. `host` defaults to `detect_host()` at emit time: a Workflow-less
    submitter gets the engine-ask call as the CLI submit (`_hostNativeCall`). `stop_after_js` is a JS
    expression: when it is a non-empty string the engine-ask refire's call args and the envelope carry
    it as `stop_after` (twin of `refire_next_action`'s `stop_after`); the default `"null"` emits the script
    unchanged.
    """
    j = json.dumps
    stamp = stop_after_js != "null"
    native_host = detect_host() if host is None else host
    native = native_host is not None
    return "\n".join(
        [
            _WITH_FOOTPRINT_JS,
            *([_WITH_STOP_AFTER_JS] if stamp else []),
            _replan_js(run_id_js),
            *([_host_native_js(native_host)] if native else []),
            "function _refireNextAction() {",
            "  if (!_halted || typeof _halted !== 'object') return;",
            _exit_route_js(run_id_js, sizing_js),
            f"  if ({j(list(NON_REFIRE_REFUSALS))}.includes(_halted.refused)) {{",
            f"    if (!(_halted.next_action && _halted.next_action.kind === {j(EXIT_KIND)})) _halted['next_action'] = _exitRoute(_halted.refused);",
            "    return;",
            "  }",
            "  if (_causeUnchangedByRefire()) {",
            f"    if (!(_halted.next_action && _halted.next_action.kind === {j(EXIT_KIND)})) _halted['next_action'] = _rosterExit();",
            "    return;",
            "  }",
            f"  if (typeof _halted[{j(REFIRE_FUTILE_KEY)}] === 'string' && _halted[{j(REFIRE_FUTILE_KEY)}]) {{",
            f"    if (!(_halted.next_action && _halted.next_action.kind === {j(EXIT_KIND)})) _halted['next_action'] = {{",
            f"      kind: {j(EXIT_KIND)}, route: {j(ROUTE_REVISE)},",
            f"      call: 'edit test_targets in ' + ({sizing_js} || 'the run sizing') + ' (a scoped test target for the code this run wrote), then refire',",
            f"      reason: 'The cause is unchanged by a refire: ' + _halted[{j(REFIRE_FUTILE_KEY)}] + '. Name a scoped test target in the test_targets field of the run sizing, then refire.' }};",
            "    return;",
            "  }",
            f"  let _hk = {kind_js};",
            f"  if ({j(list(ENVELOPE_EXEMPT_KINDS))}.includes(_hk)) return;",
            f"  if ({j(list(FANNED_KINDS))}.includes(_hk) && Array.isArray(_halted.fire) && _halted.fire.length) return;",
            f"  const _legacy = {legacy_js};",
            f"  if (_legacy && typeof _legacy === 'object' && _legacy.kind === {j(REFIRE_KIND)}) return;",
            f"  if (_legacy && typeof _legacy === 'object' && _legacy.kind === {j(REPLAN_KIND)}) return;",
            "  const _rk = typeof _hk === 'string' && !" + j(list(NO_REPLAN_HALTS)) + ".includes(_hk) ? _replanKind(_halted) : null;",
            f"  const _legacyKind = {j(LEGACY_INPUT_KIND)};",
            f"  const _byHalt = {j(INPUT_BY_HALT)};",
            f"  const _haltPhase = {j(HALT_PHASE)};",
            f"  const _phaseKey = (_k) => (typeof _k === 'string' && _k.startsWith({j(NO_SLICES_HALT_PREFIX)}) ? {j(REVIEW_NO_SLICES_HALT)} : typeof _k === 'string' && _k.startsWith({j(BRIEF_ABSENT_HALT_PREFIX)}) ? {j(REVIEW_BRIEF_ABSENT_HALT)} : _k);",
            "  let _input = null;",
            "  let _detail = null;",
            "  if (typeof _legacy === 'string') {",
            "    _detail = _legacy;",
            f"    if ({j([ALL_OWED_PREFIX, NEEDS_DOWNSTREAM_PREFIX])}.some((_p) => _legacy.startsWith(_p))) _input = {{ kind: 'em-discharge' }};",
            "  } else if (_legacy && typeof _legacy === 'object') {",
            "    _input = Object.assign({}, _legacy, { kind: _legacyKind[_legacy.kind] || _legacy.kind, legacy_kind: _legacy.kind });",
            f"    _detail = {detail_js};",
            "  }",
            "  if (!_input && _byHalt[_hk]) _input = { kind: _byHalt[_hk] };",
            "  if (_rk) { _input = Object.assign({}, _input && typeof _input === 'object' ? _input : {}, _replanInput(_halted)); _hk = _rk; }",
            "  _halted.next_action = {",
            f"    kind: _rk ? {j(REPLAN_KIND)} : {j(REFIRE_KIND)},",
            f"    op: _hk === {j(HALT_USAGE_LIMIT)} ? {j(OP_WORKFLOW_RESUME)} : {j(OP_ENGINE_ASK)},",
            f"    call: {'_hostNativeCall(' if native else ''}{'_withStopAfter(' if stamp else ''}_withFootprint({call_js}){', ' + stop_after_js + ')' if stamp else ''}{')' if native else ''},",
            f"    resume: Object.assign({{ run_id: {run_id_js}, sizing: {sizing_js}, halted: _hk, stage: {stage_js} }}, Object.prototype.hasOwnProperty.call(_haltPhase, _phaseKey(_hk)) ? {{ {j(RESUME_PHASE_KEY)}: _haltPhase[_phaseKey(_hk)] }} : {{}}),",
            "    input: _input,",
            *(
                [f"    detail: {j(refusal)} + (_detail === undefined || _detail === null ? '' : ' | ' + _detail),"]
                if native and (refusal := identity_refusal(native_host))
                else ["    detail: _detail === undefined ? null : _detail,"]
            ),
            f"    {APPLIED_KEY}: [(_rk ? 'replan ' : 're-arm ') + _hk + ' halt of run ' + {run_id_js} + (Object.prototype.hasOwnProperty.call(_haltPhase, _phaseKey(_hk)) ? ' at phase ' + _haltPhase[_phaseKey(_hk)] : ' as a full pass')],",
            f"    {REFUSED_KEY}: [],",
            "  };",
            *(
                [f"  {{ const _sa = {stop_after_js}; if (typeof _sa === 'string' && _sa && _halted.next_action.op === {j(OP_ENGINE_ASK)}) _halted.next_action.{STOP_AFTER_ENVELOPE_KEY} = _sa; }}"]
                if stamp
                else []
            ),
            "}",
        ]
    )
