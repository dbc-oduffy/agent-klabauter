"""Doctrine and setup derivation hooks and the precommit wrapper."""

from __future__ import annotations

import sys
import time

import pytest

from coordinator_core.hooks import derive_global_doctrine_live_copy as dgdlc
from coordinator_core.hooks import derive_setup_copies as dsc
from pathlib import Path


# ---------------------------------------------------------------------------
# Cold-import budget, per-module, well under the plan's
# 500ms brightline for a single op fire.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mod_name",
    [
        "coordinator_core.hooks.derive_global_doctrine_live_copy",
        "coordinator_core.hooks.derive_setup_copies",
        "coordinator_core.hooks.guard_doctrine_surface_ratio_precommit",
    ],
)
def test_cold_import_is_fast(mod_name) -> None:
    sys.modules.pop(mod_name, None)
    start = time.process_time()
    __import__(mod_name)
    elapsed = time.process_time() - start
    assert elapsed < 0.5, f"{mod_name} import took {elapsed:.3f}s, over the 500ms brightline"


# ---------------------------------------------------------------------------
# op-registration shape
# ---------------------------------------------------------------------------


def test_derive_global_doctrine_live_copy_registers_its_op() -> None:
    from coordinator_core.ipc import _REGISTRY

    assert "hooks.derive_global_doctrine_live_copy" in _REGISTRY


def test_derive_setup_copies_registers_its_op() -> None:
    from coordinator_core.ipc import _REGISTRY

    assert "hooks.derive_setup_copies" in _REGISTRY


def test_guard_doctrine_surface_ratio_precommit_is_not_a_hook_op() -> None:
    """Native git pre-commit hook -- no `register_op`, same shape as its
    W4-C7 sibling `guard_phantom_staged_deletion_precommit.py`."""
    from coordinator_core.hooks import guard_doctrine_surface_ratio_precommit as gdsrp

    assert not hasattr(gdsrp, "register_op")
    assert hasattr(gdsrp, "main")


# ---------------------------------------------------------------------------
# derive_global_doctrine_live_copy — evaluate() core
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("CODEX_HOME", "GROK_HOME", "VIBE_HOME", "XDG_CONFIG_HOME", "CLAUDE_HOME",
                "COORDINATOR_DISABLE_MACHINE_MUTATION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _write_rules(root: Path) -> None:
    (root / "global-doctrine" / "rules").mkdir(parents=True, exist_ok=True)
    (root / "global-doctrine" / "rules" / "rules.md").write_text("rules", encoding="utf-8")


def test_derive_global_doctrine_live_copy_noop_without_dev_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dgdlc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    result = dgdlc.evaluate({"hook_event_name": "SessionStart"})
    assert result is None


def test_derive_global_doctrine_live_copy_session_start_derives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (tmp_path / "global-doctrine").mkdir()
    (tmp_path / "global-doctrine" / "CLAUDE.md").write_text("tracked content", encoding="utf-8")
    _write_rules(tmp_path)
    monkeypatch.setattr(dgdlc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    monkeypatch.setattr(dgdlc.Path, "home", staticmethod(lambda: tmp_path / "home"))

    result = dgdlc.evaluate({"hook_event_name": "SessionStart"})
    assert result is not None
    assert "OK" in result.prose
    assert (tmp_path / "home" / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == (
        "tracked content"
    )


def test_derive_global_doctrine_live_copy_already_synced_is_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (tmp_path / "global-doctrine").mkdir()
    (tmp_path / "global-doctrine" / "CLAUDE.md").write_text("same", encoding="utf-8")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("same", encoding="utf-8")
    published = tmp_path / "coordinator" / "templates" / "global-doctrine" / "CLAUDE.md"
    published.parent.mkdir(parents=True)
    published.write_text("same", encoding="utf-8")
    _write_rules(tmp_path)
    for rules_dir in (home / ".claude" / "rules", tmp_path / "coordinator" / "templates" / "global-doctrine" / "rules"):
        rules_dir.mkdir(parents=True, exist_ok=True)
        (rules_dir / "rules.md").write_text("rules", encoding="utf-8")
    from coordinator_core.install import host_doctrine_slots as slots

    slots.refresh_live_copy(tmp_path / "global-doctrine", tmp_path / "settings")
    monkeypatch.setattr(dgdlc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    monkeypatch.setattr(dgdlc.Path, "home", staticmethod(lambda: home))

    result = dgdlc.evaluate({"hook_event_name": "SessionStart"})
    assert result is None


def _shell_payload(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def test_derive_global_doctrine_live_copy_rederives_on_a_bash_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (tmp_path / "global-doctrine").mkdir()
    (tmp_path / "global-doctrine" / "CLAUDE.md").write_text("edited by heredoc", encoding="utf-8")
    _write_rules(tmp_path)
    monkeypatch.setattr(dgdlc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    monkeypatch.setattr(dgdlc.Path, "home", staticmethod(lambda: tmp_path / "home"))

    result = dgdlc.evaluate(
        _shell_payload("python3 - <<'EOF'\nopen('global-doctrine/CLAUDE.md','w').write('x')\nEOF")
    )

    assert result is not None
    assert (tmp_path / "home" / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == (
        "edited by heredoc"
    )


def test_derive_global_doctrine_live_copy_ignores_a_bash_command_off_the_authoring_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom():
        raise AssertionError("filesystem probe on an unrelated Bash call")

    monkeypatch.setattr(dgdlc, "_resolve_doctrine_repo_root", _boom)
    assert dgdlc.evaluate(_shell_payload("ls -la /tmp")) is None


# ---------------------------------------------------------------------------
# derive_setup_copies — evaluate() core
# ---------------------------------------------------------------------------


def test_derive_setup_copies_noop_without_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dsc, "_resolve_doctrine_repo_root", lambda: None)
    result = dsc.evaluate(
        {"tool_input": {"file_path": "/some/setup/percolate-hooks/percolate-store.yaml"}}
    )
    assert result is None


def test_derive_setup_copies_derived_write_is_advised_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dsc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    derived = tmp_path / "coordinator" / "templates" / "setup" / "publish_sync.py"
    derived.parent.mkdir(parents=True)
    derived.write_text("hand-maintained", encoding="utf-8")

    result = dsc.evaluate({"tool_input": {"file_path": str(derived)}})
    assert result is not None
    assert "hand-maintained DERIVED copy" in result.prose
    assert derived.read_text(encoding="utf-8") == "hand-maintained"


def test_derive_setup_copies_byte_copy_row_re_derives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dsc, "_resolve_doctrine_repo_root", lambda: tmp_path)
    canonical = tmp_path / "setup" / "percolate-hooks" / "percolate-store.yaml"
    canonical.parent.mkdir(parents=True)
    canonical.write_text("canonical content", encoding="utf-8")

    result = dsc.evaluate({"tool_input": {"file_path": str(canonical)}})
    assert result is not None
    assert "re-derived" in result.prose
    derived = tmp_path / "coordinator" / "templates" / "setup" / "percolate-hooks" / "percolate-store.yaml"
    assert derived.read_text(encoding="utf-8") == "canonical content"
