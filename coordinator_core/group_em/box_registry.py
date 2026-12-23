"""Box registry: which boxes exist, what each can run, and the id a box stamps on its records.

A box is a settings-home root. Identity lives in ``<home>/state/group-em/box.json`` ({box_id});
the primary's registry lives in ``<primary home>/state/group-em/boxes/<box_id>.json``. Leaf
module like ``box_hold`` -- never import ``nomination``. ``local_box_id`` is one open+read and
reads "local" when no identity file exists, so every single-box record keeps its meaning.
The id is kept twice: box.json and ``<home>/machine-local/box-identity.json``. Losing one never changes the id.
``directory`` (as in ``box_hold``) is the ``state/group-em`` dir; ``home`` is a settings-home.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes

SCHEMA_VERSION = 1
KIND = "group-em-box"
LOCAL_BOX_ID = "local"
MINT_LOG_NAME = "box-identity.log"


class BoxIdentityError(OSError):
    """An identity file exists but gives no id, and no other copy does: minting would rename the box."""


def admission_session_id(requested: str | None = None) -> str:
    """The actual invoking identity; a CLI selector can confirm it, never replace it."""
    from coordinator_core.session import core

    sid = core.attributable_session_id()
    if not isinstance(sid, str) or not sid:
        raise ValueError("resource admission requires the actual invoking session identity")
    if requested is not None and requested != sid:
        raise ValueError("--session-id must match the actual invoking session identity")
    return sid


def admission_parent(session_id: str) -> dict:
    """A selected parent must come from the actual child's birth-verified host binding."""
    from coordinator_core.session import host_session_registry

    child = host_session_registry.lookup(session_id)
    if not isinstance(child, dict) or child.get("session_id") != session_id:
        raise ValueError("parent pool requires the actual child's live native registry binding")
    parent_id = child.get("parent_session_id")
    if not isinstance(parent_id, str) or parent_id == session_id:
        raise ValueError("parent pool requires recorded native child-to-parent lineage")
    parent = host_session_registry.lookup(parent_id)
    if not isinstance(parent, dict) or parent.get("session_id") != parent_id:
        raise ValueError("parent pool requires a live birth-verified parent binding")
    return parent


