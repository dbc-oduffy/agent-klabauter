"""coordinator_core.warm.push_background -- the detached cadence push job: job-file schema, launcher, runner.

The job file lives under the git common dir so every worktree of one repo sees the same job. The launcher
never writes a pid; the runner child writes pid/pid_start and state=running as its first act.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import contextvars
import json
import os
import time
from pathlib import Path
from typing import Callable, Iterator, Optional, TypedDict, Union

from coordinator_core.ops.ceremony.push import (  # noqa: F401 -- re-exported budget constants
    CADENCE_PUSH_ATTEMPT_BUDGET_SECS,
    CADENCE_PUSH_RETRY_BUDGET_SECS,
    PUSH_JOB_BACKOFF_SECS,
    PUSH_JOB_LAUNCH_GRACE_SECS,
    PUSH_JOB_MAX_ATTEMPTS,
    PushOutcome,
)

JOB_FILE = "coordinator-push-job.json"

#: Test/probe override of the per-attempt budget; read only by this module.
ATTEMPT_BUDGET_ENV = "COORDINATOR_PUSH_ATTEMPT_BUDGET_SECS"

JOB_SCRIPT = "coordinator/bin/cadence-push-job.py"

STATE_LAUNCHING = "launching"
STATE_RUNNING = "running"
STATE_PUSHED = "pushed"
STATE_QUEUED = "queued"
STATE_FAILED = "failed"
STATE_BLOCKED = "blocked"
STATE_SUPERSEDED = "superseded"
JOB_STATES = (
    STATE_LAUNCHING, STATE_RUNNING, STATE_PUSHED, STATE_QUEUED, STATE_FAILED,
    STATE_BLOCKED, STATE_SUPERSEDED,
)

LAUNCH_IN_FLIGHT = "in_flight"
LAUNCH_FAILED = "failed"

_ENGINE_ROOT = str(Path(__file__).resolve().parents[2])
_MAX_STDERR_CHARS = 4000

#: Seam: tests replace it to skip the backoff sleep.
_sleep: Callable[[float], None] = time.sleep


class PushJob(TypedDict, total=False):
    """One job-file record. `pid`/`pid_start` identify the runner process; `attempt` is 1-based;
    `launched_at`/`started_at`/`updated_at` are epoch seconds; `last_stderr` is the last failed attempt's stderr."""

    pid: int
    pid_start: float
    started_at: float
    attempt: int
    state: str
    launched_at: float
    last_stderr: str
    branch: str
    sha: str
    launched_branch: str
    launched_sha: str
    reason: str
    updated_at: float


def _job_path(root: Union[Path, str]) -> Path:
    from coordinator_core.git.git_dir import resolve_git_common_dir

    return resolve_git_common_dir(root) / JOB_FILE


