"""open_runs_for_session: a session's fires whose run is neither landed nor halted."""
import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import adopt_run_stage_at, record_dir, write_run_stage, write_run_stage_at
from coordinator_core.ops.workflow_fire import fire, fire_owner_index
from coordinator_core.ops.workflow_fire.session_runs import SessionRun, open_runs_for_session, session_run_status

SESSION = "sess-mine"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    return reg


def put(registry, fire_id, **extra):
    record = {"fire_id": fire_id, "state": "running", "caller_session_id": SESSION, **extra}
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")
    fire_owner_index.record_owner_entry(registry, record)


def open_ids(tmp_path, session=SESSION):
    return {r["fire_id"]: r for r in open_runs_for_session(tmp_path, session)}


def test_staged_run_is_open(tmp_path, registry):
    put(registry, "f1", run_id="run-a")
    write_run_stage(tmp_path, "run-a", "staged")
    assert open_ids(tmp_path) == {
        "f1": {"fire_id": "f1", "run_id": "run-a", "stage": "staged", "fire_state": "running"}}


def test_landed_and_halted_runs_are_terminal(tmp_path, registry):
    put(registry, "f1", run_id="run-a")
    put(registry, "f2", run_id="run-b")
    write_run_stage(tmp_path, "run-a", "landed")
    write_run_stage(tmp_path, "run-b", "halted")
    assert open_ids(tmp_path) == {}


def test_failed_fire_still_minted_is_not_a_wait(tmp_path, registry):
    put(registry, "f1", run_id="run-a", state="exited", exit_code=1, outcome="failed")
    write_run_stage(tmp_path, "run-a", "minted")
    assert open_ids(tmp_path) == {}


def test_running_fire_still_minted_is_open(tmp_path, registry):
    put(registry, "f1", run_id="run-a", state="running")
    write_run_stage(tmp_path, "run-a", "minted")
    assert open_ids(tmp_path)["f1"]["stage"] == "minted"


def test_headless_fire_with_dead_owner_reads_exited(tmp_path, registry):
    put(registry, "f1", run_id="run-a", state="running", executor="headless", pid=2 ** 30)
    put(registry, "f2", state="running", executor="headless", pid=2 ** 30)
    write_run_stage(tmp_path, "run-a", "staged")
    ids = open_ids(tmp_path)
    assert ids.keys() == {"f1"}
    assert ids["f1"]["fire_state"] == "exited"


def test_absent_stage_is_open_with_none_stage(tmp_path, registry):
    put(registry, "f1", run_id="run-never-staged", state="exited")
    assert open_ids(tmp_path)["f1"]["stage"] is None


def test_other_sessions_record_is_ignored(tmp_path, registry):
    put(registry, "f1", run_id="run-a", caller_session_id="sess-other")
    put(registry, "f2", run_id="run-b", caller_session_id=None)
    write_run_stage(tmp_path, "run-a", "staged")
    write_run_stage(tmp_path, "run-b", "staged")
    assert open_ids(tmp_path) == {}
    assert open_ids(tmp_path, "sess-other").keys() == {"f1"}


def test_no_run_id_is_open_only_while_fire_not_exited(tmp_path, registry):
    put(registry, "f1", state="running")
    put(registry, "f2", state="pending")
    put(registry, "f3", state="exited")
    ids = open_ids(tmp_path)
    assert ids.keys() == {"f1", "f2"}
    assert ids["f1"]["run_id"] is None and ids["f1"]["stage"] is None


def test_unsafe_run_id_reads_as_open(tmp_path, registry):
    put(registry, "f1", run_id="../escape")
    assert open_ids(tmp_path).keys() == {"f1"}


def test_empty_session_id_matches_nothing(tmp_path, registry):
    put(registry, "f1", run_id="run-a", caller_session_id="")
    assert open_runs_for_session(tmp_path, "") == []


def test_missing_registry_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: tmp_path / "absent")
    assert open_runs_for_session(tmp_path, SESSION) == []


