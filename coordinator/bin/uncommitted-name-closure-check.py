#!/usr/bin/env python3
"""Closure check over the uncommitted tree: no dirty or untracked .py file may use a repo-module name that HEAD's version of that module lacks.

    uncommitted-name-closure-check.py --repo . [--snapshot SHA --base SHA] [--aside-dir scratch/aside-20261215] [-v]

Scans `git diff --name-only HEAD` plus `git ls-files --others --exclude-standard` (.py only). A reference is
`from mod import name`, or `mod.name` through an imported alias. It dangles when `name` is not defined in HEAD's
version of `mod`, or `mod` is absent at HEAD. With --snapshot/--base a dangling reference counts only when the
referrer or the target is a snapshot path or a ledger-listed path, or the snapshot defines the name; the rest are
reported as `out_of_scope: N`. With --snapshot/--base every snapshot path also needs a fate row (landed / aside /
excluded) in LEDGER.md or MANIFEST*.md under --aside-dir that matches the tree. Prints `dangling: N` and
`unplaced: N`; exits 0 only when both are 0. Git plumbing and pathlib only.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

FATES = ("landed", "aside", "excluded")
ASIDE_RE = re.compile(r"scratch/aside-[\w.\-]+/[\w./\-]+")
PATH_RE = re.compile(r"[\w.\-]+(?:/[\w.\-]+)+")
_NOCONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Git:
    """Read-only git access for one repo with a blob cache."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self._blobs: dict = {}

    def run(self, *args: str) -> Optional[bytes]:
        r = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, creationflags=_NOCONSOLE)
        return r.stdout if r.returncode == 0 else None

    def names(self, *args: str) -> list:
        out = self.run(*args)
        return [p for p in (out or b"").decode("utf-8", "replace").split("\0") if p]

    def show(self, rev: str, path: str) -> Optional[bytes]:
        key = (rev, path)
        if key not in self._blobs:
            self._blobs[key] = self.run("show", f"{rev}:{path}")
        return self._blobs[key]


