"""check-dispatch-event-parity: plugin-root resolution, production-only legs, equal and diverging verdicts."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.rag_servers import ANY_TOOL_MATCHER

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
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-settings"))
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_bash.json")])
    assert rc == 2
    out = capsys.readouterr().out
    assert "refused: CLAUDE_PLUGIN_ROOT unset" in out
    assert "installed_plugins.json" in out and "repos.content_root" in out


@pytest.mark.parametrize("name, text", [
    ("registry.local.toml", "[repos]\ncontent_root = '{root}'\n"),
    ("registry.toml", "\"repos.content_root\" = '{root}'\n"),
])
def test_plugin_root_resolves_from_the_machine_local_registry(mod, monkeypatch, tmp_path, name, text):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    machine_local = tmp_path / "settings" / "machine-local"
    machine_local.mkdir(parents=True)
    (machine_local / name).write_text(text.format(root=(tmp_path / "doe").as_posix()), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    assert mod.resolve_plugin_root() == tmp_path / "doe" / "coordinator"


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
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_write.json")])
    out = capsys.readouterr().out
    assert rc == 0
    assert "recorded: guard-home-root-write: " in out
    assert "plugin refuses writes to the home root" in out
    assert "parity: equal" not in out


def test_a_recorded_marker_with_the_wrong_native_answer_is_unexplained(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), json.dumps(_HOME_ROOT_ADVISORY))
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
    _stub_runs(monkeypatch, mod, json.dumps(_HOME_ROOT_DENY), "")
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


def _parity_fixture(tmp_path, control, event="PreToolUse", tool="Workflow"):
    path = tmp_path / "payload.json"
    path.write_text(json.dumps({
        "hook_event_name": event, "session_id": "s", "cwd": "/x", "tool_name": tool,
        "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "x"}}, "_parity": control,
    }), encoding="utf-8")
    return path


def _sides(monkeypatch, mod, plugin, on_side):
    """Fakes both hook sides (git still runs); `on_side(native, kwargs)` returns that side's stdout."""
    real_run = subprocess.run
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))

    def fake_run(argv, **kwargs):
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=on_side("--stdin-hook" in argv, kwargs), stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)


def _check(mod, fixture, event="PreToolUse"):
    return mod.main(["--event", event, "--fixture", str(fixture)])


def test_a_git_cwd_payload_runs_each_side_in_its_own_repo_without_the_project_dir(
        mod, monkeypatch, plugin, settings, tmp_path):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    seen = []

    def on_side(native, kwargs):
        cwd = Path(kwargs["cwd"])
        branch = (cwd / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        seen.append((cwd, branch, (cwd / "docs" / "plans").is_dir(), kwargs["env"], json.loads(kwargs["input"])))
        return ""

    _sides(monkeypatch, mod, plugin, on_side)
    assert _check(mod, _parity_fixture(tmp_path, {"cwd": "git"})) == 0
    (prod, native) = seen
    assert prod[0] != native[0]
    for cwd, branch, has_plans, env, body in seen:
        assert branch == "ref: refs/heads/main" and has_plans
        assert "CLAUDE_PROJECT_DIR" not in env
        assert body["cwd"] == str(cwd) and "_parity" not in body
        assert not cwd.exists()


@pytest.mark.parametrize("control", [None, {"cwd": "git"}])
def test_each_side_names_its_payload_session_in_its_environment_and_no_other(
        mod, monkeypatch, plugin, settings, tmp_path, control):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "caller-session")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "caller-override")
    seen = []

    def on_side(native, kwargs):
        seen.append((kwargs["env"], json.loads(kwargs["input"])))
        return ""

    _sides(monkeypatch, mod, plugin, on_side)
    assert _check(mod, _parity_fixture(tmp_path, control)) == 0
    assert len(seen) == 2
    for env, body in seen:
        assert env["CLAUDE_CODE_SESSION_ID"] == body["session_id"]
        assert "COORDINATOR_SESSION_ID" not in env


