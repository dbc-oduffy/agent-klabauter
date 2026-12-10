"""A reverify leg named no target for a run that recorded `no_test_target` is not-applicable, never refused."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops import test_leg_run as tlr

RUN = "warp-no-test-target-run"


def _repo(tmp_path: Path, manifest: dict) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    rec = repo / "state" / "warp" / RUN
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return repo


def _call(repo: Path, out: Path) -> tuple[int, dict]:
    code = tlr.main(["--repo-root", str(repo), "--run-id", RUN, "--out", str(out), "--"])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_empty_target_leg_with_a_no_test_target_record_is_not_applicable(tmp_path):
    repo = _repo(tmp_path, {"no_test_target": {"reason": "only an e2e spec written", "unmapped_paths": ["e2e/a.spec.ts"]}})
    code, data = _call(repo, tmp_path / "o.json")
    assert code == tlr.EXIT_OK
    assert data["not_applicable"] is True
    assert data["tests_run"] == 0 and not data.get("zero_run_cause")
    assert "only an e2e spec written" in data["summary"]


def test_empty_target_leg_without_the_record_is_still_refused(tmp_path):
    repo = _repo(tmp_path, {"test_targets": []})
    out = tmp_path / "o.json"
    code = tlr.main(["--repo-root", str(repo), "--run-id", RUN, "--out", str(out), "--"])
    assert code == tlr.EXIT_USAGE
    assert not out.exists()
