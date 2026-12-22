# Unix shebang — was generator-owned by gen-launcher-shim.py --ensure-unix; that mode was retired 2026-07-28 (POSIX-EXEC-ASSUMPTION-GUARD, PM ruling) and no longer regenerates this line.
"""bin/tests/test_validate_fast_and_packageability.py

Purpose: Unit tests for validate-fast-and-packageability.py -- the ported
fast-test resolution ladder (mktemp-diagnostic-capture equivalent + rc==2/
126/other-nonzero/0 classification) and the packageability
loud-skip-vs-silent-pass guard, both lifted out of coordinator-content-repo's
coordinator/skills/validate/SKILL.md bash fences.

Spec backlink: docs/plans/2026-07-19-debash-coordinator-windows.md (M3 chunk
C-VALIDATE)

Test coverage:
  fast subcommand:
    T1  skip-with-notice (resolver rc=2) -> Validation: skipped, exit 0
    T2  config-malformed (resolver rc=126) -> Validation: config-malformed, exit 1
    T3  interp-missing (resolver rc=127) -> Validation: interp-missing, exit 1
    T4  resolved + command passes (rc=0) -> Validation: 0, exit 0
    T5  resolved + command fails (rc=3) -> Validation: 3, exit 3
  packageability subcommand:
    T6  validate-install-contract.py present -> forwards exit code verbatim
    T7  validate-install-contract.py absent -> loud WARN skip, exit 0
  metachar guard + direct-exec (2026-07-29 debash pass, Group B -- the fast
  subcommand's exec path switched from `bash -c <cmd>` to a direct (no-shell)
  `shlex.split` + subprocess exec):
    T8  _fail_on_ambiguous_shell_syntax refuses pipe/chain/redirect/
        substitution syntax and passes plain quoted commands through
    T9  _run_resolved_command executes a plain argv command directly (no
        bash needed) and preserves the rc=127 "command not found" contract
        for an unresolvable first token
  Take side (suite_admission.held, scoped, wraps the suite subprocess):
    T10 run_fast's resolved command runs holding a scoped slot of its own
        checkout
    T11 a live legacy machine-wide holder refuses the run with exit 75
    T17 while run_fast's command runs, no legacy lock is held and a second
        checkout is admitted
  Process-group teardown on abort (docs/plans/2026-08-13-reap-orphaned-
  execnet-gateways.md, chunk C1) -- the resolved fast-test command spawns
  its own process group and installs a SIGTERM/SIGINT teardown for the
  duration of the wait, so an aborted run reaps its execnet worker pool
  instead of orphaning it. These tests exercise the wiring, not a real
  spawn-and-kill of an xdist pool (that is the throwaway spike's job,
  already discharged in docs/research/spike-verdicts/2026-08-13-execnet-
  gateway-reap-on-abort.md):
    T12 _add_process_group_spawn_kwargs sets start_new_session on every
        platform, and additionally ORs CREATE_NEW_PROCESS_GROUP into
        creationflags when modelling Windows
    T13 _install_group_teardown installs SIGTERM/SIGINT handlers and its
        restore() reinstates the prior disposition
    T14 _teardown_process_group swallows a raising os.killpg (AC3: a
        reap that raises must never change the run's exit code)
    T15 _assign_windows_job_object / _close_windows_job_object are no-ops
        on a non-Windows host (this dev machine) and never raise
    T16 _run_resolved_command still preserves its rc=0/rc=N/rc=127
        contract now that it spawns via Popen instead of subprocess.run
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

from coordinator_core.win_portability import no_console_creationflags

import pytest
from pathlib import Path

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.dirname(_SCRIPT_DIR)
_CLI = os.path.join(_BIN_DIR, "validate-fast-and-packageability.py")


_REPO = ""


@pytest.fixture(autouse=True)
def _hermetic_mutex_and_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutex lock and suite-run records live under tmp_path; repo root is a tmp_path dir."""
    home = tmp_path / "settings-home"
    repo = tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(sys.modules[__name__], "_REPO", str(repo))


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("_vfp_metachar_under_test", _CLI)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _run(args: list[str], env: dict | None = None, cwd: str | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, _CLI, *args],
        env=full_env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        **no_console_creationflags(),
    )


