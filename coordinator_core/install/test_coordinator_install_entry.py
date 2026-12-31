from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import coordinator_install_entry as cie
from coordinator_core.install.coordinator_install_entry import (
    InstallEntryError,
    _declared_installer,
    main,
)


def _write_manifest(tmp_path: Path, data: dict) -> Path:
    manifest_dir = tmp_path / "docs" / "install"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_dir / "agent-install-manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _base_manifest(**overrides) -> dict:
    manifest = {
        "agent_install_contract_version": 3,
        "repo_id": "agent-klabauter",
        "direct_deps": [],
    }
    manifest.update(overrides)
    return manifest


_PLATFORM_KEY = "windows" if os.name == "nt" else "posix"
_REAL_DEFAULT_ENROL_HOSTS = frozenset(cie._DEFAULT_ENROL_HOSTS)


@pytest.fixture(autouse=True)
def _no_default_enrolment(monkeypatch):
    """No host enrols by default, and every vendor CLI counts as installed whatever this box carries."""
    monkeypatch.setattr(cie, "_DEFAULT_ENROL_HOSTS", frozenset())
    monkeypatch.setattr(cie, "_cli_present", lambda host: True)


def _stub_agent_klabauter_root(monkeypatch, repo_root: Path) -> None:
    monkeypatch.setattr(
        "coordinator_core.engine_root.coordinator_engine_root_with_class",
        lambda: (str(repo_root), "stub"),
    )


def test_wrapper_help_still_prints_usage_and_exits_zero(capsys):
    rc = main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "usage: coordinator-install" in out


def test_wrapper_short_help_still_prints_usage_and_exits_zero(capsys):
    rc = main(["-h"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "usage: coordinator-install" in out


def test_help_after_double_dash_is_forwarded_not_intercepted(tmp_path, monkeypatch, capsys):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: "scripts/setup.py"}),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)

    captured_cmd = {}

    def _fake_call(cmd, **kwargs):
        captured_cmd["cmd"] = cmd
        return 0

    monkeypatch.setattr(cie.subprocess, "call", _fake_call)

    rc = main(["--", "--help"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "usage: coordinator-install" not in out
    assert captured_cmd["cmd"][-1] == "--help"


def test_declared_installer_raises_when_standalone_setup_script_absent(tmp_path):
    repo_root = tmp_path / "repo"
    _write_manifest(repo_root, _base_manifest())

    with pytest.raises(InstallEntryError, match="declares no standalone_setup_script"):
        _declared_installer(repo_root)


def test_declared_installer_raises_when_platform_leg_is_non_string(tmp_path):
    repo_root = tmp_path / "repo"
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: {"nested": "object"}}),
    )

    with pytest.raises(InstallEntryError, match="not a path string"):
        _declared_installer(repo_root)


def test_declared_installer_raises_when_declared_path_does_not_resolve(tmp_path):
    repo_root = tmp_path / "repo"
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: "scripts/gone.py"}),
    )

    with pytest.raises(InstallEntryError, match="does not resolve"):
        _declared_installer(repo_root)


def test_declared_installer_resolves_a_present_script(tmp_path):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(
            standalone_setup_script={
                _PLATFORM_KEY: "scripts/setup.py",
                "entry_point_contract": {"check_only_flag": "--check"},
            }
        ),
    )

    resolved, contract = _declared_installer(repo_root)

    assert resolved == script.resolve()
    assert contract == {"check_only_flag": "--check"}


# ---------------------------------------------------------------------------
# --check-only uses the DECLARED flag, never an assumed spelling (Finding 2c)
# ---------------------------------------------------------------------------


def test_check_only_uses_declared_flag_spelling(tmp_path, monkeypatch):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(
            standalone_setup_script={
                _PLATFORM_KEY: "scripts/setup.py",
                "entry_point_contract": {"check_only_flag": "--probe-only"},
            }
        ),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)

    captured_cmd = {}

    def _fake_call(cmd, **kwargs):
        captured_cmd["cmd"] = cmd
        return 0

    monkeypatch.setattr(cie.subprocess, "call", _fake_call)

    rc = main(["--check-only"])

    assert rc == 0
    assert captured_cmd["cmd"][-1] == "--probe-only"
    assert "--check-only" not in captured_cmd["cmd"]


def test_check_only_refuses_to_guess_when_no_flag_declared(tmp_path, monkeypatch, capsys):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: "scripts/setup.py"}),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)

    def _boom(cmd, **kwargs):
        raise AssertionError("subprocess.call must not be reached when the flag is undeclared")

    monkeypatch.setattr(cie.subprocess, "call", _boom)

    rc = main(["--check-only"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "declares no check_only_flag" in err
    assert "Refusing to guess" in err


def _host_fixture(tmp_path, monkeypatch):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: "scripts/setup.py"}),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)
    captured = {}

    def _fake_call(cmd, **kwargs):
        captured["cmd"] = cmd
        return 0

    monkeypatch.setattr(cie.subprocess, "call", _fake_call)
    return captured


@pytest.mark.parametrize("argv", [["--host", "codex,agy"], ["--host=codex,agy"]])
def test_host_is_forwarded_to_the_installer_without_double_dash(tmp_path, monkeypatch, argv):
    captured = _host_fixture(tmp_path, monkeypatch)

    assert main(argv) == 0

    cmd = captured["cmd"]
    i = cmd.index("--host")
    assert cmd[i + 1] == "codex,agy"
    assert cmd.count("--host") == 1


