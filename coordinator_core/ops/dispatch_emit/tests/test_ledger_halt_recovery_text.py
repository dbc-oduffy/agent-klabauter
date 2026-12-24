"""The ledger-check halt's next_action names workflow.revise, the run id and the stating scope."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.halted_run_route import ROUTE_OP
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, ledger_halt_start
import pytest

pytestmark = pytest.mark.usefixtures("readable_bodies")

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        **REVIEW_KW,
    )


def _halt_text(script: str) -> str:
    start = ledger_halt_start(script)
    return script[start : script.index("}; }", start)]


def test_ledger_halt_names_revise_run_id_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _halt_text(_script(monkeypatch))
    assert "coordinator-invoke workflow.revise" in text
    assert "_runId" in text
    assert "`verbatim` carries the PM words ruling them out, recorded as the ruling and adding no row" in text
    assert "The resume continues at the ledger check." in text
    assert "note stating scope" not in text
    assert "verbatim stating scope" not in text
    assert "_ledgerBlocking(_ledger)" in text
    assert "or fix the change" not in text


def test_ledger_halt_names_add_task_when_remaining_paths_are_uncovered(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    text = _halt_text(script)
    assert "_gate.resume_ledger?.remaining_leg?.unwritable ?? []" in script
    assert "plan.tasks.mutate verb add-task (params plan_path=' + (_planRel" in script
    assert text.index("+ _addTaskRemedy") < text.index("Resume the same sizing")
    assert "_uncoveredPaths.length ?" in script
    assert text.count("_addTaskRemedy") == 1


def test_ledger_halt_names_landed_close_route_in_both_rulable_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _halt_text(_script(monkeypatch))
    assert text.count(f"'{ROUTE_OP}' + ' {{run_id: ' + _runId + ', sha: <the halt commit>}}.'") == 2
    assert text.count("{run_id: ' + _runId + ', sha: <the halt commit>}.") == 2
