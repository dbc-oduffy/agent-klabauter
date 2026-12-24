
from __future__ import annotations

from coordinator_core.session_hub_path import HUB_NAME
from coordinator_core.testing import git_setup

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import sweep_boot
from coordinator_core.ops import deletion_log
from coordinator_core.ops.session import reap
from coordinator_core.session import core, liveness as session_liveness
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _make_archive_entry(archive_root: Path, name: str, *, age_seconds: float) -> Path:
    entry = archive_root / name
    entry.mkdir(parents=True)
    (entry / "touched.txt").write_text("x", encoding="utf-8")
    stamp = time.time() - age_seconds
    import os

    os.utime(entry, (stamp, stamp))
    return entry


def test_prunes_entries_older_than_retention_window(tmp_path):
    sessions_dir = tmp_path / HUB_NAME
    archive_root = sessions_dir / ".archive"
    archive_root.mkdir(parents=True)

    old_entry = _make_archive_entry(
        archive_root, "_agents-old-20260101",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )
    fresh_entry = _make_archive_entry(
        archive_root, "_agents-fresh-20260814",
        age_seconds=3600,
    )

    pruned, failed = reap._prune_stale_agent_archive(sessions_dir)

    assert pruned == ["_agents-old-20260101"]
    assert failed == []
    assert not old_entry.exists()
    assert fresh_entry.exists()


def test_never_touches_non_agents_archive_entries(tmp_path):
    sessions_dir = tmp_path / HUB_NAME
    archive_root = sessions_dir / ".archive"
    archive_root.mkdir(parents=True)

    session_entry = _make_archive_entry(
        archive_root, "sess-abc-2026-01-01",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )

    pruned, failed = reap._prune_stale_agent_archive(sessions_dir)

    assert pruned == []
    assert failed == []
    assert session_entry.exists()


def test_session_archive_pruned_after_its_own_window(tmp_path):
    sessions_dir = tmp_path / HUB_NAME
    archive_root = sessions_dir / ".archive"
    archive_root.mkdir(parents=True)

    old = _make_archive_entry(
        archive_root, "sess-old-2026-01-01",
        age_seconds=reap._SESSION_ARCHIVE_RETENTION_SECONDS + 3600,
    )
    mid = _make_archive_entry(
        archive_root, "sess-mid-2026-08-01",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )
    agent = _make_archive_entry(
        archive_root, "_agents-x-2026-01-01",
        age_seconds=reap._SESSION_ARCHIVE_RETENTION_SECONDS + 3600,
    )

    pruned, failed = reap._prune_stale_session_archive(sessions_dir)

    assert pruned == ["sess-old-2026-01-01"]
    assert failed == []
    assert not old.exists()
    assert mid.exists()
    assert agent.exists()


def test_missing_archive_dir_is_a_noop(tmp_path):
    sessions_dir = tmp_path / HUB_NAME
    sessions_dir.mkdir(parents=True)

    pruned, failed = reap._prune_stale_agent_archive(sessions_dir)

    assert pruned == []
    assert failed == []


