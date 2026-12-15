"""dispatch.release_halted_path: a halted run's per-path release, with a reason."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import halted_hold_release, release_halted_path
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_STAMP = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
RUN = f"ask-{_STAMP}-aaaaaa"
COMMITTING = f"ask-{_STAMP}-bbbbbb"
WAITER = f"ask-{_STAMP}-cccccc"
HELD = "src/held.py"
OTHER = "src/other.py"


def _repo(tmp_path, *, status: str = "halted", manifest=None):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_creationflags())
    (tmp_path / OTHER).parent.mkdir(parents=True)
    (tmp_path / OTHER).write_text("wip\n", encoding="utf-8")  # dirty: a clean withheld path frees the run
    rdir = record_dir(tmp_path, RUN)
    rdir.mkdir(parents=True)
    marker = {"status": status, "run_artifacts": {"withheld": {HELD: "peer-held", OTHER: "peer-held"}}}
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    if manifest is not None:
        (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _call(root, **params):
    return release_halted_path._handler(params, root / ".git")


def _marker(root):
    return json.loads((record_dir(root, RUN) / "halted.json").read_text(encoding="utf-8"))


def test_op_is_registered() -> None:
    assert get_op_handler(release_halted_path.OP_NAME) is not None


def test_release_drops_only_that_path_and_records_the_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    out = _call(root, run_id=RUN, path=HELD, reason="criterion met at HEAD")

    assert out == {
        "ok": True, "run_id": RUN, "path": HELD, "released": True, "reason": "criterion met at HEAD", "park_reevaluation": [],
    }
    marker = _marker(root)
    assert marker["status"] == "halted"
    assert marker["run_artifacts"]["withheld"] == {OTHER: "peer-held"}
    assert marker["released_paths"][HELD]["reason"] == "criterion met at HEAD"
    assert halted_hold_release.held_paths(root, RUN, COMMITTING) == frozenset({OTHER})


def test_a_repeat_release_is_a_no_op_reply(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _call(root, run_id=RUN, path=HELD, reason="r")

    again = _call(root, run_id=RUN, path=HELD, reason="other words")

    assert again["ok"] is True and again["released"] is False and again["reason"] == "r"
    assert again["park_reevaluation"] == []


def test_a_blank_reason_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="  ")

    assert out["ok"] is False and "reason" in out["error"]
    assert _marker(root) == before


def test_a_path_a_halted_run_neither_withholds_nor_declares_is_ok_not_held_and_writes_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = _marker(root)

    out = _call(root, run_id=RUN, path="src/unrelated.py", reason="r")

    assert out == {
        "ok": True, "run_id": RUN, "path": "src/unrelated.py", "released": False,
        "reason": release_halted_path.RELEASE_NOT_HELD, "park_reevaluation": [],
    }
    assert _marker(root) == before


def _park_waiter(root, monkeypatch: pytest.MonkeyPatch, owners: dict, holder: str = RUN) -> str:
    """Park WAITER on `run_landed: holder` writing HELD; `owners` maps a path to a live owner run id."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, stage_wait

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / "settings"))
    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda r, path, *, exclude_run_id, include_waiting=False: {"run_id": owners.get(path), "state": None},
    )
    stage_wait.park(root, WAITER, [{"kind": "run_landed", "ref": holder}], [HELD, OTHER], session_id="s1")
    return WAITER


def _wait_record(root):
    from coordinator_core.ops.dispatch_emit import stage_wait

    return stage_wait.read(root, WAITER)


def test_release_starts_a_waiter_parked_on_the_died_mid_stage_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    marker = _marker(root)
    (record_dir(root, RUN) / "halted.json").write_text(json.dumps({**marker, "halted": "died_mid_stage"}), encoding="utf-8")
    _park_waiter(root, monkeypatch, {})

    out = _call(root, run_id=RUN, path=HELD, reason="holder died; release for the parked waiter")

    assert out["ok"] is True and out["released"] is True
    assert [(a["waiter"], a["owner"], a["action"], a["started"]) for a in out["park_reevaluation"]] == [
        (WAITER, RUN, "release-uncontended", True)
    ]
    record = _wait_record(root)
    assert record["started"] is True and record["proceeded_without"] == [RUN]


