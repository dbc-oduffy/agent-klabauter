"""Contract of the distinct-plan bind: op names and params, the bind record, the bound-plan reader, and
the read-only checks of a draft. Nothing here writes a file or spawns a process."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run, run_hold, run_lineage
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
from coordinator_core.ops.dispatch_emit.requirements_ledger import CARRIED_HOP_CAP, RUN_FILE, read_run
from coordinator_core.ops.dispatch_emit.research_belt_gate_op import _forward_pointers
from coordinator_core.ops.dispatch_emit.spine_read import (
    NON_DISPATCHABLE_DISPOSITIONS,
    UNDECLARED,
    load_frontmatter_doc,
    load_rows_memo,
    read_spine,
    with_canonical_disposition,
)

OP_PREFLIGHT_DISTINCT_PLAN = "dispatch.preflight_distinct_plan"
OP_BIND_DISTINCT_PLAN = "dispatch.bind_distinct_plan"
OP_STAGE_BOUND_PLAN = "dispatch.stage_bound_plan"

#: (name, type, required) of each op param.
PREFLIGHT_PARAMS = (
    ("run_id", "str", True),
    ("draft_path", "str", True),
    ("plan_sha256", "str", True),
)
BIND_PARAMS = (*PREFLIGHT_PARAMS, ("scope_approval_id", "str", False))
STAGE_PARAMS = (
    ("run_id", "str", True),
    ("plan_sha256", "str", True),
    ("rows", "str_list", False),
)

#: Record files in the run's record dir.
BIND_FILE = "plan-bind.json"
BOUND_RECEIPT_FILE = "bound-stage-receipt.json"

STATE_PENDING = "pending"
STATE_BOUND = "bound"
#: Keys of `plan-bind.json`. `chain` is every run id; `carried` is a list of objects, each naming its origin;
#: `scope_approval_id` and `previous_plan_edge` may be null.
RECORD_FIELDS = (
    "state", "bind_id", "plan_path", "plan_sha256", "source_path", "scope_approval_id",
    "previous_plan_edge", "chain", "carried",
)

#: Blocker names `bind_blockers` reports.
BLOCKER_NOT_HALTED = "run-not-halted"
BLOCKER_LIVE = "run-live"
BLOCKER_HELD = "run-held"
BLOCKER_SIZING = "sizing-mismatch"
BLOCKER_DESTINATION = "destination-taken"
BLOCKER_UNDATED = "draft-undated"
BLOCKER_SPINE = "draft-unreadable"
BLOCKER_APPROVAL = "scope-approval-missing"
BLOCKER_CHAIN_CAP = "chain-over-cap"
BLOCKER_CHAIN_MEMBER = "chain-member-unreadable"
BLOCKER_BOUND_ELSEWHERE = "bound-to-another-sha"
BLOCKER_BIND_RECORD = "bind-record-malformed"
BLOCKER_LINE_ENDINGS = "draft-mixed-line-endings"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_NODE_ID = r"[A-Za-z0-9_./\\-]+\.py(?:::[A-Za-z_]\w*)+(?:\[[^\]\s]*\])?"
_LIST_KEY = r"(?<![`\w])evidence_ids[ \t]*:"
_EVIDENCE_TOKEN = re.compile(rf"(?P<node>{_NODE_ID})|(?P<key>{_LIST_KEY})")
_EVIDENCE_MENTION = re.compile(r"evidence[ _-]ids?\b", re.IGNORECASE)
_LIST_ITEM = re.compile(r"[ \t]*-[ \t]+(.+?)[ \t]*$")
_EVIDENCE_FIELDS = ("acceptance", "test_criterion", "body")


class PlanBindRefused(ValueError):
    """A refusal; `blocker` is its name."""

    def __init__(self, message: str, blocker: str = "") -> None:
        super().__init__(message)
        self.blocker = blocker


class BindRecordMalformed(PlanBindRefused):
    """`plan-bind.json` exists and is not a bind record."""


@dataclass(frozen=True)
class BoundPlan:
    run_id: str
    plan_path: str
    plan_sha256: str
    bind_id: str
    source_path: str
    scope_approval_id: Optional[str]
    previous_plan_edge: Optional[str]
    chain: tuple[str, ...]


@dataclass(frozen=True)
class Draft:
    """A pinned off-tree draft: the bytes that were hashed."""

    path: Path
    sha256: str
    data: bytes

    @property
    def text(self) -> str:
        return self.data.decode("utf-8").replace("\r\n", "\n")


def holds_pinned(data: bytes, sha256: str) -> bool:
    """True when `data` is the bytes pinned by `sha256`, or their git checkout with LF line endings.

    trap: `.gitattributes` checks a CRLF draft out as LF, so the raw hash alone refuses a committed bound plan."""
    if hashlib.sha256(data).hexdigest() == sha256:
        return True
    crlf = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return hashlib.sha256(crlf).hexdigest() == sha256


def _record_problem(data: object) -> str:
    if not isinstance(data, dict):
        return "not an object"
    missing = [k for k in RECORD_FIELDS if k not in data]
    if missing:
        return f"missing {missing}"
    if data["state"] not in (STATE_PENDING, STATE_BOUND):
        return f"state {data['state']!r} is neither pending nor bound"
    for key in ("bind_id", "plan_path", "plan_sha256", "source_path"):
        if not isinstance(data[key], str) or not data[key]:
            return f"{key} is not a non-empty string"
    if not _SHA256.fullmatch(data["plan_sha256"]):
        return "plan_sha256 is not 64 lowercase hex digits"
    rel = PurePosixPath(data["plan_path"])
    if rel.is_absolute() or ".." in rel.parts or ":" in data["plan_path"] or "\\" in data["plan_path"]:
        return "plan_path is not a repo-relative posix path"
    for key in ("scope_approval_id", "previous_plan_edge"):
        if data[key] is not None and not isinstance(data[key], str):
            return f"{key} is neither a string nor null"
    if not isinstance(data["chain"], list) or not all(isinstance(r, str) for r in data["chain"]):
        return "chain is not a list of run ids"
    if not isinstance(data["carried"], list) or not all(isinstance(c, dict) for c in data["carried"]):
        return "carried is not a list of objects"
    return ""


def read_bind_record(root: Path, run_id: str) -> Optional[dict]:
    """The run's bind record in either state; None when there is none; BindRecordMalformed when unreadable."""
    try:
        path = record_dir(Path(root), run_id) / BIND_FILE
    except ValueError:
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise BindRecordMalformed(f"{BIND_FILE} of run {run_id} is unreadable: {exc}", BLOCKER_BIND_RECORD) from exc
    problem = _record_problem(data)
    if problem:
        raise BindRecordMalformed(f"{BIND_FILE} of run {run_id}: {problem}", BLOCKER_BIND_RECORD)
    return data


