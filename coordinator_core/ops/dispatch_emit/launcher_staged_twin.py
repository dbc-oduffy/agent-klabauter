"""Engine-side staged twin: the launcher child's run script with its manifest inlined.

A multi-ask launcher child never calls ``workflow()``, so the stage op leaves a copy of the child's
script whose ``STAGED_INLINE_SLOT`` line carries the sha-verified inline manifest keys plus sha-checked
part handles for every over-budget key (``nested_run_contract.staged_twin_rel``); the top-level launcher
reads the parts and starts the twin with their texts as args. ``ensure_twin`` adds the run's escrowed
token to that twin alone.
No git, no subprocess.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Mapping

from coordinator_core.ops import _path_guard, kept_runs
from coordinator_core.ops.dispatch_emit import run_token as _run_token
from coordinator_core.ops.dispatch_emit import nested_run_contract as _nested
from coordinator_core.session import record_homes

_RUN_DIR_ROOT = "scratch/warp"
_WARP_HOME_REL = Path(record_homes.home_dir("", "warp")).as_posix()
_RECORD_ROOTS = (_WARP_HOME_REL, _RUN_DIR_ROOT)
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def manifest_run_id(sidecar_rel: str) -> str | None:
    """The run id when ``sidecar_rel`` is ``<state/warp|scratch/warp>/<run_id>/manifest.json``, else None."""
    parts = sidecar_rel.split("/")
    if len(parts) != 4 or "/".join(parts[:2]) not in _RECORD_ROOTS or parts[3] != "manifest.json":
        return None
    return parts[2] if _RUN_ID.fullmatch(parts[2]) and ".." not in parts[2] else None


_TWIN_NAME = re.compile(r"\.staged-[0-9a-f]{64}\.(?:workflow\.mjs|spill\.json)")


def _unlink_receipt(twin: Path) -> None:
    """Remove the twin's ``.emitted.json`` receipt beside it; a missing or locked receipt is ignored."""
    try:
        twin.with_name(twin.name + ".emitted.json").unlink(missing_ok=True)
    except OSError:
        pass


def _leave_receipt(twin: Path) -> None:
    """Leave the twin's fire receipt (best-effort, so the Workflow hook sees an engine-emitted script)."""
    if not twin.with_name(twin.name + ".emitted.json").exists():
        from coordinator_core.ops.workflow_fire.receipt import write_fire_receipt

        write_fire_receipt(twin)


