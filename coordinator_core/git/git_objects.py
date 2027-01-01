"""coordinator_core.git.git_objects -- loose object writer, tree-spine
reader, and a real locked ref CAS.

Purpose: the in-process replacement for `git hash-object -w --stdin`
(tree/commit objects and in-memory-authored blobs only -- see the
Negative-spec below), `git write-tree`'s bottom-up tree emission, and
`git update-ref`'s lockfile CAS + reflog append, so a commit built from
`.git/index` state can be written with ZERO git subprocesses. Spike this
ports from: `state/audits/2026-08-22-zero-spawn-commit-spike.py`.

This module sits on `coordinator_core.ops.ipc`'s cold-start path (see
`coordinator_core/git/run.py`'s IMPORT COST section) -- it imports only
`hashlib`/`mmap`/`os`/`re`/`struct`/`zlib`/`pathlib`, never `subprocess` and
never `coordinator_core.ops`. A caller that needs the shared packer
(argv chunking, `_NO_CONSOLE`, ...) imports it function-locally at the
one call site that needs it -- mirrors `git_state.head_blobs`'s
precedent for the same cold-start reason.

Negative-spec:
    - Do NOT call `write_object` for a blob whose bytes were read off the
      worktree, or for `commit_authored_content`'s own path-attributed
      blob -- neither has gone through git's clean pipeline
      (`filter.*.clean`/`text`/`eol=`/`core.autocrlf`), and `write_object`
      writes bytes verbatim. Those go through `git hash-object -w`
      instead (`--stdin-paths` / `--path=`) -- see C4/C8a.
    - Do NOT reintroduce `_OBJECT_CACHE` as an unbounded, ref/path/index
      -keyed, process-lifetime dict. This module lives in a warm,
      long-running engine (unlike `pickup_assemble`'s one-process-per-
      `brief()`-call lifetime) -- a pack file list, a parsed index, or a
      decoded pack-object-at-offset can all go stale under a live `git
      gc`/incoming fetch while this process keeps running. Only a sha
      (content-addressed, cannot change under its own key) is memoized
      here, and even that is capped (`_OBJECT_CACHE_MAX_ENTRIES`).

Spec backlink: docs/plans/2026-08-22-a-commit-is-one-spawn-not-eleven.md, chunk C2
"""
from __future__ import annotations

import binascii
import contextvars
import hashlib
import itertools
import logging
import mmap
import os
import re
import stat
import struct
import threading
import time
import weakref
import zlib
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Optional

from coordinator_core.bounded_io import run_bounded
from coordinator_core.git import call_io_scope, object_store_lock, pack_deletion_pause

_log = logging.getLogger(__name__)

#: Ceiling on one loose-object placement; past it `write_object` raises TimeoutError.
_WRITE_OBJECT_DEADLINE_SECS = 2.0


#: Windows fails `os.replace` with `PermissionError` (WinError 5) when the
#: DESTINATION is open in another process -- a reader, an indexer, a peer's
#: `git status`. It is transient by construction: the other handle closes and
#: the same call succeeds. POSIX does not have this failure mode at all.
#:
#: Measured on this tree at 21/200 failed commits under 12-way concurrency
#: against one repo, scaling with concurrency, on a box specced for 50-70
#: concurrent sessions. Two commits overlapping in wall clock is enough.
#:
#: The ladder is short on purpose. These are microsecond-scale handle
#: collisions, so ~200ms of total patience covers them, and anything longer
#: turns a transient into an occupancy cost the box cannot afford
#: (CLAUDE.md § Load norm: the load is us).
_REPLACE_RETRY_DELAYS_S = (0.002, 0.005, 0.01, 0.02, 0.05, 0.1)


#: The index is REPLACED, never edited in place, so a failed read or stat is a
#: handle collision against a file that is about to exist again -- a peer's
#: `os.replace` landing between our open and our read. Shorter than the replace
#: ladder because a read holds nothing and blocks nobody.
_TRANSIENT_READ_RETRY_DELAYS_S = (0.002, 0.005, 0.01, 0.02, 0.05)


def _retry_transient_read(op: "Callable[[], object]") -> object:
    last: Optional[OSError] = None
    for delay in (None, *_TRANSIENT_READ_RETRY_DELAYS_S):
        if delay is not None:
            time.sleep(delay)
        try:
            return op()
        except FileNotFoundError:
            raise
        except OSError as exc:
            last = exc
    raise last if last is not None else RuntimeError("transient-read retry exhausted")


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    still_valid: Optional[Callable[[], bool]] = None,
) -> bool:
    for delay in (None, *_REPLACE_RETRY_DELAYS_S):
        if delay is not None:
            time.sleep(delay)
            if still_valid is not None and not still_valid():
                return False
        try:
            os.replace(src, dst)
            return True
        except PermissionError:
            continue
        except OSError:
            break
    return False


def _obj_path(gitdir: Path, sha: str) -> Path:
    return Path(gitdir, "objects", sha[:2], sha[2:])


#: The open object batch for this thread: `[gitdir, {sha: (kind, payload)}]`,
#: bound to the gitdir of its first write.
#: Thread-local because the warm engine serves concurrent ops on threads.
_BATCH = threading.local()

#: A v2 idx carries 4-byte offsets; a pack past this needs the large-offset
#: table, which `_build_pack` does not write -- such a batch goes loose.
_PACK_OFFSET_LIMIT = 0x7FFFFFFF

#: A flushed batch of at most this many objects is written loose; a larger one
#: is packed. Verdict of docs/research/2026-10-22-store-hygiene-spike.md.
_LOOSE_BATCH_MAX = 8


@contextmanager
def object_batch():
    """Queue every `write_object` on this thread for one gitdir and defer the
    writes to `flush_object_batch`: a set over `_LOOSE_BATCH_MAX` goes out as
    ONE pack, a smaller one loose, so commits do not mint a pack each. The
    threshold exists because a loose write is an `os.replace`, ~24ms of
    filesystem latency per object on Windows. Leaving without a flush discards the queue -- nothing
    a ref points at can be in it, since a ref only moves after the flush.
    Nested use joins the outer batch."""
    if getattr(_BATCH, "state", None) is not None:
        yield
        return
    _BATCH.state = [None, {}]
    try:
        yield
    finally:
        _BATCH.state = None


def batch_open() -> bool:
    """True while an `object_batch` is open on this thread."""
    return getattr(_BATCH, "state", None) is not None


def flush_object_batch() -> None:
    """Write the queued objects (loose when at most `_LOOSE_BATCH_MAX`, else as
    one pack) and end the batch; later writes go loose. Call before anything
    outside this process (a git spawn, a ref) must see the objects."""
    state = getattr(_BATCH, "state", None)
    if state is None:
        return
    _BATCH.state = None
    gitdir, pending = state
    if not pending:
        return
    if (
        len(pending) <= _LOOSE_BATCH_MAX
        or sum(len(p) for _, p in pending.values()) >= _PACK_OFFSET_LIMIT
    ):
        for kind, payload in pending.values():
            write_object(gitdir, kind, payload)
        return
    _flush_pack(gitdir, pending)


def _pack_entry(kind: bytes, payload: bytes) -> bytes:
    size = len(payload)
    first = (_PACK_TYPE_NUMS[kind.decode("ascii")] << 4) | (size & 0x0F)
    size >>= 4
    header = bytearray()
    while size:
        header.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    header.append(first)
    return bytes(header) + zlib.compress(payload)


def _build_pack(pending: dict) -> tuple[bytes, bytes, str]:
    return _assemble_pack(
        (bytes.fromhex(sha), entry, binascii.crc32(entry))
        for sha, (kind, payload) in pending.items()
        for entry in (_pack_entry(kind, payload),)
    )


def _assemble_pack(entries) -> tuple[bytes, bytes, str]:
    """`(pack, idx, name)` from `(raw sha, pack entry bytes, entry crc32)` triples."""
    entries = sorted(entries)
    out = bytearray(b"PACK" + struct.pack(">II", 2, len(entries)))
    meta = []
    for raw_sha, entry, crc in entries:
        meta.append((raw_sha, crc, len(out)))
        out += entry
    pack_sum = hashlib.sha1(out).digest()
    out += pack_sum
    fanout = [0] * 256
    for raw_sha, _, _ in meta:
        fanout[raw_sha[0]] += 1
    idx = bytearray(b"\xfftOc" + struct.pack(">I", 2))
    running = 0
    for count in fanout:
        running += count
        idx += struct.pack(">I", running)
    idx += b"".join(raw_sha for raw_sha, _, _ in meta)
    idx += b"".join(struct.pack(">I", crc) for _, crc, _ in meta)
    idx += b"".join(struct.pack(">I", offset) for _, _, offset in meta)
    idx += pack_sum
    idx += hashlib.sha1(idx).digest()
    return bytes(out), bytes(idx), pack_sum.hex()


def _write_pack(gitdir: Path, pending: dict) -> None:
    """Pack first, idx last: git and `_iter_pack_files` find a pack only by its
    idx, so a reader never sees a pack whose idx is torn. The name is the
    content hash, so a peer racing the same objects writes identical bytes and
    an idx already present is success."""
    pack, idx, name = _build_pack(pending)
    try:
        with object_store_lock.hold(Path(gitdir), wait_s=object_store_lock.HOT_WAIT_S, holder_label="git_objects._write_pack"):
            _place_pack(Path(gitdir, "objects", "pack"), pack, idx, name)
    except object_store_lock.ObjectStoreBusy:
        for kind, payload in pending.values():
            write_object(gitdir, kind, payload)


def _place_pack(pack_dir: Path, pack: bytes, idx: bytes, name: str) -> None:
    base = pack_dir / f"pack-{name}"
    idx_path = base.with_suffix(".idx")
    if idx_path.exists():
        return
    pack_dir.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    for data, final in ((pack, base.with_suffix(".pack")), (idx, idx_path)):
        tmp = final.with_name(f"{final.name}.tmp{pid}")
        tmp.write_bytes(data)
        if not _replace_with_retry(tmp, final):
            if not final.exists():
                raise OSError(f"write_object: could not place {final} -- the destination stayed locked")
            try:
                tmp.unlink()
            except OSError:
                pass


#: A fold rewrites the whole tail pack, so its cost grows with the tail; a tail at or past this
#: many bytes is left as it is and the next batch starts a new tail. Measured 34ms elapsed to fold
#: 50 objects into a 4.15MB / 13k-object tail on the dev box (limit 200ms); cost is linear in the tail.
_FOLD_MAX_BYTES = 4 * 1024 * 1024

#: Names the pack this engine last minted (line 1, the tail a flush folds into), then packs a fold
#: could not delete (a Windows lock), retried on the next flush. Not `.idx`/`.pack`, so git and
#: `_pack_listing` ignore it.
_TAIL_MARKER = "agent-klabauter-tail"
_PACK_NAME_RE = re.compile(r"[0-9a-f]{40}")
_REMOVE_RETRY_DELAYS_S = (0.01, 0.03, 0.1)


