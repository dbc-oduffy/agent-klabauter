"""Persisted, content-addressed corpus front end for the budgeted-path gate, on `_amp_scan_store`."""

from __future__ import annotations

import ast
import importlib
import pathlib
import sys

from coordinator_core.spawn_policy.detect import SpawnKind, SpawnSite
from coordinator_core.tests import _amp_scan_incremental as inc
from coordinator_core.tests import _amp_scan_store as store
from coordinator_core.tests import test_no_unbatched_per_item_git_spawn as gate
from coordinator_core.tests._amp_scan_incremental import IncrementalScanStats

Corpus = tuple[gate._FuncIndex, dict, dict, dict, dict, dict, dict]

__all__ = ["Corpus", "IncrementalScanStats", "corpus_incremental"]

_BUDGETED_GATE = "coordinator_core.tests.test_no_uncounted_spawn_on_budgeted_path"
_NAMESPACE = "budgeted-corpus"
_EMPTY_MODULE = ast.Module(body=[], type_ignores=[])
setattr(_EMPTY_MODULE, "_import_nodes", [])


def _budgeted():
    # trap: resolved at call time, never imported at module top, so the gate may import this module.
    return importlib.import_module(_BUDGETED_GATE)


def _analyzer_sources() -> tuple[pathlib.Path, ...]:
    return (
        *inc._ANALYZER_SOURCES,
        pathlib.Path(_budgeted().__file__).resolve(),
        pathlib.Path(__file__).resolve(),
    )


def _analyzer_digest() -> str:
    extra = f"{sys.version_info[:2]}|{store.FORMAT_VERSION}|corpus".encode()
    return store.analyzer_digest(_analyzer_sources(), extra)


def _site_to_obj(s: SpawnSite) -> tuple:
    return (s.path, s.enclosing, s.argv0, s.ordinal, s.kind.value, s.argv_digest, s.lineno)


def _site_from_obj(o: tuple) -> SpawnSite:
    path, enclosing, argv0, ordinal, kind, argv_digest, lineno = o
    return SpawnSite(path, enclosing, argv0, ordinal, SpawnKind(kind), argv_digest, lineno)


