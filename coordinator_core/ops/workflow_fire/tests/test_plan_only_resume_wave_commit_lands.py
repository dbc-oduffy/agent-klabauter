"""A plan-only `--only-incomplete` resume, emitted and fired through `workflow.fire`, owns a live run
record, and its wave checkpoint lands an edit to a tracked file through `ceremony.commit_v2`."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.dispatch_emit import cli, run_token, run_write_prints
from coordinator_core.ops.workflow_fire import authority, fire, headless, op
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "verified-test-em"
PLAN = "docs/plans/p.md"
TARGET = "src/mod.py"
BASE_TEXT = "".join(f"line{i}\n" for i in range(1, 11))
SCRIPTS = ["p.workflow.mjs", "state/mise-inventory/20261219T120000-capped-recovery.workflow.mjs"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def _plan(c1_declares_target: bool) -> str:
    c1_writes = f"docs/x/C1.md, {TARGET}" if c1_declares_target else "docs/x/C1.md"
    rows = (
        f"- id: C1\n  title: tC1\n  change_kind: doc-edit\n  surface: docs/x/C1.md\n  writes: [{c1_writes}]\n"
        "  queue_scope: project\n  disposition: coded\n  body: |\n    Do C1.\n"
        f"- id: C2\n  title: tC2\n  change_kind: code-edit\n  surface: {TARGET}\n  writes: [{TARGET}]\n"
        "  queue_scope: project\n  disposition: open\n  body: |\n    Do C2.\n"
    )
    return f'---\ntitle: "p"\nsizing_object: null\n---\n\n# p\n\n## Goal\n\ng\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n'


class World:
    def __init__(self, root: Path, registry: Path, calls: list, monkeypatch) -> None:
        self.root, self.registry, self.calls, self.monkeypatch = root, registry, calls, monkeypatch

    def become_session(self) -> None:
        """The committing session: set after emit, whose host-agent check refuses a resumed session id."""
        self.monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
        self.monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        self.monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        session_core.init(SESSION, cwd=str(self.root))

    def emit(self, script_rel: str) -> Path:
        out = self.root / script_rel
        out.parent.mkdir(parents=True, exist_ok=True)
        task_output = self.root.parent / "task-output.json"
        task_output.write_text(
            json.dumps({"next_action": {"kind": "land_run", "params": {"incomplete_chunks": ["C2"]}}}),
            encoding="utf-8",
        )
        code = cli.main(["--plan", str(self.root / PLAN), "--only-incomplete", str(task_output), "--out", str(out)])
        assert code == cli.EXIT_OK
        receipt = json.loads(Path(f"{out}.emitted.json").read_text(encoding="utf-8"))
        assert receipt["plan_relpath"] == PLAN
        return out

    def fire(self, script: Path) -> dict:
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        reply = op._workflow_fire({"script_path": str(script), "expected": digest, "executor": "headless",
                                   "backend": "codex"}, self.root)
        assert reply.get("fire_id"), reply
        return fire._read_record(fire._record_path(self.registry, reply["fire_id"]))

    def live(self) -> list:
        return [r for r in run_token.live_records(self.root) if r.get("session_id") == SESSION]

    def message(self, script: Path) -> str:
        text = script.read_text(encoding="utf-8")
        plan = re.search(r"Checkpoint-Plan: ([^\\\"'\s]+)", text).group(1)
        base = re.search(r"let _runBase = ['\"]([0-9a-f]{40})['\"]", text).group(1)
        return f"checkpoint(wave 1): 1 rows \u2014 C2\n\nCheckpoint-Plan: {plan}\nCheckpoint-Base: {base}\nCheckpoint-Not-Landed: run-open\n"

    def edit(self, marker: str) -> None:
        lines = BASE_TEXT.splitlines(keepends=True)
        lines[4] = f"{marker}\n"
        (self.root / TARGET).write_bytes("".join(lines).encode())

    def commit(self, script: Path) -> dict:
        self.become_session()
        params = {"paths": [TARGET], "skip_missing": True, "gone_tracked_as_deleted": True,
                  "message": self.message(script)}
        return commit_v2._handler(params, repo_root=self.root / ".git")


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    from coordinator_core.install.engine_root_for_install import InstallEngineRoot

    c1_declares = getattr(getattr(request.node, "callspec", None), "params", {}).get("c1_declares", False)
    root = tmp_path / "repo"
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "src").mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    (root / PLAN).write_text(_plan(c1_declares), encoding="utf-8")
    (root / TARGET).write_bytes(BASE_TEXT.encode())
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    monkeypatch.chdir(root)
    monkeypatch.delenv("COORDINATOR_DOOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr("coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install",
                        lambda: InstallEngineRoot("published", tmp_path, None))
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    registry = tmp_path / "fires"
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *a: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "build_fire_env", lambda: {})
    monkeypatch.setattr(fire, "write_fire_intake", lambda *a, **k: None)
    monkeypatch.setattr(fire.time, "sleep", lambda *a: None)
    monkeypatch.setattr(headless.backend_preflight, "preflight", lambda _b: {"status": "ok"})
    calls: list = []

    real_popen = subprocess.Popen

    class Child:
        pid = 424242

        def poll(self) -> None:
            return None

    def popen(*args, **kwargs):
        if hasattr(kwargs.get("stdout"), "name"):
            calls.append(kwargs)
            return Child()
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(headless.subprocess, "Popen", popen)
    return World(root, registry, calls, monkeypatch)


def _assert_lands(world: World, script: Path, record: dict, marker: str, *, print_write: bool | None) -> None:
    live = world.live()
    assert [r["run_id"] for r in live] == [record["plan_run_id"]]
    message = world.message(script)
    assert checkpoint_hunks.checkpoint_run_id(world.root, message, SESSION) == record["plan_run_id"]
    world.edit(marker)
    world.become_session()
    if print_write:
        recorded = run_write_prints.record_write(world.root, SESSION, "agent-1", str(world.root / TARGET))
        assert recorded == record["plan_run_id"]
    result = world.commit(script)
    assert result["committed"] is True, result
    assert "checkpoint_withheld_paths" not in result and "checkpoint_run_unresolved" not in result, result
    assert marker in _git(world.root, "show", f"HEAD:{TARGET}")


@pytest.mark.parametrize("script_rel", SCRIPTS, ids=["plain-path", "mise-inventory-path"])
@pytest.mark.parametrize(
    "c1_declares, printed",
    [(False, True), (False, False), (True, True)],
    ids=["printed", "unprinted", "printed-c1-also-declares"],
)
def test_plan_only_resume_fire_mints_a_run_and_its_first_wave_lands_a_tracked_edit(
    world, script_rel, c1_declares, printed
):
    script = world.emit(script_rel)
    record = world.fire(script)

    assert record["plan_run_id"] and record.get("run_id") is None
    assert len(world.calls) == 1
    _assert_lands(world, script, record, "EDIT-ONE", print_write=printed)


def test_second_resume_after_the_first_fire_exited_lands_its_edit(world):
    first_script = world.emit(SCRIPTS[0])
    first = world.fire(first_script)
    first_path = fire._record_path(world.registry, first["fire_id"])
    headless._save_record(first_path, {**first, "state": "exited", "exit_code": 0})
    assert world.live() == []

    second_script = world.emit(SCRIPTS[1])
    second = world.fire(second_script)

    assert second["plan_run_id"] != first["plan_run_id"]
    _assert_lands(world, second_script, second, "EDIT-TWO", print_write=True)


def test_two_live_fires_of_one_plan_withhold_the_tracked_edit_and_name_both_runs(world):
    first_script, second_script = world.emit(SCRIPTS[0]), world.emit(SCRIPTS[1])
    first, second = world.fire(first_script), world.fire(second_script)
    ids = {first["plan_run_id"], second["plan_run_id"]}
    assert len(ids) == 2 and {r["run_id"] for r in world.live()} == ids
    head = _git(world.root, "rev-parse", "HEAD").strip()
    world.edit("EDIT-BOTH")

    result = world.commit(first_script)

    assert result.get("committed") is not True
    unresolved = result["checkpoint_run_unresolved"]
    assert set(unresolved["candidates"]) == ids
    assert all(run_id in unresolved["reason"] for run_id in ids)
    assert result["checkpoint_withheld_paths"] == [TARGET]
    assert _git(world.root, "rev-parse", "HEAD").strip() == head
    assert "EDIT-BOTH" in (world.root / TARGET).read_text()
