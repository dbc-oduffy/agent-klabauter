"""Tests for the keep-list reader, `coordinator_core.ops.kept_runs`."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops import kept_runs

RUN = "warp-2026-01-02-thing-aaaaaa-20260102T000000-bbb111"
OTHER = "warp-2026-01-02-other-cccccc-20260102T000000-ddd222"
FIRE = "0123456789abcdef0123456789abcdef"
SID = "11111111-2222-3333-4444-555555555555"
FREE_SID = "99999999-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(kept_runs, "_registry_repo_roots", lambda: [])


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _repo(tmp_path: Path, name: str = "repo", runs: list | None = None) -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    for run in (RUN, OTHER):
        _write(root / "state" / "warp" / run / "run.json", {})
    if runs is not None:
        _write(root / ".coordinator-local" / "kept-runs.json", {"runs": runs})
    return root


def _hub(root: Path) -> Path:
    return root / ".coordinator-local" / "coordinator-sessions"


def _open(root: Path, **kw: bool) -> kept_runs.KeptPass:
    return kept_runs.open_pass(root, "test.deleter", **kw)


def test_full_id_holds_every_home_and_leaves_the_unlisted_run(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    kept = _open(root)
    for rel in (
        f"state/warp/{RUN}", f"state/run-evidence/{RUN}/x.json", f"scratch/warp/{RUN}.workflow.mjs",
        f".coordinator-local/workflow-sidecars/ask/{RUN}/a.md", f"scratch/_tombstone/5-0-{RUN}",
    ):
        assert kept.holds(root / rel), rel
        assert kept.holds(rel), rel
        assert not kept.holds(root / rel.replace(RUN, OTHER)), rel
    assert kept.unmatched == []
    assert not kept.keep_all


def test_short_ending_keeps_every_run_that_ends_with_it(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=["111"])
    second = "warp-second-eee111"
    _write(root / "scratch" / "warp" / second / "run.json", {})
    kept = _open(root)
    assert kept.holds(root / "state" / "warp" / RUN)
    assert kept.holds(root / "scratch" / "warp" / second)
    assert not kept.holds(root / "state" / "warp" / OTHER)


def test_fire_id_keeps_the_record_its_run_and_its_sessions(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[FIRE])
    fires = _hub(root) / "workflow-fires"
    _write(fires / f"{FIRE}.json", {"fire_id": FIRE, "run_id": RUN, "driver_session_id": SID})
    (fires / "headless" / FIRE).mkdir(parents=True)
    kept = _open(root)
    assert kept.holds(fires / f"{FIRE}.json")
    assert kept.holds(fires / "headless" / FIRE)
    assert kept.holds(root / "state" / "warp" / RUN)
    assert kept.holds_session(SID)
    assert kept.unmatched == []


def test_run_id_keeps_the_fire_named_only_by_its_record(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    fires = _hub(root) / "workflow-fires"
    _write(fires / f"{FIRE}.json", {"fire_id": FIRE, "run_id": RUN, "notify_to": SID})
    kept = _open(root)
    assert kept.holds(fires / "headless" / FIRE)
    assert kept.holds_session(SID)


def test_missing_or_empty_list_keeps_nothing_and_opens_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, runs in (("a", None), ("b", [])):
        root = _repo(tmp_path, name, runs)
        monkeypatch.setattr(kept_runs, "_json_dict", lambda _p: pytest.fail("record opened"))
        kept = _open(root)
        assert not kept.holds(root / "state" / "warp" / RUN)
        assert not kept.holds_session(SID)
        assert not kept.keep_all
        assert kept.report() == []


@pytest.mark.parametrize(
    "body", ["not json", "[]", '{"runs": "x"}', '{"other": []}', '{"runs": [""]}', '{"runs": ["a", 3]}', None]
)
def test_unreadable_or_malformed_list_keeps_all(
    tmp_path: Path, body: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    target = root / ".coordinator-local" / "kept-runs.json"
    if body is None:
        target.mkdir(parents=True)
    else:
        _write(target, body)
    kept = _open(root)
    assert kept.keep_all
    assert kept.holds(root / "state" / "warp" / OTHER)
    assert kept.holds_session(SID)
    rows = kept.report()
    assert len(rows) == 1 and "kept-runs.json" in rows[0]
    assert "malformed" in capsys.readouterr().err


_RECORDS = [
    f"state/warp/{RUN}/run.json", f"state/warp/{RUN}/run-stage.json", f"state/warp/{RUN}/agent_runs.json",
    f"scratch/warp/{RUN}/scratch-ledger.json", f".coordinator-local/coordinator-sessions/workflow-fires/{FIRE}.json",
]


@pytest.mark.parametrize("rel", _RECORDS)
@pytest.mark.parametrize("fault", ["truncated", "empty", "not an object", "unreadable"])
def test_a_record_that_cannot_be_read_keeps_the_repo_and_is_named(
    tmp_path: Path, rel: str, fault: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, runs=[RUN])
    record = root / rel
    record.unlink(missing_ok=True)
    if fault == "unreadable":
        record.mkdir(parents=True)
    else:
        _write(record, {"truncated": '{"driver_session_id": "', "empty": "", "not an object": "[]"}[fault])
    kept = _open(root)
    assert kept.holds(root / "state" / "warp" / OTHER)
    assert kept.holds_session(FREE_SID)
    assert kept.keep_all
    rows = kept.report()
    assert len(rows) == 1 and record.name in rows[0]
    assert "unreadable record" in capsys.readouterr().err
    assert kept_runs.main(["--repo", str(root)]) == 2


def test_an_unlisted_runs_unreadable_record_keeps_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    _write(root / "state" / "warp" / OTHER / "run.json", "{")
    kept = _open(root)
    assert not kept.holds(root / "state" / "warp" / OTHER)
    assert kept.report() == []


@pytest.mark.parametrize("runs", [None, []])
def test_an_unreadable_record_changes_nothing_without_entries(tmp_path: Path, runs: list | None) -> None:
    root = _repo(tmp_path, runs=runs)
    _write(_hub(root) / "workflow-fires" / f"{FIRE}.json", "{")
    kept = _open(root)
    assert not kept.keep_all
    assert not kept.holds(root / "state" / "warp" / RUN)
    assert kept.report() == []


def test_session_matched_by_run_json_stage_and_agent_runs(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    record = root / "state" / "warp" / RUN
    _write(record / "run.json", {"verified_em_route": {"session_id": SID}})
    _write(record / "run-stage.json", {"driver_session_ids": ["driver-sid"], "adopted_from": ["old-sid"]})
    _write(record / "agent_runs.json", {"a1b2c3": {}})
    kept = _open(root)
    for ident in (SID, "driver-sid", "old-sid", "a1b2c3"):
        assert kept.holds_session(ident), ident
    assert kept.holds(_hub(root) / ".archive" / f"{SID}-2026-01-02")
    assert kept.holds(_hub(root) / ".archive" / "_agents-a1b2c3-20260102")
    assert kept.holds(tmp_path / "elsewhere" / f"{SID}.jsonl")
    assert not kept.holds_session(FREE_SID)


def test_scratch_ledger_paths_are_held_with_their_ancestors(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    _write(root / "state" / "warp" / RUN / "scratch-ledger.json", {"paths": ["scratch/odd/deep/out.txt"], "keeps": []})
    _write(root / "scratch" / "odd" / "deep" / "out.txt", "x")
    _write(root / "scratch" / "plain" / "out.txt", "x")
    kept = _open(root)
    assert kept.holds(root / "scratch" / "odd" / "deep" / "out.txt")
    assert kept.holds(root / "scratch" / "odd")
    assert kept.holds(str(root / "scratch").replace(os.sep, "/"))
    assert not kept.holds(root / "scratch" / "plain")


def test_ancestor_of_a_folder_named_for_a_kept_run_is_held(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    (root / "scratch" / "x" / "y" / RUN).mkdir(parents=True)
    (root / "scratch" / "z").mkdir(parents=True)
    kept = _open(root)
    assert kept.holds(root / "scratch" / "x")
    assert not kept.holds(root / "scratch" / "z")


@pytest.mark.parametrize("folder", [("", SID), (".archive", f"{SID}-2026-01-02")])
def test_session_matched_by_a_folder_file_naming_the_id(tmp_path: Path, folder: tuple[str, str]) -> None:
    root = _repo(tmp_path, runs=[RUN])
    home = _hub(root) / folder[0] / folder[1]
    _write(home / "any-name.log", "x" * 10 + RUN + " done")
    _write(_hub(root) / FREE_SID / "f.txt", OTHER)
    kept = _open(root)
    assert kept.holds_session(SID)
    assert kept.holds(home)
    assert kept.holds(root / ".coordinator-local" / "subagent-share" / SID)
    assert kept.holds(_hub(root))
    assert not kept.holds(_hub(root) / FREE_SID)
    assert not kept.holds_session(FREE_SID)


def test_an_ending_in_a_folder_file_counts_only_where_the_id_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kept_runs, "_CHUNK", 8)
    root = _repo(tmp_path, runs=["b111"])
    _write(_hub(root) / SID / "a.txt", "0123b111more and b111_x")
    _write(_hub(root) / FREE_SID / "a.txt", "0123456b111 ")
    kept = _open(root)
    assert not kept.holds_session(SID)
    assert kept.holds_session(FREE_SID)


def test_deadline_keeps_unread_folders_and_reports_them_deferred(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    _write(_hub(root) / SID / "a.txt", "nothing")
    kept = _open(root)
    kept.deadline = time.monotonic() - 1
    assert kept.holds_session(SID)
    assert kept.deferred == [str(_hub(root) / SID)]


def test_owner_mark_naming_the_run_holds_a_temp_folder(tmp_path: Path) -> None:
    root = _repo(tmp_path, runs=[RUN])
    _write(tmp_path / "tmp" / "mine" / ".owner.json", {"owner_kind": "run", "owner_id": RUN})
    _write(tmp_path / "tmp" / "theirs" / ".owner.json", {"owner_kind": "run", "owner_id": OTHER})
    kept = _open(root)
    assert kept.holds(tmp_path / "tmp" / "mine")
    assert not kept.holds(tmp_path / "tmp" / "theirs")


def test_unmatched_entry_is_reported_and_still_protects_a_later_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, runs=[RUN, "zzz999"])
    kept = _open(root)
    assert kept.report() == ["zzz999"]
    assert kept.unmatched == ["zzz999"]
    assert "zzz999" in capsys.readouterr().err
    assert "zzz999" in (tmp_path / "settings" / "state" / "engine-unreachable.log").read_text(encoding="utf-8")
    assert kept.holds(root / "state" / "warp" / "warp-later-zzz999")


def test_box_wide_judges_each_path_by_its_own_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _repo(tmp_path, "bad")
    _write(bad / ".coordinator-local" / "kept-runs.json", "nope")
    good = _repo(tmp_path, "good", [RUN])
    plain = _repo(tmp_path, "plain")
    monkeypatch.setattr(kept_runs, "_registry_repo_roots", lambda: [str(bad), str(good)])
    kept = _open(plain, box_wide=True)
    assert not kept.keep_all
    assert kept.holds(bad / "state" / "warp" / OTHER)
    assert kept.holds(good / "state" / "warp" / RUN)
    assert not kept.holds(good / "state" / "warp" / OTHER)
    assert not kept.holds(plain / "state" / "warp" / OTHER)
    transcript = _write(tmp_path / "t" / "s.jsonl", json.dumps({"cwd": str(plain)}) + "\n")
    assert not kept.holds(transcript)


def test_box_wide_a_path_no_repo_owns_is_kept_only_when_a_list_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, bad = _repo(tmp_path, "good", [RUN]), _repo(tmp_path, "bad")
    _write(bad / ".coordinator-local" / "kept-runs.json", "nope")
    _write(good / "state" / "warp" / RUN / "run.json", {"session_id": SID})
    _write(_hub(bad) / FREE_SID / "a.txt", "x")
    monkeypatch.setattr(kept_runs, "_registry_repo_roots", lambda: [str(good), str(bad)])
    kept = _open(_repo(tmp_path, "plain"), box_wide=True)
    assert not kept.holds(tmp_path / "nowhere" / "file")
    assert not kept.holds(tmp_path / "history" / "77777777-2222-3333-4444-555555555555")
    assert kept.holds(tmp_path / "history" / SID)
    assert kept.holds(tmp_path / "history" / FREE_SID)
    assert kept.holds(tmp_path / "claims" / RUN)


def test_box_wide_finds_the_list_of_an_unregistered_repo(tmp_path: Path) -> None:
    listed = _repo(tmp_path, "listed", [RUN])
    _write(listed / "state" / "warp" / RUN / "run.json", {"session_id": SID})
    project = tmp_path / "projects" / "some-name"
    for sid in (SID, FREE_SID):
        _write(project / f"{sid}.jsonl", json.dumps({"cwd": str(listed)}) + "\n")
        _write(project / sid / "tool-results" / "r.txt", "x")
    for leaf in ("{}.jsonl", "{}/tool-results/r.txt"):
        kept = _open(_repo(tmp_path, "plain-" + leaf[3:7]), box_wide=True)
        assert kept.holds(project / leaf.format(SID)), leaf
        assert not kept.holds(project / leaf.format(FREE_SID)), leaf


def test_a_registry_fault_is_logged_and_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> list:
        raise RuntimeError("no registry")

    monkeypatch.setattr(kept_runs, "_registry_repo_roots", broken)
    with pytest.raises(RuntimeError):
        _open(_repo(tmp_path), box_wide=True)
    assert "no registry" in (tmp_path / "settings" / "state" / "engine-unreachable.log").read_text(encoding="utf-8")


def test_box_wide_unknown_path_goes_when_no_list_is_set(tmp_path: Path) -> None:
    kept = _open(_repo(tmp_path), box_wide=True)
    assert not kept.holds(tmp_path / "nowhere" / "file")
    assert not kept.holds_session(SID)


@pytest.mark.parametrize("runs,code", [([RUN], 0), ([RUN, "zzz999"], 1), ([""], 2), (None, 0)])
def test_check_command_exit_codes(
    tmp_path: Path, runs: list | None, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, runs=runs)
    assert kept_runs.main(["--repo", str(root)]) == code
    out = capsys.readouterr().out
    if code == 1:
        assert "zzz999: NO MATCH" in out and f"{RUN}: {RUN}" in out
