"""MCP serving proof, not source-folder guessing, controls the UE solution label."""
import json
import time
import urllib.error

import pytest

from coordinator_core.host_hooks import session_context
from coordinator_core.host_hooks.ue_route import REQUIRED_TOOLS, probe_example_retrieval_repo
from pathlib import Path


def test_configured_connected_tools_and_serving_addon_are_required(tmp_path: Path) -> None:
    config=tmp_path/'config.toml';config.write_text('[mcp_servers.project-rag]\nurl="http://localhost/mcp"\n')
    calls=[]
    class Response:
        headers={}
        def __init__(self, value) -> None:self.value=value
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,*args) -> bytes:return json.dumps(self.value).encode()
    def open(request,timeout):
        msg=json.loads(request.data);calls.append(msg['method'])
        if msg['method']=='tools/list':return Response({'result':{'tools':[{'name':n} for n in REQUIRED_TOOLS['project-rag']]}})
        if msg['method']=='tools/call':return Response({'result':{'structuredContent':{'engine_queryable':True,'source_root_path':'serve/addons/example-retrieval-repo-ue-addon/pinned/data'}}})
        return Response({'result':{}})
    assert probe_example_retrieval_repo(config_path=config,opener=open)['ready']
    assert calls==['initialize','notifications/initialized','tools/list','tools/call']


def test_installed_or_configured_without_serving_route_is_unverified(tmp_path: Path) -> None:
    config=tmp_path/'config.toml';config.write_text('[mcp_servers.project-rag]\nurl="http://localhost/mcp"\n')
    def offline(*args,**kwargs):raise TimeoutError('offline')
    assert probe_example_retrieval_repo(config_path=config,opener=offline)['ready'] is False
    assert probe_example_retrieval_repo(config_path=tmp_path/'missing')['ready'] is False


def test_exhausted_probe_budget_performs_no_network(tmp_path: Path) -> None:
    config = tmp_path / 'config.toml'
    config.write_text('[mcp_servers.project-rag]\nurl="http://localhost/mcp"\n')
    ticks = iter([0, 1])
    def forbidden(*args, **kwargs):
        raise AssertionError('network after budget exhausted')
    result = probe_example_retrieval_repo(config_path=config, budget=0.2, clock=lambda:next(ticks), opener=forbidden)
    assert result['ready'] is False and result['reason'] == 'budget_exhausted'
    assert result['verdict'] == 'unverified'
    assert result['stage'] == 'initialize' and result['error_type'] == 'TimeoutError'


class _Response:
    headers = {}
    def __init__(self, value) -> None: self.value = value
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, *args) -> bytes: return json.dumps(self.value).encode()


def _route_config(tmp_path: Path) -> Path:
    config = tmp_path / 'config.toml'
    config.write_text('[mcp_servers.project-rag]\nurl="http://localhost/mcp"\n')
    return config


def _slow_status_opener(pause: float):
    def open(request, timeout):
        method = json.loads(request.data)['method']
        if method == 'tools/call':
            time.sleep(timeout)
            raise TimeoutError('timed out')
        time.sleep(pause)
        if method == 'tools/list':
            return _Response({'result': {'tools': [{'name': n} for n in REQUIRED_TOOLS['project-rag']]}})
        return _Response({'result': {}})
    return open


def test_slow_fourth_call_is_unverified_not_unavailable(tmp_path: Path) -> None:
    result = probe_example_retrieval_repo(config_path=_route_config(tmp_path), opener=_slow_status_opener(0.03))
    assert result['ready'] is False and result['verdict'] == 'unverified'
    assert result['reason'] in {'budget_exhausted', 'transport_timeout'}
    assert result['stage'] == 'engine_domain_status'


def test_client_side_url_timeout_is_unverified(tmp_path: Path) -> None:
    def open(*args, **kwargs): raise urllib.error.URLError(TimeoutError('timed out'))
    result = probe_example_retrieval_repo(config_path=_route_config(tmp_path), opener=open)
    assert result['verdict'] == 'unverified' and result['reason'] == 'transport_timeout'


def test_connection_failure_and_refusals_stay_unavailable(tmp_path: Path) -> None:
    config = _route_config(tmp_path)
    def refused(*args, **kwargs): raise urllib.error.URLError(ConnectionRefusedError('refused'))
    result = probe_example_retrieval_repo(config_path=config, opener=refused)
    assert result['ready'] is False and result['verdict'] == 'unavailable'
    assert result['reason'] == 'transport_unavailable'
    def http_500(*args, **kwargs): raise urllib.error.HTTPError('http://localhost/mcp', 500, 'x', {}, None)
    assert probe_example_retrieval_repo(config_path=config, opener=http_500)['verdict'] == 'unavailable'
    rejected = probe_example_retrieval_repo(config_path=config, opener=lambda *a, **k: _Response({'error': {'code': -1}}))
    assert rejected['verdict'] == 'unavailable' and rejected['reason'] == 'mcp_request_rejected'
    assert probe_example_retrieval_repo(config_path=tmp_path / 'missing')['verdict'] == 'unavailable'


