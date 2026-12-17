"""
coordinator_core.ops.dispatch_emit.ask_fanout -- JSON-RPC "dispatch.ask_fanout".

Answers "what runs does this multi-ask submission become": it partitions the parent register over
the slices, mints a parent id and one reserved run id per slice, writes one draft slice sizing per
slice and the write-once parent record, and returns the frozen reply plus the ready runs' fire
calls. Contract: docs/reference/multi-ask-submission-contract.md.

Three arms:
  - asks:   {asks: [{ask, source?, sender?, relayed_text?, route_preference?, em_rationale?, em_context?, context?, label?, repo?, writes?, after?, after_run?, stop_after?}],
            sender?, confirm_split?} -- the parent register is one row
            (R1..Rn) per ask, each slice claims its own. An entry's `after` (earlier sibling labels or
            0-based indices) makes those siblings its predecessors; one naming none is refused. Each
            predecessor, and an entry's `after_run` ({run_id, kind: run_end|run_landed}, a known run;
            else refused), lands as `em_analysis.stage_blockers` and the staged run parks on it. An entry key outside ASKS_ITEM_KEYS is
            refused by name. An entry's `repo` must be an absolute path resolving to this fan-out's root (never forwarded). An entry's `em_context` and prose `context` land on its slice sizing as
            `em_analysis.em_brief`, its path-shaped `context` as `em_analysis.em_context_paths`
            (one string, one path per line); the ask, intent and pm_verbatims are never touched.
            An entry's `stop_after` ("plan" only; else refused naming asks[i].stop_after) lands as
            `em_analysis.stop_after` on its slice sizing alone; the top-level default is the hook's.
            An asks-arm `join` ({ask, inputs: [{run_id, repo?}], label?, ...JOIN_ITEM_KEYS}) appends a final
            slice labelled `join` that follows every ask and waits on each input not yet landed
            (`after_external`); a local input also gets this parent id in its `join-waiters.json`. A
            foreign input is read only. Refused on any other arm.
  - slices: {slices: [{label, ask, rows, writes?}], parent_sizing, confirm_split?} -- the parent
            register is the parent sizing's own rows; each slice carries its rows byte for byte.
            With `fan_out: true` each slice also names `estimate` (M or L) and `exit_criterion`, is
            written routed, and the engine appends a seam-pass slice that follows every component.
  - sizings: {sizings: [{sizing, label?, writes?, wave?, ids?, blocked_by?}], interaction_mode?,
            edges_from?: "blocked_by", confirm_split?} -- with edges_from, after edges follow each item's
            blocked_by (a wave adds none), a blocker outside the batch holds the run, and the reply names
            held runs under `held`. Existing
            planned sizings (each with a `plan:` edge); mints no sizing, runs no partition, only
            stamps each sizing's `em_analysis.ask_parent` and, where the sizing records no
            `interaction_mode`, the inherited top-level one (never overwriting a recorded mode;
            a sizing with none takes the fleet mode; none resolvable is refused by name).
            The parent record is published before the stamps through a FanoutLedger, so a failure
            restores every sizing. Sizings all stamped by one parent id are that campaign's own: a retry
            replays its record (`replayed`), re-creates an absent one, or stamps the unmarked. A mix of
            parent ids is refused. `reconcile: {parent_id, mode}` with mode `reconcile` does the re-create
            and releases nothing (`fire: []`); mode `supersede` strips the markers and removes the record,
            refused when a run of it has started. `dry_run` answers `would_write` and writes nothing.

Negative spec:
  - Refuses before writing anything: shape and partition checks run first.
  - An asks item naming no `source` is AI-derived: stamped relayed (text and sender in `em_analysis`),
    no `pm_verbatims`, and the turn log is never read for it, whatever its text.
  - Only an explicit `source: pm` item carries the session's recorded PM turn; when the session records
    none the submission is refused before any write. The log is read once, and only for a pm item.
  - A pm item matching no session turn is also accepted when the top-level `baton` (a path under the
    repo) carries its text and that baton's `origin_session` pm_turns log holds it as the PM's own words;
    caller text and baton prose alone never qualify.
  - A pm item may instead cite `pm_turn_ref: {session_id, turn}`: it is accepted as pm only when that
    session's recorded turn holds `ask` byte-for-byte (sha256 of the UTF-8 bytes). A cited item that does
    not verify is stamped relayed, never refused and never read against the baton or this session's turns;
    an uncited pm item keeps the rules above. The cited session's log is only read, never marked.
  - Does NOT call the `sizing.intake_mint` handler (it refuses a second mint for one PM turn).
  - Does NOT spawn a process (no git). Records are staged under STAGING_REL and published by rename once
    all are written, so a fan-out cut off mid-write leaves nothing under the sizings or parent homes.
  - Does NOT fire anything: it returns the fire calls, the caller fires them.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import yaml

from coordinator_core.frontmatter.schema_validate import (
    format_validation_errors,
    validate_frontmatter,
)
from coordinator_core.ipc import register_op
from coordinator_core.ops import baton_pm_turns
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit import minted_parent
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_SOURCE_PM,
    ASK_SOURCE_RELAYED,
    ASK_SOURCES,
    STOP_AFTER_KEY,
    STOP_AFTER_PLAN,
)
from coordinator_core.ops.dispatch_emit.route_preference import RoutePreference, parse, refusal, to_em_analysis
from coordinator_core.ops.dispatch_emit.stage_family import FAMILIES as _STAGE_FAMILIES
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.ops.sizing_verbatim_citation import dump_sizing, recite_marked_paths
from coordinator_core.ops.sizing_intake_contract import (
    EM_BRIEF_KEY,
    EM_CONTEXT_PATHS_KEY,
    INTAKE_MARK_KEY,
    em_context_paths_value,
    intake_record,
    is_path_shaped,
    with_em_context,
)
from coordinator_core.session import claimed_write, output_tree_layout
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.record_homes import home_dir
from coordinator_core.sizing_route_table import _BASE_ROUTE_BY_TSHIRT
from coordinator_core.warp_fire import fire_command

_SIZING_SCHEMA_PATH: Path = (
    Path(__file__).resolve().parents[2] / "frontmatter" / "schemas" / "sizing-object.schema.json"
)
_SLUG_MAX = 40
ASK_PARENT_KEY = "ask_parent"
RELAYED_TEXT_KEY = "relayed_text"
RELAYED_FROM_KEY = "relayed_sender"
PM_TURN_REF_KEY = "pm_turn_ref"
PM_TURN_REF_UNVERIFIED_KEY = "pm_turn_ref_unverified"
PREDECESSOR_RUN_KEY = "predecessor_run"
CARRIED_NOTES_KEY = "carried_notes"


def _parent_carry(worktree: Path, parent_rel: Optional[str]) -> tuple[Optional[str], list[dict]]:
    """(newest run bound to the split parent sizing, its live revise notes with original ids).

    Each note is `{origin_run, origin_id, note, at}`; notes of every bound run are merged, oldest first,
    de-duplicated on (note, at). A parent no run binds, or an unreadable run, carries nothing."""
    if not parent_rel:
        return None, []
    from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl, run_notes

    try:
        bound = list(halted_run.bound_runs(worktree, parent_rel))
    except (OSError, ValueError):
        return None, []
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    predecessor: Optional[str] = None
    for run_id in bound:
        try:
            entries = run_notes.live(rl.carried_notes(worktree, run_id))
        except (OSError, ValueError, rl.LedgerRefused):
            continue
        predecessor = run_id
        for e in entries:
            if (e["note"], e["at"]) in seen:
                continue
            seen.add((e["note"], e["at"]))
            out.append({
                "origin_run": e.get("origin_run") or e["run"],
                "origin_id": e.get("origin_id") or e["id"],
                "note": e["note"],
                "at": e["at"],
            })
    return predecessor, out


def already_carries_message(index: int, rel: str, held: object) -> str:
    """The refusal text for a sizing that already holds an ask_parent marker; the roadmap close path parses its quoted marker."""
    return f"sizings[{index}] {rel!r} already carries ask_parent {held!r}"


class _Refused(ValueError):
    """The submission cannot be admitted; the message names the cause."""


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:_SLUG_MAX].strip("-")


def _writes(value: Any, where: str) -> Optional[tuple[str, ...]]:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(w, str) and w.strip() for w in value):
        raise _Refused(f"{where}: writes must be a list of non-empty path strings")
    return tuple(w.strip() for w in value)


def _run_known(root: Path, run_id: str) -> bool:
    """True when `run_id` holds a live or retired run token or a run record directory under `root`."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not run_token._RUN_ID_RE.match(run_id):
        return False
    try:
        return run_token.is_live(root, run_id) or run_token._present(root, run_id, retired=True) or record_dir(root, run_id).is_dir()
    except (OSError, ValueError):
        return False


