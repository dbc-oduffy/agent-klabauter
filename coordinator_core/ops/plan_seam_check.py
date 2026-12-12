"""
coordinator_core.ops.plan_seam_check — JSON-RPC "plan.seam_check" and "plan.seam_record".

Purpose: the set-level seam check over plans someone means to run together. It
reports six finding classes (capability-without-ui-consumer, capabilities-undeclared,
unpromised-export, writes-collision, drifted-contract, and ``unreachable`` at wave-boundary) and a verdict; with ``universe`` on
it adds a seventh, ``missing-seam``, that never blocks and never moves the verdict. The read/write
pair mirrors ``plan.prep_gate`` / ``plan.stamp_prepped``: ``plan.seam_check`` evaluates
and writes nothing; ``plan.seam_record`` evaluates inside the write so the reply and the
files describe one tree, writes one ``docs/plans/<plan-stem>.seam.yaml`` per plan at prep
(``<plan-stem>.fire.seam.yaml`` at fire, ``<plan-stem>.wave-<N>.seam.yaml`` at wave-boundary,
so the prep record is never overwritten), atomically, and never commits.

Wire params (both ops):
    plans (list[str], required) — repo-relative plan paths, at least one.
    phase ("prep" | "fire" | "wave-boundary", required)
    named_set (bool, required) — True when someone chose the set; False only for
        mise-prep-run's own default set. Decides which collision and
        capabilities-undeclared findings block.
    landed_range ("<base-sha>..<head-sha>"), landed_rows ([{plan, row}]), wave (int)
        — required at wave-boundary, refused otherwise.
    certified_plans ([plan path], optional, any phase) — the full certified set the run was
        cut from; a ui_consumer plan listed here counts as in the set when the checked
        ``plans`` are only one tranche of it.
    universe (bool, optional, default false) — true also checks the set against every
        open plan under docs/plans/ outside it (status not in PLAN_TERMINAL_STATUS) and
        adds ``missing-seam`` findings: (1) a set plan and an out-of-set plan write one
        path with no depends_on_plan edge either way (two append-only writers do not
        overlap); (2) a set plan ``consumes:`` a path whose only writers are out-of-set
        rows not ``coded`` and not reached by a depends_on_plan edge; (3) a set plan
        ``consumes:`` a path untracked at HEAD that no open plan, in or out of the set,
        writes. At most MISSING_SEAM_CAP are returned, then one summary finding naming
        the overflow. Off, the reply is identical to a call without the param.

Reply fields:
    {"verdict": "CLEAN"|"REFUSED"|"DRIFT", "set": [plan], "per_plan": {plan: verdict},
     "findings": [{"plan", "class", "blocking", "counterpart_plan", "capability",
                   "missing_consumer", "path", "row", "detail"}],
     "phase", "wave", "checked_at_sha"}
    plan.seam_record adds "sidecars": [repo-relative paths written]. ``missing-seam``
    findings persist in the sidecar (seam-check schema 1.1.0).

Negative-spec:
  - plan.seam_check opens no file for write.
  - Neither op commits or accepts a caller-supplied root.
  - Two plans that only append to a path (`appends:` on every row writing it)
    do not collide on it; an append against an in-place write still does.
    A path the repo lists under `append_only_paths` in `coordinator.local.md`
    is an append for every writer, so no two plans collide on it.
  - The universe pass adds no git call: it reads plan files and shares the
    outside-plan cache; its one HEAD question rides the existing batched cat-file.
  - Git is asked twice at most per call: one ``cat-file --batch-check`` for HEAD's
    sha and every path-tracked question, and at wave-boundary one ``git diff -U0`` whose
    headers name the changed paths and whose text review.reachability reads in-process.
  - ``unreachable`` (wave-boundary only) is non-blocking when a live, un-landed row of any plan
    in the run's set declares the path in ``consumes`` or ``reads_at_head``; a declarer in a plan
    outside the set does not exempt it. The sidecar is cut from the same reply.
"""

from __future__ import annotations

from coordinator_core.timestamps import with_age as _with_age

import os
import posixpath
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional

import yaml

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.canvas_contradiction import contradictions
from coordinator_core.frontmatter.body_blocks import LocateStatus
from coordinator_core.git.run import run_git
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.lifecycle_constants import PLAN_TERMINAL_STATUS
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.dispatch_emit.cross_plan_write_overlap import _write_paths_from_rows
from coordinator_core.ops.dispatch_emit.run_artifacts import is_plan_dir as _is_plan_dir
from coordinator_core.ops.dispatch_emit.spine_read import (
    UNDECLARED,
    SpineReadError,
    load_frontmatter_doc,
    load_rows_memo,
    read_spine,
    split_frontmatter_memo,
    with_canonical_disposition,
)
from coordinator_core.ops.dispatch_emit.wave_map import _normalize_path
from coordinator_core.resolve_validation_cmd import cs_read_local_md_key
from coordinator_core.session.declared_writes import declare_write


_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

GENERATES: list = []
MUTATES = ["docs/plans/*.seam.yaml", "docs/plans/*.fire.seam.yaml", "docs/plans/*.wave-*.seam.yaml"]

_RECORD_SUFFIX = {"prep": ".seam.yaml", "fire": ".fire.seam.yaml"}

SCHEMA_VERSION = "1.2.0"
_PHASES = ("prep", "fire", "wave-boundary")
_RANGE_RE = re.compile(r"^([0-9A-Fa-f]{7,64})\.\.([0-9A-Fa-f]{7,64})$")

CAP = "capability-without-ui-consumer"
CLICK_CONTRA = "click-path-contradicts-governing-source"
UNDECLARED_CAPS = "capabilities-undeclared"
EXPORT = "unpromised-export"
COLLISION = "writes-collision"
DRIFT_CLASS = "drifted-contract"
MISSING_SEAM = "missing-seam"
UNREACHABLE = "unreachable"
MISSING_SEAM_CAP = 50


def _finding(plan, cls, blocking, detail, *, counterpart=None, capability=None,
             missing=None, path=None, row=None) -> dict:
    return {
        "plan": plan, "class": cls, "blocking": bool(blocking), "counterpart_plan": counterpart,
        "capability": capability, "missing_consumer": missing, "path": path, "row": row,
        "detail": detail,
    }


def _ancestors_or_self(norm: str):
    yield norm
    cur = norm
    while True:
        parent = posixpath.dirname(cur)
        if not parent or parent == cur:
            break
        yield parent
        cur = parent
    if norm != ".":
        yield "."


