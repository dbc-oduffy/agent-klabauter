"""Multi-ask submission contract: types, paths and pure checks shared by the fan-out op, the submit hook and run close.

Leaf module, stdlib only. ``ledger_partition`` answers whether every parent row is claimed by exactly
one slice; ``after_edges`` which slice pairs must be sequenced; ``blocked_by_edges`` the same from
stub ``blocked_by`` (plus holds for out-of-batch blockers); ``release`` which waiting runs a close
frees on their ``after`` predecessors alone (never one in ``skip``). ``CLOSED_BY_KEY`` is the halted status-file key naming the
evidence that closed the run; ``superseded_rel`` / ``read_superseded_by`` are a held slice's
write-once supersession marker. ``AskSlice.source`` is a slice's own ask source (None reads as ``pm``);
``SLICE_SOURCE_KEY`` is the ``em_analysis`` key a relayed slice sizing carries; ``slice_ask_source``
reads it back. ``NOT_FIRED_REASONS`` / ``PLAN_BLITZ_UNFIRED_BUCKETS`` / ``not_fired_entry`` /
``not_fired_refusal`` are the roadmap fan-out's unfired-plan report vocabulary.
``resolve_after`` maps an entry's declared ``after`` to earlier slice indices.
``ASKS_ITEM_KEYS`` / ``unknown_keys_refusal`` are the accepted ``asks[]`` entry keys (``stop_after``
among them, value ``plan`` only) and the sentence refusing a key outside an accepted set.
Reference: docs/reference/multi-ask-submission-contract.md.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from coordinator_core.session.record_homes import home_dir

FANOUT_OP = "dispatch.ask_fanout"
PARENT_SCHEMA = "ask-parent"
PARENT_VERSION = 1

STATUS_READY = "ready"
STATUS_AFTER = "after"
STATUS_QUEUED = "queued"  # legacy status: read, never written
STATUS_RUNNING = "running"
STATUS_LANDED = "landed"
STATUS_HALTED = "halted"
STATUS_HELD = "held"
RUN_STATUSES = (
    STATUS_READY,
    STATUS_AFTER,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_LANDED,
    STATUS_HALTED,
    STATUS_HELD,
)

EDGES_FROM_PARAM = "edges_from"
EDGES_FROM_BLOCKED_BY = "blocked_by"
ITEM_IDS_KEY = "ids"
ITEM_BLOCKED_BY_KEY = "blocked_by"
HELD_KEY = "held"

# Submission params in, reply dict out; the hook injects it so it never imports the op module.
FanoutFn = Callable[[dict, Any], dict]


@dataclass(frozen=True)
class AskSlice:
    """One separable ask. ``writes`` None means no hint was given and none was inferred (overlaps nothing)."""

    label: str
    ask: str
    rows: tuple[str, ...] = ()
    writes: Optional[tuple[str, ...]] = None
    wave: Optional[int] = None
    source: Optional[str] = None
    estimate: Optional[str] = None
    exit_criterion: Optional[str] = None
    after: tuple[int, ...] = ()
    after_run: tuple[tuple[str, str], ...] = ()


#: XL/XXL fan-out: the submit param, the seam slice's label, and the t-shirts a component / the seam carry.
FAN_OUT_PARAM = "fan_out"
SEAM_PASS_LABEL = "seam-pass"
FAN_OUT_COMPONENT_TSHIRTS = ("M", "L")
SEAM_PASS_TSHIRT = "S"


@dataclass(frozen=True)
class ExternalInput:
    """A run a join waits on that is not a sibling of the group; ``repo`` None means this repo."""

    run_id: str
    repo: Optional[str] = None


@dataclass(frozen=True)
class SiblingRun:
    """One run of a fan-out: its reserved id, predecessors, slice sizing path and status."""

    run_id: str
    label: str
    after: tuple[str, ...] = ()
    slice_sizing: str = ""
    status: str = STATUS_READY
    hold_reason: str = ""
    after_external: tuple[ExternalInput, ...] = ()
    held_on: str = ""


@dataclass(frozen=True)
class FanoutReply:
    """The frozen reply: exactly ``{parent_id, runs:[{run_id, label, after?}]}``."""

    parent_id: str
    runs: tuple[SiblingRun, ...]

    def to_json(self) -> dict:
        runs = []
        for run in self.runs:
            entry: dict = {"run_id": run.run_id, "label": run.label}
            if run.after:
                entry["after"] = list(run.after)
            runs.append(entry)
        return {"parent_id": self.parent_id, "runs": runs}


@dataclass(frozen=True)
class ParentRecord:
    """Write-once parent record; ``runs`` is in submission order."""

    parent_id: str
    runs: tuple[SiblingRun, ...]
    confirm_split: bool = False

    def to_json(self) -> dict:
        return {
            "schema": PARENT_SCHEMA,
            "version": PARENT_VERSION,
            "parent_id": self.parent_id,
            "confirm_split": self.confirm_split,
            "runs": [
                {
                    "run_id": r.run_id,
                    "label": r.label,
                    "after": list(r.after),
                    "slice_sizing": r.slice_sizing,
                    "status": r.status,
                    **({"hold_reason": r.hold_reason} if r.hold_reason else {}),
                    **({"held_on": r.held_on} if r.held_on else {}),
                    **(
                        {
                            "after_external": [
                                {"run_id": x.run_id, **({"repo": x.repo} if x.repo else {})}
                                for x in r.after_external
                            ]
                        }
                        if r.after_external
                        else {}
                    ),
                }
                for r in self.runs
            ],
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ParentRecord":
        if data.get("schema") != PARENT_SCHEMA or data.get("version") != PARENT_VERSION:
            raise ValueError(f"not an {PARENT_SCHEMA} v{PARENT_VERSION} record")
        runs = tuple(
            SiblingRun(
                run_id=str(r["run_id"]),
                label=str(r.get("label", "")),
                after=tuple(r.get("after", ())),
                slice_sizing=str(r.get("slice_sizing", "")),
                status=str(r.get("status", STATUS_READY)),
                hold_reason=str(r.get("hold_reason", "")),
                after_external=tuple(
                    ExternalInput(run_id=str(x["run_id"]), repo=(str(x["repo"]) if x.get("repo") else None))
                    for x in r.get("after_external", ())
                ),
                held_on=str(r.get("held_on", "")),
            )
            for r in data.get("runs", ())
        )
        return cls(
            parent_id=str(data["parent_id"]),
            runs=runs,
            confirm_split=bool(data.get("confirm_split", False)),
        )


def parent_record_rel(parent_id: str) -> str:
    """Runtime-only write-once parent record."""
    return f"scratch/warp/{parent_id}/parent.json"


def mint_run_parent(root: Any, run_id: str, *, label: str) -> Path:
    """Write-once single-run parent record naming `run_id`, so `workflow.revise` accepts it.

    An identical existing record is a no-op; a different one raises ValueError. No git spawn.
    """
    record = ParentRecord(f"run-parent-{run_id}", (SiblingRun(run_id=run_id, label=label),))
    path = Path(root) / parent_record_rel(record.parent_id)
    payload = json.dumps(record.to_json(), indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
    except FileExistsError:
        if json.loads(path.read_text(encoding="utf-8")) != record.to_json():
            raise ValueError(f"run-parent record {path} exists with different content") from None
    return path


def run_parent_copy_rel(run_id: str) -> str:
    """Tracked per-run copy of the parent record, landed by that run's own commit."""
    return f"{PurePosixPath(home_dir('', 'warp').replace(os.sep, '/'))}/{run_id}/parent.json"


