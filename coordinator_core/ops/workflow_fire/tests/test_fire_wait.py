"""Fire status and the headless halt commit report."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.git import run as git_run
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.workflow_fire import fire, headless, wait
from coordinator_core.testing import git_setup


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record, *a: record)
    return reg


@pytest.fixture
def git_calls(monkeypatch):
    calls = []

    def fake(args, **kw):
        calls.append(args)
        return git_run.GitResult(0, "abc123\n", "", False)

    monkeypatch.setattr(wait, "run_git", fake)
    return calls


def put(registry, **extra):
    record = {"fire_id": "f1", "state": "running", "outcome": None, "run_id": "r1",
              "started_at": time.time(), "timeout_s": 600, "exit_code": None, **extra}
    (registry / "f1.json").write_text(json.dumps(record), encoding="utf-8")


def call():
    return wait._workflow_fire_wait({"fire_id": "f1"})


def test_running_fire_replies_running_without_a_git_spawn(registry, git_calls):
    put(registry, driver_session_id="sid-1")
    reply = call()
    assert reply["state"] == "running" and reply["found"] and not reply["timed_out"]
    assert reply["commit_sha"] is None and git_calls == []


def test_cli_wait_streams_headless_phase_and_terminal_without_git(tmp_path, registry, git_calls, monkeypatch):
    from coordinator_core.invoke.__main__ import _wait_for_fire
    from coordinator_core.ops.workflow_fire import notify

    path = registry / "headless" / "f1" / "journal.jsonl"
    path.parent.mkdir(parents=True)
    record = dict(executor="headless", repo_root=str(tmp_path), journal_path=str(path))
    put(registry, **record)
    monkeypatch.setattr(notify, "_headless_owner_live", lambda rec: rec["state"] == "running")
    events = []

    def tick(_):
        phase = ("build", "review")[len(events)] if len(events) < 2 else None
        if phase:
            path.write_text(json.dumps(dict(type="event", event="phase", phase=phase)) + "\n", encoding="utf-8")
        else:
            put(registry, **record, state="exited", outcome="failed", exit_code=1)
        return {"result": call()}

    _, exit_code = _wait_for_fire({"params": {}}, dispatch_tick=tick, sleep=lambda _: None, on_transition=events.append)
    assert exit_code == 1 and git_calls == []
    assert [(e["stage"], e["phase"], e["terminal_outcome"]) for e in events] == [
        ("running", "build", None), ("running", "review", None), ("exited", None, "failed")
    ]


def test_cli_wait_refreshes_only_the_matching_bound_codex_title(tmp_path, monkeypatch, capsys):
    from coordinator_core.codex_status import hook
    from coordinator_core.invoke import __main__ as invoke
    from coordinator_core.tui_status.session_status import SessionStatusStore

    titles = []
    monkeypatch.setenv("CODEX_SESSION_ID", "fixture")
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda *_: (None, "r1", "f1"))
    monkeypatch.setattr(hook, "refresh_on_change", lambda event, cwd: titles.append((event["fire_id"], cwd)))
    transition = invoke._stage_line_and_title(str(tmp_path))
    transition({"run_id": "r1", "fire_id": "other"})
    transition({"run_id": "r1", "fire_id": "f1"})
    captured = capsys.readouterr()
    assert not captured.out
    assert [json.loads(line)["fire_id"] for line in captured.err.splitlines()
            if line.startswith("{")] == ["other", "f1"]
    assert titles == [("f1", str(tmp_path))]


def test_exited_fire_with_landing_sha_needs_no_git(registry, git_calls):
    put(registry, state="exited", outcome="clean", landing={"committed": True, "sha": "deadbeef"})
    reply = call()
    assert (reply["state"], reply["outcome"], reply["run_id"], reply["commit_sha"]) == (
        "exited", "clean", "r1", "deadbeef")
    assert reply["commit_sha_reason"] is None and git_calls == []


def test_exited_fire_without_landing_asks_git_for_the_session_trailer(registry, git_calls):
    put(registry, state="exited", outcome="clean", driver_session_id="sid-9")
    reply = call()
    assert reply["commit_sha"] == "abc123"
    assert git_calls == [["log", "--all", "--fixed-strings", "--grep", "Session-Id: sid-9", "-n1", "--format=%H"]]


def test_uncommitted_landing_falls_through_to_git_lookup(registry, git_calls):
    put(registry, state="exited", landing={"committed": False, "sha": "x"}, driver_session_id="sid-9")
    assert call()["commit_sha"] == "abc123" and len(git_calls) == 1


def test_not_landed_run_never_claims_a_session_commit(registry, git_calls):
    put(registry, state="exited", outcome="not_landed", driver_session_id="sid-9")
    reply = call()
    assert reply["commit_sha"] is None
    assert reply["commit_sha_reason"] == "run did not land"
    assert git_calls == []


def test_chained_run_is_no_failure_and_never_claims_a_session_commit(registry, git_calls):
    put(registry, state="exited", exit_code=0, outcome="chained", driver_session_id="sid-9",
        chained={"child_run_id": "warp-child", "start_handoff": None})
    reply = call()
    assert reply["reason"] is None
    assert reply["commit_sha"] is None and reply["commit_sha_reason"] == "run chained to warp-child"
    assert git_calls == []


def test_exited_fire_with_nothing_to_look_up_names_a_reason(registry, git_calls):
    put(registry, state="exited")
    reply = call()
    assert reply["commit_sha"] is None and reply["commit_sha_reason"] and git_calls == []


def test_empty_git_log_reports_nothing_landed(registry, monkeypatch):
    monkeypatch.setattr(wait, "run_git", lambda *a, **k: git_run.GitResult(0, "", "", False))
    put(registry, state="exited", driver_session_id="sid-9")
    reply = call()
    assert reply["commit_sha"] is None and reply["commit_sha_reason"] == "nothing landed"


def test_running_fire_past_its_deadline_is_timed_out(registry, git_calls):
    put(registry, started_at=time.time() - 700, timeout_s=600)
    assert call()["timed_out"] is True


def test_exited_fire_past_its_deadline_is_not_timed_out(registry, git_calls):
    put(registry, state="exited", started_at=time.time() - 700, timeout_s=600)
    assert call()["timed_out"] is False


def test_record_without_timeout_gets_the_14400_default_deadline(registry, git_calls):
    started = time.time()
    put(registry, started_at=started, timeout_s=None)
    reply = call()
    assert reply["timeout_s"] == 14400 and reply["deadline_at"] == started + 14400


def test_a_recorded_timeout_still_overrides_the_default(registry, git_calls):
    started = time.time()
    put(registry, started_at=started, timeout_s=600)
    assert call()["deadline_at"] == started + 600


def test_headless_start_default_is_the_shared_14400():
    import inspect
    from coordinator_core.ops.workflow_fire import headless

    assert wait.DEFAULT_TIMEOUT_S == 14400
    assert inspect.signature(headless.start).parameters["timeout_s"].default == 14400


def test_unknown_fire_id_is_found_false_with_the_full_key_set(registry, git_calls):
    reply = call()
    assert reply["found"] is False and reply["timed_out"] is False
    assert set(reply) == {"fire_id", "found", "state", "outcome", "run_id", "commit_sha",
                          "commit_sha_reason", "timed_out", "exit_code", "timeout_s", "deadline_at",
                          "reason", "run_view"}


def test_failed_exit_carries_the_reason_in_the_result(registry, git_calls):
    put(registry, state="exited", exit_code=1, outcome="failed", failure_subtype="spawn_denied",
        startup_log_tail="a\nsandbox denied lock\n")
    reply = call()
    assert reply["exit_code"] == 1
    assert "workflow exit_code=1" in reply["reason"] and "spawn_denied" in reply["reason"]
    assert "sandbox denied lock" in reply["reason"]


def test_terminal_wait_preserves_the_executor_error(registry, git_calls):
    error = "criterion not_met: The specified rebase was not observed."
    put(registry, state="exited", exit_code=1, outcome="failed",
        outcome_basis="headless executor error", error=error)
    assert error in call()["reason"]


def test_landed_verify_indeterminate_is_reported_distinctly_not_as_failed(registry, git_calls):
    put(registry, state="exited", exit_code=wait.LANDED_VERIFY_INDETERMINATE_EXIT,
        outcome="landed-verify-indeterminate", landing={"committed": True, "sha": "d"},
        outcome_basis="product landed; verify indeterminate: tests_not_run")
    reply = call()
    assert reply["outcome"] == "landed-verify-indeterminate"
    assert reply["exit_code"] == wait.LANDED_VERIFY_INDETERMINATE_EXIT
    assert reply["reason"] is None and reply["commit_sha"] == "d"
    assert "tests_not_run" in reply["outcome_basis"]


def test_notice_labels_landed_verify_indeterminate_not_incomplete_or_failed():
    from coordinator_core.ops.workflow_fire import notify

    text = notify._text({"executor": "headless", "fire_id": "f1", "state": "exited", "exit_code": 3,
                         "outcome": "landed-verify-indeterminate"}, validation=False)
    assert text.startswith("Workflow landed, verify indeterminate:")


def test_clean_exit_and_running_fire_have_no_reason(registry, git_calls):
    put(registry, state="exited", exit_code=0, outcome="clean", landing={"committed": True, "sha": "d"})
    assert call()["reason"] is None
    put(registry, exit_code=None)
    assert call()["reason"] is None


def test_reply_carries_the_run_view_for_a_fire_id_call(registry, git_calls, tmp_path):
    put(registry, repo_root=str(tmp_path))
    view = wait._workflow_fire_wait({"fire_id": "f1"}, repo_root=tmp_path)["run_view"]
    assert (view["fire_id"], view["run_id"], view["stage"]) == ("f1", "r1", None)
    assert view["next_action"]


def test_later_stamp_compares_instants_not_strings():
    assert wait._later_stamp("2026-12-17T00:01:32Z", "2026-12-16T23:57:37+00:00") == "2026-12-17T00:01:32Z"
    assert wait._later_stamp("2026-12-17T01:00:00+02:00", "2026-12-17T00:30:00Z") == "2026-12-17T00:30:00Z"


def test_observed_at_never_goes_backwards_across_polls(registry, git_calls, tmp_path, monkeypatch):
    monkeypatch.setattr(wait, "_OBSERVED_HIGH_WATER", {})
    put(registry, repo_root=str(tmp_path), status_checked_at_iso="2026-12-17T00:01:32Z")
    from coordinator_core.ops.workflow_fire import run_feed

    current = {}
    real = run_feed.run_view
    monkeypatch.setattr(run_feed, "run_view", lambda root, rec: {**real(root, rec), "observed_at": current["at"]})
    seen = []
    for current["at"] in ("2026-12-17T00:01:32Z", "2026-12-16T23:57:37Z", None):
        seen.append(wait._workflow_fire_wait({"fire_id": "f1"}, repo_root=tmp_path)["run_view"]["observed_at"])
    assert seen == ["2026-12-17T00:01:32Z"] * 3


def test_reply_and_view_carry_the_full_exact_run_id_and_bound_fire_id(registry, git_calls, tmp_path):
    full = "ask-20261203T212859-001d69"
    put(registry, repo_root=str(tmp_path), run_id=full)
    reply = wait._workflow_fire_wait({"fire_id": "f1"}, repo_root=tmp_path)
    assert reply["run_id"] == full
    assert (reply["run_view"]["run_id"], reply["run_view"]["fire_id"]) == (full, "f1")


class _Principal:
    role = "em"

    def __init__(self, session_id):
        self.session_id = session_id
        self.env = {}
        self.grant_verified = False


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """Two repos, each with its own fire registry; the caller identity is set per test."""
    roots = {}
    for name in ("a", "b"):
        root = tmp_path / name
        (root / "fires").mkdir(parents=True)
        roots[name] = root
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None, *a: Path(cwd) / "fires")
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record, *a: record)
    return roots


def _caller(monkeypatch, session_id):
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda cwd=None: _Principal(session_id))


def _put_in(root, fire_id, *, owner, **extra):
    record = {"fire_id": fire_id, "state": "running", "outcome": None, "run_id": f"run-{fire_id}",
              "started_at": time.time(), "timeout_s": 600, "exit_code": None,
              "caller_session_id": owner, "repo_root": str(root), **extra}
    (root / "fires" / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _no_fire_id(root):
    return wait._workflow_fire_wait({}, repo_root=root)


def test_no_fire_id_returns_only_the_callers_own_open_run(repos, git_calls, monkeypatch):
    _put_in(repos["a"], "mine", owner="sid-me")
    _put_in(repos["a"], "theirs", owner="sid-other")
    _caller(monkeypatch, "sid-me")
    reply = _no_fire_id(repos["a"])
    assert reply["found"] and reply["fire_id"] == "mine"
    assert [r["fire_id"] for r in reply["runs"]] == ["mine"]
    assert reply["run_view"]["run_id"] == "run-mine"
    _caller(monkeypatch, "sid-stranger")
    foreign = _no_fire_id(repos["a"])
    assert foreign["found"] is False and foreign["runs"] == []


def test_no_fire_id_never_returns_the_same_sessions_run_in_another_repo(repos, git_calls, monkeypatch):
    _put_in(repos["b"], "elsewhere", owner="sid-me")
    _caller(monkeypatch, "sid-me")
    reply = _no_fire_id(repos["a"])
    assert reply["found"] is False and reply["runs"] == []
    assert [r["fire_id"] for r in _no_fire_id(repos["b"])["runs"]] == ["elsewhere"]


def test_two_concurrent_owned_runs_are_listed_each_with_a_run_view(repos, git_calls, monkeypatch):
    _put_in(repos["a"], "one", owner="sid-me")
    _put_in(repos["a"], "two", owner="sid-me")
    _caller(monkeypatch, "sid-me")
    reply = _no_fire_id(repos["a"])
    assert reply["found"] is False and "pass fire_id" in reply["reason"]
    assert sorted(r["fire_id"] for r in reply["runs"]) == ["one", "two"]
    assert {r["run_view"]["run_id"] for r in reply["runs"]} == {"run-one", "run-two"}
    assert git_calls == []


def test_missing_run_stage_receipt_replies_stage_null_with_a_reconcile_action(repos, git_calls, monkeypatch):
    from coordinator_core.ops.workflow_fire import run_feed

    monkeypatch.setattr(run_feed, "_owner_gone", lambda record: True)
    _put_in(repos["a"], "orphan", owner="sid-me")
    _caller(monkeypatch, "sid-me")
    view = _no_fire_id(repos["a"])["run_view"]
    assert view["stage"] is None and view["freshness"] == "stale"
    assert "workflow.fire_status" in view["next_action"] and '"orphan"' in view["next_action"]


def test_unresolved_caller_session_owns_nothing(repos, git_calls, monkeypatch):
    _put_in(repos["a"], "mine", owner="sid-me")
    _caller(monkeypatch, "")
    reply = _no_fire_id(repos["a"])
    assert reply["found"] is False and reply["runs"] == []


FIRE_ID = "0123456789abcdef" * 2
HALT_SHA = "a" * 40


def execute(params):
    return asyncio.run(ipc.dispatch_message({
        "jsonrpc": "2.0", "id": 1, "method": "headless.execute", "params": params,
        "_origin_worktree": str(Path(__file__).resolve().parents[4]),
    }))


def put_headless(registry, **fields):
    record = {
        "fire_id": FIRE_ID, "run_id": "launcher-run", "executor": "headless",
        "emitted_root": {"run_id": "emitted-run"}, "state": "exited", **fields,
    }
    (registry / f"{FIRE_ID}.json").write_text(json.dumps(record), encoding="utf-8")


def halt_outcome(**fields):
    return {"fire_id": FIRE_ID, "run_id": "emitted-run", "request_id": "21", **fields}


@pytest.mark.parametrize("params", [
    {}, {"fire_id": None}, {"fire_id": 1}, {"fire_id": "../fire"},
    {"fire_id": r"..\fire"}, {"fire_id": FIRE_ID[:-1]}, {"fire_id": FIRE_ID.upper()},
    {"fire_id": FIRE_ID + "\n"}, {"fire_id": FIRE_ID, "script_path": "replay.mjs"},
])
def test_headless_execute_rejects_invalid_params_before_lookup(params, monkeypatch):
    monkeypatch.setattr(fire, "fire_status", lambda *a, **kw: pytest.fail("looked up invalid input"))
    assert execute(params)["error"]["code"] == ipc.INVALID_PARAMS


def test_headless_execute_reports_missing_then_pending(registry):
    params = {"fire_id": FIRE_ID}
    assert execute(params)["result"]["state"] == "missing"
    for outcome in (None, halt_outcome(committed=True, sha=HALT_SHA)):
        put_headless(registry, state="pending", reserved_at=time.time(), halt_commit_outcome=outcome)
        reply = execute(params)["result"]
        assert reply["state"] == "pending" and reply["committed"] is False
        assert "sha" not in reply


@pytest.mark.parametrize("fields", [{"executor": "harness", "backend": "mistral"},
                                    {"fire_id": "b" * 32}])
def test_headless_execute_rejects_unrelated_fire(registry, fields):
    put_headless(registry, **fields)
    assert execute({"fire_id": FIRE_ID})["error"]["code"] == ipc.INVALID_PARAMS


@pytest.mark.parametrize("outcome", [
    None,
    halt_outcome(fire_id="b" * 32, committed=True, sha=HALT_SHA),
    halt_outcome(run_id="launcher-run", committed=True, sha=HALT_SHA),
    halt_outcome(request_id="", committed=True, sha=HALT_SHA),
    halt_outcome(committed=False, refused="raw worker output"),
])
def test_headless_execute_does_not_substitute_another_commit(registry, git_calls, outcome):
    landing = {"committed": True, "sha": "b" * 40}
    put_headless(registry, landing=landing, halt_commit=landing, halt_commits={"emitted-run": landing},
                 result={"halt_commit": landing}, halt_commit_outcome=outcome)
    reply = execute({"fire_id": FIRE_ID})["result"]
    assert reply["state"] == "terminal-no-halt" and reply["committed"] is False
    assert "sha" not in reply and "refused" not in reply and git_calls == []


@pytest.mark.parametrize("backend", ["codex", "mistral"])
def test_headless_execute_projects_committed_broker_halt(registry, git_calls, backend):
    put_headless(registry, backend=backend, halt_commit_outcome=halt_outcome(
        committed=True, sha=HALT_SHA, output="private worker output"))
    assert execute({"fire_id": FIRE_ID})["result"] == {
        "fire_id": FIRE_ID, "run_id": "emitted-run", "state": "committed",
        "request_id": "21", "committed": True, "sha": HALT_SHA,
    }
    assert git_calls == []


@pytest.mark.parametrize("refusal", ["halt-root-pin", "halt-staged-binding", "halt-product-binding"])
def test_headless_execute_projects_contract_refusal_on_failed_exit(registry, git_calls, refusal):
    put_headless(registry, exit_code=1, outcome="failed", error="private broker failure",
                 halt_commit_outcome=halt_outcome(committed=False, refused=refusal))
    assert execute({"fire_id": FIRE_ID})["result"] == {
        "fire_id": FIRE_ID, "run_id": "emitted-run", "state": "refused",
        "request_id": "21", "committed": False, "refused": refusal,
    }
    assert git_calls == []


def test_headless_execute_projects_scope_drift_flag_on_committed_halt(registry, git_calls):
    drift = {"check": "verify_durable_scope", "cause": "FinalizerRefused: scope differs"}
    put_headless(registry, halt_commit_outcome={**halt_outcome(committed=True, sha=HALT_SHA), "scope_drift": drift})
    assert execute({"fire_id": FIRE_ID})["result"] == {
        "fire_id": FIRE_ID, "run_id": "emitted-run", "state": "committed",
        "request_id": "21", "committed": True, "sha": HALT_SHA, "scope_drift": drift,
    }
    assert git_calls == []


def test_headless_execute_refresh_reads_outcome_published_during_owner_probe(
    registry, git_calls, monkeypatch,
):
    from coordinator_core.ops.workflow_fire import headless, notify

    path = registry / f"{FIRE_ID}.json"
    put_headless(registry, state="running")
    outcome = halt_outcome(committed=True, sha=HALT_SHA)
    published = False

    def owner_live(record):
        nonlocal published
        if not published:
            assert record["state"] == "running"
            headless._save(path, {**record, "halt_commit_outcome": outcome})
            published = True
        return False

    monkeypatch.setattr(notify, "_headless_owner_live", owner_live)
    reply = execute({"fire_id": FIRE_ID})["result"]
    assert reply["state"] == "committed" and reply["sha"] == HALT_SHA
    assert reply["request_id"] == outcome["request_id"]
    saved = fire._read_record(path)
    assert saved["state"] == "exited"
    assert saved["halt_commit_outcome"] == outcome and git_calls == []


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("damage", [None, "root", "scope", "scope-caught", "live-twin", "live-root", "no-product", "binding",
                                    "product-binding", "missing-pin", "stale-claim", "foreign-claim",
                                    "forged-sha", "unrelated-commit", "receipt-indeterminate",
                                    "older-commit", "already-landed"])
def test_staged_product_refusal_dispatches_only_verified_halt(repo, tmp_path, monkeypatch, damage):
    import hashlib
    import site
    import sys
    import threading
    import time

    from coordinator_core.codex_runner import workflow as runner
    from coordinator_core.ops.dispatch_emit import land_run, launcher_staged_twin, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RECORD_DIR_ROOT, StageManifest
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit.emission_receipt import _write_emission_receipt
    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_INLINE_SLOT
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import (
        PARAMS_BLOCK_JS, PARAMS_LINE_JS, params_path,
    )
    from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
    from coordinator_core.ops.workflow_fire import finalizer

    if not shutil.which("node"):
        pytest.skip("node unavailable")

    def git(*argv):
        return git_setup.check_output(["git", *argv], cwd=repo, text=True,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    git("commit", "--allow-empty", "-qm", "seed")
    (repo / "state" / "workstreams").mkdir()
    sid = "11111111-2222-3333-4444-555555555555"
    run_id = time.strftime("ask-%Y%m%dT%H%M%S-cccabc", time.gmtime())
    record_dir = repo / RECORD_DIR_ROOT / run_id
    record_dir.mkdir(parents=True)
    scratch_dir = repo / "scratch" / "warp" / run_id
    scratch_dir.mkdir(parents=True)
    marker = scratch_dir / "request.txt"
    marker.write_text(render_marker(CommitRequest(chunks=(ChunkCommit("C1", "fixture", paths=("a.txt",)),))),
                      encoding="utf-8")
    manifest_path = record_dir / "manifest.json"
    manifest_rel = manifest_path.relative_to(repo).as_posix()
    manifest = StageManifest(run_dir=record_dir.relative_to(repo).as_posix(), rows=(),
                             review_declared_paths=("a.txt",), marker_path=marker.relative_to(repo).as_posix())
    raw = json.dumps(manifest.to_json()).encode("ascii")
    manifest_path.write_bytes(raw)
    # Tracked up front: a refused land commits the run's untracked records, which would move HEAD past `base`.
    git("add", "-f", "--", manifest_rel)
    git("commit", "-qm", "manifest")
    base = git("rev-parse", "HEAD")
    (repo / "a.txt").write_text("unlanded\n", encoding="utf-8")
    handle = {"path": manifest_rel, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    root_script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    root_script.parent.mkdir(parents=True, exist_ok=True)
    path_js, run_js = json.dumps(str(root_script)), json.dumps(run_id)
    halt_fn = ask_compose._halt_record_commit_fn(head="", anchor="", script_path=str(root_script),
                                               repo_root=repo, run_id=run_id)
    root_script.write_text(f"""export const meta = {{}};
{STAGED_INLINE_SLOT}
{ASK_MANIFEST_MARKER}{manifest_rel}
{PARAMS_BLOCK_JS}
{PARAMS_LINE_JS}
if (!_STAGED_INLINE) {{
    const gate = await engineOp("gate.host_run", {{}});
    return await workflow({{scriptPath: gate.stage_reply.twin_path}});
}}
const _runId = {run_js}, _RUN_TOKEN = _STAGED_INLINE.runToken, REPO_ROOT = {json.dumps(repo.as_posix())};
const _halted = {{halted: "commit", reason: "no product chunk lands"}};
const _consumedReturns = {{}}, _nextAction = null, _testResult = null, _docs = null, _planRel = null;
let _recoveryRecordDoc = {{}};
function _refireNextAction() {{}}
{halt_fn}
const terminal = {{script_path: {path_js}, run_id: _runId, run_token: _RUN_TOKEN}};
const spec = {{phase: "commit", agentType: "coordinator:git-commit-agent", schema: {{type: "object"}}}};
const product = await agent({json.dumps(f"coordinator-invoke dispatch.land_run --params-file {params_path(repo, run_id).as_posix()} --repo {repo.as_posix()}")} + "\\n" +
                            _terminalCommitParamsBlock({{...terminal, session_id: {json.dumps(sid)}, incomplete_chunks: ["C1"],
    inline_review: {json.dumps(reviewed())}}}),
                            {{...spec, label: {json.dumps("retire" if damage == "no-product" else "commit")}}});