class _Plan:
    """One plan of the set (or a plan it names): text, frontmatter, raw rows, live rows."""

    def __init__(self, rel: str, root: Path, path: Optional[Path] = None, edge_cache: Optional[dict] = None):
        self.rel = rel
        self._edge_cache = edge_cache
        self.path = path if path is not None else root / rel
        self.text = self.path.read_text(encoding="utf-8")
        split = split_frontmatter_memo(self.text)
        doc = None
        if split is not None:
            try:
                doc = load_frontmatter_doc(split.fm_text)
            except yaml.YAMLError:
                doc = None
        self.fm: dict = doc if isinstance(doc, dict) else {}
        loaded = load_rows_memo(self.text)
        self.raw_rows: List[dict] = list(loaded.rows) if loaded.status is LocateStatus.LOCATED else []
        self.raw_by_id: Dict[str, dict] = {
            r["id"]: with_canonical_disposition(r) for r in self.raw_rows if r.get("id")
        }
        self._live = None
        self._promised: Optional[tuple] = None
        self._edges: Optional[set] = None
        self.unreadable: Optional[str] = None

    @property
    def live_rows(self) -> list:
        return self.load_rows()

    def load_rows(self) -> list:
        """`read_spine`'s rows; empty, with `unreadable` set, when it rejects the spine."""
        if self._live is None:
            try:
                self._live = read_spine(self.path, schema_preflight=False, plan_edge_cache=self._edge_cache)
            except SpineReadError as exc:
                self._live = []
                self.unreadable = str(exc)
        return self._live

    def append_only_paths(self) -> set:
        """Normalized paths every live row writing them also lists under `appends:`.

        `appends:` annotates `writes:` -- the path stays in `writes` so the
        commit pathspec is unchanged. One in-place writer of a path in this
        plan makes it an ordinary write here."""
        appended: set = set()
        in_place: set = set()
        for row in self.live_rows:
            if row.writes is UNDECLARED:
                continue
            written = _write_paths_from_rows([row])
            raw = (self.raw_by_id.get(row.id) or {}).get("appends")
            declared = _write_paths_from_rows([SimpleNamespace(writes=raw, writes_under=())]) if isinstance(raw, list) and raw else set()
            appended |= written & declared
            in_place |= written - declared
        return appended - in_place

    def edge_plans(self) -> set:
        """Normalized plans this plan orders after, from frontmatter and row `depends_on_plan`."""
        if self._edges is None:
            edges = list(self.fm.get("depends_on_plan") or [])
            for row in self.raw_rows:
                edges.extend(row.get("depends_on_plan") or [])
            targets = {
                posixpath.normpath(str(e["plan"]).replace("\\", "/"))
                for e in edges
                if isinstance(e, dict) and isinstance(e.get("plan"), str) and e["plan"].strip()
            }
            self._edges = {t for t in targets if ".." not in t.split("/") and not t.startswith("/")}
        return self._edges

    def promised_paths(self) -> tuple:
        """(exact normalized paths, normalized prefixes) of every row not closed as wont_do/voided."""
        if self._promised is None:
            paths: set = set()
            prefixes: set = set()
            for r in self.raw_rows:
                if r.get("disposition") not in ("wont_do", "voided"):
                    p, q = _raw_promises(r)
                    paths |= p
                    prefixes |= q
            self._promised = (paths, prefixes)
        return self._promised


def _declared(raw: dict):
    writes = raw.get("writes")
    return writes if isinstance(writes, list) and writes else UNDECLARED


def _raw_promises(raw: dict) -> tuple:
    """(exact paths, prefixes) one raw row declares."""
    return _paths_and_prefixes([SimpleNamespace(writes=_declared(raw), writes_under=raw.get("writes_under") or ())])


def _paths_and_prefixes(rows) -> tuple:
    paths = _write_paths_from_rows(rows)
    prefixes = {
        _normalize_path(p)
        for r in rows
        for p in (getattr(r, "writes_under", ()) or ())
        if isinstance(p, str) and p
    }
    return paths, prefixes


def _covers(paths: set, prefixes: set, norm: str) -> bool:
    """True when ``norm`` is written exactly, sits under a written prefix, or is a directory a write sits under."""
    if norm in paths or any(a in prefixes for a in _ancestors_or_self(norm)):
        return True
    stem = norm + "/"
    return any(p.startswith(stem) for p in paths) or any(p.startswith(stem) for p in prefixes)


class _Tree:
    """HEAD's sha and 'is this path in the tree at <rev>', answered by ONE batched cat-file."""

    def __init__(self, root: Path, head_rev: str):
        self.root = root
        self.head_rev = head_rev
        self.wanted: set = set()
        self.present: Optional[set] = None
        self.sha: Optional[str] = None

    def want(self, path: str) -> None:
        self.wanted.add(path)

    def resolve(self) -> None:
        specs = sorted(self.wanted)
        lines = ["HEAD"] + [f"HEAD:{p}" for p in specs]
        if self.head_rev != "HEAD":
            lines += [f"{self.head_rev}:{p}" for p in specs]
        result = run_git(
            ["-C", str(self.root), "cat-file", "--batch-check"],
            input=("\n".join(lines) + "\n").encode("utf-8"),
        )
        _raise_on_timeout(result, "cat-file --batch-check")
        out = result.stdout.split("\n")
        self.present = set()
        self.sha = None
        if not result.ok or len(out) < len(lines):
            return
        first = out[0].split()
        if len(first) >= 2 and first[1] == "commit":
            self.sha = first[0]
        for line, spec in zip(out[1:], lines[1:]):
            if not line.endswith(" missing") and not line.endswith(" ambiguous"):
                self.present.add(spec)

    def at(self, rev: str, path: str) -> bool:
        return f"{rev}:{path}" in (self.present or ())


def _raise_on_timeout(result, what: str) -> None:
    """A git read that timed out is an engine failure, named as one: a caller
    reads any op error as fail-closed, and "cannot resolve HEAD" would send
    the reader looking at the repo instead of at the engine."""
    if getattr(result, "timed_out", False):
        raise ValueError(f"engine failure: git {what} timed out")


def _contained_rel(raw: str, root: Path, base: Optional[Path] = None) -> Optional[str]:
    """``raw`` as a normalized repo-relative posix path, or None when it escapes ``root``.
    ``base`` is ``root`` resolved, passed by a caller checking many paths."""
    path = Path(raw.strip())
    if not path.is_absolute():
        path = root / path
    resolved = contained_path(path, [root])
    if resolved is None:
        return None
    return resolved.relative_to(base or contained_path(root, [root]) or root).as_posix()


