"""Receipt contract of the detached `dispatch.test_leg` measuring job.

The warm call spawns the job and replies its receipt; a re-call reads the receipt and the recorded
`test-leg.json`. The receipt (`RECEIPT_FILE`) sits beside the run manifest and is mirrored into the
run's record dir, the pair `_record_matched_head_leg` writes `test-leg.json` to.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core import run_scratch
from coordinator_core.atomic_replace import atomic_write_bytes

RECEIPT_FILE = "test-leg.receipt.json"
RESULT_FILE = "test-leg.json"
STATES = ("started", "running", "done", "failed", "timed_out")
LIVE_STATES = ("started", "running")
RECEIPT_FIELDS = (
    "job_id", "pid", "started_at", "ended_at", "plan_path", "run_base_sha", "targets", "result_path", "verdict",
)


def job_id(plan_id: str, sha: str) -> str:
    """Stable id of the job measuring `plan_id` at `sha`: the same pair always names the same job."""
    return "tlj-" + hashlib.sha256(f"{plan_id}\0{sha}".encode("utf-8")).hexdigest()[:16]


def _manifest_run_id(plan_file: Path) -> Optional[str]:
    if plan_file.name != "manifest.json":
        return None
    try:
        doc = json.loads(plan_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    held = doc.get("run_id") if isinstance(doc, dict) else None
    return held if isinstance(held, str) and held else plan_file.parent.name


def loose_home(plan_file: Path) -> Optional[Path]:
    """The receipt-and-result directory of a plan file that is no run `manifest.json`, else None.

    It sits under `temp_layout.scratch_root()` (the `paths.scratch_root` key, else the managed Temp root),
    in `test-leg/<plan_id>`; a plan with no readable `plan_id` has no home."""
    if plan_file.name == "manifest.json":
        return None
    from coordinator_core import temp_layout
    from coordinator_core.ops import dispatch_test_leg as dtl

    try:
        plan_id = dtl._plan_id(plan_file)
    except Exception:  # noqa: BLE001 -- an unreadable plan has no home
        return None
    return temp_layout.scratch_root() / "test-leg" / (re.sub(r"[^A-Za-z0-9_.-]", "-", plan_id) or "plan")


def receipt_paths(plan_file: Path, root: Path) -> "list[Path]":
    """Where the receipt of the run owning `plan_file` lives: beside the manifest, then the record dir copy.

    A plan file that is no run `manifest.json` keeps its receipt in `loose_home`; with no home it has none."""
    if plan_file.name != "manifest.json":
        home = loose_home(plan_file)
        return [home / RECEIPT_FILE] if home is not None else []
    dests = [plan_file.parent / RECEIPT_FILE]
    run_id = _manifest_run_id(plan_file)
    if run_id is not None:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        try:
            dests.append(record_dir(root, run_id) / RECEIPT_FILE)
        except ValueError:
            pass
    return list(dict.fromkeys(dests))


def write_receipt(plan_file: Path, root: Path, receipt: dict) -> "list[Path]":
    """Write `receipt` to every receipt path of the run; returns the paths written.

    Refuses a receipt whose `state` is not in `STATES` or that lacks a `RECEIPT_FIELDS` key (a `ValueError`)."""
    if receipt.get("state") not in STATES:
        raise ValueError(f"test-leg receipt state {receipt.get('state')!r} is not one of {STATES}")
    missing = [k for k in RECEIPT_FIELDS if k not in receipt]
    if missing:
        raise ValueError(f"test-leg receipt lacks {missing}")
    body = json.dumps(receipt, indent=2).encode("utf-8")
    paths = receipt_paths(plan_file, root)
    for dest in paths:
        run_scratch.ensure_root_entry(dest.parent, "ops.test_leg_job")
        atomic_write_bytes(dest, body)
    return paths


def claim_receipt(plan_file: Path, root: Path, receipt: dict) -> bool:
    """Exclusively create the run's `started` receipt; False when one already exists or the run has no receipt path.

    The manifest-side file is the claim (`O_CREAT | O_EXCL`), so of two concurrent callers exactly one wins
    and spawns the job; the winner then mirrors the receipt into the record dir."""
    if receipt.get("state") != "started":
        raise ValueError(f"a claimed test-leg receipt starts `started`, not {receipt.get('state')!r}")
    missing = [k for k in RECEIPT_FIELDS if k not in receipt]
    if missing:
        raise ValueError(f"test-leg receipt lacks {missing}")
    paths = receipt_paths(plan_file, root)
    if not paths:
        return False
    body = json.dumps(receipt, indent=2).encode("utf-8")
    run_scratch.ensure_root_entry(paths[0].parent, "ops.test_leg_job")
    try:
        fd = os.open(str(paths[0]), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
    except BaseException:
        paths[0].unlink(missing_ok=True)
        raise
    for dest in paths[1:]:
        atomic_write_bytes(dest, body)
    return True


def set_pid(plan_file: Path, root: Path, pid: int) -> bool:
    """Record the spawned job's `pid` on the receipt while its state is still `started`; True when it did.

    Invariant: a state the child already advanced (`running` or terminal) is never overwritten by the parent."""
    current = read_receipt(plan_file, root)
    if current is None or current.get("state") != "started":
        return False
    write_receipt(plan_file, root, {**current, "pid": pid})
    return True


def read_receipt(plan_file: Path, root: Path) -> Optional[dict]:
    """The run's receipt (the manifest-side copy first), or None when none is readable."""
    for path in receipt_paths(plan_file, root):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("state") in STATES:
            return doc
    return None


