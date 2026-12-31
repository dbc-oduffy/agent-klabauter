#!/usr/bin/env python3
"""Read publish round logs and count work a round did twice.

Run: python coordinator/bin/publish_round_redo_probe.py LOG [LOG ...]

Prints one JSON object: {phases: {name: wall_s}, redo_events: {source_materialize: n,
round_mirror_clone: n, round_planning: n}, keys: {...}}. Exits 0 only when every redo count is 0.

Redo definitions, across all logs given:
- source_materialize: more than one `cache MISS ... extracted` line for one cache_key repr.
- round_mirror_clone: more than one log holding a network clone of one mirror key (a `clone <key>:`
  progress line, or the warm-mirror-seed-skipped advisory). A warm-mirror seed is not a network clone.
- round_planning: more than one `phase:round_planning` timing entry for one (destination, source sha),
  taken as the first cache_key repr seen in the same log (the log's path when it holds none).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

_MISS = re.compile(r"\[timing\] _git_materialize_ref: cache MISS for (?P<key>.+): extracted in (?P<s>[\d.]+)s\s*$")
_HIT = re.compile(r"\[timing\] _git_materialize_ref: store HIT(?: for (?P<key>.+?))?\s*$")
_WAIT = re.compile(r"\[timing\] _git_materialize_ref: store WAIT (?P<s>[\d.]+)s for (?P<key>.+?)\s*$")
_PHASE = re.compile(r"\[timing\]\s+<round>: phase:(?P<name>\S+): (?P<s>[\d.]+)s wall")
_CLONE_PROGRESS = re.compile(r"^\s+clone (?P<key>\S+): ")
_CLONE_FALLBACK = re.compile(r"Advisory: warm mirror seed of '(?P<key>[^']+)' skipped .*cloning from")
_SEEDED = re.compile(r"Round mirror '(?P<key>[^']+)' seeded from the warm mirror")


def _split_self_doubled(line: str) -> str:
    """One copy of a line the double write joined to itself (`X + X`, or `X + "  " + X`); else the line."""
    half, odd = divmod(len(line), 2)
    if half and not odd and line[:half] == line[half:] and line[:half].strip():
        return line[:half]
    half, odd = divmod(len(line) - 2, 2)
    if half > 0 and not odd and line[half : half + 2] == "  " and line[:half] == line[half + 2 :] and line[:half].strip():
        return line[:half]
    return line


def collapse_double_write(lines: "Sequence[str]") -> "List[str]":
    """Undo the round log's double write within one log: a log that is its own text twice becomes one copy,
    then each adjacent verbatim pair of non-blank lines becomes one line, then a line that is one record
    written twice on itself ("  A  A", or "A  A") becomes one copy, then a [timing] line repeated anywhere later
    in the log (interleaved A B A B) is dropped. Never merges across logs."""
    out = [_split_self_doubled(line) for line in lines]
    half, odd = divmod(len(out), 2)
    if half and not odd and out[:half] == out[half:] and any(line.strip() for line in out[:half]):
        out = out[:half]
    result: "List[str]" = []
    i = 0
    while i < len(out):
        result.append(out[i])
        i += 2 if i + 1 < len(out) and out[i].strip() and out[i] == out[i + 1] else 1
    # invariant: a [timing] line carries its own wall/cpu figures, so an exact repeat anywhere in one log is the
    # interleaved second copy (A B A B), never a second record.
    seen: "set[str]" = set()
    deduped: "List[str]" = []
    for line in result:
        key = line.strip()
        if key.startswith("[timing]") or " [timing] " in f" {key} ":
            if key in seen:
                continue
            seen.add(key)
        deduped.append(line)
    return deduped


def probe(logs: "Sequence[Path]") -> "Dict[str, object]":
    """Parse `logs` and return the probe object (phases, redo_events, keys); each log is collapsed of a double write first."""
    phases: "Dict[str, float]" = {}
    materialize: "Dict[str, Dict[str, object]]" = {}
    clone_logs: "Dict[str, List[str]]" = {}
    seeded: "Dict[str, int]" = {}
    planning: "Dict[str, int]" = {}
    for log in logs:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
        log_name = str(log)
        first_key: "Optional[str]" = None
        planning_entries = 0
        cloned_here: "set[str]" = set()
        for line in collapse_double_write(text.splitlines()):
            m = _MISS.search(line)
            if m:
                entry = materialize.setdefault(m["key"], {"miss": 0, "hit": 0, "wait_s": 0.0, "miss_s": 0.0})
                entry["miss"] = int(entry["miss"]) + 1  # type: ignore[call-overload]
                entry["miss_s"] = float(entry["miss_s"]) + float(m["s"])  # type: ignore[arg-type]
                first_key = first_key or m["key"]
                continue
            m = _WAIT.search(line)
            if m:
                entry = materialize.setdefault(m["key"], {"miss": 0, "hit": 0, "wait_s": 0.0, "miss_s": 0.0})
                entry["wait_s"] = float(entry["wait_s"]) + float(m["s"])  # type: ignore[arg-type]
                first_key = first_key or m["key"]
                continue
            m = _HIT.search(line)
            if m:
                if m["key"]:
                    entry = materialize.setdefault(m["key"], {"miss": 0, "hit": 0, "wait_s": 0.0, "miss_s": 0.0})
                    entry["hit"] = int(entry["hit"]) + 1  # type: ignore[call-overload]
                    first_key = first_key or m["key"]
                continue
            m = _PHASE.search(line)
            if m:
                phases[m["name"]] = round(phases.get(m["name"], 0.0) + float(m["s"]), 3)
                if m["name"] == "round_planning":
                    planning_entries += 1
                continue
            m = _CLONE_PROGRESS.search(line) or _CLONE_FALLBACK.search(line)
            if m:
                cloned_here.add(m["key"])
                continue
            m = _SEEDED.search(line)
            if m:
                seeded[m["key"]] = seeded.get(m["key"], 0) + 1
        for key in cloned_here:
            clone_logs.setdefault(key, []).append(log_name)
        if planning_entries:
            planning_key = first_key or log_name
            planning[planning_key] = planning.get(planning_key, 0) + planning_entries

    redo = {
        "source_materialize": sum(max(0, int(e["miss"]) - 1) for e in materialize.values()),  # type: ignore[call-overload]
        "round_mirror_clone": sum(max(0, len(v) - 1) for v in clone_logs.values()),
        "round_planning": sum(max(0, n - 1) for n in planning.values()),
    }
    return {
        "phases": phases,
        "redo_events": redo,
        "keys": {
            "source_materialize": materialize,
            "round_mirror_clone": {k: {"network_clone_logs": v, "warm_seeds": seeded.get(k, 0)} for k, v in clone_logs.items()},
            "round_planning": planning,
        },
    }


def main(argv: "Optional[Sequence[str]]" = None) -> int:
    """Print the probe JSON for the given logs; 0 only when every redo count is 0."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+", type=Path)
    args = parser.parse_args(argv)
    result = probe(args.logs)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if all(v == 0 for v in result["redo_events"].values()) else 1  # type: ignore[union-attr]


if __name__ == "__main__":
    sys.exit(main())
