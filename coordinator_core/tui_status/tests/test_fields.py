from __future__ import annotations

import json

from coordinator_core.tui_status import fields
from coordinator_core.tui_status.fields import format_line, resolve_name
from pathlib import Path
import pytest


def peers(tmp_path, monkeypatch, rows) -> None:
    path = tmp_path / "unimatrix" / "peers.json"
    snapshot = path.parent / "router" / "footer-routes.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(fields, "peers_path", lambda: path)


def test_single_match_returns_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, {"grok": {"s1": "g-one"}, "codex": {"s1": "c-one"}})
    assert resolve_name("grok", ["s1"]) == "g-one"
    assert resolve_name("grok", ["x", "s1"]) == "g-one"


def test_zero_or_ambiguous_match_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, {"agy": {"s1": "a", "s2": "b"}})
    assert resolve_name("agy", ["s1", "s2"]) is None
    assert resolve_name("agy", ["nope"]) is None
    assert resolve_name("agy", []) is None


def test_missing_or_bad_peers_file_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fields, "peers_path", lambda: tmp_path / "peers.json")
    assert resolve_name("grok", ["s1"]) is None
    bad = tmp_path / "router" / "footer-routes.json"
    bad.parent.mkdir()
    bad.write_text("{", encoding="utf-8")
    assert resolve_name("grok", ["s1"]) is None


def test_oversize_route_snapshot_does_not_resolve_names(tmp_path, monkeypatch) -> None:
    path = tmp_path / "peers.json"
    snapshot = path.parent / "router" / "footer-routes.json"
    snapshot.parent.mkdir()
    monkeypatch.setattr(fields, "peers_path", lambda: path)
    body = b'{"grok":{"s1":"g-one"}}'
    limit = 1 << 20
    snapshot.write_bytes(body.ljust(limit))
    assert resolve_name("grok", ["s1"]) == "g-one"
    snapshot.write_bytes(body.ljust(limit + 1))
    assert resolve_name("grok", ["s1"]) is None


def test_grok_session_needs_a_published_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, {})
    home = tmp_path / "grokhome"
    home.mkdir()
    repo = tmp_path / "coordinator-content-repo"
    (repo / ".git").mkdir(parents=True)
    sid = "01a1c2d6-f3c4-7340-92bd-257341b50f06"
    (home / "active_sessions.json").write_text(json.dumps(
        [{"session_id": sid, "cwd": str(repo), "pid": 1}]), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(home))
    assert resolve_name("grok", [sid]) is None
    assert resolve_name("grok", ["other"]) is None


def test_published_route_wins_over_grok_session_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, {"grok": {"s1": "from-router"}})
    home = tmp_path / "grokhome"
    home.mkdir()
    (home / "active_sessions.json").write_text(json.dumps(
        [{"session_id": "s1", "cwd": str(tmp_path), "pid": 1}]), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(home))
    assert resolve_name("grok", ["s1"]) == "from-router"


def test_agy_leg_record_needs_a_published_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, {})
    legs = tmp_path / "unimatrix" / "agy-legs"
    legs.mkdir()
    repo = tmp_path / "coordinator-content-repo"
    (repo / ".git").mkdir(parents=True)
    conv = "11111111-2222-3333-4444-555555555555"
    (legs / f"{conv}.json").write_text(json.dumps(
        {"conversation": conv, "pid": 1, "cwd": str(repo)}), encoding="utf-8")
    assert resolve_name("agy", ["s-other", conv]) is None
    assert resolve_name("agy", ["99999999-2222-3333-4444-555555555555"]) is None


SID = "01a1c2d6-f3c4-7340-92bd-257341b50f06"
SID2 = "11111111-2222-3333-4444-555555555555"


def registry(monkeypatch, rows) -> None:
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "lookup", lambda sid, directory=None: rows.get(sid))


def row(provider="agy", name="agy-pending", version=1) -> dict:
    return {"provider": provider, "name": name, "address_version": version, "pid": 1, "start_epoch": 1,
            "observed_at": 1.0, "registration_generation": "g1", "cwd": "/tmp"}


def test_pending_session_without_a_route_resolves_its_live_registry_alias(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {})
    registry(monkeypatch, {SID: row()})
    assert resolve_name("agy", [SID]) == "agy-pending"
    assert resolve_name("agy", ["not-a-uuid", SID]) == "agy-pending"
    monkeypatch.setattr(fields, "peers_path", lambda: tmp_path / "absent" / "peers.json")
    assert resolve_name("agy", [SID]) == "agy-pending"


def test_registry_alias_needs_the_matching_provider_address_version_and_a_name(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {})
    registry(monkeypatch, {SID: row(provider="grok"), SID2: row(version=None)})
    assert resolve_name("agy", [SID]) is None
    assert resolve_name("agy", [SID2]) is None
    registry(monkeypatch, {SID: row(name="")})
    assert resolve_name("agy", [SID]) is None


