"""Cut a run's own entries out of the three generated op-catalog files.

`own_image` answers "HEAD plus only the ops this run changed" for any path in
`landing_render.GENERATED`; `own_ops` answers which changed ops those are. Ownership is
read from `op-catalog.json` (the only one of the three that names a module) and the
run's records, never by importing an op module. Spawns no process.

Trap: entry spans are cut on the emitter's fixed indentation and copied verbatim; only an
entry whose text must be built is serialized, through `render_contracts`.
"""
from __future__ import annotations

import ast
import functools
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from coordinator_core.contract.emit_op_catalog import mcp_tool_name, render_contracts
from coordinator_core.contract.landing_render import (
    _REGEN_COMMAND,
    _REGEN_REQUIRED,
    _REGISTRY_MAP,
    GENERATED,
    _describe,
    _handlers,
)
from coordinator_core.contract.op_contract import _summary

CATALOG, MCP, DOC = GENERATED
_CONTRACT_SOURCES = _REGEN_REQUIRED - {_REGISTRY_MAP}
_RENDER_KEY = {CATALOG: "op-catalog.json", MCP: "mcp-tools.json", DOC: "op-catalog.md"}
_LIST_KEY = {CATALOG: b"ops", MCP: b"tools"}
_NAME_LINE = re.compile(rb'\n      "name": ("(?:[^"\\]|\\.)*")')
_ENTRY_SEPARATOR = b"\n    },\n    {\n"
_MD_TABLE = b"|---|---|---|---|---|\n"
_MD_COUNT = re.compile(rb"^\d+ ops, ", re.MULTILINE)


class CatalogUnsplittable(Exception):
    """A generated catalog cannot be cut into entries; `path` names the file."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"{path}: {reason}. Regenerate with `{_REGEN_COMMAND}`")
        self.path = path
        self.reason = reason


# -- splitting ---------------------------------------------------------------


@functools.lru_cache(maxsize=12)
def _split_json(path: str, data: bytes) -> Tuple[bytes, Tuple[Tuple[str, bytes], ...], bytes]:
    """`(prefix, ((entry name, span), ...), suffix)` of one JSON catalog in the emitter's layout."""
    marker = b'\n  "' + _LIST_KEY[path] + b'": ['
    at = data.find(marker)
    if not data.startswith(b'{\n  "') or at < 0:
        raise CatalogUnsplittable(path, "not in the emitter's layout")
    start = at + len(marker)
    if data[start:] == b"]\n}\n":
        return data[:start], (), data[start:]
    suffix = b"\n  ]\n}\n"
    if data[start : start + 1] != b"\n" or not data.endswith(suffix):
        raise CatalogUnsplittable(path, "not in the emitter's layout")
    body = data[start + 1 : -len(suffix)]
    if not (body.startswith(b"    {\n") and body.endswith(b"\n    }")):
        raise CatalogUnsplittable(path, "not in the emitter's layout")
    entries = []
    for inner in body[len(b"    {\n") : -len(b"\n    }")].split(_ENTRY_SEPARATOR):
        span = b"    {\n" + inner + b"\n    }"
        match = _NAME_LINE.search(span)
        if match is None:
            raise CatalogUnsplittable(path, "an entry has no name line")
        try:
            name = json.loads(match.group(1))
        except ValueError as exc:
            raise CatalogUnsplittable(path, f"unreadable entry name: {exc}") from exc
        entries.append((name, span))
    return data[: start + 1], tuple(entries), suffix


@functools.lru_cache(maxsize=4)
def _split_doc(data: bytes) -> Tuple[bytes, Tuple[Tuple[str, bytes], ...], bytes]:
    at = data.find(_MD_TABLE)
    if at < 0 or not _MD_COUNT.search(data, 0, at) or not data.endswith(b"\n"):
        raise CatalogUnsplittable(DOC, "not in the emitter's layout")
    start = at + len(_MD_TABLE)
    entries = []
    for row in data[start:].split(b"\n")[:-1]:
        end = row.find(b"`", 3)
        if not (row.startswith(b"| `") and row.endswith(b"|") and end > 3):
            raise CatalogUnsplittable(DOC, "a table row is not in the emitter's layout")
        entries.append((row[3:end].decode("utf-8", errors="replace"), row))
    return data[:start], tuple(entries), b""


