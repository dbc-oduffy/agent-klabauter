"""The batched peer-ownership query names every run a per-path query names, and answers each path once per scope."""

from __future__ import annotations

import pytest

from coordinator_core.git import call_io_scope, checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_kept, co_tenant_owner, halted_withheld_index

WAITER = "warp-waiter-20261223T000000-aaaaaa"
ASKED = [f"pkg/mod_{i}.py" for i in range(20)]
UNRELATED = 60


def _rid(tag: str) -> str:
    return f"warp-{tag}-20261223T000000-bbbbbb"


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    (tmp_path / "state" / "warp").mkdir(parents=True)
    (tmp_path / "pkg").mkdir()
    halted_withheld_index.rebuild(tmp_path)
    for i in range(UNRELATED):
        halted_withheld_index.add_run(tmp_path, _rid(f"other{i}"), [f"elsewhere/f{i}.py"], declared=["elsewhere"])
    halted_withheld_index.add_run(tmp_path, _rid("exact"), [ASKED[0]])
    halted_withheld_index.add_run(tmp_path, _rid("parent"), ["pkg"])
    halted_withheld_index.add_run(tmp_path, _rid("kept"), [ASKED[1]], declared=["pkg"])
    halted_withheld_index.add_run(tmp_path, _rid("declaredonly"), [], declared=[ASKED[2]])
    halted_withheld_index.add_run(tmp_path, _rid("unreadable"), [ASKED[3]])
    (tmp_path / halted_withheld_index.INDEX_DIR / f"{_rid('unreadable')}.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(
        co_tenant_kept, "kept_paths",
        lambda root, rid: frozenset({ASKED[1]}) if rid == _rid("kept") else frozenset(),
    )
    return tmp_path


def test_each_way_a_halted_run_can_name_a_path(repo):
    named = co_tenant_owner.peer_hunk_runs_many(repo, [*ASKED, "pkg"], exclude_run_id=WAITER)

    assert _rid("exact") in named[ASKED[0]]
    assert _rid("kept") in named[ASKED[1]]
    assert all(_rid("parent") in named[p] for p in ASKED)
    assert _rid("declaredonly") not in named[ASKED[2]]
    assert _rid("unreadable") not in named[ASKED[3]]
    assert _rid("exact") in named["pkg"]


def test_a_run_that_keeps_a_file_its_index_paths_omit_is_named_in_a_large_index(repo, monkeypatch):
    keeper = _rid("keeper")
    for i in range(300):
        halted_withheld_index.add_run(repo, _rid(f"more{i}"), [f"elsewhere/g{i}.py"])
    halted_withheld_index.add_run(repo, keeper, [], declared=[ASKED[4]])
    monkeypatch.setattr(
        co_tenant_kept, "kept_paths", lambda root, rid: frozenset({ASKED[4]}) if rid == keeper else frozenset(),
    )

    assert keeper in co_tenant_owner.peer_hunk_runs(repo, ASKED[4], exclude_run_id=WAITER)


def test_a_scope_answers_each_path_once_and_as_unscoped(repo, monkeypatch):
    asked = [*ASKED, "pkg", "."]
    plain = co_tenant_owner.peer_hunk_runs_many(repo, asked, exclude_run_id=WAITER)
    with call_io_scope.call_io_scope():
        batched = co_tenant_owner.peer_hunk_runs_many(repo, asked, exclude_run_id=WAITER)
        monkeypatch.setattr(co_tenant_owner._PeerState, "halted_naming", lambda *_a: pytest.fail("asked again"))
        single = {p: co_tenant_owner.peer_hunk_runs(repo, p, exclude_run_id=WAITER) for p in asked}

    assert batched == plain == single


def test_a_peer_read_that_raises_is_not_remembered_as_no_peer(repo, monkeypatch):
    with call_io_scope.call_io_scope():
        with monkeypatch.context() as m:
            m.setattr(co_tenant_owner._PeerState, "halted_naming", lambda *_a: (_ for _ in ()).throw(OSError("x")))
            with pytest.raises(OSError):
                co_tenant_owner.peer_hunk_runs_many(repo, ASKED, exclude_run_id=WAITER)
        after = co_tenant_owner.peer_hunk_runs(repo, ASKED[0], exclude_run_id=WAITER)

    assert _rid("exact") in after


def test_a_path_set_names_equal_containing_and_contained_paths_only():
    held = co_tenant_owner._PathSet(["pkg/a/b.py", "docs"])
    for path in ("pkg/a/b.py", "pkg/a", "pkg", ".", "docs/x.md", "docs"):
        assert held.names(path), path
    for path in ("pkg/a/b", "kg/a", "a/b.py", "pkg/a/b.py.bak", "doc"):
        assert not held.names(path), path
    assert not co_tenant_owner._PathSet([]).names(".")


def test_a_relative_import_is_judged_without_the_module_name_in_the_text():
    judge = lambda source: checkpoint_hunks.uses_new_definition(source, "pkg", {"fresh"}, {}, package="pkg")  # noqa: E731

    assert judge("from . import fresh\nfresh()\n")
    assert judge("import json\n") is None


def _consumer_repo(root):
    import subprocess

    def git(*args):
        git_setup.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
            cwd=str(root), capture_output=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    (root / "pkg").mkdir(parents=True)
    git("init", "-q")
    for name in ("prod", "middle", "outer", "plain", "bad"):
        (root / "pkg" / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    (root / "pkg/prod.py").write_text("def fresh():\n    pass\n", encoding="utf-8")
    (root / "pkg/middle.py").write_text("from pkg.prod import fresh\n\ndef newer():\n    pass\n", encoding="utf-8")
    (root / "pkg/outer.py").write_text("from pkg.middle import newer\n", encoding="utf-8")
    (root / "pkg/plain.py").write_text("x = 2\n", encoding="utf-8")


def test_consumers_answer_the_same_scoped_across_passes(tmp_path):
    _consumer_repo(tmp_path)
    paths = ["pkg/middle.py", "pkg/outer.py", "pkg/plain.py"]
    ask = lambda withheld: checkpoint_hunks.consumers_of_withheld_definitions(tmp_path, paths, withheld)  # noqa: E731

    def both() -> list:
        return [ask(["pkg/prod.py"]), ask(["pkg/bad.py"])]

    (tmp_path / "pkg/bad.py").write_text("def (\n", encoding="utf-8")
    (tmp_path / "pkg/plain.py").write_text("import pkg.bad\n", encoding="utf-8")
    plain = both()
    with call_io_scope.call_io_scope():
        assert both() == plain
        assert both() == plain
        (tmp_path / "pkg/plain.py").write_text("from pkg import prod\nprod.fresh()\n", encoding="utf-8")
        rewritten = ask(["pkg/prod.py"])

    assert set(plain[0]) == {"pkg/middle.py", "pkg/outer.py"}
    assert set(plain[1]) == {"pkg/plain.py"}
    assert set(rewritten) == {"pkg/middle.py", "pkg/outer.py", "pkg/plain.py"}