def _pm_turn_ref(item: Mapping, where: str) -> Optional[tuple[str, int]]:
    """(session_id, turn) of an asks item's `pm_turn_ref`; None when absent. A ref that is not an object
    holding a safe-id string `session_id` and an int `turn` is refused."""
    ref = item.get("pm_turn_ref")
    if ref is None:
        return None
    sid, turn = ref.get("session_id") if isinstance(ref, Mapping) else None, ref.get("turn") if isinstance(ref, Mapping) else None
    if not isinstance(sid, str) or not safe_id(sid) or isinstance(turn, bool) or not isinstance(turn, int):
        raise _Refused(f"{where}: pm_turn_ref must be {{session_id: <safe session id>, turn: <int>}}")
    return sid, turn


def _read_slices(
    params: Mapping, fan_out: bool = False, root: Optional[Path] = None
) -> tuple[list[contract.AskSlice], Optional[str]]:
    """The submitted slices and, on the slices arm, the parent sizing path.

    With `fan_out`, each slice but the one labelled SEAM_PASS_LABEL (which only carries the seam's
    rows) must name an `estimate` in FAN_OUT_COMPONENT_TSHIRTS and a non-empty `exit_criterion`."""
    asks, slices = params.get("asks"), params.get("slices")
    if (asks is None) == (slices is None):
        raise _Refused("pass exactly one of asks or slices")
    raw = asks if asks is not None else slices
    if not isinstance(raw, list) or not raw:
        raise _Refused("asks/slices must be a non-empty list")
    out: list[contract.AskSlice] = []
    for i, item in enumerate(raw):
        where = f"{'asks' if asks is not None else 'slices'}[{i}]"
        if not isinstance(item, Mapping):
            raise _Refused(f"{where}: must be an object")
        if asks is not None:
            unknown = contract.unknown_keys_refusal(where, item, contract.ASKS_ITEM_KEYS)
            if unknown:
                raise _Refused(unknown)
            repo = item.get("repo")
            if repo is not None:
                if not isinstance(repo, str) or not Path(repo).is_absolute():
                    raise _Refused(f"{where}: repo {repo} is not this fan-out's root {root}")
                if root is not None and Path(repo).resolve() != Path(root).resolve():
                    raise _Refused(f"{where}: repo {repo} is not this fan-out's root {root}")
        ask = item.get("ask")
        if not isinstance(ask, str) or not ask.strip():
            raise _Refused(f"{where}: ask must be a non-empty string")
        if asks is not None:
            _pm_turn_ref(item, where)
        label = item.get("label")
        if label is not None and not isinstance(label, str):
            raise _Refused(f"{where}: label must be a string")
        label = (label or "").strip() or f"slice-{i + 1}"
        source = None
        if asks is not None:
            source = item.get("source")
            if source is not None and source not in ASK_SOURCES:
                raise _Refused(f"{where}: source must be one of {', '.join(ASK_SOURCES)}")
            rows: tuple[str, ...] = (f"R{i + 1}",)
        else:
            row_ids = item.get("rows")
            if not isinstance(row_ids, list) or not all(isinstance(r, str) for r in row_ids):
                raise _Refused(f"{where}: rows must be a list of register row ids")
            rows = tuple(row_ids)
        pending_after: tuple[int, ...] = ()
        if asks is not None and item.get("after") is not None:
            try:
                pending_after = contract.resolve_after(
                    where, item["after"], [o.label for o in out] + [label], i
                )
            except ValueError as exc:
                raise _Refused(str(exc)) from exc
        after_run: tuple[tuple[str, str], ...] = ()
        if asks is not None and item.get(contract.AFTER_RUN_KEY) is not None:
            try:
                kind, blocker_run = contract.parse_after_run(where, item[contract.AFTER_RUN_KEY])
            except ValueError as exc:
                raise _Refused(str(exc)) from exc
            if root is not None and not _run_known(root, blocker_run):
                raise _Refused(f"{where}.{contract.AFTER_RUN_KEY}: run {blocker_run!r} is not a known run of this repo")
            after_run = ((kind, blocker_run),)
        estimate = criterion = None
        if fan_out and label != contract.SEAM_PASS_LABEL:
            estimate, criterion = item.get("estimate"), item.get("exit_criterion")
            if estimate not in contract.FAN_OUT_COMPONENT_TSHIRTS:
                raise _Refused(
                    f"{where}: estimate must be one of {', '.join(contract.FAN_OUT_COMPONENT_TSHIRTS)} "
                    f"on a fan_out component, got {estimate!r}"
                )
            if not isinstance(criterion, str) or not criterion.strip():
                raise _Refused(f"{where}: exit_criterion must be a non-empty string on a fan_out component")
            criterion = criterion.strip()
        out.append(contract.AskSlice(
            label, ask.strip(), rows, _writes(item.get("writes"), where), source=source,
            estimate=estimate, exit_criterion=criterion, after=pending_after, after_run=after_run,
        ))
    parent_sizing = None
    if slices is not None:
        parent_sizing = params.get("parent_sizing")
        if not isinstance(parent_sizing, str) or not parent_sizing.strip():
            raise _Refused("the slices arm needs parent_sizing")
    return out, parent_sizing


def _relay_fields(params: Mapping, count: int) -> list[tuple[Optional[str], Optional[str]]]:
    """Per ask item (sender, relayed_text); an item's own `sender` wins over the submission's."""
    raw = params.get("asks")
    if raw is None:
        return [(None, None)] * count
    top = params.get("sender")
    out = []
    for i, item in enumerate(raw):
        sender, text = item.get("sender", top), item.get("relayed_text")
        for key, val in (("sender", sender), ("relayed_text", text)):
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise _Refused(f"asks[{i}]: {key} must be a non-empty string")
        out.append((sender.strip() if sender else None, text.strip() if text else None))
    return out


def _context_fields(
    params: Mapping, count: int, appended: Optional[Mapping[int, str]] = None,
) -> list[tuple[Optional[str], tuple[str, ...]]]:
    """Per ask item (prose block, context paths) from its `em_context` and `context`; asks arm only.

    The prose block is `em_context` then the prose `context` entries under one EM-context marker,
    then any `appended` text (a pm item's text outside its recorded turn); path-shaped `context` entries are returned stripped. Both None/() when the item carries neither."""
    raw = params.get("asks")
    if raw is None:
        return [(None, ())] * count
    out = []
    for i, item in enumerate(raw):
        prose: list[str] = []
        paths: list[str] = []
        em_context = item.get("em_context")
        if em_context is not None:
            if not isinstance(em_context, str):
                raise _Refused(f"asks[{i}]: em_context must be a string")
            if em_context.strip():
                prose.append(em_context.strip())
        context = item.get("context")
        if context is not None:
            entries = [context] if isinstance(context, str) else context
            if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
                raise _Refused(f"asks[{i}]: context must be a string or a list of strings")
            for entry in entries:
                if not entry.strip():
                    continue
                (paths if is_path_shaped(entry) else prose).append(entry.strip())
        if appended and appended.get(i):
            prose.append(appended[i])
        block = with_em_context(None, "\n".join(prose)) if prose else None
        out.append((block, tuple(paths)))
    return out


def _route_fields(params: Mapping, count: int) -> list[RoutePreference]:
    """Per ask item its route_preference/em_rationale (asks arm only; other arms get empty)."""
    raw = params.get("asks")
    if raw is None:
        return [RoutePreference(None, None)] * count
    out = []
    for i, item in enumerate(raw):
        pref, why = item.get("route_preference"), item.get("em_rationale")
        problem = refusal(f"asks[{i}]", pref, why)
        if problem:
            raise _Refused(problem)
        out.append(parse(pref, why))
    return out


def _stop_after_fields(params: Mapping, count: int) -> list[Optional[str]]:
    """Per ask item its `stop_after` (asks arm only; other arms get None). Only `plan` is admitted."""
    raw = params.get("asks")
    if raw is None:
        return [None] * count
    out: list[Optional[str]] = []
    for i, item in enumerate(raw):
        value = item.get(STOP_AFTER_KEY)
        if value is not None and value != STOP_AFTER_PLAN:
            raise _Refused(f"asks[{i}].{STOP_AFTER_KEY}: {value!r} is not accepted; the one accepted value is {STOP_AFTER_PLAN!r}")
        out.append(value)
    return out


def _family_fields(params: Mapping, count: int) -> list[str]:
    """Per ask item its non-claude `family` ("" when absent or claude); asks arm only."""
    raw = params.get("asks")
    if raw is None:
        return [""] * count
    out = []
    for i, item in enumerate(raw):
        value = item.get("family")
        if value is not None and value != "claude" and value not in _NON_CLAUDE_FAMILIES:
            raise _Refused(
                f"asks[{i}].family {value!r} is not a family the engine runs. "
                f"Accepted: claude|{'|'.join(_NON_CLAUDE_FAMILIES)}."
            )
        out.append(value if value in _NON_CLAUDE_FAMILIES else "")
    return out


