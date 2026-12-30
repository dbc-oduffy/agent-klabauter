"""
coordinator_core.ops.workflow_fire.tests.test_fire — acceptance surface
for the ``workflow.fire`` / ``workflow.fire_status`` op family.

Purpose: exercises ``fire.py``'s command-building, plugin-dir resolution,
registry read/write, liveness refresh, and concurrency-cap logic without
ever spawning a real ``claude`` child -- the spawn seam
(``subprocess.Popen``) and the plugin-dir resolution seam
(``subprocess.run``) are monkeypatched throughout, per this chunk's brief
("Your tests must NOT actually spawn a real `claude` child in the default
tier").

Spec backlink: docs/plans/2026-08-18-agent-klabauter-fires-the-workflows-it-emits.md
§ C4

Negative-spec:
  - Does NOT commit the spike's own probe scripts as tests -- these are
    fresh unit/integration tests against this package's real code, not a
    replay of the spike-verdict record's throwaway probes.
  - Does NOT spawn a real subprocess anywhere in this file.
"""

from __future__ import annotations

import os

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.testing import git_setup


class _FakeCompletedProcess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakePopen:
    """Stands in for ``subprocess.Popen`` -- never spawns a real process."""

    _instances = []

    def __init__(self, command, poll_sequence=None, pid=4242, **kwargs):
        self.args = command
        self.kwargs = kwargs
        self.pid = pid
        self._poll_sequence = list(poll_sequence) if poll_sequence is not None else [None]
        _FakePopen._instances.append(self)

    def poll(self):
        if len(self._poll_sequence) > 1:
            return self._poll_sequence.pop(0)
        return self._poll_sequence[0]


@pytest.fixture(autouse=True)
def _reset_fake_popen():
    _FakePopen._instances = []
    yield
    _FakePopen._instances = []


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A throwaway git repo -- ``sessions_dir`` resolves against it, giving
    each test its own isolated fire-registry directory."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    # Real `git` behaviour is the assertion here: `fire.py`'s registry
    # placement depends on `sessions_dir()` -> `git --git-common-dir`
    # resolving correctly, which a hand-built `.git` directory would not
    # exercise faithfully.
    git_setup.run(
        ["git", "init", "-q", str(repo_dir)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _cnw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        creationflags=_cnw,
    )
    git_setup.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "test"],
        check=True,
        creationflags=_cnw,
    )
    monkeypatch.chdir(repo_dir)
    return repo_dir


