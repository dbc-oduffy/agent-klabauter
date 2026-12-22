"""check-dispatch-event-parity: plugin-root resolution, production-only legs, equal and diverging verdicts."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dispatch_event_parity"


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location("check_dispatch_event_parity_under_test", _BIN / "check-dispatch-event-parity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plugin(tmp_path):
    root = tmp_path / "plugin"
    (root / "hooks").mkdir(parents=True)
    manifest = {
        "PreToolUse": [
            {"matcher": "Agent|Workflow", "door_op": "hooks.guard_brief_prescribed_method"},
            {"matcher": "Workflow", "script": "em-presubmit-advisory.py"},
            {"matcher": "Workflow", "script": "preuse-workflow-dispatch.py"},
            {"matcher": "Write|Edit", "door_op": "hooks.preuse_write_dispatch", "then_script": "preuse-write-dispatch.py"},
            {"matcher": "Write", "script": "guard-home-root-write.py"},
            {"matcher": "Bash", "script": "guard-self-clone-into-repo.py"},
        ]
    }
    (root / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.fixture
def settings(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "hook-run").write_text("", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _stub_runs(monkeypatch, mod, production_out, native_out, seen=None):
    def fake_run(argv, **kwargs):
        if seen is not None:
            seen.append((argv, kwargs))
        out = native_out if "--stdin-hook" in argv else production_out
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)


def test_refuses_naming_the_key_when_no_plugin_root_resolves(mod, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_bash.json")])
    assert rc == 2
    assert "refused: CLAUDE_PLUGIN_ROOT unset" in capsys.readouterr().out


def test_resolves_plugin_root_from_installed_plugins_when_env_unset(mod, monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    claude = tmp_path / "claude"
    (claude / "plugins").mkdir(parents=True)
    installed = {"version": 2, "plugins": {
        "other@m": [{"installPath": "/not/this"}],
        "coordinator@mkt": [{"scope": "user", "installPath": str(tmp_path / "coord")}],
    }}
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(installed), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    assert mod.resolve_plugin_root() == tmp_path / "coord"


def test_env_plugin_root_outranks_installed_plugins(mod, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "from-env"))
    assert mod.resolve_plugin_root() == tmp_path / "from-env"


def test_production_only_legs_come_from_the_manifest(mod, plugin):
    assert mod.production_only_legs(plugin, "PreToolUse", "Workflow") == [
        "em-presubmit-advisory.py", "block-unharvested-canvas-dispatch.py"]
    assert mod.production_only_legs(plugin, "PreToolUse", "Write") == ["guard-home-root-write.py"]
    assert mod.production_only_legs(plugin, "PreToolUse", "Bash") == ["guard-self-clone-into-repo.py"]


def test_equal_envelopes_print_parity_equal_and_exit_zero(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    seen = []
    _stub_runs(monkeypatch, mod, "", "{}\n", seen)
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    out = capsys.readouterr().out
    assert rc == 0
    assert "parity: equal" in out
    legs_line = next(line for line in out.splitlines() if line.startswith("PRODUCTION_ONLY_LEGS:"))
    ledger = mod.load_ledger()
    assert f"em-presubmit-advisory.py ({ledger['em-presubmit-advisory'].reason})" in legs_line
    assert f"block-unharvested-canvas-dispatch.py ({ledger['block-unharvested-canvas-dispatch'].reason})" in legs_line
    prod_argv, prod_kwargs = seen[0]
    assert prod_argv[1:] == [str(plugin / "hooks" / "scripts" / "hook-dispatch.py"), "PreToolUse"]
    cwd = json.loads(prod_kwargs["input"])["cwd"]
    assert cwd == prod_kwargs["cwd"]
    assert not Path(cwd).exists()


def test_each_side_gets_its_own_session_id_and_cwd_of_equal_length(mod, monkeypatch, plugin, settings):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    seen = []
    _stub_runs(monkeypatch, mod, "", "", seen)
    mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    prod, native = (json.loads(kwargs["input"]) for _, kwargs in seen[:2])
    assert prod["session_id"] != native["session_id"]
    assert len(prod["session_id"]) == len(native["session_id"])
    assert prod["cwd"] != native["cwd"]
    assert len(prod["cwd"]) == len(native["cwd"])
    assert prod["cwd"] == seen[0][1]["cwd"] and native["cwd"] == seen[1][1]["cwd"]


def test_each_sides_cwd_and_session_id_are_masked_before_comparing(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))

    def fake_run(argv, **kwargs):
        body = json.loads(kwargs["input"])
        out = json.dumps({"systemMessage": f"{body['cwd']} {body['session_id']}"})
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    assert rc == 0
    assert "parity: equal" in capsys.readouterr().out


def test_a_native_that_did_not_dispatch_exits_one_even_when_both_sides_are_silent(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))

    def fake_run(argv, **kwargs):
        err = "hook-run: no origin worktree resolvable: no git worktree encloses the cwd" if "--stdin-hook" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr=err)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "native did not dispatch" in out
    assert "parity: equal" not in out


_HOME_ROOT_DENY = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "AN-AGENT-WRITE-TO-THE-HOME-ROOT-IS-REFUSED: file at the home root"}}
_HOME_ROOT_ADVISORY = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "allow",
    "additionalContext": "Advisory: DENY: file created directly in the home dir. Instead: write under scratch."}}


def test_a_recorded_diff_prints_its_reason_and_exits_zero(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), json.dumps(_HOME_ROOT_ADVISORY))
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_write.json")])
    out = capsys.readouterr().out
    assert rc == 0
    assert "recorded: guard-home-root-write: " in out
    assert "ADVISORY_BY_RULING" in out
    assert "parity: equal" not in out


def test_a_recorded_marker_with_the_wrong_native_answer_is_unexplained(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_write.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "recorded:" not in out


def test_the_cadence_record_needs_an_empty_native_answer(mod, monkeypatch, plugin, settings):
    rows = mod.load_recorded_divergences()
    production = {"hookSpecificOutput": {"permissionDecisionReason": "loop-arming-cadence: floor"}}
    assert mod.recorded_divergence(rows, "PreToolUse", "ScheduleWakeup", production, {}).leg == "guard-loop-arming-cadence"
    assert mod.recorded_divergence(rows, "PreToolUse", "ScheduleWakeup", production, {"x": 1}) is None
    assert mod.recorded_divergence(rows, "PreToolUse", "Write", production, {}) is None
    assert mod.recorded_divergence(rows, "PostToolUse", "ScheduleWakeup", production, {}) is None


def test_home_placeholder_expands_to_the_running_home_before_the_payload_is_piped(mod, monkeypatch, plugin, settings):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    seen = []
    _stub_runs(monkeypatch, mod, "", "", seen)
    mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "saved_corpus" / "PreToolUse-Write.json")])
    sent = json.loads(seen[0][1]["input"])
    assert sent["tool_input"]["file_path"] == str(Path.home()) + "/x.txt"
    assert "__HOME__" not in seen[0][1]["input"]


def test_corpus_mode_reports_each_payload_and_the_unexplained_count(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name in ("PreToolUse-Write.json", "PreToolUse-Workflow_other.json"):
        (corpus / name).write_text((_FIXTURES / "saved_corpus" / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), json.dumps(_HOME_ROOT_ADVISORY))
    rc = mod.main(["--corpus"])
    out = capsys.readouterr().out
    assert "PreToolUse-Write.json: recorded: guard-home-root-write: " in out
    assert "PreToolUse-Workflow_other.json: unexplained diff" in out
    assert out.strip().splitlines()[-1] == "corpus: 2 payloads, 1 unexplained"
    assert rc == 1


def test_corpus_mode_exits_zero_when_every_payload_is_equal_or_recorded(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    name = "PreToolUse-Workflow_other.json"
    (corpus / name).write_text((_FIXTURES / "saved_corpus" / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    _stub_runs(monkeypatch, mod, "", "{}")
    rc = mod.main(["--corpus"])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "corpus: 1 payloads, 0 unexplained"


def test_saved_corpus_holds_48_event_payloads_with_placeholders_and_no_user_path():
    files = sorted((_FIXTURES / "saved_corpus").glob("*.json"))
    assert len(files) == 48
    assert not [f for f in files if f.name == "hooks.json"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
        assert payload["hook_event_name"] in ("PreToolUse", "PostToolUse"), path.name
        assert payload["cwd"] == "/placeholder-rewritten-by-the-check", path.name
        assert "/Users/" not in text and "C:\\" not in text and "/home/" not in text, path.name


def test_diverging_envelopes_print_a_diff_and_exit_one(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
    _stub_runs(monkeypatch, mod, json.dumps(deny), "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_write.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "parity: equal" not in out
    assert '+    "permissionDecision": "deny"' not in out
    assert '-    "permissionDecision": "deny"' in out


def test_native_op_legs_are_not_listed_as_production_only(mod, plugin):
    ledger = mod.load_ledger()
    assert mod.production_only_legs(plugin, "PreToolUse", "Write", ledger) == []
    assert mod.production_only_legs(plugin, "PreToolUse", "Bash", ledger) == []
    assert mod.production_only_legs(plugin, "PreToolUse", "Workflow", ledger) == [
        "em-presubmit-advisory.py", "block-unharvested-canvas-dispatch.py"]


def test_a_production_only_leg_without_a_ledger_reason_exits_one(mod, monkeypatch, plugin, settings, capsys):
    manifest = json.loads((plugin / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    manifest["PreToolUse"].append({"matcher": "Workflow", "script": "guard-not-in-the-ledger.py"})
    (plugin / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    _stub_runs(monkeypatch, mod, "", "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "no ledger reason for production-only leg(s): guard-not-in-the-ledger.py" in out
    assert "parity: equal" not in out


#: Blocking PreToolUse EventRow matcher -> the deny fixtures production denies from a non-git cwd.
_DENY_FIXTURES = {
    "Bash|PowerShell": ("deny_bash_find_root.json", "deny_bash_recursive_grep.json", "deny_bash_home_root_write.json"),
    "Read|Grep|Glob": ("deny_grep_drive_root.json",),
    "Workflow": ("deny_workflow_engine_ask_no_repo.json",),
    "Write|Edit|MultiEdit|NotebookEdit": ("deny_write_home_root.json",),
}
#: Blocking rows with no deny payload from a non-git cwd, each with the probed reason.
_NO_FOREIGN_CWD_DENY = {
    "Agent|Workflow": "guard_brief_prescribed_method judges a brief against the repo's .claude/route-table.json; a non-git cwd has none",
    "Agent": "at the default guard level an unenumerated agent type answers an advisory, never a deny, and a suite-command brief answers nothing",
    "SendMessage": "preuse_sendmessage_dispatch is advisory only and never denies",
}


def _blocking_pretooluse_matchers():
    from coordinator_core.hooks import event_dispatch

    return {row.matcher for row in event_dispatch.EVENT_TABLE if row.event == "PreToolUse" and not row.advisory}


def test_every_blocking_pretooluse_row_has_a_deny_fixture_or_a_named_reason():
    rows = _blocking_pretooluse_matchers()
    assert rows == set(_DENY_FIXTURES) | set(_NO_FOREIGN_CWD_DENY)
    assert not set(_DENY_FIXTURES) & set(_NO_FOREIGN_CWD_DENY)
    assert all(_NO_FOREIGN_CWD_DENY.values())


def test_deny_fixtures_exist_and_their_tool_matches_their_row():
    import re

    shipped = {path.name for path in _FIXTURES.glob("deny_*.json")}
    assert shipped == {name for names in _DENY_FIXTURES.values() for name in names}
    for matcher, names in _DENY_FIXTURES.items():
        for name in names:
            payload = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
            assert payload["hook_event_name"] == "PreToolUse"
            assert re.fullmatch(matcher, payload["tool_name"]), name


def test_deny_fixtures_name_no_machine_path():
    for path in _FIXTURES.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text and "C:\\" not in text and "/home/" not in text, path.name


def test_shipped_fixtures_are_pretooluse_payloads_for_each_family():
    names = {"pretooluse_workflow.json": "Workflow", "pretooluse_bash.json": "Bash", "pretooluse_write.json": "Write"}
    for name, tool in names.items():
        payload = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
        assert payload["hook_event_name"] == "PreToolUse"
        assert payload["tool_name"] == tool


_SPAWN = "guard-runaway-spawn"
_CONFIG = "pretooluse-config-abs-path-guard"
_BASH_LS = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}
_SCRIPTS = {
    "silent": "import sys\nsys.stdin.read()\n",
    "prints": "import sys\nsys.stdin.read()\nprint('{\"x\": 1}')\n",
    "writes": "import sys\nsys.stdin.read()\nopen('touched.txt', 'w').write('x')\n",
    "friction": "import sys\nsys.stdin.read()\nimport os\nos.makedirs('.coordinator-local', exist_ok=True)\nopen('.coordinator-local/hook-friction.jsonl', 'a').write('{}\\n')\n",
}


def _applicability(monkeypatch, mod, plugin, settings, tmp_path, rows, scripts, skips=True, knows_mode=True):
    """Wires a fake hook-run: it starts the command after `--` unless `skips` and the mode is known."""
    real_run = subprocess.run
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    (plugin / "hooks" / "scripts").mkdir(parents=True, exist_ok=True)
    for leg, body in scripts.items():
        (plugin / "hooks" / "scripts" / f"{leg}.py").write_text(_SCRIPTS[body], encoding="utf-8")
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps(rows), encoding="utf-8")
    corpus = tmp_path / "empty-corpus"
    corpus.mkdir(exist_ok=True)
    monkeypatch.setattr(mod, "CASES_PATH", cases)
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)

    def fake_run(argv, **kwargs):
        mode = next((a for a in argv if str(a).startswith("--when-applies=")), None)
        if mode is not None:
            leg = mode.split("=", 1)[1]
            if not knows_mode or (skips and leg != "no-such-leg"):
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            argv = argv[argv.index("--") + 1:]
        return real_run(argv, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)


def _row(leg=_SPAWN, expect=None, control=False, **extra):
    row = {"leg": leg, "why": "case", "payload": _BASH_LS, **extra}
    if expect:
        row["expect"] = expect
    if control:
        row["control"] = True
    return row


def _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, rows, scripts, **kwargs):
    _applicability(monkeypatch, mod, plugin, settings, tmp_path, rows, scripts, **kwargs)
    rc = mod.main(["--applicability"])
    return rc, capsys.readouterr().out


def test_a_skip_where_the_script_printed_exits_one_naming_the_leg_and_case(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row()], {_SPAWN: "prints"})
    assert rc == 1
    assert f"wrong: {_SPAWN}: {_SPAWN} case: filter skipped but the script printed" in out
    assert out.strip().splitlines()[-1].endswith(", 1 wrong")


def test_a_skip_where_the_script_changed_a_file_without_printing_exits_one(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row()], {_SPAWN: "writes"})
    assert rc == 1
    assert "filter skipped but the script changed ['touched.txt']" in out


def test_the_config_guard_may_append_to_the_friction_log_and_nothing_else(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row(_CONFIG)], {_CONFIG: "friction"})
    assert rc == 0, out
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row(_CONFIG)], {_CONFIG: "writes"})
    assert rc == 1


def test_a_control_the_script_stays_silent_on_exits_one(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(expect="run", control=True)], {_SPAWN: "silent"}, skips=False)
    assert rc == 1
    assert f"wrong: {_SPAWN}: {_SPAWN} case: control stayed silent" in out
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(expect="run", control=True)], {_SPAWN: "prints"}, skips=False)
    assert rc == 0, out


def test_a_control_whose_only_answer_is_the_friction_log_is_not_silent(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(_CONFIG, expect="run", control=True)], {_CONFIG: "friction"}, skips=False)
    assert rc == 0, out


def test_a_skip_on_an_event_the_leg_is_never_registered_for_is_not_wrong(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    row = _row(payload={**_BASH_LS, "hook_event_name": "PostToolUse"})
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [row], {_SPAWN: "prints"})
    assert rc == 0, out


def test_a_ledger_key_renamed_by_the_mirror_still_gives_the_leg_its_reason(mod):
    ledger = mod.load_ledger()
    entry = next(e for name, e in ledger.items() if name.endswith("_abort_banner"))
    assert mod.leg_descriptions(["some_other_name_abort_banner.py"], ledger) == (
        [f"some_other_name_abort_banner.py ({entry.reason})"], [])
    assert mod.leg_descriptions(["unknown-leg.py"], ledger) == ([], ["unknown-leg.py"])


@pytest.mark.parametrize("tool, lowered", [("Bash", "nice -n 10 python3 a.py"), ("PowerShell", "PriorityClass='BelowNormal'; python a.py")])
def test_the_separately_registered_launch_guard_deny_is_recorded_against_the_priority_rewrite(mod, tool, lowered):
    rows = mod.load_recorded_divergences()
    deny = {"permissionDecisionReason": "[guard] box-degrading runaway spawn: current-launch thread caps missing"}
    row = mod.recorded_divergence(rows, "PreToolUse", tool, deny, {"updatedInput": {"command": lowered}})
    assert row is not None and row.leg == _SPAWN
    assert mod.recorded_divergence(rows, "PreToolUse", tool, deny, {}) is None


_ADVISORY = "Advisory: payload behind an interpreter the guard could not read."
_WIN_DENY = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "[guard] box-degrading runaway spawn: current-launch thread caps missing",
    "additionalContext": _ADVISORY}}
_WIN_NATIVE = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": _ADVISORY}}


def test_a_windows_bash_py_diff_with_no_nice_on_path_is_recorded_against_the_launch_guard(mod):
    rows = mod.load_recorded_divergences()
    no_nice, has_nice = (lambda name: None), (lambda name: "/usr/bin/" + name)
    row = mod.recorded_divergence(rows, "PreToolUse", "Bash", _WIN_DENY, _WIN_NATIVE, which=no_nice)
    assert row is not None and row.leg == _SPAWN
    assert mod.recorded_divergence(rows, "PreToolUse", "Bash", _WIN_DENY, _WIN_NATIVE, which=has_nice) is None
    other = {"hookSpecificOutput": {**_WIN_NATIVE["hookSpecificOutput"], "additionalContext": "something else"}}
    assert mod.recorded_divergence(rows, "PreToolUse", "Bash", _WIN_DENY, other, which=no_nice) is None
    lowered = {"hookSpecificOutput": {**_WIN_NATIVE["hookSpecificOutput"], "updatedInput": {"command": "x"}}}
    assert mod.recorded_divergence(rows, "PreToolUse", "Bash", _WIN_DENY, lowered, which=no_nice) is None
    bare_deny = {"hookSpecificOutput": {k: v for k, v in _WIN_DENY["hookSpecificOutput"].items() if k != "additionalContext"}}
    assert mod.recorded_divergence(rows, "PreToolUse", "Bash", bare_deny, {}, which=no_nice).leg == _SPAWN
    assert mod.recorded_divergence(rows, "PreToolUse", "PowerShell", _WIN_DENY, _WIN_NATIVE, which=no_nice) is None


def test_a_case_labelled_run_that_was_skipped_exits_one(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row(expect="run")], {_SPAWN: "silent"})
    assert rc == 1
    assert "labelled run but the filter skipped it" in out


def test_a_case_labelled_skip_that_ran_exits_one(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(expect="skip")], {_SPAWN: "silent"}, skips=False)
    assert rc == 1
    assert "labelled skip but the filter started it" in out


def test_a_hook_run_that_does_not_know_the_mode_is_a_typed_refusal(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, [_row()], {_SPAWN: "silent"}, knows_mode=False)
    assert rc == 2
    assert "does not know --when-applies" in out
    assert "applicability:" not in out


def test_all_clean_exits_zero_and_counts_each_check(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rows = [_row(expect="skip"), _row("postuse-sendmessage-unimatrix-route", expect="skip")]
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys, rows, {_SPAWN: "silent"})
    assert rc == 0
    assert out.strip().splitlines()[-1] == "applicability: 2 checks, 2 skipped, 0 wrong"


def test_applicability_cases_cover_every_reason_only_leg_with_both_labels_and_name_no_user_path(mod):
    rows = json.loads((_FIXTURES / "applicability_cases.json").read_text(encoding="utf-8"))
    legs = {leg for leg, entry in mod.load_ledger().items() if entry.reason}
    assert {row["leg"] for row in rows} == legs
    for leg in legs:
        assert {row["expect"] for row in rows if row["leg"] == leg} == {"run", "skip"}, leg
    assert all(set(row) <= {"leg", "payload", "expect", "why", "control", "setup"} for row in rows)


_IDENTITY_CHECKER = (
    Path(__file__).resolve().parents[3]
    / "dist" / "mirror-native" / "agent-klabauter" / ".github" / "scripts" / "check-persona-names.py"
)


@pytest.mark.skipif(not _IDENTITY_CHECKER.is_file(), reason="the published mirror carries no dist/ source")
def test_no_fixture_file_name_carries_a_private_name():
    """The publish rename rewrites file contents, never file names."""
    spec = importlib.util.spec_from_file_location("identity_checker_for_fixtures", _IDENTITY_CHECKER)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    names = [p.relative_to(_FIXTURES).as_posix() for p in _FIXTURES.rglob("*") if p.is_file()]
    assert len(names) > 48
    assert not {n: hits for n in names if (hits := checker.findings_in(n, n))}
