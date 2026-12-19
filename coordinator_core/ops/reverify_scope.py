"""Reverify scope: the tests covering a run's own changed files, and the pre_existing split.

``select_tests`` names the tests a delivery reverify runs for ``base..head``, and
``select_for_paths`` the same for an edited path list (the ``review.reverify`` list reply). Both
select touched tests + <= ``_SUITE_BOUND`` owners + <= ``TRIPWIRE_BOUND`` tripwires, the remainder
named in ``tripwires_not_selected``; ``split_pre_existing`` keeps a red that already fails at the base off the run's charge.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from coordinator_core.git.run import run_git
from coordinator_core.ops.review_token_index import RELATIVE_IMPORT
from coordinator_core.diff_scoped_tests import _TEST_FILE_RE, _read_testpaths, _under_testpaths

from coordinator_core.ops.review_tripwires import _by_basename, _names
from coordinator_core.pyimports import module_name_for_file, resolve_relative_module


def _module_files(module: str) -> List[str]:
    base = module.replace(".", "/")
    return [f"{base}.py", f"{base}/__init__.py"]


#: Most owner tests (beyond the touched ones) a reverify adds: past it the run holds the suite mutex like a suite run.
_SUITE_BOUND = 10

#: Most tripwire tests (importers, then literal namers, beyond the owned ones) a reverify selects; the rest are ``tripwires_not_selected``.
TRIPWIRE_BOUND = 15

_TEST_STEM_RE = re.compile(r"^test_(.+)\.py$")
_JS_TEST_STEM_RE = re.compile(r"^(.+)\.(?:test|spec)\.[jt]sx?$")
_JS_SOURCE_RE = re.compile(r"\.[jt]sx?$")
_PS_TEST_STEM_RE = re.compile(r"^(.+)\.Tests\.ps1$")
_PS_SOURCE_RE = re.compile(r"\.ps1$")
_JS_TEST_PATHSPECS = ("*.test.[jt]s", "*.test.[jt]sx", "*.spec.[jt]s", "*.spec.[jt]sx", "*.Tests.ps1")
#: Index key prefix keeping Pester stems apart from Python and JS/TS stems.
_PS_KEY = "ps1:"
#: Index key prefix keeping JS/TS stems apart from Python stems.
_JS_KEY = "js:"


def _changed_paths(repo_root: Path, base: str, head: str) -> List[str]:
    """Posix paths changed between ``base`` and ``head``, deletions excluded (one git spawn)."""
    if not base:
        raise ValueError("select_tests: base is unknown (None or empty)")
    proc = run_git(["diff", "--name-only", "--diff-filter=d", base, head], cwd=str(repo_root))
    if proc.returncode == 127:
        raise ValueError(f"select_tests: git diff spawn failed: {proc.stderr.strip()}")
    if proc.returncode != 0:
        raise ValueError(f"select_tests: git diff {base}..{head} failed: {proc.stderr.strip()}")
    return sorted({ln.strip() for ln in proc.stdout.splitlines() if ln.strip()})


def _is_js_test_file(path: str) -> bool:
    """True for a gate-free test file: JS/TS ``*.test|spec.[jt]sx?`` or Pester ``*.Tests.ps1``."""
    name = PurePosixPath(path).name
    return bool(_JS_TEST_STEM_RE.match(name) or _PS_TEST_STEM_RE.match(name))


def _is_selectable_source(path: str) -> bool:
    return path.endswith(".py") or bool(_JS_SOURCE_RE.search(path)) or bool(_PS_SOURCE_RE.search(path))


def _is_test_file(path: str, testpaths: List[str]) -> bool:
    """Python tests are gated on pytest ``testpaths``; JS/TS tests have none, so are never gated."""
    if _is_js_test_file(path):
        return True
    return bool(_TEST_FILE_RE.match(PurePosixPath(path).name)) and _under_testpaths(path, testpaths)


_IMPORT_RE = re.compile(
    r"^[ \t]*(?:from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+(\([^)]*\)|(?:[^\n\\]|\\\n)*)"
    r"|import[ \t]+((?:[^\n\\]|\\\n)*))",
    re.M,
)


def _imported(repo_root: Path, rel: str, sources: Set[str]) -> Set[str]:
    """The ``sources`` that an import statement in ``rel`` names.

    A regex scan of import statements, not an AST parse: parsing thousands of candidates costs
    seconds. A docstring line shaped like an import over-selects, never under-selects.
    """
    try:
        text = (repo_root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    return _imported_text(rel, text, sources)


def import_targets(rel: str, text: str) -> Set[str]:
    """Every module file `text` (the source of `rel`) imports, whatever the edited set."""
    hit: Set[str] = set()
    is_pkg = rel.rsplit("/", 1)[-1] == "__init__.py"
    here = module_name_for_file(rel)
    for m in _IMPORT_RE.finditer(text):
        wanted: List[str] = []
        if m.group(4) is not None:
            for part in m.group(4).replace("\\\n", " ").split(","):
                tok = part.split("#")[0].split()
                if tok:
                    wanted.extend(_module_files(tok[0]))
        else:
            dots, mod, names = m.group(1), m.group(2), m.group(3)
            base = (
                resolve_relative_module(mod, len(dots), here, is_pkg) if dots else (mod or None)
            )
            if not base:
                continue
            wanted.extend(_module_files(base))
            for part in names.replace("\\\n", " ").strip("()").split(","):
                tok = part.split("#")[0].split()
                if tok and tok[0] != "*":
                    wanted.extend(_module_files(f"{base}.{tok[0]}"))
        hit.update(wanted)
    return hit


def _imported_text(rel: str, text: str, sources: Set[str]) -> Set[str]:
    return import_targets(rel, text) & sources


def _tracked_test_index(repo_root: Path, testpaths: List[str]) -> Dict[str, List[str]]:
    """Basename stem -> tracked test files (one ``git ls-files`` spawn).

    Python tests sit under ``testpaths``; JS/TS ``*.test|spec.[jt]sx?`` files index under
    ``_JS_KEY`` + stem with no ``testpaths`` gate. Replaces ``map_source_to_tests``, which
    re-walks the whole tree on every call.
    """
    proc = run_git(["ls-files", "--", "*test_*.py", *_JS_TEST_PATHSPECS], cwd=str(repo_root))
    if proc.returncode != 0:
        raise ValueError(f"select_tests: git ls-files failed: {proc.stderr.strip()}")
    return _stem_index(proc.stdout.splitlines(), lambda rel: _under_testpaths(rel, testpaths))


def _stem_index(rels: Iterable[str], in_scope) -> Dict[str, List[str]]:
    """Basename stem -> test files among ``rels``; a Python test must satisfy ``in_scope``."""
    index: Dict[str, Set[str]] = {}
    for ln in rels:
        rel = ln.strip()
        if not rel:
            continue
        name = rel.rpartition("/")[2]
        ps = _PS_TEST_STEM_RE.match(name)
        if ps:
            index.setdefault(_PS_KEY + ps.group(1), set()).add(rel)
            continue
        js = _JS_TEST_STEM_RE.match(name)
        if js:
            index.setdefault(_JS_KEY + js.group(1), set()).add(rel)
            continue
        m = _TEST_STEM_RE.match(name)
        if m and in_scope(rel):
            index.setdefault(m.group(1), set()).add(rel)
    return {stem: sorted(paths) for stem, paths in index.items()}


def _mapped(index: Dict[str, List[str]], source: str) -> List[str]:
    stem = PurePosixPath(source).stem
    if _PS_SOURCE_RE.search(source):
        return index.get(_PS_KEY + stem, [])
    if _JS_SOURCE_RE.search(source):
        return index.get(_JS_KEY + stem, [])
    found = set(index.get(stem.replace("-", "_"), []))
    for qualified in _qualified_stems(source):
        found.update(index.get(qualified, []))
    return sorted(found)


def _qualified_stems(source: str) -> List[str]:
    """``<pkg>_<stem>`` names for a source: each suffix of its directory parts joined by ``_``, then the stem."""
    p = PurePosixPath(source)
    parts = [d.replace("-", "_") for d in p.parent.parts if d not in (".", "")]
    stem = p.stem.replace("-", "_")
    return ["_".join(parts[i:] + [stem]) for i in range(len(parts))]


def _test_dirs(source: str, testpaths: Iterable[str]) -> List[str]:
    """Directories that may hold a test for ``source``: beside it, its ``tests/`` child, and the tests trees.

    The tests trees are each ``testpaths`` entry (else ``tests``), plus ``tests``, each with every prefix and
    suffix of the source's directory parts below it (``ops/corpus/x.py`` -> ``tests/ops``, ``tests/corpus``, ...).
    """
    parts = [d for d in PurePosixPath(source).parent.parts if d not in (".", "")]
    parent = "/".join(parts)
    dirs = [parent, f"{parent}/tests" if parent else "tests"]
    roots = {"tests", *(t.strip("/") for t in testpaths if t.strip("/") and "*" not in t)}
    subs = {""} | {"/".join(parts[:i]) for i in range(1, len(parts) + 1)} | {"/".join(parts[i:]) for i in range(len(parts))}
    for root in sorted(roots):
        for sub in sorted(subs):
            dirs.append(f"{root}/{sub}" if sub else root)
    return list(dict.fromkeys(dirs))


def _name_matches(tstem: str, source: str) -> bool:
    stem = PurePosixPath(source).stem.replace("-", "_")
    names = [stem, *_qualified_stems(source)]
    return any(tstem == n or tstem.startswith(n + "_") for n in names)


def _leaves(sources: Iterable[str]) -> Set[str]:
    leaves = set()
    for src in sources:
        p = PurePosixPath(src)
        leaves.add(p.parent.name if p.stem == "__init__" else p.stem)
    leaves.discard("")
    return leaves


def _importers(repo_root: Path, sources: Set[str]) -> Dict[str, Set[str]]:
    """Tracked ``.py`` file -> the ``sources`` it imports: one ``git grep`` prefilter, regex-confirmed."""
    leaves = _leaves(sources)
    if not leaves:
        return {}
    alt = "|".join(re.escape(leaf) for leaf in sorted(leaves))
    # An import line naming a leaf, or a continuation line of a parenthesised import list carrying one.
    pattern = (
        rf"^[[:space:]]*(from|import)[[:space:]][^#]*(^|[^[:alnum:]_])({alt})([^[:alnum:]_]|$)"
        rf"|^[[:space:]]+([A-Za-z_][A-Za-z_0-9]*([[:space:]]+as[[:space:]]+[A-Za-z_0-9]+)?[[:space:]]*,[[:space:]]*)*"
        rf"({alt})([[:space:]]+as[[:space:]]+[A-Za-z_0-9]+)?[[:space:]]*,?[[:space:]]*(#.*)?$"
    )
    proc = run_git(["grep", "-l", "-E", "-e", pattern, "--", "*.py"], cwd=str(repo_root))
    if proc.returncode not in (0, 1):
        raise ValueError(f"select_tests: git grep failed: {proc.stderr.strip()}")
    out: Dict[str, Set[str]] = {}
    for cand in (ln.strip() for ln in proc.stdout.splitlines()):
        if cand and cand not in sources:
            hit = _imported(repo_root, cand, sources)
            if hit:
                out[cand] = hit
    return out


def _untracked_adjacent_tests(
    repo_root: Path, sources: Set[str], known: Set[str], in_scope, testpaths: Iterable[str] = (),
) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """On-disk ``test_*.py`` files beside a changed ``.py`` source that the tracked index lacks (no git spawn).

    Scans only each source's own directory and its ``tests/`` child. Returns ``(stem_mapped, importers)``:
    source -> tests named ``test_<stem>.py`` / ``test_<stem>_*.py``, and test -> sources it imports.
    A file in ``known`` or failing ``in_scope`` is skipped.
    """
    stem_mapped: Dict[str, Set[str]] = {}
    importers: Dict[str, Set[str]] = {}
    py_sources = {s for s in sources if s.endswith(".py")}
    candidates: Dict[str, List[Tuple[str, str]]] = {}

    def candidates_in(d: str) -> List[Tuple[str, str]]:
        if d not in candidates:
            found: List[Tuple[str, str]] = []
            try:
                with os.scandir(repo_root / d if d else repo_root) as entries:
                    named = [(e.name, _TEST_STEM_RE.match(e.name)) for e in entries if e.is_file()]
            except OSError:
                named = []
            for name, m in named:
                if m is None:
                    continue
                rel = f"{d}/{name}" if d else name
                if rel not in known and rel not in py_sources and in_scope(rel):
                    found.append((rel, m.group(1)))
            candidates[d] = found
        return candidates[d]

    seen: Set[str] = set()
    for src in sorted(py_sources):
        parent = PurePosixPath(src).parent.as_posix()
        parent = "" if parent == "." else parent
        near = (parent, f"{parent}/tests" if parent else "tests")
        for d in _test_dirs(src, testpaths):
            for rel, tstem in candidates_in(d):
                named = _name_matches(tstem, src)
                if named:
                    stem_mapped.setdefault(src, set()).add(rel)
                if rel not in seen and (named or d in near):
                    seen.add(rel)
                    hit = _imported(repo_root, rel, py_sources)
                    if hit:
                        importers[rel] = hit
    return stem_mapped, importers


def select_tests(repo_root: Path, base: str, head: str = "HEAD") -> dict:
    """The touched test files plus the direct test owners of each touched source file, plus capped tripwires.

    Selection rule: touched tests, plus at most ``_SUITE_BOUND`` owner tests, plus at most
    ``TRIPWIRE_BOUND`` tripwires. A direct owner is the stem-mapped test of a changed module, or a
    test file importing it (stem-mapped first; touched tests always kept); a non-test importer's own
    tests are never pulled in. A tripwire is an importing test that is not in ``tests`` (importers
    first, same package as an edited source first, then sorted). Untracked test files beside a changed
    source (its directory and ``tests/``) count as candidates, so a directory git tracks nothing else in
    still selects its adjacent tests.

    Returns ``{"tests": sorted posix paths, "changed": posix paths, "fully_mapped": bool,
    "notice": str, "tripwires": ranked posix paths, "tripwires_not_selected": ranked posix paths}``.
    ``tripwires`` holds the first ``TRIPWIRE_BOUND`` of the tripwires and never a file in ``tests``;
    ``tripwires_not_selected`` is the rest, plus any owner dropped by the owner bound. ``notice`` is
    empty unless an owner or tripwire bound dropped something.
    ``fully_mapped`` is False when a changed non-test ``.py`` or ``.js/.ts`` source has no mapped or importing test.
    Raises ``ValueError`` when ``base`` is unknown or the diff fails; never an empty set for that.
    """
    repo_root = Path(repo_root)
    changed = _changed_paths(repo_root, base, head)
    root = str(repo_root)
    testpaths = _read_testpaths(root)
    tests: Set[str] = set()
    changed_src: Set[str] = set()
    index = _tracked_test_index(repo_root, testpaths)
    for path in changed:
        if not _is_selectable_source(path):
            continue
        if _is_test_file(path, testpaths):
            tests.add(path)
        else:
            changed_src.add(path)
    touched = set(tests)
    py_src = {p for p in changed_src if p.endswith(".py")}
    importers = _importers(repo_root, py_src)
    known = {rel for rels in index.values() for rel in rels} | set(changed)
    adj_mapped, adj_importers = _untracked_adjacent_tests(
        repo_root, py_src, known, lambda rel: not testpaths or _under_testpaths(rel, testpaths), testpaths
    )
    adjacent = set(adj_importers) | {t for ts in adj_mapped.values() for t in ts}
    importers.update(adj_importers)
    importing_tests = {imp for imp in importers if _is_test_file(imp, testpaths) or imp in adjacent}
    picked = _pick(
        touched, changed_src,
        lambda p: _mapped(index, p) + sorted(adj_mapped.get(p, ())),
        importers, importing_tests,
        lambda imp: _is_test_file(imp, testpaths) or imp in adjacent,
    )
    return {
        "tests": picked["owned"],
        "changed": changed,
        "fully_mapped": picked["fully_mapped"],
        "notice": picked["notice"],
        "tripwires": picked["tripwires"],
        "tripwires_not_selected": picked["tripwires_not_selected"],
    }


def _test_package(test: str) -> str:
    parent = PurePosixPath(test).parent
    return (parent.parent if parent.name == "tests" else parent).as_posix()


def _pick(
    touched: Set[str], changed_src: Set[str], mapped_for, importers: Dict[str, Set[str]],
    importing_tests: Set[str], is_test, namers: Iterable[str] = (),
) -> dict:
    """The shared ranking behind ``select_tests`` and ``select_for_paths``.

    ``owned`` is touched plus the first ``_SUITE_BOUND`` owners; the tripwire pool is every importing
    test, ``namers`` and dropped owner not in ``owned``, ranked importers first, then same package as
    an edited source, then path, and cut at ``TRIPWIRE_BOUND``.
    """
    mapped: Set[str] = set()
    fully_mapped = True
    for path in sorted(changed_src):
        found = set(mapped_for(path))
        mapped.update(found)
        if not found:
            tests_dir = PurePosixPath(path).parent / "tests"
            found = {
                imp for imp, hit in importers.items()
                if path in hit and PurePosixPath(imp).parent == tests_dir and is_test(imp)
            }
            mapped.update(found)
        if not found:
            fully_mapped = False
    extras = sorted(mapped - touched) + sorted(importing_tests - touched - mapped)
    kept = extras[:_SUITE_BOUND]
    owned = touched | set(kept)
    pool = (set(importing_tests) | set(namers) | set(extras[_SUITE_BOUND:])) - owned
    src_dirs = {PurePosixPath(p).parent.as_posix() for p in changed_src}
    ranked = sorted(pool, key=lambda t: (t not in importing_tests, _test_package(t) not in src_dirs, t))
    tripwires, not_selected = ranked[:TRIPWIRE_BOUND], ranked[TRIPWIRE_BOUND:]
    notices = []
    if len(extras) > len(kept):
        notices.append(
            f"reverify selection narrowed: {len(touched) + len(extras)} test files would run, over the "
            f"{_SUITE_BOUND}-owner-file bound; kept {len(touched)} touched and {len(kept)} owner tests, "
            f"dropped {len(extras) - len(kept)} owner tests (importers or stem-mapped); quote this notice with any pass."
        )
    if not_selected:
        notices.append(
            f"reverify tripwires capped at {TRIPWIRE_BOUND}: {len(not_selected)} more test files are in "
            f"tripwires_not_selected; report them as not run, never as passed."
        )
    return {
        "owned": sorted(owned),
        "fully_mapped": fully_mapped,
        "notice": " ".join(notices),
        "tripwires": tripwires,
        "tripwires_not_selected": not_selected,
    }


def _foreign_withheld_tests(
    root: Path, tests: Iterable[str], own: Iterable[str], run_id: str = "",
) -> Set[str]:
    """The `tests` (a candidate, not an edited path) whose only difference from HEAD is a still-halted run's withheld
    delta; such a test never joins a selection. `run_id` (when known) keeps that run's own paths out of the foreign set.
    Spawns git only when a dirty candidate exists."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _foreign_withheld_only

    candidates = sorted(set(tests))
    return _foreign_withheld_only(root, run_id, candidates, own=set(own)) if candidates else set()


