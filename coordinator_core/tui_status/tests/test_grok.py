from __future__ import annotations

import json

from coordinator_core.session import host_session_registry
from coordinator_core.ops.workflow_fire.session_runs import SessionRun
from coordinator_core.group_em import nomination
from coordinator_core.tui_status import fields, grok, session_status
from coordinator_core.tui_status.model import GROUP_EM_GLYPH
from pathlib import Path
import pytest

WF_ID = "97e4fae3-aa00-4123-8abc-def012345678"


def peers(tmp_path, monkeypatch, rows) -> None:
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": rows}), encoding="utf-8")
    routes = {}
    for row in rows:
        by_id = routes.setdefault(row["vendor"], {})
        sid = row["target"]
        by_id[sid] = None if sid in by_id else row["name"]
    (tmp_path / "router").mkdir()
    (tmp_path / "router" / "footer-routes.json").write_text(json.dumps(routes), encoding="utf-8")
    monkeypatch.setattr(fields, "peers_path", lambda: path)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: None)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "no-grok-home"))


def test_full_payload_prints_name_budget_used_and_spend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": "s1", "name": "grok-one"}])
    out = grok.line({"session_id": "s1", "context_window": {"remaining_percentage": 60},
                     "auto_compact_threshold_percent": 80, "cost": {"total_cost_usd": 1.234}})
    assert out == "grok-one · ▰▰▱▱▱ 50% ctx · ~$1.23 · wf idle"
    assert "unknown" not in out


def test_threshold_nested_under_context_window_renders_budget_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": "s1", "name": "grok-one"}])
    out = grok.line({"session_id": "s1", "context_window": {"remaining_percentage": 72, "auto_compact_threshold_percent": 80},
                     "cost": {"total_cost_usd": 1.5}})
    assert out == "grok-one · ▰▰▱▱▱ 35% ctx · ~$1.50 · wf idle"
    assert "unknown" not in out


def test_budget_is_empty_at_full_window_and_full_at_compact() -> None:
    assert grok.budget_used(100, 80) == 0.0
    assert grok.budget_used(20, 80) == 100.0
    assert grok.budget_used(0, 80) == 125.0
    assert grok.line({"context_window": {
        "remaining_percentage": 100, "auto_compact_threshold_percent": 80}}).startswith("▱▱▱▱▱ 0% ctx")
    assert "▰▰▰▰▰ 100% ctx" in grok.line({"context_window": {
        "remaining_percentage": 20, "auto_compact_threshold_percent": 80}})
    assert "▰▰▰▰▰ 125% ctx" in grok.line({"context_window": {
        "remaining_percentage": 0, "auto_compact_threshold_percent": 80}})
    assert grok.budget_used(None, 80) is None
    assert grok.budget_used(50, 0) is None
    assert grok.budget_used(50, 101) is None
    assert grok.budget_used(True, 80) is None


def test_absent_keys_print_unknown_in_each_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    assert grok.line({}) == "unknown · unknown · wf idle"


def test_window_without_threshold_is_labelled_window_percent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    out = grok.line({"session_id": "s1", "context_window": {"remaining_percentage": 60}})
    assert out == "▰▰▱▱▱ 40% win · unknown · wf idle"
    assert grok.line({"session_id": "s1", "context_window": {"remaining_percentage": 60,
                                                              "auto_compact_threshold_percent": 0}}) == out


def test_cost_below_display_floor_or_zero_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    for cost in ({"total_cost_usd": 0.004}, {"total_cost_usd": 0}, {}, 3.0, None):
        assert grok.line({"cost": cost}).endswith("unknown · wf idle")
    assert grok.line({"cost": {"total_cost_usd": 0.005}}).endswith("~$0.01 · wf idle")


