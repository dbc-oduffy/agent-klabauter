"""Land-ref-versus-upstream check shared by the fire (`ask_gate`) and land (`land_run`) call sites.

Invariants:
  - Upstream is the branch's configured tracking ref, read in process from `.git/config` and the
    ref files (`push._resolve_upstream_local`, `push._ref_sha_local`); no remote or branch name is
    assumed. No upstream, an unfetched upstream, a detached HEAD or an unreadable repo is `none`.
  - HEAD at the upstream's sha spends zero spawns; otherwise one `rev-list --left-right --count`.
  - A branch behind with no unique commits fetches (one network spawn) and fast-forwards
    (`merge --ff-only`). A diverged branch whose merge has no conflict and touches no dirty shared-tree
    path is merged through `dispatch.commit_merge` (`merged`). `check` never rebases, and refuses every
    other divergence; `reconcile_in_checkout` rebases or merges there, only in a run's isolated checkout.
  - Nothing raises; a git leg that cannot answer is `unknown` and the caller proceeds.
  - The verdict is live on every call. A script composed ahead of its fire (`ask_compose.compose_time_gate_reply`)
    runs under `deferred_to_fire`, where `check` answers `unknown` and touches nothing, so no refusal is baked
    into a script a later fire replays.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Optional

if TYPE_CHECKING:
    from coordinator_core.git.run import GitResult

NONE = "none"
CURRENT = "current"
AHEAD = "ahead"
BEHIND = "behind"
DIVERGED = "diverged"
FAST_FORWARDED = "fast-forwarded"
MERGED = "merged"
UNKNOWN = "unknown"


class Verdict(NamedTuple):
    """`state` is one of the module constants; `refusal` is the message when the caller must stop."""

    state: str
    ahead: int = 0
    behind: int = 0
    upstream: Optional[str] = None
    refusal: Optional[str] = None
    remedy: Optional[dict] = None


_DEFERRED = contextvars.ContextVar("upstream_behind_deferred", default=False)


@contextlib.contextmanager
def deferred_to_fire():
    """Inside the block `check` answers `unknown` without reading or moving the repo: the verdict belongs to the fire."""
    token = _DEFERRED.set(True)
    try:
        yield
    finally:
        _DEFERRED.reset(token)


def _git(root: Path, args: list, *, remote: bool = False) -> "GitResult":
    from coordinator_core.git.run import run_git
    from coordinator_core.git_scope import scoped_git_env

    return run_git(["-C", str(root), *args], env=scoped_git_env(), remote=remote)


def _tail(res: "GitResult") -> str:
    text = (res.stderr or res.stdout or "").strip()
    return text.splitlines()[-1] if text else f"git exit {res.returncode}"


def _counts(root: Path, ref_path: str) -> Optional[tuple]:
    res = _git(root, ["rev-list", "--left-right", "--count", f"HEAD...{ref_path}"])
    if res.timed_out or res.returncode != 0:
        return None
    parts = (res.stdout or "").split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0]), int(parts[1])


def _fast_forward(root: Path, branch: str, upstream: str, remote: str, ref_path: str, behind: int) -> Verdict:
    from coordinator_core.git import call_io_scope

    fetched = _git(root, ["fetch", "--no-tags", remote], remote=True)
    if fetched.timed_out or fetched.returncode != 0:
        return Verdict(
            BEHIND, 0, behind, upstream,
            f"land ref {branch} is {behind} behind and 0 ahead of {upstream}; fetch of {remote} failed "
            f"({_tail(fetched)}); run `git pull --ff-only` on {branch}, then re-fire",
        )
    merged = _git(root, ["merge", "--ff-only", ref_path])
    call_io_scope.invalidate(call_io_scope.HEAD_NAMESPACE)
    if merged.timed_out or merged.returncode != 0:
        return Verdict(
            BEHIND, 0, behind, upstream,
            f"land ref {branch} is {behind} behind and 0 ahead of {upstream}; fast-forward failed "
            f"({_tail(merged)}); run `git merge --ff-only {upstream}` on {branch}, then re-fire",
        )
    return Verdict(FAST_FORWARDED, 0, 0, upstream)


def _names(root: Path, args: list) -> frozenset:
    res = _git(root, args)
    if res.timed_out or res.returncode != 0:
        return frozenset()
    return frozenset(line for line in (res.stdout or "").split("\0" if "-z" in args else "\n") if line)


def _dirty_paths(root: Path) -> frozenset:
    """Repo-relative paths dirty in the shared tree (modified, staged or untracked)."""
    res = _git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if res.timed_out or res.returncode != 0:
        return frozenset()
    entries = (res.stdout or "").split("\0")
    out: set = set()
    skip = False
    for entry in entries:
        if skip:
            skip = False
            continue
        if len(entry) > 3:
            out.add(entry[3:])
            skip = entry[0] in "RC"
    return frozenset(out)


def isolated_checkout_of(root: Path, run_id: Optional[str]) -> Optional[Path]:
    """The git checkout, other than `root`, that encloses the run's recorded script (its preserved isolated checkout); None when the run records none."""
    if not run_id:
        return None
    try:
        import os

        from coordinator_core.ops.dispatch_emit import run_token

        script = (run_token._read_rec(root, run_id) or {}).get("script_path")
        if not isinstance(script, str) or not os.path.isabs(script):
            return None
        cur = os.path.dirname(os.path.realpath(script))
        while not os.path.exists(os.path.join(cur, ".git")):
            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent
        return None if os.path.normcase(cur) == os.path.normcase(os.path.realpath(root)) else Path(cur)
    except Exception:  # noqa: BLE001 -- an unreadable record names no checkout
        return None


