"""``dispatch.claim_cli_write``: a row claims a declared ``writes`` path its own CLI produced.

Params: ``{"run_id": str, "row_id": str, "path": str, "cli": str, "agent_id": str}``; ``agent_id`` is
the calling executor's own agent id, which no envelope field carries to an op.
Reply on success: ``{ok, claimed, sha256, row_id, run_id}``; on refusal ``{ok: false, error}``, the
error naming the row's declared writes when ``path`` is not one of them.

The path must be in the row's ``manifest.json`` ``writes``, or strictly under one of its ``writes_under``
directories (whole path segments), or be the ``.pending`` sibling of one of its ``writes``, and present on disk. The op appends one
hashed write TOUCH event to the executor's own ``.agents/<agent_id>`` sink through
``touch_record.append_event`` (the event the Write/Edit hook records, which the terminal commit reads
as the row's expectation; an agent with no ``em-session-id.txt`` back-pointer is owned by its run's
fire when the engine's worker-attribution record names it as the row's Codex thread) and records
``{row, path, cli, sha256, session, agent}`` in the run record's ``cli_writes.json``. A repeat claim of one
(row, path) replaces its entry. Never adopts a path by mtime; no spawn, no git call.

An absolute path is claimed against the row's own external ``widen_row`` receipt (the received path itself, or a
file under it): the entry adds ``scope: external``, ``receipt`` and ``size``, and ``sha256`` is over the raw bytes.
Invariant: an external claim appends no TOUCH event, so scratch output never enters a commit.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.claim_cli_write"
CLI_WRITES_FILE = "cli_writes.json"
#: Largest external file hashed inside the op's budget; a larger one is reported by its producer's own hash.
EXTERNAL_HASH_CAP_BYTES = 256 * 1024 * 1024
#: A claim in a run chain whose first stage is older proves nothing: reading the touch records further back passes the op budget.
CLAIM_WINDOW_SECS = 12 * 3600
_STR_PARAMS = ("run_id", "row_id", "path", "cli", "agent_id")


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.claim_cli_write": record the on-disk sha of a row-declared, CLI-written path."""
    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    given = params if isinstance(params, dict) else {}
    missing = [k for k in _STR_PARAMS if not isinstance(given.get(k), str) or not given[k].strip()]
    if missing:
        return _refuse(f"{', '.join(missing)} must be non-empty string(s); pass {{{', '.join(repr(k) for k in _STR_PARAMS)}}}")
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session import core, touch_record

    run_id, row_id, cli, agent_id = (given[k].strip() for k in ("run_id", "row_id", "cli", "agent_id"))
    if not (safe_id(run_id) and safe_id(agent_id)):
        return _refuse("run_id and agent_id must each be a single safe path segment")
    root = main_worktree_root(Path(repo_root))
    try:
        rdir = record_dir(root, run_id)
    except ValueError as exc:
        return _refuse(str(exc))
    scope = kept_work.manifest_write_scope(rdir, row_id)
    if scope is None:
        return _refuse(f"row {row_id!r} is not in run {run_id!r}'s manifest.json; nothing to claim")
    from coordinator_core.ops.dispatch_emit.run_add_writes import is_absolute

    if is_absolute(given["path"]):
        return _claim_external(root, rdir, run_id, row_id, given["path"], cli, agent_id)
    declared, prefixes = scope
    rel = kept_work._norm(given["path"])
    pending_of_declared = rel is not None and rel.endswith(".pending") and rel[: -len(".pending")] in declared
    if rel is None or not (rel in declared or pending_of_declared or any(rel.startswith(p + "/") for p in prefixes)):
        hint = (
            "; a manifest staged before writes_under was carried omits the brief's prefixes; "
            "re-fire the plan so dispatch.ask_stage re-stages manifest.json"
            if not prefixes
            else ""
        )
        return _refuse(
            f"{given['path']!r} is not a declared write of row {row_id!r}; "
            f"its declared writes: {declared}; its declared writes_under: {prefixes}{hint}"
        )
    sha = touch_record.compute_content_hash(root / rel)
    if not sha:
        return _refuse(f"{rel} is absent or unreadable on disk; run the CLI before claiming its output")
    hub = core.sessions_dir(str(root))
    if not hub:
        return _refuse("session hub unresolvable")
    agent_dir = Path(hub) / ".agents" / agent_id
    owner = _agent_owner(root, agent_dir, run_id, row_id, agent_id)
    if not owner:
        return _refuse(f"agent {agent_id!r} has no recorded owning session; pass your own agent id")
    touch_record.append_event(
        touch_record.sink_path(agent_dir),
        session_id=owner,
        agent_id=agent_id,
        verb=touch_record.VERB_TOUCH,
        path=rel,
        content_hash=sha,
        kind=touch_record.KIND_WRITE,
    )
    _record(rdir, {"row": row_id, "path": rel, "cli": cli, "sha256": sha, "session": owner, "agent": agent_id})
    return {"ok": True, "claimed": rel, "sha256": sha, "row_id": row_id, "run_id": run_id}


