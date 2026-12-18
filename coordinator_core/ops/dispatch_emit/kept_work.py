"""Kept work: the finished product and reviewed plan a halted run leaves, fingerprinted for a refire.

Invariant: ``kept.json`` lives in the run record dir beside ``notes.jsonl``. A kept chunk or plan
gate is honoured only while every recorded fingerprint still equals the bytes on disk. Stdlib only;
spawns no process.

Invariant: ``post_checkpoint`` holds hunks no kept chunk records, including a path a peer co-declares
whose chunk was not kept, so no reader may treat its keys as row ids.

Invariant: one hash mode. Every fingerprint in ``kept.json`` is a RAW-bytes ``blob_sha``; a committed
blob is the checkin-filtered form (CRLF folded to LF under ``core.autocrlf``). The two domains cross
only through ``checkin_form`` and ``matches_committed``, never by comparing a raw sha to a committed one.
Trap: these in-process consumers never lift the committed side to raw; that needs a ``--filters``
spawn, and the only sanctioned lift is doctor_kept_blobs's one batched spawn per repo, off the hot path.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Optional, Sequence

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import row_returns, run_dir_stat_cache
from coordinator_core.session.declared_writes import declare_write

FINGERPRINT_CACHE_NAMESPACE = "kept-fingerprint"
KEPT_PARSE_CACHE_NAMESPACE = "kept-parse"
KEPT_FILE = "kept.json"
HALT_RECORD_ONLY = "halt-record-only"
POST_CHECKPOINT_KEY = "post_checkpoint"


def blob_sha(data: bytes) -> str:
    """Git's blob id: sha1 over ``blob <len>\\0`` plus the bytes."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def fingerprint(root: Path, rel: str) -> Optional[str]:
    """``blob_sha`` of ``root/rel`` read in binary mode, or None when absent or unreadable.

    Reused while the file's (mtime_ns, size) is unchanged (``run_dir_stat_cache``); only the raw-bytes
    hash is cached, so ``matches_committed`` still reads bytes when it needs them."""
    try:
        return run_dir_stat_cache.cached(
            FINGERPRINT_CACHE_NAMESPACE, Path(root) / rel, lambda p: blob_sha(Path(p).read_bytes())
        )
    except OSError:
        return None


_SHA40 = re.compile(r"[0-9a-f]{40}")


def checkin_form(root: Path, rel: str, data: bytes) -> Optional[bytes]:
    """The bytes ``git add`` would hash for ``data`` at ``rel`` (``git.commit._checkin_bytes``), or
    None when that conversion is refused (``FilterUnsupported``)."""
    from coordinator_core.git import checkin_attrs
    from coordinator_core.git.commit import FilterUnsupported, _checkin_bytes
    from coordinator_core.git.content_hash import _repo_autocrlf_true

    try:
        return _checkin_bytes(Path(root), rel, data)
    except FilterUnsupported:
        # No attribute and core.autocrlf off: git stores CR bytes verbatim, so the raw bytes are the form.
        if checkin_attrs.checkin_disposition(Path(root), rel) == checkin_attrs.UNSET and not _repo_autocrlf_true(Path(root)):
            return data
        return None


def matches_committed(root: Path, rel: str, raw_sha: object, committed_sha: object) -> bool:
    """True when the raw kept fingerprint ``raw_sha`` is the same content as the committed blob
    ``committed_sha`` once converted to checkin form. The raw bytes come from the object store, else
    from the worktree file when it still fingerprints to ``raw_sha``. False when the bytes are
    unavailable, the conversion is refused, or either sha is not a str. Zero spawns."""
    if not isinstance(raw_sha, str) or not isinstance(committed_sha, str):
        return False
    if raw_sha == committed_sha:
        return True
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    data: Optional[bytes] = None
    if _SHA40.fullmatch(raw_sha):
        try:
            obj = read_object(resolve_git_common_dir(root), raw_sha)
        except (OSError, ValueError):
            obj = None
        if obj is not None and obj[0] == "blob":
            data = obj[1]
    if data is None and fingerprint(root, rel) == raw_sha:
        try:
            data = (Path(root) / rel).read_bytes()
        except OSError:
            return False
    if data is None:
        return False
    form = checkin_form(root, rel, data)
    return form is not None and blob_sha(form) == committed_sha