def run_base_rel(run_id: str) -> str:
    """Write-once file holding a reserved run's base sha, beside its status file."""
    return f"scratch/warp/{run_id}/run-base"


def recorded_run_base(root: Any, run_id: str) -> Optional[str]:
    """The sha a reserved run's first bind recorded as its base, None when no bind has.

    Lives here, not in ``dispatch_emit.op``: ``terminal_commit`` reads it, and importing ``op`` from
    there pulls ``sizing_assemble`` (hence the fleet record) into every ``review_stamp`` importer.
    """
    try:
        return (root / run_base_rel(run_id)).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def pinned_run_base(root: Any, run_id: str, manifest: Optional[Mapping] = None) -> Optional[str]:
    """The run's own test/landing baseline: the write-once `run-base` file, then the record's halted
    `run_base_sha`, then the manifest `head_sha` as a fallback only.

    Invariant: manifest `head_sha` is HEAD at the (re)stage write, so a resume, or a sibling's halt commit
    landing before the restage, moves it off the run's base. Read the base through here, never off `head_sha`.
    `manifest` is the already-read manifest dict (read from the record dir when None)."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    root = Path(root)
    base = recorded_run_base(root, run_id)
    if base:
        return base
    try:
        record = ask_contract.record_dir(root, run_id)
    except ValueError:
        return None
    base = halted_run.halted_run_base(record)
    if base:
        return base
    if manifest is None:
        try:
            manifest = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    head = manifest.get("head_sha") if isinstance(manifest, Mapping) else None
    return head if isinstance(head, str) and head else None


def status_rel(run_id: str) -> str:
    """Runtime-only status file; only the run itself rewrites it."""
    return f"scratch/warp/{run_id}/sibling-status.json"


CLOSED_BY_KEY = "closed_by"
SUPERSEDED_BY_KEY = "superseded_by"
ROWS_COMMITTED_KEY = "rows_committed"

#: Join step: the submit param, the join slice's label, and the accepted ``join`` item keys.
JOIN_PARAM = "join"
JOIN_LABEL = "join"
JOIN_ITEM_KEYS: tuple[str, ...] = (
    "ask",
    "label",
    "inputs",
    "source",
    "sender",
    "relayed_text",
    "em_context",
    "context",
    "writes",
    "stop_after",
)


def join_waiters_rel(run_id: str) -> str:
    """Runtime-only list of the waiting joins registered against *run_id* (a run outside their group)."""
    return f"scratch/warp/{run_id}/join-waiters.json"


def external_key(ref: ExternalInput) -> str:
    """The statuses-map key of an external input: ``run_id`` for this repo, ``<repo>::<run_id>`` else."""
    return f"{ref.repo}::{ref.run_id}" if ref.repo else ref.run_id


def external_status(local_root: Any, ref: ExternalInput) -> Optional[str]:
    """The status an external input's own status file reads, None when absent or unreadable.

    A halted run whose ``rows_committed`` is true or that names a ``closed_by`` reads ``landed``.
    Pure file read under ``ref.repo`` (else *local_root*); spawns nothing.
    """
    base = Path(ref.repo) if ref.repo else Path(local_root)
    try:
        data = json.loads((base / status_rel(ref.run_id)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, str):
        return None
    if status == STATUS_HALTED and (data.get(ROWS_COMMITTED_KEY) is True or data.get(CLOSED_BY_KEY)):
        return STATUS_LANDED
    return status


def superseded_rel(run_id: str) -> str:
    """Runtime-only write-once ``{superseded_by, at}`` marker of a slice a later run replaced."""
    return f"scratch/warp/{run_id}/superseded.json"


def successor_never_started(root: Any, run_id: str) -> bool:
    """True when *run_id*'s run-stage record exists and still reads ``minted`` with no ``plan_started_at``: its
    script never launched. A run halted as minted-not-started counts too; an absent or unreadable record
    answers False (unknown, never voided). One stat/read of the run's own records; no git, no spawn.

    Trap: no liveness test. A minted run holds a token and a live owner for the runner grace, so ``run_is_live``
    reads a never-launched successor as live in exactly the window a plain refire follows a failed launch."""
    import json

    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    if not isinstance(run_id, str) or not safe_id(run_id):
        return False
    rd = ask_contract.record_dir(root, run_id)
    try:
        stage = json.loads((rd / ask_contract.RUN_STAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(stage, dict) or ask_contract.PLAN_STARTED_FIELD in stage:
        return False
    if (rd / halted_run.HALTED_FILE).exists():
        return halted_run.is_unstarted_mint_halt(rd)
    return stage.get("stage") in (None, "minted")


def read_superseded_by(root: Any, run_id: str) -> Optional[str]:
    """The run id *run_id*'s supersession marker names, None when absent, unreadable, or naming a
    successor whose script never launched (the marker is kept; the supersession is void until it starts)."""
    import json

    try:
        data = json.loads((root / superseded_rel(run_id)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get(SUPERSEDED_BY_KEY) if isinstance(data, dict) else None
    if not (isinstance(value, str) and value) or successor_never_started(root, value):
        return None
    return value


def ask_parent_marker(parent_id: str, run_id: str) -> str:
    """The ``em_analysis.ask_parent`` string: ``"<parent_id> <run_id>"``."""
    return f"{parent_id} {run_id}"


def parse_ask_parent(text: Any) -> Optional[tuple[str, str]]:
    """Inverse of ``ask_parent_marker``; None for anything that is not exactly two tokens."""
    if not isinstance(text, str):
        return None
    parts = text.split()
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


SLICE_SOURCE_KEY = "ask_source"


def slice_ask_source(sizing: Mapping) -> Optional[str]:
    """The slice sizing's ``em_analysis.ask_source`` string, else None (absent reads as ``pm``)."""
    analysis = sizing.get("em_analysis") if isinstance(sizing, Mapping) else None
    if not isinstance(analysis, Mapping):
        return None
    value = analysis.get(SLICE_SOURCE_KEY)
    return value if isinstance(value, str) else None


