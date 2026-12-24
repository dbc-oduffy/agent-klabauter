#!/usr/bin/env python3
"""
group-em-watch-cli.py — thin front on
`coordinator_core.group_em.watch_heartbeat.read_liveness` /
`human_verdict`, callable as an independent probe against ANY repo root.

WHY `--repo-root` IS LOAD-BEARING, NOT A CONVENIENCE. Every other emitter of
this verdict resolves its target repo from a hook payload's `cwd`. This CLI
has no payload, so the only way to exercise it against an absent-heartbeat
world and then a fresh-heartbeat world is a `--repo-root` flag pointed at a
disposable fixture directory — writing the real `state/group-em-watch.json`
in a tree many live sessions share is not an option. `read_liveness` itself
takes the root as an argument rather than calling `os.getcwd()`, for the
same reason.

Holds no logic of its own: parses `--repo-root`, calls `read_liveness`. An
`armed` watch prints nothing (status with nothing to act on stays out of the
SessionStart context); any other verdict prints exactly one
`GROUP EM WATCH: <seat verdict>` line — the same line shape every other
emitter of this verdict uses. Exit code is 0 either way.

Cold path — one process, one call. Direct in-process import
(`lib` bootstrap, `require_dispatch_engine_on_path`), same trampoline shape
`coordinator/bin/group-em-watch.py` uses.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md, chunk W2-C7.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from typing import Optional


def _resolve_module():
    _bin_dir = os.path.dirname(os.path.abspath(__file__))
    if _bin_dir not in sys.path:
        sys.path.insert(0, _bin_dir)
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    require_dispatch_engine_on_path()
    from coordinator_core.group_em import watch_heartbeat

    return watch_heartbeat


def _holder(c: dict) -> str:
    return f"{c['name'] or c['address'] or 'unnamed'} on {c['box'] or 'unknown box'}"


def _seat_verdict() -> str:
    """The seat state `unimatrix-send.py --gem` resolves (gem_holder over the roster); vacant only when no box holds it."""
    spec = importlib.util.spec_from_file_location(
        "unimatrix_send_gem", os.path.join(os.path.dirname(os.path.abspath(__file__)), "unimatrix-send.py"))
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    found = send._core_module("gem_holder").resolve(send._session_entries())
    state, cands = found["state"], found["candidates"]
    if state == "live" and len(cands) == 1:
        return f"held by {_holder(cands[0])}"
    if state == "ambiguous":
        return "ambiguous — several live sessions hold the seat: " + ", ".join(_holder(c) for c in cands)
    if state == "unknown" and cands:
        return f"unknown — recorded holder {_holder(cands[0])}, {cands[0]['reason']}"
    if state == "unknown":
        return "unknown — the holder record could not be read and no live session is named group-em-*"
    return "vacant — no box holds the seat"


def _parse_args(argv: list) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repo root to read state/group-em-watch.json from (default: cwd).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root = args.repo_root if args.repo_root else os.getcwd()
    watch_heartbeat = _resolve_module()
    liveness = watch_heartbeat.read_liveness(repo_root)
    if liveness.get("verdict") == watch_heartbeat.VERDICT_ARMED:
        return 0
    print(f"GROUP EM WATCH: {_seat_verdict()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
