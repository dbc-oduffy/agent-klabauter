"""ask_compose: the scout prompt carries CONTEXT_REFERENCE_CLAUSE; a needs_context halt precedes the refusal branch."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import CONTEXT_REFERENCE_CLAUSE, HALT_NEEDS_CONTEXT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BRANCH_START = "if (_scoutNeedsContext(_scouted) && !_execHalt && !_engineAsm)"
_REFUSAL_BRANCH = "else if (_scoutRefused(_scouted) && !_execHalt && !_engineAsm)"
_NEXT_BRANCH = "else if (!_execHalt && !_execRefused(_scouted) && _noShellCall(_scouted))"
_REFUSED_TEXT = "the scout refused the ask"


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(**over) -> str:
    kw = dict(
        repo_root="REPO", prompt="fix these issues", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _line(script: str, marker: str) -> str:
    return next(ln for ln in script.splitlines() if marker in ln)


def test_the_scout_prompt_carries_the_context_reference_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed script JS-escapes the clause, so a plain sentinel stands in for it."""
    sentinel = "CTXREF-SENTINEL-clause-text"
    assert sentinel not in _compose()
    monkeypatch.setattr(ask_compose, "CONTEXT_REFERENCE_CLAUSE", sentinel)
    assert sentinel in _compose()
    assert "needs_context" in CONTEXT_REFERENCE_CLAUSE


def test_the_needs_context_branch_precedes_the_refusal_branch() -> None:
    script = _compose()
    assert script.count(_BRANCH_START) == 1
    assert script.index(_BRANCH_START) < script.index(_REFUSAL_BRANCH) < script.index(_REFUSED_TEXT)
    assert HALT_NEEDS_CONTEXT in script[script.index(_BRANCH_START):script.index(_REFUSAL_BRANCH)]


def test_a_needs_context_return_is_never_re_scouted() -> None:
    assert "_scoutNeedsContext(_scoutedFirst) || _execHalt" in _compose()


def _run_branches(scouted: dict, tmp_path: Path, exec_halt: bool = False) -> dict | None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = _compose()
    start = script.index(_BRANCH_START)
    block = script[start:script.index(_NEXT_BRANCH)]
    preds = "\n".join(
        _line(script, m).strip() for m in ("const _scoutRefused = ", "const _scoutNeedsContext = ")
    )
    prog = (
        "let _halted = null; const _runId = 'run-1'; const _engineAsm = null; "
        f"const _execHalt = {'{ op_error: 1 }' if exec_halt else 'null'};\n"
        f"const _scouted = {json.dumps(scouted)};\n{preds}\n{block}\n"
        "console.log(JSON.stringify(_halted));\n"
    )
    f = tmp_path / "t.js"
    f.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        ["node", str(f)], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return json.loads(out)


@pytest.mark.spawns_process
def test_needs_context_halts_with_one_trimmed_line_not_refusal(tmp_path: Path) -> None:
    reason = "  no issues named in the EM brief or pm_turns  \nsecond line"
    halted = _run_branches({"halt": {"kind": "needs_context", "reason": reason}}, tmp_path)
    assert halted["halted"] == "needs_context"
    assert halted["reason"] == "no issues named in the EM brief or pm_turns"
    assert halted["run_id"] == "run-1"
    assert "em_context" in halted["next_action"]
    assert _REFUSED_TEXT not in json.dumps(halted)


@pytest.mark.spawns_process
def test_needs_context_wins_when_refused_is_also_set(tmp_path: Path) -> None:
    halted = _run_branches({"halt": {"kind": "needs_context", "refused": True, "reason": "r"}}, tmp_path)
    assert halted["halted"] == "needs_context"


@pytest.mark.spawns_process
def test_the_reason_is_capped_at_200_chars(tmp_path: Path) -> None:
    halted = _run_branches({"halt": {"kind": "needs_context", "reason": "x" * 500}}, tmp_path)
    assert halted["reason"] == "x" * 200


@pytest.mark.spawns_process
@pytest.mark.parametrize("reason", [None, "", "   \n  "])
def test_a_blank_reason_gets_a_default_naming_em_context(reason, tmp_path: Path) -> None:
    halt = {"kind": "needs_context"} if reason is None else {"kind": "needs_context", "reason": reason}
    halted = _run_branches({"halt": halt}, tmp_path)
    assert halted["halted"] == "needs_context" and "em_context" in halted["reason"]


@pytest.mark.spawns_process
def test_a_plain_refusal_still_halts_as_refusal(tmp_path: Path) -> None:
    halted = _run_branches({"halt": {"kind": "refusal", "refused": True, "reason": "no"}}, tmp_path)
    assert halted["halted"] == "refusal" and _REFUSED_TEXT in halted["reason"]


@pytest.mark.spawns_process
def test_an_exec_halt_suppresses_the_needs_context_branch(tmp_path: Path) -> None:
    halted = _run_branches({"halt": {"kind": "needs_context", "reason": "r"}}, tmp_path, exec_halt=True)
    assert halted is None