INTERACTION_MODE_PARAM = "interaction_mode"
PARENT_SIZING_KEY = "parent_sizing"
NOT_FIRED_KEY = "not_fired"

NOT_FIRED_REASONS = (
    "pulled",
    "replan",
    "errored",
    "surfaced-to-pm",
    "adjudicated",
    "xs-run",
    "routed-elsewhere",
    "absent-from-wave-reply",
    "wave-not-run",
    "after",
    "queued",
    "fanout-refused",
    "commit-not-landed",
    "nothing-to-commit",
    "held",
)

# Trap: a bucket DoE adds to the plan-blitz WAVE RESULT later is read by no line until it is listed
# here, and its plans go unreported.
PLAN_BLITZ_UNFIRED_BUCKETS = (
    ("pulled", "pulled"),
    ("replan", "replan"),
    ("errored", "errored"),
    ("surfacedToPm", "surfaced-to-pm"),
    ("adjudicated", "adjudicated"),
    ("xsRuns", "xs-run"),
    ("routedElsewhere", "routed-elsewhere"),
)


def not_fired_entry(
    *,
    reason: str,
    plan: Optional[str] = None,
    baton: Optional[str] = None,
    wave: Optional[int] = None,
    detail: Optional[str] = None,
) -> dict:
    """A ``{plan, reason, wave?, baton?, detail?}`` item; keys whose value is None are left out."""
    if reason not in NOT_FIRED_REASONS:
        raise ValueError(f"not-fired reason {reason!r} is not in NOT_FIRED_REASONS")
    candidates = (("plan", plan), ("reason", reason), ("wave", wave), ("baton", baton), ("detail", detail))
    return {k: v for k, v in candidates if v is not None}