@pytest.mark.parametrize("agent_fields", [
    {"label": "review:coordinator:op-relay"},
    {"options": {"label": "review:coordinator:op-relay", "phase": "Review"}},
])
def test_scoped_status_prefers_current_fire_and_retains_failed_exit(tmp_path, registry, agent_fields):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status
    from coordinator_core.ops.workflow_fire.op import _workflow_fire_status

    run = record_dir(tmp_path, "run-a")
    write_run_stage_at(run, "halted", session_id=SESSION)
    journal = registry / "headless" / "current" / "journal.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"type": "agent", **agent_fields}) + "\n")
    scope = {"executor": "headless", "run_id": "run-a", "registration_generation": "current"}
    put(registry, "old", **scope, started_at=1, state="exited", outcome="failed", exit_code=1)
    put(registry, "other-owner", **scope, started_at=4, caller_session_id="other")
    put(registry, "retired", **{**scope, "registration_generation": "retired"}, started_at=5)
    put(registry, "current", **scope, started_at=2)

    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-a", "review", fire_id="current"
    )
    assert scoped_session_run_status(tmp_path, "unrelated", "current", None) is None
    assert session_run_status(tmp_path, SESSION, "run-a", generation="current") == SessionRun(
        "run-a", "review", fire_id="current"
    )
    put(registry, "current", **scope, started_at=2, state="exited", outcome="failed", exit_code=1)
    exited = _workflow_fire_status({"fire_id": "current"}, tmp_path)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-a", exited["state"], exited["outcome"], exited["fire_id"], exited["exit_code"]
    )


def test_scoped_status_reads_only_the_owners_fires_among_unrelated_records(tmp_path, registry, monkeypatch):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    write_run_stage_at(record_dir(tmp_path, "run-a"), "landed", session_id=SESSION)
    scope = {"executor": "headless", "registration_generation": "current"}
    for n in range(200):
        put(registry, f"noise-{n}", **scope, run_id=f"run-noise-{n}", caller_session_id=f"other-{n}", state="exited")
    put(registry, "mine", **scope, run_id="run-a", started_at=1, state="exited", outcome="clean", exit_code=0)

    reads = []
    real = fire._read_record
    monkeypatch.setattr(fire, "_read_record", lambda path: reads.append(path.stem) or real(path))

    assert fire_owner_index.ensure_bootstrapped(registry) or not fire_owner_index.supports_coverage()
    reads.clear()
    bound = scoped_session_run_status(tmp_path, SESSION, "current", None, bound_run_id="run-a", bound_fire_id="mine")
    assert (bound.run_id, bound.fire_id) == ("run-a", "mine")
    assert set(reads) == {"mine"} or not fire_owner_index.supports_coverage()

    reads.clear()
    assert scoped_session_run_status(tmp_path, "quiet-session", "current", None) is None
    assert reads == [] or not fire_owner_index.supports_coverage()


