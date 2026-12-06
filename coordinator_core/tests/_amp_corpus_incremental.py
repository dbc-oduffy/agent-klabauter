"""Persisted, content-addressed corpus front end for the budgeted-path gate, on `_amp_scan_store`."""

from __future__ import annotations

import ast
import importlib
import marshal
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


def _call_facts(tree: ast.Module, budgeted) -> bytes:
    """Marshalled `{function name: _FuncFacts.to_obj()}` for the module's top-level functions, later
    definitions winning. invariant: kept as bytes so a warm body load copies it instead of building
    its tuples; `_FactFuncDefs` unmarshals the scope's one blob, or one file's bytes for a file the
    blob no longer matches."""
    return marshal.dumps(
        {
            node.name: budgeted._FuncFacts.of_node(node).to_obj()
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
    )


def _calls_blob(facts) -> bytes:
    """One marshalled `{relpath: {function name: facts obj}}` for every file of the scope."""
    return marshal.dumps(
        {r: marshal.loads(v[1][4]) for r, v in facts.items() if v[1] is not None}
    )


class _FactFuncDefs(inc._LazyFuncDefs):
    """`_FuncIndex.func_defs` whose values are `_FuncFacts` read from the stored payloads; no file is parsed.

    invariant: `stale` names the files whose call facts differ from `blob`; those, and every file
    when there is no blob, are read from their own payload bytes instead.
    """

    def __init__(self, keys, facts, blob=None, stale=frozenset()):
        self._keys = keys
        self._facts = facts
        self._blob = blob
        self._stale = stale
        self._scope: dict | None = None
        self._decoded: dict = {}
        self._from_obj = _budgeted()._FuncFacts.from_obj

    def __getitem__(self, key):
        if key not in self._keys:
            raise KeyError(key)
        relpath, name = key
        if self._blob is not None and relpath not in self._stale:
            if self._scope is None:
                self._scope = marshal.loads(self._blob)
            return self._from_obj(name, self._scope[relpath][name])
        table = self._decoded.get(relpath)
        if table is None:
            table = self._decoded[relpath] = marshal.loads(self._facts[relpath][1][4])
        return self._from_obj(name, table[name])


def _record_from_payload(relpath, path, payload) -> gate._FileRecord:
    sites, imports, attrs, tables, _calls = payload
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
        if payload is not None and len(payload) != 5:
            return None
        return sum_obj, payload
    except (KeyError, IndexError, TypeError):
        return None


def _sections(body):
    if not isinstance(body, dict):
        return {}, {}
    sums, facts = body.get("sum"), body.get("fac")
    return (sums if isinstance(sums, dict) else {}), (facts if isinstance(facts, dict) else {})


def _overlaid(sums, facts, overlay):
    """invariant: `overlay[relpath] = (content key, call facts)` re-keys a stored entry whose summary
    and payload facts an edit left equal, so the unrewritten body is not re-parsed for it."""
    if not isinstance(overlay, dict) or not overlay:
        return sums, facts
    sums, facts = dict(sums), dict(facts)
    for relpath, (key, calls) in overlay.items():
        try:
            if sums[relpath][1] is None:
                continue
            sums[relpath] = (key, sums[relpath][1])
            facts[relpath] = (key, (*facts[relpath][1][:4], calls))
        except (KeyError, IndexError, TypeError):
            continue
    return sums, facts


def _same_facts(old, new) -> bool:
    """invariant: call facts are left out of the comparison; they carry linenos and so differ on an
    edit that only moves a function."""
    if old[0] != new[0] or (old[1] is None) != (new[1] is None):
        return False
    return old[1] is None or old[1][:4] == new[1][:4]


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


def _corpus_from_body(body, merge_key, facts, stale=frozenset()) -> Corpus | None:
    """The stored corpus when `body` holds one built from `merge_key`'s summaries; else None."""
    cor = body.get("cor") if isinstance(body, dict) else None
    if not (isinstance(cor, tuple) and len(cor) == 9 and merge_key and cor[0] == merge_key):
        return None
    index = inc._cached_merge(body, merge_key)
    if index is None:
        return None
    _merge, keys, sites, blob, *aliases = cor
    index.func_defs = _FactFuncDefs(set(keys), facts, blob, stale)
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
    memo, entries, memo_dirty = inc._collect(
        roots, old_memo, inc._fs_now_ns(sdir), inc.op_module_test_files()
    )
    this_name = gate._THIS_FILE.name
    gate._assert_not_self_scanned(
        [(rp, p) for rp, p, _ in entries if rp.rpartition("/")[2] == this_name]
    )
    tree = inc._tree_digest(analyzer, roots, entries)
    tree_match = head is not None and head.get("tree") == tree

    def refresh_head(overlay=None) -> None:
        store.save_head(
            sdir,
            {
                "memo": memo.to_obj(),
                "tree": tree,
                "merge": head.get("merge"),
                "ovl": head.get("ovl") if overlay is None else overlay,
            },
            head["_body"],
            analyzer,
        )

    body = store.load_body(sdir, head) if head is not None else None
    cached_sums, cached_facts = _overlaid(*_sections(body), head.get("ovl") if head else None)
    scan = inc._Scan({rp: p for rp, p, _ in entries}, {rp: k for rp, _, k in entries})

    if tree_match and body is not None:
        stored_ovl = head.get("ovl")
        corpus = _corpus_from_body(
            body,
            head.get("merge"),
            cached_facts,
            frozenset(stored_ovl) if isinstance(stored_ovl, dict) else frozenset(),
        )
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
                    _call_facts(record.tree, budgeted),
                )
            if facts_unchanged:
                old = _cached_file(
                    cached_sums, cached_facts, relpath, cached_sums.get(relpath, (None,))[0]
                )
                facts_unchanged = old is not None and _same_facts(old, (sum_obj, payload))
        else:
            sum_obj, payload = hit
        new_sums[relpath] = (key, sum_obj)
        new_facts[relpath] = (key, payload)
        if payload is not None:
            summaries.append(sum_obj)
            pending.append((relpath, path, payload))

    if facts_unchanged and head is not None:
        raw_facts = _sections(body)[1]
        changed = {
            relpath: (key, payload[4])
            for relpath, (key, payload) in new_facts.items()
            if payload is not None
            and (
                relpath not in raw_facts
                or raw_facts[relpath][0] != key
                or raw_facts[relpath][1][4] != payload[4]
            )
        }
        corpus = _corpus_from_body(body, head.get("merge"), new_facts, frozenset(changed))
        if corpus is not None:
            if sdir is not None and not scan.unstable:
                refresh_head(changed)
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
    index.func_defs = _FactFuncDefs(keys, new_facts)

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

    if sdir is not None and scan.unstable:
        # invariant: a file edited mid-scan keeps no entry and no corpus is stored, so the next
        # run re-reads only that file instead of the whole scope.
        for relpath in scan.stale:
            memo.entries.pop(relpath, None)
        store.save(
            sdir,
            {"memo": memo.to_obj(), "tree": "", "merge": None},
            {
                "sum": {r: v for r, v in new_sums.items() if r not in scan.stale},
                "fac": {r: v for r, v in new_facts.items() if r not in scan.stale},
            },
            analyzer,
        )
    elif sdir is not None and (not clean or memo_dirty or "cor" not in body):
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
                    _calls_blob(new_facts),
                    *corpus[2:],
                ),
            },
            analyzer,
        )
    return corpus, IncrementalScanStats(clean, tuple(summarised), (), tuple(scan.parsed_order))
