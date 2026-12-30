"""Behavior pins for the Klabauter host-guard client: open answer per host, bounded wall, no child, deny pass-through."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parents[1]
SCRIPT = BIN / "unimatrix-host-guard.py"
BUDGET = 0.5
CODEX_PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                            "tool_input": {"command": "ls"}, "session_id": "s1", "cwd": "/x"})
AGY_PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "run_command",
                          "tool_input": {"CommandLine": "ls"}, "session_id": "s1", "cwd": "/x"})


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_host_guard", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hg = load()
NEUTRAL = {"agy": {"decision": "allow"}, "codex": {}, "grok": {}}
GROK_PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "edit_file",
                           "tool_input": {"path": "a.py"}, "cwd": "/x"})
GROK_DENY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                    "permissionDecisionReason": "no"}}


@pytest.fixture(autouse=True)
def settings_home(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "warm-runtime"))
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    return home


@pytest.fixture(autouse=True)
def private_temp_root(tmp_path, monkeypatch):
    """The real shim and guards write managed state under gettempdir(); keep it inside tmp_path so the session Temp stays empty."""
    private = tmp_path / "private-temp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))


@pytest.fixture(autouse=True)
def classifier_never_abandoned(monkeypatch):
    """A real shim or classifier thread outliving its wall keeps running after teardown restores the session Temp and writes into it."""
    monkeypatch.setattr(hg, "CLASSIFY_WALL_SECS", 20.0)


def degrade_records(home):
    log = home / "host-hooks" / hg.DEGRADE_LOG_NAME
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def assert_open(host, answer, state="degraded"):
    """The host's open answer; an agy degrade is an allow, never the bare ask, and carries a non-empty reason."""
    expected = {"decision": "allow"} if host == "agy" and state == "degraded" else NEUTRAL[host]
    assert {k: v for k, v in answer.items() if k != "reason"} == expected
    if host == "agy" and state == "degraded":
        assert isinstance(answer.get("reason"), str) and answer["reason"]
    elif host != "agy":
        assert "reason" not in answer


def stub_shim(monkeypatch, answer=None, run=None):
    """Seam the shim import: guard() calls `run(host, stdin)` on its walled thread, no engine tree needed."""
    fn = run or (lambda host, text: answer)
    monkeypatch.setattr(hg, "_load_shim", lambda root: types.SimpleNamespace(run=fn))


@pytest.mark.parametrize("host", ["agy", "codex"])
def test_no_engine_root_is_open_degraded(host):
    for root in (None, "/no/such/dir"):
        answer, state = hg.guard(host, CODEX_PAYLOAD, root)
        assert state == "degraded"
        assert_open(host, answer)


def test_a_removed_engine_root_falls_through_to_the_registry(tmp_path, monkeypatch, settings_home):
    engine = tmp_path / "engine"
    engine.mkdir()
    (settings_home / "machine-local").mkdir(parents=True)
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f'"repos.agent_klabauter" = "{engine.as_posix()}"\n')
    seen = []
    monkeypatch.setattr(hg, "_load_shim", lambda root: seen.append(root) or types.SimpleNamespace(run=lambda h, t: {}))
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path / "removed"))
    hg.guard("codex", CODEX_PAYLOAD, None)
    assert seen == [str(engine), str(engine)]
    assert degrade_records(settings_home) == []


def test_an_unresolvable_engine_degrades_naming_the_registry_key(tmp_path, settings_home):
    answer, state = hg.guard("codex", CODEX_PAYLOAD, str(tmp_path / "removed"))
    assert state == "degraded"
    [record] = degrade_records(settings_home)
    assert record["cause"] == "no_engine_root" and "repos.agent_klabauter" in record["engine_root_error"]


@pytest.mark.parametrize("host", ["agy", "codex"])
def test_shim_load_failure_is_open_import_error(tmp_path, monkeypatch, settings_home, host):
    def boom(root):
        raise ImportError("no shim")

    monkeypatch.setattr(hg, "_load_shim", boom)
    answer, state = hg.guard(host, CODEX_PAYLOAD, str(tmp_path))
    assert state == "degraded"
    assert_open(host, answer)
    assert [r["cause"] for r in degrade_records(settings_home)] == ["import_error"]


@pytest.mark.parametrize("host", ["agy", "codex"])
def test_import_error_record_names_the_missing_module(tmp_path, monkeypatch, settings_home, host):
    def boom(root):
        raise ModuleNotFoundError("No module named 'gone_mod'", name="gone_mod")

    monkeypatch.setattr(hg, "_load_shim", boom)
    hg.guard(host, CODEX_PAYLOAD, str(tmp_path))
    rec = degrade_records(settings_home)[0]
    assert (rec["cause"], rec["exc_type"], rec["exc_module"]) == ("import_error", "ModuleNotFoundError", "gone_mod")


def test_run_error_record_names_the_exception_type(tmp_path, monkeypatch, settings_home):
    def boom(h, t):
        raise RuntimeError("boom")

    stub_shim(monkeypatch, run=boom)
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    rec = degrade_records(settings_home)[0]
    assert (rec["cause"], rec["exc_type"]) == ("run_error", "RuntimeError")
    assert "exc_module" not in rec


@pytest.mark.parametrize("host", ["agy", "codex"])
def test_shim_run_raising_is_open_degraded(tmp_path, monkeypatch, host):
    def boom(h, t):
        raise RuntimeError("boom")

    stub_shim(monkeypatch, run=boom)
    answer, state = hg.guard(host, CODEX_PAYLOAD, str(tmp_path))
    assert state == "degraded"
    assert_open(host, answer)


@pytest.mark.parametrize("host", ["agy", "codex"])
@pytest.mark.parametrize("stdin", ["", "not json", "[1, 2]", "{"])
def test_malformed_stdin_is_open(tmp_path, monkeypatch, host, stdin):
    stub_shim(monkeypatch, {"decision": "deny", "reason": "r"})
    answer, state = hg.guard(host, stdin, str(tmp_path))
    assert state == "degraded"
    assert_open(host, answer)


@pytest.mark.deliberate_wall_clock(reason="bounds how long a blocking shim holds the guard before the budget deadline answers open, a wait CPU time cannot see")
@pytest.mark.parametrize("host", ["agy", "codex"])
def test_blocking_shim_returns_open_within_budget_recording_timeout(tmp_path, monkeypatch, settings_home, host):
    release = threading.Event()
    stub_shim(monkeypatch, run=lambda h, t: release.wait(60))
    wall0, cpu0 = time.monotonic(), time.process_time()
    try:
        answer, state = hg.guard(host, CODEX_PAYLOAD, str(tmp_path), budget_secs=BUDGET)
    finally:
        release.set()
    assert time.monotonic() - wall0 < BUDGET + 0.5
    assert time.process_time() - cpu0 < 0.1
    assert state == "degraded"
    assert_open(host, answer)
    (rec,) = degrade_records(settings_home)
    assert rec["cause"] == "timeout" and rec["host"] == host and rec["budget_secs"] == BUDGET
    assert isinstance(rec["cpu_secs"], float) and rec["cpu_secs"] >= 0
    assert "child_cpu_secs" not in rec


def test_timeout_detail_carries_the_step_record_only_when_there_is_one():
    from coordinator_core.host_hooks import step_trace

    box = {"phase": "run", "marks": {}}
    assert "running" not in hg._timeout_detail(box, 0.0, 1.0)
    box.update(step_trace=step_trace, steps={"open": [("nag", 0.5)], "done": [("dial", 150.0)]})
    detail = hg._timeout_detail(box, 0.0, 1.0)
    assert (detail["running"], detail["running_ms"], detail["steps"]) == ("nag", 500.0, [["dial", 150.0]])


def test_agy_degrade_advisory_names_the_cause(tmp_path):
    answer, state = hg.guard("agy", CODEX_PAYLOAD, None)
    assert state == "degraded" and answer["decision"] == "allow"
    assert "DEGRADED (no_engine_root)" in answer["reason"]


def agy_command(command):
    return json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": command}},
                       "workspacePaths": ["/x"], "conversationId": "c1"})


@pytest.fixture
def engine_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))