@functools.lru_cache(maxsize=8)
def _check_parses(path: str, data: bytes) -> None:
    try:
        json.loads(data)
    except ValueError as exc:
        raise CatalogUnsplittable(path, f"does not parse: {exc}") from exc


def _split(path: str, data: Optional[bytes], *, tree: bool) -> Tuple[bytes, Dict[str, bytes], bytes]:
    if data is None:
        raise CatalogUnsplittable(path, "absent from the " + ("worktree" if tree else "HEAD commit"))
    if tree:
        data = data.replace(b"\r\n", b"\n")
    if path == DOC:
        prefix, entries, suffix = _split_doc(data)
    else:
        if tree:
            _check_parses(path, data)
        prefix, entries, suffix = _split_json(path, data)
    named = dict(entries)
    if len(named) != len(entries):
        raise CatalogUnsplittable(path, "two entries carry one name")
    return prefix, named, suffix


def _by_op(path: str, spans: Dict[str, bytes], tool_ops: Mapping[str, str]) -> Dict[str, bytes]:
    if path != MCP:
        return spans
    return {tool_ops.get(tool, tool.replace("__", ".")): span for tool, span in spans.items()}


def _join(path: str, prefix: bytes, spans: Dict[str, bytes], suffix: bytes) -> bytes:
    rows = [spans[op] for op in sorted(spans)]
    if path == DOC:
        head = _MD_COUNT.sub(b"%d ops, " % len(rows), prefix, count=1)
        return head + b"".join(row + b"\n" for row in rows)
    if not rows:
        return prefix.rstrip(b"\n") + b"]\n}\n"
    if not prefix.endswith(b"\n"):
        prefix, suffix = prefix + b"\n", b"\n  ]\n}\n"
    return prefix + b",\n".join(rows) + suffix


def _entry(span: Optional[bytes]) -> Optional[dict]:
    if span is None:
        return None
    try:
        return json.loads(span)
    except ValueError as exc:
        raise CatalogUnsplittable(CATALOG, f"an entry does not parse: {exc}") from exc


# -- evidence ----------------------------------------------------------------


def _claim_records(root: Path) -> List[Tuple[str, bytes, bytes]]:
    """`(run id, write prints bytes, own-edits bytes)` of every run record that holds either."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    out: List[Tuple[str, bytes, bytes]] = []
    for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        try:
            names = os.listdir(root / base)
        except OSError:
            continue
        for name in names:
            blobs = []
            for leaf in (run_write_prints.PRINTS_FILE, own_edit_journal.JOURNAL_FILE):
                try:
                    with open(os.path.join(root, base, name, leaf), "rb") as fh:
                        blobs.append(fh.read())
                except OSError:
                    blobs.append(b"")
            if any(blobs):
                out.append((name, blobs[0], blobs[1]))
    return out


def _record_names_path(prints: bytes, journal: bytes, path: str) -> bool:
    needle = path.encode("utf-8")
    if needle in prints:
        try:
            if path in json.loads(prints):
                return True
        except (ValueError, TypeError):
            pass
    if needle in journal:
        for line in journal.split(b"\n"):
            if needle not in line:
                continue
            try:
                if json.loads(line).get("path") == path:
                    return True
            except (ValueError, AttributeError):
                continue
    return False


class RunEvidence:
    """What the run records say about who wrote which file. Tests inject an object with these methods."""

    def __init__(self, root: Path, run_id: str) -> None:
        self.root = Path(root)
        self.run_id = run_id
        self._written: Optional[frozenset] = None
        self._declared: Optional[frozenset] = None
        self._lineage: Optional[tuple] = None
        self._claimants: Dict[str, tuple] = {}

    def _lineage_dirs(self) -> tuple:
        if self._lineage is None:
            from coordinator_core.ops.dispatch_emit import own_edit_journal
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            self._lineage = tuple(own_edit_journal._lineage_dirs(record_dir(self.root, self.run_id)))
        return self._lineage

    def written(self) -> frozenset:
        """Paths the run or its lineage recorded writing."""
        if self._written is None:
            from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            found = set(own_edit_journal.entries(record_dir(self.root, self.run_id)))
            for rec in self._lineage_dirs():
                found.update(run_write_prints.read(self.root, rec.name) or {})
            self._written = frozenset(found)
        return self._written

    def declared(self) -> frozenset:
        """Paths the run or its lineage declares it writes."""
        if self._declared is None:
            from coordinator_core.ops.dispatch_emit.own_delta_live import declared_paths

            found: set = set()
            for rec in self._lineage_dirs():
                found |= declared_paths(self.root, rec.name)
            self._declared = frozenset(found)
        return self._declared

    def claimants(self, path: str) -> tuple:
        """Unlanded runs outside the lineage that recorded writing `path`."""
        if path not in self._claimants:
            from coordinator_core.git import call_io_scope
            from coordinator_core.ops.dispatch_emit.hunk_provenance import _owner_landed

            mine = {rec.name for rec in self._lineage_dirs()} | {self.run_id}
            records = call_io_scope.memo("catalog-claim-records", str(self.root), lambda: _claim_records(self.root))
            self._claimants[path] = tuple(
                sorted(
                    rid
                    for rid, prints, journal in records
                    if rid not in mine and _record_names_path(prints, journal, path) and not _owner_landed(self.root, rid)
                )
            )
        return self._claimants[path]

    def may_name(self, owner: str, path: str) -> bool:
        from coordinator_core.ops.dispatch_emit.hunk_provenance import _may_name_owner

        return _may_name_owner(self.root, owner, path)

    def own_view(self, path: str) -> Optional[bytes]:
        """The run's own image of module `path`, None when none derives."""
        from coordinator_core.ops.dispatch_emit.own_delta_live import declared_paths, derive_own_delta

        delta = derive_own_delta(self.root, self.run_id, [path], declared=declared_paths(self.root, self.run_id)).get(path)
        return delta.image if delta is not None else None


