"""A consult-shaped relayed ask is refused with exit 1 naming apm.consult; a work-shaped ask still sizes."""
from __future__ import annotations

from pathlib import Path

import pytest

import coordinator_core.sizing_assemble as sizing_assemble
from coordinator_core.ops.dispatch_emit.ask_contract import scout_assemble_argv

_R1_ASK = (
    "[claude-unreal-holode-codex-machine-a-3065] Separate coordinator issue from f16e11/89af07. A read-only "
    "APM consultation relayed with engine_ask.submit ask_source=relayed, Codex headless, reached size then "
    "halted sizing-assemble exit 2 before review. run ask-20261202T115115-b3d4df, fire "
    "233beaae7b8d436e815b904fc978ce5b, halt commit 37b532a119, Machine-a engine 7bd3438b24. Sizing sidecar "
    "returned S; no product landed. Please advise the supported Codex EM route for a single coordinator:apm "
    "consultation without dispatching a product run. Source session 01a2368a-a8e7-7a21-ba66-90ba25b803d1."
)
_WORK_ASK = (
    "Add a --dry-run flag to the sizing-assemble CLI and cover it with a test. When the design is unclear, "
    "escalate to coordinator:apm for a ruling before editing the parser."
)

_SCOUT = {
    "tshirt": "S",
    "intent": "Advise the supported Codex EM route for one coordinator:apm consultation",
    "name": "consult-route",
    "premise_provenance": "read",
    "premise_evidence": "read the relayed ask",
    "exit_criterion": "a route is named",
}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings" / "2026-12").mkdir(parents=True)
    return tmp_path


def _argv(repo: Path, ask: str, scout: dict | None = None) -> list[str]:
    (repo / "relayed-ask.md").write_text(ask, encoding="utf-8")
    return scout_assemble_argv(
        scout or _SCOUT,
        write_path=str(repo / "state/sizings/2026-12/new.yaml"),
        run_id="warp-run-1",
        relayed_ask_file=str(repo / "relayed-ask.md"),
    )


def test_r1_ask_exits_1_naming_apm_consult(repo: Path, capsys) -> None:
    assert sizing_assemble.main(_argv(repo, _R1_ASK)) == 1
    assert "apm.consult" in capsys.readouterr().err
    assert not (repo / "state/sizings/2026-12/new.yaml").exists()


def test_consult_refusal_precedes_a_malformed_scout_return(repo: Path, capsys) -> None:
    bad = {**_SCOUT, "research": {"class": "not-a-class", "sources": ["nope"]}}
    assert sizing_assemble.main(_argv(repo, "x work ask", bad)) == 2
    capsys.readouterr()
    assert sizing_assemble.main(_argv(repo, _R1_ASK, bad)) == 1
    assert "apm.consult" in capsys.readouterr().err


def test_work_shaped_ask_mentioning_apm_still_sizes(repo: Path, capsys) -> None:
    assert sizing_assemble.main(_argv(repo, _WORK_ASK)) == 0
    assert "apm.consult" not in capsys.readouterr().err
    assert (repo / "state/sizings/2026-12/new.yaml").is_file()


@pytest.mark.parametrize(
    "ask,expected",
    [
        (_R1_ASK, True),
        ("A read-only consultation of coordinator:apm: is X in scope?", True),
        (_WORK_ASK, False),
        ("Implement the consultation panel; ask the APM nothing, ship it.", False),
        ("", False),
        (_R1_ASK + " filler" * 1000, False),
    ],
)
def test_consult_shape(ask: str, expected: bool) -> None:
    assert sizing_assemble.consult_shape(ask) is expected
