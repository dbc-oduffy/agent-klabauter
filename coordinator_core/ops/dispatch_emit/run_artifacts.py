"""Run artifacts: the zero-spawn, per-class set of every path an ask run authored.

The run's own record graph names what it wrote: ``state/warp/<run_id>/run.json`` names the sizing,
the sizing names its ``baton:`` and ``plan:``, the plan names its evidence and seam sidecars,
``parent.json`` names sibling slice sizings, and dirty record dirs binding the same sizing are
superseded predecessors. The landing sites (terminal commit, halt commit, reaper) stage only the
candidates this module returns, never a directory or the dirty tree.

No subprocess and no git here except ``record_dir_residue``, the one status spawn: every other
function reads files or filters caller-supplied status sets.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Optional, Sequence

from glob import escape as glob_escape

from coordinator_core.ops.dispatch_emit import halt_product_gates
from coordinator_core.ops.dispatch_emit.ask_contract import delivery_note_locate
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import PROMPTS_DIR
from coordinator_core.ops.state_commit_policy import is_cross_box_record
from coordinator_core.session.output_tree_layout import _MONTH_DIR, iter_tree_entries, locate, write_rel
from coordinator_core.session.record_homes import home_dir

ARTIFACT_CLASSES = (
    "record-dir",
    "sizing",
    "baton",
    "handoff",
    "plan",
    "evidence-sidecar",
    "seam-sidecar",
    "delivery-note",
    "slice-sizing",
    "superseded-record",
    "docs-stage",
    "mise-inventory",
    "ask-dir",
)
DOC_PATHS_PARAM = "doc_paths"
#: Classes a halt commit may carry beside the own record dir: run docs, never product or another run's record.
HALT_LANDABLE_CLASSES = frozenset(
    {"record-dir", "plan", "evidence-sidecar", "sizing", "delivery-note", "handoff", "baton"}
)

def _home_rel(kind: str) -> str:
    return Path(home_dir("", kind)).as_posix()


_RECORD_ROOT = _home_rel("warp")
_HANDOFFS_REL = _home_rel("handoffs")
_SIZINGS_REL = _home_rel("sizings")
_RUN_FILE = "run.json"
_PARENT_FILE = "parent.json"
_STAMP_TAIL = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}$")
_SCALAR = r"^{key}:[ \t]*(?P<v>[^\r\n#]+?)[ \t]*(?:#.*)?$"


@dataclass(frozen=True)
class Landable:
    """``present`` files and ``deleted`` (tracked-at-HEAD, gone) paths to stage; ``withheld`` maps
    path to ``peer-held`` or ``not-claimed``; ``contest_unknown`` is set when peer contest could
    not be established (speculative: no caller reads it yet); ``ignored_excluded`` names every run
    artifact (candidates and ``prompts/`` files) left out for being gitignored — advisory, it never
    changes whether a landing succeeds."""

    present: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    withheld: Mapping[str, str] = field(default_factory=dict)
    contest_unknown: bool = False
    ignored_excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunArtifacts:
    """Every path one run authored: ``by_class`` maps class to sorted repo-relative posix file
    paths, ``record_dirs`` its own record dir plus superseded ones."""

    run_id: str
    by_class: Mapping[str, tuple[str, ...]]
    record_dirs: tuple[str, ...] = ()
    root: Optional[Path] = None
    notes: tuple[str, ...] = ()

    def paths(self) -> tuple[str, ...]:
        """Every candidate path, de-duplicated and sorted."""
        return tuple(sorted({p for ps in self.by_class.values() for p in ps}))

    def class_of(self, path: str) -> Optional[str]:
        """The first class (in ``ARTIFACT_CLASSES`` order) holding ``path``, else ``None``."""
        norm = path.replace("\\", "/")
        for cls in ARTIFACT_CLASSES:
            if norm in self.by_class.get(cls, ()):
                return cls
        return None

    def with_superseded(self, run_ids: Sequence[str], record_root: str) -> "RunArtifacts":
        """A copy that also carries the top-level files of each superseded run's record dir."""
        by_class = {k: list(v) for k, v in self.by_class.items()}
        dirs = list(self.record_dirs)
        for rid in run_ids:
            if not _safe_run_id(rid):
                continue
            rel_dir = f"{record_root.rstrip('/')}/{rid}"
            if rel_dir in dirs:
                continue
            dirs.append(rel_dir)
            if self.root is not None:
                by_class.setdefault("superseded-record", []).extend(_cross_box_files(self.root, rel_dir))
        return RunArtifacts(
            run_id=self.run_id,
            by_class={k: tuple(sorted(set(v))) for k, v in by_class.items()},
            record_dirs=tuple(dirs),
            root=self.root,
            notes=self.notes,
        )


