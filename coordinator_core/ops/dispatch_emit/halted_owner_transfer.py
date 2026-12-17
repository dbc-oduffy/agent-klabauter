"""Transfer ownership of one halted run to the calling session, bound to the predecessor's token and write set."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import run_token

OP_NAME = "dispatch.transfer_halted_run_owner"
RECEIPT_FILE = "owner-transfer.json"
_PARAMS = ("run_id", "predecessor_session_id", "predecessor_token", "script_path")
_BINDINGS = ("writes_sha256", "receipt_digest")
_TOKEN_KINDS = ({}, {"claimed": True}, {"retired": True}, {"spent": True}, {"halted": True})
_TERMINAL_KINDS = ({"retired": True}, {"spent": True}, {"halted": True})
_SUBMITTER = "submitter_session_id"
_RESTORE = "restore_halt"


def _refuse(run_id: str, reason: str) -> dict:
    return {"ok": False, "run_id": run_id, "transferred": False, "reason": reason}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Make the calling session the owner of one halted run whose predecessor is gone.

    Pass {"run_id", "predecessor_session_id", "predecessor_token", "script_path"} plus exactly one binding:
    `writes_sha256` (a halted run: sha256 of its manifest.json) or `receipt_digest` (a minted, never-started
    run: the digest in its stage-receipt.json). The caller is the attributable session, never a param.
    Writes `owner-transfer.json` and the run stage's `session_id` only; mints, escrows and rewrites nothing
    else. Returns the transfer facts or {"ok": false, "transferred": false, "reason": <code>} with nothing written.
    """
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    if not isinstance(params, dict):
        return {"ok": False, "error": "params must be an object"}
    missing = [k for k in _PARAMS if not isinstance(params.get(k), str) or not params.get(k)]
    if missing:
        return {"ok": False, "error": f"{', '.join(missing)} must be non-empty strings; pass {{{', '.join(_PARAMS)}}}"}
    given = [k for k in _BINDINGS if isinstance(params.get(k), str) and params.get(k)]
    if len(given) != 1 or any(k in params and k not in given for k in _BINDINGS):
        return _refuse(params["run_id"], "write-set-mismatch")
    from coordinator_core.group_em import read_pass

    caller = read_pass.caller_session_id()
    primary = {**{k: params[k] for k in _PARAMS}, given[0]: params[given[0]]}
    if "siblings" not in params and "continuation" not in params:
        reply = _transfer(Path(repo_root), primary, caller)
    else:
        reply = _transfer_lineage(Path(repo_root), primary, params.get("siblings", []), params.get("continuation"), caller)
    if reply.get("ok") is True:
        from coordinator_core.ops.dispatch_emit import halted_owner_actor

        reply["bound_actor"] = halted_owner_actor.resolve_bound_actor(Path(repo_root), primary["run_id"], caller)
    return reply


def bound_actor(root: Path, run_id: str, candidates: object) -> dict:
    """Resolve the one actor of an inherited or transferred run when the live identities `candidates` disagree.

    One distinct candidate is the actor. Several resolve to the run's receipt owner only when this op's
    `owner-transfer.json` names the run-stage owner and that owner is among the candidates. Otherwise refuses
    {"ok": False, "reason": "actor-ambiguous", "remedy": ...} naming the transfer op and its receipt."""
    from coordinator_core.ops.dispatch_emit import orphan_adopt
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    seen = sorted({c for c in candidates if isinstance(c, str) and c}) if isinstance(candidates, (list, tuple, set, frozenset)) else []
    if len(seen) == 1:
        return {"ok": True, "run_id": run_id, "actor": seen[0], "via": "unique-candidate"}
    run_dir = orphan_adopt.run_dir_of(Path(root), run_id)
    receipt = _read_json(run_dir / RECEIPT_FILE) if run_dir else None
    stage = _read_json(run_dir / RUN_STAGE_FILE) if run_dir else None
    owner = receipt.get("to") if receipt else None
    if seen and owner and stage and stage.get("session_id") == owner and owner in seen:
        return {"ok": True, "run_id": run_id, "actor": owner, "via": RECEIPT_FILE}
    return {
        "ok": False, "run_id": run_id, "reason": "actor-ambiguous", "candidates": seen,
        "remedy": f"coordinator-invoke {OP_NAME} binds one owner for run {run_id} and writes {RECEIPT_FILE}; "
                  f"the receipt's `to` is then the run's one actor",
    }


