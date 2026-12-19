"""Every path a repo's history deleted under a set of pathspecs, read once and extended from its last tip.

`deleted_paths` answers `git log --format= --name-only --no-renames --diff-filter=D -- <specs>` from a
per-(repo, specs) cache file holding the head it covers and the paths found. A cache at the asked head
is returned as is; a cache at an ancestor of the head costs one log over `<cached>..<head>`, unioned in;
anything else is a full walk from the head. A failed git call returns the empty set and writes no cache,
so an unprovable removal is never taken.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Optional

#: Bump when the cache file's shape or the walk's meaning changes; a cache of another version is ignored.
FORMAT_VERSION = 1

_LOG_ARGS = ("log", "--format=", "--name-only", "--no-renames", "--diff-filter=D")

GitCapture = Callable[..., Optional[str]]


def _cache_file(cache_dir: Path, repo: Path, specs: "list[str]") -> Path:
    ident = json.dumps([Path(repo).resolve().as_posix(), specs, FORMAT_VERSION])
    return Path(cache_dir) / f"deleted-history-{hashlib.sha256(ident.encode('utf-8')).hexdigest()[:32]}.json"


def _read_cache(path: Path) -> "Optional[tuple[str, frozenset[str]]]":
    """The (head, paths) a cache file holds, or None when it is absent, unreadable or of another version."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        head, paths = data["head"], data["paths"]
        if data["version"] != FORMAT_VERSION or not isinstance(head, str) or not head:
            return None
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return head, frozenset(paths)


def _write_cache(path: Path, head: str, paths: "frozenset[str]") -> None:
    """Atomically replace the cache file; a cache that cannot be written costs only the next round's walk."""
    tmp_name = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": FORMAT_VERSION, "head": head, "paths": sorted(paths)}, handle)
        os.replace(tmp_name, path)
    except OSError:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _log(git_capture: GitCapture, repo: Path, rev: str, specs: "list[str]") -> "Optional[frozenset[str]]":
    out = git_capture(repo, *_LOG_ARGS, rev, "--", *specs)
    if out is None:
        return None
    return frozenset(line for line in out.splitlines() if line)


def deleted_paths(
    repo: Path,
    specs: "Iterable[str]",
    *,
    head: str,
    git_capture: GitCapture,
    cache_dir: Path,
) -> "frozenset[str]":
    """The toplevel-relative POSIX paths `repo`'s history up to `head` deleted under `specs`.

    `git_capture(path, *args)` runs `git -C <path> <args>` and returns stdout, `""` for empty output, or
    None on a non-zero exit. A cached walk is extended from its tip when that tip is an ancestor of `head`;
    since a deletion in history stays in history the set only grows. After a merge that kept one side,
    git prunes the discarded side from a fresh walk, so the extended set may hold more than a full walk;
    each extra path is still a real deletion in this repo's history. A failed git call returns the empty
    set and leaves the cache as it was."""
    spec_list = sorted(set(specs))
    if not spec_list:
        return frozenset()
    cache_path = _cache_file(cache_dir, repo, spec_list)
    cached = _read_cache(cache_path)
    if cached is not None and cached[0] == head:
        return cached[1]
    if cached is not None:
        ancestor = git_capture(repo, "merge-base", "--is-ancestor", cached[0], head)
        if ancestor is not None:
            added = _log(git_capture, repo, f"{cached[0]}..{head}", spec_list)
            if added is None:
                return frozenset()
            paths = cached[1] | added
            _write_cache(cache_path, head, paths)
            return paths
    paths_full = _log(git_capture, repo, head, spec_list)
    if paths_full is None:
        return frozenset()
    _write_cache(cache_path, head, paths_full)
    return paths_full
