"""In-tree verdict for delivery-note reach claims: a symbol-keyed import-closure scan.

`judge_reach_claims` decides each "`X` reaches `Y`" claim against the tree the commit lands, in
process with at most one git spawn: one `read_index`, one `git grep --cached -o -P` that matches the
definition shapes itself and names the indexed files defining a claimed symbol, bytes reads of the
landing paths (scanned only on lines naming a symbol), and (for withheld paths only)
`authoring_leaks.HeadView` blob reads. No other indexed file is read to find definitions; an indexed
file dirty in the worktree but neither landing nor withheld is matched on its index content.
The grep runs only for claims not already `reachable` from the landing/withheld definers, and is
confined to the files a `file:symbol` claim names, or (past `INDEX_SCAN_FILE_CAP` indexed code
files) to the claims' own directories, where `unreachable` degrades to `undecidable`.
Definition shapes are single-line, in both the grep and the landing/withheld scan.

Negative-spec:
  - `unreachable` only when X and Y are both defined in a production file, the import closure from
    X's definition files resolved fully within `REACH_CLOSURE_DEPTH` hops, and no file in it holds
    a dynamic-dispatch marker. Everything the scan does not model is `undecidable`, because a false
    `unreachable` fails a run.
  - Test files are never scanned: a symbol defined or named only there is `undecidable`.
  - A claim whose target names a scratch/sidecar path or a file the landed tree does not track is
    `advisory`, never judged: such write targets never appear in the import graph, so judging them
    could only false-refuse. A target that names a tracked code file stays judged.
  - A landing path is read from the worktree; a withheld path is read at HEAD (its worktree edit does
    not land); a deleted path reads absent.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Optional

from coordinator_core.ops.dispatch_emit import land_deadline
from coordinator_core.ops.dispatch_emit.reach_claims import ReachClaim, ReachVerdict
from coordinator_core.ops.review_reachability import _CODE_EXT, _TEST_RE, _WORD

#: Step name and cap of the definition grep inside a land scope; past either the op budget or the
#: cap it raises `land_deadline.LandDeadlineExceeded(GREP_STEP, step=True)`; `reach_gate` records the
#: breach as owed (`REACH_OWED`) and the landing commits.
GREP_STEP = "reach_claims_tree.judge_reach_claims"
GREP_STEP_SECS = 5.0

# Wall seconds the whole judge (index read, landing scans, grep, closure walks) may take inside a land
# scope; the outer `GREP_STEP` step is also cut to the hard deadline left minus `REVERIFY_RESERVE_SECS`.
# invariant: JUDGE_SHARE_SECS + REVERIFY_RESERVE_SECS <= LAND_BUDGET_SECS + RESERVE_SECS, so a full
# share leaves the reverify step its reserve tail; the judge breach is owed, never the halt.
JUDGE_SHARE_SECS = 2.0

# How many import hops from X's definition files a claim is traced before it is undecidable:
# "does X's module pull in a file naming Y within this many imports". A path deeper than this is a
# truncated closure, never a fully resolved one.
REACH_CLOSURE_DEPTH = 3

# Indexed production files up to which the definition grep covers the whole index (~30us per file
# of blob inflate when idle, ~1.2s at the cap; the 25000-file budget census stays tree-wide); past
# it the grep is scoped to the claims' own directories.
INDEX_SCAN_FILE_CAP = 40000

_JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs")
_ASSET_EXT = (".css", ".scss", ".sass", ".less", ".json", ".svg", ".png", ".jpg", ".gif", ".md", ".html")
_PY_MARKERS = (b"getattr(", b"importlib", b"__import__")
_JS_DYNAMIC = re.compile(rb"(?:\bimport|\brequire)\s*\(\s*[^'\"\s)]")
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)", re.M)
_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([\w.]+(?:[ \t]+as[ \t]+\w+)?(?:[ \t]*,[ \t]*[\w.]+(?:[ \t]+as[ \t]+\w+)?)*)", re.M)
_AS_SPLIT = re.compile(r"\s+as\s+")
_COMMENT = re.compile(r"#[^\n]*")
_WORD_ONLY = re.compile(r"\w+")
_JS_SPEC = re.compile(rb"""(?:\bfrom|\bimport|\brequire\s*\(|\bimport\s*\()\s*['"]([^'"]+)['"]""")
_RS_MOD = re.compile(rb"^\s*(?:pub\s+)?(?:mod\s+\w+\s*;|use\s+(?:crate|super|self)::)", re.M)
_DEF_PREFIX = r"(?:def|class|function\*?|const|let|var|interface|type|enum|fn|struct|trait)"

#: Scratch/sidecar roots and temp paths a claimed write target may name: workflow sidecars
#: (`.coordinator-local/...`), run scratch and system temp never appear in the import graph, so a
#: claim about them is `advisory`, never judged.
_SCRATCH_ROOT_RE = re.compile(r"(?:\A|/)(?:\.coordinator-local|scratch)(?:/|\Z)")
_TMP_ROOT_RE = re.compile(r"\A(?:/tmp|/private/tmp|/var/tmp)(?:/|\Z)")
#: Data-file tails (probe outputs, logs, manifests) that mark a claim target as a write target
#: rather than a code symbol; code-ext and `file:symbol` targets are already file-shaped in
#: `_split_target`, and a dotted module/symbol name never carries one of these tails.
_DATA_EXT_RE = re.compile(r"\.(?:txt|log|json|md|csv|tmp|out|yaml|yml|html|xml|rst|ini|toml|cfg|conf|lock|env)\Z")


def _norm(p: str) -> str:
    p = str(p).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


#: Substrings every `_TEST_RE` match contains: a path with none of them is production without running
#: the regex, which dominates a whole-index filter.
_TEST_HINTS = ("test", "spec", "fixture", "node_modules")


def _prod(p: str) -> bool:
    if not p.endswith(_CODE_EXT):
        return False
    for h in _TEST_HINTS:
        if h in p:
            return not _TEST_RE.search(p)
    return True


def _has_word(b: bytes, word: bytes) -> bool:
    i = b.find(word)
    while i != -1:
        j = i + len(word)
        if not ((i and _WORD.match(b, i - 1)) or _WORD.match(b, j)):
            return True
        i = b.find(word, j)
    return False


def _split_target(name: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(symbol, file, module hint) of a claim side; symbol None when the side names a file."""
    if ":" in name:
        file_part, sym = name.rsplit(":", 1)
        return sym, _norm(file_part), None
    if name.endswith(_CODE_EXT):
        return None, _norm(name), None
    if "." in name:
        head, sym = name.rsplit(".", 1)
        return sym, None, head.replace(".", "/")
    return name, None, None


def _candidates(name: str) -> list[tuple[Optional[str], Optional[str], Optional[str]]]:
    """Readings of a claim side: the split form, then (for a dotted name) the whole name as a
    registered literal such as an op name."""
    out = [_split_target(name)]
    if out[0][2] is not None:
        out.append((name, None, None))
    return out


_DEF_SHAPES = (
    r"(?:\b" + _DEF_PREFIX + r"\s+{s}\b)",
    r"(?:^[ \t]*(?:export\s+)?(?:async\s+)?{s}\s*[:=(])",
    r"(?:\b(?:register\w*|tool|op|command)\s*\(\s*(?:name\s*=\s*)?['\"]{s}['\"])",
    r"(?:\bname\s*[=:]\s*['\"]{s}['\"])",
)


def _esc(sym: str) -> str:
    return re.escape(sym.encode()).decode("latin-1")


def _def_re(sym: str) -> re.Pattern:
    """Definition shapes of one symbol; every shape is confined to one line."""
    pat = "|".join(shape.replace("{s}", _esc(sym)) for shape in _DEF_SHAPES)
    return re.compile(pat.encode("latin-1"), re.M)


def _grep_patterns(syms: Iterable[str]) -> tuple[bytes, re.Pattern]:
    """(PCRE text for `git grep -P`, regex naming the symbol inside one `-o` match) over `syms`."""
    alt = "|".join(_esc(s) for s in syms)
    plain = "|".join(shape.replace("{s}", f"(?:{alt})") for shape in _DEF_SHAPES)
    named = "|".join(shape.replace("{s}", f"(?P<g{i}>{alt})") for i, shape in enumerate(_DEF_SHAPES))
    return plain.encode("latin-1"), re.compile(named.encode("latin-1"), re.M)


def _line_scan(b: bytes, tok: bytes, pat: re.Pattern) -> bool:
    """`pat` matched on a line of `b` containing `tok`; other lines are never run through `pat`."""
    i = b.find(tok)
    scanned = -1
    while i != -1:
        if i >= scanned:
            start = b.rfind(b"\n", 0, i) + 1
            end = b.find(b"\n", i)
            end = len(b) if end == -1 else end
            if pat.search(b, start, end):
                return True
            scanned = end
        i = b.find(tok, i + 1)
    return False


class _Tree:
    def __init__(self, root: Path, files: "_TreeFiles", withheld_only: set[str], head) -> None:
        self.root = root
        self.files = files
        self.withheld_only = withheld_only
        self.head = head
        self._dirs: Optional[set[str]] = None
        self.cache: dict[str, bytes] = {}
        self.info: dict[str, tuple[list[str], list[str], list[str]]] = {}

    @property
    def dirs(self) -> set[str]:
        """Directories of the tree's production files; built on first use so a judge that never
        resolves an import never walks the whole file set."""
        if self._dirs is None:
            dirs: set[str] = set()
            for f in self.files:
                d = os.path.dirname(f)
                while d and d not in dirs:
                    dirs.add(d)
                    d = os.path.dirname(d)
            self._dirs = dirs
        return self._dirs

    def bytes(self, rel: str) -> bytes:
        got = self.cache.get(rel)
        if got is not None:
            return got
        data: Optional[bytes]
        if rel in self.withheld_only:
            data = self.head.head_bytes(rel) if self.head is not None else None
        else:
            try:
                data = (self.root / rel).read_bytes()
            except OSError:
                data = None
        self.cache[rel] = data or b""
        return self.cache[rel]

    def _py_resolve(self, base: str, parts: list[str]) -> tuple[Optional[str], bool]:
        stem = "/".join(p for p in ([base] if base else []) + parts)
        for cand in (stem + ".py", stem + "/__init__.py"):
            if cand in self.files:
                return cand, True
        return None, stem in self.dirs

    def _py_imports(self, rel: str, text: str) -> tuple[list[str], list[str]]:
        targets: list[str] = []
        unresolved: list[str] = []
        ancestors = [""]
        d = os.path.dirname(rel)
        chain = []
        while d:
            chain.append(d)
            d = os.path.dirname(d)
        ancestors += list(reversed(chain))

        def absolute(parts: list[str], names: list[str]) -> None:
            top = parts[0]
            bases = [b for b in ancestors if (f"{b}/{top}.py" if b else f"{top}.py") in self.files
                     or (f"{b}/{top}" if b else top) in self.dirs]
            if not bases:
                return
            found = False
            for base in bases:
                mod, is_dir = self._py_resolve(base, parts)
                if mod:
                    targets.append(mod)
                found = found or bool(mod) or is_dir
                for n in names:
                    sub, _ = self._py_resolve(base, parts + [n])
                    if sub:
                        targets.append(sub)
                        found = True
                if found:
                    break
            if not found:
                unresolved.append(".".join(parts))

        for m in _PY_FROM.finditer(text):
            dots, mod, rest = m.group(1), m.group(2), m.group(3)
            names = [_AS_SPLIT.split(n.strip())[0] for n in _COMMENT.sub("", rest.strip("() \t\n")).replace("\n", " ").split(",")]
            names = [n for n in names if _WORD_ONLY.fullmatch(n)]
            parts = [p for p in mod.split(".") if p]
            if dots:
                up = os.path.dirname(rel)
                for _ in range(len(dots) - 1):
                    up = os.path.dirname(up)
                if parts:
                    modf, is_dir = self._py_resolve(up, parts)
                else:
                    pkg_init = f"{up}/__init__.py" if up else "__init__.py"
                    modf, is_dir = (pkg_init if pkg_init in self.files else None), True
                if modf:
                    targets.append(modf)
                found = bool(modf) or is_dir
                for n in names:
                    sub, _ = self._py_resolve(up, parts + [n])
                    if sub:
                        targets.append(sub)
                        found = True
                if not found:
                    unresolved.append(dots + mod)
            elif parts:
                absolute(parts, names)
        for m in _PY_IMPORT.finditer(text):
            for item in m.group(1).split(","):
                parts = [p for p in _AS_SPLIT.split(item.strip())[0].split(".") if p]
                if parts:
                    absolute(parts, [])
        return targets, unresolved

    def _js_imports(self, rel: str, data: bytes) -> tuple[list[str], list[str]]:
        targets: list[str] = []
        unresolved: list[str] = []
        base_dir = os.path.dirname(rel)
        for m in _JS_SPEC.finditer(data):
            spec = m.group(1).decode("utf-8", "replace")
            if spec.startswith(("@/", "~/", "#")):
                unresolved.append(spec)
                continue
            if not spec.startswith("."):
                continue
            if spec.endswith(_ASSET_EXT):
                continue
            base = _norm(os.path.normpath(os.path.join(base_dir, spec)))
            cands = [base]
            if base.endswith((".js", ".jsx", ".mjs")):
                stem = base.rsplit(".", 1)[0]
                cands += [stem + e for e in (".ts", ".tsx")]
            cands += [base + e for e in _JS_EXT] + [f"{base}/index{e}" for e in _JS_EXT]
            hit = next((c for c in cands if c in self.files), None)
            if hit:
                targets.append(hit)
            else:
                unresolved.append(spec)
        return targets, unresolved

    def imports(self, rel: str) -> tuple[list[str], list[str], list[str]]:
        """(resolved in-tree targets, unresolved in-repo imports, dynamic markers) of one file."""
        got = self.info.get(rel)
        if got is not None:
            return got
        data = self.bytes(rel)
        markers: list[str] = []
        if rel.endswith(".py"):
            markers = [mk.decode() for mk in _PY_MARKERS if mk in data]
            targets, unresolved = self._py_imports(rel, data.decode("utf-8", "replace"))
        elif rel.endswith(_JS_EXT):
            if _JS_DYNAMIC.search(data):
                markers = ["dynamic import()/require()"]
            targets, unresolved = self._js_imports(rel, data)
        else:
            targets, unresolved = [], []
            if _RS_MOD.search(data):
                unresolved = ["rust module graph"]
        res = (list(dict.fromkeys(targets)), unresolved, markers)
        self.info[rel] = res
        return res


def _definers(tree: _Tree, defs: dict[str, list[str]], sym: str, file: Optional[str], hint: Optional[str]) -> list[str]:
    found = defs.get(sym, [])
    if file is not None:
        return [f for f in found if f == file]
    if hint:
        narrowed = [f for f in found if f.rsplit(".", 1)[0].endswith(hint) or f.endswith(f"{hint}/__init__.py")]
        return narrowed or found
    return found


def _advisory_why(target: str, tree: _Tree) -> Optional[str]:
    """Reason a claim target is not a tree-reach claim, or None when the claim must be judged.

    trap: a premise often claims "the worker's `Write` reaches <sidecar/scratch file>" about a
    gitignored workflow sidecar or probe artifact that never appears in the import graph, so
    judging it as tree reach can only false-refuse legitimate work. Such a claim is advisory:
    it lives under a scratch root, or names a file (a path, a hyphenated/data-ext name, or a
    `file:symbol`/code-ext side) that is not part of the landed tree. A target that names a
    tracked code file stays a judged tree-reach claim.
    """
    if _SCRATCH_ROOT_RE.search(target) or _TMP_ROOT_RE.match(target):
        return f"`{target}` is a scratch/sidecar write target, not a tree file; advisory only"
    file = _split_target(target)[1]
    if file is None and (
        "/" in target or target.startswith((".", "~")) or "-" in target or _DATA_EXT_RE.search(target)
    ):
        file = _norm(target)
    if file is not None and file not in tree.files:
        return f"`{target}` is not a code file of the landed tree; advisory only"
    return None


def _judge_one(tree: _Tree, claim: ReachClaim, defs: dict[str, list[str]]) -> ReachVerdict:
    def verdict(v: str, why: str) -> ReachVerdict:
        return ReachVerdict(claim, v, why)

    sides = []
    for name in (claim.source, claim.target):
        owners: list[str] = []
        for sym, file, hint in _candidates(name):
            if sym is None:
                owners = [file] if file in tree.files else []
            else:
                owners = _definers(tree, defs, sym, file, hint)
            if owners:
                break
        if not owners:
            return verdict("undecidable", f"`{name}` is not defined in a production file of the tree")
        sides.append((sym, file, owners))
    (xsym, _, xdefs), (ysym, yfile, ydefs) = sides
    ybytes = ysym.encode() if ysym is not None else None

    visited = set(xdefs)
    frontier = list(xdefs)
    unresolved: list[str] = []
    markers: list[tuple[str, str]] = []
    truncated = False
    for depth in range(REACH_CLOSURE_DEPTH + 1):
        nxt: list[str] = []
        for f in frontier:
            land_deadline.step_check()
            if ybytes is None:
                if f in ydefs:
                    return verdict("reachable", f"`{claim.source}` imports `{claim.target}`")
            elif _has_word(tree.bytes(f), ybytes):
                return verdict("reachable", f"`{ysym}` is named in {f}")
            targets, unres, marks = tree.imports(f)
            unresolved += [f"{f}: {u}" for u in unres]
            markers += [(f, mk) for mk in marks]
            for t in targets:
                if t not in visited:
                    visited.add(t)
                    nxt.append(t)
        if depth == REACH_CLOSURE_DEPTH:
            truncated = bool(nxt)
            break
        frontier = nxt
        if not frontier:
            break
    if truncated:
        return verdict("undecidable", f"a path to `{claim.target}` may lie deeper than {REACH_CLOSURE_DEPTH} import hops")
    if unresolved:
        return verdict("undecidable", f"unresolved in-repo import ({unresolved[0]})")
    if markers:
        return verdict("undecidable", f"dynamic dispatch ({markers[0][1]}) in {markers[0][0]}")
    return verdict(
        "unreachable",
        f"no file within {REACH_CLOSURE_DEPTH} import hops of {xdefs[0]} names `{claim.target}`"
        f" (defined in {ydefs[0]})",
    )


def judge_reach_claims(
    root: Path,
    claims: Iterable[ReachClaim],
    *,
    landing_paths: Iterable[str] = (),
    deleted_paths: Iterable[str] = (),
    withheld_paths: Iterable[str] | Mapping[str, str] = (),
) -> tuple[ReachVerdict, ...]:
    """One verdict per claim over the tree the commit lands: the index plus `landing_paths`, minus
    `deleted_paths`; `withheld_paths` (dirty, not landing) read at HEAD, never from the worktree."""
    claims = tuple(claims)
    if not claims:
        return ()
    kw = dict(landing_paths=landing_paths, deleted_paths=deleted_paths, withheld_paths=withheld_paths)
    if not land_deadline.leg_costs():
        return _judge_tree(root, claims, **kw)
    with land_deadline.step(GREP_STEP, _judge_share_secs()):
        verdicts = _judge_tree(root, claims, **kw)
        land_deadline.step_check()
        return verdicts


def _judge_share_secs() -> float:
    """Seconds the whole judge may take: `JUDGE_SHARE_SECS`, less when the hard deadline left minus
    `REVERIFY_RESERVE_SECS` is smaller (never negative), so legs spent before the judge leave it
    1.0s or more whenever that room is at least 1.0s."""
    hard = land_deadline._HARD.get()
    if hard is None or hard == float("inf"):
        return JUDGE_SHARE_SECS
    room = hard - land_deadline._now() - land_deadline.REVERIFY_RESERVE_SECS
    return max(0.0, min(JUDGE_SHARE_SECS, room))


def _judge_tree(
    root: Path,
    claims: tuple[ReachClaim, ...],
    *,
    landing_paths: Iterable[str],
    deleted_paths: Iterable[str],
    withheld_paths: Iterable[str] | Mapping[str, str],
) -> tuple[ReachVerdict, ...]:
    root = Path(root)
    try:
        return _judge_tree_files(
            root, claims, landing_paths=landing_paths, deleted_paths=deleted_paths, withheld_paths=withheld_paths
        )
    except _IndexUnreadable as exc:
        why = f"tree index unreadable ({exc})"
        return tuple(ReachVerdict(c, "undecidable", why) for c in claims)


class _IndexUnreadable(Exception):
    """The git index could not be read; the claims that needed it are `undecidable`."""


class _TreeFiles:
    """The production files of the landed tree: (index | landing) - deleted, withheld paths at HEAD.

    Membership of a landing, deleted or withheld path is answered without the index; any other path
    reads the index paths once (`read_index_paths`, no per-entry objects, kept to code extensions so
    the test-file filter never runs over the whole index) on first need. The full
    set (`all`) is built only for the directory set and the file count, so a landing whose claims
    resolve from the landing/withheld definers alone never touches the index.
    """

    def __init__(self, root: Path, landing: set[str], deleted: set[str], withheld_only: set[str], head) -> None:
        self.root = root
        self.landing = landing
        self.deleted = deleted
        self.withheld_only = withheld_only
        self.head = head
        self._indexed: Optional[frozenset] = None
        self._all: Optional[set[str]] = None

    def indexed(self) -> frozenset:
        if self._indexed is None:
            try:
                from coordinator_core.git.git_state import read_index_paths

                self._indexed = frozenset(p for p in read_index_paths(self.root) if p.endswith(_CODE_EXT))
            except Exception as exc:
                raise _IndexUnreadable(type(exc).__name__) from exc
        return self._indexed

    def __contains__(self, p: str) -> bool:
        if self._all is not None:
            return p in self._all
        if p in self.deleted:
            return False
        if p in self.withheld_only:
            return self.head is not None and self.head.in_head(p)
        if p in self.landing:
            return _prod(p)
        return p in self.indexed() and _prod(p)

    def all(self) -> set[str]:
        if self._all is None:
            present = set((self.indexed() | self.landing) - self.deleted)
            for w in self.withheld_only:
                if self.head is not None and self.head.in_head(w) and w not in self.deleted:
                    present.add(w)
                else:
                    present.discard(w)
            self._all = {p for p in present if _prod(p)}
        return self._all

    def __len__(self) -> int:
        return len(self.all())

    def __iter__(self) -> Iterator[str]:
        return iter(self.all())

    def within(self, cap: int) -> bool:
        """True when the tree holds at most `cap` production files. Bounded question: "is the index
        small enough for a tree-wide grep" -- the count stops past `cap`, never walking the rest."""
        if self._all is not None:
            return len(self._all) <= cap
        if len(self.indexed()) + len(self.landing) <= cap:
            return True
        return len(self.all()) <= cap


def _judge_tree_files(
    root: Path,
    claims: tuple[ReachClaim, ...],
    *,
    landing_paths: Iterable[str],
    deleted_paths: Iterable[str],
    withheld_paths: Iterable[str] | Mapping[str, str],
) -> tuple[ReachVerdict, ...]:
    landing = {_norm(p) for p in landing_paths}
    deleted = {_norm(p) for p in deleted_paths}
    from coordinator_core.ops.dispatch_emit.shipped_claims import content_withheld

    withheld_only = {_norm(p) for p in content_withheld(withheld_paths)} - landing
    withheld_only = {p for p in withheld_only if _prod(p)}
    head = None
    if withheld_only:
        try:
            from coordinator_core.authoring_leaks import HeadView

            head = HeadView(root, withheld_only)
        except Exception:
            head = None
    files = _TreeFiles(root, landing, deleted, withheld_only, head)
    tree = _Tree(root, files, withheld_only, head)
    land_deadline.step_check()

    # A claim whose target is a scratch/sidecar write target the landed tree does not track is not
    # a tree-reach claim; judging it would only false-refuse, so it gets an `advisory` verdict.
    all_claims = claims
    advisory: dict[int, ReachVerdict] = {}
    active: list[ReachClaim] = []
    for i, c in enumerate(claims):
        land_deadline.step_check()
        why = _advisory_why(c.target, tree)
        if why is not None:
            advisory[i] = ReachVerdict(c, "advisory", why)
        else:
            active.append(c)
    claims = tuple(active)
    if not claims:
        return tuple(advisory[i] for i in range(len(all_claims)))

    syms: dict[str, re.Pattern] = {}
    for c in claims:
        for name in (c.source, c.target):
            for sym, _, _ in _candidates(name):
                if sym is not None:
                    syms.setdefault(sym, _def_re(sym))
    tokens = [(s.encode(), pat, s) for s, pat in syms.items()]
    defs: dict[str, list[str]] = {s: [] for s in syms}
    direct = {p for p in landing | withheld_only if p in files}
    for f in direct:
        land_deadline.step_check()
        b = tree.bytes(f)
        found = False
        for tok, pat, s in tokens:
            if tok in b and _line_scan(b, tok, pat):
                defs[s].append(f)
                found = True
        if not found:
            tree.cache.pop(f, None)
    for lst in defs.values():
        lst.sort()
    # A claim already `reachable` from the landing/withheld definers alone stays reachable with more
    # definers, so only the rest pay the index grep.
    verdicts: list[Optional[ReachVerdict]] = [None] * len(claims)
    for i, c in enumerate(claims):
        land_deadline.step_check()
        if _unhinted(c):
            v = _judge_one(tree, c, defs)
            if v.verdict == "reachable":
                verdicts[i] = v
    pending = tuple(c for c, v in zip(claims, verdicts) if v is None)
    scoped = False
    grep_syms = sorted({sym for c in pending for name in (c.source, c.target) for sym, _, _ in _candidates(name) if sym is not None})
    if grep_syms:
        pathspec, scoped = _grep_pathspec(pending, files, direct)
        if pathspec is None:
            hits = _index_def_hits(root, grep_syms)
        elif pathspec:
            hits = _index_def_hits(root, grep_syms, pathspec)
        else:
            hits = {}
        if hits is None:
            why = "tree index unsearchable (git grep failed)"
            return tuple(v or ReachVerdict(c, "undecidable", why) for c, v in zip(claims, verdicts))
        for f, named in hits.items():
            if f in files and f not in direct:
                for s in named:
                    defs[s].append(f)
        for lst in defs.values():
            lst.sort()
    rest: list[ReachVerdict] = []
    for c, v in zip(claims, verdicts):
        land_deadline.step_check()
        rest.append(v or _judge_one(tree, c, defs))
    out = tuple(rest)
    if scoped:
        why = f"definition scan scoped past {INDEX_SCAN_FILE_CAP} indexed code files: no tree-wide proof"
        out = tuple(ReachVerdict(v.claim, "undecidable", why) if v.verdict == "unreachable" else v for v in out)
    if not advisory:
        return out
    # One verdict per original claim, in claim order: advisory claims keep their verdict, judged
    # claims keep theirs.
    judged = iter(out)
    return tuple(advisory.get(i) or next(judged) for i in range(len(all_claims)))


def _unhinted(claim: ReachClaim) -> bool:
    """True when neither side is a dotted module-hinted name, so a verdict from a subset of the
    definers cannot be narrowed differently by a fuller set."""
    return all(len(c := _candidates(n)) == 1 and c[0][2] is None for n in (claim.source, claim.target))


def _grep_pathspec(
    claims: tuple[ReachClaim, ...], files: _TreeFiles, direct: set[str]
) -> tuple[Optional[list[str]], bool]:
    """(pathspec for the definition grep, scoped) over the claims' symbols.

    None = every indexed code file; [] = nothing to grep. A symbol named only as `file:symbol` can
    only be defined in that file, so a claim set of such symbols greps just those files (exact). An
    unqualified symbol needs the whole index; past `INDEX_SCAN_FILE_CAP` files that grep is scoped to
    the top two directory levels of the landing, withheld and qualified paths and `scoped` is True,
    so the caller cannot report `unreachable` from a partial definer set.
    """
    qualified: set[str] = set()
    has_open = False
    for c in claims:
        for name in (c.source, c.target):
            for sym, file, _ in _candidates(name):
                if sym is None:
                    continue
                if file is None:
                    has_open = True
                else:
                    qualified.add(file)
    qualified = {q for q in qualified if q in files}
    if not has_open:
        return sorted(qualified), False
    if files.within(INDEX_SCAN_FILE_CAP):
        return None, False
    scope: set[str] = set()
    for p in direct | qualified:
        d = os.path.dirname(p)
        scope.add("/".join(d.split("/")[:2]) + "/" if d else p)
    pathspec: list[str] = []
    for s in sorted(scope):
        pathspec += [f"{s}*{ext}" for ext in _CODE_EXT] if s.endswith("/") else [s]
    return pathspec, True


def _run_git_in_step(run_git, args: list[str], payload: bytes):
    """`run_git(args, input=payload)` inside the `GREP_STEP` step when a land scope is bound, else
    unbounded as before. The step's seconds are `run_git`'s timeout, and the call runs on a daemon
    thread the step abandons at its deadline (`run_git`'s wall bound lets a call outlive its timeout
    by scheduling headroom), so a git that does not return parks the landing at the step cap."""
    if not land_deadline.leg_costs():
        return run_git(args, input=payload)
    with land_deadline.step(GREP_STEP, GREP_STEP_SECS) as secs:
        box: dict = {}

        def work() -> None:
            try:
                box["res"] = run_git(args, input=payload, timeout=secs)
            except BaseException as exc:  # noqa: BLE001 -- re-raised on the caller's thread
                box["exc"] = exc

        worker = threading.Thread(target=work, name="reach-claims-grep", daemon=True)
        worker.start()
        while worker.is_alive():
            land_deadline.step_check()
            worker.join(min(0.25, max(0.001, land_deadline.step_remaining() or 0.001)))
        if "exc" in box:
            raise box["exc"]
        return box["res"]


def _index_def_hits(
    root: Path, syms: list[str], pathspec: Optional[list[str]] = None
) -> Optional[dict[str, set[str]]]:
    """Indexed code file -> symbols it defines, from one `git grep --cached -o -P` that matches the
    definition shapes itself; None when git failed.

    Patterns go through stdin (`-f -`) so the Windows argv cap never bounds the symbol count.
    `-P` needs a git built with PCRE; without it git exits 128 and the judge is `undecidable`, never
    a wrong verdict.
    """
    from coordinator_core.git.run import run_git

    plain, named = _grep_patterns(syms)
    by_bytes = {s.encode(): s for s in syms}
    if pathspec is None:
        pathspec = [f"*{ext}" for ext in _CODE_EXT]
    args = ["-C", str(root), "grep", "--cached", "-a", "-o", "-z", "-P", "-f", "-", "--", *pathspec]
    res = _run_git_in_step(run_git, args, plain + b"\n")
    if res.timed_out or res.returncode not in (0, 1):
        return None
    out: dict[str, set[str]] = {}
    for line in res.stdout_bytes.split(b"\n"):
        path, sep, text = line.partition(b"\0")
        if not sep:
            continue
        m = named.search(text)
        if m is not None:
            sym = by_bytes.get(m.group(m.lastgroup))
            if sym is not None:
                out.setdefault(_norm(path.decode("utf-8", "replace")), set()).add(sym)
    return out
