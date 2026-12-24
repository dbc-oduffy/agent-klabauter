"""The scratch-.py shape is judged below the enclosing repo root."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.hooks import nudge_em_code_dispatch as hook


def _repo(base):
    repo = base / "repo"
    (repo / ".git").mkdir(parents=True)
    return repo


def test_nested_git_probe_repo_under_scratch_is_not_scratch_py(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "scratch" / "fam-1a")
    target = str(repo / "src" / "x.py")
    assert not hook._is_scratch_py(target)


def test_repo_scratch_py_is_denied_shape(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "scratch" / "fam-1a")
    assert hook._is_scratch_py(str(repo / "scratch" / "probe.py"))
    assert hook._is_scratch_py(str(repo / "src" / "scratch" / "probe.py"))


def test_no_repo_falls_back_to_absolute_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # tmp_path may itself sit under a repo or a `scratch/` dir (--basetemp), so the paths are fixed ones.
    monkeypatch.setattr(hook, "_enclosing_repo_root", lambda abs_path: None)
    base = Path(Path.cwd().anchor) / "no-repo"
    assert hook._is_scratch_py(str(base / "scratch" / "probe.py"))
    assert not hook._is_scratch_py(str(base / "other" / "probe.py"))


def test_non_py_is_not_scratch_py(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert not hook._is_scratch_py(str(repo / "scratch" / "probe.txt"))
