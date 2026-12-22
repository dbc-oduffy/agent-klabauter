"""``dispatch.preflight_distinct_plan``: a read-only report of what binding a run to a sha-pinned off-tree draft
would do. Writes nothing.

Params: ``{run_id, draft_path, plan_sha256}``. Reply ``{ok, run_id, plan: {source_path, sha256, status,
would_bind_to}, current_plan: {sizing, halted, resume, manifest}, dispatchable_rows, writes, retired_rows,
waiting_rows, owed_evidence, carried: {chain, revisions}, pending_carry, stage_view, bind_blockers, next}``, or
``{ok: False, refusal}`` for a bad param or a draft that is not the pinned bytes. ``ok`` with a non-empty
``bind_blockers`` means the bind refuses. The row fields are None when the draft's rows cannot be read; a blocker says
why. ``stage_view`` is ``{rows: [{row_id, register_rows, brief_sha256}], renderer, refusal}``, None with no
dispatchable row; its briefs lack the ``pending_carry`` revisions.
"""

from __future__ import annotations

import json
import shlex
import tempfile
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run, plan_bind_contract as pbc, requirements_ledger, run_notes
from coordinator_core.ops.dispatch_emit import sizing_fire, stage_preview_op
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD, record_dir
from coordinator_core.ops.dispatch_emit.stage_selected_rows_op import APPROVED_STATUSES, _plan_status

