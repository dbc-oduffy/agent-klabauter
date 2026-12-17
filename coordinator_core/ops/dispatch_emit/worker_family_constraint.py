"""coordinator_core.ops.dispatch_emit.worker_family_constraint -- which worker families a repo's or ask's runs may not use.

Three sources union into one forbidden set: the repo file `.coordinator/worker-families.json`, the env
`COORDINATOR_WORKER_FORBID` (a comma list, carried to fired children) and an in-process per-ask binding.
Every malformed source raises `WorkerFamilyForbidden` (fail closed); an absent file and an empty env forbid nothing.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
from pathlib import Path
from typing import Generator, Iterable, Optional

WORKER_FAMILIES_FILE = ".coordinator/worker-families.json"
FORBID_ENV = "COORDINATOR_WORKER_FORBID"
NATIVE_FAMILY = "claude"

_ASK_FORBID: contextvars.ContextVar[frozenset] = contextvars.ContextVar("ask_worker_forbid", default=frozenset())


class WorkerFamilyForbidden(ValueError):
    """A worker family is forbidden, a constraint source is malformed, or no allowed family remains."""

    code = "worker-family-forbidden"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.reason = message


def _known() -> tuple:
    from coordinator_core.ops.dispatch_emit.stage_family import FAMILIES

    return tuple(FAMILIES)


def _validated(names: Iterable, source: str) -> frozenset:
    known = _known()
    out = set()
    for name in names:
        if not isinstance(name, str) or name.strip().lower() not in known:
            raise WorkerFamilyForbidden(
                f"worker-family-forbidden: {source} names unknown family {name!r}; known: {', '.join(known)}"
            )
        out.add(name.strip().lower())
    return frozenset(out)


def _file_forbid(repo_root: Optional[Path]) -> frozenset:
    if repo_root is None:
        return frozenset()
    path = Path(repo_root) / WORKER_FAMILIES_FILE
    if not path.is_file():
        return frozenset()
    source = WORKER_FAMILIES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerFamilyForbidden(f"worker-family-forbidden: {source} is unreadable: {exc}") from exc
    return parse_constraint(data, source)


def parse_constraint(data: object, source: str) -> frozenset:
    """The forbidden set a `{"forbid": [..]}` or `{"mode": "native-only"}` document names; raises on any other shape."""
    if not isinstance(data, dict):
        raise WorkerFamilyForbidden(f"worker-family-forbidden: {source} must be a JSON object")
    extra = set(data) - {"forbid", "mode"}
    if extra:
        raise WorkerFamilyForbidden(f"worker-family-forbidden: {source} has unknown keys {sorted(extra)}")
    out: frozenset = frozenset()
    if "forbid" in data:
        forbid = data["forbid"]
        if not isinstance(forbid, list):
            raise WorkerFamilyForbidden(f"worker-family-forbidden: {source} `forbid` must be a list")
        out |= _validated(forbid, source)
    if "mode" in data:
        if data["mode"] != "native-only":
            raise WorkerFamilyForbidden(f"worker-family-forbidden: {source} mode {data['mode']!r} is not `native-only`")
        out |= frozenset(f for f in _known() if f != NATIVE_FAMILY)
    return out


def _env_forbid() -> frozenset:
    raw = os.environ.get(FORBID_ENV, "")
    names = [p.strip() for p in raw.split(",") if p.strip()]
    return _validated(names, FORBID_ENV)


def _sources(repo_root: Optional[Path]) -> list:
    return [
        (WORKER_FAMILIES_FILE, _file_forbid(repo_root)),
        (FORBID_ENV, _env_forbid()),
        ("ask worker_families", _ASK_FORBID.get()),
    ]


@contextlib.contextmanager
def bind_ask_forbid(families: object) -> Generator[None, None, None]:
    """Bind a per-ask forbidden set for the in-process block; None or empty binds nothing.

    `families` is a list of family names or a `{"forbid": [..]}` / `{"mode": "native-only"}` document. Raises
    WorkerFamilyForbidden when malformed. In-process only: a spawned child sees it only through FORBID_ENV."""
    if not families:
        yield
        return
    forbidden = parse_constraint(families, "ask worker_families") if isinstance(families, dict) else _validated(
        families if isinstance(families, (list, tuple, set, frozenset)) else [families], "ask worker_families"
    )
    token = _ASK_FORBID.set(_ASK_FORBID.get() | forbidden)
    try:
        yield
    finally:
        _ASK_FORBID.reset(token)


def repo_file_forbid(repo_root: Optional[Path]) -> list:
    """The sorted families `repo_root`'s `.coordinator/worker-families.json` forbids; raises on a malformed file.

    A submit binds these into the per-ask set so script composition, which reads the file only at the engine root,
    still honours the asking repo's constraint."""
    return sorted(_file_forbid(repo_root))


def ask_forbidden() -> list:
    """The sorted per-ask forbidden families bound in this context, for carrying on a queued or returned fire."""
    return sorted(_ASK_FORBID.get())


def forbidden_families(repo_root: Optional[Path]) -> frozenset:
    """Union of the repo file, FORBID_ENV and the per-ask binding; raises WorkerFamilyForbidden on a malformed source."""
    out: frozenset = frozenset()
    for _, fams in _sources(repo_root):
        out |= fams
    return out


def allowed(family: str, repo_root: Optional[Path]) -> bool:
    """True when `family` is not forbidden for `repo_root`; raises WorkerFamilyForbidden on a malformed source."""
    return str(family).strip().lower() not in forbidden_families(repo_root)


def constrain(family: str, repo_root: Optional[Path], *, preference: tuple = (NATIVE_FAMILY,)) -> tuple:
    """(family, None) when `family` is allowed; else (alt, "worker-family-forbidden: <family> by <source>") for the
    first allowed member of `preference`; raises WorkerFamilyForbidden when none is allowed."""
    fam = str(family).strip().lower()
    sources = _sources(repo_root)
    forbidden = frozenset().union(*(f for _, f in sources))
    if fam not in forbidden:
        return family, None
    by = next(name for name, fams in sources if fam in fams)
    reason = f"worker-family-forbidden: {fam} by {by}"
    for alt in preference:
        if alt not in forbidden:
            return alt, reason
    raise WorkerFamilyForbidden(f"{reason}; no allowed family among {', '.join(preference) or 'none'}")