def _agent_owner(root: Path, agent_dir: Path, run_id: str, row_id: str, agent_id: str) -> str:
    """The session that owns ``agent_id``, else ``""``."""
    from coordinator_core.session import touch_record

    owner, conclusive = touch_record.agent_owner_sid(str(agent_dir))
    if not conclusive:
        return ""
    return owner or _placed_worker_owner(root, run_id, row_id, agent_id)


def _external_receipts(rdir: Path, row_id: str) -> list[tuple[str, str]]:
    """``[(absolute path, receipt)]`` of the external ``widen_row`` admissions recorded for ``row_id``
    by this run or a run it resumes (a refire keeps the admission in the prior run's record)."""
    from coordinator_core.ops.dispatch_emit.own_edit_journal import _lineage_dirs
    from coordinator_core.ops.dispatch_emit.run_add_writes import WIDEN_ROW_FILE

    lines = []
    for directory in dict.fromkeys([rdir, *_lineage_dirs(rdir)]):
        try:
            lines += (Path(directory) / WIDEN_ROW_FILE).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("scope") != "external" or entry.get("chunk") != row_id:
            continue
        path, receipt = entry.get("path"), entry.get("receipt")
        if isinstance(path, str) and path and isinstance(receipt, str) and receipt:
            out.append((path, receipt))
    return out


def _covering_receipt(target: Path, receipts: list[tuple[str, str]]) -> str:
    """The receipt whose path is ``target`` or holds it, both symlink-resolved, else ``""``."""
    real = os.path.normcase(os.path.realpath(target))
    for path, receipt in receipts:
        base = os.path.normcase(os.path.realpath(path))
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            return receipt
    return ""


def _claim_external(root: Path, rdir: Path, run_id: str, row_id: str, raw_path: str, cli: str, agent_id: str) -> dict:
    """Record the raw-byte sha256 of a scratch file the row's external receipt covers; no TOUCH event."""
    from coordinator_core.session import core

    path = raw_path.strip().replace("\\", "/")
    receipts = _external_receipts(rdir, row_id)
    receipt = _covering_receipt(Path(path), receipts)
    if not receipt:
        return _refuse(
            f"{raw_path!r} is outside row {row_id!r}'s external receipts: {[p for p, _r in receipts]}; "
            "workflow.revise widen_row admits a path under paths.scratch_root"
        )
    hub = core.sessions_dir(str(root))
    if not hub:
        return _refuse("session hub unresolvable")
    if not _agent_owner(root, Path(hub) / ".agents" / agent_id, run_id, row_id, agent_id):
        return _refuse(f"agent {agent_id!r} has no recorded owning session; pass your own agent id")
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > EXTERNAL_HASH_CAP_BYTES:
                return _refuse(f"{path} is {size} bytes, over the {EXTERNAL_HASH_CAP_BYTES} hashed here; name its size and sha256 in your report")
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return _refuse(f"{path} is absent or unreadable on disk; run the CLI before claiming its output")
    sha = digest.hexdigest()
    _record(rdir, {"row": row_id, "path": path, "cli": cli, "sha256": sha, "scope": "external", "receipt": receipt, "size": size})
    return {"ok": True, "claimed": path, "sha256": sha, "row_id": row_id, "run_id": run_id, "scope": "external", "receipt": receipt}