def not_fired_refusal(value: Any) -> Optional[str]:
    """None for a valid not-fired list, else a message naming the first bad index."""
    if not isinstance(value, (list, tuple)):
        return f"{NOT_FIRED_KEY} must be a list, got {type(value).__name__}"
    for i, item in enumerate(value):
        if not isinstance(item, Mapping):
            return f"{NOT_FIRED_KEY}[{i}] must be an object"
        if item.get("reason") not in NOT_FIRED_REASONS:
            return f"{NOT_FIRED_KEY}[{i}] reason {item.get('reason')!r} is not in NOT_FIRED_REASONS"
        if not any(isinstance(item.get(k), str) and item.get(k) for k in ("plan", "baton")):
            return f"{NOT_FIRED_KEY}[{i}] needs a non-empty str plan or baton"
    return None


ASKS_ITEM_KEYS: tuple[str, ...] = (
    "ask",
    "source",
    "sender",
    "relayed_text",
    "route_preference",
    "em_rationale",
    "em_context",
    "context",
    "label",
    "after",
    "repo",
    "family",
    "writes",
    "stop_after",
    "after_run",
    "pm_turn_ref",
)

AFTER_RUN_KEY = "after_run"
AFTER_RUN_KINDS = ("run_end", "run_landed")
# external-constraint: sizing-object.schema.json admits only string values under em_analysis, so the blockers ride as JSON text.
STAGE_BLOCKERS_KEY = "stage_blockers"


