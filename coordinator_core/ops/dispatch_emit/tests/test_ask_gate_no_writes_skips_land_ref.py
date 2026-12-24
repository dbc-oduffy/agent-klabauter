"""ask_gate carries the diverged land-ref verdict on an ask that names writes or declared_writes, on a real tmp_path repo behind its origin."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, upstream_behind
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import (
    commit,
    git,
    give_upstream,
    origin_advances,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "warp-2026-12-11-no-write-ask-aaaaaa-20261211T000000-000000"


@pytest.fixture
def diverged_root(tmp_path: Path, monkeypatch) -> tuple[Path, list[Path]]:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = give_upstream(root, tmp_path)
    (root / "o1").write_text("local clash\n", encoding="utf-8", newline="\n")
    git(root, "add", "o1")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "local-1")
    origin_advances(root, origin, tmp_path, "o1")
    monkeypatch.setattr(ask_gate, "_landed_run_stop", lambda root, run_id: None)
    calls: list[Path] = []
    real = upstream_behind.check
    monkeypatch.setattr(upstream_behind, "check", lambda r, **kw: calls.append(r) or real(r, **kw))
    return root, calls


def _ask(root: Path, **extra) -> dict:
    return ask_gate._gate_body(
        {"sizing_path": "docs/plans/none.md", "run_id": RUN_ID, **extra}, repo_root=root
    )


def test_an_ask_with_writes_carries_the_land_ref_verdict(diverged_root) -> None:
    root, calls = diverged_root

    reply = _ask(root, writes=["x.py"])

    assert len(calls) == 1
    assert "1 ahead of and 1 behind" in str(reply)


def test_an_ask_with_only_declared_writes_carries_the_land_ref_verdict(diverged_root) -> None:
    root, calls = diverged_root

    reply = _ask(root, writes=[], declared_writes=["x.py"])

    assert len(calls) == 1
    assert "1 ahead of and 1 behind" in str(reply)
