"""review_prep_bind.check_bind / record_bind: footprint check against a halted run."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops import review_prep_bind as rpb
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-bind1"


def _stage(root: Path, *, status: str = "halted", add_writes=()) -> Path:
    d = record_dir(root, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(
        json.dumps({"review_declared_paths": ["src/a.py", "pkg/"], "rows": [{"writes": ["src/b.py"]}]}),
        encoding="utf-8",
    )
    (d / "halted.json").write_text(json.dumps({"status": status, "sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    if add_writes:
        (d / "add_writes.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in add_writes), encoding="utf-8"
        )
    return d


def test_in_footprint_paths_accepted(tmp_path):
    _stage(tmp_path, add_writes=[{"chunk": "C1", "path": "src/c.py", "reason": "r", "witness": "sess"}])
    r = rpb.check_bind(tmp_path, RUN, ["src/a.py", "./src/b.py", "pkg/deep/x.py", "src/c.py"])
    assert r["ok"] is True and r["refusal"] is None
    assert r["paths"] == ["pkg/deep/x.py", "src/a.py", "src/b.py", "src/c.py"]
    assert r["added"] == ["src/c.py"]


def test_undeclared_path_refused_naming_it(tmp_path):
    _stage(tmp_path)
    r = rpb.check_bind(tmp_path, RUN, ["src/a.py", "src/zzz.py", "other/q.py"])
    assert r["ok"] is False
    assert "src/zzz.py" in r["refusal"] and "other/q.py" in r["refusal"] and "src/a.py" not in r["refusal"]


def test_directory_footprint_does_not_match_a_sibling_prefix(tmp_path):
    _stage(tmp_path)
    r = rpb.check_bind(tmp_path, RUN, ["pkgx/y.py"])
    assert r["ok"] is False and "pkgx/y.py" in r["refusal"]


def test_add_write_without_witness_refused(tmp_path):
    _stage(tmp_path, add_writes=[
        {"chunk": "C1", "path": "src/nw.py", "reason": "r", "witness": ""},
        {"chunk": "C1", "path": "src/nw2.py", "reason": "r"},
    ])
    r = rpb.check_bind(tmp_path, RUN, ["src/nw.py", "src/nw2.py"])
    assert r["ok"] is False and "src/nw.py" in r["refusal"] and "src/nw2.py" in r["refusal"]


def test_non_halted_run_refused(tmp_path):
    _stage(tmp_path, status="running")
    r = rpb.check_bind(tmp_path, RUN, ["src/a.py"])
    assert r["ok"] is False and f"run {RUN} is not halted" in r["refusal"]


def test_unsafe_run_id_refused_naming_it(tmp_path):
    r = rpb.check_bind(tmp_path, "../evil", ["src/a.py"])
    assert r["ok"] is False and "../evil" in r["refusal"]


def test_record_bind_writes_frozen_bind(tmp_path):
    d = tmp_path / "rec"
    target = rpb.record_bind(d, "abc123", "run-prefix", ["b.py", "a.py"], ["b.py"])
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "base": "abc123", "slice_prefix": "run-prefix", "paths": ["a.py", "b.py"], "added": ["b.py"],
    }
    named = rpb.record_bind(
        d, "abc123", "run-prefix", ["a.py"], [], "sess/pre-review/manifest.json",
    )
    body = json.loads(named.read_text(encoding="utf-8"))
    assert body["pre_review_manifest"] == "sess/pre-review/manifest.json"
    assert body["paths"] == ["a.py"] and body["added"] == []


def test_regenerate_without_a_recorded_bind_refuses(tmp_path):
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and r["refusal"] == f"no bind recorded for run {RUN}"