def select_for_paths(
    repo_root: Path, paths: Iterable[str], test_bytes: Iterable[Tuple[str, bytes]],
    namers: Iterable[str] = (), imports: Optional[Mapping[str, Iterable[str]]] = None,
    run_id: str = "",
) -> dict:
    """The owned tests and capped tripwires for an edited path list, spawn-free (no git, no sha range).

    Same rule as ``select_tests`` (touched + <= ``_SUITE_BOUND`` owners + <= ``TRIPWIRE_BOUND``
    tripwires) over ``paths``. ``test_bytes`` is one pass of ``(path, bytes)`` over the tracked test
    modules (``review_tripwires._tracked_test_bytes``): each is checked once for importing a changed
    module and for a string literal naming a path, so the scan costs one read of the tests. ``namers``
    adds literal-naming tests found elsewhere (a created path's tree walkers). Importers rank before
    namers. With no pytest ``testpaths``, every scanned ``test_*.py`` is in scope.
    Returns ``{"owned", "tripwires", "tripwires_not_selected", "notice"}``; a path that is gone is skipped.
    """
    root = Path(repo_root)
    testpaths = _read_testpaths(str(root))

    def in_scope(rel: str) -> bool:
        return not testpaths or _under_testpaths(rel, testpaths)

    def is_test(rel: str) -> bool:
        return _is_js_test_file(rel) or (bool(_TEST_FILE_RE.match(PurePosixPath(rel).name)) and in_scope(rel))

    touched: Set[str] = set()
    changed_src: Set[str] = set()
    for path in sorted({p for p in paths if p}):
        if not _is_selectable_source(path) or not (root / path).is_file():
            continue
        (touched if is_test(path) else changed_src).add(path)
    importers: Dict[str, Set[str]] = {}
    named = sorted({p for p in paths if p})
    found: Set[str] = set(namers)
    scanned: List[str] = []
    py_src = {p for p in changed_src if p.endswith(".py")}
    needles = [leaf.encode("utf-8") for leaf in sorted(_leaves(py_src))]
    by_base = _by_basename(named)
    for rel, data in test_bytes:
        scanned.append(rel)
        if not data:
            continue
        if by_base and _names(data, by_base):
            found.add(rel)
        # A relative import can name a sibling without its leaf appearing anywhere in the module.
        if (
            needles
            and imports is None
            and is_test(rel)
            and rel not in changed_src
            and (any(n in data for n in needles) or RELATIVE_IMPORT.search(data))
        ):
            try:
                hit = _imported_text(rel, data.decode("utf-8"), py_src)
            except UnicodeDecodeError:
                continue
            if hit:
                importers[rel] = hit
    for rel, targets in (imports or {}).items():
        hit = set(targets) & py_src
        if hit and rel not in changed_src and is_test(rel):
            importers[rel] = hit
    index = _stem_index(scanned, in_scope)
    adj_mapped, adj_importers = _untracked_adjacent_tests(
        root, py_src, set(scanned) | set(named), in_scope, testpaths
    )
    importers.update(adj_importers)
    mapped_of = lambda p: _mapped(index, p) + sorted(adj_mapped.get(p, ()))  # noqa: E731
    foreign = _foreign_withheld_tests(
        root, {*importers, *found, *(t for p in changed_src for t in mapped_of(p))} - set(named), named, run_id,
    )
    if foreign:
        importers = {k: v for k, v in importers.items() if k not in foreign}
        found -= foreign
    picked = _pick(
        touched, changed_src,
        lambda p: [t for t in mapped_of(p) if t not in foreign],
        importers, set(importers), is_test, found,
    )
    return {
        "owned": picked["owned"],
        "tripwires": picked["tripwires"],
        "tripwires_not_selected": picked["tripwires_not_selected"],
        "notice": picked["notice"],
    }


def existing_at_head(repo_root: Path, paths: Iterable[str]) -> Set[str]:
    """Those of ``paths`` that name a non-directory entry in the ``HEAD`` tree, read in-process (no spawn).
    An unreadable HEAD tree verifies nothing, so every path is returned: a selection is never dropped unverified."""
    from coordinator_core.git.git_state import read_tree_spine

    wanted = sorted({p for p in paths if p})
    if not wanted:
        return set()
    spine = read_tree_spine(repo_root, wanted)
    if spine is None:
        return set(wanted)
    found: Set[str] = set()
    for p in wanted:
        parent, _, name = p.rpartition("/")
        entry = spine.get(parent, {}).get(name)
        if entry is not None and entry[0] != 0o040000:
            found.add(p)
    return found


def split_pre_existing(failing: Iterable[str], failing_at_base: Iterable[str]) -> dict:
    """Split ``failing`` into run-charged reds and ``pre_existing`` ones that also fail at the base."""
    at_base = set(failing_at_base)
    charged: List[str] = []
    pre: List[str] = []
    for node in failing:
        (pre if node in at_base else charged).append(node)
    return {"failing": charged, "pre_existing": pre}
