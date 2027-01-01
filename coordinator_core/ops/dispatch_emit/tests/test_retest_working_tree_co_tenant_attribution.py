"""The targeted retest child runs in the working tree, never builds a HEAD export, and attributes a red in a file
the run did not write to the live co-tenant run holding it."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_export as le
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import landing_retest, live_run_index, retest_targeted, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER

pytestmark = pytest.mark.complete

RUN_ID = "ask-20261218T100000-aaaaaa"
PEER_ID = "ask-20261218T101000-bbbbbb"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
OWN_TEST = "test_a.py"
PEER_TEST = "peer_test.py"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    monkeypatch.delenv(run_token._ROUTE_ENV, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    for name in (OWN_TEST, PEER_TEST):
        (repo / name).write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", OWN_TEST, PEER_TEST)
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _task_output(tmp_path: Path, root: Path) -> Path:
    run_dir = root / "scratch" / "warp" / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [OWN_TEST]}]}), encoding="utf-8")
    script = run_dir / "run.workflow.mjs"
    script.write_text(f"{ASK_MANIFEST_MARKER}scratch/warp/{RUN_ID}/manifest.json\n", encoding="utf-8")
    params = {"run_id": RUN_ID, "targeted_test_paths": [OWN_TEST, PEER_TEST],
              "script_path": f"scratch/warp/{RUN_ID}/run.workflow.mjs"}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    return out


def _live_peer(root: Path, footprint: list[str]) -> None:
    run_token.mint(root, PEER_ID, "s.mjs", marker=True, session_id=f"sess-{PEER_ID}", sizing_rel=None)
    live_run_index.stage(root, PEER_ID, footprint, time.time())


def _run_red(red_id: str):
    def run(argv, cwd, *, log=None, timeout=None, append=False):
        if "--collect-only" in argv:
            return 0
        with open(log, "ab" if append else "wb") as sink:
            sink.write(f"=== short test summary info ===\nFAILED {red_id} - assert 0\n1 failed in 0.1s\n".encode())
        return 1

    return run


def _retest(tmp_path: Path, root: Path, red_id: str) -> tuple[int, dict]:
    out = _task_output(tmp_path, root)
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(root), "--detached-child"],
        run=_run_red(red_id), dirty=lambda r: [],
    )
    return rc, json.loads(landing_retest.fresh_verdict_path(root, RUN_ID).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _no_head_export(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a, **_k):
        raise AssertionError("the working-tree retest built a HEAD export")

    monkeypatch.setattr(le, "build_head_export", refuse)


def test_red_in_a_live_peers_file_lands_foreign_with_the_peer_as_owner(tmp_path: Path, root: Path) -> None:
    _live_peer(root, [PEER_TEST])
    rc, record = _retest(tmp_path, root, f"{PEER_TEST}::test_x")
    assert record["status"] == "pass" and record["pytest_status"] == "fail" and rc == 0
    assert record["node_verdicts"] == {f"{PEER_TEST}::test_x": "foreign"}
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {f"{PEER_TEST}::test_x": PEER_ID}


def test_red_with_no_live_holder_stays_caused_and_fails(tmp_path: Path, root: Path) -> None:
    rc, record = _retest(tmp_path, root, f"{PEER_TEST}::test_x")
    assert record["status"] == "fail" and rc == 1
    assert record["node_verdicts"] == {f"{PEER_TEST}::test_x": "caused"}
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {f"{PEER_TEST}::test_x": RUN_ID}


def test_red_in_a_file_the_run_wrote_stays_caused_and_fails(tmp_path: Path, root: Path) -> None:
    _live_peer(root, [PEER_TEST])
    rc, record = _retest(tmp_path, root, f"{OWN_TEST}::test_x")
    assert record["status"] == "fail" and rc == 1
    assert record["node_verdicts"] == {f"{OWN_TEST}::test_x": "caused"}
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {f"{OWN_TEST}::test_x": RUN_ID}


def test_the_landing_launch_requests_the_working_tree_child(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(retest_targeted, "_start_detached", lambda args, *a, **k: seen.append(args) or 0)
    li._launch_retest(root, RUN_ID, ("--params-file", str(tmp_path / "p.json")), [f"{OWN_TEST}::test_x"])
    assert len(seen) == 1 and seen[0].isolated_export is False
