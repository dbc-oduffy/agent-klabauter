"""start_context: profile_for, the reduction table, and its provenance in flags.json."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import start_context
from coordinator_core.agent_pipe.start_context import (AGY_LEAN_HOME_OMISSIONS, agy_omits_mcp, depth_reduction,
                                                       depth_reduction_env, profile_for, reduction, reduction_env)
from coordinator_core.codex_runner import workflow
from coordinator_core.rag_servers import LOOKUP_SERVERS

FLAGS_JSON = (Path(__file__).resolve().parents[3] / "docs" / "research" / "family-worker-start-context"
              / "2026-11-30-start-tokens" / "outputs" / "flags.json")

FAMILIES = ("codex", "grok", "agy", "muse", "mistral")
FORBIDDEN = (
    "--ignore-user-config", "--settings", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-skip-permissions",
    "--sandbox", "--ask-for-approval", "--auto-approve", "--always-approve", "--permission-mode", "--allow",
    "--tools", "--no-plan", "--no-subagents", "--trust", "--contributor-mode", "--preset", "--agent",
    "--no-hooks", "--disable-hooks", "--disallowed-tools",
)

CODEX_BASE = (
    "--disable", "apps", "--disable", "plugins",
    "--disable", "multi_agent", "--disable", "image_generation", "--disable", "skill_search",
    "--disable", "tool_suggest", "--disable", "browser_use", "--disable", "computer_use", "--disable", "goals",
    "-c", 'web_search="disabled"',
)
VIBE_RAG = ("--enabled-tools", "re:^project_rag.*", "--enabled-tools", "re:^this_repo.*",
            "--enabled-tools", "re:^reference_library.*")
VIBE_READ = ("--enabled-tools", "read_file", *VIBE_RAG)
VIBE_CODE = ("--enabled-tools", "bash", "--enabled-tools", "read_file",
             "--enabled-tools", "write_file", "--enabled-tools", "edit",
             "--enabled-tools", "search_replace", *VIBE_RAG)
VIBE_RELAY = ("--enabled-tools", "bash", "--enabled-tools", "read_file")
VIBE_DEPTH_ENV = (
    ("VIBE_ENABLE_BACKGROUND_PROCESSES", "false"), ("VIBE_INCLUDE_COMMIT_SIGNATURE", "false"),
)
RESOLVABLE_MISTRAL_TIERS = (1, 2, 3)


def test_relay_set_equals_the_workflow_invoke_only_set():
    assert start_context.RELAY_AGENT_TYPES == workflow._INVOKE_ONLY_AGENT_TYPES


class _OsNamed:
    """`os` with another `name`, for one module's binding; the process-global `os` is untouched."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str) -> object:
        return getattr(os, attr)


@pytest.mark.parametrize("agent_type, expected", [
    ("coordinator:op-relay", "relay"),
    ("coordinator:git-commit-agent", "relay"),
    ("coordinator:staff-eng", "read"),
    ("coordinator:code-reviewer", "read"),
    ("coordinator:delivery-verifier", "read"),
    ("coordinator:executor", "code"),
    ("coordinator:never-heard-of", "code"),
    ("", "code"),
    (None, "code"),
])
def test_profile_for(agent_type, expected):
    assert profile_for(agent_type) == expected


def test_every_read_type_is_outside_the_relay_set():
    assert not start_context.READ_AGENT_TYPES & start_context.RELAY_AGENT_TYPES


@pytest.mark.parametrize("profile, extra", [("relay", ("-c", "project_doc_max_bytes=0")), ("read", ()), ("code", ())])
def test_codex_argv_per_profile(profile, extra):
    assert reduction("codex", profile) == CODEX_BASE + extra


def test_codex_code_and_read_keep_the_repo_doc_and_relay_drops_it():
    assert "project_doc_max_bytes=0" not in reduction("codex", "code")
    assert "project_doc_max_bytes=0" not in reduction("codex", "read")
    assert "project_doc_max_bytes=0" in reduction("codex", "relay")


