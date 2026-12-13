"""validation-blob-export: write named git blobs plus a provenance receipt to one tar artifact.

A validation-only handoff: the artifact holds `blobs/<hash>` per requested blob and the receipt
`validation-export-receipt.json` (schema `validation-export-receipt/v1`); it carries no row credit and
no landing, and nothing under `state/` is touched. Git spawns per run: exactly two, regardless of the
blob count (one `cat-file --batch`, one `ls-tree -r`). Every blob is re-hashed against its name before
anything is written. Runs as `python -m coordinator_core.testing.validation_blob_export`.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from coordinator_core.git.run import GitResult

RECEIPT_NAME = "validation-export-receipt.json"
RECEIPT_SCHEMA = "validation-export-receipt/v1"
ATTRIBUTION_MEMBER = "unresolved-hunk-attribution.json"
BLOB_DIR = "blobs"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_EXPORT_FAILED = 3

_HASH_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DIGEST_RE = re.compile(r"[0-9a-fA-F]{8,128}")
_BAD_COMMIT_RE = re.compile(r"[\x00-\x20\x7f]")
_GIT_REDIRECT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


class UsageError(Exception):
    """The invocation or an input file is malformed (exit 2)."""


class ExportError(Exception):
    """The commit or a blob cannot be exported; nothing was written (exit 3)."""


def _run_git(args: list[str], cwd: str, input: bytes | None = None) -> GitResult:
    """The only door to git: one spawn per call; tests count spawns here and at `subprocess.Popen`."""
    from coordinator_core.git.run import run_git

    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_ENV}
    return run_git(args, cwd=cwd, env=env, input=input, binary=True)


def _object_hash(data: bytes, algo: str) -> str:
    """The git object id of `data` as a blob under `algo` (sha1 or sha256)."""
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _parse_batch(out: bytes, names: Sequence[str]) -> list[tuple[str, str, bytes | None]]:
    """Parse `git cat-file --batch` output for `names` into (oid_or_name, type_or_state, content_or_None)."""
    pos = 0
    parsed: list[tuple[str, str, bytes | None]] = []
    for name in names:
        eol = out.find(b"\n", pos)
        if eol < 0:
            raise ExportError(f"git cat-file output ended before {name!r}")
        fields = out[pos:eol].decode("utf-8", "replace").split(" ")
        pos = eol + 1
        if len(fields) == 3 and fields[2].isdigit():
            size = int(fields[2])
            content = out[pos:pos + size]
            if len(content) != size:
                raise ExportError(f"git cat-file output truncated inside {name!r}")
            pos += size + 1
            parsed.append((fields[0], fields[1], content))
        else:
            parsed.append((name, fields[-1], None))
    return parsed


def _paths_by_blob(repo: str, commit40: str) -> dict[str, list[str]]:
    """blob hash -> its paths in `commit40`'s tree, in tree order; one `git ls-tree -r` spawn."""
    res = _run_git(["ls-tree", "-r", "-z", commit40], repo)
    if res.returncode != 0:
        raise ExportError(f"git ls-tree failed for {commit40}: {res.stderr.strip() or res.returncode}")
    paths: dict[str, list[str]] = {}
    for entry in res.stdout_bytes.split(b"\0"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        fields = meta.split(b" ")
        if len(fields) != 3 or fields[1] != b"blob":
            continue
        paths.setdefault(fields[2].decode("ascii"), []).append(raw_path.decode("utf-8", "backslashreplace"))
    return paths


def _reject_constant(name: str) -> object:
    """json `parse_constant` hook: NaN/Infinity are not standard JSON."""
    raise ValueError(f"non-standard JSON constant {name}")


def _read_attribution(attribution: str | os.PathLike[str]) -> tuple[bytes, object]:
    """(raw bytes, parsed JSON) of the attribution file; UsageError when unreadable or not JSON."""
    try:
        raw = Path(attribution).read_bytes()
    except OSError as exc:
        raise UsageError(f"--attribution cannot be read: {attribution}: {exc}") from exc
    try:
        return raw, json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise UsageError(f"--attribution is not valid JSON: {attribution}: {exc}") from exc


def receipt_bytes(receipt: dict) -> bytes:
    """The receipt's canonical serialization: sorted keys, 2-space indent, trailing newline, UTF-8."""
    return (json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def receipt_sha256(receipt: dict) -> str:
    """sha256 hex of `receipt_bytes(receipt)`, the digest of the tar's receipt member."""
    return hashlib.sha256(receipt_bytes(receipt)).hexdigest()


def _tar_add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, io.BytesIO(data))


def export_blobs(
    repo: str | os.PathLike[str],
    commit: str,
    blobs: Sequence[str],
    out: str | os.PathLike[str],
    attribution: str | os.PathLike[str] | None = None,
    diff_digest: str | None = None,
) -> dict:
    """Write `blobs` of `repo` (named by full hash, read as of `commit`) and the receipt to the tar `out`.

    `attribution` is a path to a JSON file preserved verbatim as a tar member and parsed into the receipt;
    `diff_digest` is recorded as given. Duplicate blobs are dropped, first appearance kept. Returns the
    receipt dict (`credit` and `landing` are "none"). Raises UsageError for a malformed input and
    ExportError for an unresolvable commit or an unknown, non-blob or hash-mismatched object; in every
    failure nothing is left at `out`. Two git spawns, whatever the blob count.
    """
    if not blobs:
        raise UsageError("at least one blob hash is required")
    if not commit or _BAD_COMMIT_RE.search(commit) or commit.startswith("-"):
        raise UsageError(f"--commit is not a usable revision: {commit!r}")
    wanted: list[str] = []
    for raw in blobs:
        h = str(raw).strip().lower()
        if not _HASH_RE.fullmatch(h):
            raise UsageError(f"--blob must be a full 40 or 64 hex object id: {raw!r}")
        if h not in wanted:
            wanted.append(h)
    if diff_digest is not None and not _DIGEST_RE.fullmatch(diff_digest):
        raise UsageError(f"--diff-digest must be 8-128 hex characters: {diff_digest!r}")
    attr_raw, attr_value = (None, None) if attribution is None else _read_attribution(attribution)

    repo_dir = os.fspath(repo)
    names = [f"{commit}^{{commit}}", *wanted]
    res = _run_git(["cat-file", "--batch"], repo_dir, input=("\n".join(names) + "\n").encode("utf-8"))
    if res.returncode != 0:
        raise ExportError(f"git cat-file failed in {repo_dir}: {res.stderr.strip() or res.returncode}")
    parsed = _parse_batch(res.stdout_bytes, names)

    commit40, ctype, _ = parsed[0]
    if ctype != "commit" or not re.fullmatch(r"[0-9a-f]{40,64}", commit40):
        raise ExportError(f"cannot resolve {commit!r} to a commit in {repo_dir}")
    problems: list[str] = []
    contents: dict[str, bytes] = {}
    for want, (oid, kind, data) in zip(wanted, parsed[1:]):
        if data is None:
            problems.append(f"{want}: {kind}")
        elif kind != "blob" or oid != want:
            problems.append(f"{want}: not a blob (type {kind})")
        elif _object_hash(data, "sha1" if len(want) == 40 else "sha256") != want:
            problems.append(f"{want}: content does not hash to its name")
        else:
            contents[want] = data
    if problems:
        raise ExportError("cannot export: " + "; ".join(problems))

    paths = _paths_by_blob(repo_dir, commit40)
    receipt: dict = {
        "schema": RECEIPT_SCHEMA,
        "source_commit": commit40,
        "blob_hashes": wanted,
        "blobs": [
            {"hash": h, "size": len(contents[h]), "paths_in_source_commit": paths.get(h, [])}
            for h in wanted
        ],
        "attribution_supplied": attr_raw is not None,
        "unresolved_hunk_attribution": [] if attr_raw is None else attr_value,
        "credit": "none",
        "landing": "none",
    }
    if attr_raw is not None:
        receipt["unresolved_hunk_attribution_sha256"] = hashlib.sha256(attr_raw).hexdigest()
    if diff_digest is not None:
        receipt["diff_stream_digest"] = diff_digest

    out_path = Path(out)
    tmp = out_path.with_name(f"{out_path.name}.tmp-{os.getpid()}")
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as tar:
            for h in wanted:
                _tar_add(tar, f"{BLOB_DIR}/{h}", contents[h])
            if attr_raw is not None:
                _tar_add(tar, ATTRIBUTION_MEMBER, attr_raw)
            _tar_add(tar, RECEIPT_NAME, receipt_bytes(receipt))
        os.replace(tmp, out_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return receipt


USAGE = (
    "usage: validation-blob-export [--repo <repo>] --commit <rev> --blob <hash> [--blob <hash>]... "
    "--out <file.tar> [--attribution <file.json>] [--diff-digest <hex>]"
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="validation-blob-export", usage=USAGE, add_help=False)
    p.add_argument("--repo", default=".")
    p.add_argument("--commit", required=True)
    p.add_argument("--blob", action="append", default=[])
    p.add_argument("--out", required=True)
    p.add_argument("--attribution")
    p.add_argument("--diff-digest", dest="diff_digest")
    return p


def main(argv: list[str]) -> int:
    """CLI entry: 0 on success, 2 on a usage error, 3 when the commit or a blob cannot be exported."""
    argv = list(argv)
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return EXIT_OK
    try:
        ns = _parser().parse_args(argv)
        receipt = export_blobs(
            ns.repo, ns.commit, ns.blob, ns.out, attribution=ns.attribution, diff_digest=ns.diff_digest,
        )
    except UsageError as exc:
        print(f"validation-blob-export: {exc}\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE
    except ExportError as exc:
        print(f"validation-blob-export: {exc}", file=sys.stderr)
        return EXIT_EXPORT_FAILED
    print(f"artifact: {os.path.abspath(ns.out)}")
    print(f"receipt_sha256: {receipt_sha256(receipt)}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
