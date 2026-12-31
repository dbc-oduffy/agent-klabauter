"""Tests for coordinator_core.bash_guards.check_test_suite_invocation.

Covers both deny legs (subagent-identity, fail-closed; machine-wide suite
mutex, fail-open) and the classifier's named failure mode: a scoped-LOOKING
path argument that is actually the whole suite because it is (or is an
ancestor of) a configured ``testpaths`` root.

Pure Python -- no shell spawns and no writes outside ``tmp_path``
(Windows+macOS first-class; no POSIX-only path or uid assumptions). The
``testpaths`` seam is fed by writing a real ``pyproject.toml`` into a tmp
directory used as the payload ``cwd``, and the git-root resolver is
monkeypatched so no git repo is required.

Spec backlink: coordinator_core/bash_guards/check_test_suite_invocation.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.session import core as session_core
from coordinator_core.session import grant as grant_module
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_passthrough_kwargs
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_AGENT_ID = "a0123456789abcdef"
_GRANT_SID = "s-grant-leg-test"


@pytest.fixture(autouse=True)
def _workstation_leg(monkeypatch):
    """Pin the workstation leg; the host's cloud env must not select the cloud leg."""
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: False)


@pytest.fixture
def real_verdict():
    """Request this to run the shared test-run verdict (leg 0) unstubbed."""


@pytest.fixture(autouse=True)
def _isolate_leg_zero(request, monkeypatch):
    """Isolate the later legs from leg 0 and the live box ceiling: the verdict admits and the
    ceiling reads healthy, unless the test requests `real_verdict`."""
    from coordinator_core.bash_guards import _test_run_admission as adm

    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: None)
    if "real_verdict" not in request.fixturenames:
        monkeypatch.setattr(adm, "test_run_verdict", lambda *a, **k: adm.TestRunVerdict(True))


def _reason(result):
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def test_cloud_box_em_bare_suite_denied_wrapper_required_without_grant_ask(
    repo, free_mutex, monkeypatch
):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: True)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    reason = _reason(_enveloped(guard.check)(_payload("pytest", repo)))
    assert "with-suite-mutex" in reason
    assert "grant" not in reason.lower()


def test_cloud_box_em_wrapped_suite_allowed(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: True)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    assert _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)) is None


def test_cloud_box_em_wrapped_suite_denied_when_mutex_held(repo, held_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: True)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    result = _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo))
    assert result is not None
    assert "Route this through the suite mutex" not in _reason(result)


def test_box_em_without_grant_denied_with_grant_reason(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    result = _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo))
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "grant" in hso["additionalContext"].lower()
    assert "PM" not in hso["additionalContext"]


def test_forged_marker_on_attended_machine_is_not_cloud(monkeypatch):
    from coordinator_core import env_locality
    from coordinator_core.session import suite_authority

    monkeypatch.undo()
    rung = types.SimpleNamespace(call="attended")
    monkeypatch.setattr(env_locality, "machine_rung", lambda *a, **k: rung)
    assert guard._is_cloud_box({"env": {"CLAUDE_CODE_REMOTE": "true"}}) is False
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert guard._is_cloud_box({}) is False
    rung.call = "cloud"
    assert guard._is_cloud_box({"env": {"CLAUDE_CODE_REMOTE": "true"}}) is True
    assert suite_authority.cloud_box_basis({}) is None


@pytest.mark.parametrize("cloud", [True, False])
@pytest.mark.parametrize("command", [
    "validate-fast-and-packageability",
    "python coordinator/bin/validate-fast-and-packageability.py",
    "coordinator/bin/workday-complete-step1-validate.cmd",
    "pwsh -File bin/workday-complete-step1-validate.ps1",
    "python3 coordinator/bin/workday-complete-step1-validate.py --x",
])
def test_subagent_suite_cli_denied(repo, free_mutex, monkeypatch, cloud, command):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: cloud)
    result = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    assert result is not None
    assert "subagent" in _reason(result).lower()


@pytest.mark.parametrize("command", [
    "validate-fast-and-packageability",
    "python coordinator/bin/workday-complete-step1-validate.py",
])
def test_em_suite_cli_not_denied_by_identity_leg(repo, free_mutex, command):
    assert _enveloped(guard.check)(_payload(command, repo)) is None


def test_subagent_cloud_wrapped_suite_denied_with_subagent_reason(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: True)
    result = _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo, agent_id=_AGENT_ID))
    assert "subagent" in _reason(result).lower()