def _placed_worker_owner(root: Path, run_id: str, row_id: str, agent_id: str) -> str:
    """The owning session of a Codex worker the engine itself ran for ``(run_id, row_id)``, else ``""``.

    The worker-attribution record must name ``agent_id`` as the row's thread; the owner is the caller
    session of the run's unique fire record. A missing, stale, mismatched or ambiguous record yields ``""``."""
    from coordinator_core.codex_runner import worker_attribution
    from coordinator_core.ops.workflow_fire import session_runs

    try:
        thread = str(uuid.UUID(agent_id))
        attribution = worker_attribution.read_attribution_for(run_id, row_id)
    except (ValueError, worker_attribution.WorkerRecordRefusal):
        return ""
    if not attribution or attribution.get("thread_id") != thread:
        return _engine_keyed_worker_owner(root, run_id, row_id, thread)
    ownership = session_runs.resolve_run_fire(root, run_id)
    owner = (ownership.record or {}).get("caller_session_id") if ownership.status == session_runs.UNIQUE else None
    return owner.strip() if isinstance(owner, str) else ""


def _stdout_thread(worker_dir: Path) -> str:
    """The thread id of the worker's own ``thread.started`` event in its captured stdout, else ``""``."""
    try:
        with open(worker_dir / "stdout.jsonl", encoding="utf-8") as stream:
            for _ in range(20):
                event = json.loads(stream.readline() or "null")
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    return str(uuid.UUID(str(event.get("thread_id"))))
    except (OSError, ValueError):
        pass
    return ""


def _journal_labels_request(fire_dir: Path, request_id: str, row_id: str) -> bool:
    """True when the fire's journal starts agent ``request_id`` with the label ``work:<row_id>``."""
    from coordinator_core.ops.dispatch_emit.work_label import parse_work_label

    try:
        with open(fire_dir / "journal.jsonl", encoding="utf-8") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "agent" and str(entry.get("id")) == request_id:
                    options = entry.get("options")
                    label = options.get("label") if isinstance(options, dict) else None
                    return isinstance(label, str) and parse_work_label(label) == row_id
    except OSError:
        pass
    return False


def _engine_keyed_worker_owner(root: Path, run_id: str, row_id: str, thread: str) -> str:
    """The owning session of a worker whose attribution record is keyed by broker request id, else ``""``.

    The engine keys a record by the request id and may not yet know the thread. Such a record proves the
    claim only when its own run dir holds the worker's stdout naming ``thread`` (or the record names it) and
    the same fire's journal labels that request ``work:<row_id>``; the owner is that fire's caller session."""
    from coordinator_core.codex_runner import worker_attribution
    from coordinator_core.ops.workflow_fire import session_runs

    try:
        records = worker_attribution.read_attributions_for_run(run_id)
    except worker_attribution.WorkerRecordRefusal:
        return ""
    for record in records:
        request_id, worker_dir = record.get("row_id"), record.get("run_dir")
        if not (isinstance(request_id, str) and isinstance(worker_dir, str) and worker_dir):
            continue
        worker_dir = Path(worker_dir)
        fire_dir = worker_dir.parent.parent
        if worker_dir.name != request_id or worker_dir.parent.name != "agents":
            continue
        if record.get("thread_id") not in (None, thread) or _stdout_thread(worker_dir) != thread:
            continue
        if not _journal_labels_request(fire_dir, request_id, row_id):
            continue
        fire = session_runs.fire_record_of_run(root, run_id, fire_dir.name)
        owner = (fire or {}).get("caller_session_id")
        if isinstance(owner, str) and owner.strip():
            return owner.strip()
    return ""


