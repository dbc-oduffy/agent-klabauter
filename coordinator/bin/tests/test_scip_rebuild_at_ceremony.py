"""`coordinator/bin/scip-rebuild-at-ceremony.py` -- the ceremony-triggered
SCIP rebuild trigger, wired to example-retrieval-repo's `scip-rebuild --ceremony NAME`.

WHAT THESE PIN. This tool is best-effort by contract (memo:
state/cross-repo/inbox/2026-09-24-example-retrieval-repo-em-scip-rebuild-ceremony-hook.md) --
it must never fail a ceremony. Every scenario below asserts `main()` returns 0
(never raises) alongside the specific `skipped`/`spawned` line, and the happy
path asserts the spawned argv/cwd rather than letting a real rebuild run --
`subprocess.Popen` is monkeypatched so no real example-retrieval-repo process is ever
launched from this test.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.session_hub_path import hub_for_common

pytestmark = pytest.mark.complete

_TOOL = Path(__file__).resolve().parents[1] / "scip-rebuild-at-ceremony.py"


def _load():
    """`spec_from_file_location`, not `import_module` -- the filename is
    hyphenated and not a valid dotted identifier."""
    spec = importlib.util.spec_from_file_location("_scip_rebuild_at_ceremony", _TOOL)
    assert spec and spec.loader, f"unloadable: {_TOOL}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tool(monkeypatch):
    module = _load()
    # The host's real free memory must not decide a test's path; the floor has its own tests.
    monkeypatch.setattr(module, "available_memory_gb", lambda: 1024.0)
    monkeypatch.delenv(module._MIN_AVAILABLE_GB_ENV, raising=False)
    return module


def test_tool_exists_and_is_executable_python():
    assert _TOOL.is_file(), f"missing {_TOOL}"
    compile(_TOOL.read_text(encoding="utf-8"), str(_TOOL), "exec")


def test_bad_ceremony_name_rejected(tool):
    result = tool.run("Bad Name", Path("."))
    assert result.startswith("scip-rebuild: skipped -- invalid --ceremony name")


def test_bad_ceremony_name_rejected_leading_dash(tool):
    # `[a-z0-9][a-z0-9_-]*` requires an alnum first character.
    result = tool.run("-handoff", Path("."))
    assert result.startswith("scip-rebuild: skipped -- invalid --ceremony name")


def test_resolve_registry_key_reads_the_registry_without_spawning(tool, monkeypatch, tmp_path):
    reader = _TOOL.parents[1] / "templates" / "bin" / "_machine_local.py"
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


def test_registry_key_missing_reader_skips(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "_settings_home", lambda: tmp_path / "no-such-settings-home")
    result = tool.run("handoff", tmp_path)
    assert result.startswith("scip-rebuild: skipped -- machine-local reader not found")


def test_registry_key_points_at_missing_file_is_a_defect(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(
        tool, "_resolve_registry_key", lambda key: (str(tmp_path / "does-not-exist.exe"), None)
    )
    monkeypatch.setattr(tool, "_installed_cli", lambda: None)
    result = tool.run("workstream-complete", tmp_path)
    assert result.startswith("scip-rebuild: defect -- registry key names a file that does not exist")


def _fake_installed_cli(directory: Path) -> Path:
    directory.mkdir()
    exe = directory / ("project-rag-cli.exe" if sys.platform == "win32" else "project-rag-cli")
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_installed_cli_found_on_path(tool, monkeypatch, tmp_path):
    exe = _fake_installed_cli(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(exe.parent))
    assert tool._installed_cli().resolve() == exe.resolve()


def test_installed_cli_absent_is_none(tool, monkeypatch, tmp_path):
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(tool.sysconfig, "get_path", lambda *a, **k: str(tmp_path / "empty"))
    monkeypatch.setattr(tool, "_console_python", lambda: str(tmp_path / "empty" / "python"))
    monkeypatch.setattr(tool.sys, "executable", str(tmp_path / "empty" / "python"))
    assert tool._installed_cli() is None


def test_stale_registry_pointer_falls_back_to_installed_cli(tool, monkeypatch, tmp_path):
    installed = _fake_installed_cli(tmp_path / "bin")
    stale = tmp_path / "gone" / "project-rag-cli.exe"
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(stale), None))
    monkeypatch.setattr(tool, "_installed_cli", lambda: installed)
    captured = {}
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log: captured.update(argv=argv) or True)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)
    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    result = tool.run("workstream-complete", repo_root)
    assert "defect" not in result
    assert captured["argv"][-1] == str(installed)
    assert str(stale) in result and str(installed) in result


def test_registry_key_unresolved_skips_where_example_retrieval_repo_is_absent(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (None, "registry key unset"))
    result = tool.run("merge-to-main", tmp_path)
    assert result == "scip-rebuild: skipped -- registry key unset"


def test_registry_key_unresolved_is_a_defect_where_example_retrieval_repo_is_registered(tool, monkeypatch, tmp_path, capsys):
    registry = {"repos.project_rag": str(tmp_path)}
    monkeypatch.setattr(
        tool, "_resolve_registry_key", lambda key: (registry.get(key), None if key in registry else "unset")
    )
    result = tool.run("workstream-complete", tmp_path)
    assert result == "scip-rebuild: defect -- unset, but repos.project_rag is registered"
    assert tool.main(["--ceremony", "workstream-complete", "--repo-root", str(tmp_path)]) == 0


def test_happy_path_spawns_with_right_argv_and_cwd(tool, monkeypatch, tmp_path):
    """Pins argv shape (the `publish-repo-bundle-at-ceremony.py` sequencer, run
    under `sys.executable`, with `--ceremony`/`--repo-root`/`--cli`) and cwd
    (the target repo root, not this script's own location) -- both load-bearing
    per the memo contract and the row-C3 chaining. `_spawn_detached` is
    monkeypatched wholesale so no real subprocess is ever created."""
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))

    captured = {}

    def fake_spawn(argv, cwd, log_path):
        captured["argv"] = argv
        captured["cwd"] = cwd
        captured["log_path"] = log_path
        return True

    monkeypatch.setattr(tool, "_spawn_detached", fake_spawn)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    result = tool.run("handoff", repo_root)

    assert captured["argv"] == [
        sys.executable,
        str(tool._PUBLISH_SEQUENCER),
        "--ceremony",
        "handoff",
        "--repo-root",
        str(repo_root),
        "--cli",
        str(fake_exe),
    ]
    assert captured["cwd"] == repo_root
    assert result.startswith("scip-rebuild: spawned (handoff) -> ")
    assert str(captured["log_path"]) in result


def test_main_with_ceremony_flag_spawns_exactly_one_detached_child_and_exits_zero(tool, monkeypatch, tmp_path):
    """The pull-first step lives inside the one detached sequencer: the hook still spawns a
    single child with the unchanged `--ceremony` argv and returns 0."""
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    spawned = []
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: spawned.append(argv) or True)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    assert tool.main(["--ceremony", "merging-to-main", "--repo-root", str(repo_root)]) == 0
    assert len(spawned) == 1
    assert spawned[0][2:4] == ["--ceremony", "merging-to-main"]


def test_happy_path_never_waits_on_the_spawned_child(tool, monkeypatch, tmp_path):
    """`run()` returns immediately once `_spawn_detached` reports success --
    it never calls `.wait()`/`.communicate()` on anything, since `_spawn_detached`
    itself is the only subprocess entry point exercised on the happy path."""
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: True)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)

    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    result = tool.run("handoff", repo_root)
    assert result.startswith("scip-rebuild: spawned (handoff) -> ")


def test_prior_publish_line_surfaced_as_second_line(tool, monkeypatch, tmp_path):
    """When the sequencer's last-publish record is present, `run()` prints its
    `line` field as a second output line -- so an exit-4 fix reaches the next
    ceremony's own transcript, not only a log file."""
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: True)

    common_dir = tmp_path / "common"
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: common_dir)

    record_dir = hub_for_common(common_dir)
    record_dir.mkdir(parents=True)
    record_path = record_dir / "publish-repo-bundle-last.json"
    record_path.write_text(
        json.dumps(
            {
                "exit_code": 4,
                "head": "deadbeef",
                "line": "publish-repo-bundle: refused -- reindex --incremental (older than HEAD)",
                "finished_at": "2026-09-26T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    result = tool.run("handoff", repo_root)

    lines = result.splitlines()
    assert lines[0].startswith("scip-rebuild: spawned (handoff) -> ")
    assert lines[1] == "publish-repo-bundle: refused -- reindex --incremental (older than HEAD)"


def test_no_prior_publish_record_means_no_second_line(tool, monkeypatch, tmp_path):
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: True)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: tmp_path / "common-empty")

    repo_root = tmp_path / "target-repo"
    repo_root.mkdir()
    result = tool.run("handoff", repo_root)
    assert "\n" not in result
    assert result.startswith("scip-rebuild: spawned (handoff) -> ")


def test_spawn_failure_still_reports_and_never_raises(tool, monkeypatch, tmp_path):
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: False)

    result = tool.run("handoff", tmp_path)
    assert result.startswith("scip-rebuild: skipped -- failed to spawn")