def degrade_causes(monkeypatch, tmp_path):
    """One (label, call) per degrade branch of guard(); each call takes the agy stdin and returns (answer, state)."""
    def run_error(text):
        stub_shim(monkeypatch, run=lambda h, t: (_ for _ in ()).throw(RuntimeError("boom")))
        return hg.guard("agy", text, str(tmp_path))

    def invalid_answer(text):
        stub_shim(monkeypatch, "not a dict")
        return hg.guard("agy", text, str(tmp_path))

    def timeout(text):
        release = threading.Event()
        stub_shim(monkeypatch, run=lambda h, t: release.wait(60))
        try:
            return hg.guard("agy", text, str(tmp_path), budget_secs=0.05)
        finally:
            release.set()

    return [("no_engine_root", lambda text: hg.guard("agy", text, None)),
            ("run_error", run_error), ("invalid_answer", invalid_answer), ("timeout", timeout)]


IRREVERSIBLE = ["git clean -fd", "git reset --hard", "git push --force", "git push --force origin topic",
                "git -C sub clean -fdx", "git add . && git reset --hard HEAD~2"]


@pytest.mark.parametrize("command", IRREVERSIBLE)
def test_agy_degrade_denies_irreversible_command_naming_the_cause(tmp_path, monkeypatch, settings_home, engine_on_path, command):
    for cause, call in degrade_causes(monkeypatch, tmp_path):
        answer, state = call(agy_command(command))
        assert state == "degraded", cause
        assert answer["decision"] == "deny", (cause, answer)
        assert "(%s)" % cause in answer["reason"], (cause, answer)
    assert {r["cause"] for r in degrade_records(settings_home)} == {"no_engine_root", "run_error", "invalid_answer", "timeout"}
    assert {r["verdict"] for r in degrade_records(settings_home)} == {"deny"}


@pytest.mark.parametrize("command", ["git status", "git log -3", "git commit -m wip", "git push origin topic",
                                     "git clean -n", "ls", "echo git reset --hard"])
def test_agy_degrade_allows_other_commands_with_a_loud_advisory_and_telemetry(tmp_path, monkeypatch, settings_home, engine_on_path, command):
    for cause, call in degrade_causes(monkeypatch, tmp_path):
        answer, state = call(agy_command(command))
        assert state == "degraded", cause
        assert answer["decision"] == "allow", (cause, answer)
        assert "DEGRADED (%s)" % cause in answer["reason"] and "proceeding open" in answer["reason"], (cause, answer)
    records = degrade_records(settings_home)
    assert len(records) == 4 and {r["verdict"] for r in records} == {"allow"}
    assert all("unchecked" not in r for r in records)


@pytest.mark.parametrize("command", IRREVERSIBLE + ["git status", "ls"])
def test_agy_degrade_never_answers_a_bare_ask(tmp_path, monkeypatch, engine_on_path, command):
    for _cause, call in degrade_causes(monkeypatch, tmp_path):
        answer, _state = call(agy_command(command))
        assert answer["decision"] in ("allow", "deny") and answer.get("reason")
    for text in ("", "not json", "[1]", agy_command("")):
        answer, _state = hg.guard("agy", text, None)
        assert answer["decision"] in ("allow", "deny") and answer.get("reason")


def test_agy_degrade_classification_spawns_nothing(tmp_path, monkeypatch, engine_on_path):
    def no_spawn(*a, **k):
        raise AssertionError("the degrade classification spawned a child process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    for command in IRREVERSIBLE + ["git status"]:
        answer, _ = hg.guard("agy", agy_command(command), None)
        assert answer["decision"] in ("allow", "deny")


def test_agy_degrade_with_an_unloadable_classifier_allows_and_says_so(tmp_path, monkeypatch, settings_home):
    def boom(root):
        raise ImportError("no backstop")

    monkeypatch.setattr(hg, "_load_backstop", boom)
    answer, state = hg.guard("agy", agy_command("git clean -fd"), None)
    assert state == "degraded" and answer["decision"] == "allow"
    assert "irreversible-class check also unavailable (classifier_unavailable)" in answer["reason"]
    (rec,) = degrade_records(settings_home)
    assert rec["verdict"] == "allow" and rec["unchecked"] == "classifier_unavailable"


def test_agy_degrade_with_a_classifier_timeout_allows_with_the_warning_naming_it(monkeypatch, settings_home):
    release = threading.Event()
    monkeypatch.setattr(hg, "_load_backstop", lambda root: release.wait(60))
    monkeypatch.setattr(hg, "CLASSIFY_WALL_SECS", 0.05)
    try:
        answer, state = hg.guard("agy", agy_command("git clean -fd"), None)
    finally:
        release.set()
    assert state == "degraded" and answer["decision"] == "allow"
    assert answer["reason"] == ("WARNING: Klabauter guard DEGRADED (no_engine_root); irreversible-class check also "
                                "unavailable (classifier_timeout); proceeding open")
    (rec,) = degrade_records(settings_home)
    assert rec["verdict"] == "allow" and rec["unchecked"] == "classifier_timeout"


def test_guard_hot_path_spawns_no_python_child_and_a_cold_engine_answers_open(monkeypatch, settings_home):
    """Real shim from the real repo root, warm dial forced to a miss, Popen armed to raise."""
    monkeypatch.syspath_prepend(str(REPO))
    from coordinator_core.warm import client

    spawns = []

    def no_spawn(*a, **k):
        spawns.append(a)
        raise AssertionError("the guard hot path spawned a child process")

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    for host, payload in (("codex", CODEX_PAYLOAD), ("agy", AGY_PAYLOAD)):
        answer, state = hg.guard(host, payload, str(REPO), budget_secs=20.0)
        assert state in ("neutral-unknown", "degraded"), (host, answer, state)
        assert_open(host, answer, state)
        assert state != "engine"
    assert spawns == []


def test_cold_engine_force_push_to_main_is_denied_and_status_is_not(monkeypatch, settings_home):
    """Real codex and agy payload shapes, warm dial forced to a miss: the backstop answers the deny."""
    monkeypatch.syspath_prepend(str(REPO))
    from coordinator_core.warm import client

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    codex = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s1", "cwd": "/x",
             "tool_input": {"command": "git push --force origin main"}}
    agy = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}},
           "workspacePaths": ["/x"], "conversationId": "c1"}
    answer, state = hg.guard("codex", json.dumps(codex), str(REPO), budget_secs=5.0)
    assert state == "engine" and hg._is_codex_deny(answer), (answer, state)
    answer, state = hg.guard("agy", json.dumps(agy), str(REPO), budget_secs=5.0)
    assert state == "engine" and answer["decision"] == "deny" and answer["reason"], (answer, state)
    codex["tool_input"]["command"] = "git status"
    agy["toolCall"]["args"]["CommandLine"] = "git status"
    answer, state = hg.guard("codex", json.dumps(codex), str(REPO), budget_secs=5.0)
    assert answer == {} and state == "neutral-unknown"
    answer, state = hg.guard("agy", json.dumps(agy), str(REPO), budget_secs=5.0)
    assert answer["decision"] != "deny" and state != "engine"


def test_guard_module_carries_no_subprocess_use():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "subprocess" not in text and "sys.executable" not in text


@pytest.mark.parametrize("host", ["agy", "codex"])
@pytest.mark.parametrize("answer", [
    None,
    "",
    "not a dict",
    [1],
    {"unknown": True},
])
def test_bad_shim_answer_is_open_degraded(tmp_path, monkeypatch, settings_home, host, answer):
    stub_shim(monkeypatch, answer)
    got, state = hg.guard(host, CODEX_PAYLOAD, str(tmp_path))
    assert state == "degraded"
    assert_open(host, got)
    assert degrade_records(settings_home)[-1]["cause"] == "invalid_answer"


def test_agy_answer_without_decision_is_degraded(tmp_path, monkeypatch):
    stub_shim(monkeypatch, {})
    answer, state = hg.guard("agy", AGY_PAYLOAD, str(tmp_path))
    assert state == "degraded"
    assert_open("agy", answer)


def test_codex_bare_empty_object_is_neutral_unknown_never_engine(tmp_path, monkeypatch):
    stub_shim(monkeypatch, {})
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == ({}, "neutral-unknown")


GOOD_INNER = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "no"}