_ROW_FIELDS = ("dispatchable_rows", "writes", "retired_rows", "waiting_rows", "owed_evidence")


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _text_or_none(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def _current_plan(root: Path, run_id: str) -> dict:
    """Each record's own answer for the run's plan, None where it names none."""
    record = record_dir(root, run_id)
    marker = _read_json(record / halted_run.HALTED_FILE)
    manifest = _read_json(record / "manifest.json")
    sizing_rel = _text_or_none((requirements_ledger.read_run(record) or {}).get("sizing_rel")) or _text_or_none(
        marker.get("sizing_rel"))
    sizing: dict = {}
    if sizing_rel:
        try:
            sizing = sizing_fire.load_sizing(root, sizing_rel)
        except (OSError, ValueError, sizing_fire.SizingFireRefused):
            sizing = {}
    return {
        "sizing": _text_or_none(sizing.get("plan")),
        "halted": _text_or_none(marker.get(HALT_PLAN_FIELD)),
        "resume": _text_or_none(_read_json(record / "resume.json").get("resume_plan_rel")),
        "manifest": _text_or_none(manifest.get("plan_path")) or _text_or_none(manifest.get("plan_rel")),
    }


def _revisions(root: Path, chain: tuple[str, ...]) -> list[dict]:
    """The live revise notes, register rows and PM verbatims the chain holds, each naming the run it was read from."""
    notes: list[dict] = []
    rows: list[dict] = []
    seen_rows: set = set()
    for member in chain:
        notes.extend(requirements_ledger.carried_notes(root, member))
        claims = requirements_ledger._register_claims(root, member)
        if not claims:
            continue
        for row in claims["rows"]:
            key = (claims["rel"], str(row.get("id")))
            if key not in seen_rows:
                seen_rows.add(key)
                rows.append({"kind": "register_row", "run": member, "id": key[1], "text": row.get("source_text")})
        for label, turn, words in claims["verbatims"]:
            key = (claims["rel"], label, words)
            if turn not in claims["unrelated"] and key not in seen_rows:
                seen_rows.add(key)
                rows.append({"kind": "pm_verbatim", "run": member, "id": label, "text": words})
    live = run_notes.live(requirements_ledger.fold_retractions(notes))
    return [{"kind": "note", "run": n["run"], "id": n["id"], "text": n["note"], "at": n["at"]} for n in live] + rows


def _revision_key(revision: dict) -> tuple:
    if revision["kind"] == "note":
        return ("note", revision["text"], revision["at"])
    return ("row", " ".join(str(revision["text"] or "").split()))


def _pending_carry(root: Path, run_id: str, revisions: list[dict]) -> list[dict]:
    """The `{origin, id}` of each of `revisions` that `run_id` does not hold itself."""
    held = {_revision_key(r) for r in _revisions(root, (run_id,))}
    return [{"origin": r["run"], "id": r["id"]} for r in revisions if _revision_key(r) not in held]


def _stage_view(root: Path, run_id: str, plan_rel: str, draft: pbc.Draft, rows: list[str]) -> dict:
    """The briefs `rows` of the draft would stage with, rendered in a temporary dir outside the repo."""
    shown: list[dict] = []
    refusal: Optional[str] = None
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        if pbc._inside(work, root):
            refusal = "the temporary dir is inside the repo; point TMPDIR outside it"
        else:
            try:
                _, rendered = stage_preview_op.render_view(root, work, run_id, plan_rel, draft.data, rows)
                shown = [{k: r[k] for k in ("row_id", "register_rows", "brief_sha256")} for r in rendered]
            except (OSError, ValueError) as exc:
                refusal = str(exc).replace((work / "root").as_posix(), root.as_posix())
                refusal = refusal.replace(work.as_posix(), "<preview dir>")
    return {"rows": shown, "renderer": stage_preview_op.renderer_identity(), "refusal": refusal}


def _next_call(run_id: str, draft: pbc.Draft, approved: bool) -> str:
    params = {"run_id": run_id, "draft_path": str(draft.path), "plan_sha256": draft.sha256}
    if not approved:
        params["scope_approval_id"] = "<scope_approval_id>"
    return f"coordinator-invoke {pbc.OP_BIND_DISTINCT_PLAN} {shlex.quote(json.dumps(params))}"


def preflight(root: Path, params: dict) -> dict:
    """The ``dispatch.preflight_distinct_plan`` reply for `params` over the main worktree `root`."""
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    path, sha = params.get("draft_path"), params.get("plan_sha256")
    if not isinstance(path, str) or not path or not isinstance(sha, str):
        return _refuse("draft_path and plan_sha256 are required strings", run_id)
    try:
        draft = pbc.read_draft(root, path, sha)
    except pbc.PlanBindRefused as exc:
        return _refuse(str(exc), run_id)

    would_bind_to: Optional[str] = None
    seen: dict = dict.fromkeys(_ROW_FIELDS)
    try:
        would_bind_to = pbc.destination(root, run_id, draft)
        seen = pbc.inspect(draft.text, root / would_bind_to)
    except pbc.PlanBindRefused:
        pass  # bind_blockers names it
    try:
        chain = pbc.chain_of(root, run_id)
    except pbc.PlanBindRefused:
        chain = (run_id,)  # bind_blockers names it
    status = _plan_status(draft.text)
    revisions = _revisions(root, chain)
    ready = seen["dispatchable_rows"]
    return {
        "ok": True,
        "run_id": run_id,
        "plan": {
            "source_path": str(draft.path), "sha256": draft.sha256, "status": status, "would_bind_to": would_bind_to,
        },
        "current_plan": _current_plan(root, run_id),
        **{key: seen[key] for key in _ROW_FIELDS},
        "carried": {"chain": list(chain), "revisions": revisions},
        "pending_carry": _pending_carry(root, run_id, revisions),
        "stage_view": _stage_view(root, run_id, would_bind_to, draft, ready) if ready else None,
        "bind_blockers": pbc.bind_blockers(root, run_id, draft, None),
        "next": _next_call(run_id, draft, status in APPROVED_STATUSES),
    }


@register_op(pbc.OP_PREFLIGHT_DISTINCT_PLAN)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.preflight_distinct_plan": read-only report on a sha-pinned off-tree draft."""
    if repo_root is None:
        return _refuse(f"{pbc.OP_PREFLIGHT_DISTINCT_PLAN} requires repo_root")
    try:
        return preflight(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}")
