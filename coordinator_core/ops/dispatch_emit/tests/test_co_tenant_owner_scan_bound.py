"""co_tenant_owner scan bound: one joint reach lists the live tokens and reads each resumed marker once."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.git.call_io_scope import call_io_scope
from coordinator_core.ops.dispatch_emit import co_tenant_cycle, co_tenant_owner, halted_run, run_token

# trap: halts older than `halted_withheld_index.stale_after_days` are ignored, so a fixed date in a run id expires.
DAY = time.strftime("%Y%m%d", time.gmtime(time.time() - 86400))
A = f"ask-{DAY}T100000-aaaaaa"
B = f"ask-{DAY}T101000-bbbbbb"
PATHS = tuple(f"pkg/shared_{i}.py" for i in range(5))
RESUMED = tuple(f"ask-{DAY}T11{i:02d}00-{i:06x}" for i in range(20))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for rid in (A, B):
        rd = root / "state" / "warp" / rid
        rd.mkdir(parents=True)
        marker = {"status": "halted", "halted": "co_tenant_cycle", "run_artifacts": {"withheld": {p: "kept" for p in PATHS}}}
        (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    for i, rid in enumerate(RESUMED):
        rd = root / "state" / "warp" / rid
        rd.mkdir(parents=True)
        (rd / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
        manifest = {"rows": [{"writes": [f"elsewhere/r{i}.py"]}]}
        (rd / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        run_token.mint(root, rid, "s.mjs", marker=True, session_id=f"sess-{rid}")
    return root


def _counters(monkeypatch: pytest.MonkeyPatch) -> dict:
    counts = {"listings": 0, "claimed": 0, "markers": 0}
    real_listing, real_strict = run_token._list_records, halted_run.read_strict

    def listing(repo_root, *, claimed, strict=False):
        counts["claimed" if claimed else "listings"] += 1
        return real_listing(repo_root, claimed=claimed, strict=strict)

    def strict(directory, *a, **k):
        if Path(directory).name in RESUMED and sys._getframe(1).f_code.co_name == "_all_resumed_footprints":
            counts["markers"] += 1
        return real_strict(directory, *a, **k)

    monkeypatch.setattr(run_token, "_list_records", listing)
    monkeypatch.setattr(halted_run, "read_strict", strict)
    return counts


def test_joint_reach_lists_tokens_and_reads_each_marker_once(repo, monkeypatch) -> None:
    counts = _counters(monkeypatch)
    with call_io_scope():
        assert co_tenant_cycle.joint_needs(repo, A, [A, B]) == (B,)
        assert co_tenant_cycle.joint_needs(repo, B, [A, B]) == (A,)
    assert counts["listings"] == 1
    assert counts["claimed"] <= 1
    assert counts["markers"] == len(RESUMED)


def test_unmemoised_reach_is_per_path(repo, monkeypatch) -> None:
    counts = _counters(monkeypatch)
    co_tenant_cycle.joint_needs(repo, A, [A, B])
    assert counts["listings"] >= len(PATHS)


def test_memoised_answers_equal_unmemoised_and_a_later_call_sees_a_new_token(repo) -> None:
    plain = [co_tenant_owner.owner_of(repo, p, exclude_run_id=A) for p in PATHS]
    with call_io_scope():
        scoped = [co_tenant_owner.owner_of(repo, p, exclude_run_id=A) for p in PATHS]
    assert scoped == plain
    late = f"ask-{DAY}T120000-ffffff"
    rd = repo / "state" / "warp" / late
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"rows": [{"writes": [PATHS[0]]}]}), encoding="utf-8")
    with call_io_scope():
        assert co_tenant_owner.owner_of(repo, PATHS[0], exclude_run_id=A)["run_id"] is None
    run_token.mint(repo, late, "s.mjs", marker=True, session_id="sess-late")
    with call_io_scope():
        assert co_tenant_owner.owner_of(repo, PATHS[0], exclude_run_id=A)["run_id"] == late