def _safe_run_id(run_id: object) -> bool:
    return isinstance(run_id, str) and bool(run_id) and "/" not in run_id and "\\" not in run_id and ".." not in run_id


def _norm_rel(raw: object) -> Optional[str]:
    """A clean repo-relative posix path, else ``None`` (absolute, drive-lettered, or ``..``)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = PurePosixPath(text).parts
    if not parts or ".." in parts:
        return None
    return PurePosixPath(*parts).as_posix()


def _contained(root: Path, rel: str, parents: Optional[dict[str, bool]] = None) -> bool:
    """True when ``root / rel`` resolves inside ``root``. ``parents`` memoises the resolved verdict
    per parent directory across calls, leaving only a symlink test on the leaf."""
    from coordinator_core.ops._path_guard import contained_path

    if parents is None:
        return contained_path(root / rel, [root]) is not None
    parent = rel.rpartition("/")[0]
    ok = parents.get(parent)
    if ok is None:
        ok = parents[parent] = contained_path(root / parent, [root]) is not None if parent else True
    return ok and not os.path.islink(root / rel)


def _read_text(root: Path, rel: Optional[str]) -> Optional[str]:
    if not rel:
        return None
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _read_json(root: Path, rel: str) -> Optional[dict]:
    text = _read_text(root, rel)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _tree_files(root: Path, dir_rel: str) -> list[str]:
    """Every file under ``dir_rel``, recursive, sorted; ``scratch/`` paths, emitted workflow scripts
    and their receipts (gitignored; `git.commit` refuses them, e.g. a halt-time resume script) and
    symlinked dirs are skipped; ``prompts/`` files are included. A missing dir yields ``[]``."""
    out: list[str] = []
    stack = [dir_rel]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(root / cur) as it:
                for entry in it:
                    rel = f"{cur}/{entry.name}"
                    if _is_scratch(rel):
                        continue
                    if entry.is_file():
                        if not entry.name.endswith((".workflow.mjs", ".workflow.mjs.emitted.json")):
                            out.append(rel)
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(rel)
        except OSError:
            continue
    return sorted(out)


def _cross_box_files(root: Path, dir_rel: str) -> list[str]:
    """The files under run dir ``dir_rel`` another box needs (``is_cross_box_record``); every other
    record file stays in the ignored local store and is never a landing candidate."""
    return [rel for rel in _tree_files(root, dir_rel) if is_cross_box_record(rel)]


def _glob_files(root: Path, dir_rel: str, pattern: str) -> list[str]:
    try:
        return sorted(f"{dir_rel}/{p.name}" for p in (root / dir_rel).glob(pattern) if p.is_file())
    except OSError:
        return []


def _scalar(text: Optional[str], key: str) -> Optional[str]:
    if not text:
        return None
    match = re.search(_SCALAR.format(key=re.escape(key)), text, re.MULTILINE)
    if not match:
        return None
    value = match.group("v").strip().strip("'\"")
    return value or None


_is_scratch = halt_product_gates.is_scratch


def _resolve_plan(root: Path, named: Optional[str], sizing: Optional[str]) -> Optional[str]:
    """The plan the planner wrote: a named file that exists wins as-is (doubled paths on disk keep
    resolving); else the ``s_plan_path`` single-date form of the named plan or, unnamed, of the sizing."""
    if named and (root / named).is_file():
        return named
    from coordinator_core.ops.dispatch_emit.sizing_fire import s_plan_path

    source = named or sizing
    if not source:
        return named
    single = s_plan_path(source)
    if named:
        single = f"{PurePosixPath(named).parent.as_posix()}/{PurePosixPath(single).name}"
    return single if (root / single).is_file() or not named else named


def candidate_paths(
    worktree_root: Path,
    run_id: str,
    *,
    sizing_rel: Optional[str] = None,
    plan_rel: Optional[str] = None,
    doc_paths: Sequence[str] = (),
    contain_cache: Optional[dict[str, bool]] = None,
) -> RunArtifacts:
    """Read ``run_id``'s record graph into a per-class candidate set. Zero spawns; a missing or
    unreadable file contributes nothing and never raises. The record-dir, ask-dir and superseded-record
    classes carry only ``is_cross_box_record`` files. A caller reading many runs passes one
    ``contain_cache`` dict so each parent directory is resolved once."""
    root = Path(worktree_root)
    classes: dict[str, list[str]] = {}
    seen: set[str] = set()

    def add(cls: str, rel: Optional[str], *, must_exist: bool = True) -> None:
        norm = _norm_rel(rel)
        if norm is None or _is_scratch(norm) or norm in seen or not _contained(root, norm, contain_cache):
            return
        if must_exist and not (root / norm).is_file():
            return
        seen.add(norm)
        classes.setdefault(cls, []).append(norm)

    if not _safe_run_id(run_id):
        return RunArtifacts(run_id=str(run_id), by_class={}, record_dirs=(), root=root)

    record_dir = f"{_RECORD_ROOT}/{run_id}"
    for rel in _cross_box_files(root, record_dir):
        add("record-dir", rel)

    run_json = _read_json(root, f"{record_dir}/{_RUN_FILE}") or {}
    sizing = _norm_rel(sizing_rel) or _norm_rel(run_json.get("sizing_rel"))
    add("sizing", sizing)

    notes: list[str] = []
    ask_id = run_json.get("ask") if _safe_run_id(run_json.get("ask")) else None
    if ask_id is None and sizing:
        from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for

        ask_id = halted_ask_run_for(root, sizing)
    if ask_id and ask_id != run_id and _safe_run_id(ask_id):
        for rel in _cross_box_files(root, f"{_RECORD_ROOT}/{ask_id}"):
            add("ask-dir", rel)
    elif ask_id is None:
        notes.append("ask-dir: no ask dir resolved (run.json has no ask field and no halted ask run names the sizing)")
    sizing_text = _read_text(root, sizing)
    add("baton", _scalar(sizing_text, "baton"))
    plan = _resolve_plan(root, _norm_rel(plan_rel) or _norm_rel(_scalar(sizing_text, "plan")), sizing)
    if plan:
        plan = locate(str(root), plan)
        add("plan", plan)
        stem = PurePosixPath(plan)
        if stem.suffix:
            base = stem.with_suffix("").as_posix()
            add("evidence-sidecar", f"{base}.evidence.yaml")
            add("seam-sidecar", f"{base}.seam.yaml")
            add("seam-sidecar", f"{base}.fire.seam.yaml")
            plan_dir = PurePosixPath(base).parent.as_posix()
            for wave_rel in _glob_files(root, plan_dir, f"{glob_escape(PurePosixPath(base).name)}.wave-*.seam.yaml"):
                add("seam-sidecar", wave_rel)
            add("handoff", locate(str(root), f"{_HANDOFFS_REL}/{stem.stem}.md"))
    add("delivery-note", delivery_note_locate(root, run_id))

    if sizing:
        sizing_path = PurePosixPath(sizing)
        for rel in _glob_files(root, sizing_path.parent.as_posix(), f"{sizing_path.stem}-slice-*{sizing_path.suffix}"):
            add("slice-sizing", rel)

    parent = _read_json(root, f"{record_dir}/{_PARENT_FILE}") or {}
    # Every child of a split carries the same parent.json, so only the row naming this run is its
    # own slice sizing; a parent-level record with no own row keeps every row.
    rows = [i for i in (parent.get("runs") if isinstance(parent.get("runs"), list) else ()) if isinstance(i, dict)]
    own_rows = [i for i in rows if i.get("run_id") == run_id]
    for item in own_rows or rows:
        if item.get("slice_sizing"):
            add("slice-sizing", item.get("slice_sizing"))

    for raw in doc_paths or ():
        norm = _norm_rel(raw)
        if norm is None:
            continue
        if norm == _RECORD_ROOT or norm.startswith(_RECORD_ROOT + "/"):
            continue
        add("docs-stage", norm)

    return RunArtifacts(
        run_id=run_id,
        by_class={k: tuple(sorted(v)) for k, v in classes.items()},
        record_dirs=(record_dir,),
        root=root,
        notes=tuple(notes),
    )


_MISE_INVENTORY_REL = _home_rel("mise-inventory")
_FAMILY_SUFFIX = re.compile(r"(?:-t\d+|-p\d+)+$")


def mise_candidate_paths(
    worktree_root: Path,
    run_id: str,
    *,
    inventory_rel: Optional[str] = None,
) -> RunArtifacts:
    """The record files a mise run mints: the inventory family under ``state/mise-inventory/``
    (base, ``-t<N>`` tranches, ``[-t<N>][-p<M>].spine.md`` spines) and the seam sidecars of every
    plan the inventory's chunk table sources. Zero spawns; a missing file contributes nothing and
    nothing raises."""
    root = Path(worktree_root)
    classes: dict[str, list[str]] = {}
    seen: set[str] = set()

    def add(cls: str, rel: Optional[str]) -> None:
        norm = _norm_rel(rel)
        if norm is None or _is_scratch(norm) or norm in seen or not _contained(root, norm):
            return
        if not (root / norm).is_file():
            return
        seen.add(norm)
        classes.setdefault(cls, []).append(norm)

    if not _safe_run_id(run_id):
        return RunArtifacts(run_id=str(run_id), by_class={}, record_dirs=(), root=root)

    base = _FAMILY_SUFFIX.sub("", run_id)
    if base:
        stem = glob_escape(base)
        for pattern in (f"{stem}.md", f"{stem}.spine.md", f"{stem}-*.md"):
            try:
                family = iter_tree_entries(root, _MISE_INVENTORY_REL, pattern)
            except OSError:
                family = []
            for path in family:
                rel = path.relative_to(root).as_posix()
                name = path.name[len(base):]
                if re.fullmatch(r"(?:-t\d+)?(?:-p\d+)?(?:\.spine)?\.md", name):
                    add("mise-inventory", rel)

        inv = locate(str(root), _norm_rel(inventory_rel) or f"{_MISE_INVENTORY_REL}/{base}.md")
        text = _read_text(root, inv)
        if text:
            from coordinator_core.ops.dispatch_emit.inventory_mint import _strip_backtick, parse_chunk_table

            try:
                rows = parse_chunk_table(text)
            except Exception:
                rows = []
            plans: set[str] = set()
            for row in rows:
                plan = _norm_rel(_strip_backtick(row.get("spec path", "")))
                if plan and PurePosixPath(plan).suffix:
                    plans.add(plan)
            for plan in sorted(plans):
                plan_base = PurePosixPath(plan).with_suffix("").as_posix()
                add("seam-sidecar", f"{plan_base}.seam.yaml")
                add("seam-sidecar", f"{plan_base}.fire.seam.yaml")
                plan_dir = PurePosixPath(plan_base).parent.as_posix()
                for wave_rel in _glob_files(
                    root, plan_dir, f"{glob_escape(PurePosixPath(plan_base).name)}.wave-*.seam.yaml"
                ):
                    add("seam-sidecar", wave_rel)

    return RunArtifacts(
        run_id=run_id,
        by_class={k: tuple(sorted(v)) for k, v in classes.items()},
        record_dirs=(),
        root=root,
    )


def superseded_runs(
    worktree_root: Path,
    run_id: str,
    sizing_rel: Optional[str],
    changed: Iterable[str],
    live_run_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """Dirty record dirs other than ``run_id`` that bind ``sizing_rel`` and carry an earlier
    stamp. Reads ``run.json`` only for dirs ``changed`` already shows."""
    sizing = _norm_rel(sizing_rel)
    mine = _STAMP_TAIL.search(run_id or "")
    if sizing is None or mine is None:
        return ()
    live = set(live_run_ids)
    prefix = _RECORD_ROOT + "/"
    names: set[str] = set()
    for raw in changed:
        rel = str(raw).replace("\\", "/")
        if not rel.startswith(prefix):
            continue
        name, _, rest = rel[len(prefix):].partition("/")
        if name and rest and name != run_id:
            names.add(name)
    root = Path(worktree_root)
    out: list[str] = []
    for name in sorted(names):
        if name in live:
            continue
        tail = _STAMP_TAIL.search(name)
        if tail is None or tail.group(0) >= mine.group(0):
            continue
        data = _read_json(root, f"{_RECORD_ROOT}/{name}/{_RUN_FILE}") or {}
        if _norm_rel(data.get("sizing_rel")) == sizing:
            out.append(name)
    return tuple(out)


_SIDECAR_SUFFIXES = (".evidence.yaml", ".seam.yaml")

#: `<stem>.wave-<N>` or `<stem>.fire` tail of a seam sidecar once `.seam.yaml` is stripped.
_WAVE_SEAM_TAIL = re.compile(r"\.(?:wave-\d+|fire)$")


def is_plan_dir(parent: str) -> bool:
    """True for ``docs/plans`` and exactly one ``docs/plans/<YYYY-MM>`` level beneath it."""
    if parent == "docs/plans":
        return True
    head, _, month = parent.rpartition("/")
    return head == "docs/plans" and bool(_MONTH_DIR.match(month))


def _sizing_of_artifact(root: Path, rel: str) -> Optional[str]:
    """The sizing a dirty run artifact traces to, from the artifact's own frontmatter or its
    name. ``None`` for a path of no mapped class."""
    pure = PurePosixPath(rel)
    parent, name = pure.parent.as_posix(), pure.name
    if parent == _SIZINGS_REL and name.endswith(".yaml"):
        stem = name[: -len(".yaml")]
        head, sep, tail = stem.rpartition("-slice-")
        if sep and tail.isdigit() and head:
            return f"{_SIZINGS_REL}/{head}.yaml"
        return rel
    if is_plan_dir(parent):
        plan_name = name
        for suffix in _SIDECAR_SUFFIXES:
            if name.endswith(suffix):
                plan_name = _WAVE_SEAM_TAIL.sub("", name[: -len(suffix)]) + ".md"
                break
        if plan_name.endswith(".md"):
            return _norm_rel(_scalar(_read_text(root, f"{parent}/{plan_name}"), "sizing_object"))
        return None
    if parent == _HANDOFFS_REL and name.endswith(".md"):
        own = _norm_rel(_scalar(_read_text(root, rel), "sizing_object"))
        if own:
            return own
        return _norm_rel(
            _scalar(_read_text(root, locate(str(root), f"docs/plans/{pure.stem}.md")), "sizing_object")
        )
    return None


_DELIVERY_SHARD = _MONTH_DIR


def _delivery_depth_ok(rel: str) -> bool:
    """A delivery note sits flat (`docs/delivery/<id>.md`) or one `<YYYY-MM>` shard deep."""
    parts = rel.split("/")
    return len(parts) == 3 or (len(parts) == 4 and bool(_DELIVERY_SHARD.match(parts[2])))


def runs_of_artifacts(worktree_root: Path, changed: Iterable[str]) -> dict[str, str]:
    """``{repo-relative artifact path: run_id}`` for each changed path of class plan,
    evidence-sidecar, seam-sidecar, handoff, delivery-note, sizing or slice-sizing whose owning
    run has a record dir under ``state/warp/``. Zero spawns, never raises; a path that maps to no
    record dir is absent. A sizing bound by several record dirs maps to the latest stamp; only
    paths ``candidate_paths`` would return for the mapped run are kept."""
    root = Path(worktree_root)
    wanted: list[str] = []
    for raw in changed:
        rel = _norm_rel(str(raw))
        if rel is None or rel == _RECORD_ROOT or rel.startswith(_RECORD_ROOT + "/"):
            continue
        if rel.startswith(("docs/delivery/", "docs/plans/", _HANDOFFS_REL + "/", _SIZINGS_REL + "/")):
            wanted.append(rel)
    if not wanted:
        return {}

    names: Optional[list[str]] = None
    run_sizing: dict[str, Optional[str]] = {}
    latest: dict[str, Optional[str]] = {}
    out: dict[str, str] = {}
    candidates: dict[str, set[str]] = {}

    def record_dirs() -> list[str]:
        nonlocal names
        if names is None:
            try:
                with os.scandir(root / _RECORD_ROOT) as it:
                    names = sorted(e.name for e in it if e.is_dir())
            except OSError:
                names = []
        return names

    def run_of_sizing(sizing: str) -> Optional[str]:
        if sizing in latest:
            return latest[sizing]
        prefix = f"warp-{PurePosixPath(sizing).stem}-"
        best: Optional[tuple[str, str]] = None
        for name in record_dirs():
            tail = _STAMP_TAIL.search(name)
            if tail is None or not (name.startswith(prefix) or name.startswith("ask-")):
                continue
            if name not in run_sizing:
                data = _read_json(root, f"{_RECORD_ROOT}/{name}/{_RUN_FILE}") or {}
                run_sizing[name] = _norm_rel(data.get("sizing_rel"))
            if run_sizing[name] == sizing and (best is None or tail.group(0) > best[0]):
                best = (tail.group(0), name)
        latest[sizing] = best[1] if best else None
        return latest[sizing]

    for rel in wanted:
        if rel.startswith("docs/delivery/") and rel.endswith(".md") and _delivery_depth_ok(rel):
            run_id: Optional[str] = PurePosixPath(rel).stem
            if not (_safe_run_id(run_id) and (root / _RECORD_ROOT / run_id).is_dir()):
                continue
        else:
            sizing = _sizing_of_artifact(root, rel)
            run_id = run_of_sizing(sizing) if sizing else None
            if run_id is None:
                continue
        if run_id not in candidates:
            candidates[run_id] = set(candidate_paths(root, run_id).paths())
        if rel in candidates[run_id]:
            out[rel] = run_id
    return out


def _prompt_files(root: Path, artifacts: RunArtifacts) -> list[str]:
    """Every file under a ``prompts/`` dir of a record dir of ``artifacts``, sorted; includes
    ones ``artifacts.paths()`` already holds so an ignored one is named in ``ignored_excluded``."""
    out: list[str] = []
    for rec in artifacts.record_dirs:
        stack = [f"{rec}/{PROMPTS_DIR}"]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(root / cur) as it:
                    for entry in it:
                        rel = f"{cur}/{entry.name}"
                        if entry.is_file():
                            out.append(rel)
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(rel)
            except OSError:
                continue
    return sorted(out)


def ignored_probe(worktree_root: Path, artifacts: RunArtifacts) -> list[str]:
    """The paths a caller asks git about before ``landable``: every candidate plus the record dirs'
    ``prompts/`` files, so ``Landable.ignored_excluded`` can name the ignored ones."""
    return sorted({*artifacts.paths(), *_prompt_files(Path(worktree_root), artifacts)})


def is_run_state(path: str) -> bool:
    """True when ``path`` is under the warp record root: local run state, gitignored and never committed."""
    rel = _norm_rel(str(path))
    return rel is not None and rel.startswith(_RECORD_ROOT + "/")


def split_run_state(paths: Iterable[str]) -> tuple[list[str], list[str]]:
    """``(landable, run_state)`` halves of ``paths``, order kept."""
    keep: list[str] = []
    state: list[str] = []
    for p in paths:
        (state if is_run_state(p) else keep).append(p)
    return keep, state


EVIDENCE_ROOT = _home_rel("run-evidence")
OUTCOME_FILE = "outcome.json"


def outcome_rel(run_id: str) -> str:
    """Where a new tracked cross-box summary of a run goes:
    ``state/run-evidence/<YYYY-MM>/<run_id>/outcome.json``, flat for an undated run id."""
    return write_rel(EVIDENCE_ROOT, f"{run_id}/{OUTCOME_FILE}")


def outcome_locate(worktree_root: Path, run_id: str) -> str:
    """Repo-relative path of ``outcome.json`` inside the run's evidence folder, wherever that folder
    sits now (flat, month or moved); the ``outcome_rel`` form when there is no folder."""
    return f"{locate(str(worktree_root), f'{EVIDENCE_ROOT}/{run_id}')}/{OUTCOME_FILE}"


CLOSURE_FINISHED = "finished"
CLOSURE_PARTIAL = "partial"


def closure_verdict(worktree_root: Path, sizing_rel: Optional[str], ledger_verdict: object = None) -> dict:
    """The closure of a landing: ``{verdict, open_rows, not_met_items, ledger_met_open_rows, register, ledger}``.

    ``verdict`` is ``partial`` while any register row of ``sizing_rel`` still blocks ``sizing.ship``
    (open, partial, unruled deferred/waived, met but unwired) or any ``ledger_verdict`` item is
    ``not_met``, or the sizing is named but unreadable; ``finished`` otherwise. ``register`` and
    ``ledger`` map row/item id to status at the call. ``ledger_met_open_rows`` names a ledger-met
    item whose register row still blocks. Reads the one sizing file; no spawn, never raises."""
    from coordinator_core.ops import requirement_register as rr

    register: dict = {}
    open_rows: list = []
    error: Optional[str] = None
    if isinstance(sizing_rel, str) and sizing_rel:
        text = _read_text(Path(worktree_root), sizing_rel)
        reg = rr.read_register(text) if text else None
        if text is None:
            error = f"sizing unreadable: {sizing_rel}"
        for row in (reg.rows if reg is not None else []):
            rid = str(row.get(rr.ROW_ID))
            register[rid] = str(row.get(rr.ROW_STATUS))
            reason = rr._row_block(row)
            if reason:
                open_rows.append({"id": rid, "status": register[rid], "reason": reason})
    items = ledger_verdict.get("items") if isinstance(ledger_verdict, dict) else None
    ledger = {
        str(i["id"]): str(i.get("status"))
        for i in (items if isinstance(items, list) else []) if isinstance(i, dict) and i.get("id") is not None
    }
    not_met = [i for i, s in ledger.items() if s == "not_met"]
    blocking = {r["id"] for r in open_rows}
    out: dict = {
        "verdict": CLOSURE_PARTIAL if (open_rows or not_met or error) else CLOSURE_FINISHED,
        "open_rows": open_rows,
        "not_met_items": not_met,
        "ledger_met_open_rows": [i for i, s in ledger.items() if s == "met" and i in blocking],
        "register": register,
        "ledger": ledger,
    }
    if error:
        out["error"] = error
    return out


def write_tracked_outcome(
    worktree_root: Path, run_id: str, state: str, *, ledger_verdict: object = None,
    cited_sizing: Optional[str] = None, **extra: object,
) -> Optional[str]:
    """Write the run's tracked ``outcome.json`` (``run_id``, ``state``, sizing and plan pointers read
    from the local record dir, plus ``extra``) and return its repo-relative path; ``None`` when
    ``run_id`` is not a safe name or the write fails. One small file per run, never a copy of the run dir.
    A ``landed`` outcome also carries ``closure`` (``closure_verdict`` over the run's sizing, ``cited_sizing``
    overriding the record's, and ``ledger_verdict`` or the record's own), so it never reads finished
    while a row is owed."""
    if not _safe_run_id(run_id):
        return None
    root = Path(worktree_root)
    local = _read_json(root, f"{_RECORD_ROOT}/{run_id}/run-outcome.json") or {}
    run = _read_json(root, f"{_RECORD_ROOT}/{run_id}/{_RUN_FILE}") or {}
    body = {"run_id": run_id, "state": state}
    sizing_rel = run.get("sizing_rel")
    for fallback in ("halted.json", "manifest.json"):
        if isinstance(sizing_rel, str) and sizing_rel:
            break
        sizing_rel = (_read_json(root, f"{_RECORD_ROOT}/{run_id}/{fallback}") or {}).get("sizing_rel")
    sizing_rel = cited_sizing or sizing_rel
    if isinstance(sizing_rel, str) and sizing_rel:
        body["sizing_rel"] = sizing_rel
    for key in ("plan_path", "landed_chunks", "incomplete_chunks", "ledger_verdict"):
        if key in local:
            body[key] = local[key]
    if state == "landed":
        body["closure"] = closure_verdict(
            root, sizing_rel if isinstance(sizing_rel, str) else None, ledger_verdict if ledger_verdict is not None else local.get("ledger_verdict"),
        )
    body.update({k: v for k, v in extra.items() if v is not None})
    rel = outcome_locate(root, run_id)
    target = root / rel
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8")
        if target.is_file() and target.read_bytes() == payload:
            return rel
        tmp = target.with_name(target.name + f".{os.getpid()}.tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, target)
    except OSError:
        return None
    return rel


def read_tracked_outcome(worktree_root: Path, run_id: str) -> dict:
    """The run's tracked ``outcome.json``, ``{}`` when absent, unreadable or ``run_id`` unsafe."""
    if not _safe_run_id(run_id):
        return {}
    return _read_json(Path(worktree_root), outcome_locate(worktree_root, run_id)) or {}