def test_session_in_active_sessions_prints_roster_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    home = tmp_path / "grokhome"
    home.mkdir()
    repo = tmp_path / "coordinator-content-repo"
    (repo / ".git").mkdir(parents=True)
    sid = "01a1c2d6-f3c4-7340-92bd-257341b50f06"
    (home / "active_sessions.json").write_text(json.dumps(
        [{"session_id": sid, "cwd": str(repo), "pid": 1}]), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(home))
    out = grok.line({"session_id": sid, "cost": {"total_cost_usd": 1.23}})
    assert out == "unknown · ~$1.23 · wf idle"
    (tmp_path / "router" / "footer-routes.json").write_text(
        json.dumps({"grok": {sid: "grok-coordinator-content-repo"}}), encoding="utf-8")
    assert grok.line({"session_id": sid, "cost": {"total_cost_usd": 1.23}}) == (
        "grok-coordinator-content-repo · unknown · ~$1.23 · wf idle")
    assert grok.line({"session_id": "nope"}).startswith("unknown")


def test_ambiguous_peer_rows_print_unknown_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": "s1", "name": "a"},
                                  {"vendor": "grok", "target": "s1", "name": "b"}])
    assert grok.line({"session_id": "s1"}).startswith("unknown")


SID_A = "01a1c2d6-f3c4-7340-92bd-257341b50f06"
SID_B = "01a1c2d6-f3c4-7340-92bd-257341b50f07"


class Registry:
    """A stand-in native registry: session id -> current SessionOwner."""

    def __init__(self) -> None:
        self.owners: dict[str, session_status.SessionOwner] = {}

    def register(self, sid: str, generation: str) -> session_status.SessionOwner:
        self.owners[sid] = session_status.SessionOwner(sid, generation)
        return self.owners[sid]

    def resolve(self, sid: str):
        return self.owners.get(sid)


@pytest.fixture
def wf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    peers(tmp_path, monkeypatch, [])
    registry = Registry()
    store = session_status.SessionStatusStore(tmp_path / "status", resolve_owner=registry.resolve)
    monkeypatch.setattr(grok, "_store", lambda: store)
    return registry, store


def run(stage: str, outcome: str | None = None, code: int | None = None) -> SessionRun:
    return SessionRun(WF_ID, stage, outcome, exit_code=code)


def test_idle_session_prints_no_workflow_slot(wf) -> None:
    registry, _ = wf
    registry.register(SID_A, "g1")
    assert grok.line({"session_id": SID_A}).endswith(" · wf idle")


def test_run_lifecycle_start_progress_completion_and_failure(wf) -> None:
    registry, store = wf
    owner = registry.register(SID_A, "g1")
    for stage in ("staged", "merging"):
        store.publish(owner, run=run(stage))
        assert grok.line({"session_id": SID_A, "cost": {"total_cost_usd": 1}}).endswith(f" · wf {WF_ID} {stage}")
    store.publish(owner, run=run("landed", "landed", 0))
    assert grok.line({"session_id": SID_A}).endswith(f" · wf {WF_ID} landed")
    store.publish(owner, run=run("halted", "halted", 1))
    assert grok.line({"session_id": SID_A}).endswith(f" · wf {WF_ID} halted exit 1")
    store.publish(owner, run=None)
    assert grok.line({"session_id": SID_A}).endswith(" · wf idle")


def test_only_the_exact_native_session_renders_its_run(wf) -> None:
    registry, store = wf
    store.publish(registry.register(SID_A, "g1"), run=run("staged"))
    registry.register(SID_B, "g1")
    assert f"wf {WF_ID} staged" in grok.line({"session_id": SID_A})
    for payload in ({"session_id": SID_B}, {"session_id": "s1"}, {}):
        assert grok.line(payload).endswith(" · wf idle") and WF_ID not in grok.line(payload)


def test_restart_rotates_registration_and_hides_the_previous_run(wf) -> None:
    registry, store = wf
    store.publish(registry.register(SID_A, "g1"), run=run("halted", "halted", 1))
    assert "halted" in grok.line({"session_id": SID_A})
    new_owner = registry.register(SID_A, "g2")
    assert grok.line({"session_id": SID_A}).endswith(" · wf idle")
    store.publish(new_owner, run=run("staged"))
    assert f"wf {WF_ID} staged" in grok.line({"session_id": SID_A})


