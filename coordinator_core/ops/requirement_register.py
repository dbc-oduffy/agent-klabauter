"""Requirement register: the engine's read model for a sizing's `requirement_register`.

Field names follow DoE's sizing-object schema (rows and rollup are closed) and the judge's
`register_rows` follow DoE's review-stage terminal-judge-result.

Pure functions over text and dicts. No spawn, no schema validation (callers validate), no write
to disk. Every register field name lives here as a constant; no other module spells one.

Import discipline: module scope imports only the stdlib and `coordinator_core.contract.
decision_object`; `yaml` and `frontmatter.primitives` are imported inside functions, because the
`orient_brief` import closure forbids `coordinator_core.ipc` and `coordinator_core.invoke`.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_judgment_point,
)
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import iter_dir_entries, iter_entries, locate

REGISTER_KEY = "requirement_register"
SOURCES_KEY = "sources"
ROWS_KEY = "rows"
UNRELATED_TURNS_KEY = "unrelated_turns"
ROLLUP_KEY = "rollup"
COVERAGE_KEY = "coverage"
PINS_KEY = "pins"
PIN_PREFIX = "sha256:"
REGISTER_PIN_DRIFT_KIND = "register-pin-drift"
REPIN_OP = "plan.repin_register"
PIN_DRIFT_REMEDY = (
    f"if the plan still serves the changed row and its premise-check is clear, run {REPIN_OP}; "
    "else restore the row's source_text, or re-plan against the changed row (claim the "
    "workflow.revise revision row, or re-scaffold after a sizing.record_register "
    "amend/supersede); never hand-edit register_claims.pins"
)

ROW_ID = "id"
ROW_TEXT = "source_text"
ROW_ANCHOR = "anchor"
ROW_SURFACE = "surface"
ROW_STATUS = "status"
ROW_CLAIMED_BY = "claimed_by"
ROW_WIRED = "wired"
ROW_WIRED_EVIDENCE = "wired_evidence"
EVIDENCE_COMMAND = "command"
EVIDENCE_OUTPUT = "output"
ROW_MET_BY = "met_by"
ROW_LAST_PROGRESS_AT = "last_progress_at"
ROW_RULING = "ruling"
ROW_SANDBOX_DISCHARGE = "sandbox_discharge"
SANDBOX_DISCHARGE_KINDS = ("needs_pm", "live_other_box", "external_publish")
RULING_SOURCE = "source"
RULING_QUOTE = "quote"
RULING_REF = "ref"
RULING_ON = "on"
ROW_PROOF_CLASS = "proof_class"
PROOF_POST_LANDING = "post_landing"
ROW_OWED = "owed"
OWED_SHA = "sha"
OWED_RUN_ID = "run_id"
OWED_AT = "at"
ROW_POST_SERVE = "post_serve"
POST_SERVE_VERDICT = "verdict"
POST_SERVE_DISCHARGED = "discharged"
POST_SERVE_REOPENED = "reopened"
POST_SERVE_SHA = "sha"
POST_SERVE_EVIDENCE = "evidence"
POST_SERVE_AT = "at"
ROLLUP_UNCLAIMED = "unclaimed"
ROLLUP_UNWIRED = "unwired"
ROLLUP_COMPUTED_AT = "computed_at"

SURFACES = ("ui", "api", "cli", "internal", "visual")
STATUS_OPEN = "open"
STATUS_PARTIAL = "partial"
STATUS_MET = "met"
STATUS_DEFERRED = "deferred"
STATUS_WAIVED = "waived"
STATUSES = (STATUS_OPEN, STATUS_PARTIAL, STATUS_MET, STATUS_DEFERRED, STATUS_WAIVED)

#: The judge's per-row verdicts (review-stage terminal-judge-result `register_rows`).
JUDGE_ROWS_KEY = "register_rows"
JUDGE_CLAIM = "claim"
JUDGE_OBSERVED_REF = "observed_ref"
JUDGE_RULING_REF = "ruling_ref"
#: Optional judge field: the default-route run showing a producer row's value arriving at its consumer.
JUDGE_CONSUMER_OBSERVED_REF = "consumer_observed_ref"
CLAIM_THIS_PLAN = "this-plan"
CLAIMS = (CLAIM_THIS_PLAN, "other-plan", "unclaimed")
JUDGE_ROW_KEYS = ("id", JUDGE_CLAIM, "status", "wired")
#: Optional judge field: how the row's acceptance evidence was produced. Absent reads production.
JUDGE_EVIDENCE_ENTRY_POINT = "evidence_entry_point"
EVIDENCE_PRODUCTION = "production"
EVIDENCE_HAND_BUILT = "hand-built-fixture"
EVIDENCE_KINDS = (EVIDENCE_PRODUCTION, EVIDENCE_HAND_BUILT)


def wired_evidence(item: Mapping) -> dict[str, str] | None:
    """The consumer command and its output a judge verdict item carries as `{command, observed}`
    (both non-empty strings), as the `{command, output}` a register row records; None when either
    is missing, which demotes a `wired: true` verdict to unwired."""
    command, observed = item.get("command"), item.get("observed")
    if not (isinstance(command, str) and command.strip() and isinstance(observed, str) and observed.strip()):
        return None
    return {EVIDENCE_COMMAND: command, EVIDENCE_OUTPUT: observed}


def is_post_landing(row: Mapping) -> bool:
    """True when the register row's `proof_class` is `post_landing`: it can only be met after the
    landed commit is served, so a run lands with it owed instead of unmet."""
    return isinstance(row, Mapping) and row.get(ROW_PROOF_CLASS) == PROOF_POST_LANDING


STALL_DAYS = 7
_LIST_CAP = 15
_PLAN_HEAD_BYTES = 16384
_STALLED_STATUSES = (STATUS_OPEN, STATUS_PARTIAL)
_STUCK_PLAN_STATUSES = ("approved", "executing")
_CLOSED_SIZING_STATUSES = ("shipped", "declined", "superseded")
_SHIPPED = "shipped"

_REGISTER_LINE_RE = re.compile(rb"(?m)^" + REGISTER_KEY.encode() + rb":")
_TOP_LEVEL_RE = re.compile(r"^\S")


@dataclass(frozen=True)
class Register:
    """A sizing's parsed register: `rows` are the raw row mappings, `rollup` as stored."""

    rows: list[dict[str, Any]]
    rollup: Optional[dict[str, Any]] = None
    #: The whole register mapping, so a write-back keeps `sources` and key order.
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JudgeEvidence:
    """The human's words for one plan: claimed rows verbatim, PM quotes, row rulings."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    pm_words: list[tuple[str, str]] = field(default_factory=list)
    rulings: list[tuple[str, str, str]] = field(default_factory=list)
    uncovered_turns: list[tuple[int, str]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.rows or self.pm_words or self.rulings or self.uncovered_turns)


@dataclass(frozen=True)
class StallReport:
    """What has stopped moving: stale rows, stuck plans, unclaimed rows (display lines)."""

    stale_rows: list[str] = field(default_factory=list)
    stuck_plans: list[str] = field(default_factory=list)
    unclaimed_rows: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.stale_rows or self.stuck_plans or self.unclaimed_rows)

    @property
    def routing_actions(self) -> dict[str, str]:
        """One runnable action per non-empty bucket, keyed by bucket field name."""
        actions: dict[str, str] = {}
        if self.stale_rows:
            actions["stale_rows"] = (
                "resume the claiming plan, or sizing.record_register to defer or waive the row"
            )
        if self.stuck_plans:
            actions["stuck_plans"] = "resume the plan, or supersede it"
        if self.unclaimed_rows:
            sizing = self.unclaimed_rows[0].split(" row ", 1)[0]
            actions["unclaimed_rows"] = (
                f"Workflow coordinator:engine-ask {sizing}; "
                "or sizing.decline / sizing.record_register to close a row nobody will plan"
            )
        return actions


_str_loader_cache: list[Any] = []


def _loader() -> Any:
    """A safe loader that leaves ISO timestamps as strings, so a round-trip keeps their text.

    Based on libyaml's `CSafeLoader` when `yaml.__with_libyaml__` holds, else `yaml.SafeLoader`
    (read at first call, then cached); the timestamp resolver table is Python-side on both bases.
    """
    if not _str_loader_cache:
        import yaml

        base = (
            yaml.CSafeLoader
            if getattr(yaml, "__with_libyaml__", False) and hasattr(yaml, "CSafeLoader")
            else yaml.SafeLoader
        )

        class _StrLoader(base):
            pass

        _StrLoader.yaml_implicit_resolvers = {
            ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
            for ch, resolvers in base.yaml_implicit_resolvers.items()
        }
        _str_loader_cache.append(_StrLoader)
    return _str_loader_cache[0]


def _load(text: str) -> Any:
    import yaml

    return yaml.load(text, Loader=_loader())  # noqa: S506 - safe loader subclass


def _block_span(lines: Sequence[str]) -> Optional[tuple[int, int]]:
    """`(start, end)` line indexes of the top-level register block, `end` exclusive and trimmed
    of trailing blank lines; None when the key is absent."""
    prefix = REGISTER_KEY + ":"
    start = next((i for i, ln in enumerate(lines) if ln.startswith(prefix)), None)
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if _TOP_LEVEL_RE.match(lines[i]):
            end = i
            break
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return start, end


def has_register_key(data: bytes) -> bool:
    """Byte-level pre-filter: does this sizing carry a top-level `requirement_register:` line."""
    return _REGISTER_LINE_RE.search(data) is not None


def _parse_register(mapping: Any) -> Optional[Register]:
    if not isinstance(mapping, Mapping):
        return None
    rows = mapping.get(ROWS_KEY)
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get(ROW_ID) for r in rows):
        return None
    rollup = mapping.get(ROLLUP_KEY)
    return Register(rows=rows, rollup=rollup if isinstance(rollup, dict) else None, raw=dict(mapping))


def read_register(sizing_text: str) -> Optional[Register]:
    """The sizing's register, or None when absent or malformed. Never raises."""
    try:
        lines = sizing_text.replace("\r\n", "\n").split("\n")
        span = _block_span(lines)
        if span is None:
            return None
        parsed = _load("\n".join(lines[span[0]:span[1]]) + "\n")
        return _parse_register(parsed.get(REGISTER_KEY) if isinstance(parsed, dict) else None)
    except Exception:  # noqa: BLE001 - tolerant reader: malformed means "no register"
        return None


