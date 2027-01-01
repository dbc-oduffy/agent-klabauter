"""Latest-run evidence follows an admission, never completion order."""

import json
import subprocess
import time
from uuid import uuid4

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.tui_status import session_status as status


@pytest.fixture
def admission(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    owner = status.SessionOwner(str(uuid4()), "registration", repo_root=root)
    monkeypatch.setattr(status, "registered_session_owner", lambda sid: owner if sid == owner.session_id else None)
    monkeypatch.setattr(status, "settings_home", lambda: tmp_path / "settings")
    monkeypatch.setattr(status, "current_pm_turn", lambda *_: "turn-1")
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.latest_run_state.current_pm_turn", lambda *_: "turn-1")
    from coordinator_core.warm import breadcrumb

    monkeypatch.setattr(breadcrumb, "handover_pending_remaining_secs", lambda: 0)
    return root, owner, status.SessionStatusStore()


def test_delayed_mint_and_tui_clear(admission):
    from coordinator_core.ops.workflow_fire.latest_run_state import latest_run_state

    root, owner, store = admission
    old = store.admit_request(owner, root)
    new = store.admit_request(owner, root)
    assert old != new
    route = {"version": 1, "session_id": owner.session_id, "provider": "codex"}
    ledger.start(root, "ask-new", verified_em_route=route, request_generation=new)
    ledger.start(root, "ask-old", verified_em_route=route, request_generation=old)
    store.publish(owner)
    state = latest_run_state(root, owner.session_id)
    assert state["run_id"] == "ask-new"
    assert state["request_generation"] == new
    assert not state["clean_landed"]

    from coordinator_core.ops.dispatch_emit import ask_contract

    ask_contract.stamp_run_stage(root, "ask-new", "halted")
    halted = latest_run_state(root, owner.session_id)
    assert halted["halt"] == "halted" and not halted["clean_landed"]


def test_absent_read_is_bounded(admission, monkeypatch):
    from coordinator_core.ops.workflow_fire.latest_run_state import latest_run_state

    root, owner, _ = admission
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected spawn"))
    before = time.process_time_ns()
    assert latest_run_state(root, owner.session_id)["state"] == "absent"
    assert (time.process_time_ns() - before) / 1e6 < 500


@pytest.fixture
def landed(admission):
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.session_hub_path import hub_for_root

    root, owner, store = admission
    gen = store.admit_request(owner, root)
    route = {"version": 1, "session_id": owner.session_id, "provider": "codex"}
    run_id, fire_id, sha = "ask-landed", "fire-landed", "a" * 40
    directory = ledger.start(root, run_id, verified_em_route=route, request_generation=gen)
    record = {"fire_id": fire_id, "repo_root": str(root), "caller_session_id": owner.session_id,
              "run_id": run_id, "reserved_at": 1, "state": "exited", "outcome": "clean", "exit_code": 0,
              "landing": {"committed": True, "sha": sha, "landed_paths": ["a.py", "deleted.py"],
                          "post_land_scoped_tests": {"sha": sha, "status": "passed"}}}
    headless._publish_owned_fire(record, root, fire_id, run_id, owner.session_id)
    ask_contract.write_run_outcome(root, run_id, {"inline_review": {"criterion": {"status": "met"}}})
    ask_contract.stamp_run_stage(root, run_id, "landed")
    registry = hub_for_root(str(root)) / "workflow-fires"
    registry.mkdir(parents=True)
    path = registry / f"{fire_id}.json"
    path.write_text(json.dumps(record))
    return root, owner, store, directory, path, record


@pytest.mark.parametrize("negative", [None, "failure", "gap", "terminal-criterion", "halt", "superseded", "new-request", "wrong-repo", "malformed", "pending", "refire", "restart", "empty-paths"])
def test_projection_matches_terminal_evidence(landed, monkeypatch, negative):
    from coordinator_core.ops.workflow_fire.latest_run_state import latest_run_state
    from coordinator_core.ops.workflow_fire import headless

    root, owner, store, directory, path, record = landed
    if negative == "failure":
        record.update(outcome="failed", exit_code=1)
    elif negative == "gap":
        record["landing"]["post_land_scoped_tests"]["status"] = "owed"
    elif negative == "terminal-criterion":
        record["result"] = {"criterion_status": "not_met"}
    elif negative in ("halt", "superseded"):
        (directory / "halted.json").write_text(json.dumps({"halted": "tests_not_run", "status": negative}))
    elif negative == "new-request":
        monkeypatch.setattr(status, "current_pm_turn", lambda *_: "turn-2")
        monkeypatch.setattr("coordinator_core.ops.workflow_fire.latest_run_state.current_pm_turn", lambda *_: "turn-2")
    elif negative == "wrong-repo":
        root = root.parent
    elif negative == "pending":
        record.update(state="running", exit_code=None)
    elif negative == "empty-paths":
        record["landing"]["landed_paths"] = []
        (directory / "measured-rev.json").write_text(json.dumps({"sha": "a" * 40, "paths": ["a.py"], "removed": []}))
    elif negative == "refire":
        headless._publish_owned_fire({"reserved_at": 2}, root, "fire-next", record["run_id"], owner.session_id)
    elif negative == "restart":
        monkeypatch.setattr(status, "registered_session_owner", lambda sid: status.SessionOwner(sid, "restart"))
    path.write_text("{" if negative == "malformed" else json.dumps(record))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected spawn"))
    before = time.process_time_ns()
    observed = latest_run_state(root, owner.session_id)
    elapsed = (time.process_time_ns() - before) / 1e6
    assert elapsed < 500
    assert observed["clean_landed"] is (negative is None), observed
    if negative is None:
        assert observed["commit_sha"] == "a" * 40
        assert observed["landed_paths"] == ["a.py", "deleted.py"]
    elif negative in ("failure", "gap", "halt"):
        assert observed[negative]
    elif negative == "terminal-criterion":
        assert observed["gap"]
    print(f"{negative or 'clean'}: {elapsed:.3f}ms, 0 spawns, {observed['state']}")


def test_reader_rechecks_binding_after_evidence(landed, monkeypatch):
    from coordinator_core.ops.workflow_fire import latest_run_state as projection

    root, owner, store, _, _, _ = landed
    original = projection._object
    changed = False

    def replace(path):
        nonlocal changed
        if path.name == "run-outcome.json" and not changed:
            changed = True
            store.admit_request(owner, root)
        return original(path)

    monkeypatch.setattr(projection, "_object", replace)
    state = projection.latest_run_state(root, owner.session_id)
    assert changed and not state["clean_landed"] and state["state"] == "unknown"


@pytest.mark.parametrize("starts", [False, True])
def test_direct_and_queued_gate_handoff(admission, monkeypatch, starts):
    from coordinator_core.ask_spool import drain
    from coordinator_core.hooks import submit_engine_ask as hook
    from coordinator_core.hooks._envelope import rewrite_input
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.workflow_fire import authority, headless_em_grant

    root, owner, store = admission
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda *_: {
        "session_id": owner.session_id, "caller": "codex-em", "cwd": str(root)})
    monkeypatch.setattr(authority, "require_submission_em", lambda *_: None)
    monkeypatch.setattr(authority, "require_queue_authority", lambda *_: authority.Principal(owner.session_id, "em", {}))
    monkeypatch.setattr(headless_em_grant, "_settings_home", lambda: root / "test-settings")
    monkeypatch.setattr(engine_ask_submit, "_record_named_draft", lambda *_: None)
    script = root / "start.mjs"
    script.write_text("export const meta = {}")
    old_id, new_id = "ask-20261223T000000-aaaaaa", "ask-20261223T000001-bbbbbb"
    queued = []
    releasing = False

    def gate(payload, **_):
        if not queued:
            spec, grant = hook._queue_fire_spec(root, payload)
            stored = {key: value for key, value in payload.items() if key != "queue_fire"}
            raw = json.dumps(stored).encode()
            spec = {**spec, "token": grant(raw)}
            queued.append((json.loads(json.dumps({"session_id": owner.session_id, "fire": spec})), stored, raw))
            envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, "QUEUED")
            envelope["hookSpecificOutput"]["queued"] = {"spool_id": "sp1", "blockers": []}
            return envelope
        run_id = old_id if releasing else new_id
        route = op.SUBMITTED_EM_ROUTE.get()
        ledger.bind_verified_route(root, run_id, route)
        op._start_requirements({"root": root, "run_id": run_id}, all_of_pm_ask=False)
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, f"Submitted to the engine as run {run_id}.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        envelope["hookSpecificOutput"]["successorRunId"] = run_id
        return envelope

    monkeypatch.setattr(hook, "_evaluate", gate)
    params = {"ask": "same ask", "fire": False}
    first = engine_ask_submit._submit_reply({**params, "fire": starts}, root)
    assert first["queued"] is True, first
    first_gen = store.request_binding(owner.session_id, root)["request_generation"]
    second = engine_ask_submit._submit_reply(params, root)
    assert second.get("run_id") == new_id, second
    second_gen = store.request_binding(owner.session_id, root)["request_generation"]
    assert second_gen != first_gen
    releasing = True
    header, payload, raw = queued[0]
    assert drain._mint(root, header, payload, hook.evaluate, set(), payload_bytes=raw) == old_id
    assert ledger.read_run(ledger.run_dir(root, old_id))["request_generation"] == first_gen
    assert ledger.read_run(ledger.run_dir(root, new_id))["request_generation"] == second_gen
    assert store.request_binding(owner.session_id, root)["run_id"] == new_id


