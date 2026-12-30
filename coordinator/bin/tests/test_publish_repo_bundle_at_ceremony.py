"""`coordinator/bin/publish-repo-bundle-at-ceremony.py` -- the detached sequencer
spawned by `scip-rebuild-at-ceremony.py` that waits on `scip-rebuild --ceremony NAME`
then publishes via example-retrieval-repo's `publish-repo-bundle` verb.

WHAT THESE PIN (docs/plans/2026-09-26-wire-repo-index-bundle-verbs.md, row C2):
`run()` never raises and always returns a single reportable line; a rebuild that
does not exit 0 never reaches the publish call; a publish exit 4 is mapped to a
named fix and is never blind-retried at the same HEAD; every subprocess call
passes `no_console_creationflags()`. `_run_and_wait` is monkeypatched throughout
so no real example-retrieval-repo process is ever launched from this test.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.session_hub_path import hub_for_common

pytestmark = pytest.mark.complete

_TOOL = Path(__file__).resolve().parents[1] / "publish-repo-bundle-at-ceremony.py"


def _load():
    """`spec_from_file_location`, not `import_module` -- the filename is
    hyphenated and not a valid dotted identifier."""
    spec = importlib.util.spec_from_file_location("_publish_repo_bundle_at_ceremony", _TOOL)
    assert spec and spec.loader, f"unloadable: {_TOOL}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tool():
    return _load()


@pytest.fixture()
def fake_cli(tmp_path):
    exe = tmp_path / "project-rag-cli.exe"
    exe.write_text("", encoding="utf-8")
    return exe


def test_tool_exists_and_is_executable_python():
    assert _TOOL.is_file(), f"missing {_TOOL}"
    compile(_TOOL.read_text(encoding="utf-8"), str(_TOOL), "exec")


def test_resolve_registry_key_reads_the_registry_without_spawning(tool, monkeypatch, tmp_path):
    reader = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
    (tmp_path / "bin").mkdir()
    shutil.copy2(reader, tmp_path / "bin" / reader.name)
    (tmp_path / "machine-local").mkdir()
    (tmp_path / "machine-local" / "registry.toml").write_text('"demo.key" = "stored"\n', encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)

    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "run", boom)

    assert tool._resolve_registry_key("demo.key") == ("stored", None)
    value, reason = tool._resolve_registry_key("demo.unset")
    assert value is None and reason.startswith("registry key 'demo.unset' unresolved")


def test_bad_ceremony_name_rejected(tool):
    result = tool.run("Bad Name", Path("."))
    assert result.startswith("publish-repo-bundle: skipped -- invalid --ceremony name")


def test_cli_override_missing_file_skips(tool, tmp_path):
    result = tool.run("handoff", tmp_path, cli_override=str(tmp_path / "nope.exe"))
    assert result.startswith("publish-repo-bundle: skipped -- --cli names a file that does not exist")


def test_stale_registry_pointer_with_no_installed_cli_is_a_defect(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(tmp_path / "gone.exe"), None))
    monkeypatch.setattr(tool, "_installed_cli", lambda: None)
    result = tool.run("handoff", tmp_path)
    assert result.startswith("publish-repo-bundle: defect -- registry key names a file that does not exist")


def test_stale_registry_pointer_falls_back_to_installed_cli(tool, monkeypatch, tmp_path, fake_cli):
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(tmp_path / "gone.exe"), None))
    monkeypatch.setattr(tool, "_installed_cli", lambda: fake_cli)
    calls = _calls_recorder(monkeypatch, tool, [(3, "", "lock held")])
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)
    result = tool.run("handoff", tmp_path)
    assert "defect" not in result
    assert calls[0][0] == str(fake_cli)


def test_installed_cli_found_on_path(tool, monkeypatch, tmp_path):
    import sys

    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / ("project-rag-cli.exe" if sys.platform == "win32" else "project-rag-cli")
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    assert tool._installed_cli().resolve() == exe.resolve()


def test_registry_key_unresolved_skips_where_example_retrieval_repo_is_absent(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (None, "registry key unset"))
    result = tool.run("handoff", tmp_path)
    assert result == "publish-repo-bundle: skipped -- registry key unset"


def test_registry_key_unresolved_is_a_defect_where_example_retrieval_repo_is_registered(tool, monkeypatch, tmp_path):
    registry = {"repos.project_rag": str(tmp_path)}
    monkeypatch.setattr(
        tool, "_resolve_registry_key", lambda key: (registry.get(key), None if key in registry else "unset")
    )
    result = tool.run("handoff", tmp_path)
    assert result == "publish-repo-bundle: defect -- unset, but repos.project_rag is registered"


_NOT_LANDED = (0, json.dumps({"land": {"verdict": "local_index_present"}}), "")


def _calls_recorder(monkeypatch, tool, results, pull=_NOT_LANDED):
    """Feeds successive rebuild/publish `_run_and_wait` calls the given (code, stdout,
    stderr) tuples in order, and records the argv each of those calls was made with.
    A `pull-repo-bundle` call is answered by `pull` and recorded in `calls.pulls`."""
    class _Calls(list):
        pulls: list[list[str]]

    calls = _Calls()
    calls.pulls = []
    iterator = iter(results)

    def fake(argv, cwd, timeout):
        if argv[1] == "pull-repo-bundle":
            calls.pulls.append(argv)
            return pull
        calls.append(argv)
        return next(iterator)

    monkeypatch.setattr(tool, "_run_and_wait", fake)
    return calls


def test_rebuild_exit3_skips_no_publish(tool, monkeypatch, tmp_path, fake_cli):
    calls = _calls_recorder(monkeypatch, tool, [(3, "", "lock held")])
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    result = tool.run("handoff", tmp_path, cli_override=str(fake_cli))

    assert result == "publish-repo-bundle: skipped -- scip-rebuild exited 3 (rebuild lock held elsewhere), no publish"
    assert len(calls) == 1  # only the rebuild call, publish never invoked


def test_rebuild_exit1_skips_no_publish(tool, monkeypatch, tmp_path, fake_cli):
    calls = _calls_recorder(monkeypatch, tool, [(1, "", "boom")])
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    result = tool.run("handoff", tmp_path, cli_override=str(fake_cli))

    assert result.startswith("publish-repo-bundle: skipped -- scip-rebuild exited 1")
    assert len(calls) == 1


def test_rebuild_timeout_skips_no_publish(tool, monkeypatch, tmp_path, fake_cli):
    calls = _calls_recorder(monkeypatch, tool, [(None, "", "")])
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    result = tool.run("handoff", tmp_path, cli_override=str(fake_cli))

    assert result == "publish-repo-bundle: skipped -- scip-rebuild timed out, no publish"
    assert len(calls) == 1


def test_rebuild_ok_suggests_the_publish_and_never_runs_it(tool, monkeypatch, tmp_path, fake_cli):
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    calls = _calls_recorder(monkeypatch, tool, [(0, "", "")])
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(tool, "_current_head", lambda root: "deadbeef")

    result = tool.run("run-close", repo_root, cli_override=str(fake_cli), repo_slug="acme/widgets")

    assert calls == [[str(fake_cli), "scip-rebuild", "--ceremony", "run-close"]]
    assert result.startswith("publish-repo-bundle: not run -- it can embed")
    assert "publish-repo-bundle --project-root" in result and result.endswith("--repo acme/widgets")
    record = json.loads((hub_for_common(tmp_path / "common") / "publish-repo-bundle-last.json").read_text("utf-8"))
    assert record["head"] == "deadbeef" and record["line"] == result


def _landed(verdict):
    return (0, "noise line\n" + json.dumps({"land": {"verdict": verdict}}), "")


def test_pull_landed_ends_run_without_rebuild_or_publish_and_records_it(tool, monkeypatch, tmp_path, fake_cli):
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    calls = _calls_recorder(monkeypatch, tool, [], pull=_landed("landed"))
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(tool, "_current_head", lambda root: "deadbeef")

    result = tool.run("handoff", repo_root, cli_override=str(fake_cli))

    assert calls == []  # no scip-rebuild, no publish-repo-bundle
    assert calls.pulls == [[str(fake_cli), "pull-repo-bundle", "--project-root", str(repo_root), "--json"]]
    assert result.startswith("publish-repo-bundle: landed")
    record = json.loads((hub_for_common(tmp_path / "common") / "publish-repo-bundle-last.json").read_text("utf-8"))
    assert record["exit_code"] == 0
    assert record["head"] == "deadbeef"
    assert record["line"] == result


@pytest.mark.parametrize(
    "pull",
    [
        _landed("local_index_present"),
        _landed("unknown_keep_local"),
        _landed("some_future_verdict"),
        (1, "", "ERROR: pull-repo-bundle failed: boom"),
        (4, "", "no target repo"),
        (2, "", "invalid choice: 'pull-repo-bundle'"),
        (None, "", ""),
        (0, "not json at all", ""),
        (0, "", ""),
    ],
)
def test_pull_not_landed_falls_through_to_the_rebuild_only(tool, monkeypatch, tmp_path, fake_cli, pull):
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    calls = _calls_recorder(monkeypatch, tool, [(0, "", "")], pull=pull)
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(tool, "_current_head", lambda root: "deadbeef")

    result = tool.run("handoff", repo_root, cli_override=str(fake_cli))

    assert len(calls.pulls) == 1
    assert [c[1] for c in calls] == ["scip-rebuild"]
    assert result.startswith("publish-repo-bundle: not run")


def test_pull_landed_is_read_from_pretty_printed_json(tool, monkeypatch, tmp_path, fake_cli):
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    pretty = (0, json.dumps({"land": {"verdict": "landed"}}, indent=2), "")
    calls = _calls_recorder(monkeypatch, tool, [], pull=pretty)
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(tool, "_current_head", lambda root: "deadbeef")

    result = tool.run("handoff", repo_root, cli_override=str(fake_cli))

    assert calls == []
    assert result.startswith("publish-repo-bundle: landed")


def test_pull_passes_repo_slug_through(tool, monkeypatch, tmp_path, fake_cli):
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    calls = _calls_recorder(monkeypatch, tool, [], pull=_landed("landed"))
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(tool, "_current_head", lambda root: "deadbeef")

    tool.run("handoff", repo_root, cli_override=str(fake_cli), repo_slug="acme/widgets")

    assert calls.pulls[0][-2:] == ["--repo", "acme/widgets"]


def test_no_console_creationflags_used_by_run_and_wait(tool, monkeypatch, tmp_path):
    """Assert the real `_run_and_wait` (not the monkeypatched fake used above)
    passes `no_console_creationflags()` kwargs into `subprocess.Popen`."""
    captured = {}

    class _FakeProc:
        returncode = 0

        def communicate(self, timeout=None):
            return "", ""

    def fake_popen(argv, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(tool.subprocess, "Popen", fake_popen)
    tool._run_and_wait(["irrelevant"], tmp_path, 5)

    expected = tool.no_console_creationflags()
    for key, value in expected.items():
        assert captured.get(key) == value


def _lease(tmp_path):
    """Where `_run_and_wait` puts the single-rebuild lease for a cwd with no `.git`."""
    return hub_for_common(tmp_path) / "scip-rebuild-lease.json"


def _forbid_popen(tool, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("Popen reached")

    monkeypatch.setattr(tool.subprocess, "Popen", boom)


def _patch_admission(monkeypatch, admitted):
    import coordinator_core.bash_guards._heavy_command_class as hcc

    verdict = hcc.SpawnAdmission(admitted, "HOLD scip-rebuild: test" if not admitted else "ADMIT", "scip-rebuild", 4.0)
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: verdict)
    monkeypatch.setattr(hcc, "register_spawn", lambda *a, **k: None)


def _fake_pids(tool, monkeypatch, alive, started=None):
    killed = []
    monkeypatch.setattr(tool, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(tool, "_proc_started", lambda pid: (started or {}).get(pid))
    monkeypatch.setattr(tool, "_kill_tree", killed.append)
    return killed


def test_second_concurrent_rebuild_is_deduped_without_spawning(tool, monkeypatch, tmp_path):
    _fake_pids(tool, monkeypatch, alive={9001})
    lease = _lease(tmp_path)
    lease.parent.mkdir(parents=True)
    lease.write_text(json.dumps({"sequencer_pid": 9001, "child_pid": None}), encoding="utf-8")
    _forbid_popen(tool, monkeypatch)
    code, _out, err = tool._run_and_wait(["cli", "scip-rebuild"], tmp_path, 5)
    assert code is None and err.startswith("dedupe: ")
    assert lease.is_file(), "the live holder's lease must survive a deduped caller"


def test_dead_sequencers_orphaned_rebuild_is_reaped_and_lease_retaken(tool, monkeypatch, tmp_path):
    import os

    killed = _fake_pids(tool, monkeypatch, alive={9002})
    lease = _lease(tmp_path)
    lease.parent.mkdir(parents=True)
    lease.write_text(
        json.dumps({"sequencer_pid": 9001, "child_pid": 9002, "child_started": None}), encoding="utf-8"
    )
    assert tool._claim_lease(lease) is None
    assert killed == [9002]
    assert json.loads(lease.read_text(encoding="utf-8"))["sequencer_pid"] == os.getpid()


def test_recycled_child_pid_is_not_killed(tool, monkeypatch, tmp_path):
    killed = _fake_pids(tool, monkeypatch, alive={9002}, started={9002: 500.0})
    lease = _lease(tmp_path)
    lease.parent.mkdir(parents=True)
    lease.write_text(
        json.dumps({"sequencer_pid": 9001, "child_pid": 9002, "child_started": 1.0}), encoding="utf-8"
    )
    assert tool._claim_lease(lease) is None
    assert killed == []


def test_refused_admission_spawns_nothing_and_frees_the_lease(tool, monkeypatch, tmp_path):
    _patch_admission(monkeypatch, admitted=False)
    _forbid_popen(tool, monkeypatch)
    code, _out, err = tool._run_and_wait(["cli", "scip-rebuild"], tmp_path, 5)
    assert code is None and err.startswith("admission: HOLD")
    assert not _lease(tmp_path).exists()


def test_timeout_kills_the_rebuild_tree_and_frees_the_lease(tool, monkeypatch, tmp_path):
    import subprocess

    _patch_admission(monkeypatch, admitted=True)
    killed = []

    class _Hung:
        pid = 4242

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("cli", timeout)

        def poll(self):
            return None

    monkeypatch.setattr(tool.subprocess, "Popen", lambda argv, **kw: _Hung())
    monkeypatch.setattr(tool, "_kill_tree", killed.append)
    monkeypatch.setattr(tool, "_bind_child_to_caller", lambda proc: None)
    code, _out, err = tool._run_and_wait(["cli", "scip-rebuild"], tmp_path, 1)
    assert (code, err) == (None, "")
    assert killed == [4242]
    assert not _lease(tmp_path).exists()


def test_admitted_rebuild_is_leased_while_running_then_released(tool, monkeypatch, tmp_path):
    _patch_admission(monkeypatch, admitted=True)
    seen = {}

    class _Proc:
        pid = 5151
        returncode = 0

        def communicate(self, timeout=None):
            seen["lease"] = json.loads(_lease(tmp_path).read_text(encoding="utf-8"))
            return "", ""

        def poll(self):
            return 0

    monkeypatch.setattr(tool.subprocess, "Popen", lambda argv, **kw: _Proc())
    monkeypatch.setattr(tool, "_bind_child_to_caller", lambda proc: None)
    assert tool._run_and_wait(["cli", "scip-rebuild"], tmp_path, 5)[0] == 0
    assert seen["lease"]["child_pid"] == 5151
    assert not _lease(tmp_path).exists()


@pytest.mark.parametrize("timed_out", [False, True])
def test_run_and_wait_frees_its_admission_reservation_on_exit_and_on_timeout(tool, monkeypatch, tmp_path, timed_out):
    import subprocess

    import coordinator_core.bash_guards._heavy_command_class as hcc

    _patch_admission(monkeypatch, admitted=True)
    released = []
    monkeypatch.setattr(hcc, "release_spawn", lambda key, pid, host=None: released.append((key, pid)))

    class _Proc:
        pid = 6161
        returncode = 0

        def communicate(self, timeout=None):
            if timed_out:
                raise subprocess.TimeoutExpired("cli", timeout)
            return "", ""

        def poll(self):
            return None if timed_out else 0

    monkeypatch.setattr(tool.subprocess, "Popen", lambda argv, **kw: _Proc())
    monkeypatch.setattr(tool, "_bind_child_to_caller", lambda proc: None)
    monkeypatch.setattr(tool, "_kill_tree", lambda pid: None)
    code = tool._run_and_wait(["cli", "scip-rebuild"], tmp_path, 1)[0]
    assert code == (None if timed_out else 0)
    assert released == [("scip-rebuild", 6161)]


def test_run_reports_dedupe_and_does_not_publish(tool, monkeypatch, tmp_path, fake_cli):
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: None)
    calls = _calls_recorder(monkeypatch, tool, [(None, "", "dedupe: a rebuild is already running (sequencer pid 7)")])
    result = tool.run("handoff", tmp_path, cli_override=str(fake_cli))
    assert result.startswith("publish-repo-bundle: skipped -- scip-rebuild deduped")
    assert len(calls) == 1


def test_main_always_exits_zero_on_registry_failure(tool, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (None, "registry key unset"))
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "skipped" in out


def test_main_exits_zero_even_on_unexpected_exception(tool, monkeypatch, tmp_path, capsys):
    def _boom(ceremony, repo_root, cli_override=None, repo_slug=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(tool, "run", _boom)
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "unexpected error" in out


def _plugin_cache_copy(tmp_path):
    """The sequencer laid out as a versioned plugin-cache copy: its bin/lib and lib siblings, no engine."""
    coordinator = Path(__file__).resolve().parents[2]
    cache = tmp_path / "plugin-cache" / "coordinator" / "9.9.9"
    shutil.copytree(coordinator / "bin" / "lib", cache / "bin" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    (cache / "lib").mkdir(parents=True)
    shutil.copy2(coordinator / "lib" / "win_portability.py", cache / "lib" / "win_portability.py")
    shutil.copy2(_TOOL, cache / "bin" / _TOOL.name)
    assert not (cache.parent / "coordinator_core").exists() and not (cache / "coordinator_core").exists()
    return cache / "bin" / _TOOL.name


def _recording_cli(directory, verdict):
    body = json.dumps({"land": {"verdict": verdict}})
    if os.name == "nt":
        exe = directory / "project-rag-cli.cmd"
        exe.write_text(f'@echo off\r\necho %*>>"%~dp0calls.log"\r\necho {body}\r\n', encoding="utf-8")
    else:
        exe = directory / "project-rag-cli"
        exe.write_text(f"#!/bin/sh\necho \"$@\" >> \"$(dirname \"$0\")/calls.log\"\necho '{body}'\n", encoding="utf-8")
        exe.chmod(0o755)
    return exe


def test_plugin_cache_copy_resolves_the_engine_and_reaches_pull_repo_bundle(tmp_path):
    script = _plugin_cache_copy(tmp_path)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    exe = _recording_cli(tmp_path, "landed")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["COORDINATOR_ENGINE_ROOT"] = str(Path(__file__).resolve().parents[3])

    proc = subprocess.run(
        [sys.executable, str(script), "--ceremony", "handoff", "--repo-root", str(repo), "--cli", str(exe)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(tmp_path),
    )

    assert "No module named" not in proc.stdout + proc.stderr
    assert proc.stdout.strip().startswith("publish-repo-bundle: landed"), proc.stdout + proc.stderr
    logged = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "pull-repo-bundle" in logged and "scip-rebuild" not in logged
    assert (hub_for_common(repo / ".git") / "publish-repo-bundle-last.json").is_file()


def test_plugin_cache_copy_without_an_engine_fails_loud_not_with_a_bare_import_error(tmp_path):
    script = _plugin_cache_copy(tmp_path)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    exe = _recording_cli(tmp_path, "landed")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "COORDINATOR_ENGINE_ROOT")}
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "empty-settings-home")

    proc = subprocess.run(
        [sys.executable, str(script), "--ceremony", "handoff", "--repo-root", str(repo), "--cli", str(exe)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(tmp_path),
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "No module named 'coordinator_core'" not in proc.stdout + proc.stderr
    assert proc.stdout.strip().startswith("publish-repo-bundle: engine-unresolved -- ")
    assert len(proc.stdout.strip().splitlines()) == 1


def test_main_exits_one_with_a_named_line_when_the_engine_does_not_resolve(tool, monkeypatch, tmp_path, capsys):
    def _no_engine():
        raise tool.EngineUnresolved("no engine on any rung")

    monkeypatch.setattr(tool, "_engine", _no_engine)
    monkeypatch.setattr(tool, "_git_common_dir", lambda root: None)
    cli = tmp_path / "cli"
    cli.write_text("", encoding="utf-8")
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path), "--cli", str(cli)])
    assert exit_code == 1
    assert capsys.readouterr().out.strip() == "publish-repo-bundle: engine-unresolved -- no engine on any rung"


def test_engine_raises_unresolved_when_the_ladder_misses(tool, monkeypatch):
    monkeypatch.syspath_prepend(str(_TOOL.parent / "lib"))
    import cc_invoke

    def _miss(script_file):
        raise RuntimeError("every rung missed")

    monkeypatch.setattr(tool, "_ENGINE_READY", False)
    monkeypatch.setattr(cc_invoke, "require_engine_on_path", _miss)
    with pytest.raises(tool.EngineUnresolved, match="every rung missed"):
        tool._engine()


def test_main_passes_cli_and_repo_through(tool, monkeypatch, tmp_path):
    captured = {}

    def fake_run(ceremony, repo_root, cli_override=None, repo_slug=None):
        captured["ceremony"] = ceremony
        captured["repo_root"] = repo_root
        captured["cli_override"] = cli_override
        captured["repo_slug"] = repo_slug
        return "publish-repo-bundle: published"

    monkeypatch.setattr(tool, "run", fake_run)
    exit_code = tool.main(
        [
            "--ceremony",
            "handoff",
            "--repo-root",
            str(tmp_path),
            "--cli",
            "/path/to/cli",
            "--repo",
            "acme/widgets",
        ]
    )
    assert exit_code == 0
    assert captured["cli_override"] == "/path/to/cli"
    assert captured["repo_slug"] == "acme/widgets"


def test_main_lowers_its_priority_and_a_child_inherits_it(tmp_path):
    import subprocess
    import sys

    child = (
        "import os\n"
        "if os.name == 'nt':\n"
        "    import ctypes\n"
        "    k = ctypes.WinDLL('kernel32'); k.GetCurrentProcess.restype = ctypes.c_void_p\n"
        "    k.GetPriorityClass.argtypes = [ctypes.c_void_p]\n"
        "    low = k.GetPriorityClass(k.GetCurrentProcess()) == 0x4000\n"
        "else:\n"
        "    low = os.nice(0) >= 10\n"
        "print('LOW' if low else 'NORMAL')\n"
    )
    probe = (
        "import importlib.machinery, importlib.util, subprocess, sys\n"
        f"l = importlib.machinery.SourceFileLoader('seq', {str(_TOOL)!r})\n"
        "m = importlib.util.module_from_spec(importlib.util.spec_from_loader('seq', l)); l.exec_module(m)\n"
        f"m.run = lambda *a, **k: subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True).stdout.strip()\n"
        f"m.main(['--ceremony', 'run-close', '--repo-root', {str(tmp_path)!r}])\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "LOW", out.stderr
