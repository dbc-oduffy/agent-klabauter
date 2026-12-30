"""Tests for post_commit_observation: SHA-and-tree-bound receipts over post_land_proof owed legs."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import owed_leg_queue, post_commit_observation as pco
from coordinator_core.testing import git_setup

RUN = "run-one"
ROW = "C4"


def _g(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    import os

    done = git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env={**os.environ, **env},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> dict:
    _g(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    _g(tmp_path, "add", "a.txt")
    _g(tmp_path, "commit", "-q", "-m", "one")
    first = _g(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    _g(tmp_path, "commit", "-q", "-am", "two")
    second = _g(tmp_path, "rev-parse", "HEAD")
    return {
        "root": tmp_path,
        "first": first,
        "second": second,
        "first_tree": _g(tmp_path, "rev-parse", f"{first}^{{tree}}"),
        "second_tree": _g(tmp_path, "rev-parse", f"{second}^{{tree}}"),
    }


def _open(root: Path, run_id: str = RUN, row: str = ROW, **extra: str) -> Path:
    (path,) = owed_leg_queue.write_owed_legs(
        root, run_id, "", [{"id": f"{row}-post-land-proof", "reason": "post-land-proof", "kind": "post_land_proof", "recheck": "pytest x"}]
    )
    if extra:
        record = yaml.safe_load(path.read_text(encoding="utf-8"))
        record.update(extra)
        path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return path


def _receipt(obs: pco.Observation, sha: str, tree: str, output: str = "3 passed in 0.2s") -> pco.Receipt:
    return pco.Receipt(obs.observation_id, sha, tree, "pytest x", output, "box-1")


def _one(root: Path) -> pco.Observation:
    (obs,) = pco.open_observations(root, RUN)
    return obs


def test_open_observations_reads_kind_and_filters_by_run_prefix(repo):
    root = repo["root"]
    _open(root, landed_sha=repo["second"])
    _open(root, run_id="run-two")
    owed_leg_queue.write_owed_legs(root, RUN, "", [{"id": "other", "reason": "x", "kind": "recheck"}])
    assert [o.run_id for o in pco.open_observations(root, RUN)] == [RUN]
    assert {o.run_id for o in pco.open_observations(root)} == {RUN, "run-two"}
    obs = _one(root)
    assert obs.landed_sha == repo["second"] and obs.status == "open"
    assert pco.open_observation(root, RUN, ROW) == obs
    assert pco.open_observation(root, RUN, "nope") is None


def test_receipt_for_different_sha_is_refused_and_stays_open(repo):
    root = repo["root"]
    _open(root, landed_sha=repo["second"])
    obs = _one(root)
    receipt = _receipt(obs, repo["first"], repo["first_tree"])
    assert "stale or foreign sha" in pco.verify_receipt(root, obs, receipt)
    assert pco.discharge(root, receipt)
    assert len(pco.open_observations(root, RUN)) == 1


def test_receipt_measured_on_other_bytes_is_refused(repo):
    root = repo["root"]
    _open(root, landed_sha=repo["second"])
    obs = _one(root)
    refusal = pco.verify_receipt(root, obs, _receipt(obs, repo["second"], repo["first_tree"]))
    assert "other bytes" in refusal
    assert pco.verify_receipt(root, obs, _receipt(obs, repo["second"], "")) is not None


@pytest.mark.parametrize("output", ["", "   ", "DEFERRED", "unmeasured", "Not measured yet", "pending - deferred to later", "TBD", "deferred until the box is reinstalled"])
def test_deferred_or_empty_output_is_refused(repo, output):
    root = repo["root"]
    _open(root, landed_sha=repo["second"])
    obs = _one(root)
    receipt = _receipt(obs, repo["second"], repo["second_tree"], output)
    assert "DEFERRED" in pco.verify_receipt(root, obs, receipt)
    assert pco.discharge(root, receipt)
    assert len(pco.open_observations(root, RUN)) == 1


def test_valid_receipt_discharges_same_record(repo):
    root = repo["root"]
    path = _open(root, landed_sha=repo["second"], landed_tree=repo["second_tree"])
    obs = _one(root)
    receipt = _receipt(obs, repo["second"].upper(), repo["second_tree"])
    assert pco.verify_receipt(root, obs, receipt) is None
    assert pco.discharge(root, receipt) is None
    assert pco.open_observations(root, RUN) == []
    record = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert record["status"] == "discharged" and record["receipt"]["measured_sha"] == repo["second"]
    assert record["receipt"]["host"] == "box-1" and record["kind"] == "post_land_proof"
    assert "no open observation" in pco.discharge(root, receipt)


def test_missing_landed_sha_refuses_and_blocks(repo):
    root = repo["root"]
    _open(root)
    obs = _one(root)
    assert "no landed sha" in pco.verify_receipt(root, obs, _receipt(obs, repo["second"], repo["second_tree"]))
    assert pco.open_observations(root, RUN) == [obs]


def test_tampered_record_tree_refuses(repo):
    root = repo["root"]
    _open(root, landed_sha=repo["second"], landed_tree=repo["first_tree"])
    obs = _one(root)
    assert "does not match git tree" in pco.verify_receipt(root, obs, _receipt(obs, repo["second"], repo["second_tree"]))


def test_git_failure_refuses_fail_closed(repo):
    root = repo["root"]
    bogus = "a" * 40
    _open(root, landed_sha=bogus)
    obs = _one(root)
    assert "cannot resolve the tree" in pco.verify_receipt(root, obs, _receipt(obs, bogus, repo["second_tree"]))


def test_wrong_observation_id_refused(repo):
    root = repo["root"]
    _open(root, landed_sha=repo["second"])
    obs = _one(root)
    receipt = pco.Receipt("other--id", repo["second"], repo["second_tree"], "c", "ok 1", "h")
    assert "names observation" in pco.verify_receipt(root, obs, receipt)
    assert "no open observation" in pco.discharge(root, receipt)


def test_rewrite_without_landed_stamp_keeps_the_prior_stamp(tmp_path):
    from coordinator_core.ops.dispatch_emit.owed_leg_queue import _load_record, write_owed_legs

    row = {"id": "r1", "reason": "x", "detail": "d", "kind": "post_land_proof"}
    (path,) = write_owed_legs(tmp_path, "run1", "plan.md", [{**row, "landed_sha": "a" * 40, "landed_tree": "b" * 40}])
    write_owed_legs(tmp_path, "run1", "plan.md", [row])
    record = _load_record(path)
    assert record["landed_sha"] == "a" * 40 and record["landed_tree"] == "b" * 40
    write_owed_legs(tmp_path, "run1", "plan.md", [{**row, "landed_sha": "c" * 40}])
    assert _load_record(path)["landed_sha"] == "c" * 40


def test_run_filter_excludes_a_run_whose_id_extends_it(repo):
    root = repo["root"]
    _open(root, run_id="x")
    _open(root, run_id="x--y")
    assert [o.run_id for o in pco.open_observations(root, "x")] == ["x"]
    assert [o.run_id for o in pco.open_observations(root, "x--y")] == ["x--y"]
