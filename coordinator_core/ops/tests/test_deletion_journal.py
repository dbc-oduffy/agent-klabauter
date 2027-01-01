import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from coordinator_core.codex_runner import roster
from coordinator_core.testing import git_setup
from coordinator_core.ops import deletion_citations, deletion_journal, deletion_log
from coordinator_core.ops.deletion_journal import DeletionJournal, codex_scratch_in_use, trigger_scope
from coordinator_core.warm import entry_seam

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))


def _git(repo, *args) -> None:
    git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    (root / "scratch" / "kept").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "tools" / "run.py").write_text('P = "scratch/likeness/model.bin"\n', encoding="utf-8")
    (root / "scratch" / "kept" / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "tools/run.py", "scratch/kept/a.txt")
    return root


def _rows(repo_root) -> "list[dict]":
    path = deletion_log.log_path(repo_root)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines() if line]


def _block_log(repo_root) -> None:
    (repo_root / ".coordinator-local").write_text("", encoding="utf-8")


def test_row_is_on_disk_when_before_returns(repo) -> None:
    journal = DeletionJournal(repo, "d", trigger="t")
    journal.before([(repo / "scratch" / "likeness", 7), ("scratch/kept", None)])
    named, kept = _rows(repo)
    assert (named["path"], named["bytes"], named["trigger"], named["deleter"]) == ("scratch/likeness", 7, "t", "d")
    assert (named["event"], named["late"], named["named_by"]) == ("deleting", False, ["tools/run.py:1"])
    assert (kept["tracked"], kept["tracked_changed"], kept["named_by"]) == (["scratch/kept/a.txt"], [], [])
    report = journal.finish()
    assert report["named_inputs"] == [{"path": "scratch/likeness", "named_by": ["tools/run.py:1"]}]
    assert report["tracked_deleted"] == [
        {"path": "scratch/kept", "tracked": ["scratch/kept/a.txt"], "tracked_changed": []}
    ]
    assert report["log_unwritable"] == []


def test_a_prefix_name_is_not_named(repo) -> None:
    DeletionJournal(repo, "d").before([("scratch/like", 1)])
    assert _rows(repo)[0]["named_by"] == []


def test_failed_deletion_adds_a_failed_row(repo) -> None:
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/kept", 1)])
    journal.after("scratch/kept", PermissionError(13, "no"))
    deleting, failed = _rows(repo)
    assert (failed["event"], failed["errno"], failed["ts"]) == ("failed", 13, deleting["ts"])
    assert journal.finish()["tracked_deleted"] == []


def test_successful_deletion_adds_no_row(repo) -> None:
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/x", 1)])
    journal.after("scratch/x")
    assert len(_rows(repo)) == 1


def test_unwritable_log_is_written_late_once_space_returns(repo) -> None:
    _block_log(repo)
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/x", 1)])
    (repo / ".coordinator-local").unlink()
    journal.after("scratch/x")
    assert [(r["path"], r["late"]) for r in _rows(repo)] == [("scratch/x", True)]
    assert journal.finish()["log_unwritable"] == []
    assert _rows(None) == []


def test_second_failure_is_reported_and_goes_to_the_settings_home_log(repo) -> None:
    _block_log(repo)
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/x", 1)])
    journal.after("scratch/x")
    assert journal.finish()["log_unwritable"] == ["scratch/x"]
    assert [(r["path"], r["late"], r["repo"]) for r in _rows(None)] == [("scratch/x", True, str(repo))]
    assert [r["path"] for r in deletion_log.read_notices(repo)] == ["scratch/x"]


def test_a_queued_append_is_retried_and_read_back_as_one_row(repo, monkeypatch) -> None:
    real = deletion_log.append_rows
    calls: list = []

    def queued_first(root, rows) -> bool:
        calls.append(rows)
        real(root, rows)
        return len(calls) > 1

    monkeypatch.setattr(deletion_log, "append_rows", queued_first)
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/likeness", 1)])
    journal.after("scratch/likeness")
    assert len(calls) == 2 and calls[1][0]["late"] is True
    assert len(deletion_log.read_notices(repo)) == 1
    assert journal.finish()["log_unwritable"] == []


