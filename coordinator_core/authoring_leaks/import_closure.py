"""import_closure detector: a committed .py may not import what HEAD will lack after the commit.

Post-commit presence of a path = it is a gate path present in the worktree, or it is in HEAD and
not a gate path absent from the worktree (a deletion in the commit). First-party = a top-level
module or package resolving against the repo root, the importer's own directory, or `src/`
(post-commit or in the worktree), or a namespace package whose imported module file resolves there;
everything else is skipped. A target is parsed only when it is in the commit, or when the worktree differs from HEAD
(then HEAD's bytes are what the commit leaves behind); an unchanged target is assumed to satisfy
its names. A committed file is parsed only when an added line looks like an import, or reads
`alias.name` through an import alias of a first-party module that is in the commit or differs from
HEAD, so an ordinary commit pays no `ast.parse`. That attribute arm refuses a read whose name only
the uncommitted worktree target binds (a caller landing without its callee); a name bound nowhere is
not a landing hazard and is not reported. A syntax error in a committed file is the author's to fix:
no finding.

Zero spawns. Wholly absent targets (in neither HEAD nor the worktree) are not findings: generated
or compiled modules would false-refuse.
"""

from __future__ import annotations

import ast
import functools
import re
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from coordinator_core.authoring_leaks import HeadView, LeakFinding, added_lines, normalize_path, run_owner
from coordinator_core.authoring_leaks.module_attrs import AttrRef, attribute_refs, module_aliases, walk_nodes
from coordinator_core.git import call_io_scope
from coordinator_core.pyimports import (
    ImportRecord, collect_imports, import_test_is_type_checking, module_name_for_file, resolve_relative_module,
)

LandedText = Callable[[str], Optional[str]]

NAME = "import_closure"
KIND = "import_closure"

