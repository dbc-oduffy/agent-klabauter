"""coordinator_core.git.git_index -- an in-process, scoped reader for the
"is this handful of paths modified/deleted/clean" question a commit-path
caller asks before it decides whether to spawn anything at all.

`git status --porcelain` is O(worktree) no matter how narrow the pathspec --
it refreshes the whole index and walks every tracked directory before
filtering output down, to answer a question about the caller's OWN
pathspec, typically a handful of paths. The op never needs that: it needs a
stat per path plus an index lookup, which is exactly what git's own
`ce_match_stat` fast path does before it considers hashing a candidate.

REFUSES index v4 explicitly. `coordinator_core.git.git_index` is a
SEPARATE, NARROWER parser from `coordinator_core.git.git_state` (which
supports v2/v3/v4 for the `(mode, sha, stage)` identity a staged-content
caller needs) -- do not merge them. This module's own value tuple is
`(mode, size, mtime)`, projected off the SAME fixed-width entry layout, and
v4's name prefix-compression is exactly the kind of "guess a byte offset
right or read the wrong path" hazard the module docstring on `git_state`
warns about. A wrong parse here would read as a fast wrong clean/modified
verdict -- worse than the spawn it replaces. `read_index_status` therefore
RAISES `IndexV4Unsupported` rather than attempting the varint-prefix walk;
a caller hitting it falls back to its spawn, same as any other
`IndexParseError` from the sibling module.

Negative-spec:
    - NO worktree hashing. Same rationale as `git_state`'s "THE WORKTREE
      HASH DOES NOT WORK" section: a `candidate` verdict (stat mismatch)
      is exactly as far as `scoped_status` goes -- settling it needs a
      content hash, which is the caller's job, not this module's.
    - NO process-lifetime cache anywhere in this module. Every call
      re-reads `.git/index` and re-stats the worktree paths fresh -- see
      `git_state.read_index`'s identical rationale (a cached scoped-status
      answer is the same partial-stage hazard class as a cached
      full-index snapshot).
    - `scoped_status`/`parse_index_stat` do NOT spawn `git` -- every path
      there is a file read or an `os.stat`.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Collection, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

from coordinator_core.git.git_objects import _retry_transient_read
from coordinator_core.git.git_dir import resolve_git_dir

__all__ = [
    "IndexStatusEntry",
    "IndexIdentity",
    "IndexFlaggedIdentity",
    "IndexParseError",
    "IndexV4Unsupported",
    "parse_index_stat",
    "parse_index_identity",
    "scoped_index_identity",
    "locate_identities",
    "locate_entries",
    "locate_selective",
    "scoped_status",
]

_SIGNATURE = b"DIRC"
_SUPPORTED_VERSIONS = (2, 3)
#: ctime(8) mtime(8) dev(4) ino(4) mode(4) uid(4) gid(4) size(4) sha1(20)
#: flags(2) = 62, EXCLUDING the optional v3 extended-flags halfword --
#: identical layout to `git_state._ENTRY_FIXED_LEN`.
_ENTRY_FIXED_LEN = 62


class IndexStatusEntry(NamedTuple):

    mode: int
    size: int
    mtime: int
    mtime_nsec: int = 0


class IndexIdentity(NamedTuple):

    mode: int
    sha: str
    size: int
    mtime: int
    mtime_nsec: int = 0


class IndexFlaggedIdentity(NamedTuple):
    """`IndexIdentity` plus assume-valid, skip-worktree and intent-to-add."""

    mode: int
    sha: str
    size: int
    mtime: int
    mtime_nsec: int = 0
    assume_valid: bool = False
    skip_worktree: bool = False
    intent_to_add: bool = False


class IndexParseError(ValueError):
    pass


class IndexV4Unsupported(IndexParseError):
    pass


def parse_index_stat(repo: Union[str, Path]) -> Dict[str, IndexStatusEntry]:
    return {
        path: IndexStatusEntry(
            mode=e.mode, size=e.size, mtime=e.mtime, mtime_nsec=e.mtime_nsec
        )
        for path, e in parse_index_identity(repo).items()
    }


def parse_index_identity(
    repo: Union[str, Path],
    wanted: Optional[Collection[str]] = None,
    *,
    prefixes: Optional[Collection[str]] = None,
    with_flags: bool = False,
    unmerged_out: Optional[set] = None,
    _uncached: bool = False,
) -> Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]:
    """ONE walk of `.git/index` yielding the UNION of what the two
    clean/modified axes need per path -- `(mode, sha, size, mtime,
    mtime_nsec)`.

    Neither existing reader returns the union this function needs:
    `git_state.IndexEntry` is `(mode, sha, stage)` and discards the stat
    fields it just read past, while this module's `IndexStatusEntry`
    carries the stat fields and no sha. A caller needing both axes -- "does
    the worktree match the index" (stat, then a content hash on a mismatch)
    and "does the index match HEAD" (sha identity) -- gets both from one
    walk here instead of two.

    `wanted`, when given, is a containment-tested set of repo-relative
    paths: entries outside it are stepped over unpacking ONLY the two bytes
    of `flags` needed to find the next one, and the walk RETURNS EARLY once
    every wanted path has been found. `wanted=None` materialises every
    entry, which is what `parse_index_stat` needs.

    THE EARLY EXIT IS GOVERNED BY SORT ORDER, NOT BY HOW FEW PATHS YOU ASK
    FOR. The index is sorted by path bytes, so the walk can only return once
    the LAST-SORTING wanted path has been passed: one late-sorting path
    forfeits the exit for every other path in the same call, so a scoped
    call is cheaper only in proportion to where the caller's paths happen to
    sort, and it remains O(index) in the worst case. Do NOT quote a scoped
    figure as if `wanted`'s SIZE alone produced it -- the sort position is
    the axis that governs.

    NO BINARY SEARCH IS AVAILABLE, and it is worth recording why so it is
    not re-proposed: entries are variable-length (the name is NUL-terminated
    and padded), so there is no way to address entry `k` without having
    walked the `k-1` before it. Exploiting the sortedness beyond this linear
    exit would need an offset table the wire format does not carry.

    The walk also stops at the first name sorting past the last-sorting
    wanted path, so an untracked (absent) wanted path never forces a full walk.

    Early exit is a saving, never a semantic difference: a path in `wanted`
    but absent from the index is absent from the result either way, and the
    caller reads that as untracked exactly as it would from a full walk.

    Same refusals as `parse_index_stat`: `IndexV4Unsupported` for a v4
    index, `IndexParseError` for a bad signature/version/truncation, and
    `{}` (not a raise) for a genuinely absent index file. NOTE that a
    truncation LATER in the file than an early exit reaches is not
    detected -- an early-exiting caller trades whole-file structural
    validation for the walk it skipped. A caller that needs the file
    validated end to end passes `wanted=None`.

    RAISES `IndexParseError` on any RETURNED entry with `stage != 0`
    (unmerged), mirroring `git_state`'s "a conflicted path must never read
    as staged" rule -- `commit.py::commit_paths` calls this function
    directly with the commit's own pathspec and treats every returned
    entry as an ordinary staged identity, so a conflicted path silently
    passing through here as identical to stage 0 would let a commit land
    mid-conflict. Only checked for entries that pass the `wanted` filter
    (or every entry, when `wanted=None`): a skipped entry costs only the
    two `flags` bytes already read, same trade-off as the truncation note
    above.

    `prefixes` adds every entry AT or UNDER each directory prefix (`p` or
    `p/...`; `""` selects all) to what `wanted` selects, and the walk returns
    once a name sorts past every range (`p + b"0"`) -- the same sort-order
    caveat: a late-sorting prefix still steps over most of the index.
    `with_flags=True` returns `IndexFlaggedIdentity` values; without it the
    result is byte-identical to the unscoped call.
    `unmerged_out`, when given, turns the stage != 0 raise into collection:
    each returned unmerged name is added to the set and left out of the
    result.
    """
    if not _uncached:
        index_path = resolve_git_dir(repo) / "index"
        scoped = _scoped_identity(repo, index_path, wanted, prefixes, with_flags, unmerged_out)
        if scoped is not None:
            return scoped
    return _walk_identity(repo, wanted, prefixes, with_flags, unmerged_out)


def _walk_identity(
    repo: Union[str, Path],
    wanted: Optional[Collection[str]],
    prefixes: Optional[Collection[str]],
    with_flags: bool,
    unmerged_out: Optional[set],
) -> Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]:
    """The uncached walk behind `parse_index_identity`, same filters and refusals."""
    index_path = resolve_git_dir(repo) / "index"
    raw = _read_index_bytes_with_retry(index_path)
    if raw is None:
        return {}

    return _parse_index_bytes(
        raw,
        index_path=index_path,
        wanted=wanted,
        prefixes=prefixes,
        with_flags=with_flags,
        unmerged_out=unmerged_out,
    )


def scoped_index_identity(
    repo: Union[str, Path],
    wanted: Optional[Collection[str]] = None,
    *,
    prefixes: Optional[Collection[str]] = None,
    with_flags: bool = False,
    unmerged_out: Optional[set] = None,
) -> Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]:
    """`parse_index_identity(repo, wanted, ...)` answered from the open `index_read_cache_scope()`'s
    memoised walk, so a hit never enters `parse_index_identity`; outside a scope it is one uncached
    `parse_index_identity` call. Same result, refusals and `unmerged_out` contract."""
    index_path = resolve_git_dir(repo) / "index"
    scoped = _scoped_identity(repo, index_path, wanted, prefixes, with_flags, unmerged_out, via_public=True)
    if scoped is not None:
        return scoped
    return parse_index_identity(
        repo, wanted, prefixes=prefixes, with_flags=with_flags, unmerged_out=unmerged_out, _uncached=True
    )


def _scoped_identity(
    repo: Union[str, Path],
    index_path: Path,
    wanted: Optional[Collection[str]],
    prefixes: Optional[Collection[str]],
    with_flags: bool,
    unmerged_out: Optional[set],
    via_public: bool = False,
) -> Optional[Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]]:
    """Inside an `index_read_cache_scope()`,`parse_index_identity`'s answer filtered from ONE full
    flagged walk per index stat identity (the walk, with its unmerged names, is memoised under
    kind `walk`); `None` when no scope is open or the index is absent or unstat-able, so the caller
    parses as it always did. Trap: the filtered answer comes from a whole-file walk, so a
    truncation past where an early-exiting `wanted` call would have stopped now raises."""
    from coordinator_core.git import git_state

    if git_state._INDEX_CALL_CACHE.get() is None:
        return None
    key = git_state.index_scope_stat_key(index_path)
    if key is None:
        return None
    walk = git_state.index_scope_get("walk", index_path, key)
    if walk is None:
        unmerged: set = set()
        if via_public:
            entries = parse_index_identity(repo, with_flags=True, unmerged_out=unmerged, _uncached=True)
        else:
            entries = _walk_identity(repo, None, None, True, unmerged)
        walk = (entries, frozenset(unmerged))
        git_state.index_scope_put("walk", index_path, key, walk)
    return _select_identities(walk, index_path, wanted, prefixes, with_flags, unmerged_out)


_SELECTIVE_MAX_NAMES = 256


def locate_selective(
    repo: Union[str, Path],
    wanted: Optional[Collection[str]] = None,
    prefixes: Optional[Collection[str]] = None,
    *,
    with_flags: bool = False,
    unmerged_out: Optional[set] = None,
) -> Optional[Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]]:
    """`locate_entries` when the request names at most `_SELECTIVE_MAX_NAMES` paths and prefixes in all,
    else `None` (the caller walks). Reads the index fresh on every call; nothing is cached."""
    if wanted is None and prefixes is None:
        return None
    if len(wanted or ()) + len(prefixes or ()) > _SELECTIVE_MAX_NAMES:
        return None
    return locate_entries(repo, wanted, prefixes, with_flags=with_flags, unmerged_out=unmerged_out)


def _select_identities(
    walk: tuple,
    index_path: Path,
    wanted: Optional[Collection[str]],
    prefixes: Optional[Collection[str]],
    with_flags: bool,
    unmerged_out: Optional[set],
) -> Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]:
    """What `_parse_index_bytes` returns for these filters, taken from the full ``walk``
    `(entries, unmerged names)`: the same `wanted`/`prefixes` union, the same unmerged refusal or
    collection into ``unmerged_out``."""
    entries, unmerged = walk
    wanted_set = set(wanted) if wanted is not None else None
    if wanted_set is not None and not wanted_set and not prefixes:
        return {}
    if prefixes is None:
        if wanted_set is None:
            names = list(entries)
            hit_unmerged = sorted(unmerged)
        else:
            names = [n for n in wanted_set if n in entries]
            hit_unmerged = sorted(n for n in wanted_set if n in unmerged)
    else:
        trimmed = [p.rstrip("/") for p in prefixes]
        if not trimmed and not wanted_set:
            return {}
        if "" in trimmed:
            names = list(entries)
            hit_unmerged = sorted(unmerged)
        else:
            exact = set(trimmed)
            under = tuple(p + "/" for p in trimmed)

            def chosen(n: str) -> bool:
                return n in exact or n.startswith(under) or (wanted_set is not None and n in wanted_set)

            names = [n for n in entries if chosen(n)]
            hit_unmerged = sorted(n for n in unmerged if chosen(n))
    if hit_unmerged:
        if unmerged_out is None:
            raise IndexParseError(
                f"{index_path}: entry {hit_unmerged[0].encode('utf-8', 'surrogateescape')!r} is unmerged; "
                "a conflicted path must never read as staged"
            )
        unmerged_out.update(hit_unmerged)
    if with_flags:
        return {n: entries[n] for n in names}
    return {
        n: IndexIdentity(e.mode, e.sha, e.size, e.mtime, e.mtime_nsec)
        for n in names
        for e in (entries[n],)
    }


def _read_index_bytes_with_retry(index_path: Path) -> Optional[bytes]:
    """`.git/index` bytes, `None` when the index genuinely does not exist.

    Delegates to `git_objects._retry_transient_read` -- ONE ladder for every
    reader on this surface. A per-module copy is what left `git_state`'s
    reader bare while this one was covered.

    Before the retry, a transient `OSError` became `IndexParseError`, which
    `diverging_paths` collapses to `[]` -- DISABLING the staged-content guard.
    """
    try:
        return _retry_transient_read(index_path.read_bytes)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise IndexParseError(f"could not read {index_path}: {exc}") from exc


def _check_header(raw: bytes, index_path: Path) -> tuple:
    """``(version, entry_count)`` of a supported index header; raises `IndexParseError` otherwise."""
    if len(raw) < 12:
        raise IndexParseError(f"{index_path}: truncated header ({len(raw)} bytes)")

    signature = raw[0:4]
    version, entry_count = struct.unpack(">II", raw[4:12])

    if signature != _SIGNATURE:
        raise IndexParseError(
            f"{index_path}: bad signature {signature!r}, expected {_SIGNATURE!r}"
        )
    if version == 4:
        raise IndexV4Unsupported(
            f"{index_path}: index v4 (prefix-compressed names) is refused, "
            "not guessed at -- see module docstring"
        )
    if version not in _SUPPORTED_VERSIONS:
        raise IndexParseError(
            f"{index_path}: unsupported index version {version} "
            f"(supported: {_SUPPORTED_VERSIONS})"
        )
    return version, entry_count


def locate_identities(repo: Union[str, Path], paths: Collection[str]) -> Dict[str, IndexIdentity]:
    """`IndexIdentity` of each of ``paths`` that the index tracks, found by a byte search of the raw
    index per path (cost O(len(paths) x index bytes) in C, no per-entry Python walk), so a handful
    of lookups on a 200k-entry index does not pay the full parse. Same refusals as
    `parse_index_identity`: `IndexParseError` for a bad header or an unmerged match, `{}` for an
    absent index; a v4 index (names are prefix-compressed, so not searchable) is parsed instead.
    Trap: the search is not a structural walk, so a truncation elsewhere in the file goes unseen."""
    found = locate_entries(repo, paths)
    if found is None:
        return _walk_identity(repo, paths, None, False, None)
    return found


#: Raw needle hits `locate_entries` examines before it answers `None` and leaves the request to a full walk.
_LOCATE_MAX_HITS = 20_000
_LOCATE_MODES = frozenset({0o100000, 0o120000, 0o160000})


def locate_entries(
    repo: Union[str, Path],
    wanted: Optional[Collection[str]] = None,
    prefixes: Optional[Collection[str]] = None,
    *,
    with_flags: bool = False,
    unmerged_out: Optional[set] = None,
) -> Optional[Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]]:
    """The entries `parse_index_identity(repo, wanted, prefixes=..., with_flags=..., unmerged_out=...)`
    returns, found by byte search of the raw index instead of a walk of every entry; `None` when the
    request is not one a search answers (a v4 index, the root prefix, or more than `_LOCATE_MAX_HITS`
    raw hits), so the caller walks. A hit counts only at an entry boundary: 8-byte aligned from the
    header, name-length flags equal to the NUL-terminated name's length, a regular/link/gitlink mode,
    and a NUL before the entry. Same refusals and `unmerged_out` contract as the walk. Trap: not a
    structural walk, so a truncation elsewhere in the file goes unseen."""
    index_path = resolve_git_dir(repo) / "index"
    needles: list = []
    exact_names: set = set()
    under: tuple = ()
    for path in sorted(set(wanted or ())):
        name = path.encode("utf-8", "surrogateescape")
        exact_names.add(name)
        needles.append(name + b"\x00")
    exact_count = len(needles)
    if prefixes is not None:
        trimmed = {p.encode("utf-8", "surrogateescape").rstrip(b"/") for p in prefixes}
        if b"" in trimmed:
            return None
        ordered = sorted(trimmed)
        kept: list = []
        for p in ordered:
            if not any(p.startswith(k + b"/") for k in kept):
                kept.append(p)
        for p in kept:
            exact_names.add(p)
            needles.append(p)
        under = tuple(p + b"/" for p in trimmed)
    if not needles:
        return {}
    raw = _read_index_bytes_with_retry(index_path)
    if raw is None:
        return {}
    version, _ = _check_header(raw, index_path)
    if version >= 4:
        return None
    out: Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]] = {}
    hits = 0
    # invariant: entries are sorted by name and a conflicted name's stages are adjacent, so a sorted exact
    # needle is searched forward from the last exact hit (then the head) and, once its entry is found, only
    # as far as its own stages reach
    floor = 12
    for idx, needle in enumerate(needles):
        exact = idx < exact_count
        pos = raw.find(needle, floor if exact else 12)
        if pos == -1 and exact and floor > 12:
            pos = raw.find(needle, 12, floor + len(needle))
        limit: Optional[int] = None
        while pos != -1:
            hits += 1
            if hits > _LOCATE_MAX_HITS:
                return None
            entry = _entry_at(raw, pos, version)
            if entry is not None:
                name, start, xlen, flags = entry
                if name in exact_names or (under and name.startswith(under)):
                    path = name.decode("utf-8", "surrogateescape")
                    if path not in out and (unmerged_out is None or path not in unmerged_out):
                        if (flags >> 12) & 0x3:
                            if unmerged_out is None:
                                raise IndexParseError(
                                    f"{index_path}: entry {name!r} is unmerged (stage {(flags >> 12) & 0x3}); "
                                    "a conflicted path must never read as staged"
                                )
                            unmerged_out.add(path)
                        else:
                            out[path] = _identity_at(raw, start, xlen, flags, with_flags)
                    if exact and limit is None:
                        limit = pos + 3 * (len(name) + 128)
                        floor = max(floor, pos)
            pos = raw.find(needle, pos + 1, limit)
    return out


def _entry_at(raw: bytes, pos: int, version: int) -> Optional[tuple]:
    """``(name, entry start, extended-flags length, flags)`` when ``pos`` is where an index entry's
    name begins, else `None`."""
    nul = raw.find(b"\x00", pos)
    if nul == -1:
        return None
    name = raw[pos:nul]
    for xlen in (0, 2):
        start = pos - _ENTRY_FIXED_LEN - xlen
        if start < 12 or (start - 12) % 8 or (start > 12 and raw[start - 1] != 0):
            continue
        flags = struct.unpack(">H", raw[start + 60 : start + 62])[0]
        if bool(flags & 0x4000) != bool(xlen) or (xlen and version < 3):
            continue
        if (flags & 0x0FFF) != min(len(name), 0x0FFF):
            continue
        if struct.unpack(">I", raw[start + 24 : start + 28])[0] & 0o170000 not in _LOCATE_MODES:
            continue
        return name, start, xlen, flags
    return None


def _identity_at(
    raw: bytes, start: int, xlen: int, flags: int, with_flags: bool
) -> Union[IndexIdentity, IndexFlaggedIdentity]:
    mtime_sec, mtime_nsec = struct.unpack(">II", raw[start + 8 : start + 16])
    mode = struct.unpack(">I", raw[start + 24 : start + 28])[0]
    size = struct.unpack(">I", raw[start + 36 : start + 40])[0]
    sha = raw[start + 40 : start + 60].hex()
    if not with_flags:
        return IndexIdentity(mode=mode, sha=sha, size=size, mtime=mtime_sec, mtime_nsec=mtime_nsec)
    xflags = struct.unpack(">H", raw[start + 62 : start + 64])[0] if xlen else 0
    return IndexFlaggedIdentity(
        mode=mode, sha=sha, size=size, mtime=mtime_sec, mtime_nsec=mtime_nsec,
        assume_valid=bool(flags & 0x8000), skip_worktree=bool(xflags & 0x4000),
        intent_to_add=bool(xflags & 0x2000),
    )


def _parse_index_bytes(
    raw: bytes,
    *,
    index_path: Path,
    wanted: Optional[Collection[str]] = None,
    prefixes: Optional[Collection[str]] = None,
    with_flags: bool = False,
    unmerged_out: Optional[set] = None,
) -> Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]]:
    version, entry_count = _check_header(raw, index_path)

    entries: Dict[str, Union[IndexIdentity, IndexFlaggedIdentity]] = {}
    offset = 12

    wanted_bytes: Optional[set] = None
    if wanted is not None:
        wanted_bytes = {p.encode("utf-8", "surrogateescape") for p in wanted}
        if not wanted_bytes and not prefixes:
            return {}

    prefix_exact: set = set()
    prefix_under: tuple = ()
    prefix_all = False
    sort_exit: Optional[bytes] = None
    if prefixes is None and wanted_bytes:
        sort_exit = max(w + b"\x00" for w in wanted_bytes)
    if prefixes is not None:
        encoded = [p.encode("utf-8", "surrogateescape").rstrip(b"/") for p in prefixes]
        if not encoded and not wanted_bytes:
            return {}
        prefix_all = b"" in encoded
        prefix_exact = {p for p in encoded if p}
        prefix_under = tuple(p + b"/" for p in prefix_exact)
        if not prefix_all:
            bounds = [p + b"0" for p in prefix_exact]
            bounds.extend(w + b"\x00" for w in (wanted_bytes or ()))
            sort_exit = max(bounds)

    for _ in range(entry_count):
        entry_start = offset
        if offset + _ENTRY_FIXED_LEN > len(raw):
            raise IndexParseError(f"{index_path}: truncated entry at offset {offset}")

        flags = struct.unpack(">H", raw[offset + 60 : offset + 62])[0]
        offset += _ENTRY_FIXED_LEN

        extended = bool(flags & 0x4000)
        stage = (flags >> 12) & 0x3
        name_len_field = flags & 0x0FFF

        if extended:
            if version < 3:
                raise IndexParseError(
                    f"{index_path}: extended-flags bit set on a v{version} index"
                )
            if offset + 2 > len(raw):
                raise IndexParseError(f"{index_path}: truncated extended flags at {offset}")
            xflags = struct.unpack(">H", raw[offset : offset + 2])[0]
            offset += 2
        else:
            xflags = 0

        try:
            nul = raw.index(b"\x00", offset)
        except ValueError as exc:
            raise IndexParseError(
                f"{index_path}: unterminated name at offset {offset}"
            ) from exc
        name = raw[offset:nul]
        if name_len_field != 0x0FFF and len(name) != name_len_field:
            raise IndexParseError(
                f"{index_path}: name-length mismatch at offset {entry_start} "
                f"(flags said {name_len_field}, NUL-scan found {len(name)})"
            )
        entry_len = (offset - entry_start) + len(name) + 1
        padding = (8 - (entry_len % 8)) % 8
        offset = nul + 1 + padding

        if prefixes is None:
            if sort_exit is not None and name >= sort_exit:
                break
            if wanted_bytes is not None and name not in wanted_bytes:
                continue
        else:
            if sort_exit is not None and name >= sort_exit:
                break
            if not (
                prefix_all
                or name in prefix_exact
                or name.startswith(prefix_under)
                or (wanted_bytes is not None and name in wanted_bytes)
            ):
                continue

        if stage != 0:
            if unmerged_out is not None:
                unmerged_out.add(name.decode("utf-8", "surrogateescape"))
                continue
            raise IndexParseError(
                f"{index_path}: entry {name!r} is unmerged (stage {stage}); "
                "a conflicted path must never read as staged"
            )

        mtime_sec, mtime_nsec = struct.unpack(
            ">II", raw[entry_start + 8 : entry_start + 16]
        )
        mode = struct.unpack(">I", raw[entry_start + 24 : entry_start + 28])[0]
        size = struct.unpack(">I", raw[entry_start + 36 : entry_start + 40])[0]
        sha = raw[entry_start + 40 : entry_start + 60].hex()
        path = name.decode("utf-8", "surrogateescape")
        if with_flags:
            entries[path] = IndexFlaggedIdentity(
                mode=mode,
                sha=sha,
                size=size,
                mtime=mtime_sec,
                mtime_nsec=mtime_nsec,
                assume_valid=bool(flags & 0x8000),
                skip_worktree=bool(xflags & 0x4000),
                intent_to_add=bool(xflags & 0x2000),
            )
        else:
            entries[path] = IndexIdentity(
                mode=mode, sha=sha, size=size, mtime=mtime_sec, mtime_nsec=mtime_nsec
            )
        if (
            prefixes is None
            and wanted_bytes is not None
            and len(entries) == len(wanted_bytes)
        ):
            break

    return entries


def parse_index_names_and_scoped_identity(
    repo: Union[str, Path], scope_prefixes: Tuple[str, ...], scope_suffix: str
) -> Tuple[List[str], Dict[str, IndexIdentity]]:
    """ONE walk of `.git/index`: every stage-0 path in index order, plus the identity of the paths
    that start with one of `scope_prefixes` and end with `scope_suffix`.

    Identity fields are built only for in-scope entries, so a tree dominated by out-of-scope paths
    pays the name decode alone. Refusals match `parse_index_identity`.
    """
    index_path = resolve_git_dir(repo) / "index"
    raw = _read_index_bytes_with_retry(index_path)
    if raw is None:
        return [], {}
    version, entry_count = _check_header(raw, index_path)
    prefixes_b = tuple(p.encode("utf-8", "surrogateescape") for p in scope_prefixes)
    suffix_b = scope_suffix.encode("utf-8", "surrogateescape")
    names: List[str] = []
    scoped: Dict[str, IndexIdentity] = {}
    unpack_h = struct.Struct(">H").unpack_from
    total = len(raw)
    offset = 12
    append_name = names.append
    for _ in range(entry_count):
        entry_start = offset
        if offset + _ENTRY_FIXED_LEN > total:
            raise IndexParseError(f"{index_path}: truncated entry at offset {offset}")
        flags = unpack_h(raw, offset + 60)[0]
        offset += _ENTRY_FIXED_LEN
        if flags & 0x4000:
            if version < 3:
                raise IndexParseError(f"{index_path}: extended-flags bit set on a v{version} index")
            if offset + 2 > total:
                raise IndexParseError(f"{index_path}: truncated extended flags at {offset}")
            offset += 2
        if flags & 0x3000:
            raise IndexParseError(
                f"{index_path}: entry at offset {entry_start} is unmerged (stage {(flags >> 12) & 0x3}); "
                "a conflicted path must never read as staged"
            )
        name_len = flags & 0x0FFF
        if name_len == 0x0FFF:
            try:
                nul = raw.index(b"\x00", offset)
            except ValueError as exc:
                raise IndexParseError(f"{index_path}: unterminated name at offset {offset}") from exc
            name_len = nul - offset
        else:
            nul = offset + name_len
            if nul >= total or raw[nul] != 0 or b"\x00" in raw[offset:nul]:
                raise IndexParseError(
                    f"{index_path}: name-length mismatch at offset {entry_start} (flags said {name_len})"
                )
        name = raw[offset:nul]
        offset = entry_start + ((nul + 1 - entry_start + 7) & ~7)
        path = name.decode("utf-8", "surrogateescape")
        append_name(path)
        if name.endswith(suffix_b) and name.startswith(prefixes_b):
            mtime_sec, mtime_nsec = struct.unpack_from(">II", raw, entry_start + 8)
            scoped[path] = IndexIdentity(
                mode=struct.unpack_from(">I", raw, entry_start + 24)[0],
                sha=raw[entry_start + 40 : entry_start + 60].hex(),
                size=struct.unpack_from(">I", raw, entry_start + 36)[0],
                mtime=mtime_sec,
                mtime_nsec=mtime_nsec,
            )
    return names, scoped


def scoped_status(repo: Union[str, Path], paths: Sequence[str]) -> Dict[str, str]:
    """`{path: verdict}` for `paths` (repo-relative), verdict one of:
    `"clean"`, `"candidate"`, `"deleted"`, `"untracked"`.

    Mirrors git's own `ce_match_stat` fast path: a stat-matching file
    (same size, same mtime-second as the index entry) reads `"clean"`
    WITHOUT its bytes ever being read. A stat MISMATCH (size or mtime
    differs) reads `"candidate"` -- settling it needs a content hash,
    which is the caller's job, not this function's.

    THE MTIME COMPARISON IS TO THE NANOSECOND, not the second. A
    second-granularity compare is the racily-clean hole git's own
    `is_racy_timestamp` exists to plug: a same-size rewrite landing inside
    the index entry's own mtime-second matches on `(size, mtime_sec)` and
    reads a false `"clean"`. That is not hypothetical here -- the archival
    path writes via `os.replace` and asks immediately after, squarely
    inside that window. Git settles a racy entry by hashing the worktree
    bytes; this module cannot (see the negative-spec), so it closes the
    window at the source instead, on the sub-second half of the index's
    8-byte mtime field that a second-granularity read was discarding.

    GUARDED ON A NONZERO STORED `mtime_nsec`. A git that recorded no
    sub-second stat writes `0` there, and comparing that against a real
    worktree nanosecond would read every clean path as `"candidate"` --
    which is NOT the harmless conservative direction it looks like:
    `git_native :: _v2_state_records_chunked` maps `"candidate"` to a
    non-`.` `y`, so a blanket false-`candidate` reads as worktree
    divergence on every freshly-staged path and fails the commit loud.
    A zero therefore falls back to the second-granularity compare, keeping
    the pre-existing (narrower) exposure rather than inventing a wider one.

    A path present in the
    index but absent on disk reads `"deleted"`. A path absent from the
    index entirely reads `"untracked"`, regardless of whether it exists on
    disk (an untracked file that happens to exist is still `"untracked"`;
    this function does not distinguish "untracked, present" from
    "untracked, absent" -- neither shape is staged, and a caller asking
    about its own pathspec already knows which paths it expects to exist).

    Raises `IndexV4Unsupported` / `IndexParseError` exactly as
    `parse_index_stat` does -- this function does not swallow either.
    """
    entries = parse_index_identity(repo, wanted=paths)
    repo_path = Path(repo)
    verdicts: Dict[str, str] = {}

    for rel in paths:
        cached = entries.get(rel)
        try:
            st = (repo_path / rel).stat()
        except OSError:
            verdicts[rel] = "deleted" if cached is not None else "untracked"
            continue

        if cached is None:
            verdicts[rel] = "untracked"
            continue

        stat_matches = cached.size == (st.st_size & 0xFFFFFFFF) and cached.mtime == int(
            st.st_mtime
        )
        if stat_matches and cached.mtime_nsec:
            stat_matches = cached.mtime_nsec == st.st_mtime_ns % 1_000_000_000
        verdicts[rel] = "clean" if stat_matches else "candidate"

    return verdicts

