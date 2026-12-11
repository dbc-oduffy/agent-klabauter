"""Ledger test-freshness check: a `met` item needs a test run stamped after its writes' last edit.

Stat and hash reads only, no spawn: the stamp is the item's `tests_ran_at` or the run's own test-leg
`measured_at`, compared with the newest st_mtime among the row's writes; an mtime past the stamp is an
edit only when the file's bytes differ from the run's `measured-rev.json`.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence, Tuple

TESTS_RAN_AT_KEY = "tests_ran_at"
STALE_TESTS_REASON = "met without a test run after the last edit of its writes"
_RED_STATUSES = ("fail", "error")


def _newest_under(root: Path) -> Optional[Tuple[float, str]]:
    """Newest (st_mtime, path) of the files beneath `root`; the directories' own mtimes are skipped."""
    newest: Optional[Tuple[float, str]] = None
    stack = [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            continue
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, entry.path)
        except OSError:
            continue
    return newest


def _newest_write(repo_root: Path, paths: Sequence[str]) -> Optional[Tuple[float, str]]:
    newest: Optional[Tuple[float, str]] = None
    for rel in paths:
        target = Path(repo_root) / rel
        try:
            if target.is_dir():
                found = _newest_under(target)
            else:
                found = (target.stat().st_mtime, str(rel))
        except OSError:
            continue
        if found is not None and (newest is None or found[0] > newest[0]):
            newest = found
    return newest


def last_edit_at(repo_root: Path, paths: Sequence[str]) -> Optional[datetime]:
    """Newest st_mtime (UTC) over the existing `paths`, a directory counting by its files; None if none exist."""
    newest = _newest_write(repo_root, paths)
    if newest is None:
        return None
    return datetime.fromtimestamp(newest[0], tz=timezone.utc)


def _parse_aware(stamp: object) -> Optional[datetime]:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        moment = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _files_newer(repo_root: Path, paths: Sequence[str], after: float) -> list[str]:
    """Repo-relative (posix) files among `paths` (a directory by its files) whose st_mtime is past `after`."""
    out: list[str] = []
    root = Path(repo_root)
    for rel in paths:
        target = root / rel
        try:
            if not target.is_dir():
                if target.stat().st_mtime > after:
                    out.append(str(rel).replace("\\", "/"))
                continue
        except OSError:
            continue
        stack = [str(target)]
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.stat().st_mtime > after:
                                out.append(os.path.relpath(entry.path, root).replace("\\", "/"))
                        except OSError:
                            continue
            except OSError:
                continue
    return out


_RESUME_CHAIN_LIMIT = 16


