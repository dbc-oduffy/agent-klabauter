"""Lines of `.coordinator-local/halts-index.jsonl`: what a folder of halt snapshots, or a minted or withdrawn
ask-spool entry, says at one stamp. The Rust engine reads it (`model/halts_index.rs`) and writes the same shapes.

Best-effort: a line that is missing costs the reader one read and changes no answer. Lines are written on macOS
only; elsewhere a reader may not trust a line made this soon after the change.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional, Union

#: What is asked of the header of a refire.
SAID = (
    "withdrawn_at",
    "withdrawn_by",
    "withdraw_reason",
    "last_error",
    "recovery_retired",
    "run_id",
    "fired",
    "fire_indeterminate",
    "minted_at",
    "spooled_at",
)
_INDEX = (".coordinator-local", "halts-index.jsonl")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")


def _writes() -> bool:
    return sys.platform == "darwin"


def stamp_of(fd: int) -> Optional[os.stat_result]:
    """What `note_entry` needs of an entry whose descriptor is closed before its rename; None where no line is made.
    Take it after the last byte is flushed."""
    if not _writes():
        return None
    try:
        return os.fstat(fd)
    except OSError:
        return None


def _append(root: Union[str, Path], line: dict) -> None:
    from coordinator_core.atomic_append import append_line

    path = Path(root).joinpath(*_INDEX)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The leading newline closes a line an earlier writer died in.
    append_line(path, b"\n" + json.dumps(line, separators=(",", ":")).encode("ascii") + b"\n", droppable=True)


def _is_open(root: Path, run_id: str) -> bool:
    """Whether the run's mark leaves it open; one that cannot be read may."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        mark = json.loads((record_dir(root, run_id) / "halted.json").read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not isinstance(mark, dict) or mark.get("status") in ("halted", "resumed")


def note_folder(root: Union[str, Path], folder: Union[str, Path]) -> None:
    """Add the line for a `.runs` folder of snapshots after a change to it. No line when a snapshot cannot be read or
    the folder changes meanwhile. Never raises."""
    if not _writes():
        return
    try:
        folder = Path(folder)
        at = os.stat(folder).st_mtime_ns
        opened, halted = [], []
        for name in sorted(os.listdir(folder)):
            run_id = name[: -len(".halt")]
            if not name.endswith(".halt") or not _RUN_ID.fullmatch(run_id):
                continue
            says = json.loads((folder / name).read_bytes().decode("utf-8"))
            if not isinstance(says, dict):
                return
            status = says.get("status")
            if status == "halted":
                halted.append(run_id)
                opened.append(run_id)
            elif status in ("landed", "closed"):
                continue
            elif status == "resumed" or _is_open(Path(root), run_id):
                opened.append(run_id)
        if os.stat(folder).st_mtime_ns != at:
            return
        _append(root, {"folder": folder.name, "at": at, "wrote": time.time_ns(), "open": opened, "halted": halted})
    except Exception:  # noqa: BLE001 - the index is a cost saver, never a writer's failure
        return


def _goes_on_from(header: dict, payload: bytes) -> Optional[str]:
    """The run a refire goes on from; None for an entry that is no refire."""
    if not header.get("recovery_event"):
        return None
    try:
        run_id = json.loads(payload.decode("utf-8"))["tool_input"]["args"]["resume_run_id"]
    except (ValueError, KeyError, TypeError):
        return None
    return run_id if isinstance(run_id, str) and run_id else None


def note_entry(
    root: Union[str, Path], final_path: Union[str, Path], fd: Union[int, os.stat_result, None], header: dict,
    payload: bytes,
) -> None:
    """Add the line for the `.minted` or `.withdrawn` entry now at `final_path`. `fd` is a descriptor of the file
    this writer put there, or its `stamp_of`, so the line never describes what a later writer put. Never raises."""
    if not _writes() or fd is None:
        return
    try:
        name = os.path.basename(os.fspath(final_path))
        if not name.endswith((".minted", ".withdrawn")):
            return
        meta = os.fstat(fd) if isinstance(fd, int) else fd
        line = {"entry": name, "is": meta.st_ino, "size": 0, "at": meta.st_mtime_ns, "wrote": time.time_ns()}
        run_id = _goes_on_from(header, payload)
        if run_id is not None:
            line["from"] = run_id
            line["header"] = {key: header[key] for key in SAID if key in header}
        _append(root, line)
    except Exception:  # noqa: BLE001 - the index is a cost saver, never a writer's failure
        return
