"""reviewer_run: a fake provider executable stands in for the provider CLI."""
from __future__ import annotations

import json
import sys

import pytest

from coordinator_core.agent_pipe import reviewer_run
from coordinator_core.agent_pipe.codex import CodexAdapter
from coordinator_core.agent_pipe.reviewer_provider import ProviderChoice
from coordinator_core.agent_pipe.reviewer_run import FAILED, run_reviewer
from coordinator_core.agent_pipe.start_context import reduction, reduction_env

_VIBE_TOOLS_READ = [tok for tok in reduction("mistral", "read") if tok != "--enabled-tools"]

CHOICE = ProviderChoice("fake", "fake-opus-1")

FAKE_PROVIDER = '''
import json, sys
mode, model, prompt = sys.argv[1], sys.argv[2], sys.argv[3]
def say(text):
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
if mode == "noisy":
    say("x" * (1024 * 1024))
    sys.stderr.write("x" * (1024 * 1024))
    say(json.dumps({"verdict": "READY", "findings": []}))
elif mode == "ok":
    say("thinking")
    say("Review done.\\n```json\\n" + json.dumps({"verdict": "APPROVED_WITH_CONCERNS",
        "findings": [{"finding": "model=" + model, "echo": prompt}]}) + "\\n```")
elif mode == "prose":
    say("looks fine to me")
elif mode == "fail":
    sys.stderr.write("quota exceeded\\n")
    sys.exit(3)
'''


@pytest.fixture
def home(tmp_path):
    agents = tmp_path / ".claude" / "plugins" / "coord" / "agents"
    agents.mkdir(parents=True)
    (agents / "rev.md").write_text(
        "---\nname: rev\nmodel: opus\n---\nYou are the DEFINITION-BODY reviewer.\n", encoding="utf-8"
    )
    return tmp_path


def _install_fake(monkeypatch, tmp_path, mode):
    script = tmp_path / "fake_provider.py"
    script.write_text(FAKE_PROVIDER, encoding="utf-8")
    builder = lambda prompt, model: [sys.executable, str(script), mode, model, prompt]  # noqa: E731
    monkeypatch.setitem(reviewer_run._PROVIDERS, "fake", (builder, CodexAdapter))


def test_verdict_and_findings_returned_with_model_and_definition_prompt(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "ok")
    out = run_reviewer("coord:rev", "BRIEF-TEXT", CHOICE, home=home)
    assert out["verdict"] == "APPROVED_WITH_CONCERNS"
    assert out["provider"] == "fake" and out["model"] == "fake-opus-1"
    finding = out["findings"][0]
    assert finding["finding"] == "model=fake-opus-1"
    assert "DEFINITION-BODY" in finding["echo"] and "BRIEF-TEXT" in finding["echo"]
    assert "name: rev" not in finding["echo"]


def test_provider_nonzero_exit_is_failed_with_stderr_tail(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "fail")
    out = run_reviewer("coord:rev", "b", CHOICE, home=home)
    assert out["verdict"] == FAILED and "quota exceeded" in out["error"]


def test_unparseable_reply_is_failed_not_a_pass(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "prose")
    out = run_reviewer("coord:rev", "b", CHOICE, home=home)
    assert out["verdict"] == FAILED and "unparseable" in out["error"]


def test_reviewer_drains_both_full_pipes_before_reading_final_verdict(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "noisy")
    out = run_reviewer("coord:rev", "b", CHOICE, home=home)
    assert out["verdict"] == "READY"


def test_missing_provider_executable_is_failed(monkeypatch, home):
    builder = lambda prompt, model: [str(home / "no-such-cli"), prompt]  # noqa: E731
    monkeypatch.setitem(reviewer_run._PROVIDERS, "fake", (builder, CodexAdapter))
    out = run_reviewer("coord:rev", "b", CHOICE, home=home)
    assert out["verdict"] == FAILED and "could not be started" in out["error"]


def test_unknown_agent_and_unsupported_provider_are_failed(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "ok")
    assert run_reviewer("coord:ghost", "b", CHOICE, home=home)["verdict"] == FAILED
    out = run_reviewer("coord:rev", "b", ProviderChoice("no-such-provider", "m"), home=home)
    assert out["verdict"] == FAILED and "no headless argv adapter" in out["error"]


