"""Minted-run shells of one sizing: a read-only listing and a retire helper for the ask-spool drain.

A shell is an `ask-*` record dir at run-stage `minted` with no run dir, no live run token, no fired
`never-launched.json` and an mtime inside `MINTED_SWEEP_LOOKBACK_SECONDS`. `python -m
coordinator_core.ask_spool.minted_shells` prints shells as JSON lines and never retires.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional


def _sizing_of(root: Path, run_id: str) -> Optional[str]:
    """The normalized sizing a shell is bound to, or None when it does not resolve."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, run_token

        named = halted_run.bound_sizing_rel(root, run_id)
        if isinstance(named, str) and named:
            return run_token.normalize_sizing_rel(root, named) or None
    except Exception:  # noqa: BLE001 - an unreadable binding is an unbound shell
        pass
    return None


def shells(root: Path, sizing: Optional[str] = None, now: Optional[float] = None) -> list[dict]:
    """Minted never-started shells under `root` as `{run_id, sizing, age_s}`, oldest first; `sizing` filters to one sizing.

    Read-only; one listing of the record root (shared inside an open `wrd.one_listing_per_sweep`), a stage read only for in-window `ask-*` dirs, no spawn. A shell whose
    sizing does not resolve has `sizing: None` and is excluded when `sizing` is given. Never raises."""
    try:
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, read_run_stage

        root = Path(root)
        now = time.time() if now is None else now
        want = (run_token.normalize_sizing_rel(root, sizing) or sizing) if sizing else None
        window: list = []
        with wrd.one_listing_per_sweep():
            listed = wrd.listing(root / RECORD_DIR_ROOT)
        if listed is None:
            return []
        for e in listed:
            if not (e.is_dir and e.name.startswith("ask-") and drain._SAFE_NAME.match(e.name)):
                continue
            age = now - e.mtime
            if age <= drain.MINTED_SWEEP_LOOKBACK_SECONDS:
                window.append((e.name, str(root / RECORD_DIR_ROOT / e.name), age))
        live: Optional[set] = None
        out: list[dict] = []
        for run_id, path, age in sorted(window, key=lambda t: -t[2]):
            try:
                stage = read_run_stage(root, run_id)
                if not stage or stage.get("stage") != "minted":
                    continue
                if os.path.isdir(root / RUN_DIR_ROOT / run_id):
                    continue
                if drain._read_json_file(Path(path) / drain._NEVER_LAUNCHED_FILE).get("fired"):
                    continue
                if live is None:
                    try:
                        live = {r.get("run_id") for r in run_token.held_records(root, strict=True)}
                    except Exception:  # noqa: BLE001 - an unreadable store cannot prove a shell is inactive
                        return []
                if run_id in live:
                    continue
                bound = _sizing_of(root, run_id)
                if want is not None and bound != want:
                    continue
                out.append({"run_id": run_id, "sizing": bound, "age_s": int(age)})
            except Exception:  # noqa: BLE001 - one unreadable record never hides the rest
                continue
        return out
    except Exception:  # noqa: BLE001
        return []


def _owned_by(stage: dict, session_id: str) -> bool:
    return session_id in (stage.get("session_id"), stage.get("submitter_session_id"))


def startable(root: Path, session_id: str, now: Optional[float] = None) -> list[dict]:
    """The minted never-started runs of `session_id` as `{run_id, sizing, age_s}`, oldest first.

    A `shells` run whose run-stage `session_id` or `submitter_session_id` is `session_id`; a run with a run dir is
    past the spool shell and is never listed. Costs one `shells` scan, so an idle-tick or CLI call, never a
    per-tool-call one. Never raises."""
    try:
        if not isinstance(session_id, str) or not session_id:
            return []
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        root = Path(root)
        out: list[dict] = []
        for shell in shells(root, now=now):
            try:
                if _owned_by(read_run_stage(root, shell["run_id"]) or {}, session_id):
                    out.append(shell)
            except Exception:  # noqa: BLE001 - one unreadable record never hides the rest
                continue
        return out
    except Exception:  # noqa: BLE001
        return []