@pytest.fixture
def script(repo):
    p = repo / "workflow.mjs"
    p.write_text("// emitted workflow\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# build_fire_command -- `-p` is pinned, never omitted
# ---------------------------------------------------------------------------


def test_build_fire_command_never_omits_dash_p():
    command = fire.build_fire_command("script.mjs", "/plugins/coordinator")
    assert "-p" in command
    assert command[0:2] == ["claude", "-p"]


def test_build_fire_command_grants_the_target_repo_root():
    """A child sitting in the engine root must still read a sibling repo's script."""
    command = fire.build_fire_command("script.mjs", "/plugins/coordinator", add_dir="C:/dev/coordinator-content-repo")
    assert command[command.index("--add-dir") + 1] == "C:/dev/coordinator-content-repo"
    assert "--add-dir" not in fire.build_fire_command("script.mjs", "/plugins/coordinator")


def test_build_fire_command_never_uses_bg():
    command = fire.build_fire_command("script.mjs", "/plugins/coordinator")
    assert "--bg" not in command


def test_build_fire_command_includes_resolved_plugin_dir_and_allowed_tools():
    command = fire.build_fire_command("script.mjs", "/resolved/plugin/dir", model="haiku", max_turns=3)
    assert "--allowedTools" in command
    assert "--plugin-dir" in command
    assert command[command.index("--plugin-dir") + 1] == "/resolved/plugin/dir"
    assert "--disable-slash-commands" in command
    assert "--model" in command
    assert command[command.index("--model") + 1] == "haiku"
    assert "--max-turns" in command
    assert command[command.index("--max-turns") + 1] == "3"


def test_build_fire_command_allowed_tools_grant_is_widened_beyond_workflow():
    """Two-probe live finding: bare `--allowedTools Workflow` scopes the
    whole fired session, so a spawned executor/committer phase's own
    Write/Edit/Bash was refused even though the driver's Workflow call
    succeeded. The session grant must be wide enough not to be the
    binding constraint for an ordinary phase shape."""
    command = fire.build_fire_command("script.mjs", "/resolved/plugin/dir")
    idx = command.index("--allowedTools")
    next_flag_idx = command.index("--plugin-dir")
    granted = set(command[idx + 1 : next_flag_idx])
    assert {"Workflow", "Read", "Write", "Edit", "Bash", "Grep", "Glob", "ToolSearch"} <= granted


def test_prompt_reads_script_before_calling_workflow():
    prompt = fire.render_prompt("/s/wf.js")
    read_at = prompt.index("Read tool: read '/s/wf.js' with limit: 5")
    assert read_at < prompt.index("Workflow tool")


def test_turn_floor_covers_read_plus_workflow_plus_relay():
    assert fire.DEFAULT_MAX_TURNS == 4
    assert fire._scaled_max_turns("// no phases\n") == 4
    assert "Read" in fire._SESSION_ALLOWED_TOOLS


def test_build_fire_command_never_uses_dangerously_skip_permissions():
    command = fire.build_fire_command("script.mjs", "/resolved/plugin/dir")
    assert "--dangerously-skip-permissions" not in command


def test_build_fire_command_prompt_relays_terminal_commit():
    """AC20: the prompt names dispatch.land_run, the script path and
    next_action.params, and -p is still carried."""
    command = fire.build_fire_command("plans/script.mjs", "/resolved/plugin/dir")
    assert "-p" in command
    prompt = command[command.index("-p") + 1]
    assert "dispatch.land_run" in prompt
    assert "dispatch.terminal_commit" not in prompt
    assert "plans/script.mjs" in prompt
    assert "next_action.params" in prompt


# ---------------------------------------------------------------------------
# resolve_plugin_dir -- native resolver primary, shim fallback, fail loud
# when both fail. `--print-plugin-dir` is a SHIM flag, not a `claude` flag
# -- the raw `claude` binary `shutil.which` can resolve to on Windows does
# not understand it (live coordinator finding). The native, in-process
# `read_content_root()` resolver is the primary path so the happy path
# never depends on shelling out at all.
# ---------------------------------------------------------------------------


def test_resolve_plugin_dir_prefers_native_resolver(monkeypatch):
    monkeypatch.setattr(fire, "registered_coordinator_dir", lambda: "/native/resolved/coordinator")

    def fail_if_called(shim_bin="claude-author"):
        raise AssertionError("shim fallback must not run when the native resolver succeeds")

    monkeypatch.setattr(fire, "_shim_plugin_dir", fail_if_called)
    assert fire.resolve_plugin_dir() == "/native/resolved/coordinator"


def test_resolve_plugin_dir_unmocked_against_real_resolver():
    """Exercises `resolve_plugin_dir` against the real `read_content_root()`
    resolver, unmocked -- the gap that let the live Windows defect through
    was that every other test here stubs this seam. Skips cleanly (rather
    than failing) when no coordinator plugin install resolves at all --
    e.g. a fresh clone with no content checkout -- since that is an
    install-surface gap, not a `resolve_plugin_dir` defect."""
    try:
        resolved = fire.resolve_plugin_dir()
    except fire.PluginDirResolutionError:
        pytest.skip("no coordinator plugin install resolves on this machine")
    assert Path(resolved).is_dir()
    # Either content layout is a correct answer here: the private authoring
    # tree's `coordinator/` subdir, or a published flat mirror's own root.
    assert (
        Path(resolved).name == "coordinator"
        or (Path(resolved) / ".claude-plugin" / "plugin.json").is_file()
    )


def test_resolve_plugin_dir_falls_back_to_shim_when_native_fails(monkeypatch):
    monkeypatch.setattr(fire, "registered_coordinator_dir", lambda: None)

    def fake_shim(shim_bin="claude-author"):
        assert shim_bin == "claude-author"
        return "/shim/resolved/coordinator"

    monkeypatch.setattr(fire, "_shim_plugin_dir", fake_shim)
    assert fire.resolve_plugin_dir() == "/shim/resolved/coordinator"


def test_shim_plugin_dir_never_invokes_bare_claude(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeCompletedProcess(returncode=0, stdout="/home/user/.claude/plugins/coordinator\n")

    monkeypatch.setattr(fire.subprocess, "run", fake_run)
    assert fire._shim_plugin_dir() == "/home/user/.claude/plugins/coordinator"
    assert captured["cmd"][0] == "claude-author"
    assert captured["cmd"][0] != "claude"


def test_shim_plugin_dir_returns_none_on_nonzero_exit(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _FakeCompletedProcess(returncode=1, stdout="", stderr="unknown option '--print-plugin-dir'")

    monkeypatch.setattr(fire.subprocess, "run", fake_run)
    assert fire._shim_plugin_dir() is None


def test_shim_plugin_dir_returns_none_on_blank_stdout(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _FakeCompletedProcess(returncode=0, stdout="   \n")

    monkeypatch.setattr(fire.subprocess, "run", fake_run)
    assert fire._shim_plugin_dir() is None


def test_shim_plugin_dir_returns_none_on_missing_binary(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("no such file: claude-author")

    monkeypatch.setattr(fire.subprocess, "run", fake_run)
    assert fire._shim_plugin_dir() is None


def test_resolve_plugin_dir_fails_loud_when_both_paths_fail(monkeypatch):
    monkeypatch.setattr(fire, "registered_coordinator_dir", lambda: None)
    monkeypatch.setattr(fire, "_shim_plugin_dir", lambda shim_bin="claude-author": None)
    with pytest.raises(fire.PluginDirResolutionError):
        fire.resolve_plugin_dir()


# ---------------------------------------------------------------------------
# fire_workflow -- happy path, registry record shape, liveness confirmation
# ---------------------------------------------------------------------------


def _patch_plugin_dir(monkeypatch, plugin_dir="/plugins/coordinator"):
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": plugin_dir)


def test_fire_workflow_args_handoff_writes_args_file_and_names_it_in_prompt(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    _FakePopen._instances.clear()

    record = fire.fire_workflow(str(script), cwd=str(repo), args={"runToken": "t"})

    args_file = script.with_name(script.name + ".start-args.json")
    assert json.loads(args_file.read_text(encoding="utf-8")) == {"runToken": "t"}
    command = _FakePopen._instances[-1].args
    prompt = command[command.index("-p") + 1] if "-p" in command else " ".join(map(str, command))
    assert args_file.name in prompt
    assert "runToken" not in json.dumps(record)
    assert "runToken" not in " ".join(map(str, command))


def test_fire_workflow_without_args_writes_no_args_file(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    fire.fire_workflow(str(script), cwd=str(repo), args={})

    assert not script.with_name(script.name + ".start-args.json").exists()


def test_fire_workflow_returns_registry_record_not_bare_pid(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["state"] == "running"
    assert record["pid"] == 4242
    assert record["script_path"] == str(script)
    assert record["plugin_dir"] == "/plugins/coordinator"
    assert "-p" in record["command"]
    assert "--bg" not in record["command"]
    assert record["fire_id"]
    assert Path(record["log_path"]).parent.is_dir()


def test_fire_workflow_record_carries_publish_lag_message_field(repo, script, monkeypatch):
    """DR-335 call site (a): the field is always present on the record,
    `None` when the lag helper cannot establish a signal (no stamp, no
    resolvable sha, below threshold) -- never absent, never raising."""
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert "publish_lag_message" in record


def test_fire_workflow_surfaces_publish_lag_message_when_above_threshold(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "_publish_lag_message", lambda cwd=None: "Engine lag: 4 commit(s) ...")

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["publish_lag_message"] == "Engine lag: 4 commit(s) ..."


def test_publish_lag_message_never_raises_when_skew_publish_lag_errors(repo, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(fire.skew, "publish_lag", boom)
    assert fire._publish_lag_message(str(repo)) is None


def test_fire_workflow_persists_record_readable_by_fire_status(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    registry_path = fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])
    on_disk = json.loads(registry_path.read_text(encoding="utf-8"))
    assert on_disk["fire_id"] == record["fire_id"]
    assert on_disk["state"] == "running"


def test_fire_workflow_script_not_found_raises(repo, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    with pytest.raises(fire.ScriptNotFoundError):
        fire.fire_workflow(str(repo / "missing.mjs"), cwd=str(repo))


def test_fire_workflow_plugin_dir_resolution_failure_propagates(repo, script, monkeypatch):
    def fail(claude_bin="claude"):
        raise fire.PluginDirResolutionError("boom")

    monkeypatch.setattr(fire, "resolve_plugin_dir", fail)
    with pytest.raises(fire.PluginDirResolutionError):
        fire.fire_workflow(str(script), cwd=str(repo))


def test_fire_workflow_immediate_nonzero_exit_returns_terminal_handle(repo, script, monkeypatch):
    """A fast failed child is terminal, and retains its execution handle."""
    _patch_plugin_dir(monkeypatch)

    def make_popen(*a, **k):
        return _FakePopen(*a, poll_sequence=[7], **k)

    monkeypatch.setattr(fire.subprocess, "Popen", make_popen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    assert record["state"] == "exited" and record["exit_code"] == 7
    assert record["execution_started"] is True


def test_fire_workflow_spawn_oserror_raises_child_spawn_failed(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)

    def raising_popen(*a, **k):
        raise OSError("no such binary")

    monkeypatch.setattr(fire.subprocess, "Popen", raising_popen)
    with pytest.raises(fire.ChildSpawnFailedError):
        fire.fire_workflow(str(script), cwd=str(repo))


# ---------------------------------------------------------------------------
# Concurrency cap -- refuse once live-fire count is at or above K
# ---------------------------------------------------------------------------


def test_fire_workflow_refuses_once_cap_reached(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    monkeypatch.setattr(fire, "_driver_live", lambda record: True)

    for _ in range(2):
        fire.fire_workflow(str(script), cwd=str(repo), concurrency_cap=2)

    with pytest.raises(fire.ConcurrencyCapExceededError):
        fire.fire_workflow(str(script), cwd=str(repo), concurrency_cap=2)


def test_fire_workflow_does_not_count_exited_fires_against_cap(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)

    for _ in range(3):
        fire.fire_workflow(str(script), cwd=str(repo), concurrency_cap=2)


def test_default_fire_admission_skips_live_count(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "count_live_fires", lambda *a, **kw: pytest.fail("uncapped fire counted drivers"))
    ids = {fire.fire_workflow(str(script), cwd=str(repo))["fire_id"] for _ in range(4)}
    assert len(ids) == 4


# ---------------------------------------------------------------------------
# fire_status -- reads and refreshes registry state
# ---------------------------------------------------------------------------


def test_fire_status_returns_none_for_unknown_fire_id(repo):
    assert fire.fire_status("does-not-exist", cwd=str(repo)) is None


def test_fire_status_refreshes_dead_pid_to_exited(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    assert record["state"] == "running"

    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    refreshed = fire.fire_status(record["fire_id"], cwd=str(repo))
    assert refreshed["state"] == "exited"
    assert refreshed["exit_code"] is None


def test_fire_status_leaves_live_pid_running(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    monkeypatch.setattr(fire, "_driver_live", lambda record: True)
    refreshed = fire.fire_status(record["fire_id"], cwd=str(repo))
    assert refreshed["state"] == "running"


# ---------------------------------------------------------------------------
# Background-task wait ceiling -- the driver must not kill its own workflow
# ---------------------------------------------------------------------------


def test_build_fire_env_uncaps_background_wait():
    env = fire.build_fire_env({"PATH": "/usr/bin"})
    assert env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0"
    assert env["PATH"].endswith(os.pathsep + "/usr/bin")


def test_build_fire_env_respects_an_explicit_operator_ceiling():
    env = fire.build_fire_env({"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "900000"})
    assert env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "900000"


def test_fire_workflow_spawns_child_with_uncapped_background_wait(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    captured = {}

    def fake_popen(command, **kwargs):
        captured.update(kwargs)
        return _FakePopen(command, **{})

    monkeypatch.setattr(fire.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    fire.fire_workflow(str(script), cwd=str(repo))

    assert captured["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0"


def test_fire_workflow_child_env_is_not_narrowed(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setenv("COORDINATOR_FIRE_ENV_PROBE", "inherited")
    captured = {}

    def fake_popen(command, **kwargs):
        captured.update(kwargs)
        return _FakePopen(command, **{})

    monkeypatch.setattr(fire.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    fire.fire_workflow(str(script), cwd=str(repo))

    assert captured["env"]["COORDINATOR_FIRE_ENV_PROBE"] == "inherited"


# ---------------------------------------------------------------------------
# Windows detachment flags -- explicit, not incidental
# ---------------------------------------------------------------------------


def _driver_spawn_kwargs(repo, script, monkeypatch):
    monkeypatch.setattr(fire.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    first = len(_FakePopen._instances)
    record = fire.fire_workflow(str(script), cwd=str(repo))
    driver, = [
        process for process in _FakePopen._instances[first:]
        if getattr(process.kwargs.get("stdout"), "name", None) == record["log_path"]
    ]
    return driver.kwargs


def test_win32_spawn_uses_no_window_process_group_flags(repo, script, monkeypatch):
    """The fired driver spawns WINDOWLESS, never DETACHED.

    DETACHED_PROCESS would leave `claude.exe` with no console, so every
    descendant it spawns -- hook interpreters, `git` probes -- would allocate
    its own WINDOWED console. CREATE_NO_WINDOW gives it a windowless console
    the whole subtree inherits. Asserting DETACHED_PROCESS is ABSENT is the
    load-bearing half: ORing the two is a no-op, because Win32 ignores
    CREATE_NO_WINDOW whenever DETACHED_PROCESS is set.
    """
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire, "sys", SimpleNamespace(platform="win32"))
    # The module constants are getattr(subprocess, ..., 0): zero off Windows.
    # Pin the real Win32 values so the flag assertions hold on every host.
    monkeypatch.setattr(fire, "_CREATE_NO_WINDOW", 0x08000000)
    monkeypatch.setattr(fire, "_CREATE_NEW_PROCESS_GROUP", 0x00000200)
    captured = _driver_spawn_kwargs(repo, script, monkeypatch)

    assert "creationflags" in captured
    assert captured["creationflags"] & fire._CREATE_NO_WINDOW
    assert captured["creationflags"] & fire._CREATE_NEW_PROCESS_GROUP
    assert not captured["creationflags"] & getattr(subprocess, "DETACHED_PROCESS", 0)
    assert "start_new_session" not in captured


def test_posix_spawn_uses_start_new_session(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire, "sys", SimpleNamespace(platform="linux"))
    captured = _driver_spawn_kwargs(repo, script, monkeypatch)

    assert captured.get("start_new_session") is True
    assert "creationflags" not in captured


# ---------------------------------------------------------------------------
# Record self-description -- staleness, outcome, exit-code honesty
#
# Spec backlink: state/handoffs/2026-08-19-fire-run-observability.md.
# The defect pinned here is reader-side: a raw read of a fire record reported
# a dead run as running, three times in one afternoon, because the record
# carried nothing marking `state` as a timestamped observation.
# ---------------------------------------------------------------------------

_CLEAN_ENVELOPE = '{"is_error":false,"stop_reason":"end_turn","type":"result","duration_ms":10}\n'
_TRUNCATION_LOG = (
    "Background tasks still running after 600s; terminating. Set "
    "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 to wait indefinitely.\n" + _CLEAN_ENVELOPE
)


def _exited_record(repo, log_text="", **overrides):
    """A registry record in the shape `_refresh_record_state` produces for a
    child whose pid is gone, with a log on disk to classify."""
    log_path = Path(repo) / "fire.log"
    log_path.write_text(log_text, encoding="utf-8")
    record = {
        "fire_id": "f" * 32,
        "pid": 999999,
        "state": "exited",
        "exit_code": None,
        "log_path": str(log_path),
        "log_size_bytes": len(log_text),
        "started_at": 1_000_000.0,
        "status_checked_at": 1_000_060.0,
    }
    record.update(overrides)
    return record


def test_raw_record_on_disk_states_that_state_is_only_valid_as_of_a_timestamp(
    repo, script, monkeypatch
):
    """The stale-read case. Fails against pre-2026-08-19 code, which wrote a
    bare `state` with nothing marking it as an observation."""
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    registry_path = fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])
    raw = json.loads(registry_path.read_text(encoding="utf-8"))

    assert "status_checked_at" in raw["_readme"]
    assert "fire_status" in raw["_readme"]
    assert raw["status_checked_at_iso"].endswith("+00:00")


def test_refresh_annotates_a_record_written_before_the_annotation_existed(repo):
    """Self-healing migration -- a legacy record picks up its annotations on
    the next refresh, with no migration pass."""
    legacy = _exited_record(repo, log_text=_CLEAN_ENVELOPE)

    refreshed = fire._refresh_record_state(legacy)

    assert refreshed is not legacy
    assert "_readme" in refreshed


def test_exited_record_says_why_exit_code_is_null(repo):
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=_CLEAN_ENVELOPE))

    assert refreshed["exit_code"] is None
    assert "detached" in refreshed["exit_code_note"]


def test_clean_finish_is_distinguishable_from_a_truncated_run(repo):
    """The exit code cannot separate these -- both are `None` -- so the
    classification comes off the child's own log."""
    clean = fire._refresh_record_state(_exited_record(repo, log_text=_CLEAN_ENVELOPE))
    assert clean["outcome"] == "clean"

    truncated = fire._refresh_record_state(_exited_record(repo, log_text=_TRUNCATION_LOG))
    assert truncated["outcome"] == "truncated"


def test_a_truncated_run_reporting_is_error_false_is_still_classified_truncated(repo):
    """Measured 2026-08-19 on fires 5df351a6 and 1eb8711b: a truncated run's
    envelope reads exactly like a clean one."""
    truncated = fire._refresh_record_state(_exited_record(repo, log_text=_TRUNCATION_LOG))

    assert '"is_error":false' in _TRUNCATION_LOG
    assert truncated["outcome"] == "truncated"
    assert "wait ceiling" in truncated["outcome_basis"]


def test_a_dead_child_that_never_wrote_an_envelope_is_failed(repo):
    killed = fire._refresh_record_state(
        _exited_record(repo, log_text="partial output, no envelope\n")
    )

    assert killed["outcome"] == "failed"
    assert killed["failure_subtype"] == "no_terminal_envelope"
    assert "never wrote a terminal result envelope" in killed["outcome_basis"]


def test_a_running_child_with_a_live_pid_is_not_failed(repo):
    live = fire._refresh_record_state(
        {**_exited_record(repo, log_text="partial\n"), "state": "running", "pid": os.getpid(),
         "pid_birth": psutil.Process().create_time()}
    )

    assert live["state"] == "running"
    assert live["outcome"] == "unknown"


def test_fire_status_reports_a_child_that_died_after_startup_as_failed(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    handle = fire.fire_workflow(str(script), cwd=str(repo))
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)

    status = fire.fire_status(handle["fire_id"], cwd=str(repo))

    assert status["state"] == "exited"
    assert status["outcome"] == "failed"


def test_a_running_record_carries_no_terminal_outcome(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["state"] == "running"
    assert record["outcome"] == "unknown"


def test_a_settled_outcome_is_not_recomputed_from_the_log_on_later_sweeps(repo, monkeypatch):
    """The log read happens once, at the transition -- registry sweeps run on
    every fire under a 50-70 concurrent-LLM load norm."""
    settled = fire._refresh_record_state(_exited_record(repo, log_text=_CLEAN_ENVELOPE))

    def _fail(*_args, **_kwargs):
        raise AssertionError("outcome recomputed: the log was re-read on a later sweep")

    monkeypatch.setattr(fire, "_read_log_window", _fail)
    again = fire._refresh_record_state(settled)

    assert again["outcome"] == "clean"


def test_refresh_of_an_already_annotated_unchanged_record_does_not_churn_a_write(repo):
    """Identity is the callers' no-write signal (`count_live_fires`,
    `fire_status`) -- annotation must not break it."""
    settled = fire._refresh_record_state(_exited_record(repo, log_text=_CLEAN_ENVELOPE))

    assert fire._refresh_record_state(settled) is settled


def test_log_window_read_is_bounded_on_a_large_log(repo):
    """Head and tail both reach the classifier without a whole-file read."""
    log_path = Path(repo) / "big.log"
    filler = "x" * (fire._LOG_SCAN_WINDOW_BYTES * 3)
    log_path.write_text("HEAD-MARKER\n" + filler + "\nTAIL-MARKER\n", encoding="utf-8")

    window = fire._read_log_window(str(log_path))

    assert "HEAD-MARKER" in window
    assert "TAIL-MARKER" in window
    assert len(window) < len(filler)


def test_driver_session_id_is_lifted_from_the_terminal_envelope(repo):
    """The one hop to the per-phase truth. The envelope already carries it;
    a reader should not have to know that to find the workflow journal."""
    envelope = (
        '{"is_error":false,"type":"result","session_id":"6a9d7a24-1a9f-48ce-8879-c15d5258849c"}\n'
    )
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=envelope))

    assert refreshed["driver_session_id"] == "6a9d7a24-1a9f-48ce-8879-c15d5258849c"


def test_a_child_with_no_envelope_carries_no_driver_session_id(repo):
    """Absent, never guessed -- a truncated child that died before writing
    its envelope has no session id to report."""
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text="no envelope here\n"))

    assert refreshed["outcome"] == "failed"
    assert "driver_session_id" not in refreshed


def test_a_truncated_run_still_reports_its_driver_session_id(repo):
    """Truncation is exactly when a reader most needs the journal."""
    log = _TRUNCATION_LOG.replace(
        '"type":"result"', '"type":"result","session_id":"1ffc4db6-faf7-415b-a559-bc983abcd642"'
    )
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=log))

    assert refreshed["outcome"] == "truncated"
    assert refreshed["driver_session_id"] == "1ffc4db6-faf7-415b-a559-bc983abcd642"


def test_terminal_envelope_returns_the_parsed_envelope_not_a_bare_flag(repo):
    assert fire._terminal_envelope(_CLEAN_ENVELOPE)["stop_reason"] == "end_turn"
    assert fire._terminal_envelope("nothing json here") is None
    assert fire._terminal_envelope('{"type":"assistant"}') is None


def test_a_record_settled_by_an_older_annotation_version_is_reclassified_once(repo, monkeypatch):
    """A record settled before `driver_session_id` existed picks it up on its
    next refresh -- and then stops re-reading its log."""
    envelope = '{"is_error":false,"type":"result","session_id":"e090f8be-c4a9-4fe9-99f5-000000000000"}\n'
    stale = _exited_record(repo, log_text=envelope)
    stale["outcome"] = "clean"
    stale["outcome_basis"] = "the driver wrote its own terminal result envelope"
    stale["_annotation_version"] = 1

    migrated = fire._refresh_record_state(stale)
    assert migrated["driver_session_id"] == "e090f8be-c4a9-4fe9-99f5-000000000000"
    assert migrated["_annotation_version"] == fire._ANNOTATION_VERSION

    def _fail(*_args, **_kwargs):
        raise AssertionError("log re-read after the version migration already ran")

    monkeypatch.setattr(fire, "_read_log_window", _fail)
    assert fire._refresh_record_state(migrated) is migrated


def test_an_exited_record_with_an_unreadable_log_stops_re_reading_it(repo, monkeypatch):
    """`unknown` on an already-exited record is terminal: the child is reaped
    and its log will never become readable. Re-attempting the open on every
    sweep is paid by every future fire, since `count_live_fires` walks the
    whole registry."""
    gone = _exited_record(repo, log_text="")
    gone["log_path"] = str(Path(repo) / "vanished.log")  # never created

    settled = fire._refresh_record_state(gone)
    assert settled["outcome"] == "unknown"
    assert "could not be read" in settled["outcome_basis"]

    def _fail(*_args, **_kwargs):
        raise AssertionError("unreadable log re-opened on a later sweep")

    monkeypatch.setattr(fire, "_read_log_window", _fail)
    assert fire._refresh_record_state(settled) is settled


def test_a_running_record_with_no_log_yet_keeps_re_checking(repo, monkeypatch):
    """The other half of the same rule: `unknown` on a record NOT yet observed
    to end must stay unsettled, or a live fire would never be classified."""
    live = _exited_record(repo, log_text="")
    live["state"] = "running"
    monkeypatch.setattr(fire, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    monkeypatch.setattr(fire, "_driver_live", lambda record: True)

    refreshed = fire._refresh_record_state(live)

    assert refreshed["outcome"] == "unknown"
    assert "not been observed to end" in refreshed["outcome_basis"]


def _running_on_disk(repo, fire_id, **fields):
    path = fire._record_path(fire._registry_dir(str(repo)), fire_id)
    record = _exited_record(repo, fire_id=fire_id, state="running", pid=os.getpid(), **fields)
    fire._write_record(path, record)
    stale = record["started_at"]
    os.utime(record["log_path"], (stale, stale))
    return path


@pytest.mark.parametrize("notify", [True, False])
def test_a_running_record_without_pid_birth_is_not_live_and_is_reaped(repo, notify):
    path = _running_on_disk(repo, "a" * 32)

    assert fire.count_live_fires(str(repo), notify=notify) == 0
    assert fire._read_record(path)["state"] == "exited"


@pytest.mark.parametrize("notify", [True, False])
def test_a_running_record_with_a_mismatched_pid_birth_is_not_live_and_is_reaped(repo, notify):
    path = _running_on_disk(repo, "b" * 32, pid_birth=psutil.Process().create_time() - 100.0)

    assert fire.count_live_fires(str(repo), notify=notify) == 0
    assert fire._read_record(path)["state"] == "exited"


@pytest.mark.parametrize("notify", [True, False])
def test_a_running_record_with_a_matching_pid_birth_is_still_live(repo, notify):
    path = _running_on_disk(repo, "c" * 32, pid_birth=psutil.Process().create_time())

    assert fire.count_live_fires(str(repo), notify=notify) == 1
    assert fire._read_record(path)["state"] == "running"


@pytest.mark.parametrize("notify", [True, False])
def test_a_launch_whose_birth_was_access_denied_is_dead_and_frees_its_slot(repo, monkeypatch, notify):
    path = _running_on_disk(repo, "9" * 32, pid_birth=None, pid_birth_denied=True)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: None)

    assert fire.count_live_fires(str(repo), notify=notify) == 0
    assert fire._read_record(path)["state"] != "running"


@pytest.mark.parametrize("notify", [True, False])
def test_a_live_pid_whose_current_birth_is_unreadable_is_dead_and_frees_its_slot(repo, monkeypatch, notify):
    path = _running_on_disk(repo, "8" * 32, pid_birth=psutil.Process().create_time() - 100.0)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: None)

    assert fire.count_live_fires(str(repo), notify=notify) == 0
    assert fire._read_record(path)["state"] != "running"


def test_fire_workflow_marks_a_launch_whose_birth_read_is_access_denied(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["pid_birth"] is None
    assert record["pid_birth_denied"] is True


def test_a_cap_fire_is_not_blocked_by_a_recycled_pid(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    for tag in "def":
        _running_on_disk(repo, tag * 32, pid_birth=psutil.Process().create_time() - 100.0)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["state"] == "running"


def test_the_banner_text_quoted_in_agent_output_is_not_a_truncation(repo):
    """This module's own source contains the banner verbatim, so a fired
    workflow that merely printed `fire.py` used to classify its own clean run
    as truncated."""
    quoted = (
        '    _TRUNCATION_BANNER = "Background tasks still running after"  # terminating\n'
        "  > Background tasks still running after 600s; terminating.\n"
        "the agent said Background tasks still running after 600s; terminating.\n"
    ) + _CLEAN_ENVELOPE
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=quoted))

    assert refreshed["outcome"] == "clean"


def test_the_real_banner_on_its_own_line_still_classifies_truncated(repo):
    """The anchoring must not cost the true positives it was measured on."""
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=_TRUNCATION_LOG))

    assert refreshed["outcome"] == "truncated"


def test_multibyte_log_degrades_only_at_the_window_edges(repo):
    """Head and tail decode separately, so no SYNTHETIC seam is introduced
    mid-stream. A character split by the window boundary itself still costs
    one replacement char at that chunk's edge -- inherent to a bounded read,
    and bounded to the edges rather than loose in the middle."""
    log_path = Path(repo) / "multibyte.log"
    pad = "\u00e9" * fire._LOG_SCAN_WINDOW_BYTES
    log_path.write_text("HEAD-MARKER\n" + pad + "\nTAIL-MARKER\n", encoding="utf-8")

    window = fire._read_log_window(str(log_path))

    assert "HEAD-MARKER" in window
    assert "TAIL-MARKER" in window
    assert window.count("\ufffd") <= 2


def test_write_record_returns_exactly_what_landed_on_disk(repo, script, monkeypatch):
    """A caller holds the same dict the file holds, without annotating twice."""
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    registry_path = fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])

    assert json.loads(registry_path.read_text(encoding="utf-8")) == record


# ---------------------------------------------------------------------------
# `registered_coordinator_dir` resolves BOTH content layouts. A container registers the
# published flat mirror as its content root, where `<root>/coordinator` cannot
# exist -- the private-only join left every fired child with no plugin dir.
# ---------------------------------------------------------------------------


def _patch_content_root(monkeypatch, root):
    monkeypatch.setattr(
        "coordinator_core.content_root.read_content_root",
        lambda: str(root),
    )


def test_native_plugin_dir_resolves_the_private_authoring_tree(tmp_path, monkeypatch):
    root = tmp_path / "coordinator-content-repo"
    (root / "coordinator").mkdir(parents=True)
    _patch_content_root(monkeypatch, root)
    assert fire.registered_coordinator_dir() == str(root / "coordinator")


def test_native_plugin_dir_resolves_the_published_flat_mirror(tmp_path, monkeypatch):
    root = tmp_path / "coordinator-claude"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    _patch_content_root(monkeypatch, root)
    assert fire.registered_coordinator_dir() == str(root)


def test_native_plugin_dir_still_rejects_a_bare_directory(tmp_path, monkeypatch):
    root = tmp_path / "bare"
    root.mkdir()
    _patch_content_root(monkeypatch, root)
    assert fire.registered_coordinator_dir() is None


# ---------------------------------------------------------------------------
# Startup liveness -- an early exit refuses with code, pid, log path, log tail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [0, 7])
def test_child_that_exits_inside_the_startup_window_keeps_handle_code_and_log(
    repo, script, monkeypatch, code
):
    _patch_plugin_dir(monkeypatch)

    def make_popen(*a, **k):
        k["stdout"].write(b"boom: refused flag\n")
        k["stdout"].flush()
        return _FakePopen(*a, poll_sequence=[code], pid=999, **k)

    monkeypatch.setattr(fire.subprocess, "Popen", make_popen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))
    assert record["state"] == "exited"
    assert record["exit_code"] == code and record["pid"] == 999
    assert record["startup_exit"] and record["execution_started"] is True
    assert record["log_path"].endswith(".log")
    assert "boom: refused flag" in record["startup_log_tail"]


def test_child_that_stays_alive_reports_pid_and_log_path(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(
        fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, pid=31337, **k)
    )
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["state"] == "running"
    assert record["pid"] == 31337
    assert record["log_path"].endswith(".log")
    assert Path(record["log_path"]).exists()


def test_startup_liveness_window_stays_inside_the_brightline():
    assert fire._LIVENESS_POLL_INTERVAL_S * fire._LIVENESS_POLL_ATTEMPTS <= 0.3 + 1e-9


# ---------------------------------------------------------------------------
# fire ownership token + denied outcome
# ---------------------------------------------------------------------------

def test_fire_stamps_receipt_and_passes_the_token_to_the_child(repo, script, monkeypatch):
    from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, fire_token_digest

    receipt_path = Path(str(script) + ".emitted.json")
    receipt_path.write_text(json.dumps({"sha256": "x", "session_id": "emitter"}), encoding="utf-8")
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    token = _FakePopen._instances[0].kwargs["env"][FIRE_TOKEN_ENV]
    stamped = json.loads(receipt_path.read_text(encoding="utf-8"))["fire"]
    assert stamped == {"fire_id": record["fire_id"], "token_sha256": fire_token_digest(token)}
    assert token not in receipt_path.read_text(encoding="utf-8")


_DENIED_ENVELOPE = json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "session_id": "child",
    "permission_denials": [{"tool_name": "Workflow", "tool_input": {}}],
    "result": "Blocked: p.workflow.mjs was emitted by a DIFFERENT session -- refusing to fire.",
}) + "\n"


def test_a_permission_denial_in_the_envelope_is_outcome_denied_with_the_reason(repo):
    refreshed = fire._refresh_record_state(_exited_record(repo, log_text=_DENIED_ENVELOPE))

    assert refreshed["outcome"] == "denied"
    assert "Workflow" in refreshed["outcome_basis"]
    assert "refusing to fire" in refreshed["outcome_basis"]
    assert refreshed["driver_session_id"] == "child"


def test_a_guard_quote_without_a_denial_entry_is_still_denied(repo):
    env = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "permission_denials": [], "result": "x\nfoo -- refusing to fire.\n"})
    assert fire._refresh_record_state(_exited_record(repo, log_text=env + "\n"))["outcome"] == "denied"


def test_unknown_computed_while_running_is_reclassified_once_exited(repo):
    live = _exited_record(
        repo, log_text=_DENIED_ENVELOPE, outcome="unknown",
        outcome_basis=fire._NOT_ENDED_BASIS, _annotation_version=fire._ANNOTATION_VERSION,
    )
    assert fire._refresh_record_state(live)["outcome"] == "denied"


def _stage_run(repo, run_id, stage):
    run_dir = Path(repo) / "state" / "warp" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


def test_prompt_permits_one_overflow_read_and_still_relays_only_land_run():
    prompt = fire.render_prompt("plans/script.mjs")
    assert "Read that file once" in prompt
    assert "dispatch.land_run" in prompt
    assert "dispatch.terminal_commit" not in prompt


def test_fire_status_op_reports_not_landed_for_clean_exit_before_land(repo):
    from coordinator_core.ops.workflow_fire import op

    _stage_run(repo, "run-a", "staged")
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-a", repo_root=str(repo))
    fire._write_record(fire._record_path(fire._registry_dir(str(repo)), record["fire_id"]), record)

    reply = op._workflow_fire_status({"fire_id": record["fire_id"]}, repo_root=Path(repo))

    assert reply["outcome"] == "not_landed"
    assert "'staged'" in reply["outcome_basis"]


def test_fire_status_op_resolves_run_id_without_fire_id(repo):
    from coordinator_core.ops.workflow_fire import op

    _stage_run(repo, "run-c", "staged")
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-c", repo_root=str(repo))
    fire._write_record(fire._record_path(fire._registry_dir(str(repo)), record["fire_id"]), record)

    reply = op._workflow_fire_status({"run_id": "run-c"}, repo_root=Path(repo))

    assert reply["fire_id"] == record["fire_id"]
    assert reply["run_id"] == "run-c"


def test_fire_status_op_run_id_with_several_records_is_ambiguous_not_the_newest(repo):
    from coordinator_core.ops.workflow_fire import op

    _stage_run(repo, "run-d", "staged")
    ids = {}
    for tag, started in (("1", 1_000_000.0), ("2", 3_000_000.0), ("3", 2_000_000.0)):
        record = _exited_record(
            repo, log_text=_CLEAN_ENVELOPE, run_id="run-d", repo_root=str(repo),
            fire_id=tag * 32, started_at=started,
        )
        fire._write_record(fire._record_path(fire._registry_dir(str(repo)), record["fire_id"]), record)
        ids[tag] = record["fire_id"]

    reply = op._workflow_fire_status({"run_id": "run-d"}, repo_root=Path(repo))

    assert reply["found"] is False and "fire_id" not in reply
    assert reply["ownership"] == "ambiguous" and sorted(reply["candidates"]) == sorted(ids.values())


def test_fire_status_op_unknown_run_id_is_not_found_and_neither_param_refuses(repo):
    from coordinator_core.ops.workflow_fire import op

    missing = op._workflow_fire_status({"run_id": "no-such-run"}, repo_root=Path(repo))
    assert missing["run_id"] == "no-such-run" and missing["found"] is False
    assert missing["ownership"] == "unavailable" and "fire_id" not in missing
    with pytest.raises(ValueError, match="requires param: fire_id"):
        op._workflow_fire_status({}, repo_root=Path(repo))


def test_clean_exit_with_no_run_stage_is_not_landed(repo):
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-b", repo_root=str(repo))
    refreshed = fire._refresh_record_state(record)
    assert refreshed["outcome"] == "not_landed"
    assert "never staged" in refreshed["outcome_basis"]


def _chained_child(repo, parent, child="warp-2026-12-04-child-20261204T003707-435a19", script=True):
    from coordinator_core.ops.dispatch_emit import minted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
    from coordinator_core.session import record_homes

    (Path(record_homes.home_dir(str(repo), "warp")) / child).mkdir(parents=True, exist_ok=True)
    rd = Path(repo) / RECORD_DIR_ROOT / child
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"chain_parent": parent}), encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    if script:
        rel = Path(repo) / f"{RUN_DIR_ROOT}/{child}{minted_run.RUN_SCRIPT_SUFFIX}"
        rel.parent.mkdir(parents=True, exist_ok=True)
        rel.write_text("// launcher child\n", encoding="utf-8")
    return child


