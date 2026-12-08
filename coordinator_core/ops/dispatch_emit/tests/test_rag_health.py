"""rag_health.repo_verdict: example-retrieval-repo's persisted per-repo health verdict, both sides of each decision."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import rag_health

OK = {"state": "ok", "reason": "ready", "checked_at": "2026-11-19T23:52:03Z"}


def _home(tmp_path: Path, lanes: dict, slug: str = "demo", extra: dict | None = None, repo: Path | None = None):
    repo = repo or (tmp_path / "work" / "demo")
    home = tmp_path / "project-rag"
    home.mkdir()
    (home / "served-repos.json").write_text(
        json.dumps({"repos": [{"slug": slug, "root": str(repo)}]}), encoding="utf-8"
    )
    record = {"corpus_health": lanes}
    record.update(extra or {})
    (home / "corpus-state.json").write_text(json.dumps({"repos": {slug: record}}), encoding="utf-8")
    return home, repo


def test_semantic_lane_not_ok_names_state_and_reason(tmp_path):
    lanes = {
        "structural_exact": OK,
        "semantic_served_set": {"state": "degraded", "reason": "no project collection", "checked_at": "2026-11-19T23:52:03Z"},
    }
    home, repo = _home(tmp_path, lanes)
    entry = rag_health.repo_verdict(repo, home)
    assert entry["source"] == "project_health"
    assert entry["verdict"] == "degraded"
    assert "no project collection" in entry["reason"]
    assert entry["lanes"] == [{"lane": "semantic_served_set", "state": "degraded", "reason": "no project collection"}]
    assert entry["stale_since"] == "2026-11-19T23:52:03Z"
    assert entry["next_action"]


def test_all_lanes_ok_returns_none(tmp_path):
    home, repo = _home(tmp_path, {"structural_exact": OK, "semantic_served_set": OK})
    assert rag_health.repo_verdict(repo, home) is None


def test_persisted_semantic_search_block_not_ok_is_the_verdict(tmp_path):
    block = {"verdict": "broken", "reason": "no project collection", "indexed_files": 880, "eligible_files": 6846,
             "checked_at": "2026-11-25T10:00:00Z"}
    home, repo = _home(tmp_path, {"semantic_served_set": OK}, extra={"semantic_search": block})
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "broken"
    assert "880/6846" in entry["reason"]
    assert entry["stale_since"] == "2026-11-25T10:00:00Z"


def test_persisted_semantic_search_block_ok_does_not_flag(tmp_path):
    block = {"verdict": "ok", "reason": "served", "checked_at": "2026-11-25T10:00:00Z"}
    home, repo = _home(tmp_path, {"semantic_served_set": OK}, extra={"semantic_search": block})
    assert rag_health.repo_verdict(repo, home) is None


def test_non_semantic_degraded_lane_still_an_entry(tmp_path):
    lanes = {"semantic_served_set": OK, "research_x": {"state": "degraded", "reason": "loading", "checked_at": "2026-11-19T23:00:00Z"}}
    home, repo = _home(tmp_path, lanes)
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "degraded"
    assert entry["stale_since"] == "2026-11-19T23:00:00Z"


def test_all_ok_but_older_than_index_change_is_stale(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    marker = home / "indexes" / "demo" / "root" / ".index_job.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "stale"
    assert entry["stale_since"] == OK["checked_at"]


def test_all_ok_newer_than_index_change_is_none(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": {**OK, "checked_at": "2999-01-01T00:00:00Z"}})
    marker = home / "indexes" / "demo" / "root" / ".index_job.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    assert rag_health.repo_verdict(repo, home) is None


def test_missing_files_is_health_unreadable(tmp_path):
    home = tmp_path / "project-rag"
    home.mkdir()
    entry = rag_health.repo_verdict(tmp_path / "x", home)
    assert entry["verdict"] == "health_unreadable"
    assert entry["source"] == "project_health"


def test_corrupt_json_is_health_unreadable(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    (home / "corpus-state.json").write_text("{not json", encoding="utf-8")
    assert rag_health.repo_verdict(repo, home)["verdict"] == "health_unreadable"


def test_repo_absent_from_served_repos_is_unknown_repo(tmp_path):
    home, _repo = _home(tmp_path, {"semantic_served_set": OK})
    entry = rag_health.repo_verdict(tmp_path / "elsewhere", home)
    assert entry["verdict"] == "health_unknown_repo"


def test_slug_absent_from_corpus_state_is_unknown_repo(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    (home / "corpus-state.json").write_text(json.dumps({"repos": {"other": {}}}), encoding="utf-8")
    assert rag_health.repo_verdict(repo, home)["verdict"] == "health_unknown_repo"


def test_default_home_comes_from_settings_home(tmp_path, monkeypatch):
    home, repo = _home(tmp_path, {"semantic_served_set": {"state": "unknown", "reason": "r", "checked_at": "2026-11-19T00:00:00Z"}})
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert rag_health.repo_verdict(repo)["verdict"] == "unknown"


def test_read_spawns_no_subprocess(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    assert rag_health.repo_verdict(repo, home) is None


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive root match is a Windows rule")
def test_root_match_is_case_and_separator_insensitive_on_windows(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    assert rag_health.repo_verdict(str(repo).upper().replace("\\", "/"), home) is None


def _semantic(tmp_path, block):
    home, repo = _home(tmp_path, {"semantic_served_set": OK}, extra={"semantic_search": block})
    return rag_health.repo_verdict(repo, home)


def test_a_completed_zero_eligible_ok_block_is_ok_empty_not_mid_recount_or_degraded(tmp_path):
    entry = _semantic(tmp_path, {"verdict": "ok", "reason": "no embed-eligible files",
                                 "indexed_files": 0, "eligible_files": 0, "checked_at": "2026-12-08T14:54:06Z"})
    assert entry is not None and entry["verdict"] == rag_health.OK_EMPTY
    assert rag_health.is_ok_empty(entry) and not rag_health.is_mid_recount(entry)
    assert entry["verdict"] not in ("degraded", rag_health.MID_RECOUNT)
    assert "mid_recount" not in entry and "no semantic evidence" in entry["reason"]


@pytest.mark.parametrize("block", [
    {"verdict": "ok", "reason": "census_in_progress_retry", "indexed_files": 0, "eligible_files": 0},
    {"verdict": "ok", "reason": "census_running", "indexed_files": 12, "eligible_files": 880},
    {"verdict": "ok", "indexed_files": 0, "eligible_files": 0},
    {"verdict": "indexing", "indexed_files": 0, "eligible_files": 0},
    {"verdict": "unknown", "reason": "census_in_progress_retry"},
    {"verdict": "unknown", "indexed_files": 0, "eligible_files": 0},
])
def test_an_in_progress_census_stays_mid_recount_and_distinct_from_ok_empty(tmp_path, block):
    entry = _semantic(tmp_path, block)
    assert rag_health.is_mid_recount(entry) and not rag_health.is_ok_empty(entry)
    assert entry["verdict"] != rag_health.OK_EMPTY


def test_an_ok_zero_block_with_a_census_reason_is_mid_recount_not_ok_empty(tmp_path):
    entry = _semantic(tmp_path, {"verdict": "ok", "reason": "census_in_progress_retry",
                                 "indexed_files": 0, "eligible_files": 0})
    assert entry["verdict"] == rag_health.MID_RECOUNT and "0/0 files indexed" in entry["reason"]


@pytest.mark.parametrize("verdict", ["broken", "no_collection"])
def test_failure_verdicts_keep_their_own_verdict(tmp_path, verdict):
    for counts in ({}, {"indexed_files": 0, "eligible_files": 0}):
        root = tmp_path / f"{verdict}-{len(counts)}"
        root.mkdir()
        entry = _semantic(root, {"verdict": verdict, "reason": "x", **counts})
        assert entry["verdict"] == verdict and not rag_health.is_ok_empty(entry)


def test_a_zero_eligible_non_ok_verdict_with_the_empty_reason_is_not_ok_empty(tmp_path):
    entry = _semantic(tmp_path, {"verdict": "broken", "reason": "no embed-eligible files",
                                 "indexed_files": 0, "eligible_files": 0})
    assert entry["verdict"] == "broken" and not rag_health.is_ok_empty(entry)


def test_a_fully_indexed_ok_semantic_block_is_not_mid_recount(tmp_path):
    block = {"verdict": "ok", "indexed_files": 880, "eligible_files": 880}
    home, repo = _home(tmp_path, {"semantic_served_set": OK}, extra={"semantic_search": block})
    assert rag_health.repo_verdict(repo, home) is None


def test_a_partial_non_ok_block_is_degraded_but_not_mid_recount(tmp_path):
    block = {"verdict": "broken", "indexed_files": 880, "eligible_files": 6846}
    home, repo = _home(tmp_path, {"semantic_served_set": OK}, extra={"semantic_search": block})
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "broken" and not rag_health.is_mid_recount(entry)


def test_a_record_without_corpus_health_is_mid_recount(tmp_path):
    home, repo = _home(tmp_path, {})
    (home / "corpus-state.json").write_text(json.dumps({"repos": {"demo": {}}}), encoding="utf-8")
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "health_unreadable" and rag_health.is_mid_recount(entry)


def test_a_truncated_corpus_state_is_mid_recount(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    (home / "corpus-state.json").write_text('{"repos": {"dem', encoding="utf-8")
    assert rag_health.is_mid_recount(rag_health.repo_verdict(repo, home))


def test_absent_health_files_are_not_mid_recount(tmp_path):
    home = tmp_path / "project-rag"
    home.mkdir()
    assert not rag_health.is_mid_recount(rag_health.repo_verdict(tmp_path / "x", home))
    assert not rag_health.is_mid_recount(None)


def test_an_unknown_repo_is_not_mid_recount(tmp_path):
    home, _repo = _home(tmp_path, {"semantic_served_set": OK})
    assert not rag_health.is_mid_recount(rag_health.repo_verdict(tmp_path / "elsewhere", home))


def test_a_non_json_read_failure_is_not_mid_recount(tmp_path):
    home, repo = _home(tmp_path, {"semantic_served_set": OK})
    (home / "corpus-state.json").write_bytes(b"\xff\xfe\x00bad")
    entry = rag_health.repo_verdict(repo, home)
    assert entry["verdict"] == "health_unreadable" and not rag_health.is_mid_recount(entry)
