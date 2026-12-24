#!/usr/bin/env python3
"""push-cadence-slow-remote-probe.py -- falsifier for the cadence push against a slow remote.

Builds a temp work repo and bare remote whose pre-receive hook sleeps --remote-sleep seconds, commits,
runs push_cadence.sweep_repos([root]) at default arguments, polls the push job file, and prints one JSON
line {outcome, remote_sha_matches, push_failing_sent, last_stderr_recorded}. Run it with the thread-cap
env prefix (OMP_NUM_THREADS=2 and kin). --attempt-budget sets COORDINATOR_PUSH_ATTEMPT_BUDGET_SECS, read
only by push_background.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[2]
JOB_FILE = "coordinator-push-job.json"
BRANCH = "work/probe"
#: Per-attempt allowance for the kill, reader drain and ladder overhead beyond the attempt budget.
KILL_GRACE_SECS = 5.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, creationflags=_NO_WINDOW, check=True
    )
    return done.stdout.strip()


def _build_repos(base: Path, remote_sleep: float) -> tuple:
    remote = base / "remote.git"
    work = base / "work"
    remote.mkdir()
    work.mkdir()
    _git(remote, "init", "--bare", "-b", "main")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        f"#!{sys.executable.replace(os.sep, '/')}\nimport sys, time\ntime.sleep({remote_sleep})\nsys.exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    _git(work, "init", "-b", BRANCH)
    _git(work, "config", "user.email", "probe@example.invalid")
    _git(work, "config", "user.name", "probe")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "config", "push.autoSetupRemote", "true")
    (work / "a.txt").write_text("one\n", encoding="utf-8")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "probe commit")
    return work, remote


def _read_job(work: Path) -> dict:
    try:
        common = Path(_git(work, "rev-parse", "--git-common-dir"))
        if not common.is_absolute():
            common = work / common
        return json.loads((common / JOB_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, subprocess.CalledProcessError):
        return {}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote-sleep", type=float, default=20.0)
    parser.add_argument("--attempt-budget", type=float, default=None)
    parser.add_argument("--poll-secs", type=float, default=None, help="override the derived poll bound")
    args = parser.parse_args(argv)

    if args.attempt_budget is not None:
        os.environ["COORDINATOR_PUSH_ATTEMPT_BUDGET_SECS"] = str(args.attempt_budget)
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.ops.ceremony import push as push_mod
    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst
    from coordinator_core.warm import push_cadence

    sent: list = []
    setattr(hst, "_ALERT_SENDER", lambda name, text: sent.append((name, text)))
    budget = args.attempt_budget if args.attempt_budget is not None else push_mod.CADENCE_PUSH_ATTEMPT_BUDGET_SECS
    bound = args.poll_secs if args.poll_secs is not None else (
        push_mod.PUSH_JOB_MAX_ATTEMPTS * (budget + KILL_GRACE_SECS) + sum(push_mod.PUSH_JOB_BACKOFF_SECS)
    )

    from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

    base = Path(tempfile.mkdtemp(prefix="push-cadence-probe-", dir=managed_tempdir()))
    outcome = "unconfirmed"
    matches = False
    try:
        work, remote = _build_repos(base, args.remote_sleep)
        head = _git(work, "rev-parse", "HEAD")
        push_cadence.sweep_repos([work])
        started = time.monotonic()
        deadline = started + bound
        job: dict = {}
        while time.monotonic() < deadline:
            job = _read_job(work)
            if not job and time.monotonic() - started > push_mod.PUSH_JOB_LAUNCH_GRACE_SECS:
                break  # no job file ever appeared: a baseline in-process push, nothing to wait for
            if job.get("state") in ("pushed", "failed", "queued"):
                break
            remote_head = _remote_head(remote)
            if remote_head == head:
                break
            time.sleep(1.0)
        job = _read_job(work)
        remote_head = _remote_head(remote)
        matches = remote_head == head
        if job.get("state") in ("pushed", "failed", "queued"):
            outcome = job["state"]
        elif matches:
            outcome = "pushed"
        else:
            outcome = "failed" if not job else "unconfirmed"
        recorded = bool(job.get("last_stderr")) or any(
            "PUSH FAILING" in text for _, text in sent
        )
        print(
            json.dumps(
                {
                    "outcome": outcome,
                    "remote_sha_matches": matches,
                    "push_failing_sent": bool(sent),
                    "last_stderr_recorded": recorded,
                }
            )
        )
        return 0
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _remote_head(remote: Path) -> str:
    try:
        return _git(remote, "rev-parse", f"refs/heads/{BRANCH}")
    except subprocess.CalledProcessError:
        return ""


if __name__ == "__main__":
    raise SystemExit(main())
