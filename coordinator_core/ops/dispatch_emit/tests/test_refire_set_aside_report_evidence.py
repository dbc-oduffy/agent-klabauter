"""A refire keeps a finished row's report as that row's evidence, on every route that does not run the row."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import (
    ask_stage,
    kept_work,
    land_run,
    land_run_halt,
    requirements_ledger,
    resume_snapshot,
)
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, StageManifest
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.commit_request import parse_marker
from coordinator_core.ops.dispatch_emit.emit import _dispatch_report_path
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

PLAN_REL = "docs/plans/p.md"
SIZING_REL = "state/sizings/review-only.yaml"
KEPT_RUN = "r1"
RUN = "r2"
REPORT = "DONE: C1"
WRITES = {"C1": "docs/x/C1.md", "C2": "docs/x/C2.md"}


def _put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _plan(root: Path, *, sizing: str = "") -> None:
    (root / ".git").mkdir(exist_ok=True)
    rows = "".join(
        f"- id: {rid}\n  title: t{rid}\n  change_kind: doc-edit\n  surface: {w}\n  writes:\n    - {w}\n"
        for rid, w in WRITES.items()
    )
    head = "title: p\n" + (f"sizing_object: {sizing}\n" if sizing else "")
    _put(root / PLAN_REL, f"---\n{head}---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n")


def _report(root: Path, rid: str) -> Path:
    return root / _dispatch_report_path(PLAN_REL, rid)


def _archive(root: Path, rid: str = "C1") -> Path:
    return _report(root, rid).with_name(f"{rid}.prior.md")


def _set_aside_by_hand(root: Path) -> None:
    """Leave only the archive, as a stage before the record existed did."""
    _put(_archive(root), REPORT)
    _report(root, "C1").unlink()


def _keep(root: Path) -> None:
    kept_work.write(
        root / "state/warp" / KEPT_RUN,
        {"C1": {"paths": {WRITES["C1"]: kept_work.fingerprint(root, WRITES["C1"])}}},
        None,
    )


def _product(root: Path) -> None:
    _put(root / WRITES["C1"], "bytes")
    _put(_report(root, "C1"), REPORT)
    _keep(root)


def _stage(root: Path, run_id: str, *, kept: bool = False, **params) -> dict:
    if kept:
        resume_snapshot.write(root, run_id, PLAN_REL, [], ["C1", "C2"], kept=("C1",), kept_run=KEPT_RUN)
        params["only_rows"] = ["C1", "C2"]
    reply = _handler({"run_id": run_id, "plan_path": PLAN_REL, **params}, repo_root=root)
    out = dict(read_stage_reply(root, {k: v for k, v in reply.items() if k in ("manifest_handle", "error")}))
    out.update({k: v for k, v in reply.items() if k not in ("manifest_handle", "error")})
    if "manifest_handle" in reply:
        out["manifest_path"] = reply["manifest_handle"]["path"]
    return out


def _resumes(root: Path, run_id: str, prior: str) -> None:
    _put(
        root / "state/warp" / run_id / requirements_ledger.RUN_FILE,
        json.dumps({requirements_ledger.RESUMED_FROM_FIELD: prior}),
    )


def _withheld(root: Path, reply: dict) -> tuple[dict, dict]:
    """Both landing paths' withholds once C2 has run, so C1 counts as unexecuted only if its report is gone."""
    assert "error" not in reply, reply
    _put(_report(root, "C2"), "DONE: C2")
    manifest = StageManifest.from_json(json.loads((root / reply["manifest_path"]).read_text(encoding="utf-8")))
    request = parse_marker((root / manifest.marker_path).read_text(encoding="utf-8"))
    _put(root / "run.mjs", f"{ASK_MANIFEST_MARKER}{reply['manifest_path']}\n")
    record_rel = Path(reply["manifest_path"]).parent.as_posix()
    return (
        land_run.unexecuted_withholds(root, request, manifest.rows),
        land_run_halt.unexecuted_withholds(root, "run.mjs", {}, record_rel),
    )


def _rows(reply: dict) -> dict:
    assert "error" not in reply, reply
    return {r["id"]: r for r in reply["rows"]}


def _assert_lands(root: Path, reply: dict) -> None:
    assert _report(root, "C1").is_file(), "the finished row's report is gone from its live path"
    assert _report(root, "C1").read_text(encoding="utf-8") == REPORT
    assert _withheld(root, reply) == ({}, {})


# -- route 1: review-only ---------------------------------------------------------------------


