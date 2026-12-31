"""Does a land whose rows are all DONE and whose own gate runs slow still commit, or name the gate?

One default-param `dispatch.land_run` (product mode, `incomplete_chunks` empty), resolved through the op
registry (`reentrant_dispatch`) over a throwaway repo holding one run whose single chunk is DONE. One
row per stalled gate; the stall is an in-process monkeypatch on this side only, never in prod code:
`land_run.script_read` stalls the `land_deadline.check` that opens that leg `--stall-secs`;
`land_run._integrity.landing_test_gate` stalls the `landing_integrity.landing_test_gate` primitive the
same time; `--load-secs` is the wall time a loaded box spends before script_read starts (the e7dcea box
spent 8.90s in script_read and more than the rest of the 10s budget around it). `dispatch_abandon.DEADLINE` is bound to `--window-secs` (default the production caller's
window, `coordinator_core.ipc.DISPATCH_TIMEOUT_SECS`). One JSON row per gate:
`{stalled_gate, window_secs, committed, refused, budget_defect, error}`.

    python coordinator_core/benchmarks/land_gate_stall_probe.py [--json] [--stall-secs S] [--window-secs W]

Exit 0 once both rows were measured. The fixture lives in the throwaway folder with its settings home
pinned inside it, and is removed on exit.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402

SCRIPT_READ_LEG = "land_run.script_read"
TEST_GATE_LEG = "land_run._integrity.landing_test_gate"
GATES = (SCRIPT_READ_LEG, TEST_GATE_LEG)
DEFAULT_STALL_SECS = 9.0
DEFAULT_LOAD_SECS = 3.0  # puts script_read's end inside the carve window [LAND_BUDGET+RESERVE-carve, LAND_BUDGET+RESERVE) the integrity leg is refused in
SELF = "5e1f0000-0000-4000-8000-0000000000c2"
REVIEW_SIDECAR_REL = "coordinator_core/ops/dispatch_emit/tests/fixtures/review_sidecar.md"


@dataclass
class GateRow:
    """One stalled gate's outcome. `budget_defect` is the reply's key (None when absent); `refused` is the
    reply's `refused` code (None when it committed); `error` is the first 300 chars of the reply error."""

    stalled_gate: str
    window_secs: float
    committed: bool = False
    refused: Optional[str] = None
    budget_defect: Optional[dict] = None
    error: str = ""


def _git(root: Path, *args: str) -> None:
    from coordinator_core.git.run import run_git

    done = run_git(list(args), cwd=str(root))
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stderr)


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def build_fixture(workdir: Path) -> tuple:
    """A git repo `workdir/repo` with one run script whose one chunk (`product/done.py`, report `DONE: C1`)
    is dirty and ready to land. Returns `(root, params)`."""
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    root = workdir / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    _write(root, "README.md", "seed\n")
    _write(root, "archive/.keep", "onboarded\n")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(root, "product/done.py", "DONE = 1\n")
    _write(root, "reports/C1.md", "DONE: C1\n")
    marker = render_marker(CommitRequest(
        chunks=(ChunkCommit(id="C1", title="C1", paths=("product/done.py",), report="reports/C1.md"),),
        session_id=None, repo_root=None, plan_path=None,
    ))
    _write(root, "run.mjs", f"{marker}\n")
    review = {
        "integration_stem": "rev-stem", "slices": 1, "fixes": 0,
        "wave_reviews": [{"slice_id": "s1", "verdict": "PASS", "sidecar_path": str(_REPO / REVIEW_SIDECAR_REL)}],
    }
    params = {"script_path": "run.mjs", "incomplete_chunks": [], "inline_review": review, "session_id": SELF}
    return root, params


