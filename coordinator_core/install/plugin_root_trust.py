"""Shared trust judge for a candidate coordinator plugin root.

`judge_plugin_root` decides whether a root is safe to bind as a worker's plugin root: a marketplace
cache copy is distrusted when the registry records a newer coordinator version or no recorded
installPath names it; every other root is trusted. Pure read; it never raises.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
from typing import Mapping

_PLUGIN_KEY = "coordinator@"
#: The marketplace the plugin had before its rename. A copy or record of it is named by the doctor and never used.
RETIRED_MARKET = "coordinator-claude"
RETIRED_PLUGIN_KEY = _PLUGIN_KEY + RETIRED_MARKET


def _clean(root: object) -> str:
    """The root text stripped of surrounding whitespace (a trailing CR from a CRLF breadcrumb included) and quotes."""
    return str(root).strip().strip('"').strip()


def _parts(root: str) -> list[str]:
    return [p for p in PureWindowsPath(root).parts if p not in ("\\", "/")]


def _is_cache_root(root: str) -> bool:
    """True when the path has `plugins/cache` as adjacent components; separator style does not matter."""
    parts = [p.lower() for p in _parts(root)]
    return any(a == "plugins" and b == "cache" for a, b in zip(parts, parts[1:]))


def is_retired_market_path(root: str) -> bool:
    """True when the path lies in the plugin cache of the retired marketplace."""
    parts = [p.lower() for p in _parts(root)]
    return any(run == ("plugins", "cache", RETIRED_MARKET) for run in zip(parts, parts[1:], parts[2:]))


def retired_plugin_leftovers(claude_home: Path) -> "tuple[list[str], list[str]]":
    """`(registered, files)`: where Claude Code still lists the retired plugin, and where a copy of it still lies.
    Names them only; nothing here removes or uses one."""

    def section(path: Path, name: str) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        found = data.get(name) if isinstance(data, dict) else None
        return found if isinstance(found, dict) else {}

    plugins = claude_home / "plugins"
    registered = []
    if section(claude_home / "settings.json", "enabledPlugins").get(RETIRED_PLUGIN_KEY):
        registered.append(f"{claude_home / 'settings.json'} (enabledPlugins)")
    if section(plugins / "installed_plugins.json", "plugins").get(RETIRED_PLUGIN_KEY):
        registered.append(str(plugins / "installed_plugins.json"))
    flat = plugins / RETIRED_MARKET
    copies = [plugins / "cache" / RETIRED_MARKET / "coordinator", plugins / "marketplaces" / RETIRED_MARKET]
    copies += [p for p in (flat / "coordinator", flat) if (p / ".claude-plugin").is_dir()][:1]
    return registered, [str(p) for p in copies if p.is_dir()]


def _norm(path: str) -> str:
    return "/".join(_parts(path)).lower()


def _ver_tuple(value: object) -> tuple[int, ...] | None:
    try:
        return tuple(int(x) for x in str(value).strip().split("."))
    except ValueError:
        return None


def _claude_dir(claude_dir: Path | str | None, environ: Mapping[str, str]) -> Path:
    if claude_dir is not None:
        return Path(claude_dir)
    override = environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override)
    # invariant: same home as the SessionStart breadcrumb writer (`HOME`, then `USERPROFILE`); Windows `Path.home()` ignores HOME.
    return Path(environ.get("CLAUDE_HOME") or environ.get("HOME") or environ.get("USERPROFILE") or Path.home()) / ".claude"


def _registry_entries(claude: Path) -> list[dict]:
    """Every entry recorded under a market key that starts with the coordinator plugin key; the retired market never counts."""
    try:
        obj = json.loads((claude / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(obj, dict):
        return []
    plugins = obj.get("plugins")
    plugins = plugins if isinstance(plugins, dict) else obj
    found: list[dict] = []
    for key, entries in plugins.items():
        if isinstance(key, str) and key.startswith(_PLUGIN_KEY) and key != RETIRED_PLUGIN_KEY and isinstance(entries, list):
            found += [e for e in entries if isinstance(e, dict)]
    return found


def _entry_applicable(entry: dict, repo_root: str) -> bool:
    scope = entry.get("scope") or "user"
    if scope == "user":
        return True
    if scope in ("project", "local") and repo_root and isinstance(entry.get("projectPath"), str):
        return _norm(entry["projectPath"]) == _norm(repo_root)
    return False


def registry_install_root(
    *, claude_dir: Path | str | None = None, environ: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
) -> str:
    """The registry installPath of the highest-version applicable coordinator entry, or "" when none qualifies.
    Applicable: user scope (or no scope), or project/local scope whose projectPath equals `repo_root` (None admits
    no project/local entry; never the process cwd). The path must exist as a directory and pass `judge_plugin_root`.
    Never the last record; an unparseable version sorts lowest. Never raises."""
    try:
        env = os.environ if environ is None else environ
        claude = _claude_dir(claude_dir, env)
        repo = _clean(repo_root) if repo_root is not None else ""
        best: tuple[tuple[int, ...], str] | None = None
        for entry in _registry_entries(claude):
            path = entry.get("installPath")
            if not isinstance(path, str) or not _clean(path) or not _entry_applicable(entry, repo):
                continue
            path = _clean(path)
            if not os.path.isdir(path) or not judge_plugin_root(path, claude_dir=claude, environ=env, repo_root=repo)[0]:
                continue
            ver = _ver_tuple(entry.get("version")) if entry.get("version") else None
            key = ver if ver is not None else ()
            if best is None or key > best[0]:
                best = (key, path)
        return best[1] if best else ""
    except Exception:  # noqa: BLE001 - a selector fault must never refuse a launch
        return ""


def judge_plugin_root(
    root: object, *, claude_dir: Path | str | None = None, environ: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
) -> tuple[bool, str]:
    """(trusted, reason) for `root`. A non-cache root is trusted. A `plugins/cache` root is rejected when the
    registry records a newer coordinator version (`older-than-installed`) or no recorded installPath names it
    (`not-in-registry`); a cache equal to the installed version, or one with no registry record at all, is trusted.
    Only entries applicable to `repo_root` count (user scope, or project/local whose projectPath equals it; None
    admits user scope only), so an inapplicable newer record never disqualifies a cache.
    Never raises: a fault returns (True, "judge-error:<exc>")."""
    try:
        text = _clean(root)
        if not text:
            return False, "empty-root"
        if not _is_cache_root(text):
            return True, "non-cache-root"
        if is_retired_market_path(text):
            return False, f"retired-marketplace: {RETIRED_MARKET} is not used any more"
        env = os.environ if environ is None else environ
        repo = _clean(repo_root) if repo_root is not None else ""
        entries = [e for e in _registry_entries(_claude_dir(claude_dir, env)) if _entry_applicable(e, repo)]
        if not entries:
            return True, "cache-root-no-registry-record"
        install_paths = {_norm(str(e["installPath"])) for e in entries if isinstance(e.get("installPath"), str)}
        installed = [v for v in (_ver_tuple(e.get("version")) for e in entries if e.get("version")) if v is not None]
        installed_max = max(installed) if installed else None
        cache_ver = _ver_tuple(_parts(text)[-1])
        if cache_ver is not None and installed_max is not None and cache_ver < installed_max:
            return False, (f"older-than-installed: cache {'.'.join(map(str, cache_ver))} < registry "
                           f"{'.'.join(map(str, installed_max))}")
        if _norm(text) not in install_paths:
            return False, "not-in-registry: no recorded installPath names this cache"
        return True, "cache-matches-registry"
    except Exception as exc:  # noqa: BLE001 - a judging fault must never refuse a launch
        return True, f"judge-error:{exc}"
