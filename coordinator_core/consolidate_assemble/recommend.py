"""Recommendations for the consolidate-assemble judgment points.

Pure functions over facts `brief()` already gathered: each answers "what do these
commits say about this branch against HEAD" and returns an `Outcome` carrying
either a `{disposition, rationale}` recommendation or the evidence that is missing.
Nothing here reads git, and nothing downstream reads a recommendation for control flow.
"""
from __future__ import annotations

import shlex
from typing import Any, Mapping, NamedTuple, Optional, Sequence

ZERO = "0" * 40
RECOMMENDED_REASON = "recommended-from-evidence"
MISSING_REASON = "insufficient-evidence"
NAMES_SHOWN = 5
SUBJECT_WIDTH = 72
COMPARE_PATH_CAP = 40


class Change(NamedTuple):
    """One raw tree-diff row of a commit; `readable` is False for a quoted path or a gitlink."""

    path: str
    pre: str
    post: str
    readable: bool


class Outcome(NamedTuple):
    recommendation: Optional[dict[str, str]]
    missing_evidence: Optional[str]


class AbsorbFacts(NamedTuple):
    """`inspected` is newest first: `(sha, subject, changes)`, `changes` None when git returned no
    block for the sha. `paths_over_cap` is the touched-path count when it exceeds `COMPARE_PATH_CAP`;
    `paths_past_budget` is the touched-path count of a branch left out of the one batched comparison.
    `diff` maps each touched path that differs between HEAD and the tip to `(HEAD blob, tip blob)`,
    `ZERO` for absent; a touched path not in it is identical on both sides. `diff` is None when the
    comparison did not run or failed."""

    ref: str
    unique_count: int
    inspected: Sequence[tuple[str, str, Optional[Sequence[Change]]]]
    diff: Optional[Mapping[str, tuple[str, str]]]
    superseded_sha: Optional[str] = None
    covered_by: Sequence[str] = ()
    paths_over_cap: int = 0
    paths_past_budget: int = 0


def norm_oid(oid: str) -> str:
    return ZERO if not oid.strip("0") else oid


def parse_raw_row(line: str) -> Optional[Change]:
    """A `git log --raw --no-abbrev --no-renames` row, or None for any other line."""
    if not line.startswith(":"):
        return None
    meta, tab, path = line.rstrip("\r\n").partition("\t")
    fields = meta[1:].split()
    if not tab or len(fields) < 5:
        return None
    readable = not path.startswith('"') and "160000" not in fields[:2]
    return Change(path, norm_oid(fields[2]), norm_oid(fields[3]), readable)


def changed_paths(inspected: Sequence[tuple[str, str, Optional[Sequence[Change]]]]) -> list[str]:
    """Every path the inspected commits touch, newest commit first, each once."""
    return list(dict.fromkeys(c.path for _sha, _subject, changes in inspected for c in changes or ()))


def _rec(disposition: str, rationale: str) -> Outcome:
    return Outcome({"disposition": disposition, "rationale": rationale}, None)


def _missing(text: str) -> Outcome:
    return Outcome(None, text)


def _names(items: Sequence[str], width: int = 0) -> str:
    shown = [i[:width] if width else i for i in items[:NAMES_SHOWN]]
    more = f" (+{len(items) - NAMES_SHOWN} more)" if len(items) > NAMES_SHOWN else ""
    return ", ".join(shown) + more


def recommend_absorb(f: AbsorbFacts) -> Outcome:
    outcome = _absorb_verdict(f)
    if outcome.recommendation is not None and f.covered_by:
        rec = outcome.recommendation
        also = f" Also contained in {', '.join(f.covered_by)}."
        return _rec(rec["disposition"], rec["rationale"] + also)
    return outcome


