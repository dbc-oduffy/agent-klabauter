"""Tests for the provenance.verify op against a real temp git repo."""
import json

import pytest

import coordinator_core.ops.provenance_verify as pv
from coordinator_core import run_scratch
from coordinator_core.provenance import contract as c
from coordinator_core.provenance import resolve as r
from coordinator_core.provenance.tests.test_reproduce import ANCHOR, ART, _git, _make_repo, _write

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "scratch"))
    return root


def _verify(root, **params):
    return pv._handler({"repo_root": str(root), **params})


def test_default_verifies_changed_manifest_and_writes_receipt(repo):
    _make_repo(repo)
    out = _verify(repo)
    assert out["exit_code"] == 0
    assert [(x["artifact"], x["status"]) for x in out["results"]] == [(ART, "ok")]
    assert (repo / c.receipt_path_for(ART)).is_file()
    assert out["applied"] is True


def test_default_skips_artifacts_unchanged_since_head(repo):
    _make_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "all")
    out = _verify(repo)
    assert out["results"] == []
    assert out["exit_code"] == 0


def test_range_selects_artifacts_changed_in_it(repo):
    _make_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "all")
    out = _verify(repo, range="HEAD~1..HEAD")
    assert [x["artifact"] for x in out["results"]] == [ART]


def test_rebuild_that_differs_is_not_reproduced_and_exit_1(repo):
    _make_repo(repo, payload=b"+drifted", expected=b"anchor+built")
    out = _verify(repo, artifacts=[ART])
    assert out["exit_code"] == 1
    assert out["results"][0]["status"] == "refused"
    assert out["results"][0]["reasons"][0].startswith(c.NOT_REPRODUCED)
    assert not (repo / c.receipt_path_for(ART)).exists()


def test_scratch_temp_dir_is_deleted_by_the_op(repo, tmp_path):
    _make_repo(repo)
    _verify(repo)
    assert [p for p in (tmp_path / "scratch" / "provenance-verify").iterdir() if p.is_dir()] == []


def test_repo_without_config_is_inert_and_exit_0(tmp_path):
    _git(tmp_path, "init", "-q")
    out = pv._handler({}, repo_root=tmp_path / ".git")
    assert out["exit_code"] == 0 and out["inert"] is True


def test_option_looking_range_is_refused(repo):
    _make_repo(repo)
    assert _verify(repo, range="--output=x")["exit_code"] == 1


def test_missing_repo_root_is_refused():
    assert pv._handler({})["exit_code"] == 1


def test_edge_findings_reported_when_producer_left_the_roster(repo):
    manifest = _make_repo(repo)
    manifest["consumes"] = [{"producer": "mica", "roster": "roster.json", "output": ""}]
    _write(repo, c.manifest_path_for(ART), json.dumps(manifest))
    _write(repo, "roster.json", json.dumps({"models": ["pixel3dmm"]}))
    cfg = json.loads((repo / c.CONFIG_FILE).read_text(encoding="utf-8"))
    cfg["rosters"] = ["roster.json"]
    _write(repo, c.CONFIG_FILE, json.dumps(cfg))
    _git(repo, "add", "--", "roster.json", c.CONFIG_FILE, c.manifest_path_for(ART))
    _git(repo, "commit", "-q", "-m", "roster")
    out = _verify(repo)
    assert out["exit_code"] == 1
    assert any(c.EDGE_BROKEN in f and "mica" in f for f in out["edge_findings"])
    assert out["edges"] == [{"consumer": ART, "producer": "mica", "roster": "roster.json", "output": ""}]
