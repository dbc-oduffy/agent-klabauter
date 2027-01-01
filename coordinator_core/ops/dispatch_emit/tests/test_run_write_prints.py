"""run_write_prints record/read: merge, absent-as-None, latest-wins, unknown-as-None."""

from __future__ import annotations

import os
import time

from coordinator_core.ops.dispatch_emit import kept_work, run_write_prints
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from pathlib import Path
import pytest

RUN = "runP"


def test_read_is_none_when_nothing_recorded(tmp_path: Path) -> None:
    assert run_write_prints.read(tmp_path, RUN) is None


def test_record_prints_present_and_absent_paths(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\n")

    run_write_prints.record(tmp_path, RUN, ["a.txt", "gone.txt"])

    assert run_write_prints.read(tmp_path, RUN) == {
        "a.txt": kept_work.blob_sha(b"one\n"),
        "gone.txt": None,
    }
    assert (record_dir(tmp_path, RUN) / "write_prints.json").is_file()


def test_record_merges_and_latest_write_wins(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\n")
    (tmp_path / "b.txt").write_bytes(b"bee\n")
    run_write_prints.record(tmp_path, RUN, ["a.txt", "b.txt"])

    (tmp_path / "a.txt").write_bytes(b"two\n")
    run_write_prints.record(tmp_path, RUN, ["./a.txt"])

    assert run_write_prints.read(tmp_path, RUN) == {
        "a.txt": kept_work.blob_sha(b"two\n"),
        "b.txt": kept_work.blob_sha(b"bee\n"),
    }


def test_record_appends_a_written_own_delta_entry_per_present_path(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_delta_index

    (tmp_path / "a.txt").write_bytes(b"one\n")

    run_write_prints.record(tmp_path, RUN, ["a.txt", "gone.txt"])

    got = own_delta_index.read(record_dir(tmp_path, RUN))
    assert not got.unread
    assert [(e.kind, e.blob) for e in got.entries_by_path["a.txt"]] == [("written", kept_work.blob_sha(b"one\n"))]
    assert "gone.txt" not in got.entries_by_path


def test_record_still_prints_when_the_index_append_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import own_delta_index

    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(own_delta_index, "append", boom)
    (tmp_path / "a.txt").write_bytes(b"one\n")

    run_write_prints.record(tmp_path, RUN, ["a.txt"])

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"one\n")}


def test_unreadable_record_reads_none_and_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\n")
    run_write_prints.record(tmp_path, RUN, ["a.txt"])
    (record_dir(tmp_path, RUN) / "write_prints.json").write_text("{not json", encoding="utf-8")
    assert run_write_prints.read(tmp_path, RUN) is None

    run_write_prints.record(tmp_path, RUN, ["a.txt"])

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"one\n")}


def test_prints_are_per_run(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\n")
    run_write_prints.record(tmp_path, RUN, ["a.txt"])
    assert run_write_prints.read(tmp_path, "runQ") is None


def _live(monkeypatch, *records) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, "live_records", lambda root: iter(records))
    monkeypatch.setattr(run_write_prints, "_agent_prompt", lambda root, sid, agent: f"stage run {RUN}")


def test_record_write_prints_a_subagent_write_for_the_sessions_one_live_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    (tmp_path / "a.txt").write_bytes(b"one\n")

    got = run_write_prints.record_write(tmp_path, "S1", "agent1", str(tmp_path / "a.txt"))

    assert got == RUN
    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"one\n")}


def test_record_write_records_nothing_without_a_resolvable_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\n")
    for records, session, agent in (
        ((), "S1", "agent1"),
        (({"run_id": RUN, "session_id": "S2"},), "S1", "agent1"),
        (({"run_id": RUN, "session_id": "S1"}, {"run_id": "runQ", "session_id": "S1"}), "S1", "agent1"),
        (({"run_id": RUN, "session_id": "S1"},), "S1", ""),
        (({"run_id": RUN, "session_id": "S1"},), "", "agent1"),
    ):
        _live(monkeypatch, *records)
        monkeypatch.setattr(run_write_prints, "_agent_prompt", lambda root, sid, agent: f"runs {RUN} and runQ")
        assert run_write_prints.record_write(tmp_path, session, agent, "a.txt") is None
    assert run_write_prints.read(tmp_path, RUN) is None
    assert run_write_prints.read(tmp_path, "runQ") is None


def test_record_write_refuses_a_path_outside_the_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    outside = tmp_path.parent / "elsewhere.txt"
    assert run_write_prints.record_write(tmp_path, "S1", "agent1", str(outside)) is None
    assert run_write_prints.read(tmp_path, RUN) is None