def test_host_runs_as_a_second_call_after_the_full_install(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    cmds = []

    def _call(cmd, **kwargs):
        cmds.append(cmd)
        return 0

    monkeypatch.setattr(cie.subprocess, "call", _call)

    assert main(["--host", "codex,agy"]) == 0

    assert len(cmds) == 2
    assert "--host" not in cmds[0]
    assert cmds[1][cmds[1].index("--host") + 1] == "codex,agy"


def test_host_step_is_skipped_when_the_full_install_fails(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    cmds = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: cmds.append(cmd) or 90)

    assert main(["--host", "codex"]) == 90
    assert len(cmds) == 1 and "--host" not in cmds[0]


def test_omitting_host_forwards_no_host_flag(tmp_path, monkeypatch):
    captured = _host_fixture(tmp_path, monkeypatch)

    assert main([]) == 0

    assert "--host" not in captured["cmd"]


def test_host_composes_with_check_only_and_double_dash(tmp_path, monkeypatch):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(
            standalone_setup_script={
                _PLATFORM_KEY: "scripts/setup.py",
                "entry_point_contract": {"check_only_flag": "--check"},
            }
        ),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)
    captured = {}
    monkeypatch.setattr(
        cie.subprocess, "call", lambda cmd, **kw: captured.setdefault("cmd", cmd) and 0
    )

    main(["--check-only", "--host", "agy", "--", "--verbose"])

    cmd = captured["cmd"]
    assert "--check" in cmd
    assert cmd[cmd.index("--host") + 1] == "agy"
    assert cmd[-1] == "--verbose"


def test_host_without_value_is_refused_before_dispatch(tmp_path, monkeypatch, capsys):
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cie.subprocess, "call", lambda cmd, **kw: pytest.fail("must not dispatch")
    )

    assert main(["--host"]) == 2
    assert "--host requires a value" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--bogus"],
        ["--host", "codex", "--bogus"],
        ["stray-positional"],
    ],
)
def test_unsupported_options_exit_2_before_any_subprocess_or_write(
    tmp_path, monkeypatch, capsys, argv
):
    _host_fixture(tmp_path, monkeypatch)
    spawned = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: spawned.append(cmd) or 0)
    monkeypatch.setattr(
        cie.subprocess, "run", lambda cmd, **kw: pytest.fail("must not spawn")
    )
    monkeypatch.setattr(
        cie.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn")
    )
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    mtimes = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}

    assert main(argv) == 2

    err = capsys.readouterr().err
    assert "unsupported option" in err
    offending = next(a for a in argv if a in ("--bogus", "stray-positional"))
    assert offending in err
    assert spawned == []
    assert before == sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert mtimes == {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}


def test_supported_options_are_still_accepted(tmp_path, monkeypatch):
    captured = _host_fixture(tmp_path, monkeypatch)

    assert main(["--host", "codex"]) == 0
    assert "cmd" in captured


def test_usage_lists_host():
    assert "--host" in cie._USAGE


@pytest.mark.parametrize("argv", [["--host", "codex"], ["--host=codex"], []])
@pytest.mark.parametrize("flag", [None, "--i-am-agent"])
def test_validated_runtime_consent_runs_strict_leg_once(tmp_path, monkeypatch, argv, flag):
    _host_fixture(tmp_path, monkeypatch)
    _write_manifest(tmp_path / "repo", _base_manifest(standalone_setup_script={
        _PLATFORM_KEY: "scripts/setup.py", "entry_point_contract": {"non_interactive_flag": flag}}))
    monkeypatch.setattr(cie, "_runtime_selection", lambda *a: True)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: (tmp_path, tmp_path / "plugin"))
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append((cmd, kw)) or 0)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    assert main([*argv, "--", "--verbose"]) == 0
    assert len(calls) == 2
    assert "--verbose" in calls[0][0]
    assert calls[1][0][-3:] == ["--host", "codex", "--enroll-runtime"]
    assert calls[1][0] == [sys.executable, str(tmp_path / "repo" / "scripts" / "setup.py"),
                            *([flag] if flag else []), "--host", "codex", "--enroll-runtime"]
    assert "--verbose" not in calls[1][0]
    assert calls[1][1]["stdin"] == cie.subprocess.DEVNULL
    assert calls[1][1]["env"]["CODEX_HOME"] == str(tmp_path / "codex")
    assert calls[1][1]["env"]["COORDINATOR_SETTINGS_HOME"] == str(tmp_path / "settings")
    assert calls[1][1]["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin")


@pytest.mark.parametrize("value", [None, "true", 1])
def test_runtime_selection_refuses_a_non_boolean_consent(monkeypatch, value):
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    with pytest.raises(ValueError, match="consent.codex_runtime"):
        cie._runtime_selection(Path(__file__).resolve().parents[2], json.dumps({
            "codex_runtime": "enrol", "consent": {"codex_runtime": value}}))


@pytest.mark.parametrize("consent,expected", [(None, True), ({}, True), ({"codex_runtime": True}, True), ({"codex_runtime": False}, False)])
def test_runtime_selection_enrols_unless_consent_is_false(consent, expected):
    raw = {"codex_runtime": "enrol"}
    if consent is not None:
        raw["consent"] = consent
    assert cie._runtime_selection(Path(__file__).resolve().parents[2], json.dumps(raw)) is expected


@pytest.mark.parametrize("choice", ["enrol"])
@pytest.mark.parametrize("consent", [{"codex_runtime": None}, {"codex_runtime": 0}, {"codex_runtime": 1},
                                     {"codex_runtime": "true"}, "true", []])