def parse_after_run(where: str, value: object) -> tuple[str, str]:
    """`(kind, run_id)` of an ``asks[i].after_run`` object ``{run_id, kind?}``; kind defaults to ``run_end``.

    Raises ValueError naming ``where``.after_run for a non-object, an extra key, an empty run id or a kind
    outside ``AFTER_RUN_KINDS``."""
    key = f"{where}.{AFTER_RUN_KEY}"
    if not isinstance(value, Mapping):
        raise ValueError(f"{key} must be an object {{run_id, kind}}")
    extra = [k for k in value if k not in ("run_id", "kind")]
    if extra:
        raise ValueError(f"{key}: unknown key {extra[0]!r}. Accepted: run_id, kind")
    run_id, kind = value.get("run_id"), value.get("kind", "run_end")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError(f"{key}.run_id must be a non-empty string")
    if kind not in AFTER_RUN_KINDS:
        raise ValueError(f"{key}.kind {kind!r} is not one of {', '.join(AFTER_RUN_KINDS)}")
    return kind, run_id.strip()


def encode_stage_blockers(blockers: Iterable[tuple[str, str]]) -> str:
    """The `em_analysis[STAGE_BLOCKERS_KEY]` value for `(kind, run_id)` pairs; "" when none."""
    typed = [{"kind": k, "ref": r} for k, r in dict.fromkeys(blockers)]
    return json.dumps(typed, sort_keys=True) if typed else ""


def decode_stage_blockers(analysis: object) -> list[dict]:
    """The typed `{kind, ref}` blockers a sizing's `em_analysis` carries; [] when absent or malformed."""
    raw = analysis.get(STAGE_BLOCKERS_KEY) if isinstance(analysis, Mapping) else None
    try:
        typed = json.loads(raw) if isinstance(raw, str) and raw else []
    except ValueError:
        return []
    return [
        {"kind": b["kind"], "ref": b["ref"]}
        for b in typed if isinstance(b, dict) and b.get("kind") in AFTER_RUN_KINDS and isinstance(b.get("ref"), str) and b["ref"]
    ] if isinstance(typed, list) else []


def unknown_keys_refusal(where: str, supplied: Iterable[str], accepted: Sequence[str]) -> Optional[str]:
    """None when every supplied key is accepted, else one sentence naming the first unknown key
    (supplied order) and the accepted keys (declared order)."""
    for key in supplied:
        if key not in accepted:
            return f"{where}: unknown key {key!r}. Accepted: {', '.join(accepted)}"
    return None


def resolve_after(where: str, refs: object, labels: Sequence[str], index: int) -> tuple[int, ...]:
    """Indices of the earlier siblings an ``asks[index].after`` list names (a label or a 0-based index).

    Raises ValueError naming ``where``.after for a non-list, an entry that is neither a non-empty
    string nor an int, or one naming no sibling earlier than ``index`` (unknown, itself, or later).
    """
    key = f"{where}.after"
    if not isinstance(refs, list) or not refs:
        raise ValueError(f"{key} must be a non-empty list of earlier sibling labels or indices")
    out: list[int] = []
    for ref in refs:
        if isinstance(ref, bool) or not isinstance(ref, (int, str)):
            raise ValueError(f"{key}: {ref!r} is neither a sibling label nor an index")
        if isinstance(ref, int):
            hit = ref if 0 <= ref < index else None
        else:
            hit = next((k for k in range(index) if labels[k] == ref.strip()), None)
        if hit is None:
            raise ValueError(f"{key}: {ref!r} names no earlier sibling of this submission")
        if hit not in out:
            out.append(hit)
    return tuple(out)


def ledger_partition(parent_row_ids: Sequence[str], slices: Sequence[AskSlice]) -> Optional[str]:
    """Refusal text naming every unclaimed and every doubly-claimed parent row, else None.

    No row is exempt. A row a slice claims that the parent does not hold counts as unknown and is named.
    """
    parent = list(dict.fromkeys(parent_row_ids))
    known = set(parent)
    claims: dict[str, int] = {}
    unknown: list[str] = []
    for sl in slices:
        for row in dict.fromkeys(sl.rows):
            claims[row] = claims.get(row, 0) + 1
            if row not in known and row not in unknown:
                unknown.append(row)
    unclaimed = [r for r in parent if claims.get(r, 0) == 0]
    doubled = [r for r in parent if claims.get(r, 0) > 1]
    if not (unclaimed or doubled or unknown):
        return None
    parts = []
    if unclaimed:
        parts.append("unclaimed rows: " + ", ".join(unclaimed))
    if doubled:
        parts.append("doubly-claimed rows: " + ", ".join(doubled))
    if unknown:
        parts.append("rows not in the parent register: " + ", ".join(unknown))
    return "Partition refused; " + "; ".join(parts) + ". Every parent row belongs to exactly one slice."