def _read_tail_marker(pack_dir: Path) -> tuple[Optional[str], list[str]]:
    try:
        lines = (pack_dir / _TAIL_MARKER).read_text(encoding="ascii").split()
    except (OSError, UnicodeError):
        return None, []
    names = [n for n in lines if _PACK_NAME_RE.fullmatch(n)]
    return (names[0], names[1:]) if names else (None, [])


def _write_tail_marker(pack_dir: Path, tail: str, leftovers: list[str]) -> None:
    final = pack_dir / _TAIL_MARKER
    tmp = final.with_name(f"{final.name}.tmp{os.getpid()}")
    tmp.write_bytes("".join(n + "\n" for n in (tail, *leftovers)).encode("ascii"))
    if not _replace_with_retry(tmp, final):
        try:
            tmp.unlink()
        except OSError:
            pass


def _read_tail_entries(pack_dir: Path, name: str) -> Optional[list]:
    """The `(raw sha, entry bytes, crc)` triples of a pack `_build_pack` wrote, copied verbatim
    (no inflate, no deflate); `None` when the pair is missing, torn or not shaped like one of ours
    (a delta, a large-offset table)."""
    try:
        base = pack_dir / f"pack-{name}"
        idx = base.with_suffix(".idx").read_bytes()
        pack = base.with_suffix(".pack").read_bytes()
    except OSError:
        return None
    if len(idx) < 8 + 1024 + 40 or idx[:8] != b"\xfftOc\x00\x00\x00\x02":
        return None
    count = struct.unpack_from(">I", idx, 8 + 255 * 4)[0]
    sha_pos = 8 + 1024
    crc_pos = sha_pos + count * 20
    off_pos = crc_pos + count * 4
    if len(idx) != off_pos + count * 4 + 40:
        return None
    if pack[:4] != b"PACK" or struct.unpack_from(">I", pack, 8)[0] != count or pack[-20:] != idx[-40:-20]:
        return None
    if hashlib.sha1(memoryview(pack)[:-20]).digest() != pack[-20:]:
        return None
    offsets = struct.unpack_from(f">{count}I", idx, off_pos)
    ends = dict(zip(sorted(offsets), (*sorted(offsets)[1:], len(pack) - 20)))
    crcs = struct.unpack_from(f">{count}I", idx, crc_pos)
    return [
        (idx[sha_pos + 20 * i : sha_pos + 20 * i + 20], pack[offsets[i] : ends[offsets[i]]], crcs[i])
        for i in range(count)
    ]


def _remove_pack_pair(pack_dir: Path, name: str) -> bool:
    """Idx first, so a reader stops listing the pack before its bytes go. `False` when a
    Windows lock outlasts the retries. A `.rev` sibling goes last, so no pack file is orphaned."""
    for suffix in (".idx", ".pack", ".rev"):
        path = pack_dir / f"pack-{name}{suffix}"
        for delay in (None, *_REMOVE_RETRY_DELAYS_S):
            if delay is not None:
                time.sleep(delay)
            try:
                path.unlink()
                break
            except FileNotFoundError:
                break
            except OSError:
                continue
        else:
            return False
    return True


def _flush_pack(gitdir: Path, pending: dict) -> None:
    """Pack `pending` together with the objects of the tail pack this engine last minted, place
    the new pair, then delete the old one -- a commit leaves the pack count where it was instead
    of adding a pack. No tail yet, or a tail at `_FOLD_MAX_BYTES`: `pending` becomes the new tail.

    A peer may hold a listing that still names the deleted pair; its readers re-list on a missing
    pack (`_search_packs_for_sha`). Two racing folds each keep every object they read, so the
    worst case is an extra pack, never a lost object.

    The tail read, the place and the tail delete run under the object-store lock; a lock held
    past `HOT_WAIT_S` sends the batch loose, which no pack delete can lose. The fold (tail read,
    pack delete, marker write) also needs the fleet maintenance lock, taken outside the
    object-store lock; unpaused, a fleet lock another process holds (or an unresolvable settings
    home) makes this flush a plain pack of `pending` that deletes nothing."""
    try:
        with _fold_permit() as may_fold:
            if not may_fold and _pack_count_past_force(gitdir):
                for kind, payload in pending.values():
                    write_object(gitdir, kind, payload)
                return
            with object_store_lock.hold(Path(gitdir), wait_s=object_store_lock.HOT_WAIT_S, holder_label="git_objects._flush_pack"):
                _flush_pack_locked(gitdir, pending, may_fold)
    except object_store_lock.ObjectStoreBusy:
        for kind, payload in pending.values():
            write_object(gitdir, kind, payload)


def _pack_count_past_force(gitdir: Path) -> bool:
    """True when the cached pack listing holds more than `store_hygiene.PACK_COUNT_FORCE` packs.
    A flush that may not fold then writes loose rather than mint another pack; nothing is deleted.
    Trap: the loose count is `len(pending)`, not capped by `_LOOSE_BATCH_MAX`."""
    from coordinator_core.git import store_hygiene

    return len(_pack_listing(Path(gitdir), revalidate=False)) > store_hygiene.PACK_COUNT_FORCE


@contextmanager
def _fold_permit():
    """Yield True when this flush may fold: unpaused and the fleet maintenance lock is ours.
    Yields False, holding nothing, when paused, when another process holds the fleet lock, or when
    its settings home cannot be resolved -- the flush then deletes nothing."""
    if pack_deletion_pause.paused():
        yield False
        return
    from coordinator_core.git import fleet_maintenance_lock

    with ExitStack() as stack:
        try:
            stack.enter_context(fleet_maintenance_lock.hold(wait_s=0, holder_label="git_objects._flush_pack"))
            permitted = True
        except (fleet_maintenance_lock.FleetMaintenanceBusy, fleet_maintenance_lock.FleetLockHomeUnresolved):
            permitted = False
        yield permitted


def _flush_pack_locked(gitdir: Path, pending: dict, may_fold: bool) -> None:
    pack_dir = Path(gitdir, "objects", "pack")
    pack_dir.mkdir(parents=True, exist_ok=True)
    paused = not may_fold
    tail, stale = (None, []) if paused else _read_tail_marker(pack_dir)
    entries = [
        (bytes.fromhex(sha), entry, binascii.crc32(entry))
        for sha, (kind, payload) in pending.items()
        for entry in (_pack_entry(kind, payload),)
    ]
    folded = None
    if tail is not None:
        try:
            small = (pack_dir / f"pack-{tail}.pack").stat().st_size < _FOLD_MAX_BYTES
        except OSError:
            small = False
        tail_entries = _read_tail_entries(pack_dir, tail) if small else None
        if tail_entries is not None:
            have = {e[0] for e in entries}
            entries += [e for e in tail_entries if e[0] not in have]
            folded = tail
    if sum(len(e[1]) for e in entries) >= _PACK_OFFSET_LIMIT:
        for kind, payload in pending.values():
            write_object(gitdir, kind, payload)
        return
    pack, idx, name = _assemble_pack(entries)
    _place_pack(pack_dir, pack, idx, name)
    if paused:
        return
    doomed = [n for n in (*stale, folded) if n is not None and n != name]
    if doomed and not _invalidate_midx_naming(gitdir, pack_dir, doomed):
        leftovers = list(doomed)
    else:
        leftovers = [n for n in doomed if not _remove_pack_pair(pack_dir, n)]
    if (name, leftovers) != (tail, stale):
        _write_tail_marker(pack_dir, name, leftovers)


#: Pause between the read-only clear and the unlink retry on a MIDX file.
_MIDX_UNLINK_RETRY_S = 0.05


def _unlink_midx_file(path: Path) -> bool:
    """True when `path` is gone; one read-only clear and retry, as git writes these read-only."""
    for attempt in range(2):
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt:
                break
            try:
                os.chmod(path, stat.S_IWRITE)
            except OSError:
                pass
            time.sleep(_MIDX_UNLINK_RETRY_S)
    return False


def _invalidate_midx_naming(gitdir: Path, pack_dir: Path, doomed: list) -> bool:
    """Drop the `multi-pack-index` (and its `-<hash>.bitmap`/`.rev` siblings) when it names a pack
    in `doomed` or cannot be parsed, so no reader sees a MIDX naming a gone pack; no git spawn, the
    daily tier rewrites it. False when the MIDX cannot be unlinked: the caller keeps every doomed
    pack. Runs inside the object-store lock the caller holds."""
    midx_path = pack_dir / "multi-pack-index"
    if midx_path.exists():
        midx = _parse_midx(Path(gitdir))
        if midx is not None and not any(f"pack-{n}.idx" in midx.names for n in doomed):
            return True
        if not _unlink_midx_file(midx_path):
            return False
    try:
        siblings = [p for p in pack_dir.glob("multi-pack-index-*") if p.suffix in (".bitmap", ".rev")]
    except OSError:
        siblings = []
    for sibling in siblings:
        _unlink_midx_file(sibling)
    key = str(gitdir)
    _LOOKUP_SOURCES.pop(key, None)
    _RETIRED_SOURCES.pop(key, None)
    return True


def write_object(
    gitdir: Path, kind: bytes, payload: bytes, *, created: Optional[set] = None
) -> str:
    """`created`, when given, receives `sha` iff this call placed (or, inside an
    `object_batch`, queued) a new object not already loose. Not proof of
    novelty on its own -- the object may already sit in a pack."""
    body = kind + b" " + str(len(payload)).encode("ascii") + b"\x00" + payload
    sha = hashlib.sha1(body).hexdigest()
    path = _obj_path(gitdir, sha)
    state = getattr(_BATCH, "state", None)
    if state is not None and state[0] in (None, Path(gitdir)):
        state[0] = Path(gitdir)
        if sha not in state[1] and not path.exists():
            if created is not None:
                created.add(sha)
            state[1][sha] = (kind, payload)
        return sha
    def _place() -> bool:
        if path.exists():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        tmp.write_bytes(zlib.compress(body))
        if not _replace_with_retry(tmp, path):
            # CONTENT-ADDRESSED, so a lost race is not a lost write. `path` is
            # keyed on the SHA-1 of exactly these bytes: if it exists now, a
            # peer wrote byte-identical content and the object IS in the store.
            # That is a success, not a fallback -- there is no version of this
            # object that differs. No other site in this module may reason this
            # way, which is why it is not folded into the helper.
            if not path.exists():
                raise OSError(
                    f"write_object: could not place {sha} at {path} -- the "
                    f"destination stayed locked and no peer wrote it"
                )
            try:
                tmp.unlink()
            except OSError:
                pass
        return True

    # Bounded: a kernel-blocked stat/mkdir/write (defrag pass, 2026-11-02) refuses with
    # TimeoutError. Safe to abandon -- the object is content-addressed, so a late finish is
    # idempotent; the caller sees a refusal, never a half-written ref.
    # Key is the object path, not its fan-out dir: run_bounded stalls a whole key after one
    # overrun and makes a second caller wait on the first, so a dir key let one slow object
    # (a Windows AV/indexer scan of a fresh tmp file) fail every other object sharing its
    # 1-in-256 `objects/xx` dir -- a memo send's blob/tree/commit -- with the 2.0s TimeoutError.
    placed = run_bounded(
        f"write-object:{path}", _place, deadline=_WRITE_OBJECT_DEADLINE_SECS, default=None
    )
    if placed is None:
        raise TimeoutError(
            f"write_object: {sha} not placed within {_WRITE_OBJECT_DEADLINE_SECS}s "
            f"(filesystem stalled): {path}"
        )
    if placed and created is not None:
        created.add(sha)
    return sha


