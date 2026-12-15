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

    Read-only; one scandir of the record root, a stage read only for in-window `ask-*` dirs, no spawn. A shell whose
    sizing does not resolve has `sizing: None` and is excluded when `sizing` is given. Never raises."""
    try:
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, read_run_stage

        root = Path(root)
        now = time.time() if now is None else now
        want = (run_token.normalize_sizing_rel(root, sizing) or sizing) if sizing else None
        window: list = []
        try:
            with os.scandir(root / RECORD_DIR_ROOT) as it:
                for e in it:
                    try:
                        if not (e.name.startswith("ask-") and drain._SAFE_NAME.match(e.name) and e.is_dir()):
                            continue
                        age = now - e.stat().st_mtime
                        if age <= drain.MINTED_SWEEP_LOOKBACK_SECONDS:
                            window.append((e.name, e.path, age))
                    except OSError:
                        continue
        except OSError:
            return []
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
    args = parser.parse_args(argv)
    for shell in shells(Path(args.repo), sizing=args.sizing):
        print(json.dumps(shell))
    return 0


if __name__ == "__main__":
    sys.exit(main())