def startable_ids(root: Path, session_id: str, run_ids, now: Optional[float] = None) -> list[dict]:
    """`startable` restricted to the named `run_ids`: one run-stage read each, no scandir of the record root.

    Applies the `shells` predicate (stage `minted`, no run dir, no fired never-launched marker, no live run token,
    inside the sweep lookback) plus session ownership. Same row shape and never-raises contract as `startable`."""
    try:
        if not isinstance(session_id, str) or not session_id:
            return []
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, read_run_stage

        root = Path(root)
        now = time.time() if now is None else now
        live: Optional[set] = None
        out: list[dict] = []
        for run_id in dict.fromkeys(r for r in (run_ids or ()) if isinstance(r, str)):
            try:
                if not (run_id.startswith("ask-") and drain._SAFE_NAME.match(run_id)):
                    continue
                rec = root / RECORD_DIR_ROOT / run_id
                age = now - rec.stat().st_mtime
                if age > drain.MINTED_SWEEP_LOOKBACK_SECONDS:
                    continue
                stage = read_run_stage(root, run_id)
                if not stage or stage.get("stage") != "minted" or not _owned_by(stage, session_id):
                    continue
                if os.path.isdir(root / RUN_DIR_ROOT / run_id):
                    continue
                if drain._read_json_file(rec / drain._NEVER_LAUNCHED_FILE).get("fired"):
                    continue
                if live is None:
                    try:
                        live = {r.get("run_id") for r in run_token.held_records(root, strict=True)}
                    except Exception:  # noqa: BLE001 - an unreadable store cannot prove a shell is inactive
                        return []
                if run_id in live:
                    continue
                out.append({"run_id": run_id, "sizing": _sizing_of(root, run_id), "age_s": int(age)})
            except Exception:  # noqa: BLE001 - one unreadable record never hides the rest
                continue
        out.sort(key=lambda s: -s["age_s"])
        return out
    except Exception:  # noqa: BLE001
        return []


def retire(root: Path, sizing: str, keep: Optional[str], now: float) -> list[str]:
    """Close every shell of `sizing` except `keep` as `minted_never_launched`; the run ids closed. Never raises.

    With `keep=None`, retire every matching shell because the recovery entry was withdrawn."""
    closed: list[str] = []
    try:
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops.dispatch_emit import run_token

        root = Path(root)
        want = run_token.normalize_sizing_rel(root, sizing) or sizing
        for shell in shells(root, sizing=sizing, now=now):
            run_id = shell["run_id"]
            if run_id == keep or shell.get("sizing") != want:
                continue
            try:
                if drain._close_never_launched(
                    root,
                    run_id,
                    f"{drain.MINTED_NEVER_LAUNCHED}: "
                    + ("recovery entry withdrawn" if keep is None else f"superseded by recovery run {keep}"),
                    bound_sizing=False,
                ):
                    closed.append(run_id)
            except Exception:  # noqa: BLE001 - one failed close never blocks the rest
                continue
    except Exception:  # noqa: BLE001
        pass
    return closed


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="List minted never-started run shells (read-only; never retires).")
    parser.add_argument("--repo", default=os.getcwd(), help="repo root (default: cwd)")
    parser.add_argument("--sizing", default=None, help="restrict to one sizing")
    parser.add_argument("--startable-for", default=None, metavar="SID", help="only the shells of this session id")
    args = parser.parse_args(argv)
    if args.startable_for:
        rows = startable(Path(args.repo), args.startable_for)
        if args.sizing:
            rows = [r for r in rows if r.get("sizing") == args.sizing]
    else:
        rows = shells(Path(args.repo), sizing=args.sizing)
    for shell in rows:
        print(json.dumps(shell))
    return 0


if __name__ == "__main__":
    sys.exit(main())
