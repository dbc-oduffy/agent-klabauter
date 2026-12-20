"""Pure contract for the `--ask` gate: sizing load, arm selection, fire refusals, stage-1 plan path, resumable plan.

`ask_gate` and `ask_compose` build against these names. Nothing here
writes, spawns, or reroutes: a sizing whose route disagrees with its arm is refused by field.
"""

from __future__ import annotations

import copy
import json
import re
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator, Mapping, Optional, Sequence

import yaml

from coordinator_core.frontmatter.yaml_load import safe_load as _yaml_safe_load
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops._sizing_citation import resolve_sizing_citation
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ALL_LANDED_HALT_KIND,
    LEDGER_HALT_KIND,
    RECORD_DIR_ROOT,
    SPINE_SUFFIX,
    UNCLAIMED_ROWS_HALT_KIND,
    LedgerHalt,
    ResumePlan,
    ledger_halt_path,
    read_ledger_halt,
    rulable_ids,
)
from coordinator_core.ops.dispatch_emit.run_credit import credits_for_sizing

COMMIT_HALT_KIND = "commit"
#: `run_id` of an all-landed halt when no halted run is known.
ALL_LANDED_NO_RUN = "none"
#: `resume_ledger` key naming the ids the halt itself blocked on, a subset of `blocking`: only these
#: owe work changed since the halt commit. Rows judged afterwards were not halt-blocking and stay met.
RESUME_LEDGER_HALT_BLOCKING_FIELD = "halt_blocking"
from coordinator_core.ops.sizing_acceptance import lacks_human_acceptance, sizing_acceptance_skipped
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import locate, write_rel
from coordinator_core.sizing_route_table import _BASE_ROUTE_BY_TSHIRT

ARM_XS, ARM_S, ARM_M_PLUS, ARM_ROADMAP = "xs", "s", "m_plus", "roadmap"

OUTSIDE_CREDIT_REASON = "landed outside the executor at {sha}"
# Leave headroom for the rest of the gate under its 500 ms process budget.
OUTSIDE_CREDIT_BUDGET_SECS = 0.45
ARM_ROUTE = {ARM_XS: "dispatch", ARM_S: "spec-dispatch", ARM_M_PLUS: "plan", ARM_ROADMAP: "roadmap"}
_PM_DECISION = "pm-decision"
_ROADMAP_EXIT = "roadmap"

_ARM_BY_ROUTE = {ARM_ROUTE[ARM_XS]: ARM_XS, ARM_ROUTE[ARM_S]: ARM_S}
# A size's arm follows its routed table entry; routes with no dispatch arm (plan, pm-decision, goal-setting) fire m_plus.
_TSHIRT_ARM = {t: _ARM_BY_ROUTE.get(r, ARM_M_PLUS) for t, r in _BASE_ROUTE_BY_TSHIRT.items()}
_FIREABLE_STATUS = ("sized", "routed")
# Literal `_scaffold_sizing` in coordinator-doc-new writes for intent and premise.evidence.
_SCAFFOLD_PLACEHOLDER = "PLACEHOLDER"
STATEMENT_ABSENT_PREFIX = "`exit_criterion.statement` is absent"


class SizingFireRefused(ValueError):
    """A sizing that cannot fire; `fields` carries one message per failing input.

    `locations` holds one dict per rulings-gate hit with exactly the keys `source, sentence, line, text,
    ruling, kind`; it is empty for every other refusal."""

    def __init__(self, fields: Sequence[str], locations: Sequence[dict] | None = None) -> None:
        self.fields = list(fields)
        self.locations: list[dict] = list(locations or [])
        super().__init__("; ".join(self.fields))


class SizingHandBack(Exception):
    """A shape-routed sizing: a clean hand-back to the PM, not a refusal; `line` is the one printed line."""

    def __init__(self, line: str):
        self.line = line
        super().__init__(line)


#: The parse memo of the open `sizing_memo()` scope, keyed (path, mtime_ns, size); None outside one.
_SIZING_MEMO: ContextVar[dict | None] = ContextVar("sizing_memo", default=None)


@contextmanager
def sizing_memo() -> Iterator[None]:
    """Scope in which `load_sizing` parses a sizing file once per (path, mtime_ns, size).

    Per-call only, never process-wide: the warm engine outlives a submission, and an mtime key
    alone would serve a stale parse after a same-tick rewrite. Re-entry joins the open scope."""
    if _SIZING_MEMO.get() is not None:
        yield
        return
    token = _SIZING_MEMO.set({})
    try:
        yield
    finally:
        _SIZING_MEMO.reset(token)


_ARCHIVE_SIZINGS_SUBDIR = ("archive", "sizings")


def _regular_stat(p: Path):
    try:
        st = p.stat()
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


_IMMUTABLE_LEAVES = (str, int, float, bool, type(None))


def _copy_tree(value):
    """`copy.deepcopy` for a parsed YAML tree: plain dicts and lists are rebuilt, immutable scalar leaves
    are shared, any other type falls back to `deepcopy`. Several times cheaper on a thousands-of-rows register."""
    kind = type(value)
    if kind is dict:
        return {k: _copy_tree(v) for k, v in value.items()}
    if kind is list:
        return [_copy_tree(v) for v in value]
    if kind in _IMMUTABLE_LEAVES:
        return value
    return copy.deepcopy(value)


#: The run whose pinned records back a sizing the tree no longer holds; set for one resumed emit so the
#: gate and compose readers beneath it find the pinned sizing without a `run_id` threaded through each.
RESUME_PIN_RUN_ID: ContextVar[str | None] = ContextVar("sizing_resume_pin_run_id", default=None)


def _pinned_sizing(root: Path, run_id: str | None, sizing_rel: str) -> Path | None:
    """The run's pinned copy of `sizing_rel`, else None."""
    run_id = run_id or RESUME_PIN_RUN_ID.get()
    if not run_id:
        return None
    rel = Path(sizing_rel)
    if rel.is_absolute():
        try:
            rel = rel.relative_to(root)
        except ValueError:
            return None
    from coordinator_core.ops.dispatch_emit import run_pins

    return run_pins.resolve(root, run_id, rel.as_posix())


def load_sizing(repo_root: Path, sizing_rel: str, run_id: str | None = None) -> dict:
    """Read a sizing YAML under `<repo_root>/state/sizings/`, else its archived copy, else `run_id`'s pinned copy.

    A miss at the hot path resolves through `resolve_sizing_citation` into `archive/sizings/`;
    an archived sizing is terminal, so this is a read-only path. When both miss and `run_id` (default:
    the open `RESUME_PIN_RUN_ID`) names a run, the copy pinned in that run's record answers instead.
    """
    root = Path(repo_root)
    p = Path(sizing_rel)
    if not p.is_absolute():
        p = root / p
    hot_home = Path(record_homes.home_dir(str(root), "sizings"))
    archive_home = root.joinpath(*_ARCHIVE_SIZINGS_SUBDIR)
    requested = p
    p = contained_path(requested, [hot_home, archive_home])
    if p is None:
        raise SizingFireRefused([f"sizing escapes state/sizings/: {sizing_rel!r}"])
    st = _regular_stat(p)
    if st is None:
        archived = resolve_sizing_citation(root, record_homes.record_path(str(root), "sizings", p.name))
        archived = contained_path(archived, [hot_home, archive_home]) if archived is not None else None
        if archived is not None:
            p = archived
            st = _regular_stat(p)
    if st is None:
        pinned = _pinned_sizing(root, run_id, sizing_rel)
        if pinned is not None:
            p = pinned
            st = _regular_stat(p)
    if st is None:
        raise SizingFireRefused([f"sizing-object not found on disk: {sizing_rel}"])
    memo = _SIZING_MEMO.get()
    key = (str(p), st.st_mtime_ns, st.st_size)
    if memo is not None and key in memo:
        return _copy_tree(memo[key])
    try:
        doc = _yaml_safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SizingFireRefused([f"sizing-object is not valid YAML: {exc}"]) from exc
    if not isinstance(doc, dict):
        raise SizingFireRefused(["sizing-object is not a YAML mapping"])
    if memo is not None:
        memo[key] = doc
        return _copy_tree(doc)
    return doc


