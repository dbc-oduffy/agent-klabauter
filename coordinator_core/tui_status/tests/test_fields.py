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
    repo = tmp_path / "DoE-claude"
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
    repo = tmp_path / "DoE-claude"
    (repo / ".git").mkdir(parents=True)
    conv = "11111111-2222-3333-4444-555555555555"
    (legs / f"{conv}.json").write_text(json.dumps(
        {"conversation": conv, "pid": 1, "cwd": str(repo)}), encoding="utf-8")
    assert resolve_name("agy", ["s-other", conv]) is None
    assert resolve_name("agy", ["99999999-2222-3333-4444-555555555555"]) is None


def test_format_line_unknown_slots_never_zero_or_full() -> None:
    line = format_line(None, None, None)
    assert line == "unknown · unknown"
    assert "0" not in line and "▰" not in line
    assert format_line(None, 40, 1.5, columns=18) == "40% ctx · ~$1.50"


def test_format_line_observed_values_and_middle() -> None:
    line = format_line("me", 40, 1.5, middle=("gpt", "high"))
    assert line == "me · ▰▰▱▱▱ 40% ctx · ~$1.50 · gpt · high"
    assert format_line("me", 0, 0.0).endswith("▱▱▱▱▱ 0% ctx · ~$0.00")


def test_format_line_partial_marks_cost_only_when_observed() -> None:
    assert format_line("me", None, 2, partial=True).endswith("~$2.00+ [coverage incomplete]")
    assert "incomplete" not in format_line("me", None, None, partial=True)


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