def test_a_blocked_sink_is_not_waited_on_again(repo, monkeypatch) -> None:
    calls: list = []

    def queued(root, rows) -> bool:
        calls.append(rows)
        return False

    monkeypatch.setattr(deletion_log, "append_rows", queued)
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/a", 1)])
    journal.before([("scratch/b", 1)])
    assert len(calls) == 1
    journal.after("scratch/a")
    journal.after("scratch/b")
    assert len(calls) == 2


def test_one_spawn_for_many_scratch_entries(repo, monkeypatch) -> None:
    real = deletion_citations.run_git
    spawns: list = []
    monkeypatch.setattr(deletion_citations, "run_git", lambda *a, **k: spawns.append(1) or real(*a, **k))
    journal = DeletionJournal(repo, "d")
    for name in ("scratch/a", "scratch/b", "state/scratch/c", "scratch/likeness"):
        journal.before([(name, 1)])
    assert len(spawns) == 1
    assert journal.lookup_secs > 0


def test_no_spawn_when_nothing_under_scratch_is_deleted(repo, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(deletion_citations, "run_git", lambda *a, **k: pytest.fail("spawned"))
    journal = DeletionJournal(repo, "d")
    journal.before([(".coordinator-local/subagent-share/s", 1), ("tools", 1), ("scratch", 1), (tmp_path / "out", 1)])
    assert journal.lookup_secs == 0.0
    assert _rows(repo)[-1]["path"] == str(tmp_path / "out")


def test_corrupt_index_gives_unknown_and_still_records(repo) -> None:
    (repo / ".git" / "index").write_bytes(b"not an index")
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/kept", 1)])
    assert _rows(repo)[0]["tracked"] == "unknown"
    assert journal.finish()["tracked_deleted"] == [{"path": "scratch/kept", "tracked": "unknown", "tracked_changed": []}]


def test_no_repo_writes_the_settings_home_log(tmp_path) -> None:
    DeletionJournal(None, "d").before([(tmp_path / "scratch" / "x", None)])
    (row,) = _rows(None)
    assert row["path"] == str(tmp_path / "scratch" / "x") and "repo" not in row and row["bytes"] is None


def test_trigger_is_argument_then_scope_then_unlabelled(repo) -> None:
    with trigger_scope("pruner-timer"):
        scoped = DeletionJournal(repo, "d")
        explicit = DeletionJournal(repo, "d", trigger="mine")
    bare = DeletionJournal(repo, "d")
    for journal in (scoped, explicit, bare):
        journal.before([("x", 1)])
    assert [r["trigger"] for r in _rows(repo)] == ["pruner-timer", "mine", "unlabelled:d"]


def test_caller_pid_and_command_are_null_without_an_isolated_pid(repo, monkeypatch) -> None:
    monkeypatch.setattr(entry_seam, "_ISOLATED_CALLER_PID", None)
    DeletionJournal(repo, "d").before([("x", 1)])
    caller = _rows(repo)[0]["caller"]
    assert (caller["pid"], caller["command"]) == (None, None)


def test_caller_command_is_the_parents_base_name(repo, monkeypatch) -> None:
    monkeypatch.setattr(entry_seam, "_ISOLATED_CALLER_PID", os.getpid())
    DeletionJournal(repo, "d").before([("x", 1)])
    caller = _rows(repo)[0]["caller"]
    assert caller["pid"] == os.getpid()
    assert caller["command"] and os.sep not in caller["command"]


@pytest.mark.parametrize(
    "argv, name",
    [
        (["/usr/bin/python3", "-X", "utf8", "/a/b/run.py", "--token", "s"], "run.py"),
        (["python3", "-c", "secret()"], "python3"),
        (["bash", "-lc", "echo secret"], "bash"),
        (["node", "-e", "secret"], "node"),
        (["node", "--eval", "secret"], "node"),
        (["node", "-p", "secret"], "node"),
        (["python3", "-m", "pkg.tool", "arg"], "pkg.tool"),
        (["/usr/bin/claude", "--key", "s"], "claude"),
        ([], None),
    ],
)
def test_command_never_carries_arguments(argv, name) -> None:
    assert deletion_journal._script_name(argv) == name


def _codex(pid, cwd, start_epoch=None) -> None:
    path = roster.write_record(pid, "run", "exec", str(cwd))
    if start_epoch is not None:
        record = json.loads(path.read_text(encoding="utf-8"))
        record["start_epoch"] = start_epoch
        path.write_text(json.dumps(record), encoding="utf-8")


def test_codex_live_record_at_or_under_the_repo(repo) -> None:
    assert codex_scratch_in_use(repo) is False
    _codex(os.getpid(), repo / "tools")
    assert codex_scratch_in_use(repo) is True


def test_codex_dead_pid(repo) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=_NO_WINDOW)
    child.wait()
    _codex(child.pid, repo)
    assert codex_scratch_in_use(repo) is False