def test_main_always_exits_zero_on_skip(tool, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tool, "_settings_home", lambda: tmp_path / "no-such-settings-home")
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "skipped" in out


def test_main_exits_zero_even_on_unexpected_exception(tool, monkeypatch, tmp_path, capsys):
    def _boom(ceremony, repo_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(tool, "run", _boom)
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "unexpected error" in out


def _spawnable(tool, monkeypatch, tmp_path, spawned):
    fake_exe = tmp_path / "project-rag-cli.exe"
    fake_exe.write_text("")
    monkeypatch.setattr(tool, "_resolve_registry_key", lambda key: (str(fake_exe), None))
    monkeypatch.setattr(tool, "_spawn_detached", lambda argv, cwd, log_path: spawned.append(argv) or True)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: None)


def test_low_available_memory_skips_without_spawning(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "available_memory_gb", lambda: 5.5)
    line = tool.run("merge-to-main", tmp_path)
    assert line.startswith("scip-rebuild: skipped -- 5.5 GB available")
    assert spawned == []


def _write_lease(common, pid):
    lease = hub_for_common(common) / "scip-rebuild-lease.json"
    lease.parent.mkdir(parents=True)
    lease.write_text(json.dumps({"sequencer_pid": pid, "child_pid": None}), encoding="utf-8")


