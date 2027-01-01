"""Record a run's own token and USD figures into ``state/warp/<run_id>/usage.json``.

``record`` is the one writer: the close job calls it, a halt launches this file with ``--halt``, and
``python3 coordinator_core/usage/run_record.py <run_id> --root DIR`` recomputes by hand.
``as_of`` belongs to the landing (``sibling_hold`` reads ``terminal-commit``): an existing value is
never replaced, and only a halt writes one (``halt``) when there is none.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

if __package__ in (None, ""):  # launched by path: the engine root is not on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.session.claimed_write import replace_text
from coordinator_core.usage import agent_usage, host_usage, run_locate, usage_record

HALT_WAIT_S = 90
_POLL_S = 2
_MAX_UTC_OFFSET = timedelta(hours=14)
_SCAN_EXTRAS = ("grep_calls", "rag_calls", "rag_uptake")
_RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_BAD_RUN_ID = "usage not recorded: bad run id"


def record(
    root: Path,
    run_id: str,
    *,
    figures_as_of: str,
    session_ids: Iterable[str] = (),
    wait_s: float = 0,
) -> dict[str, Any]:
    """Write the run's figures into its ``usage.json``; ``{written, reason, scan}``. Never raises.

    ``figures_as_of`` is ``close``, ``halt`` or ``manual`` (``manual`` keeps the file's existing value).
    ``close`` leaves a defect-free close record alone; ``halt`` leaves any close record alone. Sessions
    are ``session_ids`` plus those in the run's ``run-stage.json``. ``wait_s`` bounds the wait for the
    run's own agents to settle.

    ``written``: this call replaced the file. ``scan``: the figures it wrote, else None. ``reason``:
    why there are no new figures, or what the written ones lack ("usage empty: ..."); "" when they are
    complete or the record was left alone."""
    run_id = run_close.bare_run_id(run_id)
    if not _RUN_ID.fullmatch(run_id):
        return _result(False, _BAD_RUN_ID)
    target = Path(root) / RECORD_DIR_ROOT / run_id / "usage.json"
    try:
        if not target.parent.is_dir():
            return _result(False, "usage not recorded: run record dir absent")
        if _left_alone(_read_body(target), figures_as_of):
            return _result(False, "")
        sessions = run_locate.run_sessions(target.parent, session_ids)
        if wait_s > 0:
            _wait_for_settle(sessions, run_id, wait_s)
        figures, reason = _figures(sessions, run_id, figures_as_of)
        # Re-read: the landing may have stamped as_of while this call waited or scanned.
        body = _read_body(target)
        if _left_alone(body, figures_as_of):
            return _result(False, "")
        if figures is None:
            body["usage_reason"] = reason
        else:
            body.update(figures)
            kept = body.get("figures_as_of") if figures_as_of == "manual" else None
            body["figures_as_of"] = kept or figures_as_of
            body.pop("usage_reason", None)
            missing = usage_record.defects(body)
            if missing:
                reason = body["usage_reason"] = "usage empty: " + "; ".join(missing)
        _enrich_identity(root, target, run_id, body)
        _write_body(target, body, figures_as_of)
        return _result(True, reason, figures)
    except Exception as exc:  # noqa: BLE001 - telemetry never fails a close or a halt
        return _record_failure(root, target, run_id, figures_as_of, exc)


def _result(written: bool, reason: str, scan: Optional[dict] = None) -> dict[str, Any]:
    return {"written": written, "reason": reason, "scan": scan}


def _read_body(target: Path) -> dict:
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        body = None
    return body if isinstance(body, dict) else {"unsettled": []}


def _write_body(target: Path, body: dict, figures_as_of: str) -> None:
    if figures_as_of == "halt" and not body.get("as_of"):
        body["as_of"] = "halt"
    replace_text(target, json.dumps(body, indent=2, sort_keys=True) + "\n")


def _left_alone(body: dict, figures_as_of: str) -> bool:
    if body.get("figures_as_of") != "close":
        return False
    return figures_as_of == "halt" or (figures_as_of == "close" and not usage_record.defects(body))


def _enrich_identity(root: Path, target: Path, run_id: str, body: dict) -> None:
    """Identity is independent of figures and is published in the same atomic replacement."""
    try:
        identity = run_locate.run_identity(Path(root), target.parent, run_id)
    except Exception:  # noqa: BLE001 - identity never prevents recording usage
        identity = run_locate.unknown_identity()
    body.update(identity)


def _record_failure(root: Path, target: Path, run_id: str, figures_as_of: str,
                    exc: BaseException) -> dict[str, Any]:
    """Best effort: stamp ``usage_reason`` onto ``usage.json``; never raises."""
    note = f"usage scan failed: {type(exc).__name__}"
    try:
        if not target.parent.is_dir():
            return _result(False, note + " (run record dir absent)")
        body = _read_body(target)
        if figures_as_of == "halt" and body.get("figures_as_of") == "close":
            return _result(False, "")
        body["usage_reason"] = run_close.scrub_detail(f"usage scan failed: {exc!r}")
        _enrich_identity(root, target, run_id, body)
        _write_body(target, body, figures_as_of)
        return _result(True, body["usage_reason"])
    except Exception:  # noqa: BLE001 - the reason write is best effort too
        return _result(False, note + " (reason not written)")


def _wait_for_settle(sessions: list[str], run_id: str, wait_s: float) -> None:
    """Poll until none of the run's own agents is started and unreturned, or ``wait_s`` passes.

    A journal is re-read only when its stat changed."""
    deadline = time.monotonic() + wait_s
    seen: dict[Path, tuple] = {}
    while True:
        waiting = False
        for wf in run_locate.run_dirs(sessions, run_id):
            journal = wf / "journal.jsonl"
            try:
                stat = journal.stat()
            except OSError:
                continue
            key = (stat.st_mtime_ns, stat.st_size)
            if wf not in seen or seen[wf][0] != key:
                live = run_locate._unsettled_agent_ids(journal)
                own_live = bool(live) and any(a in live for a, _ in agent_usage.own_agents(str(wf), run_id)[0])
                seen[wf] = (key, own_live)
            waiting = waiting or seen[wf][1]
        if not waiting or time.monotonic() >= deadline:
            return
        time.sleep(_POLL_S)


def _figures(sessions: list[str], run_id: str, figures_as_of: str) -> tuple[Optional[dict], str]:
    """``(merged scan, "")``, or ``(None, reason)`` when no agent of the run was found."""
    dirs = run_locate.run_dirs(sessions, run_id)
    scan = agent_usage.scan_own(dirs, run_id) if dirs else None
    exclude = ("claude",) if scan and scan["agents"] else ()
    window = _usage_window(run_id)
    ledgers = [host_usage.ledger_scan(sid, run_id, window, exclude_providers=exclude) for sid in sessions]
    merged = _merge_scans(scan, *ledgers)
    if merged and merged["agents"]:
        return merged, ""
    if not sessions:
        return None, ("close record carries no session_id" if figures_as_of == "close"
                      else "no session recorded for the run")
    if not dirs and not merged:
        if all(run_locate.session_dir_for(sid) is None for sid in sessions):
            return None, "session dir not found or ambiguous"
        return None, "wf dir not located for the run"
    reason = "no agent usage found for the run"
    unattributed = merged["unattributed_agents"] if merged else 0
    return None, f"{reason} ({unattributed} unattributed)" if unattributed else reason


def _usage_window(run_id: str) -> Optional[tuple]:
    """``(start, now)`` bounding the host ledger; None when the run id carries no stamp.

    A run id stamp may be local time and ledger records are UTC, so start is the stamp less the
    largest UTC offset."""
    stamp = run_locate.run_stamp(run_id)
    return None if stamp is None else (stamp - _MAX_UTC_OFFSET, datetime.now(timezone.utc))


def _merge_scans(*scans: Optional[dict]) -> Optional[dict]:
    """One ``scan_own``-shaped record over the Claude scan and the host ledger scans, one row per agent id."""
    parts = [part for part in scans if part]
    if not parts:
        return None
    agents: dict[str, dict] = {}
    for part in parts:
        for agent in part["agents"]:
            agents.setdefault(agent["agent_id"], agent)
    rows = list(agents.values())
    rolled = agent_usage.roll_up(rows)
    for part in parts:
        total = part.get("run_total") or {}
        rolled["run_total"].update({k: total[k] for k in _SCAN_EXTRAS if k in total})
    unkeyed = {i for part in parts for i in part.get("unattributed_ids", ())} - agents.keys()
    counted = sum(part.get("unattributed_agents", 0) for part in parts if "unattributed_ids" not in part)
    return {
        "agents": rows,
        **rolled,
        "unattributed_agents": counted + len(unkeyed),
        "unsettled": sorted({a for part in parts for a in part.get("unsettled", ())}),
    }


def main(argv: Optional[list[str]] = None) -> int:
    """``run_record.py <run_id> --root DIR [--halt]``; 0 when figures are on disk, else 1 with the reason."""
    parser = argparse.ArgumentParser(description="record a run's token and USD figures")
    parser.add_argument("run_id")
    parser.add_argument("--root", required=True)
    parser.add_argument("--halt", action="store_true")
    args = parser.parse_args(argv)
    run_id = run_close.bare_run_id(args.run_id)
    if not _RUN_ID.fullmatch(run_id):
        print(_BAD_RUN_ID, file=sys.stderr)
        return 1
    result = record(
        Path(args.root), run_id,
        figures_as_of="halt" if args.halt else "manual",
        wait_s=HALT_WAIT_S if args.halt else 0,
    )
    body = _read_body(Path(args.root) / RECORD_DIR_ROOT / run_id / "usage.json")
    total = body.get("run_total")
    if not total:
        print(result["reason"] or body.get("usage_reason") or "no figures recorded", file=sys.stderr)
        return 1
    if result["reason"]:  # the total on disk may predate this call
        print(result["reason"], file=sys.stderr)
    if not args.halt:
        print(json.dumps(total, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