@pytest.mark.parametrize("bad", [
    {"decision": "deny"},
    {"continue": False},
    {"decision": "deny", "reason": "r"},
    {"hookSpecificOutput": {**GOOD_INNER, "hookEventName": "PostToolUse"}},
    {"hookSpecificOutput": {**GOOD_INNER, "permissionDecision": "allow"}},
    {"hookSpecificOutput": {**GOOD_INNER, "permissionDecision": "ask"}},
    {"hookSpecificOutput": {**GOOD_INNER, "permissionDecisionReason": 7}},
    {"hookSpecificOutput": {**GOOD_INNER, "extra": 1}},
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}},
    {"hookSpecificOutput": "deny"},
    {"hookSpecificOutput": GOOD_INNER, "continue": False},
    {"hookSpecificOutput": GOOD_INNER, "decision": "deny"},
    {"unknown": True},
])
def test_malformed_codex_output_is_open_degraded(tmp_path, monkeypatch, bad):
    stub_shim(monkeypatch, bad)
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == ({}, "degraded")


CODEX_ADVISORY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "XS budget spent"}}
CODEX_ADVISORY_ALLOW = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                                "additionalContext": "XS budget spent"}}


@pytest.mark.parametrize("advisory", [CODEX_ADVISORY, CODEX_ADVISORY_ALLOW])
def test_codex_advisory_reaches_output_intact_as_neutral_unknown(tmp_path, monkeypatch, advisory):
    assert hg._valid_answer("codex", advisory) is True
    stub_shim(monkeypatch, advisory)
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == (advisory, "neutral-unknown")


@pytest.mark.parametrize("bad", [
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ""}},
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": 3}},
    {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "x"}},
    {"hookSpecificOutput": {**CODEX_ADVISORY_ALLOW["hookSpecificOutput"], "permissionDecision": "deny"}},
    {"hookSpecificOutput": {**CODEX_ADVISORY_ALLOW["hookSpecificOutput"], "permissionDecisionReason": "r"}},
    {"hookSpecificOutput": {**CODEX_ADVISORY["hookSpecificOutput"], "extra": 1}},
    {**CODEX_ADVISORY, "continue": False},
])
def test_codex_malformed_advisory_degrades(bad):
    assert hg._valid_answer("codex", bad) is False


def test_stub_deny_passes_through_untouched(tmp_path, monkeypatch):
    deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "no"}}
    stub_shim(monkeypatch, deny)
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == (deny, "engine")
    agy_deny = {"decision": "deny", "reason": "no"}
    stub_shim(monkeypatch, agy_deny)
    assert hg.guard("agy", AGY_PAYLOAD, str(tmp_path)) == (agy_deny, "engine")


def _real_engine_root():
    """An engine root holding the Codex adapter, or None when this box has none."""
    adapter = Path("coordinator_core") / "host_hooks" / "codex_adapter.py"
    if (REPO / adapter).is_file():
        return str(REPO)
    scripts = BIN.parent / "hooks" / "scripts"
    if not (scripts / "_engine_root.py").is_file():
        return None
    sys.path.insert(0, str(scripts))
    import _engine_root
    root, _kind, _prov = _engine_root.resolve_agent_klabauter_root_with_provenance()
    return str(root) if root and (Path(root) / adapter).is_file() else None


def test_real_codex_adapter_renders_nested_deny(tmp_path):
    root = _real_engine_root()
    if root is None:
        pytest.skip("engine root unresolvable: published agent-klabauter not found")
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s",
                          "cwd": str(tmp_path), "tool_input": {"command": "git push --force origin main"}})
    answer, state = hg.guard("codex", payload, root, budget_secs=5.0)
    assert state == "engine" and "hookSpecificOutput" in answer, (answer, state)
    out = answer["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    assert "decision" not in answer


@pytest.mark.parametrize("decision", ["allow", "ask", "force_ask"])
def test_agy_engine_non_deny_answers_allow_never_a_bare_ask(tmp_path, monkeypatch, decision):
    stub_shim(monkeypatch, {"decision": decision})
    answer, state = hg.guard("agy", AGY_PAYLOAD, str(tmp_path))
    assert state != "engine"
    if decision == "force_ask":
        assert state == "degraded" and answer["decision"] == "allow" and answer["reason"]
    else:
        assert answer == {"decision": "allow"} and state == hg.NEUTRAL_UNKNOWN


@pytest.mark.parametrize("decision", ["allow", "ask"])
def test_agy_engine_non_deny_keeps_the_advisory_reason_as_allow(tmp_path, monkeypatch, decision):
    stub_shim(monkeypatch, {"decision": decision, "reason": "advisory text"})
    answer, state = hg.guard("agy", AGY_PAYLOAD, str(tmp_path))
    assert answer == {"decision": "allow", "reason": "advisory text"} and state == hg.NEUTRAL_UNKNOWN


def test_agy_engine_deny_passes_through_unchanged_as_engine(tmp_path, monkeypatch):
    deny = {"decision": "deny", "reason": "irreversible"}
    stub_shim(monkeypatch, dict(deny))
    answer, state = hg.guard("agy", AGY_PAYLOAD, str(tmp_path))
    assert answer == deny and state == "engine"


def test_agy_advisory_is_stashed_for_preinvocation_while_the_guard_answer_is_an_allow_with_the_reason(tmp_path, monkeypatch):
    # PreToolUse takes no `injectSteps`: delivery is the stash the adapter writes, drained by the
    # PreInvocation hook; the guard answer is an allow carrying the advisory reason.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(REPO))
    from coordinator_core.host_hooks.agy_adapter import AgyAdapter, advisory_dir
    rendered = AgyAdapter().render(
        AgyAdapter().adapt_event({"conversationId": "conv-1",
                                  "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
        {"decision": "allow", "additionalContext": "advisory nag"})
    assert rendered == {"decision": "allow", "reason": "advisory nag"} and "injectSteps" not in rendered
    assert [p.read_text(encoding="utf-8") for p in (advisory_dir() / "conv-1").glob("*.txt")] == ["advisory nag"]
    stub_shim(monkeypatch, rendered)
    answer, state = hg.guard("agy", AGY_PAYLOAD, str(tmp_path))
    assert answer == {"decision": "allow", "reason": "advisory nag"} and state == hg.NEUTRAL_UNKNOWN


def test_other_degrade_causes_are_distinguishable(tmp_path, monkeypatch, settings_home):
    hg.guard("codex", CODEX_PAYLOAD, None)
    stub_shim(monkeypatch, {})
    hg.guard("codex", "not json", str(tmp_path))
    stub_shim(monkeypatch, [1])
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    monkeypatch.setattr(hg, "_load_shim", lambda root: (_ for _ in ()).throw(ImportError("x")))
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    assert [r["cause"] for r in degrade_records(settings_home)] == [
        "no_engine_root", "bad_stdin", "invalid_answer", "import_error"]


def test_engine_answer_and_neutral_unknown_record_nothing(tmp_path, monkeypatch, settings_home):
    stub_shim(monkeypatch, {})
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    assert degrade_records(settings_home) == []


def test_unwritable_record_never_fails_the_guard(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(blocker))
    assert hg.guard("codex", CODEX_PAYLOAD, None) == ({}, "degraded")


def test_default_budget_is_half_a_second():
    assert hg.DEFAULT_BUDGET_SECS == 0.5


def test_grok_neutral_is_the_no_change_answer_and_agrees_with_contract(monkeypatch):
    assert hg._neutral("grok") == {}
    monkeypatch.syspath_prepend(str(REPO))
    from coordinator_core.host_hooks import contract
    assert "grok" in contract.HOSTS
    expected = {k: v for k, v in contract.neutral_fallback("grok").items() if k != "reason"}
    assert hg.NEUTRAL["grok"] == expected


@pytest.mark.parametrize("answer", [
    {}, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}},
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                            "permissionDecisionReason": "r"}}, GROK_DENY])
def test_grok_valid_answer_shapes(answer):
    assert hg._valid_answer("grok", answer) is True


@pytest.mark.parametrize("answer", [
    {"decision": "deny"}, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "block"}},
    {"hookSpecificOutput": {"hookEventName": "Stop", "permissionDecision": "deny"}},
    {"hookSpecificOutput": {"permissionDecision": "deny"}}, {"x": 1}, []])
def test_grok_invalid_answer_shapes(answer):
    assert hg._valid_answer("grok", answer) is False


@pytest.mark.parametrize("answer", [
    {},
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}])
def test_grok_neutral_or_allow_is_neutral_unknown_never_engine(tmp_path, monkeypatch, answer):
    stub_shim(monkeypatch, answer)
    _, state = hg.guard("grok", GROK_PAYLOAD, str(tmp_path))
    assert state == hg.NEUTRAL_UNKNOWN and state != "engine"


