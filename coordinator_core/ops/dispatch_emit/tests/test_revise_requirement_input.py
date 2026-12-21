"""workflow.revise `requirement`: a sender-attributed, non-PM, binding register row with its own origin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import ParentRecord, SiblingRun, parent_record_rel

RUN = "ask-20261220T000000-abc123"
REL = "state/sizings/2026-12-20-req.yaml"
SENDER = "example-retrieval-repo-84"
WORDS = "the planner must also cover the retry path"


def _sizing():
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


@pytest.fixture
def bound(repo: Path) -> Path:
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    return repo


def _rows(repo):
    return rr.read_register((repo / REL).read_text(encoding="utf-8")).rows


def _view(repo):
    return (repo / RECORD_DIR_ROOT / RUN / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")


def _seed_parent(repo) -> None:
    parent = ParentRecord(parent_id="ask-parent", runs=(SiblingRun(run_id=RUN, label="a"),))
    path = repo / parent_record_rel("ask-parent")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(parent.to_json()), encoding="utf-8")


def test_requirement_is_an_accepted_param() -> None:
    assert "requirement" in {f.name for f in rl._PARAMS}


def test_bound_run_mints_open_requirement_row_and_renders_it_as_not_pm(bound) -> None:
    reply = rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=bound)
    assert reply["ok"] is True and len(reply["applied"]) == 1 and reply["applied"][0].startswith("row ")
    row = _rows(bound)[-1]
    assert row["source_text"] == WORDS and row["status"] == rr.STATUS_OPEN
    assert row["anchor"].startswith("requirement@") and row["anchor"].endswith(f" from {SENDER}")
    view = _view(bound)
    assert f"## {row['id']} (requirement, " in view
    assert f"from {SENDER}; not the PM's words)" in view
    assert "`requirement` row" in view


def test_repeating_the_same_requirement_mints_no_second_row(bound) -> None:
    rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=bound)
    before = len(_rows(bound))
    again = rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=bound)
    assert again["ok"] is True and len(_rows(bound)) == before


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"from": "   "},
        {"from": SENDER, "origin": "pm", "turn": {"session": "s", "ts": "2026-12-20T00:00:00Z"}},
        {"from": SENDER, "out_of_scope": ["R1"]},
        {"from": SENDER, "verbatim": "also this"},
    ],
)
def test_refusals_write_nothing(bound, extra) -> None:
    rows_before = (bound / REL).read_text(encoding="utf-8")
    reply = rl._handler({"run_id": RUN, "requirement": WORDS, **extra}, repo_root=bound)
    assert "error" in reply
    assert (bound / REL).read_text(encoding="utf-8") == rows_before


def test_blank_requirement_is_refused(bound) -> None:
    assert "error" in rl._handler({"run_id": RUN, "requirement": "  ", "from": SENDER}, repo_root=bound)


def test_requirement_over_the_byte_cap_is_refused(bound) -> None:
    big = "x" * (rl.VERBATIM_BYTE_CAP + 1)
    assert "error" in rl._handler({"run_id": RUN, "requirement": big, "from": SENDER}, repo_root=bound)


def test_held_run_queues_requirement_and_bind_folds_it_under_the_same_origin(repo) -> None:
    _seed_parent(repo)
    reply = rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=repo)
    assert reply["ok"] is True and reply["item"] == "Q1"
    queued = json.loads((repo / RECORD_DIR_ROOT / RUN / rl.INBOX_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert queued["kind"] == "requirement" and queued["from"] == SENDER
    rl.start(repo, RUN)
    assert "not the PM's words" in _view(repo)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    row = next(r for r in _rows(repo) if r["source_text"] == WORDS)
    assert row["anchor"].startswith("requirement@") and row["anchor"].endswith(f" from {SENDER}")


def test_held_run_requirement_without_sender_is_refused_and_queues_nothing(repo) -> None:
    _seed_parent(repo)
    reply = rl._handler({"run_id": RUN, "requirement": WORDS}, repo_root=repo)
    assert "error" in reply
    assert not (repo / RECORD_DIR_ROOT / RUN / rl.INBOX_FILE).exists()


def test_origin_is_requirement_and_never_pm_sourced(bound) -> None:
    rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=bound)
    anchor = _rows(bound)[-1]["anchor"]
    origin, at = rl._origin(anchor)
    assert origin == "requirement" and at and " " not in at
    assert rl._sender(anchor) == SENDER
    assert rl.ORIGIN_REQUIREMENT not in rl.PM_SOURCED_ORIGINS
    assert rl.ORIGIN_REQUIREMENT not in rl.GARBAGE_PROTECTED_ORIGINS
    assert rl.ORIGIN_REQUIREMENT in rl.RETRACTABLE_ORIGINS
    assert rr.pm_obligation(anchor) is False


def test_plain_verbatim_keeps_its_revision_origin(bound) -> None:
    rl._handler({"run_id": RUN, "verbatim": "em words", "from": SENDER}, repo_root=bound)
    anchor = _rows(bound)[-1]["anchor"]
    assert anchor.startswith("revision@") and rl._origin(anchor)[0] == rl.ORIGIN_REVISION


def test_modal_note_names_requirement_as_the_binding_route(bound) -> None:
    reply = rl._handler({"run_id": RUN, "note": "the planner must also cover the retry path"}, repo_root=bound)
    hint = reply["note_mints_no_row"]
    assert "mints no register row" in hint and "requirement" in hint and "from" in hint


def test_requirement_row_is_retractable(bound) -> None:
    reply = rl._handler({"run_id": RUN, "requirement": WORDS, "from": SENDER}, repo_root=bound)
    row_id = reply["applied"][0].split()[1]
    out = rl._handler({"run_id": RUN, "retract_row": {"row_id": row_id, "reason": "superseded"}}, repo_root=bound)
    assert out.get("ok") is True
    assert all(r["source_text"] != WORDS for r in _rows(bound))
