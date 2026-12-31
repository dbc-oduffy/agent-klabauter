"""Tests for coordinator_core.ops.js_test_runner: declaration resolution, summary parsing, spawn shape."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import js_test_runner as jtr

VITEST_PASS = """
 \x1b[32m✓\x1b[39m scripts/lib/about/mmm-worklist.test.ts (9 tests) 4ms

 Test Files  1 passed (1)
      Tests  9 passed (9)
   Duration  311ms
"""

VITEST_FAIL = """
 FAIL  src/a.test.ts > math > adds
AssertionError: expected 3 to be 4

 FAIL  src/a.test.ts > math > subtracts
AssertionError: expected 1 to be 2

 Test Files  1 failed (1)
      Tests  2 failed | 7 passed (9)
"""

JEST_PASS = """
PASS src/a.test.js
Test Suites: 1 passed, 1 total
Tests:       4 passed, 4 total
"""

JEST_FAIL = """
FAIL src/a.test.js
  ● math › adds

    expect(received).toBe(expected)

Test Suites: 1 failed, 1 total
Tests:       1 failed, 3 passed, 4 total
  ● math › adds
"""


def _local_md(root: Path, fast: str | None) -> None:
    body = "project_type: general\n"
    if fast is not None:
        body += f'fast_test_cmd: "{fast}"\n'
    (root / "coordinator.local.md").write_text(f"---\n{body}---\n", encoding="utf-8")


def _pkg(root: Path, scripts: dict, lock: str | None = None) -> None:
    (root / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")
    if lock:
        (root / lock).write_text("", encoding="utf-8")



def _patch_spawn(monkeypatch, fake_run):
    """Route `jtr.run`'s spawn through `fake_run(full, **kw)`; a TimeoutExpired it raises is the first
    `communicate`, and its `output` is what the post-kill `communicate` returns."""
    state = {}

    class FakePopen:
        pid = 0
        returncode = 0

        def __init__(self, full, **kw):
            self.full, self.kw = full, kw

        def communicate(self, timeout=None):
            if "out" in state:
                return state["out"], ""
            try:
                done = fake_run(self.full, timeout=timeout, **self.kw)
            except subprocess.TimeoutExpired as exc:
                state["out"] = exc.output.decode() if isinstance(exc.output, bytes) else (exc.output or "")
                raise
            self.returncode = done.returncode
            return done.stdout, done.stderr

    monkeypatch.setattr(jtr.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(jtr, "_kill_tree", lambda proc: None)


def test_is_js_target():
    assert jtr.is_js_target("scripts/a.test.ts")
    assert jtr.is_js_target("src/b.tsx")
    assert jtr.is_js_target("c.js")
    assert not jtr.is_js_target("coordinator_core/x.py")


def test_declared_vitest_gets_run_inserted(tmp_path):
    _local_md(tmp_path, "pnpm vitest")
    got = jtr.resolve_declared_runner(tmp_path)
    assert got["kind"] == "vitest"
    assert got["argv"] == ["pnpm", "vitest", "run"]
    assert got["declared_by"] == "coordinator.local.md:fast_test_cmd"


def test_declared_vitest_run_kept_once(tmp_path):
    _local_md(tmp_path, "pnpm vitest run")
    assert jtr.resolve_declared_runner(tmp_path)["argv"] == ["pnpm", "vitest", "run"]


def test_declared_jest_gets_ci(tmp_path):
    _local_md(tmp_path, "npx jest")
    got = jtr.resolve_declared_runner(tmp_path)
    assert got["kind"] == "jest"
    assert got["argv"] == ["npx", "jest", "--ci"]


def test_pytest_shaped_fast_cmd_falls_through_to_package_json(tmp_path):
    _local_md(tmp_path, "python3 -m pytest -n auto")
    _pkg(tmp_path, {"test": "vitest"}, "pnpm-lock.yaml")
    got = jtr.resolve_declared_runner(tmp_path)
    assert got["argv"] == ["pnpm", "run", "test"]
    assert got["kind"] == "vitest"
    assert got["declared_by"] == "package.json:scripts.test"


def test_package_script_jest_kind_and_ci_after_separator(tmp_path):
    _pkg(tmp_path, {"test": "jest --coverage"})
    got = jtr.resolve_declared_runner(tmp_path)
    assert got["kind"] == "jest"
    assert got["argv"] == ["npm", "run", "test", "--", "--ci"]


def test_package_script_unknown_body_is_other(tmp_path):
    _pkg(tmp_path, {"test": "node scripts/check.js"})
    assert jtr.resolve_declared_runner(tmp_path)["kind"] == "other"


def test_undeclared_names_the_missing_declaration(tmp_path):
    _local_md(tmp_path, None)
    assert jtr.resolve_declared_runner(tmp_path) == {"undeclared": jtr.MISSING_DECLARATION}
    assert "fast_test_cmd" in jtr.MISSING_DECLARATION
    assert "scripts.test" in jtr.MISSING_DECLARATION


def test_lint_only_package_is_undeclared(tmp_path):
    _pkg(tmp_path, {"lint": "eslint ."})
    assert "undeclared" in jtr.resolve_declared_runner(tmp_path)


def test_parse_vitest_pass():
    got = jtr.parse_summary("vitest", VITEST_PASS)
    assert got == {"passed": 9, "failed": 0, "failing": [], "parsed": True}


def test_parse_vitest_fail_carries_ids_once():
    got = jtr.parse_summary("vitest", VITEST_FAIL)
    assert (got["passed"], got["failed"], got["parsed"]) == (7, 2, True)
    assert got["failing"] == ["src/a.test.ts > math > adds", "src/a.test.ts > math > subtracts"]


@pytest.mark.parametrize("printed, name", [
    ("src/a.test.ts [ src/a.test.ts ]", "src/a.test.ts"),
    ("|unit| src/a.test.ts [ src/a.test.ts ]", "src/a.test.ts"),
    ("src/[id]/my page.test.ts [ src/[id]/my page.test.ts ]", "src/[id]/my page.test.ts"),
    ("src/a.test.ts > takes [ x ]", "src/a.test.ts > takes [ x ]"),
])
def test_parse_vitest_names_a_file_that_did_not_load_by_its_path(printed, name):
    text = f"\n FAIL  {printed}\nError: no\n\n Test Files  1 failed (1)\n      Tests  no tests\n"
    assert jtr.parse_summary("vitest", text)["failing"] == [name]


def test_parse_jest_pass():
    assert jtr.parse_summary("jest", JEST_PASS) == {"passed": 4, "failed": 0, "failing": [], "parsed": True}


def test_parse_jest_fail_prefixes_file():
    got = jtr.parse_summary("jest", JEST_FAIL)
    assert (got["passed"], got["failed"]) == (3, 1)
    assert got["failing"] == ["src/a.test.js > math > adds"]


def test_parse_other_or_garbage_is_unparsed():
    assert jtr.parse_summary("other", VITEST_PASS)["parsed"] is False
    assert jtr.parse_summary("vitest", "boom")["parsed"] is False


def test_run_appends_targets_after_separator_for_script_and_resolves_cmd_shim(monkeypatch, tmp_path):
    seen = {}

    def fake_run(full, **kw):
        seen["full"], seen["kw"] = full, kw
        return subprocess.CompletedProcess(full, 0, stdout="ok", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: "shims/pnpm.cmd" if name == "pnpm" else None)
    _patch_spawn(monkeypatch, fake_run)
    got = jtr.run(["pnpm", "run", "test"], ["a.test.ts"], tmp_path, 30)
    assert got == {"rc": 0, "stdout": "ok", "stderr": "", "argv": ["shims/pnpm.cmd", "run", "test", "--", "a.test.ts"]}
    assert seen["full"] == ["shims/pnpm.cmd", "run", "test", "--", "a.test.ts"]
    assert seen["kw"]["env"]["CI"] == "1" and seen["kw"]["env"]["NO_COLOR"] == "1"
    assert seen["kw"]["cwd"] == str(tmp_path)


def test_run_refuses_a_ps1_only_pnpm_without_spawning(monkeypatch, tmp_path):
    from coordinator_core import win_portability

    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "pnpm.ps1").write_text("")
    monkeypatch.setattr(win_portability, "_is_windows", lambda: True)
    monkeypatch.setenv("PATH", str(shims))
    spawned = []
    _patch_spawn(monkeypatch, lambda full, **kw: spawned.append(full))
    got = jtr.run(["pnpm", "run", "test"], ["a.test.ts"], tmp_path, 30)
    assert got["rc"] == 127 and "pnpm.ps1" in got["stderr"] and "corepack enable" in got["stderr"]
    assert spawned == []


def test_run_prefers_pnpm_cmd_over_the_ps1_shim(monkeypatch, tmp_path):
    from coordinator_core import win_portability

    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "pnpm.ps1").write_text("")
    (shims / "pnpm.cmd").write_text("")
    monkeypatch.setattr(win_portability, "_is_windows", lambda: True)
    monkeypatch.setenv("PATH", str(shims))
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    _patch_spawn(monkeypatch, fake_run)
    jtr.run(["pnpm", "run", "test"], [], tmp_path, 30)
    assert seen["full"][0] == str(shims / "pnpm.cmd")


def test_run_direct_tool_appends_targets_without_separator(monkeypatch, tmp_path):
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    jtr.run(["pnpm", "vitest", "run"], ["a.test.ts"], tmp_path, 30)
    assert seen["full"] == ["pnpm", "vitest", "run", "a.test.ts"]


def test_run_pnpm_vitest_script_execs_the_runner_directly_with_targets(monkeypatch, tmp_path):
    _pkg(tmp_path, {"test": "vitest run"}, lock="pnpm-lock.yaml")
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    jtr.run(["pnpm", "run", "test"], ["src/ok.test.ts"], tmp_path, 30)
    assert seen["full"] == ["pnpm", "exec", "vitest", "run", "src/ok.test.ts"]


def test_run_pnpm_compound_script_keeps_the_separator_form(monkeypatch, tmp_path):
    _pkg(tmp_path, {"test": "tsc && vitest run"}, lock="pnpm-lock.yaml")
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    jtr.run(["pnpm", "run", "test"], ["a.test.ts"], tmp_path, 30)
    assert seen["full"] == ["pnpm", "run", "test", "--", "a.test.ts"]


@pytest.mark.parametrize("manager,lock,script,expect", [
    ("npm", None, "vitest run", ["npm", "run", "test", "--", "src/ok.test.ts"]),
    ("npm", None, "jest", ["npm", "run", "test", "--", "--ci", "src/ok.test.ts"]),
    ("yarn", "yarn.lock", "vitest run", ["yarn", "run", "test", "--", "src/ok.test.ts"]),
    ("yarn", "yarn.lock", "jest", ["yarn", "run", "test", "--", "--ci", "src/ok.test.ts"]),
    ("pnpm", "pnpm-lock.yaml", "vitest run", ["pnpm", "exec", "vitest", "run", "src/ok.test.ts"]),
    ("pnpm", "pnpm-lock.yaml", "jest --coverage", ["pnpm", "exec", "jest", "--coverage", "--ci", "src/ok.test.ts"]),
    ("pnpm", "pnpm-lock.yaml", "tsc && jest", ["pnpm", "run", "test", "--", "--ci", "src/ok.test.ts"]),
])
def test_declared_script_runner_spawns_with_the_targets(monkeypatch, tmp_path, manager, lock, script, expect):
    _pkg(tmp_path, {"test": script}, lock=lock)
    declared = jtr.resolve_declared_runner(tmp_path)
    assert declared["argv"][0] == manager
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    got = jtr.run(declared["argv"], ["src/ok.test.ts"], tmp_path, 30)
    assert seen["full"] == expect and got["argv"] == expect


@pytest.mark.parametrize("cmd,expect", [
    ("npx vitest", ["npx", "vitest", "run", "src/ok.test.ts"]),
    ("vitest run", ["vitest", "run", "src/ok.test.ts"]),
    ("npx jest", ["npx", "jest", "--ci", "src/ok.test.ts"]),
    ("jest", ["jest", "--ci", "src/ok.test.ts"]),
])
def test_declared_direct_runner_spawns_with_the_targets(monkeypatch, tmp_path, cmd, expect):
    _local_md(tmp_path, cmd)
    declared = jtr.resolve_declared_runner(tmp_path)
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    jtr.run(declared["argv"], ["src/ok.test.ts"], tmp_path, 30)
    assert seen["full"] == expect


def test_run_missing_binary_is_rc_127(tmp_path):
    got = jtr.run(["definitely-not-a-real-binary-xyz"], [], tmp_path, 5)
    assert got["rc"] == 127


@pytest.mark.skipif(os.name != "posix", reason="process groups are posix")
def test_run_timeout_kills_a_grandchild_holding_the_pipes(tmp_path):
    import time

    script = tmp_path / "hang.sh"
    script.write_text("#!/bin/sh\nsleep 30 &\nwait\n", encoding="utf-8")
    script.chmod(0o755)
    began = time.monotonic()
    got = jtr.run([str(script)], [], tmp_path, 1)
    assert got["rc"] == 124 and time.monotonic() - began < 15


def test_run_timeout_is_rc_124(monkeypatch, tmp_path):
    def fake_run(full, **kw):
        raise subprocess.TimeoutExpired(full, kw["timeout"], output=b"partial")

    _patch_spawn(monkeypatch, fake_run)
    got = jtr.run(["pnpm", "vitest", "run"], [], tmp_path, 1)
    assert got["rc"] == 124 and got["stdout"] == "partial"


@pytest.fixture(scope="session")
def vitest_project(tmp_path_factory):
    """A real two-spec vitest project (ok passes, bad fails) over the node_modules `COORDINATOR_TEST_VITEST_NODE_MODULES`
    names; skips naming the missing piece."""
    import os
    import shutil

    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    modules = os.environ.get("COORDINATOR_TEST_VITEST_NODE_MODULES", "")
    if not modules or not (Path(modules) / ".bin" / "vitest").exists():
        pytest.skip("COORDINATOR_TEST_VITEST_NODE_MODULES does not name a node_modules holding vitest")
    root = tmp_path_factory.mktemp("vitest_proj")
    (root / "package.json").write_text(
        json.dumps({"name": "fx", "private": True, "scripts": {"test": "vitest run"}}), encoding="utf-8"
    )
    (root / "node_modules").symlink_to(modules, target_is_directory=True)
    (root / "src").mkdir()
    (root / "src" / "ok.test.ts").write_text(
        "import {test, expect} from 'vitest'\ntest('works', () => { expect(1).toBe(1) })\n", encoding="utf-8"
    )
    (root / "src" / "bad.test.ts").write_text(
        "import {test, expect} from 'vitest'\ntest('breaks', () => { expect(1).toBe(2) })\n", encoding="utf-8"
    )
    (root / "src" / "unloaded.test.ts").write_text("import './gone'\n", encoding="utf-8")
    return root


def test_real_vitest_file_that_does_not_load_is_named_by_its_path(vitest_project):
    runner = jtr.resolve_declared_runner(vitest_project)
    ran = jtr.run(runner["argv"], ["src/unloaded.test.ts"], vitest_project, 120)
    summary = jtr.parse_summary("vitest", ran["stdout"] + ran["stderr"])
    assert ran["rc"] != 0
    assert summary["failing"] == ["src/unloaded.test.ts"]


def test_real_vitest_target_scopes_the_run_to_the_passing_spec(vitest_project):
    runner = jtr.resolve_declared_runner(vitest_project)
    assert runner["kind"] == "vitest"
    ran = jtr.run(runner["argv"], ["src/ok.test.ts"], vitest_project, 120)
    summary = jtr.parse_summary("vitest", ran["stdout"] + ran["stderr"])
    assert ran["rc"] == 0
    assert (summary["passed"], summary["failed"], summary["parsed"]) == (1, 0, True)


def test_real_vitest_failing_target_is_red_with_its_id(vitest_project):
    runner = jtr.resolve_declared_runner(vitest_project)
    ran = jtr.run(runner["argv"], ["src/bad.test.ts"], vitest_project, 120)
    summary = jtr.parse_summary("vitest", ran["stdout"] + ran["stderr"])
    assert ran["rc"] != 0
    assert summary["failed"] == 1 and summary["passed"] == 0
    assert summary["failing"] == ["src/bad.test.ts > breaks"]


@pytest.mark.parametrize(("runner_id", "prefix", "node_id"), [
    ("src/a.test.ts > math > adds", "", "src/a.test.ts::math > adds"),
    ("src/a.test.ts > math > adds", "web/", "web/src/a.test.ts::math > adds"),
    ("|node| src/a.spec.mts > adds", "", "src/a.spec.mts::adds"),
    ("src/a.test.ts", "web/", "web/src/a.test.ts"),
    ("suite failed", "web/", "suite failed"),
    ("src/a.test.ts::math > adds", "", "src/a.test.ts::math > adds"),
    ("pkg/test_x.py::test_a[a.ts > b]", "", "pkg/test_x.py::test_a[a.ts > b]"),
])
def test_a_runner_id_becomes_a_repo_node_id_whose_file_can_be_run_again(runner_id, prefix, node_id):
    assert jtr.repo_node_id(runner_id, prefix) == node_id
    assert jtr.node_file(node_id) == node_id.split("::")[0]
    assert jtr.node_file("src/a.test.ts > math > adds") == "src/a.test.ts"


def test_run_refused_admission_spawns_nothing_and_is_rc_75(monkeypatch, tmp_path):
    from coordinator_core.bash_guards._heavy_command_class import SpawnAdmission

    monkeypatch.setattr(jtr, "admit_before_spawn", lambda key, peak: SpawnAdmission(False, "HOLD memory", key, peak))

    def boom(*a, **kw):
        raise AssertionError("spawned despite a held admission")

    monkeypatch.setattr(jtr.subprocess, "Popen", boom)
    got = jtr.run(["pnpm", "vitest", "run"], [], tmp_path, 1)
    assert got["rc"] == 75 and "not admitted: HOLD memory" in got["stderr"]


def test_run_admitted_registers_then_releases_the_child(monkeypatch, tmp_path):
    from coordinator_core.bash_guards._heavy_command_class import SpawnAdmission

    calls = []
    monkeypatch.setattr(jtr, "admit_before_spawn", lambda key, peak: SpawnAdmission(True, "ADMIT", key, peak))
    monkeypatch.setattr(jtr, "register_spawn", lambda key, peak, pid: calls.append(("reg", key, pid)))
    monkeypatch.setattr(jtr, "release_spawn", lambda key, pid: calls.append(("rel", key, pid)))
    _patch_spawn(monkeypatch, lambda full, **kw: subprocess.CompletedProcess(full, 0, "ok", ""))
    got = jtr.run(["pnpm", "vitest", "run"], [], tmp_path, 1)
    assert got["rc"] == 0 and calls == [("reg", "js-test-runner", 0), ("rel", "js-test-runner", 0)]


def _spawned(monkeypatch, tmp_path, argv, targets):
    seen = {}

    def fake_run(full, **kw):
        seen["full"] = full
        return subprocess.CompletedProcess(full, 0, stdout="", stderr="")

    monkeypatch.setattr(jtr, "resolve_launchable", lambda name, **kw: None)
    _patch_spawn(monkeypatch, fake_run)
    jtr.run(argv, targets, tmp_path, 30)
    return seen["full"]


def _vitest_repo(root: Path, scripts: dict, lock: str, dev: dict | None = None) -> None:
    dev = {"vitest": "^5"} if dev is None else dev
    (root / "package.json").write_text(json.dumps({"scripts": scripts, "devDependencies": dev}), encoding="utf-8")
    (root / lock).write_text("", encoding="utf-8")


@pytest.mark.parametrize("argv,lock,expect", [
    (["pnpm", "test:fast"], "pnpm-lock.yaml", ["pnpm", "exec", "vitest", "run", "src/a.test.ts"]),
    (["npm", "run", "test:fast"], "package-lock.json", ["npm", "exec", "--", "vitest", "run", "src/a.test.ts"]),
    (["yarn", "test:fast"], "yarn.lock", ["yarn", "exec", "vitest", "run", "src/a.test.ts"]),
])
def test_opaque_wrapper_script_with_file_targets_runs_vitest_on_just_those_files(monkeypatch, tmp_path, argv, lock, expect):
    _vitest_repo(tmp_path, {"test:fast": "node scripts/test-fast.mjs"}, lock)
    assert _spawned(monkeypatch, tmp_path, argv, ["src/a.test.ts"]) == expect


def test_opaque_wrapper_script_without_targets_keeps_the_whole_script(monkeypatch, tmp_path):
    _vitest_repo(tmp_path, {"test:fast": "node scripts/test-fast.mjs"}, "pnpm-lock.yaml")
    assert _spawned(monkeypatch, tmp_path, ["pnpm", "test:fast"], []) == ["pnpm", "test:fast"]


def test_opaque_wrapper_without_vitest_dependency_keeps_the_script_form(monkeypatch, tmp_path):
    _vitest_repo(tmp_path, {"test:fast": "node scripts/test-fast.mjs"}, "pnpm-lock.yaml", dev={})
    assert _spawned(monkeypatch, tmp_path, ["pnpm", "test:fast"], ["a.test.ts"]) == ["pnpm", "test:fast", "--", "a.test.ts"]


def test_playwright_e2e_target_keeps_the_script_form(monkeypatch, tmp_path):
    _vitest_repo(tmp_path, {"test:fast": "node scripts/test-fast.mjs"}, "pnpm-lock.yaml")
    assert _spawned(monkeypatch, tmp_path, ["pnpm", "test:fast"], ["e2e/a.spec.ts"]) == ["pnpm", "test:fast", "--", "e2e/a.spec.ts"]


def _nested_pkg(tmp_path: Path, pkg: dict | None, extra: str | None = None) -> Path:
    server = tmp_path / "control" / "server"
    (server / "src" / "headless").mkdir(parents=True)
    if pkg is not None:
        (server / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    if extra:
        (server / extra).write_text("export default {};\n", encoding="utf-8")
    (server / "src" / "headless" / "cli-severity.test.ts").write_text("// fixture\n", encoding="utf-8")
    return server


@pytest.mark.parametrize("pkg", [
    {"devDependencies": {"vitest": "^2"}},
    {"dependencies": {"vitest": "^2"}},
    {"scripts": {"test": "vitest run"}},
])
def test_nested_package_declaring_vitest_resolves_vitest_from_its_root(tmp_path, pkg):
    server = _nested_pkg(tmp_path, pkg)
    _pkg(tmp_path, {"test": "node --test"})
    found = jtr.resolve_target_runner("control/server/src/headless/cli-severity.test.ts", tmp_path)
    assert found["package_root"] == server.resolve()
    assert found["rel_target"] == "src/headless/cli-severity.test.ts"
    assert found["runner"]["kind"] == "vitest"
    assert found["runner"]["argv"] == ["npx", "vitest", "run"]


def test_vitest_config_alone_declares_vitest(tmp_path):
    _nested_pkg(tmp_path, {"name": "server"}, extra="vitest.config.ts")
    found = jtr.resolve_target_runner("control/server/src/headless/cli-severity.test.ts", tmp_path)
    assert found["runner"]["declared_by"] == "vitest.config.ts"


def test_package_without_declared_runner_resolves_none_and_stops_at_nearest_package(tmp_path):
    server = _nested_pkg(tmp_path, {"name": "server"})
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "^2"}}), encoding="utf-8")
    found = jtr.resolve_target_runner("control/server/src/headless/cli-severity.test.ts", tmp_path)
    assert found["package_root"] == server.resolve()
    assert found["runner"] is None


def test_pnpm_lockfile_picks_pnpm_exec(tmp_path):
    server = _nested_pkg(tmp_path, {"devDependencies": {"vitest": "1"}})
    (server / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    found = jtr.resolve_target_runner("control/server/src/headless/cli-severity.test.ts", tmp_path)
    assert found["runner"]["argv"] == ["pnpm", "exec", "vitest", "run"]


def test_target_outside_repo_root_has_no_package(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "1"}}), encoding="utf-8")
    found = jtr.resolve_target_runner(str(tmp_path / "a.test.ts"), repo)
    assert found["package_root"] is None and found["runner"] is None


def test_resolution_spawns_nothing(monkeypatch, tmp_path):
    _nested_pkg(tmp_path, {"devDependencies": {"vitest": "1"}})

    def boom(*a, **k):
        raise AssertionError("resolution must not spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    assert jtr.resolve_target_runner("control/server/src/headless/cli-severity.test.ts", tmp_path)["runner"]


STRIP_ONLY_FAILURE = (
    "SyntaxError [ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX]: TypeScript parameter property is not supported in "
    "strip-only mode\n"
)


def test_zero_test_load_failure_is_test_infra_failure_naming_runner_and_error():
    msg = jtr.load_failure_infra_message("node", ["node", "--test"], 1, 0, 0, STRIP_ONLY_FAILURE)
    assert msg.startswith("test_infra_failure:")
    assert "node" in msg and "ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX" in msg


def test_real_red_and_clean_run_are_not_load_failures():
    assert jtr.load_failure_infra_message("vitest", ["npx", "vitest", "run"], 1, 3, 1, STRIP_ONLY_FAILURE) is None
    assert jtr.load_failure_infra_message("vitest", ["npx", "vitest", "run"], 0, 0, 0, STRIP_ONLY_FAILURE) is None
    assert jtr.load_failure_infra_message("vitest", ["npx", "vitest", "run"], 1, 0, 0, "AssertionError: x") is None
