"""dispatch.test_leg -- the review wave's model-free whole-diff test leg.

Reads the run's recorded test-runner verdict (`tests-reverify`, or the worker's scoped-test `test-leg.json`
beside the run manifest) and returns a whole-diff review result.
If the record carries no measurement, the caller gets the scoped test action. The op starts no tests.
At most one git spawn, to date the run base for the freshness floor.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops.dispatch_emit.verdict_supersession import latest_tests_record
from coordinator_core.win_portability import no_console_creationflags

AGENT_TYPE = "dispatch.test_leg"
SIDECAR_DIR = Path(".coordinator-local") / "review-trail" / "test-leg"
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_GIT_TIMEOUT_S = 10


def _root(params: dict, repo_root: Optional[Path]) -> Path:
    if repo_root:
        return main_worktree_root(repo_root)
    return Path(params["repo_root"]) if params.get("repo_root") else Path.cwd()


def _plan_id(plan_file: Path) -> str:
    try:
        text = plan_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raise CallerFacingValidationError(f"dispatch.test_leg: plan_path {str(plan_file)!r} is unreadable") from None
    if plan_file.suffix == ".json":
        # The review wave passes the run's manifest.json, whose plan_id is a JSON key, not frontmatter.
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        value = doc.get("plan_id") if isinstance(doc, dict) else None
        plan_id = value.strip() if isinstance(value, str) else ""
    else:
        split = split_frontmatter(text)
        plan_id = (read_fm_field_unquoted(split.fm_text, "plan_id") or "") if split else ""
    if not plan_id:
        raise CallerFacingValidationError(f"dispatch.test_leg: plan {str(plan_file)!r} carries no plan_id")
    return plan_id


def _committed_at(root: Path, sha: str) -> datetime:
    """Committer time of `sha`: the single git spawn."""
    try:
        proc = subprocess.run(
            ["git", "show", "-s", "--format=%cI", sha],
            cwd=str(root), capture_output=True, text=True, timeout=_GIT_TIMEOUT_S,
            **no_console_creationflags(),
        )
        return datetime.fromisoformat(proc.stdout.strip()).astimezone(timezone.utc)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise CallerFacingValidationError(f"dispatch.test_leg: run_base_sha {sha!r} is not a commit here") from None


def _judge(record: Optional[dict]) -> "Optional[tuple[str, int, str]]":
    """The newest measured tests result, if present."""
    if record is None:
        return None
    tests, where = record.get("tests") or {}, record.get("record_path")
    status = tests.get("status")
    if status == "pass":
        return "APPROVED", 0, f"recorded tests passed ({tests.get('run')} run) in {where}"
    if status == "fail":
        failed = tests.get("failed")
        count = failed if isinstance(failed, int) and not isinstance(failed, bool) and failed > 0 else 1
        return "REQUIRES_CHANGES", count, f"recorded tests failed ({count}) in {where}"
    return None


def _write_sidecar(root: Path, plan_id: str, sha: str, verdict: str, findings: int, note: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]", "-", plan_id)
    rel = SIDECAR_DIR / f"{stem}.{sha[:12].lower()}.md"
    fm = {"kind": "review-findings", "plan_id": plan_id, "agent_type": AGENT_TYPE, "verdict": verdict, "findings": findings}
    body = "---\n" + "\n".join(f"{k}: {json.dumps(v)}" for k, v in fm.items()) + f"\n---\n\n{note}\n"
    atomic_write_bytes(root / rel, body.encode("utf-8"), preserve_mode=False)
    return rel.as_posix()


_WORKER_LEG_FILE = "test-leg.json"
_PASS_STATUSES = ("pass", "pass-with-skips")


def _worker_leg_record(plan_file: Path, root: Path, newer_than: datetime) -> Optional[dict]:
    """The worker's scoped-test record (`test-leg.json` beside the run's `manifest.json`) as a
    `tests` record when it was measured strictly after `newer_than`; `None` otherwise. A pass that
    ran no test reads unmeasured, not passed."""
    if plan_file.name != "manifest.json":
        return None
    path = plan_file.parent / _WORKER_LEG_FILE
    try:
        leg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(leg, dict):
        return None
    try:
        at = datetime.fromisoformat(str(leg.get("measured_at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    if at <= newer_than:
        return None
    status = leg.get("status_after", leg.get("status"))
    ran, failing = leg.get("tests_run"), leg.get("failing")
    is_int = isinstance(ran, int) and not isinstance(ran, bool)
    if status in _PASS_STATUSES and is_int and ran > 0 and not failing:
        verdict = "pass"
    elif status == "fail":
        verdict = "fail"
    else:
        verdict = "unmeasured" if status in _PASS_STATUSES else str(status)
    failed = leg.get("tests_failed")
    if not isinstance(failed, int) or isinstance(failed, bool):
        failed = len(failing) if isinstance(failing, list) else None
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()
    return {"tests": {"status": verdict, "run": ran, "failed": failed}, "record_path": rel, "recorded_at": at.isoformat()}


def _newer(a: Optional[dict], b: Optional[dict]) -> Optional[dict]:
    if a is None or b is None:
        return a or b
    def when(rec: dict) -> datetime:
        try:
            at = datetime.fromisoformat(str(rec.get("recorded_at")).replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return b if when(b) > when(a) else a


def _plan_test_targets(plan_file: Path) -> "list[str]":
    """The plan's scoped test files: `writes:` paths of its `plan-tasks` spine that are test modules, in order."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _is_test_path
    from coordinator_core.plan_completion_ledger import spine_writes

    try:
        text = plan_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [p for p in spine_writes(text) if _is_test_path(p)]


