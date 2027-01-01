# Guard routes: bash-confinement-deny-1

## gr:blanket-git-add

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: check function check_blanket_git_add
- Override: `COORDINATOR_OVERRIDE_BLANKET_ADD`
- Channels: sentinel-eligible

## gr:block-approval-sentinel-creation

- Bash: `coordinator_core/bash_guards/block_approval_sentinel_creation.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse (Bash) hard-deny guard over Bash-level doctrine-approval-sentinel creation -- EM included.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-clone-shaped-cruft

- Bash: `coordinator_core/bash_guards/block_clone_shaped_cruft.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) guard: a command that copies a repo tree by hand (`git clone` of a local repo, `cp -r`/`robocopy`/`xcopy`/ `Copy-Item -Recurse` of ...
- Override: none found in the module
- Channels: none

## gr:block-dev-repo-sentinel-removal

- Bash: `coordinator_core/bash_guards/block_dev_repo_sentinel_removal.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse (Bash) guard protecting `.coordinator-dev-repo` (the coordinator-content-repo repo-root dev-vs-OSS discriminant) from Bash-level removal or relocation.
- Override: `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL`
- Channels: sentinel-eligible

## gr:block-doctrine-guard-lowering

- Bash: `coordinator_core/bash_guards/block_doctrine_guard_lowering.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse (Bash) hard-deny guard: an agent never changes the doctrine-surface guard level.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-drive-root-new-dir-bash-write

- Bash: `coordinator_core/bash_guards/block_drive_root_new_dir_bash_write.py` (band confinement-deny, fail-open)
- Purpose: hard-deny guard for the Bash and PowerShell surfaces against a command that CREATES a new top-level entry on a drive root or directly below the home dir.
- Override: none found in the module
- Channels: none

## gr:block-editor-kill-by-name

- Bash: `coordinator_core/bash_guards/block_editor_kill_by_name.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny, every session: no name-based kill of Unreal editor processes.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-empty-source-push

- Bash: `coordinator_core/bash_guards/block_empty_source_push.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: a `git push` that can delete a remote branch by accident.
- Override: `COORDINATOR_OVERRIDE_PUSH_DELETE`
- Channels: sentinel-eligible

## gr:block-external-workspace-vcs-write

- Bash: `coordinator_core/bash_guards/block_external_workspace_vcs_write.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: no git history write in or into a registered external workspace.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-held-push

- Bash: `coordinator_core/bash_guards/block_held_push.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: a `git push` to a branch carrying a push hold (`coordinator_core.push_hold`).
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-noncanonical-branch-creation

- Bash: `coordinator_core/bash_guards/block_noncanonical_branch_creation.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash) guard closing the branch-creation-seam gap: a Bash-typed `git checkout -b`/`git checkout -B`/`git switch -c`/`git switch -C`/`git branch ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-perforce-discard

- Native: `crates/agent-klabauter-guards-shell/src/parts/perforce/mod.rs` (Bash and PowerShell; Rust only)
- Purpose: refuses the p4 revert, clean and reconcile -w that throw away unsubmitted work, and an option word that cannot be read.
- Instead: leave the files open, name the changelist in the report, and leave the revert to a person.
- Override: none; no setting lifts it

## gr:block-perforce-submit

- Bash: `coordinator_core/bash_guards/block_perforce_submit.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: no shell command puts a changelist on Perforce from a box under the no-submit policy.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-perforce-take

- Native: `crates/agent-klabauter-guards-shell/src/parts/perforce/mod.rs` (Bash and PowerShell; Rust only)
- Purpose: refuses the p4 sync, flush, resolve, unlock, unshelve -f and forced spec edits that overwrite files or drop workspace state.
- Instead: preview with -n where the verb has one, or leave it to a person.
- Override: none; no setting lifts it

## gr:block-push-pr-non-owned-remote

- Bash: `coordinator_core/bash_guards/block_push_pr_non_owned_remote.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: publish is the line. No shell command pushes to, or opens a pull request against, a remote the box does not own.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-reviewer-bash-outside-allowlist

- Bash: `coordinator_core/bash_guards/block_reviewer_bash_outside_allowlist.py` (band confinement-deny, fail-closed)
- Purpose: Python engine-ification of DoE's retired ``coordinator/hooks/scripts/block-reviewer-bash-outside-allowlist.sh`` PreToolUse(Bash) hook (deleted 2026-07-16, DoE ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-stash-destruction

- Bash: `coordinator_core/bash_guards/block_stash_destruction.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash) hard-deny guard closing the `git stash drop`/`git stash clear` main-loop gap.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-subagent-commit

- Bash: `coordinator_core/bash_guards/block_subagent_commit.py` (band confinement-deny, fail-closed)
- Purpose: subagent-commit enforcement gate (structural teeth for the AC6/AC13 no-self-commit rule).
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-subagent-destructive-action

- Bash: `coordinator_core/bash_guards/block_subagent_destructive_action.py` (band confinement-deny, fail-closed)
- Purpose: Python engine-ification of DoE's retired ``coordinator/hooks/scripts/block-subagent-destructive-action.sh`` PreToolUse hook (deleted 2026-07-16, DoE ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-symlink-escape-bash-write

- Bash: `coordinator_core/bash_guards/block_symlink_escape_bash_write.py` (band confinement-deny, fail-open)
- Purpose: hard-deny guard for the Bash surface against a shell write whose literal target is inside the repo, scratch, build or temp roots but whose effective target, ...
- Override: none found in the module
- Channels: none

## gr:block-whole-filesystem-scan

- Bash: `coordinator_core/bash_guards/block_whole_filesystem_scan.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: no search rooted at a whole filesystem or drive.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:block-worktree-creation

- Bash: `coordinator_core/bash_guards/block_worktree_creation.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash) hard-deny guard closing the fleet-wide structural `git worktree` ban's main-loop gap.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:check-test-suite-invocation

- Bash: `coordinator_core/bash_guards/check_test_suite_invocation.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash) hard-deny guard for **test-breadth invocation authority** (DoE's DR-088, layers 2, 3, 5 and 6 of the six-layer test-breadth ladder).
- Override: `COORDINATOR_OVERRIDE_TEST_SUITE_INVOCATION`
- Channels: sentinel-eligible

## gr:deny-kill-by-port-or-tree

- Bash: `coordinator_core/bash_guards/block_kill_by_port_or_tree.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) deny: no kill chosen by port, name or process tree.
- Override: `COORDINATOR_ALLOW_KILL_BY_PORT_OR_TREE`
- Channels: sentinel-eligible

## gr:deny-subagent-engine-fire

- Bash: `coordinator_core/bash_guards/deny_subagent_engine_fire.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash|PowerShell) hard-deny: a Claude subagent never runs `coordinator-invoke` on a new-run fire op (`engine_ask.submit`, `dispatch.emit`, ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:deploy-dirty-tree

- Bash: `coordinator_core/bash_guards/guard_deploy_dirty_tree.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) deny: a deploy command does not run while the working tree holds uncommitted edits.
- Override: none found in the module
- Channels: none

## gr:destructive-git-clean

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: check function check_destructive_git_clean
- Override: `COORDINATOR_OVERRIDE_GIT_CLEAN`
- Channels: sentinel-eligible

## gr:destructive-git-orphan

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: F0-b (2026-08-05, spawn-count defect): CHECK 1's `rev-parse --verify <target>^{commit}` and `rev-list --count <target>..HEAD` probes ran once PER SEGMENT even ...
- Override: `COORDINATOR_ALLOW_ORPHAN`
- Channels: sentinel-eligible

## gr:destructive-git-revert

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: Returns ``(deny_or_none, advisory_or_none)``.
- Override: `COORDINATOR_OVERRIDE_GIT_REVERT`
- Channels: sentinel-eligible

## gr:destructive-rm

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: F0-b (2026-08-05, spawn-count defect): the per-TARGET loop below resolves `git -C <parent-dir> rev-parse --show-toplevel` (scratch- allowlist probe) and, for a ...
- Override: `COORDINATOR_ALLOW_RM`
- Channels: sentinel-eligible

## gr:guard-codex-exec-windows-sandbox

- Bash: `coordinator_core/bash_guards/guard_codex_exec_windows_sandbox.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) hard-deny, on win32, for a `codex exec` without the per-run unelevated sandbox override.
- Override: `COORDINATOR_ALLOW_CODEX_EXEC_WITHOUT_UNELEVATED_SANDBOX`
- Channels: none