def _load_parent(root: Path, rel: str) -> dict:
    from coordinator_core.session.record_homes import home_dir

    found = contained_path(root / rel, [Path(home_dir(str(root), "sizings"))])
    if found is None or not found.is_file():
        raise _Refused(f"parent_sizing {rel!r} is not a file under the sizings home")
    try:
        doc = yaml.safe_load(found.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise _Refused(f"cannot read parent_sizing {rel}: {exc}") from exc
    return doc if isinstance(doc, dict) else {}


_NON_CLAUDE_FAMILIES = tuple(f for f in _STAGE_FAMILIES if f != "claude")
_SUPERSEDES_RE = re.compile(
    r"\bsupersed(?:es|ed|ing)\s+(?:the\s+)?(?:halted\s+)?(?:run\s+|sizing\s+)?"
    r"((?:warp|ask)-[A-Za-z0-9._-]*[A-Za-z0-9]|state/sizings/[A-Za-z0-9._/-]*\.yaml)",
    re.IGNORECASE,
)
_ROW_FAMILY_RE = re.compile(r"\bsizing family\s*[:=]?\s*(" + "|".join(_NON_CLAUDE_FAMILIES) + r")\b", re.IGNORECASE)


def _sizing_family(root: Path, rel: str) -> str:
    """The non-claude `family` of the sizing at repo-relative `rel`, else ""."""
    try:
        found = contained_path(root / rel, [Path(home_dir(str(root), "sizings"))])
        doc = yaml.safe_load(found.read_text(encoding="utf-8")) if found is not None and found.is_file() else None
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    value = doc.get("family") if isinstance(doc, Mapping) else None
    return value if value in _NON_CLAUDE_FAMILIES else ""


def run_family(root: Path, run_id: str) -> str:
    """The non-claude family of the sizing the run `run_id` was fired from, else "". One run.json read."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        data = json.loads((record_dir(root, run_id) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    rel = data.get("sizing_rel") if isinstance(data, Mapping) else None
    return _sizing_family(root, rel.replace("\\", "/")) if isinstance(rel, str) and rel else ""


def named_family(root: Path, texts: list[str], prior_runs: tuple[str, ...] = ()) -> tuple[str, str]:
    """(family, source) a sizing's predecessor or plan-row prose names, else ("", "").

    A predecessor is a run in `prior_runs` or one `texts` says it supersedes (a run id or a
    `state/sizings/*.yaml` path); a row names a family by the phrase `sizing family: <name>`. Only a
    non-claude family counts; each candidate is one record read."""
    for run_id in prior_runs:
        if family := run_family(root, run_id):
            return family, f"its predecessor run {run_id}"
    for text in texts:
        for token in dict.fromkeys(_SUPERSEDES_RE.findall(text or "")):
            is_sizing = token.endswith(".yaml")
            family = _sizing_family(root, token) if is_sizing else run_family(root, token)
            if family:
                return family, f"its superseded {'sizing' if is_sizing else 'run'} {token}"
        if hit := _ROW_FAMILY_RE.search(text or ""):
            return hit.group(1).lower(), "the plan row text"
    return "", ""


def _parent_rows(sizing: Mapping) -> list[dict]:
    register = sizing.get(rr.REGISTER_KEY)
    rows = register.get(rr.ROWS_KEY) if isinstance(register, Mapping) else None
    return [r for r in rows or [] if isinstance(r, Mapping) and r.get(rr.ROW_ID)]


def _empty_child_refusal(
    parent_rows: Optional[Mapping[str, dict]], slices: Sequence[contract.AskSlice]
) -> Optional[str]:
    """Refusal text naming every slice whose projected child register is empty under a nonempty
    parent register, else None. A slice's projection is its claimed rows; the seam-pass slice
    carries its carrier's, so a no-carrier seam pass projects empty rows too."""
    if not parent_rows:
        return None
    empty = [sl.label for sl in slices if not sl.rows]
    if not empty:
        return None
    who = ", ".join(empty)
    one = len(empty) == 1
    return (
        f"Empty child register; slice{'' if one else 's'} {who} project{'s' if one else ''} no "
        f"requirement rows from a parent register with {len(parent_rows)} rows: every child sizing "
        "carries at least one projected row."
    )


def _verbatim_turns(parent: Optional[Mapping], sid: Optional[str], cwd: str) -> tuple[list[dict], list[dict]]:
    """(parent_turns, recorded): the parent sizing's own PM verbatims, else every recorded session
    turn, newest first. Read only for the slices arm or a pm item."""
    if parent:
        kept = [v for v in parent.get("pm_verbatims") or [] if isinstance(v, Mapping) and isinstance(v.get("text"), str)]
        if kept:
            return [dict(v) for v in kept], []
    if not sid:
        return [], []
    return [], [dict(t) for t in baton_pm_turns.recent_window(session_id=sid, cwd=cwd, after_turn=-1)]


def _norm(text: str) -> str:
    return " ".join(text.split())


def _baton_origin_turns(params: Mapping, worktree: Path, cwd: str) -> tuple[str, list[dict]]:
    """(baton body, origin-session PM turns) for the baton the call names; `("", [])` when none is named.

    The proof of PM provenance is the baton's `origin_session` pm_turns log (live, else archived), never
    the baton's own prose or caller text. A missing, uncontained, unparsable or log-less baton yields no turns."""
    rel = params.get("baton")
    if not isinstance(rel, str) or not rel.strip():
        return "", []
    path = contained_path(worktree / rel.strip(), [worktree])
    if path is None or not path.is_file():
        return "", []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", []
    head, sep, body = text.removeprefix("---").partition("\n---") if text.startswith("---") else ("", "", text)
    try:
        front = yaml.safe_load(head) if sep else None
    except yaml.YAMLError:
        return "", []
    origin = front.get("origin_session") if isinstance(front, Mapping) else None
    if not isinstance(origin, str) or not safe_id(origin):
        return "", []
    log = baton_pm_turns.log_path(origin, cwd)
    if log is None:
        return "", []
    if not log.is_file():
        log = baton_pm_turns.archived_log_path(origin, cwd) or log
    if not log.is_file():
        return "", []
    turns = [{"turn": t["turn"], "ts": t.get("ts"), "prompt": t["prompt"]} for t in baton_pm_turns._load(log)]
    return body, turns


def _cited_turn_verbatim(ask: str, ref: tuple[str, int], cwd: str) -> Optional[dict]:
    """The PM verbatim row for `ask` when the cited session's turn `ref[1]` stores it byte-for-byte
    (sha256 over UTF-8 bytes); None for an unknown session or turn or any drift. Reads the log, never writes it."""
    sid, turn = ref
    log = baton_pm_turns.log_path(sid, cwd)
    if log is None:
        return None
    if not log.is_file():
        log = baton_pm_turns.archived_log_path(sid, cwd) or log
    if not log.is_file():
        return None
    want = hashlib.sha256(ask.encode("utf-8")).hexdigest()
    for entry in baton_pm_turns._load(log):
        if entry["turn"] == turn and hashlib.sha256(entry["prompt"].encode("utf-8")).hexdigest() == want:
            return {"text": ask, "ts": entry.get("ts"), "source_session": sid, "turn_sha256": want}
    return None


def _baton_proven_verbatim(ask: str, body: str, origin_turns: list[dict]) -> Optional[dict]:
    """The PM verbatim row for an `ask` the baton body carries and an origin-session turn holds as its own
    words; None otherwise. The row has no `turn` index: that numbers the origin log, not this session's."""
    if not origin_turns or _norm(ask) not in _norm(body):
        return None
    for entry in reversed(origin_turns):
        if baton_pm_turns.is_turn_excerpt(ask, entry["prompt"]):
            return {"text": ask, "ts": entry.get("ts")}
    return None


def _matching_turn(ask: str, recorded: list[dict]) -> Optional[dict]:
    """The newest recorded turn whose whitespace-normalised text equals `ask` (a head-cut turn
    matches a longer ask it prefixes)."""
    want = _norm(ask)
    for turn in recorded:
        have = _norm(turn["text"])
        if have == want or (turn.get("truncated") and want.startswith(have)):
            return turn
    return None


def _split_pm_ask(ask: str, recorded: list[dict]) -> tuple[Optional[dict], str]:
    """(turn, remainder) for a pm item: the turn its text equals (remainder empty), else the newest
    recorded turn its text contains whitespace-normalised, with the text around it as the remainder."""
    hit = _matching_turn(ask, recorded)
    if hit:
        return hit, ""
    for turn in recorded:
        words = turn["text"].split()
        found = re.search(r"\s+".join(map(re.escape, words)), ask) if words else None
        if found:
            return turn, f"{ask[:found.start()]}\n{ask[found.end():]}".strip()
    return None, ""


def _slice_turns(sl: contract.AskSlice, recorded: list[dict]) -> list[dict]:
    """The turns one asks item carries: only an explicit `pm` item binds, to the recorded turn its text
    equals or contains; an unmarked or relayed item, or a pm item matching no turn, carries none and is
    stamped relayed."""
    if sl.source != ASK_SOURCE_PM:
        return []
    hit = _split_pm_ask(sl.ask, recorded)[0]
    return [hit] if hit else []


def _slice_record(
    sl: contract.AskSlice, *, name: str, turns: list[dict], marker: str, today: str,
    parent_rows: Optional[dict[str, dict]], sources: Optional[list] = None,
    sender: Optional[str] = None, relayed_text: Optional[str] = None,
    route_pref: Optional[RoutePreference] = None,
    context: tuple[Optional[str], tuple[str, ...]] = (None, ()),
    stop_after: Optional[str] = None, cite_note: Optional[str] = None,
    sized: Optional[Mapping] = None, deliverable_id: Optional[str] = None,
    repo_root: Optional[Path] = None, family: str = "",
    blockers: Sequence[tuple[str, str]] = (),
    parent_carry: tuple[Optional[str], Sequence[Mapping]] = (None, ()),
) -> dict:
    """A slice sizing; a non-empty `family` is set as its top-level `family` key.

    `parent_carry` is (predecessor run id, live parent notes `{origin_run, origin_id, note, at}`); it
    lands in `em_analysis` under `PREDECESSOR_RUN_KEY` and `CARRIED_NOTES_KEY` (a JSON-encoded list,
    em_analysis values being strings) when non-empty.

    A relayed or unmarked asks item (it arrives with no `turns`) is stamped relayed,
    carries its text and sender in `em_analysis`, and never gets a `pm_verbatims` row.

    `sized` ({ruling_ref, mode}) makes a fan_out slice already routed: its estimate, the route from
    the size-to-route table, `status: routed` and an apm-accepted exit criterion, with the intake mark
    dropped so no size stage runs. `deliverable_id` is set only on the seam slice."""
    relayed = sl.source == ASK_SOURCE_RELAYED or not turns
    record = intake_record(name=name, turn={"text": sl.ask} if not turns else turns[-1], today=today)
    record["intent"] = sl.ask
    record["intent_source"] = "em-elaborated"
    if relayed:
        record.pop("pm_verbatims", None)
        analysis = record["em_analysis"]
        analysis[contract.SLICE_SOURCE_KEY] = ASK_SOURCE_RELAYED
        analysis[RELAYED_TEXT_KEY] = relayed_text or sl.ask
        if sender:
            analysis[RELAYED_FROM_KEY] = sender
        if cite_note:
            analysis[PM_TURN_REF_UNVERIFIED_KEY] = f"pm_turn_ref unverified: {cite_note}"
    else:
        record["pm_verbatims"] = [
            {k: v for k, v in (("text", t.get("text", t.get("prompt"))), ("turn", t.get("turn")), ("ts", t.get("ts"))) if v is not None}
            for t in turns
        ]
        cited_row = next((t for t in turns if t.get("turn_sha256")), None)
        if cited_row:
            record["em_analysis"][PM_TURN_REF_KEY] = f"{cited_row['source_session']} sha256:{cited_row['turn_sha256']}"
    record["em_analysis"][ASK_PARENT_KEY] = marker
    prose_block, context_paths = context
    if prose_block:
        record["em_analysis"][EM_BRIEF_KEY] = prose_block
    paths_value = em_context_paths_value(context_paths, repo_root)
    if paths_value is not None:
        record["em_analysis"][EM_CONTEXT_PATHS_KEY] = paths_value
    if route_pref is not None:
        record["em_analysis"].update(to_em_analysis(route_pref))
    if stop_after:
        record["em_analysis"][STOP_AFTER_KEY] = stop_after
    if blockers:
        record["em_analysis"][contract.STAGE_BLOCKERS_KEY] = contract.encode_stage_blockers(blockers)
    predecessor, carried = parent_carry
    if predecessor:
        record["em_analysis"][PREDECESSOR_RUN_KEY] = predecessor
    if carried:
        record["em_analysis"][CARRIED_NOTES_KEY] = json.dumps([dict(n) for n in carried], ensure_ascii=False)
    if sl.writes and sized is None:
        from coordinator_core.ops.dispatch_emit.sizing_fire import SLICE_WRITES_KEY

        record["em_analysis"][SLICE_WRITES_KEY] = "\n".join(sl.writes)
    if parent_rows is not None and (sl.rows or sized is None):
        record[rr.REGISTER_KEY] = {
            rr.SOURCES_KEY: sources,
            rr.ROWS_KEY: [dict(parent_rows[r]) for r in sl.rows],
        }
    if sized is not None:
        record["em_analysis"].pop(INTAKE_MARK_KEY, None)
        record["estimate"] = {"tshirt": sl.estimate, "provisional": True}
        record["route"] = _BASE_ROUTE_BY_TSHIRT[sl.estimate]
        record["status"] = "routed"
        record["exit_criterion"] = {
            "statement": sl.exit_criterion,
            "accepted": {
                "source": "apm",
                "apm_ruling": "fan_out decomposition: the component's exit criterion is part of the parent's accepted split",
                "ruling_ref": sized["ruling_ref"],
                "on": today,
                "mode": sized["mode"],
            },
        }
        if sized.get("mode"):
            record["interaction_mode"] = sized["mode"]
    if deliverable_id:
        record["deliverable_id"] = deliverable_id
    if family:
        record["family"] = family
    return record


def _redump_sizing(worktree: Path, rel: str, doc: Mapping) -> str:
    """`doc` as sizing YAML, keeping the abs-path citation marker on each path the file at `rel` already cited."""
    text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100000)
    try:
        old = (worktree / rel).read_text(encoding="utf-8")
    except OSError:
        return text
    return recite_marked_paths(old, text)


