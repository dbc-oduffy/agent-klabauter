"""``dispatch.bind_distinct_plan``: bind a halted run to a sha-pinned off-tree draft and carry its chain's revisions.

Params: ``{run_id, draft_path, plan_sha256, scope_approval_id?}``. Writes, in order: the draft copied into
``docs/plans/``, ``plan-bind.json`` as ``pending``, the chain's notes, register rows and ``all_of_pm_ask`` onto the
run, the sizing's ``plan:`` edge, then the record as ``bound``. A repeat of the same call finishes from any step;
on a bound run it replies ``applied: false``. No other run's record is written.
Reply ``{ok, applied, run_id, bind_id, plan_path, plan_sha256, scope_approval_id, previous_plan_edge, chain,
carried}`` or ``{ok: False, run_id, refusal, blockers}``.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.frontmatter.yaml_load import safe_load
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.locked_write import LockTimeout, MutateAbort, held_lock, locked_rmw
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import halted_run, plan_bind_contract as contract
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger, run_notes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.sizing_verbatim_citation import recite_marked_paths
from coordinator_core.session.declared_writes import declare_write

LOCK_WAIT_SECS = 5.0
_FIELDS = tuple(Field(name, kind, required=required) for name, kind, required in contract.BIND_PARAMS)


def _refuse(message: str, run_id: Optional[str] = None, blockers: Optional[list] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message, "blockers": blockers or []}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _reply(run_id: str, record: dict, applied: bool) -> dict:
    keys = ("bind_id", "plan_path", "plan_sha256", "scope_approval_id", "previous_plan_edge", "chain", "carried")
    return {"ok": True, "applied": applied, "run_id": run_id, **{k: record[k] for k in keys}}


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data, preserve_mode=False)
    declare_write(path)


def _write_record(record_path: Path, record: dict) -> None:
    _write(record_path, (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))


def _sizing_rel(root: Path, run_id: str) -> str:
    record = record_dir(root, run_id)
    rel = (ledger.read_run(record) or {}).get("sizing_rel") or (halted_run.read_strict(record) or {}).get("sizing_rel")
    return str(rel).replace("\\", "/")


def _current_edge(root: Path, sizing_rel: str) -> Optional[str]:
    doc = safe_load(ledger._sizing_path(root, sizing_rel).read_text(encoding="utf-8")) or {}
    edge = doc.get("plan")
    return str(edge) if edge else None


def _move_edge(root: Path, sizing_rel: str, previous: Optional[str], plan_rel: str) -> None:
    """Compare-and-set the sizing's `plan:` from `previous` to `plan_rel`; MutateAbort when it is neither."""
    import yaml

    def mutate(old: str) -> str:
        doc = safe_load(old) or {}
        edge = doc.get("plan")
        if edge == plan_rel:
            return old
        if (str(edge) if edge else None) != previous:
            raise MutateAbort(f"{sizing_rel} `plan:` moved to {edge!r} during the bind; expected {previous!r}")
        doc["plan"] = plan_rel
        text = yaml.safe_dump(doc, default_flow_style=False, sort_keys=False, allow_unicode=True, width=100000)
        text = ledger._validated(recite_marked_paths(old, text))
        return text.replace("\n", "\r\n") if "\r\n" in old else text

    path = ledger._sizing_path(root, sizing_rel)
    locked_rmw(path, mutate, repo_root=root, timeout=LOCK_WAIT_SECS)
    declare_write(path)


def _missing(root: Path, run_id: str, chain: tuple[str, ...]) -> list[str]:
    """Every live note and owed register row of the chain that `run_id` does not hold."""
    held = {(e["note"], e["at"]) for e in ledger.carried_notes(root, run_id)}
    missing: list[str] = []
    for member in chain:
        if member == run_id:
            continue
        for e in run_notes.live(ledger.carried_notes(root, member)):
            if (e["note"], e["at"]) not in held:
                missing.append(f"note {e['run']} {e['id']}")
        sizing_rel = (ledger.read_run(record_dir(root, member)) or {}).get("sizing_rel")
        if not sizing_rel:
            continue
        pred, succ = ledger._register_claims(root, member), ledger._register_claims(root, run_id)
        if pred is None:
            missing.append(f"register of {member}: sizing {sizing_rel} is unreadable")
        elif succ is None:
            if pred["rows"] or pred["verbatims"]:
                missing.append(f"register of {member}: run {run_id} has no readable register to hold it")
        else:
            verbatims, rows, sources = ledger._owed_from(pred, succ)
            missing.extend(f"{member} {label}" for label, _, _ in verbatims)
            missing.extend(f"{member} {row.get(rr.ROW_ID)}" for row in rows)
            missing.extend(f"{member} source {s['doc']}" for s in sources)
    return missing