def _parse_params(params: dict, root: Path, *, record: bool = False) -> dict:
    plans_raw = params.get("plans")
    if not isinstance(plans_raw, list) or not plans_raw or not all(
        isinstance(p, str) and p.strip() for p in plans_raw
    ):
        raise ValueError("plans must be a non-empty list of repo-relative plan paths")
    plans: List[str] = []
    passed: Dict[str, str] = {}
    base = contained_path(root, [root]) or root
    for raw in plans_raw:
        rel = _contained_rel(raw, root, base)
        if rel is None:
            raise ValueError(f"plan escapes the resolved worktree: {raw!r}")
        if not (root / rel).is_file() or not rel.endswith(".md"):
            raise ValueError(f"no such plan: {raw!r}")
        if record and not _is_plan_dir(posixpath.dirname(rel)):
            raise ValueError(f"plan.seam_record writes beside docs/plans/[YYYY-MM/] plans only: {raw!r}")
        if rel not in passed:
            plans.append(rel)
            passed[rel] = raw.strip()
    universe = params.get("universe", False)
    if universe is None:
        universe = False
    if not isinstance(universe, bool):
        raise ValueError("universe must be a bool")
    phase = params.get("phase")
    if phase not in _PHASES:
        raise ValueError(f"phase must be one of {', '.join(_PHASES)}")
    named_set = params.get("named_set")
    if not isinstance(named_set, bool):
        raise ValueError("named_set must be a bool")
    certified_raw = params.get("certified_plans")
    if certified_raw is None:
        certified_raw = []
    if not isinstance(certified_raw, list) or not all(isinstance(p, str) and p.strip() for p in certified_raw):
        raise ValueError("certified_plans must be a list of repo-relative plan paths")
    certified = set()
    for raw in certified_raw:
        rel = _contained_rel(raw, root)
        if rel is None:
            raise ValueError(f"certified plan escapes the resolved worktree: {raw!r}")
        certified.add(rel)
    wave_keys = ("landed_range", "landed_rows", "wave")
    present = [k for k in wave_keys if params.get(k) is not None]
    out = {"plans": plans, "passed": passed, "phase": phase, "named_set": named_set,
           "universe": universe, "landed_range": None, "landed_rows": [], "wave": None,
           "certified": certified}
    if phase != "wave-boundary":
        if present:
            raise ValueError(f"{', '.join(present)} are accepted only at phase wave-boundary")
        return out
    missing = [k for k in wave_keys if params.get(k) is None]
    if missing:
        raise ValueError(f"{', '.join(missing)} required at phase wave-boundary")
    if not isinstance(params["landed_range"], str) or not _RANGE_RE.match(params["landed_range"]):
        raise ValueError("landed_range must be '<base-sha>..<head-sha>'")
    wave = params["wave"]
    if isinstance(wave, bool) or not isinstance(wave, int):
        raise ValueError("wave must be an integer")
    rows = params["landed_rows"]
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and isinstance(r.get("plan"), str) and isinstance(r.get("row"), str)
        for r in rows
    ):
        raise ValueError("landed_rows must be a list of {plan, row}")
    landed = []
    for r in rows:
        rel = _contained_rel(r["plan"], root)
        if rel is None:
            raise ValueError(f"landed row plan escapes the resolved worktree: {r['plan']!r}")
        landed.append((rel, r["row"]))
    out.update(landed_range=params["landed_range"], landed_rows=landed, wave=wave)
    return out


def _governing_sources(plan: _Plan, ctx: dict) -> list:
    """PM words of the plan's `sizing_object` plus the SETTLED decisions of the canvases governing its
    spine's writes; [] when neither is readable. Pure reads, never raises."""
    from coordinator_core.canvas_contradiction import governing_sources

    root: Path = ctx["root"]
    sizing = None
    so = plan.fm.get("sizing_object")
    if isinstance(so, str) and so.strip():
        sp = contained_path(root / so, [root])
        if sp is not None and sp.is_file():
            try:
                doc = yaml.safe_load(sp.read_text(encoding="utf-8", errors="replace"))
            except yaml.YAMLError:
                doc = None
            sizing = doc if isinstance(doc, dict) else None
    paths: list = []
    for row in plan.raw_rows:
        w = row.get("writes") or []
        paths += [str(x).replace("\\", "/").removeprefix("./") for x in (w if isinstance(w, list) else [w])]
    return governing_sources(root, sizing, paths)


def _capability_findings(plan: _Plan, pset: Dict[str, _Plan], ctx: dict, tree: _Tree, deferred: list) -> list:
    findings: list = []
    if "capabilities" not in plan.fm:
        blocking = ctx["phase"] == "fire" or (ctx["phase"] == "prep" and ctx["named_set"])
        findings.append(_finding(plan.rel, UNDECLARED_CAPS, blocking,
                                 "plan frontmatter declares no capabilities key"))
        return findings
    caps = plan.fm["capabilities"]
    if not isinstance(caps, list):
        return [_finding(plan.rel, CAP, True, "capabilities is not a list", missing="capabilities")]
    sources: Optional[list] = None
    for entry in caps:
        if not isinstance(entry, dict):
            findings.append(_finding(plan.rel, CAP, True, "capability entry is not a mapping",
                                     missing="malformed entry"))
            continue
        cap_id = str(entry.get("id") or "")
        role, click = entry.get("role"), entry.get("click_path")
        label = f"{click or '<no click_path>'} (role {role or '<no role>'})"
        carve, consumer = entry.get("ui_carve_out"), entry.get("ui_consumer")
        if not (isinstance(role, str) and role.strip()) or not (isinstance(click, str) and click.strip()):
            findings.append(_finding(plan.rel, CAP, True, "role or click_path is empty",
                                     capability=cap_id, missing=label))
            continue
        if sources is None:
            sources = _governing_sources(plan, ctx)
        ruling = entry.get("contradiction_ruling")
        ruled = isinstance(ruling, str) and bool(ruling.strip())
        for flag in contradictions(click, sources):
            findings.append(_finding(plan.rel, CLICK_CONTRA, flag["rule"] == "surface-kind" and not ruled, flag["reason"],
                                     capability=cap_id, missing=label))
        if carve is not None:
            if consumer is not None or not isinstance(carve, str) or not carve.strip():
                findings.append(_finding(plan.rel, CAP, True,
                                         "exactly one of ui_consumer and a non-empty ui_carve_out is required",
                                         capability=cap_id, missing=label))
            else:
                findings.append(_finding(plan.rel, CAP, False, f"ui_carve_out: {carve.strip()}",
                                         capability=cap_id, missing=label))
            continue
        problem = _consumer_problem(plan, consumer, pset, ctx, tree, deferred)
        if problem is not None:
            findings.append(_finding(plan.rel, CAP, True, problem[1], capability=cap_id,
                                     missing=f"{label}: {problem[0]}"))
    return findings


