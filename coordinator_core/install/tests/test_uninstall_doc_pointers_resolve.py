"""Engine pointers to the uninstall-agentic-judgment page target its install-playbook-rationale home."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

REPO_ROOT = Path(__file__).resolve().parents[3]
POINTER_SOURCES = (
    "coordinator/bin/check-doctrine-citations.py",
    "coordinator_core/install/uninstall_legs.py",
)
HOME = "docs/wiki/install-playbook-rationale/uninstall-agentic-judgment.md"
BARE = re.compile(r"(?<!install-playbook-rationale/)uninstall-agentic-judgment\.md")


@pytest.mark.parametrize("rel", POINTER_SOURCES)
def test_engine_pointer_targets_install_playbook_rationale_home(rel):
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert HOME in text, f"{rel} must cite {HOME}"
    stale = [m.start() for m in BARE.finditer(text)]
    assert not stale, f"{rel} cites uninstall-agentic-judgment.md outside install-playbook-rationale/"
