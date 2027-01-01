"""``dispatch.record_halted_run_landed``: records a halted run as landed at a verified commit.

Params: ``run_id`` (string, required: the halted run), ``sha`` (string: one commit sha), ``shas``
(list of strings: further commit shas, unioned with ``sha``; at least one of the two is required),
``met_by`` (object, optional: ``{blocking row id: sha or {sha, command, observed} or {sha, pytest_node, observed}}``; each sha an ancestor-or-equal of HEAD
and equal to or after the halt commit, else the op refuses naming the row; recorded on the landed marker and echoed in the
reply). A row is credited only when its ``command`` re-runs green through ``requirements_ledger._rerun_wired_commands`` (the
judge's own re-run, at the main worktree root, under its shared 0.3s budget) and is a live path (``not-a-live-path``: a head
of ``true``/``echo``/``date``/``env``/``printenv``/``git``, or a head other than ``python``/``python3`` when the row's commit
changes a ``.py`` file); the proof is stored as ``met_by_wired: {row: {command, output}}`` beside ``met_by`` on every route and
echoed. A row whose only proof is a test instead names one git-tracked ``pytest_node`` (``path.py::name``): it credits only on
the engine's own fresh exact-selection ``test_leg_run`` all-pass evidence at the row's sha (``test_result_reuse``, read in-process; the op never
spawns pytest), stored as ``met_by_wired: {row: {command, pytest_node, output}}``. A bare sha, a missing field or a failed re-run credits nothing and is echoed under ``met_by_unwired: {row: reason}``;
a blocking row left uncredited refuses ``halt reason stands`` with a pasteable ``met_by`` and the run stays halted and
refirable. ``keep_open`` with every row unproved refuses with those reasons. A route with no standing halt lands without the
credit. Abbreviated ``sha``/``shas``/met_by shas resolve once, in ``_handler``,
``pending_oracle`` (object, optional: ``{blocking row id: {owner, closing_check: {command: argv list, expect},
requester_citation}}``; a row held open for an external oracle: stamped on the halt marker, one PM flag per new
entry, a row also in ``met_by`` refused, ``accepted_partial`` refused; each stamped row's closing check runs once per
call before the gate, and a pass stamps ``met_by_oracle`` and credits the row like ``met_by``; any row still pending
refuses ``pending external oracle`` with ``{ok: false, error, pending_oracle_rows, refire: {resume_run_id}}`` and the
marker stays ``halted`` and refirable. Verified closure can queue one ``resume_run_id`` refire for the delivery),
a marker whose ``blocking`` rows lack a ``met_by`` credit refuses ``halt reason stands``, and a marker whose
reason starts ``completion gate:`` refuses unless the run-outcome ``inline_review`` leaves ``completion_blockers`` empty,
``keep_open`` (bool, optional: with ``met_by``, credit those rows on a ``halted`` run's marker, merged into
its existing credits, and leave it halted; no sha or landing is needed; a running, landed or marker-less run
refuses; reply ``{ok, run_id, written: false, kept_open: true, met_by}`` with the merged credits),
``session_id`` (string, optional uuid: the calling session, used to find the run's review sidecar),
``in_run`` (bool, optional: close the calling run itself as already delivered; admits a ``running``
sibling status or a solo run with no halt marker, and refuses unless every manifest
``review_declared_paths`` entry has no delta between the manifest ``head_sha`` and HEAD and the
worktree; a marker-less run writes nothing and replies the not-applicable close),
``landed_under`` (string, optional run id: admits a run with no sibling status or halt record whose
work landed under that other run; the named run's marker must read ``landed`` at a sha matching
``sha``/``shas``, else the "never ran" refusal stands; writes nothing and replies the not-applicable close),
``foreign`` (list of path strings, optional: owed withheld paths holding only a concurrent run's hunks; voided,
kept-fingerprinted or not, only when another live or landed run (not this run or its predecessors) declares
the path in its manifest; echoed as ``foreign`` with ``foreign_owners``), ``dropped`` (list of path strings,
optional: owed withheld paths the landing deliberately left out; a path a sha changed is never voided by it;
echoed as ``dropped``). The records commit carries ``Withheld-Dropped: <path>`` and
``Withheld-Foreign: <path> <owning run id>`` trailers for them.
A run with no halt record but a run-open wave checkpoint closes when the sha changed every path that checkpoint
committed: one empty scoped commit stamps ``Checkpoint-Run-Closed:`` for its base (else the "never ran" refusal stands).
Each sha is a lowercase hex commit sha, full or abbreviated to at least 4
characters; an abbreviation must name exactly one commit and the reply and
recorded marker carry the full 40-hex sha. The run's sibling status must read
``halted`` (or already ``landed`` at the same sha; or ``running`` with no live run token, a launcher
gone before its close) and ``sha`` must be HEAD or an ancestor of HEAD,
merge-reached included. A solo run's marker may also read ``resumed`` when no live run's
ledger names it as ``resumed_from``. The write and the release of ``after`` successors are
``run_close.sibling_release``'s; this op never writes the sibling status file itself. A solo run has
no sibling status: its halt marker (``halted_run``) is read and rewritten to ``landed`` instead, and
the reply names that tracked path as ``recorded``; a sibling run's still-``halted`` marker is flipped
the same way. The cross-box record the flip writes (``halted.json``, under ``state/``; ``run-stage.json``, ``resume.json`` and ``prompts/`` stay local) is
committed in the same op as one scoped commit naming the run; the reply carries ``records_commit`` (its
sha), or ``records_commit_error`` when the commit refused (the landed write stands). That commit also
carries ``Checkpoint-Run-Closed:`` for the run's own checkpoint bases (``landing_integrity.closing_bases``: manifest,
recorded base, halt marker ``run_base_sha``, resumed chain), whether or not the marker names a plan; only after the
sha was verified an ancestor of HEAD. No write, no commit. Commit existence is an in-process object read, and ancestry and
abbreviation resolution are at most two batched git spawns; the close legs (``CLOSE_LEGS``) are
queued in a close-job record paid by one detached launch (``_launch``), never inline. The record is written only when the marker names a ``plan`` and no
close-job record exists yet.
Reply: ``{ok, run_id, sha, written, shas?, covers?, siblings?, recorded?, close, blocking_rows}`` or
``{ok: false, error, pending_oracle_rows?, refire?}``; a landing that credited rows through their closing check
also carries ``met_by_oracle``; ``blocking_rows`` is the marker's ``blocking`` register-row ids (not paths; the
withheld paths each sha carried are under ``covers``). When ``written``,
``shas`` is every verified full sha (``sha`` plus ``shas`` params, deduplicated) and ``covers`` maps
each to the withheld paths it changed (``{}`` when the run withholds nothing); ``sha`` is the newest.
When the halt marker records withheld paths (``run_artifacts.withheld``), ``sha`` must have changed
every one of them versus its first parent, or several shas must together (each changing at least one),
so recording landed cannot release the withheld-commit guard for a commit that never carried them; a
later follow-up commit that changed them qualifies. A withheld path a revision voided (``_voided_paths``) is
not owed and is echoed under ``voided``; so is a withheld path with no delta (same entry in the marker's
``run_base_sha`` tree and HEAD, working file equal to HEAD's blob; ``_clean_at_head``). The path match is case-insensitive (directory
components too) and a path counts as changed when either side of a rename carries its casefolded
name; ``covers`` keeps the marker's spelling. A set records its newest sha.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, NamedTuple, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops.dispatch_emit.rebind_contract import KEEP_OPEN

OP_NAME = "dispatch.record_halted_run_landed"

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_SHA_PREFIX = re.compile(r"[0-9a-f]{4,40}")
#: Param, reply key and halt-marker key: ``{blocking row id: full sha of the commit at or after the halt that met it}``.
MET_BY_FIELD = "met_by"
#: Param and halt-marker key: ``{blocking row id: {owner, closing_check, requester_citation}}``, a row held open pending an external oracle.
PENDING_ORACLE_FIELD = "pending_oracle"
#: Halt-marker key: ``{row id: {owner}}`` for each pending row whose closing check has passed.
MET_BY_ORACLE_FIELD = "met_by_oracle"
#: Reply and halt-marker key: ``{row id: {command, output}}`` for each ``met_by`` row whose command re-ran green.
MET_BY_WIRED_FIELD = "met_by_wired"
#: Reply key: ``{row id: reason}`` for each ``met_by`` row that credited nothing.
MET_BY_UNWIRED_FIELD = "met_by_unwired"
NOT_A_LIVE_PATH = "not-a-live-path"
EVIDENCE_BEFORE_COMMIT = "evidence-before-commit"
EVIDENCE_TIME_UNREADABLE = "evidence-time-unreadable"
COMMIT_TIME_UNREADABLE = "commit-time-unreadable"
MISSING_RECORDED_AT = "missing-recorded-at"
_TARGET_MISSING = re.compile(r"not found|no such file|not resolvable|cannot find|can't open file|no module named", re.I)
_INERT_HEADS = frozenset({"true", "echo", "date", "env", "printenv", "git"})
PYTEST_NODE_FIELD = "pytest_node"
PYTEST_NODE_MALFORMED = "pytest-node-malformed"
PYTEST_NODE_UNTRACKED = "pytest-node-untracked"
PYTEST_NODE_UNMEASURED = "pytest-node-unmeasured"
PYTEST_NODE_FAILED = "pytest-node-failed"
TWO_PROOF_FORMS = "met-by-two-proof-forms"
_PYTEST_NODE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py(?:::[A-Za-z_][A-Za-z0-9_.\[\]-]*)+")
_COMMAND_PLACEHOLDER = "<read-only command that exercises the row>"
_OBSERVED_PLACEHOLDER = "<its output>"


#: Close detail for a landing recorded on a run that never halted (stalled or staged): no marker exists to flip.
_NEVER_HALTED = "no halt record: the run never halted, so there is no marker to flip; landing {sha} verified and stands, nothing more to close"

#: close_background.BACKGROUND_LEGS order; review-stamp precedes plan-reconciliation, which fails
#: "no review stamp minted" without it.
CLOSE_LEGS = (
    "review-stamp", "coded-stamp", "sizing-ship", "plan-reconciliation", "deliverable-cascade", "close-commit",
    "scratch-reap",
)
_CLOSE_JOB_WINDOW_MINUTES = 5
#: Commits from HEAD searched for the commit that added a run's ``halted.json``.
_HALT_WALK_COMMITS = 2000
_HALT_RECORD_SUBJECT = re.compile(
    r"^warp: record halted (.+?) run artifacts(?: \(records only(?:; left out: .+)?\))?(?: \(process files\))?$"
)
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _launch(root: Path, run_id: str) -> bool:
    """Start the detached close job for *run_id*; False when it did not start."""
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    script = str(engine / "coordinator_core" / "ops" / "ceremony" / "close_background.py")
    params = json.dumps({"claimed_batons": [], "source_memo": None})
    return spawn_detached(
        str(engine), script, [run_id, "--root", str(root), "--params", params], site_free=True,
    )


def _withheld(marker: dict) -> list:
    """The marker's ``blocking`` register-row ids that are strings."""
    blocking = marker.get("blocking")
    return [b for b in blocking if isinstance(b, str)] if isinstance(blocking, list) else []


def _blocking_rows(marker: dict) -> list:
    """The marker's blocking register rows, including ledger-check items, for replies and credit gates."""
    rows = _withheld(marker)
    if marker.get("halted") == "ledger-check":
        for key in ("blocking_items", "items"):
            seq = marker.get(key)
            if isinstance(seq, list):
                rows.extend(
                    i["id"] for i in seq
                    if isinstance(i, dict) and isinstance(i.get("id"), str) and i["id"] not in rows
                )
    return rows


_met_by_rows = _blocking_rows


def _review_record(root: Path, run_id: str, session_id: Optional[str]) -> Optional[str]:
    """Repo-relative posix path of the run's review sidecar, or None when none resolves.

    Candidates, first existing file wins: ``inline_review.integration.sidecar`` (relative, posix, no
    ``..``, under *root*), then ``inline_review.integration_stem`` (a bare stem) at
    ``.coordinator-local/subagent-share/<session_id>/<stem>.md``. The stem carries no session, and
    *session_id* is the session calling this op, which need not be the one whose wave review wrote the
    sidecar; a mismatch resolves None, and the caller settles ``no-review-outcome``. That is the honest
    outcome, not a bug. One json read, at most two stats.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract

    return _review_record_in(root, session_id, ask_contract.read_run_outcome(root, run_id))


def _landed_without_verdict(root: Path, run_id: str, session_id: Optional[str]) -> bool:
    """True when no review record resolves and the run outcome carries no ``delivery.verdict``; one outcome read."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    outcome = ask_contract.read_run_outcome(root, run_id)
    if _review_record_in(root, session_id, outcome) is not None:
        return False
    inline_review = outcome.get("inline_review") if outcome else None
    delivery = inline_review.get("delivery") if isinstance(inline_review, dict) else None
    return not (isinstance(delivery, dict) and delivery.get("verdict"))


def _review_record_in(root: Path, session_id: Optional[str], outcome: Optional[dict]) -> Optional[str]:
    """``_review_record`` over an already-read run *outcome*."""
    inline_review = outcome.get("inline_review") if outcome else None
    if not isinstance(inline_review, dict):
        return None
    candidates: list[Path] = []
    integration = inline_review.get("integration")
    sidecar = integration.get("sidecar") if isinstance(integration, dict) else None
    if isinstance(sidecar, str) and sidecar and "\\" not in sidecar:
        parts = sidecar.split("/")
        if not sidecar.startswith("/") and ".." not in parts and not re.match(r"[A-Za-z]:", sidecar):
            candidates.append(root / sidecar)
    stem = inline_review.get("integration_stem")
    if (
        session_id and isinstance(stem, str) and stem and stem != ".." and "/" not in stem and "\\" not in stem
    ):
        candidates.append(root / ".coordinator-local" / "subagent-share" / session_id / f"{stem}.md")
    for path in candidates:
        try:
            rel = path.resolve().relative_to(root.resolve())
            if path.is_file():
                return rel.as_posix()
        except (OSError, ValueError):
            continue
    return None


def _sizing_plan(root: Path, run_id: str, marker: dict) -> Optional[str]:
    """The plan path the run's sizing names when the halt marker carries none (a commit-stage halt records no plan), else None.

    The sizing is the marker's ``sizing_rel`` or, absent that, the run's ``run.json`` ``sizing_rel``. The plan
    must be an existing file under *root*; one yaml read at most.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract

    sizing = marker.get("sizing_rel")
    try:
        if not isinstance(sizing, str) or not sizing:
            run = json.loads((ask_contract.record_dir(root, run_id) / "run.json").read_text(encoding="utf-8"))
            sizing = run.get("sizing_rel") if isinstance(run, dict) else None
        if not isinstance(sizing, str) or not sizing or sizing.startswith("/") or ".." in sizing.split("/"):
            return None
        import yaml

        data = yaml.safe_load((root / sizing).read_text(encoding="utf-8"))
        plan = data.get("plan") if isinstance(data, dict) else None
        if isinstance(plan, str) and plan and not plan.startswith("/") and ".." not in plan.split("/") and (root / plan).is_file():
            return plan
    except Exception:  # noqa: BLE001 -- an unreadable sizing names no plan
        return None
    return None


def _wired_proofs(root: Path, run_id: str, marker: dict) -> dict:
    """``{row id: {command, output}}`` the landing credited with a re-run proof (``met_by_wired``), from *marker* merged over the run's landed marker on disk (a solo landing stamps the proof after *marker* was read)."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    wired: dict = {}
    try:
        disk = halted_run._read(ask_contract.record_dir(root, run_id))
    except (OSError, ValueError):
        disk = None
    for source in (disk, marker):
        proof = source.get(MET_BY_WIRED_FIELD) if isinstance(source, dict) else None
        if isinstance(proof, dict):
            wired.update(proof)
    return {str(row): entry for row, entry in sorted(wired.items(), key=lambda kv: str(kv[0])) if isinstance(entry, dict) and entry.get("command")}