def test_cloud_box_still_denies_a_subagent_broad_suite_command(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: True)
    assert _enveloped(guard.check)(_payload("pytest", repo, agent_id="a1")) is not None


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A fake repo root whose pytest config pins this repo's real shape:
    ``testpaths = ["coordinator_core", "coordinator/tests"]``."""
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n"
        'testpaths = ["coordinator_core", "coordinator/tests"]\n',
        encoding="utf-8",
    )
    (tmp_path / "coordinator_core" / "frontmatter" / "tests").mkdir(parents=True)
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    return tmp_path


def _payload(command, cwd, agent_id=None, extra=None):
    p = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": str(cwd),
    }
    if agent_id is not None:
        p["agent_id"] = agent_id
    if extra:
        p.update(extra)
    return p


def _assert_allowed(verdict):
    """Assert the guard ALLOWED this command, whatever shape it said so in.

    Why this is not `is None`: a bare None conflates "cleared this command"
    with "said nothing about it", which is the same conflation
    `coordinator_core.bash_guards._verdict` opens by naming. Since the Tier-T
    CONCURRENCY leg (0.5), a dispatched caller's scoped run is still allowed
    but is allowed WITH a slot-wrapper rewrite attached -- an
    `updatedInput`/`additionalContext` envelope carrying
    `permissionDecision: "allow"`.

    Every assertion below that moved from `is None` to this helper kept the
    property it was named for -- "this scoped run is permitted" -- and gave up
    only an incidental encoding of it. None of them was weakened to
    accommodate the new leg: a deny still fails here, which is what these
    tests exist to catch. Tests asserting the EM path deliberately still use
    `is None`, because nothing rewrites the top-level session's commands.
    """
    if verdict is None:
        return
    decision = verdict.get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision == "allow", (
        "expected the command to be allowed, got %r: %s"
        % (decision, verdict.get("hookSpecificOutput", {}).get("permissionDecisionReason", ""))
    )


def _reason(out):
    assert out is not None, "expected a deny envelope, got allow"
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


@pytest.fixture
def free_mutex(monkeypatch):
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)


@pytest.fixture
def held_mutex(monkeypatch):
    monkeypatch.setattr(
        guard,
        "_mutex_holder",
        lambda *a, **k: {
            "pid": 4242,
            "owner": "em-session-abc",
            "started_at": "2026-07-23T10:00:00Z",
            "cmd": "python3 -m pytest",
        },
    )


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "python3 -m pytest",
        "python -m pytest -m 'not cadence and not pending_fix'",
        "npm test",
        "npm run test",
        "yarn test",
        "cargo test",
        "go test ./...",
        "jest",
        "vitest run",
        "python3 -m unittest",
        "python3 -m unittest discover",
        "make test",
        "npm test -- src/thing.test.js",
        "pnpm run test -- src/lib/data/leak-suite.test.ts",
        "pnpm run test -- a.test.ts b.test.ts",
        "yarn test src/thing.test.js",
        "bun run test -- src/thing.test.js",
        "npm test -- -t some_name",
    ],
)
def test_subagent_suite_shaped_denied(repo, free_mutex, command):
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert reason.startswith("Full-suite subagent runs are denied")


@pytest.mark.parametrize(
    "command",
    ["jest", "vitest run", "npx jest", "npm test", "yarn test", "pnpm test"],
)
def test_subagent_js_ecosystem_deny_offers_test_runner_route_only(
    repo, free_mutex, command
):
    """A JS-runner-shaped subagent deny offers the test-runner route, never
    pytest (F15) and never a runner command the guard refuses a subagent."""
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert "python3 -m pytest" not in reason
    assert "dispatch coordinator:test-runner" in reason
    assert "npx vitest run src/thing.test.ts" not in reason


def test_mutex_deny_js_ecosystem_suggests_js_runner_not_pytest(repo, held_mutex):
    """F15 non-subagent path: the MUTEX leg's deny (top-level EM, another
    suite run already holding the machine-wide lock) must also route
    through the ecosystem-aware helper -- it used to hard-code
    `python3 -m pytest` regardless of what runner the caller invoked."""
    out = _enveloped(guard.check)(_payload("vitest run", repo))
    reason = _reason(out)
    assert "python3 -m pytest" not in reason
    assert "vitest" in reason


@pytest.mark.parametrize("command", ["pytest", "python3 -m pytest", "tox", "nox"])
def test_subagent_python_ecosystem_deny_offers_test_runner_not_pytest(
    repo, free_mutex, command
):
    """A subagent is refused pytest outright; the deny offers the
    test-runner route and no scoped pytest line."""
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert "dispatch coordinator:test-runner with the touched test node ids" in reason
    assert "python3 -m pytest path/to/test_file.py" not in reason
    assert "Reshaping the command text does not bypass" in reason


@pytest.mark.parametrize(
    "command",
    [
        "cargo test my_filter",
        "go test ./pkg/thing",
        "go test",
        "jest src/thing.test.js",
        "python3 -m unittest pkg.mod.TestCase.test_x",
        "bun test src/thing.test.js",
    ],
)
def test_subagent_non_pytest_scoped_allowed(repo, free_mutex, command):
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))


_PYTEST_SHAPES = [
    "pytest coordinator_core/frontmatter/tests/test_x.py",
    "pytest coordinator_core/frontmatter/tests/test_x.py::test_case",
    "pytest -k schema_validate",
    "pytest -m 'not slow' coordinator_core/frontmatter/tests/test_x.py",
    "python3 -m pytest coordinator_core/bash_guards/tests/test_y.py -q",
    "timeout 900 pytest coordinator_core/frontmatter/tests/test_x.py coordinator_core/frontmatter/tests/test_z.py",
]
_TOUCHED_TEST = "coordinator_core/frontmatter/tests/test_x.py"
_TEST_RUNNER = "coordinator:test-runner"


def _touch_record(monkeypatch, *paths):
    from coordinator_core.session import touch_record

    projection = touch_record.TouchProjection(claims={p: object() for p in paths}, degraded=False)
    monkeypatch.setattr(touch_record, "project_live_claims", lambda *a, **k: projection)


@pytest.mark.parametrize("command", _PYTEST_SHAPES)
def test_other_typed_subagent_pytest_refused_even_when_scoped(repo, free_mutex, real_verdict, command):
    result = _enveloped(guard.check)(
        _payload(command, repo, agent_id=_AGENT_ID, extra={"agent_type": "coordinator:code-reviewer"}))
    assert "only coordinator:test-runner runs pytest" in _reason(result)


@pytest.mark.parametrize("command", [c for c in _PYTEST_SHAPES if "-k schema_validate" in c])
def test_untyped_subagent_unscoped_pytest_refused(repo, free_mutex, real_verdict, command):
    result = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    assert "only coordinator:test-runner runs pytest" in _reason(result)


@pytest.mark.parametrize("command", [c for c in _PYTEST_SHAPES if "-k schema_validate" not in c])
def test_untyped_subagent_named_test_files_admitted(repo, free_mutex, real_verdict, monkeypatch, command):
    """A workflow-phase executor carries no agent_type; its run of named test files is a scoped run."""
    (repo / ".git").mkdir()
    _touch_record(monkeypatch, _TOUCHED_TEST)
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))


_R1_FILES = [
    "tests/install/test_gpu_sidecar_trellis_clone.py",
    "tests/gpu_sidecar/test_asset_paths.py",
    "tests/gpu_sidecar/test_c6_download_disk_gate.py",
    "tests/weights/test_r2_integrity.py",
    "tests/install/test_provision_hrn_env.py",
    "tests/install/test_provision_pixel3dmm.py",
    "tests/install/test_gnm_head_pin.py",
    "tests/install/test_doctor_probes_hrn_env.py",
    "tests/install/test_gpu_sidecar_resolve_python.py",
]
_PY = sys.executable.replace("\\", "/")
_EXPORT_RUN = "%s -m coordinator_core.ops.dispatch_emit.clean_overlay_verify --export-run --" % _PY


@pytest.fixture
def tests_at_root_repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    for rel in _R1_FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("def test_x():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    return tmp_path


@pytest.mark.parametrize("extra", [{}, {"agent_type": "coordinator:executor"}, {"agent_type": _TEST_RUNNER}])
def test_export_run_of_the_nine_r1_files_is_admitted_in_a_tests_at_root_layout(
    tests_at_root_repo, free_mutex, real_verdict, monkeypatch, extra
):
    _touch_record(monkeypatch)
    command = "%s %s -m pytest %s" % (_EXPORT_RUN, _PY, " ".join(_R1_FILES))
    out = _enveloped(guard.check)(_payload(command, tests_at_root_repo, agent_id=_AGENT_ID, extra=extra))
    assert out is None or out["hookSpecificOutput"]["permissionDecision"] != "deny"


@pytest.mark.parametrize("extra", [{}, {"agent_type": "coordinator:executor"}])
def test_executor_own_scoped_run_of_the_r1_files_is_admitted(
    tests_at_root_repo, free_mutex, real_verdict, monkeypatch, extra
):
    _touch_record(monkeypatch, *_R1_FILES)
    command = "%s -m pytest %s" % (_PY, " ".join(_R1_FILES))
    _assert_allowed(_enveloped(guard.check)(_payload(command, tests_at_root_repo, agent_id=_AGENT_ID, extra=extra)))


@pytest.mark.parametrize("command", [
    "%s -m pytest tests/" % _PY,
    "%s -m pytest tests/install" % _PY,
    "%s -m pytest" % _PY,
    "%s -m pytest -n 2 %s" % (_PY, _R1_FILES[0]),
])
def test_untyped_subagent_broad_or_worker_run_still_refused(
    tests_at_root_repo, free_mutex, real_verdict, monkeypatch, command
):
    _touch_record(monkeypatch, *_R1_FILES)
    out = _enveloped(guard.check)(_payload(command, tests_at_root_repo, agent_id=_AGENT_ID))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", [
    "Start-Process pytest -ArgumentList 'coordinator_core/frontmatter/tests/test_x.py'",
    "Start-Process pytest -ArgumentList '-k schema_validate'",
])
def test_subagent_start_process_pytest_refused(repo, free_mutex, real_verdict, command):
    payload = _payload(command, repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "PowerShell"
    assert "only coordinator:test-runner runs pytest" in _reason(_enveloped(guard.check)(payload))


def test_test_runner_touched_file_admitted_through_the_slot_wrapper(repo, free_mutex, real_verdict, monkeypatch):
    (repo / ".git").mkdir()
    _touch_record(monkeypatch, _TOUCHED_TEST)
    command = "pytest %s::test_case" % _TOUCHED_TEST
    out = _enveloped(guard.check)(
        _payload(command, repo, agent_id=_AGENT_ID, extra={"agent_type": _TEST_RUNNER}))
    assert out is not None
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "with-tier-t-slot" in json.dumps(hso)


@pytest.mark.parametrize("command", [
    "pytest coordinator_core/frontmatter/tests/test_other.py",
    "pytest coordinator_core/frontmatter/tests/test_x.py coordinator_core/frontmatter/tests/test_other.py::test_a",
])
def test_test_runner_untouched_target_is_admitted_with_an_advisory(
    repo, free_mutex, real_verdict, monkeypatch, capsys, command
):
    """A target missing from the touch record (a file a subagent wrote and committed) is recoverable work:
    the scope leg logs an advisory and admits, never denies."""
    (repo / ".git").mkdir()
    _touch_record(monkeypatch, _TOUCHED_TEST)
    out = _enveloped(guard.check)(
        _payload(command, repo, agent_id=_AGENT_ID, extra={"agent_type": _TEST_RUNNER}))
    assert out is None or out["hookSpecificOutput"]["permissionDecision"] != "deny"
    assert "not in this session's touched test files; scope leg allows" in capsys.readouterr().err


@pytest.mark.parametrize("command, fragment", [
    ("pytest -n 2 coordinator_core/frontmatter/tests/test_x.py", "-n workers refused"),
    # suite-shaped: the identity leg denies these before the scope leg is reached
    ("pytest coordinator_core/frontmatter/tests/", ""),
    ("pytest", ""),
    ("pytest -k schema_validate", ""),
])
def test_test_runner_outside_touched_scope_refused(repo, free_mutex, real_verdict, monkeypatch, command, fragment):
    (repo / ".git").mkdir()
    _touch_record(monkeypatch, _TOUCHED_TEST)
    out = _enveloped(guard.check)(
        _payload(command, repo, agent_id=_AGENT_ID, extra={"agent_type": _TEST_RUNNER}))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert fragment in _reason(out)


@pytest.mark.parametrize("extra", [{}, {"agent_id": _AGENT_ID, "agent_type": _TEST_RUNNER}])
def test_ceiling_refuses_a_scoped_run_for_every_caller(repo, free_mutex, real_verdict, monkeypatch, extra):
    from coordinator_core.bash_guards import _test_run_admission as adm

    (repo / ".git").mkdir()
    _touch_record(monkeypatch, _TOUCHED_TEST)
    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: "100 MB available, below the 4096 MB floor")
    out = _enveloped(guard.check)(_payload("pytest %s" % _TOUCHED_TEST, repo, extra=extra))
    assert "below the 4096 MB floor" in _reason(out)


def test_em_scoped_run_allowed_below_the_ceiling(repo, free_mutex, real_verdict):
    assert _enveloped(guard.check)(_payload("pytest %s" % _TOUCHED_TEST, repo)) is None


@pytest.mark.parametrize(
    "command",
    [
        "& pytest",
        "Set-Location C:\\repo; python3 -m pytest",
    ],
)
def test_subagent_powershell_spelled_suite_shaped_denied_same_as_bash(repo, free_mutex, command):
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert reason.startswith("Full-suite subagent runs are denied")


def test_subagent_powershell_tool_unscoped_suite_denied(repo, free_mutex):
    """The regression that matters: the harness's `PowerShell` tool must be
    inspected exactly like `Bash` — before the MATCHERS/`tool_name` widening
    this pinned, `payload["tool_name"] == "PowerShell"` sailed straight
    through every leg (identity, grant, mutex) unclassified."""
    payload = _payload("pytest", repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "PowerShell"
    reason = _reason(_enveloped(guard.check)(payload))
    assert reason.startswith("Full-suite subagent runs are denied")


def test_top_level_em_powershell_tool_unscoped_suite_denied_without_grant(grant_repo, free_mutex):
    """Same regression for the no-agent_id (top-level EM) grant leg: an
    unscoped suite command through the `PowerShell` tool must be denied
    exactly as the `Bash` tool is when the session holds no live Tier-U
    grant."""
    payload = _payload("pytest", grant_repo)
    payload["tool_name"] = "PowerShell"
    out = _enveloped(guard.check)(payload)
    assert out is not None


@pytest.mark.parametrize(
    "command",
    [
        "Start-Process python -ArgumentList '-m','pytest'",
        'Start-Process python -ArgumentList "-m","pytest"',
        "Start-Process -FilePath python -ArgumentList '-m','pytest'",
        "Start-Process python -ArgumentList '-m pytest'",
        "saps python -ArgumentList '-m','pytest'",
        "start python -ArgumentList '-m','pytest'",
        "Start-Process pytest",
        "Start-Process -FilePath pytest -ArgumentList 'coordinator_core/'",
    ],
)
def test_subagent_start_process_argumentlist_suite_shaped_denied(repo, free_mutex, command):
    """The measured bypass: `Start-Process ... -ArgumentList ...` must deny
    exactly as its un-wrapped equivalent (`python -m pytest`) already does,
    for both the cmdlet's full name and its `saps`/`start` aliases, single-
    and double-quoted array elements, a single unsplit `-ArgumentList`
    string, and `-FilePath` named explicitly vs. the bare positional form."""
    payload = _payload(command, repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "PowerShell"
    reason = _reason(_enveloped(guard.check)(payload))
    assert reason.startswith("Full-suite subagent runs are denied")


def test_top_level_em_start_process_argumentlist_unscoped_denied_without_grant(grant_repo, free_mutex):
    """Same regression for the top-level EM's grant leg: an unscoped suite
    command hidden behind `Start-Process -ArgumentList` must be denied
    exactly as `python -m pytest` already is when the session holds no live
    Tier-U grant."""
    payload = _payload("Start-Process python -ArgumentList '-m','pytest'", grant_repo)
    payload["tool_name"] = "PowerShell"
    assert _enveloped(guard.check)(payload) is not None


@pytest.mark.parametrize(
    "command",
    [
        "pytest coordinator_core/frontmatter/tests/test_x.py",
        "pytest coordinator_core/frontmatter/tests/test_x.py::test_case",
        "pytest -k schema_validate",
    ],
)
def test_subagent_start_process_argumentlist_scoped_reaches_later_legs(repo, free_mutex, command):
    """A `-ArgumentList` payload that is genuinely Tier T (node id, file
    path, `-k` filter) classifies like its un-wrapped form: with leg 0 admitting,
    no later leg denies it."""
    payload = _payload(
        "Start-Process pytest -ArgumentList '%s'" % command.split(" ", 1)[1],
        repo,
        agent_id=_AGENT_ID,
    )
    payload["tool_name"] = "PowerShell"
    _assert_allowed(_enveloped(guard.check)(payload))


def test_start_process_innocuous_command_allows_with_no_deny(repo, free_mutex):
    """`Start-Process notepad` (no runner named anywhere) must not start
    denying -- the argv-reconstruction fix is additive to what the
    classifier can SEE, never a blanket `Start-Process` deny."""
    payload = _payload("Start-Process notepad", repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "PowerShell"
    assert _enveloped(guard.check)(payload) is None


def test_start_process_unresolvable_target_does_not_crash(repo, free_mutex):
    """A `-ArgumentList` target built from a variable (`$target`) is not a
    literal this classifier can resolve, and must degrade to a plain
    allow/no-crash rather than raising -- the same fail-open-on-genuinely-
    unresolvable-input posture `_dialect.py`'s own docstring documents for
    command substitution generally."""
    payload = _payload("Start-Process $target -ArgumentList $args", repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "PowerShell"
    _enveloped(guard.check)(payload)


def test_subagent_testpaths_root_is_not_a_scope(repo, free_mutex):
    """`pytest coordinator_core/` looks scoped and is the entire suite."""
    reason = _reason(_enveloped(guard.check)(_payload("pytest coordinator_core/", repo, agent_id=_AGENT_ID)))
    assert "Detected:" in reason


@pytest.mark.parametrize("command", ["pytest coordinator/", "pytest .", "pytest coordinator_core"])
def test_subagent_testpaths_ancestor_is_not_a_scope(repo, free_mutex, command):
    assert _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)) is not None


# ---------------------------------------------------------------------------
# 2026-08-14 correction: `-k`/scoping-flag laundering of a testpaths-root
# positional (`pytest tests/ -k "expr"` still collects the whole suite to
# deselect it -- `-k` filters SELECTION, never COLLECTION). See
# `_classify_pytest`'s docstring and the module docstring's dated entry.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "command",
    [
        'pytest coordinator_core/ -k "expr"',
        "pytest coordinator_core/ --lf",
    ],
)
def test_testpaths_root_positional_with_scoping_flag_is_not_laundered(repo, free_mutex, command):
    """A name-pattern/selection flag alongside a whole-suite positional must
    not launder the invocation to Tier T -- this repo's own configured
    `testpaths` root (`coordinator_core/`) is the regression shape."""
    reason = _reason(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))
    assert "Detected:" in reason
    assert "filter selection, not collection" in reason
    assert "file::node" in reason


def test_a_suite_deny_with_no_selection_flag_carries_no_selection_note(repo, free_mutex):
    reason = _reason(_enveloped(guard.check)(_payload("pytest coordinator_core/", repo, agent_id=_AGENT_ID)))
    assert "filter selection, not collection" not in reason


def test_the_interpreters_dash_m_is_not_a_selection_flag(repo, free_mutex):
    reason = _reason(_enveloped(guard.check)(_payload("python -m pytest coordinator_core/", repo, agent_id=_AGENT_ID)))
    assert "Detected:" in reason
    assert "filter selection, not collection" not in reason


def test_python_dash_m_pytest_with_a_selection_flag_still_carries_the_note(repo, free_mutex):
    reason = _reason(_enveloped(guard.check)(
        _payload('python -m pytest coordinator_core/ -k "expr"', repo, agent_id=_AGENT_ID)))
    assert "filter selection, not collection" in reason


def test_bare_dash_k_with_no_positional_stays_tier_t(repo, free_mutex):
    """The BARE form (`-k` with no positional at all) is unaffected -- the
    flag-derived `scoped` bit still governs when there is nothing to
    launder."""
    _assert_allowed(_enveloped(guard.check)(_payload('pytest -k "expr"', repo, agent_id=_AGENT_ID)))


def test_dash_k_alongside_a_real_file_scope_stays_tier_t(repo, free_mutex):
    """A `-k` filter alongside a genuinely file-scoped positional is still
    Tier T -- only a testpaths-ROOT positional is suite-shaped. Uses a FILE
    (not directory) positional so DR-088 R9's separate directory-precision
    leg -- which denies a dispatched agent's directory arg regardless of
    Tier T -- does not confound this assertion."""
    command = 'pytest coordinator_core/frontmatter/tests/test_x.py -k "expr"'
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))


def test_compound_command_hiding_a_suite_run_denied(repo, free_mutex):
    out = _enveloped(guard.check)(
        _payload("cd /some/repo && python3 -m pytest 2>&1 | tee /tmp/log", repo, agent_id=_AGENT_ID)
    )
    assert _reason(out)


def test_wrapped_and_path_qualified_runner_denied(repo, free_mutex):
    out = _enveloped(guard.check)(_payload("CI=1 timeout 900 .venv/bin/pytest", repo, agent_id=_AGENT_ID))
    assert _reason(out)


def test_flag_operand_is_not_credited_as_a_scope(repo, free_mutex):
    """`-m <expr>` selects markers, not paths — its operand must never be
    mistaken for a positional scope argument."""
    out = _enveloped(guard.check)(_payload("pytest -m 'not cadence'", repo, agent_id=_AGENT_ID))
    assert _reason(out)


@pytest.mark.parametrize("command", ["Invoke-Pester", "invoke-pester", "Invoke-Pester -CI"])
def test_subagent_invoke_pester_unscoped_denied(repo, free_mutex, command):
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    assert _reason(out)


@pytest.mark.parametrize(
    "command",
    ["Invoke-Pester -Path tests/thing.tests.ps1", "Invoke-Pester -TestName 'my test'"],
)
def test_subagent_invoke_pester_scoped_allowed(repo, free_mutex, command):
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))


def test_subagent_invoke_pester_path_directory_denied(repo, free_mutex):
    """R9: a `-Path` argument naming a directory is not file/node-id
    precision -- denied for a dispatched subagent, same as the unscoped
    bare-`Invoke-Pester` case."""
    (repo / "tests").mkdir()
    out = _enveloped(guard.check)(
        _payload("Invoke-Pester -Path tests", repo, agent_id=_AGENT_ID)
    )
    assert _reason(out)


def test_em_invoke_pester_path_directory_needs_tier_u_grant(grant_repo, free_mutex):
    """A directory-scoped `Invoke-Pester -Path` run is Tier U (no configured
    Pester test command exists for this classifier to credit as Tier F), so
    the ordinary top-level EM grant leg must deny it with no live grant --
    before the fix this invocation reached neither the identity leg (no
    `agent_id`) nor the grant leg (`_classify_pester` reported it scoped) and
    fell straight through to allow."""
    (grant_repo / "tests").mkdir()
    out = _enveloped(guard.check)(_payload("Invoke-Pester -Path tests", grant_repo))
    reason = _reason(out)
    assert "Tier-U" in reason
    assert "authorization grant" in reason


def test_em_invoke_pester_path_directory_allowed_with_live_grant(grant_repo, free_mutex):
    (grant_repo / "tests").mkdir()
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    assert _enveloped(guard.check)(
        _payload("with-suite-mutex -- Invoke-Pester -Path tests", grant_repo)
    ) is None


def test_invoke_pester_path_file_argument_still_scoped(repo, free_mutex):
    """The positive control: a `-Path` value naming a FILE (not a directory)
    stays Tier T for both a subagent and an ungranted top-level EM -- this is
    the shape the fix must not widen the deny to."""
    (repo / "tests").mkdir()
    (repo / "tests" / "thing.tests.ps1").write_text("", encoding="utf-8")
    cmd = "Invoke-Pester -Path tests/thing.tests.ps1"
    _assert_allowed(_enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID)))
    assert _enveloped(guard.check)(_payload(cmd, repo)) is None


def test_invoke_pester_path_comma_separated_directory_denied(repo, free_mutex):
    """`-Path` accepts a comma-separated list (PowerShell `[string[]]`
    binding) -- a directory anywhere in the list must still be caught."""
    (repo / "tests").mkdir()
    (repo / "tests" / "thing.tests.ps1").write_text("", encoding="utf-8")
    (repo / "other").mkdir()
    cmd = "Invoke-Pester -Path tests/thing.tests.ps1,other"
    out = _enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID))
    assert _reason(out)


def test_invoke_pester_repeated_path_flag_directory_denied(repo, free_mutex):
    """`-Path` given more than once (repeated-flag `[string[]]` binding) --
    a directory in either occurrence must still be caught."""
    (repo / "tests").mkdir()
    (repo / "tests" / "thing.tests.ps1").write_text("", encoding="utf-8")
    (repo / "other").mkdir()
    cmd = "Invoke-Pester -Path tests/thing.tests.ps1 -Path other"
    out = _enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID))
    assert _reason(out)


def test_invoke_pester_fullnamefilter_stays_scoped_no_path_check(repo, free_mutex):
    """Pester's node-id-equivalent, `-FullNameFilter`, is a name filter, not
    a path -- it narrows unconditionally with no disk check needed, exactly
    like `-TestName`. Already correct before this fix; pinned here so a
    future change to `_PESTER_SCOPING_FLAGS` cannot silently regress it."""
    cmd = "Invoke-Pester -FullNameFilter '*my test*'"
    _assert_allowed(_enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID)))


def test_non_test_command_allowed(repo, free_mutex):
    _assert_allowed(_enveloped(guard.check)(_payload("git status --porcelain", repo, agent_id=_AGENT_ID)))
    _assert_allowed(_enveloped(guard.check)(_payload("ls coordinator_core/", repo, agent_id=_AGENT_ID)))


def test_heredoc_prose_mentioning_pytest_is_not_misread_as_an_invocation(repo, free_mutex):
    """A heredoc body is stdin DATA, never shell command text. Once the
    shared tokenizer started treating a bare newline as a segment boundary
    (2026-07-30, closing the multi-line-command bypass), a heredoc body
    written to disk via `cat <<EOF ... EOF` would fragment into its own
    per-line segments unless heredoc bodies are stripped before
    classification -- and a line of prose starting with `pytest` would then
    misclassify as a live suite invocation. `_segment_argvs` strips heredoc
    bodies first (mirroring `block_worktree_creation.check()`), so this
    stays allowed."""
    cmd = (
        "cat <<'EOF' > review.md\n"
        "pytest coordinator_core/tests\n"
        "EOF"
    )
    _assert_allowed(_enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID)))


@pytest.mark.parametrize("base", ["npm", "pnpm", "yarn", "bun"])
@pytest.mark.parametrize(
    "args",
    [
        ["test"],
        ["t"],
        ["run", "test"],
        ["run-script", "test"],
    ],
)
def test_classify_package_manager_script_shape_is_unscoped_no_args(repo, base, args):
    """A bare package-script invocation (no forwarded args at all) is
    unscoped for every base -- including ``bun``, since with nothing
    forwarded there is no real scope for ``_classify_js_runner`` to find
    either."""
    label = guard._classify_package_manager(base, args, [], str(repo))
    assert label == "%s test" % base


@pytest.mark.parametrize("base", ["npm", "pnpm", "yarn"])
@pytest.mark.parametrize(
    "args",
    [
        ["test", "--", "src/thing.test.js"],
        ["run", "test", "--", "src/thing.test.js"],
        ["run-script", "test", "--", "src/thing.test.js"],
    ],
)
def test_classify_package_manager_script_shape_is_unscoped_with_args(repo, base, args):
    """The bug this fixes: a package-script invocation stays unscoped
    REGARDLESS of trailing args, for every base except bun's bare-`test`
    carve-out (covered separately below) -- the package manager is not
    obliged to forward those args to the runner."""
    label = guard._classify_package_manager(base, args, [], str(repo))
    assert label == "%s test" % base


def test_classify_package_manager_bun_run_test_is_unscoped_like_the_others(repo):
    """`bun run test -- <path>` is the SCRIPT form (not bun's built-in
    runner) and takes the unconditional-unscoped path like the other three
    package managers, even with a real path forwarded."""
    (repo / "src").mkdir()
    (repo / "src" / "thing.test.js").write_text("", encoding="utf-8")
    label = guard._classify_package_manager(
        "bun", ["run", "test", "--", "src/thing.test.js"], [], str(repo)
    )
    assert label == "bun test"


def test_classify_package_manager_bun_direct_runner_stays_scope_aware(repo):
    """`bun test <path>` invokes bun's own built-in runner directly, with no
    forwarding layer to lose the path across -- it must still find the real
    scope and return None."""
    (repo / "src").mkdir()
    (repo / "src" / "thing.test.js").write_text("", encoding="utf-8")
    label = guard._classify_package_manager(
        "bun", ["test", "src/thing.test.js"], [], str(repo)
    )
    assert label is None


def test_is_package_script_label():
    assert guard._is_package_script_label("npm test")
    assert guard._is_package_script_label("pnpm test")
    assert not guard._is_package_script_label("bun")
    assert not guard._is_package_script_label("pytest")
    assert not guard._is_package_script_label("jest")


def test_deny_offers_direct_runner_invocation_for_package_script(repo, free_mutex):
    out = _enveloped(guard.check)(
        _payload("pnpm run test -- x.test.ts", repo, agent_id=_AGENT_ID)
    )
    reason = _reason(out)
    assert "pnpm exec vitest run" in reason


def test_deny_omits_package_script_offer_for_non_package_manager(repo, free_mutex):
    out = _enveloped(guard.check)(_payload("pytest", repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert "pnpm exec vitest run" not in reason


# ---------------------------------------------------------------------------
# tox/nox spelling-gap fix (2026-08-03) -- both `_RUNNER_PREFILTER_RE` and
# `_classify_tokens` bypassed BOTH the identity leg and the grant leg for a
# bare `tox`/`nox` invocation. Spec backlink: `_classify_tox_nox`'s own
# docstring, and the module docstring's 2026-08-03 classifier-correction
# note.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "command",
    [
        "tox",
        "tox -e py311",
        "tox -e py311,py312",
        "tox -- tests/test_x.py",
        "nox",
        "nox -s tests",
        "nox -s tests -- tests/test_x.py::test_case",
    ],
)
def test_classify_tox_nox_always_unscoped(command):
    """No shape of `tox`/`nox` -- bare, environment-scoped, or with a `--`
    posargs tail naming a real test file/node-id -- classifies as anything
    but unscoped. Environment/session selection is not a DR-088 Tier-T
    scope, and posargs-forwarding reliability is unverified (same class of
    risk as the pnpm arg-forwarding fix)."""
    matches = guard.classify_command(command)
    assert [m.tier for m in matches] == ["U"]


@pytest.mark.parametrize("command", ["tox", "tox -e py311", "nox", "nox -s tests"])
def test_subagent_tox_nox_denied(repo, free_mutex, command):
    """Layer-3 identity-leg regression: before the fix, neither runner was
    in the prefilter at all, so a dispatched subagent's bare `tox`/`nox`
    skipped this guard entirely -- no classification, no identity deny."""
    out = _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert reason.startswith("Full-suite subagent runs are denied")


@pytest.mark.parametrize("command", ["tox", "nox"])
def test_em_tox_nox_needs_tier_u_grant(grant_repo, free_mutex, command):
    """Tier-F/U grant-check-leg regression: before the fix, the top-level
    EM's `tox`/`nox` invocation never reached the grant leg at all -- it was
    silently allowed with no grant, no record, and no deny."""
    out = _enveloped(guard.check)(_payload(command, grant_repo))
    reason = _reason(out)
    assert "Tier-U" in reason
    assert "authorization grant" in reason


@pytest.mark.parametrize("command", ["tox", "nox"])
def test_em_tox_nox_allowed_with_live_grant(grant_repo, free_mutex, command):
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    assert _enveloped(guard.check)(
        _payload("with-suite-mutex -- " + command, grant_repo)
    ) is None


def test_runner_prefilter_matches_tox_and_nox():
    """Negative-spec pin for the actual bypass mechanism: a future narrowing
    of `_RUNNER_PREFILTER_RE` that drops either token must fail loudly here,
    not silently reopen the whole-guard skip these two runners had."""
    assert guard._RUNNER_PREFILTER_RE.search("tox")
    assert guard._RUNNER_PREFILTER_RE.search("nox")


def test_runner_recognized_true_for_tox_and_nox():
    assert guard._runner_recognized(["tox"])
    assert guard._runner_recognized(["nox", "-s", "tests"])


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest $FILES",
        'python -m pytest "$env:FILES"',
        "pytest ${FILES}",
    ],
)
def test_variable_held_path_operand_remediation_names_the_friction(command):
    """Item 5.1 (cross-repo/archive/2026-09-11-coordinator-content-repo-em-suite-guard-
    and-emit-preamble-frictions.md): the classification is unchanged --
    a variable-held path list still classifies Tier U, correctly, since
    this guard cannot see inside a variable -- but the remediation used to
    read as "scope this to what was actually touched", which is exactly
    what the caller believed it had done. One line closes the friction."""
    matches = guard.classify_command(command)
    assert [m.tier for m in matches] == ["U"]
    assert "held in a variable" in matches[0].remediation
    assert "name the paths literally" in matches[0].remediation.lower()


def test_bare_unscoped_command_remediation_has_no_variable_note():
    """Negative case: an ordinary unscoped command (no variable-shaped
    operand at all) must not gain the new line -- it would misdirect a
    caller whose breadth, not a variable, is the actual problem."""
    matches = guard.classify_command("pytest")
    assert [m.tier for m in matches] == ["U"]
    assert "variable" not in matches[0].remediation


def test_has_variable_path_operand_does_not_match_embedded_reference():
    """Anchored to the WHOLE token: a variable reference embedded inside a
    larger literal (`tests/$SUITE/`) is a different, unaddressed shape --
    see `_has_variable_path_operand`'s own docstring."""
    assert not guard._has_variable_path_operand(["pytest", "tests/$SUITE/"])
    assert guard._has_variable_path_operand(["pytest", "$FILES"])
    assert guard._has_variable_path_operand(["pytest", "${FILES}"])
    assert guard._has_variable_path_operand(["pytest", "$env:FILES"])