def _consumer_problem(plan, consumer, pset, ctx, tree, deferred):
    """(reference, reason) when the consumer does not resolve, else None. A ``shipped`` path
    is queued on ``deferred`` and judged after the batched tree read."""
    if not isinstance(consumer, dict):
        return "no ui_consumer or ui_carve_out", "capability declares neither ui_consumer nor ui_carve_out"
    if isinstance(consumer.get("shipped"), str) and consumer["shipped"].strip():
        path = consumer["shipped"].strip().replace("\\", "/")
        tree.want(path)
        deferred.append((plan, consumer, path))
        return None
    chunk = consumer.get("chunk")
    if not isinstance(chunk, str) or not chunk:
        return "ui_consumer", "ui_consumer names neither shipped nor a chunk"
    rel = str(consumer.get("plan") or plan.rel).replace("\\", "/")
    ref = f"{rel} {chunk}"
    if ".." in rel.split("/") or rel.startswith("/"):
        return ref, "ui_consumer plan path escapes the repo"
    target = pset.get(rel)
    in_set = target is not None or rel in ctx["certified"]
    if target is None:
        target = _load_outside(ctx, rel)
    if target is None:
        return ref, f"consumer plan {rel} does not exist"
    row = target.raw_by_id.get(chunk)
    if row is None:
        return ref, f"no row {chunk} in {rel}"
    disposition = row.get("disposition")
    if disposition in ("wont_do", "voided"):
        return ref, f"consumer row {chunk} is {disposition}"
    if not in_set and disposition != "coded":
        return ref, f"consumer plan {rel} is outside the set and row {chunk} is not coded"
    writes = row.get("writes")
    under = row.get("writes_under")
    if not (isinstance(writes, list) and writes) and not (isinstance(under, list) and under):
        return ref, f"consumer row {chunk} declares no write"
    return None


def _load_outside(ctx: dict, rel: str) -> Optional[_Plan]:
    cache = ctx["outside"]
    if rel not in cache:
        root: Path = ctx["root"]
        path = root / rel
        if not path.is_file():
            from coordinator_core.roadmap.plan_gate import archived_plan_path

            path = archived_plan_path(root, rel) or path
        cache[rel] = _Plan(rel, root, path, ctx["edge_cache"]) if path.is_file() else None
    return cache[rel]


def _promised_by(rel: str, pset: Dict[str, _Plan], ctx: dict) -> tuple:
    plan = pset.get(rel) or _load_outside(ctx, rel)
    return plan.promised_paths() if plan is not None else (set(), set())


def _consumed(plan: _Plan, row) -> set:
    """Normalized paths the raw row declares under ``consumes:`` (``row.reads`` also folds in legacy ``reads:``)."""
    raw = plan.raw_by_id.get(row.id) or {}
    items = raw.get("consumes")
    return {_normalize_path(p) for p in items if isinstance(p, str) and p} if isinstance(items, list) else set()


def _set_promises(pset: Dict[str, _Plan]) -> tuple:
    all_paths: set = set()
    all_prefixes: set = set()
    for other in pset.values():
        paths, prefixes = other.promised_paths()
        all_paths |= paths
        all_prefixes |= prefixes
    return all_paths, all_prefixes


def _siblings(ctx: dict) -> set:
    from coordinator_core.roadmap.prep_gate import fleet_siblings

    return {n.casefold() for n in fleet_siblings(ctx["root"])}


def _export_findings(plan: _Plan, pset, ctx, tree: _Tree, pending: list) -> None:
    own_paths, own_prefixes = plan.promised_paths()
    # A path the plan's own rows cover is skipped before the set union is read,
    # so the union answers "another plan in the set writes it".
    if "set_promised" not in ctx:
        ctx["set_promised"] = _set_promises(pset)
    set_paths, set_prefixes = ctx["set_promised"]
    if "siblings" not in ctx:
        ctx["siblings"] = _siblings(ctx)
    dep_plans = plan.edge_plans()
    for row in plan.live_rows:
        consumed = _consumed(plan, row)
        for raw in row.reads or ():
            if not isinstance(raw, str) or not raw:
                continue
            norm = _normalize_path(raw)
            # A sibling repo's path is a cross-repo read: the per-plan bar's
            # external-gate leg owns it, and this tree cannot answer for it.
            if norm.split("/", 1)[0].casefold() in ctx["siblings"]:
                continue
            if _covers(own_paths, own_prefixes, norm):
                continue
            if _covers(set_paths, set_prefixes, norm) or any(
                _covers(*_promised_by(d, pset, ctx), norm) for d in dep_plans
            ):
                continue
            tree.want(raw)
            pending.append((plan, row, raw, norm not in consumed))


def _edge_closure(pset: Dict[str, _Plan], ctx: Optional[dict] = None) -> Dict[str, set]:
    """Per plan, every set member it reaches through ``depends_on_plan`` edges, transitively.

    With a ``ctx`` carrying ``root``, the walk passes through plans outside the set:
    a wave's set is a slice of the prep set, and an order the prep set declared
    through a plan the wave left out is still declared -- dropping it made a set
    certified at prep DRIFT at a wave on a collision prep had seen ordered."""
    through_outside = ctx is not None and "root" in ctx
    direct: Dict[str, set] = {}

    def edges(rel: str) -> set:
        if rel not in direct:
            plan = pset.get(rel) or (_load_outside(ctx, rel) if through_outside else None)
            targets = plan.edge_plans() if plan is not None else set()
            direct[rel] = targets if through_outside else {d for d in targets if d in pset}
        return direct[rel]

    closure: Dict[str, set] = {}
    for rel in pset:
        seen: set = set()
        stack = list(edges(rel))
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(edges(cur))
        closure[rel] = seen & pset.keys()
    return closure


APPEND_HUBS_KEY = "append_only_paths"


def _declared_append_hubs(root: Path) -> set:
    """Normalized paths from the `append_only_paths` key of `coordinator.local.md`:
    a comma-separated list, optional `[...]` wrapper and per-item quotes stripped."""
    raw = cs_read_local_md_key(str(root), APPEND_HUBS_KEY).strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return {_normalize_path(i) for i in (x.strip().strip("\"'") for x in raw.split(",")) if i}


