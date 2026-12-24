"""`file_index_regen` stays inside the 500ms process-time bar on this checkout, in both everyday modes.

Whole-command process time, interpreter start and git children included; nothing is subtracted.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks.process_time import IS_DARWIN, IS_WINDOWS, batched_process_time_ms

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(
        not (IS_WINDOWS or IS_DARWIN), reason="process-time accounting exists on Windows and Darwin only"
    ),
]

_ROOT = Path(__file__).resolve().parents[3]
_ATLAS = _ROOT / "docs" / "architecture"
_MODULE = "coordinator_core.architecture_survey.file_index_regen"
_BAR_MS = 500.0
_K = 5

# The default run on an index whose first counted heading is wrong, with the write replaced by a no-op.
_DEFAULT_RUN = f"""
import re, sys
from pathlib import Path
from {_MODULE} import main
real, written = Path.read_bytes, []
def read(self):
    data = real(self)
    if self.name != "file-index.md":
        return data
    data, n = re.subn(rb"(?m)^(#{{2,6}} \\S.*? \\xe2\\x80\\x94 )[\\d,]+( files?, )", rb"\\g<1>1\\2", data, count=1)
    assert n == 1
    return data
Path.read_bytes = read
Path.write_bytes = lambda self, data: written.append(self.name)
rc = main([])
sys.exit(rc if "file-index.md" in written else 9)
"""


@pytest.mark.parametrize(
    "argv, accepted",
    [
        # A commit made since the last refresh leaves the index out of date: still a full measurement.
        pytest.param(["-m", _MODULE, "--check"], (0, 1), id="check"),
        pytest.param(["-c", _DEFAULT_RUN], (0,), id="default"),
    ],
)
def test_everyday_mode_stays_inside_the_bar(argv: list[str], accepted: tuple[int, ...]) -> None:
    before = {p: p.read_bytes() for p in _ATLAS.rglob("*.md")}
    env = {**os.environ, "PYTHONPATH": str(_ROOT)}
    result = batched_process_time_ms([sys.executable, *argv], k=_K, cwd=str(_ROOT), env=env)
    print(f"{result['process_time_ms']}ms, {result['procs_per_call']} processes")
    assert result["rc"] in accepted, result
    assert result["process_time_ms"] <= _BAR_MS, result
    assert {p: p.read_bytes() for p in _ATLAS.rglob("*.md")} == before
