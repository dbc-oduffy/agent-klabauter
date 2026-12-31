"""Pre-stage dirt that an older, non-peer run of the same owner session journaled or recorded is explained; dirt of
another session, or that no run recorded, still refuses `pre-stage-dirt`."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, own_hunk_candidate as ohc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PATH = "tests/big.py"
RUN = "warp-2026-12-17-x-aaaaaa-20261217T052903-a4eff4"
OLD = "warp-2026-12-10-y-bbbbbb-20261210T123300-f3e1de"


def _body(middle: str = "m", extra: str = "") -> bytes:
    rows = [f"head_{i} = {i}" for i in range(600)] + [f"{middle}_{i} = {i}" for i in range(300)]
    rows += [extra] if extra else []
    rows += [f"tail_{i} = {i}" for i in range(600)]
    return ("\n".join(rows) + "\n").encode()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from coordinator_core.win_portability import no_console_creationflags

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)

    def git(*args, data=None):
        return git_setup.run(["git", *args], cwd=str(root), input=data, capture_output=True, check=True,
                              **no_console_creationflags()).stdout.decode().strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "core.autocrlf", "false")
    (root / PATH).write_bytes(_body())
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    return root, git


def _stage(root, run_id, session, pre_blob=None, git=None):
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run-stage.json").write_text(json.dumps({"session_id": session, "submitter_session_id": session}), encoding="utf-8")
    if pre_blob is not None:
        sha = git("hash-object", "-w", "--stdin", data=pre_blob)
        (rdir / "stage-dirt.json").write_text(json.dumps({"pre_stage": {PATH: sha}}), encoding="utf-8")
    return rdir


def _record(root, git, rdir, data):
    sha = git("hash-object", "-w", "--stdin", data=data)
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: sha}}}}), encoding="utf-8")


def _age_out(root, old_dir, newer=70):
    """`old_dir` becomes older than `newer` other run dirs: past the peer window, inside the same-session one."""
    past = time.time() - 100000
    os.utime(old_dir, (past, past))
    for i in range(newer):
        (root / RECORD_DIR_ROOT / f"filler-run-{i:03d}").mkdir(parents=True, exist_ok=True)


def _setup(repo, old_session, old_text=None, old_blob=None):
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    _stage(root, RUN, "S1", pre_blob=pre, git=git)
    _record(root, git, root / RECORD_DIR_ROOT / RUN, tree)
    old = _stage(root, OLD, old_session)
    if old_text is not None:
        journal.append(old, PATH, "write", "", old_text.decode())
    if old_blob is not None:
        _record(root, git, old, old_blob)
    _age_out(root, old)
    return root, pre, tree


@pytest.mark.spawns_process
def test_a_non_peer_same_session_run_is_not_a_peer(repo):
    root, _pre, _tree = _setup(repo, "S1", old_text=_body("own", extra="x = 1"))
    assert OLD not in ohc._peer_dirs(root, RUN, PATH)


@pytest.mark.spawns_process
def test_pre_stage_lines_an_older_same_session_run_journaled_are_explained(repo):
    root, pre, tree = _setup(repo, "S1", old_text=_body("own", extra="x = 1"))
    start = time.process_time()
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert time.process_time() - start < 0.5
    assert res == {"bytes": tree, "excluded": []}


@pytest.mark.spawns_process
def test_pre_stage_lines_an_older_same_session_run_recorded_are_explained(repo):
    root, pre, tree = _setup(repo, "S1", old_blob=_body("own", extra="x = 1"))
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res == {"bytes": tree, "excluded": []}


@pytest.mark.spawns_process
def test_a_journal_of_another_owner_session_still_refuses(repo):
    root, pre, tree = _setup(repo, "S2", old_text=_body("own", extra="x = 1"))
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and res["unexplained"] > 0


@pytest.mark.spawns_process
def test_a_pre_stage_line_no_run_recorded_still_refuses(repo):
    root, pre, tree = _setup(repo, "S1", old_text=_body("own"))
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and res["unexplained"] == 1


@pytest.mark.spawns_process
def test_a_same_session_journal_equal_to_the_tree_explains_nothing(repo):
    root, pre, tree = _setup(repo, "S1", old_text=_body("own", extra="x = 1") + b"y = 2\n")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


@pytest.mark.spawns_process
def test_pre_stage_lines_the_runs_own_journal_wrote_are_explained(repo):
    """755d8c: an unrecorded copy restored its earlier fires' edits; its own journal still holds them."""
    root, pre, tree = _setup(repo, "S2")
    journal.append(root / RECORD_DIR_ROOT / RUN, PATH, "write", "", pre.decode())
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res == {"bytes": tree, "excluded": []}


def _composite(repo, old_session):
    """`x = 1` before the stage: an older run wrote the file with `x = `, this run's journal completes it; no single
    entry holds the line, and the diff is too coarse to split."""
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    _stage(root, RUN, "S1", pre_blob=pre, git=git)
    _record(root, git, root / RECORD_DIR_ROOT / RUN, tree)
    old = _stage(root, OLD, old_session)
    journal.append(old, PATH, "write", "", _body("own", extra="x = ").decode())
    journal.append(root / RECORD_DIR_ROOT / RUN, PATH, "edit", " = \n", " = 1\n")
    _age_out(root, old)
    return root, tree


@pytest.mark.spawns_process
def test_a_line_built_by_edits_of_two_same_session_runs_is_explained_by_their_replay(repo):
    """Example-Game-Repo 755d8c manifest-schema.ts: one line built by three edits from three runs of one session."""
    root, tree = _composite(repo, "S1")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res == {"bytes": tree, "excluded": []}


@pytest.mark.spawns_process
def test_a_replay_needing_another_sessions_edit_still_refuses(repo):
    root, tree = _composite(repo, "S2")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


@pytest.mark.spawns_process
def test_pre_stage_lines_an_em_hand_edit_recorded_equal_to_the_tree_are_explained(repo):
    """Example-Game-Repo 6c9fe2: the hand edit's blob is the tree; only the hand-edit record credits those pre-stage lines."""
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    rdir = _stage(root, RUN, "S1", pre_blob=pre, git=git)
    _record(root, git, rdir, tree)
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["refused"] == ohc.PRE_STAGE_DIRT
    sha = git("hash-object", "-w", "--stdin", data=tree)
    (rdir / hand_edit_record.HAND_EDITS_FILE).write_text(
        json.dumps({"kind": hand_edit_record.HAND_EDIT_KIND, "path": PATH, "blob": sha}) + "\n", encoding="utf-8")
    assert ohc.candidate(root, RUN, PATH, _body(), tree, declared=True) == {"bytes": tree, "excluded": []}


@pytest.mark.spawns_process
def test_a_departed_halted_sibling_whose_stage_diff_is_too_coarse_still_refuses_and_is_named(repo, monkeypatch):
    """The pre-stage blob replaced 300 HEAD lines: reverting them cannot be proved, so the refusal stands and
    names the halted run instead of calling the lines hand edits."""
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (False, "test"))
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    _stage(root, RUN, "S1", pre_blob=pre, git=git)
    _record(root, git, root / RECORD_DIR_ROOT / RUN, tree)
    old = _stage(root, OLD, "S2")
    _record(root, git, old, pre)
    (old / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and OLD in res["inherited"]