def inherited_interaction_mode(sizing: Mapping, repo_root: Path) -> str | None:
    """The `interaction_mode` a sibling of this sizing's fan-out records, else None.

    Reads the sizing's `em_analysis.ask_parent` marker, the fan-out's parent record (the run's
    tracked copy, else the runtime one), then each sibling sizing in submission order until one
    records a mode. Reads only; a missing or malformed marker, record or sibling yields None.
    """
    import json

    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as fc

    analysis = sizing.get("em_analysis")
    parsed = fc.parse_ask_parent(analysis.get("ask_parent") if isinstance(analysis, Mapping) else None)
    if parsed is None:
        return None
    parent_id, run_id = parsed
    root = Path(repo_root)
    record = None
    for rel in (fc.run_parent_copy_rel(run_id), fc.parent_record_rel(parent_id)):
        try:
            record = fc.ParentRecord.from_json(json.loads((root / rel).read_text(encoding="utf-8")))
            break
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if record is None:
        return None
    for run in record.runs:
        if run.run_id == run_id or not run.slice_sizing:
            continue
        try:
            mode = load_sizing(root, run.slice_sizing).get("interaction_mode")
        except SizingFireRefused:
            continue
        if isinstance(mode, str) and mode.strip():
            return mode.strip()
    return None


def load_sizing_effective(repo_root: Path, sizing_rel: str) -> dict:
    """`load_sizing`, with a missing `interaction_mode` filled in memory.

    Fill order: `inherited_interaction_mode`, then the fleet-resolved mode `sizing-assemble` uses
    when no `--interaction-mode` is passed. The one seam for a fire's readers: the file is never
    backfilled and a recorded mode is never overridden.
    """
    doc = load_sizing(repo_root, sizing_rel)
    if not doc.get("interaction_mode"):
        mode = inherited_interaction_mode(doc, Path(repo_root)) or _fleet_interaction_mode()
        if mode:
            doc = {**doc, "interaction_mode": mode}
    return doc


def ask_resume_needs_sizing(repo_root: Path, sizing_rel: str, run_id: str) -> bool:
    """True when `run_id` is an `ask-` run whose sizing at `sizing_rel` still needs the size stage (an intake mint or `draft`).

    Such a resume re-enters sizing in-run; it never meets the fire's `_FIREABLE_STATUS` check. A warp run, a settled
    sizing, or a sizing that does not load is False, so every other refusal is unchanged.
    """
    from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id
    from coordinator_core.ops.sizing_intake_contract import needs_size_stage

    if not is_ask_run_id(run_id):
        return False
    try:
        return needs_size_stage(load_sizing(Path(repo_root), sizing_rel, run_id))
    except (SizingFireRefused, OSError, ValueError, KeyError):
        return False


_fleet_mode_provider: Callable[[], str | None] | None = None


def set_fleet_mode_provider(provider: Callable[[], str | None] | None) -> None:
    """Install the callable that resolves the fleet `interaction_mode`; None removes it.

    The fleet record is read by the installing process (a sanctioned reader), never by this
    module: importing `mode_resolution` here would make the engine's whole import closure a reader.
    """
    global _fleet_mode_provider
    _fleet_mode_provider = provider


def _fleet_interaction_mode() -> str | None:
    """The installed provider's mode; None when no provider is installed or it cannot resolve."""
    if _fleet_mode_provider is None:
        return None
    try:
        mode = _fleet_mode_provider()
    except Exception:
        return None
    return mode.strip() if isinstance(mode, str) and mode.strip() else None


def effective_route(sizing: Mapping) -> object:
    """`route`, except a `pm-decision` whose recorded `xl_exit` resolves it: the plan-resolving
    exit (plan_gate's constant) to `plan`, `fan_out` to plan_gate's FAN_OUT_ROUTE, `roadmap` to
    `roadmap`. An unresolved one stays. A `goal-setting` route with `xl_exit: roadmap` also
    resolves to `roadmap`, as does one carrying a `goal_id` (the goal it landed as): the room
    route is over once the PM has recorded that exit or the goal is ratified."""
    route = sizing.get("route")
    if route == "goal-setting":
        goal_id = sizing.get("goal_id")
        if sizing.get("xl_exit") == _ROADMAP_EXIT or (isinstance(goal_id, str) and goal_id.strip()):
            return _ROADMAP_EXIT
    if route != _PM_DECISION:
        return route
    from coordinator_core.roadmap.plan_gate import (
        _XL_EXIT_FAN_OUT,
        _XL_EXIT_RESOLVING_TO_PLAN,
        FAN_OUT_ROUTE,
    )

    xl_exit = sizing.get("xl_exit")
    if xl_exit == _XL_EXIT_FAN_OUT:
        return FAN_OUT_ROUTE
    if xl_exit == _XL_EXIT_RESOLVING_TO_PLAN:
        return "plan"
    return _ROADMAP_EXIT if xl_exit == _ROADMAP_EXIT else route


def resolve_arm(sizing: Mapping) -> str:
    """The arm keyed by `estimate.tshirt`, ARM_ROADMAP for an XL+ roadmap route; an absent or
    unknown size is a refusal."""
    est = sizing.get("estimate")
    tshirt = est.get("tshirt") if isinstance(est, Mapping) else None
    arm = _TSHIRT_ARM.get(tshirt)
    if arm is None:
        raise SizingFireRefused(
            [f"`estimate.tshirt` is {tshirt!r} — expected one of {sorted(_TSHIRT_ARM)}"]
        )
    # L's table route is `plan`; a recorded `spec-dispatch` is the one route that moves it to arm S.
    if tshirt == "L" and sizing.get("route") == ARM_ROUTE[ARM_S]:
        arm = ARM_S
    if arm == ARM_M_PLUS and tshirt in ("XL", "XXL") and effective_route(sizing) == _ROADMAP_EXIT:
        return ARM_ROADMAP
    return arm


def apply_in_run_resize(
    sizing: Mapping, sizing_rel: str, reported_tshirt: str, repo_root: Path, basis: str
) -> tuple[str, dict, tuple[str, ...]]:
    """Apply a planner- or executor-reported t-shirt that differs from the sizing's.

    Returns `(arm, amended sizing, detents)`. `in_run_widen.resize_verdict` decides: continue
    amends the sizing through `sizing.resize`, re-resolves the arm with `resolve_arm`, and
    returns the detents `sizing_assemble.route` raises for the new size (a resize basis is not
    scout evidence, so `xxl_unprobed` fires on XXL as for any XXL sizing); flag raises
    SizingFireRefused naming a possible engine error or misplaced premise. An unchanged size
    returns the sizing as is. No budget value is touched.
    No production caller yet: the planner/executor t-shirt report is not wired into `resolve_arm`.
    """
    from coordinator_core.ops.dispatch_emit.in_run_widen import resize_verdict

    est = sizing.get("estimate")
    old = est.get("tshirt") if isinstance(est, Mapping) else None
    new = str(reported_tshirt).strip().upper()
    if old == new:
        return resolve_arm(sizing), dict(sizing), ()
    if resize_verdict(str(old), new) == "flag":
        raise SizingFireRefused(
            [
                f"reported size {new} against sizing {old}: a jump this large is a possible engine "
                "error or misplaced premise; flag to the EM, resize with `sizing.resize` once confirmed"
            ]
        )
    from coordinator_core.ops.sizing_resize import _handler as _resize_op
    from coordinator_core.sizing_assemble import route as _assemble_route

    res = _resize_op({"sizing": sizing_rel, "tshirt": new, "basis": basis}, repo_root=Path(repo_root))
    if res.get("exit_code") != 0:
        raise SizingFireRefused([f"in-run resize to {new} failed: {res.get('error')}"])
    amended = load_sizing(Path(repo_root), sizing_rel)
    detents = tuple(_assemble_route(estimate={"tshirt": new}, scout_evidence=[])["detents"])
    return resolve_arm(amended), amended, detents


