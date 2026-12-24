"""coordinator_core.git.git_state -- an in-process reader for the pieces of
git state a commit-path caller actually needs (staged index, HEAD sha, HEAD
tree blobs). `head_blobs` routes through `read_tree_spine`'s in-process
tree-spine walk rather than spawning `git ls-tree` -- see that function's
own call site in `head_blobs` for the mode-admission rule a caller needs
(gitlink `160000` is a blob-equivalent leaf, not a directory to descend
into).

This module hand-parses `.git/index` (v2/v3/v4) and `.git/HEAD` directly: plain file reads, no spawn.

MANDATORY REUSE, BLOCKING:
    - Path resolution routes through `coordinator_core.git.git_dir`, never a
      hand-joined `<repo_root>/.git/...`. `index` and `HEAD` are
      WORKTREE-PRIVATE (`resolve_git_dir`); `refs/heads/*` (loose) and
      `packed-refs` both live in the SHARED common dir
      (`resolve_git_common_dir`) -- using the private dir for either lookup
      works on a plain clone (private == common there) and mis-resolves
      silently only in a linked worktree.

THE WORKTREE HASH DOES NOT WORK, FOR RAW BYTES -- measured, not suspected.
This module never hashes on-disk bytes AS-IS and compares the result to a
git OID (`core.autocrlf`/`core.filemode`/smudge filters make that NAIVE
comparison wrong for a meaningful fraction of paths on this repo -- 326 of
400 clean tracked files MISMATCH here under `core.autocrlf=true`). No
`worktree_blob()` is provided in THIS module, deliberately: a caller here
needing a worktree-vs-git answer keeps its spawn.

SATISFIED, NOT LIFTED, ELSEWHERE: what is forbidden is hashing RAW worktree
bytes. `coordinator_core.git.content_hash.content_matches_index_sha` hashes
NORMALIZED bytes -- git's own `core.autocrlf=true`, default-attribute
checkin-side transform, reproduced in process and verified byte-identical
against real `git hash-object` over 14 shapes -- which is a different
operation with a different correctness argument, and it DECLINES (returns
`None`, caller keeps its spawn) for every path outside the exact
precondition set that verification covers (`autocrlf` not resolved to
exactly `true`, any repo-local `text`/`-text`/`eol=` attribute pin, any
`filter=` clean pipeline, or a read failure).
`coordinator_core/git/divergence.py :: diverging_paths` is the one
consumer, settling only its stat-mismatch "candidate" paths this way and
falling back to the spawn for every DECLINE. Do not re-open the RAW-bytes
question this section still forbids, and do not add a stat-based worktree
comparison to THIS module -- the normalize-then-hash path lives in
`content_hash.py`, not here, and stays scoped to the one caller above.

Negative-spec:
    - NO process-lifetime cache, NO memoisation keyed on repo root. A caller
      needing a second observation (a compare-and-swap, e.g.
      `_agree_branch_cas_refusal`) takes its pre-state as a value parameter
      and calls this module fresh for the current side; a process-lifetime
      cache here would collapse that CAS into a single stale look with the
      guard still reading green. `read_index` therefore stats the index
      file FRESH on every call BY DEFAULT (see `IndexSnapshot.stat_identity`).
    - The ONE exception: `index_read_cache_scope()` opens a cache scoped to
      a single call's lifetime (a `contextvars.ContextVar`), for callers
      that read the SAME on-disk index multiple times within one op. Every
      hit is validated against the index file's stat identity, so a write
      inside the scope is observed. A scope that opens empty is seeded from
      `_INDEX_PROCESS_LRU`, a bounded process-lifetime store keyed by the
      full stat identity, so an unchanged index is not reparsed across ops. A caller that needs the CAS
      re-observation passes
      `read_index(repo, fresh=True)`, which always stats+parses regardless
      of an open scope and never populates it --
      `_agree_branch_cas_refusal` is the one production caller that does
      this, by design.
    - Does NOT return `{}` on any parse failure. Signature mismatch,
      unsupported version, a split index, or any unmerged (`stage > 0`)
      entry all RAISE `IndexParseError` -- an empty dict reads as "nothing
      is staged", the worst possible wrong answer for every caller here.
    - The SECOND per-call exception: `head_sha` memoises under
      `call_io_scope.HEAD_NAMESPACE` while a `call_io_scope()` is open (ref
      writers invalidate it); `head_sha(repo, fresh=True)` bypasses it, same
      contract as `read_index(fresh=True)`.
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import re
import struct
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional, Sequence, Tuple, Union

from coordinator_core.git.call_io_scope import HEAD_NAMESPACE, memo, scope_open
from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
from coordinator_core.git.git_objects import _read_object, _retry_transient_read
from coordinator_core.git.run import run_git

__all__ = [
    "IndexEntry",
    "StatIdentity",
    "IndexSnapshot",
    "IndexParseError",
    "read_index",
    "read_index_paths",
    "read_index_stat_identity",
    "index_read_cache_scope",
    "index_scope_stat_key",
    "index_scope_drop",
    "index_scope_get",
    "index_scope_put",
    "head_branch",
    "head_sha",
    "ref_tips_digest",
    "read_ref_tips",
    "digest_ref_tips",
    "head_tree_sha",
    "source_sha_suffix",
    "format_source_sha_suffix",
    "read_tree_spine",
    "head_blobs",
    "PUBLISH_TRAILER_SHIPPED_HEAD",
    "PublishStamp",
    "published_stamp",
]

_SIGNATURE = b"DIRC"
_SUPPORTED_VERSIONS = (2, 3, 4)
_SHA_LEN = 20  # sha1 only; a sha256 index carries a different OID length
#: The symref prefix `head_branch` strips to match `git rev-parse
#: --abbrev-ref HEAD`. A symref outside this namespace is returned whole --
#: git does not abbreviate those to a bare name either.
_HEADS_PREFIX = "refs/heads/"

#: Fixed-width fields preceding the name in every entry, EXCLUDING the
#: optional v3+ extended-flags halfword: ctime(8) + mtime(8) + dev(4) +
#: ino(4) + mode(4) + uid(4) + gid(4) + size(4) + sha1(20) + flags(2) = 62.
_ENTRY_FIXED_LEN = 62


class IndexEntry(NamedTuple):
    """One staged path's identity, as `git ls-files -s` would print it."""

    mode: int
    sha: str
    stage: int


class StatIdentity(NamedTuple):
    """The index FILE's stat identity at the moment it was read -- exists so
    a caller performing a compare-and-swap can prove it re-read rather than
    reused a stale snapshot. See this module's "no cache" negative-spec.
    """

    st_mtime_ns: int
    st_size: int
    st_ino: int


