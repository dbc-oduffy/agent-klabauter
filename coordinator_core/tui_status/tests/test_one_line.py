from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.codex_status.render import render
from coordinator_core.session import external_registry
from coordinator_core.tui_status import agy, fields, grok

LINE = "peer-one · m-5 · high · ▰▰▱▱▱ 50% · ~$1.23"


@pytest.fixture
def named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": [{"vendor": v, "target": "s1", "name": "peer-one"} for v in ("grok", "agy")]}),
                    encoding="utf-8")
    monkeypatch.setattr(fields, "peers_path", lambda: path)
    monkeypatch.setattr(external_registry, "lookup", lambda sid: None)
    monkeypatch.setattr(grok, "_store", lambda: None)


def test_every_host_renders_the_same_facts_as_the_same_line(named) -> None:
    payload = {"session_id": "s1", "model": {"display_name": "m-5"}, "effort": "high",
               "context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80},
               "cost": {"total_cost_usd": 1.234}}
    door = fields._statusline()
    lines = {
        "claude": door.canonical_line("peer-one", "m-5", "high", 50, door.spend_text(1.234)),
        "grok": grok.line(payload),
        "agy": agy.line({**payload, "cost": 1.234}),
        "codex": render({"alias": "peer-one", "model": "m-5", "effort": "high", "budget_used_percent": 50,
                         "usd": 1.234, "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": True}}),
        "vibe": fields.canonical_line("peer-one", "m-5", "high", 50, fields.spend_text(1.234)),
    }
    assert lines == dict.fromkeys(lines, LINE)


def test_every_host_renders_no_facts_as_the_same_unknown_line(named) -> None:
    unknown = "unknown · unknown · unknown · ▱▱▱▱▱ – · unknown"
    assert {grok.line({}), agy.line({}), render({}), fields.canonical_line(),
            fields._statusline().canonical_line(None, None, None, None, None)} == {unknown}


def test_an_unloadable_formatter_prints_a_line_not_a_traceback(monkeypatch, capsys):
    import io
    import sys

    from coordinator_core.tui_status import __main__ as cli

    def unloadable(*_a, **_k):
        raise ImportError("coordinator/bin/statusline.py did not load")

    monkeypatch.setattr(cli, "canonical_line", unloadable)
    monkeypatch.setitem(cli.RENDERERS, "grok", unloadable)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8"))
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8"))
    assert cli.main(["grok"]) == 0
    sys.stdout.seek(0)
    assert sys.stdout.read().strip() == cli.UNLOADED_LINE