# Import statements, plus bare `name,` and `)` lines that edit a parenthesised import.
_IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\b|import\s+\S|[A-Za-z_][\w.]*\s*(?:as\s+\w+\s*)?,\s*(?:#.*)?$|\)\s*(?:#.*)?$)")


def candidates(gate_paths: Sequence[str]) -> Iterable[str]:
    """Gate `.py` paths: their HEAD text feeds the added-line prefilter."""
    return [p for p in gate_paths if p.endswith(".py")]


_ROOT_ONLY: Tuple[str, ...] = ("",)


def module_files(module: str, prefixes: Sequence[str] = _ROOT_ONLY) -> List[str]:
    """Candidate repo-relative files (`m.py`, `m/__init__.py`) of dotted `module` under each import-root prefix."""
    base = module.replace(".", "/")
    return [f for p in prefixes for f in (f"{p}{base}.py", f"{p}{base}/__init__.py")]


def prefixes(rel: str) -> Tuple[str, ...]:
    """Import roots for an absolute import in `rel`: repo root, the importer's own directory, `src/`."""
    out: List[str] = [""]
    here = rel.rpartition("/")[0]
    if here:
        out.append(here + "/")
    if here != "src" and not here.startswith("src/"):
        out.append("src/")
    return tuple(out)


_StatKey = Optional[Tuple[int, int]]

_SCOPE_READS: ContextVar[Optional[Tuple[float, Dict[Path, Tuple[_StatKey, Optional[str]]]]]] = ContextVar(
    "import_closure_scope_reads", default=None
)


def _check_pass(leg: str) -> None:
    """Charge the land_deadline once for a whole detect/residue pass; a no-op outside a scope."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    land_deadline.check(leg)


def _read_text(path: Path) -> Optional[str]:
    """Text of `path`, None when unreadable. Under an active land_run deadline each path is read once per scope
    while its (st_mtime_ns, st_size) is unchanged and re-read after a change (the memo is keyed by the deadline value,
    so a new scope starts empty); with no deadline it reads straight through. Trap: a rewrite that keeps both mtime_ns
    and size is served stale. Never checks the deadline: the detect/residue entry checks charge the pass."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    deadline = land_deadline._DEADLINE.get()
    memo: Optional[Dict[Path, Tuple[_StatKey, Optional[str]]]] = None
    key: _StatKey = None
    if deadline is not None:
        held = _SCOPE_READS.get()
        if held is None or held[0] != deadline:
            held = (deadline, {})
            _SCOPE_READS.set(held)
        memo = held[1]
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        hit = memo.get(path)
        if hit is not None and hit[0] == key:
            return hit[1]
    try:
        text: Optional[str] = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    if memo is not None:
        memo[path] = (key, text)
    return text


def read_text(path: Path) -> Optional[str]:
    """UTF-8 text of `path`, None when unreadable. Trap: `_read_text` stays the instrumented name (land_deadline leg, outside tests patch it); this delegates."""
    return _read_text(path)


_DETECT_PARSES: ContextVar[Optional[Dict[str, Tuple[Optional[ast.Module], Optional[str]]]]] = ContextVar(
    "import_closure_detect_parses", default=None
)


def _parse_source(text: str) -> Tuple[Optional[ast.Module], Optional[str]]:
    try:
        return ast.parse(text), None
    except (SyntaxError, ValueError) as exc:
        return None, f"{getattr(exc, 'lineno', 0) or 0}: syntax error: {exc}"


_parse_recent = functools.lru_cache(maxsize=8)(_parse_source)


def parse_result(text: str) -> Tuple[Optional[ast.Module], Optional[str]]:
    """`(tree, None)`, or `(None, "<line>: syntax error: <message>")`. One parse per distinct text inside a
    `call_io_scope`, so every closure pass shares it, or inside one `detect` call; outside both, the last 8 texts.
    The tree is read-only."""
    if call_io_scope.scope_open():
        return call_io_scope.memo("py-parse", text, lambda: _parse_source(text))
    held = _DETECT_PARSES.get()
    if held is None:
        return _parse_recent(text)
    if text not in held:
        held[text] = _parse_source(text)
    return held[text]


def parse_shared(text: str) -> Optional[ast.Module]:
    """The tree of `parse_result(text)`; None when `text` does not parse. Read-only."""
    return parse_result(text)[0]


def shared_nodes(text: str) -> Optional[list]:
    """Every node of `parse_shared(text)` in `ast.walk` order, once per text inside a `call_io_scope`; None when
    it does not parse. The list is shared: read-only."""

    def compute() -> Optional[list]:
        tree = parse_shared(text)
        return None if tree is None else walk_nodes(tree)

    return call_io_scope.memo("py-nodes", text, compute)


_STMT_LISTS = frozenset(("body", "orelse", "finalbody", "handlers", "cases"))


def _import_records(tree: ast.AST) -> List[ImportRecord]:
    """`collect_imports(tree)[0]` without visiting expressions: an import is a statement, so only statement lists
    (body/orelse/finalbody/handlers/cases, in the node's field order) are walked. Same records in the same order; the
    dynamic-import flag is not computed."""
    out: List[ImportRecord] = []
    stack: List[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            out.extend(ImportRecord(a.name, (), 0, node.lineno) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.append(ImportRecord(node.module or "", tuple(a.name for a in node.names), node.level or 0, node.lineno))
        elif isinstance(node, ast.If) and import_test_is_type_checking(node.test):
            stack.extend(reversed(node.orelse))
        else:
            kids: List[ast.AST] = []
            for field in node._fields:
                if field in _STMT_LISTS:
                    found = getattr(node, field, None)
                    if isinstance(found, list):
                        kids.extend(found)
            stack.extend(reversed(kids))
    return out


@functools.lru_cache(maxsize=64)
def _target_bound_names(text: str) -> Optional[Set[str]]:
    """Module-level bound names of `text`; `None` when it star-imports, defines `__getattr__`, or does not parse.

    Memoised on `text`: the returned set is shared, never mutate it.
    """
    tree = parse_shared(text)
    if tree is None:
        return None
    names: Set[str] = set()
    stack: List[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "__getattr__":
                return None
            names.add(node.name)
        elif isinstance(node, ast.Import):
            names.update((a.asname or a.name.split(".")[0]) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name == "*":
                    return None
                names.add(a.asname or a.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
            targets: List[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
                targets = [node.target]
            else:
                targets = [i.optional_vars for i in node.items if i.optional_vars is not None]
            for t in targets:
                names.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
            if isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
                stack.extend(node.body)
                stack.extend(getattr(node, "orelse", []))
        elif isinstance(node, ast.If):
            stack.extend(node.body)
            stack.extend(node.orelse)
        elif isinstance(node, ast.While):
            stack.extend(node.body)
            stack.extend(node.orelse)
        elif isinstance(node, ast.Try):
            stack.extend(node.body)
            stack.extend(node.orelse)
            stack.extend(node.finalbody)
            for h in node.handlers:
                stack.extend(h.body)
    return names


class _Names:
    """Lazy `_target_bound_names(text)`: a column-0 def/class/assignment/import of the name answers
    without `ast.parse`; only a name that line scan does not find pays for the parse."""

    def __init__(self, text: str) -> None:
        self.text = text

    def binds(self, name: str) -> Optional[bool]:
        """True = bound; False = the parse says unbound; None = unknown (star import, `__getattr__`, unparseable)."""
        n = re.escape(name)
        if re.search(
            r"^(?:(?:async[ \t]+)?def|class)[ \t]+%s\b|^%s[ \t]*(?::|=(?!=)|,)"
            r"|^from\b[^\n]*\bimport\b[^\n]*(?<![.\w])%s\b|^import\b[^\n]*(?<![.\w])%s\b" % (n, n, n, n),
            self.text,
            re.MULTILINE,
        ):
            return True
        bound = _target_bound_names(self.text)
        return None if bound is None else name in bound


def _absolute_base(rec: ImportRecord, rel: str) -> Optional[str]:
    if rec.level == 0:
        return rec.module or None
    is_pkg = rel.rsplit("/", 1)[-1] == "__init__.py"
    return resolve_relative_module(rec.module, rec.level, module_name_for_file(rel), is_pkg)


def _needed_paths(records: Iterable[Tuple[str, ImportRecord]]) -> Set[str]:
    needed: Set[str] = set()
    for rel, rec in records:
        base = _absolute_base(rec, rel)
        if not base:
            continue
        pfx = prefixes(rel)
        needed.update(module_files(base.split(".")[0], pfx))
        needed.update(module_files(base, pfx))
        for name in rec.names:
            if name != "*":
                needed.update(module_files(f"{base}.{name}", pfx))
    return needed


class _FileState:
    """What `detect` learned about one gate file from its landed text; valid while that text and the
    gate membership of `deps` are unchanged."""

    __slots__ = ("text", "is_import", "aliases", "alias_files", "records", "refs", "needed", "deps", "key",
                 "check_findings", "attr_findings")

    def __init__(self, text: str, is_import: bool, aliases: Dict[str, frozenset], alias_files: frozenset) -> None:
        self.text = text
        self.is_import = is_import
        self.aliases = aliases
        self.alias_files = alias_files
        self.records: Optional[List[ImportRecord]] = None
        self.refs: Optional[List[AttrRef]] = None
        self.needed: Set[str] = set()
        self.deps: frozenset = alias_files
        self.key: Optional[tuple] = None
        self.check_findings: List[LeakFinding] = []
        self.attr_findings: List[LeakFinding] = []


class DetectCache:
    """State that survives successive `detect` calls over one unchanging tree and one HEAD: stat answers,
    worktree texts, the shared HEAD view, per-file prefilter results and per-file findings.

    Invariant: the caller writes nothing under `root` and passes the same `head` between calls; only the
    gate (and what `landed_text` answers for a path that left it) may differ. A file's findings are reused
    until the gate membership of a path it consulted changes."""

    def __init__(self) -> None:
        self._is_file: Dict[str, bool] = {}
        self._differs: Dict[str, bool] = {}
        self.wt_texts: Dict[str, Optional[str]] = {}
        self.files: Dict[str, _FileState] = {}
        self._view: Optional[HeadView] = None
        self._view_paths: Set[str] = set()

    def is_file(self, root: Path, rel: str) -> bool:
        found = self._is_file.get(rel)
        if found is None:
            found = self._is_file[rel] = (root / rel).is_file()
        return found

    def view_for(self, root: Path, paths: Iterable[str]) -> HeadView:
        """One HEAD view covering every path asked for so far; rebuilt over the union only when `paths` adds one."""
        want = set(paths)
        if self._view is None or not want <= self._view_paths:
            self._view_paths |= want
            self._view = HeadView(root, self._view_paths)
        return self._view

    def differs(self, view: HeadView, rel: str) -> bool:
        found = self._differs.get(rel)
        if found is None:
            found = self._differs[rel] = view.worktree_differs(rel)
        return found


class _Closure:
    def __init__(
        self, root: Path, gate: Set[str], view: HeadView, landed_text: Optional[LandedText] = None,
        cache: Optional[DetectCache] = None,
    ) -> None:
        self.root = root
        self.gate = gate
        self.view = view
        self.landed_text = landed_text
        self._cache = cache
        self._wt_texts: Dict[str, Optional[str]] = cache.wt_texts if cache is not None else {}

    def worktree_text(self, rel: str) -> Optional[str]:
        """Worktree text of ``rel``, read once per closure: one read per declared path, not per imported name."""
        if rel not in self._wt_texts:
            self._wt_texts[rel] = _read_text(self.root / rel)
        return self._wt_texts[rel]

    def worktree_has(self, path: str) -> bool:
        if self.landed_text is not None and path in self.gate:
            return self.landed_text(path) is not None
        if self._cache is not None:
            return self._cache.is_file(self.root, path)
        return (self.root / path).is_file()

    def post_has(self, path: str) -> bool:
        if path in self.gate:
            return self.worktree_has(path)
        return self.view.in_head(path)

    def locate(self, module: str, has, pfx: Sequence[str] = _ROOT_ONLY) -> Optional[str]:
        for cand in module_files(module, pfx):
            if has(cand):
                return cand
        return None

    def first_party(self, top: str, pfx: Sequence[str] = _ROOT_ONLY) -> bool:
        return any(self.post_has(c) or self.worktree_has(c) for c in module_files(top, pfx))

    def first_party_import(self, base: str, rec: ImportRecord, pfx: Sequence[str]) -> bool:
        """Top-level package/module on an import root, or (namespace package) a located module file."""
        if self.first_party(base.split(".")[0], pfx):
            return True
        mods = [base] + [f"{base}.{n}" for n in rec.names if n != "*"]
        return any(self.locate(m, has, pfx) for m in mods for has in (self.post_has, self.worktree_has))

    def post_names(self, target: str, force: bool = False) -> Optional[_Names]:
        """Names `target` binds once the commit lands; `None` = assume satisfied (or unparseable)."""
        if target in self.gate:
            text = self.landed_text(target) if self.landed_text is not None else self.worktree_text(target)
        elif force or self.view.worktree_differs(target):
            text = self.view.head_text(target)
        else:
            return None
        return None if text is None else _Names(text)

    def check(self, rel: str, rec: ImportRecord) -> List[LeakFinding]:
        base = _absolute_base(rec, rel)
        if not base:
            return []
        pfx = prefixes(rel)
        if not self.first_party_import(base, rec, pfx):
            return []
        post_file = self.locate(base, self.post_has, pfx)
        if post_file is None:
            wt_file = self.locate(base, self.worktree_has, pfx)
            head_file = self.locate(base, self.view.in_head, pfx)
            if wt_file and not head_file:
                return [self._finding(rel, rec, base, base, wt_file, "uncommitted in the worktree")]
            if head_file:
                return [self._finding(rel, rec, base, base, head_file, "deleted by this commit")]
            return []
        out: List[LeakFinding] = []
        post_names: Optional[_Names] = None
        loaded = False
        is_package = post_file.endswith("/__init__.py")
        for name in rec.names:
            if name == "*":
                continue
            sub = f"{base}.{name}"
            if is_package and self.locate(sub, self.post_has, pfx):
                continue
            wt_sub = is_package and self.locate(sub, self.worktree_has, pfx)
            if wt_sub:
                # A submodule only the worktree has: the package text decides, even if unchanged.
                names = self.post_names(post_file, force=True)
            else:
                if not loaded:
                    post_names, loaded = self.post_names(post_file), True
                names = post_names
            if names is None or names.binds(name) is not False:
                continue
            wt_bound = False
            if post_file in self.gate:
                wt_bound = False
            else:
                wt_text = self.worktree_text(post_file)
                wt_bound = wt_text is None or _Names(wt_text).binds(name) is not False
            reason = "uncommitted in the worktree" if (wt_sub or wt_bound) else "absent from HEAD"
            out.append(self._finding(rel, rec, name, base, wt_sub or post_file, reason))
        return out

    @staticmethod
    def _finding(rel: str, rec: ImportRecord, name: str, module: str, target: str, reason: str) -> LeakFinding:
        return LeakFinding(rel, rec.lineno, KIND, f"imports {name} from {module}; {target} is {reason}")


def _alias_hits(wt_text: str, rel: str, added: List[Tuple[int, str]]) -> Dict[str, frozenset]:
    """Aliases (and their candidate modules) that an added line reads as `alias.name`."""
    if not added:
        return {}
    aliases = module_aliases(wt_text, rel)
    if not aliases:
        return {}
    pattern = re.compile(r"\b(?:%s)\.\w" % "|".join(re.escape(a) for a in aliases))
    if not any(pattern.search(text) for _, text in added):
        return {}
    return aliases


def _check_attr(closure: _Closure, rel: str, ref: AttrRef) -> Optional[LeakFinding]:
    pfx = prefixes(rel)
    if not closure.first_party(ref.module.split(".")[0], pfx):
        return None
    target = closure.locate(ref.module, closure.post_has, pfx)
    if target is None or target in closure.gate:
        return None
    sub = f"{ref.module}.{ref.name}"
    is_package = target.endswith("/__init__.py")
    if is_package and closure.locate(sub, closure.post_has, pfx):
        return None
    wt_sub = bool(is_package and closure.locate(sub, closure.worktree_has, pfx))
    names = closure.post_names(target, force=wt_sub)
    if names is None or names.binds(ref.name) is not False:
        return None
    if not wt_sub:
        wt_text = closure.worktree_text(target)
        if wt_text is None or _Names(wt_text).binds(ref.name) is not True:
            return None
    where = closure.locate(sub, closure.worktree_has, pfx) if wt_sub else target
    return LeakFinding(rel, ref.lineno, KIND, f"references {ref.name} from {ref.module}; {where} is uncommitted in the worktree")


# Column-0 `def`/`class` heads: a cheap proposal of removed names. `_Closure.check` (ast) decides.
_TOP_DEF = re.compile(r"^(?:async[ \t]+)?def[ \t]+(\w+)|^class[ \t]+(\w+)", re.MULTILINE)


# An import statement's span (parenthesised group and `\` continuation included): the prefilter
# searches only these, so a file that merely mentions a removed word is never parsed.
_IMPORT_STMT = re.compile(r"^[ \t]*(?:from|import)\b(?:[^\n(\\]|\([^)]*\)|\\\n)*", re.MULTILINE)


def _import_text(text: str) -> str:
    return "\n".join(m.group(0) for m in _IMPORT_STMT.finditer(text))


def _top_level_names(text: str) -> Set[str]:
    return {a or b for a, b in _TOP_DEF.findall(text)}


class _ResidueClosure(_Closure):
    """A `_Closure` whose deleted paths are absent whatever the worktree holds, and whose first-party
    test also counts a root HEAD already had (a wholly deleted package is still first party)."""

    def __init__(self, root: Path, gate: Set[str], view: HeadView, landed_text: Optional[LandedText], deleted: Set[str]) -> None:
        super().__init__(root, gate, view, landed_text)
        self.deleted = deleted

    def worktree_has(self, path: str) -> bool:
        return path not in self.deleted and super().worktree_has(path)

    def first_party(self, top: str, pfx: Sequence[str] = _ROOT_ONLY) -> bool:
        return super().first_party(top, pfx) or any(self.view.in_head(c) for c in module_files(top, pfx))


def residue_findings(
    root: Path,
    residue: Sequence[str],
    landing: Sequence[str],
    deleted: Sequence[str],
    *,
    landed_text: Optional[LandedText] = None,
) -> List[LeakFinding]:
    """Findings for every residue or staged .py that imports a first-party module whose file this
    commit deletes, or a top-level def/class this commit removes from a landing module.

    `residue` is the caller-held set of dirty or untracked paths the commit leaves behind; `landing`
    the staged paths; `deleted` the paths the commit removes. Importer text: `landed_text(rel)` (else
    the worktree) for a `landing` path; the worktree for a residue path, plus its HEAD bytes when HEAD
    tracks it, because those are what the commit leaves in HEAD. A clean tracked importer outside both
    sets is not scanned. Zero spawns. Reads no residue file
    when the commit removes no module and no name; never reads a file outside the caller's sets.
    """
    _check_pass("authoring_leaks.import_closure.residue_findings")
    root = Path(root)
    deleted_set = {normalize_path(p) for p in deleted}
    landing_py = sorted({normalize_path(p) for p in landing if p.endswith(".py")} - deleted_set)
    residue_py = sorted({normalize_path(p) for p in residue if p.endswith(".py")} - deleted_set - set(landing_py))
    deleted_py = sorted(p for p in deleted_set if p.endswith(".py"))
    gate = set(landing_py) | deleted_set

    def landed(rel: str) -> Optional[str]:
        return landed_text(rel) if landed_text is not None else _read_text(root / rel)

    deleted_mods: Dict[str, str] = {}
    probe: Set[str] = set(landing_py) | set(deleted_py)
    for rel in deleted_py:
        mod = module_name_for_file(rel)
        if mod:
            probe.add(f"{mod.split('.')[0]}/__init__.py")
            probe.update(module_files(mod))
    if not probe:
        return []
    view = HeadView(root, probe)
    closure = _ResidueClosure(root, gate, view, landed_text, deleted_set)
    for rel in deleted_py:
        mod = module_name_for_file(rel)
        if (
            mod
            and view.in_head(rel)
            and closure.first_party(mod.split(".")[0])
            and closure.locate(mod, closure.post_has) is None
        ):
            deleted_mods[mod] = rel
    removed_names: Dict[str, Set[str]] = {}
    for rel in landing_py:
        head_text = view.head_text(rel)
        new_text = landed(rel) if head_text is not None else None
        mod = module_name_for_file(rel)
        if head_text is None or new_text is None or not mod:
            continue
        gone = _top_level_names(head_text) - _top_level_names(new_text)
        if gone:
            removed_names[mod] = gone
    if not deleted_mods and not removed_names:
        return []

    parent_leaves: Dict[str, Dict[str, str]] = {}
    words: Set[str] = set()
    for mod in deleted_mods:
        parent, _, leaf = mod.rpartition(".")
        words.add(leaf)
        if parent:
            parent_leaves.setdefault(parent, {})[leaf] = mod
    for names in removed_names.values():
        words.update(names)
    prefilter = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(w) for w in sorted(words)))

    importers: List[Tuple[str, str]] = []
    for rel in landing_py:
        text = landed(rel)
        if text is not None:
            importers.append((rel, text))
    residue_view = HeadView(root, residue_py) if residue_py else None
    for rel in residue_py:
        text = _read_text(root / rel)
        if text is not None:
            importers.append((rel, text))
        head_text = residue_view.head_text(rel) if residue_view is not None else None
        if head_text is not None and head_text != text:
            importers.append((rel, head_text))

    findings: Dict[Tuple[str, int, str], LeakFinding] = {}
    kept: List[Tuple[str, ImportRecord]] = []
    for rel, text in importers:
        if not prefilter.search(_import_text(text)):
            continue
        tree = parse_shared(text)
        if tree is None:
            continue
        records, _ = collect_imports(tree)
        for rec in records:
            base = _absolute_base(rec, rel)
            if not base:
                continue
            for name in rec.names:
                mod = parent_leaves.get(base, {}).get(name)
                if mod is not None:
                    f = _Closure._finding(rel, rec, name, base, deleted_mods[mod], "deleted by this commit")
                    findings[(f.path, f.line, f.detail)] = f
            if base in deleted_mods or any(n in removed_names.get(base, ()) for n in rec.names):
                kept.append((rel, rec))
    if kept:
        final = _ResidueClosure(root, gate, HeadView(root, probe | _needed_paths(kept)), landed_text, deleted_set)
        for rel, rec in kept:
            base = _absolute_base(rec, rel)
            for f in final.check(rel, rec):
                if f.detail.endswith("deleted by this commit") and base in deleted_mods:
                    findings[(f.path, f.line, f.detail)] = f
                elif f.detail.endswith("absent from HEAD") and any(
                    f.detail.startswith(f"imports {n} from {base};") for n in removed_names.get(base, ())
                ):
                    findings[(f.path, f.line, f.detail)] = f
    return sorted(findings.values(), key=lambda f: (f.path, f.line, f.detail))


def _file_state(rel: str, wt_text: str, head: HeadView) -> _FileState:
    """A new `_FileState`; its prefilter answer is computed once per (rel, text, HEAD text) inside a
    `call_io_scope`. The `_FileState` itself is never shared: `detect` writes findings onto it."""
    head_text = head.head_text(rel)

    def compute() -> Tuple[bool, Dict[str, frozenset], frozenset]:
        added = added_lines(head_text, wt_text)
        is_import = any(_IMPORT_LINE.match(text) for _, text in added)
        aliases = _alias_hits(wt_text, rel, added)
        pfx = prefixes(rel)
        alias_files = frozenset(f for mods in aliases.values() for mod in mods for f in module_files(mod, pfx))
        return is_import, aliases, alias_files

    held = "-" if head_text is None else "+" + head_text
    key = f"{len(rel)}:{rel}{len(wt_text)}:{wt_text}{held}"
    return _FileState(wt_text, *call_io_scope.memo("import-prefilter", key, compute))


def _records_of(text: str) -> List[ImportRecord]:
    """Import records of `text`, once per text inside a `call_io_scope`. Read-only."""

    def compute() -> List[ImportRecord]:
        tree = parse_shared(text)
        return [] if tree is None else _import_records(tree)

    return call_io_scope.memo("import-records", text, compute)


def _refs_of(text: str, rel: str) -> List[AttrRef]:
    """`attribute_refs` of `text` as `rel`, once per pair inside a `call_io_scope`. Read-only."""

    def compute() -> List[AttrRef]:
        tree = parse_shared(text)
        return [] if tree is None else attribute_refs(tree, rel)

    return call_io_scope.memo(f"attr-refs\0{rel}", text, compute)


def _refresh(rel: str, st: _FileState, is_attr: bool) -> None:
    """Parse `st.text` once and recompute the file's own findings; `st.deps` records every path they consulted."""
    if st.records is None:
        st.records = _records_of(st.text) if st.is_import else []
    if is_attr and st.refs is None:
        st.refs = _refs_of(st.text, rel)
    refs = st.refs if is_attr and st.refs is not None else []
    needed = _needed_paths((rel, rec) for rec in st.records)
    pfx = prefixes(rel)
    for ref in refs:
        needed.update(module_files(ref.module.split(".")[0], pfx))
        needed.update(module_files(ref.module, pfx))
        needed.update(module_files(f"{ref.module}.{ref.name}", pfx))
    st.needed = needed
    st.deps = st.alias_files | needed


def detect(
    root: Path, gate_paths: Sequence[str], head: HeadView, *, landed_text: Optional[LandedText] = None,
    cache: Optional[DetectCache] = None,
) -> List[LeakFinding]:
    """Findings for `gate_paths`. `landed_text(rel)` supplies a gate path's bytes (None = absent) in place of the worktree's.

    `cache` carries work between calls of one caller over an unchanging tree (see `DetectCache`); the findings
    are those a cache-less call returns."""
    token = _DETECT_PARSES.set({})
    try:
        return _detect(root, gate_paths, head, landed_text, cache)
    finally:
        _DETECT_PARSES.reset(token)


def _detect(
    root: Path, gate_paths: Sequence[str], head: HeadView, landed_text: Optional[LandedText],
    cache: Optional[DetectCache],
) -> List[LeakFinding]:
    _check_pass("authoring_leaks.import_closure.detect")
    root = Path(root)
    cache = cache if cache is not None else DetectCache()
    gate = set(gate_paths)
    states: Dict[str, _FileState] = {}
    for rel in sorted(p for p in gate if p.endswith(".py")):
        wt_text = landed_text(rel) if landed_text is not None else _read_text(root / rel)
        if wt_text is None:
            continue
        st = cache.files.get(rel)
        if st is None or st.text != wt_text:
            st = cache.files[rel] = _file_state(rel, wt_text, head)
        states[rel] = st
    if landed_text is None:
        cache.wt_texts.update((rel, st.text) for rel, st in states.items())
    probe = {f for st in states.values() for f in st.alias_files if cache.is_file(root, f)}
    probe_view = cache.view_for(root, probe) if probe else None
    attr_files: Set[str] = set()
    if probe_view is not None:
        for rel, st in states.items():
            if any(f in gate or cache.differs(probe_view, f) for f in st.alias_files if f in probe):
                attr_files.add(rel)
    todo = [rel for rel in sorted(states) if states[rel].is_import or rel in attr_files]
    stale: List[str] = []
    for rel in todo:
        st = states[rel]
        if st.key is None or st.key != (rel in attr_files, frozenset(d for d in st.deps if d in gate)):
            _refresh(rel, st, rel in attr_files)
            st.key = (rel in attr_files, frozenset(d for d in st.deps if d in gate))
            stale.append(rel)
    if stale:
        needed: Set[str] = set()
        for rel in stale:
            needed |= states[rel].needed
        closure = _Closure(root, gate, cache.view_for(root, needed | probe), landed_text, cache)
        for rel in stale:
            st = states[rel]
            st.check_findings = [f for rec in st.records or () for f in closure.check(rel, rec)]
            st.attr_findings = [
                f for ref in (st.refs if rel in attr_files and st.refs else ())
                for f in (_check_attr(closure, rel, ref),) if f is not None
            ]
    findings: List[LeakFinding] = [f for rel in todo for f in states[rel].check_findings]
    findings.extend(f for rel in todo for f in states[rel].attr_findings)
    return _annotate_owners(root, findings)


_UNCOMMITTED_TARGET = re.compile(r"; (\S+) is uncommitted in the worktree$")


def _annotate_owners(root: Path, findings: List[LeakFinding]) -> List[LeakFinding]:
    """Suffix `; owned by live run <id>` on findings whose uncommitted target another live run claims."""
    targets: Dict[int, str] = {}
    for i, f in enumerate(findings):
        m = _UNCOMMITTED_TARGET.search(f.detail)
        if m:
            targets[i] = m.group(1)
    if not targets:
        return findings
    owners = run_owner.owning_runs(root, sorted(set(targets.values())))
    if not owners:
        return findings
    out = list(findings)
    for i, target in targets.items():
        run_id = owners.get(target)
        if run_id:
            f = out[i]
            out[i] = LeakFinding(f.path, f.line, f.kind, f"{f.detail}; owned by live run {run_id}")
    return out


_SYMBOL_TARGET = re.compile(r"; (\S+\.py) is uncommitted in the worktree$")


def withheld_symbol_pairs(root: Path, findings: Iterable[Tuple[str, str]]) -> Dict[str, str]:
    """``{importer: target}`` for ``(path, detail)`` findings whose target ``.py`` is tracked in HEAD and
    modified in the worktree: the landing reads a name only that uncommitted file defines. A wholly
    untracked target and a target another live run owns (detail suffix) are not pairs."""
    found: Dict[str, str] = {}
    for path, detail in findings:
        m = _SYMBOL_TARGET.search(detail or "")
        if path and m:
            found[path] = m.group(1)
    if not found:
        return {}
    view = HeadView(Path(root), set(found.values()))
    return {imp: tgt for imp, tgt in found.items() if view.in_head(tgt)}
