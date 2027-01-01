"""The land_run targeted-test gate attributes failing node ids a clean-tree suite-run record banks red at
exactly HEAD as pre-existing and lands the run's own delta; an id green or unrecorded there still refuses."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import landing_retest as lr
from coordinator_core.ops.dispatch_emit.retest_head_baseline import all_red_at_head

RUN = "r1"
HEAD = "c" * 40
RED_A = "pkg/tests/test_a.py::test_one"
RED_B = "pkg/tests/test_a.py::test_two"
GREEN = "pkg/tests/test_b.py::test_green"
BASE = {"run_base_sha": HEAD}


def _repo(root: Path, failed: list[str], sha: str = HEAD) -> None:
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text(sha + "\n", encoding="utf-8")
    slot = root / ".coordinator-local" / "suite-runs" / "fast"
    slot.mkdir(parents=True, exist_ok=True)
    (slot / "current.json").write_text(
        json.dumps({"head_sha": sha, "dirty_paths": [], "failed_ids": failed}), encoding="utf-8")


def _unattributed_verdict(root: Path, ids: list[str], count: int | None = None) -> None:
    """A fresh retest record whose baseline names no failing id, with the failing ids recorded on the record."""
    path = lr.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_id": RUN, "head": HEAD, "covered": {}, "status": "fail", "tests": ["pkg/tests/test_a.py"],
        "tests_run": 3, "tests_failed": len(ids) if count is None else count, "failed_tests": ids,
        "baseline": {"caused": [], "pre_existing": [], "foreign": [], "unverified": []},
    }), encoding="utf-8")


def test_ids_banked_red_at_head_land_the_run_delta(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A, RED_B])
    _unattributed_verdict(tmp_path, [RED_A, RED_B])

    findings, check = li.landing_test_gate(tmp_path, BASE, RUN)

    assert check == "pre-existing-only" and list(findings) == []
    assert set(findings.foreign_evidence) == {RED_A, RED_B}


def test_one_id_green_at_head_still_refuses(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A])
    _unattributed_verdict(tmp_path, [RED_A, GREEN])

    findings, check = li.landing_test_gate(tmp_path, BASE, RUN)

    assert check != "pre-existing-only"


def test_all_red_at_head_requires_every_id_banked_and_a_clean_record(tmp_path: Path) -> None:
    _repo(tmp_path, [RED_A])
    assert all_red_at_head(tmp_path, [RED_A]) == HEAD
    assert all_red_at_head(tmp_path, [RED_A, RED_B]) is None
    assert all_red_at_head(tmp_path, []) is None
    other = tmp_path / "other"
    other.mkdir()
    assert all_red_at_head(other, [RED_A]) is None


def test_a_nodeless_failure_mixed_with_banked_red_still_refuses(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A])
    _unattributed_verdict(tmp_path, [RED_A, "collection error"])

    _findings, check = li.landing_test_gate(tmp_path, BASE, RUN)

    assert check != "pre-existing-only"
    assert li._head_banked_red(tmp_path, [RED_A, "collection error"], 2, HEAD) is None
    assert li._head_banked_red(tmp_path, [RED_A], 1, HEAD) is not None


def test_a_caused_baseline_skips_banked_attribution(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A])
    _unattributed_verdict(tmp_path, [RED_A])
    path = lr.fresh_verdict_path(tmp_path, RUN)
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["baseline"]["caused"] = [RED_A]
    path.write_text(json.dumps(rec), encoding="utf-8")

    _findings, check = li.landing_test_gate(tmp_path, BASE, RUN)

    assert check != "pre-existing-only"


def test_a_failure_the_record_does_not_name_still_refuses(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A])
    _unattributed_verdict(tmp_path, [RED_A], count=3)

    _findings, check = li.landing_test_gate(tmp_path, BASE, RUN)

    assert check != "pre-existing-only"


@pytest.mark.parametrize("params", [{}, {"run_base_sha": "d" * 40}], ids=["base-unknown", "head-moved-off-base"])
def test_red_at_a_head_that_is_not_the_run_base_still_refuses(tmp_path: Path, monkeypatch, params: dict) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: HEAD)
    _repo(tmp_path, [RED_A])
    _unattributed_verdict(tmp_path, [RED_A])

    _findings, check = li.landing_test_gate(tmp_path, params, RUN)

    assert check != "pre-existing-only"
