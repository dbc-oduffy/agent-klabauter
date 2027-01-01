"""Incremental, blob-sha-cached front end to the amplification gate's scan.

Layers, checked top-down (a hit serves without the work below it): L0 the whole
tree (head blob only), L1 a per-file `_FileSummary`, X the cross-file merge and
route g's fixed point (recomputed from summaries, never parsed), L3 a per-file
verdict valid while every cross-file fact it observed fingerprints equal. The
scan is zero-spawn: an `os.scandir` stat walk plus in-process content hashes.
Cached verdicts are pre-suppression; the registers apply after.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import hashlib
import marshal
import os
import pathlib
import sys
import time
from collections.abc import Mapping

import pytest

from coordinator_core.spawn_policy.detect import (
    DEFAULT_EXCLUDE,
    CandidateFile,
    SpawnParseError,
    _is_python_source,
    is_test_tree_site,
    sites_in_source,
)
from coordinator_core.tests import _amp_scan_store as store
from coordinator_core.tests import test_no_unbatched_per_item_git_spawn as gate
from coordinator_core.tests.test_no_unbatched_per_item_git_spawn import AmpSite

_TESTS_DIR = pathlib.Path(__file__).resolve().parent
_SPAWN_POLICY_DIR = _TESTS_DIR.parent / "spawn_policy"

#: Every source whose bytes decide a verdict; a change to any invalidates the whole cache.
_ANALYZER_SOURCES: tuple[pathlib.Path, ...] = (
    pathlib.Path(gate.__file__).resolve(),
    _SPAWN_POLICY_DIR / "__init__.py",
    _SPAWN_POLICY_DIR / "allowlist.py",
    _SPAWN_POLICY_DIR / "detect.py",
    _SPAWN_POLICY_DIR / "marker_check.py",
    _SPAWN_POLICY_DIR / "spawn_names.py",
    _SPAWN_POLICY_DIR / "wrapper_resolution.py",
    _TESTS_DIR / "__init__.py",
    _TESTS_DIR / "_amp_scan_store.py",
    _TESTS_DIR.parent / "atomic_replace.py",
    _TESTS_DIR.parent / "win_portability.py",
    _TESTS_DIR.parent / "testing" / "__init__.py",
    _TESTS_DIR.parent / "testing" / "git_setup.py",
    _TESTS_DIR.parent / "testing" / "git_template.py",
    _TESTS_DIR.parent / "testing" / "hub_witness.py",
    pathlib.Path(__file__).resolve(),
)

_NON_PYTHON = "!"


@dataclasses.dataclass(frozen=True)
class IncrementalScanStats:
    """What one scan_incremental call recomputed, as repo-relative posix paths."""

    tree_hit: bool
    summarised: tuple[str, ...]
    reanalysed: tuple[str, ...]
    parsed: tuple[str, ...]


def gate_cache_dir(config: pytest.Config) -> pathlib.Path | None:
    """Cache directory for the gate: pytest's cache provider when active, else the gitignored
    repo-local `.coordinator-local/amp-scan`. None only when neither is creatable."""
    cache = getattr(config, "cache", None)
    try:
        if cache is not None:
            return pathlib.Path(cache.mkdir("amp-scan"))
        local = gate._REPO_ROOT / ".coordinator-local" / "amp-scan"
        local.mkdir(parents=True, exist_ok=True)
        return local
    except OSError:
        return None


def _analyzer_digest() -> str:
    extra = f"{sys.version_info[:2]}|{store.FORMAT_VERSION}".encode()
    return store.analyzer_digest(_ANALYZER_SOURCES, extra)


# ---------------------------------------------------------------------------
# Summaries <-> marshal-able tuples
# ---------------------------------------------------------------------------


def _summary_to_obj(s):
    return (
        s.relpath,
        s.spawn_linenos,
        s.imported,
        s.raw_imports,
        s.param_defaults,
        tuple(
            (
                f.name,
                f.direct_spawner,
                f.verb_gated,
                f.runner_param,
                f.digest,
                (f.flow.params, f.flow.positional, f.flow.invoked, f.flow.calls),
            )
            for f in s.funcs
        ),
        s.objects,
    )


def _summary_from_obj(o):
    relpath, spawn_linenos, imported, raw_imports, param_defaults, funcs, objects = o
    return gate._FileSummary(
        relpath,
        spawn_linenos,
        imported,
        raw_imports,
        param_defaults,
        tuple(
            gate._FuncSummary(n, d, v, r, g, gate._FlowFacts(*flow))
            for n, d, v, r, g, flow in funcs
        ),
        objects,
    )


def _site_to_obj(s: AmpSite) -> tuple:
    return (s.path, s.lineno, s.enclosing, s.route, s.callee, s.ordinal)


# ---------------------------------------------------------------------------
# Recorded read-set: what a file's verdict pass observed of other files
# ---------------------------------------------------------------------------


def _norm(value):
    """Order-free, marshal-able form of an index value, so equal facts fingerprint equal."""
    if isinstance(value, (set, frozenset)):
        return tuple(sorted(_norm(v) for v in value))
    if isinstance(value, dict):
        return tuple(sorted((k, _norm(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_norm(v) for v in value)
    return value


#: Fields whose key does not name the owning file, or whose value is derived from other files
#: even under the owning file's own key.
_ALWAYS_FOREIGN = frozenset(
    {
        "funcs_by_name",
        "direct_spawn_funcs",
        "runner_shaped_funcs",
        "resolved_imports_by_file",
        "spawn_bearing_params",
        "inprocess_objects",
    }
)


class _Facts:
    """The fresh cross-file layer, as fingerprints. A function body fingerprints as its
    digest and a file's spawn lines as their sorted tuple, so no AST is needed to validate."""

    def __init__(self, index, digests, linenos):
        self.index = index
        self.digests = digests
        self.linenos = linenos
        self._seen: dict = {}

    def fingerprint(self, field, key):
        slot = (field, key)
        try:
            return self._seen[slot]
        except KeyError:
            pass
        if field == "func_defs":
            value = self.digests.get(key)
        elif field == "spawn_linenos":
            value = tuple(sorted(self.linenos.get(key, ())))
        elif field == "spawn_bearing_params":
            value = key in self.index.spawn_bearing_params
        else:
            value = _norm(getattr(self.index, field).get(key))
        self._seen[slot] = value
        return value