def test_legacy_recovery_requires_original_ownership_after_registration(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    run = record_dir(tmp_path, "run-a")
    write_run_stage_at(run, "halted", session_id=SESSION, now="1970-01-01T00:00:02Z")
    put(registry, "current", executor="headless", run_id="run-a", started_at=5)
    assert scoped_session_run_status(tmp_path, SESSION, "current", 1.5) == SessionRun(
        "run-a", "running", fire_id="current"
    )
    assert scoped_session_run_status(tmp_path, SESSION, "rebound", 2.5) is None


def test_active_canonical_binding_reads_the_keyed_fire(tmp_path, registry, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    run = record_dir(tmp_path, "run-a")
    write_run_stage_at(run, "staged", session_id=SESSION)
    path = run / RUN_STAGE_FILE
    stage = json.loads(path.read_text())
    stage.update(fire_id="current", registration_generation="current", phase="review")
    path.write_text(json.dumps(stage))
    put(registry, "current", executor="headless", run_id="run-a")

    def fail_scan(*args):
        pytest.fail("an active canonical binding must not enumerate fire history")

    monkeypatch.setattr(type(registry), "glob", fail_scan)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None, bound_run_id="run-a") == SessionRun(
        "run-a", "review", fire_id="current"
    )


@pytest.mark.parametrize("hosted_root", [False, True], ids=["direct-admission", "hosted-root"])
def test_recovery_reads_the_owned_admission_without_listing_fire_history(tmp_path, registry, monkeypatch, hosted_root):
    import os
    from time import time

    import psutil

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.workflow_fire.receipt import publish_host_fire, stamp_fire_ownership
    from coordinator_core.ops.workflow_fire.session_runs import _recover_admitted_fire, scoped_session_run_status

    run_id, fire_id, generation = "run-a", "current", "registration"
    script = tmp_path / "defer.workflow.mjs"
    script.with_name(script.name + ".emitted.json").write_text("{}", encoding="utf-8")
    assert stamp_fire_ownership(script, fire_id, "fixture-token")
    token_script = script
    root_binding = {}
    minted = time()
    if hosted_root:
        token_script = tmp_path / f"{run_id}.workflow.mjs"
        root_binding["emitted_root"] = dict(run_id=run_id, caller_session_id=SESSION,
                                            script_path=str(token_script), script_sha256="a" * 64)
    token_home = tmp_path / "tokens"
    monkeypatch.setattr(run_token, "_record_home", lambda _: token_home)
    monkeypatch.setattr(run_token, "legacy_record_dir", lambda _: None)
    token = run_token._record_path(tmp_path, run_id)
    token.parent.mkdir(parents=True)
    token_record = {"run_id": run_id, "session_id": SESSION, "script_path": token_script.name, "minted_at": minted}
    token.write_text(json.dumps(token_record), encoding="utf-8")
    if hosted_root:
        publish_host_fire(tmp_path, root_binding["emitted_root"], fire_id)
    active = dict(executor="headless", run_id=run_id, repo_root=str(tmp_path), script_path=str(script),
                  registration_generation=generation, execution_started=True, pid=os.getpid(),
                  pid_birth=psutil.Process().create_time(), **root_binding)
    put(registry, fire_id, **active)
    for index in range(300):
        put(registry, f"other-{index}", executor="headless", run_id=f"older-{index}", state="exited")
    stage_path = write_run_stage_at(record_dir(tmp_path, run_id), "staged", session_id=SESSION)
    stage = json.loads(stage_path.read_bytes())
    stage_path.write_text(json.dumps({**stage, "fire_id": "prior", "registration_generation": "old"}),
                          encoding="utf-8")

    read = fire._read_record
    inspected = []

    def read_one(path):
        inspected.append(path.name)
        return read(path)

    def no_listing(*args):
        pytest.fail("recovery enumerated receipts or tokens")

    monkeypatch.setattr(fire, "_read_record", read_one)
    monkeypatch.setattr(type(registry), "glob", no_listing)
    monkeypatch.setattr(run_token, "live_records", no_listing)
    assert scoped_session_run_status(tmp_path, SESSION, generation, None, only_run_id=run_id) == SessionRun(
        run_id, "running", fire_id=fire_id
    )
    assert inspected == [f"{fire_id}.json"]
    if hosted_root:
        token.write_text(json.dumps({**token_record, "minted_at": minted + 1}), encoding="utf-8")
        assert _recover_admitted_fire(tmp_path, registry, SESSION, generation, run_id) is None
        token.write_text(json.dumps(token_record), encoding="utf-8")
    other_script = str(tmp_path / "another.workflow.mjs")
    script_mismatch = ({"emitted_root": {**active["emitted_root"], "script_path": other_script}}
                       if hosted_root else {"script_path": other_script})
    for mismatch in ({"caller_session_id": "another-session"}, {"registration_generation": "retired"},
                     {"run_id": "another-run"}, {"repo_root": str(tmp_path / "other")}, script_mismatch):
        put(registry, fire_id, **{**active, **mismatch})
        assert _recover_admitted_fire(tmp_path, registry, SESSION, generation, run_id) is None


@pytest.mark.parametrize("stamp", ["minted", "staged"])
def test_generic_run_stage_shows_latest_workflow_phase(tmp_path, registry, stamp):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire
    from coordinator_core.ops.workflow_fire.session_runs import journal_phase_event, scoped_session_run_status
    from coordinator_core.tui_status.fields import footer

    run_id = "run-a"
    stage = record_dir(tmp_path, run_id)
    write_run_stage_at(stage, stamp, session_id=SESSION)
    assert stamp_run_fire(tmp_path, run_id, "current", "generation")
    scope = {"executor": "headless", "run_id": run_id, "registration_generation": "generation"}
    put(registry, "current", **scope)
    journal = registry / "headless" / "current" / "journal.jsonl"
    journal.parent.mkdir(parents=True)
    baseline = [{"type": "agent", "options": {"label": "scout-haiku:1", "phase": "Scouts"}}]

    def observed(*events):
        journal.write_text("\n".join(map(json.dumps, [*baseline, *events])), encoding="utf-8")
        run = scoped_session_run_status(tmp_path, SESSION, "generation", None, bound_run_id=run_id)
        return footer(run)

    assert observed() == "wf run-a Scouts"
    phase = {"type": "event", "event": "phase", "phase": "Specialists"}
    assert observed(phase) == "wf run-a Specialists"
    assert observed(phase, {**phase, "phase": "\x1b[1mInvalid"}) == "wf run-a Specialists"
    start = {"type": "event", "event": "agent-start", "phase": "plan", "label": "pre-planning:game-dev"}
    assert observed(phase, start) == "wf run-a pre-planning"
    worker = {"type": "agent", "options": {"phase": "Plan", "label": "research-leg:game-dev/G1"}}
    assert journal_phase_event(worker) == "research-leg"
    assert observed(phase, start, worker) == "wf run-a research-leg"
    label_only = {"type": "agent", "options": {"label": "plan-author:1"}}
    assert journal_phase_event(label_only) is None
    assert observed(phase, label_only) == "wf run-a plan-author"
    assert observed(phase, {**start, "label": "arbitrary:private"}) == "wf run-a Specialists"
    put(registry, "current", **scope, state="exited", outcome="failed", exit_code=1)
    assert observed(phase) == "wf run-a failed exit 1"


@pytest.mark.parametrize(('cut', 'expected'), [(-1, 'Verify'), (0, 'Verify'), (1, None)])
def test_journal_phase_at_tail_boundary(registry, cut, expected):
    from coordinator_core.ops.workflow_fire.session_runs import _journal_phase

    journal = registry / 'headless' / 'current' / 'journal.jsonl'
    journal.parent.mkdir(parents=True)
    phase = b'{"type":"event","event":"phase","phase":"Verify"}\n'
    payload_size = 128 * 1024 + cut - len(phase) - len(b'{"payload":""}\n')
    journal.write_bytes(b'{}\n' + phase + b'{"payload":"' + b'x' * payload_size + b'"}\n')

    assert _journal_phase(registry, 'current') == expected


@pytest.mark.parametrize(("payload_size", "reads"), [(32, [4097]), (5000, [4097, 131073])])
def test_journal_phase_starts_with_a_small_tail(registry, monkeypatch, payload_size, reads):
    from contextlib import contextmanager
    from coordinator_core.ops.workflow_fire import session_runs

    journal = registry / "headless" / "current" / "journal.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_bytes(b'{}\n' * 50000 + b'{"type":"event","event":"phase","phase":"Review"}\n'
                        + b'{"payload":"' + b'x' * payload_size + b'"}\n')
    original = type(journal).open
    observed = []

    class ObservedJournal:
        def __init__(self, stream):
            self.seek = stream.seek
            self._read = stream.read

        def read(self, size):
            observed.append(size)
            return self._read(size)

    @contextmanager
    def observe(path, *args, **kwargs):
        with original(path, *args, **kwargs) as stream:
            yield ObservedJournal(stream)

    monkeypatch.setattr(type(journal), "open", observe)
    assert session_runs._journal_phase(registry, "current") == "review"
    assert observed == reads


