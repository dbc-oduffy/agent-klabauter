"""Smoke tests for this tree's copy of `statusline.py`, run as a real process.

The behavioural suite lives beside the source in coordinator-content-repo
(`coordinator/tests/test_statusline_*.py`); this copy is gated byte-identical to it at publish.
These pin what a consumer install depends on: the inner statusline is read from the durable
settings home, never from inside the plugin root, and the visible line carries effort and the
context gauge.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SCRIPT = Path(__file__).resolve().parents[1] / "statusline.py"


def _real_engine_root() -> str | None:
    """The dispatch engine as this box really resolves it. A test's throwaway settings home holds
    no engine pointer, so the cost segment's engine import needs the root handed in explicitly."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from cc_invoke import require_dispatch_engine_on_path as r; print(r())")
    done = subprocess.run([sys.executable, "-c", code, str(_SCRIPT.parent / "lib")],
                          capture_output=True, timeout=30)
    lines = done.stdout.decode("utf-8").strip().splitlines()
    return lines[-1] if done.returncode == 0 and lines else None


def _run(stdin: bytes, settings_home: Path, *args: str, engine_root: str | None = None
         ) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if engine_root:
        env["COORDINATOR_ENGINE_ROOT"] = engine_root
    env["COORDINATOR_SETTINGS_HOME"] = str(settings_home)
    env["NO_COLOR"] = "1"
    env["CLAUDE_CONFIG_DIR"] = str(settings_home / "no-claude-config")
    env.pop("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", None)
    env.pop("COORDINATOR_STATUSLINE_GAUGE", None)
    return subprocess.run([sys.executable, str(_SCRIPT), *args], input=stdin,
                          capture_output=True, env=env, timeout=30,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _payload(session_id: str = "sl-smoke") -> bytes:
    return json.dumps({
        "session_id": session_id,
        "model": {"id": "claude-opus-5-5", "display_name": "Opus 5"},
        "effort": {"level": "high"},
        "context_window": {"used_percentage": 10, "context_window_size": 200000},
    }).encode("utf-8")


def test_own_line_renders_model_effort_and_gauge(tmp_path):
    result = _run(_payload(), tmp_path)
    assert result.returncode == 0
    line = result.stdout.decode("utf-8")
    assert "Opus 5" in line and "high" in line and "%" in line


_N1_USAGE = {"input_tokens": 1, "output_tokens": 8,
             "cache_creation_input_tokens": 1802, "cache_read_input_tokens": 122306}


def _n1_payload(current_usage) -> bytes:
    window = {"used_percentage": 31, "context_window_size": 1000000}
    if current_usage is not None:
        window["current_usage"] = current_usage
    return json.dumps({"session_id": "sl-n1", "model": {"id": "claude-opus-5-5", "display_name": "Opus 5"},
                       "effort": {"level": "high"}, "context_window": window}).encode("utf-8")


def _gauge_figure(result) -> int:
    import re
    assert result.returncode == 0
    match = re.search(r"(\d+)%", result.stdout.decode("utf-8"))
    assert match, result.stdout
    return int(match.group(1))


@pytest.mark.parametrize("usage", [_N1_USAGE, None, {"input_tokens": 0, "cache_read_input_tokens": 0}])
def test_the_gauge_after_compaction_reads_against_the_autocompact_window(tmp_path, monkeypatch, usage):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    figure = _gauge_figure(_run(_n1_payload(usage), tmp_path))
    assert 30 <= figure <= 34


@pytest.mark.parametrize("tokens, expected", [(387_000, 100), (193_500, 50), (300_000, 78), (400_000, 103)])
def test_the_gauge_reads_100_at_the_compaction_barrier(tmp_path, monkeypatch, tokens, expected):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": tokens}
    assert _gauge_figure(_run(_n1_payload(usage), tmp_path)) == expected


def test_a_percentage_only_payload_is_never_scaled_by_the_model_window(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    payload = json.loads(_n1_payload(None))
    payload["context_window"]["used_percentage"] = 80
    figure = _gauge_figure(_run(json.dumps(payload).encode("utf-8"), tmp_path))
    assert 80 <= figure <= 85


def test_a_payload_with_no_model_and_no_gauge_prints_nothing(tmp_path):
    result = _run(json.dumps({"session_id": "sl-empty"}).encode("utf-8"), tmp_path)
    assert result.returncode == 0
    assert result.stdout == b""


def test_a_long_id_like_label_is_printed_whole(tmp_path):
    folder = "wf-0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
    payload = json.loads(_payload("sl-whole-id"))
    payload["workspace"] = {"project_dir": f"/work/{folder}"}
    result = _run(json.dumps(payload).encode("utf-8"), tmp_path)
    assert folder in result.stdout.decode("utf-8")


@pytest.mark.parametrize("memo,expected", [(None, "agent-klabauter-2cb8"), ("agent-klabauter-1d", "agent-klabauter-1d")])
def test_a_retitled_session_with_no_footer_route_leads_with_its_minted_name(tmp_path, memo, expected):
    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    title = "Recovery project agent-klabauter handoff pickup"
    sessions = tmp_path / "no-claude-config" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "4243.json").write_text(json.dumps(
        {"pid": 4243, "sessionId": sid, "name": title, "nameSource": "auto", "cwd": "/work/agent-klabauter"}))
    if memo:
        router = tmp_path / "unimatrix" / "router"
        router.mkdir(parents=True)
        (router / "minted-names.json").write_text(json.dumps({sid: memo}))
    line = _run(_payload(sid), tmp_path, engine_root=str(_SCRIPT.parents[2])).stdout.decode("utf-8").strip()
    assert line.startswith(expected) and title not in line


def test_sidecar_lands_under_the_settings_home(tmp_path):
    _run(_payload("sl-sidecar"), tmp_path)
    record = json.loads((tmp_path / "state" / "context-window" / "sl-sidecar.json").read_text())
    assert record["context_window"]["used_percentage"] == 10


def test_inner_command_is_read_from_the_settings_home(tmp_path):
    (tmp_path / "statusline-inner.json").write_text(json.dumps(
        {"type": "command", "command": f'"{sys.executable}" -c "print(\'inner-ran\')"'}))
    result = _run(_payload(), tmp_path)
    assert result.stdout.decode("utf-8").strip() == "inner-ran"


def test_selftest_reports_the_sidecar_path(tmp_path):
    result = _run(b"", tmp_path, "--selftest")
    assert result.returncode == 0
    assert str(tmp_path / "state" / "context-window") in result.stdout.decode("utf-8")


def _row(mid: str, tokens: int = 1_000_000) -> str:
    return json.dumps({"requestId": f"r-{mid}", "message": {
        "id": mid, "model": "claude-opus-5-5",
        "usage": {"input_tokens": tokens, "output_tokens": 0}}}) + "\n"


def _fixture_session(root: Path, session_id: str = "sess1") -> tuple[Path, float]:
    from coordinator_core.usage.price_table import estimate_usd
    main = root / f"{session_id}.jsonl"
    rows = {main: _row("m1"),
            root / session_id / "subagents" / "agent-a.jsonl": _row("m2"),
            root / session_id / "subagents" / "workflows" / "wf_x" / "agent-b.jsonl": _row("m3")}
    for path, text in rows.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    one = estimate_usd("claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 0}, None)
    assert one
    return main, one * 3


def _cost_payload(transcript: Path, session_id: str = "sess1") -> bytes:
    body = json.loads(_payload(session_id))
    body["transcript_path"] = str(transcript)
    return json.dumps(body).encode("utf-8")


@pytest.mark.parametrize("columns", [60, 80])
def test_shared_footer_has_the_published_route_context_and_cost(tmp_path, monkeypatch, columns):
    main, total = _fixture_session(tmp_path / "proj")
    home = tmp_path / "home"
    router = home / "unimatrix" / "router"
    router.mkdir(parents=True)
    alias = "claude-a-complete-routable-name"
    (router / "footer-routes.json").write_text(json.dumps({"claude": {"sess1": alias}}))
    monkeypatch.setenv("COLUMNS", str(columns))
    line = _run(_cost_payload(main), home, engine_root=str(_SCRIPT.parents[2])).stdout.decode("utf-8").strip()
    parts = line.split(" · ")
    context = next(part for part in parts if part.endswith("% ctx"))
    assert parts[0] == alias and "left" not in context and f"~${total:.2f}" in parts
    assert len(line) <= columns and len(line.splitlines()) == 1
    if columns == 80:
        assert parts[1:] == ["Opus 5", context, f"~${total:.2f}", "wf idle"]
    else:
        assert parts == [alias, context, f"~${total:.2f}"]


def test_cost_segment_absent_without_transcript_path(tmp_path):
    line = _run(_payload(), tmp_path).stdout.decode("utf-8").strip()
    assert "~$" not in line and "%" in line


def test_cost_segment_absent_not_zero_when_session_is_unreadable(tmp_path):
    line = _run(_cost_payload(tmp_path / "gone" / "sess1.jsonl"), tmp_path).stdout.decode("utf-8")
    assert "~$" not in line and "Opus 5" in line


def test_cost_segment_marks_backlog_with_plus():
    statusline = _load_statusline()
    cost = statusline._engine_module("coordinator_core.usage.session_cost")
    assert cost.render({"usd": 1.234, "complete": False, "unpriced_tokens": 0, "files": 1}) == "~$1.23+"


def test_a_raising_session_cost_still_yields_the_rest_of_the_line(tmp_path, monkeypatch):
    statusline = _load_statusline()
    monkeypatch.setattr(statusline, "_engine_module", lambda dotted: (_ for _ in ()).throw(ImportError(dotted)))
    payload = {"transcript_path": str(tmp_path / "s.jsonl")}
    assert statusline._session_cost_segment(payload, "s") is None


def _fast_path_fixture(tmp_path, monkeypatch, *, grow):
    import json
    import time
    statusline = _load_statusline()
    transcript = tmp_path / "sess1.jsonl"
    transcript.write_bytes(b"x\n")
    cache = tmp_path / "cost.json"
    cache.write_text(json.dumps({
        "complete": True, "usd_total": 1.5, "fresh_until": time.time() + 60, "main_size": 2,
        "files": {"sess1.jsonl": {"offset": 2, "size": 2}}}), encoding="utf-8")
    monkeypatch.setattr(statusline, "_cost_path", lambda sid: cache)
    imported = []

    def engine(dotted):
        imported.append(dotted)
        raise ImportError(dotted)

    monkeypatch.setattr(statusline, "_engine_module", engine)
    if grow:
        transcript.write_text("x\nmore\n", encoding="utf-8")
    return statusline, {"transcript_path": str(transcript)}, imported


def test_an_unchanged_transcript_renders_from_the_fast_path(tmp_path, monkeypatch):
    statusline, payload, imported = _fast_path_fixture(tmp_path, monkeypatch, grow=False)
    assert "~$1.50" in statusline._session_cost_segment(payload, "s")
    assert imported == []


def test_a_grown_transcript_falls_through_to_the_engine(tmp_path, monkeypatch):
    statusline, payload, imported = _fast_path_fixture(tmp_path, monkeypatch, grow=True)
    statusline._session_cost_segment(payload, "s")
    assert imported == ["coordinator_core.usage.session_cost"]


def test_the_cost_cache_lands_under_the_settings_home(tmp_path):
    main, _ = _fixture_session(tmp_path / "proj")
    _run(_cost_payload(main), tmp_path / "home", engine_root=_real_engine_root())
    assert (tmp_path / "home" / "state" / "session-cost" / "sess1.json").is_file()


def _load_statusline():
    import importlib.util
    spec = importlib.util.spec_from_file_location("statusline_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("command", [
    "mystatus | head -1", "a && b", "a; b", "a > out.txt", "echo `id`",
])
def test_a_command_needing_a_shell_is_not_delegated(command):
    statusline = _load_statusline()
    with pytest.raises(OSError):
        statusline._argv_for(command)


def test_shell_characters_inside_quotes_stay_an_argument():
    statusline = _load_statusline()
    argv = statusline._argv_for(f'"{sys.executable}" -c "print(\'a|b\')"')
    assert argv[1:] == ["-c", "print('a|b')"]
    assert os.path.samefile(argv[0], sys.executable)


def test_an_unresolvable_executable_is_not_delegated():
    statusline = _load_statusline()
    with pytest.raises(OSError):
        statusline._argv_for("no-such-statusline-binary-xyz --flag")


def test_an_embedded_quoted_value_stays_one_argument():
    statusline = _load_statusline()
    path = r"C:\Users\o'neil\x.py" if os.name == "nt" else "o'neil/x.py"
    argv = statusline._argv_for(f'"{sys.executable}" --arg="a b" "{path}"')
    assert argv[1:] == ["--arg=a b", path]


@pytest.mark.skipif(os.name != "nt", reason="batch files are a Windows CreateProcess shape")
def test_a_batch_file_executable_is_not_delegated(tmp_path):
    shim = tmp_path / "status.cmd"
    shim.write_text("@echo off\r\necho hi\r\n")
    statusline = _load_statusline()
    with pytest.raises(OSError):
        statusline._argv_for(f'"{shim}"')


def test_piped_stdout_survives_a_cp1252_default(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    env.update(COORDINATOR_SETTINGS_HOME=str(tmp_path), NO_COLOR="1",
               CLAUDE_CONFIG_DIR=str(tmp_path / "no-claude-config"))
    payload = json.dumps({
        "session_id": "sl-cp1252", "cwd": "caf\u00e9\u2192",
        "model": {"display_name": "Opus 5"},
        "context_window": {"used_percentage": 10, "context_window_size": 200000},
    }).encode("utf-8")
    result = subprocess.run([sys.executable, "-X", "utf8=0", str(_SCRIPT)], input=payload,
                            capture_output=True, env=env, timeout=30,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert b"UnicodeEncodeError" not in result.stderr
    assert "\u25b1" in result.stdout.decode("utf-8", "strict")


def test_reference_model_equals_the_shared_reference_and_renders_the_claude_line():
    from coordinator_core.tui_status import model

    statusline = _load_statusline()
    assert statusline.reference_model() == model.REFERENCE
    line = model.render(statusline.reference_model(), family="claude")
    parts = line.split(" · ")
    assert parts[:3] == ["unimatrix-one", "opus", "high"] and "wf" in line and parts[-1] == "repo"


def test_claude_is_conformant_in_the_styled_cross_family_check():
    from coordinator_core.tui_status import model

    rows = {family: ok for family, _line, ok in model.conformance()}
    assert rows["claude"] is True


def test_main_paints_the_gauge_through_the_shared_model_palette(tmp_path):
    from coordinator_core.tui_status import model

    env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
    env.update(COORDINATOR_SETTINGS_HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(tmp_path / "no-claude-config"))
    payload = json.dumps({
        "session_id": "sl-palette", "cwd": str(tmp_path), "model": {"display_name": "Opus 5"},
        "context_window": {"used_percentage": 95, "context_window_size": 200000},
    }).encode("utf-8")
    result = subprocess.run([sys.executable, str(_SCRIPT)], input=payload, capture_output=True, env=env,
                            timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = result.stdout.decode("utf-8")
    assert result.returncode == 0 and out.endswith("\n")
    assert model.RED in out
    assert out.count("\n") == 1


def test_reference_model_raises_when_the_status_model_is_unavailable(monkeypatch):
    statusline = _load_statusline()
    monkeypatch.setattr(statusline, "_model_module", lambda: None)
    with pytest.raises(ImportError):
        statusline.reference_model()


def test_an_unconfigured_window_is_recovered_from_the_harness_percentage(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-config"))
    figure = _gauge_figure(_run(_n1_payload(_N1_USAGE), tmp_path))
    assert 30 <= figure <= 34


def test_an_operator_window_still_wins_over_the_harness_percentage(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "800000")
    figure = _gauge_figure(_run(_n1_payload(_N1_USAGE), tmp_path))
    assert 15 <= figure <= 17


def test_an_overshoot_past_the_threshold_reads_above_100(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    payload = json.loads(_n1_payload({"input_tokens": 500000}))
    payload["context_window"]["used_percentage"] = 100
    figure = _gauge_figure(_run(json.dumps(payload).encode("utf-8"), tmp_path))
    assert figure > 100


def _subagent_module(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("subagent_statusline_under_test", _SCRIPT.parent / "subagent-statusline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.setattr(module, "_SETTINGS", {})
    return module


def _write_sidecar(tmp_path, window_size=1000000):
    directory = tmp_path / "state" / "context-window"
    directory.mkdir(parents=True)
    block = {"used_percentage": 31, "context_window_size": window_size, "current_usage": _N1_USAGE}
    (directory / "sl-n1.json").write_text(json.dumps({"session_id": "sl-n1", "context_window": block}))


def test_the_subagent_row_reads_against_the_sessions_observed_compaction_window(tmp_path, monkeypatch):
    module = _subagent_module(tmp_path, monkeypatch)
    _write_sidecar(tmp_path)
    task = {"id": "a", "tokenCount": 124117, "contextWindowSize": 1000000}
    figure = int(module._render_row(task, None, "sl-n1").rsplit("(", 1)[1].rstrip("%)"))
    assert 30 <= figure <= 34


def test_the_subagent_row_without_a_matching_session_window_keeps_the_model_window_basis(tmp_path, monkeypatch):
    module = _subagent_module(tmp_path, monkeypatch)
    task = {"id": "a", "tokenCount": 124117, "contextWindowSize": 1000000}
    assert module._render_row(task, None, "sl-n1").endswith("(13%)")
    _write_sidecar(tmp_path, window_size=200000)
    assert module._render_row(task, None, "sl-n1").endswith("(13%)")


def test_gauge_counts_current_usage_tokens_not_a_percentage_of_the_whole_window(tmp_path):
    payload = json.loads(_payload("sl-gauge"))
    payload["context_window"] = {
        "total_input_tokens": 298654, "context_window_size": 1000000, "used_percentage": 75,
        "current_usage": {"input_tokens": 4, "output_tokens": 364,
                          "cache_creation_input_tokens": 530, "cache_read_input_tokens": 298120}}
    line = _run(json.dumps(payload).encode("utf-8"), tmp_path).stdout.decode("utf-8")
    assert "78%" in line  # 298654 tokens against the auto-compact threshold; the observed window is 298654 / 75%, about 398k


def test_an_unknown_host_argument_prints_the_blank_line_not_the_claude_path(capsys):
    mod = _load_statusline()
    assert mod.main(["grk"]) == 0
    assert capsys.readouterr().out.strip() == mod._blank_line()


_EM_CONV = "11111111-1111-4111-8111-111111111111"
_CHILD_CONV = "22222222-2222-4222-8222-222222222222"


def _agy_door(tmp_path: Path, conversation: str) -> str:
    import sqlite3

    for conv, row in ((_EM_CONV, b"top-level generation"), (_CHILD_CONV, b"parent_cascade_id=abc")):
        con = sqlite3.connect(tmp_path / f"{conv}.db")
        con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (row,))
        con.commit()
        con.close()
    payload = {"conversation_id": conversation, "model": {"display_name": "Gemini 4 Carbon (Medium)"},
               "context_window": {"context_window_size": 1048576, "current_usage": {"input_tokens": 51200}}}
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "NO_COLOR": "1",
           "UNIMATRIX_AGY_CONVERSATIONS_DIR": str(tmp_path)}
    done = subprocess.run([sys.executable, str(_SCRIPT), "agy"], input=json.dumps(payload).encode("utf-8"),
                          capture_output=True, env=env, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    return done.stdout.decode("utf-8")


def test_the_agy_door_draws_one_deduplicated_line_for_the_em_conversation(tmp_path):
    line = _agy_door(tmp_path, _EM_CONV).strip()
    assert line.startswith("Gemini 4 Carbon · medium · ") and "(Medium)" not in line and "10% ctx" in line


def test_the_agy_door_draws_nothing_for_a_child_conversation(tmp_path):
    assert _agy_door(tmp_path, _CHILD_CONV) == "\n"


def test_draws_no_line_is_agy_only_and_a_read_failure_still_draws():
    mod = _load_statusline()
    assert mod._draws_no_line("claude", {"conversation_id": _CHILD_CONV}) is False
    assert mod._draws_no_line("agy", None) is False
    assert mod._draws_no_line("agy", {"conversation_id": "no-such-conversation"}) is False


def _group_em_statusline(monkeypatch, box_holder_sid):
    """The statusline module with no per-repo nomination record and a box-wide holder `box_holder_sid`."""
    sl = _load_statusline()
    nomination = sl._group_em_helper("nomination")
    monkeypatch.setattr(nomination, "read_authoritative", lambda *a, **k: None)
    holder = {"session_id": box_holder_sid} if box_holder_sid else None
    monkeypatch.setattr(nomination, "box_holder", lambda *a, **k: holder)
    return sl


_GEM_PAYLOAD = {"cwd": "/some/repo"}


def test_group_em_marker_shown_for_box_holder(monkeypatch):
    sl = _group_em_statusline(monkeypatch, "sid-gem")
    assert sl._group_em(_GEM_PAYLOAD, "sid-gem") == sl._colorize_gold(sl._GROUP_EM_GLYPH)


def test_group_em_marker_removed_after_displacement(monkeypatch):
    sl = _group_em_statusline(monkeypatch, "sid-gem")
    assert sl._group_em(_GEM_PAYLOAD, "sid-gem")
    nomination = sl._group_em_helper("nomination")
    monkeypatch.setattr(nomination, "box_holder", lambda *a, **k: {"session_id": "sid-other"})
    assert sl._group_em(_GEM_PAYLOAD, "sid-gem") is None