@pytest.mark.parametrize("command", ["npx vitest run $FILES", "FILES=$(git ls-files); npx vitest run $FILES"])
def test_subagent_deny_names_a_variable_held_path_list(repo, command):
    """A test-runner leg handing vitest its files through `$FILES` was denied
    as a full suite with no reason it could act on, and reported tests run: 0."""
    result = _enveloped(guard.check)(_payload(command, repo, agent_id="agent-1"))
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "held in a variable" in reason and "Name the paths literally" in reason


@pytest.mark.parametrize("agent_id", [None, "agent-1"])
@pytest.mark.parametrize("command", [
    "python -m pytest -q -p no:cacheprovider $(cat $TEMP/f.txt) tests/test_a.py",
    "pytest `cat f.txt` tests/test_a.py",
    "cat f.txt | xargs pytest -q",
    "xargs -a f.txt python -m pytest",
])
def test_opaque_pytest_path_source_is_refused_naming_the_literal_form(repo, command, agent_id):
    result = _enveloped(guard.check)(_payload(command, repo, agent_id=agent_id))
    reason = _reason(result)
    assert "cannot be counted" in reason and "literally" in reason


@pytest.mark.parametrize("command", [
    "pytest tests/test_a.py::test_one",
    "pytest -k \"$EXPR\" tests/test_a.py",
    "pytest --junitxml=$OUT tests/test_a.py",
])
def test_literal_pytest_paths_are_not_refused_as_opaque(repo, command):
    assert guard._opaque_pytest_path_source(guard._segment_argvs(command)) is None
    assert _enveloped(guard.check)(_payload(command, repo)) is None


@pytest.mark.parametrize("command", [
    "git ls-files | xargs grep -l pytest",
    "xargs -n 1 echo pytest",
    "xargs --max-args 1 echo pytest",
])
def test_xargs_that_does_not_launch_pytest_is_not_opaque(command):
    assert guard._opaque_pytest_path_source(guard._segment_argvs(command)) is None


def test_xargs_long_value_flag_does_not_hide_a_pytest_launch():
    argvs = guard._segment_argvs("xargs --max-args 1 pytest -q")
    assert guard._opaque_pytest_path_source(argvs) == "xargs"


def test_literal_bound_non_scope_denies_without_the_variable_note(repo):
    """A variable bound to a testpaths root resolves to that literal word, so
    the deny is about breadth, not about a variable the guard could not see."""
    result = _enveloped(guard.check)(_payload("FILES=coordinator_core; pytest $FILES", repo, agent_id="agent-1"))
    reason = _reason(result)
    assert "held in a variable" not in reason


@pytest.fixture
def literal_repo(tmp_path, monkeypatch):
    """A tmp repo whose ``testpaths`` is ``tests`` with two unit test files."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    unit = tmp_path / "tests" / "unit"
    unit.mkdir(parents=True)
    (unit / "test_a.py").write_text("", encoding="utf-8")
    (unit / "test_b.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)
    return tmp_path


_LITERAL_ALLOWED = [
    'for f in tests/unit/test_a.py tests/unit/test_b.py; do python -m pytest "$f" -q; done',
    'FILES="tests/unit/test_a.py tests/unit/test_b.py"; python -m pytest $FILES',
    'FILES="tests/unit/test_a.py"; for f in $FILES; do pytest "$f"; done',
    'F=tests/unit/test_a.py && python -m pytest $F',
]

_LITERAL_DENIED = [
    'for f in tests; do python -m pytest "$f"; done',
    'for f in .; do pytest "$f"; done',
    'for f in $(git ls-files); do python -m pytest "$f"; done',
    "for f in `ls tests`; do pytest $f; done",
    'for f in tests/*.py; do pytest "$f"; done',
    "FILES=tests/unit/test_a.py pytest $FILES",
    "FILES=tests/unit/test_a.py; FILES=tests; pytest $FILES",
    "while true; do pytest; done",
    "if true; then python -m pytest; fi",
    "! pytest",
    "for f in tests/unit/test_a.py; do python -m pytest; done",
    'for f in tests tests/unit/test_a.py; do pytest "$f"; done',
    'for f in . tests/unit/test_a.py; do pytest "$f"; done',
    'FILES="tests tests/unit/test_a.py"; for f in $FILES; do pytest "$f"; done',
    "false && F=tests/unit/test_a.py; pytest $F",
    "true || F=tests/unit/test_a.py; pytest $F",
    "false && for f in tests/unit/test_a.py; do pytest $f; done",
    "F=tests/unit/test_a.py & pytest $F",
    "F=tests/unit/test_a.py | cat; pytest $F",
]


@pytest.mark.parametrize("command", _LITERAL_ALLOWED)
def test_subagent_literal_same_command_path_list_is_allowed(literal_repo, command):
    _assert_allowed(_enveloped(guard.check)(_payload(command, literal_repo, agent_id="agent-1")))


@pytest.mark.parametrize("command", _LITERAL_DENIED)
def test_subagent_broad_loop_or_unbound_variable_is_denied(literal_repo, command):
    _reason(_enveloped(guard.check)(_payload(command, literal_repo, agent_id="agent-1")))


def test_unbound_variable_keeps_tier_u_and_the_variable_note(literal_repo):
    matches = guard.classify_command("python -m pytest $FILES", cwd=str(literal_repo))
    assert [m.tier for m in matches] == ["U"]
    assert guard._VARIABLE_PATH_OPERAND_NOTE in matches[0].remediation


def test_literal_binding_adds_no_spawn_and_bounded_process_time(literal_repo, monkeypatch):
    import time

    def _boom(*a, **k):
        raise AssertionError("guard path must not spawn")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    commands = _LITERAL_ALLOWED + _LITERAL_DENIED

    def _per_call():
        samples = []
        for _ in range(20):
            t0 = time.process_time()
            for c in commands:
                _enveloped(guard.check)(_payload(c, literal_repo, agent_id="agent-1"))
            samples.append((time.process_time() - t0) / len(commands))
        return sorted(samples)[len(samples) // 2]

    _enveloped(guard.check)(_payload(commands[0], literal_repo, agent_id="agent-1"))
    bound = _per_call()
    monkeypatch.setattr(guard, "bind_literal_operands", lambda argvs, joiners=None: [list(a) for a in argvs])
    monkeypatch.setattr(guard, "bind_literal_iterations", lambda argvs, joiners=None: [[list(a)] for a in argvs])
    unbound = _per_call()
    assert bound - unbound < 0.002


def test_mutex_holder_key_matches_resource_key_without_ancestor_walk(tmp_path, monkeypatch):
    from coordinator_core.testing import suite_admission

    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    assert suite_admission.resource_key_at_root(tmp_path) == suite_admission.resource_key(sub)

    seen = []
    monkeypatch.setattr(suite_admission, "holder_for", lambda key: seen.append(key) or None)
    monkeypatch.setattr(
        suite_admission, "_worktree_root", lambda p: (_ for _ in ()).throw(AssertionError("walk"))
    )
    assert guard._mutex_holder(str(sub)) is None
    assert seen == [suite_admission.resource_key_at_root(str(tmp_path))]


def test_mutex_holder_still_reports_a_live_holder_on_its_own_worktree(tmp_path, monkeypatch):
    from coordinator_core.testing import suite_admission

    (tmp_path / ".git").mkdir()
    other = {"pid": 1, "owner": "o", "cmd": "c", "resource": "r", "legacy": False}
    monkeypatch.setattr(suite_admission, "holder_for", lambda key: other)
    assert guard._mutex_holder(str(tmp_path)) == other


def test_tier_t_occupancy_takes_no_cpu_load_sample_and_counts_held_slots(tmp_path, monkeypatch):
    from coordinator_core.telemetry import host_sampler

    def _boom():
        raise AssertionError("guard path must not sample CPU load")

    monkeypatch.setattr(host_sampler, "read_load", _boom)
    taken, cap = guard._tier_t_occupancy()
    assert taken == 0 and cap >= 1

    from coordinator_core.testing import tier_t_slots, suite_mutex

    path = tier_t_slots.slot_path(0)
    path.mkdir(parents=True)
    monkeypatch.setattr(suite_mutex, "holder", lambda *, path=None: {"pid": 1, "owner": "o"})
    monkeypatch.setattr(tier_t_slots, "_holder_of", lambda p: {"pid": 1, "owner": "o"})
    assert guard._tier_t_occupancy()[0] == 1


def test_subagent_deny_of_plain_breadth_has_no_variable_note(repo):
    result = _enveloped(guard.check)(_payload("npx vitest run", repo, agent_id="agent-1"))
    assert "variable" not in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_top_level_em_allowed_when_mutex_free(repo, free_mutex):
    assert _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)) is None


def test_top_level_em_denied_when_mutex_held(repo, held_mutex):
    reason = _reason(_enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)))
    assert reason.startswith("Wait for the in-flight suite run")
    assert "4242" in reason
    assert "em-session-abc" in reason
    assert "2026-07-23T10:00:00Z" in reason


def test_mutex_deny_names_a_wait_command_the_guards_allow(repo, held_mutex):
    """The refusal's wait command must itself pass this guard, or the caller is
    pushed back to a raw pid poll that another guard denies."""
    reason = _reason(_enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)))
    assert "with-suite-mutex --wait" in reason
    assert _enveloped(guard.check)(_payload("with-suite-mutex --wait", repo)) is None


def test_scoped_run_allowed_even_when_mutex_held(repo, held_mutex):
    cmd = "pytest coordinator_core/frontmatter/tests/test_x.py"
    assert _enveloped(guard.check)(_payload(cmd, repo)) is None


def _boom(*_a, **_k):
    raise RuntimeError("mutex backend unavailable")


def test_mutex_leg_fails_open_when_module_lacks_holder(repo, monkeypatch):
    """The mutex module is a sibling workstream; a partially-landed or absent
    one must degrade to "nobody holds it", never block every test command."""
    from coordinator_core.testing import suite_admission, suite_mutex

    monkeypatch.delattr(suite_admission, "holder_for")
    monkeypatch.delattr(suite_mutex, "holder")
    assert guard._mutex_holder(str(repo)) is None
    assert _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)) is None


def test_mutex_leg_fails_open_when_holder_raises(repo, monkeypatch):
    from coordinator_core.testing import suite_admission, suite_mutex

    monkeypatch.setattr(suite_admission, "holder_for", _boom)
    monkeypatch.setattr(suite_mutex, "holder", _boom)
    assert _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", repo)) is None


def test_subagent_leg_denies_even_when_mutex_raises(repo, monkeypatch):
    """Fail-open applies to the MUTEX leg only; identity stays fail-closed."""
    from coordinator_core.testing import suite_admission, suite_mutex

    monkeypatch.setattr(suite_admission, "holder_for", _boom)
    monkeypatch.setattr(suite_mutex, "holder", _boom)
    assert _enveloped(guard.check)(_payload("pytest", repo, agent_id=_AGENT_ID)) is not None


@pytest.fixture
def two_worktrees(tmp_path, monkeypatch):
    """Settings home sandboxed; two fake worktrees under it; ``suite_mutex`` real."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    trees = []
    for name in ("alpha", "beta"):
        tree = tmp_path / name
        (tree / ".git").mkdir(parents=True)
        trees.append(tree)
    return trees


def _hold(resource_tree):
    from coordinator_core.testing import suite_admission, suite_mutex

    resource = suite_admission.resource_key(resource_tree)[0]
    assert suite_mutex.acquire("peer-owner", "peer-suite", path=suite_mutex.lock_path(resource))
    return lambda: suite_mutex.release("peer-owner", path=suite_mutex.lock_path(resource))


def test_mutex_holder_on_another_worktree_is_not_a_holder(two_worktrees):
    alpha, beta = two_worktrees
    release = _hold(beta)
    try:
        assert guard._mutex_holder(str(alpha)) is None
        assert guard._mutex_holder(str(alpha / "sub")) is None
    finally:
        release()


def test_mutex_holder_on_the_commands_own_worktree_denies_with_the_wait_remedy(
    two_worktrees, monkeypatch
):
    alpha, beta = two_worktrees
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(alpha))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    release = _hold(alpha)
    try:
        holder = guard._mutex_holder(str(alpha))
        assert holder is not None and holder["owner"] == "peer-owner" and holder["legacy"] is False
        reason = _reason(_enveloped(guard.check)(_payload("with-suite-mutex -- pytest", alpha)))
        assert "with-suite-mutex --wait" in reason and "peer-owner" in reason
    finally:
        release()
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    release = _hold(beta)
    try:
        assert _enveloped(guard.check)(_payload("with-suite-mutex -- pytest", alpha)) is None
    finally:
        release()


def test_legacy_machine_wide_holder_still_denies_every_worktree(two_worktrees):
    from coordinator_core.testing import suite_mutex

    alpha, _beta = two_worktrees
    assert suite_mutex.acquire("legacy-peer", "legacy-suite")
    try:
        holder = guard._mutex_holder(str(alpha))
        assert holder is not None and holder["legacy"] is True
    finally:
        suite_mutex.release("legacy-peer")


def test_mutex_holder_falls_back_to_the_legacy_holder_when_holder_for_fails(
    two_worktrees, monkeypatch
):
    from coordinator_core.testing import suite_admission, suite_mutex

    alpha, _beta = two_worktrees
    monkeypatch.setattr(suite_admission, "holder_for", _boom)
    monkeypatch.setattr(suite_mutex, "holder", lambda **_k: {"owner": "legacy-fallback", "pid": 1})
    assert guard._mutex_holder(str(alpha))["owner"] == "legacy-fallback"
    monkeypatch.setattr(suite_mutex, "holder", _boom)
    assert guard._mutex_holder(str(alpha)) is None


def test_bare_tier_u_em_command_denied_naming_wrapped_form(grant_repo, free_mutex):
    """AC (bare Tier-U): a granted EM's bare, unscoped ``pytest`` is denied
    -- naming the wrapped form of the EXACT command the caller typed."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "python3 -m pytest -q"
    out = _enveloped(guard.check)(_payload(cmd, grant_repo))
    reason = _reason(out)
    assert "with-suite-mutex -- " + cmd in reason


def test_wrapped_tier_u_em_command_allowed(grant_repo, free_mutex):
    """AC (wrapped): the identical command, routed through
    ``with-suite-mutex --``, clears this leg."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "with-suite-mutex -- python3 -m pytest -q"
    assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None


@pytest.mark.parametrize("wrapper", [
    "with-suite-mutex",
    "./coordinator/bin/with-suite-mutex",
    "coordinator/bin/with-suite-mutex",
    "with-suite-mutex.cmd",
    "with-suite-mutex.ps1",
    "C:\\repo\\coordinator\\bin\\with-suite-mutex.cmd",
])
def test_wrapper_spellings_all_recognized(grant_repo, free_mutex, wrapper):
    """Every legitimate spelling -- bare, relative/absolute path, and the
    .cmd/.ps1 shims (both path separators) -- clears the leg."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "%s -- pytest" % wrapper
    assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None


def test_wrapper_leg_accepts_direct_form_not_only_bash_c(grant_repo, free_mutex):
    """Issue #86.4: the wrapper leg accepts the DIRECT ``with-suite-mutex --
    python3 -m pytest ...`` shape, not only a ``with-suite-mutex -- bash -c
    '<payload>'`` re-exec shape -- both are valid and neither is
    privileged over the other by this leg."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    direct = "with-suite-mutex -- python3 -m pytest -m 'not cadence'"
    via_bash_c = "with-suite-mutex -- bash -c 'python3 -m pytest -m \"not cadence\"'"
    assert _enveloped(guard.check)(_payload(direct, grant_repo)) is None
    assert _enveloped(guard.check)(_payload(via_bash_c, grant_repo)) is None


def test_wrapper_leg_denial_names_the_accepted_wrapped_form(grant_repo, free_mutex):
    """Issue #86.4: a refusal on this leg names the accepted shape (the
    caller's own command, wrapped) rather than asserting a single literal
    ``bash -c`` shape is the only one accepted."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "python3 -m pytest -q"
    reason = _reason(_enveloped(guard.check)(_payload(cmd, grant_repo)))
    assert "with-suite-mutex -- " + cmd in reason
    assert "bash -c" not in reason


def test_ungranted_wrapped_suite_run_allows_with_advisory_naming_no_pm(grant_repo, free_mutex):
    """An UNGRANTED caller running a wrapped suite is allowed with an advisory
    toward scoped runs; the advisory routes nowhere to a PM, and the bare
    (unwrapped) twin still denies on the wrapper leg carrying the same advisory."""
    cmd = "with-suite-mutex -- pytest"
    out = _enveloped(guard.check)(_payload(cmd, grant_repo))
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    text = hso["additionalContext"]
    assert "authorization grant" in text
    assert "Route this through the suite mutex" not in text
    assert "PM" not in text
    assert "grant pm" not in text
    bare = _reason(_enveloped(guard.check)(_payload("pytest", grant_repo)))
    assert "Route this through the suite mutex" in bare
    assert "authorization grant" in bare
    assert "grant pm" not in bare


def test_wrapper_leg_never_fires_for_a_subagent(grant_repo, free_mutex):
    """A dispatched subagent's bare Tier-U command is denied on IDENTITY,
    never told to wrap it -- that would read as an invitation to run the
    suite anyway."""
    out = _enveloped(guard.check)(_payload("pytest", grant_repo, agent_id=_AGENT_ID))
    reason = _reason(out)
    assert reason.startswith("Full-suite subagent runs are denied")
    assert "with-suite-mutex" not in reason


def test_wrapper_leg_never_fires_for_tier_t(repo, free_mutex):
    """A scoped (Tier T) command is unaffected by this leg -- for the
    granted EM and for a subagent alike."""
    cmd = "pytest coordinator_core/frontmatter/tests/test_x.py"
    assert _enveloped(guard.check)(_payload(cmd, repo)) is None
    _assert_allowed(_enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID)))


def test_wrapper_leg_runs_before_mutex_leg(grant_repo, held_mutex):
    """A bare (unwrapped) granted Tier-U command hits the WRAPPER deny, not
    the mutex deny -- even while the mutex is held."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    out = _enveloped(guard.check)(_payload("pytest", grant_repo))
    reason = _reason(out)
    assert "Route this through the suite mutex" in reason
    assert "Wait for the in-flight suite run" not in reason


