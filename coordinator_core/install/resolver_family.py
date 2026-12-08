"""Pure-stat checker for the settings-home resolver family and its remedy command.

Names every (name, form) a settings-home ``bin`` directory must hold; spawns nothing.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

_WINDOWS_FORMS: tuple = ("", ".cmd", ".exe")
_POSIX_FORMS: tuple = ("",)

# invariant: platform-localize ships `.py` + `.cmd` and no bare file; requiring it would fail every install.
_FORMS_WITHOUT_BARE: frozenset = frozenset({"platform-localize"})


@dataclass(frozen=True)
class MissingForm:
    """One absent form: ``name`` + ``form`` suffix ("" , ".cmd" or ".exe") and its expected ``path``."""

    name: str
    form: str
    path: Path


def REQUIRED_FORMS(is_windows: bool) -> tuple:  # noqa: N802
    """Suffixes every served name must have: ("", ".cmd", ".exe") on Windows, ("",) on POSIX."""
    return _WINDOWS_FORMS if is_windows else _POSIX_FORMS


def required_forms_for(name: str, is_windows: bool) -> tuple:
    """``REQUIRED_FORMS`` minus the bare form for names that ship no bare file."""
    forms = REQUIRED_FORMS(is_windows)
    if name in _FORMS_WITHOUT_BARE:
        return tuple(f for f in forms if f != "")
    return forms


def reserved_names() -> frozenset:
    """The reserved agent-helper names, read from ``substrate._AGENT_HELPER_RESERVED_NAMES``."""
    from coordinator_core.install import substrate

    return frozenset(substrate._AGENT_HELPER_RESERVED_NAMES)


def expected_names(
    engine_root: Optional[Path], names: Optional[Iterable[str]] = None
) -> frozenset:
    """``names`` (default: every reserved name) narrowed to what ``engine_root`` serves.

    A name the engine does not serve has its ``.exe`` retired by design, so it is not
    expected. With no engine root, or one that is not a stamped engine root, nothing is
    narrowed.
    """
    pool = frozenset(reserved_names() if names is None else names)
    if engine_root is None:
        return pool
    from coordinator_core.install import door_install
    from coordinator_core.warm.engine_root import is_engine_root

    if not is_engine_root(Path(engine_root)):
        return pool
    return frozenset(
        n for n in pool if door_install.engine_carries_entrypoint_script(Path(engine_root), n)
    )


def missing_forms(
    bin_dir: Path, names: Iterable[str], *, is_windows: bool
) -> "list[MissingForm]":
    """Every (name, form) under ``bin_dir`` that is absent, sorted by name then form.

    Uses ``Path.exists`` only; a POSIX host checks the bare form alone.
    """
    bin_dir = Path(bin_dir)
    out: "list[MissingForm]" = []
    for name in sorted(set(names)):
        for form in required_forms_for(name, is_windows):
            path = bin_dir / f"{name}{form}"
            if not path.exists():
                out.append(MissingForm(name=name, form=form, path=path))
    return out


def _quote_if_spaced(value: object) -> str:
    """Double-quote a path containing whitespace; valid in POSIX shells, cmd and PowerShell."""
    text = str(value)
    return f'"{text}"' if any(c.isspace() for c in text) else text


def remedy_command(engine_root: Optional[Path]) -> str:
    """The command that rewrites the family: ``<python> -m coordinator_core.install.substrate --engine-root <root>``.

    With ``engine_root`` None the placeholder ``<path-to-engine-root>`` is used and the
    string says the engine root is unresolved.
    """
    base = f"{_quote_if_spaced(sys.executable)} -m coordinator_core.install.substrate --engine-root"
    if engine_root is None:
        return f"{base} <path-to-engine-root> (engine root unresolved)"
    return f"{base} {_quote_if_spaced(engine_root)}"
