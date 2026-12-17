"""A halt commit never stages or force-adds a path the target repo's ignore rules exclude."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_FILES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
CROSS_BOX = tuple(f"{RUN_DIR}/{name}" for name in CROSS_BOX_RECORD_FILES)
REWRITTEN = b'{"rewritten": true}\n'


def _exclude(root, *lines: str) -> None:
    (root / ".git" / "info" / "exclude").write_text("\n".join([".coordinator-local/", *lines]) + "\n", encoding="utf-8")


def _force_track_run_dir(root) -> None:
    """The witness shape: run-dir cross-box records tracked despite the ignore rule, then rewritten and write-printed by the run."""
    rec = _write_record(root, RUN, ("ask.md", *CROSS_BOX_RECORD_FILES))
    _git(["add", "-f", *CROSS_BOX], root)
    _git(["commit", "-q", "-m", "force-tracked records"], root)
    for path in CROSS_BOX:
        (root / path).write_bytes(REWRITTEN)
    prints = {path: blob_sha(REWRITTEN) for path in CROSS_BOX}
    (rec / "write_prints.json").write_text(json.dumps(prints), encoding="utf-8")


def test_a_repo_ignoring_state_warp_gets_a_halt_commit_with_no_state_warp_path(repo):
    _exclude(repo, "state/warp/")
    _force_track_run_dir(repo)

    out = _call(repo)

    landed = set(_landed(repo, out, "--name-only")) if out.get("committed") else set()
    assert not {p for p in landed if p.startswith(RECORD_DIR_ROOT + "/")}, out


def test_a_repo_un_ignoring_the_cross_box_files_still_lands_them(repo):
    _exclude(repo, "state/warp/*/*", *(f"!state/warp/*/{name}" for name in CROSS_BOX_RECORD_FILES))
    _force_track_run_dir(repo)

    out = _call(repo)

    assert out["committed"] is True, out
    landed = set(_landed(repo, out, "--name-only"))
    assert f"{RUN_DIR}/halted.json" in landed, out
    assert {p for p in landed if p.startswith(RUN_DIR + "/")} == set(CROSS_BOX)