def _carried(root: Path, run_id: str, chain: tuple[str, ...]) -> list[dict]:
    """The chain members' live notes and register rows, one entry per distinct text, each naming its origin run."""
    seen: set[tuple] = set()
    out: list[dict] = []

    def add(key: tuple, entry: dict) -> None:
        if key not in seen:
            seen.add(key)
            out.append(entry)

    for member in chain:
        if member == run_id:
            continue
        for e in run_notes.live(ledger.carried_notes(root, member)):
            add(("note", e["note"], e["at"]), {
                "kind": "note", "origin": e.get("origin_run") or e["run"], "id": e.get("origin_id") or e["id"],
                "text": e["note"],
            })
        claims = ledger._register_claims(root, member)
        if claims is None:
            continue
        for row in claims["rows"]:
            text = str(row.get(rr.ROW_TEXT) or "")
            add(("row", " ".join(text.split())), {
                "kind": "register_row", "origin": member, "id": str(row.get(rr.ROW_ID)), "text": text,
            })
        for label, turn, words in claims["verbatims"]:
            if turn not in claims["unrelated"]:
                add(("row", " ".join(words.split())), {
                    "kind": "pm_verbatim", "origin": member, "id": label, "text": words,
                })
    return out


def _apply(root: Path, run_id: str, draft: contract.Draft, scope_approval_id: Optional[str]) -> dict:
    record_path = record_dir(root, run_id) / contract.BIND_FILE
    try:
        existing = contract.read_bind_record(root, run_id)
    except contract.BindRecordMalformed:
        existing = None  # bind_blockers names it
    if existing and existing["state"] == contract.STATE_BOUND and existing["plan_sha256"] == draft.sha256:
        return _reply(run_id, existing, applied=False)

    blockers = contract.bind_blockers(root, run_id, draft, scope_approval_id)
    if blockers:
        return _refuse("; ".join(f"{b['name']}: {b['detail']}" for b in blockers), run_id, blockers)

    chain = contract.chain_of(root, run_id)
    sizing_rel = _sizing_rel(root, run_id)
    if existing:
        record = {**existing, "chain": list(chain)}
        record["scope_approval_id"] = existing["scope_approval_id"] or scope_approval_id
    else:
        record = {
            "state": contract.STATE_PENDING, "bind_id": uuid.uuid4().hex,
            "plan_path": contract.destination(root, run_id, draft),
            "plan_sha256": draft.sha256, "source_path": str(draft.path),
            "scope_approval_id": scope_approval_id, "previous_plan_edge": _current_edge(root, sizing_rel),
            "chain": list(chain), "carried": [],
        }
    plan_rel = record["plan_path"]

    target = root / plan_rel
    if not target.is_file():
        _write(target, draft.data)
    elif not contract.holds_pinned(target.read_bytes(), draft.sha256):
        return _refuse(f"{plan_rel} holds other bytes", run_id)
    _write_record(record_path, record)

    for member in chain:
        if member != run_id:
            ledger.carry_notes(root, [member], run_id, link=False)
            ledger._carry_register(root, member, run_id, link=False)
    missing = _missing(root, run_id, chain)
    if missing:
        return _refuse(f"carry incomplete, the bind stays pending: {', '.join(missing)}", run_id)

    _move_edge(root, sizing_rel, record["previous_plan_edge"], plan_rel)
    record = {**record, "state": contract.STATE_BOUND, "carried": _carried(root, run_id, chain)}
    _write_record(record_path, record)
    return _reply(run_id, record, applied=True)


def bind(root: Path, params: dict) -> dict:
    """Bind `params["run_id"]` to the draft; a refusal replies `ok: False` and never raises."""
    bad = validate_params(contract.OP_BIND_DISTINCT_PLAN, params, _FIELDS)
    if bad:
        return _refuse(bad["error"])
    run_id = params["run_id"]
    root = Path(root)
    try:
        draft = contract.read_draft(root, params["draft_path"], params["plan_sha256"])
        record = record_dir(root, run_id)
        if not record.is_dir():
            return _refuse(f"run {run_id} has no record dir", run_id)
        with held_lock(record / contract.BIND_FILE, timeout=LOCK_WAIT_SECS):
            return _apply(root, run_id, draft, params.get("scope_approval_id"))
    except LockTimeout as exc:
        return _refuse(f"another writer holds a lock this bind needs: {exc}", run_id)
    except MutateAbort as exc:
        return _refuse(str(exc), run_id)
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}", run_id)


@register_op(contract.OP_BIND_DISTINCT_PLAN)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.bind_distinct_plan": see the module docstring."""
    if repo_root is None:
        return _refuse(f"{contract.OP_BIND_DISTINCT_PLAN} requires repo_root")
    return bind(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
