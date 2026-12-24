"""percolate-round keeps no publisher-chain export or copy: the retired entry points are gone."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture()
def rnd():
    spec = importlib.util.spec_from_file_location("percolate_round_retired_chain", _BIN_DIR / "percolate-round.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_retired_git_archive_chain_export_is_gone(rnd):
    for name in (
        "_pin_publisher_chain", "_clean_export_publish_cmd", "_PINNED_ROOT", "_bind_chain",
        "_commit_clone_module", "_delegate_to_commit_clone", "_fill_engine_modules",
    ):
        assert not hasattr(rnd, name), name
