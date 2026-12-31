"""Falsifier: coordinator-uninstall's real run performs every leg and disposition its dry run lists.

Seeds a sandbox HOME (coordinator/tests/uninstall/harness.py), runs orchestrate_uninstall
(['--dry-run']) then orchestrate_uninstall([]), and asserts the leg registry drives both.
"""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path

import pytest

from coordinator_core.install import uninstall_legs
from coordinator_core.install.receipt import InstallReceipt, ReceiptEntry

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "coordinator" / "tests" / "uninstall"))
from harness import (  # noqa: E402
    VIBE_BLOCK_BEGIN,
    build_maximalist_sandbox,
    dogfood_residue_paths,
    snapshot_tree,
)

_PLAN_LINE = re.compile(r"^\s+(\d+)\. (.+?)(?: \[not built\])?$", re.MULTILINE)


def _receipt() -> InstallReceipt:
    paths = (
        "<settings-home>/engine-site/",
        "<settings-home>/unimatrix/",
        "<home>/.vibe/config.toml (or $VIBE_HOME/config.toml)",
        "<home>/.grok/trusted_folders.toml",
        "<install_base>/.claude/setup/<relative-hook-path>",
    )
    return InstallReceipt(
        entries=tuple(ReceiptEntry(writer_id="w", kind="file-path", path=p) for p in paths),
        reported_writer_ids=frozenset({"w"}),
    )


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    build_maximalist_sandbox(home)
    settings_home = home / ".coordinator-claude-settings"
    for var in ("VIBE_HOME", "GROK_HOME", "COORDINATOR_DISABLE_MACHINE_MUTATION", "COORDINATOR_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(settings_home / "machine-local"))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(home / "X" / "coordinator-content-repo" / "coordinator"))
    monkeypatch.setattr(uninstall_legs, "_load_install_receipt", _receipt)
    if sys.platform == "win32":
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_cmd_autorun", lambda: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_host_sampler_task", lambda: True)
    return home


