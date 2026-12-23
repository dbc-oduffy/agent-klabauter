#!/usr/bin/env python3
"""Read-only fleet scan for flat dated output trees.

Walks each repo root (this repo plus every `machine-local dump` `repos.*` value) to depth 3,
skipping .git, node_modules, scratch and state/warp, and reports each directory whose direct
children hold more than --threshold files carrying a date token in the name. Standalone: no
import of the layout library; the only subprocess is `machine-local`.

Output is YAML rows {repo, tree, count, naming_mix, writer_hint}.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}|\d{8}T\d{6}")
DEFAULT_THRESHOLD = 50
MAX_DEPTH = 3
SKIP_NAMES = frozenset({".git", "node_modules", "scratch"})
SKIP_RELPATHS = frozenset({"state/warp"})
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _skipped(rel: str, name: str) -> bool:
    return name in SKIP_NAMES or rel in SKIP_RELPATHS


def _writer_hint(names: list[str]) -> str:
    """Leading stem shared by the most dated names, e.g. `ask-`; `unknown` if none stands out."""
    counts: dict[str, int] = {}
    for n in names:
        m = DATE_TOKEN.search(n)
        prefix = n[: m.start()] if m else ""
        counts[prefix] = counts.get(prefix, 0) + 1
    if not counts:
        return "unknown"
    prefix, _ = max(counts.items(), key=lambda kv: kv[1])
    return f"prefix:{prefix}" if prefix else "date-first"


def scan_repo(root: Path, threshold: int = DEFAULT_THRESHOLD) -> list[dict]:
    """Return one row per directory under `root` (depth <= 3) with more than `threshold` dated files."""
    rows: list[dict] = []
    root = Path(root)
    if not root.is_dir():
        return rows
    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root).as_posix()
        rel = "" if rel == "." else rel
        depth = 0 if not rel else rel.count("/") + 1
        dirnames[:] = sorted(
            d for d in dirnames
            if depth < MAX_DEPTH and not _skipped(f"{rel}/{d}" if rel else d, d)
        )
        dated = [f for f in filenames if DATE_TOKEN.search(f)]
        if len(dated) > threshold:
            undated = len(filenames) - len(dated)
            rows.append({
                "repo": root.name,
                "tree": rel or ".",
                "count": len(dated),
                "naming_mix": {"dated": len(dated), "undated": undated, "mixed": undated > 0},
                "writer_hint": _writer_hint(dated),
            })
    return rows


def _machine_local(*args: str) -> str:
    # Run the Python impl directly: a bare ["machine-local"] argv never resolves the Windows
    # .CMD shim, and the scan silently shrank to this repo alone.
    home = os.environ.get("COORDINATOR_SETTINGS_HOME") or str(
        Path(os.environ.get("CLAUDE_HOME") or Path.home()) / ".coordinator-claude-settings")
    impl = Path(home) / "bin" / "_machine_local.py"
    if not impl.is_file():
        raise SystemExit(f"output-tree-scan: machine-local impl not found at {impl}; "
                         "pass --root per repo instead")
    try:
        res = subprocess.run([sys.executable, str(impl), *args], capture_output=True, text=True,
                             timeout=30, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return ""
    # Exit status is ignored: `dump` exits non-zero on one unresolvable key but still prints the rest.
    return res.stdout.strip("\r\n")


def fleet_roots() -> list[Path]:
    """This repo's root plus every `machine-local dump` `repos.*` value that exists on disk."""
    roots = [Path(__file__).resolve().parents[2]]
    try:
        values = json.loads(_machine_local("dump"))
    except ValueError:
        values = None
    if not isinstance(values, dict) or not values:
        raise SystemExit("output-tree-scan: `machine-local dump` returned no JSON object; "
                         "pass --root per repo instead")
    for key in sorted(k for k in values if k.startswith("repos.")):
        val = values[key]
        p = Path(val) if isinstance(val, str) and val else None
        # A repos.* key can name a container (repos.fleet_root is a drive root); only a git
        # checkout is a repo, else its children are double-counted under an empty repo name.
        if p and (p / ".git").exists() and p.resolve() not in {r.resolve() for r in roots}:
            roots.append(p)
    return roots


def render_yaml(rows: list[dict]) -> str:
    if not rows:
        return "[]\n"
    out: list[str] = []
    for r in rows:
        mix = r["naming_mix"]
        out += [
            f"- repo: '{r['repo']}'",
            f"  tree: '{r['tree']}'",
            f"  count: {r['count']}",
            f"  naming_mix: {{dated: {mix['dated']}, undated: {mix['undated']}, mixed: {str(mix['mixed']).lower()}}}",
            f"  writer_hint: '{r['writer_hint']}'",
        ]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    ap.add_argument("--root", action="append", type=Path,
                    help="repo root to scan (repeatable); default: this repo plus machine-local repos.*")
    ap.add_argument("--out", type=Path, help="write YAML here instead of stdout")
    args = ap.parse_args(argv)
    rows: list[dict] = []
    for root in args.root or fleet_roots():
        rows += scan_repo(root, args.threshold)
    text = render_yaml(rows)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
