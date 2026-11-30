
"""Unit tests for `coordinator_core.ops.check_machine_local_regeneratability`: the machine-local registry regeneratability check."""

from __future__ import annotations

import os
import sys

import pytest

from coordinator_core.ops.check_machine_local_regeneratability import (
    _key_matches_regen_entry,
    main,
)
from coordinator_core.testing.fake_machine_local import write_fake_machine_local
from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def test_ladder_snapshot_dumps_via_kernel_when_present_else_forwarder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_local_spawn
    from coordinator_core.ops.check_machine_local_regeneratability import _ladder_snapshot

    seen = []
    monkeypatch.setattr(machine_local_spawn, "dump", lambda impl, args=(), **kw: seen.append(impl) or {})
    forwarder = tmp_path / "machine-local"
    forwarder.write_text("")
    _ladder_snapshot(forwarder)
    kernel = tmp_path / "settings-home" / "bin" / "_machine_local.py"
    kernel.parent.mkdir(parents=True)
    kernel.write_text("")
    _ladder_snapshot(forwarder)
    assert seen == [str(forwarder), str(kernel)]


def _make_claude_dir(tmp_path):
    ml_dir = tmp_path / ".claude" / "machine-local"
    ml_dir.mkdir(parents=True)
    return tmp_path / ".claude", ml_dir


def _run(claude_dir, capsys, argv=None, monkeypatch=None, ml_dir=None):
    if monkeypatch is not None and ml_dir is not None:
        monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(ml_dir))
    rc = main((argv or []) + ["--claude-dir", str(claude_dir)])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_clean_state_silent_exit_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