@pytest.mark.parametrize("profile, expected", [
    ("relay", ("--disable-web-search", "--rules", "none")),
    ("read", ("--disable-web-search",)),
    ("code", ("--disable-web-search",)),
])
def test_grok_argv_per_profile(profile, expected):
    assert reduction("grok", profile) == expected


def test_grok_code_and_read_keep_rule_files():
    assert "--rules" not in reduction("grok", "code") + reduction("grok", "read")


@pytest.mark.parametrize("profile", ("relay", "read", "code"))
def test_muse_argv_per_profile(profile):
    assert reduction("muse", profile) == ("--disable-web-tools", "--no-foreign-personal-context")


def test_muse_never_takes_the_toolless_preset():
    for profile in start_context.PROFILES:
        assert "--preset" not in reduction("muse", profile)


@pytest.mark.parametrize("profile, argv", [("relay", VIBE_RELAY), ("read", VIBE_READ), ("code", VIBE_CODE)])
def test_vibe_argv_per_profile(profile, argv):
    assert reduction("vibe", profile) == argv
    assert reduction("mistral", profile) == argv


def test_vibe_read_and_code_keep_the_example_retrieval_repo_tools_the_stage_calls():
    for profile in ("read", "code"):
        assert "re:^project_rag.*" in reduction("vibe", profile)
    assert "re:^project_rag.*" not in reduction("vibe", "relay")


def test_vibe_env_per_profile():
    code = (("VIBE_INCLUDE_PROJECT_CONTEXT", "false"), ("VIBE_ENABLE_SUBAGENTS", "false"), ("VIBE_ENABLE_CONNECTORS", "false"))
    assert reduction_env("vibe", "code") == code
    assert reduction_env("vibe", "read") == code
    assert reduction_env("mistral", "relay") == code + (("VIBE_ENABLE_MCP", "false"),)


def test_vibe_code_keeps_the_mcp_server_the_stage_reads_with():
    assert ("VIBE_ENABLE_MCP", "false") not in reduction_env("vibe", "code")
    assert ("VIBE_ENABLE_MCP", "false") not in reduction_env("vibe", "read")


@pytest.mark.parametrize("family", ("codex", "grok", "agy", "muse"))
def test_only_vibe_takes_environment_words(family):
    for profile in start_context.PROFILES:
        assert reduction_env(family, profile) == ()


@pytest.mark.parametrize("profile", ("relay", "read", "code"))
def test_agy_is_unreducible_with_its_calculation_named(profile):
    assert reduction("agy", profile) == ()
    assert "calculated" in start_context.UNREDUCIBLE["agy"]
    assert "8117" in start_context.UNREDUCIBLE["agy"]


def test_every_empty_entry_has_an_unreducible_reason():
    for family in FAMILIES:
        for profile in start_context.PROFILES:
            if not reduction(family, profile) and not reduction_env(family, profile):
                assert family in start_context.UNREDUCIBLE


def test_agy_and_grok_are_calculated_and_the_rest_measured():
    assert dict(start_context.BASIS) == {
        "codex": "measured", "muse": "measured", "mistral": "measured", "grok": "calculated", "agy": "calculated"}


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("profile", ("relay", "read", "code"))
def test_no_entry_carries_a_guard_auth_sandbox_or_launcher_flag(family, profile):
    tokens = reduction(family, profile)
    assert isinstance(tokens, tuple) and all(isinstance(t, str) for t in tokens)
    for flag in FORBIDDEN:
        assert flag not in tokens


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("profile", ("relay", "read", "code"))
def test_argv_is_identical_on_windows_and_posix(monkeypatch, family, profile):
    posix = (reduction(family, profile), reduction_env(family, profile),
             depth_reduction(family, profile, 2), depth_reduction_env(family, profile, 2))
    monkeypatch.setattr(start_context, "os", _OsNamed("nt"), raising=False)
    monkeypatch.setattr("sys.platform", "win32")
    assert (reduction(family, profile), reduction_env(family, profile),
            depth_reduction(family, profile, 2), depth_reduction_env(family, profile, 2)) == posix
    assert all(os.sep not in t and "/" not in t.split("=")[0] for t in posix[0])


