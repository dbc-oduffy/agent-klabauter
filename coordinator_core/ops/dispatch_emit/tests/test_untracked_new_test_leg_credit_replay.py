"""Replay of runs whose newest write is an untracked new test their leg ran: the ledger credits the leg and the landing lands the file."""

from __future__ import annotations

import copy
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_eviction as hre
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON, stamp_green_leg

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

FIXTURES = Path(__file__).parent / "fixtures" / "untracked_new_test_leg"
NEW_TEST_BYTES = b"def test_new():\n    assert True\n"
EDITED = datetime(2026, 12, 11, 23, 0, 0, tzinfo=timezone.utc)
SYNTHETIC_NEW_TEST = "pkg/tests/test_brand_new.py"
SYNTHETIC_PRE_EXISTING = "pkg/tests/test_old.py::test_flaky"


def _synthetic(failing: list, pre_existing: list, collected: dict | None = None) -> dict:
    """A run whose only new file is an untracked test its leg ran; `failing` and `pre_existing` set the leg's red nodes."""
    return {
        "run_id": "run-synthetic-0001",
        "expect": "credited",
        "new_test": SYNTHETIC_NEW_TEST,
        "leg_record_name": "test-leg.json",
        "leg_record_dir": "state",
        "collected_files": collected or {SYNTHETIC_NEW_TEST: 3, "pkg/tests/test_old.py": 4},
        "leg": {
            "status": "fail" if failing else "pass",
            "status_after": "fail" if failing else "pass",
            "failing": failing,
            "pre_existing": pre_existing,
            "over_budget": False,
            "tests_run": 7,
            "tests_failed": len(failing),
            "measured_at": "2026-12-11T23:30:00+00:00",
        },
        "manifest": {"review_declared_paths": ["pkg/mod.py", SYNTHETIC_NEW_TEST]},
    }


