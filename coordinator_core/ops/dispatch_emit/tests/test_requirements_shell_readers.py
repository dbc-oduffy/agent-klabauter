"""Every reader of requirements.md accepts a distilled shell, and reads past a shortened row."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.distill import run_shell, warp_record
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.ops.dispatch_emit import ask_compose, ask_contract, research_belt_gate_op as belt
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.rulings import citations, store

RUN = "ask-20261001T000000-aaaaaa"
REL = "state/sizings/2026-10-01-shell.yaml"
ROW = "the whole row overrides the older rule about docs/research/deep/source.md and more"
SHELL = f"{run_shell.SHELL_MARK}\n# Requirements -- run {RUN} (distilled)\n\n- run: {RUN}\n- sizing: {REL}\n"
CUT = f"# Requirements -- run {RUN}\n\n## R1 (revision)\n\n> the whole row\nFull text: {REL} R1\n"


def _repo(tmp_path: Path, view: str) -> tuple[Path, Path]:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {"requirement_register": {"rows": [{"id": "R1", "source_text": ROW, "status": "open"}]}}
    (tmp_path / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    d = tmp_path / "state" / "warp" / RUN
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": REL}), encoding="utf-8")
    (d / "requirements.md").write_bytes(view.encode("utf-8"))
    return tmp_path, d


def test_line_readers_find_no_row_in_a_shell_and_fall_back_to_the_register(tmp_path) -> None:
    root, _ = _repo(tmp_path, SHELL)
    assert ask_contract.requirement_first_lines(root, RUN) == {}
    assert ask_compose.requirement_first_lines(SHELL) == {}
    assert warp_record._requirement_rows(SHELL) in ("", [], {}, ())
    assert ask_contract.requirement_line(root, RUN, "R1", ROW) == ROW


def test_the_view_writer_leaves_a_shell_and_still_returns_the_whole_ledger(tmp_path, monkeypatch) -> None:
    root, d = _repo(tmp_path, SHELL)
    monkeypatch.chdir(root)
    ledger = rl._write_view(root, d, RUN)
    assert (d / "requirements.md").read_text(encoding="utf-8") == SHELL
    assert [i.text for i in ledger.items] == [ROW]


def test_run_verbatims_takes_nothing_from_a_shell_and_the_whole_text_of_a_cut_row(tmp_path) -> None:
    root, d = _repo(tmp_path, SHELL)
    (d / "pm-intent.md").write_text("intent words", encoding="utf-8")
    assert [r.id for r in store._run_verbatims(root, d)] == [f"{RUN}#pm-intent"]
    (d / "requirements.md").write_bytes(CUT.encode("utf-8"))
    by_id = {r.id: r.text for r in store._run_verbatims(root, d)}
    assert by_id[f"{RUN}#R1"] == ROW
    (root / REL).unlink()
    assert f"{RUN}#R1" not in {r.id for r in store._run_verbatims(root, d)}


@pytest.mark.parametrize("view", [SHELL, CUT])
def test_a_citation_resolves_the_row_in_the_named_sizing(tmp_path, view) -> None:
    root, _ = _repo(tmp_path, view)
    ref = f"state/warp/{RUN}/requirements.md"
    assert citations._resolve_turn_text(root, ref, "R1", None) == ROW
    assert citations.verify_pm_turn_citation(root, ref, "R1", "2026-10-02") is None
    (root / REL).unlink()
    assert citations.verify_pm_turn_citation(root, ref, "R1", "2026-10-02").kind == citations.KIND_MISSING_PM_TURN


def test_a_whole_file_citation_never_matches_a_cut_row(tmp_path) -> None:
    root, _ = _repo(tmp_path, CUT)
    text = citations._resolve_turn_text(root, f"state/warp/{RUN}/requirements.md", None, None)
    assert ROW in text and "> the whole row\n" not in text


def test_the_research_belt_reads_no_note_from_a_shell(tmp_path) -> None:
    root, d = _repo(tmp_path, SHELL)
    assert belt._run_context("", d, root) == ([], set(), "")
    assert belt._plan_drops_commission(d, "nothing", {"plugin": "p", "id": "p/G1"}) is False


def test_the_research_belt_reads_the_whole_text_of_a_shortened_note(tmp_path) -> None:
    root, d = _repo(tmp_path, "")
    note = "answer for p/G1\nsee docs/research/deep/source.md and p/D1"
    (d / "notes.jsonl").write_text(json.dumps({"note": note, "at": "t"}) + "\n", encoding="utf-8")
    rel = f"state/warp/{RUN}/notes.jsonl"
    for body in (f"x {RUN} N1 at t:\n\n> answer for p/G1\nFull text: {rel} N1\n", f"Full text: {rel} N1\n"):
        (d / "requirements.md").write_text(f"# R\n\n## Revise notes (x)\n\n{body}", encoding="utf-8")
        _, tokens, text = belt._run_context("", d, root)
        assert "docs/research/deep/source.md" in tokens
        assert "p/D1" in text
        assert belt._plan_drops_commission(d, "plan", {"plugin": "p", "id": "p/G9"}) is True


def test_the_stage_preview_digest_takes_a_shell_as_bytes(tmp_path) -> None:
    from coordinator_core.ops.dispatch_emit import stage_preview_op

    root, d = _repo(tmp_path, SHELL)
    before = stage_preview_op._requirements_digest(root, RUN)
    assert (d / "requirements.md").read_text(encoding="utf-8") == SHELL
    (d / "requirements.md").write_bytes(CUT.encode("utf-8"))
    assert stage_preview_op._requirements_digest(root, RUN) != before


def test_a_revision_after_the_shell_appears_in_the_view(tmp_path):
    run = "ask-20260701T100000-aaaaaa"
    dir_ = requirements_ledger.run_dir(tmp_path, run)
    dir_.mkdir(parents=True)
    (dir_ / "run.json").write_text("{}", encoding="utf-8")
    shell = f"{run_shell.SHELL_MARK}\n- shelled: 2026-07-02T00:00:00Z\n"
    (dir_ / "requirements.md").write_text(shell, encoding="utf-8")
    (dir_ / "revisions.jsonl").write_text(
        '{"text": "old words", "at": "2026-07-01T00:00:00Z"}\n'
        '{"text": "new words", "at": "2026-07-03T00:00:00Z"}\n', encoding="utf-8")
    for _ in range(2):
        requirements_ledger._write_view(tmp_path, dir_, run)
    view = (dir_ / "requirements.md").read_text(encoding="utf-8")
    assert view.startswith(shell) and view.count("> new words") == 1
    assert "old words" not in view
