"""Untrack tracked `state/warp` paths no named git reader needs; restore them on a peer box after the pull.

Default lists the count. `--apply` removes index entries only (`git rm --cached`, batched, never unlinks).
`--restore-from <sha>` writes back, from `<sha>^`, every path `<sha>` removed that is absent on disk;
it never overwrites an existing file and never stages.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional, Sequence

from coordinator_core.ops.state_commit_policy import is_cross_box_record
from coordinator_core.session.record_homes import home_rel
from coordinator_core.win_portability import no_console_creationflags

DEFAULT_BATCH_SIZE = 5000


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, check=check, **no_console_creationflags()
    )


def untrack_candidates(repo: Path) -> list[str]:
    """Tracked `state/warp` paths (posix, repo-relative) that are not cross-box allowlisted records."""
    out = _git(repo, "ls-files", "-z", "--", home_rel("warp")).stdout
    paths = [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]
    return [p for p in paths if not is_cross_box_record(p)]


def apply_untrack(repo: Path, paths: Sequence[str], batch_size: int = DEFAULT_BATCH_SIZE) -> int:
    """`git rm --cached` `paths` in batches via a NUL pathspec file; files on disk are untouched. Returns batches run."""
    batches = 0
    for start in range(0, len(paths), batch_size):
        chunk = paths[start : start + batch_size]
        fd, name = tempfile.mkstemp(prefix="warp-untrack-", suffix=".pathspec")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(b"\0".join(p.encode("utf-8", "surrogateescape") for p in chunk) + b"\0")
            _git(repo, "rm", "--cached", "-q", "--ignore-unmatch", f"--pathspec-from-file={name}", "--pathspec-file-nul")
        finally:
            os.unlink(name)
        batches += 1
    return batches


def _removed_blobs(repo: Path, sha: str) -> list[tuple[str, str, str]]:
    """(path, old blob sha, old mode) for every `state/warp` path `sha` deleted relative to `sha^`."""
    raw = _git(
        repo, "diff", "--raw", "-z", "--no-renames", "--diff-filter=D", f"{sha}^", sha, "--", home_rel("warp")
    ).stdout
    fields = raw.split(b"\0")
    out: list[tuple[str, str, str]] = []
    i = 0
    while i + 1 < len(fields) and fields[i].startswith(b":"):
        meta = fields[i][1:].decode("ascii").split()
        out.append((fields[i + 1].decode("utf-8", "surrogateescape"), meta[2], meta[0]))
        i += 2
    return out


def _blob_stream(repo: Path, shas: Sequence[str]) -> Iterator[bytes]:
    """Yield each blob's bytes, in order, from one `git cat-file --batch` process."""
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=str(repo),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        **no_console_creationflags(),
    )
    assert proc.stdin is not None and proc.stdout is not None

    def feed() -> None:
        try:
            for sha in shas:
                proc.stdin.write(sha.encode("ascii") + b"\n")
            proc.stdin.close()
        except OSError:
            pass

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        for sha in shas:
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError(f"git cat-file could not read blob {sha}: {b' '.join(header)!r}")
            size = int(header[2])
            body = proc.stdout.read(size)
            proc.stdout.read(1)
            yield body
    finally:
        writer.join(timeout=5)
        proc.stdout.close()
        proc.wait()


def _inside(repo: Path, rel: str) -> bool:
    pure = PurePosixPath(rel)
    if pure.is_absolute() or ".." in pure.parts:
        return False
    root = PurePosixPath(home_rel("warp")).parts
    return pure.parts[: len(root)] == root


def restore_from(repo: Path, sha: str) -> dict[str, int]:
    """Write back every `state/warp` path `sha` removed that is absent on disk; never overwrite, never stage."""
    todo: list[tuple[str, str]] = []
    counts = {"removed": 0, "restored": 0, "present": 0, "skipped": 0}
    for rel, blob, mode in _removed_blobs(repo, sha):
        counts["removed"] += 1
        target = repo / rel
        if os.path.lexists(target):
            counts["present"] += 1
        elif not _inside(repo, rel) or not mode.startswith("100"):
            counts["skipped"] += 1
        else:
            todo.append((rel, blob))
    if todo:
        for (rel, _), body in zip(todo, _blob_stream(repo, [b for _, b in todo])):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(target, "xb") as fh:
                    fh.write(body)
            except FileExistsError:
                counts["present"] += 1
                continue
            counts["restored"] += 1
    return counts


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True, help="repository root")
    ap.add_argument("--apply", action="store_true", help="git rm --cached every candidate path")
    ap.add_argument("--restore-from", metavar="SHA", help="restore files SHA removed that are absent on disk")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    if args.restore_from:
        c = restore_from(repo, args.restore_from)
        print(" ".join(f"{k}={v}" for k, v in c.items()))
        return 0
    paths = untrack_candidates(repo)
    print(f"untrack_candidates={len(paths)}")
    if args.apply:
        batches = apply_untrack(repo, paths, max(1, args.batch_size))
        print(f"untracked={len(paths)} batches={batches}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