def held_paths(root: Path, rels: Iterable[str], own_run_id: Optional[str] = None) -> dict[str, str]:
    """``{rel: run_id}`` for each normalised ``rel`` listed in ``kept.json`` (``chunks[*].paths`` or
    ``post_checkpoint``) of a still-halted run, i.e. one in the withheld index and not superseded
    (``halted_hold_release.supersession_reason``). Trap: ``withheld_by_path``
    maps a path two runs hold to the lexically last run only, so the run set is that map's values plus
    every indexed run file. A run on `own_run_id`'s `resumed_from` chain is its own dead predecessor and holds
    nothing against it. Spawn-free; an unreadable index or record contributes nothing."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_hold_release, halted_withheld_index

    wanted = {k for k in (_norm(r) for r in rels) if k is not None}
    if not wanted:
        return {}
    try:
        run_ids = set(halted_withheld_index.withheld_by_path(root).values())
        run_ids.update(halted_withheld_index.run_ids(root))
    except OSError:
        return {}
    out: dict[str, str] = {}
    heads: Optional[dict] = None
    with halted_hold_release.release_scope():
        run_ids -= halted_hold_release._lineage(root, own_run_id) if own_run_id else frozenset()
        for run_id in sorted(run_ids):
            if (
                halted_hold_release.supersession_reason(root, run_id) is not None
                or halted_hold_release.stale_release(root, run_id) is not None
            ):
                continue
            try:
                prints = kept_fingerprints(run_dir_stat_cache.record_dir(root, run_id))
            except (OSError, ValueError):
                continue
            for rel in wanted.intersection(prints):
                if rel in out:
                    continue
                if heads is None:
                    heads = _head_blob_shas(root, wanted)
                if _pin_is_stale(root, rel, prints[rel], heads.get(rel)):
                    continue
                out[rel] = run_id
    return out


def _head_blob_shas(root: Path, rels: Iterable[str]) -> dict[str, str]:
    """``{rel: HEAD blob sha}`` for the paths HEAD tracks; empty when HEAD is unreadable. Spawn-free."""
    from coordinator_core.git.git_state import head_blobs

    try:
        return {rel: sha for rel, (_mode, sha) in head_blobs(root, sorted(rels)).items()}
    except Exception:
        return {}


def _pin_is_stale(root: Path, rel: str, pins: frozenset, head_sha: Optional[str]) -> bool:
    """True only when the path's working bytes and HEAD blob are both readable and no pin equals either
    (CRLF-safe for HEAD). Fail-closed: any unreadable side keeps the hold."""
    if head_sha is None:
        return False
    working = fingerprint(root, rel)
    if working is None or working in pins:
        return False
    return not any(matches_committed(root, rel, pin, head_sha) for pin in pins)


def kept_chunks(
    root: Path,
    owner: Mapping[str, str],
    withheld: Mapping[str, str],
    baseline: Optional[Mapping[str, Optional[str]]] = None,
    returns: Optional[Mapping[str, str]] = None,
    finished: Iterable[str] = (),
) -> dict:
    """``{chunk: {"paths": {rel: fingerprint}}}`` for each chunk all of whose withheld paths carry
    ``halt-record-only``; ``owner`` maps path to chunk, ``withheld`` maps path to reason.
    With ``baseline``, a chunk any of whose paths still equals it (this run never wrote it) is not kept.
    A ``finished`` chunk with a persisted return (``returns``: row to sha256) is kept with
    ``"return": sha256`` and the fingerprints of its own halt-record-only withheld paths the run wrote;
    with none it is ``{"paths": {}, "return": sha256}``."""
    unwritten: set[str] = set()
    if baseline:
        # Deferred: write_baseline imports this module's `fingerprint`.
        from coordinator_core.ops.dispatch_emit.write_baseline import unwritten as _unwritten

        unwritten = set(_unwritten(root, baseline, withheld))
    by_chunk: dict[str, dict[str, str]] = {}
    for path, reason in withheld.items():
        chunk = owner.get(path)
        if chunk:
            by_chunk.setdefault(chunk, {})[path] = reason
    out: dict[str, dict] = {}
    for chunk, paths in by_chunk.items():
        if all(r == HALT_RECORD_ONLY for r in paths.values()) and not unwritten.intersection(paths):
            prints = {p: fingerprint(root, p) for p in paths}
            if all(v is not None for v in prints.values()):
                out[chunk] = {"paths": prints}
    for chunk in finished:
        if chunk not in (returns or {}):
            continue
        if chunk in out:
            out[chunk]["return"] = returns[chunk]
            continue
        own = {
            p: fingerprint(root, p)
            for p, reason in by_chunk.get(chunk, {}).items()
            if reason == HALT_RECORD_ONLY and p not in unwritten
        }
        out[chunk] = {"paths": {p: v for p, v in own.items() if v is not None}, "return": returns[chunk]}
    return out


def _pulled(blitz: object, plan: str) -> Optional[dict]:
    if not isinstance(blitz, Mapping):
        return None
    regate = blitz.get("regate")
    for holder in (regate, blitz):
        pulled = holder.get("pulled") if isinstance(holder, Mapping) else None
        if isinstance(pulled, list):
            for entry in pulled:
                if isinstance(entry, Mapping) and entry.get("planPath") == plan:
                    return dict(entry)
    return None


def plan_gate(halted: Mapping, root: Path) -> Optional[dict]:
    """``{plan, plan_sha256, reviews, coverage, plan_scope}`` for a refusal halt whose blitz pulled ``plan``;
    else None. ``plan_scope`` is ``plan_delta.scope_projection`` of the plan, None when unparsable."""
    if halted.get("halted") != "refusal":
        return None
    plan = halted.get("plan")
    if not isinstance(plan, str) or not plan:
        return None
    entry = _pulled(halted.get("blitz"), plan)
    if entry is None:
        return None
    try:
        raw = (Path(root) / plan).read_bytes()
    except OSError:
        return None
    # Deferred: plan_delta imports spine_read, which this module's callers do not otherwise load.
    from coordinator_core.ops.dispatch_emit.plan_delta import scope_projection

    try:
        scope = scope_projection(raw.decode("utf-8"))
    except UnicodeDecodeError:
        scope = None
    return {
        "plan": plan,
        "plan_sha256": hashlib.sha256(raw).hexdigest(),
        "reviews": entry.get("reviews"),
        "coverage": entry.get("coverage"),
        "plan_scope": scope,
    }


def _norm(rel: object) -> Optional[str]:
    """POSIX-normalised repo-relative path, or None for an empty, absolute, drive-lettered or ``..`` path."""
    if not isinstance(rel, str):
        return None
    p = rel.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    parts = PurePosixPath(p).parts
    if not p or p.startswith("/") or (len(p) > 1 and p[1] == ":") or ".." in parts:
        return None
    return "/".join(parts)


def post_checkpoint_hunks(
    root: Path,
    candidates: Iterable[str],
    *,
    landed: Iterable[str],
    recorded: Iterable[str],
    baseline: Optional[Mapping[str, Optional[str]]] = None,
) -> dict:
    """``{rel: fingerprint}`` for each candidate the run wrote after its last checkpoint: contained in
    the worktree, outside ``scratch/``, in neither ``landed`` nor ``recorded``, present, and (with
    ``baseline``) not still equal to it. Declared order, deduped."""
    skip = {_norm(p) for p in landed} | {_norm(p) for p in recorded}
    cands: list[str] = []
    for raw in candidates:
        rel = _norm(raw)
        if rel is None or rel in cands or rel in skip or rel == "scratch" or rel.startswith("scratch/"):
            continue
        cands.append(rel)
    if baseline and cands:
        # Deferred: write_baseline imports this module's `fingerprint`.
        from coordinator_core.ops.dispatch_emit.write_baseline import unwritten as _unwritten

        stale = set(_unwritten(root, baseline, cands))
        cands = [p for p in cands if p not in stale]
    base = Path(root).resolve()
    out: dict[str, str] = {}
    for rel in cands:
        try:
            (base / rel).resolve().relative_to(base)
        except (OSError, ValueError):
            continue
        print_ = fingerprint(root, rel)
        if print_ is not None:
            out[rel] = print_
    return out


def kept_post_checkpoint(root: Path, record_dir: Path) -> tuple[dict, list]:
    """``(holding, drifted)``: recorded ``post_checkpoint`` paths whose bytes still equal their blob,
    and the sorted rest (absent or other bytes)."""
    holding: dict[str, str] = {}
    drifted: list[str] = []
    for rel, want in read(record_dir)[POST_CHECKPOINT_KEY].items():
        if fingerprint(root, rel) == want:
            holding[rel] = want
        else:
            drifted.append(rel)
    return holding, sorted(drifted)


class WideningEvidenceError(ValueError):
    """The widening ledger exists but cannot establish checkpoint ownership."""


def _checkpoint_widens(record_dir: Path) -> set[str]:
    from coordinator_core.ops.dispatch_emit import in_run_widen

    ledger = record_dir / in_run_widen.WIDEN_RECORD_NAME
    try:
        lines = ledger.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeError) as exc:
        raise WideningEvidenceError(str(ledger)) from exc

    rows: dict[str, set[str]] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError as exc:
            raise WideningEvidenceError(str(ledger)) from exc
        if isinstance(entry, dict):
            row = entry.get("row")
            path = _norm(entry.get("path"))
            unwiden = entry.get("unwiden")
            if isinstance(unwiden, str) and unwiden.strip() and "row" not in entry and "path" not in entry:
                rows.pop(unwiden, None)
                continue
            if isinstance(row, str) and row.strip() and path and "unwiden" not in entry:
                rows.setdefault(row, set()).add(path)
                continue
        raise WideningEvidenceError(str(ledger))
    return set().union(*rows.values())


def manifest_paths(record_dirs: Iterable[Path]) -> Optional[set[str]]:
    """Return complete checkpoint write scope (row writes, write baseline, accepted widening), or None
    for an unknown manifest. ``review_declared_paths`` is validated and never counted: review inventory
    grants no write ownership. Raise on damaged widens."""
    out: set[str] = set()
    for rdir in record_dirs:
        widened = _checkpoint_widens(Path(rdir))
        try:
            doc = json.loads((Path(rdir) / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        rows = doc.get("rows", [])
        declared = doc.get("review_declared_paths", [])
        base = doc.get("write_baseline", {})
        if not isinstance(rows, list) or not isinstance(declared, list) or not isinstance(base, Mapping):
            return None
        if any(
            not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"]
            or not isinstance(row.get("writes"), list)
            for row in rows
        ):
            return None
        if any(value is not None and (not isinstance(value, str) or not _SHA40.fullmatch(value))
               for value in base.values()):
            return None
        if any(not _norm(path) for path in declared):
            return None
        from coordinator_core.ops.dispatch_emit import in_run_widen

        live = in_run_widen.live_manifest_rows(rdir, rows)
        raw = [path for row in live for path in row["writes"]]
        if len(live) != len(rows):
            kept = {_norm(p) for p in (*raw, *widened)}
            dead = {_norm(p) for row in rows if row not in live for p in row["writes"]}
            raw.extend(p for p in base if _norm(p) in kept or _norm(p) not in dead)
        else:
            raw.extend(base)
        raw.extend(widened)
        if not raw:
            return None
        for path in raw:
            normalized = _norm(path)
            if not normalized:
                return None
            out.add(normalized)
    return out or None


_REPIN_AUDIT = re.compile(
    r"Stage refused changed kept paths\. Owned plan ([0-9a-f]{10,40}) to ([0-9a-f]{10,40}) "
    r"differs solely by audited R5 register_claims\.pins repin\.(?:\s|$)"
)
_REGISTER_PIN = re.compile(r"sha256:[0-9a-f]{64}")


def _repin_halt_context(root: Path, plan: str, record_dir: Path) -> Optional[tuple[str, float]]:
    """Return ``(sizing, halted_at)`` when the run's halt marker recorded the plan.repin_register remedy
    for ``plan`` with a clear premise, else None."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run
    from coordinator_core.ops.plan_repin_register import _premise_clear

    marker = halted_run.read_strict(record_dir) or {}
    action = marker.get("next_action")
    if marker.get("status") != "halted" or marker.get("halted") != "refusal" or not isinstance(action, dict):
        return None
    resume, remedy = action.get("resume"), action.get("input")
    if not isinstance(resume, dict) or not isinstance(remedy, dict):
        return None
    if resume.get("run_id") != record_dir.name or resume.get("halted") != "refusal":
        return None
    stage = resume.get("stage")
    if not isinstance(stage, dict) or not isinstance(stage.get("post_checkpoint"), list):
        return None
    if plan not in stage["post_checkpoint"]:
        return None
    params = remedy.get("params")
    if remedy.get("kind") != "repin" or remedy.get("op") != "plan.repin_register" or not isinstance(params, dict):
        return None
    if _norm(params.get("plan")) != plan or _premise_clear(params.get("premise_check"), root) is not None:
        return None
    sizing = _norm(resume.get("sizing"))
    if not sizing or (marker.get("sizing_rel") and _norm(marker["sizing_rel"]) != sizing):
        return None
    if "halt_id" not in marker:
        from datetime import datetime

        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

        stage_record = halt_resume_record.bounded_json_object(record_dir / RUN_STAGE_FILE) or {}
        at = stage_record.get("last_activity_at")
        if stage_record.get("stage") != "halted" or not isinstance(at, str):
            return None
        try:
            halted_at = datetime.fromisoformat(at)
        except ValueError:
            return None
        return (sizing, halted_at.timestamp()) if halted_at.tzinfo is not None else None
    halt_id = marker.get("halt_id")
    if not isinstance(halt_id, str) or not halt_id:
        return None
    try:
        from coordinator_core.ops.dispatch_emit.halt_resume_record import ledger_key, read_halt_ledger
    except ImportError:
        return None
    key = ledger_key(marker.get("deliverable_id"), marker.get("sizing_rel"), record_dir.name)
    events = [
        entry for entry in read_halt_ledger(root, key)
        if entry.get("halt_id") == halt_id and entry.get("run_id") == record_dir.name
    ]
    if len(events) != 1 or type(events[0].get("at")) not in (int, float):
        return None
    return sizing, events[0]["at"]