def test_live_rebuild_lease_dedupes_without_spawning(tool, monkeypatch, tmp_path):
    import os

    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: tmp_path)
    _write_lease(tmp_path, os.getpid())
    line = tool.run("handoff", tmp_path)
    assert line.startswith("scip-rebuild: skipped -- a rebuild is already running")
    assert spawned == []


def test_stale_rebuild_lease_does_not_block_the_spawn(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "_git_common_dir", lambda repo_root: tmp_path)
    _write_lease(tmp_path, 2**22 + 12345)
    assert tool.run("handoff", tmp_path).startswith("scip-rebuild: spawned")
    assert len(spawned) == 1


def test_memory_floor_is_overridable_by_env(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "available_memory_gb", lambda: 5.5)
    monkeypatch.setenv(tool._MIN_AVAILABLE_GB_ENV, "4")
    assert tool.run("merge-to-main", tmp_path).startswith("scip-rebuild: spawned")
    assert len(spawned) == 1


def test_unknown_available_memory_still_spawns(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "available_memory_gb", lambda: None)
    assert tool.run("merge-to-main", tmp_path).startswith("scip-rebuild: spawned")


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "-1", "-0.5"])
def test_nonsense_memory_floor_falls_back_to_default(tool, monkeypatch, bad):
    monkeypatch.setenv(tool._MIN_AVAILABLE_GB_ENV, bad)
    assert tool._min_available_gb() == tool._MIN_AVAILABLE_GB_DEFAULT


