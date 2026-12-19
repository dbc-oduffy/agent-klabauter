"""dispatch.terminal_commit's halted_by route: the halt-record commit's tree changes only the run's own record dir and named files."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halt_record_pathspec import run_record_pathspec
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    OTHER,
    RUN,
    _call,
    _git,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_halt_record_commit_changes_only_the_run_dir_when_product_is_dirty(repo):
    _write_record(repo, RUN)
    # Another run's record, tracked so a dirty edit to it is committable.
    other = repo / RECORD_DIR_ROOT / OTHER / "x"
    other.parent.mkdir(parents=True)
    other.write_text("a\n", encoding="utf-8")
    plan = repo / "docs" / "plans" / "other.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("plan\n", encoding="utf-8")
    _git(["add", "-f", "docs/plans/other.md", f"{RECORD_DIR_ROOT}/{OTHER}/x"], repo)
    _git(["commit", "-q", "-m", "tracked records"], repo)

    # Dirty tracked product source, untracked product test, pre-staged product, other run's record, unrelated plan.
    (repo / "product.py").write_text("x = 2000\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new_product.py").write_text("def test_x(): pass\n", encoding="utf-8")
    (repo / "staged.py").write_text("s = 1\n", encoding="utf-8")
    _git(["add", "staged.py"], repo)
    other.write_text("edited\n", encoding="utf-8")
    plan.write_text("edited plan\n", encoding="utf-8")
    product = {"product.py", "tests/test_new_product.py", "staged.py"}

    # The run's own record declares record-root paths that are not its record: another run's sizing and a docs file.
    foreign = ["docs/notes/unrelated.md", "state/sizings/2026-12/other-run.yaml"]
    for rel in foreign:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("foreign\n", encoding="utf-8")
    rec = repo / RECORD_DIR_ROOT / RUN
    (rec / "manifest.json").write_text(json.dumps({"review_declared_paths": foreign}), encoding="utf-8")
    (rec / "write_prints.json").write_text(json.dumps(dict.fromkeys(foreign)), encoding="utf-8")

    head = _git(["rev-parse", "HEAD"], repo).strip()
    out = _call(repo)

    assert out["committed"] is True, {k: v for k, v in out.items() if k in ("refused", "reason", "error", "withheld", "paths", "detail")}
    assert not out.get("refused"), out.get("error")
    assert _git(["rev-parse", "HEAD~1"], repo).strip() == head
    allowed = run_record_pathspec(RUN, f"{RECORD_DIR_ROOT}/{RUN}", [outcome_rel(RUN)])
    names = _git(["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], repo).split()
    assert names, "the halt-record commit changed nothing"
    leaked = [n for n in names if not allowed.allows(n)]
    assert not leaked, f"halt-record commit carried paths outside the run's record set: {leaked}"
    assert set(foreign) <= set(out.get("withheld") or {}), out.get("withheld")
    status = {line[3:] for line in _git(["status", "--porcelain", "-uall"], repo).splitlines()}
    assert (product | set(foreign)) <= status, f"paths no longer dirty: {(product | set(foreign)) - status}"
    assert _git(["show", "HEAD:product.py"], repo) == "x = 1\n"
