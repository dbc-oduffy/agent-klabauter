"""coordinator_core.bash_guards._rm_work_elsewhere -- the refusals of a recursive delete whose loss git at the target
does not show: a folder that is no repository and holds one, or a folder of another box, over ssh."""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from coordinator_core.bash_guards import _dc_git_probe, _rm_repo_lookup
from coordinator_core.bash_guards._rewrite_support import _alt_record
from coordinator_core.bash_guards._unborn_scratch_repo import GitRunner, clone_failure, clone_failures
from coordinator_core.bash_guards.destructive_rm_support import _resolves_under_machine_root
from coordinator_core.remote_rm_target import remote_refusal

#: git is asked up to four times for each whose files do not tell; past this many the answer would come too late.
_MOST_ASKED = 8


def rm_deny(text: str, authorize: str) -> Dict[str, Any]:
    return _alt_record(
        "deny", "destructive-rm", text, (), report="the removal you need", authorize=authorize, em_text=text,
    )


def held_deny(folder: str, run_git: GitRunner) -> Optional[Dict[str, Any]]:
    """The refusal for a folder that is no repository and holds one with work that exists nowhere else."""
    if os.path.lexists(folder + "/.git") or _resolves_under_machine_root(folder, "paths.build_root"):
        return None
    held, finished = _rm_repo_lookup.held_repositories(folder)
    looked_at = held[:_MOST_ASKED]
    known = clone_failures(looked_at)
    for repository in looked_at:
        failed = known[repository] if repository in known else clone_failure(repository, run_git)
        if failed:
            return rm_deny(
                "BLOCKED: recursive delete of '%s': the git repository '%s' in it holds work that exists only there "
                "(%s). Delete a named folder inside it instead." % (folder, os.path.basename(repository), ", ".join(failed)),
                "deleting a repository's only copy",
            )
    if len(held) > _MOST_ASKED:
        return rm_deny(
            "BLOCKED: recursive delete of '%s': it holds %d%s git repositories, too many to check for work that exists only "
            "there. Delete them by name, at most %d in one folder." % (folder, len(held), "" if finished else " or more", _MOST_ASKED),
            "deleting many repositories unchecked",
        )
    if not finished:
        _dc_git_probe._records_unread.set(True)
    return None


def remote_deny(cmd: str) -> Optional[Dict[str, Any]]:
    text = remote_refusal(cmd)
    return rm_deny(text, "deleting a protected folder on another box") if text else None