class _DerivedOrder:
    """The write-overlap order ``plan_seam_fix.derive_edges`` would give the set, as a symmetric
    reachability test. Derived lazily on the first colliding pair: ``plan_seam_fix`` imports this
    module, and ``derive_edges`` re-enters ``_collision_findings`` with a ctx carrying no phase."""

    def __init__(self, pset: Dict[str, _Plan], ctx: dict):
        self._pset, self._ctx = pset, ctx
        self._graph: Optional[Dict[str, set]] = None

    def orders(self, a: str, b: str) -> bool:
        if self._graph is None:
            from coordinator_core.ops.plan_seam_fix import derive_edges

            self._graph = derive_edges(self._pset, self._ctx["hubs"], self._ctx.get("root") or Path(".")).graph
        return _graph_reaches(self._graph, a, b) or _graph_reaches(self._graph, b, a)


def _graph_reaches(graph: Dict[str, set], src: str, dst: str) -> bool:
    seen: set = set()
    stack = list(graph.get(src, ()))
    while stack:
        cur = stack.pop()
        if cur == dst:
            return True
        if cur not in seen:
            seen.add(cur)
            stack.extend(graph.get(cur, ()))
    return False


def _collision_findings(pset: Dict[str, _Plan], ctx: dict) -> list:
    """One record per (plan, path) naming the first other writer and counting the rest,
    then one `undetermined` record per live row whose writes are undeclared."""
    findings: list = []
    sets = {rel: _paths_and_prefixes(p.live_rows) for rel, p in pset.items()}
    exact: Dict[str, set] = {}
    prefix: Dict[str, set] = {}
    for rel, (paths, prefixes) in sets.items():
        for p in paths:
            exact.setdefault(p, set()).add(rel)
        for p in prefixes:
            prefix.setdefault(p, set()).add(rel)
    ordered = _edge_closure(pset, ctx)
    derived = _DerivedOrder(pset, ctx) if ctx.get("phase") == "wave-boundary" else None
    appends = {rel: p.append_only_paths() for rel, p in pset.items()}
    hubs = ctx["hubs"]
    others: Dict[tuple, set] = {}
    ancestors: Dict[str, tuple] = {}
    for rel, (paths, prefixes) in sets.items():
        for item in paths | prefixes:
            hits = set(exact.get(item, ()))
            chain = ancestors.get(item)
            if chain is None:
                chain = ancestors[item] = tuple(_ancestors_or_self(item))
            for anc in chain:
                found = prefix.get(anc)
                if found:
                    hits |= found
            hits.discard(rel)
            if not hits or item in hubs:
                continue
            for other in hits:
                if other in ordered[rel] or rel in ordered[other]:
                    continue
                if item in appends[rel] and item in appends[other]:
                    continue
                if derived is not None and derived.orders(rel, other):
                    continue
                others.setdefault((rel, item), set()).add(other)
                others.setdefault((other, item), set()).add(rel)
    blocking = ctx["named_set"]
    for (plan, path), peers in others.items():
        writers = sorted(peers)
        detail = f"{len(writers) + 1} plans declare writes to {path} with no depends_on_plan edge between them"
        if len(writers) > 1:
            detail += f"; also {', '.join(writers[1:])}"
        findings.append(_finding(plan, COLLISION, blocking, detail, counterpart=writers[0], path=path))
    for rel, plan in pset.items():
        for row in plan.live_rows:
            if row.writes is UNDECLARED:
                findings.append(_finding(rel, COLLISION, False, "undetermined", row=row.id))
    return findings


def _resolve_landed(ctx: dict, pset) -> list:
    """The landed rows keyed by the id their own plan spells.

    A minted inventory spine namespaces each source row as ``<chunk>.<id>`` and the wave
    commit reports that minted id, while the source plan holds only ``<id>``: an id
    absent from its plan is retried with each leading dotted segment dropped. Unresolved
    ids pass through unchanged."""
    out = []
    for rel, row_id in ctx["landed_rows"]:
        plan = pset.get(rel) or _load_outside(ctx, rel)
        ids = plan.raw_by_id if plan is not None else {}
        parts = row_id.split(".")
        found = next((".".join(parts[i:]) for i in range(len(parts)) if ".".join(parts[i:]) in ids), row_id)
        out.append((rel, found))
    return out


def _landed_writes(landed_rows: list, ctx: dict, pset) -> tuple:
    """Rows named landed: their declared paths and prefixes, and the first landing plan per exact path."""
    paths, prefixes = set(), set()
    exact_by_path: Dict[str, str] = {}
    for rel, row_id in landed_rows:
        plan = pset.get(rel) or _load_outside(ctx, rel)
        raw = plan.raw_by_id.get(row_id) if plan is not None else None
        if raw is None:
            continue
        p, q = _raw_promises(raw)
        paths |= p
        prefixes |= q
        for item in p:
            exact_by_path.setdefault(item, rel)
    return paths, prefixes, exact_by_path


def _ignored_on_disk(root: Path, raws: list) -> set:
    """The ``raws`` that git ignores and that exist under ``root``, by one batched
    ``check-ignore``; no spawn when ``raws`` is empty. A non-ignored path is never
    returned: an untracked, unignored file is a forgotten commit."""
    rels = {}
    for raw in dict.fromkeys(raws):
        rel = _contained_rel(raw, root)
        if rel is not None and (root / rel).exists():
            rels[raw] = rel
    if not rels:
        return set()
    result = run_git(
        ["-C", str(root), "check-ignore", "--stdin", "-z"],
        input=("\0".join(rels.values()) + "\0").encode("utf-8"),
    )
    _raise_on_timeout(result, "check-ignore")
    ignored = {p for p in result.stdout.split("\0") if p}
    return {raw for raw, rel in rels.items() if rel in ignored}


