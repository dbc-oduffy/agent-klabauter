"""Replay a minted child whose resumed_from parent is superseded through `drain.run` at default arguments.

Seeds a tmp repo with a minted ask child (workflow script present, quiet past the never-launched bound) whose `run.json`
`resumed_from` names a parent with `halted.json` status superseded, counts fires through the sweep's default fire hook, and
prints `refired=<n> minted=<n>`. Exit 0 when neither is non-zero."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

PARENT = "ask-20261218T144400-aaaaaa"
CHILD = "ask-20261218T144700-bbbbbb"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def replay(root: Path) -> dict:
    """Replay in `root` (a tmp repo; the caller isolates COORDINATOR_SETTINGS_HOME). Returns `{refired, minted, closed}`."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at

    _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
    parent_dir = root / RECORD_DIR_ROOT / PARENT
    _write(parent_dir / "halted.json", json.dumps({"status": "superseded", "run_id": PARENT}))
    child_dir = root / RECORD_DIR_ROOT / CHILD
    child_dir.mkdir(parents=True)
    write_run_stage_at(child_dir, "minted", session_id="owner")
    _write(child_dir / "run.json", json.dumps({"resumed_from": PARENT}))
    _write(root / RUN_DIR_ROOT / f"{CHILD}.workflow.mjs", "// script")
    quiet = time.time() - drain.NEVER_LAUNCHED_SECONDS - 100
    os.utime(child_dir, (quiet, quiet))

    fires: list = []
    saved = drain._default_fire
    drain._default_fire = lambda r, run_id: fires.append(run_id) or {"fire_id": "f", "state": "running"}
    try:
        counts = drain.run(str(root))
    finally:
        drain._default_fire = saved
    return {"refired": len(fires), "minted": counts["minted"], "closed": child_dir.joinpath("halted.json").is_file()}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="superseded-parent-replay-") as tmp:
        os.environ["COORDINATOR_SETTINGS_HOME"] = str(Path(tmp) / "settings-home")
        result = replay(Path(tmp) / "repo")
    print(f"refired={result['refired']} minted={result['minted']} closed={result['closed']}")
    return 0 if result["refired"] == 0 and result["minted"] == 0 else 1


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
