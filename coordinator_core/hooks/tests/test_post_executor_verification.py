"""The main EM re-verifying an executor's work: second pytest run and scratch .py writes deny."""

from __future__ import annotations

import json
import os
import tempfile

import pytest

from coordinator_core.bash_guards import guard_post_executor_verification as g
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.hooks import nudge_em_code_dispatch as nd
from coordinator_core.hooks.dispatch_escape import ESCAPE_LOG_NAME
from coordinator_core.session_hub_path import session_dir_for

pytestmark = pytest.mark.complete

SID = "sess-verify-1"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(nd, "_is_bootstrap_or_out_of_repo", lambda p: False)
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / "pkg").mkdir()
    (tmp_path / "repo" / "pkg" / "__init__.py").write_text("")
    (tmp_path / "repo" / "tools").mkdir()
    g._PKG_CACHE.clear()


@pytest.fixture
def repo(tmp_path):
    return tmp_path / "repo"


def _executor_ran(repo, agent_type="coordinator:executor") -> None:
    d = session_dir_for(repo / ".git", SID)
    d.mkdir(parents=True)
    (d / "dispatched-agents.txt").write_text(f"abcdef0123456789\tsonnet\t{agent_type}\t1\n")


def _bash(repo, cmd: str) -> dict:
    return {"tool_name": "Bash", "session_id": SID, "cwd": str(repo), "tool_input": {"command": cmd}}


_VERIFYING = "import pkg, pytest\npytest.main(['pkg'])\n"


def _write(repo, path: str, tool="Write", content: str = _VERIFYING) -> dict:
    return {
        "tool_name": tool,
        "session_id": SID,
        "cwd": str(repo),
        "tool_input": {"file_path": path, "content": content},
    }


def _denied(out) -> bool:
    out = envelope_of(out, "em")
    return out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny"


def _unflagged(out) -> bool:
    """No verification verdict: no deny, and no test-runner advisory (the generic dispatch nudge may ride)."""
    if out is None:
        return True
    hso = out["hookSpecificOutput"]
    return hso.get("permissionDecision") != "deny" and "test-runner" not in hso.get("additionalContext", "")


def _advised(out) -> bool:
    """A Write/Edit verdict that is an allow carrying the advisory line, never a deny."""
    if out is None:
        return False
    hso = out["hookSpecificOutput"]
    return hso.get("permissionDecision") == "allow" and "test-runner" in hso.get("additionalContext", "")


def test_no_executor_yet_pytest_is_free(repo) -> None:
    for _ in range(3):
        assert g.check(_bash(repo, "python -m pytest pkg")) is None


def test_first_pytest_allowed_second_denied(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    out = envelope_of(g.check(_bash(repo, "pytest pkg -q")), "em")
    assert _denied(out)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "engine-ask" not in reason and "sizing" not in reason
    assert "test-runner" in reason
    assert "No self-escape" in reason and "honoured once." in reason


def test_grep_pytest_not_counted(repo) -> None:
    _executor_ran(repo)
    for _ in range(3):
        assert g.check(_bash(repo, "grep -rn pytest coordinator_core")) is None
    assert g.check(_bash(repo, "pytest pkg")) is None


def test_non_executor_dispatch_does_not_arm(repo) -> None:
    _executor_ran(repo, "coordinator:test-runner")
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert g.check(_bash(repo, "pytest pkg")) is None


def test_subagent_exempt(repo) -> None:
    _executor_ran(repo)
    p = _bash(repo, "pytest pkg")
    p["agent_id"] = "a1"
    assert g.check(p) is None and g.check(p) is None


def test_autonomous_still_routes_bash_verification(repo, monkeypatch) -> None:
    _executor_ran(repo)
    monkeypatch.setattr("coordinator_core.session.mode_resolution.resolve_mode", lambda k, sid: True)
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))


def test_autonomous_scratch_write_is_never_denied(repo, monkeypatch) -> None:
    _executor_ran(repo)
    assert not _denied(nd.op(_write(repo, str(repo / "scratch" / "probe.py"))))


def _sidecar(repo, status: str) -> None:
    from coordinator_core.session.machinery_paths import share_dir

    d = share_dir(str(repo), SID)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "coordinator-executor.a1.md"), "w", encoding="utf-8") as fh:
        fh.write(f"---\nstatus: {status}\nagent_type: coordinator:executor\n---\n")