def _drift_findings(pset, ctx, tree: _Tree, touched: list, landed_head: str) -> list:
    findings: list = []
    landed_rows = _resolve_landed(ctx, pset)
    landed = set(landed_rows)
    land_paths, land_prefixes, landed_by_path = _landed_writes(landed_rows, ctx, pset)
    touched_norm = {_normalize_path(t): t for t in touched}
    absent: list = []
    for rel, plan in pset.items():
        for row in plan.live_rows:
            if (rel, row.id) in landed:
                continue
            consumed = _consumed(plan, row)
            for raw in row.reads or ():
                if not isinstance(raw, str) or not raw:
                    continue
                norm = _normalize_path(raw)
                promiser = landed_by_path.get(norm) if norm in consumed else None
                if promiser is not None and not tree.at(landed_head, raw):
                    absent.append((rel, row.id, raw, promiser))
    present = _ignored_on_disk(ctx["root"], [raw for _, _, raw, _ in absent])
    for rel, row_id, raw, promiser in absent:
        if raw not in present:
            findings.append(_finding(
                rel, DRIFT_CLASS, True,
                f"{raw} was promised by a landed row of {promiser} and is absent from the tree",
                counterpart=promiser, path=raw, row=row_id))
    declared_paths, declared_prefixes = _paths_and_prefixes([r for p in pset.values() for r in p.live_rows])
    for rel, plan in pset.items():
        for row in plan.live_rows:
            if (rel, row.id) in landed:
                continue
            row_reads = {_normalize_path(p) for p in (row.reads or ()) if isinstance(p, str) and p}
            row_head = {_normalize_path(p) for p in (row.reads_at_head or ()) if isinstance(p, str) and p}
            for tnorm, traw in touched_norm.items():
                if (tnorm in land_paths or any(a in land_prefixes for a in _ancestors_or_self(tnorm))
                        or _hits(tnorm, declared_paths, declared_prefixes)):
                    continue
                blocking_hit = _hits(tnorm, row_reads, set())
                head_hit = _hits(tnorm, row_head, set())
                if blocking_hit or head_hit:
                    findings.append(_finding(
                        rel, DRIFT_CLASS, bool(blocking_hit),
                        f"the landed range touched {traw}, which no landed row declared"
                        + ("" if blocking_hit else " (row only reads_at_head)"),
                        path=traw, row=row.id))
    return findings


def _reachability_findings(pset, ctx) -> list:
    """`unreachable` findings for the landed rows' paths, from review.reachability run in-process.

    A finding is attributed to the plan whose landed row declared the path (an unattributable one
    goes to the first set plan) and is non-blocking while a live, un-landed row of any set plan
    declares the path in `consumes` or `reads_at_head`. An op error raises."""
    from coordinator_core.ops.review_reachability import _handler as reachability

    landed_rows = _resolve_landed(ctx, pset)
    landed = set(landed_rows)
    exact: Dict[str, str] = {}
    prefixes: Dict[str, str] = {}
    for rel, row_id in landed_rows:
        plan = pset.get(rel) or _load_outside(ctx, rel)
        raw = plan.raw_by_id.get(row_id) if plan is not None else None
        if raw is None:
            continue
        paths, under = _raw_promises(raw)
        for p in paths:
            exact.setdefault(p, rel)
        for p in under:
            prefixes.setdefault(p, rel)
    base, head = ctx["landed_range"].split("..")
    declared = sorted(exact) + sorted(p.rstrip("/") + "/" for p in prefixes)
    result = reachability(
        {"repo_root": str(ctx["root"]), "base_sha": base, "head_sha": head,
         "paths": declared or ["."], "diff_text": ctx["landed_diff"]},
        ctx["root"],
    )
    if result.get("error"):
        raise ValueError(f"engine failure: review.reachability: {result['error']}")
    first = ctx["plans"][0]
    findings: list = []
    for entry in result.get("entries", ()):
        if entry.get("verdict") != "unreachable":
            continue
        ref = str(entry.get("ref") or "")
        path = _normalize_path(ref.split(":", 1)[0])
        owner = exact.get(path) or next(
            (prefixes[p] for p in prefixes if path == p or path.startswith(p.rstrip("/") + "/")), first)
        awaited = any(
            (rel, row.id) not in landed
            and (plan.raw_by_id.get(row.id) or {}).get("disposition") not in ("coded", "wont_do", "voided")
            and path in (_consumed(plan, row) | {_normalize_path(p) for p in (row.reads_at_head or ()) if isinstance(p, str) and p})
            for rel, plan in pset.items()
            for row in plan.live_rows
        )
        findings.append(_finding(
            owner, UNREACHABLE, not awaited,
            f"{ref} is unreachable from production code"
            + (": a later row of this run's plan set declares it" if awaited else ""),
            path=path))
    for click in result.get("click_paths", ()):
        if click.get("verdict") == "broken":
            findings.append(_finding(first, UNREACHABLE, True,
                                     f"click path for role {click.get('role')} is broken: {_with_age(click.get('broken_at'))}"))
    return findings


def _hits(touched: str, paths: set, prefixes: set) -> bool:
    return any(a in paths or a in prefixes for a in _ancestors_or_self(touched))


_FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)
_STATUS_RE = re.compile(r"^status:\s*['\"]?([\w-]+)", re.M)


def _open_outside_plans(ctx: dict, pset: Dict[str, _Plan]) -> Dict[str, _Plan]:
    """Every docs/plans/*.md outside the set whose frontmatter status is not terminal.

    Status is read by regex off the frontmatter block so a closed plan costs one
    file read and no YAML parse; a plan with no status counts as open."""
    root: Path = ctx["root"]
    found: Dict[str, _Plan] = {}
    rels: List[str] = []
    try:
        top = list(os.scandir(root / "docs" / "plans"))
    except OSError:
        return found
    for e in top:
        if e.name.endswith(".md"):
            rels.append(f"docs/plans/{e.name}")
        elif e.is_dir() and _is_plan_dir(f"docs/plans/{e.name}"):
            try:
                rels.extend(f"docs/plans/{e.name}/{m.name}" for m in os.scandir(e.path) if m.name.endswith(".md"))
            except OSError:
                continue
    for rel in sorted(rels):
        if rel in pset:
            continue
        try:
            with open(root / rel, encoding="utf-8") as fh:
                head = _FM_RE.match(fh.read())
        except (OSError, UnicodeDecodeError):
            continue
        status = _STATUS_RE.search(head.group(1)) if head else None
        if status and status.group(1).lower() in PLAN_TERMINAL_STATUS:
            continue
        plan = _load_outside(ctx, rel)
        if plan is not None:
            found[rel] = plan
    return found


def _raw_append_only(plan: _Plan) -> set:
    """`append_only_paths` over raw rows: an out-of-set plan's spine is never run through `read_spine`."""
    appended: set = set()
    in_place: set = set()
    for row in plan.raw_rows:
        if row.get("disposition") in ("wont_do", "voided"):
            continue
        written = _raw_promises(row)[0]
        raw = row.get("appends")
        declared = _write_paths_from_rows([SimpleNamespace(writes=raw, writes_under=())]) if isinstance(raw, list) and raw else set()
        appended |= written & declared
        in_place |= written - declared
    return appended - in_place


