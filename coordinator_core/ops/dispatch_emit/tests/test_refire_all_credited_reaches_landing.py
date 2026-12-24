"""A refire whose every spine row is credited (workflow.revise credit_chunks) or em-discharged takes the
verify-and-commit tail instead of the `stage staged no rows` refusal; an empty stage for any other reason
keeps refusing."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_BRANCH_KEY = "(_manifest.dropped_rows ?? []).length"
_HALT_PREFIX = "  else if (!_parked && (_manifest.error || (!(_manifest.rows ?? []).length && !_allLanded && !_resumeLedger))) {"
_HARNESS = """
let _stageBeltOpen = false;
let _halted = null, _allLanded = false, _xsTail = false, _resumeLedger = false, _parked = null, _planRel = 'p.md', _sizingRel = 's.yaml', _runId = 'r';
let _emptyStageResume = false, _incompleteChunks = [];
let _gate = {arm: 's'}, _manifest = %s;
const _refireCmd = () => 'refire';
%s
console.log(JSON.stringify({ halted: _halted, allLanded: _allLanded, xsTail: _xsTail }));
"""

_CREDITED = "credited by workflow.revise"
_DISCHARGED = "em-discharged"


def _dropped(*rows: tuple[str, str]) -> list[dict]:
    return [{"id": rid, "reason": reason} for rid, reason in rows]


def _remaining(*rows: tuple[str, str]) -> list[dict]:
    return [{"id": rid, "reason": "dropped", "detail": reason} for rid, reason in rows]


def _manifest(*rows: tuple[str, str]) -> dict:
    return {
        "rows": [], "owed": [], "gated": [], "rulable_ids": [],
        "dropped_rows": _dropped(*rows), "remaining_rows": _remaining(*rows),
    }


def _drive(manifest: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose().split("\n")
    # trap: the halt line calls hoisted `_shared_exprs` arrows (e.g. `_owedHandback`); carry their declarations.
    # The composer hoists repeated regex literals into `const _RX<n> = ...` lines the branch line reads.
    lines = [ln for ln in script if ln.startswith(("const _owedHandback = ", "const _RX"))]
    lines += [ln for ln in script if (_BRANCH_KEY in ln and "_allLanded = true" in ln) or ln.startswith(_HALT_PREFIX)]
    body = "\n".join(ln.replace("  else if (", "  if (", 1) for ln in lines)
    proc = subprocess.run(
        [node, "-"], input=_HARNESS % (json.dumps(manifest), body), capture_output=True, text=True,
        encoding="utf-8", timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_credited_rows_plus_an_em_discharged_row_take_the_terminal_tail_not_the_refusal():
    got = _drive(_manifest(("C1", _CREDITED), ("C2", _CREDITED), ("C3", f"{_DISCHARGED}: EM discharge recorded")))
    assert got == {"halted": None, "allLanded": True, "xsTail": True}


def test_only_credited_rows_take_the_terminal_tail():
    got = _drive(_manifest(("C1", _CREDITED), ("C2", _CREDITED)))
    assert got == {"halted": None, "allLanded": True, "xsTail": True}


@pytest.mark.parametrize(
    "manifest",
    [
        _manifest(("C1", _CREDITED), ("C2", "held behind an unfinished row")),
        _manifest(("C1", _CREDITED), ("C2", "premise already ran in a prior leg (x); not re-run")),
        {**_manifest(("C1", _CREDITED)), "remaining_rows": _remaining(("C1", _CREDITED), ("C2", "held"))},
        {**_manifest(("C1", _CREDITED)), "owed": [{"id": "C2"}]},
        {**_manifest(("C1", _CREDITED)), "error": "stage failed"},
        {"rows": [], "owed": [], "gated": [], "rulable_ids": [], "dropped_rows": [], "remaining_rows": []},
    ],
    ids=["other-drop", "premise-ran-drop", "unfinished-remaining", "owed", "stage-error", "nothing-dropped"],
)
def test_an_empty_stage_for_any_other_reason_keeps_the_refusal(manifest):
    got = _drive(manifest)
    assert got["halted"]["halted"] == "refusal" and got["allLanded"] is False
