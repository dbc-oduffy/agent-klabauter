"""End-to-end replay of run a3ccec: a path an earlier finished row created, outside the footprint of the row a
`workflow.revise` note sent to it, is neither refused by the row's prompt, withheld at landing, nor a replan halt.
Only an edit-guarded (doctrine) path still blocks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit, halt_refire, in_run_widen
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    LEG_FOOTPRINT_FILE,
    OUTSIDE_ROW_FOOTPRINT,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import (  # noqa: F401
    RUN2,
    _second_run,
    halted,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import (  # noqa: F401
    DLV,
    PLAN,
    RUN,
    _git,
    _write,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_met_refire_lands_its_own_product_changes import (
    _composed,
    _terminal,
)
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow

PRODUCER = "scripts/lib/producer_box.py"
C4_OWN = "a.py"
GUARDED = "AGENTS.md"
STOP_CLAUSE = "MUST NOT create or modify any file outside this footprint"
REVISE_RUN = "warp-2026-12-01-x-75f803-20261201T101437-1e48f4"
_PLAN = "docs/plans/p.md"


@pytest.fixture(autouse=True)
def _private_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal commit writes a commit-clone cache under the temp root; keep it out of the session Temp."""
    import tempfile

    scratch = tmp_path / "scratch-temp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("TMPDIR", str(scratch))


def _c4() -> WaveRow:
    return WaveRow(
        id="C4", title="t", surface=C4_OWN, writes=[C4_OWN], reads=[], depends_on=[], change_kind="code-edit",
    )


def test_the_c4_prompt_has_no_footprint_stop_and_names_the_edit_guarded_stop() -> None:
    contract = emit._row_return_contract(_c4(), _PLAN)
    assert STOP_CLAUSE not in contract
    assert C4_OWN in contract
    assert "edit-guarded" in contract and "BLOCKED" in contract


@pytest.fixture
def revise_repo(tmp_path: Path) -> Path:
    """A staged run whose rows declare only C4's own path, with the file C1 created already on disk."""
    (tmp_path / ".git").mkdir()
    for rel in (C4_OWN, PRODUCER, GUARDED):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    rl.start(tmp_path, REVISE_RUN)
    manifest = {"doc_writes": [], "rows": [{"id": "C4", "writes": [C4_OWN], "writes_under": []}]}
    (rl.run_dir(tmp_path, REVISE_RUN) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_a_revise_note_naming_the_file_widens_and_never_refuses(revise_repo: Path) -> None:
    reply = rl._handler(
        {"run_id": REVISE_RUN, "verbatim": f"C4 must also edit {PRODUCER}"}, repo_root=revise_repo
    )
    assert [r for r in reply["refused"] if r.get("input") == "verbatim"] == []
    assert PRODUCER in in_run_widen.widened_paths(rl.run_dir(revise_repo, REVISE_RUN))


def test_a_revise_note_naming_a_doctrine_file_still_refuses(revise_repo: Path) -> None:
    outcome: dict = {}
    rl.revise(revise_repo, REVISE_RUN, verbatim=f"widen the footprint to {GUARDED}", outcome=outcome)
    assert outcome["verbatim_refused"]["paths"] == [GUARDED]
    assert GUARDED not in in_run_widen.widened_paths(rl.run_dir(revise_repo, REVISE_RUN))


def _resume(root: Path) -> dict:
    return {**_composed(root), "run_id": RUN}


def _stage_refire(root: Path, *, extra: str) -> str:
    token = _second_run(root)
    paths = {"C1": (extra,), "C4": (C4_OWN,)}
    marker = f"{RUN_DIR_ROOT}/{RUN2}/commit-request.txt"
    _write(
        root, marker,
        render_marker(CommitRequest(
            chunks=tuple(ChunkCommit(id=i, title="t", paths=p) for i, p in paths.items()),
            deliverable_id=DLV, plan_path=PLAN,
        )) + "\n",
    )
    rows = tuple(
        ManifestRow(id=i, agent_type="x", model="m", brief_path=f"briefs/{i}.md", writes=p, wave=0)
        for i, p in paths.items()
    )
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN2}", rows=rows, review_declared_paths=(), marker_path=marker,
    ).to_json()
    manifest["head_sha"] = _git(root, "rev-parse", "HEAD").strip()
    _write(root, f"{RUN_DIR_ROOT}/{RUN2}/manifest.json", json.dumps(manifest))
    target = record_dir(root, RUN2) / LEG_FOOTPRINT_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"action": "dispatch", "writes": [C4_OWN]}), encoding="utf-8")
    _write(root, C4_OWN, "a = 2\n")
    _write(root, extra, "x = 2\n")
    return token


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_resume_landing_commits_the_file_c1_created_and_leaves_no_replan_halt(halted) -> None:  # noqa: F811
    resume = _resume(halted)
    token = _stage_refire(halted, extra=PRODUCER)

    out = _terminal(halted, token, resume)

    assert out["committed"] is True, out
    assert "footprint_breach" not in out
    landed = set(_git(halted, "show", "--name-only", "--format=", out["sha"]).split())
    assert {C4_OWN, PRODUCER} <= landed
    assert OUTSIDE_ROW_FOOTPRINT not in _git(halted, "show", "-s", "--format=%B", out["sha"])
    assert PRODUCER in in_run_widen.widened_paths(halted / RUN_DIR_ROOT / RUN2)
    assert halt_refire.replan_halt_kind(out) is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_resume_landing_still_withholds_a_doctrine_file(halted) -> None:  # noqa: F811
    _write(halted, GUARDED, "seed\n")
    _git(halted, "add", GUARDED)
    _git(halted, "commit", "-m", "seed doctrine")
    resume = _resume(halted)
    token = _stage_refire(halted, extra=GUARDED)

    out = _terminal(halted, token, resume)

    assert out["footprint_breach"] == [GUARDED], out
    landed = set(_git(halted, "show", "--name-only", "--format=", out["sha"]).split())
    assert C4_OWN in landed and GUARDED not in landed, out
    assert f"{GUARDED} {OUTSIDE_ROW_FOOTPRINT}" in _git(halted, "show", "-s", "--format=%B", out["sha"])
