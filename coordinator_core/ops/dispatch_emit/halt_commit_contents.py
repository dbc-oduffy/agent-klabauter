"""What a halt commit holds and what it left out: row closure, contents, and the title and body wording. Pure: no git, no writes."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

#: Longest reason a commit title carries; the body is never capped.
TITLE_REASON_MAX = 60
HOLDS_CODE = "code"
HOLDS_RECORDS = "records"
HOLDS_TRAILER = "Holds"
LEFT_OUT_TRAILER = "Left-Out"
ROW_LEFT_TRAILER = "Row-Left"
CODE_SUBJECT_PREFIX = "halted: land the verified code writes of "
RECORDS_SUBJECT_PREFIX = "halted: land the notes and plan files of "
RECORD_COMMIT_PREFIX = "warp: record halted "
RECORD_COMMIT_SUFFIX = " run artifacts"


def _is_code(path: str) -> bool:
    from coordinator_core.ops.dispatch_emit.halted_record_commit import is_halt_record_path

    return not is_halt_record_path(path)


def _collapse(text: Any) -> str:
    return " ".join(str(text).split())


def close_rows(
    rows: Mapping[str, Iterable[str]],
    landing: Iterable[str],
    changed: Iterable[str],
    withheld: Mapping[str, str],
) -> tuple[set[str], dict[str, str]]:
    """Make each row of `rows` ({row id: paths}) land whole. A row with a changed code path outside `landing`
    loses every code path of its own in `landing`; repeated to a fixpoint, so rows sharing a file are judged
    together. Returns new (landing, withheld); the inputs are not mutated. The added reason reads
    `row <id> lands whole: <path> is left out (<its reason>)`."""
    kept = set(landing)
    out = dict(withheld)
    changed_set = set(changed)
    code_of = {rid: sorted({p for p in paths if _is_code(p)}) for rid, paths in rows.items()}
    moved = True
    while moved:
        moved = False
        for rid in sorted(code_of):
            missing = [p for p in code_of[rid] if p in changed_set and p not in kept]
            if not missing:
                continue
            first = missing[0]
            why = _collapse(out.get(first) or "not landed")
            for p in code_of[rid]:
                if p in kept:
                    kept.discard(p)
                    out[p] = f"row {rid} lands whole: {first} is left out ({why})"
                    moved = True
    return kept, out


def contents(
    landed: Iterable[str],
    withheld: Mapping[str, str],
    declared: Iterable[str],
    rows_left: Mapping[str, str],
) -> dict[str, Any]:
    """`{"holds", "left_out", "rows_left"}`. `holds` is "code" when any landed path is code, else "records".
    `left_out` is `{path: withheld reason}` for each code path both withheld and declared and not landed.
    `rows_left` is `{row id: reason}` sorted by row id."""
    landed_set = set(landed)
    declared_set = set(declared)
    left_out = {
        p: why for p, why in sorted(withheld.items())
        if p in declared_set and p not in landed_set and _is_code(p)
    }
    return {
        "holds": HOLDS_CODE if any(_is_code(p) for p in landed_set) else HOLDS_RECORDS,
        "left_out": left_out,
        "rows_left": dict(sorted(rows_left.items())),
    }


def left_out_phrase(left_out: Mapping[str, str]) -> str:
    """`left out: <path>: <reason>` for the first path (sorted), the reason cut to `TITLE_REASON_MAX`, then
    `, +N more`; "" when nothing was left out."""
    if not left_out:
        return ""
    first = sorted(left_out)[0]
    reason = _collapse(left_out[first])[:TITLE_REASON_MAX].rstrip()
    more = f", +{len(left_out) - 1} more" if len(left_out) > 1 else ""
    return f"left out: {_collapse(first)}: {reason}{more}"


def code_subject(run_id: str, left_out: Mapping[str, str]) -> str:
    """Title of the commit that lands a halted run's code."""
    phrase = left_out_phrase(left_out)
    return f"{CODE_SUBJECT_PREFIX}{run_id}" + (f" ({phrase})" if phrase else "")


def records_subject(run_id: str, left_out: Mapping[str, str]) -> str:
    """Title of the second commit when it holds only records."""
    phrase = left_out_phrase(left_out)
    return f"{RECORDS_SUBJECT_PREFIX}{run_id} (records only" + (f"; {phrase}" if phrase else "") + ")"


def record_suffix(left_out: Mapping[str, str]) -> str:
    """Suffix of the record commit's title: "" when nothing was left out, else ` (records only; left out: ...)`."""
    phrase = left_out_phrase(left_out)
    return f" (records only; {phrase})" if phrase else ""


def body_lines(holds: str | None, left_out: Mapping[str, str], rows_left: Mapping[str, str]) -> list[str]:
    """`Holds: code|records only`, one `Left-Out: <path>: <reason>` per file, one `Row-Left: <row>: <reason>` per row."""
    lines = [f"{HOLDS_TRAILER}: {'code' if holds == HOLDS_CODE else 'records only'}"]
    lines += [f"{LEFT_OUT_TRAILER}: {_collapse(p)}: {_collapse(why)}" for p, why in sorted(left_out.items())]
    lines += [f"{ROW_LEFT_TRAILER}: {_collapse(r)}: {_collapse(why)}" for r, why in sorted(rows_left.items())]
    return lines


def left_out_from_message(message: str) -> dict[str, str]:
    """Read the `Left-Out: <path>: <reason>` lines of a commit message back into `{path: reason}`."""
    found: dict[str, str] = {}
    prefix = f"{LEFT_OUT_TRAILER}: "
    for line in (message or "").splitlines():
        if line.startswith(prefix):
            path, _, reason = line[len(prefix):].partition(": ")
            if path:
                found[path] = reason
    return found
