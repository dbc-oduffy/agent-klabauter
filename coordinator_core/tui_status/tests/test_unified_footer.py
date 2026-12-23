"""Verify the shared visible and copy projections."""
import json
from types import SimpleNamespace

from coordinator_core.tui_status import agy, fields, grok
from coordinator_core.tui_status.fields import footer, format_line, run_label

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


def test_visible_and_copy_projections_keep_their_own_identity_at_narrow_width():
    run = _run(terminal_outcome="failed", exit_code=2)
    assert footer(run, compact=True) == "wf failed exit 2"
    visible = format_line("grok-myrepo-2", 54, 3.25, partial=True, run=run, columns=60)
    assert visible == "grok-myrepo-2 · ▰▰▰▱▱ 54% ctx · ~$3.25 · wf failed exit 2"
    assert format_line("grok-myrepo-2", 54, 3.25, run=run, columns=80).endswith(" · wf failed exit 2")
    assert footer(run) == f"wf {RUN_ID} failed exit 2"
    assert footer(vars(run), compact=True) == "wf failed exit 2"


def test_no_run_is_idle_only_when_asked_and_a_blank_run_id_is_absent():
    assert footer(None) is None
    assert footer(None, idle=True) == "wf idle"
    assert footer(_run(run_id="")) is None


def test_agy_and_grok_native_rows_show_only_the_published_route(monkeypatch, tmp_path):
    sid = "947d8f79-0000-4000-8000-0000000000b1"
    status = SimpleNamespace(run=_run(exit_code=3))
    store = SimpleNamespace(read=lambda s: status)
    monkeypatch.setattr(grok, "_store", lambda: store)
    monkeypatch.setattr(agy, "_status_store", lambda: store)
    monkeypatch.setattr(fields, "peers_path", lambda: tmp_path / "peers.json")
    monkeypatch.setenv("COLUMNS", "80")
    payload = {"session_id": sid}
    want = footer(status.run, compact=True, label=True)
    assert want == f"wf {run_label(RUN_ID)} C1 exit 3"
    for render in (grok.line, agy.line):
        assert render(payload) == f"unknown · unknown · {want}"
    router = tmp_path / "router"
    router.mkdir()
    (router / "footer-routes.json").write_text(
        json.dumps({"grok": {sid: "grok-short"}, "agy": {sid: "agy-short"}}),
        encoding="utf-8",
    )
    assert grok.line(payload) == f"grok-short · unknown · unknown · {want}"
    assert agy.line(payload) == f"agy-short · unknown · unknown · {want}"
    assert footer(status.run) == f"wf {RUN_ID} C1 exit 3"


def test_grok_and_agy_share_one_context_convention(monkeypatch, tmp_path):
    monkeypatch.setattr(fields, "peers_path", lambda: tmp_path / "peers.json")
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    window = {"used_percentage": 60, "remaining_percentage": 40, "auto_compact_threshold_percent": 80}
    assert grok.line({"context_window": window}) == "▰▰▰▰▱ 75% ctx · unknown · wf idle"
    assert agy.line({"context_window": window}) == "▰▰▰▰▱ 75% ctx · unknown · wf idle"
    bare = {"used_percentage": 60, "remaining_percentage": 40}
    assert grok.line({"context_window": bare}) == "▰▰▰▱▱ 60% win · unknown · wf idle"
    assert agy.line({"context_window": bare}) == "▰▰▰▱▱ 60% win · unknown · wf idle"
