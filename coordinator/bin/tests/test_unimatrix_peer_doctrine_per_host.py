"""Each non-Claude host renders only its own tagged peer-doctrine section and no launch tutorial."""
import re

import pytest

from test_unimatrix_install import ui

pytestmark = pytest.mark.complete

_registry = ui._load_host_registry()
FOREIGN_HOSTS = [h for h in _registry.ids() if _registry.spec(h).foreign]
_SECTION = ui._HOST_SECTION


def _tagged_sections():
    text = ui.PEER_DOCTRINE_TEMPLATE.read_text(encoding="utf-8")
    return {m.group("id"): m.group("text").strip() for m in _SECTION.finditer(text)}


def test_every_non_claude_host_owns_a_tagged_section():
    assert FOREIGN_HOSTS and "claude" not in FOREIGN_HOSTS
    assert set(FOREIGN_HOSTS) <= set(_tagged_sections())


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_host_render_carries_its_own_section_and_no_other_hosts(tmp_path, host):
    sections = _tagged_sections()
    block = ui.render_peer_doctrine(tmp_path, host=host)
    assert sections[host] in block
    assert "engine_ask.submit" in block
    for other, text in sections.items():
        if other != host and text not in sections[host]:
            assert text not in block, f"{other} section leaked into the {host} render"
    assert "<!-- host:" not in block and "<!-- /host -->" not in block


@pytest.mark.parametrize("host", [None, *FOREIGN_HOSTS])
def test_no_host_render_carries_the_launch_tutorial_and_all_keep_the_live_peers_pointer(tmp_path, host):
    block = ui.render_peer_doctrine(tmp_path, host=host)
    assert "Launching a non-Claude EM" not in block
    assert f"{ui.SKILLS_ROOT}/live-peers/SKILL.md" in block
    assert not re.search(r"\{[A-Z_]+\}", block)


def test_a_host_less_render_keeps_common_text_only(tmp_path):
    block = ui.render_peer_doctrine(tmp_path)
    for text in _tagged_sections().values():
        assert text not in block


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_each_host_block_submits_then_waits_in_its_own_block(tmp_path, host):
    block = ui.render_peer_doctrine(tmp_path, host=host)
    own = _tagged_sections()[host]
    assert own in block
    assert own.index("engine_ask.submit") < own.index("workflow.fire_wait")


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_only_agy_carries_the_background_wait_clause(tmp_path, host):
    block = ui.render_peer_doctrine(tmp_path, host=host)
    has = "WaitMsBeforeAsync: 10000" in block and "NotificationTimeoutSeconds: 900" in block
    assert has is (host == "agy")
    if host != "agy":
        assert "WaitMsBeforeAsync" not in block and "NotificationTimeoutSeconds" not in block