def _group_em_dir(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else settings_home()
    return base / "state" / "group-em"


def _identity_path(home: Optional[Path] = None) -> Path:
    return _group_em_dir(home) / "box.json"


def _identity_copy_path(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else settings_home()
    return base / "machine-local" / "box-identity.json"


def _boxes_dir(directory: Optional[Path] = None) -> Path:
    base = Path(directory) if directory is not None else _group_em_dir()
    return base / "boxes"


def _valid_id(box_id: object) -> bool:
    return (
        isinstance(box_id, str)
        and bool(box_id)
        and all(c.isalnum() or c in "-_" for c in box_id)
    )


def fold_box_id(name: str) -> str:
    """The one box-identity fold: lower-case, then a trailing ``.local`` (mDNS), then a trailing ``-lan``.
    Nothing else is stripped, so distinct boxes never fold equal; a strip that would empty the name is skipped."""
    folded = name.lower()
    for suffix in (".local", "-lan"):
        if folded.endswith(suffix) and len(folded) > len(suffix):
            folded = folded[: -len(suffix)]
    return folded


def same_box(a: object, b: object) -> bool:
    """True when ``a`` and ``b`` are strings naming one box under ``fold_box_id``."""
    return isinstance(a, str) and isinstance(b, str) and fold_box_id(a) == fold_box_id(b)


_OPEN_PAUSES_S = (0.01, 0.03, 0.06, 0.1)


def _read_identity(path: Path) -> tuple[Optional[str], Optional[dict]]:
    """``(valid box id or None, the record)``; the record is None when the file is damaged, ``{}`` when it is
    absent or holds JSON that is no record. A file that exists but cannot be opened is tried again, then raises
    its OSError.

    external-constraint: on Windows opening a file at the moment it is replaced fails with PermissionError."""
    for pause in (*_OPEN_PAUSES_S, None):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.loads(fh.read())
            break
        except FileNotFoundError:
            return None, {}
        except ValueError:
            return None, None
        except PermissionError:
            if pause is None:
                raise
            time.sleep(pause)
    if not isinstance(data, dict):
        return None, {}
    box_id = data.get("box_id")
    if _valid_id(box_id):
        return box_id, data
    return None, (None if "box_id" in data else data)


def local_box_id(home: Optional[Path] = None) -> str:
    """The box id in box.json, else in its second copy; "local" when neither gives one."""
    for path in (_identity_path, _identity_copy_path):
        try:
            box_id = _read_identity(path(home))[0]
        except OSError:
            continue
        if box_id is not None:
            return box_id
    return LOCAL_BOX_ID


def _write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, (json.dumps(record, indent=2) + "\n").encode("utf-8"))


def _log_identity(home: Optional[Path], event: str, box_id: str) -> None:
    line = {"at": time.time(), "event": event, "box_id": box_id, "pid": os.getpid(), "ppid": os.getppid(),
            "argv": [a[:200] for a in sys.argv[:4]], "cwd": os.getcwd()}
    path = _identity_copy_path(home).with_name(MINT_LOG_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def _try_log_identity(home: Optional[Path], event: str, box_id: str) -> None:
    try:
        _log_identity(home, event, box_id)
    except OSError:
        pass


def _claim_copy(path: Path, record: dict) -> str:
    """Create the second copy holding ``record`` unless one exists; return the id it holds, so racing mints agree."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".box-identity-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, indent=2) + "\n")
        try:
            os.link(tmp, path)
            return record["box_id"]
        except FileExistsError:
            held = _read_identity(path)[0]
            if held is None:
                raise BoxIdentityError(f"{path} exists but holds no box id") from None
            return held
    finally:
        os.unlink(tmp)


def ensure_identity(home: Optional[Path] = None) -> str:
    """Return the box's id; mint ``box-<uuid8>`` once, only when no identity file exists.

    A lost or damaged box.json is restored from the second copy, and a lost copy from box.json. Raises
    ``BoxIdentityError`` when a file exists but no copy gives an id, and OSError when one cannot be opened."""
    path, copy = _identity_path(home), _identity_copy_path(home)
    box_id, record = _read_identity(path)
    if box_id is not None:
        try:
            if _read_identity(copy)[0] != box_id:
                _write(copy, {"schema_version": SCHEMA_VERSION, "box_id": box_id, "minted_at": record.get("minted_at")})
        except OSError:
            pass
        return box_id
    kept, kept_record = _read_identity(copy)
    if kept is None:
        for where, rec in ((path, record), (copy, kept_record)):
            if rec is None:
                raise BoxIdentityError(f"{where} exists but holds no box id; restore it, or delete it to get a new id")
        stamp = {"schema_version": SCHEMA_VERSION, "box_id": "box-" + uuid.uuid4().hex[:8], "minted_at": time.time()}
        kept = _claim_copy(copy, stamp)
        event = "minted" if kept == stamp["box_id"] else "adopted"
        kept_record = stamp
    else:
        event = "restored"
    _write(path, {**(record or {}), "schema_version": SCHEMA_VERSION, "box_id": kept,
                  "minted_at": kept_record.get("minted_at")})
    _try_log_identity(home, event, kept)
    return kept


REMOTE_SHELLS = ("posix", "cmd")
SSH_BINARY_NAMES = frozenset({"ssh", "ssh.exe"})


def lock_dir(home: Optional[Path] = None) -> Path:
    """Directory holding the per-box cross-process lock and rate-window files."""
    return _group_em_dir(home) / "box-locks"


def transport_problem(transport: dict) -> Optional[str]:
    """Why an ssh ``transport`` row's optional ``remote_shell`` / ``ssh`` fields are unusable; else None."""
    if transport.get("kind") != "ssh":
        return None
    shell = transport.get("remote_shell", "posix")
    if shell not in REMOTE_SHELLS:
        return f"remote_shell must be one of {REMOTE_SHELLS}"
    ssh = transport.get("ssh")
    if ssh is not None and (
        not isinstance(ssh, str) or ssh.replace("\\", "/").rsplit("/", 1)[-1] not in SSH_BINARY_NAMES
    ):
        return "ssh must be a path to an ssh or ssh.exe binary"
    return None


def register(
    root,
    capability: dict,
    directory: Optional[Path] = None,
    box_id: Optional[str] = None,
    transport: Optional[dict] = None,
) -> dict:
    """Register the peer box rooted at ``root`` in the registry under ``directory``; returns the record.

    Any node registers its peers; no node is privileged. Without ``box_id`` the id is
    ``ensure_identity(root)`` (a locally readable root), so the box's own records and its registry
    row agree. A peer whose root is not locally reachable passes its ``box_id`` (and ``transport``,
    e.g. ``{kind: ssh, host, invoke}`` plus optional ``remote_shell`` ("posix" default, or "cmd" for
    a Windows far box) and ``ssh`` (pinned absolute path of the ssh binary)): nothing is minted or
    written under ``root``. Raises ValueError for an unsafe ``box_id`` or transport. Re-registering overwrites the row (capability refresh).
    """
    root_path = Path(root)
    if box_id is None:
        box_id = ensure_identity(root_path)
    elif not _valid_id(box_id):
        raise ValueError(f"invalid box id: {box_id!r}")
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "box_id": box_id,
        "root": os.fspath(root_path),
        "capability": dict(capability),
        "registered_at": time.time(),
    }
    if transport is not None:
        problem = transport_problem(transport)
        if problem:
            raise ValueError(f"invalid transport: {problem}")
        record["transport"] = dict(transport)
    _write(_boxes_dir(directory) / (box_id + ".json"), record)
    return record


def _parse(raw: str) -> Optional[dict]:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") != KIND:
        return None
    if not _valid_id(data.get("box_id")) or not isinstance(data.get("root"), str):
        return None
    if not isinstance(data.get("capability"), dict):
        return None
    return data


def read_boxes(directory: Optional[Path] = None) -> list[dict]:
    """Every well-formed registered box, sorted by box_id; malformed rows skipped. One listdir."""
    base = _boxes_dir(directory)
    try:
        names = sorted(n for n in os.listdir(base) if n.endswith(".json"))
    except OSError:
        return []
    out: list[dict] = []
    for name in names:
        try:
            with open(base / name, "r", encoding="utf-8") as fh:
                rec = _parse(fh.read())
        except OSError:
            continue
        if rec is not None:
            out.append(rec)
    return out


def box_root(box_id: str, directory: Optional[Path] = None) -> Optional[Path]:
    """The settings-home root registered for ``box_id``, or None (unknown or unsafe id). One open+read."""
    if not _valid_id(box_id):
        return None
    try:
        with open(_boxes_dir(directory) / (box_id + ".json"), "r", encoding="utf-8") as fh:
            rec = _parse(fh.read())
    except OSError:
        return None
    return Path(rec["root"]) if rec is not None else None