def test_lookups_spawn_nothing_and_read_no_file(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("start_context touched the process or file table")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "open", refuse)
    for family in FAMILIES:
        for profile in start_context.PROFILES:
            reduction(family, profile)
            reduction_env(family, profile)
            for tier in RESOLVABLE_MISTRAL_TIERS:
                depth_reduction(family, profile, tier)
                depth_reduction_env(family, profile, tier)
    for profile in start_context.PROFILES:
        agy_omits_mcp(profile, has_example_retrieval_repo=True)
        agy_omits_mcp(profile, has_example_retrieval_repo=False)


def test_unknown_family_and_profile_are_refused():
    with pytest.raises(ValueError, match="family"):
        reduction("gemini", "code")
    with pytest.raises(ValueError, match="profile"):
        reduction("codex", "admin")
    with pytest.raises(ValueError, match="profile"):
        reduction_env("vibe", "none")


def _units(tokens):
    """Pair a value token with its flag: ('--disable apps'), ('-c web_search=disabled'), or a bare flag or KEY=VALUE word."""
    units, previous = set(), None
    for token in (t.replace('"', "") for t in tokens):
        if previous is not None and not token.startswith("-"):
            units.add(f"{previous} {token}")
            previous = None
            continue
        if previous is not None:
            units.add(previous)
        previous = token if token.startswith("-") else None
        if previous is None:
            units.add(token)
    if previous is not None:
        units.add(previous)
    return units


def _saving_units(family):
    entries = json.loads(FLAGS_JSON.read_text(encoding="utf-8"))["entries"]
    found = set()
    for entry in entries:
        if entry["family"] == family and entry.get("status") == "ok" and isinstance(entry.get("delta"), int) and entry["delta"] > 0:
            found |= _units(shlex.split(entry["flags"]))
    return found


@pytest.mark.parametrize("family", ("codex", "muse", "mistral"))
def test_every_measured_flag_appears_in_flags_json_with_a_positive_saving(family):
    saved = _saving_units(family if family != "mistral" else "vibe")
    used = set()
    for profile in start_context.PROFILES:
        used |= _units(reduction(family, profile))
        used |= {f"{k}={v}" for k, v in reduction_env(family, profile)}
        for tier in RESOLVABLE_MISTRAL_TIERS:
            used |= _units(depth_reduction(family, profile, tier))
            used |= {f"{k}={v}" for k, v in depth_reduction_env(family, profile, tier)}
    if family == "mistral":
        # The split servers' patterns grant what the measured example_retrieval_repo one grants; they reduce nothing themselves.
        assert "--enabled-tools re:^project_rag.*" in saved
        used -= {f"--enabled-tools re:^{name.replace('-', '_')}.*" for name in LOOKUP_SERVERS}
    assert used
    assert used <= saved, sorted(used - saved)


BASE_JSON = FLAGS_JSON.parent / "base.json"


def test_every_grok_flag_in_the_table_has_a_positive_calculated_saving_in_flags_json():
    entries = json.loads(FLAGS_JSON.read_text(encoding="utf-8"))["entries"]
    calculated = set()
    for entry in entries:
        if entry["family"] == "grok" and entry.get("status") == "calculated" and entry.get("delta", 0) > 0:
            calculated |= _units(shlex.split(entry["flags"]))
    used = set()
    for profile in start_context.PROFILES:
        used |= _units(reduction("grok", profile))
    assert used and used <= calculated, sorted(used - calculated)


def test_grok_table_leaves_out_the_flags_a_launcher_sets_or_that_remove_a_named_tool():
    for profile in start_context.PROFILES:
        tokens = reduction("grok", profile)
        assert "--no-plan" not in tokens and "--disallowed-tools" not in tokens and "--no-memory" not in tokens


