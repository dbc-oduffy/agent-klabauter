"""Mechanical engine legs name the engine's resolved interpreter, never a bare PATH `python`; the overlay
fold reads exit 1 as red and any other non-zero exit as a fail-closed inconclusive."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, clean_overlay_verify as cov

_BARE = re.compile(r"(^|[\s'\"`])python3?(\.exe)?(?: -P)? -m coordinator_core")


def _call(repo_root: str) -> str:
    return ask_compose._overlay_verify_call(head="h", anchor="a", repo_root=repo_root, run_id="run-1")


def test_overlay_leg_command_is_not_a_bare_path_interpreter(tmp_path):
    call = _call(tmp_path.as_posix())
    assert "clean_overlay_verify --run-id run-1" in call
    assert not _BARE.search(call), call
    assert cov.engine_python_command(tmp_path) in call


def test_retest_remedy_command_is_not_a_bare_path_interpreter(tmp_path):
    call = ask_compose._invariant_retest_call(head="h", anchor="a", repo_root=str(tmp_path), run_id="run-1")
    assert "retest_targeted --params-file " in call and "--isolated-export" not in call
    assert not _BARE.search(call), call
    assert cov.engine_python_command(tmp_path) in call


def test_clean_overlay_verify_remedy_names_an_absolute_interpreter(tmp_path):
    for text in (cov.remedy_call("run-1"), cov.remedy_call("run-1", tmp_path)):
        assert not _BARE.search(text), text
        assert text.startswith(("/", '"')) or re.match(r"[A-Za-z]:/", text), text


def test_interpreter_with_whitespace_is_quoted(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "_gate_python", lambda root: str(tmp_path / "with space" / "python"))
    cmd = ask_compose.engine_module_command("m.x", str(tmp_path), "--a 1")
    # The command leads with `PYTHONPATH="<engine root>"` and `-P` so cwd never shadows engine_root.
    assert cmd.startswith('PYTHONPATH="') and cmd.endswith('with space/python" -P -m m.x --a 1'), cmd


@pytest.mark.spawns_process
def test_engine_module_command_imports_engine_when_cwd_carries_older_coordinator_core(tmp_path):
    import os
    import shlex
    from coordinator_core.win_portability import no_console_creationflags

    older_pkg = tmp_path / "coordinator_core"
    older_pkg.mkdir()
    (older_pkg / "__init__.py").write_text("", encoding="utf-8")
    cmd = ask_compose.engine_module_command("coordinator_core.ops.dispatch_emit.retest_targeted", str(tmp_path), "--help")
    tokens = shlex.split(cmd)
    assert tokens[0].startswith("PYTHONPATH=")
    env = {**os.environ, "PYTHONPATH": tokens[0].partition("=")[2]}
    done = subprocess.run(
        tokens[1:], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, **no_console_creationflags()
    )
    assert done.returncode == 0, done.stderr
    assert "usage: retest_targeted" in done.stdout


def _fold(exit_code: int, detail: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    fold = ask_compose._OVERLAY_FOLD_JS.replace(
        "__OVERLAY__", f"Promise.resolve({json.dumps({'exit_code': exit_code, 'detail': detail})})"
    )
    program = (
        "const _USAGE_LIMIT_RE = /zzz/; const _haltOnUsageLimit = () => {}; const log = () => {};\n"
        "(async () => { const _halted = false, _testWanted = true;\n"
        f"let {ask_compose._VERIFY_TEST_RESULT_VAR} = null;\n"
        "let _verify = { test: { status: 'pass', tests_failed: 0, summary: 's' } };\n"
        f"{fold}\nprocess.stdout.write(JSON.stringify(_verify.test)); }})();\n"
    )
    done = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_real_overlay_red_still_folds_as_a_test_failure():
    test = _fold(1, "overlay verdict: red")
    assert test["status"] == "fail" and test["tests_failed"] == 1 and "verdict red" in test["summary"]


def test_overlay_exit_two_fails_closed_as_inconclusive():
    # 63ba362735: an inconclusive overlay fails the test result, naming the cause; never a verdict red.
    test = _fold(2, "overlay verdict: inconclusive")
    assert test["status"] == "fail" and "inconclusive" in test["summary"] and "verdict red" not in test["summary"]
