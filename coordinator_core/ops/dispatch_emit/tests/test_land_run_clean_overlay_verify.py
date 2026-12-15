"""Falsifier: the landing set's scoped tests run in a shared clone of the candidate commit (verify stage), so
peer dirt in the worktree neither fails nor greens them; land_run only reads the keyed verdict, landing on green,
pre_existing or missing (the last two with an advisory) and refusing on red, inconclusive or a mismatched key, and
never runs a test itself."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_warm_repair import _thread_slot
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
    FIXTURE,
    LANDING,
    _VERDICT,
    _track_fixture,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    """The persistent mirror lives under the system Temp's coordinator root; every test gets its own."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


READER = "t/test_reader.py"
_READER_SRC = (
    "import pathlib\n\n\ndef test_reads_data():\n"
    "    assert pathlib.Path(__file__).with_name('data.txt').read_text().strip() == 'ok'\n"
)


def _repo(tmp_path, *, data: str = "ok\n"):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    _write(root, READER, _READER_SRC)
    _write(root, "t/data.txt", data)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    (root / "coordinator_core").mkdir()
    return root, _git(root, "rev-parse", "HEAD").strip()


_CPU_TREE_READABLE = sys.platform == "win32" or sys.platform.startswith("linux")
_BUSY_SILENT = "import time\nt = time.time()\nwhile time.time() - t < 5:\n    pass\nprint('done')\n"


_BUSY_CPU_SILENT = "import time\nwhile time.process_time() < 4.5:\n    pass\nprint('done')\n"


@pytest.mark.skipif(not _CPU_TREE_READABLE, reason="tree CPU is unreadable on this platform; output-only judgement")
def test_a_silent_cpu_burning_child_outlives_the_stall_window(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 0.0)
    done = cov._run([sys.executable, "-c", _BUSY_CPU_SILENT], tmp_path, None, stall_s=3.0)
    assert done.returncode == 0 and "done" in done.stdout