def test_a_cut_payload_reaches_both_sides_as_the_same_invalid_json(mod, monkeypatch, plugin, settings, tmp_path):
    bodies = []

    def on_side(native, kwargs):
        body = kwargs["input"]
        cwd = json.dumps(kwargs["cwd"])[1:-1]
        bodies.append(body.replace(cwd, "<CWD>").replace("parity-nati", "parity-prod"))
        return ""

    _sides(monkeypatch, mod, plugin, on_side)
    assert _check(mod, _parity_fixture(tmp_path, {"cut_after": "coordinator:engine-ask"})) == 0
    prod, native = (re.sub(r"parity-prod-[0-9a-f]{16}", "S", body) for body in bodies)
    assert prod == native
    assert prod.endswith("coordinator:engine-ask")
    with pytest.raises(ValueError):
        json.loads(prod)


def test_a_cut_after_text_the_body_does_not_hold_is_refused(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    _sides(monkeypatch, mod, plugin, lambda native, kwargs: "")
    assert _check(mod, _parity_fixture(tmp_path, {"cut_after": "not-there"})) == 2
    assert "not-there" in capsys.readouterr().out


def _scaffold(tail, title="Probe"):
    return (f'---\ntitle: "{title}"\nplan_id: "pln-probe-{tail}"\ndeliverable_id: "dlv-probe-{tail}"\n---\n\n# {title}\n')


@pytest.mark.parametrize("production, native, rc", [
    (_scaffold("aaaaaa"), _scaffold("bbbbbb"), 0),
    (_scaffold("aaaaaa"), _scaffold("bbbbbb", "Other"), 1),
    (_scaffold("aaaaaa") + "plan_id: pln-x-aaaaaa\n", _scaffold("aaaaaa") + "plan_id: pln-x-bbbbbb\n", 1),
    (_scaffold("aaaaaa"), None, 1),
    (None, _scaffold("aaaaaa"), 1),
])
def test_files_written_in_a_git_cwd_are_compared_but_for_the_minted_tails(
        mod, monkeypatch, plugin, settings, tmp_path, capsys, production, native, rc):
    def on_side(is_native, kwargs):
        text = native if is_native else production
        if text is not None:
            (Path(kwargs["cwd"]) / "docs" / "plans" / "p.md").write_text(text, encoding="utf-8")
        return ""

    _sides(monkeypatch, mod, plugin, on_side)
    assert _check(mod, _parity_fixture(tmp_path, {"cwd": "git"})) == rc
    assert ("files differ: docs/plans/p.md" in capsys.readouterr().out) is bool(rc)


def _context(text, **extra):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text, **extra}}


def test_a_native_only_record_is_exact(mod):
    rows = mod.load_recorded_divergences()
    text = next(r.native_only for r in rows if r.leg == "preuse-monitor-dispatch")

    def leg(production, native):
        row = mod.recorded_divergence(rows, "PreToolUse", "Monitor", production, native)
        return row and row.leg

    assert leg({}, _context(text)) == "preuse-monitor-dispatch"
    assert leg({}, _context(text + " more")) is None
    assert leg({}, _context(text, permissionDecision="deny")) is None
    assert leg(_context("x"), _context(text)) is None


def test_the_cut_submission_record_is_exact(mod):
    rows = mod.load_recorded_divergences()
    text = next(r.native_only for r in rows if r.leg == "preuse-workflow-dispatch")
    deny = _context("x", permissionDecision="deny", permissionDecisionReason="hook payload unparseable")

    def matches(production, native):
        return mod.recorded_divergence(rows, "PreToolUse", "Workflow", production, native) is not None

    assert matches(deny, _context(text))
    assert not matches(deny, _context(text + " more"))
    assert not matches(deny, _context(text, permissionDecision="deny"))
    assert not matches({}, _context(text))


