"""Records and checks of a source-only run of a selected-rows stage: binding check, owed-work list,
the source-only record and the source-only result. No git spawn and no subprocess."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Sequence

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import exact_tests, kept_work, write_baseline
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage_receipt import MANIFEST_NAME, RECEIPT_NAME
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY

RECORD_NAME = "source-only-execute.json"
RESULT_NAME = "source-only-result.json"
RUN_STAGE_NAME = "run-stage.json"
ENTRY_KEY = "write_entry_baseline"

#: The only test status this route reports.
TESTS_OWED = "owed"

RECORD_ABSENT = "absent"
RECORD_VALID = "valid"
RECORD_UNREADABLE = "unreadable"

_RECORD_FIELDS = (
    ("run_id", str), ("plan_path", str), ("receipt_sha256", str), ("manifest_sha256", str),
    ("rows", list), ("fence", list), ("script_path", str), ("script_sha256", str), ("owed", dict),
)


class SourceOnlyUnreadable(ValueError):
    """A source-only result or one of its blobs is present but cannot be read."""


@dataclass(frozen=True)
class Binding:
    """`verify_binding`'s answer: `refusal` is None exactly when the other fields are set."""

    refusal: Optional[str] = None
    receipt: Optional[dict] = None
    manifest: Optional[dict] = None
    plan_path: str = ""
    exact_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecordRead:
    state: str
    record: Optional[dict] = None
    reason: str = ""


def _posix(path: str) -> str:
    return PurePosixPath(path.strip().replace("\\", "/")).as_posix()