def test_zero_memory_floor_is_accepted(tool, monkeypatch):
    monkeypatch.setenv(tool._MIN_AVAILABLE_GB_ENV, "0")
    assert tool._min_available_gb() == 0.0


def test_nan_floor_does_not_disable_the_gate(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)
    monkeypatch.setattr(tool, "available_memory_gb", lambda: 5.5)
    monkeypatch.setenv(tool._MIN_AVAILABLE_GB_ENV, "nan")
    assert tool.run("merge-to-main", tmp_path).startswith("scip-rebuild: skipped -- 5.5 GB")
    assert spawned == []


def test_missing_engine_is_a_defect_and_does_not_spawn(tool, monkeypatch, tmp_path):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)

    def _absent():
        raise tool.EngineUnavailable("no engine")

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tool, "available_memory_gb", _absent)
    line = tool.run("merge-to-main", tmp_path)
    assert line.startswith("scip-rebuild: defect -- engine route: scip-rebuild did not")
    assert "no engine" not in line and "\n" not in line
    assert spawned == []


def test_available_memory_gb_raises_when_engine_does_not_resolve(monkeypatch):
    mod = _load()
    monkeypatch.setitem(sys.modules, "coordinator_core.telemetry.host_sampler", None)
    # A sibling test's import leaves `host_sampler` bound on the package, and
    # `from package import name` reads that attribute before sys.modules.
    import coordinator_core.telemetry as telemetry_pkg

    monkeypatch.delattr(telemetry_pkg, "host_sampler", raising=False)
    with pytest.raises(mod.EngineUnavailable):
        mod.available_memory_gb()


def test_available_memory_gb_raises_unresolved_when_no_engine_resolves(monkeypatch):
    mod = _load()
    monkeypatch.syspath_prepend(str(_TOOL.parent / "lib"))
    import cc_invoke

    def _miss(script_file):
        raise RuntimeError("every rung missed")

    monkeypatch.setattr(mod, "_ENGINE_READY", False)
    monkeypatch.setattr(cc_invoke, "require_engine_on_path", _miss)
    with pytest.raises(mod.EngineUnresolved, match="every rung missed"):
        mod.available_memory_gb()


def test_main_exits_one_with_a_named_line_when_the_engine_does_not_resolve(tool, monkeypatch, tmp_path, capsys):
    spawned: list = []
    _spawnable(tool, monkeypatch, tmp_path, spawned)

    def _unresolved():
        raise tool.EngineUnresolved("no engine on any rung")

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tool, "available_memory_gb", _unresolved)
    exit_code = tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)])
    assert exit_code == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("scip-rebuild: engine-unresolved -- engine route: scip-rebuild did not run because")
    assert "no engine on any rung" not in out and "\n" not in out
    assert spawned == []


