"""bump_out_of_repo_tool_write renders the external-workspace remedy for a Write into a registered workspace."""

from __future__ import annotations

import pytest

from coordinator_core import machine_profile
from coordinator_core import machine_resolver as mr
from coordinator_core.machine_profile import ADVISORY_PREFIX
from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.bash_guards import _write_bump_message as message
from coordinator_core.tests.git_seed import seeded_repo
from coordinator_core.write_guards import bump_out_of_repo_tool_write as guard
from pathlib import Path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _reason(result) -> str:
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def _assert_one_line_advisory(result) -> None:
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    assert out["additionalContext"] == ADVISORY_PREFIX + message.CROSS_REPO_WARN_RISK


def _author_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
    machine_profile.reset_cache()


def _setup(tmp_path, monkeypatch, register: bool):
    own = seeded_repo(tmp_path / "own", name="Test")
    ws = tmp_path / "ws"
    ws.mkdir()
    reg = tmp_path / "reg"
    reg.mkdir()
    text = f'[repos]\nown = "{own.as_posix()}"\n'
    if register:
        text += f'[external_workspaces.p4_x]\npath = "{ws.as_posix()}"\nvcs = "p4"\n'
    (reg / "registry.toml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(own))
    mr._external_ws_cache.clear()
    pinned = tmp_path / "tmproot"
    pinned.mkdir()
    monkeypatch.setattr(applicability.tempfile, "gettempdir", lambda: str(pinned))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: str(pinned))
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(var, raising=False)
    return own, ws


def _payload(path, cwd, agent_id: str = ""):
    return {
        "tool_name": "Write",
        "tool_input": {"file_path": str(path)},
        "session_id": "sess-ext-ws",
        "cwd": str(cwd),
        "agent_id": agent_id,
    }


def test_write_into_git_workspace_on_author_mode_gets_external_workspace_remedy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    own, ws = _setup(tmp_path, monkeypatch, register=True)
    seeded_repo(ws, name="Test")
    _author_mode(monkeypatch)
    result = guard.check(_payload(ws / "f.txt", own))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    text = _reason(result)
    assert "p4_x" in text
    assert "someone else's code" in text
    assert "cross-repo-memo" not in text
    assert "touch" not in text


@pytest.mark.parametrize("register", [True, False])
def test_write_into_non_git_dir_only_advises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register: bool) -> None:
    """A folder outside any repo is never denied, author mode or not (PM R4, 2026-12-11)."""
    own, ws = _setup(tmp_path, monkeypatch, register=register)
    _assert_one_line_advisory(guard.check(_payload(ws / "f.txt", own)))


def test_foreign_repo_target_still_renders_old_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    own, _ = _setup(tmp_path, monkeypatch, register=True)
    other = seeded_repo(tmp_path / "other", name="Test")
    reg = tmp_path / "reg"
    (reg / "registry.toml").write_text(
        f'[repos]\nown = "{own.as_posix()}"\nother = "{other.as_posix()}"\n', encoding="utf-8"
    )
    mr._external_ws_cache.clear()
    _author_mode(monkeypatch)
    result = guard.check(_payload(other / "f.txt", own))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "someone else's code" not in _reason(result)


def test_renderer_variants_name_key_and_no_memo() -> None:
    for agent in (message.AGENT_CLASS_EM, message.AGENT_CLASS_SUBAGENT):
        text = message.render_bump_message(
            agent_class=agent,
            target_repo="/w/ws",
            session_repo="own",
            gitdir=None,
            session_id="s",
            destination_class=message.DESTINATION_EXTERNAL_WORKSPACE,
            destination_owner="p4_x",
        )
        assert "p4_x" in text and "someone else's code" in text
        assert "cross-repo-memo" not in text
