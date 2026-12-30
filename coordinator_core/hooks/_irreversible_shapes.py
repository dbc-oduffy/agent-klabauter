"""The closed list of irreversible shell commands refused when the guards cannot judge them. Stdlib only, apart from
the bash dispatcher, so that its broken import does not take the list along."""

from __future__ import annotations

import re

_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;&|\n]")
_GIT = r"(?:^|\s)git\s+(?:(?:-[cC]\s+\S+|--\S+)\s+)*"
# TRAP: closed list (APM ruling 2026-10-22-bash-dispatch-import-failure-mode). Stdlib only: this
# runs exactly when engine imports are broken, so it must import nothing from bash_guards/ops.
# Do not extend with local, reflog-recoverable commands (reset --hard, rebase): they block the fix.
_IRREVERSIBLE = (
    (re.compile(_GIT + r"push\b"), "git push"),
    (re.compile(r"(?:^|\s)p4\s+(?:-\S+\s+(?:\S+\s+)?)*submit\b", re.I), "p4 submit"),
    (re.compile(r"(?:^|\s)p4\s+(?:-\S+\s+(?:\S+\s+)?)*shelve\b", re.I), "p4 shelve"),
    (re.compile(r"(?:^|\s)gh\s+pr\s+merge\b", re.I), "gh pr merge"),
    (re.compile(r"(?:^|\s)gh\s+release\s+create\b", re.I), "gh release create"),
    (re.compile(_GIT + r"branch\s+(?:\S+\s+)*(?:-D\b|--delete\s+(?:\S+\s+)*--force\b|--force\s+(?:\S+\s+)*--delete\b)"),
     "git branch -D"),
    (re.compile(_GIT + r"stash\s+drop\b"), "git stash drop"),
    (re.compile(_GIT + r"stash\s+clear\b"), "git stash clear"),
)


def _forms(command: str):
    if not isinstance(command, str):
        return
    for segment in _SEGMENT_SPLIT.split(command):
        segment = segment.strip()
        for pattern, name in _IRREVERSIBLE:
            if pattern.search(segment):
                yield name


def _irreversible_on_import_failure(command: str) -> str | None:
    """Name of the irreversible command found in any segment of ``command``, else None."""
    return next(_forms(command), None)
