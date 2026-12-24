"""dirt_aside: attribute blocking tracked dirt, record it as blob+diff, restore it."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import dirt_aside
from coordinator_core.testing import git_setup
from coordinator_core.session import claim_index, scope, touch_record

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PLAN = "plan.md"


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _commit(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(["add", "--", name], repo)
    _git(["commit", "-q", "-m", msg], repo)
    return _git(["rev-parse", "HEAD"], repo).strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@t.example"], root)
    _git(["config", "user.name", "t"], root)
    return root


def _history(repo: Path, base_text="a\nb\nc\n", upstream_text="a\nb\nc\nupstream\n"):
    old = _commit(repo, _PLAN, base_text, "base")
    new = _commit(repo, _PLAN, upstream_text, "upstream")
    _git(["checkout", "-q", old], repo)
    return old, new


def _claims(monkeypatch, claimants, live=(), contest=None, kinds=None):
    def lookup(paths, sessions_dir=None, cwd=None):
        out = claim_index._LookupResult((p, list(claimants.get(p, []))) for p in paths)
        out.recorded_kind = kinds or {}
        return out

    monkeypatch.setattr(claim_index, "lookup", lookup)
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(scope, "contested_by_live_peers", lambda paths, sid, cwd=None: contest)


def test_blocking_dirty_paths_needs_changed_and_dirty(repo):
    old, new = _history(repo)
    (repo / "other.txt").write_text("x\n", encoding="utf-8")
    assert dirt_aside.blocking_dirty_paths(repo, old, new) == []
    (repo / _PLAN).write_text("a\nedited\nc\n", encoding="utf-8")
    assert dirt_aside.blocking_dirty_paths(repo, old, new) == [_PLAN]


def test_attribute_dead_holder(repo, monkeypatch):
    _claims(monkeypatch, {_PLAN: ["s-dead"]}, contest={})
    got = dirt_aside.attribute(repo, [_PLAN])
    assert got[_PLAN] == {"holders": ["s-dead"], "dead": True}


def test_attribute_live_holder_is_not_dead(repo, monkeypatch):
    _claims(monkeypatch, {_PLAN: ["s-dead", "s-live"]}, live={"s-live"}, contest={})
    got = dirt_aside.attribute(repo, [_PLAN])
    assert got[_PLAN] == {"holders": ["s-live"], "dead": False}


def test_attribute_live_engine_run_contest_is_not_dead(repo, monkeypatch):
    _claims(monkeypatch, {_PLAN: ["s-dead"]}, contest={_PLAN: ["run-1"]})
    got = dirt_aside.attribute(repo, [_PLAN])
    assert got[_PLAN]["dead"] is False
    assert "run-1" in got[_PLAN]["holders"]


def test_attribute_unattributed_and_read_only_are_not_dead(repo, monkeypatch):
    _claims(
        monkeypatch,
        {_PLAN: ["s-reader"]},
        contest={},
        kinds={_PLAN: {"s-reader": touch_record.KIND_READ}},
    )
    got = dirt_aside.attribute(repo, [_PLAN, "nobody.md"])
    assert got[_PLAN] == {"holders": ["unattributed"], "dead": False}
    assert got["nobody.md"] == {"holders": ["unattributed"], "dead": False}


def test_attribute_none_contest_fails_closed(repo, monkeypatch):
    _claims(monkeypatch, {_PLAN: ["s-dead"]}, contest=None)
    assert dirt_aside.attribute(repo, [_PLAN])[_PLAN]["dead"] is False


def test_attribute_unanswerable_and_exception_fail_closed(repo, monkeypatch):
    _claims(monkeypatch, {_PLAN: [claim_index.UNANSWERABLE]}, contest={})
    assert dirt_aside.attribute(repo, [_PLAN])[_PLAN] == {"holders": ["unattributed"], "dead": False}

    def boom(*a, **k):
        raise OSError("sink unreadable")

    monkeypatch.setattr(claim_index, "lookup", boom)
    assert dirt_aside.attribute(repo, [_PLAN])[_PLAN] == {"holders": ["unattributed"], "dead": False}


def test_set_aside_writes_record_before_restoring(repo, monkeypatch):
    old, _new = _history(repo)
    (repo / _PLAN).write_text("a\nedited\nc\n", encoding="utf-8")
    edit_blob = _git(["hash-object", _PLAN], repo).strip()

    seen = {}
    real = dirt_aside.git_native._git

    def spy(args, **kw):
        if args and args[0] == "restore":
            seen["records_at_restore"] = dirt_aside.list_records(repo)
        return real(args, **kw)

    monkeypatch.setattr(dirt_aside.git_native, "_git", spy)
    rid = dirt_aside.set_aside(repo, [_PLAN], old, {_PLAN: ["s-dead"]})

    assert [r["record_id"] for r in seen["records_at_restore"]] == [rid]
    assert (repo / _PLAN).read_text(encoding="utf-8") == "a\nb\nc\n"
    assert _git(["status", "--porcelain"], repo) == ""
    rec = json.loads(
        (repo / ".git" / "coordinator" / "dirt-aside" / rid / "record.json").read_text(encoding="utf-8")
    )
    assert rec["paths"][_PLAN] == {"blob": edit_blob, "holders": ["s-dead"]}
    assert "+edited" in rec["diff"]
    assert _git(["cat-file", "-p", edit_blob], repo) == "a\nedited\nc\n"


def test_failed_record_write_changes_no_path(repo, monkeypatch):
    old, _new = _history(repo)
    (repo / _PLAN).write_text("a\nedited\nc\n", encoding="utf-8")

    def refuse(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(dirt_aside, "_write_record", refuse)
    with pytest.raises(OSError):
        dirt_aside.set_aside(repo, [_PLAN], old)
    assert (repo / _PLAN).read_text(encoding="utf-8") == "a\nedited\nc\n"


def test_restore_clean_returns_edit_as_unstaged_dirt(repo):
    old, new = _history(repo, upstream_text="a\nb\nc\nupstream\n")
    (repo / _PLAN).write_text("EDIT\nb\nc\n", encoding="utf-8")
    rid = dirt_aside.set_aside(repo, [_PLAN], old)
    _git(["checkout", "-q", new], repo)

    result = dirt_aside.restore(repo, rid)

    assert result == {"restored": [_PLAN], "conflicted": []}
    assert (repo / _PLAN).read_text(encoding="utf-8") == "EDIT\nb\nc\nupstream\n"
    assert _git(["status", "--porcelain"], repo).startswith(" M")
    assert dirt_aside.list_records(repo)[0]["restored"] is True


def test_restore_conflict_keeps_record_and_lists_path(repo):
    old, new = _history(repo, upstream_text="UP\nb\nc\n")
    (repo / _PLAN).write_text("EDIT\nb\nc\n", encoding="utf-8")
    rid = dirt_aside.set_aside(repo, [_PLAN], old)
    _git(["checkout", "-q", new], repo)

    result = dirt_aside.restore(repo, rid)

    assert result == {"restored": [], "conflicted": [_PLAN]}
    assert (repo / _PLAN).read_text(encoding="utf-8") == "UP\nb\nc\n"
    assert _git(["status", "--porcelain"], repo) == ""
    records = dirt_aside.list_records(repo)
    assert [r["record_id"] for r in records] == [rid]
    assert records[0]["restored"] is False
    assert "diff" not in records[0]


def test_list_records_empty_without_any(repo):
    _history(repo)
    assert dirt_aside.list_records(repo) == []
