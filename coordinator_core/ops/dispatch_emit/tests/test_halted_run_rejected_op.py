"""dispatch.close_halted_run_rejected: EM-declared rejected close of a halted run."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_withheld_index, kept_work
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_rejected as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-x-20261026T000000-abcdef"
HALT_AT = "2026-01-10T00:00:00Z"
POST_HALT = "2026-01-20T00:00:00Z"
REASON = "only loosened tests to tolerate stray files"


def _git(repo: Path, *args: str, stdin: str | None = None, date: str | None = None) -> str:
    env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else None
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args], cwd=str(repo),
        check=True, capture_output=True, text=True, input=stdin, env=env, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict, date: str = POST_HALT) -> str:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-q", "-m", "c", date=date)
    return _git(repo, "rev-parse", "HEAD")


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text)


@pytest.fixture
def halted(tmp_path: Path) -> tuple[Path, Path]:
    """A repo with a halted RUN withholding a.txt and b.txt; both unchanged at HEAD since the halt anchor."""
    _git(tmp_path, "init", "-q")
    base = _commit(tmp_path, {"a.txt": "a0", "b.txt": "b0"}, date="2026-01-01T00:00:00Z")
    record = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted=RUN, sizing_rel=None, run_base_sha=base)
    ask_contract.write_run_stage_at(record, "halted", now=HALT_AT)
    halted_run.record_withheld(record, {"a.txt": "kept", "b.txt": "kept"})
    kept_work.write(record, {"c": {"paths": {"a.txt": _blob(tmp_path, "a-kept"), "b.txt": _blob(tmp_path, "b-kept")}}}, None)
    return tmp_path, record


def _call(root, rejected, reason=REASON):
    return op._handler({"run_id": RUN, "rejected_paths": rejected, "reason": reason}, root)


def _indexed(root) -> bool:
    return (root / halted_withheld_index.INDEX_DIR / f"{RUN}.json").is_file()


def _unchanged(root, record, before) -> None:
    assert (record / halted_run.HALTED_FILE).read_text(encoding="utf-8") == before
    assert _indexed(root)


def test_rejected_paths_equal_to_anchor_close_run_and_release_index(halted) -> None:
    root, record = halted
    assert _indexed(root)
    reply = _call(root, ["a.txt", "b.txt"])
    assert reply["ok"] is True and reply["reason"] == REASON
    assert {d["disposition"] for d in reply["dispositions"].values()} == {"rejected"}
    marker = halted_run._read(record)
    assert marker["status"] == halted_run.STATUS_CLOSED
    assert marker["closed"]["reason"] == REASON and marker["closed"]["disposition"] == "rejected"
    assert marker[halted_run.PATH_DISPOSITIONS_FIELD] == reply["dispositions"]
    assert not _indexed(root)


def test_ok_close_lands_closure_commit_with_run_closed_trailer(halted):
    root, record = halted
    base = halted_run._read(record)["run_base_sha"]
    reply = _call(root, ["a.txt", "b.txt"])
    assert reply["ok"] is True and reply["records_commit"] == _git(root, "rev-parse", "HEAD")
    rel = (record / halted_run.HALTED_FILE).relative_to(root).as_posix()
    assert rel in _git(root, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert f"Checkpoint-Run-Closed: {base}" in _git(root, "log", "-1", "--format=%B", "HEAD")


def test_refused_close_leaves_head_unchanged(halted):
    root, record = halted
    head = _git(root, "rev-parse", "HEAD")
    reply = _call(root, ["a.txt"])
    assert reply["ok"] is False and "records_commit" not in reply
    assert _git(root, "rev-parse", "HEAD") == head


def test_mixed_rejected_and_landed_closes(halted):
    root, record = halted
    _commit(root, {"b.txt": "b-kept"})
    reply = _call(root, ["a.txt"])
    assert reply["ok"] is True
    assert reply["dispositions"]["a.txt"]["disposition"] == "rejected"
    assert reply["dispositions"]["b.txt"]["disposition"] == "landed"
    assert not _indexed(root)


def test_unrejected_path_hand_landed_with_a_different_blob_closes_superseded(halted) -> None:
    # 124b4d: the EM hand-landed the kept SKILL.md edit, but HEAD's blob is not byte-equal to the kept blob.
    root, record = halted
    sha = _commit(root, {"b.txt": "b-kept-as-landed"})
    reply = _call(root, ["a.txt"])
    assert reply["ok"] is True, reply
    assert reply["dispositions"]["b.txt"] == {"disposition": "superseded", "sha": sha}
    assert not _indexed(root)


def test_rejected_path_changed_at_head_refuses_naming_path(halted) -> None:
    root, record = halted
    _commit(root, {"a.txt": "a-later"})
    before = (record / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    reply = _call(root, ["a.txt", "b.txt"])
    assert reply["ok"] is False and "a.txt" in reply["error"] and "b.txt" not in reply["error"]
    _unchanged(root, record, before)


def test_unrejected_untouched_path_refuses(halted) -> None:
    root, record = halted
    before = (record / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    reply = _call(root, ["a.txt"])
    assert reply["ok"] is False and "b.txt" in reply["error"]
    _unchanged(root, record, before)


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_reason_is_required(halted, reason) -> None:
    root, record = halted
    before = (record / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    reply = _call(root, ["a.txt", "b.txt"], reason=reason)
    assert reply["ok"] is False and "reason" in reply["error"]
    _unchanged(root, record, before)


def test_rejected_paths_required_and_must_be_withheld(halted) -> None:
    root, record = halted
    before = (record / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    assert _call(root, [])["ok"] is False
    reply = _call(root, ["a.txt", "zzz.txt"])
    assert reply["ok"] is False and "zzz.txt" in reply["error"]
    _unchanged(root, record, before)


def test_non_halted_run_refuses(halted) -> None:
    root, record = halted
    assert _call(root, ["a.txt", "b.txt"])["ok"] is True
    reply = _call(root, ["a.txt", "b.txt"])
    assert reply["ok"] is False and "closed" in reply["error"]


@pytest.fixture
def unstarted(tmp_path: Path) -> tuple[Path, Path]:
    """A repo with a RUN halted dependents_unstarted that withholds nothing."""
    _git(tmp_path, "init", "-q")
    base = _commit(tmp_path, {"a.txt": "a0"}, date="2026-01-01T00:00:00Z")
    record = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(
        record, halted=ask_contract.HALT_DEPENDENTS_UNSTARTED, sizing_rel=None, run_base_sha=base, reason="C2 held on C1",
    )
    ask_contract.write_run_stage_at(record, "halted", now=HALT_AT)
    return tmp_path, record


def test_zero_withheld_dependents_unstarted_closes_rejected_without_rejected_paths(unstarted) -> None:
    root, record = unstarted
    reply = op._handler({"run_id": RUN, "reason": REASON}, root)
    assert reply["ok"] is True and reply["dispositions"] == {} and reply["reason"] == REASON
    marker = halted_run._read(record)
    assert marker["status"] == halted_run.STATUS_CLOSED
    assert marker["closed"]["reason"] == REASON and marker["closed"]["disposition"] == "rejected"
    assert marker[halted_run.PATH_DISPOSITIONS_FIELD] == {}
    assert not _indexed(root)


def test_zero_withheld_still_refuses_a_named_rejected_path(unstarted) -> None:
    root, record = unstarted
    before = (record / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    reply = op._handler({"run_id": RUN, "rejected_paths": ["a.txt"], "reason": REASON}, root)
    assert reply["ok"] is False and "a.txt" in reply["error"]
    assert (record / halted_run.HALTED_FILE).read_text(encoding="utf-8") == before


def test_zero_withheld_live_successor_refuses(unstarted, monkeypatch: pytest.MonkeyPatch) -> None:
    root, record = unstarted
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    monkeypatch.setattr(halted_run_landed, "_live_successor", lambda r, run: "warp-live-1")
    reply = op._handler({"run_id": RUN, "reason": REASON}, root)
    assert reply["ok"] is False and "warp-live-1" in reply["error"]
    assert halted_run._read(record)["status"] == halted_run.STATUS_HALTED


def test_zero_withheld_non_halted_run_refuses(unstarted) -> None:
    root, _ = unstarted
    assert op._handler({"run_id": RUN, "reason": REASON}, root)["ok"] is True
    reply = op._handler({"run_id": RUN, "reason": REASON}, root)
    assert reply["ok"] is False and "closed" in reply["error"]


def test_resumed_run_with_no_live_successor_closes_rejected_with_superseded_rest(halted, monkeypatch) -> None:
    """A resumed run whose successor also halted closes rejected; its overwritten paths classify superseded."""
    import json

    from coordinator_core.ops.dispatch_emit import run_token

    root, record = halted
    halted_run._write(record, {**halted_run._read(record), "status": halted_run.STATUS_RESUMED})
    kept_work.write(record, {"c": {"paths": {}}}, None)
    prints = {"a.txt": _blob(root, "a-kept"), "b.txt": _blob(root, "b-kept")}
    (record / "withheld-prints.json").write_text(json.dumps(prints), encoding="utf-8")
    _commit(root, {"b.txt": "b-later"})
    monkeypatch.setattr(run_token, "live_records", lambda r: iter([]))
    reply = _call(root, ["a.txt"])
    assert reply["ok"] is True, reply
    assert reply["dispositions"]["a.txt"]["disposition"] == "rejected"
    assert reply["dispositions"]["b.txt"]["disposition"] == halted_run.DISPOSITION_SUPERSEDED
    assert halted_run._read(record)["status"] == halted_run.STATUS_CLOSED