def reconcile_in_checkout(checkout: Path, shared_root: Path) -> dict:
    """Rebase (else merge) the checkout's own commits onto its upstream, inside `checkout` only.

    Refuses `shared-worktree` when `checkout` is `shared_root`, and `not-a-checkout` when it is no git
    checkout. A conflicting rebase is aborted and a merge tried; a conflicting merge is aborted too and the
    refusal names the conflicting paths, leaving the checkout as it was. A checkout that is not diverged
    reconciles as a no-op. Reply: `{reconciled, method, ahead, behind, head}` or `{reconciled: False, refused, error}`."""
    import os

    path = Path(checkout)
    if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(shared_root)):
        return {"reconciled": False, "refused": "shared-worktree", "error": "the reconcile runs in the run's isolated checkout, never in the shared worktree"}
    if not (path / ".git").exists():
        return {"reconciled": False, "refused": "not-a-checkout", "error": f"{path} is not a git checkout"}
    verdict = check(path, self_merge=False)
    if verdict.state != DIVERGED:
        head = _git(path, ["rev-parse", "HEAD"]).stdout.strip()
        return {"reconciled": True, "method": None, "ahead": verdict.ahead, "behind": verdict.behind, "head": head}
    upstream = verdict.upstream
    method = "rebase"
    done = _git(path, ["rebase", upstream])
    if done.timed_out or done.returncode != 0:
        _git(path, ["rebase", "--abort"])
        method = "merge"
        done = _git(path, ["merge", "--no-edit", upstream])
        if done.timed_out or done.returncode != 0:
            conflicts = sorted(_names(path, ["diff", "-z", "--name-only", "--diff-filter=U"]))
            _git(path, ["merge", "--abort"])
            return {
                "reconciled": False, "refused": "reconcile-conflict", "conflicts": conflicts,
                "error": f"rebase and merge onto {upstream} both conflict in the isolated checkout ({', '.join(conflicts) or _tail(done)}); resolve there, then resume",
            }
    after = check(path)
    return {
        "reconciled": True, "method": method, "ahead": after.ahead, "behind": after.behind,
        "head": _git(path, ["rev-parse", "HEAD"]).stdout.strip(),
    }


def diverged_remedy(root: Path, ref_path: str, upstream: str, run_id: Optional[str]) -> dict:
    """The reconcile route for a land ref that is ahead of and behind `upstream`, filtered against the shared tree's dirty paths.

    `isolated-checkout` (offered when `run_id` names a run): rebase or merge the run's own commits onto
    `upstream` inside the run's preserved isolated checkout and land from it; it touches no shared-tree
    path and the run's requirement ledger stays. `shared-tree` (`git rebase`/`git merge` on the land ref) is
    offered only when no path either side changed is dirty in the shared tree. `collisions` is
    `{path: [owner run ids]}` for every dirty path the shared-tree route would touch; with no route
    left, `routes` is empty and `collisions` names the paths and owners."""
    touched = _names(root, ["diff", "-z", "--name-only", f"HEAD...{ref_path}"]) | _names(
        root, ["diff", "-z", "--name-only", f"{ref_path}...HEAD"]
    )
    colliding = sorted(touched & _dirty_paths(root))
    owners: dict = {}
    for path in colliding:
        try:
            from coordinator_core.ops.dispatch_emit import co_tenant_owner

            owners[path] = list(co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=run_id or ""))
        except Exception:  # noqa: BLE001 -- an unreadable owner record leaves the path ownerless
            owners[path] = []
    routes = []
    if run_id:
        routes.append("isolated-checkout")
    if not colliding:
        routes.append("shared-tree")
    if "isolated-checkout" in routes:
        checkout = isolated_checkout_of(root, run_id) or "<the run's isolated checkout path>"
        call = json.dumps({"run_id": run_id, "reconcile_checkout": str(checkout)}, separators=(",", ":"))
        action = (
            f"in the run's preserved isolated checkout, rebase or merge the run's own commits onto {upstream} "
            f"(never in the shared worktree) and resume from it: coordinator-invoke dispatch.resume_paused '{call}'; "
            f"the requirement ledger and every revise row stay, so the resume keeps its work"
        )
    elif "shared-tree" in routes:
        action = f"reconcile with `git rebase {upstream}` or `git merge {upstream}` (no dirty path is touched), then re-fire"
    else:
        shown = "; ".join(f"{p} (owners: {', '.join(o) or 'unknown'})" for p, o in owners.items())
        action = f"every reconcile route collides with dirty paths held by others: {shown}; wait for the owners to land or release them, then re-fire"
    return {"routes": routes, "collisions": owners, "next_action": action}