def _edit(old, new):
    return {"old_string": old, "new_string": new}


def test_edit_after_a_peer_edit_between_run_writes_drops_the_print(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\n")
    run_write_prints.record_write(tmp_path, "S1", "agent1", "a.txt")
    target.write_bytes(b"one\npeer\n")  # peer edit
    target.write_bytes(b"ONE\npeer\n")  # run's second edit: one -> ONE

    run_write_prints.record_write(tmp_path, "S1", "agent1", "a.txt", _edit("one", "ONE"))

    assert "a.txt" not in (run_write_prints.read(tmp_path, RUN) or {})


def _codex_stream(root: Path, *paths: str) -> Path:
    import json

    stream = root / "codex-stdout.jsonl"
    changes = [{"path": str(root / p), "kind": "update"} for p in paths]
    stream.write_text(
        json.dumps({"item": {"type": "file_change", "status": "completed", "changes": changes}}) + "\n",
        encoding="utf-8",
    )
    return stream


def _codex_leg(root: Path, monkeypatch: pytest.MonkeyPatch, committed: dict, *absent: str) -> None:
    """RUN is staged with `committed` at HEAD and `absent` recorded as no file, and one codex leg of it has begun."""
    import json
    import subprocess

    from coordinator_core.ops.dispatch_emit import codex_steps, stage_dirt_snapshot
    from coordinator_core.win_portability import no_console_creationflags

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / ".git" / "settings"))
    _git_repo(root)
    for rel, data in committed.items():
        (root / rel).write_bytes(data)
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false")
    for args in (("add", "--", ".gitignore", *committed), ("commit", "-q", "-m", "seed")):
        git_setup.run(["git", "-C", str(root), *who, *args], capture_output=True, check=True, **no_console_creationflags())
    home = record_dir(root, RUN)
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(json.dumps({
        "rows": [{"id": "C1", "writes": [*committed, *absent]}], "write_baseline": dict.fromkeys(absent),
    }), encoding="utf-8")
    assert stage_dirt_snapshot.write_snapshot(root, home) is not None
    codex_steps.StepJournal(root, RUN, "leg")


def test_record_codex_writes_journals_each_printed_path_with_its_full_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    _codex_leg(tmp_path, monkeypatch, {}, "a.txt", "b.txt")
    (tmp_path / "a.txt").write_bytes(b"one\n")
    (tmp_path / "b.txt").write_bytes(b"bee\r\n")

    got = run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt", "b.txt"))

    assert got == ["a.txt", "b.txt"]
    assert set(run_write_prints.read(tmp_path, RUN)) == {"a.txt", "b.txt"}
    journal = own_edit_journal.entries(record_dir(tmp_path, RUN))
    assert [(e["kind"], e["new"], e["agent_id"], e["run_id"]) for e in journal["a.txt"]] == [("write", "one\n", "codex", RUN)]
    assert [e["new"] for e in journal["b.txt"]] == ["bee\r\n"]


def test_record_codex_writes_leaves_a_path_with_prior_journal_entries_print_only(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    (tmp_path / "a.txt").write_bytes(b"one\n")
    own_edit_journal.append(record_dir(tmp_path, RUN), "a.txt", "edit", "x", "one", False, run_id=RUN, agent_id="exec")
    (tmp_path / "a.txt").write_bytes(b"two\n")

    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))
    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"two\n")}
    assert [e["kind"] for e in own_edit_journal.entries(record_dir(tmp_path, RUN))["a.txt"]] == ["edit"]


def test_record_codex_writes_prints_but_does_not_journal_a_path_whose_earlier_state_is_not_recorded(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    (tmp_path / "a.txt").write_bytes(b"one\n")

    assert run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt")) == ["a.txt"]

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"one\n")}
    assert own_edit_journal.entries(record_dir(tmp_path, RUN)) == {}


def test_record_codex_writes_journals_a_path_once_across_repeated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    _codex_leg(tmp_path, monkeypatch, {}, "a.txt")
    (tmp_path / "a.txt").write_bytes(b"one\n")

    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))
    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))

    assert len(own_edit_journal.entries(record_dir(tmp_path, RUN))["a.txt"]) == 1


def test_record_codex_writes_rejournals_a_path_codex_rewrote_with_changed_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    _codex_leg(tmp_path, monkeypatch, {}, "a.txt")
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\n")
    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))
    target.write_bytes(b"two\n")

    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))

    entries = own_edit_journal.entries(record_dir(tmp_path, RUN))["a.txt"]
    assert [(e["kind"], e["new"]) for e in entries] == [("write", "one\n"), ("write", "two\n")]
    assert own_edit_journal.replay(None, entries) == b"two\n"