def _seam_ask(parent_rel: str, components: list[tuple[str, str]]) -> str:
    listing = "\n".join(f"- {label}: run {run_id}" for label, run_id in components)
    return (
        f"Seam pass for the fan-out of {parent_rel}. Every component run below has landed.\n{listing}\n"
        "Run `plan.seam_check` over the component plans, run the union of their targeted tests, and "
        "repair only cross-component drift. Do not redo or widen any component's work."
    )


def _fan_out_mode(parent: Mapping, params: Mapping) -> str:
    mode = parent.get("interaction_mode") or params.get(contract.INTERACTION_MODE_PARAM)
    if mode is None:
        from coordinator_core.ops.dispatch_emit.sizing_fire import _fleet_interaction_mode

        mode = _fleet_interaction_mode()
    if not isinstance(mode, str) or not mode.strip():
        raise _Refused("fan_out: the parent sizing records no interaction_mode and none is inherited")
    return mode.strip()


_JOIN_INPUT_KEYS = ("run_id", "repo")


def _in_a_parent_record(base: Path, run_id: str) -> bool:
    """True when some parent record under *base* lists *run_id* as one of its runs. Reads files only."""
    for rec in base.glob(contract.parent_record_rel("ask-parent-*")):
        try:
            text = rec.read_text(encoding="utf-8")
            if run_id not in text:
                continue
            runs = json.loads(text).get("runs", ())
        except (OSError, ValueError, AttributeError):
            continue
        if any(isinstance(r, Mapping) and r.get("run_id") == run_id for r in runs):
            return True
    return False


def _join_input(item: Any, i: int, base: Path) -> contract.ExternalInput:
    """One validated `join.inputs[i]`; a `repo` naming this repo reads as local (repo None)."""
    where = f"join.inputs[{i}]"
    if not isinstance(item, Mapping):
        raise _Refused(f"{where}: must be an object")
    unknown = contract.unknown_keys_refusal(where, item, _JOIN_INPUT_KEYS)
    if unknown:
        raise _Refused(unknown)
    run_id, repo = item.get("run_id"), item.get("repo")
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise _Refused(f"{where}: run_id must be a safe run id, got {run_id!r}")
    foreign: Optional[Path] = None
    if repo is not None:
        if not isinstance(repo, str) or not repo.strip() or not Path(repo).is_absolute() or not Path(repo).is_dir():
            raise _Refused(f"{where}: repo must be an existing absolute directory, got {repo!r}")
        try:
            same = Path(repo).resolve() == base.resolve()
        except OSError:
            same = False
        foreign = None if same else Path(repo)
    if foreign is not None:
        status = foreign / contract.status_rel(run_id)
        if not status.is_file():
            raise _Refused(
                f"{where}: run {run_id!r} is not known in {repo}; a foreign input is known only by {status.as_posix()}"
            )
        return contract.ExternalInput(run_id, str(foreign))
    if not (
        (base / contract.status_rel(run_id)).is_file()
        or (base / "scratch" / "warp" / run_id).is_dir()
        or _in_a_parent_record(base, run_id)
    ):
        raise _Refused(f"{where}: run {run_id!r} is not known in this repo (no status file, run directory or parent record)")
    return contract.ExternalInput(run_id)


