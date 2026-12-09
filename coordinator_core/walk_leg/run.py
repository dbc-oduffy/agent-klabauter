"""walk_leg.run: run one click-through (walk) row under the box-wide lease and record the verdict.

`run_walk` classifies the row, then under the lease signs in with the repo-declared debug login,
runs the declared spec runner and records evidence; only PASS em-discharges the row.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

from coordinator_core.walk_leg.lease import WalkLeaseBusy
from coordinator_core.walk_leg.contract import (
    WalkLeaseLike,
    WalkSettingMissing,
    WalkVerdict,
    is_hosted_row,
)

DEFAULT_ROLE = "admin"
DEV_SERVER_WAIT_S = 120.0
LEASE_WAIT_S = 3600.0
CHILD_TIMEOUT_S = 1800.0
_TAIL = 2000


@dataclass(frozen=True)
class WalkResult:
    """Outcome of one walk: the verdict, a one-line reason, the evidence text and whether the row was discharged."""

    verdict: WalkVerdict
    reason: str
    evidence: str
    discharged: bool = False


class PlanMutator:
    """In-process `plan.tasks.mutate` verbs (evidence-append, em-discharge); no subprocess per call."""

    def __init__(self, repo_root: Path) -> None:
        self._repo_root = Path(repo_root)

    def _worktree(self) -> Path:
        from coordinator_core.ops.fleet._common import main_worktree_root

        return main_worktree_root(self._repo_root)

    def evidence_append(self, plan: str, row_id: str, text: str) -> dict:
        """Record `text` against `row_id` in the plan's evidence sidecar."""
        from coordinator_core.ops import plan_tasks_mutate as m

        return m._evidence_append(plan, row_id, text, self._worktree(), self._repo_root)

    def em_discharge(self, plan: str, row_id: str, text: str) -> dict:
        """Record the em-performed row as discharged."""
        from coordinator_core.ops import plan_tasks_mutate as m

        return m._em_discharge(plan, row_id, text, self._worktree(), self._repo_root)