## gr:guard-disk-fill

- Bash: `coordinator_core/bash_guards/guard_disk_fill.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash | PowerShell) guard that denies a bulk write or copy whose declared or estimated output would leave the target volume under ...
- Override: none found in the module
- Channels: none

## gr:guard-doctrine-surface-bash-write

- Bash: `coordinator_core/bash_guards/guard_doctrine_surface_bash_write.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash|PowerShell) hard-deny guard closing the Bash escape from the C7 doctrine admission gate (coordinator-content-repo's ``check-claude-md-size.py``, registered ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:guard-heavy-command-admission

- Bash: `coordinator_core/bash_guards/guard_heavy_command_admission.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse (Bash|PowerShell) hard-deny: a heavy command is admitted by caller identity and measured box capacity only.
- Override: `COORDINATOR_ALLOW_HEAVY_BOX_HOLD`, `COORDINATOR_ALLOW_HEAVY_IDENTITY`, `COORDINATOR_ALLOW_HEAVY_RAM_FLOOR`, `COORDINATOR_ALLOW_HEAVY_SESSION_CAP`
- Channels: sentinel-eligible

## gr:guard-msys-ps-wait

- Bash: `coordinator_core/bash_guards/guard_msys_ps_wait.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash) hard-deny, on win32, for a ps/pgrep/pidof wait loop in Git Bash.
- Override: none found in the module
- Channels: none

