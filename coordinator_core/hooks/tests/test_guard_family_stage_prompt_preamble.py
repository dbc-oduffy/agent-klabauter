"""Parity of hooks.guard_family_stage_prompt_preamble with the DoE script's recorded verdicts; a would-be deny is advisory here."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import guard_family_stage_prompt_preamble as guard
from coordinator_core.hooks.tests._doe_script_parity import goldens_for, run_op
from coordinator_core.ops.workflow_fire.worker_preamble import PREAMBLE

SCRIPT = "guard-family-stage-prompt-preamble"
OP = "hooks.guard_family_stage_prompt_preamble"


def _bash(command: str, **extra) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(extra.pop("cwd", ".")), **extra}


def _context(envelope: dict) -> str:
    return envelope["hookSpecificOutput"]["additionalContext"]


def _advisory(envelope: dict) -> bool:
    hso = envelope.get("hookSpecificOutput") or {}
    return "permissionDecision" not in hso or hso["permissionDecision"] == "allow"


@pytest.mark.parametrize("golden", goldens_for(SCRIPT), ids=lambda g: g["case"])
def test_op_flags_exactly_the_calls_the_script_denied(golden: dict) -> None:
    actual = run_op(OP, golden["event"])
    denied = golden["envelope"].get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
    if not denied:
        assert actual == {}
        return
    assert _advisory(actual)
    assert "preamble" in _context(actual)


def test_a_would_be_deny_is_never_a_hard_deny() -> None:
    out = run_op(OP, _bash('codex exec "x"'))
    assert out["hookSpecificOutput"].get("permissionDecision") != "deny"
    assert "[coordinator]" in _context(out) and "family_stage_prompt.py" in _context(out)


def test_advisory_is_a_thin_pointer_that_never_echoes_the_command() -> None:
    command = 'codex exec "' + "SECRET-PAYLOAD " * 40 + '"'
    text = _context(run_op(OP, _bash(command)))
    assert "SECRET-PAYLOAD" not in text
    assert len(text.removeprefix("[coordinator] ").encode("utf-8")) <= 300
    long_path = "p" * 400
    assert len(_context(run_op(OP, _bash(f"grok --prompt-file {long_path}"))).encode("utf-8")) <= 330


def test_prompt_file_with_preamble_passes_and_without_is_flagged(tmp_path) -> None:
    good = tmp_path / "good.txt"
    good.write_text(PREAMBLE + "\n\nbrief", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_text("just a brief", encoding="utf-8")
    assert run_op(OP, _bash(f"grok --prompt-file {good}")) == {}
    assert "preamble" in _context(run_op(OP, _bash(f"grok --prompt-file {bad}")))
    assert run_op(OP, _bash(f"codex exec - < {good}")) == {}
    assert _context(run_op(OP, _bash(f"codex exec - < {bad}")))


def test_inline_agy_prompt_with_preamble_passes() -> None:
    assert guard.starts_with_preamble("﻿  \r\n" + PREAMBLE.replace("\n", "\r\n") + "\r\nbrief")
    assert run_op(OP, _bash(f'agy -p "{PREAMBLE}\n\nbrief"')) == {}
    assert _context(run_op(OP, _bash('agy -p "brief only"')))


def test_prompt_built_earlier_in_the_command_is_allowed(tmp_path) -> None:
    out = tmp_path / "built.txt"
    cmd = f"python3 scripts/family_stage_prompt.py --family codex --brief b.md --out {out} && grok --prompt-file {out}"
    assert run_op(OP, _bash(cmd)) == {}


def test_override_key_in_the_hook_env_silences_the_guard() -> None:
    event = _bash('codex exec "x"', env={guard.OVERRIDE_KEY: "1"})
    assert run_op(OP, event) == {}


def test_matching_launcher_grant_exempts_the_vendor_statement(monkeypatch) -> None:
    seen = []

    def fake(env, session_id, family=None):
        seen.append((session_id, family))
        return True

    monkeypatch.setattr("coordinator_core.ops.workflow_fire.headless_em_grant.headless_em_grant_matches", fake)
    event = _bash('codex exec "x"', env={guard.GRANT_ENV: "tok"}, session_id="sess-1")
    assert run_op(OP, event) == {}
    assert seen == [("sess-1", "codex")]
    seen.clear()
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.headless_em_grant.headless_em_grant_matches", lambda *a, **k: False)
    assert _context(run_op(OP, event))
