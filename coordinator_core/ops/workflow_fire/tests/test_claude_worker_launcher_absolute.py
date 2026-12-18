"""A claude -p worker prompt names the launcher as one plain absolute path: its permission check refuses `${...}`."""
from __future__ import annotations

import re
from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_compose import _halt_record_commit_fn
from coordinator_core.ops.dispatch_emit.invoke_form import CLAUDE, render_invoke_for_shell
from coordinator_core.ops.review_mint.execute_review import _wave_prep_instruction

_BIN = Path("C:/Users/someone/.agent-coordinator-settings/bin")
_LAUNCHER = (_BIN / "coordinator-invoke").as_posix()


def _commands(rendered: str, op: str) -> list[str]:
    return re.findall(rf"""[^\s`'"]*coordinator-invoke(?= {re.escape(op)} )""", rendered)


def test_review_prep_command_is_plain_absolute():
    raw = _wave_prep_instruction('"worktree":true', "a" * 40, "s", "D:/repo", grouped=False, run_id="r1")
    assert "${" in raw
    out = render_invoke_for_shell(raw, CLAUDE, bin_dir=_BIN)
    assert "${" not in out and "$HOME" not in out
    assert _commands(out, "review.prep") == [_LAUNCHER]


def test_land_run_command_is_plain_absolute():
    fn = _halt_record_commit_fn(head="h", anchor="a", script_path=None, repo_root="D:/repo", run_id="run-1")
    raw = fn[fn.index("coordinator-invoke dispatch.land_run") - 1:]
    out = render_invoke_for_shell(raw, CLAUDE, bin_dir=_BIN)
    assert _commands(out, "dispatch.land_run")[0] == _LAUNCHER
    command = out[out.index(_LAUNCHER):].split("\\n", 1)[0]
    assert "${" not in command and "$HOME" not in command


def test_launcher_in_prose_and_paths_is_left_alone():
    text = f"Never call `coordinator-invoke` for x. Run {_LAUNCHER} a.b"
    assert render_invoke_for_shell(text, CLAUDE, bin_dir=_BIN) == text
