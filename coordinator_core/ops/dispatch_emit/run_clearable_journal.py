"""Which edits in a run's ``own-edits.jsonl`` are in the working tree and not in HEAD.

Reads the journal and HEAD's objects in process: no git process, no index read, and git's ignore rules play
no part. Paths outside the repo and under ``.coordinator-local/`` are left out.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from pathlib import Path
from typing import Iterable, NamedTuple, Optional

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import read_tree_spine
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.write_guards._case_fold_path import (
    _lexical_repo_relative,
    repo_relative,
    strip_extended_length_prefix,
)

_TREE_MODE = 0o40000
_EXCLUDED_PREFIX = ".coordinator-local/"
_DRIVE = re.compile(r"^[A-Za-z]:/")


class JournalResult(NamedTuple):
    """One run's journal: ``state`` is ``absent`` (none, or empty), ``bad`` (unreadable, or a line that does
    not parse) or ``read``; ``paths`` are the sorted repo-relative paths holding an uncommitted edit, taken
    from every line that parsed."""

    state: str
    paths: tuple


class _Differs:
    """LF bytes of a path whose tree file differs from HEAD's blob."""

    def __init__(self, tree: bytes, head: bytes) -> None:
        self.tree = tree
        self.head = head
        self.tree_lines = frozenset(tree.split(b"\n"))
        self.head_lines = frozenset(head.split(b"\n"))


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _text(value: str) -> bytes:
    return _lf(value.encode("utf-8", "surrogatepass"))


def _repo_rel(raw: str, root: str) -> Optional[str]:
    """Collapsed repo-relative posix form of a journal path, or None when it leaves the repo."""
    path = strip_extended_length_prefix(raw.replace("\\", "/"))
    drive = bool(_DRIVE.match(path))
    if drive or path.startswith("/"):
        rel = _lexical_repo_relative(path, root)
        # realpath of a drive-letter path off Windows resolves it against the cwd.
        if rel is None and not (drive and os.name != "nt"):
            rel = repo_relative(path, root)
        if rel is None:
            return None
        path = rel.lstrip("/")
    path = posixpath.normpath(path)
    if path in (".", "..") or path.startswith(("../", "/")):
        return None
    return path


def _holds(entry: dict, found: _Differs) -> bool:
    new = _text(entry["new"])
    edit = entry["kind"] == own_edit_journal.KIND_EDIT
    old = _text(entry["old"]) if edit else b""
    if not edit:
        if found.tree == new:
            return True
    else:
        if new and found.tree.count(new) > found.head.count(new):
            return True
        if old and old != new and new in old and found.head.count(old) > found.tree.count(old):
            return True
    lines = new.split(b"\n")
    old_lines = set(old.split(b"\n"))
    for i, line in enumerate(lines):
        if not line.strip() or line in old_lines:
            continue
        # An edit can start and end mid-line.
        partial = edit and i in (0, len(lines) - 1)
        tree, head = (found.tree, found.head) if partial else (found.tree_lines, found.head_lines)
        if line in tree and line not in head:
            return True
    return False


class JournalCheck:
    """Answers, for the runs of one ``clearable_runs`` call, which journaled edits are still uncommitted.
    Caches HEAD directories, spellings and file answers, so an instance must not outlive the call."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._common_dir: Optional[Path] = None
        self._head_dirs: dict = {}
        self._listings: dict = {}
        self._spellings: dict = {}
        self._files: dict = {}

    def read(self, folders: Iterable[Path]) -> JournalResult:
        """Read ``own-edits.jsonl`` in each distinct folder of one run."""
        bad = seen = False
        entries: list = []
        for folder in dict.fromkeys(Path(f) for f in folders):
            try:
                data = own_edit_journal.journal_path(folder).read_bytes()
            except FileNotFoundError:
                continue
            except OSError:
                bad = True
                continue
            # Split on LF only: a good line can hold U+2028 or U+0085.
            for line in data.split(b"\n"):
                if not line.strip():
                    continue
                seen = True
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    bad = True
                    continue
                if not own_edit_journal._valid(record) or not record["path"] or "\0" in record["path"]:
                    bad = True
                    continue
                entries.append(record)
        held = set()
        for entry in entries:
            rel = self._spelled(entry["path"])
            if rel is None or rel in held:
                continue
            found = self._file(rel)
            if found is True or (isinstance(found, _Differs) and _holds(entry, found)):
                held.add(rel)
        state = "bad" if bad else "read" if seen else "absent"
        return JournalResult(state, tuple(sorted(held)))

    def _spelled(self, raw: str) -> Optional[str]:
        if raw not in self._spellings:
            rel = _repo_rel(raw, str(self._root))
            if rel is not None and self._head_entry(rel) == ():
                rel = self._respell(rel)
            if rel is not None and rel.casefold().startswith(_EXCLUDED_PREFIX):
                rel = None
            self._spellings[raw] = rel
        return self._spellings[raw]

    def _respell(self, rel: str) -> str:
        parts = rel.split("/")
        for i, part in enumerate(parts):
            parent = "/".join(parts[:i])
            names = self._listings.get(parent)
            if names is None:
                try:
                    names = frozenset(os.listdir(self._root / parent))
                except OSError:
                    names = frozenset()
                self._listings[parent] = names
            if part in names:
                continue
            matches = [n for n in names if n.casefold() == part.casefold()]
            if len(matches) != 1:
                break
            parts[i] = matches[0]
        return "/".join(parts)

    def _head_dir(self, dirpath: str) -> Optional[dict]:
        """HEAD's entries for one directory: ``{}`` when HEAD has none, None when its tree cannot be read."""
        if dirpath not in self._head_dirs:
            tree_sha = None
            if dirpath:
                parent, _, name = dirpath.rpartition("/")
                above = self._head_dir(parent)
                entry = above.get(name) if above is not None else None
                if above is None or entry is None or entry[0] != _TREE_MODE:
                    self._head_dirs[dirpath] = None if above is None else {}
                    return self._head_dirs[dirpath]
                tree_sha = entry[1]
            spine = read_tree_spine(self._root, [], root_tree_sha=tree_sha)
            self._head_dirs[dirpath] = None if spine is None else spine[""]
        return self._head_dirs[dirpath]

    def _head_entry(self, rel: str) -> Optional[tuple]:
        """``(mode, sha)`` of the file at ``rel`` in HEAD, ``()`` when HEAD has none, None when unreadable."""
        parent, _, name = rel.rpartition("/")
        entries = self._head_dir(parent)
        if entries is None:
            return None
        entry = entries.get(name)
        return () if entry is None or entry[0] == _TREE_MODE else entry

    def _file(self, rel: str) -> bool | _Differs:
        """True: any entry holds. False: none does. ``_Differs``: decided per entry."""
        if rel not in self._files:
            self._files[rel] = self._load(rel)
        return self._files[rel]

    def _load(self, rel: str) -> bool | _Differs:
        target = self._root / rel
        try:
            if stat.S_ISDIR(os.stat(target).st_mode):
                return False
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
        entry = self._head_entry(rel)
        if not entry:
            return True
        try:
            tree = target.read_bytes()
        except OSError:
            return True
        if blob_sha(tree) == entry[1]:
            return False
        if self._common_dir is None:
            self._common_dir = resolve_git_common_dir(self._root)
        blob = read_object(self._common_dir, entry[1])
        if blob is None or blob[0] != "blob":
            return True
        tree, head = _lf(tree), _lf(blob[1])
        return False if tree == head else _Differs(tree, head)