def test_a_rewrite_record_needs_the_rewritten_production_answer_and_nothing_else(mod):
    rows = mod.load_recorded_divergences()
    tail = " `name:` stripped.\n\nSee {}coordinator/docs/wiki/guards/g.md#a."
    production = _context("[coordinator] Hand.\n[named-dispatch guard]" + tail.format("~/a b/DoE/"),
                          permissionDecision="allow")
    expected = _context("[coordinator] Hand.\n[coordinator] [named-dispatch guard]" + tail.format(""),
                        permissionDecision="allow")

    def matches(native):
        return mod.recorded_divergence(rows, "PreToolUse", "Agent", production, native) is not None

    assert matches(expected)
    no_allow = {k: v for k, v in expected["hookSpecificOutput"].items() if k != "permissionDecision"}
    assert not matches({"hookSpecificOutput": no_allow})
    assert not matches({"hookSpecificOutput": {**expected["hookSpecificOutput"], "extra": 1}})
    assert not matches(production)


def test_saved_corpus_covers_every_registered_event_with_placeholders_and_no_user_path():
    from coordinator_core.hooks.event_dispatch import EVENT_TABLE

    files = sorted((_FIXTURES / "saved_corpus").glob("*.json"))
    assert len(files) == 73
    assert not [f for f in files if f.name == "hooks.json"]
    assert {json.loads(f.read_text(encoding="utf-8"))["hook_event_name"] for f in files} == {row.event for row in EVENT_TABLE}
    for path in files:
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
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
    assert mod.production_only_legs(plugin, "PreToolUse", "Write", ledger) == ["guard-home-root-write.py"]
    assert mod.production_only_legs(plugin, "PreToolUse", "Bash", ledger) == []
    assert mod.production_only_legs(plugin, "PreToolUse", "Workflow", ledger) == [
        "block-unharvested-canvas-dispatch.py"]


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
    f"Bash|PowerShell|{ANY_TOOL_MATCHER}": "guard_engine_corpus_only denies only a worker whose own spawn transcript carries the engine-corpus-only line; a fixture has none",
    "Agent|Workflow": "guard_brief_prescribed_method judges a brief against the repo's .claude/route-table.json; a non-git cwd has none",
    "Agent": "at the default guard level an unenumerated agent type answers an advisory, never a deny, and a suite-command brief answers nothing",
    "SendMessage": "preuse_sendmessage_dispatch is advisory only and never denies",
    "Write|Edit|MultiEdit": "the hosted config-path guard judges against the box's machine-local registry, so no checked-in payload denies on every box",
    "EnterWorktree|ExitWorktree": "the plugin script prints nothing from a non-git cwd while block_worktree_tool denies, so no payload both sides deny exists",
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


def test_a_control_row_counts_as_one_check_not_two(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(expect="run", control=True)], {_SPAWN: "prints"}, skips=False)
    assert rc == 0, out
    assert out.strip().splitlines()[-1] == "applicability: 1 checks, 0 skipped, 0 wrong"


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
    assert mod._ledger_entry(ledger, "some_other_name_abort_banner") is entry
    assert mod.leg_descriptions(["unknown-leg.py"], ledger) == ([], ["unknown-leg.py"])


def _launch_guard_rows(mod):
    """Rows in the launch-guard shape, built here so `rewrite_needs` stays covered."""
    row = mod._ledger_module().RecordedDivergence
    shapes = (("Bash", "nice -n 10", "nice"), ("PowerShell", "BelowNormal", None), ("Bash|PowerShell", None, None))
    return tuple(
        row(leg=_SPAWN, event="PreToolUse", tool_regex=tool, marker="box-degrading runaway spawn",
            native_marker=lowered, reason="The launch guard answers as its own registration.", rewrite_needs=needs)
        for tool, lowered, needs in shapes
    )