def _plan_key(path: Any) -> str:
    return str(path or "").replace("\\", "/").removeprefix("./")


def claimants(row: Mapping[str, Any]) -> list[str]:
    """The plan paths claiming `row`; empty when unclaimed."""
    claimed = row.get(ROW_CLAIMED_BY)
    return [_plan_key(p) for p in claimed if p] if isinstance(claimed, list) else []


def claimed_rows(
    register: Register, plan_path: str, extra_ids: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    """Rows whose `claimed_by` lists `plan_path` (a repo-relative docs/plans path), plus the rows
    whose id is in `extra_ids` (the plan's own `register_claims.rows`)."""
    key = _plan_key(plan_path)
    if not key:
        return []
    extra = {str(i) for i in extra_ids}
    return [r for r in register.rows if key in claimants(r) or str(r.get(ROW_ID)) in extra]


def plan_claims(plan_fm_text: str) -> tuple[Optional[str], frozenset[str]]:
    """`(register_sizing_rel, row_ids)` from a plan's `register_claims`; `(None, frozenset())`
    when the plan carries none or its frontmatter does not parse."""
    try:
        fm = _load(plan_fm_text)
    except Exception:  # noqa: BLE001 - tolerant reader
        return None, frozenset()
    claims = fm.get("register_claims") if isinstance(fm, Mapping) else None
    if not isinstance(claims, Mapping):
        return None, frozenset()
    sizing = claims.get("sizing")
    rows = claims.get(ROWS_KEY)
    ids = frozenset(str(i) for i in rows) if isinstance(rows, list) else frozenset()
    return (_plan_key(sizing) if isinstance(sizing, str) and sizing else None), ids


def row_pin(text: Any) -> str:
    """`sha256:<hex>` over the whitespace-normalised row text."""
    return PIN_PREFIX + hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def register_pins(register: Register, ids: Sequence[Any]) -> dict[str, str]:
    """`{id: row_pin(source_text)}` for the named ids present in `register`, in `ids` order."""
    by_id = {str(r.get(ROW_ID)): r for r in register.rows}
    return {
        str(i): row_pin(by_id[str(i)].get(ROW_TEXT, ""))
        for i in ids if str(i) in by_id
    }


def plan_pins(plan_fm_text: str) -> dict[str, str]:
    """`register_claims.pins` from a plan's frontmatter; `{}` when absent or malformed."""
    try:
        fm = _load(plan_fm_text)
    except Exception:  # noqa: BLE001 - tolerant reader
        return {}
    claims = fm.get("register_claims") if isinstance(fm, Mapping) else None
    pins = claims.get(PINS_KEY) if isinstance(claims, Mapping) else None
    if not isinstance(pins, Mapping):
        return {}
    return {str(k): v if isinstance(v, str) else str(v) for k, v in pins.items()}


def pin_drift(register: Register, pins: Mapping[str, str]) -> list[dict[str, Any]]:
    """Rows whose current text no longer matches their pin, in `pins` order.

    Takes a `Register` and a plain id-to-pin mapping and knows nothing about plans, so any pin
    source can call it. One `{"id", "pinned", "current"}` per drifted pin: `current` is None
    when the row is gone. A pin that is not `sha256:<64 hex>` is drift. Unpinned rows are
    ignored.
    """
    by_id = {str(r.get(ROW_ID)): r for r in register.rows}
    drift: list[dict[str, Any]] = []
    for rid, pinned in pins.items():
        row = by_id.get(str(rid))
        current = row_pin(row.get(ROW_TEXT, "")) if row is not None else None
        if pinned != current:
            drift.append({"id": str(rid), "pinned": pinned, "current": current})
    return drift


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _sub_block_end(lines: list[str], start: int, limit: int) -> int:
    """Index after the deeper-indented continuation of the key line at `start`, within `limit`."""
    base = _indent_of(lines[start])
    end = start + 1
    for i in range(start + 1, limit):
        body = lines[i].strip()
        if body and _indent_of(lines[i]) <= base and not (
            _indent_of(lines[i]) == base and body.startswith("- ")
        ):
            break
        if body:
            end = i + 1
    return end


def _claim_frontmatter(plan_text: str) -> tuple[str, str, str, Mapping[str, Any]]:
    import yaml

    lines = plan_text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise ValueError("plan has no frontmatter")
    fm_end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    if fm_end is None:
        raise ValueError("plan frontmatter is not closed")
    fm_text = "".join(lines[1:fm_end])
    header = yaml.safe_load(fm_text)
    claims = header.get("register_claims") if isinstance(header, Mapping) else None
    if not isinstance(claims, Mapping):
        raise ValueError("plan has no register_claims")
    return lines[0], fm_text, "".join(lines[fm_end:]), claims


def _set_claim_field(fm_text: str, field: str, value: Any) -> str:
    """Edit a direct claim field by its YAML source marks, leaving neighboring fields intact."""
    import json

    import yaml

    header = yaml.compose(fm_text, Loader=yaml.SafeLoader)
    claim_pair = next(
        ((key, node) for key, node in reversed(header.value) if key.value == "register_claims"),
        None,
    )
    if claim_pair is None:
        raise ValueError("register_claims is not a direct mapping")
    claims_key, claims = claim_pair
    if not isinstance(claims, yaml.MappingNode) or claims.start_mark.index < claims_key.end_mark.index:
        raise ValueError("register_claims is not a direct mapping")
    fields = {key.value: (key, node) for key, node in claims.value if isinstance(key, yaml.ScalarNode)}
    if ROWS_KEY not in fields:
        raise ValueError("register_claims carries no rows key")

    def value_end(node):
        # A block collection's end mark points at the next key, beyond any intervening comments.
        while isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style:
            node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
        return node.end_mark.index

    rendered = json.dumps(value, ensure_ascii=False)
    if field not in fields:
        rows_key, rows = fields[ROWS_KEY]
        at = value_end(rows)
        if claims.flow_style:
            return fm_text[:at] + f", {field}: {rendered}" + fm_text[at:]
        at = fm_text.index("\n", at) + 1
        nl = "\r\n" if fm_text[at - 2:at] == "\r\n" else "\n"
        indent = " " * rows_key.start_mark.column
        return fm_text[:at] + f"{indent}{field}: {rendered}{nl}" + fm_text[at:]

    key, node = fields[field]
    start = node.start_mark.index
    key_end = key.end_mark.index
    if start < key_end:
        raise ValueError(f"register_claims.{field} is not a direct value")
    end = value_end(node)
    separator = re.match(r"[ \t]*:", fm_text[key_end:start])
    if separator:
        after_colon = key_end + separator.end()
        gap = fm_text[after_colon:start]
        if start == end or ("\n" in gap and not gap.strip()):
            start = after_colon
            rendered = " " + rendered
        elif node.start_mark.column <= key.start_mark.column:
            rendered = "  " + rendered  # An indentless list can become an indented flow value.
    return fm_text[:start] + rendered + fm_text[end:]


def repin_plan_text(plan_text: str, register: Register) -> tuple[str, list[dict[str, Any]]]:
    """Recompute only `register_claims.pins` and return the changed pin entries.

    Insert the field after `rows` when absent. Return the original text if already pinned.
    Raise ValueError naming any claimed ids absent from the register.
    """
    head, fm_text, tail, claims = _claim_frontmatter(plan_text)
    ids = [str(i) for i in (claims.get(ROWS_KEY) or [])]
    by_id = {str(r.get(ROW_ID)): r for r in register.rows}
    gone = [i for i in ids if i not in by_id]
    if gone:
        raise ValueError(f"claimed rows absent from the register: {', '.join(gone)}")
    new_pins = register_pins(register, ids)
    old_pins = plan_pins(fm_text)
    if old_pins == new_pins and PINS_KEY in claims:
        return plan_text, []
    changed = [
        {"id": i, "pinned": old_pins.get(i), "current": new_pins[i]}
        for i in ids if old_pins.get(i) != new_pins[i]
    ]
    return head + _set_claim_field(fm_text, PINS_KEY, new_pins) + tail, changed


def claim_rows_plan_text(
    plan_text: str, register: Register, *, row_ids: Optional[Sequence[str]] = None,
) -> tuple[str, list[str]]:
    """Append omitted register rows, or the given ids, and return the text and appended ids.

    An explicit selection pins all claimed rows. Automatic reconciliation updates pins when
    present. Both forms preserve the original text when there are no ids to append.
    """
    head, fm_text, tail, claims = _claim_frontmatter(plan_text)
    if not isinstance(claims.get(ROWS_KEY), list):
        raise ValueError("plan has no register_claims.rows")
    ids = [str(i) for i in claims[ROWS_KEY]]
    current = set(ids)
    added = (
        [str(r[ROW_ID]) for r in register.rows if str(r[ROW_ID]) not in current]
        if row_ids is None else list(row_ids)
    )
    if not added:
        return plan_text, []
    text = head + _set_claim_field(fm_text, ROWS_KEY, [*ids, *added]) + tail
    if row_ids is not None or PINS_KEY in claims:
        text, _ = repin_plan_text(text, register)
    return text, added


def pin_drift_reason(drift: Sequence[Mapping[str, Any]]) -> str:
    """The refusal text for the first drifted pin in `drift`."""
    return (
        f"register row {drift[0]['id']}: source_text changed since the plan pinned it; "
        + PIN_DRIFT_REMEDY
    )


def plan_pin_drift(plan_fm_text: str, repo_root: Path) -> list[dict[str, Any]]:
    """`pin_drift` for a plan's own `register_claims`; `[]` when the plan has no pins, or the
    sizing is unreadable or carries no register."""
    sizing_rel, _ = plan_claims(plan_fm_text)
    pins = plan_pins(plan_fm_text)
    if not sizing_rel or not pins:
        return []
    path = _sizing_path(Path(repo_root), sizing_rel)
    if path is None:
        return []
    try:
        register = read_register(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []
    return pin_drift(register, pins) if register is not None else []


def blocking_unclaimed(register: Register, claimed_ids: Sequence[Any]) -> Optional[str]:
    """Id of the first row outside `claimed_ids` that still owes work: not met and wired, not
    deferred or waived with a ruling, and listed in no plan's `claimed_by`. None when none does."""
    claimed = {str(i) for i in claimed_ids}
    for row in register.rows:
        if str(row.get(ROW_ID)) not in claimed and _owes_unclaimed_work(row):
            return str(row.get(ROW_ID))
    return None


def unclaimed_ids(
    rows: Sequence[Mapping[str, Any]], claimed: Iterable[Any], exclude: Iterable[Any] = ()
) -> list[str]:
    """Ids of `rows` (register order) in neither `claimed` nor `exclude`. Every row counts, met
    ones included; a row with no id is skipped."""
    skip = {str(i) for i in claimed} | {str(i) for i in exclude}
    out: list[str] = []
    for row in rows:
        rid = row.get(ROW_ID)
        if rid is None or str(rid) in skip:
            continue
        out.append(str(rid))
    return out


_NON_CLAIMING_DISPOSITIONS = frozenset({"wont_do", "backlogged", "spun_off"})


def spine_claimants(spine_rows: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """`{register id: [spine row ids claiming it]}` from each row's `register_rows`. A row
    dispositioned wont_do/backlogged/spun_off claims nothing."""
    out: dict[str, list[str]] = {}
    for srow in spine_rows:
        if not isinstance(srow, Mapping) or srow.get("disposition") in _NON_CLAIMING_DISPOSITIONS:
            continue
        ids = srow.get("register_rows")
        if not isinstance(ids, (list, tuple)):
            continue
        for rid in ids:
            owners = out.setdefault(str(rid), [])
            sid = str(srow.get("id", ""))
            if sid not in owners:
                owners.append(sid)
    return out


def spine_unclaimed_ids(
    register_rows: Sequence[Mapping[str, Any]],
    spine_rows: Iterable[Mapping[str, Any]],
    exclude: Iterable[Any] = (),
) -> list[str]:
    """Register-row ids no live spine row claims, outside `exclude`."""
    return unclaimed_ids(register_rows, spine_claimants(spine_rows).keys(), exclude)


def _owes_unclaimed_work(row: Mapping[str, Any]) -> bool:
    """True for a claimant-less row that is not met-and-wired and not deferred/waived with a ruling."""
    if claimants(row):
        return False
    status = row.get(ROW_STATUS)
    if status == STATUS_MET and row.get(ROW_WIRED) is True:
        return False
    if status in (STATUS_DEFERRED, STATUS_WAIVED) and not pm_obligation(row.get(ROW_ANCHOR)) and not _unruled(row):
        return False
    return True


def register_tally(register: Register, claimed_ids: Sequence[Any]) -> dict[str, int]:
    """`{unclaimed, open, partial, unwired}` for a plan claiming `claimed_ids`.

    `open`/`partial` count claimed rows by status; `unwired` counts claimed rows that are met
    but not `wired: true`; `unclaimed` counts the rows `blocking_unclaimed` would name. This is
    deliberately NOT `rollup()`'s `unclaimed`, which counts every claimant-less row, met ones
    included.
    """
    claimed = {str(i) for i in claimed_ids}
    tally = {"unclaimed": 0, STATUS_OPEN: 0, STATUS_PARTIAL: 0, "unwired": 0}
    for row in register.rows:
        if str(row.get(ROW_ID)) not in claimed:
            tally["unclaimed"] += _owes_unclaimed_work(row)
            continue
        status = row.get(ROW_STATUS)
        if status == STATUS_OPEN or status == STATUS_PARTIAL:
            tally[status] += 1
        elif status == STATUS_MET and row.get(ROW_WIRED) is not True:
            tally["unwired"] += 1
    return tally


def register_owed(tally: Mapping[str, Any]) -> dict[str, int]:
    """The non-zero work-owing counts of a `register_tally`; empty means the register is settled."""
    return {k: tally[k] for k in ("unclaimed", STATUS_OPEN, STATUS_PARTIAL, "unwired") if tally.get(k)}


def plan_register_tally(plan_fm_text: str, repo_root: Path) -> Optional[dict[str, Any]]:
    """`{"sizing": <cited path as written>, **register_tally}` for a plan's `register_claims`;
    None when the plan carries none, the sizing does not resolve (live, then archive), or it has
    no register. Pure file reads."""
    from coordinator_core.ops._sizing_citation import resolve_sizing_citation

    sizing_rel, ids = plan_claims(plan_fm_text)
    if not sizing_rel:
        return None
    path = resolve_sizing_citation(repo_root, sizing_rel)
    if path is None:
        return None
    try:
        register = read_register(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if register is None:
        return None
    return {"sizing": sizing_rel, **register_tally(register, ids)}


def rollup(rows: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """Per-status counts, unclaimed and unwired counts, coverage and the computation time; an
    unrecognised status counts as open."""
    counts: dict[str, Any] = {s: 0 for s in STATUSES}
    for row in rows:
        status = row.get(ROW_STATUS)
        counts[status if status in counts else STATUS_OPEN] += 1
    counts[ROLLUP_UNCLAIMED] = sum(1 for r in rows if not claimants(r))
    counts[ROLLUP_UNWIRED] = sum(
        1 for r in rows if r.get(ROW_STATUS) == STATUS_MET and r.get(ROW_WIRED) is not True
    )
    counts[COVERAGE_KEY] = {"met": counts[STATUS_MET], "total": len(rows)}
    counts[ROLLUP_COMPUTED_AT] = _iso_utc(now)
    return counts


def pm_obligation(anchor: object) -> bool:
    """Anchors assigned when a run binds its original ask or captures an explicit PM turn."""
    from coordinator_core.ops.method_step import split_anchor

    origin, _ = split_anchor(anchor)
    return origin in ("ask", "pm_verbatims") or re.fullmatch(r"pm_verbatims turn [0-9]+", origin) is not None


PM_DISPOSITION_REASON = "original ask remains owed; the register ruling does not authenticate a PM scope change"


def _unruled(row: Mapping[str, Any]) -> bool:
    ruling = row.get(ROW_RULING)
    return row.get(ROW_STATUS) in (STATUS_DEFERRED, STATUS_WAIVED) and not (
        isinstance(ruling, Mapping) and ruling
    )


def _row_block(row: Mapping[str, Any]) -> Optional[str]:
    """Why this row blocks shipping, or None when it does not."""
    rid, surface = row.get(ROW_ID), row.get(ROW_SURFACE)
    status = row.get(ROW_STATUS)
    label = f"row {rid} ({surface})"
    if status in (STATUS_DEFERRED, STATUS_WAIVED):
        if pm_obligation(row.get(ROW_ANCHOR)):
            return f"{label}: {PM_DISPOSITION_REASON}"
        if _unruled(row):
            return f"{label} is {status} without a recorded ruling"
        return None
    if status == STATUS_MET:
        if row.get(ROW_WIRED) is not True:
            return f"{label} is met but not wired from its {surface} surface"
        return None
    if status == STATUS_PARTIAL:
        return f"{label} is partial"
    return f"{label} is open"


def ship_refusal(register: Register) -> Optional[str]:
    """Names the first row that stops the sizing shipping, or None when it is shippable."""
    if not register.rows:
        return f"{REGISTER_KEY} has no rows"
    for row in register.rows:
        reason = _row_block(row)
        if reason:
            return reason
    return None


def ship_text(sizing_text: str) -> tuple[Optional[str], Optional[str]]:
    """`(new_text, None)` when the register is shippable, `(None, refusal)` when not, and
    `(None, None)` for a sizing with no register (this module has no say over it)."""
    register = read_register(sizing_text)
    if register is None:
        return None, None
    refusal = ship_refusal(register)
    if refusal:
        return None, refusal
    from coordinator_core.frontmatter.primitives import replace_fm_field

    return replace_fm_field(sizing_text, "status", _SHIPPED), None


def open_register_rows(repo_root: Path, sizing_rel: str) -> list[dict[str, Any]]:
    """`{id, status, reason}` for every register row of the sizing that `ship_refusal` would
    refuse on (`_row_block`); empty when the sizing has no register or every row is settled.
    Reads the effective sizing; raises `SizingFireRefused` when the sizing does not resolve."""
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing_effective

    doc = load_sizing_effective(Path(repo_root), sizing_rel)
    register = _parse_register(doc.get(REGISTER_KEY))
    if register is None:
        return []
    owed: list[dict[str, Any]] = []
    for row in register.rows:
        reason = _row_block(row)
        if reason:
            owed.append({"id": row.get(ROW_ID), "status": row.get(ROW_STATUS), "reason": reason})
    return owed


def _iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_CLAIM_PATH_RE = re.compile(r"^docs/plans/.+\.md$")


def _claim_key(plan_path: Any, sizing_text: str) -> str:
    """The `claimed_by` entry for `plan_path`: itself when a docs/plans path (the sizing schema's
    only accepted shape), else the sizing's own `plan:` edge when that is one, else "" (no claim
    is written; a run with no docs/plans plan, such as an XS spine under state/warp)."""
    key = _plan_key(plan_path)
    if _CLAIM_PATH_RE.match(key):
        return key
    edge = _plan_key(_fm_scalar(sizing_text, "plan"))
    return edge if _CLAIM_PATH_RE.match(edge) else ""


def apply_verdicts(
    sizing_text: str,
    judge_rows: Sequence[Mapping[str, Any]],
    plan_path: str,
    sha: str,
    now: datetime,
    claim_ids: Sequence[Any] = (),
) -> str:
    """The sizing text after a terminal commit: judged rows claimed by `plan_path` get wired,
    status (met when judged met and wired, else partial when either holds), a `<plan>@<sha>`
    entry in met_by (only when met and wired) and last_progress_at; the rollup is recomputed.
    Only the register block is replaced, keeping `sources`. `deferred`/`waived` rows are never
    touched. A verdict whose `evidence_entry_point` is `hand-built-fixture` never counts as met:
    it lands partial with no met_by entry. `claim_ids` adds the plan's `register_claims.rows` to
    the rows it claims. A sizing with no register is returned unchanged."""
    register = read_register(sizing_text)
    if register is None:
        return sizing_text
    verdicts = {str(j.get("id")): j for j in judge_rows if isinstance(j, Mapping)}
    stamp = _iso_utc(now)
    key = _claim_key(plan_path, sizing_text)
    changed = False
    for row in claimed_rows(register, plan_path, claim_ids):
        verdict = verdicts.get(str(row.get(ROW_ID)))
        if verdict is None or row.get(ROW_STATUS) in (STATUS_DEFERRED, STATUS_WAIVED):
            continue
        met = verdict.get(ROW_STATUS) == STATUS_MET
        evidence = wired_evidence(verdict)
        wired = verdict.get(ROW_WIRED) is True and evidence is not None
        if verdict.get(JUDGE_EVIDENCE_ENTRY_POINT) == EVIDENCE_HAND_BUILT or is_post_landing(row):
            met = False
        ref = f"{_plan_key(plan_path)}@{sha}"
        met_by = [m for m in row.get(ROW_MET_BY) or [] if isinstance(m, str)]
        target = STATUS_MET if met and wired else STATUS_PARTIAL if met or wired else row.get(ROW_STATUS)
        if (
            met and wired and ref in met_by and row.get(ROW_WIRED) is True and row.get(ROW_STATUS) == STATUS_MET
            and (not key or key in claimants(row))
        ):
            continue  # already met at this sha: a repeat bumps no timestamp and writes nothing
        before = copy.deepcopy(dict(row))
        if key and key not in claimants(row):
            row[ROW_CLAIMED_BY] = [*(row.get(ROW_CLAIMED_BY) or []), key]
        row[ROW_WIRED] = wired
        if wired:
            row[ROW_WIRED_EVIDENCE] = evidence
        else:
            row.pop(ROW_WIRED_EVIDENCE, None)
        if met and wired:
            row[ROW_MET_BY] = met_by + ([ref] if ref not in met_by else [])
        row[ROW_STATUS] = target
        if {k: v for k, v in row.items() if k != ROW_LAST_PROGRESS_AT} == {
            k: v for k, v in before.items() if k != ROW_LAST_PROGRESS_AT
        }:
            continue  # nothing but the timestamp would change (a repeat partial verdict): write nothing
        row[ROW_LAST_PROGRESS_AT] = stamp
        changed = True
    if not changed:
        return sizing_text
    return write_register_text(
        sizing_text, {**register.raw, ROWS_KEY: register.rows}, now
    )


def unreconciled_rows(
    register: Optional[Register], ledger_met_ids: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    """`{id, status, reason, claimed_by, ledger_met}` for every row `ship_refusal` would refuse on,
    claimed or not; `ledger_met` is True when the ledger judged the row met yet it still blocks
    (unwired, or hand-built evidence). Empty when `register` is None or every row is settled."""
    if register is None:
        return []
    met = {str(i) for i in ledger_met_ids}
    owed: list[dict[str, Any]] = []
    for row in register.rows:
        reason = _row_block(row)
        if reason:
            owed.append({
                ROW_ID: row.get(ROW_ID), ROW_STATUS: row.get(ROW_STATUS), "reason": reason,
                ROW_CLAIMED_BY: claimants(row), "ledger_met": str(row.get(ROW_ID)) in met,
            })
    return owed


def reconcile_open_rows(
    sizing_text: str,
    judge_rows: Sequence[Mapping[str, Any]],
    plan_path: str,
    sha: str,
    now: datetime,
    claim_ids: Sequence[Any] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """`(new_text, unreconciled)`: `apply_verdicts` widened to every open/partial/unwired row of the
    sizing the ledger judged `met`, whoever claims it (`claimed_by` [], or an earlier run's), so a
    delivered row is stamped met, wired and `<plan>@<sha>` instead of staying open. `unreconciled`
    is `unreconciled_rows` of the result: the rows still refusing a ship, named for a closure
    verdict rather than skipped. A sizing with no register returns `(sizing_text, [])`."""
    register = read_register(sizing_text)
    if register is None:
        return sizing_text, []
    met_ids = [
        str(j.get(ROW_ID)) for j in judge_rows
        if isinstance(j, Mapping) and j.get(ROW_STATUS) == STATUS_MET
    ]
    reach = [
        str(row.get(ROW_ID)) for row in register.rows
        if str(row.get(ROW_ID)) in met_ids and _row_block(row)
    ]
    new = apply_verdicts(sizing_text, judge_rows, plan_path, sha, now, [*claim_ids, *reach])
    return new, unreconciled_rows(read_register(new), met_ids)


def write_register_text(sizing_text: str, block: Mapping[str, Any], now: datetime) -> str:
    """`sizing_text` with the top-level register block replaced (appended at EOF when absent).
    The block written is `block` minus its rollup, then the rows, then a rollup recomputed at
    `now`; every byte outside the block is kept, line endings included."""
    return write_register_text_and_body(sizing_text, block, now)[0]


def without_register_block(sizing_text: str) -> str:
    """`sizing_text` minus its top-level register block (all of it when the key is absent)."""
    lines = sizing_text.replace("\r\n", "\n").split("\n")
    span = _block_span(lines)
    return sizing_text if span is None else "\n".join(lines[:span[0]] + lines[span[1]:])


def write_register_text_and_body(
    sizing_text: str, block: Mapping[str, Any], now: datetime
) -> tuple[str, dict[str, Any]]:
    """`(write_register_text(...), body)`: `body` is the register mapping the text carries (rows,
    recomputed rollup, the rest of `block`), so a caller can check it without parsing the text back."""
    import yaml

    nl = "\r\n" if "\r\n" in sizing_text else "\n"
    lines = sizing_text.replace("\r\n", "\n").split("\n")
    rows = block[ROWS_KEY]
    body = {k: v for k, v in block.items() if k not in (ROLLUP_KEY, ROWS_KEY)}
    body[ROWS_KEY] = rows
    body[ROLLUP_KEY] = rollup(rows, now)
    dumped = yaml.dump(
        {REGISTER_KEY: body}, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), sort_keys=False,
        allow_unicode=True, default_flow_style=False, width=1_000_000,
    ).rstrip("\n").split("\n")
    span = _block_span(lines)
    if span is not None:
        return nl.join(lines[:span[0]] + dumped + lines[span[1]:]), body
    if lines and lines[-1] == "":
        return nl.join(lines[:-1] + dumped + [""]), body
    return nl.join(lines + dumped + [""]), body


def load_register_yaml(text: str) -> Any:
    """Parse a bare register block (`{sources, rows[, rollup]}`) with timestamps kept as
    strings. Raises on a YAML error."""
    return _load(text)


def unruled_rows(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ids of deferred or waived rows whose `ruling` is not a non-empty mapping, in order."""
    return [str(r.get(ROW_ID)) for r in rows if _unruled(r)]


def unknown_row_ids(register: Register, ids: Sequence[Any]) -> list[str]:
    """Members of `ids` (stringified) that are not row ids in `register`, deduplicated."""
    known = {str(r.get(ROW_ID)) for r in register.rows}
    out: list[str] = []
    for raw in ids:
        rid = str(raw)
        if rid not in known and rid not in out:
            out.append(rid)
    return out


def _norm(text: Any) -> str:
    return " ".join(str(text).split())


def embedded_turns(doc: Mapping[str, Any]) -> dict[int, str]:
    """Numbered `pm_verbatims` as {turn: normalised text}; turnless verbatims are skipped."""
    out: dict[int, str] = {}
    verbatims = doc.get("pm_verbatims")
    if not isinstance(verbatims, list):
        return out
    for v in verbatims:
        if not isinstance(v, Mapping):
            continue
        turn = v.get("turn")
        if isinstance(turn, int) and not isinstance(turn, bool):
            out[turn] = _norm(v.get("text") or "")
    return out


def _register_block(doc: Mapping[str, Any]) -> Mapping[str, Any]:
    block = doc.get(REGISTER_KEY)
    return block if isinstance(block, Mapping) else {}


def coverage_gaps(doc: Mapping[str, Any]) -> list[int]:
    """Embedded PM turns no register row covers, ascending.

    A turn is covered when a row's whitespace-normalised `source_text` is a substring of the
    turn's normalised text, or a non-empty turn's text is a substring of the row's, or the turn
    is named in `unrelated_turns`. Coverage runs from turns
    to rows only: a row matching no turn is legal.
    """
    return _gaps(doc, None)


def _row_needles(doc: Mapping[str, Any]) -> list[str]:
    rows = _register_block(doc).get(ROWS_KEY)
    return [
        n
        for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, Mapping) and (n := _norm(r.get(ROW_TEXT) or ""))
    ]


# A short turn ("ok") is a substring of nearly any row; reverse containment below that is vacuous.
_MIN_REVERSE_COVER_CHARS = 12


def _gaps(doc: Mapping[str, Any], owed: Optional[set[int]]) -> list[int]:
    """Turns in `owed` (every embedded turn when None) that no row covers and no
    `unrelated_turns` entry names, ascending."""
    turns = embedded_turns(doc)
    if not turns:
        return []
    needles = _row_needles(doc)
    unrelated = _register_block(doc).get(UNRELATED_TURNS_KEY)
    waived = {
        e["turn"]
        for e in (unrelated if isinstance(unrelated, list) else [])
        if isinstance(e, Mapping) and isinstance(e.get("turn"), int)
    }
    return [
        t for t in sorted(turns)
        if (owed is None or t in owed) and t not in waived
        and not any(n in turns[t] or (len(turns[t]) >= _MIN_REVERSE_COVER_CHARS and turns[t] in n) for n in needles)
    ]


def is_sibling_slice(doc: Mapping[str, Any]) -> bool:
    """True when the sizing's `em_analysis.ask_parent` is a non-empty value: it is one slice of a
    split ask and shares the parent's `pm_verbatims` with its siblings."""
    analysis = doc.get("em_analysis")
    return isinstance(analysis, Mapping) and bool(analysis.get("ask_parent"))


def cited_turns(doc: Mapping[str, Any]) -> set[int]:
    """Embedded PM turns the sizing's ask cites: a row's `source_text` is inside the turn, a
    row's `anchor` is `pm_verbatims turn <t>`, or a `pm-verbatim` intent is inside the turn."""
    turns = embedded_turns(doc)
    if not turns:
        return set()
    needles = _row_needles(doc)
    rows = _register_block(doc).get(ROWS_KEY)
    anchors = {
        str(r.get(ROW_ANCHOR)).strip()
        for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, Mapping) and r.get(ROW_ANCHOR)
    }
    intent = _norm(doc.get("intent") or "") if doc.get("intent_source") == "pm-verbatim" else ""
    return {
        t for t, text in turns.items()
        if f"pm_verbatims turn {t}" in anchors
        or any(n in text for n in needles)
        or (intent and intent in text)
    }


def _turn_epochs(doc: Mapping[str, Any]) -> dict[int, float]:
    out: dict[int, float] = {}
    verbatims = doc.get("pm_verbatims")
    for v in verbatims if isinstance(verbatims, list) else []:
        if not isinstance(v, Mapping):
            continue
        turn, ts = v.get("turn"), v.get("ts")
        if not isinstance(turn, int) or isinstance(turn, bool) or not ts:
            continue
        try:
            moment = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        out[turn] = moment.timestamp()
    return out


def uncovered_turns(
    sizing_text: str, *, run_started_at: Optional[float] = None
) -> list[tuple[int, str]]:
    """`(turn, first 80 characters)` for each owed PM turn that no register row covers and
    `unrelated_turns` does not name. Never raises; empty when the sizing embeds no turns or is
    unreadable.

    Write-time coverage (`coverage_gaps`) owes every embedded turn; this run-close read owes only
    the turns the ask cites (`cited_turns`) and, when `run_started_at` (epoch seconds) is given,
    turns timestamped at or after it. A turn with no parseable `ts` is never post-start.
    """
    if "pm_verbatims" not in sizing_text:
        return []
    try:
        doc = _load(sizing_text)
        if not isinstance(doc, Mapping):
            return []
        # A slice shares the parent ask's turns with its siblings: whole-turn coverage is the parent's.
        if is_sibling_slice(doc):
            return []
        turns = embedded_turns(doc)
        owed = cited_turns(doc)
        if run_started_at is not None:
            owed |= {t for t, at in _turn_epochs(doc).items() if at >= run_started_at}
        return [(t, turns[t][:80]) for t in _gaps(doc, owed)]
    except Exception:  # noqa: BLE001 - tolerant reader
        return []


# Shortest quoted span that proves a reason read the turn; a shorter one is a stray word.
UNRELATED_QUOTE_MIN_CHARS = 12
_AGENT_MESSAGE_BLOCK_RE = re.compile(r"<agent-message\b.*?</agent-message>", re.DOTALL)
_QUOTED_SPAN_RE = re.compile(r'"([^"]*)"')
_RULING_TOKEN_RE = re.compile(r"\bruling:([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_RULE_OUT_TOKEN_RE = re.compile(r"\brule-out:T(\d+)\b")


def _pm_worded(text: str) -> bool:
    """True when `text` holds words outside `<agent-message>` blocks."""
    return bool(_norm(_AGENT_MESSAGE_BLOCK_RE.sub("", text)))


def _unrelated_entries(register: Any) -> list[Any]:
    entries = register.get(UNRELATED_TURNS_KEY) if isinstance(register, Mapping) else register
    return entries if isinstance(entries, list) else []


def unrelated_turn_backing(
    doc: Mapping[str, Any], entry: Mapping[str, Any], rulings: Optional[Mapping[str, str]]
) -> Optional[str]:
    """The defect in an `unrelated_turns` `entry` for a PM-worded embedded turn, else None.

    The `reason` must quote at least `UNRELATED_QUOTE_MIN_CHARS` characters found in the turn's
    text and carry exactly one backing token: `ruling:<id>` (an id `rulings` maps to `accepted`;
    `rulings` None means no register was readable) or `rule-out:T<n>` (a different embedded
    PM-worded turn). A turn with no PM-worded segment is exempt.
    """
    turn = entry.get("turn")
    embedded = embedded_turns(doc)
    text = embedded.get(turn) if isinstance(turn, int) else None
    if text is None:
        return f"unrelated_turns names turn {turn}, which is not embedded"
    if not _pm_worded(text):
        return None
    reason = str(entry.get("reason") or "")
    spans = [_norm(s) for s in _QUOTED_SPAN_RE.findall(reason)]
    if not any(len(s) >= UNRELATED_QUOTE_MIN_CHARS and s in text for s in spans):
        return (
            f"unrelated_turns turn {turn} is a PM turn: its reason must quote at least "
            f"{UNRELATED_QUOTE_MIN_CHARS} characters of the turn's own text"
        )
    tokens = _QUOTED_SPAN_RE.sub("", reason)
    ruling_ids = _RULING_TOKEN_RE.findall(tokens)
    rule_outs = _RULE_OUT_TOKEN_RE.findall(tokens)
    if len(ruling_ids) + len(rule_outs) != 1:
        return (
            f"unrelated_turns turn {turn} needs exactly one backing token in its reason: "
            "`ruling:<id>` or `rule-out:T<n>`"
        )
    if ruling_ids:
        if rulings is None:
            return f"unrelated_turns turn {turn} cites ruling:{ruling_ids[0]} but no root was given to read the ruling register"
        status = rulings.get(ruling_ids[0])
        if status is None:
            return f"unrelated_turns turn {turn} cites ruling:{ruling_ids[0]}, which is not in the ruling register"
        if status != "accepted":
            return f"unrelated_turns turn {turn} cites ruling:{ruling_ids[0]}, which is {status}, not accepted"
        return None
    out = int(rule_outs[0])
    if out == turn:
        return f"unrelated_turns turn {turn} names itself as its rule-out turn"
    if out not in embedded or not _pm_worded(embedded[out]):
        return f"unrelated_turns turn {turn} names rule-out:T{out}, which is not an embedded PM turn"
    return None


def unrelated_turn_errors(
    doc: Mapping[str, Any],
    register: Mapping[str, Any],
    *,
    root: Optional[Path | str] = None,
    prior: Any = None,
) -> list[str]:
    """Defects in `register`'s `unrelated_turns` against the turns `doc` embeds.

    `root` is the worktree root whose `state/pm-rulings/` backs a `ruling:<id>` token. An entry
    identical (`turn`, `reason`) to one in `prior` (the register on disk, or its entry list) is
    grandfathered: only a new or changed entry owes backing.
    """
    entries = register.get(UNRELATED_TURNS_KEY)
    if not isinstance(entries, list):
        return []
    embedded = embedded_turns(doc)
    held = {
        (e.get("turn"), e.get("reason")) for e in _unrelated_entries(prior) if isinstance(e, Mapping)
    }
    rulings: Optional[dict[str, str]] = None
    if root is not None and any(
        isinstance(e, Mapping) and _RULING_TOKEN_RE.search(str(e.get("reason") or "")) for e in entries
    ):
        from coordinator_core.rulings import store

        rulings = {r.id: r.status for r in store.load(root)}
    errors: list[str] = []
    for e in entries:
        turn = e.get("turn") if isinstance(e, Mapping) else None
        if not isinstance(turn, int) or turn not in embedded:
            errors.append(f"unrelated_turns names turn {turn}, which is not embedded")
        elif not str(e.get("reason") or "").strip():
            errors.append(f"unrelated_turns turn {turn} has an empty reason")
        elif (turn, e.get("reason")) in held:
            continue
        elif (defect := unrelated_turn_backing(doc, e, rulings)) is not None:
            errors.append(defect)
    return errors


def duplicate_row_ids(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ids appearing more than once among `rows`, in first-seen order."""
    seen: set[str] = set()
    dupes: list[str] = []
    for row in rows:
        rid = str(row.get(ROW_ID))
        if rid in seen and rid not in dupes:
            dupes.append(rid)
        seen.add(rid)
    return dupes


def _fm_scalar(fm: str, key: str) -> Optional[str]:
    m = re.search(rf"(?m)^{re.escape(key)}:[ \t]*(.*?)[ \t]*$", fm)
    if not m:
        return None
    raw = m.group(1)
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    return raw.split("#", 1)[0].strip() or None


def _plan_frontmatter(path: str, head: int = _PLAN_HEAD_BYTES) -> Optional[str]:
    try:
        with open(path, "rb") as fh:
            data = fh.read(head)
            text = data.decode("utf-8", "replace").replace("\r\n", "\n")
            if not text.startswith("---\n"):
                return None
            close = text.find("\n---", 3)
            if close < 0:
                text += fh.read().decode("utf-8", "replace").replace("\r\n", "\n")
                close = text.find("\n---", 3)
                if close < 0:
                    return None
    except OSError:
        return None
    return text[4:close + 1]


def _sizing_path(repo_root: Path, rel: str) -> Optional[Path]:
    candidate = (repo_root / rel).resolve()
    try:
        candidate.relative_to(repo_root.resolve())
    except ValueError:
        return None
    return candidate


def judge_evidence(plan_text: str, repo_root: Path, plan_path: str) -> JudgeEvidence:
    """The human's words for the plan at `plan_path`: its claimed register rows verbatim, the
    PM's quotes on the sizing, and any row rulings (labelled by source). Empty when the plan
    cites no sizing or the sizing is unreadable."""
    split = plan_text.replace("\r\n", "\n")
    fm = split.split("\n---", 1)[0] if split.startswith("---\n") else ""
    rel = _fm_scalar(fm, "sizing_object")
    if not rel:
        return JudgeEvidence()
    claims_rel, claim_ids = plan_claims(fm[4:])
    path = _sizing_path(Path(repo_root), rel)
    try:
        text = path.read_text(encoding="utf-8") if path else ""
    except OSError:
        return JudgeEvidence()
    try:
        data = _load(text)
    except Exception:  # noqa: BLE001
        return JudgeEvidence()
    if not isinstance(data, dict):
        return JudgeEvidence()
    pm_words: list[tuple[str, str]] = []
    criterion = data.get("exit_criterion") if isinstance(data.get("exit_criterion"), dict) else {}
    accepted = criterion.get("accepted")
    if isinstance(accepted, dict) and accepted.get("pm_quote"):
        pm_words.append(("exit_criterion.accepted.pm_quote", str(accepted["pm_quote"])))
    for i, amendment in enumerate(criterion.get("amendments") or []):
        if isinstance(amendment, dict) and amendment.get("pm_quote"):
            pm_words.append((f"exit_criterion.amendments[{i}].pm_quote", str(amendment["pm_quote"])))
    if data.get("intent_source") == "pm-verbatim" and data.get("intent"):
        pm_words.append(("intent", str(data["intent"])))
    rows: list[dict[str, Any]] = []
    rulings: list[tuple[str, str, str]] = []
    register_text = text
    if claims_rel and claims_rel != _plan_key(rel):
        root = _sizing_path(Path(repo_root), claims_rel)
        try:
            register_text = root.read_text(encoding="utf-8") if root else ""
        except OSError:
            register_text = ""
    register = read_register(register_text)
    if register is not None:
        for row in claimed_rows(register, plan_path, claim_ids):
            rows.append({
                ROW_ID: row.get(ROW_ID), ROW_TEXT: row.get(ROW_TEXT),
                ROW_ANCHOR: row.get(ROW_ANCHOR), ROW_SURFACE: row.get(ROW_SURFACE),
            })
            ruling = row.get(ROW_RULING)
            if isinstance(ruling, dict) and ruling.get(RULING_QUOTE):
                rulings.append(
                    (str(ruling.get(RULING_SOURCE) or "unknown"), str(row.get(ROW_ID)),
                     str(ruling[RULING_QUOTE]))
                )
    return JudgeEvidence(
        rows=rows, pm_words=pm_words, rulings=rulings, uncovered_turns=uncovered_turns(register_text)
    )


def plan_judge_evidence(
    plan_path: str, repo_root: Path, *, plan_text: Optional[str] = None
) -> Optional[JudgeEvidence]:
    """`judge_evidence` for the plan at `plan_path` (relative to `repo_root`), or None when the
    plan is unreadable. `plan_text`, when the caller already read the plan, spares a second read."""
    plan = Path(plan_path)
    if not plan.is_absolute():
        plan = Path(repo_root) / plan
    try:
        rel = plan.resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        rel = str(plan_path)
    try:
        text = plan_text if plan_text is not None else plan.read_text(encoding="utf-8")
        return judge_evidence(text, Path(repo_root), rel)
    except OSError:
        return None


def _parse_day(value: Any) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def stall_report(repo_root: Path, today: date) -> StallReport:
    """Stale rows, stuck plans and unclaimed rows. Zero-spawn and read-only: one byte read per
    sizing, one parse per register-bearing sizing, plans read only when such a sizing exists."""
    root = Path(repo_root)
    sizings_dir = Path(record_homes.home_dir(str(root), "sizings"))
    bearing: dict[str, Register] = {}
    closed: set[str] = set()
    for path in iter_dir_entries(sizings_dir, ".yaml"):
        rel = path.relative_to(root).as_posix()
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if not has_register_key(data):
            continue
        text = data.decode("utf-8", "replace")
        register = read_register(text)
        if register is not None:
            bearing[rel] = register
            if _fm_scalar(text, "status") in _CLOSED_SIZING_STATUSES:
                closed.add(rel)
    if not bearing:
        return StallReport()

    plan_claimed: dict[str, set[str]] = {}
    plan_created: dict[str, Optional[str]] = {}
    stuck: list[str] = []
    for plan_rel in sorted(iter_entries(str(root), "docs/plans", ".md")):
        path = os.path.join(root, plan_rel)
        fm = _plan_frontmatter(path)
        if fm is None:
            continue
        plan_created[plan_rel] = _fm_scalar(fm, "created")
        if "register_claims" in fm:
            claim_sizing, claim_ids = plan_claims(fm)
            claim_sizing = locate(str(root), claim_sizing) if claim_sizing else claim_sizing
            if claim_sizing in bearing:
                plan_claimed.setdefault(claim_sizing, set()).update(claim_ids)
        status = _fm_scalar(fm, "status")
        sizing = _fm_scalar(fm, "sizing_object") or ""
        if status in _STUCK_PLAN_STATUSES and sizing and (sizing := locate(str(root), sizing)) in bearing:
            try:
                age = (today - datetime.fromtimestamp(os.stat(path).st_mtime).date()).days
            except OSError:
                continue
            if age >= STALL_DAYS:
                stuck.append(f"{plan_rel} ({status}, untouched {age}d, sizing {sizing})")

    stale: list[str] = []
    unclaimed: list[str] = []
    for sizing_rel, register in bearing.items():
        for row in register.rows:
            status, claimed = row.get(ROW_STATUS), claimants(row)
            if status == STATUS_OPEN and not claimed:
                if sizing_rel in closed or str(row.get(ROW_ID)) in plan_claimed.get(sizing_rel, ()):
                    continue
                unclaimed.append(f"{sizing_rel} row {row.get(ROW_ID)} ({row.get(ROW_SURFACE)})")
            elif claimed and status in _STALLED_STATUSES:
                since = _parse_day(row.get(ROW_LAST_PROGRESS_AT)) or _parse_day(
                    plan_created.get(locate(str(root), claimed[0]))
                )
                if since is not None and (today - since).days >= STALL_DAYS:
                    stale.append(
                        f"{sizing_rel} row {row.get(ROW_ID)} ({status}, claimed by {', '.join(claimed)}, "
                        f"no progress since {since.isoformat()})"
                    )
    return StallReport(stale_rows=stale, stuck_plans=stuck, unclaimed_rows=unclaimed)


def _capped(title: str, items: Sequence[str], action: str = "") -> list[str]:
    if not items:
        return []
    out = [f"{title} ({len(items)}):"] + [f"  - {i}" for i in items[:_LIST_CAP]]
    if len(items) > _LIST_CAP:
        out.append(f"  +{len(items) - _LIST_CAP} more")
    if action:
        out.append(f"  route: {action}")
    return out


def stall_judgment_point(report: StallReport, *, id: str) -> Optional[dict[str, Any]]:
    """One reported judgment point naming the stalls, or None when the report is empty."""
    if not report:
        return None
    actions = report.routing_actions
    lines = (
        _capped("stale rows", report.stale_rows, actions.get("stale_rows", ""))
        + _capped("stuck plans", report.stuck_plans, actions.get("stuck_plans", ""))
        + _capped("unclaimed rows", report.unclaimed_rows, actions.get("unclaimed_rows", ""))
    )
    total = len(report.stale_rows) + len(report.stuck_plans) + len(report.unclaimed_rows)
    return build_judgment_point(
        {
            "disposition": "acknowledge",
            "rationale": "stalled register work is named for the operator to route; "
            "the check never writes",
        },
        id=id,
        question=(
            f"{total} requirement-register stall(s) found. Route: "
            + " | ".join(f"{k}: {v}" for k, v in actions.items())
        ),
        dispositions=[build_disposition("acknowledge")],
        evidence="\n".join(lines),
        reason=f"no progress in {STALL_DAYS} days, or no plan claims the row",
        reportable=True,
    )


#: The judgment-point id the day and week ceremonies cite for a stall.
STALL_JP_ID = "j-requirement-register-stall"