def _absorb_verdict(f: AbsorbFacts) -> Outcome:
    if f.superseded_sha:
        return _rec(
            "superseded",
            f"--superseded names {f.superseded_sha}, an ancestor of HEAD; merge -s ours records it and keeps the branch.",
        )
    if f.paths_over_cap:
        return _missing(
            f"the inspected commits touch {f.paths_over_cap} paths, over the {COMPARE_PATH_CAP}-path comparison cap; "
            f"read the change with: git diff HEAD...{f.ref}"
        )
    if f.paths_past_budget:
        return _missing(
            f"the inspected commits touch {f.paths_past_budget} paths, left out of the batched comparison by its "
            f"pathspec budget; read the change with: git diff HEAD...{f.ref}"
        )
    oldest_pre: dict[str, str] = {}
    unreadable: list[str] = []
    for _sha, _subject, changes in f.inspected:
        for c in changes or ():
            if c.readable:
                oldest_pre[c.path] = c.pre
            elif c.path not in unreadable:
                unreadable.append(c.path)
    unknown = list(oldest_pre) if f.diff is None else []
    lacking: list[str] = []
    both: list[str] = []
    same: list[str] = []
    for path, pre in oldest_pre.items():
        if f.diff is None:
            break
        if path not in f.diff:
            same.append(path)
            continue
        (lacking if f.diff[path][0] == pre else both).append(path)
    unread = f.unique_count - len(f.inspected)

    if lacking:
        subjects = [
            subject for _sha, subject, changes in f.inspected if any(c.path in lacking for c in changes or ())
        ]
        text = f"HEAD lacks the branch's change to {_names(lacking)}; commits: {_names(subjects, SUBJECT_WIDTH)}."
        if both:
            text += f" HEAD also changed {_names(both)}, which may conflict."
        if unread:
            text += f" {unread} unique commit(s) unread (--full-evidence)."
        return _rec("absorb", text)

    nodata = [sha for sha, _subject, changes in f.inspected if changes is None]
    reasons: list[str] = []
    if unread:
        reasons.append(f"{unread} of {f.unique_count} unique commit(s) not read; re-run brief with --full-evidence")
    if nodata:
        reasons.append(f"no file data for {_names(nodata)}")
    if unreadable:
        reasons.append(f"{len(unreadable)} path(s) cannot be compared (quoted name or submodule): {_names(unreadable)}")
    if unknown:
        reasons.append(f"the tip-versus-HEAD comparison failed for {_names(unknown)}")
    if not (oldest_pre or unreadable or nodata or unread):
        reasons.append("the inspected commits touch no files")
    if reasons:
        return _missing("; ".join(reasons) + f"; read the change with: git diff HEAD...{f.ref}")

    if not both:
        return _rec(
            "absorb",
            f"every path the {len(f.inspected)} inspected commit(s) touch ({_names(same)}) already has the tip's "
            "content at HEAD; the merge only makes the tip reachable.",
        )
    return _missing(
        f"{_names(both)} changed on both sides, so which side supersedes is not readable from the commits; "
        f"compare: git diff HEAD...{f.ref} -- {shlex.join(both[:NAMES_SHOWN])}"
    )


def recommend_delete(name: str, recent: bool, age_seconds: Optional[float]) -> Outcome:
    if recent:
        age = f"{age_seconds / 3600:.1f}h" if age_seconds is not None else "under 24h"
        return _rec("keep", f"the tip is {age} old, under the 24h floor; a session may still use {name}.")
    return _missing(f"cloud-session branch {name} has no open-PR evidence here; check: gh pr list --head {name}")


def recommend_worktree(path: str, probe_degraded: bool, probe_evidence: str = "") -> Outcome:
    if probe_degraded:
        return _rec(
            "preserve",
            f"the dirty-tree probe of {path} failed ({probe_evidence}); removal would discard uncommitted state if any.",
        )
    return _rec("preserve", f"{path} has uncommitted changes; removal discards them.")


def recommend_behind_main(current: str, main_branch: str) -> Outcome:
    return _rec(
        "merge-main-first",
        f"{current} lacks commits of {main_branch}; the absorb verdicts compare each branch against HEAD, "
        f"so merge {main_branch} in before acting on them.",
    )


def recommend_merge_ready(directive_count: int, open_points: int, has_test_gate: bool) -> Outcome:
    gate = "; the post-absorb test gate (d-test-gate) has not run" if has_test_gate else ""
    return _rec(
        "stop-here",
        f"{directive_count} directive(s) are not yet applied and {open_points} judgment point(s) are open{gate}; "
        "consolidation is not complete.",
    )


def settle(outcome: Outcome, evidence: dict[str, Any]) -> dict[str, Any]:
    """`build_judgment_point` keywords: the recommendation, the evidence carrying `missing_evidence`
    when there is no recommendation, and the reason."""
    if outcome.recommendation is not None:
        return {"recommendation": outcome.recommendation, "evidence": evidence, "reason": RECOMMENDED_REASON}
    return {
        "recommendation": None,
        "evidence": {**evidence, "missing_evidence": outcome.missing_evidence or "no evidence gathered"},
        "reason": MISSING_REASON,
    }
