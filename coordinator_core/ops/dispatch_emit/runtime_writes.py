"""Plan-row `runtime_writes:` entries: parse, enumerate configured roots and resolve exact grants.

A runtime write is an exact absolute path (a trailing separator names a directory) that a worker may
write under `paths.scratch_root` or a `stores.<name>.path` root. It is never a tracked write: it stays
out of `writes:`, the commit pathspec and the cross-repo check. Parse is pure; roots are read at emit time.
"""
from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Optional, Sequence

SCRATCH_ROOT_KEY = "paths.scratch_root"
_STORE_KEY = re.compile(r"^stores\.(?P<name>.+)\.path$")
_DRIVE_ABS = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVE_ANY = re.compile(r"^[A-Za-z]:")


class RuntimeWriteError(ValueError):
    """A runtime_writes entry is malformed, no root is configured, or the entry is under no configured root."""


def _refuse(row_id: str, entry: object, why: str) -> RuntimeWriteError:
    return RuntimeWriteError(f"row {row_id!r} runtime_writes entry {entry!r}: {why}")


def _is_absolute(entry: str) -> bool:
    return entry.startswith(("/", "\\")) or bool(_DRIVE_ABS.match(entry))


def _parse_one(row_id: str, entry: object) -> str:
    if not isinstance(entry, str) or not entry.strip():
        raise _refuse(row_id, entry, "not a non-empty string")
    if not _is_absolute(entry):
        raise _refuse(row_id, entry, "not an absolute path; name an exact path under a configured root")
    if ".." in PurePosixPath(entry.replace("\\", "/")).parts:
        raise _refuse(row_id, entry, "'..' part")
    return entry


def parse(row_id: str, raw: Optional[Sequence[object]]) -> tuple:
    """Validate a row's raw `runtime_writes` list into a tuple of absolute path strings.

    Shape only, no settings read. Raises RuntimeWriteError naming the row and entry.
    """
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise _refuse(row_id, raw, "runtime_writes is not a list")
    return tuple(_parse_one(row_id, e) for e in raw)


def configured_roots(
    *,
    get: Optional[Callable[[str], Optional[str]]] = None,
    flat: Optional[Mapping[str, object]] = None,
) -> dict:
    """Return `{settings key: Path}` for `paths.scratch_root` and every `stores.<name>.path` that is set.

    `paths.scratch_root` is read through `machine_resolver.registry_get` (or `get`), which sees the
    concern-file layer; `stores.*` keys are enumerated from `machine_resolver.merged_flat_registry()`
    (or `flat`), which skips that layer and so cannot supply the scratch root.
    """
    if get is None or flat is None:
        from coordinator_core import machine_resolver

        get = get or machine_resolver.registry_get
        flat = machine_resolver.merged_flat_registry() if flat is None else flat
    roots: dict = {}
    scratch = get(SCRATCH_ROOT_KEY)
    if scratch:
        roots[SCRATCH_ROOT_KEY] = Path(scratch)
    for key in sorted(flat):
        value = flat[key]
        if _STORE_KEY.match(key) and isinstance(value, str) and value:
            roots[key] = Path(value)
    return roots


def _canon(path: str) -> str:
    """Absolute POSIX-spelled path with `.`/`//` collapsed; symlinks resolved where the host can."""
    text = path.replace("\\", "/")
    if _DRIVE_ANY.match(text) and os.name != "nt":
        return posixpath.normpath(text)
    return Path(path).resolve().as_posix()


def _under(candidate: str, root: str) -> bool:
    if _DRIVE_ANY.match(root):
        candidate, root = candidate.casefold(), root.casefold()
    return candidate == root or candidate.startswith(root.rstrip("/") + "/")


def _is_filesystem_root(canon: str) -> bool:
    """True for `/` or a bare drive root: a root that broad grants nothing."""
    return canon == "/" or bool(re.fullmatch(r"[A-Za-z]:/?", canon))


def resolve(row_id: str, entries: Sequence[str], *, roots: Optional[Mapping[str, Path]] = None) -> list:
    """Return each entry as a resolved POSIX path (a directory grant keeps a trailing `/`).

    Raises RuntimeWriteError("settings-key-missing: ...") when no root is configured, and a
    RuntimeWriteError naming the row, the entry and the root keys checked when an entry is under none.
    """
    if not entries:
        return []
    if roots is None:
        roots = configured_roots()
    if not roots:
        raise RuntimeWriteError(
            f"settings-key-missing: {SCRATCH_ROOT_KEY} / stores.<name>.path "
            f"(row {row_id!r} declares runtime_writes but no machine-local root is configured)"
        )
    canon_roots = {key: _canon(str(path)) for key, path in roots.items()}
    canon_roots = {k: v for k, v in canon_roots.items() if not _is_filesystem_root(v)}
    out = []
    for entry in entries:
        shaped = _parse_one(row_id, entry)
        target = _canon(shaped)
        if not any(_under(target, root) for root in canon_roots.values()):
            checked = ", ".join(f"{k}={v}" for k, v in sorted(canon_roots.items()))
            raise _refuse(row_id, entry, f"resolves to {target}, under no configured root; checked: {checked}")
        out.append(target + "/" if shaped.endswith(("/", "\\")) and not target.endswith("/") else target)
    return out
