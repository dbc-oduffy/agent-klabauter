from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import subprocess
from coordinator_core.testing import git_setup

_BIN_DIR = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = pathlib.Path(os.environ.get("SAFE_COMMIT_SCRIPT_UNDER_TEST", _BIN_DIR / "coordinator-safe-commit.py"))


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader("coordinator_safe_commit_scoped", str(_SCRIPT))
    spec = importlib.util.spec_from_loader("coordinator_safe_commit_scoped", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


def _git(repo: pathlib.Path, *args: str) -> str:
    return git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def test_committed_state_reports_only_the_committed_paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "doc.md").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "doc.md").write_text("a\nb\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "edit")
    noise = repo / "state" / "warp"
    noise.mkdir(parents=True)
    for i in range(200):
        (noise / f"r{i}.json").write_text("{}", encoding="utf-8")
    sha = _git(repo, "rev-parse", "HEAD").strip()

    mod = _load_cli_module()
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        mod._print_committed_state(str(repo), sha)
    out = json.loads(buf.getvalue())

    assert out["committed_paths"] == ["doc.md"]
    assert out["porcelain_records"] == []
