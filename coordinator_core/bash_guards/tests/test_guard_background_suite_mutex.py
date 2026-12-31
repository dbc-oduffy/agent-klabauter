"""A with-suite-mutex run, --wait and a non-scoped heavy command are moved to a background task; nothing else is."""
import json
import subprocess
import sys

import pytest

from coordinator_core.bash_guards import guard_background_suite_mutex as guard
from coordinator_core.bash_guards.guard_background_suite_mutex import check_background_suite_mutex
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(cmd, tool="Bash", **extra):
    return {"tool_name": tool, "tool_input": {"command": cmd, "description": "d", **extra}}


@pytest.mark.parametrize("cmd", [
    "coordinator/bin/with-suite-mutex -- python -m pytest coordinator/bin/tests/test_with_suite_mutex.py",
    "coordinator/bin/with-suite-mutex --wait",
    "with-suite-mutex --wait --max-runtime 900",
    "python3 coordinator/bin/with-suite-mutex --reuse-fresh -- python -m pytest x.py",
    '"$_py" "$_sh/bin/with-suite-mutex" -- pytest x.py',
    "cd /x && timeout 550 coordinator/bin/with-suite-mutex --wait",
    "S=/tmp/s\ncoordinator/bin/with-suite-mutex -- pytest a.py > $S/r.txt 2>&1",
    "pnpm run build",
])
def test_run_is_backgrounded_with_input_preserved(cmd):
    out = _enveloped(check_background_suite_mutex)(_payload(cmd, timeout=400000))
    updated = out["hookSpecificOutput"]["updatedInput"]
    assert updated == {"command": cmd, "description": "d", "timeout": 400000, "run_in_background": True}
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


@pytest.mark.parametrize("cmd", [
    r"coordinator\bin\with-suite-mutex.cmd -- pytest x.py",
    r"& .\coordinator\bin\with-suite-mutex.ps1 --wait",
    r"pwsh -NoProfile -File coordinator\bin\with-suite-mutex.ps1 -- pytest x.py",
    r"C:\repo\coordinator\bin\with-suite-mutex --wait",
])
def test_powershell_dialect_and_backslash_paths_are_backgrounded(cmd):
    assert _enveloped(check_background_suite_mutex)(_payload(cmd, tool="PowerShell"))


def test_scoped_run_through_the_mutex_is_backgrounded_but_bare_is_not():
    scoped = "python -m pytest coordinator/bin/tests/test_with_suite_mutex.py"
    assert _enveloped(check_background_suite_mutex)(_payload(scoped)) is None
    assert _enveloped(check_background_suite_mutex)(_payload("with-suite-mutex -- " + scoped))


@pytest.mark.parametrize("cmd", [
    "coordinator/bin/with-suite-mutex --help",
    "coordinator/bin/with-suite-mutex -h",
    "pnpm run build --help",
    "grep -n x coordinator/bin/with-suite-mutex",
    "grep 'a; with-suite-mutex' x",
    'echo "run with-suite-mutex --wait"',
    "cat coordinator/bin/with-suite-mutex.ps1",
    "echo x | grep -c with-suite-mutex",
    "python3 - <<'EOF'\nopen('coordinator/bin/with-suite-mutex')\nEOF",
    "git status",
    "python -m pytest coordinator/bin/tests/test_with_suite_mutex.py",
])
def test_other_commands_are_untouched(cmd):
    assert _enveloped(check_background_suite_mutex)(_payload(cmd)) is None


def test_help_in_one_segment_does_not_shield_a_later_run():
    assert _enveloped(check_background_suite_mutex)(
        _payload("with-suite-mutex --help && with-suite-mutex --wait"))


@pytest.mark.parametrize("cmd", ["with-suite-mutex --wait", "pnpm run build"])
def test_already_backgrounded_is_untouched(cmd):
    assert _enveloped(check_background_suite_mutex)(_payload(cmd, run_in_background=True)) is None


def test_other_tools_are_untouched():
    assert _enveloped(check_background_suite_mutex)(_payload("with-suite-mutex --wait", tool="Read")) is None


def test_triggers_cover_the_classifier_prefilters():
    from coordinator_core.bash_guards import _heavy_command_class as hcc
    from coordinator_core.bash_guards import guard_subagent_heavy_ue_launch as ue

    needed = set(hcc._PREFILTER) | set(ue._PREFILTER) | set(ue._PY_PREFILTER)
    assert needed <= set(guard._TRIGGERS)


def test_a_command_without_trigger_words_never_imports_the_classifier():
    code = (
        "import sys\n"
        "from coordinator_core.bash_guards.guard_background_suite_mutex import check_background_suite_mutex\n"
        "r = check_background_suite_mutex({'tool_name': 'Bash', 'tool_input': {'command': 'git status'}})\n"
        "print(json.dumps([r is None, 'coordinator_core.bash_guards._heavy_command_class' in sys.modules]))\n"
    ).replace("print(json", "import json; print(json")
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [True, False]


_INFO_FLAGS = ("--version", "-V", "--help", "-h", "--markers")


@pytest.mark.parametrize("launcher", ["pytest", "python3 -m pytest"])
@pytest.mark.parametrize("flag", _INFO_FLAGS)
def test_a_pytest_info_query_stays_in_the_foreground(launcher, flag):
    for cmd in (f"{launcher} {flag}", f"cat README.md; {launcher} {flag}; which python3"):
        assert _enveloped(check_background_suite_mutex)(_payload(cmd)) is None


@pytest.mark.parametrize("launcher", ["pytest", "python3 -m pytest"])
@pytest.mark.parametrize("flag", _INFO_FLAGS)
def test_an_info_query_does_not_shield_a_suite_beside_it(launcher, flag):
    for cmd in (f"{launcher} {flag}; python3 -m pytest tests/", f"python3 -m pytest tests/; {launcher} {flag}"):
        assert _enveloped(check_background_suite_mutex)(_payload(cmd))


@pytest.mark.parametrize("cmd", ["pnpm run build --help; pnpm run build", "pnpm run build && pnpm run build -h"])
def test_help_for_a_build_does_not_shield_the_build(cmd):
    assert _enveloped(check_background_suite_mutex)(_payload(cmd))
