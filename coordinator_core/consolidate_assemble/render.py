"""Plain-text report of a consolidate-assemble decision object (pure, ASCII-only)."""

from __future__ import annotations

import json
import textwrap
from collections import Counter
from typing import Any, Mapping

WIDTH = 100
COMMIT_CAP = 10
PATH_CAP = 15
MAX_STDOUT = 16384


def _ascii(text: Any) -> str:
    return str(text).replace("\u2014", "--").encode("ascii", "backslashreplace").decode("ascii")


def _wrap(text: Any, indent: str = "", first: str | None = None) -> list[str]:
    body = _ascii(text)
    lines: list[str] = []
    head = indent if first is None else first
    for i, para in enumerate(body.splitlines() or [""]):
        lines.extend(
            textwrap.wrap(
                para,
                width=WIDTH,
                initial_indent=head if i == 0 else indent,
                subsequent_indent=indent,
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [(head if i == 0 else indent).rstrip()]
        )
    return lines


def _missing_text(point: Mapping[str, Any]) -> str:
    evidence = point.get("evidence")
    if isinstance(evidence, Mapping):
        text = evidence.get("missing_evidence")
        if isinstance(text, str) and text.strip():
            return text
    reason = point.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason
    return "no evidence stated"


def _capped(items: list[Any], cap: int, already_omitted: int) -> tuple[list[Any], int]:
    return items[:cap], max(len(items) - cap, 0) + already_omitted


def _paths_of(evidence: Mapping[str, Any]) -> list[str]:
    out = []
    for item in evidence.get("changed_paths") or []:
        out.append(str(item.get("path", item)) if isinstance(item, Mapping) else str(item))
    return out


def _evidence_lines(point_id: str, evidence: Any) -> list[str]:
    if not isinstance(evidence, Mapping):
        return []
    lines: list[str] = []
    if point_id == "j-merge-ready":
        branches = evidence.get("branches") or []
        worktrees = evidence.get("worktrees") or []
        b = Counter(str(x.get("category", "?")) for x in branches if isinstance(x, Mapping))
        w = Counter(str(x.get("category", "?")) for x in worktrees if isinstance(x, Mapping))
        lines += _wrap(
            f"branches: {len(branches)} ({', '.join(f'{k}={v}' for k, v in sorted(b.items())) or 'none'}); "
            f"worktrees: {len(worktrees)} ({', '.join(f'{k}={v}' for k, v in sorted(w.items())) or 'none'})",
            "  ",
        )
        return lines
    count = evidence.get("commit_count")
    commits = [str(c) for c in evidence.get("commits") or []]
    if commits:
        shown, omitted = _capped(commits, COMMIT_CAP, int(evidence.get("omitted") or 0))
        lines.append(f"  Commits ({count if count is not None else len(commits)} unique):")
        for c in shown:
            lines += _wrap(c, "      ", "    - ")
        if omitted:
            lines.append(f"    ... {omitted} more commit(s) omitted")
    paths = _paths_of(evidence)
    if paths:
        shown, omitted = _capped(paths, PATH_CAP, int(evidence.get("changed_paths_omitted") or 0))
        lines.append(f"  Changed paths ({len(paths) + int(evidence.get('changed_paths_omitted') or 0)}):")
        for p in shown:
            lines += _wrap(p, "      ", "    - ")
        if omitted:
            lines.append(f"    ... {omitted} more path(s) omitted")
    if evidence.get("covered_by"):
        lines += _wrap("Also contained in: " + ", ".join(map(str, evidence["covered_by"])), "  ")
    for key in ("path", "branch", "current", "main_branch"):
        if key in evidence and not commits:
            lines += _wrap(f"{key}: {evidence[key]}", "  ")
    if "probe_degraded" in evidence:
        lines.append(f"  probe_degraded: {evidence['probe_degraded']}")
    return lines


def _point_block(point: Mapping[str, Any]) -> list[str]:
    pid = str(point.get("id"))
    lines = [f"## {_ascii(pid)}"]
    lines += _wrap(point.get("question", ""), "  ")
    rec = point.get("recommendation")
    if isinstance(rec, Mapping):
        lines += _wrap(
            f"Recommend: {rec.get('disposition')} - {rec.get('rationale')}", "    ", "  "
        )
    else:
        lines += _wrap(f"Missing evidence: {_missing_text(point)}", "    ", "  ")
    lines.append("  Options:")
    for d in point.get("dispositions") or []:
        text = str(d.get("value"))
        if d.get("guidance"):
            text += f" - {d['guidance']}"
        lines += _wrap(text, "        ", "    * ")
    lines += _evidence_lines(pid, point.get("evidence"))
    return lines


def _example(points: list[Mapping[str, Any]]) -> list[str]:
    chosen = {
        str(p["id"]): p["recommendation"]["disposition"]
        for p in points
        if isinstance(p.get("recommendation"), Mapping)
    }
    lines = [
        "## Decisions file",
        "  Answer points in a JSON file and pass it to: consolidate-assemble apply --decisions-file <file>",
        "  An unanswered point leaves its directives unrun. Example (the recommendations):",
    ]
    if not chosen:
        lines.append("  (no point carries a recommendation; answer each with one option value)")
        return lines
    lines += ["    " + ln for ln in _ascii(json.dumps(chosen, indent=2)).splitlines()]
    return lines


def summarize(decision_object: Mapping[str, Any]) -> dict[str, Any]:
    """Compact decision object: counts, directives, point recommendations, next_move; no per-branch evidence."""
    pre = decision_object.get("preflight") or {}
    gates = decision_object.get("gates") or {}
    points = decision_object.get("judgment_points") or []
    directives = decision_object.get("directives") or []
    branches = gates.get("branches") or []
    worktrees = gates.get("worktrees") or []

    def _point(p: Mapping[str, Any]) -> dict[str, Any]:
        rec = p.get("recommendation")
        out: dict[str, Any] = {
            "id": p.get("id"),
            "question": p.get("question"),
            "options": [d.get("value") for d in p.get("dispositions") or []],
        }
        if isinstance(rec, Mapping):
            out["recommendation"] = {"disposition": rec.get("disposition"), "rationale": rec.get("rationale")}
        else:
            out["recommendation"] = None
            out["missing_evidence"] = _missing_text(p)
        return out

    summary = {
        "summary": True,
        "preflight": {
            "current_branch": pre.get("current_branch"),
            "main_branch": pre.get("main_branch"),
        },
        "counts": {
            "branches": len(branches),
            "worktrees": len(worktrees),
            "directives": len(directives),
            "judgment_points": len(points),
            "branches_by_category": dict(Counter(str(b.get("category")) for b in branches)),
            "worktrees_by_category": dict(Counter(str(w.get("category")) for w in worktrees)),
        },
        "behind_main": bool(gates.get("behind_main")),
        "directives": [
            {
                "id": d.get("id"),
                "op": d.get("op", d.get("cli")),
                "args": d.get("args") or [],
                "depends_on": d.get("depends_on"),
            }
            for d in directives
        ],
        "judgment_points": [_point(p) for p in points],
        "next_move": decision_object.get("next_move"),
    }
    return _fit_stdout(summary)


def _fit_stdout(summary: dict[str, Any]) -> dict[str, Any]:
    """`summary` with its directive and judgment-point lists halved until its JSON fits in MAX_STDOUT bytes.

    `counts` keeps the full totals; `truncated` names the lists that were cut and how many entries each kept.
    """
    kept = {key: len(summary[key]) for key in ("directives", "judgment_points")}
    while len(json.dumps(summary).encode("utf-8")) > MAX_STDOUT and any(kept.values()):
        widest = max(kept, key=kept.get)
        kept[widest] //= 2
        summary[widest] = summary[widest][: kept[widest]]
        summary["truncated"] = dict(kept)
    return summary


def render_report(decision_object: Mapping[str, Any]) -> str:
    """Readable ASCII report of a consolidate decision object; never raises on absent keys."""
    pre = decision_object.get("preflight") or {}
    gates = decision_object.get("gates") or {}
    directives = decision_object.get("directives") or []
    points = decision_object.get("judgment_points") or []
    branches = gates.get("branches") or []
    worktrees = gates.get("worktrees") or []
    n_rec = sum(1 for p in points if isinstance(p.get("recommendation"), Mapping))

    out: list[str] = ["# consolidate-assemble brief"]
    out += _wrap(f"Branch: {pre.get('current_branch')}   Main: {pre.get('main_branch')}")
    out += _wrap(
        f"{len(branches)} branch(es), {len(worktrees)} worktree(s), {len(directives)} directive(s), "
        f"{len(points)} judgment point(s) ({n_rec} with a recommendation, {len(points) - n_rec} missing evidence)."
    )
    if gates.get("behind_main"):
        out.append("HEAD is behind main.")

    free = [d for d in directives if d.get("depends_on") is None]
    out += ["", "## Runs without an answer"]
    if free:
        for d in free:
            args = " ".join(str(a) for a in d.get("args") or [])
            out += _wrap(f"{d.get('id')}: {d.get('op', d.get('cli'))} {args}".rstrip(), "      ", "  - ")
    else:
        out.append("  (none)")

    for p in points:
        out += ["", *_point_block(p)]

    if worktrees:
        out += ["", "## Worktrees"]
        for w in worktrees:
            bits = [str(w.get("path")), f"branch={w.get('branch')}", f"category={w.get('category')}"]
            if "dirty" in w:
                bits.append(f"dirty={w.get('dirty')}")
            out += _wrap(" ".join(bits), "      ", "  - ")

    refused = gates.get("superseded_refused") or []
    if refused:
        out += ["", "## Superseded refused"]
        for r in refused:
            out += _wrap(f"{r.get('branch')} {r.get('sha')}: {r.get('reason')}", "      ", "  - ")

    gate = gates.get("test_gate")
    if gate:
        out += ["", "## Test gate"]
        out += _wrap(f"after: {', '.join(map(str, gate.get('depends_on') or []))}", "  ")
        out += _wrap(f"pre-absorb HEAD: {gate.get('pre_absorb_head')}", "  ")
        out += _wrap(f"changed files: {' '.join(map(str, gate.get('changed_files_command') or []))}", "  ")
        out += _wrap(f"run: {gate.get('test_command')} ({gate.get('scope')})", "  ")

    out += ["", *_example(points)]
    return "\n".join(out) + "\n"
