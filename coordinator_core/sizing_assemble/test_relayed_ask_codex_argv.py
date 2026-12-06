"""sizing-assemble accepts the Codex scout's relayed argv, with or without the invented --no-verbatims."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.baton_pm_turns as pm_turns
import coordinator_core.sizing_assemble as sizing_assemble
from coordinator_core.ops.dispatch_emit.ask_contract import scout_assemble_argv
from coordinator_core.session import record_homes
from coordinator_core.session_baton import store
from coordinator_core.session_hub_path import session_dir_for

_NAME = "2026-11-15-relayed.yaml"
_ASKED = "please distill the relay slice into the cut list for the new warp plan"
_DRAFT = """schema: sizing-object
intent: "Ship the thing"
estimate:
  tshirt: XS
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: draft
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
"""
_SCOUT = {
    "tshirt": "M",
    "intent": _ASKED,
    "name": "relayed-thing",
    "premise_provenance": "read",
    "premise_evidence": "read it",
    "exit_criterion": "tests covering touched files pass",
}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    Path(record_homes.record_path(str(tmp_path), "sizings", _NAME)).parent.mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def sid(repo: Path, monkeypatch) -> str:
    sdir = session_dir_for(repo / ".git", "sid-cx")
    sdir.mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: sdir.parent / s)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sid-cx")
    pm_turns.append_turn(_ASKED, session_id="sid-cx")
    return "sid-cx"


def _argv(repo: Path, extra: list[str]) -> tuple[list[str], Path]:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    ask_file = repo / "ask.md"
    ask_file.write_text("fix the relayed codex thing", encoding="utf-8")
    argv = scout_assemble_argv(
        _SCOUT, write_path=str(path), run_id="run-1", relayed_ask_file=str(ask_file)
    )
    return argv + extra, path


def _doc(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_codex_relayed_argv_with_no_verbatims_is_accepted(repo, sid, capsys) -> None:
    argv, path = _argv(repo, ["--no-verbatims"])
    assert sizing_assemble.main(argv) == 0
    capsys.readouterr()
    doc = _doc(path)
    rows = doc["requirement_register"]["rows"]
    assert rows[0]["id"] == "R1" and rows[0]["anchor"] == "relayed"
    assert [r["turn"] for r in doc["pm_verbatims"]] == [0]


def test_no_verbatims_leaves_relayed_pm_verbatims_unchanged(repo, sid, capsys) -> None:
    argv, path = _argv(repo, [])
    assert sizing_assemble.main(argv) == 0
    plain = _doc(path)["pm_verbatims"]
    capsys.readouterr()
    argv, path = _argv(repo, ["--no-verbatims"])
    assert sizing_assemble.main(argv) == 0
    capsys.readouterr()
    assert _doc(path)["pm_verbatims"] == plain


def test_relayed_ask_file_still_needs_write(repo, sid, capsys) -> None:
    argv, _ = _argv(repo, ["--no-verbatims"])
    i = argv.index("--write")
    del argv[i : i + 2]
    j = argv.index("--warp-run")
    del argv[j : j + 2]
    assert sizing_assemble.main(argv) == sizing_assemble.EXIT_USAGE
    assert "--relayed-ask-file needs --write" in capsys.readouterr().err
