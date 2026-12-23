"""`run_clearable`: one case per line of the plan's rule, over a real git repository."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import ask_contract, halt_driver_liveness, run_clearable, run_clearable_journal
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.run_clearable import clearable_runs
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

WARP = "state/warp"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.decode().strip()


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8", newline="\n")


def _commit(root: Path, files: dict) -> str:
    for rel, data in files.items():
        _write(root / rel, data)
    _git(root, "add", "-f", "--", *files)
    _git(root, "commit", "-q", "-m", "c", "--", *files)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo_from_template(tmp_path / "repo", config={"core.autocrlf": "false"})
    _commit(root, {"src/a.py": b"a\n"})
    return root


def _run(root: Path, run_id: str, files: dict) -> Path:
    folder = root / WARP / run_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        _write(folder / name, data)
    return folder


def _marker(status: str = "landed", **extra: object) -> dict:
    return {"status": status, "sizing_rel": "state/sizings/x.yaml", **extra}


def _evicted(rel: str, data: bytes) -> dict:
    sha = blob_sha(data)
    return {"evicted.json": {rel: {"blob": sha, "head": None}}, f"withheld-blobs/{sha}": data}


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD")


def _landed(root: Path, **extra: object) -> dict:
    """A `landed` marker carrying the landing evidence: the HEAD sha."""
    return _marker(sha=_head(root), **extra)


def _line(rel: str, new: str, old: str = "", kind: str = "write") -> str:
    return json.dumps({"path": rel, "kind": kind, "old": old, "new": new}) + "\n"


def _journal(*lines: str) -> dict:
    return {"own-edits.jsonl": "".join(lines)}


#: A journal whose one edit is in HEAD (`src/a.py` of the `repo` fixture).
def _committed_journal() -> dict:
    return _journal(_line("src/a.py", "a\n"))


def _verdict(root: Path, run_id: str) -> run_clearable.Verdict:
    return clearable_runs(root, [run_id])[run_id]


def _driver(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    monkeypatch.setattr(
        halt_driver_liveness, "halt_driver_state",
        lambda *a, **k: {"state": state, "fire_id": "f", "reason": "stub"},
    )


@pytest.mark.parametrize("status", ["landed", "superseded", "closed"])
def test_terminal_marker_is_clearable(repo: Path, status: str) -> None:
    _run(repo, "r", {"halted.json": _marker(status), **_committed_journal()})
    assert _verdict(repo, "r").clearable


def test_halted_terminal_with_no_driver_is_clearable(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _driver(monkeypatch, "gone")
    _run(repo, "r", {"halted.json": _marker("halted", halted="refusal", fire_id="f"), **_committed_journal()})
    assert _verdict(repo, "r").clearable


def test_halted_marker_naming_no_fire_and_no_registry_owner_is_held(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _marker("halted", halted="refusal")})
    assert _verdict(repo, "r").reason == "driver-unknown"


@pytest.mark.parametrize("state,reason", [("live", "driver-live"), ("unknown", "driver-unknown")])
def test_halted_with_live_or_unknown_driver_is_held(
    repo: Path, monkeypatch: pytest.MonkeyPatch, state: str, reason: str
) -> None:
    _driver(monkeypatch, state)
    _run(repo, "r", {"halted.json": _marker("halted", halted="refusal", fire_id="f")})
    assert _verdict(repo, "r") == (False, reason, ())


@pytest.mark.parametrize("kind", ["usage_limit", ask_contract.HALT_PARKED, "commit", ask_contract.LEDGER_HALT_KIND])
def test_resumable_parked_and_paused_halts_are_not_ended(
    repo: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _driver(monkeypatch, "gone")
    _run(repo, "r", {"halted.json": _marker("halted", halted=kind)})
    assert _verdict(repo, "r").reason == "not-ended"


@pytest.mark.parametrize("marker", [_marker("resumed"), _marker("novel"), "{not json", "[]"])
def test_other_markers_are_not_ended(repo: Path, marker: object) -> None:
    _run(repo, "r", {"halted.json": marker, "run-stage.json": {"stage": "landed"}})
    assert not _verdict(repo, "r").clearable


@pytest.mark.parametrize("stage", ["staged", "executing"])
def test_running_stage_without_marker_is_not_ended(repo: Path, stage: str) -> None:
    _run(repo, "r", {
        "run-stage.json": {"stage": stage},
        "run-outcome.json": {"objective_loop": {"outcome": "impossible"}},
    })
    assert _verdict(repo, "r").reason == "not-ended"


def test_recorded_exit_outcome_or_landed_stage_ends_a_markerless_run(repo: Path) -> None:
    _run(repo, "exit", {"run-outcome.json": {"objective_loop": {"outcome": "impossible"}}, **_committed_journal()})
    _run(repo, "staged-landed", {"run-stage.json": {"stage": "landed"}, **_committed_journal()})
    got = clearable_runs(repo)
    assert got["exit"].clearable and got["staged-landed"].clearable


@pytest.mark.parametrize("state", ["landed", "shipped", "abandoned"])
def test_tracked_evidence_outcome_ends_a_markerless_run(repo: Path, state: str) -> None:
    _run(repo, "r", _committed_journal())
    rel = "state/run-evidence/r/outcome.json"
    _write(repo / rel, {"state": state})
    assert _verdict(repo, "r").reason == "not-ended", "untracked evidence proves nothing"
    _commit(repo, {rel: json.dumps({"state": state})})
    assert _verdict(repo, "r").clearable


def test_markerless_anything_else_is_not_ended(repo: Path) -> None:
    _run(repo, "r", {"run-outcome.json": {}, "run-stage.json": {"stage": "minted"}})
    assert _verdict(repo, "r").reason == "not-ended"


def test_missing_folder_and_unsafe_id_are_held(repo: Path) -> None:
    assert _verdict(repo, "nope").reason == "missing-run-folder"
    assert _verdict(repo, "..").reason == "unsafe-run-id"


def test_evicted_blob_landed_at_head_is_clearable(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _landed(repo), **_evicted("src/a.py", b"a\n")})
    assert _verdict(repo, "r").clearable


def test_landed_at_marker_sha_then_edited_is_clearable(repo: Path) -> None:
    sha = _commit(repo, {"src/a.py": b"held\n"})
    _commit(repo, {"src/a.py": b"later\n"})
    _run(repo, "r", {"halted.json": _marker(sha=sha), **_evicted("src/a.py", b"held\n")})
    assert _verdict(repo, "r").clearable


def test_marker_sha_head_does_not_reach_is_held(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    sha = _commit(repo, {"src/a.py": b"held\n"})
    _git(repo, "checkout", "-q", "-")
    _run(repo, "r", {"halted.json": _marker(sha=sha), **_evicted("src/a.py", b"held\n")})
    assert _verdict(repo, "r") == (False, "unlanded-blob", ("src/a.py",))


def test_blob_only_in_the_object_store_is_held(repo: Path) -> None:
    _commit(repo, {"src/a.py": b"held\n"})
    _commit(repo, {"src/a.py": b"a\n"})
    _run(repo, "r", {"halted.json": _marker(), **_evicted("src/a.py", b"held\n")})
    assert _verdict(repo, "r").reason == "unlanded-blob"


def test_crlf_blob_matches_its_lf_commit(repo: Path) -> None:
    _git(repo, "config", "core.autocrlf", "true")
    _run(repo, "r", {"halted.json": _landed(repo), **_evicted("src/a.py", b"a\r\n")})
    assert _verdict(repo, "r").clearable


def test_kept_record_blobs_are_checked(repo: Path) -> None:
    sha = blob_sha(b"other\n")
    _run(repo, "r", {
        "halted.json": _marker(),
        "kept.json": {"chunks": {"C1": {"paths": {"src/a.py": sha}}}},
        f"withheld-blobs/{sha}": b"other\n",
    })
    assert _verdict(repo, "r").reason == "unlanded-blob"


def test_recorded_blob_under_state_warp_is_still_checked(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _marker(), **_evicted("state/warp/r/x.json", b"x\n")})
    assert _verdict(repo, "r").reason == "unlanded-blob"


def test_withheld_record_files_only_are_clearable(repo: Path) -> None:
    withheld = {"state/warp/r/halted.json": "record"}
    _run(repo, "r", {"halted.json": _landed(repo, run_artifacts={"withheld": withheld})})
    assert _verdict(repo, "r").clearable


def test_withheld_path_with_no_blob_is_held(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _marker(run_artifacts={"withheld": {"src/a.py": "why"}})})
    assert _verdict(repo, "r") == (False, "withheld-without-blob", ("src/a.py",))


def test_own_delta_unlandable_path_is_held(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _marker(), "withheld-own-delta.json": {"paths": {}, "unlandable": ["src/a.py"]}})
    assert _verdict(repo, "r").reason == "withheld-without-blob"


def test_unindexed_blob_is_held(repo: Path) -> None:
    _run(repo, "r", {"halted.json": _marker(), "withheld-blobs/" + "0" * 40: b"x"})
    assert _verdict(repo, "r").reason == "unindexed-blob"


def test_evicted_only_run_without_a_marker_is_held(repo: Path) -> None:
    _run(repo, "r", _evicted("src/a.py", b"held\n"))
    assert not _verdict(repo, "r").clearable


@pytest.mark.parametrize("name", ["kept.json", "evicted.json", "withheld-own-delta.json"])
def test_corrupt_record_file_is_held(repo: Path, name: str) -> None:
    _run(repo, "r", {"halted.json": _marker(), name: "{nope"})
    assert _verdict(repo, "r").reason == "unreadable-record"


def test_abandoned_with_held_bytes_is_held(repo: Path) -> None:
    _commit(repo, {"state/run-evidence/r/outcome.json": '{"state": "abandoned"}'})
    _run(repo, "r", _evicted("src/a.py", b"held\n"))
    assert _verdict(repo, "r").reason == "unlanded-blob"


def _count_spawns(monkeypatch: pytest.MonkeyPatch) -> list:
    spawned: list = []
    real = subprocess.Popen

    class _Counting(real):  # type: ignore[misc, valid-type]
        def __init__(self, argv, *a, **k):
            spawned.append(argv)
            super().__init__(argv, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", _Counting)
    return spawned


def test_two_hundred_runs_matching_head_spawn_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = _landed(repo)
    for n in range(200):
        _run(repo, f"r{n:03}", {"halted.json": marker, **_evicted("src/a.py", b"a\n")})
    spawned = _count_spawns(monkeypatch)
    got = clearable_runs(repo)
    assert len(got) == 200 and all(v.clearable for v in got.values())
    assert spawned == []


def test_two_hundred_runs_needing_the_landed_sha_spawn_once(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = _commit(repo, {"src/a.py": b"held\n"})
    _commit(repo, {"src/a.py": b"later\n"})
    for n in range(200):
        _run(repo, f"r{n:03}", {"halted.json": _marker(sha=sha), **_evicted("src/a.py", b"held\n")})
    spawned = _count_spawns(monkeypatch)
    got = clearable_runs(repo)
    assert len(got) == 200 and all(v.clearable for v in got.values())
    assert len(spawned) == 1


def test_handler_pages_cover_every_run_once(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"r{n}" for n in range(5)]
    for run_id in ids:
        _run(repo, run_id, {"halted.json": _landed(repo)})
    _run(repo, "open", {"run-stage.json": {"stage": "staged"}})
    monkeypatch.setattr(run_clearable, "PAGE_BUDGET_SECONDS", -1000.0)
    seen: list = []
    params: dict = {"detail": True}
    held: list = []
    while True:
        reply = run_clearable._handler(params, repo_root=repo / ".git")
        assert reply["ok"] and reply["examined"] == 1
        seen += reply["clearable"]
        held += reply["held"]
        if reply["next_after"] is None:
            break
        params["after"] = reply["next_after"]
    assert seen == ids
    assert held == [{"run_id": "open", "reason": "not-ended", "paths": []}]


def test_a_page_holds_at_most_page_max_runs(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_clearable, "PAGE_BUDGET_SECONDS", 1000.0)
    ids = [f"r{n:03}" for n in range(run_clearable.PAGE_MAX_RUNS + 1)]
    for run_id in ids:
        _run(repo, run_id, {"halted.json": _marker()})
    reply = run_clearable._handler({}, repo_root=repo / ".git")
    assert reply["examined"] == run_clearable.PAGE_MAX_RUNS
    assert reply["next_after"] == ids[-2]


def test_a_landed_commit_is_charged_against_the_page_budget(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_clearable, "PAGE_BUDGET_SECONDS", 1000.0)
    monkeypatch.setattr(run_clearable, "LANDED_SHA_CHARGE_SECONDS", 10000.0)
    sha = _commit(repo, {"src/a.py": b"held\n"})
    for run_id in ("r0", "r1"):
        _run(repo, run_id, {"halted.json": _marker(sha=sha), **_evicted("src/a.py", b"held\n")})
    reply = run_clearable._handler({}, repo_root=repo / ".git")
    assert reply["examined"] == 1 and reply["next_after"] == "r0"


def test_handler_counts_held_narrows_and_refuses(repo: Path) -> None:
    _run(repo, "a", {"halted.json": _marker()})
    _run(repo, "b", {})
    reply = run_clearable._handler({"run_ids": ["b"]}, repo_root=repo / ".git")
    assert reply == {"ok": True, "clearable": [], "held_counts": {"not-ended": 1}, "examined": 1, "next_after": None}
    assert not run_clearable._handler({"run_ids": ["../a"]}, repo_root=repo / ".git")["ok"]
    assert not run_clearable._handler({}, repo_root=None)["ok"]


def test_nothing_is_written(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _driver(monkeypatch, "gone")
    marker = _marker("halted", halted="refusal", fire_id="f")
    folder = _run(repo, "r", {"halted.json": marker, "run-stage.json": {"stage": "staged"}})
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    clearable_runs(repo)
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


_UNCOMMITTED = _line("src/a.py", "mine\n")
_BAD = "{not json\n"


@pytest.mark.parametrize(
    "journal,sha,expected",
    [
        (_UNCOMMITTED, True, (False, "uncommitted-own-edit", ("src/a.py",))),
        (_line("src/a.py", "gone\n"), False, (True, "clearable", ())),
        (_BAD + _UNCOMMITTED, True, (False, "uncommitted-own-edit", ("src/a.py",))),
        (_line("src/a.py", "gone\n") + _BAD, False, (False, "unreadable-journal", ("state/warp/r/own-edits.jsonl",))),
        (_line("src/a.py", "gone\n") + _BAD, True, (True, "clearable", ())),
        ("", False, (False, "no-journal", ())),
        (None, False, (False, "no-journal", ())),
        ("", True, (True, "clearable", ())),
        (None, True, (True, "clearable", ())),
    ],
)
def test_journal_table(repo: Path, journal: str, sha: bool, expected: tuple) -> None:
    files = {"halted.json": _landed(repo) if sha else _marker()}
    if journal is not None:
        files.update(_journal(journal))
    _run(repo, "r", files)
    _write(repo / "src/a.py", b"mine\n")
    assert _verdict(repo, "r") == expected


@pytest.mark.parametrize("status", ["superseded", "halted", "closed", "landed"])
def test_uncommitted_edit_holds_every_ended_status(
    repo: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    _driver(monkeypatch, "gone")
    extra = {"halted": "refusal", "fire_id": "f"} if status == "halted" else {"sha": _head(repo)}
    _run(repo, "r", {"halted.json": _marker(status, **extra), **_journal(_line("new.txt", "n\n"))})
    _write(repo / "new.txt", b"n\n")
    assert _verdict(repo, "r") == (False, "uncommitted-own-edit", ("new.txt",))


def test_landed_sha_head_does_not_contain_is_not_evidence(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    sha = _commit(repo, {"src/side.py": b"s\n"})
    _git(repo, "checkout", "-q", "-")
    _run(repo, "r", {"halted.json": _marker(sha=sha)})
    assert _verdict(repo, "r") == (False, "no-journal", ())


def test_older_landed_sha_is_evidence(repo: Path) -> None:
    sha = _head(repo)
    _commit(repo, {"src/b.py": b"b\n"})
    _run(repo, "r", {"halted.json": _marker(sha=sha)})
    assert _verdict(repo, "r").clearable


def test_evidence_only_shas_are_charged_against_the_page_budget(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = _landed(repo)
    for n in range(3):
        _run(repo, f"r{n}", {"halted.json": marker})
    monkeypatch.setattr(run_clearable, "PAGE_BUDGET_SECONDS", 100.0)
    monkeypatch.setattr(run_clearable, "EVIDENCE_SHA_CHARGE_SECONDS", 1000.0)
    reply = run_clearable._handler({}, repo_root=repo / ".git")
    assert reply["examined"] == 1 and reply["next_after"] == "r0"


@pytest.mark.parametrize("status", ["superseded", "closed"])
def test_an_ended_status_with_a_head_sha_is_not_evidence(repo: Path, status: str) -> None:
    _run(repo, "r", {"halted.json": _marker(status, sha=_head(repo))})
    assert _verdict(repo, "r").reason == "no-journal"


@pytest.mark.parametrize("rel", ["scratch/warp/r/result.md", "state/warp/r/result.md"])
def test_abandoned_run_with_only_ignored_outputs_is_held(repo: Path, rel: str) -> None:
    outcome = "state/run-evidence/r/outcome.json"
    _commit(repo, {".gitignore": "scratch/\nstate/warp/\n", outcome: '{"state": "abandoned"}'})
    _run(repo, "r", _journal(_line(rel, "only copy\n")))
    _write(repo / rel, b"only copy\n")
    assert _verdict(repo, "r") == (False, "uncommitted-own-edit", (rel,))


def test_run_naming_only_coordinator_local_files_is_clearable(repo: Path) -> None:
    rel = ".coordinator-local/report.md"
    _run(repo, "r", {"halted.json": _marker(), **_journal(_line(rel, "x\n"))})
    _write(repo / rel, b"x\n")
    assert _verdict(repo, "r").clearable


def test_run_held_earlier_never_has_its_journal_opened(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _driver(monkeypatch, "live")
    opened: list = []
    monkeypatch.setattr(run_clearable_journal.JournalCheck, "read", lambda self, folders: opened.append(folders))
    _run(repo, "blob", {"halted.json": _marker(), **_evicted("src/a.py", b"held\n")})
    _run(repo, "driver", {"halted.json": _marker("halted", halted="refusal", fire_id="f")})
    _run(repo, "open", {"run-stage.json": {"stage": "staged"}})
    got = clearable_runs(repo)
    assert [v.reason for v in got.values()] == ["unlanded-blob", "driver-live", "not-ended"]
    assert opened == []


def test_journal_step_failure_holds_the_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self, folders):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_clearable_journal.JournalCheck, "read", boom)
    _run(repo, "r", {"halted.json": _landed(repo)})
    assert _verdict(repo, "r") == (False, "read-error", ())


@pytest.mark.parametrize("older", [False, True])
def test_two_hundred_journaled_runs_spawn_at_most_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    marker = _landed(repo)
    if older:
        _commit(repo, {"src/b.py": b"b\n"})
    for n in range(200):
        _run(repo, f"r{n:03}", {"halted.json": marker, **_committed_journal()})
    spawned = _count_spawns(monkeypatch)
    got = clearable_runs(repo)
    assert len(got) == 200 and all(v.clearable for v in got.values())
    assert len(spawned) == int(older)


def test_pages_cut_in_the_journal_step_cover_every_run_once(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"r{n}" for n in range(5)]
    for run_id in ids:
        _run(repo, run_id, {"halted.json": _landed(repo)})
    monkeypatch.setattr(run_clearable, "PAGE_BUDGET_SECONDS", 1000.0)
    monkeypatch.setattr(run_clearable, "PAGE_JOURNAL_BUDGET_SECONDS", -1000.0)
    seen: list = []
    params: dict = {}
    while True:
        reply = run_clearable._handler(params, repo_root=repo / ".git")
        assert reply["examined"] == 1
        seen += reply["clearable"]
        if reply["next_after"] is None:
            break
        params["after"] = reply["next_after"]
    assert seen == ids


def test_registered_op_reports_each_journal_reason_and_its_paths(repo: Path) -> None:
    _run(repo, "edit", {"halted.json": _landed(repo), **_journal(_UNCOMMITTED)})
    _run(repo, "none", {"halted.json": _marker()})
    _run(repo, "torn", {"halted.json": _marker(), **_journal(_BAD)})
    _write(repo / "src/a.py", b"mine\n")
    handler = get_op_handler("dispatch.clearable_runs")
    reply = handler({"detail": True}, repo_root=repo / ".git")
    assert reply["clearable"] == []
    assert reply["held"] == [
        {"run_id": "edit", "reason": "uncommitted-own-edit", "paths": ["src/a.py"]},
        {"run_id": "none", "reason": "no-journal", "paths": []},
        {"run_id": "torn", "reason": "unreadable-journal", "paths": ["state/warp/torn/own-edits.jsonl"]},
    ]


_OLD = "20200101T000000"
_SIZING = "state/sizings/x.yaml"
_PLAN = "docs/plans/p.md"
_DEAD = f"dead-{_OLD}"
_PRED = "pred"
_UNSTARTED = ("abandoned_at_minted", "minted_never_launched", "minted_without_dispatch")


def _plan_files(root: Path, status: str = "implemented") -> None:
    """The sizing, the plan, and a readable (empty) fire registry."""
    from coordinator_core.ops.workflow_fire import fire

    fire._registry_dir(str(root)).mkdir(parents=True, exist_ok=True)
    _write(root / _SIZING, f"plan: {_PLAN}\n")
    _write(root / _PLAN, f"---\nstatus: {status}\n---\n")


def _break_plan(root: Path, how: str) -> None:
    if how == "open":
        _plan_files(root, "executing")
    elif how == "missing":
        (root / _PLAN).unlink()
    else:
        _write(root / _SIZING, b"\xff\xfe")


_PLAN_BREAKS = [("open", "open-plan"), ("missing", "unresolved-plan"), ("unreadable-sizing", "unresolved-plan")]


def _fire(root: Path, name: str, record: object) -> None:
    from coordinator_core.ops.workflow_fire import fire

    _write(fire._registry_dir(str(root)) / f"{name}.json", record)


def _live_fire(root: Path, monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    """A running fire that reaches `run_id` only as a child workflow."""
    from coordinator_core.ops.workflow_fire import fire

    monkeypatch.setattr(fire, "_driver_live", lambda record: True)
    _fire(root, "f1", {
        "fire_id": "f1", "run_id": "outer", "state": "running", "pid": 1,
        "child_workflows": [f"{run_id}.workflow.mjs"],
    })


def _dead(root: Path, run_id: str = _DEAD, kind: str = "abandoned", journal: bool = True, **marker: object) -> Path:
    _plan_files(root)
    marker.setdefault("halted_at", "2020-01-01T00:00:00Z")
    files = {"halted.json": _marker("halted", halted=kind, **marker), "run.json": {"sizing_rel": _SIZING}}
    if journal:
        files.update(_committed_journal())
    return _run(root, run_id, files)


@pytest.mark.parametrize("kind", ["abandoned", "died_mid_stage", *_UNSTARTED])
def test_an_old_dead_run_with_a_closed_plan_is_clearable(repo: Path, kind: str) -> None:
    _dead(repo, kind=kind)
    assert _verdict(repo, _DEAD) == (True, "clearable", ())


def test_a_dead_rule_needs_a_dead_kind(repo: Path) -> None:
    _dead(repo, kind="refusal")
    assert _verdict(repo, _DEAD).reason == "driver-unknown"


@pytest.mark.parametrize("run_id,halted_at", [
    (_DEAD, "now"),
    ("dead-now", "2020-01-01T00:00:00Z"),
    (_DEAD, "not-a-time"),
])
def test_a_young_or_undatable_dead_run_is_held(repo: Path, run_id: str, halted_at: str) -> None:
    now = datetime.now(timezone.utc)
    run_id = run_id.replace("now", now.strftime("%Y%m%dT%H%M%S"))
    _dead(repo, run_id, halted_at=now.isoformat() if halted_at == "now" else halted_at)
    assert _verdict(repo, run_id).reason == "driver-unknown"


def test_a_live_fire_holds_a_dead_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _dead(repo)
    _live_fire(repo, monkeypatch, _DEAD)
    assert _verdict(repo, _DEAD).reason == "driver-live"


def test_an_unreadable_fire_record_holds_a_dead_run(repo: Path) -> None:
    _dead(repo)
    _fire(repo, "bad", "{nope")
    assert _verdict(repo, _DEAD).reason == "driver-unknown"


def test_an_unreadable_fire_registry_holds_a_dead_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import session_runs

    _dead(repo)
    monkeypatch.setattr(session_runs, "_scan_registry", lambda root: (None, "unreadable"))
    assert _verdict(repo, _DEAD).reason == "driver-unknown"


@pytest.mark.parametrize("how,reason", _PLAN_BREAKS)
def test_a_dead_run_is_held_by_its_plan(repo: Path, how: str, reason: str) -> None:
    _dead(repo)
    _break_plan(repo, how)
    assert _verdict(repo, _DEAD).reason == reason


def _resumed(root: Path) -> None:
    _plan_files(root)
    _run(root, _PRED, {
        "halted.json": _marker("resumed"), "run.json": {"sizing_rel": _SIZING}, **_committed_journal(),
    })


def _successor(root: Path, name: str, prior: str = _PRED, marker: Optional[dict] = None) -> None:
    marker = _landed(root) if marker is None else marker
    _run(root, name, {"halted.json": marker, "run.json": {"resumed_from": prior}})


def test_a_resumed_run_with_a_landed_successor_is_clearable(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    assert _verdict(repo, _PRED) == (True, "clearable", ())


def test_a_resumed_run_follows_a_chain_of_successors(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1", marker=_marker("resumed"))
    _successor(repo, "s2", "s1")
    assert _verdict(repo, _PRED).clearable


def test_a_halted_end_of_a_chain_holds(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    _successor(repo, "s2", "s1", _marker("halted", halted="refusal"))
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_resumed_run_with_no_successor_is_held(repo: Path) -> None:
    _resumed(repo)
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_successor_cycle_ends_and_holds(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1", marker=_marker("resumed"))
    _write(repo / WARP / _PRED / "run.json", {"sizing_rel": _SIZING, "resumed_from": "s1"})
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_halted_successor_holds(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1", marker=_marker("halted", halted="refusal"))
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_successor_recorded_only_in_scratch_holds(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    _run(repo, "s2", {})
    _write(repo / "scratch/warp/s2/run.json", {"resumed_from": _PRED})
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_successor_ended_only_by_an_untracked_outcome_holds(repo: Path) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    _run(repo, "s2", {"run.json": {"resumed_from": _PRED}})
    _write(repo / "state/run-evidence/s2/outcome.json", {"state": "abandoned"})
    assert _verdict(repo, _PRED).reason == "not-ended"


def test_a_live_successor_holds(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    _live_fire(repo, monkeypatch, "s1")
    assert _verdict(repo, _PRED).reason == "driver-live"


def test_a_successor_landed_outside_head_holds(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    sha = _commit(repo, {"src/side.py": b"s\n"})
    _git(repo, "checkout", "-q", "-")
    _resumed(repo)
    _successor(repo, "s1", marker=_marker(sha=sha))
    assert _verdict(repo, _PRED).reason == "not-ended"


@pytest.mark.parametrize("how,reason", _PLAN_BREAKS)
def test_a_resumed_run_is_held_by_its_plan(repo: Path, how: str, reason: str) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    _break_plan(repo, how)
    assert _verdict(repo, _PRED).reason == reason


def _harvest_row(root: Path, run_id: str) -> None:
    row = f"## Run d1\n- {WARP}/{run_id}/ -> EPHEMERAL, dropped (run: d1)\n"
    _commit(root, {"state/distillation-log.md": row})


def _unstarted(root: Path, kind: str = "minted_never_launched", harvested: bool = True, **marker: object) -> Path:
    folder = _dead(root, kind=kind, journal=False, **marker)
    if harvested:
        _harvest_row(root, _DEAD)
    return folder


@pytest.mark.parametrize("kind", _UNSTARTED)
def test_a_harvested_never_started_run_needs_no_journal(repo: Path, kind: str) -> None:
    _unstarted(repo, kind)
    assert _verdict(repo, _DEAD) == (True, "clearable", ())


@pytest.mark.parametrize("kind", ["abandoned", "died_mid_stage"])
def test_a_started_dead_run_without_a_journal_is_held(repo: Path, kind: str) -> None:
    _unstarted(repo, kind)
    assert _verdict(repo, _DEAD).reason == "no-journal"


@pytest.mark.parametrize("name", ["own-edits.jsonl", "returns.json", "write_prints.json"])
def test_a_never_started_run_with_a_work_record_is_held(repo: Path, name: str) -> None:
    _write(_unstarted(repo) / name, "")
    assert _verdict(repo, _DEAD).reason == "no-journal"


def test_a_never_started_run_with_a_recorded_blob_is_held(repo: Path) -> None:
    folder = _unstarted(repo)
    for name, data in _evicted("src/a.py", b"a\n").items():
        _write(folder / name, data)
    assert _verdict(repo, _DEAD).reason == "no-journal"


def test_an_unharvested_never_started_run_is_held(repo: Path) -> None:
    _unstarted(repo, harvested=False)
    assert _verdict(repo, _DEAD).reason == "no-journal"


def test_an_uncommitted_preserve_row_holds_a_never_started_run(repo: Path) -> None:
    _unstarted(repo)
    log = repo / "state" / "distillation-log.md"
    log.write_text(log.read_text(encoding="utf-8") + f"- {WARP}/{_DEAD}/ -> PRESERVE, still needed (run: d1)\n", encoding="utf-8")
    assert _verdict(repo, _DEAD).reason == "no-journal"


def test_a_young_never_started_run_is_held(repo: Path) -> None:
    _unstarted(repo, halted_at=datetime.now(timezone.utc).isoformat())
    assert not _verdict(repo, _DEAD).clearable


def test_a_never_started_run_with_an_unreadable_journal_is_held(repo: Path) -> None:
    _write(_unstarted(repo) / "own-edits.jsonl", _BAD)
    assert _verdict(repo, _DEAD).reason == "unreadable-journal"


@pytest.mark.parametrize("how,reason", _PLAN_BREAKS)
def test_a_never_started_run_is_held_by_its_plan(repo: Path, how: str, reason: str) -> None:
    _unstarted(repo)
    _break_plan(repo, how)
    assert _verdict(repo, _DEAD).reason == reason


def test_detail_names_each_held_runs_plan(repo: Path) -> None:
    _dead(repo, kind="refusal")
    reply = run_clearable._handler({"detail": True}, repo_root=repo / ".git")
    assert reply["held"] == [{"run_id": _DEAD, "reason": "driver-unknown", "paths": [], "plan": _PLAN}]
    assert "plans_truncated" not in reply


def test_detail_leaves_plans_out_when_time_is_up(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _dead(repo, kind="refusal")
    monkeypatch.setattr(run_clearable, "PAGE_DETAIL_BUDGET_SECONDS", -1000.0)
    reply = run_clearable._handler({"detail": True}, repo_root=repo / ".git")
    assert reply["ok"] and reply["plans_truncated"] is True
    assert reply["held"] == [{"run_id": _DEAD, "reason": "driver-unknown", "paths": []}]


def test_a_cut_off_successor_index_holds_then_completes_and_rereads(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resumed(repo)
    _successor(repo, "s1")
    monkeypatch.setattr(run_clearable, "_SUCCESSOR_CACHE", {})
    monkeypatch.setattr(run_clearable, "SUCCESSOR_READ_BATCH", 1)
    monkeypatch.setattr(run_clearable, "PAGE_INDEX_BUDGET_SECONDS", -1000.0)
    monkeypatch.setattr(run_clearable, "PAGE_JOURNAL_BUDGET_SECONDS", 1000.0)

    def page() -> dict:
        return run_clearable._handler({"run_ids": [_PRED]}, repo_root=repo / ".git")

    assert page()["held_counts"] == {"successor-index-incomplete": 1}
    assert page()["clearable"] == [_PRED]
    _write(repo / WARP / "s1" / "run.json", {"resumed_from": "someone-else"})
    assert page()["held_counts"] == {"not-ended": 1}
    (repo / WARP / "s1" / "run.json").unlink()
    page()
    assert [p for c in run_clearable._SUCCESSOR_CACHE.values() for p in c if "s1" in Path(p).parts] == []