def test_wrapper_leg_rejects_decoy_wrap_of_a_no_op_segment(grant_repo, free_mutex):
    """``_command_wrapped_in_suite_mutex`` formerly
    asked "is ANY segment of the chained command wrapped", not "is the
    segment that actually invokes the suite wrapped". A granted EM could
    wrap an inert decoy segment (``true``) and run the real ``pytest``
    invocation two segments over completely bare, holding no mutex --
    the exact hazard the WRAPPER leg exists to close. This must still deny,
    naming the wrapped form of the REAL command, not the decoy."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "with-suite-mutex -- true && python -m pytest"
    out = _enveloped(guard.check)(_payload(cmd, grant_repo))
    reason = _reason(out)
    assert "Route this through the suite mutex" in reason
    assert "Detected: python -m pytest" in reason


def _grant(grant_repo):
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )


@pytest.mark.parametrize(
    "cmd",
    [
        "with-suite-mutex -- zsh -c 'cd x && python3.13 -m pytest tests/'",
        "with-suite-mutex -- bash -c 'cd x; pytest'",
        "with-suite-mutex --owner-label gate -- sh -c 'true && python -m pytest'",
        "with-suite-mutex -- zsh -c 'python3.13 -m pytest'",
        "with-suite-mutex -- zsh -c 'cd x && bash -c \"cd y && pytest\"'",
        "zsh -c 'cd x && with-suite-mutex -- pytest'",
    ],
)
def test_wrapper_leg_accepts_a_suite_mutex_held_shell_c_body(grant_repo, free_mutex, cmd):
    _grant(grant_repo)
    assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "zsh -c 'with-suite-mutex -- true && python -m pytest'",
        "zsh -c 'cd x && pytest'",
        "with-suite-mutex -- true && zsh -c 'cd x && pytest'",
        "with-suite-mutex -- true && python -m pytest tests/",
    ],
)
def test_wrapper_leg_still_denies_a_shell_c_body_the_mutex_does_not_hold(
    grant_repo, free_mutex, cmd
):
    _grant(grant_repo)
    reason = _reason(_enveloped(guard.check)(_payload(cmd, grant_repo)))
    assert "Route this through the suite mutex" in reason


@pytest.mark.parametrize(
    "cmd",
    [
        "with-suite-mutex -- true && python -m pytest",
        "with-suite-mutex --wait -- true && pytest",
        "FOO=1 with-suite-mutex -- true && pytest",
        "pytest",
        "cd x && pytest",
    ],
)
def test_wrapper_remedy_never_doubles_the_wrapper(grant_repo, free_mutex, cmd):
    _grant(grant_repo)
    reason = _reason(_enveloped(guard.check)(_payload(cmd, grant_repo)))
    assert "Route this through the suite mutex" in reason
    assert "with-suite-mutex -- with-suite-mutex" not in reason
    assert "with-suite-mutex -- FOO=1 with-suite-mutex" not in reason
    if cmd.startswith(("with-suite-mutex", "FOO=1")):
        bare = cmd.split("&& ", 1)[1]
        assert "with-suite-mutex -- %s\n" % bare in reason
    else:
        assert "with-suite-mutex -- %s\n" % cmd in reason


_BROAD_M = "-m 'not cadence and not complete and not pending_fix and not designed_red'"


def test_granted_broad_run_wrapper_deny_carries_no_selection_note(grant_repo, free_mutex):
    _grant(grant_repo)
    reason = _reason(_enveloped(guard.check)(_payload("pytest coordinator_core/ " + _BROAD_M, grant_repo)))
    assert "Route this through the suite mutex" in reason
    assert "filter selection, not collection" not in reason


def test_granted_broad_run_mutex_deny_carries_no_selection_note(grant_repo, held_mutex):
    _grant(grant_repo)
    cmd = "with-suite-mutex -- pytest coordinator_core/ " + _BROAD_M
    reason = _reason(_enveloped(guard.check)(_payload(cmd, grant_repo)))
    assert "Wait for the in-flight suite run" in reason
    assert "filter selection, not collection" not in reason


def test_ungranted_and_subagent_broad_runs_keep_the_selection_note(grant_repo, free_mutex):
    cmd = "pytest coordinator_core/ " + _BROAD_M
    sub = _reason(_enveloped(guard.check)(_payload(cmd, grant_repo, agent_id=_AGENT_ID)))
    assert "filter selection, not collection" in sub
    ungranted = _reason(_enveloped(guard.check)(_payload("pytest coordinator_core/ -k expr", grant_repo)))
    assert "filter selection, not collection" in ungranted


def test_wrapper_leg_still_allows_a_legitimately_chained_wrap(grant_repo, free_mutex):
    """A real chained command (a benign ``cd`` ahead of the wrapped suite
    invocation) must keep working -- the decoy fix must not regress this."""
    _write_live_session(grant_repo, _GRANT_SID)
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
    )
    cmd = "cd . && with-suite-mutex -- pytest"
    assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None


# ---------------------------------------------------------------------------
# Identity keying: presence of the TOP-LEVEL agent_id, nothing else
# ---------------------------------------------------------------------------

def test_nested_tool_response_agent_id_is_not_an_identity(repo, free_mutex):
    """A nested ``tool_response.agent_id`` must not false-positive a main-loop
    call — only the top-level key is an identity."""
    payload = _payload(
        "with-suite-mutex -- pytest", repo,
        extra={"tool_response": {"agent_id": _AGENT_ID}},
    )
    assert _enveloped(guard.check)(payload) is None


def test_empty_agent_id_is_not_a_subagent(repo, free_mutex):
    assert _enveloped(guard.check)(
        _payload("with-suite-mutex -- pytest", repo, agent_id="")
    ) is None
    assert _enveloped(guard.check)(
        _payload("with-suite-mutex -- pytest", repo, agent_id="   ")
    ) is None


def test_workflow_shaped_agent_id_denied_without_any_backpointer(repo, free_mutex):
    """Presence-keying, not type-keying: a Workflow-phase agent has no
    dispatched-agents.txt row, so a type-keyed guard would exempt it."""
    assert _enveloped(guard.check)(_payload("pytest", repo, agent_id="a" + "0f1e2d3c4b5a6978")) is not None


def test_override_env_never_allows_a_subagent(repo, free_mutex, monkeypatch):
    monkeypatch.setenv(guard._OVERRIDE_ENV_VAR, "1")
    assert _enveloped(guard.check)(_payload("pytest", repo, agent_id=_AGENT_ID)) is not None


def test_override_env_still_disarms_the_em(repo, free_mutex, monkeypatch):
    monkeypatch.setenv(guard._OVERRIDE_ENV_VAR, "0")
    assert _enveloped(guard.check)(_payload("pytest", repo)) is not None
    monkeypatch.setenv(guard._OVERRIDE_ENV_VAR, "1")
    assert _enveloped(guard.check)(_payload("pytest", repo)) is None


def test_non_bash_tool_allowed(repo, free_mutex):
    payload = _payload("pytest", repo, agent_id=_AGENT_ID)
    payload["tool_name"] = "Write"
    assert _enveloped(guard.check)(payload) is None


def test_malformed_payload_allowed(repo, free_mutex):
    assert _enveloped(guard.check)({"tool_name": "Bash"}) is None
    assert _enveloped(guard.check)({"tool_name": "Bash", "tool_input": {}}) is None
    assert _enveloped(guard.check)({"tool_name": "Bash", "tool_input": {"command": ""}}) is None


def test_configured_cmd_leg_reuses_the_canonical_resolver(repo, free_mutex, monkeypatch):
    """A command the generic classifier would allow is still denied when it
    reproduces a configured tier verbatim."""
    configured = "pytest coordinator_core/frontmatter/tests/test_x.py"
    monkeypatch.setattr(
        guard, "_configured_test_cmds",
        lambda root: [guard.ConfiguredCmd("fast_test_cmd", configured, 0)],
    )
    assert guard._classify_tokens(
        guard._tokens(configured), ["coordinator_core"], str(repo)
    ) is None
    out = _enveloped(guard.check)(_payload(configured, repo, agent_id=_AGENT_ID))
    assert "configured fast_test_cmd" in _reason(out)


def test_configured_cmd_leg_ignores_unrelated_commands(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(
        guard,
        "_configured_test_cmds",
        lambda root: [guard.ConfiguredCmd(
            "fast_test_cmd", "pytest coordinator_core/frontmatter/tests/test_x.py", 0
        )],
    )
    other = "pytest coordinator_core/bash_guards/tests/test_y.py"
    _assert_allowed(_enveloped(guard.check)(_payload(other, repo, agent_id=_AGENT_ID)))


def test_configured_cmd_leg_degrades_silently_without_a_resolver(tmp_path):
    assert guard._configured_test_cmds(str(tmp_path)) == []
    assert guard._configured_test_cmds(None) == []


def test_matches_configured_cmd_does_not_raise_on_malformed_configured():
    assert guard._matches_configured_cmd(
        [["pytest", "coordinator_core"]], "/some/repo/root"
    ) is None


def test_classify_command_core_does_not_raise_on_malformed_configured():
    matches = guard._classify_command_core(
        "pytest coordinator_core", None, [], "/some/repo/root"
    )
    assert isinstance(matches, list)


def test_classify_command_core_chained_fast_test_cmd_classifies_both_segments_as_tier_f():
    """Regression (2026-07-25 cockpit Tier-F-unreachable report), UPDATED
    2026-07-25 for R1 (cross-repo/inbox/2026-07-25-coordinator-content-repo-em-validate-
    tier-u-shape-ruling.md): with ``fast_test_cmd`` chained (``pnpm run
    typecheck && pnpm run test``) and invoked verbatim, BOTH segments are
    matched by the configured-cmd containment leg (not just the trailing
    ``pnpm run test`` segment the generic classifier alone would see).
    Originally this test asserted both classified Tier F unconditionally
    -- that was the classify-by-key bug R1 closed. Per-segment shape now
    decides: ``pnpm run typecheck`` is not itself suite-shaped (the
    generic classifier's ``_classify_package_manager`` only recognizes a
    ``test``-named script), so its shape is "scoped" in the narrow sense
    of "not a runner invocation at all" and it classifies Tier F.
    ``pnpm run test`` HAS no scope-narrowing shape this classifier
    understands (unlike pytest's file/dir/node-id args) -- it is always
    the unscoped-runner shape -- so it now correctly classifies Tier U,
    not Tier F, even though it verbatim-matches the configured
    fast_test_cmd. The segment-set containment matching itself (both
    segments recognized as belonging to the one chained configured
    command) is still exercised here and still correct -- only the
    resulting per-segment TIER changed."""
    chained = "pnpm run typecheck && pnpm run test"
    matches = guard._classify_command_core(
        chained, None, [], [guard.ConfiguredCmd("fast_test_cmd", chained, 0)]
    )
    assert len(matches) == 2
    by_text = {m.matched_text: m.tier for m in matches}
    assert by_text["pnpm run typecheck"] == "F"
    assert by_text["pnpm run test"] == "U"


def test_classify_command_core_explicit_tie_classifies_tier_u():
    """A repo that EXPLICITLY declares full_test_cmd identical to
    fast_test_cmd (resolver rc=0 for both -- not the rc=3 fallback) still
    classifies Tier U, deliberately (DR-088's unscoped-runner-invocation
    disjunct) -- see ``ConfiguredCmd``'s docstring and the tie-break comment
    in ``_classify_command_core``."""
    cmd = "python3 -m pytest coordinator_core/"
    matches = guard._classify_command_core(
        cmd, None, [],
        [
            guard.ConfiguredCmd("fast_test_cmd", cmd, 0),
            guard.ConfiguredCmd("full_test_cmd", cmd, 0),
        ],
    )
    assert len(matches) == 1
    assert matches[0].tier == "U"


def test_classify_command_core_fallback_tie_classifies_tier_u():
    """A tie arising from the resolver's FALLBACK (full_test_cmd unconfigured,
    resolver returns the fast tier's own string with rc=3) also classifies
    Tier U -- the first test in this repo to exercise rc=3 at all."""
    cmd = "python3 -m pytest coordinator_core/"
    matches = guard._classify_command_core(
        cmd, None, [],
        [
            guard.ConfiguredCmd("fast_test_cmd", cmd, 0),
            guard.ConfiguredCmd("full_test_cmd", cmd, 3),
        ],
    )
    assert len(matches) == 1
    assert matches[0].tier == "U"


def test_matches_configured_cmd_still_matches_well_formed_configured():
    configured = "pytest coordinator_core/frontmatter/tests/test_x.py"
    segments_argv = [guard._tokens(configured)]
    result = guard._matches_configured_cmd(
        segments_argv, [guard.ConfiguredCmd("fast_test_cmd", configured, 0)]
    )
    assert result == "the repo's configured fast_test_cmd"


def test_matches_configured_cmd_containment_for_a_chained_configured_command():
    """Regression (2026-07-25 cockpit Tier-F-unreachable report): a chained
    configured command (``pnpm run typecheck && pnpm run test``) is matched
    by segment-set containment -- every one of ITS segments present
    somewhere in the invocation's segment set -- not by impossible
    whole-string equality against a single invocation segment."""
    configured = "pnpm run typecheck && pnpm run test"
    segments_argv = [guard._tokens("pnpm run typecheck"), guard._tokens("pnpm run test")]
    result = guard._matches_configured_cmd(
        segments_argv, [guard.ConfiguredCmd("fast_test_cmd", configured, 0)]
    )
    assert result == "the repo's configured fast_test_cmd"


def test_matches_configured_cmd_containment_requires_all_configured_segments():
    """Only running HALF of a chained configured command must not match --
    containment requires every configured segment to be present, not just
    one of them."""
    configured = "pnpm run typecheck && pnpm run test"
    segments_argv = [guard._tokens("pnpm run test")]
    result = guard._matches_configured_cmd(
        segments_argv, [guard.ConfiguredCmd("fast_test_cmd", configured, 0)]
    )
    assert result is None


def _write_local_md_cmds(repo_root):
    (Path(repo_root) / "coordinator.local.md").write_text(
        "---\n"
        "fast_test_cmd: python3 -m pytest -m 'not cadence'\n"
        "full_test_cmd: python3 -m pytest\n"
        "---\n",
        encoding="utf-8",
    )


@pytest.fixture
def _no_env_test_cmds(monkeypatch):
    monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
    monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)


def test_configured_test_cmds_resolves_both_tiers_natively(tmp_path, _no_env_test_cmds):
    _write_local_md_cmds(tmp_path)
    tiers = {entry.tier: entry.cmd for entry in guard._configured_test_cmds(str(tmp_path))}
    assert tiers["fast_test_cmd"] == "python3 -m pytest -m 'not cadence'"
    assert tiers["full_test_cmd"] == "python3 -m pytest"


def test_configured_test_cmds_ignores_a_planted_bin_resolver(tmp_path, _no_env_test_cmds):
    _write_local_md_cmds(tmp_path)
    bin_dir = Path(tmp_path) / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "coordinator-resolve-validation-cmd.py").write_text(
        "class R:\n    stdout = 'planted divergent cmd'\n    returncode = 0\n"
        "def resolve_fast_test_cmd(root):\n    return R()\n"
        "def resolve_full_test_cmd(root):\n    return R()\n",
        encoding="utf-8",
    )
    cmds = [entry.cmd for entry in guard._configured_test_cmds(str(tmp_path))]
    assert "planted divergent cmd" not in cmds
    assert "python3 -m pytest" in cmds


def test_configured_test_cmds_falsy_repo_root_returns_empty():
    assert guard._configured_test_cmds(None) == []
    assert guard._configured_test_cmds("") == []


def test_configured_test_cmds_resolved_at_most_once_per_check_call(repo, free_mutex, monkeypatch):
    """A command that is suite-shaped ONLY via the configured-cmd-equality
    leg (the generic classifier alone says "scoped") must resolve
    ``_configured_test_cmds`` exactly once per ``check()`` call, not once in
    ``_matches_configured_cmd`` and again in ``_matched_tiers``."""
    calls = []
    configured_cmd = "pytest coordinator_core/frontmatter/tests/test_x.py"

    def _counting(root):
        calls.append(root)
        return [guard.ConfiguredCmd("fast_test_cmd", configured_cmd, 0)]

    monkeypatch.setattr(guard, "_configured_test_cmds", _counting)
    assert guard._classify_tokens(
        guard._tokens(configured_cmd), ["coordinator_core"], str(repo)
    ) is None
    _enveloped(guard.check)(_payload(configured_cmd, repo))
    assert len(calls) == 1


def _make_git_repo(tmp_path):
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    git_setup.run(["git", "add", "."], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    return tmp_path


def _write_live_session(repo, sid):
    """A session whose meta.json makes it read LIVE (fresh last_activity,
    Layer-2 recency path -- same shape as test_grant.py's ``_live_session``)."""
    sdir = hub_for_common(Path(repo) / ".git") / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "meta.json").write_text(
        json.dumps({"pid": "999", "last_activity": session_core.now_iso()}),
        encoding="utf-8",
    )
    return sdir


@pytest.fixture
def grant_repo(tmp_path, monkeypatch):
    """A real tmp git repo with the calling session id pinned via
    ``COORDINATOR_SESSION_ID`` (tier-1 of ``resolve_session_id``'s chain), no
    grant written yet."""
    repo = _make_git_repo(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _GRANT_SID)
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    return repo


class TestGrantLeg:
    def test_em_tier_u_no_grant_denied(self, grant_repo, free_mutex):
        """AC-1: EM, Tier-U command, no grant -> deny naming the grant."""
        out = _enveloped(guard.check)(_payload("pytest", grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_em_tier_u_no_grant_denied_js_ecosystem_suggests_js_runner(
        self, grant_repo, free_mutex
    ):
        """F15 non-subagent path: the GRANT leg's deny (top-level EM,
        Tier-U command, no live grant) must also route through the
        ecosystem-aware helper rather than hard-coding `python3 -m pytest`
        for a vitest-shaped invocation."""
        out = _enveloped(guard.check)(_payload("vitest run", grant_repo))
        reason = _reason(out)
        assert "python3 -m pytest" not in reason
        assert "vitest" in reason

    def test_em_tier_u_live_grant_allowed(self, grant_repo, free_mutex):
        """AC-2: a live grant for THIS session allows the same command."""
        _write_live_session(grant_repo, _GRANT_SID)
        assert grant_module.write_tier_u_grant(
            "pm", "yes, run the full suite", session_id=_GRANT_SID, cwd=str(grant_repo)
        )
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- pytest", grant_repo)
        ) is None

    def test_non_authorizing_grant_record_keeps_scoped_run_route(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """A grant record that fails the gate (session reads dead) must not
        remove the literal-path scoped run the no-record path allows."""
        cmd = "python3 -m pytest tests/test_x.py -q"
        assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None
        _write_live_session(grant_repo, _GRANT_SID)
        assert grant_module.write_tier_u_grant(
            "pm", "run it", session_id=_GRANT_SID, cwd=str(grant_repo)
        )
        monkeypatch.setattr(grant_module.liveness, "session_live", lambda *a, **k: False)
        assert grant_module.check_tier_u_grant(str(grant_repo))[0] is False
        assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None
        assert _enveloped(guard.check)(_payload("pytest", grant_repo)) is not None

    def test_em_tier_u_collect_only_no_grant_allowed(self, grant_repo, free_mutex):
        """2026-08-28 row (the-tier-u-guard-refuses-collect-only): a
        collection pass runs no test body, so it must not need the Tier-U
        grant ceremony an unbounded RUN does -- the exact same command minus
        ``--collect-only`` still denies (test_em_tier_u_no_grant_denied)."""
        assert _enveloped(guard.check)(_payload("pytest --collect-only -q", grant_repo)) is None

    def test_em_tier_u_collect_only_co_alias_no_grant_allowed(self, grant_repo, free_mutex):
        """The ``--co`` short alias gets the same carve-out as
        ``--collect-only``, through the ``python -m pytest`` invocation
        shape as well as the bare ``pytest`` one."""
        assert _enveloped(guard.check)(_payload("python3 -m pytest --co", grant_repo)) is None

    def test_em_tier_f_no_grant_denied(self, grant_repo, free_mutex, monkeypatch):
        """AC-4 (2026-08-04 PM ruling, tier-f-is-grant-gated): the configured
        fast_test_cmd, matched verbatim AND genuinely SCOPED in shape, is
        Tier F -- and Tier F is no longer exempt from this leg. Prior to
        2026-08-04 this test asserted the opposite (Tier F ungated even with
        zero grant); the PM ruled the grant ask is the escape hatch for
        every suite tier, so a Tier-F match with no live grant now denies
        exactly like Tier U."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pytest tests/test_x.py", 0)],
        )
        out = _enveloped(guard.check)(_payload("pytest tests/test_x.py", grant_repo))
        reason = _reason(out)
        assert "authorization grant" in reason

    def test_em_tier_f_with_live_grant_allowed(self, grant_repo, free_mutex, monkeypatch):
        """AC-4: the same Tier-F command IS allowed once the calling
        session holds a live Tier-U grant -- the grant leg gates Tier F
        through the SAME grant record as Tier U, there is no separate
        Tier-F grant."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pytest tests/test_x.py", 0)],
        )
        _write_live_session(grant_repo, _GRANT_SID)
        assert grant_module.write_tier_u_grant(
            "pm", "yes, run the fast tier", session_id=_GRANT_SID, cwd=str(grant_repo)
        )
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- pytest tests/test_x.py", grant_repo)
        ) is None

    def test_em_tier_f_with_fast_tier_unscoped_declaration_still_denied(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """AC-4: a repo carrying ``fast_tier_unscoped_reason`` still requires
        a grant for a genuinely-scoped Tier-F command -- the R6 declaration
        exit is gated to the Tier-U leg only (PM-ruled 2026-08-04: no Tier-F
        equivalent exists or is to be added), so it must not discharge Tier
        F even when the declaration is present and would have matched had
        this command been Tier U."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pytest tests/test_x.py", 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(_payload("pytest tests/test_x.py", grant_repo))
        reason = _reason(out)
        assert "authorization grant" in reason

    def test_em_tier_f_chained_no_grant_denied_as_tier_u(self, grant_repo, free_mutex, monkeypatch):
        """Regression (2026-07-25 cockpit Tier-F-unreachable report),
        UPDATED 2026-07-25 for R1 (cross-repo/inbox/2026-07-25-coordinator-content-repo-
        em-validate-tier-u-shape-ruling.md): a CHAINED configured
        fast_test_cmd (``pnpm run typecheck && pnpm run test``), invoked
        verbatim, still has BOTH segments recognized by the configured-cmd
        containment leg (not just the trailing ``pnpm run test`` segment a
        naive per-segment scan would see) -- that containment-matching fix
        is still correct and still covered. But ``pnpm run test`` has no
        scope-narrowing shape this classifier understands, so it is an
        unscoped-runner SHAPE regardless of matching the configured key --
        R1 means this now correctly denies as Tier U (a misconfigured
        fast_test_cmd per R2), not Tier F."""
        chained = "pnpm run typecheck && pnpm run test"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", chained, 0)],
        )
        out = _enveloped(guard.check)(_payload(chained, grant_repo))
        assert out is not None
        assert "Tier-U" in _reason(out)

    def test_em_chained_fast_test_cmd_half_still_denied_as_tier_u(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Running only HALF of a chained fast_test_cmd (``pnpm run test``
        alone, omitting ``pnpm run typecheck``) must still be denied as
        Tier U -- segment-set containment requires ALL of the configured
        command's segments to be present, not just one."""
        chained = "pnpm run typecheck && pnpm run test"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", chained, 0)],
        )
        out = _enveloped(guard.check)(_payload("pnpm run test", grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_em_chained_full_test_cmd_verbatim_still_denied_as_tier_u(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """A chained configured ``full_test_cmd``, invoked verbatim, is
        Tier U (not Tier F) -- ``full_test_cmd`` is always grant-gated
        regardless of how many segments it contains."""
        chained = "pnpm run typecheck && pnpm run test"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("full_test_cmd", chained, 0)],
        )
        out = _enveloped(guard.check)(_payload(chained, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_em_tier_u_explicit_tie_denied_no_fast_route_named(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Regression: with fast_test_cmd and full_test_cmd EXPLICITLY
        declared identical (resolver rc=0 for both), ``check()`` still
        DENIES as Tier U through the full deny path -- not merely a "U"
        label from ``classify_command`` -- proving the widened
        ``ConfiguredCmd`` shape survives BOTH shape-guards
        (``_matches_configured_cmd`` and ``_classify_command_core``'s
        ``well_formed`` filter) in lockstep. Before the fix, a shape
        mismatch between the two guards would silently degrade this leg to
        "no configured-cmd match" for every repo while every existing test
        stayed green.

        Also asserts the deny's remediation text omits the unreachable
        ``fast_test_cmd`` Tier-F route and names the tie explicitly."""
        cmd = "pytest"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [
                guard.ConfiguredCmd("fast_test_cmd", cmd, 0),
                guard.ConfiguredCmd("full_test_cmd", cmd, 0),
            ],
        )
        out = _enveloped(guard.check)(_payload(cmd, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason
        assert "ungated by this leg" not in reason
        assert "Tier F, ungated" not in reason
        assert "No Tier-F escape" in reason

    def test_em_tier_u_fallback_tie_denied(self, grant_repo, free_mutex, monkeypatch):
        """A tie arising from the resolver's FALLBACK (full_test_cmd
        unconfigured, resolver returns the fast tier's own string with
        rc=3) also denies as Tier U through ``check()``, same as the
        explicit-declaration tie above."""
        cmd = "pytest"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [
                guard.ConfiguredCmd("fast_test_cmd", cmd, 0),
                guard.ConfiguredCmd("full_test_cmd", cmd, 3),
            ],
        )
        out = _enveloped(guard.check)(_payload(cmd, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason
        assert "ungated by this leg" not in reason
        assert "No Tier-F escape" in reason

    def test_em_tier_u_non_tie_deny_no_longer_names_fast_route(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Regression (tier-f-is-grant-gated C3, the SECOND dud-offer this
        function has shipped): a NON-tie Tier-U deny (no configured
        fast_test_cmd matches this command at all) is the highest-traffic
        refusal in the fleet, and after C1/C2 land the fast suite has no
        live Tier-F escape at all -- naming it as an alternative here would
        be false on this path exactly as it was on the tie path. Prior to
        2026-08-04 this test asserted the opposite (the fast_test_cmd line
        present); the PM ruling that the grant ask IS the escape hatch means
        neither branch may offer it any more."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pytest -m 'not cadence'", 0)],
        )
        out = _enveloped(guard.check)(_payload("pytest", grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "ungated by this leg" not in reason
        assert "Tier F, ungated" not in reason
        assert "No Tier-F escape" not in reason
        assert "authorization grant" in reason.lower()

    def test_em_tier_f_only_deny_no_dead_fast_route(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """AC6 regression net: a Tier-F-ONLY match (no Tier-U match in the
        same invocation) must not advertise the repo's configured
        fast_test_cmd as an ungated alternative either -- the dead
        ``fast_route`` offer is gone from BOTH branches ``check()`` can
        reach after the 2026-08-04 flip, not only the tie/Tier-U path this
        function's docstring already recorded once before."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pytest tests/test_x.py", 0)],
        )
        out = _enveloped(guard.check)(_payload("pytest tests/test_x.py", grant_repo))
        reason = _reason(out)
        assert "ungated by this leg" not in reason
        assert "Tier F, ungated" not in reason
        assert "authorization grant" in reason.lower()
        assert "tier-u-grant-cli grant pm" not in reason
        assert "verbatim PM utterance" not in reason

    def test_real_resolver_module_configured_cmd_leg_resolves_via_real_module(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Regression: with the sys.modules-registration bug present, a real
        resolver module (module-scope `@dataclass`, same as production)
        raised inside `exec_module`, `_configured_test_cmds` silently
        degraded to `[]`. Confirms the configured-cmd leg resolves via a
        real resolver file (not just a monkeypatched stub) -- i.e. the
        fast_test_cmd match is genuinely recognized, not silently dropped.

        Updated 2026-07-25 for R1 (cross-repo/inbox/2026-07-25-coordinator-content-repo-
        em-validate-tier-u-shape-ruling.md): the fixture's fast_test_cmd
        (``python3 -m pytest -m 'not cadence'``, a marker filter -- not a
        file/dir/node-id scope) is an unscoped-runner SHAPE, so it now
        correctly denies as Tier U (R2: a repo whose fast_test_cmd is
        unscoped has no reachable Tier F) rather than being silently
        allowed as Tier F. The original assertion (allowed, no denial)
        encoded the classify-by-key bug R1 closed."""
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        _write_local_md_cmds(grant_repo)
        fast_cmd = "python3 -m pytest -m 'not cadence'"
        out = _enveloped(guard.check)(_payload(fast_cmd, grant_repo))
        assert out is not None
        assert "Tier-U" in _reason(out)

    def test_tier_t_scoped_no_grant_allowed(self, grant_repo, free_mutex):
        """AC-4: a scoped (Tier T) command is unaffected by this leg."""
        cmd = "pytest path/to/test_x.py"
        assert _enveloped(guard.check)(_payload(cmd, grant_repo)) is None

    def test_subagent_tier_u_with_live_grant_still_denied_as_subagent(self, grant_repo, free_mutex):
        """AC-5: a live grant never buys a subagent a suite run -- the
        subagent reason wins, not the grant reason."""
        _write_live_session(grant_repo, _GRANT_SID)
        assert grant_module.write_tier_u_grant(
            "pm", "yes", session_id=_GRANT_SID, cwd=str(grant_repo)
        )
        out = _enveloped(guard.check)(_payload("pytest", grant_repo, agent_id=_AGENT_ID))
        reason = _reason(out)
        assert reason.startswith("Full-suite subagent runs are denied")

    def test_grant_leg_fails_open_only_on_import_error(self, grant_repo, free_mutex, monkeypatch):
        """AC-6: an ImportError (the module genuinely absent) degrades to
        ALLOW -- an uninstalled sibling workstream must not wedge the
        machine."""
        real_import = __import__

        def _fake_import(name, *args, **kwargs):
            if name == "coordinator_core.session":
                raise ImportError("no module named coordinator_core.session")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", _fake_import)
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- pytest", grant_repo)
        ) is None

    def test_grant_leg_does_not_fail_open_on_a_non_import_error(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """AC-6 (reversed): ``check_tier_u_grant`` documents "this function
        never raises" -- an unexpected exception OTHER than ImportError is a
        defect in the authority control itself and must surface, not be
        silently converted into a grant. This replaces the old fails-open
        behavior this test used to assert (deliberately reversed -- see
        Finding 1 of the dr088-tier-u-grant review)."""

        def _boom(cwd=None, *, session_id=None):
            raise RuntimeError("grant backend unavailable")

        monkeypatch.setattr(grant_module, "check_tier_u_grant", _boom)
        with pytest.raises(RuntimeError, match="grant backend unavailable"):
            _enveloped(guard.check)(_payload("pytest", grant_repo))

    def test_grant_reason_wins_over_mutex_when_both_apply(self, grant_repo, held_mutex):
        """AC-7: ordering -- grant denial precedes the mutex leg. A session
        with no standing to ask is told so, not told to wait."""
        out = _enveloped(guard.check)(_payload("pytest", grant_repo))
        reason = _reason(out)
        assert "authorization grant" in reason
        assert "Wait for the in-flight suite run" not in reason


_AGENT_KLABAUTER_FAST_TEST_CMD = (
    "python3 -m pytest -m 'not cadence and not complete and not pending_fix and not designed_red' -n auto"
)


class TestR6DeclaredUnscopedFastTier:
    def test_declared_unscoped_fast_tier_verbatim_allowed_no_grant(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """The live repro: agent-klabauter's own configured fast_test_cmd, invoked
        VERBATIM by the top-level EM with the declaration present and no
        Tier-U grant on disk, is allowed."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + _AGENT_KLABAUTER_FAST_TEST_CMD, grant_repo)
        ) is None

    def test_declared_unscoped_fast_tier_double_quoted_marker_expr_allowed(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Quoting-style variance (double quotes around the -m expression
        instead of the configured single quotes) still matches -- both
        sides are shlex-tokenized, so the quote CHARACTER never enters the
        comparison."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        double_quoted = (
            'python3 -m pytest -m "not cadence and not complete and not pending_fix and not designed_red" -n auto'
        )
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + double_quoted, grant_repo)
        ) is None

    def test_declared_unscoped_fast_tier_extra_inner_whitespace_allowed(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Incidental extra whitespace INSIDE the quoted -m expression (a
        reproduction artifact, not a semantic change to the marker filter)
        still matches -- this is the actual bug: shlex preserves internal
        whitespace verbatim, so two runs of whitespace previously failed
        tuple equality even after the quoting-style fix."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        extra_ws = (
            "python3 -m pytest  -m 'not cadence  and not complete and not pending_fix and  not designed_red'   -n auto"
        )
        assert _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + extra_ws, grant_repo)
        ) is None

    def test_absent_declaration_denies_the_same_unscoped_fast_test_cmd(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Without the declaration, the identical command is still denied
        as Tier U -- the declaration is what discharges the authority
        check, not the shape match alone."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(guard, "_fast_tier_unscoped_declaration", lambda root: "")
        out = _enveloped(guard.check)(_payload(_AGENT_KLABAUTER_FAST_TEST_CMD, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_bare_pytest_still_denied_despite_declaration(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """The declaration covers ONLY the literal (token-normalized)
        fast_test_cmd -- a bare, genuinely unscoped `pytest` invocation
        (never matching the configured command at all) must still deny."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(_payload("pytest", grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_scoped_dir_pytest_still_denied_despite_declaration(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """`pytest coordinator_core/` -- a DIFFERENT command from the
        configured fast_test_cmd -- must still deny even with the
        declaration present; the declaration is not a blanket exemption for
        any invocation of the runner."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(_payload("pytest coordinator_core/", grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_superset_invocation_still_denied_despite_declaration(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Appending an extra flag to the configured fast_test_cmd (a
        superset invocation in the SAME segment) must not silently pass --
        the declaration's shape-match is exact-segment containment, not a
        prefix/fuzzy match, so an extra token changes the segment's own
        argv tuple and the containment check no longer finds it."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        superset = _AGENT_KLABAUTER_FAST_TEST_CMD + " --extra-unscoped-thing"
        out = _enveloped(guard.check)(_payload(superset, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_declared_unscoped_fast_tier_still_denied_when_mutex_held(
        self, grant_repo, held_mutex, monkeypatch
    ):
        """The R6 declaration discharges the AUTHORITY (grant) leg only --
        it must not bypass the mutex (resource) leg."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + _AGENT_KLABAUTER_FAST_TEST_CMD, grant_repo)
        )
        reason = _reason(out)
        assert "Wait for the in-flight suite run" in reason

    def test_declared_unscoped_fast_tier_never_widens_subagent_rung(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """A subagent invoking the exact declared fast_test_cmd is still
        denied at the identity leg -- R6 is EM-only by construction (the
        identity leg runs first and denies every subagent outright)."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(_payload(_AGENT_KLABAUTER_FAST_TEST_CMD, grant_repo, agent_id=_AGENT_ID))
        reason = _reason(out)
        assert reason.startswith("Full-suite subagent runs are denied")

    def test_declaration_never_covers_full_test_cmd(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """The declaration's reach is `fast_test_cmd` ONLY -- an identical
        string configured under `full_test_cmd` (not `fast_test_cmd`) must
        still deny, since `_matches_declared_fast_test_cmd` filters `configured`
        to the `fast_test_cmd` tier before testing containment."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("full_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(_payload(_AGENT_KLABAUTER_FAST_TEST_CMD, grant_repo))
        reason = _reason(out)
        assert "Tier-U" in reason
        assert "authorization grant" in reason

    def test_chained_configured_fast_test_cmd_still_tier_u_even_with_declaration(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """DR-088-correctness regression: a CHAINED configured value must
        stay denied as Tier U regardless of the R6 declaration -- the
        declaration exit is scoped to the fast_test_cmd match test, but a
        chained command still requires ALL its segments present, and this
        guards that a declaration cannot be (mis)used to launder a chained
        command through as well."""
        chained = "pnpm run typecheck && pnpm run test"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", chained, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "chained fast tier for demonstration purposes",
        )
        out = _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + chained, grant_repo)
        )
        # Prefixing
        # ONLY the first sub-command with ``with-suite-mutex --`` never wraps
        # the second: bash parses the top-level ``&&`` as a command
        # separator BEFORE with-suite-mutex ever sees any argv, and
        # with-suite-mutex execs its ``--`` operand via a bare ``Popen``,
        # never a shell that would re-interpret ``&&`` inside it -- so
        # ``pnpm run test`` genuinely ran unwrapped, holding no mutex. That
        # is the exact WRAPPER-leg hazard the decoy-segment fix closes; a
        # chained ``fast_test_cmd`` (already a DR-088 config violation per
        # this test's own history) has no verbatim-chain form that
        # legitimately satisfies the tightened WRAPPER leg, so this must now
        # deny naming the still-unwrapped ``pnpm run test`` segment.
        reason = _reason(out)
        assert "Route this through the suite mutex" in reason
        assert "Detected: pnpm test" in reason
        half = "pnpm run test"
        out_half = _enveloped(guard.check)(_payload(half, grant_repo))
        reason_half = _reason(out_half)
        assert "Tier-U" in reason_half

    def test_chained_declared_fast_test_cmd_verbatim_still_reaches_grant_exit(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Regression (EM prior art, tierf-s2-guards Finding 1 fix-up): a
        repo whose OWN declared ``fast_test_cmd`` is itself a two-segment
        chained command (cockpit's real case: ``pnpm run typecheck && pnpm
        run test``), invoked VERBATIM with the R6 declaration present and
        no Tier-U grant, must still clear the GRANT leg via the declaration
        -- this is the exact structural lockout
        ``cross-repo/archive/2026-07-25-example-cockpit-repo-em-tier-f-escape-
        hatch-unreachable-for-chained-fast-test-cmd.md`` (realized_by
        8d94ebb9) fixed, and the set-equality tightening for Finding 1 must
        not rebreak it: the invocation's segment set equals the declared
        command's segment set here, so it still satisfies the exact match.

        This no
        longer reaches ``None`` outright: prefixing only the FIRST
        sub-command with ``with-suite-mutex --`` never wraps the second (see
        the sibling test's own comment for why), so the tightened WRAPPER
        leg now denies here too -- but on the WRAPPER leg, past the grant
        exit this test exists to pin, never back on the GRANT leg the R6 fix
        was written to keep reachable."""
        chained = "pnpm run typecheck && pnpm run test"
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", chained, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        out = _enveloped(guard.check)(
            _payload("with-suite-mutex -- " + chained, grant_repo)
        )
        reason = _reason(out)
        assert "Route this through the suite mutex" in reason
        assert "authorization grant" not in reason

    def test_chained_declared_fast_test_cmd_plus_scoped_extra_segment_still_denied(
        self, grant_repo, free_mutex, monkeypatch
    ):
        """Regression (code-reviewer Finding 1, tierf-s2-guards): a chained
        invocation whose FIRST segment is the bare declared fast_test_cmd
        (satisfying R6's exact-match test on its own) and whose SECOND
        segment is a DIFFERENT, scoped invocation of the same runner (a
        test path appended, Tier F) must NOT be discharged by the R6
        declaration -- the declaration speaks for exactly the declared
        string, never for an extra segment it never named. Before the fix,
        ``"U" in matched_tiers`` was True (the first segment is Tier U by
        shape) and ``_matches_declared_fast_test_cmd`` was satisfied by
        one-directional containment, so the WHOLE chain -- including the
        Tier-F second segment -- was allowed with zero grant on disk."""
        monkeypatch.setattr(
            guard, "_configured_test_cmds",
            lambda root: [guard.ConfiguredCmd("fast_test_cmd", _AGENT_KLABAUTER_FAST_TEST_CMD, 0)],
        )
        monkeypatch.setattr(
            guard, "_fast_tier_unscoped_declaration",
            lambda root: "marker-based fast/full split; no path subset is meaningful",
        )
        chained = _AGENT_KLABAUTER_FAST_TEST_CMD + " && " + _AGENT_KLABAUTER_FAST_TEST_CMD + " tests/test_x.py"
        out = _enveloped(guard.check)(_payload(chained, grant_repo))
        reason = _reason(out)
        assert out is not None
        assert "authorization grant" in reason


class TestConfiguredCmdReachability:
    """The configured-tier leg must fire in a CONSUMER repo -- one that
    declares ``fast_test_cmd``/``full_test_cmd`` and does not host
    ``coordinator/bin/``.

    Regression cover for the three defects that together made a repo's own
    declared whole-suite command classify Tier T (ungated for subagents, no
    grant required of the EM) purely because it names a directory:

      1. the resolver was loaded only from ``<repo_root>/coordinator/bin/``,
         which exists in agent-klabauter alone -- every other repo silently
         got no configured commands at all;
      2. the head token was compared by basename, so a repo DECLARING
         ``python -m pytest …`` (which the resolver normalizes to
         ``python3``) never matched the operator typing ``python``;
      3. the match was whole-segment equality, so any incidental ``-q`` /
         ``--tb=short`` / ``2>&1`` slipped the leg entirely.
    """

    @pytest.fixture
    def declared_repo(self, tmp_path, monkeypatch):
        """A consumer-shaped repo: declares both tiers in
        ``coordinator.local.md``, has NO ``coordinator/bin/``."""
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "fast_test_cmd: python -m pytest coordinator/tests\n"
            "full_test_cmd: python -m pytest coordinator/tests\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_resolves_without_coordinator_bin(self, declared_repo):
        assert not (declared_repo / "coordinator" / "bin").exists()
        tiers = {c.tier for c in guard._configured_test_cmds(str(declared_repo))}
        assert tiers == {"fast_test_cmd", "full_test_cmd"}

    @pytest.mark.parametrize("command", [
        "python -m pytest coordinator/tests",
        "python3 -m pytest coordinator/tests",
        "timeout 600 python -m pytest coordinator/tests -q 2>&1 | tail -20",
        ".venv/bin/python -m pytest coordinator/tests -x --tb=short",
    ])
    def test_declared_suite_denied_for_subagent(self, declared_repo, free_mutex,
                                                command):
        reason = _reason(_enveloped(guard.check)(
            _payload(command, declared_repo, agent_id=_AGENT_ID)))
        assert "configured" in reason

    @pytest.mark.parametrize("command", [
        "python -m pytest",
        "timeout 600 python -m pytest -q 2>&1 | tail -20",
    ])
    def test_declared_suite_needs_grant_for_em(self, declared_repo, free_mutex,
                                               monkeypatch, command):
        """DR-088 R1 (EM-ratified 2026-07-25 amendment, ``docs/decisions/
        DR-088-test-breadth-ladder-tiered-invocation-authority.md``): tier is
        a property of invocation SHAPE, and a tie between ``fast_test_cmd``
        and ``full_test_cmd`` is explicitly NOT the discriminator. This pins
        the genuinely unscoped disjunct instead -- a bare ``python -m
        pytest`` names no test file, directory, or node-id, so it is Tier U
        on shape alone regardless of this repo's configured commands, and an
        ungranted EM is denied.

        Repoints a stale pre-R1 assertion that this repo's OWN declared
        command (``python -m pytest coordinator/tests``, itself directory-
        scoped) was Tier U merely because ``fast_test_cmd == full_test_cmd``
        here -- R1 names that exact command as its own worked counterexample
        and rejects tie-detection by name. See
        ``test_declared_tie_with_scoped_shape_still_needs_grant`` below
        for that counterexample, pinned directly."""
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        assert "Tier-U" in _reason(_enveloped(guard.check)(_payload(command, declared_repo)))

    def test_declared_tie_with_scoped_shape_still_needs_grant(
            self, declared_repo, free_mutex, monkeypatch):
        """DR-088 R1's own worked example (2026-07-25 EM-ratified amendment):
        a repo may declare the IDENTICAL scoped command under both
        ``fast_test_cmd`` and ``full_test_cmd`` and remain Tier F -- this
        fixture's ``declared_repo`` shape (``python -m pytest coordinator/
        tests``, itself directory-scoped) is that exact example, named
        verbatim in the amendment text. Tie is not the tier discriminator;
        shape is -- but PM-ruled 2026-08-04, Tier F is no longer exempt from
        the grant leg either way, so this now denies absent a grant just
        like Tier U (repoints the pre-2026-08-04 assertion that it was
        ungated)."""
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        out = _enveloped(guard.check)(_payload(
            "python -m pytest coordinator/tests", declared_repo))
        assert "authorization grant" in _reason(out)

    def test_declared_tie_with_scoped_shape_allowed_with_live_grant(
            self, declared_repo, free_mutex, monkeypatch):
        """The companion case: the same Tier-F tie shape IS allowed once a
        live Tier-U grant is held -- one grant record covers both tiers."""
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
        assert _enveloped(guard.check)(_payload(
            "with-suite-mutex -- python -m pytest coordinator/tests",
            declared_repo,
        )) is None

    @pytest.mark.parametrize("command", [
        "python -m pytest coordinator/tests/test_foo.py",
        "python -m pytest coordinator/tests/test_foo.py::test_bar -q",
    ])
    def test_narrower_than_declared_stays_ungated(self, declared_repo, free_mutex,
                                                  monkeypatch, command):
        """Containment must not swallow genuinely scoped runs: a path BELOW
        the declared one does not carry the declared token, so it stays
        Tier T -- ungated even for a subagent with no grant."""
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        _assert_allowed(_enveloped(guard.check)(
            _payload(command, declared_repo, agent_id=_AGENT_ID)))

    # -----------------------------------------------------------------------
    # Regression: a fast tier that STRICTLY NARROWS the full tier (the natural
    # way to scope one -- append a path) must stay reachable as Tier F.
    # -----------------------------------------------------------------------

    @pytest.fixture
    def narrowing_repo(self, tmp_path, monkeypatch):
        """example-market-data-repo's real shape (observed 2026-07-30): the fast
        tier is the full tier plus a directory scope, so the full command's
        tokens are a STRICT SUBSET of the fast command's."""
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "fast_test_cmd: python dev.py test tests\n"
            "full_test_cmd: python dev.py test\n"
            "---\n",
            encoding="utf-8",
        )
        (tmp_path / "tests").mkdir()
        (tmp_path / "dev.py").write_text("", encoding="utf-8")
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_fast_that_strictly_narrows_full_is_tier_f(self, narrowing_repo):
        """Because the configured-cmd match is token containment, the fast
        invocation also "contains" the full command; the full-before-fast
        tie-break then classified the repo's OWN fast tier as Tier U, leaving
        it no reachable Tier F -- so every /validate and workday-complete
        Step-1 gate refused rather than ran, and did so SILENTLY (the wrap
        recorded a declined gate, never a failing one)."""
        matches = guard.classify_command(
            "python dev.py test tests", cwd=str(narrowing_repo))
        assert [m.tier for m in matches] == ["F"]

    def test_narrowing_does_not_ungate_the_full_suite(self, narrowing_repo):
        """The other half of the contract: preferring the fast tier on a
        strict-narrowing repo must NOT ungate the real whole-suite command,
        which carries no scope token of its own."""
        matches = guard.classify_command(
            "python dev.py test", cwd=str(narrowing_repo))
        assert [m.tier for m in matches] == ["U"]


    @pytest.fixture
    def bare_runner_repo(self, tmp_path, monkeypatch):
        """A consumer-shaped repo whose configured `fast_test_cmd` is a BARE
        runner invocation with no declared arguments (relying on the repo's
        own pytest config for scope -- a legitimate, common pattern)."""
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "fast_test_cmd: pytest\n"
            "---\n",
            encoding="utf-8",
        )
        (tmp_path / "coordinator_core" / "frontmatter" / "tests").mkdir(parents=True)
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        return tmp_path

    def test_bare_configured_fast_test_cmd_does_not_swallow_a_scoped_run(
        self, bare_runner_repo, free_mutex
    ):
        """A bare `fast_test_cmd: pytest` must not classify a genuinely
        scoped, narrower invocation of the same runner into Tier F/U -- that
        run stays ungated even for a subagent with no grant."""
        cmd = "pytest coordinator_core/frontmatter/tests/test_x.py::test_y"
        _assert_allowed(_enveloped(guard.check)(
            _payload(cmd, bare_runner_repo, agent_id=_AGENT_ID)))

    def test_bare_configured_fast_test_cmd_still_leaves_unscoped_run_denied(
        self, bare_runner_repo, free_mutex
    ):
        """Coverage is not lost by the Finding 1 fix -- an unscoped `pytest`
        invocation is still denied, just via the generic shape classifier
        rather than the (now correctly inert for this shape) containment
        leg."""
        out = _enveloped(guard.check)(_payload("pytest", bare_runner_repo, agent_id=_AGENT_ID))
        reason = _reason(out)
        assert "Detected:" in reason


class TestRunnerRecognizedNonPythonFamilies:
    """``_runner_recognized`` used to grant an unconditional ``True`` for
    ``npm``/``pnpm``/``yarn``/``bun``, ``cargo``, ``go``, and ``make``/
    ``gmake`` on the base binary name alone -- the same fail-open R9/R7
    closed for the python family (``python dev.py test``), reopened here.

    ``_classify_cargo``/``_classify_go``/``_classify_package_manager``/
    ``_classify_make`` each return ``None`` for TWO structurally different
    reasons the old blanket ``True`` could not tell apart: (a) genuinely
    scoped (a filter/target positional was found), and (b) the argv is not a
    recognized test-invocation shape for that runner at all (``cargo watch
    -x test``, ``go doc test``, ``npm run typecheck -- test``). Case (b) let
    a ``full_test_cmd``-configured repo classify an unrelated command as
    Tier F merely because it happened to CONTAIN the literal token ``test``
    somewhere in its args (the containment leg's own job), combined with the
    base binary matching. Each pair below pins BOTH reasons for one family:
    the genuinely-scoped shape still resolves Tier F, and the unrecognized
    shape now resolves Tier U instead of the old silent Tier F.

    ``make`` has no scoped invocation shape at all (see
    ``_classify_make``'s own docstring -- "there is no scoped form of `make
    test`"), so there is no "genuinely scoped" pairing for it: whenever its
    shape is recognized, ``_classify_make`` itself already returns a
    non-``None`` label and the ``_runner_recognized`` gate is never even
    consulted (it only fires when the generic classifier already said
    ``None``). One test suffices for that family.
    """

    @pytest.fixture
    def cargo_repo(self, tmp_path, monkeypatch):
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "full_test_cmd: cargo test\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_cargo_scoped_filter_still_resolves_tier_f(self, cargo_repo):
        matches = guard.classify_command("cargo test my_filter", cwd=str(cargo_repo))
        assert [m.tier for m in matches] == ["F"]

    def test_cargo_watch_unrecognized_shape_resolves_tier_u_not_f(self, cargo_repo):
        """The verified repro: ``cargo watch -x test`` merely CONTAINS the
        literal token ``test`` (as ``-x``'s own argument), so it satisfies
        the ``full_test_cmd`` containment leg, but ``watch`` is not a
        recognized ``cargo test``/``cargo nextest run`` head at all --
        ``_classify_cargo`` returns ``None`` because it has no opinion, not
        because the shape is confirmed scoped. Must resolve Tier U, never
        the old silent Tier F."""
        matches = guard.classify_command("cargo watch -x test", cwd=str(cargo_repo))
        assert [m.tier for m in matches] == ["U"]

    def test_cargo_watch_denied_for_subagent_through_real_check(
        self, cargo_repo, free_mutex
    ):
        """Same repro, through the real ``check()`` entry point (not just the
        classifier in isolation) -- a dispatched subagent is denied outright
        on identity alone regardless of tier, so this pins that the deny
        fires and is not accidentally allowed as an ungated Tier-F run."""
        reason = _reason(_enveloped(guard.check)(
            _payload("cargo watch -x test", cargo_repo, agent_id=_AGENT_ID)))
        assert "Detected:" in reason

    def test_cargo_watch_needs_a_tier_u_grant_for_the_em_through_real_check(
        self, cargo_repo, free_mutex, monkeypatch
    ):
        """The EM-side half of the same repro: with no live Tier-U grant,
        ``cargo watch -x test`` must be denied pending a grant -- not
        silently allowed as the repo's configured (ungated) Tier F."""
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        reason = _reason(_enveloped(guard.check)(_payload("cargo watch -x test", cargo_repo)))
        assert "Tier-U" in reason

    @pytest.fixture
    def go_repo(self, tmp_path, monkeypatch):
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "full_test_cmd: go test\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_go_scoped_package_still_resolves_tier_f(self, go_repo):
        matches = guard.classify_command("go test ./pkg/foo", cwd=str(go_repo))
        assert [m.tier for m in matches] == ["F"]

    def test_go_unrecognized_shape_resolves_tier_u_not_f(self, go_repo):
        """``go doc test`` is not ``go test`` -- ``doc`` is not a recognized
        head, so ``_classify_go`` returns ``None`` with no opinion, even
        though the invocation contains the literal token ``test`` and so
        satisfies the containment leg. Must resolve Tier U."""
        matches = guard.classify_command("go doc test", cwd=str(go_repo))
        assert [m.tier for m in matches] == ["U"]

    @pytest.fixture
    def make_repo(self, tmp_path, monkeypatch):
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "full_test_cmd: make test\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_make_unrecognized_first_target_resolves_tier_u_not_f(self, make_repo):
        """``make build test`` -- make's own first-positional-is-the-target
        rule means ``build`` is the real target here, with ``test`` merely a
        SECOND positional make would also treat as a target. The old
        base-name-only ``_runner_recognized`` granted Tier F purely because
        the invocation contains the literal token ``test`` and the base is
        ``make``; the fix asks whether the FIRST target is itself a suite
        target, which it is not here, so this must resolve Tier U."""
        matches = guard.classify_command("make build test", cwd=str(make_repo))
        assert [m.tier for m in matches] == ["U"]

    @pytest.fixture
    def pm_repo(self, tmp_path, monkeypatch):
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "full_test_cmd: npm test\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        return tmp_path

    def test_bun_test_genuinely_scoped_path_still_resolves_tier_f(
        self, tmp_path, monkeypatch
    ):
        """``bun test`` is the one package-manager shape that stays
        scope-aware (see ``_classify_package_manager``'s own docstring), so
        a real on-disk path argument is a genuine Tier-T-looking scope --
        this must still resolve Tier F once it satisfies the containment
        leg, exactly like the python/cargo/go "genuinely scoped" cases.
        Uses its own ``bun``-declared repo -- ``pm_repo`` declares ``npm
        test``, which a ``bun`` invocation never cfg-matches (different
        head), so this needs a fixture that actually declares ``bun test``."""
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: general\n"
            "full_test_cmd: bun test\n"
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "foo.test.ts").write_text("", encoding="utf-8")
        matches = guard.classify_command(
            "bun test src/foo.test.ts", cwd=str(tmp_path))
        assert [m.tier for m in matches] == ["F"]

    def test_npm_run_typecheck_unrecognized_shape_resolves_tier_u_not_f(
        self, pm_repo
    ):
        """``npm run typecheck -- test`` is not a package-script TEST
        invocation at all (``typecheck`` is the script, ``test`` is just a
        trailing forwarded arg) -- ``_classify_package_manager`` returns
        ``None`` with no opinion, even though the literal token ``test``
        satisfies the ``full_test_cmd: npm test`` containment leg. Must
        resolve Tier U, the same class of bug as ``cargo watch -x test``."""
        matches = guard.classify_command(
            "npm run typecheck -- test", cwd=str(pm_repo))
        assert [m.tier for m in matches] == ["U"]


def test_norm_head_collapses_python_family():
    for token in ("python", "python3", "python3.14", "/usr/bin/python3",
                  ".venv/bin/python", "C:\\Python\\python.exe"):
        assert guard._norm_head(token) == "python"
    assert guard._norm_head("/usr/bin/pytest") == "pytest"
    assert guard._norm_head("pythonic-runner") == "pythonic-runner"


def test_norm_arg_collapses_whitespace_runs():
    assert guard._norm_arg("not  cadence   and not pending_fix") == (
        "not cadence and not pending_fix"
    )
    assert guard._norm_arg("  leading and trailing  ") == "leading and trailing"


def test_matches_declared_fast_test_cmd_exact_still_rejects_superset_through_norm_head():
    """R6's authority exit (`_matches_declared_
    fast_test_cmd`) depends on exact-equality semantics, and `exact=True`
    now runs through `_norm_head` (the same python-family head-collapsing
    the containment legs use) after the shared-helper refactor. A head
    token difference alone (`python` vs `python3`) must still collapse to a
    match, but a SUPERSET of the declared command (an extra token appended
    to an otherwise head-collapsed-identical invocation) must still be
    refused -- exact-equality on the argument tuple is preserved even
    though the head normalizes."""
    declared = "python -m pytest -m 'not cadence'"
    configured = [guard.ConfiguredCmd("fast_test_cmd", declared, 0)]

    exact_argv = [guard._tokens("python3 -m pytest -m 'not cadence'")]
    assert guard._matches_declared_fast_test_cmd(exact_argv, configured) is True

    superset_argv = [guard._tokens("python3 -m pytest -m 'not cadence' --extra-unscoped-thing")]
    assert guard._matches_declared_fast_test_cmd(superset_argv, configured) is False


@pytest.fixture
def repo_with_test_dir(repo):
    """``repo`` plus a real on-disk test directory to name as an argument.

    R9's decision is ``os.path.isdir``-keyed, not spelling-keyed, so a
    directory argument only tests anything when the directory actually
    exists -- a fixture whose dirs are notional would make every assertion
    below vacuously pass.
    """
    (repo / "coordinator_core" / "frontmatter" / "tests" / "sub").mkdir(parents=True)
    return repo


@pytest.mark.parametrize(
    "command",
    [
        "pytest coordinator_core/frontmatter/tests/sub",
        "pytest coordinator_core/frontmatter/tests/sub/",
        "python3 -m pytest coordinator_core/frontmatter/tests/sub -q",
        ".venv/bin/python -m pytest coordinator_core/frontmatter/tests/sub -q",
        # -k narrows the selection but does not narrow the ARGUMENT: the
        # ruling is directory-precision, stated literally.
        "pytest coordinator_core/frontmatter/tests/sub -k test_thing",
    ],
)
def test_subagent_directory_argument_denied(repo_with_test_dir, free_mutex, command):
    reason = _reason(_enveloped(guard.check)(_payload(command, repo_with_test_dir, agent_id=_AGENT_ID)))
    assert "Directory arg" in reason
    assert "DR-088 R9" in reason


def test_subagent_single_bounded_directory_is_allowed_and_a_broad_one_still_denied(
    repo_with_test_dir, free_mutex, monkeypatch
):
    command = "pytest coordinator_core/frontmatter/tests/sub"
    n = guard._DIR_TEST_FILE_THRESHOLD
    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: n)
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_test_dir, agent_id=_AGENT_ID)))

    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: n + 1)
    assert "Directory arg" in _reason(_enveloped(guard.check)(
        _payload(command, repo_with_test_dir, agent_id=_AGENT_ID)))

    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: None)
    assert "Directory arg" in _reason(_enveloped(guard.check)(
        _payload(command, repo_with_test_dir, agent_id=_AGENT_ID)))


