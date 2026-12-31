"""dispatch.release_halted_path: a halted or never-staged run's per-path release, with a reason."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from coordinator_core.ipc import get_op_handler
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index, release_halted_path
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
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_creationflags())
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


def test_a_released_path_of_a_cancelled_run_is_no_longer_declared_against_a_peers_leg(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import live_write_guard

    root = _repo(tmp_path, manifest={"rows": [{"id": "C1", "writes": [HELD, OTHER]}]})
    path = record_dir(root, RUN) / "halted.json"
    path.write_text(json.dumps({**_marker(root), "halted": "cancelled"}), encoding="utf-8")
    assert live_write_guard._declaring_peers(root, COMMITTING, HELD) == [RUN]

    assert _call(root, run_id=RUN, path=HELD, reason="landed by hand")["released"] is True

    assert live_write_guard._declaring_peers(root, COMMITTING, HELD) == []
    assert live_write_guard._declaring_peers(root, COMMITTING, OTHER) == [RUN]
    assert (_marker(root)["status"], _marker(root)["halted"]) == ("halted", "cancelled")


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


def test_a_superseded_release_drops_only_that_path_from_both_records(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="superseded")
    halted_withheld_index.add_run(root, RUN, [HELD, OTHER], declared=[HELD, OTHER], at_ns=1)

    out = _call(root, run_id=RUN, path=HELD, reason="why")

    assert out == {
        "ok": True, "run_id": RUN, "path": HELD, "released": False, "reason": release_halted_path.RELEASE_RECORDED_SUPERSEDED,
    }
    marker = _marker(root)
    assert marker["status"] == "superseded"
    assert marker["run_artifacts"]["withheld"] == {OTHER: "peer-held"}
    assert marker["released_paths"][HELD]["reason"] == "why"
    entry = halted_withheld_index.run_entry(root, RUN)
    assert entry.paths == (OTHER,) and entry.at_ns == 1


@pytest.mark.parametrize("path", [HELD, "src/never.py"])
def test_a_superseded_release_with_nothing_to_drop_writes_nothing(tmp_path: Path, path: str) -> None:
    root = _repo(tmp_path, status="superseded")
    halted_withheld_index.add_run(root, RUN, [HELD, OTHER])
    _call(root, run_id=RUN, path=HELD, reason="first")
    marker_file = record_dir(root, RUN) / "halted.json"
    index_file = root / halted_withheld_index.INDEX_DIR / f"{RUN}.json"
    before = (marker_file.read_bytes(), index_file.read_bytes())

    out = _call(root, run_id=RUN, path=path, reason="second")

    assert out["reason"] == release_halted_path.RELEASE_RECORDED_SUPERSEDED and out["released"] is False
    assert (marker_file.read_bytes(), index_file.read_bytes()) == before


def test_a_superseded_release_clears_an_index_entry_its_marker_already_dropped(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="superseded")
    halted_withheld_index.add_run(root, RUN, ["src/stale.py"])
    before = _marker(root)

    _call(root, run_id=RUN, path="src/stale.py", reason="r")

    assert halted_withheld_index.run_entry(root, RUN) is None
    after = _marker(root)
    assert after["released_paths"]["src/stale.py"]["reason"] == "r"
    assert after["run_artifacts"]["withheld"] == before["run_artifacts"]["withheld"]


@pytest.mark.parametrize("status", ["resumed"])
def test_a_run_that_is_neither_halted_nor_landed_is_still_refused(tmp_path: Path, status) -> None:
    root = _repo(tmp_path, status=status)
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert f'dropped=["{HELD}"]' in out["error"] and "dispatch.record_halted_run_landed" in out["error"]
    assert _marker(root) == before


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


FE = f"ask-{_STAMP}-eeeeee"
FE_PATH = "scripts/check_likeness_pipeline_exit.py"
FE_OTHER = "scripts/other_declared.py"


def _never_staged(tmp_path: Path):
    """The fe7232 shape: a run dir with only its resume script files and a live-index declaration."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_creationflags())
    rdir = record_dir(tmp_path, FE)
    rdir.mkdir(parents=True)
    (rdir / "resume-script.workflow.mjs").write_text("// resume\n", encoding="utf-8")
    (rdir / "resume-script.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    assert live_run_index.stage(tmp_path, FE, [FE_PATH, FE_OTHER], 1.0)
    return tmp_path


def _footprint(root) -> list:
    from coordinator_core.ops.dispatch_emit import live_run_index

    return live_run_index._load(root, live_run_index.index_path(root))[FE]["footprint"]


def test_a_never_staged_run_releases_one_declared_path_and_journals_it(tmp_path: Path) -> None:
    root = _never_staged(tmp_path)

    out = _call(root, run_id=FE, path=FE_PATH, reason="owner authorized", session_id="s1")

    assert out == {"ok": True, "run_id": FE, "path": FE_PATH, "released": True, "reason": "owner authorized"}
    assert _footprint(root) == [FE_OTHER]
    journal = json.loads((record_dir(root, FE) / release_halted_path.ORPHAN_RELEASE_JOURNAL).read_text(encoding="utf-8"))
    assert set(journal) == {FE_PATH}
    assert journal[FE_PATH]["reason"] == "owner authorized" and journal[FE_PATH]["session"] == "s1" and journal[FE_PATH]["at"]


def test_a_repeat_never_staged_release_echoes_the_first_reason(tmp_path: Path) -> None:
    root = _never_staged(tmp_path)
    _call(root, run_id=FE, path=FE_PATH, reason="first")

    out = _call(root, run_id=FE, path=FE_PATH, reason="second")

    assert out == {"ok": True, "run_id": FE, "path": FE_PATH, "released": False, "reason": "first"}
    assert _footprint(root) == [FE_OTHER]


def test_a_never_staged_run_with_a_live_fire_is_refused_and_nothing_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    root = _never_staged(tmp_path)
    monkeypatch.setattr(run_token, "is_live", lambda _root, rid: rid == FE)

    out = _call(root, run_id=FE, path=FE_PATH, reason="r")

    assert out["ok"] is False and "live fire" in out["error"]
    assert _footprint(root) == [FE_PATH, FE_OTHER]
    assert not (record_dir(root, FE) / release_halted_path.ORPHAN_RELEASE_JOURNAL).exists()


def test_a_never_staged_run_with_a_claimed_fire_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    root = _never_staged(tmp_path)
    monkeypatch.setattr(run_token, "_read_rec", lambda _root, rid, **kind: {"claimed": True} if kind.get("claimed") else None)

    assert _call(root, run_id=FE, path=FE_PATH, reason="r")["ok"] is False
    assert _footprint(root) == [FE_PATH, FE_OTHER]


def test_a_never_staged_run_is_still_refused_for_a_path_it_does_not_declare(tmp_path: Path) -> None:
    root = _never_staged(tmp_path)

    out = _call(root, run_id=FE, path="scripts/unrelated.py", reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert _footprint(root) == [FE_PATH, FE_OTHER]


def _staged_fireless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str):
    """The a8a776 shape: markerless, run-stage staged, a manifest declaring a path, no fire; `owner` is the liveness verdict."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.warm import live_runs, owner_liveness

    root = _never_staged(tmp_path)
    rdir = record_dir(root, FE)
    (rdir / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "session_id": "fe7a1a9f-0000-4000-8000-000000000009"}), encoding="utf-8"
    )
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [FE_PATH]}]}), encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda _root, _rid: False)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: owner == "live")
    monkeypatch.setattr(live_runs, "_owner_inputs", lambda *a, **k: ([], None))
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **k: owner_liveness.OwnerVerdict(owner, "test"))
    return root


def test_a_staged_fireless_owner_dead_run_is_settled_abandoned_and_its_path_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _staged_fireless(tmp_path, monkeypatch, "dead")

    out = _call(root, run_id=FE, path=FE_PATH, reason="dead staged run")

    assert out["ok"] is True and out["released"] is True and out["path"] == FE_PATH
    marker = json.loads((record_dir(root, FE) / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "abandoned"
    assert marker["released_paths"][FE_PATH]["reason"] == "dead staged run"


def test_a_staged_run_with_a_live_owner_is_still_refused_and_unmarked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _staged_fireless(tmp_path, monkeypatch, "live")

    out = _call(root, run_id=FE, path=FE_PATH, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert not (record_dir(root, FE) / "halted.json").exists()


def _a8a776(tmp_path: Path, *, age_s: float, started_at: "str | None" = "2026-12-15T15:19:00Z", session_id: "str | None" = None):
    """The a8a776 shape with no stubbed liveness: run-stage staged, started_at set, no fire, pid or marker.
    `age_s` is the stage file's age; `started_at` the stage's own stamp (None omits it)."""
    import os
    import time

    root = _never_staged(tmp_path)
    rdir = record_dir(root, FE)
    stage = rdir / "run-stage.json"
    body = {"stage": "staged", **({"started_at": started_at} if started_at else {}), **({"session_id": session_id} if session_id else {})}
    stage.write_text(json.dumps(body), encoding="utf-8")
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [FE_PATH]}]}), encoding="utf-8")
    old = time.time() - age_s
    os.utime(stage, (old, old))
    return root


def test_a_staged_markerless_run_with_no_owner_signal_is_settled_abandoned_and_released(tmp_path: Path) -> None:
    root = _a8a776(tmp_path, age_s=2 * 24 * 3600)

    out = _call(root, run_id=FE, path=FE_PATH, reason="stale staged run")

    assert out["ok"] is True and out["released"] is True
    marker = json.loads((record_dir(root, FE) / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "abandoned"
    assert marker["released_paths"][FE_PATH]["reason"] == "stale staged run"


@pytest.mark.parametrize("session_id", [None, "11111111-2222-4333-8444-555555555555"])
def test_a_staged_run_with_an_old_started_at_is_settled_though_its_stage_file_is_fresh(tmp_path: Path, session_id) -> None:
    root = _a8a776(tmp_path, age_s=0, session_id=session_id)

    out = _call(root, run_id=FE, path=FE_PATH, reason="old stamp")

    assert out["ok"] is True and out["released"] is True
    marker = json.loads((record_dir(root, FE) / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == "abandoned" and marker["released_paths"][FE_PATH]["reason"] == "old stamp"


@pytest.mark.parametrize("stamped", [False, True])
def test_a_freshly_staged_markerless_run_is_still_refused_and_unmarked(tmp_path: Path, stamped: bool) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    root = _a8a776(tmp_path, age_s=0, started_at=now if stamped else None)

    out = _call(root, run_id=FE, path=FE_PATH, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert not (record_dir(root, FE) / "halted.json").exists()


def test_a_stale_staged_run_with_a_live_token_is_still_refused_and_unmarked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    root = _a8a776(tmp_path, age_s=2 * 24 * 3600)
    monkeypatch.setattr(run_token, "is_live", lambda _root, _rid: True)

    out = _call(root, run_id=FE, path=FE_PATH, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert not (record_dir(root, FE) / "halted.json").exists()


@pytest.mark.parametrize("status,settles", [("halted", False), (None, True)])
def test_only_a_release_that_settles_a_stopped_run_commits_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: "str | None", settles: bool
) -> None:
    from coordinator_core.ops.dispatch_emit import run_record_set

    root = _repo(tmp_path, manifest={"rows": [{"id": "C1", "writes": [HELD, OTHER]}]})
    if status is None:
        rdir = record_dir(root, RUN)
        (rdir / "halted.json").unlink()
        (rdir / "run-stage.json").write_text(
            json.dumps({"stage": "staged", "started_at": "2020-01-01T00:00:00Z"}), encoding="utf-8"
        )
    calls = []
    landed = {"sha": "abc", "paths": []}
    monkeypatch.setattr(run_record_set, "commit_run_record", lambda *a: calls.append(a[2]) or landed)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True, out
    assert out.get("record_commit") == (landed if settles else None)
    assert calls == ([RUN] if settles else [])
