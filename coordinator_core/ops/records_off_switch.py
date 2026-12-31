"""Per-repo hold for automatic clean-up, asked by every sweep before it deletes anything.

Two files under `<repo>/.coordinator-local/` hold a repo:

- `records-off.json`: its presence alone; content is not read.
- `scratch-hygiene-trigger.stamp` with a modification time in the future: a pause that ends at that time.

Honoured by every cleaner that starts by itself and deletes inside a repo: the housekeeping scratch sweep, the
emitted-output prune, `fleet.scratch_hygiene` with apply (and its launch at session start), the run-record prune,
the byproduct prune, the repo spaces and clone leftovers of `prune_claude_temp`, `sidecar_reap`'s timed reap, the
session reap at session start and the scratch reap when a run closes.

NOT covered, because one run serves every repo of the box and no single repo can speak for it:

- `prune_claude_temp` outside a repo: Claude's session temp folders, the coordinator temp folders of all repos,
  stall dumps, dead pytest folders and old names in the system temp folder.
- `retention_run`: old transcripts and the cache caps. Its own `.retention-stamp` in the Claude home, dated in the
  future, stops it.
- `run_scratch.sweep`: folders whose owner is dead under `paths.scratch_root` and `paths.build_root`.

Also not covered: git's own packs (`git/pack_deletion_pause.py` pauses those), a test run removing its own temp
folders, and anything a person or session calls by name, `cruft_sweep.run`, `session.reap` and
`reap_stale_sidecars` included.
"""

from __future__ import annotations

import os
import time

MARKER_PARTS = (".coordinator-local", "records-off.json")
PAUSE_PARTS = (".coordinator-local", "scratch-hygiene-trigger.stamp")
# A stamp written a moment ago on a file server whose clock runs ahead is not a pause.
CLOCK_SLACK_SECS = 300


def _lstat(repo_root, parts):
    """The marker's stat, None when it is not there. Raises OSError when it cannot be looked at."""
    try:
        return os.lstat(os.path.join(os.fspath(repo_root), *parts))
    except (FileNotFoundError, NotADirectoryError):
        return None


def hold_reason(repo_root) -> str:
    """`records-off` when the off marker exists in any form, `paused` while a pause runs, `unreadable` when either
    cannot be looked at; empty when the repo is not held."""
    try:
        if _lstat(repo_root, MARKER_PARTS) is not None:
            return "records-off"
        pause = _lstat(repo_root, PAUSE_PARTS)
    except OSError:
        return "unreadable"
    return "paused" if pause is not None and pause.st_mtime > time.time() + CLOCK_SLACK_SECS else ""


def prune_held(repo_root) -> bool:
    return bool(hold_reason(repo_root))


def hold_text(repo_root) -> str:
    """One clause for a reader: what holds the repo's clean-up and when that ends; empty when nothing does."""
    reason = hold_reason(repo_root)
    if not reason:
        return ""
    if reason == "records-off":
        return f"clean-up is off here until {'/'.join(MARKER_PARTS)} is removed"
    try:
        pause = _lstat(repo_root, PAUSE_PARTS) if reason == "paused" else None
        if pause is not None:
            return f"clean-up is paused here until {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(pause.st_mtime))}"
    except (OSError, OverflowError, ValueError):
        pass
    return f"clean-up is held here: {MARKER_PARTS[0]} cannot be read"
