"""Land-ref-versus-upstream check shared by the fire (`ask_gate`) and land (`land_run`) call sites.

Invariants:
  - Upstream is the branch's configured tracking ref, read in process from `.git/config` and the
    ref files (`push._resolve_upstream_local`, `push._ref_sha_local`); no remote or branch name is
    assumed. No upstream, an unfetched upstream, a detached HEAD or an unreadable repo is `none`.
  - HEAD at the upstream's sha spends zero spawns; otherwise one `rev-list --left-right --count`.
  - A branch behind with no unique commits fetches (one network spawn) and fast-forwards
    (`merge --ff-only`). A diverged branch whose merge has no conflict and touches no dirty shared-tree
    path, run records and the plans they settle aside, is merged through `dispatch.commit_merge`
    (`merged`). `check` never rebases, and refuses every other divergence; `reconcile_in_checkout`
    rebases or merges there, only in a run's isolated checkout.
  - Nothing raises; a git leg that cannot answer is `unknown` and the caller proceeds.
  - The verdict is live on every call. A script composed ahead of its fire (`ask_compose.compose_time_gate_reply`)
    runs under `deferred_to_fire`, where `check` answers `unknown` and touches nothing, so no refusal is baked
    into a script a later fire replays.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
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
    """`state` is one of the module constants; `refusal` is the message when the caller must stop.

    `run_records_resolved` is `commit_merge`'s list of `{path, losing_blob}` when a self-merge resolved any."""

    state: str
    ahead: int = 0
    behind: int = 0
    upstream: Optional[str] = None
    refusal: Optional[str] = None
    remedy: Optional[dict] = None
    run_records_resolved: Optional[list] = None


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


def _fast_forward(
    root: Path, branch: str, upstream: str, remote: str, ref_path: str, behind: int, *, fetch: bool = True,
) -> Verdict:
    from coordinator_core.git import call_io_scope

    fetched = _git(root, ["fetch", "--no-tags", remote], remote=True) if fetch else None
    if fetched is not None and (fetched.timed_out or fetched.returncode != 0):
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


def _dirty_paths(root: Path, *, untracked_all: bool = True) -> frozenset:
    """Repo-relative paths dirty in the shared tree (modified, staged or untracked).

    `untracked_all=False` is the tick probe: git's default `normal` untracked scope (an untracked directory is
    one trailing-slash entry) under `--no-optional-locks`, so it neither walks every untracked file nor rewrites the index."""
    argv = ["status", "--porcelain=v1", "-z", "-uall"] if untracked_all else ["--no-optional-locks", "status", "--porcelain=v1", "-z"]
    res = _git(root, argv)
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


def _covered(path: str, dirty: frozenset) -> bool:
    """True when `path` is a dirty entry or lies under a trailing-slash untracked-directory entry."""
    if path in dirty:
        return True
    return any(entry.endswith("/") and path.startswith(entry) for entry in dirty)