def _json_object(raw: bytes) -> Optional[dict]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _bytes_or_none(path: Path) -> Optional[bytes]:
    """The file's bytes, None when it does not exist. Any other read error propagates."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _baseline_of(manifest: Mapping) -> dict[str, Optional[str]]:
    raw = manifest.get(ENTRY_KEY)
    return {_posix(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}


def _entry_refusal(root: Path, fence: Sequence[str], manifest: Mapping) -> Optional[str]:
    baseline = _baseline_of(manifest)
    missing = [p for p in fence if p not in baseline]
    changed = [p for p in fence if p in baseline and kept_work.fingerprint(root, p) != baseline[p]]
    # An unreadable file fingerprints like an absent one.
    changed += [p for p in fence if p in baseline and baseline[p] is None and p not in changed and (root / p).exists()]
    parts = []
    if missing:
        parts.append(f"fenced path(s) absent from {ENTRY_KEY}: {', '.join(missing)}")
    if changed:
        parts.append(f"file(s) differ from their work-entry hash: {', '.join(changed)}")
    return "; ".join(parts) or None


def verify_binding(
    root: Path, run_id: str, receipt_sha256: str, manifest_sha256: str,
    *, check_spine: bool = True, check_entry: bool = True,
) -> Binding:
    """Whether the run's stage is still the one whose receipt and manifest hashes the caller saw.

    `check_spine` compares the plan's spine with the receipt's; `check_entry` compares each fenced file
    with its work-entry hash. A missing or unreadable input is a refusal."""
    root = Path(root)
    if not isinstance(run_id, str) or not safe_id(run_id):
        return Binding(refusal="run_id must be a single safe path segment")
    record = record_dir(root, run_id)
    raws: dict[str, bytes] = {}
    for name, expected in ((RECEIPT_NAME, receipt_sha256), (MANIFEST_NAME, manifest_sha256)):
        try:
            raw = (record / name).read_bytes()
        except OSError as exc:
            return Binding(refusal=f"{name} is missing or unreadable ({type(exc).__name__})")
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            return Binding(refusal=f"{name} differs: its sha256 is {actual}, the call names {expected!r}")
        raws[name] = raw
    receipt, manifest = _json_object(raws[RECEIPT_NAME]), _json_object(raws[MANIFEST_NAME])
    if receipt is None:
        return Binding(refusal=f"{RECEIPT_NAME} is unreadable: not a JSON object")
    if manifest is None:
        return Binding(refusal=f"{MANIFEST_NAME} is unreadable: not a JSON object")

    handle = receipt.get("manifest_handle")
    if not isinstance(handle, dict) or handle.get("sha256") != manifest_sha256 \
            or handle.get("bytes") != len(raws[MANIFEST_NAME]):
        return Binding(refusal=f"{RECEIPT_NAME} manifest_handle does not match {MANIFEST_NAME}")

    try:
        stage = _json_object((record / RUN_STAGE_NAME).read_bytes())
    except OSError:
        stage = None
    if not stage or not stage.get(FENCE_KEY):
        return Binding(refusal=f"{RUN_STAGE_NAME} is unreadable or lacks {FENCE_KEY}: not a selected-rows stage")
    fence = receipt.get(FENCE_KEY)
    if not isinstance(fence, list):
        return Binding(refusal=f"{RECEIPT_NAME} lacks {FENCE_KEY}")
    if manifest.get(FENCE_KEY) != fence:
        return Binding(refusal=f"{FENCE_KEY} differs between {RECEIPT_NAME} and {MANIFEST_NAME}")

    rows = manifest.get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("id") for r in rows):
        return Binding(refusal=f"{MANIFEST_NAME} rows are unreadable")
    ids = sorted(str(r["id"]) for r in rows)
    listed = receipt.get("rows")
    if not isinstance(listed, list) or sorted(map(str, listed)) != ids:
        return Binding(refusal=f"{RECEIPT_NAME} rows {listed} differ from the {MANIFEST_NAME} row ids {ids}")
    outside = sorted({
        _posix(w) for r in rows for w in (r.get("writes") or ()) if isinstance(w, str) and w.strip()
    } - set(fence))
    if outside:
        return Binding(refusal=f"{MANIFEST_NAME} row(s) write outside {FENCE_KEY}: {', '.join(outside)}")

    launcher = receipt.get("launcher")
    plan_path = launcher.get("plan_path") if isinstance(launcher, dict) else None
    if not isinstance(plan_path, str) or not plan_path:
        return Binding(refusal=f"{RECEIPT_NAME} records no plan_path")
    if check_spine:
        from coordinator_core.ops.dispatch_emit.ask_stage import _spine_sha

        staged, current = receipt.get("spine_sha"), _spine_sha(root, plan_path)
        if not staged or current is None:
            return Binding(refusal=f"the plan spine cannot be compared: {plan_path} or the receipt's spine_sha is unreadable")
        if staged != current:
            return Binding(refusal=f"{plan_path} task spine differs from the receipt's spine_sha")

    try:
        pin = exact_tests.read_pin(root, run_id)
    except exact_tests.ExactTestsPinError as exc:
        return Binding(refusal=str(exc))
    lists = [tuple(receipt.get(exact_tests.KEY) or ()), tuple(manifest.get(exact_tests.KEY) or ()), tuple(pin or ())]
    if len(set(lists)) != 1:
        return Binding(refusal=(
            f"the exact test list differs: receipt {list(lists[0])}, manifest {list(lists[1])}, pin {list(lists[2])}"
        ))

    if check_entry:
        refusal = _entry_refusal(root, fence, manifest)
        if refusal:
            return Binding(refusal=refusal)
    return Binding(receipt=receipt, manifest=manifest, plan_path=plan_path, exact_tests=lists[0])


def _store(common: Optional[Path], data: bytes) -> Optional[str]:
    """Persist `data` as a blob and return its sha, or None when it cannot be read back."""
    from coordinator_core.git import git_objects

    sha = kept_work.blob_sha(data)
    if common is None:
        return None
    write_baseline.persist_raw(common, data)
    return sha if git_objects.read_object(common, sha) is not None else None


def save_entry_blobs(root: Path, manifest: Mapping) -> Optional[str]:
    """Store the bytes of each fenced path present at work entry; a refusal string, or None."""
    root = Path(root)
    common = write_baseline.common_dir_for(root)
    baseline = _baseline_of(manifest)
    for path in manifest.get(FENCE_KEY) or ():
        if path not in baseline:
            return f"fenced path absent from {ENTRY_KEY}: {path}"
        if baseline[path] is None:
            continue
        data = _bytes_or_none(root / path)
        if data is None or kept_work.blob_sha(data) != baseline[path]:
            return f"file differs from its work-entry hash: {path}"
        if _store(common, data) is None:
            return f"could not save the work-entry bytes of {path} to the object store"
    return None


def _write_json(path: Path, body: Mapping) -> None:
    atomic_write_bytes(path, (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def write_result(
    root: Path, run_id: str, manifest: Mapping, *,
    rows: Sequence[Any], exact_tests_result: Optional[Mapping],
) -> Optional[str]:
    """Write `source-only-result.json` from the fenced files' current bytes; a refusal string, or None.

    `exact_tests_result` is `{tests, status, run, failed}`, or None when the stage pins no list."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import pinned_run_base

    root = Path(root)
    common = write_baseline.common_dir_for(root)
    baseline = _baseline_of(manifest)
    paths: dict[str, dict] = {}
    for path in manifest.get(FENCE_KEY) or ():
        if path not in baseline:
            return f"fenced path absent from {ENTRY_KEY}: {path}"
        data = _bytes_or_none(root / path)
        post = None if data is None else _store(common, data)
        if data is not None and post is None:
            return f"could not save the finished bytes of {path} to the object store"
        paths[path] = {"entry_blob": baseline[path], "post_blob": post}
    _write_json(record_dir(root, run_id) / RESULT_NAME, {
        "rows": list(rows),
        "exact_tests": None if exact_tests_result is None else dict(exact_tests_result),
        "paths": paths,
        "run_base_sha": pinned_run_base(root, run_id, manifest),
    })
    return None


