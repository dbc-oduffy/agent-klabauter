"""CLI tests: check-doctrine-citations.py skips commit-pinned GitHub blob URLs only."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_CLI = Path(__file__).resolve().parents[1] / "check-doctrine-citations.py"
_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def _isolate_git_env(monkeypatch):
    """Inherited GIT_* repo selectors (hook/commit context) would aim the fixture repos' git calls at the real repo."""
    for key in list(os.environ):
        if key.startswith("GIT_") and key not in {"GIT_EDITOR", "GIT_TERMINAL_PROMPT"}:
            monkeypatch.delenv(key, raising=False)


def _run(tmp_path: Path, text: str, present: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    tree = tmp_path / "tree"
    (tree / "docs" / "wiki").mkdir(parents=True)
    for name in present:
        (tree / "docs" / "wiki" / name).write_text("# present\n", encoding="utf-8")
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.md").write_text(text, encoding="utf-8")
    env = dict(os.environ)
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        env[key] = "4"
    return subprocess.run(
        [sys.executable, str(_CLI), "--corpus", str(corpus), "--no-default-trees", "--tree", f"agent-klabauter={tree}"],
        capture_output=True,
        text=True,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_pinned_blob_link_is_skipped(tmp_path: Path):
    result = _run(tmp_path, f"See https://github.com/o/r/blob/{_SHA}/docs/wiki/missing.md for it.\n")
    assert result.returncode == 0, result.stderr
    assert "missing.md" not in result.stderr


def test_branch_name_blob_link_is_not_exempted(tmp_path: Path):
    result = _run(tmp_path, "See https://github.com/o/r/blob/main/docs/wiki/missing.md for it.\n")
    assert result.returncode == 1
    assert "docs/wiki/missing.md" in result.stderr


def test_local_citation_is_still_checked(tmp_path: Path):
    result = _run(tmp_path, "See docs/wiki/missing.md for it.\n")
    assert result.returncode == 1
    assert "docs/wiki/missing.md" in result.stderr


def test_same_line_pinned_url_skipped_and_bare_citation_checked(tmp_path: Path):
    line = f"See https://github.com/o/r/blob/{_SHA}/docs/wiki/other.md and docs/wiki/missing.md here.\n"
    result = _run(tmp_path, line)
    assert result.returncode == 1
    assert "docs/wiki/missing.md" in result.stderr
    assert "other.md" not in result.stderr


def test_same_line_pinned_url_skipped_and_unanchored_bare_citation_refused(tmp_path: Path):
    line = f"See https://github.com/o/r/blob/{_SHA}/docs/wiki/other.md and docs/wiki/present.md here.\n"
    result = _run(tmp_path, line, present=("present.md",))
    assert result.returncode == 1
    assert "unanchored citation 'docs/wiki/present.md'" in result.stderr
    assert "resolves in: agent-klabauter" in result.stderr
    assert "other.md" not in result.stderr


def _load_module():
    spec = importlib.util.spec_from_file_location("_cdc_under_test", _CLI)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def _git_repo_with_ignored_dir(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scratch").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    (repo / "scratch" / "ignored.md").write_text("docs/wiki/x.md\n", encoding="utf-8")
    (repo / "docs" / "kept.md").write_text("docs/wiki/x.md\n", encoding="utf-8")
    git_setup.run(
        ["git", "init", "-q", str(repo)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return repo


def test_prune_ignored_skips_git_ignored_directory(tmp_path: Path):
    repo = _git_repo_with_ignored_dir(tmp_path)
    module = _load_module()
    names = sorted(os.path.basename(p) for p in module._iter_corpus_files([str(repo)], prune_ignored=True))
    assert names == ["kept.md"]


def test_without_prune_ignored_directory_is_still_scanned(tmp_path: Path):
    repo = _git_repo_with_ignored_dir(tmp_path)
    module = _load_module()
    names = sorted(os.path.basename(p) for p in module._iter_corpus_files([str(repo)]))
    assert names == ["ignored.md", "kept.md"]


def test_prune_ignored_outside_a_work_tree_scans_everything(tmp_path: Path):
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.md").write_text("x\n", encoding="utf-8")
    module = _load_module()
    names = [os.path.basename(p) for p in module._iter_corpus_files([str(tmp_path / "plain")], prune_ignored=True)]
    assert names == ["a.md"]


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _main_in_repo(module, repo: Path, tmp_path: Path, capsys, monkeypatch, *extra: str) -> tuple[int, str]:
    tree = tmp_path / "tree"
    (tree / "docs" / "wiki").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "_REPO_ROOT", str(repo))
    capsys.readouterr()
    code = module.main(["x", "--no-default-trees", "--tree", f"agent-klabauter={tree}", *extra])
    return code, capsys.readouterr().err


def _repo_with_committed_and_changed(tmp_path: Path) -> Path:
    repo = _git_repo_with_ignored_dir(tmp_path)
    (repo / "docs" / "committed.md").write_text("docs/wiki/committed-cite.md\n", encoding="utf-8")
    (repo / "scratch" / "ignored.md").unlink()
    (repo / "docs" / "kept.md").unlink()
    (repo / "scratch" / "ignored.md").write_text("docs/wiki/ignored-cite.md\n", encoding="utf-8")
    (repo / "docs" / "kept.md").write_text("docs/wiki/kept-cite.md\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "docs/committed.md", "docs/kept.md")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "docs" / "kept.md").write_text("docs/wiki/kept-edited.md\n", encoding="utf-8")
    (repo / "docs" / "fresh.md").write_text("docs/wiki/fresh-cite.md\n", encoding="utf-8")
    (repo / "docs" / "note.txt").write_text("docs/wiki/txt-cite.md\n", encoding="utf-8")
    return repo


def test_default_scans_only_modified_and_untracked_non_ignored(tmp_path: Path, capsys, monkeypatch):
    repo = _repo_with_committed_and_changed(tmp_path)
    module = _load_module()
    code, err = _main_in_repo(module, repo, tmp_path, capsys, monkeypatch)
    assert code == 1
    assert "kept-edited.md" in err
    assert "fresh-cite.md" in err
    assert "committed-cite.md" not in err
    assert "ignored-cite.md" not in err
    assert "txt-cite.md" not in err


def test_all_sweeps_tracked_files_and_prunes_ignored_dir(tmp_path: Path, capsys, monkeypatch):
    repo = _repo_with_committed_and_changed(tmp_path)
    module = _load_module()
    code, err = _main_in_repo(module, repo, tmp_path, capsys, monkeypatch, "--all")
    assert code == 1
    assert "committed-cite.md" in err
    assert "kept-edited.md" in err
    assert "ignored-cite.md" not in err


def test_explicit_corpus_is_unchanged_and_never_pruned(tmp_path: Path, capsys, monkeypatch):
    repo = _repo_with_committed_and_changed(tmp_path)
    module = _load_module()
    code, err = _main_in_repo(module, repo, tmp_path, capsys, monkeypatch, "--corpus", str(repo))
    assert code == 1
    assert "committed-cite.md" in err
    assert "ignored-cite.md" in err
    assert "fresh-cite.md" in err


def test_all_with_corpus_is_refused(tmp_path: Path, capsys, monkeypatch):
    repo = _repo_with_committed_and_changed(tmp_path)
    module = _load_module()
    code, err = _main_in_repo(module, repo, tmp_path, capsys, monkeypatch, "--all", "--corpus", str(repo))
    assert code == 2
    assert "mutually exclusive" in err


def test_default_outside_a_work_tree_refuses_instead_of_reporting_clean(tmp_path: Path, capsys, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.md").write_text("docs/wiki/x.md\n", encoding="utf-8")
    module = _load_module()
    code, err = _main_in_repo(module, plain, tmp_path, capsys, monkeypatch)
    assert code == 2
    assert "nothing was scanned" in err


def test_changed_set_skips_nested_test_fixture_dirs(tmp_path: Path, capsys, monkeypatch):
    repo = _git_repo_with_ignored_dir(tmp_path)
    nested = repo / "tests" / "fixtures" / "deep"
    nested.mkdir(parents=True)
    (nested / "f.md").write_text("docs/wiki/fixture-cite.md\n", encoding="utf-8")
    module = _load_module()
    assert [p for p in module._changed_corpus_files(str(repo)) if "fixtures" in p] == []


def test_prune_ignored_still_scans_force_added_file_under_ignored_dir(tmp_path: Path):
    repo = _git_repo_with_ignored_dir(tmp_path)
    git = ["git", "-C", str(repo)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([*git, "add", "-f", "scratch/ignored.md"], check=True, creationflags=flags)
    module = _load_module()
    names = sorted(os.path.basename(p) for p in module._iter_corpus_files([str(repo)], prune_ignored=True))
    assert "ignored.md" in names


def test_isfile_cache_is_cleared_by_public_resolvers(tmp_path: Path):
    module = _load_module()
    target = tmp_path / "docs" / "wiki" / "late.md"
    target.parent.mkdir(parents=True)
    probe = str(target)
    assert module._isfile(probe) is False
    target.write_text("x\n", encoding="utf-8")
    module.find_unanchored([], {})
    assert module._isfile(probe) is True


def test_changed_set_from_a_subdirectory_root_finds_files_and_excludes_outside(tmp_path: Path):
    repo = _repo_with_committed_and_changed(tmp_path)
    (repo / "other").mkdir()
    (repo / "other" / "outside.md").write_text("x\n", encoding="utf-8")
    module = _load_module()
    found = module._changed_corpus_files(str(repo / "docs"))
    names = sorted(os.path.basename(p) for p in found)
    assert names == ["fresh.md", "kept.md"]
