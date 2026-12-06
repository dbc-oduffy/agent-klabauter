"""A Muse EM with no registry row resolves em at the fire authority from its live muse host ancestor."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.workflow_fire import authority
from coordinator_core.session import core
from coordinator_core.session.caller_env import bind_caller_env

_SID = '01a231ae-bc56-7771-b58b-9a2f9f6ba406'
_EM_ARGV = ['muse-bin-1.4.25-R9361.1', '--contributor-mode', 'off']


@pytest.fixture
def muse_ancestry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No host-sessions row; psutil ancestry is python -> sh -> <host> set per test."""
    import psutil
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    for var in ('COORDINATOR_AGENT_WORKER', 'COORDINATOR_AGENT_ROLE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: _SID)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda *a, **k: True)
    monkeypatch.setattr(core, 'ensure_session', lambda *a, **k: None)
    work = tmp_path / 'work'
    work.mkdir()

    def node(name, argv, pid, parent=None):
        return SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(argv), cwd=lambda: str(work),
                               create_time=lambda: 1.0, is_running=lambda: True, parent=lambda: parent)

    def build(argv):
        host = node('muse-bin-1.4.25-R9361.1', argv, 334265)
        leaf = node('python', ['python'], 900, node('sh', ['sh'], 814261, host))
        monkeypatch.setattr(psutil, 'Process', lambda pid=None: leaf)
    return build


def _fire(env):
    with core.warm_served_request(), bind_caller_env(env):
        return authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


def test_warm_server_forwards_muse_session_id_as_a_caller_fact() -> None:
    from coordinator_core.warm.env_forwarding import CALLER, FORWARDING_SET
    modes = {entry.name: entry.mode for entry in FORWARDING_SET}
    assert modes.get('MUSE_SESSION_ID') == CALLER
    assert 'X(MUSE_SESSION_ID)' in (Path(__file__).parents[3] / 'warm' / 'door' / 'door_env_set.h').read_text()


def test_muse_em_without_a_registry_row_fires_as_em(muse_ancestry, tmp_path: Path) -> None:
    muse_ancestry(_EM_ARGV)
    principal = _fire({'MUSE_SESSION_ID': _SID})
    assert principal.role == 'em' and principal.session_id == _SID
    assert (tmp_path / 'host-sessions' / 'muse' / f'{_SID}.json').is_file()


@pytest.mark.parametrize('argv,env', [
    (['muse-bin-1.4.25', '-p', 'task'], {'MUSE_SESSION_ID': _SID}),
    (['muse-bin-1.4.25', 'exec', 'task'], {'MUSE_SESSION_ID': _SID}),
    (_EM_ARGV, {}),
    (_EM_ARGV, {'MUSE_SESSION_ID': '00000000-0000-4000-8000-000000000001'}),
    (_EM_ARGV, {'MUSE_SESSION_ID': _SID, 'COORDINATOR_AGENT_WORKER': '1'}),
    (_EM_ARGV, {'MUSE_SESSION_ID': _SID, 'COORDINATOR_PARENT_SESSION_ID': 'p'}),
])
def test_muse_caller_without_a_row_and_without_interactive_evidence_is_refused(muse_ancestry, tmp_path: Path,
                                                                              argv, env) -> None:
    muse_ancestry(argv)
    with pytest.raises(ValueError, match='verified EM'):
        _fire(env)
    assert not (tmp_path / 'host-sessions' / 'muse' / f'{_SID}.json').exists()