def _import_fact(node) -> tuple:
    names = tuple((a.name, a.asname) for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return ("f", node.level, node.module, names)
    return ("i", names)


def _member_fact(elt) -> tuple | None:
    if isinstance(elt, ast.Name):
        return ("n", elt.id)
    if isinstance(elt, ast.Attribute) and isinstance(elt.value, ast.Name):
        return ("a", elt.value.id, elt.attr)
    return None


def _facts_of(tree: ast.Module, budgeted) -> tuple:
    """`(imports, module-attr bindings, callable tables)`, in the order the gate's alias passes read them."""
    imports = tuple(_import_fact(n) for n in budgeted._import_statements(tree))
    attrs: list[tuple] = []
    tables: list[tuple] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target.id, node.value
        else:
            continue
        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
            if isinstance(node, ast.Assign):
                attrs.append((target, value.value.id, value.attr))
            continue
        if isinstance(value, ast.Dict):
            elements = value.values
        elif isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            elements = value.elts
        else:
            continue
        members = tuple(m for m in map(_member_fact, elements) if m is not None)
        if members:
            tables.append((target, members))
    return imports, tuple(attrs), tuple(tables)


def _skeleton(imports, attrs, tables) -> ast.Module:
    """A module holding only the statements `_facts_of` recorded, for the gate's alias passes to read."""
    if not (imports or attrs or tables):
        return _EMPTY_MODULE
    load = ast.Load()
    body: list = []
    for fact in imports:
        if fact[0] == "f":
            _kind, level, module, names = fact
            body.append(
                ast.ImportFrom(
                    module=module, names=[ast.alias(name=n, asname=a) for n, a in names], level=level
                )
            )
        else:
            body.append(ast.Import(names=[ast.alias(name=n, asname=a) for n, a in fact[1]]))
    for target, base, attr in attrs:
        value = ast.Attribute(value=ast.Name(id=base, ctx=load), attr=attr, ctx=load)
        body.append(ast.Assign(targets=[ast.Name(id=target, ctx=ast.Store())], value=value))
    for target, members in tables:
        elts = [
            ast.Name(id=m[1], ctx=load)
            if m[0] == "n"
            else ast.Attribute(value=ast.Name(id=m[1], ctx=load), attr=m[2], ctx=load)
            for m in members
        ]
        body.append(
            ast.Assign(targets=[ast.Name(id=target, ctx=ast.Store())], value=ast.List(elts=elts, ctx=load))
        )
    module = ast.Module(body=body, type_ignores=[])
    setattr(module, "_import_nodes", body[: len(imports)])
    return module


def _record_from_payload(relpath, path, payload) -> gate._FileRecord:
    sites, imports, attrs, tables = payload
    return gate._FileRecord(
        relpath,
        path,
        "",
        _skeleton(imports, attrs, tables),
        [_site_from_obj(o) for o in sites],
    )


def _cached_file(sums, facts, relpath, key):
    """`(summary object, payload)` when both sections hold `relpath` under `key`; else None."""
    try:
        s, f = sums[relpath], facts[relpath]
        if s[0] != key or f[0] != key:
            return None
        sum_obj, payload = s[1], f[1]
        if (sum_obj is None) != (payload is None):
            return None
        if payload is not None and len(payload) != 4:
            return None
        return sum_obj, payload
    except (KeyError, IndexError, TypeError):
        return None


def _sections(body):
    if not isinstance(body, dict):
        return {}, {}
    sums, facts = body.get("sum"), body.get("fac")
    return (sums if isinstance(sums, dict) else {}), (facts if isinstance(facts, dict) else {})


def _store_dir(cache_dir: pathlib.Path | None) -> pathlib.Path | None:
    # invariant: own subdirectory, because `store` keeps one head per directory and the per-item
    # gate's scan owns the directory itself.
    if cache_dir is None:
        return None
    sub = pathlib.Path(cache_dir) / _NAMESPACE
    try:
        sub.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return sub


def _corpus_from_body(body, merge_key, scan) -> Corpus | None:
    """The stored corpus when `body` holds one built from `merge_key`'s summaries; else None."""
    cor = body.get("cor") if isinstance(body, dict) else None
    if not (isinstance(cor, tuple) and len(cor) == 8 and merge_key and cor[0] == merge_key):
        return None
    index = inc._cached_merge(body, merge_key)
    if index is None:
        return None
    _merge, keys, sites, *aliases = cor
    index.func_defs = inc._LazyFuncDefs(set(keys), scan.func_nodes)
    return (index, {p: [_site_from_obj(o) for o in v] for p, v in sites.items()}, *aliases)


@gate._gc_paused
def corpus_incremental(
    roots: tuple[pathlib.Path, ...], cache_dir: pathlib.Path | None
) -> tuple[Corpus, IncrementalScanStats]:
    """The 7-tuple `_build_corpus_with_dispatch_tables` returns for `roots`; `cache_dir=None` writes nothing."""
    budgeted = _budgeted()
    budgeted._UNRESOLVED_THREAD_HOP_CALLEES.clear()
    gate._WALK_CACHE.clear()
    sdir = _store_dir(cache_dir)
    analyzer = _analyzer_digest()
    head = store.load_head(sdir, analyzer) if sdir is not None else None
    old_memo = store.StatMemo.from_obj(head.get("memo") if head else None)
    memo, entries, memo_dirty = inc._collect(roots, old_memo, inc._fs_now_ns(sdir))
    gate._assert_not_self_scanned(
        [(rp, p) for rp, p, _ in entries if p.name == gate._THIS_FILE.name]
    )
    tree = inc._tree_digest(analyzer, roots, entries)
    tree_match = head is not None and head.get("tree") == tree

    def refresh_head() -> None:
        store.save_head(
            sdir,
            {"memo": memo.to_obj(), "tree": tree, "merge": head.get("merge")},
            head["_body"],
            analyzer,
        )

    body = store.load_body(sdir, head) if head is not None else None
    cached_sums, cached_facts = _sections(body)
    scan = inc._Scan({rp: p for rp, p, _ in entries}, {rp: k for rp, _, k in entries})

    if tree_match and body is not None:
        corpus = _corpus_from_body(body, head.get("merge"), scan)
        if corpus is not None:
            if sdir is not None and memo_dirty:
                refresh_head()
            return corpus, IncrementalScanStats(True, (), (), ())

    new_sums: dict = {}
    new_facts: dict = {}
    summaries: list = []
    pending: list = []
    summarised: list[str] = []
    facts_unchanged = body is not None and len(cached_sums) == len(entries)
    for relpath, path, key in entries:
        hit = _cached_file(cached_sums, cached_facts, relpath, key)
        if hit is None:
            record = scan.record(relpath)
            summarised.append(relpath)
            if record is None:
                sum_obj = payload = None
            else:
                sum_obj = inc._summary_to_obj(gate._summarise(record))
                payload = (
                    tuple(_site_to_obj(s) for s in record.spawn_sites),
                    *_facts_of(record.tree, budgeted),
                )
            if facts_unchanged:
                old = _cached_file(
                    cached_sums, cached_facts, relpath, cached_sums.get(relpath, (None,))[0]
                )
                facts_unchanged = old is not None and old == (sum_obj, payload)
        else:
            sum_obj, payload = hit
        new_sums[relpath] = (key, sum_obj)
        new_facts[relpath] = (key, payload)
        if payload is not None:
            summaries.append(sum_obj)
            pending.append((relpath, path, payload))

    if facts_unchanged and head is not None:
        corpus = _corpus_from_body(body, head.get("merge"), scan)
        if corpus is not None:
            if sdir is not None and not scan.unstable:
                refresh_head()
            return corpus, IncrementalScanStats(
                False, tuple(summarised), (), tuple(scan.parsed_order)
            )

    records = [_record_from_payload(*p) for p in pending]
    clean = tree_match and not summarised and body is not None
    merge_key = (head.get("merge") if clean else None) or inc._merge_key(new_sums)
    index = inc._cached_merge(body, merge_key)
    if index is None:
        index = gate._merge_summaries([inc._summary_from_obj(o) for o in summaries])
    keys = {(o[0], f[0]) for o in summaries for f in o[5]}
    index.func_defs = inc._LazyFuncDefs(keys, scan.func_nodes)

    module_index = budgeted._module_index(records)
    import_aliases_by_file = {
        r.relpath: budgeted._import_module_aliases(r, module_index) for r in records
    }
    func_aliases_by_file = {
        r.relpath: budgeted._import_function_aliases(r, module_index, index.func_defs)
        for r in records
    }
    local_aliases_by_file = {
        r.relpath: budgeted._local_module_attr_aliases(
            r, import_aliases_by_file[r.relpath], index.func_defs
        )
        for r in records
    }
    tables_by_file = budgeted._module_callable_tables_by_file(
        records, index, import_aliases_by_file, func_aliases_by_file, local_aliases_by_file
    )
    table_aliases_by_file = {
        r.relpath: budgeted._import_table_aliases(r, module_index, tables_by_file) for r in records
    }
    corpus = (
        index,
        {r.relpath: r.spawn_sites for r in records},
        import_aliases_by_file,
        func_aliases_by_file,
        local_aliases_by_file,
        tables_by_file,
        table_aliases_by_file,
    )

    if sdir is not None and not scan.unstable and (not clean or memo_dirty or "cor" not in body):
        store.save(
            sdir,
            {"memo": memo.to_obj(), "tree": tree, "merge": merge_key},
            {
                "sum": new_sums,
                "fac": new_facts,
                "idx": (merge_key, inc._merge_to_obj(index)),
                "cor": (
                    merge_key,
                    tuple(keys),
                    {p: tuple(_site_to_obj(s) for s in v) for p, v in corpus[1].items()},
                    *corpus[2:],
                ),
            },
            analyzer,
        )
    return corpus, IncrementalScanStats(clean, tuple(summarised), (), tuple(scan.parsed_order))