## gr:guard-recursive-grep-repo-root

- Bash: `coordinator_core/bash_guards/guard_recursive_grep_repo_root.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) hard-deny for box-degrading recursive searches.
- Override: none found in the module
- Channels: none

## gr:guard-self-clone-into-repo

- Bash: `coordinator_core/bash_guards/guard_self_clone_into_repo.py` (band confinement-deny, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) hard-deny for a `git clone` whose destination lies inside a git work tree.
- Override: none found in the module
- Channels: none

## gr:guard-subagent-heavy-ue-launch

- Bash: `coordinator_core/bash_guards/guard_subagent_heavy_ue_launch.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse (Bash|PowerShell) hard-deny: a dispatched agent never launches an Unreal build or editor, an Electron app or dev server, or (Windows) a 3+ `&` ...
- Override: none found in the module
- Channels: sentinel-eligible

## gr:guard-ue-automation-nullrhi

- Bash: `coordinator_core/bash_guards/guard_ue_automation_nullrhi.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard-deny: an Unreal automation-test launch without `-nullrhi` and without `--render-reason <text>`.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:guard-uncapped-pytest-plugin

- Bash: `coordinator_core/bash_guards/guard_uncapped_pytest_plugin.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) hard deny: a direct ``pytest -p <ad-hoc plugin>`` run carries no process cap.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:no-verify

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: Deny a git invocation carrying a hook-bypass flag.
- Override: `COORDINATOR_OVERRIDE_NO_VERIFY`
- Channels: sentinel-eligible

## gr:p4-verb-fence

- Bash: `coordinator_core/bash_guards/p4_verb_fence.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash/PowerShell) hard-deny guard closing D6 (one p4 verb fence, fail-closed), D7 (git worktree-rewrite deny in a p4 workspace) and S4 (the fence is ...
- Override: none found in the module
- Channels: sentinel-eligible