if (product.committed !== false) throw Error("expected product refusal");
try {{
    let halt_commit = await _commitHaltRecord();
    if ({json.dumps(damage in {"older-commit", "already-landed"})}) {{
        if (!halt_commit.committed) throw Error("expected first halt landing");
        halt_commit = await _commitHaltRecord();
    }}
    return {{halt_commit, halted_by: _halted, run_id: _runId}};
}} catch (error) {{
    if ({json.dumps(damage == "scope-caught")}) {{
        return {{next_action: {{op: "dispatch.terminal_commit",
                 params: {{run_id: _runId, halted_by: _halted}}}}, run_id: _runId}};
    }}
    throw error;
}}
""", encoding="utf-8")
    _write_emission_receipt(root_script, None, {"session_id": sid})
    token = run_token.mint(repo, run_id, str(root_script), session_id=sid)
    assert run_token.escrow(repo, run_id, token)
    twin_rel = launcher_staged_twin.ensure_twin(repo, manifest_rel, raw, handle,
                                                max_bytes=128 * 1024, refuse=ValueError)
    twin = repo / twin_rel
    stage = {"twin_path": twin_rel, "twin_sha256": hashlib.sha256(twin.read_bytes()).hexdigest(),
             "manifest_handle": handle}
    issued = {"path": str(root_script), "run_id": run_id,
              "sha256": hashlib.sha256(root_script.read_bytes()).hexdigest()}
    invoked = []

    def invoke(op, *args):
        invoked.append(op)
        return issued

    monkeypatch.setattr(headless, "_invoke_source", invoke)
    monkeypatch.setattr(headless, "_host_gate", lambda *args: ({"stage_reply": stage}, "fixture"))
    wrapper = tmp_path / "wrapper.mjs"
    wrapper.write_text('export const meta = {};\n'
                       'const emitted = await engineOp("dispatch.emit", {});\n'
                       'return await engineOp.hostWorkflow(emitted.path);\n', encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    (artifact_dir / "start").touch()
    registry = headless.fire._registry_dir(str(repo))
    registry.mkdir(parents=True, exist_ok=True)
    record = registry / ("a" * 32 + ".json")
    record.write_text(json.dumps({
        "run_id": run_id, "fire_id": "a" * 32, "repo_root": str(repo), "backend": "mistral", "executor": "headless",
        "caller_session_id": sid, "script_path": str(wrapper),
        "script_sha256": hashlib.sha256(wrapper.read_bytes()).hexdigest(),
        "artifact_dir": str(artifact_dir), "timeout_s": 10,
    }), encoding="utf-8")
    worker_replies = []
    halt_origins = []
    product_heads = []
    measurements = []
    git_measurements = []
    tracking = threading.local()
    popen = subprocess.Popen
    verifier = headless.verify_halt_contract
    verify_git = headless._verified_halt_commit

    def count_spawn(*args, **kwargs):
        if getattr(tracking, "spawns", None) is not None:
            tracking.spawns += 1
        return popen(*args, **kwargs)

    def measure(*args, **kwargs):
        if damage is None:
            tracking.spawns = 0
            started = time.process_time_ns()
            with pytest.raises(FileNotFoundError) as error:
                finalizer.verify_contract(args[1], args[4])
            assert Path(error.value.filename) == twin
            print(f"baseline staged leaf lstat: {(time.process_time_ns() - started) / 1e6:.3f} ms process time, "
                  f"{tracking.spawns} spawns")
            assert tracking.spawns == 0
        tracking.spawns = 0
        start = time.process_time_ns()
        try:
            return verifier(*args, **kwargs)
        finally:
            measurements.append(((time.process_time_ns() - start) / 1e6, tracking.spawns))
            tracking.spawns = None

    monkeypatch.setattr(subprocess, "Popen", count_spawn)
    monkeypatch.setattr(headless, "verify_halt_contract", measure)

    def measure_git(*args):
        tracking.spawns = 0
        start = time.process_time_ns()
        try:
            return verify_git(*args)
        finally:
            git_measurements.append(((time.process_time_ns() - start) / 1e6, tracking.spawns))
            tracking.spawns = None

    monkeypatch.setattr(headless, "_verified_halt_commit", measure_git)
    journal = headless._journal_event

    def record_event(event):
        label = event.get("options", {}).get("label")
        if label == "halt-commit":
            halt_origins.append(event["binding"]["script_path"])
            if damage == "binding":
                event["binding"] = {**event["binding"], "script_sha256": "0" * 64}
        elif label == "commit" and damage == "product-binding":
            event["binding"] = {**event["binding"], "depth": 0}
        response = event.get("result")
        if not product_heads and isinstance(response, dict) and response.get("committed") is False:
            product_heads.append(git("rev-parse", "HEAD"))
        if damage == "live-root" and response == {"committed": False}:
            assert twin.exists()
            root_script.write_bytes(root_script.read_bytes() + b"\n// drift")
        if isinstance(response, dict) and response.get("refused") == "no-credited-chunk-landed":
            worker_replies.append(response)
            assert response["committed"] is False
            assert not twin.exists() and run_token.is_live(repo, run_id)
            claim = run_token._read_rec(repo, run_id)
            assert claim.get("claimed_at")
            if damage == "stale-claim":
                claim["claimed_at"] = 1
            elif damage == "foreign-claim":
                claim["script_path"] = str(wrapper)
            if damage in {"stale-claim", "foreign-claim"}:
                run_token._record_path(repo, run_id).write_text(json.dumps(claim), encoding="utf-8")
            if damage == "root":
                root_script.write_bytes(root_script.read_bytes() + b"\n// drift")
            elif damage in {"scope", "scope-caught"}:
                marker.write_text(marker.read_text(encoding="utf-8").replace("a.txt", "b.txt"), encoding="utf-8")
        return journal(event)

    monkeypatch.setattr(headless, "_journal_event", record_event)

    vendor = f"""
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, {str(Path(headless.__file__).resolve().parents[3])!r})
# trap: the runner's allowlisted worker env drops PYTHONUSERBASE, so a quarantined HOME hides user-site packages.
sys.path.append({site.getusersitepackages()!r})
from coordinator_core.git.git_state import head_sha
from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import run_token