@pytest.mark.skipif(not _CPU_TREE_READABLE, reason="tree CPU is unreadable on this platform; output-only judgement")
def test_a_silent_idle_child_still_stalls(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 0.0)
    with pytest.raises(cov.PytestStalled):
        cov._run([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, None, stall_s=1.5)


def test_an_unreadable_tree_cpu_degrades_to_output_only_judgement(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 0.0)
    from coordinator_core.diagnostics import contained_run as cr

    spawn = cr.spawn_in_capped_job

    def blind(*a, **kw):
        proc, close = spawn(*a, **kw)
        close.tree_cpu_s = lambda: None
        return proc, close

    monkeypatch.setattr(cr, "spawn_in_capped_job", blind)
    with pytest.raises(cov.PytestStalled):
        cov._run([sys.executable, "-c", _BUSY_SILENT], tmp_path, None, stall_s=1.5)


def test_peer_dirt_in_the_worktree_does_not_fail_the_overlay(tmp_path):
    root, head = _repo(tmp_path)
    _write(root, "t/data.txt", "peer dirt\n")

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "green", out
    assert (root / "t" / "data.txt").read_text() == "peer dirt\n"


def test_the_mirror_lives_under_the_managed_temp_root_outside_the_repo_and_survives_the_verify(tmp_path):
    from coordinator_core import temp_layout

    root, head = _repo(tmp_path)

    assert cov.verify(root, "run1", head, [READER]).verdict == "green"

    mirror = cov.mirror_root(root)
    assert mirror.parent == temp_layout.coordinator_temp_root(root) / cov.MIRROR_DIRNAME
    assert mirror.is_dir() and (mirror / root.name / ".git").exists()
    assert root not in mirror.parents and not (root / "scratch").exists()


def test_a_configured_bulk_location_does_not_move_the_mirror(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    bulk = tmp_path / "bulk"
    (root / "coordinator.local.md").write_text(f'---\nbulk_scratch_dir: "{bulk}"\n---\n', encoding="utf-8")
    dests = _clone_dests(monkeypatch)

    assert cov.verify(root, "run1", head, [READER]).verdict == "green"

    assert dests == [str(cov.mirror_root(root) / root.name)] and not bulk.exists()


def test_the_mirror_name_is_not_a_managed_temp_shape_and_a_reap_pass_spares_it(tmp_path):
    from coordinator_core import temp_layout

    root, head = _repo(tmp_path)
    assert cov.verify(root, "run1", head, [READER]).verdict == "green"
    assert temp_layout._MANAGED_DIR_RE.fullmatch(cov.MIRROR_DIRNAME) is None
    dead = temp_layout.managed_tempdir(root) / temp_layout.RUN_TEMP_DIRNAME / "99999999-abcdef-dead"
    dead.mkdir(parents=True)

    temp_layout._reap_dead_owner_dirs(dead.parent)

    assert not dead.exists()
    assert (cov.mirror_root(root) / root.name / ".git").exists()
    assert cov.verify(root, "run2", head, [READER]).verdict == "green"


def test_a_red_in_the_candidate_is_red_even_when_the_worktree_is_clean(tmp_path):
    root, head = _repo(tmp_path, data="broken\n")

    out = cov.verify(root, "run1", head, [READER])

    assert out.red, out


def test_overlay_clone_keeps_the_live_repo_directory_name(tmp_path):
    root, head = _repo(tmp_path)
    _write(
        root, "t/test_name.py",
        "import pathlib\n\n\ndef test_name():\n"
        "    assert pathlib.Path(__file__).resolve().parents[1].name == 'repo'\n",
    )
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "name")
    head = _git(root, "rev-parse", "HEAD").strip()

    out = cov.verify(root, "run-id-not-repo", head, ["t/test_name.py"])

    assert out.verdict == "green", out


def _pytest_argv_head(monkeypatch, root, head, pin):
    if pin is not None:
        (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{pin}"\n---\n', encoding="utf-8")
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        seen.append(argv[0])
        return real([sys.executable, *argv[1:]] if "pytest" in argv else argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    cov.verify(root, "run1", head, [READER])
    return seen[-1]


def test_overlay_runs_pytest_under_the_repo_pinned_interpreter(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    shim = tmp_path / "pins" / "python3.99"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.chmod(0o755)
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_imports_pytest", lambda command: True)

    assert _pytest_argv_head(monkeypatch, root, head, shim) == str(shim)


def test_a_pin_held_only_in_a_machine_local_concern_file_reaches_a_verdict(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    reg = tmp_path / "machine-local"
    reg.mkdir()
    (reg / "registry.toml").write_text('concerns = ["example_retrieval_repo"]\n', encoding="utf-8")
    (reg / "example_retrieval_repo.local.toml").write_text(
        f"[example_retrieval_repo]\npython = '{sys.executable}'\n", encoding="utf-8"
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    (root / "coordinator.local.md").write_text(
        '---\ntargeted_test_python: "machine-local:example_retrieval_repo.python"\n---\n', encoding="utf-8"
    )

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "green", out
    assert "not set on this host" not in out.detail


def test_a_machine_local_pin_missing_from_every_layer_stays_an_environment_defect(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    reg = tmp_path / "machine-local"
    reg.mkdir()
    (reg / "registry.toml").write_text('concerns = ["example_retrieval_repo"]\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    (root / "coordinator.local.md").write_text(
        '---\ntargeted_test_python: "machine-local:example_retrieval_repo.python"\n---\n', encoding="utf-8"
    )

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == cov.ENV_DEFECT and "example_retrieval_repo.python" in out.detail, out


def test_overlay_runs_under_sys_executable_when_no_pin_is_declared(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    assert _pytest_argv_head(monkeypatch, root, head, None) == sys.executable


def test_an_unresolvable_pin_is_an_environment_defect_naming_the_interpreter_and_runs_no_pytest(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    ghost = tmp_path / "missing" / "python3.99"
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{ghost}"\n---\n', encoding="utf-8")
    monkeypatch.setattr(cov, "_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no pytest under a wrong interpreter")))

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == cov.ENV_DEFECT and not out.red, out
    assert str(ghost) in out.detail and "interpreter defect" in out.detail, out


_DEP_TEST = "t/test_needs_dep.py"


def test_an_absent_machine_local_pin_key_is_reported_naming_the_key(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver

    root, head = _repo(tmp_path)
    (root / "coordinator.local.md").write_text('---\ntargeted_test_python: "machine-local:no.such.key"\n---\n', encoding="utf-8")
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == cov.ENV_DEFECT and "no.such.key" in out.detail


def _dep_repo(tmp_path, module):
    root, _ = _repo(tmp_path)
    _write(root, _DEP_TEST, f"import {module}\n\n\ndef test_x():\n    assert {module}\n")
    _git(root, "add", _DEP_TEST)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "dep")
    return root, _git(root, "rev-parse", "HEAD").strip()


def test_a_missing_third_party_module_is_an_environment_defect_not_a_red(tmp_path):
    root, head = _dep_repo(tmp_path, "pyarrow_absent_from_every_interpreter")

    out = cov.verify(root, "run1", head, [_DEP_TEST])

    assert out.verdict == cov.ENV_DEFECT and not out.red, out
    assert "pyarrow_absent_from_every_interpreter" in out.detail and "the undeclared gate interpreter" in out.detail, out


def test_a_foreign_repo_with_no_pin_is_an_environment_defect_naming_the_key_and_runs_no_pytest(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_path_python", lambda name: None)
    root, head = _repo(tmp_path)
    (root / "coordinator_core").rmdir()
    ran = []
    monkeypatch.setattr(cov, "_run", lambda *a, **k: ran.append(a) or pytest.fail("pytest must not run"))

    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == cov.ENV_DEFECT and not ran, out
    assert "interpreter-pin-defect" in out.detail and "targeted_test_python" in out.detail, out
    assert cov.engine_python_command(root)


def test_a_foreign_repo_with_a_resolving_pin_still_verifies_green(tmp_path):
    root, head = _repo(tmp_path)
    (root / "coordinator_core").rmdir()
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")

    assert cov.verify(root, "run1", head, [READER]).verdict == "green"


def test_a_real_failure_beside_a_missing_module_stays_red(tmp_path):
    root, _ = _repo(tmp_path)
    _write(root, _DEP_TEST, "def test_real():\n    assert 1 == 2\n")
    _write(root, "t/test_needs_dep2.py", "def test_y():\n    import pyarrow_absent_from_every_interpreter\n")
    _git(root, "add", _DEP_TEST, "t/test_needs_dep2.py")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "mixed")
    head = _git(root, "rev-parse", "HEAD").strip()

    out = cov.verify(root, "run1", head, [_DEP_TEST, "t/test_needs_dep2.py"])

    assert out.red and out.verdict != cov.ENV_DEFECT, out


def test_missing_dependencies_masks_nothing_when_a_summary_line_is_not_an_import_failure(tmp_path):
    root, _ = _repo(tmp_path)
    boom = "ModuleNotFoundError: No module named 'zz_absent'\nFAILED t/a.py::test_x - assert 1 == 2\n"
    assert cov._missing_dependencies(boom, root) == []
    only = "ERROR t/a.py - ModuleNotFoundError: No module named 'zz_absent'\n"
    assert cov._missing_dependencies(only, root) == ["zz_absent"]


def test_a_missing_module_the_repo_carries_stays_red(tmp_path):
    root, base = _repo(tmp_path)
    _write(root, "t/test_peer.py", "import peer_only_mod\n\n\ndef test_x():\n    assert peer_only_mod\n")
    _git(root, "add", "t/test_peer.py")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "run")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, "t/peer_only_mod.py", "VALUE = 1\n")

    assert cov.verify(root, "run1", head, ["t/test_peer.py"], base_sha=base).red


def test_land_run_lands_an_environment_defect_verdict_with_an_advisory_never_verify_overlay_red(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    _, result = _dirty_land(halted, cov.ENV_DEFECT)

    assert result["committed"] is True, result
    assert result.get("refused") not in ("verify-overlay-red", "verify-overlay-unverified"), result
    assert result["clean_overlay_verify"]["verdict"] == cov.ENV_DEFECT
    assert cov.ENV_DEFECT in result["clean_overlay_verify"]["advisory"]


def test_an_environment_defect_verdict_round_trips_through_the_verdict_file(tmp_path):
    root, _ = _repo(tmp_path)
    measured = {"blobs": {}, "base_sha": "a" * 40, "sha": "b" * 40}
    cov.write_verdict(root, "run1", measured, cov.OverlayVerdict(cov.ENV_DEFECT, "interpreter defect: x", ("t/x.py",)))

    assert cov.check_verdict(root, "run1", measured).verdict == cov.ENV_DEFECT


def test_the_mirror_fill_runs_under_the_overlay_bound_not_the_2s_plumbing_budget(tmp_path, monkeypatch):
    """A full-tree checkout under run_git's 2s budget timed out on the live repo: rc -1, empty stderr."""
    root, head = _repo(tmp_path)
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        seen.append((argv[1:2], timeout))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    assert cov.verify(root, "run1", head, [READER]).verdict == "green"
    for verb in ("ls-tree", "update-index", "checkout-index"):
        assert [s for s in seen if s[0] == [verb]], (verb, seen)
    bounded = [s for s in seen if s[0] in (["checkout"], ["read-tree"], ["ls-tree"], ["update-index"], ["checkout-index"])]
    assert bounded and all(s[1] >= cov.TEST_TIMEOUT_S and s[1] != 2 for s in bounded), bounded


def _pytest_calls(monkeypatch, tmp_path, run_ids):
    from coordinator_core import run_scratch

    monkeypatch.setattr(run_scratch, "scratch_root", lambda fallback=None: tmp_path / "scratch")
    root, head = _repo(tmp_path)
    calls = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            calls.append((argv, kw.get("env")))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    for run_id in run_ids:
        assert cov.verify(root, run_id, head, [READER]).verdict == "green"
    return calls


def test_each_overlay_run_claims_its_own_run_scratch_holder_with_matching_basetemp_and_tmp(tmp_path, monkeypatch):
    (argv_a, env_a), (argv_b, env_b) = _pytest_calls(monkeypatch, tmp_path, ["run-a", "run-b"])
    base_a, base_b = (Path(a[a.index("--basetemp") + 1]) for a in (argv_a, argv_b))
    kind_dir = tmp_path / "scratch" / "repo" / cov.RUN_HOLDER_KIND
    for base, env, run_id in ((base_a, env_a, "run-a"), (base_b, env_b, "run-b")):
        holder = base.parent
        assert holder.parent == kind_dir and holder.name.startswith(run_id + ".")
        assert holder.name.endswith("." + str(os.getpid()))
        assert base == holder / "bt" and Path(env["TEMP"]) == holder / "tmp" and env["TMP"] == env["TEMP"]
        assert not holder.exists()
    assert base_a.parent != base_b.parent and env_a["TEMP"] != env_b["TEMP"]
    assert argv_a[argv_a.index("--rootdir") + 1] == str(cov.mirror_root(tmp_path / "repo") / "repo")


_PASSED_THEN_SESSIONFINISH_ERROR = (
    "..                                [100%]\n"
    "INTERNALERROR> Traceback (most recent call last):\n"
    "INTERNALERROR>   File \"_pytest/tmpdir.py\", line 1, in pytest_sessionfinish\n"
    "INTERNALERROR>     cleanup_dead_symlinks(root)\n"
    "INTERNALERROR> PermissionError: [WinError 5] Access is denied: 'pytest-current'\n"
    "2 passed in 0.10s\n"
)


@pytest.mark.parametrize("rc", [1, 3])
def test_a_sessionfinish_error_after_every_test_passed_is_green_and_keeps_the_error(tmp_path, monkeypatch, rc):
    root, head = _repo(tmp_path)
    real = cov._run

    def fake(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            return subprocess.CompletedProcess(argv, rc, _PASSED_THEN_SESSIONFINISH_ERROR, "")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", fake)
    out = cov.verify(root, "run1", head, [READER])
    assert out.verdict == "green" and "PermissionError" in out.detail


@pytest.mark.parametrize(
    "rc,text",
    [
        (1, "F.   [100%]\\nFAILED t/test_x.py::test_a\\n1 failed, 1 passed in 0.1s\\n"),
        (1, _PASSED_THEN_SESSIONFINISH_ERROR + "FAILED t/test_x.py::test_a\\n1 failed, 2 passed in 0.1s\\n"),
        (1, "ERROR t/test_x.py::test_a\\n1 passed, 1 error in 0.1s\\n"),
        (3, "INTERNALERROR> Traceback\\nINTERNALERROR> KeyError: x\\n2 passed in 0.1s\\n"),
        (2, _PASSED_THEN_SESSIONFINISH_ERROR),
        (1, "PermissionError in pytest_sessionfinish\\n"),
    ],
)
def test_a_failed_test_or_a_non_teardown_internal_error_stays_red_or_inconclusive(rc, text):
    assert not cov.teardown_only_error(rc, text.replace("\\n", "\n"))


_RESIDUE_LINES = (
    "managed-temp: left in session Temp: coordinator\n"
    "[forced-exit] rc=1: 1 entry left in session Temp /x/pytest/r/tmp: coordinator\n"
)


def _fake_pytest(monkeypatch, rc, out, err=""):
    real = cov._run

    def fake(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            return subprocess.CompletedProcess(argv, rc, out, err)
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", fake)


def test_passed_only_output_with_a_session_temp_residue_is_green_and_reports_the_residue(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    _fake_pytest(monkeypatch, 1, "..  [100%]\n79 passed in 1.79s\n", _RESIDUE_LINES)
    out = cov.verify(root, "run1", head, [READER])
    assert out.verdict == "green"
    assert "managed-temp residue" in out.detail and "[forced-exit] rc=1" in out.detail and "coordinator" in out.detail


@pytest.mark.parametrize(
    "rc,out",
    [
        (1, "F.  [100%]\nFAILED t/test_x.py::test_a\n1 failed, 1 passed in 0.1s\n"),
        (1, "ERROR t/test_x.py::test_a\n1 passed, 1 error in 0.1s\n"),
        (1, "INTERNALERROR> KeyError: x\n2 passed in 0.1s\n"),
        (2, "ERROR collecting t/test_x.py\n1 error during collection\n2 passed in 0.1s\n"),
    ],
)
def test_a_failure_alongside_a_session_temp_residue_stays_red(tmp_path, monkeypatch, rc, out):
    root, head = _repo(tmp_path)
    _fake_pytest(monkeypatch, rc, out, _RESIDUE_LINES)
    assert not cov.temp_residue_only(rc, out + _RESIDUE_LINES)
    assert cov.verify(root, "run1", head, [READER]).verdict != "green"


def test_a_forced_exit_that_is_not_a_session_temp_residue_stays_red(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    err = "[forced-exit] rc=1: something else broke\n"
    _fake_pytest(monkeypatch, 1, "2 passed in 0.1s\n", err)
    assert not cov.temp_residue_only(1, "2 passed in 0.1s\n" + err)
    assert cov.verify(root, "run1", head, [READER]).verdict != "green"


def test_a_real_failed_test_is_still_red(tmp_path):
    root, head = _repo(tmp_path, data="bad\n")
    assert cov.verify(root, "run1", head, [READER]).verdict == "red"


def test_an_inherited_guard_plugin_the_mirror_lacks_does_not_end_the_verify(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p coordinator_core.testing.nested_session_guard")
    root, head = _repo(tmp_path, data="bad\n")
    assert cov.verify(root, "run1", head, [READER]).verdict == "red"


_SECOND = "t/test_second.py"


def _two_commits(tmp_path, base_data: str, head_data: str, second_data: str = "ok\n"):
    """Base commit holds `base_data`; the candidate commit holds `head_data` and a second reader test."""
    root, base = _repo(tmp_path, data=base_data)
    _write(root, "t/data.txt", head_data)
    _write(root, _SECOND, _READER_SRC.replace("test_reads_data", "test_reads_second").replace("data.txt", "second.txt"))
    _write(root, "t/second.txt", second_data)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "candidate")
    return root, base, _git(root, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("shape", ["posix", "windows"])
def test_a_seed_the_run_deleted_leaves_the_seed_set_and_a_never_tracked_seed_stays(tmp_path, shape):
    root, base = _repo(tmp_path)
    (root / READER).unlink()
    seed = READER if shape == "posix" else READER.replace("/", "\\")

    assert cov.live_seeds(root, [seed], base) == []
    assert cov.live_seeds(root, [seed, "t/test_never.py"], base) == ["t/test_never.py"]
    assert cov.live_seeds(root, [seed], None) == [seed]


def test_main_greens_a_landing_set_whose_every_seed_the_run_deleted(tmp_path, capsys):
    root, base = _repo(tmp_path)
    _git(root, "rm", "-q", READER)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "delete reader")
    head = _git(root, "rev-parse", "HEAD").strip()
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    record = measured_rev_record_path(root, "run-del")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"sha": head, "base_sha": base, "paths": [READER]}), encoding="utf-8")

    assert cov.main(["--run-id", "run-del", "--repo-root", str(root)]) == 0
    assert "overlay verdict: green" in capsys.readouterr().out
    assert json.loads(cov.verdict_path(root, "run-del").read_text(encoding="utf-8"))["verdict"] == "green"


def test_main_stays_inconclusive_for_a_landing_set_with_no_test_seeds(tmp_path):
    root, base = _repo(tmp_path)
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    record = measured_rev_record_path(root, "run-none")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"sha": base, "base_sha": base, "paths": ["t/data.txt"]}), encoding="utf-8")

    assert cov.main(["--run-id", "run-none", "--repo-root", str(root)]) == 2


def test_a_present_seed_is_kept(tmp_path):
    root, base = _repo(tmp_path)

    assert cov.live_seeds(root, [READER], base) == [READER]


def test_a_red_over_the_importer_cap_leads_with_the_failing_id_before_the_cap_note(tmp_path):
    root, base = _repo(tmp_path, data="bad\n")
    _write(root, "t/widget.py", "X = 1\n")
    extra = cov.IMPORTER_CAP + 5
    for i in range(extra):
        _write(root, f"t/test_imp_{i:03d}.py", f"import widget\n\n\ndef test_imp_{i}():\n    assert widget\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "importers")
    head = _git(root, "rev-parse", "HEAD").strip()

    out = cov.verify(root, "run1", head, [READER], touched=["t/widget.py"])

    assert out.verdict == "red", out
    assert out.detail.startswith(f"failing: {READER}::test_reads_data"), out.detail
    assert out.detail.index("failing:") < out.detail.index("importer cap")
    assert f"importer cap {cov.IMPORTER_CAP}: 5 importing test file(s) not run" in out.detail
    assert out.failing == (f"{READER}::test_reads_data",)


def _importers_over_the_cap(tmp_path, *, data: str):
    root, base = _repo(tmp_path, data=data)
    _write(root, "t/widget.py", "X = 1\n")
    for i in range(cov.IMPORTER_CAP + 5):
        _write(root, f"t/test_imp_{i:03d}.py", f"import widget\n\n\ndef test_imp_{i}():\n    assert widget\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "importers")
    return root, _git(root, "rev-parse", "HEAD").strip()


def test_importers_dropped_by_the_cap_alone_leave_the_verdict_green_with_the_cap_note(tmp_path):
    root, head = _importers_over_the_cap(tmp_path, data="ok\n")

    out = cov.verify(root, "run1", head, [READER], touched=["t/widget.py"])

    assert out.verdict == "green", out
    assert f"importer cap {cov.IMPORTER_CAP}: 5 importing test file(s) not run" in out.detail


def test_a_red_over_the_cap_with_no_parseable_failing_id_names_its_cause_before_the_cap_note(tmp_path, monkeypatch):
    root, head = _importers_over_the_cap(tmp_path, data="bad\n")
    monkeypatch.setattr(cov, "failing_ids", lambda output: ())

    out = cov.verify(root, "run1", head, [READER], touched=["t/widget.py"])

    assert out.verdict == "red", out
    assert out.detail.startswith("infrastructure: pytest ended with no failed test id"), out.detail
    assert out.detail.index("pytest exit 1") < out.detail.index("importer cap")


def test_a_red_that_fails_identically_at_base_is_pre_existing_and_names_the_ids(tmp_path):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n")

    out = cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base)

    assert out.verdict == "pre_existing", out
    assert f"{READER}::test_reads_data" in out.detail
    assert cov.verify(root, "run2", head, [READER, _SECOND]).verdict == "red"


def test_a_red_that_passes_at_base_stays_red(tmp_path):
    root, base, head = _two_commits(tmp_path, "ok\n", "broken\n")

    assert cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base).verdict == "red"


def test_a_mix_of_base_failing_and_newly_failing_ids_stays_red(tmp_path):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n", second_data="bad\n")

    out = cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base)

    assert out.verdict == "red", out


def test_a_red_with_no_base_sha_stays_red(tmp_path):
    root, _base, head = _two_commits(tmp_path, "broken\n", "broken\n")

    assert cov.verify(root, "run1", head, [READER]).verdict == "red"


def test_pre_existing_is_a_readable_verdict_that_is_not_red(tmp_path):
    root, head = _repo(tmp_path)
    measured = {"blobs": {"a": "1"}, "base_sha": "b" * 40, "sha": head}
    cov.write_verdict(root, "run1", measured, cov.OverlayVerdict("pre_existing", "ids", ("t/x.py",), argv=("pytest t/x.py",)))

    out = cov.check_verdict(root, "run1", measured)

    assert out.verdict == "pre_existing" and not out.red


def test_a_timed_out_overlay_checkout_is_named_with_its_budget_never_silent(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.delenv(cov.EXPORT_TIMEOUT_ENV, raising=False)

    def slow(argv, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cov, "_run", slow)
    out = cov.verify(root, "run1", head, [READER])
    assert out.verdict == "inconclusive"
    assert "timed out after " in out.detail and " seconds" in out.detail and cov.budget_source() in out.detail, out.detail
    assert cov.EXPORT_TIMEOUT_ENV not in out.detail, out.detail


def _clone_dests(monkeypatch):
    dests = []
    real = cov.run_git

    def spy(args, **kw):
        if args[:1] == ["clone"]:
            dests.append(args[-1])
        return real(args, **kw)

    monkeypatch.setattr(cov, "run_git", spy)
    return dests


def test_no_seeds_and_an_unreachable_candidate_are_inconclusive_never_red(tmp_path):
    root, head = _repo(tmp_path)

    assert cov.verify(root, "run1", head, []).verdict == "inconclusive"
    assert cov.verify(root, "run1", "0" * 40, [READER]).verdict == "inconclusive"
    assert cov.verify(root, "run2", head, [READER]).verdict == "green"


def _no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("land_run must not run the overlay verify")

    monkeypatch.setattr(cov, "verify", boom)
    monkeypatch.setattr(cov, "_run", boom)


def _verdict(root, measured, verdict, **over):
    cov.write_verdict(root, RUN2, {**measured, **over}, cov.OverlayVerdict(verdict, "boom", ("t/x.py",), argv=("pytest t/x.py",)))


def _dirty_land(halted, verdict, *, mutate=None):
    _, measured, result = _dirty_land_head(halted, verdict, mutate=mutate)
    return measured, result


def _dirty_land_head(halted, verdict, *, mutate=None):
    _track_fixture(halted)
    resume, token = _stage(halted)
    measured = mr.measured_rev(RUN2, LANDING, repo_root=halted)
    if verdict:
        _verdict(halted, measured, verdict, **(mutate or {}))
    _write(halted, FIXTURE, '{"a": 9, "dirty": true}\n')
    head_before = _git(halted, "rev-parse", "HEAD").strip()
    return head_before, measured, _terminal_with(halted, token, resume, _VERDICT)


def _assert_only_run_record_landed(halted, head_before):
    moved = _git(halted, "diff", "--name-only", head_before, "HEAD").split()
    assert all(p.startswith("state/warp/") for p in moved), moved
    assert FIXTURE not in moved, moved


def test_land_run_lands_on_a_green_verdict_despite_foreign_dirt(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    _, result = _dirty_land(halted, "green")

    assert result["committed"] is True, result
    assert FIXTURE in result["reach_dirt_foreign"]
    assert result["clean_overlay_verify"]["verdict"] == "green"
    assert FIXTURE in _git(halted, "status", "--porcelain", "--", FIXTURE)


def test_land_run_refuses_a_red_verdict(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    head_before, _, result = _dirty_land_head(halted, "red")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-red", result
    _assert_only_run_record_landed(halted, head_before)
    assert "dirty" not in _git(halted, "show", f"HEAD:{FIXTURE}")


def test_land_run_refuses_an_inconclusive_verdict(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    head_before, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-unverified", result
    assert "inconclusive" in result["error"], result
    _assert_only_run_record_landed(halted, head_before)
    assert "dirty" not in _git(halted, "show", f"HEAD:{FIXTURE}")
    assert FIXTURE in result["reach_dirt_foreign"]


def test_the_refusal_names_the_unclaimed_reach_path_and_never_asserts_peer_dirt(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    _, result = _dirty_land(halted, "red")

    assert result["refused"] == "verify-overlay-red", result
    assert f"{FIXTURE} (uncommitted, no run claims it)" in result["error"], result
    assert "peer dirt" not in result["error"], result


_REVERIFY = "coordinator_core/ops/reverify_base_measure.py"
_REVERIFY_TEST = "coordinator_core/ops/tests/test_reverify_base_measure.py"


def test_the_ae535d_shape_names_the_run_own_withheld_paths_and_their_claimant_run_ids():
    from coordinator_core.ops.dispatch_emit.land_run import _overlay_refusal_text

    text = _overlay_refusal_text(
        {_REVERIFY: "12ed92-91b9c0, 15d3ff-77f927", _REVERIFY_TEST: "unattributed", "t/peer.py": "9b617f-0d919a"},
        {_REVERIFY: "peer-claim-indeterminate", _REVERIFY_TEST: "peer-claim-indeterminate"},
        "red", "7 failed", "Run the verify, then re-land",
    )

    assert f"{_REVERIFY} (this run's own path, withheld from the landing: peer-claim-indeterminate; claimant run 12ed92-91b9c0, 15d3ff-77f927)" in text
    assert f"{_REVERIFY_TEST} (this run's own path, withheld from the landing: peer-claim-indeterminate)" in text
    assert "t/peer.py (claimed by run 9b617f-0d919a)" in text
    assert "leaves the overlay partial" in text
    assert "peer dirt" not in text
    assert text.startswith("landing refused: the clean-overlay verdict is red: 7 failed.")
    assert text.endswith("Run the verify, then re-land")


def test_a_refusal_without_a_run_withheld_path_does_not_blame_a_partial_overlay():
    from coordinator_core.ops.dispatch_emit.land_run import _overlay_refusal_text

    text = _overlay_refusal_text({"t/x.py": "unattributed"}, {}, "inconclusive", "no test ran", "remedy")

    assert "t/x.py (uncommitted, no run claims it)" in text
    assert "partial" not in text


def test_land_run_lands_a_pre_existing_verdict_with_an_advisory_trailer(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    _, result = _dirty_land(halted, "pre_existing")

    assert result["committed"] is True, result
    assert not result.get("refused")
    assert result["clean_overlay_verify"]["verdict"] == "pre_existing"
    assert "pre_existing" in result["clean_overlay_verify"]["advisory"]
    assert _git(halted, "log", "-1", "--format=%(trailers:key=Overlay,valueonly)").strip().startswith("pre_existing"), _git(halted, "log", "-1", "--format=%B")


def test_land_run_reverifies_a_mismatched_verdict_and_lands_when_pre_existing(halted, monkeypatch):  # noqa: F811
    _reverify_spy(monkeypatch, "pre_existing")

    _, result = _dirty_land(halted, "green", mutate={"blobs": {"x": "0" * 40}})

    assert result["committed"] is True, result
    assert result["clean_overlay_verify"]["verdict"] == "pre_existing"


def test_land_run_lands_a_missing_verdict_with_an_advisory_trailer(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    _, result = _dirty_land(halted, None)

    assert result["committed"] is True, result
    assert not result.get("refused")
    assert result["clean_overlay_verify"]["verdict"] == "missing"
    assert "no overlay verdict was written" in result["clean_overlay_verify"]["advisory"]
    assert FIXTURE in result["reach_dirt_foreign"]
    assert _git(halted, "log", "-1", "--format=%(trailers:key=Overlay,valueonly)").strip().startswith("missing — no overlay verdict"), _git(halted, "log", "-1", "--format=%B")


@pytest.mark.parametrize("field", ["blobs", "base_sha"])
def test_land_run_refuses_a_verdict_keyed_to_another_landing_set_or_head(halted, monkeypatch, field):  # noqa: F811
    _no_spawn(monkeypatch)
    _track_fixture(halted)
    measured = mr.measured_rev(RUN2, LANDING, repo_root=halted)
    other = {"blobs": {"x": "0" * 40}} if field == "blobs" else {"base_sha": "1" * 40}
    assert cov.check_verdict(halted, RUN2, measured).verdict == "missing"
    _verdict(halted, measured, "green", **other)

    out = cov.check_verdict(halted, RUN2, measured)

    assert out.verdict == "mismatch", out


@pytest.mark.parametrize("field", ["blobs", "base_sha"])
def test_land_run_refuses_a_mismatched_verdict_when_the_reverify_is_inconclusive(halted, monkeypatch, field):  # noqa: F811
    calls = _reverify_spy(monkeypatch, None)
    other = {"blobs": {"x": "0" * 40}} if field == "blobs" else {"base_sha": "1" * 40}

    _, result = _dirty_land(halted, "green", mutate=other)

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-unverified", result
    assert len(calls) == 1


def _reverify_spy(monkeypatch, verdict):
    """Stand in for the detached re-verify land_run reaches through `reverify_on_mismatch`; `verdict`
    None models a re-verify that never produced a green/red verdict (the stale mismatch comes back)."""
    calls = []

    def fake(root, run, measured, stale, **_):
        calls.append((run, cov.overlay_candidate(measured), tuple(stale.seeds)))
        return stale if verdict is None else cov.OverlayVerdict(verdict, "reverified", tuple(stale.seeds))

    monkeypatch.setattr(cov, "reverify_on_mismatch", fake)
    monkeypatch.setattr(cov, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("land_run must not verify in-process")))
    return calls


@pytest.mark.parametrize("field", ["blobs", "base_sha"])
def test_land_run_reverifies_a_mismatched_verdict_and_lands_when_green(halted, monkeypatch, field):  # noqa: F811
    calls = _reverify_spy(monkeypatch, "green")
    other = {"blobs": {"x": "0" * 40}} if field == "blobs" else {"base_sha": "1" * 40}

    measured, result = _dirty_land(halted, "green", mutate=other)

    assert result["committed"] is True, result
    assert not result.get("refused")
    assert result["clean_overlay_verify"]["verdict"] == "green"
    assert calls == [(RUN2, cov.overlay_candidate(measured), ("t/x.py",))]


def test_land_run_reverifies_a_mismatched_verdict_and_refuses_red(halted, monkeypatch):  # noqa: F811
    calls = _reverify_spy(monkeypatch, "red")

    head_before, _, result = _dirty_land_head(halted, "green", mutate={"blobs": {"x": "0" * 40}})

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-red", result
    assert len(calls) == 1
    _assert_only_run_record_landed(halted, head_before)
    assert "dirty" not in _git(halted, "show", f"HEAD:{FIXTURE}")


def test_a_mismatch_with_no_recorded_seeds_is_not_reverified(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cov, "verify", lambda *a, **k: calls.append(a))
    stale = cov.OverlayVerdict("mismatch", "keyed to a different landing set blobs", ())

    out = cov.reverify_on_mismatch(tmp_path, "run1", {"sha": "a" * 40}, stale)

    assert out is stale and calls == []


_REVERIFY_MEASURED = {"sha": "a" * 40, "base_sha": "b" * 40, "blobs": {"x": "1" * 40}}
_REVERIFY_STALE = cov.OverlayVerdict("mismatch", "keyed to a different landing set blobs", ("t/x.py",))


@pytest.mark.parametrize("fresh,expect", [("green", "green"), ("red", "red"), ("pre_existing", "pre_existing")])
def test_reverify_returns_a_fresh_verdict_already_on_disk_without_spawning(tmp_path, monkeypatch, fresh, expect):
    cov.write_verdict(tmp_path, "run1", _REVERIFY_MEASURED, cov.OverlayVerdict(fresh, "d", ("t/x.py",), argv=("pytest t/x.py",)))
    spawned = []
    monkeypatch.setattr(time, "sleep", lambda s: spawned.append("slept"))

    out = cov.reverify_on_mismatch(
        tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=lambda *a: spawned.append(a) or True,
    )

    assert out.verdict == expect and spawned == []


def test_reverify_with_no_fresh_verdict_spawns_once_and_parks_without_sleeping(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_deadline

    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    spawned = []

    def spawn(engine, script, argv):
        spawned.append(argv)
        return True

    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        cov.reverify_on_mismatch(tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=spawn)

    assert raised.value.step is True and raised.value.leg == cov.REVERIFY_STEP
    assert slept == []
    assert len(spawned) == 1 and spawned[0][:2] == ["--run-id", "run1"]


def test_a_resent_landing_parks_without_a_second_spawn_while_an_overlay_is_in_flight(tmp_path):
    from coordinator_core.ops.dispatch_emit import land_deadline

    spawned = []

    def spawn(engine, script, argv):
        spawned.append(argv)
        return True

    for _ in range(3):
        with pytest.raises(land_deadline.LandDeadlineExceeded):
            cov.reverify_on_mismatch(tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=spawn)

    assert len(spawned) == 1


def test_a_stale_inflight_marker_is_replaced_and_spawns_again(tmp_path):
    from coordinator_core.ops.dispatch_emit import land_deadline

    marker = cov._inflight_path(tmp_path, "run1")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    old = time.time() - cov.INFLIGHT_TTL_S - 5
    os.utime(marker, (old, old))
    spawned = []

    with pytest.raises(land_deadline.LandDeadlineExceeded):
        cov.reverify_on_mismatch(
            tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=lambda *a: spawned.append(a) or True,
        )

    assert len(spawned) == 1


def test_the_inflight_ttl_outlasts_the_largest_scaled_export_step_and_holds_a_younger_live_marker(tmp_path):
    assert cov.INFLIGHT_TTL_S >= 3 * cov.export_step_timeout_s(cov.INFLIGHT_PATH_BOUND)
    assert cov.INFLIGHT_TTL_S > 3 * cov.TEST_TIMEOUT_S
    marker = cov._inflight_path(tmp_path, "run1")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(os.getpid()), encoding="ascii")
    young = time.time() - 3 * cov.TEST_TIMEOUT_S - 60
    os.utime(marker, (young, young))

    assert cov._inflight_held(marker)


def test_a_failed_spawn_releases_the_inflight_marker(tmp_path):
    out = cov.reverify_on_mismatch(tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=lambda *a: False)

    assert out is _REVERIFY_STALE and not cov._inflight_path(tmp_path, "run1").exists()


def test_reverify_with_an_inconclusive_verdict_on_disk_returns_stale_without_spawning(tmp_path):
    cov.write_verdict(tmp_path, "run1", _REVERIFY_MEASURED, cov.OverlayVerdict("inconclusive", "d", ("t/x.py",)))
    spawned = []

    out = cov.reverify_on_mismatch(
        tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=lambda *a: spawned.append(a) or True,
    )

    assert out is _REVERIFY_STALE and spawned == []


def test_reverify_whose_spawn_fails_returns_the_stale_verdict_instead_of_parking(tmp_path):
    out = cov.reverify_on_mismatch(
        tmp_path, "run1", _REVERIFY_MEASURED, _REVERIFY_STALE, spawn=lambda *a: False,
    )

    assert out is _REVERIFY_STALE


def test_no_foreign_dirt_needs_no_verdict_and_runs_no_overlay(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _track_fixture(halted)
    resume, token = _stage(halted)
    mr.measured_rev(RUN2, LANDING, repo_root=halted)

    result = _terminal_with(halted, token, resume, _VERDICT)

    assert result["committed"] is True, result


def test_cli_writes_a_verdict_land_run_reads(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    run = "warp-2026-11-01-cli-abc123"
    record = cov.measured_rev_record_path(root, run)
    record.parent.mkdir(parents=True, exist_ok=True)
    measured = {"sha": head, "base_sha": head, "paths": [READER], "blobs": {READER: "b"}}
    record.write_text(json.dumps(measured), encoding="utf-8")
    _write(root, "t/data.txt", "peer dirt\n")

    assert cov.main(["--run-id", run, "--repo-root", str(root)]) == 0

    assert cov.check_verdict(root, run, measured).verdict == "green"


def test_reading_the_verdict_stays_inside_the_brightline(tmp_path):
    measured = {"sha": "a" * 40, "base_sha": "b" * 40, "blobs": {"p": "c" * 40}}
    cov.write_verdict(tmp_path, RUN2, measured, cov.OverlayVerdict("green", "", ("t.py",), argv=("pytest t.py",)))
    start = time.process_time()
    for _ in range(20):
        assert cov.check_verdict(tmp_path, RUN2, measured).verdict == "green"
    assert (time.process_time() - start) / 20 < 0.05


def _peer_dirty(tmp_path, monkeypatch, *, splittable: bool):
    """READER passes at HEAD ('ok'); the worktree data.txt carries a peer's hunk that breaks it."""
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    root, head = _repo(tmp_path)
    _write(root, "t/data.txt", "peer dirt\n")
    ok = _git(root, "rev-parse", f"{head}:t/data.txt").strip()
    if splittable:
        found = ({"t/data.txt": {"blob": ok, "owner": "run-peer", "lines": "1"}}, {})
    else:
        found = ({}, {"t/data.txt": {"owner": "run-peer", "lines": "1"}})
    monkeypatch.setattr(hp, "peer_split", lambda root, run, paths, **k: found)
    run = "warp-2026-11-12-peer-abc123"
    measured = mr.measured_rev(run, ["t/data.txt", READER], repo_root=root)
    return root, run, measured


def test_overlay_over_the_split_candidate_is_green_where_the_whole_file_candidate_is_red(tmp_path, monkeypatch):
    root, run, measured = _peer_dirty(tmp_path, monkeypatch, splittable=True)

    assert cov.verify(root, run, measured["sha"], [READER]).red
    assert cov.main(["--run-id", run, "--repo-root", str(root)]) == 0

    verdict = cov.check_verdict(root, run, measured)
    assert verdict.verdict == "green"
    assert "run-peer" in verdict.detail and "split out" in verdict.detail


def test_an_unsplittable_peer_hunk_turns_the_red_into_an_owner_naming_inconclusive(tmp_path, monkeypatch):
    root, run, measured = _peer_dirty(tmp_path, monkeypatch, splittable=False)

    assert cov.main(["--run-id", run, "--repo-root", str(root)]) == 2

    verdict = cov.check_verdict(root, run, measured)
    assert verdict.verdict == "inconclusive" and not verdict.red
    assert "run-peer" in verdict.detail and "t/data.txt" in verdict.detail


def test_a_red_with_no_peer_hunk_recorded_stays_red(tmp_path):
    root, head = _repo(tmp_path, data="bad\n")
    measured = {"sha": head, "base_sha": head, "paths": [READER], "blobs": {}}

    out = cov.name_peer_owners(cov.verify(root, "run1", head, [READER]), measured)

    assert out.red and "peer" not in out.detail


def _green_over(root, measured):
    cov.write_verdict(root, "run1", measured, cov.OverlayVerdict("green", "ok", ()))


def test_measured_rev_records_the_touched_paths_it_measured(tmp_path):
    root, _head = _repo(tmp_path)
    _write(root, READER, _READER_SRC + "\n# edited\n")

    measured = mr.measured_rev("run1", [READER], repo_root=root)

    assert json.loads(mr.touched_record_path(root, "run1").read_text(encoding="utf-8")) == [READER]
    assert "touched" not in measured
    _green_over(root, measured)
    assert cov.check_verdict(root, "run1", measured).verdict == "green"


def test_check_verdict_reads_the_recorded_touched_set_when_the_record_carries_none(tmp_path):
    root, head = _repo(tmp_path)
    measured = {"sha": head, "base_sha": head, "blobs": {READER: "a" * 40}, "removed": []}
    _green_over(root, measured)
    path = mr.touched_record_path(root, "run1")
    path.write_text(json.dumps([READER, "t/data.txt"]), encoding="utf-8")

    out = cov.check_verdict(root, "run1", measured)

    assert out.verdict == "mismatch" and "t/data.txt" in out.detail, out


def test_a_landing_set_omitting_a_run_touched_path_is_a_mismatch_naming_it(tmp_path):
    root, head = _repo(tmp_path)
    measured = {
        "sha": head, "base_sha": head, "blobs": {READER: "a" * 40}, "removed": [],
        "touched": [READER, "t/data.txt"],
    }
    _green_over(root, {**measured, "touched": [READER]})

    out = cov.check_verdict(root, "run1", measured)

    assert out.verdict == "mismatch", out
    assert "t/data.txt" in out.detail and READER not in out.detail


def test_a_removed_touched_path_and_a_record_without_touched_are_not_leftovers(tmp_path):
    root, head = _repo(tmp_path)
    base = {"sha": head, "base_sha": head, "blobs": {READER: "a" * 40}, "removed": ["t/gone.txt"]}
    _green_over(root, base)

    assert cov.check_verdict(root, "run1", {**base, "touched": [READER, "t/gone.txt"]}).verdict == "green"
    assert cov.check_verdict(root, "run1", base).verdict == "green"


_RUN_MOD_TEST = "t/test_run_mod.py"


def _peer_import_repo(tmp_path):
    """HEAD holds only the reader; the run's declared test imports `t/peer_mod.py`, an uncommitted peer file."""
    root, head = _repo(tmp_path)
    _write(root, _RUN_MOD_TEST, "import peer_mod\n\n\ndef test_uses_peer():\n    assert peer_mod.VALUE == 1\n")
    _write(root, "t/peer_mod.py", "VALUE = 1\n")
    return root, head


def _pytest_in(root, export, *ids):
    return cov._run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *ids], export, 120).returncode


def test_clean_export_carries_head_plus_declared_paths_and_no_other_worktree_dirt(tmp_path):
    root, _head = _peer_import_repo(tmp_path)
    _write(root, "t/data.txt", "peer dirt\n")

    with cov.clean_export(root, "run1", [_RUN_MOD_TEST]) as export:
        assert (export / _RUN_MOD_TEST).is_file()
        assert not (export / "t" / "peer_mod.py").exists()
        assert (export / "t" / "data.txt").read_text().strip() == "ok"
        assert _pytest_in(root, export, _RUN_MOD_TEST) != 0
    assert _pytest_in(root, root, _RUN_MOD_TEST) == 0


def test_a_declared_peer_module_is_in_the_export_and_a_declared_deletion_is_applied(tmp_path):
    root, _head = _peer_import_repo(tmp_path)
    (root / READER).unlink()

    with cov.clean_export(root, "run1", [_RUN_MOD_TEST, "t/peer_mod.py", READER]) as export:
        assert (export / "t" / "peer_mod.py").is_file() and not (export / READER).exists()
        assert _pytest_in(root, export, _RUN_MOD_TEST) == 0


def test_a_later_export_drops_the_previous_runs_overlay_and_a_bad_path_fails_before_any_write(tmp_path):
    root, _head = _peer_import_repo(tmp_path)

    with cov.clean_export(root, "run1", [_RUN_MOD_TEST, "t/peer_mod.py"]) as first:
        assert (first / "t" / "peer_mod.py").is_file()
    with cov.clean_export(root, "run2", [_RUN_MOD_TEST]) as second:
        assert second == first and not (second / "t" / "peer_mod.py").exists()
        assert _pytest_in(root, second, _RUN_MOD_TEST) != 0

    with pytest.raises(cov.ExportError):
        with cov.clean_export(root, "run3", ["../escape.txt"]):
            raise AssertionError("a bad declared path must fail before the body runs")


def _legs(into):
    """A leg hook that records `(name, files_written)` and offers the extra dict a `LegMeter` would."""
    from contextlib import contextmanager

    @contextmanager
    def leg(name):
        extra = {}
        yield extra
        into.append((name, extra.get("files_written")))

    return leg


def test_a_second_verify_reuses_the_mirror_and_writes_only_the_changed_paths(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "ok\n\n")
    clones = _clone_dests(monkeypatch)
    legs: list = []

    assert cov.verify(root, "run1", base, [READER], leg=_legs(legs)).verdict == "green"
    cold = dict(legs)
    legs.clear()
    assert cov.verify(root, "run2", head, [READER, _SECOND], leg=_legs(legs)).verdict == "green"
    legs_warm = dict(legs)
    legs.clear()
    assert cov.verify(root, "run3", head, [READER, _SECOND], leg=_legs(legs)).verdict == "green"

    assert len(clones) == 1 and "clone" in cold and "clone" not in legs_warm
    assert cold["checkout"] == 2 and legs_warm["checkout"] == 3
    assert dict(legs)["checkout"] == 0 and "clone" not in dict(legs)


def test_a_warm_advance_writes_the_diff_by_index_info_never_a_tree_walk_or_full_checkout(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "ok\n\n")
    assert cov.verify(root, "run1", base, [READER]).verdict == "green"
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        seen.append(argv[1:])
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    assert cov.verify(root, "run2", head, [READER, _SECOND]).verdict == "green"

    assert any(a[:1] == ["diff-tree"] and a[-2:] == [_git(root, "rev-parse", base + "^{commit}").strip(), head] for a in seen), seen
    assert any(a[:1] == ["update-index"] and "--index-info" in a for a in seen), seen
    assert any(a[:1] == ["checkout-index"] for a in seen), seen
    assert not [a for a in seen if a[:1] in (["read-tree"], ["checkout"]) or "--detach" in a]


def test_a_warm_advance_reproduces_the_target_tree_across_add_modify_delete_mode_and_dir_swaps(tmp_path):
    root, base = _repo(tmp_path)
    mroot = cov.mirror_root(root)
    with cov._mirror_lock(root) as held:
        dest = cov._prepare_guarded(root, held, base, cov._no_leg)
    _write(root, "t/data.txt", "changed\n")
    _write(root, "t/new/deep/file.txt", "new\n")
    _write(root, "archive/hidden.txt", "hidden\n")
    _write(root, "swap", "a file\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "second")
    second = _git(root, "rev-parse", "HEAD").strip()
    (root / "swap").unlink()
    _write(root, "swap/inner.txt", "now a dir\n")
    (root / "t" / "test_reader.py").unlink()
    _git(root, "add", "-A")
    _git(root, "update-index", "--chmod=+x", "t/data.txt")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "third")
    third = _git(root, "rev-parse", "HEAD").strip()

    for target in (second, third):
        with cov._mirror_lock(root) as held:
            cov._prepare_guarded(root, held, target, cov._no_leg)
        assert _git(dest, "write-tree").strip() == _git(root, "rev-parse", target + "^{tree}").strip()
        assert _git(dest, "diff", "--stat").strip() == ""

    assert not (dest / "t" / "test_reader.py").exists() and (dest / "swap" / "inner.txt").is_file()
    assert (dest / "t" / "new" / "deep" / "file.txt").read_text() == "new\n"
    assert not (dest / "archive").exists()
    assert cov._state_read(mroot) == third


def test_a_second_export_writes_only_the_overlaid_paths_that_differ(tmp_path):
    root, _head = _peer_import_repo(tmp_path)
    legs: list = []

    declared = [_RUN_MOD_TEST, "t/peer_mod.py"]
    with cov.clean_export(root, "run1", declared, leg=_legs(legs)) as export:
        untouched = (export / READER).stat().st_mtime_ns
    assert dict(legs)["checkout"] == 2 + 2
    legs.clear()
    with cov.clean_export(root, "run2", declared, leg=_legs(legs)) as export:
        assert (export / READER).stat().st_mtime_ns == untouched
    assert dict(legs)["checkout"] == 2 + 2 and "clone" not in dict(legs)
    legs.clear()
    _write(root, "t/peer_mod.py", "VALUE = 22\n")
    with cov.clean_export(root, "run3", declared, leg=_legs(legs)) as export:
        assert (export / "t" / "peer_mod.py").read_text() == "VALUE = 22\n"
        assert (export / READER).stat().st_mtime_ns == untouched
    assert dict(legs)["checkout"] == 2 + 2


def test_a_mirror_that_cannot_advance_is_rebuilt_once_and_the_verify_still_runs(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "ok\n\n")
    clones = _clone_dests(monkeypatch)
    assert cov.verify(root, "run1", base, [READER]).verdict == "green"
    cov._state_write(cov.mirror_root(root), "0" * 40)

    assert cov.verify(root, "run2", head, [READER, _SECOND]).verdict == "green"

    assert len(clones) == 2


def test_a_mirror_that_stays_unusable_after_one_rebuild_fails_naming_the_cause(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "ok\n\n")
    assert cov.verify(root, "run1", base, [READER]).verdict == "green"
    clones = _clone_dests(monkeypatch)
    real = cov._run

    def broken(argv, cwd, timeout, **kw):
        if argv[1] in ("diff-tree", "read-tree", "ls-tree", "update-index", "checkout-index"):
            return subprocess.CompletedProcess(argv, 128, "", "fatal: index is corrupt")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", broken)
    out = cov.verify(root, "run2", head, [READER, _SECOND])

    assert out.verdict == "inconclusive" and "index is corrupt" in out.detail, out
    assert len(clones) == 1


def test_an_interrupted_advance_leaves_the_mirror_marked_and_the_next_verify_rebuilds_it(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "ok\n\n")
    assert cov.verify(root, "run1", base, [READER]).verdict == "green"
    real = cov._run

    def timeout_on_update_index(argv, cwd, timeout, **kw):
        if argv[1:2] == ["update-index"]:
            raise subprocess.TimeoutExpired(argv, timeout)
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", timeout_on_update_index)
    assert cov.verify(root, "run2", head, [READER, _SECOND]).verdict == "inconclusive"
    monkeypatch.setattr(cov, "_run", real)
    clones = _clone_dests(monkeypatch)

    assert cov.verify(root, "run3", head, [READER, _SECOND]).verdict == "green"

    assert len(clones) == 1


@pytest.mark.deliberate_wall_clock(reason="failing inside the lock-wait deadline on a busy mirror is the behaviour under test")
def test_a_busy_mirror_fails_the_verify_naming_the_lock_and_never_runs_unlocked(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.3)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.05)
    ran = []
    real = cov._run
    monkeypatch.setattr(cov, "_run", lambda *a, **k: ran.append(a) or real(*a, **k))

    with _thread_slot(root, "peer"):
        started = time.monotonic()
        out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "inconclusive" and "busy" in out.detail and "slot" in out.detail, out
    assert time.monotonic() - started < 5
    assert not ran


def test_a_verify_beside_a_leg_process_holding_a_slot_takes_another_slot_and_does_not_halt_busy(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_mirror_slot_pool import _leg

    root, head = _repo(tmp_path)
    cwds: list = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            cwds.append(Path(cwd))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    with _leg(root, tmp_path) as (_proc, held):
        started = time.monotonic()
        out = cov.verify(root, "run-b", head, [READER])
        elapsed = time.monotonic() - started

    assert out.verdict == "green", out
    assert "busy" not in out.detail
    assert cwds and all(held not in (c, *c.parents) for c in cwds) and elapsed < cov.TEST_TIMEOUT_S


def test_slot_zero_is_the_original_mirror_path_and_other_slots_are_siblings(tmp_path):
    root, _head = _repo(tmp_path)

    assert cov.mirror_root(root) == cov.mirror_root(root, 0)
    others = {cov.mirror_root(root, n) for n in range(1, cov.MIRROR_SLOTS)}
    assert len(others) == cov.MIRROR_SLOTS - 1 and cov.mirror_root(root) not in others
    assert all(p.parent == cov.mirror_root(root).parent for p in others)


def test_a_full_pool_is_waited_on_and_a_slot_freed_mid_wait_is_taken_by_the_default_verify(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_mirror_slot_pool import _leg

    root, head = _repo(tmp_path)
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 2)
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 30.0)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.01)
    holds = contextlib.ExitStack()
    _p0, first = holds.enter_context(_leg(root, tmp_path, slots=2))
    _p1, second = holds.enter_context(_leg(root, tmp_path, slots=2))
    assert first != second
    sleeps = []
    real_sleep = time.sleep

    def freeing_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            holds.close()
        real_sleep(0)

    monkeypatch.setattr(cov.time, "sleep", freeing_sleep)
    try:
        out = cov.verify(root, "run1", head, [READER])
    finally:
        holds.close()

    assert len(sleeps) >= 2
    assert "busy" not in out.detail and out.verdict != "inconclusive", out


@pytest.mark.deliberate_wall_clock(reason="a free slot taken with no wait and a full pool refused inside the wait deadline are the behaviour under test")
def test_taking_a_free_slot_never_waits_and_a_pool_still_full_after_the_wait_is_a_typed_busy_error(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_mirror_slot_pool import _leg

    root, _head = _repo(tmp_path)
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.3)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.05)

    with _leg(root, tmp_path, slots=2) as (_p0, slot_zero):
        started = time.monotonic()
        with _leg(root, tmp_path, slots=2) as (_p1, slot_one):
            assert slot_one != slot_zero
            assert time.monotonic() - started < 30
            monkeypatch.setattr(cov, "MIRROR_SLOTS", 2)
            started = time.monotonic()
            with pytest.raises(cov.ExportError, match="busy"):
                with cov._mirror_lock(root, "peer-2"):
                    pass
            assert time.monotonic() - started < 5


def test_reset_mirror_drops_every_slot(tmp_path):
    root, head = _repo(tmp_path)
    for n in range(2):
        mroot = cov.mirror_root(root, n)
        mroot.mkdir(parents=True)
        (mroot / "state.json").write_text("{}", encoding="utf-8")

    cov.reset_mirror(root)

    assert not any(cov.mirror_root(root, n).exists() for n in range(cov.MIRROR_SLOTS))


def test_verify_holds_the_mirror_lock_across_pytest_and_the_base_rerun(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n")
    depth = {"now": 0, "pytest_and_base": []}
    real_lock = cov._mirror_lock

    @__import__("contextlib").contextmanager
    def counted(*a, **k):
        with real_lock(*a, **k) as m:
            depth["now"] += 1
            try:
                yield m
            finally:
                depth["now"] -= 1

    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            depth["pytest_and_base"].append(depth["now"])
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_mirror_lock", counted)
    monkeypatch.setattr(cov, "_run", spy)

    assert cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base).verdict == "pre_existing"

    assert depth["pytest_and_base"] == [1, 1] and depth["now"] == 0


def _record(root, run, head, paths):
    record = cov.measured_rev_record_path(root, run)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"sha": head, "base_sha": head, "paths": paths}), encoding="utf-8")


def test_export_run_runs_the_command_in_the_mirror_under_its_lock_and_passes_its_status_through(tmp_path, monkeypatch, capsys):
    root, head = _peer_import_repo(tmp_path)
    _record(root, "run1", head, [_RUN_MOD_TEST])
    held = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            slots = cov.MIRROR_SLOTS
            monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
            monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.0)
            with pytest.raises(cov.ExportError, match="busy"):
                with _thread_slot(root):
                    pass
            monkeypatch.setattr(cov, "MIRROR_SLOTS", slots)
            held.append(Path(cwd))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", _RUN_MOD_TEST]

    code = cov.main(["--export-run", "--run-id", "run1", "--repo-root", str(root), "--", *cmd])

    out = capsys.readouterr().out
    assert held == [cov.mirror_root(root) / root.name]
    assert code == 0, out
    assert (cov.mirror_root(root) / root.name / "t" / "peer_mod.py").is_file()


def test_export_run_is_green_when_the_declared_paths_carry_what_the_command_needs(tmp_path, capsys):
    root, head = _peer_import_repo(tmp_path)
    _record(root, "run1", head, [_RUN_MOD_TEST, "t/peer_mod.py"])
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", _RUN_MOD_TEST]

    assert cov.main(["--export-run", "--run-id", "run1", "--repo-root", str(root), "--", *cmd]) == 0


def test_export_run_without_a_command_a_record_or_a_good_path_exits_nonzero(tmp_path, capsys):
    root, head = _repo(tmp_path)

    with pytest.raises(SystemExit):
        cov.main(["--export-run", "--run-id", "run1", "--repo-root", str(root)])
    with pytest.raises(SystemExit):
        cov.main(["--run-id", "run1", "--repo-root", str(root), "--", "echo"])
    assert cov.main(["--export-run", "--run-id", "run1", "--repo-root", str(root), "--", "echo"]) == 2

    _record(root, "run2", head, ["/abs/path.py"])
    assert cov.main(["--export-run", "--run-id", "run2", "--repo-root", str(root), "--", sys.executable, "-c", "pass"]) == 2
    assert "clean export failed" in capsys.readouterr().err


def test_export_only_is_retired(tmp_path):
    root, head = _repo(tmp_path)
    _record(root, "run1", head, [READER])

    with pytest.raises(SystemExit):
        cov.main(["--export-only", "--run-id", "run1", "--repo-root", str(root)])


_PEER_IMPORT_COMMIT_TEST = "t/test_run_imports_peer.py"


def test_a_run_that_imports_an_uncommitted_peer_module_is_red_in_verify(tmp_path):
    """The candidate commit carries the run's test; the module it imports exists only in the shared worktree."""
    root, base = _repo(tmp_path)
    _write(root, _PEER_IMPORT_COMMIT_TEST, "import peer_mod\n\n\ndef test_uses_peer():\n    assert peer_mod.VALUE == 1\n")
    _git(root, "add", _PEER_IMPORT_COMMIT_TEST)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "run")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, "t/peer_mod.py", "VALUE = 1\n")
    assert _pytest_in(root, root, _PEER_IMPORT_COMMIT_TEST) == 0

    out = cov.verify(root, "run1", head, [_PEER_IMPORT_COMMIT_TEST], base_sha=base)

    assert out.red and "collection failed" in out.detail and "peer_mod" in out.detail, out