class _View:
    """A read-recording stand-in for one index map. A read keyed by the owning file is
    covered by that file's content key and is not recorded; every other read is."""

    __slots__ = ("_field", "_real", "_own", "_facts", "_reads")

    def __init__(self, field, real, own, facts, reads):
        self._field = field
        self._real = real
        self._own = own
        self._facts = facts
        self._reads = reads

    def _see(self, key):
        field = self._field
        if field not in _ALWAYS_FOREIGN and (key if isinstance(key, str) else key[0]) == self._own:
            return
        slot = (field, key)
        if slot not in self._reads:
            self._reads[slot] = self._facts.fingerprint(field, key)

    def get(self, key, default=None):
        self._see(key)
        return self._real.get(key, default)

    def __contains__(self, key):
        self._see(key)
        return key in self._real

    def __getitem__(self, key):
        self._see(key)
        return self._real[key]


_INDEX_FIELDS = (
    "direct_spawn_funcs",
    "runner_shaped_funcs",
    "same_module_direct_spawn",
    "imported_names_by_file",
    "param_runner_defaults",
    "verb_gated_spawn_verbs",
    "func_defs",
    "funcs_by_name",
    "spawn_bearing_params",
    "resolved_imports_by_file",
    "inprocess_objects",
)


class _IndexView:
    """Duck-typed `_FuncIndex` whose every field is a recording `_View`. Iteration is not
    offered: the verdict pass reads by key only, and a whole-map read must fail loudly
    rather than go unrecorded."""

    def __init__(self, index, facts, own, reads):
        for field in _INDEX_FIELDS:
            setattr(self, field, _View(field, getattr(index, field), own, facts, reads))


