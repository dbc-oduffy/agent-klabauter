"""Split a research/build sizing into a research evidence contract and a build contract.

The gate mints the pair as `ask_fanout` siblings: research `ready`, build `after` the research run.

Negative-spec: pure; reads and writes no file, spawns no process, mutates neither input.
"""

from __future__ import annotations

import copy
import posixpath
import re
from typing import Mapping, Optional, Sequence

from coordinator_core.ops._research_contract import SPIKE_CLASS
from coordinator_core.ops.dispatch_emit.design_conformance import ANCHOR_PREFIX as DESIGN_ANCHOR_PREFIX
from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER
from coordinator_core.sizing_route_table import _BASE_ROUTE_BY_TSHIRT

# Sizing-local register ID credited when the reserved child's evidence is verified.
RESEARCH_EVIDENCE_ROW_ID = "research-evidence"

_NOTEBOOKLM = "notebooklm"
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2})-\d{2}-")


def is_research_report(path: object) -> bool:
    """True for a Markdown file under `docs/research/`, compared as a normalised repo-relative POSIX
    path: a backslash spelling counts, a `..` escape does not."""
    norm = posixpath.normpath(str(path).strip().replace("\\", "/"))
    return norm.startswith("docs/research/") and norm.endswith(".md")


def research_answered_row_ids(sizing: Mapping) -> frozenset[str]:
    """Register row ids a research close settles: those named in `research.question_requirements`, or
    the only non-EM-context row of a sizing with questions and no mapping, plus every EM-context row of a sizing whose
    research has questions or a mapping. An EM-context row owes no delivery of its own.

    Empty for a sizing with no research block, or with a sign of a build: `research.then_build`, or a
    `writes` or `acceptance_rows[].writes` entry that is not a research report."""
    research = sizing.get("research")
    if not (isinstance(research, Mapping) and research) or research.get("then_build") is True:
        return frozenset()
    writes = list(sizing.get("writes") or ())
    for row in sizing.get("acceptance_rows") or ():
        if isinstance(row, Mapping):
            writes.extend(row.get("writes") or ())
    if any(str(w).strip() and not is_research_report(w) for w in writes):
        return frozenset()
    mapping = research.get("question_requirements")
    if not (mapping or research.get("questions")):
        return frozenset()
    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    rows = [r for r in rows or () if isinstance(r, Mapping)]
    context = {str(r.get("id")) for r in rows if _is_em_context_row(r)}
    if mapping:
        answered = {
            str(rid) for entry in mapping if isinstance(entry, Mapping) for rid in entry.get("requirements") or ()
        }
    else:
        owed = [str(r.get("id")) for r in rows if str(r.get("id")) not in context]
        answered = set(owed) if len(owed) == 1 else set()
    return frozenset(answered | context)


def _is_em_context_row(row: Mapping) -> bool:
    """True for a register row holding the EM's context rather than an ask; a design-conformance row never is."""
    return str(row.get("source_text") or "").lstrip().startswith(EM_CONTEXT_MARKER) and not str(
        row.get("anchor") or ""
    ).startswith(DESIGN_ANCHOR_PREFIX)


def split_plan_rel(sizing_rel: str) -> str:
    """Return the plan path `coordinator-doc-new --type plan` mints for a sizing's stem:
    `docs/plans/<YYYY-MM>/<stem>.md`. A stem with no `YYYY-MM-DD-` prefix has no month dir and
    maps to the flat `docs/plans/<stem>.md`."""
    stem = sizing_rel.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.endswith(".yaml"):
        stem = stem[: -len(".yaml")]
    m = _DATE_PREFIX.match(stem)
    return f"docs/plans/{m.group(1)}/{stem}.md" if m else f"docs/plans/{stem}.md"


def split_research_build(
    sizing: Mapping, sizing_rel: str, writes: Sequence[str]
) -> tuple[dict, dict]:
    """Return `(research_sizing_doc, build_sizing_doc)` as deep copies of `sizing`.

    Research carries its own evidence criterion and row. Build keeps the parent criterion and
    register, with `research` removed and `writes` set to the non-empty entries supplied by the gate.
    `sizing_rel` identifies the source of the derived evidence row."""
    research = sizing.get("research")
    if not (isinstance(research, Mapping) and research):
        raise ValueError(f"sizing {sizing_rel}: no research block to split")
    research_doc = copy.deepcopy(dict(sizing))
    research_doc.pop("writes", None)
    research_doc.pop("acceptance_rows", None)
    research_doc["research"].pop("then_build", None)
    criterion = _research_evidence_criterion(research)
    research_doc["intent"] = criterion
    _drop_parent_ask_text(research_doc)
    research_doc["exit_criterion"] = {"statement": criterion, "accepted": None}
    research_doc["requirement_register"] = {
        "sources": [{"doc": sizing_rel, "ref": "research"}],
        "rows": [{
            "id": RESEARCH_EVIDENCE_ROW_ID,
            "source_text": criterion,
            "anchor": "research",
            "surface": "internal",
            "status": "open",
            "claimed_by": [],
        }],
    }
    build_doc = copy.deepcopy(dict(sizing))
    build_doc.pop("research", None)
    build_doc["route"] = _build_route(build_doc)
    kept = [str(w).strip() for w in writes if str(w).strip()]
    if kept:
        build_doc["writes"] = kept
    else:
        build_doc.pop("writes", None)
    for doc in (research_doc, build_doc):
        _drop_ask_parent(doc)
    return research_doc, build_doc