def _repin_audit_matches(record_dir: Path, recorded: str, current: str, halt_at: float) -> bool:
    """True when exactly one post-halt note names ``recorded`` and ``current`` as the repin's two blobs."""
    from datetime import datetime

    from coordinator_core.ops.dispatch_emit import run_notes

    candidates = []
    for entry in run_notes.live(run_notes.entries(record_dir / "notes.jsonl", record_dir.name)):
        match = _REPIN_AUDIT.match(entry["note"])
        if match is None or not recorded.startswith(match[1]):
            continue
        try:
            at = datetime.fromisoformat(entry["at"])
        except ValueError:
            continue
        if at.tzinfo is not None and at.timestamp() >= halt_at:
            candidates.append(match[2])
    return len(candidates) == 1 and current.startswith(candidates[0])


def audited_register_repin(root: Path, plan: str, record_dir: Path, recorded: str) -> bool:
    """Prove that the current owned plan is the audited R5-only replay of its checkpoint blob."""
    import yaml

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.plan_repin_register import _frontmatter
    from coordinator_core.session import record_homes

    if not _SHA40.fullmatch(recorded):
        return False
    plan_path = contained_path(root / plan, [root / "docs" / "plans"])
    if plan_path is None:
        return False
    try:
        context = _repin_halt_context(root, plan, record_dir)
        if context is None:
            return False
        sizing_rel, halt_at = context
        current = plan_path.read_bytes()
        if not _repin_audit_matches(record_dir, recorded, blob_sha(current), halt_at):
            return False
        obj = read_object(resolve_git_common_dir(root), recorded)
        if obj is None or obj[0] != "blob":
            return False
        original = obj[1].decode("utf-8")
        old_text = original.replace("\r\n", "\n").replace("\r", "\n")
        old_fm = _frontmatter(old_text) or ""
        if _norm(rr.plan_claims(old_fm)[0]) != sizing_rel:
            return False
        sizing = contained_path(root / sizing_rel, [Path(record_homes.home_dir(str(root), "sizings"))])
        register = rr.read_register(sizing.read_text(encoding="utf-8")) if sizing is not None else None
        if register is None or rr.duplicate_row_ids(register.rows):
            return False
        expected, changed = rr.repin_plan_text(old_text, register)
        old_pins = rr.plan_pins(old_fm)
        new_pins = rr.plan_pins(_frontmatter(expected) or "")
        if (
            len(changed) != 1
            or changed[0]["id"] != "R5"
            or not _REGISTER_PIN.fullmatch(old_pins.get("R5", ""))
            or new_pins != {**old_pins, "R5": changed[0]["current"]}
        ):
            return False
        if "\r\n" in original:
            expected = expected.replace("\n", "\r\n")
        return expected.encode("utf-8") == current
    except (OSError, ValueError, yaml.YAMLError):
        return False


