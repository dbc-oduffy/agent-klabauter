"""untrack_rows: untrack-row paths, ls-files evidence refusal, Untracks trailers."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import untrack_rows
from coordinator_core.testing import git_setup

PLAN = (
    "## Tasks\n\n```yaml plan-tasks\n"
    "- id: C1\n  title: t\n  disposition: open\n  acceptance: \"untracked: gone\"\n  body: |\n    b\n"
    "- id: C2\n  title: u\n  disposition: open\n  acceptance: \"b.py differs\"\n  body: |\n    b\n```\n"
)


def _chunks():
    return [SimpleNamespace(id="C1", paths=("a.py", "sub\\x.py")), SimpleNamespace(id="C2", paths=("b.py",))]


def _git(root, *args):
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("a\n")
    (tmp_path / "b.py").write_text("b\n")
    _git(tmp_path, "add", "a.py", "b.py")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def test_row_ids_and_declared_paths_cover_only_asking_rows():
    assert untrack_rows.untrack_row_ids(PLAN) == {"C1"}
    assert untrack_rows.untrack_row_ids(None) == set()
    assert untrack_rows.untrack_row_declared(PLAN, _chunks()) == ["a.py", "sub/x.py"]
    assert untrack_rows.untrack_row_declared(None, _chunks()) == []


def test_unreadable_spine_is_none_for_declared_and_paths(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    def boom(text):
        raise ValueError("garbled")

    monkeypatch.setattr(rl, "_spine_rows", boom)
    assert untrack_rows.untrack_row_declared(PLAN, _chunks()) is None
    assert untrack_rows.untrack_row_paths(repo, PLAN, _chunks()) is None
    assert untrack_rows.untrack_row_ids(PLAN) == set()


def test_row_paths_keep_only_files_on_disk_and_tracked_at_head(repo):
    assert untrack_rows.untrack_row_paths(repo, PLAN, _chunks()) == ["a.py"]
    assert untrack_rows.untrack_row_paths(repo, None, _chunks()) == []


def test_evidence_refusal_names_listed_and_missing_paths_and_passes_when_clean(repo):
    assert untrack_rows.untrack_evidence_refusal(repo, []) == "untrack row declares no paths"
    refusal = untrack_rows.untrack_evidence_refusal(repo, ["a.py"])
    assert refusal is not None and "still in the index: a.py" in refusal
    _git(repo, "rm", "--cached", "-q", "a.py")
    assert untrack_rows.untrack_evidence_refusal(repo, ["a.py"]) is None
    (repo / "a.py").unlink()
    missing = untrack_rows.untrack_evidence_refusal(repo, ["a.py"])
    assert missing is not None and "not a file on disk: a.py" in missing


def test_evidence_refusal_reports_a_git_failure(tmp_path):
    out = untrack_rows.untrack_evidence_refusal(tmp_path, ["a.py"])
    assert out is not None and "git ls-files failed" in out


@pytest.mark.parametrize("path", ["plain/a.py", 'q"uote.py', "tab\tname.py", "naïve.py", " lead.py", "new\nline.py"])
def test_trailers_round_trip(path):
    lines = untrack_rows.untrack_trailers([path, "other.py"])
    assert len(lines) == 2 and all("\n" not in ln for ln in lines)
    assert untrack_rows.parse_untrack_trailers("subject\n\n" + "\n".join(lines)) == [path, "other.py"]


def test_plain_path_is_not_quoted_and_the_prose_paragraph_is_not_a_trailer():
    assert untrack_rows.untrack_trailers(["a/b.py"]) == ["Untracks: a/b.py"]
    assert untrack_rows.parse_untrack_trailers("Untracks (removed from the index): a.py") == []