class _Universe:
    """Open plans outside the set, indexed by what their rows promise to write."""

    def __init__(self, ctx: dict, pset: Dict[str, _Plan]):
        self.plans = _open_outside_plans(ctx, pset)
        self.exact: Dict[str, set] = {}
        self.prefix: Dict[str, set] = {}
        self.coded: Dict[tuple, str] = {}
        self.appends: Dict[str, set] = {}
        for rel, plan in self.plans.items():
            self.appends[rel] = _raw_append_only(plan)
            for row in plan.raw_rows:
                if row.get("disposition") in ("wont_do", "voided"):
                    continue
                paths, prefixes = _raw_promises(row)
                for p in paths:
                    self.exact.setdefault(p, set()).add(rel)
                    if row.get("disposition") == "coded":
                        self.coded.setdefault((rel, p), str(row.get("id") or ""))
                for p in prefixes:
                    self.prefix.setdefault(p, set()).add(rel)
                    if row.get("disposition") == "coded":
                        self.coded.setdefault((rel, p), str(row.get("id") or ""))

    def writers(self, item: str) -> set:
        """Out-of-set plans promising ``item`` exactly, under a prefix, or beneath it (a directory)."""
        hits = set(self.exact.get(item, ()))
        for anc in _ancestors_or_self(item):
            hits |= self.prefix.get(anc, set())
        stem = item + "/"
        for index in (self.exact, self.prefix):
            for p, rels in index.items():
                if p.startswith(stem):
                    hits |= rels
        return hits

    def coded_row(self, rel: str, item: str) -> Optional[str]:
        """Id of a coded row of ``rel`` promising ``item`` or something it covers; None when there is none."""
        stem = item + "/"
        ancestors = set(_ancestors_or_self(item))
        for (r, k), row_id in sorted(self.coded.items()):
            if r == rel and (k in ancestors or k.startswith(stem)):
                return row_id
        return None

    def codes(self, rel: str, item: str) -> bool:
        return self.coded_row(rel, item) is not None


def _overlap_seams(pset: Dict[str, _Plan], uni: _Universe, hubs: set) -> list:
    out: list = []
    for rel, plan in pset.items():
        paths, prefixes = _paths_and_prefixes(plan.live_rows)
        edges = plan.edge_plans()
        own_appends = plan.append_only_paths()
        for item in sorted(paths | prefixes):
            hits = set(uni.exact.get(item, ()))
            for anc in _ancestors_or_self(item):
                hits |= uni.prefix.get(anc, set())
            if item in prefixes:
                hits |= uni.prefix.get(item, set())
            for other in sorted(hits):
                if other in edges or rel in uni.plans[other].edge_plans():
                    continue
                if item in hubs or (item in own_appends and item in uni.appends[other]):
                    continue
                out.append(_finding(
                    rel, MISSING_SEAM, False,
                    f"{rel} and open plan {other} (outside the set) both declare writes to {item} "
                    "with no depends_on_plan edge between them",
                    counterpart=other, path=item))
    return out


def _consume_seams(pset: Dict[str, _Plan], ctx: dict, uni: _Universe, unwritten: list) -> list:
    """Missing seams for set-plan ``consumes:`` rows.

    A path no plan in the set or the universe writes goes on ``unwritten`` as
    (plan, row, raw): the caller settles it after the batched HEAD read, since a
    tracked file needs no writer."""
    out: list = []
    set_paths, set_prefixes = ctx["set_promised"]
    for rel, plan in pset.items():
        own = plan.promised_paths()
        edges = plan.edge_plans()
        for row in plan.live_rows:
            consumed = _consumed(plan, row)
            for raw in row.reads or ():
                if not isinstance(raw, str) or not raw:
                    continue
                norm = _normalize_path(raw)
                if norm not in consumed or norm.split("/", 1)[0].casefold() in ctx["siblings"]:
                    continue
                if _covers(*own, norm) or _covers(set_paths, set_prefixes, norm):
                    continue
                writers = uni.writers(norm)
                if not writers:
                    unwritten.append((plan, row, raw))
                    continue
                if any(w in edges or uni.codes(w, norm) for w in writers):
                    continue
                first, *others = sorted(writers)
                more = f"; also written by {', '.join(others)}" if others else ""
                out.append(_finding(
                    rel, MISSING_SEAM, False,
                    f"row {row.id} consumes {raw}, whose only promised writer is open plan {first}"
                    f" (outside the set) and no writing row is coded{more}",
                    counterpart=first, path=raw, row=row.id))
    return out


def _cap_seams(findings: list, plans: list) -> list:
    """The first MISSING_SEAM_CAP findings in sort order, then one summary naming the overflow."""
    if len(findings) <= MISSING_SEAM_CAP:
        return findings
    order = {rel: i for i, rel in enumerate(plans)}
    findings.sort(key=lambda f: (order[f["plan"]], f["path"] or "", f["row"] or "", f["counterpart_plan"] or ""))
    kept = findings[:MISSING_SEAM_CAP]
    kept.append(_finding(plans[0], MISSING_SEAM, False,
                         f"{len(findings) - MISSING_SEAM_CAP} further missing-seam findings omitted "
                         f"(cap {MISSING_SEAM_CAP})"))
    return kept


