"""
coordinator_core.ops.workday_start_step0_reconcile — Step 0.4.5 (Reconcile
with origin/main) for the `/workday-start` precedence-switch flow.

Purpose: DR-059 bash-to-naked-Python port of the DoE-owned reconcile script.
Called by the /workday-start Step 0 flow after the branch-precedence switch
resolves on a non-main active branch. Folds `origin/main` into the current
branch so the active workstream stays mergeable; never abandons in-progress
work.

Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292
Port of: workday-start-step0-reconcile.sh (DoE b5a4192c, 2026-07-20)

Negative-spec: does NOT check out `main`, does NOT push, does NOT resolve
merge conflicts itself — a genuine conflict with parsed paths is held open
(no abort), a conflict manifest is written to the gitdir, and exit code 3
carries `RECONCILE-CONFLICT-OPEN`; a file-only resolver edits the listed
paths and `reconcile-merge-conclude` commits the merge. A conflict with no
parsed path still aborts and prints `RECONCILE-CONFLICT`.

Exit codes (parity-critical, preserved from the bash oracle):
    0 — already-includes (`ALREADY-CURRENT`) / fast-forward
        (`RECONCILED-FF`) / non-ff merge succeeded (`RECONCILED-MERGE`).
    3 — a failed `--no-ff` merge, discriminated by `_classify_failed_merge`
        into one of five outcome strings: a genuine content conflict
        (`RECONCILE-CONFLICT-OPEN`, merge held open with a manifest; or
        `RECONCILE-CONFLICT` when no conflicted path was parsed, merge
        aborted, PM resolves via the A/B/C Branch Reconciliation
        Decision), the merge applying but its commit being
        refused (`RECONCILE-MERGE-COMMIT-REFUSED`, commonly a commit hook —
        not an A/B/C decision), or the merge never starting at all
        (`RECONCILE-MERGE-NOT-STARTED` — dirty worktree, unrelated
        histories, or a bad ref; also not an A/B/C decision). A fifth,
        `RECONCILE-MACHINE-LOCAL-REFUSED`, is printed before any merge starts
        when origin/main would add a path under `.coordinator-local/subagent-share/`;
        the paths go to stderr and nothing is merged.
    1 — unexpected error (git not a repo, fetch failure, etc. — the bash
        oracle's `set -euo pipefail` propagates the failing git command's
        own exit code; this port does the same).

Behavior-preservation notes (read alongside the bash source):
  - `git fetch origin main` — its combined stdout+stderr is always echoed
    to OUR stderr (bash oracle line: `git fetch origin main >&2`),
    regardless of success. On failure, this port propagates the fetch
    command's own returncode (bash `set -e` semantics), not a hardcoded 1.
  - `git branch --show-current` failure is likewise fail-loud, hard-propagated
    (bash `set -e` semantics on `CURRENT=$(...)`).
  - `git merge-base --is-ancestor origin/main HEAD` — ONLY its zero/nonzero
    exit is inspected (any nonzero, including a genuine merge-base error,
    is treated as "needs reconcile" — the bash oracle does not distinguish
    "not an ancestor" from "merge-base error" here either; faithfully
    reproduced, not "fixed").
  - Both merge attempts (`--ff-only`, then `--no-ff`) are run with
    `COORDINATOR_OVERRIDE_BRANCH=1` + a scoped
    `COORDINATOR_OVERRIDE_BRANCH_REASON` in the subprocess environment,
    matching the oracle's per-attempt env-var scoping exactly (the reason
    string differs between the two attempts).
  - On a failed `--no-ff` merge other than a path-bearing conflict,
    `git merge --abort` is run and its own exit code is unconditionally
    swallowed (bash oracle: `git merge --abort >&2 || true`) — this port
    does the same.
  - Before the merge attempts, ONE `git diff --cached --name-only -z` reads
    the staged path set (the single added spawn). Empty: nothing changes.
    Any staged path: nothing is committed, the outcome is
    `RECONCILE-MERGE-NOT-STARTED` (exit 3) and the staged paths follow a
    `STAGED-PATHS` stderr line, one per line. A `RECONCILE-CONFLICT` lists
    its conflicted paths after a `CONFLICT-PATHS` stderr line.
  - Every git child is bounded (`_timeout_for_step`); a child past it prints
    `RECONCILE-GIT-TIMEOUT step=<git subcommand> timeout_s=<n>` on stdout and
    exits 1 (the unexpected-error class). Independent children run
    concurrently (merge-base, the machine-local diff and the staged read), the
    branch name is read from HEAD, not spawned, and a HEAD equal to origin/main
    (read from the ref files) reports ALREADY-CURRENT with no further child.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coordinator_core.ceremony_common.run.contract import DEADLINE_S
from coordinator_core.git import reconcile_manifest
from coordinator_core.git.git_dir import resolve_git_dir
from coordinator_core.git.machine_local_paths import (
    MACHINE_LOCAL_PATHSPEC,
    machine_local_paths,
    machine_local_refusal,
)
from coordinator_core.git.git_state import (
    IndexParseError,
    UnmergedIndexEntryError,
    read_index,
)
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.win_portability import no_console_creationflags


_CONFLICT_LINE = re.compile(
    r"^CONFLICT \([^)]*\): (?:Merge conflict in (?P<merge>.+)"
    r"|(?P<other>.+?) (?:deleted|modified|added|renamed|left)\b.*)$"
)


GIT_STEP_TIMEOUT_S = DEADLINE_S["engine"]
# trap: killing a merge mid-checkout leaves index.lock and a half-written tree, so it gets a far longer bound.
GIT_MERGE_TIMEOUT_S = 120.0


def _timeout_for_step(args: list[str]) -> float:
    return GIT_MERGE_TIMEOUT_S if args[:1] == ["merge"] else GIT_STEP_TIMEOUT_S


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """One git child, bounded by `_timeout_for_step`; raises `subprocess.TimeoutExpired`."""
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=_timeout_for_step(args),
        **no_console_creationflags(),
    )


def _run_together(*calls: list[str]) -> list[subprocess.CompletedProcess | BaseException]:
    """Run independent git children concurrently; each slot holds its result or its exception.

    Wall time is one child, not the sum; the caller reads the slots in its own order.
    """
    def one(args: list[str]) -> subprocess.CompletedProcess | BaseException:
        try:
            return _run(args)
        except BaseException as exc:  # noqa: BLE001 - re-raised by the caller in order
            return exc

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(one, calls))


def _settled(slot: subprocess.CompletedProcess | BaseException) -> subprocess.CompletedProcess:
    if isinstance(slot, BaseException):
        raise slot
    return slot


def _current_branch_or_none() -> str | None:
    """`_current_branch` for the cwd's repo; None when it cannot be read without git."""
    try:
        return _current_branch(Path(show_toplevel() or Path.cwd()))
    except Exception:  # noqa: BLE001 - any unreadable HEAD falls back to the git child
        return None