def top_level_names(src: bytes) -> Optional[tuple]:
    """Return (names, has_star_or_getattr) of a module's top-level definitions, or None when it does not parse."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return None
    names: set = set()
    dynamic = False

    def target(t: ast.AST) -> None:
        if isinstance(t, ast.Name):
            names.add(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                target(e)
        elif isinstance(t, ast.Starred):
            target(t.value)

    def walk(body: list) -> None:
        nonlocal dynamic
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(n.name)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    target(t)
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign)):
                target(n.target)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    if a.name == "*":
                        dynamic = True
                    else:
                        names.add(a.asname or a.name.split(".")[0])
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                target(n.target)
                walk(n.body + n.orelse)
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for it in n.items:
                    if it.optional_vars is not None:
                        target(it.optional_vars)
                walk(n.body)
            elif isinstance(n, (ast.If, ast.While)):
                walk(n.body + n.orelse)
            elif isinstance(n, ast.Try):
                walk(n.body + n.orelse + n.finalbody)
                for h in n.handlers:
                    walk(h.body)
    walk(tree.body)
    if "__getattr__" in names:
        dynamic = True
    return names, dynamic


class Closure:
    """Resolves repo modules and reports dangling references for a set of scanned files."""

    def __init__(self, repo: Path, git: Git, tree_files: set, head_files: set) -> None:
        self.repo, self.git = repo, git
        self.tree_files, self.head_files = tree_files, head_files
        self.known = tree_files | head_files
        self._defs: dict = {}

    def module_file(self, mod: str, referrer: str) -> Optional[str]:
        rel = mod.replace(".", "/")
        parent = Path(referrer).parent
        roots = ["", "coordinator/bin", "coordinator/lib", "coordinator/bin/lib"]
        roots += [str(a) for a in parent.parents if str(a) != "."] + [str(parent)]
        for root in roots:
            base = f"{root}/{rel}" if root else rel
            for cand in (f"{base}.py", f"{base}/__init__.py"):
                if cand in self.known:
                    return cand
        return None

    def defs_at(self, rev: Optional[str], path: str) -> Optional[tuple]:
        key = (rev, path)
        if key not in self._defs:
            if rev is None:
                f = self.repo / path
                src = f.read_bytes() if f.is_file() else None
            else:
                src = self.git.show(rev, path)
            self._defs[key] = None if src is None else top_level_names(src)
        return self._defs[key]

    def references(self, path: str) -> list:
        """(module_file, module_name, name, line) for every repo-module name the file's tree version uses."""
        f = self.repo / path
        try:
            tree = ast.parse(f.read_bytes())
        except (OSError, SyntaxError, ValueError):
            return []
        pkg = path[:-3].split("/")[:-1]
        aliases: dict = {}
        out: list = []

        def resolve(modname: str) -> Optional[str]:
            return self.module_file(modname, path)

        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                if n.level:
                    base = pkg[: len(pkg) - (n.level - 1)] if n.level - 1 <= len(pkg) else []
                    modname = ".".join(base + ([n.module] if n.module else []))
                else:
                    modname = n.module or ""
                mf = resolve(modname) if modname else None
                for a in n.names:
                    if a.name == "*":
                        continue
                    sub = resolve(f"{modname}.{a.name}") if modname else None
                    if sub is not None and (mf is None or not self._defines(mf, a.name)):
                        aliases[a.asname or a.name] = f"{modname}.{a.name}"
                    elif mf is not None:
                        out.append((mf, modname, a.name, n.lineno))
                        if sub is not None:
                            aliases[a.asname or a.name] = f"{modname}.{a.name}"
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.asname:
                        if resolve(a.name):
                            aliases[a.asname] = a.name
                    else:
                        head = a.name.split(".")[0]
                        if resolve(head):
                            aliases[head] = head
        rebound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}
        rebound |= {a.arg for n in ast.walk(tree) if isinstance(n, ast.arguments)
                    for a in n.posonlyargs + n.args + n.kwonlyargs + [n.vararg, n.kwarg] if a is not None}
        rebound |= {n.name for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler) and n.name}
        aliases = {k: v for k, v in aliases.items() if k not in rebound}
        inner = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for n in ast.walk(tree):
            if not isinstance(n, ast.Attribute) or id(n) in inner or not isinstance(n.ctx, ast.Load):
                continue
            chain: list = []
            cur: ast.AST = n
            while isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
                cur = cur.value
            if not isinstance(cur, ast.Name) or cur.id not in aliases:
                continue
            chain.reverse()
            mod = aliases[cur.id]
            mf = resolve(mod)
            for part in chain:
                nxt = resolve(f"{mod}.{part}")
                if nxt is not None:
                    mod, mf = f"{mod}.{part}", nxt
                    continue
                if mf is not None and not (part.startswith("__") and part.endswith("__")):
                    out.append((mf, mod, part, n.lineno))
                break
        return out

    def _defines(self, modfile: str, name: str) -> bool:
        d = self.defs_at("HEAD", modfile) if modfile in self.head_files else None
        t = self.defs_at(None, modfile)
        for r in (d, t):
            if r is not None and (name in r[0] or r[1]):
                return True
        return False


def parse_fates(aside_dir: Path) -> tuple:
    """Return ({path: (fate, aside_path_or_None)}, ledger_paths) from LEDGER.md and MANIFEST*.md; MANIFEST rows win."""
    fates: dict = {}
    listed: set = set()
    files = []
    ledger = aside_dir / "LEDGER.md"
    if ledger.is_file():
        files.append(ledger)
    files += sorted(aside_dir.glob("MANIFEST*.md")) if aside_dir.is_dir() else []
    for f in files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            toks = PATH_RE.findall(line)
            if line.lstrip().startswith("|"):
                listed.update(t for t in toks if not t.startswith("scratch/"))
            fate = re.search(r"\b(landed|aside|excluded)\b", line)
            if not fate:
                continue
            asides = ASIDE_RE.findall(line)
            for t in toks:
                if t.startswith("scratch/") or t in asides:
                    continue
                if f.name.startswith("MANIFEST") or t not in fates:
                    fates[t] = (fate.group(1), asides[0] if asides else None)
    return fates, listed


