"""run_agent shapes the FINAL codex child env, after the private-CLI overlay (DoE run 5b192d work:X1)."""

from __future__ import annotations

import functools
import os

import pytest

from coordinator_core.codex_runner import codex_spawn_env, sandbox_preflight
from coordinator_core.codex_runner import workflow as agents


def _dir_with_pwsh(root, *parts):
    d = root.joinpath(*parts)
    d.mkdir(parents=True)
    (d / "pwsh.exe").write_text("")
    return str(d)


class _Spawned(Exception):
    pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Windows branch forced; every spawn stubbed; the early parent-env checks neutralised."""
    pf = tmp_path / "ProgramFiles"
    apps = _dir_with_pwsh(tmp_path, "WindowsApps")
    private = tmp_path / "private-bin"
    private.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: True)
    monkeypatch.setattr(agents, "shape_codex_child", functools.partial(
        codex_spawn_env.shape_codex_child, environ={"ProgramFiles": str(pf)}, windows=True))
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: ["codex"])
    # The stub prefix is already the spawn argv; darwin observation is not this test's mechanism.
    monkeypatch.setattr(agents, "darwin_observed_exec", lambda prefix: prefix)
    monkeypatch.setattr(agents, "_protected_observer_path", lambda *a, **kw: None)
    seen = {}

    def spawn(argv, prompt, *, env, **_kw):
        seen["env"] = dict(env)
        raise _Spawned

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    overlay_path = os.pathsep.join([str(private), apps])
    monkeypatch.setattr(agents, "_private_cli_settings",
                        lambda *a, **kw: ({"PATH": overlay_path}, "", {}))
    return {"pf": pf, "apps": apps, "private": str(private), "repo": repo, "seen": seen}


def _run(rig, tmp_path, *, private):
    kwargs = {"repo_root": rig["repo"], "artifact_dir": tmp_path / "agent"}
    if private:
        kwargs.update(private_cli={}, on_spawn=lambda _p: None, on_native_thread=lambda _t: None)
    with pytest.raises(_Spawned):
        agents.run_agent("x", {}, **kwargs)
    return rig["seen"]["env"]


def test_private_overlay_path_gets_ps7_after_private_bin_and_windowsapps_dropped(rig, tmp_path):
    ps7 = _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    entries = _run(rig, tmp_path, private=True)["PATH"].split(os.pathsep)
    assert entries == [rig["private"], ps7]


def test_private_overlay_without_ps7_refuses_before_spawn(rig, tmp_path):
    with pytest.raises(agents.AgentFailed, match="WindowsApps|pwsh"):
        agents.run_agent("x", {}, repo_root=rig["repo"], artifact_dir=tmp_path / "agent",
                         private_cli={}, on_spawn=lambda _p: None, on_native_thread=lambda _t: None)
    assert "env" not in rig["seen"]


def test_no_private_overlay_still_shapes_and_refuses(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": rig["apps"]})
    with pytest.raises(agents.AgentFailed):
        agents.run_agent("x", {}, repo_root=rig["repo"], artifact_dir=tmp_path / "agent")
    assert "env" not in rig["seen"]
    ps7 = _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    env = _run(rig, tmp_path, private=False)
    assert env["PATH"].split(os.pathsep) == [ps7]


def test_spawned_temp_and_tmp_are_the_writable_scratch_dir(rig, tmp_path, monkeypatch):
    _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": rig["apps"], "TEMP": "denied-temp", "TMP": "denied-temp"})
    env = _run(rig, tmp_path, private=False)
    expected = rig["repo"] / "scratch" / "codex-tmp"
    assert expected.is_dir()
    assert env["TEMP"] == env["TMP"] == str(expected)


def test_worker_launch_with_no_plugin_root_degrades_and_records_projection(rig, tmp_path, monkeypatch):
    import json

    _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    env = _run(rig, tmp_path, private=False)
    assert env["COORDINATOR_SKILLS_PROJECTION"].startswith("skills-projection-unavailable:")
    record = json.loads((tmp_path / "agent" / "skills-projection.json").read_text(encoding="utf-8"))
    assert record["status"] == "unavailable" and record["reason"] == "plugin-root-missing"
    assert record["launch_id"]


def test_save_process_copies_projection_record_into_receipt(tmp_path):
    import json
    from types import SimpleNamespace

    (tmp_path / "skills-projection.json").write_text(
        json.dumps({"status": "unavailable", "reason": "plugin-root-missing", "launch_id": "L1", "generation": "g1"}),
        encoding="utf-8")
    proc = SimpleNamespace(pid=1, returncode=0, birth_epoch=None)
    receipt = agents._save_process(tmp_path, proc, "codex", {}, None, projection_ident=("L1", "g1"))
    assert receipt["skills_projection"]["reason"] == "plugin-root-missing"
    on_disk = json.loads((tmp_path / "process.json").read_text(encoding="utf-8"))
    assert on_disk["skills_projection"]["status"] == "unavailable"
    foreign = agents._save_process(tmp_path, proc, "codex", {}, None, projection_ident=("L2", "g1"))
    assert foreign["skills_projection"] == {"status": "unavailable", "reason": "record-not-this-launch"}
    (tmp_path / "skills-projection.json").write_text("{not json", encoding="utf-8")
    assert agents._save_process(tmp_path, proc, "codex", {}, None)["skills_projection"]["reason"] == "record-unreadable"
    (tmp_path / "skills-projection.json").unlink()
    assert "skills_projection" not in agents._save_process(tmp_path, proc, "codex", {}, None)


def _blob(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


_CORE = ("pickup", "sizing", "handoff", "workstream-complete")


def _pinned_plugin(root, handoff_text="handoff\n"):
    import json

    files = {f"skills/{n}/SKILL.md": (handoff_text if n == "handoff" else f"{n}\n") for n in _CORE}
    files["skills/codex-core-skills.txt"] = "# core\n" + "".join(f"{n}\n" for n in _CORE)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    manifest = {"schema": 1, "paths": {rel: _blob(text.encode()) for rel, text in files.items()}}
    (root / ".coordinator").mkdir(exist_ok=True)
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.fixture
def dispatch(rig, tmp_path, monkeypatch):
    """Real shape_codex_child, injected spawn stub that completes; no skills-projection.json is pre-seeded."""
    import subprocess
    import sys

    real = tmp_path / "real-codex"
    real.mkdir()
    plugin = _pinned_plugin(tmp_path / "plugin")
    manifest = plugin / ".coordinator" / "expected-manifest.json"
    pin = {"coordinator": "182bd4cceeae", "manifest_blob": _blob(manifest.read_bytes()),
           "required": list(_CORE), "files": {}}
    monkeypatch.setattr(codex_spawn_env, "_load_pin", lambda: pin)
    _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    monkeypatch.setattr(agents, "shape_codex_child", functools.partial(
        codex_spawn_env.shape_codex_child, environ={"ProgramFiles": str(rig["pf"]), "CODEX_HOME": str(real)}, windows=True))
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": rig["apps"], "CLAUDE_PLUGIN_ROOT": str(plugin)})
    monkeypatch.setattr(agents, "_private_cli_settings", lambda *a, **kw: ({}, "", {}))

    def spawn(argv, prompt, *, env, artifact_dir, **_kw):
        (artifact_dir / "last.txt").write_text("done", encoding="utf-8")
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        child.wait()
        return child

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    return {"plugin": plugin, "rig": rig}


def _dispatch_run(rig, name):
    import json

    art = rig["repo"] / name
    agents.run_agent("x", {}, repo_root=rig["repo"], artifact_dir=art, parent_session_id="sid")
    return json.loads((art / "process.json").read_text(encoding="utf-8"))["skills_projection"]


def test_workflow_dispatch_carries_this_launchs_projection_into_its_receipt(dispatch):
    first = _dispatch_run(dispatch["rig"], "art1")
    assert first["status"] == "projected" and first["skills"] == list(_CORE) and first["missing"] == []
    plugin = dispatch["plugin"]
    _pinned_plugin(plugin, handoff_text="handoff changed\n")
    second = _dispatch_run(dispatch["rig"], "art2")
    assert second["status"] != "projected" and second["reason"]
    assert second["launch_id"] != first["launch_id"]
    import json

    again = json.loads((dispatch["rig"]["repo"] / "art1" / "process.json").read_text(encoding="utf-8"))["skills_projection"]
    assert again == first


def test_workflow_dispatch_with_no_root_still_launches_and_records_unavailable(dispatch, monkeypatch):
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": dispatch["rig"]["apps"]})
    receipt = _dispatch_run(dispatch["rig"], "art1")
    assert receipt["status"] == "unavailable" and receipt["reason"] == "plugin-root-missing"


def _spawning_stub(monkeypatch, pids, stall_first=0):
    """Replace the spawn stub: each call reports its pid through on_spawn; the first `stall_first` calls stall."""
    import subprocess
    import sys

    calls = iter(pids)
    stalls = {"left": stall_first}
    monkeypatch.setattr(agents, "_child_birth", lambda pid: float(pid) + 0.5)
    monkeypatch.setattr(agents, "_STALL_BACKOFF_BASE_S", 0.0)

    def spawn(argv, prompt, *, env, artifact_dir, on_spawn, **_kw):
        on_spawn(next(calls))
        if stalls["left"]:
            stalls["left"] -= 1
            raise agents.StageStalled("silent")
        (artifact_dir / "last.txt").write_text("done", encoding="utf-8")
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        child.wait()
        return child

    monkeypatch.setattr(agents, "_run_admitted", spawn)


def _process_json(rig, name):
    import json

    return json.loads((rig["repo"] / name / "process.json").read_text(encoding="utf-8"))


def test_run_agent_default_broker_receipt_carries_projection_and_attempts(dispatch, monkeypatch):
    _spawning_stub(monkeypatch, [7001])
    _dispatch_run(dispatch["rig"], "art1")
    receipt = _process_json(dispatch["rig"], "art1")
    projection = receipt["skills_projection"]
    assert projection["status"] == "projected" and projection["skills"] == list(_CORE)
    assert projection["launch_id"] and projection["pin"] == "182bd4cceeae" and projection["manifest_hash"]
    assert projection["root"] == str(dispatch["plugin"])
    (attempt,) = receipt["attempts"]
    assert attempt == {"attempt": 0, "pid": 7001, "birth": 7001.5,
                       "launch_id": projection["launch_id"], "generation": projection["generation"]}


def test_run_agent_retry_records_two_attempts_one_projection(dispatch, monkeypatch):
    _spawning_stub(monkeypatch, [7001, 7002], stall_first=1)
    _dispatch_run(dispatch["rig"], "art1")
    receipt = _process_json(dispatch["rig"], "art1")
    first, second = receipt["attempts"]
    assert (first["attempt"], second["attempt"]) == (0, 1)
    assert (first["pid"], second["pid"]) == (7001, 7002) and first["birth"] != second["birth"]
    assert first["launch_id"] == second["launch_id"] == receipt["skills_projection"]["launch_id"]
    assert first["generation"] == second["generation"] == receipt["skills_projection"]["generation"]


def test_run_agent_single_attempt_records_one(dispatch, monkeypatch):
    _spawning_stub(monkeypatch, [7001])
    _dispatch_run(dispatch["rig"], "art1")
    assert len(_process_json(dispatch["rig"], "art1")["attempts"]) == 1


def test_run_agent_reused_artifact_dir_drops_a_prior_launchs_attempts(dispatch, monkeypatch):
    _spawning_stub(monkeypatch, [7001, 7002], stall_first=1)
    _dispatch_run(dispatch["rig"], "art1")
    _spawning_stub(monkeypatch, [7003])
    _dispatch_run(dispatch["rig"], "art1")
    assert [a["pid"] for a in _process_json(dispatch["rig"], "art1")["attempts"]] == [7003]


def test_codex_under_restricted_token_refuses_nested_spawn_before_any_spawn(rig, tmp_path, monkeypatch):
    from coordinator_core.warm import sandboxed_spawn

    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: True)
    with pytest.raises(agents.AgentFailed, match="nested in the codex sandbox"):
        agents.run_agent("x", {}, repo_root=rig["repo"], artifact_dir=tmp_path / "agent")
    assert "env" not in rig["seen"]


def test_codex_unrestricted_still_reaches_the_spawn(rig, tmp_path, monkeypatch):
    from coordinator_core.warm import sandboxed_spawn

    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: False)
    _dir_with_pwsh(rig["pf"], "PowerShell", "7")
    with pytest.raises(_Spawned):
        agents.run_agent("x", {}, repo_root=rig["repo"], artifact_dir=tmp_path / "agent")


def test_child_env_forwards_credential_context_and_never_api_keys(monkeypatch):
    from coordinator_core.codex_runner.review import CREDENTIAL_CONTEXT_ENV, CREDENTIAL_CONTEXT_ENV_WINDOWS

    keys = CREDENTIAL_CONTEXT_ENV + CREDENTIAL_CONTEXT_ENV_WINDOWS
    for key in keys:
        monkeypatch.setenv(key, f"v-{key}")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    env = agents._environment()
    assert all(env.get(k) == f"v-{k}" for k in keys)
    assert "OPENAI_API_KEY" not in env
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert "CLAUDE_CONFIG_DIR" not in agents._environment()


@pytest.mark.parametrize("inherited", [None, "0", "1"])
def test_child_env_keeps_warmth_on_and_pins_both_autostarts_off(monkeypatch, inherited):
    if inherited is None:
        monkeypatch.delenv("COORDINATOR_WARM", raising=False)
    else:
        monkeypatch.setenv("COORDINATOR_WARM", inherited)
    from coordinator_core.warm.engine_root import current_engine_clone

    env = agents._environment()
    assert "COORDINATOR_WARM" not in env
    assert env["COORDINATOR_WARM_LISTENER_AUTOSTART"] == "0"
    assert env["COORDINATOR_WARM_SERVER_AUTOSTART"] == "0"
    assert env["COORDINATOR_ENGINE_ROOT"] == str(current_engine_clone())
    assert env["COORDINATOR_DOOR_ENGINE_ROOT"] == str(current_engine_clone())