def _self_merge(root: Path, branch: str, info, head: str) -> "tuple[Optional[Verdict], Optional[str]]":
    """Merge the upstream into a diverged land ref through `dispatch.commit_merge`; (None, error) when it must refuse,
    `error` naming the exception when the merge could not run (None for a plain refusal).

    Fetches once (a failed fetch still merges the local tracking ref), then merges only when
    `diverged_remedy` finds no dirty shared-tree path either side touched and the merge-tree has no
    conflict (`conflicted=[]`, so `commit_merge` refuses `conflict-set-changed` on any conflict)."""
    try:
        from coordinator_core.git import call_io_scope
        from coordinator_core.ops.dispatch_emit import merge_commit

        _git(root, ["fetch", "--no-tags", info.remote_name], remote=True)
        if diverged_remedy(root, info.ref_path, info.abbrev, None)["collisions"]:
            return None, None
        reply = merge_commit.commit_merge(root, {
            "theirs_ref": info.ref_path,
            "resolved_dir": ".",
            "conflicted": [],
            "message": f"merge {info.abbrev} into {branch} (engine land-ref self-merge)",
            "expected_head": head,
        })
        call_io_scope.invalidate(call_io_scope.HEAD_NAMESPACE)
        if reply.get("ok") is True:
            return Verdict(MERGED, 0, 0, info.abbrev), None
    except Exception as exc:  # noqa: BLE001 -- a merge that cannot run leaves the divergence refusal
        return None, f"{type(exc).__name__}: {exc}"
    return None, None


def check(root: Path, run_id: Optional[str] = None, *, mutate: bool = True, self_merge: bool = True) -> Verdict:
    """Compare HEAD's branch with its upstream: refuse when behind with unique commits, fast-forward
    when behind without (`mutate=False` reports `behind` instead: no fetch, no merge). A diverged ref that merges
    cleanly with no dirty path touched is merged (`merged`; `self_merge=False` keeps it `diverged`); any other
    divergence refuses and carries `remedy` (`diverged_remedy`; `run_id` names the run
    whose isolated checkout reconciles). See the module."""
    if _DEFERRED.get():
        return Verdict(UNKNOWN)
    try:
        from coordinator_core.git.git_state import head_branch, head_sha
        from coordinator_core.ops.ceremony import push

        branch = head_branch(root)
        if not branch or branch == "HEAD":
            return Verdict(NONE)
        info = push._resolve_upstream_local(root, branch)
        if info is None:
            return Verdict(NONE)
        upstream_sha = push._ref_sha_local(root, info.ref_path)
        if not upstream_sha:
            return Verdict(NONE, upstream=info.abbrev)
        head = head_sha(root, fresh=True)
        if head == upstream_sha:
            return Verdict(CURRENT, upstream=info.abbrev)
        counts = _counts(root, info.ref_path)
    except Exception:  # noqa: BLE001 -- a check that cannot run lets the caller proceed
        return Verdict(UNKNOWN)
    if counts is None:
        return Verdict(UNKNOWN, upstream=info.abbrev)
    ahead, behind = counts
    if behind == 0:
        return Verdict(AHEAD if ahead else CURRENT, ahead, 0, info.abbrev)
    if ahead:
        merge_error = None
        if mutate and self_merge:
            merged, merge_error = _self_merge(root, branch, info, head)
            if merged is not None:
                return merged
        remedy = {"routes": [], "collisions": {}, "next_action": f"reconcile with `git rebase {info.abbrev}` or `git merge {info.abbrev}`, then re-fire"}
        if run_id:
            try:
                remedy = diverged_remedy(root, info.ref_path, info.abbrev, run_id)
            except Exception:  # noqa: BLE001 -- the divergence refuses with the generic route
                pass
        return Verdict(
            DIVERGED, ahead, behind, info.abbrev,
            f"land ref {branch} is {ahead} ahead of and {behind} behind {info.abbrev} and has unique local "
            f"commits; {remedy['next_action']}" + (f" (self-merge could not run: {merge_error})" if merge_error else ""),
            remedy,
        )
    if not mutate:
        return Verdict(BEHIND, 0, behind, info.abbrev)
    try:
        return _fast_forward(root, branch, info.abbrev, info.remote_name, info.ref_path, behind)
    except Exception:  # noqa: BLE001
        return Verdict(UNKNOWN, 0, behind, info.abbrev)