class IndexSnapshot(dict):
    """`{path: IndexEntry}`, plus the `.stat_identity` the index file carried
    when this snapshot was built. A plain `dict` subclass so every existing
    `{path: IndexEntry}` consumer keeps working unmodified.
    """

    def __init__(self, entries: Dict[str, IndexEntry], stat_identity: Optional[StatIdentity]) -> None:
        super().__init__(entries)
        self.stat_identity = stat_identity


class IndexParseError(ValueError):
    """Raised instead of ever returning a partial or empty result for a
    malformed, unsupported, or unmerged index. See module negative-spec.
    """


class UnmergedIndexEntryError(IndexParseError):
    """The index parsed, but a path holds a conflict stage (`stage > 0`)."""


#: Scope-bound parse cache shared by every index reader. `None` outside any
#: `index_read_cache_scope()` -- the ordinary, still-default, fully-fresh path. A
#: `contextvars.ContextVar` rather than a module global so an async/threaded caller never leaks one
#: call's cache into a concurrent one on the same process. Entries are `{(kind, resolved index
#: path): (StatIdentity, value)}`; a hit counts only while the index file's current stat identity
#: equals the stored one, so a write to the index inside the scope forces a reparse. Kinds:
#: `snapshot` (`read_index`), `paths` (`read_index_paths`), `walk` (`git_index.parse_index_identity`).
_INDEX_CALL_CACHE: "contextvars.ContextVar[Optional[Dict[Tuple[str, Path], tuple]]]" = (
    contextvars.ContextVar("_index_call_cache", default=None)
)


@contextmanager
def index_read_cache_scope() -> Iterator[None]:
    """Open the scope-bound index parse cache for the lifetime of this `with` block.

    Inside it, `read_index`, `read_index_paths` and `git_index.parse_index_identity` parse the
    index at most once per distinct index stat identity `(st_mtime_ns, st_size, st_ino,
    st_ctime_ns)`: each lookup stats `.git/index` first and serves a hit only when the identity
    still matches, so any write to the index (git replaces it by rename) is observed by the next
    read. A scope opened while another is open JOINS it (one shared cache, no shadowing); that is
    safe only because every hit is stat-validated. Racy-index rule: a parse of an index whose
    mtime is within `RACY_WINDOW_NS` of the parse is never cached, so it reparses on every read
    until the index is older than the parse; the index writers in `git/commit.py` also call
    `index_scope_drop()` after writing, and any other writer relies on the stat key plus the
    racy window.

    `read_index(repo, fresh=True)` and `read_index_stat_identity` ignore the scope entirely (the
    compare-and-swap re-observation); outside a scope every reader parses fresh. The scope's own
    cache dies with its `with` block; a parse stored in it is also kept in `_INDEX_PROCESS_LRU`
    and served to a later scope only under the identical stat identity.
    """
    if _INDEX_CALL_CACHE.get() is not None:
        yield
        return
    token = _INDEX_CALL_CACHE.set({})
    try:
        yield
    finally:
        _INDEX_CALL_CACHE.reset(token)


class ScopeKey(NamedTuple):
    """The index file's stat identity as the scope cache keys it: `StatIdentity` plus `st_ctime_ns`,
    which an in-place rewrite that restores mtime still moves."""

    st_mtime_ns: int
    st_size: int
    st_ino: int
    st_ctime_ns: int


#: Filesystem timestamp granularity assumed by the racy-index guard (git's own rule): an index
#: whose mtime is within this window of a parse may still be rewritten without moving its stat.
RACY_WINDOW_NS = 2_000_000_000


def index_scope_stat_key(index_path: Path) -> Optional[ScopeKey]:
    """The scope key of ``index_path`` now, or `None` when the file is absent or unstat-able
    (the caller then does not consult or fill the scope)."""
    try:
        st = index_path.stat()
    except OSError:
        return None
    return ScopeKey(
        st_mtime_ns=st.st_mtime_ns, st_size=st.st_size, st_ino=st.st_ino, st_ctime_ns=st.st_ctime_ns
    )


#: Process-lifetime parses `{(kind, index path, ScopeKey): value}`, newest last, at most
#: `_INDEX_PROCESS_LRU_MAX`. Filled only by `index_scope_put` (so only a non-racy parse) and read only by
#: `index_scope_get` inside an open scope; the full `ScopeKey` in the key makes a rewritten index a miss.
_INDEX_PROCESS_LRU: "OrderedDict[Tuple[str, Path, ScopeKey], Any]" = OrderedDict()
_INDEX_PROCESS_LRU_MAX = 8
_INDEX_PROCESS_LRU_LOCK = threading.Lock()


def index_scope_drop() -> None:
    """Empty the open scope's cache (no-op outside a scope) and the process LRU. Every engine writer of
    `.git/index` calls this after writing, so a read after the write never serves a pre-write parse."""
    with _INDEX_PROCESS_LRU_LOCK:
        _INDEX_PROCESS_LRU.clear()
    cache = _INDEX_CALL_CACHE.get()
    if cache is not None:
        cache.clear()


def index_scope_get(kind: str, index_path: Path, key: Optional[ScopeKey]) -> Optional[Any]:
    """The open scope's value of ``kind`` for ``index_path`` when stored under the identity ``key``,
    else `None` (no scope open, a miss, a stale identity, or ``key`` is `None`)."""
    cache = _INDEX_CALL_CACHE.get()
    if cache is None or key is None:
        return None
    hit = cache.get((kind, index_path))
    if hit is not None and hit[0] == key:
        return hit[1]
    lru_key = (kind, index_path, key)
    with _INDEX_PROCESS_LRU_LOCK:
        value = _INDEX_PROCESS_LRU.get(lru_key)
        if value is not None:
            _INDEX_PROCESS_LRU.move_to_end(lru_key)
    if value is not None:
        cache[(kind, index_path)] = (key, value)
    return value


def index_scope_put(kind: str, index_path: Path, key: Optional[ScopeKey], value: object) -> None:
    """Store ``value`` in the open scope under the identity ``key``, only when ``key`` is the
    file's identity again now (the bytes were read between two equal stats, so the label is not
    newer than the bytes) and the index is not racy: an index whose mtime is at or after
    now minus `RACY_WINDOW_NS` is never stored, so it reparses on every read until it is older
    than the parse (git's racy-index rule)."""
    cache = _INDEX_CALL_CACHE.get()
    if cache is None or key is None or index_scope_stat_key(index_path) != key:
        return
    if key.st_mtime_ns >= time.time_ns() - RACY_WINDOW_NS:
        return
    cache[(kind, index_path)] = (key, value)
    with _INDEX_PROCESS_LRU_LOCK:
        _INDEX_PROCESS_LRU[(kind, index_path, key)] = value
        _INDEX_PROCESS_LRU.move_to_end((kind, index_path, key))
        while len(_INDEX_PROCESS_LRU) > _INDEX_PROCESS_LRU_MAX:
            _INDEX_PROCESS_LRU.popitem(last=False)


