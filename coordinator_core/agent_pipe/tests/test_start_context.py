"""start_context: profile_for, the reduction table, and its provenance in flags.json."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import start_context
from coordinator_core.agent_pipe.start_context import profile_for, reduction, reduction_env
from coordinator_core.codex_runner import workflow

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
VIBE_CODE = ("--enabled-tools", "bash", "--enabled-tools", "read_file",
             "--enabled-tools", "write_file", "--enabled-tools", "edit",
             "--enabled-tools", "search_replace")
VIBE_RELAY = ("--enabled-tools", "bash", "--enabled-tools", "read_file")


def test_relay_set_equals_the_workflow_invoke_only_set():
    assert start_context.RELAY_AGENT_TYPES == workflow._INVOKE_ONLY_AGENT_TYPES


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
    assert reduction("muse", profile) == ("--disable-web-tools",)


def test_muse_never_takes_the_toolless_preset():
    for profile in start_context.PROFILES:
        assert "--preset" not in reduction("muse", profile)


@pytest.mark.parametrize("profile, argv", [("relay", VIBE_RELAY), ("read", VIBE_CODE), ("code", VIBE_CODE)])
def test_vibe_argv_per_profile(profile, argv):
    assert reduction("vibe", profile) == argv
    assert reduction("mistral", profile) == argv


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
    assert {f: b for f, b in start_context.BASIS.items()} == {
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
    posix = (reduction(family, profile), reduction_env(family, profile))
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("sys.platform", "win32")
    assert (reduction(family, profile), reduction_env(family, profile)) == posix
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
    assert used
    assert used <= saved, sorted(used - saved)