def test_registry_alias_maps_vibe_to_the_mistral_provider_and_refuses_distinct_names(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {})
    registry(monkeypatch, {SID: row(provider="mistral", name="vibe-one"), SID2: row(provider="mistral", name="vibe-two")})
    assert resolve_name("vibe", [SID]) == "vibe-one"
    assert resolve_name("mistral", [SID]) == "vibe-one"
    assert resolve_name("vibe", [SID, SID2]) is None


def test_a_registry_row_missing_its_keys_yields_none_but_an_unrelated_error_propagates(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {})
    legacy = row()
    del legacy["registration_generation"], legacy["pid"]
    registry(monkeypatch, {SID: legacy})
    assert resolve_name("agy", [SID]) is None

    def boom(sid, directory=None):
        raise RuntimeError("unrelated")

    monkeypatch.setattr(fields_host_session_registry(), "lookup", boom)
    with pytest.raises(RuntimeError):
        resolve_name("agy", [SID])


def fields_host_session_registry():
    from coordinator_core.session import host_session_registry

    return host_session_registry


def test_published_route_wins_over_the_registry_alias(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {"agy": {SID: "from-router"}})
    registry(monkeypatch, {SID: row()})
    assert resolve_name("agy", [SID]) == "from-router"


def test_ambiguous_published_routes_do_not_fall_back_to_the_registry(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, {"agy": {SID: "a", SID2: "b"}})
    registry(monkeypatch, {SID: row()})
    assert resolve_name("agy", [SID, SID2]) is None


def test_clean_model_effort_strips_the_suffix_and_reads_a_mapping_effort() -> None:
    clean = fields.clean_model_effort
    assert clean("Gemini 4 Carbon (Medium)", "medium") == ("Gemini 4 Carbon", "medium")
    assert clean("Gemini 4 Carbon (Medium)", None) == ("Gemini 4 Carbon", "medium")
    assert clean("gpt-5 (XHigh)", None) == ("gpt-5", "xhigh")
    assert clean("grok-4", {"level": "Medium"}) == ("grok-4", "Medium")
    assert clean("grok-4", {"effort": "high"}) == ("grok-4", "high")
    assert clean("Model (Extra Deep)", "extra deep") == ("Model", "extra deep")
    assert clean("grok-4", {"level": 3}) == ("grok-4", None)
    assert clean(None, "") == (None, None)
    assert clean("(Medium)", None) == ("(Medium)", None)
    assert clean("Opus (beta)", None) == ("Opus (beta)", None)


def test_format_line_puts_lead_optional_between_name_and_context_and_idle_in_the_workflow_slot() -> None:
    line = format_line("me", 40, 1.5, middle=("repo",), lead_optional=("gpt", "high"), idle="wf idle", run_slot=True)
    assert line == "me · gpt · high · ▰▰▱▱▱ 40% ctx · ~$1.50 · wf idle · repo"
    assert format_line("me", 40, 1.5, lead_optional=("gpt", None, "")) == "me · gpt · ▰▰▱▱▱ 40% ctx · ~$1.50"


def test_format_parts_reports_the_context_slot_and_sheds_lead_optional_last_first() -> None:
    parts, at = fields.format_parts("me", 40, 1.5, lead_optional=("gpt", "high"))
    assert parts[at] == "▰▰▱▱▱ 40% ctx"
    base = "me · ▰▰▱▱▱ 40% ctx · ~$1.50"
    for columns, want in ((len(base) + 6, "me · gpt · ▰▰▱▱▱ 40% ctx · ~$1.50"),
                          (len(base) + 5, base),
                          (len(base) + 3, base)):
        assert format_line("me", 40, 1.5, lead_optional=("gpt", "high"), columns=columns) == want
    full = "me · gpt · high · ▰▰▱▱▱ 40% ctx · ~$1.50"
    assert format_line("me", 40, 1.5, lead_optional=("gpt", "high"), columns=len(full)) == full
    assert fields.format_parts("me", 40, 1.5, columns=3)[1] is None


def test_served_columns_come_from_the_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((80, 24)))
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("COORDINATOR_SERVED_ENTRYPOINT", raising=False)
    assert fields.terminal_columns() == 80
    monkeypatch.setenv("COORDINATOR_SERVED_ENTRYPOINT", "statusline")
    assert fields.terminal_columns() is None
    monkeypatch.setenv("COLUMNS", "42")
    assert fields.terminal_columns() == 42


def test_format_line_unknown_slots_never_zero_or_full() -> None:
    line = format_line(None, None, None)
    assert line == "unknown · unknown"
    assert "0" not in line and "▰" not in line
    assert format_line(None, 40, 1.5, columns=18) == "40% ctx · ~$1.50"