def test_record_codex_writes_does_not_rejournal_over_another_agents_entry(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir as _rd

    target = tmp_path / "a.txt"
    target.write_bytes(b"one\n")
    own_edit_journal.append(_rd(tmp_path, RUN), "a.txt", "write", "", "one\n", False, run_id=RUN, agent_id="agent1")
    target.write_bytes(b"two\n")

    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt"))

    entries = own_edit_journal.entries(record_dir(tmp_path, RUN))["a.txt"]
    assert [e["agent_id"] for e in entries] == ["agent1"]


def test_record_codex_writes_leaves_a_path_a_peer_run_wrote_since_the_stage_print_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    _codex_leg(tmp_path, monkeypatch, {"a.txt": b"one\n"}, "shared.txt", "new.txt")
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"}, {"run_id": "runPeer", "session_id": "S2"})
    (tmp_path / "a.txt").write_bytes(b"one\npeer\n")
    (tmp_path / "shared.txt").write_bytes(b"peer\n")
    run_write_prints.record(tmp_path, "runPeer", ["a.txt", "shared.txt"])
    (tmp_path / "new.txt").write_bytes(b"fresh\n")

    run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "a.txt", "shared.txt", "new.txt"))

    journal = own_edit_journal.entries(record_dir(tmp_path, RUN))
    assert {rel: [e["new"] for e in entries] for rel, entries in journal.items()} == {"new.txt": ["fresh\n"]}
    assert set(run_write_prints.read(tmp_path, RUN)) == {"a.txt", "shared.txt", "new.txt"}


def test_record_codex_writes_prints_but_does_not_journal_an_absent_or_non_utf8_path(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00bad")

    got = run_write_prints.record_codex_writes(tmp_path, RUN, _codex_stream(tmp_path, "gone.txt", "bin.dat"))

    assert got == ["gone.txt", "bin.dat"]
    assert run_write_prints.read(tmp_path, RUN) == {"gone.txt": None, "bin.dat": kept_work.blob_sha(b"\xff\xfe\x00bad")}
    assert own_edit_journal.entries(record_dir(tmp_path, RUN)) == {}


def test_edit_continuing_from_the_last_print_updates_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\n")
    run_write_prints.record_write(tmp_path, "S1", "agent1", "a.txt")
    target.write_bytes(b"ONE\n")

    run_write_prints.record_write(tmp_path, "S1", "agent1", "a.txt", _edit("one", "ONE"))

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"ONE\n")}


def _git_repo(root: Path) -> None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    def git(*args: str) -> None:
        git_setup.run(["git", "-C", str(root), *args], capture_output=True, check=True, **no_console_creationflags())

    git("init", "-q")
    (root / ".gitignore").write_text(".coordinator-local/\n", encoding="utf-8")


def test_record_write_skips_a_gitignored_untracked_path_but_prints_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_repo(tmp_path)
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    report = ".coordinator-local/subagent-share/dispatch-reports/p/C0.md"
    (tmp_path / report).parent.mkdir(parents=True)
    (tmp_path / report).write_bytes(b"report\n")
    (tmp_path / "a.txt").write_bytes(b"one\n")

    assert run_write_prints.record_write(tmp_path, "S1", "agent1", report) is None
    assert run_write_prints.record_write(tmp_path, "S1", "agent1", "a.txt") == RUN

    assert run_write_prints.read(tmp_path, RUN) == {"a.txt": kept_work.blob_sha(b"one\n")}


def test_record_write_still_prints_a_tracked_path_that_gitignore_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    _git_repo(tmp_path)
    _live(monkeypatch, {"run_id": RUN, "session_id": "S1"})
    tracked = ".coordinator-local/kept.md"
    (tmp_path / tracked).parent.mkdir(parents=True)
    (tmp_path / tracked).write_bytes(b"kept\n")
    git_setup.run(
        ["git", "-C", str(tmp_path), "add", "-f", tracked], capture_output=True, check=True, **no_console_creationflags()
    )

    assert run_write_prints.record_write(tmp_path, "S1", "agent1", tracked) == RUN
    assert tracked in run_write_prints.read(tmp_path, RUN)


def test_two_readers_of_one_settled_file_each_get_their_own_parse(tmp_path: Path) -> None:
    run = "plan-20261021T100000-aaaaaa"
    run_write_prints.log_prints(tmp_path, run, {"a.py": "1" * 40})
    log = run_write_prints._log_path(tmp_path, run)
    old = time.time() - 60
    os.utime(log, (old, old))

    assert run_write_prints.stat_cached(log, lambda raw: True) is True
    assert [entry["path"] for entry in run_write_prints._read_log(tmp_path, run)] == ["a.py"]
