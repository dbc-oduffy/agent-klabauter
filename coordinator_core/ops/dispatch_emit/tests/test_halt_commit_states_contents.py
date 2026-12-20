"""A halt commit lands a row's code files all together or not at all, and its titles, bodies and reply say
what it holds and which declared code files were left out.

Driven through ``land_run_halt.land`` (the halted mode of ``dispatch.land_run``) and ``resend_reply`` on a
tmp_path git repo, at default params."""

from __future__ import annotations

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.dispatch_emit import land_run_halt, review_edits, run_token
from coordinator_core.ops.dispatch_emit.halt_commit_contents import left_out_from_message
from coordinator_core.ops.dispatch_emit.tests import _widened_halt_fixture as widened
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as halt
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import frozen_marker_head  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_x.py::test_x"]}
MET = {"items": [{"id": "R1", "status": "met"}]}

A1, B1 = "pkg/row_one_a.py", "pkg/row_one_b.py"
A2, B2 = "pkg/row_two_a.py", "pkg/row_two_b.py"
NOTE = "docs/delivery/2026-12/c1-note.md"
HEAD_TEXT = "OLD = 1\n"


@pytest.fixture
def halt_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    return widened.build_repo(tmp_path).repo


def _seed(root, *paths: str) -> None:
    for rel in paths:
        halt._write(root, rel, HEAD_TEXT)
    halt._git(root, "add", *paths)
    halt._git(root, "commit", "-q", "-m", "seed")


def _peer_holds(monkeypatch, *held: str) -> None:
    def fake(root, paths, holds=None, own_sid=None, abandoned_holds=None, held_out=None):
        holds.extend((p, "peer-sid") for p in paths if p in held)
        return []

    monkeypatch.setattr(commit_v2, "_peer_claim_warnings", fake)


def _declare(root, chunks: dict) -> None:
    halt._record(root)
    halt._chunks(root, chunks)
    for rel in {p for paths in chunks.values() for p in paths if p.endswith(".py")}:
        halt._write(root, rel, "OLD = 1\nNEW = 2\n")


def _log(root, rev: str = "HEAD") -> str:
    return halt._git(root, "log", "-1", "--format=%B", rev)


def _subject(root, rev: str = "HEAD") -> str:
    return _log(root, rev).splitlines()[0]


