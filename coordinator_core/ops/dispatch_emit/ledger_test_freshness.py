"""Ledger test-freshness check: a `met` item needs a test run stamped after its writes' last edit.

Stat and hash reads only, no spawn: the stamp is the item's `tests_ran_at` or the run's own test-leg
`measured_at`, compared with the newest st_mtime among the row's writes; an mtime past the stamp is an
edit only when the file's bytes differ from the run's `measured-rev.json`.
"""

from __future__ import annotations

import functools
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence, Tuple

TESTS_RAN_AT_KEY = "tests_ran_at"
STALE_TESTS_REASON = "met without a test run after the last edit of its writes"
_RED_STATUSES = ("fail", "error")
_UNTESTABLE_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst"})


def _nothing_testable(writes: Sequence[str]) -> bool:
    """True when `writes` is non-empty and every one is a docs or data file: no scoped test exists to run, so
    the write's presence is the evidence. A directory, a `.py` or any other suffix is testable."""
    return bool(writes) and all(Path(str(w)).suffix.lower() in _UNTESTABLE_SUFFIXES for w in writes)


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


#: invariant: not in `_LEG_RECORD_NAMES`, so it credits no `tested_blobs` or `tested_targets`.
STALE_RERUN_RECORD_NAME = "stale-rerun-leg.json"


def _record_is_red(record: Mapping) -> bool:
    return bool(record.get("failing")) or record.get("status_after", record.get("status")) in _RED_STATUSES


def wider_red_note(repo_root: Path, run_id: Optional[str]) -> Optional[str]:
    """Why the narrow stale rerun cannot vouch for `run_id`: its wider `test-leg.json` (own or resume
    ancestor's) is red. None when there is no such record or its red is not gating: every failure pre-existing
    at base (`leg_credit`), or every failure non-gating in a complete `fail` run that ran tests, or only
    managed-temp leaks."""
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import managed_temp_leaks
    from coordinator_core.ops.review_test_blocker import non_gating_ids

    record = landing_integrity.test_leg_record(Path(repo_root), leg_source_run(repo_root, run_id))
    if not record or not _record_is_red(record) or leg_credit(record) or managed_temp_leaks(record):
        return None
    failing = _node_ids(record.get("failing")) or set()
    complete = (
        record.get("status_after", record.get("status")) == "fail"
        and record.get("tests_run")
        and not record.get("over_budget")
        and not record.get("incomplete_evidence")
    )
    if failing and complete and failing <= set(non_gating_ids(failing, str(repo_root))):
        return None
    named = ", ".join(sorted(failing)) or "none named"
    return (
        f"the run's wider test record is red (failing: {named}); a narrow rerun does not override it, "
        "measure the wider test leg again"
    )


def _narrow_records(repo_root: Path, run_id: Optional[str]) -> Iterator[Mapping]:
    """The stale rerun's records of `run_id` and its leg ancestor; none while the wider leg is red."""
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path, safe_id

    if wider_red_note(repo_root, run_id) is not None:
        return
    for rid in dict.fromkeys((run_id, leg_source_run(repo_root, run_id))):
        if not (isinstance(rid, str) and safe_id(rid)):
            continue
        try:
            path = measured_rev_record_path(Path(repo_root), rid).parent / STALE_RERUN_RECORD_NAME
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, Mapping):
            yield record


def _leg_measured_at(repo_root: Path, run_id: Optional[str]) -> Optional[datetime]:
    """Newest `measured_at` (UTC) over the wider leg (`_wider_leg_at`) and the stale rerun's own records
    (`_narrow_records`) that are not themselves red; None when neither vouches."""
    from coordinator_core.ops.dispatch_emit import test_leg_freshness

    stamps = [_wider_leg_at(repo_root, run_id)]
    stamps.extend(
        _parse_aware(test_leg_freshness.leg_stamp(dict(r))["measured_at"])
        for r in _narrow_records(repo_root, run_id) if not _record_is_red(r)
    )
    return max((s for s in stamps if s is not None), default=None)


def _wider_leg_at(repo_root: Path, run_id: Optional[str]) -> Optional[datetime]:
    """The run's own test-leg `measured_at` (UTC), None when the run has no leg record, no usable stamp, or a leg
    that recorded itself red: the leg writer stamps every leg, so a stamp alone never vouches for a failing run.
    A resumed run reads the leg of the nearest `resumed_from` ancestor that ran one (`leg_source_run`)."""
    from coordinator_core.ops.dispatch_emit import landing_integrity, test_leg_freshness

    run_id = leg_source_run(repo_root, run_id)
    record = landing_integrity.test_leg_record(Path(repo_root), run_id)
    if record and _record_is_red(record):
        from coordinator_core.ops.dispatch_emit.landing_targeted_tests import managed_temp_leaks

        if not managed_temp_leaks(record):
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


