"""A run whose every leg died on the usage limit is released by the engine and resumed by a default-args refire."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.agent_pipe import bridge
from coordinator_core.ask_spool import drain, notice, record as spool
from coordinator_core.ops.dispatch_emit import (
    ask_compose, halt_pauses, halted_run, op, pending_oracle, run_token, stage_wait, unlanded_ask,
)
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_RUNNING, parent_record_rel, status_rel
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.ops.dispatch_emit.tests.test_recovery_admission import (
    FAILURES, _event, _run_fixture_command, _wait_for_observations,
)
from coordinator_core.ops.workflow_fire import fire

REL = "state/sizings/2026-10-29-usage-limit-e2e.yaml"
SCRIPT = "scratch/warp/run.workflow.mjs"
RUN = "warp-2026-10-29-usage-limit-e2e-20261029T000000-aaaaaa"
SESSION = "11111111-2222-3333-4444-555555555555"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
FIXTURE = json.loads(
    (Path(__file__).parents[2] / ".." / "workflow_watch" / "tests" / "fixtures" / "usage_limit_hit.json")
    .resolve().read_text(encoding="utf-8")
)
PAST_RESET = 1000000000


def _limit_turn() -> str:
    fixture = json.loads(json.dumps(FIXTURE))
    fixture["quotaLimits"]["resetsAt"] = PAST_RESET
    return json.dumps({
        "type": "assistant",
        "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your session limit"}]},
        "isApiErrorMessage": True,
        **fixture,
    })


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / "state" / "sizings").mkdir(parents=True)
    managed, legacy = tmp_path / "managed", tmp_path / "legacy"
    managed.mkdir()
    legacy.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-usage-e2e-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-29", "mode": "pm"}},
    }
    (root / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(root, RUN)
    rl.bind(root, RUN, REL, ask_text="the ask")
    run_token.mint(root, RUN, SCRIPT, session_id=SESSION, sizing_rel=REL)
    warp_live.record_submission(
        root, RUN, session_id=SESSION, transcript_path=None, script_path=SCRIPT, sizing_rel=REL
    )
    wf = tmp_path / "wf" / "run1"
    wf.mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_run_transcript_dir", lambda *a, **k: str(wf))
    spawned = []
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, i: spawned.append(i))
    legs = [("a1", "leg-one"), ("a2", "leg-two")]
    (wf / "journal.jsonl").write_text(
        "".join(json.dumps({"type": "started", "agentId": a, "label": lbl}) + "\n" for a, lbl in legs),
        encoding="utf-8",
    )
    for agent_id, _ in legs:
        (wf / f"agent-{agent_id}.jsonl").write_text(_limit_turn() + "\n", encoding="utf-8")
    return root


def test_default_args_refire_after_the_engine_halt_resumes_the_same_run(repo):
    assert warp_live.live_run_for_sizing(repo, REL, session_id=SESSION) is None
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    assert reply["run_id"] == RUN
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker["halted"] == "usage_limit" and marker["status"] == "resumed"


def test_the_engine_writes_the_halt_with_no_agent_leg_and_releases_the_claim(repo):
    assert warp_live.live_run_for_sizing(repo, REL, session_id=SESSION) is None
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker["status"] == "halted" and marker["halted"] == "usage_limit"
    assert not (record_dir(repo, RUN) / "halt-commit.json").exists()


def _reserve(repo):
    path = repo / REL
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    parent = "warp-2026-10-29-usage-limit-parent-20261029T000000-cccccc"
    doc["em_analysis"] = {"ask_parent": f"{parent} {RUN}"}
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    (repo / parent_record_rel(parent)).parent.mkdir(parents=True)
    (repo / parent_record_rel(parent)).write_text("{}\n", encoding="utf-8")
    (repo / status_rel(RUN)).parent.mkdir(parents=True, exist_ok=True)
    (repo / status_rel(RUN)).write_text(json.dumps({"run_id": RUN, "status": STATUS_RUNNING}), encoding="utf-8")


def test_reserved_run_site_admits_the_refire_once_released(repo):
    _reserve(repo)
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL, "reserved_run_id": RUN}, repo_root=repo)
    assert reply["run_id"] == RUN


def test_reserved_run_site_still_refuses_while_a_leg_is_not_on_the_limit(repo):
    _reserve(repo)
    wf = next(Path(repo).parent.glob("wf/run1"))
    for name in ("agent-a1.jsonl", "agent-a2.jsonl"):
        (wf / name).write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="already working"):
        op._dispatch_emit({"ask": True, "sizing_path": REL, "reserved_run_id": RUN}, repo_root=repo)
    # `op._record_failed_emit` records a refused announced emit as a `run_failed` halt.
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker["halted"] == "run_failed" and marker["status"] == "halted"
    assert "already working" in marker["reason"]


def test_quota_only_warm_recovery_needs_driver_release_and_correlated_clearance(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_split_tree

    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda *args: False)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="delivered"))
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda *args: None)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "runtime-settings"))
    unlanded_ask.reset()
    fire_id = "c" * 32
    rd = record_dir(repo, RUN)
    (rd / "run-stage.json").write_text(json.dumps({
        "stage": "minted", "fire_id": fire_id, "submitter_session_id": SESSION,
    }), encoding="utf-8")
    journal = repo.parent / "wf/run1/journal.jsonl"
    journal.unlink()
    assert not (rd / "halted.json").exists()
    registry = fire._registry_dir(str(repo))
    registry.mkdir(parents=True, exist_ok=True)
    receipt = fire._record_path(registry, fire_id)
    log = registry / "first.log"
    row = {"fire_id": fire_id, "run_id": RUN, "repo_root": str(repo), "state": "running",
           "pid": 23117, "execution_started": True, "log_path": str(log)}
    stage = {"live": True}
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: stage["live"])
    monkeypatch.setattr(fire, "_driver_live", lambda record: stage["live"])
    legacy = repo / ".coordinator-local/refire-budget" / f"{Path(REL).stem}.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"count": FAILURES}), encoding="utf-8")
    now = 1800000000.0
    unlanded_ask.tick(repo, now - 120)
    assert not spool.list_pending(str(repo))
    fire._write_record(receipt, row)

    def result(path, status, refusal, **fields):
        envelope = {"type": "result", "is_error": status == "rejected",
                    "apiErrorStatus": 429 if status == "rejected" else 200,
                    "quotaLimits": {"status": status, "scopeId": "account-weekly", "refusalId": refusal,
                                    "repoRoot": str(repo), "fireId": fire_id, "eventId": "clear-1", **fields}}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(envelope) + "\n")

    result(log, "rejected", "refusal-1", resetsAt=PAST_RESET)

    unlanded_ask.tick(repo, now)
    (pause,) = halt_pauses.paused_runs(repo)["pauses"]
    assert pause["run_id"] == RUN and pause["cause"] == "driver release unverified"
    assert pause["owner"] == f"workflow-fire {fire_id}" and Path(pause["evidence"]) == receipt
    assert fire._read_record(receipt)["quota_limit"]["scope"] == "account-weekly"
    assert not spool.list_pending(str(repo))
    (delivered,) = notice.consume_notices(str(repo), SESSION)
    assert delivered["run_id"] == RUN and delivered["halted"] == "unlanded_ask_pause"
    assert "waiting on driver release unverified" in delivered["reason"]

    stage["live"] = False
    result(log, "allowed", "other-refusal")
    result(log, "allowed", "refusal-1", repoRoot=str(repo.parent / "other-repo"))
    result(log, "allowed", "refusal-1", fireId="d" * 32)
    result(log, "allowed", "refusal-1", scopeId="other-scope")
    unlanded_ask.tick(repo, now + 120)
    (pause,) = halt_pauses.paused_runs(repo)["pauses"]
    assert pause["cause"] == "quota clearance unverified" and not spool.list_pending(str(repo))
    assert "quota_clear" not in fire._read_record(receipt)
    (delivered,) = notice.consume_notices(str(repo), SESSION)
    assert delivered["run_id"] == RUN and "waiting on quota clearance unverified" in delivered["reason"]

    second_run, second_fire = "ask-20261029T000000-bbbbbb", "e" * 32
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage, stamp_run_fire

    stamp_run_stage(repo, second_run, "minted")
    assert stamp_run_fire(repo, second_run, second_fire)
    second_log = registry / "second.log"
    second_receipt = fire._record_path(registry, second_fire)
    result(second_log, "rejected", "refusal-2", fireId=second_fire)
    result(second_log, "allowed", "refusal-1", fireId=second_fire)
    fire._write_record(second_receipt, {**row, "fire_id": second_fire, "run_id": second_run,
                                      "log_path": str(second_log), "state": "exited", "exit_code": 1,
                                      "log_size_bytes": second_log.stat().st_size})
    result(log, "allowed", "refusal-1")
    publish = pending_oracle.spool_refire
    observed = []

    def observe_publication(*args, **kwargs):
        written = publish(*args, **kwargs)
        observed.append(halt_pauses.paused_runs(repo)["pauses"])
        return written

    monkeypatch.setattr(pending_oracle, "spool_refire", observe_publication)
    assert [a["action"] for a in unlanded_ask.tick(repo, now + 240)] == ["resume"]
    assert observed == [[]]
    (spool_id,) = spool.list_pending(str(repo))
    header, payload = spool.read_entry(spool.entry_path(str(repo), spool_id))
    assert json.loads(payload)["tool_input"]["args"]["resume_run_id"] == RUN
    witness = {"kind": "quota_clear", "ref": fire_id, "id": "clear-1",
               "scope": "account-weekly", "refusal_id": "refusal-1"}
    assert header["recovery_event"] == _event(repo, "dlv-usage-e2e-abc123", witness)
    assert halt_pauses.quota_wait(repo, second_run, second_fire).cause == "quota clearance unverified"
    assert not halt_pauses.paused_runs(repo)["pauses"]
    assert any(delivered["run_id"] == RUN and "the engine queued a re-dispatch" in delivered["reason"]
               for delivered in notice.consume_notices(str(repo), SESSION))
    assert spool.claim(str(repo), spool_id)
    minted = spool.mark_minted(str(repo), spool_id)
    successor = "ask-20261029T000000-dddddd"
    script = repo / RUN_DIR_ROOT / f"{successor}.workflow.mjs"
    script.touch()
    header, raw = spool.read_entry(minted)
    drain._rewrite(minted, {**header, "run_id": successor, "minted_here": True}, raw)
    launches = []

    def launch(root, run_id):
        assert root == repo and run_id == successor
        launches.append(run_id)
        return {"fire_id": "successor-fire", "state": "running", "execution_started": True}

    ready = repo / "provider-ready"
    assert stage_wait.park(repo, RUN, [{"kind": "file_state", "ref": ready.name}], [], sizing_rel=REL)
    drain._fire_minted(str(repo), launch, Path(minted).stat().st_mtime)
    held, _ = spool.read_entry(minted)
    assert launches == [] and not held.get("fired")
    assert "witness no longer verifies" in held["recovery_wait"]["cause"]
    ready.touch()
    drain._fire_minted(str(repo), launch, held["next_attempt_at"] + 1)
    assert json.loads((record_dir(repo, successor) / "recovery-launch.jsonl").read_text())["recovery_event"] == header["recovery_event"]
    result(log, "allowed", "refusal-1", eventId="late-clear")
    result(log, "rejected", "refusal-1")
    unlanded_ask.reset()
    assert unlanded_ask.tick(repo, now + 7200) == []
    drain._fire_minted(str(repo), launch, Path(minted).stat().st_mtime)
    assert launches == [successor] and not spool.list_pending(str(repo))
    assert fire.fire_status(fire_id, str(repo))["quota_clear"]["id"] == "clear-1"


@pytest.mark.skipif(os.environ.get("AGENT_KLABAUTER_VERIFY_INSTALLED_RECOVERY") != "1",
                    reason="requires an authorized installed quota fixture")
def test_installed_quota_recovery(monkeypatch):
    descriptor = os.environ.get("AGENT_KLABAUTER_INSTALLED_QUOTA_FIXTURE")
    assert descriptor, "Set AGENT_KLABAUTER_INSTALLED_QUOTA_FIXTURE to the authorized quota fixture descriptor"
    fixture = json.loads(Path(descriptor).read_text(encoding="utf-8"))
    assert fixture["disposable"] is True
    repo = Path(fixture["repo"]).resolve(strict=True)
    settings = Path(fixture["settings_home"]).resolve(strict=True)
    default_settings = Path(os.environ.get("COORDINATOR_SETTINGS_HOME", Path.home() / ".coordinator-claude-settings"))
    assert settings != default_settings.resolve() and settings != repo
    assert (repo / ".git").exists() and not (repo / "coordinator_core").exists()
    delivery, run_id = fixture["delivery_id"], fixture["waiter"]
    assert delivery and run_id
    observations = Path(fixture["observations"]).resolve()
    timeout = float(fixture.get("timeout_s", 60))
    commands = {phase: fixture[f"{phase}_argv"] for phase in ("refuse", "release", "clear", "restart")}
    assert timeout > 0 and all(
        isinstance(argv, list) and argv and all(isinstance(arg, str) and arg for arg in argv)
        for argv in commands.values()
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))

    def observe(phase):
        sample = _wait_for_observations(observations, phase, timeout)
        assert Path(sample["repo"]).resolve() == repo and sample["delivery_id"] == delivery
        assert Path(sample["settings_home"]).resolve() == settings
        assert all(sample[field] for field in ("engine_head", "source_stamp", "engine_boot_ns", "idle_tick_id"))
        print(json.dumps({"phase": phase, "argv": commands.get(phase), **sample}, sort_keys=True))
        return sample

    def same_fire(sample):
        path = Path(sample["original_fire_receipt"]).resolve(strict=True)
        registry = fire._registry_dir(str(repo)).resolve(strict=True)
        assert path.parent == registry and path.parent != fire._registry_dir(str(Path(__file__).resolve().parents[4]))
        row = json.loads(path.read_text(encoding="utf-8"))
        assert row["run_id"] == run_id and Path(row["repo_root"]).resolve() == repo
        assert path == fire._record_path(registry, row["fire_id"])
        return row

    def zero(sample):
        assert sample["queue_receipts"] == sample["drain_receipts"] == sample["driver_receipts"] == []

    _run_fixture_command(commands["refuse"], repo, timeout)
    refused = observe("refuse")
    zero(refused)
    original = same_fire(refused)
    fire_id = original["fire_id"]
    refusal = original["quota_limit"]
    assert refusal["status"] == "rejected" and refusal["scope"] and refusal["id"] and refusal["provider"]
    assert refusal["fire_id"] == fire_id and Path(refusal["repo_root"]).resolve() == repo
    assert "quota_clear" not in original
    assert not Path(refused["journal_path"]).exists()
    assert halt_pauses.quota_wait(repo, run_id, fire_id).cause == "driver release unverified"

    _run_fixture_command(commands["release"], repo, timeout)
    released = observe("release")
    zero(released)
    row = same_fire(released)
    assert row["fire_id"] == fire_id and row["quota_limit"] == refusal and "quota_clear" not in row
    assert halt_pauses.quota_wait(repo, run_id, fire_id).cause == "quota clearance unverified"

    _run_fixture_command(commands["clear"], repo, timeout)
    cleared = observe("clear")
    row = same_fire(cleared)
    assert row["fire_id"] == fire_id and row["quota_limit"] == refusal
    clear = row["quota_clear"]
    assert clear["status"] == "cleared" and clear["refusal_id"] == refusal["id"] and clear["id"]
    assert all(clear[field] == refusal[field] for field in ("scope", "provider", "fire_id", "repo_root"))
    event = _event(repo, delivery, halt_pauses.quota_wait(repo, run_id, fire_id).witness)

    def matched(sample):
        (queue_path,) = sample["queue_receipts"]
        (drain_path,) = sample["drain_receipts"]
        (launch_path,) = sample["driver_receipts"]
        drain_path = Path(drain_path).resolve(strict=True)
        queue_path = Path(queue_path).resolve()
        launch_path = Path(launch_path).resolve(strict=True)
        spool_root = Path(spool.spool_dir(str(repo))).resolve(strict=True)
        assert queue_path.parent == drain_path.parent == spool_root
        assert queue_path.stem == drain_path.stem and drain_path.suffix == spool.MINTED_SUFFIX
        assert launch_path.is_relative_to(record_dir(repo, run_id).resolve().parent)
        header, _ = spool.read_entry(str(drain_path))
        launch = json.loads(launch_path.read_text(encoding="utf-8"))
        assert header["recovery_event"] == launch["recovery_event"] == event
        assert header["fired"] == launch["fire_id"] and launch["fire_id"] != fire_id
        return queue_path, drain_path, launch_path, launch["fire_id"]

    expected = matched(cleared)
    repeated = observe("repeated")
    assert matched(repeated) == expected
    _run_fixture_command(commands["restart"], repo, timeout)
    restarted = observe("restart")
    assert matched(restarted) == expected and same_fire(restarted)["quota_clear"] == clear
    before_restart = (refused, released, cleared, repeated)
    assert len({sample["idle_tick_id"] for sample in before_restart}) == len(before_restart)
    assert all(sample["engine_boot_ns"] == cleared["engine_boot_ns"] for sample in before_restart)
    assert restarted["engine_boot_ns"] != cleared["engine_boot_ns"]
    assert len({(sample["engine_head"], sample["source_stamp"]) for sample in (*before_restart, restarted)}) == 1
