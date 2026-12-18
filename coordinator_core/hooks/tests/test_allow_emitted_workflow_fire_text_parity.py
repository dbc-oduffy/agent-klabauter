"""Hand-rolled Workflow warning parity with production allow-emitted-workflow-fire.py."""

from __future__ import annotations

import hashlib
import json

from coordinator_core._hook_envelope import COORDINATOR_PROVENANCE_MARKER
from coordinator_core.hooks import allow_emitted_workflow_fire as aew

WARNING = "Hand-rolled Workflow, no receipt. Emit it: `emit-dispatch-workflow --plan <plan>`."


def _context(envelope):
    hso = envelope.get("hookSpecificOutput") or {}
    assert "permissionDecision" not in hso
    return hso.get("additionalContext")


def _run(tool_input, cwd, **extra):
    return aew._handler({"tool_name": "Workflow", "tool_input": tool_input, "cwd": str(cwd), **extra})


def test_warning_text_is_pinned():
    assert aew.HAND_ROLLED_WARNING == WARNING


def test_inline_script_warns_without_a_decision(tmp_path):
    ctx = _context(_run({"script": "export default async () => {}"}, tmp_path))
    assert ctx == "%s %s" % (COORDINATOR_PROVENANCE_MARKER, WARNING)


def test_script_path_without_receipt_warns(tmp_path):
    (tmp_path / "wf.mjs").write_text("x", encoding="utf-8")
    ctx = _context(_run({"scriptPath": str(tmp_path / "wf.mjs")}, tmp_path))
    assert WARNING in ctx


def test_stale_receipt_stays_silent(tmp_path):
    script = tmp_path / "wf.mjs"
    script.write_text("x", encoding="utf-8")
    (tmp_path / "wf.mjs.emitted.json").write_text(json.dumps({"sha256": "0" * 64}), encoding="utf-8")
    assert _run({"scriptPath": str(script)}, tmp_path) == {}


def test_verifying_receipt_still_allows_without_warning(tmp_path):
    script = tmp_path / "wf.mjs"
    script.write_text("x", encoding="utf-8")
    sha = hashlib.sha256(b"x").hexdigest()
    (tmp_path / "wf.mjs.emitted.json").write_text(json.dumps({"sha256": sha, "plan": "p"}), encoding="utf-8")
    hso = _run({"scriptPath": str(script)}, tmp_path)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert WARNING not in hso["additionalContext"]


def test_saved_name_stays_silent(tmp_path):
    assert _run({"name": "saved"}, tmp_path) == {}


def test_shipped_plugin_workflow_is_not_hand_rolled(tmp_path):
    plugin = tmp_path / "plugin"
    (plugin / "workflows").mkdir(parents=True)
    (plugin / "workflows" / "w.mjs").write_text("x", encoding="utf-8")
    shipped = {"scriptPath": str(plugin / "workflows" / "w.mjs")}
    assert _run(shipped, tmp_path, plugin_root=str(plugin)) == {}
    traversal = {"scriptPath": str(plugin / "workflows" / ".." / "elsewhere.mjs")}
    assert WARNING in _context(_run(traversal, tmp_path, plugin_root=str(plugin)))


def test_non_workflow_tool_stays_silent(tmp_path):
    assert aew._handler({"tool_name": "Bash", "tool_input": {"script": "x"}, "cwd": str(tmp_path)}) == {}