def _read_join(params: Mapping, base: Path) -> tuple[dict, tuple[contract.ExternalInput, ...]]:
    """The asks arm's top-level `join` as (the join's asks item, its unlanded inputs).

    The item is a normal asks entry after every submitted ask; its inputs are validated before any write
    and only those not already landed are kept."""
    join, asks = params[contract.JOIN_PARAM], params.get("asks")
    if not isinstance(join, Mapping):
        raise _Refused("join: must be an object")
    if not isinstance(asks, list) or not asks:
        raise _Refused("asks/slices must be a non-empty list")
    unknown = contract.unknown_keys_refusal("join", join, contract.JOIN_ITEM_KEYS)
    if unknown:
        raise _Refused(unknown)
    inputs = join.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise _Refused("join.inputs must be a non-empty list of {run_id, repo?}")
    refs: dict[str, contract.ExternalInput] = {}
    for i, raw in enumerate(inputs):
        ref = _join_input(raw, i, base)
        refs.setdefault(contract.external_key(ref), ref)
    label = join.get("label")
    if label is not None and not isinstance(label, str):
        raise _Refused("join: label must be a string")
    label = (label or "").strip() or contract.JOIN_LABEL
    if any(isinstance(a, Mapping) and str(a.get("label") or "").strip() == label for a in asks):
        raise _Refused(f"join: label {label!r} is already an asks label")
    item = {k: v for k, v in join.items() if k != "inputs"}
    item["label"] = label
    item["after"] = list(range(len(asks)))
    pending = tuple(r for r in refs.values() if contract.external_status(base, r) != contract.STATUS_LANDED)
    return item, pending


def _merged_waiters(target: Path, parent_id: str) -> list[str]:
    """The parent ids a run's `join-waiters.json` lists once *parent_id* is merged in (a JSON list)."""
    try:
        held = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = []
    ids = [p for p in held if isinstance(p, str)] if isinstance(held, list) else []
    return ids if parent_id in ids else [*ids, parent_id]


STAGING_REL = ".coordinator-local/fanout-staging"
FANOUT_ABORTED = "The submission was not taken: the fan-out outran the hook budget and wrote nothing. Re-submit."


class FanoutLedger:
    """Every path a fan-out may have created, removable by a thread other than the writer.

    The writer `claim`s a path before writing it and `verify`s after; `rollback` from any thread closes the
    ledger and unlinks every claimed path without waiting on the writer, and a write landing after the close
    is unlinked by the writer's own `verify`. `commit` seals the ledger so a later `rollback` removes nothing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: list[Path] = []
        self._dirs: list[Path] = []
        self._images: list[tuple[Path, Optional[bytes]]] = []
        self._closed = False
        self._committed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def committed(self) -> bool:
        return self._committed

    def claim(self, path: Path) -> None:
        with self._lock:
            if self._closed:
                raise _Refused(FANOUT_ABORTED)
            self._paths.append(path)

    def claim_dir(self, directory: Path) -> None:
        """A directory removed (when empty) on rollback."""
        with self._lock:
            if self._closed:
                raise _Refused(FANOUT_ABORTED)
            self._dirs.append(directory)

    def claim_preimage(self, path: Path) -> None:
        """Claim a file the writer is about to replace or delete: its bytes (or absence) are restored on rollback."""
        with self._lock:
            if self._closed:
                raise _Refused(FANOUT_ABORTED)
            try:
                image: Optional[bytes] = path.read_bytes()
            except FileNotFoundError:
                image = None
            self._images.append((path, image))

    def _restore(self, path: Path) -> None:
        for held, image in reversed(self._images):
            if held != path:
                continue
            if image is None:
                path.unlink(missing_ok=True)
                return
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.restore")
            tmp.write_bytes(image)
            os.replace(tmp, path)
            return
        path.unlink(missing_ok=True)

    def verify(self, path: Path) -> None:
        if self._closed:
            self._restore(path)
            raise _Refused(FANOUT_ABORTED)

    def commit(self) -> None:
        with self._lock:
            if self._closed:
                raise _Refused(FANOUT_ABORTED)
            self._committed = True

    def rollback(self) -> bool:
        """Close and restore everything claimed; False when the fan-out had already committed."""
        with self._lock:
            if self._committed:
                return False
            self._closed = True
            paths, dirs = list(self._paths), list(self._dirs)
            images = list(self._images)
        for path, _image in reversed(images):
            try:
                self._restore(path)
            except OSError:
                pass
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # a writer blocked inside the write holds the file open; its own verify unlinks it
        for directory in dirs:
            try:
                directory.rmdir()
            except OSError:
                pass
        return True


def _stage_text(target: Path, text: str) -> None:
    """Write `text` to a new staging file; nothing under a record home exists until publish."""
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        view = memoryview(text.encode("utf-8"))
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def fanout(
    params: dict, root: Path, abort: Optional[Callable[[], bool]] = None, ledger: Optional[FanoutLedger] = None
) -> dict:
    """Partition, mint and write one multi-ask submission; see the module docstring.

    `abort`, when given, is polled between writes of the asks arm; once true every file this call
    created is removed and the call refuses with `FANOUT_ABORTED`. A `ledger` lets another thread
    roll the writes back at once instead of waiting for the next poll.

    Returns the frozen reply keys (`parent_id`, `runs`) plus `ready` (`[{run_id, sizing}]`, the runs
    firable now, submission order) and `fire` (one `Workflow` call string per ready run, same order).
    A refusal returns `{exit_code: 1, applied: False, error}` having written nothing.
    """
    try:
        return _fanout(params, Path(root), abort, ledger)
    except _Refused as exc:
        return _err(str(exc))


def _str_list(value: Any, where: str, key: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise _Refused(f"{where}: {key} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _read_sizings(
    params: Mapping,
) -> list[tuple[str, str, Optional[tuple[str, ...]], Optional[int], list[str], list[str]]]:
    """The sizings arm items as (sizing path, label, writes, wave, ids, blocked_by); waves must not decrease."""
    raw = params.get("sizings")
    if not isinstance(raw, list) or not raw:
        raise _Refused("sizings must be a non-empty list")
    out = []
    top_wave: Optional[int] = None
    for i, item in enumerate(raw):
        where = f"sizings[{i}]"
        if not isinstance(item, Mapping):
            raise _Refused(f"{where}: must be an object")
        rel = item.get("sizing")
        if not isinstance(rel, str) or not rel.strip():
            raise _Refused(f"{where}: sizing must be a non-empty path string")
        label = item.get("label")
        if label is not None and not isinstance(label, str):
            raise _Refused(f"{where}: label must be a string")
        wave = item.get("wave")
        if wave is not None:
            if isinstance(wave, bool) or not isinstance(wave, int) or wave < 0:
                raise _Refused(f"{where}: wave must be an integer >= 0")
            if top_wave is not None and wave < top_wave:
                raise _Refused(f"{where}: wave {wave} is lower than an earlier item's wave {top_wave}; order items by wave")
            top_wave = wave
        out.append((
            rel.strip(), (label or "").strip() or f"sizing-{i + 1}", _writes(item.get("writes"), where), wave,
            _str_list(item.get(contract.ITEM_IDS_KEY), where, contract.ITEM_IDS_KEY),
            _str_list(item.get(contract.ITEM_BLOCKED_BY_KEY), where, contract.ITEM_BLOCKED_BY_KEY),
        ))
    return out


def _writes_or_inferred(worktree: Path, rel: str, writes: Optional[tuple[str, ...]]) -> Optional[tuple[str, ...]]:
    """Declared `writes` as given; for an undeclared item the sizing's plan-spine writes
    (`sibling_footprint.inferred_writes`). An unreadable sizing or an empty inference stays None; the
    stamping loop below refuses an unreadable sizing."""
    if writes is not None:
        return writes
    from coordinator_core.ops.dispatch_emit import sibling_footprint

    try:
        inferred = sibling_footprint.inferred_writes(worktree, _load_parent(worktree, rel))
    except _Refused:
        return None
    return inferred or None


def _held_on(i: int, holds: Mapping, items: Sequence, run_ids: Sequence[str]) -> str:
    """The blocker id item `i` waits on: its out-of-fan-out id, or the run id of the held sibling it chains on."""
    reason = holds.get(i, "")
    via = getattr(reason, "via", "")
    if via:
        owner = next((j for j, it in enumerate(items) if via in it[4]), None)
        if owner is not None:
            return run_ids[owner]
    return contract.held_on_of(reason)


def _spool_held_slices(
    params: Mapping, worktree: Path, runs: Sequence[contract.SiblingRun]
) -> tuple[list[dict], Optional[str]]:
    """Spool one held `{sizing}` entry per held run, blocked on its blocker's landing.

    The held drain fires the entry when the blocker clears; a run chained on a held sibling is blocked on that
    sibling run's landing. Returns `(minted, error)`; a failed spool is reported, never raised, because the
    parent record is already written; the reply then names the held slices to fire by hand."""
    from coordinator_core.ask_spool import held

    sid = str(params.get("session_id") or resolve_current_session_id(worktree) or "fanout")
    minted: list[dict] = []
    try:
        for run in runs:
            ident = run.held_on if run.status == contract.STATUS_HELD else ""
            if not ident:
                continue
            payload = {
                "tool_name": "Workflow",
                "session_id": sid,
                "cwd": str(worktree),
                "tool_use_id": f"fanout-held-{run.run_id}",
                "tool_input": {"name": "ask", "args": {"sizing": run.slice_sizing}},
            }
            spool_id = held.hold(
                worktree, payload, [contract.held_blocker(ident)], session_id=sid,
                tool_use_id=payload["tool_use_id"], reason="fanout-held-slice",
            )
            minted.append({"run_id": run.run_id, "spool_id": spool_id, "blocker": ident})
    except (OSError, ValueError) as exc:
        return minted, f"{type(exc).__name__}: {exc}"
    return minted, None


FIRE_RUN_ID_PARAM = "fire_run_id"


def _link_fire_run(
    worktree: Path, fire_run_id: str, record_json: Mapping, ledger: Optional[FanoutLedger] = None
) -> None:
    """Write the firing run's tracked parent copy so a run_id-keyed sibling read resolves the fan-out.

    A copy the run already holds (it is itself a fan-out slice) is left untouched. A `ledger` claims the
    copy so a rollback removes it.
    """
    copy = worktree / contract.run_parent_copy_rel(fire_run_id)
    if copy.exists():
        return
    if ledger is not None:
        ledger.claim(copy)
        ledger.claim_dir(copy.parent)
    copy.parent.mkdir(parents=True, exist_ok=True)
    claimed_write.create_exclusive(copy, json.dumps(record_json, indent=2) + "\n")
    if ledger is not None:
        ledger.verify(copy)


RECONCILE_PARAM = "reconcile"
DRY_RUN_PARAM = "dry_run"
MODE_RECONCILE = "reconcile"
MODE_SUPERSEDE = "supersede"
_STARTED_STATUSES = (contract.STATUS_RUNNING, contract.STATUS_LANDED, contract.STATUS_HALTED)


def _read_reconcile(params: Mapping) -> Optional[tuple[str, str]]:
    """The sizings arm's `reconcile` param as (parent id, mode); None when absent."""
    raw = params.get(RECONCILE_PARAM)
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise _Refused(f"{RECONCILE_PARAM} must be an object {{parent_id, mode}}")
    pid, mode = raw.get("parent_id"), raw.get("mode")
    if not isinstance(pid, str) or not safe_id(pid):
        raise _Refused(f"{RECONCILE_PARAM}.parent_id must be a safe parent id, got {pid!r}")
    if mode not in (MODE_RECONCILE, MODE_SUPERSEDE):
        raise _Refused(f"{RECONCILE_PARAM}.mode must be {MODE_RECONCILE!r} or {MODE_SUPERSEDE!r}, got {mode!r}")
    return pid, mode


