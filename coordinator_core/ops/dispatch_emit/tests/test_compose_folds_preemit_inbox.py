"""A preminted run revised before its emit (inbox rows, no run.json) reaches the compose-time revise rows and,
through the emit's start/bind, the sizing register and requirements.md."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "ask-20261204T000000-abc123"
REL = "state/sizings/2026-12-04-preemit.yaml"
EARLY = "early steer before the deferred emit"


def _sizing() -> dict:
    return {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / REL).write_text(yaml.safe_dump(_sizing(), sort_keys=False), encoding="utf-8")
    return tmp_path


def _queue(repo: Path, *texts: str) -> None:
    inbox = rl.run_dir(repo, RUN) / rl.INBOX_FILE
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text(
        "".join(json.dumps({"text": t, "at": f"2026-12-04T00:00:0{n}Z"}) + "\n" for n, t in enumerate(texts)),
        encoding="utf-8",
    )


def test_inbox_only_run_contributes_its_queued_rows_to_compose(repo: Path) -> None:
    _queue(repo, EARLY, "second early steer")
    assert not (rl.run_dir(repo, RUN) / rl.RUN_FILE).exists()
    rows = ask_compose._revise_register_rows(repo.as_posix(), RUN)
    assert rows == [{"id": "Q1", "text": EARLY}, {"id": "Q2", "text": "second early steer"}]


def test_run_with_no_inbox_and_no_run_json_contributes_nothing(repo: Path) -> None:
    rl.run_dir(repo, RUN).mkdir(parents=True)
    assert ask_compose._revise_register_rows(repo.as_posix(), RUN) == []


def test_inbox_row_keeps_the_ledger_id_once_the_run_is_started(repo: Path) -> None:
    _queue(repo, EARLY)
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    rows = ask_compose._revise_register_rows(repo.as_posix(), RUN)
    assert [r["text"] for r in rows] == [EARLY]
    assert rows[0]["id"].startswith("R")


def test_emit_start_and_bind_carry_the_inbox_into_register_and_requirements(repo: Path) -> None:
    _queue(repo, EARLY)
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    register = rr.read_register((repo / REL).read_text(encoding="utf-8")).rows
    assert EARLY in [r["source_text"] for r in register]
    view = (repo / RECORD_DIR_ROOT / RUN / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")
    assert EARLY in view
