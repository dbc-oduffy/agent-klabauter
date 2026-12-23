"""coordinator_core.ops.dispatch_emit.verdict_supersession -- read side of the append-only
delivery-verdict records under `state/delivery-verdicts/`, plus the `tests-reverify` record
writer.

An import-light leaf: `review_stamp.mint` reads the newest superseding verdict here, and the
heavy writer (`reverify_delivery`, which composes review stages and reaches `dispatch_emit.op`)
stays out of every minter's import closure.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.output_tree_layout import locate, write_rel

VERDICT_DIR = Path("state") / "delivery-verdicts"
RECORD_KIND = "delivery-verdict"


def _frontmatter(path: Path) -> Optional[Dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return None
    split = split_frontmatter(text)
    if split is None:
        return None
    try:
        data = yaml.safe_load(split.fm_text) or {}
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


DIFF_SHA_KEY = "diff_sha"
DELIVERY_NOT_RUN_KEY = "delivery_not_run"


def _newest_supersession(repo_root: Path, run_record_rel: str) -> Optional[dict]:
    """The newest record superseding `run_record_rel`, recorded no earlier than the run record.

    Trap: a run record's path is plan-scoped, so a later run (a late-delta review) rewrites the
    same path; a verdict recorded before that rewrite superseded the earlier run, and applying it
    would pull the stamp back to the old head and its old tests."""
    found = _newest_supersession_entry(repo_root, run_record_rel)
    return found[1] if found else None


def latest_delivery_binding(repo_root: Path, run_record_rel: str) -> Optional[dict]:
    """`{record_path, diff_sha}` of the record `_newest_supersession` selects, `None` when there
    is none. `record_path` is repo-relative posix; `diff_sha` is `None` when the record omits it."""
    found = _newest_supersession_entry(repo_root, run_record_rel)
    if not found:
        return None
    path, fm = found
    diff = fm.get(DIFF_SHA_KEY)
    return {
        "record_path": path.relative_to(repo_root).as_posix(),
        DIFF_SHA_KEY: str(diff) if diff else None,
    }


def _newest_supersession_entry(repo_root: Path, run_record_rel: str) -> Optional[tuple]:
    base = repo_root / VERDICT_DIR
    if not base.is_dir():
        return None
    floor = _run_record_written_at(repo_root / run_record_rel)
    best: Optional[tuple] = None
    for path in base.glob("*/*.md"):
        fm = _frontmatter(path)
        if not fm or fm.get("kind") != RECORD_KIND or fm.get("supersedes") != run_record_rel:
            continue
        if not isinstance(fm.get("delivery"), dict):
            continue
        at = _aware(_instant(fm.get("recorded_at")))
        if floor is not None and (at is None or at < floor):
            continue
        key = (str(fm.get("recorded_at") or ""), path.name)
        if best is None or key > best[0]:
            best = (key, (path, fm))
    return best[1] if best else None


def latest_delivery_supersession(repo_root: Path, run_record_rel: str) -> Optional[dict]:
    """The `delivery` block of the newest delivery-verdict record superseding `run_record_rel`,
    else `None`, with the record's `head_sha` (the HEAD it verified) added when it has one.
    Newest is by `recorded_at`."""
    fm = _newest_supersession(repo_root, run_record_rel)
    if not fm:
        return None
    head = fm.get("head_sha")
    return {**fm["delivery"], "head_sha": str(head)} if head else fm["delivery"]


def latest_criterion_supersession(repo_root: Path, run_record_rel: str) -> Optional[dict]:
    """The `criterion` block of that same newest record; `None` when there is no record or it
    predates criterion re-judging."""
    fm = _newest_supersession(repo_root, run_record_rel)
    criterion = fm.get("criterion") if fm else None
    return criterion if isinstance(criterion, dict) and criterion.get("status") else None


def latest_tests_supersession(repo_root: Path, run_record_rel: str) -> Optional[dict]:
    """The `tests` block of that same newest record; `None` when there is no record or it
    predates test re-running."""
    fm = _newest_supersession(repo_root, run_record_rel)
    tests = fm.get("tests") if fm else None
    return tests if isinstance(tests, dict) and tests.get("status") else None


def latest_foreign_claims_supersession(repo_root: Path, run_record_rel: str) -> Optional[List[str]]:
    """The still-live `foreign_claims` of that same newest record; `None` for an old-shape record
    (the frozen `prep.foreign_claims` then stands)."""
    fm = _newest_supersession(repo_root, run_record_rel)
    claims = fm.get("foreign_claims") if fm else None
    return [str(c) for c in claims] if isinstance(claims, list) else None


REJUDGE_KIND = "criterion-rejudge"


def _run_record_written_at(path: Path) -> Optional[datetime]:
    """The run record's `recorded_at`, else its mtime: records written before the bookkeeper
    stamped `recorded_at` live gitignored under `.coordinator-local/`, which no checkout rewrites
    and no reverify touches."""
    at = _aware(_instant((_frontmatter(path) or {}).get("recorded_at")))
    if at is not None:
        return at
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _aware(at: Optional[datetime]) -> Optional[datetime]:
    return at if at is None or at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _instant(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def latest_criterion_record(repo_root: Path, plan_id: str, newer_than: datetime) -> Optional[dict]:
    """The newest engine-written record under `VERDICT_DIR` bound to `plan_id` (`plan_id` field)
    that carries a `criterion` status and was recorded strictly after `newer_than`: a
    `criterion-rejudge` record or a delivery-verdict record that re-judged the criterion.
    `None` when there is none."""
    base = repo_root / VERDICT_DIR
    if not base.is_dir():
        return None
    best: Optional[tuple] = None
    for path in base.glob("*/*.md"):
        fm = _frontmatter(path)
        if not fm or fm.get("kind") not in (RECORD_KIND, REJUDGE_KIND) or str(fm.get("plan_id")) != plan_id:
            continue
        criterion = fm.get("criterion")
        at = _instant(fm.get("recorded_at"))
        if not (isinstance(criterion, dict) and criterion.get("status") and at and at > newer_than):
            continue
        key = (at, path.name)
        if best is None or key > best[0]:
            best = (key, {**fm, "record_path": path.relative_to(repo_root).as_posix()})
    return best[1] if best else None


def judged_file_hashes(repo_root: Path, evidence: object) -> dict[str, str]:
    """Return the judge's byte manifest only while every named checkout file matches it."""
    if not isinstance(evidence, list) or not evidence:
        return {}
    root = repo_root.resolve()
    matches = {}
    try:
        for entry in evidence:
            if not isinstance(entry, dict):
                return {}
            relative, digest = entry.get("path"), entry.get("sha256")
            if not isinstance(relative, str) or not isinstance(digest, str):
                return {}
            parts = relative.split("/")
            if (any(part in ("", ".", "..", ".git") for part in parts)
                    or "\\" in relative or ":" in relative or relative in matches
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                return {}
            path = root / relative
            if path.resolve() != path or not path.is_file():
                return {}
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    return {}
            matches[relative] = digest
    except (OSError, RuntimeError, ValueError):
        return {}
    return matches


def verdict_subject_stem(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", value)


def review_image(repo_root: Path, review_record: str) -> Optional[dict]:
    """Identify the exact review record this judgment supersedes."""
    root = repo_root.resolve()
    path = root / review_record
    try:
        relative = path.resolve(strict=True).relative_to(root).as_posix()
        raw = (root / relative).read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None
    return {"record": relative, "sha256": hashlib.sha256(raw).hexdigest()}


def _final_tree_path(repo_root: Path, review_record: str) -> Path:
    """The record for `review_record`: the month-tree file, else the old `by-review/` one, else where a new one goes."""
    key = hashlib.sha256(review_record.encode("utf-8")).hexdigest()
    tree = VERDICT_DIR.as_posix()
    name = f"by-review-{key}.json"
    for rel in (f"{tree}/{name}", f"{tree}/by-review/{key}.json"):
        found = repo_root / locate(str(repo_root), rel)
        if found.is_file():
            return found
    return repo_root / write_rel(tree, name, today=datetime.now(timezone.utc).date())


def record_final_tree_criterion(repo_root: Path, binding: object, verdict: dict) -> None:
    """Publish the latest criterion for one exact review, separate from the history archive."""
    if not isinstance(binding, dict) or not isinstance(binding.get("record"), str):
        return
    criterion = verdict.get("criterion")
    if not isinstance(criterion, dict):
        return
    from coordinator_core.locked_write import locked_rmw

    record = binding["record"]
    target = _final_tree_path(repo_root, record)
    payload = {"review": binding, "plan_id": verdict.get("plan_id"),
               "recorded_at": verdict.get("recorded_at"), "criterion": criterion}

    def replace(old: str) -> str:
        if review_image(repo_root, record) != binding:
            return old
        if old:
            try:
                previous = json.loads(old)
            except ValueError:
                previous = None
            if (isinstance(previous, dict) and previous.get("review") == binding
                    and str(previous.get("recorded_at") or "") > str(payload["recorded_at"])):
                return old
        return json.dumps(payload, sort_keys=True) + "\n"

    if review_image(repo_root, record) != binding:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if locked_rmw(target, replace, repo_root=repo_root, missing_ok=True):
        declare_write(str(target))


def criterion_at_current_bytes(repo_root: Path, run_record_rel: str, plan_id: object) -> Optional[dict]:
    """Read only the final-tree verdict keyed to this review and verify its current bytes."""
    binding = review_image(repo_root, run_record_rel)
    if binding is None:
        return None
    try:
        verdict = json.loads(_final_tree_path(repo_root, binding["record"]).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(verdict, dict) or verdict.get("review") != binding or verdict.get("plan_id") != plan_id:
        return None
    floor = _run_record_written_at(repo_root / binding["record"])
    timestamp = _aware(_instant(verdict.get("recorded_at")))
    criterion = verdict.get("criterion")
    if (floor is None or timestamp is None or timestamp <= floor or not isinstance(criterion, dict)
            or criterion.get("status") != "met"
            or not judged_file_hashes(repo_root, criterion.get("judged_files"))):
        return None
    return criterion


TESTS_RECORD_KIND = "tests-reverify"


def repo_rel(repo_root: Path, path: "str | Path") -> str:
    """`path` as a repo-relative POSIX string when it lies under `repo_root`, else as given, forward-slashed."""
    path = Path(path)
    resolved = path if path.is_absolute() else repo_root / path
    try:
        return resolved.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def record_sidecar_value(repo_root: Path, sidecar: Any) -> Any:
    """The `tests.sidecar` value a verdict record stores: repo-relative for a non-empty string, else as given."""
    return repo_rel(repo_root, sidecar) if isinstance(sidecar, str) and sidecar else sidecar


def record_tests_supersession(
    *, repo_root: Path, plan_id: str, tests: dict, session_id: str = ""
) -> str:
    """Exclusive-create a `tests-reverify` record binding `tests` (`status`, `run`, `failed`,
    `sidecar`, `baseline_method`, `baseline`) to `plan_id`; returns its repo-relative posix path.
    Raises ValueError without a plan_id or a `tests.status`. Carries no delivery block, so
    delivery supersession never reads it."""
    if not plan_id or not isinstance(tests, dict) or not tests.get("status"):
        raise ValueError("tests supersession: needs a plan_id and a tests block with a status")
    now = datetime.now(timezone.utc)
    stem = re.sub(r"[^A-Za-z0-9_.-]", "-", plan_id)
    rel = VERDICT_DIR / now.strftime("%Y-%m") / f"{stem}.tests.{now.strftime('%Y%m%dT%H%M%S%fZ')}.md"
    fm = {
        "kind": TESTS_RECORD_KIND,
        "plan_id": plan_id,
        "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "session_id": session_id,
        "tests": {
            key: record_sidecar_value(repo_root, tests.get(key)) if key == "sidecar" else tests.get(key)
            for key in ("status", "run", "failed", "sidecar", "baseline_method", "baseline")
        },
    }
    target = repo_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "x", encoding="utf-8", newline="\n") as fh:
        fh.write("---\n" + yaml.safe_dump(fm, default_flow_style=False, sort_keys=False) + "---\n")
    declare_write(str(target))
    return rel.as_posix()


def latest_tests_record(repo_root: Path, plan_id: str, newer_than: datetime) -> Optional[dict]:
    """The newest engine-written record under `VERDICT_DIR` bound to `plan_id` that carries a
    `tests` status and was recorded strictly after `newer_than`: a `tests-reverify` record or a
    delivery-verdict record that re-ran the tests. `None` when there is none; ValueError for an
    empty `plan_id`."""
    if not plan_id:
        raise ValueError("latest_tests_record: plan_id is required")
    base = repo_root / VERDICT_DIR
    if not base.is_dir():
        return None
    floor = _aware(newer_than)
    best: Optional[tuple] = None
    for path in base.glob("*/*.md"):
        fm = _frontmatter(path)
        if not fm or fm.get("kind") not in (RECORD_KIND, TESTS_RECORD_KIND) or str(fm.get("plan_id")) != plan_id:
            continue
        tests = fm.get("tests")
        at = _aware(_instant(fm.get("recorded_at")))
        if not (isinstance(tests, dict) and tests.get("status") and at and at > floor):
            continue
        key = (at, path.name)
        if best is None or key > best[0]:
            best = (key, {**fm, "record_path": path.relative_to(repo_root).as_posix()})
    return best[1] if best else None
