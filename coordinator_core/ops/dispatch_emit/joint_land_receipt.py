"""The durable receipt of a background joint ``dispatch.land_run`` and the seam that starts one.

The receipt is ``joint-land-<ids digest>.json`` in the record dir of the sorted-first run id, written by temp file
plus ``os.replace``; the digest is over the sorted id set, so two joint sets sharing a first id never collide.
Statuses: ``started`` (claimed, worker spawned), ``running`` (worker recorded its pid), ``landed`` (``sha`` set),
``refused`` (``reason`` set). One ``joint-land-inflight-<digest>`` marker, created exclusively, keeps two starts from
spawning two workers; its content is the worker's pid. A recorded pid that is gone is a death verdict, so the
receipt is reclaimed and the landing restarted; only a marker with no pid yet is held by a short start grace.
Worker CLI (``joint_land_background.py``): ``--repo-root <root> --joint <id> <id> ...``.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

STARTED = "started"
RUNNING = "running"
LANDED = "landed"
REFUSED = "refused"
STATUSES = (STARTED, RUNNING, LANDED, REFUSED)
WORKER_MODULE = ("coordinator_core", "ops", "dispatch_emit", "joint_land_background.py")


def _ids(ids: Sequence[str]) -> list:
    return sorted(dict.fromkeys(ids))


def _digest(ids: Sequence[str]) -> str:
    return hashlib.sha256("\0".join(_ids(ids)).encode("utf-8")).hexdigest()[:12]


def _dir(root: Path, ids: Sequence[str]) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(Path(root), _ids(ids)[0])


def receipt_path(root: Path, ids: Sequence[str]) -> Path:
    """The id set's receipt file in the sorted-first run's record dir. Raises ValueError on an unsafe run id."""
    return _dir(root, ids) / f"joint-land-{_digest(ids)}.json"


def _marker_path(root: Path, ids: Sequence[str]) -> Path:
    return _dir(root, ids) / f"joint-land-inflight-{_digest(ids)}"


def read(root: Path, ids: Sequence[str]) -> Optional[dict]:
    """The id set's receipt; None when absent, unreadable or not a receipt of these ids."""
    try:
        doc = json.loads(receipt_path(root, ids).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = isinstance(doc, dict) and doc.get("status") in STATUSES and doc.get("ids") == _ids(ids)
    return doc if ok else None


def write(root: Path, ids: Sequence[str], doc: dict) -> None:
    """Replace the id set's receipt with `doc` atomically; a reader sees the old or the new file, never a torn one."""
    path = receipt_path(root, ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".joint-land-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({**doc, "ids": _ids(ids), "updated_at": time.time()}, fh, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update(root: Path, ids: Sequence[str], **fields: object) -> dict:
    """Write the receipt with `fields` merged over the current one (an absent receipt starts empty); returns it."""
    doc = {**(read(root, ids) or {}), **fields}
    write(root, ids, doc)
    return doc


def held(root: Path, ids: Sequence[str]) -> bool:
    """True when a worker provably holds the marker: its recorded pid is alive, or no pid is recorded yet and the
    marker is inside the start grace. A recorded pid that is gone, a pidless marker past the grace, and an absent
    marker are not held."""
    from coordinator_core.group_em.session_registry import pid_alive
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import INFLIGHT_START_GRACE_S

    path = _marker_path(root, ids)
    try:
        age = time.time() - path.stat().st_mtime
        pid = int(path.read_text(encoding="ascii").strip() or 0)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        pid = 0
        age = 0.0
    return pid_alive(pid) if pid > 0 else age < INFLIGHT_START_GRACE_S


def _claim(root: Path, ids: Sequence[str]) -> bool:
    """Create the marker exclusively: False when a worker that is held owns it; a dead one's marker is replaced."""
    path = _marker_path(root, ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return True
        except FileExistsError:
            if held(root, ids):
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return False
        except OSError:
            return False
    return False


def release(root: Path, ids: Sequence[str]) -> None:
    """Remove the marker; absent is fine. The worker calls this after it writes a terminal receipt."""
    try:
        _marker_path(root, ids).unlink()
    except OSError:
        pass


def record_worker_pid(root: Path, ids: Sequence[str]) -> dict:
    """The worker's first act: write its pid into the marker and mark the receipt ``running``; returns the receipt."""
    try:
        _marker_path(root, ids).write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass
    return update(root, ids, status=RUNNING, pid=os.getpid())


def _out(root: Path, ids: Sequence[str], doc: dict) -> dict:
    return {**doc, "receipt": str(receipt_path(root, ids))}


def _default_spawn(root: Path, ids: Sequence[str]) -> bool:
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    script = engine.joinpath(*WORKER_MODULE)
    return spawn_detached(str(engine), str(script), ["--repo-root", str(root), "--joint", *_ids(ids)], site_free=True)


def start(
    root: Path, ids: Sequence[str], leg_key: Optional[str] = None, spawn: Optional[Callable[[Path, list], bool]] = None,
) -> dict:
    """The receipt of the landing of `ids`, starting one when none is running or done. Returns the stored receipt,
    plus ``receipt`` (its path), when its status is landed; when it is started or running with a worker that is held;
    or when it is refused and `leg_key` is None or equals the key it recorded. Otherwise claims the marker, writes
    ``started`` carrying `leg_key`, and spawns the worker detached, so two concurrent starts spawn one worker. A
    failed spawn leaves no receipt and no marker and replies ``refused`` unstored."""
    ids = _ids(ids)
    try:
        receipt_path(root, ids)
    except ValueError as exc:
        return {"status": REFUSED, "ids": ids, "reason": str(exc)}
    doc = read(root, ids)
    if doc is not None:
        status = doc["status"]
        if status == LANDED:
            return _out(root, ids, doc)
        if status == REFUSED and (leg_key is None or doc.get("leg_key") == leg_key):
            return _out(root, ids, doc)
        if status in (STARTED, RUNNING) and held(root, ids):
            return _out(root, ids, doc)
    if not _claim(root, ids):
        return _out(root, ids, read(root, ids) or {"status": STARTED, "ids": ids, "leg_key": leg_key})
    doc = read(root, ids)
    if doc is not None and doc["status"] == LANDED:
        release(root, ids)
        return _out(root, ids, doc)
    write(root, ids, {"status": STARTED, "leg_key": leg_key, "started_at": time.time()})
    if not (spawn or _default_spawn)(Path(root), ids):
        release(root, ids)
        try:
            receipt_path(root, ids).unlink()
        except OSError:
            pass
        return {"status": REFUSED, "ids": ids, "reason": "joint land worker did not start", "leg_key": leg_key}
    return _out(root, ids, read(root, ids) or {"status": STARTED, "ids": ids, "leg_key": leg_key})
