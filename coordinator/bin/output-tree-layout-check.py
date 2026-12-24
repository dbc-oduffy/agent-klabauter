#!/usr/bin/env python3
"""Check a repo's output-tree layout: no flat entry in a month tree, no undeclared state tree.

Print each finding and exit 1. A flat entry a live or parked run names, and any other of its stem, is listed as held and not counted:
`output-tree-migrate.py` leaves it until that run ends. Exit 0 when there is none, or 2 when the layout cannot be verified (bad
repo layout file, or a root that is not a git worktree).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import ModuleType


def _otl() -> ModuleType:
    """The lib module, imported on first use: a bin entrypoint stays inert at import."""
    lib = str(Path(__file__).resolve().parent.parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import output_tree_layout
    return output_tree_layout


def __getattr__(name: str) -> ModuleType:
    if name == "otl":
        return _otl()
    raise AttributeError(name)


def _toplevel(start: str) -> str | None:
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    from cc_invoke import require_engine_on_path
    require_engine_on_path(__file__)
    from coordinator_core.git.repo_root import show_toplevel
    return show_toplevel(start)


def _overridden(otl: ModuleType, root: str) -> list[str]:
    """Folders the repo file names that a shared row already covers; call after the file has parsed."""
    try:
        data = json.loads((Path(root) / otl.REPO_LAYOUT_REL).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    shared = {otl.tree_of(row[0]) for row in otl.LAYOUT}
    return sorted({otl.tree_of(otl._norm(row["tree"])) for row in data["rows"]} & shared)


def _held(root: str, flat: list[str]) -> dict[str, str]:
    """`{flat entry: why it is held}`, by the rule the move itself uses; empty when that cannot be read."""
    if not flat:
        return {}
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "output_tree_migrate", Path(__file__).resolve().with_name("output-tree-migrate.py"))
    mig = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mig  # its dataclasses look their module up
    spec.loader.exec_module(mig)
    try:
        named, run_ids = mig.live_names(Path(root), sorted({rel.rpartition("/")[0] for rel in flat}))
    except mig.MigrateError as exc:
        print(f"# held entries cannot be told apart: {exc}", file=sys.stderr)
        return {}
    held = {rel: f"named by live run {run}" for rel in flat if (run := mig._run_for(rel, named, run_ids))}
    by_stem = {mig._stem(rel): rel for rel in held}
    for rel in flat:
        if rel not in held and (first := by_stem.get(mig._stem(rel))):
            held[rel] = f"kept with {first}, {held[first]}"
    return held


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", default=".", help="repo root to check (default: git toplevel of cwd)")
    args = ap.parse_args(argv)
    otl = _otl()
    root = _toplevel(args.repo_root)
    if root is None:
        print(f"# not a git worktree: {args.repo_root}", file=sys.stderr)
        return 2
    try:
        found = otl.layout_violations(Path(root))
        undeclared = set(otl.undeclared_trees(root))
        overridden = _overridden(otl, root)
        held = _held(root, [item for item in found if item not in undeclared])
    except (otl.LayoutCheckError, OSError) as exc:
        print(f"# {exc}", file=sys.stderr)
        return 2
    for tree in overridden:
        print(f"# note: {tree}: the shared row applies; the row in {otl.REPO_LAYOUT_REL} can go", file=sys.stderr)
    for item, why in held.items():
        print(f"held: {item} -- {why}")
    found = [item for item in found if item not in held]
    for item in found:
        if item in undeclared:
            print(f"{item}: undeclared tree -- its owner adds a row to {otl.REPO_LAYOUT_REL}")
        else:
            print(item)
    if found:
        print(f"# {len(found)} layout violation(s): {len(found) - len(undeclared)} flat entr(ies), "
              f"{len(undeclared)} undeclared tree(s) (OUTPUT-TREE-IS-SHARDED-NOT-FLAT)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