def leg_source_run(repo_root: Path, run_id: Optional[str]) -> Optional[str]:
    """`run_id`, or the nearest `resumed_from` ancestor of its `run.json` that holds a `test-leg.json`.

    A resumed run's record dir starts empty while its test leg ran under the run it resumed; `run_id` itself
    when no run of the chain holds a leg record (or the chain is unreadable).
    """
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, measured_rev_record_path, safe_id

    seen: set[str] = set()
    cur = run_id
    for _ in range(_RESUME_CHAIN_LIMIT):
        if not (isinstance(cur, str) and safe_id(cur)) or cur in seen:
            break
        seen.add(cur)
        try:
            if (measured_rev_record_path(Path(repo_root), cur).parent / landing_integrity.TEST_LEG_RECORD).is_file():
                return cur
            parent = json.loads((Path(repo_root) / RECORD_DIR_ROOT / cur / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            break
        cur = parent.get("resumed_from") if isinstance(parent, dict) else None
    return run_id


def _leg_measured_at(repo_root: Path, run_id: Optional[str]) -> Optional[datetime]:
    """The run's own test-leg `measured_at` (UTC), None when the run has no leg record, no usable stamp, or a leg
    that recorded itself red: the leg writer stamps every leg, so a stamp alone never vouches for a failing run.
    A resumed run reads the leg of the nearest `resumed_from` ancestor that ran one (`leg_source_run`)."""
    from coordinator_core.ops.dispatch_emit import landing_integrity, test_leg_freshness

    run_id = leg_source_run(repo_root, run_id)
    record = landing_integrity.test_leg_record(Path(repo_root), run_id)
    if record and (record.get("failing") or record.get("status_after", record.get("status")) in _RED_STATUSES):
        return None
    stamp = _parse_aware(test_leg_freshness.leg_stamp(record)["measured_at"])
    if stamp is not None or not record:
        return stamp
    return _unstamped_green_leg_at(Path(repo_root), run_id)


def _unstamped_green_leg_at(repo_root: Path, run_id: Optional[str]) -> Optional[datetime]:
    """The `test-leg.json` file's own mtime (UTC) for a record with no `measured_at` that ran tests and passed
    (`status` pass or pass-with-skips, `tests_run` > 0, no failing node); None for any other record."""
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    if not landing_integrity._test_leg_green(repo_root, run_id):
        return None
    try:
        path = measured_rev_record_path(repo_root, run_id or "").parent / landing_integrity.TEST_LEG_RECORD
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _changed_since_leg(repo_root: Path, run_id: Optional[str], leg_at: datetime, newer: Sequence[str]) -> Optional[str]:
    """First of `newer` whose content is not what the run's `measured-rev.json` recorded, else None.

    The record counts only when it predates the leg's measurement start (its blobs are then what the
    leg ran against); a path the record does not name, a missing or later record, or an unreadable
    hash is not provably unchanged.
    """
    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    try:
        record = measured_rev_record_path(Path(repo_root), run_id or "")
        if record.stat().st_mtime > leg_at.timestamp():
            return newer[0]
        blobs = json.loads(record.read_text(encoding="utf-8")).get("blobs") or {}
        return next((rel for rel in newer if blobs.get(rel) != commit.checkin_blob_sha(Path(repo_root), rel)), None)
    except (OSError, ValueError, AttributeError):
        return newer[0]


def _reverify_at(
    repo_root: Path, inline_review: Optional[Mapping], run_id: Optional[str] = None
) -> Optional[datetime]:
    """Finish time (UTC) of the run's green review re-verify; None when absent, red, errored or unstamped.

    trap: the stamp is the newest mtime of the record's sidecar, and the re-verify's own coverage of an item's writes is not checked."""
    if not isinstance(inline_review, Mapping):
        return None
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests, terminal_commit_review

    if not landing_targeted_tests.reverify_passed_clean({"inline_review": inline_review}):
        return None
    block = inline_review.get("reverify")
    if isinstance(block, Mapping) and block.get("tests_run") == 0:
        return None
    epoch = terminal_commit_review._reverify_finished_at(Path(repo_root), dict(inline_review), run_id)
    return None if epoch is None else datetime.fromtimestamp(epoch, tz=timezone.utc)


_LEG_RECORD_NAMES = ("test-leg.json", "halt-reverify-tests.json", "reverify-tests.json")


def _green_record(record: object) -> bool:
    """True for a leg record whose tests ran and came back clean: pass status, `tests_run` > 0, no failing, in budget."""
    if not isinstance(record, Mapping) or record.get("failing") or record.get("over_budget"):
        return False
    if record.get("status_after", record.get("status")) != "pass":
        return False
    ran = record.get("tests_run")
    return isinstance(ran, int) and not isinstance(ran, bool) and ran > 0


def stamp_green_leg(record: Mapping, repo_root: Path, paths: Sequence[str]) -> dict:
    """`record` as a copy; a green one (`_green_record`) also carries `tests_ran_at` (now, UTC), `covered_writes`
    (the files that exist among `paths`) and `tested_blobs` (`{path: check-in blob sha}` for each).

    A red, errored, zero-run or over-budget record is returned without a stamp: it vouches for nothing."""
    out = dict(record)
    if not _green_record(out):
        return out
    from coordinator_core.git import commit

    blobs = {}
    for rel in dict.fromkeys(p for p in paths if isinstance(p, str) and p):
        sha = commit.checkin_blob_sha(Path(repo_root), rel)
        if sha:
            blobs[rel] = sha
    out[TESTS_RAN_AT_KEY] = datetime.now(timezone.utc).isoformat()
    out["covered_writes"] = list(blobs)
    out["tested_blobs"] = blobs
    return out


def _recorded_run_at(repo_root: Path, run_id: Optional[str]) -> Optional[datetime]:
    """Newest `tests_ran_at` (else `measured_at`) over the run's green leg records, None when none vouches.

    Reads `test-leg.json`, `halt-reverify-tests.json` and `reverify-tests.json` of the run and of its
    `leg_source_run` ancestor. A red, errored, zero-run, over-budget or unreadable record counts for nothing."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, safe_id

    stamps: list = []
    for rid in dict.fromkeys((run_id, leg_source_run(repo_root, run_id))):
        if not (isinstance(rid, str) and safe_id(rid)):
            continue
        try:
            rdir = record_dir(Path(repo_root), rid)
        except ValueError:
            continue
        for name in _LEG_RECORD_NAMES:
            try:
                record = json.loads((rdir / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if _green_record(record):
                stamp = _parse_aware(record.get(TESTS_RAN_AT_KEY)) or _parse_aware(record.get("measured_at"))
                if stamp is not None:
                    stamps.append(stamp)
    return max(stamps, default=None)


def _net_writes(repo_root: Path, writes: Sequence[str]) -> list:
    """`writes` less each file whose check-in bytes equal its HEAD blob: a no-net restore has nothing to test.

    A directory, a path HEAD does not track, or an unreadable hash stays in."""
    from coordinator_core.git import commit
    from coordinator_core.git.git_state import head_blobs

    files = [rel for rel in writes if rel and not (Path(repo_root) / rel).is_dir()]
    try:
        heads = head_blobs(Path(repo_root), files) if files else {}
    except Exception:
        heads = {}
    out = []
    for rel in writes:
        head = heads.get(rel)
        if head is not None and head[1] == commit.checkin_blob_sha(Path(repo_root), rel):
            continue
        out.append(rel)
    return out


def stale_tests_refusal(
    repo_root: Path, writes: Sequence[str], item: Mapping, run_id: Optional[str] = None,
    inline_review: Optional[Mapping] = None,
) -> Optional[str]:
    """Refusal reason when no test run is stamped at or after the content of the row's writes; None otherwise.

    The stamp is the latest of the item's `tests_ran_at`, the `run_id` run's test-leg `measured_at`, the finish
    of a green `inline_review` re-verify, and the `tests_ran_at` of any green `test-leg.json`,
    `halt-reverify-tests.json` or `reverify-tests.json` of the run or its resume-chain leg ancestor
    (red, errored, zero-run or unstamped ones count for nothing).
    A write whose mtime is past the stamp still passes while its bytes equal the run's measured-rev
    record (a peer's touch is not an edit); content that differs from it is refused. None also when no
    write exists or every write's bytes equal HEAD (a no-net restore). A naive stamp is refused, never assumed UTC.
    """
    newest = _newest_write(repo_root, _net_writes(repo_root, writes))
    if newest is None:
        return None
    edited = datetime.fromtimestamp(newest[0], tz=timezone.utc)
    raw = item.get(TESTS_RAN_AT_KEY)
    ran = _parse_aware(raw)
    leg_at = _leg_measured_at(repo_root, run_id)
    leg_run = leg_source_run(repo_root, run_id)
    reverify_at = _reverify_at(repo_root, inline_review, run_id)
    recorded_at = _recorded_run_at(repo_root, run_id)
    stamp = max((s for s in (ran, leg_at, reverify_at, recorded_at) if s is not None), default=None)
    if stamp is None:
        shown = "absent" if raw in (None, "") else f"unusable ({raw!r})"
        return (
            f"{STALE_TESTS_REASON}: {TESTS_RAN_AT_KEY} {shown}; "
            f"newest write {newest[1]} edited {edited.isoformat()}"
        )
    if stamp >= edited:
        return None
    if leg_at is None:
        return (
            f"{STALE_TESTS_REASON}: newest write {newest[1]} edited {edited.isoformat()}, "
            f"{TESTS_RAN_AT_KEY} {stamp.isoformat()}"
        )
    newer = _files_newer(repo_root, writes, stamp.timestamp())
    changed = _changed_since_leg(repo_root, leg_run, leg_at, newer) if newer else None
    if changed is None:
        return None
    return (
        f"{STALE_TESTS_REASON}: {changed} changed after the test leg measured it; "
        f"newest write {newest[1]} edited {edited.isoformat()}, test leg {leg_at.isoformat()}"
    )
