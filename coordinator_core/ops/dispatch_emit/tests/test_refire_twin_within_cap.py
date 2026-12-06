"""A refire's staged twin (resume block plus live runToken inlined) stays within the Workflow runner cap.

The fixture is the preserved 934084-byte manifest of run e9481e-0725e6, the size class of run eea733 whose refire
was refused with StagedTwinOverCapError (twin 551214 > 524288 bytes).
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, reply_sidecar, run_token
from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc

_FIXTURE = Path(__file__).parent / "fixtures" / "manifest_e9481e_0725e6.json.gz"
_CAP = 524288
_RUN_ID = "run-1"
_SIZING_REL = "state/sizings/2026-12-01-refire-twin.yaml"
_PLAN_REL = "docs/plans/2026-12-01-refire-twin.md"
_MANIFEST_REL = f"state/warp/{_RUN_ID}/manifest.json"
_SCRIPT_REL = f"scratch/warp/{_RUN_ID}.workflow.mjs"
_HALTED_SCRIPT_BYTES = 450_063


def _stage_refire(root: Path) -> tuple[bytes, str]:
    """Lay down a run script with one slot, the run's resume block sources and a live escrowed token; return the manifest and the token."""
    run_dir = root / "state/warp" / _RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": _SIZING_REL}), encoding="utf-8")
    (root / _SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / _SIZING_REL).write_text(f"estimate:\n  tshirt: S\nplan: {_PLAN_REL}\n", encoding="utf-8")
    (root / _PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / _PLAN_REL).write_text("# plan\n", encoding="utf-8")
    script = root / _SCRIPT_REL
    script.parent.mkdir(parents=True, exist_ok=True)
    filler = "".join(f"// {n:06d} " + "x" * 80 + "\n" for n in range(_HALTED_SCRIPT_BYTES // 90))
    script.write_text(f"export const meta = {{ name: 'x' }}\n{filler}{nrc.STAGED_INLINE_SLOT}\nreturn 1;\n", encoding="utf-8")
    (root / ".git").mkdir(exist_ok=True)
    token = run_token.mint(root, _RUN_ID, _SCRIPT_REL)
    assert run_token.escrow(root, _RUN_ID, token)
    raw = gzip.decompress(_FIXTURE.read_bytes())
    assert len(raw) == 934084
    target = root / _MANIFEST_REL
    target.write_bytes(raw)
    return raw, token


@pytest.mark.designed_red
def test_a_refire_twin_with_resume_block_and_token_is_within_the_cap(tmp_path):
    raw, token = _stage_refire(tmp_path)
    try:
        twin_rel = reply_sidecar._ensure_twin(tmp_path, _MANIFEST_REL, raw)
    except reply_sidecar.StagedTwinOverCapError as exc:
        raise AssertionError(f"a refire twin over the cap was refused: {exc}") from None
    assert twin_rel is not None
    body = (tmp_path / twin_rel).read_bytes()
    assert token.encode() in body, "the refire twin must carry the live runToken"
    assert nrc.STAGED_RESUME_KEY.encode() in body, "the refire twin must carry the resume block"
    assert len(body) <= _CAP


@pytest.mark.designed_red
def test_the_halt_clause_names_the_over_cap_error():
    assert "StagedTwinOverCapError" in ask_compose.ASK_GATE_RECONCILE_CLAUSE
