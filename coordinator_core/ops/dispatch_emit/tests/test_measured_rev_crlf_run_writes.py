"""measured_rev / measured_rev_drift take git's own blob for a run write the in-process check-in refuses (CRLF bytes)."""

import json
import subprocess

import pytest

from coordinator_core.git import commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.ask_contract import MEASURED_REV_RECORD

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

CRLF = b"x = 1\r\ny = 2\r\n"


def _git(root, *args):
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "keep.txt").write_text("keep\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_crlf_run_write_without_text_attribute_is_measured_to_gits_blob(repo):
    (repo / "self_match.py").write_bytes(CRLF)
    (repo / "other.py").write_bytes(CRLF)
    (repo / "plain.txt").write_bytes(b"plain\n")
    assert commit._checkin_bytes(repo, "self_match.py", CRLF) == CRLF
    out = mr.measured_rev("run-crlf", ["self_match.py", "other.py", "plain.txt"], repo_root=repo)
    for rel in ("self_match.py", "other.py", "plain.txt"):
        assert out["blobs"][rel] == _git(repo, "hash-object", "--", rel)
    assert _git(repo, "cat-file", "-t", out["blobs"]["self_match.py"]) == "blob"
    assert _git(repo, "rev-parse", out["sha"] + ":self_match.py") == out["blobs"]["self_match.py"]


def test_crlf_under_text_auto_attribute_is_measured(repo):
    (repo / ".gitattributes").write_text("*.py text eol=lf\n")
    (repo / "m.py").write_bytes(CRLF)
    out = mr.measured_rev("run-crlf-pin", ["m.py"], repo_root=repo)
    assert out["blobs"]["m.py"] == _git(repo, "hash-object", "--", "m.py")


def test_unrelated_refusals_still_refuse(repo):
    (repo / "bad.py").write_bytes(b"def (:\r\n")
    with pytest.raises(mr.MeasuredRevRefused, match="py-unparseable: bad.py"):
        mr.measured_rev("run-crlf-bad", ["bad.py"], repo_root=repo)
    (repo / "adir").mkdir()
    with pytest.raises(mr.MeasuredRevRefused, match="directory"):
        mr.measured_rev("run-crlf-dir", ["adir"], repo_root=repo)
    (repo / ".gitattributes").write_text("*.pin filter=unmodelled\n")
    (repo / "a.pin").write_bytes(b"x\r\n")
    with pytest.raises(mr.MeasuredRevRefused):
        mr.measured_rev("run-crlf-filter", ["a.pin"], repo_root=repo)


def _drift_record(run_dir, blobs):
    run_dir.mkdir(exist_ok=True)
    (run_dir / MEASURED_REV_RECORD).write_text(
        json.dumps({"sha": "s", "base_sha": "b", "paths": list(blobs), "removed": [], "blobs": blobs})
    )


def test_unchanged_crlf_path_is_not_drift_and_an_edit_is(repo):
    (repo / "self_match.py").write_bytes(CRLF)
    out = mr.measured_rev("run-crlf-drift", ["self_match.py"], repo_root=repo)
    run_dir = repo / "run"
    _drift_record(run_dir, out["blobs"])
    assert mr.measured_rev_drift(run_dir, repo) == []
    (repo / "self_match.py").write_bytes(b"x = 1\r\ny = 3\r\n")
    assert mr.measured_rev_drift(run_dir, repo) == ["self_match.py"]


def test_filter_driver_path_in_drift_stays_unavailable(repo):
    (repo / ".gitattributes").write_text("*.pin filter=unmodelled\n")
    (repo / "a.pin").write_bytes(b"x\r\n")
    run_dir = repo / "run"
    _drift_record(run_dir, {"a.pin": "0" * 40})
    with pytest.raises(mr.MeasureUnavailable):
        mr.measured_rev_drift(run_dir, repo)