@pytest.mark.parametrize("tool, lowered", [("Bash", "nice -n 10 python3 a.py"), ("PowerShell", "PriorityClass='BelowNormal'; python a.py")])
def test_a_launch_guard_row_is_recorded_against_the_priority_rewrite(mod, tool, lowered):
    rows = _launch_guard_rows(mod)
    deny = {"permissionDecisionReason": "[guard] box-degrading runaway spawn: current-launch thread caps missing"}
    row = mod.recorded_divergence(rows, "PreToolUse", tool, deny, {"updatedInput": {"command": lowered}})
    assert row is not None and row.leg == _SPAWN
    silent = mod.recorded_divergence(rows, "PreToolUse", tool, deny, {})
    assert silent is not None and silent.leg == _SPAWN and silent.native_marker is None
    other = {"updatedInput": {"command": "something else"}}
    assert mod.recorded_divergence(rows, "PreToolUse", tool, deny, other) is None


_ADVISORY = "Advisory: payload behind an interpreter the guard could not read."
_WIN_DENY = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "[guard] box-degrading runaway spawn: current-launch thread caps missing",
    "additionalContext": _ADVISORY}}
_WIN_NATIVE = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": _ADVISORY}}


def test_a_windows_bash_py_diff_with_no_nice_on_path_is_recorded_against_the_launch_guard(mod):
    rows = _launch_guard_rows(mod)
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
    # each applies to every payload of its registration: no skip case
    legs -= {"claude_external_registry", "guard-home-root-write", "hook-launch-select"}
    assert {row["leg"] for row in rows} == legs
    for leg in legs:
        assert {row["expect"] for row in rows if row["leg"] == leg} == {"run", "skip"}, leg
    assert all(set(row) <= {"leg", "payload", "expect", "why", "control", "setup"} for row in rows)


