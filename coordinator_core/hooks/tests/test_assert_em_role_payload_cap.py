"""assert_em_role payload: identity line plus one pointer line, byte-capped, no peer/G-EM/role-body text."""

from __future__ import annotations

import pytest

from coordinator_core import env_locality
from coordinator_core.hooks import assert_em_role as mod

PAYLOAD_BYTE_CAP = 320


@pytest.fixture
def env(tmp_path, monkeypatch):
    plugin_root = tmp_path / "plugin"
    (plugin_root / "snippets").mkdir(parents=True)
    (plugin_root / "snippets" / "agent-role-em.md").write_text(
        "## Your Role\nlong role body\n", encoding="utf-8"
    )
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(
        env_locality, "box_hardware", lambda *a, **k: env_locality.BoxHardware("", 0, 0, 0)
    )
    return tmp_path


def _payload() -> str:
    result = mod._handler({"payload": {"session_id": "probe"}})
    return result["hookSpecificOutput"]["additionalContext"]


def test_payload_is_two_lines_under_cap(env):
    out = _payload()
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 2
    assert len(out.encode("utf-8")) < PAYLOAD_BYTE_CAP


def test_payload_has_exactly_one_pointer_line_naming_the_role_doc(env):
    out = _payload()
    assert sum("docs/wiki/em-operating-model.md" in line for line in out.splitlines()) == 1
    assert "agent-role-em.md" not in out


def test_payload_drops_role_body_peer_count_and_gem_lines(env):
    out = _payload()
    assert "## Your Role" not in out
    assert "long role body" not in out
    assert "peer session(s)" not in out
    assert "G-EM active:" not in out


def test_peer_session_records_add_no_line(env):
    sessions = env / "cfg" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "a.json").write_text(
        '{"sessionId": "other", "cwd": "%s"}' % str(env).replace("\\", "/"), encoding="utf-8"
    )
    out = _payload()
    assert "peer session(s)" not in out
    assert len([line for line in out.splitlines() if line.strip()]) == 2
