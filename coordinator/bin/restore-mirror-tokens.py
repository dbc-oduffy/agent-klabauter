#!/usr/bin/env python3
"""Find and restore mirror-only name tokens in agent-klabauter source under coordinator/bin and coordinator_core.

Default is check mode: print each offender (a file holding more mirror tokens than origin/main's copy)
and `mirror-only tokens: N files`, exit 1 while any exist. `--apply` rewrites each accepted offender with
LF endings; a file whose restore would change what the mirror publishes is refused and left untouched.
`--write-baseline` regenerates coordinator_core/tests/_mirror_token_baseline.json from origin/main.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ENGINE_ROOT = REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ENGINE_ROOT))

from coordinator_core.percolate import mirror_restore  # noqa: E402

SCOPE = ("coordinator/bin", "coordinator_core")
BASELINE = REPO / "coordinator_core" / "tests" / "_mirror_token_baseline.json"
ORIGIN_REF = "origin/main"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(*args: str, stdin: "bytes | None" = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], input=stdin, capture_output=True, check=True,
        creationflags=_NO_WINDOW,
    ).stdout


def _origin_sha() -> str:
    return _git("rev-parse", ORIGIN_REF).decode().strip()


def _origin_texts(paths: "set[str] | None") -> "dict[str, str]":
    """origin/main text of every scoped .py (or just `paths`), via one `git cat-file --batch`."""
    tree = _git("ls-tree", "-r", "-z", ORIGIN_REF, "--", *SCOPE).decode("utf-8", "replace")
    wanted: "list[tuple[str, str]]" = []
    for record in tree.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        if path.endswith(".py") and (paths is None or path in paths):
            wanted.append((path, meta.split()[2]))
    if not wanted:
        return {}
    raw = _git("cat-file", "--batch", stdin="".join(f"{sha}\n" for _, sha in wanted).encode())
    out: "dict[str, str]" = {}
    pos = 0
    for path, _sha in wanted:
        eol = raw.index(b"\n", pos)
        header = raw[pos:eol].split()
        size = int(header[2])
        blob = raw[eol + 1: eol + 1 + size]
        pos = eol + 1 + size + 1
        out[path] = blob.decode("utf-8", "replace")
    return out


def _tracked_py(prefixes: "list[str]") -> "list[str]":
    listing = _git("ls-files", "-z", "--", *prefixes).decode("utf-8", "replace")
    return sorted(p for p in listing.split("\0") if p.endswith(".py") and p not in mirror_restore.MIRROR_NAME_EXEMPT)


def _write_baseline() -> int:
    sha = _origin_sha()
    counts = {}
    for path, text in _origin_texts(None).items():
        n = len(mirror_restore.mirror_only_tokens(text))
        if n:
            counts[path] = n
    BASELINE.write_text(
        json.dumps({"origin_ref": ORIGIN_REF, "origin_sha": sha, "files": dict(sorted(counts.items()))}, indent=1) + "\n",
        encoding="utf-8", newline="\n",
    )
    print(f"baseline written: {len(counts)} files at {sha}")
    return 0


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="rewrite accepted offenders with LF endings")
    parser.add_argument("--paths", nargs="+", default=list(SCOPE), help="repo-relative files or directories")
    parser.add_argument("--write-baseline", action="store_true", help="regenerate the origin/main baseline JSON")
    args = parser.parse_args(argv)
    if args.write_baseline:
        return _write_baseline()

    baseline = json.loads(BASELINE.read_text(encoding="utf-8")).get("files", {}) if BASELINE.exists() else {}
    prefixes = [p.replace("\\", "/").rstrip("/") for p in args.paths]
    offenders: "list[tuple[str, int, int, str]]" = []
    for rel in _tracked_py(prefixes):
        path = REPO / rel
        if not path.is_file():
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        held = len(mirror_restore.mirror_only_tokens(text))
        if held > baseline.get(rel, 0):
            offenders.append((rel, held, baseline.get(rel, 0), text))

    origin = _origin_texts({o[0] for o in offenders}) if args.apply and offenders else {}
    remaining = 0
    for rel, held, allowed, text in offenders:
        if not args.apply:
            print(f"{rel}: {held} tokens (origin/main {allowed}); recover: python coordinator/bin/restore-mirror-tokens.py --apply --paths {rel}")
            remaining += 1
            continue
        restored = mirror_restore.restore_text(text, rel, origin.get(rel))
        if restored is None:
            print(f"REFUSED {rel}: forward transform differs; restore by hand")
            remaining += 1
            continue
        (REPO / rel).write_bytes(restored.encode("utf-8"))
        if len(mirror_restore.mirror_only_tokens(restored)) > allowed:
            print(f"PARTIAL {rel}: restored, but origin/main-line tokens still exceed its baseline {allowed}; check by hand")
            remaining += 1
        else:
            print(f"restored {rel}")
    print(f"mirror-only tokens: {remaining} files")
    return 1 if remaining else 0


if __name__ == "__main__":
    raise SystemExit(main())
