"""Every guard registered by ``dispatch._build_guard_chain`` has a row in
``docs/reference/bash-guard-requirements.md``: a check without a stated requirement is not added."""
from __future__ import annotations

import re
from pathlib import Path

from coordinator_core.bash_guards import dispatch

_DOC = Path(__file__).resolve().parents[3] / "docs" / "reference" / "bash-guard-requirements.md"
_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|", re.MULTILINE)


def _registered() -> list[str]:
    chain = dispatch._build_guard_chain(
        cmd="echo guard-table-requirement-rows-probe",
        session_id="requirement-rows-probe",
        cwd="/tmp",
        payload={"tool_name": "Bash", "tool_input": {"command": "echo x"}},
        policy_file=None,
        host_is_windows=None,
        prune=False,
    )
    return [entry.name for entry in chain]


def test_every_registered_guard_has_a_requirement_row() -> None:
    documented = set(_ROW.findall(_DOC.read_text(encoding="utf-8")))
    missing = [name for name in _registered() if name not in documented]
    assert not missing, f"no row in {_DOC.name}: {missing}"
