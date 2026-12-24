"""``dispatch.land_run`` on a run whose only targeted red lives in a file a live co-tenant holds launches the
retest in the working tree (no export tree), the recorded verdict names that co-tenant as the owner, and the
re-invoked landing commits the run's own paths only."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.tests._git_fixture import head_before_record_commits
from coordinator_core.ops.dispatch_emit import invariant_measured_paths as imp
from coordinator_core.ops.dispatch_emit import (
    land_run,
    landing_export,
    landing_retest,
    live_run_index,
    retest_targeted,
    run_token,
)
from coordinator_core.ops.dispatch_emit.ask_contract import ManifestRow, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401  (repo is a fixture)
    RUN,
    SCRIPT,
    _ask_script,
    _author,
    _git,
    _land,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN_TEST = "tests/test_a.py"
PEER_TEST = "tests/test_peer.py"
PEER_ID = "ask-20261218T101000-bbbbbb"
PEER_NODE = f"{PEER_TEST}::test_x"
OWN_NODE = f"{OWN_TEST}::test_x"


def _in_process_child(monkeypatch: pytest.MonkeyPatch, red_id: str) -> list:
    """Replace the detached spawn with a call to the child's own ``main`` and a pytest stub failing ``red_id``."""
    children: list = []

    def run(argv, cwd, *, log=None, timeout=None, append=False):
        if "--collect-only" in argv:
            return 0
        with open(log, "ab" if append else "wb") as sink:
            sink.write(f"=== short test summary info ===\nFAILED {red_id} - assert 0\n1 failed in 0.1s\n".encode())
        return 1

    def spawn(engine, script, argv, **_kw) -> bool:
        children.append(list(argv))
        return retest_targeted.main(argv, run=run, dirty=lambda r: []) in (0, 1)

    monkeypatch.setattr(retest_targeted, "spawn_detached", spawn)
    return children


@pytest.fixture
def run(repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:  # noqa: F811
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    monkeypatch.delenv(run_token._ROUTE_ENV, raising=False)
    monkeypatch.setattr(imp, "invariants_for_paths", lambda paths, root: [PEER_NODE])
    monkeypatch.setattr(imp, "existing_invariants", lambda root, nodes: list(nodes))
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    for rel in (OWN_TEST, PEER_TEST):
        _write(repo, rel, "def test_x():\n    assert True\n")
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "tests"], repo)
    _author(repo, "a.py", "a = 1\n")
    _ask_script(repo, "a.py")
    manifest_path = repo / RECORD_DIR_ROOT / RUN / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["rows"] = [ManifestRow("C1", "executor", "sonnet", "briefs/C1.md", ("a.py",), 0).to_json()]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    params_file = params_path(repo, RUN)
    params_file.parent.mkdir(parents=True, exist_ok=True)
    params_file.write_text(json.dumps({"run_id": RUN, "script_path": SCRIPT}), encoding="utf-8")
    run_token.mint(repo, PEER_ID, "s.mjs", marker=True, session_id=f"sess-{PEER_ID}", sizing_rel=None)
    live_run_index.stage(repo, PEER_ID, [PEER_TEST], time.time())

    def refuse(*_a, **_k):
        raise AssertionError("the landing retest built a HEAD export")

    monkeypatch.setattr(landing_export, "build_head_export", refuse)
    return repo


def _record(root: Path) -> dict:
    return json.loads(landing_retest.fresh_verdict_path(root, RUN).read_text(encoding="utf-8"))


def _export_dirs(root: Path) -> list:
    return list((root / "scratch" / "warp" / RUN).glob("export*"))


def test_a_co_tenants_red_is_attributed_and_the_run_lands_its_own_paths_only(run, monkeypatch: pytest.MonkeyPatch) -> None:
    children = _in_process_child(monkeypatch, PEER_NODE)

    first = _land(run)

    assert len(children) == 1 and "--detached-child" in children[0] and "--isolated-export" not in children[0], first
    assert not _export_dirs(run), "the retest built an export tree"
    record = _record(run)
    shown = json.dumps(record)
    assert record.get("pytest_status") == "fail" and record.get("node_verdicts") == {PEER_NODE: "foreign"}, shown
    assert record.get(retest_targeted.CO_TENANT_OWNER_KEY) == {PEER_NODE: PEER_ID}, shown
    assert record["status"] == "pass", (shown, first)

    out = _land(run)

    assert out["committed"] is True and not out.get("refused"), out
    landed = _git(["show", "--name-only", "--format=", head_before_record_commits(run)], run).split()
    assert "a.py" in landed and PEER_TEST not in landed, landed
    assert all(p == "a.py" or p.startswith(f"{RECORD_DIR_ROOT}/{RUN}/") for p in landed), landed
    assert len(children) == 1 and not _export_dirs(run)


def test_a_red_in_the_runs_own_test_still_refuses(run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imp, "invariants_for_paths", lambda paths, root: [OWN_NODE])
    _in_process_child(monkeypatch, OWN_NODE)

    _land(run)

    record = _record(run)
    assert record["status"] == "fail" and record.get("node_verdicts") == {OWN_NODE: "caused"}, json.dumps(record)
    assert record.get(retest_targeted.CO_TENANT_OWNER_KEY) == {OWN_NODE: RUN}, json.dumps(record)