def test_stat_failure_is_fail_open_skip_not_raise(tmp_path, monkeypatch):
    sessions_dir = tmp_path / HUB_NAME
    archive_root = sessions_dir / ".archive"
    archive_root.mkdir(parents=True)

    entry = _make_archive_entry(
        archive_root, "_agents-broken-20260101",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )

    real_stat = Path.stat

    def _boom_stat(self, *args, **kwargs):
        if self.name == "_agents-broken-20260101":
            raise OSError("simulated stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _boom_stat)

    pruned, failed = reap._prune_stale_agent_archive(sessions_dir)

    monkeypatch.undo()

    assert pruned == []
    assert len(failed) == 1
    assert failed[0]["id"] == "_agents-broken-20260101"
    assert entry.exists()


def test_rmtree_failure_is_fail_open_skip_not_raise(tmp_path, monkeypatch):
    sessions_dir = tmp_path / HUB_NAME
    archive_root = sessions_dir / ".archive"
    archive_root.mkdir(parents=True)

    broken_entry = _make_archive_entry(
        archive_root, "_agents-rmbroken-20260101",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )
    ok_entry = _make_archive_entry(
        archive_root, "_agents-rmok-20260101",
        age_seconds=reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600,
    )

    import shutil

    _orig_rmtree = shutil.rmtree

    def _boom_rmtree(path, *args, **kwargs):
        if Path(path).name == "_agents-rmbroken-20260101":
            raise OSError("simulated rmtree failure")
        return _orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(reap.shutil, "rmtree", _boom_rmtree)

    pruned, failed = reap._prune_stale_agent_archive(sessions_dir)

    assert pruned == ["_agents-rmok-20260101"]
    assert len(failed) == 1
    assert failed[0]["id"] == "_agents-rmbroken-20260101"
    assert "rm failed" in failed[0]["reason"]
    assert broken_entry.exists()
    assert not ok_entry.exists()


def _make_repo(tmp_path):
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True,
        **no_console_passthrough_kwargs(),
    )
    git_setup.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    (tmp_path / "README.md").write_text("x")
    git_setup.run(["git", "add", "."], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    return tmp_path


def _sdir(repo, sid):
    return Path(core.sessions_dir(cwd=str(repo))) / sid


def _make_stale(sid_dir: Path):
    core.update_meta_field(str(sid_dir), "last_activity", "2000-01-01T00:00:00Z")
    touched = sid_dir / "touched.txt"
    stale_epoch = (
        core.now_epoch()
        - max(session_liveness._ABANDONMENT_WINDOW_SEC, reap._SESSION_STALE_SECONDS)
        - 3600
    )
    if not touched.exists():
        touched.write_text("x", encoding="utf-8")
    for record in sid_dir.iterdir():
        if record.is_file():
            os.utime(str(record), (stale_epoch, stale_epoch))


_SID_ABANDONED_LIVE = "aaaaaaaa-1111-4111-8111-000000000001"
_SID_LIVE_QUIET = "bbbbbbbb-2222-4222-8222-000000000002"
_SID_DEAD = "cccccccc-3333-4333-8333-000000000003"
_SID_UNKNOWN_TS = "dddddddd-4444-4444-8444-000000000004"


class TestReapStaleSessionsLiveWitnessAbandonment:

    def test_live_witness_abandoned_and_stale_is_reaped(self, tmp_path):
        repo = _make_repo(tmp_path)
        core.init(_SID_ABANDONED_LIVE, cwd=str(repo))
        sessions_dir = Path(core.sessions_dir(cwd=str(repo)))
        sdir = _sdir(repo, _SID_ABANDONED_LIVE)
        _make_stale(sdir)

        reaped, deferred, failed = reap._reap_stale_sessions(
            sessions_dir,
            frozenset({_SID_ABANDONED_LIVE}),
            None,
            str(repo),
        )

        assert reaped == [_SID_ABANDONED_LIVE]
        assert deferred == []
        assert failed == []
        assert not sdir.exists()

    def test_live_witness_not_abandoned_is_kept_despite_stale_last_activity(
        self, tmp_path
    ):
        repo = _make_repo(tmp_path)
        core.init(_SID_LIVE_QUIET, cwd=str(repo))
        sessions_dir = Path(core.sessions_dir(cwd=str(repo)))
        sdir = _sdir(repo, _SID_LIVE_QUIET)
        core.update_meta_field(str(sdir), "last_activity", "2000-01-01T00:00:00Z")
        (sdir / "touched.txt").write_text("x", encoding="utf-8")

        reaped, deferred, failed = reap._reap_stale_sessions(
            sessions_dir,
            frozenset({_SID_LIVE_QUIET}),
            None,
            str(repo),
        )

        assert reaped == []
        assert deferred == []
        assert failed == []
        assert sdir.exists()

    def test_dead_sid_stale_is_reaped_baseline(self, tmp_path):
        repo = _make_repo(tmp_path)
        core.init(_SID_DEAD, cwd=str(repo))
        sessions_dir = Path(core.sessions_dir(cwd=str(repo)))
        sdir = _sdir(repo, _SID_DEAD)
        core.update_meta_field(str(sdir), "last_activity", "2000-01-01T00:00:00Z")

        reaped, deferred, failed = reap._reap_stale_sessions(
            sessions_dir,
            frozenset(),
            None,
            str(repo),
        )

        assert reaped == [_SID_DEAD]
        assert deferred == []
        assert failed == []

    def test_unknown_last_activity_is_deferred_not_reaped(self, tmp_path):
        repo = _make_repo(tmp_path)
        core.init(_SID_UNKNOWN_TS, cwd=str(repo))
        sessions_dir = Path(core.sessions_dir(cwd=str(repo)))
        sdir = _sdir(repo, _SID_UNKNOWN_TS)
        core.update_meta_field(str(sdir), "last_activity", "not-a-timestamp")

        reaped, deferred, failed = reap._reap_stale_sessions(
            sessions_dir,
            frozenset(),
            None,
            str(repo),
        )

        assert reaped == []
        assert len(deferred) == 1
        assert deferred[0]["id"] == _SID_UNKNOWN_TS
        assert failed == []
        assert sdir.exists()


class TestPurgeTestResidue:

    def _hub(self, tmp_path):
        hub = tmp_path / HUB_NAME
        for name in ("s1", "probe-x", "sess-ws", "decisions", "handoff-claims",
                     "logs", "plan-claims", "workday-start-runs", "other-dir",
                     _SID_DEAD):
            (hub / name).mkdir(parents=True)
            (hub / name / "f.log").write_text("x", encoding="utf-8")
        return hub

    def test_residue_purged_bookkeeping_kept_and_second_call_noop(self, tmp_path):
        hub = self._hub(tmp_path)

        purged, failed = reap._purge_test_residue(hub, frozenset())

        assert purged == ["probe-x", "s1", "sess-ws"]
        assert failed == []
        assert sorted(p.name for p in hub.iterdir()) == sorted(
            ["decisions", "handoff-claims", "logs", "plan-claims",
             "workday-start-runs", "other-dir", _SID_DEAD]
        )
        assert reap._purge_test_residue(hub, frozenset()) == ([], [])

    def test_live_named_residue_dir_is_kept(self, tmp_path):
        hub = self._hub(tmp_path)

        purged, _ = reap._purge_test_residue(hub, frozenset({"sess-ws"}))

        assert "sess-ws" not in purged
        assert (hub / "sess-ws").is_dir()

    def test_handler_force_run_reports_purge(self, tmp_path, monkeypatch):
        import asyncio

        repo = _make_repo(tmp_path)
        hub = Path(reap._sessions_dir(repo / ".git"))
        (hub / "probe-y").mkdir(parents=True)
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())

        result = asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))

        assert result["purged_test_residue"] == ["probe-y"]
        assert not (hub / "probe-y").exists()


