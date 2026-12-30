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
import time
import types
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


@pytest.mark.parametrize("tokens, expected", [(367_000, 100), (183_500, 50), (300_000, 82), (400_000, 109)])
def test_the_gauge_reads_100_at_the_compaction_barrier(tmp_path, monkeypatch, tokens, expected):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": tokens}
    assert _gauge_figure(_run(_n1_payload(usage), tmp_path)) == expected


def test_a_percentage_only_payload_is_never_scaled_by_the_model_window(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400000")
    payload = json.loads(_n1_payload(None))
    payload["context_window"]["used_percentage"] = 80
    figure = _gauge_figure(_run(json.dumps(payload).encode("utf-8"), tmp_path))
    assert 85 <= figure <= 90


def test_a_payload_with_no_model_and_no_gauge_prints_nothing(tmp_path):
    result = _run(json.dumps({"session_id": "sl-empty"}).encode("utf-8"), tmp_path)
    assert result.returncode == 0
    assert result.stdout == b""


def test_registered_session_name_renders_before_model_or_gauge(tmp_path):
    router = tmp_path / "unimatrix" / "router"
    router.mkdir(parents=True)
    (router / "footer-routes.json").write_text(
        json.dumps({"claude": {"sl-startup": "example-store-repo-startup"}}), encoding="utf-8"
    )

    result = _run(json.dumps({"session_id": "sl-startup"}).encode("utf-8"), tmp_path)

    assert result.returncode == 0
    assert result.stdout.decode("utf-8").startswith("example-store-repo-startup")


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


def test_a_tick_writes_no_session_effort_file_and_still_renders_effort(tmp_path):
    result = _run(_payload("sl-effort"), tmp_path)
    assert "high" in result.stdout.decode("utf-8")
    assert not (tmp_path / "state" / "session-effort").exists()


def test_sidecar_lands_under_the_settings_home(tmp_path):
    _run(_payload("sl-sidecar"), tmp_path)
    record = json.loads((tmp_path / "state" / "context-window" / "sl-sidecar.json").read_text())
    assert record["context_window"]["used_percentage"] == 10


def test_inner_command_is_read_from_the_settings_home(tmp_path):
    (tmp_path / "statusline-inner.json").write_text(json.dumps(
        {"type": "command", "command": f'"{sys.executable}" -c "print(\'inner-ran\')"'}))
    result = _run(_payload(), tmp_path)
    assert result.stdout.decode("utf-8").strip() == "inner-ran"


@pytest.mark.parametrize("command, delegated", [
    ("C:/Users/a/.agent-coordinator-settings/bin/statusline.exe", False),
    ('"C:\\Users\\a b\\.coordinator-claude-settings\\bin\\statusline.exe" claude', False),
    ("'~/.agent-coordinator-settings/bin/statusline'", False),
    ("{home}/bin/statusline.exe", False),
    ("~/bin/statusline.exe", True),
    ("C:/tools/statusline", True),
    ("~/.agent-coordinator-settings/bin/statusline-copy", True),
    ("my-line --log C:/x/.agent-coordinator-settings/bin/statusline.exe", True),
    ("my-filter | ~/.agent-coordinator-settings/bin/statusline.exe", False),
    ("cd /tmp && ~/.agent-coordinator-settings/bin/statusline", False),
    ("my-line | my-filter", True),
])
def test_the_installed_door_is_never_delegated_to(tmp_path, monkeypatch, command, delegated):
    import importlib.util

    spec = importlib.util.spec_from_file_location("_statusline_guard", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    command = command.replace("{home}", tmp_path.as_posix())
    (tmp_path / "statusline-inner.json").write_text(json.dumps({"command": command}), encoding="utf-8")
    assert module._inner_command() == (command if delegated else None)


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


def _usage_row(mid: str, model: str, pad: int = 0) -> str:
    return json.dumps({"requestId": f"r-{mid}", "message": {
        "id": mid, "model": model, "pad": "x" * pad,
        "usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000}}}) + "\n"


def _cost_line(tmp_path, monkeypatch, *rows: str) -> str:
    monkeypatch.setenv("COLUMNS", "200")
    transcript = tmp_path / "proj" / "sess1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("".join(rows), encoding="utf-8")
    done = _run(_cost_payload(transcript), tmp_path / "home", engine_root=str(_SCRIPT.parents[2]))
    assert done.returncode == 0, done.stderr
    return done.stdout.decode("utf-8").strip()


def test_an_opus_5_6_session_shows_its_list_price_total(tmp_path, monkeypatch):
    parts = _cost_line(tmp_path, monkeypatch, _usage_row("m1", "claude-opus-5-6")).split(" · ")
    assert "~$24.00" in parts


def test_an_unknown_model_is_named_on_the_line(tmp_path, monkeypatch):
    line = _cost_line(tmp_path, monkeypatch, _usage_row("m1", "claude-opus-5-6"),
                      _usage_row("m2", "claude-opus-9"))
    assert "~$24.00 (no price: opus-9)" in line.split(" · ")


def test_an_unfinished_count_shows_a_bare_figure(tmp_path, monkeypatch):
    rows = [_usage_row(f"m{i}", "claude-opus-5-6", pad=1_200_000) for i in range(4)]
    line = _cost_line(tmp_path, monkeypatch, *rows)
    cache = json.loads((tmp_path / "home" / "state" / "session-cost" / "sess1.json").read_text())
    assert cache["complete"] is False
    assert "~$48.00" in line.split(" · ")
    assert "+" not in line and "[" not in line


def test_a_status_model_without_cost_note_still_renders(tmp_path, monkeypatch, capsys):
    import dataclasses
    import io
    import types

    statusline = _load_statusline()
    old = dataclasses.make_dataclass("StatusModel", [
        (name, object, dataclasses.field(default=None)) for name in (
            "name", "context_pct", "context_basis", "usd", "partial", "run", "model", "effort",
            "extras", "holds_uhura", "group_em")])
    stub = types.SimpleNamespace(StatusModel=old, render=lambda status, **_: f"old ~${status.usd:.2f}")
    monkeypatch.setattr(statusline, "_model_module", lambda: stub)
    monkeypatch.setattr(statusline, "_session_cost", lambda payload, sid: (2.0, False, "(no price: a)"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(_payload()), encoding="utf-8"))
    assert statusline.main([]) == 0
    assert capsys.readouterr().out == "old ~$2.00\n"


def test_the_cost_note_shows_without_the_model_module(tmp_path, monkeypatch, capsys):
    import io

    statusline = _load_statusline()
    monkeypatch.setattr(statusline, "_model_module", lambda: None)
    monkeypatch.setattr(statusline, "_session_cost", lambda payload, sid: (2.0, False, "(no price: a)"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(_payload()), encoding="utf-8"))
    assert statusline.main([]) == 0
    assert "~$2.00 (no price: a)" in capsys.readouterr().out


def test_a_raising_session_cost_still_yields_the_rest_of_the_line(tmp_path, monkeypatch):
    statusline = _load_statusline()
    monkeypatch.setattr(statusline, "_engine_module", lambda dotted: (_ for _ in ()).throw(ImportError(dotted)))
    payload = {"transcript_path": str(tmp_path / "s.jsonl")}
    assert statusline._session_cost(payload, "s") == (None, False, None)


def _fast_path_fixture(tmp_path, monkeypatch, *, grow, noted=True):
    import json
    import time
    statusline = _load_statusline()
    transcript = tmp_path / "sess1.jsonl"
    transcript.write_bytes(b"x\n")
    cache = tmp_path / "cost.json"
    record = {
        "complete": True, "usd_total": 1.5, "fresh_until": time.time() + 60, "main_size": 2,
        "files": {"sess1.jsonl": {"offset": 2, "size": 2}}}
    if noted:
        record["cost_note"] = "(no price: opus-9)"
    cache.write_text(json.dumps(record), encoding="utf-8")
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
    assert statusline._session_cost(payload, "s") == (1.5, False, "(no price: opus-9)")
    assert imported == []


@pytest.mark.parametrize("grow, noted", [(True, True), (False, False)], ids=["grown", "no-cost-note-key"])
def test_a_stale_or_old_format_record_falls_through_to_the_engine(tmp_path, monkeypatch, grow, noted):
    statusline, payload, imported = _fast_path_fixture(tmp_path, monkeypatch, grow=grow, noted=noted)
    statusline._session_cost(payload, "s")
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


@pytest.mark.parametrize("note", [None, "(no price: opus-9)"])
def test_the_fallback_cost_text_matches_the_engine_without_importing_it(monkeypatch, note):
    from coordinator_core.usage import session_cost

    statusline = _load_statusline()
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(statusline, "_engine_module", lambda dotted: pytest.fail(f"imported {dotted}"))
    expected = session_cost.render({"usd": 1.5, "files": 1, "cost_note": note})
    assert statusline._cost_text(1.5, note) == statusline._colorize(None, expected)
    assert statusline._cost_text(None, note) is None


def test_the_cost_cli_and_the_line_name_the_same_cache_file(tmp_path, monkeypatch):
    from coordinator_core.usage import session_cost

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    statusline = _load_statusline()
    assert session_cost._cache_path_for(tmp_path / "ab-1_c.d.jsonl") == statusline._cost_path("ab-1_c.d")


@pytest.mark.parametrize("command", [
    "mystatus | head -1","a && b", "a; b", "a > out.txt", "echo `id`",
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


def test_gauge_counts_current_usage_tokens_not_a_percentage_of_the_whole_window(tmp_path):
    payload = json.loads(_payload("sl-gauge"))
    payload["context_window"] = {
        "total_input_tokens": 298654, "context_window_size": 1000000, "used_percentage": 75,
        "current_usage": {"input_tokens": 4, "output_tokens": 364,
                          "cache_creation_input_tokens": 530, "cache_read_input_tokens": 298120}}
    line = _run(json.dumps(payload).encode("utf-8"), tmp_path).stdout.decode("utf-8")
    assert "82%" in line  # 298654 tokens against the auto-compact threshold; the observed window is 298654 / 75%, about 398k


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


def test_the_line_takes_the_live_run_from_the_run_records_when_the_store_has_none(monkeypatch, tmp_path):
    statusline = _load_statusline()
    live = object()
    asked = []

    def engine(dotted):
        if dotted.endswith("session_status"):
            return types.SimpleNamespace(SessionStatusStore=lambda: types.SimpleNamespace(read=lambda sid: None))
        return types.SimpleNamespace(line_run=lambda workspace, sid: asked.append((workspace, sid)) or live)

    monkeypatch.setattr(statusline, "_engine_module", engine)
    assert statusline._session_run("s", str(tmp_path)) is live
    assert asked == [(tmp_path, "s")]
    assert statusline._session_run("s") is None


_ROOT = Path(__file__).resolve().parents[3]
_LIVE_SID = "sl-live"
_LIVE_RUN = "ask-20260101T000000-aaaaaa"


@pytest.fixture
def live_run(tmp_path, monkeypatch):
    """A repo holding one unspent, staged run token of the drawn session, and its settings home."""
    monkeypatch.syspath_prepend(str(_ROOT))
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    from coordinator_core.ops.dispatch_emit import run_pointers, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    minted = time.time() - 120
    assert run_pointers.put(root, _LIVE_RUN, "live", {"session_id": _LIVE_SID, "minted_at": minted})
    token = run_token._record_path(root, _LIVE_RUN)
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(json.dumps({"script_path": "scratch/warp/run.mjs"}), encoding="utf-8")
    write_run_stage(root, _LIVE_RUN, "staged")
    return types.SimpleNamespace(
        root=root, home=home, token=token, minted=minted, directory=record_dir(root, _LIVE_RUN),
        stage=lambda name: write_run_stage(root, _LIVE_RUN, name))


def _draw(run) -> str:
    payload = json.loads(_payload(_LIVE_SID))
    payload["workspace"] = {"project_dir": str(run.root), "current_dir": str(run.root)}
    done = _run(json.dumps(payload).encode("utf-8"), run.home, engine_root=str(_ROOT))
    assert done.returncode == 0, done.stderr
    return done.stdout.decode("utf-8")


def _halt_marker(run, status: str = "halted", age: float = 60) -> None:
    run.stage("halted")
    run.directory.mkdir(parents=True, exist_ok=True)
    marker = run.directory / "halted.json"
    marker.write_text(json.dumps({"status": status}), encoding="utf-8")
    os.utime(marker, (time.time() - age,) * 2)


def _resume(run) -> None:
    (run.directory / "refire-pending.json").write_text(
        json.dumps({"script_path": "scratch/warp/run.mjs", "launched_at": time.time() - 30}), encoding="utf-8")


def _halted_again(run) -> None:
    _halt_marker(run)
    _resume(run)
    _halt_marker(run, age=0)


def _ended_note(run) -> None:
    from coordinator_core.ops.workflow_fire.session_runs import ended_note_path

    note = ended_note_path(_LIVE_SID, _LIVE_RUN)
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(repr(time.time()), encoding="ascii")


def _session_ended(run) -> None:
    record = run.home / "host-sessions" / "claude" / f"{_LIVE_SID}.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"ended_at": time.time()}), encoding="utf-8")


def _requested_only(run) -> None:
    _halt_marker(run)
    (run.directory / "resume-requested-at.txt").write_text(repr(time.time() - 30), encoding="ascii")


def _snapshot(run) -> dict:
    files = [p for p in run.root.rglob("*") if p.is_file()] + [run.token]
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in files}


def test_a_first_launch_is_on_the_line_and_the_draw_writes_nothing(live_run):
    assert not list(live_run.root.rglob("submission.json"))
    assert not (live_run.home / "session-status").exists()
    before = _snapshot(live_run)
    line = _draw(live_run)
    assert _LIVE_RUN[-6:] in line and "staged" in line and "wf idle" not in line, line
    assert _snapshot(live_run) == before


def test_a_resumed_run_is_on_the_line(live_run):
    _halt_marker(live_run)
    _resume(live_run)
    before = _snapshot(live_run)
    line = _draw(live_run)
    assert _LIVE_RUN[-6:] in line and "wf idle" not in line, line
    assert _snapshot(live_run) == before


@pytest.mark.parametrize("end", [
    lambda run: _halt_marker(run, "landed"), _halted_again, _ended_note, _session_ended, _requested_only,
], ids=["landed", "halted-again", "task-ended", "session-ended", "requested-never-started"])
def test_the_line_is_idle_once_no_run_is_live(live_run, end):
    end(live_run)
    assert "wf idle" in _draw(live_run)


def test_a_published_run_outranks_the_run_records(monkeypatch, tmp_path):
    statusline = _load_statusline()
    published = types.SimpleNamespace(run="published")
    store = types.SimpleNamespace(read=lambda sid: published)
    monkeypatch.setattr(statusline, "_engine_module",
                        lambda dotted: types.SimpleNamespace(SessionStatusStore=lambda: store))
    assert statusline._session_run("s", str(tmp_path)) == "published"