def _measure_command(targets: "list[str]") -> str:
    """The portable module command that measures `targets` (`test_leg_run`'s invocation shape)."""
    return "python -m coordinator_core.ops.test_leg_run --repo-root <repo> --out <file> -- " + " ".join(targets)


def _measure_refusal(plan_id: str, targets: "list[str]", why: str) -> CallerFacingValidationError:
    """Typed refusal naming the remediable action: the leg command to run, or the record to land."""
    action = (
        f"run the scoped tests yourself ({_measure_command(targets)}) and land a `tests-reverify` "
        f"record for plan {plan_id!r}"
        if targets
        else f"name the plan's test targets in its tasks, or land a `tests-reverify` record for plan {plan_id!r}"
    )
    return CallerFacingValidationError(f"dispatch.test_leg: {why}; {action}")


@register_op("dispatch.test_leg")
def _test_leg(params: dict, repo_root: Optional[Path] = None) -> dict:
    """`dispatch.test_leg`: the run's measured tests verdict as a `whole-diff-review-result`.

    Params: plan_path, run_base_sha, repo_root (optional). A fresh recorded verdict returns the
    six-key `whole-diff-review-result`: failing recorded tests `REQUIRES_CHANGES` (findings =
    failures), passing and fresh `APPROVED`. A missing or unmeasured record produces a typed
    validation error naming how to measure the plan's tests."""
    plan_path, sha = params.get("plan_path"), params.get("run_base_sha")
    if not isinstance(plan_path, str) or not plan_path:
        raise CallerFacingValidationError("dispatch.test_leg: plan_path must be a non-empty string")
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise CallerFacingValidationError("dispatch.test_leg: run_base_sha must be a hex commit sha")
    root = _root(params, repo_root)
    plan_file = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    plan_id = _plan_id(plan_file)
    base_at = _committed_at(root, sha)
    record = _newer(latest_tests_record(root, plan_id, base_at), _worker_leg_record(plan_file, root, base_at))
    judged = _judge(record)
    if judged is None:
        why = ("no recorded test verdict newer than the run base" if record is None
               else "the recorded test verdict carries no measurement")
        raise _measure_refusal(plan_id, _plan_test_targets(plan_file), why)
    verdict, findings, note = judged
    return {
        "sidecar_path": _write_sidecar(root, plan_id, sha, verdict, findings, note),
        "agent_type": AGENT_TYPE,
        "verdict": verdict,
        "findings": findings,
        "rebuild_recommended": False,
        "em_may_think_differently": [],
    }
