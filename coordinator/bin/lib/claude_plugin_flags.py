"""The `--plugin-dir` flags every start of Claude passes for the coordinator plugin.

`claude-author` loads this file from the plugin, before any engine is importable, and the engine's own starts load it
through `coordinator_core/claude_plugin_flags.py`. Standard library only.
"""
from __future__ import annotations

import os

_HOOKS_MODULE = ("watch", "module")
_MANIFEST = os.path.join(".claude-plugin", "plugin.json")


def plugin_dir_flags(coordinator_dir: str | os.PathLike) -> list[str]:
    """The hooks module's two folders beside `coordinator_dir`, where both are there, and then the folder itself.

    invariant: watch, module, coordinator. The module takes hook rows only from a plugin loaded after it. A plugin
    that the settings enable too is loaded once, from the folder named here.
    """
    base = os.path.join(os.path.dirname(os.path.abspath(coordinator_dir)), "hooks-module")
    parts = [os.path.join(base, name) for name in _HOOKS_MODULE]
    if not all(os.path.isfile(os.path.join(part, _MANIFEST)) for part in parts):
        parts = []
    return [word for folder in (*parts, str(coordinator_dir)) for word in ("--plugin-dir", folder)]