def test_codex_argv_carries_model_flag_before_prompt(monkeypatch):
    monkeypatch.setattr("coordinator_core.agent_pipe.codex.resolve_codex", lambda: ["codex"])
    assert reviewer_run._codex_argv("P", "gpt-x") == [
        "codex", "exec", "--json", "--skip-git-repo-check", *reduction("codex", "read"),
        "--sandbox", "read-only", "--ephemeral", "-m", "gpt-x", "P",
    ]


def test_codex_review_carries_the_read_reduction_once(monkeypatch):
    monkeypatch.setattr("coordinator_core.agent_pipe.codex.resolve_codex", lambda: ["codex"])
    argv = reviewer_run._codex_argv("P", "gpt-x")
    assert argv.count("--disable") == reduction("codex", "read").count("--disable")
    assert argv.count('web_search="disabled"') == 1
    assert "project_doc_max_bytes=0" not in argv


def test_mistral_review_carries_the_read_reduction_once():
    argv = reviewer_run._mistral_argv("P", "mistral-large-4")
    assert argv.count("--enabled-tools") == len(_VIBE_TOOLS_READ)
    assert reduction("mistral", "read") and all(tok in argv for tok in reduction("mistral", "read"))


def test_mistral_review_enables_only_read_tools():
    argv = reviewer_run._mistral_argv("P", "mistral-large-4")
    enabled = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--enabled-tools"]
    assert enabled == ["read_file", "re:^project_rag.*", "re:^this_repo.*", "re:^reference_library.*"]
    assert not {"bash", "write_file", "edit", "search_replace"} & set(enabled)
    assert "--auto-approve" in argv


def test_mistral_review_env_carries_the_read_env_words():
    env = reviewer_run._provider_env("mistral")
    assert env is not None
    for key, value in reduction_env("mistral", "read"):
        assert env[key] == value


def test_muse_review_carries_the_read_reduction_once():
    argv = reviewer_run._muse_argv("P", "muse-wonder-1.0")
    for tok in reduction("muse", "read"):
        assert argv.count(tok) == 1


def test_agy_review_carries_the_agy_table_entry():
    argv = reviewer_run._agy_argv("P", "gem-x")
    assert all(tok in argv for tok in reduction("agy", "read")) and argv[-2:] == ["--model", "gem-x"]


def test_reviewer_run_fails_when_the_reduction_call_is_removed(monkeypatch):
    monkeypatch.setattr("coordinator_core.agent_pipe.codex.resolve_codex", lambda: ["codex"])
    monkeypatch.setattr(reviewer_run, "reduction", lambda family, profile: ())
    argv = reviewer_run._codex_argv("P", "gpt-x")
    assert reduction("codex", "read")[0] not in argv


def test_grok_named_review_carries_one_model(monkeypatch):
    monkeypatch.setattr("coordinator_core.codex_runner.grok.resolve_grok", lambda: ["grok"])
    argv = reviewer_run._grok_argv("P", "grok-4.5")
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "grok-4.5"
    assert "--no-subagents" in argv


def test_mistral_named_review_is_streaming_headless_with_model():
    argv = reviewer_run._mistral_argv("P", "mistral-large-4")
    assert argv[:2] == ["vibe", "-p"] and "P" in argv
    assert argv.count("--output") == 1 and argv[argv.index("--output") + 1] == "streaming"
    assert "--auto-approve" in argv
    assert argv.count("--model") == argv.count("--thinking") == 1
    assert argv[-4:] == ["--model", "mistral-large-4", "--thinking", "max"]


def test_muse_named_review_is_read_only_json_headless_with_model():
    argv = reviewer_run._muse_argv("P", "muse-wonder-1.0")
    assert argv[:3] == ["muse", "exec", "--json"] and argv[-1] == "P"
    assert "--disable-write" in argv and "--disable-shell" in argv
    assert "--yolo" not in argv and "--session-id" not in argv
    assert argv[argv.index("--model") + 1] == "muse-wonder-1.0"


def test_muse_reply_is_read_from_the_recorded_event_stream():
    from pathlib import Path

    fixture = Path(__file__).parents[2] / "codex_runner" / "tests" / "fixtures" / "muse-exec.jsonl"
    build_argv, make_adapter = reviewer_run._PROVIDERS["muse"]
    assert build_argv is reviewer_run._muse_argv
    assert reviewer_run._last_message(fixture.read_text(encoding="utf-8"), make_adapter()) == "PONG"


def test_agy_argv_carries_model_flag(monkeypatch):
    argv = reviewer_run._agy_argv("P", "gem-x")
    assert argv[-2:] == ["--model", "gem-x"] and "P" in argv