def _superseded(root: Path, run_id: str, manifest_sha256: str) -> bool:
    """Whether a later stage replaced the manifest a record was composed under.

    A changed manifest the receipt does not vouch for is not a later stage."""
    directory = record_dir(Path(root), run_id)
    try:
        manifest = (directory / MANIFEST_NAME).read_bytes()
        receipt = _json_object((directory / RECEIPT_NAME).read_bytes())
    except OSError:
        return False
    current = hashlib.sha256(manifest).hexdigest()
    handle = (receipt or {}).get("manifest_handle")
    return (
        current != manifest_sha256
        and isinstance(handle, dict)
        and handle.get("sha256") == current
        and handle.get("bytes") == len(manifest)
    )


def read_result(root: Path, run_id: str) -> Optional[dict]:
    """The run's result, None when there is none or a later stage retired it; raises `SourceOnlyUnreadable`."""
    record = read_record(root, run_id)
    if record.state == RECORD_ABSENT and record.reason:
        return None
    path = record_dir(Path(root), run_id) / RESULT_NAME
    try:
        raw = _bytes_or_none(path)
    except OSError as exc:
        raise SourceOnlyUnreadable(f"{RESULT_NAME} is unreadable: {exc}") from exc
    if raw is None:
        return None
    data = _json_object(raw)
    paths = data.get("paths") if data else None
    if not isinstance(paths, dict) or not all(
        isinstance(v, dict) and "entry_blob" in v and "post_blob" in v for v in paths.values()
    ):
        raise SourceOnlyUnreadable(f"{RESULT_NAME} is unreadable or malformed")
    return data


def seal_reviewed(root: Path, run_id: str) -> Optional[str]:
    """Add `reviewed_blob` for every result path from its current bytes; a refusal string, or None."""
    root = Path(root)
    result = read_result(root, run_id)
    if result is None:
        return f"no {RESULT_NAME}: the source run has not drained"
    common = write_baseline.common_dir_for(root)
    for path, entry in result["paths"].items():
        data = _bytes_or_none(root / path)
        sha = None if data is None else _store(common, data)
        if data is not None and sha is None:
            return f"could not save the reviewed bytes of {path} to the object store"
        entry["reviewed_blob"] = sha
    _write_json(record_dir(root, run_id) / RESULT_NAME, result)
    return None


def _blob_bytes(common: Optional[Path], sha: Optional[str]) -> Optional[bytes]:
    if sha is None:
        return None
    from coordinator_core.git import git_objects

    obj = git_objects.read_object(common, sha) if common is not None and isinstance(sha, str) else None
    if obj is None or obj[0] != "blob":
        raise SourceOnlyUnreadable(f"blob {sha} named by {RESULT_NAME} is not in the object store")
    return obj[1]


