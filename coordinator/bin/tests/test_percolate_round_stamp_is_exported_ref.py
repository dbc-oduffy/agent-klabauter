"""A destination root's stamp must be an ancestor-or-equal of the sha the round exported; a stale
cached head that is not reachable from it is withheld and named, never stamped.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_stamp_is_exported_ref.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_stamp_exported_ref_under_test", "publish.py")


def _git(repo: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def _repo(path: Path, commits: int) -> "tuple[Path, list[str]]":
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    shas = []
    for i in range(commits):
        (path / "f.txt").write_text(f"{i}\n", encoding="utf-8")
        _git(path, "add", "f.txt")
        _git(path, "commit", "-q", "-m", f"c{i}")
        shas.append(_git(path, "rev-parse", "HEAD"))
    return path, shas


def _target(source_dir: Path):
    return SimpleNamespace(source_dir=source_dir)


def _refusal(source: Path, stamp: str, exported: str) -> str:
    top = str(Path(publish._resolve_show_toplevel(str(source))))
    return publish._stamp_outside_exported_refusal([_target(source)], stamp, {top: exported})


def test_stamp_equal_to_exported_sha_is_accepted(tmp_path):
    source, shas = _repo(tmp_path / "src", 2)
    assert _refusal(source, shas[1], shas[1]) == ""


def test_stamp_ancestor_of_exported_sha_is_accepted(tmp_path):
    source, shas = _repo(tmp_path / "src", 3)
    assert _refusal(source, shas[0], shas[2]) == ""


def test_stale_stamp_not_reachable_from_exported_ref_is_refused_and_named(tmp_path):
    source, shas = _repo(tmp_path / "src", 2)
    _git(source, "checkout", "-q", "-b", "side", shas[0])
    (source / "g.txt").write_text("side\n", encoding="utf-8")
    _git(source, "add", "g.txt")
    _git(source, "commit", "-q", "-m", "side")
    stale = _git(source, "rev-parse", "HEAD")
    refusal = _refusal(source, stale, shas[1])
    assert stale[:12] in refusal and shas[1][:12] in refusal and "ancestor-or-equal" in refusal


def test_stamp_that_is_no_commit_of_the_source_repo_is_refused(tmp_path):
    source, shas = _repo(tmp_path / "src", 1)
    assert "ancestor-or-equal" in _refusal(source, "ba98360bccd5" + "0" * 28, shas[0])


def test_exported_ref_falls_back_to_the_source_ref_pin(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 2)
    top = str(Path(publish._resolve_show_toplevel(str(source))))
    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {top: shas[1]})
    assert publish._stamp_outside_exported_refusal([_target(source)], shas[0], {}) == ""
    assert "ancestor-or-equal" in publish._stamp_outside_exported_refusal([_target(source)], "1" * 40, {})


def test_multi_source_root_accepts_a_stamp_reachable_in_any_source(tmp_path):
    engine, engine_shas = _repo(tmp_path / "engine", 1)
    foreign, foreign_shas = _repo(tmp_path / "foreign", 2)
    pins = {
        str(Path(publish._resolve_show_toplevel(str(engine)))): engine_shas[0],
        str(Path(publish._resolve_show_toplevel(str(foreign)))): foreign_shas[1],
    }
    targets = [_target(engine), _target(foreign)]
    assert publish._stamp_outside_exported_refusal(targets, foreign_shas[0], pins) == ""
    assert publish._stamp_outside_exported_refusal(targets, "1" * 40, pins) != ""


def test_nothing_pinned_refuses_the_stamp(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 1)
    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {})
    assert "no exported ref" in publish._stamp_outside_exported_refusal([_target(source)], shas[0], {})


def _top(source: Path) -> str:
    return str(Path(publish._resolve_show_toplevel(str(source))))


def test_stamp_head_is_rederived_from_the_exported_pin_not_the_cached_plan_head(tmp_path):
    source, shas = _repo(tmp_path / "src", 2)
    stale = "ba98360bccd5" + "0" * 28
    got = publish._exported_source_head([_target(source)], {_top(source): shas[1]}, stale)
    assert got == shas[1]
    assert publish._stamp_outside_exported_refusal([_target(source)], got, {_top(source): shas[1]}) == ""


def test_exported_head_resolves_a_short_pin_to_the_full_sha(tmp_path):
    source, shas = _repo(tmp_path / "src", 1)
    assert publish._exported_source_head([_target(source)], {_top(source): shas[0][:12]}, "") == shas[0]


def test_exported_head_falls_back_to_source_ref_pin_then_plan_head(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 2)
    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {_top(source): shas[0]})
    assert publish._exported_source_head([_target(source)], {}, shas[1]) == shas[0]
    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {})
    assert publish._exported_source_head([_target(source)], {}, shas[1]) == shas[1]


def test_multi_source_root_takes_the_non_engine_pin(tmp_path, monkeypatch):
    engine, engine_shas = _repo(tmp_path / "engine", 1)
    foreign, foreign_shas = _repo(tmp_path / "foreign", 2)
    monkeypatch.setattr(publish, "_engine_toplevel_key", lambda: _top(engine))
    pins = {_top(engine): engine_shas[0], _top(foreign): foreign_shas[1]}
    got = publish._exported_source_head([_target(engine), _target(foreign)], pins, "f" * 40)
    assert got == foreign_shas[1]


def test_root_stamp_decision_stamps_the_exported_sha_not_the_stale_plan_head(tmp_path):
    source, shas = _repo(tmp_path / "src", 2)
    stale = "ba98360bccd5" + "0" * 28
    head, carried, refusal = publish._root_stamp_decision(
        [_target(source)], {_top(source): shas[1]}, stale, True
    )
    assert (head, carried, refusal) == (shas[1], shas[1], "")


def test_root_stamp_decision_refuses_and_clears_a_stamp_outside_the_exported_ref(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 2)
    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {})
    stale = "ba98360bccd5" + "0" * 28
    head, carried, refusal = publish._root_stamp_decision([_target(source)], {}, stale, True)
    assert head == stale and carried == "" and "no exported ref" in refusal


def test_root_stamp_decision_skips_the_refusal_for_a_partly_published_root(tmp_path):
    source, shas = _repo(tmp_path / "src", 1)
    head, carried, refusal = publish._root_stamp_decision([_target(source)], {_top(source): shas[0]}, "", False)
    assert (head, carried, refusal) == (shas[0], shas[0], "")


def _origin(source: Path, bare: Path) -> None:
    git_setup.run(
        ["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _git(source, "remote", "add", "origin", str(bare))


def _union(plan_head: str, source: Path):
    return SimpleNamespace(plan=SimpleNamespace(head=plan_head, toplevel=Path(_top(source)), signature="sig"))


def test_push_publishes_the_exported_sha_not_the_cached_plan_head(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 2)
    bare = tmp_path / "origin.git"
    _origin(source, bare)
    monkeypatch.setattr(publish, "_REPO_ROOT", source)
    union = _union(shas[0], source)
    pins = {_top(source): shas[1]}

    def head_for(u):
        return publish._exported_source_head([_target(source)], pins, u.plan.head)

    assert publish._push_stamped_source_commits([union], head_for=head_for) is None
    refs = _git(source, "ls-remote", str(bare))
    assert f"refs/heads/publish/{shas[1]}" in refs
    assert f"refs/heads/publish/{shas[0]}" not in refs


def test_push_without_head_for_still_publishes_the_plan_head(tmp_path, monkeypatch):
    source, shas = _repo(tmp_path / "src", 2)
    bare = tmp_path / "origin.git"
    _origin(source, bare)
    monkeypatch.setattr(publish, "_REPO_ROOT", source)
    assert publish._push_stamped_source_commits([_union(shas[0], source)]) is None
    assert f"refs/heads/publish/{shas[0]}" in _git(source, "ls-remote", str(bare))


def test_shipped_head_is_the_exported_sha_and_equals_the_stamp_without_a_withheld_base(tmp_path):
    source, shas = _repo(tmp_path / "src", 2)
    head, carried, refusal = publish._root_stamp_decision(
        [_target(source)], {_top(source): shas[1]}, shas[0], True
    )
    assert refusal == ""
    assert head == shas[1] == carried


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