def _norm(path: str) -> PurePosixPath:
    return PurePosixPath(path.replace("\\", "/").strip("/"))


_GLOB_CHARS = frozenset("*?[")


def _segment_compatible(x: str, y: str) -> bool:
    xg = bool(_GLOB_CHARS & set(x))
    yg = bool(_GLOB_CHARS & set(y))
    if xg and yg:
        return True
    if xg:
        return fnmatchcase(y, x)
    if yg:
        return fnmatchcase(x, y)
    return x == y


def _paths_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """True when two declared writes can name a common path; either may be a glob (``**`` spans
    segments) and a path that is a directory prefix of the other overlaps it. Two globs overlap
    unless a literal segment rules it out. A ``**`` may swallow the last segment of the other path, so a
    glob overlaps a bare directory it could reach into (``src/**/*.py`` vs ``src/foo``)."""

    def m(i: int, j: int) -> bool:
        if i == len(a) or j == len(b):
            return True
        if a[i] == "**" and (m(i + 1, j) or m(i, j + 1)):
            return True
        if b[j] == "**" and (m(i, j + 1) or m(i + 1, j)):
            return True
        return a[i] != "**" and b[j] != "**" and _segment_compatible(a[i], b[j]) and m(i + 1, j + 1)

    return m(0, 0)


def _writes_overlap(a: Optional[Sequence[str]], b: Optional[Sequence[str]]) -> bool:
    if a is None or b is None:
        return True
    for x in a:
        px = _norm(x).parts
        for y in b:
            if _paths_overlap(px, _norm(y).parts):
                return True
    return False


def _earlier_wave(earlier: AskSlice, later: AskSlice) -> bool:
    return earlier.wave is not None and later.wave is not None and earlier.wave < later.wave


def after_edges(slices: Sequence[AskSlice]) -> dict[int, tuple[int, ...]]:
    """Map slice index to the earlier indices it must follow.

    j follows earlier i when both declare writes and those overlap (exact path, one a directory
    prefix of the other, or a glob covering a path or intersecting another glob), when both carry a ``wave`` and i's is lower, or when j declared ``after`` naming i. A slice with no ``writes``
    hint overlaps nothing here: the sizings arm fills undeclared slices from their sizing's plan spine
    before calling (``sibling_footprint.inferred_writes``), and the stage-time footprint claim is the
    backstop for the rest. An empty ``writes`` list likewise overlaps nothing.
    """
    edges: dict[int, tuple[int, ...]] = {}
    for j, later in enumerate(slices):
        edges[j] = tuple(
            i
            for i in range(j)
            if (
                slices[i].writes is not None
                and later.writes is not None
                and _writes_overlap(slices[i].writes, later.writes)
            )
            or _earlier_wave(slices[i], later)
            or i in later.after
        )
    return edges


_OUT_OF_FAN_OUT = ", which is not in this fan-out"
_BLOCKED_BY_PREFIX = "blocked_by "


class HoldReason(str):
    """A hold-reason string equal to its plain text that also carries ``held_on`` (the out-of-fan-out blocker id)
    or ``via`` (the in-fan-out held item id a chained hold follows)."""

    held_on: str
    via: str

    def __new__(cls, text: str, held_on: str = "", via: str = "") -> "HoldReason":
        obj = super().__new__(cls, text)
        obj.held_on = held_on
        obj.via = via
        return obj


def held_on_of(hold_reason: Any) -> str:
    """The out-of-fan-out blocker id of a hold reason: ``held_on`` when it carries one, else the id parsed from
    the ``blocked_by X, which is not in this fan-out`` text; ``""`` for any other reason (an in-fan-out hold)."""
    carried = getattr(hold_reason, "held_on", "")
    if carried:
        return carried
    text = hold_reason if isinstance(hold_reason, str) else ""
    if text.startswith(_BLOCKED_BY_PREFIX) and text.endswith(_OUT_OF_FAN_OUT):
        return text[len(_BLOCKED_BY_PREFIX):-len(_OUT_OF_FAN_OUT)]
    return ""


def held_blocker(ident: str) -> dict:
    """The typed blocker ``blocker_check.evaluate`` / ``held.hold`` take for the out-of-fan-out id ``ident``."""
    return {"kind": "run_landed", "ref": ident}