def test_a_collection_error_is_red_naming_it_and_a_non_collection_exit_two_is_not():
    boom = "ERROR collecting t/test_x.py\nModuleNotFoundError: No module named 'peer_mod'\n1 error in 0.1s\n"
    assert cov.collection_error(2, boom)
    assert cov.collection_error(2, "Interrupted: 1 error during collection\n")
    assert not cov.collection_error(2, "KeyboardInterrupt\n")
    assert not cov.collection_error(1, boom)


_PROBE_MOD = "coordinator_core/__init__.py"
_PROBE_TEST = "t/test_probe_import.py"


def test_import_coordinator_core_resolves_to_the_mirror_never_the_callers_repo(tmp_path, monkeypatch):
    root, _head = _repo(tmp_path)
    _write(root, _PROBE_MOD, "WHERE = 'mirror'\n")
    _write(
        root, _PROBE_TEST,
        "import pathlib\nimport coordinator_core\n\n\ndef test_resolves_inside_the_export():\n"
        "    here = pathlib.Path(__file__).resolve().parents[1]\n"
        "    assert pathlib.Path(coordinator_core.__file__).resolve().is_relative_to(here)\n"
        "    assert coordinator_core.WHERE == 'mirror'\n",
    )
    _git(root, "add", _PROBE_MOD, _PROBE_TEST)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "probe")
    head = _git(root, "rev-parse", "HEAD").strip()
    decoy = tmp_path / "decoy"
    _write(decoy, "coordinator_core/__init__.py", "WHERE = 'caller'\n")
    monkeypatch.setenv("PYTHONPATH", str(decoy))
    monkeypatch.setenv("PYTHONSAFEPATH", "1")

    out = cov.verify(root, "run1", head, [_PROBE_TEST])

    assert out.verdict == "green", out
    assert cov._mirror_env({"PYTHONPATH": "caller"}, Path("mirror"))["PYTHONPATH"] == "mirror"


