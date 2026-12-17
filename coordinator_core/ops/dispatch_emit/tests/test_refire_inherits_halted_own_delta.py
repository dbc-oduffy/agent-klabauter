"""A refire that mints a fresh run id carries the halted predecessor's unlanded own-delta into its acceptance
overlay and its commit pathset (`own_delta_detail`); a path dirty before the chain began stays foreign and a
landed predecessor contributes nothing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_record as hrr, halted_run, run_write_prints
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo

pytestmark = pytest.mark.spawns_process

SIZING = "state/sizings/2026-12-10-slice.yaml"
RUN_A = "warp-2026-12-10-slice-20261210T100000-aaaaaa"
OLD_ENGINE, NEW_ENGINE = "a" * 40, "b" * 40
MOD = "pkg/mod.py"
UNRELATED = "pkg/unrelated.py"
HEAD_MOD = "def old():\n    return 1\n"
A_MOD = "def old():\n    return 1\n\n\ndef added():\n    return 2\n"


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git repo at HEAD with `pkg/mod.py`, a sizing-bound run A that edited it (print recorded) and halted
    under an older engine stamp, and `pkg/unrelated.py` dirty before the chain began."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = seed_repo(tmp_path / "repo")
    _put(root, ".gitignore", "state/\nscratch/\n.coordinator-local/\n")
    _put(root, "pkg/__init__.py", "")
    _put(root, MOD, HEAD_MOD)
    _put(root, UNRELATED, "U = 1\n")
    _git(["add", ".gitignore", "pkg"], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    (root / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(
        ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
    )
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-12-10")
    (root / SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    _put(root, UNRELATED, "U = 2  # dirty before the chain began\n")
    monkeypatch.setattr(hrr, "engine_sha", lambda: OLD_ENGINE)
    halted_run.write_halt_marker(record_dir(root, RUN_A), halted="x", sizing_rel=SIZING)
    _put(root, MOD, A_MOD)
    run_write_prints.record(root, RUN_A, [MOD])
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW_ENGINE)
    return root


def _refire(root: Path) -> str:
    reply = _dispatch_emit({"ask": True, "sizing_path": SIZING, "target_root": str(root)})
    assert "error" not in reply, reply
    assert reply["run_id"] != RUN_A, "the refire must take the fresh-mint path"
    run_b = reply["run_id"]
    manifest = record_dir(root, run_b) / "manifest.json"
    manifest.write_text(json.dumps({"review_declared_paths": []}), encoding="utf-8", newline="\n")
    return run_b


def test_the_refire_records_the_halted_unlanded_run_as_resumed_from(repo: Path) -> None:
    run_b = _refire(repo)

    run = json.loads((record_dir(repo, run_b) / "run.json").read_text(encoding="utf-8"))

    assert run.get("resumed_from") == RUN_A, run


def test_the_refires_acceptance_overlay_carries_the_halted_runs_edit_at_worktree_bytes(repo: Path) -> None:
    run_b = _refire(repo)

    paths, overrides = test_leg_run._declared_overlay(repo, run_b)

    assert MOD in paths, paths
    assert (repo / MOD).read_bytes() == A_MOD.encode("utf-8")
    assert MOD not in overrides or overrides[MOD] == A_MOD.encode("utf-8"), overrides


def test_the_refires_commit_pathset_names_the_halted_runs_edit(repo: Path) -> None:
    run_b = _refire(repo)

    paths, _overrides, _excluded = cov.own_delta_detail(repo, run_b, [])

    assert MOD in paths, paths


def test_a_path_dirty_before_the_chain_began_stays_foreign_in_the_refires_overlay(repo: Path) -> None:
    run_b = _refire(repo)

    overlay, _overrides = test_leg_run._declared_overlay(repo, run_b)
    pathset, _ov, _excluded = cov.own_delta_detail(repo, run_b, [])

    assert UNRELATED not in overlay and UNRELATED not in pathset, (overlay, pathset)


def test_a_landed_predecessor_contributes_nothing_to_the_refires_delta(repo: Path) -> None:
    _git(["add", MOD], repo)
    _git(["commit", "-q", "-m", "land run A"], repo)
    run_b = _refire(repo)

    overlay, overrides = test_leg_run._declared_overlay(repo, run_b)
    pathset, _ov, _excluded = cov.own_delta_detail(repo, run_b, [])

    assert MOD not in overlay and MOD not in pathset and MOD not in overrides, (overlay, pathset)
