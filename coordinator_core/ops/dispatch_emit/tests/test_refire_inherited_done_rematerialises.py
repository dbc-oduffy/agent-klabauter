"""A refire that inherits a predecessor's DONE row puts its evicted bytes back before a dependent row is staged."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

pytestmark = [pytest.mark.spawns_process]

PLAN_REL = "docs/plans/p.md"
PARENT = "warp-2026-12-10-x-aaaaaa-20261210T110000-222222"
RUN = "warp-2026-12-10-x-aaaaaa-20261210T120000-333333"
OLD = b"old\n"
NEW = b"new\n"


def _row(rid: str, after: str = "") -> str:
    dep = f"  depends_on:\n  - chunk: {after}\n    gate_kind: output-consumption-runtime\n    note: reads it\n" if after else ""
    return (
        f"- id: {rid}\n  title: t{rid}\n  change_kind: doc-edit\n  surface: pkg/{rid}.md\n"
        f"  writes:\n    - pkg/{rid}.md\n{dep}"
    )


def _repo(tmp_path: Path, *, evicted: bool) -> Path:
    repo = seed_repo(tmp_path / "repo")
    (repo / "pkg").mkdir()
    for rid in ("C2", "C3", "C4"):
        (repo / "pkg" / f"{rid}.md").write_bytes(OLD)
    rows = _row("C2") + _row("C3", after="C2") + _row("C4")
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n", encoding="utf-8", newline="\n")
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "plan"], repo)
    pred = record_dir(repo, PARENT)
    pred.mkdir(parents=True)
    (pred / "run.json").write_text("{}", encoding="utf-8")
    (pred / "manifest.json").write_text(json.dumps({"review_declared_paths": ["pkg/C2.md"]}), encoding="utf-8")
    (repo / "pkg/C2.md").write_bytes(NEW)
    halt_tree_evict.evict(repo, pred, ["pkg/C2.md"], committed_heads={"pkg/C2.md": kept_work.blob_sha(OLD)})
    if evicted:
        (repo / "pkg/C2.md").write_bytes(OLD)
    row_returns.write(pred, {"C2": "DONE: x"})
    write_run_scripts(repo, RUN)
    succ = record_dir(repo, RUN)
    succ.mkdir(parents=True, exist_ok=True)
    (succ / "run.json").write_text(json.dumps({"resumed_from": PARENT}), encoding="utf-8")
    return repo


def _refire(repo: Path) -> dict:
    reply = _handler({"run_id": RUN, "plan_path": PLAN_REL, "only_rows": ["C2", "C3", "C4"]}, repo_root=repo)
    return read_stage_reply(repo, reply)


def test_an_evicted_done_row_is_put_back_before_the_dependent_row_is_staged(tmp_path: Path) -> None:
    repo = _repo(tmp_path, evicted=True)
    assert (repo / "pkg/C2.md").read_bytes() == OLD

    reply = _refire(repo)

    assert "error" not in reply, reply
    assert (repo / "pkg/C2.md").read_bytes() == NEW
    assert (repo / "pkg/C3.md").read_bytes() == OLD and (repo / "pkg/C4.md").read_bytes() == OLD
    assert "C3" in {r["id"] for r in reply["rows"]}
    assert "C2" in row_returns.read(record_dir(repo, RUN))


def test_a_done_row_whose_bytes_are_present_is_not_reworked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, evicted=False)

    def boom(*_a, **_k):
        raise AssertionError("restore called")

    monkeypatch.setattr(halt_tree_evict, "restore_for_run", boom)
    reply = _refire(repo)

    assert "error" not in reply, reply
    assert (repo / "pkg/C2.md").read_bytes() == NEW
    assert "C2" in row_returns.read(record_dir(repo, RUN))


def test_a_refused_restore_reopens_the_done_row_so_it_is_staged_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, evicted=True)
    monkeypatch.setattr(halt_tree_evict, "restore_for_run", lambda *_a, **_k: {"refused": True})

    reply = _refire(repo)

    assert "error" not in reply, reply
    assert (repo / "pkg/C2.md").read_bytes() == OLD
    assert "C2" not in row_returns.read(record_dir(repo, RUN))
    assert "C2" in {r["id"] for r in reply["rows"]}
