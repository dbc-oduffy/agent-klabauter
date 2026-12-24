"""Tests for coordinator_core.ops.pester_test_runner: target recognition, argv shape, spawn, summary parsing."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops import pester_test_runner as ptr

SUMMARY_PASS = "Describing PesterLeg\nPESTER_SUMMARY total=2 passed=2 failed=0\n"
SUMMARY_FAIL = (
    "\x1b[31mnoise\x1b[0m\n"
    "PESTER_SUMMARY total=3 passed=1 failed=2\n"
    "PESTER_FAIL a/X.Tests.ps1::Blk adds\n"
    "PESTER_FAIL a/X.Tests.ps1::Blk subs\n"
    "PESTER_FAIL a/X.Tests.ps1::Blk adds\n"
)


@pytest.mark.parametrize("path,expected", [
    ("a/PesterLeg.Tests.ps1", True),
    ("a/x.tests.PS1", True),
    ("a/x.ps1", False),
    ("a/x.test.ts", False),
    ("a/x.py", False),
])
def test_is_pester_target(path, expected):
    assert ptr.is_pester_target(path) is expected


def test_build_argv_shape_and_quoting():
    argv = ptr.build_argv(["a/X.Tests.ps1", "it's/Y.Tests.ps1"])
    assert argv[:4] == ["pwsh", "-NoProfile", "-NonInteractive", "-Command"]
    script = argv[4]
    assert "Import-Module Pester -MinimumVersion 5" in script
    assert "New-PesterConfiguration" in script
    assert "'a/X.Tests.ps1', 'it''s/Y.Tests.ps1'" in script
    assert "$c.Run.PassThru = $true" in script
    assert "$c.Output.Verbosity = 'Detailed'" in script
    assert "Invoke-Pester" in script


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_build_argv_script_parses_under_pwsh():
    script = ptr.build_argv(["a/X.Tests.ps1"])[4]
    probe = (
        "$e = $null; [void][System.Management.Automation.Language.Parser]::ParseInput($env:PESTER_SCRIPT_UNDER_TEST, [ref]$null, [ref]$e); "
        "if ($e.Count) { $e | ForEach-Object { $_.Message }; exit 1 }"
    )
    done = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", probe],
        capture_output=True, text=True, timeout=60, env={**os.environ, "PESTER_SCRIPT_UNDER_TEST": script},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_parse_summary_pass():
    assert ptr.parse_summary(SUMMARY_PASS) == {"tests_run": 2, "passed": 2, "failed": 0, "failing": []}


def test_parse_summary_fail_dedupes_ids():
    got = ptr.parse_summary(SUMMARY_FAIL)
    assert got["tests_run"] == 3 and got["passed"] == 1 and got["failed"] == 2
    assert got["failing"] == ["a/X.Tests.ps1::Blk adds", "a/X.Tests.ps1::Blk subs"]


def test_parse_summary_infra_and_empty():
    got = ptr.parse_summary("PESTER_INFRA: Pester 5 is not importable: nope\n")
    assert got == {"infra": "Pester 5 is not importable: nope"}
    assert ptr.parse_summary("") == {"tests_run": 0, "passed": 0, "failed": 0, "failing": []}


def test_run_pwsh_missing_is_infra(monkeypatch, tmp_path):
    monkeypatch.setattr(ptr, "resolve_launchable", lambda name: None)
    spawned = []
    monkeypatch.setattr(ptr.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    out = ptr.run(tmp_path, ["a/X.Tests.ps1"], 5)
    assert out["rc"] == 127 and "pwsh" in out["infra"] and not spawned


class _FakeProc:
    pid = 4242

    def __init__(self, behavior):
        self.behavior = behavior
        self.returncode = 1
        self.killed = False

    def communicate(self, timeout=None):
        if self.behavior == "timeout" and not self.killed:
            raise subprocess.TimeoutExpired("pwsh", timeout)
        return (SUMMARY_FAIL, "")

    def kill(self):
        self.killed = True


def _patch_spawn(monkeypatch, behavior):
    seen = {}
    proc = _FakeProc(behavior)

    def popen(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return proc

    monkeypatch.setattr(ptr, "resolve_launchable", lambda name: "/opt/bin/pwsh")
    monkeypatch.setattr(ptr, "admit_before_spawn", lambda key, gib: SimpleNamespace(admitted=True, key=key, peak_gib=gib, reason=""))
    monkeypatch.setattr(ptr, "register_spawn", lambda *a: None)
    monkeypatch.setattr(ptr, "release_spawn", lambda *a: None)
    monkeypatch.setattr(ptr.subprocess, "Popen", popen)
    monkeypatch.setattr(ptr.os, "killpg", lambda pid, sig: setattr(proc, "killed", True))
    return seen, proc


def test_run_spawns_one_invocation_in_root(monkeypatch, tmp_path):
    seen, _ = _patch_spawn(monkeypatch, "ok")
    out = ptr.run(tmp_path, ["a/X.Tests.ps1", "b/Y.Tests.ps1"], 30)
    assert seen["argv"][0] == "/opt/bin/pwsh"
    assert "'a/X.Tests.ps1', 'b/Y.Tests.ps1'" in seen["argv"][4]
    assert Path(seen["kwargs"]["cwd"]) == tmp_path
    assert out["rc"] == 1 and out["argv"] == seen["argv"]
    assert ptr.parse_summary(out["stdout"])["failed"] == 2


def test_run_timeout_kills_tree(monkeypatch, tmp_path):
    _, proc = _patch_spawn(monkeypatch, "timeout")
    out = ptr.run(tmp_path, ["a/X.Tests.ps1"], 1)
    assert out["rc"] == 124 and proc.killed


def test_run_not_admitted(monkeypatch, tmp_path):
    _patch_spawn(monkeypatch, "ok")
    monkeypatch.setattr(ptr, "admit_before_spawn", lambda key, gib: SimpleNamespace(admitted=False, key=key, peak_gib=gib, reason="busy"))
    out = ptr.run(tmp_path, ["a/X.Tests.ps1"], 1)
    assert out["rc"] == 75 and "busy" in out["stderr"]


def test_run_popen_oserror_is_infra_not_raise(monkeypatch, tmp_path):
    _patch_spawn(monkeypatch, "ok")

    def boom(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(ptr.subprocess, "Popen", boom)
    out = ptr.run(tmp_path, ["a/X.Tests.ps1"], 1)
    assert out["rc"] == 127 and "denied" in out["infra"]