def shared_drift(
    root: Path,
    drifted: Iterable[str],
    run_id: str,
    kin: Iterable[str] = (),
    *,
    checkpoint_writes: Optional[set[str]] = None,
) -> dict[str, str]:
    """Return ``{rel: owner_run}``: the live owner of each drifted path or, outside known
    ``checkpoint_writes``, its sole halted peer.

    Exclude ``run_id`` and resumed runs in ``kin``. A kept peer record supplies attribution
    without granting that peer live ownership. Spawn-free.
    """
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    own = {run_id, *kin}
    out: dict[str, str] = {}
    for rel in drifted:
        key = _norm(rel)
        if key is None:
            continue
        try:
            owner = co_tenant_owner.owner_of(root, key, exclude_run_id=run_id).get("run_id")
            if owner in own or not owner:
                if checkpoint_writes is not None and key in checkpoint_writes:
                    continue
                peers = [
                    rid for rid in co_tenant_owner.peer_hunk_runs(root, key, exclude_run_id=run_id)
                    if rid not in own
                ]
                owner = peers[0] if len(peers) == 1 else None
        except (OSError, ValueError):
            continue
        if owner and owner not in own:
            out[rel] = owner
    return out


def kept_fingerprints(record_dir: Path) -> dict[str, frozenset]:
    """Per normalised path, the union of every ``chunks[*].paths`` blob and every ``post_checkpoint`` blob.

    Reused while ``kept.json``'s (mtime_ns, size) is unchanged (``run_dir_stat_cache``); an absent file
    is the empty answer, uncached."""
    return dict(
        run_dir_stat_cache.cached(
            KEPT_PARSE_CACHE_NAMESPACE, Path(record_dir) / KEPT_FILE, lambda p: _kept_fingerprints_uncached(Path(p).parent)
        )
    )