DATE_HEAD_PATTERN = r"\d{4}-\d{2}-\d{2}-"


def s_plan_path(sizing_rel: str) -> str:
    """Stage-1 plan location a new plan is written at, `docs/plans/<YYYY-MM>/<sizing-stem>.md`; a repeated leading `YYYY-MM-DD-` collapses to one."""
    return write_rel("docs/plans", f"{_s_plan_stem(sizing_rel)}.md")


def _s_plan_stem(sizing_rel: str) -> str:
    stem = PurePosixPath(str(sizing_rel).replace(chr(92), "/")).stem
    return re.sub(rf"^({DATE_HEAD_PATTERN})(?:{DATE_HEAD_PATTERN})+", r"\1", stem)


def s_plan_located(repo_root: str | Path, sizing_rel: str) -> str:
    """Where the sizing's stage-1 plan lives now: a flat or REDIRECTS-named plan if present, else `s_plan_path`."""
    return locate(str(repo_root), f"docs/plans/{_s_plan_stem(sizing_rel)}.md")


def single_dated_plan_edge(plan_rel: str) -> str:
    """`plan_rel` with a repeated leading `YYYY-MM-DD-` on its file name collapsed to one; inner dates untouched."""
    head, sep, name = str(plan_rel).replace(chr(92), "/").rpartition("/")
    return head + sep + re.sub(rf"^({DATE_HEAD_PATTERN})(?:{DATE_HEAD_PATTERN})+", r"\1", name)


def flat_plan_edge(plan_rel: str) -> str:
    """`plan_rel` with a `docs/plans/YYYY-MM/` month directory dropped to the flat `docs/plans/` path; other paths unchanged."""
    return re.sub(r"^(docs/plans/)\d{4}-\d{2}/", r"\1", str(plan_rel).replace(chr(92), "/"))


def resolve_plan_edge(repo_root: str | Path, plan_rel: str) -> str | None:
    """The existing plan file a `plan:` edge names, as a forward-slash path, else None.

    Tries the edge, its single-dated twin, the flat `docs/plans/` path, then the `docs/plans/YYYY-MM/`
    month directory read off a leading date (an undated name gets no month candidate).
    """
    root = Path(repo_root)
    edge = str(plan_rel).replace(chr(92), "/")
    candidates = [edge, single_dated_plan_edge(edge)]
    candidates.append(flat_plan_edge(candidates[-1]))
    head, _, name = candidates[-1].rpartition("/")
    month = re.match(r"(\d{4}-\d{2})-\d{2}-", name)
    if month and head == "docs/plans":
        candidates.append(f"{head}/{month.group(1)}/{name}")
    for rel in candidates:
        if (root / rel).is_file():
            return rel
    return None


#: JS twin of `s_plan_path`, built from the same pattern; the planner prompt names its result.
PLAN_PATH_JS = (
    "const _planPathFor = (rel) => { const s = String(rel).replace(/\\\\/g, '/').split('/').pop()"
    ".replace(/\\.[^.]*$/, '').replace(/^(" + DATE_HEAD_PATTERN + ")(?:" + DATE_HEAD_PATTERN
    + ")+/, '$1'); const m = /^(\\d{4}-\\d{2})-\\d{2}(?!\\d)/.exec(s);"
    " return 'docs/plans/' + (m ? m[1] + '/' : '') + s + '.md'; };"
)


