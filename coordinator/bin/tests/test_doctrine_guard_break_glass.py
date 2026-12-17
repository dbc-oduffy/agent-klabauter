"""doctrine-guard-break-glass.py: default writes warn, --restore writes strict, --status writes nothing."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "doctrine-guard-break-glass.py"
_EDITS = "coordinator.guard_level.guard-doctrine-surface-edits"
_BASH = "coordinator.guard_level.guard-doctrine-surface-bash-write"


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("doctrine_guard_break_glass", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _registry_text(tmp_path: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted(tmp_path.glob("*.toml")))


def test_default_writes_warn_for_both_keys_and_prints_the_level(script, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main([]) == 0
    out = capsys.readouterr().out
    text = _registry_text(tmp_path)
    assert '"%s" = \'warn\'' % _EDITS in text
    assert '"%s" = \'warn\'' % _BASH in text
    assert "now: warn" in out
    assert "%s = warn" % _EDITS in out and "%s = warn" % _BASH in out
    assert "Agents cannot run" in out


def test_restore_writes_strict_over_a_prior_warn(script, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main([]) == 0
    assert script.main(["--restore"]) == 0
    out = capsys.readouterr().out
    text = _registry_text(tmp_path)
    assert '"%s" = \'strict\'' % _EDITS in text
    assert '"%s" = \'strict\'' % _BASH in text
    assert "'warn'" not in text
    assert "now: strict" in out


def test_status_prints_both_levels_and_writes_nothing(script, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "%s = unset (default warn)" % _EDITS in out
    assert "%s = unset (default warn)" % _BASH in out
    assert list(tmp_path.glob("*.toml")) == []

    assert script.main(["--restore"]) == 0
    capsys.readouterr()
    before = _registry_text(tmp_path)
    assert script.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "%s = strict" % _EDITS in out
    assert _registry_text(tmp_path) == before


def test_restore_and_status_are_mutually_exclusive(script) -> None:
    with pytest.raises(SystemExit) as exc:
        script.main(["--restore", "--status"])
    assert exc.value.code != 0


def test_cmd_twin_runs_the_co_located_script() -> None:
    twin = _SCRIPT.with_suffix(".cmd")
    assert "doctrine-guard-break-glass.py" in twin.read_text(encoding="utf-8")
