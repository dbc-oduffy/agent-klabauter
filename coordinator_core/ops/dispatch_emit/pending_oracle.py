"""Pending-external-oracle rows for `dispatch.record_halted_run_landed`.

A relayed row whose closing evidence is owned outside the run is held open, never met: an entry names an
`owner`, a `closing_check` and a `requester_citation`. `accepted_partial` is not a state anywhere. Entry
writes one PM-facing flag record per (run, row); the run stays halted and is refired through an ask carrying
`resume_run_id` once a closing check passes.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import repo_root_is_checkout
from coordinator_core.session import record_homes
from coordinator_core.win_portability import no_console_creationflags

REQUIRED_FIELDS = ("owner", "closing_check", "requester_citation")

#: Refusal text for the PM-rejected terminal state, in any key or value position.
ACCEPTED_PARTIAL_REFUSAL = "accepted_partial is not a state"

#: One check runs per pending row per call, so a hung oracle must not hold the op past the 500ms
#: brightline; a timeout leaves the row pending.
CLOSING_CHECK_TIMEOUT_S = 0.5

#: PM-facing flag records, one file per (run, row), under the main worktree.
PM_FLAGS_DIR = record_homes.home_rel("pm-flags")

#: Row-id prefixes of the stage-wait holds (`stranded_wait`: a dead blocker, a refused `close_landed`). The engine
#: resolves these itself, so `write_pm_flag` writes no flag and sends no notice for them: the returned path never
#: exists and the hold ends on the next sweep.
ENGINE_RESOLVED_ROW_PREFIXES = ("blocker-", "close-landed-refused")

_CLOSED_SUFFIX = ".closed"

#: Seconds between `on_idle_tick` closing-check passes per repo; a check spawns a process.
TICK_INTERVAL_S = 300.0

_last_tick: dict = {}

_BANNED = "accepted_partial"

_log = logging.getLogger(__name__)


def _mentions_banned(value: Any) -> bool:
    if isinstance(value, str):
        return _BANNED in value.lower()
    if isinstance(value, Mapping):
        return any(_mentions_banned(k) or _mentions_banned(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_mentions_banned(v) for v in value)
    return False


def _check_problem(row: str, check: Any) -> Optional[str]:
    if not isinstance(check, Mapping):
        return f"pending_oracle row {row}: closing_check must be an object {{command: argv list, expect: str}}"
    command, expect = check.get("command"), check.get("expect")
    if isinstance(command, str):
        return f"pending_oracle row {row}: closing_check.command must be an argv list, not a string"
    if not isinstance(command, list) or not command or not all(isinstance(a, str) and a for a in command):
        return f"pending_oracle row {row}: closing_check.command must be a non-empty argv list of strings"
    if not isinstance(expect, str) or not expect.strip():
        return f"pending_oracle row {row}: closing_check.expect must be a non-empty string"
    return None


def validate(entries: Any) -> Optional[str]:
    """The refusal text for a `{row id: entry}` map, None when every entry is fully owned and cited."""
    if _mentions_banned(entries):
        return ACCEPTED_PARTIAL_REFUSAL
    if not isinstance(entries, Mapping) or not entries:
        return "pending_oracle must be a non-empty object {row id: entry}"
    for row, entry in entries.items():
        if not isinstance(row, str) or not safe_id(row):
            return f"pending_oracle row id {row!r} is not a safe id"
        if not isinstance(entry, Mapping):
            return f"pending_oracle row {row}: entry must be an object with {', '.join(REQUIRED_FIELDS)}"
        for field in REQUIRED_FIELDS:
            value = entry.get(field)
            if value is None or (isinstance(value, (str, list, dict)) and not value):
                return f"pending_oracle row {row}: missing or empty field {field}"
            if isinstance(value, str) and not value.strip():
                return f"pending_oracle row {row}: missing or empty field {field}"
        problem = _check_problem(row, entry["closing_check"])
        if problem:
            return problem
    return None


def flag_path(root: Path, run_id: str, row: str) -> Path:
    """Where the PM flag for (run_id, row) lives, under the main worktree."""
    return main_worktree_root(Path(root)) / PM_FLAGS_DIR / f"{run_id}.{row}.json"


def _closure_path(root: Path, run_id: str, row: str) -> Path:
    return flag_path(root, run_id, row).with_suffix(".cleared")


def write_pm_flag(root: Path, run_id: str, row: str, entry: Mapping[str, Any]) -> Path:
    """Write the PM flag record for (run_id, row) and return its path; a repeat call writes nothing.

    The first write also hands a best-effort notice to the live Group EM (the EM session that fronts the
    PM); the durable record is the file, never the notice. The record carries the refire ask."""
    if not (safe_id(run_id) and safe_id(row)):
        raise ValueError(f"unsafe run id or row id: {run_id!r}, {row!r}")
    path = flag_path(root, run_id, row)
    if path.exists() or row.startswith(ENGINE_RESOLVED_ROW_PREFIXES):
        return path
    record = {
        "kind": "pending_oracle",
        "run_id": run_id,
        "row": row,
        "owner": entry.get("owner"),
        "closing_check": entry.get("closing_check"),
        "requester_citation": entry.get("requester_citation"),
        "refire": {"resume_run_id": run_id},
        "needs_pm": True,
    }
    cited = None
    try:
        from coordinator_core.session import scratch_citations

        cited = scratch_citations.advisory(
            f"{PM_FLAGS_DIR}/{path.name}",
            json.dumps(record, indent=2, ensure_ascii=False),
            main_worktree_root(Path(root)),
        )
    except Exception:  # noqa: BLE001 -- an advisory never costs the flag
        pass
    if cited:
        record["scratch_citations"] = cited
    atomic_write_bytes(path, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    try:
        from coordinator_core.ops.dispatch_emit.halt_split_tree import send_live_gem

        send_live_gem(
            main_worktree_root(Path(root)),
            f"PM flag: run {run_id} row {row} is pending external oracle (owner {entry.get('owner')}); "
            f"requester citation: {entry.get('requester_citation')}. Refire with resume_run_id: {run_id}. "
            f"Record: {path}" + (f"\n{cited}" if cited else ""),
        )
    except Exception:  # noqa: BLE001 -- the flag file is the record; the notice is best-effort
        pass
    return path


def is_engine_served_root(root: Path) -> bool:
    """False when *root* is the group-em home; True otherwise, and when the home cannot be resolved."""
    try:
        from coordinator_core.group_em import gem_home

        return not gem_home.is_home(root)
    except Exception:  # noqa: BLE001 -- an unresolvable home never blocks a refire
        return True


#: Scope a refire of a read-only review sizing carries; the refire composes no build leg.
REVIEW_ONLY_SCOPE = "review-only"

#: Record-dir file that marks a run whose critique reached its reader outside the run.
CRITIQUE_DELIVERED_FILE = "critique-delivered.json"


def sizing_scope(root: Path, sizing_rel: str) -> Optional[str]:
    """`REVIEW_ONLY_SCOPE` when the sizing declares `review_only: true` or `scope: review-only`, else None.

    An unreadable sizing reads None: the refire's own admission refuses it."""
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing

    try:
        doc = load_sizing(Path(root), sizing_rel)
    except Exception:  # noqa: BLE001 -- scope is advisory; the drain's own load refuses an unreadable sizing
        return None
    scope = doc.get("scope")
    if doc.get("review_only") is True or (
        isinstance(scope, str) and scope.strip().lower().replace("_", "-") == REVIEW_ONLY_SCOPE
    ):
        return REVIEW_ONLY_SCOPE
    return None