_HELPER = "t/helper_mod.py"
_IMPORTER = "t/test_uses_helper.py"
_UNRELATED = "t/test_unrelated_slow.py"


def _importer_repo(tmp_path):
    root, _base = _repo(tmp_path)
    _write(root, _HELPER, "VALUE = 1\n")
    _write(root, _IMPORTER, "import helper_mod\n\n\ndef test_helper():\n    assert helper_mod.VALUE == 1\n")
    _write(root, _UNRELATED, "def test_unrelated():\n    assert True\n")
    _git(root, "add", _HELPER, _IMPORTER, _UNRELATED)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "helper")
    return root, _git(root, "rev-parse", "HEAD").strip()


def _pytest_targets(monkeypatch):
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            seen.append(argv[argv.index("--basetemp") + 2:])
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    return seen


def test_the_pytest_set_is_the_touched_tests_plus_the_test_files_that_import_a_touched_module(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _pytest_targets(monkeypatch)

    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    assert out.verdict == "green", out
    assert seen == [[READER], [_IMPORTER]]


def _timing_out(monkeypatch, *, on):
    """Raise TimeoutExpired from every pytest `_run` whose targets contain `on`; others run for real."""
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv and on in argv[argv.index("--basetemp") + 2:]:
            raise subprocess.TimeoutExpired(argv, timeout)
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)