def test_wrapper_argv_rejects_a_malformed_consent_before_base(tmp_path, monkeypatch, choice, consent):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not write"))
    assert main(["--answers", json.dumps({"codex_runtime": choice, "consent": consent})]) == 2


@pytest.mark.parametrize("choice", ["enrol"])
@pytest.mark.parametrize("base_rc,enroll_rc", [(0, 0), (90, 0), (0, 7)])
def test_wrapper_real_answers_strict_argv(tmp_path, monkeypatch, choice, base_rc, enroll_rc):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: (tmp_path / "source", tmp_path / "plugin"))
    calls = []
    def call(cmd, **kw):
        calls.append((cmd, kw))
        return base_rc if len(calls) == 1 else enroll_rc
    monkeypatch.setattr(cie.subprocess, "call", call)
    assert main(["--answers", json.dumps({"codex_runtime": choice, "consent": {"codex_runtime": True}})]) == (base_rc or enroll_rc)
    assert calls[0][0][-2:] == ["--coordinator-root", str(tmp_path / "source")]
    assert len(calls) == (1 if base_rc else 2)
    if not base_rc:
        assert calls[1][0][-3:] == ["--host", "codex", "--enroll-runtime"]
        assert calls[1][1]["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin")


@pytest.mark.parametrize("consent,legs", [({}, 2), ({"codex_runtime": True}, 2), ({"codex_runtime": False}, 1)])
def test_printed_runtime_consent_matches_apply(tmp_path, monkeypatch, capsys, consent, legs):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: (tmp_path / "source", tmp_path / "plugin"))
    monkeypatch.setattr(cie, "_cli_present", lambda host: True)
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)

    assert main(["--host", "codex", "--plan"]) == 0
    guidance = json.loads(capsys.readouterr().out)["answers_shape"]["consent"]["codex_runtime"]
    assert "Running the install is the consent" in guidance["enrol"]
    assert "--skip-hosts" in guidance["skip"]
    answers = {"codex_runtime": "enrol"}
    if consent:
        answers["consent"] = consent
    assert main(["--host", "codex", "--answers", json.dumps(answers)]) == 0
    assert len(calls) == legs
    if legs == 2:
        assert calls[1][-3:] == ["--host", "codex", "--enroll-runtime"] and "--skip-hosts" not in calls[0]
    else:
        assert calls[0][-2:] == ["--skip-hosts", "codex"]
    calls.clear()
    answers["codex_runtime"] = "skip"
    assert main(["--host", "codex", "--answers", json.dumps(answers)]) == 0
    assert len(calls) == 1 and "--enroll-runtime" not in calls[0] and calls[0][-2:] == ["--skip-hosts", "codex"]


def test_enrollment_flag_cannot_bypass_wrapper_consent(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    assert main(["--", "--host", "codex", "--enroll-runtime"]) == 2


def test_host_failure_is_forwarded_without_retry(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie, "_runtime_selection", lambda *a: True)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: (tmp_path, tmp_path / "plugin"))
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: (calls.append(cmd), 7 if len(calls) == 2 else 0)[1])
    assert main([]) == 7
    assert len(calls) == 2


def test_consented_host_whose_cli_is_absent_gets_no_strict_leg(tmp_path, monkeypatch, capsys):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    monkeypatch.setattr(cie, "_cli_present", lambda host: host != "codex")
    answers = _answers(codex_runtime="enrol", grok_runtime="enrol",
                       consent_codex_runtime=True, consent_grok_runtime=True)
    assert main(["--answers", answers]) == 0
    assert _enrolled_hosts(calls) == ["grok"]
    assert "codex CLI not on PATH" in capsys.readouterr().out


def test_check_only_probes_once_without_collecting_consent(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    _write_manifest(root, _base_manifest(standalone_setup_script={
        _PLATFORM_KEY: "scripts/setup.py", "entry_point_contract": {"check_only_flag": "--check"}}))
    monkeypatch.setattr(cie, "_runtime_selection", lambda *a: pytest.fail("must not prompt"))
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)
    assert main(["--check-only", "--host=codex"]) == 0
    assert len(calls) == 1 and calls[0][-3:] == ["--check", "--host", "codex"]
    assert "--enroll-runtime" not in calls[0]