def test_failed_admission_write_does_not_make_new_turn_green(landed, monkeypatch):
    from coordinator_core.ops.workflow_fire import latest_run_state as projection

    root, owner, store, _, _, _ = landed
    assert projection.latest_run_state(root, owner.session_id)["clean_landed"]
    monkeypatch.setattr(status, "current_pm_turn", lambda *_: "turn-2")
    monkeypatch.setattr(projection, "current_pm_turn", lambda *_: "turn-2")

    def fail(*_):
        raise OSError("admission publication failed")

    monkeypatch.setattr(status, "atomic_write_bytes", fail)
    assert store.admit_request(owner, root) is None
    observed = projection.latest_run_state(root, owner.session_id)
    assert not observed["clean_landed"] and observed["state"] == "superseded"


def test_real_pm_log_excludes_injected_turn(tmp_path):
    from coordinator_core.session_hub_path import hub_for_root

    (tmp_path / ".git").mkdir()
    sid = str(uuid4())
    path = hub_for_root(str(tmp_path)) / sid / "pm_turns.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"turn": 0, "prompt": "same words"}) + "\n")
    first = status.current_pm_turn(tmp_path, sid)
    assert first
    with path.open("a") as stream:
        stream.write(json.dumps({"turn": 1, "prompt": "/compact", "injected": {"by": "watcher"}}) + "\n")
    assert status.current_pm_turn(tmp_path, sid) == first
    with path.open("a") as stream:
        stream.write(json.dumps({"turn": 2, "prompt": "same words"}) + "\n")
    assert status.current_pm_turn(tmp_path, sid) not in (None, first)


