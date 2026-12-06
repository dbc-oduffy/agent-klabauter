"""Agent-klabauter-named entry to the engine-root ladder in `_resolve_agent_klabauter`.

`resolve_agent_klabauter_root_with_class()` returns `(root, resolution_class)` with the
`_resolve_agent_klabauter.resolve_agent_klabauter_root_with_class` contract; it delegates and carries no ladder of its own.
Loaded by file path (`unimatrix-autolink.py :: _clone_bin`), so it locates `_resolve_agent_klabauter.py` itself:
a sibling in this directory (installed layout) first, else the source tree's `coordinator/lib/resolve-agent-klabauter/`.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Optional, Tuple

_HERE = Path(__file__).resolve().parent
_LADDER_NAME = "_resolve_agent_klabauter.py"


def _ladder_path() -> Path:
    """Path of `_resolve_agent_klabauter.py`: sibling of this file, else the source-tree lib dir."""
    for candidate in (_HERE / _LADDER_NAME, _HERE.parent / "lib" / "resolve-agent-klabauter" / _LADDER_NAME):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"{_LADDER_NAME} not found beside {_HERE} or under ../lib/resolve-agent-klabauter")


def _load_ladder() -> object:
    spec = importlib.util.spec_from_file_location("_resolve_agent_klabauter_for_klabauter", _ladder_path())
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def resolve_agent_klabauter_root_with_class() -> Tuple[Optional[str], str]:
    """`(engine_root, resolution_class)`; class is resolved-engine, live-working-tree or unresolved."""
    return _load_ladder().resolve_agent_klabauter_root_with_class()
