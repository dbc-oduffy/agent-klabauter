"""A refire call omits `writes` when the halt was revised after the run's footprint was recorded."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.win_portability import no_console_creationflags

_RUN = "ask-20261215T110245-fae34f"
_WRITES = [
    "PA_GM_ShowCase.cpp",
    "PA_EyelashComponent.cpp",
    "PA_EyelashComponent.h",
    "CasperDemoHeadlessTests.cpp",
]
_CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "state/sizings/s.yaml"}})'

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]


def _call(tmp_path: Path, halted_extra: str, run_id: str = _RUN) -> str:
    js = hr.refire_next_action_js(json.dumps(_CALL), "_halted.next_action", "'refusal'", "'why'", host=None)
    script = (
        f"let _runId={json.dumps(run_id)}, _sizingRel='s';\nlet _writes={json.dumps(_WRITES)};\n"
        f"let _halted={{refused:'', next_action:'x'{halted_extra}}};\n" + js
        + "\n_refireNextAction();\nconsole.log(_halted.next_action.call);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    return subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout


def test_revised_after_mint_omits_writes(tmp_path: Path) -> None:
    out = _call(tmp_path, ", revised_at:'2026-12-15T11:11:20Z'")
    assert '"writes"' not in out and "PA_GM_ShowCase.cpp" not in out
    assert '"sizing": "state/sizings/s.yaml"' in out


@pytest.mark.parametrize("extra", ["", ", revised_at:'2026-12-15T11:02:45Z'", ", revised_at:'2026-12-15T11:00:00Z'"])
def test_unrevised_or_revised_before_mint_keeps_writes(tmp_path: Path, extra: str) -> None:
    out = _call(tmp_path, extra)
    args = json.loads(out.strip()[len('Workflow({name: "coordinator:engine-ask", args: ') : -2])
    assert args["writes"] == _WRITES