def _bound(item: object) -> Optional[dict]:
    """One sibling's params in the same shape as the primary's, or None when malformed."""
    if not isinstance(item, dict):
        return None
    if any(not isinstance(item.get(k), str) or not item.get(k) for k in _PARAMS):
        return None
    given = [k for k in _BINDINGS if isinstance(item.get(k), str) and item.get(k)]
    if len(given) != 1 or any(k in item and k not in given for k in _BINDINGS):
        return None
    return {**{k: item[k] for k in _PARAMS}, given[0]: item[given[0]]}


def _transfer_lineage(root: Path, primary: dict, siblings: object, continuation: object, caller: Optional[str]) -> dict:
    """Name `caller` the one owner of the primary run and every sibling halted run on its sizing, then bind a
    continuation request per run. Every run is verified before any run is written, so a refusal writes nothing."""
    from coordinator_core.ops.dispatch_emit import halted_owner_continuation as cont

    run_id = primary["run_id"]
    members = [primary]
    for item in siblings if isinstance(siblings, list) else [None]:
        bound = _bound(item)
        if bound is None:
            return _refuse(run_id, "lineage-unbound")
        members.append(bound)
    ids = [m["run_id"] for m in members]
    if not caller:
        return _refuse(run_id, "caller-unidentified")
    binding: Optional[tuple[int, str]] = None
    if continuation is not None:
        port = continuation.get("port") if isinstance(continuation, dict) else None
        envelope = continuation.get("envelope") if isinstance(continuation, dict) else None
        if not (isinstance(port, int) and isinstance(envelope, str) and cont.valid_binding(port, envelope)):
            return _refuse(run_id, "continuation-unbound")
        binding = (port, envelope)
    owner = cont.lineage_owner(root, ids, caller)
    if not owner.get("ok"):
        return owner
    scoped = [{**m, "_lineage": frozenset(ids)} for m in members]
    for m in scoped:
        facts, target = _eligibility(root, m, caller)
        if target is None:
            return facts
    replies = []
    for m in scoped:
        reply = _transfer(root, m, caller)
        if reply.get("ok") is not True:
            return {**reply, "transferred_run_ids": [r["run_id"] for r in replies]}
        replies.append(reply)
    out = {**replies[0], "lineage_owner": owner["owner"], "siblings": replies[1:]}
    if binding is not None:
        out["continuation"] = [
            cont.continuation_request(root, rid, caller, port=binding[0], envelope=binding[1]) for rid in ids]
    return out


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _eligibility(root: Path, p: dict, caller: Optional[str]) -> tuple[dict, Optional[Path]]:
    """Read-only: (refusal, None) or (facts, run_dir). Facts hold `applied: False` and, when the caller
    already owns the run through this op's receipt, `done: True`."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import (
        ask_stage_receipt, dead_owner_rehome, halted_run, orphan_adopt, restore_retired_mint,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    run_id, pred = p["run_id"], p["predecessor_session_id"]
    if not caller:
        return _refuse(run_id, "caller-unidentified"), None
    if caller == pred:
        return _refuse(run_id, "caller-is-predecessor"), None
    run_dir = orphan_adopt.run_dir_of(root, run_id)
    stage = _read_json(run_dir / RUN_STAGE_FILE) if run_dir else None
    if run_dir is None or stage is None:
        return _refuse(run_id, "predecessor-mismatch"), None
    receipt = _read_json(run_dir / RECEIPT_FILE)
    if receipt is not None and receipt.get("to") != caller:
        return _refuse(run_id, "successor-mismatch"), None
    owner = stage.get("session_id")
    submitter = stage.get(_SUBMITTER) or None
    if receipt is not None and owner == caller and submitter in (None, caller):
        return {"ok": True, "run_id": run_id, "from": receipt.get("from"), "to": caller, "applied": False,
                "manifest_sha256": receipt.get("manifest_sha256"), "token_sha256": receipt.get("token_sha256"),
                **({"receipt_digest": receipt["receipt_digest"]} if "receipt_digest" in receipt else {}),
                "done": True}, run_dir
    if pred not in (owner, submitter) or owner not in (pred, caller):
        return _refuse(run_id, "predecessor-mismatch"), None
    never_started = "receipt_digest" in p
    marker: Optional[dict] = {}
    cleared = False
    fireless = False
    restore = False
    if never_started:
        if (run_dir / ask_stage_receipt.HALTED_NAME).exists():
            try:
                marker = halted_run.read_strict(run_dir)
            except ValueError:
                marker = None
            status = (marker or {}).get("status")
            if status in (halted_run.STATUS_RESUMED, halted_run.STATUS_SUPERSEDED):
                cleared = True
            elif status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
                return _refuse(run_id, "not-halted"), None
            elif status == halted_run.STATUS_HALTED and warp_live.run_has_no_runner(root, run_id):
                cleared = fireless = True
            else:
                return _refuse(run_id, "run-started"), None
        if not dead_owner_rehome.death_witnessed(pred):
            return _refuse(run_id, "predecessor-live"), None
    else:
        try:
            marker = halted_run.read_strict(run_dir)
        except ValueError:
            marker = None
        if marker and marker.get("status") == halted_run.STATUS_SUPERSEDED:
            why = _restore_refusal(root, run_id, marker, stage)
            if why is not None:
                return _refuse(run_id, why), None
            restore = True
        elif not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return _refuse(run_id, "not-halted"), None
        if not dead_owner_rehome.death_witnessed(pred) or not _halted_predecessor_gone(root, run_id, pred):
            return _refuse(run_id, "predecessor-live"), None
    record = None
    if run_token._well_formed(run_id, p["predecessor_token"], p["script_path"]):
        for kind in _TOKEN_KINDS:
            cand = run_token._read_rec(root, run_id, **kind)
            if run_token._matches(cand, run_id, p["predecessor_token"], p["script_path"], root, any_age=True):
                record = cand
                break
    if record is None or record.get("session_id") != pred:
        return _refuse(run_id, "token-unverified"), None
    try:
        manifest_sha = hashlib.sha256((run_dir / "manifest.json").read_bytes()).hexdigest()
    except OSError:
        return _refuse(run_id, "receipt-digest-mismatch" if never_started else "write-set-mismatch"), None
    extra: dict = {}
    if never_started:
        if ask_stage_receipt.landed(run_dir, p["receipt_digest"]) is None:
            return _refuse(run_id, "receipt-digest-mismatch"), None
        try:
            started = _start_evidence(root, run_id, run_dir, record, stage, cleared, fireless)
        except (OSError, ValueError, KeyError):
            started = "start evidence unreadable"
        if started is not None:
            return _refuse(run_id, "run-started"), None
        extra = {"receipt_digest": p["receipt_digest"]}
    elif manifest_sha != p["writes_sha256"]:
        return _refuse(run_id, "write-set-mismatch"), None
    if submitter is not None:
        extra["from_submitter"] = submitter
    if _successor_live(root, run_id, run_dir, record, marker or {}, p.get("_lineage", frozenset())):
        return _refuse(run_id, "successor-live"), None
    if restore:
        extra[_RESTORE] = True
    return {"ok": True, "run_id": run_id, "from": pred, "to": caller, "applied": False,
            "manifest_sha256": manifest_sha, "token_sha256": record.get("sha256"), **extra}, run_dir


def _restore_refusal(root: Path, run_id: str, marker: dict, stage: dict) -> Optional[str]:
    """None when a `superseded` marker of kind `run_failed` over a fireless `halted` run stage may be restored to
    `halted` (no run launched after it and none named by its evidence holds the run); else the refusal code."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.failed_fire_halt import HALT_RUN_FAILED

    sizing = marker.get("sizing_rel")
    if marker.get("halted") != HALT_RUN_FAILED or stage.get("stage") != "halted" or stage.get("fire_id"):
        return "not-halted"
    if not isinstance(sizing, str) or not sizing:
        return "not-halted"
    if halted_run._successor_launched(root, run_id, sizing)[0]:
        return "successor-live"
    evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
    named = (evidence.get("successor") if isinstance(evidence, dict) else None) or marker.get("superseded_by")
    if isinstance(named, str) and named != run_id and (
        halted_run.fire_live(root, named) or any(o.get("run_id") == named for o in run_token.live_records(root))
    ):
        return "successor-live"
    return None


