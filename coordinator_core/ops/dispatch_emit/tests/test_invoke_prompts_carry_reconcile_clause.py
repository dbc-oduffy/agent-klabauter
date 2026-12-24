"""Every emitted agent prompt that names `bin/coordinator-invoke` carries the -32004 reconcile clause."""

from __future__ import annotations

import re

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import ASK_GATE_RECONCILE_CLAUSE, ASK_STAGE_RECONCILE_CLAUSE
from coordinator_core.ops.dispatch_emit.ask_contract import OP_ASK_GATE, OP_ASK_STAGE
from coordinator_core.ops.dispatch_emit.ask_stage_receipt import ALREADY_STAGED_KEY, STAGE_IN_FLIGHT_KEY
from coordinator_core.ops.dispatch_emit.emit import _INDETERMINATE_RECONCILE_CLAUSE, compose_script
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME, RECONCILE_CLAUSE
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose as _compose_ask
from coordinator_core.ops.dispatch_emit.tests.test_emit_dag import _write_row
from coordinator_core.ops.dispatch_emit.tests.test_grind_compose import _compose as _compose_grind
from pathlib import Path

_INVOKE_PATH = "bin/coordinator-invoke"
_INVOKE_ANY = "coordinator-invoke"
_TERMINAL_OP = OP_NAME
#: Review-stage prompts are composed by review_mint.execute_review, outside this guard's scope.
_REVIEW_SIDECAR = "workflow-sidecars/review/"
_STALE = "reconcile it against `git log`"
_SESSION = "9d860631-c114-462a-a6ee-f685cc671ced"
#: The sidecar tail every writing agent gets: an idempotent file write with its own heredoc fallback.
_SIDECAR_WRITE = re.compile(r"""coordinator-invoke\\?["']{0,2} sidecar\.write""")
#: The roadmap arm embeds DoE's roadmap-blitz.mjs; its prompts are not composed here.
_ROADMAP_STUB = "export const meta = { phases: [{ title: 'x' }] };\n"


@pytest.fixture(autouse=True)
def _clause_text_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep each prompt's text in its own call rather than shared into `_BBn` blocks."""
    for share in ("_share_body_blocks", "_share_arrow_clones"):
        monkeypatch.setattr(ask_compose, share, lambda script: script)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _prompts(script: str) -> list[str]:
    """The text of each `agent(` call up to its options object."""
    out = []
    for m in re.finditer(r"\bagent\(", script):
        tail = script[m.end():]
        end = re.search(r"\{\s*label:", tail)
        out.append((tail[: end.start()] if end else tail[:20000]).replace("\\'", "'"))
    return out


def _assert_clause_everywhere(script: str, *, marker: str = _INVOKE_PATH) -> int:
    named = [p for p in _prompts(_SIDECAR_WRITE.sub("sidecar-write", script)) if marker in p and _REVIEW_SIDECAR not in p]
    for prompt in named:
        if _TERMINAL_OP in prompt:
            want = RECONCILE_CLAUSE
        elif OP_ASK_STAGE in prompt:
            want = ASK_STAGE_RECONCILE_CLAUSE
        elif OP_ASK_GATE in prompt:
            want = ASK_GATE_RECONCILE_CLAUSE
        else:
            want = _INDETERMINATE_RECONCILE_CLAUSE
        assert want in prompt, prompt[:200]
    assert _STALE not in script
    return len(named)


def test_clause_text_names_the_engine_contract_fields() -> None:
    for token in ("-32004", "reconcile_command", "not_received", "finished", "exactly once", "executing"):
        assert token in _INDETERMINATE_RECONCILE_CLAUSE


def test_ask_script_raw_prompt_arm() -> None:
    assert _assert_clause_everywhere(_compose_ask(in_run_commit=True, roadmap_blitz_text=_ROADMAP_STUB), marker=_INVOKE_ANY) >= 3


def test_ask_stage_prompts_carry_the_stage_clause_marker() -> None:
    stage = [p for p in _prompts(_compose_ask(in_run_commit=True)) if OP_ASK_STAGE in p]
    assert stage
    for prompt in stage:
        assert ALREADY_STAGED_KEY in prompt, prompt[:200]
        assert STAGE_IN_FLIGHT_KEY in prompt, prompt[:200]
        assert _INDETERMINATE_RECONCILE_CLAUSE not in prompt


def test_ask_script_sizing_arm(tmp_path: Path) -> None:
    rel = "state/sizings/2026-10-12-existing.yaml"
    (tmp_path / "state/sizings").mkdir(parents=True)
    (tmp_path / rel).write_text(
        yaml.safe_dump({"estimate": {"tshirt": "S"}, "route": "plan", "intent": "x"}), encoding="utf-8"
    )
    script = _compose_ask(repo_root=str(tmp_path), prompt=None, sizing_rel=rel, roadmap_blitz_text=_ROADMAP_STUB)
    assert _assert_clause_everywhere(script, marker=_INVOKE_ANY) >= 1


def test_plan_route_emit_committer_carries_the_clause() -> None:
    script = compose_script(
        [[_write_row("C1"), _write_row("C2")]],
        name="wf", description="d", session_id=_SESSION, expected_branch="work/run", **REVIEW_KW,
    )
    assert _assert_clause_everywhere(script, marker=_INVOKE_ANY) >= 1


def test_grind_script() -> None:
    assert _assert_clause_everywhere(_compose_grind()) >= 1


def test_clause_appears_once_per_prompt() -> None:
    for prompt in _prompts(_compose_ask()):
        assert prompt.count(_INDETERMINATE_RECONCILE_CLAUSE) <= 1
        assert prompt.count(RECONCILE_CLAUSE) <= 1


def test_no_prompt_tells_the_agent_to_read_git_log() -> None:
    assert _STALE not in _compose_ask()