class _LazyFuncDefs(Mapping):
    """`_FuncIndex.func_defs` whose key set comes from the summaries and whose values parse
    the owning file on first access."""

    def __init__(self, keys, nodes_of):
        self._keys = keys
        self._nodes_of = nodes_of

    def __getitem__(self, key):
        if key not in self._keys:
            raise KeyError(key)
        return self._nodes_of(key[0])[key]

    def __contains__(self, key):
        return key in self._keys

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)


# ---------------------------------------------------------------------------
# One scan's parses
# ---------------------------------------------------------------------------


class _Scan:
    """Per-call parse state: one `ast.parse` per file, shared by the file's own verdict pass
    and every dependant that walks its functions. `unstable` marks a file whose bytes no
    longer hash to the key the scan read it under; such a scan writes no cache."""

    def __init__(self, paths, keys):
        self.paths = paths
        self.keys = keys
        self.parsed_order: list[str] = []
        self.unstable = False
        self.stale: set[str] = set()
        self._loaded: dict = {}
        self._records: dict = {}
        self._nodes: dict = {}

    def load(self, relpath):
        if relpath in self._loaded:
            return self._loaded[relpath]
        result = None
        path = self.paths[relpath]
        try:
            data = path.read_bytes()
        except OSError:
            self.unstable = True
            self.stale.add(relpath)
        else:
            if store.content_key(data) != self.keys[relpath]:
                self.unstable = True
                self.stale.add(relpath)
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            self.parsed_order.append(relpath)
            try:
                result = (text, ast.parse(text, filename=str(path)))
            except SyntaxError:
                result = None
        self._loaded[relpath] = result
        return result

    def record(self, relpath):
        if relpath in self._records:
            return self._records[relpath]
        record = None
        loaded = self.load(relpath)
        if loaded is not None:
            text, tree = loaded
            try:
                sites = sites_in_source(text, relpath, tree) if gate._may_hold_spawn_site(text) else []
                record = gate._FileRecord(relpath, self.paths[relpath], text, tree, sites)
            except SpawnParseError:
                record = None
        self._records[relpath] = record
        return record

    def func_nodes(self, relpath):
        nodes = self._nodes.get(relpath)
        if nodes is None:
            loaded = self.load(relpath)
            nodes = {}
            if loaded is not None:
                for node in loaded[1].body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        nodes[(relpath, node.name)] = node
            self._nodes[relpath] = nodes
        return nodes


# ---------------------------------------------------------------------------
# Discovery: stat walk, memoised content keys
# ---------------------------------------------------------------------------


def _root_prefix(root: pathlib.Path) -> str:
    """Repo-relative posix prefix of `root`, mirroring the gate's `_relpath`."""
    try:
        rel = root.resolve().relative_to(gate._REPO_ROOT).as_posix()
    except ValueError:
        return ""
    return "" if rel == "." else rel


def _fs_now_ns(cache_dir: pathlib.Path | None) -> int:
    """The filesystem's own clock, sampled before any bytes are read."""
    if cache_dir is None:
        return time.time_ns()
    try:
        probe = cache_dir / "clock"
        probe.write_bytes(str(time.time_ns()).encode())
        return probe.stat().st_mtime_ns
    except OSError:
        return time.time_ns()


def _hash_and_classify(candidate) -> str:
    """`sha1(bytes)`, prefixed `!` when the file is not Python source; "" when unreadable."""
    try:
        data = candidate.path.read_bytes()
    except OSError:
        return ""
    key = store.content_key(data)
    is_python = candidate.path.suffix == ".py" or _is_python_source(
        candidate.path, pathlib.PurePosixPath(candidate.rel_posix)
    )
    return key if is_python else _NON_PYTHON + key


