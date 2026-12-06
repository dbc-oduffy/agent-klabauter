"""Run-scoped ``withheld.patch``: the source and test hunks a halted run left unlanded, saved under its record dir.

``write_withheld_patch`` saves the worktree's state of the withheld paths against HEAD as one git patch;
``apply_withheld_patch`` restores it on the refire, worktree only. The patch gates nothing: no guard, landing
or peer commit reads it. Each path is carried whole-file, so a peer's hunk in a withheld file rides along.
"""

from __future__ import annotations

import base64
import hashlib
import os
import zlib
from pathlib import Path, PurePosixPath
from typing import Optional

from coordinator_core.git.run import run_git

WITHHELD_PATCH_FILE = "withheld.patch"

APPLIED = "applied"
ALREADY_APPLIED = "already_applied"
CONFLICT = "conflict"
ABSENT = "absent"

_BINARY_LINE_BYTES = 52


class WithheldPatchError(RuntimeError):
    """``git`` could not produce the patch, so the withheld hunks are not saved."""


def _clean(paths: list[str]) -> list[str]:
    """Repo-relative POSIX paths, de-duplicated in order; an absolute or ``..`` path is a ``ValueError``."""
    seen: dict[str, None] = {}
    for raw in paths:
        rel = PurePosixPath(str(raw).replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts or str(rel) in ("", "."):
            raise ValueError(f"withheld path must be repo-relative and inside the repo: {raw!r}")
        seen.setdefault(rel.as_posix(), None)
    return list(seen)


def _quote(name: str) -> str:
    """``name`` as git writes it in a diff header (C-quoted when it holds a special or non-ASCII byte)."""
    raw = name.encode("utf-8")
    if all(0x20 <= b < 0x7F and b not in (0x22, 0x5C) for b in raw):
        return name
    escapes = {0x22: '\\"', 0x5C: "\\\\", 0x09: "\\t", 0x0A: "\\n", 0x0D: "\\r"}
    body = "".join(escapes[b] if b in escapes else chr(b) if 0x20 <= b < 0x7F else f"\\{b:03o}" for b in raw)
    return f'"{body}"'


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def _binary_literal(data: bytes) -> bytes:
    """A git ``literal`` binary-patch body for ``data`` (git's base85 alphabet is Python's)."""
    packed = zlib.compress(data)
    lines = [f"GIT binary patch\nliteral {len(data)}\n".encode()]
    for i in range(0, len(packed), _BINARY_LINE_BYTES):
        chunk = packed[i : i + _BINARY_LINE_BYTES]
        n = len(chunk)
        lead = chr(ord("A") + n - 1) if n <= 26 else chr(ord("a") + n - 27)
        lines.append(lead.encode() + base64.b85encode(chunk) + b"\n")
    lines.append(b"\nliteral 0\nHcmV?d00001\n\n")
    return b"".join(lines)


def _new_file_hunk(rel: str, data: bytes, executable: bool) -> bytes:
    """A git new-file patch for the untracked ``rel`` holding ``data``, built without a git spawn."""
    a, b = _quote("a/" + rel), _quote("b/" + rel)
    head = f"diff --git {a} {b}\nnew file mode {'100755' if executable else '100644'}\n"
    if not data:
        return head.encode()
    if _is_binary(data):
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        return (head + f"index {'0' * 40}..{blob}\n").encode() + _binary_literal(data)
    lines = data.split(b"\n")
    tail = lines.pop()
    body = [b"+" + ln + b"\n" for ln in lines]
    if tail:
        body.append(b"+" + tail + b"\n\\ No newline at end of file\n")
    return (head + f"--- /dev/null\n+++ {b}\n@@ -0,0 +1,{len(body)} @@\n").encode() + b"".join(body)


def write_withheld_patch(worktree_root: Path, record_dir_rel: str, paths: list[str]) -> Optional[str]:
    """Save the worktree's state of ``paths`` against HEAD as ``<record_dir_rel>/withheld.patch``.

    One ``git diff --binary HEAD`` spawn covers every tracked path (deletions included); an untracked
    path is appended as a new-file hunk built from its bytes. A path that is neither dirty nor untracked
    adds nothing. When such an unchanged-or-untracked candidate exists, one ``git ls-files`` spawn tells
    the two apart, because an unchanged tracked file must not become a new-file hunk.
    Returns the patch's repo-relative POSIX path, or ``None`` when nothing is withheld. Raises
    ``WithheldPatchError`` when git fails, and ``ValueError`` for a path outside the repo.
    """
    root = Path(worktree_root)
    wanted = _clean(list(paths))
    if not wanted:
        return None
    diff = run_git(
        ["-C", str(root), "-c", "core.quotepath=true", "diff", "--binary", "--no-renames", "--no-color",
         "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--", *wanted],
        binary=True,
    )
    if not diff.ok:
        raise WithheldPatchError(f"git diff failed: {diff.stderr.strip() or diff.returncode}")
    patch = diff.stdout_bytes
    headers = {ln for ln in patch.split(b"\n") if ln.startswith(b"diff --git ")}
    leftovers = [
        p for p in wanted
        if f"diff --git {_quote('a/' + p)} {_quote('b/' + p)}".encode() not in headers and (root / p).is_file()
    ]
    if leftovers:
        listed = run_git(
            ["-C", str(root), "ls-files", "-z", "--others", "--exclude-standard", "--", *leftovers], binary=True
        )
        if not listed.ok:
            raise WithheldPatchError(f"git ls-files failed: {listed.stderr.strip() or listed.returncode}")
        untracked = {n.decode("utf-8", "replace") for n in listed.stdout_bytes.split(b"\0") if n}
        for p in leftovers:
            if p in untracked:
                full = root / p
                patch += _new_file_hunk(p, full.read_bytes(), os.access(full, os.X_OK) and os.name != "nt")
    if not patch:
        return None
    rel = (PurePosixPath(record_dir_rel.replace("\\", "/")) / WITHHELD_PATCH_FILE).as_posix()
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(patch)
    return rel


def _result(status: str, rel: str, reason: str = "") -> dict:
    out = {"status": status, "patch": rel}
    if reason:
        out["reason"] = reason
    return out


def apply_withheld_patch(worktree_root: Path, record_dir_rel: str) -> dict:
    """Restore ``<record_dir_rel>/withheld.patch`` into the worktree; never the index, never ``--3way``.

    Returns ``{"status": applied | already_applied | conflict | absent, "patch": <rel>, "reason"?}``.
    ``already_applied`` is a passing ``git apply --reverse --check``; ``conflict`` is a failing
    ``git apply --check`` and leaves the tree unchanged.
    """
    root = Path(worktree_root)
    rel = (PurePosixPath(record_dir_rel.replace("\\", "/")) / WITHHELD_PATCH_FILE).as_posix()
    try:
        data = (root / rel).read_bytes()
    except OSError:
        return _result(ABSENT, rel)
    if not data.strip():
        return _result(ABSENT, rel)
    base = ["-C", str(root), "apply", "--whitespace=nowarn"]
    if run_git([*base, "--reverse", "--check", "-"], input=data).ok:
        return _result(ALREADY_APPLIED, rel)
    check = run_git([*base, "--check", "-"], input=data)
    if not check.ok:
        return _result(CONFLICT, rel, check.stderr.strip() or "git apply --check failed")
    applied = run_git([*base, "-"], input=data)
    if not applied.ok:
        return _result(CONFLICT, rel, applied.stderr.strip() or "git apply failed")
    return _result(APPLIED, rel)
