"""Requirement-to-question map for a research brief: which recorded requirements the brief must carry, which emitted question owns each, and the coverage block the scout and synthesis read.

Pure: every function takes already-read lists. The caller reads revise notes through
`requirements_ledger.carried_notes` (retractions folded) and passes them in.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

ORIGIN_SIZING = "sizing"
ORIGIN_REVISE = "workflow.revise"
COVERAGE_HEADING = "## Requirement coverage"
NO_QUESTION_GAP = "gap: no question"
#: The kinds a revision (or register row) can declare; only `question` is a question.
REVISION_KINDS = ("question", "note", "constraint", "direction")
DEFAULT_REVISION_KIND = "note"


def recorded_requirements(sizing: Mapping[str, Any], revisions: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Every requirement the brief must carry, as `{id, origin, revision_id, text, kind}`.

    All `requirement_register.rows` first (origin `workflow.revise`, with the anchor's stamp as
    `revision_id`, for a revision row; else `sizing` with an empty `revision_id`), then each live
    entry of `revisions` (`carried_notes` shape: `{id, note, at, run, retracted}`, plus an optional
    `kind`) whose text is not already a row, as id and `revision_id` `<run>:<note id>`. A retracted
    note is dropped.

    `kind` is a register row's own `kind` when it has one (the sizing schema admits no such field, so only an
    unvalidated sizing carries it), else `question` for a sizing row and
    `DEFAULT_REVISION_KIND` for a revision. A revision dropped as a repeat of a revision row's text
    hands that row its non-default kind (`question` wins over the others); a sizing row stays a question."""
    from coordinator_core.ops.dispatch_emit.requirements_ledger import ORIGIN_REVISION, _origin

    register = sizing.get("requirement_register")
    raw_rows = register.get("rows") if isinstance(register, Mapping) else None
    out: list[dict[str, str]] = []
    declared: set[str] = set()
    for row in raw_rows or ():
        if not isinstance(row, Mapping) or not row.get("id"):
            continue
        origin, at = _origin(row.get("anchor"))
        revised = origin == ORIGIN_REVISION
        out.append({
            "id": str(row["id"]),
            "origin": ORIGIN_REVISE if revised else ORIGIN_SIZING,
            "revision_id": at if revised else "",
            "text": str(row.get("source_text") or "").strip(),
            "kind": str(row.get("kind") or (DEFAULT_REVISION_KIND if revised else "question")),
        })
        if row.get("kind"):
            declared.add(out[-1]["text"])
    held = {r["text"]: r for r in out}
    for note in revisions:
        text = str(note.get("note") or "").strip()
        if note.get("retracted") or not text:
            continue
        kind = str(note.get("kind") or DEFAULT_REVISION_KIND)
        row = held.get(text)
        if row is not None:
            if row["origin"] == ORIGIN_REVISE and text not in declared and kind != DEFAULT_REVISION_KIND:
                if row["kind"] != "question":
                    row["kind"] = kind
            continue
        ref = f"{note.get('run')}:{note.get('id')}"
        held[text] = {"id": ref, "origin": ORIGIN_REVISE, "revision_id": ref, "text": text, "kind": kind}
        out.append(held[text])
    return out


def map_requirements(
    rows: Sequence[Mapping[str, str]],
    questions: Sequence[Any],
    question_requirements: Sequence[Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """`{row id: {question: 1-based int | None, owner: scout slug | None}}`, one entry per row.

    `question_requirements` is the sizing's `research.question_requirements`: `[{question, requirements: [id]}]`.
    The mapping is explicit; no text is matched. A row named by no entry maps to `question: None`.
    A question number outside `questions`, or an id that is no row, raises ValueError naming it.
    A row named under two questions keeps the first."""
    from coordinator_core.ops.dispatch_emit.research_emit import scout_slugs

    slugs = scout_slugs(questions) if questions else []
    known = {r["id"] for r in rows}
    result: dict[str, dict[str, Any]] = {r["id"]: {"question": None, "owner": None} for r in rows}
    for entry in question_requirements or ():
        n = entry.get("question")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(slugs):
            raise ValueError(f"research.question_requirements question {n!r} is not one of the {len(slugs)} emitted questions")
        for rid in entry.get("requirements") or ():
            if rid not in known:
                raise ValueError(f"research.question_requirements names {rid!r}, which is no recorded requirement")
            if result[rid]["question"] is None:
                result[rid] = {"question": n, "owner": slugs[n - 1]}
    return result


def unassigned(mapping: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Ids of the rows that map to no question, in mapping order."""
    return [rid for rid, m in mapping.items() if m.get("question") is None]


def coverage_block(
    rows: Sequence[Mapping[str, str]],
    mapping: Mapping[str, Mapping[str, Any]],
    slugs: Sequence[str] = (),
) -> str:
    """The `## Requirement coverage` markdown: one line per row,
    `- <id> | <revision id> | question <n> | <owner slug> | finding: pending | <gap>`.

    `slugs` fills an owner the map left empty for a numbered question. A row with no question ends
    `gap: no question`; a mapped row's gap is `none`."""
    lines = [COVERAGE_HEADING, ""]
    for r in rows:
        m = mapping.get(r["id"]) or {}
        n = m.get("question")
        owner = m.get("owner") or (slugs[n - 1] if n and n <= len(slugs) else None)
        lines.append(
            " | ".join((
                f"- {r['id']}",
                r.get("revision_id") or "-",
                f"question {n}" if n else "question -",
                owner or "-",
                "finding: pending",
                "gap: none" if n else NO_QUESTION_GAP,
            ))
        )
    return "\n".join(lines) + "\n"