def bound_plan(root: Path, run_id: str, *, strict: bool = False) -> Optional[BoundPlan]:
    """The plan `run_id` is bound to, or None; only a `bound` record answers. A malformed record reads as None,
    or raises BindRecordMalformed with `strict` (the stage op)."""
    try:
        data = read_bind_record(root, run_id)
    except BindRecordMalformed:
        if strict:
            raise
        return None
    if data is None or data["state"] != STATE_BOUND:
        return None
    return BoundPlan(
        run_id=run_id,
        plan_path=data["plan_path"],
        plan_sha256=data["plan_sha256"],
        bind_id=data["bind_id"],
        source_path=data["source_path"],
        scope_approval_id=data["scope_approval_id"],
        previous_plan_edge=data["previous_plan_edge"],
        chain=tuple(data["chain"]),
    )


def _inside(path: Path, root: Path) -> bool:
    for candidate in (path, *path.parents):
        try:
            if os.path.samefile(candidate, root):
                return True
        except OSError:
            continue
    return False


def read_draft(root: Path, path: str, sha256: str) -> Draft:
    """The draft at absolute `path` outside `root`, read once, whose raw bytes hash to `sha256`."""
    want = str(sha256).strip().lower()
    if not _SHA256.fullmatch(want):
        raise PlanBindRefused(f"plan_sha256 {sha256!r} is not a full 64-hex sha256")
    source = Path(path)
    if not source.is_absolute():
        raise PlanBindRefused(f"draft_path {path!r} is not absolute")
    try:
        resolved = source.resolve(strict=True)
        if not stat.S_ISREG(resolved.stat().st_mode):
            raise PlanBindRefused(f"draft_path {path!r} is not a regular file")
        if _inside(resolved, Path(root)):
            raise PlanBindRefused(f"draft_path {path!r} is inside the repo; a draft is read from outside it")
        data = resolved.read_bytes()
    except OSError as exc:
        raise PlanBindRefused(f"draft_path {path!r} is unreadable: {exc}") from exc
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise PlanBindRefused(f"draft sha256 mismatch: expected {want}, the file hashes to {got}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PlanBindRefused(f"draft_path {path!r} is not UTF-8: {exc}") from exc
    return Draft(source, want, data)


def _frontmatter(text: str) -> dict:
    split = split_frontmatter(text)
    if split is None:
        return {}
    try:
        doc = load_frontmatter_doc(split.fm_text)
    except Exception:  # noqa: BLE001 -- unparseable frontmatter declares nothing
        return {}
    return doc if isinstance(doc, dict) else {}


def destination(root: Path, run_id: str, draft: Draft) -> str:
    """The repo-relative posix path `draft` is copied to: `docs/plans/<YYYY-MM of created>/<stem>-<sha12>.md`."""
    created = str(_frontmatter(draft.text).get("created") or "")
    month = re.match(r"(\d{4}-(?:0[1-9]|1[0-2]))-\d{2}", created)
    if month is None:
        raise PlanBindRefused("the draft has no `created: YYYY-MM-DD` date", BLOCKER_UNDATED)
    return f"docs/plans/{month.group(1)}/{draft.path.stem}-{draft.sha256[:12]}.md"


def _scalar(item: str) -> Optional[str]:
    value = item.strip().strip("'\"`").strip()
    return value if value and not any(c.isspace() or c in "[]{}" for c in value) else None


def _list_after(text: str, start: int) -> Optional[list[str]]:
    """The items of the flow or block list following an `evidence_ids:` key at `start`; None when unreadable."""
    line_end = text.find("\n", start)
    line_end = len(text) if line_end < 0 else line_end
    head = text[start:line_end].strip()
    if head.startswith("["):
        opened = text.index("[", start)
        closed = text.find("]", opened)
        if closed < 0:
            return None
        raw = [p for p in text[opened + 1:closed].split(",") if p.strip()]
    elif not head:
        raw = []
        for line in text[line_end + 1:].split("\n"):
            match = _LIST_ITEM.match(line)
            if match is None:
                break
            raw.append(match.group(1))
    else:
        return None
    items = [_scalar(p) for p in raw]
    return items if items and all(items) else None


def _owed_evidence(row: dict) -> dict:
    """`{ids, reason}` for one open row; `ids` is None, with a reason, when named evidence cannot be read."""
    ids: list[str] = []
    reason = ""
    mentioned = False
    for field in _EVIDENCE_FIELDS:
        text = row.get(field)
        if not isinstance(text, str):
            continue
        mentioned = mentioned or bool(_EVIDENCE_MENTION.search(text))
        for match in _EVIDENCE_TOKEN.finditer(text):
            if match.group("node"):
                ids.append(match.group("node"))
                continue
            listed = _list_after(text, match.end())
            if listed is None:
                reason = f"the evidence_ids list in {field} is not a readable list"
            else:
                ids.extend(listed)
    key = row.get("evidence_ids")
    if key is not None:
        if isinstance(key, list) and key and all(isinstance(i, str) and i.strip() for i in key):
            ids.extend(i.strip() for i in key)
        else:
            reason = "the evidence_ids key is not a non-empty list of ids"
    if not reason and mentioned and not ids:
        reason = "the row mentions evidence ids in a form this cannot read"
    return {"ids": None if reason else list(dict.fromkeys(ids)), "reason": reason}


def inspect(text: str, path: Path) -> dict:
    """What `text` would dispatch once copied to `path`, an absolute path inside the repo (it need not exist).

    Returns `dispatchable_rows` (no open dependency left), `writes` `{rows: {id: list|None}, union}` of those,
    `retired_rows` `[{id, disposition}]`, `waiting_rows` `[{id, waits_on, reason}]` for every other open row,
    and `owed_evidence` `{id: {ids, reason}}` per open row."""
    if not Path(path).is_absolute():
        raise ValueError(f"inspect needs an absolute destination path, got {str(path)!r}")
    text = text.replace("\r\n", "\n")
    excluded: list[dict] = []
    try:
        rows = read_spine(path, exclusions=excluded, plan_text=text)
    except Exception as exc:  # noqa: BLE001 -- every spine error is the same refusal, with its own message
        raise PlanBindRefused(f"the draft's task spine does not read: {exc}", BLOCKER_SPINE) from exc
    raw = [with_canonical_disposition(r) for r in load_rows_memo(text).rows if isinstance(r, dict)]
    open_rows = [r for r in raw if r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS]
    open_ids = {r.get("id") for r in open_rows}
    ready = {r.id: r for r in rows if not any(e["chunk"] in open_ids for e in r.depends_on)}
    reasons = {e["id"]: e.get("detail") or e.get("reason") for e in excluded}
    writes: dict[str, Optional[list[str]]] = {
        rid: None if r.writes is UNDECLARED else [*r.writes, *r.writes_under] for rid, r in ready.items()
    }
    waiting = []
    for row in open_rows:
        rid = row.get("id")
        if rid in ready:
            continue
        waits_on = [e["chunk"] for e in row.get("depends_on") or () if e["chunk"] in open_ids]
        waiting.append({"id": rid, "waits_on": waits_on, "reason": reasons.get(rid) or "waits on open rows"})
    return {
        "dispatchable_rows": list(ready),
        "writes": {"rows": writes, "union": list(dict.fromkeys(p for w in writes.values() for p in w or ()))},
        "retired_rows": [
            {"id": r.get("id"), "disposition": r["disposition"]}
            for r in raw if r.get("disposition") in NON_DISPATCHABLE_DISPOSITIONS
        ],
        "waiting_rows": waiting,
        "owed_evidence": {r.get("id"): _owed_evidence(r) for r in open_rows},
    }


def _require_readable(root: Path, run_id: str) -> None:
    def unreadable(why: str) -> PlanBindRefused:
        return PlanBindRefused(f"chain member {run_id!r}: {why}", BLOCKER_CHAIN_MEMBER)

    if not safe_id(run_id):
        raise unreadable("not a safe run id")
    try:
        base = record_dir(root, run_id)
    except ValueError as exc:
        raise unreadable(str(exc)) from exc
    found = False
    for name in (RUN_FILE, halted_run.HALTED_FILE, "manifest.json"):
        try:
            data = json.loads((base / name).read_bytes().decode("utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise unreadable(f"{name} is unreadable: {exc}") from exc
        if not isinstance(data, dict):
            raise unreadable(f"{name} is not an object")
        found = True
    if not found:
        raise unreadable("no run record")


def chain_of(root: Path, run_id: str) -> tuple[str, ...]:
    """`run_id` with every ancestor and successor, to a fixpoint. Refuses (never truncates) a chain over
    `CARRIED_HOP_CAP` runs or with a member whose record is unreadable."""
    root = Path(root)
    members = [run_id]
    for member in members:
        _require_readable(root, member)
        found = [*sorted(run_lineage.run_lineage_ids(root, member)), *_forward_pointers(root, member)]
        members.extend(r for r in dict.fromkeys(found) if r not in members)
        if len(members) > CARRIED_HOP_CAP:
            raise PlanBindRefused(
                f"the chain of run {run_id} holds more than {CARRIED_HOP_CAP} runs", BLOCKER_CHAIN_CAP
            )
    return tuple(members)


def _is_live(root: Path, run_id: str) -> bool:
    if halted_run.fire_live(root, run_id):
        return True
    requested = halted_run._resume_requested_at(record_dir(root, run_id))
    return requested is not None and halted_run._stage_stamped_since(root, run_id, requested)


def _sizing_problem(root: Path, record: Path, marker: Optional[dict], draft: Draft) -> str:
    def norm(value: object) -> str:
        return PurePosixPath(value.strip().replace("\\", "/")).as_posix() if isinstance(value, str) and value.strip() else ""

    run_sizing = norm((read_run(record) or {}).get("sizing_rel")) or norm((marker or {}).get("sizing_rel"))
    if not run_sizing:
        return "the run records no sizing"
    if not (root / run_sizing).is_file():
        return f"the run's sizing {run_sizing} is not on disk"
    named = norm(_frontmatter(draft.text).get("sizing_object"))
    if named and named != run_sizing:
        return f"the draft names sizing {named}, the run is bound to {run_sizing}"
    return ""


def bind_blockers(root: Path, run_id: str, draft: Draft, scope_approval_id: Optional[str]) -> list[dict]:
    """Every reason the bind refuses, as `[{name, detail}]`; empty when it may proceed."""
    from coordinator_core.ops.dispatch_emit.stage_selected_rows_op import APPROVED_STATUSES

    root = Path(root)
    blockers: list[dict] = []

    def block(name: str, detail: str) -> None:
        blockers.append({"name": name, "detail": detail})

    try:
        record = record_dir(root, run_id)
    except ValueError as exc:
        block(BLOCKER_NOT_HALTED, str(exc))
        return blockers
    marker = None
    try:
        marker = halted_run.read_strict(record)
    except ValueError as exc:
        block(BLOCKER_NOT_HALTED, str(exc))
    else:
        if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
            status = marker.get("status") if marker else "no halt record"
            block(BLOCKER_NOT_HALTED, f"run {run_id} is not halted or parked ({status})")
    try:
        chain = chain_of(root, run_id)
    except PlanBindRefused as exc:
        block(exc.blocker, str(exc))
        chain = (run_id,)
    live = [r for r in chain if _is_live(root, r)]
    if live:
        block(BLOCKER_LIVE, f"live run(s): {', '.join(live)}")
    hold = run_hold.read_hold_state(record)
    if hold.kind != run_hold.ABSENT:
        detail = hold.detail or f"held by session {hold.hold.holder_session} ({hold.hold.pm_turn_ref})"
        block(BLOCKER_HELD, f"{run_hold.HELD_FILE}: {detail}")
    sizing_problem = _sizing_problem(root, record, marker, draft)
    if sizing_problem:
        block(BLOCKER_SIZING, sizing_problem)
    try:
        rel = destination(root, run_id, draft)
        target = root / rel
        try:
            if not holds_pinned(target.read_bytes(), draft.sha256):
                block(BLOCKER_DESTINATION, f"{rel} holds other bytes")
        except FileNotFoundError:
            pass
        except OSError as exc:
            block(BLOCKER_DESTINATION, f"{rel} is unreadable: {exc}")
        inspect(draft.text, target)
    except PlanBindRefused as exc:
        block(exc.blocker, str(exc))
    if b"\r\n" in draft.data and not holds_pinned(draft.data.replace(b"\r\n", b"\n"), draft.sha256):
        block(BLOCKER_LINE_ENDINGS, "the draft mixes CRLF and LF line endings; save it with one and pin it again")
    status = str(_frontmatter(draft.text).get("status") or "").lower()
    if status not in APPROVED_STATUSES and not (scope_approval_id or "").strip():
        block(BLOCKER_APPROVAL, f"draft status {status!r} is not approved; name scope_approval_id")
    try:
        bound = read_bind_record(root, run_id)
    except BindRecordMalformed as exc:
        block(exc.blocker, str(exc))
    else:
        if bound is not None and bound["plan_sha256"] != draft.sha256:
            block(BLOCKER_BOUND_ELSEWHERE, f"run {run_id} is bound to sha256 {bound['plan_sha256']}")
    return blockers
