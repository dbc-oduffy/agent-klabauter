"""A queued submission releases and fires itself through the real doors: the submit hook, engine_ask.submit,
the warm drain trigger and the idle tick. Only the launchers and the emit (a full sizing's worth of work) are faked."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops.dispatch_emit import live_run_index, requirements_ledger, run_token, stage_wait_status
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import backend_preflight
from coordinator_core.ops.workflow_fire import fire as fire_registry
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.warm import recovery_roots, server

OPERATING_GUIDE = "state/sizings/2026-11/2026-11-30-em-operating-guide-42cf4c.yaml"
CUTOVER = "state/sizings/2026-11/2026-11-29-fleet-agents-md-cutover-3ce26d.yaml"
THIRD = "state/sizings/2026-11/2026-11-30-chain-third-77aa01.yaml"


class Box:
    """A fixture repo with the launchers stubbed: `fires` lists each launch as (backend, run_id)."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch):
        self.root, self.fires, self.fail, self.clock = root, [], 0, time.time()
        self.emit_delay, self.real_emit, self.emits = 0.0, hook._default_emit, 0
        self.trigger = server._DrainTrigger()
        monkeypatch.setattr(recovery_roots, "idle_eligible", lambda root: True)
        monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
        monkeypatch.setattr(drain, "_refresh_commits_in_background", lambda r: held.refresh_commits(r, now=self.clock))
        monkeypatch.setattr(hook, "_default_emit", self._emit)
        monkeypatch.setattr(fire_registry, "fire_workflow", self._claude_fire)
        monkeypatch.setattr(backend_preflight, "preflight", lambda backend: {"status": "ok"})
        monkeypatch.setattr(headless, "_worker_engine_root", lambda: self.root)
        monkeypatch.setattr(headless.backend_preflight, "preflight", lambda backend: {"status": "ok"})
        monkeypatch.setattr(headless, "_spawn_worker", self._spawn_headless)
        monkeypatch.setattr(fire_registry, "_LIVENESS_POLL_ATTEMPTS", 1)

    def _emit(self, params: dict, root: Path) -> dict:
        self.emits += 1
        time.sleep(self.emit_delay)
        run_id = run_token.new_ask_run_id()
        script = Path(root) / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        (Path(root) / RUN_DIR_ROOT / run_id).mkdir(parents=True, exist_ok=True)
        (Path(root) / RECORD_DIR_ROOT / run_id).mkdir(parents=True, exist_ok=True)
        script.write_text(f"// {run_id}\n", encoding="utf-8")
        from coordinator_core.ops.dispatch_emit.op import SUBMITTED_EM_ROUTE
        from coordinator_core.ops.workflow_fire.receipt import write_fire_receipt

        route = SUBMITTED_EM_ROUTE.get()
        if route is not None:
            requirements_ledger.start(Path(root), run_id, session_id=params.get("session_id"),
                                      verified_em_route=route)
        write_fire_receipt(script)
        run_token.mint(Path(root), run_id, str(script), session_id=params.get("session_id"))
        return {"path": str(script), "run_id": run_id, "fire_args": {"runToken": "t"}}

    def _claude_fire(self, script_path, **kw) -> dict:
        self.fires.append(("claude", kw["run_id"]))
        return {"fire_id": f"claude-{kw['run_id']}", "state": "running", "execution_started": True}

    def _spawn_headless(self, command, **kwargs):
        if self.fail:
            self.fail -= 1
            raise OSError("worker creation refused before the start gate")
        record_path = Path(command[-1])
        initial = fire_registry._read_record(record_path)
        self.fires.append((initial["backend"], initial["run_id"]))

        class Child:
            pid = os.getpid()

            def poll(self):
                current = fire_registry._read_record(record_path)
                fire_registry._write_record(record_path, {
                    **current, "execution_started": True, "state": "exited", "exit_code": 0,
                })
                return 0

        return Child()

    def tick(self, now: float = None) -> bool:
        """One idle tick: the held pass, which forces the drain trigger for a released entry or a due retry."""
        if now is None:
            return drain.held_tick([self.root], lambda r: self.trigger.maybe_drain(r, force=True))
        return drain.held_tick([self.root], lambda r: drain.run(str(r), now=now), now=now)

    def submit(self, args: dict, session: str = "s1") -> dict:
        payload = {
            "tool_name": "Workflow", "cwd": str(self.root), "session_id": session,
            "queue_fire": {
                "backend": "claude", "executor": "claude",
                "verified_em_route": {"version": 1, "session_id": session, "provider": "claude"},
            },
            "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": args},
        }
        from unittest.mock import patch

        principal = authority.Principal(session, "em", {})
        with patch.object(authority, "require_queue_authority", return_value=principal):
            return hook.evaluate(payload)["hookSpecificOutput"]


    def dispatch(self, params: dict) -> dict:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit", "params": params, "_origin_worktree": str(self.root)}
        reply = asyncio.run(dispatch_message(msg))
        assert "result" in reply, reply
        return reply["result"]

    def live_run(self, writes: tuple = ()) -> str:
        """A run another session works: its token is live, and it names `writes` in the live-run index."""
        run_id = self._emit({}, self.root)["run_id"]
        if writes:
            live_run_index.stage(self.root, run_id, set(writes), minted_at=1.0)
        return run_id

    def status(self, spool_id: str) -> dict:
        return stage_wait_status.stage_wait_status({"spool_id": spool_id}, self.root)

    def fired_runs(self, backend: str = None) -> list:
        return [run for who, run in self.fires if backend in (None, who)]


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-C", str(root), *args],
        check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def box(tmp_path, monkeypatch) -> Box:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    for rel in (OPERATING_GUIDE, CUTOVER, THIRD):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"deliverable_id: dlv-{Path(rel).stem}\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return Box(root, monkeypatch)


