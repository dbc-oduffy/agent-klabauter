"""coordinator_core.bash_guards._rm_untracked -- what a recursive delete would take that git cannot give back:
a folder walk against git's index that stops at the first such file, asked by `_dc_rm.check_destructive_rm` ahead of
its `git status`. A whole record folder loses ignored files too (state/apm-rulings/2026-12/
2026-12-24-delete-guard-ignored-records-and-size.md)."""

from __future__ import annotations

import contextvars
import os
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, NamedTuple, Optional, Set, Tuple

from coordinator_core.bash_guards import _dc_git_probe
from coordinator_core.bash_guards._rewrite_support import _alt_record

#: For one record folder, and for the walks of all other folders of one command together.
_WALK_SECONDS = 0.15
_CLOCK_EVERY = 256

#: From the start of the check: a refusal that stands without the peer's name waits no longer for it.
PEER_ANSWER_SECONDS = 0.45

#: Homes of `record_homes.HOMES` that hold no record: `mise-workflows` holds only workflow scripts an op emits again.
_REBUILDABLE_HOMES = frozenset({"mise-workflows"})
#: Folders of `state` that are no homes and may go.
_DISPOSABLE_STATE = _REBUILDABLE_HOMES | {"scratch", "cache"}
_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"})
#: Generators' output folders in `docs`; when ignored, nothing in them counts (site generators write .json and .md).
_DOCS_OUTPUT = frozenset({"_build", "_site", "build", "dist", ".docusaurus", ".doctrees"})
#: What counts in any other ignored folder of `docs`.
_RECORD_FILES = (".md", ".yaml", ".yml", ".json", ".jsonl")
_CACHE_FILES = (".pyc", ".pyo", ".ds_store", "thumbs.db")


class RecordFolder(NamedTuple):
    root: str
    rel: str


class Walk(NamedTuple):
    #: Root-relative; a folder that is a repository of its own ends in "/".
    found: Optional[str]
    finished: bool


def record_folder(path: str) -> Optional[RecordFolder]:
    """`path` as `state`, `docs` or a record home as a whole, in a repository that keeps records; else None.
    Lookups on disk only."""
    from coordinator_core.session.record_homes import HOMES

    parent, name = os.path.split(path.replace("\\", "/").rstrip("/"))
    low = name.lower()
    if low in ("state", "docs"):
        root, rel = parent, name
    elif low in HOMES - _REBUILDABLE_HOMES and os.path.basename(parent).lower() == "state":
        root, rel = os.path.dirname(parent), os.path.basename(parent) + "/" + name
    else:
        return None
    if not os.path.exists(os.path.join(root, ".git")):
        return None
    if low == "docs" or low == "state":
        try:
            kept = {e.name for e in os.scandir(os.path.join(root, "state")) if e.name in HOMES and e.is_dir()}
        except OSError:
            return None
        if not kept:
            return None
    return RecordFolder(root, rel)


