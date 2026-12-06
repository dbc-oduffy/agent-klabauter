
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from coordinator_core.ops.emit.resolvers import _resolve_central_state_root
import pytest


class TestResolveCentralStateRootNative:
    def test_resolves_to_agent_klabauter_root_slash_state(self, tmp_path: Path) -> None:
        agent_klabauter_root = tmp_path / "agent-klabauter"
        with patch(
            "coordinator_core.engine_root.coordinator_engine_root",
            return_value=str(agent_klabauter_root),
        ):
            result = _resolve_central_state_root(tmp_path / "coordinator", tmp_path)
        assert result == agent_klabauter_root / "state"

    def test_falls_back_to_claude_home_state_on_runtime_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unresolvable agent-klabauter root (RuntimeError, the resolver's documented failure mode)
        falls back to CLAUDE_HOME/.claude/state — the same fallback the old bridge's
        except-clause used on a bash/subprocess failure."""
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
        with patch(
            "coordinator_core.engine_root.coordinator_engine_root",
            side_effect=RuntimeError("repos.agent_klabauter not set"),
        ):
            result = _resolve_central_state_root(tmp_path / "coordinator", tmp_path)
        assert result == tmp_path / ".claude" / "state"

    def test_falls_back_to_claude_home_state_on_falsy_return(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
        with patch(
            "coordinator_core.engine_root.coordinator_engine_root",
            return_value="",
        ):
            result = _resolve_central_state_root(tmp_path / "coordinator", tmp_path)
        assert result == tmp_path / ".claude" / "state"

    def test_no_bash_subprocess_spawned(self, tmp_path: Path) -> None:
        agent_klabauter_root = tmp_path / "agent-klabauter"
        with patch(
            "coordinator_core.engine_root.coordinator_engine_root",
            return_value=str(agent_klabauter_root),
        ), patch("subprocess.run") as mock_run:
            _resolve_central_state_root(tmp_path / "coordinator", tmp_path)
        mock_run.assert_not_called()
