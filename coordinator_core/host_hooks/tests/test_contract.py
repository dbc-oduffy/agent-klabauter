"""Pins the host-neutral hook contract against the coordinator-content-repo research at 856b1d1f46.

Falsifier, read before writing contract.py. Quoted lines:

agy -- docs/research/2026-11-04-peer-hook-surfaces/agy.md
  session field: "`conversationId` (string): Unique UUID of the conversation session"
  tool shape:    "`toolCall` (object): `name` ... `args` ... (for shell commands: `{"CommandLine": "..."}`"
  cwd source:    "`workspacePaths` (array of strings): Absolute paths of active workspaces"
  deny shape:    "The hook outputs `{"decision": "deny", "reason": "<explanation>"}`."
  ask:           "`\"ask\"`: Prompt user for confirmation (respects \"Always Allow\" cache)."
  no verdict:    "outputs invalid JSON (or an empty JSON object `{}` omitting the required `decision`
                  field), the tool call is denied" -- so agy's neutral answer is `ask`, never `{}`.

Codex -- docs/research/2026-11-04-doe-doctrine-codex/install-mechanics.md § Hook map
  deny shape:    "emit `permissionDecision: \"deny\"` with a reason"
  ask:           "`ask` and several older fields are parsed without providing the expected effect."
  no verdict:    "A callback failure or malformed response can continue the operation" -- `{}` continues.
  tool shape:    "Shell and patch inputs use `tool_input.command`"

GAP, reported to the EM: install-mechanics.md does not name Codex's session field or print `{}` as
the no-verdict response. `session_id` is the plan's assertion (and the Claude-compatible payload
key); nothing in the cited sources contradicts it, so it is built as specified.
"""
from __future__ import annotations

import dataclasses

import pytest

from coordinator_core.host_hooks.contract import (
    Adapter,
    HOST_GROK,
    HOSTS,
    HostEvent,
    neutral_fallback,
    worker_env_agent_id,
)


@pytest.mark.parametrize("flag", [None, "", "  ", "0", "FALSE", "no"])
def test_worker_flag_excludes_blank_and_false_values(flag):
    env = {} if flag is None else {"COORDINATOR_AGENT_WORKER": flag}
    assert worker_env_agent_id("session", env) == ""


@pytest.mark.parametrize("flag", ["1", " YES ", "TrUe", "codex", "agy", "junk"])
def test_worker_flag_accepts_truthy_values(flag):
    assert worker_env_agent_id("session", {"COORDINATOR_AGENT_WORKER": flag}) == "session"


@pytest.mark.parametrize("signal", [{"COORDINATOR_AGENT_ROLE": "reviewer"},
                                    {"COORDINATOR_PARENT_SESSION_ID": "parent"}])
def test_false_worker_flag_does_not_override_identity(signal):
    assert worker_env_agent_id("session", {"COORDINATOR_AGENT_WORKER": "false", **signal}) == "session"


def test_host_event_is_frozen_with_payload_session() -> None:
    ev = HostEvent("codex", "PreToolUse", "s-1", "Bash", {"command": "ls"}, "/w")
    assert ev.session_id == "s-1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        ev.session_id = "other"  # type: ignore[misc]


def test_neutral_fallback_codex_is_empty_object() -> None:
    assert neutral_fallback("codex") == {}


def test_neutral_fallback_agy_allows_and_is_never_empty() -> None:
    fb = neutral_fallback("agy")
    assert fb["decision"] == "allow"
    assert "guard did not run" in fb["reason"]


def test_grok_is_a_host_and_its_neutral_fallback_is_empty_object() -> None:
    assert "grok" in HOSTS
    assert HOST_GROK == "grok"
    assert neutral_fallback("grok") == {}
    neutral_fallback("grok")["x"] = 1
    assert neutral_fallback("grok") == {}


def test_muse_and_mistral_are_hosts_with_an_empty_object_neutral_fallback() -> None:
    from coordinator_core.install.host_registry import REGISTRY

    assert {"muse", "mistral"} <= set(HOSTS)
    assert set(HOSTS) == {s.id for s in REGISTRY if s.foreign}
    for host in ("muse", "mistral"):
        assert neutral_fallback(host) == {}
        neutral_fallback(host)["x"] = 1
        assert neutral_fallback(host) == {}


def test_claude_is_not_a_host() -> None:
    assert "claude" not in HOSTS


def test_host_constants_are_registry_foreign_ids() -> None:
    from coordinator_core.host_hooks.contract import HOST_AGY, HOST_CODEX

    assert {HOST_CODEX, HOST_AGY, HOST_GROK} <= set(HOSTS)


def test_neutral_fallback_returns_fresh_dict() -> None:
    a = neutral_fallback("codex")
    a["x"] = 1
    assert neutral_fallback("codex") == {}


def test_neutral_fallback_unknown_host_refuses() -> None:
    with pytest.raises(ValueError):
        neutral_fallback("claude")


def test_adapter_protocol_accepts_conforming_class_and_rejects_other() -> None:
    class Good:
        def adapt_event(self, payload) -> HostEvent:
            return HostEvent("codex", "PreToolUse", payload["session_id"])

        def render(self, host_event, verdict):
            return {}

    class Bad:
        def adapt_event(self, payload) -> None:
            return None

    assert isinstance(Good(), Adapter)
    assert not isinstance(Bad(), Adapter)
    assert Good().adapt_event({"session_id": "s"}).session_id == "s"