def test_stale_running_receipt_yields_live_survivor_then_unknown_without_writes(tmp_path, registry, monkeypatch):
    from coordinator_core.ops.workflow_fire import notify
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    scope = {"executor": "headless", "registration_generation": "generation"}
    put(registry, "older", **scope, run_id="run-a", started_at=1, pid=101)
    put(registry, "newer", **scope, run_id="run-b", started_at=2, pid=102)
    files = {path: path.read_bytes() for path in registry.glob("*.json")}
    live_pids = {101}
    monkeypatch.setattr(notify, "_headless_owner_live", lambda record: record.get("pid") in live_pids)

    def read():
        return scoped_session_run_status(tmp_path, SESSION, "generation", None,
                                         bound_run_id="run-b", bound_fire_id="newer")

    assert read() == SessionRun("run-a", "running", fire_id="older")
    live_pids.clear()
    assert read() == SessionRun("run-b", "exited", "failed", "newer")
    assert {path: path.read_bytes() for path in registry.glob("*.json")} == files


def test_status_checks_latest_attempts_until_the_first_live_run(tmp_path, registry, monkeypatch):
    from coordinator_core.ops.workflow_fire import notify
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    scope = {"executor": "headless", "registration_generation": "current"}
    put(registry, "f1", **scope, run_id="run-retried", started_at=1, pid=101)
    put(registry, "f2", **scope, run_id="run-older", started_at=2, pid=102)
    put(registry, "f3", **scope, run_id="run-live", started_at=3, pid=103)
    put(registry, "f4", **scope, run_id="run-retried", started_at=4, pid=104)
    probes = []

    def owner_live(record):
        probes.append(record["fire_id"])
        return record["fire_id"] == "f3"

    monkeypatch.setattr(notify, "_headless_owner_live", owner_live)
    status = scoped_session_run_status(tmp_path, SESSION, "current", None)
    assert status == SessionRun("run-live", "running", fire_id="f3")
    assert probes == ["f4", "f3"]


