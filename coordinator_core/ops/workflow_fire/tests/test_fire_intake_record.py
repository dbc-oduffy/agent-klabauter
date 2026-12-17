"""`fire-intake.json` lands in the run's record dir before the driver spawns, on both fire paths."""
from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.install.engine_root_for_install import InstallEngineRoot
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import fire, headless
from coordinator_core.ops.workflow_fire.tests.test_headless_published_root import _isolate

RUN = "pipeline-research-20261211T040249-a757ff"
SIZING = "state/sizings/2026-12/2026-12-11-example-048af4.yaml"
CLAIM_HOST = "claim-box"


def _intake(root: Path) -> dict:
    return json.loads((record_dir(root, RUN) / "fire-intake.json").read_text(encoding="utf-8"))


def _claude_fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: list) -> Path:
    script = tmp_path / f"{RUN}.workflow.mjs"
    script.write_text("export const meta = {};\n", encoding="utf-8")
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: tmp_path / "registry")
    monkeypatch.setattr(fire, "_acquire_cap_lock", lambda *a: None)
    monkeypatch.setattr(fire, "_release_cap_lock", lambda *a: None)
    monkeypatch.setattr(fire, "count_live_fires", lambda *a, **k: 0)
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": "/plugins/coordinator")
    monkeypatch.setattr(fire, "stamp_fire_ownership", lambda *a: None)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: None)
    monkeypatch.setattr(fire, "_publish_lag_message", lambda cwd: None)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.ask_contract.stamp_run_fire", lambda *a, **k: True)

    def popen(command, **kwargs):
        seen.append((record_dir(tmp_path, RUN) / "fire-intake.json").is_file())
        return SimpleNamespace(pid=4242, poll=lambda: None)

    monkeypatch.setattr(fire.subprocess, "Popen", popen)
    return script


def test_intake_exists_before_the_claude_driver_spawns_and_names_sizing_fire_caller_and_host(tmp_path, monkeypatch):
    seen: list = []
    script = _claude_fire(tmp_path, monkeypatch, seen)
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(json.dumps({"brief": str(tmp_path / SIZING)}), encoding="utf-8")
    monkeypatch.setattr(socket, "gethostname", lambda: "warm-host")

    record = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN, caller_session_id="sess-firer")

    assert seen == [True], "fire-intake.json must exist when the driver process is created"
    body = _intake(tmp_path)
    assert body["run_id"] == RUN and body["fire_id"] == record["fire_id"]
    assert body["sizing_rel"] == SIZING and "sizing_rel_absent_reason" not in body
    assert body["caller_session_id"] == "sess-firer" and "caller_absent_reason" not in body
    assert body["caller_host"] == "warm-host" and body["written_at"]
    assert "intake_error" not in record


def test_intake_names_why_sizing_and_caller_are_absent_and_writes_no_intake_without_a_run(tmp_path, monkeypatch):
    seen: list = []
    script = _claude_fire(tmp_path, monkeypatch, seen)
    fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN, caller_host=CLAIM_HOST)
    body = _intake(tmp_path)
    assert "sizing_rel" not in body and "emitted receipt" in body["sizing_rel_absent_reason"]
    assert "run token" in body["sizing_rel_absent_reason"]
    assert "caller_session_id" not in body and body["caller_absent_reason"]
    assert body["caller_host"] == CLAIM_HOST
    other = tmp_path / "other.workflow.mjs"
    other.write_text("export const meta = {};\n", encoding="utf-8")
    fire.fire_workflow(str(other), cwd=str(tmp_path))
    assert [p.name for p in (tmp_path / "state" / "warp").iterdir()] == [RUN]


def test_sizing_comes_from_the_brief_md_first_line_when_the_receipt_names_a_brief_file(tmp_path, monkeypatch):
    seen: list = []
    script = _claude_fire(tmp_path, monkeypatch, seen)
    brief = tmp_path / "scratch" / "brief.md"
    brief.parent.mkdir(parents=True)
    brief.write_text(f"Sizing: `{SIZING}`\nrest\n", encoding="utf-8")
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"brief": "scratch/brief.md"}), encoding="utf-8")
    fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN)
    assert _intake(tmp_path)["sizing_rel"] == SIZING


def test_a_failed_intake_write_is_recorded_on_the_fire_record_and_never_blocks_the_fire(tmp_path, monkeypatch):
    seen: list = []
    script = _claude_fire(tmp_path, monkeypatch, seen)
    blocker = record_dir(tmp_path, RUN)
    blocker.parent.mkdir(parents=True)
    blocker.write_text("a file where the run dir belongs", encoding="utf-8")
    record = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN)
    assert record["state"] == "running" and record["intake_error"]
    assert seen == [False]


def test_headless_start_writes_the_intake_before_the_worker_spawns(tmp_path, monkeypatch):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot("published", tmp_path / "published", None))
    monkeypatch.setattr(headless, "_pid_birth", lambda _: None)
    monkeypatch.setattr("coordinator_core.bash_guards._heavy_command_class.admit_before_spawn_in_process",
                        lambda *a: SimpleNamespace(admitted=True))
    monkeypatch.setattr(headless, "_publish_owned_fire", lambda *a, **k: None)
    seen: list = []

    def spawn(*a, **k):
        seen.append(_intake(tmp_path))
        return SimpleNamespace(pid=12345, poll=lambda: None)

    monkeypatch.setattr(headless, "_spawn_worker", spawn)
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(socket, "gethostname", lambda: "local-box")
    record = headless.start(str(source), run_id=RUN, caller_session_id="sess-firer")
    assert len(seen) == 1
    assert seen[0]["fire_id"] == record["fire_id"] and seen[0]["caller_session_id"] == "sess-firer"
    assert seen[0]["caller_host"] == "local-box"


def test_a_forwarded_start_carries_the_claiming_hosts_name_not_the_warm_hosts(tmp_path, monkeypatch):
    from coordinator_core.warm import sandboxed_spawn

    source = tmp_path / "workflow.mjs"
    source.write_text("export const meta={}; return {};")
    sent: list = []
    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: True)
    monkeypatch.setattr(sandboxed_spawn, "forward_spawn_to_warm", lambda op, params, repo: sent.append(params) or {"forwarded": True})
    monkeypatch.setattr(socket, "gethostname", lambda: "claim-box")
    assert headless.start(str(source), cwd=str(tmp_path), run_id=RUN, caller_session_id="sess-firer") == {"forwarded": True}
    assert sent[0]["caller_host"] == "claim-box"
    monkeypatch.setattr(socket, "gethostname", lambda: "warm-host")
    sent.clear()
    headless.start(str(source), cwd=str(tmp_path), run_id=RUN, caller_session_id="sess-firer", caller_host="claim-box")
    assert sent[0]["caller_host"] == "claim-box"


def test_the_warm_host_keeps_the_forwarded_caller_host_in_its_intake(tmp_path, monkeypatch):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot("published", tmp_path / "published", None))
    monkeypatch.setattr(headless, "_pid_birth", lambda _: None)
    monkeypatch.setattr("coordinator_core.bash_guards._heavy_command_class.admit_before_spawn_in_process",
                        lambda *a: SimpleNamespace(admitted=True))
    monkeypatch.setattr(headless, "_publish_owned_fire", lambda *a, **k: None)
    monkeypatch.setattr(headless, "_spawn_worker", lambda *a, **k: SimpleNamespace(pid=12345, poll=lambda: None))
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(socket, "gethostname", lambda: "warm-host")
    headless.start(str(source), run_id=RUN, caller_session_id="sess-firer", caller_host="claim-box")
    assert _intake(tmp_path)["caller_host"] == "claim-box"