def read_index(repo: Union[str, Path], *, fresh: bool = False) -> IndexSnapshot:
    """Parse `resolve_git_dir(repo)/index` directly (no `git` spawn) into an
    `IndexSnapshot` -- `{path: IndexEntry(mode, sha, stage)}` plus the index
    file's `stat_identity`.

    By default (`fresh=False`) this stats+parses the index FRESH on every call UNLESS an
    `index_read_cache_scope()` is open, where a call serves the first parse of the same index stat
    identity. `fresh=True` forces a real disk read and skips populating the scope --
    `_agree_branch_cas_refusal` always does this.

    Handles index v2, v3 (extended per-entry flags) and v4 (name
    prefix-compression). Raises `IndexParseError` -- never returns `{}` --
    on: a bad signature, an unsupported version, a split index (a `link`
    extension or a sibling `sharedindex.*` file), any entry with
    `stage > 0` (unmerged; a conflicted path must never read as "staged"),
    or a walk that does not land exactly on the start of the extension
    region.

    An absent index file (an unborn repo before the first `git add`) is the one legitimate
    empty-result case: an empty `IndexSnapshot` with `stat_identity=None`.
    """
    gitdir = resolve_git_dir(repo)
    index_path = gitdir / "index"

    scoped = not fresh and _INDEX_CALL_CACHE.get() is not None
    pre = index_scope_stat_key(index_path) if scoped else None
    cached = index_scope_get("snapshot", index_path, pre)
    if cached is not None:
        return cached
    walk = index_scope_get("walk", index_path, pre)
    if walk is not None and not walk[1] and not any(True for _ in _iter_sharedindex_siblings(gitdir)):
        snapshot = IndexSnapshot({n: IndexEntry(mode=e.mode, sha=e.sha, stage=0) for n, e in walk[0].items()}, StatIdentity(*pre[:3]))
        index_scope_put("snapshot", index_path, pre, snapshot)
        return snapshot

    try:
        # Retried: a transient read failure must not become the `IndexParseError` that
        # collapses the staged-content guard to `[]`.
        raw = _retry_transient_read(index_path.read_bytes)
    except FileNotFoundError:
        return IndexSnapshot({}, None)
    except OSError as exc:
        raise IndexParseError(f"could not read {index_path}: {exc}") from exc

    for sibling in _iter_sharedindex_siblings(gitdir):
        raise IndexParseError(
            f"split index detected ({sibling.name} present alongside "
            f"{index_path}); this module refuses to guess which half is "
            "authoritative"
        )

    st = _retry_transient_read(index_path.stat)
    stat_identity = StatIdentity(
        st_mtime_ns=st.st_mtime_ns, st_size=st.st_size, st_ino=st.st_ino
    )

    entries = _parse_index_bytes(raw, index_path=index_path)
    snapshot = IndexSnapshot(entries, stat_identity)
    index_scope_put("snapshot", index_path, pre, snapshot)
    return snapshot


def read_index_paths(repo: Union[str, Path]) -> frozenset:
    """The tracked path set of `resolve_git_dir(repo)/index`, without the per-entry objects
    `read_index` builds. Raises `IndexParseError` on exactly the inputs `read_index` raises on;
    an absent index file is the empty set. Fresh means it reflects the index on disk now: outside
    a scope it parses every call; inside an `index_read_cache_scope()` the stat identity key
    guarantees a hit is the current index, and a same-identity `read_index` snapshot or
    `parse_index_identity` walk answers it without a second parse.
    """
    gitdir = resolve_git_dir(repo)
    index_path = gitdir / "index"

    pre = index_scope_stat_key(index_path) if _INDEX_CALL_CACHE.get() is not None else None
    cached = index_scope_get("paths", index_path, pre)
    if cached is not None:
        return cached
    snapshot = index_scope_get("snapshot", index_path, pre)
    if snapshot is not None:
        return frozenset(snapshot)
    walk = index_scope_get("walk", index_path, pre)
    if walk is not None and not walk[1]:
        return frozenset(walk[0])

    try:
        raw = _retry_transient_read(index_path.read_bytes)
    except FileNotFoundError:
        return frozenset()
    except OSError as exc:
        raise IndexParseError(f"could not read {index_path}: {exc}") from exc
    for sibling in _iter_sharedindex_siblings(gitdir):
        raise IndexParseError(
            f"split index detected ({sibling.name} present alongside "
            f"{index_path}); this module refuses to guess which half is "
            "authoritative"
        )
    paths = frozenset(_parse_index_bytes(raw, index_path=index_path, paths_only=True))
    index_scope_put("paths", index_path, pre, paths)
    return paths


def read_index_stat_identity(repo: Union[str, Path]) -> Optional[StatIdentity]:
    """`read_index(repo, fresh=True).stat_identity` from a single `Path.stat()`, without
    reading or parsing the index body -- for a CAS re-observation that only needs the identity.

    Negative-spec:
        - UNCONDITIONALLY FRESH: never consults or fills `_INDEX_CALL_CACHE`; a memoised
          identity would defeat the proof that THIS call touched the filesystem.
        - Same split-index refusal as `read_index`: a `sharedindex.*` sibling raises
          `IndexParseError`, so a re-observation against a split index cannot silently succeed.
        - `None` for an absent index file (unborn repo), matching `read_index`; not a raise.
    """
    gitdir = resolve_git_dir(repo)
    index_path = gitdir / "index"

    for sibling in _iter_sharedindex_siblings(gitdir):
        raise IndexParseError(
            f"split index detected ({sibling.name} present alongside "
            f"{index_path}); this module refuses to guess which half is "
            "authoritative"
        )

    try:
        # The CAS re-observation's own read. Same transient, same ladder.
        st = _retry_transient_read(index_path.stat)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise IndexParseError(f"could not read {index_path}: {exc}") from exc

    return StatIdentity(st_mtime_ns=st.st_mtime_ns, st_size=st.st_size, st_ino=st.st_ino)


def _iter_sharedindex_siblings(gitdir: Path):
    try:
        yield from gitdir.glob("sharedindex.*")
    except OSError:
        return