def _read_parent_record(worktree: Path, parent_id: str) -> Optional[contract.ParentRecord]:
    """The parent record of `parent_id`, None when absent; an unreadable one is refused."""
    path = worktree / contract.parent_record_rel(parent_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return contract.ParentRecord.from_json(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _Refused(f"parent record {path.as_posix()} is unreadable: {exc}") from exc


def _unstarted(worktree: Path, run_id: str) -> bool:
    """True when the run's own status file records no start (absent, or still ready or waiting)."""
    return contract.external_status(worktree, contract.ExternalInput(run_id)) not in _STARTED_STATUSES


def _fanout_sizings(
    params: Mapping,
    worktree: Path,
    confirm: bool,
    abort: Optional[Callable[[], bool]] = None,
    ledger: Optional[FanoutLedger] = None,
) -> dict:
    """The sizings arm: sibling runs over existing planned sizings, each stamped with its marker.

    The parent record and every stamp are staged, then published through a `FanoutLedger` parent record
    first, so a failure restores each sizing and removes the record. Sizings already stamped by one
    parent id are recognised as that campaign's own (see `reconcile`); a held marker that is not is refused.
    """
    items = _read_sizings(params)
    reconcile = _read_reconcile(params)
    dry_run = params.get(DRY_RUN_PARAM, False)
    if not isinstance(dry_run, bool):
        raise _Refused(f"{DRY_RUN_PARAM} must be a boolean")
    fire_run_id = params.get(FIRE_RUN_ID_PARAM)
    if fire_run_id is not None and (not isinstance(fire_run_id, str) or not safe_id(fire_run_id)):
        raise _Refused(f"{FIRE_RUN_ID_PARAM} must be a safe run id, got {fire_run_id!r}")
    inherited = params.get(contract.INTERACTION_MODE_PARAM)
    if inherited is not None and (not isinstance(inherited, str) or not inherited.strip()):
        raise _Refused(f"{contract.INTERACTION_MODE_PARAM} must be a non-empty string")
    mode = params.get(contract.EDGES_FROM_PARAM)
    if mode is not None and mode != contract.EDGES_FROM_BLOCKED_BY:
        raise _Refused(f"{contract.EDGES_FROM_PARAM} must be absent or {contract.EDGES_FROM_BLOCKED_BY!r}")
    slices = [
        contract.AskSlice(label, rel, (), _writes_or_inferred(worktree, rel, writes), wave)
        for rel, label, writes, wave, _i, _b in items
    ]
    holds: dict[int, str] = {}
    if mode is None:
        edges = contract.after_edges(slices)
    else:
        try:
            edges, holds = contract.blocked_by_edges(
                [it[4] for it in items], [it[5] for it in items], [it[2] for it in items]
            )
        except ValueError as exc:
            raise _Refused(str(exc)) from exc

    docs: list[dict] = []
    held_markers: list[Optional[tuple[str, str]]] = []
    for i, (rel, _label, *_rest) in enumerate(items):
        doc = _load_parent(worktree, rel)
        edge = doc.get("plan")
        if not isinstance(edge, str) or not edge.strip():
            raise _Refused(f"sizings[{i}] {rel!r} has no plan edge")
        analysis = doc.get("em_analysis")
        if analysis is None:
            analysis = doc["em_analysis"] = {}
        if not isinstance(analysis, dict):
            raise _Refused(f"sizings[{i}] {rel!r}: em_analysis is not a mapping")
        held = analysis.get(ASK_PARENT_KEY)
        parsed = contract.parse_ask_parent(held) if held else None
        if held and parsed is None:
            raise _Refused(already_carries_message(i, rel, held))
        docs.append(doc)
        held_markers.append(parsed)

    def _held_message(i: int) -> str:
        return already_carries_message(i, items[i][0], docs[i]["em_analysis"].get(ASK_PARENT_KEY))

    marked = [i for i, m in enumerate(held_markers) if m is not None]
    parent_ids = {held_markers[i][0] for i in marked}
    if len(parent_ids) > 1:
        first = held_markers[marked[0]][0]
        raise _Refused(_held_message(next(i for i in marked if held_markers[i][0] != first)))
    own_id = next(iter(parent_ids), None)
    if reconcile is not None:
        if own_id is not None and own_id != reconcile[0]:
            raise _Refused(_held_message(marked[0]))
        own_id = reconcile[0]

    def _stamp_text(i: int, parent_id: str, run_id: str) -> str:
        nonlocal inherited
        rel = items[i][0]
        doc = docs[i]
        doc["em_analysis"][ASK_PARENT_KEY] = contract.ask_parent_marker(parent_id, run_id)
        if not doc.get("interaction_mode"):
            if inherited is None:
                from coordinator_core.ops.dispatch_emit.sizing_fire import _fleet_interaction_mode

                inherited = _fleet_interaction_mode()
            if inherited is None:
                raise _Refused(f"sizings[{i}] {rel!r} records no interaction_mode and the fan-out inherits none")
            doc["interaction_mode"] = inherited.strip()
        errors = validate_frontmatter(doc, _SIZING_SCHEMA_PATH)
        if errors:
            raise _Refused(f"sizings[{i}] {rel!r} failed schema validation: {format_validation_errors(errors)}")
        return _redump_sizing(worktree, rel, doc)

    def _strip_text(i: int) -> str:
        docs[i]["em_analysis"].pop(ASK_PARENT_KEY, None)
        return _redump_sizing(worktree, items[i][0], docs[i])

    record: Optional[contract.ParentRecord] = None
    if own_id is not None:
        record = _read_parent_record(worktree, own_id)
        if record is None and reconcile is not None and reconcile[1] == MODE_RECONCILE and not marked:
            raise _Refused(f"{RECONCILE_PARAM}: no submitted sizing carries a marker of parent {own_id}")
        if record is None and reconcile is None and len(marked) < len(items):
            raise _Refused(_held_message(marked[0]))
    if record is not None:
        by_sizing = {r.slice_sizing: r for r in record.runs}
        if set(by_sizing) != {rel for rel, *_r in items} or len(by_sizing) != len(items):
            raise _Refused(_held_message(marked[0]) if marked else f"parent {own_id} lists other sizings than this submission")
        for i in marked:
            if held_markers[i][1] != by_sizing[items[i][0]].run_id:
                raise _Refused(_held_message(i))

    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    parent_id = own_id or f"ask-parent-{stamp}-{uuid.uuid4().hex[:6]}"
    if record is not None:
        by_sizing = {r.slice_sizing: r.run_id for r in record.runs}
        run_ids = [by_sizing[rel] for rel, *_r in items]
    else:
        run_ids = [
            held_markers[i][1] if held_markers[i] is not None else f"ask-{stamp}-{uuid.uuid4().hex[:6]}"
            for i in range(len(items))
        ]

    if record is not None:
        runs = record.runs
        confirm = record.confirm_split
    else:
        runs = tuple(
            contract.SiblingRun(
                run_id=run_ids[i],
                label=label,
                after=tuple(run_ids[j] for j in edges[i]),
                slice_sizing=rel,
                status=(
                    contract.STATUS_HELD if i in holds
                    else contract.STATUS_AFTER if edges[i] else contract.STATUS_READY
                ),
                hold_reason=holds.get(i, ""),
                held_on=_held_on(i, holds, items, run_ids),
            )
            for i, (rel, label, *_rest) in enumerate(items)
        )
    parent_path = worktree / contract.parent_record_rel(parent_id)
    record_json = contract.ParentRecord(parent_id, runs, confirm).to_json()
    supersede = reconcile is not None and reconcile[1] == MODE_SUPERSEDE
    plan: list[tuple[str, Path, Optional[str]]] = []
    if supersede:
        if record is not None:
            statuses = {r.run_id: contract.external_status(worktree, contract.ExternalInput(r.run_id)) for r in runs}
            started = [(rid, st) for rid, st in statuses.items() if st in _STARTED_STATUSES]
            if started:
                raise _Refused(
                    f"{RECONCILE_PARAM}: parent {parent_id} has started runs "
                    + ", ".join(f"{rid} ({st})" for rid, st in started)
                    + "; supersede refuses"
                )
        plan += [("replace", worktree / items[i][0], _strip_text(i)) for i in marked]
        if record is not None:
            plan.append(("delete", parent_path, None))
    else:
        if record is None:
            plan.append(("create", parent_path, json.dumps(record_json, indent=2) + "\n"))
        plan += [
            ("replace", worktree / items[i][0], _stamp_text(i, parent_id, run_ids[i]))
            for i in range(len(items)) if held_markers[i] is None
        ]
    replayed = record is not None and not supersede
    if reconcile is not None:
        ready: list[contract.SiblingRun] = []
    else:
        ready = [r for r in runs if r.status == contract.STATUS_READY and _unstarted(worktree, r.run_id)]
    if dry_run:
        return {
            "exit_code": 0,
            "applied": False,
            "dry_run": True,
            "parent_id": parent_id,
            "would_write": [p.relative_to(worktree).as_posix() for _k, p, _t in plan],
            "ready": [],
            "fire": [],
        }

    ledger = ledger or FanoutLedger()

    def _check_abort() -> None:
        if abort is not None and abort():
            raise _Refused(FANOUT_ABORTED)

    stage_dir = worktree / STAGING_REL / parent_id
    try:
        ledger.claim_dir(stage_dir)
        ledger.claim_dir(stage_dir.parent)
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged: list[tuple[str, Path, Optional[Path]]] = []
        for n, (kind, dest, text) in enumerate(plan):
            if text is None:
                staged.append((kind, dest, None))
                continue
            _check_abort()
            src = stage_dir / f"{n}.stage"
            ledger.claim(src)
            _stage_text(src, text)
            ledger.verify(src)
            staged.append((kind, dest, src))
        for kind, dest, src in staged:
            _check_abort()
            if kind == "create":
                ledger.claim_dir(dest.parent)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    raise _Refused(f"already exists: {dest.name}")
                ledger.claim(dest)
                os.replace(src, dest)
            elif kind == "replace":
                ledger.claim_preimage(dest)
                os.replace(src, dest)
            else:
                ledger.claim_preimage(dest)
                dest.unlink(missing_ok=True)
            ledger.verify(dest)
            declare_write(str(dest))
        if fire_run_id is not None and not supersede:
            _check_abort()
            _link_fire_run(worktree, fire_run_id, record_json, ledger)
        _check_abort()
        ledger.commit()
    except BaseException:
        ledger.rollback()
        raise
    shutil.rmtree(stage_dir, ignore_errors=True)
    try:
        stage_dir.parent.rmdir()
    except OSError:
        pass
    if supersede:
        return {
            "exit_code": 0,
            "applied": True,
            "superseded": parent_id,
            "stripped": [items[i][0] for i in marked],
            "ready": [],
            "fire": [],
        }
    spooled, spool_error = ([], None) if reconcile is not None or (replayed and not plan) else _spool_held_slices(params, worktree, runs)
    return {
        "exit_code": 0,
        "applied": True,
        **contract.FanoutReply(parent_id, runs).to_json(),
        "ready": [{"run_id": r.run_id, "sizing": r.slice_sizing} for r in ready],
        "fire": [fire_command(r.slice_sizing) for r in ready],
        **({"replayed": True} if replayed and reconcile is None else {}),
        **({"reconciled": True} if reconcile is not None else {}),
        **({"held_spool": spooled} if spooled else {}),
        **({"held_spool_error": spool_error, "held_spool_fire_by_hand": [r.slice_sizing for r in runs if r.status == contract.STATUS_HELD and r.run_id not in {m["run_id"] for m in spooled}]} if spool_error else {}),
        contract.HELD_KEY: [
            {"run_id": r.run_id, "label": r.label, "reason": r.hold_reason}
            for r in runs if r.status == contract.STATUS_HELD
        ],
    }


def _fanout(
    params: Mapping, root: Path, abort: Optional[Callable[[], bool]] = None, ledger: Optional[FanoutLedger] = None
) -> dict:
    confirm = params.get("confirm_split", False)
    if not isinstance(confirm, bool):
        raise _Refused("confirm_split must be a boolean")
    if params.get(contract.JOIN_PARAM) is not None and params.get("asks") is None:
        raise _Refused(f"{contract.JOIN_PARAM} rides the asks arm only")
    if params.get("sizings") is not None:
        if params.get("asks") is not None or params.get("slices") is not None:
            raise _Refused("pass exactly one of asks, slices or sizings")
        return _fanout_sizings(params, main_worktree_root(root), confirm, abort, ledger)
    fan_out = params.get(contract.FAN_OUT_PARAM, False)
    if not isinstance(fan_out, bool):
        raise _Refused(f"{contract.FAN_OUT_PARAM} must be a boolean")
    if fan_out and params.get("slices") is None:
        raise _Refused(f"{contract.FAN_OUT_PARAM} needs the slices arm")
    worktree = main_worktree_root(root)
    digest = minted_parent.asks_digest(params) if params.get("asks") is not None and not fan_out else None
    join_pending: tuple[contract.ExternalInput, ...] = ()
    if params.get(contract.JOIN_PARAM) is not None:
        join_item, join_pending = _read_join(params, worktree)
        params = {**params, "asks": [*params["asks"], join_item]}
    slices, parent_rel = _read_slices(params, fan_out, root)
    cwd = str(root)

    parent_doc: Optional[dict] = None
    if parent_rel is None:
        parent_row_ids = [f"R{i + 1}" for i in range(len(slices))]
        parent_rows = None
    else:
        parent_doc = _load_parent(worktree, parent_rel)
        by_id = {str(r[rr.ROW_ID]): r for r in _parent_rows(parent_doc)}
        parent_row_ids = list(by_id)
        parent_rows = by_id
    refusal = contract.ledger_partition(parent_row_ids, slices)
    if refusal:
        raise _Refused(refusal)

    sid = params.get("session_id") or resolve_current_session_id(Path(cwd))
    log_cwd = params.get("session_root") or cwd
    pm_items = [i for i, sl in enumerate(slices) if sl.source == ASK_SOURCE_PM]
    parent_turns, recorded = _verbatim_turns(parent_doc, sid, log_cwd) if parent_rel is not None or pm_items else ([], [])
    baton_read: Optional[tuple[str, list[dict]]] = None
    cited: dict[int, dict] = {}
    unverified: dict[int, str] = {}
    for i in pm_items:
        ref = _pm_turn_ref(params["asks"][i], f"asks[{i}]") if params.get("asks") is not None else None
        if ref is not None:
            row = _cited_turn_verbatim(params["asks"][i]["ask"], ref, str(log_cwd))
            if row is not None:
                cited[i] = row
            else:
                unverified[i] = f"session {ref[0]} turn {ref[1]} does not hold this text byte-for-byte"
                slices[i] = dataclasses.replace(slices[i], source=ASK_SOURCE_RELAYED)
            continue
        if not parent_turns and not _slice_turns(slices[i], recorded):
            if baton_read is None:
                baton_read = _baton_origin_turns(params, worktree, str(log_cwd))
            proven = _baton_proven_verbatim(slices[i].ask, *baton_read)
            if proven is not None:
                recorded = [proven, *recorded]
                continue
            raise _Refused(
                f"asks[{i}]: source pm, but its text holds no PM turn this session recorded. "
                "Accepted pm shape: ask = the recorded PM turn verbatim, optionally with slice text "
                "appended or prepended (that text goes to the slice's context). "
                "Mark it relayed, or submit from the session the PM spoke in."
            )
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    parent_hex = uuid.uuid4().hex[:6]
    parent_id = f"ask-parent-{stamp}-{parent_hex}"
    today = date.today().isoformat()
    sized: Optional[dict] = None
    deliverable_id: Optional[str] = None
    if fan_out:
        carriers = [sl for sl in slices if sl.label == contract.SEAM_PASS_LABEL]
        components = [sl for sl in slices if sl.label != contract.SEAM_PASS_LABEL]
        if len(carriers) > 1 or not components:
            raise _Refused("fan_out needs at least one component and at most one seam-pass slice")
        parent_ec = parent_doc.get("exit_criterion") if parent_doc else None
        statement = parent_ec.get("statement") if isinstance(parent_ec, Mapping) else None
        if not isinstance(statement, str) or not statement.strip():
            raise _Refused("fan_out: the parent sizing records no exit_criterion statement for the seam pass")
        deliverable_id = parent_doc.get("deliverable_id") or None
        sized = {"ruling_ref": parent_id, "mode": _fan_out_mode(parent_doc, params)}
        run_ids = [f"ask-{stamp}-{uuid.uuid4().hex[:6]}" for _ in range(len(components) + 1)]
        comp_runs = run_ids[:-1]
        edges = contract.after_edges(components)
        edges[len(components)] = tuple(range(len(components)))
        slices = components + [contract.AskSlice(
            contract.SEAM_PASS_LABEL,
            _seam_ask(parent_rel, [(sl.label, r) for sl, r in zip(components, comp_runs)]),
            carriers[0].rows if carriers else (), None,
            estimate=contract.SEAM_PASS_TSHIRT, exit_criterion=statement.strip(),
        )]
    else:
        run_ids = [f"ask-{stamp}-{uuid.uuid4().hex[:6]}" for _ in slices]
        edges = contract.after_edges(slices)

    empty_projection = _empty_child_refusal(parent_rows, slices)
    if empty_projection:
        raise _Refused(empty_projection)

    relay = _relay_fields(params, len(slices))
    route_prefs = _route_fields(params, len(slices))
    appended = {
        i: _split_pm_ask(sl.ask, recorded)[1]
        for i, sl in enumerate(slices)
        if sl.source == ASK_SOURCE_PM and not parent_turns and i not in cited
    }
    contexts = _context_fields(params, len(slices), appended)
    stop_afters = _stop_after_fields(params, len(slices))
    families = _family_fields(params, len(slices))

    sources = None
    if parent_doc is not None:
        parent_register = parent_doc.get(rr.REGISTER_KEY)
        sources = (parent_register.get(rr.SOURCES_KEY) if isinstance(parent_register, Mapping) else None) or [
            {"doc": parent_rel, "ref": "split parent"}
        ]
    parent_carry = _parent_carry(worktree, parent_rel)
    records: list[tuple[str, str]] = []
    for i, sl in enumerate(slices):
        slug = _slug(sl.label) or f"slice-{i + 1}"
        rel = output_tree_layout.write_rel(
            Path(home_dir('', 'sizings')).as_posix(), f"{today}-{parent_hex}-{i + 1}-{slug}.yaml"
        )
        record = _slice_record(
            sl, name=f"{sl.label}"[:60],
            turns=parent_turns or ([cited[i]] if i in cited else _slice_turns(sl, recorded)),
            cite_note=unverified.get(i),
            marker=contract.ask_parent_marker(parent_id, run_ids[i]),
            today=today, parent_rows=parent_rows, sources=sources,
            sender=relay[i][0], relayed_text=relay[i][1], route_pref=route_prefs[i],
            context=contexts[i], stop_after=stop_afters[i],
            sized=sized, deliverable_id=deliverable_id if sized and sl.label == contract.SEAM_PASS_LABEL else None,
            repo_root=root,
            family=families[i] or named_family(worktree, [sl.ask, relay[i][1] or "", contexts[i][0] or ""])[0],
            blockers=(*(("run_end", run_ids[j]) for j in edges[i]), *sl.after_run),
            parent_carry=parent_carry,
        )
        errors = validate_frontmatter(record, _SIZING_SCHEMA_PATH)
        if errors:
            raise _Refused(f"slice {sl.label!r} failed schema validation: {format_validation_errors(errors)}")
        records.append((rel, dump_sizing(record)))

    runs = tuple(
        contract.SiblingRun(
            run_id=run_ids[i],
            label=sl.label,
            after=tuple(run_ids[j] for j in edges[i]),
            slice_sizing=records[i][0],
            status=contract.STATUS_AFTER if edges[i] else contract.STATUS_READY,
            after_external=join_pending if join_pending and i == len(slices) - 1 else (),
        )
        for i, sl in enumerate(slices)
    )
    waiters: dict[Path, str] = {}
    for ref in join_pending:
        if ref.repo is None:
            target = worktree / contract.join_waiters_rel(ref.run_id)
            waiters[target] = json.dumps(_merged_waiters(target, parent_id)) + "\n"

    ledger = ledger or FanoutLedger()
    parent_path = worktree / contract.parent_record_rel(parent_id)
    digest_path = worktree / minted_parent.digest_rel(digest) if digest is not None else None

    def _check_abort() -> None:
        if abort is not None and abort():
            raise _Refused(FANOUT_ABORTED)

    def _stage(target: Path, text: str) -> None:
        _check_abort()
        ledger.claim(target)
        _stage_text(target, text)
        ledger.verify(target)

    stage_dir = worktree / STAGING_REL / parent_id
    try:
        ledger.claim_dir(stage_dir.parent)
        ledger.claim_dir(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged: list[tuple[Path, Path]] = []
        for n, (rel, text) in enumerate(records):
            staged.append((stage_dir / f"{n}.yaml", worktree / rel))
            _stage(staged[-1][0], text)
        staged.append((stage_dir / "parent.json", parent_path))
        record_json = contract.ParentRecord(parent_id, runs, confirm).to_json()
        _stage(staged[-1][0], json.dumps(record_json, indent=2) + "\n")
        for n, (dest, text) in enumerate(waiters.items()):
            staged.append((stage_dir / f"w{n}.json", dest))
            _stage(staged[-1][0], text)
        if digest_path is not None:
            staged.append((stage_dir / "digest.json", digest_path))
            _stage(staged[-1][0], json.dumps({"parent_id": parent_id, "minted_at": time.time()}) + "\n")
            ledger.claim_dir(digest_path.parent)
        ledger.claim_dir(parent_path.parent)
        for src, dest in staged:
            _check_abort()
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest in waiters or dest == digest_path:
                # a waiters file may predate this call and hold other parents; a digest entry may name a parent
                # that cannot be reused; rollback must not unlink one that predates this call
                if not dest.exists():
                    ledger.claim(dest)
                os.replace(src, dest)
                ledger.verify(dest)
                continue
            ledger.claim(dest)
            if dest.exists():
                raise _Refused(f"already exists: {dest.name}")
            os.replace(src, dest)
            ledger.verify(dest)
            declare_write(str(dest))
        _check_abort()
        ledger.commit()
    except BaseException:
        ledger.rollback()
        raise
    shutil.rmtree(stage_dir, ignore_errors=True)
    try:
        stage_dir.parent.rmdir()
    except OSError:
        pass
    carried = parent_turns or [t for sl in slices for t in _slice_turns(sl, recorded)]
    nums = [t["turn"] for t in carried if isinstance(t.get("turn"), int) and not isinstance(t.get("turn"), bool)]
    turn_no = max(nums) if nums else None
    if sid and turn_no is not None:
        baton_pm_turns.mark_sized_through(turn_no, session_id=sid, cwd=cwd)

    ready = [r for r in runs if r.status == contract.STATUS_READY]
    reply = contract.FanoutReply(parent_id, runs).to_json()
    return {
        "exit_code": 0,
        "applied": True,
        **reply,
        "writer_root": str(worktree),
        "ready": [{"run_id": r.run_id, "sizing": r.slice_sizing} for r in ready],
        "fire": [fire_command(r.slice_sizing) for r in ready],
    }


@register_op(contract.FANOUT_OP)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.ask_fanout" handler: `fanout` over the repo root. Params as `fanout`, plus
    optional session_id."""
    if repo_root is None:
        return _err("dispatch.ask_fanout: repo_root is required")
    return fanout(params, repo_root)
