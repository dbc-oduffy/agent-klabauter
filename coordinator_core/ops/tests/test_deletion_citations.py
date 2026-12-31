import subprocess

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops import deletion_citations as mod


def _git(repo, *args):
    git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _repo(tmp_path, files, *, track=True):
    _git(tmp_path, "init", "-q")
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if track:
            _git(tmp_path, "add", "-f", rel)
    return tmp_path


@pytest.mark.parametrize(
    "line, entry",
    [
        ('open("scratch/likeness/m.task")', "scratch/likeness"),
        (r'p = "scratch\likeness"', "scratch/likeness"),
        (r'p = "scratch\\likeness\\m"', "scratch/likeness"),
        ('p = root / "scratch" / "likeness"', "scratch/likeness"),
        ('p = Path("scratch") / "likeness"', "scratch/likeness"),
        ("p = join(root, 'scratch', 'likeness')", "scratch/likeness"),
        ('p = join(r, "state", "scratch", "likeness")', "state/scratch/likeness"),
        ('p = "state/scratch/likeness/a"', "state/scratch/likeness"),
        ('p = "scratch/warp/run-7/briefs/C1.md"', "scratch/warp/run-7"),
        ("# see scratch/Likeness.", "scratch/likeness"),
    ],
)
def test_each_recognised_form(tmp_path, line, entry):
    repo = _repo(tmp_path, {"tools/run.py": f"x = 1\n{line}\n"})
    result = mod.tracked_scratch_citations(repo)
    assert result.error is None
    assert result.by_entry == {entry: ["tools/run.py:2"]}


def test_a_prefix_of_another_name_does_not_match(tmp_path):
    repo = _repo(tmp_path, {"a.py": "'scratch/likeness'\n"})
    by_entry = mod.tracked_scratch_citations(repo).by_entry
    assert "scratch/like" not in by_entry
    assert list(by_entry) == ["scratch/likeness"]


def test_untracked_excluded_and_unlisted_files_are_ignored(tmp_path):
    repo = _repo(
        tmp_path,
        {"docs/a.py": "'scratch/a'", "state/b.py": "'scratch/b'", "scratch/c.py": "'scratch/c'",
         "archive/d.py": "'scratch/d'", "e.json": '"scratch/e"'},
    )
    (repo / "untracked.py").write_text("'scratch/u'", encoding="utf-8")
    assert mod.tracked_scratch_citations(repo) == mod.Citations({}, None)


def test_at_most_five_citations_per_entry(tmp_path):
    repo = _repo(tmp_path, {"a.py": "'scratch/x'\n" * 8 + "'scratch/y' 'scratch/y'\n"})
    by_entry = mod.tracked_scratch_citations(repo).by_entry
    assert by_entry["scratch/x"] == [f"a.py:{n}" for n in range(1, 6)]
    assert by_entry["scratch/y"] == ["a.py:9"]


def test_no_match(tmp_path):
    repo = _repo(tmp_path, {"a.py": "print('hello')\n"})
    assert mod.tracked_scratch_citations(repo) == mod.Citations({}, None)


def _count_calls(monkeypatch, result=None):
    calls = []
    real = mod.run_git

    def spy(args, **kwargs):
        calls.append(args)
        return result if result is not None else real(args, **kwargs)

    monkeypatch.setattr(mod, "run_git", spy)
    return calls


def test_exactly_one_spawn_per_call(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"a.py": "'scratch/x' 'scratch/y'\n", "b.py": "'scratch/x'\n"})
    calls = _count_calls(monkeypatch)
    mod.tracked_scratch_citations(repo)
    assert len(calls) == 1


def test_a_non_git_folder_spawns_nothing(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("'scratch/x'", encoding="utf-8")
    calls = _count_calls(monkeypatch)
    assert mod.tracked_scratch_citations(tmp_path) == mod.Citations({}, None)
    assert calls == []


def test_a_broken_repo_reports_the_git_failure(tmp_path):
    (tmp_path / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
    result = mod.tracked_scratch_citations(tmp_path)
    assert result.by_entry == {}
    assert result.error and result.error.startswith("git grep exit ")


def test_a_timeout_is_reported(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"a.py": "'scratch/x'\n"})
    _count_calls(monkeypatch, GitResult(returncode=-1, stdout="", stderr="", timed_out=True))
    assert mod.tracked_scratch_citations(repo).error == "git grep timed out"