@contextmanager
def stalled_gate(gate: str, stall_secs: float, load_secs: float = 0.0) -> Generator[None, None, None]:
    """Stall `gate` for `stall_secs` wall seconds: wrap the `land_deadline.check` that opens the leg
    (script_read) or the `landing_integrity.landing_test_gate` primitive; restored on exit. `load_secs`
    is the wall time a loaded box spends before the script_read leg starts (scope entry to its check)."""
    from coordinator_core.ops.dispatch_emit import land_deadline, landing_integrity

    real_check, real_gate = land_deadline.check, landing_integrity.landing_test_gate

    def check(leg: str) -> None:
        if leg == SCRIPT_READ_LEG:
            time.sleep(load_secs)
        real_check(leg)
        if leg == SCRIPT_READ_LEG == gate:
            time.sleep(stall_secs)

    def test_gate(*args: Any, **kwargs: Any) -> Any:
        time.sleep(stall_secs)
        return real_gate(*args, **kwargs)

    if gate == SCRIPT_READ_LEG:
        setattr(land_deadline, "check", check)
    else:
        setattr(landing_integrity, "landing_test_gate", test_gate)
    try:
        yield
    finally:
        setattr(land_deadline, "check", real_check)
        setattr(landing_integrity, "landing_test_gate", real_gate)


def _call_land(root: Path, params: dict, window_secs: float) -> dict:
    """`dispatch.land_run` through the re-entry seam under a caller window of `window_secs`."""
    from coordinator_core import dispatch_abandon
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    token = dispatch_abandon.DEADLINE.set(time.monotonic() + window_secs)
    try:
        return reentrant_dispatch("dispatch.land_run", dict(params), repo_root=root / ".git")
    finally:
        dispatch_abandon.DEADLINE.reset(token)


def measure(gate: str, scratch: Path, stall_secs: float, window_secs: float, load_secs: float = 0.0) -> GateRow:
    """Build a fixture under `scratch`, land it once with `gate` stalled, and return the row."""
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.temp_layout import mkdtemp_in

    row = GateRow(gate, window_secs)
    workdir = mkdtemp_in("lgsp-", scratch)
    try:
        with fixture_settings_home(workdir):
            root, params = build_fixture(workdir)
            try:
                with stalled_gate(gate, stall_secs, load_secs):
                    reply = _call_land(root, params, window_secs)
            except BaseException as exc:  # noqa: BLE001 -- a raised op is a row, not a crash of the harness
                row.error = f"raised:{type(exc).__name__}: {exc}"[:300]
                return row
    finally:
        rmtree_or_raise(workdir, label="land-gate-stall-probe")
    reply = reply if isinstance(reply, dict) else {}
    row.committed = reply.get("committed") is True
    row.refused = reply.get("refused")
    defect = reply.get("budget_defect")
    row.budget_defect = defect if isinstance(defect, dict) else None
    row.error = str(reply.get("error") or "")[:300]
    return row


def _default_window() -> float:
    from coordinator_core import ipc

    return float(ipc.DISPATCH_TIMEOUT_SECS)


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="accepted for symmetry; the output is always JSON")
    ap.add_argument("--stall-secs", type=float, default=DEFAULT_STALL_SECS, metavar="S",
                    help=f"wall seconds the stalled gate spends (default {DEFAULT_STALL_SECS}, the e7dcea script_read figure)")
    ap.add_argument("--load-secs", type=float, default=DEFAULT_LOAD_SECS, metavar="L",
                    help=f"wall seconds a loaded box spends before script_read starts (default {DEFAULT_LOAD_SECS})")
    ap.add_argument("--window-secs", type=float, default=None, metavar="W",
                    help="the caller's end-to-end window (dispatch_abandon.DEADLINE); default ipc.DISPATCH_TIMEOUT_SECS")
    args = ap.parse_args(argv)
    declare_benchmark_origin()
    os.environ["COORDINATOR_SESSION_ID"] = SELF
    os.environ.pop("CLAUDE_SESSION_ID", None)
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    window = args.window_secs if args.window_secs is not None else _default_window()
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    scratch = mkdtemp_for_clone(_REPO, prefix="lgsp-run-")
    try:
        rows = [measure(gate, scratch, args.stall_secs, window, args.load_secs) for gate in GATES]
    finally:
        rmtree_or_raise(scratch, label="land-gate-stall-probe")
    print(json.dumps([asdict(r) for r in rows], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