def _parse_index_bytes(raw: bytes, *, index_path: Path, paths_only: bool = False) -> Dict[str, IndexEntry]:
    """`paths_only` skips the mode and sha decode and maps each path to `None`; every
    validation, including the unmerged-stage refusal, runs identically."""
    if len(raw) < 12:
        raise IndexParseError(f"{index_path}: truncated header ({len(raw)} bytes)")

    signature = raw[0:4]
    version, entry_count = struct.unpack(">II", raw[4:12])

    if signature != _SIGNATURE:
        raise IndexParseError(
            f"{index_path}: bad signature {signature!r}, expected {_SIGNATURE!r}"
        )
    if version not in _SUPPORTED_VERSIONS:
        raise IndexParseError(
            f"{index_path}: unsupported index version {version} "
            f"(supported: {_SUPPORTED_VERSIONS})"
        )

    if paths_only and version != 4:
        fast = _fast_index_paths(raw, entry_count)
        if fast is not None:
            _extension_region_start(raw, fast[1], index_path=index_path)
            _reject_link_extension(raw, fast[1], index_path=index_path)
            return fast[0]

    entries: Dict[str, IndexEntry] = {}
    offset = 12
    prev_name = b""

    for _ in range(entry_count):
        entry_start = offset
        if offset + _ENTRY_FIXED_LEN > len(raw):
            raise IndexParseError(f"{index_path}: truncated entry at offset {offset}")

        if not paths_only:
            mode = struct.unpack(">I", raw[offset + 24 : offset + 28])[0]
            sha = raw[offset + 40 : offset + 60].hex()
        flags = struct.unpack(">H", raw[offset + 60 : offset + 62])[0]
        offset += _ENTRY_FIXED_LEN

        stage = (flags >> 12) & 0x3
        extended = bool(flags & 0x4000)
        name_len_field = flags & 0x0FFF

        if extended:
            if version < 3:
                raise IndexParseError(
                    f"{index_path}: extended-flags bit set on a v{version} index"
                )
            if offset + 2 > len(raw):
                raise IndexParseError(f"{index_path}: truncated extended flags at {offset}")
            offset += 2  # extra flags carried but not needed by any caller here

        if version == 4:
            strip_len, offset = _decode_varint(raw, offset, index_path=index_path)
            nul = raw.index(b"\x00", offset)
            suffix = raw[offset:nul]
            base = prev_name[: len(prev_name) - strip_len] if strip_len else prev_name
            name = base + suffix
            offset = nul + 1
            prev_name = name
        else:
            nul = raw.index(b"\x00", offset)
            name = raw[offset:nul]
            if name_len_field != 0x0FFF and len(name) != name_len_field:
                raise IndexParseError(
                    f"{index_path}: name-length mismatch at offset {entry_start} "
                    f"(flags said {name_len_field}, NUL-scan found {len(name)})"
                )
            entry_len = (offset - entry_start) + len(name) + 1
            padding = (8 - (entry_len % 8)) % 8
            offset = nul + 1 + padding

        if stage != 0:
            raise UnmergedIndexEntryError(
                f"{index_path}: entry {name!r} is unmerged (stage {stage}); "
                "a conflicted path must never read as staged"
            )

        path = name.decode("utf-8", "surrogateescape")
        entries[path] = None if paths_only else IndexEntry(mode=mode, sha=sha, stage=stage)

    _extension_region_start(raw, offset, index_path=index_path)
    _reject_link_extension(raw, offset, index_path=index_path)

    return entries


_FLAGS_AT = struct.Struct(">H").unpack_from


def _fast_index_paths(raw: bytes, entry_count: int) -> Optional[Tuple[frozenset, int]]:
    """``(frozenset of paths, offset after the last entry)`` for a v2/v3 index whose entries all carry a
    plain stage-0, non-extended flags word with a name-length field below 0xFFF, the name
    NUL-terminated exactly at that length; `None` on any other shape (including a truncation), so
    the caller walks it with every validation and refusal."""
    names = []
    append = names.append
    offset = 12
    try:
        for _ in range(entry_count):
            flags = _FLAGS_AT(raw, offset + 60)[0]
            name_len = flags & 0x0FFF
            if flags & 0x7000 or name_len == 0x0FFF:
                return None
            start = offset + _ENTRY_FIXED_LEN
            end = start + name_len
            if raw[end]:
                return None
            append(raw[start:end])
            offset += (_ENTRY_FIXED_LEN + 8 + name_len) & ~7
    except (IndexError, struct.error):
        return None
    paths = b"\x00".join(names).decode("utf-8", "surrogateescape").split("\x00")
    if len(paths) != entry_count:
        return None
    return frozenset(paths), offset


def _extension_region_start(raw: bytes, offset: int, *, index_path: Path) -> None:
    """Validate that `offset` (the entry-walk's landing point) lands on a
    plausible extension-region boundary: either exactly at the trailing
    checksum (no extensions) or at the start of a well-formed
    `(signature, size, data)` extension chain that runs cleanly to the
    checksum. Enforcement is entirely by RAISE (`IndexParseError` on a
    truncated header, a malformed signature, or an extension that overruns
    the checksum) -- there is no return value a caller can compare against
    to detect a bad boundary; not raising IS the pass signal. The return
    value here is not meaningful and callers must not compare against it.
    """
    remaining = len(raw) - offset
    if remaining < _SHA_LEN:
        raise IndexParseError(
            f"{index_path}: only {remaining} bytes left at offset {offset}, "
            f"short of the trailing {_SHA_LEN}-byte checksum"
        )
    if remaining == _SHA_LEN:
        return

    cursor = offset
    while len(raw) - cursor > _SHA_LEN:
        if len(raw) - cursor < 8:
            raise IndexParseError(
                f"{index_path}: truncated extension header at offset {cursor}"
            )
        sig = raw[cursor : cursor + 4]
        if not sig.isalpha() or not sig.isupper():
            raise IndexParseError(
                f"{index_path}: offset {cursor} is not a well-formed extension "
                f"signature ({sig!r})"
            )
        size = struct.unpack(">I", raw[cursor + 4 : cursor + 8])[0]
        cursor += 8 + size
        if cursor > len(raw) - _SHA_LEN:
            raise IndexParseError(
                f"{index_path}: extension {sig!r} at offset {offset} overruns "
                "the trailing checksum"
            )


def _reject_link_extension(raw: bytes, offset: int, *, index_path: Path) -> None:
    cursor = offset
    while len(raw) - cursor > _SHA_LEN:
        sig = raw[cursor : cursor + 4]
        size = struct.unpack(">I", raw[cursor + 4 : cursor + 8])[0]
        if sig == b"link":
            raise IndexParseError(
                f"{index_path}: 'link' extension present -- this is a split "
                "index and this module refuses to guess which half is "
                "authoritative"
            )
        cursor += 8 + size


def _decode_varint(raw: bytes, offset: int, *, index_path: Path) -> Tuple[int, int]:
    """Git's index-v4 name-compression varint: MSB-set means "more bytes",
    and each continuation byte contributes `((val + 1) << 7) | (byte & 0x7f)`
    -- NOT the plain "concatenate low 7 bits" LEB128 shape. See
    `Documentation/technical/index-format.txt`'s `decode_varint`.
    """
    if offset >= len(raw):
        raise IndexParseError(f"{index_path}: truncated v4 name-offset varint at {offset}")
    c = raw[offset]
    offset += 1
    val = c & 0x7F
    while c & 0x80:
        if offset >= len(raw):
            raise IndexParseError(f"{index_path}: truncated v4 name-offset varint at {offset}")
        c = raw[offset]
        offset += 1
        val = ((val + 1) << 7) | (c & 0x7F)
    return val, offset


