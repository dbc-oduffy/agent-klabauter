"""A stop_after=plan ask script renders its halt refire and revise_and_refire next_actions with stop_after 'plan'."""
from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

_STAMP_CALL = "_withStopAfter(_withFootprint("
_STAMP_ENVELOPE = "_halted.next_action.stop_after = _sa"
_REVISE_NOTE = "note: 'halted: ' + String(_halted?.halted ?? 'unknown')"
_ROWS_OPEN_NOTE = ".join(', ')"


def test_stop_after_script_stamps_the_refire_envelope() -> None:
    script = _compose(stop_after="plan", in_run_commit=True, script_path="x.mjs")
    assert _STAMP_CALL in script and _STAMP_ENVELOPE in script
    assert "const _sa = 'plan'" in script


def test_script_without_stop_after_carries_no_refire_stamp() -> None:
    script = _compose(in_run_commit=True, script_path="x.mjs")
    assert _STAMP_CALL not in script and _STAMP_ENVELOPE not in script and "_withStopAfter" not in script


def test_revise_next_action_carries_stop_after_only_for_plan() -> None:
    assert ask_compose.revise_next_action_js("plan").count("stop_after: 'plan'") == 1
    assert ask_compose.revise_next_action_js(None) == ask_compose.REVISE_NEXT_ACTION_JS
    assert "stop_after" not in ask_compose.REVISE_NEXT_ACTION_JS


def test_landed_with_rows_open_revise_is_stamped_in_the_commit_stage() -> None:
    def stage(**kw) -> str:
        lines: list[str] = []
        ask_compose._append_docs_and_commit(
            lines, head="h", anchor="a", repo_root="/r", run_id="run-1", manifest_rel="m.json", **kw
        )
        return "\n".join(lines)

    stamped, plain = stage(stop_after="plan"), stage()
    rows_open = re.compile(r"note: 'landed with rows open: '[^}]*\}")
    assert "stop_after: 'plan'" in rows_open.search(stamped).group(0)
    assert "stop_after" not in rows_open.search(plain).group(0)
    assert stamped.count("stop_after: 'plan'") == 3
    assert "stop_after" not in plain