def _evidence_for(root: Path, run_id: str) -> RunEvidence:
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo("catalog-evidence", f"{root}\0{run_id}", lambda: RunEvidence(root, run_id))


# -- ownership ---------------------------------------------------------------


def _module_paths(module: object) -> Tuple[str, ...]:
    if not isinstance(module, str) or not module:
        return ()
    base = module.replace(".", "/")
    return (base + ".py", base + "/__init__.py")


def _paths_of(before: Optional[dict], after: Optional[dict]) -> Tuple[str, ...]:
    modules = dict.fromkeys(e.get("module") for e in (before, after) if e is not None)
    return tuple(p for m in modules for p in _module_paths(m))


def _judge_view(evidence, op: str, path: str, before: Optional[dict], after: Optional[dict]) -> Tuple[bool, Optional[dict]]:
    """Judge one op of a module two runs changed on the run's own view of it: `(owned, built entry)`."""
    view = evidence.own_view(path)
    if view is None:
        return False, None
    try:
        tree = ast.parse(view)
    except (SyntaxError, ValueError):
        return False, None
    handlers = _handlers(tree)
    if after is None:
        return op not in handlers, None
    if op not in handlers:
        return False, None
    handler = handlers[op]
    if handler is None or (before is not None and before.get("description") == after.get("description")):
        return True, None
    description = _describe(op, handler, ast.get_docstring(tree, clean=True))
    if before is not None and description == before.get("description"):
        return False, None
    if description == after.get("description"):
        return True, None
    return True, {**after, "description": description, "summary": _summary(description)}


def _judge(evidence, op: str, before: Optional[dict], after: Optional[dict]) -> Tuple[bool, Optional[dict]]:
    """`(the run owns op's change, the entry to build instead of the tree's)`."""
    paths = _paths_of(before, after)
    if not paths:
        return False, None
    written = evidence.written()
    mine = written | evidence.declared()
    moved = before is not None and after is not None and before.get("module") != after.get("module")
    hits = [p for p in paths if p in mine]
    if hits:
        contested = [p for p in hits if evidence.claimants(p)]
        if contested and not moved:
            return _judge_view(evidence, op, contested[0], before, after)
        return True, None
    if any(evidence.claimants(p) for p in paths):
        return False, None
    if before is not None and after is not None and not moved:
        return bool(written & _CONTRACT_SOURCES), None
    return _REGISTRY_MAP in written and not evidence.claimants(_REGISTRY_MAP), None


def _owner(evidence, before: Optional[dict], after: Optional[dict]) -> str:
    for path in _paths_of(before, after):
        for run_id in evidence.claimants(path):
            if evidence.may_name(run_id, path):
                return run_id
    return "unknown"


def _catalog_entries(
    head_catalog: Optional[bytes], tree_catalog: Optional[bytes]
) -> Tuple[Dict[str, bytes], Dict[str, bytes]]:
    """`(head spans, tree spans)` of `op-catalog.json`, keyed by op."""
    return _split(CATALOG, head_catalog, tree=False)[1], _split(CATALOG, tree_catalog, tree=True)[1]