def _current_branch(repo_root: Path) -> str | None:
    """The branch name from this worktree's HEAD file ("" when detached); None when unreadable."""
    try:
        head = (resolve_git_dir(repo_root) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    if head.startswith(prefix):
        return head[len(prefix):]
    return "" if head and "ref:" not in head else None


def _ref_sha(git_dir: Path, ref: str) -> str | None:
    """The object id a ref names, from loose files then packed-refs, in the worktree
    gitdir and its common dir; None when it cannot be read without git."""
    dirs = [git_dir]
    try:
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        dirs.append((git_dir / common).resolve())
    except OSError:
        pass
    for base in dirs:
        try:
            sha = (base / ref).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if re.fullmatch(r"[0-9a-f]{40,64}", sha):
            return sha
    for base in dirs:
        try:
            packed = (base / "packed-refs").read_text(encoding="utf-8")
        except OSError:
            continue
        for line in packed.splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1] == ref and re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                return parts[0]
    return None


def _head_is_origin_main_or_none() -> bool:
    """True only when HEAD and origin/main provably name the same commit, read without git.

    False means "not proven": the caller asks git."""
    try:
        git_dir = resolve_git_dir(Path(show_toplevel() or Path.cwd()))
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        head_sha = _ref_sha(git_dir, head[5:].strip()) if head.startswith("ref: ") else head
        origin_sha = _ref_sha(git_dir, "refs/remotes/origin/main")
    except Exception:  # noqa: BLE001 - any unreadable ref falls back to the git child
        return False
    return bool(head_sha) and head_sha == origin_sha


def _echo_to_stderr(proc: subprocess.CompletedProcess) -> None:
    if proc.stdout:
        sys.stderr.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)


def _merge_in_progress(repo_root: Path) -> bool:
    """Whether MERGE_HEAD exists in THIS worktree's private gitdir.

    Resolved via `resolve_git_dir` (worktree-private gitdir, spawn-free per
    its own docstring), matching the precedent this plan cites
    (`push_failure_verdict :: _merge_head_present(repo_root)`). A named
    module-level callable, not an inline expression, so AC8's monkeypatch
    has a name in this module's namespace to bind to.
    """
    return (resolve_git_dir(repo_root) / "MERGE_HEAD").exists()


