"""
coordinator_core.merge_assemble.tests.test_apply_end_to_end — rehearses
`merge_assemble.apply` through its op dispatch against a throwaway git repo,
the `--force`-free path, with every judgment point the first pass returns
resolved.

Real git, real in-process CLI dispatch: no stubs between the op and the repo.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from coordinator_core.merge_assemble import apply as merge_apply
from coordinator_core.testing import git_setup
from coordinator_core.merge_assemble import ops as ma_ops

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> str:
    proc = git_setup.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


@pytest.fixture
def feature_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text("---\ntag_prefix: v\n---\n", encoding="utf-8")
    # An installed repo ignores the engine's runtime dir.
    (repo / ".gitignore").write_text(".coordinator-local/\n", encoding="utf-8")
    _git(repo, "add", "base.txt", "coordinator.local.md", ".gitignore")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "tag", "v0.1.0")
    _git(repo, "checkout", "-q", "-b", "feature/x")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    # cut_tag refuses a version with no bracketed section at the merge commit.
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.1]\n\n- feature work\n", encoding="utf-8")
    _git(repo, "add", "feature.txt", "CHANGELOG.md")
    _git(repo, "commit", "-q", "-m", "feature work")
    origin = tmp_path / "origin.git"
    git_setup.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
        check=True,
        creationflags=_NO_WINDOW,
    )
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "feature/x")
    _git(repo, "push", "-q", "origin", "main", "--tags")
    _git(repo, "checkout", "-q", "feature/x")
    return repo


def _load_tag_cut_script():
    import importlib.util  # noqa: PLC0415

    script = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "merge-recovery-and-tag-cut.py"
    spec = importlib.util.spec_from_file_location("merge_recovery_and_tag_cut_e2e", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_DECISIONS = {
    "ship_verdict": {"disposition": "ship"},
    "version_bump_final": {"disposition": "confirmed"},
}


def test_apply_without_version_bump_final_halts_before_d4(
    feature_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    result = asyncio.run(
        ma_ops._merge_assemble_apply(
            {
                "session_id": "k10-e2e-nobump",
                "decisions": {"ship_verdict": {"disposition": "ship"}},
            },
            feature_repo,
        )
    )
    report = result["report"]
    assert result["exit_code"] == merge_apply.APPLY_EXIT_HALTED_AT_JUDGMENT, report
    assert "d4" not in report["landed"]
    assert "version_bump_final" in report["unresolved_judgment_points"]
    assert _git(feature_repo, "status", "--porcelain") == ""


def test_apply_runs_every_directive_to_completion(
    feature_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    result = asyncio.run(
        ma_ops._merge_assemble_apply(
            {"session_id": "k10-e2e", "decisions": _DECISIONS}, feature_repo
        )
    )
    report = result["report"]
    assert result["exit_code"] == 0, report
    assert _git(feature_repo, "status", "--porcelain") == ""
    assert report["release_tag_cut"] == "v0.1.1"
    # d2 only plans the tag; the cut happens after the merge lands (Step 7: cut-tag).
    assert "v0.1.1" not in _git(feature_repo, "tag", "--list")
    cut, _ = _load_tag_cut_script().cut_tag(feature_repo, "v0.1.1")
    assert cut
    merged_sha = _git(feature_repo, "rev-parse", "origin/main")
    assert _git(feature_repo, "rev-parse", "v0.1.1^{commit}") == merged_sha
    assert _git(feature_repo, "merge-base", "--is-ancestor", "feature/x", "main") == ""
    assert "v0.1.1" in _git(feature_repo, "ls-remote", "--tags", "origin").replace("refs/tags/", "")


def _make_series_repo(
    tmp_path: Path,
    *,
    config: str,
    base_tags: tuple[str, ...],
    changelog_version: str,
    bundle_version: str | None = None,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(config, encoding="utf-8")
    to_add = ["base.txt", "coordinator.local.md"]
    if bundle_version is not None:
        manifest_dir = repo / ".claude-plugin"
        manifest_dir.mkdir()
        (manifest_dir / "marketplace.json").write_text(
            '{\n  "name": "agent-coordinator",\n  "version": "' + bundle_version + '",\n  "plugins": []\n}\n',
            encoding="utf-8",
        )
        (manifest_dir / "plugin.json").write_text(
            '{\n  "name": "agent-coordinator",\n  "version": "' + bundle_version + '"\n}\n',
            encoding="utf-8",
        )
        to_add.append(".claude-plugin")
    _git(repo, "add", *to_add)
    _git(repo, "commit", "-q", "-m", "base")
    for tag in base_tags:
        _git(repo, "tag", tag)
    _git(repo, "checkout", "-q", "-b", "feature/x")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{changelog_version}]\n\n- feature work\n", encoding="utf-8"
    )
    _git(repo, "add", "feature.txt", "CHANGELOG.md")
    _git(repo, "commit", "-q", "-m", "feature work")
    origin = tmp_path / "origin.git"
    git_setup.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
        check=True,
        creationflags=_NO_WINDOW,
    )
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "feature/x")
    _git(repo, "push", "-q", "origin", "main", "--tags")
    _git(repo, "checkout", "-q", "feature/x")
    return repo


def _apply_op(repo: Path, sid: str, **extra: object) -> dict:
    return asyncio.run(
        ma_ops._merge_assemble_apply({"session_id": sid, "decisions": _DECISIONS, **extra}, repo)
    )


def test_prefixed_apply_cuts_in_the_declared_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config="---\ntag_prefix: agent-coordinator-\n---\n",
        base_tags=("v4.6.28", "agent-coordinator-v0.1.1"),
        changelog_version="0.1.2",
    )
    base_sha = _git(repo, "rev-parse", "v4.6.28^{commit}")
    result = _apply_op(repo, "c3-prefixed")
    report = result["report"]
    assert result["exit_code"] == 0, report
    assert report["release_tag_cut"] == "agent-coordinator-v0.1.2"
    assert "agent-coordinator-v0.1.2" not in _git(repo, "tag", "--list")
    cut, _ = _load_tag_cut_script().cut_tag(repo, "agent-coordinator-v0.1.2")
    assert cut
    assert _git(repo, "rev-parse", "v4.6.28^{commit}") == base_sha
    assert _git(repo, "rev-parse", "agent-coordinator-v0.1.1^{commit}") == base_sha
    assert _git(repo, "rev-parse", "agent-coordinator-v0.1.2^{commit}") == _git(repo, "rev-parse", "origin/main")


@pytest.mark.parametrize("explicit", ["agent-coordinator-", "agent-coordinator-v"])
def test_prefixed_explicit_flag_forms_agree_with_the_declared_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: str
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config="---\ntag_prefix: agent-coordinator-\n---\n",
        base_tags=("v4.6.28", "agent-coordinator-v0.1.1"),
        changelog_version="0.1.2",
    )
    result = _apply_op(repo, "c3-prefixed-flag", tag_prefix=explicit)
    assert result["exit_code"] == 0, result["report"]
    assert result["report"]["release_tag_cut"] == "agent-coordinator-v0.1.2"


def test_prefixed_first_tag_of_a_new_series_is_the_declared_bundle_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config="---\ntag_prefix: agent-coordinator-\n---\n",
        base_tags=("v4.6.28",),
        changelog_version="0.1.0",
        bundle_version="0.1.0",
    )
    result = _apply_op(repo, "c3-prefixed-first")
    assert result["exit_code"] == 0, result["report"]
    assert result["report"]["release_tag_cut"] == "agent-coordinator-v0.1.0"


def test_prefixed_absent_key_keeps_the_bare_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config="---\nother: x\n---\n",
        base_tags=("v0.1.0",),
        changelog_version="0.1.1",
    )
    result = _apply_op(repo, "c3-prefixed-bare")
    assert result["exit_code"] == 0, result["report"]
    assert result["report"]["release_tag_cut"] == "v0.1.1"


def test_prefixed_quoted_config_refuses_before_any_directive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config='---\ntag_prefix: "agent-coordinator-"\n---\n',
        base_tags=("v0.1.0",),
        changelog_version="0.1.1",
    )
    result = _apply_op(repo, "c3-prefixed-quoted")
    assert result["exit_code"] == merge_apply.APPLY_EXIT_TRANSPORT_FAIL
    assert "must be unquoted" in result["report"]["error"]
    assert result["report"]["landed"] == []


def test_prefixed_cli_entry_without_tag_prefix_flag_cuts_in_the_declared_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json  # noqa: PLC0415

    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = _make_series_repo(
        tmp_path,
        config="---\ntag_prefix: agent-coordinator-\n---\n",
        base_tags=("v4.6.28", "agent-coordinator-v0.1.1"),
        changelog_version="0.1.2",
    )
    monkeypatch.chdir(repo)
    exit_code = merge_apply.main_apply(
        ["--session-id", "c3-prefixed-cli", "--decisions", json.dumps(_DECISIONS)]
    )
    report = json.loads(capsys.readouterr().out)
    assert exit_code == 0, report
    assert report["release_tag_cut"] == "agent-coordinator-v0.1.2"