GROK_ALLOW_ADVISORY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                               "additionalContext": "advisory text"}}


def test_grok_allow_with_additional_context_is_valid_and_reaches_output_intact(tmp_path, monkeypatch):
    assert hg._valid_answer("grok", GROK_ALLOW_ADVISORY) is True
    stub_shim(monkeypatch, GROK_ALLOW_ADVISORY)
    answer, state = hg.guard("grok", GROK_PAYLOAD, str(tmp_path))
    assert answer == GROK_ALLOW_ADVISORY and state == hg.NEUTRAL_UNKNOWN


def test_grok_non_string_additional_context_is_invalid():
    bad = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                  "additionalContext": 3}}
    assert hg._valid_answer("grok", bad) is False


def test_grok_deny_passes_through_as_engine(tmp_path, monkeypatch):
    stub_shim(monkeypatch, GROK_DENY)
    assert hg.guard("grok", GROK_PAYLOAD, str(tmp_path)) == (GROK_DENY, "engine")


def test_grok_invalid_engine_answer_degrades_to_neutral(tmp_path, monkeypatch):
    stub_shim(monkeypatch, {"decision": "deny"})
    assert hg.guard("grok", GROK_PAYLOAD, str(tmp_path)) == ({}, "degraded")


MISTRAL_DENY = {"decision": "deny", "reason": "no"}
MISTRAL_ALLOW = {"decision": "allow", "reason": "advisory text"}


def test_muse_and_mistral_neutral_agree_with_contract(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))
    from coordinator_core.host_hooks import contract
    for host in ("muse", "mistral"):
        assert hg._neutral(host) == {} == contract.neutral_fallback(host)
        assert host in contract.HOSTS


@pytest.mark.parametrize("answer", [{}, GROK_DENY, GROK_ALLOW_ADVISORY])
def test_muse_valid_answer_shapes(answer):
    assert hg._valid_answer("muse", answer) is True


@pytest.mark.parametrize("answer", [MISTRAL_DENY, MISTRAL_ALLOW, {}])
def test_mistral_valid_answer_shapes(answer):
    assert hg._valid_answer("mistral", answer) is True


@pytest.mark.parametrize("answer", [{"decision": "ask"}, {"x": 1}, GROK_DENY, []])
def test_mistral_invalid_answer_shapes(answer):
    assert hg._valid_answer("mistral", answer) is False


@pytest.mark.parametrize("host,answer", [("muse", GROK_ALLOW_ADVISORY), ("muse", {}),
                                         ("mistral", MISTRAL_ALLOW), ("mistral", {})])
def test_muse_and_mistral_advisory_or_neutral_is_neutral_unknown_and_kept_intact(tmp_path, monkeypatch, host, answer):
    stub_shim(monkeypatch, answer)
    assert hg.guard(host, GROK_PAYLOAD, str(tmp_path)) == (answer, hg.NEUTRAL_UNKNOWN)


@pytest.mark.parametrize("host,deny", [("muse", GROK_DENY), ("mistral", MISTRAL_DENY)])
def test_muse_and_mistral_deny_passes_through_as_engine(tmp_path, monkeypatch, host, deny):
    stub_shim(monkeypatch, deny)
    assert hg.guard(host, GROK_PAYLOAD, str(tmp_path)) == (deny, "engine")


@pytest.mark.parametrize("host", ["muse", "mistral"])
def test_muse_and_mistral_invalid_engine_answer_degrades_to_neutral(tmp_path, monkeypatch, host):
    stub_shim(monkeypatch, {"decision": "ask"})
    assert hg.guard(host, GROK_PAYLOAD, str(tmp_path)) == ({}, "degraded")


def _main_with(monkeypatch, tmp_path, host="grok"):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(GROK_PAYLOAD))
    return hg.main(["--host", host, "--engine-root", str(tmp_path)])


def test_main_writes_the_engine_answer(tmp_path, monkeypatch, capsys):
    stub_shim(monkeypatch, GROK_ALLOW_ADVISORY)
    assert _main_with(monkeypatch, tmp_path) == 0
    assert json.loads(capsys.readouterr().out) == GROK_ALLOW_ADVISORY


def test_main_answers_neutral_after_a_timeout(tmp_path, monkeypatch, capsys):
    release = threading.Event()
    monkeypatch.setattr(hg, "_load_shim", lambda root: types.SimpleNamespace(
        run=lambda h, t: release.wait(30) or GROK_ALLOW_ADVISORY))
    monkeypatch.setattr(hg.guard, "__defaults__", (0.1,))
    try:
        _main_with(monkeypatch, tmp_path)
    finally:
        release.set()
    assert json.loads(capsys.readouterr().out) == {}


def test_main_answers_neutral_for_an_invalid_engine_answer(tmp_path, monkeypatch, capsys):
    stub_shim(monkeypatch, {"not": "a decision"})
    _main_with(monkeypatch, tmp_path)
    assert json.loads(capsys.readouterr().out) == {}


COLD_CHILD = (
    "import importlib.util, json, sys, time\n"
    "spec = importlib.util.spec_from_file_location('hg_cold', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "answer, state = mod.guard('grok', sys.argv[3], sys.argv[2])\n"
    "print(json.dumps({'answer': answer, 'state': state, 'process_secs': time.process_time()}))\n"
)


def _cold_payload(host, tool, args, cwd):
    if host == "agy":
        return json.dumps({"conversationId": "c1", "toolCall": {"name": tool, "args": args}})
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args,
                       "session_id": "s1", "cwd": cwd})


@pytest.mark.parametrize("host", ["codex", "agy"])
def test_cold_shell_command_runs_the_chain_and_writes_no_guard_degrade_row(host, tmp_path, engine_route):
    """A shell command reaches the in-process chain and is allowed: state neutral-unknown, no guard degrade row,
    and agy's answer is not the fail-open reason. A tool the chain does not cover (view_file) answers the fail-open reason."""
    engine_route("0")
    shell = ("run_command", {"CommandLine": "ls"}) if host == "agy" else ("Bash", {"command": "ls"})
    answer, state = hg.guard(host, _cold_payload(host, *shell, str(tmp_path)), str(REPO))
    assert state == "neutral-unknown"
    assert not hg.degrade_log_path().exists()
    assert "guard did not run" not in json.dumps(answer)
    if host == "agy":
        unchained, _ = hg.guard(host, _cold_payload(host, "view_file", {"AbsolutePath": str(tmp_path)}, str(tmp_path)),
                                str(REPO))
        assert "guard did not run" in unchained["reason"]


def allow_rows(home):
    log = home / "host-hooks" / hg.ALLOW_LOG_NAME
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


_WRITER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("hg", sys.argv[1])
hg = importlib.util.module_from_spec(spec); spec.loader.exec_module(hg)
tag, count = sys.argv[2], int(sys.argv[3])
pad = "x" * 24000
for n in range(count):
    hg._record_degrade("codex", f"{tag}-{n}", 0.5, 0.0, detail={"pad": pad})
    hg._record_allow("codex", {"route": "warm", "guards_evaluated": [f"{tag}-{n}"], "verdicts": []})