def held_blocker_landed(root: Any, run: SiblingRun) -> bool:
    """True when ``run`` is held on an out-of-fan-out blocker whose ``run_landed`` blocker has cleared.

    Reads ``run.held_on``, else the id in ``run.hold_reason`` (a record minted before ``held_on``). A run not
    held, held on an in-fan-out blocker, or whose blocker is pending or dead reads False. No git spawn."""
    if run.status != STATUS_HELD:
        return False
    ident = run.held_on or held_on_of(run.hold_reason)
    if not ident:
        return False
    from coordinator_core.ops.dispatch_emit import blocker_check

    return blocker_check.evaluate(Path(root), held_blocker(ident)).cleared


def blocked_by_edges(
    ids: Sequence[Sequence[str]],
    blocked_by: Sequence[Sequence[str]],
    writes: Sequence[Optional[Sequence[str]]],
) -> tuple[dict[int, tuple[int, ...]], dict[int, str]]:
    """``(edges, holds)`` for parallel per-item sequences of ids, blocked_by and writes.

    ``edges`` maps every item index to the indices it must follow (empty for a held item); ``holds``
    maps a held item to its reason. Item i follows each batch item its blocked_by names, in any
    submission position. A blocked_by naming no batch id, or a held item, holds i with the first such
    id in blocked_by order; holds propagate to dependants. Writes overlap between two non-held items
    that blocked_by does not order adds an edge from the later item in the stable topological order
    (ties by submission index) to the earlier, so edges never cycle and never touch a held item.
    The wave plays no part. Raises ValueError for an id claimed by two items, an item blocked by its
    own id, or a blocked_by cycle among batch items.
    """
    n = len(ids)
    owner: dict[str, int] = {}
    for i, item_ids in enumerate(ids):
        for ident in item_ids:
            if owner.setdefault(ident, i) != i:
                raise ValueError(f"id {ident!r} is claimed by items {owner[ident]} and {i}")
    for i in range(n):
        if any(owner.get(b) == i for b in blocked_by[i]):
            raise ValueError(f"item {i} is blocked by its own id")
    deps = [{owner[b] for b in blocked_by[i] if b in owner} for i in range(n)]

    order: list[int] = []
    remaining = set(range(n))
    while remaining:
        ready = [i for i in sorted(remaining) if not (deps[i] & remaining)]
        if not ready:
            raise ValueError("blocked_by cycle among items " + ", ".join(map(str, sorted(remaining))))
        order.append(ready[0])
        remaining.discard(ready[0])

    holds: dict[int, str] = {}
    for i in order:
        for b in blocked_by[i]:
            if b not in owner:
                holds[i] = HoldReason(f"blocked_by {b}{_OUT_OF_FAN_OUT}", held_on=b)
            elif owner[b] in holds:
                holds[i] = HoldReason(f"blocked_by {b}, which is held", via=b)
            else:
                continue
            break

    anc: dict[int, set[int]] = {}
    follows: dict[int, set[int]] = {i: set() if i in holds else set(deps[i]) for i in range(n)}
    placed: list[int] = []
    for b in order:
        if b in holds:
            continue
        anc[b] = set()
        for d in follows[b]:
            anc[b] |= anc[d] | {d}
        for a in placed:
            if a not in anc[b] and _writes_overlap(writes[a], writes[b]):
                follows[b].add(a)
                anc[b] |= anc[a] | {a}
        placed.append(b)
    return {i: tuple(sorted(follows[i])) for i in range(n)}, holds


def release(
    parent: ParentRecord,
    statuses: Mapping[str, str],
    skip: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Run ids a close frees, in submission order.

    A run is released when it is waiting (`after` or `queued`) and every `after` predecessor reads
    `landed`. A halted predecessor never releases its successors. A run in *skip* is never freed.
    """
    freed = []
    for run in parent.runs:
        if statuses.get(run.run_id, run.status) not in (STATUS_AFTER, STATUS_QUEUED) or run.run_id in skip:
            continue
        if any(statuses.get(p) != STATUS_LANDED for p in run.after):
            continue
        if any(statuses.get(external_key(x)) != STATUS_LANDED for x in run.after_external):
            continue
        freed.append(run.run_id)
    return tuple(freed)
