"""Live probe: a default product `dispatch.land_run` behind a 12s foreign byte-gate holder parks, then resumes.

A child process (`sys.executable`) holds `land_byte_gate.admit(repo, holder_label="probe-holder")` for
`HOLD_SECS` over a tempfile git repo with an ask run. The parent sends the real `land_run._handler` a
product landing at default arguments and records the reply (expected: `refused: gate-parked`,
`parked`, `queued_for_resume`, never `land-deadline`). It then waits for the holder to exit, drains the
`land_resume` entry (`next_due`, `_land_call`) and re-lands the entry's params, recording the resumed
reply (expected: `committed: true`). The gate is the real one; only the resume queue directory is
redirected into the fixture so the operator's queue is untouched.

    python coordinator_core/benchmarks/land_gate_holder_park_probe.py --json

Exit 0 when the first reply parked queued with no land-deadline and the resumed reply committed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

HOLD_SECS = 12.0
HOLDER_LABEL = "probe-holder"
LOCKED_MARK = "PROBE-HOLDER-LOCKED"
REPLY_KEYS = (
    "committed", "sha", "status", "parked", "refused", "queued_for_resume", "step", "waited_secs", "holder", "error",
)


def _holder_argv(root: Path, hold_secs: float) -> list:
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(_REPO)!r})\n"
        "from pathlib import Path\n"
        "from coordinator_core.ops.dispatch_emit import land_byte_gate\n"
        f"with land_byte_gate.admit(Path({str(root)!r}), holder_label={HOLDER_LABEL!r}):\n"
        f"    print({LOCKED_MARK!r}, flush=True)\n"
        f"    time.sleep({hold_secs!r})\n"
    )
    return [sys.executable, "-c", code]


def _spawn_holder(root: Path, hold_secs: float) -> subprocess.Popen:
    proc = subprocess.Popen(
        _holder_argv(root, hold_secs), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None and proc.stderr is not None
    line = proc.stdout.readline().strip()
    if line != LOCKED_MARK:
        proc.kill()
        raise RuntimeError(f"holder did not take the gate: {line!r} {proc.stderr.read()[-400:]}")
    return proc


def _shape(reply) -> dict:
    if not isinstance(reply, dict):
        return {"raw": str(reply)[:300]}
    return {k: reply[k] for k in REPLY_KEYS if k in reply}


def probe(workdir: Path, hold_secs: float = HOLD_SECS) -> dict:
    """Run the park-then-resume sequence under `workdir`; returns the JSON-able result."""
    from coordinator_core.benchmarks import declare_benchmark_origin
    from coordinator_core.benchmarks.land_run_leg_budget_profile import build_script_read_bar_fixture
    from coordinator_core.benchmarks.land_run_slow_disk_profile import _bind_session
    from coordinator_core.ops.dispatch_emit import land_resume, land_run

    declare_benchmark_origin()
    _bind_session()
    queue = workdir / "land-resume"
    real_queue = land_resume.queue_dir
    setattr(land_resume, "queue_dir", lambda root=None: queue)
    setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    try:
        with ExitStack() as stack:
            fx = build_script_read_bar_fixture(workdir, stack)
            root, params, run_id = fx["root"], fx["params"], fx["run_id"]
            head_before = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout.strip()
            holder = _spawn_holder(root, hold_secs)
            try:
                started = time.monotonic()
                first = land_run._handler(dict(params), repo_root=root / ".git")
                first_secs = round(time.monotonic() - started, 2)
                holder.wait(timeout=hold_secs + 60)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=10)
                for pipe in (holder.stdout, holder.stderr):
                    if pipe is not None:
                        pipe.close()
            entry = land_resume.load(None, run_id)
            wait = max(0.0, float((entry or {}).get("not_before", 0.0)) - time.time())
            if wait:
                time.sleep(wait + 0.1)
            claimed = land_resume.next_due(None, time.time())
            claimed_entry = land_resume.read_entry(claimed) if claimed else None
            resumed = None
            resume_call = None
            if claimed_entry is not None:
                resume_call = land_resume._land_call(claimed_entry)
                resumed = land_run._handler(dict(claimed_entry.get("params") or {}), repo_root=root / ".git")
                if isinstance(resumed, dict) and resumed.get("committed") is True:
                    land_resume.finish(None, run_id, "landed")
    finally:
        setattr(land_resume, "queue_dir", real_queue)
    return {
        "hold_secs": hold_secs,
        "first_secs": first_secs,
        "first_reply": _shape(first),
        "entry_enqueued": entry is not None,
        "entry_last_leg": (entry or {}).get("last_leg"),
        "resume_drained": claimed_entry is not None,
        "resume_call": resume_call,
        "resumed_reply": _shape(resumed),
        "head_before": head_before,
    }


def verdict(result: dict) -> list:
    """The failed expectations of `result`; empty when the landing parked queued and then committed."""
    first, resumed = result["first_reply"], result["resumed_reply"]
    failed = []
    if first.get("refused") != "gate-parked":
        failed.append(f"first_reply.refused={first.get('refused')!r}, expected 'gate-parked'")
    if first.get("parked") is not True:
        failed.append("first_reply.parked is not true")
    if first.get("queued_for_resume") is not True:
        failed.append("first_reply.queued_for_resume is not true")
    if first.get("refused") == "land-deadline":
        failed.append("first_reply halted with land-deadline")
    if resumed.get("committed") is not True:
        failed.append(f"resumed_reply.committed={resumed.get('committed')!r}, expected true")
    return failed


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hold-secs", type=float, default=HOLD_SECS)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dir", default=None)
    args = ap.parse_args(argv)
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone
    from coordinator_core.temp_layout import mkdtemp_in

    workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lghp-") if args.dir is None else mkdtemp_in("lghp-", args.dir)
    try:
        with fixture_settings_home(workdir):
            result = probe(workdir, args.hold_secs)
    finally:
        rmtree_or_raise(workdir, label="land-gate-holder-park-probe")
    failed = verdict(result)
    result["failed"] = failed
    print(json.dumps(result, indent=1) if args.json else "\n".join(f"{k}: {v}" for k, v in result.items()))
    for line in failed:
        print(f"PROBE-FAIL: {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