"""


def test_concurrent_hook_processes_append_whole_parseable_records(settings_home):
    writers, per = 8, 40
    env = {**__import__("os").environ, "COORDINATOR_SETTINGS_HOME": str(settings_home)}
    procs = [subprocess.Popen([sys.executable, "-c", _WRITER, str(SCRIPT), f"w{w}", str(per)], env=env)
             for w in range(writers)]
    assert [p.wait(timeout=120) for p in procs] == [0] * writers
    submitted = sorted(f"w{w}-{n}" for w in range(writers) for n in range(per))
    degrade = (settings_home / "host-hooks" / hg.DEGRADE_LOG_NAME).read_text().splitlines()
    allow = (settings_home / "host-hooks" / hg.ALLOW_LOG_NAME).read_text().splitlines()
    assert sorted(json.loads(line)["cause"] for line in degrade) == submitted
    assert sorted(json.loads(line)["guards_evaluated"][0] for line in allow) == submitted


def test_append_record_writes_one_newline_terminated_line_and_never_raises_through_the_recorders(tmp_path, settings_home):
    target = tmp_path / "log.jsonl"
    hg._append_record(target, {"a": 1})
    hg._append_record(target, {"a": 2})
    assert target.read_bytes() == b'{"a": 1}\n{"a": 2}\n'
    (settings_home / "host-hooks").mkdir(parents=True)
    (settings_home / "host-hooks" / hg.DEGRADE_LOG_NAME).mkdir()
    hg._record_degrade("codex", "x", 0.5, 0.0)


def test_append_record_finishes_a_record_the_kernel_wrote_short(tmp_path, monkeypatch):
    real = hg.os.write
    monkeypatch.setattr(hg.os, "write", lambda fd, data: real(fd, bytes(data)[:5]))
    target = tmp_path / "log.jsonl"
    hg._append_record(target, {"a": "x" * 40})
    assert json.loads(target.read_bytes()) == {"a": "x" * 40} and target.read_bytes().endswith(b"\n")


def stub_shim_with_evaluation(monkeypatch, answer, evaluation):
    monkeypatch.setattr(hg, "_load_shim", lambda root: types.SimpleNamespace(
        run=lambda host, text: answer, take_evaluation=lambda: evaluation))


def test_codex_allow_log_retains_one_previous_generation(settings_home, monkeypatch):
    monkeypatch.setattr(hg, "ALLOW_LOG_MAX_BYTES", 1)
    path = settings_home / "host-hooks" / hg.ALLOW_LOG_NAME
    for guard in ("first", "second", "third"):
        hg._record_allow("codex", {"route": "warm", "guards_evaluated": [guard]})
    assert json.loads(path.read_text())["guards_evaluated"] == ["third"]
    assert json.loads(path.with_suffix(".jsonl.1").read_text())["guards_evaluated"] == ["second"]


_ALLOW_LOCK_HOLDER = """
import sys
from pathlib import Path
from coordinator_core.locked_write import held_lock
p = Path(sys.argv[1])
with held_lock(p, lock_dir=p.parent, timeout=5, holder_label="test-holder"):
    print("held", flush=True)
    sys.stdin.readline()