def test_clean_exit_of_a_chained_sizing_is_chained_with_a_start_handoff(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import headless

    def _no_start(*_a, **_k):
        raise fire.ChildSpawnFailedError("launcher unavailable")

    monkeypatch.setattr(headless, "start", _no_start)
    _stage_run(repo, "run-ch", "sizing")
    ledger.bind_verified_route(repo, "run-ch", {
        "version": 1, "session_id": "11111111-1111-4111-8111-111111111111", "provider": "claude",
    })
    child = _chained_child(repo, "run-ch")
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-ch", repo_root=str(repo))
    refreshed = fire._refresh_record_state(record)
    assert refreshed["outcome"] == "chained"
    assert refreshed["chained"]["child_run_id"] == child
    handoff = refreshed["chained"]["start_handoff"]
    assert handoff["status"] == "start_handoff" and handoff["run_id"] == child
    assert handoff["script_path"] and "fire_args" in handoff
    assert refreshed["chained"]["due"] is True and refreshed["chained"]["started"] is False
    stamp = fire.start_due_chained_child(repo, refreshed)
    assert stamp["started"] is False and stamp["start_error"] == "ChildSpawnFailedError" and stamp["start_handoff"] == handoff


def test_unchained_parent_at_a_non_landed_stage_stays_not_landed(repo):
    _stage_run(repo, "run-nc", "sizing")
    _chained_child(repo, "some-other-parent")
    refreshed = fire._refresh_record_state(
        _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-nc", repo_root=str(repo))
    )
    assert refreshed["outcome"] == "not_landed" and "chained" not in refreshed


def test_a_settled_not_landed_record_is_reclassified_chained_once_by_the_version_bump(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", lambda *_a, **_k: {"fire_id": "c" * 32})
    _stage_run(repo, "run-old", "sizing")
    child = _chained_child(repo, "run-old")
    record = _exited_record(
        repo, log_text=_CLEAN_ENVELOPE, run_id="run-old", repo_root=str(repo),
        outcome="not_landed", outcome_basis="old", _annotation_version=fire._ANNOTATION_VERSION - 1,
    )
    once = fire._refresh_record_state(record)
    assert once["outcome"] == "chained" and once["chained"]["child_run_id"] == child
    monkeypatch.setattr(fire, "_classify_outcome", lambda r: pytest.fail("a settled chained record was re-classified"))
    assert fire._refresh_record_state(once)["outcome"] == "chained"


def test_clean_exit_after_land_stays_clean(repo):
    _stage_run(repo, "run-c", "landed")
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-c", repo_root=str(repo))
    assert fire._refresh_record_state(record)["outcome"] == "clean"


def test_clean_exit_without_run_id_stays_clean(repo):
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, repo_root=str(repo))
    assert fire._refresh_record_state(record)["outcome"] == "clean"


def test_not_landed_does_not_mask_a_failed_envelope(repo):
    failed = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}) + "\n"
    record = _exited_record(repo, log_text=failed, run_id="run-d", repo_root=str(repo))
    assert fire._refresh_record_state(record)["outcome"] == "failed"