def _halted_predecessor_gone(root: Path, run_id: str, pred: str) -> bool:
    """True when no live record holds the run and a terminal one exists, or the run's only live record is its own,
    bound to `pred`, with no live fire (a pending-oracle mint no one consumed)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if not run_token._present(root, run_id):
        return any(run_token._present(root, run_id, **kind) for kind in _TERMINAL_KINDS)
    own = run_token._read_rec(root, run_id) or {}
    return own.get("session_id") == pred and not halted_run.fire_live(root, run_id)


def _start_evidence(
    root: Path, run_id: str, run_dir: Path, record: dict, stage: dict, cleared: bool, fireless: bool = False,
) -> Optional[str]:
    """Why a never-started run counts as started, else None. A merely staged stage is not a start; a stage that
    carries a fire id or `warp_run`, or is past minted/staged, is. With `cleared` (a resumed or superseded halt) every
    indexed fire must be `exited` and none live; without it any fire record is a start. With `fireless` (a halt
    `warp_live.run_has_no_runner` proves unlaunched) the emit, script and submission files and any launch are no
    evidence, since they exist for a run that was composed and never fired; only the stage stamps and fire records count."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import (
        ask_stage_receipt, halted_run, minted_run, restore_retired_mint, staged_stall,
    )

    for path in () if fireless else (
        minted_run._emit_record_path(root, run_id), root / record["script_path"], warp_live._submission_path(root, run_id),
    ):
        if path is None:
            continue
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return path.name
    if stage.get("fire_id") or stage.get("warp_run") or stage.get("stage") not in (None, "minted", "staged"):
        return "run stage"
    fires = staged_stall.fire_records_for_run(root, run_id)
    if halted_run.fire_live(root, run_id) or any(not cleared or rec.get("state") != "exited" for _, rec in fires):
        return "workflow fire record"
    if not fireless and warp_live._has_launch(record, warp_live._launch_dirs(None)):
        return "workflow launch"
    for entry in run_dir.iterdir():
        if entry.name != ask_stage_receipt.HALTED_NAME and any(entry.match(g) for g in restore_retired_mint._STARTED_GLOBS):
            return entry.name
    return None