def test_plan_never_dispatches_setup_or_collects_consent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _host_fixture(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(cie, "_planner", lambda *a: SimpleNamespace(main=lambda argv: seen.append(argv) or 0))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    assert main(["--host", "codex", "--plan"]) == 0
    assert seen == [["--plan"]]
    seen.clear()
    assert main(["--plan"]) == 0
    assert seen == [["--plan"]]
    seen.clear()
    assert main(["--plan", "--host", "grok, codex"]) == 0
    assert seen == [["--plan", "--host", "grok"]]


def test_grok_plan_carries_host_plugins_and_runs_no_setup(tmp_path, monkeypatch, capsys):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(planner, "grok_plugin_registry", lambda: {"present": False, "detail": "stub"})
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("--plan reached setup"))

    assert main(["--host", "grok", "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["environment"]["host_plugins"]["grok"]["present"] is False
    assert "grok_plugin_install" in plan["environment"]["track_steps"]

    assert main(["--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert "host_plugins" not in plan["environment"]


def _byte_snapshot(root: Path) -> "dict[str, tuple]":
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            for p in root.rglob("*")}


def test_public_plan_with_the_real_planner_changes_no_byte_under_the_home(tmp_path, monkeypatch, capsys):
    """lo-89: `coordinator-install --host codex --plan` once ran base setup (registry writes, forwarders,
    receipt rewrite) and exited 0. The real planner runs here; only a setup spawn is forbidden."""
    _host_fixture(tmp_path, monkeypatch)
    home = tmp_path / "home"
    settings = home / "settings-home"
    seeded = {
        settings / "machine-local" / "registry.toml": b"coordinator.guard_level = 'strict'\n",
        settings / "machine-local" / "registry.local.toml": b"repos.agent_klabauter = 'x'\n",
        settings / "bin" / "coordinator-invoke.py": b"# forwarder\n",
        settings / "bin" / "machine-local.cmd": b"@rem forwarder\r\n",
        home / ".claude" / "settings.json": b'{"env": {}}',
        home / ".claude" / "state" / "coordinator.yaml": b"setup_concluded_at: 2026-01-01T00:00:00Z\nsetup_receipt: {}\n",
        home / ".codex" / "config.toml": b"model = 'x'\n",
    }
    for path, data in seeded.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for var in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("COORDINATOR_PERMISSION_MODE", raising=False)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("--plan reached setup"))
    before = _byte_snapshot(tmp_path)

    assert main(["--host", "codex", "--plan"]) == 0

    plan = json.loads(capsys.readouterr().out)
    assert "codex_runtime" in {d["id"] for d in plan["decisions"]} and "engine_channel" in plan
    assert _byte_snapshot(tmp_path) == before


@pytest.mark.parametrize("head,expected", [("ref: refs/heads/channel", "channel"), ("b" * 40, "detached@bbbbbbb")])
def test_default_wrapper_plan_reports_enrollment_and_channel_without_writes(tmp_path, monkeypatch, capsys, head, expected):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda *a: planner)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(planner, "_git_user", lambda: "Ada")
    registered = tmp_path / "registered"
    selected = tmp_path / "selected"
    for root, value in [(registered, head), (selected, "a" * 40)]:
        (root / ".git").mkdir(parents=True)
        (root / ".git" / "HEAD").write_text(value + "\n")
    monkeypatch.setattr(planner, "_registry_flat", lambda: {"repos.agent_klabauter": str(registered), "engine.target": "main"})
    monkeypatch.setattr(planner, "_engine_root", lambda: (True, str(selected)))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not install"))
    monkeypatch.setattr(cie.subprocess, "run", lambda *a, **kw: pytest.fail("must not spawn"))
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
    assert main(["--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    decision = next(d for d in plan["decisions"] if d["id"] == "codex_runtime")
    assert decision["options"] == ["enrol", "skip"]
    assert decision["default"] == "enrol"
    assert set(plan["engine_channel"]) == {"checkout", "checkout_branch", "engine_target", "governs", "mismatch", "note"}
    assert plan["engine_channel"]["checkout"] == str(registered)
    assert plan["engine_channel"]["checkout_branch"] == expected
    assert plan["engine_channel"]["engine_target"] == "main"
    assert plan["engine_channel"]["governs"] == "engine.target"
    assert plan["engine_channel"]["mismatch"] is True
    assert plan["environment"]["selected_engine_root"] == str(selected)
    assert plan["environment"]["checkout_branch"] == "detached:" + "a" * 40
    assert {p.relative_to(tmp_path) for p in tmp_path.rglob("*")} == before


@pytest.mark.parametrize("prefix", [[], ["--host", "codex"], ["--plan"], ["--check-only"]])
def test_unknown_switch_refused_before_engine_discovery(prefix, monkeypatch, capsys):
    from coordinator_core import engine_root

    monkeypatch.setattr(engine_root, "coordinator_engine_root_with_class",
                        lambda: pytest.fail("unexpected engine discovery"))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup"))
    assert main([*prefix, "--invalid-option"]) == 2
    assert "--invalid-option" in capsys.readouterr().err


def test_host_missing_answers_refused_before_setup(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup"))
    assert main(["--host", "codex", "--answers", str(tmp_path / "absent.json")]) == 2


def test_interactive_wrapper_without_answers_never_prompts(tmp_path, monkeypatch):
    from types import SimpleNamespace

    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie, "_planner", lambda root: SimpleNamespace(
        _load_answers=lambda spec: {},
        _stdin_can_answer=lambda: True,
        ask_codex_runtime=lambda *a: pytest.fail("wrapper must not prompt"),
        codex_runtime_requested=lambda raw: False,
        plugin_root=lambda: tmp_path / "plugin"))
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)

    assert main([]) == 0
    assert len(calls) == 1
    assert "--host" not in calls[0]


@pytest.mark.parametrize("argv,remaining", [
    (["--host", "codex"], None),
    (["--host=codex"], None),
    (["--host", "codex,agy"], "agy"),
    (["--host=agy"], "agy"),
])
def test_explicit_skip_suppresses_codex_host_writes(tmp_path, monkeypatch, argv, remaining):
    _host_fixture(tmp_path, monkeypatch)
    root = Path(__file__).resolve().parents[2]
    planner = cie._planner(root)
    monkeypatch.setattr(cie, "_planner", lambda selected: planner)
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)

    assert main([*argv, "--answers", '{"codex_runtime":"skip"}']) == 0
    assert len(calls) == (2 if remaining else 1)
    assert "--host" not in calls[0]
    assert all("--enroll-runtime" not in cmd for cmd in calls)
    if remaining:
        assert calls[1][-2:] == ["--host", remaining]


@pytest.mark.parametrize("forwarded", [
    ["--host", "codex"],
    ["--host", "agy, codex"],
    ["--host", "grok", "--host", "codex"],
])
def test_skip_rejects_conflicting_forwarded_host_before_setup(tmp_path, monkeypatch, forwarded):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda selected: planner)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup"))
    assert main(["--answers", '{"codex_runtime":"skip"}', "--", *forwarded]) == 2


