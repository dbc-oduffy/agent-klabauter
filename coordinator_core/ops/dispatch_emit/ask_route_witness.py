"""Classify an engine-ask run's in-run sizing into an intent class and check its route.

`python -m coordinator_core.ops.dispatch_emit.ask_route_witness --write <path> --entry <class>=<run_id> ...`
records the witness; `--check <path>` exits 0 only when each of the five classes holds one entry that was
submitted as a bare ask and took the route its class expects.

Negative-spec: pure reads under the repo root, one JSON write for `--write`; no shell-out.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Mapping, Optional, Sequence

import yaml
from coordinator_core.session import record_homes

CLASSES = ("build", "research", "mixed", "XS", "question")
BUILD_ROUTES = ("dispatch", "spec-dispatch", "plan")
XS_ROUTES = ("dispatch", "spec-dispatch")
EXPRESS_ROUTE = "express"
SCOUTS = "scouts"
_ASK_FILES = ("relayed-ask.md", "pm-intent.md")
_HEX_TOKEN = re.compile(r"(?:^|-)([0-9a-f]{6})(?=-|$)")


def _load_yaml(path: Path) -> Mapping:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, Mapping) else {}


def _ask_path(run_dir: Path, repo_root: Path) -> Optional[str]:
    for name in _ASK_FILES:
        if (run_dir / name).is_file():
            return (run_dir / name).relative_to(repo_root).as_posix()
    return None


def _sized_in_run(sizing_rel: str, run_id: str) -> bool:
    stem = sizing_rel.rsplit("/", 1)[-1]
    if stem.endswith(".yaml"):
        stem = stem[: -len(".yaml")]
    toks = _HEX_TOKEN.findall(run_id)
    return bool(toks) and stem.endswith("-" + toks[-1])


def _split_siblings(repo_root: Path, sizing_rel: str) -> dict:
    """Return `{research, build}` rel paths of the sibling sizings `ask_gate` minted beside `sizing_rel`."""
    base = repo_root / sizing_rel
    stem = base.name[: -len(".yaml")] if base.name.endswith(".yaml") else base.name
    out: dict = {}
    for kind in ("research", "build"):
        found = sorted(base.parent.glob(f"{stem}-*-{kind}.yaml"))
        if found:
            out[kind] = found[0].relative_to(repo_root).as_posix()
    return out


def classify(repo_root, run_id: str) -> dict:
    """Return `{run_id, sizing_rel, route, tshirt, research_class, split, submitted_as, lane, writes}`.

    A run whose run.json carries no `sizing_rel` took the express lane: route `express`, no tshirt.
    `submitted_as` is `ask` when the run dir holds relayed-ask.md or pm-intent.md and the sizing stem
    ends in the run id's trailing stamp token (sized in-run), else `sizing`."""
    root = Path(repo_root)
    run_dir = root / record_homes.home_rel("warp") / run_id
    try:
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        run = {}
    sizing_rel = run.get("sizing_rel") if isinstance(run, Mapping) else None
    sizing_rel = sizing_rel if isinstance(sizing_rel, str) and sizing_rel.strip() else None
    has_ask = _ask_path(run_dir, root) is not None
    result = {
        "run_id": run_id,
        "sizing_rel": sizing_rel,
        "route": EXPRESS_ROUTE,
        "tshirt": None,
        "research_class": None,
        "split": {},
        "submitted_as": "ask" if has_ask else "sizing",
        "lane": "express",
        "writes": [],
    }
    if sizing_rel is None:
        return result
    sizing = _load_yaml(root / sizing_rel)
    research = sizing.get("research")
    estimate = sizing.get("estimate")
    result["lane"] = "sized"
    result["route"] = sizing.get("route")
    result["tshirt"] = estimate.get("tshirt") if isinstance(estimate, Mapping) else None
    if isinstance(research, Mapping):
        result["research_class"] = research.get("value_class") or research.get("class")
    writes = sizing.get("writes")
    result["writes"] = [w for w in writes if isinstance(w, str) and w.strip()] if isinstance(writes, list) else []
    result["split"] = _split_siblings(root, sizing_rel)
    if not (has_ask and _sized_in_run(sizing_rel, run_id)):
        result["submitted_as"] = "sizing"
    return result


