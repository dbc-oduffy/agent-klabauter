# Guard routes: bash-confinement-deny-2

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

## gr:refuse-unrecordable-detached-spawn

- Bash: `coordinator_core/bash_guards/refuse_unrecordable_detached_spawn.py` (band confinement-deny, fail-closed)
- Purpose: PreToolUse(Bash, PowerShell) deny: no detached launch whose command the spawn ledger cannot name.
- Override: none found in the module
- Channels: sentinel-eligible

## gr:runaway-find

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: check function check_runaway_find
- Override: `COORDINATOR_ALLOW_FIND_ROOT`
- Channels: sentinel-eligible

## gr:stale-temp-index-base

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: check function _check_stale_temp_index_base
- Override: none found in the module
- Channels: sentinel-eligible

## gr:stale-write

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band confinement-deny, fail-closed)
- Purpose: ``check_stale_write``, the deny leg for a whole-file write over content this session never read, and its shape-candidate and worker-claim helpers.
- Override: `COORDINATOR_OVERRIDE_STALE_WRITE`
- Channels: sentinel-eligible
