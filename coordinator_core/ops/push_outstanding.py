"""coordinator_core.ops.push_outstanding -- decide, at ZERO git
spawns, whether this worktree has anything to push, and reuse
`push_with_retry` for the actual push when it does.

WHY THE RETIRED `workday.drain_pending_push` OP COULD NOT HAVE BEEN REUSED
for this (op gravestoned 2026-08-30, docs/plans/2026-08-30-who-pushes-and-
when.md C2/C8): it acted only on a pending-hold record the post-commit hook
itself wrote when a commit ran under a deferred push mode. A commit routed
through `push_mode=NEVER` never wrote that record, so the drain found
nothing to act on even when the branch was genuinely ahead of its upstream.
This module answers a different question -- "is HEAD ahead of its upstream
tracking ref, right now" -- without depending on any prior commit having
left a marker behind.

THE DECISION COSTS ZERO SPAWNS, by construction:
    1. HEAD's branch name and sha come from
       `coordinator_core.git.git_state.head_branch`/`head_sha` -- both
       in-process reads of `.git/HEAD` (plus the loose ref or
       `packed-refs` for the sha), never a `git` invocation.
    2. The upstream tracking ref's sha is read directly off
       `<common-dir>/refs/remotes/<remote>/<branch>`, falling back to
       `<common-dir>/packed-refs` when no loose ref exists for that
       remote/branch pair (this repo has both forms on disk; a
       loose-only reader passes here and silently misses elsewhere).
       Every configured remote's `refs/remotes/<remote>/` directory is
       tried -- this module does not assume a single remote is named
       "origin".
    3. Shas equal -> nothing outstanding -> returns without pushing, at
       zero spawns.
    4. Shas differ (or no upstream ref exists at all -- see below) ->
       delegates to `push_with_retry(worktree_root, **kwargs)`, which
       resolves the branch itself, consults `push_policy.branch_gate()` as
       a read-only oracle, declines `main` and an unresolvable HEAD, and
       treats a missing remote as a skip rather than a failure. None of
       that is re-implemented here.

THE NO-UPSTREAM CAVEAT: a branch with no upstream tracking ref at all (a
genuine first push on a fresh branch) has no sha to compare against HEAD.
That MUST read as "outstanding, push it" -- never as "nothing to do" --
because the alternative failure mode is silently never publishing a brand
new branch. This module treats "no upstream ref found" as "differs",
falling through to `push_with_retry` exactly as a genuine sha mismatch
would.

An exact outstanding COMMIT COUNT is deliberately not computed here -- it
is only ever needed for reporting, never for this go/no-go decision, and
computing it would cost a spawn (`git rev-list --count`) this module exists
to avoid paying on the hot path. A caller that wants a count spends that
spawn itself, separately.

THE LFS GATE (C1b, AC7b) -- a RANGE-TOUCHES-LFS-PATHS predicate, not a
cadence tier. The tier split ("LFS push only on the slow-cadence surface")
was researched, measured, and ruled against by the PM on 2026-08-25 in
favour of this narrower mechanism -- see
`docs/plans/2026-08-25-push-re-homes-onto-the-cadence-surfaces.md` §
"LFS participates only where LFS is used -- and the tier split is not what
ships". When this module finds something outstanding to push (the branch
above, one sha short of the fast-return), it decides -- in cost order,
taking the cheapest arm that answers -- whether the `upstream_sha..
current_sha` range being pushed touches any LFS-tracked path:

    1. `.gitattributes` declares no `filter=lfs` at all -> nothing in this
       repo can be LFS-tracked. ZERO spawns, a file read.
    2. Otherwise: `git diff --name-only <range>` (one spawn) piped into
       ONE batched `git check-attr filter --stdin` (one spawn) -- never a
       per-path invocation, which pays ~15ms each and destroys the win.
    3. The range touches an LFS-tracked path -> push proceeds exactly as
       `push_with_retry` would run it unmodified, LFS hook and all.
       Correctness first: no ref reaches the remote without its objects,
       ever.

When arm 1 or arm 2 finds nothing LFS-tracked in the range, this module
RECORDS that verdict on the returned `PushOutcome.skipped`
(`push:lfs-range-clean` / `push:lfs-range-touched`) and pushes via
`push_with_retry` UNMODIFIED. It does NOT set `GIT_LFS_SKIP_PUSH`.

Why the env-var arm was removed (EM, 2026-08-25, during execution):

  1. It mutated `os.environ` around a `push_with_retry` call. This engine is
     warm and shared -- the load norm is 50-70 concurrent sessions -- so a
     peer's push overlapping that window would inherit `GIT_LFS_SKIP_PUSH=1`
     and strand objects it knew nothing about. Passing the variable to the
     child instead would need an `env` parameter on `push_with_retry`, which
     lives in `commit_pipeline.py` -- out of this run's scope.
  2. It was redundant. The LFS cost this plan targets is `.git/hooks/pre-push`
     shelling into `git lfs pre-push` (267.2ms / 20 spawns measured), and C1's
     hook gate already removes it at the hook.
  3. Its correctness rested entirely on the predicate below, which shipped a
     Windows CRLF defect that answered "range is clean" for a range carrying a
     genuine LFS object -- the precise input that strands. A mechanism whose
     only safeguard is a predicate that just failed open does not earn the
     strand window the PM ruled against on 2026-08-25.

The predicate itself is kept and is live: it is the AC7b answer, and the hook
is where a future chunk should consume it.

`git lfs ls-files` is deliberately NOT used for this predicate -- measured
at 214.1ms / 16 spawns, it pays the same git-lfs startup cost this
predicate exists to avoid, for no better an answer.

WHY THIS MODULE LIVES OUTSIDE `coordinator_core/ops/ceremony/`, AND WHY
MOVING IT THERE IS BREAK-CLASS (2026-08-26). Directory placement is a
BUDGET declaration here, not a filing convention: `ipc.is_ceremony_method`
resolves ceremony membership as a union of the `ceremony.` method-name
prefix, `_CEREMONY_PACKAGE_ALIASES`, and the owning module living under
`coordinator_core.ops.ceremony.`, and every member is clamped to
`CEREMONY_BUDGET_SECS` (2.0s) -- a one-directional ratchet with no per-op
exception, no env override, and no widening (DR-348).

This op cannot be born inside that ceiling and must not pretend to be.
`push_with_retry` is push -> on reject fetch -> `rebase --onto` -> re-push,
up to `_PUSH_MAX_RETRIES` times; that is one to three genuinely-remote round
trips plus a local rebase. The 2.0s clamp is enforced by `asyncio.wait_for`,
i.e. WALL CLOCK, on a box whose design condition is 50-70 concurrent
sessions -- `coordinator_core/git/run.py` measures a bare `git --version` at
a 2,891ms p95 wall from spawn scheduling alone, which is why local git work
there carries `_SPAWN_SCHEDULING_HEADROOM_SECS` (10.0s) on top of its
process-time budget. A remote leg under a 2.0s wall ceiling therefore fails
on peer load rather than on any property of the push, and DR-349's
`REMOTE_BUDGET_SECS` (30.0s) is the runaway guard that actually fits the
job. Outside the package this op resolves to the global 30s guard,
identically cold and warm.

It shipped in the ceremony package on 2026-08-25 and inherited the 2.0s
ceiling by accident of placement -- it has never been named `ceremony.*`.
The observed cost: a load-order-dependent budget (30.0s in a cold
interpreter, 2.0s once anything had imported `_registry_map`, because the
package signal is the only one it matched and that signal never imports),
and real timeouts at every named push checkpoint on a branch that merely
needed a fetch first -- reported twice on 2026-08-26,
`state/bug-backlog/2026-08-26-push-outstanding-times-out-at-its-own-2s-*`
and `...-push-outstanding-s-budget-is-load-order-*`.

This is NOT the rename bypass `_CEREMONY_PACKAGE_PREFIX` exists to close.
That bypass is silent by construction; this is the diff that signal was
designed to force into the open, and the ceremony budget is untouched by it
-- no widened row, no alias, no exception. The op reaching for a remote is
the fact; where it sits is the honest declaration of that fact.

NO UPSTREAM REF, OR AN UNRESOLVABLE BRANCH/HEAD: exactly the same "cannot
be decided at zero spawns" cases the outstanding-work decision above
already falls through on. This module does not open a second, more
expensive path just to establish a range in those cases -- it pushes
normally, unmodified, deferring entirely to `push_with_retry`/the
installed hook, the same "correctness first" default as arm 3 above.

THE P4 LEG (C3, D4) -- one p4 leg of this op, run behind
`coordinator_core.p4.workspace.is_p4_repo` (D1's marker, zero spawns when
absent) with a function-local import of `coordinator_core.p4.shelve` so a
git-only repo never imports the p4 package at all (C4's isolation
guarantee). It is ADDITIVE, not "instead of" the git leg above: it runs
after the git leg in every case, including the git leg's own zero-spawn
`push:nothing-outstanding` return, EXCEPT when the git leg's outcome
carries `push:no-remote` -- gated on no-remote, never no-upstream, because
no-upstream is also the ordinary first push of a brand-new branch against a
perfectly good remote (see the no-upstream-ref note above); gating on it
would silently never shelve a marker repo's new branches.

The leg's own no-op check -- session meta's `p4_shelved_sha == head_sha` --
runs BEFORE the git leg's zero-spawn no-op return, not after: a marker repo
whose commits were already published by a prior tick, an auto_push, or a
peer's push must still shelve even though the git leg sees nothing
outstanding. Equal means the shelve is already current and the whole leg
returns at zero p4 spawns.

The leg needs `session_id` (optional on this function and the op handler)
to resolve the session's `meta.json` (CL, base sha, prior shelve state) --
absent, it records `push.outstanding.p4:no-session` and spends zero p4
spawns; this is the cadence-surface shape, which calls with no session
identity at all.

Its own telemetry class is `push.outstanding.p4`, a third arm beside
`_ARM_NOOP`/`_ARM_NETWORK` below. The git-only arm (`_ARM_NOOP`/
`_ARM_NETWORK` and the git leg's own decision logic) is untouched by any of
this.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Optional, Sequence, Union

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ipc import register_op
from coordinator_core.git.git_state import head_branch, head_sha
from coordinator_core.git.git_objects import cas_ref, read_ref_loose_or_packed
from coordinator_core.ops.ceremony.push import (
    PUSH_RETRY_BUDGET_SECS,
    _REMOTE_NAME_RE,
    PushOutcome,
    _read_git_config_text,
    _remaining_or_none,
    push_with_retry,
)
from coordinator_core.ops.ceremony.push_ceiling import (
    PUSH_CEILING_MAX_SECS,  # noqa: F401 -- re-exported for the ceiling pin
    _scan as _config_scan,
    gitattributes_declares_lfs_filter,
    resolve_push_ceiling,
)

#: Legacy name `test_push_outstanding.py` imports.
_gitattributes_declares_lfs_filter = gitattributes_declares_lfs_filter
from coordinator_core.git.push_policy import _run_git as _run_git_text, _subprocess
from coordinator_core.push_hold import read_hold
from coordinator_core.session.core import session_dir
from coordinator_core.win_portability import no_console_creationflags

__all__ = ["push_outstanding"]

# ---------------------------------------------------------------------------
# cockpit-contract release publish -- runs after a successful push. Scoped by a
# file only the publishing repo tracks, never a repo-name allowlist, so it is a
# no-op in every other repo.
# ---------------------------------------------------------------------------

CONTRACT_PUBLISH_TIMEOUT_SECS = 300
"""Wall-clock bound for the cockpit-contract publish child. Its failure is
advisory, so expiry takes the same never-block path."""

_COCKPIT_PUBLISH_SCRIPT_RELPATH = Path(".github") / "scripts" / "publish_cockpit_contract.py"
_COCKPIT_SCHEMA_PATH = "coordinator/cockpit-contract/schema"
# git's empty-tree object: the diff base for a branch with no prior remote ref.
_EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _resolve_python_exe() -> str | None:
    """The interpreter `_invoke_cockpit_publish` runs the publish script with."""
    import shutil

    return sys.executable or shutil.which("python3") or shutil.which("python")


def _cockpit_publish_script(repo_root: str) -> Path | None:
    """The publish script if THIS repo tracks it, else None. A single stat, so
    it is cheap enough to run unconditionally."""
    try:
        candidate = Path(repo_root) / _COCKPIT_PUBLISH_SCRIPT_RELPATH
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _schema_touched(repo_root: str, old_remote_sha: str | None, local_sha: str) -> bool:
    """True if the FULL pushed range touched the cockpit-contract schema dir,
    not merely the latest commit."""
    base = old_remote_sha or _EMPTY_TREE_SHA
    out = _run_git_text(
        repo_root,
        ["diff", "--name-only", f"{base}..{local_sha}", "--", _COCKPIT_SCHEMA_PATH],
    )
    return bool(out)


def _invoke_cockpit_publish(
    repo_root: str,
    script: Path,
    *,
    timeout_secs: float = CONTRACT_PUBLISH_TIMEOUT_SECS,
) -> None:
    """Run the publish script at the repo root and let its own gates decide.

    Never raises; a non-zero exit is one stderr line naming the remediation
    command, never a failure of the push.
    """
    python_exe = _resolve_python_exe() or "python3"
    subprocess = _subprocess()
    try:
        result = subprocess.run(
            [python_exe, str(script)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout_secs,
            **no_console_creationflags(),
        )
    except Exception as exc:
        print(
            f"[coordinator] cockpit-contract publish could not be started "
            f"({type(exc).__name__}: {exc}). Run it yourself: "
            "python3 .github/scripts/publish_cockpit_contract.py "
            "(EXPLAIN_ONLY=1 for a dry run).",
            file=sys.stderr,
        )
        return
    if result.returncode != 0:
        print(
            f"[coordinator] cockpit-contract publish declined or failed "
            f"(exit {result.returncode}). Run it yourself: "
            "python3 .github/scripts/publish_cockpit_contract.py "
            "(EXPLAIN_ONLY=1 for a dry run).",
            file=sys.stderr,
        )


def _maybe_publish_cockpit_contract(
    repo_root: str,
    script: Path,
    old_remote_sha: str | None,
    local_sha: str | None,
    *,
    timeout_secs: float = CONTRACT_PUBLISH_TIMEOUT_SECS,
) -> None:
    """Fire the publish script after a successful push if the pushed range
    touched the schema dir. Never raises: the commit is already pushed."""
    try:
        if not local_sha:
            return
        if not _schema_touched(repo_root, old_remote_sha, local_sha):
            return
        _invoke_cockpit_publish(repo_root, script, timeout_secs=timeout_secs)
    except Exception as exc:
        print(
            f"[coordinator] cockpit-contract publish check failed unexpectedly "
            f"({type(exc).__name__}: {exc}). Run it yourself if a schema commit "
            "just landed: python3 .github/scripts/publish_cockpit_contract.py "
            "(EXPLAIN_ONLY=1 for a dry run).",
            file=sys.stderr,
        )


#: C2 -- the wire op name `push.outstanding` is NOT renamed (four DoE-owned
#: surfaces reach it by memo; renaming would break every historical census
#: row instead of separating the two populations under it). Each arm instead
#: gets its OWN telemetry identity, recorded as a sibling row alongside the
#: dispatch chokepoint's own `push.outstanding` row -- 842 `ok` rows measured
#: on the live sink show two populations under one name (479 under 50ms, 363
#: over 500ms), and no percentile computed over that name describes either.
_ARM_NOOP = "push.outstanding.noop"
_ARM_NETWORK = "push.outstanding.network"
#: C3, D4 -- the p4 leg's own telemetry identity, a third arm beside the
#: two above. `_ARM_P4_NO_SESSION` is its own op name (not a shared arm
#: carrying a label) so a session-less cadence call -- the population this
#: exists to make legible -- is distinguishable at the census level from a
#: session-supplied shelve/refusal without parsing `error_kind`.
_ARM_P4 = "push.outstanding.p4"
_ARM_P4_NO_SESSION = "push.outstanding.p4:no-session"


def _record_arm_latency(arm_op: str, t_start: float, root: Path) -> None:
    """Emit one telemetry row identifying which arm of `push_outstanding`
    just ran, at `arm_op` (`_ARM_NOOP`/`_ARM_NETWORK`) -- never the wire op
    name itself. Best-effort and silent on any failure, matching
    `record_op_latency`'s own "never breaks dispatch" contract: a census
    losing one row is acceptable, an outstanding-push decision failing
    because telemetry raised is not.
    """
    try:
        from coordinator_core.telemetry.op_latency import record_op_latency

        record_op_latency(
            op=arm_op,
            t_start=t_start,
            elapsed_ms=(time.time() - t_start) * 1000.0,
            outcome="ok",
            repo_root=root,
        )
    except Exception:
        pass  # best-effort telemetry, silent on any failure -- see this function's own docstring


def _is_p4_repo(root: Path) -> bool:
    """D1's marker check, duplicated from `workspace.is_p4_repo` rather than
    called through it -- importing `coordinator_core.p4.workspace` at all
    imports the `coordinator_core.p4` PACKAGE first (Python always imports
    the parent package before a submodule), landing `coordinator_core.p4` in
    `sys.modules` regardless of what `__init__.py` itself does or does not
    import. That is exactly what C4's isolation test asserts never happens
    for a git-only repo. Review: overengineering-reviewer F1 asked whether
    emptying `p4/__init__.py`'s re-export facade (applied, see that module)
    retires this duplication -- it does not, since the trigger is the
    package-before-submodule import order, not the facade's own eager
    `runner` import; re-verified against `test_git_only_isolation.py`, still
    green, kept as-is. This reads the same key with the same primitive
    `workspace.is_p4_repo` itself uses
    (`resolve_validation_cmd.cs_read_local_md_key`), so the two can never
    disagree, without paying the import."""
    from coordinator_core.resolve_validation_cmd import cs_read_local_md_key

    return cs_read_local_md_key(str(root), "vcs_mirror").strip() == "p4"


def _p4_leg_precheck(root: Path, session_id: Optional[str]) -> Optional[dict]:
    """The p4 leg's zero-spawn phase (C3, D4) -- runs BEFORE the git leg's
    own zero-spawn no-op return, textually and at call time (see the two
    call sites in `push_outstanding` below). Behind `_is_p4_repo` (D1's
    marker, zero spawns when absent); `coordinator_core.p4.workspace` is
    imported here ONLY once the marker is confirmed present, so a git-only
    repo never imports the p4 package at all (C4's isolation guarantee).

    Returns `None` when the deferred, spawn-bearing phase
    (`_p4_leg_execute`) has nothing to do -- not a marker repo, no
    `session_id` (recorded as `push.outstanding.p4:no-session`, zero p4
    spawns), or the shelve is already current (`p4_shelved_sha ==
    head_sha`, zero p4 spawns). A non-`None` return carries the session dir
    and prior state `_p4_leg_execute` needs, so that call does not
    re-derive them.
    """
    if not _is_p4_repo(root):
        return None

    from coordinator_core.p4 import workspace

    # `is None` alone left the
    # function's own no-op contract resting on the op handler's `"" -> None`
    # normalization rather than holding on its own; `session_dir` raises on
    # a falsy-but-not-None id, so a direct `push_outstanding()` caller
    # passing `session_id=""` bypassed this guard.
    if not session_id:
        _record_arm_latency(_ARM_P4_NO_SESSION, time.time(), root)
        return None

    t_start = time.time()
    try:
        sdir = session_dir(session_id, cwd=str(root))
        state = workspace.session_change(sdir)
        current_head = head_sha(root)
    except Exception as exc:  # noqa: BLE001 -- Review: coordinator-code-reviewer F1 --
        # structural isolation to match `_p4_leg_execute`: a raise in any
        # callee here must record on the p4 telemetry arm and return `None`,
        # never propagate into the git leg that runs after this call.
        try:
            from coordinator_core.telemetry.op_latency import record_op_latency

            record_op_latency(
                op=_ARM_P4,
                t_start=t_start,
                elapsed_ms=(time.time() - t_start) * 1000.0,
                outcome="error",
                repo_root=root,
                error_kind=type(exc).__name__,
            )
        except Exception:
            pass  # best-effort telemetry; the outer arm's own record already failed, a nested telemetry error is not fatal
        return None

    if state["p4_shelved_sha"] is not None and state["p4_shelved_sha"] == current_head:
        return None

    return {"sdir": sdir, "state": state}


def _p4_leg_execute(
    pending: Optional[dict], root: Path, session_id: Optional[str], git_skipped_no_remote: bool
) -> None:
    """The p4 leg's spawn-bearing phase (C3, D4) -- additive after the git
    leg in every case EXCEPT `push:no-remote` (gated on no-remote, never
    no-upstream -- see module docstring). `pending` is `None` on any of
    `_p4_leg_precheck`'s zero-spawn short-circuits, in which case this is a
    no-op. Never raises: a classified p4 refusal or an unregistered
    workspace is recorded on the telemetry arm and swallowed here, matching
    `shelve.shelve_outstanding`'s own "never raises into the git leg"
    contract one layer up.
    """
    if pending is None or git_skipped_no_remote:
        return

    t_start = time.time()
    # The
    # package's re-export facade that used to shadow this submodule under
    # `from coordinator_core.p4 import session_change` is gone; a plain
    # submodule import is unambiguous now.
    from coordinator_core.p4 import session_change as p4_session_change
    from coordinator_core.p4 import shelve as p4_shelve
    from coordinator_core.p4 import workspace

    try:
        repo_key = p4_session_change._resolve_repo_key(str(root))
        identity = workspace.identity(repo_key)
        cl = p4_session_change.ensure_session_change(str(root), session_id)
        base_sha = pending["state"]["p4_base_sha"] or head_sha(root)
        outcome = p4_shelve.shelve_outstanding(
            str(root), session_id, pending["sdir"], identity, cl, base_sha
        )
    except Exception as exc:  # noqa: BLE001 -- never raises into the git leg
        try:
            from coordinator_core.telemetry.op_latency import record_op_latency

            record_op_latency(
                op=_ARM_P4,
                t_start=t_start,
                elapsed_ms=(time.time() - t_start) * 1000.0,
                outcome="error",
                repo_root=root,
                error_kind=type(exc).__name__,
            )
        except Exception:
            pass  # best-effort telemetry; the p4 refusal is already classified above, a nested telemetry error is not fatal
        return

    try:
        from coordinator_core.telemetry.op_latency import record_op_latency

        # `restored`/`adopted`/`remint` were built on `ShelveOutcome`
        # explicitly for this call's own telemetry arm; this is that arm.
        record_op_latency(
            op=_ARM_P4,
            t_start=t_start,
            elapsed_ms=(time.time() - t_start) * 1000.0,
            outcome="ok" if outcome.ok else "error",
            repo_root=root,
            error_kind=None if outcome.ok else (outcome.error.kind if outcome.error else None),
            restored=outcome.restored,
            adopted=outcome.adopted,
            remint=outcome.remint,
        )
    except Exception:
        pass  # best-effort telemetry, silent on any failure -- matches the arm's own "never breaks dispatch" contract


#: `.gitattributes`, repo-root only -- this predicate answers "can this
#: repo's push range carry an LFS-tracked path at all", not the precise
#: per-path attribute-chain question `git_native._clean_filter_may_apply`
#: answers elsewhere; a nested `.gitattributes` declaring `filter=lfs`
#: with none at the root is the one case this arm under-detects, and arm 2
#: (a real `check-attr` call against the actual changed paths) is exactly
#: the safety net that catches it -- arm 1 only ever short-circuits to
#: "definitely nothing", never asserts "definitely something".
#: The predicate itself is `push_ceiling.gitattributes_declares_lfs_filter`.


def _run_git(args: Sequence[str], cwd: Path, *, input_data: Optional[str] = None) -> Optional[str]:
    """One `git <args>` spawn, Windows-safe (`CREATE_NO_WINDOW`), returning
    stdout on a zero exit code or `None` on any failure (non-zero exit,
    spawn error, timeout) -- `None` is the caller's single "could not
    establish this, fall back to the safe default" signal, never
    distinguished further, since every caller here treats "could not tell"
    identically to "range touches LFS" (correctness first).

    RUNS IN BYTES MODE DELIBERATELY -- do not "simplify" this back to
    `text=True`. Python's text mode translates "
" to "

" on stdin on
    Windows, so `check-attr filter --stdin` received `asset.bin
`, took the
    CR as part of the filename, and answered `filter: unspecified` for a
    genuinely LFS-tracked path. That made the predicate report "range is
    clean" for a range full of LFS objects -- the one answer it must never
    get wrong. Guarded by
    `test_range_touches_lfs_paths_arm3_lfs_tracked_path_present`.
    """
    from coordinator_core.git.run import run_git

    result = run_git(
        args,
        cwd=str(cwd),
        input=None if input_data is None else input_data.encode("utf-8"),
    )
    if result.timed_out or result.returncode != 0:
        return None
    return result.stdout


def _range_touches_lfs_paths(root: Path, base_sha: str, head_sha_value: str) -> bool:
    """The AC7b predicate, in cost order: `False` only when arm 1 or arm 2
    can affirmatively rule LFS out; `True` on arm 3 (a real LFS-tracked
    path in the range) and on any arm that could not be evaluated
    (`_run_git` returning `None`) -- correctness first, never a silent
    skip on an inconclusive answer."""
    if not gitattributes_declares_lfs_filter(root):
        return False

    diff_range = f"{base_sha}..{head_sha_value}"
    diff_output = _run_git(["diff", "--name-only", diff_range], root)
    if diff_output is None:
        return True
    paths = [line for line in diff_output.splitlines() if line.strip()]
    if not paths:
        return False

    check_output = _run_git(
        ["check-attr", "filter", "--stdin"], root, input_data="\n".join(paths) + "\n"
    )
    if check_output is None:
        return True
    saw_a_verdict = False
    for line in check_output.splitlines():
        line = line.rstrip("\r")
        _, sep, verdict = line.partition(": filter: ")
        if not sep:
            continue
        saw_a_verdict = True
        if verdict.strip() == "lfs":
            return True
    if not saw_a_verdict:
        return True
    return False


def resolve_push_remote(root: Path, branch: str) -> Optional[str]:
    """`branch.<b>.remote`, else the sole configured remote, else `origin`; None if none."""
    text = _read_git_config_text(root)
    configured = _config_scan(text, "branch", branch, "remote")
    if configured:
        return configured
    remotes = _REMOTE_NAME_RE.findall(text)
    if len(remotes) == 1:
        return remotes[0]
    return "origin" if "origin" in remotes else None


def owned_push_remote(repo_root: Path, branch: str) -> "tuple[Optional[str], Optional[str]]":
    """Return (remote_name, None) when the push remote is owned, else (None, why)."""
    from coordinator_core.bash_guards import block_push_pr_non_owned_remote as guard

    remote = resolve_push_remote(repo_root, branch)
    if remote is None:
        return None, "no push remote configured"
    prefixes = guard._configured_prefixes()
    if prefixes is guard._UNREADABLE:
        return None, "remote ownership policy unreadable"
    if prefixes:
        urls = guard._remote_urls(guard._read_config(str(repo_root)), remote)
        if not urls:
            return None, f"remote {remote} has no readable url"
        if any(guard._matches(u, prefixes) for u in urls):
            return None, f"remote {remote} is non-owned"
    return remote, None


def _record_tracking_ref(root: Path, branch: str, landed_sha: Optional[str]) -> None:
    """Point `refs/remotes/<remote>/<branch>` at the landed sha; never raises.

    Trap: a narrow `remote.<r>.fetch` refspec leaves git without a mapping for this
    branch, so a landed push writes no tracking ref and the branch reads ahead
    forever -- on every push, not only the first, so a ref already present but
    behind the landed sha is advanced too (compare-and-swap against what was read).
    A ref already at the landed sha (full refspec) is left alone.
    """
    if not landed_sha:
        return
    try:
        remote = resolve_push_remote(root, branch)
        if remote is None:
            return
        common_dir = resolve_git_common_dir(root)
        ref = f"refs/remotes/{remote}/{branch}"
        current = read_ref_loose_or_packed(common_dir, ref)
        if current != landed_sha:
            cas_ref(common_dir, ref, current, landed_sha)
    except Exception:  # noqa: BLE001 -- advisory bookkeeping must never fail a landed push
        return


def _upstream_sha(repo: Union[str, Path], branch: str) -> Optional[str]:
    """The sha `refs/remotes/<remote>/<branch>` currently points at, for
    whichever configured remote carries that branch, or `None` if no remote
    carries it at all (including: no remotes configured, no `refs/remotes`
    directory yet). Tries every remote's loose ref first, then falls back to
    `packed-refs` for any remote/branch pair not found loose -- matching
    `git_state.head_sha`'s own loose-then-packed fallback shape.
    """
    common_dir = resolve_git_common_dir(repo)
    remotes_dir = common_dir / "refs" / "remotes"

    try:
        remote_dirs = sorted(p.name for p in remotes_dir.iterdir() if p.is_dir())
    except OSError:
        remote_dirs = []

    for remote_name in remote_dirs:
        ref_path = remotes_dir / remote_name / branch
        try:
            content = ref_path.read_text(encoding="utf-8").strip()
        except OSError:
            continue  # per-remote loop; a missing/unreadable packed-ref for this remote is skipped, the next remote is tried
        if content:
            return content

    try:
        packed_text = (common_dir / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return None

    suffix = f"/{branch}"
    for line in packed_text.splitlines():
        if not line or line[0] in "#^":
            continue
        sha, _, ref_name = line.partition(" ")
        if ref_name.startswith("refs/remotes/") and ref_name.endswith(suffix):
            return sha
    return None


def push_outstanding(
    worktree_root: Union[str, Path],
    *,
    allow_protected_branch: bool = False,
    protected_branch_override_reason: Optional[str] = None,
    budget_secs: Optional[float] = None,
    decide_only: bool = False,
    session_id: Optional[str] = None,
    use_streamed_push: bool = False,
) -> PushOutcome:
    """Push `worktree_root`'s current branch iff it is ahead of its own
    upstream tracking ref -- decided at zero git spawns (see module
    docstring), delegating the actual push to `push_with_retry` unmodified.

    `allow_protected_branch`/`protected_branch_override_reason` pass straight
    through to `push_with_retry` -- see that function's own docstring; this
    module adds no new override surface of its own.

    `budget_secs` -- an explicit value (the cadence sweep passes its own) is
    used as given. `None` resolves `resolve_push_ceiling(worktree_root,
    default_secs=PUSH_RETRY_BUDGET_SECS)`: the interactive default unless the
    repo configures or implies a higher ceiling. A resolved ceiling above
    `PUSH_RETRY_BUDGET_SECS` forces `use_streamed_push=True`, so it is always
    bounded by the stall watchdog.

    When HEAD itself is unresolvable (detached, or `.git/HEAD` unreadable),
    or the current branch name cannot be determined, the zero-spawn sha
    comparison cannot be performed -- this falls through to
    `push_with_retry`, which resolves the branch itself and declines with
    `push:branch-unresolvable` exactly as it would for any other caller. No
    outstanding-work decision is silently skipped by returning early here.

    On the outstanding-work path the AC7b range-touches-LFS-paths predicate
    is evaluated and its verdict recorded on `PushOutcome.skipped`
    (`push:lfs-range-clean` / `push:lfs-range-touched`); the push itself
    always runs `push_with_retry` unmodified. See the module docstring for
    why this observes rather than acts. A range with no established upstream
    skips the predicate entirely.

    THE LADDER OWNS ITS OWN DEADLINE (2026-08-26). This call passes
    `budget_secs` (defaulting to `PUSH_RETRY_BUDGET_SECS`, see that
    parameter's own docstring above), so the push/fetch/rebase/re-push
    ladder stops ITSELF between attempts rather than being cut mid-leg by
    `ipc._timeout_for`'s dispatch guard. That guard is wall-clock and does
    not abort server-side execution, so firing it inside a `git push`
    produces an `unconfirmed` push that may still land; the ladder's own
    deadline is checked where the previous push was observed and nothing is
    in flight, so exhaustion reports a decided `failed` instead. The 30s
    dispatch guard remains as the outer backstop, and a breach of IT now
    means a real defect rather than an ordinary slow remote -- see
    `PUSH_RETRY_BUDGET_SECS` for the measurements behind the number.

    PM RULING, 2026-08-25: this call PAYS SYNCHRONOUSLY -- no detach is
    built, and none should be re-proposed without new measurement. The
    basis: post-C1 a push event runs ~146ms / ~9.5 spawns (79.7ms / 3.5 for
    the push itself, plus `push_with_retry`'s 66.4ms / 6 local half),
    falling to ~80ms / ~3.5 once AC4b lands -- comfortable against the
    500ms brightline for a synchronous caller. A detach, measured against
    `auto_push`'s own detached-vs-sync seam (agent-klabauter-59's job-object
    measurement, K=12), costs +130.2ms CPU and +6.8 procs to save 64.1ms of
    ONE session's wall -- under DR-344 (process time, never wall clock) at
    the 50-70-session load norm, that spends CPU everyone shares to buy
    latency only one session notices. Reusing `auto_push._detach_and_run`
    was considered and explicitly retired: it respawns a second Python that
    re-imports the engine to redo work the parent already loaded, which is
    where the +130ms goes. This amends the plan's original "lazy,
    non-blocking" phrasing rather than interpreting it -- the earlier
    justification (that laziness subsumes non-blocking) did not hold, since
    a cadence surface has commits accumulated by definition and the no-op
    case is the rare one; the laziness half survives intact and is free
    (C2, zero spawns).

    `decide_only` (2026-08-31) runs the decision and STOPS -- never reaching
    `push_with_retry`, so nothing is published. It exists because the
    decision half is the only half a change to this repo can move
    (`state/audits/2026-08-27-push-outstanding-breach-is-network-time.md`),
    and until now there was no way to exercise it: measuring or testing the
    decision meant calling the real thing and hoping the tree stayed clean.
    On a SHARED tree that hope is unfounded -- a peer committing mid-run
    turns an instrument into a publisher, and one did (a probe measuring
    this op published a peer's commit on 2026-08-31, harmlessly but not
    intentionally).

    Returns `push:nothing-outstanding` when there is nothing to push, and
    `push:decide-only` when there IS -- carrying the LFS verdict either way,
    since that predicate is part of the decision and costs no network.

    Records NO telemetry arm. A `decide_only` call is an instrument, not an
    invocation, and `_ARM_NOOP`/`_ARM_NETWORK` rows feed the percentiles this
    op is judged on -- letting a measurement harness append to the census it
    is measuring is how a population gets quietly reshaped by whoever
    profiled it most recently.

    `session_id` (C3, D4) -- optional; the p4 leg runs only when it is
    supplied, since it is what resolves the session's `meta.json` (CL, base
    sha, prior shelve state). A `decide_only` call never reaches the p4
    leg either -- same "instrument, not an invocation" rule as above, since
    the leg's `reconcile`/`revert`/`shelve` sequence mutates p4 state.

    `use_streamed_push` (P052-C3, 2026-09-10) -- keyword-only, default
    `False`, forwarded UNCHANGED to `push_with_retry` -- see that
    parameter's own docstring for what it does and does not affect. This
    module makes no decision of its own about it; the outstanding-work
    decision and `budget_secs` handling above are untouched by its value.
    The cadence sweep (`warm.push_cadence._sweep_one`) is the one caller
    that passes `True`.
    """
    root = Path(worktree_root)
    arm_t_start = time.time()

    branch = head_branch(root)
    hold_note = read_hold(root, branch)
    if hold_note is not None:
        return PushOutcome(exit_code=0, skipped=["push:hold", f"push:hold-note:{hold_note}"])

    p4_pending = None if decide_only else _p4_leg_precheck(root, session_id)

    current_sha = head_sha(root) if branch is not None else None
    upstream_sha: Optional[str] = None

    if branch is not None and current_sha is not None:
        upstream_sha = _upstream_sha(root, branch)
        if upstream_sha is not None and upstream_sha == current_sha:
            if not decide_only:
                _record_arm_latency(_ARM_NOOP, arm_t_start, root)
            _p4_leg_execute(p4_pending, root, session_id, git_skipped_no_remote=False)
            return PushOutcome(exit_code=0, skipped=["push:nothing-outstanding"])

    lfs_note: list[str] = []
    if upstream_sha is not None and current_sha is not None:
        if _range_touches_lfs_paths(root, upstream_sha, current_sha):
            lfs_note.append("push:lfs-range-touched")
        else:
            lfs_note.append("push:lfs-range-clean")

    if decide_only:
        return PushOutcome(exit_code=0, skipped=["push:decide-only", *lfs_note])

    if budget_secs is None:
        budget_secs = resolve_push_ceiling(root, default_secs=PUSH_RETRY_BUDGET_SECS)
        if budget_secs > PUSH_RETRY_BUDGET_SECS:
            use_streamed_push = True
    publish_deadline = time.monotonic() + budget_secs
    # `use_streamed_push` is omitted from the call entirely when it is the
    # default `False`, not passed as an explicit `False` -- keeps the
    # delegation kwargs byte-identical to every caller that has not opted
    # in (`push_with_retry`'s own default is `False`), matching this
    # module's "forward unchanged, keyword absent" contract rather than
    # widening the pinned kwargs shape every existing caller already
    # asserts against.
    retry_kwargs = dict(
        allow_protected_branch=allow_protected_branch,
        protected_branch_override_reason=protected_branch_override_reason,
        budget_secs=budget_secs,
    )
    if use_streamed_push:
        retry_kwargs["use_streamed_push"] = use_streamed_push
    outcome = push_with_retry(root, **retry_kwargs)
    if lfs_note:
        outcome.skipped.extend(lfs_note)

    _p4_leg_execute(
        p4_pending, root, session_id, git_skipped_no_remote="push:no-remote" in outcome.skipped
    )

    # Fire the cockpit-contract publish on a genuinely LANDED push -- read
    # from the OUTCOME, never the pre-call sha pair (see module/brief note:
    # `push_with_retry` fetches+rebases on reject, so a pre-call
    # `upstream_sha`/`current_sha` pair can name a base/tip this call never
    # actually landed). `"push" in outcome.acted` is the landed-push
    # predicate (see `PushOutcome.acted`'s own docstring) -- NOT
    # `outcome.pushed_range is not None`: a branch's first push has no
    # upstream tip to range from, so `pushed_range` reads `None` on that
    # landed push too (the explicit-unknown sentinel, not a "didn't land"
    # signal -- see `PushOutcome.pushed_range`'s docstring), and gating on it
    # silently skipped the publish for every schema change whose branch was
    # pushed for the first time.
    if outcome.exit_code == 0 and "push" in outcome.acted:
        if branch is not None:
            _record_tracking_ref(root, branch, outcome.landed_sha)
        cockpit_script = _cockpit_publish_script(str(root))
        publish_budget = _remaining_or_none(publish_deadline)
        # Negative spec: a non-positive remainder means the ladder consumed the
        # whole budget, so there is nothing left to bound the publish WITH --
        # skip it rather than hand `subprocess` a <=0 timeout, which raises
        # `TimeoutExpired` before the child is ever waited on. The publish is
        # advisory and the next cadence tick retries it; starting one it cannot
        # bound is what the remaining-budget clause exists to prevent. C5's
        # cadence budget (6.0s) reaches this far more often than the
        # interactive 12.0s ladder ever did.
        if cockpit_script is not None and publish_budget is not None and publish_budget > 0:
            # `_resolve_pushed_range` (ops/ceremony/push.py) never returns a
            # half-populated range -- both halves or `None, None` -- so a
            # non-`None` `pushed_range` always partitions into two non-empty
            # shas. When it IS `None` (first push, no upstream tip to range
            # from), `outcome.landed_sha` still carries the post-push HEAD
            # unconditionally on every landed push -- pass `old_sha=None`
            # through to `_maybe_publish_cockpit_contract`, whose
            # `_schema_touched` already falls back to diffing against the
            # empty tree in that case (see that function's own docstring).
            if outcome.pushed_range is not None:
                old_sha, _, new_sha = outcome.pushed_range.partition("..")
            else:
                old_sha, new_sha = None, outcome.landed_sha
            if new_sha:
                _maybe_publish_cockpit_contract(
                    str(root),
                    cockpit_script,
                    old_sha,
                    new_sha,
                    timeout_secs=publish_budget,
                )

    _record_arm_latency(_ARM_NETWORK, arm_t_start, root)
    return outcome


# ---------------------------------------------------------------------------
# Registered op handler
# ---------------------------------------------------------------------------


@register_op("push.outstanding")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC 'push.outstanding' handler -- the cadence-surface entry point.

    This is the ONLY way the cadence surfaces reach `push_outstanding()`. Four
    of the six live in the coordinator-content-repo repo and can call agent-klabauter solely through
    the op registry, so an unregistered primitive is unreachable by every
    caller this plan exists to serve.

    Parameters (params dict), all optional:
        allow_protected_branch (bool) -- passed straight through.
        protected_branch_override_reason (str) -- passed straight through.
        decide_only (bool) -- run the decision and stop, publishing nothing
            and recording no telemetry arm. See `push_outstanding`'s own
            docstring; this is how a caller asks "would you push?" without
            a remote moving.
        session_id (str) -- (C3, D4) the calling session's id. The p4 leg
            (marker repos only) runs only when this is present; absent, it
            is recorded as `push.outstanding.p4:no-session` and the leg
            spends zero p4 spawns -- the cadence-surface shape, which calls
            with no session identity at all.

    None of these adds an override surface of its own; see
    `push_with_retry`'s docstring for what they mean and what they still
    refuse.

    repo_root:
        The git common dir (from `_OP_KEY_SCOPE = "common_dir"`). The worktree
        root is derived via `main_worktree_root`, matching every other ceremony
        op rather than re-deriving it here.

    Returns the `PushOutcome` flattened onto the standard envelope, so a caller
    can tell the three zero-exit outcomes apart (landed / no remote / declined
    by policy) from `skipped` without reading the exit code alone -- and can see
    the AC7b LFS range verdict, which rides in `skipped` as
    `push:lfs-range-clean` or `push:lfs-range-touched`.

    Every `PushOutcome` field is carried, not just the zero-exit three. Until
    2026-08-27 this flattened `exit_code`/`acted`/`skipped` only, which made a
    FAILED push indistinguishable from a benign skip: the envelope read
    `{"exit_code": 1, "acted": [], "skipped": ["push:lfs-range-clean"]}`, whose
    sole legible content is an LFS verdict that has nothing to do with the
    failure, while the condensed git diagnostic sat in the discarded `failed`.
    On a box at the 50-70-concurrent-session load norm a reject from a peer's
    concurrent push is the ORDINARY case, so the unreportable path was also the
    common one -- twice in one session it was read as an ordinary no-op.

    `unconfirmed` matters most of the three added lists and is the reason this
    is not cosmetic: it is the "the transport leg may have outlived the killed
    parent, the commit may ALREADY be on the remote" signal
    (`state/bug-backlog/2026-08-19-push-retry-reports-push-failed-on-a-subp-
    4400dc2697d0.yaml`). Dropping it left every op-registry caller -- which is
    all six cadence surfaces, four of them in coordinator-content-repo -- unable to tell a
    definite reject from an indeterminate one, the exact distinction that
    decides whether re-pushing is safe.

    READING THE RESULT -- the discriminator is which LIST is non-empty, never
    `pushed_count`. Every outcome below is reachable; branch in this order:

        unconfirmed non-empty  -> the push's outcome was NEVER OBSERVED. Per
                                  DR-442, `push.outstanding` is declared
                                  `fire_and_forget` (`evidence_class
                                  ("push.outstanding")`): this outcome is not
                                  the caller's to adjudicate. Never re-push
                                  blind -- the next cadence tick re-drives it.
        failed non-empty       -> observed, definite failure. Safe to act on.
        acted == ["push"]      -> landed. `pushed_range`/`pushed_count` describe
                                  what THIS call landed.
        skipped names why      -> `push:nothing-outstanding` (no-op),
                                  `push:landed-by-peer` (a peer's push carried
                                  these commits), `push:ref-contended`,
                                  `push:branch-policy`, `push:no-remote`,
                                  `push:branch-unresolvable`. The
                                  `push:lfs-range-*` verdict rides alongside any
                                  of these and never decides the outcome.

    `pushed_range`/`pushed_count` are `None` on EVERY non-landed outcome -- a
    no-op and an unconfirmed timeout both read `null`, by construction, because
    they are an explicit-unknown pair rather than a status. A caller that
    branches on them cannot tell "nothing to push" from "push unconfirmed", and
    that is not a gap to be closed by widening them: the lists above already
    carry the answer.

    THE INCIDENT (2026-08-30, project-rag-em). A caller read `pushed_range:
    null, pushed_count: null` on both a timeout and a subsequent success, judged
    that both "read as nothing happened", and fell back to `git merge-base
    --is-ancestor` against the remote to tell them apart. That out-of-band check
    was correct but unnecessary -- `unconfirmed` was non-empty on the first and
    empty on the second. The fields were all present and the reading order was
    not, which is why this block exists rather than a shape change.

    An `unconfirmed` outcome is fire-and-forget telemetry (DR-442): the push
    may have landed after the parent was killed, but that is not observed
    evidence for this caller to act on, and it is not the caller's to
    adjudicate by hand -- never re-push blind, and never inspect the remote's
    own state to decide instead. The next cadence tick re-drives it on its
    own.

    Negative-spec: does NOT collapse `failed`/`unconfirmed` into one key or
    synthesize a summary string from them -- they are mutually exclusive by
    `PushOutcome`'s own contract and a caller must be able to branch on which
    one is populated.
    """
    if repo_root is None:
        return {
            "exit_code": 1,
            "error": (
                "push.outstanding: repo_root arg is None -- common_dir not supplied by "
                "engine (check _OP_KEY_SCOPE = 'common_dir')"
            ),
        }

    worktree_root = main_worktree_root(Path(repo_root))

    outcome = push_outstanding(
        worktree_root,
        allow_protected_branch=bool(params.get("allow_protected_branch") or False),
        protected_branch_override_reason=(
            params.get("protected_branch_override_reason") or None
        ),
        decide_only=bool(params.get("decide_only") or False),
        session_id=params.get("session_id") or None,
    )

    return {
        "exit_code": outcome.exit_code,
        "acted": list(outcome.acted),
        "skipped": list(outcome.skipped),
        "failed": list(outcome.failed),
        "unconfirmed": list(outcome.unconfirmed),
        "message": outcome.message,
        "pushed_range": outcome.pushed_range,
        "pushed_count": outcome.pushed_count,
    }
