"""validation-blob-export bin trampoline: delegation to the engine and the launcher triple."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BIN_DIR = Path(__file__).resolve().parent.parent
_CLI = _BIN_DIR / "validation-blob-export.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _load_cli():
    spec = importlib.util.spec_from_file_location("validation_blob_export_cli", _CLI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_launcher_triple_present():
    for suffix in (".py", ".cmd", ".ps1"):
        assert (_BIN_DIR / f"validation-blob-export{suffix}").is_file()


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_exits_0_ahead_of_engine_resolution(flag, monkeypatch, capsys):
    mod = _load_cli()

    def _boom():
        raise AssertionError("engine resolved before --help")

    monkeypatch.setattr(mod, "_load_main", _boom)
    assert mod.main([flag]) == 0
    assert "usage: validation-blob-export" in capsys.readouterr().out


def test_help_subprocess_exits_0_on_stdout(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(_CLI), "--help"], cwd=tmp_path, capture_output=True, text=True
    )
    assert proc.returncode == 0
    assert "--blob" in proc.stdout


def test_shims_name_the_py_entrypoint():
    for suffix in (".cmd", ".ps1"):
        text = (_BIN_DIR / f"validation-blob-export{suffix}").read_text(encoding="utf-8")
        assert "validation-blob-export.py" in text


def test_usage_error_exits_2(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(_CLI)], cwd=tmp_path, capture_output=True, text=True
    )
    assert proc.returncode == 2
    assert "validation-blob-export" in proc.stderr


def test_engine_unavailable_exits_3(monkeypatch, capsys):
    mod = _load_cli()

    def _boom():
        raise RuntimeError("no engine")

    monkeypatch.setattr(mod, "_load_main", _boom)
    assert mod.main(["--commit", "HEAD", "--blob", "0" * 40, "--out", "x.tar"]) == 3
    err = capsys.readouterr().err
    assert "engine route:" in err
    assert "validation-blob-export did not" in err
    assert "no engine" not in err


def test_fixture_repo_exports_blobs_and_receipt(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("alpha\n")
    (repo / "b.txt").write_text("beta\n")
    _git(repo, "add", "a.txt", "b.txt")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    sha = _git(repo, "rev-parse", "HEAD")
    blob_a = _git(repo, "rev-parse", "HEAD:a.txt")
    blob_b = _git(repo, "rev-parse", "HEAD:b.txt")
    out = tmp_path / "v.tar"

    proc = subprocess.run(
        [sys.executable, str(_CLI), "--repo", str(repo), "--commit", "HEAD",
         "--blob", blob_a, "--blob", blob_b, "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "receipt_sha256:" in proc.stdout
    with tarfile.open(out) as tar:
        names = tar.getnames()
        receipt = json.load(tar.extractfile("validation-export-receipt.json"))
    assert f"blobs/{blob_a}" in names and f"blobs/{blob_b}" in names
    assert receipt["source_commit"] == sha
    assert receipt["blob_hashes"] == [blob_a, blob_b]
    assert receipt["credit"] == "none" and receipt["landing"] == "none"
    assert receipt["unresolved_hunk_attribution"] == []


def test_unknown_blob_exits_3_and_writes_nothing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("alpha\n")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    out = tmp_path / "v.tar"

    proc = subprocess.run(
        [sys.executable, str(_CLI), "--repo", str(repo), "--commit", "HEAD",
         "--blob", "1" * 40, "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert proc.returncode == 3
    assert not out.exists()
