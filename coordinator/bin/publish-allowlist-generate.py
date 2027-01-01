#!/usr/bin/env python3
"""coordinator/bin/publish-allowlist-generate.py — derives field 7 (the
allowlist CSV) of the two publish-mirror rows in
`setup/publish-targets.portable` from `setup/publish-allowlist-declarations.
yaml`, mechanically, rather than by hand-edit.

Purpose: `setup/publish-targets.portable`'s field 7 has drifted silently
before (2026-08-19: 708 inclusions against 948 tracked, withholding 240 CLIs
including the warm engine's own operator stop hatch) because nothing forced
every git-tracked top-level name under a row's source dir to be CLASSIFIED —
admitted or denied — before the file was hand-edited. This script closes that
gap for both mirror rows (the toplevel row and
`agent-klabauter-coordinator-bin`):
it reads `setup/publish-allowlist-declarations.yaml`'s `deny` list for a row
and regenerates the row's field-7 CSV as `sorted(tracked - deny)` followed by
the row's EXISTING `!`-prefixed narrow exclusions carried over verbatim (this
script never re-derives the deny-segment/fixture-tree narrows already
hand-authored on the row — see each row's own comment block in
`setup/publish-targets.portable` for those).

POLARITY — inverted 2026-09-01 by PM ruling; AC15 went with it. Admission is
`tracked - deny`, so an unclassified tracked name PUBLISHES rather than being
withheld. What that costs, what it provably did not move, and the one hazard
it creates (a new `coordinator/bin` CLI whose closure reaches a denied
package) are recorded once in
`docs/decisions/DR-the-publish-allowlist-became-a-denylist.md` — including
why a grep for `--verify-bin-deny` finds no caller when the detector is a
`cadence`-marked test calling `derive_bin_deny` directly.

Never enumerates the filesystem (`os.walk`) as the mechanism that DISCOVERS
what a row could ship — `git ls-files` only, so an untracked `.bak` sitting
in a source dir can never surface as a candidate allowlist entry. Enumeration
inside a value the declarations already named (verifying an include-root's
own membership is real, non-empty, tracked content) is fine; enumeration AS
the classifier is exactly the hazard AC10 forbids (see the plan; also why
this script never imports `coordinator_core.ops` or roots anything at the op
registry — `percolate.run` / `percolate.validate_store` are eagerly imported
by `ops/__init__.py`, and importing that package here would silently re-admit
the never-published `percolate` package via a "trustworthy" derived path).

Two AC9 contract roots are asserted present under their declared,
directory-granular include-root parent on every run, for the engine row
only, hard-erroring (never merely warning) if either is missing:
    - `frontmatter/schema_validate.py` (DoE resolves it BY FILE PATH)
    - `contract/cockpit_schema/emit_schema.py` (claude-central-em's sole
      regeneration path for their frozen schema)
Both sit under an already-admitted directory (`frontmatter`, `contract`)
precisely because AC9 requires directory-granular emission for the seven
sibling-visible names — a future edit that narrows either directory entry to
individual files could silently drop these two with a green mirror suite and
a broken box; this assertion is what turns that drop into a hard failure
here instead.

Usage:
    publish-allowlist-generate.py            regenerate both rows' field 7 in
                                              place, print a per-row diff
                                              summary (names added/removed).
    publish-allowlist-generate.py --check    exit 0 if the freshly generated
                                              CSV equals what is already on
                                              disk for both rows (idempotent),
                                              exit 1 and print the divergence
                                              otherwise. Writes nothing.
    publish-allowlist-generate.py
        --verify-bin-deny                    exit 0 if every bin-row CLI whose
                                              coordinator_core import closure
                                              reaches an engine-row-denied
                                              package or a withheld
                                              coordinator/lib module is covered
                                              by the bin row's `deny`; exit 1
                                              naming the offenders. Off by
                                              default — see `derive_bin_deny`'s
                                              docstring for why this walk is
                                              not on this script's hot path.
                                              Was a separate CLI
                                              (`verify-bin-deny.py`, deleted
                                              2026-09-01): cost-placement is a
                                              property of when code runs, not
                                              which file it lives in, and a
                                              flag not passed costs the same
                                              zero as a CLI not invoked.

Negative-spec:
    - Does NOT run the bin row's reachability-import closure on `--check` or
      the default (write) path. `derive_bin_deny` / `_assert_bin_deny_covers_
      derived` live here, beside the declarations they read, and are reachable
      only via `--verify-bin-deny`, off by default — see `derive_bin_deny`'s
      docstring for why the ~3.1s walk is charged to the act of adding a bin
      entrypoint rather than to every run of this generator.

      The ORIGINAL negative-spec here claimed the closure need not be
      re-derived because it is "a rule that does not change between runs unless
      a human re-authors the yaml". That was true of the RULE and false of its
      OUTPUT: the output changes whenever anyone adds a `coordinator/bin` CLI,
      which is exactly when nobody re-authors the yaml. Frozen output was safe
      only because an unclassified name hard-errors under an allowlist; under
      the ratified deny-by-default inversion the same CLI would publish and
      raise ImportError on an OSS clone. So the derivation exists now — just
      not on this script's hot paths.
    - Does NOT touch the declarations yaml. It is this script's INPUT, hand-
      authored, never generated output — see that file's own header.
    - Does NOT run a publish round or touch `coordinator/lib/percolate/*`.
      Regenerating field 7 is authoring, not publishing.

Spec backlink: docs/plans/2026-08-20-the-publish-allowlist-stops-being-hand-m.md
               chunk C4 (AC8, AC9, AC10, AC11, AC12, AC15).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PORTABLE_PATH = _REPO_ROOT / "setup" / "publish-targets.portable"
_DECLARATIONS_PATH = _REPO_ROOT / "setup" / "publish-allowlist-declarations.yaml"

#: `--ref <sha>`: the commit whose portable, declarations and tracked set are read,
#: so neither a check nor a regen sees a peer's uncommitted working-tree edit or
#: staged index change. A regen still writes the portable to the working tree.
#: Python sources parsed for bin-deny derivation are still read from the working tree.
_SOURCE_REF: Optional[str] = None


def _git_out(args: List[str], repo_root: Optional[Path] = None) -> str:
    import subprocess

    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root or _REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _read_source(path: Path) -> str:
    if _SOURCE_REF is None:
        return path.read_text(encoding="utf-8")
    rel = path.resolve().relative_to(_REPO_ROOT.resolve()).as_posix()
    return _git_out(["show", f"{_SOURCE_REF}:{rel}"])

# Field 7 of `setup/publish-targets.portable` is regenerated from the declarations
# yaml; the pipe-delimited table has no place for a stamp.
GENERATES = [
    {
        "artifact": "setup/publish-targets.portable",
        "stamp_key": "generated_at",
        "sources": ["setup/publish-allowlist-declarations.yaml"],
    },
]
UNSTAMPED_BY_DESIGN = ["setup/publish-targets.portable"]

#: `(row_name, source_subdir)` — the two rows this script derives field 7 for.
_ROWS: List[Tuple[str, str]] = [
    ("agent-klabauter", "coordinator_core"),
    ("agent-klabauter-coordinator-bin", "coordinator/bin"),
]

#: Field index of the allowlist CSV in a `publish-targets.portable` row —
#: `name|mode|dest_sigil|source_subdir|dest_subdir|native_slugs|allowlist`.
_ALLOWLIST_FIELD = 6

#: AC9 — directory-granular sibling-visible names. Narrowing any of these to
#: file granularity is the exact hazard this constant's callers guard
#: against (see module docstring).
_DIRECTORY_GRANULAR_NAMES = frozenset(
    {"hooks", "ops", "write_guards", "bash_guards", "frontmatter", "session", "contract"}
)

#: AC9 — explicit contract roots no import closure can discover, asserted
#: present under their declared directory-granular parent on every run.
#: `(repo-relative path, owning include-root parent name)`.
_CONTRACT_ROOTS: List[Tuple[str, str]] = [
    ("coordinator_core/frontmatter/schema_validate.py", "frontmatter"),
    ("coordinator_core/contract/cockpit_schema/emit_schema.py", "contract"),
]


#: The bin row's rule, restated once: a top-level CLI whose `coordinator_core.*`
#: import closure reaches a package the ENGINE row denies cannot ship, because a
#: published bin CLI importing a package the mirror's engine row never carries
#: raises ImportError on an OSS clone the instant it runs. The denied set is read
#: from the engine row's own `deny` at runtime, never duplicated here — two
#: spellings of "which packages are denied" is exactly the drift this file exists
#: to remove.
_BIN_ROW_NAME = "agent-klabauter-coordinator-bin"
_BIN_SOURCE_SUBDIR = "coordinator/bin"
_LIB_ROW_NAME = "agent-klabauter-coordinator-lib"
_LIB_SOURCE_SUBDIR = "coordinator/lib"


class GeneratorError(Exception):
    """A row's declarations do not cover its tracked top-level names, or a
    disjointness/contract-root invariant failed — always hard, never a
    warning (AC15's "deny-by-default... not opt-out")."""


def _git_ls_files(subdir: str, pending: Tuple[str, ...] = (), repo_root: Optional[Path] = None) -> List[str]:
    """Tracked paths under `subdir`, plus any `pending` repo-relative paths that
    live under it. `pending` names files the caller has just written and is about
    to track — the only way an untracked file can reach a derivation, and only by
    being named explicitly (never by enumerating the filesystem)."""
    if _SOURCE_REF is None:
        out = _git_out(["ls-files", "--", subdir], repo_root)
    else:
        out = _git_out(["ls-tree", "-r", "--name-only", _SOURCE_REF, "--", subdir], repo_root)
    tracked = [line for line in out.splitlines() if line]
    prefix = subdir.rstrip("/") + "/"
    return tracked + [p for p in pending if p.startswith(prefix) and p not in tracked]


def _tracked_top_level_names(
    source_subdir: str, pending: Tuple[str, ...] = (), repo_root: Optional[Path] = None
) -> List[str]:
    """Distinct top-level names directly under `source_subdir`, from
    `git ls-files` only (never the filesystem — see module docstring)."""
    prefix_depth = len(Path(source_subdir).parts)
    names = set()
    for rel_posix in _git_ls_files(source_subdir, pending, repo_root):
        parts = Path(rel_posix).parts
        if len(parts) <= prefix_depth:
            continue
        names.add(parts[prefix_depth])
    return sorted(names)


def _load_declarations(declarations_path: Optional[Path] = None) -> Dict:
    import yaml

    data = yaml.safe_load(_read_source(declarations_path or _DECLARATIONS_PATH))
    if not isinstance(data, dict) or "rows" not in data:
        raise GeneratorError(
            f"{_DECLARATIONS_PATH} does not carry a top-level 'rows' mapping"
        )
    return data["rows"]


def _row_declarations(rows: Dict, row_name: str) -> List[str]:
    """The row's `deny` list — the ONLY membership declaration a row carries.

    `include_root` was a literal enumeration of everything else (184 names on
    the engine row, 951 on the bin row) and is gone: it is now DERIVED as
    `tracked - deny` by `_derive_row`. See this module's docstring for the
    ruling and why the enumeration was the thing that had to go."""
    row = rows.get(row_name)
    if row is None:
        raise GeneratorError(f"{_DECLARATIONS_PATH} declares no '{row_name}' row")
    deny_entries = row.get("deny") or []
    return sorted(
        entry["name"] if isinstance(entry, dict) else entry for entry in deny_entries
    )


def _row_admits(rows: Dict, row_name: str) -> Dict[str, List[str]]:
    """Per-deny-entry carve-ins: `{denied top-level name: [package-relative
    posix files]}`. An entry's optional `admit:` list names the only files of
    that denied package that may ship. The list is explicit: no pattern, no
    closure-derived rule, so each new admission is a new declaration."""
    admits: Dict[str, List[str]] = {}
    for entry in (rows.get(row_name) or {}).get("deny") or []:
        if isinstance(entry, dict) and entry.get("admit"):
            admits[entry["name"]] = sorted(entry["admit"])
    return admits


def _existing_row_line(portable_text: str, row_name: str) -> Tuple[int, str]:
    lines = portable_text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.startswith(f"{row_name}|"):
            return idx, line
    raise GeneratorError(f"{_PORTABLE_PATH} declares no '{row_name}' row")


def _existing_exclusions(row_line: str) -> List[str]:
    fields = row_line.rstrip("\n").split("|")
    if len(fields) <= _ALLOWLIST_FIELD:
        raise GeneratorError(f"row line does not carry an allowlist field: {row_line!r}")
    entries = [e for e in fields[_ALLOWLIST_FIELD].split(",") if e]
    return [e for e in entries if e.startswith("!")]


#: Path -> parsed `ast.Module` (or `None` for an unparseable file), keyed by
#: absolute path. `_core_module_imports` is called once per file per closure
#: visit and closures overlap heavily (many bin CLIs share transitive
#: dependencies), so caching the parse — not just the derived ref set, since
#: the ref set also depends on the caller-supplied `package` argument — is
#: what removes the redundant re-`ast.parse` cost. See `derive_bin_deny`'s
#: docstring for the measured effect.
_PARSE_CACHE: Dict[Path, object] = {}


def _parse_cached(path: Path):
    import ast

    if path not in _PARSE_CACHE:
        try:
            _PARSE_CACHE[path] = ast.parse(
                path.read_text(encoding="utf-8", errors="replace"), filename=str(path)
            )
        except (SyntaxError, OSError):
            _PARSE_CACHE[path] = None
    return _PARSE_CACHE[path]


def _with_parents(refs: "set", expand: "frozenset") -> "set":
    """`refs` plus every parent package of a ref whose top level is in
    `expand`: importing a submodule runs each parent `__init__.py`."""
    out = set(refs)
    for ref in refs:
        parts = ref.split(".")
        if parts[0] in expand:
            out.update(".".join(parts[:i]) for i in range(1, len(parts)))
    return out


def _core_module_imports(path: Path, package: str = "", expand: "frozenset" = frozenset()) -> "set":
    """Every `coordinator_core` dotted remainder `path` imports. Deliberately
    NOT guard-aware: an import this walk skips is an edge the derivation cannot
    see, and for a deny rule the safe direction is to over-collect edges (a
    CLI wrongly denied fails to publish, recoverably) rather than under-collect
    (a CLI wrongly published is dead on import on a clone).

    `package` is `path`'s own dotted `coordinator_core` package name (the
    enclosing package for a regular module, or the package's own name for an
    `__init__.py`), used to resolve `node.level` (a relative import) to an
    absolute dotted remainder. Left empty for a file outside `coordinator_core`
    (a `coordinator/bin` entrypoint), where a relative import cannot reach
    `coordinator_core` and resolving one is meaningless.

    A relative import is NOT a lesser edge than an absolute one: `node.level`
    is nonzero for exactly `from . import x` / `from .mod import y`, and
    `coordinator_core` uses these throughout (`bash_guards`, `spawn_policy`,
    `message_register`, `ops`, and others). Dropping them was itself an
    under-collection this function's own docstring forbids.

    For a package whose top level is in `expand`, each name of a
    `from <package> import <name>` is also recorded as `<package>.<name>`, so
    the caller can tell which file of that package the import needs."""
    tree = _parse_cached(path)
    if tree is None:
        return set()
    import ast

    refs = set()
    pkg_parts = package.split(".") if package else []

    def from_module(mod: str, names) -> None:
        refs.add(mod)
        if mod.split(".", 1)[0] not in expand:
            return
        file = _module_file_and_package(mod)[0]
        if file is not None and file.name == "__init__.py":
            refs.update(f"{mod}.{alias.name}" for alias in names)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                if not pkg_parts or node.level > len(pkg_parts):
                    # Climbs above what `package` can resolve (e.g. a level-2
                    # relative import from a top-level package) -- no
                    # coordinator_core-rooted target to name; drop rather than
                    # guess.
                    continue
                base = pkg_parts[: len(pkg_parts) - node.level + 1]
                if node.module:
                    from_module(".".join(base + node.module.split(".")), node.names)
                elif base:
                    # `from . import x[, y, ...]` -- module is None, level 1
                    # (or higher): each imported name IS a submodule/attribute
                    # of the resolved base package.
                    for alias in node.names:
                        refs.add(".".join(base + [alias.name]))
                continue
            if not node.module:
                continue
            if node.module == "coordinator_core":
                for alias in node.names:
                    refs.add(alias.name)
            elif node.module.startswith("coordinator_core."):
                from_module(node.module[len("coordinator_core.") :], node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("coordinator_core."):
                    refs.add(alias.name[len("coordinator_core.") :])
    return refs


def _module_file_and_package(mod: str) -> Tuple[object, str]:
    """The file `mod` (a dotted `coordinator_core` remainder) resolves to,
    and the dotted package name to resolve THAT file's own relative imports
    against. `(None, "")` if `mod` names no file under `coordinator_core`
    (e.g. it is an imported NAME, not a module -- `closure()`'s existing
    fallback for that case is unchanged)."""
    base = Path(*mod.split("."))
    init_candidate = _REPO_ROOT / "coordinator_core" / base / "__init__.py"
    if init_candidate.is_file():
        return init_candidate, mod
    file_candidate = (_REPO_ROOT / "coordinator_core" / base).with_suffix(".py")
    if file_candidate.is_file():
        package = mod.rsplit(".", 1)[0] if "." in mod else ""
        return file_candidate, package
    return None, ""


def _make_closure(known: "set", expand: "frozenset" = frozenset()) -> "Callable[[str], set]":
    """Build a `closure(mod) -> set` reachable-package-name function (full
    dotted names for packages in `expand`, top-level names otherwise) that is
    safe against import cycles in `coordinator_core` (P2,
    coordinatorcode-reviewer.a8adfc8a37d0c78b6). 59 real cycles exist in the
    current tree (`ops.fleet._common` <-> `ops.queue_append`, `ipc` <->
    `ops._registry_map`, `warm.engine_root` <-> `warm.skew`, and more) —
    reachable from bin CLIs, not merely theoretical.

    A plain memoized recursive walk (the prior implementation) writes an
    in-progress empty-set sentinel into its memo before recursing, so a back
    edge inside a cycle can read that sentinel back as if it were the
    module's COMPLETE reached-set — silently under-collecting for whichever
    caller's memo entry gets finalized from the incomplete value, and because
    memoization is permanent, a later, unrelated top-level closure() call can
    reuse the same wrong cached value. This is Tarjan's strongly-connected-
    components algorithm instead: every module in a cycle is grouped into one
    SCC, the SCC's reached-set is computed as the union of ALL its members'
    direct edges plus every already-known(*) external SCC's reached-set, and
    `closure(mod)` returns that SCC's set — correct regardless of which
    member of the cycle is entered first or which edge order `ast.walk`
    returns.

    (*) "already-known" is Tarjan's own guarantee: children are always fully
    resolved (finalized SCC, or still-open and folded into the same SCC as
    this frame) before a parent's SCC closes."""
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    on_stack: Dict[str, bool] = {}
    stack: List[str] = []
    counter = [0]
    scc_reached: Dict[int, "set"] = {}
    mod_scc: Dict[str, int] = {}
    next_scc_id = [0]

    def refs_of(mod: str) -> "set":
        path, package = _module_file_and_package(mod)
        if path is None:
            return set()
        return _with_parents(_core_module_imports(path, package, expand), expand)

    def name_of(ref: str) -> str:
        top = ref.split(".", 1)[0]
        return ref if top in expand else top

    def target_of(ref: str):
        if ref in known:
            return ref
        top = ref.split(".", 1)[0]
        return top if top in known else None

    def strongconnect(mod: str) -> None:
        indices[mod] = counter[0]
        lowlink[mod] = counter[0]
        counter[0] += 1
        stack.append(mod)
        on_stack[mod] = True

        for ref in refs_of(mod):
            target = target_of(ref)
            if target is None:
                continue
            if target not in indices:
                strongconnect(target)
                lowlink[mod] = min(lowlink[mod], lowlink[target])
            elif on_stack.get(target):
                lowlink[mod] = min(lowlink[mod], indices[target])

        if lowlink[mod] != indices[mod]:
            return

        scc_id = next_scc_id[0]
        next_scc_id[0] += 1
        component = []
        while True:
            w = stack.pop()
            on_stack[w] = False
            component.append(w)
            mod_scc[w] = scc_id
            if w == mod:
                break

        reached: "set" = set()
        for member in component:
            reached.add(name_of(member))
            for ref in refs_of(member):
                reached.add(name_of(ref))
                target = target_of(ref)
                if target is not None and target not in component:
                    reached |= scc_reached[mod_scc[target]]
        scc_reached[scc_id] = reached

    def closure(mod: str) -> "set":
        if mod not in mod_scc:
            strongconnect(mod)
        return scc_reached[mod_scc[mod]]

    return closure


def _import_names(path: Path, rel: str) -> "set":
    """Every absolute dotted name `rel` imports, `from a import b` giving both
    `a` and `a.b`; a relative import is resolved against `rel`'s directory."""
    tree = _parse_cached(path)
    if tree is None:
        return set()
    import ast

    names: "set" = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = Path(rel).parts
                base = ".".join([*parts[: len(parts) - node.level], *([base] if base else [])])
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _helper_modules() -> Dict[str, str]:
    """`{importable name: tracked file}` for `coordinator/lib` (dotted under
    `coordinator.lib` or bare via `sys.path`) and `coordinator/bin/lib`."""
    helpers: Dict[str, str] = {}
    for source, prefix in ((f"{_BIN_SOURCE_SUBDIR}/lib", "lib"), (_LIB_SOURCE_SUBDIR, "coordinator.lib")):
        for rel in _git_ls_files(source):
            if not rel.endswith(".py"):
                continue
            parts = list(Path(rel).relative_to(source).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if not parts:
                continue
            name = ".".join(parts)
            helpers.setdefault(name, rel)
            helpers[f"{prefix}.{name}"] = rel
    return helpers


def _withheld_lib_files(helpers: Dict[str, str]) -> "set":
    """The `coordinator/lib` files its mirror row does not publish: top-level
    name absent from field 7, or the path under a `!` exclusion."""
    lib_files = {rel for rel in helpers.values() if rel.startswith(_LIB_SOURCE_SUBDIR + "/")}
    if not lib_files:
        return set()
    _, line = _existing_row_line(_read_source(_PORTABLE_PATH), _LIB_ROW_NAME)
    entries = [e for e in line.rstrip("\n").split("|")[_ALLOWLIST_FIELD].split(",") if e]
    excluded = tuple(e[1:] for e in _existing_exclusions(line))
    withheld = set()
    for rel in lib_files:
        inner = rel[len(_LIB_SOURCE_SUBDIR) + 1 :]
        if inner.split("/")[0] not in entries or any(
            inner == e or inner.startswith(e + "/") for e in excluded
        ):
            withheld.add(rel)
    return withheld


def _helper_closure(rel: str, helpers: Dict[str, str], edges: Dict[str, "set"]) -> "set":
    """`rel` plus every helper module file it reaches by import. `edges` caches
    each file's direct helper imports across calls."""
    seen = {rel}
    todo = [rel]
    while todo:
        current = todo.pop()
        if current not in edges:
            names = _import_names(_REPO_ROOT / current, current)
            edges[current] = {helpers[name] for name in names if name in helpers}
        new = edges[current] - seen
        seen |= new
        todo.extend(new)
    return seen


def derive_bin_deny(rows: Dict) -> List[str]:
    """Derive the MECHANICAL half of the bin row's `deny` list.

    Returns the sorted names: the tracked `.py`/`.cmd`/
    `.ps1` members of every top-level bin CLI whose `coordinator_core` import
    closure reaches a package the engine row denies. A file on that package's
    `admit` list is published and does not count; any other module of the
    package, or an import that names no admitted file, does.

    A CLI also counts when it reaches, directly or through helper modules, a
    `coordinator/lib` file its mirror row withholds.

    This is the walk `setup/publish-allowlist-declarations.yaml` records as
    having been run once by hand on 2026-08-20 and frozen ever since. Frozen was
    safe under an allowlist — a later CLI reaching a denied package is
    unclassified, so this generator refuses and it cannot ship. It is NOT safe
    under deny-by-default, where the same CLI would publish and then ImportError
    on an OSS clone. Deriving it here is the precondition for that inversion.

    Measured 2026-09-01 (pre relative-import/cycle fix): ~3.1s own-CPU, 431
    top-level bin `.py` files, 883 modules parsed, 2 `git ls-files` spawns.
    Re-measured after coordinatorcode-reviewer.a8adfc8a37d0c78b6's P1
    (relative imports were silently dropped -- see `_core_module_imports`)
    and P2 (`closure()` memoization was not cycle-safe against the 59 real
    import cycles in this tree -- see `_make_closure`) fixes: ~3.6-3.8s
    own-CPU, 886 files parsed, same 20 derived names (the new edges reach no
    additional denied package on the CURRENT tree). Parsing is now cached by
    path (`_PARSE_CACHE`) rather than re-`ast.parse`d per visit -- measured
    to have negligible effect here (886 unique files parsed either way; the
    prior memoization already prevented most redundant closure() re-entry,
    so there was little redundant parsing to cache away). The added edges
    from following relative imports, not the parse, are what cost the extra
    ~0.5-0.7s. Paid only when `--verify-bin-deny` is passed — off this
    script's hot path (moved off `--check` at 05e05143fd after landing at
    2812ms there), since the set only changes when a `coordinator/bin`
    entrypoint is added.

    A content fingerprint over exactly these inputs was built to skip the walk
    and then DELETED, measured rather than reasoned: this repo's shared branch
    took 44 commits in one hour, 3 of them touching `coordinator_core` or
    `coordinator/bin` within 20 minutes, so the fingerprint missed essentially
    always and the cache bought nothing while adding a sidecar, a schema, and a
    second artifact that could itself go stale. Do not re-add one without first
    measuring the hit rate on a live shared branch — "it costs 0ms when it hits"
    is not the question; how often it hits is."""
    denied_packages = {
        (entry["name"] if isinstance(entry, dict) else entry).removesuffix(".py")
        for entry in (rows["agent-klabauter"].get("deny") or [])
    }
    admits = _row_admits(rows, "agent-klabauter")
    expand = frozenset(admits)
    admitted_modules = {
        ".".join([package, *Path(f).with_suffix("").parts]).removesuffix(".__init__")
        for package, files in admits.items()
        for f in files
        if f.endswith(".py")
    }

    core_files = _git_ls_files("coordinator_core")
    bin_files = _git_ls_files(_BIN_SOURCE_SUBDIR)

    known: "set" = set()
    for rel in core_files:
        parts = Path(rel).parts[1:]
        if not parts:
            continue
        if parts[-1].endswith(".py"):
            stem = parts[:-1] + (parts[-1][:-3],)
            known.add(".".join(stem))
            if stem[-1] == "__init__":
                known.add(".".join(stem[:-1]))
        for i in range(1, len(parts)):
            known.add(".".join(parts[:i]))

    top_level = sorted(
        p for p in bin_files if len(Path(p).parts) == 3 and p.endswith(".py")
    )
    tracked_names = {Path(p).parts[2] for p in bin_files if len(Path(p).parts) == 3}

    closure = _make_closure(known, expand)

    helpers = _helper_modules()
    withheld_lib = _withheld_lib_files(helpers)

    edges: Dict[str, "set"] = {}
    file_reached: Dict[str, "set"] = {}

    def reached_by(file: str) -> "set":
        if file not in file_reached:
            refs = _with_parents(_core_module_imports(_REPO_ROOT / file, "", expand), expand)
            file_reached[file] = set().union(*(closure(ref) for ref in refs))
        return file_reached[file]

    derived: "set" = set()
    for rel in top_level:
        files = _helper_closure(rel, helpers, edges)
        reached = set().union(*(reached_by(file) for file in files))
        if withheld_lib.intersection(files) or any(
            name.split(".", 1)[0] in denied_packages and name not in admitted_modules
            for name in reached
        ):
            stem = Path(rel).parts[2][:-3]
            derived |= {
                n
                for n in (f"{stem}.py", f"{stem}.cmd", f"{stem}.ps1")
                if n in tracked_names
            }

    return sorted(derived)


def _assert_bin_deny_covers_derived(rows: Dict) -> List[str]:
    """Assert every mechanically-derived bin deny name is present in the bin
    row's hand-authored `deny`. Returns the derived names.

    This is the AUTHORING-TIME half of the fix: the walk (cost recorded once,
    on `derive_bin_deny`) runs only under `--verify-bin-deny`, the act that
    can change the answer — adding a `coordinator/bin` entrypoint.

    It VERIFIES rather than REPLACES the authored list, deliberately. That list
    is a SUPERSET: 20 of its 32 entries are mechanical, and 12 are edges no AST
    walk can see (`coordinator-publish.py`'s `runpy.run_path`,
    `percolate-push.py`'s shell-out to `percolate-gate.py`) or conventions
    (`.percolate-ignore`, the top-level prose tests). Replacing the list with
    the derivation would silently drop those twelve — which is why the polarity
    inversion, when it lands, must keep a declared half rather than deriving
    everything.

    What it catches that nothing catches today: a NEW CLI whose closure reaches
    a denied package and that nobody noticed. Today that ships and raises
    ImportError on the first OSS clone to run it."""
    # No-op when the real rows are absent. `_ROWS`/`_DECLARATIONS_PATH` are
    # module-level constants the test harness monkeypatches to point at a
    # throwaway fixture repo (see coordinator/tests/
    # test_publish_allowlist_generate.py's header), and a fixture declares
    # neither production row. NOT a fail-open: both rows are present in the
    # real declarations file, and their absence there hard-errors in
    # `_row_declarations` before reaching here.
    if _BIN_ROW_NAME not in rows or "agent-klabauter" not in rows:
        return []

    derived = derive_bin_deny(rows)
    authored = set(rows[_BIN_ROW_NAME].get("deny") or [])
    missing = sorted(set(derived) - authored)
    if missing:
        raise GeneratorError(
            f"'{_BIN_ROW_NAME}': {len(missing)} name(s) whose "
            f"import closure reaches an engine-row-denied package or a withheld "
            f"coordinator/lib module are NOT in this "
            f"row's 'deny' — publishing them ships a CLI that raises ImportError "
            f"on a fresh clone the instant it runs: {missing}"
        )
    return derived


def _derive_row(
    rows: Dict,
    row_name: str,
    source_subdir: str,
    portable_text: str,
    pending: Tuple[str, ...] = (),
    repo_root: Optional[Path] = None,
) -> Dict:
    repo_root = repo_root or _REPO_ROOT
    tracked = _tracked_top_level_names(source_subdir, pending, repo_root)
    deny_names = _row_declarations(rows, row_name)

    # THE INVERSION (PM ruling, 2026-09-01). Admission is `tracked - deny`, not
    # an enumerated `include_root`. An unclassified name no longer hard-errors;
    # it publishes. See the module docstring for the ruling and its cost.
    include_root = sorted(set(tracked) - set(deny_names))

    # A denied package stays default-denied; its `admit:` files ship as nested
    # `<name>/<file>` entries, each of which must be a tracked file.
    tracked_files = {
        Path(rel).relative_to(source_subdir).as_posix()
        for rel in _git_ls_files(source_subdir, pending, repo_root)
    }
    carve_ins = []
    for denied, files in _row_admits(rows, row_name).items():
        for f in files:
            rel = f"{denied}/{f}"
            if rel not in tracked_files:
                raise GeneratorError(
                    f"'{row_name}': 'admit' entry {rel!r} under denied name "
                    f"{denied!r} is not a git-tracked file under "
                    f"'{source_subdir}' — the carve-in is stale or misspelled"
                )
            carve_ins.append(rel)
    include_root = sorted(include_root + carve_ins)

    stale = sorted(set(deny_names) - set(tracked))
    if stale:
        raise GeneratorError(
            f"'{row_name}': {len(stale)} name(s) in 'deny' are no longer "
            f"git-tracked under '{source_subdir}' — the declaration is stale "
            f"(renamed/removed upstream), remove or update it: {stale}"
        )

    if row_name == "agent-klabauter":
        for contract_path, owning_root in _CONTRACT_ROOTS:
            # Restated for the inverted polarity: under an enumeration this
            # asked "is the parent admitted?"; now admission is the default, so
            # the only way to lose the parent is to DENY it. Same guarantee,
            # opposite question.
            if owning_root in deny_names:
                raise GeneratorError(
                    f"'{row_name}': AC9 contract root {contract_path!r} depends on "
                    f"directory-granular admission of {owning_root!r}, which is in "
                    f"'deny' — this row can no longer carry it"
                )
            if owning_root not in tracked:
                raise GeneratorError(
                    f"'{row_name}': AC9 contract root {contract_path!r} depends on "
                    f"{owning_root!r}, which is not git-tracked under "
                    f"'{source_subdir}' — nothing admits it and this row cannot "
                    f"carry it"
                )
            if not (repo_root / contract_path).exists():
                raise GeneratorError(
                    f"'{row_name}': AC9 contract root {contract_path!r} is missing "
                    f"from disk — a silent drop here breaks a cross-repo consumer "
                    f"with no failing test in this repo"
                )
        denied_directory_granular = sorted(
            _DIRECTORY_GRANULAR_NAMES & set(deny_names)
        )
        untracked_directory_granular = sorted(_DIRECTORY_GRANULAR_NAMES - set(tracked))
        if denied_directory_granular or untracked_directory_granular:
            lost = sorted(set(denied_directory_granular) | set(untracked_directory_granular))
            raise GeneratorError(
                f"'{row_name}': AC9 directory-granular name(s) would not ship — "
                f"{lost} must be INCLUDED at directory granularity: roughly 30 "
                f"sibling-visible modules ship today only because these entries "
                f"are coarse, including sixteen hook handlers on every session's "
                f"hot path — siblings resolve the engine root and import "
                f"'coordinator_core.*' in their own process: {lost}"
            )

    idx, row_line = _existing_row_line(portable_text, row_name)
    # An exclusion naming nothing tracked is dead: the publish refuses an
    # exclusion that narrows no admitted path, so a deleted file must drop out.
    exclusions = [
        e for e in _existing_exclusions(row_line)
        if any(t == e[1:].rstrip("/") or t.startswith(e[1:].rstrip("/") + "/") for t in tracked_files)
    ]
    fields = row_line.rstrip("\n").split("|")
    new_csv = ",".join(sorted(include_root) + exclusions)
    fields[_ALLOWLIST_FIELD] = new_csv
    new_line = "|".join(fields) + "\n"

    old_inclusions = sorted(
        e for e in row_line.rstrip("\n").split("|")[_ALLOWLIST_FIELD].split(",")
        if e and not e.startswith("!")
    )
    added = sorted(set(include_root) - set(old_inclusions))
    removed = sorted(set(old_inclusions) - set(include_root))

    return {
        "line_index": idx,
        "old_line": row_line,
        "new_line": new_line,
        "added": added,
        "removed": removed,
        "tracked_count": len(tracked),
        "include_count": len(include_root),
        "deny_count": len(deny_names),
    }


def regenerate_portable(repo_root: Path, pending: Tuple[str, ...] = ()) -> str:
    """The `publish-targets.portable` text with field 7 re-derived for both rows
    of the tree at `repo_root`, `pending` counted as tracked. Writes nothing;
    raises `GeneratorError` when a row's declarations cannot cover its names."""
    rows = _load_declarations(repo_root / "setup" / "publish-allowlist-declarations.yaml")
    portable_text = (repo_root / "setup" / "publish-targets.portable").read_text(encoding="utf-8")
    lines = portable_text.splitlines(keepends=True)
    for row_name, source_subdir in _ROWS:
        d = _derive_row(rows, row_name, source_subdir, portable_text, pending, repo_root)
        lines[d["line_index"]] = d["new_line"]
    return "".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 0 if generation is idempotent against the file on disk; write nothing",
    )
    parser.add_argument(
        "--verify-bin-deny",
        action="store_true",
        help=(
            "exit 0 if every derived bin-row deny name is present in the "
            "authored 'deny' list; exit 1 naming the offenders. Asserts "
            "nothing about field 7, writes nothing."
        ),
    )
    parser.add_argument(
        "--pending",
        action="append",
        default=[],
        metavar="REPO_REL_PATH",
        help=(
            "repo-relative path just written and about to be tracked; counted as "
            "tracked for this derivation. Lets a generator that writes bin files "
            "(gen-launcher-shim) regenerate field 7 before the files are staged."
        ),
    )
    parser.add_argument(
        "--ref",
        metavar="COMMIT",
        help="read the portable, declarations and tracked set as of COMMIT (check and regen)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        metavar="DIR",
        help="derive and write against the tree at DIR instead of the one holding this script",
    )
    args = parser.parse_args(argv)
    global _SOURCE_REF, _REPO_ROOT, _PORTABLE_PATH, _DECLARATIONS_PATH
    if args.repo_root:
        _REPO_ROOT = args.repo_root.resolve()
        _PORTABLE_PATH = _REPO_ROOT / "setup" / "publish-targets.portable"
        _DECLARATIONS_PATH = _REPO_ROOT / "setup" / "publish-allowlist-declarations.yaml"
    _SOURCE_REF = args.ref
    pending = tuple(p.replace("\\", "/") for p in args.pending)

    if args.verify_bin_deny:
        rows = _load_declarations()
        try:
            derived = _assert_bin_deny_covers_derived(rows)
        except GeneratorError as exc:
            print(f"publish-allowlist-generate --verify-bin-deny: {exc}", file=sys.stderr)
            print(
                "  Remedy: add the named entries to "
                "setup/publish-allowlist-declarations.yaml's "
                "'agent-klabauter-coordinator-bin.deny' list, with the rationale "
                "at the point of enforcement.",
                file=sys.stderr,
            )
            print(
                "  Two sibling legs of the same complement, NOT checked here — run "
                "them too when adding a bin entrypoint:\n"
                "    forwarder parity:  pytest coordinator_core/test_bin_launcher_parity.py\n"
                "    classification:    coordinator/bin/publish-allowlist-generate.py --check",
                file=sys.stderr,
            )
            return 1
        print(
            f"publish-allowlist-generate --verify-bin-deny: {len(derived)} derived "
            f"name(s), all present in the bin row's deny list."
        )
        return 0

    rows = _load_declarations()
    portable_text = _read_source(_PORTABLE_PATH)

    try:
        derivations = [
            _derive_row(rows, row_name, source_subdir, portable_text, pending)
            for row_name, source_subdir in _ROWS
        ]
    except GeneratorError as exc:
        print(f"publish-allowlist-generate: {exc}", file=sys.stderr)
        return 1

    divergent = [d for d in derivations if d["old_line"] != d["new_line"]]

    if args.check:
        if divergent:
            for (row_name, _src), d in zip(_ROWS, derivations):
                if d["old_line"] == d["new_line"]:
                    continue
                print(f"'{row_name}' field 7 is stale:", file=sys.stderr)
                if d["added"]:
                    print(f"  + {len(d['added'])} added: {d['added']}", file=sys.stderr)
                if d["removed"]:
                    print(f"  - {len(d['removed'])} removed: {d['removed']}", file=sys.stderr)
            print(
                "Remedy: run coordinator/bin/publish-allowlist-generate.py without --check, "
                "then commit setup/publish-targets.portable.",
                file=sys.stderr,
            )
            return 1
        print("publish-allowlist-generate --check: field 7 is current for both rows.")
        return 0

    if divergent:
        lines = portable_text.splitlines(keepends=True)
        for d in derivations:
            lines[d["line_index"]] = d["new_line"]
        _PORTABLE_PATH.write_text("".join(lines), encoding="utf-8", newline="\n")

    for (row_name, _src), d in zip(_ROWS, derivations):
        print(
            f"{row_name}: {d['include_count']} included, {d['deny_count']} denied, "
            f"{d['tracked_count']} tracked."
        )
        if d["added"]:
            print(f"  + {len(d['added'])} added: {d['added']}")
        if d["removed"]:
            print(f"  - {len(d['removed'])} removed: {d['removed']}")
        if not d["added"] and not d["removed"]:
            print("  (no change)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
