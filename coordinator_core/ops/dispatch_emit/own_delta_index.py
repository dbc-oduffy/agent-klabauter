"""Per-run own-delta index: the paths a run owns, written when the run writes them.

Stored as `own-delta-index.jsonl` beside the run's `manifest.json` (the record dir from
`ask_contract.record_dir`). One JSON line per fact: `{path, kind, blob, source, at}`. Append-only, one
`atomic_append.append_line` write per line; a reader never raises and treats a torn last line as absent.
No git spawn, no subprocess.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

INDEX_FILE = "own-delta-index.jsonl"
SEED_FILE = "own-delta-seed.json"
KINDS = ("declared", "written", "recorded", "adopted", "widened", "deleted", "snapshot")

#: `Index.state` values: no readable file, a readable file with no valid entry, a readable file with entries.
STATE_UNREAD = "unread"
STATE_EMPTY = "empty"
STATE_READ = "read"


@dataclass(frozen=True)
class Entry:
    """One own-delta fact. `blob` is the post-write blob sha, or None for a deleted or unhashed path;
    `source` names the writer that appended it; `at` is epoch seconds."""

    path: str
    kind: str
    blob: Optional[str] = None
    source: str = ""
    at: float = 0.0


@dataclass
class Index:
    """A run's index as read. `entries_by_path` lists each path's entries in append order (latest last);
    `unread` is True when the file is missing or unreadable, so an empty answer is never mistaken for a fast one."""

    entries_by_path: dict[str, list[Entry]] = field(default_factory=dict)
    state: str = STATE_UNREAD
    seed_sig: Optional[str] = None
    unread_sources: tuple = ()

    @property
    def unread(self) -> bool:
        return self.state == STATE_UNREAD

    def paths(self, *kinds: str) -> list[str]:
        """Paths with an entry of any of `kinds` (all kinds when none given), in first-seen order."""
        return [p for p, got in self.entries_by_path.items() if not kinds or any(e.kind in kinds for e in got)]


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def index_path(record_dir: Path) -> Path:
    """`own-delta-index.jsonl` inside `record_dir` (from `ask_contract.record_dir`)."""
    return Path(record_dir) / INDEX_FILE


def _line(entry: Entry) -> bytes:
    if entry.kind not in KINDS:
        raise ValueError(f"own-delta kind {entry.kind!r} is not one of {KINDS}")
    path = _norm(entry.path)
    if not path:
        raise ValueError("own-delta entry has no path")
    at = entry.at or time.time()
    record = {"path": path, "kind": entry.kind, "blob": entry.blob, "source": entry.source, "at": at}
    return (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def _needs_leading_newline(path: Path) -> bool:
    """True when the file ends mid-line (a torn tail), so the next append must not fuse onto it."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except OSError:
        return False