def test_main_keeps_exit_zero_for_an_unexpected_error(tool, monkeypatch, tmp_path, capsys):
    def _boom(ceremony, repo_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(tool, "run", _boom)
    assert tool.main(["--ceremony", "handoff", "--repo-root", str(tmp_path)]) == 0
    assert "skipped -- unexpected error" in capsys.readouterr().out


def _plugin_cache_script(tmp_path: Path) -> Path:
    import shutil

    coordinator = _TOOL.parents[1]
    cache = tmp_path / "plugin-cache" / "coordinator" / "9.9.9"
    shutil.copytree(coordinator / "bin" / "lib", cache / "bin" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    (cache / "lib").mkdir(parents=True)
    shutil.copy2(coordinator / "lib" / "win_portability.py", cache / "lib" / "win_portability.py")
    script = cache / "bin" / _TOOL.name
    shutil.copy2(_TOOL, script)
    assert not (cache.parent / "coordinator_core").exists() and not (cache / "coordinator_core").exists()
    return script


def test_plugin_cache_copy_without_an_engine_exits_nonzero_with_a_named_line(tmp_path):
    import os
    import subprocess

    script = _plugin_cache_script(tmp_path)

    exe = tmp_path / ("project-rag-cli.exe" if sys.platform == "win32" else "project-rag-cli")
    exe.write_text("", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('_scip_cache_copy', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "m._resolve_registry_key = lambda key: (sys.argv[3], None)\n"
        "sys.exit(m.main(['--ceremony', 'handoff', '--repo-root', sys.argv[2]]))\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "COORDINATOR_ENGINE_ROOT")}
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "empty-settings-home")
    proc = subprocess.run(
        [sys.executable, "-c", code, str(script), str(repo), str(exe)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(tmp_path),
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stdout.strip().startswith("scip-rebuild: engine-unresolved -- ")
    assert len(proc.stdout.strip().splitlines()) == 1


def test_available_memory_gb_reads_the_fleet_avail_mb_helper(monkeypatch):
    from coordinator_core.telemetry import host_sampler

    monkeypatch.setattr(host_sampler, "avail_mb", lambda: (2048, 8192))
    assert _load().available_memory_gb() == 2.0


def test_available_memory_gb_none_when_helper_cannot_say(monkeypatch):
    from coordinator_core.telemetry import host_sampler

    monkeypatch.setattr(host_sampler, "avail_mb", lambda: (None, None))
    assert _load().available_memory_gb() is None


def test_available_memory_reads_this_host():
    value = _load().available_memory_gb()
    assert value is None or value > 0


def test_plugin_cache_copy_hub_resolves_the_engine_without_a_repo_sibling(tmp_path):
    import os
    import subprocess

    script = _plugin_cache_script(tmp_path)

    common = tmp_path / "common"
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('_scip_cache_copy', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "from pathlib import Path\n"
        "print(m._hub(Path(sys.argv[2])))\n"
        "print(m._hub(Path(sys.argv[2])))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["COORDINATOR_ENGINE_ROOT"] = str(_TOOL.parents[2])
    proc = subprocess.run(
        [sys.executable, "-c", code, str(script), str(common)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(tmp_path),
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = proc.stdout.strip().splitlines()
    assert lines == [str(hub_for_common(common))] * 2


def _sequencer(tool):
    spec = importlib.util.spec_from_file_location("_publish_repo_bundle_seq", tool._PUBLISH_SEQUENCER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sequencer_calls(tool, monkeypatch, tmp_path, pull):
    """Drives the sequencer the ceremony spawns, recording each CLI verb in call order."""
    seq = _sequencer(tool)
    cli = tmp_path / "project-rag-cli.exe"
    cli.write_text("", encoding="utf-8")
    verbs: list[str] = []

    def fake(argv, cwd, timeout):
        verbs.append(argv[1])
        return pull if argv[1] == "pull-repo-bundle" else (0, "", "")

    monkeypatch.setattr(seq, "_run_and_wait", fake)
    monkeypatch.setattr(seq, "_git_common_dir", lambda root: tmp_path / "common")
    monkeypatch.setattr(seq, "_current_head", lambda root: "deadbeef")
    seq.run("handoff", tmp_path, cli_override=str(cli))
    return verbs


def test_ceremony_child_pulls_first_and_a_landed_pull_skips_rebuild(tool, monkeypatch, tmp_path):
    landed = (0, json.dumps({"land": {"verdict": "landed"}}), "")
    assert _sequencer_calls(tool, monkeypatch, tmp_path, landed) == ["pull-repo-bundle"]


def test_ceremony_child_rebuilds_after_a_pull_that_did_not_land(tool, monkeypatch, tmp_path):
    kept = (0, json.dumps({"land": {"verdict": "local_index_present"}}), "")
    assert _sequencer_calls(tool, monkeypatch, tmp_path, kept) == [
        "pull-repo-bundle",
        "scip-rebuild",
    ]