def test_release_keeps_a_waiter_whose_path_has_a_live_owner_parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _park_waiter(root, monkeypatch, {OTHER: COMMITTING})
    before = _wait_record(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True and out["released"] is True
    assert out["park_reevaluation"] == [{"waiter": WAITER, "owner": RUN, "action": "still-held"}]
    assert _wait_record(root) == before and before["started"] is False


def test_a_repeat_release_still_re_evaluates_the_waiters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _park_waiter(root, monkeypatch, {OTHER: COMMITTING})
    first = _call(root, run_id=RUN, path=HELD, reason="first")
    assert [(a["waiter"], a["action"]) for a in first["park_reevaluation"]] == [(WAITER, "still-held")]
    owners_gone = {}
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda r, path, *, exclude_run_id, include_waiting=False: {"run_id": owners_gone.get(path), "state": None},
    )

    again = _call(root, run_id=RUN, path=HELD, reason="second")

    assert again["released"] is False and again["reason"] == "first"
    assert [(a["waiter"], a["action"]) for a in again["park_reevaluation"]] == [(WAITER, "release-uncontended")]
    assert _wait_record(root)["started"] is True


def test_the_not_held_halted_holder_still_releases_its_uncontended_waiter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    rdir = record_dir(root, RUN)
    (rdir / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "died_mid_stage", "run_artifacts": {"withheld": {}}}), encoding="utf-8"
    )
    _park_waiter(root, monkeypatch, {})

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True and out["released"] is False and out["reason"] == "not-held"
    assert [(a["waiter"], a["action"], a["started"]) for a in out["park_reevaluation"]] == [(WAITER, "release-uncontended", True)]
    assert _wait_record(root)["proceeded_without"] == [RUN]


def test_a_failed_re_evaluation_leaves_the_release_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait

    root = _repo(tmp_path)

    def boom(root, holder):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(stage_wait, "release_on_holder_release", boom)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True and out["released"] is True
    assert out["park_reevaluation"] == [] and "scan failed" in out["park_reevaluation_error"]


def test_a_landed_holder_is_not_re_evaluated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path, status="landed")
    _park_waiter(root, monkeypatch, {})

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert "park_reevaluation" not in out and _wait_record(root)["started"] is False


def test_a_manifest_declared_path_released_per_path_is_dropped_from_holds(tmp_path: Path) -> None:
    root = _repo(tmp_path, manifest={"rows": [{"id": "C1", "writes": ["docs/declared.md"]}]})

    out = _call(root, run_id=RUN, path="docs/declared.md", reason="dirt is the landing run's")

    assert out["ok"] is True and out["released"] is True
    holds = [("docs/declared.md", RUN), (HELD, RUN)]
    assert halted_hold_release.without_released_paths(root, holds) == [(HELD, RUN)]


def test_a_landed_run_is_an_idempotent_ok_and_writes_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="landed")
    before = _marker(root)

    first = _call(root, run_id=RUN, path=HELD, reason="r")
    again = _call(root, run_id=RUN, path=HELD, reason="r")

    expected = {"ok": True, "run_id": RUN, "path": HELD, "released": False, "reason": "recorded-landed"}
    assert first == expected and again == expected
    assert _marker(root) == before