def test_two_active_fires_then_newer_ends_selects_the_survivor_and_keeps_open_only(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    scope = {"executor": "headless", "registration_generation": "current"}
    put(registry, "f-old", **scope, run_id="run-old", started_at=1)
    put(registry, "f-new", **scope, run_id="run-new", started_at=2)
    for run_id in ("run-old", "run-new"):
        write_run_stage_at(record_dir(tmp_path, run_id), "staged", session_id=SESSION)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-new", "running", fire_id="f-new")

    put(registry, "f-new", **scope, run_id="run-new", started_at=2, state="exited", outcome="clean", exit_code=0)
    write_run_stage_at(record_dir(tmp_path, "run-new"), "landed", session_id=SESSION)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-old", "running", fire_id="f-old")
    assert open_ids(tmp_path).keys() == {"f-old"}

    put(registry, "f-old", **scope, run_id="run-old", started_at=1, state="exited", outcome="clean", exit_code=0)
    write_run_stage_at(record_dir(tmp_path, "run-old"), "landed", session_id=SESSION)
    finished = scoped_session_run_status(tmp_path, SESSION, "current", None)
    assert finished == SessionRun("run-new", "exited", "clean", "f-new", 0)
    assert open_ids(tmp_path) == {}
    assert scoped_session_run_status(tmp_path, SESSION, "retired", None) is None


@pytest.mark.parametrize("outcome", [None, "clean", "failed"])
def test_headless_nonzero_exit_is_failed_from_the_fire_record_alone(tmp_path, registry, outcome):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    scope = {"executor": "headless", "registration_generation": "current"}
    extra = {"outcome": outcome} if outcome else {}
    put(registry, "f1", **scope, run_id="run-a", started_at=1, state="exited", exit_code=1, **extra)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-a", "exited", "failed", "f1", 1)
    put(registry, "f1", **scope, run_id="run-a", started_at=1, state="exited", exit_code=0, outcome="clean")
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-a", "exited", "clean", "f1", 0)


def test_title_distinguishes_a_verified_plan_stop_from_failure(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status
    from coordinator_core.tui_status.fields import footer

    reason = "parked after plan: stop_after=plan"
    receipt = dict(executor="headless", registration_generation="current", run_id="run-a",
                   repo_root=str(tmp_path), state="exited", exit_code=1, outcome="failed")
    marker = record_dir(tmp_path, "run-a") / "halted.json"
    marker.parent.mkdir(parents=True)
    error = f"RuntimeError: engine wake digest halted: {reason}"
    put(registry, "f1", **receipt, error=error)
    assert footer(scoped_session_run_status(tmp_path, SESSION, "current", None)) == "wf run-a failed exit 1"
    marker.write_text(json.dumps(dict(status="halted", halted="parked", reason=reason, waits_on={"stop_after": "plan"})))
    assert footer(scoped_session_run_status(tmp_path, SESSION, "current", None)) == "wf run-a parked exit 1"
    put(registry, "f1", **receipt, error="RuntimeError: private engine cleanup failed")
    assert footer(scoped_session_run_status(tmp_path, SESSION, "current", None)) == "wf run-a failed exit 1"


@pytest.mark.parametrize(("stage", "outcome"), [("staged", None), ("landed", "landed"), ("halted", "halted")])
def test_session_run_status_reads_exact_owner_and_keeps_terminals(tmp_path, monkeypatch, stage, outcome):
    def fail_scan(*args):
        pytest.fail("an exact run lookup must not enumerate fire history")

    monkeypatch.setattr(fire, "_list_records", fail_scan)
    write_run_stage_at(record_dir(tmp_path, "run-a"), "minted", session_id=SESSION)
    write_run_stage_at(record_dir(tmp_path, "run-a"), stage, session_id="later-worker")
    adopt_run_stage_at(record_dir(tmp_path, "run-a"), "replacement-driver")
    assert session_run_status(tmp_path, SESSION, "run-a") == SessionRun("run-a", stage, outcome)
    assert session_run_status(tmp_path, "later-worker", "run-a") is None
    assert session_run_status(tmp_path, "replacement-driver", "run-a") is None
    assert session_run_status(tmp_path, SESSION, "missing") is None
    assert session_run_status(tmp_path, "", "run-a") is None


def _script(tmp_path, receipt=None):
    script = tmp_path / "wf.js"
    script.write_text("//", encoding="utf-8")
    if receipt is not None:
        (tmp_path / "wf.js.emitted.json").write_text(
            receipt if isinstance(receipt, str) else json.dumps(receipt), encoding="utf-8")
    return str(script)


def test_ownership_reads_receipt_keys(tmp_path):
    from coordinator_core.ops.workflow_fire.session_runs import read_run_ownership

    script = _script(tmp_path, {"session_id": "emitter", "sizing_path": "state/sizings/x.yaml",
                                "serves": {"ask_rows": ["R1", "R2"], "pm_turn": 4}})
    assert read_run_ownership(script, "firer") == {
        "emitting_session_id": "emitter", "record_session_id": "firer",
        "sizing_path": "state/sizings/x.yaml", "pm_turn": 4, "ask_rows": ["R1", "R2"],
        "sidecar_found": True}


def test_ownership_receipt_without_session_id_falls_back_to_record(tmp_path):
    from coordinator_core.ops.workflow_fire.session_runs import read_run_ownership

    got = read_run_ownership(_script(tmp_path, {"plans": []}), "firer")
    assert got["emitting_session_id"] == "firer" and got["sidecar_found"] is True
    assert got["sizing_path"] == "unknown" and got["pm_turn"] is None and got["ask_rows"] == []


@pytest.mark.parametrize("receipt", [None, "{not json", "[1]"])
def test_ownership_absent_or_bad_receipt_never_raises(tmp_path, receipt):
    from coordinator_core.ops.workflow_fire.session_runs import read_run_ownership

    got = read_run_ownership(_script(tmp_path, receipt), "firer")
    assert got["sizing_path"] == "unknown" and got["emitting_session_id"] == "firer"
    assert got["sidecar_found"] is False
    assert read_run_ownership(None, "firer")["sidecar_found"] is False
    assert read_run_ownership(str(tmp_path / "missing.js"), "firer")["sidecar_found"] is False


NOW = 1_000_000.0
TAIL = "tail"


def _wf_record(tmp_path, name="t1", *, fired_at=NOW - 3600, journal_age=None, run_id=None, **extra):
    import os

    run_dir = tmp_path / f"run-{name}"
    run_dir.mkdir()
    journal = run_dir / "journal.jsonl"
    journal.write_text(json.dumps({"type": "started", "agentId": "a1", "key": "k1", "label": "exec:x"}) + "\n",
                       encoding="utf-8")
    age = 3600 if journal_age is None else journal_age
    os.utime(journal, (NOW - age, NOW - age))
    return {"run_id": run_id or f"run-{name}", "task_id": name, "transcript_dir": str(run_dir),
            "fired_at": fired_at, "session_id": SESSION, "scriptPath": "s.js", "args": {}, **extra}


def _classify(record, tail=TAIL, records=None, marker=False, horizon=True, now=NOW):
    from coordinator_core.ops.workflow_fire.session_runs import classify_workflow_run

    return classify_workflow_run(record, records if records is not None else [record], tail, "tp", now,
                                 marker_present=marker, horizon=horizon)


def test_classify_stalled_in_flight_and_gone(tmp_path, monkeypatch):
    stalled = _wf_record(tmp_path, "t1")
    live = _wf_record(tmp_path, "t2", journal_age=0)
    assert _classify(stalled) == "stalled"
    assert _classify(live) == "in_flight"
    assert _classify(stalled, tail="No task found with ID: t1") == "abandoned"


def test_classify_finished_paused_and_superseded_are_none(tmp_path):
    rec = _wf_record(tmp_path, "t1")
    done = "<task-id>t1</task-id><status>completed</status>"
    assert _classify(rec, tail=done) is None
    assert _classify(rec, tail="t1 not running, status: paused") is None
    newer = _wf_record(tmp_path, "t2", fired_at=NOW - 60, journal_age=0)
    assert _classify(rec, records=[rec, newer]) is None


def test_classify_marker_keeps_abandoned_only_when_task_gone(tmp_path):
    rec = _wf_record(tmp_path, "t1")
    assert _classify(rec, tail="No task found with ID: t1", marker=True) == "abandoned"
    assert _classify(rec, marker=True) is None


def test_classify_horizon_cuts_off_old_runs_only_when_asked(tmp_path):
    rec = _wf_record(tmp_path, "t1", fired_at=NOW - 48 * 3600, journal_age=48 * 3600)
    assert _classify(rec) is None
    assert _classify(rec, horizon=False) == "stalled"


def test_classify_unusable_records_are_none(tmp_path):
    rec = _wf_record(tmp_path, "t1")
    assert _classify({**rec, "pending": True}) is None
    assert _classify({**rec, "task_id": None}) is None
    assert _classify({}) is None


def test_session_run_new_fields_default_to_none():
    run = SessionRun("r1", "staged")
    assert run.next_action is None and run.freshness is None
    assert SessionRun("r1", "staged", None, "f1", None, "act", "live").freshness == "live"


@pytest.mark.parametrize("record, expected", [
    ({"state": "running"}, None),
    ({"state": "pending"}, None),
    ({"state": "exited", "exit_code": 1}, "failed"),
    ({"state": "exited", "outcome": "failed"}, "failed"),
    ({"state": "exited", "exit_code": 0, "outcome": "clean"}, "clean"),
    ({"state": "exited", "exit_code": None}, "unknown"),
    ({"state": "exited", "exit_code": 0, "outcome": "weird"}, "unknown"),
])
def test_fire_outcome_reads_the_exited_record_only(record, expected):
    from coordinator_core.ops.workflow_fire.session_runs import fire_outcome

    assert fire_outcome(record) == expected


def test_fire_records_by_run_types_two_records_as_ambiguous_and_follows_registry_changes(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import fire_records_by_run

    put(registry, "old", run_id="r1", started_at="2026-01-01T00:00:00+00:00", state="exited", exit_code=1)
    put(registry, "new", run_id="r1", started_at="2026-02-01T00:00:00+00:00")
    put(registry, "other", run_id="r2")
    put(registry, "no-run")
    index = fire_records_by_run(tmp_path)
    assert index["r1"].status == "ambiguous" and index["r1"].record is None
    assert index["r1"].candidates == ("new", "old") and set(index) == {"r1", "r2"}
    assert index["r2"].status == "unique" and index["r2"].record["fire_id"] == "other"
    put(registry, "newer", run_id="r3")
    assert "r3" in fire_records_by_run(tmp_path)


def test_fire_records_by_run_is_empty_outside_a_repo(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire.session_runs import fire_records_by_run

    def no_repo(*a):
        raise RuntimeError("not inside a git repository")

    monkeypatch.setattr(fire, "_registry_dir", no_repo)
    assert fire_records_by_run(tmp_path) == {}


def test_fire_records_by_run_sees_a_replace_that_leaves_the_directory_mtime_unchanged(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import fire_records_by_run

    put(registry, "f1", run_id="r1")
    assert fire_records_by_run(tmp_path)["r1"].record.get("state") != "exited"
    before = registry.stat()
    put(registry, "f1", run_id="r1", state="exited", exit_code=1)
    __import__("os").utime(registry, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert fire_records_by_run(tmp_path)["r1"].record["state"] == "exited"


def test_fire_records_by_run_hands_out_copies_not_the_cached_index(tmp_path, registry):
    from coordinator_core.ops.workflow_fire.session_runs import fire_records_by_run

    put(registry, "f1", run_id="r1")
    for _ in range(2):
        index = fire_records_by_run(tmp_path)
        index["r1"].record["state"] = "poisoned"
        index["junk"] = {}
        assert fire_records_by_run(tmp_path)["r1"].record["state"] == "running"
        assert "junk" not in fire_records_by_run(tmp_path)


def test_scoped_retry_history_reads_each_run_stage_once(tmp_path, registry, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.workflow_fire import fire_owner_index, ntfs_receipt_owners
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    receipts = {}
    for attempt in range(32):
        name = f"retry-{attempt:02}"
        receipts[registry / f"{name}.json"] = {
            "executor": "headless", "fire_id": name, "run_id": "run-a", "started_at": attempt,
            "state": "running", "caller_session_id": SESSION,
            "registration_generation": "retired" if attempt == 31 else "current",
        }
    monkeypatch.setattr(fire_owner_index, "ready_for_read", lambda _: False)
    monkeypatch.setattr(ntfs_receipt_owners, "candidates", lambda *_: None)
    monkeypatch.setattr(type(registry), "glob", lambda *_: iter(receipts))
    monkeypatch.setattr(fire, "_read_record", receipts.get)
    reads = []

    def stage(root, run_id):
        reads.append((root, run_id))
        return None

    monkeypatch.setattr(ask_contract, "read_run_stage", stage)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None) == SessionRun(
        "run-a", "running", fire_id="retry-30",
    )
    assert reads == [(tmp_path, "run-a")]


def test_unreliable_directory_stamp_reads_replaced_receipt_without_the_index(tmp_path, registry, monkeypatch):
    import os

    from coordinator_core.ops.workflow_fire import fire_owner_index as idx
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status

    scope = {"executor": "headless", "registration_generation": "current"}
    stamp = [1, 2, 3, 4]
    monkeypatch.setattr(idx, "_registry_stamp", lambda _registry: stamp)
    with monkeypatch.context() as preparing:
        preparing.setattr(idx, "supports_coverage", lambda: True)
        put(registry, "f1", **scope, run_id="run-new", caller_session_id=None)
        assert idx.ensure_bootstrapped(registry)
        path = registry / "f1.json"
        staged = registry / "f1.tmp"
        staged.write_text(json.dumps({**json.loads(path.read_bytes()), "caller_session_id": SESSION}), encoding="utf-8")
        os.replace(staged, path)
        assert idx.is_complete(registry)
        assert idx.list_owner_fires(registry, SESSION, "current") == []

    if os.name == "nt":
        assert not idx.supports_coverage()
    else:
        monkeypatch.setattr(idx, "supports_coverage", lambda: False)

    def unexpected(*args, **kwargs):
        pytest.fail("status attempted to use coverage without a reliable stamp")

    monkeypatch.setattr(idx, "_read_coverage_marker", unexpected)
    monkeypatch.setattr(idx, "record_owner_entry", unexpected)
    assert not idx.ensure_bootstrapped(registry)
    assert not idx.is_complete(registry)
    assert scoped_session_run_status(tmp_path, SESSION, "current", None).fire_id == "f1"
    assert scoped_session_run_status(
        tmp_path, SESSION, "current", None, bound_run_id="run-new", bound_fire_id="f1",
    ).fire_id == "f1"
    updated = fire._write_record(registry / "f1.json", {
        **scope, "fire_id": "f1", "run_id": "run-new", "state": "exited", "caller_session_id": SESSION,
    })
    assert fire._read_record(registry / "f1.json") == updated


def test_receipt_fingerprint_uses_path_identity_for_inventory_and_reseal(registry, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from coordinator_core.ops.workflow_fire import fire_owner_index as idx

    monkeypatch.setattr(idx, "supports_coverage", lambda: True)
    scope = {"executor": "headless", "registration_generation": "current", "run_id": "run-new"}
    put(registry, "f1", **scope)
    assert idx.ensure_bootstrapped(registry)
    marker = registry / idx.OWNERS_DIRNAME / idx.BOOTSTRAP_MARKER
    before = json.loads(marker.read_bytes())["fingerprint"]
    scandir = idx.os.scandir

    def zero_identity(entry):
        value = entry.stat()
        return SimpleNamespace(
            st_dev=0, st_ino=0, st_mtime_ns=value.st_mtime_ns, st_ctime_ns=value.st_ctime_ns,
            st_size=value.st_size,
        )

    @contextmanager
    def enumeration(path):
        with scandir(path) as entries:
            if path == registry:
                yield (
                    SimpleNamespace(name=entry.name, path=entry.path, stat=lambda entry=entry: zero_identity(entry))
                    for entry in entries
                )
            else:
                yield entries

    with monkeypatch.context() as inventory:
        inventory.setattr(idx.os, "scandir", enumeration)
        fire._write_record(registry / "f1.json", {
            **scope, "fire_id": "f1", "state": "exited", "caller_session_id": SESSION,
        })
        after = json.loads(marker.read_bytes())
        assert after["fingerprint"] != before
        assert after["fingerprint"] == format(idx._registry_fingerprint(registry)[1], "064x")
        assert idx.is_complete(registry)