def test_agy_argv_carries_plan_mode_and_sandbox():
    argv = reviewer_run._agy_argv("P", "gem-x")
    assert argv[argv.index("--mode") + 1] == "plan"
    assert "--sandbox" in argv
    assert argv[argv.index("--model") + 1] == "gem-x"


def test_cli_main_prints_json_line(monkeypatch, tmp_path, home, capsys):
    _install_fake(monkeypatch, tmp_path, "ok")
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("BRIEF"))
    monkeypatch.setattr(
        reviewer_run, "run_reviewer", lambda a, b, c, **k: run_reviewer(a, b, c, home=home)
    )
    assert reviewer_run.main(["coord:rev", "fake", "fake-opus-1"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "APPROVED_WITH_CONCERNS"


def test_verdict_outside_the_allowed_set_is_failed(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "ok")
    out = run_reviewer("coord:rev", "B", CHOICE, home=home, verdicts=["SOUND", "BROKEN"])
    assert out["verdict"] == FAILED and "APPROVED_WITH_CONCERNS" in out["error"]


def test_verdict_inside_the_allowed_set_passes(monkeypatch, tmp_path, home):
    _install_fake(monkeypatch, tmp_path, "ok")
    out = run_reviewer("coord:rev", "B", CHOICE, home=home, verdicts=["APPROVED_WITH_CONCERNS"])
    assert out["verdict"] == "APPROVED_WITH_CONCERNS"


def test_agy_delta_whitespace_survives_json_stream():
    deltas = ['{"verdict":"READY","findings":[{"finding":"one', ' ', 'two"}]}']
    stream = "\n".join(json.dumps({"event":"step_update", "step_update": {
        "step_type":"agent_response", "text_delta":delta}}) for delta in deltas)
    reply = reviewer_run._last_message(stream, reviewer_run._AgyMessages())
    assert reviewer_run._verdict_from(reply)["findings"][0]["finding"] == "one two"


def test_run_reviewer_agy_route_returns_parsed_verdict_and_findings(monkeypatch, tmp_path, home):
    script = tmp_path / "fake_agy.py"
    script.write_text(
        "import json, sys\n"
        "argv = sys.argv[1:]\n"
        "reply = '```json\\n' + json.dumps({'verdict': 'READY', 'findings': [\n"
        "    {'finding': 'argv=' + ' '.join(argv[-6:])}]}) + '\\n```'\n"
        "for i in range(0, len(reply), 7):\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {\n"
        "        'step_type': 'agent_response', 'text_delta': reply[i:i + 7]}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reviewer_run.AgyAdapter, "spawn_argv",
        lambda self, prompt: [sys.executable, str(script), prompt],
    )
    out = run_reviewer("coord:rev", "BRIEF", ProviderChoice("agy", "gem-x"), home=home, verdicts=["READY"])
    assert out["verdict"] == "READY" and out["provider"] == "agy" and out["model"] == "gem-x"
    assert "--mode plan --sandbox --model gem-x" in out["findings"][0]["finding"]


def test_provider_env_naming_plan_reviewer_agy_drives_run_reviewer(monkeypatch, tmp_path, home):
    from coordinator_core.agent_pipe.reviewer_provider import PROVIDER_ENV, resolve_reviewer_provider

    monkeypatch.setenv(PROVIDER_ENV, "coordinator:staff-eng=agy")
    choice = resolve_reviewer_provider("coordinator:staff-eng")
    assert choice is not None and choice.provider == "agy"
    assert resolve_reviewer_provider("coordinator:executor") is None
    script = tmp_path / "fake_agy_env.py"
    script.write_text(
        "import json\nreply = json.dumps({'verdict': 'READY', 'findings': []})\n"
        "print(json.dumps({'event': 'step_update', 'step_update': "
        "{'step_type': 'agent_response', 'text_delta': reply}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reviewer_run.AgyAdapter, "spawn_argv", lambda self, prompt: [sys.executable, str(script), prompt]
    )
    out = run_reviewer("coord:rev", "BRIEF", choice, home=home, verdicts=["READY"])
    assert out["verdict"] == "READY" and out["provider"] == "agy" and out["findings"] == []


def test_run_reviewer_agy_unparseable_reply_is_failed(monkeypatch, tmp_path, home):
    script = tmp_path / "fake_agy_prose.py"
    script.write_text(
        "import json\nprint(json.dumps({'event': 'step_update', 'step_update': "
        "{'step_type': 'agent_response', 'text_delta': 'no verdict here'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reviewer_run.AgyAdapter, "spawn_argv", lambda self, prompt: [sys.executable, str(script), prompt]
    )
    out = run_reviewer("coord:rev", "BRIEF", ProviderChoice("agy", "gem-x"), home=home)
    assert out["verdict"] == FAILED and "unparseable" in out["error"]


def test_nested_verdict_does_not_replace_outer_reply():
    reply = {"verdict":"FAIL", "findings":[{"verdict":"OK", "finding":"nested evidence"}]}
    assert reviewer_run._verdict_from(json.dumps(reply)) == reply


@pytest.mark.parametrize("reply", [{"verdict":"OK"}, {"verdict":"OK", "findings":"omitted"},
                                   {"verdict":"OK", "findings":["unstructured"]}])
def test_malformed_findings_fail_closed(monkeypatch, tmp_path, home, reply):
    script = tmp_path / "malformed_provider.py"
    script.write_text("import json\nprint(json.dumps({'type':'item.completed','item':"
                      + repr({"type":"agent_message", "text":json.dumps(reply)}) + "}))\n")
    monkeypatch.setitem(reviewer_run._PROVIDERS, "fake",
        (lambda prompt, model: [sys.executable, str(script)], CodexAdapter))
    out = run_reviewer("coord:rev", "brief", CHOICE, home=home)
    assert out["verdict"] == FAILED and "findings array" in out["error"]


def test_array_wrapped_verdict_is_not_a_top_level_result():
    assert reviewer_run._verdict_from('[{"verdict":"OK","findings":[]}]') is None


def _codex_windowsapps(tmp_path, monkeypatch, *, ps7):
    import os

    from coordinator_core.codex_runner import review, sandbox_preflight
    apps = tmp_path / "WindowsApps"
    apps.mkdir()
    (apps / "pwsh.exe").write_text("")
    pf = tmp_path / "ProgramFiles"
    ps7_dir = pf / "PowerShell" / "7"
    if ps7:
        ps7_dir.mkdir(parents=True)
        (ps7_dir / "pwsh.exe").write_text("")
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: True)
    monkeypatch.setattr(review, "_unattended_env", lambda *a, **k: {"PATH": str(apps)})
    monkeypatch.setattr(reviewer_run, "_definition_body", lambda *a, **k: "body")
    monkeypatch.setitem(reviewer_run._PROVIDERS, "codex", (lambda prompt, model: ["codex"], CodexAdapter))
    return str(apps), str(ps7_dir), os


@pytest.mark.skipif(__import__("os").name != "nt", reason="PATH shaping is Windows-only")
def test_codex_windowsapps_only_path_refused_before_popen(tmp_path, monkeypatch):
    _codex_windowsapps(tmp_path, monkeypatch, ps7=False)
    monkeypatch.setattr(reviewer_run.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    out = run_reviewer("agent", "brief", ProviderChoice("codex", "m"))
    assert out["verdict"] == FAILED and "WindowsApps" in out["error"]


@pytest.mark.skipif(__import__("os").name != "nt", reason="PATH shaping is Windows-only")
def test_codex_ps7_replaces_windowsapps_pwsh_alias_at_popen(tmp_path, monkeypatch):
    apps, ps7, os = _codex_windowsapps(tmp_path, monkeypatch, ps7=True)
    seen = {}

    def spy(argv, **kw):
        seen.update(kw["env"])
        raise OSError("stop")

    monkeypatch.setattr(reviewer_run.subprocess, "Popen", spy)
    run_reviewer("agent", "brief", ProviderChoice("codex", "m"))
    entries = seen["PATH"].split(os.pathsep)
    assert ps7 in entries
    assert apps not in entries


@pytest.mark.parametrize("provider,secret", [("codex","OPENAI_API_KEY"), ("agy","GEMINI_API_KEY"), ("grok","XAI_API_KEY")])
def test_named_review_uses_local_account_env_not_ambient_paid_key(monkeypatch, provider, secret):
    monkeypatch.setenv(secret, "do-not-forward")
    monkeypatch.delenv("CODEX_RUNNER_ALLOW_API_KEY", raising=False)
    assert secret not in reviewer_run._provider_env(provider)


def test_run_reviewer_exposes_no_wall_bound():
    import inspect

    assert "timeout" not in inspect.signature(run_reviewer).parameters
    assert not hasattr(reviewer_run, "DEFAULT_TIMEOUT_S")
