"""One footer formatter serves the agy, grok and status-bar renderers."""
from types import SimpleNamespace

from coordinator_core.tui_status import agy, grok
from coordinator_core.tui_status.fields import footer

RUN_ID = "warp-2026-12-02-statusline-selectable-copyable-14f72c-20261202T123955-1ddeba"


def _run(**over):
    return SimpleNamespace(**{"run_id": RUN_ID, "terminal_outcome": None, "stage": "C1", "exit_code": None, **over})


def test_footer_keeps_the_whole_run_id_and_prefers_outcome_over_stage():
    assert footer(_run()) == f"wf {RUN_ID} C1"
    assert footer(_run(terminal_outcome="done")) == f"wf {RUN_ID} done"
    assert footer(_run(stage=None)) == f"wf {RUN_ID} unknown"


def test_footer_shows_a_nonzero_exit_only():
    assert footer(_run(exit_code=2)) == f"wf {RUN_ID} C1 exit 2"
    assert footer(_run(exit_code=0)) == f"wf {RUN_ID} C1"
    assert footer(_run(exit_code=True)) == f"wf {RUN_ID} C1"


def test_no_run_is_idle_only_when_asked_and_a_blank_run_id_is_absent():
    assert footer(None) is None
    assert footer(None, idle=True) == "wf idle"
    assert footer(_run(run_id="")) is None


def test_agy_and_grok_workflow_tokens_use_the_shared_footer(monkeypatch):
    sid = "947d8f79-0000-4000-8000-0000000000b1"
    status = SimpleNamespace(run=_run(exit_code=3))
    store = SimpleNamespace(read=lambda s: status)
    monkeypatch.setattr(grok, "_store", lambda: store)
    monkeypatch.setattr(agy, "_status_store", lambda: store)
    want = footer(status.run)
    assert grok.workflow_token(sid) == want
    assert agy.workflow_token({"session_id": sid}) == want