def _index_state(repo_root: Path) -> str:
    """One `read_index(fresh=True)`: "readable", "unmerged" (parsed, a path
    is conflicted) or "unparseable" (split, malformed or unsupported)."""
    try:
        read_index(repo_root, fresh=True)
    except UnmergedIndexEntryError:
        return "unmerged"
    except IndexParseError:
        return "unparseable"
    return "readable"


def _parse_staged(proc: subprocess.CompletedProcess) -> tuple[int, list[str], str]:
    """(returncode, staged paths, stderr) from one `git diff --cached
    --name-only -z`; sees staged deletions, which an index-driven read cannot."""
    paths = [p for p in proc.stdout.split("\0") if p]
    return proc.returncode, paths, proc.stderr


def _print_staged_paths(staged: list[str]) -> None:
    print("STAGED-PATHS", file=sys.stderr)
    for path in staged:
        print(path, file=sys.stderr)


def _conflict_paths(merge_output: str) -> list[str]:
    found: list[str] = []
    for line in merge_output.splitlines():
        match = _CONFLICT_LINE.match(line.strip())
        if match:
            found.append((match.group("merge") or match.group("other")).strip())
    return found


def _classify_failed_merge(merge_in_progress: bool, index_readable: bool) -> str:
    """Discriminate a failed `--no-ff` merge into one of three outcome
    strings, per the Design table
    (docs/plans/2026-09-06-engine-publish-lag-hook-gen-forwarder-regen.md).

    Pure, no I/O -- both probes are resolved by the caller and passed in,
    which is what makes this function's fast, zero-spawn unit test
    possible.

    | merge_in_progress | index_readable | outcome |
    |---|---|---|
    | True  | False (raised) | `RECONCILE-CONFLICT` (unchanged, today's meaning) |
    | True  | True           | `RECONCILE-MERGE-COMMIT-REFUSED` |
    | False | either         | `RECONCILE-MERGE-NOT-STARTED` |

    None of the three strings names a cause -- `RECONCILE-MERGE-COMMIT-
    REFUSED` claims only that the merge applied and reached the commit step
    with no unmerged entry in the index; a hook abort is the known cause and
    may be named in the caller's stderr hint, never here.
    """
    if not merge_in_progress:
        return "RECONCILE-MERGE-NOT-STARTED"
    if index_readable:
        return "RECONCILE-MERGE-COMMIT-REFUSED"
    return "RECONCILE-CONFLICT"


def main(argv: list[str]) -> int:
    """Reconcile with origin/main; a git child past `GIT_STEP_TIMEOUT_S` ends the run
    with a `RECONCILE-GIT-TIMEOUT` line and exit 1 instead of hanging the caller."""
    try:
        return _reconcile(argv)
    except subprocess.TimeoutExpired as exc:
        cmd = list(exc.cmd) if isinstance(exc.cmd, (list, tuple)) else [str(exc.cmd)]
        step = cmd[1] if len(cmd) > 1 else "git"
        print(f"RECONCILE-GIT-TIMEOUT step={step} timeout_s={exc.timeout:g}")
        print(
            f"Reconcile with origin/main stopped: `git {step}` did not finish "
            f"inside {exc.timeout:g}s.",
            file=sys.stderr,
        )
        return 1