@pytest.fixture
def em(monkeypatch):
    state = {"role": "em", "provider": "codex"}
    monkeypatch.setattr(
        authority, "caller_principal",
        lambda *_: authority.Principal("sess-1", state["role"], {"COORDINATOR_AGENT_VENDOR": state["provider"]}),
    )
    return state


def test_the_operating_guide_case_waits_for_the_live_run_then_fires_itself_with_no_session(box):
    blocker = box.live_run()
    reply = box.submit({"sizing": OPERATING_GUIDE, "after_run": {"run_id": blocker}})
    spool_id = reply["queued"]["spool_id"]
    assert f"QUEUED as {spool_id} behind {blocker}" in reply["additionalContext"]
    assert box.tick() is True and box.fires == []
    waiting = box.status(spool_id)
    assert waiting["status"] == "held" and waiting["blockers"] == [{"kind": "run_end", "ref": blocker, "state": "live"}]
    run_token.consume(box.root, blocker)
    assert box.status(spool_id)["status"] == "ready"
    assert box.tick() is True
    assert len(box.fires) == 1 and box.fires[0][0] == "claude"
    done = box.status(spool_id)
    assert done["status"] == "fired" and done["run_id"] == box.fires[0][1] and done["fire_attempts"] == 1
    minted, _ = record.read_entry(record.entry_path(str(box.root), spool_id, record.MINTED_SUFFIX))
    assert minted["execution_started"] is True
    assert box.tick() is False and len(box.fires) == 1


def test_the_agents_md_cutover_case_stays_held_on_an_edit_and_is_released_by_the_hand_commit(box):
    path = "state/sizings/2026-11/2026-11-29-fleet-agents-md-cutover-3ce26d.yaml"
    reply = box.submit({"sizing": CUTOVER, "after_run": {"kind": "commit_landed", "ref": path}})
    spool_id = reply["queued"]["spool_id"]
    assert box.tick() is True and box.status(spool_id)["status"] == "held"
    (box.root / path).write_text("deliverable_id: edited\n", encoding="utf-8")
    box.clock += 120.0
    assert box.tick() is True and box.fires == []
    assert box.status(spool_id)["blockers"][0]["state"] == "live"
    _git(box.root, "add", path)
    _git(box.root, "commit", "-q", "-m", "hand-landed cutover")
    box.clock += 120.0
    assert box.tick() is True
    assert len(box.fires) == 1
    assert box.status(spool_id)["status"] == "fired"


@pytest.mark.parametrize("backend", ["codex", "claude", "muse"])
def test_the_operating_guide_case_through_engine_ask_submit_fires_on_the_callers_own_backend(box, em, backend):
    em["provider"] = backend
    blocker = box.live_run()
    result = box.dispatch(
        {"sizing": OPERATING_GUIDE, "after_run": {"run_id": blocker}}
    )
    assert result["queued"] is True
    spool_id = result["spool_id"]
    assert result["fire_state"] == "blocked" and result["fire_id"] is None
    assert "run_id" not in result and "fire" not in result
    accepted, _ = record.read_entry(record.entry_path(str(box.root), spool_id))
    assert "fired" not in accepted and "execution_started" not in accepted
    assert accepted["fire"]["verified_em_route"] == {
        "version": 1, "session_id": "sess-1", "provider": backend,
    }
    assert box.fires == []
    assert box.tick() is True and box.fires == []
    run_token.consume(box.root, blocker)
    assert box.tick() is True
    done = box.status(spool_id)
    assert [who for who, _ in box.fires] == [backend], done.get("fire_failed")
    assert done["status"] == "fired" and done["run_id"] == box.fires[0][1]
    minted, _ = record.read_entry(record.entry_path(str(box.root), spool_id, record.MINTED_SUFFIX))
    assert minted["execution_started"] is True
    assert box.tick() is False and len(box.fires) == 1