def _load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def _world(tmp_path: Path, case: dict) -> Path:
    """A repo whose HEAD holds every declared and collected file but the new test, which sits untracked."""
    root = tmp_path / "root"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    base = {*case["manifest"]["review_declared_paths"], *case["collected_files"]} - {case["new_test"]}
    for rel in sorted(base):
        _write(root, rel, b"x = 1\n")
    _write(root, "README.md", b"seed\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _write(root, case["new_test"], NEW_TEST_BYTES)
    os.utime(root / case["new_test"], (EDITED.timestamp(), EDITED.timestamp()))
    return root


def _place_leg(root: Path, case: dict) -> None:
    """Stamp the leg with the files it collected and write it where the original run left it."""
    run = case["run_id"]
    state = root / "state" / "warp" / run
    state.mkdir(parents=True, exist_ok=True)
    (state / "run.json").write_text("{}", encoding="utf-8")
    covered = [_norm(p) for p in case["collected_files"]]
    leg = stamp_green_leg(case["leg"], root, covered)
    target = root / case["leg_record_dir"] / "warp" / run / case["leg_record_name"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(leg), encoding="utf-8")


def _judge(root: Path, case: dict) -> dict:
    writes = "".join(f"    - {p}\n" for p in case["manifest"]["review_declared_paths"])
    plan = (
        "---\ntitle: plan\n---\n\n## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: the work\n  writes:\n"
        f'{writes}  register_rows: ["R1"]\n  disposition: open\n```\n'
    )
    ledger = rl.Ledger(
        items=(rl.Item("R1", "text R1", "pm", "2026-12-11T00:00:00Z", anchor="pm_verbatims"),),
        all_of_pm_ask=False, run_id=case["run_id"],
    )
    row = {"id": "R1", "status": "met", "evidence": "verified", "essential": True, "wired": False}
    return rl.judge(ledger, {"items": [row]}, repo_root=root, plan_text=plan, run_id=case["run_id"])


def _land(root: Path, case: dict) -> tuple:
    """`(eviction, paths landed, withheld)` for the run's one changed file, from the record dir as it stood before the halt."""
    new = case["new_test"]
    withheld = {new: "run-dirt-uncommitted"}
    paths: list = []
    rec = f"state/warp/{case['run_id']}"
    eviction = hre.plan_tree_eviction(root, rec, [new], {new}, [new], withheld, paths)
    return eviction, paths, withheld


def _replay(tmp_path: Path, case: dict) -> tuple:
    root = _world(tmp_path, case)
    _place_leg(root, case)
    return _judge(root, case), _land(root, case)


def _assert_credited(verdict: dict, landing: tuple, new: str) -> None:
    eviction, paths, withheld = landing
    assert verdict["pass"] is True and verdict["failures"] == [], verdict
    assert eviction is None and new in paths and withheld.get(new) != hre.EVICTED_PARKED


def _assert_fail_closed(verdict: dict, landing: tuple, new: str) -> None:
    eviction, paths, withheld = landing
    assert verdict["pass"] is False
    assert any(STALE_TESTS_REASON in f["reason"] for f in verdict["failures"]), verdict
    assert eviction is not None and withheld[new] == hre.EVICTED_PARKED and new not in paths


CASES = {
    "1028da": _load("1028da"),
    "1b4762": _load("1b4762"),
    "1817ee": _load("1817ee"),
    "synthetic": _synthetic([SYNTHETIC_PRE_EXISTING], [SYNTHETIC_PRE_EXISTING]),
}


@pytest.mark.parametrize("name", list(CASES))
def test_replay_credits_a_leg_that_collected_the_new_test_and_failed_only_pre_existing(tmp_path, name):
    case = copy.deepcopy(CASES[name])
    verdict, landing = _replay(tmp_path, case)
    if case["expect"] == "credited":
        _assert_credited(verdict, landing, case["new_test"])
    else:
        _assert_fail_closed(verdict, landing, case["new_test"])


def test_a_failure_not_listed_pre_existing_still_refuses_and_parks(tmp_path):
    case = _synthetic([SYNTHETIC_PRE_EXISTING, "pkg/tests/test_old.py::test_real"], [SYNTHETIC_PRE_EXISTING])
    verdict, landing = _replay(tmp_path, case)
    _assert_fail_closed(verdict, landing, case["new_test"])


def test_a_leg_that_did_not_collect_the_new_test_still_refuses_and_parks(tmp_path):
    case = _synthetic([SYNTHETIC_PRE_EXISTING], [SYNTHETIC_PRE_EXISTING], collected={"pkg/tests/test_old.py": 4})
    verdict, landing = _replay(tmp_path, case)
    _assert_fail_closed(verdict, landing, case["new_test"])


def test_the_fixture_legs_record_what_each_run_collected_and_where_it_left_the_record():
    one, two, three = (CASES[n] for n in ("1028da", "1b4762", "1817ee"))
    assert one["new_test"] in one["collected_files"] and one["leg_record_dir"] == "state"
    assert one["leg_record_name"] == "test-leg.json"
    assert two["new_test"] in two["collected_files"] and two["leg_record_dir"] == "scratch"
    assert three["new_test"] not in three["collected_files"] and three["leg_record_dir"] == "scratch"
    assert two["leg_record_name"] == three["leg_record_name"] == "halt-reverify-tests.json"
    for case in (one, two, three):
        assert "tests_ran_at" not in case["leg"] and "covered_writes" not in case["leg"] and "tested_blobs" not in case["leg"]
    assert set(one["leg"]["failing"]) and all(_norm(f) in one["leg"]["pre_existing"] for f in one["leg"]["failing"])
    assert not two["leg"]["pre_existing"] and set(two["leg"]["unverified_at_base"]) == set(two["leg"]["failing"])
    assert all(_norm(f) in three["leg"]["pre_existing"] for f in three["leg"]["failing"])
    assert three["new_test"] in three["manifest"]["test_targets"]
    rerun = two["stale_rerun"]
    assert rerun["green"] is False and rerun["tests_run"] == 66 and rerun["tests_failed"] == 16
    assert len(rerun["failing"]) == 16 and rerun["tests_ran_at"]
    assert sum(one["collected_files"].values()) == 107 and one["leg"]["tests_run"] == 257
    assert sum(two["collected_files"].values()) == 66 and sum(three["collected_files"].values()) == 31
    assert "tests_ran_at absent" in one["halt_reason"] and "257 run" in one["halt_reason"]
    assert "review prep" in one["halt_reason_current"]
    assert "66/66" in two["halt_reason"] and "tests_ran_at absent" in two["halt_reason"]
    assert "died mid-stage" in three["halt_reason"] and "ledger-unmet" not in three["halt_reason"]
    assert "tests_ran_at absent" in three["ledger_gap"] and "ca8e044cca" in three["ledger_gap"]


# --- the production entry point: dispatch.land_run at default parameters on a tmp git repo -----------------------

from coordinator_core.ops import dispatch_test_leg  # noqa: E402
from coordinator_core.ops.dispatch_emit import land_run, ledger_stale_rerun  # noqa: E402
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT  # noqa: E402
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker  # noqa: E402
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed  # noqa: E402
from coordinator_core.ops.dispatch_emit.tests.test_land_run_green_leg_lands_product_paths import no_rerun  # noqa: E402,F401
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (  # noqa: E402,F401
    DLV,
    PLAN,
    RUN,
    _SID,
    _git as _rgit,
    _write as _rwrite,
    repo,
)

LANDED_TEST = "tests/test_brand_new.py"
LANDED_PRODUCT = "a.py"
PRE_EXISTING = "tests/test_old.py::test_flaky"


def _stage(root: Path, targets: list, failing: list, pre_existing: list, monkeypatch) -> None:
    """The run's only new file is the untracked `LANDED_TEST`; its leg runs through `dispatch_test_leg._test_leg`, only the pytest subprocess stubbed."""
    plan = (root / PLAN).read_text(encoding="utf-8")
    plan = plan.replace(
        "- id: C1\n  title: t\n",
        f'- id: C1\n  title: t\n  writes:\n    - {LANDED_PRODUCT}\n    - {LANDED_TEST}\n  register_rows: ["R1", "R2", "R3"]\n',
    )
    _rwrite(root, PLAN, plan)
    paths = (LANDED_PRODUCT, LANDED_TEST)
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=paths),), deliverable_id=DLV, plan_path=PLAN)
    _rwrite(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    _rwrite(root, LANDED_TEST, NEW_TEST_BYTES.decode())
    manifest_path = root / RUN_DIR_ROOT / RUN / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update({"declared_test_targets": targets, "review_declared_paths": list(paths), "plan_id": "p"})
    _rwrite(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest))
    result = {
        "status": "fail" if failing else "pass", "status_after": "fail" if failing else "pass",
        "tests_run": 7, "failing": failing, "pre_existing": pre_existing,
    }
    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", lambda r, plan_file, t: dict(result))
    sha = _rgit(root, "rev-parse", "HEAD").strip()
    dispatch_test_leg._test_leg(
        {"plan_path": f"{RUN_DIR_ROOT}/{RUN}/manifest.json", "run_base_sha": sha, "wait": True}, repo_root=root
    )


