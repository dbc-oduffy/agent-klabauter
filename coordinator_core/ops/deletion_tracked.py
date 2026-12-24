"""Which git-tracked files a scratch entry holds, and which of them have edits git cannot restore.

Reads the index in process; never spawns.
"""

from __future__ import annotations

import bisect
import hashlib
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path, PurePath
from typing import Iterable, Optional, Union

from coordinator_core.git import git_index, git_state
from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir

_HASH_CAP_BYTES = 8 * 1024 * 1024
_SHA256_REPO = re.compile(r"(?im)^\s*objectformat\s*=\s*sha256\b")
_GITLINK = 0o160000
# macOS and Windows volumes ignore case, and macOS also ignores the Unicode form.
_FOLDS_CASE = sys.platform in ("win32", "darwin")


def fold_path(path: str) -> str:
    """``path`` in the form in which two spellings of one file compare equal on this platform."""
    return unicodedata.normalize("NFC", path).casefold() if _FOLDS_CASE else path


def _normalise(rel_path: str) -> str:
    posix = PurePath(rel_path).as_posix().rstrip("/")
    return "" if posix == "." else posix


def _covers(root: str, rel: str) -> bool:
    root, rel = fold_path(root), fold_path(rel)
    return root == "" or rel == root or rel.startswith(root + "/")


class TrackedFiles:
    """Tracked files of ``repo_root`` under ``roots``, re-read only when the index file changes.

    One instance per run: nothing outlives the object.
    """

    def __init__(self, repo_root: Union[str, Path], roots: Iterable[str] = ()) -> None:
        self._root = Path(repo_root)
        self._roots = {_normalise(r) for r in roots}
        self._key: Optional[tuple] = None
        self._loaded = False
        # invariant: None means the index is unreadable; a None value means that path is unmerged
        self._entries: Optional[dict] = None
        # sorted (folded name, name as the index spells it)
        self._names: list = []
        self._index_mtime_ns = 0

    def entry(self, rel_path: str) -> "tuple[Union[list[str], str], list[str]]":
        """``(tracked, changed)`` for the file or folder ``rel_path``: the sorted tracked paths still
        on disk, or ``"unknown"``; and those whose working copy differs from the index. Never raises."""
        try:
            return self._entry(_normalise(rel_path))
        except Exception:
            return "unknown", []

    def _entry(self, rel: str) -> "tuple[Union[list[str], str], list[str]]":
        if not (self._root / ".git").exists():
            return [], []
        if not any(_covers(r, rel) for r in self._roots):
            self._roots.add(rel)
            self._loaded = False
        self._refresh()
        if self._entries is None:
            return "unknown", []

        tracked: "list[str]" = []
        changed: "list[str]" = []
        budget = [_HASH_CAP_BYTES]
        for name in self._under(rel):
            path = os.path.join(self._root, name)
            try:
                st = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                st = None
            tracked.append(name)
            identity = (self._entries or {})[name]
            if st is None or identity is None or self._differs(path, st, identity, budget):
                changed.append(name)
        return tracked, changed

    def _under(self, rel: str) -> "list[str]":
        if not rel:
            return [name for _, name in self._names]
        key = fold_path(rel)
        found = []
        for wanted, exact in ((key, True), (key + "/", False)):
            at = bisect.bisect_left(self._names, (wanted, ""))
            while at < len(self._names):
                folded, name = self._names[at]
                if folded != wanted if exact else not folded.startswith(wanted):
                    break
                found.append(name)
                at += 1
        return found

    def _refresh(self) -> None:
        index_path = resolve_git_dir(self._root) / "index"
        try:
            st = os.stat(index_path)
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            key = None
        if self._loaded and key == self._key:
            return
        self._key, self._loaded = key, True
        self._index_mtime_ns = key[0] if key else 0
        try:
            self._entries = self._read()
        except Exception:
            self._entries = None
        self._names = sorted((fold_path(name), name) for name in self._entries or ())

    def _read(self) -> dict:
        config = resolve_git_common_dir(self._root) / "config"
        if config.is_file() and _SHA256_REPO.search(config.read_text(encoding="utf-8", errors="replace")):
            raise git_index.IndexParseError("sha256 repository: the index reader is sha1 only")
        if any(resolve_git_dir(self._root).glob("sharedindex.*")):
            raise git_index.IndexParseError("split index")
        roots = sorted(self._index_spellings() if _FOLDS_CASE else self._roots)
        unmerged: set = set()
        try:
            found = git_index.locate_entries(self._root, prefixes=roots, unmerged_out=unmerged)
            if found is None:
                unmerged.clear()
                found = git_index.parse_index_identity(self._root, set(), prefixes=roots, unmerged_out=unmerged)
        except git_index.IndexV4Unsupported:
            found = {
                name: git_index.IndexIdentity(e.mode, e.sha, -1, -1)
                for name, e in git_state.read_index(self._root).items()
                if any(_covers(r, name) for r in roots)
            }
        out: dict = dict(found)
        out.update(dict.fromkeys(unmerged))
        return out

    def _index_spellings(self) -> set:
        """The roots, plus every other-case spelling of them that occurs in the index."""
        found = set(self._roots)
        try:
            raw = (resolve_git_dir(self._root) / "index").read_bytes()
        except FileNotFoundError:
            return found
        lowered = raw.lower()
        for root in self._roots:
            needle = root.encode("utf-8", "surrogateescape").lower()
            at = lowered.find(needle) if needle else -1
            while at >= 0:
                found.add(raw[at : at + len(needle)].decode("utf-8", "surrogateescape"))
                at = lowered.find(needle, at + len(needle))
        return found

    def _differs(self, path: str, st: os.stat_result, identity, budget: list) -> bool:
        if identity.mode == _GITLINK:
            return True
        is_link = stat.S_ISLNK(st.st_mode)
        if not is_link and not stat.S_ISREG(st.st_mode):
            return True
        seconds, nanos = divmod(st.st_mtime_ns, 1_000_000_000)
        if (
            is_link == stat.S_ISLNK(identity.mode)
            and st.st_size & 0xFFFFFFFF == identity.size
            and seconds == identity.mtime
            and identity.mtime_nsec in (0, nanos)
            and st.st_mtime_ns < self._index_mtime_ns
        ):
            return False
        if st.st_size > budget[0]:
            return True
        budget[0] -= st.st_size
        try:
            if is_link:
                data = os.fsencode(os.readlink(path))
            else:
                with open(path, "rb") as handle:
                    data = handle.read()
        except OSError:
            return True
        algorithm = hashlib.sha256 if len(identity.sha) == 64 else hashlib.sha1
        candidates = [data]
        if b"\r\n" in data:
            candidates.append(data.replace(b"\r\n", b"\n"))
        return all(algorithm(b"blob %d\x00" % len(c) + c).hexdigest() != identity.sha for c in candidates)