def test_format_line_observed_values_and_middle() -> None:
    line = format_line("me", 40, 1.5, middle=("gpt", "high"))
    assert line == "me · ▰▰▱▱▱ 40% ctx · ~$1.50 · gpt · high"
    assert format_line("me", 0, 0.0).endswith("▱▱▱▱▱ 0% ctx · ~$0.00")


def test_format_line_partial_cost_carries_no_mark() -> None:
    assert format_line("me", None, 2.55, partial=True) == "me · unknown · ~$2.55"
    assert "+" not in format_line("me", None, None, partial=True)


def test_format_line_cost_note_follows_the_cost_and_needs_an_observed_cost() -> None:
    note = "(no price: opus-9)"
    assert format_line("me", None, 2.71, cost_note=note) == "me · unknown · ~$2.71 (no price: opus-9)"
    assert format_line("me", None, 2.71, partial=True, cost_note=note).endswith("~$2.71 (no price: opus-9)")
    assert format_line("me", None, None, cost_note=note) == "me · unknown · unknown"


def test_format_line_sheds_the_cost_note_after_gauge_cells_and_before_telemetry() -> None:
    note = "(no price: opus-9)"
    line = lambda columns: format_line("me", 40, 2.71, partial=True, cost_note=note, columns=columns,
                                       ascii_context=True, middle=("repo",))
    full = "me · ## 40% ctx · ~$2.71 (no price: opus-9)"
    assert line(200) == f"{full} · repo"
    assert line(len(full)) == full
    assert line(len(full) - 1) == "me · 40% ctx · ~$2.71 (no price: opus-9)"
    assert line(len("me · 40% ctx · ~$2.71 (no price: opus-9)") - 1) == "me · 40% ctx · ~$2.71"


def test_format_line_has_no_remaining_label_option() -> None:
    with pytest.raises(TypeError):
        format_line("me", 40, None, label_remaining=True)
    assert "left" not in format_line("me", 40, None)


def test_format_line_basis_labels_compaction_ctx_and_window_win() -> None:
    assert format_line(None, 40, None) == "▰▰▱▱▱ 40% ctx · unknown"
    assert format_line(None, 40, None, basis="compaction") == format_line(None, 40, None)
    assert format_line(None, 40, None, basis="window") == "▰▰▱▱▱ 40% win · unknown"
    assert format_line(None, 40, None, basis="window", ascii_context=True) == "## 40% win · unknown"


def test_format_line_gauge_caps_but_label_keeps_overshoot() -> None:
    assert format_line(None, 112, None, ascii_context=True) == "##### 112% ctx · unknown"
    assert format_line(None, None, None, basis="window") == "unknown · unknown"


def test_format_line_refuses_an_unknown_basis() -> None:
    with pytest.raises(ValueError, match="basis"):
        format_line(None, 40, None, basis="left")


def test_width_prioritizes_whole_name_and_telemetry_in_terminal_columns() -> None:
    name = "grok-東京e\u0301"
    line = format_line(name, 40, 1.5, middle=("gpt",), columns=29, ascii_context=True)
    assert line == f"{name} · 40% ctx · ~$1.50"
    assert format_line(name, 40, 1.5, columns=28, ascii_context=True) == f"{name} · 40% ctx"
    assert format_line(name, None, None, columns=10) == name


def test_grok_ascii_gauge_uses_the_ctx_label() -> None:
    assert format_line("grok-short", 30, 1.23, columns=80, ascii_context=True) == (
        "grok-short · ## 30% ctx · ~$1.23"
    )
    assert format_line("grok-short", 30, 1.23, columns=30, ascii_context=True) == (
        "grok-short · 30% ctx · ~$1.23"
    )


def test_run_slot_keeps_run_id_and_stage_in_a_narrow_column_with_distinct_labels() -> None:
    ids = ("ask-20261203T212859-001d69", "ask-20261203T161019-08a3dc")
    assert fields.run_label(ids[0]) != fields.run_label(ids[1])
    assert fields.run_label(ids[0]).endswith("001d69") and fields.run_label(ids[1]).endswith("08a3dc")
    base = "n · ## 40% ctx · ~$1.50"
    for run_id in ids:
        run = {"run_id": run_id, "stage": "review", "next_action": "wait", "freshness": "live"}
        wide = format_line("n", 40, 1.5, run=run, columns=200, run_slot=True, ascii_context=True)
        assert wide.endswith(f"wf {run_id} review -> wait")
        bare = f"{base} · wf {run_id} review"
        assert format_line("n", 40, 1.5, run=run, columns=len(bare), run_slot=True, ascii_context=True).endswith(
            f"wf {run_id} review")
        narrow = format_line("n", 40, 1.5, run=run, columns=len(bare) - 1, run_slot=True, ascii_context=True)
        assert narrow.endswith(f"wf {fields.run_label(run_id)} review")
        assert format_line("n", 40, 1.5, run=run, columns=len(base) + 3, run_slot=True,
                           ascii_context=True) == base