def build_tree(gitdir: Path, entries: dict) -> str:
    tree: dict = {}
    for path, (mode, sha) in entries.items():
        node = tree
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = (mode, sha)

    def emit(node: dict) -> str:
        items = []
        for name, val in node.items():
            if isinstance(val, dict):
                items.append((name + "/", name, b"40000", emit(val)))
            else:
                mode, sha = val
                items.append((name, name, oct(mode)[2:].encode("ascii"), sha))
        items.sort(key=lambda t: t[0])
        buf = b"".join(
            mode_bytes + b" " + name.encode("utf-8") + b"\x00" + bytes.fromhex(sha)
            for _, name, mode_bytes, sha in items
        )
        return write_object(gitdir, b"tree", buf)

    return emit(tree)


class _GitReadModelError(Exception):
    pass


class PackReadDeadline(_GitReadModelError):
    """An object read ran past `PACK_READ_DEADLINE_SECS`: the one cumulative wall of the outermost
    read (loose, packs, retry, alternates, delta bases), or a cooperative window check. Never
    means "object missing"."""


class PackReadStalled(PackReadDeadline):
    """`retry_past_stall` spent its one retry and the read still hit the wall: a persisting storage stall."""


# Base wall per attempt of an outermost object read; the base must stay below the warm server's
# STALL_DUMP_SECS (10s), and git must not import coordinator_core.warm, so a test pins it. The
# sized wall (`_sized_wall`) and the one inner retry exceed that at several hundred packs.
PACK_READ_DEADLINE_SECS = 4.0
# Added to the base wall once per `.idx` in the cached pack listing: one cold read probes every
# index, and observed probes run 0.02-0.118s each, so the wall must cover the sum.
PACK_READ_PER_IDX_SECS = 0.01
_pack_clock = time.monotonic
_NO_INNER_RETRY: "contextvars.ContextVar[bool]" = contextvars.ContextVar("pack_no_inner_retry", default=False)
_PACK_DEADLINE = threading.local()
_PACK_WORKER = threading.local()
_PACK_STALLED = object()
PACK_READ_STALLED_ADVISORY = "pack_read_stalled"
PACK_STALL_COOLDOWN_SECS = 15.0
_PACK_STALL_UNTIL: "dict[str, float]" = {}
_PACK_LATCH_BYPASS: "contextvars.ContextVar[frozenset[str]]" = contextvars.ContextVar(
    "pack_latch_bypass", default=frozenset()
)


_READ_BUDGET: "contextvars.ContextVar[Optional[float]]" = contextvars.ContextVar("pack_read_budget", default=None)


@contextmanager
def read_budget(secs: float):
    """Cap every object read in this scope by one absolute deadline `secs` from now (nested scopes
    keep the earlier deadline). Each read's wall is `min(remaining, PACK_READ_DEADLINE_SECS)`, no
    re-open retry runs, and expiry raises `PackReadDeadline` without arming the repo-wide stall
    cooldown: a caller's cap is not evidence the drive stalled.

    Trap: an expired read leaves its `run_bounded` key stalled until the worker returns, so a later
    unbudgeted read of the same sha gets the stalled default and does arm the cooldown."""
    deadline = _pack_clock() + secs
    outer = _READ_BUDGET.get()
    token = _READ_BUDGET.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _READ_BUDGET.reset(token)


_PACK_TYPE_NAMES = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
_PACK_TYPE_NUMS = {v: k for k, v in _PACK_TYPE_NAMES.items()}

_MAX_DELTA_DEPTH = 200


class _LazyOffsets(Sequence):
    """Read-only view of a v2 `.idx` offset table; each entry is decoded on
    access, so building one is O(1) in the object count. `table_pos` is the
    byte position of the 32-bit table; the 64-bit table follows it."""

    __slots__ = ("_data", "_table_pos", "_count")

    def __init__(self, data: bytes, table_pos: int, count: int) -> None:
        self._data = data
        self._table_pos = table_pos
        self._count = count

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, i):  # type: ignore[override]
        if i < 0:
            i += self._count
        if not 0 <= i < self._count:
            raise IndexError(i)
        (raw,) = struct.unpack_from(">I", self._data, self._table_pos + i * 4)
        if raw & 0x80000000:
            large_pos = self._table_pos + self._count * 4 + (raw & 0x7FFFFFFF) * 8
            (raw,) = struct.unpack_from(">Q", self._data, large_pos)
        return raw


class _PackIndex(NamedTuple):
    pack_path: Path
    fanout: tuple
    shas: bytes
    offsets: Sequence


