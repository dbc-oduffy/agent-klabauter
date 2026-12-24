"""`setup.py --bind-roots --cold --dry-run` run from an export of the published `scripts` row.

The export holds only the files the `agent-klabauter-scripts` row allowlists; the
engine package resolves from this checkout through PYTHONPATH, so the only thing
under test is whether the published scripts directory is self-sufficient.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from coordinator_core.testing import git_setup

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TARGETS_FILE = _REPO_ROOT / "setup" / "publish-targets.portable"
_ROW = "agent-klabauter-scripts"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _scripts_row_entries() -> "list[str]":
    for line in _TARGETS_FILE.read_text(encoding="utf8").splitlines():
        fields = line.split("|")
        if fields[0] == _ROW and len(fields) > 6:
            return [e.strip() for e in fields[6].split(",") if e.strip() and not e.startswith("!")]
    raise AssertionError(f"row {_ROW!r} not found in {_TARGETS_FILE}")


def _export_scripts_row(dest: Path, *, omit: "tuple[str, ...]" = ()) -> Path:
    scripts = dest / "scripts"
    scripts.mkdir(parents=True)
    for entry in _scripts_row_entries():
        if entry in omit:
            continue
        src = _REPO_ROOT / "scripts" / entry
        if src.is_file():
            shutil.copy2(src, scripts / entry)
    # invariant: setup.py loads this file by path from <repo>/coordinator_core, which the
    # published `agent-klabauter` row ships through its `install` entry.
    host_registry = dest / "coordinator_core" / "install" / "host_registry.py"
    host_registry.parent.mkdir(parents=True)
    shutil.copy2(_REPO_ROOT / "coordinator_core" / "install" / "host_registry.py", host_registry)
    return scripts


def _git_root_with_origin(root: Path) -> Path:
    root.mkdir(parents=True)
    for argv in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/fixture.git"]):
        git_setup.run(
            ["git", "-C", str(root), *argv], check=True, capture_output=True,
            creationflags=_NO_CONSOLE,
        )
    return root


def _stamped_engine_root(root: Path) -> Path:
    _git_root_with_origin(root)
    (root / "coordinator_core").mkdir()
    (root / "coordinator_core" / "_engine_stamp").write_text("fixture-stamp\n", encoding="utf8")
    (root / "coordinator_core" / "_engine_source_head").write_text("0" * 40 + "\n", encoding="utf8")
    return root


def _run_dry_run(tmp_path: Path, scripts: Path):
    engine = _stamped_engine_root(tmp_path / "engine")
    content = _git_root_with_origin(tmp_path / "content")
    registry = tmp_path / "registry"
    registry.mkdir()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(registry)
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "settings-home")
    proc = subprocess.run(
        [sys.executable, str(scripts / "setup.py"), "--bind-roots", "--cold",
         "--engine-root", str(engine), "--content-root", str(content), "--dry-run"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120,
        creationflags=_NO_CONSOLE,
    )
    return proc, registry


def test_published_scripts_row_runs_bind_roots_dry_run(tmp_path: Path) -> None:
    scripts = _export_scripts_row(tmp_path / "export")
    assert (scripts / "_bind_roots.py").is_file()
    proc, registry = _run_dry_run(tmp_path, scripts)
    out = proc.stdout + proc.stderr
    assert "ImportError" not in out and "ModuleNotFoundError" not in out, out
    assert proc.returncode == 0, out
    assert "bind-roots: dry run, nothing written" in proc.stdout, out
    assert list(registry.iterdir()) == []


def test_export_without_bind_roots_fails_on_the_import(tmp_path: Path) -> None:
    scripts = _export_scripts_row(tmp_path / "export", omit=("_bind_roots.py",))
    proc, _registry = _run_dry_run(tmp_path, scripts)
    assert proc.returncode != 0
    assert "_bind_roots" in proc.stdout + proc.stderr