def head_branch(repo: Union[str, Path]) -> Optional[str]:
    """The current branch NAME -- what `git rev-parse --abbrev-ref HEAD`
    reports -- read from `resolve_git_dir(repo)/HEAD` with no `git` spawn.

    HEAD is worktree-PRIVATE, so this reads the private gitdir and never the
    common dir (module docstring's first bullet); a linked worktree on its own
    branch must not report the main worktree's.

    Returns:
        - `"<name>"` for a symref into `refs/heads/` -- the branch name with
          the prefix stripped, matching `--abbrev-ref`'s output. This is the
          only reader here that is correct on an UNBORN branch: no ref file
          exists yet, but HEAD still names it, and `--abbrev-ref` reports it
          too. `head_sha` returns `None` for that same state, deliberately --
          the two answer different questions and disagree here on purpose.
        - `"HEAD"` for a detached HEAD, which is `--abbrev-ref`'s own literal
          answer for that state, not a sentinel invented here.
        - the full ref for a symref outside `refs/heads/`, unstripped.
        - `None` only when HEAD is unreadable or empty. Never raises.

    Deliberately NOT folded into `head_sha`: this one stops at HEAD's own contents and
    touches exactly one file.
    """
    gitdir = resolve_git_dir(repo)
    try:
        content = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None

    if not content:
        return None

    if not content.startswith("ref:"):
        return "HEAD"

    ref = content[len("ref:") :].strip()
    if not ref:
        return None
    if ref.startswith(_HEADS_PREFIX):
        return ref[len(_HEADS_PREFIX) :] or None
    return ref


def head_sha(repo: Union[str, Path], *, fresh: bool = False) -> Optional[str]:
    """Read `resolve_git_dir(repo)/HEAD`, following ONE ref hop -- HEAD's
    own `ref: refs/heads/<x>` line to `refs/heads/<x>`'s content, read from
    `resolve_git_common_dir(repo)` (refs are never worktree-private; only
    `HEAD` itself is) -- and falling back to `resolve_git_common_dir(repo)/
    packed-refs` when the loose ref file does not exist. Returns `None` for
    a detached-nothing/unborn branch (a symref whose target has no loose
    ref and no packed-refs entry), never raises on a missing HEAD.

    Inside an open `call_io_scope` the answer is memoised under
    `HEAD_NAMESPACE`, keyed on the resolved git dir; ref writers invalidate
    that namespace. `fresh=True` neither reads nor writes the memo.
    """
    if fresh or not scope_open():
        return _head_sha_uncached(repo)
    return memo(HEAD_NAMESPACE, str(resolve_git_dir(repo)), lambda: _head_sha_uncached(repo))


