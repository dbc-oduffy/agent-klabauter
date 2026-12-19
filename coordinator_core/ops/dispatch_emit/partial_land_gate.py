"""Partial-land gate: a landing that commits fewer than all of a path's measured hunks must not commit code that
calls a def or class, or reads a module-level name, which only a withheld hunk of the same file supplies. The check
is static and in-process (ast over the landed blob and the run's full worktree file; no subprocess, no tree
export). A withheld hunk the run itself owns is landed with the rest (`adopt`, named `dependent_hunks_landed`); a
hunk a halted peer holds refuses the land with `PARTIAL_DEPENDENT`, naming the peer and the symbol."""

from __future__ import annotations

import ast
import builtins
from pathlib import Path
from typing import Callable, Collection, Mapping, Optional

PARTIAL_DEPENDENT = "partial-land-dependent-hunk"
_SHOWN = 10
_NO_SIG = None


def is_partial(halted_clear: Mapping, own_withheld: Collection[str]) -> bool:
    """True when some committed path carries fewer than all of the run's measured hunks: a `halted_clear` entry
    `(hunks, holder, partial)` whose `partial` is set, or a path in `own_withheld` (own path whose settled blob
    differs from its measured blob; see `own_withheld_paths`)."""
    return bool(own_withheld) or any(bool(entry[2]) for entry in halted_clear.values())


def _reference_blob(measured: Optional[Mapping], path: str, worktree_blob: Callable[[str], Optional[str]]) -> Optional[str]:
    blobs = measured.get("blobs") if isinstance(measured, Mapping) and not measured.get("unreadable") else None
    ref = blobs.get(path) if isinstance(blobs, Mapping) else None
    return ref if isinstance(ref, str) else worktree_blob(path)


def own_withheld_paths(
    settled_blobs: Optional[Mapping], measured: Optional[Mapping], worktree_blob: Callable[[str], Optional[str]],
) -> list:
    """Paths whose settled blob differs from the bytes the run measured (the measured-rev blob, else the worktree
    blob when the record is absent, unreadable or silent on the path); a hunk of the tree is then left out."""
    out = []
    for p, settled in (settled_blobs or {}).items():
        ref = _reference_blob(measured, p, worktree_blob)
        if ref is not None and ref != settled:
            out.append(p)
    return sorted(out)


def worktree_is_run_bytes(
    measured: Optional[Mapping], path: str, worktree_blob: Callable[[str], Optional[str]],
) -> bool:
    """True when the worktree file is exactly the bytes the run measured, so landing it whole lands only the run's
    own hunks; False when another edit sits in the file since."""
    ref = _reference_blob(measured, path, worktree_blob)
    return ref is not None and ref == worktree_blob(path)


class _Sig:
    """Parameter shape of a def or a class constructor."""

    def __init__(self, args: ast.arguments, drop_first: bool) -> None:
        pos = [a.arg for a in (*args.posonlyargs, *args.args)]
        required = len(pos) - len(args.defaults)
        if drop_first and pos:
            pos, required = pos[1:], max(required - 1, 0)
        self.pos = pos
        self.required = required
        self.vararg = args.vararg is not None
        self.kwarg = args.kwarg is not None
        self.kwonly = {a.arg for a in args.kwonlyargs}
        self.kwonly_required = {a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None}

    def accepts(self, call: ast.Call) -> bool:
        if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
            return True
        npos = len(call.args)
        if npos > len(self.pos) and not self.vararg:
            return False
        named = set()
        for k in call.keywords:
            if k.arg in self.pos[:npos]:
                return False
            if k.arg not in self.pos and k.arg not in self.kwonly and not self.kwarg:
                return False
            named.add(k.arg)
        if any(p not in named for p in self.pos[npos:self.required]):
            return False
        return self.kwonly_required <= named