def log_script_open(event, args):
    if event == "open" and isinstance(args[0], str) and args[0].endswith(".workflow.mjs"):
        os.write(2, ("script-read " + args[0] + "\\n").encode())

sys.addaudithook(log_script_open)
prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
label = os.environ["COORDINATOR_WORKFLOW_AGENT_LABEL"]
damage = {damage!r}
if label == "halt-commit" and damage in ("forged-sha", "unrelated-commit"):
    reply = {{"committed": True, "sha": {base!r} if damage == "unrelated-commit" else "1" * 40}}
elif label == "halt-commit" and damage == "older-commit" and subprocess.run(
        ["git", "cat-file", "-e", "HEAD:{RECORD_DIR_ROOT}/{run_id}/halted.json"], stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0:
    reply = {{"committed": True, "sha": head_sha(Path.cwd()), "refused": "halt-write-indeterminate"}}
elif label == "commit" and damage in ("live-twin", "live-root"):
    if damage == "live-twin":
        twin = Path({str(twin)!r})
        twin.write_bytes(twin.read_bytes() + b"\\n// drift")
    reply = {{"committed": False}}
else:
    if label == "halt-commit" and damage == "already-landed":
        from coordinator_core.ops.dispatch_emit import test_leg_freshness
        stamp = test_leg_freshness.halt_stamp
        def stable_stamp(*args, **kwargs):
            return {{**stamp(*args, **kwargs), "current_head": {base!r}}}
        test_leg_freshness.halt_stamp = stable_stamp
    if label == "halt-commit" and damage == "receipt-indeterminate":
        def stalled_receipt(repo, run_id, token, script, landed, *, raise_on_stall=False):
            assert raise_on_stall
            raise run_token.HaltWriteIndeterminate("fixture-receipt", landed, started=True)
        run_token.note_halt_landing = stalled_receipt
    line, = (line for line in prompt.splitlines() if line.startswith("coordinator-invoke dispatch.land_run --params-file "))
    params, repo_arg = line.split(" --params-file ", 1)[1].split(" --repo ", 1)
    out, err, code = _dispatch_argv(["dispatch.land_run", "--params-file", params, "--repo", repo_arg,
                                    "--allow-unstamped-dispatch"],
                                   os.getcwd(), allow_warm=False)
    reply = json.loads(out)["result"]
    assert code == (1 if reply.get("error") else 0), (out, err)
print(json.dumps({{"type": "message", "role": "assistant", "sessionId": {sid!r},
                  "content": [{{"type": "text", "text": json.dumps(reply)}}]}}))
"""
    monkeypatch.setattr(runner, "_resolve_family_cli", lambda *args: [sys.executable, "-B", "-c", vendor])
    monkeypatch.setattr(runner, "_persona", lambda *args: "")
    monkeypatch.setattr(runner, "_mapped_model", lambda *args: "fixture-model")

    if damage == "missing-pin":
        def without_pin(event, repo, root, *args, **kwargs):
            return measure(event, repo, {k: v for k, v in root.items() if k != "script_sha256"}, *args, **kwargs)

        monkeypatch.setattr(headless, "verify_halt_contract", without_pin)

    result = headless.execute(record)
    assert (artifact_dir / "agents").is_dir(), result.get("error")
    agents = sorted((p for p in (artifact_dir / "agents").iterdir() if p.is_dir()), key=lambda path: int(path.name))
    processes = [json.loads((agent / "process.json").read_text(encoding="utf-8")) for agent in agents]
    visited = [process["label"] for process in processes]
    assert all(process["exit_code"] == 0 and process["pid"] != os.getpid() for process in processes), [
        (agent / "stderr.txt").read_text(encoding="utf-8") for agent in agents
    ]
    halt_requests = [agent.name for agent, process in zip(agents, processes) if process["label"] == "halt-commit"]
    assert invoked == ["dispatch.emit"]
    assert len(measurements) == (2 if damage in {"older-commit", "already-landed"} else 1), result.get("error")
    elapsed, spawns = measurements[0]
    assert all(count == 0 for _, count in measurements + git_measurements)
    print(f"halt broker verification: {elapsed:.3f} ms process time, {spawns} spawns")
    outcome = result.get("halt_commit_outcome")
    assert json.loads(record.read_text(encoding="utf-8"))["halt_commit_outcome"] == outcome
    assert token not in json.dumps(outcome)
    assert headless.fire.fire_status(record.stem, cwd=str(repo))["halt_commit_outcome"] == outcome
    drifted = damage in {"scope", "scope-caught", "live-twin"}
    # A refused product landing commits the run's own records, so the halt leg starts from there, not from `base`.
    product_head, = product_heads
    landed_by_product = git("diff", "--name-only", base, product_head).splitlines()
    assert all(path.startswith(f"{RECORD_DIR_ROOT}/") for path in landed_by_product), landed_by_product
    if damage in {None, "root", "scope"}:
        # A fresh source CLI process must discover the RPC without test imports.
        source = Path(headless.__file__).resolve().parents[3]
        command = [sys.executable, "-m", "coordinator_core.invoke", "headless.execute",
                   json.dumps({"fire_id": record.stem}), "--repo", str(repo), "--allow-unstamped-dispatch",
                   "--full-reply"]
        completed = subprocess.run(command, cwd=source, capture_output=True, text=True, timeout=10,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert completed.returncode == 0, (completed.stdout, completed.stderr)
        report = json.loads(completed.stdout)["result"]
        assert report == {**outcome, "state": "refused" if damage == "root" else "committed"}
    if damage in {None, "receipt-indeterminate", "already-landed"} or drifted:
        assert visited == ["commit"] + ["halt-commit"] * (2 if damage == "already-landed" else 1), result.get("error")
        assert halt_origins == [str(twin)] * len(halt_requests)
        for request_id in halt_requests:
            reads = (artifact_dir / "agents" / request_id / "stderr.txt").read_text(encoding="utf-8").splitlines()
            assert f"script-read {root_script}" in reads
            assert f"script-read {twin}" not in reads
        assert "result" in result, result.get("error")
        halt_reply = result["result"]["halt_commit"]
        assert halt_reply["committed"] is True, halt_reply
        assert len(git_measurements) == len(halt_requests)
        for elapsed, spawns in git_measurements:
            print(f"Git halt witness: {elapsed:.3f} ms process time, {spawns} spawns")
        sha = halt_reply["sha"]
        expected = {"fire_id": "a" * 32, "run_id": run_id, "request_id": halt_requests[-1],
                    "committed": True, "sha": sha}
        if drifted:
            drift = outcome["scope_drift"]
            assert drift["check"] in {"verify_contract", "verify_durable_scope"}
            assert drift["cause"] and ": " in drift["cause"], drift
            expected["scope_drift"] = drift
        else:
            assert "scope_drift" not in outcome
        assert outcome == expected
        assert "refused" not in outcome
        assert git("rev-parse", sha + "^") == product_head
        halt_blob = git("show", f"{sha}:{RECORD_DIR_ROOT}/{run_id}/halted.json")
        assert json.loads(halt_blob)["halted"] == "commit"
        assert json.loads(halt_blob)["reason"] == "no product chunk lands"
        if damage == "already-landed":
            assert halt_reply["already_landed"] is True
        if damage == "receipt-indeterminate":
            assert halt_reply["refused"] == land_run.HALT_WRITE_REFUSED
    elif damage in {"forged-sha", "unrelated-commit", "older-commit"}:
        assert visited == ["commit"] + ["halt-commit"] * (2 if damage == "older-commit" else 1)
        assert result["result"]["halt_commit"]["committed"] is False
        assert outcome == {"fire_id": "a" * 32, "run_id": run_id, "request_id": halt_requests[-1],
                           "committed": False, "refused": "halt-commit-unverified"}
        assert git("rev-parse", "HEAD^" if damage == "older-commit" else "HEAD") == product_head
    else:
        assert visited == (["retire"] if damage == "no-product" else ["commit"]), result
        assert result["state"] == "exited" and result["exit_code"] != 0
        assert outcome["refused"] == {"root": "halt-root-pin", "live-root": "halt-root-pin",
                                      "no-product": "halt-product-binding",
                                      "binding": "halt-staged-binding", "product-binding": "halt-product-binding",
                                      "missing-pin": "halt-root-pin",
                                      "stale-claim": "halt-product-binding", "foreign-claim": "halt-product-binding"}[damage]
        assert "refused_detail" not in outcome and "scope_drift" not in outcome
        assert git("rev-parse", "HEAD") == product_head
        assert run_id in result["halted_runs"]
        assert not result["halt_commits"]
    if worker_replies:
        assert worker_replies[0]["refused"] == "no-credited-chunk-landed", worker_replies[0]


def test_annotate_record_keeps_landed_verify_indeterminate_and_still_reclassifies_unsettled():
    record = {"fire_id": "f1", "state": "exited", "executor": "headless", "exit_code": 3,
              "outcome": "landed-verify-indeterminate", "outcome_basis": "product landed",
              "log_path": "/nonexistent/log"}
    kept = fire._annotate_record(record)
    assert kept["outcome"] == "landed-verify-indeterminate"
    assert kept["outcome_basis"] == "product landed"
    assert fire._annotate_record(kept)["outcome"] == "landed-verify-indeterminate"
    unsettled = fire._annotate_record({**record, "outcome": "unknown", "exit_code": None})
    assert unsettled["outcome_basis"] == "the child's log could not be read"


def test_fire_wait_resolves_unique_fire_by_run_id(registry, git_calls, tmp_path):
    put(registry, state="exited", outcome="clean", run_id="ask-run-1", landing={"committed": True, "sha": "cafe1234"})
    reply = wait._workflow_fire_wait({"run_id": "ask-run-1"}, repo_root=tmp_path)
    assert (reply["found"], reply["fire_id"], reply["run_id"], reply["commit_sha"]) == (
        True, "f1", "ask-run-1", "cafe1234"
    )
    assert git_calls == []


@pytest.fixture
def unfired_run(registry, tmp_path, monkeypatch):
    from coordinator_core import _settings_home
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.workflow_fire import authority

    common_dir = tmp_path / ".git"
    common_dir.mkdir(parents=True)
    (common_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    ml_dir = tmp_path / "machine-local"
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: ml_dir)
    monkeypatch.setattr(authority, "caller_principal", lambda cwd=None: {"session_id": "s1"})
    monkeypatch.setattr(authority, "fire_record_caller_session_id", lambda principal: principal.get("session_id"))

    tdir = wait._tokens_dir(common_dir, tmp_path)
    assert tdir is not None
    tdir.mkdir(parents=True)
    (tdir / "ask-run-2.json").write_text(json.dumps({"run_id": "ask-run-2", "session_id": "s1",
                                                     "minted_at": time.time(), "script_path": "scratch/warp/ask-run-2.workflow.mjs"}), encoding="utf-8")
    stage_dir = ask_contract.record_dir(tmp_path, "ask-run-2")
    return common_dir, stage_dir


def _write_initial_stage(stage_dir, *, stage="staged", **extra):
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "run-stage.json").write_text(json.dumps({
        "stage": stage, "submitter_session_id": "s1", "last_activity_at": "2020-01-01T00:00:00Z", **extra,
    }), encoding="utf-8")
    sub = stage_dir.parents[2] / "scratch" / "warp" / stage_dir.name / "submission.json"
    sub.parent.mkdir(parents=True, exist_ok=True)
    sub.write_text(json.dumps({"run_id": stage_dir.name, "session_id": "s1", "tool_use_id": None,
                               "transcript_path": None, "script_path": f"scratch/warp/{stage_dir.name}.workflow.mjs"}))
    (sub.parent.parent / f"{stage_dir.name}.workflow.mjs").write_text("// initial launcher")
    return sub


def test_fire_wait_reports_owned_unfired_run_under_common_dir_and_token_before_stage(unfired_run, monkeypatch):
    from coordinator_core.ops.workflow_fire import authority

    common_dir, stage_dir = unfired_run

    # 1. Before detached emit creates run-stage.json, live token reports pending under common_dir (.git)
    by_id = wait._workflow_fire_wait({"run_id": "ask-run-2"}, repo_root=common_dir)
    assert (by_id["found"], by_id["state"], by_id["run_id"], by_id["fire_id"]) == (True, "pending", "ask-run-2", None)
    assert by_id["run_view"]["stage"] == "minted" and by_id["run_view"]["phase"] == "emitting"

    # Bare workflow.fire_wait {} also discovers the caller's sole unfired token
    own = wait._workflow_fire_wait({}, repo_root=common_dir)
    assert (own["found"], own["state"], own["run_id"]) == (True, "pending", "ask-run-2")

    # 2. Once run-stage.json exists in the worktree, common_dir (.git) still resolves it
    _write_initial_stage(stage_dir, stage="minted")
    assert wait._workflow_fire_wait({}, repo_root=common_dir)["state"] == "never_started"
    _write_initial_stage(stage_dir)
    staged = wait._workflow_fire_wait({"run_id": "ask-run-2"}, repo_root=common_dir)
    assert (staged["found"], staged["state"], staged["run_view"]["stage"]) == (True, "never_started", "staged")
    assert "never started" in staged["reason"]
    assert 'coordinator-invoke dispatch.minted_run \'{"run_id":"ask-run-2","action":"start","initial_only":true}\'' in staged["reason"]

    # 3. Foreign caller session fails closed with no mutation
    monkeypatch.setattr(authority, "caller_principal", lambda cwd=None: {"session_id": "s-other"})
    denied = wait._workflow_fire_wait({"run_id": "ask-run-2"}, repo_root=common_dir)
    assert denied["found"] is False and "not owned" in denied["reason"]


def test_live_emit_beyond_mint_grace_and_reminted_initial_token(unfired_run):
    import os

    common, rd = unfired_run
    tdir = wait._tokens_dir(common, common.parent)
    token_file = tdir / f"{rd.name}.json"
    token = json.loads(token_file.read_text())
    token.update(minted_at=time.time() - 60, prior=[{"script_path": token["script_path"], "sha256": "prior"}])
    token_file.write_text(json.dumps(token))
    emitting = tdir / "emitting"
    emitting.mkdir()
    holder = emitting / token_file.name
    holder.write_text(json.dumps({"run_id": rd.name, "kind": "first-submit", "pid": os.getpid()}))
    for params in ({}, {"run_id": rd.name}):
        assert wait._workflow_fire_wait(params, repo_root=common)["state"] == "pending"
    _write_initial_stage(rd, stage="minted")
    for params in ({}, {"run_id": rd.name}):
        reply = wait._workflow_fire_wait(params, repo_root=common)
        assert reply["state"] == "pending"
        assert reply["reason"] is None and reply["run_view"]["next_action"] is None
    holder.unlink()
    for params in ({}, {"run_id": rd.name}):
        assert wait._workflow_fire_wait(params, repo_root=common)["state"] == "never_started"


@pytest.mark.parametrize("params", [{}, {"run_id": "ask-run-2"}])
def test_raw_warm_wait_returns_ready_receipt(unfired_run, params):
    from coordinator_core.session import core

    common, rd = unfired_run
    _write_initial_stage(rd)
    with core.warm_served_request():
        response = asyncio.run(ipc.dispatch_message({
            "jsonrpc": "2.0", "id": 1, "method": "workflow.fire_wait", "params": params,
            "_origin_worktree": str(common.parent),
        }))
    assert response["result"]["state"] == "never_started"
    assert "never started" in response["result"]["reason"]


@pytest.mark.parametrize("case", ["native", "halted", "halted_resume", "resume", "malformed_resume", "cancelled",
                                  "terminal", "malformed_stage", "missing_submission", "empty_submission", "empty_script",
                                  "driver", "handoff", "ambiguous", "fire_intake", "foreign", "token_only_halt",
                                  "resume_lineage", "scratch_halt", "plan_started", "unreadable_registry",
                                  "expired_token", "incomplete_token", "incomplete_staged_token",
                                  "superseded", "no_script", "dead_emit", "refire_emit", "resume_token"])
def test_unfired_wait_excludes_contrary_evidence(unfired_run, registry, monkeypatch, case):
    from coordinator_core.ops.dispatch_emit import staged_stall

    common, rd = unfired_run
    sub = _write_initial_stage(rd)
    if case == "native":
        sub.write_text(json.dumps({**json.loads(sub.read_text()), "tool_use_id": "toolu_1"}))
    elif case in ("halted", "halted_resume", "cancelled", "token_only_halt", "superseded"):
        (rd / "halted.json").write_text(json.dumps({"halted": "cancelled" if case == "cancelled" else "halted"}))
        if case == "token_only_halt":
            (rd / "run-stage.json").unlink()
    if case in ("halted_resume", "resume", "malformed_resume"):
        (rd / "refire-pending.json").write_text("bad" if case == "malformed_resume" else json.dumps({
            "script_path": "scratch/warp/resume-ask-run-2-a.workflow.mjs", "kind": "resume", "launched_at": 1.0,
        }))
    elif case == "terminal":
        _write_initial_stage(rd, stage="landed")
    elif case == "malformed_stage":
        (rd / "run-stage.json").write_text("{}")
    elif case == "missing_submission":
        sub.unlink()
    elif case == "empty_submission":
        sub.write_text("{}")
    elif case == "empty_script":
        sub.write_text(json.dumps({**json.loads(sub.read_text()), "script_path": ""}))
    elif case == "driver":
        _write_initial_stage(rd, driver_session_ids=["s1"])
    elif case == "handoff":
        monkeypatch.setattr(staged_stall, "native_handoff_attached", lambda *a: True)
    elif case == "ambiguous":
        for fid in ("f1", "f2"):
            (registry / f"{fid}.json").write_text(json.dumps({"fire_id": fid, "run_id": rd.name, "state": "running"}))
    elif case == "fire_intake":
        (rd / "fire-intake.json").write_text("{}")
    elif case == "foreign":
        _write_initial_stage(rd, submitter_session_id="other")
    elif case == "resume_lineage":
        (rd / "run.json").write_text(json.dumps({"resumed_from": "older-run"}))
    elif case == "scratch_halt":
        (sub.parent / "halted.json").write_text("{}")
    elif case == "plan_started":
        _write_initial_stage(rd, plan_started_at="2020-01-01T00:00:00Z")
    elif case == "unreadable_registry":
        (registry / "unknown.json").write_text("bad JSON")
    elif case in ("no_script", "dead_emit", "refire_emit"):
        (sub.parent.parent / f"{rd.name}.workflow.mjs").unlink()
        (rd / "run-stage.json").unlink()
        sub.unlink()
        if case != "no_script":
            import os
            tdir = wait._tokens_dir(common, common.parent)
            emitting = tdir / "emitting"
            emitting.mkdir()
            (emitting / f"{rd.name}.json").write_text(json.dumps({
                "run_id": rd.name, "kind": "refire" if case == "refire_emit" else "first-submit",
                "pid": os.getpid(), "exit": {"code": 1} if case == "dead_emit" else None,
            }))
        else:
            token = wait._tokens_dir(common, common.parent) / f"{rd.name}.json"
            token.write_text(json.dumps({**json.loads(token.read_text()), "minted_at": time.time() - 60}))
    elif case == "resume_token":
        token = wait._tokens_dir(common, common.parent) / f"{rd.name}.json"
        token.write_text(json.dumps({**json.loads(token.read_text()), "launcher_id": "resume-older"}))
    elif case in ("expired_token", "incomplete_token", "incomplete_staged_token"):
        if case != "incomplete_staged_token":
            (rd / "run-stage.json").unlink()
            sub.unlink()
        token = wait._tokens_dir(common, common.parent) / f"{rd.name}.json"
        record = json.loads(token.read_text())
        if case == "expired_token":
            record["minted_at"] = 1
        else:
            record.pop("script_path")
        token.write_text(json.dumps(record))
    for params in ({}, {"run_id": rd.name}):
        reply = wait._workflow_fire_wait(params, repo_root=common)
        assert reply["found"] is False
        assert "dispatch.minted_run" not in reply["reason"]


def test_verified_fire_precedes_halt_and_resume_evidence(unfired_run, registry):
    common, rd = unfired_run
    _write_initial_stage(rd)
    (rd / "halted.json").write_text("{}")
    (rd / "refire-pending.json").write_text("{}")
    put(registry, run_id=rd.name, caller_session_id="s1")
    for params in ({}, {"run_id": rd.name}):
        reply = wait._workflow_fire_wait(params, repo_root=common)
        assert (reply["found"], reply["state"], reply["fire_id"]) == (True, "running", "f1")