def own_ops(root: Path, run_id: str, head_catalog: bytes, tree_catalog: bytes, *, evidence=None) -> frozenset:
    """The ops added, removed or changed between the two `op-catalog.json` blobs that the run owns."""
    before, after = _catalog_entries(head_catalog, tree_catalog)
    evidence = evidence or _evidence_for(Path(root), run_id)
    return frozenset(
        op
        for op in {*before, *after}
        if before.get(op) != after.get(op) and _judge(evidence, op, _entry(before.get(op)), _entry(after.get(op)))[0]
    )


def load_images(
    root: Path, head: Optional[Mapping[str, bytes]] = None, tree: Optional[Mapping[str, bytes]] = None
) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Optional[bytes]]]:
    """`(head, tree)` maps of all three generated paths, reading HEAD and the worktree only for those not given."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_blobs

    root = Path(root)
    head_out: Dict[str, Optional[bytes]] = dict(head or {})
    tree_out: Dict[str, Optional[bytes]] = dict(tree or {})
    missing = [p for p in GENERATED if p not in head_out]
    if missing:
        common = resolve_git_common_dir(root)
        entries = head_blobs(root, missing)
        for path in missing:
            entry = entries.get(path)
            obj = read_object(common, entry[1]) if entry is not None else None
            head_out[path] = obj[1] if obj is not None else None
    for path in GENERATED:
        if path not in tree_out:
            try:
                tree_out[path] = (root / path).read_bytes().replace(b"\r\n", b"\n")
            except OSError:
                tree_out[path] = None
    return head_out, tree_out


def _lines(data: bytes, span: Optional[bytes]) -> str:
    at = data.find(span) if span is not None else -1
    if at < 0:
        return ""
    first = data.count(b"\n", 0, at) + 1
    last = first + span.count(b"\n")
    return f"{first}-{last}" if last > first else str(first)


def own_image(
    root: Path,
    run_id: str,
    path: str,
    head: Mapping[str, bytes],
    tree: Mapping[str, bytes],
    *,
    evidence=None,
) -> dict:
    """`{"bytes", "excluded": [{"op", "owner", "lines"}]}`: HEAD's bytes of `path` with only the run's
    entries replaced, added or removed. `head` and `tree` map generated paths to bytes; a path they
    lack is loaded by `load_images`. `lines` are the excluded entry's tree-side lines ("" when removed).
    Raises CatalogUnsplittable when HEAD or the tree cannot be cut into entries."""
    if path not in GENERATED:
        raise ValueError(f"{path} is not a generated op catalog")
    if any(p not in head or p not in tree for p in (CATALOG, path)):
        head, tree = load_images(Path(root), head, tree)
    cat_before, cat_after = _catalog_entries(head.get(CATALOG), tree.get(CATALOG))
    prefix, head_spans, suffix = _split(path, head.get(path), tree=False)
    tree_spans = _split(path, tree.get(path), tree=True)[1]
    tool_ops = {mcp_tool_name(op): op for op in {*cat_before, *cat_after}}
    head_spans = _by_op(path, head_spans, tool_ops)
    tree_spans = _by_op(path, tree_spans, tool_ops)
    evidence = evidence or _evidence_for(Path(root), run_id)

    image = dict(head_spans)
    excluded: list = []
    applied = False
    tree_bytes = (tree.get(path) or b"").replace(b"\r\n", b"\n")
    for op in sorted({*head_spans, *tree_spans}):
        if head_spans.get(op) == tree_spans.get(op):
            continue
        before, after = _entry(cat_before.get(op)), _entry(cat_after.get(op))
        owned, built = _judge(evidence, op, before, after)
        if not owned:
            excluded.append(
                {"op": op, "owner": _owner(evidence, before, after), "lines": _lines(tree_bytes, tree_spans.get(op))}
            )
            continue
        applied = True
        span = tree_spans.get(op)
        if built is not None and span is not None:
            rendered = render_contracts([built])[_RENDER_KEY[path]].encode("utf-8")
            span = (_split_doc(rendered) if path == DOC else _split_json(path, rendered))[1][0][1]
        if span is None:
            image.pop(op, None)
        else:
            image[op] = span
    data = _join(path, prefix, image, suffix) if applied else head[path]
    return {"bytes": data, "excluded": excluded}
