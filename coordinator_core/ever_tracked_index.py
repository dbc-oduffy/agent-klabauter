"""coordinator_core.ever_tracked_index -- persisted set of every path ever tracked.

The index is one file under the git common dir (`coordinator/ever-tracked-paths.v1`),
keyed by the ref tips it was built from. A reader answers "was this path ever
tracked" with one tips read plus a bisect over the sorted path block.

Layout: header lines `v1`, `complete <0|1>`, `count <n>`, one `tip <sha>` per tip,
a blank line, the sorted unique paths (one per line, utf-8 bytes order), then a
trailer line `end <n>`. A file whose trailer is missing or disagrees with the
header count reads as absent.

Contract: `load` and `current_tips` never walk history. `refresh` spawns at most
three git processes (tips, descent check, delta log) and never walks the full
history; a non-descendant tip change yields an incomplete index. `rebuild` is the
only full walk and belongs off the hot path (op `dag.rebuild_ever_tracked_index`,
or `python -m coordinator_core.ever_tracked_index rebuild`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from typing import Iterable, List, Optional, Tuple

from coordinator_core.git.run import run_git, run_git_stream

INDEX_NAME = "ever-tracked-paths.v1"
LOCK_NAME = "ever-tracked-paths.lock"
_STORE_DIR = "coordinator"
_HEX_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_ENC = {"encoding": "utf-8", "errors": "surrogateescape"}


def git_dirs(repo_root) -> Optional[Tuple[str, str]]:
    """Return `(git_dir, common_dir)` for a checkout, read from files without a spawn.

    `.git` directory: both are it. `.git` file: `git_dir` is its `gitdir:` target and
    `common_dir` follows that directory's `commondir` file when present. None when
    `repo_root` holds no readable `.git`.
    """
    root = os.fspath(repo_root)
    dotgit = os.path.join(root, ".git")
    if os.path.isdir(dotgit):
        return dotgit, dotgit
    if not os.path.isfile(dotgit):
        return None
    try:
        with open(dotgit, "r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    target = first[len("gitdir:"):].strip()
    git_dir = os.path.normpath(target if os.path.isabs(target) else os.path.join(root, target))
    common = git_dir
    try:
        with open(os.path.join(git_dir, "commondir"), "r", encoding="utf-8", errors="replace") as fh:
            rel = fh.read().strip()
        if rel:
            common = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(git_dir, rel))
    except OSError:
        pass
    return git_dir, common


def index_path(repo_root) -> Optional[str]:
    """Absolute path of the index file for `repo_root`, or None outside a checkout."""
    dirs = git_dirs(repo_root)
    return os.path.join(dirs[1], _STORE_DIR, INDEX_NAME) if dirs else None


def lock_path(repo_root) -> Optional[str]:
    """Absolute path of the single-flight rebuild lock for `repo_root`."""
    dirs = git_dirs(repo_root)
    return os.path.join(dirs[1], _STORE_DIR, LOCK_NAME) if dirs else None


class EverTrackedIndex:
    """Read view of one index version.

    `tips`: the ref tips the paths were derived from. `complete`: True only when the
    paths cover all history reachable from `tips`. `path in index` is an O(log n)
    bisect over the sorted block; a hit is a real once-tracked path even when the
    index is incomplete, a miss means "never existed" only when `complete`.
    """

    __slots__ = ("tips", "complete", "_data", "_bs", "_be")

    def __init__(self, tips: List[str], complete: bool, data: bytes = b"", bs: int = 0, be: int = 0) -> None:
        self.tips = list(tips)
        self.complete = bool(complete)
        self._data = data
        self._bs = bs
        self._be = be

    def __len__(self) -> int:
        return self._data.count(b"\n", self._bs, self._be)

    def __contains__(self, path) -> bool:
        if not isinstance(path, (str, bytes)) or not path:
            return False
        key = path if isinstance(path, bytes) else path.encode(**_ENC)
        data = self._data
        lo, hi = self._bs, self._be
        while lo < hi:
            mid = (lo + hi) // 2
            ls = data.rfind(b"\n", lo, mid)
            ls = lo if ls == -1 else ls + 1
            le = data.find(b"\n", ls, hi)
            line = data[ls:le]
            if line == key:
                return True
            if line < key:
                lo = le + 1
            else:
                hi = ls
        return False

    def iter_paths(self) -> Iterable[str]:
        """Yield every stored path in sorted order (parses the block; not a hot-path call)."""
        block = self._data[self._bs:self._be]
        for line in block.split(b"\n")[:-1] if block else []:
            yield line.decode(**_ENC)

    def _lines(self) -> List[bytes]:
        block = self._data[self._bs:self._be]
        return block.split(b"\n")[:-1] if block else []


def _serialize(tips: List[str], complete: bool, lines_sorted: List[bytes]) -> bytes:
    head = ["v1", "complete %d" % (1 if complete else 0), "count %d" % len(lines_sorted)]
    head.extend("tip " + t for t in tips)
    out = ("\n".join(head) + "\n\n").encode("ascii")
    if lines_sorted:
        out += b"\n".join(lines_sorted) + b"\n"
    return out + b"end %d\n" % len(lines_sorted)


def _parse(data: bytes) -> Optional[EverTrackedIndex]:
    sep = data.find(b"\n\n")
    if sep < 0 or not data.endswith(b"\n"):
        return None
    header = data[:sep].split(b"\n")
    if len(header) < 3 or header[0] != b"v1":
        return None
    if header[1] not in (b"complete 0", b"complete 1"):
        return None
    if not header[2].startswith(b"count "):
        return None
    try:
        count = int(header[2][6:])
    except ValueError:
        return None
    tips: List[str] = []
    for raw in header[3:]:
        if not raw.startswith(b"tip "):
            return None
        tips.append(raw[4:].decode("ascii", "replace"))
    bs = sep + 2
    ts = data.rfind(b"\n", 0, len(data) - 1) + 1
    if ts < bs or data[ts:] != b"end %d\n" % count:
        return None
    return EverTrackedIndex(tips, header[1] == b"complete 1", data, bs, ts)


def _write_atomic(path: str, payload: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with open(tmp, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def load(repo_root) -> Optional[EverTrackedIndex]:
    """Read the stored index; None when absent, unreadable, or torn. Spawns nothing."""
    path = index_path(repo_root)
    if path is None:
        return None
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return _parse(data)


def current_tips(repo_root) -> Optional[List[str]]:
    """Sorted unique ref tips: one `git for-each-ref` spawn plus a spawn-free detached-HEAD read.

    None when git cannot answer.
    """
    dirs = git_dirs(repo_root)
    if dirs is None:
        return None
    res = run_git(["for-each-ref", "--format=%(objectname)"], cwd=os.fspath(repo_root))
    if res.timed_out or res.returncode != 0:
        return None
    shas = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    try:
        with open(os.path.join(dirs[0], "HEAD"), "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read().strip()
        if _HEX_SHA.match(head):
            shas.add(head)
    except OSError:
        pass
    return sorted(shas)


def _split_paths(blob: bytes) -> Tuple[set, bool]:
    paths = set(p for p in blob.split(b"\0") if p)
    return paths, any(b"\n" in p for p in paths)


def refresh(repo_root) -> Optional[EverTrackedIndex]:
    """Return an index current for the present tips, extending the stored one by delta only.

    Equal tips: the stored index as is. Stored tips all reachable from the new tips:
    one `git log` over `<new> ^<old>` appends the new paths and rewrites atomically,
    keeping `complete`. Anything else (no stored index, rewritten history, a missing
    tip) returns an incomplete index and never walks. None when the tips cannot be read.
    """
    tips = current_tips(repo_root)
    if tips is None:
        return None
    stored = load(repo_root)
    if stored is None:
        return EverTrackedIndex(tips, False)
    if stored.tips == tips:
        return stored
    incomplete = EverTrackedIndex(tips, False, stored._data, stored._bs, stored._be)
    if not stored.tips:
        return incomplete
    root = os.fspath(repo_root)
    descent = "\n".join([*stored.tips, *("^" + t for t in tips)]) + "\n"
    chk = run_git(["rev-list", "--max-count=1", "--stdin"], cwd=root, input=descent.encode("ascii"))
    if chk.timed_out or chk.returncode != 0 or chk.stdout.strip():
        return incomplete
    delta = "\n".join([*tips, *("^" + t for t in stored.tips)]) + "\n"
    log = run_git(
        ["log", "--format=", "--name-only", "--no-renames", "-z", "--stdin"],
        cwd=root, input=delta.encode("ascii"), binary=True,
    )
    if log.timed_out or log.returncode != 0:
        return incomplete
    new_paths, has_newline = _split_paths(log.stdout_bytes)
    fresh = sorted(p for p in new_paths if p not in stored)
    lines = stored._lines()
    if fresh:
        lines.extend(fresh)
        lines.sort()
    complete = stored.complete and not has_newline
    payload = _serialize(tips, complete, lines)
    result = _parse(payload)
    path = index_path(repo_root)
    if path is not None and result is not None and not _changed_since(path, stored):
        try:
            _write_atomic(path, payload)
        except OSError:
            pass
    return result


def _changed_since(path: str, seen: EverTrackedIndex) -> bool:
    """True when the file on disk no longer holds what `seen` was read from."""
    try:
        with open(path, "rb") as fh:
            return fh.read() != seen._data
    except OSError:
        return True


def rebuild(repo_root) -> Optional[EverTrackedIndex]:
    """Full build: one whole-history `git log --all` with no time cut-off, then an atomic write.

    Tips are read before the walk, so a commit landing mid-walk is picked up by the
    next delta. `complete` is False for a shallow or promisor clone. Off the hot path
    only. None when the tips or the walk fail (nothing is written).
    """
    path = index_path(repo_root)
    tips = current_tips(repo_root)
    if path is None or tips is None:
        return None
    from coordinator_core.dag import _git_history_is_complete

    root = os.fspath(repo_root)
    complete = _git_history_is_complete(root)
    paths: set = set()
    tail = b""
    with run_git_stream(
        ["log", "--all", "--format=", "--name-only", "--no-renames", "-z"], cwd=root, timeout=None,
    ) as proc:
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            parts = (tail + chunk).split(b"\0")
            tail = parts.pop()
            paths.update(p for p in parts if p)
        proc.wait()
        rc = proc.returncode
    if tail:
        paths.add(tail)
    if rc != 0:
        return None
    if any(b"\n" in p for p in paths):
        complete = False
    payload = _serialize(tips, complete, sorted(paths))
    _write_atomic(path, payload)
    return _parse(payload)


def _release_lock(repo_root) -> None:
    lock = lock_path(repo_root)
    if lock is None:
        return
    try:
        with open(lock, "r", encoding="utf-8", errors="replace") as fh:
            holder = fh.read().strip()
        if holder.isdigit() and int(holder) != os.getpid():
            return
        os.unlink(lock)
    except OSError:
        pass


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m coordinator_core.ever_tracked_index")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rb = sub.add_parser("rebuild", help="full off-hot-path build of the ever-tracked path index")
    rb.add_argument("--repo", default=os.getcwd())
    args = ap.parse_args(argv)
    try:
        idx = rebuild(args.repo)
    finally:
        _release_lock(args.repo)
    if idx is None:
        print(json.dumps({"built": False, "index_path": index_path(args.repo)}))
        return 1
    print(json.dumps({"built": True, "complete": idx.complete, "count": len(idx),
                      "index_path": index_path(args.repo)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
