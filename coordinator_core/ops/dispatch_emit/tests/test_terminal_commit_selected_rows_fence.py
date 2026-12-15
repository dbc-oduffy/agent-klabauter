"""terminal_commit refuses a changed path outside a selected-rows stage's fence (``outside-selected-rows``)."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY, REFUSED_OUTSIDE_SELECTED_ROWS
from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import _selected_rows_fence_findings

RUN = "run-abc"


def _record(tmp_path):
    record = tmp_path / "state" / "warp" / RUN
    record.mkdir(parents=True)
    return record


def _manifest(record, **data) -> None:
    (record / "manifest.json").write_text(json.dumps(data), encoding="utf-8")


def _stage(record, **data) -> None:
    (record / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")


def _reasons(findings) -> list:
    return [(f.path, f.reason) for f in findings]


def test_a_path_outside_the_fence_refuses_naming_it(tmp_path) -> None:
    record = _record(tmp_path)
    _manifest(record, **{FENCE_KEY: ["pkg/c2.py", "tests/test_c2.py"]})

    out = _selected_rows_fence_findings(tmp_path, RUN, ["pkg/c2.py", "pkg/other.py", "tests/test_c2.py"])

    assert _reasons(out) == [("pkg/other.py", REFUSED_OUTSIDE_SELECTED_ROWS)]
    assert REFUSED_OUTSIDE_SELECTED_ROWS == "outside-selected-rows"


def test_fenced_paths_and_the_run_record_dir_are_exempt(tmp_path) -> None:
    record = _record(tmp_path)
    _manifest(record, **{FENCE_KEY: ["pkg/c2.py"]})

    out = _selected_rows_fence_findings(tmp_path, RUN, ["./pkg/c2.py", f"state/warp/{RUN}/manifest.json"])

    assert out == []


def test_the_plan_and_its_cited_sizing_are_landing_bookkeeping_the_fence_exempts(tmp_path) -> None:
    record = _record(tmp_path)
    _manifest(record, **{FENCE_KEY: ["pkg/c2.py"]})
    (tmp_path / "plans").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "state" / "sizings" / "s1.md").write_text("x\n", encoding="utf-8")
    (tmp_path / "plans" / "p.md").write_text(
        "---\nsizing_object: state/sizings/s1.md\n---\nbody\n", encoding="utf-8"
    )
    changed = ["plans/p.md", "state/sizings/s1.md", "state/sizings/other.md", "pkg/other.py"]

    out = _selected_rows_fence_findings(tmp_path, RUN, changed, "plans/p.md")

    assert _reasons(out) == [
        ("state/sizings/other.md", REFUSED_OUTSIDE_SELECTED_ROWS),
        ("pkg/other.py", REFUSED_OUTSIDE_SELECTED_ROWS),
    ]
    assert len(_selected_rows_fence_findings(tmp_path, RUN, changed)) == 4


def test_an_empty_fence_refuses_every_changed_path(tmp_path) -> None:
    record = _record(tmp_path)
    _manifest(record, **{FENCE_KEY: []})

    assert _reasons(_selected_rows_fence_findings(tmp_path, RUN, ["a.py"])) == [("a.py", REFUSED_OUTSIDE_SELECTED_ROWS)]


def test_a_manifest_without_the_fence_key_is_unaffected(tmp_path) -> None:
    record = _record(tmp_path)
    _manifest(record, rows=[])
    _stage(record, staged_at="x")

    assert _selected_rows_fence_findings(tmp_path, RUN, ["anything.py"]) == []


def test_no_record_or_no_run_id_is_unaffected(tmp_path) -> None:
    assert _selected_rows_fence_findings(tmp_path, RUN, ["a.py"]) == []
    assert _selected_rows_fence_findings(tmp_path, None, ["a.py"]) == []


def test_a_selected_rows_stage_record_with_an_unreadable_manifest_refuses(tmp_path) -> None:
    record = _record(tmp_path)
    _stage(record, **{FENCE_KEY: True})
    (record / "manifest.json").write_text("{not json", encoding="utf-8")

    assert _reasons(_selected_rows_fence_findings(tmp_path, RUN, ["a.py"])) == [("a.py", REFUSED_OUTSIDE_SELECTED_ROWS)]


def test_a_selected_rows_stage_record_with_a_manifest_lacking_the_fence_refuses(tmp_path) -> None:
    record = _record(tmp_path)
    _stage(record, **{FENCE_KEY: True})
    _manifest(record, rows=[])

    out = _selected_rows_fence_findings(tmp_path, RUN, ["a.py", f"state/warp/{RUN}/run-stage.json"])

    assert _reasons(out) == [("a.py", REFUSED_OUTSIDE_SELECTED_ROWS)]
