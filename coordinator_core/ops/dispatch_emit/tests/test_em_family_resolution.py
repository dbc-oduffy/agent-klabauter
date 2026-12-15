"""family_model and em_family: a pin outside the EM family never survives, and the family comes from the session."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import em_family as ef


@pytest.mark.parametrize("pin", ["zai-glm-5-3", "mistral-large-4", "gpt-6.2-sol", None, ""])
def test_claude_family_refuses_a_foreign_or_absent_pin(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) in ef.CLAUDE_EMITTABLE


@pytest.mark.parametrize("pin", ["opus", "sonnet", "haiku"])
def test_claude_family_keeps_its_own_alias_pin(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) == pin


@pytest.mark.parametrize("pin", ["fable", "mythos"])
def test_claude_family_never_emits_fable_or_mythos(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) in ef.CLAUDE_EMITTABLE


def test_claude_tier_above_opus_is_capped_to_opus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.agent_pipe.model_tiers.model_for_agent", lambda fam, agent: "fable")
    assert ef.family_model("claude", "x:y", None) == "opus"


def test_mistral_family_keeps_its_own_pin_and_drops_a_claude_one() -> None:
    own = ef.family_model("mistral", "coordinator:code-reviewer", None)
    assert own in ef._family_models("mistral")
    assert ef.family_model("mistral", "coordinator:code-reviewer", own) == own
    assert ef.family_model("mistral", "coordinator:code-reviewer", "opus") == own


def test_unknown_family_is_refused() -> None:
    with pytest.raises(ValueError):
        ef.family_model("zai", "coordinator:executor", None)


def test_em_family_is_claude_for_an_interactive_claude_em(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ef, "interactive_em_family", lambda root, sid=None: ("sid-1", "claude"))
    assert ef.em_family(tmp_path) == "claude"


def test_em_family_none_without_an_em_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ef, "interactive_em_family", lambda root, sid=None: None)
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {})
    assert ef.em_family(tmp_path) is None


def test_em_family_takes_no_override_parameter() -> None:
    with pytest.raises(TypeError):
        ef.em_family(Path("."), "mistral")  # type: ignore[call-arg]


def _codex_env(monkeypatch: pytest.MonkeyPatch, env: dict, principal: Principal, calls: list) -> None:
    from coordinator_core.ops.workflow_fire import authority
    monkeypatch.setattr(ef, "interactive_em_family", lambda root, sid=None: None)
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(env))
    monkeypatch.setattr(authority, "caller_principal", lambda *a: calls.append(a) or principal)


def test_em_family_codex_for_a_session_id_only_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    calls: list = []
    _codex_env(monkeypatch, {"CODEX_SESSION_ID": "s1"}, Principal("t1", "em", {"CODEX_THREAD_ID": "t1"}), calls)
    assert ef.em_family(tmp_path) == "codex"


@pytest.mark.parametrize("principal_args", [("", "unknown", {}), ("t1", "worker", {"CODEX_THREAD_ID": "t1"}),
                                            ("t2", "em", {"CODEX_THREAD_ID": "t1"})])
def test_em_family_none_for_an_unresolved_codex_caller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, principal_args) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    _codex_env(monkeypatch, {"CODEX_SESSION_ID": "s1"}, Principal(*principal_args), [])
    assert ef.em_family(tmp_path) is None


@pytest.mark.parametrize(("extra", "native_role", "family"), [
    ({}, "em", "codex"),
    ({}, "worker", None),
    ({"COORDINATOR_SESSION_ID": "different"}, "em", None),
    ({"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": "invalid"}, "em", None),
])
def test_warm_native_codex_family_with_carried_identity(tmp_path, monkeypatch, extra, native_role, family):
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.warm.entry_seam import per_request_state

    thread = "00000000-0000-4000-8000-000000000001"
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(
        thread, native_role, {"CODEX_THREAD_ID": thread},
    ))
    with per_request_state(env={"CODEX_THREAD_ID": thread, **extra}, session_id=thread,
                           warm_served=True, isolated=False):
        assert ef.em_family(tmp_path) == family


@pytest.mark.parametrize(("provider", "role", "family"), [
    ("codex", "em", "codex"),
    ("claude", "em", "claude"),
    ("codex", "worker", None),
])
def test_warm_mixed_host_markers_keep_the_registered_family(tmp_path, monkeypatch, provider, role, family):
    from coordinator_core.session import host_session_registry
    from coordinator_core.warm.entry_seam import per_request_state

    thread = "00000000-0000-4000-8000-000000000001"
    row = {"session_id": thread, "provider": provider, "role": role}
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: row if sid == thread else None)
    with per_request_state(env={"CODEX_THREAD_ID": thread, "CLAUDECODE": "1"}, session_id=thread,
                           warm_served=True, isolated=False):
        assert ef.em_family(tmp_path) == family


def test_em_family_without_codex_vars_never_asks_caller_principal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    calls: list = []
    _codex_env(monkeypatch, {}, Principal("t1", "em", {"CODEX_THREAD_ID": "t1"}), calls)
    assert ef.em_family(tmp_path) is None and calls == []


def _synth_env(monkeypatch: pytest.MonkeyPatch, env: dict, principal: Principal) -> None:
    _codex_env(monkeypatch, env, principal, [])
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.headless_em_grant.headless_em_grant_matches", lambda *a, **k: False)


def test_em_family_codex_for_a_native_em_under_a_synthesized_session_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    env = {"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1"}
    _synth_env(monkeypatch, env, Principal("t1", "em", dict(env)))
    assert ef.em_family(tmp_path) == "codex"


@pytest.mark.parametrize("env,principal_args", [
    ({"COORDINATOR_SESSION_ID": "synth", "CODEX_THREAD_ID": "t1"}, ("t1", "em", {"CODEX_THREAD_ID": "t1"})),
    ({"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1"}, ("t1", "worker", {"CODEX_THREAD_ID": "t1"})),
    ({"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1"}, ("t2", "em", {"CODEX_THREAD_ID": "t1"})),
    ({"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1"}, ("t1", "unknown", {"CODEX_THREAD_ID": "t1"})),
    ({"COORDINATOR_SESSION_ID": "t1"}, ("t1", "em", {})),
])
def test_em_family_none_when_the_native_equality_fails_under_a_session_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env, principal_args) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    _synth_env(monkeypatch, env, Principal(*principal_args))
    assert ef.em_family(tmp_path) is None


def test_em_family_headless_claim_without_a_matching_grant_stays_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV
    env = {"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1", HEADLESS_EM_TOKEN_ENV: "tok"}
    _synth_env(monkeypatch, env, Principal("t1", "em", dict(env)))
    assert ef.em_family(tmp_path) is None


def test_em_family_a_matching_headless_grant_keeps_its_family(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    env = {"COORDINATOR_SESSION_ID": "t1", "CODEX_THREAD_ID": "t1"}
    _synth_env(monkeypatch, env, Principal("t1", "em", dict(env)))
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.headless_em_grant.headless_em_grant_matches",
                        lambda e, sid, family=None: family == "claude")
    assert ef.em_family(tmp_path) == "claude"


def test_em_family_headless_caller_without_grant_or_native_thread_is_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    _synth_env(monkeypatch, {"COORDINATOR_SESSION_ID": "synth"}, Principal("synth", "em", {}))
    assert ef.em_family(tmp_path) is None


@pytest.mark.parametrize(("extra", "native_role", "family"), [
    ({}, "em", "codex"),
    ({}, "worker", None),
    ({"COORDINATOR_SESSION_ID": "different"}, "em", None),
    ({"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": "invalid"}, "em", None),
])
def test_warm_native_codex_family_with_carried_identity(tmp_path, monkeypatch, extra, native_role, family):
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.warm.entry_seam import per_request_state

    thread = "00000000-0000-4000-8000-000000000001"
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(
        thread, native_role, {"CODEX_THREAD_ID": thread},
    ))
    with per_request_state(env={"CODEX_THREAD_ID": thread, **extra}, session_id=thread,
                           warm_served=True, isolated=False):
        assert ef.em_family(tmp_path) == family


def _mixed(monkeypatch: pytest.MonkeyPatch, env: dict, principal, row) -> None:
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(env))
    monkeypatch.setattr(authority, "caller_principal", lambda *a: principal)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid, directory=None: row)
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.headless_em_grant.headless_em_grant_matches", lambda *a, **k: False)


_BOTH = {"CLAUDECODE": "1", "CODEX_THREAD_ID": "t1"}


def test_registered_codex_em_with_claudecode_stays_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    _mixed(monkeypatch, _BOTH, Principal("t1", "em", dict(_BOTH)), {"provider": "codex", "session_id": "t1"})
    assert ef.interactive_em_family(tmp_path) == ("t1", "codex")
    assert ef.em_family(tmp_path) == "codex"
    assert ef.mixed_markers_unresolved(tmp_path) is None


def test_claude_em_without_a_registry_row_stays_claude(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    env = {"CLAUDECODE": "1"}
    _mixed(monkeypatch, env, Principal("c1", "em", dict(env)), None)
    assert ef.interactive_em_family(tmp_path) == ("c1", "claude")
    assert ef.em_family(tmp_path) == "claude"
    assert ef.mixed_markers_unresolved(tmp_path) is None


@pytest.mark.parametrize("role", ["worker", "unknown"])
def test_non_em_caller_with_claudecode_stays_unresolved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    env = {"CLAUDECODE": "1"}
    _mixed(monkeypatch, env, Principal("c1", role, dict(env)), None)
    assert ef.interactive_em_family(tmp_path) is None
    assert ef.em_family(tmp_path) is None


def test_unregistered_mixed_markers_resolve_nothing_and_name_the_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.authority import Principal
    _mixed(monkeypatch, _BOTH, Principal("c1", "em", dict(_BOTH)), None)
    assert ef.interactive_em_family(tmp_path) is None
    assert ef.em_family(tmp_path) is None
    assert ef.mixed_markers_unresolved(tmp_path) == ef.MIXED_MARKERS_REFUSAL
    assert ef.MIXED_MARKERS_REFUSAL.startswith("mixed-host-markers")


def test_engine_ask_submit_refuses_unregistered_mixed_markers_and_binds_registered_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import engine_ask_submit as eas
    from coordinator_core.ops.workflow_fire.authority import Principal

    _mixed(monkeypatch, _BOTH, Principal("c1", "em", dict(_BOTH)), None)
    refused = eas._engine_ask_submit({"ask": "x"}, tmp_path)
    assert refused["refused"] == "bad-request" and refused["reason"] == ef.MIXED_MARKERS_REFUSAL

    _mixed(monkeypatch, _BOTH, Principal("t1", "em", dict(_BOTH)), {"provider": "codex", "session_id": "t1"})
    bound = eas._with_bound_identity({"ask": "x", "session_id": "t1"}, tmp_path)
    assert bound["caller"] == "codex-em"
    assert eas._engine_ask_submit({"ask": "x"}, tmp_path).get("reason") != ef.MIXED_MARKERS_REFUSAL
