"""coordinator_core.install.allowance_scheduler -- puts the subscription-allowance program in place and schedules it.

Every 20 minutes the OS runs `subscription-allowance sample`: what is left of each model subscription goes to
`<settings home>/subscriptions/`. Same shape as `pruner_scheduler` (macOS LaunchAgent, Linux systemd user timer, Windows
Task Scheduler), whose runners it reuses. The job needs neither Python nor an engine: it starts the native program.

Negative-spec: never fails the caller -- failures print ``[ADVISORY]`` and return False; idempotent; a redirected install
root or the machine-mutation kill switch writes nothing.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from coordinator_core.install import pruner_scheduler
from coordinator_core.install.host_sampler_scheduler import _run_schtasks, _systemd_user_dir
from coordinator_core.install.install_root_scope import redirected_install_reason
from coordinator_core.install.substrate import _refuse_machine_mutation
from coordinator_core.subscriptions import program
from coordinator_core.temp_layout import managed_tempdir

TASK_NAME = "CoordinatorSubscriptionAllowance"
PLIST_LABEL = "com.coordinator.subscription-allowance"
_SERVICE = "coordinator-subscription-allowance.service"
_TIMER = "coordinator-subscription-allowance.timer"
_INTERVAL_MINUTES = 20
_IS_WINDOWS = os.name == "nt" or sys.platform == "win32"


def _launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"


def _lasting_path(path: str) -> str:
    """`path` without the folders of one shell or one Node version: those go stale, and the program finds the current
    ones itself at every run (`proc.rs :: known_dirs`)."""
    passing = ("/fnm_multishells/", "/node-versions/", "/.nvm/versions/")
    return os.pathsep.join(dict.fromkeys(d for d in path.split(os.pathsep) if d and not any(p in f"{d}/" for p in passing)))


def _job_env() -> dict[str, str]:
    """What the job needs from this shell: a scheduled job starts with a bare PATH, and the CLIs are found on it."""
    env = {"PATH": _lasting_path(os.environ.get("PATH", "")), "COORDINATOR_SETTINGS_HOME": os.environ.get("COORDINATOR_SETTINGS_HOME")}
    return {name: value for name, value in env.items() if value}


def _launch_agent_plist(exe: Path) -> bytes:
    return plistlib.dumps({
        "Label": PLIST_LABEL,
        "ProgramArguments": [str(exe), "sample"],
        "EnvironmentVariables": _job_env(),
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(exe.parent.parent / "job-errors.log"),
        "StartInterval": _INTERVAL_MINUTES * 60,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
    })


def _systemd_units(exe: Path) -> dict[str, str]:
    def line(name: str, value: str) -> str:
        quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'Environment="{name}={quoted}"\n'

    return {
        _SERVICE: (
            "[Unit]\nDescription=Coordinator subscription allowance sample\n\n"
            "[Service]\nType=oneshot\nNice=10\nStandardOutput=null\n"
            + "".join(line(k, v) for k, v in _job_env().items())
            + f"ExecStart={shlex.quote(str(exe)).replace('%', '%%')} sample\n"
        ),
        _TIMER: (
            "[Unit]\nDescription=Coordinator subscription allowance cadence\n\n"
            f"[Timer]\nOnBootSec=3min\nOnUnitActiveSec={_INTERVAL_MINUTES}min\n\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }


def _task_xml(exe: Path) -> str:
    """`exe` is the windowless program and samples without arguments. Task Scheduler gives it the user's own PATH."""
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>Logs what is left of each model subscription every {_INTERVAL_MINUTES} minutes.</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n    <TimeTrigger>\n      <StartBoundary>2024-01-01T00:00:00</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n      <Repetition>\n"
        f"        <Interval>PT{_INTERVAL_MINUTES}M</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n      </Repetition>\n    </TimeTrigger>\n  </Triggers>\n"
        '  <Principals>\n    <Principal id="Author">\n      <LogonType>InteractiveToken</LogonType>\n'
        "      <RunLevel>LeastPrivilege</RunLevel>\n    </Principal>\n  </Principals>\n"
        "  <Settings>\n    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>\n    <Priority>7</Priority>\n  </Settings>\n"
        '  <Actions Context="Author">\n    <Exec>\n'
        f"      <Command>{escape(str(exe))}</Command>\n"
        "    </Exec>\n  </Actions>\n</Task>\n"
    )


def _advise(text: object) -> bool:
    print(f"[ADVISORY] {text}")
    return False


