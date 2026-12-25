"""Machine-local lookup from a path to the halted or resumed runs that MAY hold it. A superset that stores no
verdict: the per-run hold and release rules still decide.

One file, `<repo>/.coordinator-local/halt-withheld/by-path-any/state.json`, always replaced whole:
`{"complete": bool, "runs": {run id: entry}}`. An entry is the stamp of the run's `halted.json` or, for a run some caller
can still count as a holder (halted inside the token TTL, resumed, or unreadable), that stamp with the paths its records
claim and the stamps of those records. Every answer compares the stamps with the disk first, so a lost update, a killed
write, an older engine or a hand edit costs one more read, never a missed holder.

`candidates` answers None (the caller then scans every run, as without a lookup) while the file is absent, unreadable or
behind by more than one pass. Passes of about `PASS_CPU_SECONDS` build it beside the callers; the file is the progress.
Build it in one go: `python -m coordinator_core.ops.dispatch_emit.halted_holder_lookup --rebuild <repo>`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import call_io_scope
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_withheld_index, landing_halted_view
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_OUTCOME_FILE, record_dir

LOOKUP_DIR = halted_withheld_index.INDEX_DIR + "/by-path-any"
STATE_FILE = "state.json"
MARKER = "halted.json"
OLD_RUN_FILES = ("manifest.json", "kept.json")  # what a resumed run past the token TTL can still hold through
PASS_CPU_SECONDS = 0.25  # thread CPU of the stats and reads of one pass; loading and storing the state come on top
MIN_READ_SECONDS = 0.05  # reading time a pass keeps when the stats used up the rest
CHECK_CPU_SECONDS = 1.0  # most thread CPU a caller spends comparing stamps; past it the full scan answers
BACKLOG = 50  # more unseen runs than this are read without checking the known ones in the same pass
PASS_GAP_SECONDS = 10.0  # least time between two background passes of one process
SETTLE_NS = 2_000_000_000  # a time younger than this can be shared by a later write, so it is not stored
TICK_NS = 50_000_000  # the same doubt inside one release scope: such a run is read again on the next question

_REBUILDS: dict = {}  # repo root -> the background pass this process runs now
_PAUSED: dict = {}  # repo root -> monotonic time before which this process starts no further pass
_REBUILD_LOCK = threading.Lock()


def _state_file(root: Path) -> Path:
    return Path(root) / LOOKUP_DIR / STATE_FILE


def _json_object(file: Path) -> dict:
    """`file`'s JSON object, {} when absent; OSError or ValueError when it exists and is not one."""
    try:
        raw = call_io_scope.record_text(file)
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{file} is not an object")
    return data


def _declares_no_writes(root: Path, run_id: str) -> bool:
    """True when neither a manifest nor the commit request of `run_id` declares a write, so callers ask its plan
    spine. OSError or ValueError when one of them cannot be read."""
    from coordinator_core.ops import warp_run_deliverable

    for each in dict.fromkeys((record_dir(root, run_id), Path(root) / RUN_DIR_ROOT / run_id)):
        manifest = _json_object(each / "manifest.json")
        if manifest.get("doc_writes") or any(
            isinstance(row, dict) and row.get("writes") for row in manifest.get("rows") or ()
        ):
            return False
    try:
        paths, prefixes, _broken = warp_run_deliverable._parse_request_file(
            Path(root) / RUN_DIR_ROOT / run_id / warp_run_deliverable.COMMIT_REQUEST_FILE
        )
    except FileNotFoundError:
        return True
    return not (paths or prefixes)