def test_terminal_receipt_projects_measured_paths_only_when_commit_matches(landed):
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.workflow_fire.latest_run_state import retain_landed_revision

    root, _, _, directory, _, record = landed
    gitdir = root / ".git"
    tree = write_object(gitdir, b"tree", b"")
    parent = "b" * 40
    sha = write_object(gitdir, b"commit", f"tree {tree}\nparent {parent}\n\nlanded\n".encode())
    record["landing"] = {"committed": True, "sha": sha}
    measured = {"sha": "c" * 40, "base_sha": "d" * 40, "tree": tree, "paths": [], "removed": ["deleted.py"]}
    path = directory / "measured-rev.json"
    path.write_text(json.dumps(measured))
    retain_landed_revision(record)
    assert "landed_paths" not in record["landing"]
    measured["base_sha"] = parent
    path.write_text(json.dumps(measured))
    retain_landed_revision(record)
    assert record["landing"]["landed_paths"] == ["deleted.py"]


def test_reader_has_no_directory_enumeration(landed, monkeypatch):
    from pathlib import Path
    from coordinator_core.ops.workflow_fire import latest_run_state as projection

    root, owner, _, _, _, _ = landed
    original = projection._object
    reads = []

    def read(path):
        reads.append(path)
        return original(path)

    def fail(*a, **kw):
        pytest.fail("latest-run read enumerated unrelated history")

    monkeypatch.setattr(projection, "_object", read)
    monkeypatch.setattr(Path, "glob", fail)
    monkeypatch.setattr(Path, "iterdir", fail)
    assert projection.latest_run_state(root, owner.session_id)["clean_landed"]
    assert len(reads) == 14


@pytest.mark.parametrize("path", ["../escape", "C:\\drive.py", "\\\\server\\share\\file", "/abs.py", "."])
def test_unsafe_landed_paths_never_certify(path):
    from coordinator_core.ops.workflow_fire.latest_run_state import _paths

    assert _paths([path]) is None


def test_linked_checkout_resolves_the_shared_fire_hub(admission, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.workflow_fire import headless, latest_run_state as projection
    from coordinator_core.session_hub_path import hub_for_root

    main, old_owner, _ = admission
    linked = main.parent / "linked"
    linked.mkdir()
    private = main / ".git" / "worktrees" / "linked"
    private.mkdir(parents=True)
    (private / "commondir").write_text("../..\n")
    (linked / ".git").write_text("gitdir: ../repo/.git/worktrees/linked\n")
    owner = status.SessionOwner(old_owner.session_id, old_owner.generation, repo_root=linked)
    monkeypatch.setattr(status, "registered_session_owner", lambda sid: owner if sid == owner.session_id else None)
    store = status.SessionStatusStore()
    generation = store.admit_request(owner, linked)
    route = {"version": 1, "session_id": owner.session_id, "provider": "codex"}
    run_id = "ask-linked"
    ledger.start(linked, run_id, verified_em_route=route, request_generation=generation)
    record = {"run_id": run_id, "fire_id": "fire-linked", "caller_session_id": owner.session_id,
              "repo_root": str(linked), "reserved_at": 1, "state": "running"}
    headless._publish_owned_fire(record, linked, "fire-linked", run_id, owner.session_id)
    hub = hub_for_root(str(main))
    assert hub_for_root(str(linked)) == hub
    registry = hub / "workflow-fires"
    registry.mkdir(parents=True)
    (registry / "fire-linked.json").write_text(json.dumps(record))
    observed = projection.latest_run_state(linked, owner.session_id)
    assert observed["state"] == "pending" and observed["fire_id"] == "fire-linked"
    assert ask_contract.read_run_stage(linked, run_id)["fire_id"] == "fire-linked"
    assert projection.latest_run_state(main, owner.session_id)["state"] == "absent"