def test_agy_is_unreducible_because_every_probed_flag_calculates_no_saving():
    data = json.loads(FLAGS_JSON.read_text(encoding="utf-8"))
    agy = [e for e in data["entries"] if e["family"] == "agy"]
    assert agy and all(e["status"] == "calculated" and e["delta"] == 0 for e in agy)
    assert all(reduction("agy", p) == () for p in start_context.PROFILES)


def test_agy_unreducible_entry_quotes_the_calculated_base_cells():
    cells = json.loads(BASE_JSON.read_text(encoding="utf-8"))["cells"]
    for profile in start_context.PROFILES:
        cell = cells[f"agy/{profile}"]
        assert cell["status"] == "calculated" and str(cell["lo"]) in start_context.UNREDUCIBLE["agy"]


def test_agy_lean_home_omissions_and_unreducible_note():
    assert AGY_LEAN_HOME_OMISSIONS == ("GEMINI.md", "skills", "agents", "rules")
    note = start_context.UNREDUCIBLE["agy"]
    assert "20024" in note and "9971" in note
    assert "mcp_config.json" in note


@pytest.mark.parametrize("profile, has_example_retrieval_repo, expected", [
    ("relay", True, True),
    ("relay", False, True),
    ("read", True, False),
    ("read", False, True),
    ("code", True, False),
    ("code", False, True),
])
def test_agy_omits_mcp_matrix(profile, has_example_retrieval_repo, expected):
    assert agy_omits_mcp(profile, has_example_retrieval_repo=has_example_retrieval_repo) is expected


@pytest.mark.parametrize("bad_profile", ("admin", "", "none"))
def test_agy_omits_mcp_refuses_unknown_profile(bad_profile):
    with pytest.raises(ValueError, match="profile"):
        agy_omits_mcp(bad_profile, has_example_retrieval_repo=True)


@pytest.mark.parametrize("family", ("vibe", "mistral"))
@pytest.mark.parametrize("profile", start_context.PROFILES)
@pytest.mark.parametrize("tier", RESOLVABLE_MISTRAL_TIERS)
def test_vibe_depth_env_by_tier(family, profile, tier):
    assert depth_reduction_env(family, profile, tier) == VIBE_DEPTH_ENV
    assert depth_reduction(family, profile, tier) == ()


def test_vibe_depth_covers_every_resolvable_mistral_tier_and_nothing_above():
    for profile in start_context.PROFILES:
        for tier in RESOLVABLE_MISTRAL_TIERS:
            assert depth_reduction_env("mistral", profile, tier)
        for tier in (4, 5):
            assert depth_reduction_env("mistral", profile, tier) == ()
            assert depth_reduction("mistral", profile, tier) == ()


def test_vibe_depth_never_deepens_with_tier():
    for profile in start_context.PROFILES:
        for small, large in ((1, 2), (2, 3), (1, 3)):
            assert set(depth_reduction_env("mistral", profile, small)) >= set(depth_reduction_env("mistral", profile, large))
            assert set(depth_reduction("mistral", profile, small)) >= set(depth_reduction("mistral", profile, large))


@pytest.mark.parametrize("family", ("codex", "grok", "agy", "muse"))
def test_only_vibe_takes_a_depth(family):
    for profile in start_context.PROFILES:
        for tier in RESOLVABLE_MISTRAL_TIERS:
            assert depth_reduction(family, profile, tier) == ()
            assert depth_reduction_env(family, profile, tier) == ()


@pytest.mark.parametrize("tier", RESOLVABLE_MISTRAL_TIERS)
@pytest.mark.parametrize("profile", start_context.PROFILES)
def test_no_depth_unit_carries_a_guard_auth_sandbox_or_launcher_flag(profile, tier):
    tokens = [*depth_reduction("mistral", profile, tier),
              *(f"{k}={v}" for k, v in depth_reduction_env("mistral", profile, tier))]
    assert tokens
    for flag in FORBIDDEN:
        for token in tokens:
            assert flag not in token