def _spine_sources(root: Path, run_id: str) -> list:
    """Root-relative sizing and plan files the spine of `run_id` is read from. An unreadable one ends the list:
    `_held_paths` then marks the run unreadable."""
    import yaml

    from coordinator_core.frontmatter.yaml_load import SAFE_LOADER
    from coordinator_core.ops import warp_run_deliverable

    found: list = []
    try:
        if not _declares_no_writes(root, run_id):
            return found
        sizing_rel = warp_run_deliverable.record_sizing_rel(root, run_id)
        if not sizing_rel:
            return found
        found.append(sizing_rel)
        sizing = yaml.load((Path(root) / sizing_rel).read_text(encoding="utf-8"), Loader=SAFE_LOADER)
        plan = sizing.get("plan") if isinstance(sizing, dict) else None
        if isinstance(plan, str) and plan:
            found.append(warp_run_deliverable._norm(plan))
    except Exception:  # noqa: BLE001 -- absent or unreadable: what was named so far is still stamped
        pass
    return found


def _held_paths(root: Path, run_id: str, marker: dict) -> tuple:
    """`(paths, unreadable)`: every path any record of a halted or resumed run claims. `unreadable` is True when a
    source exists and cannot be read; the other sources still contribute."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import (
        halted_hold_release, halted_run, kept_work, live_run_writes, own_edit_journal, peer_hunk_gate, run_write_prints,
        sibling_claims,
    )

    home = record_dir(root, run_id)
    homes = dict.fromkeys((home, Path(root) / RUN_DIR_ROOT / run_id))
    found: set = set()
    unreadable = False

    def withheld() -> None:
        found.update(halted_run._withheld_of(marker))
        file = Path(root) / halted_withheld_index.INDEX_DIR / f"{run_id}.json"
        if file.is_file():
            entry = halted_withheld_index._parse_file(file)
            if entry is None:
                raise ValueError(f"unreadable index entry {file}")
            found.update(entry.paths)
            found.update(entry.declared)

    def declared() -> None:
        for each in homes:
            found.update(live_run_writes.manifest_footprint(_json_object(each / "manifest.json")))
        request = Path(root) / RUN_DIR_ROOT / run_id / warp_run_deliverable.COMMIT_REQUEST_FILE
        try:
            paths, prefixes, broken = warp_run_deliverable._parse_request_file(request)
        except FileNotFoundError:
            paths, prefixes, broken = (), (), False
        found.update(paths)
        found.update(prefixes)
        if broken:
            raise ValueError(f"unreadable {request.name}")
        if _declares_no_writes(root, run_id):
            # The whole spine: a caller's bound wanted set or release scope would cut or age the answer.
            wanted = peer_hunk_gate._WANTED.set(None)
            scope = halted_hold_release._SCOPE.set(None)
            try:
                found.update(peer_hunk_gate._spine_writes(Path(root), run_id))
            finally:
                halted_hold_release._SCOPE.reset(scope)
                peer_hunk_gate._WANTED.reset(wanted)

    def kept() -> None:
        _json_object(home / kept_work.KEPT_FILE)
        record = kept_work.read(home)
        for chunk in record["chunks"].values():
            found.update((chunk.get("paths") if isinstance(chunk, dict) else None) or ())
        found.update(kept_work.fingerprints_of(record))

    def printed() -> None:
        _json_object(run_write_prints._prints_path(Path(root), run_id))
        found.update(run_write_prints.read(Path(root), run_id) or ())
        found.update(e["path"] for e in run_write_prints.print_log(Path(root), run_id))

    def journaled() -> None:
        try:
            raw = call_io_scope.record_text(own_edit_journal.journal_path(home), errors="replace")
        except FileNotFoundError:
            raw = ""
        entries = own_edit_journal.entries(home)
        if raw and not entries:
            raise ValueError("journal has bytes and no readable entry")
        found.update(entries)

    def extra() -> None:
        _json_object(home / "run.json")
        _json_object(home / RUN_OUTCOME_FILE)
        found.update(sibling_claims._extra_declared_read(Path(root), run_id))

    for source in (withheld, declared, kept, printed, journaled, extra):
        try:
            source()
        except Exception as exc:  # noqa: BLE001 -- an unread source keeps the run in every answer
            unreadable = True
            print(f"halted_holder_lookup: {run_id} {source.__name__} not read: {type(exc).__name__}: {exc}", file=sys.stderr)
    normed = {halted_withheld_index._norm(p) for p in found if isinstance(p, str) and p}
    normed.difference_update(("", "."))
    return normed, unreadable


def _stamp(file) -> Optional[list]:
    """`[size, mtime_ns, file id]`, None only when `file` is absent; any other failure raises OSError.
    invariant: from `os.stat`, never a directory listing, whose times lag on NTFS."""
    try:
        found = os.stat(file)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [found.st_size, found.st_mtime_ns, found.st_ino]


def _in_ttl(run_id: str, now: float) -> bool:
    from coordinator_core.ops.dispatch_emit import run_token

    stamp = landing_halted_view.stamp(run_id)
    return stamp is None or now - stamp <= run_token.TTL_SECONDS


def _marker_stamps(root: str, run_id: str, fresh: bool) -> list:
    """The stamps of the run's marker in the record home and, inside the TTL, in the run home."""
    return [
        _stamp(f"{root}/{RECORD_DIR_ROOT}/{run_id}/{MARKER}"),
        _stamp(f"{root}/{RUN_DIR_ROOT}/{run_id}/{MARKER}") if fresh else None,
    ]


