"""The standalone wave gate uses the project declaration or a root .uproject."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from test_emit_wave_fire_from_sizing_golden import _capture, _golden

from coordinator_core.ops.dispatch_emit import ue_mandatory_belt

pytestmark = pytest.mark.complete

_BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("emit_wave_fire_ue_run_block", _BIN / "emit-wave-fire.py")
ewf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ewf)


def _argv(repo: Path, trail: Path) -> list[str]:
    return ["--repo-root", str(repo), "--trail-dir", str(trail)]


def _ue_repo(tmp_path: Path, name: str) -> tuple[Path, Path]:
    repo = tmp_path / name
    repo.mkdir()
    (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    trail = tmp_path / f"trail-{name}"
    trail.mkdir()
    return repo, trail


@pytest.mark.parametrize("name", ["player-preview", "fifa-code-git", "claude-unreal-holodeck"])
def test_a_ue_repo_exits_refused_with_the_missing_parts_and_writes_no_mjs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, name: str
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "installed_plugin_roots", lambda: [])
    repo, trail = _ue_repo(tmp_path, name)
    rc = ewf.main(_argv(repo, trail))
    err = capsys.readouterr().err
    assert rc == ewf.EXIT_REFUSED
    assert err == (
        f"dispatch.emit is blocked for {name} until the UE corpus-check belt is in place; "
        "missing: pre-planner, aligner, SubagentStop guard\n"
    )
    assert not list(tmp_path.rglob("*.mjs"))


def test_a_ue_repo_emits_once_readiness_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    package = tmp_path / "package"
    game = package / "game-dev"
    agents = game / "agents"
    agents.mkdir(parents=True)
    triggers = [{"kind": "ue-territory"}]
    for name, schema, agent, extra in (
        ("pre-planning-stage", "plugin-pre-planning-stage", "scout", {}),
        ("end-of-run-research-check", "plugin-end-of-run-research-check", "aligner",
         {"aligns_against": "research-found-material"}),
    ):
        (game / f"{name}.json").write_text(json.dumps({
            "schema": schema, "schema_version": 1, "selects": f"game-dev:{agent}",
            "min_sizing": "M", "write_triggers": triggers, **extra,
        }), encoding="utf-8")
        (agents / f"{agent}.md").write_text("---\nname: x\nmodel: sonnet\n---\n", encoding="utf-8")
    guard = package / "holodeck-control"
    script = guard / "hooks/scripts/ue_research_first_stop_guard.py"
    script.parent.mkdir(parents=True)
    (guard / "hooks/hooks.json").write_text(json.dumps({
        "hooks": {"SubagentStop": [{"matcher": "", "hooks": [{
            "type": "command", "command": "python3",
            "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/scripts/ue_research_first_stop_guard.py"],
        }]}]},
    }), encoding="utf-8")
    monkeypatch.setattr(ue_mandatory_belt, "installed_plugin_roots", lambda: [game, guard])
    (tmp_path / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")

    trail = tmp_path / "trail"
    assert ewf.main(_argv(tmp_path, trail)) == ewf.EXIT_REFUSED
    assert capsys.readouterr().err.endswith("missing: SubagentStop guard\n")
    assert not trail.exists()

    script.write_text("", encoding="utf-8")
    _, script, _ = _capture(tmp_path, monkeypatch, capsys, "pm")
    assert script


@pytest.mark.parametrize("name", ["player-preview", "fifa-code-git", "claude-unreal-holodeck"])
def test_a_non_ue_repo_is_unaffected_and_reads_no_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, name: str
) -> None:
    def boom(*_a, **_k):
        raise AssertionError("readiness read for an unblocked repo")

    monkeypatch.setattr(ue_mandatory_belt, "readiness", boom)
    repo = tmp_path / name
    repo.mkdir()
    _, script, _ = _capture(repo, monkeypatch, capsys, "pm")
    assert script == _golden("fire-0-1.mjs")
