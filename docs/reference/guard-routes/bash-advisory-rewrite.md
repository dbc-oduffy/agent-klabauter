# Guard routes: bash-advisory-rewrite

## gr:background-publish

- Bash: `coordinator_core/bash_guards/guard_background_publish.py` (band advisory-rewrite, fail-open)
- Purpose: runs a publish round (`percolate-round`, `percolate-push`, `coordinator-publish`, `publish.py`) as a background task, prompt-free.
- Override: none found in the module
- Channels: none

## gr:background-suite-mutex

- Bash: `coordinator_core/bash_guards/guard_background_suite_mutex.py` (band advisory-rewrite, fail-open)
- Purpose: runs a `with-suite-mutex` call (a run or `--wait`) and any non-scoped heavy-class command as a background task, prompt-free.
- Override: none found in the module
- Channels: none

## gr:block-dev-repo-sentinel-removal-advisory

- Bash: `coordinator_core/bash_guards/block_dev_repo_sentinel_removal.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse (Bash) guard protecting `.coordinator-dev-repo` (the coordinator-content-repo repo-root dev-vs-OSS discriminant) from Bash-level removal or relocation.
- Override: `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL`
- Channels: none

## gr:block-em-post-fire-product-write

- Bash: `coordinator_core/bash_guards/guard_em_post_fire_shell_write.py` (band advisory-rewrite, fail-open)
- Purpose: Denies a Bash write to a product path a live Workflow run owns, for the EM session that fired it.
- Override: none found in the module
- Channels: none

## gr:block-illegal-filename

- Bash: `coordinator_core/bash_guards/block_illegal_filename.py` (band advisory-rewrite, fail-open)
- Write: `coordinator_core/write_guards/block_illegal_filename.py`
- Purpose: advisory guard.
- Override: `COORDINATOR_OVERRIDE_ILLEGAL_FILENAME`
- Channels: none

## gr:bump-foreign-repo-write

- Bash: `coordinator_core/bash_guards/bump_foreign_repo_write.py` (band advisory-rewrite, fail-open)
- Purpose: the Bash-surface CROSS-REPO write-confinement speed bump (C4): a well-meaning session commits or writes into a git repo other than its own, and nothing today ...
- Override: none found in the module
- Channels: sentinel-eligible, EM-grantable

## gr:bump-outside-repo-write

- Bash: `coordinator_core/bash_guards/bump_outside_repo_write.py` (band advisory-rewrite, fail-open)
- Purpose: the Bash-surface OUTSIDE-REPO write-confinement speed bump (C5): a well-meaning session writes somewhere that resolves under NO git root at all -- a throwaway ...
- Override: none found in the module
- Channels: sentinel-eligible, EM-grantable

## gr:cat-heredoc-write-advise

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16 shape 4 -- `cat > FILE <<'EOF' ... EOF` writes a file via a subprocess heredoc. Advisory only, for the same reason as the sed check above -- but the fact ...
- Override: `COORDINATOR_ALLOW_CAT_HEREDOC`
- Channels: none

## gr:check-raw-pid-liveness

- Bash: `coordinator_core/bash_guards/check_raw_pid_liveness.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash) hard-deny guard closing the RAW-PID-LIVENESS tripwire's own long-standing "forthcoming" mechanical-enforcement tier (DoE ``coordinator-content-repo ...
- Override: `COORDINATOR_OVERRIDE_RAW_PID_LIVENESS`
- Channels: none

## gr:destructive-git-revert-advisory

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: Returns ``(deny_or_none, advisory_or_none)``.
- Override: `COORDINATOR_OVERRIDE_GIT_REVERT`
- Channels: none

## gr:find-exec-rewrite

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16 shape 1 (flagship) -- `find ... -exec <binary> {} ;` forks ONE CHILD PROCESS PER MATCH, which is the exact mechanism behind the founding incident's ...
- Override: `COORDINATOR_ALLOW_FIND_EXEC`
- Channels: none

