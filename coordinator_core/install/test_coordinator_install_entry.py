from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.install import native_engine
from coordinator_core.install.coordinator_install_entry import main


class _HandedOver(Exception):
    """Stands in for the process ending inside `run_instead` (exec on posix, exit on Windows)."""


def _stub_engine_root(monkeypatch, root: "str | None") -> None:
    monkeypatch.setattr(
        "coordinator_core.engine_root.coordinator_engine_root_with_class",
        lambda: (root, "stub" if root else "unresolved"),
    )


@pytest.mark.parametrize("argv", [[], ["--check"], ["--host", "codex,agy", "--", "--help"], ["--help"]])
def test_hands_the_whole_argument_list_to_the_native_program(tmp_path: Path, monkeypatch, argv):
    calls = []

    def run_instead(engine_root, *args, wait=False):
        calls.append((engine_root, list(args), wait))
        raise _HandedOver

    _stub_engine_root(monkeypatch, str(tmp_path))
    monkeypatch.setattr(native_engine, "run_instead", run_instead)

    with pytest.raises(_HandedOver):
        main(argv)

    assert calls == [(str(tmp_path), ["coordinator-install", *argv], True)]


@pytest.mark.parametrize("argv", [[], ["--check"], ["--", "--help"]])
def test_no_native_program_names_agent_klabauter_install_and_exits_one(tmp_path: Path, monkeypatch, capsys, argv):
    # the real run_instead: a root with no native folder makes it return
    _stub_engine_root(monkeypatch, str(tmp_path))
    monkeypatch.delenv("COORDINATOR_NATIVE_SERVER_FAILED", raising=False)

    assert main(argv) == 1

    captured = capsys.readouterr()
    assert "run `agent-klabauter install`" in captured.err
    assert "usage:" not in captured.out


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("resolved", [True, False])
def test_help_exits_zero_when_nothing_takes_over(tmp_path: Path, monkeypatch, capsys, flag, resolved):
    _stub_engine_root(monkeypatch, str(tmp_path) if resolved else None)
    monkeypatch.setattr(native_engine, "run_instead", lambda *a, **k: None)

    assert main([flag]) == 0

    assert "usage: coordinator-install" in capsys.readouterr().out


def test_unresolved_engine_exits_one_and_hands_nothing_over(monkeypatch, capsys):
    calls = []
    _stub_engine_root(monkeypatch, None)
    monkeypatch.setattr(native_engine, "run_instead", lambda *a, **k: calls.append(a))

    assert main([]) == 1

    assert calls == []
    assert capsys.readouterr().err