def _armed_with_reason(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    with open(nd.dispatch_nudge_sentinel_path(SID), "w", encoding="utf-8") as fh:
        fh.write("need a wider run\n")


def test_reason_without_grant_or_failure_denied_not_consumed(repo) -> None:
    _armed_with_reason(repo)
    assert _denied(g.check(_bash(repo, "pytest pkg")))
    assert os.path.exists(nd.dispatch_nudge_sentinel_path(SID))


def test_non_failed_executor_with_reason_denied(repo) -> None:
    _armed_with_reason(repo)
    _sidecar(repo, "complete")
    assert _denied(g.check(_bash(repo, "pytest pkg")))
    assert os.path.exists(nd.dispatch_nudge_sentinel_path(SID))


def test_pm_grant_honoured(repo) -> None:
    from coordinator_core.session import guard_unlock_sentinel as gus

    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    gus.sentinel_path(SID, g.GUARD_NAME).write_text("")
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))


def test_reasoned_sentinel_allows_and_logs(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))
    with open(nd.dispatch_nudge_sentinel_path(SID), "w", encoding="utf-8") as fh:
        fh.write("need a wider run\n")
    _sidecar(repo, "blocked")
    assert g.check(_bash(repo, "pytest pkg")) is None
    logs = list((repo / ".coordinator-local").rglob(ESCAPE_LOG_NAME))
    assert len(logs) == 1
    assert json.loads(logs[0].read_text().splitlines()[0])["reason"] == "need a wider run"
    assert not os.path.exists(nd.dispatch_nudge_sentinel_path(SID))
    assert _denied(g.check(_bash(repo, "pytest pkg")))


def test_scratch_py_verifying_write_after_executor_is_advisory_only(repo) -> None:
    _executor_ran(repo)
    out = nd.op(_write(repo, str(repo / "scratch" / "probe.py")))
    assert _advised(out)
    assert not _denied(out)


_STAGE_HELPER = (
    "import subprocess\nimport pkg\n"
    '"""Index-only staging helper; not a pytest or unittest run."""\n'
    "# pytest is not invoked here\n"
    "subprocess.run(['git', 'update-index', '--add', 'a.py'])\n"
)


def test_stage_helper_naming_runner_only_in_text_never_matches(repo) -> None:
    _executor_ran(repo)
    assert g.written_text_verifies(_write(repo, str(repo / "scratch" / "stage_own.py"), content=_STAGE_HELPER), "x", str(repo)) is False
    assert _unflagged(nd.op(_write(repo, str(repo / "scratch" / "stage_own.py"), content=_STAGE_HELPER)))


def test_post_executor_verification_is_not_a_deny_registry_guard() -> None:
    from coordinator_core.deny_registry import GUARD_DENY_CLASS

    assert g.GUARD_NAME not in GUARD_DENY_CLASS


def test_scratch_launcher_config_edit_allowed_after_executor(repo, tmp_path) -> None:
    _executor_ran(repo)
    launcher = tmp_path / "other-repo" / "scratch" / "metahuman-affordance" / "mh-run-full.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("import os\nimport pkg\n", encoding="utf-8")
    payload = {
        "tool_name": "Edit",
        "session_id": SID,
        "cwd": str(repo),
        "tool_input": {
            "file_path": str(launcher),
            "old_string": "import os\n",
            "new_string": 'import os\nos.environ["EXAMPLE_RETRIEVAL_REPO_MEM_CAP_GIB_DERIVE"] = "6"\n',
        },
    }
    assert _unflagged(nd.op(payload))


def test_scratch_non_test_probe_write_allowed_after_executor(repo) -> None:
    _executor_ran(repo)
    probe = "import pkg\nprint(pkg.__name__)\n"
    assert _unflagged(nd.op(_write(repo, str(repo / "scratch" / "probe.py"), content=probe)))


def test_scratch_edit_adding_runner_to_repo_importing_file_advised(repo) -> None:
    _executor_ran(repo)
    path = repo / "scratch" / "probe.py"
    path.parent.mkdir()
    path.write_text("import pkg\n", encoding="utf-8")
    payload = _write(repo, str(path), tool="Edit")
    payload["tool_input"] = {"file_path": str(path), "old_string": "import pkg\n", "new_string": "import pkg\nimport pytest\npytest.main([])\n"}
    assert _advised(nd.op(payload))


def test_scratch_write_running_measure_against_repo_advised(repo) -> None:
    _executor_ran(repo)
    content = "import pkg\nimport subprocess\nsubprocess.run(['python', '-m', 'pkg.benchmarks.measure', '--', 'x'])\n"
    assert _advised(nd.op(_write(repo, str(repo / "scratch" / "probe.py"), content=content)))


