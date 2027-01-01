"""dispatch.land_run at default params: a green `dispatch.test_leg` vouches for the ledger's `met` items and
the commit names the run's product paths; a halted run re-sent lands each evicted path whose worktree blob
equals the blob the run parked."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops import dispatch_test_leg
from coordinator_core.ops.dispatch_emit import halt_tree_evict, land_run, land_run_halt, ledger_stale_rerun
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (  # noqa: F401
    DLV,
    PLAN,
    RUN,
    _SID,
    _git,
    _write,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import records_only_halt

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PRODUCT = ("a.py", "b.py")
TEST_FILE = "tests/test_a.py"
GREEN = {"status_after": "pass", "tests_run": 3, "failing": []}


@pytest.fixture
def no_rerun(monkeypatch):
    """The closing-leg rerun is stubbed red and counted, so a refusal never hides behind a real test run."""
    calls: list = []

    def rerun(root, run_dir, run_id, writes):
        calls.append(run_id)
        return {"green": False, "failing": [], "detail": "the rerun is not green"}

    monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", rerun)
    monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: False)
    return calls


def _claim_product(root: Path) -> None:
    plan = (root / PLAN).read_text(encoding="utf-8")
    plan = plan.replace(
        "- id: C1\n  title: t\n",
        '- id: C1\n  title: t\n  writes:\n    - a.py\n    - b.py\n  register_rows: ["R1", "R2", "R3"]\n',
    )
    _write(root, PLAN, plan)
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=PRODUCT),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")


def _leg_target(root: Path) -> None:
    """A tracked, clean test module the manifest names, so the matched-head leg is eligible to run."""
    _write(root, TEST_FILE, "def test_a():\n    pass\n")
    _git(root, "add", TEST_FILE)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "test module", "--", TEST_FILE)
    manifest_path = root / RUN_DIR_ROOT / RUN / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["declared_test_targets"] = [TEST_FILE]
    manifest["plan_id"] = "p"
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest))


def _green_leg(root: Path, monkeypatch) -> None:
    """A green leg through `dispatch_test_leg._test_leg`: only the pytest subprocess is stubbed."""
    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", lambda r, plan_file, targets: dict(GREEN))
    sha = _git(root, "rev-parse", "HEAD").strip()
    out = dispatch_test_leg._test_leg(
        {"plan_path": f"{RUN_DIR_ROOT}/{RUN}/manifest.json", "run_base_sha": sha, "wait": True}, repo_root=root
    )
    assert out["verdict"] == "APPROVED", out


def test_a_green_test_leg_vouches_for_the_met_item_and_the_commit_names_both_product_paths(repo, no_rerun, monkeypatch):  # noqa: F811
    _leg_target(repo)
    _claim_product(repo)
    (repo / "a.py").unlink(missing_ok=True)
    journaled_write(repo, RUN, "a.py", "A = 1\n")
    journaled_write(repo, RUN, "b.py", "B = 1\n")

    _green_leg(repo, monkeypatch)

    verdict = {"items": [{"id": i, "status": "met", "evidence": "verified"} for i in ("R1", "R2", "R3")]}
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(),
        "session_id": _SID, "ledger_verdict": verdict,
    }
    out = land_run._handler(params, repo_root=repo / ".git")

    assert out.get("refused") != "ledger-unmet" and STALE_TESTS_REASON not in str(out.get("error", "")), out
    assert out["committed"] is True, out
    assert no_rerun == []
    assert set(PRODUCT) <= set(_git(repo, "show", "--name-only", "--format=", out["sha"]).split())


HRUN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-dddddd"
HREC = f"{RECORD_DIR_ROOT}/{HRUN}"
HALT_LEDGER = {"halted": "ledger-check", "reason": "row C2 open"}


@pytest.fixture
def halted_repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _write(tmp_path, "README.md", "seed\n")
    for rel in PRODUCT:
        _write(tmp_path, rel, "VALUE = 0\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _stage_halted(root: Path) -> dict:
    _write(root, "reports/C1.md", "DONE: C1\n")
    chunks = (ChunkCommit(id="C1", title="C1", paths=PRODUCT, report="reports/C1.md"),)
    _write(root, "run.mjs", render_marker(CommitRequest(chunks=chunks, session_id=None, repo_root=None, plan_path=None)) + "\n")
    _write(root, f"{HREC}/ask.md", "ask\n")
    _write(root, f"{HREC}/run.json", json.dumps({}))
    baseline = {p: _git(root, "rev-parse", f"HEAD:{p}").strip() for p in PRODUCT}
    _write(root, f"{HREC}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))
    for rel in PRODUCT:
        _write(root, rel, f"VALUE = 1  # {rel}\n")
    return {"script_path": "run.mjs", "run_id": HRUN, HALTED_RECORD_PARAM: HALT_LEDGER, "incomplete_chunks": []}


def test_a_resent_halted_run_lands_records_only_and_keeps_each_evicted_path(halted_repo):
    params = _stage_halted(halted_repo)
    first = land_run_halt.land(halted_repo, halted_repo, params)
    records_only_halt(first, *PRODUCT)
    assert set(first["evicted"]) == set(PRODUCT), first
    index = json.loads((halted_repo / HREC / halt_tree_evict.EVICTED_FILE).read_text(encoding="utf-8"))
    for rel in PRODUCT:
        assert (halted_repo / HREC / halt_tree_evict.BLOBS_DIR / index[rel]["blob"]).read_bytes() == (halted_repo / rel).read_bytes()

    out = land_run._handler(params, repo_root=halted_repo / ".git")

    landed = set(_git(halted_repo, "show", "--name-only", "--format=", "HEAD").split())
    assert landed and not landed & set(PRODUCT), (landed, out)
    assert out["holds"] == "records" and set(out["withheld"]) == set(PRODUCT), out
    kept = json.loads((halted_repo / HREC / halt_tree_evict.EVICTED_FILE).read_text(encoding="utf-8"))
    for rel in PRODUCT:
        assert kept[rel]["blob"] == index[rel]["blob"]
        assert (halted_repo / HREC / halt_tree_evict.BLOBS_DIR / kept[rel]["blob"]).read_bytes() == (halted_repo / rel).read_bytes()