def test_a_review_only_stage_leaves_the_finished_report_landable(tmp_path):
    _plan(tmp_path)
    _product(tmp_path)
    _assert_lands(tmp_path, _stage(tmp_path, RUN, review_only=True))


def test_a_stage_of_a_review_only_sizing_leaves_the_finished_report_landable(tmp_path):
    _put(tmp_path / SIZING_REL, "scope: review-only\n")
    _plan(tmp_path, sizing=SIZING_REL)
    _product(tmp_path)
    _assert_lands(tmp_path, _stage(tmp_path, RUN))


# -- route 2: a refused stage -----------------------------------------------------------------


def test_a_refused_stage_leaves_an_earlier_rows_report_in_place(tmp_path, monkeypatch):
    def _hold_c2(root, raw, sizing_rel, *, row_id, **_):
        return ("held for a ruling" if row_id == "C2" else None), None

    monkeypatch.setattr(ask_stage, "_row_ruling_judgement", _hold_c2)
    _plan(tmp_path)
    _product(tmp_path)
    reply = _stage(tmp_path, RUN)
    assert "error" in reply, reply
    assert _report(tmp_path, "C1").is_file(), "the refused stage moved the report"
    assert not _archive(tmp_path).exists()


# -- route 3: a halt between stage and launch -------------------------------------------------


def test_a_second_stage_of_a_kept_row_restores_the_set_aside_report(tmp_path):
    _plan(tmp_path)
    _product(tmp_path)
    _rows(_stage(tmp_path, KEPT_RUN))  # staged, never launched
    assert _archive(tmp_path).is_file()
    _resumes(tmp_path, RUN, KEPT_RUN)
    reply = _stage(tmp_path, RUN, kept=True)
    assert _rows(reply)["C1"].get("kept_from") == KEPT_RUN
    _assert_lands(tmp_path, reply)


def test_a_run_already_halted_with_only_the_archive_recovers(tmp_path):
    _plan(tmp_path)
    _product(tmp_path)
    _set_aside_by_hand(tmp_path)
    reply = _stage(tmp_path, RUN, kept=True)
    assert _rows(reply)["C1"].get("kept_from") == KEPT_RUN
    _assert_lands(tmp_path, reply)


# -- what must still be refused ---------------------------------------------------------------


def test_a_launched_row_with_no_new_report_is_withheld_despite_a_valid_archive(tmp_path):
    _plan(tmp_path)
    _product(tmp_path)
    reply = _stage(tmp_path, RUN)
    assert _archive(tmp_path).read_text(encoding="utf-8") == REPORT
    normal, halted = _withheld(tmp_path, reply)
    assert not _report(tmp_path, "C1").exists()
    assert "C1" in normal[WRITES["C1"]]
    assert "C1" in halted[WRITES["C1"]]


def _stage_over_recorded_archive(root: Path, damage) -> dict:
    _plan(root)
    _product(root)
    _rows(_stage(root, KEPT_RUN))
    damage(_archive(root))
    _resumes(root, RUN, KEPT_RUN)
    return _stage(root, RUN, kept=True)


def _assert_named_and_refused(root: Path, reply: dict, verdict: str) -> None:
    assert "kept_from" not in _rows(reply)["C1"]
    assert not _report(root, "C1").exists()
    named = json.dumps(reply.get("set_aside_reports"))
    assert "C1" in named, reply.get("set_aside_reports")
    assert _archive(root).relative_to(root).as_posix() in named
    assert verdict in named


def test_a_changed_archive_is_not_accepted_and_is_named(tmp_path):
    reply = _stage_over_recorded_archive(tmp_path, lambda a: _put(a, "DONE: edited"))
    _assert_named_and_refused(tmp_path, reply, "changed")


def test_a_missing_archive_is_not_accepted_and_is_named(tmp_path):
    reply = _stage_over_recorded_archive(tmp_path, Path.unlink)
    _assert_named_and_refused(tmp_path, reply, "missing")


def test_a_restored_report_of_a_row_that_then_launches_is_set_aside_again(tmp_path):
    _plan(tmp_path)
    _product(tmp_path)
    _set_aside_by_hand(tmp_path)
    _put(
        tmp_path / "state/warp" / RUN / requirements_ledger.NOTES_FILE,
        json.dumps({"note": "redo C1 by hand"}) + "\n",
    )
    reply = _stage(tmp_path, RUN, kept=True)
    assert "kept_from" not in _rows(reply)["C1"]
    assert not _report(tmp_path, "C1").exists()
    assert _archive(tmp_path).read_text(encoding="utf-8") == REPORT
