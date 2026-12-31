"""Print which runs that were made and never started the engine would start on this box now. Writes nothing, starts nothing.

    python -m coordinator_core.ops.dispatch_emit.auto_resume_preview [--repo PATH]... [--exclude TEXT]...

Without `--repo` it reads every registered or recorded repo; `--exclude` skips each whose path holds TEXT, unopened. The
answers come from the checks the sweep itself uses (`drain.why_not_started`). On a box that has not switched on yet, now
counts as the switch-on. A held run, one older than the switch-on and one without a script are named as left, with the
reason. Not covered: halted runs, and runs made on another box, whose stage record never leaves it. A run named START still
waits while the box has no memory free for it.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Iterator, Optional, Sequence


def rows(root: Path, now: float) -> Iterator[tuple]:
    """`(run id, hours since it was made, None or why it is not started)` for each unstarted run the sweep would look at."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, read_run_stage

    listed = drain._dir_listing(root / RECORD_DIR_ROOT) or []
    tokens = run_token.held_records(root)
    warp = [n for n, at in listed if n.startswith("warp-") and now - at <= drain.MINTED_SWEEP_LOOKBACK_SECONDS]
    for name, at in sorted(listed):
        if not (name.startswith(drain._NEVER_LAUNCHED_PREFIXES) and drain._SAFE_NAME.match(name)):
            continue
        if now - at > drain.MINTED_SWEEP_LOOKBACK_SECONDS and not (root / RECORD_DIR_ROOT / name / drain._NEVER_LAUNCHED_FILE).exists():
            continue
        stage = read_run_stage(root, name)
        if not stage or not drain._never_launched_candidate(root, name, stage):
            continue
        why = drain.why_not_started(root, name, now, lambda: tokens)
        if why is None and drain._superseding_run(root, name, stage, tokens, drain._superseders(root, warp)):
            why = "another run writes the same files"
        if why is None and not (root / RUN_DIR_ROOT / f"{name}.workflow.mjs").is_file():
            why = "it has no script; it is closed, or built anew first"
        yield name, (now - at) / 3600, why


def _repos() -> list:
    from coordinator_core.ops.dispatch_emit import stranded_wait
    from coordinator_core.warm import recovery_roots

    path = stranded_wait._roster_path()
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))["repos"] if path else []
    except (OSError, ValueError, KeyError, TypeError):
        recorded = []
    return sorted({str(root) for root in recovery_roots.registered_roots()} | {str(name) for name in recorded})


def main(argv: Optional[Sequence[str]] = None) -> int:
    from coordinator_core._settings_home import settings_home
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    parser = argparse.ArgumentParser(prog="auto_resume_preview", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", action="append", help="read this repo only; repeatable")
    parser.add_argument("--exclude", action="append", default=[], help="skip repos whose path holds this text; repeatable")
    args = parser.parse_args(argv)
    now = time.time()
    switched_on = settings_home().joinpath(*auto_resume_gate.SINCE_PARTS).exists()
    if not switched_on:
        auto_resume_gate.assumed_since = now
    print("switch-on:", "on record" if switched_on else "none on record, so now counts as it")
    starts = 0
    for repo in args.repo or _repos():
        if any(text.casefold() in repo.casefold() for text in args.exclude):
            print(f"{repo}: skipped")
            continue
        try:
            found = list(rows(Path(repo), now))
        except Exception as exc:  # noqa: BLE001 -- one unreadable repo leaves the others their answer
            print(f"{repo}: NOT READ: {type(exc).__name__}: {exc}")
            continue
        print(f"{repo}: {sum(why is None for _, _, why in found)} would start, {sum(why is not None for _, _, why in found)} left alone")
        for name, hours, why in found:
            starts += why is None
            print(f"  {'START' if why is None else 'left '} {name} | {hours:.1f} h" + (f" | {why}" if why else ""))
    print(f"total: {starts} would start")
    return 0


if __name__ == "__main__":
    sys.exit(main())
