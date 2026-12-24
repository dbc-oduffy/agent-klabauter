"""distill_read_runs, classify_runs on tracked outcomes, and removal_targets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.distill.warp_consumed import classify_runs, distill_read_runs, removal_targets

LOG = "state/distillation-log.md"


def _log(root: Path, rows: list[tuple[str, str]]) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    lines = ["## Run r1"] + [f"- state/warp/{run}/ -> {disp}, docs/wiki/p.md (run: r1)" for run, disp in rows]
    (root / "docs/wiki").mkdir(parents=True, exist_ok=True)
    (root / "docs/wiki/p.md").write_text("page\n", encoding="utf-8")
    (root / LOG).write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_only_consuming_rows_count_as_read(tmp_path: Path) -> None:
    _log(tmp_path, [(d.lower(), d) for d in ("DISTILLED", "PROMOTE", "EPHEMERAL", "PRESERVE", "SKIP")])
    assert distill_read_runs(tmp_path) == {"distilled", "promote", "ephemeral"}


def test_missing_log_is_empty_and_unreadable_log_is_none(tmp_path: Path) -> None:
    assert distill_read_runs(tmp_path) == set()
    (tmp_path / "state").mkdir()
    (tmp_path / LOG).write_bytes(b"\xff\xfe\x00bad")
    assert distill_read_runs(tmp_path) is None


def _run(root: Path, name: str, *, state: str | None = None, files: tuple[str, ...] = ()) -> Path:
    run = root / "state" / "warp" / name
    run.mkdir(parents=True)
    for f in files:
        (run / f).write_text("{}")
    if state is not None:
        evidence = root / "state" / "run-evidence" / name
        evidence.mkdir(parents=True)
        (evidence / "outcome.json").write_text(json.dumps({"state": state}))
    return run


@pytest.mark.parametrize("state", ["landed", "closed", "abandoned"])
def test_tracked_outcome_makes_a_run_terminal(tmp_path: Path, state: str) -> None:
    _run(tmp_path, "r", state=state, files=("run.json",))
    assert classify_runs(str(tmp_path), []) == {"r": "not-consumed"}


def test_other_states_and_held_work_stay_not_terminal(tmp_path: Path) -> None:
    _run(tmp_path, "halted", state="halted")
    _run(tmp_path, "kept", state="abandoned", files=("kept.json",))
    _run(tmp_path, "withheld", state="abandoned", files=("withheld-own-delta.json",))
    _run(tmp_path, "kept-closed", files=("kept.json", "run-outcome.json"))
    assert classify_runs(str(tmp_path), []) == {
        "halted": "not-terminal",
        "kept": "not-terminal",
        "withheld": "not-terminal",
        "kept-closed": "not-consumed",
    }


def test_removal_targets_skip_permanent_files(tmp_path: Path) -> None:
    plain = _run(tmp_path, "plain", files=("run.json",))
    assert removal_targets(plain) == [plain]
    kept = ("ask.md", "relayed-ask.md", "pm-intent.md", "requirements.md")
    mixed = _run(tmp_path, "mixed", files=kept + ("run.json",))
    assert removal_targets(mixed) == [mixed / "run.json"]
    assert removal_targets(_run(tmp_path, "reduced", files=kept)) == []
