"""
test_list_reverse_drift_cmds.py — pytest unit tests for
coordinator_core.ops.list_reverse_drift_cmds.

Reauthored here as direct in-process calls against the ported Python module's
main()/_run(), same fixtures/assertions/expected exit codes as the bash
oracle's 13 subprocess tests. Parity verified against the bash oracle on
matching fixtures during this port's parity gate.

Port of: test-list-reverse-drift-scoping.sh (DoE 290997c7, 2026-07-22)
Port backlink: docs/plans/2026-07-15-bash-to-naked-python-engine-migration.md
Spec backlink: cross-repo/inbox/2026-06-01-reverse-drift-gate-per-repo-scoping.md

Isolation: every test writes a fresh registry.local.toml under tmp_path and
sets MACHINE_LOCAL_REGISTRY_DIR / HOME env overrides — never touches the
operator's real ~/.claude/machine-local.
"""

from __future__ import annotations

import io
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from coordinator_core.ops.list_reverse_drift_cmds import _norm_path, main


def _run_lister(
    monkeypatch: pytest.MonkeyPatch,
    reg_dir: Path,
    home,
    argv: List[str],
    ostype: Optional[str] = None,
) -> Tuple[str, str, int]:
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("HOME", str(home))
    if ostype is not None:
        monkeypatch.setenv("OSTYPE", ostype)
    else:
        monkeypatch.delenv("OSTYPE", raising=False)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = main(argv)
    return out.getvalue().rstrip("\n"), err.getvalue(), rc


def _example_game_repo_registry(reg_dir: Path, *, backslash: bool = False) -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    source_path = r"C:\\example-game-workbench-repo" if backslash else "C:/example-game-workbench-repo"
    (reg_dir / "registry.local.toml").write_text(
        "[plugin.mirrors.example-game-repo]\n"
        'propagation_mode = "copy_install"\n'
        f'source_path = "{source_path}"\n'
        'reverse_drift_cmd = "bash bin/check-reverse-drift.sh"\n',
        encoding="utf-8",
    )


def _example_game_repo_registry_cmdless(reg_dir: Path) -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "registry.local.toml").write_text(
        "[plugin.mirrors.example-game-repo]\n"
        'propagation_mode = "copy_install"\n'
        'source_path = "C:/example-game-workbench-repo"\n',
        encoding="utf-8",
    )


def test_no_scope_emits_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, [])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_consumer_repo_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "C:/project-rag"])
    assert rc == 0
    assert out == ""


def test_own_source_repo_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "C:/example-game-workbench-repo"])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_meta_repo_checks_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", str(tmp_path / ".claude")])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_meta_repo_windows_drive_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(
        monkeypatch, reg_dir, "/c/Users/operator", ["--scope-repo", "C:/Users/operator/.claude"], ostype="msys"
    )
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_own_repo_msys_form_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "/x/example-game-workbench-repo"])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_consumer_scopes_out_cmdless_plugin_no_misconfig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry_cmdless(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "C:/project-rag"])
    assert rc == 0


def test_meta_repo_cmdless_plugin_misconfig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry_cmdless(reg_dir)
    out, err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", str(tmp_path / ".claude")])
    assert rc == 3
    assert "reverse-drift gate cannot run" in err


def test_scope_repo_missing_arg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    _out, err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo"])
    assert rc == 2
    assert "requires a path argument" in err


def test_unknown_arg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    _out, err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--bogus"])
    assert rc == 2
    assert "unknown argument" in err


# 11. Production meta-repo topology — HOME on /c/, scope-repo as C:/ drive form,
#     registry source_path on a DIFFERENT drive (X:). Meta-repo check-all must
#     still emit the cross-drive row.
def test_production_metarepo_cross_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(
        monkeypatch, reg_dir, "/c/Users/alice", ["--scope-repo", "C:/Users/alice/.claude"], ostype="msys"
    )
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_backslash_source_path_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir, backslash=True)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "C:/example-game-workbench-repo"])
    assert rc == 0
    assert "example-game-repo|" in out


def test_trailing_backslash_scope_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    _example_game_repo_registry(reg_dir)
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, ["--scope-repo", "C:\\example-game-workbench-repo\\"])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out


def test_no_registry_file_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "empty-regdir"
    reg_dir.mkdir()
    out, err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, [])
    assert rc == 0
    assert out == ""
    assert err == ""


def test_non_copy_install_plugin_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    reg_dir.mkdir()
    (reg_dir / "registry.local.toml").write_text(
        "[plugin.mirrors.project-rag]\n"
        'propagation_mode = "editable_sibling_venv"\n'
        'source_path = "/src/project-rag"\n'
        'reverse_drift_cmd = "bash bin/check-reverse-drift.sh"\n',
        encoding="utf-8",
    )
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, [])
    assert rc == 0
    assert out == ""


def test_double_quote_in_cmd_warns_but_emits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    reg_dir.mkdir()
    (reg_dir / "registry.local.toml").write_text(
        "[plugin.mirrors.example-game-repo]\n"
        'propagation_mode = "copy_install"\n'
        'source_path = "C:/example-game-workbench-repo"\n'
        "reverse_drift_cmd = 'bash -c \"echo hi\"'\n",
        encoding="utf-8",
    )
    out, err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, [])
    assert rc == 0
    assert "example-game-repo|" in out
    assert "single-quote the value" in err


def test_norm_path_windows_drive_lowercases() -> None:
    assert _norm_path("C:/Mixed-Case-Repo") == "/x/mixed-case-repo"


def test_norm_path_windows_backslash_to_forward() -> None:
    assert _norm_path(r"C:\example-game-workbench-repo") == "/x/example-game-workbench-repo"


def test_norm_path_drive_relative() -> None:
    assert _norm_path("X:foo") == "/x/foo"


def test_norm_path_msys_form_off_windows_not_folded() -> None:
    assert _norm_path("/a/Foo") == "/a/Foo"


def test_norm_path_msys_form_folds_under_msys_ostype() -> None:
    assert _norm_path("/x/Mixed-Case-Repo", ostype="msys") == "/x/mixed-case-repo"


def test_norm_path_trailing_separator_stripped() -> None:
    assert _norm_path("C:/example-game-workbench-repo/") == "/x/example-game-workbench-repo"
    assert _norm_path("C:\\example-game-workbench-repo\\") == "/x/example-game-workbench-repo"


def test_norm_path_posix_case_preserved() -> None:
    assert _norm_path("/Users/alice/X/project-rag") == "/Users/alice/X/project-rag"


def test_row_only_in_tracked_registry_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "regdir"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text("schema = 1\n", encoding="utf-8")
    (reg_dir / "registry.toml").write_text(
        "[plugin.mirrors.example-game-repo]\n"
        'propagation_mode = "copy_install"\n'
        'source_path = "C:/example-game-workbench-repo"\n'
        'reverse_drift_cmd = "bash bin/check-reverse-drift.sh"\n',
        encoding="utf-8",
    )
    out, _err, rc = _run_lister(monkeypatch, reg_dir, tmp_path, [])
    assert rc == 0
    assert "example-game-repo|C:/example-game-workbench-repo|" in out
