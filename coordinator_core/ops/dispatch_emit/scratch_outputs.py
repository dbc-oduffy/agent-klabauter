"""Plan-row `scratch_outputs:` entries: parse, validate and resolve untracked evidence paths.

Pure: no spawn, no settings read at parse time. An entry is `<root>:<rel>` where
root is `scratch_root` (settings key `paths.scratch_root`) or `run_dir` (the row's
per-run sidecar directory). A scratch output is never a tracked write.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Callable, NamedTuple, Optional, Sequence

ROOTS = ("scratch_root", "run_dir")
SCRATCH_ROOT_KEY = "paths.scratch_root"

_DRIVE = re.compile(r"^[A-Za-z]:")


class ScratchOutputError(ValueError):
    """A scratch_outputs entry is malformed or cannot be resolved; names the row and entry."""


class ScratchOutput(NamedTuple):
    """One validated entry: `root` is a member of ROOTS, `rel` a root-relative POSIX path."""

    root: str
    rel: str


def _refuse(row_id: str, entry: object, why: str) -> ScratchOutputError:
    return ScratchOutputError(f"row {row_id!r} scratch_outputs entry {entry!r}: {why}")


def _parse_one(row_id: str, entry: object) -> ScratchOutput:
    if not isinstance(entry, str):
        raise _refuse(row_id, entry, "not a string")
    root, sep, rel = entry.partition(":")
    if not sep or root not in ROOTS:
        raise _refuse(row_id, entry, f"missing or unknown root; expected one of {ROOTS} as '<root>:<rel>'")
    if not rel or rel.endswith(("/", "\\")):
        raise _refuse(row_id, entry, "empty path or trailing separator; name a file")
    if rel.startswith(("/", "\\")) or _DRIVE.match(rel):
        raise _refuse(row_id, entry, "absolute path or drive letter")
    norm = rel.replace("\\", "/")
    parts = PurePosixPath(norm).parts
    if ".." in parts:
        raise _refuse(row_id, entry, "'..' part")
    if not parts or norm.split("/")[-1] == ".":
        raise _refuse(row_id, entry, "names a directory, not a file")
    if ":" in norm:
        raise _refuse(row_id, entry, "':' in path")
    return ScratchOutput(root, norm)


def parse(row_id: str, raw: Optional[Sequence[object]]) -> tuple:
    """Validate a row's raw `scratch_outputs` list into a tuple of ScratchOutput.

    Raises ScratchOutputError naming the row and entry on any malformed entry.
    """
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise _refuse(row_id, raw, "scratch_outputs is not a list")
    return tuple(_parse_one(row_id, e) for e in raw)


def _checked_suffix() -> str:
    """`; checked: <dir>, <dir>` naming every registry dir the read tried; empty if unresolvable."""
    try:
        from coordinator_core import machine_resolver

        return "; checked: " + ", ".join(str(d) for d in machine_resolver.registry_dirs_checked())
    except (ImportError, OSError, RuntimeError):
        return ""


def resolve(entry: ScratchOutput, *, run_dir: Path, get: Optional[Callable[[str], Optional[str]]] = None) -> Path:
    """Return the absolute path of `entry`, guaranteed to stay under its root after symlink resolution.

    `scratch_root` reads `paths.scratch_root` through `machine_resolver.registry_get`
    (or `get`); an unset key raises ScratchOutputError("settings-key-missing: ...").
    """
    if entry.root == "run_dir":
        base = Path(run_dir)
    elif entry.root == "scratch_root":
        if get is None:
            from coordinator_core import machine_resolver

            get = machine_resolver.registry_get
        raw = get(SCRATCH_ROOT_KEY)
        if not raw:
            raise ScratchOutputError(f"settings-key-missing: {SCRATCH_ROOT_KEY}{_checked_suffix()}")
        base = Path(raw)
    else:
        raise ScratchOutputError(f"scratch_outputs entry {entry!r}: unknown root")
    base_resolved = base.resolve()
    target = (base_resolved / entry.rel).resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise ScratchOutputError(
            f"scratch_outputs entry {entry.root}:{entry.rel}: resolves to {target}, outside {base_resolved}"
        )
    return target
