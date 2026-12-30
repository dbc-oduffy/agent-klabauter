"""Seed a drill repo with a live holder run and a waiter parked behind it over `a.py`.

CLI: `--repo DIR` seeds, `--repo DIR --end-holder` ends the holder, `--repo DIR --clean` removes the repo and its
record home. The holder reads live only inside its heartbeat window, so query it soon after seeding.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from coordinator_core.ops.dispatch_emit import (  # noqa: E402
    ask_contract, live_run_writes, run_token, run_write_prints, stage_wait,
)

HOLDER = "warp-drill-holder-20261222T000000-bbbbbb"
WAITER = "warp-drill-waiter-20261222T000000-aaaaaa"
SIZING = "state/sizings/drill-waiter.yaml"
MARKER = ".parked-overlap-drill"


def seed(root: Path, *, observed: bool = True, holder_age_s: float = 0.0) -> None:
    """Mint the holder and the waiter in the git repo `root` and park the waiter behind the holder.

    `observed` rewrites the wait record to the woken-but-unfired shape (no typed blocker, the holder only in
    `recovery_blockers`). A positive `holder_age_s` backdates the holder's stamp and leg artifact by that much
    and its token mint by 21 minutes."""
    root = Path(root)
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("id: drill-waiter\n", encoding="utf-8")
    for rid, sizing in ((HOLDER, "state/sizings/drill-holder.yaml"), (WAITER, SIZING)):
        run_token.mint(root, rid, "waiter.mjs" if rid == WAITER else "x.mjs", marker=True, session_id=f"s-{rid[-6:]}", sizing_rel=sizing)

    # A minted run is re-sendable only once its script is on disk.
    (root / "waiter.mjs").write_text("// composed\n", encoding="utf-8")
    ask_contract.write_run_stage(root, WAITER, "minted")

    ask_contract.write_run_stage(root, HOLDER, "staged")
    holder_dir = ask_contract.record_dir(root, HOLDER)
    manifest = {"rows": [{"writes": ["a.py"]}]}
    (holder_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    agent_runs = holder_dir / run_write_prints.AGENT_RUNS_FILE
    agent_runs.write_text("{}\n", encoding="utf-8")
    live_run_writes.index_stage(root, HOLDER, manifest)
    if holder_age_s:
        _age_holder(root, holder_dir, agent_runs, holder_age_s)

    stage_wait.park(root, WAITER, [HOLDER], ["a.py"], sizing_rel=SIZING)
    if observed:
        path = stage_wait._path(root, WAITER)
        record = stage_wait.read(root, WAITER)
        record.update(
            started=True, started_at=time.time(), blockers=[], typed_blockers=[],
            recovery_blockers=[{"kind": "run_end", "ref": HOLDER}],
        )
        stage_wait._write(path, record)


def _age_holder(root: Path, holder_dir: Path, agent_runs: Path, age_s: float) -> None:
    token_path = run_token._record_path(root, HOLDER)
    token = json.loads(token_path.read_text(encoding="utf-8"))
    token["minted_at"] = time.time() - 21 * 60
    token_path.write_text(json.dumps(token), encoding="utf-8")
    stage_path = holder_dir / "run-stage.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    stage["last_activity_at"] = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    stage_path.write_text(json.dumps(stage), encoding="utf-8")
    old = time.time() - age_s
    os.utime(agent_runs, (old, old))


def end_holder(root: Path) -> None:
    """End the holder run as its landed commit would."""
    run_token.consume(Path(root), HOLDER)


def clean(root: Path) -> None:
    """Remove the drill repo and its record home; refuse a directory this script did not create."""
    root = Path(root)
    if not root.exists():
        return
    if not (root / MARKER).is_file():
        raise SystemExit(f"{root} is not a parked-overlap drill repo (no {MARKER}); not removing it")
    home = run_token._record_home(root)
    if home is not None:
        shutil.rmtree(home, ignore_errors=True)
    shutil.rmtree(root, onerror=_force_remove)


def _force_remove(func, path, _exc) -> None:
    os.chmod(path, 0o700)
    func(path)


def _create_repo(root: Path) -> None:
    if root.exists() and any(root.iterdir()):
        clean(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / MARKER).write_text("", encoding="utf-8")
    for sub in ("objects", "refs/heads"):
        (root / ".git" / sub).mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--end-holder", action="store_true")
    action.add_argument("--clean", action="store_true")
    args = parser.parse_args(argv)
    root = args.repo.resolve()
    if args.clean:
        clean(root)
    elif args.end_holder:
        end_holder(root)
    else:
        _create_repo(root)
        seed(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
