"""Recovery admission at the queue boundary and on an authorized installed server."""

from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from coordinator_core.ask_spool import drain, record as spool
from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.win_portability import no_console_creationflags

WAITER = "ask-20261203T000000-aaaaaa"
PREDECESSOR = "ask-20261203T000000-bbbbbb"
SIZING = "state/sizings/recovery.yaml"
DELIVERY = "dlv-recovery-fixture-aaaaaa"
FAILURES = 4


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _seed_wait(repo: Path, waiter: str, predecessor: str, sizing: str) -> None:
    _write_json(repo / ".coordinator-local/refire-budget" / f"{Path(sizing).stem}.json", {"count": FAILURES})
    wait = stage_wait.park(repo, waiter, [{"kind": "run_landed", "ref": predecessor}], [], sizing_rel=sizing)
    assert wait and not wait["started"]


def _landed_witness(repo: Path, predecessor: str) -> dict:
    verdict = blocker_check.evaluate(repo, {"kind": "run_landed", "ref": predecessor})
    assert verdict.cleared, f"Missing predecessor landing witness for {predecessor}"
    return {"kind": "run_landed", "ref": predecessor, "sha": verdict.payload["sha"]}


def _event(repo: Path, delivery: str, witness: dict) -> dict:
    return {"repo": str(repo.resolve()), "delivery_id": delivery, "clearing_witness": witness}


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    settings.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    repo = tmp_path / "consumer"
    write_checkout_head(repo)
    (repo / SIZING).parent.mkdir(parents=True)
    (repo / SIZING).write_text(f"deliverable_id: {DELIVERY}\n", encoding="utf-8")
    _seed_wait(repo, WAITER, PREDECESSOR, SIZING)
    assert not spool.list_pending(str(repo))
    return repo