def _kept_fingerprints_uncached(record_dir: Path) -> dict[str, frozenset]:
    return fingerprints_of(read(record_dir))


def fingerprints_of(data: Mapping) -> dict[str, frozenset]:
    """`kept_fingerprints` over an already-read `read()` result: a caller holding the parsed record skips a second read of it."""
    out: dict[str, set] = {}
    for entry in data["chunks"].values():
        paths = entry.get("paths") if isinstance(entry, Mapping) else None
        if isinstance(paths, Mapping):
            for rel, blob in paths.items():
                key = _norm(rel)
                if key is not None and isinstance(blob, str):
                    out.setdefault(key, set()).add(blob)
    for rel, blob in data[POST_CHECKPOINT_KEY].items():
        key = _norm(rel)
        if key is not None:
            out.setdefault(key, set()).add(blob)
    return {k: frozenset(v) for k, v in out.items()}


def write(
    record_dir: Path,
    chunks: Mapping,
    plan_gate: Optional[Mapping],
    post_checkpoint: Optional[Mapping] = None,
) -> Optional[Path]:
    """Write ``kept.json`` (UTF-8, LF, sorted keys) when any part is non-empty; return its path or None.
    ``post_checkpoint`` is written only when non-empty."""
    if not chunks and not plan_gate and not post_checkpoint:
        return None
    path = Path(record_dir) / KEPT_FILE
    doc: dict = {"chunks": dict(chunks), "plan_gate": plan_gate or None}
    if post_checkpoint:
        doc[POST_CHECKPOINT_KEY] = dict(post_checkpoint)
    body = json.dumps(doc, sort_keys=True, indent=2)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body + "\n")
    except OSError:
        return None
    declare_write(path)
    invalidate_read(path)
    return path