def _in_head(root, rel: str) -> bool:
    return bool(halt._git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", rel).strip())


def _head_text(root, rel: str) -> str:
    return halt._git(root, "show", f"HEAD:{rel}")


def test_a_row_with_one_peer_held_code_file_lands_none_of_them(halt_repo, monkeypatch):
    _seed(halt_repo, A1, B1)
    _declare(halt_repo, {"C1": [A1, B1]})
    _peer_holds(monkeypatch, A1)

    out = halt._call(halt_repo, BLOCKED)

    assert set(out["left_out"]) == {A1, B1}, out
    assert out["left_out"][A1] == land_run_halt.PEER_HELD
    assert out["left_out"][B1].startswith("row C1 lands whole: " + A1)
    assert out["holds"] == "records" and not out.get("committed_product"), out
    assert set(out["rows_left"]) == {"C1"}, out
    assert _head_text(halt_repo, A1) == HEAD_TEXT and _head_text(halt_repo, B1) == HEAD_TEXT
    record = _log(halt_repo, halt._sha(out))
    assert "(records only; left out: " + A1 + ": peer-held, +1 more)" in record.splitlines()[0]
    assert "Holds: records only" in record
    assert left_out_from_message(record) == out["left_out"]


def test_the_row_that_can_land_lands_and_the_blocked_row_is_named_everywhere(halt_repo, monkeypatch):
    _seed(halt_repo, A1, B1, A2, B2)
    _declare(halt_repo, {"C1": [A1, B1], "C2": [A2, B2]})
    _peer_holds(monkeypatch, A1)

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is True and out["committed_product"] is True, out
    assert out["landed_code_writes"] == [A2, B2]
    assert out["holds"] == "code" and set(out["left_out"]) == {A1, B1}, out
    assert set(out["rows_left"]) == {"C1"}, out
    assert _head_text(halt_repo, A1) == HEAD_TEXT and _head_text(halt_repo, B1) == HEAD_TEXT
    assert _head_text(halt_repo, A2) != HEAD_TEXT and _head_text(halt_repo, B2) != HEAD_TEXT
    title = _subject(halt_repo, out["sha"])
    assert title == f"halted: land the verified code writes of {halt.RUN} (left out: {A1}: peer-held, +1 more)", title
    body = _log(halt_repo, out["sha"])
    assert "Holds: code" in body and f"Left-Out: {A1}: peer-held" in body and f"Left-Out: {B1}: row C1 lands whole" in body
    assert "Row-Left: C1: peer-held" in body


def test_a_second_commit_of_only_a_delivery_note_is_titled_records_only(halt_repo):
    _declare(halt_repo, {"C1": [NOTE]})

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert out["holds"] == "records" and "committed_product" not in out and out["left_out"] == {}, out
    title = _subject(halt_repo, out["sha"])
    assert title == f"halted: land the notes and plan files of {halt.RUN} (records only)", title
    assert "code writes" not in title
    assert "Holds: records only" in _log(halt_repo, out["sha"])
    assert _in_head(halt_repo, NOTE)


def test_code_and_a_note_go_out_as_two_commits_each_titled_for_what_it_holds(halt_repo):
    _declare(halt_repo, {"C1": [A1, NOTE]})

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is True and out["committed_product"] is True and out["holds"] == "code", out
    assert out["landed_code_writes"] == [A1]
    assert _subject(halt_repo, "HEAD") == f"halted: land the verified code writes of {halt.RUN}"
    assert _subject(halt_repo, "HEAD~1") == f"halted: land the notes and plan files of {halt.RUN} (records only)"
    assert halt._names(halt_repo, "HEAD") == [A1]
    assert halt._names(halt_repo, "HEAD~1") == [NOTE]


def test_a_failed_code_commit_names_its_files_as_left_out(halt_repo, monkeypatch):
    _declare(halt_repo, {"C1": [A1]})
    monkeypatch.setattr(land_run_halt, "_commit_deferred", lambda *_a, **_k: (None, "disk full"))

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is False and out["committed_product"] is False, out
    assert out["left_out"] == {A1: "disk full"} and out["holds"] == "records", out
    assert out["halt_commit"]["committed"] is True
    assert not _in_head(halt_repo, A1)


def test_a_finished_row_and_an_unfinished_row_sharing_a_file_both_stay_out(halt_repo):
    shared, own_one, own_two = "pkg/shared.py", "pkg/only_one.py", "pkg/only_two.py"
    _declare(halt_repo, {"C1": [shared, own_one], "C2": [shared, own_two]})

    out = halt._call(halt_repo, BLOCKED, incomplete_chunks=["C2"])

    assert set(out["left_out"]) == {shared, own_one, own_two}, out
    assert out["left_out"][own_two] == "row C2 did not finish", out
    assert set(out["rows_left"]) == {"C1", "C2"}, out
    assert not any(_in_head(halt_repo, p) for p in (shared, own_one, own_two))


def test_a_repeat_of_the_same_halt_carries_the_first_commits_contents(halt_repo, monkeypatch, frozen_marker_head):
    _seed(halt_repo, A1, B1)
    _declare(halt_repo, {"C1": [A1, B1]})
    _peer_holds(monkeypatch, A1)
    token = run_token.mint(halt_repo, halt.RUN, "run.mjs")
    halt._call(halt_repo, BLOCKED)  # the first landing records the ask's provenance into the marker
    first = halt._call(halt_repo, BLOCKED, run_token=token)
    assert first["left_out"] and first["holds"] == "records", first

    second = halt._call(halt_repo, BLOCKED, run_token=token)

    assert halt._sha(second) == halt._sha(first), (first, second)
    assert second["holds"] == "records" and second["left_out"] == first["left_out"], second
    assert second["rows_left"] == first["rows_left"] == {"C1": land_run_halt.PEER_HELD}, second


def test_a_finished_row_lands_though_a_row_that_never_started_shares_its_file(halt_repo):
    _declare(halt_repo, {"C1": [A1], "C2": [A1]})

    out = halt._call(halt_repo, BLOCKED, incomplete_chunks=["C2"])

    assert out["committed_product"] is True and out["landed_code_writes"] == [A1], out
    assert out["left_out"] == {} and out["rows_left"] == {"C2": "did not finish"}, out
    assert "Row-Left: C2: did not finish" in _log(halt_repo, out["sha"])


def _first_halt_without_landing(root) -> str:
    out = halt._call(root, {"halted": "ledger-check", "reason": "row R1 open"})
    return halt._sha(out)


def _resend(root, sha: str) -> dict:
    params = {"script_path": "run.mjs", "run_id": halt.RUN, "ledger_verdict": MET}
    return land_run_halt.resend_reply(root, params, {"committed": True, "sha": sha, "paths": []})


def test_a_resend_lands_a_rows_new_file_and_its_modified_sibling_together(halt_repo):
    _seed(halt_repo, A1)
    _declare(halt_repo, {"C1": [A1, B1]})
    sha = _first_halt_without_landing(halt_repo)
    assert not _in_head(halt_repo, B1) and _head_text(halt_repo, A1) == HEAD_TEXT

    out = _resend(halt_repo, sha)

    assert out["committed"] is True and out["committed_product"] is True, out
    assert out["landed_code_writes"] == [A1, B1] and out["holds"] == "code" and out["left_out"] == {}, out
    assert halt._names(halt_repo, out["sha"]) == [A1, B1]


def test_a_resend_lands_neither_file_when_a_peer_holds_the_modified_sibling(halt_repo, monkeypatch):
    _seed(halt_repo, A1)
    _declare(halt_repo, {"C1": [A1, B1]})
    sha = _first_halt_without_landing(halt_repo)
    _peer_holds(monkeypatch, A1)

    out = _resend(halt_repo, sha)

    assert out["committed"] is False and out["committed_product"] is False, out
    assert set(out["left_out"]) == {A1, B1} and out["left_out"][A1] == land_run_halt.PEER_HELD, out
    assert not _in_head(halt_repo, B1) and _head_text(halt_repo, A1) == HEAD_TEXT
    assert halt._git(halt_repo, "rev-parse", "HEAD").strip() == sha


def test_a_resend_with_an_unmet_ledger_lands_nothing_and_says_why(halt_repo):
    _declare(halt_repo, {"C1": [B1]})
    sha = _first_halt_without_landing(halt_repo)
    params = {"script_path": "run.mjs", "run_id": halt.RUN, "ledger_verdict": {"items": [{"id": "R1", "status": "unmet"}]}}

    out = land_run_halt.resend_reply(halt_repo, params, {"committed": True, "sha": sha, "paths": []})

    assert out["committed"] is False and out["left_out"] == {B1: land_run_halt.LEDGER_NOT_MET}, out
    assert out["rows_left"] == {"C1": land_run_halt.LEDGER_NOT_MET}, out
    assert not _in_head(halt_repo, B1)


def test_a_commits_message_is_read_without_starting_a_process(halt_repo, monkeypatch):
    import subprocess

    _seed(halt_repo, "a.py")
    sha = halt._git(halt_repo, "rev-parse", "HEAD").strip()
    expected = _log(halt_repo).strip()

    def refuse(*args, **kwargs):
        raise AssertionError(f"started a process: {args}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert expected and land_run_halt._commit_message(halt_repo, sha).strip() == expected
    assert land_run_halt._commit_message(halt_repo, "0" * 40) == ""