def _successor_live(root: Path, run_id: str, run_dir: Path, record: dict, marker: dict, lineage: frozenset = frozenset()) -> bool:
    """True when a live fire holds the run, another live token carries its sizing or ask, or a later run binds its sizing; a run in `lineage` is a sibling, never a successor."""
    from coordinator_core.ops.dispatch_emit import halted_run, orphan_adopt

    if halted_run.fire_live(root, run_id):
        return True
    sizing = record.get("sizing_rel") or marker.get("sizing_rel")
    ask = record.get("ask_sha256")
    for other in run_token.live_records(root):
        if other.get("run_id") == run_id or other.get("run_id") in lineage:
            continue
        if (ask and other.get("ask_sha256") == ask) or (sizing and other.get("sizing_rel") == sizing):
            return True
    later = orphan_adopt._superseder(root, run_id, sizing) if isinstance(sizing, str) and sizing else None
    if not later or later in lineage:
        return False
    return halted_run.fire_live(root, later) or any(o.get("run_id") == later for o in run_token.live_records(root))


def _transfer(root: Path, p: dict, caller: Optional[str]) -> dict:
    from coordinator_core.ops.dispatch_emit import ask_contract

    run_id = p["run_id"]
    facts, run_dir = _eligibility(root, p, caller)
    if run_dir is None:
        return facts
    done = facts.pop("done", False)
    if done:
        return facts
    restore = facts.pop(_RESTORE, False)
    if restore:
        from coordinator_core.ops.dispatch_emit import halted_run

        if not halted_run.restore_superseded_halt(run_dir):
            return _refuse(run_id, "changed-during-transfer")
    receipt = run_dir / RECEIPT_FILE
    body = {k: facts[k] for k in ("run_id", "from", "from_submitter", "to", "manifest_sha256", "token_sha256", "receipt_digest") if k in facts}
    tmp = run_dir / f".{RECEIPT_FILE}.{os.getpid()}.{time.time_ns()}"
    try:
        with tmp.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump({**body, "transferred_at": time.time()}, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        again, target = _eligibility(root, p, caller)
        if target is None:
            return again
        again.pop("done", None)
        if again != facts:
            return _refuse(run_id, "changed-during-transfer")
        try:
            os.link(tmp, receipt)
        except FileExistsError:
            held = _read_json(receipt)
            if held is None or held.get("to") != caller:
                return _refuse(run_id, "successor-mismatch")
        except OSError as exc:
            return _refuse(run_id, f"receipt-not-writable: {exc}")
    finally:
        tmp.unlink(missing_ok=True)
    try:
        ask_contract.adopt_run_stage_at(run_dir, caller)
        _rebind_submitter(run_dir, str(caller))
    except (OSError, ValueError) as exc:
        return _refuse(run_id, f"stage-not-writable: {exc}")
    return {**facts, "applied": True, **({"restored_halt": True} if restore else {})}


def _rebind_submitter(run_dir: Path, caller: str) -> None:
    """Set the run stage's `submitter_session_id` to `caller` when the stage carries one, in one atomic write."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    @ask_contract._locks_run_stage()
    def rewrite(record_path: Path) -> None:
        path = Path(record_path) / ask_contract.RUN_STAGE_FILE
        data = ask_contract._read_json_object(path)
        if data is None or not data.get(_SUBMITTER) or data[_SUBMITTER] == caller:
            return
        data[_SUBMITTER] = caller
        ask_contract.atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    rewrite(run_dir)