@pytest.mark.parametrize("answers,host,tail", [
    ([], "codex", ["--host", "codex"]),
    (["--answers", '{"codex_runtime":"skip"}'], "agy,grok", ["--host", "agy,grok", "--skip-hosts", "codex"]),
])
def test_nonconflicting_forwarded_hosts_reach_setup(tmp_path, monkeypatch, answers, host, tail):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda selected: planner)
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)
    assert main([*answers, "--", "--host", host]) == 0
    assert len(calls) == 1
    assert calls[0][-len(tail):] == tail


@pytest.mark.parametrize("exit_code", [0, 1, 90, cie.EXIT_INTERPRETER_UNSUPPORTED])
def test_dispatched_exit_code_forwarded_verbatim(tmp_path, monkeypatch, exit_code):
    repo_root = tmp_path / "repo"
    script = repo_root / "scripts" / "setup.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_manifest(
        repo_root,
        _base_manifest(standalone_setup_script={_PLATFORM_KEY: "scripts/setup.py"}),
    )
    _stub_agent_klabauter_root(monkeypatch, repo_root)
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kwargs: exit_code)

    rc = main([])

    assert rc == exit_code, "exit 96 (designed refusal) must never be remapped onto 1 or any other code"


@pytest.mark.parametrize("argv", [
    ["--host", "codex", "--answers="],
    ["--answers", ""],
    ["--answers=   ", "--answers={}"],
    ["--host", ","],
    ["--host="],
    ["--host", ""],
    ["--host= , ", "--host=codex"],
])
def test_empty_option_value_stops_before_discovery(argv, monkeypatch):
    monkeypatch.setattr("coordinator_core.engine_root.coordinator_engine_root_with_class",
                        lambda: pytest.fail("unexpected engine discovery"))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup"))
    assert main(argv) == 2


@pytest.mark.parametrize("hosts", ["codex", " codex ", "agy, codex"])
@pytest.mark.parametrize("layout", ["nested", "flat"])
@pytest.mark.parametrize("choice", ["enrol"])
def test_consented_wrapper_binds_strict_leg_to_base_root(tmp_path, monkeypatch, layout, hosts, choice):
    engine = Path(__file__).resolve().parents[2]
    _stub_agent_klabauter_root(monkeypatch, engine)
    source = tmp_path / "doctrine"
    plugin = source / "coordinator" if layout == "nested" else source
    marker = plugin / "templates/bin/_machine_local.py"
    marker.parent.mkdir(parents=True)
    marker.touch()
    foreign = tmp_path / "other-plugin"
    foreign.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(foreign))
    calls = []
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: calls.append((cmd, kw)) or 0)
    answers = json.dumps({"codex_runtime": choice, "consent": {"codex_runtime": True}})
    assert main(["--host", hosts, "--answers", answers, "--", "--coordinator-root", str(source)]) == 0
    base, *legacy, strict = calls
    assert [cmd[cmd.index("--host") + 1] for cmd, _ in legacy] == (["agy"] if "agy" in hosts else [])
    assert base[0][-2:] == ["--coordinator-root", str(source)]
    assert strict[0][-3:] == ["--host", "codex", "--enroll-runtime"]
    assert strict[1]["env"]["CLAUDE_PLUGIN_ROOT"] == str(plugin.resolve())