def rewrite_closure(
    worktree_root: Path, run_id: str, sizing_rel: Optional[str], ledger_verdict: object,
) -> tuple:
    """``(closure, changed_rel)`` after the commit's register write-backs and ship leg: rewrite the run's
    tracked ``outcome.json`` with the closure read off the register as it now stands, so a landing
    that left a row open or an item ``not_met`` records ``partial`` where the pre-commit write could
    only see the register before its write-backs. ``changed_rel`` is the outcome path when its bytes
    changed (it rides the follow-up commit), else None; ``(None, None)`` when no outcome is written.
    Never raises: the product commit stands."""
    try:
        target = worktree_root / outcome_locate(worktree_root, run_id)
        before = target.read_bytes() if target.is_file() else None
        rel = write_tracked_outcome(
            worktree_root, run_id, "landed", ledger_verdict=ledger_verdict, cited_sizing=sizing_rel,
        )
        if rel is None:
            return None, None
        closure = read_tracked_outcome(worktree_root, run_id).get("closure")
        after = target.read_bytes() if target.is_file() else None
        return (closure if isinstance(closure, dict) else None), (rel if after != before else None)
    except Exception:  # noqa: BLE001 -- the closure is a record; the product commit stands
        return None, None


def exclude_run_state(land: Landable) -> Landable:
    """``land`` without run-state paths (tracked legacy run dirs that still show as changed); each
    one moves to ``ignored_excluded``, so a dropped run record is named, never silent."""
    present, state_present = split_run_state(land.present)
    deleted, state_deleted = split_run_state(land.deleted)
    if not (state_present or state_deleted):
        return land
    return replace(
        land,
        present=tuple(present),
        deleted=tuple(deleted),
        withheld={p: r for p, r in land.withheld.items() if not is_run_state(p)},
        ignored_excluded=tuple(sorted({*land.ignored_excluded, *state_present, *state_deleted})),
    )


