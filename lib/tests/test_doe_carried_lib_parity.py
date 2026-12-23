"""Byte parity of the DoE-only lib modules agent-klabauter carries in coordinator/lib with coordinator-content-repo's copies.

The published payload imports these as `lib/<name>`; the engine ports under coordinator_core serve
the engine and are a separate contract. Agent-klabauter authors output_tree_layout.py, so that module is held
to row equality with its engine twin instead.
"""
import importlib.util
import os
from pathlib import Path

import pytest

from coordinator_core.session import output_tree_layout as engine_layout

CARRIED = (
    "research_layout.py",
    "plugin_review_signals.py",
    "ue_review_signal.py",
)
AGENT_KLABAUTER_LIB = Path(__file__).resolve().parent.parent


def _doe_lib() -> Path:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if not root:
        pytest.skip("CLAUDE_PLUGIN_ROOT unset: DoE coordinator root not resolvable")
    lib = Path(root) / "lib"
    if not lib.is_dir():
        pytest.skip(f"DoE lib dir absent under CLAUDE_PLUGIN_ROOT: {lib}")
    return lib


@pytest.mark.parametrize("name", CARRIED)
def test_carried_module_exists_in_agent_klabauter(name):
    assert (AGENT_KLABAUTER_LIB / name).is_file()


@pytest.mark.parametrize("name", CARRIED)
def test_carried_module_bytes_equal_doe(name):
    doe = _doe_lib() / name
    if not doe.is_file():
        pytest.skip(f"DoE {name} absent")
    assert (AGENT_KLABAUTER_LIB / name).read_bytes() == doe.read_bytes()


def test_output_tree_layout_copies_hold_equal_rows():
    spec = importlib.util.spec_from_file_location("lib_output_tree_layout", AGENT_KLABAUTER_LIB / "output_tree_layout.py")
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    assert lib.LAYOUT == engine_layout.LAYOUT
    assert lib.REPO_LAYOUT_REL == engine_layout.REPO_LAYOUT_REL
    for name in ("tree_disposition", "undeclared_trees", "shard_path", "iter_tree_entries", "resolve"):
        assert callable(getattr(lib, name)) and callable(getattr(engine_layout, name)), name
