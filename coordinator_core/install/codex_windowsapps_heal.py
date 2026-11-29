"""Codex WindowsApps self-heal: rewrite stale OpenAI.Codex_<ver> install paths in Codex host configs.

The Codex desktop app auto-updates into a new versioned WindowsApps folder, leaving the old path
hard-coded in $CODEX_HOME/config.toml [mcp_servers.*] and plugins/cache/**/.mcp.json. heal() resolves
the current InstallLocation and rewrites only the stale package segment; off Windows it does nothing.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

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


def heal(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    install_location_resolver: Callable[[], Optional[str]] = resolve_install_location,
) -> HealResult:
    """Rewrite stale OpenAI.Codex_ WindowsApps paths in config.toml and plugins/cache/**/.mcp.json."""
    env = os.environ if env is None else env
    if not _is_windows(platform):
        return HealResult()
    root = codex_root(home, env, platform)
    targets = [root / "config.toml"]
    cache = root / "plugins" / "cache"
    if cache.is_dir():
        targets.extend(sorted(cache.rglob(".mcp.json")))
    targets = [t for t in targets if t.is_file()]
    if not targets:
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
