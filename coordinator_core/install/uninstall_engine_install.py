"""coordinator_core.install.uninstall_engine_install -- the engine-uninstall leg.

Purpose: finds and removes the editable ``coordinator_core`` / ``coordinator_whoami`` install from
whichever interpreter holds it (a python.org framework build and a Homebrew python can both exist
on one machine), and answers which interpreter still holds ``coordinator_core`` so a scheduled
job can name one that imports it.

Public surface:

    def candidate_interpreters(environ=None) -> list[str]: ...
    def interpreter_minor(interpreter: str) -> Optional[tuple[int, int]]: ...
    def find_editable_installs(candidates=None) -> list[EditableInstall]: ...
    def holds_engine_install(interpreter: str) -> bool: ...
    def resolve_engine_interpreter(candidates=None) -> Optional[str]: ...
    def remove_editable_installs(candidates=None) -> bool: ...   # the FULL_REMOVE_LEGS leg

Negative-spec: discovery spawns nothing (one directory read per site-packages); only the
coordinator's own editable-install artifacts are removed (``__editable__`` ``.pth``/finder files,
``.egg-link`` files, and the ``dist-info`` of an install with no real package directory beside it);
no ``pip uninstall``, no interpreter removal. An explicit ``candidates`` argument, or the
``COORDINATOR_UNINSTALL_INTERPRETERS`` env var (``os.pathsep``-joined), replaces discovery.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

from coordinator_core.install.substrate import _refuse_machine_mutation
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="uninstall-engine-install",
    source_module="coordinator_core.install.uninstall_engine_install",
    clauses=(
        StaticClause(
            effect="delete",
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<interpreter-site-packages>/__editable__.coordinator_*",
                    effect="delete",
                    reason=(
                        "remove_editable_installs: deletes the editable coordinator_core / "
                        "coordinator_whoami .pth, finder, .egg-link and dist-info artifacts from "
                        "each interpreter that holds them"
                    ),
                ),
            ),
        ),
    ),
)

INTERPRETERS_ENV = "COORDINATOR_UNINSTALL_INTERPRETERS"
PACKAGES = ("coordinator_core", "coordinator_whoami")

_LEG = "remove-engine-install"
_EDITABLE_FILE = re.compile(r"^__editable__[._]+coordinator[_-](core|whoami)(?:[-_]\d.*|\.pth)$", re.IGNORECASE)
_EGG_LINK = re.compile(r"^coordinator[_-](core|whoami)\.egg-link$", re.IGNORECASE)
_DIST_INFO = re.compile(r"^coordinator[_-](core|whoami)-[^/\\]+\.dist-info$", re.IGNORECASE)
_VERSIONED = re.compile(r"^python(\d+)\.(\d+)(?:\.exe)?$", re.IGNORECASE)
_PATH_NAMES = ("python3", "python", "python3.exe", "python.exe")


@dataclass(frozen=True)
class EditableInstall:
    """One site-packages directory holding removable engine artifacts for ``interpreter``."""

    interpreter: str
    site_dir: Path
    artifacts: tuple[Path, ...]


@dataclass(frozen=True)
class _SiteScan:
    site_dir: Path
    removable: tuple[Path, ...]
    holds_core: bool


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


def candidate_interpreters(environ: Optional[Mapping[str, str]] = None) -> list[str]:
    """The interpreters an engine install may live in: the env override when set, else
    ``sys.executable`` plus every python3/python on each PATH entry, deduplicated by realpath."""
    env = os.environ if environ is None else environ
    override = env.get(INTERPRETERS_ENV, "")
    if override.strip():
        found = [p for p in override.split(os.pathsep) if p.strip()]
    else:
        found = [sys.executable] if sys.executable else []
        for entry in env.get("PATH", "").split(os.pathsep):
            if not entry:
                continue
            for name in _PATH_NAMES:
                path = os.path.join(entry, name)
                if os.path.isfile(path) and (os.name == "nt" or os.access(path, os.X_OK)):
                    found.append(path)
    seen: set[str] = set()
    out: list[str] = []
    for path in found:
        key = _real(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def interpreter_minor(interpreter: str) -> Optional[tuple[int, int]]:
    """major.minor of ``interpreter`` from its realpath basename (``python3.14``); the running
    interpreter answers from ``sys.version_info``. None when the name carries no minor. Never spawns."""
    real = _real(interpreter)
    if real == _real(sys.executable):
        return (sys.version_info[0], sys.version_info[1])
    for name in (os.path.basename(real), os.path.basename(interpreter)):
        match = _VERSIONED.match(name)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def _site_dirs(interpreter: str) -> list[Path]:
    """Existing site-packages directories ``interpreter`` loads, derived from its path layout."""
    minor = interpreter_minor(interpreter)
    version_dirs = [f"python{minor[0]}.{minor[1]}"] if minor else ["python3.*"]
    patterns: list[str] = []
    for ver in version_dirs:
        patterns += [f"lib/{ver}/site-packages", f"lib64/{ver}/site-packages"]
    patterns += ["lib/site-packages", "Lib/site-packages"]
    found: list[Path] = []
    for exe in dict.fromkeys((interpreter, _real(interpreter))):
        exe_dir = Path(exe).parent
        for prefix in (exe_dir, exe_dir.parent):
            for pattern in patterns:
                try:
                    found.extend(p for p in prefix.glob(pattern) if p.is_dir())
                except OSError:
                    continue
    if minor:
        home = Path.home()
        for user_site in (
            home / ".local" / "lib" / f"python{minor[0]}.{minor[1]}" / "site-packages",
            home / "Library" / "Python" / f"{minor[0]}.{minor[1]}" / "lib" / "python" / "site-packages",
        ):
            if user_site.is_dir():
                found.append(user_site)
    seen: set[str] = set()
    out: list[Path] = []
    for site in found:
        key = _real(str(site))
        if key not in seen:
            seen.add(key)
            out.append(site)
    return out


def _scan_site(site: Path) -> _SiteScan:
    editable: list[Path] = []
    dist_info: list[Path] = []
    real_packages: set[str] = set()
    try:
        entries = list(os.scandir(site))
    except OSError:
        return _SiteScan(site, (), False)
    for entry in entries:
        name = entry.name
        if name in PACKAGES and entry.is_dir():
            real_packages.add(name)
        elif _EDITABLE_FILE.match(name) or _EGG_LINK.match(name):
            editable.append(site / name)
        elif _DIST_INFO.match(name):
            dist_info.append(site / name)
    removable = list(editable)
    if not real_packages:
        removable += dist_info
    holds_core = "coordinator_core" in real_packages or any(
        re.match(r"^(__editable__[._]+)?coordinator[_-]core", p.name, re.IGNORECASE) for p in editable
    )
    return _SiteScan(site, tuple(sorted(removable)), holds_core)


def find_editable_installs(candidates: Optional[Sequence[str]] = None) -> list[EditableInstall]:
    """Removable engine-install artifacts per interpreter. ``candidates`` (else the env override,
    else PATH discovery) names the interpreters; each site-packages is read once, and a directory
    two interpreters share is reported under the first."""
    interpreters = list(candidates) if candidates is not None else candidate_interpreters()
    seen: set[str] = set()
    out: list[EditableInstall] = []
    for interpreter in interpreters:
        for site in _site_dirs(interpreter):
            key = _real(str(site))
            if key in seen:
                continue
            seen.add(key)
            scan = _scan_site(site)
            if scan.removable:
                out.append(EditableInstall(interpreter, site, scan.removable))
    return out


def holds_engine_install(interpreter: str) -> bool:
    """Whether a site-packages ``interpreter`` loads carries ``coordinator_core``: an editable
    ``.pth``/finder/egg-link entry or the package directory itself."""
    return any(_scan_site(site).holds_core for site in _site_dirs(interpreter))


def resolve_engine_interpreter(candidates: Optional[Sequence[str]] = None) -> Optional[str]:
    """The interpreter a scheduled job should run: the candidate whose major.minor matches the
    engine-site stamp and that holds ``coordinator_core``; ``sys.executable`` only when it holds it
    too. None when neither does."""
    from coordinator_core.install import engine_interpreter

    stamped = engine_interpreter.stamp()
    interpreters = list(candidates) if candidates is not None else candidate_interpreters()
    if stamped is not None:
        for interpreter in interpreters:
            if interpreter_minor(interpreter) == stamped and holds_engine_install(interpreter):
                return interpreter
    if sys.executable and holds_engine_install(sys.executable):
        return sys.executable
    return None


def _manual_command(install: EditableInstall) -> str:
    return "rm -rf " + " ".join(f"'{p}'" for p in install.artifacts)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def remove_editable_installs(candidates: Optional[Sequence[str]] = None) -> bool:
    """Delete every editable coordinator_core / coordinator_whoami artifact found and report per
    interpreter. True when none remain (including when none were found); False when a removal
    failed. Under the machine-mutation kill switch nothing is deleted: each install is reported
    cannot-reverse-safely with the exact removal command, and the leg still returns True."""
    installs = find_editable_installs(candidates)
    if not installs:
        print(f"{_LEG}: no editable coordinator_core/coordinator_whoami install found in any candidate interpreter")
        return True
    ok = True
    for install in installs:
        blocked = _refuse_machine_mutation(str(install.site_dir), what="remove the editable engine install", check_temp_path=False)
        if blocked:
            print(f"{_LEG}: cannot-reverse-safely {install.interpreter}: {blocked}; run: {_manual_command(install)}")
            continue
        for artifact in install.artifacts:
            try:
                _remove(artifact)
            except FileNotFoundError:
                continue
            except OSError as exc:
                print(f"{_LEG}: {install.interpreter}: could not remove {artifact}: {exc}", file=sys.stderr)
                ok = False
                continue
            print(f"{_LEG}: removed {artifact} (interpreter {install.interpreter})")
    return ok
