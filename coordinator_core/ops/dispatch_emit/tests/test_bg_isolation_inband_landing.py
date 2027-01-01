"""A row that reported in-band (no report file) counts as run at every landing: normal land, both halt ops, prefix rows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    halted_record_commit,
    halted_record_request,
    land_run,
    land_run_halt,
    row_returns,
    terminal_commit,
)
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    HALTED_RECORD_PARAM,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.row_returns import CONSUMED_RETURNS_PARAM, persisted_path
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _git,
    _write_record,
    repo,
)
from coordinator_core.ops.dispatch_emit.unexecuted_plan_rows import message

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REVIEWED = reviewed()
PRODUCT = {"C1": "c1.py", "C2": "c2.py", "C4": "c4.py"}
REFUSAL = "This subagent's parent bg session hasn't isolated yet, so writes to the shared checkout are blocked."
INBAND_DONE = "DONE: {row}\nREPORT-INBAND:\nfiles: {path}\n"


def _inband(*rows: str) -> dict:
    return {CONSUMED_RETURNS_PARAM: {r: INBAND_DONE.format(row=r, path=PRODUCT[r]) for r in rows}}


def _row(row_id: str, wave: int) -> ManifestRow:
    return ManifestRow(
        id=row_id, agent_type="coordinator:executor", model="sonnet", brief_path=f"briefs/{row_id}.md",
        writes=(PRODUCT[row_id],), wave=wave,
    )


def _plan_rows() -> tuple[ManifestRow, ...]:
    return (_row("C1", 0), _row("C2", 0), _row("C4", 1))


def _stage_normal(root: Path, with_file: tuple[str, ...]) -> str:
    run_dir = root / RUN_DIR_ROOT / "run1"
    run_dir.mkdir(parents=True)
    (root / "reports").mkdir()
    chunks = []
    for cid, path in PRODUCT.items():
        journaled_write(root, "run1", path, f"{cid} = 1\n")
        if cid in with_file:
            (root / "reports" / f"{cid}.md").write_text(f"DONE: {cid}\n", encoding="utf-8")
        chunks.append(ChunkCommit(id=cid, title=cid, paths=(path,), report=f"reports/{cid}.md"))
    (run_dir / "commit-request.txt").write_text(render_marker(CommitRequest(chunks=tuple(chunks))) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/run1", rows=_plan_rows(), review_declared_paths=tuple(PRODUCT.values()),
        marker_path=f"{RUN_DIR_ROOT}/run1/commit-request.txt", write_baseline={p: None for p in PRODUCT.values()},
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    return f"{RUN_DIR_ROOT}/run1/manifest.json"


def _land_normal(root: Path, with_file: tuple[str, ...], **extra) -> dict:
    manifest = _stage_normal(root, with_file)
    (root / "run.mjs").write_text(f"{ASK_MANIFEST_MARKER}{manifest}\n", encoding="utf-8")
    params = {"script_path": "run.mjs", "incomplete_chunks": [], "inline_review": _REVIEWED, **extra}
    return terminal_commit._handler(params, repo_root=root / ".git")


def _committed_paths(root: Path) -> set:
    seed = _git(["rev-list", "--max-parents=0", "HEAD"], root).split()[0]
    return {line for line in _git(["log", "--name-only", "--format=", f"{seed}..HEAD"], root).splitlines() if line}


def test_mixed_file_and_inband_run_lands_every_row(repo) -> None:
    out = _land_normal(repo, ("C1", "C2"), **_inband("C4"))

    assert out["committed"] is True, out
    assert {"c1.py", "c2.py", "c4.py"} <= _committed_paths(repo)
    assert "unexecuted plan rows" not in json.dumps(out)


def test_a_row_with_neither_file_nor_inband_reply_is_still_withheld(repo) -> None:
    out = _land_normal(repo, ("C1", "C2"))

    assert not ({"c1.py", "c2.py"} & _committed_paths(repo)), out
    assert message(("C4",)) in json.dumps(out)


def test_an_inband_reply_for_another_row_does_not_free_the_missing_one(repo) -> None:
    out = _land_normal(repo, ("C1",), **_inband("C2"))

    assert message(("C4",)) in json.dumps(out), out
    assert not ({"c1.py", "c2.py"} & _committed_paths(repo))


def test_a_prefix_row_whose_claims_are_inband_lands_its_files(repo) -> None:
    (repo / "pkg").mkdir()
    chunk = ChunkCommit(id="C1", title="C1", paths=(), prefixes=("pkg/",), report="reports/C1.md")
    params = {CONSUMED_RETURNS_PARAM: {"C1": "DONE: C1\nREPORT-INBAND:\ncreated-under-prefix: pkg/made.py\n"}}
    cache: dict = {}

    row_returns.seed_report_cache(repo, [chunk], row_returns.inband_reports(params), cache)

    assert land_run_halt._own_prefix_files(repo, chunk, cache) == ["pkg/made.py"]
    assert land_run_halt._own_prefix_files(repo, chunk, {}) == []


def test_land_ops_accept_consumed_returns_on_a_success_call() -> None:
    assert any(f.name == CONSUMED_RETURNS_PARAM for f in land_run._PARAM_FIELDS)
    assert any(f.name == CONSUMED_RETURNS_PARAM for f in terminal_commit._PARAM_FIELDS)


def _stage_halted(root: Path) -> dict:
    """C1 reported in-band (no report file), C2 has a PARTIAL report; no ``incomplete_chunks``."""
    (root / "reports").mkdir()
    (root / "reports" / "C2.md").write_text("PARTIAL: C2\n", encoding="utf-8")
    chunks = tuple(
        ChunkCommit(id=cid, title=cid, paths=(PRODUCT[cid],), report=f"reports/{cid}.md") for cid in ("C1", "C2")
    )
    (root / "run.mjs").write_text(render_marker(CommitRequest(chunks=chunks)) + "\n", encoding="utf-8")
    for cid in ("C1", "C2"):
        journaled_write(root, RUN, PRODUCT[cid], f"{cid} = 1\n")
    _write_record(root, RUN)
    return {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: LEDGER, **PASSING, **_inband("C1")}


def test_halted_done_chunks_keep_an_inband_done_row_on_both_halt_ops(repo) -> None:
    params = _stage_halted(repo)

    assert [c.id for c in land_run_halt.done_chunks(repo, params)] == ["C1"]
    assert [c.id for c in halted_record_request.done_chunks(repo, params)] == ["C1"]
    bare = {k: v for k, v in params.items() if k != CONSUMED_RETURNS_PARAM}
    assert land_run_halt.done_chunks(repo, bare) == []
    assert halted_record_request.done_chunks(repo, bare) == []


def test_a_blocked_inband_row_is_not_done_on_either_halt_op(repo) -> None:
    params = _stage_halted(repo)
    params[CONSUMED_RETURNS_PARAM] = {"C1": f"BLOCKED: C1\nREPORT-INBAND:\n{REFUSAL}\nDONE: quoted\n"}

    assert land_run_halt.done_chunks(repo, params) == []
    assert halted_record_request.done_chunks(repo, params) == []


def test_terminal_commit_halt_persists_the_inband_reply_with_the_record(repo) -> None:
    params = _stage_halted(repo)
    extra = {k: v for k, v in params.items() if k not in ("script_path", "run_id", HALTED_RECORD_PARAM)}

    out = _call(repo, LEDGER, **extra)

    assert out["halt_commit"]["committed"] is True, out
    assert (repo / persisted_path(f"{RECORD_DIR_ROOT}/{RUN}")).is_file()


def test_land_run_halt_land_persists_the_inband_reply(repo) -> None:
    params = _stage_halted(repo)

    out = land_run_halt.land(repo, repo / ".git", params)

    assert out.get("nothing_to_commit") is True and out.get("refused") is None, out
    assert (repo / persisted_path(f"{RECORD_DIR_ROOT}/{RUN}")).is_file()


def test_commit_halted_record_persists_the_inband_reply(repo) -> None:
    params = _stage_halted(repo)

    out = halted_record_commit.commit_halted_record(repo, repo / ".git", params)

    assert out["halt_commit"]["committed"] is True, out
    assert (repo / persisted_path(f"{RECORD_DIR_ROOT}/{RUN}")).is_file()