def _write_files(exe: Path) -> str:
    from coordinator_core.atomic_replace import atomic_write_bytes

    if sys.platform == "darwin":
        target = _launch_agent_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        want = _launch_agent_plist(exe)
        same = target.is_file() and target.read_bytes() == want
        atomic_write_bytes(target, want)
        domain = f"gui/{pruner_scheduler._uid()}"
        loaded = pruner_scheduler._run_launchctl("print", f"{domain}/{PLIST_LABEL}")
        if same and loaded is not None and loaded.returncode == 0:
            return f"LaunchAgent {target}, loaded"
        pruner_scheduler._run_launchctl("bootout", f"{domain}/{PLIST_LABEL}")
        done = pruner_scheduler._run_launchctl("bootstrap", domain, str(target))
        started = done is not None and done.returncode == 0
        return f"LaunchAgent {target}, " + ("loaded" if started else "active from next login")
    udir = _systemd_user_dir()
    wants = udir / "timers.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    for name, text in _systemd_units(exe).items():
        atomic_write_bytes(udir / name, text.encode("utf-8"))
    link = wants / _TIMER
    link.unlink(missing_ok=True)
    link.symlink_to(f"../{_TIMER}")
    return f"systemd user timer in {udir}, active from next login"


def _register_windows(repo_root: Path, exe: Path) -> str:
    fd, xml_path = tempfile.mkstemp(suffix=".xml", prefix="allowance-task-", dir=managed_tempdir(repo_root))
    os.close(fd)
    try:
        Path(xml_path).write_text(_task_xml(exe), encoding="utf-16", newline="\n")
        proc = _run_schtasks("/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F")
    finally:
        os.remove(xml_path)
    if proc is None:
        raise OSError("schtasks.exe could not be launched")
    if proc.returncode != 0:
        raise OSError(f"schtasks /Create failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return f"scheduled task '{TASK_NAME}'"


def register_allowance_job(repo_root: Path) -> bool:
    """Install the program and register (or refresh) its job. True only on a confirmed registration; never raises."""
    print()
    print("--- Install: subscription allowance sampler ---")
    blocked = _refuse_machine_mutation(TASK_NAME, what="register the subscription-allowance job", check_temp_path=False)
    if blocked:
        return _advise(blocked)
    reason = redirected_install_reason()
    if reason is not None:
        return _advise(f"subscription-allowance job not registered: {reason} (machine-global job belongs to the default install)")
    try:
        exe = program.install()
        if exe is None:
            return _advise(f"no {program.NAME} program for this platform; allowances are not logged here")
        where = _register_windows(repo_root, exe) if _IS_WINDOWS else _write_files(exe)
    except OSError as exc:
        return _advise(f"subscription-allowance registration failed ({exc}); install continues.")
    print(f"PASS [{program.NAME}] {where} (every {_INTERVAL_MINUTES}m).")
    return True


def unregister_allowance_job() -> bool:
    """Remove the job; the program, the login list and the log stay. An absent job is success, and so is a launchd job
    that stays loaded: that is reported with the command to run, as `pruner_scheduler` does, and stops no uninstall."""
    blocked = _refuse_machine_mutation(TASK_NAME, what="remove the subscription-allowance job", check_temp_path=False)
    if blocked:
        print(f"[ADVISORY] {blocked}", file=sys.stderr)
        return not _IS_WINDOWS
    if _IS_WINDOWS:
        proc = _run_schtasks("/Delete", "/TN", TASK_NAME, "/F")
        said = "" if proc is None else (proc.stderr or proc.stdout or "").strip()
        if proc is not None and (proc.returncode == 0 or "cannot find" in said.lower()):
            return True
        print(f"[ADVISORY] scheduled task '{TASK_NAME}' not removed: {said or 'schtasks.exe could not be launched'}", file=sys.stderr)
        return False
    ok = True
    if sys.platform == "darwin" and _launch_agent_path().exists():
        target = f"gui/{pruner_scheduler._uid()}/{PLIST_LABEL}"
        pruner_scheduler._run_launchctl("bootout", target)
        left = pruner_scheduler._run_launchctl("print", target)
        if left is None or left.returncode == 0:
            print(f"cannot-reverse-safely: the job stays loaded; run: launchctl bootout {target}", file=sys.stderr)
    udir = _systemd_user_dir()
    for path in (_launch_agent_path(), udir / _SERVICE, udir / _TIMER, udir / "timers.target.wants" / _TIMER):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[ADVISORY] could not remove {path}: {exc}", file=sys.stderr)
            ok = False
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if register_allowance_job(Path(__file__).resolve().parents[2]) else 1)