def _write_job(root: Union[Path, str], record: dict) -> None:
    """Atomic replace of the job file: a tmp sibling, then `os.replace`."""
    path = _job_path(root)
    record["updated_at"] = time.time()
    tmp = path.with_name(f"{JOB_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_push_job(root: Union[Path, str]) -> Optional[dict]:
    """The repo's job-file record, or None when absent or unreadable."""
    try:
        data = json.loads(_job_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None
    return data if isinstance(data, dict) else None


def _pid_start(pid: int) -> float:
    try:
        import psutil

        return float(int(psutil.Process(pid).create_time()))
    except Exception:  # noqa: BLE001 -- an unreadable birth instant leaves the pid unverifiable
        return 0.0


def job_pid_alive(job: dict) -> bool:
    """True when the job record names a pid that is still the process that wrote it."""
    from coordinator_core.session.core import stable_pid_alive

    pid = job.get("pid")
    start = job.get("pid_start")
    if not pid or not start:
        return False
    return stable_pid_alive(pid, "", str(int(start)))


def _head_identity(root: Path) -> tuple:
    from coordinator_core.git.git_state import head_branch, head_sha

    try:
        return head_branch(root) or "", head_sha(root, fresh=True) or ""
    except Exception:  # noqa: BLE001 -- identity is advisory in the record
        return "", ""


def job_matches_head(job: dict, branch: Optional[str], sha: Optional[str]) -> bool:
    """Match records with attempt provenance. Legacy branch and SHA describe launch."""
    return bool(
        branch and sha and "launched_branch" in job
        and (job.get("branch"), job.get("sha")) == (branch, sha)
    )


def _head_file_stamp(root: Path) -> Optional[tuple]:
    from coordinator_core.git.git_dir import resolve_git_dir

    try:
        stat = (resolve_git_dir(root) / "HEAD").stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns


def branch_block_reason(root: Path, branch: str) -> Optional[str]:
    """Report the policy decline and the branch owner's publication route."""
    from coordinator_core.hooks.auto_push import branch_gate

    allowed, reason = branch_gate(branch, str(root))
    if allowed:
        return None
    if branch == "main":
        return (
            "main is blocked by automatic push policy. Publish by PR merge. "
            "The release-notes step owns its post-merge exception."
        )
    return reason


#: The repos of the `one_process` block being run, or None outside one.
_batch: contextvars.ContextVar = contextvars.ContextVar("push_job_batch", default=None)


def _spawn(roots: list) -> bool:
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    return bool(spawn_detached(_ENGINE_ROOT, JOB_SCRIPT, [arg for root in roots for arg in ("--repo", str(root))]))


def _spawn_failed(root: Path, record: dict) -> None:
    record["state"] = STATE_QUEUED
    record["last_stderr"] = "spawn failed"
    _write_job(root, record)


@contextlib.contextmanager
def one_process() -> Iterator[list]:
    """Every `launch_push_job` inside the block shares one runner process, started when the block ends.

    A worker thread takes part when it runs in a copy of this context. Each repo keeps its own job file; one
    that another sweep launched anew meanwhile is left to it. Yields a list that holds, after the block, the
    repos whose start failed; each is state=queued, as with a single launch. Never raises."""
    batch: list = []
    failed: list = []
    token = _batch.set(batch)
    try:
        yield failed
    finally:
        _batch.reset(token)
        batch = [(root, record) for root, record in batch
                 if (read_push_job(root) or record).get("launched_at") == record["launched_at"]]
        if batch:
            try:
                started = _spawn([root for root, _record in batch])
            except Exception:  # noqa: BLE001 -- the sweep must never see a raise from the launcher
                started = False
            for root, record in batch if not started else ():
                failed.append(root)
                with contextlib.suppress(Exception):
                    _spawn_failed(root, record)


def launch_push_job(root: Union[Path, str]) -> str:
    """Spawn the detached push job for the repo at *root*. Returns "in_flight" when a live job (a running
    record with a live pid, or a launching record inside PUSH_JOB_LAUNCH_GRACE_SECS) already exists,
    "failed" when the spawn failed (the record becomes state=queued, last_stderr "spawn failed"), else
    "launching". Inside `one_process` the spawn waits for the end of the block. Never raises."""
    try:
        root_path = Path(root)
        job = read_push_job(root_path)
        if job:
            state = job.get("state")
            if state == STATE_RUNNING and job_pid_alive(job):
                return LAUNCH_IN_FLIGHT
            if state == STATE_LAUNCHING:
                launched = job.get("launched_at") or 0
                if time.time() - float(launched) < PUSH_JOB_LAUNCH_GRACE_SECS:
                    return LAUNCH_IN_FLIGHT
        branch, sha = _head_identity(root_path)
        record: dict = {
            "state": STATE_LAUNCHING,
            "launched_at": time.time(),
            "branch": branch,
            "sha": sha,
            "launched_branch": branch,
            "launched_sha": sha,
        }
        _write_job(root_path, record)
        batch = _batch.get()
        if batch is not None:
            batch.append((root_path, record))
        elif not _spawn([root_path]):
            _spawn_failed(root_path, record)
            return LAUNCH_FAILED
        return STATE_LAUNCHING
    except Exception:  # noqa: BLE001 -- the sweep must never see a raise from the launcher
        return LAUNCH_FAILED


def _attempt_budget(root: Path) -> float:
    raw = os.environ.get(ATTEMPT_BUDGET_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    from coordinator_core.ops.ceremony.push_ceiling import resolve_push_ceiling

    return max(
        CADENCE_PUSH_ATTEMPT_BUDGET_SECS,
        resolve_push_ceiling(root, default_secs=CADENCE_PUSH_RETRY_BUDGET_SECS),
    )


def _is_timeout(outcome: PushOutcome, elapsed: float, budget: float) -> bool:
    """True when the attempt ended on a clock, not a verdict: an unobserved push, a ladder that stopped
    on its own deadline, or a push leg the ladder killed at the budget (that kill carries no marker, so
    an attempt that consumed its whole budget is the signal)."""
    if outcome.unconfirmed:
        return True
    if not outcome.failed:
        return False
    if elapsed >= budget:
        return True
    return all("was exhausted" in (t or "") for t in outcome.failed)


def _stderr_of(outcome: PushOutcome) -> str:
    text = "; ".join(list(outcome.failed or []) + list(outcome.unconfirmed or []))
    return text[-_MAX_STDERR_CHARS:]


def _run_one_attempt(root: Path, budget: float) -> PushOutcome:
    from coordinator_core.ops.push_outstanding import push_outstanding
    from coordinator_core.warm.push_cadence import _reap_named_ref_lock

    def _push() -> PushOutcome:
        return push_outstanding(root, budget_secs=budget, use_streamed_push=True)

    outcome = _push()
    if outcome.failed and _reap_named_ref_lock(root, outcome.failed):
        outcome = _push()
    return outcome


def run_job(root: Union[Path, str]) -> int:
    """Run the push ladder up to PUSH_JOB_MAX_ATTEMPTS times, recording state in the job file. Exit 0 for
    pushed or queued, 1 for a definitive failure."""
    root_path = Path(root)
    prior = read_push_job(root_path) or {}
    stamp = _head_file_stamp(root_path)
    branch, sha = _head_identity(root_path)
    record: dict = {
        "pid": os.getpid(),
        "pid_start": _pid_start(os.getpid()),
        "started_at": time.time(),
        "attempt": 1,
        "state": STATE_RUNNING,
        "launched_at": prior.get("launched_at") or time.time(),
        "launched_branch": prior.get("launched_branch", prior.get("branch", branch)),
        "launched_sha": prior.get("launched_sha", prior.get("sha", sha)),
        "branch": branch,
        "sha": sha,
    }
    _write_job(root_path, record)
    budget = _attempt_budget(root_path)
    last_stderr = ""
    for attempt in range(1, PUSH_JOB_MAX_ATTEMPTS + 1):
        if _head_file_stamp(root_path) != stamp or _head_identity(root_path) != (branch, sha):
            record["state"] = STATE_SUPERSEDED
            record.pop("last_stderr", None)
            _write_job(root_path, record)
            return 0
        record["attempt"] = attempt
        record["state"] = STATE_RUNNING
        reason = branch_block_reason(root_path, branch) if branch else None
        if reason is not None:
            record.update(state=STATE_BLOCKED, reason=reason)
            record.pop("last_stderr", None)
            _write_job(root_path, record)
            return 0
        _write_job(root_path, record)
        began = time.monotonic()
        try:
            outcome = _run_one_attempt(root_path, budget)
        except Exception as exc:  # noqa: BLE001 -- an engine fault is retried like a timeout, never a verdict
            outcome = None
            last_stderr = f"{type(exc).__name__}: {exc}"[-_MAX_STDERR_CHARS:]
        landed_sha = outcome.landed_sha if outcome is not None else None
        # A changed HEAD file also catches a switch away and back during the ladder.
        if _head_file_stamp(root_path) != stamp or _head_identity(root_path) != (branch, landed_sha or sha):
            record["state"] = STATE_SUPERSEDED
            record.pop("last_stderr", None)
            _write_job(root_path, record)
            return 0
        if outcome is not None:
            if "push:branch-policy" in outcome.skipped:
                record.update(state=STATE_BLOCKED, reason=outcome.message)
                record.pop("last_stderr", None)
                _write_job(root_path, record)
                return 0
            if not outcome.failed and not outcome.unconfirmed:
                record["state"] = STATE_PUSHED
                record["sha"] = landed_sha or sha
                record.pop("last_stderr", None)
                _write_job(root_path, record)
                return 0
            last_stderr = _stderr_of(outcome)
            if outcome.failed and not _is_timeout(outcome, time.monotonic() - began, budget):
                record["state"] = STATE_FAILED
                record["last_stderr"] = last_stderr
                _write_job(root_path, record)
                return 1
        record["last_stderr"] = last_stderr
        _write_job(root_path, record)
        if attempt < PUSH_JOB_MAX_ATTEMPTS:
            gap = PUSH_JOB_BACKOFF_SECS[min(attempt - 1, len(PUSH_JOB_BACKOFF_SECS) - 1)]
            _sleep(gap)
    record["state"] = STATE_QUEUED
    record["last_stderr"] = last_stderr
    _write_job(root_path, record)
    return 0


def _run_beside_others(root: str) -> int:
    """`run_job` for one repo of several. A crash must not leave state=running under a pid that lives on for the
    other repos, so it becomes state=queued with the error."""
    try:
        return run_job(root)
    except Exception as exc:  # noqa: BLE001 -- the other repos go on
        record = read_push_job(root) or {}
        record.update(state=STATE_QUEUED, last_stderr=f"{type(exc).__name__}: {exc}"[-_MAX_STDERR_CHARS:])
        with contextlib.suppress(Exception):
            _write_job(root, record)
        return 1


def main(argv: Optional[list] = None) -> int:
    """Runner entry: push each repo named by a `--repo` with retry and backoff, recording state in its own job
    file. Several repos run side by side, so a slow remote holds up no other repo. Exit 1 when one failed."""
    parser = argparse.ArgumentParser(description="Detached cadence push job")
    parser.add_argument("--repo", required=True, action="append")
    repos = parser.parse_args(argv).repo
    if len(repos) == 1:
        return run_job(repos[0])
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(repos), thread_name_prefix="push-job") as pool:
        return max(pool.map(_run_beside_others, repos))


if __name__ == "__main__":
    raise SystemExit(main())
