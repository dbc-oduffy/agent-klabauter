"""A landing weighs every live sibling: the stage record is read once per sibling, so the gate's per-sibling cost stays flat."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, peer_hunk_gate, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_peer_hunk_gate_sibling_spine_budget import PATH, _plan, _row, _sibling
from coordinator_core.session import core as session_core

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _live_siblings(root: Path, count: int) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    for n in range(count):
        sid = f"5e1f0000-0000-4000-8000-{n:012d}"
        session_core.init(sid, cwd=str(root))
        run_id = f"ask-{stamp}-{n:06x}"
        _sibling(root, run_id, f"docs/plans/p{n}.md", _plan(_row("C0", f"pkg/own{n}.py")))
        run_token.mint(root, run_id, "b.mjs", session_id=sid)


def _stage_reads(tmp_path: Path, monkeypatch, count: int) -> int:
    root = tmp_path / f"repo{count}"
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _live_siblings(root, count)
    reads: list = []
    real = ask_contract.read_run_stage
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda r, run_id: reads.append(run_id) or real(r, run_id))
    assert peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH]) == []
    return len(reads)


def test_the_stage_record_is_read_once_per_live_sibling(tmp_path: Path, monkeypatch) -> None:
    # invariant: ~5 stage reads per sibling (staleness, wall, activity) cost 8.33s co_declared_peer_holds at 60 siblings.
    small = _stage_reads(tmp_path, monkeypatch, 6)
    large = _stage_reads(tmp_path, monkeypatch, 18)
    assert small <= 6 + 2
    assert large <= 18 + 2


def _opens_and_tails(tmp_path: Path, monkeypatch, count: int) -> tuple:
    import builtins
    import io

    from coordinator_core.ops import warp_run_deliverable

    root = tmp_path / f"opens{count}"
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _live_siblings(root, count)
    opens: dict = {"run.json": 0, "manifest.json": 0}
    real_open = io.open

    def counting(file, *a, **k):
        name = Path(str(file)).name if isinstance(file, (str, bytes, Path)) or hasattr(file, "__fspath__") else ""
        if name in opens:
            opens[name] += 1
        return real_open(file, *a, **k)

    tails: list = []
    real_tail = warp_run_deliverable._live_peer_checks
    with monkeypatch.context() as m:
        m.setattr(warp_run_deliverable, "_live_peer_checks", lambda r, run_id, *a: tails.append(run_id) or real_tail(r, run_id, *a))
        m.setattr(io, "open", counting)
        m.setattr(builtins, "open", counting)
        assert peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH]) == []
    return opens, len(tails)


def test_each_sibling_is_weighed_once_and_its_run_files_are_opened_a_bounded_number_of_times(tmp_path: Path, monkeypatch) -> None:
    # invariant: the liveness tail answers once per sibling per call, and run.json / manifest.json opens grow by a constant per sibling
    small, small_tails = _opens_and_tails(tmp_path, monkeypatch, 6)
    large, large_tails = _opens_and_tails(tmp_path, monkeypatch, 18)
    assert small_tails <= 6 and large_tails <= 18
    for name, per_sibling in (("run.json", 2), ("manifest.json", 2)):
        assert small[name] <= per_sibling * 6, (name, small)
        assert large[name] <= per_sibling * 18, (name, large)
        assert large[name] - small[name] <= per_sibling * 12, (name, small, large)


def _bump(path: Path) -> None:
    import os

    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


def _fresh_root(tmp_path: Path, name: str, count: int) -> Path:
    root = tmp_path / name
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _live_siblings(root, count)
    return root


def test_a_spine_run_json_or_first_manifest_changed_between_two_calls_is_seen_by_the_second(tmp_path: Path) -> None:
    import json

    root = _fresh_root(tmp_path, "changes", 4)
    run_ids = sorted(p.name for p in (root / "state" / "warp").iterdir())
    gate = lambda: peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH])  # noqa: E731
    assert gate() == []
    plan0 = root / "docs" / "plans" / "p0.md"  # a sibling's spine now names the landing path
    plan0.write_bytes(_plan(_row("C0", "pkg/own0.py", PATH)).encode("utf-8"))
    _bump(plan0)
    assert gate() == [(PATH, run_ids[0])]
    plan0.write_bytes(_plan(_row("C0", "pkg/own0.py")).encode("utf-8"))
    _bump(plan0)
    assert gate() == []
    run1 = root / "state" / "warp" / run_ids[1]  # run.json re-pointed at another sizing whose plan names it
    (root / "state" / "sizings" / "other.yaml").write_text('plan: "docs/plans/other.md"\n', encoding="utf-8")
    (root / "docs" / "plans" / "other.md").write_bytes(_plan(_row("C0", PATH)).encode("utf-8"))
    (run1 / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/other.yaml"}), encoding="utf-8")
    _bump(run1 / "run.json")
    assert gate() == [(PATH, run_ids[1])]
    (run1 / "run.json").write_text(json.dumps({"sizing_rel": f"state/sizings/{run_ids[1]}.yaml"}), encoding="utf-8")
    _bump(run1 / "run.json")
    assert gate() == []
    run2 = root / "state" / "warp" / run_ids[2]  # the first manifest of a sibling that had only a spine
    (run2 / "manifest.json").write_text(json.dumps({"rows": [{"writes": [PATH]}]}), encoding="utf-8")
    assert gate() == [(PATH, run_ids[2])]


def _registry_snapshots(tmp_path: Path, monkeypatch, count: int) -> int:
    from coordinator_core.session import harness_registry, liveness

    root = tmp_path / f"snap{count}"
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _live_siblings(root, count)
    snapshots: list = []
    real = harness_registry.snapshot
    monkeypatch.setattr(harness_registry, "snapshot", lambda: snapshots.append(1) or real())
    monkeypatch.setattr(liveness, "_REGISTRY_SNAPSHOT_TTL_SEC", 0.0)  # an expired TTL re-reads per probe unless the scope holds one
    assert peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH]) == []
    return len(snapshots)


def test_one_registry_snapshot_serves_every_sibling_probe(tmp_path: Path, monkeypatch) -> None:
    # invariant: a registry snapshot costs ~1.2s on a 10k-row host registry; the gate pays it once, not per sibling or TTL expiry.
    assert _registry_snapshots(tmp_path, monkeypatch, 6) <= 1
    assert _registry_snapshots(tmp_path, monkeypatch, 18) <= 1