def test_queued_worker_reroute_keeps_the_original_em(box, em):
    em["provider"] = "claude"
    constraint = box.root / ".coordinator" / "worker-families.json"
    constraint.parent.mkdir()
    constraint.write_text('{"forbid":["claude"]}', encoding="utf-8")
    blocker = box.live_run()
    reply = box.dispatch({"sizing": OPERATING_GUIDE, "after_run": {"run_id": blocker}})
    assert reply["queued"] and reply["worker_family_rerouted"]["to"] == "codex"
    assert box.tick() is True and box.fires == []
    run_token.consume(box.root, blocker)
    assert box.tick() is True
    [(backend, run_id)] = box.fires
    assert backend == "codex"
    saved = requirements_ledger.read_run(requirements_ledger.run_dir(box.root, run_id))
    assert requirements_ledger.verified_route(saved) == {
        "version": 1, "session_id": "sess-1", "provider": "claude", "worker_provider": "codex",
    }


def test_tampered_held_route_has_no_mint_or_launch(box, em):
    blocker = box.live_run()
    result = box.dispatch({"sizing": OPERATING_GUIDE, "after_run": {"run_id": blocker}})
    path = record.entry_path(str(box.root), result["spool_id"])
    header, payload = record.read_entry(path)
    header["fire"]["verified_em_route"]["provider"] = "claude"
    drain._rewrite(path, header, payload)
    run_token.consume(box.root, blocker)

    assert box.tick() is True
    assert box.fires == []
    assert box.emits == 1  # Only the original blocker was minted.


def test_unidentified_em_has_no_queue_acceptance_or_launch(box, em):
    em["role"] = "unknown"
    result = box.dispatch({"sizing": OPERATING_GUIDE})

    assert result["refused"] == "bad-request" and result["routing_status"] == "routing-unresolved"
    header, _ = record.read_entry(record.entry_path(str(box.root), result["spool_id"]))
    assert header["reason"] == "identity-unresolved" and not header.get("queued")
    box.tick()
    assert box.emits == 0 and box.fires == []
    drain.run(str(box.root))
    header, _ = record.read_entry(record.entry_path(str(box.root), result["spool_id"]))
    assert not header.get("attempts"), "an entry no attempt can mint is not tried again and again"


@pytest.mark.parametrize("backend", ["codex", "claude"])
def test_sessionless_fire_of_a_recovered_mint_uses_the_published_route(box, backend):
    run_id = box.live_run()
    requirements_ledger.bind_verified_route(box.root, run_id, {
        "version": 1, "session_id": "original-em", "provider": backend,
    })

    handle = drain._default_fire(box.root, run_id)

    assert box.fires == [(backend, run_id)]
    assert handle["execution_started"] is True


def test_an_overlap_submission_with_no_after_run_queues_and_fires_when_the_live_run_ends(box):
    blocker = box.live_run(writes=("pkg/mod.py",))
    reply = box.submit({"sizing": CUTOVER, "writes": ["pkg/mod.py"]})
    spool_id = reply["queued"]["spool_id"]
    assert reply["queued"]["blockers"] == [{"kind": "run_end", "ref": blocker}]
    assert "Resubmit when" not in str(reply)
    assert box.tick() is True and box.fires == []
    run_token.consume(box.root, blocker)
    assert box.tick() is True
    assert len(box.fires) == 1 and box.status(spool_id)["status"] == "fired"


def test_a_chain_submitted_together_fires_in_order(box):
    first = hook._spool_envelope(
        {"tool_name": "Workflow", "cwd": str(box.root), "session_id": "s1", "tool_use_id": "chain-a",
         "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": OPERATING_GUIDE}}},
        box.root, "dispatch-timeout",
    )
    a = next(s for s in record.list_pending(str(box.root)))
    assert first is not None
    b = box.submit({"sizing": CUTOVER, "after_run": {"run_id": f"spool:{a}"}})["queued"]["spool_id"]
    c = box.submit({"sizing": THIRD, "after_run": {"run_id": f"spool:{b}"}})["queued"]["spool_id"]
    box.trigger.maybe_drain(box.root)
    assert len(box.fires) == 1 and box.status(b)["status"] == "held" and box.status(c)["status"] == "held"
    run_a = box.fires[0][1]
    assert box.tick() is True and len(box.fires) == 1
    run_token.consume(box.root, run_a)
    assert box.tick() is True
    assert len(box.fires) == 2 and box.status(c)["status"] == "held"
    run_b = box.fires[1][1]
    assert box.status(b)["run_id"] == run_b
    run_token.consume(box.root, run_b)
    assert box.tick() is True
    assert [run for _, run in box.fires][:2] == [run_a, run_b] and len(box.fires) == 3
    assert box.status(c)["status"] == "fired"


