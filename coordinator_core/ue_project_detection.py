"""The one answer to "is this repo an Unreal Engine project?".

Invariant: the declaration decides (`declared_ue`); a `*.uproject` file at the repo root decides only
when the repo declares nothing. Never a `.uplugin`, a walk below the root, or anything the
box has installed. Every detector routes through `ue_evidence`. Stdlib only, no subprocess.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
from collections.abc import Generator
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core.resolve_validation_cmd import _extract_frontmatter

UE_DECLARED_VALUES: frozenset[str] = frozenset({"unreal", "unreal-engine"})

_KEY_RE = re.compile(r"^(project_type|project_subtypes)\s*:\s*(.*)$")


def _scalar(raw: str) -> str:
    val = raw.strip()
    if val[:1] in ("'", '"'):
        end = val.find(val[0], 1)
        return val[1:end] if end > 0 else val[1:]
    return val.split(" #", 1)[0].strip()


def _flow_items(raw: str) -> list[str]:
    inner = raw.split("#", 1)[0].strip()[1:]
    inner = inner.rsplit("]", 1)[0]
    return [s for s in (_scalar(p) for p in inner.split(",")) if s]


LOCAL_MD_RELPATH = "coordinator.local.md"


class Declaration(NamedTuple):
    """One coordinator.local.md declaration: `project_type`, `project_subtypes`, winning file."""

    project_type: str | None
    project_subtypes: tuple[str, ...]
    source_file: Path

    @property
    def ue(self) -> bool:
        return any(v in UE_DECLARED_VALUES for v in (self.project_type, *self.project_subtypes))


def declared_project(root: str | os.PathLike) -> Declaration | None:
    """The declaration in `<root>/coordinator.local.md` (the only declaration file), else None."""
    return _declaration_in(Path(root) / LOCAL_MD_RELPATH)


def declared_ue(root: str | os.PathLike) -> bool | None:
    """Whether `<root>/coordinator.local.md` declares UE.

    None: the file is unreadable or declares neither project_type nor project_subtypes. True: project_type or a
    project_subtypes entry is `unreal` or `unreal-engine`. False: any other declaration.
    """
    found = declared_project(root)
    return None if found is None else found.ue


def root_uprojects(root: str | os.PathLike) -> list[str]:
    """Names of the `*.uproject` files at `root` itself, sorted; empty when unreadable."""
    try:
        with os.scandir(root) as it:
            return sorted(e.name for e in it if e.name.lower().endswith(".uproject") and e.is_file())
    except OSError:
        return []


_ANSWERS: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("ue_evidence_memo", default=None)


@contextlib.contextmanager
def repo_kind_scope() -> Generator[None, None, None]:
    """Reuse one `ue_evidence` answer per root for the block (one emit or compose, during which no repo changes kind); nested scopes share the outer one."""
    if _ANSWERS.get() is not None:
        yield
        return
    token = _ANSWERS.set({})
    try:
        yield
    finally:
        _ANSWERS.reset(token)


def ue_evidence(root: str | os.PathLike) -> str:
    """Root-relative file that makes `root` an Unreal repo: its declaration, else its root .uproject; "" when not one."""
    answers = _ANSWERS.get()
    if answers is None:
        return _read_evidence(root)
    key = os.fspath(root)
    if key not in answers:
        answers[key] = _read_evidence(root)
    return answers[key]


def _read_evidence(root: str | os.PathLike) -> str:
    declared = declared_project(root)
    if declared is not None:
        return declared.source_file.relative_to(Path(root)).as_posix() if declared.ue else ""
    return next(iter(root_uprojects(root)), "")


def is_ue_repo(root: str | os.PathLike) -> bool:
    return bool(ue_evidence(root))


def _declaration_in(path: Path) -> Declaration | None:
    try:
        if not path.is_file():
            return None
        fm = _extract_frontmatter(path)
    except OSError:
        return None

    types: list[str] = []
    subtypes: list[str] = []
    lines = fm.splitlines()
    i = 0
    while i < len(lines):
        m = _KEY_RE.match(lines[i])
        i += 1
        if not m:
            continue
        key, rest = m.group(1), m.group(2).strip()
        values = types if key == "project_type" else subtypes
        if rest.startswith("["):
            values.extend(_flow_items(rest))
        elif rest and not rest.startswith("#"):
            val = _scalar(rest)
            if val:
                values.append(val)
        elif key == "project_subtypes":
            while i < len(lines):
                item = lines[i].strip()
                if not item.startswith("-"):
                    break
                val = _scalar(item[1:])
                if val:
                    values.append(val)
                i += 1
    if not types and not subtypes:
        return None
    return Declaration(types[0] if types else None, tuple(types[1:] + subtypes), path)
