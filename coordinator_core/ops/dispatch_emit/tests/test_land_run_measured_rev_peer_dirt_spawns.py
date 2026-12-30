"""A shared registration file carrying a peer run's hunks at measure time judges by the run's own hunks."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git as _git_out, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_measured_tree_gate import _VERDICT, _record, _stage
from coordinator_core.ops.dispatch_emit.tests.test_land_run_met_over_footprint_breach_incident import C3_PATH, C4_PATH, LANE, LANE_TEST
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

REG = "coordinator_core/ops/_registry_map.py"
SEED = "".join(f"line{i}\n" for i in range(1, 13))
PEER_AT_BASELINE = SEED.replace("line2\n", "peer-two\n")


def _own(text: str) -> str:
    return text.replace("line10\n", "own-ten\n")


def _git(root, *args) -> None:
    git_setup.run(["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags())


def _blob(root, text) -> str:
    return git_objects.write_object(resolve_git_common_dir(root), b"blob", text.encode())


@pytest.fixture
def reg_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for cmd in (("init", "-q"), ("config", "user.email", "t@e.com"), ("config", "user.name", "t"),
                ("config", "commit.gpgsign", "false"), ("config", "core.autocrlf", "false")):
        _git(tmp_path, *cmd)
    (tmp_path / REG).parent.mkdir(parents=True)
    (tmp_path / REG).write_text(SEED, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", REG)
    _git(tmp_path, "commit", "-q", "-m", "seed")
    monkeypatch.setattr(land_run, "_head_entries", lambda r, paths: {})
    return tmp_path


def _mismatch(root, measured, landed, settled=None):
    (root / REG).write_text(landed, encoding="utf-8", newline="\n")
    record = {"blobs": {REG: _blob(root, measured)}, "removed": []}
    baseline = {REG: _blob(root, PEER_AT_BASELINE)}
    return land_run._measured_mismatch(root, record, [REG], [], settled or {}, baseline=baseline)


def test_peer_hunks_in_measured_blob_but_not_in_landed_blob_is_no_drift(reg_repo) -> None:
    measured = _own(PEER_AT_BASELINE)
    stripped = _own(SEED)
    assert _mismatch(reg_repo, measured, stripped, {REG: _blob(reg_repo, stripped)}) == []


def test_peer_hunk_added_after_measure_leaves_unchanged_own_hunks_no_drift(reg_repo) -> None:
    measured = _own(PEER_AT_BASELINE)
    landed = measured.replace("line5\n", "late-peer-five\n")
    assert _mismatch(reg_repo, measured, landed) == []


def test_late_peer_hunk_does_not_mask_a_changed_own_hunk(reg_repo) -> None:
    measured = _own(PEER_AT_BASELINE)
    landed = measured.replace("line5\n", "late-peer-five\n").replace("own-ten\n", "own-ten-changed\n")
    assert _mismatch(reg_repo, measured, landed) == [REG]


def test_run_with_no_measured_own_hunks_does_not_absorb_late_hunks(reg_repo) -> None:
    landed = PEER_AT_BASELINE.replace("line5\n", "late-peer-five\n")
    assert _mismatch(reg_repo, PEER_AT_BASELINE, landed) == [REG]


def test_own_hunk_changed_after_measure_still_refuses(reg_repo) -> None:
    measured = _own(PEER_AT_BASELINE)
    landed = measured.replace("own-ten\n", "own-ten-changed\n")
    assert _mismatch(reg_repo, measured, landed) == [REG]


def test_own_hunk_missing_from_landed_blob_still_refuses(reg_repo) -> None:
    assert _mismatch(reg_repo, _own(PEER_AT_BASELINE), PEER_AT_BASELINE) == [REG]


def test_without_a_baseline_the_whole_blob_comparison_stands(reg_repo) -> None:
    (reg_repo / REG).write_text(_own(SEED), encoding="utf-8", newline="\n")
    record = {"blobs": {REG: _blob(reg_repo, _own(PEER_AT_BASELINE))}, "removed": []}
    assert land_run._measured_mismatch(reg_repo, record, [REG], [], {}) == [REG]


def test_unmeasured_path_holding_only_peer_dirt_is_not_the_runs(reg_repo) -> None:
    baseline = {REG: _blob(reg_repo, PEER_AT_BASELINE)}
    (reg_repo / REG).write_text(PEER_AT_BASELINE, encoding="utf-8", newline="\n")
    assert land_run._peer_dirt_only(reg_repo, REG, baseline)


def test_unmeasured_path_holding_an_own_hunk_is_still_the_runs(reg_repo) -> None:
    baseline = {REG: _blob(reg_repo, PEER_AT_BASELINE)}
    (reg_repo / REG).write_text(_own(PEER_AT_BASELINE), encoding="utf-8", newline="\n")
    assert not land_run._peer_dirt_only(reg_repo, REG, baseline)
    assert not land_run._peer_dirt_only(reg_repo, REG, {})


def test_land_inner_drops_unmeasured_paths_that_hold_only_peer_dirt(halted, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH, C4_PATH])
    monkeypatch.setattr(land_run, "_peer_dirt_only", lambda root, rel, baseline: rel in {LANE, LANE_TEST})

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is True, out
    landed = set(_git_out(halted, "show", "--name-only", "--format=", out["sha"]).split())
    assert LANE_TEST not in landed


def _own_blobs_record(root, own: dict) -> None:
    rec = measured_rev_record_path(root, RUN2)
    data = json.loads(rec.read_text())
    rec.write_text(json.dumps({**data, "own_blobs": own}), encoding="utf-8")


def test_land_inner_commits_the_measured_own_blob_and_leaves_peer_hunks_in_the_worktree(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    head_text = _git_out(halted, "show", f"HEAD:{C3_PATH}")
    own_text = head_text + "own = 1\n"
    peer_text = own_text + "peer = 1\n"
    journaled_write(halted, RUN2, C3_PATH, own_text)
    (halted / C3_PATH).write_text(peer_text, encoding="utf-8", newline="\n")
    _record(halted, [C3_PATH, C4_PATH, LANE, LANE_TEST])
    own_blob = _blob(halted, own_text)
    _own_blobs_record(halted, {C3_PATH: own_blob})

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is True, out
    assert _git_out(halted, "rev-parse", f"{out['sha']}:{C3_PATH}").strip() == own_blob
    assert (halted / C3_PATH).read_text(encoding="utf-8") == peer_text
    assert C3_PATH in _git_out(halted, "status", "--porcelain", "--", C3_PATH)


def test_land_inner_without_own_blobs_still_commits_the_whole_worktree_blob_of_the_run(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    run_text = _git_out(halted, "show", f"HEAD:{C3_PATH}") + "extra = 1\n"
    journaled_write(halted, RUN2, C3_PATH, run_text)
    _record(halted, [C3_PATH, C4_PATH, LANE, LANE_TEST])

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is True, out
    assert _git_out(halted, "rev-parse", f"{out['sha']}:{C3_PATH}").strip() == _blob(halted, run_text)


def test_land_inner_still_refuses_unmeasured_paths_that_are_not_peer_dirt(halted, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH, C4_PATH])
    monkeypatch.setattr(land_run, "_peer_dirt_only", lambda root, rel, baseline: rel == LANE)

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is False and out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert out["paths"] == [LANE_TEST]