def test_ready_probe_carries_ready_verdict(tmp_path: Path) -> None:
    def open(request, timeout):
        method = json.loads(request.data)['method']
        if method == 'tools/list':
            return _Response({'result': {'tools': [{'name': n} for n in REQUIRED_TOOLS['project-rag']]}})
        if method == 'tools/call':
            return _Response({'result': {'structuredContent': {'engine_queryable': True, 'source_root_path': 'x/example-retrieval-repo-ue-addon/y'}}})
        return _Response({'result': {}})
    assert probe_example_retrieval_repo(config_path=_route_config(tmp_path), opener=open)['verdict'] == 'ready'


def test_spent_budget_skips_the_status_call(tmp_path: Path) -> None:
    now = [0.0]
    calls = []
    def open(request, timeout):
        method = json.loads(request.data)['method']
        calls.append(method)
        now[0] += 0.19 if method == 'tools/list' else 0.0
        if method == 'tools/list':
            return _Response({'result': {'tools': [{'name': n} for n in REQUIRED_TOOLS['project-rag']]}})
        return _Response({'result': {}})
    result = probe_example_retrieval_repo(config_path=_route_config(tmp_path), clock=lambda: now[0], opener=open)
    assert 'tools/call' not in calls
    assert result['verdict'] == 'unverified' and result['reason'] == 'budget_exhausted'


@pytest.mark.deliberate_wall_clock(reason="the probed server answers slowly; the hook must not wait long for it")
def test_hook_renders_unverified_route_as_call_directly_within_latency_budget(tmp_path: Path) -> None:
    adapter = tmp_path / 'hooks' / 'scripts' / 'codex-session-context.py'
    adapter.parent.mkdir(parents=True)
    adapter.write_text('def is_unreal(p):\n    return True\n'
                       'def render_context(p, role, route=None):\n'
                       '    return "UE retrieval route not verified for this launch. Report the unavailable route to the operator and example-retrieval-repo/UE owners; do not substitute training recall."\n',
                       encoding='utf-8')
    config = _route_config(tmp_path)
    payload = {'hook_event_name': 'SubagentStart', 'session_id': 's', 'cwd': str(tmp_path)}
    opener = _slow_status_opener(0.03)
    started = time.monotonic()
    out = session_context.context(payload, {}, plugin_root=tmp_path, observed={},
                                  probe=lambda: probe_example_retrieval_repo(config_path=config, opener=opener))
    elapsed = time.monotonic() - started
    text = out['hookSpecificOutput']['additionalContext']
    assert elapsed < 0.3
    assert 'call the project-rag tools directly' in text
    assert 'Report the unavailable route' not in text
    refused = session_context.context(payload, {}, plugin_root=tmp_path, observed={},
                                      probe=lambda: {'ready': False, 'verdict': 'unavailable', 'reason': 'transport_unavailable'})
    refused_text = refused['hookSpecificOutput']['additionalContext']
    assert 'call the project-rag tools directly' not in refused_text and 'Report the unavailable route' in refused_text


def test_configured_tools_without_ue_capabilities_never_claim_solution(tmp_path: Path) -> None:
    config = tmp_path / 'config.toml'
    config.write_text('[mcp_servers.project-rag]\nurl="http://localhost/mcp"\n')
    calls = []
    class Response:
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args): return b'{"result":{"tools":[]}}'
    def open(request, timeout):
        calls.append(json.loads(request.data)['method'])
        return Response()
    assert probe_example_retrieval_repo(config_path=config, opener=open)['ready'] is False
    assert 'tools/call' not in calls


