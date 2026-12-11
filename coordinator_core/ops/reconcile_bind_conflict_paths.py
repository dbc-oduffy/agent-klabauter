"""coordinator_core.ops.reconcile_bind_conflict_paths -- op "reconcile.bind_conflict_paths": bind the
unmerged paths of a live merge in a scratch checkout as the conflict receipt the EM write guards honour.

The receipt is the MERGE_HEAD-bound reconcile manifest, so it voids itself when the merge concludes or
aborts. Negative-spec: never binds a path that is not unmerged, never runs outside a checkout under the
configured `paths.scratch_root`, writes nothing when it refuses.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op

OP_KEY = "reconcile.bind_conflict_paths"

REFUSAL_NOT_SCRATCH = "RECONCILE-BIND-NOT-SCRATCH"
REFUSAL_NO_MERGE = "RECONCILE-BIND-NO-MERGE"
REFUSAL_NO_UNMERGED = "RECONCILE-BIND-NO-UNMERGED"
REFUSAL_GIT = "RECONCILE-BIND-GIT-FAILED"

SCRATCH_ROOT_KEY = "paths.scratch_root"

_SCHEMA = {
    "type": "object",
    "properties": {
        "repo_root": {"type": "string", "minLength": 1,
                      "description": "The isolated checkout holding the open merge; must lie under paths.scratch_root."},
    },
    "required": ["repo_root"],
    "additionalProperties": False,
}


def _refusal(code: str, reason: str) -> dict:
    return {"outcome": code, "bound": False, "reason": reason}


def _under_scratch_root(repo_root: str) -> Optional[str]:
    """None when `repo_root` lies strictly under the configured scratch root, else the refusal reason."""
    from coordinator_core import run_scratch

    scratch = os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured(SCRATCH_ROOT_KEY)
    if not scratch:
        return f"registry key {SCRATCH_ROOT_KEY} is unset; no checkout is bindable"
    root = os.path.normcase(os.path.realpath(repo_root)) + os.sep
    base = os.path.normcase(os.path.realpath(scratch)).rstrip(os.sep) + os.sep
    if root == base or not root.startswith(base):
        return f"{repo_root} is not under {SCRATCH_ROOT_KEY} ({scratch})"
    return None


@register_op(OP_KEY, params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "reconcile.bind_conflict_paths": param `repo_root` (required).

    Returns {"outcome": "RECONCILE-CONFLICT-OPEN", "merge_head", "paths", "manifest_path", "bound": True}
    after writing the manifest, or {"outcome": <RECONCILE-BIND-* refusal>, "bound": False, "reason"}
    with nothing written when the checkout is outside the scratch root, holds no live MERGE_HEAD, or
    has no unmerged path.
    """
    from coordinator_core.git import reconcile_manifest as rm
    from coordinator_core.git.run import run_git

    target = params.get("repo_root")
    if not isinstance(target, str) or not target.strip():
        raise CallerFacingValidationError("reconcile.bind_conflict_paths: repo_root must be a non-empty string")
    if not os.path.isdir(target):
        raise CallerFacingValidationError(f"reconcile.bind_conflict_paths: repo_root {target!r} is not a directory")
    why = _under_scratch_root(target)
    if why:
        return _refusal(REFUSAL_NOT_SCRATCH, why)
    merge_head = rm.live_merge_head(target)
    if merge_head is None:
        return _refusal(REFUSAL_NO_MERGE, f"{target} has no live MERGE_HEAD")
    unmerged = run_git(["diff", "--name-only", "--diff-filter=U", "-z"], cwd=target)
    if unmerged.returncode != 0:
        return _refusal(REFUSAL_GIT, (unmerged.stderr or "git diff failed").strip())
    paths = sorted({p for p in unmerged.stdout.split("\0") if p})
    if not paths:
        return _refusal(REFUSAL_NO_UNMERGED, f"{target} has a live merge but no unmerged path")
    head = run_git(["branch", "--show-current"], cwd=target)
    branch = head.stdout.strip() if head.returncode == 0 else ""
    manifest = rm.write(target, merge_head=merge_head, branch=branch, paths=paths)
    return {
        "outcome": rm.OUTCOME_CONFLICT_OPEN,
        "bound": True,
        "merge_head": merge_head,
        "paths": paths,
        "manifest_path": str(manifest),
    }
