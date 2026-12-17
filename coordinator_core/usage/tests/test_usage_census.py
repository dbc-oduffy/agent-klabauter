"""usage_census: census counts and the per-run report over a tmp state/warp tree."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.usage import usage_census
from coordinator_core.usage.usage_record import TOKEN_FIELDS


def _write(root: Path, run: str, body: dict) -> None:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    (d / "usage.json").write_text(json.dumps(body), encoding="utf-8")


def _tree(root: Path) -> None:
    tokens = {f: 1 for f in TOKEN_FIELDS}
    _write(root, "full", {"agents": [{"model": "m", **tokens}], "run_total": tokens})
    _write(root, "bare", {"as_of": "terminal-commit", "unsettled": []})
    _write(root, "reasoned", {"unsettled": [], "usage_reason": "close record carries no session_id"})


def test_census_counts_and_buckets(tmp_path):
    _tree(tmp_path)
    assert usage_census.census(tmp_path) == {
        "total": 3,
        "populated": 1,
        "lacking_run_total": 2,
        "by_reason": {"bare": 1, "close record carries no session_id": 1},
    }


def test_run_report_flags_bare_and_passes_full(tmp_path):
    _tree(tmp_path)
    bare = usage_census.run_report(tmp_path, "bare")
    assert bare["populated"] is False and bare["defects"] and bare["usage_reason"] is None
    assert usage_census.run_report(tmp_path, "full")["populated"] is True
    reasoned = usage_census.run_report(tmp_path, "reasoned")
    assert reasoned["usage_reason"] == "close record carries no session_id"
    assert usage_census.run_report(tmp_path, "absent")["populated"] is False


def test_main_prints_json_and_is_read_only(tmp_path, capsys):
    _tree(tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    assert usage_census.main(["--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 3
    assert usage_census.main(["--root", str(tmp_path), "--run", "full"]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "full"
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