def test_one_held_entry_for_a_witnessed_clear_after_four_failures(consumer):
    marker = record_dir(consumer, PREDECESSOR) / "halted.json"
    unverified = _event(consumer, DELIVERY, {"kind": "run_landed", "ref": PREDECESSOR, "sha": "a" * 40})
    assert not pending_oracle.spool_refire(
        consumer, WAITER, SIZING, 5, source="stage-wait", prior=FAILURES,
        queued=True, recovery_event=unverified,
    )
    assert not spool.list_pending(str(consumer))
    _write_json(marker, {"status": "landed", "sha": "b" * 40})
    assert not pending_oracle.spool_refire(
        consumer, WAITER, SIZING, 5, source="stage-wait", prior=FAILURES,
        queued=True, recovery_event=unverified,
    )
    assert not spool.list_pending(str(consumer))

    event = _event(consumer, DELIVERY, _landed_witness(consumer, PREDECESSOR))
    race = Barrier(2, timeout=2)

    def publish(source, alias, attempt):
        race.wait()
        return pending_oracle.spool_refire(
            consumer, alias, SIZING, attempt, source=source, prior=FAILURES,
            queued=True, recovery_event=event,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        calls = [
            executor.submit(publish, "stage-wait", WAITER, 5),
            executor.submit(publish, "unlanded-ask", "ask-20261203T000000-cccccc", 6),
        ]
    assert sorted(call.result() for call in calls) == [False, True]
    (spool_id,) = spool.list_pending(str(consumer))
    header, payload = spool.read_entry(spool.entry_path(str(consumer), spool_id))
    assert header["queued"] and header["recovery_event"] == event
    assert Path(json.loads(payload)["tool_input"]["args"]["repo"]).resolve() == consumer.resolve()

    assert not pending_oracle.spool_refire(
        consumer, WAITER, SIZING, 7, source="pending-oracle", prior=FAILURES,
        queued=True, recovery_event=event,
    )
    assert spool.list_pending(str(consumer)) == [spool_id]


def test_landing_upgrades_the_proof_without_opening_a_second_episode(consumer):
    marker = record_dir(consumer, PREDECESSOR) / "halted.json"
    _write_json(marker, {"status": "halted"})
    ended = _event(consumer, DELIVERY, {"kind": "run_ended", "ref": PREDECESSOR})
    episode = pending_oracle.recovery_identity(consumer, PREDECESSOR, SIZING, ended)
    assert episode is not None
    assert pending_oracle.spool_refire(
        consumer, PREDECESSOR, SIZING, 5, source="unlanded-ask", prior=FAILURES, queued=True,
        recovery_event=ended,
    )
    (spool_id,) = spool.list_pending(str(consumer))

    _write_json(marker, {"status": "landed", "sha": "b" * 40})
    landed = _event(consumer, DELIVERY, _landed_witness(consumer, PREDECESSOR))
    assert pending_oracle.recovery_identity(consumer, PREDECESSOR, SIZING, landed) == episode
    assert not pending_oracle.spool_refire(
        consumer, PREDECESSOR, SIZING, 6, source="stage-wait", prior=FAILURES, queued=True,
        recovery_event=landed,
    )
    assert spool.list_pending(str(consumer)) == [spool_id]


def test_recovery_rechecks_all_blockers_after_persisting_the_launch_claim(consumer, monkeypatch):
    ready_file = consumer / "producer.ready"
    ready_file.touch()
    blockers = [
        {"kind": "run_landed", "ref": PREDECESSOR},
        {"kind": "file_state", "ref": ready_file.name},
    ]
    wait = stage_wait.park(consumer, WAITER, blockers, [], sizing_rel=SIZING)
    assert wait is not None
    _write_json(record_dir(consumer, PREDECESSOR) / "halted.json", {"status": "landed", "sha": "b" * 40})
    witness = stage_wait.recovery_witness(consumer, WAITER, stage_wait.recovery_blockers(wait))
    assert witness is not None
    event = _event(consumer, DELIVERY, witness)
    assert pending_oracle.spool_refire(
        consumer, WAITER, SIZING, 5, source="stage-wait", prior=FAILURES, queued=True,
        recovery_event=event,
    )
    (spool_id,) = spool.list_pending(str(consumer))
    assert spool.claim(str(consumer), spool_id)
    minted = spool.mark_minted(str(consumer), spool_id)
    header, payload = spool.read_entry(minted)
    successor = "ask-20261203T000000-dddddd"
    script = consumer / RUN_DIR_ROOT / f"{successor}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.touch()
    receipt = record_dir(consumer, successor) / "recovery-launch.jsonl"
    rewrite = drain._rewrite
    rewrite(minted, {**header, "run_id": successor}, payload)
    persisted_claims = []

    def obstruct_after_claim(path, current, payload_bytes):
        rewrite(path, current, payload_bytes)
        if current.get("recovery_launch_claim") and not persisted_claims:
            persisted_claims.append(spool.read_entry(path)[0]["recovery_launch_claim"])
            ready_file.unlink()

    launches = []

    def fire(repo, run_id):
        assert repo == consumer and run_id == successor
        assert not receipt.exists()
        launches.append(run_id)
        return {"fire_id": "successor-fire", "state": "running", "execution_started": True}

    monkeypatch.setattr(drain, "_rewrite", obstruct_after_claim)
    now = time.time()
    drain._fire_recovery(consumer, spool_id, minted, fire, now)
    assert persisted_claims and launches == []
    assert not receipt.exists()
    held, _ = spool.read_entry(minted)
    assert held.get("recovery_wait") and not held.get("fired")

    ready_file.touch()
    drain._fire_recovery(consumer, spool_id, minted, fire, held["next_attempt_at"] + 1)
    acknowledged, _ = spool.read_entry(minted)
    launch = json.loads(receipt.read_text(encoding="utf-8"))
    assert launches == [successor]
    assert acknowledged["fired"] == launch["fire_id"] == "successor-fire"
    assert launch["recovery_event"] == event


def _wait_for_observations(path: Path, phase: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            observation = json.loads(path.read_text(encoding="utf-8")).get(phase)
            if observation is not None:
                return observation
        time.sleep(0.25)
    pytest.fail(f"Missing installed collector phase {phase!r} in {path}")


def _run_fixture_command(argv: list[str], repo: Path, timeout: float) -> None:
    assert isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv)
    subprocess.run(argv, cwd=repo, check=True, timeout=timeout, creationflags=no_console_creationflags())


@pytest.mark.skipif(os.environ.get("AGENT_KLABAUTER_VERIFY_INSTALLED_RECOVERY") != "1", reason="requires an authorized installed fixture")
def test_installed_warm_recovery(monkeypatch):
    """Use the operator-provisioned consumer and its existing warm profiling collector."""
    fixture_path = os.environ.get("AGENT_KLABAUTER_INSTALLED_RECOVERY_FIXTURE")
    assert fixture_path, "Set AGENT_KLABAUTER_INSTALLED_RECOVERY_FIXTURE to the authorized disposable fixture descriptor"
    fixture = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    assert fixture["disposable"] is True
    repo = Path(fixture["repo"]).resolve(strict=True)
    settings = Path(fixture["settings_home"]).resolve(strict=True)
    default_settings = Path(os.environ.get("COORDINATOR_SETTINGS_HOME", Path.home() / ".coordinator-claude-settings"))
    assert settings != default_settings.resolve() and repo != settings
    assert (repo / ".git").exists() and not (repo / "coordinator_core").exists()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.chdir(repo)
    waiter, predecessor = fixture["waiter"], fixture["predecessor"]
    sizing, delivery = fixture["sizing"], fixture["delivery_id"]
    assert (repo / sizing).resolve(strict=True).is_relative_to(repo)
    assert not blocker_check.evaluate(repo, {"kind": "run_landed", "ref": predecessor}).cleared
    assert stage_wait.read(repo, waiter) is None
    _seed_wait(repo, waiter, predecessor, sizing)

    observations = Path(fixture["observations"]).resolve()
    timeout = float(fixture.get("timeout_s", 60))
    assert timeout > 0

    def observe(phase):
        sample = _wait_for_observations(observations, phase, timeout)
        assert Path(sample["repo"]).resolve() == repo and sample["delivery_id"] == delivery
        assert Path(sample["settings_home"]).resolve() == settings
        assert sample["engine_head"] and sample["source_stamp"] and sample["engine_boot_ns"]
        assert sample["idle_tick_id"]
        metrics = sample["metrics"]
        for field in ("warm_ingress_ms", "tick_drain_process_ms", "worst_child_ms", "spawn_count", "changed_runtime_lines"):
            assert type(metrics[field]) in (float, int) and metrics[field] >= 0
        counts = {field: len(sample[field]) for field in ("drain_receipts", "driver_receipts")}
        print(json.dumps({**sample, "phase": phase, "collector": str(observations), "counts": counts}, sort_keys=True))
        return sample

    blocked = observe("blocked")
    assert blocked["drain_receipts"] == blocked["driver_receipts"] == []
    assert stage_wait.read(repo, waiter)["started"] is False
    _run_fixture_command(fixture["land_predecessor_argv"], repo, timeout)
    witness = _landed_witness(repo, predecessor)
    event = _event(repo, delivery, witness)
    print(json.dumps({"predecessor_landing": witness, "marker": str(record_dir(repo, predecessor) / "halted.json")}))

    def receipts(sample, field, root):
        (receipt_path,) = sample[field]
        path = Path(receipt_path).resolve(strict=True)
        assert path.is_relative_to(root)
        if field == "drain_receipts":
            header, _ = spool.read_entry(str(path))
            assert path.suffix == spool.MINTED_SUFFIX and header["recovery_event"] == event
            assert isinstance(header["fired"], str) and header["fired"]
            fire_id = header["fired"]
        else:
            launches = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            (launch,) = [
                row for row in launches if (row.get("recovery_event") or {}).get("delivery_id") == delivery
            ]
            assert launch["recovery_event"] == event and launch["fire_id"]
            assert launch["script_path"] and launch["launched_at"]
            fire_id = launch["fire_id"]
        return path, fire_id

    def matched(sample):
        drain_path, drained_fire = receipts(sample, "drain_receipts", Path(spool.spool_dir(str(repo))).resolve())
        driver_path, launched_fire = receipts(sample, "driver_receipts", record_dir(repo, waiter).resolve().parent)
        assert drained_fire == launched_fire
        return drain_path, driver_path, launched_fire

    cleared = observe("cleared")
    assert cleared["engine_boot_ns"] == blocked["engine_boot_ns"]
    expected = matched(cleared)
    repeated = observe("repeated")
    assert repeated["engine_boot_ns"] == cleared["engine_boot_ns"] and matched(repeated) == expected
    _run_fixture_command(fixture["restart_argv"], repo, timeout)
    restarted = observe("restarted")
    assert restarted["engine_boot_ns"] != cleared["engine_boot_ns"] and matched(restarted) == expected
    assert len({sample["idle_tick_id"] for sample in (blocked, cleared, repeated)}) == 3
    assert len({(sample["engine_head"], sample["source_stamp"]) for sample in (blocked, cleared, repeated, restarted)}) == 1