_CRITERION_HEAD = "`coordinator-invoke research.close` records `trail.yaml` for the reserved research child with a `"
_CRITERION_MID = "` containing an answer under each heading "
_CRITERION_CHECK = "Check the recorded trail with `git show <close-sha>:<trail-path>`."
_CRITERION_TAIL = (
    ". In each section add `Evidence: outputs/<file>` for a supporting file included in the close outputs; "
    "list several on one line separated by commas, as `Evidence: outputs/<file>, outputs/<file>`. "
    + _CRITERION_CHECK
)
# Sizings already written carry this wording; `research_from_criterion` must still read it back.
_SINGLE_PATH_CRITERION_TAIL = (
    ". In each section add `Evidence: outputs/<file>` for a supporting file included in the close outputs. "
    + _CRITERION_CHECK
)
_HEADING_JOIN = "`, `## "


def _evidence_criterion_text(output: str, questions: Sequence[str], tail: str = _CRITERION_TAIL) -> str:
    headings = ", ".join(f"`## {question}`" for question in questions)
    return f"{_CRITERION_HEAD}{output}{_CRITERION_MID}{headings}{tail}"


def _research_evidence_criterion(research: Mapping) -> str:
    output = "verdict.md" if research.get("value_class") == SPIKE_CLASS else "synthesis.md"
    return _evidence_criterion_text(output, research_answer_headings(research))


def research_from_criterion(text: object) -> Optional[dict]:
    """The research stand-in (`value_class`, `questions`) a split child's evidence criterion was built from.

    Inverse of the criterion `split_research_build` writes: None unless `text` is exactly that criterion
    (re-rendering the parsed output name and headings must reproduce it byte for byte)."""
    if not isinstance(text, str) or not text.startswith(_CRITERION_HEAD):
        return None
    tail = next((t for t in (_CRITERION_TAIL, _SINGLE_PATH_CRITERION_TAIL) if text.endswith(t)), None)
    if tail is None:
        return None
    middle = text[len(_CRITERION_HEAD):len(text) - len(tail)]
    output, sep, headings = middle.partition(_CRITERION_MID)
    if not sep or output not in ("verdict.md", "synthesis.md"):
        return None
    if not (headings.startswith("`## ") and headings.endswith("`")):
        return None
    questions = headings[len("`## "):-1].split(_HEADING_JOIN)
    if not all(questions) or _evidence_criterion_text(output, questions, tail) != text:
        return None
    return {"value_class": SPIKE_CLASS if output == "verdict.md" else None, "questions": questions}


def research_answer_headings(research: Mapping) -> tuple[str, ...]:
    """Headings required in the canonical answer for a reserved split child."""
    questions = (" ".join(str(raw).split()) for raw in research.get("questions") or ())
    return tuple(dict.fromkeys(filter(None, questions))) or ("Research answer",)


def _build_route(build_doc: Mapping) -> str:
    """The route its own `estimate.tshirt` sizes the build to, so the sized arm accepts it unedited.
    A missing or unknown tshirt falls back to `plan`."""
    estimate = build_doc.get("estimate")
    tshirt = estimate.get("tshirt") if isinstance(estimate, Mapping) else None
    return _BASE_ROUTE_BY_TSHIRT.get(tshirt, "plan")


_PARENT_ASK_ANALYSIS_KEYS = ("em_brief", "relayed_text", "em_context", "relayed_sender", "em_context_paths")


def _drop_parent_ask_text(doc: dict) -> None:
    """Remove the parent's ask carriers from the research copy (the `em_analysis` ask keys): the research
    child carries only its evidence criterion, so the gate never reads a build ask in it. Top-level
    `pm_verbatims` stay: the PM-verbatim register rows are anchored to them."""
    analysis = doc.get("em_analysis")
    if isinstance(analysis, dict):
        for key in _PARENT_ASK_ANALYSIS_KEYS:
            analysis.pop(key, None)


def _drop_ask_parent(doc: dict) -> None:
    """Remove an inherited `em_analysis.ask_parent` from a split copy: the fan-out stamps the new split
    parent, and refuses a sizing that already carries one."""
    analysis = doc.get("em_analysis")
    if isinstance(analysis, dict):
        analysis.pop("ask_parent", None)


def notebooklm_targets_or_halt(research: Mapping) -> tuple[list[dict], Optional[str]]:
    """Return `(targets, None)` — a notebooklm source never requires pre-existing notebook IDs.

    A research block whose `sources` omit notebooklm, or that already carries notebooklm targets, returns
    its `targets` unchanged. A notebooklm source with no notebooklm target derives one target per
    `questions` entry (de-duplicated, in order), or defaults to one fresh notebook slot `A` so the
    pipeline creates its own notebook via `notebook_create`, `source_add` and `research_start`."""
    targets = [dict(t) for t in research.get("targets") or () if isinstance(t, Mapping)]
    if _NOTEBOOKLM not in (research.get("sources") or ()):
        return targets, None
    if any(t.get("source") == _NOTEBOOKLM and t.get("ref") for t in targets):
        return targets, None
    seen: set[str] = set()
    derived = []
    for q in research.get("questions") or ():
        ref = str(q).strip()
        if ref and ref not in seen:
            seen.add(ref)
            derived.append({"source": _NOTEBOOKLM, "ref": ref})
    if derived:
        return targets + derived, None
    return targets + [{"source": _NOTEBOOKLM, "ref": "A"}], None