def _read_loose_object(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    path = Path(os.fspath(common_dir), "objects", sha[:2], sha[2:])
    try:
        raw = zlib.decompress(path.read_bytes())
    except (OSError, zlib.error):
        return None
    header, _, payload = raw.partition(b"\x00")
    otype, _, _ = header.partition(b" ")
    return otype.decode("ascii", errors="replace"), payload


_PACK_LISTING_CACHE: "dict[str, tuple[Optional[tuple[int, int]], _PackListing]]" = {}

_READ_STORE_REGISTRY = "engine-read-stores"
_RECORDED_READ_STORES: set[str] = set()


def read_store_registry_dir() -> Path:
    """Directory of one file per store this engine's pack reader has opened, named by the sha1 of
    the common dir and holding that path on one line. Under `settings_home()`; an unresolvable
    settings home raises (never a fallback path)."""
    from coordinator_core._settings_home import settings_home

    return settings_home() / _READ_STORE_REGISTRY


def _record_read_store(common_dir: Path) -> None:
    """Record `common_dir` in the registry once per process; no spawn, never raises. Pool workers
    read objects, not the server, so the tick finds stores through this file."""
    key = str(common_dir)
    if key in _RECORDED_READ_STORES:
        return
    _RECORDED_READ_STORES.add(key)
    try:
        registry = read_store_registry_dir()
        registry.mkdir(parents=True, exist_ok=True)
        entry = registry / hashlib.sha1(key.encode("utf-8", "surrogatepass"), usedforsecurity=False).hexdigest()
        try:
            fh = open(entry, "x", encoding="utf-8")
        except FileExistsError:
            # Refresh only an existing entry; failure to create its directory is advisory.
            os.utime(entry)
        else:
            with fh:
                fh.write(key + "\n")
    except Exception as exc:  # noqa: BLE001 -- a registry failure must not fail a read
        _log.warning("engine read-store registry not written (settings_home unresolved?): %s", exc)


def _pack_dir_generation(pack_dir: Path) -> Optional[tuple[int, int]]:
    try:
        st = pack_dir.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _temp_pair_is_complete(idx_path: Path, pack_path: Path) -> bool:
    """A stranded `.tmp-<pid>-pack-<sha>` pair is read as git reads it, but only
    when whole: the idx trailer holds the pack checksum, which must equal the
    pack's last 20 bytes. A torn or in-progress pair fails and stays unlisted."""
    try:
        with open(idx_path, "rb") as f:
            head = f.read(8)
            f.seek(0, os.SEEK_END)
            idx_size = f.tell()
            if head != b"\xfftOc\x00\x00\x00\x02" or idx_size < 8 + 1024 + 40:
                return False
            f.seek(-40, os.SEEK_END)
            idx_pack_sum = f.read(20)
        with open(pack_path, "rb") as f:
            if f.read(4) != b"PACK":
                return False
            f.seek(-20, os.SEEK_END)
            return f.read(20) == idx_pack_sum
    except OSError:
        return False


class _PackListing(Sequence):
    """The `(idx_path, pack_path)` pairs under one `objects/pack/`, in name order, each pair's
    `Path`s built on first access; `order` ranks positions newest `.idx` first and `names` holds the
    `.idx` file names, both taken by the scan that built the listing (building ~6000 `Path`s
    for a lookup that touches a few packs is the cost this avoids)."""

    __slots__ = ("_pack_dir", "names", "order", "_pairs")

    def __init__(self, pack_dir: Path, names: list[str], mtimes: list[int]) -> None:
        self._pack_dir = pack_dir
        self.names = names
        self.order = sorted(range(len(names)), key=mtimes.__getitem__, reverse=True)
        self._pairs: dict[int, tuple[Path, Path]] = {}

    def __len__(self) -> int:
        return len(self.names)

    def __getitem__(self, i):  # type: ignore[override]
        pair = self._pairs.get(i)
        if pair is None:
            name = self.names[i]
            pair = self._pairs[i] = (self._pack_dir / name, self._pack_dir / (name[:-4] + ".pack"))
        return pair


def _pack_listing(common_dir: Path, *, revalidate: bool = True) -> _PackListing:
    key = str(common_dir)
    pack_dir = common_dir / "objects" / "pack"
    cached = _PACK_LISTING_CACHE.get(key)
    if cached is not None:
        if not revalidate:
            return cached[1]
        generation = _pack_dir_generation(pack_dir)
        if cached[0] == generation:
            return cached[1]
    else:
        generation = _pack_dir_generation(pack_dir)
        _record_read_store(common_dir)
    kept: list[str] = []
    kept_mtimes: list[int] = []
    if generation is not None:
        names: set[str] = set()
        mtimes: dict[str, int] = {}
        try:
            with os.scandir(pack_dir) as it:
                for e in it:
                    names.add(e.name)
                    if e.name.endswith(".idx"):
                        mtimes[e.name] = e.stat().st_mtime_ns
        except OSError:
            names = set()
        for name in sorted(n for n in names if n.endswith(".idx")):
            pack_name = name[:-4] + ".pack"
            if pack_name not in names:
                continue
            if name.startswith(".") and not (name.startswith(".tmp-") and _temp_pair_is_complete(pack_dir / name, pack_dir / pack_name)):
                continue
            kept.append(name)
            kept_mtimes.append(mtimes.get(name, 0))
    result = _PackListing(pack_dir, kept, kept_mtimes)
    _PACK_LISTING_CACHE[key] = (generation, result)
    _PACK_INDEXES_BY_LISTING.pop(key, None)
    retired = _LOOKUP_SOURCES.pop(key, None)
    if retired is not None:
        _RETIRED_SOURCES[key] = retired
    _LAST_HIT_PACK.pop(key, None)
    return result


def _iter_pack_files(common_dir: Path, *, revalidate: bool = True) -> list[tuple[Path, Path]]:
    """Lists `(idx_path, pack_path)` pairs under `objects/pack/`, cached per
    `common_dir` -- see `_PACK_LISTING_CACHE` above for why that is safe in
    the warm long-running engine this module sits in.

    `revalidate=True`, the default and what every caller outside this module
    gets, stats the pack directory and rebuilds when the pack set has
    changed, so no caller ever sees a stale pack set. A caller whose answer
    cannot be changed by a newly-arrived pack passes `revalidate=False` to
    skip even that one stat."""
    return list(_pack_listing(common_dir, revalidate=revalidate))


_PACK_INDEXES_BY_LISTING: "dict[str, list[tuple[Path, Path, _PackIndex]]]" = {}
# Position in the `_pack_indexes` list of the pack that answered the previous
# hit among the small uncovered set, per `str(common_dir)`; cleared whenever
# that list is rebuilt.
_LAST_HIT_PACK: "dict[str, int]" = {}


class _LazyPackIndexes(Sequence):
    """The pack set, newest first (a walk reads recent commits, which sit in recently written
    packs), each `.idx` parsed on first access.

    Trap: an entry's index is `None` when its `.idx` is unparseable; only
    iteration skips those, positional access returns them, so a caller
    indexing by position must test for `None`. Parsing every index up front
    costs ~90ms on a 1800-pack repo, and a lookup that hits a recent pack
    never needs the rest."""

    __slots__ = ("_listing", "_order", "_parsed")

    def __init__(self, listing: _PackListing) -> None:
        self._listing = listing
        self._order = listing.order
        self._parsed: dict[int, Optional[_PackIndex]] = {}

    def __len__(self) -> int:
        return len(self._order)

    def names(self) -> "dict[str, int]":
        """`.idx` file name -> position, without parsing any index."""
        names = self._listing.names
        return {names[j]: i for i, j in enumerate(self._order)}

    def pack_path(self, i: int) -> Path:
        return self._listing[self._order[i]][1]

    def __getitem__(self, i):  # type: ignore[override]
        idx_path, pack_path = self._listing[self._order[i]]
        if i not in self._parsed:
            self._parsed[i] = _parse_pack_index(idx_path)
        return idx_path, pack_path, self._parsed[i]

    def __iter__(self):
        for i in range(len(self._order)):
            entry = self[i]
            if entry[2] is not None:
                yield entry


def _pack_indexes(
    common_dir: Path, *, revalidate: bool = True
) -> Sequence[tuple[Path, Path, "Optional[_PackIndex]"]]:
    key = str(common_dir)
    listing = _pack_listing(common_dir, revalidate=revalidate)
    cached = _PACK_INDEXES_BY_LISTING.get(key)
    if cached is not None:
        return cached
    result = _LazyPackIndexes(listing)
    _PACK_INDEXES_BY_LISTING[key] = result
    return result


_PACK_INDEX_CACHE_MAX_ENTRIES = 4096
_PACK_INDEX_CACHE: "OrderedDict[tuple[str, int, int], Optional[_PackIndex]]" = OrderedDict()


_PACK_PROBES: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("pack_probes", default=None)
_PACK_PROBE_REPORT_MAX = 36


def _parse_pack_index(idx_path: Path) -> Optional[_PackIndex]:
    """Parses a v2 pack `.idx`, memoized by `(path, st_mtime_ns, st_size)`
    -- see `_PACK_INDEX_CACHE` above for why this is safe against a live
    `git gc`/fetch despite the warm long-running engine this module sits
    in. A `stat()` failure (file vanished under us) skips the cache and
    falls through to the uncached parse, which then degrades to `None` in
    the usual way. Inside `_under_read_wall` each probe is timed into the wall's probe list."""
    probes = _PACK_PROBES.get()
    if probes is None:
        return _parse_pack_index_memoized(idx_path)
    entry = [idx_path.name, time.perf_counter(), None]
    probes.append(entry)
    try:
        return _parse_pack_index_memoized(idx_path)
    finally:
        entry[2] = time.perf_counter() - entry[1]


def _probe_report(probes: list) -> str:
    """Slowest-first `name=elapsed` list; a probe still in flight is reported with its running time."""
    now = time.perf_counter()
    rows = [(name, (now - start) if took is None else took, took is None) for name, start, took in list(probes)]
    rows.sort(key=lambda r: r[1], reverse=True)
    shown = ", ".join(f"{n}={e:.3f}s{' (in flight)' if live else ''}" for n, e, live in rows[:_PACK_PROBE_REPORT_MAX])
    more = f" (+{len(rows) - _PACK_PROBE_REPORT_MAX} more)" if len(rows) > _PACK_PROBE_REPORT_MAX else ""
    return f"{len(rows)} .idx probed, slowest first: {shown}{more}"


def _parse_pack_index_memoized(idx_path: Path) -> Optional[_PackIndex]:
    try:
        st = idx_path.stat()
    except OSError:
        return _parse_pack_index_uncached(idx_path)
    key = (str(idx_path), st.st_mtime_ns, st.st_size)
    if key in _PACK_INDEX_CACHE:
        _PACK_INDEX_CACHE.move_to_end(key)
        return _PACK_INDEX_CACHE[key]
    result = _parse_pack_index_uncached(idx_path)
    _PACK_INDEX_CACHE[key] = result
    _PACK_INDEX_CACHE.move_to_end(key)
    while len(_PACK_INDEX_CACHE) > _PACK_INDEX_CACHE_MAX_ENTRIES:
        _PACK_INDEX_CACHE.popitem(last=False)
    return result


def _parse_pack_index_uncached(idx_path: Path) -> Optional[_PackIndex]:
    try:
        data = idx_path.read_bytes()
    except OSError:
        data = b""
    if not (len(data) >= 8 and data[:4] == b"\xfftOc" and struct.unpack(">I", data[4:8])[0] == 2):
        return None
    pos = 8
    fanout = struct.unpack(">256I", data[pos : pos + 1024])
    pos += 1024
    count = fanout[255]
    shas = data[pos : pos + count * 20]
    pos += count * 20
    pos += count * 4
    if len(data) < pos + count * 4:
        return None  # truncated: the lazy table would otherwise raise struct.error at lookup, not parse
    offsets = _LazyOffsets(data, pos, count)
    return _PackIndex(idx_path.with_suffix(".pack"), fanout, shas, offsets)


def _pack_index_find(pidx: _PackIndex, sha_hex: str) -> Optional[int]:
    try:
        target = bytes.fromhex(sha_hex)
    except ValueError:
        return None
    if len(target) != 20:
        return None
    first_byte = target[0]
    lo = pidx.fanout[first_byte - 1] if first_byte > 0 else 0
    hi = pidx.fanout[first_byte]
    while lo < hi:
        mid = (lo + hi) // 2
        mid_sha = pidx.shas[mid * 20 : mid * 20 + 20]
        if mid_sha == target:
            return pidx.offsets[mid]
        if mid_sha < target:
            lo = mid + 1
        else:
            hi = mid
    return None


class _Midx(NamedTuple):
    data: bytes
    fanout: tuple
    oidl: int
    ooff: int
    loff: Optional[int]
    loff_len: int
    names: tuple


_MIDX_CACHE_MAX_ENTRIES = 8
_MIDX_CACHE: "OrderedDict[tuple[str, int, int], Optional[_Midx]]" = OrderedDict()


def _parse_midx_uncached(path: Path) -> Optional[_Midx]:
    """Parses a v1 SHA-1 `multi-pack-index`; any structural inconsistency
    (torn write, base files, other hash) yields `None` so lookup falls back
    to the per-pack path."""
    try:
        data = path.read_bytes()
        if len(data) < 12 + 12 + 20 or data[:4] != b"MIDX" or data[4] != 1 or data[5] != 1:
            return None
        nchunks, nbase = data[6], data[7]
        (npacks,) = struct.unpack_from(">I", data, 8)
        if nbase != 0 or nchunks == 0:
            return None
        end = len(data) - 20
        table = [struct.unpack_from(">4sQ", data, 12 + 12 * i) for i in range(nchunks + 1)]
        if table[-1][1] != end:
            return None
        chunks: dict[bytes, tuple[int, int]] = {}
        for (cid, start), (_nid, stop) in zip(table, table[1:]):
            if not 12 + 12 * (nchunks + 1) <= start <= stop <= end:
                return None
            chunks[cid] = (start, stop - start)
        for need in (b"OIDF", b"OIDL", b"OOFF", b"PNAM"):
            if need not in chunks:
                return None
        oidf, oidf_len = chunks[b"OIDF"]
        if oidf_len != 1024:
            return None
        fanout = struct.unpack_from(">256I", data, oidf)
        count = fanout[255]
        oidl, oidl_len = chunks[b"OIDL"]
        ooff, ooff_len = chunks[b"OOFF"]
        if oidl_len != count * 20 or ooff_len != count * 8:
            return None
        pnam, pnam_len = chunks[b"PNAM"]
        names = tuple(
            n.decode("utf-8", errors="replace") for n in data[pnam : pnam + pnam_len].split(b"\x00")[:npacks]
        )
        if len(names) != npacks:
            return None
        loff = chunks.get(b"LOFF")
        return _Midx(data, fanout, oidl, ooff, loff[0] if loff else None, loff[1] if loff else 0, names)
    except (OSError, struct.error, IndexError):
        return None


def _parse_midx(common_dir: Path) -> Optional[_Midx]:
    """Memoized by `(path, st_mtime_ns, st_size)` like `_parse_pack_index`."""
    path = common_dir / "objects" / "pack" / "multi-pack-index"
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _MIDX_CACHE:
        _MIDX_CACHE.move_to_end(key)
        return _MIDX_CACHE[key]
    result = _parse_midx_uncached(path)
    _MIDX_CACHE[key] = result
    while len(_MIDX_CACHE) > _MIDX_CACHE_MAX_ENTRIES:
        _MIDX_CACHE.popitem(last=False)
    return result


def _midx_find(midx: _Midx, target: bytes) -> Optional[tuple[int, int]]:
    """One fanout bisect: `(pack id, offset)` or `None`."""
    first = target[0]
    lo = midx.fanout[first - 1] if first > 0 else 0
    hi = midx.fanout[first]
    data = midx.data
    while lo < hi:
        mid = (lo + hi) // 2
        p = midx.oidl + mid * 20
        mid_sha = data[p : p + 20]
        if mid_sha == target:
            pack_id, off = struct.unpack_from(">II", data, midx.ooff + mid * 8)
            if off & 0x80000000:
                if midx.loff is None or (off & 0x7FFFFFFF) * 8 + 8 > midx.loff_len:
                    return None
                (off,) = struct.unpack_from(">Q", data, midx.loff + (off & 0x7FFFFFFF) * 8)
            return pack_id, off
        if mid_sha < target:
            lo = mid + 1
        else:
            hi = mid
    return None


#: Packs a MIDX does not cover are probed one by one only up to this many
#: (a handful of fresh packs keeps lazy, stop-at-hit idx parsing); past it
#: one merged sorted table answers for all of them.
_UNCOVERED_LAZY_MAX = 8

#: Past `_UNCOVERED_LAZY_MAX`, a source's first `_PROBES_BEFORE_MERGE` lookups probe only the
#: `_PROBE_NEWEST` newest uncovered packs (recent objects sit there, and a few lookups never repay
#: parsing hundreds of indexes); a miss there, or the next lookup, builds the merged table.
_PROBE_NEWEST = 64
_PROBES_BEFORE_MERGE = 32


class _LookupSource:
    """Where a sha lives, for one pack listing: the MIDX, then the packs the
    MIDX does not name (newer than it)."""

    __slots__ = ("indexes", "midx", "midx_pos", "uncovered", "_merged", "_probes", "_pos_name", "_sids", "_sid_pos", "_prior", "_survivors")

    #: Merged-table value: `(segment id << 32) | entry number`; the pack offset is read on a hit only.
    #: A segment id names one pack for the life of the process, so it survives listing changes;
    #: `_sid_pos` maps it to the pack's position in the current listing.
    _ENTRY_BITS = 32

    def __init__(
        self, common_dir: Path, indexes: "_LazyPackIndexes", prior: "Optional[_LookupSource]" = None
    ) -> None:
        self.indexes = indexes
        self.midx = _parse_midx(common_dir)
        names = indexes.names() if isinstance(indexes, _LazyPackIndexes) else {e[0].name: i for i, e in enumerate(indexes)}
        self._pos_name = {i: n for n, i in names.items()}
        self._sids: "dict[str, int]" = {}
        self._sid_pos: "dict[int, int]" = {}
        # Only a prior source that built its table has segments worth carrying forward.
        self._prior = prior if prior is not None and prior._merged is not None else None
        if self.midx is None:
            self.midx_pos: list = []
            self.uncovered = sorted(names.values())
        else:
            self.midx_pos = [names.get(n) for n in self.midx.names]
            covered = set(self.midx.names)
            self.uncovered = sorted(i for n, i in names.items() if n not in covered)
        self._merged: "Optional[dict[bytes, int]]" = None
        self._probes = 0
        self._survivors: "Optional[list[int]]" = None

    def _merged_table(self) -> "dict[bytes, int]":
        """sha -> `(segment id << 32) | entry number` over every uncovered pack; the lowest position
        (newest pack) wins a sha held by several, as the sorted-table bisect it replaces did.

        A table carried from the prior source (same repo, earlier pack listing) keeps its segments:
        only packs absent from it are built and added. A removed pack forces a rebuild, since the
        table cannot say which older pack its shas were shadowing."""
        if self._merged is not None:
            return self._merged
        prior, self._prior = self._prior, None
        pos_of = {self._pos_name[i]: i for i in self.uncovered}
        if prior is not None and not (set(prior._sids) - pos_of.keys()):
            table = prior._merged
            # The prior source is retired; a straggler holding it rebuilds its own table.
            prior._merged = None
            self._sids = dict(prior._sids)
            added = [n for n in pos_of if n not in self._sids]
        else:
            table = {}
            added = list(pos_of)
        floor = min((pos_of[n] for n in self._sids), default=None)
        for n in added:
            self._sids[n] = next(_SEGMENT_IDS)
        self._sid_pos = {self._sids[n]: p for n, p in pos_of.items() if n in self._sids}
        for n in sorted(added, key=pos_of.__getitem__, reverse=True):
            i = pos_of[n]
            sid = self._sids[n]
            pidx = self.indexes[i][2]
            if pidx is None:
                continue
            shas = pidx.shas
            count = len(shas) // 20
            base = sid << self._ENTRY_BITS
            pairs = zip([shas[k : k + 20] for k in range(0, count * 20, 20)], range(base, base + count))
            if floor is None or i < floor:
                table.update(pairs)
                floor = i
            else:
                sid_pos = self._sid_pos
                for sha, packed in pairs:
                    held = table.get(sha)
                    if held is None or sid_pos.get(held >> self._ENTRY_BITS, i + 1) > i:
                        table[sha] = packed
        self._merged = table
        return table

    def find(self, key: str, sha_hex: str, target: bytes) -> Optional[tuple[int, int]]:
        """`(position in indexes, offset)` or `None`.

        A MIDX hit naming a pack that is gone makes only that pack absent: the uncovered packs
        answer first (a consolidation's output is newer than the MIDX), then the surviving
        covered packs' own indexes."""
        gone = False
        if self.midx is not None:
            hit = _midx_find(self.midx, target)
            if hit is not None and hit[0] < len(self.midx_pos):
                pos = self.midx_pos[hit[0]]
                if pos is not None:
                    return pos, hit[1]
                gone = True
        found = self._find_uncovered(key, sha_hex, target)
        if found is None and gone:
            return self._find_survivor(sha_hex)
        return found

    def _find_survivor(self, sha_hex: str) -> Optional[tuple[int, int]]:
        """Probe the covered packs that still exist; the list is built on the first gone-pack
        hit, and each survivor's `.idx` is parsed at most once per source (the pack set caches it)."""
        survivors = self._survivors
        if survivors is None:
            survivors = self._survivors = [p for p in self.midx_pos if p is not None]
            survivors.sort()
        for i in survivors:
            pidx = self.indexes[i][2]
            if pidx is None:
                continue
            offset = _pack_index_find(pidx, sha_hex)
            if offset is not None:
                return i, offset
        return None

    def _find_uncovered(self, key: str, sha_hex: str, target: bytes) -> Optional[tuple[int, int]]:
        lazy = len(self.uncovered) <= _UNCOVERED_LAZY_MAX
        probing = not lazy and self._merged is None and self._probes < _PROBES_BEFORE_MERGE
        if lazy or probing:
            order = self.uncovered if lazy else self.uncovered[:_PROBE_NEWEST]
            if probing:
                self._probes += 1
            last = _LAST_HIT_PACK.get(key)
            if last is not None and last in order:
                order = [last] + [i for i in order if i != last]
            for i in order:
                pidx = self.indexes[i][2]
                if pidx is None:
                    continue
                offset = _pack_index_find(pidx, sha_hex)
                if offset is not None:
                    _LAST_HIT_PACK[key] = i
                    return i, offset
            if lazy:
                return None
        packed = self._merged_table().get(target)
        if packed is None:
            return None
        i = self._sid_pos[packed >> self._ENTRY_BITS]
        pidx = self.indexes[i][2]
        if pidx is None:
            return None
        return i, pidx.offsets[packed & ((1 << self._ENTRY_BITS) - 1)]


_LOOKUP_SOURCES: "dict[str, _LookupSource]" = {}
# The source a listing change retired, per `str(common_dir)`: its merged table seeds the next one.
_RETIRED_SOURCES: "dict[str, _LookupSource]" = {}
_SEGMENT_IDS = itertools.count()


def _locate_packed(common_dir: Path, sha: str, *, revalidate: bool) -> "Optional[tuple[_LazyPackIndexes, int, int]]":
    try:
        target = bytes.fromhex(sha)
    except ValueError:
        return None
    if len(target) != 20:
        return None
    key = str(common_dir)
    indexes = _pack_indexes(common_dir, revalidate=revalidate)
    src = _LOOKUP_SOURCES.get(key)
    if src is None or src.indexes is not indexes:
        src = _LookupSource(common_dir, indexes, _RETIRED_SOURCES.pop(key, None))
        _LOOKUP_SOURCES[key] = src
    hit = src.find(key, sha, target)
    if hit is None:
        return None
    return indexes, hit[0], hit[1]


def _read_pack_bytes(pack_path: Path) -> bytes | mmap.mmap:
    # The mmap outlives the file handle (it holds its own descriptor) and is
    # released when the caller drops it. ValueError is mmap's refusal of a
    # zero-length file, so the fallback read is always empty, never a big pack.
    with open(pack_path, "rb") as fh:
        try:
            return mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:
            return b""


_PACK_MAPS_NAMESPACE = "pack-maps"


def _close_pack_maps(maps: dict) -> None:
    for m in maps.values():
        close = getattr(m, "close", None)
        if close is not None:
            try:
                close()
            except (BufferError, ValueError):
                pass
    maps.clear()


class _ScopedPackMaps:
    """Open pack maps for one `call_io_scope` block. The scope has no exit hook, so the
    maps are closed when the scope drops this holder (finalizer); never hold it longer,
    Windows refuses to delete a mapped pack."""

    def __init__(self) -> None:
        self.maps: dict = {}
        weakref.finalize(self, _close_pack_maps, self.maps)


def _pack_bytes_for_read(pack_path: Path) -> bytes | mmap.mmap:
    """Pack bytes, opened once per `call_io_scope` block; outside one, opened per read."""
    if not call_io_scope.scope_open():
        return _read_pack_bytes(pack_path)
    holder = call_io_scope.memo(_PACK_MAPS_NAMESPACE, "", _ScopedPackMaps)
    key = str(pack_path)
    cached = holder.maps.get(key)
    if cached is None:
        cached = _read_pack_bytes(pack_path)
        holder.maps[key] = cached
    return cached


def _delta_read_size(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not (byte & 0x80):
            break
    return result, pos


def _apply_git_delta(base: bytes, delta: bytes) -> bytes:
    pos = 0
    _base_size, pos = _delta_read_size(delta, pos)
    _result_size, pos = _delta_read_size(delta, pos)
    out = bytearray()
    n = len(delta)
    while pos < n:
        opcode = delta[pos]
        pos += 1
        if opcode & 0x80:
            copy_offset = 0
            copy_size = 0
            if opcode & 0x01:
                copy_offset |= delta[pos]
                pos += 1
            if opcode & 0x02:
                copy_offset |= delta[pos] << 8
                pos += 1
            if opcode & 0x04:
                copy_offset |= delta[pos] << 16
                pos += 1
            if opcode & 0x08:
                copy_offset |= delta[pos] << 24
                pos += 1
            if opcode & 0x10:
                copy_size |= delta[pos]
                pos += 1
            if opcode & 0x20:
                copy_size |= delta[pos] << 8
                pos += 1
            if opcode & 0x40:
                copy_size |= delta[pos] << 16
                pos += 1
            if copy_size == 0:
                copy_size = 0x10000
            out += base[copy_offset : copy_offset + copy_size]
        elif opcode != 0:
            out += delta[pos : pos + opcode]
            pos += opcode
        else:
            raise _GitReadModelError("invalid pack delta opcode 0")
    return bytes(out)


def _zlib_decompress_bounded(pack_bytes: bytes, pos: int, size_hint: int) -> bytes:
    mv = memoryview(pack_bytes)
    n = len(pack_bytes)
    d = zlib.decompressobj()
    out = bytearray()
    cur = pos
    window = max(64, size_hint + 64) if size_hint else 4096
    while True:
        deadline = getattr(_PACK_DEADLINE, "at", None)
        if deadline is not None and _pack_clock() > deadline:
            raise PackReadDeadline(f"pack read past deadline at offset {pos}")
        end = min(cur + window, n)
        if end <= cur:
            raise _GitReadModelError(f"truncated zlib stream in pack object at offset {pos}")
        out += d.decompress(mv[cur:end])
        cur = end
        if d.eof:
            return bytes(out)
        window *= 2


def _read_pack_object_at(
    common_dir: Path, pack_path: Path, pack_bytes: bytes, offset: int, _depth: int = 0
) -> tuple[int, bytes]:
    # Depth guard against a cyclic/over-deep OFS_DELTA chain (the direct
    # self-recursion below); REF_DELTA cycles route through `_read_object`
    # and aren't depth-threaded, so a caller catches `RecursionError` too.
    if _depth > _MAX_DELTA_DEPTH:
        raise _GitReadModelError(f"delta chain exceeds max depth {_MAX_DELTA_DEPTH} (cyclic/corrupt pack?)")
    pos = offset
    first = pack_bytes[pos]
    pos += 1
    type_num = (first >> 4) & 0x7
    # Object header size varint (7 bits/byte, little-endian, MSB continuation
    # flag) -- for a non-delta object this is the uncompressed content size;
    # for OFS_DELTA/REF_DELTA it's the uncompressed size of the delta STREAM
    # itself (base-size + copy/insert opcodes), which is exactly the byte
    # count `_zlib_decompress_bounded` needs to size its first window.
    usize = first & 0x0F
    shift = 4
    byte = first
    while byte & 0x80:
        byte = pack_bytes[pos]
        pos += 1
        usize |= (byte & 0x7F) << shift
        shift += 7

    if type_num == 6:  # OFS_DELTA
        byte = pack_bytes[pos]
        pos += 1
        base_rel_offset = byte & 0x7F
        while byte & 0x80:
            byte = pack_bytes[pos]
            pos += 1
            base_rel_offset += 1
            base_rel_offset = (base_rel_offset << 7) | (byte & 0x7F)
        base_offset = offset - base_rel_offset
        if base_offset < 0:
            raise _GitReadModelError(f"OFS_DELTA base offset underflow: {base_offset}")
        delta = _zlib_decompress_bounded(pack_bytes, pos, usize)
        base_type, base_content = _read_pack_object_at(common_dir, pack_path, pack_bytes, base_offset, _depth + 1)
        return base_type, _apply_git_delta(base_content, delta)

    if type_num == 7:  # REF_DELTA
        base_sha = pack_bytes[pos : pos + 20].hex()
        pos += 20
        delta = _zlib_decompress_bounded(pack_bytes, pos, usize)
        base = _read_object(common_dir, base_sha)
        if base is None:
            raise _GitReadModelError(f"REF_DELTA base object missing: {base_sha}")
        base_type_name, base_content = base
        base_type_num = _PACK_TYPE_NUMS.get(base_type_name)
        if base_type_num is None:
            raise _GitReadModelError(f"REF_DELTA base object has unsupported type: {base_type_name}")
        return base_type_num, _apply_git_delta(base_content, delta)

    content = _zlib_decompress_bounded(pack_bytes, pos, usize)
    return type_num, content


def packed_contains(common_dir: Path, sha: str) -> bool:
    """Index-only membership: no pack bytes are read or inflated. Runs under the read wall; an
    overrun raises `PackReadDeadline`, never False."""
    common = Path(common_dir)
    return _under_read_wall(
        "pack-listing", common, sha, lambda: _locate_packed(common, sha, revalidate=False) is not None
    )


def _drop_scoped_pack_map(pack_path: Path) -> None:
    if not call_io_scope.scope_open():
        return
    holder = call_io_scope.memo(_PACK_MAPS_NAMESPACE, "", _ScopedPackMaps)
    stale = holder.maps.pop(str(pack_path), None)
    close = getattr(stale, "close", None)
    if close is not None:
        try:
            close()
        except (BufferError, ValueError):
            pass


def _read_pack_object_deadlined(
    common_dir: Path, pack_path: Path, pack_bytes: bytes, offset: int
) -> tuple[int, bytes]:
    """Outermost pack read owns the deadline; a nested REF_DELTA base read inherits it.
    One expiry re-opens the pack and retries; a second raises `PackReadDeadline`."""
    if getattr(_PACK_DEADLINE, "at", None) is not None:
        return _read_pack_object_at(common_dir, pack_path, pack_bytes, offset)
    budget = _READ_BUDGET.get()
    try:
        for attempt in (0, 1):
            now = _pack_clock()
            wall = _sized_wall(common_dir)
            _PACK_DEADLINE.at = now + wall if budget is None else min(budget, now + wall)
            try:
                return _read_pack_object_at(common_dir, pack_path, pack_bytes, offset)
            except PackReadDeadline:
                if attempt or budget is not None:
                    raise
                _drop_scoped_pack_map(pack_path)
                pack_bytes = _read_pack_bytes(pack_path)
        raise AssertionError("unreachable")
    finally:
        _PACK_DEADLINE.at = None


def _under_read_wall(kind: str, common_dir: Path, sha: str, fn) -> Any:
    """Run `fn()` under the one hard wall: a kernel-blocked open, listing or page fault cannot
    reach the cooperative `_PACK_DEADLINE` check, so the caller leaves a stalled drive's worker
    behind and gets `PackReadDeadline`. The outermost caller owns the wall; any read nested in
    the worker (`_PACK_WORKER.inside`) runs inline against the same deadline, never a fresh one."""
    if getattr(_PACK_WORKER, "inside", False):
        return fn()
    ckey = str(common_dir)
    if ckey not in _PACK_LATCH_BYPASS.get() and _pack_clock() < _PACK_STALL_UNTIL.get(ckey, 0.0):
        raise PackReadDeadline(
            f"{PACK_READ_STALLED_ADVISORY}: pack reads under {common_dir} are failing fast after a stall"
        )
    budget = _READ_BUDGET.get()
    full = _sized_wall(common_dir)
    wall = full
    if budget is not None:
        remaining = budget - _pack_clock()
        if remaining <= 0:
            raise PackReadDeadline(f"read budget spent before {kind} of {sha}")
        wall = min(remaining, wall)
    attempts = 1 if _NO_INNER_RETRY.get() else 2
    all_probes: list = []
    out = _PACK_STALLED
    # Keyed per sha: run_bounded serialises callers sharing a key, and pool workers read one
    # repo's packs concurrently. The per-repo cooldown above is what stops a stalled drive
    # costing every distinct sha its own full wait. The retry takes a fresh key: the first
    # attempt's overrun worker still holds its own.
    base_key = f"{kind}:{ckey}:{sha}"
    for attempt in range(attempts):
        if attempt:
            wall = full
            if budget is not None:
                remaining = budget - _pack_clock()
                if remaining <= 0:
                    raise PackReadDeadline(f"read budget exhausted during {kind} of {sha}")
                wall = min(remaining, wall)
        probes: list = []
        all_probes.append(probes)
        probe_token = _PACK_PROBES.set(probes)
        try:
            ctx = contextvars.copy_context()
        finally:
            _PACK_PROBES.reset(probe_token)

        def _work(ctx=ctx) -> Any:
            _PACK_WORKER.inside = True
            try:
                return ctx.run(fn)
            finally:
                _PACK_WORKER.inside = False

        try:
            out = run_bounded(
                base_key if not attempt else base_key + ":retry", _work, deadline=wall, default=_PACK_STALLED
            )
        except PackReadDeadline as exc:
            if not probes:
                raise
            report = _probe_report(probes)
            _log.warning("pack read deadline under %s: %s", common_dir, report)
            raise PackReadDeadline(f"{exc}; {report}") from exc
        if out is not _PACK_STALLED:
            return out
        if budget is not None and wall < full:
            raise PackReadDeadline(f"read budget exhausted during {kind} of {sha} after {wall:.3f}s")
    _PACK_STALL_UNTIL[ckey] = _pack_clock() + PACK_STALL_COOLDOWN_SECS
    merged = [row for part in all_probes for row in part]
    detail = f"; {_probe_report(merged)}" if merged else ""
    shown = round(full, 3)
    _log.warning("pack read stalled under %s after %ss x%d%s", common_dir, shown, attempts, detail)
    raise PackReadDeadline(
        f"{PACK_READ_STALLED_ADVISORY}: pack read under {common_dir} exceeded "
        f"{shown}s (storage stalled){_stall_pack_facts(common_dir)}{detail}"
    )


def _stall_pack_facts(common_dir: Path) -> str:
    """`; packs=N` from the cached listing plus, when `multi-pack-index.lock` exists, its age: a stale
    lock (no git holder) wedges every geometric repack, so packs pile up until reads stall.
    One `os.stat`, called only on the raise path."""
    cached = _PACK_LISTING_CACHE.get(str(common_dir))
    out = f"; packs={len(cached[1])}" if cached is not None else ""
    try:
        age = time.time() - (common_dir / "objects" / "pack" / "multi-pack-index.lock").stat().st_mtime
    except OSError:
        return out
    return f"{out}; multi-pack-index.lock age={max(age, 0.0):.0f}s (stale lock blocks repack: remove if no git runs)"


def _sized_wall(common_dir: Path) -> float:
    """`PACK_READ_DEADLINE_SECS` plus `PACK_READ_PER_IDX_SECS` per `.idx` in the cached pack listing;
    a dict lookup, no listdir, 0 for a repo not yet listed."""
    cached = _PACK_LISTING_CACHE.get(str(common_dir))
    return PACK_READ_DEADLINE_SECS + (len(cached[1]) if cached is not None else 0) * PACK_READ_PER_IDX_SECS


def retry_past_stall(common_dir: Path, fn) -> Any:
    """Run read-only `fn()`; on `PackReadDeadline` run it once more with the stall latch bypassed for
    `common_dir` (one fresh wall, no sleep). A second deadline raises `PackReadStalled`. The latch is
    never cleared, so other callers keep failing fast. Never wrap a mutating call.

    Trap: `_under_read_wall` retries a stalled wall once on its own; inside this function that retry
    is off (`_NO_INNER_RETRY`), so a read here spends at most two walls, never four."""
    no_inner = _NO_INNER_RETRY.set(True)
    try:
        try:
            return fn()
        except PackReadStalled:
            raise
        except PackReadDeadline:
            pass
        token = _PACK_LATCH_BYPASS.set(_PACK_LATCH_BYPASS.get() | {str(common_dir)})
        try:
            return fn()
        except PackReadStalled:
            raise
        except PackReadDeadline as exc:
            raise PackReadStalled(str(exc)) from exc
        finally:
            _PACK_LATCH_BYPASS.reset(token)
    finally:
        _NO_INNER_RETRY.reset(no_inner)


def _search_packs_for_sha(
    common_dir: Path, sha: str, *, revalidate: bool
) -> Optional[tuple[Optional[tuple[str, bytes]]]]:
    """Pack lookup under `_under_read_wall`; inline when `_read_object` already owns the wall."""
    return _under_read_wall(
        "pack-read",
        common_dir,
        sha,
        lambda: _search_packs_for_sha_unbounded(common_dir, sha, revalidate=revalidate),
    )


def _open_packed(common_dir: Path, sha: str, *, revalidate: bool) -> Optional[tuple[Path, bytes, int]]:
    """(pack path, pack bytes, entry offset) for `sha`, or None when no pack holds it."""
    for attempt in (0, 1):
        located = _locate_packed(common_dir, sha, revalidate=revalidate)
        if located is None:
            return None
        indexes, pos, offset = located
        pack_path = indexes.pack_path(pos) if isinstance(indexes, _LazyPackIndexes) else indexes[pos][1]
        try:
            return pack_path, _pack_bytes_for_read(pack_path), offset
        except OSError:
            # A fold deleted the pack this listing names; its objects live in the pack that
            # replaced it, so re-list once and look again.
            if attempt:
                return None
            _PACK_LISTING_CACHE.pop(str(common_dir), None)
            revalidate = True
    return None


def _search_packs_for_sha_unbounded(
    common_dir: Path, sha: str, *, revalidate: bool
) -> Optional[tuple[Optional[tuple[str, bytes]]]]:
    opened = _open_packed(common_dir, sha, revalidate=revalidate)
    if opened is None:
        return None
    pack_path, pack_bytes, offset = opened
    type_num, content = _read_pack_object_deadlined(common_dir, pack_path, pack_bytes, offset)
    type_name = _PACK_TYPE_NAMES.get(type_num)
    if type_name is None:
        return (None,)
    return ((type_name, content),)


def _read_pack_object_by_sha(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    found = _search_packs_for_sha(common_dir, sha, revalidate=False)
    if found is None:
        found = _search_packs_for_sha(common_dir, sha, revalidate=True)
    if found is None:
        return None
    return found[0]


_OBJECT_CACHE_MAX_ENTRIES = 4096
_OBJECT_CACHE: "OrderedDict[tuple[str, str], Optional[tuple[str, bytes]]]" = OrderedDict()
_CACHE_MISS = object()


def _object_cache_get(key: tuple[str, str]):
    if key in _OBJECT_CACHE:
        _OBJECT_CACHE.move_to_end(key)
        return _OBJECT_CACHE[key]
    return _CACHE_MISS


def _object_cache_put(key: tuple[str, str], value: Optional[tuple[str, bytes]]) -> None:
    _OBJECT_CACHE[key] = value
    _OBJECT_CACHE.move_to_end(key)
    while len(_OBJECT_CACHE) > _OBJECT_CACHE_MAX_ENTRIES:
        _OBJECT_CACHE.popitem(last=False)


def unreadable_pack_indexes(common_dir: Path) -> list[str]:
    """`.idx` file names under `common_dir` that do not parse. Parses every index: a degraded-path
    diagnostic, never a lookup."""
    indexes = _pack_indexes(common_dir)
    return [indexes[i][0].name for i in range(len(indexes)) if indexes[i][2] is None]


def read_object(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    return _read_object(common_dir, sha)


def _read_object(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    """Reads a git object by full 40-hex sha. Packs are probed first once the repo's pack lookup source is
    built and cheap to miss on (`_read_local_object`), loose first otherwise. Cached per (common_dir, sha),
    bounded (see `_OBJECT_CACHE` above)."""
    sha = sha.lower()
    state = getattr(_BATCH, "state", None)
    if state is not None and sha in state[1]:
        kind, payload = state[1][sha]
        return kind.decode("ascii"), payload
    key = (str(common_dir), sha)
    cached = _object_cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    result = _under_read_wall("object-read", common_dir, sha, lambda: _read_uncached(common_dir, sha))
    _object_cache_put(key, result)
    return result


def read_objects(common_dir: Path, shas: "Iterable[str]") -> "dict[str, Optional[tuple[str, bytes]]]":
    """`_read_object` for many shas with one worker per wall instead of one per object: each worker reads
    until half its wall is spent, the next takes over the rest. Raises `PackReadDeadline` as a single read does."""
    todo = list(dict.fromkeys(sha.lower() for sha in shas))
    out: "dict[str, Optional[tuple[str, bytes]]]" = {}

    def work(chunk: "list[str]", until: float) -> "dict[str, Optional[tuple[str, bytes]]]":
        got: "dict[str, Optional[tuple[str, bytes]]]" = {}
        for sha in chunk:
            got[sha] = _read_object(common_dir, sha)
            if _pack_clock() >= until:
                break
        return got

    while len(out) < len(todo):
        chunk = todo[len(out):]
        until = _pack_clock() + _sized_wall(common_dir) / 2
        budget = _READ_BUDGET.get()
        if budget is not None:
            until = min(until, (_pack_clock() + budget) / 2)
        out.update(_under_read_wall("object-batch", common_dir, chunk[0], lambda: work(chunk, until)))
    return out


def _read_uncached(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    """Loose, packs (both revalidate passes), then every alternate: the span one wall covers."""
    result = _read_local_object(common_dir, sha)
    if result is None:
        for alt_common in _alternate_common_dirs(common_dir):
            result = _read_local_object(alt_common, sha)
            if result is not None:
                break
    return result


def _read_local_object(common_dir: Path, sha: str) -> Optional[tuple[str, bytes]]:
    """Packs first when this repo's lookup source is already built and cheap to miss on (a midx or at most
    `_UNCOVERED_LAZY_MAX` uncovered packs, or a merged table), else loose first: a pack miss on a cold
    3400-pack repo parses every `.idx` (~140ms), whereas one stat settles a loose object."""
    if _pack_probe_is_cheap(common_dir):
        try:
            found = _search_packs_for_sha(common_dir, sha, revalidate=False)
        except PackReadDeadline:
            raise
        except (_GitReadModelError, zlib.error, struct.error):
            found = None
        if found is not None and found[0] is not None:
            return found[0]
    result = _read_loose_object(common_dir, sha)
    if result is not None:
        return result
    try:
        return _read_pack_object_by_sha(common_dir, sha)
    except PackReadDeadline:
        raise
    except (_GitReadModelError, zlib.error, struct.error):
        return None


def _pack_probe_is_cheap(common_dir: Path) -> bool:
    """True when a pack miss for `common_dir` parses no new `.idx` beyond a handful: its lookup source exists
    and either built its merged table or has at most `_UNCOVERED_LAZY_MAX` uncovered packs."""
    src = _LOOKUP_SOURCES.get(str(common_dir))
    return src is not None and (src._merged is not None or len(src.uncovered) <= _UNCOVERED_LAZY_MAX)


_HEADER_WINDOWS = (64, 256, 1024)


def _loose_object_header(common_dir: Path, sha: str) -> Optional[tuple[str, int]]:
    path = common_dir / "objects" / sha[:2] / sha[2:]
    if not path.is_file():
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read(512)
        head = zlib.decompressobj().decompress(raw, 64)
        header, nul, _ = head.partition(b"\x00")
        otype, _, size = header.partition(b" ")
        if not nul:
            return None
        return otype.decode("ascii", errors="replace"), int(size)
    except (OSError, zlib.error, ValueError):
        return None


def _delta_result_size(pack_bytes: bytes, pos: int) -> int:
    """Result size from the first inflate window of a delta stream: its two leading varints."""
    mv = memoryview(pack_bytes)
    for window in _HEADER_WINDOWS:
        end = min(pos + window, len(pack_bytes))
        if end <= pos:
            break
        head = zlib.decompressobj().decompress(mv[pos:end], 64)
        try:
            _base_size, p = _delta_read_size(head, 0)
            size, _ = _delta_read_size(head, p)
            return size
        except IndexError:
            continue
    raise _GitReadModelError(f"unreadable delta header in pack object at offset {pos}")


def _pack_entry_header_at(
    common_dir: Path, pack_bytes: bytes, offset: int, _depth: int = 0
) -> tuple[str, int]:
    """Type and size of the pack entry at `offset` without inflating its payload; a delta takes
    its size from the delta stream's header and its type from the base chain."""
    if _depth > _MAX_DELTA_DEPTH:
        raise _GitReadModelError(f"delta chain exceeds max depth {_MAX_DELTA_DEPTH} (cyclic/corrupt pack?)")
    pos = offset
    first = pack_bytes[pos]
    pos += 1
    type_num = (first >> 4) & 0x7
    usize = first & 0x0F
    shift = 4
    byte = first
    while byte & 0x80:
        byte = pack_bytes[pos]
        pos += 1
        usize |= (byte & 0x7F) << shift
        shift += 7

    if type_num == 6:  # OFS_DELTA
        byte = pack_bytes[pos]
        pos += 1
        base_rel_offset = byte & 0x7F
        while byte & 0x80:
            byte = pack_bytes[pos]
            pos += 1
            base_rel_offset += 1
            base_rel_offset = (base_rel_offset << 7) | (byte & 0x7F)
        base_offset = offset - base_rel_offset
        if base_offset < 0:
            raise _GitReadModelError(f"OFS_DELTA base offset underflow: {base_offset}")
        base_type, _ = _pack_entry_header_at(common_dir, pack_bytes, base_offset, _depth + 1)
        return base_type, _delta_result_size(pack_bytes, pos)

    if type_num == 7:  # REF_DELTA
        base_sha = pack_bytes[pos : pos + 20].hex()
        pos += 20
        base = read_object_header(common_dir, base_sha)
        if base is None:
            raise _GitReadModelError(f"REF_DELTA base object missing: {base_sha}")
        return base[0], _delta_result_size(pack_bytes, pos)

    type_name = _PACK_TYPE_NAMES.get(type_num)
    if type_name is None:
        raise _GitReadModelError(f"unsupported pack entry type {type_num}")
    return type_name, usize


def _pack_object_header(common_dir: Path, sha: str) -> Optional[tuple[str, int]]:
    for revalidate in (False, True):
        opened = _open_packed(common_dir, sha, revalidate=revalidate)
        if opened is not None:
            _, pack_bytes, offset = opened
            return _pack_entry_header_at(common_dir, pack_bytes, offset)
    return None


def _header_local(common_dir: Path, sha: str) -> Optional[tuple[str, int]]:
    result = _loose_object_header(common_dir, sha)
    if result is not None:
        return result
    try:
        return _pack_object_header(common_dir, sha)
    except PackReadDeadline:
        raise
    except (_GitReadModelError, zlib.error, struct.error, IndexError, RecursionError):
        # RecursionError: a cyclic REF_DELTA chain recurses through read_object_header, which
        # carries no depth counter.
        return None


def _header_uncached(common_dir: Path, sha: str) -> Optional[tuple[str, int]]:
    result = _header_local(common_dir, sha)
    if result is None:
        for alt_common in _alternate_common_dirs(common_dir):
            result = _header_local(alt_common, sha)
            if result is not None:
                break
    return result


def read_object_header(common_dir: Path, sha: str) -> Optional[tuple[str, int]]:
    """`(type, size)` of a git object by full 40-hex sha, or None when absent. Reads the loose
    header or pack entry header only (at most one inflate window; a delta's size comes from its
    stream header), never the payload. Runs under the one read wall: an overrun raises
    `PackReadDeadline`, never None. For callers that discard the payload."""
    sha = sha.lower()
    state = getattr(_BATCH, "state", None)
    if state is not None and sha in state[1]:
        kind, payload = state[1][sha]
        return kind.decode("ascii"), len(payload)
    cached = _object_cache_get((str(common_dir), sha))
    if cached is not _CACHE_MISS:
        return None if cached is None else (cached[0], len(cached[1]))
    return _under_read_wall("object-header", common_dir, sha, lambda: _header_uncached(common_dir, sha))


def _alternate_common_dirs(common_dir: Path) -> list[Path]:
    """Common dirs of every object dir reachable through `objects/info/alternates`,
    transitively. Entries may use mixed separators or be relative to the objects dir;
    a visited set breaks cycles. An alternate whose dir is not named `objects` is skipped
    (the readers address `<common>/objects`)."""
    start = os.path.normcase(os.path.abspath(common_dir / "objects"))
    seen = {start}
    out: list[Path] = []
    queue = [Path(common_dir / "objects")]
    while queue:
        objects_dir = queue.pop(0)
        try:
            raw = call_io_scope.read_bytes(objects_dir / "info" / "alternates")
        except OSError:
            continue
        if not raw:
            continue
        for line in raw.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if os.sep == "\\":
                line = line.replace("/", "\\")
            norm = os.path.normpath(os.path.join(str(objects_dir), line))
            marker = os.path.normcase(norm)
            if marker in seen:
                continue
            seen.add(marker)
            alt = Path(norm)
            queue.append(alt)
            if alt.name == "objects":
                out.append(alt.parent)
    return out


def _read_ref_raw(ref_path: Path) -> Optional[str]:
    try:
        content = ref_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return content or None


def read_packed_ref(gitdir: Path, ref: str) -> Optional[str]:
    """`<sha>` for `ref` out of `<gitdir>/packed-refs`, or `None`.

    `packed-refs` is a flat text file, one ref per line, `<sha> SP <refname>`.
    Two line kinds are skipped: a leading `#` (the `# pack-refs with: ...`
    header) and a leading `^` (a tag's peeled-object line, which annotates the
    PRECEDING line rather than naming a ref of its own -- taking its sha would
    return the tagged commit under the tag's own name).

    This is the whole of the "pack-then-loose ref resolution" that
    `_resolve_cas_ref_target` previously declined to reproduce as too risky.
    It is a two-field split on a file git documents; the risk it was weighed
    against -- silently CAS-ing against the wrong file -- is not present,
    because the caller uses this only as the comparand when NO loose file
    exists, which is precisely when git itself reads the packed value.

    Deliberately NOT a general packed-refs parser: no `--sort`, no peel
    resolution, no `worktree/` per-worktree ref namespace. One exact-name
    lookup, which is all `cas_ref` needs.
    """
    try:
        text = (gitdir / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if not line or line[0] in "#^":
            continue
        sha, _, name = line.partition(" ")
        if name.strip() == ref:
            return sha.strip() or None
    return None


def read_ref_loose_or_packed(common_dir: Path, ref_rel: str) -> Optional[str]:
    return _read_ref_raw(common_dir / ref_rel) or read_packed_ref(common_dir, ref_rel)


def _ref_exists_loose_or_packed(common_dir: Path, ref_rel: str) -> bool:
    return (common_dir / ref_rel).is_file() or read_packed_ref(common_dir, ref_rel) is not None


def _log_all_ref_updates(gitdir: Path) -> bool:
    try:
        raw = call_io_scope.read_bytes(gitdir / "config")
    except OSError:
        return True
    if raw is None:
        return True
    text = raw.decode("utf-8", errors="replace")
    in_core = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_core = stripped.lower().startswith("[core]")
            continue
        if in_core and "=" in stripped:
            key, _, value = stripped.partition("=")
            if key.strip().lower() == "logallrefupdates":
                return value.strip().lower() not in ("false", "0", "no")
    return True


#: A reflog line is a recoverable audit trail; the append never holds a commit past this.
REFLOG_APPEND_DEADLINE_SECS = 1.0


_DATED_IDENT_RE = re.compile(r"> \d+ [+-]\d{4}$")


def _reflog_identity(committer: str) -> str:
    """`Name <email> <epoch> <+hhmm>`, the only identity shape git's reflog parser accepts.
    Callers pass `Name <email>`; a line without the date is skipped by `git reflog`, so every
    engine-made ref move vanishes from the reflog recovery reads."""
    ident = committer.strip()
    if _DATED_IDENT_RE.search(ident):
        return ident
    now = time.time()
    offset = time.localtime(now).tm_gmtoff // 60
    sign = "+" if offset >= 0 else "-"
    return f"{ident} {int(now)} {sign}{abs(offset) // 60:02d}{abs(offset) % 60:02d}"


def _one_line(message: str) -> str:
    """A reflog message is one line: an embedded newline would start a malformed entry."""
    return " ".join(line.strip() for line in message.splitlines() if line.strip())


def append_reflog(gitdir: Path, ref: str, old: Optional[str], new: str, committer: str, message: str) -> bool:
    """Append one reflog line; False when the write outlived `REFLOG_APPEND_DEADLINE_SECS`
    (the caller moves on; the line may still land later, out of order with later appends).
    The in-repo callers (`write_ref`-style paths) do not read the result: a late line is accepted loss."""
    if not _log_all_ref_updates(gitdir):
        return True
    log_path = gitdir / "logs" / ref
    old_hex = old if old else "0" * 40
    line = f"{old_hex} {new} {_reflog_identity(committer)}\t{_one_line(message)}\n".encode("utf-8")

    failure: list = []

    def _write() -> None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "ab") as fh:
                fh.write(line)
        except OSError as exc:
            failure.append(exc)

    worker = threading.Thread(target=_write, name="append-reflog", daemon=True)
    worker.start()
    worker.join(REFLOG_APPEND_DEADLINE_SECS)
    if worker.is_alive():
        return False
    if failure:
        raise failure[0]
    return True


def _head_symref_target(head_gitdir: Path) -> Optional[str]:
    try:
        raw = (head_gitdir / "HEAD").read_bytes().decode("utf-8", "surrogateescape").strip()
    except OSError:
        return None
    if not raw.startswith("ref:"):
        return None
    return raw[4:].strip() or None


def cas_head_symref(
    head_gitdir: Path,
    expected_target: str,
    new_target: str,
    *,
    reflog_committer: Optional[str] = None,
    reflog_message: Optional[str] = None,
    sha: Optional[str] = None,
) -> bool:
    """`_cas_head_symref` (contract there), then drops the per-call HEAD memo
    whether or not the swap won."""
    try:
        return _cas_head_symref(
            head_gitdir, expected_target, new_target,
            reflog_committer=reflog_committer, reflog_message=reflog_message, sha=sha,
        )
    finally:
        call_io_scope.invalidate(call_io_scope.HEAD_NAMESPACE)


def _cas_head_symref(
    head_gitdir: Path,
    expected_target: str,
    new_target: str,
    *,
    reflog_committer: Optional[str] = None,
    reflog_message: Optional[str] = None,
    sha: Optional[str] = None,
) -> bool:
    """Repoint `<head_gitdir>/HEAD` from `ref: expected_target` to `ref: new_target`.

    Same O_EXCL lock-file + replace idiom as `cas_ref`; any lost race (lock held,
    HEAD no longer naming `expected_target`) returns False with HEAD untouched.
    `head_gitdir` is the per-worktree gitdir. A HEAD reflog line (old == new ==
    `sha`) is appended only when `sha` and both reflog fields are given.
    """
    head_path = head_gitdir / "HEAD"
    lock_path = head_gitdir / "HEAD.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        return False
    try:
        os.close(fd)
        if _head_symref_target(head_gitdir) != expected_target:
            return False
        lock_path.write_bytes(f"ref: {new_target}\n".encode("utf-8"))
        if not _replace_with_retry(
            lock_path,
            head_path,
            still_valid=lambda: _head_symref_target(head_gitdir) == expected_target,
        ):
            return False
        if sha and reflog_committer is not None and reflog_message is not None:
            append_reflog(head_gitdir, "HEAD", sha, sha, reflog_committer, reflog_message)
        return True
    finally:
        if lock_path.exists():
            try:
                lock_path.unlink()
            except OSError:
                pass


def cas_ref(
    gitdir: Path,
    ref: str,
    expected: Optional[str],
    new: str,
    *,
    reflog_committer: Optional[str] = None,
    reflog_message: Optional[str] = None,
    head_gitdir: Optional[Path] = None,
    report_lock: bool = False,
) -> bool:
    """`_cas_ref` (contract there), then drops the per-call HEAD memo whether or
    not the CAS won."""
    try:
        return _cas_ref(
            gitdir, ref, expected, new,
            reflog_committer=reflog_committer, reflog_message=reflog_message,
            head_gitdir=head_gitdir, report_lock=report_lock,
        )
    finally:
        call_io_scope.invalidate(call_io_scope.HEAD_NAMESPACE)


def _cas_ref(
    gitdir: Path,
    ref: str,
    expected: Optional[str],
    new: str,
    *,
    reflog_committer: Optional[str] = None,
    reflog_message: Optional[str] = None,
    head_gitdir: Optional[Path] = None,
    report_lock: bool = False,
) -> bool:
    """Compare-and-swap `ref` from `expected` to `new` under `<ref>.lock`.

    False on a compare mismatch, a lost replace, or an abandoned dispatch. A held lock first
    tries `ref_lock.recover_stale_ref_lock` and one retake; still held, it raises `RefLockHeld`
    when `report_lock` is True (fresh and stale alike) and returns False otherwise, so callers
    that never opted in keep the bool contract.
    """
    from coordinator_core import dispatch_abandon
    from coordinator_core.git import ref_lock

    if dispatch_abandon.is_abandoned():
        return False
    ref_path = gitdir / ref
    lock_path = gitdir / (ref + ".lock")
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    recovered = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except (FileExistsError, PermissionError):
            # Trap: Windows spells a held lock (or one being unlinked as we open) as
            # PermissionError, not FileExistsError.
            if not recovered:
                recovered = True
                if ref_lock.recover_stale_ref_lock(gitdir, ref) is not None:
                    continue
            if report_lock:
                raise ref_lock.RefLockHeld.from_lock(gitdir, ref) from None
            return False
    holder = ref_lock.register_holder(gitdir, ref)
    try:
        os.close(fd)
        current = _read_ref_raw(ref_path)
        if current is None:
            current = read_packed_ref(gitdir, ref)
        if current != expected:
            return False
        lock_path.write_bytes(new.encode("ascii") + b"\n")
        if reflog_committer is not None and reflog_message is not None:
            append_reflog(gitdir, ref, expected, new, reflog_committer, reflog_message)
            if head_gitdir is not None and ref != "HEAD":
                if _head_symref_target(head_gitdir) == ref:
                    append_reflog(
                        head_gitdir, "HEAD", expected, new, reflog_committer, reflog_message,
                    )
        def _expected_still_current() -> bool:
            now = _read_ref_raw(ref_path)
            if now is None:
                now = read_packed_ref(gitdir, ref)
            return now == expected

        def _still_valid() -> bool:
            return holder.valid() and _expected_still_current()

        # Trap: os.replace is by path; once abandon released the lock a peer may own the path.
        if not holder.valid():
            return False
        return _replace_with_retry(lock_path, ref_path, still_valid=_still_valid)
    finally:
        if holder.close() and lock_path.exists():
            try:
                lock_path.unlink()
            except OSError:
                pass
