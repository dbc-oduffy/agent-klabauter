"""Snapshot, restore and retain a run record's Stage ancestry (manifest, run-stage, receipt bytes).

`snapshot` reads the three files, `restore` makes each byte-identical to a snapshot (deleting one absent
at snapshot time), `retain` writes the snapshot to `<record>/stage-ancestry/<manifest-sha12>.json`, and
`find` loads a retained one by sha prefix. In-process file ops only; no git, no subprocess.

invariant: a caller that stages between `snapshot` and `restore`/`retain` holds `hold(record)` across the
whole window. The lock is the record's run-stage RLock (`ask_contract._locks_run_stage`), re-entrant, so
the stage's own `write_run_stage_at` calls inside the hold do not deadlock; per-call locking alone would
let a peer stamp land between snapshot and restore and be clobbered.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Generator, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit.ask_stage_receipt import MANIFEST_NAME, RECEIPT_NAME

RUN_STAGE_NAME = "run-stage.json"
ANCESTRY_DIR = "stage-ancestry"
SHA_PREFIX_LEN = 12


@dataclass(frozen=True)
class Snapshot:
    """Bytes of the record's manifest, run-stage and receipt files; None where the file was absent."""

    manifest: Optional[bytes]
    run_stage: Optional[bytes]
    receipt: Optional[bytes]
    taken_at: str = ""

    @property
    def manifest_sha256(self) -> Optional[str]:
        """Hex sha256 of the manifest bytes, None when the manifest was absent."""
        return None if self.manifest is None else hashlib.sha256(self.manifest).hexdigest()


@contextlib.contextmanager
def hold(record: Path) -> Generator[None]:
    """Hold the record's run-stage lock (the one `write_run_stage_at` takes); re-entrant."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    key = os.path.abspath(str(record))
    with ask_contract._RUN_STAGE_LOCKS_GUARD:
        lock = ask_contract._RUN_STAGE_LOCKS.setdefault(key, threading.RLock())
    with lock:
        yield


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def snapshot(record: Path) -> Snapshot:
    """Read manifest.json, run-stage.json and stage-receipt.json of `record` under the run-stage lock."""
    record = Path(record)
    with hold(record):
        return Snapshot(
            manifest=_read(record / MANIFEST_NAME),
            run_stage=_read(record / RUN_STAGE_NAME),
            receipt=_read(record / RECEIPT_NAME),
            taken_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )


def _put(path: Path, data: Optional[bytes]) -> None:
    if data is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    if _read(path) == data:
        return
    atomic_write_bytes(path, data, preserve_mode=False)


def restore(record: Path, snap: Snapshot) -> None:
    """Make each of the three files byte-identical to `snap`, deleting one that `snap` holds as absent."""
    record = Path(record)
    with hold(record):
        _put(record / MANIFEST_NAME, snap.manifest)
        _put(record / RUN_STAGE_NAME, snap.run_stage)
        _put(record / RECEIPT_NAME, snap.receipt)


def _b64(data: Optional[bytes]) -> Optional[str]:
    return None if data is None else base64.b64encode(data).decode("ascii")


def _unb64(text: object) -> Optional[bytes]:
    return None if text is None else base64.b64decode(str(text))


def retain(record: Path, snap: Snapshot) -> Path:
    """Write `snap` to `<record>/stage-ancestry/<manifest-sha12>.json` (same sha overwrites) and return it.
    Raises ValueError when `snap` holds no manifest: ancestry is keyed by the manifest it pins."""
    sha = snap.manifest_sha256
    if sha is None:
        raise ValueError("cannot retain a snapshot with no manifest")
    body = {
        "manifest_b64": _b64(snap.manifest),
        "run_stage_b64": _b64(snap.run_stage),
        "receipt_b64": _b64(snap.receipt),
        "manifest_sha256": sha,
        "taken_at": snap.taken_at,
    }
    path = Path(record) / ANCESTRY_DIR / f"{sha[:SHA_PREFIX_LEN]}.json"
    text = json.dumps(body, sort_keys=True, ensure_ascii=True) + "\n"
    atomic_write_bytes(path, text.encode("ascii"), preserve_mode=False)
    return path


def find(record: Path, sha_prefix: str) -> Optional[Snapshot]:
    """The retained Snapshot whose manifest sha256 starts with `sha_prefix` (at least 4 hex chars), or None
    when none is retained or the retained file is unreadable."""
    prefix = (sha_prefix or "").strip().lower()
    if len(prefix) < 4:
        return None
    if not all(c in "0123456789abcdef" for c in prefix):
        return None
    folder = Path(record) / ANCESTRY_DIR
    if len(prefix) >= SHA_PREFIX_LEN:
        names = [folder / f"{prefix[:SHA_PREFIX_LEN]}.json"]
    else:
        try:
            names = sorted(p for p in folder.glob("*.json"))
        except OSError:
            return None
    for path in names:
        try:
            body = json.loads(path.read_text(encoding="ascii"))
            sha = str(body["manifest_sha256"])
            if not sha.startswith(prefix):
                continue
            manifest = _unb64(body.get("manifest_b64"))
            if manifest is None or hashlib.sha256(manifest).hexdigest() != sha:
                continue
            return Snapshot(
                manifest=manifest,
                run_stage=_unb64(body.get("run_stage_b64")),
                receipt=_unb64(body.get("receipt_b64")),
                taken_at=str(body.get("taken_at", "")),
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None