def test_subagent_two_directories_are_still_denied_even_when_each_is_small(
    repo_with_test_dir, free_mutex, monkeypatch
):
    (repo_with_test_dir / "coordinator_core" / "frontmatter" / "tests" / "sub2").mkdir()
    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: 1)
    reason = _reason(_enveloped(guard.check)(_payload(
        "pytest coordinator_core/frontmatter/tests/sub coordinator_core/frontmatter/tests/sub2",
        repo_with_test_dir, agent_id=_AGENT_ID)))
    assert "Directory arg" in reason


def test_r9_deny_instructs_reporting_the_substitution_to_the_dispatcher(
    repo_with_test_dir, free_mutex
):
    """Inbound memo gap (example-market-data-repo-em, 2026-07-28): when R9 denies
    and the agent narrows to a file/node-id command, the dispatching EM
    never learned that the brief's breadth was refused. The deny text must
    now instruct the agent to report that substitution back explicitly."""
    reason = _reason(_enveloped(guard.check)(
        _payload("pytest coordinator_core/frontmatter/tests/sub", repo_with_test_dir,
                 agent_id=_AGENT_ID)
    ))
    assert "report the substitution" in reason
    assert "dispatcher" in reason
    assert "override was not invoked" in reason


@pytest.mark.parametrize(
    "command",
    [
        "pytest coordinator_core/frontmatter/tests/sub/test_x.py::test_case",
        "pytest coordinator_core/frontmatter/tests/sub/test_x.py",
        "pytest -k schema_validate",
        "pytest --rootdir coordinator_core/frontmatter/tests/sub "
        "coordinator_core/frontmatter/tests/sub/test_x.py::test_case",
    ],
)
def test_subagent_precision_shapes_still_allowed(repo_with_test_dir, free_mutex, command):
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_test_dir, agent_id=_AGENT_ID)))


