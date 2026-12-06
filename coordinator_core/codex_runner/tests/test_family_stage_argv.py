"""Family-stage codex argv: the unrestricted builder keeps its pin; the scoped builder never bypasses."""
from __future__ import annotations

import json

import pytest

from coordinator_core.codex_runner.resolve import codex_family_stage_argv, codex_scoped_stage_argv

BYPASS = "--dangerously-bypass-approvals-and-sandbox"


def test_family_stage_argv_carries_bypass_and_no_sandbox_flag() -> None:
    argv = codex_family_stage_argv(["node", "codex.js"], "--ephemeral", "-o", "last.txt", "-")
    assert argv == ["node", "codex.js", "exec", "--json", BYPASS, "--ephemeral", "-o", "last.txt", "-"]
    assert "--sandbox" not in argv and "workspace-write" not in argv and "read-only" not in argv


def test_family_stage_argv_with_no_tail_is_the_default_shape() -> None:
    assert codex_family_stage_argv(["codex"]) == ["codex", "exec", "--json", BYPASS]


def test_scoped_argv_is_workspace_write_with_exactly_the_given_roots() -> None:
    roots = ["/work tree", "/work tree/scratch/codex-tmp"]
    argv = codex_scoped_stage_argv(["node", "codex.js"], roots, "--ephemeral", "-")
    assert argv[:7] == ["node", "codex.js", "exec", "--json", "--sandbox", "workspace-write", "-c"]
    assert argv[7] == "sandbox_workspace_write.writable_roots=" + json.dumps(roots)
    assert argv[8:] == ["-c", "project_doc_max_bytes=0", "--ephemeral", "-"]
    assert BYPASS not in argv


def test_scoped_argv_roots_round_trip_as_a_toml_string_array() -> None:
    tomllib = pytest.importorskip("tomllib")
    roots = ["a\\b", "/x/y z"]
    value = codex_scoped_stage_argv(["codex"], roots)[6].split("=", 1)[1]
    assert tomllib.loads(f"r = {value}")["r"] == roots


def test_scoped_argv_refuses_no_roots() -> None:
    with pytest.raises(ValueError):
        codex_scoped_stage_argv(["codex"], [])


_PROFILE_AGENT = {"relay": "coordinator:op-relay", "read": "coordinator:code-reviewer", "code": "coordinator:executor"}


@pytest.mark.parametrize("profile", ["relay", "read", "code"])
def test_grok_stage_argv_is_exactly_the_kept_flags_plus_the_table_entry(
    tmp_path, monkeypatch: pytest.MonkeyPatch, profile: str,
) -> None:
    from coordinator_core.agent_pipe import start_context
    from coordinator_core.codex_runner import workflow

    monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok-x"])
    agent = _PROFILE_AGENT[profile]
    table = list(start_context.reduction("grok", profile))
    assert table
    argv = workflow._family_argv("grok", tmp_path, agent, model="m", effort="low")
    allows = [flag for i, tok in enumerate(argv) if tok == "--allow" for flag in ("--allow", argv[i + 1])]
    assert argv == [
        "/bin/grok-x", "--prompt-file", str(tmp_path / "prompt.txt"), "--output-format", "json",
        "--permission-mode", "acceptEdits" if profile == "relay" else "bypassPermissions", *allows,
        "--no-subagents", "--no-auto-update", *table, "--model", "m", "--reasoning-effort", "low",
    ]
    from coordinator_core.codex_runner import grok

    assert allows and not set(grok.FORBIDDEN_FLAGS) & set(argv)
    monkeypatch.setitem(start_context._ARGV, ("grok", profile), ())
    assert workflow._family_argv("grok", tmp_path, agent, model="m", effort="low") != argv


@pytest.mark.parametrize("profile", ["relay", "read", "code"])
def test_agy_stage_argv_is_exactly_the_kept_flags_plus_the_table_entry(
    tmp_path, monkeypatch: pytest.MonkeyPatch, profile: str,
) -> None:
    from coordinator_core.agent_pipe import start_context
    from coordinator_core.codex_runner import workflow

    monkeypatch.setattr(workflow, "resolve_agy", lambda: ["/bin/agy-x"])
    agent = _PROFILE_AGENT[profile]
    kept = ["/bin/agy-x", "--input-format", "stream-json", "--output-format", "stream-json", "-p=",
            "--dangerously-skip-permissions", "--disable-slash-commands", "--model", "m", "--effort", "low", "--log-file", str(tmp_path / "agy.log")]
    assert workflow._family_argv("agy", tmp_path, agent, model="m", effort="low") == [
        *kept, *start_context.reduction("agy", profile)]
    monkeypatch.setitem(start_context._ARGV, ("agy", profile), ("--probe-flag", "v"))
    assert workflow._family_argv("agy", tmp_path, agent, model="m", effort="low") == [*kept, "--probe-flag", "v"]