class FastSubcommandTest(unittest.TestCase):
    def test_t1_skip_with_notice(self) -> None:
        env = {"COORDINATOR_FAST_TEST_CMD": ""}
        proc = _run(["fast", "--repo-root", _REPO], env=env)
        self.assertIn("Validation: skipped", proc.stdout)
        self.assertEqual(proc.returncode, 0)

    def test_t2_config_malformed(self) -> None:
        env = {"COORDINATOR_FAST_TEST_CMD": r'echo \"hi'}
        proc = _run(["fast", "--repo-root", _REPO], env=env)
        self.assertIn("Validation: config-malformed", proc.stdout)
        self.assertEqual(proc.returncode, 1)

    def test_t3_interp_missing(self) -> None:
        # On Windows the resolver's shared ladder finds CPython from the running
        # image, not PATH, so emptying PATH cannot make an interpreter "missing"
        # there. Stub both rungs (ladder and PATH probe) and drive run_fast
        # in-process: that pins the bare-`python` -> interp-missing mapping on
        # every platform.
        import importlib.util
        from unittest import mock

        from coordinator_core import resolve_validation_cmd as core

        spec = importlib.util.spec_from_file_location("_vfp_interp_missing", _CLI)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        with mock.patch.dict(os.environ, {"COORDINATOR_FAST_TEST_CMD": "python -m pytest"}),                 mock.patch.object(core, "_shared_console_python", lambda: None),                 mock.patch.object(core.shutil, "which", lambda *_a, **_k: None):
            validation_result, exit_code = mod.run_fast(_REPO)

        self.assertEqual(validation_result, "interp-missing")
        self.assertEqual(exit_code, 1)

    @staticmethod
    def _scoped_mod(cmd: str, paths: list, fully_mapped: bool = True):
        mod = _load_cli_module()

        class _R:
            stdout = cmd + "\n"
            returncode = 0

        mod._resolver.resolve_fast_test_cmd = lambda repo_root: _R()
        mod.compute_diff_scoped_paths = lambda repo_root: (paths, fully_mapped)
        return mod

    def test_t4_resolved_command_passes(self) -> None:
        mod = self._scoped_mod("true", ["pkg/test_a.py"])
        self.assertEqual(mod.run_fast(_REPO), ("0", 0))

    def test_t17_budget_line_emitted_on_stderr(self) -> None:
        mod = self._scoped_mod("true", ["pkg/test_a.py"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.run_fast(_REPO), ("0", 0))
        self.assertIn("[validate-gate] self_process_ms=", err.getvalue())
        self.assertIn("suite_process_ms=", err.getvalue())
        self.assertIn("(process time, not wall clock)", err.getvalue())

    def test_t5_unscoped_shape_refused_by_tier_gate(self) -> None:
        from coordinator_core.session.tier_u_gate import TierUGateResult

        mod = self._scoped_mod("true", ["pkg/test_a.py"])
        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=False, refusal_message="refused"
        )
        mod._run_resolved_command = lambda *a, **k: self.fail("ran past a refused gate")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result, code = mod.run_fast(_REPO)
        self.assertEqual((result, code), ("tier-u-refused", 3))

    def test_no_mapped_tests_runs_nothing_and_reports(self) -> None:
        mod = self._scoped_mod("true", [], fully_mapped=True)
        mod._run_resolved_command = lambda *a, **k: self.fail("a command ran with no mapped tests")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.run_fast(_REPO), ("skipped", 0))
        self.assertIn("running no tests", err.getvalue())

    def test_unmapped_only_diff_runs_nothing_and_names_paths(self) -> None:
        mod = self._scoped_mod("true", [], fully_mapped=False)
        mod._unmapped_changed_sources = lambda repo_root: ["pkg/orphan.py"]
        mod._run_resolved_command = lambda *a, **k: self.fail("a command ran with no mapped tests")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.run_fast(_REPO), ("skipped", 0))
        self.assertIn("pkg/orphan.py", err.getvalue())

    def test_scoped_run_collecting_zero_tests_does_not_fall_back(self) -> None:
        from coordinator_core.session.tier_u_gate import TierUGateResult

        mod = self._scoped_mod("true", ["pkg/test_a.py"])
        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=True, refusal_message=None
        )
        seen: list = []
        mod._run_resolved_command = lambda cmd, **k: seen.append(cmd) or mod.PYTEST_NO_TESTS_COLLECTED
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.run_fast(_REPO), ("skipped", 0))
        self.assertEqual(seen, ["true pkg/test_a.py"])
        self.assertIn("collected zero tests", err.getvalue())

    def test_t8_diff_scoped_branch_executes_without_raising(self) -> None:
        import importlib.util

        from coordinator_core.session.tier_u_gate import TierUGateResult

        spec = importlib.util.spec_from_file_location("_vfp_diag_regress", _CLI)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        marker_expr = "-m 'not cadence and not complete and not pending_fix and not designed_red'"
        resolved_cmd = f"true {marker_expr}"

        class _FakeResolveResult:
            def __init__(self, stdout: str, returncode: int) -> None:
                self.stdout = stdout
                self.returncode = returncode

        mod._resolver.resolve_fast_test_cmd = lambda repo_root: _FakeResolveResult(
            resolved_cmd + "\n", 0
        )
        mod.compute_diff_scoped_paths = lambda repo_root: (["pkg/test_changed.py"], True)
        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=True, refusal_message=None
        )
        captured_cmds: list[str] = []

        def _fake_run_resolved_command(cmd: str) -> int:
            captured_cmds.append(cmd)
            return 0

        mod._run_resolved_command = _fake_run_resolved_command

        validation_result, exit_code = mod.run_fast(_REPO)

        self.assertEqual(exit_code, 0)
        self.assertEqual(validation_result, "0")
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("pkg/test_changed.py", captured_cmds[0])
        self.assertIn(marker_expr, captured_cmds[0])
        self.assertTrue(captured_cmds[0].startswith(resolved_cmd))

    def test_t9_source_only_diff_scopes_via_mapped_tests(self) -> None:
        import importlib.util

        from coordinator_core.session.tier_u_gate import TierUGateResult

        spec = importlib.util.spec_from_file_location("_vfp_source_only_regress", _CLI)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        marker_expr = "-m 'not cadence and not complete and not pending_fix and not designed_red'"
        resolved_cmd = f"true {marker_expr}"

        class _FakeResolveResult:
            def __init__(self, stdout: str, returncode: int) -> None:
                self.stdout = stdout
                self.returncode = returncode

        mod._resolver.resolve_fast_test_cmd = lambda repo_root: _FakeResolveResult(
            resolved_cmd + "\n", 0
        )
        mod.compute_diff_scoped_paths = lambda repo_root: (
            ["pkg/test_mapped_from_source.py"],
            True,
        )
        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=True, refusal_message=None
        )
        captured_cmds: list[str] = []

        def _fake_run_resolved_command(cmd: str) -> int:
            captured_cmds.append(cmd)
            return 0

        mod._run_resolved_command = _fake_run_resolved_command

        validation_result, exit_code = mod.run_fast(_REPO)

        self.assertEqual(exit_code, 0)
        self.assertEqual(validation_result, "0")
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("pkg/test_mapped_from_source.py", captured_cmds[0])
        self.assertIn(marker_expr, captured_cmds[0])

    def test_t10_unmapped_source_diff_runs_only_mapped_tests(self) -> None:
        """fully_mapped=False names the unmapped paths and runs the mapped
        tests only, never the unscoped command."""
        import importlib.util

        from coordinator_core.session.tier_u_gate import TierUGateResult

        spec = importlib.util.spec_from_file_location("_vfp_unmapped_regress", _CLI)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        marker_expr = "-m 'not cadence and not complete and not pending_fix and not designed_red'"
        resolved_cmd = f"true {marker_expr}"

        class _FakeResolveResult:
            def __init__(self, stdout: str, returncode: int) -> None:
                self.stdout = stdout
                self.returncode = returncode

        mod._resolver.resolve_fast_test_cmd = lambda repo_root: _FakeResolveResult(
            resolved_cmd + "\n", 0
        )
        mod.compute_diff_scoped_paths = lambda repo_root: (
            ["pkg/test_partial.py"],
            False,
        )
        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=True, refusal_message=None
        )
        captured_cmds: list[str] = []

        def _fake_run_resolved_command(cmd: str) -> int:
            captured_cmds.append(cmd)
            return 0

        mod._run_resolved_command = _fake_run_resolved_command
        mod._unmapped_changed_sources = lambda repo_root: ["pkg/orphan.py"]

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            validation_result, exit_code = mod.run_fast(_REPO)

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(captured_cmds), 1)
        self.assertNotEqual(captured_cmds[0], resolved_cmd)
        self.assertTrue(captured_cmds[0].startswith(resolved_cmd))
        self.assertIn("pkg/test_partial.py", captured_cmds[0])
        self.assertIn("pkg/orphan.py", err.getvalue())