def test_a_run_with_no_marker_whose_stage_reads_landed_is_ok(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()
    (record_dir(root, RUN) / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True and out["released"] is False


def test_a_superseded_run_is_ok_released_false_and_its_marker_is_unchanged(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="superseded")
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out == {
        "ok": True, "run_id": RUN, "path": HELD, "released": False, "reason": release_halted_path.RELEASE_RECORDED_SUPERSEDED,
    }
    assert _marker(root) == before


@pytest.mark.parametrize("status", ["resumed"])
def test_a_run_that_is_neither_halted_nor_landed_is_still_refused(tmp_path: Path, status) -> None:
    root = _repo(tmp_path, status=status)
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert f'dropped=["{HELD}"]' in out["error"] and "dispatch.record_halted_run_landed" in out["error"]
    assert _marker(root) == before


def test_a_markerless_run_is_refused_without_the_landing_hint(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert "dropped=" not in out["error"] and "record_halted_run_landed" not in out["error"]


def test_a_run_with_no_marker_and_a_staged_stage_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()
    (record_dir(root, RUN) / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")

    assert _call(root, run_id=RUN, path=HELD, reason="r")["ok"] is False


LEGACY = f"ask-{_STAMP}-dddddd"
LEGACY_PATH = "tools/likeness/native_autorun.py"


def _legacy_parked(root, monkeypatch: pytest.MonkeyPatch, owners: dict) -> None:
    """A cbf9a7-shaped waiter: a halted `parked` marker naming RUN in `waits_on`, no stage-wait record file."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / "settings"))
    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda r, path, *, exclude_run_id, include_waiting=False: {"run_id": owners.get(path), "state": None},
    )
    sizing = "state/sizings/legacy.yaml"
    (root / sizing).parent.mkdir(parents=True, exist_ok=True)
    (root / sizing).write_text("deliverable_id: dlv-legacy\n", encoding="utf-8")
    rdir = record_dir(root, LEGACY)
    rdir.mkdir(parents=True)
    (rdir / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "parked", "waits_on": [RUN], "sizing_rel": sizing,
        "reason": f"parked: stage-wait: writes overlap live run {RUN}; parked until it lands",
    }), encoding="utf-8")
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C3", "writes": [LEGACY_PATH]}]}), encoding="utf-8")
    marker = _marker(root)
    (record_dir(root, RUN) / "halted.json").write_text(json.dumps({**marker, "halted": "died_mid_stage"}), encoding="utf-8")


def test_a_legacy_parked_marker_is_reported_by_stage_wait_status_and_no_record_file_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait, stage_wait_status

    root = _repo(tmp_path)
    _legacy_parked(root, monkeypatch, {})

    out = stage_wait_status.stage_wait_status({"run_id": LEGACY}, root)

    assert out["exit_code"] == 0 and out["status"] == "waiting"
    assert [(b["kind"], b["ref"]) for b in out["blockers"]] == [("run_end", RUN)]
    assert not stage_wait._path(root, LEGACY).exists()


def test_release_resumes_a_legacy_parked_run_once_no_live_holder_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import stage_wait, stage_wait_status

    root = _repo(tmp_path)
    _legacy_parked(root, monkeypatch, {})

    out = _call(root, run_id=RUN, path=LEGACY_PATH, reason="holder died; its overlap no longer holds")

    assert out["ok"] is True and out["released"] is False and out["reason"] == release_halted_path.RELEASE_NOT_HELD
    assert [(a["waiter"], a["owner"], a["action"], a["started"]) for a in out["park_reevaluation"]] == [
        (LEGACY, RUN, "release-uncontended", True)
    ]
    after = stage_wait.read(root, LEGACY)
    assert after["started"] is True and after["proceeded_without"] == [RUN] and "legacy_marker" not in after
    assert stage_wait_status.stage_wait_status({"run_id": LEGACY}, root)["blockers"] == []
    assert len(spool.list_pending(str(root))) == 1


def test_release_keeps_a_legacy_parked_run_whose_path_has_a_live_owner_parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import stage_wait_status

    root = _repo(tmp_path)
    _legacy_parked(root, monkeypatch, {LEGACY_PATH: COMMITTING})

    out = _call(root, run_id=RUN, path=LEGACY_PATH, reason="holder died")

    assert [(a["waiter"], a["action"]) for a in out["park_reevaluation"]] == [(LEGACY, "still-held")]
    assert stage_wait_status.stage_wait_status({"run_id": LEGACY}, root)["status"] == "waiting"
    assert spool.list_pending(str(root)) == []


def test_a_stop_after_plan_park_is_not_a_legacy_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait

    root = _repo(tmp_path)
    _legacy_parked(root, monkeypatch, {})
    (record_dir(root, LEGACY) / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "parked", "waits_on": {"stop_after": "plan"}}), encoding="utf-8"
    )

    assert stage_wait.read(root, LEGACY) is None
    assert _call(root, run_id=RUN, path=LEGACY_PATH, reason="r")["park_reevaluation"] == []
