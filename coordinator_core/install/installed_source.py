"""Which source commit the installed engine was built from, so that an install never goes back unasked.

`<settings-home>/install/engine-source.json` holds the source commit and the publish time of the engine that was
installed last. A clone brings its own in `_engine_source_head` and `_engine_published_at`. Only the publish time
orders two engines: a published clone has no history of its source.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Sequence

from coordinator_core.install.write_surface import ShapedClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.warm.skew import (
    ENGINE_SOURCE_HEAD_FILENAME,
    ENGINE_STAMP_FILENAME,
    read_engine_published_at,
    read_engine_source_head,
    read_engine_stamp_sha,
)

OVERRIDE = "--replace-newer-engine"
_STAMP_FILES = (ENGINE_STAMP_FILENAME, ENGINE_SOURCE_HEAD_FILENAME)

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="installed-source",
    source_module="coordinator_core.install.installed_source",
    clauses=(
        ShapedClause(
            discovered_by="record (settings_home / 'install' / 'engine-source.json')",
            entry_template=WriteSurfaceEntry(kind="file-path", path="<settings-home>/install/engine-source.json"),
        ),
    ),
)


class Source(NamedTuple):
    commit: str
    published_at: datetime
    where: str


def record_path(home: Path) -> Path:
    return Path(home) / "install" / "engine-source.json"


def offered(engine_root: Path) -> Optional[Source]:
    """What the clone at `engine_root` holds; None for a source tree or a clone that does not say."""
    commit = read_engine_source_head(engine_root) or read_engine_stamp_sha(engine_root)
    published_at = read_engine_published_at(engine_root)
    return Source(commit, published_at, str(engine_root)) if commit and published_at else None


def recorded(home: Path) -> Optional[Source]:
    try:
        row = json.loads(record_path(home).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(row["published_at"].replace("Z", "+00:00"))
        at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
        return Source(str(row["source"]), at, str(row.get("engine_root") or record_path(home)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def has_unrecorded_program(home: Path) -> bool:
    """Whether `agent-klabauter install` put a program into this home and no readable record says which.

    A ledger that is there and cannot be read counts: only that program writes it. One written for another
    settings home does not.
    """
    if recorded(home) is not None:
        return False
    try:
        ledger = json.loads((Path(home) / "install" / "ledger.json").read_text(encoding="utf-8"))
        homes = ledger.get("homes")
        if homes is not None:
            real, given = homes[0]
            here = Path(home).resolve()
            if Path(real) != here and Path(given).resolve() != here:
                return False
        return any(str(entry.get("id", "")).startswith("programs/") for entry in ledger["entries"])
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return True


def _when(at: Optional[datetime]) -> str:
    return f"{at:%Y-%m-%d %H:%M}Z" if at else "at an unknown time"


def refusal(engine_roots: Sequence[Path], home: Path, registered: Optional[Path] = None) -> Optional[str]:
    """Why the first of `engine_roots` that must not be installed must not. None when all may be.

    A root with neither `_engine_stamp` nor `_engine_source_head` is a source tree and is not compared. A stamped root
    that lacks its commit or publish time cannot be shown to be current, so it is refused.
    """
    unrecorded = has_unrecorded_program(home)
    held = [one for one in (recorded(home), offered(registered) if registered else None) if one]
    old = max(held, key=lambda one: one.published_at, default=None)
    for root in engine_roots:
        if not any((Path(root) / "coordinator_core" / name).is_file() for name in _STAMP_FILES):
            continue
        commit = read_engine_source_head(root) or read_engine_stamp_sha(root)
        published_at = read_engine_published_at(root)
        this = f"source commit {commit or 'unknown'}, published {_when(published_at)}"
        if unrecorded:
            head = f"the engine in {root} must not replace the installed one, which came from `agent-klabauter install`."
            installed = "source commit unknown"
        elif old is None or (commit and (old.commit == commit or (published_at and old.published_at <= published_at))):
            continue
        else:
            older = commit and published_at
            head = (
                f"the engine in {root} is older than the installed one."
                if older
                else f"the engine in {root} cannot be shown to be as new as the installed one."
            )
            installed = f"source commit {old.commit}, published {_when(old.published_at)} ({old.where})"
        return (
            f"{head}\n"
            f"  installed: {installed}\n"
            f"  this one:  {this}\n"
            f"  Nothing was changed. Update the clone (git -C {root} pull), or pass {OVERRIDE} to go back on purpose."
        )
    return None


def record(engine_root: Path, home: Path) -> Optional[Source]:
    """Remember what was installed. A source tree leaves no record."""
    from coordinator_core.install.substrate import _refuse_machine_mutation

    new = offered(engine_root)
    path = record_path(home)
    if new is None or _refuse_machine_mutation(str(path), what="record the installed engine", check_temp_path=False):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"schema_version": 1, "source": new.commit, "published_at": new.published_at.isoformat(), "engine_root": new.where}
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        fresh.write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        os.replace(fresh, path)
    finally:
        fresh.unlink(missing_ok=True)
    return new


def forget(home: Path) -> None:
    """Remove the record; a missing one is fine."""
    from coordinator_core.install.substrate import _refuse_machine_mutation

    path = record_path(home)
    if not _refuse_machine_mutation(str(path), what="forget the installed engine", check_temp_path=False):
        path.unlink(missing_ok=True)