def test_an_importer_shard_timeout_with_green_seeds_is_green_with_a_note(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    _timing_out(monkeypatch, on=_IMPORTER)

    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    assert out.verdict == "green" and not out.timed_out, out
    assert "importer shard timed out: 1 file(s) unverified" in out.detail, out.detail


def test_an_importer_shard_stall_with_green_seeds_is_green_with_a_note_naming_the_stall(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv and _IMPORTER in argv:
            raise cov.PytestStalled(argv, kw["stall_s"], 9, "2 test result(s) reported")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    assert out.verdict == "green" and not out.timed_out, out
    assert "importer shard stalled: 1 file(s) unverified" in out.detail and "2 test result(s) reported" in out.detail, out.detail


def test_an_importer_shard_that_stalls_once_is_re_run_and_its_pass_leaves_no_note(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    real = cov._run
    windows = []

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv and _IMPORTER in argv:
            windows.append(kw["stall_s"])
            if len(windows) == 1:
                raise cov.PytestStalled(argv, kw["stall_s"], 9, "2 test result(s) reported")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    assert out.verdict == "green" and not out.timed_out, out
    assert len(windows) == 2 and windows[1] >= cov.PYTEST_STALL_S, windows
    assert "importer shard" not in out.detail, out.detail


def test_an_importer_shard_that_stalls_twice_is_a_note_naming_both_attempts(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    real = cov._run
    calls = []

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv and _IMPORTER in argv:
            calls.append(kw["stall_s"])
            raise cov.PytestStalled(argv, kw["stall_s"], 9, f"{len(calls)} test result(s) reported")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    assert out.verdict == "green" and not out.timed_out, out
    assert len(calls) == 2, calls
    assert "importer shard stalled: 1 file(s) unverified" in out.detail, out.detail
    assert "attempt 1" in out.detail and "attempt 2" in out.detail, out.detail


def test_every_pytest_run_is_watched_for_a_stall_and_has_no_total_wall(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            seen.append((timeout, kw.get("stall_s")))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    assert cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER]).verdict == "green"

    assert seen == [(None, cov.PYTEST_STALL_S)] * 2, seen


_SLOW_SRC = "import time\n" + "".join(f"\n\ndef test_{n}():\n    time.sleep(1.2)\n" for n in "abcdefghij")
_SLOW = "t/test_slow_but_reporting.py"
_HANG = "t/test_reports_then_hangs.py"


def _commit_files(root, files):
    for rel, src in files.items():
        _write(root, rel, src)
    _git(root, "add", *files)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seeds")
    return _git(root, "rev-parse", "HEAD").strip()


def test_a_slow_but_progressing_verify_runs_past_the_stall_interval_and_reaches_a_verdict(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    head = _commit_files(root, {_SLOW: _SLOW_SRC})
    stall = 10
    monkeypatch.setattr(cov, "PYTEST_STALL_S", stall)

    started = time.monotonic()
    out = cov.verify(root, "run1", head, [_SLOW])
    took = time.monotonic() - started

    assert out.verdict == "green" and not out.timed_out, out
    assert took > stall, f"the run must outlast the stall interval to show progress, not silence, is what is watched: {took}s"


def test_pre_output_silence_is_judged_by_the_startup_window_not_the_stall_window(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 30)
    late = [sys.executable, "-c", "import time; time.sleep(2); print('.', flush=True)"]
    assert cov._run(late, tmp_path, None, stall_s=0.5).returncode == 0

    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 1)
    silent = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(cov.PytestStalled, match="no output for 1s"):
        cov._run(silent, tmp_path, None, stall_s=0.5)


def test_a_stalled_verify_is_inconclusive_timed_out_and_names_the_last_progress_point(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    head = _commit_files(
        root, {_HANG: "import time\n\n\ndef test_first():\n    assert True\n\n\ndef test_hangs():\n    time.sleep(600)\n"},
    )
    monkeypatch.setattr(cov, "PYTEST_STALL_S", 45)
    monkeypatch.setattr(cov, "STALL_RETRY_SCALE_MIN", 1.0)
    monkeypatch.setattr(cov, "STALL_RETRY_SCALE_MAX", 1.0)

    import io
    import threading

    from coordinator_core.diagnostics import contained_run

    real_spawn = contained_run.spawn_in_capped_job

    class _HungPytest:
        """A pytest that printed one dot and then goes silent; `wait` returns only after the dot was drained."""

        def __init__(self):
            self.drained = threading.Event()
            self.returncode = -9
            first = io.BytesIO(b".\n")

            class _Out:
                def read1(_self, n):
                    data = first.read(n)
                    if not data:
                        self.drained.set()
                    return data

            self.stdout, self.stderr = _Out(), io.BytesIO()

        def wait(self, timeout=None):
            if timeout is None:
                return self.returncode
            self.drained.wait(5)
            raise subprocess.TimeoutExpired("pytest", timeout)

    def spawn(argv, **kw):
        if "pytest" in argv:
            return _HungPytest(), lambda: None
        return real_spawn(argv, **kw)

    ticks = iter(range(0, 10**6, 1000))
    monkeypatch.setattr(contained_run, "spawn_in_capped_job", spawn)
    monkeypatch.setattr(cov, "_now", lambda: next(ticks))

    out = cov.verify(root, "run1", head, [_HANG])

    assert out.verdict == "inconclusive" and out.timed_out is True, out
    assert "stalled" in out.detail and "no output for 45s" in out.detail, out.detail
    assert "attempt 1" in out.detail and "attempt 2" in out.detail, out.detail
    assert "1 test result(s) reported" in out.detail and "last output line" in out.detail, out.detail


def test_a_seeds_stall_is_re_run_once_under_a_window_no_shorter_than_the_stall_interval_then_green(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    real = cov._run
    windows = []

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv and _IMPORTER not in argv:
            windows.append(kw["stall_s"])
            if len(windows) == 1:
                raise cov.PytestStalled(argv, kw["stall_s"], 9, "3 test result(s) reported")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "green" and not out.timed_out, out
    assert len(windows) == 2 and windows[0] == cov.PYTEST_STALL_S and windows[1] >= cov.PYTEST_STALL_S, windows


def test_a_seeds_stall_twice_is_inconclusive_timed_out_naming_both_attempts_after_exactly_one_retry(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    calls = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" not in argv:
            return real(argv, cwd, timeout, **kw)
        calls.append(kw["stall_s"])
        raise cov.PytestStalled(argv, kw["stall_s"], 9, f"{len(calls)} test result(s) reported")

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "inconclusive" and out.timed_out is True, out
    assert len(calls) == 2, calls
    assert "attempt 1" in out.detail and "attempt 2" in out.detail, out.detail
    assert "1 test result(s) reported" in out.detail and "2 test result(s) reported" in out.detail, out.detail


def test_the_retry_window_is_load_scaled_never_below_the_stall_interval_and_portable_without_getloadavg(monkeypatch):
    monkeypatch.setattr(cov.os, "cpu_count", lambda: 4, raising=False)
    monkeypatch.delattr(cov.os, "getloadavg", raising=False)
    assert cov.stall_retry_window() == cov.PYTEST_STALL_S * cov.STALL_RETRY_SCALE_MIN

    monkeypatch.setattr(cov.os, "getloadavg", lambda: (16.0, 0, 0), raising=False)
    assert cov.stall_retry_window() == cov.PYTEST_STALL_S * 4.0
    monkeypatch.setattr(cov.os, "getloadavg", lambda: (400.0, 0, 0), raising=False)
    assert cov.stall_retry_window() == cov.PYTEST_STALL_S * cov.STALL_RETRY_SCALE_MAX


def test_a_red_importer_shard_is_red_and_a_seeds_timeout_is_inconclusive_with_timed_out(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    _write(root, _IMPORTER, "import helper_mod\n\n\ndef test_helper():\n    assert helper_mod.VALUE == 2\n")
    _git(root, "add", _IMPORTER)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "red importer")
    red_head = _git(root, "rev-parse", "HEAD").strip()

    red = cov.verify(root, "run1", red_head, [READER], touched=[_HELPER, READER])
    assert red.verdict == "red" and not red.timed_out and "test_helper" in red.detail, red

    _timing_out(monkeypatch, on=READER)
    slow = cov.verify(root, "run2", red_head, [READER], touched=[_HELPER, READER])
    assert slow.verdict == "inconclusive" and slow.timed_out, slow


def test_a_non_timeout_inconclusive_keeps_timed_out_false(tmp_path):
    root, head = _repo(tmp_path)

    out = cov.verify(root, "run1", head, [])

    assert out.verdict == "inconclusive" and out.timed_out is False


def test_timed_out_round_trips_through_write_verdict_and_check_verdict(tmp_path):
    root, head = _repo(tmp_path)
    measured = {"sha": head, "base_sha": head, "blobs": {}}
    cov.write_verdict(root, "run1", measured, cov.OverlayVerdict("inconclusive", "slow", (READER,), timed_out=True))
    assert cov.check_verdict(root, "run1", measured).timed_out is True

    cov.write_verdict(root, "run1", measured, cov.OverlayVerdict("inconclusive", "setup", (READER,)))
    back = cov.check_verdict(root, "run1", measured)
    assert back.verdict == "inconclusive" and back.timed_out is False
    assert cov.name_peer_owners(cov.OverlayVerdict("inconclusive", "x", (), True), {"peer_hunks": {"a": {"split": True}}}).timed_out


def test_the_pytest_rootdir_is_the_symlink_resolved_mirror(tmp_path):
    (tmp_path / "coordinator_core").mkdir()
    real = tmp_path / "real" / "repo"
    real.mkdir(parents=True)
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path / "real", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    argv = cov._pytest_argv(tmp_path, link / "repo", tmp_path / "bt", [READER])

    assert argv[argv.index("--rootdir") + 1] == str(real.resolve())


def test_a_red_verdict_names_the_failing_node_ids_file_qualified_and_green_names_none(tmp_path):
    root, head = _repo(tmp_path, data="bad\n")
    measured = {"sha": head, "base_sha": head, "blobs": {}}

    red = cov.verify(root, "run1", head, [READER])
    path = cov.write_verdict(root, "run1", measured, red)

    assert red.verdict == "red" and red.failing == (f"{READER}::test_reads_data",)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["failing_ids"] == [f"{READER}::test_reads_data"]
    assert cov.check_verdict(root, "run1", measured).failing == red.failing

    _write(root, "t/data.txt", "ok\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fix")
    green = cov.verify(root, "run2", _git(root, "rev-parse", "HEAD").strip(), [READER])
    path = cov.write_verdict(root, "run2", measured, green)

    assert green.verdict == "green" and json.loads(path.read_text(encoding="utf-8"))["failing_ids"] == []


def test_no_touched_module_means_the_seeds_alone_and_a_runaway_importer_set_is_capped(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _pytest_targets(monkeypatch)
    assert cov.verify(root, "run1", head, [READER]).verdict == "green"
    assert seen == [[READER]]

    monkeypatch.setattr(cov, "IMPORTER_CAP", 1)
    for n in range(3):
        _write(root, f"t/test_more_{n}.py", "import helper_mod\n\n\ndef test_m():\n    assert helper_mod.VALUE == 1\n")
    _git(root, "add", *[f"t/test_more_{n}.py" for n in range(3)])
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "more")
    head = _git(root, "rev-parse", "HEAD").strip()
    seen.clear()

    out = cov.verify(root, "run2", head, [READER], touched=[_HELPER])

    assert [len(s) for s in seen] == [1, 1] and "importer cap 1" in out.detail, (seen, out)


def test_verify_timeout_detail_names_the_timeout_and_its_budget(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, "7")

    def slow(argv, cwd, timeout, **kw):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cov, "_run", slow)
    out = cov.verify(root, "run1", head, [READER])

    assert out.verdict == "inconclusive" and "timed out after 7" in out.detail, out.detail


def test_the_base_rerun_moves_the_mirror_by_index_info_never_a_second_full_checkout(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n")
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        seen.append(argv[1:])
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    out = cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base)

    assert out.verdict == "pre_existing", out
    assert not [a for a in seen if a[:1] == ["checkout"] or "--detach" in a]
    assert any(a[:1] == ["diff-tree"] and base in a and head in a for a in seen)
    assert any(a[:1] == ["update-index"] and "--force-remove" in a for a in seen)
    assert not [a for a in seen if a[:1] == ["read-tree"] and len(a) > 4]


def test_a_path_the_candidate_added_is_absent_when_the_base_is_rerun_and_the_mirror_still_advances(tmp_path):
    """READER passes at base only if the candidate-added `extra.txt` is gone; the next verify starts from base."""
    root, base = _repo(tmp_path, data="broken\n")
    _write(root, "t/extra.txt", "x\n")
    _git(root, "add", "t/extra.txt")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "candidate")
    head = _git(root, "rev-parse", "HEAD").strip()
    dest = cov.mirror_root(root) / root.name

    assert cov.verify(root, "run1", head, [READER], base_sha=base).verdict == "pre_existing"
    assert not (dest / "t" / "extra.txt").exists() and (dest / "t" / "data.txt").read_text() == "broken\n"

    assert cov.verify(root, "run2", head, [READER]).verdict == "red"
    assert (dest / "t" / "extra.txt").exists()


def test_repo_module_names_falls_back_to_a_walk_when_git_raises(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("", encoding="utf-8")

    def boom(*a, **k):
        raise OSError("no git")

    monkeypatch.setattr(cov, "run_git", boom)
    names = cov._repo_module_names(tmp_path)
    assert {"pkg", "mod"} <= names
    assert "absent_mod" not in names


_TWO_TESTS = "def test_a():\n    assert True\n\n\ndef test_b():\n    assert False\n"
_TWO_TESTS_A_EDITED = "def test_a():\n    assert 1 == 1\n\n\ndef test_b():\n    assert False\n"


def _commit_all(root, msg):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD").strip()


def _argv_spy(monkeypatch):
    seen = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            seen.append(list(argv))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)
    return seen


def test_the_verify_argv_deselects_the_four_slow_tiers_before_the_targets(tmp_path):
    (tmp_path / "coordinator_core").mkdir()
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    cadence\n    complete\n    pending_fix\n    designed_red\n", encoding="utf-8")
    argv = cov._pytest_argv(tmp_path, tmp_path, tmp_path / "bt", [READER])

    expr = argv[argv.index("-m", 3) + 1]
    assert expr == "not cadence and not complete and not pending_fix and not designed_red"
    assert argv.index("-m", 3) < argv.index("--basetemp")
    assert argv[argv.index("--basetemp") + 2:] == [READER]


def _n_values(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-n"]


def test_the_verify_argv_over_many_targets_pins_zero_workers_when_xdist_is_importable(tmp_path, monkeypatch):
    (tmp_path / "coordinator_core").mkdir()
    monkeypatch.setattr(cov.os, "cpu_count", lambda: 64)
    targets = [f"t/test_{i}.py" for i in range(50)]
    monkeypatch.setattr(cov.importlib.util, "find_spec", lambda name: object())
    argv = cov._pytest_argv(tmp_path, tmp_path, tmp_path / "bt", targets)

    assert _n_values(argv) == ["0"] and argv.index("-n") < argv.index("--rootdir")
    assert not any(a.startswith("-n") and a != "-n" for a in argv) and "no:xdist" not in argv
    assert argv[argv.index("--basetemp") + 2:] == targets


def test_the_verify_argv_carries_no_worker_flag_when_xdist_is_absent(tmp_path, monkeypatch):
    (tmp_path / "coordinator_core").mkdir()
    monkeypatch.setattr(cov.importlib.util, "find_spec", lambda name: None)
    argv = cov._pytest_argv(tmp_path, tmp_path, tmp_path / "bt", [READER, _SECOND])

    assert _n_values(argv) == [] and "no:xdist" not in argv


def test_verify_at_default_arguments_runs_serially_and_asks_no_grant(tmp_path, monkeypatch):
    root, _head = _repo(tmp_path)
    _write(root, "t/test_one.py", "def test_a():\n    assert True\n")
    _write(root, "t/test_two.py", "def test_b():\n    assert True\n")
    head = _commit_all(root, "two files")
    spawned = []
    real = cov._run

    def spy(argv, cwd, timeout, **kw):
        spawned.append(list(argv))
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", spy)

    out = cov.verify(root, "run1", head, ["t/test_one.py", "t/test_two.py"])

    assert out.verdict == "green", out
    pytest_argvs = [a for a in spawned if "pytest" in a]
    assert pytest_argvs and all(all(int(v) == 0 for v in _n_values(a)) for a in pytest_argvs)
    assert not any("admit" in " ".join(a) or "lease" in " ".join(a) or "grant" in " ".join(a) for a in spawned)


def test_the_worker_fan_out_helpers_are_gone():
    assert not hasattr(cov, "xdist_workers") and not hasattr(cov, "XDIST_MAX_WORKERS")


def test_a_changed_test_selects_only_that_test_and_any_code_outside_a_test_keeps_the_file_whole():
    src = "import os\n\n\ndef helper():\n    return 1\n\n\ndef test_a():\n    assert helper()\n\n\ndef test_b():\n    assert True\n"
    assert cov._changed_test_ids("t/x.py", src, [(9, 1)]) == ["t/x.py::test_a"]
    assert cov._changed_test_ids("t/x.py", src, [(9, 1), (13, 1)]) == ["t/x.py::test_a", "t/x.py::test_b"]
    assert cov._changed_test_ids("t/x.py", src, [(5, 1)]) is None  # a helper
    assert cov._changed_test_ids("t/x.py", src, [(1, 1)]) is None  # an import
    assert cov._changed_test_ids("t/x.py", src, [(9, 0)]) is None  # a pure deletion
    assert cov._changed_test_ids("t/x.py", src, [(6, 1)]) == []  # a blank line is inert
    cls = "class TestK:\n    def test_m(self):\n        pass\n\n    def test_n(self):\n        pass\n"
    assert cov._changed_test_ids("t/k.py", cls, [(6, 1)]) == ["t/k.py::TestK::test_n"]


def test_verify_runs_only_the_touched_tests_of_a_touched_file_not_the_whole_file(tmp_path, monkeypatch):
    root, _head = _repo(tmp_path)
    _write(root, "t/test_pair.py", _TWO_TESTS)
    base = _commit_all(root, "pair")
    _write(root, "t/test_pair.py", _TWO_TESTS_A_EDITED)
    head = _commit_all(root, "edit a")
    seen = _argv_spy(monkeypatch)

    out = cov.verify(root, "run1", head, ["t/test_pair.py"], base_sha=base, touched=["t/test_pair.py"])

    assert out.verdict == "green", out
    assert [a[a.index("--basetemp") + 2:] for a in seen] == [["t/test_pair.py::test_a"]]
    assert cov.verify(root, "run2", head, ["t/test_pair.py"], touched=["t/test_pair.py"]).verdict == "red"


def test_verify_skips_a_slow_tier_test_beside_a_fast_one_but_runs_a_land_of_only_such_tests(tmp_path):
    root, _head = _repo(tmp_path)
    _write(root, "pytest.ini", "[pytest]\nmarkers =\n    cadence\n    complete\n    pending_fix\n    designed_red\n")
    _write(root, "t/test_tiers.py", "import pytest\n\n\n@pytest.mark.cadence\ndef test_slow():\n    assert False\n")
    head = _commit_all(root, "cadence only")
    out = cov.verify(root, "run1", head, ["t/test_tiers.py"])
    assert out.verdict == "red" and "excluded tier" in out.detail and out.failing == ("t/test_tiers.py::test_slow",), out
    assert len(out.argv) == 2 and "-m ''" in out.argv[1] and "--rootdir" in out.argv[1] and "not cadence" in out.argv[0], out.argv
    for tier in cov.TIER_EXCLUDED:
        _write(root, "t/test_tiers.py", f"import pytest\n\n\n@pytest.mark.{tier}\ndef test_slow():\n    assert False\n\n\ndef test_fast():\n    assert True\n")
        head = _commit_all(root, tier)
        assert cov.verify(root, f"run-{tier}", head, ["t/test_tiers.py"]).verdict == "green", tier


_SLOW_ONLY = "import pytest\n\npytestmark = [pytest.mark.slow, pytest.mark.cadence]\n\n\ndef test_slow_passes():\n    assert True\n"


def test_a_slow_marked_scoped_file_under_an_addopts_marker_filter_runs_and_reports_pass(tmp_path):
    root, _head = _repo(tmp_path)
    _write(root, "pytest.ini", "[pytest]\nmarkers =\n    slow\n    cadence\naddopts = -m 'not slow'\n")
    _write(root, "t/test_slow_only.py", _SLOW_ONLY)
    head = _commit_all(root, "slow only")

    out = cov.verify(root, "run1", head, ["t/test_slow_only.py"])

    assert out.verdict == "green" and "1 passed" in out.detail, out
    assert "excluded tier" in out.detail and "0 selected" not in out.detail, out


def test_a_plan_row_marker_replaces_the_override_and_the_rerun_outcome_is_the_verdict(tmp_path):
    root, _head = _repo(tmp_path)
    _write(root, "pytest.ini", "[pytest]\nmarkers =\n    cadence\n")
    _write(root, "t/test_slow_only.py", "import pytest\n\npytestmark = pytest.mark.cadence\n\n\ndef test_bad():\n    assert False\n")
    head = _commit_all(root, "cadence failing")

    out = cov.verify(root, "run1", head, ["t/test_slow_only.py"], marker="cadence")

    assert out.verdict == "red" and out.failing == ("t/test_slow_only.py::test_bad",), out
    assert out.argv[-1].count("-m cadence") == 1, out.argv
    wrong = cov.verify(root, "run2", head, ["t/test_slow_only.py"], marker="not cadence")
    assert wrong.verdict == "inconclusive" and wrong.cause == "zero_tests", wrong


def test_verify_runs_two_or_more_targets_serially_and_still_reports_the_red(tmp_path, monkeypatch):
    monkeypatch.setattr(cov.os, "cpu_count", lambda: 16)
    root, base, head = _two_commits(tmp_path, "ok\n", "broken\n")
    seen = _argv_spy(monkeypatch)

    out = cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base)

    assert out.verdict == "red" and out.failing == (f"{READER}::test_reads_data",), out
    assert all(v == "0" for a in seen for v in _n_values(a))


_WINERR5 = (
    "==== ERRORS ====\n____ ERROR at setup of test_x ____\n\n    def tmp(tmp_path):\n"
    "E       PermissionError: [WinError 5] Access is denied: 'pytest-of-u'\n\nt/test_reader.py:3: PermissionError\n"
    "==== short test summary info ====\nERROR t/test_reader.py::test_x - PermissionError: [WinError 5] Access is denied\n"
    "==== 248 errors in 7.78s ====\n"
)


def test_an_all_setup_error_zero_test_run_is_red_typed_test_infra_failure_with_the_first_error_and_argv(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    _fake_pytest(monkeypatch, 1, _WINERR5)
    out = cov.verify(root, "run1", head, [READER])
    assert out.verdict == "red" and out.cause == cov.ZERO_RUN_TEST_INFRA == "test_infra_failure"
    assert "WinError 5" in out.detail
    assert out.argv and "--basetemp" in out.argv[0]
    measured = {"blobs": {}, "base_sha": "a" * 40, "sha": "b" * 40}
    cov.write_verdict(root, "run1", measured, out)
    back = cov.check_verdict(root, "run1", measured)
    assert back.cause == "test_infra_failure" and back.argv == out.argv


@pytest.mark.parametrize(
    "text",
    [
        "ERROR t/test_x.py::test_a - boom\n1 passed, 1 error in 0.1s\n",
        "____ ERROR collecting t/test_x.py ____\nE   ImportError: x\nERROR t/test_x.py\n1 error in 0.1s\n",
        "F  [100%]\nFAILED t/test_x.py::test_a\n1 failed in 0.1s\n",
    ],
)
def test_infra_setup_error_refuses_runs_that_completed_a_test_or_failed_collection(text):
    assert cov.infra_setup_error(text) == ""


def test_infra_setup_error_falls_back_to_the_short_summary_line_when_no_traceback_printed():
    text = "ERROR t/test_x.py::test_a - OSError: no space\n248 errors in 7.78s\n"
    assert "OSError: no space" in cov.infra_setup_error(text)


def _own_delta_repo(tmp_path, monkeypatch, declared):
    from coordinator_core.ops.dispatch_emit import review_edits

    root, _head = _repo(tmp_path)
    record = cov.measured_rev_record_path(root, "runPrints")
    record.parent.mkdir(parents=True)
    record.with_name("manifest.json").write_text(json.dumps({"review_declared_paths": declared}), encoding="utf-8")
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    return root


def test_own_delta_carries_an_untracked_module_the_run_printed_but_never_declared(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    root = _own_delta_repo(tmp_path, monkeypatch, ["t/test_new.py"])
    _write(root, "t/test_new.py", "def test_x():\n    pass\n")
    _write(root, "t/newmod.py", "X = 1\n")
    _write(root, "t/peer_only.py", "Y = 1\n")
    run_write_prints.record(root, "runPrints", ["t/newmod.py"])

    paths, _overrides = cov.own_delta(root, "runPrints", ["t/test_new.py"])

    assert "t/newmod.py" in paths
    assert "t/peer_only.py" not in paths


def test_own_delta_drops_a_printed_scratch_path(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    root = _own_delta_repo(tmp_path, monkeypatch, ["t/test_new.py"])
    _write(root, "scratch/arm/probe.py", "Z = 1\n")
    run_write_prints.record(root, "runPrints", ["scratch/arm/probe.py"])

    paths, _overrides = cov.own_delta(root, "runPrints", ["t/test_new.py"])

    assert "scratch/arm/probe.py" not in paths


def _foreign_symbol_result():
    from coordinator_core.ops import test_leg_run as tlr

    return {tlr._MISSING_KEY: ("decode_literal", "pkg.lit"), "tests_run": 0}


def test_foreign_dependency_names_an_untracked_module_outside_the_run_own_set(tmp_path):
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

    root, _head = _repo(tmp_path)
    _write(root, "pkg/lit.py", "def decode_literal():\n    return 1\n")
    result = _foreign_symbol_result()

    tlr._name_foreign_dependency(result, root, ())

    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_FOREIGN_DEPENDENCY
    assert result[tlr.IMPORT_ERROR_KEY]["source_path"] == "pkg/lit.py"


def test_foreign_dependency_never_names_a_file_the_mirror_carries_whole(tmp_path):
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

    root, _head = _repo(tmp_path)
    _write(root, "pkg/lit.py", "def decode_literal():\n    return 1\n")
    result = _foreign_symbol_result()

    tlr._name_foreign_dependency(result, root, lambda: {"pkg/lit.py"})

    assert ltt.ZERO_RUN_CAUSE_KEY not in result


def _record_measured(root, run_id, head, base, paths):
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    record = measured_rev_record_path(root, run_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"sha": head, "base_sha": base, "paths": paths}), encoding="utf-8")


def _commit_after_warm(tmp_path, *, strip_alternates):
    root, base = _repo(tmp_path)
    _record_measured(root, "run-warm", base, base, [READER])
    assert cov.main(["--run-id", "run-warm", "--repo-root", str(root)]) == 0
    mirror = cov.mirror_root(root, 0) / root.resolve().name
    if strip_alternates:
        (mirror / ".git" / "objects" / "info" / "alternates").unlink()
    _write(root, "t/test_after_sync.py", "def test_after_sync():\n    assert True\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "after sync")
    head = _git(root, "rev-parse", "HEAD").strip()
    if strip_alternates:
        probe = subprocess.run(
            ["git", "-C", str(mirror), "cat-file", "-e", f"{head}^{{tree}}"], capture_output=True, **no_console_creationflags(),
        )
        assert probe.returncode != 0
    return root, base, head


@pytest.mark.parametrize("strip_alternates", [False, True])
def test_a_commit_made_in_the_source_after_the_mirror_sync_is_unpacked_and_tested(tmp_path, capsys, monkeypatch, strip_alternates):
    root, base, head = _commit_after_warm(tmp_path, strip_alternates=strip_alternates)
    clones = _clone_dests(monkeypatch)
    _record_measured(root, "run-new", head, base, [READER, "t/test_after_sync.py"])

    assert cov.main(["--run-id", "run-new", "--repo-root", str(root)]) == 0

    out = capsys.readouterr().out
    assert "overlay verdict: green" in out, out
    assert json.loads(cov.verdict_path(root, "run-new").read_text(encoding="utf-8"))["verdict"] == "green"
    mirror = cov.mirror_root(root, 0) / root.resolve().name
    assert _git(mirror, "cat-file", "-t", head).strip() == "commit"
    assert clones == []


def test_a_measured_commit_the_mirror_and_source_cannot_resolve_halts_typed_naming_the_sha_and_remedy(tmp_path, monkeypatch, capsys):
    root, base = _repo(tmp_path)
    ghost = "ab" * 20
    monkeypatch.setattr(cov, "_commit_sha", lambda _root, _rev: ghost)
    _record_measured(root, "run-ghost", ghost, base, [READER])

    code = cov.main(["--run-id", "run-ghost", "--repo-root", str(root)])

    verdict = json.loads(cov.verdict_path(root, "run-ghost").read_text(encoding="utf-8"))
    assert code == 2, capsys.readouterr()
    assert verdict["verdict"] == "inconclusive"
    assert ghost in verdict["detail"] and "test_infra" in verdict["detail"] and "remedy" in verdict["detail"], verdict
    assert "collected zero tests" not in verdict["detail"]


def test_verify_returns_a_non_green_typed_verdict_for_an_unresolvable_measured_commit(tmp_path, monkeypatch):
    root, _base = _repo(tmp_path)
    ghost = "cd" * 20
    monkeypatch.setattr(cov, "_commit_sha", lambda _root, _rev: ghost)

    out = cov.verify(root, "run-ghost2", ghost, [READER])

    assert out.verdict == "inconclusive", out
    assert ghost in out.detail and "test_infra" in out.detail and "remedy" in out.detail, out.detail
    assert cov._EMPTY_CAUSE.strip() not in out.detail


def test_measured_commit_fetch_timeout_uses_source_object_store(tmp_path, monkeypatch):
    root, _, head = _commit_after_warm(tmp_path, strip_alternates=True)
    mirror = cov.mirror_root(root, 0) / root.resolve().name
    run = cov._run

    def timeout_fetch(argv, *args, **kwargs):
        if argv[1] == "fetch":
            raise subprocess.TimeoutExpired(argv, args[1])
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(cov, "_run", timeout_fetch)
    cov._ensure_commit(root, mirror, head)
    assert _git(mirror, "cat-file", "-t", head).strip() == "commit"


_FOUND = [{"path": "A.py", "lines": "3-5", "run": "ask-peer"}]


def test_overlay_inseparable_detail_names_file_peer_lines_run_and_next_action():
    detail = cov.inseparable_detail(_FOUND)

    assert detail == "A.py: peer hunk lines 3-5 (run ask-peer); next action: land or release that run's hunks, then resume this run"


@pytest.mark.parametrize("verdict", [
    cov.OverlayVerdict("red", "infrastructure: x; no test ran", cause=cov.ZERO_RUN_TEST_INFRA),
    cov.OverlayVerdict("red", "no test ran; collection error"),
])
def test_a_zero_run_red_with_an_inseparable_file_becomes_cause_overlay_inseparable(monkeypatch, tmp_path, verdict):
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: list(_FOUND))

    out = cov.name_inseparable(tmp_path, "run", verdict, ["A.py"])

    assert out.cause == cov.OVERLAY_INSEPARABLE != cov.ZERO_RUN_TEST_INFRA
    assert out.red and "A.py: peer hunk lines 3-5 (run ask-peer)" in out.detail and "next action" in out.detail


@pytest.mark.parametrize("verdict", [
    cov.OverlayVerdict("red", "1 failed", failing=("t::x",)),
    cov.OverlayVerdict("green", "2 passed"),
    cov.OverlayVerdict("red", "run-owned collection failure: t.py; no test ran", cause=cov.ZERO_RUN_OWNED_COLLECTION),
])
def test_a_verdict_that_is_not_a_zero_run_infra_red_is_never_renamed(monkeypatch, tmp_path, verdict):
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: list(_FOUND))

    assert cov.name_inseparable(tmp_path, "run", verdict, ["A.py"]) == verdict


def test_a_zero_run_red_with_no_inseparable_file_keeps_its_cause(monkeypatch, tmp_path):
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: [])
    verdict = cov.OverlayVerdict("red", "infrastructure: x; no test ran", cause=cov.ZERO_RUN_TEST_INFRA)

    assert cov.name_inseparable(tmp_path, "run", verdict, ["A.py"]) == verdict


def _file_missing(path: str) -> str:
    return f"E   FileNotFoundError: [Errno 2] No such file or directory: '{path}'\n1 failed in 0.1s\n"


def test_undeclared_run_inputs_names_only_untracked_live_files_the_overlay_lacks(tmp_path):
    live, overlay = tmp_path / "live", tmp_path / "overlay"
    for d in (live, overlay):
        d.mkdir()
    (live / "scratch").mkdir()
    (live / "scratch" / "prep.py").write_text("x")
    (live / "tracked.txt").write_text("x")
    out = _file_missing("scratch/prep.py") + _file_missing("tracked.txt") + _file_missing("never/made.txt")

    assert cov.undeclared_run_inputs(out, overlay, live, {"tracked.txt"}) == ["scratch/prep.py"]
    (overlay / "scratch").mkdir()
    (overlay / "scratch" / "prep.py").write_text("x")
    assert cov.undeclared_run_inputs(out, overlay, live, {"tracked.txt"}) == []


@pytest.mark.spawns_process
def test_verify_types_a_failure_on_an_untracked_live_input_as_overlay_incomplete(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    _write(root, "scratch/prep.py", "x\n")
    real = cov._run

    def fake(argv, cwd, timeout, **kw):
        if "pytest" not in argv:
            return real(argv, cwd, timeout, **kw)
        return subprocess.CompletedProcess(
            argv, 1, "F  [100%]\nFAILED t/test_reader.py::test_reads_data\n" + _file_missing("scratch/prep.py"), "",
        )

    monkeypatch.setattr(cov, "_run", fake)

    out = cov.verify(root, "run1", head, ["t/test_reader.py"])

    assert out.cause == cov.CAUSE_OVERLAY_INCOMPLETE == "overlay_incomplete", out
    assert out.verdict == "inconclusive" and not out.failing
    assert "undeclared run input" in out.detail and "scratch/prep.py" in out.detail