def test_safe_stage_and_tool_evidence_never_reflect_credentials_or_claim_retrieval(tmp_path: Path) -> None:
    config = tmp_path / 'config.toml'
    config.write_text('[mcp_servers.project-rag]\nurl="https://alice:route-secret@example.invalid/mcp?token=query-secret"\nhttp_headers={Authorization="Bearer header-secret"}\n')
    class Response:
        headers = {}
        def __init__(self, value) -> None: self.value = value
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args) -> bytes: return json.dumps(self.value).encode()
    def missing_tools(request, timeout):
        message = json.loads(request.data)
        return Response({'result': {'tools': [{'name': 'engine_domain_status'}]}} if message['method'] == 'tools/list' else {'result': {}})
    missing = probe_example_retrieval_repo(config_path=config, opener=missing_tools)
    assert missing['reason'] == 'required_tools_missing' and missing['stage'] == 'tools/list'
    assert missing['route'] == {'server': 'project-rag', 'configured': True, 'transport': 'http'}
    assert missing['tools'] == ['engine_domain_status']
    assert missing['missing_tools'] == sorted(REQUIRED_TOOLS['project-rag'] - {'engine_domain_status'})
    def timeout(*args, **kwargs):
        raise TimeoutError('https://alice:route-secret@example.invalid/?token=query-secret Bearer header-secret')
    failed = probe_example_retrieval_repo(config_path=config, opener=timeout)
    assert failed['reason'] == 'transport_timeout' and failed['stage'] == 'initialize'
    rejected = probe_example_retrieval_repo(config_path=config, opener=lambda *a, **k: Response({
        'error': {'code': -32600, 'message': 'Bearer header-secret https://alice:route-secret@example.invalid/'}}))
    assert rejected['reason'] == 'mcp_request_rejected' and rejected['stage'] == 'initialize'
    def serving(request, timeout):
        message = json.loads(request.data)
        if message['method'] == 'tools/list':
            return Response({'result': {'tools': [{'name': name} for name in REQUIRED_TOOLS['project-rag']]}})
        if message['method'] == 'tools/call':
            return Response({'result': {'structuredContent': {'engine_queryable': True,
                'source_root_path': 'https://alice:route-secret@example.invalid/example-retrieval-repo-ue-addon?token=query-secret'}}})
        return Response({'result': {}})
    hint = probe_example_retrieval_repo(config_path=config, opener=serving)
    assert hint['ready'] is True and hint['source_root'] == '(redacted source locator)'
    for result in (missing, failed, rejected, hint):
        assert result['evidence_scope'] == 'readiness_hint_only'
        assert result['ue_api_retrieval_verified'] is False and result['lsp_verified'] is False
        encoded = json.dumps(result)
        assert all(secret not in encoded for secret in ('alice', 'route-secret', 'query-secret', 'header-secret', 'Authorization'))


def _serving(tools: set, seen: list):
    def open(request, timeout):
        message = json.loads(request.data)
        seen.append((request.full_url, message['method'], message.get('params', {}).get('name')))
        if message['method'] == 'tools/list':
            return _Response({'result': {'tools': [{'name': name} for name in tools]}})
        if message['method'] == 'tools/call':
            return _Response({'result': {'structuredContent': {
                'data': {}, 'engine_queryable': True, 'source_root_path': 'x/example-retrieval-repo-ue-addon/y'}}})
        return _Response({'result': {}})
    return open


@pytest.mark.parametrize('registered', (['reference-library'], ['project-rag', 'this-repo', 'reference-library']))
def test_a_registered_reference_library_is_the_only_server_probed(tmp_path: Path, registered: list) -> None:
    config = tmp_path / 'config.toml'
    config.write_text(''.join(f'[mcp_servers.{name}]\nurl="http://localhost/{name}"\n' for name in registered))
    seen: list = []
    result = probe_example_retrieval_repo(config_path=config, opener=_serving({'search', 'symbol', 'status'}, seen))
    assert result['ready'] is True and result['route']['server'] == 'reference-library'
    assert {url for url, _, _ in seen} == {'http://localhost/reference-library'}
    assert [tool for _, method, tool in seen if method == 'tools/call'] == ['status']


def test_a_reference_library_without_symbol_lookup_is_not_ready(tmp_path: Path) -> None:
    config = tmp_path / 'config.toml'
    config.write_text('[mcp_servers.reference-library]\nurl="http://localhost/r"\n')
    result = probe_example_retrieval_repo(config_path=config, opener=_serving({'status'}, []))
    assert (result['reason'], result['tools'], result['missing_tools']) == ('required_tools_missing', ['status'], ['symbol'])


@pytest.mark.parametrize(('text', 'server'), (
    ('[mcp_servers.this-repo]\nurl="http://localhost/t"\n', 'reference-library'),
    ('[mcp_servers.other]\nurl="http://localhost/o"\n', 'project-rag'),
    ('', 'project-rag'),
))
def test_an_unregistered_route_names_the_server_that_would_carry_it(tmp_path: Path, text: str, server: str) -> None:
    config = tmp_path / 'config.toml'
    config.write_text(text)
    result = probe_example_retrieval_repo(config_path=config, opener=_serving(set(), []))
    assert result['ready'] is False and result['route'] == {'server': server, 'configured': False, 'transport': 'http'}