def probe_url(url: str, timeout: float = 2.0) -> bool:
    """True when `url` answers with any HTTP response (an error status still means a server is up)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout):  # noqa: S310 - repo-declared URL
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def _tail(text: Any) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return (text or "")[-_TAIL:]


def _stop(proc: Any) -> None:
    """Stop a dev server this walk started, taking its whole process group when it leads one."""
    try:
        pid = getattr(proc, "pid", None)
        if pid is not None and hasattr(os, "killpg") and os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 - best-effort stop of a child this walk started
        try:
            pid = getattr(proc, "pid", None)
            if pid is not None and hasattr(os, "killpg") and os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _group_kwargs() -> Dict[str, Any]:
    return {"start_new_session": True} if os.name == "posix" else {}


def _record(mutator: Any, plan: str, row_id: str, result: WalkResult, discharge: bool) -> WalkResult:
    out = mutator.evidence_append(plan, row_id, result.evidence)
    if not out.get("applied", True):
        return WalkResult(
            "FAIL", f"evidence-append refused: {out.get('message')}", result.evidence, False
        )
    if not discharge:
        return result
    out = mutator.em_discharge(plan, row_id, f"walk PASS: {result.reason}")
    if not out.get("applied", True):
        return WalkResult(
            "FAIL", f"em-discharge refused: {out.get('message')}", result.evidence, False
        )
    return WalkResult(result.verdict, result.reason, result.evidence, True)


def run_walk(
    *,
    plan: str,
    row_id: str,
    row: Dict[str, Any],
    spec: Path,
    run_dir: Path,
    repo_root: Path,
    role: str = DEFAULT_ROLE,
    lease: WalkLeaseLike,
    load_setting: Callable[[Path], Any],
    mutator: Any,
    run: Callable[..., Any] = subprocess.run,
    popen: Callable[..., Any] = subprocess.Popen,
    probe: Callable[[str], bool] = probe_url,
    lease_timeout: Optional[float] = LEASE_WAIT_S,
    server_wait: float = DEV_SERVER_WAIT_S,
    child_timeout: Optional[float] = CHILD_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> WalkResult:
    """Walk `row_id` and record the result on `plan`.

    A hosted row returns BLOCKED before any lease, setting or child process and is never discharged.
    Otherwise: lease, setting, dev server (started only when `base_url` does not answer, stopped
    afterwards only if started here), debug login, spec runner. PASS requires every child to exit 0;
    only PASS em-discharges. A login or spec child still running after `child_timeout` seconds is a FAIL.
    A lease still held after `lease_timeout` is a FAIL naming the holder, recorded as evidence, never discharged.
    `WalkSettingMissing` propagates to the caller.
    """
    if is_hosted_row(row):
        reason = "hosted or live-vendor row needs a real external vendor or production; never PASS"
        res = WalkResult("BLOCKED", reason, f"walk BLOCKED for {row_id}: {reason}")
        return _record(mutator, plan, row_id, res, False)

    walk_dir = Path(run_dir) / "walks" / row_id
    log: List[str] = []
    started: Any = None
    try:
        held = lease.acquire(lease_timeout)
    except WalkLeaseBusy as busy:
        return _lease_busy(mutator, plan, row_id, busy)
    if not held:
        return _lease_busy(mutator, plan, row_id, WalkLeaseBusy(None))
    try:
        setting = load_setting(Path(repo_root))
        walk_dir.mkdir(parents=True, exist_ok=True)
        spec_copy = walk_dir / Path(spec).name
        try:
            shutil.copy2(spec, spec_copy)
        except OSError as exc:
            return _finish(mutator, plan, row_id, "FAIL", f"spec {spec} could not be copied: {exc}", log)
        env_extra = {"WALK_SCREENSHOT_DIR": str(walk_dir), "WALK_BASE_URL": setting.base_url}

        if not probe(setting.base_url):
            started = popen(list(setting.dev_server), cwd=str(repo_root), **_group_kwargs())
            waited = 0.0
            while not probe(setting.base_url):
                if started.poll() is not None:
                    return _finish(
                        mutator, plan, row_id, "FAIL", f"dev server exited (code {started.poll()}) before answering {setting.base_url}", log
                    )
                if waited >= server_wait:
                    return _finish(mutator, plan, row_id, "FAIL", f"dev server did not answer {setting.base_url}", log)
                sleep(0.5)
                waited += 0.5
            log.append(f"dev server started: {' '.join(setting.dev_server)}")
        else:
            log.append(f"dev server already answering at {setting.base_url}")

        env = {**os.environ, **env_extra}
        try:
            login = run(
                setting.debug_login_argv(role), cwd=str(repo_root), env=env, capture_output=True, timeout=child_timeout
            )
        except subprocess.TimeoutExpired:
            return _finish(mutator, plan, row_id, "FAIL", f"debug login timed out after {child_timeout}s", log)
        log.append(f"debug_login --as {role}: exit {login.returncode}")
        if login.returncode != 0:
            log.append(_tail(getattr(login, "stderr", b"")))
            return _finish(mutator, plan, row_id, "FAIL", f"debug login failed (exit {login.returncode})", log)

        try:
            proc = run(
                setting.spec_runner_argv(str(spec_copy)),
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                timeout=child_timeout,
            )
        except subprocess.TimeoutExpired:
            return _finish(mutator, plan, row_id, "FAIL", f"spec runner timed out after {child_timeout}s", log)
        log.append(f"spec_runner: exit {proc.returncode}; screenshots under {walk_dir}")
        log.append(_tail(getattr(proc, "stdout", b"")))
        if proc.returncode != 0:
            log.append(_tail(getattr(proc, "stderr", b"")))
            return _finish(mutator, plan, row_id, "FAIL", f"spec failed (exit {proc.returncode})", log)
        return _finish(mutator, plan, row_id, "PASS", f"spec passed; artifacts under {walk_dir}", log)
    finally:
        if started is not None:
            _stop(started)
        lease.release()


def _lease_busy(mutator: Any, plan: str, row_id: str, busy: WalkLeaseBusy) -> WalkResult:
    return _finish(mutator, plan, row_id, "FAIL", str(busy), [])


def _finish(mutator: Any, plan: str, row_id: str, verdict: WalkVerdict, reason: str, log: List[str]) -> WalkResult:
    body = "\n".join(line for line in log if line)
    res = WalkResult(verdict, reason, f"walk {verdict} for {row_id}: {reason}\n{body}".rstrip())
    return _record(mutator, plan, row_id, res, verdict == "PASS")


def _load_row(plan: Path, row_id: str) -> Optional[Dict[str, Any]]:
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.ops.plan_tasks_mutate import _load_spine_yaml

    located = locate_fenced_block(plan.read_text(encoding="utf-8"))
    if located.status is not LocateStatus.LOCATED:
        return None
    for r in _load_spine_yaml(located.body) or []:
        if isinstance(r, dict) and r.get("id") == row_id:
            return r
    return None


def main(argv: Optional[List[str]] = None) -> int:
    """`walk-leg.py run`: exit 0 for PASS and BLOCKED, 1 for FAIL or a busy lease, 2 for usage or a missing setting."""
    ap = argparse.ArgumentParser(prog="walk-leg.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("run")
    rp.add_argument("--plan", required=True)
    rp.add_argument("--row", required=True)
    rp.add_argument("--spec", required=True)
    rp.add_argument("--run-dir", required=True)
    rp.add_argument("--role", default=DEFAULT_ROLE)
    rp.add_argument("--repo-root", default=".")
    rp.add_argument("--run-id", default="")
    rp.add_argument("--lease-timeout", type=float, default=LEASE_WAIT_S)
    ns = ap.parse_args(argv if argv is not None else sys.argv[1:])

    from coordinator_core.walk_leg.lease import WalkLease
    from coordinator_core.walk_leg.repo_setting import load_walk_setting

    repo_root = Path(ns.repo_root).resolve()
    plan_file = Path(ns.plan)
    if not plan_file.is_absolute():
        plan_file = repo_root / plan_file
    try:
        row = _load_row(plan_file, ns.row)
    except (OSError, yaml.YAMLError) as exc:
        print(f"walk-leg: cannot read plan {ns.plan}: {exc}", file=sys.stderr)
        return 2
    if row is None:
        print(f"walk-leg: row {ns.row!r} not found in {ns.plan}", file=sys.stderr)
        return 2
    try:
        result = run_walk(
            plan=ns.plan,
            row_id=ns.row,
            row=row,
            spec=Path(ns.spec),
            run_dir=Path(ns.run_dir),
            repo_root=repo_root,
            role=ns.role,
            lease=WalkLease(ns.run_id, ns.row),
            load_setting=load_walk_setting,
            mutator=PlanMutator(repo_root),
            lease_timeout=ns.lease_timeout,
        )
    except WalkSettingMissing as exc:
        print(f"walk-leg: REFUSED: repo walk setting {exc.key!r} is not declared in .coordinator/walk-leg.json", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"walk-leg: malformed .coordinator/walk-leg.json: {exc}", file=sys.stderr)
        return 2
    print(f"{result.verdict}: {ns.row}: {result.reason}")
    return 1 if result.verdict == "FAIL" else 0


if __name__ == "__main__":
    sys.exit(main())