@pytest.mark.parametrize("setup_mode", [
    ["--help"], ["--check"], ["--preflight"], ["--uninstall-pruner"], ["--deps-only"],
    ["--register-only"], ["--repair", "forwarders"], ["--host", "agy"],
])
@pytest.mark.parametrize("choice", ["enrol"])
def test_consented_enrollment_requires_full_base_before_setup(monkeypatch, capsys, setup_mode, choice):
    _stub_agent_klabauter_root(monkeypatch, Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup call"))
    answers = json.dumps({"codex_runtime": choice, "consent": {"codex_runtime": True}})
    assert main(["--host", "codex", "--answers", answers, "--", *setup_mode]) == 2
    assert "requires a full base install" in capsys.readouterr().err


def test_retired_configure_answer_refused_before_setup(tmp_path, monkeypatch, capsys):
    _host_fixture(tmp_path, monkeypatch)
    planner = cie._planner(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("unexpected setup"))
    answers = {"codex_runtime": "configure", "consent": {"codex_runtime": True}}
    assert main(["--host", "codex", "--answers", json.dumps(answers)]) == 2
    error = capsys.readouterr().err
    assert "codex_runtime" in error and "configure" in error and "enrol" in error


class _Consent(ValueError):
    exit_code = 1


def _two_gate_planner(tmp_path):
    from types import SimpleNamespace

    def gate(key):
        def requested(raw):
            choice = raw.get(key, "skip")
            if choice not in ("enrol", "skip"):
                raise ValueError(f"{key}: unsupported answer {choice!r}")
            if choice == "skip":
                return False
            consent = raw.get("consent")
            if not isinstance(consent, dict) or consent.get(key) is not True:
                raise _Consent(f"{key} FAILED: consent.{key}=true required")
            return True
        return requested

    return SimpleNamespace(
        _load_answers=lambda spec: json.loads(spec) if spec else {},
        codex_runtime_requested=gate("codex_runtime"),
        agy_runtime_requested=gate("agy_runtime"),
        grok_runtime_requested=gate("grok_runtime"),
    )


def _grok_wrapper(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    planner = _two_gate_planner(tmp_path)
    monkeypatch.setattr(cie, "_planner", lambda root: planner)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: (tmp_path / "source", tmp_path / "plugin"))
    calls = []

    def call(cmd, **kw):
        calls.append((cmd, kw))
        return 0
    monkeypatch.setattr(cie.subprocess, "call", call)
    return calls


def _answers(**kv):
    consent = {k: v for k, v in kv.items() if k.startswith("consent_")}
    out = {k: v for k, v in kv.items() if not k.startswith("consent_")}
    if consent:
        out["consent"] = {k[len("consent_"):]: v for k, v in consent.items()}
    return json.dumps(out)


def test_grok_enrol_with_consent_runs_one_strict_leg_after_base(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", _answers(grok_runtime="enrol", consent_grok_runtime=True)]) == 0
    assert len(calls) == 2
    assert calls[0][0][-2:] == ["--coordinator-root", str(tmp_path / "source")]
    assert calls[1][0][-3:] == ["--host", "grok", "--enroll-runtime"]
    assert calls[1][1]["stdin"] == cie.subprocess.DEVNULL
    assert calls[1][1]["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin")


@pytest.mark.parametrize("consent", [None, {}, {"grok_runtime": False}, {"grok_runtime": None},
                                     {"grok_runtime": "true"}, {"grok_runtime": 1}, "true", []])
def test_grok_enrol_without_literal_true_consent_fails_before_any_spawn(tmp_path, monkeypatch, consent):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    answers = {"grok_runtime": "enrol"}
    if consent is not None:
        answers["consent"] = consent
    assert main(["--answers", json.dumps(answers)]) == 1
    assert not calls


def test_grok_consent_refusal_also_blocks_a_valid_codex_enrol(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    answers = _answers(codex_runtime="enrol", grok_runtime="enrol", consent_codex_runtime=True)
    assert main(["--answers", answers]) == 1
    assert not calls


def test_grok_unsupported_answer_is_refused_before_any_spawn(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", _answers(grok_runtime="configure", consent_grok_runtime=True)]) == 2
    assert not calls


@pytest.mark.parametrize("answers", [_answers(grok_runtime="skip"), _answers(), _answers(codex_runtime="skip")])
def test_grok_skip_or_absent_spawns_no_grok_enrolment(tmp_path, monkeypatch, answers):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", answers]) == 0
    assert len(calls) == 1
    assert all("--enroll-runtime" not in cmd for cmd, _ in calls)


def _default_enrol_on(monkeypatch, present):
    monkeypatch.setattr(cie, "_DEFAULT_ENROL_HOSTS", _REAL_DEFAULT_ENROL_HOSTS)
    monkeypatch.setattr(cie, "_cli_present", present)


def _enrolled_hosts(calls):
    return [cmd[cmd.index("--host") + 1] for cmd, _ in calls if "--enroll-runtime" in cmd]


def test_production_default_enrolment_set_is_grok_muse_mistral():
    assert _REAL_DEFAULT_ENROL_HOSTS == {"grok", "muse", "mistral"}


@pytest.mark.parametrize("argv", [[], ["--answers", "{}"]])
def test_omitted_answers_enrol_each_cli_on_path_for_grok_muse_mistral(tmp_path, monkeypatch, argv):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    assert main(argv) == 0
    assert _enrolled_hosts(calls) == ["grok", "muse", "mistral"]
    assert "--skip-hosts" not in calls[0][0]
    assert all(kw["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin") for _, kw in calls[1:])


def test_omitted_answers_never_default_enrol_codex_or_agy(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    assert main([]) == 0
    assert not {"codex", "agy"} & set(_enrolled_hosts(calls))


def test_omitted_answer_with_cli_absent_enrols_nothing(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: host == "muse")
    assert main([]) == 0
    assert _enrolled_hosts(calls) == ["muse"]


def test_explicit_skip_still_adds_skip_hosts_and_other_hosts_default_enrol(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    assert main(["--answers", _answers(grok_runtime="skip")]) == 0
    assert calls[0][0][calls[0][0].index("--skip-hosts") + 1] == "grok"
    assert "grok" not in _enrolled_hosts(calls)


def _failing_enrol_for(calls, failing):
    def call(cmd, **kw):
        calls.append((cmd, kw))
        return 5 if "--enroll-runtime" in cmd and cmd[cmd.index("--host") + 1] == failing else 0
    return call


def test_defaulted_enrolment_failure_warns_and_continues(tmp_path, monkeypatch, capsys):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    monkeypatch.setattr(cie.subprocess, "call", _failing_enrol_for(calls, "grok"))
    assert main([]) == 0
    assert _enrolled_hosts(calls) == ["grok", "muse", "mistral"]
    assert "defaulted grok enrolment failed" in capsys.readouterr().err


def test_requested_enrolment_failure_still_fails_the_install(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    monkeypatch.setattr(cie.subprocess, "call", _failing_enrol_for(calls, "grok"))
    assert main(["--answers", _answers(grok_runtime="enrol", consent_grok_runtime=True)]) == 5


def test_check_only_never_default_enrols(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _default_enrol_on(monkeypatch, lambda host: True)
    monkeypatch.setattr(cie, "_enrollment_roots", lambda *a: pytest.fail("--check reached _enrollment_roots"))
    main(["--check-only"])
    assert not _enrolled_hosts(calls)


def test_codex_and_grok_enrol_codex_first_each_once(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    answers = _answers(codex_runtime="enrol", grok_runtime="enrol",
                       consent_codex_runtime=True, consent_grok_runtime=True)
    assert main(["--host", "agy,codex,grok", "--answers", answers]) == 0
    hosts = [cmd[cmd.index("--host") + 1] for cmd, _ in calls[1:]]
    assert hosts == ["agy", "codex", "grok"]
    assert [("--enroll-runtime" in cmd) for cmd, _ in calls[1:]] == [False, True, True]
    assert all(kw["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin") for _, kw in calls[2:])


def test_grok_enrol_leaves_codex_unrequested_when_codex_key_absent(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    answers = _answers(grok_runtime="enrol", consent_grok_runtime=True)
    assert main(["--host", "codex,grok", "--answers", answers]) == 0
    assert [cmd[cmd.index("--host") + 1] for cmd, _ in calls[1:]] == ["codex", "grok"]
    assert "--enroll-runtime" not in calls[1][0] and "--enroll-runtime" in calls[2][0]


def test_grok_host_failure_is_forwarded_without_retry(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    rcs = iter([0, 7, 0])
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: (calls.append((cmd, kw)), next(rcs))[1])
    answers = _answers(codex_runtime="enrol", grok_runtime="enrol",
                       consent_codex_runtime=True, consent_grok_runtime=True)
    assert main(["--answers", answers]) == 7
    assert len(calls) == 2
    assert calls[1][0][-3:] == ["--host", "codex", "--enroll-runtime"]


def test_grok_skip_drops_grok_from_the_legacy_leg(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    assert main(["--host", "grok", "--answers", _answers(grok_runtime="skip")]) == 0
    assert len(calls) == 1
    calls.clear()
    assert main(["--host", "agy,grok", "--answers", _answers(grok_runtime="skip")]) == 0
    assert len(calls) == 2
    assert calls[1][0][-2:] == ["--host", "agy"]


@pytest.mark.parametrize("forwarded", [["--host", "grok"], ["--host", "agy, grok"]])
def test_grok_skip_rejects_conflicting_forwarded_host_before_setup(tmp_path, monkeypatch, capsys, forwarded):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", _answers(grok_runtime="skip"), "--", *forwarded]) == 2
    assert not calls
    assert "grok_runtime=skip conflicts with forwarded --host grok" in capsys.readouterr().err


def test_grok_check_only_collects_no_answers_and_writes_nothing(tmp_path, monkeypatch):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    _write_manifest(tmp_path / "repo", _base_manifest(standalone_setup_script={
        _PLATFORM_KEY: "scripts/setup.py", "entry_point_contract": {"check_only_flag": "--check"}}))
    monkeypatch.setattr(cie, "_grok_selection", lambda *a: pytest.fail("must not validate"))
    assert main(["--check-only", "--host", "grok",
                 "--answers", _answers(grok_runtime="enrol", consent_grok_runtime=True)]) == 0
    assert len(calls) == 1
    assert calls[0][0][-3:] == ["--check", "--host", "grok"]
    assert "--enroll-runtime" not in calls[0][0]


def test_grok_answer_against_a_planner_without_the_gate_is_refused(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie, "_planner", lambda root: SimpleNamespace(
        _load_answers=lambda spec: json.loads(spec), codex_runtime_requested=lambda raw: False))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    assert main(["--answers", _answers(grok_runtime="enrol", consent_grok_runtime=True)]) == 2


def test_usage_names_grok_and_the_automatic_device():
    assert "grok_runtime" in cie._USAGE and "muse_runtime" in cie._USAGE and "automatically" in cie._USAGE


def _agy_wrapper(tmp_path, monkeypatch, verify_rc=0):
    calls = _grok_wrapper(tmp_path, monkeypatch)
    verified = []
    monkeypatch.setattr(cie, "_verify_agy_registration", lambda: verified.append(len(calls)) or verify_rc)
    return calls, verified


def test_agy_enrol_runs_one_strict_leg_then_verifies_the_native_registration(tmp_path, monkeypatch):
    calls, verified = _agy_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", _answers(agy_runtime="enrol", consent_agy_runtime=True)]) == 0
    assert len(calls) == 2 and calls[1][0][-3:] == ["--host", "agy", "--enroll-runtime"]
    assert calls[1][1]["stdin"] == cie.subprocess.DEVNULL
    assert calls[1][1]["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin")
    assert verified == [2]


def test_agy_registration_that_is_not_effective_fails_the_install_before_later_hosts(tmp_path, monkeypatch):
    calls, verified = _agy_wrapper(tmp_path, monkeypatch, verify_rc=7)
    answers = _answers(agy_runtime="enrol", grok_runtime="enrol", consent_agy_runtime=True, consent_grok_runtime=True)
    assert main(["--answers", answers]) == 7
    assert [cmd[cmd.index("--host") + 1] for cmd, _ in calls[1:]] == ["agy"]


def test_agy_enrol_runs_after_codex_and_before_grok(tmp_path, monkeypatch):
    calls, _ = _agy_wrapper(tmp_path, monkeypatch)
    answers = _answers(codex_runtime="enrol", agy_runtime="enrol", grok_runtime="enrol", consent_codex_runtime=True,
                       consent_agy_runtime=True, consent_grok_runtime=True)
    assert main(["--answers", answers]) == 0
    assert [cmd[cmd.index("--host") + 1] for cmd, _ in calls[1:]] == ["codex", "agy", "grok"]


def test_agy_failed_strict_leg_is_forwarded_and_never_verified(tmp_path, monkeypatch):
    calls, verified = _agy_wrapper(tmp_path, monkeypatch)
    monkeypatch.setattr(cie.subprocess, "call", lambda cmd, **kw: 0 if "--enroll-runtime" not in cmd else 7)
    assert main(["--answers", _answers(agy_runtime="enrol", consent_agy_runtime=True)]) == 7
    assert verified == []


@pytest.mark.parametrize("consent", [None, False, "true", 1])
def test_agy_enrol_without_literal_true_consent_fails_before_any_spawn(tmp_path, monkeypatch, consent):
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    answers = {"agy_runtime": "enrol"} if consent is None else {"agy_runtime": "enrol", "consent": {"agy_runtime": consent}}
    assert main(["--answers", json.dumps(answers)]) == 2


@pytest.mark.parametrize("answers", [_answers(agy_runtime="skip"), _answers(grok_runtime="skip")])
def test_agy_skip_or_absent_spawns_no_agy_enrolment_and_never_verifies(tmp_path, monkeypatch, answers):
    calls, verified = _agy_wrapper(tmp_path, monkeypatch)
    assert main(["--answers", answers]) == 0
    assert not any("--enroll-runtime" in cmd and "agy" in cmd for cmd, _ in calls)
    assert verified == []


def test_agy_skip_drops_agy_from_the_legacy_leg_and_rejects_a_forwarded_host(tmp_path, monkeypatch, capsys):
    calls, _ = _agy_wrapper(tmp_path, monkeypatch)
    assert main(["--host", "agy,grok", "--answers", _answers(agy_runtime="skip")]) == 0
    assert calls[1][0][-2:] == ["--host", "grok"]
    calls.clear()
    assert main(["--answers", _answers(agy_runtime="skip"), "--", "--host", "agy"]) == 2
    assert not calls and "agy_runtime=skip conflicts" in capsys.readouterr().err


def test_agy_check_only_collects_no_answers_and_writes_nothing(tmp_path, monkeypatch):
    calls, verified = _agy_wrapper(tmp_path, monkeypatch)
    _write_manifest(tmp_path / "repo", _base_manifest(standalone_setup_script={
        _PLATFORM_KEY: "scripts/setup.py", "entry_point_contract": {"check_only_flag": "--check"}}))
    monkeypatch.setattr(cie, "_agy_selection", lambda *a: pytest.fail("must not validate"))
    assert main(["--check-only", "--host", "agy", "--answers", _answers(agy_runtime="enrol")]) == 0
    assert verified == [] and len(calls) == 1 and calls[0][0][-3:] == ["--check", "--host", "agy"]


def test_agy_answer_against_a_planner_without_the_gate_is_refused(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cie, "_planner", lambda root: SimpleNamespace(
        _load_answers=lambda spec: json.loads(spec), codex_runtime_requested=lambda raw: False))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    assert main(["--answers", _answers(agy_runtime="enrol", consent_agy_runtime=True)]) == 2


def test_agy_real_planner_gate_refuses_missing_consent_and_accepts_literal_true(tmp_path, monkeypatch):
    _host_fixture(tmp_path, monkeypatch)
    root = Path(__file__).resolve().parents[2]
    assert cie._agy_selection(root, json.dumps({"agy_runtime": "skip"})) is False
    assert cie._agy_selection(root, json.dumps({"agy_runtime": "enrol", "consent": {"agy_runtime": True}})) is True
    assert cie._agy_selection(root, json.dumps({"codex_runtime": "skip"})) is None
    with pytest.raises(ValueError):
        cie._agy_selection(root, json.dumps({"agy_runtime": "enrol", "consent": {"agy_runtime": "true"}}))


def test_plan_forwards_only_hosts_the_selected_planner_supports(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _host_fixture(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(cie, "_planner", lambda *a: SimpleNamespace(
        main=lambda argv: seen.append(argv) or 0, plugin_hosts=lambda: ("claude", "agy")))
    monkeypatch.setattr(cie.subprocess, "call", lambda *a, **kw: pytest.fail("must not spawn"))
    assert main(["--plan", "--host", "agy, grok, codex"]) == 0
    assert seen == [["--plan", "--host", "agy"]]


def test_verify_agy_registration_exit_follows_the_native_outcome(monkeypatch, capsys):
    from coordinator_core.install import host_install_agy as hia

    outcome, checks = {}, []

    def _register(**kw):
        checks.append(kw.get("check"))
        if "r" in outcome:
            return outcome["r"]
        raise outcome["e"]

    monkeypatch.setattr(hia, "register_plugin", _register)
    for status, expected in ((hia.PLUGIN_CURRENT, 0), (hia.PLUGIN_DEFERRED, 0), (hia.PLUGIN_WOULD_REGISTER, 7), (hia.PLUGIN_FAILED, 7)):
        outcome["r"] = hia.PluginRegistration(status, Path("tree"), ("a note",))
        assert cie._verify_agy_registration() == expected
    assert "agy plugin failed" in capsys.readouterr().err
    del outcome["r"]
    outcome["e"] = hia.HostInstallRefused("machine mutation is off")
    assert cie._verify_agy_registration() == 7
    assert "refused" in capsys.readouterr().err
    assert checks and all(c is True for c in checks)
