"""An empty structured reply gets exactly one re-ask, then a typed StructuredReplyInvalid with next_action."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow

_SCHEMA = {'type': 'object', 'properties': {'a': {'type': 'integer'}}, 'required': ['a']}


@pytest.fixture(autouse=True)
def _agy_home(tmp_path, monkeypatch):
    (Path.home() / '.gemini' / 'antigravity-cli' / 'brain').mkdir(parents=True)
    monkeypatch.setenv('COORDINATOR_SCRATCH_ROOT_PIN', str(tmp_path / 'agy-scratch'))
    (tmp_path / 'local-app-data').mkdir()
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local-app-data'))


def _agy(response: str) -> str:
    return json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': response}})


def _grok(text: str) -> str:
    return json.dumps({'text': text, 'stopReason': 'end_turn'})


def _stub(monkeypatch: pytest.MonkeyPatch, replies: list[str]) -> list[str]:
    prompts: list[str] = []

    def fake_run(argv, prompt, *, stdout, stderr, **kwargs) -> SimpleNamespace:
        prompts.append(prompt)
        stdout.write(replies[min(len(prompts), len(replies)) - 1].encode())
        return SimpleNamespace(pid=7, returncode=0)

    monkeypatch.setattr(workflow, '_run_admitted', fake_run)
    monkeypatch.setattr(workflow, 'resolve_grok', lambda: ['/bin/grok-x'])
    monkeypatch.setattr(workflow, 'resolve_agy', lambda: ['/bin/agy-x'])
    return prompts


def _run(tmp_path: Path, backend: str) -> object:
    return workflow.run_agent('do the stage', {'schema': _SCHEMA}, repo_root=tmp_path,
                              artifact_dir=tmp_path / 'art', backend=backend, parent_session_id='sid')


@pytest.mark.parametrize('backend,make', [('agy', _agy), ('grok', _grok)])
def test_two_empty_replies_raise_typed_with_next_action_after_exactly_one_reask(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend, make) -> None:
    calls = _stub(monkeypatch, [make(''), make('')])
    with pytest.raises(workflow.StructuredReplyInvalid) as failure:
        _run(tmp_path, backend)
    assert len(calls) == 2
    message = str(failure.value)
    assert message.startswith('structured_reply_invalid:')
    assert 'next_action:' in message and 'empty structured reply' in message
    assert (tmp_path / 'art' / 'reply-reask').is_dir()


@pytest.mark.parametrize('backend,make', [('agy', _agy), ('grok', _grok)])
def test_empty_then_valid_reply_returns_the_value_and_writes_result(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend, make) -> None:
    calls = _stub(monkeypatch, [make(''), make('{"a": 4}')])
    assert _run(tmp_path, backend) == {'a': 4}
    assert len(calls) == 2
    assert 'do the stage' in (tmp_path / 'art' / 'reply-reask' / 'prompt.txt').read_text()
    assert json.loads((tmp_path / 'art' / 'result.json').read_text()) == {'a': 4}


def test_non_empty_invalid_reply_keeps_its_own_repair_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub(monkeypatch, [_agy('{"a": "x"}'), _agy('{"a": "x"}')])
    with pytest.raises(workflow.AgentFailed, match='one repair re-ask also failed'):
        _run(tmp_path, 'agy')
    assert len(calls) == 2


def test_reply_without_schema_is_not_reasked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub(monkeypatch, [_agy('')])
    with pytest.raises(workflow.AgentFailed):
        workflow.run_agent('do it', {}, repo_root=tmp_path, artifact_dir=tmp_path / 'art',
                           backend='agy', parent_session_id='sid')
    assert len(calls) == 1