def landable(
    worktree_root: Path,
    artifacts: RunArtifacts,
    changed: Iterable[str],
    ignored: Iterable[str],
    *,
    session_id: Optional[str],
    prenormalized: bool = False,
) -> Landable:
    """Split the changed, un-ignored candidates into present files and tracked deletions, and
    withhold peer-held paths and docs-stage paths this session does not claim. Ignored candidates
    and ignored ``prompts/`` files are named in ``ignored_excluded``, never dropped silently.
    ``prenormalized`` means ``changed`` and ``ignored`` are already sets of posix-separated paths."""
    root = Path(worktree_root)
    changed_set: set[str]
    ignored_set: set[str]
    if prenormalized and isinstance(changed, set) and isinstance(ignored, set):
        changed_set, ignored_set = changed, ignored
    else:
        changed_set = {str(p).replace("\\", "/") for p in changed}
        ignored_set = {str(p).replace("\\", "/") for p in ignored}
    cands = [p for p in artifacts.paths() if p in changed_set and p not in ignored_set and not _is_scratch(p)]
    ignored_excluded = tuple(sorted(
        p for p in {*artifacts.paths(), *(_prompt_files(root, artifacts) if ignored_set else ())}
        if p in ignored_set and not _is_scratch(p)
    ))
    withheld: dict[str, str] = {}
    contest_unknown = False

    if session_id and cands:
        from coordinator_core.session import scope

        contested = scope.contested_by_live_peers(list(cands), session_id, cwd=str(root))
        if contested is None:
            contest_unknown = True
        else:
            for path in cands:
                if contested.get(path):
                    withheld[path] = "peer-held"

    docs = [p for p in cands if artifacts.class_of(p) == "docs-stage" and p not in withheld]
    if docs:
        claimed: set[str] = set()
        if session_id:
            from coordinator_core.session import scope

            claimed = {str(c).replace("\\", "/") for c in scope.own_path_claims_in_process(session_id, str(root))}
        for path in docs:
            if path not in claimed:
                withheld[path] = "not-claimed"

    kept = [p for p in cands if p not in withheld]
    present = [p for p in kept if (root / p).is_file()]
    gone = [p for p in kept if p not in present]
    deleted: list[str] = []
    if gone:
        from coordinator_core.git.commit import partition_declared_deletions

        split = partition_declared_deletions(root, gone)
        if split is not None:
            deleted = list(split[0])
    return Landable(
        present=tuple(present),
        deleted=tuple(deleted),
        withheld=withheld,
        contest_unknown=contest_unknown,
        ignored_excluded=ignored_excluded,
    )