class _Module:
    """Module-level bindings of one source: names bound, and the signature of each def or class."""

    def __init__(self, tree: ast.Module) -> None:
        self.bound: set = set()
        self.sigs: dict = {}
        for node in tree.body:
            self._bind(node)

    def _bind(self, node: ast.stmt) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.bound.add(node.name)
            self.sigs[node.name] = _Sig(node.args, drop_first=False)
        elif isinstance(node, ast.ClassDef):
            self.bound.add(node.name)
            init = next(
                (n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__init__"),
                None,
            )
            self.sigs[node.name] = _Sig(init.args, drop_first=True) if init is not None else _NO_SIG
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            self.bound.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                self.bound.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    self._bind(child)
                elif isinstance(child, ast.ExceptHandler):
                    for sub in child.body:
                        self._bind(sub)


def _fn_locals(fn: ast.AST) -> set:
    """Names bound inside one function or lambda (parameters, assignment targets)."""
    args = fn.args
    local = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    local.update(a.arg for a in (args.vararg, args.kwarg) if a is not None)
    local.update(n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    return local


def _module_reads(node: ast.AST, shadow: frozenset = frozenset()):
    """Name reads not shadowed by a binding of an enclosing function: a read of a local is not a module-level read,
    and a local of one function never masks a module-level read in another."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        shadow = shadow | _fn_locals(node)
    elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in shadow:
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _module_reads(child, shadow)


def dependent_symbols(landed_src: str, full_src: str) -> list:
    """Names the landed source needs from the withheld hunks: a module-level name the landed source reads and does
    not bind but the full source binds, and a def or class the landed source calls with arguments its own signature
    refuses but the full source's signature accepts. Empty when either source does not parse."""
    try:
        landed_tree, full_tree = ast.parse(landed_src), ast.parse(full_src)
    except (SyntaxError, ValueError):
        return []
    landed, full = _Module(landed_tree), _Module(full_tree)
    found: dict = {}
    for node in _module_reads(landed_tree):
        name = node.id
        if name in full.bound and name not in landed.bound and not hasattr(builtins, name):
            found.setdefault(name, None)
    for node in ast.walk(landed_tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            have, want = landed.sigs.get(name), full.sigs.get(name)
            if have is not None and want is not None and not have.accepts(node) and want.accepts(node):
                found.setdefault(name, None)
    return sorted(found)


def _read_landed(root: Path, path: str, settled: Mapping) -> Optional[str]:
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    blob = settled.get(path)
    if not blob:
        return None
    obj = git_objects.read_object(resolve_git_common_dir(root), blob)
    return obj[1].decode("utf-8", "replace") if obj is not None else None


def _read_worktree(root: Path, path: str) -> Optional[str]:
    try:
        return (root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def verify(
    root: Path, settled_blobs: Mapping, holders: Mapping, own_paths: Collection[str],
) -> Optional[dict]:
    """None when no partially landed `.py` path calls into a withheld hunk. `holders` maps a path to the halted
    peer that holds its withheld hunk; `own_paths` are paths the run itself leaves partly out. A dependency on a
    peer's hunk returns a refusal dict (`refused`, `message`, `peer`, `symbols`, `next`); a dependency on the run's
    own hunk returns `{"adopt": [paths], "dependent_hunks_landed": [{"path", "symbols"}]}` and the caller lands
    those paths whole."""
    adopt: list = []
    for path in sorted({*holders, *own_paths}):
        if not path.endswith(".py") or path not in settled_blobs:
            continue
        landed, full = _read_landed(root, path, settled_blobs), _read_worktree(root, path)
        if landed is None or full is None or landed == full:
            continue
        symbols = dependent_symbols(landed, full)
        if not symbols:
            continue
        shown = ", ".join(symbols[:_SHOWN]) + (f" (+{len(symbols) - _SHOWN} more)" if len(symbols) > _SHOWN else "")
        peer = holders.get(path)
        if peer:
            return {
                "refused": PARTIAL_DEPENDENT, "path": path, "peer": peer, "symbols": symbols,
                "next": "land the holder first",
                "message": (
                    f"landing refused: {path} lands code that needs {shown}, which only a hunk held by {peer} "
                    f"supplies; the tree without it would fail. next: land the holder first ({peer}), then re-land"
                ),
            }
        adopt.append({"path": path, "symbols": symbols})
    if not adopt:
        return None
    return {"adopt": [a["path"] for a in adopt], "dependent_hunks_landed": adopt}