def _land_run(root: Path) -> dict:
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(),
        "session_id": _SID, "ledger_verdict": {"items": [{"id": i, "status": "met", "evidence": "verified"} for i in ("R1", "R2", "R3")]},
    }
    return land_run._handler(params, repo_root=root / ".git")


def test_land_run_lands_an_untracked_new_test_its_leg_ran_and_passed(repo, no_rerun, monkeypatch):  # noqa: F811
    _stage(repo, [LANDED_TEST], [PRE_EXISTING], [PRE_EXISTING], monkeypatch)

    out = _land_run(repo)

    assert out.get("refused") != "ledger-unmet" and STALE_TESTS_REASON not in str(out.get("error", "")), out
    assert out["committed"] is True and no_rerun == [], out
    tree = _rgit(repo, "ls-tree", "-r", "--name-only", out["sha"]).split()
    assert LANDED_TEST in tree and LANDED_PRODUCT in tree, {
        "tree": tree, "paths": out.get("paths"), "stranded": out.get("stranded"),
        "withheld": out.get("withheld"), "refused": out.get("refused"), "error": out.get("error"),
        "sha": out.get("sha"),
    }
    leg = json.loads((repo / RUN_DIR_ROOT / RUN / "test-leg.json").read_text(encoding="utf-8"))
    assert leg["tests_ran_at"] and LANDED_TEST in leg["covered_writes"]


def test_land_run_refuses_when_a_failure_is_not_listed_pre_existing(repo, no_rerun, monkeypatch):  # noqa: F811
    _stage(repo, [LANDED_TEST], [PRE_EXISTING, "tests/test_old.py::test_real"], [PRE_EXISTING], monkeypatch)

    out = _land_run(repo)

    assert out["committed"] is False and out["refused"] == "ledger-unmet" and "tests_ran_at absent" in out["error"], out
    leg = json.loads((repo / RUN_DIR_ROOT / RUN / "test-leg.json").read_text(encoding="utf-8"))
    assert "tests_ran_at" not in leg


def test_land_run_refuses_when_the_leg_did_not_collect_the_new_test(repo, no_rerun, monkeypatch):  # noqa: F811
    _rwrite(repo, "tests/test_old.py", "def test_flaky():\n    pass\n")
    _rgit(repo, "add", "tests/test_old.py")
    _rgit(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "old", "--", "tests/test_old.py")
    _stage(repo, ["tests/test_old.py"], [PRE_EXISTING], [PRE_EXISTING], monkeypatch)
    leg_path = repo / RUN_DIR_ROOT / RUN / "test-leg.json"
    leg = json.loads(leg_path.read_text(encoding="utf-8"))
    leg["covered_writes"] = [p for p in leg.get("covered_writes", []) if p != LANDED_TEST]
    leg_path.write_text(json.dumps(leg), encoding="utf-8")

    out = _land_run(repo)

    assert out["committed"] is False and out["refused"] == "ledger-unmet" and "tests_ran_at absent" in out["error"], out
