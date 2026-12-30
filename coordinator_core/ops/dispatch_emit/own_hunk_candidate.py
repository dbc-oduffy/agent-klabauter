"""A run's landing candidate for one path: HEAD plus only the hunks the run recorded or declared.

`candidate(repo_root, run_id, path, head_bytes, tree_bytes)` diffs the tree against HEAD and classifies each
hunk. Own: its exact (removed, added) block is in a blob the run recorded for `path` (`kept.json`, the
halt's `touched-blobs.json`), or the run declares `path` in its manifest and no other run recorded the
block. A block the run recorded is own even when a peer recorded it too, unless the print ledger
(`print_log.jsonl`) proves order: the peer's earliest print holding it is at or before the `window_start` of
the run's earliest print holding it, no kept blob of the run holds it. A block only in an earlier print of the
run is own when that print predates the peer's window. A null or overlapping window is a tie: the block stays
own and is named in `ambiguous`. Foreign: any other hunk, named by the other run that recorded it, else
`unknown`; its entry is `mixed` when it shares a changed line with a block of the run's logged prints.
Foreign hunks are excluded from `bytes`; a path whose delta cannot be classified is refused. Zero spawn, never
raises; `head_bytes` and `tree_bytes` are check-in form.
An explicitly superseded chain parent's records carry forward. A large changed middle requires an exact
recorded worktree blob and a bounded match with no coarse spans.

`close_over(root, paths, withheld, ...)` is the path-level closure the checkpoint, halt and terminal commits
share: the further staged paths that must leave because a withheld path's definition or module left.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional, Sequence

UNKNOWN_OWNER = "unknown"
COARSE = "coarse"
NO_EVIDENCE = "no-evidence"
TEST_OF_WITHHELD_REASON = "test of a row whose code is withheld: the row lands whole or waits"
CONSUMER_REASON = "consumer of a withheld producer: {why}"


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


def _is_test_path(root: Path, path: str) -> bool:
    """Whether `path` runs as a test under the repo's collection rules (`halt_landed_closure.is_test_module`)."""
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import is_test_module

    return is_test_module(root, path)


def _stem_tests(root: Path, paths: Sequence[str], held: set) -> set:
    """Staged test paths named `test_<stem>.py`, beside or under `tests/` of a withheld `<stem>.py`."""
    want: set = set()
    for h in held:
        if h.endswith(".py") and not _is_test_path(root, h):
            parent, _, name = h.rpartition("/")
            for d in (parent, f"{parent}/tests" if parent else "tests"):
                want.add(f"{d}/test_{name}" if d else f"test_{name}")
    return {p for p in paths if p not in held and p in want}


def import_pattern(stem: str) -> "re.Pattern[str]":
    """Regex matching an import line (`from ... import`, `import ...`) that names module `stem`."""
    return re.compile(rf"^\s*(?:from|import)\s[^\n]*\b{re.escape(stem)}\b", re.MULTILINE)


HELPER_IMPORT_HOPS = 3


_IMPORT_PARSES: ContextVar[Optional[dict]] = ContextVar("own_hunk_import_parses", default=None)


@contextmanager
def shared_imports() -> Iterator[None]:
    """Within this scope each distinct source text is scanned for imports once; a nested entry reuses the outer
    scope. Keyed by text digest, so a rewritten file is scanned again; nothing outlives the outermost exit."""
    if _IMPORT_PARSES.get() is not None:
        yield
        return
    token = _IMPORT_PARSES.set({})
    try:
        yield
    finally:
        _IMPORT_PARSES.reset(token)


def _import_statements(text: str) -> list:
    """The import records of `text` by line scan; depends on the text alone. The list is shared, read-only."""
    from coordinator_core.ops.dispatch_emit.landing_reach import _scan_imports

    held = _IMPORT_PARSES.get()
    if held is None:
        return _scan_imports(text.replace("\\\n", " "))
    key = hashlib.sha1(text.encode("utf-8", "surrogatepass")).digest()
    if key not in held:
        held[key] = _scan_imports(text.replace("\\\n", " "))
    return held[key]


def _imported_files(root: Path, rel: str, text: str) -> list:
    """Repo-local `.py` paths (posix, relative to `root`) that the import statements of `text`, the source of
    `rel`, name; an import with no file under `root` contributes nothing. Line scan, no AST: it also sees
    import lines inside strings, which only widens the closure. Inside a `call_io_scope` each (path, text) is
    scanned once; the list is shared, read-only."""
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo(f"imported-files\0{root}\0{rel}", text, lambda: _scan_imported_files(root, rel, text))


def _scan_imported_files(root: Path, rel: str, text: str) -> list:
    pkg = rel.split("/")[:-1]
    names: set = set()
    for rec in _import_statements(text):
        base = [part for part in rec.module.split(".") if part]
        if rec.level:
            keep = len(pkg) - (rec.level - 1)
            if keep < 0:
                continue
            base = pkg[:keep] + base
        names.add("/".join(base))
        names.update("/".join([*base, name]) for name in rec.names if name != "*")
    files: list = []
    prefix = os.fspath(root)
    for stem in sorted(names - {""}):
        for cand in (f"{stem}.py", f"{stem}/__init__.py"):
            if os.path.isfile(f"{prefix}/{cand}"):
                files.append(cand)
                break
    return files


def _import_tests(root: Path, paths: Sequence[str], held: set, own: set) -> set:
    """Staged test paths whose import line names the module of a withheld `.py` path that is in `own`, directly
    or through repo-local modules it imports (a shared test helper), up to `HELPER_IMPORT_HOPS` hops. Reads
    file text only."""
    targets = sorted(h for h in held & own if h.endswith(".py") and not _is_test_path(root, h))
    patterns = [import_pattern(h.rpartition("/")[2][:-3]) for h in targets]
    found: set = set()
    if not patterns:
        return found
    texts: dict = {}

    def text_of(rel: str) -> Optional[str]:
        if rel not in texts:
            try:
                texts[rel] = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[rel] = None
        return texts[rel]

    def reaches(rel: str, text: str, hops: int, seen: dict) -> bool:
        if any(pat.search(text) for pat in patterns):
            return True
        if hops <= 0:
            return False
        for dep in _imported_files(root, rel, text):
            if seen.get(dep, -1) >= hops - 1:
                continue
            seen[dep] = hops - 1
            if dep in targets:
                return True
            dep_text = text_of(dep) if dep not in held else None
            if dep_text is not None and reaches(dep, dep_text, hops - 1, seen):
                return True
        return False

    for p in paths:
        if p in held or not p.endswith(".py") or not _is_test_path(root, p):
            continue
        text = text_of(p)
        if text is not None and reaches(p, text, HELPER_IMPORT_HOPS, {p: HELPER_IMPORT_HOPS}):
            found.add(p)
    return found


PAIRED_PATH_REASON = TEST_OF_WITHHELD_REASON + ": names {path}"
_GENERIC_STEMS = frozenset({"readme", "skill", "index", "__init__", "conftest", "config", "settings", "package"})