def journaled_verdict(plan_file: Path, root: Path) -> Optional[dict]:
    """`{state, verdict, job_id, ended_at}` when the receipt records an ended job (done/failed/timed_out), else None."""
    receipt = read_receipt(plan_file, root)
    if not isinstance(receipt, dict) or receipt.get("state") not in ("done", "failed", "timed_out"):
        return None
    if not receipt.get("ended_at"):
        return None
    return {k: receipt.get(k) for k in ("state", "verdict", "job_id", "ended_at")}


def receipt_is_live(receipt: Optional[dict]) -> bool:
    """True when the receipt's job is unfinished: a live state, no `ended_at`, and its pid alive.

    Trap: liveness goes through `test_leg_remote._alive`; `os.kill(pid, 0)` terminates the process on Windows."""
    if not isinstance(receipt, dict) or receipt.get("state") not in LIVE_STATES or receipt.get("ended_at"):
        return False
    pid = receipt.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    from coordinator_core.ops import test_leg_remote

    return bool(test_leg_remote._alive(pid))


def durable_outcome(plan_file: Path, root: Path) -> Optional[dict]:
    """The run's test leg outcome from its receipt: `{state, verdict, job_id}`, or None while it still measures.

    An ended receipt answers its own state (`done`/`failed`/`timed_out`); an absent receipt, or an unended
    one whose job is dead, is the definite `not_run` (never a pass). A live receipt is None."""
    verdict = journaled_verdict(plan_file, root)
    if verdict is not None:
        return {k: verdict.get(k) for k in ("state", "verdict", "job_id")}
    receipt = read_receipt(plan_file, root)
    if receipt is None:
        return {"state": "not_run", "verdict": None, "job_id": None}
    if receipt_is_live(receipt):
        return None
    return {"state": "not_run", "verdict": None, "job_id": receipt.get("job_id")}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_receipt(job: str, pid: int, plan_file: Path, sha: str, targets: "list[str]", state: str = "started") -> dict:
    """A receipt for job `job` running as `pid`, not yet ended and carrying no verdict."""
    return {
        "state": state, "job_id": job, "pid": pid, "started_at": _now(), "ended_at": None,
        "plan_path": str(plan_file), "run_base_sha": sha, "targets": list(targets),
        "result_path": RESULT_FILE, "verdict": None,
    }


def _measure(root: Path, plan_file: Path, targets: "list[str]") -> "tuple[str, Optional[str]]":
    """Run the scoped leg, record its `test-leg.json`, and return the receipt `(state, verdict)` it earns.

    A leg that measured no test records nothing and ends `failed`; a leg whose result names a `timeout` block
    ends `timed_out`, its record still written so the re-call judges it."""
    from coordinator_core.ops import dispatch_test_leg as dtl

    try:
        result = dtl._RUN_LEG(root, plan_file, targets)
    except ValueError as exc:
        return ("timed_out" if "timed out" in str(exc) else "failed"), str(exc)
    ran = result.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return "failed", "the scoped leg measured no test"
    recorded = dtl._record_matched_head_leg(plan_file, result, root, targets)
    verdict = dtl._leg_tests(recorded["result"]).get("status")
    return ("timed_out" if result.get("timeout") else "done"), str(verdict)


def main(argv: "list[str] | None" = None) -> int:
    """Detached job entry: `python -m coordinator_core.ops.test_leg_job <root> <plan_file> <sha>`.

    Measures the plan's scoped tests, records `test-leg.json`, and ends the receipt `done`, `failed` or
    `timed_out`. Never raises: a crash is recorded in the housekeeping failures log and on the receipt."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print("usage: test_leg_job.py <root> <plan_file> <run_base_sha>", file=sys.stderr)
        return 2
    root, plan_file, sha = Path(args[0]), Path(args[1]), args[2]
    state, verdict, receipt, targets = "failed", None, None, []
    try:
        from coordinator_core.ops import dispatch_test_leg as dtl

        job = job_id(dtl._plan_id(plan_file), sha)
        targets = dtl._plan_test_targets(plan_file, root)
        started = (read_receipt(plan_file, root) or {}).get("started_at") or _now()
        receipt = {**new_receipt(job, os.getpid(), plan_file, sha, targets, "running"), "started_at": started}
        write_receipt(plan_file, root, receipt)
        state, verdict = _measure(root, plan_file, targets)
    except BaseException as exc:  # noqa: BLE001 -- a detached job reports through its receipt, never a traceback
        verdict = f"{type(exc).__name__}: {exc}"
        try:
            from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

            record_child_failure(str(root), __file__, exc=exc)
        except Exception:  # noqa: BLE001
            pass
    try:
        if receipt is not None:
            if plan_file.name == "manifest.json":
                measured = plan_file.with_name("test-leg.measure.json")
                if not plan_file.with_name(RESULT_FILE).is_file() and measured.is_file():
                    receipt["result_path"] = measured.name
            write_receipt(plan_file, root, {**receipt, "state": state, "ended_at": _now(), "verdict": verdict})
    except Exception:  # noqa: BLE001
        return 1
    return 0 if state == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
