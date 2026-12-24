"""An XS stage drops the staged prompts its run script cannot reach and folds the ledger and notes into the brief."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_staged_prompts, ask_stage, reply_sidecar, requirements_ledger, xs_prompt_scope
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests import test_xs_run_stages_only_its_prompts_e2e as e2e

RUN_ID = "xs-narrow-1"
SIZING_REL = "state/sizings/2026-10-22-xs-narrow.yaml"
NOTE = "Keep the retry count at three."
_SCRIPT = "\n".join([
    "const a = _readStagedPrompt('p-kept');",
    "await agent(a, { label: 'work' });",
    xs_prompt_scope.XS_UNREACHABLE_OPEN,
    "await agent(_readStagedPrompt('p-planning'), { label: 'plan' });",
    xs_prompt_scope.XS_UNREACHABLE_CLOSE,
    "",
])


def _repo(tmp_path: Path, tshirt: str = "XS", script: str | None = _SCRIPT) -> Path:
    for d in (".git", "state/sizings", "src", RUN_DIR_ROOT, f"{RECORD_DIR_ROOT}/{RUN_ID}"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    doc = {
        "intent": "Fix x",
        "exit_criterion": {"statement": "x works"},
        "deliverable_id": "dlv-xs-narrow-abc123",
        "estimate": {"tshirt": tshirt},
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    ask_staged_prompts.publish_bodies(_prompts(tmp_path), {"p-kept": "kept body\n", "p-planning": "plan body\n"})
    if script is not None:
        (tmp_path / RUN_DIR_ROOT / f"{RUN_ID}.workflow.mjs").write_text(script, encoding="utf-8", newline="\n")
    return tmp_path


def _prompts(root: Path) -> Path:
    return root / RECORD_DIR_ROOT / RUN_ID / "prompts"


def _manifest(root: Path) -> set[str]:
    return set(json.loads((_prompts(root) / "manifest.json").read_text(encoding="utf-8")))


def _stage(root: Path) -> dict:
    return ask_stage._handler(
        {"run_id": RUN_ID, "writes": ["src/x.py"], "sizing_path": SIZING_REL}, repo_root=root
    )


def test_an_xs_stage_keeps_only_reachable_prompts_and_they_verify(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    reply = _stage(root)
    assert "error" not in reply, reply
    assert ask_stage.PROMPTS_NARROW_SKIPPED_KEY not in reply
    assert _manifest(root) == {"p-kept"}
    assert not (_prompts(root) / "p-planning.md").exists()
    ask_staged_prompts.verify(root / RECORD_DIR_ROOT / RUN_ID)


def test_an_s_stage_leaves_the_manifest_alone(tmp_path: Path) -> None:
    root = _repo(tmp_path, tshirt="S")
    assert "error" in _stage(root)
    assert ask_stage._narrow_xs_prompts({"plan_path": "docs/plans/p.md", "sizing_path": SIZING_REL}, root, RUN_ID) is None
    assert _manifest(root) == {"p-kept", "p-planning"}


def test_an_unreadable_run_script_changes_nothing_and_is_named_in_the_reply(tmp_path: Path) -> None:
    root = _repo(tmp_path, script=None)
    reply = _stage(root)
    assert "error" not in reply, reply
    assert "run script unreadable" in reply[ask_stage.PROMPTS_NARROW_SKIPPED_KEY]
    assert _manifest(root) == {"p-kept", "p-planning"}


def test_the_xs_brief_holds_a_live_note_once_and_no_retracted_one(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    notes = root / RECORD_DIR_ROOT / RUN_ID / requirements_ledger.NOTES_FILE
    notes.write_text(json.dumps({"note": NOTE, "at": "2026-10-22T00:00:00Z"}) + "\n", encoding="utf-8")
    reply = _stage(root)
    assert "error" not in reply, reply
    (row,) = reply_sidecar.read_reply(root, reply["manifest_handle"])["rows"]
    brief = (root / row["brief_path"]).read_text(encoding="utf-8")
    assert brief.count(NOTE) == 1
    assert brief.count(ask_stage.XS_LEDGER_HEADING) == 1


def test_the_xs_brief_holds_each_bound_ledger_row_once(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    words, revision = "Retry the upload three times.", "Also log the final failure."
    sizing = root / SIZING_REL
    doc = {
        **yaml.safe_load(sizing.read_text(encoding="utf-8")),
        "schema": "sizing-object",
        "name": "xs narrow fixture",
        "estimate": {"tshirt": "XS", "provisional": True},
        "route": "spec-dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "x works", "accepted": None},
        "pm_verbatims": [{"turn": 0, "text": words}],
    }
    sizing.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    requirements_ledger.start(root, RUN_ID)
    requirements_ledger.bind(root, RUN_ID, SIZING_REL)
    requirements_ledger.revise(root, RUN_ID, verbatim=revision, sender="peer-session-1")
    reply = _stage(root)
    assert "error" not in reply, reply
    (row,) = reply_sidecar.read_reply(root, reply["manifest_handle"])["rows"]
    brief = (root / row["brief_path"]).read_text(encoding="utf-8")
    assert brief.count(words) == 1
    assert brief.count(revision) == 1


def test_the_ledger_block_adds_only_what_the_brief_lacks(tmp_path: Path) -> None:
    item = requirements_ledger.Item
    ledger = requirements_ledger.Ledger(
        items=(
            item("R1", "the PM's words", requirements_ledger.ORIGIN_PM_VERBATIMS, "t1"),
            item("R2", "declare the origin\non two lines", requirements_ledger.ORIGIN_REQUIREMENT, "t2", sender="em"),
            item("R3", "ruled out", requirements_ledger.ORIGIN_REVISION, "t3"),
        ),
        all_of_pm_ask=False,
        withheld=({"id": "R3", "reason": "out"},),
    )
    block = ask_stage.xs_ledger_block(tmp_path, RUN_ID, ledger, "> the PM's words\n")
    assert "> declare the origin\n> on two lines" in block
    assert "from em" in block
    assert "PM's words\n" not in block.split("R2")[1].split("PM words outrank")[0]
    assert "ruled out" not in block and "R1 " not in block
    assert ask_stage.xs_ledger_block(tmp_path, RUN_ID, ledger, block + "> the PM's words\n") == ""


@pytest.mark.parametrize("shape", ["launcher-child-unsized"])
def test_the_emitted_unsized_script_narrows_at_stage_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    run_id, text = e2e._emit(tmp_path, monkeypatch, **e2e._SHAPES[shape])
    assert xs_prompt_scope.XS_UNREACHABLE_OPEN in text
    prompts = tmp_path / RECORD_DIR_ROOT / run_id / "prompts"
    assert xs_prompt_scope.narrow_published(prompts, text)
    ask_staged_prompts.verify(prompts.parent)
