"""Replay of the live failure: a example-retrieval-repo session Edits a coordinator-content-repo tracked
file. Runs through write_guards.engine.evaluate and asserts the deny, plus
every allow shape (scratch, settings home, non-repo, G-EM / general-work cwd,
author mode off, key present)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core import machine_profile
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.bash_guards import _write_bump_marker as marker
from coordinator_core.bash_guards import _write_bump_session_start as session_start
from coordinator_core.group_em import gem_home
from coordinator_core.session import general_work_scope
from coordinator_core.tests.git_seed import seeded_repo
from coordinator_core.write_guards import bump_out_of_repo_tool_write as guard
from coordinator_core.write_guards import engine

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_DOCTRINE = Path("coordinator") / "templates" / "global-doctrine" / "CLAUDE.md"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _flag(monkeypatch, value: str) -> None:
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", value)
    machine_profile.reset_cache()


def _track(repo: Path, rel: Path) -> Path:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# doctrine\n", encoding="utf-8")
    git_setup.run(["git", "-C", str(repo), "add", str(rel)], check=True, creationflags=_NO_WINDOW)
    git_setup.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "track doctrine"],
        check=True,
        creationflags=_NO_WINDOW,
    )
    return target


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sid = "sess-cross-repo-replay"
    _flag(monkeypatch, "on")
    elsewhere = tmp_path / "unrelated-temp-root"
    elsewhere.mkdir()
    monkeypatch.setattr(applicability.tempfile, "gettempdir", lambda: str(elsewhere))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: str(elsewhere))
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(var, raising=False)
    rag = seeded_repo(tmp_path / "project-rag", name="Test")
    doe = seeded_repo(tmp_path / "coordinator-content-repo", name="Test")
    target = _track(doe, _DOCTRINE)
    plain = _track(doe, Path("docs") / "note.md")
    session_start.write_session_start_record(sid, launch_cwd=str(rag))
    return {"sid": sid, "rag": rag, "doe": doe, "target": target, "plain": plain, "temp": elsewhere}


def _edit(world, path: Path, agent_id: str = "", cwd: Path | None = None) -> dict:
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(path), "old_string": "# doctrine", "new_string": "# changed"},
        "session_id": world["sid"],
        "cwd": str(cwd or world["rag"]),
        "agent_id": agent_id,
    }


def _decision(out) -> str:
    if out is None:
        return "none"
    if isinstance(out, list):
        out = out[0]
    hso = out.get("hookSpecificOutput", out)
    return hso.get("permissionDecision", "none")


@pytest.mark.parametrize("agent_id", ["", "abcdef123456789012"])
def test_edit_of_a_foreign_tracked_file_is_denied(world, agent_id) -> None:
    payload = _edit(world, world["target"], agent_id=agent_id)
    assert _decision(guard.check(payload)) == "deny"
    assert _decision(engine.evaluate(payload)) == "deny"
    assert _decision(engine.evaluate(_edit(world, world["plain"], agent_id=agent_id))) == "deny"


def test_the_key_clears_the_deny_for_an_em(world) -> None:
    gitdir = marker.resolve_gitdir(str(world["doe"]))
    (gitdir / marker.marker_basename(world["sid"])).touch()
    assert _decision(engine.evaluate(_edit(world, world["plain"]))) != "deny"
    assert guard.check(_edit(world, world["target"])) is None


def test_author_mode_off_is_silent(world, monkeypatch) -> None:
    _flag(monkeypatch, "off")
    out = engine.evaluate(_edit(world, world["plain"]))
    assert _decision(out) != "deny"
    assert guard.check(_edit(world, world["target"])) is None


def test_scratch_write_is_allowed(world) -> None:
    assert _decision(engine.evaluate(_edit(world, world["temp"] / "scratch.md"))) != "deny"


def test_settings_home_write_is_allowed(world, monkeypatch, tmp_path) -> None:
    settings_home = tmp_path / "settings-home"
    settings_home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    assert _decision(engine.evaluate(_edit(world, settings_home / "p" / "a.json"))) != "deny"


def test_a_non_repo_folder_is_silent(world, tmp_path) -> None:
    stray = tmp_path / "stray-dir"
    stray.mkdir()
    for agent_id in ("", "abcdef123456789012"):
        payload = _edit(world, stray / "x.txt", agent_id=agent_id)
        assert guard.check(payload) is None
        out = engine.evaluate(payload)
        assert _decision(out) != "deny"


def test_general_work_cwd_is_exempt(world, monkeypatch) -> None:
    monkeypatch.setattr(general_work_scope, "general_work_root", lambda: str(world["rag"]))
    assert _decision(engine.evaluate(_edit(world, world["plain"]))) != "deny"
    assert _decision(guard.check(_edit(world, world["target"]))) != "deny"


def test_group_em_cwd_is_exempt(world, monkeypatch) -> None:
    monkeypatch.setattr(gem_home, "gem_root", lambda: str(world["rag"]))
    assert _decision(engine.evaluate(_edit(world, world["plain"]))) != "deny"
    assert _decision(guard.check(_edit(world, world["target"]))) != "deny"


def test_own_repo_write_is_allowed(world) -> None:
    own = world["rag"] / "docs" / "note.md"
    assert _decision(engine.evaluate(_edit(world, own))) != "deny"