## gr:git-commit-safe-commit-advise

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16 shape 5 -- a `git commit` that names NO scope advised toward the ratified scoped-commit default. (Function name predates the offer correction below and ...
- Override: `COORDINATOR_ALLOW_GIT_COMMIT_AMEND`, `COORDINATOR_ALLOW_GIT_COMMIT_BARE`, `COORDINATOR_ALLOW_GIT_COMMIT_SCOPE_SWEEP`
- Channels: none

## gr:git-no-optional-locks

- Bash: `coordinator_core/bash_guards/guard_no_optional_locks.py` (band advisory-rewrite, fail-open)
- Purpose: auto-rewrites a lock-acquiring ``git status``/``git diff`` invocation to its behavior- preserving ``git --no-optional-locks``-flagged equivalent, prompt-free.
- Override: `COORDINATOR_ALLOW_OPTIONAL_LOCKS`
- Channels: none

## gr:grep-via-bash-guard

- Bash: `coordinator_core/bash_guards/guard_grep_via_bash.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash) advisory-only guard for the GREP_VIA_BASH shape (BX-6, docs/plans/2026-07-29-windows-viability-stop-the-spawn-storms.md, the 50.9%-of-forks ...
- Override: `COORDINATOR_OVERRIDE_GREP_VIA_BASH_GUARD`
- Channels: none

## gr:grep-via-bash-rewrite

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16 shape 2 -- `grep`-via-Bash (50.9% of measured forks, the single largest shape). Auto-rewrites a "substitutable residue" grep invocation (see ...
- Override: `COORDINATOR_ALLOW_GREP_VIA_BASH`
- Channels: none

## gr:head-tail-plumbing-rewrite

- Bash: `coordinator_core/bash_guards/_dialect.py` (band advisory-rewrite, fail-open)
- Purpose: ``check_head_tail_plumbing_rewrite`` (BX-16 shape 7 -- MULTI_PROBE_BANNER's sibling gap for HEAD_TAIL_PLUMBING), extracted out of ``dispatch_checks.py``.
- Override: `COORDINATOR_ALLOW_HEAD_TAIL_PLUMBING`
- Channels: none

## gr:headless-claude-plugin-dir

- Bash: `coordinator_core/bash_guards/guard_headless_claude_plugin_dir.py` (band advisory-rewrite, fail-open)
- Purpose: ``check_headless_claude_plugin_dir``: a headless ``claude -p`` / ``--print`` / ``--bg`` launch that carries no ``--plugin-dir`` is rewritten to carry the ...
- Override: none found in the module
- Channels: none

## gr:heredoc-repo-write-advise

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16-family sibling of `check_cat_heredoc_write_advise`, for the write a scriptable-interpreter heredoc performs (`python3 - <<'PY' ... PY`, a generator, a ...
- Override: `COORDINATOR_ALLOW_HEREDOC_REPO_WRITE`
- Channels: none

## gr:inprocess-search

- Bash: `coordinator_core/bash_guards/guard_inprocess_search.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash) seam that ANSWERS a grep-shaped command instead of letting it spawn one.
- Override: `COORDINATOR_DISABLE_INPROCESS_SEARCH`
- Channels: none

## gr:move-from-inside-cwd