def _record_stamps(root: Path, run_id: str) -> dict:
    """`{path: stamp}` of every file `_held_paths` reads for `run_id`."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

    home = record_dir(root, run_id)
    homes = dict.fromkeys((home, Path(root) / RUN_DIR_ROOT / run_id))
    names = ("manifest.json", "kept.json", "run.json", RUN_OUTCOME_FILE, run_write_prints.PRINT_LOG_FILE)
    files = [each / name for each in homes for name in names]
    files.append(run_write_prints._prints_path(Path(root), run_id))
    files.append(Path(root) / RUN_DIR_ROOT / run_id / "commit-request.txt")
    files.append(Path(root) / halted_withheld_index.INDEX_DIR / f"{run_id}.json")
    files += [own_edit_journal.journal_path(d) for d in own_edit_journal._lineage_dirs(home)]
    files += [Path(root) / rel for rel in _spine_sources(root, run_id)]
    return {file.as_posix(): _stamp(file) for file in files}


def _read_run(root: Path, run_id: str, marks: list, fresh: bool) -> object:
    """The entry of one run, its stamps taken before its records are read."""
    from coordinator_core.ops.dispatch_emit import halted_run

    marker, unreadable = None, False
    for base, mark in zip((RECORD_DIR_ROOT, RUN_DIR_ROOT), marks):
        if mark is None:
            continue
        try:
            found = _json_object(Path(root) / base / run_id / MARKER)
        except (OSError, ValueError):
            unreadable = True
            continue
        status = found.get("status")
        if marker is None and (status == halted_run.STATUS_RESUMED or fresh and status == halted_run.STATUS_HALTED):
            marker = found
    if marker is None and not unreadable:
        return marks
    # A scope of its own: the caller's memoised records can be older than the stamps taken here.
    with call_io_scope.call_io_scope(records=True):
        files = _record_stamps(root, run_id)
        paths, broken = _held_paths(root, run_id, marker or {})
    return {"m": marks, "f": files, "p": sorted(paths), "u": unreadable or broken}


def _current(entry: object, marks: list, fresh: bool) -> bool:
    if not isinstance(entry, dict):
        return entry == marks
    files = entry["f"].items()
    if not fresh:
        files = [(file, stamp) for file, stamp in files if file.endswith(OLD_RUN_FILES)]
    return entry["m"] == marks and all(_stamp(file) == stamp for file, stamp in files)


def _settled(entry: object, taken: int, age: int = SETTLE_NS) -> bool:
    stamps = [*entry["m"], *entry["f"].values()] if isinstance(entry, dict) else entry
    return all(stamp is None or taken - stamp[1] >= age for stamp in stamps)


def _run_ids(root: Path) -> set:
    """Every run directory of the record root, and the runs only the withheld index names."""
    found: set = set()
    for folder, suffix in ((Path(root) / RECORD_DIR_ROOT, ""), (halted_withheld_index._dir(root), ".json")):
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            continue
        found.update(n[: len(n) - len(suffix)] for n in names if n.endswith(suffix))
    return {run_id for run_id in found if safe_id(run_id)}


def _is_stamp(value: object) -> bool:
    return value is None or isinstance(value, list) and len(value) == 3 and all(type(n) is int for n in value)


def _is_entry(entry: object) -> bool:
    if isinstance(entry, dict):
        files, paths = entry.get("f"), entry.get("p")
        return (
            entry.keys() == {"m", "f", "p", "u"} and type(entry["u"]) is bool and isinstance(entry["m"], list) and _is_entry(entry["m"])
            and isinstance(files, dict) and all(map(_is_stamp, files.values()))
            and isinstance(paths, list) and all(isinstance(p, str) for p in paths)
        )
    return isinstance(entry, list) and len(entry) == 2 and all(map(_is_stamp, entry))


def _load(root: Path) -> tuple:
    """`(complete, runs)` of the state file; `(False, {})` when it is absent, unreadable or of another shape."""
    try:
        data = json.loads(_state_file(root).read_bytes())
        runs = data["runs"]
        if not all(map(_is_entry, runs.values())):
            return False, {}
        return data["complete"] is True, runs
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False, {}


def _store(root: Path, complete: bool, runs: dict) -> None:
    body = json.dumps({"complete": complete, "runs": runs}, separators=(",", ":"))
    atomic_write_bytes(_state_file(root), body.encode("utf-8"))


def _advance(
    root: Path, complete: bool, runs: dict, budget: Optional[float], only_fresh: bool = False, again: Optional[set] = None,
    check_limit: Optional[float] = None,
) -> bool:
    """Bring `runs` up to date with the disk and store it when it changed. False when `budget` seconds of thread CPU
    ran out first. A bounded pass of an unfinished build reads only unseen runs while more than `BACKLOG` are left; the
    passes after that check every run, and one of them completes it. `only_fresh` looks at new runs and those inside
    the token TTL alone; the runs in `again` are read whatever their stamps say, and it leaves with those to read next
    time. False, with nothing stored, when comparing stamps takes over `check_limit` seconds of thread CPU. OSError when
    a stat fails."""
    now, taken, base, started = time.time(), time.time_ns(), str(root), time.thread_time()
    ids = _run_ids(root)
    changed = bool(gone := runs.keys() - ids)
    for run_id in gone:
        del runs[run_id]
    behind, again = [], set() if again is None else again
    # A just written run stays unseen, so a small rest never keeps a busy repository from the checking pass.
    unseen = not complete and budget is not None and len(ids - runs.keys()) > BACKLOG
    for run_id in ids:
        fresh = _in_ttl(run_id, now)
        if unseen:
            if run_id not in runs:
                behind.append((landing_halted_view.stamp(run_id) or 0, run_id, None, fresh))
            continue
        if only_fresh and not fresh and run_id in runs:
            continue  # trap: an old run resumed with no new token inside this scope is seen by the next one; finding it costs a stat per run
        if check_limit is not None and time.thread_time() - started > check_limit:
            return False
        marks = _marker_stamps(base, run_id, fresh)
        if run_id not in runs or run_id in again or not _current(runs[run_id], marks, fresh):
            behind.append((max((m[1] for m in marks if m), default=0), run_id, marks, fresh))
    # invariant: oldest first, so runs written this moment (never stored) cannot use up every pass
    behind.sort(key=lambda item: item[:2])
    unsettled, done, read = set(), not unseen, 0
    limit = None if budget is None else max(started + budget, time.thread_time() + MIN_READ_SECONDS)
    for _age, run_id, marks, fresh in behind:
        if limit is not None and read and time.thread_time() > limit:
            done = False
            break
        read += 1
        runs[run_id] = _read_run(root, run_id, marks or _marker_stamps(base, run_id, fresh), fresh)
        again.discard(run_id) if _settled(runs[run_id], taken, TICK_NS) else again.add(run_id)
        if _settled(runs[run_id], taken):
            changed = True
        else:
            unsettled.add(run_id)
    if changed or done != complete:
        _store(root, done, {r: e for r, e in runs.items() if r not in unsettled})
    return done


class _View:
    """The runs one release scope has checked: every run once a caller asks for old ones, then those that can still change."""

    def __init__(self) -> None:
        self.runs: Optional[dict] = None
        self.failed = False
        self.all_checked = False
        self.again: set = set()

    def names(self, root: Path, wanted: set, recent: bool) -> Optional[frozenset]:
        if self.failed:
            return None
        if self.runs is None:
            complete, self.runs = _load(root)
            if not complete:
                self.failed = True
                return None
        self.failed = True  # stands when the pass below raises
        if not _advance(root, True, self.runs, PASS_CPU_SECONDS, recent or self.all_checked, self.again, CHECK_CPU_SECONDS):
            return None
        self.failed = False
        self.all_checked = self.all_checked or not recent
        return frozenset(
            run_id for run_id, entry in self.runs.items()
            if isinstance(entry, dict) and (entry["u"] or not wanted.isdisjoint(entry["p"]))
        )


def candidates(root: Path, paths: Iterable[str], *, recent: bool = False) -> Optional[frozenset]:
    """Run ids that MAY hold any of `paths` (or a directory over one), plus every unreadable run. None when the
    lookup is not built, not caught up or not readable: the caller then scans every run, so an unknown never reads as
    no holder. Such a call starts one background `build_pass` and returns at once. `recent` is for a caller
    that drops runs past the token TTL itself: known old runs are not checked, so what the answer says of them can be old."""
    root = Path(root)
    wanted: set = set()
    for raw in paths:
        path = halted_withheld_index._norm(raw) if raw else ""
        parts = path.split("/")
        wanted.update("/".join(parts[:n]) for n in range(1, len(parts) + 1) if path not in ("", "."))
    try:
        named = landing_halted_view.shared("holder_lookup_view", str(root), _View).names(root, wanted, recent)
    except (OSError, ValueError) as exc:
        print(f"halted_holder_lookup: not read, full scan: {type(exc).__name__}: {exc}", file=sys.stderr)
        named = None
    if named is None:
        _start_rebuild(root)
    return named


def _start_rebuild(root: Path) -> None:
    """Run one `build_pass` in a daemon thread, unless one runs or the last ended under `PASS_GAP_SECONDS` ago."""
    key = str(root)
    with _REBUILD_LOCK:
        if key in _REBUILDS or time.monotonic() < _PAUSED.get(key, 0.0):
            return
        thread = threading.Thread(target=_run_rebuild, args=(root,), name="halted-holder-lookup", daemon=True)
        _REBUILDS[key] = thread
    thread.start()


def _run_rebuild(root: Path) -> None:
    key = str(root)
    try:
        build_pass(root)
    except Exception as exc:  # noqa: BLE001 -- a failed pass leaves callers on the full scan
        print(f"halted_holder_lookup: build pass of {root} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        with _REBUILD_LOCK:
            _PAUSED[key] = time.monotonic() + PASS_GAP_SECONDS
            _REBUILDS.pop(key, None)


def build_pass(root: Path, budget: Optional[float] = PASS_CPU_SECONDS) -> bool:
    """Continue the build for `budget` seconds of CPU; True when the lookup is complete."""
    complete, runs = _load(root)
    return _advance(Path(root), complete, runs, budget)


def rebuild(root: Path) -> None:
    """Build anew in one go, storing the progress after each pass."""
    _store(root, False, {})
    while not build_pass(root):
        pass


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="halted_holder_lookup", description=__doc__)
    parser.add_argument("--rebuild", metavar="REPO", required=True)
    args = parser.parse_args(argv)
    root = Path(args.rebuild).resolve()
    rebuild(root)
    return 0 if _load(root)[0] else 1


if __name__ == "__main__":
    raise SystemExit(main())