_GLOB_HELPER = "import glob, json\nprint(json.dumps(sorted(glob.glob('docs/plans/*.md'))))\n"


@pytest.mark.parametrize("content", [
    _GLOB_HELPER,
    "import pkg\nprint(pkg)\n",
    "import pytest\nprint(pytest)\n",
])
def test_scratch_py_write_not_naming_runner_and_repo_allowed_after_executor(repo, content) -> None:
    _executor_ran(repo)
    assert _unflagged(nd.op(_write(repo, str(repo / "scratch" / "mise-plans.py"), content=content)))


def test_scratch_py_edit_adding_verification_advised_after_executor(repo) -> None:
    _executor_ran(repo)
    payload = _write(repo, str(repo / "scratch" / "probe.py"), tool="Edit")
    payload["tool_input"] = {"file_path": str(repo / "scratch" / "probe.py"), "new_string": _VERIFYING}
    assert _advised(nd.op(payload))


def test_scratch_py_write_before_executor_draws_no_dispatch_nudge(repo) -> None:
    assert not nd.op(_write(repo, str(repo / "scratch" / "probe.py")))


def test_scratch_md_write_allowed_after_executor(repo) -> None:
    _executor_ran(repo)
    assert _unflagged(nd.op(_write(repo, str(repo / "scratch" / "notes.md"))))


def test_scratch_py_sentinel_allows_and_logs(repo) -> None:
    _executor_ran(repo)
    with open(nd.dispatch_nudge_sentinel_path(SID), "w", encoding="utf-8") as fh:
        fh.write("one-off probe\n")
    _sidecar(repo, "blocked")
    assert _unflagged(nd.op(_write(repo, str(repo / "scratch" / "probe.py"))))
    assert len(list((repo / ".coordinator-local").rglob(ESCAPE_LOG_NAME))) == 1
    assert _advised(nd.op(_write(repo, str(repo / "scratch" / "probe.py"))))


def test_free_first_run_does_not_spend_the_sentinel(repo) -> None:
    _executor_ran(repo)
    with open(nd.dispatch_nudge_sentinel_path(SID), "w", encoding="utf-8") as fh:
        fh.write("saved for later\n")
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert os.path.exists(nd.dispatch_nudge_sentinel_path(SID))


@pytest.mark.parametrize("cmd", [
    "SP=/s; with-suite-mutex -- timeout 900 python3 -m pytest tests/ -q -k ledger > $SP/a 2>&1",
    "n=$(timeout 120 python3 -m pytest t.py --collect-only -q | wc -l)",
    "for f in a.py b.py; do n=$(timeout 120 python3 -m pytest $f -q | tail -1); echo $n; done",
    "with-suite-mutex -- timeout 600 bash -c 'for i in 1 2; do python3 -m pytest pkg -q; done'",
    "nice -n 5 nohup time pytest pkg",
])
def test_wrapped_pytest_is_counted(cmd) -> None:
    assert g.runs_pytest(cmd)


@pytest.mark.parametrize("cmd", [
    "timeout 5 grep -rn pytest x",
    "for f in a; do grep pytest $f; done",
    "x=$(git log | grep pytest)",
    "bash -c 'echo pytest'",
])
def test_wrapped_non_pytest_not_counted(cmd) -> None:
    assert not g.runs_pytest(cmd)


@pytest.mark.parametrize("cmd", [
    "python3 -c 'from pkg.mod import f; import pytest; pytest.main([f()])'",
    "python3 -c 'import os, pkg, unittest'",
    "timeout 60 python3 -c 'import pkg.x as m, pytest; m.run()'",
    "n=$(python3 -c 'from pkg import a; import pytest' | wc -l)",
    "python3 -I /elsewhere/scratchpad/census.py",
    "python3 -I ../scratch/probe.py",
    "bash -c 'python3 -c \"import pkg, pytest\"'",
    "ls scratch && python3 - <<'PY'\nimport importlib.util, pytest\nm = load(\"pkg/mod.py\", \"a\")\nPY",
    "python3 <<PY\nfrom pkg import a\nimport unittest\nPY",
    "python3 -c 'import pytest; spec_from_file_location(\"m\", \"./pkg/mod.py\")'",
])
def test_probe_forms_counted(repo, cmd, tmp_path) -> None:
    for rel in ("elsewhere/scratchpad/census.py", "scratch/probe.py"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("import pkg, pytest\npytest.main(['a.py'])\n")
    cmd = cmd.replace("/elsewhere/", (tmp_path / "elsewhere").as_posix() + "/").replace("../scratch", (tmp_path / "scratch").as_posix())
    assert g.runs_verification(cmd, str(repo), str(repo))


def _script(tmp_path, rel: str, source: str) -> str:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path.as_posix()


@pytest.mark.parametrize("rel,source", [
    ("scratchpad/census.py", "import pytest\nfrom pkg.mod import f\nf()\n"),
    ("scratch/probe.py", "import os, pkg, pytest\n"),
    ("tmp/probe.py", "import pytest\nspec_from_file_location('m', './pkg/mod.py')\n"),
])
def test_scratch_script_importing_repo_counted(repo, tmp_path, rel, source) -> None:
    path = _script(tmp_path, rel, source)
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))


