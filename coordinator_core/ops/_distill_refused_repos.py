"""
coordinator_core.ops._distill_refused_repos — the repos /distill must never touch on this machine.

Purpose: read machine-local `distill.refused_repos` and refuse a path belonging to a listed folder.
The key absent, or no machine-local CLI on the box, lists nothing. A key that is blank, that the
reader cannot answer, or that names something other than an existing folder refuses the call.

Negative-spec: never reads the registry files itself: an array entry may be `${repos.<key>}`, which
only the CLI expands, and a broken registry must refuse, not read as an empty list.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from pathlib import Path

from coordinator_core._settings_home import resolve_machine_local_cli
from coordinator_core.win_portability import no_console_creationflags

REFUSED_REPOS_KEY = "distill.refused_repos"
_READ_TIMEOUT_SECS = 10.0

_Identity = tuple[int, int]


class RefusedRepoError(ValueError):
    """The refused-repo list cannot be read, or a path belongs to a repo on it."""


def refused_repos() -> list[Path]:
    """The listed folders. Raises RefusedRepoError when the list cannot be read or used."""
    cli = resolve_machine_local_cli()
    if cli is None:
        return []
    try:
        done = subprocess.run(
            [cli, "get", REFUSED_REPOS_KEY],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_READ_TIMEOUT_SECS,
            **no_console_creationflags(),
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise RefusedRepoError(f"cannot read {REFUSED_REPOS_KEY}: {exc}") from exc
    # trap: a crashed reader exits 1 too, so absence needs the reader's own words as well.
    absent = (f"key '{REFUSED_REPOS_KEY}' not found", f"key '{REFUSED_REPOS_KEY}' is declared but not set")
    if done.returncode == 1 and any(words in done.stderr for words in absent):
        return []
    if done.returncode != 0:
        raise RefusedRepoError(
            f"machine-local get {REFUSED_REPOS_KEY} exited {done.returncode}: {done.stderr.strip()}"
        )
    entries = done.stdout.splitlines()
    if not done.stdout.strip():
        raise RefusedRepoError(f"{REFUSED_REPOS_KEY} is set but names no repo; remove the key to list none")
    for entry in entries:
        if not os.path.isabs(entry) or not os.path.isdir(entry):
            raise RefusedRepoError(f"{REFUSED_REPOS_KEY} entry {entry!r} is not an absolute path to a folder")
    return [Path(entry) for entry in entries]


def _identity(path: Path) -> _Identity | None:
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino)


def require_not_refused(paths: Iterable[Path]) -> None:
    """Raise RefusedRepoError when a path, links resolved, is a listed folder or lies under one.

    Folders are compared by identity, so another spelling or case of a listed folder is refused.
    """
    listed = {_identity(root): root for root in refused_repos()}
    if None in listed:
        raise RefusedRepoError(f"{REFUSED_REPOS_KEY} entry {str(listed[None])!r} cannot be read")
    if not listed:
        return
    seen: set[Path] = set()
    for path in paths:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise RefusedRepoError(f"{path} cannot be resolved: {exc}") from exc
        for folder in (resolved, *resolved.parents):
            if folder in seen:
                break
            seen.add(folder)
            hit = listed.get(_identity(folder))
            if hit is not None:
                raise RefusedRepoError(f"{path} belongs to {hit}, listed on machine-local {REFUSED_REPOS_KEY}")