"""


def test_a_contended_allow_log_rotation_lock_still_appends_the_row(settings_home, monkeypatch):
    monkeypatch.setattr(hg, "ALLOW_LOG_MAX_BYTES", 1)
    path = settings_home / "host-hooks" / hg.ALLOW_LOG_NAME
    engine_root = _real_engine_root() or (str(REPO) if (REPO / "coordinator_core").is_dir() else None)
    if engine_root is None:
        pytest.skip("engine root unresolvable: the lock holder needs coordinator_core.locked_write")
    monkeypatch.syspath_prepend(engine_root)
    child_env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [engine_root, os.environ.get("PYTHONPATH")]))}
    hg._record_allow("codex", {"route": "warm", "guards_evaluated": ["first"]})
    holder = subprocess.Popen([sys.executable, "-c", _ALLOW_LOCK_HOLDER, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=child_env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert holder.stdout.readline().strip() == "held"
        hg._record_allow("codex", {"route": "warm", "guards_evaluated": ["second"]})
    finally:
        holder.stdin.write("\n")
        holder.stdin.close()
        holder.wait(timeout=30)
    assert [json.loads(line)["guards_evaluated"] for line in path.read_text().splitlines()] == [["first"], ["second"]]
    assert not path.with_suffix(".jsonl.1").exists()
    hg._record_allow("codex", {"route": "warm", "guards_evaluated": ["third"]})
    assert json.loads(path.read_text())["guards_evaluated"] == ["third"]
    assert json.loads(path.with_suffix(".jsonl.1").read_text().splitlines()[-1])["guards_evaluated"] == ["second"]


@pytest.mark.parametrize("answer", [{}, CODEX_ADVISORY])
def test_codex_allow_appends_one_evaluated_allow_row(tmp_path, monkeypatch, settings_home, answer):
    stub_shim_with_evaluation(monkeypatch, answer, {"route": "warm", "guards_evaluated": []})
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == (answer, "neutral-unknown")
    (row,) = allow_rows(settings_home)
    assert row["kind"] == "evaluated-allow" and row["host"] == "codex" and row["ts"] > 0
    assert row["route"] == "warm" and row["guards_evaluated"] == []
    assert degrade_records(settings_home) == []


def test_codex_cold_allow_row_names_guards(tmp_path, monkeypatch, settings_home):
    stub_shim_with_evaluation(monkeypatch, {}, {"route": "cold", "guards_evaluated": ["backstop"]})
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    assert allow_rows(settings_home)[0]["route"] == "cold"
    assert allow_rows(settings_home)[0]["guards_evaluated"] == ["backstop"]


def test_codex_allow_from_engine_without_take_evaluation_is_unreported(tmp_path, monkeypatch, settings_home):
    stub_shim(monkeypatch, {})
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    (row,) = allow_rows(settings_home)
    assert row["route"] == "unreported" and row["guards_evaluated"] == []


def test_codex_deny_appends_an_evaluated_deny_row_and_degrade_appends_none(tmp_path, monkeypatch, settings_home):
    deny = {"hookSpecificOutput": {**GOOD_INNER}}
    evaluation = {"route": "cold", "guards_evaluated": ["backstop", "destructive-rm"],
                  "verdicts": [{"guard": "backstop", "verdict": "allow"}, {"guard": "destructive-rm", "verdict": "deny"}],
                  "chain": "full", "backstop_class": True}
    stub_shim_with_evaluation(monkeypatch, deny, evaluation)
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))[1] == "engine"
    (row,) = allow_rows(settings_home)
    assert row["kind"] == "evaluated-deny" and row["verdict"] == "deny" and row["route"] == "cold"
    assert row["verdicts"] == evaluation["verdicts"] and row["chain"] == "full" and row["backstop_class"] is True
    stub_shim_with_evaluation(monkeypatch, {"bogus": 1}, evaluation)
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))[1] == "degraded"
    assert len(allow_rows(settings_home)) == 1


def test_codex_allow_and_advisory_rows_carry_verdict_and_chain(tmp_path, monkeypatch, settings_home):
    evaluation = {"route": "cold", "guards_evaluated": ["backstop", "guard-disk-fill"],
                  "verdicts": [{"guard": "backstop", "verdict": "allow"}, {"guard": "guard-disk-fill", "verdict": "allow"}],
                  "chain": "full"}
    stub_shim_with_evaluation(monkeypatch, {}, evaluation)
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    stub_shim_with_evaluation(monkeypatch, CODEX_ADVISORY, evaluation)
    hg.guard("codex", CODEX_PAYLOAD, str(tmp_path))
    allow, advisory = allow_rows(settings_home)
    assert (allow["kind"], allow["verdict"]) == ("evaluated-allow", "allow")
    assert (advisory["kind"], advisory["verdict"]) == ("evaluated-allow", "advisory")
    assert allow["verdicts"] == evaluation["verdicts"] and allow["chain"] == "full"


def test_allow_row_write_failure_never_alters_the_answer(tmp_path, monkeypatch, settings_home):
    stub_shim_with_evaluation(monkeypatch, {}, {"route": "cold", "guards_evaluated": ["backstop"]})
    (settings_home / "host-hooks").mkdir(parents=True)
    (settings_home / "host-hooks" / hg.ALLOW_LOG_NAME).mkdir()
    assert hg.guard("codex", CODEX_PAYLOAD, str(tmp_path)) == ({}, "neutral-unknown")


BRANCH_GUARD = "block-noncanonical-branch-creation"
DAY_BRANCH = "tester/box/2026-11-22"


@pytest.fixture
def engine_route(monkeypatch):
    """Set COORDINATOR_WARM and the shim's dial to match: "1" answers the engine's allow, "0" is no engine."""
    from coordinator_core.host_hooks import shim

    def choose(warm):
        monkeypatch.setenv("COORDINATOR_WARM", warm)
        monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}} if warm == "1" else None)

    return choose


@pytest.mark.parametrize("warm,route", [("1", "warm"), ("0", "cold")])
@pytest.mark.parametrize("command", ["git checkout -b %s" % DAY_BRANCH, "git switch -c %s" % DAY_BRANCH])
def test_codex_day_branch_create_is_an_evaluated_allow_on_either_route(
        tmp_path, settings_home, engine_route, warm, route, command):
    engine_route(warm)
    answer, state = hg.guard("codex", _cold_payload("codex", "Bash", {"command": command}, str(tmp_path)), str(REPO))
    assert (answer, state) == ({}, "evaluated-allow")
    (row,) = allow_rows(settings_home)
    assert row["kind"] == "evaluated-allow" and row["route"] == route
    assert BRANCH_GUARD in row["guards_evaluated"] and len(row["guards_evaluated"]) >= 2
    assert row["chain"] == "full"
    assert degrade_records(settings_home) == []


@pytest.mark.parametrize("warm,route", [("1", "warm"), ("0", "cold")])
@pytest.mark.parametrize("command", ["git checkout -b probe/x", "git switch -c probe/x", "git branch probe/x"])
def test_codex_topic_branch_create_is_not_denied_and_names_the_guard(
        tmp_path, settings_home, engine_route, warm, route, command):
    engine_route(warm)
    answer, state = hg.guard("codex", _cold_payload("codex", "Bash", {"command": command}, str(tmp_path)), str(REPO))
    assert answer == {} and state != "engine"
    (row,) = allow_rows(settings_home)
    assert row["route"] == route and BRANCH_GUARD in row["guards_evaluated"]


def test_a_non_branch_command_stays_neutral_unknown(tmp_path, settings_home, engine_route):
    engine_route("0")
    answer, state = hg.guard("codex", _cold_payload("codex", "Bash", {"command": "git status"}, str(tmp_path)), str(REPO))
    assert (answer, state) == ({}, "neutral-unknown")
    evaluated = allow_rows(settings_home)[0]["guards_evaluated"]
    assert evaluated[0] == "backstop" and BRANCH_GUARD not in evaluated


def test_evaluated_allow_guards_are_the_cold_chain_advisory_guards():
    from coordinator_core.host_hooks import cold_chain

    assert hg.EVALUATED_ALLOW_GUARDS == frozenset(cold_chain.ADVISORY_SHELL_GUARDS)


def test_evaluated_allow_state_needs_a_valid_evaluation_naming_the_guard():
    names = hg._names_evaluated_guard
    assert names({"route": "cold", "guards_evaluated": ["backstop", BRANCH_GUARD]})
    assert not names({"route": "cold", "guards_evaluated": ["backstop"]})
    assert not names({"route": "unreported", "guards_evaluated": [BRANCH_GUARD]})
    assert not names(None) and not names({"route": "warm"})


def test_unreachable_engine_codex_ls_records_a_cold_evaluated_allow(tmp_path, settings_home, engine_route):
    """Real shim, no warm engine: the production path records route cold naming the backstop only."""
    engine_route("0")
    answer, state = hg.guard("codex", _cold_payload("codex", "Bash", {"command": "ls"}, str(tmp_path)), str(REPO))
    assert (answer, state) == ({}, "neutral-unknown")
    (row,) = allow_rows(settings_home)
    assert row["route"] == "cold" and row["guards_evaluated"] == ["backstop"]


_HOST_TOOLS = {"agy": "run_command", "codex": "exec_command", "grok": "run_terminal_command",
               "muse": "bash", "mistral": "file_system.bash"}


def _question(host, command, root):
    if host == "agy":
        return json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": command}},
                           "workspacePaths": [str(root)], "conversationId": "c1"})
    return json.dumps({"hook_event_name": "pre_tool" if host == "mistral" else "PreToolUse",
                       "tool_name": _HOST_TOOLS[host], "cwd": str(root), "session_id": "c1",
                       "tool_input": {"cmd" if host == "codex" else "command": command}})


def _denial(answer):
    inner = answer.get("hookSpecificOutput") or answer
    decision = inner.get("permissionDecision", inner.get("decision"))
    if decision == "deny":
        return inner.get("permissionDecisionReason") or inner["reason"]
    return ""


def _unavailable(*_args):
    raise ImportError("unavailable in this request")


@pytest.fixture
def repository(tmp_path, monkeypatch, engine_on_path, request):
    request.node.add_report_section("setup", "repository fixture",
                                    "Delete controls need a non-disposable path. The guard exempts temp and scratch.")
    from coordinator_core.bash_guards import block_push_pr_non_owned_remote
    from coordinator_core.testing.home_sandbox import sandbox_home

    sandbox_home(monkeypatch, tmp_path / "home")

    monkeypatch.setattr(block_push_pr_non_owned_remote, "_configured_prefixes", lambda: ["github.com/stranger/"])
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/topic\n")
    (root / "victim").mkdir()
    (root / "victim" / "untracked").write_text("fixture")
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("host", _HOST_TOOLS)
@pytest.mark.parametrize("worker", [False, True])
def test_split_git_words_keep_the_same_cold_answer_per_caller(host, worker, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    adapter = type(shim._adapter(host))
    original = adapter.engine_event

    def normalized(self, question):
        payload = original(self, question)
        if worker:
            payload = {**payload, "agent_id": "worker"}
        return payload

    monkeypatch.setattr(adapter, "engine_event", normalized)
    for plain, split, denied in (
        ("git push -f origin main", r"git pu\sh -f origin ma\in", True),
        ("git branch -D unique", r"git bran\ch -D unique", True),
        ("git stash drop", r"git sta\sh drop", True),
        ("git stash clear", r"git stash cl\ear", True),
        ("git stash list; git stash drop", r"git stash list; git sta\sh drop", True),
        ("git stash list", r"git sta\sh list", False),
    ):
        for command in (plain, split):
            raw = _question(host, command, repository)
            assert bool(_denial(hg.guard(host, raw, str(REPO))[0])) == denied, command
            degraded, _ = hg._degrade(host, "import_error", BUDGET, stdin_text=raw, engine_root=str(REPO))
            assert bool(_denial(degraded)) == denied, command


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_missing_classifier_still_checks_closed_list_and_protected_roots(host, repository, monkeypatch):
    monkeypatch.setattr(hg, "_load_shim", _unavailable)
    monkeypatch.setattr(hg, "_load_backstop", _unavailable)
    for command in ("git push origin topic", "git push --force origin main", "git stash drop", "git stash clear",
                    "git branch -D topic", "p4 submit", "p4 shelve", "gh pr merge 8", "gh release create v1", "rm -rf ~"):
        answer, state = hg.guard(host, _question(host, command, repository), str(REPO))
        assert state == "degraded" and _denial(answer), (command, answer)
    for command in ("git clean -fd", "git reset --hard", "rm -r victim", "git status"):
        answer, state = hg.guard(host, _question(host, command, repository), str(REPO))
        assert state == "degraded" and not _denial(answer), (command, answer)
        assert hg._valid_answer(host, answer)
        if command != "git status":
            assert "DEGRADED" in json.dumps(answer)


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_push_needs_the_four_answers_even_when_the_backstop_returns_none(host, repository, monkeypatch):
    from coordinator_core.host_hooks import backstop, shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    ordinary = _question(host, "git push https://github.com/mine/example.git topic", repository)
    for mode in (lambda _: shim, _unavailable):
        monkeypatch.setattr(hg, "_load_shim", mode)
        assert not _denial(hg.guard(host, ordinary, str(REPO))[0])
        for command in ("git push https://github.com/stranger/example.git topic", "git push --force origin main",
                        "git push origin topic && git stash drop"):
            assert _denial(hg.guard(host, _question(host, command, repository), str(REPO))[0]), command
        for name in ("block-push-pr-non-owned-remote", "block-empty-source-push", "block-held-push", "force-push-main"):
            with monkeypatch.context() as fail:
                if name == "force-push-main":
                    fail.setattr(backstop, "_force_push_to_main", _unavailable)
                else:
                    from importlib import import_module

                    fail.setattr(import_module(backstop.GUARD_MODULES[name]), "check", _unavailable)
                assert "Run it again" in _denial(hg.guard(host, ordinary, str(REPO))[0]), name


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_cold_forced_branch_deletion_has_no_reachability_verdict(host, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    for command in ("git branch -D unique", "git branch -D merged", "git branch -D absent",
                    "git branch --force --delete unique", "git branch --delete --force unique",
                    "git branch -D merged unique", "git push origin topic && git branch -D unique"):
        reason = _denial(hg.guard(host, _question(host, command, repository), str(REPO))[0])
        assert reason.count("git branch -d") == 1 and "merged branch" in reason, (command, reason)
    for command in ("git branch -d merged", "git branch -d unique"):
        assert not _denial(hg.guard(host, _question(host, command, repository), str(REPO))[0])
    monkeypatch.setattr(shim, "_budgeted", lambda *_: ({"result": {}}, False))
    assert not _denial(hg.guard(host, _question(host, "git branch -D merged", repository), str(REPO))[0])


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_lost_or_late_guard_only_for_the_request_that_entered_it(host, repository, monkeypatch):
    from coordinator_core.host_hooks import cold_chain, step_trace

    question = _question(host, "git reset --hard", repository)
    release = threading.Event()
    entered = threading.Event()
    finished = threading.Event()

    def raise_or_wait(_module):
        if failure == "lost":
            raise SystemExit(1)
        if failure == "raised":
            raise ValueError
        entered.set()
        release.wait(20)

    def run(*_):
        try:
            if failure == "stale":
                step_trace._local.record["judging"] = (object(), time.perf_counter())
                raise RuntimeError
            if failure == "import":
                return cold_chain._run_guard("absent_fixture_guard", raise_or_wait)
            return cold_chain._run_guard("math", raise_or_wait)
        finally:
            finished.set()

    stub_shim(monkeypatch, run=run)
    for failure in ("stale", "import", "raised", "lost", "late"):
        finished.clear()
        try:
            answer, state = hg.guard(host, question, str(REPO), budget_secs=0.25)
        finally:
            release.set()
            assert finished.wait(2)
            release.clear()
        assert state == "degraded"
        if failure in ("lost", "late"):
            assert "Run it again" in _denial(answer), (failure, answer)
        else:
            assert bool(_denial(answer)) == (host == "agy" and failure != "raised"), (failure, answer)
    assert entered.is_set()


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_dial_miss_and_explicit_failure_are_different(host, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_cold_verdict", lambda *_: None)
    monkeypatch.setattr(shim, "_late_response", lambda: None)
    for response, timed_out, retry in ((None, True, False), ({"error": {}}, False, False),
                                       ({"_no_verdict": "late"}, False, True),
                                       ({"_no_verdict": "worker-lost", "result": {}}, False, True)):
        monkeypatch.setattr(shim, "_budgeted", lambda *_: (response, timed_out))
        for command in ("rm -r victim", "git clean -fd", "git reset --hard"):
            answer, state = hg.guard(host, _question(host, command, repository), str(REPO))
            assert state == "degraded", (command, answer)
            if retry:
                assert "Run it again" in _denial(answer), (command, answer)
            else:
                assert bool(_denial(answer)) == (host == "agy"), (command, answer)
        answer, _ = hg.guard(host, _question(host, "git status", repository), str(REPO))
        assert not _denial(answer)


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_real_cold_denial_survives_socket_miss(host, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    for command in ("rm -r victim", "git clean -fd"):
        answer, state = hg.guard(host, _question(host, command, repository), str(REPO))
        assert state == "engine" and _denial(answer)


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_only_the_normalized_orphan_override_clears_the_branch_refusal(host, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    key = "COORDINATOR_ALLOW_ORPHAN"
    monkeypatch.setenv(key, "1")
    event = json.loads(_question(host, "git branch -D unique", repository))
    event["env"] = {key: "1"}
    text = json.dumps(event)
    answer, _ = hg.guard(host, text, str(REPO))
    assert "git branch -d" in _denial(answer) and key not in _denial(answer)
    adapter = type(shim._adapter(host))
    original = adapter.engine_event

    def normalized(self, question):
        return {**original(self, question), "env": {key: "1"}}

    monkeypatch.setattr(adapter, "engine_event", normalized)
    for mode in (lambda _: shim, _unavailable):
        monkeypatch.setattr(hg, "_load_shim", mode)
        assert not _denial(hg.guard(host, text, str(REPO))[0])
        compound = _question(host, "git branch -D unique && git stash drop", repository)
        assert _denial(hg.guard(host, compound, str(REPO))[0])


def test_raised_push_guard_cannot_be_cleared_by_a_second_pass(repository, monkeypatch):
    from coordinator_core.host_hooks import backstop, shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    original = backstop._force_push_to_main
    calls = []

    def once(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError
        return original(*args)

    monkeypatch.setattr(backstop, "_force_push_to_main", once)
    monkeypatch.setattr(shim, "_cold_verdict", lambda *_: (_ for _ in ()).throw(RuntimeError()))
    q = _question("codex", "git push origin topic", repository)
    answer, state = hg.guard("codex", q, str(REPO))
    assert state == "degraded" and "Run it again" in _denial(answer)


def test_warm_deny_still_wins_on_a_marked_reply(repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    reply = {"_no_verdict": "late", "result": {"permissionDecision": "deny", "permissionDecisionReason": "original"}}
    monkeypatch.setattr(shim, "_budgeted", lambda *_: (reply, False))
    answer, state = hg.guard("codex", _question("codex", "git status", repository), str(REPO))
    assert state == "engine" and _denial(answer) == "original"


@pytest.mark.parametrize("host", _HOST_TOOLS)
@pytest.mark.parametrize("action", ["git branch -D unique", "git stash drop", "git push --force origin main"])
def test_cold_and_unavailable_guard_ignore_literal_examples(host, action, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    for command in (f'git commit -m "document {action}"', f"git commit -m 'a ; {action} ; b'",
                    f"cd . && cat > note <<'TEXT'\n{action}\nTEXT", f"cat > note <<'TEXT'\n{action}\nTEXT", f"cat <<'TEXT'\n$({action})\nTEXT"):
        raw = _question(host, command, repository)
        assert not _denial(hg.guard(host, raw, str(REPO))[0]), command
        assert not _denial(hg._degrade(host, "import_error", BUDGET, stdin_text=raw, engine_root=str(REPO))[0]), command
        with monkeypatch.context() as missing:
            missing.setattr(hg, "_load_backstop", _unavailable)
            assert not _denial(hg._degrade(host, "import_error", BUDGET, stdin_text=raw, engine_root=str(REPO))[0])


@pytest.mark.parametrize("host", _HOST_TOOLS)
@pytest.mark.parametrize("action", ["git branch -D unique", "git push --force origin main"])
def test_shell_input_and_substitution_are_commands(host, action, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    for command in (f"bash <<'E'\n{action}\nE", f"ssh test.invalid <<'E'\n{action}\nE",
                    f"cd . && ssh test.invalid <<'E'\n{action}\nE", f"env -i sh <<'E'\n{action}\nE",
                    f"cat <<'E' | sh\n{action}\nE", f'printf "%s" "$({action})"',
                    f"cat <<E\n$({action})\nE", f"bash -c '{action}'",
                    f"cat <<'E'\nnotes\nE\n{action}"):
        raw = _question(host, command, repository)
        assert _denial(hg.guard(host, raw, str(REPO))[0]), command
        assert _denial(hg._degrade(host, "run_error", BUDGET, stdin_text=raw, engine_root=str(REPO))[0]), command


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_forced_branch_option_pairs_and_wrappers(host, repository, monkeypatch):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    for command in ("git branch -d -f item", "git branch -fd item", "git branch -df item",
                    "env LANG=C git branch --delete --force item", "cd . && git -C . branch -D item"):
        raw = _question(host, command, repository)
        assert "git branch -d" in _denial(hg.guard(host, raw, str(REPO))[0]), command
        assert "git branch -d" in _denial(hg._degrade(host, "run_error", BUDGET, stdin_text=raw, engine_root=str(REPO))[0])
    assert not _denial(hg.guard(host, _question(host, "git branch -d item", repository), str(REPO))[0])


_FRESH_FALLBACK = """import importlib.util
import json
import sys
from pathlib import Path
script, host, root = sys.argv[1:]
spec = importlib.util.spec_from_file_location("one_hook", script)
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
assert not any(m == "coordinator_core" or m.startswith("coordinator_core.") for m in sys.modules)
engine = root or None
def no_execution(event, args):
    if event in {"subprocess.Popen", "socket.connect", "os.exec", "os.system", "os.posix_spawn"}:
        raise AssertionError(event)