def test_scratch_script_relative_path_counted(repo, tmp_path) -> None:
    _script(tmp_path, "scratch/probe.py", "import pkg, pytest\n")
    assert g.runs_verification("python3 -I ../scratch/probe.py", str(repo), str(repo))


@pytest.mark.parametrize("rel,source", [
    ("scratchpad/legs.py", "import json, os\nprint(json.dumps({}))\n"),
    ("tmp/audit.py", "import numpy\n"),
])
def test_stdlib_only_scratch_script_not_counted(repo, tmp_path, rel, source) -> None:
    path = _script(tmp_path, rel, source)
    assert not g.runs_verification(f"python3 -I {path}", str(repo), str(repo))


def test_unreadable_scratch_script_fails_open(repo, tmp_path) -> None:
    assert not g.runs_verification(
        f"python3 {tmp_path / 'scratchpad' / 'missing.py'}", str(repo), str(repo)
    )
    assert not g.runs_verification(f"python3 {tmp_path / 'scratchpad'}.py", str(repo), str(repo))


def test_probe_read_is_size_capped(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/big.py", "#" * (g._PROBE_READ_CAP + 10) + "\nimport pkg\n")
    assert not g.runs_verification(f"python3 {path}", str(repo), str(repo))


@pytest.mark.parametrize("cmd", [
    "python3 -c 'from pkg.workstream_complete import apply; apply(plan=1)'",
    "python3 -c 'import pkg'",
    "python3 - <<'PY'\nfrom pkg import register\nprint(register.pin())\nPY",
])
def test_bookkeeping_code_not_verification(repo, cmd) -> None:
    assert not g.runs_verification(cmd, str(repo), str(repo))


@pytest.mark.parametrize("cmd", [
    "python3 - <<'PY'\nfrom pkg import fm\n# keep the pytest-collected description lines\n"
    "fm.rewrite('description: run pytest first')\nPY\npython3 tools/doc-index.py --write",
    "python3 -c 'from pkg import a; a.note(\"unittest and doctest\")'",
    "python3 - <<'PY'\nfrom pkg import a\n\"\"\"docstring naming pytest\"\"\"\nPY",
])
def test_runner_named_only_in_text_not_verification(repo, cmd) -> None:
    assert not g.runs_verification(cmd, str(repo), str(repo))


@pytest.mark.parametrize("cmd", [
    "python3 - <<'PY'\nfrom pkg import a\nimport subprocess\nsubprocess.run(['pytest', 'a.py'])\nPY",
    "python3 -c 'from pkg import a; import pytest; pytest.main()'",
    "python3 -m pytest pkg",
    "python3 -c 'from pkg import a; __import__(\"pytest\").main()'",
    "python3 -c 'from pkg import a; import os; os.system(\"pytest a.py\")'",
    "python3 -c 'from pkg import a; x = (\"pytest\"'",
])
def test_runner_invoked_in_code_is_verification(repo, cmd) -> None:
    assert g.runs_verification(cmd, str(repo), str(repo))


_LEDGER = (
    "import subprocess, pkg\n"
    "subprocess.run(['git', 'log'])\n"
    "STEPS = ['pytest passed', 'unittest skipped']\n"
)


def test_step_ledger_spawning_script_naming_runner_in_labels_passes(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/step_ledger.py", _LEDGER)
    assert not g.runs_verification(f"python3 {path} --record x", str(repo), str(repo))
    _executor_ran(repo)
    assert g.check(_bash(repo, f"python3 {path} --record x")) is None
    assert g.check(_bash(repo, f"python3 {path} --record y")) is None


def test_pytest_after_executor_still_trips(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "python3 -m pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "python3 -m pytest pkg")))
_TRANSCRIPT_SCRIPT = (
    "import json, sys\nfrom pkg import fm\n# which runs were pytest?\n"
    "system = None\n"
    "for line in open(sys.argv[1]):\n"
    "    ev = json.loads(line)\n"
    "    system = ev.get('system')\n"
    "    if 'pytest' in str(ev) or 'unittest' in str(ev):\n"
    "        print(ev.get('type'), system)\n"
)


def test_transcript_analysis_script_allowed_after_executor(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/seq.py", _TRANSCRIPT_SCRIPT)
    mpd = tmp_path / "scratchpad" / "mpd"
    mpd.write_text("{}\n")
    cmd = f"python3 -I {path} {mpd.as_posix()}"
    assert not g.runs_verification(cmd, str(repo), str(repo))
    _executor_ran(repo)
    for _ in range(3):
        assert g.check(_bash(repo, cmd)) is None


def test_scratch_script_spawning_runner_still_counted(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/seq.py", "import pkg, os\nos.system('pytest a.py')\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))
    path = _script(tmp_path, "scratchpad/seq2.py", "import pkg, subprocess\nsubprocess.run(['pytest'])\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))


def test_scratch_script_aliased_subprocess_import_still_counted(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/seq3.py", "import pkg\nfrom subprocess import run\nrun(['pytest'])\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))
    path = _script(tmp_path, "scratchpad/seq4.py", "import pkg, subprocess as sp\nsp.run(['pytest'])\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))
    path = _script(tmp_path, "scratchpad/seq5.py", "import pkg as p, subprocess as sp, json\nsp.run(['pytest'])\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))
    path = _script(tmp_path, "scratchpad/seq6.py", "import pkg\nfrom subprocess import run as r\nr(['pytest'])\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))


def test_scratch_script_aliased_spawn_import_from_os_still_counted(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/seq7.py", "import pkg\nfrom os import system as sh\nsh('pytest a.py')\n")
    assert g.runs_verification(f"python3 -I {path}", str(repo), str(repo))


def test_script_naming_runner_only_in_text_not_counted(repo, tmp_path) -> None:
    path = _script(tmp_path, "scratchpad/doc.py", 'import pkg\n"""mentions pytest"""\n# unittest\n')
    assert not g.runs_verification(f"python3 {path}", str(repo), str(repo))


def test_read_only_probe_script_is_not_verification(repo, tmp_path) -> None:
    pin = tmp_path / "tmp" / "register_pin.py"
    pin.write_text("from pkg import register\nprint(register.read())\n")
    assert not g.runs_verification(f"python3 {pin}", str(repo), str(repo))
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert g.check(_bash(repo, f"python3 {pin}")) is None
    assert g.check(_bash(repo, "python3 -c 'from pkg.workstream_complete import apply; apply()'")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))


@pytest.mark.parametrize("cmd", [
    "python3 -c 'import os, json; print(1)'",
    "python3 -c 'import numpy'",
    "python3 tools/x.py",
    "python3 -I ./pkg/run.py --flag",
    "python3 -m json.tool f.json",
    "python3 /opt/engine/scripts/rag_work_target_index.py --status",
    "ls pkg",
    "python3 - <<'PY'\nimport json\nprint(json.load(open(\"pkg/data.json\")))\nPY",
    "cat <<EOF > notes.txt\nimport pkg\nEOF",
])
def test_non_probe_forms_not_counted(repo, cmd) -> None:
    assert not g.runs_verification(cmd, str(repo), str(repo))


def _execute_plan_session(repo, status="executing") -> None:
    d = session_dir_for(repo / ".git", SID)
    d.mkdir(parents=True, exist_ok=True)
    (d / "session-shape.json").write_text(json.dumps({"plan": {"path": "docs/plans/p.md"}}))
    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "plans" / "p.md").write_text(f"---\nstatus: {status}\n---\nbody\n")


def test_scoped_pytest_in_execute_plan_session_never_denied(repo) -> None:
    _executor_ran(repo)
    _execute_plan_session(repo)
    (repo / "pkg" / "tests").mkdir(parents=True, exist_ok=True)
    for cmd in ("python -m pytest pkg/test_a.py::t -q", "pytest pkg/tests -q", "pytest pkg/test_a.py -k x"):
        assert g.check(_bash(repo, cmd)) is None


def test_scoped_pytest_never_denied_whatever_the_session_shape(repo) -> None:
    _executor_ran(repo)
    (repo / "pkg" / "tests").mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        for cmd in ("pytest pkg/test_a.py", "pytest pkg/test_a.py::t -q", "pytest pkg/tests -q", "pytest a.py b.py"):
            assert g.check(_bash(repo, cmd)) is None
    many = "pytest " + " ".join(f"pkg/test_a.py::t{i}" for i in range(30))
    assert g.check(_bash(repo, many)) is None
    assert g.check(_bash(repo, many)) is None


def test_scoped_run_does_not_spend_the_free_broad_run(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg/test_a.py")) is None
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))


def test_non_executing_plan_does_not_exempt_a_broad_run(repo) -> None:
    _executor_ran(repo)
    _execute_plan_session(repo, "landed")
    assert g.check(_bash(repo, "pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg")))


@pytest.mark.parametrize("cmd", [
    "pytest",
    "pytest -k foo",
    "pytest -m slow",
    "pytest --pyargs pkg",
    "pytest /elsewhere/test_a.py",
    "pytest ../elsewhere/test_a.py",
    "pytest pkg/test_a.py && pytest",
    "pytest tools -q",
    "pytest coordinator_core",
    "pytest pkg",
])
def test_unscoped_pytest_in_execute_plan_session_still_denied(repo, cmd) -> None:
    _executor_ran(repo)
    _execute_plan_session(repo)
    for d in ("tools", "coordinator_core"):
        (repo / d).mkdir(exist_ok=True)
    assert g.check(_bash(repo, "pytest pkg/test_a.py -k exempt_leaves_counter_untouched")) is None
    # An exempt run does not bump the counter; the probe is the first (free) bump so
    # that ``cmd`` is the second and would be denied.
    assert g.check(_bash(repo, "python3 -c 'import pkg, pytest'")) is None
    assert _denied(g.check(_bash(repo, cmd)))


def _workflow_run_record(monkeypatch, tmp_path) -> None:
    from coordinator_core.hooks import flag_em_poll_in_flight as poll

    d = tmp_path / "wf"
    d.mkdir()
    from coordinator_core import launch_records

    with open(launch_records.record_path(str(d), SID, "t1"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"run_id": "run-1"}))
    monkeypatch.setattr(poll, "_tmpdir", lambda: str(d))


def test_scoped_pytest_after_workflow_run_never_denied(repo, monkeypatch, tmp_path) -> None:
    _executor_ran(repo)
    _workflow_run_record(monkeypatch, tmp_path)
    for _ in range(3):
        assert g.check(_bash(repo, "pytest pkg/test_a.py -q")) is None


def test_unscoped_pytest_after_workflow_run_still_denied(repo, monkeypatch, tmp_path) -> None:
    _executor_ran(repo)
    _workflow_run_record(monkeypatch, tmp_path)
    assert g.check(_bash(repo, "pytest")) is None
    out = envelope_of(g.check(_bash(repo, "pytest")), "em")
    assert _denied(out)
    assert "engine-ask" not in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_probe_shares_pytest_counter(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    out = envelope_of(g.check(_bash(repo, "python3 -c 'import pkg, pytest'")), "em")
    assert _denied(out)
    assert "honoured once." in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_probe_first_free_then_probe_denied(repo, tmp_path) -> None:
    _executor_ran(repo)
    path = _script(tmp_path, "scratchpad/census.py", "import pkg, pytest\n")
    assert g.check(_bash(repo, "python3 -c 'import os'")) is None
    assert g.check(_bash(repo, f"python3 {path}")) is None
    assert _denied(g.check(_bash(repo, f"python3 {path}")))


def test_stdlib_scratch_audit_never_denied_after_executor(repo, tmp_path) -> None:
    _executor_ran(repo)
    path = _script(tmp_path, "scratchpad/legs.py", "import json\n")
    for _ in range(3):
        assert g.check(_bash(repo, f"python3 -I {path}")) is None


def test_no_executor_record_python_script_then_directory_pytest_never_denied(repo, tmp_path) -> None:
    script = tmp_path / "tmp" / "probe.py"
    script.write_text("print(1)\n")
    (repo / "tests").mkdir()
    for cmd in (f"python {script}", "python -m pytest tests", "pytest tests -q"):
        assert g.check(_bash(repo, cmd)) is None
    assert g.check(_bash(repo, "pytest tests -q")) is None


def test_payload_without_session_id_never_adopts_a_process_scoped_ledger(repo, monkeypatch) -> None:
    from coordinator_core.hooks import dispatch_escape

    assert dispatch_escape._resolve_session_id_op({}) == ""
    d = session_dir_for(repo / ".git", "")
    d.mkdir(parents=True, exist_ok=True)
    (d / "dispatched-agents.txt").write_text("abcdef0123456789\tsonnet\tcoordinator:executor\t1\n")
    anon = {"tool_name": "Bash", "cwd": str(repo), "tool_input": {"command": "pytest tests -q"}}
    for _ in range(3):
        assert g.check(anon) is None


def _stamp(repo, executor_epoch: int, commit_epoch: int | None) -> None:
    d = session_dir_for(repo / ".git", SID)
    d.mkdir(parents=True, exist_ok=True)
    (d / "dispatched-agents.txt").write_text(f"abcdef0123456789\tsonnet\tcoordinator:executor\t{executor_epoch}\n")
    if commit_epoch is not None:
        ev = d / "commit-scope-events.jsonl"
        ev.write_text("{}\n")
        os.utime(ev, (commit_epoch, commit_epoch))


def test_executor_older_than_last_commit_does_not_arm(repo) -> None:
    _stamp(repo, 1000, 2000)
    for _ in range(3):
        assert g.check(_bash(repo, "python -m pytest pkg")) is None


def test_executor_newer_than_last_commit_still_arms(repo) -> None:
    _stamp(repo, 3000, 2000)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg -q")))


def test_no_commit_signal_stays_armed(repo) -> None:
    _stamp(repo, 1000, None)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    assert _denied(g.check(_bash(repo, "pytest pkg -q")))


def test_stale_counter_before_newest_arming_row_is_ignored(repo) -> None:
    _stamp(repo, 1000, None)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    counter = next((repo / ".git").rglob(g.COUNTER_NAME), None) or next(repo.parent.rglob(g.COUNTER_NAME))
    os.utime(counter, (500, 500))
    assert g.check(_bash(repo, "pytest pkg -q")) is None


_MEASURE = "python -m coordinator_core.benchmarks.measure"


def _counter(repo):
    return next(repo.parent.rglob(g.COUNTER_NAME), None) or next((repo / ".git").rglob(g.COUNTER_NAME), None)


@pytest.mark.parametrize("cmd", [
    f"{_MEASURE} -- python -X importtime -c 'import pkg'",
    f"{_MEASURE} --k 3 --once -- python tools/x.py",
    f"{_MEASURE} --json -- python -c 'import pkg, pytest; pkg.run()'",
    f"{_MEASURE} --",
    _MEASURE,
])
def test_measure_wrapped_non_pytest_neither_counted_nor_denied(repo, cmd) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    before = _counter(repo).read_text()
    assert before == "1"
    assert g.check(_bash(repo, cmd)) is None
    assert _counter(repo).read_text() == before


@pytest.mark.parametrize("cmd", [
    f"{_MEASURE} -- python -m pytest pkg",
    f"{_MEASURE} --once -- pytest pkg -q",
    f"{_MEASURE} -- timeout 60 python3 -m pytest pkg",
    "python -mcoordinator_core.benchmarks.measure -- pytest pkg",
])
def test_measure_wrapped_pytest_is_still_counted_and_denied(repo, cmd) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "python -m pytest pkg")) is None
    out = g.check(_bash(repo, cmd))
    assert _denied(out)


def test_measure_wrapped_scoped_pytest_gets_the_scoped_exemption(repo) -> None:
    _executor_ran(repo)
    _execute_plan_session(repo)
    assert g.check(_bash(repo, "python -m pytest pkg/test_a.py")) is None
    assert g.check(_bash(repo, f"{_MEASURE} -- python -m pytest pkg/test_a.py -q")) is None
    assert g.check(_bash(repo, "python3 -c 'import pkg, pytest'")) is None
    assert _denied(g.check(_bash(repo, f"{_MEASURE} -- pytest")))


def test_both_deny_halves_name_the_measurement_route(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    bash_reason = envelope_of(g.check(_bash(repo, "pytest pkg")), "em")["hookSpecificOutput"]["permissionDecisionReason"]
    write_reason = nd.op(_write(repo, str(repo / "scratch" / "probe.py")))["hookSpecificOutput"]["additionalContext"]
    for reason in (bash_reason, write_reason):
        assert "coordinator_core.benchmarks.measure -- <argv>" in reason
        assert "test-runner" in reason
    assert "No self-escape" in bash_reason and "honoured once." in bash_reason


_SUITE = "with-suite-mutex -- python3 -m pytest coordinator/tests coordinator/bin/tests setup"


def _grant(monkeypatch, granted: bool) -> None:
    from coordinator_core.session import grant

    monkeypatch.setattr(grant, "check_tier_u_grant", lambda cwd=None, *, session_id=None: (granted, None))


def test_mutex_suite_under_live_grant_never_denied(repo, monkeypatch) -> None:
    _executor_ran(repo)
    _grant(monkeypatch, True)
    for _ in range(3):
        assert g.check(_bash(repo, _SUITE)) is None


def test_mutex_suite_without_grant_still_denied(repo, monkeypatch) -> None:
    _executor_ran(repo)
    _grant(monkeypatch, False)
    assert g.check(_bash(repo, _SUITE)) is None
    assert _denied(g.check(_bash(repo, _SUITE)))


def test_grant_does_not_exempt_a_bare_suite_beside_a_mutex_one(repo, monkeypatch) -> None:
    _executor_ran(repo)
    _grant(monkeypatch, True)
    cmd = f"{_SUITE}; python3 -m pytest coordinator/tests"
    assert g.check(_bash(repo, cmd)) is None
    assert _denied(g.check(_bash(repo, cmd)))


def test_dollar_path_resolving_outside_scratch_is_not_a_probe(repo, tmp_path, monkeypatch) -> None:
    tool = tmp_path / "elsewhere" / "tools" / "heavy_job.py"
    tool.parent.mkdir(parents=True)
    tool.write_text("import pkg, pytest\n")
    monkeypatch.setenv("P_X1", str(tmp_path / "elsewhere"))
    assert not g.runs_verification("python3 $P_X1/tools/heavy_job.py launch", str(repo), str(repo))
    assert not g.runs_verification("python3 ${P_X1}/tools/heavy_job.py launch", str(repo), str(repo))


def test_dollar_path_resolving_into_scratch_probe_still_counted(repo, tmp_path, monkeypatch) -> None:
    _script(tmp_path, "scratch/probe.py", "import pkg, pytest\n")
    monkeypatch.setenv("S_X1", str(tmp_path / "scratch"))
    assert g.runs_verification("python3 $S_X1/probe.py", str(repo), str(repo))


def test_unresolvable_dollar_path_is_not_a_probe_signal(repo, monkeypatch) -> None:
    monkeypatch.delenv("NOPE_X1", raising=False)
    assert not g.runs_verification("python3 $NOPE_X1/tools/heavy_job.py launch", str(repo), str(repo))


def test_unresolvable_dollar_path_classified_on_basename(repo, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("NOPE_X1", raising=False)
    _script(tmp_path, "scratch/probe.py", "import pkg, pytest\n")
    cwd = str(tmp_path / "scratch")
    assert g.runs_verification("python3 $NOPE_X1/probe.py", str(repo), cwd)
    assert not g.runs_verification("python3 $NOPE_X1/other.py", str(repo), cwd)


def test_em_run_dollar_path_script_not_denied_after_executor(repo, tmp_path, monkeypatch) -> None:
    _executor_ran(repo)
    monkeypatch.setenv("P_X1", str(tmp_path / "elsewhere"))
    for _ in range(3):
        assert g.check(_bash(repo, "python3 $P_X1/tools/heavy_job.py launch")) is None


def test_deny_text_names_reason_line_format(repo) -> None:
    _executor_ran(repo)
    assert g.check(_bash(repo, "pytest pkg")) is None
    reason = envelope_of(g.check(_bash(repo, "pytest pkg")), "em")["hookSpecificOutput"]["permissionDecisionReason"]
    assert str(nd.dispatch_nudge_sentinel_path(SID)) in reason
    assert "first non-blank line" in reason and "blocked, thrashing, aborted or failed" in reason
    assert "unresolved $" not in reason


def test_deny_text_names_unresolved_dollar_cause() -> None:
    from coordinator_core.guard_messages.alternative_record import Audience
    from coordinator_core.guard_messages.render import render

    assert g._unresolved_dollar_script("python3 $NOPE_X1/a.py go") == "$NOPE_X1/a.py"
    assert g._unresolved_dollar_script("python3 a.py go") == ""
    text = render(g._deny_record("/s/sentinel", "$NOPE_X1/a.py"), Audience.EM)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Set in the environment" in text and "$NOPE_X1/a.py" in text