class Untracked:
    """The walks of one command: one index read per repository."""

    def __init__(self, ask_git: bool = True) -> None:
        self._ask_git = ask_git
        self._tracked: Dict[str, Optional[FrozenSet[str]]] = {}
        self._folded: Dict[str, FrozenSet[str]] = {}
        self._ignore: Dict[str, Any] = {}
        self._left = _WALK_SECONDS
        self._records: Dict[RecordFolder, Walk] = {}

    def tracked(self, root: str) -> Optional[FrozenSet[str]]:
        if root not in self._tracked:
            from coordinator_core.git import git_state

            try:
                with git_state.index_read_cache_scope():
                    paths: Optional[FrozenSet[str]] = git_state.read_index_paths(root)
            except (git_state.IndexParseError, OSError, ValueError):
                # An unmerged or split index, which git itself reads.
                rc, out = _dc_git_probe._run_git(["-C", root, "ls-files", "-z"]) if self._ask_git else (-1, "")
                paths = frozenset(out.split("\0")) if rc == 0 else None
            self._tracked[root] = paths
        return self._tracked[root]

    def spelled_otherwise(self, root: str, rel: str) -> bool:
        """The disk's spelling of a tracked path can differ from the index's in case, or on a Mac in composition."""
        if sys.platform not in ("win32", "darwin"):
            return False
        paths = self._tracked[root] or frozenset()
        if root not in self._folded:
            if rel.isascii():
                low, size = rel.lower(), len(rel)
                if not any(len(path) == size and path.lower() == low for path in paths):
                    return False
            self._folded[root] = frozenset(map(_fold, paths))
        return _fold(rel) in self._folded[root]

    def ignored(self, root: str, rel: str, is_dir: bool) -> Optional[bool]:
        if root not in self._ignore:
            from coordinator_core.git.ignore_match import IgnoreMatcher

            self._ignore[root] = IgnoreMatcher(Path(root))
        return self._ignore[root].ignored(rel, is_dir)

    def first(self, root: str, rel: str, records: bool) -> Walk:
        """The first file below `rel` that is not in the index; with `records` an ignored one counts, a tool cache
        does not."""
        if self.tracked(root) is None:
            return Walk(None, False)
        started = time.monotonic()
        if records:
            folder = RecordFolder(root, rel)
            if folder not in self._records:
                self._records[folder] = self._walk(root, rel, True, started + _WALK_SECONDS)
            return self._records[folder]
        try:
            return self._walk(root, rel, False, started + self._left)
        finally:
            self._left -= time.monotonic() - started

    def _walk(self, root: str, top: str, records: bool, deadline: float) -> Walk:
        if not records:
            ignored = self.ignored(root, top, True)
            if ignored is not False:
                return Walk(None, bool(ignored))
        docs = records and top.lower() == "docs"
        todo, seen = [(top, False)], 0
        while todo:
            here, only_record_files = todo.pop()
            below: List[str] = []
            try:
                with os.scandir(os.path.join(root, here)) as entries:
                    for entry in entries:
                        seen += 1
                        if seen % _CLOCK_EVERY == 0 and time.monotonic() >= deadline:
                            return Walk(None, False)
                        rel = here + "/" + entry.name
                        if entry.name == ".git" and here != top:
                            return Walk(here + "/", True)
                        if entry.is_dir(follow_symlinks=False):
                            below.append(rel)
                            continue
                        if rel in self._tracked[root]:  # type: ignore[operator]
                            continue
                        if records and entry.name.lower().endswith(_CACHE_FILES):
                            continue
                        if only_record_files and not entry.name.lower().endswith(_RECORD_FILES):
                            continue
                        ignored = False if records else self.ignored(root, rel, False)
                        if ignored is None:
                            return Walk(None, False)
                        if not ignored and not self.spelled_otherwise(root, rel):
                            return Walk(rel, True)
            except OSError:
                return Walk(None, False)
            for rel in below:
                name = rel.rsplit("/", 1)[-1]
                if records and (name in _CACHE_DIRS or (here.lower() == "state" and name in _DISPOSABLE_STATE)):
                    continue
                if not records and self.ignored(root, rel, True) is not False:
                    continue
                if _is_link(os.path.join(root, rel)) or rel in self._tracked[root]:  # a submodule is an index entry
                    continue
                output = only_record_files or (docs and self.ignored(root, rel, True) is True)
                if output and name.lower() in _DOCS_OUTPUT:
                    continue
                todo.append((rel, output))
            if time.monotonic() >= deadline and todo:
                return Walk(None, False)
        return Walk(None, True)


def _fold(path: str) -> str:
    return path.lower() if path.isascii() else unicodedata.normalize("NFC", path).casefold()


def _is_link(path: str) -> bool:
    junction = getattr(os.path, "isjunction", None)
    return os.path.islink(path) or bool(junction and junction(path))


def contents_glob_folder(word: str) -> Optional[str]:
    """`state` for `state/*`, `.` for a bare `*`; None for any other word."""
    from coordinator_core.protected_rm_target import _CONTENTS_GLOB_RE

    parent, slash, last = word.replace("\\", "/").rpartition("/")
    if not _CONTENTS_GLOB_RE.match(last) or any(c in parent for c in "*?[$"):
        return None
    return parent or ("/" if slash else ".")


