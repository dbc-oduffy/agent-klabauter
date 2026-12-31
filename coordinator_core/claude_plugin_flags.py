"""The `--plugin-dir` flags for the Claude sessions the engine starts: those of `coordinator/bin/lib/claude_plugin_flags.py`,
which `claude-author` passes too, and the box's registered checkout to use them on."""
from __future__ import annotations

import functools
import importlib.util
import os
from pathlib import Path
from typing import Iterable, Optional


@functools.lru_cache(maxsize=None)
def _shared():
    """trap: bin/lib is no package, and the published copy has it at another depth."""
    root = Path(__file__).resolve().parents[1]
    for lib in (root / "coordinator" / "bin" / "lib", root / "bin" / "lib"):
        path = lib / "claude_plugin_flags.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_coordinator_claude_plugin_flags", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError("claude_plugin_flags.py not found under coordinator/bin/lib or bin/lib")


def plugin_dir_flags(coordinator_dir: str | os.PathLike) -> list[str]:
    """`--plugin-dir` for the hooks module's two folders, where they are there, and for `coordinator_dir`."""
    return _shared().plugin_dir_flags(coordinator_dir)


def registered_coordinator_dir() -> Optional[str]:
    """The coordinator folder of this box's registered checkout, private tree or published flat copy; None where
    none resolves. Starts no process and never raises."""
    try:
        from coordinator_core._content_root_primitive import content_root_for
        from coordinator_core.content_root import read_content_root

        folder = content_root_for(read_content_root())
    except Exception:  # noqa: BLE001 -- the caller decides what no folder means
        return None
    return None if folder is None else str(folder)


def registered_plugin_flags(args: Iterable[str] = ()) -> list[str]:
    """`plugin_dir_flags` of the registered checkout; [] without one, which leaves Claude with what its settings enable,
    and [] where `args`, Claude's other arguments, name a plugin folder themselves or ask for `--bare`."""
    if any(arg.partition("=")[0] in ("--plugin-dir", "--bare") for arg in args):
        return []
    folder = registered_coordinator_dir()
    return plugin_dir_flags(folder) if folder else []