def check_unplaced(git: Git, repo: Path, snap_paths: list, fates: dict) -> list:
    """Return (path, reason) for each snapshot path without a fate row that matches the tree."""
    bad = []
    for p in snap_paths:
        row = fates.get(p)
        if row is None:
            bad.append((p, "no fate row"))
            continue
        fate, aside = row
        if fate == "excluded":
            continue
        if fate == "aside":
            if aside is None or not (repo / aside).is_file() or (repo / aside).stat().st_size == 0:
                bad.append((p, f"aside copy missing ({aside or 'no aside path in row'})"))
            continue
        head = git.show("HEAD", p)
        f = repo / p
        tree = f.read_bytes() if f.is_file() else None
        if head is None or tree != head:
            bad.append((p, "landed but tree differs from HEAD"))
    return bad


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--snapshot")
    ap.add_argument("--base")
    ap.add_argument("--aside-dir", default="scratch/aside-20261215")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    if bool(a.snapshot) != bool(a.base):
        ap.error("--snapshot and --base go together")
    repo = Path(a.repo).resolve()
    git = Git(repo)
    # By path, not `import lib`: a by-path loader need not have coordinator/bin on sys.path.
    bin_lib = str(Path(__file__).resolve().parent / "lib")
    if bin_lib not in sys.path:
        sys.path.insert(0, bin_lib)
    from cc_invoke import require_colocated_engine_on_path

    require_colocated_engine_on_path(__file__)
    from coordinator_core.git.repo_root import git_dir

    if git_dir(str(repo)) is None:
        print(f"not a git repo: {repo}", file=sys.stderr)
        return 2
    dirty = git.names("diff", "--name-only", "-z", "HEAD")
    untracked = git.names("ls-files", "-z", "--others", "--exclude-standard")
    scan = sorted(p for p in set(dirty) | set(untracked) if p.endswith(".py") and (repo / p).is_file())
    head_files = set(git.names("ls-tree", "-r", "--name-only", "-z", "HEAD"))
    tree_files = {p for p in set(dirty) | set(untracked) if (repo / p).is_file()}
    closure = Closure(repo, git, tree_files, head_files)
    snap_paths: list = []
    fates: dict = {}
    listed: set = set()
    if a.snapshot:
        snap_paths = git.names("diff", "--name-only", "-z", a.base, a.snapshot)
        fates, listed = parse_fates(repo / a.aside_dir)
    scope = set(snap_paths) | listed
    dangling: list = []
    out_of_scope: list = []
    seen: set = set()
    for ref in scan:
        for mf, mod, name, line in closure.references(ref):
            if mf == ref or (ref, mf, name) in seen:
                continue
            seen.add((ref, mf, name))
            if mf in head_files:
                h = closure.defs_at("HEAD", mf)
                if h is not None and (name in h[0] or h[1]):
                    continue
                if h is None:
                    continue
                why = "defined only in an uncommitted file"
            else:
                why = "module absent at HEAD"
            t = closure.defs_at(None, mf)
            in_tree = t is not None and (name in t[0] or t[1])
            s = closure.defs_at(a.snapshot, mf) if a.snapshot else None
            in_snap = s is not None and name in s[0]
            if not in_tree and not in_snap:
                why = "defined nowhere in the tree" if mf in head_files else "module absent at HEAD and name defined nowhere"
            elif in_snap and not in_tree:
                why = "defined only on the snapshot"
            row = f"{ref}:{line}: {mod}.{name} ({mf}) {why}"
            in_scope = not a.snapshot or ref in scope or mf in scope or in_snap
            (dangling if in_scope else out_of_scope).append(row)
    unplaced = check_unplaced(git, repo, snap_paths, fates) if a.snapshot else []
    for row in dangling:
        print(f"DANGLING {row}")
    for p, why in unplaced:
        print(f"UNPLACED {p}: {why}")
    if a.verbose:
        for row in out_of_scope:
            print(f"OUT-OF-SCOPE {row}")
    print(f"scanned: {len(scan)}")
    print(f"out_of_scope: {len(out_of_scope)}")
    print(f"dangling: {len(dangling)}")
    print(f"unplaced: {len(unplaced)}")
    return 0 if not dangling and not unplaced else 1


if __name__ == "__main__":
    sys.exit(main())