def test_a_session_start_leg_is_matched_on_source(mod, plugin):
    manifest = {"SessionStart": [{"matcher": "startup|resume", "script": "assert-em-role.py"}]}
    (plugin / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def legs(source):
        subject = mod.matcher_subject("SessionStart", {"source": source, "tool_name": "startup"})
        return mod.production_only_legs(plugin, "SessionStart", subject)

    assert legs("startup") == ["assert-em-role.py"]
    assert legs("compact") == []
    assert mod.matcher_subject("PreToolUse", {"source": "startup", "tool_name": "Bash"}) == "Bash"


def test_tree_answers_from_this_checkout_and_never_starts_hook_run(mod, monkeypatch, plugin, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-hook-run"))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    name = "PreToolUse-Workflow_other.json"
    (corpus / name).write_text((_FIXTURES / "saved_corpus" / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    seen = []
    _stub_runs(monkeypatch, mod, "", "{}", seen)
    mod.main(["--corpus", "--tree"])
    assert name in capsys.readouterr().out
    argvs = [argv for argv, _ in seen]
    assert not [argv for argv in argvs if "--stdin-hook" in argv or "hook-run" in Path(argv[0]).name]
    native_argv, native_kwargs = seen[1]
    assert native_argv == mod.tree_argv()
    assert Path(native_argv[-1]) == _BIN.parents[1]
    assert json.loads(native_kwargs["input"])["env"]["COORDINATOR_SETTINGS_HOME"] == str(tmp_path / "no-hook-run")


def test_the_tree_child_dispatches_and_a_failing_one_is_marked(mod, tmp_path):
    payload = json.dumps({"hook_event_name": "NoSuchEvent"})
    stdout, stderr = mod._run(mod.tree_argv(), payload, tmp_path)
    assert isinstance(json.loads(stdout), dict), stderr
    assert mod._TREE_FAILED_MARKER not in stderr
    stdout, stderr = mod._run([*mod.tree_argv()[:-1], str(tmp_path)], "not json", tmp_path)
    assert stdout == ""
    assert mod._TREE_FAILED_MARKER in stderr


def test_forwarded_env_keeps_the_door_names_and_prefixes_only(mod):
    env = {"CLAUDE_CONFIG_DIR": "c", "COORDINATOR_ALLOW_X": "1", "PATH": "p", "CLAUDE_HOME": ""}
    assert mod.forwarded_env(env) == {"CLAUDE_CONFIG_DIR": "c", "COORDINATOR_ALLOW_X": "1"}


def test_each_side_of_the_near_compaction_payload_gets_its_own_transcripts_and_agent_id(
        mod, monkeypatch, plugin, settings):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    sides = []

    def fake_run(argv, **kwargs):
        body = json.loads(kwargs["input"])
        parent = Path(body["transcript_path"])
        own = parent.with_suffix("") / "subagents" / f"agent-{body['agent_id']}.jsonl"
        tokens = [json.loads(p.read_text(encoding="utf-8"))["message"]["usage"]["cache_read_input_tokens"]
                  for p in (parent, own)]
        sides.append((body, parent, tokens))
        out = json.dumps({"systemMessage": body["agent_id"]})
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    fixture = _FIXTURES / "saved_corpus" / "PostToolUse-subagent_near_compaction.json"
    passed, report = mod.check("PostToolUse", fixture, plugin)
    assert passed, report
    (prod, prod_parent, prod_tokens), (native, native_parent, native_tokens) = sides
    assert prod["agent_id"] != native["agent_id"]
    assert len(prod["agent_id"]) == len(native["agent_id"])
    assert prod_parent != native_parent
    assert prod_parent.parent == Path(prod["cwd"]) and native_parent.parent == Path(native["cwd"])
    for parent_tokens, own_tokens in (prod_tokens, native_tokens):
        assert parent_tokens < 2000 and own_tokens > 900000


def test_a_control_answered_only_by_the_friction_log_counts(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _rules(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                     [_row(_CONFIG, expect="run", control=True)], {_CONFIG: "friction"}, skips=False)
    assert rc == 0, out


def test_a_saved_payload_is_compared_only_on_events_the_manifest_registers(
        mod, monkeypatch, plugin, settings, tmp_path, capsys):
    _applicability(monkeypatch, mod, plugin, settings, tmp_path, [], {_SPAWN: "prints"})
    manifest = {"PreToolUse": [{"matcher": "Bash", "script": f"{_SPAWN}.py"}]}
    (plugin / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    saved = tmp_path / "empty-corpus" / "saved.json"
    saved.write_text(json.dumps({**_BASH_LS, "hook_event_name": "PostToolUse"}), encoding="utf-8")
    assert mod.main(["--applicability"]) == 0, capsys.readouterr().out
    saved.write_text(json.dumps(_BASH_LS), encoding="utf-8")
    assert mod.main(["--applicability"]) == 1
    assert f"wrong: {_SPAWN}: saved.json: filter skipped but the script printed" in capsys.readouterr().out


def _parity_corpus(monkeypatch, mod, plugin, tmp_path, payloads, native_writes=None):
    """A temp corpus whose two sides are faked; returns the (argv, payload, env, cwd facts) each side saw."""
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    corpus = tmp_path / "parity-corpus"
    corpus.mkdir()
    for name, payload in payloads.items():
        (corpus / name).write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    real_run = subprocess.run
    seen = []

    def fake_run(argv, **kwargs):
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        cwd = Path(kwargs["cwd"])
        hub = cwd / ".coordinator-local" / "coordinator-sessions"
        seen.append({
            "payload": json.loads(kwargs["input"]), "env": kwargs["env"], "git": (cwd / ".git").is_dir(),
            "rows": [p.read_text(encoding="utf-8") for p in hub.glob("*/dispatched-agents.txt")],
        })
        if native_writes and "--stdin-hook" in argv:
            (cwd / native_writes).write_text("x", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    return seen


_AGENT_START = {"hook_event_name": "SubagentStart", "session_id": "s", "agent_id": "a1", "agent_type": "name"}


def test_corpus_event_filter_runs_only_that_event(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    _parity_corpus(monkeypatch, mod, plugin, tmp_path,
                   {"a.json": _AGENT_START, "b.json": {"hook_event_name": "PreCompact"}})
    assert mod.main(["--corpus", "--event", "PreCompact"]) == 0
    out = capsys.readouterr().out
    assert "b.json: equal" in out and "a.json" not in out
    assert out.strip().splitlines()[-1] == "corpus: 1 payloads, 0 unexplained"
    assert mod.main(["--corpus", "--event", "Nothing"]) == 2
    assert "for event Nothing" in capsys.readouterr().out


def test_parity_keys_shape_each_side_and_are_never_sent(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    parity = {"git": True, "omit_session": True, "dispatched_type": "coordinator:code-reviewer"}
    seen = _parity_corpus(monkeypatch, mod, plugin, tmp_path, {"a.json": {**_AGENT_START, "_parity": parity}})
    assert mod.main(["--corpus"]) == 0, capsys.readouterr().out
    assert len(seen) == 2
    for side in seen:
        assert "_parity" not in side["payload"] and "session_id" not in side["payload"]
        assert side["git"]
        assert side["rows"] == ["a1\tunknown\tcoordinator:code-reviewer\t1\n"]
        assert side["env"]["CLAUDE_PLUGIN_ROOT"] == str(plugin)


def test_a_dispatched_agent_id_that_is_a_path_is_refused(mod):
    payload = {**_AGENT_START, "agent_id": "../x", "_parity": {"dispatched_type": "coordinator:code-reviewer"}}
    with pytest.raises(mod.Refusal):
        mod.split_parity(payload)


def test_a_file_only_one_side_wrote_is_an_unexplained_diff(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    _parity_corpus(monkeypatch, mod, plugin, tmp_path, {"a.json": {**_AGENT_START, "_parity": {"git": True}}},
                   native_writes="extra.txt")
    assert mod.main(["--corpus"]) == 1
    out = capsys.readouterr().out
    assert "a.json: files differ: ./extra.txt" in out
    assert "+./extra.txt" in out


def test_generated_hex_names_are_masked_in_paths_and_not_in_message_text(mod, tmp_path):
    masked = mod._mask("sidecar: share/x/exec.a86b695a148c58b78.md sha deadbeef1", tmp_path, "parity-prod-1")
    assert masked == "sidecar: share/x/exec.<HEX>.md sha deadbeef1"


def test_the_stamp_gate_is_opened_only_inside_the_tree_child(mod):
    call = "allow_unstamped_dispatch()"
    assert call in mod._TREE_CHILD
    assert Path(mod.__file__).read_text(encoding="utf-8").count(call) == 1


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


_RUNAWAY = "guard-runaway-spawn"
_LEG_FIELD = "script_leg_guard_runaway_spawn"


def _envelope(reason):
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}})


def _script_legs_run(mod, monkeypatch, plugin, settings, tmp_path, capsys, *, script_out, engine_out, row,
                     expect="deny"):
    """`--script-legs` over one runaway-spawn case; git runs for real, both sides are stubbed."""
    (plugin / "hooks" / "scripts").mkdir(parents=True, exist_ok=True)
    (plugin / "hooks" / "scripts" / f"{_RUNAWAY}.py").write_text("", encoding="utf-8")
    cases = tmp_path / "cases.json"
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "nohup x &"}}
    cases.write_text(json.dumps([{"leg": _RUNAWAY, "why": "case", "expect": expect, "payload": payload}]),
                     encoding="utf-8")
    corpus = tmp_path / "empty-corpus"
    corpus.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(mod, "SCRIPT_CASES_PATH", cases)
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    monkeypatch.setattr(mod, "_leg_names", lambda: (_RUNAWAY,))
    monkeypatch.setattr(mod, "_ROW_WAIT_S", 0)
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        if "--stdin-hook" not in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=script_out, stderr="")
        if row is not None:
            log = Path(kwargs["cwd"]).joinpath(*mod._ROW_LOG_REL)
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(json.dumps({
                "kind": "process_time", "op": "hooks.dispatch_event", "measurement_scope": "per_op_handler",
                "sid": kwargs["env"]["COORDINATOR_SESSION_ID"], **row}) + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout=engine_out, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    rc = mod.main(["--script-legs"])
    return rc, capsys.readouterr().out


def test_script_legs_pass_when_the_engine_carries_the_scripts_deny(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _script_legs_run(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                               script_out=_envelope("no detached spawns"),
                               engine_out=_envelope("no detached spawns"), row={_LEG_FIELD: "done"})
    assert rc == 0, out
    assert "script-legs: 2 cases, 0 unexplained, 0 starts" in out


@pytest.mark.parametrize("engine, row, said", [
    ("no detached spawn", {_LEG_FIELD: "done"}, "deny reason differs"),
    ("no detached spawns", {_LEG_FIELD: "done", "started_host": True}, "0 unexplained, 2 starts"),
    ("no detached spawns", None, "no request row"),
    ("no detached spawns", {_LEG_FIELD: "done", "script_leg_miss": "x:lost"}, "script_leg_miss=x:lost"),
])
def test_script_legs_exit_one_on_a_planted_fault(mod, monkeypatch, plugin, settings, tmp_path, capsys, engine, row, said):
    rc, out = _script_legs_run(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                               script_out=_envelope("no detached spawns"), engine_out=_envelope(engine), row=row)
    assert rc == 1, out
    assert said in out


def test_a_silent_script_case_needs_the_row_to_say_the_leg_ran(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _script_legs_run(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                               script_out="", engine_out="", row={}, expect="silent")
    assert rc == 1, out
    assert f"request row lacks {_LEG_FIELD}=done" in out


def test_another_legs_deny_passes_but_leaves_the_leg_without_an_answer(mod, monkeypatch, plugin, settings, tmp_path, capsys):
    rc, out = _script_legs_run(mod, monkeypatch, plugin, settings, tmp_path, capsys,
                               script_out=_envelope("mine"), engine_out=_envelope("[other] no"), row={})
    assert rc == 1
    assert "[1]: denied first by [other] no" in out
    assert "no deny, context, rewrite or README case its own script answered" in out


def test_the_split_readme_is_compared_without_its_temp_directory(mod, tmp_path):
    texts = []
    for name in ("a", "b"):
        docs = tmp_path / name / "docs"
        docs.mkdir(parents=True)
        (docs / "README.md").write_text(f"Re-run `x {docs}`", encoding="utf-8")
        texts.append(mod._readme(tmp_path / name))
    assert texts[0] == texts[1]


def test_a_script_leg_call_carries_a_uuid_session(mod, monkeypatch):
    import uuid

    seen = []
    monkeypatch.setattr(mod, "_run", lambda argv, body, cwd, env: (seen.append((body, env)), ("", ""))[1])
    mod._run_side(["x"], {"hook_event_name": "PreToolUse"}, "nati", {}, {}, session_env=mod._SESSION_VAR)
    body, env = seen[0]
    assert str(uuid.UUID(env[mod._SESSION_VAR])) == json.loads(body)["session_id"]


def test_a_leg_started_directly_counts_as_a_start_and_is_not_a_hosted_answer(mod):
    row = {_LEG_FIELD: "direct:not_started"}
    assert mod._not_started(_RUNAWAY, row) and mod._ran_direct(_RUNAWAY, row)
    deny = _envelope("no")
    deny = json.loads(deny) if isinstance(deny, str) else deny
    why, _ = mod.judge_script_leg(_RUNAWAY, {"payload": {"tool_input": {"command": "x"}}}, deny, deny, row)
    assert "direct:not_started" in why


def test_a_refusal_the_engine_makes_advice_is_looked_for_in_its_context(mod):
    from coordinator_core.hooks import plugin_script_legs as legs

    leg = "guard-python-syntax-on-write"
    case = {"payload": {"tool_input": {"file_path": "coordinator/x.py"}}, "expect": "deny"}
    script = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "x.py is unparseable, so it cannot land."}}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(legs, "run_script_leg", lambda *_a: script)
        engine = legs._python_syntax({"hook_event_name": "PreToolUse", "tool_name": "Write", **case["payload"]})
    row = {"script_leg_guard_python_syntax_on_write": "done"}
    assert mod.judge_script_leg(leg, case, script, engine, row) == (None, "deny")
    assert "context differs or is missing" in mod.judge_script_leg(leg, case, script, {}, row)[0]
    assert "refuses what is advice" in mod.judge_script_leg(leg, case, script, script, row)[0]


def test_a_dropped_rewrite_is_explained_and_doubled_caps_are_not(mod):
    case = {"payload": {"tool_input": {"command": "python x.py"}}}

    def rewrite(command):
        return {"hookSpecificOutput": {"updatedInput": {"command": command}}}

    row, script = {_LEG_FIELD: "done"}, rewrite("OMP_NUM_THREADS=8 python x.py")
    assert mod.judge_script_leg(_RUNAWAY, case, script, rewrite("nice OMP_NUM_THREADS=8 python x.py"), row) == (None, "rewrite")
    assert mod.judge_script_leg(_RUNAWAY, case, script, {}, row) == (None, "rewrite")
    doubled = rewrite("OMP_NUM_THREADS=8 OMP_NUM_THREADS=8 python x.py")
    assert "thread caps doubled" in mod.judge_script_leg(_RUNAWAY, case, script, doubled, row)[0]


def test_script_leg_cases_give_every_leg_an_answering_and_a_silent_case(mod):
    text = (_FIXTURES / "script_leg_cases.json").read_text(encoding="utf-8")
    rows = json.loads(text)
    mute = {r["leg"] for r in rows if r.get("never_answers")}
    assert mute == {"pretooluse-config-abs-path-guard"}
    cases = [r for r in rows if "never_answers" not in r]
    legs = mod._leg_names()
    assert {c["leg"] for c in cases} == set(legs)
    for leg in legs:
        mine = [c for c in cases if c["leg"] == leg]
        answers = any(c.get("mode") or c.get("expect") in ("deny", "context", "rewrite") for c in mine)
        assert answers is (leg not in mute), leg
        silent = [c for c in mine if c.get("expect") == "silent"]
        assert silent, leg
    assert "Users" not in text


def test_hosted_legs_are_listed_only_under_tree(mod, plugin):
    ledger = mod.load_ledger()
    hosted = "pretooluse-config-abs-path-guard.py"
    manifest = json.loads((plugin / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    manifest["PreToolUse"].append({"matcher": "Write", "script": hosted})
    (plugin / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert hosted not in mod.production_only_legs(plugin, "PreToolUse", "Write", ledger)
    assert hosted in mod.production_only_legs(plugin, "PreToolUse", "Write", ledger, tree=True)


def test_tree_records_a_diff_a_hosted_leg_could_cause(mod, monkeypatch, plugin, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "w.json").write_text(json.dumps({
        "hook_event_name": "PreToolUse", "tool_name": "Write",
        "tool_input": {"file_path": "docs/decisions/x.md", "content": "a"}}), encoding="utf-8")
    monkeypatch.setattr(mod, "CORPUS_DIR", corpus)
    monkeypatch.setattr(mod.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, stdout="" if "-c" in argv else _envelope("from the script"), stderr=""))
    rc = mod.main(["--corpus", "--tree"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "recorded: preuse-write-dispatch: no host under --tree" in out