class ClaimedDirty:
    """Which of a peer's claimed paths `git status` lists. A plain untracked file settles it without git; git is asked
    about the rest, a fixed number of times per repository whatever the number of targets."""

    #: Windows caps a command line at 32,767 characters.
    _MAX_PATHSPEC_CHARS = 20_000

    def __init__(self, untracked: Untracked) -> None:
        self._untracked = untracked
        self._asked: Set[str] = set()
        self._whole: Dict[Tuple[str, str], Optional[FrozenSet[str]]] = {}
        self._names: Dict[str, FrozenSet[str]] = {}
        self.given_up = False

    def __call__(self, root: str, paths: List[str]) -> Optional[FrozenSet[str]]:
        if self._untracked.tracked(root) is None:
            return self._everywhere(root, "all")
        for_git: List[str] = []
        files = "no"
        for path in sorted(set(paths)):
            if self._is_untracked_file(root, path):
                ignored = self._untracked.ignored(root, path, False)
                if ignored is False:
                    return frozenset((path,))
                if ignored is None:
                    files = "all"
            for_git.append(path)
        if root in self._asked or sum(map(len, for_git)) + 3 * len(for_git) > self._MAX_PATHSPEC_CHARS:
            return self._everywhere(root, files)
        self._asked.add(root)
        out = self._status(root, files, for_git)
        if out is None:
            return None
        dirty = _dc_git_probe._dirty_paths_from_porcelain(out)
        if dirty and all(line.startswith("D ") for line in out.splitlines()):
            # A staged move limited to its old path reads as a deletion; only the whole tree shows the move.
            return self._everywhere(root, files)
        return dirty

    def _is_untracked_file(self, root: str, path: str) -> bool:
        """Spelled as on disk, and in this repository: git lists neither another spelling nor a file of a
        repository inside this one."""
        tracked = self._untracked.tracked(root) or frozenset()
        full = os.path.join(root, path)
        if path in tracked or not os.path.lexists(full) or os.path.isdir(full):
            return False
        above, here = "", root
        for name in path.split("/"):
            if above and (above in tracked or _is_link(here) or os.path.lexists(os.path.join(here, ".git"))):
                return False
            if here not in self._names:
                try:
                    self._names[here] = frozenset(os.listdir(here))
                except OSError:
                    return False
            if name not in self._names[here]:
                return False
            above, here = (above + "/" + name if above else name), os.path.join(here, name)
        return not self._untracked.spelled_otherwise(root, path)

    def _everywhere(self, root: str, files: str) -> Optional[FrozenSet[str]]:
        key = (root, files)
        if key not in self._whole:
            out = self._status(root, files, [])
            self._whole[key] = None if out is None else _dc_git_probe._dirty_paths_from_porcelain(out)
        return self._whole[key]

    def _status(self, root: str, files: str, paths: List[str]) -> Optional[str]:
        if self.given_up:
            return None
        rc, out = _dc_git_probe._run_git(
            ["-C", root, "--no-optional-locks", "--literal-pathspecs", "-c", "core.quotepath=false", "status",
             "--porcelain", "--untracked-files=" + files, "--", *paths]
        )
        return out if rc == 0 else None


def within(look: Callable[[], str], claimed: ClaimedDirty, deadline: float) -> str:
    """`look()`'s peer, or "" when it is not back by `deadline`; the late lookup then starts no git."""
    answer: List[str] = []
    failed: List[BaseException] = []

    def run() -> None:
        try:
            answer.append(look())
        except BaseException as exc:  # noqa: BLE001 -- raised again in the caller
            failed.append(exc)

    worker = threading.Thread(target=contextvars.copy_context().run, args=(run,), name="rm-peer-claim", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if failed:
        raise failed[0]
    if not answer:
        claimed.given_up = True
        return ""
    return answer[0]


def record_folder_deny(target: str, found: str) -> Dict[str, Any]:
    from coordinator_core.protected_rm_target import RECORDS_REFUSAL

    text = RECORDS_REFUSAL % (target, found)
    return _alt_record(
        "deny", "destructive-rm", text, (),
        report="the removal you need", authorize="deleting a record folder with untracked files",
        em_text=text,
    )