def holds(root: Path, home: Path, path: str, data: bytes, head_entry: Optional[tuple]) -> bool:
    """True when the run dir ``home`` records a claim of ``path`` with exactly the bytes ``data`` and its stage found
    the file as ``head_entry`` (``HeadView.entry``: ``(mode, blob)``, None when HEAD lacks it) has it. A path the
    write baseline does not name is False, and so is one that another session, or an agent of another run, wrote
    since the chain's first stage. The caller asks the peer runs' claims. No spawn.

    trap: a line someone typed without a record between the stage and the CLI run is inside the claimed bytes, so a
    landing names every path it took on a claim."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.content_hash import eol_folded_sha256
    from coordinator_core.ops.dispatch_emit import kept_work

    claims, baseline = call_io_scope.memo("cli-claims", str(home), lambda: _claims_and_baseline(Path(home)))
    rows = claims.get(path, ())
    if not rows or eol_folded_sha256(data) not in {r.get("sha256") for r in rows} or path not in baseline:
        return False
    if head_entry is None:
        clean = baseline[path] is None
    else:
        clean = kept_work.matches_committed(Path(root), path, baseline[path], head_entry[1])
    sessions, agents = ({r[k] for r in rows if isinstance(r.get(k), str)} for k in ("session", "agent"))
    return clean and not _written_by_another(Path(root), Path(home), path, sessions, agents)


def _claims_and_baseline(home: Path) -> tuple:
    """``({path: [claim entry]}, write baseline)`` of the run dir ``home``; each is empty when its file is unreadable."""
    from coordinator_core.ops.dispatch_emit import kept_work

    rows, manifest = _json(home / CLI_WRITES_FILE), _json(home / "manifest.json")
    claims: dict = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and isinstance(row.get("path"), str):
            claims.setdefault(kept_work._norm(row["path"]), []).append(row)
    baseline = manifest.get("write_baseline") if isinstance(manifest, dict) else None
    return claims, baseline if isinstance(baseline, dict) else {}


def _json(path: Path):
    """The parsed file, None when it is missing or unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _started_at(home: Path) -> Optional[float]:
    try:
        stamp = json.loads((home / "run-stage.json").read_text(encoding="utf-8")).get("started_at")
        return datetime.fromisoformat(stamp).timestamp()
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _window(root: Path, run_id: str) -> tuple:
    """``(chain homes, since)``: the earliest stage time in the run's chain. ``since`` is None when a stage has no
    time, a manifest or run.json of the chain cannot be read, the chain does not end at a run that resumed nothing,
    or its first stage is older than ``CLAIM_WINDOW_SECS``.

    invariant: one window for every path. A refire takes even a path no earlier stage declared at the halted run's
    base, so a baseline is as old as the chain."""
    from coordinator_core.ops.dispatch_emit import hand_edit_record
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    homes = hand_edit_record.chain_homes(root, run_id)
    runs = [_json(home / rl.RUN_FILE) for home in homes]
    started = [_started_at(home) for home in homes]
    if (
        not homes or None in started or not all(isinstance(run, dict) for run in runs)
        or runs[-1].get(rl.RESUMED_FROM_FIELD)
        or not all(isinstance(_json(home / "manifest.json"), dict) for home in homes)
        or time.time() - min(started) > CLAIM_WINDOW_SECS
    ):
        return homes, None
    return homes, min(started)


_PATH_FIELD = re.compile(rb'"path":"((?:[^"\\\n]|\\.)*)"')


def _paths_in(raw: bytes) -> set:
    """The JSON-encoded paths a touch record names; the split is six times as fast as the pattern."""
    if b'\\"' in raw:
        return set(_PATH_FIELD.findall(raw))
    return {part[:part.find(b'"')] for part in raw.split(b'"path":"')[1:]}


def _touches_since(base: str, since: float) -> dict:
    """``{JSON-encoded path: [(sink name, record bytes)]}`` of every session and agent touch record under ``base``,
    archived ones included (sink name ``""``), that was appended to since ``since``. Raises OSError when one cannot be
    read or vanishes between its listing and its read.

    trap: ``claim_index.lookup`` is no substitute: a hub too large to index within its time cap answers UNANSWERABLE."""
    from coordinator_core.session import touch_record

    out: dict = {}
    first_day = (date.fromtimestamp(since) - timedelta(days=1)).strftime("%Y%m%d")
    stem = touch_record.RECORD_FILENAME.removesuffix(".jsonl")
    # invariant: the archive is listed last, so a folder archived during the walk is seen in one of its two places.
    for prefix in ("", ".agents/", ".archive/"):
        archived = prefix == ".archive/"
        folder = os.path.join(base, prefix)
        try:
            if archived:
                # an archived folder's name ends in its day, as YYYY-MM-DD or YYYYMMDD.
                days = ((n, n[-10:].replace("-", "")[-8:]) for n in os.listdir(folder))
                entries = [(folder + n, True) for n, day in days if day >= first_day or not day.isdigit()]
            else:
                # invariant: a rotation renames the live file, so it changes the directory's own time.
                entries = [(e.path, e.stat().st_mtime >= since) for e in os.scandir(folder) if e.is_dir()]
        except FileNotFoundError:
            continue
        for home, listed in entries:
            if listed:
                try:
                    found = list(os.scandir(home))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if archived:
                    # a session archived twice in one day sits inside its first archive folder.
                    found += [inner for e in found if e.is_dir() for inner in os.scandir(e.path)]
                members = [e.path for e in found if e.name.startswith(stem) and e.stat().st_mtime >= since]
            else:
                live = f"{home}{os.sep}{touch_record.RECORD_FILENAME}"
                try:
                    members = [live] if os.stat(live).st_mtime >= since else []
                except FileNotFoundError:
                    members = []
            name = "" if archived else f"{prefix}{os.path.basename(home)}/{touch_record.RECORD_FILENAME}"
            for member in members:
                with open(member, "rb") as stream:
                    raw = stream.read()
                if raw.endswith(b"\n") and raw.count(b'"kind":"r"') == raw.count(b"\n"):
                    continue
                for encoded in _paths_in(raw):
                    out.setdefault(encoded, []).append((name, raw))
    return out


