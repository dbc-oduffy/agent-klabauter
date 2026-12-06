"""coordinator_core.tests.test_dr228_distill_disposal_substrate_writer_category
— the six distill-disposal and distill-scratch ops are named in ``coordinator_core/ipc.py``'s
negative-spec summary block.

The ops are the distill-disposal tier (``distill.assemble_disposal_manifest``,
``distill.stamp_disposal``, ``distill.apply_disposal``) and the distill-scratch tier
(``distill.scope``, ``distill.curation_status``, ``memo.fate_partition``): a sanctioned MUTATING
substrate-writer category crossing ``coordinator_core/ipc.py``'s read-mostly negative-spec.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_IPC_PATH = _REPO_ROOT / "coordinator_core" / "ipc.py"

_DISPOSAL_TIER_OPS = (
    "distill.assemble_disposal_manifest",
    "distill.stamp_disposal",
    "distill.apply_disposal",
)
_DISPOSAL_TIER_OPS__SUBJECT_CLASS = "op-name"
_SCRATCH_TIER_OPS = (
    "distill.scope",
    "distill.curation_status",
    "memo.fate_partition",
)
_SCRATCH_TIER_OPS__SUBJECT_CLASS = "op-name"
_ALL_SIX_OPS = _DISPOSAL_TIER_OPS + _SCRATCH_TIER_OPS


def test_ipc_negative_spec_names_all_six_ops():
    """Guard name: dr228-ipc-negative-spec-guard.

    ``coordinator_core/ipc.py``'s module-docstring negative-spec summary block names all six ops,
    in the same format as the existing FLEET/HANDOFF/QUEUE/FLEET-REAP/MEMO entries.
    """
    assert _IPC_PATH.is_file(), f"{_IPC_PATH} not found"
    source = _IPC_PATH.read_text(encoding="utf-8")

    docstring_match = re.search(r'^"""(.*?)^"""', source, re.DOTALL | re.MULTILINE)
    assert docstring_match is not None, "ipc.py has no module docstring to search"
    negative_spec = docstring_match.group(1)

    missing_ops = [op for op in _ALL_SIX_OPS if op not in negative_spec]
    assert not missing_ops, (
        "coordinator_core/ipc.py's negative-spec summary block does not name the "
        f"following distill-disposal / distill-scratch ops: {missing_ops!r}."
    )