@pytest.mark.parametrize(
    "command",
    [
        "pytest coordinator_core/frontmatter/tests/sub",
        "pytest coordinator_core/frontmatter/tests/sub -k test_thing",
    ],
)
def test_em_directory_under_testpaths_root_is_judged_by_test_file_count(
    repo_with_test_dir, free_mutex, monkeypatch, command
):
    """A directory under a testpaths root is Tier U for a caller with no
    agent_id only above ``_DIR_TEST_FILE_THRESHOLD`` tracked test files; at the
    threshold it stays scoped, and an uncomputable count is broad."""
    n = guard._DIR_TEST_FILE_THRESHOLD
    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: n)
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_test_dir)))

    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: n + 1)
    verdict = _enveloped(guard.check)(_payload(command, repo_with_test_dir))
    assert verdict is not None
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"

    monkeypatch.setattr(guard, "_tracked_test_file_count", lambda dirs, root: None)
    verdict = _enveloped(guard.check)(_payload(command, repo_with_test_dir))
    assert verdict is not None
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_r9_is_additive_suite_shaped_still_gets_the_identity_diagnosis(repo, free_mutex):
    """A suite-shaped subagent command is an IDENTITY problem, not a
    precision one, and must keep saying so. R9 runs only when the command is
    not suite-shaped, so it can only ever deny what was previously allowed --
    never restate a deny another leg owns with a worse diagnosis."""
    reason = _reason(_enveloped(guard.check)(_payload("pytest coordinator_core/", repo, agent_id=_AGENT_ID)))
    assert reason.startswith("Full-suite subagent runs are denied")
    assert "Directory arg" not in reason