def _plan_id(root: Path, plan: str) -> Optional[str]:
    """The ``plan_id`` frontmatter of the repo-relative *plan*; None when unreadable or absent."""
    import yaml

    from coordinator_core.frontmatter.primitives import split_frontmatter

    try:
        split = split_frontmatter((root / plan).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n"))
        fm = (yaml.safe_load(split.fm_text) or {}) if split else {}
    except (OSError, yaml.YAMLError):
        return None
    value = fm.get("plan_id") if isinstance(fm, dict) else None
    return str(value) if value else None


def _apply_engine(
    root: Path, run_id: str, plan: Optional[str], review: object, engine: Optional[dict] = None,
) -> Optional[dict]:
    """`apply_engine_verdict` over *review* for this run, with XS read off the plan; *engine* is this
    call's earlier result, reused instead of a second run."""
    from coordinator_core.ops.dispatch_emit.engine_falsifier import apply_engine_verdict
    from coordinator_core.ops.dispatch_emit.terminal_commit_closeout import _close_kind

    try:
        text = (root / plan).read_text(encoding="utf-8", errors="replace") if plan else None
    except OSError:
        text = None
    return apply_engine_verdict(
        root, run_id, plan, review, _close_kind(text) == ("xs-s-run", False), engine=engine,
    )


def _record_wired_rejudge(
    root: Path, run_id: str, sha: str, marker: dict, plan: str, proofs: dict, session_id: Optional[str],
    engine_out: Optional[dict] = None,
) -> dict:
    """Write the one ``criterion-rejudge`` record the ledger's ``met_by_wired`` verdict stands for, so the judge-only review-stamp mints.

    Returns ``{"rejudge_record": <rel path>}``, or ``{"rejudge_error": <reason>}`` when the plan has no id, the
    record collides with an existing one, or the criterion is refused; never raises and never overwrites.
    """
    from coordinator_core.ops.dispatch_emit.reverify_delivery import record_criterion_rejudge

    plan_id = _plan_id(root, plan)
    if not plan_id:
        return {"rejudge_error": f"{plan} carries no plan_id"}
    base = marker.get("run_base_sha")
    rows = [
        {"id": row, "claim": "this-plan", "status": "met", "wired": True, "observed_ref": str(entry.get("command"))}
        for row, entry in proofs.items()
    ]
    observation = "; ".join(
        f"{row}: ledger met_by_wired: {entry.get('command')} -> {entry.get('output') or entry.get('observed') or ''}"
        f"{' (recorded_at ' + entry['recorded_at'] + ')' if entry.get('recorded_at') else ''}".strip()
        for row, entry in proofs.items()
    )
    criterion = {"status": "met", "observation": observation, "register_rows": rows}
    engine_out = {} if engine_out is None else engine_out
    engine_out["engine_run"] = _apply_engine(
        root, run_id, plan, {"criterion": criterion}, engine_out.get("engine_run"),
    )
    if criterion["status"] != "met":
        return {"rejudge_error": f"engine falsifier: {criterion['reason']}", "engine_refused": True}
    try:
        rel = record_criterion_rejudge(
            repo_root=root, plan_id=plan_id, head_sha=sha,
            criterion=criterion,
            session_id=session_id or "", run_base_sha=base if isinstance(base, str) and _FULL_SHA.fullmatch(base) else None,
            plan_path=plan,
        )
    except Exception as exc:  # noqa: BLE001 -- an exclusive-create collision or refusal is reported; the landing stands
        return {"rejudge_error": f"{type(exc).__name__}: {exc}"}
    return {"rejudge_record": rel}


def _changed_by_sha(root: Path, shas: list) -> dict:
    """``{sha: casefolded paths it changed against a parent}``, less the paths that sha's
    ``Checkpoint-Withheld:`` trailer names. One git spawn; an unreadable sha changes nothing."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_withheld

    out = _diff_by_sha(root, shas)
    common = resolve_git_common_dir(root)
    for sha, paths in out.items():
        held = checkpoint_withheld((commit_meta(common, sha) or {}).get("message") or "")
        paths -= {_tree_path(p).replace("\\", "/").casefold() for p in held}
    return out


def _unlanded_plan_rows(root: Path, plan: str, sha: str, shas: Optional[list] = None, run_id: Optional[str] = None,
                        *, strict: bool = False) -> list:
    """Ids of the *plan*'s spine rows the landing at *sha* (or any of *shas*) does not carry; ``[]`` when the plan reads no rows.

    A row is landed when its disposition is non-dispatchable, when it declares ``writes``/``writes_under``
    and *shas*, with the plan's checkpoints on HEAD's history that name the row, together changed every one of them,
    when an accepted ``em-discharge`` closes it, or when ``landed_run_rows.finished_rows`` credits it to *run_id*. A row
    declaring neither, with an open disposition, is unproven and counts as unlanded. A path a sha's
    ``Checkpoint-Withheld:`` trailer names is not changed by it. An unreadable plan or commit reports no rows, so the close behaves as before.
    With ``strict`` an unreadable plan or commit raises, and so does a plan whose rows cannot be located.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import DISPOSITION_ALIASES, NON_DISPATCHABLE_DISPOSITIONS
    from coordinator_core.ops.plan_tasks_render import load_rows

    try:
        plan_text = (root / plan).read_text(encoding="utf-8")
        loaded = load_rows(plan_text)
        if strict and loaded.status is not LocateStatus.LOCATED:
            raise ValueError(f"{plan}: task rows not located")
        rows = [r for r in loaded.rows if isinstance(r, dict) and r.get("id")] if loaded.status is LocateStatus.LOCATED else []
        pending = [
            r for r in rows
            if DISPOSITION_ALIASES.get(r.get("disposition") or "open", r.get("disposition") or "open") not in NON_DISPATCHABLE_DISPOSITIONS
        ]
        # *sha* goes last: finished_rows reads an unchanged file's existence at the last one.
        ordered = [*(s for s in dict.fromkeys(shas or []) if s != sha), sha]
        carried = set().union(*_changed_by_sha(root, ordered).values()) if pending else set()
    except Exception:  # noqa: BLE001 -- an unreadable plan names no open rows
        if strict:
            raise
        return []

    def _list(value: Any) -> list:
        return [str(v).replace("\\", "/").casefold().rstrip("/") for v in ([value] if isinstance(value, str) else value or [])]

    def _holds(row: dict, paths: set) -> bool:
        files, dirs = _list(row.get("writes")), _list(row.get("writes_under"))
        return bool(files or dirs) and all(f in paths for f in files) and all(any(c.startswith(d + "/") for c in paths) for d in dirs)

    open_rows = [r for r in pending if not _holds(r, carried)]
    by_checkpoint = _checkpoint_carried(root, plan, plan_text, [str(r["id"]) for r in open_rows if r.get("writes") or r.get("writes_under")])
    unlanded = [str(r["id"]) for r in open_rows if not _holds(r, carried | by_checkpoint.get(str(r["id"]), set()))]
    if unlanded and run_id:
        from coordinator_core.ops.dispatch_emit.landed_run_rows import finished_rows

        try:
            done = finished_rows(root, run_id, plan_text, carried, ordered)
        except Exception:  # noqa: BLE001 -- an unreadable run record credits nothing
            done = {}
        unlanded = [i for i in unlanded if i not in done]
    if unlanded:
        from coordinator_core.ops.dispatch_emit.spine_read import drop_em_discharged

        try:
            unlanded = drop_em_discharged(root / plan, plan_text, pending, unlanded)
        except Exception:  # noqa: BLE001 -- an unreadable sidecar discharges nothing
            pass
    return unlanded


def _checkpoint_carried(root: Path, plan: str, plan_text: str, row_ids: list) -> dict:
    """``{row id: paths}`` its newest same-plan checkpoint on HEAD's first-parent history changed; a row no checkpoint names is absent."""
    if not row_ids:
        return {}
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_rows_landed, plan_created_floor

    try:
        walk = checkpoint_rows_landed(root, plan, head_sha(root) or "", frozenset(row_ids), floor_epoch=plan_created_floor(plan_text))
        return {i: paths for csha, ids in walk.landed.items() for paths in [_carried_paths(root, [csha])] for i in ids}
    except Exception:  # noqa: BLE001 -- unreadable history proves nothing: the rows stay unlanded
        return {}


def _close_inputs(root: Path, plan: str, sha: str, shas: Optional[list], run_id: Optional[str] = None) -> dict:
    """The close-job inputs the accepted record's evidence decides: ``landed_shas`` (when it names any) and ``incomplete`` (the unproven rows)."""
    full = [s for s in dict.fromkeys(shas or []) if isinstance(s, str) and _FULL_SHA.fullmatch(s)]
    unproven = _unlanded_plan_rows(root, plan, sha, full, run_id)
    return {**({"landed_shas": full} if full else {}), **({"incomplete": unproven} if unproven else {})}


def _queue_close(
    root: Path, run_id: str, sha: str, marker: Optional[dict], session_id: Optional[str], shas: Optional[list] = None,
    engine_run: Optional[dict] = None,
) -> dict:
    """The reply's ``close`` and ``withheld`` for a run just recorded landed at *sha*.

    Writes the close-job record and launches it once; a failed write or launch reports
    ``launched: false`` and never fails the op. With a resolvable review record the review-stamp leg
    is queued and handed it; a landing carrying ``met_by_wired`` proof with no record queues it for the judge-only mint and
    hands the wired row ids as ``ledger_met``/``ledger_judged``; otherwise that leg is settled ``review skipped: no-review-outcome``.
    """
    from datetime import datetime, timedelta

    from coordinator_core.ops.dispatch_emit import run_close

    marker = marker if isinstance(marker, dict) else {}
    withheld = _blocking_rows(marker)
    plan = marker.get("plan") or _sizing_plan(root, run_id, marker)
    if not isinstance(plan, str) or not plan:
        return {"close": {"status": "not-applicable", "detail": "halt record names no plan"}, "blocking_rows": withheld}
    base = marker.get("run_base_sha")
    deadline = datetime.now().astimezone() + timedelta(minutes=_CLOSE_JOB_WINDOW_MINUTES)
    try:
        record = _review_record(root, run_id, session_id)
        proofs = _wired_proofs(root, run_id, marker)
        wired_ids = sorted(proofs)
        rejudge: dict = {}
        engine_out: dict = {"engine_run": engine_run}
        if record is not None:
            queued, settled, inputs = CLOSE_LEGS, None, {"review_record": record}
        elif wired_ids:
            rejudge = _record_wired_rejudge(root, run_id, sha, marker, plan, proofs, session_id, engine_out)
            queued, settled = CLOSE_LEGS, None
            inputs = {"ledger_met": "met: " + ", ".join(wired_ids), "ledger_judged": wired_ids}
            if rejudge.get("engine_refused"):
                inputs = {"ledger_judged": wired_ids}
        else:
            queued = tuple(leg for leg in CLOSE_LEGS if leg != "review-stamp")
            settled = {"review-stamp": run_close.review_skipped("no-review-outcome")}
            inputs = None
        evidence = _close_inputs(root, plan, sha, shas, run_id)
        if evidence:
            inputs = {**(inputs or {}), **evidence}
        # This job carries no criterion, so the flip reads the engine's result from its inputs.
        engine_run = engine_out["engine_run"] or _apply_engine(root, run_id, plan, {"criterion": {}})
        inputs = {**(inputs or {}), "engine_run": engine_run}
        job = run_close.write_close_job(
            root, run_id, queued, deadline,
            session_id=session_id,
            plan_rel=plan,
            terminal_sha=sha,
            run_base_sha=base if isinstance(base, str) and _FULL_SHA.fullmatch(base) else None,
            settled=settled,
            inputs=inputs,
        )
    except Exception as exc:  # noqa: BLE001 -- the landed write stands; the close reports itself
        return {
            "close": {"job": None, "launched": False, "queued": list(CLOSE_LEGS), "error": f"{type(exc).__name__}: {exc}"},
            "blocking_rows": withheld,
        }
    launch_error = None
    try:
        launched = bool(_launch(root, run_id))
    except Exception as exc:  # noqa: BLE001 -- the job record stands; the reply reports launched: false
        launched = False
        launch_error = f"{type(exc).__name__}: {exc}"
    close = {"job": job, "launched": launched, "queued": list(queued)}
    if launch_error is not None:
        close["error"] = launch_error
    close.update(rejudge)
    if evidence.get("incomplete"):
        close["unproven_rows"] = evidence["incomplete"]
    return {"close": close, "blocking_rows": withheld}


def _trailer_tail(claims: Optional[dict]) -> str:
    """One ``Withheld-Dropped:`` / ``Withheld-Foreign:`` line per path in the echo *claims*, newline-joined; ``""`` when none."""
    owners = (claims or {}).get("foreign_owners") or {}
    lines = [f"Withheld-Dropped: {p}" for p in (claims or {}).get("dropped") or []]
    lines += [f"Withheld-Foreign: {p} {owners.get(p, '?')}" for p in (claims or {}).get("foreign") or []]
    return "\n".join(lines)


def _commit_records(
    root: Path, run_id: str, record_dir: Path, sha: str, verified: bool = False, allow_empty: bool = False,
    claims: Optional[dict] = None, covered: Optional[set] = None,
) -> dict:
    """Commit the landed flip's cross-box records (`is_cross_box_record`: halted.json, kept.json; run-stage.json, resume.json and prompts/ stay local) in one scoped commit naming *run_id*, via ``commit_close_records``.

    ``verified`` (the sha was checked an ancestor of HEAD) adds ``Checkpoint-Run-Closed:`` trailers for the run's bases.
    *claims* (a ``_verify`` echo) adds ``Withheld-Dropped:`` / ``Withheld-Foreign:`` trailers for the paths the caller voided.
    ``allow_empty`` anchors the commit on the run's ``manifest.json`` and lets it carry no diff, so the closure lands for a run with no record file to flip.

    Returns ``{"records_commit": sha}``; ``{}`` when nothing changed or the record dir is untracked
    scratch; ``{"records_commit_error": ...}`` on a refusal, which never fails the landed write.
    """
    from coordinator_core.ops.dispatch_emit.halted_run_close_commit import commit_close_records

    return commit_close_records(
        root, run_id, record_dir, f"dispatch.record_halted_run_landed: {run_id} landed at {sha[:12]}",
        closed=verified, allow_empty=allow_empty, extra_trailers=_trailer_tail(claims), covered=covered,
    )


def _released_fires(root: Path, run_id: str, reply: Optional[dict]) -> list:
    """Each fire call the close frees, once: *reply*'s ``released``, else a read-only ``release_view`` of the run's parent.

    A reaped sibling status makes ``sibling_release`` yield None, so the parent is read from scratch, then from the
    tracked per-run copy.
    """
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close

    released = list((reply or {}).get("released") or [])
    if not released:
        base = Path(root)
        parent_id = run_close._own_parent_id(base, run_id, contract)
        parent = run_close._load_parent(base, parent_id, contract) if parent_id else None
        if parent is None and parent_id:
            copy = run_close._read_json(base / contract.run_parent_copy_rel(run_id))
            try:
                parent = contract.ParentRecord.from_json(copy) if copy else None
            except (ValueError, KeyError, TypeError):
                parent = None
        if parent is not None:
            released = list(run_close.release_view(base, parent, own_run_id=run_id)[1].get("released") or [])
    return list(dict.fromkeys(released))


def _with_next_action(root: Path, run_id: str, out: dict, reply: Optional[dict] = None) -> dict:
    """*out* with ``next_action`` naming each released successor fire call, once; unchanged when none is freed."""
    fires = _released_fires(root, run_id, reply)
    if fires:
        calls = ", then ".join(f"`{call}`" for call in fires)
        out["next_action"] = f"Next step, the only one: call {calls}, once each."
        out["released"] = fires
    return out


def _close_landed(
    root: Path, run_id: str, sha: str, session_id: Optional[str], verified: bool = False, claims: Optional[dict] = None,
    shas: Optional[list] = None, engine_run: Optional[dict] = None,
) -> dict:
    """Flip a still-``halted`` or ``resumed`` marker to landed and commit its records, then queue the close unless a job record exists."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, run_close

    without_verdict = _landed_without_verdict(root, run_id, session_id)
    out: dict = {"landed_without_verdict": without_verdict}
    try:
        record_dir = ask_contract.record_dir(root, run_id)
    except ValueError:
        return {**out, "close": {"status": "not-applicable", "detail": "no halt record"}, "blocking_rows": []}
    marker = halted_run._read(record_dir)
    if marker is not None and marker.get("status") in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        if halted_run.mark_landed(record_dir, sha, without_verdict=without_verdict):
            out["recorded"] = (record_dir / halted_run.HALTED_FILE).relative_to(root).as_posix()
            out.update(_commit_records(root, run_id, record_dir, sha, verified, claims=claims))
    out.update(_release_stage_waiters(root, run_id))
    if marker is None:
        return {**out, "close": {"status": "not-applicable", "detail": _NEVER_HALTED.format(sha=sha[:12])}, "blocking_rows": []}
    shas = shas if shas is not None else (claims or {}).get("shas")
    stem = run_close.resolve_close_job_stem(root, run_id)
    if stem is not None:
        return {**out, **_existing_close(root, run_id, stem, marker, shas, engine_run)}
    return {**out, **_queue_close(root, run_id, sha, marker, session_id, shas, engine_run)}


def _blocked_waiters(root: Path, run_id: str) -> list:
    """Wait records of the stage-wait siblings still blocked on *run_id*: one directory listing, no spawn."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    directory = stage_wait._wait_dir(root)
    if directory is None:
        return []
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return []
    waiters = []
    for name in names:
        record = stage_wait.read(root, name[: -len(".json")])
        if record and not record.get("started") and run_id in (record.get("blockers") or ()):
            waiters.append(record)
    return waiters


def _newer_run_of_sizing(root: Path, waiter: dict, record_names: list) -> Optional[str]:
    """The run id of a non-shell record dir for the waiter's sizing minted after the waiter, else None.

    A resubmission of the same work mints a ``warp-<sizing stem>-<stamp>`` run; releasing the held
    waiter beside it would run the work twice.
    """
    from pathlib import PurePosixPath

    from coordinator_core.ops.dispatch_emit import halted_run, run_token, stopped_runs
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    sizing = waiter.get("sizing_rel") or (run_token._read_rec(root, waiter["run_id"]) or {}).get("sizing_rel")
    held_at = stopped_runs._stamp_epoch(waiter["run_id"])
    if not (isinstance(sizing, str) and sizing) or held_at is None:
        return None
    prefix = f"warp-{PurePosixPath(halted_run._norm(sizing)).stem}-"
    for name in record_names:
        if not name.startswith(prefix) or not halted_run._STAMP.fullmatch(name[len(prefix):]):
            continue
        stamp = stopped_runs._stamp_epoch(name)
        if stamp is not None and stamp > held_at and not halted_run._is_shell(root / RECORD_DIR_ROOT / name):
            return name
    return None


def _release_stage_waiters(root: Path, run_id: str) -> dict:
    """Retire *run_id*'s run token and wake the stage-wait siblings parked behind it (``run_token.discard``).

    A waiter superseded (a ``superseded`` marker, or a newer run of its sizing) is never woken: its wait
    record is cleared and the reply names it under ``stage_waiters.skipped``. ``{}`` when nothing waited
    and no token was live. Never raises: a release failure leaves the landed write standing.
    """
    import logging

    from coordinator_core.ops.dispatch_emit import run_token, stage_wait
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    try:
        waiters = _blocked_waiters(root, run_id)
        if not waiters and not run_token.is_live(root, run_id):
            # A waiter may name this run through a spool blocker `_blocked_waiters` does not read.
            run_token._wake_stage_waiters(root, run_id)
            return {}
        try:
            record_names = sorted(os.listdir(root / RECORD_DIR_ROOT)) if waiters else []
        except OSError:
            record_names = []
        released, skipped = [], []
        for waiter in waiters:
            by = contract.read_superseded_by(root, waiter["run_id"]) or _newer_run_of_sizing(root, waiter, record_names)
            if by:
                stage_wait.clear(root, waiter["run_id"])
                skipped.append({"run_id": waiter["run_id"], "superseded_by": by})
            else:
                released.append(waiter["run_id"])
        run_token.discard(root, run_id)
        reply: dict = {}
        if released:
            reply["released"] = released
        if skipped:
            reply["skipped"] = skipped
        return {"stage_waiters": reply} if reply else {}
    except Exception:  # noqa: BLE001 -- the landed write stands
        logging.getLogger(__name__).warning("stage-waiter release after %s landed failed", run_id, exc_info=True)
        return {}


def _reachable_shas(root: Path, shas: Optional[list]) -> list:
    """The full commit shas of *shas* that are ancestors of HEAD; a sha that is not is dropped, never trusted."""
    full = [s for s in dict.fromkeys(shas or []) if isinstance(s, str) and _FULL_SHA.fullmatch(s)]
    if not full:
        return []
    from coordinator_core import git_ancestry
    from coordinator_core.git.git_state import head_sha

    head = head_sha(root)
    if not head:
        return []
    read_ok, reached = git_ancestry.ancestors_of(full, head, cwd=str(root))
    return [s for s in full if s in reached] if read_ok else []


#: The legs a changed landing record re-decides: the stamp that credits rows, the ship that follows it, the reconciliation that checks them.
_EVIDENCE_LEGS = ("coded-stamp", "sizing-ship", "plan-reconciliation")


def _refresh_close_evidence(root: Path, stem: str, shas: Optional[list], legs: dict) -> tuple[list, list]:
    """``(legs to requeue, unproven rows)`` after the job's inputs take the accepted record's shas; ``([], [])`` when nothing changed.

    Idempotent: an unchanged ``landed_shas`` and ``incomplete`` amend nothing."""
    from coordinator_core.ops.dispatch_emit import run_close

    record = run_close._load(root, stem) or {}
    plan, terminal = record.get("plan_rel"), record.get("terminal_sha")
    full = _reachable_shas(root, shas)
    if not full or not isinstance(plan, str) or not isinstance(terminal, str):
        return [], []
    evidence = _close_inputs(root, plan, terminal, full, run_close.bare_run_id(stem))
    held = record.get("inputs") if isinstance(record.get("inputs"), dict) else {}
    unproven = list(evidence.get("incomplete") or [])
    if all(held.get(k) == evidence.get(k) for k in ("landed_shas", "incomplete")):
        return [], unproven
    run_close.amend_close_job(
        root, stem, inputs={"landed_shas": evidence.get("landed_shas"), "incomplete": evidence.get("incomplete")},
    )
    return [leg for leg in _EVIDENCE_LEGS if leg in legs], unproven


def _record_engine_on_job(root: Path, stem: str, marker: dict, engine_run: Optional[dict]) -> None:
    """Give a close job with no engine result, or a failed or undecided one, a fresh result, so its requeued implemented flip can decide."""
    from coordinator_core.ops.dispatch_emit import run_close
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_owed

    record = run_close._load(root, stem) or {}
    if not engine_run_owed(record):
        return
    held = record.get("criterion")
    criterion = dict(held) if isinstance(held, dict) else {}
    plan = record.get("plan_rel") or marker.get("plan")
    result = _apply_engine(root, run_close.bare_run_id(stem), plan, {"criterion": criterion}, engine_run)
    if isinstance(held, dict):
        run_close.amend_close_job(root, stem, criterion=criterion)
    else:
        run_close.amend_close_job(root, stem, inputs={"engine_run": result})


def _existing_close(
    root: Path, run_id: str, stem: str, marker: dict, shas: Optional[list] = None, engine_run: Optional[dict] = None,
) -> dict:
    """The reply's ``close`` and ``blocking_rows`` when a close-job record already exists.

    A leg that failed (including one still queued past the deadline) is requeued under a fresh deadline and the
    detached close relaunched; a failed relaunch replies ``next_action``, the command that pays them. A leg queued
    inside the deadline is a job in flight and a settled record is finished: both reply ``not-applicable``.
    """
    from datetime import datetime, timedelta

    from coordinator_core.ops.dispatch_emit import run_close

    withheld = _blocking_rows(marker)
    now = datetime.now().astimezone()
    legs = run_close.read_close_job(root, stem, now)
    unpaid = [leg for leg, result in legs.items() if result.status == "failed"]
    try:
        again, unproven = _refresh_close_evidence(root, stem, shas, legs)
    except Exception:  # noqa: BLE001 -- the recorded evidence stands; the requeue below reports itself
        again, unproven = [], []
    unpaid = [leg for leg in legs if leg in unpaid or leg in again]
    if not unpaid:
        return {
            "close": {"status": "not-applicable", "detail": "close job already recorded", **({"unproven_rows": unproven} if unproven else {})},
            "blocking_rows": withheld,
        }
    command = (
        f"python coordinator_core/ops/ceremony/close_background.py {run_id} --root . "
        "--params '{\"claimed_batons\": [], \"source_memo\": null}'"
    )
    try:
        if "plan-reconciliation" in unpaid:
            _record_engine_on_job(root, stem, marker, engine_run)
        run_close.amend_close_job(
            root, stem, queue=[leg for leg in unpaid if leg in run_close.RUN_BOUND_LEGS],
            deadline=now + timedelta(minutes=_CLOSE_JOB_WINDOW_MINUTES),
        )
    except Exception as exc:  # noqa: BLE001 -- the landed write stands; the close reports itself
        return {
            "close": {"status": "unpaid", "unpaid": unpaid, "launched": False, "error": f"{type(exc).__name__}: {exc}", "next_action": command},
            "blocking_rows": withheld,
        }
    launch_error = None
    try:
        launched = bool(_launch(root, run_id))
    except Exception as exc:  # noqa: BLE001 -- the requeue stands; the reply reports launched: false
        launched = False
        launch_error = f"{type(exc).__name__}: {exc}"
    close: dict = {"job": run_close.close_job_path(stem), "launched": launched, "queued": unpaid, "requeued": True}
    if launch_error is not None:
        close["error"] = launch_error
    if not launched:
        close["next_action"] = command
    if unproven:
        close["unproven_rows"] = unproven
    return {"close": close, "blocking_rows": withheld}


def _live_successor(root: Path, run_id: str) -> Optional[str]:
    """The id of a live run whose ledger resumes *run_id*, else None.

    Trap: a successor must hold a live token, so candidates come from the live-token set, never a
    listing of the run roots — those hold thousands of dirs, and one ledger read per dir hung the
    close past its 30s budget (4909 dirs, 2026-11-21)."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    live = sorted({r["run_id"] for r in run_token.live_records(root)} - {run_id})
    for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        for name in live:
            cand = root / base / name
            if not cand.is_dir():
                continue
            ledger = rl.read_run(cand)
            if ledger and ledger.get(rl.RESUMED_FROM_FIELD) == run_id and not _terminal(cand):
                return cand.name
    return None


def _terminal(cand: Path) -> bool:
    """True when the run dir records the run landed, closed (abandoned) or halted, or never left `minted`: its token's TTL is not liveness then."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    marker = halted_run._read(cand)
    if marker is not None and marker.get("status") in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
        return True
    if halted_run._is_shell(cand):
        return True
    try:
        stage = json.loads((cand / RUN_STAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(stage, dict) and stage.get("stage") in ("halted", "landed")


def _launcher_gone(root: Path, run_id: str) -> bool:
    """True when no launcher can still be driving *run_id*: its token is not live, or its run dir records a terminal stage.

    Trap: a halted or abandoned run keeps an unclaimed in-TTL token (nothing redeems it), so the
    token alone reads such a run as live; the run dir's own terminal record settles it. A still-``halted``
    ``halted.json`` marker counts too, since a refusal-halted run re-armed as a full pass keeps its
    marker while ``run-stage.json`` drifts back to ``staged``.
    A ``resumed`` marker never counts: a successor owns the run.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, run_token

    if not run_token.is_live(root, run_id):
        return True
    try:
        record_dir = ask_contract.record_dir(root, run_id)
    except ValueError:
        return False
    marker = halted_run._read(record_dir)
    if marker is not None and marker.get("status") == halted_run.STATUS_RESUMED:
        return False
    if _terminal(record_dir) and not halted_run._is_shell(record_dir):
        return True
    return marker is not None and marker.get("status") == halted_run.STATUS_HALTED


def _hand_landed(root: Path, run_id: str, shas: list) -> bool:
    """True when *shas* changed every ``review_declared_paths`` entry of the run's manifest: its work landed by hand while its status still reads running.

    An unreadable manifest or an empty declared set is not evidence. One git spawn.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract

    try:
        doc = json.loads((ask_contract.record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    declared = doc.get("review_declared_paths") if isinstance(doc, dict) else None
    paths = {p.replace("\\", "/").casefold() for p in declared if isinstance(p, str) and p} if isinstance(declared, list) else set()
    return bool(paths and shas) and paths <= _carried_paths(root, shas)


_REPO_QUALIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]+:(?=[^/\\])")


def _tree_path(path: str) -> str:
    """*path* without a leading ``<repo>:`` qualifier (a withheld entry may name its repo); a one-letter drive prefix is kept.

    The qualifier is only stripped here; ``_own_tree_path`` decides whether it names the run's repo.
    """
    return _REPO_QUALIFIER.sub("", path, count=1)


def _own_tree_path(root: Path, path: str, _seen: Optional[dict] = None) -> Optional[str]:
    """The run-repo tree path of *path*, or None when its ``<repo>:`` qualifier names another repo.

    A qualifier is the run's own when it matches the root's directory name or the machine registry
    (``repos.<name>``) resolves it to *root*. Anything else is a foreign repo's path and stays owed.
    """
    if not _REPO_QUALIFIER.match(path):
        return path
    qualifier = path.partition(":")[0]
    seen = _seen if _seen is not None else {}
    if qualifier not in seen:
        own = qualifier.casefold() == root.name.casefold()
        if not own:
            try:
                import os

                from coordinator_core.machine_resolver import registry_get

                reg = registry_get("repos." + qualifier.casefold().replace("-", "_"))
                own = bool(reg) and os.path.normcase(os.path.realpath(reg)) == os.path.normcase(os.path.realpath(str(root)))
            except Exception:  # noqa: BLE001 -- an unresolvable qualifier is foreign
                own = False
        seen[qualifier] = own
    return _tree_path(path) if seen[qualifier] else None


def _casefolded_entries(load_dir, root_tree: str, path: str) -> Optional[frozenset]:
    """Every tree entry under *root_tree* whose path casefolds to *path*, as ``{(exact_path, mode, oid)}``.

    *load_dir* maps a tree sha to its parsed entries (None when unreadable). Directory components
    match casefolded too; the exact spelling is in the key so a case-only rename, which keeps the
    blob oid, still differs. None when any tree on the way is unreadable.
    """
    parts = path.casefold().split("/")
    frontier = [("", root_tree)]
    found: set = set()
    for i, part in enumerate(parts):
        nxt = []
        for prefix, tree_sha in frontier:
            entries = load_dir(tree_sha)
            if entries is None:
                return None
            for name, (mode, oid) in entries.items():
                if name.casefold() != part:
                    continue
                full = f"{prefix}/{name}" if prefix else name
                if i == len(parts) - 1:
                    found.add((full, mode, oid))
                elif mode == 0o40000:
                    nxt.append((full, oid))
        frontier = nxt
    return frozenset(found)


_VOID_WORDING = re.compile(r"\bvoid\b|never added|remove from this run's diff", re.IGNORECASE)
_CLOSED_ROW = ("voided", "wont_do")


def _voided_paths(root: Path, marker: Optional[dict], withheld: list) -> set:
    """The *withheld* paths a revision voided, so the landing record does not owe them.

    A path is voided when every plan row declaring it is closed ``voided``/``wont_do``, or when a live
    revision-origin register row of the marker's sizing carries void wording and names the path's file
    name or, for a hyphenated or underscored directory, its parent directory. An unreadable plan or
    sizing voids nothing, so the landing check stays strict.

    Trap: void wording and the name need only co-occur in one revision row's text, and a hyphenated or
    underscored parent directory name voids every withheld file under it, so a revision that merely
    mentions such a directory beside "void" releases all of its files.
    """
    if not isinstance(marker, dict):
        return set()
    voided: set = set()
    plan = marker.get("plan")
    if isinstance(plan, str) and plan:
        try:
            from coordinator_core.frontmatter.body_blocks import LocateStatus
            from coordinator_core.ops.plan_tasks_render import load_rows

            loaded = load_rows((root / plan).read_text(encoding="utf-8"))
            rows = [r for r in loaded.rows if isinstance(r, dict)] if loaded.status is LocateStatus.LOCATED else []
        except Exception:  # noqa: BLE001 -- an unreadable plan voids nothing
            rows = []
        for p in withheld:
            declaring = []
            for r in rows:
                raw = r.get("writes") or []
                if p.casefold() in {str(w).replace("\\", "/").casefold() for w in ([raw] if isinstance(raw, str) else raw)}:
                    declaring.append(r.get("disposition"))
            if declaring and all(d in _CLOSED_ROW for d in declaring):
                voided.add(p)
    sizing = marker.get("sizing_rel")
    if isinstance(sizing, str) and sizing:
        try:
            import yaml

            from coordinator_core.ops import requirement_register as rr
            from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

            reg = (yaml.safe_load((root / sizing).read_text(encoding="utf-8")) or {}).get("requirement_register") or {}
            texts = [
                str(r.get(rr.ROW_TEXT) or "").casefold() for r in reg.get("rows") or []
                if isinstance(r, dict)
                and rl._origin(r.get(rr.ROW_ANCHOR))[0] == rl.ORIGIN_REVISION
                and r.get(rr.ROW_STATUS) not in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED)
                and _VOID_WORDING.search(str(r.get(rr.ROW_TEXT) or ""))
            ]
        except Exception:  # noqa: BLE001 -- an unreadable sizing voids nothing
            texts = []
        for p in withheld:
            parts = p.casefold().split("/")
            names = [parts[-1]] + ([parts[-2]] if len(parts) > 1 and re.search(r"[-_]", parts[-2]) else [])
            if any(re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w-])", t) for t in texts for n in names):
                voided.add(p)
    return voided


def _clean_at_head(root: Path, common, load_dir, paths: list, base: Optional[str]) -> set:
    """The *paths* with no delta: identical in the run's base tree and HEAD, and the working-tree file hashes to HEAD's blob (or is absent from both, or present untracked and git-ignored).

    In-process reads only. No recorded *base*, an unreadable tree, a symlink or a case-variant tree
    entry leaves the path owed.
    """
    import hashlib

    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_state import head_sha

    head = head_sha(root)
    meta = commit_meta(common, head) if head else None
    base_meta = commit_meta(common, base) if base else None
    if not meta or not meta.get("tree") or not base_meta or not base_meta.get("tree"):
        return set()
    clean: set = set()
    seen: dict = {}
    matcher = None
    for p in paths:
        tp = _own_tree_path(root, p, seen)
        if tp is None:
            continue
        entries = _casefolded_entries(load_dir, meta["tree"], tp)
        if entries is None or len(entries) > 1 or entries != _casefolded_entries(load_dir, base_meta["tree"], tp):
            continue
        target = root / tp
        try:
            if not entries:
                if not target.exists() and not target.is_symlink():
                    clean.add(p)
                elif target.is_file() and not target.is_symlink():
                    from coordinator_core.git.ignore_match import IgnoreMatcher

                    matcher = matcher or IgnoreMatcher(root)
                    if matcher.ignored(tp, False):
                        clean.add(p)
                continue
            (exact, mode, oid), = entries
            if exact != tp or mode & 0o170000 != 0o100000 or not target.is_file() or target.is_symlink():
                continue
            data = target.read_bytes()
            # core.autocrlf checks out CRLF over an LF blob; git status calls that clean, so do we.
            for body in (data, data.replace(b"\r\n", b"\n")) if b"\r\n" in data else (data,):
                if hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest() == oid:
                    clean.add(p)
                    break
        except OSError:
            continue
    return clean


_UNTOUCHED_WORDING = re.compile(
    r"needed no change|no change (?:was )?(?:needed|made)|\bunchanged\b|\buntouched\b|not authored here"
    r"|not (?:edited|modified) (?:here|by this)",
    re.IGNORECASE,
)


def _note_blocks(text: str) -> list:
    """The delivery note split into blank-line paragraphs and, inside them, bullets with their continuation lines."""
    blocks: list = []
    for para in re.split(r"\n\s*\n", text):
        current: list = []
        for line in para.splitlines():
            if re.match(r"\s*(?:[-*]|\d+\.)\s", line) and current:
                blocks.append(" ".join(current))
                current = []
            current.append(line.strip())
        if current:
            blocks.append(" ".join(current))
    return blocks


def _unauthored_paths(root: Path, run_id: str, record_dir: Path, paths: list) -> set:
    """The unchanged *paths* the run never authored a hunk on, so the landing record does not owe them.

    Excused when the run's current bytes equal its ``write_baseline`` print (it left the path as it
    found it, the delta is foreign), or when the run's delivery note carries one bullet naming the
    path and saying it was left unchanged. Refused either way when the path is in the baseline,
    differs from it, and equals a blob ``kept.json`` fingerprints for the run (its own uncommitted
    hunks). Reads only; any unreadable evidence excuses nothing.

    Trap: the note wording is free text, so one bullet that names the path and also says "unchanged"
    of something else excuses the path.
    """
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import delivery_note_locate

    try:
        base = hha._baseline(root, run_id) or {}
        kept = kept_work.kept_fingerprints(record_dir)
        try:
            blocks = _note_blocks((root / delivery_note_locate(root, run_id)).read_text(encoding="utf-8"))
        except OSError:
            blocks = []
        out: set = set()
        for p in paths:
            cur = kept_work.fingerprint(root, p)
            if p in base and cur != base[p] and cur is not None and cur in kept.get(p, frozenset()):
                continue
            if p in base and cur == base[p]:
                out.add(p)
                continue
            name = p.rsplit("/", 1)[-1].casefold()
            if any(
                (p.casefold() in b.casefold() or name in b.casefold()) and _UNTOUCHED_WORDING.search(b)
                for b in blocks
            ):
                out.add(p)
        return out
    except Exception:  # noqa: BLE001 -- unreadable evidence excuses nothing
        return set()


def _named_paths(owed: list, named: frozenset) -> list:
    """The *owed* paths the caller named in *named* (``foreign`` or ``dropped``).

    The match is casefolded on the tree path (a ``<repo>:`` qualifier stripped); a name that is not
    owed is ignored. A path the run's ``kept.json`` fingerprints may be named: the caller's word
    voids it, and ``_verify`` echoes it back, so the record shows which kept paths the landing left out.
    """
    return [p for p in owed if _tree_path(p).replace("\\", "/").casefold() in named]


def _predecessor_record(path: str, run_id: str) -> bool:
    """True for a file at any depth in a run record dir (``state/warp/<id>/**``) of a run other than *run_id*.

    Pure string test, casefolded, ``<repo>:`` qualifier stripped; the run's own record dir and every
    product path are False.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    parts = _tree_path(path).replace("\\", "/").casefold().split("/")
    root_parts = RECORD_DIR_ROOT.casefold().split("/")
    n = len(root_parts)
    return len(parts) >= n + 2 and parts[:n] == root_parts and parts[n] != run_id.casefold()


def _only_predecessor_records(load_dir, before: Optional[str], after: Optional[str], run_id: str, prefix: str = "") -> bool:
    """True when two trees differ and every differing non-tree path is a predecessor record of a run other than *run_id*.

    Equal subtrees are skipped unread; the walk stops at the first other path. An unreadable tree reads as no difference.
    """
    new = (load_dir(after) if after else None) or {}
    old = (load_dir(before) if before else None) or {}
    differs = False
    for name in new.keys() | old.keys():
        a, b = new.get(name), old.get(name)
        if a is not None and b is not None and a[1] == b[1]:
            continue
        full = f"{prefix}{name}"
        a_tree, b_tree = bool(a and a[0] == 0o40000), bool(b and b[0] == 0o40000)
        if a_tree or b_tree:
            if not _only_predecessor_records(
                load_dir, b[1] if b and b_tree else None, a[1] if a and a_tree else None, run_id, full + "/",
            ):
                return False
        if (a and not a_tree) or (b and not b_tree):
            if not _predecessor_record(full, run_id):
                return False
        differs = True
    return differs


def _declaring_runs(root: Path, run_id: str, named: list) -> dict:
    """``{path: owning run id}`` for each *named* path declared in the staged manifest of another live or landed run.

    Excluded: *run_id* and its ``resumed_from`` predecessors. A run counts when its halt marker or run stage
    reads landed, or its token is live and its record not terminal. A declared directory owns the paths under it.
    JSON reads only, newest run dir first, stopping once every path has an owner.

    Trap: the scan reads one manifest per run dir under both record roots, so cost grows with the run-dir count.
    """
    from pathlib import PurePosixPath

    from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir,
    )
    from coordinator_core.ops.dispatch_emit.live_run_writes import manifest_footprint

    skip = {run_id}
    cur = run_id
    while True:
        try:
            ledger = rl.read_run(record_dir(root, cur))
        except ValueError:
            break
        prev = ledger.get(rl.RESUMED_FROM_FIELD) if ledger else None
        if not isinstance(prev, str) or prev in skip:
            break
        skip.add(prev)
        cur = prev

    def _norm(p: str) -> PurePosixPath:
        return PurePosixPath(_tree_path(p).replace("\\", "/").strip("/").casefold())

    want = {p: _norm(p) for p in named}
    found: dict = {}
    for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        try:
            cands = sorted((p for p in (root / base).iterdir() if p.is_dir() and p.name not in skip), reverse=True)
        except OSError:
            continue
        for cand in cands:
            if len(found) == len(want):
                return found
            try:
                manifest = json.loads((cand / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict):
                continue
            declared = {_norm(w) for w in manifest_footprint(manifest)}
            hits = [p for p, n in want.items() if p not in found and (n in declared or any(a in declared for a in n.parents))]
            if not hits:
                continue
            try:
                stage = json.loads((cand / RUN_STAGE_FILE).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                stage = None
            marker = halted_run._read(cand)
            landed = (marker or {}).get("status") == halted_run.STATUS_LANDED or (
                isinstance(stage, dict) and stage.get("stage") == "landed"
            )
            if landed or (run_token.is_live(root, cand.name) and not _terminal(cand)):
                found.update({p: cand.name for p in hits})
    return found


def _carries_withheld(
    root: Path, run_id: str, shas: list, foreign: frozenset = frozenset(), dropped: frozenset = frozenset(),
    claims: Optional[dict] = None,
) -> tuple[Optional[str], dict, list]:
    """``(None, covers, voided)`` when *shas* together changed every owed path the run's halt marker withholds, else ``(refusal, {}, [])``.

    Each sha is compared with its first parent; the union of changed withheld paths must cover the
    withheld list less the paths a revision voided (``voided``, ``_voided_paths``), and every sha must
    change at least one owed path (a sha that changed only other runs' record-dir files, a predecessor
    halt commit, is exempt). ``covers`` maps each sha to the owed paths it changed (empty for a
    run withholding nothing or with no marker, which passes). An unreadable commit or tree refuses.
    *dropped* and *foreign* (casefolded tree paths) void owed paths last, kept-fingerprinted or not, and
    only paths no sha changed: *dropped* are left out on purpose; *foreign* need another live or landed run
    declaring them (``_declaring_runs``), else the landing refuses. When given, *claims* is filled with
    ``dropped`` (paths) and ``foreign`` (``{path: owning run id}``) for the paths voided here.
    """
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import _parse_tree_entries
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        record_dir = ask_contract.record_dir(root, run_id)
        withheld = sorted(halted_run.halted_withheld_strict(record_dir))
    except halted_run.UnreadableHaltRecord as exc:
        return f"{exc.reason}: halt marker unreadable; the run's withheld paths are unknown", {}, []
    except ValueError:
        return None, {}, []
    if not withheld:
        return None, {}, []
    voided = _voided_paths(root, halted_run._read(record_dir), withheld)
    voided_list = [p for p in withheld if p in voided]
    withheld = [p for p in withheld if p not in voided]
    if not withheld:
        return None, {}, voided_list
    common = resolve_git_common_dir(root)
    dirs: dict = {}

    def _dir(tree_sha: str):
        if tree_sha not in dirs:
            got = read_object(common, tree_sha)
            dirs[tree_sha] = _parse_tree_entries(got[1]) if got and got[0] == "tree" else None
        return dirs[tree_sha]

    covered: set = set()
    covers: dict = {}
    seen: dict = {}
    for sha in shas:
        meta = commit_meta(common, sha)
        parents = meta.get("parents") if meta else None
        parent_meta = commit_meta(common, parents[0]) if parents else None
        if meta is None or not meta.get("tree") or (parents and (parent_meta is None or not parent_meta.get("tree"))):
            return f"{sha} or its parent is unreadable; retry", {}, []
        changed = set()
        for p in withheld:
            tp = _own_tree_path(root, p, seen)
            if tp is None:
                continue
            after = _casefolded_entries(_dir, meta["tree"], tp)
            before = _casefolded_entries(_dir, parent_meta["tree"], tp) if parent_meta else frozenset()
            if after is None or before is None:
                return f"{sha} tree is unreadable; retry", {}, []
            if after != before:
                changed.add(p)
        if len(shas) > 1 and not changed and not _only_predecessor_records(
            _dir, parent_meta["tree"] if parent_meta else None, meta["tree"], run_id,
        ):
            return f"{sha} changed none of the run's withheld paths; drop it from shas", {}, []
        covered |= changed
        covers[sha] = [p for p in withheld if p in changed]
    unchanged = [p for p in withheld if p not in covered]
    if unchanged:
        clean = _clean_at_head(root, common, _dir, unchanged, halted_run.halted_run_base(record_dir))
        voided_list += [p for p in unchanged if p in clean]
        unchanged = [p for p in unchanged if p not in clean]
    if unchanged:
        unauthored = _unauthored_paths(root, run_id, record_dir, unchanged)
        voided_list += [p for p in unchanged if p in unauthored]
        unchanged = [p for p in unchanged if p not in unauthored]
    if unchanged:
        # A path the EM withheld by `workflow.revise withhold_paths` is left out on purpose: owing it
        # makes a hand-landing that skips a peer's hunks in a shared file unrecordable.
        from coordinator_core.ops.dispatch_emit import run_withhold

        em_held = run_withhold.read([record_dir])
        voided_list += [p for p in unchanged if p in em_held]
        unchanged = [p for p in unchanged if p not in em_held]
    if unchanged:
        # A superseded attempt's halt record is carried by the halted run's own halt commit, never by
        # the product landing; owing it makes every correct hand-landing after a refire unrecordable.
        prior = [p for p in unchanged if _predecessor_record(p, run_id)]
        voided_list += prior
        unchanged = [p for p in unchanged if p not in prior]
    claim_dropped: list = []
    claim_foreign: dict = {}
    if unchanged and dropped:
        claim_dropped = _named_paths(unchanged, dropped)
        unchanged = [p for p in unchanged if p not in claim_dropped]
    if unchanged and foreign:
        named = _named_paths(unchanged, foreign)
        if named:
            claim_foreign = _declaring_runs(root, run_id, named)
            unowned = [p for p in named if p not in claim_foreign]
            if unowned:
                more = f" (+{len(unowned) - 1} more)" if len(unowned) > 1 else ""
                return (
                    f"foreign {unowned[0]}{more} is in no other live or landed run's declared writes; "
                    "pass it under dropped=[<path>, ...] if the landing left it out"
                ), {}, []
            unchanged = [p for p in unchanged if p not in claim_foreign]
    voided_list += claim_dropped + list(claim_foreign)
    if claims is not None:
        claims.update(dropped=claim_dropped, foreign=claim_foreign)
    if unchanged:
        more = f" (+{len(unchanged) - 1} more)" if len(unchanged) > 1 else ""
        who = shas[0] if len(shas) == 1 else "shas together"
        return (
            f"{who} did not change withheld {unchanged[0]}{more}; "
            "pass shas=[<commit>, ...] (prior halt commits included), or dropped=[<path>, ...] for paths left out, "
            "or foreign=[<path>, ...] for a peer's hunks"
        ), {}, []
    return None, covers, voided_list


class _ParentBaseline:
    """The ``head`` the closure detector diffs landed text against: the landed path's text in the sha's first parent."""

    def __init__(self, texts: dict) -> None:
        self._texts = texts

    def head_text(self, path: str) -> Optional[str]:
        return self._texts.get(path)


def _tree_py_delta(load_dir, before: Optional[str], after: str, prefix: str = "") -> list:
    """``(path, after_oid, before_oid)`` of each ``.py`` blob that differs between two trees; equal subtrees are skipped unread."""
    new = load_dir(after) or {}
    old = (load_dir(before) if before else None) or {}
    out: list = []
    for name, (mode, oid) in new.items():
        prior = old.get(name)
        if prior is not None and prior[1] == oid:
            continue
        full = f"{prefix}{name}"
        if mode == 0o40000:
            out += _tree_py_delta(load_dir, prior[1] if prior and prior[0] == 0o40000 else None, oid, full + "/")
        elif name.endswith(".py") and mode & 0o170000 == 0o100000:
            out.append((full, oid, prior[1] if prior and prior[0] & 0o170000 == 0o100000 else None))
    return out


def _withheld_import_problem(root: Path, run_id: str, shas: list, covers: dict) -> Optional[str]:
    """Refusal when a landed ``.py`` imports a name only a still-withheld path binds, else None.

    The still-withheld set is the run's withheld paths no verified sha changed, less the revision-voided
    ones. The landed text is each sha's own blob, judged against its first parent's, because HEAD often
    is the sha and the detector only judges lines the landing adds. Zero spawns; nothing runs when
    nothing is still withheld.

    Trap: a withheld path with no delta (clean at HEAD) binds nothing the detector cannot already see at HEAD.
    """
    from coordinator_core.authoring_leaks import import_closure
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import _parse_tree_entries
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        record_dir = ask_contract.record_dir(root, run_id)
        withheld = sorted(halted_run.halted_withheld_strict(record_dir))
    except (ValueError, halted_run.UnreadableHaltRecord):
        return None
    covered = {p for paths in covers.values() for p in paths}
    owed = [p for p in withheld if p not in covered]
    if not owed:
        return None
    owed = [p for p in owed if p not in _voided_paths(root, halted_run._read(record_dir), owed)]
    seen: dict = {}
    tree_paths = [tp for tp in (_own_tree_path(root, p, seen) for p in owed) if tp]
    if not tree_paths:
        return None
    common = resolve_git_common_dir(root)
    dirs: dict = {}

    def _dir(tree_sha: str):
        if tree_sha not in dirs:
            got = read_object(common, tree_sha)
            dirs[tree_sha] = _parse_tree_entries(got[1]) if got and got[0] == "tree" else None
        return dirs[tree_sha]

    def _text(oid: Optional[str]) -> Optional[str]:
        got = read_object(common, oid) if oid else None
        if not got or got[0] != "blob":
            return None
        try:
            return got[1].decode("utf-8")
        except UnicodeDecodeError:
            return None

    for sha in shas:
        meta = commit_meta(common, sha)
        parents = meta.get("parents") if meta else None
        parent_meta = commit_meta(common, parents[0]) if parents else None
        if not meta or not meta.get("tree"):
            continue
        delta = _tree_py_delta(_dir, parent_meta.get("tree") if parent_meta else None, meta["tree"])
        landed = {path: _text(after) for path, after, _ in delta}
        if not landed:
            continue
        found = import_closure.detect(
            root, sorted(landed), _ParentBaseline({path: _text(before) for path, _, before in delta}),
            landed_text=landed.get,
        )
        for f in found:
            hit = next((p for p in tree_paths if f"; {p} is " in f.detail), None)
            if hit:
                return f"{f.path} (landed in {sha[:12]}) {f.detail}; withheld {hit} is not landed; land it or drop the import"
    return None


def _halt_commit(root: Path, record_dir: Path) -> tuple[Optional[str], Optional[str]]:
    """``(halt_commit, None)`` for the newest of the last ``_HALT_WALK_COMMITS`` commits from HEAD that records the run's halt; ``(None, None)`` when git answered and none does; ``(None, reason)`` when a git read failed.

    A commit records the halt when its ``warp: record halted <run id>[, <run id>...] run artifacts``
    subject names the run, else when it added the run's ``halted.json`` (a record dir git tracks).
    At most two git spawns: a count-bounded ``log`` of shas and subjects, then one ``diff-tree --stdin``
    over exactly those shas. Trap: ``state/warp/`` is gitignored here, so ``halted.json`` is usually
    never in a commit; and a path-limited ``git log -- <path>`` is not bounded by ``-n`` (that bounds
    matches, not commits walked), so it walks all history. A halt older than the window reads as not found.
    """
    from coordinator_core import git_ancestry
    from coordinator_core.ops.dispatch_emit import halted_run

    rel = (record_dir / halted_run.HALTED_FILE).relative_to(root).as_posix()
    run_id = record_dir.name
    listed = git_ancestry.run_git(["log", "-n", str(_HALT_WALK_COMMITS), "--format=%H %s"], cwd=str(root))
    if listed.returncode != 0:
        why = "timed out" if listed.timed_out else f"exit {listed.returncode}"
        return None, f"git log of HEAD failed ({why})"
    shas: list = []
    for line in listed.stdout.splitlines():
        sha, _, subject = line.partition(" ")
        if not _FULL_SHA.fullmatch(sha):
            continue
        shas.append(sha)
        match = _HALT_RECORD_SUBJECT.match(subject.strip())
        if match and run_id in [r.strip() for r in match.group(1).split(",")]:
            return sha, None
    if not shas:
        return None, None
    result = git_ancestry.run_git(
        ["diff-tree", "--stdin", "--root", "-r", "--diff-filter=A", "--name-only", "--", rel],
        cwd=str(root), input="\n".join(shas).encode("ascii") + b"\n",
    )
    if result.returncode != 0:
        why = "timed out" if result.timed_out else f"exit {result.returncode}"
        return None, f"git diff-tree of {rel} failed ({why})"
    current = None
    for line in result.stdout.splitlines():
        line = line.strip()
        if _FULL_SHA.fullmatch(line):
            current = line
        elif current is not None and line == rel:
            return current, None
    return None, None


def _met_by_problem(root: Path, run_id: str, met_by: dict, reached: frozenset) -> Optional[str]:
    """Refusal naming the first ``met_by`` row whose sha is not a blocking row's commit after the halt, else None.

    *met_by* holds full shas already proven ancestors of HEAD (*reached*). The bound is the marker's
    ``run_base_sha`` when it names a commit (a halt record that never committed, or committed late,
    still places the credit): a sha equal to or an ancestor of it refuses. A marker without one falls
    back to the halt record's commit (``_halt_commit``): equal to it or not an ancestor of it.
    One batched ``rev-list`` for all rows either way.
    """
    from coordinator_core import git_ancestry
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        record_dir = ask_contract.record_dir(root, run_id)
    except ValueError as exc:
        return str(exc)
    marker = halted_run._read(record_dir)
    if marker is None:
        if not _land_committed(record_dir):
            return f"met_by needs {run_id}'s halt record; none is readable"
        return _committed_land_met_by_problem(root, run_id, met_by, reached)
    blocking = _met_by_rows(marker)
    for row, sha in met_by.items():
        if row not in blocking:
            return f"met_by row {row} is not a blocking row of {run_id}"
        if sha not in reached:
            return f"met_by row {row}: {sha} is not an ancestor of HEAD; pass the commit that met the row"
    base = marker.get(halted_run.HALT_RUN_BASE_FIELD)
    if isinstance(base, str) and _FULL_SHA.fullmatch(base) and commit_meta(resolve_git_common_dir(root), base):
        read_ok, before = git_ancestry.ancestors_of(list(met_by.values()), base, cwd=str(root))
        if not read_ok:
            return "ancestry of the met_by shas could not be read; retry"
        for row, sha in met_by.items():
            if sha in before:
                return f"met_by row {row}: {sha} is not after the run base {base}; pass a commit made after the halt"
        return None
    halt, read_failure = _halt_commit(root, record_dir)
    if read_failure:
        return f"{run_id} halt commit could not be read: {read_failure}; retry"
    if halt is None:
        return f"{run_id} halt commit could not be found; met_by cannot be placed after it"
    read_ok, before = git_ancestry.ancestors_of(list(met_by.values()), halt, cwd=str(root))
    if not read_ok:
        return "ancestry of the met_by shas could not be read; retry"
    for row, sha in met_by.items():
        if sha != halt and sha in before:
            return f"met_by row {row}: {sha} is before the halt commit {halt}; pass a commit at or after the halt"
    return None


def _register_row_ids(root: Path, run_id: str) -> Optional[set]:
    """Ids of the register rows of the sizing the run's ``run.json`` names; None when it names none or the register is unreadable."""
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _sizing_path

    try:
        run = json.loads((ask_contract.record_dir(root, run_id) / "run.json").read_text(encoding="utf-8"))
        rel = run.get("sizing_rel") if isinstance(run, dict) else None
        if not isinstance(rel, str) or not rel:
            return None
        register = rr.read_register(_sizing_path(Path(root), rel).read_text(encoding="utf-8"))
        return None if register is None else {str(r.get(rr.ROW_ID)) for r in register.rows if isinstance(r, dict)}
    except (OSError, ValueError):
        return None


def _committed_land_met_by_problem(root: Path, run_id: str, met_by: dict, reached: frozenset) -> Optional[str]:
    """Refusal for a ``met_by`` credit on a halt-record-less run whose ``land-legs.json`` records a commit, else None.

    The land record is the run's terminal record (a ``landed`` that carried no code never wrote a halt).
    Each sha must be an ancestor of HEAD and each row a row of the run's sizing register when that reads.
    """
    known = _register_row_ids(root, run_id)
    for row, sha in met_by.items():
        if known is not None and row not in known:
            return f"met_by row {row} is not a register row of {run_id}'s sizing"
        if sha not in reached:
            return f"met_by row {row}: {sha} is not an ancestor of HEAD; pass the commit that met the row"
    return None


_COMPLETION_GATE_PREFIX = "completion gate:"


def _ruled_out_rows(root: Path, marker: dict) -> set:
    """Ids of the marker's sizing register rows a ``workflow.revise`` ruled out of scope; empty when the register is unreadable."""
    rel = marker.get("sizing_rel")
    if not isinstance(rel, str) or not rel:
        return set()
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _sizing_path, ruled_out_ids

    try:
        register = rr.read_register(_sizing_path(Path(root), rel).read_text(encoding="utf-8"))
        if register is None:
            return set()
        return set(ruled_out_ids([r for r in register.rows if isinstance(r, dict)]))
    except (OSError, ValueError):
        return set()


def _repair_entry(marker: dict, row: str, sha: str) -> dict:
    """The full ``{sha, command, observed}`` entry to paste for *row*: command and observed from the halt item or the marker's earlier proof, else named placeholders."""
    command, observed = _COMMAND_PLACEHOLDER, _OBSERVED_PLACEHOLDER
    for key in ("blocking_items", "items"):
        seq = marker.get(key)
        for item in seq if isinstance(seq, list) else ():
            if isinstance(item, dict) and item.get("id") == row:
                if isinstance(item.get("command"), str) and item["command"].strip():
                    command = item["command"]
                if isinstance(item.get("observed"), str) and item["observed"].strip():
                    observed = item["observed"]
    earlier = marker.get(MET_BY_WIRED_FIELD)
    earlier = earlier.get(row) if isinstance(earlier, dict) else None
    if isinstance(earlier, dict):
        command = earlier.get("command") or command
        observed = earlier.get("output") or observed
    return {"sha": sha, "command": command, "observed": observed}


def _unwired_problem(marker: dict, run_id: str, uncredited: list, named: dict, unwired: dict) -> str:
    """The ``halt reason stands`` refusal for blocking rows no proved ``met_by`` credits, with the pasteable call and the alternatives."""
    reasons = [f"{row}: {unwired[row]}" for row in uncredited if row in unwired]
    stamped = marker.get(MET_BY_FIELD)
    stamped = stamped if isinstance(stamped, dict) else {}
    shape = json.dumps({
        row: _repair_entry(marker, row, named.get(row) or stamped.get(row) or "<sha>") for row in uncredited
    })
    return (
        f"halt reason stands: blocking rows {', '.join(uncredited)} carry no met_by credit"
        f"{'; not credited: ' + '; '.join(reasons) if reasons else ''}; "
        f"pass met_by={shape} (sha an ancestor of HEAD at or after the halt commit; command read-only, single-stage, "
        "under 0.3s and not pytest, re-run by the op; `coordinator-invoke` is not an admitted head, write "
        "`python -m coordinator_core.invoke <read op>`; a row proven only by a test passes "
        "{sha, pytest_node: \"<file>::<test>\", observed} instead, credited when a stored test_leg_run leg "
        "at that sha ran and passed that node); "
        "any other check goes through the refire "
        f"(resume_run_id: {run_id}), or pending_oracle when an outside owner holds it"
    )


def _standing_halt_problem(
    root: Path, run_id: str, credited: dict, named: Optional[dict] = None, unwired: Optional[dict] = None,
    engine_out: Optional[dict] = None,
) -> Optional[str]:
    """Refusal while the run's halt marker states a reason no evidence discharges, else None.

    Blocking rows (``_withheld``) owe a proved ``met_by`` credit, from this call (*credited*) or already
    stamped on the marker with its ``met_by_wired`` proof (a bare earlier credit does not count); a row a
    revise ruled out of scope (``_ruled_out_rows``) owes none. *named* is every ``{row: sha}`` the caller
    named and *unwired* the ``{row: reason}`` each left uncredited; both only shape the refusal text. A marker
    whose ``reason``/``halted`` starts ``completion gate:`` also owes a
    review record whose ``completion_blockers`` (halt marker excluded) is empty. A marker-less run
    (``in_run``, ``landed_under``, never halted) has nothing standing.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract, completion_gate, halted_run

    try:
        marker = halted_run._read(ask_contract.record_dir(root, run_id))
    except ValueError:
        return None
    if marker is None:
        return None
    stamped = marker.get(MET_BY_FIELD)
    proved = marker.get(MET_BY_WIRED_FIELD)
    proved = proved if isinstance(proved, dict) else {}
    earlier: set = set()
    unwired = dict(unwired or {})
    if isinstance(stamped, dict):
        from coordinator_core.git.git_dir import resolve_git_common_dir

        common = resolve_git_common_dir(root)
        for row in stamped:
            if not isinstance(proved.get(row), dict):
                continue
            recorded = proved[row].get("recorded_at")
            sha = stamped[row]
            problem = (
                MISSING_RECORDED_AT if recorded is None
                else _evidence_problem(common, sha, recorded) if isinstance(sha, str) else COMMIT_TIME_UNREADABLE
            )
            if problem is None:
                earlier.add(row)
            elif row not in credited:
                unwired.setdefault(row, problem)
    have = set(credited) | earlier | _ruled_out_rows(root, marker)
    uncredited = [b for b in _blocking_rows(marker) if b not in have]
    if uncredited:
        return _unwired_problem(marker, run_id, uncredited, named or {}, unwired)
    if any(
        isinstance(marker.get(k), str) and marker[k].lstrip().startswith(_COMPLETION_GATE_PREFIX)
        for k in (halted_run.HALT_REASON_FIELD, "halted")
    ):
        outcome = ask_contract.read_run_outcome(root, run_id)
        review = outcome.get("inline_review") if isinstance(outcome, dict) else None
        engine_run = _apply_engine(root, run_id, marker.get("plan") or _sizing_plan(root, run_id, marker), review)
        if engine_out is not None:
            engine_out["engine_run"] = engine_run
        blockers = completion_gate.completion_blockers(inline_review=review, halt_marker=None)
        if blockers:
            return f"halt reason stands: completion gate unmet ({'; '.join(blockers)})"
    return None


def _verify(
    root: Path, run_id: str, shas: list, met_by: Optional[dict] = None, foreign: frozenset = frozenset(),
    dropped: frozenset = frozenset(),
) -> tuple[Optional[str], Optional[str], dict]:
    """``(newest_full_sha, None, echo)`` when *shas* resolve, are reachable and cover the withheld paths, else ``(None, refusal, {})``.

    ``echo`` is ``{"shas": every verified full sha, "covers": {sha: withheld paths it changed}}``,
    plus ``"met_by": {row: full sha}`` when *met_by* is given, and ``"foreign"`` / ``"dropped"``
    (the voided paths the caller named; ``foreign_owners`` maps each foreign path to its declaring run). *met_by* shas join the same prefix-resolve and
    HEAD-ancestry reads as *shas*.
    """
    from coordinator_core import git_ancestry
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_sha

    met_by = met_by or {}
    common = resolve_git_common_dir(root)
    for sha in [*shas, *met_by.values()]:
        if _FULL_SHA.fullmatch(sha) and commit_meta(common, sha) is None:
            return None, f"{sha} is not a commit in this repo; pass the landing commit's full sha", {}
    head = head_sha(root)
    if not head:
        return None, "HEAD is unreadable; retry", {}
    abbreviated = [s for s in [*shas, *met_by.values()] if not _FULL_SHA.fullmatch(s)]
    resolved, problem = git_ancestry.resolve_commit_prefixes(abbreviated, cwd=str(root))
    if problem:
        return None, problem, {}
    full = list(dict.fromkeys(resolved.get(s, s) for s in shas))
    full_met = {row: resolved.get(s, s) for row, s in met_by.items()}
    read_ok, reached = git_ancestry.ancestors_of(list(dict.fromkeys([*full, *full_met.values()])), head, cwd=str(root))
    if not read_ok:
        return None, "ancestry of the sha could not be read; retry", {}
    for sha in full:
        if sha not in reached:
            return None, f"{sha} is not an ancestor of HEAD; pass the commit that landed the work", {}
    if full_met:
        problem = _met_by_problem(root, run_id, full_met, reached)
        if problem:
            return None, problem, {}
    claims: dict = {}
    problem, covers, voided = _carries_withheld(root, run_id, full, foreign, dropped, claims)
    if problem:
        return None, problem, {}
    problem = _withheld_import_problem(root, run_id, full, covers)
    if problem:
        return None, problem, {}
    owners = claims.get("foreign") or {}
    named_foreign = sorted(owners)
    named_dropped = claims.get("dropped") or []
    echo = {
        "shas": full, "covers": covers, **({"voided": voided} if voided else {}),
        **({"foreign": named_foreign, "foreign_owners": owners} if named_foreign else {}),
        **({"dropped": named_dropped} if named_dropped else {}),
        **({MET_BY_FIELD: full_met} if full_met else {}),
    }
    if len(full) == 1:
        return full[0], None, echo
    newest = full[0]
    for sha in full[1:]:
        if _newer(common, sha, newest):
            newest = sha
    return newest, None, echo


_TIE_WALK_CAP = 256


def _newer(common, a: str, b: str) -> bool:
    """True when commit *a* is newer than *b*: a later committer epoch, or on a tie *a* descends from *b*.

    The tie walk is an in-process parent walk pruned below *b*'s epoch and capped at ``_TIE_WALK_CAP`` commits;
    a walk that hits the cap, or finds no descent, answers False, so an equal-epoch pair deeper than the cap
    keeps the caller's earlier pick.
    """
    from coordinator_core.git.commit_walk import commit_meta

    meta_a, meta_b = commit_meta(common, a) or {}, commit_meta(common, b) or {}
    epoch_a, epoch_b = meta_a.get("committer_epoch") or 0, meta_b.get("committer_epoch") or 0
    if epoch_a != epoch_b:
        return epoch_a > epoch_b
    seen, stack = {a}, list(meta_a.get("parents") or [])
    while stack and len(seen) < _TIE_WALK_CAP:
        sha = stack.pop()
        if sha == b:
            return True
        if sha in seen:
            continue
        seen.add(sha)
        meta = commit_meta(common, sha) or {}
        if (meta.get("committer_epoch") or 0) >= epoch_b:
            stack.extend(meta.get("parents") or [])
    return False


def _shas_param(params: dict) -> tuple[list, Optional[str]]:
    """``(shas, None)`` from ``sha`` and/or ``shas`` params, else ``([], refusal)``."""
    shas: list = []
    if params.get("sha") is not None:
        shas.append(params["sha"])
    extra = params.get("shas")
    if extra is not None:
        if not isinstance(extra, list):
            return [], f"{OP_NAME} requires shas to be a list"
        shas.extend(extra)
    if not shas and params.get("sha") is None and extra is None:
        return [], f"{OP_NAME} takes the commit as sha (or a shas list)"
    if not shas or any(not isinstance(s, str) or not _SHA_PREFIX.fullmatch(s) for s in shas):
        return [], f"{OP_NAME} requires a lowercase hex sha of 4 to 40 characters"
    return list(dict.fromkeys(shas)), None


def _met_by_param(params: dict) -> tuple[dict, dict, Optional[str]]:
    """``({row_id: sha}, {row_id: {command, observed}}, None)`` from the optional ``met_by`` param, else ``({}, {}, refusal)``.

    A value is a sha or ``{sha, command, observed}``; the proof map holds the string fields a dict value carries.
    """
    raw = params.get(MET_BY_FIELD)
    if raw is None:
        return {}, {}, None
    if not isinstance(raw, dict):
        return {}, {}, f"{OP_NAME} requires met_by to be an object of row id to sha or {{sha, command, observed}}"
    shas: dict = {}
    proofs: dict = {}
    for row, value in raw.items():
        if not isinstance(row, str) or not row:
            return {}, {}, f"{OP_NAME} requires every met_by key to be a non-empty row id"
        sha = value.get("sha") if isinstance(value, dict) else value
        if not isinstance(sha, str) or not _SHA_PREFIX.fullmatch(sha):
            return {}, {}, f"{OP_NAME} requires met_by row {row} to be a lowercase hex sha of 4 to 40 characters"
        shas[row] = sha
        if isinstance(value, dict):
            proofs[row] = {k: value[k] for k in ("command", "observed", PYTEST_NODE_FIELD) if isinstance(value.get(k), str)}
            if value.get("recorded_at") is not None:
                proofs[row]["recorded_at"] = value["recorded_at"] if isinstance(value["recorded_at"], str) else ""
    return shas, proofs, None


def _resolve_once(root: Path, shas: list, met_by: dict) -> tuple[list, dict, Optional[str]]:
    """``(full shas, {row: full sha}, None)`` with every abbreviation resolved by one ``resolve_commit_prefixes`` call, else ``([], {}, refusal)``."""
    from coordinator_core import git_ancestry

    abbreviated = [s for s in [*shas, *met_by.values()] if not _FULL_SHA.fullmatch(s)]
    resolved, problem = git_ancestry.resolve_commit_prefixes(abbreviated, cwd=str(root))
    if problem:
        return [], {}, problem
    return list(dict.fromkeys(resolved.get(s, s) for s in shas)), {r: resolved.get(s, s) for r, s in met_by.items()}, None


def _commit_changes_py(common, sha: str) -> bool:
    """True when *sha*'s first-parent tree diff holds a ``.py`` blob change; False for an unreadable commit. In-process, no spawn."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import _parse_tree_entries

    meta = commit_meta(common, sha)
    if not meta or not meta.get("tree"):
        return False
    parents = meta.get("parents")
    parent_meta = commit_meta(common, parents[0]) if parents else None

    def _dir(tree_sha: str) -> Optional[dict]:
        got = read_object(common, tree_sha)
        return _parse_tree_entries(got[1]) if got and got[0] == "tree" else None

    return bool(_tree_py_delta(_dir, parent_meta.get("tree") if parent_meta else None, meta["tree"]))


def _live_path_problem(common, sha: str, command: str) -> Optional[str]:
    """``NOT_A_LIVE_PATH`` when *command* is an inert head, or a non-python head over a commit that changes ``.py``; else None."""
    from coordinator_core.ops.dispatch_emit import wired_check
    from coordinator_core.roadmap import census

    argv = wired_check._single_stage_argv(command)
    if not argv:
        return None
    head = Path(argv[0]).name
    if head in _INERT_HEADS:
        return NOT_A_LIVE_PATH
    if head not in census._PY_HEADS and _commit_changes_py(common, sha):
        return NOT_A_LIVE_PATH
    return None


def _iso_utc(epoch: int) -> str:
    """Whole-second UTC ISO-8601 with a ``Z`` for *epoch*."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _evidence_epoch(recorded_at: object) -> Optional[int]:
    """Whole-second epoch of an ISO-8601 *recorded_at* that carries an offset or ``Z``, floored; None when unreadable or offset-less."""
    from datetime import datetime

    if not isinstance(recorded_at, str) or not recorded_at.strip():
        return None
    try:
        parsed = datetime.fromisoformat(recorded_at.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return int(parsed.replace(microsecond=0).timestamp())


def _evidence_problem(common, sha: str, recorded_at: object) -> Optional[str]:
    """Reason a record dated *recorded_at* cannot credit *sha*, else None: unreadable date, unreadable commit, or a record before the commit.

    Compares whole seconds (``recorded_at`` floored) with the commit's committer epoch from ``commit_meta``,
    in process; a record in the same second as the commit credits.
    """
    from coordinator_core.git.commit_walk import commit_meta

    evidence = _evidence_epoch(recorded_at)
    if evidence is None:
        return EVIDENCE_TIME_UNREADABLE
    committed = (commit_meta(common, sha) or {}).get("committer_epoch")
    if not isinstance(committed, int):
        return COMMIT_TIME_UNREADABLE
    if evidence < committed:
        return f"{EVIDENCE_BEFORE_COMMIT}: recorded_at {_iso_utc(evidence)} is before commit {sha[:12]} at {_iso_utc(committed)}"
    return None


def _rerun_failure(got: dict) -> str:
    """The ``met_by_unwired`` reason for a failed re-run; names the repair when the output or reason shows the target missing."""
    reason = got.get("reason") or "re-run failed"
    if _TARGET_MISSING.search(f"{reason}\n{got.get('output') or ''}"):
        return (
            f"{reason}: the command's target is missing; restore the installed copy and run again, "
            "or use pending_oracle when an outside owner holds it"
        )
    return reason


def _pytest_node_problems(root: Path, nodes: dict) -> dict:
    """``{node: reason}`` for each of *nodes* that is not one ``path.py::name`` node of a git-tracked file; one ``git ls-files`` spawn for all well-formed nodes."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops._path_guard import contained_path

    problems: dict = {}
    files: dict = {}
    for node in nodes:
        path = node.split("::", 1)[0]
        if not _PYTEST_NODE.fullmatch(node) or ".." in path.split("/") or path.startswith("/") or "*" in node or "?" in node:
            problems[node] = f"{PYTEST_NODE_MALFORMED}: want one `<repo-relative .py file>::<test name>` with no flags, spaces or globs"
        else:
            try:
                safe = contained_path(root / path, [root]) is not None
            except (RuntimeError, ValueError):
                safe = False
            if safe:
                files[node] = path
            else:
                problems[node] = f"{PYTEST_NODE_MALFORMED}: {path} escapes the repository"
    if files:
        done = run_git(["ls-files", "-z", "--", *dict.fromkeys(files.values())], cwd=str(root))
        tracked = set(done.stdout.split("\0")) if done.returncode == 0 else set()
        for node, path in files.items():
            if path not in tracked:
                problems[node] = f"{PYTEST_NODE_UNTRACKED}: {path} is not a git-tracked file"
    return problems


def _measure_command(root: Path, run_id: str, sha: str, node: str) -> str:
    """The pasteable ``test_leg_run`` command whose stored pass credits *node* at *sha* for *run_id*."""
    return (
        f"python -m coordinator_core.ops.test_leg_run --head-sha {sha} --repo-root {root.as_posix()} "
        f"--run-id {run_id} --out <scratch>/test-leg.json -- {node}"
    )


def _pytest_route(root: Path, run_id: Optional[str], sha: str, command: str) -> str:
    """The ``pytest_node`` route to append to a refused *command* that runs pytest; "" for any other command."""
    if not re.search(r"(?<![\w-])(?:pytest|py\.test)(?![\w-])", command):
        return ""
    return (
        f"; a test is proved by {PYTEST_NODE_FIELD}, not command: pass {{sha, {PYTEST_NODE_FIELD}, observed}} after "
        f"`{_measure_command(root, run_id or '<run_id>', sha, '<file>::<test>')}`"
    )


def _pytest_node_verdict(root: Path, run_id: Optional[str], sha: str, node: str) -> tuple[Optional[str], Optional[str]]:
    """``(output, None)`` when a ``test_leg_run`` leg stored under *run_id* ran and passed *node* at *sha*, else ``(None, reason)``.

    A leg that measured *node* alone must hold complete exact-node all-pass evidence. Without one, a leg that measured other
    nodes too answers with the node's own outcome (`_combined_leg_verdict`). In-process reads only: it never spawns pytest
    and a caller cannot supply the result.
    """
    from coordinator_core.ops.dispatch_emit import test_result_reuse

    key = test_result_reuse.key_for(root, run_id, [node], head_sha=sha)
    held = test_result_reuse.lookup(root, run_id, key)
    if held is None:
        return _combined_leg_verdict(root, run_id, sha, node)
    if held.get("status") == "pass" and held.get("pytest_node_evidence") is None:
        return None, f"{PYTEST_NODE_UNMEASURED}: the stored pass for {node} at {sha[:12]} holds no node evidence; run `{_measure_command(root, run_id or '<run_id>', sha, node)}` then call again"
    if held.get("status") != "pass":
        return None, f"{PYTEST_NODE_FAILED}: the stored test-leg verdict for {node} at {sha[:12]} is {held.get('status')}"
    evidence = held.get("pytest_node_evidence")
    counts = evidence.get("counts") if isinstance(evidence, dict) else None
    nodes = evidence.get("passed_nodes") if isinstance(evidence, dict) else None
    required = {"passed", "failed", "xfailed", "xpassed", "skipped", "errors", "deselected"}
    if (held.get("head_sha") != sha or held.get("status_after") != "pass"
            or held.get("over_budget") is not False
            or type(held.get("pytest_exit_code")) is not int or held["pytest_exit_code"] != 0
            or type(held.get("tests_failed")) is not int or held["tests_failed"] != 0
            or held.get("failing")
            or held.get("incomplete_evidence") or held.get("revision_check_skipped")
            or held.get("peer_edits_verdict") not in (None, "pass") or held.get("peer_edits_unread")
            or (held.get("peer_edits") and held.get("peer_edits_verdict") != "pass")
            or any(held.get(k) for k in ("peer_edits_shared", "peer_edits_unclaimed_tests", "peer_edits_data_unchecked"))
            or not isinstance(evidence, dict) or evidence.get("targets") != [node]
            or type(evidence.get("exit_code")) is not int or evidence["exit_code"] != 0
            or not isinstance(counts, dict) or counts.keys() != required
            or any(type(n) is not int or n < 0 for n in counts.values())
            or not isinstance(nodes, list) or any(not isinstance(n, str) for n in nodes)):
        return None, f"{PYTEST_NODE_FAILED}: the stored pass lacks complete exact-node evidence for {node} at {sha[:12]}"
    ran = counts["passed"]
    if (not ran or any(counts[k] for k in required - {"passed"}) or type(held.get("tests_run")) is not int or held["tests_run"] != ran
            or len(nodes) != ran or len(set(nodes)) != ran
            or any(n != node and (node.endswith("]") or not n.startswith(node + "[") or not n.endswith("]"))
                   for n in nodes)):
        return None, f"{PYTEST_NODE_FAILED}: not every measured test passed for {node} at {sha[:12]}"
    from coordinator_core.git.git_dir import resolve_git_common_dir

    problem = _evidence_problem(resolve_git_common_dir(root), sha, held.get("measured_at"))
    if problem:
        return None, problem
    return f"test_leg_run pass at {sha[:12]}: {node} ({ran} tests run)", None


def _combined_leg_verdict(root: Path, run_id: Optional[str], sha: str, node: str) -> tuple[Optional[str], Optional[str]]:
    """`_pytest_node_verdict` for a node no leg measured alone: its own outcome in the newest stored leg that ran it
    (``test_result_reuse.node_verdict``), whatever the leg's other nodes did."""
    from coordinator_core.ops.dispatch_emit import test_result_reuse

    state, matched = test_result_reuse.node_verdict(root, run_id, node, head_sha=sha)
    if state == "passed":
        return f"test_leg_run pass at {sha[:12]}: {node} (tests matched: {matched})", None
    if state == "failed":
        return None, f"{PYTEST_NODE_FAILED}: the stored test leg failed {node} at {sha[:12]}"
    if state == "skipped":
        return None, f"{PYTEST_NODE_UNMEASURED}: the stored leg at {sha[:12]} skipped {node} (for a group, at least one of its tests)"
    if state == "not-run":
        return None, f"{PYTEST_NODE_UNMEASURED}: a stored leg at {sha[:12]} covered {node} but did not run it"
    return None, (
        f"{PYTEST_NODE_UNMEASURED}: no test-leg verdict is stored for {node} at {sha[:12]}; run "
        f"`{_measure_command(root, run_id or '<run_id>', sha, node)}` then call again; one call may name several nodes after --"
    )


def _prove_met_by(root: Path, met_by: dict, proofs: dict, run_id: Optional[str] = None) -> tuple[dict, dict, dict]:
    """``(credited {row: sha}, wired {row: {command, output, recorded_at}}, unwired {row: reason})`` for the full-sha *met_by* rows.

    A row whose proof names ``pytest_node`` (not with a ``command``) credits when a stored ``test_leg_run`` leg ran and passed
    that node at its sha with complete exact-node all-pass evidence (``_pytest_node_verdict``), under *run_id*, and carries ``pytest_node`` in its ``wired`` entry.

    A row credits only when its ``command`` and ``observed`` are given, it is a live path, its evidence is not
    dated before its commit (``_evidence_problem``; an omitted ``recorded_at`` is this call's start time, and a
    supplied one never replaces the re-run), and ``requirements_ledger._rerun_wired_commands`` (the judge's
    re-run, once for every distinct command) passes.
    """
    started = int(time.time())
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    credited: dict = {}
    wired: dict = {}
    unwired: dict = {}
    items: dict = {}
    stamps: dict = {}
    nodes: dict = {}
    common = resolve_git_common_dir(root) if met_by else None
    for row, sha in met_by.items():
        proof = proofs.get(row) or {}
        if PYTEST_NODE_FIELD in proof:
            if "command" in proof:
                unwired[row] = TWO_PROOF_FORMS
            elif not (proof.get("observed") or "").strip():
                unwired[row] = "missing-observed"
            else:
                nodes[row] = proof[PYTEST_NODE_FIELD]
        elif not proof:
            unwired[row] = "bare-sha: no command and observed"
        elif not (proof.get("command") or "").strip():
            unwired[row] = "missing-command"
        elif not (proof.get("observed") or "").strip():
            unwired[row] = "missing-observed"
        else:
            problem = _live_path_problem(common, sha, proof["command"])
            problem = problem or _evidence_problem(common, sha, proof["recorded_at"] if "recorded_at" in proof else _iso_utc(started))
            if problem:
                unwired[row] = problem + _pytest_route(root, run_id, sha, proof["command"])
            else:
                items[row] = {"wired": True, "command": proof["command"], "observed": proof["observed"]}
                stamps[row] = _iso_utc(_evidence_epoch(proof["recorded_at"]) if "recorded_at" in proof else started)
    node_problems = _pytest_node_problems(root, set(nodes.values())) if nodes else {}
    for row, node in nodes.items():
        sha = met_by[row]
        problem = node_problems.get(node) or _evidence_problem(common, sha, _iso_utc(started))
        output, measured = (None, problem) if problem else _pytest_node_verdict(root, run_id, sha, node)
        if measured:
            unwired[row] = measured
        else:
            credited[row] = sha
            wired[row] = {"command": f"python -m pytest {node}", PYTEST_NODE_FIELD: node, "output": output, "recorded_at": _iso_utc(started)}
    reruns = requirements_ledger._rerun_wired_commands(root, items.values()) if items else {}
    for row, item in items.items():
        got = reruns.get(item["command"]) or {}
        if got.get("passed"):
            credited[row] = met_by[row]
            wired[row] = {**rr.wired_evidence(item), "recorded_at": stamps[row]}
        else:
            unwired[row] = _rerun_failure(got) + _pytest_route(root, run_id, met_by[row], item["command"])
    return credited, wired, unwired


def _foreign_param(params: dict, key: str = "foreign") -> tuple[frozenset, Optional[str]]:
    """``(casefolded forward-slash paths, None)`` from the optional ``foreign`` (or *key*, e.g. ``dropped``) list param, else ``(frozenset(), refusal)``."""
    raw = params.get(key)
    if raw is None:
        return frozenset(), None
    if not isinstance(raw, list) or any(not isinstance(p, str) or not p for p in raw):
        return frozenset(), f"{OP_NAME} requires {key} to be a list of non-empty path strings"
    return frozenset(_tree_path(p).replace("\\", "/").casefold() for p in raw), None


def _merged_marker(marker: dict, met_by: dict, wired: Optional[dict]) -> dict:
    """*marker* with *met_by* and *wired* merged over its prior ``met_by`` and ``met_by_wired`` entries, none dropped."""
    out = {**marker}
    for key, new in ((MET_BY_FIELD, met_by), (MET_BY_WIRED_FIELD, wired or {})):
        prior = marker.get(key)
        merged = {**(prior if isinstance(prior, dict) else {}), **new}
        if merged:
            out[key] = merged
    return out


def _stamp_met_by(root: Path, run_id: str, met_by: dict, wired: Optional[dict] = None) -> None:
    """Merge *met_by* and its *wired* proof into the run's halt marker; ``mark_landed`` carries them into the landed marker."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    record_dir = ask_contract.record_dir(root, run_id)
    marker = halted_run._read(record_dir)
    if marker is not None:
        halted_run._write(record_dir, _merged_marker(marker, met_by, wired))


def _merge_met_by(root: Path, run_id: str, met_by: dict, wired: Optional[dict] = None) -> Optional[dict]:
    """Merge *met_by* and *wired* into the halted marker under the marker's lock; the merged ``met_by``, or None when the marker is no longer ``halted``."""
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    record_dir = ask_contract.record_dir(root, run_id)
    with held_lock(record_dir / halted_run.HALTED_FILE, anchor_root=root):
        marker = halted_run._read(record_dir)
        if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
            return None
        merged = _merged_marker(marker, met_by, wired)
        halted_run._write(record_dir, merged)
    return merged.get(MET_BY_FIELD, {})


def _keep_open(
    root: Path, run_id: str, met_by: dict, wired: Optional[dict] = None, unwired: Optional[dict] = None,
    named: Optional[dict] = None,
) -> dict:
    """Credit the proved *met_by* rows on a ``halted`` run's marker and leave the run halted; a landing sha is not needed.

    *met_by* holds full shas (``_resolve_once``) whose proof passed (``_prove_met_by``); *wired* is that proof and
    *unwired* the ``{row: reason}`` of the rows that credited nothing. With no proved row the call refuses naming
    those reasons and the pasteable call. Verifies ancestry of HEAD and ``_met_by_problem``, then merges into the
    marker's existing credits.
    """
    from coordinator_core import git_ancestry
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    unwired = unwired or {}
    if not met_by and not unwired:
        return _refuse(f"{OP_NAME} keep_open requires met_by naming the rows to credit")
    try:
        marker = halted_run.read_strict_run(ask_contract.record_dir(root, run_id))
    except ValueError as exc:
        return _refuse(str(exc))
    if marker is None:
        return _refuse(f"{run_id} has no halt record; keep_open credits a halted run")
    if marker.get("status") != halted_run.STATUS_HALTED:
        return _refuse(f"{run_id} is {marker.get('status')}, not halted; keep_open credits only a halted run")
    if not met_by:
        return {**_refuse(_unwired_problem(marker, run_id, list(unwired), named or {}, unwired)), MET_BY_UNWIRED_FIELD: unwired}
    common = resolve_git_common_dir(root)
    for sha in met_by.values():
        if commit_meta(common, sha) is None:
            return _refuse(f"{sha} is not a commit in this repo; pass the commit that met the row")
    head = head_sha(root)
    if not head:
        return _refuse("HEAD is unreadable; retry")
    read_ok, reached = git_ancestry.ancestors_of(list(dict.fromkeys(met_by.values())), head, cwd=str(root))
    if not read_ok:
        return _refuse("ancestry of the met_by shas could not be read; retry")
    problem = _met_by_problem(root, run_id, met_by, reached)
    if problem:
        return _refuse(problem)
    merged = _merge_met_by(root, run_id, met_by, wired)
    if merged is None:
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    return {
        "ok": True, "run_id": run_id, "written": False, "kept_open": True, MET_BY_FIELD: merged,
        **_proof_echo(wired, unwired),
    }


def _proof_echo(wired: Optional[dict], unwired: Optional[dict]) -> dict:
    """The reply keys for a call's proof: ``met_by_wired`` and ``met_by_unwired``, each only when non-empty."""
    return {k: v for k, v in ((MET_BY_WIRED_FIELD, wired), (MET_BY_UNWIRED_FIELD, unwired)) if v}


def _pending_oracle_param(params: dict, met_by: dict) -> tuple[dict, Optional[str]]:
    """``({row_id: entry}, None)`` from the optional ``pending_oracle`` param, else ``({}, refusal)``.

    A row also named in *met_by* is refused: a row is credited or pending, never both.
    """
    from coordinator_core.ops.dispatch_emit import pending_oracle

    raw = params.get(PENDING_ORACLE_FIELD)
    if raw is None:
        return {}, None
    problem = pending_oracle.validate(raw)
    if problem:
        return {}, problem
    both = sorted(set(raw) & set(met_by))
    if both:
        return {}, f"row {', '.join(both)} is in both met_by and pending_oracle; a row is credited or pending, never both"
    return dict(raw), None


def _oracle_clearance(run_id: str, marker: dict) -> Optional[dict]:
    """Return the clearance recorded for the current set of oracle checks."""
    stamped, credited = marker.get(PENDING_ORACLE_FIELD), marker.get(MET_BY_ORACLE_FIELD)
    if not isinstance(stamped, dict) or not stamped or not isinstance(credited, dict) or stamped.keys() - credited.keys():
        return None
    return {"kind": "oracle_closed", "ref": run_id, "rows": sorted(stamped)}


def _oracle_gate(
    root: Path, run_id: str, entries: dict, met_by: dict,
) -> tuple[dict, Optional[dict]]:
    """``(oracle_credited, refusal)`` for the run's pending external-oracle rows, run before ``_standing_halt_problem``.

    Stamps new *entries* on the halt marker, writes one PM flag per new entry, then runs each stamped
    pending row's closing check once (a row *met_by* credits this call is skipped). A passing check stamps
    ``met_by_oracle`` on the marker; the credited rows (this and earlier calls) are returned for the gate.
    An open row leaves the run halted with its recorded owner. Closing checks that pass can
    admit a successor when other ledger work remains.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract, blocker_check, halted_run, pending_oracle, stage_wait

    record_dir = ask_contract.record_dir(root, run_id)
    marker = halted_run._read(record_dir)
    if marker is None:
        return {}, _refuse(f"{PENDING_ORACLE_FIELD} needs {run_id}'s halt record; none is readable") if entries else None
    stamped = marker.get(PENDING_ORACLE_FIELD)
    stamped = dict(stamped) if isinstance(stamped, dict) else {}
    credited = marker.get(MET_BY_ORACLE_FIELD)
    credited = dict(credited) if isinstance(credited, dict) else {}
    if not entries and not stamped:
        return {}, None
    blocking = _blocking_rows(marker)
    for row in entries:
        if row not in blocking:
            return {}, _refuse(f"{PENDING_ORACLE_FIELD} row {row} is not a blocking row of {run_id}")
    new = {row: e for row, e in entries.items() if stamped.get(row) != e}
    stamped.update(new)
    for row, entry in new.items():
        credited.pop(row, None)
        pending_oracle.write_pm_flag(root, run_id, row, entry)
    open_rows: list = []
    deadline = time.monotonic() + pending_oracle.CLOSING_CHECK_TIMEOUT_S
    for row, entry in stamped.items():
        if row in met_by or row in credited:
            continue
        if pending_oracle.closing_check_passes(root, entry["closing_check"], deadline - time.monotonic()):
            credited[row] = {"owner": entry.get("owner")}
        else:
            open_rows.append(row)
    updated = {**marker, PENDING_ORACLE_FIELD: stamped, MET_BY_ORACLE_FIELD: credited}
    if new or credited != marker.get(MET_BY_ORACLE_FIELD, {}):
        halted_run._write(record_dir, updated)
    if not open_rows:
        witness = _oracle_clearance(run_id, updated)
        if (witness and set(blocking) - met_by.keys() - credited.keys()
                and marker.get("status") == halted_run.STATUS_HALTED
                and marker.get("halted") != ask_contract.SAME_REASON_REHALT):
            sizing = _resume_sizing(root, run_id, marker)
            owner = blocker_check._run_end(root, run_id) if sizing else None
            if owner and owner.state == blocker_check.LIVE and owner.payload.get("sizing_rel"):
                witness = stage_wait._holder_witness(root, run_id, marker.get("halted"))
                if witness:
                    stage_wait._spool_holder_recovery(
                        root, run_id, sizing, 1, source="pending-oracle", reason="pending-oracle: checks passed",
                        witness=witness,
                    )
        return credited, None
    owners = ", ".join(f"{r} owned by {stamped[r].get('owner')}" for r in open_rows)
    return credited, {
        "ok": False,
        "error": f"pending external oracle: {owners}; run stays halted and refirable (resume_run_id: {run_id})",
        "pending_oracle_rows": open_rows,
        "refire": {"resume_run_id": run_id},
    }


def _resume_sizing(root: Path, run_id: str, marker: dict) -> Optional[str]:
    """The sizing a refire of *run_id* names: the marker's ``sizing_rel``, else the run's ``run.json``, else None."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    sizing = marker.get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        try:
            run = json.loads((ask_contract.record_dir(root, run_id) / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        sizing = run.get("sizing_rel") if isinstance(run, dict) else None
    if not isinstance(sizing, str) or not sizing or sizing.startswith("/") or ".." in sizing.split("/"):
        return None
    return sizing


def _manifest_write_set(doc: object) -> list:
    """Every path the run declares: ``review_declared_paths`` plus each row's ``writes``, in order, deduplicated.

    Trap: the review set leaves out process paths (``state/``); judging only it closed a run whose leg
    had rewritten its evidence file as already delivered (ask-20261114T133823-7a3cdc).
    """
    if not isinstance(doc, dict):
        return []
    raw = list(doc.get("review_declared_paths") or []) if isinstance(doc.get("review_declared_paths"), list) else []
    for row in doc.get("rows") or [] if isinstance(doc.get("rows"), list) else []:
        if isinstance(row, dict) and isinstance(row.get("writes"), list):
            raw.extend(row["writes"])
    return list(dict.fromkeys(p.replace("\\", "/") for p in raw if isinstance(p, str) and p))


def _in_run_unclean(root: Path, run_id: str) -> Optional[str]:
    """None when every path the run manifest declares (``_manifest_write_set``) has no delta between the manifest's ``head_sha`` and HEAD and the worktree; else the refusal.

    An unreadable manifest, a missing ``head_sha`` or an empty write set refuses: nothing proves the run delivered nothing.
    """
    import json as _json

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import _parse_tree_entries
    from coordinator_core.ops.dispatch_emit import ask_contract, ask_fanout_contract

    try:
        doc = _json.loads((ask_contract.record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"{run_id} has no readable run manifest; in_run cannot prove the write set is clean"
    base = ask_fanout_contract.pinned_run_base(root, run_id, doc if isinstance(doc, dict) else {})
    paths = _manifest_write_set(doc)
    if not isinstance(base, str) or not _FULL_SHA.fullmatch(base) or not paths:
        return f"{run_id} manifest names no head_sha or no review_declared_paths; in_run cannot prove the write set is clean"
    common = resolve_git_common_dir(root)
    dirs: dict = {}

    def _dir(tree_sha: str):
        if tree_sha not in dirs:
            got = read_object(common, tree_sha)
            dirs[tree_sha] = _parse_tree_entries(got[1]) if got and got[0] == "tree" else None
        return dirs[tree_sha]

    clean = _clean_at_head(root, common, _dir, paths, base)
    dirty = [p for p in paths if p not in clean]
    if dirty:
        more = f" (+{len(dirty) - 1} more)" if len(dirty) > 1 else ""
        return f"{run_id} write set is not clean at HEAD: {dirty[0]}{more} differs from the run base; the work is not already delivered"
    return None


def _derive_landing_sha(root: Path, run_id: str) -> tuple[Optional[str], Optional[str]]:
    """``(the run's base sha, None)`` once ``_in_run_unclean`` passes, else ``(None, refusal)``.

    A clean write set is unchanged between the run base and HEAD, so the base is the only sha this run
    can name; an older commit that touched the paths is not this run's (landed-work attribution rule, 2026-11-17).
    """
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract

    problem = _in_run_unclean(root, run_id)
    if problem:
        return None, problem
    base = ask_fanout_contract.pinned_run_base(root, run_id)
    if not base:
        return None, f"{run_id} manifest is unreadable or lacks head_sha; no landing commit to name"
    return base, None


def _landed_sha(root: Path, other: str, shas: list) -> Optional[str]:
    """The sha *other* landed at when its halt marker or sibling status reads landed at a sha matching *shas*, else None."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    if not safe_id(other):
        return None
    landed = None
    try:
        marker = halted_run.read_strict_run(ask_contract.record_dir(root, other))
        if marker is not None and marker.get("status") == halted_run.STATUS_LANDED:
            landed = marker.get("sha")
    except (ValueError, halted_run.UnreadableHaltRecord):
        pass
    if landed is None:
        try:
            prior = json.loads((root / contract.status_rel(other)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(prior, dict) and prior.get("status") == contract.STATUS_LANDED:
            landed = prior.get("sha")
    if isinstance(landed, str) and any(landed.startswith(s) for s in shas):
        return landed
    return None


#: Bounds the checkpoint log of ``_close_checkpointed``: a refusal path, so a deep history is cut, not walked whole.
_CHECKPOINT_LOG_CAP = 400


def _open_run_checkpoints(root: Path, bases: tuple) -> tuple[list, list]:
    """``(open_bases, live)``: the ``Checkpoint-Base`` of every run-open checkpoint on HEAD whose base is in *bases* and that no ``Checkpoint-Run-Closed`` names, and ``live``, one ``(checkpoint_sha, paths)`` per such checkpoint. One git spawn."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import _BASE_LINE, _NOT_LANDED_LINE, run_closed_bases

    done = run_git(
        ["-c", "core.quotepath=off", "log", f"-n{_CHECKPOINT_LOG_CAP}", "--name-only",
         "--grep=^Checkpoint-Not-Landed:", "--grep=^Checkpoint-Run-Closed:", "--format=%x1e%H%x1d%B%x1f"],
        cwd=str(root),
    )
    if done.returncode != 0:
        return [], []
    closed: set = set()
    opened: list = []
    for record in done.stdout.split("\x1e"):
        head, sep, names = record.partition("\x1f")
        cp_sha, _, message = head.partition("\x1d")
        if not sep:
            continue
        closed |= run_closed_bases(message)
        base = _BASE_LINE.search(message)
        if base and base.group("v") in bases and _NOT_LANDED_LINE.search(message):
            opened.append((base.group("v"), cp_sha.strip(), [n.strip() for n in names.splitlines() if n.strip()]))
    live = [(b, sha, paths) for b, sha, paths in opened if b not in closed]
    return list(dict.fromkeys(b for b, _, _ in live)), [(sha, paths) for _, sha, paths in live]


def _staged_run(root: Path, run_id: str) -> bool:
    """True when the run's ``run-stage.json`` says ``staged``: it finished its rows and parked own hunks awaiting a landing."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    try:
        return (ask_contract.read_run_stage(root, run_id) or {}).get("stage") == "staged"
    except ValueError:
        return False


def _in_landed_history(root: Path, cp_shas: list, shas: list) -> set:
    """The *cp_shas* that are ancestors of any of *shas*. One git spawn."""
    from coordinator_core.git.run import run_git

    if not cp_shas:
        return set()
    done = run_git(["rev-list", *cp_shas, "--not", *shas], cwd=str(root))
    if done.returncode != 0:
        return set()
    return set(cp_shas) - {line.strip() for line in done.stdout.splitlines()}


def _diff_by_sha(root: Path, shas: list) -> dict:
    """``{sha: casefolded paths it changed against a parent}``. One git spawn; a failed read is all-empty."""
    from coordinator_core.git.run import run_git

    out: dict = {s: set() for s in shas}
    done = run_git(
        ["-c", "core.quotepath=off", "diff-tree", "--stdin", "--format=%x01%H", "--name-only", "-r", "-m", "--root"],
        cwd=str(root), input=("\n".join(shas) + "\n").encode("utf-8"),
    )
    if done.returncode != 0:
        return out
    current: set = set()
    for line in done.stdout.split("\n"):
        if line.startswith("\x01"):
            current = out.setdefault(line[1:41], set())
        elif line.strip():
            current.add(line.strip().casefold())
    return out


def _carried_paths(root: Path, shas: list) -> set:
    """Casefolded paths any of *shas* changed against a parent. One git spawn."""
    return set().union(*_diff_by_sha(root, shas).values())


def _chain_off_head_problem(
    root: Path, run_id: str, foreign: frozenset = frozenset(), dropped: frozenset = frozenset()
) -> Optional[str]:
    """The refusal when a kept or evicted blob in the run's chain is not at HEAD (``land_run.chain_blobs_off_head``), else None.

    A path the caller names in *foreign* or *dropped* is exempt; the refusal names that route. So is a path the
    run's marker releases (``halted_hold_release.released_path_reasons``): only its holder's release passes it.
    Another run's record-dir file (``_predecessor_record``) is never owed."""
    from coordinator_core.ops.dispatch_emit.land_run import chain_blobs_off_head

    named = foreign | dropped
    off = [
        p for p in chain_blobs_off_head(root, run_id)
        if _tree_path(p).replace("\\", "/").casefold() not in named and not _predecessor_record(p, run_id)
    ]
    if off:
        from coordinator_core.ops.dispatch_emit import halted_hold_release

        released = {p.casefold() for p in halted_hold_release.released_path_reasons(root, run_id)}
        off = [p for p in off if _tree_path(p).replace("\\", "/").casefold() not in released]
    if not off:
        return None
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        halted = (halted_run._read(ask_contract.record_dir(root, run_id)) or {}).get("status") == halted_run.STATUS_HALTED
    except Exception:  # noqa: BLE001 -- unreadable marker: release is not offered
        halted = False
    route = (
        "refire the run so its successor adopts that work, or name the path under foreign=[<path>, ...] "
        "(a peer's hunks) or dropped=[<path>, ...] (left out of the landing)"
    )
    if halted:
        route += (
            ", or, when a reviewed commit supersedes the kept snapshot, release it first: "
            "dispatch.release_halted_path {run_id, path, reason}"
        )
    return f"{run_id} is not at HEAD: its kept or evicted blob differs from HEAD for {', '.join(off)}; {route}"


def _close_checkpointed(
    root: Path, run_id: str, shas: list, session_id: Optional[str],
    foreign: frozenset = frozenset(), dropped: frozenset = frozenset(),
) -> Optional[dict]:
    """Close a run that has no halt record but stamped wave checkpoints still run-open, given a landing sha carrying every checkpoint path.

    ``None`` when the run has no run-open checkpoint (the "never ran" refusal stands). A refusal when the
    sha does not carry every checkpoint path. Otherwise one scoped commit stamps ``Checkpoint-Run-Closed:``
    for each open base, and the reply is ``_close_landed``'s not-applicable close.
    """
    from coordinator_core.ops.dispatch_emit.landing_integrity import closing_bases

    bases = closing_bases(root, run_id, {})
    if not bases:
        return None
    open_bases, live = _open_run_checkpoints(root, bases)
    if not open_bases:
        return None
    sha, problem, echo = _verify(root, run_id, shas, None, foreign, dropped)
    if problem:
        return _refuse(problem)
    problem = _chain_off_head_problem(root, run_id, foreign, dropped)
    if problem:
        return _refuse(problem)
    carried = _carried_paths(root, echo["shas"])
    if _staged_run(root, run_id):
        behind = _in_landed_history(root, [cp for cp, _ in live], echo["shas"])
        live = [(cp, ps) for cp, ps in live if cp not in behind]
    missing = sorted({p for _, ps in live for p in ps if p.casefold() not in carried})
    if missing:
        return _refuse(
            f"{run_id} has no halt record and run-open checkpoint(s); {sha[:12]} does not carry {', '.join(missing)}"
        )
    from coordinator_core.ops.dispatch_emit import ask_contract

    records = _commit_records(root, run_id, ask_contract.record_dir(root, run_id), sha, verified=True, allow_empty=True, covered=carried)
    if "records_commit" not in records:
        return _refuse(f"{run_id} checkpoint close commit refused: {records.get('records_commit_error', 'no commit')}")
    return {
        "ok": True, "run_id": run_id, "sha": sha, "written": True, **echo, **records,
        "checkpoint_close_commit": records["records_commit"],
        **_close_landed(root, run_id, sha, session_id),
    }


def _land_committed(record_dir: Path) -> bool:
    """True when the run's ``land-legs.json`` records ``outcome: landed``: ``land_run`` wrote it only after a commit, so a partial land (``rows_unlanded``) ran."""
    from coordinator_core.ops.dispatch_emit import land_leg_record

    try:
        doc = json.loads((record_dir / land_leg_record.FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("outcome") in land_leg_record.COMMITTED_OUTCOMES


def _name_halt(out: dict, halt: dict) -> dict:
    """Name the halt just recorded for a run that ended without a marker: ``halted`` and ``halt_reason`` on an ok reply, and the kind in a not-applicable ``close`` detail."""
    if not out.get("ok"):
        return out
    close = out.get("close")
    if isinstance(close, dict) and close.get("status") == "not-applicable":
        close = {**close, "detail": f"{close.get('detail')}; the run halted {halt['halted']}: {halt['reason']}"}
    return {**out, "halted": halt["halted"], "halt_reason": halt["reason"], **({"close": close} if close is not None else {})}


class _HandProof(NamedTuple):
    """What ``_prove_met_by`` found for a call: every ``named`` row's full sha, the ``wired`` proof of the credited rows and the ``unwired`` reason of each uncredited row."""

    named: dict = {}
    wired: dict = {}
    unwired: dict = {}


def _unproved(problem: str, proof: _HandProof) -> dict:
    """A ``halt reason stands`` refusal that also carries the call's ``met_by_unwired`` reasons."""
    return {**_refuse(problem), **_proof_echo(None, proof.unwired)}


def _idle_minted(root: Path, run_id: str) -> bool:
    """True when *run_id* is stuck at stage ``minted`` with its own stamped activity older than ``MINTED_STALE_SECONDS``.

    An unclaimed run token stays live for its 24h TTL and says nothing of a crashed refire, so it alone never makes a successor live.
    A run with no stamp reads False (unknown).
    """
    import time

    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.warp_run_deliverable import MINTED_STALE_SECONDS, _own_activity_epoch

    try:
        if (read_run_stage(root, run_id) or {}).get("stage") not in (None, "minted"):
            return False
        now = time.time()
        seen = _own_activity_epoch(root, run_id, now, MINTED_STALE_SECONDS)
    except (OSError, ValueError):
        return False
    return seen is not None and now - seen > MINTED_STALE_SECONDS


def _dead_successors(root: Path, marker: dict) -> Optional[list]:
    """The run ids of the refire chain that superseded *marker*'s run, when every one of them is dead; else None.

    A refire close names its ``successor`` in ``superseded_evidence``. A successor is dead when it has no
    sibling status, no live run token, no halt marker (or a refire-superseded one whose own successor is
    dead in turn) and no landed or halted run stage: its script never reached a landable state. Any live,
    halted, resumed, landed or unreadable link, or a close that is not a refire of a halted or resumed run,
    returns None, so landing the superseded run stays refused.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract, ask_fanout_contract as contract, halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE
    from coordinator_core.ops._path_guard import safe_id

    evidence = halted_run._refire_evidence(marker)
    if evidence is None or evidence.get("prior_status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return None
    chain: list = []
    nxt = evidence.get("successor")
    while nxt is not None:
        if not isinstance(nxt, str) or not safe_id(nxt) or nxt in chain:
            return None
        chain.append(nxt)
        if (root / contract.status_rel(nxt)).exists() or (run_token.is_live(root, nxt) and not _idle_minted(root, nxt)):
            return None
        try:
            rd = ask_contract.record_dir(root, nxt)
        except ValueError:
            return None
        held = halted_run._read(rd)
        try:
            stage = json.loads((rd / RUN_STAGE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stage = None
        if isinstance(stage, dict) and stage.get("stage") in ("halted", "landed"):
            return None
        if held is None:
            return chain
        further = halted_run._refire_evidence(held) if held.get("status") == halted_run.STATUS_SUPERSEDED else None
        if further is None:
            return None
        nxt = further.get("successor")
    return None


def _revive_superseded(record_dir: Path, marker: dict) -> bool:
    """Restore a refire-superseded *marker* to the status it held before the close (``halted`` or ``resumed``); False when it changed."""
    from coordinator_core.ops.dispatch_emit import halted_run

    held = halted_run._read(record_dir)
    evidence = halted_run._refire_evidence(held)
    if held != marker or evidence is None:
        return False
    restored = {k: v for k, v in held.items() if k != halted_run.SUPERSEDED_EVIDENCE_FIELD}
    restored.update({"status": evidence["prior_status"], halted_run.VOIDED_SUPERSEDE_FIELD: evidence})
    halted_run._write(record_dir, restored)
    return True


def _retire_successors(root: Path, run_id: str, chain: list, marker: dict) -> list:
    """Close each dead refire successor of *run_id* as superseded by the landing; the ids it closed.

    A successor already carrying a marker is left as is. Its run token is consumed. Never raises: the landed write stands.
    """
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, run_token

    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sizing = marker.get("sizing_rel") if isinstance(marker.get("sizing_rel"), str) else ""
    closed: list = []
    for name in chain:
        try:
            rd = ask_contract.record_dir(root, name)
            if halted_run._read(rd) is not None:
                continue
            halted_run._write(rd, {
                "status": halted_run.STATUS_SUPERSEDED, "halted": name, "sizing_rel": sizing,
                halted_run.SUPERSEDED_EVIDENCE_FIELD: {
                    "kind": halted_run.SUPERSEDED_BY_SUCCESSOR, "successor": run_id, "at": at, "kept_credit": False,
                    "reason": "refire never reached a landable state; its predecessor landed",
                },
                halted_run.PATH_DISPOSITIONS_FIELD: {}, "superseded_by": run_id,
            })
            halted_run._live_index_drop(rd)
            try:
                run_token.consume(root, name)
            except (OSError, ValueError):
                pass
            closed.append(name)
        except Exception:  # noqa: BLE001 -- the landed write stands
            continue
    return closed


def _record_solo(root: Path, run_id: str, *args: Any, **kwargs: Any) -> dict:
    """`_record_solo_run`'s reply, with the `after` successors the landing frees named under `released` and `next_action`."""
    out = _record_solo_run(root, run_id, *args, **kwargs)
    return _with_next_action(root, run_id, out) if out.get("ok") else out


def _record_solo_run(
    root: Path, run_id: str, shas: list, session_id: Optional[str] = None, in_run: bool = False,
    met_by: Optional[dict] = None, landed_under: Optional[str] = None, foreign: frozenset = frozenset(),
    dropped: frozenset = frozenset(), pending: Optional[dict] = None, proof: _HandProof = _HandProof(),
) -> dict:
    """Solo run (no sibling status): record landed on its halt marker; the caller commits ``recorded``.

    ``in_run`` admits a marker-less run: it verifies the sha and the clean write set, writes nothing and
    replies ``_close_landed``'s not-applicable close. ``landed_under`` admits a marker-less run whose
    work the named run already landed: no git read, the named run's landed sha is the credit.
    A marker-less run whose record dir holds a committed land record (``_land_committed``) is closed
    the same way against the verified sha. A marker-less run past stage ``minted`` ran and halted unrecorded:
    ``halted_run.record_unrecorded_halt`` writes its marker (after the sha verifies, and never while the run token is live) and the halted branch records it landed, naming the
    halt (``_name_halt``). A run that never left ``minted`` (or has no record) keeps the "never ran" refusal.
    """
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    retired: list = []
    try:
        record_dir = ask_contract.record_dir(root, run_id)
    except ValueError as exc:
        return _refuse(str(exc))
    try:
        marker = halted_run.read_strict_run(record_dir)
    except halted_run.UnreadableHaltRecord as exc:
        return _refuse(f"{exc.reason}: halt marker unreadable; {run_id} is not recorded landed")
    if marker is None and in_run:
        sha, problem, echo = _verify(root, run_id, shas, met_by, foreign, dropped)
        problem = problem or _chain_off_head_problem(root, run_id, foreign, dropped) or _in_run_unclean(root, run_id)
        if problem:
            return _refuse(problem)
        return {
            "ok": True, "run_id": run_id, "sha": sha, "written": True, **echo, **_proof_echo(proof.wired, proof.unwired),
            **_close_landed(root, run_id, sha, session_id, shas=echo.get("shas")),
        }
    if marker is None and landed_under:
        landed = _landed_sha(root, landed_under, shas)
        if landed:
            return {
                "ok": True, "run_id": run_id, "sha": landed, "written": False, "landed_under": landed_under,
                **_close_landed(root, run_id, landed, session_id),
            }
    if marker is None:
        closed = _close_checkpointed(root, run_id, shas, session_id, foreign, dropped)
        if closed is None and _land_committed(record_dir):
            sha, problem, echo = _verify(root, run_id, shas, met_by, foreign, dropped)
            problem = problem or _chain_off_head_problem(root, run_id, foreign, dropped)
            if problem:
                return _refuse(problem)
            credited = echo.get(MET_BY_FIELD)
            if credited:
                # The credit's carrier is the landed marker (`ask_gate._landed_met_by`); a run that never halted has none.
                halted_run._write(record_dir, {
                    "run_id": run_id, "status": halted_run.STATUS_LANDED, "sha": sha, MET_BY_FIELD: credited,
                    **({MET_BY_WIRED_FIELD: proof.wired} if proof.wired else {}), "credited_from": "land-legs.json",
                })
            return {
                "ok": True, "run_id": run_id, "sha": sha, "written": bool(credited), **echo,
                **_proof_echo(proof.wired, proof.unwired), **_close_landed(root, run_id, sha, session_id, shas=echo.get("shas")),
            }
        if closed is not None:
            return closed
        halt = halted_run.unrecorded_halt(root, run_id, record_dir)
        if halt is None:
            return _refuse(f"{run_id} has no sibling status or halt record; it never ran")
        from coordinator_core.ops.dispatch_emit import run_token

        if run_token.is_live(root, run_id):
            from coordinator_core.ops.dispatch_emit import ask_stage

            return _refuse(
                f"{run_id} still holds a live run token; it has not ended, so no halt is recorded. "
                f"If it is dead: {ask_stage.release_remedy([run_id])}, then retry"
            )
        _, problem, echo = _verify(root, run_id, shas, met_by, foreign, dropped)
        problem = problem or _chain_off_head_problem(root, run_id, foreign, dropped)
        if problem:
            return _refuse(problem)
        if not halted_run.record_unrecorded_halt(record_dir, halt):
            return _refuse(f"{run_id}: the halt marker could not be written")
        return _name_halt(
            _record_solo_run(root, run_id, shas, session_id, in_run, met_by, landed_under, foreign, dropped, pending, proof), halt,
        )
    status = marker.get("status")
    if status == halted_run.STATUS_LANDED:
        landed = marker.get("sha")
        if isinstance(landed, str) and any(landed.startswith(s) for s in shas):
            return _with_next_action(root, run_id, {
                "ok": True, "run_id": run_id, "sha": landed, "written": False,
                **_close_landed(root, run_id, landed, session_id, shas=shas),
            })
        return _refuse(f"{run_id} already landed at {marker.get('sha')}; nothing to record")
    if status == halted_run.STATUS_RESUMED:
        successor = _live_successor(root, run_id)
        if successor:
            return _refuse(f"{run_id} is resumed and its successor {successor} is still live; wait for it or stop it")
    elif status == halted_run.STATUS_SUPERSEDED:
        dead = _dead_successors(root, marker)
        if dead is None:
            return _refuse(f"{run_id} is {status}; only a halted or resumed run is recorded landed")
        if not _revive_superseded(record_dir, marker):
            return _refuse(f"{run_id} superseded marker changed under the write; retry")
        retired = dead
        marker = halted_run._read(record_dir) or marker
    elif status != halted_run.STATUS_HALTED:
        return _refuse(f"{run_id} is {status}; only a halted or resumed run is recorded landed")
    sha, problem, echo = _verify(root, run_id, shas, met_by, foreign, dropped)
    problem = problem or _chain_off_head_problem(root, run_id, foreign, dropped)
    if problem:
        return _refuse(problem)
    oracle, refusal = _oracle_gate(root, run_id, pending or {}, met_by)
    if refusal:
        return refusal
    engine_out: dict = {}
    problem = _standing_halt_problem(
        root, run_id, {**echo.get(MET_BY_FIELD, {}), **oracle}, proof.named, proof.unwired, engine_out,
    )
    if problem:
        return _unproved(problem, proof)
    if oracle:
        echo = {**echo, MET_BY_ORACLE_FIELD: oracle}
    if met_by:
        _stamp_met_by(root, run_id, echo[MET_BY_FIELD], proof.wired)
    echo = {**echo, **_proof_echo(proof.wired, proof.unwired)}
    without_verdict = _landed_without_verdict(root, run_id, session_id)
    if not halted_run.mark_landed(record_dir, sha, without_verdict=without_verdict):
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    recorded = (record_dir / halted_run.HALTED_FILE).relative_to(root).as_posix()
    return {
        "ok": True, "run_id": run_id, "sha": sha, "written": True, **echo, "recorded": recorded,
        "landed_without_verdict": without_verdict,
        **({"retired_successors": _retire_successors(root, run_id, retired, marker)} if retired else {}),
        **_commit_records(root, run_id, record_dir, sha, True, claims=echo),
        **_release_stage_waiters(root, run_id),
        **_queue_close(root, run_id, sha, marker, session_id, echo.get("shas"), engine_out.get("engine_run")),
    }


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.record_halted_run_landed": verify the sha, then close the run as landed."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    params = params if isinstance(params, dict) else {}
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _refuse(f"{OP_NAME} requires a safe string run_id")
    if KEEP_OPEN in params:
        if not isinstance(params[KEEP_OPEN], bool):
            return _refuse(f"{OP_NAME} requires {KEEP_OPEN} to be a boolean")
        if params[KEEP_OPEN]:
            named, proofs, problem = _met_by_param(params)
            if problem:
                return _refuse(problem)
            keep_root = main_worktree_root(Path(repo_root))
            _, named, problem = _resolve_once(keep_root, [], named)
            if problem:
                return _refuse(problem)
            credited, wired, unwired = _prove_met_by(keep_root, named, proofs, run_id)
            return _keep_open(keep_root, run_id, credited, wired, unwired, named)
    derive = params.get("in_run") is True and params.get("sha") is None and params.get("shas") is None
    shas, problem = ([], None) if derive else _shas_param(params)
    if problem:
        return _refuse(problem)
    named, proofs, problem = _met_by_param(params)
    if problem:
        return _refuse(problem)
    pending, problem = _pending_oracle_param(params, named)
    if problem:
        return _refuse(problem)
    foreign, problem = _foreign_param(params)
    if problem:
        return _refuse(problem)
    dropped, problem = _foreign_param(params, "dropped")
    if problem:
        return _refuse(problem)
    in_run = params.get("in_run")
    if in_run is not None and not isinstance(in_run, bool):
        return _refuse(f"{OP_NAME} requires in_run to be a boolean")

    landed_under = params.get("landed_under")
    if landed_under is not None and (not isinstance(landed_under, str) or not landed_under):
        return _refuse(f"{OP_NAME} requires landed_under to be a run id string")

    sid = params.get("session_id")
    session_id = sid if isinstance(sid, str) and _UUID.fullmatch(sid) else None

    root = main_worktree_root(Path(repo_root))
    if derive:
        derived, problem = _derive_landing_sha(root, run_id)
        if problem:
            return _refuse(problem)
        shas = [derived]
    resolved_shas, resolved_named, problem = _resolve_once(root, shas, named)
    if problem and landed_under and not named:
        problem = None
    else:
        shas, named = resolved_shas, resolved_named
    if problem:
        return _refuse(problem)
    met_by, wired, unwired = _prove_met_by(root, named, proofs, run_id)
    proof = _HandProof(named, wired, unwired)
    try:
        prior = json.loads((root / contract.status_rel(run_id)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _record_solo(root, run_id, shas, session_id, bool(in_run), met_by, landed_under, foreign, dropped, pending, proof)
    except (OSError, ValueError):
        return _refuse(f"{run_id} sibling status is unreadable")
    status = prior.get("status") if isinstance(prior, dict) else None
    if status == contract.STATUS_LANDED:
        landed = prior.get("sha")
        if isinstance(landed, str) and any(landed.startswith(s) for s in shas):
            return _with_next_action(root, run_id, {
                "ok": True, "run_id": run_id, "sha": landed, "written": False,
                **_close_landed(root, run_id, landed, session_id, shas=shas),
            })
        return _refuse(f"{run_id} already landed at {prior.get('sha')}; nothing to record")
    admitted = status == contract.STATUS_HALTED or (
        status == contract.STATUS_RUNNING and (in_run or _launcher_gone(Path(root), run_id) or _hand_landed(root, run_id, shas))
    )
    if not admitted:
        return _refuse(f"{run_id} is {status}, not halted; only a halted run is recorded landed")

    sha, problem, echo = _verify(root, run_id, shas, met_by, foreign, dropped)
    problem = problem or _chain_off_head_problem(root, run_id, foreign, dropped)
    if problem:
        return _refuse(problem)
    oracle, refusal = _oracle_gate(root, run_id, pending, met_by)
    if refusal:
        return refusal
    engine_out: dict = {}
    problem = _standing_halt_problem(
        root, run_id, {**echo.get(MET_BY_FIELD, {}), **oracle}, proof.named, proof.unwired, engine_out,
    )
    if problem:
        return _unproved(problem, proof)
    if oracle:
        echo = {**echo, MET_BY_ORACLE_FIELD: oracle}
    if in_run:
        problem = _in_run_unclean(root, run_id)
        if problem:
            return _refuse(problem)
    if met_by:
        _stamp_met_by(root, run_id, echo[MET_BY_FIELD], proof.wired)
    echo = {**echo, **_proof_echo(proof.wired, proof.unwired)}
    reply = run_close.sibling_release(root, run_id, sha)
    out: dict = {"ok": True, "run_id": run_id, "sha": sha, "written": True, **echo}
    if reply is not None:
        out["siblings"] = reply
    out.update(_close_landed(
        root, run_id, sha, session_id, True, claims=echo, engine_run=engine_out.get("engine_run"),
    ))
    return _with_next_action(root, run_id, out, reply)
