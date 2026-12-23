"""Stat-keyed index of unfired reviewed batons.

`load` is the read-only reader: it scandirs `state/handoffs`, `docs/plans` (flat dir and month
folders) and `state/run-evidence` (same), keeps every stored row whose (mtime_ns, size) still match, and
reads only the changed files, in memory. `refresh` is the one writer of
`.coordinator-local/baton-index.json`. `unfired` answers "which open, ready, unclaimed batons with a
reviewed or approved plan have no landed work", oldest first.

An absent, corrupt or version-mismatched index is a direct scan, never an empty list. No git, no
spawn. Import discipline: nothing here may pull `ipc`, `invoke` or an assembler
(`test_orient_brief_import_closure.py`); the frontmatter readers of `orient_brief._work` and
`claim_state` are imported inside the functions that use them, so `_work` can import this module.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, NamedTuple, Optional
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import is_month_dir

INDEX_REL = Path(".coordinator-local") / "baton-index.json"
PAGE_AFTER_S = 14400
_VERSION = 2
_HANDOFFS_REL = record_homes.home_rel("handoffs")
_PLANS_REL = "docs/plans"
_RUNS_REL = record_homes.home_rel("run-evidence")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_ELIGIBLE_PLAN_STATUSES = frozenset({"reviewed", "approved"})
_LANDED_RUN_STATES = frozenset({"landed", "shipped"})
# invariant: equals ops.deliverable_cascade._SIZING_TERMINAL_STATUS (heavy import; test_baton_index.py pins it).
_SIZING_TERMINAL_STATUS = frozenset({"shipped", "declined"})
_SIZING_HEAD_BYTES = 16384
_SIZING_STATUS_RE = re.compile(r"^status:[ \t]*(.*)$", re.MULTILINE)
_SIZING_PLAN_RE = re.compile(r"^plan:[ \t]*(.*)$", re.MULTILINE)
_EMPTY_BLOCKER = frozenset({"", "[]", "null", "~", "none"})


class HandoffRow(NamedTuple):
    """One handoff. `title` is rendered only for a listable (open, ready_to_fire/awaiting_gate) record."""

    mtime_ns: int
    size: int
    status: str
    state: str
    created: str
    deliverable_id: str
    sizing_object: str
    governing_plan: str
    parked: bool
    consumed: bool
    shipped: bool
    title: str


class PlanRow(NamedTuple):
    """A plan's census fields, so the brief's orphan tiers need no second frontmatter read."""

    mtime_ns: int
    size: int
    status: str
    deliverable_id: str
    created: str
    authorized_by: str


class RunRow(NamedTuple):
    mtime_ns: int
    size: int
    state: str
    sizing_rel: str
    plan_path: str


class SizingRow(NamedTuple):
    """The two facts of a sizing the predicate reads; kept only for sizings a ready baton names."""

    mtime_ns: int
    size: int
    status: str
    plan: str


@dataclass
class Index:
    """`handoffs` and `plans` are keyed by repo-relative path, `runs` by run id, `first_ready_at` by
    handoff file name (UTC ISO). `dirty` is True when a row differs from the stored index."""

    handoffs: dict[str, HandoffRow] = field(default_factory=dict)
    plans: dict[str, PlanRow] = field(default_factory=dict)
    runs: dict[str, RunRow] = field(default_factory=dict)
    sizings: dict[str, SizingRow] = field(default_factory=dict)
    first_ready_at: dict[str, str] = field(default_factory=dict)
    dirty: bool = True


@dataclass(frozen=True)
class Unfired:
    name: str
    rel: str
    title: str
    created: str
    deliverable_id: str
    plan: str
    first_ready_at: Optional[str]
    overdue_at: str
    overdue: bool


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Index file
# ---------------------------------------------------------------------------


def _read_stored(root: Path) -> Optional[Index]:
    try:
        data = json.loads((root / INDEX_REL).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("v") != _VERSION:
            return None
        return Index(
            {k: HandoffRow(*v) for k, v in data["handoffs"].items()},
            {k: PlanRow(*v) for k, v in data["plans"].items()},
            {k: RunRow(*v) for k, v in data["runs"].items()},
            {k: SizingRow(*v) for k, v in data["sizings"].items()},
            {str(k): str(v) for k, v in data["first_ready_at"].items()},
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _write(root: Path, index: Index) -> None:
    payload = {
        "v": _VERSION,
        "handoffs": index.handoffs,
        "plans": index.plans,
        "runs": index.runs,
        "sizings": index.sizings,
        "first_ready_at": index.first_ready_at,
    }
    target = root / INDEX_REL
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Row readers (frontmatter readers are `_work`'s)
# ---------------------------------------------------------------------------


def _blocked(fm: bytes, work) -> bool:
    """True when `blocked_by` names a blocker, inline or as a block list."""
    raw = work._raw(fm, "blocked_by")
    if raw is None:
        return False
    value = work._value(raw)
    if value not in _EMPTY_BLOCKER:
        return True
    if value:
        return False
    i = fm.find(b"\nblocked_by:")
    tail = fm[fm.find(b"\n", i + 1) + 1:].split(b"\n", 1)[0].lstrip() if i >= 0 else b""
    return tail.startswith(b"-")


def _handoff_row(path: str, mtime_ns: int, size: int, name: str) -> Optional[HandoffRow]:
    from coordinator_core.orient_brief import _work as work

    read = work._read_frontmatter(path)
    if read is None or not read[1]:
        return None
    fm = read[0]
    status = work._value(work._raw(fm, "status"))
    state = work._value(work._raw(fm, "deployment_state"))
    created = work._value(work._raw(fm, "created"))
    listable = status == "open" and state in ("ready_to_fire", "awaiting_gate")
    consumed = False
    title = ""
    if listable:
        full = work._read_frontmatter(path, with_body=True)
        body = full[2] if full is not None else b""
        consumed = b"onsumed" in body and work._CONSUMED_MARKER_RE.search(body) is not None
        title = work._title(work._Handoff(name, created, status, state, None, False, fm, consumed))
    return HandoffRow(
        mtime_ns,
        size,
        status,
        state,
        created,
        work._token(work._raw(fm, "deliverable_id")) or "",
        work._value(work._raw(fm, "sizing_object")),
        work._value(work._raw(fm, "governing_plan")),
        _blocked(fm, work),
        consumed,
        bool(work._value(work._raw(fm, "shipped_in"))),
        title,
    )


def _plan_row(path: str, mtime_ns: int, size: int) -> Optional[PlanRow]:
    from coordinator_core.orient_brief import _work as work

    read = work._read_frontmatter(path)
    if read is None or not read[1]:
        return None
    fm = read[0]
    return PlanRow(
        mtime_ns,
        size,
        work._token(work._raw(fm, "status")) or "",
        work._token(work._raw(fm, "deliverable_id")) or "",
        work._token(work._raw(fm, "created")) or "",
        work._token(work._raw(fm, "execution_authorized_by")) or "",
    )


def _run_row(path: str, mtime_ns: int, size: int) -> Optional[RunRow]:
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    def text(key: str) -> str:
        value = data.get(key)
        return value if isinstance(value, str) else ""

    return RunRow(mtime_ns, size, text("state"), text("sizing_rel"), text("plan_path"))


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


def _markdown_dirs(root: Path, rel: str) -> list[tuple[str, str]]:
    """`(directory, repo-relative prefix)` for the flat dir and each month folder."""
    base = root / rel
    found = [(str(base), rel)]
    try:
        with os.scandir(base) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if _MONTH_RE.match(entry.name) and entry.is_dir():
                    found.append((entry.path, f"{rel}/{entry.name}"))
    except OSError:
        pass
    return found


def iter_run_evidence(root: Path) -> Iterator[tuple[str, str]]:
    """``(run_id, dir path)`` for every run-evidence folder, flat or month-sharded, sorted by run id.

    A month folder is never a run id; a run present in both forms yields its flat folder.
    """
    found: dict[str, str] = {}
    for directory, _prefix in _markdown_dirs(Path(root), _RUNS_REL):
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if entry.is_dir() and not is_month_dir(entry.name):
                        found.setdefault(entry.name, entry.path)
        except OSError:
            continue
    yield from sorted(found.items())


def _listing(directory: str) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.name.endswith(".md"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if entry.is_file():
                    out.append((entry.name, st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    return out


def _scan(root: Path, stored: Optional[Index]) -> Index:
    from coordinator_core.orient_brief import _work as work

    old = stored or Index()
    index = Index(first_ready_at=dict(old.first_ready_at), dirty=stored is None)

    for directory, prefix in _markdown_dirs(root, _HANDOFFS_REL):
        for name, mtime_ns, size in _listing(directory):
            rel = f"{prefix}/{name}"
            prior = old.handoffs.get(rel)
            row = prior if prior and prior[:2] == (mtime_ns, size) else _handoff_row(
                os.path.join(directory, name), mtime_ns, size, name
            )
            if row is not prior and (row is not None or prior is not None):
                index.dirty = True
            if row is not None:
                index.handoffs[rel] = row

    for directory, prefix in _markdown_dirs(root, _PLANS_REL):
        listing = _listing(directory)
        names = frozenset(n for n, _, _ in listing)
        for name, mtime_ns, size in listing:
            if work._is_plan_sidecar(name, names):
                continue
            rel = f"{prefix}/{name}"
            prior = old.plans.get(rel)
            row = prior if prior and prior[:2] == (mtime_ns, size) else _plan_row(
                os.path.join(directory, name), mtime_ns, size
            )
            if row is not prior and (row is not None or prior is not None):
                index.dirty = True
            if row is not None:
                index.plans[rel] = row

    for run_id, run_dir in iter_run_evidence(root):
        path = os.path.join(run_dir, "outcome.json")
        try:
            st = os.stat(path)
        except OSError:
            continue
        prior = old.runs.get(run_id)
        row = prior if prior and prior[:2] == (st.st_mtime_ns, st.st_size) else _run_row(
            path, st.st_mtime_ns, st.st_size
        )
        if row is not prior and (row is not None or prior is not None):
            index.dirty = True
        if row is not None:
            index.runs[run_id] = row

    for sizing_rel in sorted({r.sizing_object for r in index.handoffs.values() if _is_ready(r) and r.sizing_object}):
        if os.path.isabs(sizing_rel) or ".." in Path(sizing_rel.replace("\\", "/")).parts:
            continue
        path = os.path.join(root, sizing_rel)
        try:
            st = os.stat(path)
        except OSError:
            continue
        prior = old.sizings.get(sizing_rel)
        row = prior if prior and prior[:2] == (st.st_mtime_ns, st.st_size) else _sizing_row(
            path, st.st_mtime_ns, st.st_size
        )
        if row is not prior and (row is not None or prior is not None):
            index.dirty = True
        if row is not None:
            index.sizings[sizing_rel] = row

    if (
        len(index.handoffs) != len(old.handoffs)
        or len(index.plans) != len(old.plans)
        or len(index.runs) != len(old.runs)
        or len(index.sizings) != len(old.sizings)
    ):
        index.dirty = True
    return index


def load(root: Path) -> Index:
    """The index as the trees stand now. Read-only: nothing is written, `first_ready_at` is the stored one."""
    return _scan(Path(root), _read_stored(Path(root)))


def _is_ready(row: HandoffRow) -> bool:
    return row.status == "open" and row.state == "ready_to_fire" and not row.consumed


def refresh(root: Path, now: datetime) -> Index:
    """`load`, then stamp `first_ready_at` for each newly ready baton (dropping the ones no longer
    ready) and write the index atomically when anything changed. The one writer."""
    root = Path(root)
    index = load(root)
    stamp = _iso(now)
    ready = {
        rel.rsplit("/", 1)[-1]: index.first_ready_at.get(rel.rsplit("/", 1)[-1]) or stamp
        for rel, row in index.handoffs.items()
        if _is_ready(row)
    }
    if ready != index.first_ready_at:
        index.first_ready_at = ready
        index.dirty = True
    if index.dirty:
        _write(root, index)
        index.dirty = False
    return index


# ---------------------------------------------------------------------------
# Unfired
# ---------------------------------------------------------------------------


def _sizing_row(path: str, mtime_ns: int, size: int) -> Optional[SizingRow]:
    try:
        with open(path, "rb") as fh:
            head = fh.read(_SIZING_HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return None

    def scalar(pattern: re.Pattern) -> str:
        hit = pattern.search(head)
        if hit is None:
            return ""
        value = hit.group(1).strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            return value[1:-1]
        cut = value.find(" #")
        value = value[:cut].rstrip() if cut >= 0 else value
        return "" if value in ("null", "~") else value

    return SizingRow(mtime_ns, size, scalar(_SIZING_STATUS_RE), scalar(_SIZING_PLAN_RE))


def _common_dir(root: Path) -> Optional[Path]:
    """The git common dir by reading `.git` (and a linked worktree's `commondir`); no git process."""
    dot = root / ".git"
    try:
        if dot.is_dir():
            return dot
        text = dot.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir:"):
            return None
        gitdir = Path(text[len("gitdir:"):].strip())
        gitdir = gitdir if gitdir.is_absolute() else root / gitdir
        pointer = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        common = Path(pointer)
        return common if common.is_absolute() else (gitdir / common)
    except OSError:
        return None


def _claim_dir_names(common: Optional[Path]) -> frozenset[str]:
    """The handoff names that have a claim-ledger directory, listed once."""
    if common is None:
        return frozenset()
    from coordinator_core.session_hub_path import hub_for_common

    try:
        return frozenset(os.listdir(hub_for_common(common) / "handoff-claims"))
    except OSError:
        return frozenset()


def _live_claim_holder(root: Path, common: Optional[Path], rel: str) -> Optional[str]:
    """The live ledger holder of the handoff, or None."""
    from coordinator_core.claim_state import resolve_claim_state

    state = resolve_claim_state(root / rel, common_dir=common)
    return state.holder if state.source == "ledger" else None


def _created_deadline(created: str) -> Optional[datetime]:
    try:
        day = date.fromisoformat(created[:10])
    except ValueError:
        return None
    end = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
    return end + timedelta(seconds=PAGE_AFTER_S)


def unfired(root: Path, index: Index, now: datetime) -> list[Unfired]:
    """Open, `ready_to_fire`, unconsumed, unparked batons with no live claim whose plan is reviewed or
    approved and whose work has not landed, oldest first (`overdue_at`, then name).

    A claim held by an ended run (any outcome, `abandoned` included) is no claim. A plan still
    `executing` counts as reviewed when an ended run of the baton's sizing or plan did not land, so
    an abandoned run re-lists its baton. Landed work: sizing `shipped`/`declined`, a plan `landed`,
    or a run outcome `landed`/`shipped` on the baton's sizing or plan."""
    root = Path(root)
    plans_by_deliverable: dict[str, list[str]] = {}
    for rel, plan in index.plans.items():
        if plan.deliverable_id:
            plans_by_deliverable.setdefault(plan.deliverable_id, []).append(rel)
    runs_by_target: dict[str, list[RunRow]] = {}
    for run in index.runs.values():
        for target in {run.sizing_rel, run.plan_path} - {""}:
            runs_by_target.setdefault(target, []).append(run)
    common = _common_dir(root)
    claimed_names = _claim_dir_names(common)
    out: list[Unfired] = []

    for rel, row in index.handoffs.items():
        if not _is_ready(row) or row.parked or row.shipped:
            continue
        name = rel.rsplit("/", 1)[-1]
        sizing = index.sizings.get(row.sizing_object) or SizingRow(0, 0, "", "")
        sizing_status, sizing_plan = sizing.status, sizing.plan
        if sizing_status in _SIZING_TERMINAL_STATUS:
            continue
        plan_rels = {
            p
            for p in (sizing_plan, row.governing_plan, *plans_by_deliverable.get(row.deliverable_id, ()))
            if p and p in index.plans
        }
        if not plan_rels:
            continue
        outcomes = [
            r
            for key in (row.sizing_object, *plan_rels)
            for r in runs_by_target.get(key, ())
        ]
        if any(r.state in _LANDED_RUN_STATES for r in outcomes):
            continue
        statuses = {index.plans[p].status for p in plan_rels}
        if "landed" in statuses:
            continue
        if not (statuses & _ELIGIBLE_PLAN_STATUSES or ("executing" in statuses and outcomes)):
            continue
        holder = _live_claim_holder(root, common, rel) if name in claimed_names else None
        if holder is not None and not (index.runs.get(holder) and index.runs[holder].state):
            continue

        first = index.first_ready_at.get(name)
        first_at = _parse_iso(first)
        deadlines = [
            d
            for d in (
                first_at + timedelta(seconds=PAGE_AFTER_S) if first_at else None,
                _created_deadline(row.created),
            )
            if d is not None
        ]
        overdue_at = min(deadlines) if deadlines else now
        plan_rel = sorted(plan_rels, key=lambda p: (index.plans[p].status not in _ELIGIBLE_PLAN_STATUSES, p))[0]
        out.append(
            Unfired(
                name, rel, row.title or name, row.created, row.deliverable_id, plan_rel, first,
                _iso(overdue_at), overdue_at <= now,
            )
        )
    out.sort(key=lambda u: (u.overdue_at, u.name))
    return out