def _inline_tests_at(inline_review: Optional[Mapping]) -> Optional[datetime]:
    """Finish time (UTC) of the run's own green inline test leg, from the `inline_review.tests` record it left.

    The leg is the `tests.test_leg` block (`status` pass, `run` > 0, `failed` 0) the clean-overlay fold keeps when
    the overlay verdict is inconclusive, else `tests` itself (`status` pass, `tests_run` > 0, `tests_failed` 0). A
    timeout, or a clean-overlay verdict that was red (`overlay.exit_code` 1), vouches for nothing. The stamp is the
    record's own `tests_ran_at`, `measured_at` or `finished_at`, else the mtime of the test-runner `sidecar` it
    names; None with none of those."""
    tests = inline_review.get("tests") if isinstance(inline_review, Mapping) else None
    if not isinstance(tests, Mapping) or tests.get("timeout"):
        return None
    overlay = tests.get("overlay")
    if isinstance(overlay, Mapping) and overlay.get("exit_code") == 1:
        return None
    leg = tests.get("test_leg")
    if isinstance(leg, Mapping):
        status, ran, failed = leg.get("status"), leg.get("run"), leg.get("failed")
    else:
        status, ran, failed = tests.get("status"), tests.get("tests_run"), tests.get("tests_failed")
    if status != "pass" or failed != 0 or isinstance(ran, bool) or not isinstance(ran, int) or ran <= 0:
        return None
    for source in (leg, tests):
        for key in (TESTS_RAN_AT_KEY, "measured_at", "finished_at"):
            stamp = _parse_aware(source.get(key)) if isinstance(source, Mapping) else None
            if stamp is not None:
                return stamp
    sidecar = tests.get("sidecar")
    if isinstance(sidecar, str) and sidecar.strip():
        try:
            return datetime.fromtimestamp(Path(sidecar).stat().st_mtime, tz=timezone.utc)
        except OSError:
            return None
    return None


_LEG_RECORD_NAMES = ("test-leg.json", "halt-reverify-tests.json", "reverify-tests.json")


def _green_record(record: object) -> bool:
    """True for a leg record whose tests ran and came back clean: pass status, `tests_run` > 0, no failing, in budget."""
    if not isinstance(record, Mapping) or record.get("failing") or record.get("over_budget"):
        return False
    if record.get("status_after", record.get("status")) != "pass":
        return False
    ran = record.get("tests_run")
    return isinstance(ran, int) and not isinstance(ran, bool) and ran > 0


def _node_ids(value: object) -> Optional[set]:
    """The `/`-normalised node ids of a `failing` or `pre_existing` list (strings or `{nodeid|id}` mappings); None when unreadable."""
    if value in (None, ""):
        return set()
    if not isinstance(value, (list, tuple, set)):
        return None
    out = set()
    for entry in value:
        if isinstance(entry, Mapping):
            entry = entry.get("nodeid", entry.get("id"))
        if not isinstance(entry, str) or not entry.strip():
            return None
        out.add(entry.strip().replace("\\", "/"))
    return out


def leg_credit(record: object) -> bool:
    """True for a leg record that ran tests, in budget, and whose red nodes (if any) are all `pre_existing`.

    A clean record is `_green_record`. A red one is credited only when `failing` is non-empty, every failing node
    is listed in `pre_existing` and none in `unverified_at_base`; an absent or unreadable `pre_existing` credits nothing.
    This answers for the failures only: that the leg collected a given write is read from the `covered_writes` that
    `stamp_green_leg` stamps."""
    if _green_record(record):
        return True
    if not isinstance(record, Mapping) or record.get("over_budget"):
        return False
    if record.get("status_after", record.get("status")) != "fail":
        return False
    ran = record.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return False
    failing, known = _node_ids(record.get("failing")), _node_ids(record.get("pre_existing"))
    if not failing or known is None:
        return False
    unverified = record.get("unverified_at_base")
    unverified_ids = _node_ids(list(unverified) if isinstance(unverified, Mapping) else unverified)
    if unverified_ids is None or failing & unverified_ids:
        return False
    return failing <= known


