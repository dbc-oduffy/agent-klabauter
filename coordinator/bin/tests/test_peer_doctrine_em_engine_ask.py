"""Pins the EM engine-ask section of the rendered peer-doctrine block, and DoE's mirror of the template.

DoE owns the wording; agent-klabauter ships a byte-identical copy beside unimatrix-install. DoE's own copy stays because its mirrored installer renders from the copy beside itself (G-EM ruling 2026-11-16).
"""
import importlib.util
import re
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_install_engine_ask", BIN / "unimatrix-install.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

HEADING = "## When the PM addresses you as EM"
_registry = ui._load_host_registry()
FOREIGN_HOSTS = [h for h in _registry.ids() if _registry.spec(h).foreign]


@pytest.fixture
def block(tmp_path):
    return ui.render_peer_doctrine(tmp_path)


def _em_section(text):
    start = text.index(HEADING)
    nxt = re.search(r"^## ", text[start + len(HEADING):], re.M)
    end = start + len(HEADING) + nxt.start() if nxt else len(text)
    return text[start:end]


@pytest.mark.parametrize("token", ["ask_source: pm", "workflow.revise", "WORKER ROLE", "live-peers/SKILL.md"])
def test_block_carries_route_token(block, token):
    assert token in block


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_each_host_block_carries_its_own_engine_ask_submit(tmp_path, host):
    assert "coordinator-invoke engine_ask.submit" in ui.render_peer_doctrine(tmp_path, host=host)


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_each_host_names_the_single_blocking_fire_wait_after_its_submit(tmp_path, host):
    em = _em_section(ui.render_peer_doctrine(tmp_path, host=host))
    assert em.count("workflow.fire_wait") == 1 and em.index("engine_ask.submit") < em.index("workflow.fire_wait")
    assert "workflow.fire_status" not in em


def test_send_placeholder_is_bound(block):
    assert "{SEND}" not in block


@pytest.mark.parametrize("family", ["codex", "agy", "grok"])
def test_em_section_names_no_family(block, family):
    assert family not in _em_section(block).lower()


def test_em_section_is_bounded_by_markers(block):
    section = _em_section(block)
    assert section.startswith(HEADING)
    assert ui.DOCTRINE_END not in section or section.rstrip().endswith(ui.DOCTRINE_END.rstrip())


def _doe_template():
    from coordinator_core.machine_resolver import registry_get

    root = registry_get("repos.content_root")
    path = Path(root) / "coordinator" / "templates" / "unimatrix" / "peer-doctrine.md" if root else None
    if path is None or not path.is_file():
        pytest.skip("no coordinator-content-repo checkout registered on this box")
    return path


def test_doe_mirror_of_the_template_is_byte_identical():
    doe = _doe_template()
    assert doe.read_bytes() == ui.PEER_DOCTRINE_TEMPLATE.read_bytes(), (
        f"{doe} differs from agent-klabauter's {ui.PEER_DOCTRINE_TEMPLATE}: port it, or memo agent-klabauter"
    )
