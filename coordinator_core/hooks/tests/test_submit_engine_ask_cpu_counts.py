"""A warm engine-ask submit evaluates no ruling and lists none of the directories it has a pointer for.

Drives `hooks.submit_engine_ask.evaluate` at default arguments through the real `dispatch.emit` with the harness of
`scripts/measure_submit_path_cpu.py`; counts only, no wall time. The second submit of a new sizing over an unchanged plan
text is warm: 0 ruling detector calls and 0 listings of state/warp, state/sizings, docs/research, the token dirs and the
headless fires dir. The ruling dirs' stat pass and the sizing's own run-index dir are exempt.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_PROBE_PATH = Path(__file__).resolve().parents[3] / "scripts" / "measure_submit_path_cpu.py"
_spec = importlib.util.spec_from_file_location("measure_submit_path_cpu", _PROBE_PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


@pytest.fixture(scope="module")
def submits(tmp_path_factory: pytest.TempPathFactory) -> list[dict]:
    """Rows of three submits: a first, a second over the unchanged plan text, a third over an edited plan text."""
    mp = pytest.MonkeyPatch()
    try:
        for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                     "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID", "CLAUDE_CODE_SESSION_ID"):
            mp.delenv(name, raising=False)
        mp.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
        mp.setenv("COORDINATOR_SESSION_ID", probe.SESSION_ID)
        mp.setattr(ask_compose, "_read_plan_blitz", lambda: probe.BLITZ_STUB)
        root = probe.build_repo(tmp_path_factory.mktemp("submit-counts") / "repo", foreign_runs=50)
        base = (root / probe.PLAN_REL).read_text(encoding="utf-8")
        rows = []
        for n, text in ((1, base), (2, base), (3, base + "\n<!-- edited plan text -->\n")):
            probe.write_plan(root, text)
            rel = probe.put_sizing(root, n)
            rows.append(probe.run_submit(root, "workflow", rel, run=n, plan_text_new=text is not base)[0])
        return rows
    finally:
        mp.undo()


def test_every_submit_reaches_the_gate_and_composes(submits: list[dict]) -> None:
    """Guards the counts below: a refused submit would report zero for want of running."""
    for row in submits:
        assert row["decision"] == "allow", row.get("reason")
        assert row["compose_attempts"] >= 1, row
    assert submits[0]["gate_evaluations"] >= 1, submits[0]


def test_the_second_submit_over_an_unchanged_plan_runs_the_ruling_detector_zero_times(submits: list[dict]) -> None:
    second = submits[1]
    assert second["gate_evaluations"] == 0, f"{second['gate_evaluations']} detector calls on a warm submit"


def test_a_changed_plan_text_runs_the_ruling_detector_again(submits: list[dict]) -> None:
    """The other side of the decision: a new plan text is judged."""
    assert submits[2]["gate_evaluations"] >= 1, submits[2]


def test_the_second_submit_lists_none_of_the_directories_it_has_a_pointer_for(submits: list[dict]) -> None:
    second = submits[1]
    callers = [line for line in second["listing_callers"] if line.split(" <- ")[0] in probe.FORBIDDEN_LISTINGS]
    # The one allowed listing: an undated record name is looked for in each month folder (5cf83a48692).
    assert callers == ["state/sizings <- output_tree_layout._month_dirs x1"], callers
    assert second["forbidden_listings"] == 1, f"{second['forbidden_listings']} listings: {callers}"