def diverged_remedy(root: Path, ref_path: str, upstream: str, run_id: Optional[str], *, untracked_all: bool = True) -> dict:
    """The reconcile route for a land ref that is ahead of and behind `upstream`, filtered against the shared tree's dirty paths.

    `isolated-checkout` (offered when `run_id` names a run): rebase or merge the run's own commits onto
    `upstream` inside the run's preserved isolated checkout and land from it; it touches no shared-tree
    path and the run's requirement ledger stays. `shared-tree` (`git rebase`/`git merge` on the land ref) is
    offered only when no path either side changed is dirty in the shared tree. `collisions` is
    `{path: [owner run ids]}` for every dirty path the shared-tree route would touch; with no route
    left, `routes` is empty and `collisions` names the paths and owners. An owner is a live run, or one
    whose recorded hunks are still in the file; a path `run_id` owns whole lists none, and still collides.
    The text gives the release call of a halted owner. `untracked_all=False` is the tick
    probe (`_dirty_paths`); an untracked directory entry then covers every touched path beneath it."""
    lock = [] if untracked_all else ["--no-optional-locks"]
    touched = _names(root, [*lock, "diff", "-z", "--name-only", f"HEAD...{ref_path}"]) | _names(
        root, [*lock, "diff", "-z", "--name-only", f"{ref_path}...HEAD"]
    )
    dirty = _dirty_paths(root, untracked_all=untracked_all)
    colliding = sorted(path for path in touched if _covered(path, dirty))
    owners: dict = {}
    from coordinator_core.git import call_io_scope

    # one scope for every path, unless the caller already holds one: a nested scope would shadow it
    with contextlib.nullcontext() if call_io_scope.scope_open() else call_io_scope.call_io_scope():
        for path in colliding:
            try:
                from coordinator_core.ops.dispatch_emit import co_tenant_owner, hunk_provenance

                if run_id and hunk_provenance.owned_whole(root, run_id, path):
                    owners[path] = []
                    continue
                named = co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=run_id or "")
                owners[path] = [r for r in named if hunk_provenance._still_holds_hunks(root, r, path)]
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
        from coordinator_core.ops.dispatch_emit import release_halted_path

        def _named(run: str, path: str) -> str:
            call = release_halted_path.release_call(root, run, path)
            return f"{run} (release with {call})" if call else run

        shown = "; ".join(
            f"{p} (owners: {', '.join(_named(r, p) for r in o) or 'unknown'})" for p, o in owners.items()
        )
        action = f"every reconcile route collides with dirty paths held by others: {shown}; wait for the owners to land or release them, then re-fire"
    return {"routes": routes, "collisions": owners, "next_action": action}


def _self_merge(root: Path, branch: str, info, head: str, *, untracked_all: bool = True) -> "tuple[Optional[Verdict], Optional[str]]":
    """Merge the upstream into a diverged land ref through `dispatch.commit_merge`; (None, error) when it must refuse,
    `error` naming the exception when the merge could not run (None for a plain refusal).

    Fetches once (a failed fetch still merges the local tracking ref), then calls `commit_merge`
    (`conflicted=[]`) only when every dirty path `diverged_remedy` reports is a run record, a
    conflicted plan the engine resolves, or a plan named by a halt record committed on either side.
    `commit_merge` resolves run-record conflicts and dirt itself and refuses
    `conflict-set-changed` on any other conflict."""
    try:
        from coordinator_core.git import call_io_scope
        from coordinator_core.ops.dispatch_emit import merge_commit, run_record_merge

        _git(root, ["fetch", "--no-tags", info.remote_name], remote=True)
        collisions = diverged_remedy(root, info.ref_path, info.abbrev, None, untracked_all=untracked_all)["collisions"]
        others = {path for path in collisions if not run_record_merge.is_run_record(path)}
        if others:
            others -= merge_commit.engine_resolved_plans(root, head, info.ref_path)
            if others - merge_commit.halt_named_plans(root, others, [head, info.ref_path]):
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
            if reply.get("run_records_resolved"):
                # The losing blobs are unreferenced until gc: name them where a person can find them.
                logging.getLogger(__name__).warning(
                    "self-merge resolved run records: %s", json.dumps(reply["run_records_resolved"])
                )
            return Verdict(MERGED, 0, 0, info.abbrev, run_records_resolved=reply.get("run_records_resolved")), None
    except Exception as exc:  # noqa: BLE001 -- a merge that cannot run leaves the divergence refusal
        return None, f"{type(exc).__name__}: {exc}"
    return None, None