def _listed_legs(dry_run_out: str, mode: str = "full-remove") -> list[uninstall_legs.LegSpec]:
    by_line = {spec.plan_line.replace("{mode}", mode): spec for spec in uninstall_legs.FULL_REMOVE_LEGS}
    return [by_line[text] for _, text in _PLAN_LINE.findall(dry_run_out) if text in by_line]


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = uninstall_legs.orchestrate_uninstall(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_dry_run_lists_every_registry_leg_for_the_mode(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out, _ = _run(["--dry-run"], capsys)
    assert rc == 0
    expected = [s for s in uninstall_legs.FULL_REMOVE_LEGS if "full-remove" in s.modes]
    assert _listed_legs(out) == expected

    rc, out, _ = _run(["--keep-marketplace", "--dry-run"], capsys)
    assert rc == 0
    expected = [s for s in uninstall_legs.FULL_REMOVE_LEGS if "revert-to-marketplace" in s.modes]
    assert _listed_legs(out, "revert-to-marketplace") == expected
    assert len(expected) < len(uninstall_legs.FULL_REMOVE_LEGS)


def test_dry_run_changes_nothing(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = snapshot_tree(sandbox)
    rc, _, _ = _run(["--dry-run"], capsys)
    assert rc == 0
    assert snapshot_tree(sandbox) == before


def test_real_run_prints_one_outcome_line_per_listed_leg(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, dry_out, _ = _run(["--dry-run"], capsys)
    listed = _listed_legs(dry_out)
    rc, out, err = _run([], capsys)
    assert rc == 0, err
    for spec in listed:
        assert len(re.findall(rf"^coordinator-uninstall: leg {re.escape(spec.name)}: (ok|not built)", out, re.M)) == 1


def test_real_run_reverses_every_receipt_surface_the_dry_run_lists(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = dogfood_residue_paths(sandbox)
    settings_home = sandbox / ".coordinator-claude-settings"
    _, dry_out, _ = _run(["--dry-run"], capsys)
    for fragment in ("engine-site/", "unimatrix/", "config.toml", "trusted_folders.toml", "setup/"):
        assert fragment in dry_out

    rc, out, err = _run([], capsys)
    assert rc == 0, err

    assert not paths["b-engine-site"].exists()
    assert not list(settings_home.glob("engine-site*"))
    assert not paths["b-unimatrix"].exists()
    assert not paths["b-percolate-hooks"].exists()
    vibe_config = paths["b-vibe-config"].read_text()
    assert VIBE_BLOCK_BEGIN not in vibe_config
    assert 'active_model = "devstral"' in vibe_config
    assert "engine-site: removed" in out
    assert "unimatrix: removed" in out
    assert "managed block: removed" in out
    assert "setup/percolate-hooks: removed" in out


def test_shared_trust_files_are_reported_cannot_reverse_safely_and_left_in_place(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = dogfood_residue_paths(sandbox)
    grok_before = paths["b-grok-trusted"].read_text()
    vibe_trust = paths["b-vibe-config"].parent / "trusted_folders.toml"
    vibe_before = vibe_trust.read_text()

    _, dry_out, _ = _run(["--dry-run"], capsys)
    cannot_section = dry_out.split("cannot-reverse-safely (", 1)[1]
    assert "trusted_folders.toml" in cannot_section
    assert "manual command:" in cannot_section

    rc, out, err = _run([], capsys)
    assert rc == 0, err
    assert f"{paths['b-grok-trusted']}: cannot-reverse-safely: manual command:" in out
    assert f"{vibe_trust}: cannot-reverse-safely: manual command:" in out
    assert paths["b-grok-trusted"].read_text() == grok_before
    assert vibe_trust.read_text() == vibe_before


def test_revert_to_marketplace_keeps_receipt_surfaces(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(uninstall_legs, "uninstall_set_plugin_endstate", lambda mode, *, plugin_root: True)
    paths = dogfood_residue_paths(sandbox)
    rc, _, err = _run(["--keep-marketplace"], capsys)
    assert rc == 0, err
    assert paths["b-engine-site"].exists()
    assert paths["b-unimatrix"].exists()
    assert VIBE_BLOCK_BEGIN in paths["b-vibe-config"].read_text()


def _stub_module(monkeypatch: pytest.MonkeyPatch, name: str, **funcs: object) -> None:
    module = types.ModuleType(name)
    for key, fn in funcs.items():
        setattr(module, key, fn)
    monkeypatch.setitem(sys.modules, name, module)


def test_registry_drives_both_modes_and_an_unbuilt_leg_says_not_built(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []
    _stub_module(monkeypatch, "parity_stub_leg", run=lambda mode: calls.append(mode) or True)
    registry = (
        uninstall_legs.LegSpec("stub-built", "stub built leg", "parity_stub_leg:run"),
        uninstall_legs.LegSpec("stub-unbuilt", "stub unbuilt leg", "parity_stub_absent.module:run"),
        uninstall_legs.LegSpec("stub-no-function", "stub missing function", "parity_stub_leg:missing"),
    )
    monkeypatch.setattr(uninstall_legs, "FULL_REMOVE_LEGS", registry)

    rc, dry_out, _ = _run(["--dry-run"], capsys)
    assert rc == 0
    assert "1. stub built leg\n" in dry_out
    assert "2. stub unbuilt leg [not built]" in dry_out
    assert "3. stub missing function [not built]" in dry_out
    assert calls == []

    rc, out, _ = _run([], capsys)
    assert rc == 0
    assert calls == ["full-remove"]
    assert "leg stub-built: ok" in out
    assert "leg stub-unbuilt: not built" in out
    assert "leg stub-no-function: not built" in out


def test_a_failing_leg_stops_the_run_and_later_legs_do_not_run(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []
    _stub_module(
        monkeypatch,
        "parity_stub_leg",
        fail=lambda: calls.append("fail") and False,
        after=lambda: calls.append("after") or True,
    )
    monkeypatch.setattr(
        uninstall_legs,
        "FULL_REMOVE_LEGS",
        (
            uninstall_legs.LegSpec("fails", "failing leg", "parity_stub_leg:fail", surface="the stub surface"),
            uninstall_legs.LegSpec("after", "later leg", "parity_stub_leg:after"),
        ),
    )
    rc, out, err = _run([], capsys)
    assert rc == 1
    assert calls == ["fail"]
    assert "FAILED at surface: the stub surface" in err
    assert "leg after" not in out


@pytest.mark.xfail(strict=True, reason="C1 lands remove_editable_installs")
def test_editable_install_artifacts_are_removed(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = dogfood_residue_paths(sandbox)
    _run([], capsys)
    assert not paths["a-editable-pth"].exists()
    assert not paths["a-editable-dist-info"].exists()


def test_settings_home_status_line_is_removed(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = dogfood_residue_paths(sandbox)
    _run([], capsys)
    assert "statusLine" not in paths["c-statusline-settings"].read_text()


def test_autolink_launch_agent_plist_is_removed(
    sandbox: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The login agent is a macOS surface: the uninstaller leaves it alone elsewhere. The mutation switch
    # keeps launchctl out of the test and still unlinks the plist.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    paths = dogfood_residue_paths(sandbox)
    _run([], capsys)
    assert not paths["e-autolink-plist"].exists()


def test_gemini_plugin_tree_is_removed(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = dogfood_residue_paths(sandbox)
    _run([], capsys)
    assert not paths["f-gemini-plugin-tree"].exists()


@pytest.mark.xfail(strict=True, reason="C5 lands the singularity check clean after remove")
def test_singularity_check_exits_zero_after_full_remove(sandbox: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from coordinator_core.install import check_install_singularity

    rc, _, err = _run([], capsys)
    assert rc == 0, err
    assert check_install_singularity.main([]) == 0
    assert "no coordinator tree resolved" in capsys.readouterr().out
