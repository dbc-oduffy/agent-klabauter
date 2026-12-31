"""A refire restores a halted run's evicted own files before its workers and review read the tree, with or without a withheld delta."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, halt_tree_evict as hte, halted_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.restore_evicted_op import _handler
from coordinator_core.ops.dispatch_emit.tests.test_resume_restore_evicted_reaches_engine import (  # noqa: F401
    REL,
    RUN as RESUME_RUN,
    repo as resume_repo,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261211T000000-aaaaaa"
MOD = "src/m.py"
TEST = "tests/test_m.py"
SHARED = "src/shared.py"
MOD_SRC = b"VALUE = 7\n"
TEST_SRC = b"from src.m import VALUE\n\n\ndef test_value():\n    assert VALUE == 7\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def world(tmp_path: Path, monkeypatch) -> Path:
    """A repo whose halted run evicted its new module, its new test and a tracked file, then the tree was parked back to HEAD."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n", encoding="utf-8")
    (root / SHARED).parent.mkdir(parents=True)
    (root / SHARED).write_bytes(b"shared = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    (root / MOD).write_bytes(MOD_SRC)
    (root / TEST).parent.mkdir(parents=True)
    (root / TEST).write_bytes(TEST_SRC)
    (root / SHARED).write_bytes(b"shared = 2\n")
    rec = record_dir(root, RUN)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "manifest.json").write_text(
        json.dumps({"rows": [], "doc_writes": [], "review_declared_paths": [MOD, TEST, SHARED]}), encoding="utf-8"
    )
    hte.evict(root, rec, [MOD, TEST, SHARED])
    (root / MOD).unlink()
    (root / TEST).unlink()
    (root / SHARED).write_bytes(b"shared = 1\n")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    return root


def test_an_evicted_new_module_with_no_withheld_delta_is_restored_to_its_union_image(world: Path) -> None:
    out = hte.restore_own_delta(world, record_dir(world, RUN), RUN)

    assert out[MOD] == {"status": "restored"} and out[TEST] == {"status": "restored"}
    assert (world / MOD).read_bytes() == MOD_SRC and (world / TEST).read_bytes() == TEST_SRC


def test_an_evicted_tracked_path_with_no_recoverable_image_is_skipped_with_its_reason_never_left_silent(world: Path) -> None:
    out = hte.restore_own_delta(world, record_dir(world, RUN), RUN)

    assert out[SHARED]["status"] == "skipped" and out[SHARED]["reason"] == "missing-own-delta"
    assert (world / SHARED).read_bytes() == b"shared = 1\n"


def test_a_restore_that_reports_restored_wrote_exactly_the_union_image(world: Path) -> None:
    out = _handler({"run_id": RUN}, world)

    assert out["paths"][MOD]["status"] == "restored"
    assert blob_sha((world / MOD).read_bytes()) == blob_sha(MOD_SRC)


def test_a_second_restore_finds_the_files_already_restored(world: Path) -> None:
    hte.restore_own_delta(world, record_dir(world, RUN), RUN)

    out = hte.restore_own_delta(world, record_dir(world, RUN), RUN)

    assert out[MOD] == {"status": "already-restored"} and out[TEST] == {"status": "already-restored"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_composed_resume_script_restores_before_its_first_leg_with_no_withheld_delta_file(resume_repo: Path) -> None:
    rd = record_dir(resume_repo, RESUME_RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha="a" * 40)
    (rd / EVICTED_FILE).write_text("{}", encoding="utf-8")

    reply = halt_pauses.resume_paused({"run_id": RESUME_RUN}, resume_repo)
    script = Path(reply["script_path"]).read_text(encoding="utf-8")

    assert reply["exit_code"] == 0, reply
    assert re.search(r"dispatch\.restore_evicted", script)
    assert script.index("dispatch.restore_evicted") < script.index("phase('")


def test_a_resume_with_no_evicted_file_composes_no_restore_step(resume_repo: Path) -> None:
    rd = record_dir(resume_repo, RESUME_RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha="a" * 40)

    reply = halt_pauses.resume_paused({"run_id": RESUME_RUN}, resume_repo)

    assert "dispatch.restore_evicted" not in Path(reply["script_path"]).read_text(encoding="utf-8")
