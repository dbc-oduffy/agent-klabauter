"""Checkpoint own-hunk staging: the blobs that carry only the checkpointing run's hunks of a path.

A checkpoint commit names its plan in a `Checkpoint-Plan:` line. `checkpoint_run_id` resolves the
live run of the committing session that works that plan; `checkpoint_own_blobs` then splits each
listed path with the same attribution `land_run` uses (`run_hunk_claims.own_hunks`) and returns
`supplied_blobs` for `commit_paths`. Zero git spawns; every unknown withholds, nothing raises.
"""

from __future__ import annotations

import dataclasses
import functools
import re
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

if TYPE_CHECKING:
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import Hunk

_RUN_ID_TRAILER = re.compile(r"^Checkpoint-Run-Id:([^\r\n]*)", re.M)


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


def _sizing_plan(root: Path, sizing_rel: object) -> str:
    import yaml

    if not isinstance(sizing_rel, str) or not sizing_rel:
        return ""
    try:
        sizing = yaml.safe_load((root / sizing_rel).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    plan = sizing.get("plan") if isinstance(sizing, dict) else None
    return _norm(plan) if isinstance(plan, str) else ""


def _receipt_plan(root: Path, script_path: object) -> str:
    """The plan a plan-route emit recorded in `<script>.emitted.json` (`plan_relpath`), "" when the
    script has no readable receipt or it names no plan. One small file read, no spawn."""
    import json

    if not isinstance(script_path, str) or not script_path:
        return ""
    try:
        receipt = json.loads(Path(f"{root / script_path}.emitted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    plan = receipt.get("plan_relpath") if isinstance(receipt, dict) else None
    return _norm(plan) if isinstance(plan, str) else ""


def _plan_roots(root: Path) -> list[Path]:
    """`root` first, then the main worktree when `root` is a linked checkout of it: the run's sizing,
    emit receipt and record dir are minted there, and a linked checkout's tree lacks the untracked
    ones. `[root]` when `root` is the main worktree or no common dir resolves."""
    roots = [root]
    try:
        from coordinator_core.lifecycle import main_worktree_root
        from coordinator_core.ops.dispatch_emit.run_token import _common_dir

        common = _common_dir(root)
        main = main_worktree_root(common) if common is not None else None
        if main is not None and main.resolve() != root.resolve():
            roots.append(main)
    except Exception:  # noqa: BLE001 -- no main worktree to fall back to
        pass
    return roots


def _record_plan(root: Path, record: dict) -> str:
    """The plan a live run works: its bound sizing's plan, else (a plan re-emit binds no sizing) the
    plan its emission receipt names. Each source is read from `root`, then from the main worktree."""
    from coordinator_core.ops import warp_run_deliverable

    for base in _plan_roots(root):
        sizing_rel = record.get("sizing_rel") or warp_run_deliverable.record_sizing_rel(base, record["run_id"])
        plan = _sizing_plan(base, sizing_rel) or _receipt_plan(base, record.get("script_path"))
        if plan:
            return plan
    return ""


def _message_plan(message: str) -> str:
    from coordinator_core.git.checkpoint_guard import _PLAN_RE

    m = _PLAN_RE.search(message or "")
    return m.group("v") if m else ""


UNRESOLVED_PREFIX = "run unresolved: "
_LISTED_CANDIDATES = 10


@dataclasses.dataclass(frozen=True)
class RunResolution:
    """`run_id` is the one live run that owns the checkpoint, else None with `condition` naming the first
    filter that left no record, `candidates` the run ids that remained before it, and `reason` the
    printable sentence (`UNRESOLVED_PREFIX`, the condition, the candidates; "" when resolved)."""

    run_id: Optional[str]
    condition: str = ""
    candidates: tuple[str, ...] = ()
    reason: str = ""


def _unresolved(condition: str, candidates: Sequence[str] = ()) -> RunResolution:
    ids = tuple(candidates)
    if not ids:
        named = "none"
    else:
        named = ", ".join(ids[:_LISTED_CANDIDATES])
        if len(ids) > _LISTED_CANDIDATES:
            named += f" (and {len(ids) - _LISTED_CANDIDATES} more, {len(ids)} in all)"
    return RunResolution(None, condition, ids, f"{UNRESOLVED_PREFIX}{condition}; candidate runs: {named}")


def resolve_checkpoint_run(root: Path, message: str, session_id: Optional[str]) -> RunResolution:
    """The one live run of `session_id` whose sizing's plan is the message's `Checkpoint-Plan:`, or the
    first condition that left none. The filters apply in this order: no session id; message names no
    plan; malformed or repeated `Checkpoint-Run-Id`; no live run record in this repo; none owned by this
    session; none with the requested run id; all halted since their token was minted; none works the
    plan; several match; records unreadable. A token record that does not name its sizing (the
    pre-answer marker, or a bind that did not rewrite it) falls back to the sizing its record-dir
    `run.json` names, then to the plan its emission receipt names. Never raises; zero git spawns."""
    try:
        if not session_id:
            return _unresolved("no session id for the committing session")
        plan = _message_plan(message)
        if not plan:
            return _unresolved("the message names no Checkpoint-Plan")
        requested = [value.strip() for value in _RUN_ID_TRAILER.findall(message)]
        if len(requested) > 1 or requested == [""]:
            return _unresolved("the message carries a malformed or repeated Checkpoint-Run-Id")
        from coordinator_core.git.checkpoint_guard import checkpoint_plan_matches
        from coordinator_core.ops.dispatch_emit import run_token

        root = Path(root)
        live = list(run_token.live_records(root))
        if not live:
            return _unresolved("no live run record in this repo")
        mine = [r for r in live if r.get("session_id") == session_id]
        if not mine:
            return _unresolved("no live run is owned by this session", [r["run_id"] for r in live])
        if requested:
            asked = [r for r in mine if r["run_id"] == requested[0]]
            if not asked:
                return _unresolved(
                    f"none of this session's live runs is the requested Checkpoint-Run-Id {requested[0]}",
                    [r["run_id"] for r in mine],
                )
            mine = asked
        roots = _plan_roots(root)
        running = [r for r in mine if not any(run_token._predates_halt(base, r) for base in roots)]
        if not running:
            return _unresolved("every live run of this session halted after its token was minted",
                               [r["run_id"] for r in mine])
        plans = {r["run_id"]: _record_plan(root, r) for r in running}
        found = [r["run_id"] for r in running if plans[r["run_id"]] and checkpoint_plan_matches(plan, plans[r["run_id"]])]
        if not found:
            own = "; ".join(f"{r['run_id']} works {plans[r['run_id']] or 'unknown'}" for r in running[:_LISTED_CANDIDATES])
            return _unresolved(f"no live run of this session works the Checkpoint-Plan {plan} ({own})",
                               [r["run_id"] for r in running])
        if len(found) > 1:
            return _unresolved("several live runs of this session work the Checkpoint-Plan; none is picked", found)
        return RunResolution(found[0])
    except Exception as exc:  # noqa: BLE001 -- unresolvable: the caller withholds
        return _unresolved(f"the run records could not be read ({type(exc).__name__})")


def checkpoint_run_id(root: Path, message: str, session_id: Optional[str]) -> Optional[str]:
    """The run id of the one live run of `session_id` whose sizing's plan is the message's
    `Checkpoint-Plan:`; None when the message names no plan, the session is unknown, or zero or
    several runs match (`resolve_checkpoint_run` says which). A run that halted after minting its
    token is not live."""
    return resolve_checkpoint_run(root, message, session_id).run_id


def _is_test_path(path: str) -> bool:
    parts = _norm(path).split("/")
    name = parts[-1]
    return (
        any(p in ("tests", "test", "__tests__") for p in parts[:-1])
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js"))
    )


def tests_of_withheld_code(
    root: Path, message: str, paths: Sequence[str], withheld: Sequence[str],
) -> list[str]:
    """The `paths` that are test files of a checkpoint row whose non-test write is in `withheld`:
    a row lands whole or its tests wait with its withheld code. Rows come from the message subject,
    their `writes` from the `Checkpoint-Plan:` spine. Zero git spawns; an unreadable plan returns
    `[]`. Never raises."""
    try:
        from coordinator_core.git.checkpoint_guard import checkpoint_row_ids
        from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

        plan, ids = _message_plan(message), set(checkpoint_row_ids((message or "").split("\n", 1)[0]))
        if not plan or not ids or not withheld:
            return []
        rows = getattr(load_rows_memo((Path(root) / plan).read_text(encoding="utf-8")), "rows", None) or []
        held, present = {_norm(p) for p in withheld}, {_norm(p) for p in paths}
        extra: set[str] = set()
        for row in rows:
            writes = row.get("writes") if isinstance(row, dict) else None
            if str(row.get("id") if isinstance(row, dict) else "") not in ids or not isinstance(writes, list):
                continue
            norm = [_norm(w) for w in writes if isinstance(w, str)]
            if any(w in held and not _is_test_path(w) for w in norm):
                extra.update(w for w in norm if _is_test_path(w) and w in present and w not in held)
        return sorted(extra)
    except Exception:  # noqa: BLE001 -- unreadable plan: nothing extra is withheld
        return []


def _names_withheld(source: str, held_modules: dict[str, str], held_paths: set[str]) -> Optional[str]:
    """The withheld path `source` imports (`import m`, `from m import x`, `from parent import leaf`,
    absolute only) or names as a string literal (the path, or a dotted `module[.attr]`), else None."""
    import ast

    from coordinator_core.authoring_leaks import import_closure

    nodes = import_closure.shared_nodes(source)
    if nodes is None:
        return None
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for mod in (node.module, *(f"{node.module}.{a.name}" for a in node.names)):
                if mod in held_modules:
                    return f"imports {mod}, withheld {held_modules[mod]}"
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name in held_modules:
                    return f"imports {a.name}, withheld {held_modules[a.name]}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 300:
            lit = _norm(node.value)
            if lit in held_paths:
                return f"names {lit}, withheld"
            mod = lit
            while mod:
                if mod in held_modules:
                    return f"names {lit}, withheld {held_modules[mod]}"
                mod, _, _ = mod.rpartition(".")
    return None


def _module_candidates(path: str) -> list[str]:
    """Every dotted name a consumer may import the `.py` at `path` under: its full module path and
    each suffix of at least 2 parts (one per possible import root), longest first. A single-part
    module is only its full path."""
    mod = path[:-3].replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    parts = mod.split(".")
    return [".".join(parts[i:]) for i in range(max(len(parts) - 1, 1))]


def _unparsed(source: Optional[str]) -> bool:
    """True when `source` is present but is not valid Python."""
    from coordinator_core.authoring_leaks import import_closure

    return source is not None and import_closure.parse_shared(source) is None


def _imports_module(source: str, module: str) -> bool:
    """True when `source` imports dotted `module` by `import m`, `from m import x` or `from parent import leaf`."""
    import ast

    from coordinator_core.authoring_leaks import import_closure
    from coordinator_core.authoring_leaks.module_attrs import statements

    tree = import_closure.parse_shared(source)
    if tree is None:
        return False
    parent, _, leaf = module.rpartition(".")
    for node in statements(tree):
        if isinstance(node, ast.ImportFrom) and not node.level:
            if node.module == module or (node.module == parent and any(a.name == leaf for a in node.names)):
                return True
        elif isinstance(node, ast.Import) and any(a.name == module for a in node.names):
            return True
    return False


def tests_exercising_withheld_code(
    root: Path, paths: Sequence[str], withheld: Sequence[str], blobs: Optional[dict] = None,
) -> dict[str, str]:
    """`{path: why}` for each test file in `paths` (staged or untracked) that imports a `.py` in
    `withheld` or names a withheld path as a string literal. A withheld test is itself a withheld
    path for the next pass, so the result is a fixpoint. A path's text is its `blobs` entry when
    supplied, else the worktree file. In-process ast read, zero git spawns; never raises, and an
    unreadable or unparsable test judges nothing."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object

        root = Path(root)
        blobs = {_norm(k): v for k, v in (blobs or {}).items()}
        held = {_norm(p) for p in withheld}
        tests = [_norm(p) for p in paths if _is_test_path(p) and _norm(p) not in held]
        if not tests or not (held or blobs):
            return {}
        common = resolve_git_common_dir(root)

        def text(path: str) -> Optional[str]:
            try:
                if path in blobs:
                    got = read_object(common, blobs[path])
                    return got[1].decode("utf-8", "replace") if got else None
                return (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None

        sources = {p: text(p) for p in tests if p.endswith(".py")}
        found: dict[str, str] = {}
        for prod in sorted(blobs):
            if not prod.endswith(".py") or _is_test_path(prod) or prod in held:
                continue
            try:
                live = (root / prod).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            names, params = _new_definitions(live, text(prod))
            if not names and not params:
                continue
            for path, src in sources.items():
                if path in found or not src:
                    continue
                why = next(
                    (w for m in _module_candidates(prod) if (w := uses_new_definition(src, m, names, params))),
                    None,
                )
                if why:
                    found[path] = f"{why}, defined only in the withheld hunks of {prod}"
                    held.add(path)
        grew = bool(held)
        while grew:
            grew = False
            modules = {m: p for p in held if p.endswith(".py") for m in _module_candidates(p)}
            for path, src in sources.items():
                if path in found or not src:
                    continue
                why = _names_withheld(src, modules, held)
                if why:
                    found[path] = why
                    held.add(path)
                    grew = True
        return found
    except Exception:  # noqa: BLE001 -- unjudgeable: nothing extra is withheld
        return {}


@functools.lru_cache(maxsize=32)
def _definitions(source: Optional[str]) -> tuple[set[str], dict[str, set[str]]]:
    """`(top-level def/class names, {function name: parameter names})` of `source`; empty when it
    is absent or does not parse. Memoised on the text: the result is shared, never mutate it."""
    import ast

    from coordinator_core.authoring_leaks import import_closure
    from coordinator_core.authoring_leaks.module_attrs import statements

    tree = import_closure.parse_shared(source) if source else None
    if tree is None:
        return set(), {}
    names: set[str] = set()
    params: dict[str, set[str]] = {}
    for node in statements(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            params.setdefault(node.name, set()).update(
                x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]
            )
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__":
                    a = item.args
                    params.setdefault(node.name, set()).update(
                        x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]
                    )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names, params


def _new_definitions(live: Optional[str], head: Optional[str]) -> tuple[set[str], dict[str, set[str]]]:
    """Names and per-function parameters present in `live` and absent from `head`."""
    live_names, live_params = _definitions(live)
    head_names, head_params = _definitions(head)
    new_params = {
        fn: ps - head_params.get(fn, set()) for fn, ps in live_params.items()
        if ps - head_params.get(fn, set())
    }
    return live_names - head_names, new_params


@functools.lru_cache(maxsize=32)
def _scan_source(source: str) -> Optional[tuple]:
    """`(nodes in walk order, import nodes in walk order, attribute names, bare names, {(callee, keyword)})` of
    `source`, or None when it does not parse. Memoised on the text: one consumer is judged against many producers.
    Read-only; never mutate."""
    import ast

    from coordinator_core.authoring_leaks import import_closure

    nodes = import_closure.shared_nodes(source)
    if nodes is None:
        return None
    imports: list = []
    attrs: set = set()
    names: set = set()
    call_kws: set = set()
    for node in nodes:
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            imports.append(node)
        elif isinstance(node, ast.Attribute):
            attrs.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Call) and node.keywords:
            fn = node.func
            callee = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            call_kws.update((callee or "", kw.arg) for kw in node.keywords if kw.arg)
    return nodes, imports, attrs, names, call_kws


def uses_new_definition(
    source: str, module: str, new_names: set[str], new_params: dict[str, set[str]],
    package: Optional[str] = None, star: bool = False,
) -> Optional[str]:
    """What `source` uses from `module`'s new definitions, or None. A consumer must import `module`
    (dotted) by `import m`, `from m import x` or `from parent import leaf`. A relative import
    (`from . import leaf`, `from .leaf import x`) resolves against `package`, the dotted package of
    the consumer; with `package=None` it is not resolved, so such a consumer is not held. An
    attribute or keyword match is by name alone, so an unrelated same-named attribute over-holds
    (the safe side). `star=True` also judges a bare name use in a `from module import *` consumer."""
    import ast

    # An absolute import of `module` spells its leaf, a relative one (`package` given) need not; non-ASCII text is
    # parsed, identifiers are NFKC-folded.
    if package is None and source.isascii() and module.rpartition(".")[2] not in source:
        return None
    scan = _scan_source(source)
    if scan is None:
        return None
    nodes, import_nodes, attrs, names, call_kws = scan
    parent, _, leaf = module.rpartition(".")
    pkg_parts = package.split(".") if package else []
    imported = False
    starred = False
    for node in import_nodes:
        if isinstance(node, ast.ImportFrom):
            from_module = node.module
            if node.level:
                keep = len(pkg_parts) - (node.level - 1)
                if package is None or keep < 0 or (keep == 0 and not node.module):
                    continue
                from_module = ".".join([*pkg_parts[:keep], *([node.module] if node.module else [])])
            if from_module == module:
                imported = True
                starred = starred or any(a.name == "*" for a in node.names)
                for alias in node.names:
                    if alias.name in new_names:
                        return f"imports {module}.{alias.name}"
            elif from_module == parent and any(a.name == leaf for a in node.names):
                imported = True
        elif isinstance(node, ast.Import) and any(a.name == module for a in node.names):
            imported = True
    if not imported:
        return None
    if not (
        attrs & new_names
        or (star and starred and names & new_names)
        or any(kw in new_params.get(callee, ()) for callee, kw in call_kws)
    ):
        return None
    for node in nodes:
        if isinstance(node, ast.Attribute) and node.attr in new_names:
            return f"uses {module}.{node.attr}"
        if star and starred and isinstance(node, ast.Name) and node.id in new_names:
            return f"uses {module}.{node.id} via import *"
        if isinstance(node, ast.Call):
            fn = node.func
            callee = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            fresh = new_params.get(callee or "", set())
            for kw in node.keywords:
                if kw.arg and kw.arg in fresh:
                    return f"calls {callee}(..., {kw.arg}=...)"
    return None


def consumers_of_withheld_definitions(
    root: Path, paths: Sequence[str], withheld: Sequence[str], blobs: Optional[dict] = None,
) -> dict[str, str]:
    """`{path: why}` for each staged `.py` in `paths` that imports a withheld `.py` and uses a
    name or keyword that exists only in that withheld path's worktree content (absent from HEAD).
    A withheld consumer is itself a producer for the next pass, so the result is a fixpoint. Reads
    objects in-process, zero git spawns; never raises, and an unreadable path judges nothing."""
    try:
        from coordinator_core.git import call_io_scope
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_blobs, head_sha

        root = Path(root)
        common = resolve_git_common_dir(root)
        blobs = {_norm(k): v for k, v in (blobs or {}).items()}
        held = {_norm(p) for p in withheld if _norm(p).endswith(".py")}
        staged = [_norm(p) for p in paths if _norm(p).endswith(".py") and _norm(p) not in held]
        if not held or not staged:
            return {}

        # A blob id names its content, so its text and HEAD entry hold for the scope; worktree files are re-read.
        def text(blob: Optional[str]) -> Optional[str]:
            def read() -> Optional[str]:
                got = read_object(common, blob) if blob else None
                return got[1].decode("utf-8", "replace") if got else None

            return call_io_scope.memo("withheld-consumer-blob", f"{common}\0{blob}", read)

        wanted = sorted(held | set(staged))
        if call_io_scope.scope_open():
            entries: dict = call_io_scope.memo("withheld-consumer-heads", f"{root}\0{head_sha(root)}", dict)
            unread = [p for p in wanted if p not in entries]
            if unread:
                got = head_blobs(root, unread)
                entries.update({p: got.get(p) for p in unread})
            heads = {p: entries[p] for p in wanted if entries[p] is not None}
        else:
            heads = head_blobs(root, wanted)

        def live(path: str) -> Optional[str]:
            try:
                return (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None

        def producer(path: str) -> tuple[set[str], dict[str, set[str]]]:
            return _new_definitions(live(path), text(heads[path][1]) if path in heads else None)

        sources = {
            p: (text(blobs[p]) if p in blobs else live(p)) for p in staged
        }
        found: dict[str, str] = {}
        grew = True
        while grew:
            grew = False
            for prod in sorted(held):
                if _unparsed(live(prod)):
                    for path in staged:
                        src = sources.get(path)
                        if path in found or not src:
                            continue
                        hit = next((m for m in _module_candidates(prod) if _imports_module(src, m)), None)
                        if hit:
                            found[path] = f"imports {hit}, whose withheld producer {prod} does not parse"
                            held.add(path)
                            grew = True
                    continue
                names, params = producer(prod)
                if not names and not params:
                    continue
                for path in staged:
                    src = sources.get(path)
                    if path in found or not src:
                        continue
                    why = next(
                        (w for m in _module_candidates(prod)
                         if (w := uses_new_definition(src, m, names, params))),
                        None,
                    )
                    if why:
                        found[path] = f"{why}, defined only in withheld {prod}"
                        held.add(path)
                        grew = True
        return found
    except Exception:  # noqa: BLE001 -- unjudgeable: nothing extra is withheld
        return {}


NO_PRINT_REASON = "no write-time print of this run: the run's own write of this path was not recorded"


def _hunk_label(hunk: Hunk) -> str:
    return f"@@ -{hunk.old_start},{hunk.old_len} @@"


def _nonrun_reason(nonrun: Sequence[Hunk]) -> str:
    labels = [f"{_hunk_label(h)} (line {h.old_start})" for h in nonrun]
    return "hunk a non-run edit wrote after this run's last recorded write: " + ", ".join(labels)


def _withheld_reason(split: object, hunks: Sequence[Hunk]) -> str:
    overlapping = getattr(split, "overlapping", None) or {}
    unattributed = getattr(split, "unattributed", None) or []
    if overlapping:
        held = [f"{h} of run {run}" for run, hs in overlapping.items() for h in map(_hunk_label, hs)]
        return "hunk overlaps a peer run's: " + ", ".join(held)
    if unattributed:
        return "hunk no run baseline attributes to this run: " + ", ".join(map(_hunk_label, unattributed))
    nonrun = getattr(split, "nonrun", None) or []
    if nonrun:
        return _nonrun_reason(nonrun)
    return "no hunk is this run's: " + ", ".join(map(_hunk_label, hunks))


HEAD_EQUAL_REASON = "the run's own hunks reduce this path to HEAD's bytes while the worktree differs: its other hunks are not this run's"


def withhold_head_equal(
    root: Path, blobs: dict[str, str], reasons: Optional[dict[str, str]] = None,
) -> tuple[dict[str, str], list[str]]:
    """`(blobs, withheld)`: `blobs` without each path whose supplied blob is HEAD's own blob (it
    would reach the per-path delta pass as "already match HEAD" while the worktree differs), and
    those paths, each named in `reasons`. Never raises; an unreadable HEAD tree withholds nothing."""
    try:
        from coordinator_core.git.git_state import head_blobs

        head = head_blobs(Path(root), list(blobs))
        same = sorted(p for p, sha in blobs.items() if p in head and head[p][1] == sha)
    except Exception:  # noqa: BLE001 -- unreadable HEAD: the delta pass judges
        return dict(blobs), []
    for path in same:
        if reasons is not None:
            reasons[path] = HEAD_EQUAL_REASON
    return {p: s for p, s in blobs.items() if p not in same}, same


def _apply_peer_recorded(
    root: Path, run_id: str, paths: Sequence[str], blobs: dict[str, str], withheld: list[str],
    why: dict[str, str],
) -> None:
    """For each `paths` entry the write-print split calls wholly the run's own, `checkpoint_candidates`
    judges the same bytes by what runs recorded: a hunk a named peer run recorded is left out of the
    path's blob (it stays dirty in the worktree), and a path whose every hunk lacks the run's record
    while a peer's is named is withheld naming lines and owner. A hunk owned by `unknown` changes
    nothing: write-print attribution stands. Never raises; an unwritable blob withholds."""
    if not paths:
        return
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import write_object
        from coordinator_core.ops.dispatch_emit.own_hunk_candidate import UNKNOWN_OWNER
        from coordinator_core.ops.dispatch_emit.terminal_commit_checkpoints import checkpoint_candidates
    except ImportError:  # candidate reader not landed with this module: write-print attribution stands
        return

    def named(entries: object) -> list[dict]:
        return [e for e in entries or [] if isinstance(e, dict) and e.get("owner") not in (None, UNKNOWN_OWNER)]

    for path, res in checkpoint_candidates(root, run_id, paths).items():
        if "refused" in res:
            peers = named(res.get("foreign"))
            if peers:
                withheld.append(path)
                why[path] = "hunk a peer run recorded: " + ", ".join(
                    f"lines {e['lines']} of run {e['owner']}" for e in peers
                )
        elif named(res.get("excluded")):
            try:
                blobs[path] = write_object(resolve_git_common_dir(root), b"blob", res["bytes"])
            except OSError:
                withheld.append(path)
                why[path] = "candidate blob unwritable"


def _green_declared_or_adopted(root: Path, run_id: str, unprinted: Sequence[str]) -> frozenset[str]:
    """The `unprinted` paths the run declares (manifest `review_declared_paths`, leg-footprint `writes`) or
    adopted, when its recorded `test-leg.json` is green; empty otherwise. Reads the run record dir, never
    the sidecar dir. Never raises."""
    if not unprinted:
        return frozenset()
    try:
        from coordinator_core.ops.dispatch_emit import adopted_draft, landing_integrity
        from coordinator_core.ops.dispatch_emit import run_write_set as rws
        from coordinator_core.ops.dispatch_emit.ask_contract import LEG_FOOTPRINT_FILE, record_dir

        if not landing_integrity._test_leg_green(root, run_id):
            return frozenset()
        base = record_dir(root, run_id)
        manifest = rws._json_object(base / "manifest.json") or {}
        footprint = rws._json_object(base / LEG_FOOTPRINT_FILE) or {}
        owned = {_norm(p) for p in (*rws._str_list(manifest.get("review_declared_paths")),
                                    *rws._str_list(footprint.get("writes")))}
        owned |= {_norm(p) for p in adopted_draft.adopted_paths(root, run_id)}
        return frozenset(p for p in unprinted if p in owned)
    except Exception:  # noqa: BLE001 -- unknown ownership: the checkpoint withholds
        return frozenset()


def _carried_prior_draft(
    root: Path, run_id: str, message: str, unprinted: Sequence[str], *, named_declarer_suffices: bool = False,
) -> frozenset[str]:
    """The `unprinted` paths that are this checkpoint's carried prior draft: every plan row declaring the
    path in `writes` is a row the message names (the `own_leftover` rule of `dirty_write_set`), and no
    other run's record names it (`co_tenant_owner.peer_hunk_runs`). Plan-row ownership, not run lineage.
    `named_declarer_suffices` relaxes the first test to: at least one named row declares the path, other
    rows may too. Empty on any unreadable input; never raises."""
    if not unprinted:
        return frozenset()
    try:
        from coordinator_core.git.checkpoint_guard import checkpoint_row_ids
        from coordinator_core.ops.dispatch_emit import co_tenant_owner
        from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

        plan = _message_plan(message)
        ids = set(checkpoint_row_ids((message or "").split("\n", 1)[0]))
        if not plan or not ids:
            return frozenset()
        rows = getattr(load_rows_memo((Path(root) / plan).read_text(encoding="utf-8")), "rows", None) or []
        owners: dict[str, set[str]] = {}
        for row in rows:
            writes = row.get("writes") if isinstance(row, dict) else None
            if not isinstance(writes, list):
                continue
            for w in writes:
                if isinstance(w, str):
                    owners.setdefault(_norm(w), set()).add(str(row.get("id")))
        return frozenset(
            p for p in unprinted
            if owners.get(_norm(p))
            and (owners[_norm(p)] & ids if named_declarer_suffices else owners[_norm(p)] <= ids)
            and not co_tenant_owner.peer_hunk_runs(root, p, exclude_run_id=run_id)
        )
    except Exception:  # noqa: BLE001 -- unknown ownership: the checkpoint withholds
        return frozenset()


def _hold_and_split_catalogs(
    root: Path, run_id: str, wanted: Sequence[str], blobs: dict[str, str], withheld: list[str], why: dict[str, str],
) -> list[str]:
    """The `wanted` paths left for hunk attribution. A path the run's lineage withholds goes to `withheld`;
    a generated op catalog that differs from HEAD goes to `blobs` as HEAD plus the run's own entries, or to
    `withheld` when it holds none or cannot be split. Each withheld path gets its reason in `why`."""
    from coordinator_core.ops.dispatch_emit import run_withhold

    held = run_withhold.read(run_withhold.lineage_dirs(root, run_id))
    for path in wanted:
        if path in held:
            withheld.append(path)
            why[path] = held[path]
    rest = [p for p in wanted if p not in held]

    from coordinator_core.contract.landing_render import GENERATED

    catalogs = [p for p in dict.fromkeys(rest) if p in GENERATED]
    if not catalogs:
        return rest

    from coordinator_core.contract import catalog_entry_split as ces
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    head, tree = ces.load_images(root)
    dirty = [p for p in catalogs if head.get(p) != tree.get(p)]
    for path in dirty:
        try:
            image = ces.own_image(root, run_id, path, head, tree)
        except ces.CatalogUnsplittable as exc:
            withheld.append(path)
            why[path] = str(exc)
            continue
        if image["bytes"] == head[path]:
            withheld.append(path)
            why[path] = "no catalog entry is this run's: " + ", ".join(
                f"{e['op']} of {e['owner']}" for e in image["excluded"]
            )
            continue
        blobs[path] = git_objects.write_object(resolve_git_common_dir(root), b"blob", image["bytes"])
    return [p for p in rest if p not in dirty]


def checkpoint_own_blobs(
    root: Path, run_id: Optional[str], paths: Sequence[str], message: str = "",
    reasons: Optional[dict[str, str]] = None, *, later_own_edits: bool = False, unresolved: str = "",
) -> tuple[dict[str, str], list[str]]:
    """`(supplied_blobs, withheld)`: `{path: blob sha}` for each tracked path whose worktree carries
    foreign hunks beside the run's own (the blob is HEAD plus the own hunks only), and the paths
    held whole off the commit. A path absent from HEAD that the run wrote (a write-time print) is
    supplied as its whole worktree blob; a path absent from HEAD with no print, and a tracked path
    equal to HEAD, appear in neither. A path wholly the run's own by write-print appears in neither
    unless `checkpoint_candidates` names a peer-recorded hunk in it (blob without that hunk, or
    withheld). A new file whose worktree read is refused is withheld. A diffed path the run has no write-time
    print for (`run_write_prints`) is withheld whole and named: its hunks cannot be told from a peer's, unless a chunk credited for the
    run declares the path (an earlier pass wrote it; claims alone attribute it). `message` supplies the
    `Checkpoint-Plan:` value that scopes the peer-hold read. A `reasons` dict, when given, receives
    `{path: why}` for each withheld path, naming the foreign hunk where one is known. `later_own_edits`
    (a verification overlay, never a commit) keeps a hunk only the run's baseline delta explains, which
    the worktree changed after the run's last write-print and no peer's delta or hold names, as the
    run's own: a path no peer holds takes the worktree bytes whole. Never raises;
    unknown (no run, unreadable diff, unattributed or overlapping hunk) withholds."""
    root = Path(root)
    why = reasons if reasons is not None else {}
    wanted = [_norm(p) for p in paths]
    blobs: dict[str, str] = {}
    withheld: list[str] = []
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import (
            family_credit, halted_hunk_attribution, kept_work, own_hunk_stage, peer_hunk_gate, run_credit,
            run_hunk_claims, run_write_prints,
        )

        if run_id:
            wanted = _hold_and_split_catalogs(root, run_id, wanted, blobs, withheld, why)

        diffs, unreadable = own_hunk_stage.read_diff_each(root, wanted)
        for path in unreadable:
            withheld.append(path)
            why[path] = "diff unreadable"
        wanted = [p for p in wanted if p not in unreadable]
        pending = [p for p in wanted if p in diffs and diffs[p].hunks]
        undiffed = [p for p in dict.fromkeys(wanted) if p not in diffs or not diffs[p].hunks]
        in_head = head_blobs(root, undiffed) if undiffed else {}
        absent = [p for p in undiffed if p not in in_head]
        if not pending and not (absent and run_id):
            return blobs, sorted(set(withheld))
        if not run_id:
            why.update({p: unresolved or f"{UNRESOLVED_PREFIX}no live run of this session works the Checkpoint-Plan" for p in pending})
            return blobs, sorted(set(pending) | set(withheld))
        prints = run_write_prints.read(root, run_id) or {}
        for path in absent:
            if path in prints:
                try:
                    data = b"".join(own_hunk_stage._worktree_lines(root, path))
                except own_hunk_stage.OwnHunkRefused:
                    withheld.append(path)
                    why[path] = "new file unreadable"
                    continue
                blobs[path] = git_objects.write_object(resolve_git_common_dir(root), b"blob", data)
        if not pending:
            return blobs, sorted(set(withheld))
        unprinted = [p for p in dict.fromkeys(pending) if p not in prints]
        credited = run_credit.credited_writes(root, run_id) if unprinted else frozenset()
        prior_draft: frozenset[str] = frozenset()
        if unprinted:
            credited = credited | _green_declared_or_adopted(root, run_id, [p for p in unprinted if p not in credited])
            prior_draft = _carried_prior_draft(root, run_id, message, [p for p in unprinted if p not in credited])
            credited = credited | prior_draft
        uncredited = [p for p in unprinted if p not in credited]
        family, family_why = family_credit.credit(root, run_id, uncredited, message) if uncredited else (frozenset(), {})
        credited = credited | family
        for path in [p for p in uncredited if p not in family]:
            withheld.append(path)
            why[path] = (
                (
                    family_why[path]
                    if family_why[path].startswith(family_credit.AUTHORED_FALSE)
                    else f"family-stage failure: {family_why[path]}"
                )
                if path in family_why
                else NO_PRINT_REASON
            )
        pending = [p for p in pending if p in prints or p in credited]
        if not pending:
            return blobs, sorted(set(withheld))
        pairs = peer_hunk_gate.co_declared_peer_holds(
            root, run_id, pending, pending, own_plan=_message_plan(message) or None,
        )
        holders: dict[str, dict[str, bool]] = {}
        for path, sibling in pairs:
            holders.setdefault(_norm(path), {})[sibling] = True
        lineage = run_hunk_claims.lineage_holders(root, run_id)  # an earlier attempt's delta is the run's own
        whole: list[str] = []
        adopted_whole: frozenset[str] = frozenset()
        printed_draft: frozenset[str] = frozenset()
        if any(p in prints for p in pending) and halted_hunk_attribution._baseline(root, run_id) is None:
            # A run with no manifest baseline calls every hunk unattributed: a printed path whose worktree
            # still equals its print lands by the same plan-row rule as an unprinted one.
            current = [p for p in dict.fromkeys(pending) if p in prints and prints[p] and kept_work.fingerprint(root, p) == prints[p]]
            printed_draft = _carried_prior_draft(root, run_id, message, current, named_declarer_suffices=True)
        if unprinted or printed_draft:
            from coordinator_core.ops.dispatch_emit import adopted_draft

            adopted_whole = (frozenset(_norm(p) for p in adopted_draft.adopted_paths(root, run_id)) & credited) | prior_draft | printed_draft
        for path in dict.fromkeys(pending):
            diff = diffs[path]
            hunks = list(diff.hunks)
            if path in adopted_whole and not holders.get(path):
                whole.append(path)
                continue
            split = run_hunk_claims.own_hunks(
                root, run_id, path, hunks, {**lineage, **holders.get(path, {})},
            )
            own = list(split.own)
            if later_own_edits and split.nonrun and not split.overlapping and not split.unattributed:
                own = sorted([*own, *split.nonrun], key=lambda h: (h.old_start, h.new_start))
            if split.overlapping or split.unattributed or not own:
                withheld.append(path)
                why[path] = _withheld_reason(split, hunks)
            elif len(own) != len(hunks):
                if split.nonrun and not later_own_edits:
                    why[path] = _nonrun_reason(split.nonrun)
                blobs[path] = own_hunk_stage.own_blob(root, path, diff.head_bytes, own)
            else:
                whole.append(path)
        _apply_peer_recorded(root, run_id, whole, blobs, withheld, why)
    except Exception:  # noqa: BLE001 -- unknown holds
        unsettled = {*wanted, *blobs}
        why.update({p: "attribution read failed" for p in unsettled if p not in why})
        return {}, sorted(unsettled | set(withheld))
    return blobs, sorted(set(withheld))