def stamp_green_leg(
    record: Mapping, repo_root: Path, paths: Sequence[str], targets: Optional[Sequence[str]] = None,
) -> dict:
    """`record` as a copy; a credited one (`leg_credit`) also carries `tests_ran_at` (now, UTC), `covered_writes`
    (the files that exist among `paths`) and `tested_blobs` (`{path: check-in blob sha}` for each).
    `targets`, when given, is stamped as `tested_targets`: the paths the leg handed pytest, which `tested_blobs`
    cannot tell from a declared path the leg never ran.

    A red-beyond-`pre_existing`, errored, zero-run or over-budget record is returned without a stamp: it vouches for nothing."""
    out = dict(record)
    if not leg_credit(out):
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
    if targets is not None:
        out["tested_targets"] = [t.replace("\\", "/") for t in targets if isinstance(t, str) and t]
    return out


def _covers(record: Mapping, repo_root: Path, newest_write: Optional[str]) -> bool:
    """True when the record's stamped `covered_writes` names `newest_write` (a repo-relative or absolute path)."""
    covered = record.get("covered_writes")
    if not newest_write or not isinstance(covered, list):
        return False
    rel = newest_write
    if os.path.isabs(rel):
        try:
            rel = os.path.relpath(rel, repo_root)
        except ValueError:
            return False
    return rel.replace("\\", "/") in {str(c).replace("\\", "/") for c in covered}