def check(
    root: Path, run_id: Optional[str] = None, *, mutate: bool = True, self_merge: bool = True, untracked_all: bool = True,
    fetch: bool = True,
) -> Verdict:
    """Compare HEAD's branch with its upstream: refuse when behind with unique commits, fast-forward
    when behind without (`mutate=False` reports `behind` instead: no fetch, no merge; `fetch=False` fast-forwards to the
    tracking ref already on disk and spends no network spawn). A diverged ref that merges
    cleanly with no dirty path touched, run records and the plans they settle aside, is merged (`merged`;
    `self_merge=False` keeps it `diverged`); any other divergence refuses and carries `remedy` (`diverged_remedy`; `run_id` names the run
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
            merged, merge_error = _self_merge(root, branch, info, head, untracked_all=untracked_all)
            if merged is not None:
                return merged
        remedy = {"routes": [], "collisions": {}, "next_action": f"reconcile with `git rebase {info.abbrev}` or `git merge {info.abbrev}`, then re-fire"}
        if run_id:
            try:
                remedy = diverged_remedy(root, info.ref_path, info.abbrev, run_id, untracked_all=untracked_all)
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
        return _fast_forward(root, branch, info.abbrev, info.remote_name, info.ref_path, behind, fetch=fetch)
    except Exception:  # noqa: BLE001
        return Verdict(UNKNOWN, 0, behind, info.abbrev)


_INDEX_PATHS: dict = {}
_MEMO: dict = {}


def _index_mtime_ns(root: Path) -> Optional[int]:
    """The index file's mtime_ns; its path is resolved once per root by `git rev-parse --git-path index`. None when it cannot be read."""
    import os

    key = str(root)
    path = _INDEX_PATHS.get(key)
    if path is None:
        res = _git(root, ["--no-optional-locks", "rev-parse", "--git-path", "index"])
        out = (res.stdout or "").strip()
        if res.timed_out or res.returncode != 0 or not out:
            return None
        path = out if os.path.isabs(out) else os.path.join(key, out)
        _INDEX_PATHS[key] = path
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def state_key(root: Path) -> Optional[tuple]:
    """`(HEAD sha, upstream sha, index mtime_ns)`: it changes when the land ref, its upstream or the shared tree's index moved.

    An edit to an already-tracked file that is not staged leaves the index untouched, so the key does not move and a
    memoised remedy's `collisions` can lag that edit until HEAD, the upstream or the index moves.

    HEAD and the upstream sha are in-process ref reads; the index path costs one spawn per root, ever. None when
    HEAD, the upstream or the index cannot be read (the caller recomputes)."""
    try:
        from coordinator_core.git.git_state import head_branch, head_sha
        from coordinator_core.ops.ceremony import push

        branch = head_branch(root)
        if not branch or branch == "HEAD":
            return None
        info = push._resolve_upstream_local(root, branch)
        if info is None:
            return None
        head = head_sha(root, fresh=True)
        upstream = push._ref_sha_local(root, info.ref_path)
        mtime = _index_mtime_ns(root)
    except Exception:  # noqa: BLE001 -- an unreadable key means no memo
        return None
    if not head or not upstream or mtime is None:
        return None
    return (head, upstream, mtime)


def remedy_for(root: Path, run_id: Optional[str] = None) -> Verdict:
    """The tick-path verdict for `root`, memoised per `(root, run_id)` on `state_key`.

    While the key is unchanged the stored `Verdict` (state, ahead, behind, upstream, refusal, remedy) is returned and
    nothing is spawned; a key change runs one `check` (fetch and self-merge included, probes under `--no-optional-locks`
    with git's default untracked scope) and re-stores under the key read AFTER it ran, since the probes and a merge
    move the index and HEAD. `behind` (a failed fast-forward), `unknown` and the mutation outcomes are never stored."""
    key = state_key(root)
    memo_key = (str(root), run_id)
    if key is not None:
        hit = _MEMO.get(memo_key)
        if hit is not None and hit[0] == key:
            return hit[1]
    verdict = check(root, run_id, untracked_all=False)
    if verdict.state in (NONE, CURRENT, AHEAD, DIVERGED):
        after = state_key(root)
        if after is not None:
            _MEMO[memo_key] = (after, verdict)
            return verdict
    _MEMO.pop(memo_key, None)
    return verdict


def check_cached(root: Path, run_id: Optional[str] = None) -> Verdict:
    """`check` for a tick caller: the memo while `state_key` is unchanged, one full `check` when it moved (see `remedy_for`)."""
    if _DEFERRED.get():
        return Verdict(UNKNOWN)
    return remedy_for(root, run_id)