def critique_delivered(root: Path, run_id: str) -> bool:
    """True when the run's critique was already delivered independently: its `halted.json` carries a truthy
    `critique_delivered`, or its record dir holds `CRITIQUE_DELIVERED_FILE`. A retry then repeats nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        directory = record_dir(Path(root), run_id)
        if (directory / CRITIQUE_DELIVERED_FILE).is_file():
            return True
        return bool((halted_run.read_strict(directory) or {}).get("critique_delivered"))
    except Exception:  # noqa: BLE001 -- an unreadable record never suppresses a refire
        return False


def spool_refire(
    root: Path, run_id: str, sizing_rel: str, attempt: int, *, source: str = "pending-oracle", reason: str = "",
    charge: bool = True, queued: bool = False, prior: int = 0, recovery_event: Optional[dict] = None,
) -> bool:
    """Publish one held entry for a verified recovery event. Never raises.

    A review-only sizing's entry carries `review_only: true` in its args and `scope` in its header, so the
    refire composes no build leg. A run whose critique was already delivered spools nothing."""
    try:
        root = Path(main_worktree_root(Path(root))).resolve()
        if recovery_event is None or not safe_id(run_id) or not is_engine_served_root(root):
            return False
        from coordinator_core.ops.dispatch_emit import auto_resume_gate

        if auto_resume_gate.held(root, run_id) or auto_resume_gate.barred(root, run_id, recovery_event.get("clearing_witness")):
            return False
        if critique_delivered(root, run_id):
            return False
        from coordinator_core.ops.workflow_fire.issued_deadline import issued_run_binding

        if "issued_deadline" in recovery_event or issued_run_binding(root, run_id=run_id) is not None:
            return False
        from coordinator_core.ask_spool.drain import recovery_obstruction

        if recovery_obstruction(root, run_id, sizing_rel):
            return False
        if owner_withdrew(root, sizing_rel):
            return False
        return bool(_spool_entry(root, run_id, sizing_rel, reason=reason, recovery_event=recovery_event))
    except Exception:  # noqa: BLE001 -- the PM flag and the refusal still carry the refire ask
        return False


def owner_withdrew(root: Path, sizing_rel: str) -> bool:
    """Whether the run's owner withdrew a minted refire of this sizing (`withdrawn_by` "owner"): every recovery
    mints a new run id and spool id, so the withdrawal of one would not stop the next (Mac ca4756: 07655b, 7f80d6,
    859c92, one an hour). Only entries in `.withdrawn` state are read, never the whole spool."""
    return any(args.get("sizing") == sizing_rel for _header, args in _owner_withdrawn(root))


def _owner_withdrawn(root: Path) -> Iterable[tuple]:
    """`(header, args)` of each spool entry its owner withdrew."""
    from coordinator_core.ask_spool import record as spool

    base = spool.spool_dir(str(root))
    try:
        names = [e.name for e in os.scandir(base) if e.name.endswith(spool.WITHDRAWN_SUFFIX)]
    except OSError:
        return
    for name in names:
        try:
            header, payload = spool.read_entry(os.path.join(base, name))
            if header.get("withdrawn_by") != "owner":
                continue
            args = (json.loads(payload or b"{}").get("tool_input") or {}).get("args") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(args, dict):
            yield header, args


def spool_research_rerun(
    root: Path, run_id: str, origin: str, *, reason: str, recovery_event: dict,
) -> bool:
    """Publish one held entry that re-runs halted research run ``run_id``, which has no sizing. Never raises.

    True only when a new entry was written; a `SpoolRefusal` names a lasting reason none was."""
    try:
        root = Path(main_worktree_root(Path(root))).resolve()
        if not (safe_id(run_id) and safe_id(origin)) or recovery_event.get("research_origin") != origin:
            return False
        if not is_engine_served_root(root) or not repo_root_is_checkout(root):
            return False
        from coordinator_core.ops.dispatch_emit import auto_resume_gate, pipeline_run, research_resume

        if auto_resume_gate.held(root, run_id, origin):
            return False
        if auto_resume_gate.barred(root, run_id, recovery_event.get("clearing_witness")):
            return False
        if critique_delivered(root, run_id):
            return SpoolRefusal("its critique was already delivered")
        from coordinator_core.ops.workflow_fire.issued_deadline import issued_run_binding

        if "issued_deadline" in recovery_event or issued_run_binding(root, run_id=run_id) is not None:
            return SpoolRefusal("the run has an issued deadline")
        if research_resume.later_rerun(root, origin, run_id):
            return False
        if any(
            args.get("research_rerun") and (header.get("recovery_event") or {}).get("research_origin") == origin
            for header, args in _owner_withdrawn(root)
        ):
            return SpoolRefusal("the owner withdrew an earlier re-run of it")
        tool_use_id = research_resume.identity(root, run_id, recovery_event)
        if tool_use_id is None:
            return False
        from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

        marker = pipeline_run.state_run_dir(root, run_id) / "halted.json"
        return _write_entry(
            root, tool_use_id,
            args={"research_rerun": True, RESUME_RUN_ID_ARG: run_id, "repo": str(root)},
            extra=_entry_header(marker.relative_to(root).as_posix(), recovery_event),
            reason=reason,
        )
    except Exception:  # noqa: BLE001 -- the halt marker still carries the re-run call
        _log.warning("research re-run not spooled for %s", run_id, exc_info=True)
        return False


def recovery_identity(
    root: Path, run_id: str, sizing_rel: str, event: dict, *, consumed: bool = False,
) -> Optional[str]:
    """Verify a recovery receipt and return its caller-independent key.

    `consumed`: the caller proved that this recovery's own mint is what moved `run_id`'s marker off `halted`. A witness
    bound to that halt was verified when the entry was written, so it stands without the `halted` marker."""
    from coordinator_core.ops.dispatch_emit import blocker_check, halt_pauses, halted_run, stage_wait, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not isinstance(event, dict) or event.get("repo") != str(root):
        return None
    delivery, witness = event.get("delivery_id"), event.get("clearing_witness")
    if not isinstance(delivery, str) or not delivery or not isinstance(witness, dict):
        return None
    sizing_path = (root / sizing_rel).resolve()
    if not sizing_path.is_relative_to(root):
        return None
    sizing = unlanded_ask._sizing_info(root, sizing_rel)
    if sizing is None or sizing["delivery"] != delivery:
        return None
    kind, ref = witness.get("kind"), witness.get("ref")
    if not isinstance(ref, str) or not isinstance(kind, str):
        return None
    identity = [os.path.normcase(str(root)), delivery]
    wait = stage_wait.read(root, run_id)
    if kind == "stage_wait_cleared":
        if wait is None or ref != run_id:
            return None
        blockers = stage_wait.recovery_blockers(wait)
        verified = stage_wait.recovery_witness(root, run_id, blockers)
        if verified != witness:
            return None
        if len(blockers) == 1 and blockers[0]["kind"] == "run_landed":
            return json.dumps([*identity, "predecessor", blockers[0]["ref"]])
        return json.dumps([*identity, kind, ref, witness["blockers"]], sort_keys=True)
    if wait is not None and kind in ("run_ended", "host_gone"):
        return None
    if kind == "run_landed" and safe_id(ref):
        if wait is not None and stage_wait.recovery_blockers(wait) != [{"kind": kind, "ref": ref}]:
            return None
        verdict = blocker_check.evaluate(root, {"kind": kind, "ref": ref})
        sha = verdict.payload.get("sha")
        if verdict.cleared and isinstance(sha, str) and sha and sha == witness.get("sha"):
            return json.dumps([*identity, "predecessor", ref])
        return None
    if kind == "quota_clear":
        quota = halt_pauses.quota_wait(root, run_id, ref)
        verified = quota.witness if quota and quota.witness == witness else None
    else:
        marker = halted_run.read_strict(record_dir(root, run_id)) or {}
        halt_bound = ref == run_id and kind not in ("external_gate_cleared", "oracle_closed")
        verified = witness if consumed and halt_bound else _verified_halt_witness(root, run_id, sizing, marker, witness)
    if not verified:
        return None
    if kind == "run_ended":
        return json.dumps([*identity, "predecessor", ref])
    return json.dumps([*identity, verified], sort_keys=True)


def _verified_halt_witness(root: Path, run_id: str, sizing: dict, marker: dict, witness: dict) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import halt_pauses, unlanded_ask
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED, SAME_REASON_REHALT
    from coordinator_core.ops.dispatch_emit.halted_run_landed import MET_BY_ORACLE_FIELD, PENDING_ORACLE_FIELD

    kind, ref = witness["kind"], witness["ref"]
    if kind == "external_gate_cleared":
        plan = (root / ref).resolve()
        gates = witness.get("gates")
        if (
            sizing["plan"] == ref and witness.get("run_id") == run_id and plan.is_relative_to(root)
            and plan.is_file() and isinstance(gates, list) and gates
            and all(isinstance(gate, str) for gate in gates)
            and not unlanded_ask._gate_entries(root, ref)
            and set(gates).issubset(unlanded_ask._gate_entries(root, ref, cleared=True))
        ):
            return witness
        return None
    if ref != run_id:
        return None
    if kind == "oracle_closed":
        rows = witness.get("rows")
        if isinstance(rows, list) and rows and all(isinstance(row, str) and safe_id(row) for row in rows):
            pending = marker.get(PENDING_ORACLE_FIELD, {})
            required = set(pending) or set(rows)
            if set(rows) <= required and all(
                row in marker.get(MET_BY_ORACLE_FIELD, {}) or _closure_path(root, run_id, row).is_file()
                for row in required
            ):
                return {"kind": kind, "ref": run_id, "rows": sorted(required)}
        return None
    halt_kind = marker.get("halted")
    if (
        kind == "run_ended" and marker.get("status") == "halted"
        and halt_kind not in CAUSE_CLEARED
        and halt_kind not in ("usage_limit", "review_blocked", SAME_REASON_REHALT)
    ):
        return witness
    actual = halt_pauses.halt_clearance(root, run_id, marker.get("halted"))
    return actual if actual == witness else None


class SpoolRefusal:
    """A falsy `_spool_entry` result naming why nothing was written, so a caller can tell it from a plain False."""

    __slots__ = ("reason",)

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"SpoolRefusal({self.reason!r})"


REPO_ROOT_MISSING = SpoolRefusal("repo-root-missing")


def _spool_entry(
    root: Path, run_id: str, sizing_rel: str, *, reason: str, recovery_event: dict,
    accept_existing: bool = False,
) -> "bool | SpoolRefusal":
    """Write the refire entry; True when it is new, False when nothing new was written, `REPO_ROOT_MISSING` when
    the root is not a git checkout (nothing is written and no directory is created)."""
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    if not repo_root_is_checkout(root):
        _log.debug("pending-oracle spool refused for %s: %s", root, REPO_ROOT_MISSING.reason)
        return REPO_ROOT_MISSING
    repo = str(root)
    tool_use_id = recovery_identity(root, run_id, sizing_rel, recovery_event)
    if tool_use_id is None:
        return False
    extra = _entry_header(sizing_rel, recovery_event)
    args = {"sizing": sizing_rel, RESUME_RUN_ID_ARG: run_id, "repo": repo}
    scope = sizing_scope(root, sizing_rel)
    if scope:
        args["review_only"] = True
        extra["scope"] = scope
    return _write_entry(root, tool_use_id, args=args, extra=extra, reason=reason, accept_existing=accept_existing)


def _entry_header(blocker_ref: str, recovery_event: dict) -> dict:
    return {
        "queued": True,
        "held_at": time.time(),
        "typed_blockers": [{"kind": "file_state", "ref": blocker_ref, "expect": "exists"}],
        "recovery_event": recovery_event,
    }


def _write_entry(
    root: Path, tool_use_id: str, *, args: dict, extra: dict, reason: str, accept_existing: bool = False,
) -> bool:
    """Spool one recovery entry; True when new, ``accept_existing`` when it is already there in any state."""
    from coordinator_core.ask_spool import record as spool

    repo = str(root)
    session = "pending-oracle"
    payload = {
        "tool_name": "Workflow",
        "tool_input": {
            "name": "coordinator:engine-ask",
            "args": args,
        },
        "session_id": session,
        "tool_use_id": tool_use_id,
    }
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    from coordinator_core.locked_write import held_lock

    sid = spool.spool_id_for(session, tool_use_id, encoded)
    with held_lock(Path(spool.entry_path(repo, sid)), timeout=0.05):
        for suffix in (spool.PENDING_SUFFIX, spool.CLAIMED_SUFFIX, spool.MINTED_SUFFIX, spool.WITHDRAWN_SUFFIX):
            if Path(spool.entry_path(repo, sid, suffix)).exists():
                return accept_existing
        return spool.spool_ask(
            repo, encoded, session_id=session, tool_use_id=tool_use_id,
            reason=reason or "verified dispatch recovery", header_extra=extra,
        )[1]


def open_flags(root: Path) -> list:
    """The unresolved PM flag records under the main worktree, oldest name first; a corrupt file is skipped.

    The reader the EM session notice path calls so a pending row reaches the PM durably."""
    flags_dir = main_worktree_root(Path(root)) / PM_FLAGS_DIR
    out: list = []
    try:
        names = sorted(p for p in flags_dir.glob("*.json") if not p.name.endswith(_CLOSED_SUFFIX))
    except OSError:
        return out
    for path in names:
        if path.with_name(path.name[: -len(".json")] + _CLOSED_SUFFIX).exists():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("kind") == "pending_oracle":
            out.append(record)
    return out


def notice_text(root: Path) -> Optional[str]:
    """One line per open flag for the EM session notice, None when nothing is pending."""
    flags = open_flags(root)
    if not flags:
        return None
    lines = [
        f"pending oracle: run {f.get('run_id')} row {f.get('row')} owned by {f.get('owner')}; "
        f"refire resume_run_id {f.get('run_id')} once its closing check passes"
        for f in flags
    ]
    return "\n".join(lines)


def refire_closed(root: Path) -> list:
    """One periodic tick: run each open flag's closing check once; spool the run's refire for each that passes.

    Returns the `(run_id, row)` pairs refired. A passed row is marked closed beside its flag, so the next
    tick spawns nothing for it. Enqueue only (`spool_refire`); never raises."""
    from coordinator_core.ask_spool.drain import recovery_obstruction
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_run_landed, unlanded_ask

    root = Path(main_worktree_root(root)).resolve()
    refired: list = []
    for flag in open_flags(root):
        run_id, row = flag.get("run_id"), flag.get("row")
        if not (isinstance(run_id, str) and isinstance(row, str) and safe_id(run_id) and safe_id(row)):
            continue
        try:
            marker = halted_run._read(ask_contract.record_dir(root, run_id)) or {}
            sizing = halted_run_landed._resume_sizing(root, run_id, marker)
            info = unlanded_ask._sizing_info(root, sizing) if sizing else None
            if not info or not info["delivery"] or not is_engine_served_root(root):
                continue
            clearance = _closure_path(root, run_id, row)
            if not clearance.is_file():
                if not closing_check_passes(root, flag.get("closing_check") or {}):
                    continue
                atomic_write_bytes(clearance, b"cleared\n")
            event = {
                "repo": str(root), "delivery_id": info["delivery"],
                "clearing_witness": {"kind": "oracle_closed", "ref": run_id, "rows": [row]},
            }
            obstruction = recovery_obstruction(root, run_id, sizing)
            # invariant: only "terminal" consumes the flag; a held run (`drain.HELD_KIND`) keeps its closure and
            # flag open, writes no .closed and spools nothing, so the first tick after a clear hands off once.
            if obstruction and obstruction[0] != "terminal":
                continue
            if not obstruction:
                spooled = _spool_entry(
                    root, run_id, sizing, reason="pending-oracle: checks passed", recovery_event=event,
                    accept_existing=True,
                )
                if not spooled:
                    if isinstance(spooled, SpoolRefusal):
                        _log.info("pending-oracle refire for %s parked: %s", run_id, spooled.reason)
                    continue
            atomic_write_bytes(flag_path(root, run_id, row).with_suffix(_CLOSED_SUFFIX), b"closed\n")
        except Exception:  # noqa: BLE001 -- an unreadable run keeps its flag open for the next tick
            continue
        refired.append((run_id, row))
    return refired


def on_idle_tick(repos: Iterable[object], now: Optional[float] = None) -> bool:
    """Run `refire_closed` over each served repo at most once per `TICK_INTERVAL_S`; True when any refire was
    spooled. A repo with no open flag costs one directory listing. Never raises."""
    moment = time.time() if now is None else now
    any_refired = False
    for repo in repos:
        root = Path(str(repo))
        key = str(root)
        if moment - _last_tick.get(key, float("-inf")) < TICK_INTERVAL_S:
            continue
        _last_tick[key] = moment
        try:
            if refire_closed(root):
                any_refired = True
        except Exception:  # noqa: BLE001 -- no pending-oracle failure may escape the idle tick
            pass
        try:
            if _resume_stage_waits(root, moment):
                any_refired = True
        except Exception:  # noqa: BLE001 -- no stage-wait failure may escape the idle tick
            pass
    return any_refired


def _resume_stage_waits(root: Path, now: float) -> bool:
    """`stage_wait.resume_halted_holders` for `root`, then resume each waiter it started; True when it acted."""
    from coordinator_core.git.call_io_scope import call_io_scope
    from coordinator_core.ops.dispatch_emit import run_token, stage_wait

    # invariant: the holder walk's registry, liveness and footprint memos hold only inside a scope; without one
    # each waiter re-reads the session registry per live run (35s CPU per pass over 181 waits, 2026-12-15).
    with call_io_scope():
        actions = stage_wait.resume_halted_holders(root, now)
    for action in actions:
        woken = action.get("woken")
        if woken is not None:
            run_token._resume_stage_waiter(root, woken)
    return bool(actions)


def closing_check_passes(root: Path, check: Mapping[str, Any], timeout: Optional[float] = None) -> bool:
    """Run the check's argv once, no shell, from `root`; True only on exit 0 with `expect` in stdout.

    *timeout* (seconds, capped at `CLOSING_CHECK_TIMEOUT_S`) lets a caller share one deadline across rows;
    a spent deadline spawns nothing. A timeout, a spawn error or non-matching output is False: the row
    stays pending, never a pass."""
    if _check_problem("check", check):
        return False
    limit = CLOSING_CHECK_TIMEOUT_S if timeout is None else min(timeout, CLOSING_CHECK_TIMEOUT_S)
    if limit <= 0:
        return False
    try:
        done = subprocess.run(
            list(check["command"]),
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=limit,
            shell=False,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return done.returncode == 0 and check["expect"] in (done.stdout or "")
