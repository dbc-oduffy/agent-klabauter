"""Every agent() call the ask composer owns that does work ends its prompt with exactly one sidecar clause."""

from __future__ import annotations

import re

from coordinator_core.ops._workflow_contract import _AGENT_CALL_SITE, _find_matching_paren, scrub
from coordinator_core.ops.dispatch_emit import agent_sidecar as sc
from coordinator_core.ops.dispatch_emit.tests.test_every_emitted_leg_names_its_sidecar import _expand_hoisted_prompts, _hoisted_definition
from coordinator_core.ops.dispatch_emit.tests.test_leg_register_ratchet import _ask, _ask_scripts
from pathlib import Path

#: Legs composed by emit.py or review_mint, not by ask_compose; their clause is C2's and C6's.
_FOREIGN_LABEL_PREFIXES = ("commit:wave-", "verify:", "review:", "seam:wave-", "continue:", "falsifier:")
_LABEL_RE = re.compile(r"label:\s*(['\"])(.*?)\1")
_RUN_ID = "run-1"
#: The one-line status re-asks, by label and the words that say they do no work.
_STATUS_REASKS = {"lost-reply-reask:": "Do no new work.", "status-reask:": "no new work is owed"}


def _with_shared_clause(raw: str, script: str) -> str:
    """``raw`` with each reference to the script's one shared clause constant replaced by that constant's text."""
    shared = re.search(r"^const (_SCH) = (.*);$", script, re.M)
    return re.sub(r"\b_SCH\b", lambda _: shared.group(2), raw) if shared else raw


#: The test of the sizing legs' two-armed prompt: each arm is a whole prompt with its own clause, and one of them is sent.
_ARM_TEST = "(_hostGateOwner() ? "
#: The row prompt functions. They call each other, so following a call counts a clause more than once; each is judged by its own text.
_ROW_PROMPTS = ("_rowPrompt", "_xsRowPrompt")


def _expected_markers(label: str, raw: str) -> int:
    """One per prompt arm, except a status-only re-ask, which writes no sidecar and so is handed no dir."""
    if any(label.startswith(k) and v in raw for k, v in _STATUS_REASKS.items()):
        return 0
    return 2 if _ARM_TEST in raw else 1


def _owned_calls(script: str) -> list[tuple[str, str]]:
    scrubbed = scrub(script)
    calls = []
    for m in _AGENT_CALL_SITE.finditer(scrubbed):
        open_paren = m.end() - 1
        raw = script[open_paren : _find_matching_paren(scrubbed, open_paren)]
        label = _LABEL_RE.search(raw)
        name = label.group(2) if label else raw.split("label:", 1)[-1][:40]
        if name.startswith(_FOREIGN_LABEL_PREFIXES):
            continue
        calls.append((name, raw))
    return calls


def test_every_ask_owned_call_carries_one_marker(tmp_path: Path) -> None:
    seen, judged = 0, set()
    for script in _ask_scripts(tmp_path):
        for name in _ROW_PROMPTS:
            own = _with_shared_clause(_hoisted_definition(script, name) or "", script)
            judged.update([name] if own else [])
            assert not own or own.count(sc.SIDECAR_DIR_MARKER_PREFIX) == 1, f"{name} carries no single sidecar_dir marker"
        for label, raw in _owned_calls(script):
            if re.search(r"_(?:row|xsRow|group)Prompt\(", raw):
                seen += 1
                continue
            raw = _with_shared_clause(_expand_hoisted_prompts(raw, script), script)
            seen += 1
            n = raw.count(sc.SIDECAR_DIR_MARKER_PREFIX)
            assert n == _expected_markers(label, raw), f"ask agent() {label!r}: {n} sidecar_dir markers"
            assert "/ask/unkeyed/" not in raw, f"ask agent() {label!r} lost its run_id"
    assert seen > 30 and judged == set(_ROW_PROMPTS)


def test_static_call_names_its_run_and_label_dir() -> None:
    script = _ask()
    assert "/unkeyed/" not in script
    for label in ("size", "plan"):
        assert f"{sc.SIDECAR_DIR_MARKER_PREFIX}{sc.sidecar_dir('ask', _RUN_ID, label)}" in script, label


def test_work_leg_uses_fire_time_label() -> None:
    script = _ask()
    prefix = sc.sidecar_dir("ask", _RUN_ID, "x")[: -len("x/")]
    work = [_expand_hoisted_prompts(raw, script) for label, raw in _owned_calls(script) if label.startswith("work:")]
    assert work, "no work: leg composed"
    for raw in work:
        assert prefix in raw
        assert ".replace(/[^A-Za-z0-9._-]/g, '-')" in raw
