"""The fired runner's Claude worker launches on the EM's approval default, or is refused before it spawns."""
import json
import os
import subprocess
import sys

import pytest

from coordinator_core.codex_runner import workflow


@pytest.fixture
def launch(monkeypatch, tmp_path):
    seen, envs = [], []

    def spawn(argv, prompt, *, stdout, env, **_kw):
        seen.append(list(argv))
        envs.append(dict(env))
        stdout.write(json.dumps({"result": "ok", "is_error": False}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    monkeypatch.delenv("COORDINATOR_PERMISSION_MODE", raising=False)

    def run(profile, mode=None, **options):
        monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: profile)
        if mode is not None:
            monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", mode)
        workflow.run_agent("do it", {"model": "haiku", **options}, repo_root=tmp_path,
                           artifact_dir=tmp_path / "art", backend="claude", parent_session_id="sid")
        return seen[-1]

    run.seen, run.envs = seen, envs
    return run


def _mode(argv):
    return argv[argv.index("--permission-mode") + 1] if "--permission-mode" in argv else None


def test_a_worker_finds_the_settings_bin_when_the_engine_path_lacks_it(launch, monkeypatch, tmp_path):
    settings_bin = tmp_path / "settings" / "bin"
    settings_bin.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_bin.parent))
    monkeypatch.setenv("PATH", "base")
    launch("author")
    assert launch.envs[-1]["PATH"].split(os.pathsep)[-2:] == ["base", str(settings_bin)]


def test_a_worker_loads_the_plugin_whatever_the_settings_of_the_box_enable(launch, monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "registered_plugin_flags", lambda: ["--plugin-dir", "/box/coordinator"])
    argv = launch("author")
    assert argv[argv.index("--plugin-dir") + 1] == "/box/coordinator"


def test_a_maker_box_worker_runs_on_bypass(launch):
    assert _mode(launch("author")) == "bypassPermissions"


@pytest.mark.parametrize("profile", ["author", "consumer"])
def test_the_em_named_mode_reaches_the_worker_through_the_scrubbed_environment(launch, profile):
    assert _mode(launch(profile, "auto")) == "auto"


@pytest.mark.parametrize("mode", [None, "rm -rf"])
def test_a_worker_with_no_grant_is_refused_before_it_spawns(launch, mode):
    with pytest.raises(workflow.AgentFailed, match="COORDINATOR_PERMISSION_MODE.*native Workflow route"):
        launch("consumer", mode)
    assert launch.seen == []


@pytest.mark.parametrize("options", [{"read_only": True}, {"op_id": "dispatch.land_run"}])
def test_a_worker_whose_own_rules_cover_it_needs_no_grant(launch, options):
    assert _mode(launch("consumer", **options)) is None


def test_a_read_only_worker_on_bypass_still_has_its_write_tools_denied(launch):
    argv = launch("author", read_only=True)
    denied = {argv[i + 1] for i, a in enumerate(argv) if a == "--disallowedTools"}
    assert _mode(argv) == "bypassPermissions" and denied == set(workflow.READ_ONLY_DISALLOWED_TOOLS)