def remove_twins(root: Path, run_id: object) -> int:
    """Unlink every ``scratch/warp/<run_id>.staged-<sha>`` twin (``.workflow.mjs``) and spill (``.spill.json``); return how many were removed.

    Exact-name match on this run only (no glob); an invalid run_id removes nothing; OSErrors are
    swallowed after not counting. Zero spawns. Trap: a run's twin is removed only by a commit leg's
    call; a run that never commits leaves its token-bearing twin until ``sweep_expired_twins``."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        return 0
    directory = Path(root) / _RUN_DIR_ROOT
    prefix = run_id
    removed = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        if name.startswith(prefix) and _TWIN_NAME.fullmatch(name[len(prefix):]):
            try:
                (directory / name).unlink()
                _unlink_receipt(directory / name)
                removed += 1
            except OSError:
                pass
    return removed


_TERMINAL_MARKER_STATUS = frozenset({"landed", "closed", "superseded"})


def run_resumable(root: Path, run_id: str) -> bool:
    """True when ``run_id`` has a record under the warp home that is neither landed, closed, superseded nor abandoned.

    A run with no ``run-stage.json`` and no ``halted.json`` is not resumable; a record file that exists but
    cannot be read as a JSON object keeps the run resumable (an unreadable state never frees a twin)."""
    record_dir = Path(record_homes.home_dir(str(root), "warp")) / run_id
    found = False
    for name in ("run-stage.json", "halted.json"):
        path = record_dir / name
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            return True
        found = True
        try:
            data = json.loads(raw)
        except ValueError:
            return True
        if not isinstance(data, dict):
            return True
        if name == "run-stage.json" and data.get("stage") == "landed":
            return False
        if name == "halted.json":
            halted = data.get("halted")
            if data.get("status") in _TERMINAL_MARKER_STATUS or (isinstance(halted, str) and halted.startswith("abandoned")):
                return False
    return found


def sweep_expired_twins(root: Path, now: float | None = None) -> int:
    """Unlink every staged twin in ``scratch/warp`` older than ``run_token.TTL_SECONDS``; return the count.

    Same exact twin-name shape as ``remove_twins``, any run id; age is file mtime. OSErrors are
    swallowed after not counting. A twin whose run is ``run_resumable`` is kept however old: a Workflow
    ``resumeFromRunId`` fire reads it by its recorded scriptPath. Zero spawns. Also sweeps expired token
    escrows and receipts past ``run_token.RETENTION_SECONDS`` (neither counted): the plaintext token
    outlives its run the same way the twin does, and this is the only periodic caller."""
    _run_token.sweep_expired_escrows(root, now)
    _run_token.sweep_expired_receipts(root, now)
    cutoff = (time.time() if now is None else now) - _run_token.TTL_SECONDS
    directory = Path(root) / _RUN_DIR_ROOT
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    kept = kept_runs.open_pass(root, "launcher_staged_twin")
    resumable: dict[str, bool] = {}
    for name in names:
        match = _TWIN_NAME.search(name)
        if (
            match is None
            or match.start() == 0
            or match.end() != len(name)
            or not _RUN_ID.fullmatch(name[: match.start()])
        ):
            continue
        path = directory / name
        try:
            if path.stat().st_mtime < cutoff:
                run_id = name[: match.start()]
                if run_id not in resumable:
                    resumable[run_id] = run_resumable(root, run_id)
                if resumable[run_id] or kept.holds(path):
                    continue
                path.unlink()
                _unlink_receipt(path)
                removed += 1
        except OSError:
            pass
    return removed


def _resume_block(root: Path, run_id: str) -> dict | None:
    """The twin's resume block (``STAGED_RESUME_FIELDS``) from the run's ``run.json`` and its sizing,
    else None when any read fails. Imports are deferred: ``terminal_commit`` imports this module.
    Trap: None omits the block, and a child without it re-runs every pre-stage leg (the re-size the block exists to prevent)."""
    try:
        record = json.loads((Path(record_homes.home_dir(str(root), "warp")) / run_id / "run.json").read_text(encoding="utf-8"))
        sizing_rel = record.get("sizing_rel") if isinstance(record, dict) else None
        if not isinstance(sizing_rel, str) or not sizing_rel.strip():
            return None
        from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing, resolve_arm

        sizing = load_sizing(root, sizing_rel)
        edge = sizing.get("plan")
        plan_rel = edge if isinstance(edge, str) and edge.strip() else None
        estimate = sizing.get("estimate")
        size = estimate.get("tshirt") if isinstance(estimate, dict) else None
        tshirt = size if isinstance(size, str) and size.strip() else None
        block = {"arm": resolve_arm(sizing), "sizing_rel": sizing_rel, "plan_rel": plan_rel, "tshirt": tshirt}
    except Exception:
        return None
    return {key: block[key] for key in _nested.STAGED_RESUME_FIELDS}


_PART_KEY_BUDGET = 8192
_PART_MARGIN = 64


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _part_defaults() -> tuple[Callable[[str], str], int]:
    """``(reader_script, READER_MAX_BYTES)`` of ``reply_sidecar``, imported at call time: that module imports this one."""
    from coordinator_core.ops.dispatch_emit import reply_sidecar

    return reply_sidecar.reader_script, reply_sidecar.READER_MAX_BYTES


def _cut_parts(key_json: str, reader_script: Callable[[str], str], reader_max: int) -> list[tuple[str, bytes]]:
    """``[(part text, its reader script bytes), ...]`` covering ``key_json`` in order, every reader at most ``reader_max``.

    A part text is a JSON string literal of one slice, so ``_verifyReplyText`` accepts it. Trap: each cut is sized by
    its ``reader_script`` bytes, never by raw length; the slice is escaped twice (the literal, then the reader's
    own ``json.dumps``), so a quote-dense slice can quadruple."""
    parts: list[tuple[str, bytes]] = []
    start, total = 0, len(key_json)
    span = reader_max
    while start < total:
        end = min(total, start + span)
        while True:
            text = json.dumps(key_json[start:end], ensure_ascii=True)
            body = reader_script(text).encode("ascii")
            if len(body) <= reader_max:
                break
            if end - start == 1:
                raise ValueError(f"a one-character part reader is {len(body)} bytes, over the {reader_max} cap")
            end = start + max(1, (end - start) * (reader_max - _PART_MARGIN) // len(body) - 1)
        parts.append((text, body))
        span = max(1, (end - start) * (reader_max - _PART_MARGIN) // len(body))
        start = end
    return parts


def _split_manifest(
    raw: bytes,
    render: Callable[[dict], bytes],
    handle: Mapping,
    spill_rel: str,
    max_bytes: int,
    reader_script: Callable[[str], str],
    reader_max: int,
) -> tuple[bytes, dict[str, bytes]] | None:
    """``(twin body, {part rel: reader script bytes})`` with the manifest split per top-level key, else None when no split fits.

    Every key whose JSON exceeds ``_PART_KEY_BUDGET`` leaves the inline text; then, largest first, further keys leave
    until the body fits ``max_bytes``, so many medium keys cannot sum over the cap. A leaving key's canonical JSON is
    cut by ``_cut_parts``. Trap: None means even an all-parts body is over ``max_bytes``; nothing was written."""
    try:
        manifest = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(manifest, dict):
        return None
    key_json = {key: _canon(value) for key, value in manifest.items()}
    by_size = sorted(manifest, key=lambda key: -len(key_json[key]))
    leaving = [key for key in by_size if len(key_json[key]) > _PART_KEY_BUDGET]
    queue = [key for key in by_size if key not in leaving]
    cut: dict[str, list[tuple[str, bytes]]] = {}
    while True:
        for key in leaving:
            if key not in cut:
                cut[key] = _cut_parts(key_json[key], reader_script, reader_max)
        text = _canon({key: manifest[key] for key in manifest if key not in leaving})
        parts_key = {
            key: [
                {"path": _nested.staged_part_rel(hashlib.sha256(t.encode("ascii")).hexdigest()),
                 "sha256": hashlib.sha256(t.encode("ascii")).hexdigest(), "bytes": len(t)}
                for t, _ in cut[key]
            ]
            for key in leaving
        }
        body = render(
            {
                "handle": {"path": handle.get("path"), "sha256": hashlib.sha256(text.encode("ascii")).hexdigest(), "bytes": len(text)},
                "text": text,
                "full_handle": dict(handle),
                _nested.STAGED_SPILL_KEY: spill_rel,
                _nested.STAGED_PARTS_KEY: parts_key,
            }
        )
        if len(body) <= max_bytes:
            readers = {entry["path"]: reader for key in leaving for entry, (_, reader) in zip(parts_key[key], cut[key])}
            return body, readers
        if not queue:
            return None
        leaving.append(queue.pop(0))


_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"')
_PACK_MARKS = "~^|#@$%"
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _base36(n: int) -> str:
    digits = _BASE36[n % 36]
    while n >= 36:
        n //= 36
        digits = _BASE36[n % 36] + digits
    return digits


def _worth_packing(counts: Mapping[str, int], mark_len: int) -> list[str]:
    """The keys of ``counts`` that shrink the twin when tabled, most frequent first.

    A table entry costs ``len + 3`` bytes and each of its ``n`` references ``2 * mark_len + digits``, so an
    entry repeated few times and short loses bytes against leaving it inline."""
    ranked = sorted(((k, n) for k, n in counts.items() if n > 1), key=lambda kn: -kn[1])
    kept: list[str] = []
    digits, ceiling = 1, 36  # len(_base36(rank)): rank < 36 -> 1, < 1296 -> 2, ...
    for rank, (k, n) in enumerate(ranked):
        while rank >= ceiling:
            digits += 1
            ceiling *= 36
        if n * (len(k) - 2 * mark_len - digits) > len(k) + 3:
            kept.append(k)
    return kept


def _dir_prefix(token: str) -> str | None:
    """The interior of a quoted JSON string literal up to and including its last ``/``, else None."""
    cut = token.rfind("/", 1, len(token) - 1)
    return token[1 : cut + 1] if cut > 0 else None


_LAST_PACK: list = []


def _pack_manifest(text: str) -> tuple[str, dict] | None:
    """`_pack_manifest_uncached` with a one-entry memo on ``text``: a stage writes its reply and then
    stages the same manifest again, and packing a thousands-of-rows manifest twice is the cost."""
    if _LAST_PACK and _LAST_PACK[0] == text:
        return _LAST_PACK[1]
    result = _pack_manifest_uncached(text)
    _LAST_PACK[:] = [text, result]
    return result


def _pack_manifest_uncached(text: str) -> tuple[str, dict] | None:
    """``(packed text, {m, t})`` replacing every repeated JSON string literal of ``text``, and the repeated
    directory prefix of every other literal, with a table reference (``STAGED_UNPACK_JS`` inverts it), else
    None when no mark char is free or nothing repeats.

    Lossless: a manifest repeats its write paths across rows, review scope, test scopes and baseline, and
    every row's ``brief_path`` shares one directory, so the whole manifest stays readable in-script at a
    fraction of its size. A table entry is a whole quoted literal or a raw string-interior prefix; the
    unpacker only joins, so either rebuilds the original bytes."""
    mark = next((ch for ch in _PACK_MARKS if ch not in text), None)
    if mark is None:
        return None
    tokens = _JSON_STRING.findall(text)
    counts = Counter(tokens)
    table = _worth_packing(counts, len(mark))
    whole = set(table)
    prefixes: dict[str, int] = {}
    for token, n in counts.items():
        if token not in whole:
            prefix = _dir_prefix(token)
            if prefix is not None:
                prefixes[prefix] = prefixes.get(prefix, 0) + n
    shared = _worth_packing(prefixes, len(mark))
    table += shared
    if not table:
        return None
    index = {t: _base36(i) for i, t in enumerate(table)}
    prefix_index = {p: index[p] for p in shared}
    replacement: dict[str, str] = {}
    for token in counts:
        if token in whole:
            replacement[token] = f"{mark}{index[token]}{mark}"
            continue
        prefix = _dir_prefix(token)
        replacement[token] = (
            f'"{mark}{prefix_index[prefix]}{mark}{token[1 + len(prefix):]}' if prefix in prefix_index else token
        )

    pieces = _JSON_STRING.split(text)
    out = [pieces[0]]
    for token, between in zip(tokens, pieces[1:]):
        out.append(replacement[token])
        out.append(between)
    packed = "".join(out)
    packed, runs = _pack_runs(packed, mark, table)
    return packed, {"m": mark, "t": table + runs}


_RUN_MIN_COUNT = 8


def _pack_runs(packed: str, mark: str, table: list[str]) -> tuple[str, list[str]]:
    """``(text, new table entries)`` with each repeated run of comma-separated items of ``packed`` replaced by one reference.

    The rows of a manifest repeat the same unreferenced skeleton between their unique fields; a run is
    a maximal stretch of items that each occur ``_RUN_MIN_COUNT`` times or more. An entry is the run's
    expansion (its references resolved against ``table``), so the unpacker still only joins."""
    items = packed.split(",")
    counts: dict[str, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    spans: list[tuple[int, int]] = []
    start = None
    for i, item in enumerate(items):
        if counts[item] >= _RUN_MIN_COUNT:
            if start is None:
                start = i
        elif start is not None:
            spans.append((start, i))
            start = None
    if start is not None:
        spans.append((start, len(items)))
    run_counts: dict[str, int] = {}
    for a, b in spans:
        run = ",".join(items[a:b])
        run_counts[run] = run_counts.get(run, 0) + 1
    chosen = _worth_packing(run_counts, len(mark))
    if not chosen:
        return packed, []
    base = len(table)
    index = {run: _base36(base + i) for i, run in enumerate(chosen)}
    out: list[str] = []
    cursor = 0
    for a, b in spans:
        ref = index.get(",".join(items[a:b]))
        if ref is not None:
            out.extend(items[cursor:a])
            out.append(f"{mark}{ref}{mark}")
            cursor = b
    out.extend(items[cursor:])
    return ",".join(out), [_expand(run, mark, table) for run in chosen]


def _expand(text: str, mark: str, table: list[str]) -> str:
    """``text`` with each ``mark``-delimited reference replaced by its ``table`` entry, as ``STAGED_UNPACK_JS`` does."""
    parts = text.split(mark)
    for i in range(1, len(parts), 2):
        parts[i] = table[int(parts[i], 36)]
    return "".join(parts)


def _land(target: Path, body: bytes, refuse: Callable[[str], Exception], label: str) -> None:
    """Write ``body`` to ``target`` atomically and verify it; no write when already identical."""
    try:
        if target.read_bytes() == body:
            return
    except OSError:
        pass
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(body)
        os.replace(tmp, target)
        if target.read_bytes() != body:
            raise OSError("file on disk differs from the body written")
    except OSError as exc:
        raise refuse(f"staged twin write failed: {label!r}: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)


_KEEP_SHAS = 3
_SHA_IN_NAME = re.compile(r"\.staged-([0-9a-f]{64})\.")


def _prune_run(root: Path, run_id: str, keep_sha: str) -> None:
    """Unlink this run's twins and spills except those of ``keep_sha`` and the newest ``_KEEP_SHAS - 1`` other
    engine-staged shas (a twin carrying its fire receipt); a receiptless twin is never kept. A
    ``run_resumable`` run keeps every receipted sha instead of the newest ``_KEEP_SHAS - 1``.

    Failures are ignored. Exact-name match, this run only. Trap: a refire names the twin of the manifest
    it was handed, so a revise that restages mid-recompose must leave that earlier twin on disk; the
    bound keeps the token-bearing file count finite."""
    directory = root / _RUN_DIR_ROOT
    try:
        names = os.listdir(directory)
    except OSError:
        return
    newest: dict[str, int] = {}
    members: dict[str, list[str]] = {}
    for name in names:
        rest = name[len(run_id):]
        match = _SHA_IN_NAME.match(rest) if name.startswith(run_id) and _TWIN_NAME.fullmatch(rest) else None
        if match is None:
            continue
        sha = match.group(1)
        members.setdefault(sha, []).append(name)
        try:
            newest[sha] = max(newest.get(sha, 0), (directory / name).stat().st_mtime_ns)
        except OSError:
            pass
    staged = [
        sha
        for sha, files in members.items()
        if sha != keep_sha and any((directory / f"{n}.emitted.json").exists() for n in files if n.endswith(".workflow.mjs"))
    ]
    kept = set(staged if run_resumable(root, run_id) else sorted(staged, key=lambda sha: newest.get(sha, 0), reverse=True)[: _KEEP_SHAS - 1])
    for sha in members:
        if sha == keep_sha or sha in kept:
            continue
        for name in members[sha]:
            try:
                (directory / name).unlink()
                _unlink_receipt(directory / name)
            except OSError:
                pass


def _slot_lines(lines: list[str]) -> list[int]:
    return [i for i, line in enumerate(lines) if line.rstrip("\r\n") == _nested.STAGED_INLINE_SLOT]


def _drop_planning_regions(lines: list[str]) -> list[str]:
    """trap: an unpaired, nested or stray region marker returns ``lines`` whole, never half-removed text."""
    out: list[str] = []
    open_at = False
    for line in lines:
        mark = line.strip()
        if mark == _nested.PLANNING_REGION_OPEN:
            if open_at:
                return lines
            open_at = True
        elif mark == _nested.PLANNING_REGION_CLOSE:
            if not open_at:
                return lines
            open_at = False
        elif not open_at:
            out.append(line)
    return lines if open_at else out


def ensure_twin(
    root: Path,
    sidecar_rel: str,
    raw: bytes,
    handle: Mapping,
    *,
    max_bytes: int,
    refuse: Callable[[str], Exception],
    refuse_over_cap: Callable[[str], Exception] | None = None,
    source_receipt: dict | None = None,
    reader_script: Callable[[str], str] | None = None,
    reader_max_bytes: int | None = None,
) -> str | None:
    """Leave the staged twin for a launcher child's manifest; return its repo-relative path when the
    twin on disk now holds the body, else None (any other sidecar, a standalone run: no script or no slot).

    ``refuse`` builds the exception raised when the twin cannot be left on disk (unreadable script, several
    slots, uncontained target, write OSError; message starts ``staged twin write failed``);
    ``refuse_over_cap`` (default ``refuse``) builds the one raised when the twin still exceeds ``max_bytes``
    after slimming; both are passed in so this module never imports ``reply_sidecar``.
    A body over ``max_bytes`` is first packed (repeated JSON strings become table references the twin rebuilds
    losslessly, ``STAGED_UNPACK_JS``); only if still over is it split per top-level key (``_split_manifest``): the
    keys that leave the inline text become sha-named part readers under ``STAGED_PART_ROOT`` (cut with
    ``reader_script`` under ``reader_max_bytes``, both defaulting to ``reply_sidecar``'s), listed in the twin under
    ``STAGED_PARTS_KEY``, and a spill file beside the twin keeps the full manifest.
    No write when the twin on disk is already identical. The run's escrowed token (if live) is inlined
    as ``runToken`` into the twin only.

    An absent run script is recomposed from the run's kept records (``halt_resume_build.recompose_script``)
    and staged from; it is refused only when that recompose is impossible, naming a fresh ask as the remedy.
    Trap: None means "not a run manifest", "script without an inline slot" or "that recompose is the caller"
    (recomposing again would nest without end; the call after it finishes stages the twin), never a missing script.
    """
    run_id = manifest_run_id(sidecar_rel)
    if run_id is None:
        return None
    sha = handle.get("sha256")
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return None
    script = Path(root) / _RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    try:
        lines = script.read_bytes().decode("utf-8").splitlines(keepends=True)
    except FileNotFoundError as exc:
        from coordinator_core.ops.dispatch_emit.halt_resume_build import building, recompose_script, retry_notice

        if building(root, run_id):
            return None
        text, why = recompose_script(Path(root), run_id)
        if text is None:
            if notice := retry_notice(why):
                raise refuse(f"staged twin for {run_id}: {notice}") from exc
            raise refuse(
                f"staged twin write failed: run script {script.name!r} is absent and cannot be recomposed ({why}); "
                f"a re-arm of this run cannot stage: start a fresh engine-ask on the run's sizing, "
                f"carrying the rows of {_WARP_HOME_REL}/{run_id}/requirements.md"
            ) from exc
        lines = text.splitlines(keepends=True)
    except (OSError, UnicodeDecodeError) as exc:
        raise refuse(f"staged twin write failed: run script {script.name!r} is unreadable: {exc}") from exc
    slots = _slot_lines(lines)
    if not slots:
        return None
    if len(slots) != 1:
        raise refuse(f"staged twin write failed: run script {script.name!r} has {len(slots)} inline slots, not one")
    extras: dict = {}
    resume = _resume_block(Path(root), run_id)
    if resume is not None:
        extras[_nested.STAGED_RESUME_KEY] = resume
        if isinstance(resume.get("arm"), str):
            pruned = _drop_planning_regions(lines)
            pruned_slots = _slot_lines(pruned)
            if len(pruned_slots) == 1:
                lines, slots = pruned, pruned_slots
    token = _run_token.escrowed(Path(root), run_id)
    if token is not None:
        extras["runToken"] = token
    over_cap = refuse_over_cap or refuse

    def render(payload: dict, packed: bool = False) -> bytes:
        inline = json.dumps({**payload, **extras}, ensure_ascii=True)
        out = list(lines)
        ending = out[slots[0]][len(_nested.STAGED_INLINE_SLOT):]
        if packed:
            out[slots[0]] = f"{_nested.STAGED_UNPACK_JS}\nconst _STAGED_INLINE = _unpackStaged({inline});{ending}"
        else:
            out[slots[0]] = f"const _STAGED_INLINE = {inline};{ending}"
        return "".join(out).encode("utf-8")

    twin_rel = _nested.staged_twin_rel(run_id, sha)
    target = _path_guard.contained_path(Path(root) / twin_rel, [Path(root) / _RUN_DIR_ROOT])
    if target is None:
        raise refuse(f"staged twin write failed: {twin_rel!r} is outside {_RUN_DIR_ROOT}/")
    body = render({"handle": dict(handle), "text": raw.decode("ascii")})
    spill_target = None
    part_files: dict[Path, bytes] = {}
    if len(body) > max_bytes:
        packed = _pack_manifest(raw.decode("ascii"))
        if packed is not None:
            packed_text, table = packed
            body = render({"handle": dict(handle), "text": packed_text, _nested.STAGED_PACK_KEY: table}, packed=True)
    if len(body) > max_bytes:
        spill_rel = _nested.staged_spill_rel(run_id, sha)
        spill_target = _path_guard.contained_path(Path(root) / spill_rel, [Path(root) / _RUN_DIR_ROOT])
        if spill_target is None:
            raise refuse(f"staged twin write failed: spill {spill_rel!r} is outside {_RUN_DIR_ROOT}/")
        script_of, reader_max = (reader_script, reader_max_bytes) if reader_script and reader_max_bytes else _part_defaults()
        split = _split_manifest(raw, render, handle, spill_rel, max_bytes, script_of, reader_max)
        if split is None:
            spill_target = None
        else:
            body, readers = split
            part_roots = [Path(root) / _nested.STAGED_PART_ROOT]
            for part_rel, reader_body in readers.items():
                part_target = _path_guard.contained_path(Path(root) / part_rel, part_roots)
                if part_target is None:
                    raise refuse(f"staged twin write failed: part {part_rel!r} is outside {_nested.STAGED_PART_ROOT}/")
                part_files[part_target] = reader_body
    if len(body) > max_bytes:
        raise over_cap(f"{_nested.STAGED_TWIN_OVER_CAP_HEAD}: twin is {len(body)} bytes, over the {max_bytes}-byte cap")
    for part_target, reader_body in part_files.items():
        _land(part_target, reader_body, refuse, f"part {part_target.name}")
    if spill_target is not None:
        _land(spill_target, raw, refuse, f"spill {spill_target.name}")
    _land(target, body, refuse, twin_rel)
    _prune_run(Path(root), run_id, sha)
    _leave_receipt(target)
    if source_receipt is not None:
        source_receipt["twin_sha256"] = hashlib.sha256(body).hexdigest()
    return Path(twin_rel).as_posix()