def invalidate_read(path: Path) -> None:
    """Drop the open call scope's cached read of `path`; every `kept.json` writer calls it."""
    call_io_scope.invalidate(path=path)


def read(record_dir: Path) -> dict:
    """``{"chunks": {...}, "plan_gate": {...} | None, "post_checkpoint": {rel: blob}}``; empty parts
    when absent or malformed, non-str post_checkpoint entries dropped. Never raises."""
    empty: dict = {"chunks": {}, "plan_gate": None, POST_CHECKPOINT_KEY: {}}
    try:
        raw = call_io_scope.read_bytes(Path(record_dir) / KEPT_FILE)  # one read per record per call scope
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError):
        return empty
    if data is None:
        return empty
    if not isinstance(data, dict):
        return empty
    chunks = data.get("chunks")
    gate = data.get("plan_gate")
    post = data.get(POST_CHECKPOINT_KEY)
    return {
        "chunks": chunks if isinstance(chunks, dict) else {},
        "plan_gate": gate if isinstance(gate, dict) else None,
        POST_CHECKPOINT_KEY: (
            {k: v for k, v in post.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(post, dict)
            else {}
        ),
    }


_PLAN_ROWS: dict = {}


def _manifest_writes(record_dir: Path, row_id: str) -> Optional[list]:
    """The normalised ``writes`` the run's own ``manifest.json`` stages for ``row_id``; None when unreadable or absent."""
    try:
        rows = json.loads((Path(record_dir) / "manifest.json").read_text(encoding="utf-8")).get("rows")
    except (OSError, ValueError, AttributeError):
        return None
    for r in rows if isinstance(rows, list) else ():
        if isinstance(r, dict) and r.get("id") == row_id and isinstance(r.get("writes"), list):
            return [k for k in (_norm(w) for w in r["writes"]) if k is not None]
    return None


def manifest_write_scope(record_dir: Path, row_id: str) -> Optional[tuple]:
    """``(writes, writes_under)``, each normalised, from the run's ``manifest.json`` row ``row_id``; None when
    the manifest or row is absent or the row declares neither list. A ``writes_under`` entry that
    normalises to the repo root is dropped."""
    try:
        rows = json.loads((Path(record_dir) / "manifest.json").read_text(encoding="utf-8")).get("rows")
    except (OSError, ValueError, AttributeError):
        return None
    for r in rows if isinstance(rows, list) else ():
        if not (isinstance(r, dict) and r.get("id") == row_id):
            continue
        w, u = r.get("writes"), r.get("writes_under")
        if not (isinstance(w, list) or isinstance(u, list)):
            return None
        writes = [k for k in (_norm(x) for x in (w if isinstance(w, list) else ())) if k is not None]
        under = [k for k in (_norm(x) for x in (u if isinstance(u, list) else ())) if k]
        return writes, under
    return None


def declared_writes(record_dir: Path, root: Path, row_id: str) -> Optional[list]:
    """The row's declared ``writes``: the halted run's plan spine, else its own ``manifest.json``
    (a halt marker that names no plan); None when neither names the row."""
    plan = _plan_writes(record_dir, root, row_id)
    return plan if plan is not None else _manifest_writes(record_dir, row_id)


def _plan_writes(record_dir: Path, root: Path, row_id: str) -> Optional[list]:
    """The normalised ``writes`` the halted run's plan declares for ``row_id``, or None when the
    marker names no plan, the plan or its spine is unreadable, or the row is absent. One marker read
    and one spine parse per plan file version (memoised on mtime and size); no spawn."""
    try:
        marker = json.loads((Path(record_dir) / "halted.json").read_text(encoding="utf-8"))
        plan_rel = _norm(marker.get("plan")) if isinstance(marker, dict) else None
        if plan_rel is None:
            return None
        plan = Path(root) / plan_rel
        st = plan.stat()
        key = (str(plan), st.st_mtime_ns, st.st_size)
        rows: Optional[dict] = _PLAN_ROWS.get(key)
        if rows is None:
            # Deferred: plan_tasks_render is not otherwise loaded by this module's callers.
            from coordinator_core.frontmatter.body_blocks import LocateStatus
            from coordinator_core.ops.plan_tasks_render import load_rows

            loaded = load_rows(plan.read_text(encoding="utf-8"))
            if loaded.status is not LocateStatus.LOCATED:
                return None
            rows = {str(r.get("id")): r.get("writes") for r in loaded.rows}
            if len(_PLAN_ROWS) > 8:
                _PLAN_ROWS.clear()
            _PLAN_ROWS[key] = rows
    except (OSError, ValueError, AttributeError):
        return None
    writes = rows.get(str(row_id)) if rows else None
    if not isinstance(writes, list):
        return None
    return [k for k in (_norm(w) for w in writes) if k is not None]


#: Advisory reason: a kept chunk records no paths while the plan declares code writes for its row.
KEPT_SET_EMPTY_DECLARED_WRITES = "kept-set-empty-declared-writes"
_DOC_SUFFIXES = (".md", ".txt", ".rst")


def _is_code_write(rel: str) -> bool:
    return not rel.startswith("docs/") and not rel.lower().endswith(_DOC_SUFFIXES)


def inherit_predecessor_chunks(root: Path, run_id: str, chunks: Mapping) -> dict:
    """``chunks`` with each entry that records no paths (or is absent) filled from the nearest `resumed_from`
    predecessor's ``kept.json`` entry for the same chunk, keeping only the predecessor paths whose worktree
    fingerprint still equals the recorded one. A chunk the successor already attributes is never touched."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    out = {c: dict(e) if isinstance(e, Mapping) else e for c, e in chunks.items()}
    try:
        chain = list(_resumed_chain(root, run_id))
    except Exception:  # noqa: BLE001 -- an unreadable lineage inherits nothing
        return out
    for prev in chain:
        try:
            inherited = read(ask_contract.record_dir(root, prev))["chunks"]
        except (OSError, ValueError):
            continue
        for chunk, entry in inherited.items():
            paths = entry.get("paths") if isinstance(entry, Mapping) else None
            if not isinstance(paths, Mapping) or not paths:
                continue
            have = out.get(chunk)
            if isinstance(have, Mapping) and have.get("paths"):
                continue
            live = {p: fp for p, fp in paths.items() if isinstance(fp, str) and fingerprint(root, p) == fp}
            if live:
                out[chunk] = {**(have if isinstance(have, Mapping) else {}), "paths": live}
    return out


def empty_kept_declared_writes(record_dir: Path, root: Path, chunks: Mapping) -> dict[str, list[str]]:
    """``{chunk: [declared code path, ...]}`` for each kept chunk that records no paths while its row declares
    code writes (docs and markdown excluded); empty when every such chunk is attributed."""
    out: dict[str, list[str]] = {}
    for chunk, entry in chunks.items():
        paths = entry.get("paths") if isinstance(entry, Mapping) else None
        if paths:
            continue
        declared = [p for p in (declared_writes(record_dir, root, str(chunk)) or []) if _is_code_write(p)]
        if declared:
            out[str(chunk)] = declared
    return out


def still_kept(
    root: Path,
    entry: object,
    notes: Sequence[str],
    row_id: str,
    record_dir: Optional[Path] = None,
) -> bool:
    """True while every recorded path still fingerprints the same and no note names the row or a path.
    A writes-empty entry (``return`` sha, no paths) holds only with ``record_dir`` whose returns.json
    carries that sha for the row and reads DONE. With ``record_dir`` whose returns.json carries a
    non-DONE return for the row (PARTIAL, BLOCKED), no entry holds, whatever paths it recorded.
    With ``record_dir`` whose halt marker names a plan, a row whose declared writes are not all among
    the recorded paths is not kept: it never finished them, so it runs again."""
    paths = entry.get("paths") if isinstance(entry, Mapping) else None
    if not isinstance(paths, Mapping):
        return False
    got = row_returns.read(record_dir).get(row_id) if record_dir is not None else None
    if got is not None and not row_returns.is_done(got["text"]):
        return False
    returned_done = (
        got is not None and isinstance(entry.get("return"), str) and got["sha256"] == entry["return"]
    )
    if paths and record_dir is not None and not returned_done:
        declared = declared_writes(record_dir, root, row_id)
        if declared and not set(declared) <= {_norm(p) for p in paths}:
            return False
    if not paths:
        want_sha = entry.get("return")
        if record_dir is None or not isinstance(want_sha, str):
            return False
        if got is None or got["sha256"] != want_sha:
            return False
    for rel, want in paths.items():
        if not isinstance(want, str) or fingerprint(root, rel) != want:
            return False
    token = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(row_id) + r"(?![A-Za-z0-9_])")
    for note in notes:
        if token.search(note) or any(rel in note for rel in paths):
            return False
    return True