def _recorded_run_at(
    repo_root: Path, run_id: Optional[str], newest_write: Optional[str] = None
) -> Optional[datetime]:
    """Newest `tests_ran_at` (else `measured_at`) over the run's credited leg records, None when none vouches.

    Reads `test-leg.json`, `halt-reverify-tests.json` and `reverify-tests.json` of the run and of its
    `leg_source_run` ancestor, under both its record dir and `scratch/warp/<run>`. A green record counts as
    stamped; one red only on `pre_existing` nodes (`leg_credit`) counts when it carries `tests_ran_at` and its
    `covered_writes` names `newest_write`. A red-beyond-`pre_existing`, errored, zero-run, over-budget or
    unreadable record counts for nothing. A green stale-rerun record (`_narrow_records`) counts the same way."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir, safe_id

    stamps: list = []
    root = Path(repo_root)
    for rid in dict.fromkeys((run_id, leg_source_run(repo_root, run_id))):
        if not (isinstance(rid, str) and safe_id(rid)):
            continue
        try:
            rdirs = list(dict.fromkeys((record_dir(root, rid), root / RUN_DIR_ROOT / rid)))
        except ValueError:
            continue
        for rdir in rdirs:
            for name in _LEG_RECORD_NAMES:
                try:
                    record = json.loads((rdir / name).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if _green_record(record):
                    stamp = _parse_aware(record.get(TESTS_RAN_AT_KEY)) or _parse_aware(record.get("measured_at"))
                elif leg_credit(record) and _covers(record, root, newest_write):
                    stamp = _parse_aware(record.get(TESTS_RAN_AT_KEY))
                else:
                    continue
                if stamp is not None:
                    stamps.append(stamp)
    for record in _narrow_records(root, run_id):
        if _green_record(record):
            stamp = _parse_aware(record.get(TESTS_RAN_AT_KEY)) or _parse_aware(record.get("measured_at"))
            if stamp is not None:
                stamps.append(stamp)
    return max(stamps, default=None)


def credited_leg_records(repo_root: Path, run_id: Optional[str]) -> Iterator[Mapping]:
    """Each leg record of the run's chain that `leg_credit` accepts, one at a time and unmerged.

    Reads the same records, run chain and dirs as `_recorded_run_at`; an unreadable or uncredited record is skipped."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir, safe_id

    root = Path(repo_root)
    for rid in dict.fromkeys((run_id, leg_source_run(repo_root, run_id))):
        if not (isinstance(rid, str) and safe_id(rid)):
            continue
        try:
            rdirs = list(dict.fromkeys((record_dir(root, rid), root / RUN_DIR_ROOT / rid)))
        except ValueError:
            continue
        for rdir in rdirs:
            for name in _LEG_RECORD_NAMES:
                try:
                    record = json.loads((rdir / name).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if leg_credit(record):
                    yield record


def _tested_blobs(repo_root: Path, run_id: Optional[str]) -> dict:
    """`{path: {blob sha, ...}}` from the `tested_blobs` of the run's credited leg records (`credited_leg_records`)."""
    out: dict = {}
    for record in credited_leg_records(repo_root, run_id):
        blobs = record.get("tested_blobs")
        if not isinstance(blobs, Mapping):
            continue
        for rel, sha in blobs.items():
            if isinstance(rel, str) and isinstance(sha, str) and sha:
                out.setdefault(rel.replace("\\", "/"), set()).add(sha)
    return out


def _not_in_tested_blobs(repo_root: Path, run_id: Optional[str], newer: Sequence[str]) -> list:
    """The files of `newer` whose current check-in blob no credited leg record tested; an unreadable hash stays in."""
    if not newer:
        return []
    from coordinator_core.git import commit

    tested = _tested_blobs(repo_root, run_id)
    return [
        rel for rel in newer
        if rel not in tested or commit.checkin_blob_sha(Path(repo_root), rel) not in tested[rel]
    ]


@functools.lru_cache(maxsize=1)
def generated_artifact_paths() -> frozenset:
    """Posix paths, relative to the engine's own root, the contract emitter writes (`emit_op_catalog.OUTPUTS`).

    Empty when the emitter cannot be imported, so the gate stays strict."""
    try:
        from coordinator_core.contract import emit_op_catalog

        return frozenset(Path(p).relative_to(emit_op_catalog._REPO).as_posix() for p in emit_op_catalog.OUTPUTS.values())
    except Exception:
        return frozenset()


def _posix_rel(path: str) -> str:
    out = path.replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out


def _without_generated(writes: Sequence[str]) -> list:
    """`writes` less the emitter's generated artifacts: their consistency is the emitter's own `--check`."""
    generated = generated_artifact_paths()
    return [w for w in writes if not (isinstance(w, str) and _posix_rel(w) in generated)]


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
    of a green `inline_review` re-verify, and a credited leg record (`test-leg.json`, `halt-reverify-tests.json`
    or `reverify-tests.json`) of the run or its resume-chain leg ancestor. A green record counts from its
    `tests_ran_at` or `measured_at`. A `pre_existing`-only red counts when it carries `tests_ran_at` and its
    `covered_writes` names the newest write. Any other red, and an errored, zero-run, over-budget or unstamped
    record, counts for nothing.
    A write whose mtime is past the stamp still passes while its check-in blob equals the `tested_blobs` entry of
    a credited leg record (an identical-bytes rewrite is not an edit), or the run's measured-rev record when a
    test-leg `measured_at` exists (a peer's touch is not an edit); content that differs, or that no credited
    record names, is refused. A missing hash is never a match. None also when no
    write exists or every write's bytes equal HEAD (a no-net restore). A naive stamp is refused, never assumed UTC.
    The stale rerun's `stale-rerun-leg.json` counts only while the wider leg is not red; a refusal under a red
    wider leg appends `wider_red_note`.
    """
    writes = _without_generated(writes)
    if _nothing_testable(writes):
        return None
    newest = _newest_write(repo_root, _net_writes(repo_root, writes))
    if newest is None:
        return None
    edited = datetime.fromtimestamp(newest[0], tz=timezone.utc)
    raw = item.get(TESTS_RAN_AT_KEY)
    ran = _parse_aware(raw)
    leg_at = _leg_measured_at(repo_root, run_id)
    leg_run = leg_source_run(repo_root, run_id)
    reverify_at = _reverify_at(repo_root, inline_review, run_id)
    recorded_at = _recorded_run_at(repo_root, run_id, newest[1])
    inline_at = _inline_tests_at(inline_review)
    stamp = max((s for s in (ran, leg_at, reverify_at, recorded_at, inline_at) if s is not None), default=None)

    def refused(detail: str) -> str:
        red = wider_red_note(repo_root, run_id)
        return f"{STALE_TESTS_REASON}: {detail}" + (f"; {red}" if red else "")

    if stamp is None:
        shown = "absent" if raw in (None, "") else f"unusable ({raw!r})"
        return refused(f"{TESTS_RAN_AT_KEY} {shown}; newest write {newest[1]} edited {edited.isoformat()}")
    if stamp >= edited:
        return None
    newer = _files_newer(repo_root, writes, stamp.timestamp())
    untested = _not_in_tested_blobs(repo_root, run_id, newer)
    if newer and not untested:
        return None
    if leg_at is None:
        return refused(
            f"newest write {newest[1]} edited {edited.isoformat()}, {TESTS_RAN_AT_KEY} {stamp.isoformat()}"
        )
    changed = _changed_since_leg(repo_root, leg_run, leg_at, untested) if untested else None
    if changed is None:
        return None
    return refused(
        f"{changed} changed after the test leg measured it; "
        f"newest write {newest[1]} edited {edited.isoformat()}, test leg {leg_at.isoformat()}"
    )