def _named_tests(root: Path, paths: Sequence[str], held: set, texts: dict) -> dict:
    """`{staged test path: withheld path}` for each staged `.py` test whose text names a withheld non-test path:
    by its repo-relative path (any extension) or, for a non-`.py` path, by a distinctive basename literal
    (not a generic stem such as README or SKILL). Reads file text only."""
    targets: list = []
    for h in sorted(held):
        if _is_test_path(root, h):
            continue
        name = h.rpartition("/")[2]
        patterns = [re.compile(rf"(?<![\w./-]){re.escape(h)}(?![\w])")]
        stem = name.rpartition(".")[0]
        if not h.endswith(".py") and stem and stem.lower() not in _GENERIC_STEMS:
            patterns.append(re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w])"))
        targets.append((h, patterns))
    found: dict = {}
    if not targets:
        return found
    for p in paths:
        if p in held or not p.endswith(".py") or not _is_test_path(root, p):
            continue
        if p not in texts:
            try:
                texts[p] = (root / p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[p] = None
        text = texts[p]
        if text is None:
            continue
        for h, patterns in targets:
            if any(pat.search(text) for pat in patterns):
                found[p] = h
                break
    return found


def close_over(
    root: Path, paths: Sequence[str], withheld: Sequence[str], blobs: Optional[dict] = None,
    message: str = "", *, pair_by_stem: bool = True, own_sources: Optional[Sequence[str]] = None,
) -> dict:
    """`{path: reason}` for each staged path in `paths` that must leave with `withheld`: a test of a
    withheld module (a plan row's test when `message` names the plan; also `test_<stem>.py` beside or
    under `tests/` of a withheld `<stem>.py` unless `pair_by_stem` is False; when `own_sources` is given,
    also a staged test whose import line names a withheld `.py` in `own_sources` or one this closure
    already withheld; and, with `own_sources`, a staged test whose text names a withheld non-test path by
    path or, for a non-`.py` path, by distinctive basename) and a consumer of a definition that exists only
    in a withheld path. A path that
    leaves is itself withheld for the next pass, so the result is a fixpoint. `blobs` overrides a staged
    path's worktree content. Zero git spawns; never raises."""
    found: dict = {}
    try:
        from coordinator_core.git import checkpoint_hunks as ch

        root = Path(root)
        norm = [_norm(p) for p in paths]
        held = {_norm(p) for p in withheld}
        named_texts: dict = {}
        while True:
            fresh: dict = {}
            tests = set(ch.tests_of_withheld_code(root, message, norm, sorted(held))) if message else set()
            if pair_by_stem:
                tests |= _stem_tests(root, norm, held)
            if own_sources is not None:
                tests |= _import_tests(root, norm, held, {_norm(p) for p in own_sources} | set(found))
            for p in sorted(tests - held):
                fresh[p] = TEST_OF_WITHHELD_REASON
            if own_sources is not None:
                for p, target in _named_tests(root, norm, held, named_texts).items():
                    fresh.setdefault(p, PAIRED_PATH_REASON.format(path=target))
            consumers = ch.consumers_of_withheld_definitions(root, norm, sorted(held | set(fresh)), blobs)
            for p, why in consumers.items():
                if _norm(p) not in held and _norm(p) not in fresh:
                    fresh[_norm(p)] = CONSUMER_REASON.format(why=why)
            if not fresh:
                return found
            found.update(fresh)
            held |= set(fresh)
    except Exception:  # noqa: BLE001 -- unjudgeable: keep what earlier passes already withheld
        return found


def _key(blob: bytes) -> list:
    return [ln.rstrip(b"\r\n") for ln in blob.splitlines(True)]


def _lines(first: int, last: int, deletion: bool) -> str:
    if deletion:
        return f"{first} (deletion)"
    return f"{first}-{last}" if last > first else str(first)


def split_opcodes(head_keys: list, keys: list) -> list:
    """`(tag, i1, i2, j1, j2)` of each changed span of `keys` against `head_keys`, split at patience anchors past
    the match bound (`run_hunk_claims.anchored_opcodes`); within the bound the spans equal `changed_opcodes`."""
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    ops, _coarse = rhc.anchored_opcodes(head_keys, keys)
    return [op for op in ops if op[0] != "equal"]


def is_coarse_span(i1: int, i2: int, j1: int, j2: int) -> bool:
    """True for a `replace` span whose larger side is past the match bound: an unmatched span, not a diff.
    A long pure insert or delete is exact and never coarse."""
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    return i2 > i1 and j2 > j1 and max(i2 - i1, j2 - j1) > rhc.MAX_MATCHED_MIDDLE


def _opcodes(root: Path, common: Path, path: str, head_keys: list, shas) -> Iterator[tuple]:
    """`(keys, i1, i2, j1, j2)` of each changed span of each recorded blob in `shas` against HEAD (`split_opcodes`);
    an unreadable or unliftable blob contributes nothing."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    for sha in shas:
        obj = git_objects.read_object(common, sha)
        lifted = kept_work.checkin_form(root, path, obj[1]) if obj is not None and obj[0] == "blob" else None
        if lifted is None:
            continue
        keys = _key(lifted)
        for _tag, i1, i2, j1, j2 in split_opcodes(head_keys, keys):
            yield keys, i1, i2, j1, j2


def _blocks(root: Path, common: Path, path: str, head_keys: list, shas) -> set:
    """`{(removed, added)}` blocks of each recorded blob in `shas` against HEAD."""
    return {
        (tuple(head_keys[i1:i2]), tuple(keys[j1:j2]))
        for keys, i1, i2, j1, j2 in _opcodes(root, common, path, head_keys, shas)
    }


def _record_parts(record_dir: Path, path: str) -> tuple:
    """`(lineage shas, latest print sha | None)` a run's record names for `path`: kept blobs and the
    touched run blob, then the latest write print."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling

    kept, touched, printed = call_io_scope.memo(
        "own-hunk-recorded", str(record_dir),
        lambda: (kept_work.kept_fingerprints(record_dir), stranded_sibling.read(record_dir), printed_blobs(record_dir)),
    )
    shas = set(kept.get(path, ()))
    run_blob = touched.get(path, {}).get("run")
    if run_blob:
        shas.add(run_blob)
    return shas, printed.get(path) or None


def _recorded(record_dir: Path, path: str) -> set:
    """Blob shas a run's record names for `path`: kept blobs, the touched run blob and the latest write print."""
    lineage, printed = _record_parts(record_dir, path)
    return lineage | ({printed} if printed else set())


def printed_blobs(record_dir: Path) -> dict:
    """`{path: blob sha}` of the run's write prints (`write_prints.json` in its record dir); a deleted print drops."""
    import json

    from coordinator_core.ops.dispatch_emit import run_write_prints

    def parse(raw: bytes) -> dict:
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {run_write_prints._norm(p): s for p, s in data.items() if isinstance(p, str) and isinstance(s, str) and s}

    return run_write_prints.stat_cached(Path(record_dir) / run_write_prints.PRINTS_FILE, parse) or {}


def _lineage_ids(root: Path, run_id: str) -> frozenset:
    """`run_id` plus its warp/ask lineage members; their records are the run's own, never a peer's."""
    from coordinator_core.ops.dispatch_emit import run_lineage

    try:
        return frozenset(run_lineage.run_lineage_ids(Path(root), run_id)) | {run_id}
    except (OSError, ValueError, TypeError):  # unreadable lineage: the run alone
        return frozenset({run_id})


def _recent_dirs(root: Path, run_id: str, cap: Optional[int] = None) -> list:
    """`stranded_sibling.recent_run_dirs` of the record root without `run_id`, listed once per `call_io_scope`
    per cap."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    base = Path(root) / RECORD_DIR_ROOT
    if cap is None:
        return call_io_scope.memo(
            "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
        )
    return call_io_scope.memo(
        "review-prep-same-session-dirs", f"{base}\0{run_id}",
        lambda: stranded_sibling.recent_run_dirs(base, run_id, cap),
    )


def _json_doc(path: Path) -> dict:
    """The JSON object at `path`, `{}` when absent or unreadable; read and parsed once per `call_io_scope` while
    its (mtime_ns, size) is unchanged. Callers never mutate the result."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object

    if not call_io_scope.scope_open():
        return _read_json_object(path) or {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    return call_io_scope.memo(
        "own-hunk-json", f"{path}\0{st.st_mtime_ns}\0{st.st_size}", lambda: _read_json_object(path) or {}
    )


def _journal(rdir: Path) -> dict:
    """`own_edit_journal.entries(rdir)`, read once per `call_io_scope`. Callers never mutate the result."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    return call_io_scope.memo("own-hunk-journal", str(rdir), lambda: own_edit_journal.entries(rdir))


def _peer_dirs(root: Path, run_id: str, path: str, dropped: Optional[dict] = None) -> dict:
    """`{run id: record dir}` of the most recent other runs (`stranded_sibling.recent_run_dirs` bounds
    them) plus the halted runs holding hunks of `path`, less each peer that landed or whose recorded delta
    for `path` is already in HEAD (`hunk_provenance._co_owner_live`'s two halves); a peer whose liveness cannot be
    read stays. `dropped` (out-param) receives the peers left out."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, hunk_provenance
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    base = Path(root) / RECORD_DIR_ROOT
    recent = _recent_dirs(root, run_id)
    own = _lineage_ids(root, run_id)
    dirs = {name: rdir for name, rdir in recent if name not in own}
    try:
        for name in co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=run_id):
            if name not in own and (base / name).is_dir():
                dirs.setdefault(name, base / name)
    except Exception:  # noqa: BLE001 -- no halted attribution: the recent runs stand
        pass
    from coordinator_core.git import call_io_scope

    # `_co_owner_live` in two halves: landed is per run and asked once per scope, the HEAD delta is per path.
    landed: dict = call_io_scope.memo("peer-run-landed", str(root), dict)
    live: dict = {}
    for name, rdir in dirs.items():
        try:
            if name not in landed:
                landed[name] = hunk_provenance._owner_landed(Path(root), name)
            if landed[name] or hunk_provenance._delta_in_head(Path(root), name, path):
                if dropped is not None:
                    dropped[name] = rdir
                continue
        except Exception:  # noqa: BLE001 -- unreadable landing evidence keeps the peer
            pass
        live[name] = rdir
    return live


def _landed_dirs(root: Path, dropped: dict) -> dict:
    """The runs of `dropped` that landed: a line HEAD lacks and only they recorded has no proven owner."""
    from coordinator_core.ops.dispatch_emit import hunk_provenance

    return {name: rdir for name, rdir in dropped.items() if hunk_provenance._owner_landed(Path(root), name)}


def _holds_nothing(rdir: Path) -> bool:
    """True when the run behind `rdir` is superseded or abandoned: it is no holder of any line, and a line only
    it recorded has no proven owner. `_peer_dirs` already leaves out a landed run (`_landed_dirs`)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object
    from coordinator_core.ops.dispatch_emit.halted_run import STATUS_HALTED, STATUS_SUPERSEDED

    marker = _read_json_object(Path(rdir) / "halted.json") or {}
    status = marker.get("status")
    return status == STATUS_SUPERSEDED or (status == STATUS_HALTED and marker.get("halted") == "abandoned")


def _peer_owners(root: Path, common: Path, run_id: str, path: str, head_keys: list, dirs: Optional[dict] = None) -> dict:
    """`{block: run id}` over the most recent other runs' recorded blobs for `path`; `dirs` overrides
    the `_peer_dirs` scan."""
    owners: dict = {}
    for name, rdir in sorted((_peer_dirs(root, run_id, path) if dirs is None else dirs).items()):
        shas = _recorded(rdir, path)
        if shas:
            for block in _blocks(root, common, path, head_keys, sorted(shas)):
                owners.setdefault(block, name)
    return owners


def _logged(root: Path, common: Path, run_id: str, path: str, head_keys: list) -> list:
    """`[(entry, [(i1, i2, block)])]` for each undropped ledger print of `path` by `run_id`, in append
    order; a print whose blob cannot be read has no spans."""
    from coordinator_core.ops.dispatch_emit import run_write_prints as rwp

    want = rwp._norm(path)
    out: list = []
    for entry in rwp.print_log(root, run_id):
        if entry["path"] != want or entry["dropped"] or entry["at"] is None:
            continue
        spans = [
            (i1, i2, (tuple(head_keys[i1:i2]), tuple(keys[j1:j2])))
            for keys, i1, i2, j1, j2 in _opcodes(root, common, path, head_keys, [entry["sha"]])
        ]
        out.append((entry, spans))
    return out


def _earliest(logged: list, owner: str) -> dict:
    """`{block: {"at", "window_start", "owner"}}` of the earliest print (smallest `at`) holding each block."""
    first: dict = {}
    for entry, spans in logged:
        for _i1, _i2, block in spans:
            held = first.get(block)
            if held is None or entry["at"] < held["at"]:
                first[block] = {"at": entry["at"], "window_start": entry["window_start"], "owner": owner}
    return first


def _order(own: Optional[dict], peer: Optional[dict]) -> Optional[str]:
    """`"peer"` when the peer's print is at or before the run's window start, `"own"` when the run's
    print is at or before the peer's window start, else None (no proved order)."""
    if own is None or peer is None:
        return None
    if own["window_start"] is not None and peer["at"] <= own["window_start"]:
        return "peer"
    if peer["window_start"] is not None and own["at"] <= peer["window_start"]:
        return "own"
    return None


def _touches(span: tuple, other: tuple) -> bool:
    """True when two `(i1, i2, block)` HEAD ranges overlap, or an insertion sits within or at the edge of the other."""
    (a1, a2, _a), (b1, b2, _b) = span, other
    if a1 == a2 or b1 == b2:
        return b1 <= a1 <= b2 if b1 != b2 else a1 <= b1 <= a2
    return a1 < b2 and b1 < a2


def _declares(root: Path, run_id: str, path: str) -> bool:
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc
    from coordinator_core.ops.dispatch_emit.stranded_sibling import _declared_paths

    rdir = record_dir(root, run_id)
    return path in call_io_scope.memo("own-hunk-declared", str(rdir), lambda: _declared_paths(_manifest_doc(rdir)))


def _chain_ask(root: Path, run_id: str) -> Optional[Path]:
    """Record dir of the ask that the first attempt of `run_id`'s lineage continued and superseded, else None."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    from coordinator_core.git import call_io_scope

    def find() -> Optional[Path]:
        for member in (run_id, *sorted(_lineage_ids(root, run_id) - {run_id}, reverse=True)):
            found = _superseded_parent(root, member, record_dir(root, member))
            if found is not None:
                return found
        return None

    return call_io_scope.memo("chain-ask", f"{root}\0{run_id}", find)


def _superseded_parent(root: Path, run_id: str, run_dir: Path) -> Optional[Path]:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import STATUS_SUPERSEDED, SUPERSEDED_BY_SUCCESSOR
    from coordinator_core.ops.dispatch_emit.run_lineage import read_run_once

    parent = (read_run_once(run_dir) or {}).get("chain_parent")
    if not isinstance(parent, str) or parent == run_id or not safe_id(parent):
        return None
    parent_dir = record_dir(root, parent)
    marker = _json_doc(parent_dir / "halted.json")
    evidence = marker.get("superseded_evidence")
    if (
        marker.get("status") == STATUS_SUPERSEDED
        and marker.get("superseded_by") == run_id
        and isinstance(evidence, dict)
        and evidence.get("kind") == SUPERSEDED_BY_SUCCESSOR
        and evidence.get("successor") == run_id
    ):
        return parent_dir
    return None


def candidate(
    repo_root: Path, run_id: str, path: str, head_bytes: Optional[bytes], tree_bytes: bytes,
    *, declared: Optional[bool] = None,
) -> dict:
    """`{"bytes", "excluded": [{"lines", "owner"[, "mixed"]}][, "ambiguous": [{"lines", "owner"}]]}` when
    `path` can be landed as HEAD plus the run's own hunks (`excluded` empty: the tree is the run's own and
    `bytes` is `tree_bytes`; `ambiguous` names own blocks whose print order against a peer is unproved),
    else `{"refused": reason, "lines", "owner"}` naming the first hunk it could not attribute and a
    `foreign` list of every one. `lines` are tree-side ranges. `declared` overrides the manifest read: True
    lets the run own every hunk no other run recorded, False requires a recorded block for every own hunk."""
    try:
        return _candidate(Path(repo_root), run_id, path, head_bytes or b"", tree_bytes, declared)
    except Exception as exc:  # noqa: BLE001 -- unknown is refused, never landed
        return {"refused": NO_EVIDENCE, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": [], "error": str(exc)}


PRE_STAGE_DIRT = "pre-stage-dirt"


def _stripped(root: Path, common: Path, path: str, sha: str) -> Optional[list]:
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work

    obj = read_object(common, sha)
    lifted = kept_work.checkin_form(root, path, obj[1]) if obj is not None and obj[0] == "blob" else None
    return None if lifted is None else [ln.strip() for ln in _key(lifted)]


def _owner_sessions(rdir: Path) -> frozenset:
    """Session ids that own the run behind `rdir` (`run-stage.json`); empty when unrecorded."""
    doc = _json_doc(Path(rdir) / "run-stage.json")
    ids = {doc.get("session_id"), doc.get("submitter_session_id"), *(doc.get("driver_session_ids") or [])}
    return frozenset(i for i in ids if isinstance(i, str) and i)


def _pre_stage_sha(rdir: Path, path: str) -> Optional[str]:
    pre = _json_doc(Path(rdir) / "stage-dirt.json").get("pre_stage")
    sha = pre.get(path) if isinstance(pre, dict) else None
    return sha if isinstance(sha, str) and sha else None


def _em_sessions(root: Path, run_id: str) -> frozenset:
    """Sessions owning `run_id`'s lineage and the asks that chained it: a warp child's own stage names only its
    driver, its `chain_parent` ask names the EM that submitted it."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.run_lineage import read_run_once

    sessions: frozenset = frozenset()
    for member in _lineage_ids(root, run_id):
        sessions |= _owner_sessions(record_dir(root, member))
        parent = (read_run_once(record_dir(root, member)) or {}).get(ledger.CHAIN_PARENT_FIELD)
        if isinstance(parent, str) and ledger.safe_id(parent):
            sessions |= _owner_sessions(record_dir(root, parent))
    return sessions


def _same_owner_recorded(root: Path, run_id: str, path: str, sha: str) -> bool:
    """True when a recent run of the same owner session recorded or withheld exactly blob `sha` for `path`, whether it
    still holds the path or was released or superseded: the bytes are that EM's engine work, not a hand edit."""
    from coordinator_core.ops.dispatch_emit import hunk_provenance

    mine = _em_sessions(root, run_id)
    if not mine:
        return False
    own = _lineage_ids(root, run_id)
    for name, rdir in _recent_dirs(root, run_id):
        if name in own:
            continue
        if hunk_provenance.recorded_own_delta(root, name).get(_norm(path)) != sha and sha not in _recorded(rdir, path):
            continue
        if mine & _em_sessions(root, name):
            return True
    return False


SAME_SESSION_SCAN_CAP = 512


def _same_session_explained(
    root: Path, common: Path, run_id: str, path: str, tree_lines: list, wanted: set, sessions: frozenset, skip: set,
) -> set:
    """The stripped lines of `wanted` that an older run of an owner session in `sessions` journaled (`own-edits.jsonl`
    new text) or recorded (kept, printed or logged blobs) for `path`, whether or not it is a peer. Looks only at the
    `SAME_SESSION_SCAN_CAP` newest run dirs outside `skip`, reads a run's session before its journal, and stops once
    `wanted` is covered. A blob or whole-file write equal to the tree explains nothing: it would explain every line."""
    import json

    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, run_write_prints

    if not sessions or not wanted:
        return set()
    recent = _recent_dirs(root, run_id, SAME_SESSION_SCAN_CAP)
    keys = {journal.norm_path(path), run_write_prints._norm(path)}
    found: set = set()
    for name, rdir in recent:
        if name in skip or not sessions & _owner_sessions(rdir):
            continue
        texts: list = []
        raw = call_io_scope.read_bytes(journal.journal_path(rdir))
        for line in (raw or b"").decode("utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if journal._valid(entry) and journal.norm_path(entry["path"]) in keys:
                texts.append(entry["new"])
        for text in texts:
            lines = [ln.strip() for ln in _key(text.encode("utf-8"))]
            if lines != tree_lines:
                found.update(lines)
        shas = set(_recorded(rdir, path)) | {
            e["sha"] for e in run_write_prints.print_log(root, name) if e["path"] == run_write_prints._norm(path) and not e["dropped"]
        }
        for sha in shas:
            lines = _stripped(root, common, path, sha)
            if lines is not None and lines != tree_lines:
                found.update(lines)
        if wanted <= found:
            break
    return found & wanted


TRIVIAL_LINE_ALNUM = 12
COMMON_LINE_OWNERS = 3
#: A line this often in one file (a generated catalog's boilerplate) is no lone evidence of an owner.
COMMON_LINE_REPEATS = 3
CONTIGUOUS_RUN = 3
#: A peer whose record matches only one added line is named only while its run (by its run id's stamp) is this young:
#: one shared line from a weeks-old run is coincidence, not an unlanded edit (Mac c7b973: 12 November runs, 1 line each).
LONE_LINE_PEER_AGE_S = 7 * 86400


def _real_matches(tree_lines: list, wanted: set, peer_lines: list, holders: dict) -> int:
    """How many of the tree's added lines `wanted` (not yet explained) are real evidence that the peer blob
    `peer_lines` wrote them: a line short on alphanumerics or held by `COMMON_LINE_OWNERS` or more peers' blobs is
    shared by coincidence (`}`, `return None`, `import json`) and counts only inside a run of `CONTIGUOUS_RUN` or more
    consecutive non-blank tree lines the blob also holds consecutively; any other shared line counts alone."""
    mine = {ln for ln in peer_lines if ln} & wanted
    if not mine:
        return 0
    seq = [ln for ln in tree_lines if ln]
    theirs = [ln for ln in peer_lines if ln]
    pairs = set(zip(theirs, theirs[1:]))
    counts = Counter(seq)
    real = {
        ln for ln in mine
        if sum(c.isalnum() for c in ln.decode("utf-8", errors="replace")) >= TRIVIAL_LINE_ALNUM
        and holders.get(ln, 0) < COMMON_LINE_OWNERS
        and counts[ln] < COMMON_LINE_REPEATS
    }
    run: list = []
    for i, ln in enumerate(seq):
        if ln in mine and run and (seq[i - 1], ln) in pairs:
            run.append(ln)
            continue
        if len(run) >= CONTIGUOUS_RUN:
            real.update(run)
        run = [ln] if ln in mine else []
    if len(run) >= CONTIGUOUS_RUN:
        real.update(run)
    return len(real)


_RUN_STAMP = re.compile(r"(\d{8}T\d{6})")


def _gave_up(root: Path, run_id: str, path: str) -> bool:
    """True when `run_id`'s marker released `path` or the run is superseded; an unreadable marker is False."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release as hhr

    return not hhr.without_released_paths(root, [(path, run_id)]) or hhr.supersession_reason(root, run_id) is not None


def _recent(rdir) -> bool:
    """True while the peer run is younger than `LONE_LINE_PEER_AGE_S`, read from the UTC stamp its run id carries.
    trap: never the dir's mtime: a sweep or a cross-box import touches old record dirs (Mac c7b973's November peers)."""
    import calendar

    found = _RUN_STAMP.search(Path(str(rdir)).name)
    if found is None:
        return True
    try:
        born = calendar.timegm(time.strptime(found.group(1), "%Y%m%dT%H%M%S"))
    except ValueError:
        return True
    return time.time() - born < LONE_LINE_PEER_AGE_S


REPLAY_ROUND_CAP = 512


def _replay_explained(
    root: Path, run_id: str, path: str, head: bytes, wanted: set, sessions: frozenset, same: dict,
) -> set:
    """The stripped lines of `wanted` that a replay of the owner session's own journaled edits to `path` writes,
    starting from HEAD's text and from each whole-file write the session journaled: each `old` that occurs exactly
    once (or a `replace_all`) is applied until a round applies nothing. Example-Game-Repo 755d8c: one line built by three edits from three runs of one session, so no single
    entry's `new` held the line. Every text the replay passes through is derived from HEAD by that session's
    edits alone, so each of its lines is that session's work, a state equal to the tree included: the trap on a
    blob equal to the tree is about a recorded copy, which proves no authorship; a replay from HEAD does."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not sessions or not wanted:
        return set()
    dirs = {m: record_dir(root, m) for m in _lineage_ids(root, run_id)} | dict(same)
    for name, rdir in _recent_dirs(root, run_id, SAME_SESSION_SCAN_CAP):
        if name not in dirs and sessions & _owner_sessions(rdir):
            dirs[name] = rdir
    key = journal.norm_path(path)
    edits: list = []
    bases = [head.decode("utf-8", errors="replace").replace("\r\n", "\n")]
    seen: set = set()
    for rdir in dirs.values():
        for e in _journal(rdir).get(key, []):
            sig = (e.get("old"), e.get("new"), bool(e.get("replace_all")))
            if sig in seen:
                continue
            seen.add(sig)
            if e.get("old"):
                edits.append(e)
            elif e.get("kind") == "write":
                bases.append(str(e.get("new") or "").replace("\r\n", "\n"))
    found: set = set()
    for base in bases:
        found |= _replay_from(base, edits, wanted)
        if wanted <= found:
            break
    return found & wanted


def _replay_from(text: str, edits: list, wanted: set) -> set:
    """Every stripped line of every state a greedy unique-match replay of `edits` passes through from `text`."""
    pending = list(edits)
    found: set = set()
    for _ in range(REPLAY_ROUND_CAP):
        applied = False
        for entry in list(pending):
            old, new = entry["old"].replace("\r\n", "\n"), str(entry.get("new") or "").replace("\r\n", "\n")
            hits = text.count(old)
            if hits == 1 or (hits and entry.get("replace_all")):
                text = text.replace(old, new)
                pending.remove(entry)
                applied = True
                found.update(ln.strip() for ln in _key(text.encode("utf-8")))
                if wanted <= found:
                    return found
        if not applied:
            break
    return found


def _departed(root: Path, rdir: Path) -> bool:
    """True when the run behind `rdir` is halted, records at least one owner session, and every owner session reads
    not live. A liveness read that raises counts as live."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
    from coordinator_core.session import liveness

    if _json_doc(Path(rdir) / "halted.json").get("status") != STATUS_HALTED:
        return False
    owners = _owner_sessions(rdir)
    if not owners:
        return False
    for sid in sorted(owners):
        try:
            live, _basis = liveness.session_live_with_basis(sid, cwd=str(root))
        except Exception:  # noqa: BLE001 -- an unreadable owner is a live one
            return False
        if live:
            return False
    return True


def _run_lines(root: Path, common: Path, name: str, rdir: Path, path: str, tree_lines: list) -> set:
    """The stripped lines run `name` recorded (kept, printed or logged blobs) or journaled (new text) for `path`;
    a blob or journal text equal to the tree is a copy of it and proves no authorship."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, run_write_prints

    shas = set(_recorded(rdir, path)) | {
        e["sha"] for e in run_write_prints.print_log(root, name) if e["path"] == run_write_prints._norm(path) and not e["dropped"]
    }
    found: set = set()
    for sha in shas:
        lines = _stripped(root, common, path, sha)
        if lines is not None and lines != tree_lines:
            found.update(lines)
    for entry in _journal(rdir).get(journal.norm_path(path), []):
        lines = [ln.strip() for ln in _key(str(entry.get("new") or "").encode("utf-8"))]
        if lines != tree_lines:
            found.update(lines)
    return found


def _departed_evidence(
    root: Path, common: Path, path: str, tree_lines: list, wanted: set, peer_dirs: dict, skip: set,
) -> tuple:
    """`({run: lines of wanted it recorded}, blocked)` over the peers outside `skip`: `found` holds only runs that are
    `_departed`; `blocked` is True when any other peer recorded one of `wanted`."""
    found: dict = {}
    blocked = False
    for name, rdir in sorted(peer_dirs.items()):
        if name in skip:
            continue
        lines = _run_lines(root, common, name, rdir, path, tree_lines) & wanted
        if not lines:
            continue
        if _departed(root, rdir):
            found[name] = lines
        else:
            blocked = True
    return found, blocked


def _ranges(numbers: list) -> str:
    """`"3-5,9"` for ascending 1-based line numbers."""
    spans: list = []
    for n in numbers:
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return ",".join(_lines(a, b, False) for a, b in spans)


def _inherited_split(
    root: Path, common: Path, path: str, head: bytes, tree: bytes, pre_sha: str, drop: set, found: dict,
) -> Optional[dict]:
    """`{"bytes", "excluded"}` where `bytes` is `tree` with each pre-stage span (HEAD against the pre-stage blob
    `pre_sha`) that holds a line of `drop` put back to HEAD's text, or None when that cannot be proved: an unreadable
    blob, either diff too coarse to split, a span the run's own edits since the stage touch or adjoin, or nothing to
    revert. `excluded` names each run in `found` for the lines it recorded (`inherited`) and the rest as `pre_stage`."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, run_hunk_claims as rhc

    obj = read_object(common, pre_sha)
    pre = kept_work.checkin_form(root, path, obj[1]) if obj is not None and obj[0] == "blob" else None
    if pre is None:
        return None
    head_keys, pre_keys, tree_keys = _key(head), _key(pre), _key(tree)
    stage_ops, stage_coarse = rhc.anchored_opcodes(head_keys, pre_keys, line_budget=rhc.MAX_DIFFLIB_LINES)
    since_ops, since_coarse = rhc.anchored_opcodes(pre_keys, tree_keys, line_budget=rhc.MAX_DIFFLIB_LINES)
    if stage_coarse or since_coarse:
        return None
    reverts = [
        (j1, j2, i1, i2) for tag, i1, i2, j1, j2 in stage_ops
        if tag != "equal" and any(k.strip() in drop for k in pre_keys[j1:j2])
    ]
    unchanged = [(n, op) for n, op in enumerate(since_ops) if op[0] == "equal"]
    placed: dict = {}
    for a, b, h1, h2 in reverts:
        home = next(
            (n for n, (_t, i1, i2, _j1, _j2) in unchanged if (i1 < a < i2 if a == b else i1 <= a and b <= i2)), None
        )
        if home is None:
            return None
        placed.setdefault(home, []).append((a, b, h1, h2))
    h_lines, t_lines = head.splitlines(True), tree.splitlines(True)
    out: list = []
    gone: list = []
    for n, (tag, i1, i2, j1, j2) in enumerate(since_ops):
        if tag != "equal":
            out += t_lines[j1:j2]
            continue
        pos = i1
        for a, b, h1, h2 in sorted(placed.get(n, [])):
            out += t_lines[j1 + pos - i1:j1 + a - i1] + h_lines[h1:h2]
            gone += range(j1 + a - i1, j1 + b - i1)
            pos = b
        out += t_lines[j1 + pos - i1:j2]
    if not reverts:
        return None
    excluded: list = []
    for name, lines in sorted(found.items()):
        numbers = [j + 1 for j in gone if tree_keys[j].strip() in lines]
        if numbers:
            excluded.append({"lines": _ranges(numbers), "owner": name, "inherited": True})
    named = set().union(*found.values())
    rest = [j + 1 for j in gone if tree_keys[j].strip() not in named]
    if rest:
        excluded.append({"lines": _ranges(rest), "owner": "pre-stage", "pre_stage": True})
    if not any(e.get("inherited") for e in excluded):
        excluded.append({"lines": "all", "owner": ",".join(sorted(found)), "inherited": True})
    return {"bytes": b"".join(out), "excluded": excluded}


def _whole_file_own(
    root: Path, common: Path, run_id: str, path: str, head: bytes, tree: bytes, own_shas: set,
    peer_dirs: dict, parent_dir: Optional[Path], dropped: Optional[dict] = None,
) -> dict:
    """The answer for a tree that is exactly a blob the run recorded but whose changed spans are too coarse to
    split: the run's whole file when every line it adds over HEAD is the run's. Added lines are explained by an
    earlier blob the run's lineage recorded (never the tree itself) or by a blob of a run with the same owner
    session, and the pre-stage blob itself when such a run recorded or withheld exactly it. Refused otherwise: a pre-stage added line (`stage-dirt.json`) nobody recorded is someone's hand edit
    (`refused: pre-stage-dirt`, with `unexplained`; a baseline an earlier run of the chain wrote last is that run's
    work, so its own baseline is judged instead), and a peer of another owner session, live or not, whose
    recorded blob adds a line the tree also adds that nothing explains is named in `owner` with its count in
    `peers`. Pre-stage lines nothing else explains that a halted run of a departed session (`_departed`) recorded
    are inherited: `bytes` omits them, `excluded` names that run (`inherited`) and the unrecorded rest (`pre_stage`);
    a live, unreadable or non-halted peer recording one, or a split that cannot be proved, still refuses.
    Lines of any length count; only HEAD's lines and blank ones do not. A peer whose blob is the tree
    ties and is named `ambiguous`, except the ask this run superseded (`parent_dir`): its bytes are this run's. An unreadable peer blob refuses. Trap: a same-session blob equal to the tree
    explains nothing, it would explain every line."""
    from coordinator_core.ops.dispatch_emit import run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    head_lines = {ln.strip() for ln in _key(head)}
    tree_lines = [ln.strip() for ln in _key(tree)]
    added = lambda lines: {ln for ln in lines if ln and ln not in head_lines}  # noqa: E731
    tree_added = added(tree_lines)
    explained: set = set()
    for sha in own_shas:
        lines = _stripped(root, common, path, sha)
        if lines is not None and lines != tree_lines:
            explained.update(lines)
    from coordinator_core.ops.dispatch_emit import hand_edit_record, own_edit_journal

    for member in _lineage_ids(root, run_id):
        for sha in hand_edit_record.blobs(record_dir(root, member), path):
            lines = _stripped(root, common, path, sha)
            if lines is not None:
                explained.update(lines)
    for entry in _journal(record_dir(root, run_id)).get(own_edit_journal.norm_path(path), []):
        lines = [ln.strip() for ln in _key(str(entry.get("new") or "").encode("utf-8"))]
        if lines != tree_lines:
            explained.update(lines)
    mine = _owner_sessions(record_dir(root, run_id))
    for member in _lineage_ids(root, run_id):
        mine |= _owner_sessions(record_dir(root, member))
    same: dict = {}
    for name, rdir in sorted(peer_dirs.items()):
        if mine and mine & _owner_sessions(rdir):
            same[name] = rdir
            shas = set(_recorded(rdir, path)) | {e["sha"] for e in run_write_prints.print_log(root, name) if e["path"] == run_write_prints._norm(path) and not e["dropped"]}
            for sha in shas:
                lines = _stripped(root, common, path, sha)
                if lines is not None and lines != tree_lines:
                    explained.update(lines)
    pre_sha = None
    for member in sorted(_lineage_ids(root, run_id)):
        pre_sha = _pre_stage_sha(record_dir(root, member), path) or pre_sha
    earlier = [record_dir(root, m) for m in sorted(_lineage_ids(root, run_id) - {run_id}, reverse=True)]
    for rdir in [*earlier, *([parent_dir] if parent_dir is not None else [])]:
        if pre_sha and _record_parts(rdir, path)[1] == pre_sha:
            pre_sha = _pre_stage_sha(rdir, path)
    inherited: Optional[dict] = None
    if pre_sha:
        pre_lines = _stripped(root, common, path, pre_sha)
        if pre_lines is None:
            return {"refused": PRE_STAGE_DIRT, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": [], "unexplained": -1}
        unexplained = added(pre_lines) - explained
        if unexplained and pre_lines != tree_lines and _same_owner_recorded(root, run_id, path, pre_sha):
            explained.update(pre_lines)
            unexplained = set()
        if unexplained and pre_lines != tree_lines:
            unexplained -= _same_session_explained(
                root, common, run_id, path, tree_lines, unexplained,
                mine | _em_sessions(root, run_id), _lineage_ids(root, run_id) | set(same),
            )
        if unexplained and pre_lines != tree_lines:
            unexplained -= _replay_explained(
                root, run_id, path, head, unexplained, mine | _em_sessions(root, run_id), same,
            )
        if unexplained:
            found, blocked = _departed_evidence(
                root, common, path, tree_lines, unexplained, peer_dirs,
                set(same) | ({parent_dir.name} if parent_dir is not None else set()),
            )
            inherited = None if blocked or not found else _inherited_split(
                root, common, path, head, tree, pre_sha, unexplained, found
            )
            if inherited is None:
                refusal = {
                    "refused": PRE_STAGE_DIRT, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": [],
                    "unexplained": len(unexplained),
                }
                if found:
                    refusal["inherited"] = {name: len(lines) for name, lines in sorted(found.items())}
                return refusal
            explained.update(unexplained)
    differing: dict = {}
    tied: list = []
    candidates: list = []
    dead_lines: list = []
    for name, rdir in sorted(peer_dirs.items()):
        if name in same or (parent_dir is not None and name == parent_dir.name):
            if parent_dir is None or name != parent_dir.name:
                shas = _recorded(rdir, path)
                if shas and all(_stripped(root, common, path, sha) == tree_lines for sha in shas):
                    tied.append(name)
            continue
        shas = _recorded(rdir, path)
        if _holds_nothing(rdir):
            dead_lines += [lines for sha in sorted(shas) if (lines := _stripped(root, common, path, sha)) is not None]
            continue
        unreadable: list = []
        blobs: list = []
        for sha in sorted(shas):
            lines = _stripped(root, common, path, sha)
            if lines is None:
                unreadable.append(sha)
            else:
                blobs.append(lines)
        candidates.append((name, unreadable, blobs, rdir))
    holders: dict = {}
    for _name, _bad, blobs, _dir in candidates:
        for line in {ln for lines in blobs for ln in lines} & tree_added:
            holders[line] = holders.get(line, 0) + 1
    missing: dict = {}
    for name, unreadable, blobs, rdir in candidates:
        recent = _recent(rdir)
        # invariant: an unreadable blob is a claim only while its run is young and has not given `path` up; a
        # weeks-old record whose object is gone (gc'd, or recorded on another box) proves nothing about this tree
        # (Mac c7b973: 12 November peers). A released run's readable lines still count.
        if unreadable and (not recent or _gave_up(root, name, path)):
            unreadable = []
        if unreadable:
            missing[name] = [sha[:12] for sha in unreadable]
        shared = len(unreadable) + sum(
            _real_matches(tree_lines, tree_added - explained, lines, holders) for lines in blobs
        )
        if shared == 1 and not recent:
            continue
        if shared:
            differing[name] = shared
    if differing:
        return {
            "refused": COARSE, "lines": "all", "owner": ",".join(sorted(differing)), "foreign": [],
            "peers": differing, **({"missing": missing} if missing else {}),
        }
    # A line the run recorded as its own is in `explained`; what is left here only a dead run wrote.
    if dropped and tree_added - explained:
        for name, rdir in sorted(_landed_dirs(root, dropped).items()):
            if name not in same and (parent_dir is None or name != parent_dir.name):
                dead_lines += [
                    lines for sha in sorted(_recorded(rdir, path))
                    if (lines := _stripped(root, common, path, sha)) is not None
                ]
    unproven = sum(_real_matches(tree_lines, tree_added - explained, lines, holders) for lines in dead_lines)
    if unproven:
        return {
            "refused": NO_EVIDENCE, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": [], "unproven": unproven,
        }
    extra = {"ambiguous": [{"lines": "all", "owner": n} for n in tied]} if tied else {}
    return {**(inherited or {"bytes": tree, "excluded": []}), **extra}


def _joint_replay(root: Path, run_id: str, path: str, head: bytes, tree: bytes) -> Optional[dict]:
    """The run's own image of `path` when its journaled edits and those of recent peers, oldest run first, rebuild
    `tree` exactly from HEAD, the run's first or last alike; None otherwise. Byte equality is the proof that no
    unrecorded edit is in the tree. A peer edit that does not apply is left out: equality then fails if it matters."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_dir = record_dir(root, run_id)
    key = journal.norm_path(path)
    own = _journal(run_dir).get(key) or []
    alone = journal.replay(head, own, root=root, path=path) if own else None
    if alone is None:
        return None
    recent = _recent_dirs(root, run_id)
    skip = {d.name for d in journal._lineage_dirs(run_dir)} | set(_lineage_ids(root, run_id))
    needle = key.rsplit("/", 1)[-1].encode("utf-8")
    edit = lambda e: (e.get("kind"), e.get("old"), e.get("new"), bool(e.get("replace_all")))  # noqa: E731
    seen = {edit(e) for e in own}
    image = head
    peers: list = []
    owners: list = []
    for name, rdir in sorted(recent, key=lambda r: (journal._stamp(r[0]), r[0])):
        if name in skip:
            continue
        raw = call_io_scope.read_bytes(journal.journal_path(rdir))
        if not raw or needle not in raw:
            continue
        theirs = _journal(rdir).get(key) or []
        used = 0
        for entry in theirs:
            step = None if edit(entry) in seen else journal.replay(image, [entry], root=root, path=path)
            if step is None or step == image:
                continue
            image = step
            seen.add(edit(entry))
            peers.append(entry)
            used += 1
        if used:
            owners.append(name)
    if any(journal.replay(head, order, root=root, path=path) != tree for order in ([*own, *peers], [*peers, *own])):
        return None
    if not owners:
        return {"bytes": tree, "excluded": []}
    return {"bytes": alone, "excluded": [{"lines": "all", "owner": ",".join(owners)}]}


def _sibling_blob_split(
    root: Path, common: Path, run_id: str, path: str, head: bytes, tree: bytes, parent_dir: Optional[Path]
) -> Optional[dict]:
    """HEAD plus the run's own hunks via a named peer's recorded blob of `path`, else None. An unreadable
    blob is skipped; the chain parent's blobs are this run's, never a peer's."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, sibling_blob_split

    dirs = _peer_dirs(root, run_id, path)
    if parent_dir is not None:
        dirs.pop(parent_dir.name, None)
    peer_blobs: dict = {}
    for name, rdir in dirs.items():
        blobs = []
        for sha in sorted(_recorded(rdir, path)):
            obj = read_object(common, sha)
            if obj is not None and obj[0] == "blob":
                blobs.append(kept_work.checkin_form(root, path, obj[1]))
        if blobs:
            peer_blobs[name] = blobs
    return sibling_blob_split.split(head, tree, peer_blobs) if peer_blobs else None


UNSPLITTABLE = "unsplittable"


def is_catalog(path: str) -> bool:
    """True for a generated op catalog, which is attributed per op entry and never by line diff."""
    from coordinator_core.contract.landing_render import GENERATED

    return _norm(path) in GENERATED


def _catalog_candidate(root: Path, run_id: str, path: str, head: bytes, tree: bytes) -> dict:
    from coordinator_core.contract import catalog_entry_split as ces

    rel = _norm(path)
    try:
        return ces.own_image(root, run_id, rel, {rel: head}, {rel: tree})
    except ces.CatalogUnsplittable as exc:
        return {"refused": UNSPLITTABLE, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": [], "error": str(exc)}


def _candidate(root: Path, run_id: str, path: str, head: bytes, tree: bytes, declared: Optional[bool]) -> dict:
    if is_catalog(path):
        return _catalog_candidate(root, run_id, path, head, tree)
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    head_keys, tree_keys = _key(head), _key(tree)
    hunks = rhc.changed_opcodes(head_keys, tree_keys)
    if not hunks:
        return {"bytes": tree, "excluded": []}
    common = resolve_git_common_dir(root)
    parent_dir = _chain_ask(root, run_id)
    lineage: set = set()
    printed: set = set()
    members = set(_lineage_ids(root, run_id))
    for member in sorted(members):
        kept_shas, last_print = _record_parts(record_dir(root, member), path)
        lineage |= kept_shas
        if last_print:
            printed.add(last_print)
    if parent_dir is not None and parent_dir.name not in members:
        parent_lineage, parent_print = _record_parts(parent_dir, path)
        lineage |= parent_lineage
        if parent_print:
            printed.add(parent_print)
    recorded_only = False
    if rhc.exceeds_match_bound(head_keys, tree_keys):
        exact = any(
            (obj := read_object(common, sha)) is not None
            and obj[0] == "blob" and kept_work.checkin_form(root, path, obj[1]) == tree
            for sha in sorted(lineage | printed)
        )
        if not exact:
            replayed = _joint_replay(root, run_id, path, head, tree) or _sibling_blob_split(
                root, common, run_id, path, head, tree, parent_dir
            )
            if replayed is not None:
                return replayed
        ops, coarse = rhc.anchored_opcodes(head_keys, tree_keys, line_budget=rhc.MAX_DIFFLIB_LINES)
        if coarse and not exact:
            return {"refused": COARSE, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": []}
        recorded_only = not exact
        if coarse:
            dropped: dict = {}
            live = _peer_dirs(root, run_id, path, dropped)
            whole = _whole_file_own(root, common, run_id, path, head, tree, lineage | printed, live, parent_dir, dropped)
            return whole if "bytes" in whole else _joint_replay(root, run_id, path, head, tree) or whole
        hunks = [op for op in ops if op[0] != "equal"]
    lineage_blocks = _blocks(root, common, path, head_keys, sorted(lineage))
    own_blocks = lineage_blocks | _blocks(root, common, path, head_keys, sorted(printed))
    owns_path = declared if declared is not None else _declares(root, run_id, path)
    dropped = {}
    peer_dirs = _peer_dirs(root, run_id, path, dropped)
    if parent_dir is not None:
        peer_dirs.pop(parent_dir.name, None)
        dropped.pop(parent_dir.name, None)
    landed: Optional[dict] = None
    dead = {name: peer_dirs.pop(name) for name in [n for n, d in peer_dirs.items() if _holds_nothing(d)]}
    peers = _peer_owners(root, common, run_id, path, head_keys, peer_dirs)
    unproven = _peer_owners(root, common, run_id, path, head_keys, dead)
    own_logged = _logged(root, common, run_id, path, head_keys)
    if parent_dir is not None:
        own_logged += _logged(root, common, parent_dir.name, path, head_keys)
    own_first = _earliest(own_logged, run_id)
    own_spans = [span for _entry, spans in own_logged for span in spans]
    peer_first: dict = {}
    for name in sorted(peer_dirs):
        for block, held in _earliest(_logged(root, common, name, path, head_keys), name).items():
            if block not in peer_first or held["at"] < peer_first[block]["at"]:
                peer_first[block] = held

    h_lines, t_lines = head.splitlines(True), tree.splitlines(True)
    out: list = []
    excluded: list = []
    ambiguous: list = []
    pos = 0
    taken = 0
    for _tag, i1, i2, j1, j2 in hunks:
        block = (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2]))
        out += h_lines[pos:i1]
        lines = _lines(j1 + 1, j2, j2 == j1)
        verdict = _order(own_first.get(block), peer_first.get(block)) if block in peers else None
        if block in own_blocks:
            keep = block not in peers or block in lineage_blocks or verdict != "peer"
            if keep and block in peers and block not in lineage_blocks and verdict is None:
                ambiguous.append({"lines": lines, "owner": peers[block]})
        elif block in peers and block in own_first:
            keep = verdict == "own"
        elif block in unproven and block not in peers and block not in own_first:
            keep = False
        elif owns_path and block not in peers and block not in own_first and dropped and block in (
            landed := _peer_owners(root, common, run_id, path, head_keys, _landed_dirs(root, dropped))
            if landed is None else landed
        ):
            keep = False
        else:
            if recorded_only and block not in peers:
                return {"refused": COARSE, "lines": "all", "owner": UNKNOWN_OWNER, "foreign": []}
            keep = owns_path and block not in peers
        if keep:
            out += t_lines[j1:j2]
            taken += 1
        else:
            out += h_lines[i1:i2]
            owner = peer_first[block]["owner"] if verdict == "peer" else peers.get(block, UNKNOWN_OWNER)
            entry = {"lines": lines, "owner": owner}
            if any(span[2] != block and _touches((i1, i2, block), span) for span in own_spans):
                entry["mixed"] = True
            excluded.append(entry)
        pos = i2
    out += h_lines[pos:]
    extra = {"ambiguous": ambiguous} if ambiguous else {}
    if not excluded:
        return {"bytes": tree, "excluded": [], **extra}
    if not taken:
        first = excluded[0]
        return {"refused": NO_EVIDENCE, "lines": first["lines"], "owner": first["owner"], "foreign": excluded}
    return {"bytes": b"".join(out), "excluded": excluded, **extra}