@functools.lru_cache(maxsize=None)
def op_module_test_files() -> frozenset[str]:
    """Repo-relative posix paths of the `test_`-named files `OP_MODULE_MAP` names as op modules
    (today `coordinator_core/ops/test_leg_remote.py`). The budgeted gate's corpus admits exactly
    these past the test-tree filter; the per-item gate admits none."""
    from coordinator_core.ops import _registry_map

    return frozenset(
        f"{module.replace('.', '/')}.py"
        for module in _registry_map.OP_MODULE_MAP.values()
        if module.rpartition(".")[2].startswith("test_")
    )


def _walk_production_sources(root: pathlib.Path, prefix: str, admitted: frozenset[str] = frozenset()):
    """The `walk_candidate_files` order and exclusions, minus every test-tree file: a `tests`
    directory is pruned unread and a `test_*` basename is never stat-ed, unless its repo-relative
    path is in `admitted`. Yields `CandidateFile`s."""
    if prefix and is_test_tree_site(f"{prefix}/x"):
        return
    found: list[tuple[tuple[str, ...], CandidateFile]] = []
    exclude = frozenset(DEFAULT_EXCLUDE)

    def walk(directory: str, parts: tuple[str, ...]) -> None:
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name in exclude:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name != "tests":
                        walk(entry.path, parts + (name,))
                    continue
                if not entry.is_file():
                    continue
                if name.startswith("test_") and (
                    "/".join(((prefix,) if prefix else ()) + parts + (name,)) not in admitted
                ):
                    continue
                st = entry.stat()
            except OSError:
                continue
            here = parts + (name,)
            found.append(
                (here, CandidateFile("/".join(here), pathlib.Path(entry.path), st.st_size, st.st_mtime_ns))
            )

    walk(str(root), ())
    found.sort(key=lambda pair: pair[0])
    for _parts, candidate in found:
        yield candidate


def _collect(roots, old_memo, now_ns, admitted: frozenset[str] = frozenset()):
    """Python source files under `roots` in the uncached discovery order, as
    `(relpath, path, content key)`, plus the refreshed memo and whether it changed. `admitted`
    names `test_`-prefixed repo-relative paths kept in scope."""
    memo = store.StatMemo()
    entries = []
    rehashed = 0
    for root in roots:
        if not root.exists():
            continue
        prefix = _root_prefix(root)
        for c in _walk_production_sources(root, prefix, admitted):
            relpath = f"{prefix}/{c.rel_posix}" if prefix else c.rel_posix
            key = old_memo.trust(relpath, c.size, c.mtime_ns)
            if key is not None:
                memo.entries[relpath] = old_memo.entries[relpath]
            else:
                key = _hash_and_classify(c)
                if not key:
                    continue
                memo.record(relpath, c.size, c.mtime_ns, key, now_ns)
                rehashed += 1
            if key[0] != _NON_PYTHON:
                entries.append((relpath, c.path, key))
    dirty = bool(rehashed) or len(memo.entries) != len(old_memo.entries)
    return memo, entries, dirty


def _tree_digest(analyzer: str, roots, entries) -> str:
    h = hashlib.sha1(analyzer.encode())
    for root in roots:
        h.update(b"\0root\0" + _root_prefix(root).encode())
    h.update("".join([f"\0{relpath}\0{key}" for relpath, _path, key in entries]).encode())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def _sections(body):
    if not isinstance(body, dict):
        return {}, {}
    summaries, verdicts = body.get("sum"), body.get("ver")
    return (summaries if isinstance(summaries, dict) else {}), (
        verdicts if isinstance(verdicts, dict) else {}
    )


#: `_FuncIndex` fields the cross-file merge computes; `func_defs` is attached lazily instead.
_MERGED_FIELDS = tuple(f.name for f in dataclasses.fields(gate._FuncIndex) if f.name != "func_defs")


def _merge_key(new_summaries) -> str:
    """Digest of every summary (not its content key) in discovery order: equal keys merge to an
    equal index. Marshal version 2 carries no shared-object references, so a freshly built summary
    and the same summary loaded back from the store digest equal."""
    return store.content_key(marshal.dumps([obj for _key, obj in new_summaries.values()], 2))


