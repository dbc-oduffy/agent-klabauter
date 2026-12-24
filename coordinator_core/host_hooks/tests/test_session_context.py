"""Role/lifecycle behavior, using the actual doctrine adapter and hook envelopes."""
from pathlib import Path

import pytest

from coordinator_core.host_hooks import session_context
from coordinator_core.session.agent_role import classify

SID = "00000000-0000-4000-8000-000000000001"
BASE = {"hook_event_name":"SessionStart", "session_id":SID, "source":"startup"}
@pytest.fixture
def plugin_root():
    from coordinator_core.content_root import read_content_root
    import os
    root = Path(os.environ.get("COORDINATOR_TEST_DOCTRINE_ROOT") or read_content_root())
    # Probe through the loader itself, so the skip and the loader agree on every
    # supported layout (a hand-rolled published-layout probe once hid the nested miss).
    try:
        session_context.load_adapter(root)
    except ValueError:
        pytest.skip('doctrine root lacks Codex context adapter')
    return root


@pytest.mark.parametrize('layout', ['hooks/scripts', 'coordinator/hooks/scripts'])
def test_adapter_loads_from_published_and_authoring_layouts(tmp_path, layout):
    adapter = tmp_path / layout / 'codex-session-context.py'
    adapter.parent.mkdir(parents=True)
    adapter.write_text('MARK = 1', encoding='utf-8')
    assert session_context.load_adapter(tmp_path).MARK == 1


def test_missing_adapter_names_both_probed_paths(tmp_path):
    with pytest.raises(ValueError, match='coordinator'):
        session_context.load_adapter(tmp_path)


@pytest.mark.parametrize('role', ['worker','workflow-agent','reviewer','unknown'])
def test_explicit_non_em_roles_do_not_inherit_human_em_context(tmp_path, role, plugin_root):
    payload = {**BASE, 'cwd':str(tmp_path)}
    result = session_context.context(payload, {'COORDINATOR_AGENT_ROLE':role}, plugin_root=plugin_root,
                                     observed={'native_main':True,'exec_worker':False})
    text = result['hookSpecificOutput']['additionalContext']
    assert 'You are the human-facing EM' not in text
    assert 'Coordinator audience: '+role in text


def test_verified_native_main_receives_codex_engine_authority(tmp_path, plugin_root):
    result = session_context.context({**BASE, 'cwd':str(tmp_path)}, {}, plugin_root=plugin_root,
                                     observed={'native_main':True,'exec_worker':False})
    text = result['hookSpecificOutput']['additionalContext']
    assert 'You are the human-facing EM' in text
    assert 'A PM quotation or query log is optional' in text
    assert 'goes through the engine first' not in text
    assert 'Workflow({' not in text


def test_subagent_parent_id_never_becomes_em(tmp_path, plugin_root):
    payload = {**BASE, 'hook_event_name':'SubagentStart', 'agent_id':'child', 'cwd':str(tmp_path)}
    result = session_context.context(payload, {'COORDINATOR_AGENT_ROLE':'em'}, plugin_root=plugin_root,
                                     observed={'native_main':True,'exec_worker':False})
    assert result['hookSpecificOutput']['hookEventName'] == 'SubagentStart'
    assert 'You are the human-facing EM' not in result['hookSpecificOutput']['additionalContext']
    assert payload['session_id'] == SID


@pytest.fixture
def stub_root(tmp_path):
    adapter = tmp_path / 'hooks' / 'scripts' / 'codex-session-context.py'
    adapter.parent.mkdir(parents=True)
    adapter.write_text('def is_unreal(p):\n    return False\ndef render_context(p, role, route):\n    return "audience: " + role\n', encoding='utf-8')
    return tmp_path


def _row(monkeypatch, role, sid=SID):
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(host_session_registry, 'lookup', lambda s, *a: {'session_id': sid, 'role': role})


@pytest.mark.parametrize('role', ['worker', 'reviewer', 'workflow-agent'])
def test_retained_worker_row_is_a_worker_at_session_start(tmp_path, stub_root, monkeypatch, role):
    _row(monkeypatch, role)
    result = session_context.context({**BASE, 'cwd': str(tmp_path)}, {}, plugin_root=stub_root,
                                     observed={'native_main': False, 'exec_worker': False})
    assert result['hookSpecificOutput']['additionalContext'] == 'audience: ' + role


def test_row_never_yields_em_and_explicit_marker_wins(tmp_path, stub_root, monkeypatch):
    payload = {**BASE, 'cwd': str(tmp_path)}
    observed = {'native_main': False, 'exec_worker': False}
    _row(monkeypatch, 'em')
    assert session_context.retained_role(payload, {}, 'unknown') == 'unknown'
    _row(monkeypatch, 'worker')
    assert session_context.retained_role(payload, {'COORDINATOR_AGENT_ROLE': 'unknown'}, 'unknown') == 'unknown'
    assert session_context.retained_role(payload, {}, 'em') == 'em'
    _row(monkeypatch, 'worker', sid='someone-else')
    assert session_context.retained_role(payload, {}, 'unknown') == 'unknown'
    text = session_context.context(payload, {}, plugin_root=stub_root, observed=observed)['hookSpecificOutput']['additionalContext']
    assert text == 'audience: unknown'


def test_private_startup_provenance_covers_only_the_role_segment(monkeypatch):
    import hashlib
    from types import SimpleNamespace

    body = "EM rôle"
    text = f"Préface\n\n{body}\n\nStartup suffix"
    adapter = SimpleNamespace(
        managed_em_role=lambda _payload: body,
        is_unreal=lambda _payload: False,
        render_context=lambda _payload, _role, _route: text,
    )
    monkeypatch.setattr(session_context, "load_adapter", lambda *_: adapter)
    monkeypatch.setattr(session_context, "native_child_steer",lambda *_: "Engine suffix")
    observed = {"native_main": True, "exec_worker": False}
    explicit_role = {"COORDINATOR_AGENT_ROLE": "em"}
    normal = session_context.context(BASE, explicit_role, observed=observed)["hookSpecificOutput"]
    assert normal == {"hookEventName": "SessionStart", "additionalContext": text + "\n\nEngine suffix"}
    private = session_context.context(
        {**BASE, "coordinator_managed_context": "em-role-v1"}, explicit_role, observed=observed,
    )["hookSpecificOutput"]
    assert private == {**normal, "coordinatorEmRole": {
        "offset": len("Préface\n\n".encode()), "length": len(body.encode()),
        "sha256": hashlib.sha256(body.encode()).hexdigest(),
    }}


@pytest.mark.parametrize("role,event,text,segment", [
    ("worker", "UserPromptSubmit", "body", "body"),
    ("em", "PostToolUse", "body", "body"),
    ("em", "SessionStart", "body body", "body"),
    ("em", "UserPromptSubmit", "body\nother context", "body"),
    ("em", "UserPromptSubmit", "body", None),
])
def test_private_provenance_is_conservative(role, event, text, segment):
    from types import SimpleNamespace

    payload = {"hook_event_name": event, "coordinator_managed_context": "em-role-v1"}
    adapter = SimpleNamespace(managed_em_role=lambda _payload: segment)
    assert session_context.hook_context_output(payload, role, text, adapter) == {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": text},
    }
