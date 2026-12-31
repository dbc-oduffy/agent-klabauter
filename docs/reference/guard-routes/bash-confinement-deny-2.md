# Guard routes: bash-confinement-deny-2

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