def check_entry(entry: Mapping) -> Optional[str]:
    """Return None when `entry` took its class's expected route, else the reason it did not."""
    cls = entry.get("class")
    if entry.get("submitted_as") != "ask":
        return f"submitted_as={entry.get('submitted_as')!r}, expected 'ask' (a prior sizing was supplied)"
    route, rclass = entry.get("route"), entry.get("research_class")
    if cls == "build":
        if route not in BUILD_ROUTES:
            return f"route={route!r}, expected one of {BUILD_ROUTES}"
        if not entry.get("writes"):
            return "build route carries no writes"
    elif cls == "research":
        if route != "research" or not rclass or rclass == SCOUTS:
            return f"route={route!r} class={rclass!r}, expected route 'research' with a class other than 'scouts'"
    elif cls == "question":
        if route != "research" or rclass != SCOUTS:
            return f"route={route!r} class={rclass!r}, expected route 'research' with class 'scouts'"
    elif cls == "mixed":
        split = entry.get("split") or {}
        if not (split.get("research") and split.get("build")):
            return "no research/build split siblings"
    elif cls == "XS":
        express = entry.get("lane") == "express" and entry.get("sizing_rel") is None
        if not (express or (entry.get("tshirt") == "XS" and route in XS_ROUTES)):
            return f"tshirt={entry.get('tshirt')!r} route={route!r}, expected XS on a dispatch route or an express-lane run"
    else:
        return f"unknown class {cls!r}"
    return None


def write_witness(repo_root, entries: Sequence[tuple[str, str]], out_path) -> dict:
    """Classify each `(class, run_id)` and write `{entries: [...]}` to `out_path`; return the document."""
    root = Path(repo_root)
    rows = []
    for cls, run_id in entries:
        row = {"class": cls, "run_id": run_id,
               "source_ask_path": _ask_path(root / record_homes.home_rel("warp") / run_id, root)}
        row.update(classify(root, run_id))
        rows.append(row)
    doc = {"entries": rows}
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


_RECHECKED = ("sizing_rel", "route", "tshirt", "research_class", "split", "submitted_as", "lane", "writes")


def check_witness(path, repo_root=None) -> list[str]:
    """Return one failure line per class missing, duplicated, misrouted or stale against disk; empty when all five pass."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"witness {path}: unreadable ({exc})"]
    entries = doc.get("entries") if isinstance(doc, Mapping) else None
    if not isinstance(entries, list):
        return [f"witness {path}: no entries list"]
    failures = []
    for cls in CLASSES:
        mine = [e for e in entries if isinstance(e, Mapping) and e.get("class") == cls]
        if len(mine) != 1:
            failures.append(f"{cls}: {len(mine)} entries, expected exactly 1")
            continue
        fresh = classify(root, str(mine[0].get("run_id")))
        stale = [k for k in _RECHECKED if mine[0].get(k) != fresh.get(k)]
        if stale:
            failures.append(f"{cls}: {mine[0].get('run_id')}: recorded {stale} differ from disk")
            continue
        why = check_entry(mine[0])
        if why:
            failures.append(f"{cls}: {mine[0].get('run_id')}: {why}")
    return failures


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="ask_route_witness")
    ap.add_argument("--write", metavar="PATH")
    ap.add_argument("--check", metavar="PATH")
    ap.add_argument("--entry", action="append", default=[], metavar="CLASS=RUN_ID")
    ap.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[3]))
    args = ap.parse_args(argv)
    if bool(args.write) == bool(args.check):
        print("exactly one of --write or --check is required", file=sys.stderr)
        return 2
    if args.write:
        pairs = []
        for raw in args.entry:
            cls, _, run_id = raw.partition("=")
            if cls not in CLASSES or not run_id:
                print(f"bad --entry {raw!r}: expected <{'|'.join(CLASSES)}>=<run_id>", file=sys.stderr)
                return 2
            pairs.append((cls, run_id))
        doc = write_witness(args.repo_root, pairs, args.write)
        print(f"wrote {len(doc['entries'])} entries to {args.write}")
        return 0
    failures = check_witness(args.check, args.repo_root)
    if failures:
        for line in failures:
            print(f"FAIL {line}", file=sys.stderr)
        return 1
    doc = json.loads(Path(args.check).read_text(encoding="utf-8"))
    for e in doc["entries"]:
        print(f"ok {e['class']} {e['run_id']} route={e.get('route')} lane={e.get('lane')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
