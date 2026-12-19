"""Run-time settings-home and engine-root resolution for installed host hooks.

A host config holds only the hook script's address; the hook finds the settings home and the engine
checkout when it runs. In-process and spawn-free; stdlib only.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ENGINE_KEY = "repos.agent_klabauter"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"
ENGINE_OVERRIDE_KEY = "COORDINATOR_ENGINE_ROOT"
REGISTRY_DIR_KEY = "MACHINE_LOCAL_REGISTRY_DIR"
INSTALL_DIR_NAME = "unimatrix"


class HookRootsError(RuntimeError):
    """The engine root cannot be resolved; the message names the registry key and the path it read."""


def _home_for(env, base=None) -> Path:
    from _unimatrix.paths import settings_home_for
    return settings_home_for(env, Path(base) if base else Path.home())


def installed_settings_home(script_file) -> Path | None:
    """The settings home a script is installed under (`<home>/unimatrix/<script>`), or None for any other location."""
    try:
        parent = Path(os.path.abspath(script_file)).parent
    except (TypeError, ValueError):
        return None
    home = parent.parent
    if parent.name == INSTALL_DIR_NAME and (home / "machine-local").is_dir():
        return _home_for(str(home))
    return None


def hook_settings_home(script_file) -> Path:
    """$COORDINATOR_SETTINGS_HOME, else the script's own installed location, else the settings-home resolver's answer."""
    env = os.environ.get(SETTINGS_HOME_KEY, "").strip()
    if env:
        return _home_for(env)
    return installed_settings_home(script_file) or _home_for(None)


def _registry_value(registry_dir: Path, key: str) -> str | None:
    """First non-empty string for `key`, registry.local.toml before registry.toml; nested or flat dotted form."""
    try:
        import tomllib
    except ImportError:
        return None
    section, _, leaf = key.partition(".")
    for name in ("registry.local.toml", "registry.toml"):
        try:
            with (registry_dir / name).open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, ValueError):
            continue
        nested = data.get(section)
        for value in (data.get(key), nested.get(leaf) if isinstance(nested, dict) else None):
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def hook_engine_root(script_file) -> Path:
    """The engine checkout: an existing $COORDINATOR_ENGINE_ROOT, else registry repos.agent_klabauter under the settings home.

    Raises HookRootsError naming the key and path when the registry has no value or the value is not a directory."""
    override = os.environ.get(ENGINE_OVERRIDE_KEY, "").strip()
    if override and Path(override).is_dir():
        return Path(override)
    registry_dir = Path(os.environ.get(REGISTRY_DIR_KEY) or hook_settings_home(script_file) / "machine-local")
    value = _registry_value(registry_dir, ENGINE_KEY)
    if not value:
        raise HookRootsError(f"{ENGINE_KEY} is unset in {registry_dir}; run: machine-local set {ENGINE_KEY} <engine root>")
    if not Path(value).is_dir():
        raise HookRootsError(f"{ENGINE_KEY} names {value}, which is not a directory (registry in {registry_dir})")
    return Path(value)


def effective_engine_root(script_file, explicit=None) -> Path:
    """`explicit` (an old config's --engine-root) while it is an existing directory, else hook_engine_root()."""
    if explicit and Path(explicit).is_dir():
        return Path(explicit)
    return hook_engine_root(script_file)


def place_engine_root_on_path(root) -> str:
    """Pin `root` at `sys.path[0]`, moving it there when already present, and return it.

    Trap: an `if root not in sys.path` insert does nothing when the root sits later on the path, and the
    current directory's own tree wins the import."""
    text = str(root)
    if not sys.path or sys.path[0] != text:
        sys.path[:] = [text] + [p for p in sys.path if p != text]
    return text
