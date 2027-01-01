"""coordinator_core.git.index_write -- splice k entries into `.git/index`
without spawning git, and without re-serialising the entries this commit did
not touch.

WHY THIS EXISTS. `git add` is the only `.git/index` write in a commit pass,
and it costs ~20.3ms of process creation -- the single largest item in the
brightline budget once the tree is built in process. Deleting it is not
optional at a zero-spawn target, but deleting it WITHOUT replacing the index
write is corruption, not an optimisation: HEAD would move while `.git/index`
still described the old state, and every one of the ~50 sessions sharing this
worktree would read a newly-committed path as a staged deletion (present in
HEAD, absent from the index) or a worktree-sourced edit as a staged
reverse-change. `git status` is the blast radius.

SPLICE, NOT RE-SERIALISE. `git_state.IndexEntry` is `(mode, sha, stage)` and
`git_index.IndexIdentity` adds only the stat fields it needs; NEITHER carries
the full per-entry record (dev, ino, uid, gid, ctime, flags, extended flags),
so nothing in this codebase can round-trip an index it parsed. Rewriting from
parsed state would silently drop fields git wrote, which is how an index gets
subtly wrong rather than loudly broken. So: every untouched entry's bytes are
copied VERBATIM from the file that was read, and only the k entries this
commit touches are constructed.

NEGATIVE SPEC -- what this module deliberately does not do:

- **It does not write index v4.** v4 (prefix-compressed names) is REFUSED, not
  guessed at, matching `git_index.py`'s own refusal. v2 and v3 are spliced: a
  v3 index is what git writes the moment ANY entry carries extended flags
  (intent-to-add, skip-worktree), so refusing v3 left every committed path's
  entry at its pre-commit state after the ref had moved. Extended-flag entries
  are copied verbatim; the header is v3 only while one survives.
- **It does not preserve extensions.** The TREE cache and REUC/UNTR
  extensions are dropped on write. This is legal and is what git itself does
  when it cannot incrementally update the cache -- git regenerates TREE on the
  next command that wants it. Dropping it costs a later `write-tree` some
  work; keeping a STALE one would produce a wrong tree, which is the failure
  that matters.
- **It does not merge.** An unmerged index (any entry at stage != 0) is
  refused outright -- a commit pass has no business splicing into a
  mid-conflict index. The one carve-out is `collapse_unmerged`: the caller
  names the resolved paths, each must carry a stage-0 update, and only those
  paths' stage 1-3 entries are replaced. Any other unmerged path still refuses.
- **It is not a general index editor.** One call, one splice, under the lock.

`git_index.py`'s module docstring forbids WRITING from that module, which is
why this is a separate one rather than an edit there.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import json
import os
import stat
import struct
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Collection, Dict, Mapping, Optional, Tuple, Union

from coordinator_core import dispatch_abandon
from coordinator_core.git.git_dir import resolve_git_dir
from coordinator_core.git.git_objects import _replace_with_retry
from coordinator_core.git.tree_spine import _ABSENT
from coordinator_core.lock_preflight import preflight_reap_stale_lock

_SIGNATURE = b"DIRC"
_ENTRY_FIXED_LEN = 62
_EXT_FLAGS_LEN = 2
_SUPPORTED_VERSIONS = (2, 3)
_FLAG_EXTENDED = 0x4000
_XFLAG_INTENT_TO_ADD = 0x2000
_GITLINK_MODE = 0o160000


_ZERO_STAT = SimpleNamespace(st_mtime=0, st_size=0)


class _DropIfIntentToAdd:
    """Update value: remove the entry only if it is an intent-to-add entry whose file is gone."""


DROP_IF_PHANTOM_INTENT_TO_ADD = _DropIfIntentToAdd()

ABSENT = _ABSENT


class IndexWriteError(Exception):
    pass


class DotGitPathRefused(IndexWriteError):
    pass


def refuse_dotgit(names) -> None:
    """Chokepoint: no index entry may carry a `.git` component (GitHub `hasDotgit`)."""
    for n in names:
        if ".git" in str(n).replace("\\", "/").lower().split("/"):
            raise DotGitPathRefused(f"refused: .git path: {n}")


class IndexWriteLockBusy(IndexWriteError):
    pass


class UnsupportedIndexShape(IndexWriteError):
    """The on-disk index is a shape this writer cannot splice without corrupting it (v4, split
    index). Raised with the index untouched; `splice_index` falls back to one batched
    `git update-index --index-info`, and `prepare_splice` callers get `GitIndexInfoPublish`."""


class IndexStaleAfterCommit(IndexWriteError):
    """THE COMMIT LANDED AND ONLY THE INDEX IS STALE -- the one outcome on
    this surface that must not be retried.

    `commit.py` takes `index.lock` before the ref swap but renames the built
    index onto `.git/index` only AFTER it: an index matching a commit that
    never landed is the same lie in the other direction. So a failure at the
    rename is on the far side of durability.
    The work is in history, the caller holds a real sha, and the only damage
    is that peers' `git status` misreports those paths until any subsequent
    index write refreshes it.

    Distinguished from its siblings because the difference decides what the
    caller does, and getting it wrong is expensive in both directions.
    `IndexWriteError` and `IndexWriteLockBusy` are raised BEFORE any bytes
    reach `.git/index` and before the ref moves, so retrying is correct
    there. Retrying THIS one commits the same work twice. That hazard is not
    hypothetical: `commit_pipeline`'s `NameError` produced exactly this shape
    for real earlier today, with two peer commits reported as failures after
    they had landed, and the fix was to teach the caller which side of the ref
    it was on. `CommitOutcome` carries a sha on success and had nothing that
    said "committed, index stale" -- this type is that missing word, and it
    turns a retry hazard into a `git status`.

    `outcome` carries the `CommitOutcome` the call would have RETURNED had the
    splice succeeded -- sha included. Without it this type names the right
    outcome and still strands the caller, who knows a commit landed but not
    which one, and so cannot report a sha or stamp a trailer. It is optional
    only so the type stays constructible in tests and by any future raiser
    that genuinely has no outcome in hand; every raiser on the commit path
    passes it.

    Typed as `object` rather than importing `CommitOutcome`: `commit.py`
    already imports THIS module, so naming its type here would close an
    import cycle. The one raiser is `commit.py` itself and it passes the real
    thing.
    """

    def __init__(
        self, *args: object, outcome: object = None, paths: Tuple[str, ...] = ()
    ) -> None:
        super().__init__(*args)
        self.outcome = outcome
        self.paths = paths


def _name_offset(raw: bytes, start: int) -> int:
    return start + _ENTRY_FIXED_LEN + (_EXT_FLAGS_LEN if raw[start + 60] & 0x40 else 0)


def _entry_name(raw: bytes, start: int) -> bytes:
    begin = _name_offset(raw, start)
    return raw[begin : raw.index(b"\x00", begin)]


def _walk_entries(
    raw: bytes, entry_count: int, collapse: frozenset = frozenset()
) -> Tuple[list, int]:
    """Entry start offsets and the end of the entry block, reading each name
    length from the flags field (a 0xFFF length saturates and needs a NUL scan).
    A stage != 0 entry is kept in the walk only when its name is in `collapse`."""
    starts: list = []
    offset = 12
    limit = len(raw)
    for _ in range(entry_count):
        if offset + _ENTRY_FIXED_LEN > limit:
            raise IndexWriteError(f"truncated entry at offset {offset}")
        (flags,) = struct.unpack_from(">H", raw, offset + 60)
        if (flags >> 12) & 0x3 and (not collapse or _entry_name(raw, offset) not in collapse):
            raise IndexWriteError(
                "unmerged entry (stage != 0) -- refusing to splice a mid-conflict index"
            )
        fixed = _ENTRY_FIXED_LEN + (_EXT_FLAGS_LEN if flags & _FLAG_EXTENDED else 0)
        if offset + fixed > limit:
            raise IndexWriteError(f"truncated entry at offset {offset}")
        name_len = flags & 0x0FFF
        if name_len == 0x0FFF:
            nul = raw.find(b"\x00", offset + fixed)
            if nul < 0:
                raise IndexWriteError(f"unterminated name at offset {offset}")
            name_len = nul - offset - fixed
        starts.append(offset)
        offset += (fixed + name_len + 8) & ~7
    if offset > limit:
        raise IndexWriteError(f"truncated entry at offset {starts[-1]}")
    return starts, offset


def _has_link_extension(raw: bytes, body_end: int) -> bool:
    """True when the extension block after the entries holds a `link` (split-index) record."""
    pos, end = body_end, len(raw) - 20
    while pos + 8 <= end:
        sig = raw[pos : pos + 4]
        if sig == b"link":
            return True
        (size,) = struct.unpack_from(">I", raw, pos + 4)
        pos += 8 + size
    return False


def _build_entry(name: bytes, mode: int, sha_hex: str, st: os.stat_result) -> bytes:
    sha = bytes.fromhex(sha_hex)
    if len(sha) != 20:
        raise IndexWriteError(f"bad blob sha for {name!r}: {sha_hex!r}")
    name_len = min(len(name), 0x0FFF)
    out = struct.pack(
        ">IIIIIIIIII20sH",
        int(getattr(st, "st_ctime", 0)),
        getattr(st, "st_ctime_ns", 0) % 1_000_000_000,
        int(st.st_mtime),
        getattr(st, "st_mtime_ns", 0) % 1_000_000_000,
        getattr(st, "st_dev", 0) & 0xFFFFFFFF,
        getattr(st, "st_ino", 0) & 0xFFFFFFFF,
        mode,
        getattr(st, "st_uid", 0) & 0xFFFFFFFF,
        getattr(st, "st_gid", 0) & 0xFFFFFFFF,
        st.st_size & 0xFFFFFFFF,
        sha,
        name_len,
    )
    out += name + b"\x00"
    padding = (8 - (len(out) % 8)) % 8
    return out + b"\x00" * padding


_SINGLE_READ_MAX = 1 << 24  # one read call below this; larger files stream in 1 MiB chunks


def _worktree_matches_blob(file: Union[str, Path], mode: int, sha_hex: str, st: os.stat_result) -> bool:
    """False only when `file` is a regular file whose git blob hash differs from `sha_hex`.

    An entry carrying a differing blob next to the worktree's stat reads clean to git, hiding
    the unlanded bytes; the caller then records a zeroed stat so git re-hashes. Symlinks,
    gitlinks and unreadable files keep the real stat (hashing them here is not the contract).
    Costs one full read per spliced file; clean/autocrlf-filtered files and sha256-format repos
    always mismatch, which only zeroes the stat (git re-hashes), never hides content.
    """
    if mode not in (0o100644, 0o100755) or not stat.S_ISREG(st.st_mode):
        return True
    h = hashlib.sha1(b"blob %d\x00" % st.st_size)
    seen = 0
    try:
        with open(file, "rb") as fh:
            if st.st_size <= _SINGLE_READ_MAX:
                data = fh.read(st.st_size + 1)
                seen = len(data)
                h.update(data)
            else:
                while chunk := fh.read(1 << 20):
                    seen += len(chunk)
                    h.update(chunk)
    except OSError:
        return True
    return seen == st.st_size and h.hexdigest() == sha_hex.lower()


def splice_index(
    repo: Union[str, Path],
    updates: Mapping[str, object],
    *,
    stat_fallback: bool = False,
    collapse_unmerged: Collection[str] = frozenset(),
    shape_fallback: bool = True,
) -> None:
    """Splice `updates` into `.git/index` under `index.lock`.
    See `prepare_splice` for the arguments and the two-phase form.

    An index shape the splice cannot write (v4, split) is applied by one batched
    `git update-index --index-info` instead; `shape_fallback=False` re-raises
    `UnsupportedIndexShape` for a caller with its own fallback.
    """
    try:
        prepare_splice(
            repo, updates, stat_fallback=stat_fallback, collapse_unmerged=collapse_unmerged
        ).publish()
    except UnsupportedIndexShape:
        if not shape_fallback:
            raise
        GitIndexInfoPublish(repo, updates).publish()


class GitIndexInfoPublish:
    """`PreparedSplice`-shaped writer for an index shape the splice refuses: `publish()` is one
    `git update-index -z --index-info` over every update, which git applies to a v4 or split index
    natively. Holds no lock before `publish()`; entries get a zeroed stat, which git re-hashes."""

    def __init__(
        self,
        repo: Union[str, Path],
        updates: Mapping[str, object],
        only_if: Optional[Mapping[str, Tuple[int, str]]] = None,
    ) -> None:
        refuse_dotgit(updates)
        self._repo = repo
        self._updates = dict(updates)
        self._only_if = dict(only_if or {})
        #: `only_if` paths whose entry was left alone; set by `publish()`.
        self.kept: Tuple[str, ...] = ()

    def held(self) -> bool:
        return True

    def abort(self) -> None:
        return None

    def publish(self) -> None:
        from coordinator_core.git.run import run_git

        zero = "0" * 40
        records = []
        if self._only_if:
            from coordinator_core.git.git_index import parse_index_identity

            # No lock spans this read and git's write: the narrowest check this shape allows.
            unmerged: set = set()
            now = parse_index_identity(
                self._repo, wanted=set(self._only_if), unmerged_out=unmerged, _uncached=True
            )
            self.kept = tuple(
                p for p, want in self._only_if.items()
                if p not in now or (now[p].mode, now[p].sha) != want
            )
        for path, value in self._updates.items():
            if path in self.kept:
                continue
            key = str(path).replace("\\", "/")
            if value is ABSENT:
                records.append(f"0 {zero}\t{key}\0")
            elif value is DROP_IF_PHANTOM_INTENT_TO_ADD:
                raise IndexWriteError(
                    f"{key}: phantom intent-to-add drop is not expressible on a v4/split index"
                )
            else:
                mode, sha_hex = value  # type: ignore[misc]
                records.append(f"{int(mode):o} {sha_hex}\t{key}\0")
        if not records:
            return
        result = run_git(
            ["update-index", "-z", "--index-info"],
            cwd=str(self._repo), input="".join(records).encode("utf-8", "surrogateescape"),
        )
        if not result.ok:
            raise IndexWriteError(f"git update-index --index-info failed: {result.stderr!r}")


def prepare_splice(
    repo: Union[str, Path],
    updates: Mapping[str, object],
    *,
    stat_fallback: bool = False,
    collapse_unmerged: Collection[str] = frozenset(),
    trusted_stats: Optional[Mapping[str, Tuple[int, int]]] = None,
    only_if: Optional[Mapping[str, Tuple[int, str]]] = None,
) -> PreparedSplice:
    """Take `index.lock` and build the spliced index in it; `.git/index` is untouched until
    `PreparedSplice.publish()`. Raises `IndexWriteLockBusy` when a peer holds the lock, with
    nothing written; any failure while building releases the lock.

    `collapse_unmerged`: paths whose stage 1-3 entries are dropped and replaced by their stage-0
    update. Each must appear in `updates` (an ABSENT value resolves it to deletion); any other
    unmerged entry refuses.

    `trusted_stats` ({path: (size, mtime_ns)}): a path whose worktree stat still equals this was
    hashed by the caller from those very bytes, so the blob re-read is skipped.

    `stat_fallback`: a path whose worktree file cannot be stat'ed still gets its entry, with a zeroed
    stat that git reads as changed and re-hashes. Off, one unstat-able path refuses the whole splice.

    `only_if` ({path: (mode, sha)}): that path's update applies only while its entry, read under
    the lock, is still this one; otherwise the entry is left as it is and the path is listed in
    the returned object's `kept`.
    """
    refuse_dotgit(updates)
    collapse = frozenset(
        str(p).replace("\\", "/").encode("utf-8", "surrogateescape") for p in collapse_unmerged
    )
    update_keys = {
        str(p).replace("\\", "/").encode("utf-8", "surrogateescape") for p in updates
    }
    missing = sorted(collapse - update_keys)
    if missing:
        raise IndexWriteError(
            f"collapse_unmerged path has no update to resolve it to: {missing[0]!r}"
        )
    gitdir = resolve_git_dir(repo)
    index_path = gitdir / "index"
    lock_path = gitdir / "index.lock"
    root = Path(repo)

    preflight_reap_stale_lock(str(root))

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(lock_path), flags, 0o644)
    except FileExistsError as exc:
        if not (_recover_dead_writer(lock_path) or _reclaim_ownerless_lock(lock_path)):
            raise IndexWriteLockBusy(f"{lock_path} exists -- a peer holds the index") from exc
        try:
            fd = os.open(str(lock_path), flags, 0o644)
        except FileExistsError as exc2:
            raise IndexWriteLockBusy(f"{lock_path} exists -- a peer holds the index") from exc2

    prepared = PreparedSplice(lock_path, index_path)
    try:
        prepared._claim_owner()
        with os.fdopen(fd, "wb") as handle:
            prepared.kept = _splice_locked(
                handle, root, index_path, lock_path, updates, stat_fallback, collapse,
                trusted_stats or {}, only_if or {},
            )
        if dispatch_abandon.is_abandoned():
            raise IndexWriteError(
                "dispatch timed out while the index splice was built; lock released"
            )
    except BaseException:
        prepared.abort()
        raise
    return prepared


def reopen_racy_entries(raw: bytes, starts: Collection[int], root: Union[str, Path], index_mtime_ns: int) -> bytes:
    """`raw` with the size field zeroed on each entry whose file changed in the index's own second.

    trap: git compares whole seconds under `core.checkStat=minimal` and re-reads a file only while its entry is not
    older than the index file. A copy written later loses that: a same-size edit then reads clean for good. Size 0
    is git's own mark for "compare the content" (`ce_smudge_racily_clean_entry`)."""
    since = struct.pack(">I", max(index_mtime_ns // 1_000_000_000, 0) & 0xFFFFFFFF)
    out: Optional[bytearray] = None
    root_str = str(root).rstrip("\\/")
    for start in [s for s in starts if raw[s + 8 : s + 12] >= since]:
        sec, nsec = struct.unpack_from(">II", raw, start + 8)
        size = struct.unpack_from(">I", raw, start + 36)[0]
        if not size or struct.unpack_from(">I", raw, start + 24)[0] == _GITLINK_MODE:
            continue
        try:
            st = os.lstat(root_str + os.sep + os.fsdecode(_entry_name(raw, start)))
        except OSError:
            continue
        if st.st_size != size or divmod(st.st_mtime_ns, 1_000_000_000) == (sec, nsec):
            continue
        if out is None:
            out = bytearray(raw)
        out[start + 36 : start + 40] = bytes(4)
    return raw if out is None else bytes(out)


def _splice_locked(
    handle: IO[bytes],
    root: Path,
    index_path: Path,
    lock_path: Path,
    updates: Mapping[str, object],
    stat_fallback: bool = False,
    collapse: frozenset = frozenset(),
    trusted_stats: Optional[Mapping[str, Tuple[int, int]]] = None,
    only_if: Optional[Mapping[str, Tuple[int, str]]] = None,
) -> Tuple[str, ...]:
    """Write the spliced index to `handle`; return the `only_if` paths left alone."""
    trusted_stats = trusted_stats or {}
    only_if = only_if or {}
    kept: list = []
    try:
        index_mtime_ns = os.stat(index_path).st_mtime_ns
        raw = index_path.read_bytes()
    except FileNotFoundError:
        raw = b""
    except OSError as exc:
        raise IndexWriteError(f"could not read {index_path}: {exc}") from exc

    starts: list = []
    body_end = 12
    in_version = _SUPPORTED_VERSIONS[0]
    if raw:
        if len(raw) < 12 or raw[0:4] != _SIGNATURE:
            raise IndexWriteError(f"{index_path}: not a DIRC index")
        version, entry_count = struct.unpack_from(">II", raw, 4)
        if version not in _SUPPORTED_VERSIONS:
            raise UnsupportedIndexShape(
                f"{index_path}: index v{version} -- only v2/v3 are written, "
                "refused rather than guessed at"
            )
        in_version = version
        starts, body_end = _walk_entries(raw, entry_count, collapse)
        if _has_link_extension(raw, body_end):
            # TRAP: a split index lists only the entries that differ from `sharedindex.<sha>`;
            # splicing its entry block and dropping `link` writes a full index missing the base.
            raise UnsupportedIndexShape(
                f"{index_path}: split index (link extension) -- refused rather than guessed at"
            )
        raw = reopen_racy_entries(raw, starts, root, index_mtime_ns)

    replacements: Dict[bytes, Optional[bytes]] = {}
    root_str = str(root).rstrip("\\/")
    for path, value in updates.items():
        normalized = path.replace("\\", "/")
        if normalized.startswith("/") or (
            len(normalized) >= 2
            and normalized[1] == ":"
            and normalized[0].isalpha()
        ):
            raise IndexWriteError(
                f"{path!r}: absolute path used as an index key -- refused "
                "before writing, not normalized. An index key is always "
                "repo-relative; the caller must resolve it first."
            )
        key = normalized.encode("utf-8", "surrogateescape")
        want = only_if.get(path)
        if want is not None:
            idx = bisect.bisect_left(starts, key, key=lambda st: _entry_name(raw, st))
            at = starts[idx] if idx < len(starts) else None
            if (
                at is None
                or _entry_name(raw, at) != key
                or struct.unpack_from(">I", raw, at + 24)[0] != want[0]
                or raw[at + 40 : at + 60].hex() != want[1]
            ):
                kept.append(path)
                continue
        if value is ABSENT:
            replacements[key] = None
            continue
        if value is DROP_IF_PHANTOM_INTENT_TO_ADD:
            idx = bisect.bisect_left(starts, key, key=lambda st: _entry_name(raw, st))
            if (
                idx < len(starts)
                and _entry_name(raw, starts[idx]) == key
                and raw[starts[idx] + 60] & 0x40
                and struct.unpack_from(">H", raw, starts[idx] + _ENTRY_FIXED_LEN)[0]
                & _XFLAG_INTENT_TO_ADD
                and not (root / path).exists()
            ):
                replacements[key] = None
            continue
        mode, sha_hex = value  # type: ignore[misc]
        abs_path = root_str + os.sep + normalized
        try:
            st = os.stat(abs_path)
        except OSError as exc:
            if not stat_fallback:
                raise IndexWriteError(
                    f"cannot stat {path} to record its index entry: {exc}"
                ) from exc
            st = _ZERO_STAT
        if (
            st is not _ZERO_STAT
            and trusted_stats.get(path) != (st.st_size, st.st_mtime_ns)
            and not _worktree_matches_blob(abs_path, int(mode), str(sha_hex), st)
        ):
            st = _ZERO_STAT
        replacements[key] = _build_entry(key, int(mode), str(sha_hex), st)

    for key in collapse:
        if key not in replacements:
            raise IndexWriteError(
                f"collapse_unmerged path has no update to resolve it to: {key!r}"
            )

    view = memoryview(raw)
    count = len(starts)
    bounds = starts + [body_end]

    def name_at(start: int) -> bytes:
        return _entry_name(raw, start)

    pieces: list = []
    lo = 0
    total = count
    # Extended-flag entries still standing after the splice; only a v3 input can hold any.
    extended = (
        sum(1 for st in starts if raw[st + 60] & 0x40) if in_version == 3 else 0
    )
    for key in sorted(replacements):
        new_bytes = replacements[key]
        idx = bisect.bisect_left(starts, key, lo=lo, key=name_at)
        present = idx < count and name_at(starts[idx]) == key
        if not present and new_bytes is None:
            continue
        if idx > lo:
            pieces.append(view[bounds[lo] : bounds[idx]])
        if new_bytes is not None:
            pieces.append(new_bytes)
        if present:
            hi = idx + 1
            while hi < count and name_at(starts[hi]) == key:
                hi += 1
            lo = hi
            for j in range(idx, hi):
                extended -= raw[starts[j] + 60] & 0x40 != 0
            total -= hi - idx
            if new_bytes is not None:
                total += 1
        else:
            lo = idx
            total += 1
    if lo < count:
        pieces.append(view[bounds[lo] : body_end])

    digest = hashlib.sha1()
    head = struct.pack(">4sII", _SIGNATURE, 3 if extended > 0 else 2, total)
    digest.update(head)
    for piece in pieces:
        digest.update(piece)

    handle.write(head)
    for piece in pieces:
        handle.write(piece)
    handle.write(digest.digest())
    handle.close()
    return tuple(kept)


class PreparedSplice:
    """A fully built replacement index sitting in a held `index.lock`.

    Exactly one of `publish()` / `abort()` ends it; both release the lock. `publish()` is the
    only step that touches `.git/index`, so a caller can move a ref between `prepare_splice`
    and `publish` and know the index write cannot be refused by a peer's lock.
    """

    def __init__(self, lock_path: Path, index_path: Path) -> None:
        self._lock_path = lock_path
        self._index_path = index_path
        self._owner_path = _owner_path(lock_path)
        self._token: Optional[str] = None
        self._ended = False
        #: `only_if` paths whose entry was left alone.
        self.kept: Tuple[str, ...] = ()

    def _claim_owner(self) -> None:
        """Record this writer's identity beside the lock so a later acquire can tell a dead
        writer from a live one. Registered before the file is written: a peer that reads the
        file always finds the token."""
        token = f"{os.getpid()}-{threading.get_ident()}-{next(_TOKENS)}"
        self._token = token
        with _HOLDERS_GUARD:
            _HOLDERS[token] = _Holder()
        self._owner_path.write_text(
            json.dumps({"pid": os.getpid(), "token": token}), encoding="utf-8"
        )

    def _release_owner(self) -> None:
        token, self._token = self._token, None
        if token is not None:
            with _HOLDERS_GUARD:
                _HOLDERS.pop(token, None)
        try:
            self._owner_path.unlink()
        except OSError:
            pass

    def abort(self) -> None:
        """Release the lock; idempotent, and a no-op once `publish()` succeeded."""
        if self._ended:
            return
        self._ended = True
        with _HOLDERS_GUARD:
            reaped = self._token is not None and self._token not in _HOLDERS
        if reaped:
            # `_recover_dead_writer` took this lock over; the files now belong to its successor.
            self._token = None
            return
        # Owner first: a lock with no owner file reads as busy, never as a reapable orphan.
        self._release_owner()
        try:
            self._lock_path.unlink()
        except OSError:
            pass

    def __del__(self) -> None:
        # An abandoned PreparedSplice (op timed out, thread dropped it) frees its own lock.
        try:
            self.abort()
        except Exception:  # noqa: BLE001 -- interpreter teardown
            pass

    def held(self) -> bool:
        """False once an acquirer reclaimed this lock (the dispatch was abandoned); the files
        then belong to the successor and `publish()` refuses."""
        with _HOLDERS_GUARD:
            return self._token is not None and self._token in _HOLDERS

    def _begin_publish(self) -> bool:
        with _HOLDERS_GUARD:
            holder = _HOLDERS.get(self._token) if self._token is not None else None
            if holder is None:
                return False
            holder.publishing = True
            return True

    def publish(self) -> None:
        # Abort only on failure: after a successful rename the lock path is free, and a peer may
        # already hold a fresh `index.lock` there that `abort()` would delete.
        if not self._begin_publish():
            self.abort()
            raise IndexWriteError(
                "index.lock was reclaimed after the dispatch was abandoned; index not written"
            )
        try:
            self._release_owner()
            self._publish()
        except BaseException:
            self.abort()
            raise
        self._ended = True

    def _publish(self) -> None:
        lock_path, index_path = self._lock_path, self._index_path
        if not _replace_with_retry(lock_path, index_path):
            _raise_stale(index_path)


_OWNER_SUFFIX = ".owner"
_TOKENS = itertools.count(1)
_HOLDERS_GUARD = threading.Lock()


class _Holder:
    """A live in-process lock holder. `publishing` is set under `_HOLDERS_GUARD` by the holder's
    own `publish()`; from then on no reaper may take the lock, because the rename is under way."""

    def __init__(self) -> None:
        self.thread = threading.current_thread()
        self.abandon = dispatch_abandon.ACTIVE.get()
        self.publishing = False

    def reapable(self) -> bool:
        """True when this holder will never complete its splice: its thread finished, or the
        dispatcher told it the op timed out and it has not begun the publish rename."""
        if self.publishing:
            return False
        return not self.thread.is_alive() or (
            self.abandon is not None and self.abandon.is_set()
        )


_HOLDERS: Dict[str, _Holder] = {}


def _owner_path(lock_path: Path) -> Path:
    return lock_path.with_name(lock_path.name + _OWNER_SUFFIX)


def _pid_gone(pid: int) -> bool:
    """True only when the OS positively reports no such process; any doubt reads as alive.
    Not `session_registry.pid_alive`: that reads doubt as dead, the unsafe direction for a lock."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() == 87  # ERROR_INVALID_PARAMETER: no such pid
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value != 259  # STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _recover_dead_writer(lock_path: Path) -> bool:
    """Remove `lock_path` when its owner file proves the writer is gone: a dead pid, or this
    process with the owning thread finished. No owner file (git.exe's lock, a legacy lock) or any
    doubt returns False. Never age-based: a slow live writer keeps its lock."""
    owner = _owner_path(lock_path)
    try:
        info = json.loads(owner.read_text(encoding="utf-8"))
        pid, token = int(info["pid"]), str(info["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if pid == os.getpid():
        with _HOLDERS_GUARD:
            holder = _HOLDERS.get(token)
            gone = holder is None or holder.reapable()
            if gone:
                _HOLDERS.pop(token, None)
    else:
        gone = _pid_gone(pid)
    if not gone:
        return False
    # Rename claims the recovery: of two racing recoverers only one wins the owner file, so the
    # loser cannot delete a lock the winner's acquire has just retaken.
    claimed = owner.with_name(f"{owner.name}.reap-{os.getpid()}-{threading.get_ident()}")
    try:
        os.replace(owner, claimed)
    except OSError:
        return False
    try:
        claimed.unlink()
    except OSError:
        pass
    try:
        lock_path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# A live writer closes its handle before renaming the lock into place, so for that instant a
# live lock is ownerless AND unheld; the floor keeps the reclaim off that window. One stat, no sleep.
_OWNERLESS_RECLAIM_FLOOR_SEC = 2.0


def _held_open_linux(path: Path) -> bool:
    """Scan /proc/<pid>/fd for a link to `path`'s inode. A pid of this uid whose fds cannot be read
    is held; a pid of another uid or one that vanished mid-scan cannot be this user's writer."""
    want = os.stat(path)
    me = os.getuid()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        fd_dir = f"/proc/{entry.name}/fd"
        try:
            fds = os.listdir(fd_dir)
        except FileNotFoundError:
            continue
        except PermissionError:
            try:
                if os.stat(entry.path).st_uid == me:
                    return True
            except FileNotFoundError:
                pass
            continue
        for fd in fds:
            try:
                st = os.stat(f"{fd_dir}/{fd}")
            except OSError:
                continue  # the fd closed mid-scan, or it is not a file
            if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
                return True
    return False


def _held_open_macos(path: Path) -> bool:
    """libproc scan: every vnode fd of every process, matched by (dev, ino). ~10ms, no spawn.
    A same-uid process whose fd table cannot be read, or an fd read that fails for any reason but
    EPERM (a hardened daemon refusing to describe its own vnode) or a vanished fd, reads as held."""
    import ctypes
    import ctypes.util
    import errno

    lib = ctypes.CDLL(ctypes.util.find_library("proc") or "libproc.dylib", use_errno=True)
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
    ]
    lib.proc_pidfdinfo.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
    ]
    proc_all_pids, pidlistfds, pidfdvnodeinfo, pidtbsdinfo, fdtype_vnode = 1, 1, 1, 3, 1
    fd_entry = struct.Struct("=iI")
    want = os.stat(path)
    want_key = (want.st_dev & 0xFFFFFFFF, want.st_ino)
    me = os.getuid()

    size = lib.proc_listpids(proc_all_pids, 0, None, 0)
    if size <= 0:
        return True
    pids = (ctypes.c_int * (size // 4 + 64))()
    size = lib.proc_listpids(proc_all_pids, 0, pids, ctypes.sizeof(pids))
    if size <= 0 or size >= ctypes.sizeof(pids):
        return True
    info = ctypes.create_string_buffer(256)
    for pid in pids[: size // 4]:
        if pid <= 0:
            continue
        need = lib.proc_pidinfo(pid, pidlistfds, 0, None, 0)
        table = ctypes.create_string_buffer(need + 16 * fd_entry.size) if need > 0 else None
        got = lib.proc_pidinfo(pid, pidlistfds, 0, table, ctypes.sizeof(table)) if table else -1
        if got <= 0 or got >= ctypes.sizeof(table):
            err = ctypes.get_errno()
            if err == errno.ESRCH:
                continue
            seen = lib.proc_pidinfo(pid, pidtbsdinfo, 0, info, ctypes.sizeof(info))
            if seen >= 24 and struct.unpack_from("=I", info, 20)[0] == me:
                return True  # a same-uid process whose fd table is closed to us is a doubt
            continue  # another uid, or opaque even to bsdinfo: not this user's writer
        for off in range(0, got - fd_entry.size + 1, fd_entry.size):
            fd, fdtype = fd_entry.unpack_from(table, off)
            if fdtype != fdtype_vnode:
                continue
            ctypes.set_errno(0)
            if lib.proc_pidfdinfo(pid, fd, pidfdvnodeinfo, info, ctypes.sizeof(info)) < 40:
                if ctypes.get_errno() in (errno.EPERM, errno.EBADF, errno.ESRCH):
                    continue
                return True
            # proc_fileinfo (24 bytes) then vinfo_stat: vst_dev u32 at 24, vst_ino u64 at 32.
            if (struct.unpack_from("=I", info, 24)[0], struct.unpack_from("=Q", info, 32)[0]) == want_key:
                return True
    return False


def _lock_held_open(path: Path) -> bool:
    """True when any process may hold `path` open. Windows: an exclusive-share open succeeds only
    if nobody holds it. Linux: /proc fd scan. macOS: libproc. No spawn. Any doubt or unknown
    platform is True."""
    if os.name != "nt":
        try:
            if sys.platform.startswith("linux"):
                return _held_open_linux(path)
            if sys.platform == "darwin":
                return _held_open_macos(path)
        except Exception:  # noqa: BLE001 -- doubt reads as held
            pass
        return True
    try:
        import ctypes
        from ctypes import wintypes

        create = ctypes.windll.kernel32.CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        handle = create(str(path), 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, share 0, OPEN_EXISTING
        if handle is None or handle == wintypes.HANDLE(-1).value:
            return True
        ctypes.windll.kernel32.CloseHandle(handle)
        return False
    except Exception:  # noqa: BLE001 -- doubt reads as held
        return True


def _reclaim_ownerless_lock(lock_path: Path) -> bool:
    """Move an ownerless, unheld, non-fresh `lock_path` aside and log it; False on any doubt.
    Never deletes: the bytes stay at `index.lock.reclaimed-*` for diagnosis."""
    if _owner_path(lock_path).exists():
        return False
    try:
        st = lock_path.stat()
        # A live writer in its close-to-rename window has already written the whole index, so an
        # empty, unheld, ownerless lock has no writer at any age; a non-empty one keeps the floor.
        if st.st_size != 0 and time.time() - st.st_mtime < _OWNERLESS_RECLAIM_FLOOR_SEC:
            return False
        if _lock_held_open(lock_path):
            return False
        if _owner_path(lock_path).exists():
            return False
        again = lock_path.stat()
        if (again.st_dev, again.st_ino, again.st_size, again.st_mtime_ns) != (
            st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
        ):
            return False  # a fresh lock at the same path is a different writer's
        now = datetime.now(timezone.utc)
        dest = lock_path.with_name(
            f"{lock_path.name}.reclaimed-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
        )
        os.replace(lock_path, dest)
    except OSError:
        return False
    log = lock_path.with_name("lock-reap.log")
    try:
        with open(log, "a", encoding="utf-8", newline="\n") as f:
            f.write(
                f"[{now.strftime('%Y-%m-%dT%H:%M:%SZ')}] reclaimed ownerless unheld "
                f"{lock_path} ({st.st_size} bytes) -> {dest}\n"
            )
        from coordinator_core.session.declared_writes import declare_write

        declare_write(log)
    except OSError:
        pass  # the lock is already moved aside; a lost log line must not re-strand the commit
    return True


def _raise_stale(index_path: Path) -> None:
    """The rename onto `.git/index` failed (a Windows reader held it): a typed stale-index report,
    not a bare `PermissionError`. When a ref moved first, the commit already landed."""
    raise IndexStaleAfterCommit(
        f"{index_path} could not be updated -- a peer held it. The "
        f"commit LANDED; only the shared index is stale. `git status` "
        f"may misreport these paths until any index write refreshes it."
    )
