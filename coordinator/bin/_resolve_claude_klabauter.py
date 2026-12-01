"""Claude-klabauter-named shim over `_resolve_agent_klabauter`; same ladder, same `(root, class)` tuple."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Optional, Tuple

_AGENT_MODULE = Path(__file__).resolve().parent / "_resolve_agent_klabauter.py"


def _load_agent_module() -> object:
    spec = importlib.util.spec_from_file_location("_resolve_agent_klabauter_for_claude", _AGENT_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def resolve_claude_klabauter_root_with_class() -> Tuple[Optional[str], str]:
    """`(engine_root, resolution_class)`, identical to `resolve_agent_klabauter_root_with_class`."""
    return _load_agent_module().resolve_agent_klabauter_root_with_class()


def resolve_agent_klabauter_root_with_class() -> Tuple[Optional[str], str]:
    """Agent-named alias so a caller loading this shim by either name gets the same ladder."""
    return resolve_claude_klabauter_root_with_class()
