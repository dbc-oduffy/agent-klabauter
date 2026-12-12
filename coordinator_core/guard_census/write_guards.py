"""Write-guard census: one fate per ``coordinator_core/write_guards`` module.

A module registered in ``deny_registry`` (``SUBAGENT_DENY_CLASS``) is ``block``, naming its redirect;
every other module is ``guide``: its deny resolves through ``machine_profile.apply_guard_level``
into one logged advisory and never refuses, and each message names the sanctioned path
(``coordinator-doc-new``, the engine op, the owning session), which is the value kept. The engine
discovers modules by directory scan, so a write guard has no wiring to unpick; a body whose message
names no path is deleted with its tests and pins in the delete pass.
"""

from __future__ import annotations

from coordinator_core import deny_registry
from coordinator_core.guard_census import BLOCK, GUIDE, Row, enumerate_write_guards

_REDIRECT = {
    "guard-doctrine-surface-edits": "route the CLAUDE.md change to the EM, who edits it or sends the owning repo a memo",
    "bump-out-of-repo-tool-write": "send the owning repo a memo, or touch the write-bump marker to clear it",
    "block-drive-root-new-dir-write": "create the directory under the repo or scratch",
    "refuse-session-child-running-custody": "detach the job, or list detached_job_pids that are not session children",
    "nudge-em-code-dispatch": "submit the ask via coordinator-invoke engine_ask.submit, or verify terminal engine-failure recovery",
}

_REGISTERED = {**deny_registry.GUARD_DENY_CLASS, **deny_registry.SUBAGENT_DENY_CLASS}

ROWS = [
    Row(name, BLOCK, _REDIRECT[name]) if name in _REGISTERED else Row(name, GUIDE)
    for name in enumerate_write_guards()
]