def _reconcile(argv: list[str]) -> int:
    try:
        fetch = _run(["fetch", "origin", "main"])
    except FileNotFoundError:
        print("workday-start-step0-reconcile: git not found on PATH", file=sys.stderr)
        return 127
    _echo_to_stderr(fetch)
    if fetch.returncode != 0:
        return fetch.returncode

    current = _current_branch_or_none()
    if current is None:
        show_current = _run(["branch", "--show-current"])
        if show_current.returncode != 0:
            _echo_to_stderr(show_current)
            return show_current.returncode
        current = show_current.stdout.strip()

    if _head_is_origin_main_or_none():
        print(f"ALREADY-CURRENT branch={current}")
        return 0

    is_ancestor_slot, added_slot, staged_slot = _run_together(
        ["merge-base", "--is-ancestor", "origin/main", "HEAD"],
        ["diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM",
         "HEAD...origin/main", "--", MACHINE_LOCAL_PATHSPEC],
        ["diff", "--cached", "--name-only", "-z"],
    )
    is_ancestor = _settled(is_ancestor_slot)
    if is_ancestor.returncode == 0:
        print(f"ALREADY-CURRENT branch={current}")
        return 0

    staged_proc = _settled(staged_slot)
    staged_rc, staged, staged_err = _parse_staged(staged_proc)
    if staged_rc != 0:
        sys.stderr.write(staged_err)
        return staged_rc
    if staged:
        print(f"RECONCILE-MERGE-NOT-STARTED branch={current}")
        print(
            "Reconcile with origin/main's merge never started (staged "
            "paths) — this is not the A/B/C Branch Reconciliation Decision.",
            file=sys.stderr,
        )
        _print_staged_paths(staged)
        return 3

    added = _settled(added_slot)
    if added.returncode == 0:
        hits = machine_local_paths(p for p in added.stdout.split("\0") if p)
        if hits:
            print(f"RECONCILE-MACHINE-LOCAL-REFUSED branch={current}")
            print(machine_local_refusal(hits), file=sys.stderr)
            for path in hits:
                print(path, file=sys.stderr)
            return 3

    ff_env = dict(os.environ)
    ff_env["COORDINATOR_OVERRIDE_BRANCH"] = "1"
    ff_env["COORDINATOR_OVERRIDE_BRANCH_REASON"] = (
        "workday-start step 0 reconcile origin/main (ff)"
    )
    ff_merge = _run(["merge", "--ff-only", "origin/main"], env=ff_env)
    if ff_merge.returncode == 0:
        print(f"RECONCILED-FF branch={current}")
        return 0

    merge_env = dict(os.environ)
    merge_env["COORDINATOR_OVERRIDE_BRANCH"] = "1"
    merge_env["COORDINATOR_OVERRIDE_BRANCH_REASON"] = (
        "workday-start step 0 reconcile origin/main (merge)"
    )
    no_ff_merge = _run(
        [
            "merge",
            "--no-ff",
            "origin/main",
            "-m",
            f"reconcile origin/main into {current} (workday-start)",
        ],
        env=merge_env,
    )
    _echo_to_stderr(no_ff_merge)
    if no_ff_merge.returncode == 0:
        print(f"RECONCILED-MERGE branch={current}")
        return 0

    # Both probes MUST be read strictly before any abort below — `git merge
    # --abort` clears unmerged index entries and removes MERGE_HEAD, and a
    # probe placed after it would read clean every time, inverting the
    # discrimination to "always RECONCILE-MERGE-NOT-STARTED".
    repo_root = Path(show_toplevel() or Path.cwd())
    merge_in_progress = _merge_in_progress(repo_root)
    index_state = _index_state(repo_root)
    outcome = _classify_failed_merge(merge_in_progress, index_state == "readable")

    conflict_paths: list[str] = []
    merge_head = None
    if outcome == "RECONCILE-CONFLICT":
        conflict_paths = _conflict_paths(no_ff_merge.stdout + "\n" + no_ff_merge.stderr)
        merge_head = reconcile_manifest.live_merge_head(repo_root)
    hold_open = bool(conflict_paths) and merge_head is not None

    if hold_open:
        reconcile_manifest.write(
            repo_root, merge_head=merge_head, branch=current, paths=conflict_paths
        )
        outcome = reconcile_manifest.OUTCOME_CONFLICT_OPEN
    else:
        abort = _run(["merge", "--abort"])
        _echo_to_stderr(abort)
    print(f"{outcome} branch={current}")
    if hold_open:
        print(
            "Reconcile with origin/main hit a conflict — the merge is held "
            "open; resolve the CONFLICT-PATHS files (edit only), then run "
            f"`{reconcile_manifest.CONCLUDE_CLI}`. `git merge --abort` backs out.",
            file=sys.stderr,
        )
        print("CONFLICT-PATHS", file=sys.stderr)
        for path in conflict_paths:
            print(path, file=sys.stderr)
    elif outcome == "RECONCILE-CONFLICT":
        print(
            "Reconcile with origin/main hit a conflict — surface A/B/C Branch "
            "Reconciliation Decision.",
            file=sys.stderr,
        )
        if index_state == "unparseable":
            print(
                "The index could not be confirmed readable when this was "
                "classified — on a core.splitIndex box this arm fires for "
                "every failed merge, not only a genuine conflict.",
                file=sys.stderr,
            )
        print("CONFLICT-PATHS", file=sys.stderr)
        for path in conflict_paths:
            print(path, file=sys.stderr)
    elif outcome == "RECONCILE-MERGE-COMMIT-REFUSED":
        print(
            "Reconcile with origin/main applied but the merge commit was "
            "refused (commonly a commit hook) — this is not the A/B/C "
            "Branch Reconciliation Decision.",
            file=sys.stderr,
        )
    else:
        print(
            "Reconcile with origin/main's merge never started (dirty "
            "worktree, unrelated histories, or a bad ref) — this is not "
            "the A/B/C Branch Reconciliation Decision.",
            file=sys.stderr,
        )
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