def _log_rows(repo):
    log = repo / ".coordinator-local" / "deletions.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


class TestReapWritesDeletionRecord:

    def _stale_archives(self, repo):
        hub = Path(reap._sessions_dir(repo / ".git"))
        archive = hub / ".archive"
        archive.mkdir(parents=True)
        age = reap._SESSION_ARCHIVE_RETENTION_SECONDS + 3600
        _make_archive_entry(archive, "gone-2026-01-01", age_seconds=age)
        _make_archive_entry(archive, "_agents-gone-20260101", age_seconds=age)
        (hub / "sess-residue").mkdir()
        return hub

    def _stale_agent(self, hub):
        adir = hub / ".agents" / "agent-gone"
        adir.mkdir(parents=True)
        (adir / "em-session-id.txt").write_text("x", encoding="utf-8")
        stamp = time.time() - (reap._AGENT_STALE_SECONDS + 3600)
        os.utime(adir / "em-session-id.txt", (stamp, stamp))
        return adir

    def _refuse_agent_move(self, monkeypatch):
        real_rename = Path.rename

        def rename(self, target):
            if self.name == "agent-gone":
                raise OSError("no move")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", rename)

    def test_each_removal_leaves_a_row_before_it_happens(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        hub = self._stale_archives(repo)
        self._stale_agent(hub)
        self._refuse_agent_move(monkeypatch)
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())
        real_rmtree = reap.shutil.rmtree
        logged_at_removal = {}

        def rmtree(path, *args, **kwargs):
            rel = Path(path).relative_to(repo).as_posix()
            logged_at_removal[Path(path).name] = [
                r["event"] for r in _log_rows(repo) if r["path"] == rel
            ]
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(reap, "shutil", SimpleNamespace(rmtree=rmtree))

        result = asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))

        assert logged_at_removal == {
            name: ["deleting"]
            for name in ("agent-gone", "gone-2026-01-01", "_agents-gone-20260101", "sess-residue")
        }
        assert {(r["deleter"], r["trigger"], r["bytes"]) for r in _log_rows(repo)} == {
            ("session.reap", "unlabelled:session.reap", None)
        }
        assert "log_unwritable" not in result

    def test_failed_removal_adds_a_failed_row(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        hub = Path(reap._sessions_dir(repo / ".git"))
        (hub / "sess-stuck").mkdir(parents=True)
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())

        def rmtree(path, *args, **kwargs):
            raise PermissionError(13, "denied")

        monkeypatch.setattr(reap, "shutil", SimpleNamespace(rmtree=rmtree))

        result = asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))

        assert [(r["event"], r.get("errno")) for r in _log_rows(repo)] == [
            ("deleting", None),
            ("failed", 13),
        ]
        assert result["exit_code"] == 2

    def test_archiving_a_session_writes_no_row(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        core.init(_SID_DEAD, cwd=str(repo))
        _make_stale(_sdir(repo, _SID_DEAD))
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())

        result = asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))

        assert result["reaped_sessions"] == [_SID_DEAD]
        assert _log_rows(repo) == []

    def test_unwritable_log_still_deletes_and_is_reported(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        hub = Path(reap._sessions_dir(repo / ".git"))
        (hub / "sess-full-disk").mkdir(parents=True)
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())

        def append_rows(repo_root, rows):
            raise OSError(28, "no space")

        monkeypatch.setattr(deletion_log, "append_rows", append_rows)

        result = asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))

        assert not (hub / "sess-full-disk").exists()
        assert result["log_unwritable"] == [
            (hub / "sess-full-disk").relative_to(repo).as_posix()
        ]

    @pytest.mark.parametrize(
        "payload, trigger",
        [({"source": "compact"}, "session-start:compact"), ({}, "session-start:unknown")],
    )
    def test_session_start_names_the_trigger(self, tmp_path, monkeypatch, payload, trigger):
        repo = _make_repo(tmp_path)
        hub = Path(reap._sessions_dir(repo / ".git"))
        (hub / "sess-boot").mkdir(parents=True)
        monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())
        monkeypatch.delenv("COORDINATOR_SESSION_REAP_OFF", raising=False)
        for name in (
            "COORDINATOR_FORWARDER_SELFHEAL_OFF",
            "COORDINATOR_ORIENTATION_SELFHEAL_OFF",
            "COORDINATOR_INDEX_RESYNC_DRAIN_OFF",
        ):
            monkeypatch.setenv(name, "1")
        monkeypatch.setattr(sweep_boot, "_resolve_this_repo_root", lambda: str(repo))
        monkeypatch.setattr(sweep_boot, "_quiet_window_holds_reap", lambda: False)

        asyncio.run(sweep_boot._handler({"payload": payload}))

        assert [r["trigger"] for r in _log_rows(repo)] == [trigger]


class TestLiveHubIsNeverResolvedByTests:

    def test_common_dir_resolver_redirects_the_real_repo_hub(self):
        real_git = Path(__file__).resolve().parents[4] / ".git"

        resolved = Path(reap._sessions_dir(real_git))

        assert resolved.parent != real_git
        assert not resolved.exists()