"coordinator.python"       = ""
"plugin.mirrors"           = ""
"publish.targets"          = []
"repos.dronesim"           = ""
"repos.project_rag"        = ""
"repos.project_rag_ue_addon" = ""
"repos.claude_unreal_holodeck" = ""
"repos.geneva_mvp"         = ""
"repos.fifa_stats"         = ""
"repos.fifa_26wcle_data"   = ""
"repos.experiments"        = ""
"repos.project_opticon"    = ""
"repos.delphios"           = ""

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "session-accumulated-must-survive-crash"
"repos.project_rag"             = "session-accumulated-must-survive-crash"
"repos.project_rag_ue_addon"    = "session-accumulated-must-survive-crash"
"repos.claude_unreal_holodeck"  = "session-accumulated-must-survive-crash"
"repos.geneva_mvp"              = "session-accumulated-must-survive-crash"
"repos.fifa_stats"              = "session-accumulated-must-survive-crash"
"repos.fifa_26wcle_data"        = "session-accumulated-must-survive-crash"
"repos.experiments"             = "session-accumulated-must-survive-crash"
"repos.project_opticon"         = "session-accumulated-must-survive-crash"
"repos.delphios"                = "session-accumulated-must-survive-crash"
"""
    )
    (ml_dir / "registry.local.toml").write_text(
        'schema = 1\n"repos.project_rag" = "/home/user/example-retrieval-repo"\n'
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "unclassified" not in err
    assert "install-surface-completeness defect" not in err


def test_gap_gitignored_only_flags_finding(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

"coordinator.python"       = ""
"plugin.mirrors"           = ""
"publish.targets"          = []
"repos.dronesim"           = ""
"repos.project_rag_ue_addon" = ""
"repos.claude_unreal_holodeck" = ""
"repos.geneva_mvp"         = ""
"repos.fifa_stats"         = ""
"repos.fifa_26wcle_data"   = ""
"repos.experiments"        = ""
"repos.project_opticon"    = ""
"repos.delphios"           = ""

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "session-accumulated-must-survive-crash"
"repos.project_rag"             = "session-accumulated-must-survive-crash"
"repos.project_rag_ue_addon"    = "session-accumulated-must-survive-crash"
"repos.claude_unreal_holodeck"  = "session-accumulated-must-survive-crash"
"repos.geneva_mvp"              = "session-accumulated-must-survive-crash"
"repos.fifa_stats"              = "session-accumulated-must-survive-crash"
"repos.fifa_26wcle_data"        = "session-accumulated-must-survive-crash"
"repos.experiments"             = "session-accumulated-must-survive-crash"
"repos.project_opticon"         = "session-accumulated-must-survive-crash"
"repos.delphios"                = "session-accumulated-must-survive-crash"
"""
    )
    (ml_dir / "registry.local.toml").write_text(
        'schema = 1\n"repos.project_rag" = "/home/user/example-retrieval-repo"\n'
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "install-surface-completeness defect" in err
    assert "repos.project_rag" in err
    assert "Offer:" in err
    assert "'repos.dronesim'" not in err


def test_full_coverage_no_unclassified_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
"repos.agent_klabauter"        = "idempotent-regeneratable"
"""
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "absent from [regeneratability]" not in err


def test_missing_key_flags_unclassified_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

"coordinator.python"       = ""
"plugin.mirrors"           = ""
"publish.targets"          = []
"repos.dronesim"           = ""
"repos.project_rag"        = ""
"repos.project_rag_ue_addon" = ""
"repos.claude_unreal_holodeck" = ""
"repos.geneva_mvp"         = ""
"repos.fifa_stats"         = ""
"repos.fifa_26wcle_data"   = ""
"repos.experiments"        = ""
"repos.project_opticon"    = ""
"repos.delphios"           = ""

[regeneratability]
# coordinator.python intentionally omitted
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
"""
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "absent from [regeneratability]" in err
    assert "coordinator.python" in err
    assert "plugin.mirrors" in err


def test_plugin_mirrors_namespace_prefix_satisfies_check1(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors.coordinator-claude" = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
"""
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "'plugin.mirrors'" not in err


def test_repos_key_ladder_resolved_suppresses_finding(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"repos.dronesim" = "session-accumulated-must-survive-crash"
"""
    )
    (ml_dir / "registry.local.toml").write_text(
        'schema = 1\n"repos.dronesim" = "/home/user/example-sim-repo"\n'
    )

    bin_dir = claude_dir / "bin"
    write_fake_machine_local(
        bin_dir,
        "import sys\n"
        "print('{\"repos.dronesim\": \"/home/user/example-sim-repo\"}')\n"
        "sys.exit(0)\n",
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "repos.dronesim" not in err


def test_repos_key_ladder_snapshot_missing_key_falls_through(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"repos.dronesim" = "session-accumulated-must-survive-crash"
"""
    )
    (ml_dir / "registry.local.toml").write_text(
        'schema = 1\n"repos.dronesim" = "/home/user/example-sim-repo"\n'
    )

    bin_dir = claude_dir / "bin"
    write_fake_machine_local(bin_dir, "import sys\nprint('{}')\nsys.exit(0)\n")

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "install-surface-completeness defect" in err
    assert "repos.dronesim" in err


def test_repos_key_missing_ladder_binary_falls_through_safely(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"repos.dronesim" = "session-accumulated-must-survive-crash"
"""
    )
    (ml_dir / "registry.local.toml").write_text(
        'schema = 1\n"repos.dronesim" = "/home/user/example-sim-repo"\n'
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "install-surface-completeness defect" in err
    assert "repos.dronesim" in err


# ---------------------------------------------------------------------------
# Missing HOME/CLAUDE_HOME/USERPROFILE — offer-shaped, exit 0, one stderr line
# ---------------------------------------------------------------------------
def test_unresolvable_home_exits_zero(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)

    rc = main([])
    captured = capsys.readouterr()

    assert rc == 0
    assert "Cannot resolve HOME" in captured.err
    assert "CLAUDE_DIR is empty" in captured.err


def test_missing_machine_local_dir_no_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir = tmp_path / ".claude"
    ml_dir = tmp_path / ".claude" / "machine-local"
    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)
    assert rc == 0


def test_malformed_toml_emits_parse_error_and_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text("this is not [valid toml\n")

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "Failed to parse" in err


def test_registry_resolves_via_settings_home_ladder(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    settings_home = tmp_path / "settings-home"
    ml_dir = settings_home / "machine-local"
    ml_dir.mkdir(parents=True)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
"repos.agent_klabauter"        = "idempotent-regeneratable"
"""
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))

    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True)

    rc, out, err = _run(claude_dir, capsys)

    assert rc == 0
    assert "absent from [regeneratability]" not in err


def test_help_flag_prints_usage(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--help"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "usage:" in captured.out


# ---------------------------------------------------------------------------
# AC8 (docs/plans/2026-08-07-two-tier-engine-root-adopt-dr132.md, chunk C6b):
# repos.agent_klabauter joins COORDINATOR_OWNED_KEYS + the family-prefix arm.
# ---------------------------------------------------------------------------
def test_agent_klabauter_classified_no_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
"repos.agent_klabauter"        = "idempotent-regeneratable"
"""
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "absent from [regeneratability]" not in err


def test_agent_klabauter_unclassified_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claude_dir, ml_dir = _make_claude_dir(tmp_path)
    (ml_dir / "registry.toml").write_text(
        """
schema = 1

"coordinator.python"       = ""
"plugin.mirrors"           = ""
"publish.targets"          = []
"repos.dronesim"           = ""
"repos.project_rag"        = ""
"repos.project_rag_ue_addon" = ""
"repos.claude_unreal_holodeck" = ""
"repos.geneva_mvp"         = ""
"repos.fifa_stats"         = ""
"repos.fifa_26wcle_data"   = ""
"repos.experiments"        = ""
"repos.project_opticon"    = ""
"repos.delphios"           = ""
"repos.agent_klabauter"   = ""

[regeneratability]
"coordinator.python"           = "idempotent-regeneratable"
"plugin.mirrors"                = "idempotent-regeneratable"
"publish.targets"               = "idempotent-regeneratable"
"repos.dronesim"                = "idempotent-regeneratable"
"repos.project_rag"             = "idempotent-regeneratable"
"repos.project_rag_ue_addon"    = "idempotent-regeneratable"
"repos.claude_unreal_holodeck"  = "idempotent-regeneratable"
"repos.geneva_mvp"              = "idempotent-regeneratable"
"repos.fifa_stats"              = "idempotent-regeneratable"
"repos.fifa_26wcle_data"        = "idempotent-regeneratable"
"repos.experiments"             = "idempotent-regeneratable"
"repos.project_opticon"         = "idempotent-regeneratable"
"repos.delphios"                = "idempotent-regeneratable"
# repos.agent_klabauter intentionally omitted
"""
    )

    rc, out, err = _run(claude_dir, capsys, monkeypatch=monkeypatch, ml_dir=ml_dir)

    assert rc == 0
    assert "absent from [regeneratability]" in err
    assert "repos.agent_klabauter" in err


def test_family_prefix_arm_resolves_dotted_key_against_bare_family_entry() -> None:
    assert _key_matches_regen_entry("engine.working_repos.content_root", "engine.working_repos")


def test_family_prefix_arm_rejects_leading_substring_without_dotted_boundary() -> None:
    assert not _key_matches_regen_entry("engine.working_repositories", "engine.working_repos")
    assert not _key_matches_regen_entry("engine.working_repos", "engine.working_repositories")


def test_external_workspaces_family_arm_classifies_dotted_keys() -> None:
    assert _key_matches_regen_entry("external_workspaces.x.path", "external_workspaces")
    assert _key_matches_regen_entry("external_workspaces.p4_x.p4_client", "external_workspaces")
    assert not _key_matches_regen_entry("external_workspacesx.x.path", "external_workspaces")
    assert not _key_matches_regen_entry("external_workspaces.x.path", "external_workspaces2")


def test_plugin_mirrors_family_prefix_arm_still_works_via_helper() -> None:
    assert _key_matches_regen_entry("plugin.mirrors", "plugin.mirrors.coordinator-claude")
    assert not _key_matches_regen_entry("plugin.mirrors", "plugin.mirrorsx")
