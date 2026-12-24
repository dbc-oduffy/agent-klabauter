"""A research emit anchors every worker-visible scratch path to the run repo, whatever the caller's cwd."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import research_belts, research_emit, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.tests import test_research_route_declared_belt_providers as belt_fx
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _run, repo  # noqa: F401


def _anchor(repo: Path, reply: dict) -> str:
    return (repo / reply["scratch_dir"]).as_posix()


def test_emitted_script_names_scratch_under_the_run_repo_from_a_foreign_cwd(repo, capsys, monkeypatch, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.chdir(elsewhere)
    code, reply = _run(capsys, ["--repo-root", str(repo), "--research", "--ask", "What is X?", "--list", "questions=What is X?"])
    assert code == cli_module.EXIT_OK, reply
    scratch = reply["scratch_dir"]
    assert Path(scratch).is_absolute() and scratch.startswith(repo.as_posix())
    assert "\\" not in scratch
    script = Path(reply["path"]).read_text(encoding="utf-8")
    assert f"{scratch}/ask.md" in script
    relative = f"{op_module.RUN_DIR_ROOT}/{reply['run_id']}"
    bare = [script[m.start() - 80:m.end() + 40] for m in re.finditer(rf"(?<![/\w-]){re.escape(relative)}/", script)]
    assert not bare, bare
    assert (Path(scratch) / "ask.md").is_file()
    assert (Path(scratch) / "mail").is_dir()
    assert not (elsewhere / op_module.RUN_DIR_ROOT).exists()
    assert reply["next_action"]["params"]["scratch_dir"] == scratch


def test_the_ask_file_states_absolute_output_paths(repo, capsys):
    code, reply = _run(capsys, ["--research", "--ask", "What is X?", "--list", "questions=What is X?"])
    assert code == cli_module.EXIT_OK, reply
    scratch = _anchor(repo, reply)
    text = (Path(scratch) / "ask.md").read_text(encoding="utf-8")
    assert f"`{scratch}/synthesis.md`" in text


def test_route_setup_segments_carry_the_anchored_scratch_and_brief(repo, monkeypatch, tmp_path_factory):
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    ctx, pipeline_ctx, _ = op_module._research_route_setup(
        {"scratch_dir": "scratch/warp/anchor-run"}, repo, None, "What is X?"
    )
    want = (repo / "scratch/warp/anchor-run").as_posix()
    assert ctx["segments"]
    for _, inputs, _ in ctx["segments"]:
        assert inputs.scratch_dir == want
        assert inputs.brief.startswith(want + "/")
    assert pipeline_ctx["inputs"].scratch_dir == want


def test_a_relative_scratch_still_refuses_an_escape(repo):
    with pytest.raises(Exception, match="escapes repo root"):
        op_module._pipeline_scratch_rel(repo, "../outside", "run-1")


def test_the_receipt_and_reply_never_carry_a_backslash(repo, capsys):
    code, reply = _run(capsys, ["--research", "--ask", "What is X?", "--list", "questions=What is X?"])
    assert code == cli_module.EXIT_OK, reply
    assert "\\" not in json.dumps({k: reply[k] for k in ("scratch_dir", "brief", "run_output_root") if k in reply})


def test_context_files_under_scratch_are_named_absolute_and_others_stay_relative(repo):
    scratch = (repo / "state" / "run-scratch").as_posix()
    saved = ["scratch/saved.md", "state/run-scratch/own.md", "notes.md"]
    for rel in saved:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("n\n", encoding="utf-8")
    ask = research_emit.write_ask(repo, scratch, "What is X?")
    research_emit.bind_context(repo, scratch, ask, saved)
    text = (repo / ask).read_text(encoding="utf-8")
    assert f"- `{(repo / saved[0]).as_posix()}`" in text
    assert f"- `{(repo / saved[1]).as_posix()}`" in text
    assert "- `notes.md`" in text


@pytest.fixture
def ue_belts(repo, monkeypatch, tmp_path_factory):
    plugins = tmp_path_factory.mktemp("plugins")
    roots = [belt_fx._declare(plugins, belt_fx.GAME_DEV), belt_fx._declare(plugins, belt_fx.ADDON)]
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: roots)
    monkeypatch.setattr(ue_mandatory_belt, "installed_plugin_roots", lambda: roots)
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.agent_route._Definitions", lambda: belt_fx._Defs(belt_fx.AGENTS)
    )
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *a, **k: [])  # stop-guard install is not under test
    (repo / "Example-Game-Repo.uproject").write_text("{}", encoding="utf-8")
    (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    return repo


def test_the_emitted_belt_changed_paths_stay_repo_relative(ue_belts, capsys):
    code, reply = _run(capsys, ["--research", "--ask", "What is X?", "--list", "questions=What is X?"])
    assert code == cli_module.EXIT_OK, reply
    script = Path(reply["path"]).read_text(encoding="utf-8")
    relative = f"{op_module.RUN_DIR_ROOT}/{reply['run_id']}"
    # The delivered script is minified, so the changed-paths const is found by its value.
    assert re.search(rf'const \w+ = \["{re.escape(relative)}"\];', script), "changed paths are repo-relative"


def test_a_relative_root_still_gives_the_belts_an_absolute_repo_root(ue_belts):
    belts = op_module._research_belts_for(
        Path("."), sizing_rel="", tshirt="M", ask_text="What is X?", writes=["state/scratch/y"]
    )
    assert belts is not None
    assert belts.repo_root == ue_belts.absolute().as_posix()
