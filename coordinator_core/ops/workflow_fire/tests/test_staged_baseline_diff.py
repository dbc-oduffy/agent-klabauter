"""A staged fire's writes diff against the retained baseline by row and field; local-evidence loss is flagged and nothing is written."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import headless, staged_baseline_diff as sbd
from coordinator_core.testing import git_setup

LOST = ["REQ-132", "REQ-193", "REQ-205", "REQ-206", "REQ-208", "REQ-211", "REQ-218"]


def _git(root: Path, *args: str, data: bytes | None = None) -> str:
    done = git_setup.run(["git", *args], cwd=root, input=data, capture_output=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.stdout.decode().strip()


def _tracker(lost: bool, live_sha: str) -> dict:
    rows = [{"id": f"REQ-{n}", "status": "delivered", "localWalk": not (lost and f"REQ-{n}" in LOST)}
            for n in (131, 132, 193, 205, 206, 208, 211, 218, 300)]
    return {"liveSha": live_sha, "verifiedLocally": 34 if lost else 41, "rows": rows}


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "deploy").mkdir()
    (tmp_path / "archive").mkdir()
    for rel in ("deploy/tracker.json", "archive/tracker.json"):
        (tmp_path / rel).write_text(json.dumps(_tracker(False, "ac6934c1")))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "baseline")
    return tmp_path


def _stage(repo: Path, doc: object) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", data=json.dumps(doc).encode())


def test_seven_rows_flipping_local_walk_are_each_named_as_regressions(repo):
    sha = _stage(repo, _tracker(True, "c71eff16"))
    entries = sbd.diff_writes(repo, {"deploy/tracker.json": sha})
    flagged = [(c["row"], c["field"]) for c in entries[0]["changes"] if c.get("regression") == sbd.REGRESSION]
    assert sorted(flagged, key=lambda x: str(x[0])) == sorted([(r, "localWalk") for r in LOST] + [(None, "verifiedLocally")], key=lambda x: str(x[0]))
    assert all(c["owner_disposition"] == "required" for c in entries[0]["changes"] if c.get("regression"))
    live = [c for c in entries[0]["changes"] if c["field"] == "liveSha"][0]
    assert (live["old"], live["new"]) == ("ac6934c1", "c71eff16") and "regression" not in live
    text = sbd.render(entries)
    assert all(f"row {r} localWalk" in text for r in LOST) and text.count("owner disposition required") == 8


def test_the_diff_leaves_the_baseline_and_the_tree_unchanged(repo):
    sha = _stage(repo, _tracker(True, "c71eff16"))
    before = _git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")
    sbd.diff_writes(repo, {"deploy/tracker.json": sha})
    assert (_git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")) == before
    assert json.loads((repo / "deploy/tracker.json").read_text()) == _tracker(False, "ac6934c1")


def test_each_write_keeps_its_own_root_and_scope_and_tallies_are_not_merged(repo):
    sha = _stage(repo, _tracker(True, "c71eff16"))
    same = _stage(repo, _tracker(False, "ac6934c1"))
    sources = {"archive/tracker.json": {"root": "archive/c71eff16", "pin": "c71eff16"},
               "deploy/tracker.json": {"root": "deploy-tree", "pin": "dbf67a73"}}
    entries = {e["path"]: e for e in sbd.diff_writes(repo, {"archive/tracker.json": sha, "deploy/tracker.json": same}, sources)}
    assert (entries["archive/tracker.json"]["scope"], entries["archive/tracker.json"]["root"]) == ("archive", "archive/c71eff16")
    assert entries["deploy/tracker.json"]["scope"] == "deploy" and entries["deploy/tracker.json"]["regressions"] == 0
    text = sbd.render(list(entries.values()))
    assert "8 regression(s) scoped to this archive write only" in text and "0 regression(s) scoped to this deploy write only" in text


def test_archive_source_with_a_deploy_shaped_destination_reads_archive_never_deploy(repo):
    (repo / "data/serving").mkdir(parents=True)
    (repo / "data/serving/tracker.json").write_text(json.dumps(_tracker(False, "ac6934c1")))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "serving")
    sha = _stage(repo, _tracker(True, "c71eff16"))
    path = "data/serving/tracker.json"
    entry = sbd.diff_writes(repo, {path: sha}, {path: {"root": "archive/c71eff16", "pin": "c71eff16"}})[0]
    assert (entry["scope"], entry["root"], entry["pin"]) == ("archive", "archive/c71eff16", "c71eff16")
    text = sbd.render([entry])
    assert "scope archive" in text and "pin c71eff16" in text and "scope deploy" not in text


def test_a_write_with_no_source_record_reads_unknown_never_deploy_from_its_destination(repo):
    sha = _stage(repo, _tracker(True, "c71eff16"))
    entry = sbd.diff_writes(repo, {"deploy/tracker.json": sha})[0]
    assert entry["scope"] == "unknown" and entry["root"] is None
    assert "scope unknown" in sbd.render([entry]) and "scope deploy" not in sbd.render([entry])


def test_read_sources_prefers_the_per_write_record_then_the_run_default(repo, monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_contract

    rec = tmp_path / "rec"
    rec.mkdir()
    (rec / sbd.SOURCES_FILE).write_text(json.dumps({"a.json": {"root": "archive/x", "pin": "p1"}}))
    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run_id: rec)
    default = {"root": "deploy-tree", "pin": "p2"}
    got = sbd.read_sources(repo, "run-1", ["a.json", "b.json"], default)
    assert got == {"a.json": {"root": "archive/x", "pin": "p1"}, "b.json": default}
    assert sbd.read_sources(repo, "run-1", ["b.json"]) == {}


def test_a_count_decrease_and_a_non_evidence_change_are_told_apart(repo):
    doc = _tracker(False, "ac6934c1")
    doc["verifiedLocally"] = 40
    doc["rows"][0]["status"] = "open"
    changes = sbd.diff_writes(repo, {"deploy/tracker.json": _stage(repo, doc)})[0]["changes"]
    by_field = {(c["row"], c["field"]): c for c in changes}
    assert by_field[(None, "verifiedLocally")]["regression"] == sbd.REGRESSION
    assert "regression" not in by_field[("REQ-131", "status")]


def test_an_unparseable_write_falls_back_to_the_blob_prefix_line(repo):
    sha = _git(repo, "hash-object", "-w", "--stdin", data=b"not json {")
    entries = sbd.diff_writes(repo, {"deploy/tracker.json": sha})
    assert "unparsed" in entries[0] and sbd.render(entries) == ""


def test_the_staged_stop_text_carries_the_diff_without_landing(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    sha = _stage(repo, _tracker(True, "c71eff16"))
    monkeypatch.setattr(run_write_prints, "read", lambda root, run_id: {"deploy/tracker.json": sha})
    text = headless._staged_diff_text(repo, "run-1")
    assert all(f"row {r} localWalk" in text for r in LOST) and "regression: local-evidence-loss" in text
    assert headless._staged_diff_text(repo, None) == ""
