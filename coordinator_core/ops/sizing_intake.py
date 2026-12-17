"""
coordinator_core.ops.sizing_intake -- JSON-RPC "sizing.intake_mint".

Answers "what is the EM's intake surface for the newest PM ask": a draft sizing-object
seeded with the session's newest recorded PM turn only, plus an optional EM brief under
`em_analysis.em_brief` (see `sizing_intake_contract`). The returned `submit` line fires the
run through engine-ask's `{sizing}` arm.

Negative spec:
  - Does NOT scan `state/sizings/`; the mint-twice guard is the session's
    `sized_through_turn` mark, so cost does not grow with the corpus.
  - Does NOT spawn a process (no git).
  - Does NOT block on a missing or blank brief.
  - Does NOT judge research: an ask naming "sources X+Y" seeds only `research.sources` (with a
    placeholder `value_class` that the schema requires); no other research field.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Optional

import yaml

from coordinator_core.frontmatter.schema_validate import (
    format_validation_errors,
    validate_frontmatter,
)
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops import _research_contract as rc
from coordinator_core.ops import baton_pm_turns
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.ops.sizing_intake_contract import (
    EM_BRIEF_KEY,
    intake_record,
    relayed_intake_record,
)
from coordinator_core.ops.sizing_verbatim_citation import dump_sizing
from coordinator_core.session import output_tree_layout
from coordinator_core.session.record_homes import home_dir
from coordinator_core.session_baton import store

_SIZING_SCHEMA_PATH: Path = (
    Path(__file__).parent.parent / "frontmatter" / "schemas" / "sizing-object.schema.json"
)
_SLUG_MAX = 60


_SOURCE_ALT = "|".join(rc.SOURCES)
_SOURCES_NAMED = re.compile(
    rf"\bsources?\b\s*[:=]?\s*((?:{_SOURCE_ALT})(?:\s*(?:\+|,|/|&|\band\b)\s*(?:{_SOURCE_ALT}))*)\b",
    re.IGNORECASE,
)
_SOURCE_SPLIT = re.compile(rf"\b({_SOURCE_ALT})\b", re.IGNORECASE)
_NAMED_SOURCES_VALUE_CLASS = "corpus"


def named_sources(text: str) -> list[str]:
    """Every research source the ask text names after the word `sources` ("sources repo+web"), in order, deduplicated; [] when it names none."""
    found: list[str] = []
    for match in _SOURCES_NAMED.finditer(text or ""):
        for token in _SOURCE_SPLIT.findall(match.group(1)):
            if token.lower() not in found:
                found.append(token.lower())
    return found


_DOC_PATH = r"(?:[\w.\-]+/)*[\w\-][\w.\-]*\.(?:md|rst|txt)"
_DELIVERABLE_NAMED = re.compile(
    rf"\b(?:writes?|updates?|produces?|creates?|adds?|generates?|emits?|saves?|authors?)\b"
    rf"[^\n.;:!?]{{0,40}}?[`'\"(]?(?<![\w/.\-])(?P<first>{_DOC_PATH})\b"
    rf"(?P<rest>(?:[`'\")]?\s*(?:,|\+|&|\band\b)\s*(?:the\s+)?[`'\"(]?{_DOC_PATH}\b)*)",
    re.IGNORECASE,
)
_DOC_PATH_RE = re.compile(rf"(?<![\w/.\-]){_DOC_PATH}\b", re.IGNORECASE)
_NEGATED_VERB = re.compile(r"(?:\b(?:not|never|no|without|avoid|skip|except)|n't)\W+(?:\w+\W+){0,2}$", re.IGNORECASE)


def named_deliverables(text: str) -> list[str]:
    """Every doc file the ask text tells the delivery to write, update or produce ("write DELIVERY.md", "update docs/CHANGELOG.md and README.md"), in order, deduplicated, as repo-relative POSIX paths; [] when it names none. An absolute, parent-escaping or URL path is never one, nor is one whose verb is negated in its clause ("do not write DELIVERY.md")."""
    found: list[str] = []
    text = text or ""
    for match in _DELIVERABLE_NAMED.finditer(text):
        clause = re.split(r"[\n.;:!?]", text[: match.start()])[-1]
        if _NEGATED_VERB.search(clause):
            continue
        span = match.group("first") + match.group("rest")
        for token in [match.group("first"), *_DOC_PATH_RE.findall(match.group("rest"))]:
            path = token.replace("\\", "/")
            while path.startswith("./"):
                path = path[2:]
            if not path or path.startswith("/") or ".." in path.split("/") or "://" in span:
                continue
            if path not in found:
                found.append(path)
    return found


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:_SLUG_MAX].strip("-")


def supersede_stale_session_mints(
    session_id: str, keep_rel: str, repo_root: Path, *, reason: str
) -> tuple[list[str], list[str]]:
    """Supersede the session's own untouched intake drafts other than `keep_rel`.

    Candidates are the sizing paths the session's baton `minted_artifacts` records, never a scan of
    `state/sizings/`. A draft is untouched when it is still an intake mint at `draft` with no `plan` edge;
    anything else, and any path outside the sizings home, is left alone. `reason` ends the note
    ("superseded: <reason> <keep_rel>"). Returns `(superseded_rels, warnings)`; never raises.
    """
    from coordinator_core.ops.sizing_intake_contract import is_intake
    from coordinator_core.ops.sizing_supersede import retire_sizing

    superseded: list[str] = []
    warnings: list[str] = []
    try:
        record = store.read_baton(session_id, str(repo_root))
        recorded = [r for r in (record.get("minted_artifacts") or []) if isinstance(r, str)]
        worktree = main_worktree_root(repo_root)
        prefix = Path(home_dir("", "sizings")).as_posix().strip("/") + "/"
        keep = keep_rel.replace("\\", "/")
        for rel in recorded:
            rel_posix = rel.replace("\\", "/")
            if rel_posix == keep or not rel_posix.startswith(prefix) or not rel_posix.endswith(".yaml"):
                continue
            path = worktree / rel_posix
            try:
                if not path.is_file():
                    continue
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not is_intake(doc) or doc.get("plan"):
                    continue
                state = retire_sizing(
                    path, "superseded", f"superseded: {reason} {keep}", repo_root, frozenset({"draft"})
                )
                if state["applied"]:
                    superseded.append(rel_posix)
            except Exception as exc:  # noqa: BLE001 -- one stale mint never blocks the others or the caller
                warnings.append(f"could not supersede {rel_posix}: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"stale-mint supersede skipped: {type(exc).__name__}: {exc}")
    return superseded, warnings


@register_op("sizing.intake_mint")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "sizing.intake_mint" handler.

    Params: name (str, required slug source), em_brief (str, optional), session_id (str,
    optional), source ("relayed" forces relayed provenance), sender and relayed_text (str,
    optional, carried on a relayed sizing). With source "relayed" or no recorded PM turn the
    sizing is relayed: no pm_verbatims row, turn None, no sized mark. Otherwise the newest PM
    turn seeds it. Returns exit_code 0 with applied, sizing_path (repo-relative), turn,
    provenance, submit; exit_code 1 with error on: no name, a turn already at or behind the
    session's sized_through_turn mark, an existing target path, or a schema failure.
    """
    if repo_root is None:
        return _err("sizing.intake_mint: repo_root is required")
    slug = _slug(str(params.get("name") or ""))
    if not slug:
        return _err("missing required param: name")
    em_brief = params.get("em_brief")
    if em_brief is not None and not isinstance(em_brief, str):
        return _err("em_brief must be a string")

    cwd = str(repo_root)
    sid = params.get("session_id") or resolve_current_session_id(Path(cwd))
    if not sid:
        return _err("no resolvable session id")

    source = params.get("source")
    sender = params.get("sender")
    relayed_text = params.get("relayed_text")
    for key, val in (("source", source), ("sender", sender), ("relayed_text", relayed_text)):
        if val is not None and not isinstance(val, str):
            return _err(f"{key} must be a string")

    turn = None
    if source != "relayed":
        newest = baton_pm_turns.recent_window(session_id=sid, cwd=cwd, after_turn=-1)[:1]
        if newest:
            turn = newest[0]
            mark = store.read_baton(sid, cwd).get("sized_through_turn")
            if isinstance(mark, int) and not isinstance(mark, bool) and turn["turn"] <= mark:
                return _err(f"turn {turn['turn']} is already sized")

    today = date.today().isoformat()
    if turn is None:
        text = (relayed_text or "").strip() or (em_brief or "").strip() or slug
        record = relayed_intake_record(name=slug, text=text, sender=sender or "", today=today)
    else:
        record = intake_record(name=slug, turn=turn, today=today)
    sources = named_sources(record["intent"])
    if sources:
        record["research"] = {"value_class": _NAMED_SOURCES_VALUE_CLASS, "sources": sources}
    deliverables = named_deliverables(record["intent"])
    if deliverables:
        record["writes"] = deliverables
    if em_brief and em_brief.strip():
        record["em_analysis"][EM_BRIEF_KEY] = em_brief.strip()
    errors = validate_frontmatter(record, _SIZING_SCHEMA_PATH)
    if errors:
        return _err(f"intake record failed schema validation: {format_validation_errors(errors)}")

    worktree = main_worktree_root(repo_root)
    rel = output_tree_layout.write_rel(Path(home_dir('', 'sizings')).as_posix(), f"{today}-{slug}.yaml")
    target = worktree / rel
    if target.exists():
        return _err(f"sizing already exists: {rel}")
    target.parent.mkdir(parents=True, exist_ok=True)
    text = dump_sizing(record)

    def mutate(old_text: str) -> str:
        if old_text:
            raise MutateAbort(f"sizing already exists: {rel}")
        return text

    try:
        locked_rmw(target, mutate, repo_root=repo_root, missing_ok=True)
    except LockTimeout as exc:
        return _err(f"timed out waiting for file lock on {rel}: {exc}")
    except MutateAbort as exc:
        return _err(str(exc.args[0]) if exc.args else "intake mint aborted")

    if turn is not None:
        baton_pm_turns.mark_sized_through(turn["turn"], session_id=sid, cwd=cwd)
    superseded, warnings = supersede_stale_session_mints(
        sid, rel, repo_root, reason="newer intake mint"
    )
    try:
        store.merge_baton(sid, cwd, minted_artifacts=[rel])
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"mint not recorded in baton: {type(exc).__name__}: {exc}")
    extra: dict = {}
    if superseded:
        extra["superseded"] = superseded
    if warnings:
        extra["warnings"] = warnings
    return {
        **extra,
        "exit_code": 0,
        "applied": True,
        "sizing_path": rel,
        "turn": turn["turn"] if turn is not None else None,
        "provenance": "pm-verbatim" if turn is not None else "relayed",
        "submit": (
            'Workflow({name: "coordinator:engine-ask", '
            f'args: {{sizing: "{rel}"}}}})'
        ),
    }
