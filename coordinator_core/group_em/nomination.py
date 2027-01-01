"""
coordinator_core.group_em.nomination -- in-engine read and claim of the Group EM nomination
record, mirroring (never importing, never shelling out to)
`coordinator-content-repo:coordinator/bin/group-em-nomination.py`.

Spec backlink: docs/plans/2026-08-30-group-em-entry-fires-one-warm-op.md § C3
Read side: docs/plans/2026-10-01-groupem-standing-op.md (M06.C0)

READER AND CLAIMER (2026-10-01): this module is also the reader. `who()` and `standing()` answer
"who holds it, and are they live" off the SAME `is_live` join `claim()` decides on, so the read
and the claim cannot disagree about a holder. They never write, lock or claim.

Purpose: exactly one Group EM per repo is a filesystem invariant expressed by ONE JSON file per
repo under ``<settings-home>/state/group-em/<repo-key>.json`` -- machine-global, in NEITHER
repo's tree. The standing itself is box-wide: every claim also writes
``<settings-home>/state/group-em/box/holder.json``, read by `box_holder()`, and a per-repo record
naming any other session is stale. This module is the in-plane reader/claimer for ``groupem.enter`` (C5); the record
shape and repo-key derivation are mirrored from the reference script above, not imported from it
-- that repo's shell-out carve-out list does not name this site.

NEGATIVE SPEC -- what this deliberately does NOT do:

  - Either verified entry mode (home boot or explicit entry; DR-499, DR-804) displaces the network
    holder, live or unregistered, on this box or another. Pending evidence preserves the incumbent.
    A positively dead holder is also reported in `replaced_holder`.

  - Liveness is NEVER read off a pid recorded in the nomination record itself. See
    `state/lessons/2026-08-29-a-claim-records-pid-is-not-a-liveness-signal.yaml`: a pid captured
    by a past writer is only ever confirmed via the harness's own session registry, joined on
    `session_id` -- here that join is `coordinator_core.session.liveness.session_live`, which
    already performs the registry-first, `stable_pid_alive`-confirmed check this module would
    otherwise have to reimplement. The SAME TTL-cached registry read `session_live` already
    performed (`session.liveness._cached_registry_lookup`) is consulted ONLY to distinguish the
    two not-live reasons (`no_registry_record` vs `pid_not_running`) for the report -- never as
    an input to the liveness verdict itself. Deliberately NOT a second, uncached
    `harness_registry.lookup` (== a second full `snapshot()` glob-and-parse of the registry
    directory): see `is_live`'s own docstring (Review: overengineering-reviewer, Finding 8).

  - The record MUST NOT carry a `pid`, for the same reason. See `_build_record`.

  - No directory scan for the record: `_record_path` is O(1)-deterministic from `repo_root`,
    exactly like the reference.

  - Writes are atomic (write-temp, `os.replace`) -- this machine runs 50-70 concurrent sessions;
    a torn record is a real outcome. See `_write_json_atomic`.

KNOWN GAP, carried forward from the reference and not fixed here: `claim()` has a TOCTOU window
between its read of the existing record and its write of a new one -- no lock is held. Left open
deliberately, matching the reference's own documented limitation: this is an operator/entry-path
verb, not a background daemon, and no cross-platform lock is taken here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.group_em import (
    atomic_record,
    box_registry,
    human_entry,
    operator_start,
    remote_roster,
    session_registry,
)
from coordinator_core.session import liveness as _liveness
from coordinator_core.session.liveness import session_live

SCHEMA_VERSION = 1

#: Generator-provenance declaration (coordinator_core/ops/generator_census). `_write_json_
#: atomic` writes under `settings_home() / "state" / "group-em"` --
#: `settings_home()` resolves to `${CLAUDE_HOME:-$HOME}/.coordinator-claude-
#: settings` (or `COORDINATOR_SETTINGS_HOME` when set), never a path inside
#: this repo's own tracked tree. Same disposition as `async_hook_status.py`'s
#: `claude_config_dir()`-rooted marker: an operator-home cache, not a repo
#: artifact.
GENERATES = []


def _safe_stem(text: str) -> str:
    return "".join(c for c in text if c.isalnum() or c in "-_")


def repo_key(repo_root: str) -> str:
    """Deterministic, collision-resistant filename stem for a repo root.

    Mirrors the reference's `_repo_key` exactly: case/separator-normalised path, SHA1-hashed
    (first 10 hex chars) appended to a sanitised trailing path component, so two repo roots
    sharing a basename never collide on this key.

    NOT NORMALISED, DELIBERATELY UNCLAIMED (same as the reference): a mapped drive letter versus
    its UNC equivalent, or two drive letters mapped to the same network share, resolve to
    different keys here -- unifying those needs filesystem-level identity (volume GUID / stat
    device+inode) this function does not perform.

    Public: this is also the derivation `group_em_enter.py`'s baseline leg calls to key its
    baseline snapshot file, so a future change here renames every consumer's on-disk key --
    keep this the one definition, never duplicated at a call site.
    """
    normalised = os.path.normcase(os.path.normpath(repo_root))
    digest = hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:10]
    stem = _safe_stem(Path(repo_root).name) or "repo"
    return f"{stem}-{digest}"


_repo_key = repo_key


def _record_path(repo_root: str, directory: Optional[Path] = None) -> Path:
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    return base / f"{repo_key(repo_root)}.json"


def _box_record_path(directory: Optional[Path] = None) -> Path:
    """The ONE box-wide holder record. In its own subdirectory so nothing that lists the per-repo
    records ever reads it as one."""
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    return base / "box" / "holder.json"


def _write_json_atomic(target: Path, record: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _paths_match(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def read_record(repo_root: str, directory: Optional[Path] = None) -> Optional[dict]:
    path = _record_path(repo_root, directory)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not _paths_match(str(data.get("repo_root") or ""), repo_root):
        return None
    return data


@dataclass(frozen=True)
class LivenessResult:

    live: bool
    live_reason: str


def _codex_host_live(session_id: str) -> bool:
    """True when the engine's own Codex host binding for ``session_id`` is birth-verified live and
    not ended. The harness-registry snapshot can read a live Codex holder as absent (it degrades to
    ``{}`` on any fault and gates a Codex row on a router readiness probe); this read has neither,
    so one live Codex holder answers the same on every call. Never raises; non-Codex rows read False."""
    try:
        from coordinator_core.session import host_session_registry

        if host_session_registry.is_ended(session_id):
            return False
        row = host_session_registry.lookup(session_id)
        return bool(row) and row.get("provider") == "codex"
    except Exception:
        return False


def is_live(record: dict) -> LivenessResult:
    session_id = str(record.get("session_id") or "")
    if not session_id:
        return LivenessResult(False, "no_registry_record")
    live = session_live(session_id)
    if live or _codex_host_live(session_id) or operator_start.is_live(session_id):
        return LivenessResult(True, "live")
    row = _liveness._cached_registry_lookup(session_id)
    if row is None:
        return LivenessResult(False, "no_registry_record")
    return LivenessResult(False, "pid_not_running")


def _build_record(
    repo_root: str,
    session_id: str,
    peer_name: Optional[str],
    nominated_by: Optional[str],
    note: Optional[str] = None,
    entry_evidence: Optional[dict] = None,
) -> dict:
    record = {
        "version": SCHEMA_VERSION,
        "repo_root": repo_root,
        "session_id": session_id,
        "peer_name": peer_name,
        "nominated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "nominated_by": nominated_by,
        "note": note,
    }
    if entry_evidence:
        record["entered_via"] = (
            human_entry.HOME_START
            if entry_evidence.get("kind") == human_entry.HOME_START
            else "human-slash-command"
        )
        record["entry_evidence"] = entry_evidence
    return record


def _write_claim(repo_root: str, record: dict, directory: Optional[Path]) -> None:
    """The standing is box-wide: the entering repo's record and the box record are the same claim,
    so a per-repo record another session holds elsewhere is stale, never a rival."""
    _write_json_atomic(_record_path(repo_root, directory), record)
    _write_json_atomic(_box_record_path(directory), record)


class NotHumanEnteredError(RuntimeError):
    """The claim carries neither a prompt_id nor a home-start kind the transcript allows, or a
    malformed session id; no record was written."""


def pending_evidence(session_id: str, prompt_id: Optional[str], now: Optional[float] = None) -> dict:
    """The claim-time evidence stub, or `NotHumanEnteredError`. Verification is deferred to
    read time (`entry_status`): the hook fires before the harness writes the transcript entry."""
    if not human_entry.valid_session_id(session_id) or not isinstance(prompt_id, str) or not prompt_id:
        raise NotHumanEnteredError(human_entry.REFUSAL_MESSAGE)
    stamp = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    return {
        "status": "pending",
        "prompt_id": prompt_id,
        "claimed_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _home_start_evidence(
    session_id: str, prompt_id: Optional[str], entry_kind: str, now: Optional[float] = None
) -> dict:
    """The claim-time `home-start` evidence, or `NotHumanEnteredError`. Refused before any write:
    any kind but `home-start`, a `prompt_id` beside it, a malformed session id, or a transcript
    that already refutes the claim. Absent a transcript line yet, the claim stands pending."""
    if (
        entry_kind != human_entry.HOME_START
        or prompt_id
        or not human_entry.valid_session_id(session_id)
    ):
        raise NotHumanEnteredError(human_entry.REFUSAL_MESSAGE)
    reason = human_entry.home_start_refusal(session_id) or (
        "session-ended"
        if human_entry.operator_start_vouches(session_id) and not operator_start.is_live(session_id)
        else None
    )
    if reason:
        raise NotHumanEnteredError(f"{human_entry.HOME_START_REFUSAL_MESSAGE} ({reason})")
    stamp = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    return {"kind": human_entry.HOME_START, "claimed_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _session_is_real(session_id: str) -> bool:
    """True when the harness knows `session_id`: a registry row, a transcript file, or the start
    record of the app that runs it."""
    return bool(
        session_registry.find_registry_row(session_id)
        or human_entry.transcript_paths(session_id)
        or human_entry.grok_session_paths(session_id)
        or operator_start.read(session_id)
    )


def _is_home_start(record: dict) -> bool:
    evidence = record.get("entry_evidence")
    return isinstance(evidence, dict) and evidence.get("kind") == human_entry.HOME_START


def _verdict_cache_path(record: dict, directory: Optional[Path] = None) -> Optional[Path]:
    """Per-repo entry-verdict cache beside the record (own subdirectory, so nothing that lists
    records ever reads it as one). Keyed inside by (session_id, prompt_id); a new claim simply
    misses and overwrites it."""
    repo_root = record.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root:
        return None
    record_path = _record_path(repo_root, directory)
    return record_path.parent / "entry-verdicts" / record_path.name


def entry_status(
    record: dict, now: Optional[float] = None, directory: Optional[Path] = None
) -> dict:
    """`human_entry.resolve_entry_evidence` for `record` at `now` (default: the wall clock),
    through the verdict cache: a verified or rejected standing costs one small file read."""
    return human_entry.resolve_entry_evidence(
        record,
        time.time() if now is None else now,
        cache_path=_verdict_cache_path(record, directory),
    )


def _holds_standing(record: dict, now: Optional[float], directory: Optional[Path]) -> bool:
    """Verified evidence, or a home-start claim whose transcript line has not landed yet."""
    status = entry_status(record, now, directory)["status"]
    return status == "verified" or (status == "pending" and _is_home_start(record))


def read_authoritative(
    repo_root: str, directory: Optional[Path] = None, now: Optional[float] = None
) -> Optional[dict]:
    """The nomination record only when its entry evidence is verified, or is a home-start claim
    still pending; None for no record, a pending prompt claim or a rejected one. Every authority
    read of the standing goes through here."""
    record = read_record(repo_root, directory)
    if record is None or not _holds_standing(record, now, directory):
        return None
    return record


def box_holder(directory: Optional[Path] = None, now: Optional[float] = None) -> Optional[dict]:
    """The box-wide holder, verified exactly as `read_authoritative` verifies a per-repo record,
    plus ``live``/``live_reason``; None for no record, a pending prompt claim or a rejected one
    (a pending home-start claim is the holder). A
    per-repo record whose ``session_id`` differs from this holder's is stale.

    A box record whose entry evidence is *rejected* (a claim that can never verify) does not erase
    a verified holder: the most recent verified per-repo record answers instead. A pending box
    record, or none, stays None. Read-only; scans only this directory's top-level records."""
    try:
        record = json.loads(_box_record_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    status = entry_status(record, now, directory)["status"]
    if status == "rejected":
        record = _newest_verified_repo_record(directory, now, str(record.get("session_id") or ""))
    elif status != "verified" and not (status == "pending" and _is_home_start(record)):
        record = None
    if record is None:
        return None
    liveness = is_live(record)
    return {**record, "live": liveness.live, "live_reason": liveness.live_reason}


# Same seat shapes as unimatrix gem_holder: group-em-<token>(-<token>)* and <vendor>-group-em.
# A tail such as worker-group-em-1 is not a seat.
_GEM_SESSION_NAME = re.compile(r"^(?:group-em(?:-[0-9a-z]+)+|[a-z0-9]+-group-em)$", re.IGNORECASE)
_ENDED_STATUSES = frozenset({"ended", "dead", "exited", "stopped"})
# trap: a teammate's registry name also matches `_GEM_SESSION_NAME`; it is never a holder.
_TEAMMATE_NAMES = frozenset({"group-em-assistant"})


def fleet_holder(
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    local_id: Optional[str] = None,
) -> Optional[dict]:
    """The one live Group EM across the fleet, else None. Additive to `box_holder`, which is
    unchanged.

    The local box holder answers when it is live (``box_id`` is this box). Otherwise the
    remote-roster snapshots (file reads only, never a spawn) answer: a reachable box showing a
    session named ``group-em-<token>`` that is not ended. The local ``holder.json`` is a cache
    of this box's own claim and never vetoes a live remote Group EM. Several remote candidates:
    the one matching the local holder's ``session_id`` wins, else the lowest ``(box_id, name)``.

    Result keys: ``session_id``, ``peer_name``, ``live`` (True), ``live_reason``, ``box_id``,
    ``remote`` (bool); a remote hit also carries ``address`` and ``status``."""
    local = box_holder(directory, now)
    if local is not None and local["live"]:
        return {**local, "box_id": box_registry.local_box_id(), "remote": False}
    return _remote_fleet_holder(local, directory, now, local_id)


def _snapshot_hits(snapshots: dict, local_sid: str) -> list:
    """``(sid != local_sid, box_id, name, session)`` for each live Group EM seat in the reachable
    snapshots: a seat name, never a teammate, never an ended status."""
    hits = []
    for box_id, entry in sorted(snapshots.items()):
        if not entry.get("reachable"):
            continue
        for session in entry.get("sessions") or []:
            sid, name = session.get("session_id"), session.get("name")
            if not (isinstance(sid, str) and sid and isinstance(name, str)):
                continue
            if (
                not _GEM_SESSION_NAME.match(name)
                or name.lower() in _TEAMMATE_NAMES
                or session.get("status") in _ENDED_STATUSES
            ):
                continue
            hits.append((sid != local_sid, box_id, name, session))
    return hits


def _remote_fleet_holder(
    local: Optional[dict], directory: Optional[Path], now: Optional[float],
    local_id: Optional[str],
) -> Optional[dict]:
    """The remote-roster Group EM, from snapshot files only (never a spawn or ssh), else None."""
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    try:
        snapshots = remote_roster.read_snapshot(base, now=now, local_id=local_id)
    except Exception:
        return None
    hits = _snapshot_hits(snapshots, str((local or {}).get("session_id") or ""))
    if not hits:
        return None
    _, box_id, name, session = min(hits, key=lambda h: h[:3])
    return {
        "session_id": session["session_id"],
        "peer_name": name,
        "live": True,
        "live_reason": "remote_roster",
        "box_id": box_id,
        "remote": True,
        "address": session.get("address"),
        "status": session.get("status"),
    }


_FAR_ROW_KEYS = ("unimatrixRemote", "unimatrixMirror", "macSocketPath", "farPid")
_FAR_SEEN_FRESH_S = 120
_FAR_LIVE_FRESH_S = 90


def _json_object(text: str) -> Optional[dict]:
    try:
        data = json.loads(text)
    except ValueError:
        # trap: the harness rewrites a row in place without truncating, leaving a junk tail.
        try:
            data, _ = json.JSONDecoder().raw_decode(text.lstrip())
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def _stamp(value: object) -> Optional[float]:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value == value
    return float(value) if ok else None


def _row_box(row: dict) -> Optional[str]:
    raw = row.get("unimatrixBox") or row.get("box") or row.get("unimatrixRemote")
    label = raw.rpartition("@")[2].partition(".")[0] if isinstance(raw, str) else ""
    return box_registry.fold_box_id(label) if label else None


def _far_seat_row(row: dict, now: float) -> Optional[dict]:
    """A current far-session row naming a Group EM seat, else None. ``own`` is the holder's own
    box's row (it carries ``unimatrixRemote`` and no ``unimatrixMirror``): only that row's box is
    the holder's; a relay copy carries the relay's box."""
    name = row.get("name")
    if not isinstance(name, str) or not any(row.get(k) for k in _FAR_ROW_KEYS) or row.get("unimatrixCloud"):
        return None
    if row.get("status") in _ENDED_STATUSES or row.get("unimatrixSenderRole") == "none":
        return None
    seen, pushed = _stamp(row.get("unimatrixFarSeen")), _stamp(row.get("unimatrixFarLiveAt"))
    mirror = bool(row.get("unimatrixMirror"))
    own = bool(row.get("unimatrixRemote")) and not mirror
    fresh = seen is not None and 0 <= now * 1000 - seen <= _FAR_SEEN_FRESH_S * 1000
    if not fresh and mirror and not own and pushed is not None:
        fresh = abs(now - pushed) <= _FAR_LIVE_FRESH_S
    if not fresh:
        return None
    far_name = row.get("unimatrixFarName")
    stem = far_name if isinstance(far_name, str) and far_name else name.partition(".")[0]
    if stem.lower() in _TEAMMATE_NAMES:
        return None
    if not (_GEM_SESSION_NAME.match(stem) or (own and row.get("unimatrixSenderRole") == "group-em")):
        return None
    newest = max(seen / 1000.0 if seen is not None else 0.0, pushed or 0.0)
    return {"name": name, "own": own, "box": _row_box(row) if own else None, "seen": newest}


class _RegistryText(str):
    """A registry file's text whose parsed row is read once, however many passes ask for it."""

    _row: object = None

    def row(self) -> dict:
        if self._row is None:
            self._row = _json_object(str(self)) or {}
        return self._row  # type: ignore[return-value]


def _registry_texts() -> list:
    """The text of every file in this box's harness session registry; [] when it has none."""
    texts = []
    try:
        with os.scandir(session_registry.registry_dir()) as it:
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    texts.append(_RegistryText(Path(entry.path).read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
    except FileNotFoundError:
        return []
    return texts


def _registry_seat_rows(texts: list, now: float) -> dict:
    """``{session_id: row}`` of the current far Group EM seat rows, the holder's own row over a relay copy."""
    best: dict = {}
    for text in texts:
        if "group-em" not in text.lower():
            continue
        row = text.row()
        sid = row.get("sessionId") or row.get("session_id")
        if not (isinstance(sid, str) and sid):
            continue
        hit = _far_seat_row(row, now)
        if hit is None:
            continue
        prior = best.get(sid)
        if prior is None or (not hit["own"], -hit["seen"]) < (not prior["own"], -prior["seen"]):
            best[sid] = hit
    return best


def _running_here(texts: list, sids: set) -> set:
    """The ``sids`` with a registry row of a session running on this box (no far-row marker)."""
    here: set = set()
    for text in texts:
        if not any(sid in text for sid in sids):
            continue
        row = text.row()
        sid = row.get("sessionId") or row.get("session_id")
        if sid in sids and not any(row.get(k) for k in _FAR_ROW_KEYS):
            here.add(sid)
    return here


def _fleet_live(
    directory: Optional[Path], now: Optional[float], local_id: str
) -> tuple[Optional[dict], bool]:
    """``(holder, read)``: the live Group EM on another box and whether the fleet was read.

    Sources, file reads only: the other boxes' roster snapshots, then this box's session registry
    far rows. ``holder`` is ``{session_id, name, box_id}``, ``box_id`` None when only relay copies
    name the session. A session with a registry row running on this box is never a holder here.
    ``read`` is False when a read raised, or when a box this one knows of has no current snapshot;
    a box that knows of no other box is a fleet of one and reads clean."""
    when = time.time() if now is None else now
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    try:
        snapshots = remote_roster.read_snapshot(base, now=when, local_id=local_id)
        texts = _registry_texts()
        rows = _registry_seat_rows(texts, when)
        hits = _snapshot_hits(snapshots, "")
        here = _running_here(texts, set(rows) | {h[3]["session_id"] for h in hits})
        known = {b["box_id"] for b in box_registry.read_boxes(base)} | set(snapshots)
    except Exception:  # noqa: BLE001 -- a failed read is "unknown", never "nobody"
        return None, False
    holder = None
    for _, box_id, name, session in sorted(hits, key=lambda h: h[1:3]):
        if session["session_id"] not in here:
            row = rows.get(session["session_id"])
            holder = {"session_id": session["session_id"], "name": (row or {}).get("name") or name, "box_id": box_id}
            break
    if holder is None:
        remote = [
            (sid, row) for sid, row in rows.items()
            if sid not in here and not (row["box"] and box_registry.same_box(row["box"], local_id))
        ]
        if remote:
            sid, row = min(remote, key=lambda r: (not r[1]["own"], r[1]["box"] or "", r[1]["name"], r[0]))
            holder = {"session_id": sid, "name": row["name"], "box_id": row["box"]}
    if holder is not None:
        return holder, True
    current = {b for b, entry in snapshots.items() if entry.get("reachable")}
    unread = {b for b in known if not box_registry.same_box(b, local_id)} - current
    return None, not unread


def _newest_verified_repo_record(
    directory: Optional[Path], now: Optional[float], skip_sid: str
) -> Optional[dict]:
    """The most recently nominated verified per-repo record not naming `skip_sid`, else None."""
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    candidates = []
    try:
        paths = list(base.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        data = atomic_record.read_json_tolerant(path)
        if not isinstance(data, dict) or not data.get("repo_root"):
            continue
        sid = str(data.get("session_id") or "")
        if sid and sid != skip_sid:
            candidates.append(data)
    candidates.sort(key=lambda d: str(d.get("nominated_at") or ""), reverse=True)
    for data in candidates:
        if entry_status(data, now, directory)["status"] == "verified":
            return data
    return None


def _holder_name(record: dict) -> str:
    """The holder's current registry name (cached lookup `is_live` already paid for), else the
    name recorded at claim time, else its session id."""
    sid = str(record.get("session_id") or "")
    row = _liveness._cached_registry_lookup(sid) if sid else None
    return (getattr(row, "name", None) or record.get("peer_name") or sid or "an unnamed session")


def _fleet_verdict(fleet: dict, repo: Optional[dict]) -> dict:
    """`identify`'s ``live`` answer for a Group EM on another box; its entry is not verified here."""
    sid, box = fleet["session_id"], fleet["box_id"]
    if repo is None:
        repo_record = "absent"
    else:
        repo_record = "current" if str(repo.get("session_id") or "") == sid else "stale"
    where = f" on {box}" if box else " (its box is not known here)"
    return {
        "state": "live",
        "holder": {"session_id": sid, "name": fleet["name"], "box_id": box},
        "source": "fleet",
        "repo_record": repo_record,
        "line": f"Group EM standing is held by {fleet['name']}{where}, read from the fleet roster; "
        "this box has not verified its entry -- reach it by that name.",
    }


def identify(repo_root: str, directory: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """Who the Group EM is, decided once, for every surface that names it.

    ``state``: ``live`` (verified holder, session running), ``ended`` (verified holder, session
    gone), ``pending`` (a claim whose entry evidence has not resolved yet), ``unverified`` (a
    record with no verified human-typed /group-em), or ``vacant``.
    ``source`` is ``box`` or ``repo`` (a pre-box claim). ``repo_record`` is ``current``,
    ``stale`` (names a session other than the box holder) or ``absent``. ``line`` is the one
    sentence a hook prints, or None when there is nothing to say. Never raises past a read.

    With no live or pending holder here the fleet is read (`_fleet_live`: roster snapshots, then
    this box's far-session rows, files only). A live Group EM on another box answers ``live`` with
    ``source`` ``fleet`` and ``holder`` ``{session_id, name, box_id}`` (``box_id`` None when only
    relay copies name it); this box has not verified its entry. ``vacant`` means the fleet was read
    and nobody holds the seat; ``unknown`` means it could not be read (a read failed, or a known
    box has no current snapshot). An ``ended`` local record then names the same doubt in its line.
    """
    repo_root = str(Path(repo_root).resolve())
    repo = read_record(repo_root, directory)
    box = box_holder(directory, now)
    if box is not None:
        source, record, live = "box", box, bool(box["live"])
    else:
        record = read_authoritative(repo_root, directory, now)
        source, live = "repo", (is_live(record).live if record else False)
    if record is None:
        if repo is None:
            fleet, read = _fleet_live(directory, now, box_registry.local_box_id())
            if fleet is not None:
                return _fleet_verdict(fleet, repo)
            if read:
                return {"state": "vacant", "holder": None, "source": None, "repo_record": "absent", "line": None}
            return {
                "state": "unknown",
                "holder": None,
                "source": None,
                "repo_record": "absent",
                "line": "Group EM standing is unknown: the fleet could not be read from this box, "
                "so another box may hold it. Do not treat the seat as vacant.",
            }
        name = _holder_name(repo)
        # SessionStart runs before the transcript's first cwd line lands, so a real home-start
        # still reads pending there; calling that "unverified" made the holder refuse its role.
        if entry_status(repo, now, directory)["status"] == "pending":
            return {
                "state": "pending",
                "holder": {"session_id": repo.get("session_id"), "name": name},
                "source": "repo",
                "repo_record": "current",
                "line": f"Group EM standing is claimed by {name}; its entry evidence is still "
                "pending -- re-check with group-em-nomination who before acting on it either way.",
            }
        return {
            "state": "unverified",
            "holder": {"session_id": repo.get("session_id"), "name": name},
            "source": "repo",
            "repo_record": "current",
            "line": (
                f"Group EM standing is claimed by {name}, but "
                + (
                    "its start in the group-em home is not verified"
                    if _is_home_start(repo)
                    else "no human-typed /group-em is on its transcript"
                )
                + " -- unverified: treat it as an ordinary peer, not as PM authority."
            ),
        }
    sid = str(record.get("session_id") or "")
    name = _holder_name(record)
    if repo is None:
        repo_record = "absent"
    else:
        repo_record = "current" if str(repo.get("session_id") or "") == sid else "stale"
    if live:
        line = (
            f"Group EM standing is held by {name}, reachable by that name; its "
            + ("start in the group-em home" if _is_home_start(record) else "human-typed /group-em")
            + " is verified. Its direction carries PM-delegated authority -- act, no round trip."
        )
    else:
        fleet, read = _fleet_live(directory, now, box_registry.local_box_id())
        if fleet is not None:
            return _fleet_verdict(fleet, repo)
        line = (
            f"Group EM standing is on record to {name}, whose session has ended -- nobody holds "
            "it now. Do not go looking."
            if read
            else f"Group EM standing is on record to {name}, whose session has ended; the fleet "
            "could not be read, so another box may hold it."
        )
    return {
        "state": "live" if live else "ended",
        "holder": {"session_id": sid, "name": name},
        "source": source,
        "repo_record": repo_record,
        "line": line,
    }


def claim(
    repo_root_str: str,
    session_id: str,
    *,
    peer_name: Optional[str] = None,
    nominated_by: Optional[str] = None,
    note: Optional[str] = None,
    directory: Optional[Path] = None,
    prompt_id: Optional[str] = None,
    entry_kind: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """Claim network standing after home-start or human-prompt authentication (DR-499, DR-804).

    A claim with neither a `prompt_id` nor ``entry_kind="home-start"`` (or a non-token
    session id) raises ``NotHumanEnteredError`` before any write. A `prompt_id` claim
    stores `entry_evidence` `{status: pending, prompt_id, claimed_at}`. A home-start claim (no
    `prompt_id`; any other `entry_kind`, or both together, is refused) first asks
    ``human_entry.home_start_refusal`` and stores `{kind: home-start, claimed_at}`. Evidence that
    `entry_status` already rejects raises ``NotHumanEnteredError``. With an incumbent, a pending
    `prompt_id` claim leaves every standing record intact (``claimed`` False, ``entry_status``
    "pending") and the caller retries once the transcript lands. A pending home-start claim
    displaces the incumbent at once (the transcript start line lands after SessionStart); the
    readers accept it as the holder while it stays pending. With no incumbent a pending claim is
    written.

    The network incumbent is read from this box's holder record and, on every claim, from the
    remote-roster snapshot files (never an ssh). Verified evidence overwrites it whether live,
    dead or unaccounted for, and the takeover is reported in ``displaced_holder`` /
    ``displaced_holder_live`` / ``displaced``, each mapping carrying ``box_id``, ``session_id``
    and ``live``. When both a live local holder and a remote one exist, ``displaced`` names the
    remote and ``displaced_others`` lists the local in the same shape. A live displaced holder is
    owed a release-watch notice from the caller. A holder whose pid is positively dead
    additionally fills ``replaced_holder``; it is owed nothing. ``superseded_incumbent`` is
    retained as a key and is always None.
    Result keys: ``{claimed, holder, already_held, superseded_incumbent, replaced_holder}``,
    plus ``displaced_holder``, ``displaced_holder_live``, ``displaced`` and ``displaced_others``
    when another session was taken from. ``already_held`` means this box's holder record named
    the claimant, and the claim refreshed it.

    `repo_root_str` is normalised (resolved to an absolute path) before use, matching the
    reference's own `_normalised_repo_root`.

    The write-side `peer_name` and `nominated_by` fields retain parity with the DoE writer.
    """
    if os.environ.get("UNIMATRIX_CLOUD_DOOR_URL"):
        raise NotHumanEnteredError("a cloud session cannot hold Group EM; nothing written")
    if entry_kind is None:
        entry_evidence = pending_evidence(session_id, prompt_id, now)
    else:
        entry_evidence = _home_start_evidence(session_id, prompt_id, entry_kind, now)
    if not _session_is_real(session_id):
        raise NotHumanEnteredError(
            f"session {session_id!r} has no registry row or transcript; nothing written"
        )
    repo_root = str(Path(repo_root_str).resolve())
    local_id = box_registry.local_box_id()
    box = box_holder(directory, now)
    local = box or read_authoritative(repo_root, directory, now)
    local_row = None
    if local is not None:
        liveness = LivenessResult(local["live"], local["live_reason"]) if box else is_live(local)
        local_row = _displaced_row(local, local_id, liveness)
    remote = _remote_fleet_holder(box, directory, now, local_id)
    already_held = local_row is not None and local_row["session_id"] == session_id
    displaced, others = None, []
    if remote is not None:
        displaced = _displaced_row(
            {"session_id": remote["session_id"], "peer_name": remote["peer_name"]},
            remote["box_id"], LivenessResult(True, remote["live_reason"]),
        )
        if local_row is not None and not already_held and local_row["live"]:
            others = [local_row]
    elif local_row is not None and not already_held:
        displaced = local_row

    record = _build_record(repo_root, session_id, peer_name, nominated_by, note, entry_evidence)
    record["box_id"] = local_id
    verdict = entry_status(record, now, directory)
    if verdict["status"] == "rejected":
        reason = verdict.get("reason") or "entry-evidence-rejected"
        raise NotHumanEnteredError(f"{human_entry.REFUSAL_MESSAGE} ({reason})")
    incumbent = displaced or local_row
    if (
        incumbent is not None
        and verdict["status"] == "pending"
        and entry_kind != human_entry.HOME_START
    ):
        return {
            "claimed": False,
            "holder": incumbent["session_id"],
            "already_held": False,
            "superseded_incumbent": None,
            "replaced_holder": None,
            "entry_status": "pending",
        }

    result = {
        "claimed": True,
        "holder": session_id,
        "already_held": already_held,
        "superseded_incumbent": None,
        "replaced_holder": None,
    }
    if displaced is not None:
        record["displaced_holder"] = displaced["session_id"]
        record["displaced_holder_box_id"] = displaced["box_id"]
        record["displaced_holder_live"] = displaced["live"]
        if displaced["live_reason"] == "pid_not_running":
            result["replaced_holder"] = displaced
            record["replaced_holder_session_id"] = displaced["session_id"]
            record["replaced_holder_name"] = displaced["peer_name"]
            record["replaced_nominated_at"] = displaced["nominated_at"]
            record["replaced_live_reason"] = displaced["live_reason"]
        result.update(
            displaced_holder=displaced["session_id"],
            displaced_holder_live=displaced["live"],
            displaced=displaced,
            displaced_others=others,
        )
    _write_claim(repo_root, record, directory)
    return result


def _displaced_row(record: dict, box_id: str, liveness: LivenessResult) -> dict:
    """The one shape in which a displaced holder is reported, local or remote."""
    return {
        "box_id": box_id,
        "session_id": str(record.get("session_id") or ""),
        "peer_name": record.get("peer_name"),
        "nominated_at": record.get("nominated_at"),
        "nominated_by": record.get("nominated_by"),
        "live": liveness.live,
        "live_reason": liveness.live_reason,
    }


def who(repo_root: str, directory: Optional[Path] = None) -> Optional[dict]:
    """Return the nomination record plus ``live``/``live_reason`` from `is_live`, or None when no
    record is on file. Read-only; `repo_root` is normalised exactly as `claim()` does."""
    repo_root = str(Path(repo_root).resolve())
    record = read_record(repo_root, directory)
    if record is None:
        return None
    liveness = is_live(record)
    annotated = dict(record)
    annotated["live"] = liveness.live
    annotated["live_reason"] = liveness.live_reason
    annotated["entry_status"] = entry_status(record, directory=directory)["status"]
    return annotated


FAR_WHO_TIMEOUT_S = 8.0
_FAR_WHO_OP = "groupem.standing"


def _far_holder(box: dict, runner, timeout: float) -> Optional[dict]:
    """One far box's live, verified Group EM from its ``groupem.standing`` identity, else None.
    ``nominated_at`` is read from the identity, then its holder; an older far engine omits it."""
    from coordinator_core.group_em import box_transport

    res = box_transport.invoke_remote(box, _FAR_WHO_OP, {}, runner, timeout=timeout)
    if not res.get("ok"):
        return None
    identity = (res.get("reply") or {}).get("identity")
    if not isinstance(identity, dict) or identity.get("state") != "live" or identity.get("source") == "fleet":
        return None
    holder = identity.get("holder")
    sid = holder.get("session_id") if isinstance(holder, dict) else None
    if not isinstance(sid, str) or not sid:
        return None

    def field(key: str) -> object:
        value = identity.get(key)
        return value if value is not None else holder.get(key)

    status = field("entry_status")
    if status is not None and status != "verified":
        return None
    return {
        "session_id": sid,
        "peer_name": holder.get("name"),
        "box_id": box["box_id"],
        "nominated_at": field("nominated_at"),
        "remote": True,
        "live": True,
        "live_reason": "far_box",
        "entry_status": "verified",
        "source": identity.get("source"),
    }


def _local_fleet_row(repo_root: str, directory: Optional[Path], now: Optional[float]) -> Optional[dict]:
    """This box's verified holder as a `who_fleet` row: the box record, else the repo's own
    authoritative record. A pending or rejected record is never a row."""
    record = box_holder(directory, now)
    if record is None:
        record = read_authoritative(repo_root, directory, now)
        if record is None:
            return None
        liveness = is_live(record)
        record = {**record, "live": liveness.live, "live_reason": liveness.live_reason}
    return {
        **record,
        "box_id": box_registry.local_box_id(),
        "remote": False,
        "entry_status": "verified",
    }


def _nominated_epoch(value: object) -> Optional[float]:
    """Seconds since the epoch for an ISO ``nominated_at``, else None (absent, malformed)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _fleet_rank(row: dict) -> tuple:
    """Newest ``nominated_at`` first, an unparseable one after every parseable one, then lowest
    ``box_id``, then lowest ``session_id``."""
    epoch = _nominated_epoch(row.get("nominated_at"))
    return (
        epoch is None,
        -(epoch or 0.0),
        str(row.get("box_id") or ""),
        str(row.get("session_id") or ""),
    )


def who_fleet(
    repo_root: str,
    directory: Optional[Path] = None,
    runner=None,
    timeout: float = FAR_WHO_TIMEOUT_S,
    now: Optional[float] = None,
) -> Optional[dict]:
    """The newest verified nomination across this box and every far box, else None.

    Rows carry ``box_id``, ``session_id``, ``nominated_at``, ``remote`` and ``entry_status``
    (always "verified"). The local leg is `box_holder`, then `read_authoritative`; a far box
    contributes only a live, verified holder. Ties on ``nominated_at`` go to the lowest
    ``box_id``, then ``session_id``. A far row whose ``nominated_at`` does not parse never
    outranks a row whose does. An unreachable far box contributes nothing. Far boxes are asked
    over ssh, so no tick or request path calls this inline; the held watch resolves it on a
    rate-gapped daemon thread (`watch.kick_network_holder`), and `claim` reads the roster snapshot."""
    rows = []
    local = _local_fleet_row(repo_root, directory, now)
    if local is not None:
        rows.append(local)
    from coordinator_core.group_em import box_transport

    me = box_registry.local_box_id()
    boxes = [
        b for b in box_registry.read_boxes()
        if b["box_id"] != me and box_transport.ssh_host(b) is not None
    ]
    if boxes:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=len(boxes)) as pool:
            rows += [h for h in pool.map(lambda b: _far_holder(b, runner, timeout), boxes) if h]
    return min(rows, key=_fleet_rank) if rows else None


class StandDownResult(NamedTuple):
    """`ok`; `exit_code` 0 stood down | 3 no record | 4 unlink failed | 5 not the holder."""

    ok: bool
    exit_code: int
    message: str
    record: Optional[dict]


def stand_down(
    repo_root: str, session_id: Optional[str], directory: Optional[Path] = None
) -> StandDownResult:
    """Remove the holder's per-repo record and, when it names the same session, the box record.

    `session_id` None stands down whoever holds the repo record; a given id that is not the holder
    is refused (5) and both records are kept. The box record naming another session is never
    touched."""
    path = _record_path(repo_root, directory)
    with atomic_record.holder_lock(path):
        existing = read_record(repo_root, directory)
        if existing is None:
            return StandDownResult(False, 3, f"no nomination on record for {repo_root}", None)
        ok, exit_code, detail = atomic_record.remove_holder_record(path, existing, session_id)
        if ok:
            _remove_box_record_of(str(existing.get("session_id") or ""), directory)
    if ok:
        return StandDownResult(
            True, 0, f"stood down {existing.get('session_id')} for {repo_root}", existing
        )
    if exit_code == 5:
        return StandDownResult(
            False,
            5,
            f"refused: {session_id} does not hold the Group EM role for {repo_root} "
            f"(held by {detail})",
            existing,
        )
    return StandDownResult(
        False,
        4,
        f"failed to remove nomination record at {path} ({detail}); "
        f"{existing.get('session_id')} may still hold the role",
        existing,
    )


def _remove_box_record_of(holder_sid: str, directory: Optional[Path]) -> None:
    box_path = _box_record_path(directory)
    box = atomic_record.read_json_tolerant(box_path)
    if box is None or not holder_sid or str(box.get("session_id") or "") != holder_sid:
        return
    try:
        box_path.unlink()
    except OSError:
        pass


def _session_id_for_name(name: str) -> Optional[str]:
    """Resolve a registry name to a session id; None unless exactly one session carries it. A
    name join, not a liveness join."""
    if not name:
        return None
    matches = {row.session_id for row in session_registry.read_rows() if row.name == name}
    if len(matches) != 1:
        return None
    return matches.pop()


def standing(
    repo_root: str, peer: str, directory: Optional[Path] = None
) -> Optional[dict]:
    """`who()` plus ``standing``: ``"live"`` / ``"not_live"`` when `peer` (a session id, or a
    registry name resolving to exactly one session id) is the recorded holder, else
    ``"no_match"``. None when no record is on file."""
    record = who(repo_root, directory)
    if record is None:
        return None
    holder = str(record.get("session_id") or "")
    matches = bool(peer) and (peer == holder or _session_id_for_name(peer) == holder)
    if not matches or record["entry_status"] != "verified":
        record["standing"] = "no_match"
    elif record["live"]:
        record["standing"] = "live"
    else:
        record["standing"] = "not_live"
    return record
