"""`coordinator/bin/check-bin-forwarders.py` CLI entrypoint: exit 0 when DoE's bin mirrors
Agent-klabauter's, exit 1 listing the file that differs.

The DoE clone is a tmp_path tree with a stub sync script, injected by patching the resolver
the op calls, so no real clone is read.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from coordinator_core.plugin_health import doe_bin_forwarders as op

_TOOL = Path(__file__).resolve().parents[1] / "check-bin-forwarders.py"


def _load():
    """Hyphenated filename: load by path, not dotted import."""
    spec = importlib.util.spec_from_file_location("_check_bin_forwarders", _TOOL)
    assert spec and spec.loader, f"unloadable: {_TOOL}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SYNC = """
from types import SimpleNamespace


class AgentKlabauterUnresolved(RuntimeError):
    pass


def resolve_agent_klabauter_root(root):
    return root


def classify(content_root, agent_klabauter_root):
    return SimpleNamespace(pending=lambda: {pending!r}, stale_exceptions=[]), {{}}
"""


@pytest.fixture()
def stage(tmp_path, monkeypatch):
    def _stage(pending):
        script = tmp_path / op.SYNC_SCRIPT
        script.parent.mkdir(parents=True)
        script.write_text(_SYNC.format(pending=pending), encoding="utf-8")

    monkeypatch.syspath_prepend(str(_TOOL.parent))  # the tool's `import lib` needs coordinator/bin on the path
    monkeypatch.setattr(op, "_resolve_content_root", lambda: tmp_path)
    return _stage


def test_mirror_in_step_exits_zero(stage, capsys):
    stage([])
    assert _load().main([]) == 0
    assert capsys.readouterr().err == ""


def test_differing_file_exits_one_and_is_named(stage, capsys):
    stage(["coordinator/bin/tool.py"])
    assert _load().main([]) == 1
    err = capsys.readouterr().err
    assert "differ from agent-klabauter HEAD" in err
    assert "coordinator/bin/tool.py" in err
