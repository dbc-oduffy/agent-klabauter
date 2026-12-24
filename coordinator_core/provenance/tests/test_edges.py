"""Tests for the consumes-edge check against real git objects in a temp repo."""
import json
import subprocess

import pytest

from coordinator_core.provenance import contract as c
from coordinator_core.testing import git_setup
from coordinator_core.provenance import edges as e
from coordinator_core.provenance.resolve import sha256_digest

CONSUMER = "data/uv.npz"
OUT = "out/mica.bin"
ROSTER = "roster.json"


def _git(root, *args):
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _no_settings(key):
    return None


def _put(root, rel, data):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return rel, ("100644", _git(root, "hash-object", "-w", "--", rel))


def _manifest_json(out_bytes):
    return json.dumps({
        "inputs": [{"kind": "repo", "path": OUT, "digest": sha256_digest(out_bytes), "pin": ""}],
        "rebuild": {"argv": ["python", "build.py"]},
        "consumes": [{"producer": "mica", "roster": ROSTER, "output": OUT}],
        "output_digest": sha256_digest(b"table"),
    })


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / c.CONFIG_FILE).write_text(
        json.dumps({"artifact_globs": ["data/*.npz"], "rosters": [ROSTER]}), encoding="utf-8")
    _put(tmp_path, ROSTER, json.dumps({"models": ["mica", "pixel3dmm"]}))
    _put(tmp_path, OUT, b"v1")
    _put(tmp_path, CONSUMER, b"table")
    _put(tmp_path, c.manifest_path_for(CONSUMER), _manifest_json(b"v1"))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_dropping_producer_from_roster_is_edge_broken_naming_both(repo):
    found = e.consumes_edge_findings(repo, dict([_put(repo, ROSTER, json.dumps({"models": ["pixel3dmm"]}))]), _no_settings)
    assert len(found) == 1
    assert found[0].startswith(c.EDGE_BROKEN) and CONSUMER in found[0] and "mica" in found[0]


def test_roster_keeping_producer_is_clean(repo):
    staged = dict([_put(repo, ROSTER, json.dumps({"models": ["mica", "pixel3dmm", "new"]}))])
    assert e.consumes_edge_findings(repo, staged, _no_settings) == []


def test_changed_output_without_restamp_is_edge_broken(repo):
    found = e.consumes_edge_findings(repo, dict([_put(repo, OUT, b"v2")]), _no_settings)
    assert len(found) == 1 and CONSUMER in found[0] and "mica" in found[0]


def test_changed_output_with_restamped_manifest_is_clean(repo):
    staged = dict([_put(repo, OUT, b"v2"), _put(repo, c.manifest_path_for(CONSUMER), _manifest_json(b"v2"))])
    assert e.consumes_edge_findings(repo, staged, _no_settings) == []


def test_restamp_with_stale_digest_still_flagged(repo):
    staged = dict([_put(repo, OUT, b"v2"), _put(repo, c.manifest_path_for(CONSUMER), _manifest_json(b"v1"))])
    assert len(e.consumes_edge_findings(repo, staged, _no_settings)) == 1


def test_deleted_roster_is_edge_broken(repo):
    (repo / ROSTER).unlink()
    assert len(e.consumes_edge_findings(repo, {ROSTER: None}, _no_settings)) == 1


def test_unrelated_staged_path_never_fires(repo):
    (repo / ROSTER).write_text("{}", encoding="utf-8")  # a broken worktree must not matter
    assert e.consumes_edge_findings(repo, dict([_put(repo, "src/a.py", b"x")]), _no_settings) == []


def test_text_roster_matches_whole_token(repo):
    (repo / c.CONFIG_FILE).write_text(
        json.dumps({"artifact_globs": ["data/*.npz"], "rosters": [ROSTER]}), encoding="utf-8")
    assert e.consumes_edge_findings(repo, dict([_put(repo, ROSTER, "mica\npixel3dmm\n")]), _no_settings) == []
    assert len(e.consumes_edge_findings(repo, dict([_put(repo, ROSTER, "micaplus\n")]), _no_settings)) == 1


def test_inert_config_is_empty(tmp_path):
    _git(tmp_path, "init", "-q")
    assert e.consumes_edge_findings(tmp_path, {"roster.json": ("100644", "0" * 40)}, _no_settings) == []
    assert e.edges_index(tmp_path, _no_settings) == []


def test_edges_index_lists_recorded_edges(repo):
    assert e.edges_index(repo, _no_settings) == [
        {"consumer": CONSUMER, "producer": "mica", "roster": ROSTER, "output": OUT},
    ]
