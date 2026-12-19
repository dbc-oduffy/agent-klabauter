"""The review leg's JS blocker fragment, run under node over a real `review_reverify` result, never blocks on a designed_red node."""
from __future__ import annotations

import json
import shutil
import subprocess
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.tests.test_review_reverify import (  # noqa: F401  (world is a fixture)
    _revert, world,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REAL_POPEN = subprocess.Popen  # the `world` fixture swaps Popen for a refusing stub; node needs the real one
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node absent")

MARKED_SRC = "import pytest\n\n\n@pytest.mark.designed_red\ndef test_n():\n    assert False\n"
MARKED_NODE = "tests/test_other.py::test_n"
PLAIN_NODE = "tests/test_plain.py::test_p"

_PROGRAM = """
const _rv = %s;
%s
console.log(JSON.stringify({ failing: _rvFailing, gaps: _rvGaps }));
"""


def _blockers(result: dict) -> dict:
    program = _PROGRAM % (json.dumps(result), ask_compose._test_blockers_js("_rv", "_rv"))
    with mock.patch.object(subprocess, "Popen", _REAL_POPEN):
        out = subprocess.run(
            [NODE, "-"], input=program, capture_output=True, text=True, check=True, **no_console_creationflags()
        ).stdout.strip()
    return json.loads(out)


@needs_node
def test_only_designed_red_leaves_failing_and_gaps_empty(world) -> None:
    root, _orig, _declared = world
    (root / "tests/test_other.py").write_text(MARKED_SRC, encoding="utf-8")

    result = _revert(root, [MARKED_NODE])
    assert result["designed_red"] == [MARKED_NODE]

    out = _blockers({**result, "status_after": "fail", "failing": [MARKED_NODE]})
    assert out == {"failing": [], "gaps": []}


@needs_node
def test_an_unmarked_red_beside_a_designed_red_still_appears_in_gaps(world) -> None:
    root, _orig, _declared = world
    (root / "tests/test_other.py").write_text(MARKED_SRC, encoding="utf-8")
    (root / "tests/test_plain.py").write_text("def test_p():\n    assert False\n", encoding="utf-8")

    result = _revert(root, [MARKED_NODE, PLAIN_NODE])
    assert result["designed_red"] == [MARKED_NODE]

    out = _blockers({**result, "status_after": "fail", "failing": [MARKED_NODE, PLAIN_NODE]})
    assert [f["node_id"] for f in out["failing"]] == [PLAIN_NODE]
    assert len(out["gaps"]) == 1 and out["gaps"][0].startswith(PLAIN_NODE + ":")