def test_codex_reused_pid(repo) -> None:
    _codex(os.getpid(), repo, start_epoch=psutil.Process().create_time() - 60)
    assert codex_scratch_in_use(repo) is False


def test_codex_another_repos_record(repo, tmp_path) -> None:
    _codex(os.getpid(), tmp_path / "repo-other", start_epoch=time.time())
    assert codex_scratch_in_use(repo) is False


@pytest.mark.parametrize(
    "argv, name",
    [
        (["bash", "-s", "--", "TOKEN"], "bash"),
        (["bash", "-m", "TOKEN-1"], "bash"),
        (["perl", "-le", "print 'secret'"], "perl"),
        (["ruby", "-ne", "puts :secret"], "ruby"),
        (["node", "--unknown", "secret-value"], "node"),
        (["pwsh", "-File", "C:/x/run.ps1", "secret"], "run.ps1"),
        (["tool --token secret"], "tool"),
        (["python3 /a/run.py --token secret"], "python3"),
    ],
)
def test_command_never_carries_a_value_that_is_not_a_script(argv, name) -> None:
    assert deletion_journal._script_name(argv) == name


class _Clock:
    now = 100.0

    def monotonic(self) -> float:
        return self.now


def test_rows_are_logged_ahead_of_the_deletion_again_once_the_log_recovers(repo, monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(deletion_journal, "time", clock)
    _block_log(repo)
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/a", 1)])
    journal.after("scratch/a")
    (repo / ".coordinator-local").unlink()
    clock.now += 60
    journal.before([("scratch/b", 1)])
    assert [(r["path"], r["late"]) for r in _rows(repo)] == [("scratch/a", True), ("scratch/b", False)]


def test_a_log_that_keeps_failing_is_tried_a_bounded_number_of_times(repo, monkeypatch) -> None:
    calls: list = []

    def fails(root, rows) -> bool:
        calls.append(len(rows))
        raise OSError(28, "full")

    monkeypatch.setattr(deletion_journal, "time", _Clock())
    monkeypatch.setattr(deletion_log, "append_rows", fails)
    journal = DeletionJournal(None, "d")
    for i in range(500):
        journal.before([(f"/x/{i}", 1)])
        journal.after(f"/x/{i}")
    assert len(calls) == 2


def test_when_both_logs_fail_the_next_session_still_hears(repo, tmp_path, capsys) -> None:
    _block_log(repo)
    (tmp_path / "home").write_text("", encoding="utf-8")
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/x", 1)])
    journal.after("scratch/x")
    assert journal.finish()["log_unwritable"] == ["scratch/x"]
    assert [r["path"] for r in deletion_log.read_notices(repo)] == ["scratch/x"]
    assert capsys.readouterr().err == ""


def test_when_every_log_fails_stderr_names_the_deletion(repo, tmp_path, capsys) -> None:
    _block_log(repo)
    (tmp_path / "home").write_text("", encoding="utf-8")
    (repo / ".git" / "coordinator-deletions").write_text("", encoding="utf-8")
    journal = DeletionJournal(repo, "d")
    journal.before([("scratch/x", 1)])
    journal.after("scratch/x")
    assert journal.finish()["log_unwritable"] == ["scratch/x"]
    assert "d: deletion not logged: scratch/x" in capsys.readouterr().err


def test_codex_unreadable_record_of_a_live_pid_counts_as_live(repo) -> None:
    folder = roster.roster_dir()
    folder.mkdir(parents=True)
    (folder / f"{os.getpid()}.json").write_text("{", encoding="utf-8")
    assert codex_scratch_in_use(repo) is True