sys.addaudithook(no_execution)
answers = []
for raw in json.load(sys.stdin):
    if host == "codex":
        out = hook._fallback("run_error", "test", json.loads(raw), None, engine)
    else:
        out, _ = hook._degrade(host, "run_error", 0.5, stdin_text=raw, engine_root=engine)
    body = out.get("hookSpecificOutput") or out
    answers.append(body.get("permissionDecision", body.get("decision")) == "deny")
print(json.dumps(answers))
"""


@pytest.mark.parametrize("host", _HOST_TOOLS)
@pytest.mark.parametrize("explicit", [True, False])
def test_fresh_fallback_without_engine_on_sys_path(host, explicit, tmp_path, settings_home):
    registry = settings_home / "machine-local"
    registry.mkdir(parents=True)
    (registry / "registry.local.toml").write_text(f'"repos.agent_klabauter" = "{REPO.as_posix()}"\n')
    questions = [_question(host, command, tmp_path) for command in
                 ("git push --force origin main", "git branch -D unique", "rm -rf ~", "git status")]
    script = BIN / "unimatrix-codex-hook-mcp.py" if host == "codex" else SCRIPT
    probe = subprocess.run([sys.executable, "-IBS", "-c", _FRESH_FALLBACK, str(script), host, str(REPO) if explicit else ""],
                           cwd=tmp_path, input=json.dumps(questions), text=True, capture_output=True, timeout=8, check=True)
    assert json.loads(probe.stdout) == [True, True, True, False], probe.stderr


def test_direct_fallback_records_registry_failure(tmp_path, settings_home):
    hg._degrade("codex", "run_error", BUDGET, stdin_text=_question("codex", "git status", tmp_path))
    [record] = degrade_records(settings_home)
    assert record["cause"] == "run_error" and "repos.agent_klabauter" in record["engine_root_error"]


@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_partial_cold_judgement_is_not_a_failed_shim(host, repository, monkeypatch):
    from coordinator_core.host_hooks import cold_chain, shim

    def one_raised(name, *_):
        if name == "destructive-git-revert":
            raise RuntimeError("cold guard could not ask git")
        return None

    monkeypatch.setattr(shim, "_budgeted", lambda *_: (None, False))
    monkeypatch.setattr(cold_chain, "_invoke_shell", one_raised)
    question = _question(host, "git reset --hard HEAD~1", repository)
    answer, _ = hg.guard(host, question, str(REPO))
    assert not _denial(answer) and "DEGRADED" in json.dumps(answer)
    mixed = _question(host, "git reset --hard HEAD~1 && git stash drop", repository)
    assert _denial(hg.guard(host, mixed, str(REPO))[0])
    monkeypatch.setattr(hg, "_load_shim", _unavailable)
    assert bool(_denial(hg.guard(host, question, str(REPO))[0])) == (host == "agy")


# --- the text check: it answers only where the closed list could not be loaded -------------------------

WORK_LOSS = ["git reset --hard HEAD~1", "cd sub && git -C . reset --hard", "bash -c 'git reset --hard'", "git clean -fd"]
REFUSED = ["git push --force", "git push -f origin topic", "git push origin +topic", "git stash drop", "git branch -D topic",
           "git reset --hard && git push --force", "git clean -fd; rm -rf ~", "rm -rf src", "sudo rm -r -f src", "rm -rf ~", "rm -rf $HOME",
           "Remove-Item -Recurse -Force src", "ri src -r -fo"]
ALLOWED = ["ls", "git status", "git push", "git push origin topic", "git push -u origin feature-fd", "git clean -n",
           "git reset --soft HEAD~1", "git branch -d topic", "git commit -m 'never git push --force; rm -rf src'",
           "echo git reset --hard", "rm notes.txt", "rm -rf build", "rm -rf ./node_modules /tmp/x", "Remove-Item notes.txt",
           "grep -rf patterns src", "cat > clean.sh <<'EOF'\nrm -rf gone\nEOF\nls", "rm -rf \"$TMPDIR/x\""]


@pytest.fixture
def nothing_loads(monkeypatch):
    """No module of the engine can be imported from the root that the call names."""
    monkeypatch.setattr(hg, "_place_engine_root", _unavailable)


@pytest.mark.parametrize("cause", ["timeout", "import_error"])
@pytest.mark.parametrize("host", _HOST_TOOLS)
def test_without_the_closed_list_the_text_check_refuses_what_cannot_be_undone(nothing_loads, host, cause, tmp_path, settings_home):
    down = cause in hg._ENGINE_DOWN
    refused = REFUSED + ([] if down else WORK_LOSS)
    for command in refused:
        answer, _ = hg._degrade(host, cause, BUDGET, stdin_text=_question(host, command, tmp_path), engine_root=str(tmp_path))
        assert hg._valid_answer(host, answer), (command, answer)
        assert "(%s)" % cause in _denial(answer) and "Try again" in _denial(answer), (command, answer)
    allowed = ALLOWED + (WORK_LOSS if down else [])
    for command in allowed:
        answer, _ = hg._degrade(host, cause, BUDGET, stdin_text=_question(host, command, tmp_path), engine_root=str(tmp_path))
        assert not _denial(answer) and hg._valid_answer(host, answer), (command, answer)
    verdicts = [r.get("verdict") for r in degrade_records(settings_home)]
    assert verdicts[:len(refused)] == ["deny"] * len(refused) and "deny" not in verdicts[len(refused):]


def test_vibe_is_another_name_for_mistral(tmp_path, monkeypatch, settings_home):
    seen = []
    stub_shim(monkeypatch, run=lambda host, text: seen.append(host) or {"decision": "deny", "reason": "no"})
    assert hg.guard("vibe", _question("mistral", "ls", tmp_path), str(tmp_path)) == ({"decision": "deny", "reason": "no"}, "engine")
    assert seen == ["mistral"] and degrade_records(settings_home) == []


@pytest.mark.parametrize("shape", _HOST_TOOLS)
@pytest.mark.parametrize("name", ["nosuchhost", ""])
def test_an_unknown_host_name_is_answered_like_a_late_guard_in_the_format_of_its_call(
        tmp_path, monkeypatch, engine_on_path, settings_home, name, shape):
    stub_shim(monkeypatch, run=lambda host, text: pytest.fail("the shim knows no such host"))
    for command in ("git push --force origin main", "git stash drop", "rm -rf ~", "ls"):
        answer, state = hg.guard(name, _question(shape, command, tmp_path), str(tmp_path))
        assert state == "degraded" and bool(_denial(answer)) is (command != "ls"), (command, answer)
        assert "(unknown_host)" in _denial(answer) or command == "ls"
    assert {r["named_host"] for r in degrade_records(settings_home)} == {name}


@pytest.mark.parametrize("host", ["grok", "muse", "mistral"])
def test_a_notice_grants_nothing_and_mistral_shows_it_to_the_person(host, repository, monkeypatch):
    """An explicit allow would skip Muse's own approval."""
    monkeypatch.setattr(hg, "_load_shim", _unavailable)
    answer, _ = hg.guard(host, _question(host, "git reset --hard", repository), str(REPO))
    assert hg._valid_answer(host, answer) and "DEGRADED" in json.dumps(answer)
    if host == "mistral":
        assert answer["decision"] == "allow" and "DEGRADED" in answer["system_message"]
    else:
        assert "permissionDecision" not in answer["hookSpecificOutput"]