def test_not_landed_is_settled_and_not_reread(repo, monkeypatch):
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id="run-e", repo_root=str(repo))
    settled = fire._refresh_record_state(record)
    assert settled["outcome"] == "not_landed"
    monkeypatch.setattr(
        fire, "_classify_outcome", lambda r: pytest.fail("a settled not_landed was re-classified")
    )
    assert fire._refresh_record_state(settled)["outcome"] == "not_landed"


def test_fire_workflow_stores_run_id_on_the_record(repo, script, monkeypatch):
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    record = fire.fire_workflow(str(script), cwd=str(repo), run_id="run-f")
    assert record["run_id"] == "run-f"


def test_native_fire_publishes_the_matching_admission(repo, script, monkeypatch):
    from uuid import uuid4
    from coordinator_core.ops.dispatch_emit import ask_contract, requirements_ledger
    from coordinator_core.tui_status import session_status
    from coordinator_core.warm import breadcrumb

    owner = session_status.SessionOwner(str(uuid4()), "gen-native", repo_root=repo)
    monkeypatch.setattr(session_status, "registered_session_owner", lambda sid: owner if sid == owner.session_id else None)
    monkeypatch.setattr(session_status, "settings_home", lambda: repo / "test-settings")
    monkeypatch.setattr(session_status, "current_pm_turn", lambda *_: "turn-1")
    monkeypatch.setattr(breadcrumb, "handover_pending_remaining_secs", lambda: 0)
    store = session_status.SessionStatusStore()
    generation = store.admit_request(owner, repo)
    route = {"version": 1, "session_id": owner.session_id, "provider": "claude"}
    requirements_ledger.start(repo, "run-admitted", verified_em_route=route, request_generation=generation)
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    record = fire.fire_workflow(str(script), cwd=str(repo), run_id="run-admitted", caller_session_id=owner.session_id)
    assert record["request_generation"] == generation
    assert store.request_binding(owner.session_id, repo)["fire_id"] == record["fire_id"]
    stage = ask_contract.read_run_stage(repo, "run-admitted")
    assert (stage["fire_id"], stage["registration_generation"]) == (record["fire_id"], owner.generation)