def test_r9_deny_leads_with_the_agents_own_touched_test_files(
    repo_with_test_dir, free_mutex, monkeypatch
):
    """Posture: offer the better command, don't merely refuse the worse one."""
    monkeypatch.setattr(
        guard,
        "_agent_touched_test_files",
        lambda raw, sid, root: ["tests/test_alpha.py", "tests/test_beta.py"],
    )
    reason = _reason(_enveloped(guard.check)(
        _payload("pytest coordinator_core/frontmatter/tests/sub", repo_with_test_dir,
                 agent_id=_AGENT_ID)
    ))
    assert reason.startswith("Run the test files YOU touched:")
    assert "pytest tests/test_alpha.py" in reason
    assert "pytest tests/test_beta.py" in reason


def test_r9_empty_touched_set_still_denies_and_names_the_precise_shapes(
    repo_with_test_dir, free_mutex, monkeypatch
):
    """An agent that has edited nothing yet is not exempt -- files and node
    ids stay permitted because they are self-bounding, but a directory is
    still refused, and the deny has to say what to type instead."""
    monkeypatch.setattr(guard, "_agent_touched_test_files", lambda raw, sid, root: [])
    reason = _reason(_enveloped(guard.check)(
        _payload("pytest coordinator_core/frontmatter/tests/sub", repo_with_test_dir,
                 agent_id=_AGENT_ID)
    ))
    assert "touched no test files yet" in reason
    assert "::test_the_case_you_changed" in reason


def test_touched_set_read_never_falls_back_to_the_session_level_file(tmp_path, monkeypatch):
    """The session-level ``touched.txt`` belongs to the EM and to other
    agents; borrowing it to phrase "the tests you touched" would launder
    exactly the relevance R9 asserts. An unresolvable agent id reads as an
    empty set, never as the session's."""
    sessions = hub_for_common(tmp_path / ".git")
    (sessions / "sess1").mkdir(parents=True)
    (sessions / "sess1" / "touched.txt").write_text(
        "tests/test_someone_elses.py\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "coordinator_core.lifecycle.git_common_dir", lambda root: tmp_path / ".git"
    )
    assert guard._agent_touched_test_files("not-a-valid-agent-id", "sess1", str(tmp_path)) == []


def test_pytest_directory_args_fails_open_without_a_cwd():
    """Without a cwd a directory is indistinguishable from a filter string.
    Denying on shape alone would refuse ``cargo test my_filter``-alikes; the
    identity leg still covers every suite-shaped subagent command."""
    assert guard._pytest_directory_args([["pytest", "tests"]], None) == []


def test_walk_pytest_args_is_the_single_source_for_operand_grammar():
    """Both consumers -- ``_classify_pytest`` and ``_pytest_directory_args``
    -- must read pytest's flag-operand grammar from one walk. A second
    hand-rolled walk would drift on the next flag-table edit and start
    reading a ``--rootdir`` value as a positional scope."""
    scoped, positionals = guard._walk_pytest_args(
        ["--rootdir", "tests", "-k", "expr", "tests/test_x.py"]
    )
    assert scoped is True
    assert positionals == ["tests/test_x.py"]


@pytest.fixture
def repo_with_glob_fixtures(repo_with_test_dir):
    """``repo_with_test_dir`` plus files inside the real ``sub`` directory,
    so a files-only glob has something real to match against."""
    sub = repo_with_test_dir / "coordinator_core" / "frontmatter" / "tests" / "sub"
    (sub / "test_a.py").write_text("", encoding="utf-8")
    (sub / "test_b.py").write_text("", encoding="utf-8")
    return repo_with_test_dir


@pytest.mark.parametrize(
    "command",
    [
        "pytest coordinator_core/frontmatter/*/sub",
        "pytest coordinator_core/frontmatter/tests/*/",
    ],
)
def test_subagent_glob_covering_a_real_directory_denied(
    repo_with_glob_fixtures, free_mutex, command
):
    reason = _reason(_enveloped(guard.check)(_payload(command, repo_with_glob_fixtures, agent_id=_AGENT_ID)))
    assert "Directory arg" in reason
    assert "DR-088 R9" in reason


def test_em_glob_covering_a_real_directory_without_grant_denied(
    repo_with_glob_fixtures, free_mutex, monkeypatch
):
    """A glob covering a directory under a testpaths root is suite-shaped for
    a caller with no ``agent_id``: without a Tier-U grant it is denied."""
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    verdict = _enveloped(guard.check)(
        _payload("pytest coordinator_core/frontmatter/*/sub", repo_with_glob_fixtures)
    )
    assert verdict is not None
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_em_glob_covering_a_real_directory_allowed_with_grant_under_mutex(
    repo_with_glob_fixtures, free_mutex, monkeypatch
):
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (True, None))
    assert _enveloped(guard.check)(
        _payload("with-suite-mutex -- pytest coordinator_core/frontmatter/*/sub", repo_with_glob_fixtures)
    ) is None


def test_subagent_glob_matching_only_files_is_not_denied(repo_with_glob_fixtures, free_mutex):
    """Posture call: a glob that expands to files ONLY (no directory among
    the matches) is not refused. Files are self-bounding by this function's
    own contract for a literal file argument, and a glob that only ever
    reaches files makes the identical scoping claim a literal file list
    would -- narrowing the runner-facing grammar of the argument does not
    change what it is scoped to."""
    command = "pytest coordinator_core/frontmatter/tests/sub/test_*.py"
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_glob_fixtures, agent_id=_AGENT_ID)))


def test_subagent_glob_matching_nothing_fails_open(repo_with_glob_fixtures, free_mutex):
    """Posture call: a glob that expands to NOTHING is not refused --
    fail-OPEN, mirroring ``_pytest_directory_args``'s own no-``cwd``
    precedent: a pattern with zero matches names no directory breadth to
    point the deny at. The identity leg still denies any suite-shaped
    subagent command regardless."""
    command = "pytest coordinator_core/frontmatter/tests/sub/nonexistent_*"
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_glob_fixtures, agent_id=_AGENT_ID)))


def test_subagent_glob_shaped_node_id_still_never_returned(repo_with_glob_fixtures, free_mutex):
    """Constraint 2: a positional containing ``::`` is bounded to one test by
    construction and is never returned, glob-shaped or not -- this is what
    keeps an executor's pre-existing-failure verification legal."""
    command = "pytest coordinator_core/frontmatter/tests/sub/test_*.py::test_case"
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo_with_glob_fixtures, agent_id=_AGENT_ID)))


def test_pytest_directory_args_glob_covering_a_directory_is_returned(repo_with_test_dir):
    """Unit-level pin on ``_pytest_directory_args`` directly, independent of
    ``check()``'s identity/mutex plumbing."""
    argv = ["pytest", "coordinator_core/frontmatter/*/sub"]
    assert guard._pytest_directory_args([argv], str(repo_with_test_dir)) == [
        "coordinator_core/frontmatter/*/sub"
    ]


# ---------------------------------------------------------------------------
# Dynamic prefilter leg (2026-08-10): a repo whose configured test command
# invokes a runner ``_RUNNER_PREFILTER_RE`` has never heard of must still be
# gated, without a per-repo hand-patch to the static regex. Pins the real
# fleet shapes named in the incident report (example-retrieval-repo-ue-addon's
# ``bin/run-fast-tests.py``/``bin/run-full-test-suite.py --yes``, and
# example-retrieval-repo's ``run_tier_tests.py``, whose static-regex token was removed
# by this fix).
# ---------------------------------------------------------------------------

class TestDynamicPrefilterLeg:

    @pytest.fixture
    def ue_addon_repo(self, tmp_path, monkeypatch):
        """example-retrieval-repo-ue-addon's real ``coordinator.local.md`` shape."""
        (tmp_path / ".git").mkdir()
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            "project_type: game-dev\n"
            'fast_test_cmd: "python3 bin/run-fast-tests.py"\n'
            'full_test_cmd: "python3 bin/run-full-test-suite.py --yes"\n'
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
        return tmp_path

    def test_ue_addon_static_regex_misses_both_configured_commands(self):
        """Sanity precondition: neither configured command contains a token
        the static regex alone recognizes -- if this ever starts passing, the
        dynamic leg below is not the thing making the deny tests pass."""
        assert not guard._RUNNER_PREFILTER_RE.search("python3 bin/run-fast-tests.py")
        assert not guard._RUNNER_PREFILTER_RE.search(
            "python3 bin/run-full-test-suite.py --yes"
        )

    @pytest.mark.parametrize("command", [
        "python3 bin/run-fast-tests.py",
        "python3 bin/run-full-test-suite.py --yes",
    ])
    def test_ue_addon_denies_for_subagent(self, ue_addon_repo, free_mutex, command):
        reason = _reason(_enveloped(guard.check)(
            _payload(command, ue_addon_repo, agent_id=_AGENT_ID)))
        assert "configured" in reason

    @pytest.mark.parametrize("command", [
        "python3 bin/run-fast-tests.py",
        "python3 bin/run-full-test-suite.py --yes",
    ])
    def test_ue_addon_denies_for_em(self, ue_addon_repo, free_mutex, command):
        reason = _reason(_enveloped(guard.check)(_payload(command, ue_addon_repo)))
        assert "authorization grant" in reason

    def test_example_retrieval_repo_run_tier_tests_denies_without_static_token(
            self, tmp_path, monkeypatch, free_mutex):
        """example-retrieval-repo's shape, with the hand-added ``run_tier_tests`` static
        token removed -- the dynamic leg alone must reach the same deny."""
        assert not guard._RUNNER_PREFILTER_RE.search(
            "python project_rag_scripts/run_tier_tests.py --tier sufficient"
        )
        (tmp_path / ".git").mkdir()
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            'fast_test_cmd: "python project_rag_scripts/run_tier_tests.py --tier sufficient"\n'
            'full_test_cmd: "python -m pytest --timeout=300"\n'
            "---\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        reason = _reason(_enveloped(guard.check)(_payload(
            "python project_rag_scripts/run_tier_tests.py --tier sufficient",
            tmp_path, agent_id=_AGENT_ID,
        )))
        assert "configured" in reason

    def test_env_var_configured_bespoke_runner_denies(self, tmp_path, monkeypatch, free_mutex):
        """The env-var source (``resolve_validation_cmd`` Step 1) widens the
        prefilter too, independent of ``coordinator.local.md`` and of
        ``cwd``/repo-root resolution.

        Uses an ARGUMENT-bearing configured command (``--all``), not a bare
        single-token one -- ``_segment_contains`` deliberately never matches
        a zero-argument configured segment (see that function's own
        docstring: a bare runner name is left to the generic shape
        classifier instead), which is orthogonal to this dynamic-prefilter
        fix and would fail this test for a pre-existing reason unrelated to
        it."""
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
        monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "bin/run-the-suite.sh --all")
        monkeypatch.delenv("COORDINATOR_FULL_TEST_CMD", raising=False)
        assert not guard._RUNNER_PREFILTER_RE.search("bin/run-the-suite.sh --all")
        reason = _reason(_enveloped(guard.check)(
            _payload("bin/run-the-suite.sh --all", tmp_path, agent_id=_AGENT_ID)))
        assert "configured" in reason

    def test_non_test_command_still_allowed(self, ue_addon_repo, free_mutex):
        """A command sharing no token with either configured tier stays
        allowed -- the dynamic leg must not widen the gate open for
        everything just because a repo has configured commands."""
        assert _enveloped(guard.check)(_payload("git status", ue_addon_repo)) is None
        assert _enveloped(guard.check)(_payload("echo hello", ue_addon_repo)) is None

    def test_scoped_pytest_still_allowed_in_dynamic_repo(self, ue_addon_repo, free_mutex):
        """A Tier-T-scoped ``pytest`` invocation stays allowed even in a repo
        whose dynamic leg is populated -- ``pytest`` itself still matches the
        STATIC regex and is classified/scoped exactly as before; this pins
        that the new leg does not change that pre-existing behavior."""
        command = "pytest bin/test_x.py::test_y"
        _assert_allowed(_enveloped(guard.check)(_payload(command, ue_addon_repo, agent_id=_AGENT_ID)))

    def test_cheap_repo_root_never_shells_out(self, tmp_path, monkeypatch):
        """``_cheap_repo_root`` must not spawn a subprocess -- pins the
        hot-path-cost constraint directly by making any subprocess spawn
        raise."""
        def _boom(*a, **k):
            raise AssertionError("subprocess spawned by _cheap_repo_root")
        monkeypatch.setattr(subprocess, "run", _boom)
        monkeypatch.setattr(subprocess, "Popen", _boom)
        (tmp_path / "a" / "b" / "c").mkdir(parents=True)
        (tmp_path / ".git").mkdir()
        assert guard._cheap_repo_root(str(tmp_path / "a" / "b" / "c")) == str(tmp_path)

    def test_cheap_repo_root_returns_none_outside_a_repo(self, tmp_path):
        assert guard._cheap_repo_root(str(tmp_path)) is None

    def test_local_md_head_tokens_drops_interpreter_names(self, tmp_path):
        (tmp_path / "coordinator.local.md").write_text(
            "---\n"
            'fast_test_cmd: "python3 bin/run-fast-tests.py"\n'
            "---\n",
            encoding="utf-8",
        )
        tokens = guard._local_md_head_tokens(str(tmp_path))
        assert "run-fast-tests.py" in tokens
        assert "python3" not in tokens

    def test_tokens_from_cmd_value_reaches_stopwords_constant_without_crashing(self):
        """Regression for a ``NameError: _DYNAMIC_PREFILTER_TOKEN_STOPWORDS``
        crash reported live (two independent agents, one via a ``python3 -c``
        invocation, one via a PowerShell ``[DateTimeOffset]`` call) while this
        module carried a forward reference to that constant -- exercises the
        REAL call path (``_tokens_from_cmd_value``, the same helper
        ``_dynamic_prefilter_hit`` -> ``_env_head_tokens``/
        ``_local_md_head_tokens`` reach on every dynamic-prefilter-leg call),
        not merely an existence assertion on the constant (which would have
        passed even with the forward reference broken, since a plain
        same-process import always finishes executing the whole module before
        any function is callable -- the crash's real trigger was a
        concurrently-edited copy of this source file on the shared tree, not
        a within-process ordering bug; source-order is still the right fix
        because it closes the window a partial/mid-write read of this file
        can land in, and it is what the structural test below pins)."""
        assert guard._tokens_from_cmd_value("python3 bin/run-fast-tests.py") == [
            "run-fast-tests.py"
        ]
        assert guard._tokens_from_cmd_value("sh -c") == []

    def test_dynamic_prefilter_stopwords_constant_defined_before_first_use(self):
        """Structural pin: ``_DYNAMIC_PREFILTER_TOKEN_STOPWORDS`` (and the
        ``_WRAPPER_WORDS``/``_SHELL_C_INTERPRETERS`` sets it composes) must be
        ASSIGNED at module scope before the source line of its first use
        inside a function body -- catches a reintroduced forward reference
        (the module docstring comment this repo carried, "defined further
        below") via source position rather than via runtime behavior, since
        a same-process import can never observe the NameError a forward
        reference risks (the whole module finishes executing before any of
        its functions are callable) -- only a partial/concurrent read of the
        file on disk can, which this test cannot simulate directly."""
        import ast
        import inspect

        source = inspect.getsource(guard)
        tree = ast.parse(source)

        def_lines = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id in (
                    "_DYNAMIC_PREFILTER_TOKEN_STOPWORDS",
                    "_WRAPPER_WORDS",
                    "_SHELL_C_INTERPRETERS",
                ):
                    def_lines.setdefault(target.id, node.lineno)

        assert set(def_lines) == {
            "_DYNAMIC_PREFILTER_TOKEN_STOPWORDS",
            "_WRAPPER_WORDS",
            "_SHELL_C_INTERPRETERS",
        }

        first_use_line = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_tokens_from_cmd_value":
                for inner in ast.walk(node):
                    if (
                        isinstance(inner, ast.Name)
                        and inner.id == "_DYNAMIC_PREFILTER_TOKEN_STOPWORDS"
                        and isinstance(inner.ctx, ast.Load)
                    ):
                        first_use_line = inner.lineno
                        break

        assert first_use_line is not None, (
            "expected _tokens_from_cmd_value to reference "
            "_DYNAMIC_PREFILTER_TOKEN_STOPWORDS"
        )
        for name, lineno in def_lines.items():
            assert lineno < first_use_line, (
                f"{name} defined at line {lineno}, at or after its first use "
                f"at line {first_use_line} -- reintroduces the forward-"
                f"reference ordering bug"
            )