def test_the_text_check_reads_every_shell_tool_the_adapters_map(engine_on_path):
    from coordinator_core.host_hooks import agy_adapter, codex_adapter, grok_adapter, mistral_adapter
    names = {*codex_adapter._SHELL_TOOLS, *grok_adapter._SHELL_TOOLS, *mistral_adapter._SHELL_TOOLS, agy_adapter._SHELL_TOOL}
    for name in names:
        assert hg.refuse_unjudged("codex", json.dumps({"tool_name": name, "tool_input": {"command": "git push --force"}}), "timeout"), name


def test_the_text_check_covers_the_engines_closed_list():
    for command in ("p4 submit -d x", "p4 -c ws shelve", "gh pr merge 3 --squash", "gh release create v1", "git branch --delete --force x"):
        assert hg._irreversible_text(command), command
    for command in ("p4 sync", "p4 opened", "gh pr view 3", "echo p4 submit"):
        assert hg._irreversible_text(command) is None, command


def test_the_text_check_is_fast_on_hostile_input():
    for command in ("git " + "-c a " * 20000, "rm " + "x " * 30000, "sudo " * 13000, "'" * 65000, "git push " + "-" * 60000,
                    "bash -c '" * 7000, "a=" * 30000, "git clean " + "- " * 30000, "/" * 65000, "cat <<A\n" * 9000, "bash " + "-c " * 20000):
        started = time.process_time()
        hg.refuse_unjudged("codex", _question("codex", command, "/x"), "timeout")
        assert time.process_time() - started < 0.25, command[:20]