class PackageabilitySubcommandTest(unittest.TestCase):
    def test_t6_forwards_exit_code(self) -> None:
        proc = _run(["packageability", "--", "--manifest-path", "/nonexistent-manifest.json"])
        self.assertIn("Packageability: 0", proc.stdout)
        self.assertEqual(proc.returncode, 0)

    def test_t7_loud_skip_when_absent(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_vfp_under_test", _CLI)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        orig = mod._VALIDATE_INSTALL_CONTRACT
        mod._VALIDATE_INSTALL_CONTRACT = os.path.join(orig + "-does-not-exist")
        try:
            exit_code, warn = mod.run_packageability([])
        finally:
            mod._VALIDATE_INSTALL_CONTRACT = orig

        self.assertEqual(exit_code, 0)
        self.assertIsNotNone(warn)
        self.assertIn("WARN: Packageability check SKIPPED", warn)


class MetacharGuardAndDirectExecTest(unittest.TestCase):
    def test_t8_plain_quoted_command_allowed(self) -> None:
        mod = _load_cli_module()
        mod._fail_on_ambiguous_shell_syntax("pytest -m 'not slow and not integration'")

    def test_t8_shell_syntax_refused(self) -> None:
        mod = _load_cli_module()
        for bad_cmd in (
            "pytest -m a && pytest -m b",
            "pytest -m a || pytest -m b",
            "pytest | tee out.log",
            "pytest -m a; echo done",
            "pytest > out.log",
            "pytest < input.txt",
            "echo `date`",
            "echo $(date)",
        ):
            with self.assertRaises(mod.AmbiguousShellSyntax, msg=bad_cmd):
                mod._fail_on_ambiguous_shell_syntax(bad_cmd)

    def test_t9_direct_exec_runs_without_shell(self) -> None:
        mod = _load_cli_module()
        cmd = f"{mod.shlex.quote(sys.executable)} -c \"import sys; sys.exit(0)\""
        self.assertEqual(mod._run_resolved_command(cmd), 0)

        cmd = f"{mod.shlex.quote(sys.executable)} -c \"import sys; sys.exit(3)\""
        self.assertEqual(mod._run_resolved_command(cmd), 3)

    def test_t9_unresolvable_first_token_returns_127(self) -> None:
        mod = _load_cli_module()
        exit_code = mod._run_resolved_command("this-binary-does-not-exist-anywhere-12345")
        self.assertEqual(exit_code, 127)


class SuiteMutexTakeSideTest(unittest.TestCase):

    def _fake_resolve(self, mod, resolved_cmd: str) -> None:
        class _FakeResolveResult:
            def __init__(self, stdout: str, returncode: int) -> None:
                self.stdout = stdout
                self.returncode = returncode

        mod._resolver.resolve_fast_test_cmd = lambda repo_root: _FakeResolveResult(
            resolved_cmd + "\n", 0
        )
        mod.compute_diff_scoped_paths = lambda repo_root: (["pkg/test_a.py"], True)

        from coordinator_core.session.tier_u_gate import TierUGateResult

        mod.enforce_tier_u_gate = lambda cmd, repo_root=None: TierUGateResult(
            proceed=True, refusal_message=None
        )

    def _isolated_settings_home(self, tmp_dir: str) -> None:
        os.environ["COORDINATOR_SETTINGS_HOME"] = tmp_dir
        self.addCleanup(os.environ.pop, "COORDINATOR_SETTINGS_HOME", None)

    def test_t10_resolved_command_runs_inside_scoped_slot(self) -> None:
        import tempfile

        from coordinator_core.testing import suite_admission

        with tempfile.TemporaryDirectory() as tmp_dir:
            self._isolated_settings_home(tmp_dir)

            mod = _load_cli_module()
            self._fake_resolve(mod, "true")
            resources = suite_admission.resource_key(Path(_REPO))

            observed_holder: list = []

            def _fake_run_resolved_command(cmd: str) -> int:
                observed_holder.append(suite_admission.holder_for(resources))
                return 0

            mod._run_resolved_command = _fake_run_resolved_command

            validation_result, exit_code = mod.run_fast(_REPO)

            self.assertEqual((validation_result, exit_code), ("0", 0))
            self.assertEqual(len(observed_holder), 1)
            self.assertIsNotNone(observed_holder[0], "no slot held during the suite call")
            self.assertFalse(observed_holder[0]["legacy"])
            self.assertIn("#scoped", observed_holder[0]["resource"])
            self.assertIsNone(suite_admission.holder_for(resources))

    def test_t11_held_elsewhere_refuses_exit_75(self) -> None:
        import tempfile

        from coordinator_core.testing import suite_mutex

        with tempfile.TemporaryDirectory() as tmp_dir:
            self._isolated_settings_home(tmp_dir)

            mod = _load_cli_module()
            self._fake_resolve(mod, "true")
            mod.MUTEX_WAIT_SECS = 0.0

            ran: list[bool] = []
            mod._run_resolved_command = lambda cmd: (ran.append(True) or 0)

            self.assertTrue(suite_mutex.acquire("other-owner", "other-suite-run"))
            try:
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    validation_result, exit_code = mod.run_fast(_REPO)
            finally:
                suite_mutex.release("other-owner")

            self.assertEqual((validation_result, exit_code), ("mutex-refused", 75))
            self.assertEqual(ran, [])
            self.assertIn("suite mutex held by other-owner", stderr_buf.getvalue())
            self.assertNotIn("proceeding unserialized", stderr_buf.getvalue())


def test_t17_run_fast_does_not_block_another_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import capacity_record, job_peaks
    from coordinator_core.testing import suite_admission, suite_mutex

    repo, other = tmp_path / "repo", tmp_path / "other"
    for checkout in (repo, other):
        (checkout / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    # The second run is measured, so its admission does not depend on the host's free RAM.
    assert capacity_record.stamp(
        {
            "cores_logical": 16,
            "cores_physical": 8,
            "load_pct": 10.0,
            "ram_total_mb": 65536.0,
            "ram_avail_mb": 40000.0,
            "gpus": [],
        }
    )
    other_resources = suite_admission.resource_key(other)
    other_job = suite_admission.job_type(other_resources, "pytest")
    assert job_peaks.record(other_job, {"ram_mb": 100.0})

    mod = _load_cli_module()
    SuiteMutexTakeSideTest()._fake_resolve(mod, "true")
    seen: list = []

    def _fake_run(cmd: str) -> int:
        with suite_admission.held(
            "other-checkout", "pytest", resources=other_resources, job_type=other_job, pid=os.getpid()
        ) as admission:
            seen.append((suite_mutex.holder(), admission.admitted))
        return 0

    mod._run_resolved_command = _fake_run

    assert mod.run_fast(None) == ("0", 0)
    assert seen == [(None, True)]


class SuiteRunReuseTest(unittest.TestCase):
    """_run_resolved_command with a record target tees output into a suite-run record."""

    def test_real_run_tees_and_writes_record(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            os.makedirs(os.path.join(tmp_dir, ".git"))
            mod = _load_cli_module()
            written: list = []
            patcher = mock.patch.object(
                mod.suite_run_reuse, "record_run", lambda *a: written.append(a))
            patcher.start()
            self.addCleanup(patcher.stop)
            key = mod.suite_run_reuse.command_key(["true"])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = mod._run_resolved_command("true", record=(tmp_dir, "fast", key))
            self.assertEqual(rc, 0)
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0][2], key)
            self.assertEqual(written[0][8], "pass")


class ProcessGroupTeardownTest(unittest.TestCase):

    def test_t12_start_new_session_always_set(self) -> None:
        mod = _load_cli_module()
        kwargs: dict = {}
        mod._add_process_group_spawn_kwargs(kwargs)
        self.assertTrue(kwargs["start_new_session"])

    def test_t12_windows_ors_create_new_process_group(self) -> None:
        mod = _load_cli_module()
        from unittest import mock

        with mock.patch.object(mod.os, "name", "nt"):
            kwargs = {"creationflags": 0x08000000}  # pretend CREATE_NO_WINDOW already set
            mod._add_process_group_spawn_kwargs(kwargs)
            create_new_pgroup = getattr(mod.subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            self.assertEqual(kwargs["creationflags"], 0x08000000 | create_new_pgroup)

    @unittest.skipIf(os.name == "nt", "POSIX-only signal-handler leg")
    def test_t13_install_and_restore_signal_handlers(self) -> None:
        import signal as _signal

        mod = _load_cli_module()
        orig_term = _signal.getsignal(_signal.SIGTERM)
        orig_int = _signal.getsignal(_signal.SIGINT)
        try:
            fake_proc = type("FakeProc", (), {"pid": os.getpid() + 1})()
            restore = mod._install_group_teardown(fake_proc)
            self.assertIsNot(_signal.getsignal(_signal.SIGTERM), orig_term)
            self.assertIsNot(_signal.getsignal(_signal.SIGINT), orig_int)
            restore()
            self.assertEqual(_signal.getsignal(_signal.SIGTERM), orig_term)
            self.assertEqual(_signal.getsignal(_signal.SIGINT), orig_int)
        finally:
            _signal.signal(_signal.SIGTERM, orig_term)
            _signal.signal(_signal.SIGINT, orig_int)

    @unittest.skipIf(os.name == "nt", "POSIX-only killpg leg")
    def test_t14_teardown_swallows_raising_killpg(self) -> None:
        from unittest import mock

        mod = _load_cli_module()
        fake_proc = type("FakeProc", (), {"pid": 999999})()
        with mock.patch.object(mod.os, "killpg", side_effect=OSError("no such process group")):
            mod._teardown_process_group(fake_proc)

    def test_t15_windows_job_object_noop_off_windows(self) -> None:
        mod = _load_cli_module()
        fake_proc = type("FakeProc", (), {"pid": os.getpid()})()
        self.assertIsNone(mod._assign_windows_job_object(fake_proc))
        mod._close_windows_job_object(None)
        mod._close_windows_job_object("not-a-real-handle")

    def test_t16_run_resolved_command_still_direct_execs_via_popen(self) -> None:
        mod = _load_cli_module()
        cmd = f"{mod.shlex.quote(sys.executable)} -c \"import sys; sys.exit(0)\""
        self.assertEqual(mod._run_resolved_command(cmd), 0)

        cmd = f"{mod.shlex.quote(sys.executable)} -c \"import sys; sys.exit(3)\""
        self.assertEqual(mod._run_resolved_command(cmd), 3)

        exit_code = mod._run_resolved_command("this-binary-does-not-exist-anywhere-12345")
        self.assertEqual(exit_code, 127)


class TeardownHelperParityTest(unittest.TestCase):
    """The two ceremony runners carry the process-group teardown helpers as
    independent copies (each script must stay loadable on its own). Nothing
    else asserts the copies agree, so a fix to the unproven Windows Job
    Object leg applied to one runner would pass silently. Docstrings and
    comments may differ; executable structure may not."""

    _HELPERS = (
        "_add_process_group_spawn_kwargs",
        "_teardown_process_group",
        "_install_group_teardown",
        "_assign_windows_job_object",
        "_close_windows_job_object",
    )
    _SIBLING = os.path.join(_BIN_DIR, "workday-complete-step1-validate.py")

    @staticmethod
    def _helper_structures(path: str) -> dict[str, str]:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        out: dict[str, str] = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in TeardownHelperParityTest._HELPERS:
                body = node.body
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    node.body = body[1:] or [ast.Pass()]
                out[node.name] = ast.dump(node)
        return out

    def test_teardown_helpers_are_structurally_identical_across_runners(self) -> None:
        a = self._helper_structures(_CLI)
        b = self._helper_structures(self._SIBLING)
        self.assertEqual(sorted(a), sorted(self._HELPERS), "helper missing from validate-fast-and-packageability.py")
        self.assertEqual(sorted(b), sorted(self._HELPERS), "helper missing from workday-complete-step1-validate.py")
        for name in self._HELPERS:
            self.assertEqual(
                a[name],
                b[name],
                f"{name} drifted between the two ceremony runners -- apply the change to both copies",
            )


if __name__ == "__main__":
    unittest.main()