def _evaluate(params: dict, root: Path, *, record: bool = False) -> dict:
    ctx = _parse_params(params, root, record=record)
    edge_cache: dict = {}
    ctx.update(root=root, outside={}, hubs=_declared_append_hubs(root), edge_cache=edge_cache)
    pset: Dict[str, _Plan] = {rel: _Plan(rel, root, edge_cache=edge_cache) for rel in ctx["plans"]}
    landed_head = "HEAD"
    if ctx["phase"] == "wave-boundary":
        landed_head = _RANGE_RE.match(ctx["landed_range"]).group(2)
    tree = _Tree(root, landed_head)

    findings: list = []
    seams: list = []
    deferred: list = []
    pending: list = []
    for plan in pset.values():
        findings += _capability_findings(plan, pset, ctx, tree, deferred)
        _export_findings(plan, pset, ctx, tree, pending)
    findings += _collision_findings(pset, ctx)
    # A spine `read_spine` rejects leaves the plan's writes and consumes
    # unknown, the case the contract records as an undetermined collision.
    # It blocks only in a set someone chose; over the default backlog one
    # malformed plan must not refuse every other plan's certification.
    for plan in pset.values():
        plan.load_rows()
        if plan.unreadable is not None:
            findings.append(_finding(
                plan.rel, COLLISION, ctx["named_set"],
                f"undetermined: spine unreadable: {plan.unreadable}"))

    touched: list = []
    if ctx["phase"] == "wave-boundary":
        from coordinator_core.ops.review_reachability import diff_names

        diff = run_git(
            ["-C", str(root), "-c", "core.quotepath=off", "diff", "-U0", "--no-color",
             "--no-ext-diff", "--no-renames", ctx["landed_range"], "--"],
        )
        _raise_on_timeout(diff, f"diff -U0 {ctx['landed_range']}")
        if not diff.ok:
            raise ValueError(f"cannot diff landed_range {ctx['landed_range']}")
        ctx["landed_diff"] = diff.stdout
        touched = list(dict.fromkeys(diff_names(diff.stdout)))
        for plan in pset.values():
            for row in plan.live_rows:
                for p in row.reads or ():
                    if isinstance(p, str) and p:
                        tree.want(p)
    unwritten: list = []
    if ctx["universe"]:
        uni = ctx["uni"] = _Universe(ctx, pset)
        ctx.setdefault("set_promised", _set_promises(pset))
        ctx.setdefault("siblings", _siblings(ctx))
        seams += _overlap_seams(pset, uni, ctx["hubs"])
        seams += _consume_seams(pset, ctx, uni, unwritten)
        for _, _, raw in unwritten:
            tree.want(raw)
    tree.resolve()
    if tree.sha is None:
        raise ValueError("cannot resolve HEAD")
    for plan, row, raw in unwritten:
        if not tree.at("HEAD", raw):
            seams.append(_finding(
                plan.rel, MISSING_SEAM, False,
                f"row {row.id} consumes {raw}, which no open plan, in or outside the set, writes "
                "and which is not tracked at HEAD",
                path=raw, row=row.id))

    for plan, consumer, path in deferred:
        if not tree.at("HEAD", path):
            cap = next((e for e in plan.fm.get("capabilities", [])
                        if isinstance(e, dict) and e.get("ui_consumer") is consumer), {})
            label = f"{cap.get('click_path')} (role {cap.get('role')}): shipped {path}"
            findings.append(_finding(plan.rel, CAP, True, f"shipped path {path} is not tracked at HEAD",
                                     capability=str(cap.get("id") or ""), missing=label))
    uni = ctx.get("uni")
    for plan, row, raw, legacy in pending:
        if tree.at("HEAD", raw):
            continue
        # A consume an open out-of-set plan writes is that plan's gap, never an export:
        # `_consume_seams` already reported it unless a writer is edged or coded. A coded
        # writer whose file is absent at HEAD is the one case it leaves silent (coded
        # flips at terminal_commit, so the file should be there), so it is reported here.
        norm = _normalize_path(raw)
        writers = uni.writers(norm) if uni is not None and not legacy else set()
        if writers:
            coded = sorted(w for w in writers if uni.codes(w, norm))
            if coded and not any(w in plan.edge_plans() for w in writers):
                seams.append(_finding(
                    plan.rel, MISSING_SEAM, False,
                    f"row {row.id} consumes {raw}, written by coded row {uni.coded_row(coded[0], norm)}"
                    f" but absent at HEAD (open plan {coded[0]})",
                    counterpart=coded[0], path=raw, row=row.id))
            continue
        source = "reads: (legacy, not consumes:)" if legacy else "consumes"
        findings.append(_finding(
            plan.rel, EXPORT, not legacy,
            f"row {row.id} {source} {raw}, which no row of its plan or of another plan in the set writes "
            "and which is not tracked at HEAD",
            path=raw, row=row.id))
    if ctx["phase"] == "wave-boundary":
        findings += _drift_findings(pset, ctx, tree, touched, landed_head)
        findings += _reachability_findings(pset, ctx)

    findings += _cap_seams(seams, ctx["plans"])
    blocked = {f["plan"] for f in findings if f["blocking"]}
    bad = "DRIFT" if ctx["phase"] == "wave-boundary" else "REFUSED"
    per_plan = {rel: (bad if rel in blocked else "CLEAN") for rel in ctx["plans"]}
    order = {rel: i for i, rel in enumerate(ctx["plans"])}
    findings.sort(key=lambda f: (order[f["plan"]], f["class"], f["path"] or "", f["row"] or ""))
    alias = ctx["passed"]
    for f in findings:
        f["plan"] = alias[f["plan"]]
        f["counterpart_plan"] = alias.get(f["counterpart_plan"], f["counterpart_plan"])
    return {
        "verdict": bad if blocked else "CLEAN",
        "set": [alias[r] for r in ctx["plans"]],
        "per_plan": {alias[r]: v for r, v in per_plan.items()},
        "findings": findings,
        "phase": ctx["phase"],
        "wave": ctx["wave"],
        "checked_at_sha": tree.sha,
    }


def _sidecar(reply: dict, rel: str, findings: list) -> dict:
    keys = ("class", "blocking", "counterpart_plan", "capability", "missing_consumer", "path", "row", "detail")
    return {
        "schema": "seam-check",
        "schema_version": SCHEMA_VERSION,
        "plan": rel,
        "phase": reply["phase"],
        "wave": reply["wave"],
        "checked_at_sha": reply["checked_at_sha"],
        "set": reply["set"],
        "verdict": reply["per_plan"][rel],
        "findings": [{k: f[k] for k in keys} for f in findings],
    }


@register_op("plan.seam_check")
def _check_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "plan.seam_check" handler. See module docstring."""
    if repo_root is None:
        raise ValueError("plan.seam_check requires a resolved repo_root")
    return _evaluate(params, Path(main_worktree_root(repo_root)))


@register_op("plan.seam_record")
def _record_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "plan.seam_record" handler. See module docstring."""
    if repo_root is None:
        raise ValueError("plan.seam_record requires a resolved repo_root")
    root = Path(main_worktree_root(repo_root))
    reply = _evaluate(params, root, record=True)
    written: List[str] = []
    by_plan: Dict[str, list] = {}
    for f in reply["findings"]:
        by_plan.setdefault(f["plan"], []).append(f)
    if reply["phase"] == "wave-boundary":
        suffix = f".wave-{reply['wave']}.seam.yaml"
    else:
        suffix = _RECORD_SUFFIX[reply["phase"]]
    for rel in reply["set"]:
        target = (root / rel).with_name(Path(rel).stem + suffix)
        body = yaml.dump(_sidecar(reply, rel, by_plan.get(rel, [])), Dumper=_DUMPER, sort_keys=False, allow_unicode=True)
        atomic_write_bytes(target, body.encode("utf-8"))
        rel_written = target.resolve().relative_to(root.resolve()).as_posix()
        declare_write(rel_written)
        written.append(rel_written)
    return {**reply, "sidecars": written}
