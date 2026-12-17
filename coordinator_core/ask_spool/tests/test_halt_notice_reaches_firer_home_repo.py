"""A halted run's notice lands in the run root and in the firing session's registered home repo."""

from __future__ import annotations

import json

from coordinator_core.ask_spool import notice
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, record_dir

SID = "sess-firer-1"
RUN = "run-1"


def _repo(path):
    (path / ".git").mkdir(parents=True)
    return path


def _stage_run(repo):
    d = record_dir(repo, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / RUN_STAGE_FILE).write_text(json.dumps({"stage": "minted", "session_id": SID}), encoding="utf-8")


def _register(monkeypatch, tmp_path, cwd):
    cfg = tmp_path / "cfg"
    (cfg / "sessions").mkdir(parents=True)
    (cfg / "sessions" / "1.json").write_text(
        json.dumps({"sessionId": SID, "pid": 1, "cwd": str(cwd)}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))


def _halt(a, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    _stage_run(a)
    assert wrd._halt_run(a, RUN, "abandoned_at_minted", "stuck at minted") is True


def test_registered_home_repo_gets_the_halt_notice_and_renders_it(tmp_path, monkeypatch):
    a = _repo(tmp_path / "a")
    b = _repo(tmp_path / "b")
    sub = b / "sub"
    sub.mkdir()
    _register(monkeypatch, tmp_path, sub)
    _halt(a, monkeypatch)
    assert notice.halt_notice_unread(str(a), SID, RUN)
    assert notice.halt_notice_unread(str(b), SID, RUN)
    assert RUN in notice.advisory_text(str(b), SID)


def test_no_registry_row_notifies_run_root_only(tmp_path, monkeypatch):
    a = _repo(tmp_path / "a")
    b = _repo(tmp_path / "b")
    cfg = tmp_path / "cfg"
    (cfg / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    assert notice.session_home_repo(SID) is None
    _halt(a, monkeypatch)
    assert notice.halt_notice_unread(str(a), SID, RUN)
    assert not notice.halt_notice_unread(str(b), SID, RUN)


def test_home_repo_equal_to_run_root_appends_once(tmp_path, monkeypatch):
    a = _repo(tmp_path / "a")
    _register(monkeypatch, tmp_path, a)
    _halt(a, monkeypatch)
    lines = open(notice.notice_path(str(a), SID), encoding="utf-8").read().splitlines()
    assert len(lines) == 1


def test_unresolvable_cwd_is_none(tmp_path, monkeypatch):
    _register(monkeypatch, tmp_path, "")
    assert notice.session_home_repo(SID) is None