def _cached_merge(body, merge_key):
    """The cached merged index when its inputs are unchanged, else None."""
    entry = body.get("idx") if isinstance(body, dict) else None
    try:
        if entry[0] != merge_key:
            return None
        index = gate._FuncIndex()
        for name, value in zip(_MERGED_FIELDS, entry[1], strict=True):
            setattr(index, name, value)
        return index
    except Exception:
        return None


def _merge_to_obj(index) -> tuple:
    return tuple(getattr(index, name) for name in _MERGED_FIELDS)


def _digest_only_merge(body, cached_summaries, new_summaries, summarised):
    """`(cached merged index, changed fact slots)` when every re-summarised file differs from its
    cached summary only in function digests, else None. invariant: `_merge_summaries` never reads
    a digest, so such an edit leaves the merged index equal and moves only the `func_defs` facts
    of the functions whose digest differs."""
    entry = body.get("idx") if isinstance(body, dict) else None
    try:
        if not summarised or cached_summaries.keys() != new_summaries.keys():
            return None
        changed = set()
        for relpath in summarised:
            old, new = cached_summaries[relpath][1], new_summaries[relpath][1]
            if old is None or new is None or old[:5] != new[:5] or old[6] != new[6] or len(old[5]) != len(new[5]):
                return None
            for old_f, new_f in zip(old[5], new[5]):
                if old_f[:4] != new_f[:4] or old_f[5] != new_f[5]:
                    return None
                if old_f[4] != new_f[4]:
                    changed.add(("func_defs", (relpath, new_f[0])))
        index = _cached_merge(body, entry[0])
        return None if index is None else (index, changed)
    except (TypeError, IndexError, KeyError, ValueError, AttributeError):
        return None


def _cached_summary(cache, relpath, key):
    """(hit, summary object or None); a malformed entry is a miss."""
    entry = cache.get(relpath)
    try:
        if entry[0] != key:
            return False, None
        obj = entry[1]
        if obj is not None and (not isinstance(obj, tuple) or len(obj) != 7):
            return False, None
        return True, obj
    except Exception:
        return False, None


def _cached_verdict(cache, relpath, key, facts, changed=frozenset()):
    """The cached `(readset, site tuples)` when the file's bytes and every fact it observed
    are unchanged; else None. `facts=None` asserts every fact is the one each cached verdict was
    last validated against, except the `(field, key)` slots in `changed`."""
    entry = cache.get(relpath)
    try:
        if entry[0] != key:
            return None
        readset, sites = entry[1], entry[2]
        if facts is not None:
            for field, fkey, fp in readset:
                if facts.fingerprint(field, fkey) != fp:
                    return None
        elif changed:
            for field, fkey, _fp in readset:
                if (field, fkey) in changed:
                    return None
        return readset, sites
    except Exception:
        return None


@gate._gc_paused
def scan_incremental(
    roots: tuple[pathlib.Path, ...], cache_dir: pathlib.Path | None
) -> tuple[list[AmpSite], IncrementalScanStats]:
    """Scan roots for unbatched per-item spawns, reusing cached per-file results.

    Sites are pre-suppression and in the uncached collector's order, identical to
    find_unbatched_per_item_spawns on a cold cache. cache_dir=None computes
    everything and writes nothing.
    """
    try:
        return _scan_incremental(roots, cache_dir)
    finally:
        gate._WALK_CACHE.clear()


