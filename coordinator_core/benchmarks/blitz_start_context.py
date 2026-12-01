"""Per-agent starting-context census over a workflow transcript directory.

Reads `agent-*.jsonl` beside `agent-*.meta.json` and prints one JSON line per agent (agentType,
model, stage = meta `description`, calls, first-call context, summed context over distinct message
ids), then one JSON line per stage with median and max first-call context. Context is
input + cache_read + cache_creation tokens of an assistant message.

With `--max-start N --stage S`: exit 1 when any agent of stage S starts at N or above, exit 2 when
the stage has no agent. Without them the exit is 0. A benchmark only; the engine never calls it.

Usage: python -m coordinator_core.benchmarks.blitz_start_context DIR [--max-start N --stage S]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Optional

EXIT_OVER = 1
EXIT_NO_STAGE = 2


def _context(usage: dict[str, Any]) -> int:
    return sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def measure_agent(jsonl: Path) -> dict[str, Any]:
    """Census one agent transcript; the first line seen per assistant message id is its usage."""
    seen: dict[str, int] = {}
    first: Optional[int] = None
    model = ""
    for line in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row, dict) else None
        if row.get("type") != "assistant" or not isinstance(msg, dict):
            continue
        usage = msg.get("usage")
        mid = msg.get("id")
        if not isinstance(usage, dict) or not mid or mid in seen:
            continue
        seen[mid] = _context(usage)
        if first is None:
            first = seen[mid]
            model = str(msg.get("model") or "")
    meta_path = jsonl.with_name(jsonl.stem + ".meta.json")
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            meta = {}
    return {
        "agent": jsonl.stem.removeprefix("agent-"),
        "agentType": meta.get("agentType"),
        "model": meta.get("model") or model,
        "stage": meta.get("description"),
        "calls": len(seen),
        "first_call_context": first,
        "sum_context": sum(seen.values()),
    }


def measure_dir(directory: Path) -> list[dict[str, Any]]:
    """Census every `agent-*.jsonl` under `directory`, sorted by agent id; agents with no assistant call are dropped."""
    rows = [measure_agent(p) for p in sorted(directory.glob("agent-*.jsonl"))]
    return [r for r in rows if r["first_call_context"] is not None]


def stage_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Median and max first-call context per stage."""
    by_stage: dict[Any, list[int]] = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(r["first_call_context"])
    return [
        {"stage": s, "agents": len(v), "median_first_call": statistics.median(v), "max_first_call": max(v)}
        for s, v in sorted(by_stage.items(), key=lambda kv: str(kv[0]))
    ]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("directory", type=Path)
    ap.add_argument("--max-start", type=int)
    ap.add_argument("--stage")
    args = ap.parse_args(argv)
    if (args.max_start is None) != (args.stage is None):
        ap.error("--max-start and --stage go together")
    rows = measure_dir(args.directory)
    for r in rows:
        print(json.dumps(r))
    for s in stage_summary(rows):
        print(json.dumps(s))
    if args.stage is None:
        return 0
    staged = [r for r in rows if r["stage"] == args.stage]
    if not staged:
        print(f"no agent of stage {args.stage!r} in {args.directory}", file=sys.stderr)
        return EXIT_NO_STAGE
    over = [r for r in staged if r["first_call_context"] >= args.max_start]
    for r in over:
        print(f"over {args.max_start}: {r['agent']} {r['first_call_context']}", file=sys.stderr)
    return EXIT_OVER if over else 0


if __name__ == "__main__":
    sys.exit(main())