def entry_and_post(root: Path, run_id: str, path: str) -> Optional[tuple[Optional[bytes], Optional[bytes]]]:
    """`(entry, post)` bytes of `path`, post being the reviewed bytes once sealed; None for an absent file.

    Returns None when the run has no result or the result does not hold the path."""
    result = read_result(root, run_id)
    if result is None:
        return None
    held = result["paths"].get(_posix(path))
    if held is None:
        return None
    common = write_baseline.common_dir_for(Path(root))
    post = held["reviewed_blob"] if "reviewed_blob" in held else held["post_blob"]
    return _blob_bytes(common, held["entry_blob"]), _blob_bytes(common, post)


def owed_work(root: Path, plan_path: str, manifest: Mapping) -> dict:
    """`{rows: [{id, title, reason}], tests: [{target, reason}]}` the EM still owes after this run."""
    from coordinator_core.ops.dispatch_emit.pathspec import _is_test_file
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS, load_rows_memo

    spine = {
        str(r["id"]): r
        for r in load_rows_memo((Path(root) / plan_path).read_text(encoding="utf-8")).rows
        if isinstance(r, dict) and r.get("id")
    }
    selected = {str(r["id"]) for r in manifest.get("rows") or ()}
    rows: dict[str, dict] = {}

    def _owe(row_id: str, reason: str, title: str = "") -> None:
        title = title or str((spine.get(row_id) or {}).get("title") or "")
        rows.setdefault(row_id, {"id": row_id, "title": title, "reason": reason})

    for key in ("owed", "gated", "remaining_rows"):
        for item in manifest.get(key) or ():
            _owe(str(item["id"]), str(item.get("reason") or key), str(item.get("title") or ""))
    for row_id, row in spine.items():
        if row_id not in selected and row.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS:
            _owe(row_id, "not in the selected rows")

    pinned = tuple(manifest.get(exact_tests.KEY) or ())
    tests: dict[str, str] = {}

    def _test(targets: Any, reason: str) -> None:
        for target in targets or ():
            if isinstance(target, str) and target and not exact_tests.covers(pinned, target):
                tests.setdefault(target, reason)

    criterion = manifest.get("em_owed_test_criterion") or {}
    _test(criterion.get("tests"), "EM-performed test criterion")
    for row_id in rows:
        row = spine.get(row_id) or {}
        writes = row.get("writes") if isinstance(row.get("writes"), list) else ()
        _test(
            [_posix(w) for w in writes if isinstance(w, str) and _is_test_file(PurePosixPath(_posix(w)))],
            f"test file of owed row {row_id}",
        )
        _test((row.get("test_criterion") or {}).get("tests"), f"test criterion of owed row {row_id}")
    for key in ("test_targets", "declared_test_targets", "exact_tests_not_run", exact_tests.KEY):
        _test(manifest.get(key), f"staged {key}")
    for scope in (manifest.get("wave_test_targets") or {}).values():
        _test(scope, "staged wave_test_targets")
    return {
        "rows": list(rows.values()),
        "tests": [{"target": t, "reason": r} for t, r in tests.items()],
    }


def write_record(root: Path, run_id: str, record: Mapping) -> None:
    """Atomically write `source-only-execute.json`; raises ValueError on a missing or mistyped field."""
    bad = [name for name, kind in _RECORD_FIELDS if not isinstance(record.get(name), kind)]
    if bad:
        raise ValueError(f"source-only record lacks or mistypes: {', '.join(bad)}")
    _write_json(record_dir(Path(root), run_id) / RECORD_NAME, record)


def read_record(root: Path, run_id: str) -> RecordRead:
    """The run's source-only record: absent, valid or unreadable.

    A record a later stage retired answers absent, with `reason` saying so."""
    try:
        raw = _bytes_or_none(record_dir(Path(root), run_id) / RECORD_NAME)
    except (OSError, ValueError) as exc:
        return RecordRead(RECORD_UNREADABLE, reason=f"{RECORD_NAME} is unreadable: {exc}")
    if raw is None:
        return RecordRead(RECORD_ABSENT)
    data = _json_object(raw)
    if data is None or data.get("run_id") != run_id or not all(
        isinstance(data.get(name), kind) for name, kind in _RECORD_FIELDS
    ):
        return RecordRead(RECORD_UNREADABLE, reason=f"{RECORD_NAME} is malformed")
    if _superseded(root, run_id, data["manifest_sha256"]):
        return RecordRead(RECORD_ABSENT, reason=f"{RECORD_NAME} was retired by a later stage")
    return RecordRead(RECORD_VALID, record=data)
