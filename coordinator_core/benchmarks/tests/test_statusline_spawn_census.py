"""Counting rules of the status line spawn census, over synthetic process tables."""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from coordinator_core.benchmarks import statusline_spawn_census as census

_CLAUDE = {10: (1, "claude.exe")}


def test_direct_starts_count_their_parent_and_no_bash():
    observed = {**_CLAUDE, 20: (10, "statusline.exe"), 21: (10, "statusline.exe")}
    counts = census.count_watch({10}, observed)
    assert counts["statusline_starts"] == 2
    assert counts["bash_parented"] == 0
    assert counts["parents"] == {"claude.exe": 2}


@pytest.mark.parametrize("chain", [
    {20: (10, "bash.exe"), 30: (20, "statusline.exe")},
    {20: (10, "sh"), 21: (20, "cmd.exe"), 30: (21, "statusline")},
])
def test_a_shell_chain_holding_bash_is_bash_parented(chain):
    assert census.count_watch({10}, {**_CLAUDE, **chain})["bash_parented"] == 1


def test_bash_above_claude_or_a_powershell_parent_is_not_bash_parented():
    observed = {
        5: (1, "bash.exe"), 10: (5, "claude.exe"), 30: (10, "statusline.exe"),
        40: (10, "pwsh.exe"), 41: (40, "statusline.exe"),
    }
    assert census.count_watch({5, 10}, observed)["bash_parented"] == 0


def test_only_new_python_children_of_a_door_are_python_starts():
    observed = {
        **_CLAUDE,
        20: (10, "statusline.exe"),
        21: (20, "python.exe"),
        22: (21, "python.exe"),
        23: (10, "python.exe"),
        24: (20, "python3.12"),
        25: (20, "conhost.exe"),
    }
    counts = census.count_watch({10, 24}, observed)
    assert counts["python_starts"] == 1
    assert counts["python_pids"] == [21]


def test_a_door_alive_before_the_window_is_not_a_start():
    assert census.count_watch({10, 20}, {**_CLAUDE, 20: (10, "statusline.exe")})["statusline_starts"] == 0


def test_python_starts_beneath_follows_descendants_and_folds_a_launcher():
    observed = {
        50: (1, "statusline.exe"),
        51: (50, "py.exe"),
        52: (51, "python.exe"),
        53: (50, "cmd.exe"),
        54: (53, "python"),
        60: (1, "python.exe"),
    }
    assert census.python_starts_beneath(set(), observed, 50) == [51, 54]


def test_watch_sees_a_door_and_exits_2_when_none_starts(monkeypatch, capsys):
    tables = iter([dict(_CLAUDE)])
    later = {**_CLAUDE, 20: (10, "statusline.exe")}
    result = census.watch(0.02, lambda: next(tables, later))
    assert result["statusline_starts"] == 1 and result["polls"] >= 1
    assert result["python_starts"] == 0 and result["python_core_seconds"] == 0

    monkeypatch.setattr(census, "watch", lambda seconds: {"statusline_starts": 0})
    monkeypatch.setattr(census, "declare_benchmark_origin", lambda: None)
    assert census.main(["--watch", "1"]) == 2
    capsys.readouterr()


def test_statusline_argv_reads_both_value_forms_and_refuses_a_batch_file(tmp_path):
    settings = tmp_path / "settings.json"
    exe = sys.executable.replace("\\", "/")

    def argv(value):
        settings.write_text(json.dumps({"statusLine": value}), encoding="utf-8")
        return census.statusline_argv(settings)

    assert argv({"command": f'"{exe}" agy'})[1:] == ["agy"]
    assert argv({"command": exe, "args": []})[1:] == []
    with pytest.raises(SystemExit):
        argv({"command": "no-such-statusline-binary"})


def test_the_default_run_prints_one_object_with_the_published_keys(tmp_path, monkeypatch, capsys):
    lines = iter(["a · ~$1.23", "a · ~$1.23"])
    monkeypatch.setattr(census, "statusline_argv", lambda path: ["statusline"])
    monkeypatch.setattr(census, "fixture_payload", lambda workdir: contextlib.nullcontext("{}"))
    envs = []

    def fake_run(argv, payload, env):
        envs.append(env.get("COORDINATOR_WARM"))
        return {"line": next(lines), "exit_code": 0, "wall_ms": 1.0, "python_starts": 0}

    monkeypatch.setattr(census, "run_once", fake_run)
    monkeypatch.setattr(census, "warm_render_ms", lambda payload, cwd: 3.0)
    monkeypatch.setattr(census, "declare_benchmark_origin", lambda: None)
    assert census.main([]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert list(printed) == ["command", "warm", "cold", "line_equal", "price_present", "warm_render_ms"]
    assert printed["line_equal"] and printed["price_present"]
    assert envs == [None, "0"]