def append(record_dir: Path, entries: Iterable[Entry]) -> bool:
    """Append `entries` to the run's index, one O_APPEND write per line. Returns False when the write
    failed (advisory: the caller marks the index unread); raises ValueError only on a malformed entry,
    before any byte is written."""
    from coordinator_core.atomic_append import append_line

    lines = [_line(entry) for entry in entries]
    if not lines:
        return True
    path = index_path(record_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _needs_leading_newline(path):
            lines.insert(0, b"\n")
        for line in lines:
            # plain os.open(O_APPEND) loses concurrent writes on Windows; append_line is the one safe primitive.
            if append_line(path, line, wait_secs=None) is False:
                return False
    except OSError:
        return False
    return True


def _parse(raw: bytes) -> Optional[Entry]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    path, kind, blob = data.get("path"), data.get("kind"), data.get("blob")
    if not isinstance(path, str) or not path or kind not in KINDS:
        return None
    if blob is not None and not isinstance(blob, str):
        return None
    source, at = data.get("source"), data.get("at")
    return Entry(
        path=_norm(path),
        kind=kind,
        blob=blob,
        source=source if isinstance(source, str) else "",
        at=float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0,
    )


def seed_path(record_dir: Path) -> Path:
    """`own-delta-seed.json` inside `record_dir`: the run's static record-dir facts, replaced whole."""
    return Path(record_dir) / SEED_FILE


def write_seed(record_dir: Path, sig: str, entries: Iterable[Entry], unread_sources: Iterable[str] = ()) -> bool:
    """Replace the run's seed document with `entries` folded from its static record files, stamped with `sig`
    (the signature of those files) and the labels of the sources that could not be read. One atomic replace, so
    concurrent seeders leave one complete document; False when it could not be written (advisory)."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    now = time.time()
    rows = []
    for entry in entries:
        if entry.kind not in KINDS or not _norm(entry.path):
            continue
        rows.append({"path": _norm(entry.path), "kind": entry.kind, "blob": entry.blob, "source": entry.source, "at": entry.at or now})
    doc = {"sig": sig, "unread": sorted(set(unread_sources)), "entries": rows}
    try:
        Path(record_dir).mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(seed_path(record_dir), json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    except OSError:
        return False
    return True


def _read_seed(record_dir: Path) -> Optional[dict]:
    try:
        doc = json.loads(seed_path(record_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("entries"), list) else None


def read(record_dir: Path) -> Index:
    """The run's index: the seed document's entries, then the appended lines (latest last). Neither file readable
    is an empty index flagged unread; a line that does not parse (a torn tail included) is skipped. Never raises."""
    by_path: dict[str, list[Entry]] = {}
    seeded = _read_seed(record_dir)
    sig: Optional[str] = None
    unread_sources: tuple = ()
    if seeded is not None:
        sig = seeded.get("sig") if isinstance(seeded.get("sig"), str) else None
        unread_sources = tuple(x for x in (seeded.get("unread") or ()) if isinstance(x, str))
        for row in seeded["entries"]:
            entry = _parse(json.dumps(row).encode("utf-8")) if isinstance(row, dict) else None
            if entry is not None:
                by_path.setdefault(entry.path, []).append(entry)
    try:
        blob = index_path(record_dir).read_bytes()
    except OSError:
        blob = None
    if blob is None and seeded is None:
        return Index()
    for raw in (blob or b"").split(b"\n"):
        if not raw.strip():
            continue
        entry = _parse(raw)
        if entry is not None:
            by_path.setdefault(entry.path, []).append(entry)
    return Index(
        entries_by_path=by_path, state=STATE_READ if by_path else STATE_EMPTY, seed_sig=sig, unread_sources=unread_sources,
    )


#: The kinds a run's `touched.json` names; `snapshot` entries are what the worktree held, never what the run touched.
TOUCHED_KINDS = ("declared", "written", "adopted", "recorded")


def touched_paths(index: Index) -> list[str]:
    """Sorted paths of `index` with a declared, written, adopted or recorded entry; scratch paths drop."""
    return sorted(p for p in index.paths(*TOUCHED_KINDS) if not p.startswith("scratch/"))


def _json_lines(path: Path) -> tuple[list[dict], bool]:
    """`(objects, ok)` for a JSON-lines file: `ok` is False when it is missing, unreadable, or carries a line that
    does not parse to an object (a torn tail included). Parsed lines are kept either way. Never raises."""
    try:
        raw = path.read_bytes()
    except OSError:
        return [], False
    out: list[dict] = []
    ok = True
    for line in raw.decode("utf-8", errors="replace").split("\n"):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            ok = False
            continue
        if isinstance(item, dict):
            out.append(item)
        else:
            ok = False
    return out, ok


def _chain_run_ids(root: Path, run_id: str) -> list[str]:
    """`run_id` and its `resumed_from` ancestors, oldest first. run.json reads only; stops at a loop or the hop cap."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    chain = [run_id]
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        try:
            prev = (rl.read_run(record_dir(root, cur)) or {}).get(rl.RESUMED_FROM_FIELD)
        except ValueError:
            break
        if not (isinstance(prev, str) and prev and prev not in chain):
            break
        chain.append(prev)
        cur = prev
    return chain[::-1]


def _run_entries(root: Path, rid: str, unread: list[str]) -> list[Entry]:
    from coordinator_core.ops.dispatch_emit import in_run_widen, kept_work, own_edit_journal, requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.adopted_draft import ADOPTED_DRAFT_FIELD, _clean
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.run_write_prints import PRINTS_FILE

    home = record_dir(root, rid)
    out: list[Entry] = []

    try:
        prints = json.loads((home / PRINTS_FILE).read_text(encoding="utf-8"))
        if not isinstance(prints, dict):
            raise ValueError("write prints are not an object")
    except (OSError, ValueError):
        unread.append(f"{rid}:{PRINTS_FILE}")
        prints = {}
    for path, sha in prints.items():
        if not isinstance(path, str) or not _norm(path) or not (sha is None or isinstance(sha, str)):
            continue
        # a None print is a path absent when printed
        out.append(Entry(_norm(path), "written" if sha else "deleted", sha or None, PRINTS_FILE))

    rows, ok = _json_lines(own_edit_journal.journal_path(home))
    if not ok:
        unread.append(f"{rid}:{own_edit_journal.JOURNAL_FILE}")
    for row in rows:
        if not own_edit_journal._valid(row):
            continue
        blob = kept_work.blob_sha(row["new"].encode("utf-8")) if row["kind"] == own_edit_journal.KIND_WRITE else None
        out.append(Entry(_norm(row["path"]), "written", blob, own_edit_journal.JOURNAL_FILE))

    recs, ok = _json_lines(home / in_run_widen.WIDEN_RECORD_NAME)
    if not ok:
        unread.append(f"{rid}:{in_run_widen.WIDEN_RECORD_NAME}")
    live: list[dict] = []
    dead: set[str] = set()
    for rec in recs:
        if isinstance(rec.get("path"), str) and not _norm(rec["path"]):
            continue
        folded = dict(rec)
        for key in ("path", "move"):
            if isinstance(folded.get(key), str):
                folded[key] = _norm(folded[key])
        in_run_widen.fold_record(live, dead, folded)
    out.extend(Entry(_norm(r["path"]), "widened", None, in_run_widen.WIDEN_RECORD_NAME) for r in live)

    run = rl.read_run(home)
    if run is None:
        unread.append(f"{rid}:{rl.RUN_FILE}")
    else:
        for path, sha in _clean(run.get(ADOPTED_DRAFT_FIELD)).items():
            out.append(Entry(path, "adopted", sha, f"{rl.RUN_FILE}:{ADOPTED_DRAFT_FIELD}"))
    return out


def write_time_entries(root: Path, run_id: str) -> tuple[list[Entry], list[str]]:
    """`(entries, unread)`: every fact the run recorded when it wrote, across its `resumed_from` chain (oldest run
    first, so the latest entry of a path is last): `written` from `write_prints.json` and `own-edits.jsonl` (a blob
    only for a whole-file journal `write`), `deleted` for a print of an absent file, `widened` from
    `widened-paths.jsonl` (a tombstoned row's paths dropped), `adopted` from run.json `adopted_draft`. Reads those
    files and run.json only: no blob open, no git spawn. `unread` labels (`<run>:<file>`) name each source that was
    missing, unreadable or torn; what could be read is still returned. A run with no widen log or no adopted draft
    names that file unread, so a reader never takes an absent record for a complete one. Never raises."""
    entries: list[Entry] = []
    unread: list[str] = []
    try:
        for rid in _chain_run_ids(Path(root), run_id):
            try:
                entries.extend(_run_entries(Path(root), rid, unread))
            except ValueError:
                unread.append(f"{rid}:record dir")
    except Exception as exc:  # noqa: BLE001 -- never raises; the reader treats the run as unread
        unread.append(f"write-time entries: {type(exc).__name__}")
    return entries, unread


def _live_peer_ids(root: Path, run_id: str) -> list[str]:
    """Runs other than `run_id` holding a fresh run token: the token listing carries halt and close, so no
    liveness probe is made."""
    from coordinator_core.ops.dispatch_emit import run_token

    out: dict[str, None] = {}
    for record in run_token.held_records(root):
        rid = record.get("run_id")
        if isinstance(rid, str) and rid and rid != run_id and (record.get("claimed") or run_token.is_live(root, rid)):
            out[rid] = None
    return list(out)


def _peer_declared(root: Path, rid: str) -> frozenset:
    """The paths peer `rid`'s own records name: its index and seed, plus its manifest's `review_declared_paths`
    (a peer that was never read has no index yet). One small read per file; nothing else."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        home = record_dir(root, rid)
    except ValueError:
        return frozenset()
    names = set(read(home).paths())
    try:
        data = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    declared = data.get("review_declared_paths") if isinstance(data, dict) else None
    if isinstance(declared, list):
        names.update(_norm(p) for p in declared if isinstance(p, str) and p)
    return frozenset(names)


class PeerView:
    """One call's answer to "which other runs hold or withhold a path": live peers from the run-token listing and
    each one's own records, halted peers from `halted_withheld_index` (declared, and withheld or kept). Chain kin
    are dropped. No `fire_live` probe and no per-holder liveness read."""

    def __init__(self, root: Path, run_id: str) -> None:
        from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_withheld_index

        self.root, self.run_id = Path(root), run_id
        self._set = co_tenant_owner._PathSet
        self.live = {rid: self._set(_peer_declared(self.root, rid)) for rid in _live_peer_ids(self.root, run_id)}
        self.halted = [
            (rid, self._set(entry.paths), self._set((*entry.paths, *entry.declared)))
            for rid, entry in halted_withheld_index.entries(self.root).items()
            if rid != run_id and rid not in self.live
        ]
        self._kept: dict = {}
        self._kin: dict = {}

    def _kept_of(self, rid: str) -> Any:
        from coordinator_core.ops.dispatch_emit import co_tenant_kept

        if rid not in self._kept:
            self._kept[rid] = self._set(co_tenant_kept.kept_paths(self.root, rid))
        return self._kept[rid]

    def _drop_kin(self, named: set) -> set:
        from coordinator_core.ops.dispatch_emit import run_lineage

        fresh = sorted(rid for rid in named if rid not in self._kin)
        if fresh:
            kin = run_lineage.chain_kin(self.root, self.run_id, fresh)
            self._kin.update({rid: rid in kin for rid in fresh})
        return {rid for rid in named if not self._kin[rid]}

    def named(self, path: str) -> tuple:
        """Sorted ids of the other runs naming `path` (live footprint, or halted withheld/kept), kin dropped."""
        from coordinator_core.ops.dispatch_emit import live_run_writes

        path = _norm(path)
        up = tuple(live_run_writes._ancestors_s(path))
        named = {rid for rid, held in self.live.items() if held.names(path, up)}
        for rid, withheld, declared in self.halted:
            if declared.names(path, up) and (withheld.names(path, up) or self._kept_of(rid).names(path, up)):
                named.add(rid)
        return tuple(sorted(self._drop_kin(named)))

    def live_named(self, path: str) -> tuple:
        """Sorted ids of the token-live peers whose records declare `path` (kin included, withholds ignored)."""
        from coordinator_core.ops.dispatch_emit import live_run_writes

        path = _norm(path)
        up = tuple(live_run_writes._ancestors_s(path))
        return tuple(sorted(rid for rid, held in self.live.items() if held.names(path, up)))

    def live_holder(self, path: str) -> Optional[str]:
        """The live peer (token-fresh, naming `path`, not withholding it) that holds `path` uncommitted, else None."""
        from coordinator_core.ops.dispatch_emit import live_run_writes, run_withhold
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        path = _norm(path)
        up = tuple(live_run_writes._ancestors_s(path))
        for rid in self._drop_kin({r for r, held in self.live.items() if held.names(path, up)}):
            try:
                withheld = run_withhold.read([record_dir(self.root, rid)])
            except Exception:  # noqa: BLE001 -- an unreadable withhold list keeps the hold
                withheld = ()
            if live_run_writes.without_withheld([path], withheld):
                return rid
        return None


def peer_view(root: Path, run_id: str) -> PeerView:
    """The `PeerView` of `run_id`'s peers, built once per open `call_io_scope`."""
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo("own-delta-peer-view", f"{root}\0{run_id}", lambda: PeerView(Path(root), run_id))


def peers(root: Path, run_id: str, paths: Iterable[str]) -> Mapping[str, list[str]]:
    """`{path: [other run ids whose records name it]}` for each of `paths` some peer names; chain kin are dropped
    and no liveness is probed. Never raises: peers unknown name nothing."""
    try:
        view = peer_view(root, run_id)
        found = {_norm(p): list(view.named(p)) for p in paths}
    except Exception:  # noqa: BLE001 -- peers unknown: the path names none
        return {}
    return {p: rids for p, rids in found.items() if rids}


def live_named(root: Path, run_id: str, paths: Iterable[str]) -> Mapping[str, list[str]]:
    """`{path: [token-live peer run ids declaring it]}`: the live siblings' declarations. Never raises."""
    try:
        view = peer_view(root, run_id)
        found = {_norm(p): list(view.live_named(p)) for p in paths}
    except Exception:  # noqa: BLE001 -- peers unknown: no path is declared
        return {}
    return {p: rids for p, rids in found.items() if rids}


def live_holders(root: Path, run_id: str, paths: Iterable[str]) -> Mapping[str, str]:
    """`{path: live peer run id}` for each of `paths` a token-live peer holds uncommitted. Never raises."""
    try:
        view = peer_view(root, run_id)
        found = {_norm(p): view.live_holder(p) for p in paths}
    except Exception:  # noqa: BLE001 -- peers unknown: no path is held
        return {}
    return {p: rid for p, rid in found.items() if rid}