@pytest.mark.parametrize("backend", ["codex", "claude"])
def test_five_proven_unstarted_launches_keep_the_entry_and_the_sixth_fires_it_once(box, em, backend, monkeypatch):
    monkeypatch.setattr(headless, "_halt_failed_fire", lambda *a, **k: None)  # pins the drain's retry count, not the fire's own halt
    em["provider"] = backend
    blocker = box.live_run()
    result = box.dispatch({"sizing": OPERATING_GUIDE, "after_run": {"run_id": blocker}})
    spool_id = result["spool_id"]
    run_token.consume(box.root, blocker)
    box.fail = 5
    moment = time.time()
    for attempt in range(1, 6):
        assert box.tick(now=moment) is True and box.fires == []
        status = box.status(spool_id)
        assert status["status"] == "ready" and status["fire_attempts"] == attempt and status["fire_failed"], status.get("fire_failed")
        stage_dir = box.root / RECORD_DIR_ROOT / status["run_id"]
        write_run_stage_at(stage_dir, "minted", session_id="sess-1")
        os.utime(stage_dir, (moment - 5000, moment - 5000))
        moment += 301.0
    assert box.tick(now=moment) is True
    done = box.status(spool_id)
    assert box.fires == [(backend, done["run_id"])]
    assert done["status"] == "fired" and done["fire_attempts"] == 6 and done["fire_failed"] is None
    assert box.tick(now=moment + 301.0) is False and len(box.fires) == 1


def test_a_bare_ask_queued_behind_a_live_run_fires_itself_when_the_run_ends(box):
    blocker = box.live_run()
    spool_id = box.submit({"ask": "do the thing", "source": "pm", "after_run": {"run_id": blocker}})["queued"]["spool_id"]
    run_token.consume(box.root, blocker)
    box.tick()
    assert len(box.fires) == 1 and box.status(spool_id)["status"] == "fired"


def test_a_slow_emit_inside_a_release_yields_no_deferred_script_and_one_fire(box, monkeypatch):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "0.6")
    blocker = box.live_run()
    spool_id = box.submit({"ask": "slow thing", "source": "pm", "after_run": {"run_id": blocker}})["queued"]["spool_id"]
    run_token.consume(box.root, blocker)
    box.emit_delay, before = 1.5, box.emits
    box.tick()
    assert box.emits == before + 1 and len(box.fires) == 1 and box.status(spool_id)["status"] == "fired"
    assert list((box.root / "scratch" / "warp").glob("defer-*")) == []
    assert box.fires[0][1] == box.status(spool_id)["run_id"]


def test_an_emit_overrunning_the_release_wait_is_refused_and_retried_never_spooled_or_deferred(box, monkeypatch):
    monkeypatch.setattr(hook, "RELEASE_EMIT_WAIT_S", 0.3)
    monkeypatch.setattr(hook, "_RELEASE_ANSWER_MARGIN_S", 0.5)
    blocker = box.live_run()
    spool_id = box.submit({"ask": "stuck thing", "source": "pm", "after_run": {"run_id": blocker}})["queued"]["spool_id"]
    run_token.consume(box.root, blocker)
    box.emit_delay = 1.0
    box.tick()
    assert box.fires == []
    assert record.list_pending(str(box.root)) == [spool_id]
    assert list((box.root / "scratch" / "warp").glob("defer-*")) == []
    assert [p.name for p in (box.root / "scratch" / "warp").glob("spooled-*.workflow.mjs")] == [
        f"spooled-{spool_id}.workflow.mjs"
    ]


def test_a_release_through_the_real_default_emit_leaves_a_run_dir_and_a_script(box, monkeypatch):
    monkeypatch.setattr(hook, "_default_emit", box.real_emit)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    blocker = box.live_run()
    spool_id = box.submit({"ask": "do the real thing", "source": "pm", "after_run": {"run_id": blocker}})["queued"]["spool_id"]
    run_token.consume(box.root, blocker)
    box.tick()
    done = box.status(spool_id)
    assert done["status"] == "fired" and len(box.fires) == 1
    run_id = done["run_id"]
    assert (box.root / RUN_DIR_ROOT / run_id).is_dir()
    assert (box.root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file()
