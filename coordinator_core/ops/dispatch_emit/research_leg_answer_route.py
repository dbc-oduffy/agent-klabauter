"""The research-leg answer route: the exact file, shape and resume call that answer open commissions.

Leaf module: reads only the answers dir; it never imports research_belt_gate_op (the gate imports it).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.ops._path_guard import safe_id

ANSWERS_DIR = "pre-planning/research-leg"
ANSWER_SCHEMA = "research-answer"
ISSUED_FILE = "issued.json"
ROUTE_FILE = "route.json"
ROUTE_KIND = "answer-route"
RESUME_OP = "dispatch.ask_stage"
MARK_OP = "dispatch.research_belt_commission_mark"
BY_QUESTION_DIR = "by-question"
DISPOSITIONS_FILE = "dispositions.json"
_NOT_ANSWERS = frozenset({ISSUED_FILE, ROUTE_FILE, DISPOSITIONS_FILE})


def answer_file_name(commission_id: str) -> Optional[str]:
    """The answer file name for a commission id (`/` becomes `__`), or None when the id is not a safe file name."""
    safe = commission_id.replace("/", "__")
    return f"{safe}.json" if safe_id(safe) else None


def answer_shape(commission_id: str) -> dict:
    """The `research-answer` document a commission's answer file must hold."""
    return {
        "schema": ANSWER_SCHEMA,
        "commission_id": commission_id,
        "answer": "<non-empty text>",
        "cites": ["<non-empty source>"],
    }


def answer_route(
    root: Path,
    run_id: str,
    commissions: Sequence[dict],
    *,
    sizing_rel: Optional[str] = None,
    plan_rel: Optional[str] = None,
) -> dict:
    """The answer route for open `commissions` (rows with `id` and `question`). `root` is unused: paths derive from `run_id` alone.

    Returns `{kind, files: [{commission_id, question, path, shape}], resume, detail}`; `path` is repo-relative
    under the run's answers dir, `resume` is the `dispatch.ask_stage` call that re-reads them. A commission whose
    id is not a safe file name has `path` None.
    """
    base = _answers_dir_rel(run_id)
    files = []
    for row in commissions:
        cid = str(row.get("id") or "")
        name = answer_file_name(cid)
        files.append({
            "commission_id": cid,
            "question": row.get("question") or "",
            "path": f"{base}/{name}" if name else None,
            "shape": answer_shape(cid),
        })
    params: dict = {"run_id": run_id, "research_belt_answers": True}
    if plan_rel:
        params["plan_path"] = plan_rel
        if sizing_rel:
            params["commit_sizing_path"] = sizing_rel
    elif sizing_rel:
        params["sizing_path"] = sizing_rel
    detail = (
        f"Mark each commission with {MARK_OP} (answered with answer and cites, or not_needed with a reason), "
        f"or write one {ANSWER_SCHEMA} JSON file per commission at the listed path, then call "
        f"{RESUME_OP} with the resume params."
    )
    mark = {
        "op": MARK_OP,
        "answered": {"answer": "<non-empty text>", "cites": ["<non-empty source>"]},
        "not_needed": {"reason": "<why the commission is not needed>"},
    }
    return {
        "kind": ROUTE_KIND, "files": files, "mark": mark,
        "resume": {"op": RESUME_OP, "params": params}, "detail": detail,
    }


def _answers_dir_rel(run_id: str) -> str:
    from coordinator_core.session import record_homes

    return f"{record_homes.home_rel('warp')}/{run_id}/{ANSWERS_DIR}"


def _hash_dir(digest, tag: str, directory: Path, skip: frozenset = frozenset()) -> None:
    digest.update(tag.encode("utf-8") + b"\0")
    names = sorted(p.name for p in directory.glob("*.json") if p.is_file() and p.name not in skip) if directory.is_dir() else []
    for name in names:
        digest.update(name.encode("utf-8") + b"\0")
        digest.update((directory / name).read_bytes() + b"\0")


def answers_fingerprint(run_dir: Path) -> str:
    """sha256 over the answers a refire would read: sorted (name, bytes) of `by-question/*.json`, of the flat
    `<id>.json` answer files under the answers dir (never issued.json, route.json or dispositions.json), and the
    bytes of `dispositions.json`. A missing or empty dir hashes stably; it changes when a mark lands."""
    adir = Path(run_dir) / ANSWERS_DIR
    digest = hashlib.sha256()
    _hash_dir(digest, BY_QUESTION_DIR, adir / BY_QUESTION_DIR)
    _hash_dir(digest, "flat", adir, _NOT_ANSWERS)
    disp = adir / DISPOSITIONS_FILE
    digest.update(DISPOSITIONS_FILE.encode("utf-8") + b"\0" + (disp.read_bytes() if disp.is_file() else b""))
    return digest.hexdigest()


def belt_halt_fields(belt: object, *, run_id: str, run_dir: Path, prior_halt: Optional[dict]) -> dict:
    """The halted.json fields a belt-refused stage carries, one source for the Python and JS halts.

    A `research_leg` belt reply with open commissions returns `belt_commissions_open: True`, `open_commission_ids`,
    `answers_fingerprint` (of `run_dir`'s answers now) and a `next_action` exit naming `dispatch.research_belt_commission_mark`;
    it adds `refire_futile` (a string naming the open ids and the mark op) when `prior_halt` recorded the same
    open ids and the same fingerprint, i.e. no mark landed since. Any other belt reply returns only
    `{"belt_commissions_open": False}`: the stage refused on something a mark cannot clear.
    """
    rows = None
    if isinstance(belt, dict) and belt.get("verdict") == "research_leg":
        for key in ("commissions", "unanswered"):
            cand = belt.get(key)
            if isinstance(cand, list) and any(isinstance(r, dict) and r.get("id") for r in cand):
                rows = cand
                break
    ids: list = []
    for row in rows if isinstance(rows, list) else []:
        cid = str(row.get("id") or "") if isinstance(row, dict) else ""
        if cid and cid not in ids:
            ids.append(cid)
    if not ids:
        return {"belt_commissions_open": False}
    fingerprint = answers_fingerprint(run_dir)
    listed = ", ".join(ids)
    fields: dict = {
        "belt_commissions_open": True,
        "open_commission_ids": ids,
        "answers_fingerprint": fingerprint,
        "next_action": {
            "kind": "exit", "route": "revise",
            "call": f"{MARK_OP} {{run_id: {run_id}, commission_id: <id>, disposition: answered|not_needed}} for each of: {listed}",
            "reason": (
                f"Research belt commissions still need answers: {listed}. Mark each with {MARK_OP} "
                f"(answered with answer and cites, or not_needed with a reason), then refire."
            ),
        },
    }
    prior = prior_halt if isinstance(prior_halt, dict) else {}
    if prior.get("open_commission_ids") == ids and prior.get("answers_fingerprint") == fingerprint:
        fields["refire_futile"] = f"no commission was marked since the last halt; still open: {listed}; mark them with {MARK_OP}"
    return fields