def test_unreadable_store_degrades_to_an_absent_slot(wf, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken():
        raise RuntimeError("store down")

    monkeypatch.setattr(grok, "_store", broken)
    assert grok.line({"session_id": SID_A, "cost": {"total_cost_usd": 1}}).endswith("~$1.00 · wf idle")
    assert WF_ID not in grok.line({"session_id": SID_A})


def test_context_and_spend_precede_compact_workflow_state(wf) -> None:
    registry, store = wf
    store.publish(registry.register(SID_A, "g1"), run=run("staged"))
    out = grok.line({"session_id": SID_A, "context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
                     "cost": {"total_cost_usd": 1.234}})
    assert out.endswith(f"▰▰▱▱▱ 50% ctx · ~$1.23 · wf {WF_ID} staged")
    assert len(out.splitlines()) == 1


def test_to_model_carries_native_facts_and_line_renders_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.tui_status.model import StatusModel, render

    peers(tmp_path, monkeypatch, [])
    monkeypatch.setenv("COLUMNS", "200")
    payload = {"context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
               "cost": {"total_cost_usd": 1.5}, "model": "grok-4", "effort": "high"}
    status = grok.to_model(payload)
    assert status == StatusModel(name=None, context_pct=50.0, context_basis="compaction", usd=1.5,
                                 model="grok-4", effort="high")
    assert grok.line(payload) == render(status, family="grok", columns=200)
    assert grok.line(payload) == "grok-4 · high · ▰▰▱▱▱ 50% ctx · ~$1.50 · wf idle"


def test_context_tokens_is_read_when_current_usage_is_absent_and_current_usage_wins_when_present() -> None:
    window = {"context_window_size": 1_000_000, "context_tokens": 200_000}
    assert grok.tokens_budget_used(window, 40) == pytest.approx(50.0)
    assert grok.tokens_budget_used({**window, "context_tokens": 0}, 40) is None
    assert grok.tokens_budget_used({**window, "context_tokens": True}, 40) is None
    assert grok.tokens_budget_used({**window, "context_window_size": 0}, 40) is None
    assert grok.tokens_budget_used(window, 0) is None
    both = {**window, "current_usage": {"input_tokens": 100_000}}
    assert grok.tokens_budget_used(both, 40) == pytest.approx(25.0)


def test_dict_effort_level_renders_in_its_own_slot_without_a_duplicate_suffix(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    status = grok.to_model({"model": {"id": "Grok 4.7 (High)"}, "effort": {"level": "high"}})
    assert (status.model, status.effort) == ("Grok 4.7", "high")
    status = grok.to_model({"model": {"id": "grok-4.7", "effort": {"level": "low"}}})
    assert (status.model, status.effort) == ("grok-4.7", "low")


def _summary(home: Path, cwd: str, sid: str, **facts) -> None:
    import urllib.parse

    folder = home / "sessions" / urllib.parse.quote(cwd, safe="") / sid
    folder.mkdir(parents=True)
    (folder / "summary.json").write_text(json.dumps({"info": {"id": sid, "cwd": cwd}, **facts}), encoding="utf-8")


def test_summary_json_fills_a_model_and_effort_the_payload_omits(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    home = tmp_path / "grokhome"
    monkeypatch.setenv("GROK_HOME", str(home))
    _summary(home, "/work/repo", SID_A, current_model_id="grok-4.7", reasoning_effort="medium")
    by_cwd = grok.to_model({"session_id": SID_A, "cwd": "/work/repo"})
    by_scan = grok.to_model({"session_id": SID_A})
    assert (by_cwd.model, by_cwd.effort) == ("grok-4.7", "medium") == (by_scan.model, by_scan.effort)
    keeps = grok.to_model({"session_id": SID_A, "model": "grok-5", "effort": "high"})
    assert (keeps.model, keeps.effort) == ("grok-5", "high")
    assert grok.to_model({"session_id": SID_B}).model is None
    assert grok.to_model({"session_id": "s1"}).model is None
    assert grok.line({"session_id": SID_A, "cwd": "/work/repo"}).startswith("grok-4.7 · medium · ")


def test_session_model_carries_name_run_model_and_effort(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": SID_A, "name": "grok-one"}])
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    _summary(tmp_path / "grokhome", "/work/repo", SID_A, current_model_id="grok-4.7", reasoning_effort="high")
    status = grok.session_model(SID_A)
    assert (status.name, status.model, status.effort, status.context_pct, status.usd) == (
        "grok-one", "grok-4.7", "high", None, None)
    assert grok.session_model("s1").model is None


def _hold(monkeypatch: pytest.MonkeyPatch, record):
    def read(cwd, directory=None, now=None):
        if record == "error":
            raise OSError("unreadable holder")
        return record
    monkeypatch.setattr(nomination, "read_authoritative", read)


def test_holder_session_prints_the_group_em_glyph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": "s1", "name": "grok-one"}])
    _hold(monkeypatch, {"session_id": "s1"})
    payload = {"session_id": "s1", "cwd": str(tmp_path),
               "context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
               "cost": {"total_cost_usd": 1.5}}

    status = grok.to_model(payload)
    out = grok.line(payload)

    assert status.group_em is True
    assert out.startswith(GROUP_EM_GLYPH)
    assert "50% ctx" in out
    assert "~$1.50" in out

    monkeypatch.setattr(grok, "terminal_columns", lambda: 30)
    narrow = grok.line(payload)
    assert narrow.startswith(GROUP_EM_GLYPH)
    assert fields._columns(narrow) <= 30


def test_another_sessions_holder_record_omits_the_glyph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "grok", "target": "s1", "name": "grok-one"}])
    _hold(monkeypatch, {"session_id": "someone-else"})
    payload = {"session_id": "s1", "cwd": str(tmp_path),
               "context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
               "cost": {"total_cost_usd": 1.5}}

    assert grok.to_model(payload).group_em is False
    out = grok.line(payload)
    assert GROUP_EM_GLYPH not in out
    assert "50% ctx" in out and "~$1.50" in out


def test_missing_cwd_or_read_error_leaves_group_em_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    payload = {"session_id": "s1",
               "context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
               "cost": {"total_cost_usd": 1.5}}
    assert grok.to_model(payload).group_em is False
    assert GROUP_EM_GLYPH not in grok.line(payload)

    _hold(monkeypatch, "error")
    broken = {**payload, "cwd": str(tmp_path)}
    assert grok.to_model(broken).group_em is False
    assert GROUP_EM_GLYPH not in grok.line(broken)
    assert grok.line({}) == "unknown · unknown · wf idle"


def test_reference_model_round_trips_the_shared_reference() -> None:
    from coordinator_core.tui_status.model import REFERENCE

    assert grok.reference_model() == REFERENCE


def _holder(monkeypatch, value) -> None:
    from coordinator_core.group_em import gem_home

    if isinstance(value, Exception):
        def boom():
            raise value
        monkeypatch.setattr(gem_home, "gem_holder", boom)
    else:
        monkeypatch.setattr(gem_home, "gem_holder", lambda: value)


def test_seat_holder_session_shows_the_group_em_glyph(tmp_path, monkeypatch) -> None:
    from coordinator_core.tui_status.model import GROUP_EM_GLYPH

    peers(tmp_path, monkeypatch, [])
    _holder(monkeypatch, {"session_id": SID_A, "live": True})
    assert GROUP_EM_GLYPH in grok.line({"session_id": SID_A})
    assert grok.to_model({"session_id": SID_A}).group_em is True
    assert grok.session_model(SID_A).group_em is True


@pytest.mark.parametrize(
    "holder",
    [None, {"session_id": "other", "live": True}, {"session_id": SID_A, "live": False}, RuntimeError("nope")],
    ids=["no-holder", "other-session", "not-live", "raising-read"],
)
def test_non_holder_or_failed_read_omits_the_glyph(tmp_path, monkeypatch, holder) -> None:
    from coordinator_core.tui_status.model import GROUP_EM_GLYPH

    peers(tmp_path, monkeypatch, [])
    _holder(monkeypatch, holder)
    assert GROUP_EM_GLYPH not in grok.line({"session_id": SID_A})
    assert grok.to_model({"session_id": SID_A}).group_em is False
    assert grok.session_model(SID_A).group_em is False


def test_payload_without_session_id_omits_the_glyph(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    _holder(monkeypatch, {"session_id": SID_A, "live": True})
    assert grok.to_model({}).group_em is False
