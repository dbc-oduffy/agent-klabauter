"""A no-write sync ask on a diverged branch arms at the gate and converges at the effected close; a conflicting divergence closes with a diverged receipt and an untouched ref."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, upstream_behind
from coordinator_core.ops.dispatch_emit import halted_run_effected as effected
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import commit, git, give_upstream, origin_advances

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-11-sync-ask-aaaaaa-20261211T000000-abcdef"
LAND_REF_REFUSAL = "ahead of and"


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    commit(repo, "seed")
    monkeypatch.setattr(ask_gate, "_landed_run_stop", lambda r, run_id: None)
    return repo


def _clean_divergence(repo: Path, base: Path) -> None:
    origin = give_upstream(repo, base)
    commit(repo, "mine.txt")
    origin_advances(repo, origin, base, "theirs.txt")


def _conflicting_divergence(repo: Path, base: Path) -> None:
    (repo / "clash.txt").write_text("base\n", encoding="utf-8", newline="\n")
    git(repo, "add", "clash.txt")
    git(repo, "commit", "-q", "-m", "clash base")
    origin = give_upstream(repo, base)
    (repo / "clash.txt").write_text("mine\n", encoding="utf-8", newline="\n")
    git(repo, "commit", "-q", "-am", "clash mine")
    other = base / "other-clash"
    git(base, "clone", "-q", str(origin), str(other))
    (other / "clash.txt").write_text("theirs\n", encoding="utf-8", newline="\n")
    git(other, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-am", "clash theirs")
    git(other, "push", "-q", "origin", "HEAD")
    git(repo, "fetch", "-q", "origin")


def _halt_no_write_run(repo: Path) -> Path:
    record = repo / "state" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "sync ask", "sizing_rel": None}), encoding="utf-8",
    )
    (record / "declared_writes.json").write_text("[]", encoding="utf-8")
    return record


def _fire_gate(repo: Path, **extra) -> dict:
    return ask_gate._handler({"sizing_path": "docs/plans/none.md", "run_id": RUN, "writes": [], **extra}, repo)


def _marker(record: Path) -> dict:
    return json.loads((record / "halted.json").read_text(encoding="utf-8"))


def test_a_sync_ask_on_a_clean_diverged_branch_arms_then_the_effected_close_converges(root, tmp_path) -> None:
    _clean_divergence(root, tmp_path)
    record = _halt_no_write_run(root)
    head = git(root, "rev-parse", "HEAD")
    assert upstream_behind.check(root, mutate=False).state == upstream_behind.DIVERGED

    gate = _fire_gate(root)

    assert gate["land_ref"]["state"] == upstream_behind.DIVERGED and gate["land_ref"]["remedy"]
    assert LAND_REF_REFUSAL not in str({k: v for k, v in gate.items() if k != "land_ref"})
    assert git(root, "rev-parse", "HEAD") == head

    closed = effected._handler({"run_id": RUN, "effect": "synced the land ref"}, root)

    assert closed["ok"] is True
    assert closed["receipt"]["land_ref_state"] == upstream_behind.MERGED
    assert "land_ref_refusal" not in closed["receipt"]
    assert upstream_behind.check(root, mutate=False).state != upstream_behind.DIVERGED
    assert git(root, "rev-list", "--count", "HEAD..@{u}") == "0"
    assert (root / "mine.txt").exists() and (root / "theirs.txt").exists()
    assert _marker(record)["status"] == "effected" and _marker(record)["receipt"] == closed["receipt"]


def test_a_sync_ask_on_a_conflicting_diverged_branch_closes_with_a_diverged_receipt_and_leaves_the_ref(root, tmp_path) -> None:
    _conflicting_divergence(root, tmp_path)
    record = _halt_no_write_run(root)
    head = git(root, "rev-parse", "HEAD")

    gate = _fire_gate(root)

    assert gate["land_ref"]["state"] == upstream_behind.DIVERGED and gate["land_ref"]["remedy"]
    assert LAND_REF_REFUSAL not in str({k: v for k, v in gate.items() if k != "land_ref"})

    closed = effected._handler({"run_id": RUN, "effect": "sync attempted"}, root)

    assert closed["ok"] is True
    receipt = closed["receipt"]
    assert receipt["land_ref_state"] == upstream_behind.DIVERGED
    assert "1 ahead of and 1 behind" in receipt["land_ref_refusal"]
    assert receipt["land_ref_remedy"]
    assert git(root, "rev-list", "--count", "HEAD..@{u}") == "1"
    assert git(root, "rev-list", "--merges", "--count", f"{head}..HEAD") == "0"
    assert git(root, "merge-base", "--is-ancestor", head, "HEAD") == ""
    assert (root / "clash.txt").read_text(encoding="utf-8") == "mine\n"
    assert _marker(record)["status"] == "effected"
