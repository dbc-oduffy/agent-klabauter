"""Every engine-written run script fixes each agent()'s model from its agentType's definition tier."""

from __future__ import annotations

from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua
from coordinator_core.ops.dispatch_emit import halt_resume_build, op, reverify_delivery
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script


def test_deliver_script_pins_every_agent_call(tmp_path, monkeypatch):
    (tmp_path / "staff-eng.md").write_text("---\nname: staff-eng\nmodel: opus\n---\nb\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: tmp_path)
    out = deliver_script("await agent('p', {model:'opus'})\n")
    assert "agent('p', __agentTier({model:'opus'}))" in out
    assert '{"coordinator:staff-eng": {"model": "opus", "tier": 3}}' in out
    assert deliver_script(out) == out


def test_every_script_write_site_uses_deliver_script():
    for mod in (op, halt_resume_build, reverify_delivery):
        assert mod.deliver_script is deliver_script
