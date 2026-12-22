"""A late workflow.revise on a research run is attributed to its sender, its own id and its own question, never lost or doubled."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT as DIR
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER, revisions_rel

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research_probe"
SIZING = "state/sizings/2026-12/2026-12-19-late-revision.yaml"
ASK_RUN = "ask-20261219T100000-aaaaaa"
HALTED = "pipeline-research-20261219T110000-bbbbbb"
LIVE = "pipeline-research-20261219T120000-cccccc"
_HEAD = "\n## Requirement coverage\n"
_SECTION = "\n## also-check-the-other-builds-on-the-second-box\n"
LATE = "Also check the other builds on the second box"


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text(
        yaml.safe_dump({
            "research": {"value_class": "scouts", "appetite": "medium", "questions": ["Alpha?"]},
            "requirement_register": {"rows": [{"id": "R1", "source_text": "ask words", "anchor": "relayed"}]},
        }),
        encoding="utf-8",
    )
    return tmp_path


def _emit(root: Path, run_id: str, mtime: int) -> None:
    d = root / DIR
    d.mkdir(parents=True, exist_ok=True)
    script = d / f"{run_id}.workflow.mjs"
    script.write_text(f'// {MARKER}\nresearch.close({{"sizing": {json.dumps(SIZING)}}})\n', encoding="utf-8")
    (d / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    os.utime(script, (mtime, mtime))


def _halt(root: Path, run_id: str) -> None:
    reply = gate._handler(
        {"run_id": run_id, "slot": "pre-planning", "sizing": SIZING,
         "providers": [{"plugin": "game-dev", "agent_type": "game-dev:x", "missing": True}]},
        repo_root=root,
    )
    assert reply["verdict"] == "research_belt"


def _revise(root: Path, **params) -> dict:
    return rl._handler(params, repo_root=root)


def _brief_of_refire(root: Path, **owner) -> str:
    ctx, _, _ = op_module._research_route_setup(owner, root, SIZING, None)
    return (root / ctx["brief"]).read_text(encoding="utf-8")


def _coverage_rows(brief: str) -> list[str]:
    section = brief.split(_HEAD, 1)[1].split("\n## ", 1)[0]
    return [ln for ln in section.splitlines() if ln.startswith("- ")]


def _rows_for(brief: str, needle: str) -> list[str]:
    return [ln for ln in _coverage_rows(brief) if needle in ln]


def test_revision_to_a_live_run_is_attributed_to_its_sender_and_id_with_no_question(repo) -> None:
    ctx, _, _ = op_module._research_route_setup({}, repo, SIZING, None)
    run_id = ctx["run_id"]
    _emit(repo, run_id, 2000)
    reply = _revise(repo, run_id=run_id, note=LATE, **{"from": "peer-1"})
    assert reply["ok"] is True and reply["delivered"] is True
    held = (repo / revisions_rel(run_id)).read_text(encoding="utf-8")
    assert "from peer-1 (note)" in held and LATE in held
    rows = _rows_for((repo / ctx["brief"]).read_text(encoding="utf-8"), f"{run_id}:revision-1")
    assert len(rows) == 1
    assert rows[0].startswith(f"- {run_id}:revision-1 | {run_id}:revision-1 | question - | - | finding: pending")
    assert rows[0].endswith("gap: no question")


def _live_run(root: Path) -> str:
    ctx, _, _ = op_module._research_route_setup({}, root, SIZING, None)
    _emit(root, ctx["run_id"], 2000)
    return ctx["run_id"]


def _held_revisions(root: Path, run_id: str) -> str:
    path = root / revisions_rel(run_id)
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_revision_kind_is_stamped_in_the_heading_and_absent_without_it(repo) -> None:
    run_id = _live_run(repo)
    assert _revise(repo, run_id=run_id, note=LATE, revision_kind="question", **{"from": "peer-1"})["ok"] is True
    assert _revise(repo, run_id=run_id, verbatim="Keep it short", **{"from": "peer-1"})["ok"] is True
    held = _held_revisions(repo, run_id)
    assert "from peer-1 (note; kind: question)" in held
    assert "from peer-1 (verbatim)" in held


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"note": LATE, "revision_kind": "maybe"}, "question, note, constraint, direction"),
        ({"note": LATE, "verbatim": "other", "revision_kind": "question"}, "one revision"),
        ({"build_only": True, "revision_kind": "note"}, "one revision"),
        ({"requirement": LATE, "revision_kind": "note", "from": "peer-1"}, "one revision"),
    ],
)
def test_revision_kind_refusals_append_nothing(repo, params, needle) -> None:
    run_id = _live_run(repo)
    reply = _revise(repo, run_id=run_id, **params)
    assert needle in reply["error"], reply
    assert _held_revisions(repo, run_id) == ""


def test_revision_kind_is_refused_outside_a_research_pipeline_run(repo) -> None:
    rl._write_run(rl.run_dir(repo, ASK_RUN), {"run_id": ASK_RUN, "sizing_rel": SIZING})
    before = (repo / SIZING).read_text(encoding="utf-8")
    reply = _revise(repo, run_id=ASK_RUN, verbatim=LATE, revision_kind="question")
    assert "research pipeline run" in reply["error"], reply
    assert (repo / SIZING).read_text(encoding="utf-8") == before


def test_revision_kind_follows_an_ask_id_to_its_executing_research_run(repo) -> None:
    rl._write_run(rl.run_dir(repo, ASK_RUN), {"run_id": ASK_RUN, "sizing_rel": SIZING})
    run_id = _live_run(repo)
    reply = _revise(repo, run_id=ASK_RUN, note=LATE, revision_kind="constraint")
    assert reply["ok"] is True and reply["run_id"] == run_id, reply
    assert "(note; kind: constraint)" in _held_revisions(repo, run_id)


def test_revision_to_a_halted_run_reaches_the_refire_as_a_requirement_with_its_own_question(repo) -> None:
    ctx, _, _ = op_module._research_route_setup({}, repo, SIZING, None)
    _emit(repo, HALTED, 2000)
    _halt(repo, HALTED)
    reply = _revise(repo, run_id=HALTED, note=LATE, revision_kind="question", **{"from": "peer-1"})
    assert reply["ok"] is True and reply["pipeline_kept_for_refire"] is True
    brief = _brief_of_refire(repo)
    rows = _rows_for(brief, "revision-1")
    assert len(rows) == 1, brief
    assert "question -" not in rows[0] and rows[0].endswith("gap: none")
    assert brief.count(_SECTION) == 1
    assert len(_rows_for(brief, "R1")) == 1 and "gap: none" in _rows_for(brief, "R1")[0]
    assert ctx["run_id"] != HALTED


def test_revision_sent_to_the_ask_run_before_the_research_run_exists_is_still_mapped_after_a_refire(repo) -> None:
    rl._write_run(rl.run_dir(repo, ASK_RUN), {"run_id": ASK_RUN, "sizing_rel": SIZING})
    reply = _revise(repo, run_id=ASK_RUN, note=LATE, **{"from": "peer-2"})
    assert reply["ok"] is True, reply
    _emit(repo, HALTED, 2000)
    _halt(repo, HALTED)
    noted = _brief_of_refire(repo)
    assert not _rows_for(noted, "N1") and "### " in noted and ":N1 (note)" in noted or "### N1 (note)" in noted
    brief = _brief_of_refire(repo, revision_kinds={"N1": "question"})
    rows = _rows_for(brief, "N1")
    assert len(rows) == 1, brief
    assert "question -" not in rows[0] and rows[0].endswith("gap: none")
    assert brief.count(_SECTION) == 1


def test_a_revision_held_in_a_note_and_the_revisions_file_appears_once(repo) -> None:
    rl._write_run(rl.run_dir(repo, ASK_RUN), {"run_id": ASK_RUN, "sizing_rel": SIZING})
    _revise(repo, run_id=ASK_RUN, note=LATE, **{"from": "peer-2"})
    _emit(repo, HALTED, 2000)
    _halt(repo, HALTED)
    _revise(repo, run_id=HALTED, note=LATE, revision_kind="question", **{"from": "peer-2"})
    brief = _brief_of_refire(repo)
    assert brief.count(_SECTION) == 1
    assert len(_rows_for(brief, "revision-1")) + len(_rows_for(brief, "N1")) == 1, brief


