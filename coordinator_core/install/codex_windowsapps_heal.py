"""Codex WindowsApps self-heal: rewrite stale OpenAI.Codex_<ver> install paths in Codex host configs.

The Codex desktop app auto-updates into a new versioned WindowsApps folder, leaving the old path
hard-coded in $CODEX_HOME/config.toml [mcp_servers.*] and plugins/cache/**/.mcp.json. When a referenced
path is gone, heal() resolves the current InstallLocation and rewrites only the stale package segment;
off Windows it does nothing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

from coordinator_core.install.host_install_codex import HostInstallRefused, _atomic_write
from coordinator_core.install.host_targets import _is_windows, resolve_home
from coordinator_core.install.write_surface import (
    ShapedClause,
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)

_SEP = r"(?:\\\\|\\|/)"
# invariant: the leaf is the Appx package folder (OpenAI.Codex_<ver>_<arch>__<publisher>); the
# prefix is any drive path ending in WindowsApps, so a relocated WindowsApps root still matches.
_STALE = re.compile(
    r"[A-Za-z]:[^\"'\r\n]*?WindowsApps" + _SEP + r"OpenAI\.Codex_[^\\/\"'\s]+"
)
# a whole referenced path inside one decoded config string; `;` ends it for PATH-style lists
_REFERENCED = re.compile(
    r"[A-Za-z]:[^\"'\r\n;]*?WindowsApps" + _SEP + r"OpenAI\.Codex_[^\"'\r\n;]*"
)
_PS_QUERY = (
    "Get-AppxPackage OpenAI.Codex | Sort-Object Version | "
    "Select-Object -Last 1 -ExpandProperty InstallLocation"
)


@dataclass(frozen=True)
class HealResult:
    """Outcome of one heal(): files rewritten, plus human-readable notes."""

    changed: tuple[Path, ...] = field(default_factory=tuple)
    notes: tuple[str, ...] = field(default_factory=tuple)


def resolve_install_location() -> Optional[str]:
    """The current OpenAI.Codex Appx InstallLocation, or None when absent or unqueryable."""
    from coordinator_core.win_portability import no_console_creationflags

    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _PS_QUERY],
            capture_output=True,
            text=True,
            timeout=60,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = proc.stdout.strip().splitlines()
    return line[-1].strip() if proc.returncode == 0 and line else None


def _leaf(path: str) -> str:
    return re.split(r"[\\/]+", path.rstrip("\\/"))[-1]


def rewrite_text(text: str, install_location: str) -> str:
    """Replace each stale WindowsApps OpenAI.Codex_ path in `text`, keeping the file's separator style."""
    current_leaf = _leaf(install_location)

    def _sub(match: re.Match) -> str:
        found = match.group(0)
        if _leaf(found) == current_leaf:
            return found
        if "\\\\" in found:
            return install_location.replace("\\", "\\\\")
        if "/" in found and "\\" not in found:
            return install_location.replace("\\", "/")
        return install_location

    return _STALE.sub(_sub, text)


def codex_root(home: Optional[Path], env: Mapping[str, str], platform: Optional[str]) -> Path:
    """$CODEX_HOME, else <home>/.codex."""
    if env.get("CODEX_HOME"):
        return Path(env["CODEX_HOME"])
    return (Path(home) if home is not None else resolve_home(env, platform)) / ".codex"


def _config_files(root: Path) -> list[Path]:
    targets = [root / "config.toml"]
    cache = root / "plugins" / "cache"
    if cache.is_dir():
        targets.extend(sorted(cache.rglob(".mcp.json")))
    return [t for t in targets if t.is_file()]


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _referenced_paths(targets: list[Path]) -> Iterator[str]:
    """Every WindowsApps OpenAI.Codex_ path the files name, decoded; an unreadable or invalid file names none."""
    for path in targets:
        try:
            text = path.read_bytes().decode("utf-8-sig")
            document = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
        except (OSError, ValueError):
            continue
        for value in _strings(document):
            yield from _REFERENCED.findall(value)


def _definitely_missing(path: str) -> bool:
    """True only when the filesystem says `path` is not there; a path that cannot be checked is not missing."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False
    return False


def referenced_packages(root: Path) -> frozenset[str]:
    """The OpenAI.Codex_ package folder names the Codex home `root` references."""
    return frozenset(
        _leaf(match.group(0))
        for path in _referenced_paths(_config_files(root))
        for match in _STALE.finditer(path)
    )


def heal(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    install_location_resolver: Callable[[], Optional[str]] = resolve_install_location,
) -> HealResult:
    """Rewrite stale OpenAI.Codex_ WindowsApps paths in config.toml and plugins/cache/**/.mcp.json.

    The resolver runs only when one of those files references such a path that is gone."""
    env = os.environ if env is None else env
    if not _is_windows(platform):
        return HealResult()
    targets = _config_files(codex_root(home, env, platform))
    if not any(_definitely_missing(path) for path in _referenced_paths(targets)):
        return HealResult()
    install = install_location_resolver()
    if not install:
        return HealResult(notes=("OpenAI.Codex install location unresolved; nothing rewritten",))
    changed: list[Path] = []
    notes: list[str] = []
    for path in targets:
        try:
            text = path.read_bytes().decode("utf-8")
            new = rewrite_text(text, install)
            if new != text:
                _atomic_write(path, new)
                changed.append(path)
        except (OSError, UnicodeDecodeError, HostInstallRefused) as exc:
            notes.append(f"{path}: left untouched ({exc})")
    return HealResult(tuple(changed), tuple(notes))


def main(argv: Optional[list[str]] = None) -> int:
    """Default entry: heal the ambient Codex home; always exits 0, printing only what it changed."""
    try:
        result = heal(install_location_resolver=resolve_install_location)
    except Exception as exc:  # noqa: BLE001
        print(f"codex-windowsapps-heal: skipped ({exc})", file=sys.stderr)
        return 0
    for path in result.changed:
        print(f"codex-windowsapps-heal: rewrote {path}")
    for note in result.notes:
        print(f"codex-windowsapps-heal: {note}", file=sys.stderr)
    return 0


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="codex-windowsapps-heal",
    source_module="coordinator_core.install.codex_windowsapps_heal",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.codex/config.toml (or $CODEX_HOME/config.toml)", reason="heal: rewrites a stale WindowsApps OpenAI.Codex_ package segment; Windows only"),
            ),
        ),
        ShapedClause(
            discovered_by="heal: rglob of <codex-root>/plugins/cache for .mcp.json",
            entry_template=WriteSurfaceEntry(kind="file-path", path="<codex-root>/plugins/cache/<plugin>/<version>/.mcp.json", reason="heal: rewrites a stale WindowsApps OpenAI.Codex_ package segment; Windows only"),
        ),
    ),
)


if __name__ == "__main__":
    raise SystemExit(main())