def evicted_coded_rows(root: Path, rows: Sequence, run_id: str | None) -> frozenset[str]:
    """Coded rows whose evicted outputs are missing or restored but unlanded."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import _load
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    coded = [row for row in rows if isinstance(row, dict) and row.get("disposition") == "coded"]
    if not coded or not run_id:
        return frozenset()
    record = record_dir(root, run_id)
    writes = {path for row in coded for path in row.get("writes") or ()}
    evicted = {path: entry for path, entry in _load(record).items()
               if path in writes and "head" in entry and contained_path(root / path, [root])}
    if not evicted:
        return frozenset()
    current = {path: fingerprint(root, path) for path in evicted}
    candidates = {path for path, entry in evicted.items()
                  if current[path] == entry["head"] != entry["blob"]
                  and (entry["head"] is not None or not (root / path).exists())}
    try:
        raw = json.loads((record / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
        deltas = raw.get("paths") if isinstance(raw, dict) else None
    except (OSError, ValueError):
        deltas = None
    if isinstance(deltas, dict):
        # A stage can restore bytes and then fail before its receipt. That is still unlanded work.
        matching = [path for path in evicted.keys() - candidates if current[path] is not None
                    and isinstance(deltas.get(path), dict) and deltas[path].get("blob") == current[path]]
        if matching:
            from coordinator_core.git.git_state import head_blobs

            heads = head_blobs(root, matching)
            candidates.update(path for path in matching if heads.get(path, (None, None))[1] != current[path])
    return frozenset(row["id"] for row in coded if candidates.intersection(row.get("writes") or ()))


def halted_run_row_ids(record: Path) -> frozenset[str]:
    """Row ids the halted run carried: those its `manifest.json` staged, owed or gated; empty when absent."""
    try:
        manifest = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(manifest, dict):
        return frozenset()
    return frozenset(
        item["id"] for key in ("rows", "owed", "gated") if isinstance(manifest.get(key), list)
        for item in manifest[key] if isinstance(item, dict) and isinstance(item.get("id"), str)
    )


def withheld_delivered_rows(root: Path, rows: Sequence, run_id: str | None) -> frozenset[str]:
    """Open rows the halted run delivered into its withheld own delta, never stamped `coded`.

    A row is delivered when the halted run carried it (`halted_run_row_ids`) and returned it DONE (`row_returns`), every `writes` path is held
    in `withheld-own-delta.json` at its current fingerprint, or recorded in `evicted.json` with
    `blob == head` (the run left it unchanged), and at least one write is held in the withheld own delta.
    A row added after the halt is never delivered; a missing or unreadable record credits nothing.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import _load
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS

    open_rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
                 and row.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
                 and isinstance(row.get("writes"), (list, tuple)) and row.get("writes")]
    if not open_rows or not run_id:
        return frozenset()
    record = record_dir(root, run_id)
    carried = halted_run_row_ids(record)
    open_rows = [row for row in open_rows if row["id"] in carried]
    if not open_rows:
        return frozenset()
    from coordinator_core.ops.dispatch_emit import row_returns

    # trap: rows sharing a file all see it held; only a row that returned DONE wrote its part of it.
    returned = row_returns.read(record)
    open_rows = [row for row in open_rows if row_returns.is_done((returned.get(row["id"]) or {}).get("text"))]
    if not open_rows:
        return frozenset()
    try:
        raw = json.loads((record / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    deltas = raw.get("paths") if isinstance(raw, dict) else None
    if not isinstance(deltas, dict) or not deltas:
        return frozenset()
    evicted = _load(record)
    unchanged = {path for path, entry in evicted.items()
                 if isinstance(entry, dict) and "head" in entry and entry.get("blob") == entry["head"]}
    held: dict[str, bool] = {}

    def _held(path: str) -> bool:
        if path not in held:
            entry = deltas.get(path)
            held[path] = (isinstance(entry, dict) and contained_path(root / path, [root]) is not None
                          and (current := fingerprint(root, path)) is not None
                          and entry.get("blob") == current)
        return held[path]

    delivered = []
    for row in open_rows:
        writes = [w for w in row["writes"] if isinstance(w, str)]
        if len(writes) == len(row["writes"]) and any(_held(w) for w in writes) \
                and all(_held(w) or w in unchanged for w in writes):
            delivered.append(row["id"])
    return frozenset(delivered)


def resumable_plan(
    sizing: Mapping, sizing_rel: str, repo_root: Path, arm: str | None = None, *,
    eviction_run_id: str | None = None,
) -> ResumePlan | None:
    """The existing plan for this sizing and its rows still to run, else None.

    The plan is the sizing's `plan:` edge, else at arm S `s_plan_path`. Incomplete rows are those
    neither closed by disposition (`coded`, `delivered_elsewhere`, ...) nor landed by a checkpoint
    commit of this plan or a `ledger-check` halt commit whose `Halt-Plan:` names it; row reports
    on disk are stale history and do not refuse. A plan with rows, every one landed, resumes at its ledger: a ledger-halt pointer (`ledger-check` or `commit`
    halt) naming this plan and sizing with no row coded is carried in `ResumePlan.ledger`; with nothing to rule, an
    `ALL_LANDED_HALT_KIND` halt with empty `blocking` routes the run to verify the exit criterion.
    Failing that, a rulable register row or a not_met recorded outcome resumes it as a synthesised
    `ALL_LANDED_HALT_KIND` ledger resume (`_all_landed_halt`); a spine with no `coded` row also pays the
    one `resume_landed_state` git spawn. A plan with
    no readable spine or no rows is not resumable (None). An em-performed row (declared `performer: em`,
    or derived by `em_only_act`) that the plan's evidence sidecar carries under `em_discharged` counts
    landed, as in `read_spine` (`em_discharge_eligible`). A row the EM credited through
    `workflow.revise credit_chunks` on any run of this sizing (`run_credit.credits_for_sizing`) also counts
    landed: one date-floored scandir plus a `credit.jsonl` read per candidate dir, only while a row is
    still open. One file read, plus one more (the evidence sidecar) only when an open em-performed row exists; one `git log` only when a
    row is open. With rows left open, a ledger resume
    also needs the newest ledger-check halt's committed record to have staged every one of them
    (`_ledger_halt_for`), pointer or no pointer; a row it did not stage keeps `ResumePlan.rows`,
    except an inbound-memo-close row, which the halted manifest never stages and so is exempt.
    `ResumePlan.not_run_reasons` names the evidence for each spine row the gate does not stage, from
    sets already computed here (no new read or spawn). The halt pointer (`_own_pointer`) is read once
    here and handed to `_ledger_halt_for` and `_all_landed_halt`.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        load_rows_memo,
        with_canonical_disposition,
    )

    edge = sizing.get("plan")
    root = Path(repo_root)
    plan_rel = edge if isinstance(edge, str) and edge.strip() else (s_plan_located(root, sizing_rel) if arm == ARM_S else None)
    if plan_rel is not None and plan_rel == edge:
        plan_rel = resolve_plan_edge(root, plan_rel) or plan_rel
    if plan_rel is None and arm == ARM_XS:
        plan_rel = _xs_halt_spine(root, sizing_rel)
    if plan_rel is None:
        return None
    plan = contained_path(root / plan_rel, [root / "docs" / "plans", root / RECORD_DIR_ROOT])
    if plan is None or not plan.is_file():
        return None
    plan_text = plan.read_text(encoding="utf-8")
    result = load_rows_memo(plan_text)
    if result.status is not LocateStatus.LOCATED:
        return None
    rows = [with_canonical_disposition(r) for r in result.rows]
    ids = [r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)]
    if not ids:
        return None
    if _stopped_unreviewed_plan(root, sizing_rel, plan_rel, plan_text, rows):
        return None
    from coordinator_core.ops.dispatch_emit.halted_run import halted_run_to_resume

    halted_run = eviction_run_id or halted_run_to_resume(root, sizing_rel)
    evicted = evicted_coded_rows(root, rows, halted_run) if _coded_rows(rows) else frozenset()
    delivered = withheld_delivered_rows(root, rows, halted_run)
    reasons: dict[str, str] = {}
    open_ids = []
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            if r["id"] in delivered and r["id"] not in evicted:
                reasons[r["id"]] = "delivered in the halted run's withheld own delta"
            elif r["id"] in evicted or r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS:
                open_ids.append(r["id"])
            else:
                reasons[r["id"]] = f"disposition {r.get('disposition')}"
    if open_ids:
        kept_open = _drop_em_discharged(plan, plan_text, rows, open_ids)
        reasons.update({i: "em-discharged" for i in open_ids if i not in kept_open})
        open_ids = kept_open
    if open_ids:
        from coordinator_core.ops.dispatch_emit.spine_read import drop_em_leg_met

        kept_open = drop_em_leg_met(plan, plan_text, rows, open_ids)
        reasons.update({i: "em-leg-met" for i in open_ids if i not in kept_open})
        open_ids = kept_open
    open_pre = list(open_ids)
    credited: Mapping = {}
    if open_ids:
        credited = credits_for_sizing(root, sizing_rel)
        reasons.update({i: "credited by workflow.revise" for i in open_ids if i in credited})
        open_ids = [i for i in open_ids if i not in credited]
    state = None
    landed_open: tuple = ()
    pending = list(open_ids)
    record: object = _UNREAD
    named: list[str] = []
    if open_ids or not _terminal_coded(rows) or _sha_coded(rows):
        from coordinator_core.ops.dispatch_emit.emit import resume_landed_state

        state = resume_landed_state(root, plan_rel)
        record, named = _blocking_named_rows(root, plan_rel, sizing_rel, plan_text, rows, open_pre, state)
        landed = state.rows
        landed_open = tuple((i, state.row_shas[i]) for i in open_ids if i in landed and state.row_shas.get(i))
        reasons.update(
            {i: f"landed at {state.row_shas.get(i) or 'checkpoint'}" for i in open_ids if i in landed}
        )
        open_ids = [i for i in open_ids if i not in landed]
        pending = list(open_ids)
        if open_ids:
            from coordinator_core.ops.dispatch_emit.plan_row_coding import rows_landed_outside_executor

            outside = rows_landed_outside_executor(
                root, plan_rel, [r for r in rows if r.get("id") in open_ids and r.get("id") not in named
                                 and r.get("id") not in evicted],
                budget_secs=OUTSIDE_CREDIT_BUDGET_SECS,
            )
            landed_open += tuple((i, outside[i]) for i in open_ids if i in outside)
            reasons.update({i: OUTSIDE_CREDIT_REASON.format(sha=outside[i]) for i in open_ids if i in outside})
            open_ids = [i for i in open_ids if i not in outside]
    ledger_reasons = tuple(sorted((i, r) for i, r in reasons.items() if i not in pending))
    pointer = _own_pointer(root, plan_rel, sizing_rel)
    halt = None if evicted.intersection(open_ids) else _ledger_halt_for(
        root, plan_rel, sizing_rel, rows, open_ids, state, record, pointer=pointer,
    )
    if halt is not None:
        held = _held_rows(named, pending, credited, state)
        return ResumePlan(
            plan_rel, (), ledger=replace(halt, unlanded=tuple(pending)), held=held, not_run_reasons=ledger_reasons
        )
    if not open_ids:
        halt = _all_landed_halt(root, plan_rel, sizing, sizing_rel, state, pointer=pointer)
        if halt is not None:
            held = _held_rows(named, pending, credited, state)
            return ResumePlan(
                plan_rel, (), ledger=replace(halt, unlanded=tuple(pending)), held=held,
                not_run_reasons=ledger_reasons,
            )
        run = pointer.run_id if pointer is not None else (state.ledger_run if state is not None else None)
        verify = LedgerHalt(run or ALL_LANDED_NO_RUN, plan_rel, sizing_rel, (), halted=ALL_LANDED_HALT_KIND)
        return ResumePlan(plan_rel, (), ledger=verify, held=_held_rows(named, pending, credited, state), not_run_reasons=ledger_reasons)
    unclaimed_halt = _unclaimed_rows_halt(root, plan_rel, plan_text, sizing, sizing_rel, pending)
    if unclaimed_halt is not None:
        return ResumePlan(
            plan_rel, (), ledger=unclaimed_halt, held=_held_rows(named, pending, credited, state),
            not_run_reasons=ledger_reasons,
        )
    kept, kept_run = _kept_rows(root, sizing_rel, [i for i in open_ids if i not in evicted])
    return ResumePlan(
        plan_rel, tuple(open_ids), landed_open=landed_open, kept=kept, kept_run=kept_run,
        held=_held_rows(named, open_ids, credited, state),
        not_run_reasons=tuple(sorted(reasons.items())),
    )


#: `_ledger_halt_for`'s `record` when the caller has not read the halt record.
_UNREAD = object()

_REVIEWED_STATUSES = frozenset({"reviewed", "approved", "executing"})
_STATUS_LINE = re.compile(r"^status:\s*['\"]?([A-Za-z_-]+)", re.MULTILINE)


def _stopped_unreviewed_plan(root: Path, sizing_rel: str, plan_rel: str, plan_text: str, rows: Sequence) -> bool:
    """True when the plan was authored by a prior run of this sizing and nothing shows it was reviewed.

    Reviewed means any of: frontmatter `status` reviewed/approved; a row already `coded` (it ran);
    a prior run's `plan_review` receipt naming this plan (or naming no artifact); a prior run's
    `stage-receipt.json` (the plan was staged for execute, which follows review). A sizing with no
    bound run dir has a hand-authored plan and is adopted as before. Receipts are run-scoped and a
    refire is a new run id, so the prior runs are scanned, not the current run dir.
    """
    head = plan_text[:2000] if plan_text.startswith("---") else ""
    m = _STATUS_LINE.search(head)
    if m and m.group(1).lower() in _REVIEWED_STATUSES:
        return False
    if _coded_rows(rows):
        return False
    from coordinator_core.ops.dispatch_emit.halted_run import bound_runs

    bound = bound_runs(root, sizing_rel)
    if not bound:
        return False
    from coordinator_core.ops.dispatch_emit import run_truth_contract as rtc
    from coordinator_core.ops.dispatch_emit.ask_stage_receipt import RECEIPT_NAME
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.stage_receipts import read_receipt

    for name, halt in bound.items():
        d = root / RECORD_DIR_ROOT / name
        got = read_receipt(d, rtc.STAGE_PLAN_REVIEW)
        if got is not None and got.artifact in (None, "", plan_rel):
            return False
        if (d / RECEIPT_NAME).is_file() or (d / "manifest.json").is_file():
            return False
        if halt.get("halted") == "ledger-check":
            return False
        if (d / "kept.json").is_file():
            gate = kept_work.read(d)["plan_gate"]
            if gate is not None and gate.get("plan") == plan_rel and gate.get("reviews"):
                return False
    return True


def _blocking_named_rows(
    root: Path, plan_rel: str, sizing_rel: str, plan_text: str, rows: Sequence, open_ids: Sequence[str], state
) -> tuple[object, list[str]]:
    """`(record, named)`: the newest ledger-check halt record of this plan and sizing (read once; `_UNREAD`
    when none is read) and the open non-EM rows, in `open_ids` order, that a blocking item's `remaining`
    lines name by id and that serve that item."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_halt_record
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import row_ids_named, rows_serving
    from coordinator_core.roadmap.prep_gate import plan_frontmatter

    if state.ledger_run is None or not open_ids:
        return _UNREAD, []
    record = read_halt_record(root, state.ledger_run, at_sha=state.ledger_sha)
    if (
        record is None
        or record.sizing_rel != sizing_rel
        or (record.plan_rel is not None and flat_plan_edge(record.plan_rel) != flat_plan_edge(plan_rel))
    ):
        return record, []
    by_id = {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
    candidates = [i for i in open_ids if i in by_id and not row_is_em_performed(by_id[i])]
    raw = (plan_frontmatter(plan_text).get("register_claims") or {}).get("rows")
    claims = [str(c) for c in raw] if isinstance(raw, list) else []
    named: set[str] = set()
    for item, entry in record.remaining.items():
        if record.blocking is not None and item not in record.blocking:
            continue
        hit = row_ids_named([str(s) for s in entry.get("remaining") or []], candidates)
        serving = {r["id"] for r in rows_serving([by_id[i] for i in hit], claims, [item])}
        named |= serving
    return record, [i for i in candidates if i in named]


def _held_rows(named: Sequence[str], handed: Sequence[str], credited: Mapping, state) -> tuple[tuple[str, str], ...]:
    """`(row id, reason)` for each named row the gate did not hand the stage: `credited` or `landed:<sha>`."""
    out: list[tuple[str, str]] = []
    for i in named:
        if i in handed:
            continue
        if i in credited:
            out.append((i, "credited"))
        elif state is not None and i in state.rows and state.row_shas.get(i):
            out.append((i, f"landed:{state.row_shas[i]}"))
    return tuple(out)


def _unclaimed_rows_halt(
    root: Path, plan_rel: str, plan_text: str, sizing: Mapping, sizing_rel: str, pending: Sequence[str]
) -> LedgerHalt | None:
    """The synthesised `UNCLAIMED_ROWS_HALT_KIND` halt for a plan with rows still open whose
    `register_claims` omit register rows (not ruled out), else None. It routes the refire through the
    ledger re-plan leg, which adds rows serving them. Reads nothing: `plan_text` and `sizing` are in
    hand. The halt is never persisted."""
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for
    from coordinator_core.ops.dispatch_emit.requirements_ledger import ruled_out_ids
    from coordinator_core.roadmap.prep_gate import plan_frontmatter

    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    if not isinstance(rows, list):
        return None
    claims = plan_frontmatter(plan_text).get("register_claims")
    if not isinstance(claims, Mapping) or claims.get("sizing") != sizing_rel or not isinstance(claims.get("rows"), list):
        return None
    dict_rows = [r for r in rows if isinstance(r, dict)]
    out = ruled_out_ids(dict_rows)
    if not rr.unclaimed_ids(dict_rows, claims["rows"], exclude=out):
        return None
    rulable = [r for r in rulable_ids(rows) if r not in out]
    run = halted_ask_run_for(root, sizing_rel)
    return LedgerHalt(
        run or ALL_LANDED_NO_RUN, plan_rel, sizing_rel, tuple(rulable),
        halted=UNCLAIMED_ROWS_HALT_KIND, unlanded=tuple(pending),
    )


def own_records_run(root: Path, sizing_rel: str) -> str | None:
    """The newest `warp-<stem>-*` run of `sizing_rel` that holds a `halted` or `resumed` marker and whose
    own records (`own_records_resume.landing_resume_from_own_records`) show every row done and reviewed, else None.

    Marker-less newer dirs (a fresh run an earlier refire minted) and minted-only shells are passed over; a
    newer run with any other marker status ended the sizing's work, so the answer is None. One scandir plus
    the verdict's file reads; no git."""
    import os

    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.own_records_resume import landing_resume_from_own_records

    norm = halted_run._norm(sizing_rel)
    prefix = f"warp-{PurePosixPath(norm).stem}-"
    base = Path(root) / RECORD_DIR_ROOT
    try:
        names = sorted(
            (n for n in halted_run.bound_runs(Path(root), norm) if n.startswith(prefix) and halted_run._STAMP.fullmatch(n[len(prefix):])),
            reverse=True,
        )
    except OSError:
        return None
    for name in names:
        if halted_run._is_shell(base / name):
            continue
        marker = halted_run._read(base / name)
        if marker is None:
            continue
        bound = marker.get("sizing_rel")
        if marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
            return None
        if not isinstance(bound, str) or halted_run._norm(bound) != norm:
            return None
        return name if landing_resume_from_own_records(Path(root), name) is not None else None
    return None


def _kept_rows(root: Path, sizing_rel: str, open_ids: Sequence[str]) -> tuple[tuple[str, ...], str | None]:
    """The still-open ids the newest halted ask run of this sizing kept, and that run's id; with no halted
    ask run, the run whose own records show every row done and reviewed (`own_records_run`).

    A row is kept while `kept_work.still_kept` holds against the run's live notes. Reads the run
    record dir only; no git spawn.
    """
    from coordinator_core.ops.dispatch_emit import kept_work, run_notes
    from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for
    from coordinator_core.ops.dispatch_emit.requirements_ledger import NOTES_FILE, LedgerRefused, run_dir

    run_id = halted_ask_run_for(root, sizing_rel) or own_records_run(root, sizing_rel)
    if run_id is None:
        return (), None
    try:
        record = run_dir(root, run_id)
    except LedgerRefused:
        return (), None
    chunks = kept_work.read(record)["chunks"]
    candidates = [i for i in open_ids if i in chunks]
    if not candidates:
        return (), None
    notes = [e["note"] for e in run_notes.live(run_notes.entries(record / NOTES_FILE, run_id))]
    kept = tuple(i for i in candidates if kept_work.still_kept(root, chunks[i], notes, i, record_dir=record))
    return (kept, run_id) if kept else ((), None)


def _halt_carries_executed_rows(run_dir: Path, halted: Mapping) -> bool:
    """True for a `ledger-check` marker, or a still-`halted` non-`refusal` marker whose run staged
    rows (its `manifest.json` lists some): such a run executed rows its refire must resume, where a
    refusal or plan-gate halt staged none."""
    if halted.get("halted") == "ledger-check":
        return True
    if halted.get("halted") == "refusal" or halted.get("status") != "halted":
        return False
    try:
        rows = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8")).get("rows")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(rows, list) and bool(rows)


def _xs_halt_spine(root: Path, sizing_rel: str) -> str | None:
    """The record spine named by the newest halt marker of a run bound to `sizing_rel` that is a
    `ledger-check` halt or carries executed rows (`_halt_carries_executed_rows`), else None. Reads
    `halted.json` (and `manifest.json` for non-ledger-check markers) only from `ask-`/`warp-` run
    dirs stamped on or after the sizing's date; no git spawn. The spine must sit directly in a `RECORD_DIR_ROOT/<run>` dir."""
    import os

    from coordinator_core.ops.dispatch_emit.halted_run import _DATE_PREFIX, _STAMP

    sizing = PurePosixPath(str(sizing_rel).replace("\\", "/")).as_posix()
    stem = PurePosixPath(sizing).stem
    dated = _DATE_PREFIX.match(stem)
    if dated is None:
        return None
    floor = "".join(dated.groups())
    prefix = f"warp-{stem}-"
    base = root / RECORD_DIR_ROOT
    candidates: list[tuple[str, str]] = []
    try:
        with os.scandir(base) as it:
            for entry in it:
                name = entry.name
                if name.startswith("ask-"):
                    stamp = name[4:]
                    if not (_STAMP.fullmatch(stamp) and stamp[:8] >= floor):
                        continue
                elif name.startswith(prefix):
                    stamp = name[len(prefix):]
                    if not _STAMP.fullmatch(stamp):
                        continue
                else:
                    continue
                candidates.append((stamp, name))
    except OSError:
        return None
    for _, name in sorted(candidates, reverse=True):
        try:
            halted = json.loads((base / name / "halted.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(halted, dict) or not _halt_carries_executed_rows(base / name, halted):
            continue
        rel = halted.get("sizing_rel")
        if not isinstance(rel, str) or PurePosixPath(rel.replace("\\", "/")).as_posix() != sizing:
            continue
        plan = halted.get("plan")
        if not isinstance(plan, str):
            return None
        parts = PurePosixPath(plan.replace("\\", "/")).parts
        if (
            len(parts) == len(PurePosixPath(RECORD_DIR_ROOT).parts) + 2
            and "/".join(parts[:-2]) == RECORD_DIR_ROOT
            and parts[-2] == name
            and parts[-1].endswith(SPINE_SUFFIX)
        ):
            return "/".join(parts)
        return None
    return None


_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _coded_rows(rows: Sequence) -> list:
    return [r for r in rows if isinstance(r, dict) and r.get("disposition") == "coded"]


def _sha_coded(rows: Sequence) -> bool:
    """True when a `coded` row's `disposition_ref` is a full sha: it may be a gate stamp."""
    return any(_FULL_SHA.fullmatch(str(r.get("disposition_ref") or "")) for r in _coded_rows(rows))


def _terminal_coded(rows: Sequence, state=None) -> bool:
    """True when a row is `coded` other than by the gate's resume stamp: a `coded` row whose
    `disposition_ref` is in `state.landing_shas` for it (either half of a split checkpoint, or a
    ledger-check commit) was stamped by the gate, so the terminal commit has not run. With no
    `state`, any `coded` row counts.
    Trap: the terminal commit also stamps checkpoint-landed rows with their checkpoint sha, so a run
    whose every row landed by checkpoint reads here as not yet terminal-committed."""
    shas = state.landing_shas if state is not None else {}
    return any(
        not (r.get("disposition_ref") and r.get("disposition_ref") in shas.get(r.get("id"), ()))
        for r in _coded_rows(rows)
    )


def _drop_em_discharged(plan: Path, plan_text: str, rows: Sequence, open_ids: list) -> list:
    """`open_ids` less every row `read_spine` counts satisfied by an em-discharge entry. The evidence
    sidecar is read once, and only when an open row is eligible for discharge."""
    from coordinator_core.ops.dispatch_emit.spine_read import drop_em_discharged

    return drop_em_discharged(plan, plan_text, rows, open_ids)


def _all_landed_halt(
    root: Path, plan_rel: str, sizing: Mapping, sizing_rel: str, state=None, pointer: object = _UNREAD
) -> LedgerHalt | None:
    """The synthesised `ALL_LANDED_HALT_KIND` halt for a plan with no open row, else None (nothing
    left to judge). It resumes when the sizing's register holds a rulable row, or the newest recorded
    outcome of this plan's halted run judged an item not_met. `state` is the `resume_landed_state`
    answer already spent; absent, it is read here once and only when a rulable row exists. The halt is
    never persisted."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_halt_record, read_run_outcome

    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    rulable = rulable_ids(rows) if isinstance(rows, list) else ()
    if pointer is _UNREAD:
        pointer = _own_pointer(root, plan_rel, sizing_rel)
    run = pointer.run_id if pointer is not None else (state.ledger_run if state is not None else None)
    if not rulable and not _outcome_not_met(read_run_outcome(root, run) if run else None):
        return None
    if state is None and run is None:
        from coordinator_core.ops.dispatch_emit.emit import resume_landed_state

        state = resume_landed_state(root, plan_rel)
        run = state.ledger_run
    at_sha = state.ledger_sha if state is not None and run == state.ledger_run else None
    record = read_halt_record(root, run, at_sha=at_sha) if run else None
    remaining = {k: v for k, v in record.remaining.items() if k in rulable} if record is not None else {}
    return LedgerHalt(
        run or ALL_LANDED_NO_RUN, plan_rel, sizing_rel, tuple(rulable), remaining=remaining, halted=ALL_LANDED_HALT_KIND
    )


def _outcome_not_met(outcome: Mapping | None) -> bool:
    """True when the recorded run outcome's `ledger_verdict` holds an item judged `not_met`. Termination relies on the next run rewriting its outcome; no test pins that."""
    verdict = outcome.get("ledger_verdict") if outcome else None
    items = verdict.get("items") if isinstance(verdict, Mapping) else None
    return isinstance(items, list) and any(isinstance(i, Mapping) and i.get("status") == "not_met" for i in items)


def _own_pointer(root: Path, plan_rel: str, sizing_rel: str) -> LedgerHalt | None:
    """The halt pointer naming this plan and sizing, from the repo root else the git common dir."""
    pointer = read_ledger_halt(ledger_halt_path(root, plan_rel))
    if pointer is None:
        # The halt writer is handed the git common dir as its root, so a pointer may sit under it.
        from coordinator_core.git.git_dir import resolve_git_common_dir

        pointer = read_ledger_halt(ledger_halt_path(resolve_git_common_dir(root), plan_rel))
    if pointer is None or pointer.sizing_rel != sizing_rel:
        return None
    if pointer.plan_rel != plan_rel:
        # The pointer path keys on the plan stem, so a plan that moved between the flat and month
        # layout still finds it; the returned pointer names the form the caller asked for.
        if flat_plan_edge(pointer.plan_rel) != flat_plan_edge(plan_rel):
            return None
        return replace(pointer, plan_rel=plan_rel)
    return pointer


def _ledger_halt_for(
    root: Path, plan_rel: str, sizing_rel: str, rows: Sequence, open_ids: Sequence[str], state=None,
    record: object = _UNREAD, pointer: object = _UNREAD,
) -> LedgerHalt | None:
    """The ledger halt a refire resumes at, else None. None when a row is `coded` (the terminal
    commit landed). A commit-halt pointer resumes only with no open id, so an open row takes the
    ordinary row resume. Otherwise the halt is the newest `ledger-check` halt commit naming the plan
    (`state.ledger_run`) whose committed record names this sizing (and this plan when it records
    one) and staged every id in `open_ids` bar ruled ids and inbound-memo-close rows; its blocking ids come from the pointer when the pointer
    names that run, else the record. With no open id the pointer alone also suffices. `state` is the
    `resume_landed_state` answer already spent; absent, it is read here once, so no path spends a
    second `git log`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_halt_record

    if state is None and _sha_coded(rows):
        from coordinator_core.ops.dispatch_emit.emit import resume_landed_state

        state = resume_landed_state(root, plan_rel)
    if _terminal_coded(rows, state):
        return None
    if pointer is _UNREAD:
        pointer = _own_pointer(root, plan_rel, sizing_rel)
    if pointer is not None and pointer.halted == COMMIT_HALT_KIND and open_ids:
        return None
    if state is None:
        from coordinator_core.ops.dispatch_emit.emit import resume_landed_state

        state = resume_landed_state(root, plan_rel)
    if pointer is not None and not open_ids:
        run_id = pointer.run_id
        if state.ledger_run is not None and state.ledger_run != run_id:
            newest = read_halt_record(root, state.ledger_run, at_sha=state.ledger_sha) if record is _UNREAD else record
            if (
                newest is not None
                and newest.sizing_rel == sizing_rel
                and (newest.plan_rel is None or flat_plan_edge(newest.plan_rel) == flat_plan_edge(plan_rel))
            ):
                run_id = state.ledger_run
        halt_sha = state.run_halts.get(run_id, (frozenset(), None))[1]
        return _carry(root, plan_rel, replace(pointer, run_id=run_id, halt_sha=halt_sha), state)
    if state.ledger_run is None:
        # A halt commit without a `Halt-Plan:` trailer is invisible to `resume_landed_state`; the
        # pointer's run then resumes when that run's halt commit landed every open row.
        if pointer is not None:
            landed, sha = state.run_halts.get(pointer.run_id, (frozenset(), None))
            if set(open_ids) - set(pointer.ruled) - _memo_close_ids(rows, open_ids) <= landed:
                return _carry(root, plan_rel, _with_ruled_blocking(pointer, halt_sha=sha), state)
        return None
    if record is _UNREAD:
        record = read_halt_record(root, state.ledger_run, at_sha=state.ledger_sha)
    same_run = pointer is not None and pointer.run_id == state.ledger_run
    ruled = set(pointer.ruled) if same_run else set()
    if (
        record is None
        or record.sizing_rel != sizing_rel
        or (record.plan_rel is not None and flat_plan_edge(record.plan_rel) != flat_plan_edge(plan_rel))
        or not set(open_ids) - ruled - _memo_close_ids(rows, open_ids) <= record.staged
    ):
        return None
    if same_run:
        blocking = _with_ruled_blocking(pointer).blocking
    else:
        blocking = record.blocking or ()
    halt = LedgerHalt(
        state.ledger_run, plan_rel, sizing_rel, tuple(blocking),
        halt_sha=state.ledger_sha, remaining=record.remaining, unlanded=tuple(open_ids),
    )
    if state.ledger_sha:
        halt = replace(halt, landed_since_halt=state.landed_since_ledger)
    return _carry(root, plan_rel, halt, state)


def _memo_close_ids(rows: Sequence, open_ids: Sequence[str]) -> set:
    """Open ids whose row is an inbound-memo-close row (`memo_rows.inbound_close_path`). The
    close-out memo-lifecycle leg owns them and a halted manifest never stages them, so the
    staged-subset test exempts them. Pure: no I/O."""
    from coordinator_core.ops.dispatch_emit.memo_rows import inbound_close_path

    want = set(open_ids)
    return {r["id"] for r in rows if isinstance(r, dict) and r.get("id") in want and inbound_close_path(r) is not None}


def _with_ruled_blocking(pointer: LedgerHalt, **changes) -> LedgerHalt:
    """`pointer` with its ruled ids appended to `blocking`, so the verify leg judges them."""
    extra = tuple(r for r in pointer.ruled if r not in pointer.blocking)
    return replace(pointer, blocking=(*pointer.blocking, *extra), **changes)


def since_halt_shas_of(state, halt: LedgerHalt) -> tuple[str, ...]:
    """Plan checkpoint shas newer than the halt's measuring base (`since_sha`, else `halt_sha`).
    The base is a halt commit, so it is positioned in `state.walk_ordinals`, never in
    `checkpoint_shas`. A base outside the walk gives `()`: empty means no credit."""
    base = halt.since_sha or halt.halt_sha
    ordinals = getattr(state, "walk_ordinals", None) or {}
    pos = ordinals.get(base) if base else None
    if pos is None:
        return ()
    return tuple(s for s in getattr(state, "checkpoint_shas", ()) if ordinals.get(s, pos) < pos)


def _carry(root: Path, plan_rel: str, halt: LedgerHalt, state) -> LedgerHalt:
    """`_carry_chain` with `since_halt_shas` derived once `since_sha` is final on every return."""
    out = _carry_chain(root, plan_rel, halt, state)
    return replace(out, since_halt_shas=since_halt_shas_of(state, out))


def _carry_chain(
    root: Path, plan_rel: str, halt: LedgerHalt, state
) -> LedgerHalt:
    """`halt` with ids an earlier halt of this plan and sizing judged met dropped from `blocking`
    (named in `carried_met`) and `remaining` merged across the halts walked. Reads one record per
    halt back to the first that landed a chunk; no git spawn. A commit-halt pointer, a halt that
    itself landed a chunk, or an unreadable earlier record leaves `halt` as it is. This function only
    loads records; `carry_forward` owns the stop-at-landing rule, so the early breaks here are a read bound.
    Every return sets `since_sha` to the first halt of the oldest run walked (`halt_sha` stays the
    newest), so the since-halt gate measures from the chain's start, not the halt a fire just wrote."""
    from coordinator_core.ops.dispatch_emit.ask_contract import carry_forward, read_halt_record
    from coordinator_core.ops.dispatch_emit.halt_baseline import first_halt_sha, walk_chain

    halt = replace(halt, since_sha=first_halt_sha(state, halt.run_id))
    if halt.halted != LEDGER_HALT_KIND:
        return halt
    newest = read_halt_record(root, halt.run_id, at_sha=halt.halt_sha)
    if newest is None:
        return halt
    head_lands = bool(state.run_halts.get(halt.run_id, (frozenset(), None))[0])
    earlier, oldest = walk_chain(root, plan_rel, halt.run_id, state, halt.sizing_rel)
    blocking, remaining, carried = carry_forward((replace(newest, blocking=halt.blocking), head_lands), earlier)
    return replace(
        halt, blocking=blocking, remaining={**halt.remaining, **remaining}, carried_met=carried,
        since_sha=first_halt_sha(state, oldest),
    )


def _acceptance_skipped(sizing: Mapping) -> bool:
    """The engine size rule, on the recorded route (never `effective_route`) and size."""
    est = sizing.get("estimate")
    return sizing_acceptance_skipped(sizing.get("route"), est.get("tshirt") if isinstance(est, Mapping) else None)


#: `em_analysis` key a multi-ask child's sizing carries its asks entry's `writes` under (newline-joined).
SLICE_WRITES_KEY = "ask_writes"


def slice_writes(sizing: Mapping) -> list[str]:
    """The asks-entry `writes` the fan-out stamped on a child sizing; [] when none."""
    analysis = sizing.get("em_analysis")
    raw = analysis.get(SLICE_WRITES_KEY) if isinstance(analysis, Mapping) else None
    return [w.strip() for w in raw.splitlines() if w.strip()] if isinstance(raw, str) else []


def _open_plan_row_ids(plan: Path) -> tuple[str, ...]:
    """Ids of the plan's dispatchable rows; () when the spine is unreadable.

    An empty `ResumePlan.incomplete` reads downstream as "every row landed", so a plan the
    gate adopts unreviewed (a stage-refused predecessor's) names its open rows instead.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        load_rows_memo,
        with_canonical_disposition,
    )

    try:
        result = load_rows_memo(plan.read_text(encoding="utf-8"))
    except OSError:
        return ()
    if result.status is not LocateStatus.LOCATED:
        return ()
    return tuple(
        r["id"]
        for r in map(with_canonical_disposition, result.rows)
        if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
    )


def xs_writes_refusal(arm: str, sizing: Mapping, writes: object) -> Optional[str]:
    """The XS empty-footprint refusal, shared by the submit gate (early: an EM submitting
    an XS sizing with no `writes` is refused BEFORE a fire burns) and
    `collect_fire_refusals` (the fire's own backstop). A non-list `writes` (e.g. a single
    named path as a string) is a footprint claim the submit gates own; this check never
    judges its shape."""
    if arm == ARM_XS and not (writes if isinstance(writes, (list, tuple)) else ()) and not slice_writes(sizing):
        return (
            "XS needs `writes` (the ask's file footprint): a sizing carries no footprint; "
            "name it as args.writes beside args.sizing"
        )
    return None


def xs_stop_after_refusal(sizing: Mapping, stop_after: object) -> Optional[str]:
    """The refusal text when `stop_after` is the plan stop and `sizing` is recorded XS; None otherwise.

    An intake or draft sizing (its estimate is a placeholder the in-run size stage judges) and an unknown size are None."""
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_CLEAR, STOP_AFTER_PLAN
    from coordinator_core.ops.sizing_intake_contract import needs_size_stage

    if stop_after != STOP_AFTER_PLAN or needs_size_stage(sizing):
        return None
    try:
        arm = resolve_arm(sizing)
    except SizingFireRefused:
        return None
    if arm != ARM_XS:
        return None
    return (
        "stop_after=plan on a sizing recorded XS: an XS run writes no plan, so there is no plan to stop after; "
        f"resubmit without stop_after, or with stop_after {STOP_AFTER_CLEAR!r} to clear it on a halted run"
    )


def collect_fire_refusals(
    sizing: Mapping,
    *,
    sizing_rel: str,
    arm: str,
    writes: Sequence[str],
    repo_root: Path | None = None,
    resume_sink: list | None = None,
) -> list[str]:
    """Every failing fire input, one message each, never stopping at the first; [] when fireable.

    `repo_root` enables the arm-s check that the stage-1 plan path is still free.
    `resume_sink`, when given, receives the arm-s `resumable_plan` answer (a `ResumePlan`, or
    None; nothing when it refused) so the caller does not repeat that read's `git log`.
    """
    out: list[str] = []
    ec = sizing.get("exit_criterion")
    ec = ec if isinstance(ec, Mapping) else {}
    if not ec.get("statement"):
        out.append(f"{STATEMENT_ABSENT_PREFIX} — nothing to hand off as the exit criterion")
    if lacks_human_acceptance(ec.get("accepted")) and not _acceptance_skipped(sizing):
        out.append(
            "`exit_criterion.accepted` is null — accept it first: "
            f"sizing-accept-exit-criterion --sizing {sizing_rel} --pm-quote \"<PM's words>\" "
            "(or --apm-ruling \"<ruling>\" --ruling-ref <path> in pm/ceo mode)"
        )
    if not sizing.get("interaction_mode"):
        out.append("`interaction_mode` is absent")
    intent = sizing.get("intent")
    if isinstance(intent, str) and intent.startswith(_SCAFFOLD_PLACEHOLDER):
        out.append("`intent` is still the scaffold placeholder — write the PM's ask, verbatim")
    premise = sizing.get("premise")
    premise = premise if isinstance(premise, Mapping) else {}
    evidence = premise.get("evidence")
    if isinstance(evidence, str) and evidence.startswith(_SCAFFOLD_PLACEHOLDER):
        out.append("`premise.evidence` is still the scaffold placeholder — cite what you actually looked at")
    if premise.get("provenance") == "unrecorded":
        out.append("`premise.provenance` is 'unrecorded' — record how the premise was verified")
    status = sizing.get("status")
    if status not in _FIREABLE_STATUS:
        out.append(f"`status` is {status!r}, not one of {list(_FIREABLE_STATUS)}")
    expected = ARM_ROUTE[arm]
    route = effective_route(sizing)
    if route != expected:
        out.append(f"`route` is {route!r}, but arm {arm!r} fires only route {expected!r}")
    xs_refusal = xs_writes_refusal(arm, sizing, writes)
    if xs_refusal is not None:
        out.append(xs_refusal)
    if arm == ARM_S and repo_root is not None:
        plan_rel = s_plan_located(repo_root, sizing_rel)
        try:
            resumable = resumable_plan(sizing, sizing_rel, Path(repo_root), arm)
            if resumable is None and (Path(repo_root) / plan_rel).exists():
                resumable = ResumePlan(plan_rel, _open_plan_row_ids(Path(repo_root) / plan_rel))
            if resume_sink is not None:
                resume_sink.append(resumable)
        except SizingFireRefused as exc:
            out.extend(exc.fields)
    return out