@pytest.mark.parametrize("flag", ["--version", "-V", "--help", "-h", "--markers"])
def test_pytest_info_only_flags_are_not_a_suite_run(flag):
    """`python -m pytest --version` prints and exits before collection; it
    was blocked as a full-suite run."""
    assert guard._classify_python_module(["python", "-m", "pytest", flag], ["tests"], None) is None
    assert guard._classify_pytest([flag], ["tests"], None, "pytest") is None


@pytest.mark.parametrize("args,expected", [
    (["--version"], True), (["tests/", "-n", "8", "-h"], True), (["-k", "name", "--markers"], True),
    (["-k", "--version"], False), (["-m", "-h"], False), (["--", "--help"], False), (["--version", "$(pytest)"], False), (["-h", "`pytest`"], False), (["tests/"], False), ([], False),
])
def test_an_info_flag_counts_only_as_a_flag_of_its_own(args, expected):
    assert guard._pytest_prints_info_only(args) is expected


def test_argsfile_unreadable_is_opaque_suite_shaped(tmp_path):
    missing = str(tmp_path / "nope.txt")
    assert guard._classify_pytest(["@" + missing, "-n", "7"], ["tests"], str(tmp_path), "pytest") == "pytest"
    assert guard._classify_python_module(
        ["python3", "-m", "pytest", "@" + missing], ["tests"], str(tmp_path)
    ) == "python -m pytest"


def test_argsfile_unreadable_beside_a_real_scope_is_still_suite_shaped(tmp_path):
    args = ["@" + str(tmp_path / "nope.txt"), "tests/test_a.py"]
    assert guard._classify_pytest(args, ["tests"], str(tmp_path), "pytest") == "pytest"


def test_argsfile_entries_are_classified(tmp_path):
    scoped = tmp_path / "scoped.txt"
    scoped.write_text("tests/test_a.py\ntests/test_b.py::t\n", encoding="utf-8")
    broad = tmp_path / "broad.txt"
    broad.write_text("tests\n", encoding="utf-8")
    assert guard._classify_pytest(["@" + str(scoped)], ["tests"], str(tmp_path), "pytest") is None
    assert guard._classify_pytest(["@scoped.txt"], ["tests"], str(tmp_path), "pytest") is None
    assert guard._classify_pytest(["@" + str(broad)], ["tests"], str(tmp_path), "pytest") == "pytest"


def test_argsfile_command_without_mutex_is_denied_through_check(tmp_path):
    missing = "@" + str(tmp_path / "nope.txt")
    cmd = "python3 -m pytest %s -n 7" % missing
    assert guard.classify_command(cmd, cwd=str(tmp_path))


_LAUNCHERS = [
    "box-launch-windowless",
    "box-launch-windowless.py",
    "python coordinator/bin/box-launch-windowless.py",
    "bin/box-launch-windowless.cmd",
]


@pytest.mark.parametrize("launcher", _LAUNCHERS)
def test_launcher_wrapped_pytest_classified_like_direct(tmp_path, launcher):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    cwd = str(tmp_path)
    for tail in ("python -m pytest", "pytest -n 7", "python -m pytest tests"):
        wrapped = "%s --log l.txt -- %s" % (launcher, tail)
        assert bool(guard.classify_command(wrapped, cwd=cwd)) == bool(
            guard.classify_command(tail, cwd=cwd)), tail
    assert guard.classify_command(
        "%s --log l.txt -- python -m pytest -n 7" % launcher, cwd=cwd)
    assert not guard.classify_command(
        "%s -- python -m pytest tests/test_a.py" % launcher, cwd=cwd)


@pytest.mark.parametrize("launcher", _LAUNCHERS)
def test_launcher_without_separator_classified_like_direct(tmp_path, launcher):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    cwd = str(tmp_path)
    for flags in ("", "--log l.txt ", "--log l.txt --cwd d "):
        assert guard.classify_command(
            "%s %spython -m pytest" % (launcher, flags), cwd=cwd)
        assert guard.classify_command(
            "%s %spytest -n 7" % (launcher, flags), cwd=cwd)
        assert not guard.classify_command(
            "%s %spython -m pytest tests/test_a.py" % (launcher, flags), cwd=cwd)


@pytest.mark.parametrize("launcher", ["", "box-launch-windowless --log l.txt -- ",
                                      "box-launch-windowless "])
@pytest.mark.parametrize("content", [None, "", "\n  \n"])
def test_argsfile_only_empty_or_missing_is_refused(tmp_path, launcher, content):
    args = tmp_path / "files.args"
    if content is not None:
        args.write_text(content, encoding="utf-8")
    posix = args.as_posix()
    cmd = "%spython -m pytest -q @%s" % (launcher, posix)
    assert guard.classify_command(cmd, cwd=str(tmp_path))


def test_argsfile_only_nonempty_scoped_is_allowed_through_launcher(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    args = tmp_path / "files.args"
    args.write_text("tests/test_a.py\n", encoding="utf-8")
    posix = args.as_posix()
    cmd = "box-launch-windowless -- python -m pytest @%s" % posix
    assert not guard.classify_command(cmd, cwd=str(tmp_path))


@pytest.fixture
def dir_tree(tmp_path):
    for sub in ("coordinator_core", "tests/sub", "tests/sub2"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    (tmp_path / "tests" / "test_b.py").write_text("", encoding="utf-8")
    (tmp_path / "tests" / "solo").mkdir()
    (tmp_path / "tests" / "solo" / "test_only.py").write_text("", encoding="utf-8")
    return str(tmp_path)


def _pytest_verdict(args, cwd):
    return guard._classify_pytest(args, ["coordinator_core"], cwd, "pytest")


@pytest.mark.parametrize("args", [
    ["coordinator_core/"], ["coordinator_core"], ["."], ["./"],
    ["tests"], ["tests/"], ["./tests"],
])
def test_positional_directory_is_broad(dir_tree, args):
    assert _pytest_verdict(args, dir_tree) == "pytest"


@pytest.mark.parametrize("args", [
    ["tests/*"], ["tests/test_*.py"], ["tests/sub*"], ["tests/**"], ["tests/nomatch_*"],
])
def test_glob_over_directories_or_many_files_is_broad(dir_tree, args):
    assert _pytest_verdict(args, dir_tree) == "pytest"


@pytest.mark.parametrize("args", [
    ["tests/test_a.py"], ["tests/test_a.py::test_x"], ["tests/solo/test_*.py"],
    ["tests/test_a.py", "tests/test_b.py::t"],
])
def test_file_node_and_single_file_glob_stay_narrow(dir_tree, args):
    assert _pytest_verdict(args, dir_tree) is None


@pytest.mark.parametrize("args", [["tests/::test_x"], ["tests::test_x"]])
def test_node_id_on_a_directory_is_broad(dir_tree, args):
    assert _pytest_verdict(args, dir_tree) == "pytest"


@pytest.mark.parametrize("flags", [
    ["-k", "expr"], ["-m", "unit"], ["--deselect", "tests/test_a.py::t"],
    ["--ignore", "tests/sub"], ["--ignore=tests/sub"], ["-k=expr"],
])
def test_selection_flags_do_not_narrow_a_directory(dir_tree, flags):
    assert _pytest_verdict(["tests"] + flags, dir_tree) == "pytest"
    assert _pytest_verdict(flags + ["tests/"], dir_tree) == "pytest"
    assert _pytest_verdict(flags + ["tests/test_a.py"], dir_tree) is None


@pytest.mark.parametrize("flags", [
    ["-m", "unit"], ["--deselect", "tests/test_a.py::t"], ["--ignore", "tests/sub"],
])
def test_flag_only_runs_without_a_positional_are_broad(dir_tree, flags):
    assert _pytest_verdict(flags, dir_tree) == "pytest"


@pytest.mark.parametrize("args", [
    ["--pyargs", "pkg"], ["--pyargs", "pkg.sub"], ["--pyargs", "pkg/sub"],
    ["--pyargs", "pkg", "-k", "expr"],
])
def test_pyargs_package_is_broad(dir_tree, args):
    assert _pytest_verdict(args, dir_tree) == "pytest"


def test_pyargs_node_id_stays_narrow(dir_tree):
    assert _pytest_verdict(["--pyargs", "pkg.test_mod::test_x"], dir_tree) is None


def test_directory_positional_is_suite_shaped_through_classify_command(dir_tree):
    assert guard.classify_command("pytest tests/", cwd=dir_tree) or guard.classify_command(
        "python -m pytest tests", cwd=dir_tree)
    assert guard.classify_command("pytest tests/test_a.py", cwd=dir_tree) == []


def test_bare_pytest_is_still_suite_shaped():
    assert guard._classify_python_module(["python", "-m", "pytest"], ["tests"], None) == "python -m pytest"


@pytest.mark.parametrize("flag", ["--rootdir", "--confcutdir", "--config-file"])
def test_value_flag_dot_does_not_unscope_explicit_test_file(repo, free_mutex, flag):
    command = "python -m pytest %s . coordinator_core/x/tests/test_y.py -q" % flag
    assert guard.classify_command(command, cwd=str(repo)) == []
    _assert_allowed(_enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)))


def test_rootdir_dot_alone_is_still_unscoped(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(guard, "_tier_u_grant", lambda cwd: (False, None))
    command = "python -m pytest --rootdir ."
    assert guard.classify_command(command, cwd=str(repo)) != []
    assert _enveloped(guard.check)(_payload(command, repo, agent_id=_AGENT_ID)) is not None


@pytest.fixture
def pnpm_fast_cmd(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(
        guard, "_configured_test_cmds",
        lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pnpm test", 0)],
    )
    return repo


@pytest.mark.parametrize("launcher", ["pnpm exec", "pnpm dlx", "yarn exec", "npm exec --", "npm exec"])
def test_pm_exec_scoped_spec_is_not_the_configured_pnpm_test_suite(pnpm_fast_cmd, launcher):
    cmd = "%s playwright test e2e/x.spec.ts" % launcher
    assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd, agent_id=_AGENT_ID)) is None
    assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd)) is None


def test_pm_exec_classifies_exactly_as_npx_and_bare(pnpm_fast_cmd):
    for cmd in (
        "playwright test -c playwright.auth.config.ts",
        "vitest run",
        "vitest run src/a.test.ts",
    ):
        verdicts = {
            launcher: _enveloped(guard.check)(_payload("%s%s" % (launcher, cmd), pnpm_fast_cmd, agent_id=_AGENT_ID)) is None
            for launcher in ("", "npx ", "pnpm exec ")
        }
        assert len(set(verdicts.values())) == 1, (cmd, verdicts)


def test_pm_exec_whole_suite_runner_still_denied(pnpm_fast_cmd):
    out = _enveloped(guard.check)(_payload("pnpm exec vitest run", pnpm_fast_cmd, agent_id=_AGENT_ID))
    assert out is not None


def test_pnpm_test_package_script_keeps_its_verdict(pnpm_fast_cmd):
    for cmd in ("pnpm test", "pnpm run test -- x.test.ts"):
        assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd, agent_id=_AGENT_ID)) is not None


@pytest.mark.parametrize("cmd", [
    "pnpm tsx scripts/ddct-probe.ts --all",
    "pnpm tsx scripts/ddct-probe.ts --all --verbose",
    "pnpm tsx scripts/ddct-probe.ts --all test",
    "pnpm tsx scripts/ddct-probe.ts --all --filter test",
    "pnpm tsx scripts/ddct-probe.ts --all -- test",
    "pnpm tsx scripts/ddct-probe.ts --all 2>&1 | tee out.log",
    "mkdir -p out/probe && ls out/probe && pnpm tsx scripts/ddct-probe.ts --all --base https://playeratlas.web.app --entity test",
    "pnpm scripts/ddct-probe.ts test",
    "yarn node scripts/probe.mjs --suite test",
])
def test_script_cli_sharing_a_token_with_pnpm_test_is_not_the_configured_suite(pnpm_fast_cmd, cmd):
    assert guard.classify_command(cmd, cwd=str(pnpm_fast_cmd)) == []
    assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd, agent_id=_AGENT_ID)) is None
    assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd)) is None


@pytest.mark.parametrize("cmd", [
    "pnpm test",
    "pnpm test --all",
    "pnpm -r test",
    "pnpm run test",
    "pnpm test src/a.test.ts",
    "pnpm test scripts/ddct-probe.ts",
])
def test_script_cli_carve_out_keeps_real_pnpm_test_runs_denied(pnpm_fast_cmd, cmd):
    assert guard.classify_command(cmd, cwd=str(pnpm_fast_cmd)) != []
    assert _enveloped(guard.check)(_payload(cmd, pnpm_fast_cmd, agent_id=_AGENT_ID)) is not None


def test_script_cli_carve_out_does_not_apply_when_config_names_the_script(repo, free_mutex, monkeypatch):
    monkeypatch.setattr(
        guard, "_configured_test_cmds",
        lambda root: [guard.ConfiguredCmd("fast_test_cmd", "pnpm tsx scripts/run-suite.ts --all", 0)],
    )
    cmd = "pnpm tsx scripts/run-suite.ts --all -q"
    assert _enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT_ID)) is not None


def test_pm_exec_without_a_runner_is_not_peeled():
    assert guard._strip_command_prefix(["pnpm", "exec"]) == ["pnpm", "exec"]
    assert guard._strip_command_prefix(["pnpm", "test"]) == ["pnpm", "test"]


class TestReuseFreshDeferral:
    """A ``--reuse-fresh`` with-suite-mutex segment skips the grant and mutex
    legs; every other shape keeps them."""

    @pytest.mark.parametrize("command", [
        "with-suite-mutex --reuse-fresh -- pytest",
        "with-suite-mutex --owner-label x --reuse-fresh -- python -m pytest",
        "with-suite-mutex --collection fast --reuse-fresh --max-runtime 5 -- pytest",
        "cd . && with-suite-mutex --reuse-fresh -- pytest",
        "FOO=1 with-suite-mutex --reuse-fresh -- pytest",
    ])
    def test_allows_without_grant_or_free_mutex(self, grant_repo, held_mutex, command):
        assert _enveloped(guard.check)(_payload(command, grant_repo)) is None

    @pytest.mark.parametrize("command", [
        "with-suite-mutex -- pytest --reuse-fresh",
        "with-suite-mutex --owner-label --reuse-fresh -- python -m pytest",
        "with-suite-mutex --collection --reuse-fresh -- python -m pytest",
        "with-suite-mutex --max-runtime --reuse-fresh -- python -m pytest",
        "with-suite-mutex --reuse-fresh -- true && python -m pytest",
        "with-suite-mutex --reuse-fresh -- pytest && with-suite-mutex -- pytest",
        "with-suite-mutex -- pytest",
        "pytest",
    ])
    def test_denies_when_flag_absent_misplaced_or_decoyed(self, grant_repo, free_mutex, command):
        assert _enveloped(guard.check)(_payload(command, grant_repo)) is not None

    def test_subagent_still_denied(self, grant_repo, free_mutex):
        out = _enveloped(guard.check)(_payload(
            "with-suite-mutex --reuse-fresh -- pytest", grant_repo, agent_id=_AGENT_ID))
        assert out is not None


class TestWaitFlagDeferral:
    """The ``--wait`` form the mutex refusal recommends passes while the mutex
    is held; bare, non-wait wrapped and decoyed shapes stay denied."""

    @pytest.mark.parametrize("command", [
        "with-suite-mutex --wait --wait-timeout 1800 -- pytest",
        # The wrapper itself rejects `--wait -- <cmd>` without running <cmd>.
        "with-suite-mutex --wait -- python -m pytest",
        "with-suite-mutex --wait-timeout 60 --wait -- pytest",
        "cd . && with-suite-mutex --wait --wait-timeout 5 -- pytest",
    ])
    def test_allows_while_mutex_held(self, grant_repo, held_mutex, command):
        assert _enveloped(guard.check)(_payload(command, grant_repo)) is None

    @pytest.mark.parametrize("command", [
        "with-suite-mutex -- pytest",
        "pytest",
        "with-suite-mutex --wait-timeout 1800 -- pytest",
        "with-suite-mutex -- pytest --wait",
        "with-suite-mutex --wait-timeout --wait -- pytest",
        "with-suite-mutex --wait -- true && python -m pytest",
        "with-suite-mutex --wait -- pytest && with-suite-mutex -- pytest",
    ])
    def test_still_denied_without_the_wait_flag(self, grant_repo, held_mutex, command):
        assert _enveloped(guard.check)(_payload(command, grant_repo)) is not None


def test_script_flag_value_drops_value_word_but_keeps_existing_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests").mkdir()
    value_cfg = ["python", "run.py", "--tier", "fast"]
    assert guard._is_script_flag_value(value_cfg, "fast") is True
    assert guard._runner_positionals(value_cfg) == []
    dir_cfg = ["python", "run.py", "--verbose", "tests"]
    assert guard._is_script_flag_value(dir_cfg, "tests") is False
    assert guard._runner_positionals(dir_cfg) == ["tests"]