def _head_sha_uncached(repo: Union[str, Path]) -> Optional[str]:
    gitdir = resolve_git_dir(repo)
    try:
        content = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None

    if not content.startswith("ref:"):
        return content or None

    ref = content[len("ref:") :].strip()
    common_dir = resolve_git_common_dir(repo)
    try:
        sha = (common_dir / ref).read_text(encoding="utf-8").strip()
        if sha:
            return sha
    except OSError:
        pass

    try:
        packed_text = (common_dir / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return None

    for line in packed_text.splitlines():
        if not line or line[0] in "#^":
            continue
        sha, _, ref_name = line.partition(" ")
        if ref_name == ref:
            return sha
    return None


def _read_loose_refs(refs_root: str) -> Dict[str, str]:
    """`refs/...` name -> stripped content; symlinked directories are not followed.

    Raw `os.open`/`os.read`, not `Path` methods: a repo holds thousands of loose refs and
    callers are on a process-time budget."""
    loose: Dict[str, str] = {}
    pending = [(refs_root, "refs/")]
    while pending:
        directory, prefix = pending.pop()
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                if not entry.is_symlink():
                    pending.append((entry.path, f"{prefix}{entry.name}/"))
                continue
            if entry.name.endswith(".lock"):
                continue
            try:
                fd = os.open(entry.path, os.O_RDONLY)
                try:
                    raw = chunk = os.read(fd, 4096)
                    while len(chunk) == 4096:
                        chunk = os.read(fd, 4096)
                        raw += chunk
                finally:
                    os.close(fd)
            except OSError:
                continue
            loose[prefix + entry.name] = raw.decode("utf-8").strip()
    return loose


def read_ref_tips(repo: Union[str, Path]) -> Tuple[Optional[str], Dict[str, str], Dict[str, str]]:
    """`(head, loose, packed)` read from disk with zero spawns: HEAD's raw value (`None` when
    unreadable), each loose ref under `<common-dir>/refs/` (`*.lock` ignored), and each
    `packed-refs` entry no loose ref shadows, its peeled `^sha` line appended to the value."""
    try:
        head: Optional[str] = (resolve_git_dir(repo) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = None
    common_dir = resolve_git_common_dir(repo)
    loose = _read_loose_refs(str(common_dir / "refs"))

    packed: Dict[str, str] = {}
    try:
        packed_text = (common_dir / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        packed_text = ""
    shadowed = False
    for line in packed_text.splitlines():
        if not line or line[0] == "#":
            continue
        if line[0] == "^":
            if not shadowed and packed:
                last = next(reversed(packed))
                packed[last] += line
            continue
        sha, _, ref_name = line.partition(" ")
        shadowed = ref_name in loose
        if not shadowed:
            packed[ref_name] = sha

    return head, loose, packed


def ref_tips_digest(repo: Union[str, Path]) -> Optional[str]:
    """A sha256 hex digest over every ref tip: HEAD's raw value, each loose ref under
    `<common-dir>/refs/`, and the `packed-refs` entries (a packed ref shadowed by a loose one is
    dropped). Moves when a commit lands or a ref is created, deleted, moved or repacked. Zero
    spawns; transient `*.lock` files are ignored. Files-backend repos only: under reftable the
    digest does not move on a commit.

    `None` when HEAD is unreadable; a caller treats it as "changed", never as stable.
    """
    return digest_ref_tips(*read_ref_tips(repo))


def digest_ref_tips(head: Optional[str], loose: Dict[str, str], packed: Dict[str, str]) -> Optional[str]:
    """`ref_tips_digest` over an existing `read_ref_tips` result, for a caller that also needs
    the tips themselves."""
    if head is None:
        return None

    digest = hashlib.sha256()
    digest.update(b"HEAD\0" + head.encode("utf-8") + b"\n")
    entries = [("L", n, v) for n, v in loose.items()] + [("P", n, v) for n, v in packed.items()]
    for kind, name, value in sorted(entries, key=lambda e: (e[1], e[0])):
        digest.update(
            kind.encode() + name.encode("utf-8", "surrogateescape") + b"\0" + value.encode("utf-8") + b"\n"
        )
    return digest.hexdigest()


def source_sha_suffix(repo: Union[str, Path]) -> str:
    """The mirror-currency stamp every percolate commit subject carries:
    `" [source-head <sha12>]"` for `repo`'s HEAD, or `""` when HEAD does
    not resolve.

    THE STAMP NAMES HEAD; IT DOES NOT NAME THE PUBLISHED BYTES. publish.py
    materializes every row from the round-pinned committed ref
    (`_round_pin_source_sha` -> `_git_materialize_ref`), not the worktree.

    THE SPELLING IS THE FIX AND IS LOAD-BEARING. Do NOT shorten `-head` to
    `[source <sha>]`: that spelling reads as a claim about provenance of the
    bytes, which this stamp cannot make. What it asserts is exactly what it
    can know -- the source repo's HEAD at publish time.

    With the sha in the subject, `git -C <mirror> log -1` names the source commit the round ran from.

    IT DOES NOT ESTABLISH THAT A GIVEN FIX IS IN THE PUBLISHED BYTES. A
    `git -C <source> merge-base --is-ancestor <fix> <stamp>` query answers
    only whether the fix was in the SOURCE's history at publish time, which
    is a different question from whether the published bytes contain it --
    see the block above. Do not claim it answers that question exactly.

    Lives here, beside `head_sha`, rather than in any one publish CLI: all
    three legs that write mirror history (`publish.py`, `percolate-round.py`,
    `percolate-mirror.py`) must emit a byte-identical stamp, because a signal
    present on only SOME publish commits is worse than none -- a consumer
    reading an unstamped commit cannot tell "old publisher" from "this leg
    never stamps". Two of those legs are spawned standalone and share no
    module import path with each other, so the only reach point common to all
    three is the engine they each already bootstrap.

    Degrades to `""` on an unresolvable HEAD, never raising. Zero-spawn.
    """
    return format_source_sha_suffix(head_sha(repo))


def format_source_sha_suffix(sha: Optional[str]) -> str:
    """THE one place the stamp's bytes are spelled. `" [source-head <sha12>]"`,
    or `""` for a falsy sha.

    Split out from `source_sha_suffix` because publish.py resolves a round-pinned sha;
    `test_publish_commit_subject_names_source_sha.py` pins all three legs.
    Resolve the sha however the caller must; format it only here.
    """
    return f" [source-head {sha[:12]}]" if sha else ""


_SOURCE_HEAD_STAMP_RE = re.compile(r"\[source-head ([0-9a-f]{7,40})\]\s*$")


def parse_source_sha_suffix(subject: str) -> Optional[str]:
    """Inverse of `format_source_sha_suffix`: the sha in a subject's
    trailing `[source-head <sha>]` stamp, or None when the subject does not end
    with one. The two must change together. Zero-spawn.
    """
    m = _SOURCE_HEAD_STAMP_RE.search(subject)
    return m.group(1) if m else None


def head_tree_sha(repo: Union[str, Path]) -> Optional[str]:
    """`head_sha(repo)`, then read the HEAD commit object (loose or packed,
    via `coordinator_core.git.git_objects._read_object`) and parse its
    `tree <sha>` first line. Returns `None` -- never raises -- for an
    unresolvable HEAD, an unreadable/corrupt commit object, or a HEAD sha
    that resolves to something other than a `commit` object; a caller sees
    `None` as "take the ladder", same as every other three-valued reader in
    this module.
    """
    sha = head_sha(repo)
    if sha is None:
        return None
    info = read_commit(repo, sha)
    return info.tree if info is not None else None


class CommitInfo(NamedTuple):
    tree: str
    parents: Tuple[str, ...]
    message: str


def read_commit(repo: Union[str, Path], sha: str) -> Optional[CommitInfo]:
    """Parse commit `sha` in-process: tree, parents, message. `None` -- never
    raising -- for an unreadable object, a non-commit, or a malformed header.
    Zero-spawn.
    """
    result = _read_object(resolve_git_common_dir(repo), sha)
    if result is None:
        return None
    otype, payload = result
    if otype != "commit":
        return None
    header, _, body = payload.partition(b"\n\n")
    tree: Optional[str] = None
    parents = []
    for line in header.split(b"\n"):
        if line.startswith(b"tree "):
            tree = line[5:].decode("ascii", errors="replace").strip()
        elif line.startswith(b"parent "):
            parents.append(line[7:].decode("ascii", errors="replace").strip())
    if tree is None or len(tree) != 40 or any(len(p) != 40 for p in parents):
        return None
    return CommitInfo(tree, tuple(parents), body.decode("utf-8", errors="replace"))


class TreeChange(NamedTuple):
    status: str  # "A" | "M" | "D" | "T"
    path: str
    old_mode: Optional[int]
    old_sha: Optional[str]
    new_mode: Optional[int]
    new_sha: Optional[str]


_TREE_MODE = 0o40000


def diff_commit_trees(
    repo: Union[str, Path],
    old_commit: str,
    new_commit: str,
) -> Optional[Tuple[TreeChange, ...]]:
    """Leaf-level changes between two commits' trees (`git diff-tree -r`
    semantics, no rename detection), sorted by path. Subtrees with equal shas
    are never opened, so cost is O(changed subtrees). A mode change reports
    `T`; gitlinks (160000) are leaves. `None` when any object is unreadable. Zero-spawn.
    """
    old = read_commit(repo, old_commit)
    new = read_commit(repo, new_commit)
    if old is None or new is None:
        return None
    common_dir = resolve_git_common_dir(repo)
    out: list = []

    def load(sha: Optional[str]) -> Optional[Dict[str, Tuple[int, str]]]:
        if sha is None:
            return {}
        res = _read_object(common_dir, sha)
        if res is None or res[0] != "tree":
            return None
        return _parse_tree_entries(res[1])

    def emit_side(path: str, mode: int, sha: str, added: bool) -> bool:
        if mode == _TREE_MODE:
            return walk(path, None if added else sha, sha if added else None)
        out.append(
            TreeChange("A", path, None, None, mode, sha)
            if added
            else TreeChange("D", path, mode, sha, None, None)
        )
        return True

    def walk(prefix: str, old_sha: Optional[str], new_sha: Optional[str]) -> bool:
        if old_sha == new_sha:
            return True
        old_entries = load(old_sha)
        new_entries = load(new_sha)
        if old_entries is None or new_entries is None:
            return False
        for name in old_entries.keys() | new_entries.keys():
            path = f"{prefix}/{name}" if prefix else name
            o = old_entries.get(name)
            n = new_entries.get(name)
            if o is not None and n is not None and o == n:
                continue
            o_tree = o is not None and o[0] == _TREE_MODE
            n_tree = n is not None and n[0] == _TREE_MODE
            if o_tree and n_tree:
                if not walk(path, o[1], n[1]):
                    return False
            elif o is not None and n is not None and not o_tree and not n_tree:
                status = "T" if o[0] != n[0] else "M"
                out.append(TreeChange(status, path, o[0], o[1], n[0], n[1]))
            else:
                if o is not None and not emit_side(path, o[0], o[1], False):
                    return False
                if n is not None and not emit_side(path, n[0], n[1], True):
                    return False
        return True

    if not walk("", old.tree, new.tree):
        return None
    out.sort(key=lambda c: c.path)
    return tuple(out)


PUBLISH_TRAILER_ROUND = "Percolate-Round"
PUBLISH_TRAILER_SOURCE_HEAD = "Percolate-Source-Head"
PUBLISH_TRAILER_SIGNATURE = "Percolate-Signature"
PUBLISH_TRAILER_SHIPPED_HEAD = "Percolate-Shipped-Head"
PUBLISH_TRAILER_PUBLISHER_HEAD = "Publisher-Head"


class PublishTrailers(NamedTuple):
    round_id: Optional[str]
    source_head: Optional[str]
    signature: Optional[str]
    shipped_head: Optional[str] = None
    publisher_head: Optional[str] = None


class PublishStamp(NamedTuple):
    """`source_head` is the carried head the stamp names; `shipped_head` is the
    source the round's content was selected from (equal to `source_head` when
    the stamp carries no separate shipped trailer)."""

    source_head: str
    shipped_head: str


def format_publish_trailers(
    *,
    round_id: str,
    source_head: Optional[str],
    signature: Optional[str],
    shipped_head: Optional[str] = None,
    publisher_head: Optional[str] = None,
) -> str:
    """`"\\n\\n"`-prefixed git-trailer block, one key per line; a falsy
    `source_head`/`signature`/`publisher_head` is omitted, as is a `shipped_head` that is falsy
    or equal to `source_head`. `publisher_head` is the commit the publisher ran from.
    Inverse of `parse_publish_trailers`.
    """
    lines = [f"{PUBLISH_TRAILER_ROUND}: {round_id}"]
    if source_head:
        lines.append(f"{PUBLISH_TRAILER_SOURCE_HEAD}: {source_head}")
    if shipped_head and shipped_head != source_head:
        lines.append(f"{PUBLISH_TRAILER_SHIPPED_HEAD}: {shipped_head}")
    if publisher_head:
        lines.append(f"{PUBLISH_TRAILER_PUBLISHER_HEAD}: {publisher_head}")
    if signature:
        lines.append(f"{PUBLISH_TRAILER_SIGNATURE}: {signature}")
    return "\n\n" + "\n".join(lines)


def parse_publish_trailers(message: str) -> PublishTrailers:
    """Publish trailers from the last two paragraphs of `message` (a
    `Session-Id` trailer appended after ours sits in the final one). Absent
    keys are `None`. Last occurrence wins. Zero-spawn.
    """
    paragraphs = [p for p in message.strip().split("\n\n") if p.strip()]
    found: Dict[str, str] = {}
    for para in paragraphs[-2:]:
        for line in para.splitlines():
            key, sep, value = line.partition(": ")
            if sep and key in (
                PUBLISH_TRAILER_ROUND,
                PUBLISH_TRAILER_SOURCE_HEAD,
                PUBLISH_TRAILER_SIGNATURE,
                PUBLISH_TRAILER_SHIPPED_HEAD,
                PUBLISH_TRAILER_PUBLISHER_HEAD,
            ):
                found[key] = value.strip()
    return PublishTrailers(
        found.get(PUBLISH_TRAILER_ROUND),
        found.get(PUBLISH_TRAILER_SOURCE_HEAD),
        found.get(PUBLISH_TRAILER_SIGNATURE),
        found.get(PUBLISH_TRAILER_SHIPPED_HEAD),
        found.get(PUBLISH_TRAILER_PUBLISHER_HEAD),
    )


def published_stamp(message: str) -> Optional[PublishStamp]:
    """The round-written stamp in `message`: `None` unless both the round and
    source-head trailers are present. `shipped_head` defaults to `source_head`.
    Zero-spawn.
    """
    t = parse_publish_trailers(message)
    if not t.round_id or not t.source_head:
        return None
    return PublishStamp(t.source_head, t.shipped_head or t.source_head)


def _parse_tree_entries(payload: bytes) -> Optional[Dict[str, Tuple[int, str]]]:
    """`<mode> <name>\\0<20-byte-sha>` repeated -- the inverse of
    `git_objects.build_tree`'s emission. Returns `None` (never raises) on
    any structural surprise -- a missing separator, a non-octal mode, a
    short trailing sha -- so a corrupt/unexpected tree object reads as
    "unreadable", not as a partial or wrong entry set.
    """
    entries: Dict[str, Tuple[int, str]] = {}
    pos = 0
    n = len(payload)
    try:
        while pos < n:
            sp = payload.index(b" ", pos)
            mode = int(payload[pos:sp], 8)
            nul = payload.index(b"\x00", sp + 1)
            name = payload[sp + 1 : nul].decode("utf-8", "surrogateescape")
            sha_bytes = payload[nul + 1 : nul + 21]
            if len(sha_bytes) != 20:
                return None
            entries[name] = (mode, sha_bytes.hex())
            pos = nul + 21
    except (ValueError, IndexError):
        return None
    return entries


def read_tree_spine(
    repo: Union[str, Path],
    paths: Sequence[str],
    *,
    root_tree_sha: Optional[str] = None,
) -> Optional[Dict[str, Dict[str, Tuple[int, str]]]]:
    """For `paths` (repo-relative), returns the tree objects along each
    path's directory spine: `{dir: {name: (mode, sha)}}`, root keyed as
    `""`, root always included. Walks ONLY the directory components each
    path actually needs -- O(path depth), never O(repo) -- reading a given
    directory's tree object at most once even when multiple `paths` share a
    prefix. Never touches `.git/index`.

    A path's own leaf component (its last `/`-segment) is never descended
    into regardless of its mode -- a gitlink (`160000`) or any other
    non-tree entry there is simply the value the caller finds in its
    parent directory's dict, not a directory this function opens.

    Returns `None` -- take the ladder -- for an unresolvable HEAD or any
    unreadable/corrupt tree object encountered along a spine (including the
    root); never returns a partial spine silently missing a directory it
    could not read.

    `root_tree_sha` (default None = HEAD's tree) walks the spine from that
    tree instead, for a ref HEAD does not name.
    """
    root_sha = root_tree_sha if root_tree_sha is not None else head_tree_sha(repo)
    if root_sha is None:
        return None
    common_dir = resolve_git_common_dir(repo)
    spine: Dict[str, Dict[str, Tuple[int, str]]] = {}
    dir_sha: Dict[str, str] = {"": root_sha}

    def _load_dir(dirpath: str) -> Optional[Dict[str, Tuple[int, str]]]:
        if dirpath in spine:
            return spine[dirpath]
        sha = dir_sha.get(dirpath)
        if sha is None:
            return None
        result = _read_object(common_dir, sha)
        if result is None:
            return None
        otype, payload = result
        if otype != "tree":
            return None
        entries = _parse_tree_entries(payload)
        if entries is None:
            return None
        spine[dirpath] = entries
        return entries

    if _load_dir("") is None:
        return None

    for path in paths:
        if not path:
            continue
        parts = path.split("/")
        cur_dir: Optional[str] = ""
        for part in parts[:-1]:
            entries = _load_dir(cur_dir)
            if entries is None:
                return None
            entry = entries.get(part)
            if entry is None or entry[0] != 0o40000:
                cur_dir = None
                break
            cur_dir = f"{cur_dir}/{part}" if cur_dir else part
            dir_sha[cur_dir] = entry[1]
        if cur_dir is not None:
            if _load_dir(cur_dir) is None:
                return None

    return spine


#: `head_blobs` memo, keyed `(repo, head_sha, paths)`, correct without invalidation. Bounded
#: (insertion-order LRU) because the warm engine is long-lived. NOT a `functools.lru_cache`:
#: the key includes `head_sha`, read at call time.
_HEAD_BLOBS_CACHE: "OrderedDict[Tuple[str, str, Tuple[str, ...]], Dict[str, Tuple[int, str]]]" = OrderedDict()
_HEAD_BLOBS_CACHE_MAX = 64


def head_blobs(repo: Union[str, Path], paths: Sequence[str]) -> Dict[str, Tuple[int, str]]:
    """`{path: (mode, sha)}` for `paths` as they exist in HEAD's tree.

    Routes through `read_tree_spine` -- an in-process walk of only the
    directory components `paths` actually need, via
    `coordinator_core.git.git_objects._read_object` -- rather than spawning
    `git ls-tree`. No `git` process, and no Windows argv-length concern --
    there is no argv to chunk once the walk never leaves this process.

    A path's own leaf entry is taken directly from its PARENT directory's
    tree dict (never descended into, regardless of its mode -- matching
    `read_tree_spine`'s own contract for a path's last `/`-segment). Mode
    `0o40000` (a directory/tree entry -- reachable only if a caller passes a
    directory pathspec) is excluded; every other mode -- a regular file, a
    symlink (`120000`), or a gitlink/submodule (`160000`) -- is admitted
    as a leaf, mirroring the former `git ls-tree` reader's own "blob or
    commit object type" admission rule (see `test_commit_gates.py`'s
    `gitlink_160000` regression: a `160000` entry MUST be admitted here,
    never silently dropped as "not a blob").

    A path absent from HEAD (untracked, repo has no commits yet, or HEAD's
    own tree is unreadable/corrupt) is simply absent from the result --
    never raises.
    """
    paths = [p for p in paths if p]
    if not paths:
        return {}

    # MEMOISED ON HEAD's OWN SHA, which makes the cache correct by
    # construction rather than by discipline: this function's whole answer is
    # a projection of HEAD's tree, so two calls that agree on `repo`, `paths`
    # and `head_sha()` cannot disagree on the result. Anything that could
    # change the answer -- a commit here, a peer's commit, a branch switch,
    # a reset -- moves HEAD, changes the key, and misses. Nothing invalidates
    # by hand, so nothing can forget to.
    #
    # `head_sha()` is spawn-free (it reads `.git/HEAD` plus the loose ref or
    # `packed-refs`), so the key costs file reads, never a process.
    #
    # NOT cached when HEAD is unborn/unresolvable (`head_sha()` -> None):
    # there is no key that would distinguish one unborn state from the next,
    # so those calls fall through to the spawn exactly as before. The freshness
    # re-reads before a CAS are deliberately NOT special-cased -- they want
    # "HEAD's blobs as of now", and if HEAD has not moved the cached value IS
    # that, while if it has moved the key has changed.
    cache_key = None
    head = head_sha(repo)
    if head is not None:
        cache_key = (str(repo), head, tuple(paths))
        cached = _HEAD_BLOBS_CACHE.get(cache_key)
        if cached is not None:
            _HEAD_BLOBS_CACHE.move_to_end(cache_key)
            return dict(cached)

    result: Dict[str, Tuple[int, str]] = {}
    spine = read_tree_spine(repo, paths)
    if spine is None:
        # THE SPAWN IS THE FALLBACK, AND IT IS NOT OPTIONAL. `read_tree_spine`
        # returns None when it cannot read HEAD's tree -- an unreadable or
        # unsupported packfile, a corrupt object, a shape `_read_object`
        # declines. Continuing here with an empty `result` would return `{}`,
        # which is BYTE-IDENTICAL to the honest answer "none of these paths
        # exist in HEAD" and is consumed as exactly that:
        #
        #   `commit_gates.deletion_block_gate`'s Kept-claim leg reads an
        #   absent entry as "not at HEAD" and BLOCKS a legitimate commit.
        #
        # Worse, the memo below would then cache that empty answer under
        # HEAD's own sha, so one unreadable read poisons every caller until
        # HEAD moves. A silent wrong answer where a correct one was available
        # is not a spawn saved; it is a defect bought at 22ms discount.
        #
        # So: fall through to `ls-tree`. This is the rare arm -- the spine
        # serves the ordinary case at zero spawns -- but the op must never be
        # LESS able to answer than it was before the cut.
        from coordinator_core.git.argv_batch import _chunk_paths

        for chunk in _chunk_paths(paths):
            gr = run_git(["ls-tree", "-z", "HEAD", "--", *chunk], cwd=str(repo))
            if not gr.ok:
                continue
            for record in gr.stdout.split("\x00"):
                if not record:
                    continue
                meta, _, path = record.partition("\t")
                mode_str, obj_type, sha = meta.split(" ")
                # "blob" covers files and symlinks; "commit" is a gitlink (160000) and MUST be
                # admitted (`gitlink_160000` regression in test_commit_gates.py). Only "tree" is excluded.
                if obj_type not in ("blob", "commit"):
                    continue
                result[path] = (int(mode_str, 8), sha)
    else:
        for path in paths:
            parts = path.split("/")
            dirpath = "/".join(parts[:-1])
            leaf = parts[-1]
            entries = spine.get(dirpath)
            if entries is None:
                continue
            entry = entries.get(leaf)
            if entry is None:
                continue
            mode, sha = entry
            # `0o40000` is a directory/tree entry -- excluded; every other mode (blob, symlink,
            # gitlink) is a leaf and is admitted.
            if mode == 0o40000:
                continue
            result[path] = (mode, sha)

    if cache_key is not None:
        _HEAD_BLOBS_CACHE[cache_key] = dict(result)
        while len(_HEAD_BLOBS_CACHE) > _HEAD_BLOBS_CACHE_MAX:
            _HEAD_BLOBS_CACHE.popitem(last=False)
    # A COPY out, always: callers mutate what they get back.
    return dict(result)
