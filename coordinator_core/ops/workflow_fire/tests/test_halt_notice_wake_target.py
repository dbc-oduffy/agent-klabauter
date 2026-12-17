"""A halt notice wakes the run's owning session (its fire-intake caller), never a session a halt writer copied into run-stage."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_pauses, unlanded_ask
from coordinator_core.ops.workflow_fire import fire, notify

OWNER = "S-owner"
FOREIGN = "S-foreign"
WITNESS_RUNS = (
    "pipeline-research-20261213T024713-2bbeaf",
    "pipeline-research-20261213T030122-ce618a",
    "pipeline-research-20261213T011249-ce618a",
    "pipeline-research-20261213T010624-ce6ea8",
    "pipeline-research-20261213T030017-ce6ea8",
)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _rewritten_run(root: Path, run_id: str, *, intake: bool = True, minted: bool = False) -> None:
    """A run whose fire-intake names OWNER and whose run-stage a halt writer rewrote with FOREIGN."""
    rd = root / "state" / "warp" / run_id
    if intake:
        _write(rd / "fire-intake.json", {"caller_session_id": OWNER})
    stage = {"stage": "halted", "submitter_session_id": FOREIGN, "session_id": FOREIGN,
             "started_at": "2026-12-13T03:41:00Z", "last_activity_at": "2026-12-13T03:41:00Z" if minted else "2026-12-13T03:42:00Z"}
    if not minted:
        stage["staged_at"] = "2026-12-13T02:47:00Z"
    _write(rd / "run-stage.json", stage)
    _write(root / "scratch" / "warp" / run_id / "submission.json", {"run_id": run_id, "sizing_rel": "state/sizings/x.yaml"})


def _notice_files(root: Path) -> dict:
    d = Path(notice.notices_dir(str(root)))
    return {p.stem: p.read_text(encoding="utf-8").splitlines() for p in d.glob("*.jsonl")} if d.is_dir() else {}


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))


@pytest.mark.parametrize("run_id", WITNESS_RUNS)
def test_submitter_of_prefers_fire_intake_over_a_rewritten_run_stage(tmp_path: Path, run_id: str) -> None:
    _rewritten_run(tmp_path, run_id)
    assert failed_fire_halt.submitter_of(tmp_path, run_id) == OWNER


def test_submitter_of_reads_run_stage_only_without_an_intake(tmp_path: Path) -> None:
    _rewritten_run(tmp_path, WITNESS_RUNS[0], intake=False)
    assert failed_fire_halt.submitter_of(tmp_path, WITNESS_RUNS[0]) == FOREIGN


def test_submitter_of_ignores_a_halt_minted_run_stage_without_an_intake(tmp_path: Path) -> None:
    _rewritten_run(tmp_path, WITNESS_RUNS[0], intake=False, minted=True)
    assert failed_fire_halt.submitter_of(tmp_path, WITNESS_RUNS[0]) is None


@pytest.mark.parametrize("run_id", WITNESS_RUNS)
def test_halt_notice_rewrite_of_run_stage_does_not_retarget_the_wake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    _rewritten_run(tmp_path, run_id)
    monkeypatch.setattr(fire, "_write_record", lambda path, rec: rec)
    record = {"repo_root": str(tmp_path), "fire_id": "f1",
              "unlanded_halt": {"runs": [run_id], "halted": "run_failed", "reason": "never staged"}}
    out = notify._halt_notice(tmp_path / "fire.json", record)
    assert out.get("halt_notice_at")
    files = _notice_files(tmp_path)
    assert list(files) == [OWNER]
    assert len(files[OWNER]) == 1 and json.loads(files[OWNER][0])["run_id"] == run_id
    assert FOREIGN not in files


def test_unlanded_ask_sweep_summary_names_the_fire_intake_session(tmp_path: Path) -> None:
    run_id = WITNESS_RUNS[0]
    _rewritten_run(tmp_path, run_id)
    summary = unlanded_ask._summarise(tmp_path / "state" / "warp" / run_id, tmp_path / "scratch" / "warp" / run_id)
    assert summary["ses"] == OWNER


def test_unlanded_ask_sweep_summary_falls_back_to_run_stage_without_an_intake(tmp_path: Path) -> None:
    run_id = WITNESS_RUNS[0]
    _rewritten_run(tmp_path, run_id, intake=False)
    summary = unlanded_ask._summarise(tmp_path / "state" / "warp" / run_id, tmp_path / "scratch" / "warp" / run_id)
    assert summary["ses"] == FOREIGN


def test_unsized_recovery_sender_is_the_owner_not_the_copied_session(tmp_path: Path) -> None:
    run_id = WITNESS_RUNS[0]
    _rewritten_run(tmp_path, run_id)
    (tmp_path / "state" / "warp" / run_id / "ask.md").write_text("an ask\n", encoding="utf-8")
    text = halt_pauses.unsized_recovery_for(tmp_path, run_id)
    assert f"sender={OWNER}" in text
    assert f"sender={FOREIGN}" not in text