def record_dir_residue(root: Path, run_id: str) -> list[str]:
    """Changed and untracked, non-ignored repo-relative paths under ``run_id``'s record dir, from
    one ``git status`` spawn. ``[]`` for an ignored or absent dir, an unsafe run id, or a git
    failure (the caller cannot distinguish the last from clean: it never blocks on this)."""
    if not _safe_run_id(run_id):
        return []
    from coordinator_core.git.run import run_git

    record_dir = f"{_RECORD_ROOT}/{run_id}"
    result = run_git(
        [
            "-C", str(root), "--no-optional-locks", "status", "--porcelain=v1", "-z",
            "--no-renames", "--untracked-files=all", "--", f":(literal){record_dir}/",
        ],
        binary=True,
    )
    if not result.ok:
        return []
    out: list[str] = []
    for raw in result.stdout_bytes.split(b"\0"):
        if len(raw) < 4:
            continue
        out.append(raw[3:].decode("utf-8", "surrogateescape").replace("\\", "/"))
    return sorted(out)


def residue(
    artifacts: RunArtifacts,
    still_changed: Iterable[str],
    landed: Iterable[str],
    withheld: Mapping[str, str],
    foreign: Iterable[str] = (),
) -> dict[str, str]:
    """Candidates still changed after the caller's commits that were neither landed nor withheld,
    as ``path -> class``. ``foreign`` paths (another run's claim, a live peer's hold) are never
    this run's residue."""
    cands = set(artifacts.paths())
    done = {str(p).replace("\\", "/") for p in landed} | set(withheld) | {
        str(p).replace("\\", "/") for p in foreign
    }
    out: dict[str, str] = {}
    for raw in still_changed:
        path = str(raw).replace("\\", "/")
        if path in cands and path not in done and not is_run_state(path):
            out[path] = artifacts.class_of(path) or ""
    return dict(sorted(out.items()))