def _lines_with(raw: bytes, needle: bytes) -> list:
    """The complete lines of ``raw`` that hold ``needle``."""
    out, at = [], raw.find(needle)
    while at != -1:
        end = raw.find(b"\n", at)
        if end == -1:
            break
        out.append(raw[raw.rfind(b"\n", 0, at) + 1:end])
        at = raw.find(needle, end)
    return out


def _own_hands(root: Path, homes: list) -> tuple:
    """``(sessions, agents, drivers)`` of the run chain ``homes``: the sessions that drove it, the agents bound to it,
    and the headless drivers fired for it, which drive no other run."""
    from coordinator_core.ops.dispatch_emit import land_run, run_write_prints

    ids = [home.name for home in homes]
    sessions = set().union(*(land_run._firing_sessions(root, i, None) for i in ids))
    agents = set().union(*(run_write_prints._bound_agents(root, i) for i in ids))
    drivers = set().union(*(land_run._fired_driver_sessions(root, i) for i in ids))
    return sessions, agents, drivers - {land_run._submitter_session(root, i) for i in ids}


def _written_by_another(root: Path, home: Path, path: str, claim_sessions: set, claim_agents: set) -> bool:
    """True when someone other than the run recorded a write of ``path`` since the chain's first stage, or when that
    cannot be told (``_window``). The run's own are its bound agents, the claiming executor, what a session that drove
    the run typed itself, and all a headless driver of the run or a session it spawned wrote.

    trap: one session drives several runs, so an agent of it that is not bound to this run is another's."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.session import core, touch_record
    from coordinator_core.session.path_dialect import canonicalize_relative_path

    homes, since = call_io_scope.memo("cli-claim-window", str(home), lambda: _window(root, home.name))
    base = call_io_scope.memo("cli-claim-hub", str(root), lambda: core.sessions_dir(str(root)))
    if since is None or not base:
        return True
    try:
        touches = call_io_scope.memo("touches-since", f"{base}\0{since}", lambda: _touches_since(base, since))
    except OSError:
        return True
    key = canonicalize_relative_path(path)
    needle = b'"path":' + json.dumps(key).encode("ascii")
    lines = [(name, line) for name, raw in touches.get(needle[8:-1], ()) for line in _lines_with(raw, needle)]
    if not lines:
        return False
    try:
        sessions, agents, drivers = call_io_scope.memo(
            "cli-claim-own-hands", str(home), lambda: _own_hands(root, homes),
        )
    except Exception:  # noqa: BLE001 -- an unreadable fire record: whose write it was cannot be told
        return True
    spawned: dict = {}
    for name, line in lines:
        try:
            event = touch_record.decode_line(line)
        except touch_record.MalformedRecordLine:
            continue
        if (
            event.verb != touch_record.VERB_TOUCH or event.timestamp < since
            or not touch_record.kind_blocks_a_peer_commit(event.kind)
        ):
            continue
        owner = touch_record.attribute_sink(base, name)[0] if name else None
        session, agent = owner or (event.session_id, None)
        agent = agent or event.agent_id
        if (agent in agents or agent in claim_agents) if agent else (session in sessions or session in claim_sessions):
            continue
        if session in drivers or land_run._spawned_by(session, drivers, spawned):
            continue
        return True
    return False


def _record(rdir: Path, entry: dict) -> None:
    """Upsert ``entry`` into ``<rdir>/cli_writes.json`` keyed on (row, path)."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    from coordinator_core.locked_write import held_lock

    target = rdir / CLI_WRITES_FILE
    with held_lock(target, anchor_root=rdir, holder_label=OP_NAME):
        try:
            held = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = []
        kept = [e for e in held if isinstance(e, dict) and (e.get("row"), e.get("path")) != (entry["row"], entry["path"])]
        atomic_write_bytes(target, (json.dumps([*kept, entry], indent=2) + "\n").encode("utf-8"))
