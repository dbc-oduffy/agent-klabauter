"""Bash-guard census: one fate per roster guard.

Fate rule: ``block`` only for a ``deny_registry`` entry (``GUARD_DENY_CLASS`` or
``SUBAGENT_DENY_CLASS``), each naming its elegant redirect in ``_REDIRECT``. A guard whose only
value is the deny it can no longer issue is ``deleted`` (``_DELETED``: module, tests, dispatch
wiring and pins removed; bash guards are chain-dispatched, so none held a per-guard hooks.json
entry). Every other guard is ``guide``: its deny paths resolve through
``machine_profile.apply_guard_level``, which logs an off-registry deny as one advisory line and
never refuses. Block rows are derived from the registry so a registry shrink (C8) cannot strand a
stale block row.
"""

from __future__ import annotations

from coordinator_core import deny_registry
from coordinator_core.guard_census import BLOCK, DELETED, GUIDE, Row, enumerate_bash_guards

_REDIRECT = {
    "block-push-pr-non-owned-remote": "push to an owned remote, or route the publish to the G-EM",
    "block-empty-source-push": "push an explicit 40-char sha source",
    "block-held-push": "push-hold clear, or push the hold's allow-sha as an explicit refspec",
    "block-perforce-submit": "the p4 review flow; the PM submits",
    "p4-verb-fence": "the read-only p4 verbs",
    "destructive-git-orphan": "a non-destructive ref operation",
    "destructive-rm": "the trash-then-prune op",
    "destructive-git-clean": "git clean -n, then the trash-then-prune op",
    "destructive-git-revert": "git revert of named paths, or restore from a ref",
    "block-stash-destruction": "git stash show; keep the stash",
    "block-worktree-creation": "disjoint file scope on the shared tree",
    "refuse-unrecordable-detached-spawn": "a foreground command, or run_in_background so the harness records it",
    "block-clone-shaped-cruft":"work in the real working tree, or a per-round publish dir deleted after use",
    "block-whole-filesystem-scan": "a scoped search under the repo",
    "guard-recursive-grep-repo-root": "example-retrieval-repo, git grep with a pathspec, or rg over a subpath",
    "guard-self-clone-into-repo": "clone under paths.scratch_root or ~/.coordinator-temp, deleted after use",
    "guard-msys-ps-wait": "a mkdir lock, or a pid checked through the Windows process table",
    "guard-codex-exec-windows-sandbox": "codex exec with -c windows.sandbox=\"unelevated\"",
    "guard-disk-fill": "write under the repo or scratch on a drive with headroom",
    "runaway-find": "a find rooted under the repo with -maxdepth, or project-rag",
    "guard-heavy-command-admission": "the engine's heavy-run admission",
    "block-external-workspace-vcs-write": "the workspace's own owner",
    "block-editor-kill-by-name": "close the editor by pid",
    "deny-kill-by-port-or-tree": "close the process by a pid you started, or by its owner's own stop command",
    "block-drive-root-new-dir-bash-write": "create the directory under the repo or scratch",
    "block-symlink-escape-bash-write": "copy the binary; never write through a symlink",
    "guard-doctrine-surface-bash-write": "route the doctrine change to the EM, who edits it or sends the owning repo a memo",
    "bump-foreign-repo-write": "send the owning repo a memo, or touch the write-bump marker to clear it",
    "block-doctrine-guard-lowering": "ask the operator to run doctrine-guard-break-glass from their own terminal",
    "blanket-git-add": "ceremony.commit_v2 with literal paths",
    "stale-temp-index-base": "rebuild the temp index from current HEAD, or ceremony.commit_v2 with literal paths",
    "check-test-suite-invocation": "a scoped pytest run of named test files, or the EM's scheduled suite leg",
    "guard-subagent-heavy-ue-launch": "return the launch to the EM as a slot leg",
    "block-subagent-destructive-action": "the trash-then-prune op",
    "deny-subagent-engine-fire": "report the submission to the EM; the main EM session fires engine runs itself",
    "guard-uncapped-pytest-plugin": "scoped-pytest --allow <target> -- <pytest args>",
    "guard-ue-automation-nullrhi": "add -nullrhi, or name why the test renders with --render-reason <text>",
    "deploy-dirty-tree": "commit the tree through ceremony.commit_v2, then deploy from the clean commit",
    "validate-commit": "ceremony.commit_v2 with literal paths",
    "stale-write": "Read the file first, then Edit or Write it",
    "block-em-post-fire-product-write": "workflow.revise the live run, or coordinator-invoke engine_ask.submit",
    "xs-lane-shell-write": "coordinator-invoke engine_ask.submit, or workflow.revise the live run",
}

#: Deny-only bodies executed away. The sentinel and grant guards policed a door now owned by the
#: PM allowlist; the resave, handoff and fleet-delegation guards only walled an act.
_DELETED = (
    "block-disarm-marker-sentinel-creation",
    "block-fleet-delegation-creation",
    "block-hand-authored-handoff-creation",
    "block-subagent-findings-reject",
    "block-subagent-grant-acquisition",
    "block-subagent-guard-grant",
    "block-subagent-stash-creation",
    "block-unreal-engine-resave",
)

#: Deny-only bodies still on the roster, each with what blocks its deletion. The delete pass
#: finishes them once the named dependent is cleared.
DENY_ONLY_CANDIDATES = {
    "block-approval-sentinel-creation": "C8-pinned; shares _sentinel_creation_guard",
    "block-noncanonical-branch-creation": "coordinator_core/conservatism/tests/test_declared_directions_hold.py imports it",
    "block-reviewer-bash-outside-allowlist": "ops, git.commit and session identity import its helpers",
    "block-subagent-commit": "dispatch_checks, _dc_commit and em_only_act import its helpers",
    "block-subagent-plan-body-bash-write": "coordinator_core/tests/test_raw_writes_have_a_disposition.py and coordinator/tests/test_run_report_retirement_grep_clean.py name the file",
    "block-topic-branch": "block_push_pr_non_owned_remote imports its helpers",
    "block-worktree-sentinel-creation": "coordinator_core/conservatism/tests/test_declared_directions_hold.py imports it",
}

_REGISTERED = {**deny_registry.GUARD_DENY_CLASS, **deny_registry.SUBAGENT_DENY_CLASS}

ROWS = [
    Row(name, BLOCK, _REDIRECT[name]) if name in _REGISTERED else Row(name, GUIDE)
    for name in enumerate_bash_guards()
] + [Row(name, DELETED) for name in _DELETED]