@pytest.mark.parametrize(
    "extra, live",
    [({"pid_birth": None}, False), ({"pid_birth": None, "pid_birth_denied": True}, True),
     ({"pid_birth": "x"}, False), ({"pid_birth": psutil.Process().create_time()}, True)],
)
def test_headless_owner_liveness_follows_the_driver_birth_rules(extra, live):
    from coordinator_core.ops.workflow_fire import notify

    assert notify._headless_owner_live({"pid": os.getpid(), **extra}) is live


_UNSTAGED_RUN = "warp-2026-12-11-never-staged-0a1b2c-20261211T000000-aaaaaa"


def _unstaged_fire(repo, monkeypatch, **extra):
    """A fire whose dead driver left a clean terminal envelope and no run-stage; `_commit` is stubbed and no real halt commit spawns."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(Path(repo) / "settings"))
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    commits: list = []
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: commits.append(a[1]) or {"committed": True, "sha": "abc"})
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    log = Path(repo) / "fire.log"
    log.write_text(_CLEAN_ENVELOPE, encoding="utf-8")
    record = {"fire_id": "u" * 32, "state": "running", "pid": 999999, "execution_started": True, "log_path": str(log),
              "repo_root": str(repo), "run_id": _UNSTAGED_RUN, "script_path": str(Path(repo) / "s.mjs"), "sha256": "x",
              "reserved_at": 1.0, "started_at": 1.0, "caller_session_id": "caller-session-1", **extra}
    fire._write_record(fire._record_path(fire._registry_dir(str(repo)), record["fire_id"]), record)
    return record, commits


def test_never_staged_clean_exit_refreshed_twice_writes_one_unstaged_halt(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    record, commits = _unstaged_fire(repo, monkeypatch)
    first = fire.fire_status(record["fire_id"], cwd=str(repo))
    failed_fire_halt.join_commits()
    marker_path = record_dir(Path(repo), _UNSTAGED_RUN) / halted_run.HALTED_FILE
    written = marker_path.read_bytes()
    second = fire.fire_status(record["fire_id"], cwd=str(repo))
    failed_fire_halt.join_commits()

    marker = json.loads(written)
    assert marker["halted"] == "driver_exited_unstaged" and marker["stage_reached"] == "none"
    assert marker["owner_session"] == "caller-session-1" and marker["exit_receipt"]["fire_id"] == record["fire_id"]
    assert marker.get("sizing_rel") or marker["sizing_rel_absent_reason"]
    assert halt_refire.is_exit_next_action(marker["next_action"]) or halt_refire.is_refire_next_action(marker["next_action"])
    assert first["outcome"] == second["outcome"] == "not_landed"
    assert first["unlanded_halt"]["runs"] == [_UNSTAGED_RUN] == second["unlanded_halt"]["runs"]
    assert second["unlanded_halt"]["at"] == first["unlanded_halt"]["at"]
    assert marker_path.read_bytes() == written
    assert commits == [_UNSTAGED_RUN]


def test_a_failed_driver_envelope_still_halts_run_failed_not_unstaged(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    record, _commits = _unstaged_fire(repo, monkeypatch)
    Path(record["log_path"]).write_text('{"is_error":true,"subtype":"error_during_execution","type":"result"}\n', encoding="utf-8")
    refreshed = fire.fire_status(record["fire_id"], cwd=str(repo))
    failed_fire_halt.join_commits()
    marker = halted_run._read(record_dir(Path(repo), _UNSTAGED_RUN))
    assert refreshed["outcome"] == "failed"
    assert marker is None or marker["halted"] != "driver_exited_unstaged"


def test_a_headless_fire_never_classifies_not_landed_so_it_takes_no_unstaged_halt(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    record, commits = _unstaged_fire(repo, monkeypatch, executor="headless", state="exited", exit_code=0,
                                     outcome="clean", outcome_basis="headless workflow returned and terminal action accepted",
                                     _annotation_version=fire._ANNOTATION_VERSION)
    refreshed = fire.fire_status(record["fire_id"], cwd=str(repo))
    failed_fire_halt.join_commits()
    assert refreshed["outcome"] == "clean" and "unlanded_halt" not in refreshed
    assert halted_run._read(record_dir(Path(repo), _UNSTAGED_RUN)) is None and commits == []