def test_depth_words_do_not_repeat_or_fight_the_profile_env():
    for profile in start_context.PROFILES:
        base_keys = {key for key, _ in reduction_env("mistral", profile)}
        for tier in RESOLVABLE_MISTRAL_TIERS:
            keys = [key for key, _ in depth_reduction_env("mistral", profile, tier)]
            assert keys and len(keys) == len(set(keys)) and not base_keys & set(keys)


def test_depth_selection_is_byte_identical_for_the_same_tier_on_every_call():
    for profile in start_context.PROFILES:
        for tier in RESOLVABLE_MISTRAL_TIERS:
            argv = depth_reduction("mistral", profile, tier)
            env = depth_reduction_env("mistral", profile, tier)
            for _ in range(3):
                assert (depth_reduction("mistral", profile, tier), depth_reduction_env("mistral", profile, tier)) == (argv, env)


def test_unknown_depth_family_profile_or_tier_is_refused():
    with pytest.raises(ValueError, match="family"):
        depth_reduction("gemini", "code", 2)
    with pytest.raises(ValueError, match="profile"):
        depth_reduction_env("vibe", "none", 2)
    for tier in ("2", 2.0, None, True):
        with pytest.raises(ValueError, match="tier"):
            depth_reduction_env("vibe", "code", tier)


def test_workflow_mistral_stage_env_carries_the_tier_depth(tmp_path, monkeypatch):
    """run_agent resolves the tier once and adds the depth words; a re-run of the same tier
    spawns byte-identical argv and env (the per-run cache-consistency rule)."""
    seen = []
    reply = b'{"type": "message", "role": "assistant", "sessionId": "s", "content": [{"type": "text", "text": "PONG"}]}\n'

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append({"argv": list(argv), "env": env})
        stdout.write(reply)
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        child.wait()
        return child

    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow, "resolve_native_cli", lambda _family: "/bin/vibe")
    options = {"agentType": "coordinator:executor", "tier": 1}
    assert workflow.run_agent("do it", options, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend="mistral", parent_session_id="sid") == "PONG"
    call = seen[-1]
    for key, value in VIBE_DEPTH_ENV:
        assert call["env"].get(key) == value
    assert workflow.run_agent("do it", options, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend="mistral", parent_session_id="sid") == "PONG"
    assert seen[-1]["argv"] == call["argv"]
    assert seen[-1]["env"] == call["env"]


def test_workflow_mistral_stage_env_carries_the_depth_at_the_fallback_tier(tmp_path, monkeypatch):
    """An arm that names no tier resolves the fallback tier and still gets the depth lever."""
    seen = []
    reply = b'{"type": "message", "role": "assistant", "sessionId": "s", "content": [{"type": "text", "text": "PONG"}]}\n'

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append(env)
        stdout.write(reply)
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        child.wait()
        return child

    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow, "resolve_native_cli", lambda _family: "/bin/vibe")
    workflow.run_agent("do it", {"agentType": "coordinator:op-relay"}, repo_root=tmp_path,
                       artifact_dir=tmp_path / "art", backend="mistral", parent_session_id="sid")
    for key, value in VIBE_DEPTH_ENV:
        assert seen[-1].get(key) == value


def test_zero_mcp_shell_judges_keep_code_profile_and_vibe_muse_helpers():
    assert profile_for("coordinator:plan-coverage-checker") == "code"
    assert profile_for("coordinator:exit-criterion-judge") == "code"
    assert start_context.muse_isolation() == ()
    assert start_context.muse_isolation(enabled=True) == ("--no-session-log",)
    assert start_context.vibe_omits_mcp("relay", withheld=False) is True
    assert start_context.vibe_omits_mcp("read", withheld=True) is True
    assert start_context.vibe_omits_mcp("code", withheld=False) is False

