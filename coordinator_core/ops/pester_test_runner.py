"""Run `*.Tests.ps1` targets through Pester 5 under pwsh and parse the summary the run prints.

Mirrors `js_test_runner`: `is_pester_target`, `build_argv`, `run`, `parse_summary`. The PowerShell command
prints `PESTER_SUMMARY` and `PESTER_FAIL` marker lines so parsing never depends on Pester's console layout.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from typing import Any, Dict, List

from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn, release_spawn
from coordinator_core.win_portability import LaunchableRefusal, no_console_creationflags, resolve_launchable

#: `run`'s rc when admission refused the launch (EX_TEMPFAIL): non-zero, so the leg reads red and names the reason.
_NOT_ADMITTED_RC = 75

#: Peak GiB `run` reserves for one Invoke-Pester process.
_ADMISSION_PEAK_GIB = 1.0

#: Exit code the PowerShell command uses when Pester 5 cannot be imported.
_INFRA_RC = 3

#: Largest failure count the command exits with; posix exit codes wrap at 256.
_MAX_EXIT = 125

_PESTER_TARGET_SUFFIX = ".tests.ps1"
_INFRA_RE = re.compile(r"^PESTER_INFRA:\s*(.*)$", re.MULTILINE)
_SUMMARY_RE = re.compile(r"^PESTER_SUMMARY total=(\d+) passed=(\d+) failed=(\d+)\s*$", re.MULTILINE)
_FAIL_RE = re.compile(r"^PESTER_FAIL (.+?)\s*$", re.MULTILINE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_SCRIPT_TEMPLATE = """$ErrorActionPreference = 'Stop'
try {{ Import-Module Pester -MinimumVersion 5.0.0 -ErrorAction Stop }}
catch {{ Write-Output ('PESTER_INFRA: Pester 5 is not importable: ' + ($_.Exception.Message -replace '\\s+', ' ')); exit {infra_rc} }}
$ErrorActionPreference = 'Continue'
$c = New-PesterConfiguration
$c.Run.Path = @({paths})
$c.Run.PassThru = $true
$c.Output.Verbosity = 'Detailed'
$r = Invoke-Pester -Configuration $c
Write-Output ('PESTER_SUMMARY total=' + $r.TotalCount + ' passed=' + $r.PassedCount + ' failed=' + $r.FailedCount)
foreach ($t in $r.Failed) {{
    $file = ''
    if ($t.ScriptBlock -and $t.ScriptBlock.File) {{ $file = ([IO.Path]::GetRelativePath($PWD.Path, $t.ScriptBlock.File)) -replace '\\\\', '/' }}
    Write-Output ('PESTER_FAIL ' + $file + '::' + ($t.Path -join ' '))
}}
$bad = $r.FailedCount + $r.FailedBlocksCount + $r.FailedContainersCount
exit ([Math]::Min($bad, {max_exit}))
"""


def is_pester_target(path: str) -> bool:
    """True when `path` names a Pester spec file (ends `.Tests.ps1`, case-insensitive)."""
    return str(path).lower().endswith(_PESTER_TARGET_SUFFIX)


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_argv(rel_targets: List[str]) -> List[str]:
    """`pwsh -NoProfile -NonInteractive -Command <script>` running one Pester 5 invocation over `rel_targets`.

    `argv[0]` is the bare `pwsh`; `run` resolves it. The script exits with the failure count (capped), or 3
    after printing `PESTER_INFRA:` when Pester 5 cannot be imported.
    """
    script = _SCRIPT_TEMPLATE.format(
        infra_rc=_INFRA_RC,
        paths=", ".join(_ps_quote(t) for t in rel_targets),
        max_exit=_MAX_EXIT,
    )
    return ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script]


def _kill_tree(proc: "subprocess.Popen[str]") -> None:
    """Kill `proc` and, on posix, its whole process group."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()


def run(root: Any, rel_targets: List[str], budget_s: float) -> Dict[str, Any]:
    """Run one Invoke-Pester over `rel_targets` in `root` within `budget_s`: `{rc, stdout, stderr, argv}`.

    A timeout is rc 124 (process tree killed); admission refusal is rc 75. pwsh not resolvable is rc 127
    with an `infra` message (nothing spawned).
    """
    argv = build_argv(list(rel_targets))
    try:
        resolved = resolve_launchable(argv[0])
    except LaunchableRefusal as exc:
        return {"rc": 127, "stdout": "", "stderr": str(exc), "argv": argv, "infra": f"pwsh not launchable: {exc}"}
    if not resolved:
        message = "pwsh not found on PATH: Pester 5 needs PowerShell 7"
        return {"rc": 127, "stdout": "", "stderr": message, "argv": argv, "infra": message}
    argv[0] = resolved
    env = {k: v for k, v in os.environ.items() if k != "FORCE_COLOR"}
    env.update({"CI": "1", "NO_COLOR": "1"})
    group = {"start_new_session": True} if os.name == "posix" else {}
    admission = admit_before_spawn("pester-test-runner", _ADMISSION_PEAK_GIB)
    if not admission.admitted:
        return {"rc": _NOT_ADMITTED_RC, "stdout": "", "stderr": f"pester runner not admitted: {admission.reason}", "argv": argv}
    try:
        proc = subprocess.Popen(
            argv, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", env=env, **group, **no_console_creationflags(),
        )
    except OSError as exc:
        return {"rc": 127, "stdout": "", "stderr": str(exc), "argv": argv, "infra": f"pwsh not launchable: {exc}"}
    try:
        register_spawn(admission.key, admission.peak_gib, proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=budget_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out = ""
            return {"rc": 124, "stdout": out or "", "stderr": f"timed out after {budget_s}s", "argv": argv}
        return {"rc": proc.returncode, "stdout": stdout, "stderr": stderr, "argv": argv}
    finally:
        release_spawn(admission.key, proc.pid)


def parse_summary(text: str) -> Dict[str, Any]:
    """Counts from one run's output: `{tests_run, passed, failed, failing: [ids]}`, or `{"infra": message}`.

    Failing ids read `<file>::<Describe> <It>`. Output carrying `PESTER_INFRA:` yields only `infra`; output
    with no summary line yields zero counts.
    """
    clean = _ANSI_RE.sub("", text or "")
    infra = _INFRA_RE.search(clean)
    if infra:
        return {"infra": infra.group(1).strip() or "Pester 5 is not importable"}
    failing = list(dict.fromkeys(_FAIL_RE.findall(clean)))
    match = _SUMMARY_RE.search(clean)
    if not match:
        return {"tests_run": 0, "passed": 0, "failed": 0, "failing": failing}
    total, passed, failed = (int(g) for g in match.groups())
    return {"tests_run": total, "passed": passed, "failed": failed, "failing": failing}