def _scan_incremental(
    roots: tuple[pathlib.Path, ...], cache_dir: pathlib.Path | None
) -> tuple[list[AmpSite], IncrementalScanStats]:
    gate._WALK_CACHE.clear()
    analyzer = _analyzer_digest()
    head = store.load_head(cache_dir, analyzer) if cache_dir is not None else None
    old_memo = store.StatMemo.from_obj(head.get("memo") if head else None)
    memo, entries, memo_dirty = _collect(roots, old_memo, _fs_now_ns(cache_dir))
    this_name = gate._THIS_FILE.name
    gate._assert_not_self_scanned(
        [(rp, p) for rp, p, _ in entries if rp.rpartition("/")[2] == this_name]
    )
    tree = _tree_digest(analyzer, roots, entries)

    if head is not None and head.get("tree") == tree:
        try:
            sites = [AmpSite(*t) for t in head["sites"]]
        except Exception:
            sites = None
        if sites is not None:
            if memo_dirty:
                store.save_head(cache_dir, {**head, "memo": memo.to_obj()}, head["_body"], analyzer)
            return sites, IncrementalScanStats(True, (), (), ())

    body = store.load_body(cache_dir, head) if head is not None else None
    cached_summaries, cached_verdicts = _sections(body)
    scan = _Scan({rp: p for rp, p, _ in entries}, {rp: k for rp, _, k in entries})

    new_summaries: dict = {}
    objs = []
    summarised: list[str] = []
    for relpath, _path, key in entries:
        hit, obj = _cached_summary(cached_summaries, relpath, key)
        if not hit:
            record = scan.record(relpath)
            obj = _summary_to_obj(gate._summarise(record)) if record is not None else None
            summarised.append(relpath)
        new_summaries[relpath] = (key, obj)
        if obj is not None:
            objs.append(obj)

    merge_key = _merge_key(new_summaries)
    index = _cached_merge(body, merge_key)
    # invariant: every saved verdict was validated against the saved merged index, so an index
    # served from the cache leaves every key-matching verdict valid without re-fingerprinting.
    facts_unchanged = index is not None
    changed: set = set()
    if index is None:
        reuse = _digest_only_merge(body, cached_summaries, new_summaries, summarised)
        if reuse is not None:
            index, changed = reuse
            facts_unchanged = True
        else:
            index = gate._merge_summaries([_summary_from_obj(o) for o in objs])
    digests = {(o[0], f[0]): f[4] for o in objs for f in o[5]}
    linenos = {o[0]: {ln for _enclosing, lns in o[1] for ln in lns} for o in objs}
    index.func_defs = _LazyFuncDefs(set(digests), scan.func_nodes)
    facts = _Facts(index, digests, linenos)

    new_verdicts: dict = {}
    sites: list[AmpSite] = []
    reanalysed: list[str] = []
    for obj in objs:
        relpath = obj[0]
        key = scan.keys[relpath]
        hit = _cached_verdict(
            cached_verdicts, relpath, key, None if facts_unchanged else facts, changed
        )
        if hit is not None:
            readset, site_objs = hit
            sites.extend(AmpSite(*t) for t in site_objs)
        else:
            reads: dict = {}
            file_sites = gate._file_verdicts(
                scan.record(relpath),
                _IndexView(index, facts, relpath, reads),
                _View("spawn_linenos", linenos, relpath, facts, reads),
            )
            readset = tuple((f, k, fp) for (f, k), fp in reads.items())
            site_objs = tuple(_site_to_obj(s) for s in file_sites)
            sites.extend(file_sites)
            reanalysed.append(relpath)
        new_verdicts[relpath] = (key, readset, site_objs)

    if cache_dir is not None:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if scan.stale:
            # invariant: a file edited mid-scan keeps no entry and no memo line, and the whole-tree
            # and merged-index layers are not saved; every stable file's work is kept.
            for relpath in scan.stale:
                new_summaries.pop(relpath, None)
                new_verdicts.pop(relpath, None)
                memo.entries.pop(relpath, None)
            store.save(
                cache_dir,
                {"memo": memo.to_obj(), "tree": "", "sites": []},
                {"sum": new_summaries, "ver": new_verdicts},
                analyzer,
            )
        else:
            store.save(
                cache_dir,
                {"memo": memo.to_obj(), "tree": tree, "sites": [_site_to_obj(s) for s in sites]},
                {"sum": new_summaries, "ver": new_verdicts, "idx": (merge_key, _merge_to_obj(index))},
                analyzer,
            )
    return sites, IncrementalScanStats(
        False, tuple(summarised), tuple(reanalysed), tuple(scan.parsed_order)
    )