- Bash: `coordinator_core/bash_guards/guard_move_from_inside_cwd.py` (band advisory-rewrite, fail-open)
- Purpose: ``check_move_from_inside_cwd``: denies, before any segment runs, a command that moves or removes (``mv``/``rm``/``rmdir`` in Bash; ...
- Override: none found in the module
- Channels: none

## gr:multiprobe-banner-rewrite

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: BX-16 shape 6: rewrite a multi-probe session-facts banner chain to one `python3 -c` process, or None. Body lives in `multiprobe_banner_rewrite`.
- Override: `COORDINATOR_ALLOW_MULTIPROBE_BANNER`
- Channels: none

## gr:offer-git-c

- Bash: `coordinator_core/bash_guards/guard_offer_git_c.py` (band advisory-rewrite, fail-open)
- Purpose: Guard that rewrites a `cd <dir> && git ...` prefix into `git -C <dir> ...`.
- Override: `COORDINATOR_ALLOW_CD_PREFIX`
- Channels: none

## gr:offer-invoke-params-stdin

- Bash: `coordinator_core/bash_guards/guard_offer_invoke_params_stdin.py` (band advisory-rewrite, fail-open)
- Purpose: ``check_offer_invoke_params_stdin``: rewrite a ``coordinator_core.invoke`` call that carries its params payload as an inline shell-quoted argv token into the ...
- Override: `COORDINATOR_ALLOW_INVOKE_ARGV_PARAMS`
- Channels: none

## gr:piped-pytest-exit-advisory

- Bash: `coordinator_core/bash_guards/guard_piped_pytest_exit.py` (band advisory-rewrite, fail-open)
- Purpose: ``check_piped_pytest_exit``: advisory (never a deny) when a command pipes ``pytest`` into ``tail``/``head``/``grep`` (PowerShell: ``Select-Object``/ ...
- Override: none found in the module
- Channels: none

## gr:powershell-via-bash-guard

- Bash: `coordinator_core/bash_guards/guard_powershell_via_bash.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash) advisory-only guard for the POWERSHELL-VIA-BASH-DOUBLE-QUOTE shape: the Bash tool invoking ``powershell.exe``/``powershell``/``pwsh`` with an ...
- Override: `COORDINATOR_OVERRIDE_POWERSHELL_VIA_BASH_GUARD`
- Channels: none

## gr:reap-stale-git-lock

- Bash: `coordinator_core/bash_guards/guard_reap_stale_git_lock.py` (band advisory-rewrite, fail-open)
- Purpose: stat-gated pre-op self-heal for an orphaned ``.git/index.lock`` (and its sibling ``next-index-*.lock`` / ``objects/maintenance.lock``) on the raw ``git`` ...
- Override: none found in the module
- Channels: none

## gr:rewrite-repo-root-search

- Bash: `coordinator_core/bash_guards/rewrite_repo_root_search.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash, PowerShell) ADVISORY_REWRITE leg: a recursive search rooted at a repo root (the target, `.` when none, holds `.git`) is rewritten to `git ...
- Override: none found in the module
- Channels: none

## gr:stash-apply-verification-advisory

- Bash: `coordinator_core/bash_guards/block_stash_destruction.py` (band advisory-rewrite, fail-open)
- Purpose: PreToolUse(Bash) hard-deny guard closing the `git stash drop`/`git stash clear` main-loop gap.
- Override: none found in the module
- Channels: none

## gr:trailing-background-ampersand

- Bash: `coordinator_core/bash_guards/guard_trailing_background_ampersand.py` (band advisory-rewrite, fail-open)
- Purpose: Advisory for a foreground Bash call whose command ends in a job-control `&`.
- Override: `COORDINATOR_ALLOW_TRAILING_AMPERSAND`
- Channels: none

## gr:validate-commit

- Bash: `coordinator_core/bash_guards/dispatch_checks.py` (band advisory-rewrite, fail-open)
- Purpose: in-process Python ports of Checks 9-11 of ``check_validate_commit`` (coordinator_core.bash_guards. dispatch_checks), which previously delegated to bash scripts ...
- Override: `COORDINATOR_OVERRIDE_CLAUDEMD_BUDGET`, `COORDINATOR_OVERRIDE_PATHSPEC_DIVERGENCE`, `COORDINATOR_OVERRIDE_REGISTRATION_QUAD`, `COORDINATOR_OVERRIDE_TRAILER_DEMOTED_TO_BODY`, `COORDINATOR_OVERRIDE_UNDECLARED_DELETION`, `COORDINATOR_SCOPE_STRICT_OFF`
- Channels: none
