"""Close a halt commit's landing over dependent pairs before it writes.

`close_landing(root, landing, deleted, own, withheld, dirty=None)` returns `(landing, pulled, withheld)`: a
landed product `.py`, its pinning test, and any file defining a symbol a landed file reads (a Python name, or an
identifier an emitted-JS string calls) land together or are withheld together. A partner the run owns, that is
dirty and not withheld, is pulled into the landing; any other partner is never pulled: the dependent is withheld
with a named reason. A run artifact under the record dir that git ignores and HEAD does not track (a force-add)
is never landed. Runs to a fixpoint. Git spawns: `HeadView` reads and, when a record-dir path lands, one
`check-ignore` plus one `ls-tree`; never raises.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

LOST_DEFINITION = "lost-definition"
TEST_WITHOUT_SOURCE = "test-without-source"
LOST_JS_DEFINITION = "lost-js-definition"
CLOSURE_UNJUDGED = "closure-unjudged"
IGNORED_ARTIFACT = "ignored run artifact: a force-add is never landed"
PAIR_SPLIT = "split from its pinned test: the pair lands whole or waits"

_MAX_PASSES = 20
_JS_DEF = re.compile(r"\bfunction\s*\*?\s+(\w+)|\b(?:const|let|var)\s+(\w+)\s*=")
_JS_CALL = re.compile(r"(?<![.\w$])(_?[A-Za-z]\w*)\s*\(")
_JS_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "function", "return", "typeof", "await", "new", "do", "else",
    "try", "throw", "void", "delete", "in", "of", "case", "yield", "async", "with", "instanceof",
})


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


_TEST_DIRS = ("tests", "test", "__tests__")


def _defines_collectable(source: str) -> bool:
    """True when `source` has a top-level `test*` function or `Test*` class (pytest's default collection)
    or cannot be parsed (an unjudgeable file keeps the basename verdict)."""
    from coordinator_core.authoring_leaks import import_closure

    tree = import_closure.parse_shared(source)
    if tree is None:
        return True
    return any(
        (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"))
        or (isinstance(n, ast.ClassDef) and n.name.startswith("Test"))
        for n in tree.body
    )


def is_test_module(root, path: str) -> bool:
    """Whether `path` runs as a test under the repo's collection rules: a `.py` under a `tests/` dir, a
    `conftest.py` or `*_test.py` is; a `test_*.py` elsewhere is only when it defines a collectable test, so a
    product module that merely carries the `test_` prefix is product. A non-Python path, or a `test_*.py` that is
    absent or unreadable, keeps the basename verdict of `checkpoint_hunks._is_test_path`."""
    from coordinator_core.git.checkpoint_hunks import _is_test_path

    rel = _norm(path)
    parts = rel.split("/")
    name = parts[-1]
    if not name.endswith(".py"):
        return bool(_is_test_path(rel))
    if name == "conftest.py" or name.endswith("_test.py") or any(p in _TEST_DIRS for p in parts[:-1]):
        return True
    if not name.startswith("test_"):
        return False
    text = _read(Path(root), rel)
    return True if text is None else _defines_collectable(text)


def _read(root: Path, rel: str) -> Optional[str]:
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _literal_text(source: Optional[str]) -> Optional[str]:
    """All string-literal content of Python `source` joined by newlines; None when it does not parse."""
    if source is None:
        return None
    from coordinator_core.authoring_leaks import import_closure

    nodes = import_closure.shared_nodes(source)
    if nodes is None:
        return None
    return "\n".join(n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _js_defs(literals: str) -> set:
    return {a or b for a, b in _JS_DEF.findall(literals)}


def _js_uses(literals: str) -> set:
    return {m for m in _JS_CALL.findall(literals) if m not in _JS_KEYWORDS} - _js_defs(literals)


def _partners(root, path: str) -> list:
    """Own-pair partners of `path` by name: the tests of a source, or the source of a test."""
    parent, _, name = path.rpartition("/")
    if not name.endswith(".py"):
        return []
    if is_test_module(root, path):
        if not name.startswith("test_"):
            return []
        src = name[len("test_"):]
        up = parent.rpartition("/")[0] if parent.rpartition("/")[2] == "tests" else None
        dirs = [parent] + ([up] if up is not None else [])
        return [f"{d}/{src}" if d else src for d in dirs]
    dirs = [parent, f"{parent}/tests" if parent else "tests"]
    return [f"{d}/test_{name}" if d else f"test_{name}" for d in dirs]


class _State:
    def __init__(self, root: Path, landing, own: set, dirty: set, withheld: dict) -> None:
        self.root = root
        self.landing = [_norm(p) for p in landing]
        self.own = own
        self.dirty = dirty
        self.withheld = withheld
        self.pulled: list = []

    def free(self, path: str) -> bool:
        """An own, dirty, present, not-withheld path the landing does not yet hold."""
        return (
            path in self.own and path in self.dirty and path not in self.withheld
            and path not in self.landing and (self.root / path).is_file()
        )

    def pull(self, path: str) -> bool:
        if not self.free(path):
            return False
        self.landing.append(path)
        self.pulled.append(path)
        return True

    def withhold(self, path: str, reason: str) -> bool:
        if path in self.landing and path not in self.withheld:
            self.landing.remove(path)
            self.withheld[path] = reason
            return True
        return False

    def pull_or_withhold(self, user: str, target: str, reason: str) -> bool:
        return self.pull(target) if self.free(target) else self.withhold(user, reason)


def _pair_step(st: _State) -> bool:
    changed = False
    for p in list(st.landing):
        for q in _partners(st.root, p):
            if q in st.landing or q == p:
                continue
            if st.pull(q):
                changed = True
            elif q in st.own and q in st.dirty and q in st.withheld and not is_test_module(st.root, p):
                changed |= st.withhold(p, PAIR_SPLIT)
    return changed


def _python_step(st: _State, deleted: Sequence[str]) -> bool:
    from coordinator_core.ops.dispatch_emit import land_deadline
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    py = [p for p in st.landing if p.endswith(".py")]
    if not py:
        return False
    found = li.import_closure_findings(st.root, py, list(deleted))
    land_deadline.mark("halt_landed_closure.lost_definitions")
    if any(not f.path for f in found):
        return any([st.withhold(p, CLOSURE_UNJUDGED) for p in py])
    changed = False
    for imp, tgt in sorted(li.lost_definition_pairs(st.root, found, st.landing).items()):
        if imp in st.landing:
            reason = TEST_WITHOUT_SOURCE if is_test_module(st.root, imp) else LOST_DEFINITION
            changed |= st.pull_or_withhold(imp, tgt, reason)
    return changed


def _js_step(st: _State, deleted: Sequence[str]) -> bool:
    from coordinator_core.authoring_leaks import HeadView

    uses: dict = {}
    unjudged: list = []
    for p in st.landing:
        if not p.endswith(".py") or is_test_module(st.root, p):
            continue
        literals = _literal_text(_read(st.root, p))
        if literals is None:
            unjudged.append(p)
        elif "(" in literals:
            found = _js_uses(literals)
            if found:
                uses[p] = found
    changed = any([st.withhold(p, CLOSURE_UNJUDGED) for p in unjudged])
    if not uses:
        return changed
    wanted = set().union(*uses.values())
    pool = sorted(
        d for d in st.dirty
        if d.endswith(".py") and d not in st.landing and not is_test_module(st.root, d) and (st.root / d).is_file()
    )
    texts: dict = {}
    for d in pool:
        text = _read(st.root, d)
        if text is not None and any(w in text for w in wanted):
            texts[d] = text
    pool = sorted(texts)
    head = HeadView(st.root, pool) if pool else None
    definers: dict = {}
    for d in pool:
        now = _js_defs(_literal_text(texts[d]) or "")
        before = _js_defs(_literal_text(head.head_text(d)) or "") if head is not None else set()
        for ident in (now - before) & wanted:
            definers.setdefault(ident, []).append(d)
    for user, idents in sorted(uses.items()):
        for ident in sorted(idents):
            for definer in definers.get(ident, ()):
                if user in st.landing:
                    changed |= st.pull_or_withhold(user, definer, LOST_JS_DEFINITION)
    return changed


def _git_lines(root: Path, args: list, stdin: str) -> Optional[list]:
    try:
        done = subprocess.run(
            ["git", *args], cwd=str(root), input=stdin, capture_output=True, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode not in (0, 1):
        return None
    return [_norm(ln) for ln in done.stdout.split("\0") if ln]


def _ignored_step(st: _State) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    prefix = _norm(str(RECORD_DIR_ROOT)).rstrip("/") + "/"
    cand = [p for p in st.landing if p.startswith(prefix)]
    if not cand:
        return False
    ignored = _git_lines(st.root, ["check-ignore", "--no-index", "-z", "--stdin"], "\0".join(cand))
    if ignored is None:
        return any([st.withhold(p, CLOSURE_UNJUDGED) for p in cand])
    hits = [p for p in ignored if p in st.landing]
    if not hits:
        return False
    tracked = _git_lines(st.root, ["ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *hits], "")
    if tracked is None:
        return any([st.withhold(p, CLOSURE_UNJUDGED) for p in hits])
    return any([st.withhold(p, IGNORED_ARTIFACT) for p in hits if p not in set(tracked)])


def _over_step(st: _State, own: Sequence[str]) -> bool:
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

    fresh = ohc.close_over(st.root, sorted(st.landing), sorted(st.withheld), own_sources=own)
    return any([st.withhold(_norm(p), why) for p, why in sorted(fresh.items())])


def close_landing(
    root, landing: Iterable[str], deleted: Sequence[str], own: Iterable[str], withheld: Optional[dict] = None,
    *, dirty: Optional[Iterable[str]] = None,
) -> tuple:
    """`(landing, pulled, withheld)`: `landing` closed over product/test pairs, Python name pairs and
    emitted-JS identifier pairs; `pulled` the own paths added; `withheld` the input mapping plus
    `{path: reason}` for each landed path that left. `landing` keeps its input type (list or set).
    `own` is the run's own paths; `dirty` (default `own`) the caller's existing status read of dirty
    tracked paths, the pool of out-of-landing definers. A partner outside `own` is never pulled.
    A stage that cannot judge withholds its dependents `closure-unjudged`; never raises."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    def marked(leg: str, step: Callable[[], bool]) -> Callable[[], bool]:
        def run() -> bool:
            land_deadline.mark(leg)
            return step()

        return run

    out_withheld = dict(withheld or {})
    as_set = isinstance(landing, (set, frozenset))
    original = list(landing)
    try:
        own_set = {_norm(p) for p in own}
        dirty_set = {_norm(p) for p in dirty} if dirty is not None else set(own_set)
        st = _State(Path(root), landing, own_set, dirty_set, out_withheld)
        deleted_l = [_norm(p) for p in deleted]
        for _ in range(_MAX_PASSES):
            moved = False
            for step in (
                lambda: _pair_step(st), lambda: _python_step(st, deleted_l),
                marked("halt_landed_closure.js_step", lambda: _js_step(st, deleted_l)), lambda: _ignored_step(st),
                marked("halt_landed_closure.over_step", lambda: _over_step(st, sorted(own_set))),
            ):
                try:
                    moved |= step()
                except Exception:  # noqa: BLE001 -- unjudgeable stage: withhold its dependents
                    for p in [p for p in st.landing if p.endswith(".py")]:
                        st.withhold(p, CLOSURE_UNJUDGED)
            if not moved:
                break
        result = set(st.landing) if as_set else st.landing
        return result, list(st.pulled), out_withheld
    except Exception:  # noqa: BLE001 -- never raises: inputs unchanged, every landed .py unjudged
        for p in original:
            if str(p).endswith(".py") and p not in out_withheld:
                out_withheld[p] = CLOSURE_UNJUDGED
        kept = [p for p in original if p not in out_withheld]
        return (set(kept) if as_set else kept), [], out_withheld
