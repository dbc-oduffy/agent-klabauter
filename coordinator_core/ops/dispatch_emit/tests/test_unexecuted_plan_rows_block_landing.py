"""A staged plan row that never executed blocks the normal land from carrying the executed rows' code; the halt
commit carries no product code either way and names the unexecuted rows."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import row_returns, run_artifacts, set_aside_reports, terminal_commit
from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PRODUCT_CODE
from coordinator_core.ops.dispatch_emit.land_run import restore_unlaunched_reports, unexecuted_withholds
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)
from coordinator_core.ops.dispatch_emit.unexecuted_plan_rows import (
    WITHHOLD_REASON,
    message,
    unexecuted_plan_rows,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REVIEWED = reviewed()
EXECUTED = ("C1", "C2")
GUARDS = ("C4", "C5")
PRODUCT = {"C1": "c1.py", "C2": "c2.py", "C4": "c4.py", "C5": "c5.py"}
NAMES_GUARDS = message(GUARDS)


def _row(row_id: str, wave: int) -> ManifestRow:
    return ManifestRow(
        id=row_id, agent_type="coordinator:executor", model="sonnet", brief_path=f"briefs/{row_id}.md",
        writes=(PRODUCT.get(row_id, f"{row_id}.py"),), wave=wave,
    )


def _plan_rows() -> tuple[ManifestRow, ...]:
    return (_row("C1", 0), _row("C2", 0), _row("C4", 1), _row("C5", 1))


# -- the helper -------------------------------------------------------------------------------


def test_helper_names_staged_rows_after_the_executed_wave() -> None:
    assert unexecuted_plan_rows(_plan_rows(), ["C1", "C2"]) == ("C4", "C5")


def test_helper_counts_a_row_alongside_the_executed_wave() -> None:
    rows = (_row("C1", 0), _row("C2", 0), _row("C3", 0))
    assert unexecuted_plan_rows(rows, ["C1"]) == ("C2", "C3")


def test_helper_ignores_an_unexecuted_row_earlier_than_every_executed_row() -> None:
    rows = (_row("C1", 0), _row("C2", 1), _row("C3", 2))
    assert unexecuted_plan_rows(rows, ["C2"]) == ("C3",)


def test_helper_returns_nothing_when_no_row_executed() -> None:
    assert unexecuted_plan_rows(_plan_rows(), []) == ()


def test_helper_returns_nothing_when_every_row_executed() -> None:
    assert unexecuted_plan_rows(_plan_rows(), ["C1", "C2", "C4", "C5"]) == ()


def test_helper_treats_a_ran_and_stopped_row_as_executed() -> None:
    # Callers add halted["stopped_rows"] to the report-backed ids: a row that ran and stopped is not unexecuted.
    assert unexecuted_plan_rows(_plan_rows(), ["C1", "C2", "C4"]) == ("C5",)


def test_helper_ids_are_sorted_and_the_message_names_them() -> None:
    rows = (_row("C5", 1), _row("C1", 0), _row("C4", 1))
    assert unexecuted_plan_rows(rows, ["C1"]) == ("C4", "C5")
    assert message(("C4", "C5")) == "unexecuted plan rows: C4, C5"
    assert WITHHOLD_REASON == "unexecuted-plan-rows"


# -- normal land ------------------------------------------------------------------------------


def _stage_normal(root: Path, executed: tuple[str, ...]) -> str:
    run_dir = root / RUN_DIR_ROOT / "run1"
    run_dir.mkdir(parents=True)
    (root / "reports").mkdir()
    chunks = []
    for cid in ("C1", "C2", "C4", "C5"):
        if cid in executed:
            journaled_write(root, "run1", PRODUCT[cid], f"{cid} = 1\n")
            journaled_write(root, "run1", f"reports/{cid}.md", f"DONE: {cid}\n")
        chunks.append(ChunkCommit(id=cid, title=cid, paths=(PRODUCT[cid],), report=f"reports/{cid}.md"))
    request = CommitRequest(chunks=tuple(chunks))
    (run_dir / "commit-request.txt").write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/run1",
        rows=_plan_rows(),
        review_declared_paths=tuple(PRODUCT.values()),
        marker_path=f"{RUN_DIR_ROOT}/run1/commit-request.txt",
        write_baseline={p: None for p in PRODUCT.values()},
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    return f"{RUN_DIR_ROOT}/run1/manifest.json"


def _land_normal(root: Path, executed: tuple[str, ...]) -> dict:
    manifest = _stage_normal(root, executed)
    (root / "run.mjs").write_text(f"{ASK_MANIFEST_MARKER}{manifest}\n", encoding="utf-8")
    return terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": [], "inline_review": _REVIEWED}, repo_root=root / ".git"
    )


def _paths_committed_since_seed(root: Path) -> set:
    seed = _git(["rev-list", "--max-parents=0", "HEAD"], root).split()[0]
    out = _git(["log", "--name-only", "--format=", f"{seed}..HEAD"], root)
    return {line for line in out.splitlines() if line}


def test_normal_land_withholds_executed_rows_code_while_guard_rows_are_unexecuted(repo) -> None:
    out = _land_normal(repo, EXECUTED)

    assert not ({"c1.py", "c2.py"} & _paths_committed_since_seed(repo)), out
    assert NAMES_GUARDS in json.dumps(out), out
    assert (repo / "c1.py").exists() and (repo / "c2.py").exists()


def test_normal_land_with_every_row_executed_lands_the_code(repo) -> None:
    out = _land_normal(repo, EXECUTED + GUARDS)

    assert out["committed"] is True, out
    assert {"c1.py", "c2.py", "c4.py", "c5.py"} <= _paths_committed_since_seed(repo)
    assert "unexecuted plan rows" not in json.dumps(out)


# -- halt commit ------------------------------------------------------------------------------


def _stage_halted(root: Path, executed: tuple[str, ...]) -> None:
    from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import _marker_script

    rec = _write_record(root, RUN)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}",
        rows=_plan_rows(),
        review_declared_paths=tuple(PRODUCT.values()),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
        write_baseline={p: None for p in PRODUCT.values()},
    )
    (rec / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    reports = {}
    for cid in executed:
        journaled_write(root, RUN, PRODUCT[cid], f"{cid} = 1\n")
        reports[cid] = f"DONE: {cid}\n"
    _marker_script(root, [(cid, [PRODUCT[cid]]) for cid in ("C1", "C2", "C4", "C5")], reports)


def test_halt_commit_withholds_executed_rows_code_and_names_the_unexecuted_rows(repo) -> None:
    _stage_halted(repo, EXECUTED)

    out = _call(repo, LEDGER, **PASSING)

    assert out["halt_commit"]["committed"] is True and out["committed"] is False, out
    names = _landed(repo, out, "--name-only")
    assert run_artifacts.outcome_rel(RUN) in names
    assert "c1.py" not in names and "c2.py" not in names
    for path in ("c1.py", "c2.py"):
        assert NAMES_GUARDS in out["withheld"][path], out["withheld"]


def test_halt_commit_with_every_row_executed_lands_the_code(repo) -> None:
    # The halt commit carries run records only; the code is left for the landing commit.
    _stage_halted(repo, EXECUTED + GUARDS)

    out = _call(repo, LEDGER, **PASSING)

    assert out["halt_commit"]["committed"] is True and out["committed"] is False, out
    assert _landed(repo, out, "--name-only") == [run_artifacts.outcome_rel(RUN)]
    for path in PRODUCT.values():
        assert out["withheld"][path].startswith(HALT_PRODUCT_CODE), out["withheld"]
        assert (repo / path).is_file()
    assert out["missing_code_writes"] == sorted(PRODUCT.values()), out


def _set_aside(root: Path, row_id: str) -> None:
    (root / f"{row_id}.prior.md").write_text(f"DONE: {row_id}\n", encoding="utf-8")
    set_aside_reports.record(
        root / RECORD_DIR_ROOT / "r1", row_id, f"{row_id}.md", f"{row_id}.prior.md",
        (root / f"{row_id}.prior.md").read_bytes(),
    )


def _land(root: Path, rows) -> tuple[dict, dict]:
    request = CommitRequest(
        chunks=tuple(ChunkCommit(id=r.id, title=r.id, paths=r.writes, report=f"{r.id}.md") for r in rows)
    )
    refused = restore_unlaunched_reports(root, "r1", request, rows)
    return refused, unexecuted_withholds(root, request, rows, {"C1": "DONE: C1"}, refused)


def test_kept_and_not_run_rows_land_from_the_archive_and_a_launched_row_does_not(tmp_path) -> None:
    rows = (_row("C1", 0), replace(_row("C2", 0), kept_from="r0"), _row("C4", 1), _row("C5", 1))
    for row_id in ("C2", "C4", "C5"):
        _set_aside(tmp_path, row_id)
    record_dir = tmp_path / RECORD_DIR_ROOT / "r1"
    set_aside_reports.mark_not_run(record_dir, ["C4"])
    row_returns.write(record_dir, {"C4": "DONE: C4"})

    refused, withheld = _land(tmp_path, rows)

    assert refused == {}
    assert (tmp_path / "C2.md").is_file() and (tmp_path / "C4.md").is_file()
    assert not (tmp_path / "C5.md").exists()
    assert withheld["c5.py"] == message(("C5",))


@pytest.mark.parametrize("verdict", ["changed", "missing"])
def test_a_refused_archive_is_named_in_the_withhold(tmp_path, verdict: str) -> None:
    rows = (_row("C1", 0), _row("C4", 1))
    _set_aside(tmp_path, "C4")
    set_aside_reports.mark_not_run(tmp_path / RECORD_DIR_ROOT / "r1", ["C4"])
    archive = tmp_path / "C4.prior.md"
    archive.write_text("DONE: forged\n", encoding="utf-8") if verdict == "changed" else archive.unlink()

    _refused, withheld = _land(tmp_path, rows)

    assert not (tmp_path / "C4.md").exists()
    assert f"C4: set-aside report {verdict} (C4.prior.md)" in withheld["c4.py"]
