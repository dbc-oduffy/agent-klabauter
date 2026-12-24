"""Tests for coordinator_core.distill.warp_record.build_record."""

from __future__ import annotations

import json

from coordinator_core.distill.warp_record import build_record

RUN = "warp-2026-07-01-alpha"


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run_file(root, name: str, text: str) -> None:
    _write(root, f"state/warp/{RUN}/{name}", text)


def test_record_holds_ask_live_notes_and_outcome(tmp_path):
    _run_file(tmp_path, "relayed-ask.md", "fix it\n## not a section\n")
    _run_file(tmp_path, "ask.md", "shadowed\n")
    _run_file(tmp_path, "pm-intent.md", "## PM intent (verbatim)\n> really\n")
    _run_file(
        tmp_path,
        "notes.jsonl",
        '{"note": "keep", "at": "t1"}\n{"note": "dropped", "at": "t2"}\n{"retracts": "N2", "reason": "no"}\n',
    )
    _run_file(tmp_path, "halted.json", json.dumps({"halted": "commit", "reason": "ledger unmet"}))
    _write(
        tmp_path,
        f"state/run-evidence/{RUN}/outcome.json",
        json.dumps({"state": "abandoned", "landed_chunks": ["C1"], "incomplete_chunks": ["C2"]}),
    )

    text = build_record(tmp_path, RUN)

    assert text.startswith(f"# {RUN}\n\n## Asked\n\n> fix it\n> ## not a section")
    assert "shadowed" not in text
    assert "> > really" in text
    assert "> keep" in text and "dropped" not in text
    for line in ("state: abandoned", "landed chunks: C1", "incomplete chunks: C2", "halt kind: commit",
                 "halt reason: ledger unmet"):
        assert f"- {line}" in text
    assert [ln for ln in text.splitlines() if ln.startswith("## ")] == ["## Asked", "## EM notes", "## Outcome"]


def test_requirement_rows_stand_in_for_a_missing_ask_and_empty_sections_are_left_out(tmp_path):
    _run_file(
        tmp_path,
        "requirements.md",
        "# Requirements\n\n## R1 (relayed, 2026-07-01T00:00:00Z)\n\n> one\n> two\n\n"
        "## Accepted PM rulings (applicable)\n\n> not an ask\n",
    )
    assert build_record(tmp_path, RUN).startswith(f"# {RUN}\n\n## Asked\n\nR1:\n> one\n> two\n\n<!-- sources:")
    assert build_record(tmp_path, "warp-absent") == "# warp-absent\n"


def test_same_ask_as_replaces_the_asked_section(tmp_path):
    _run_file(tmp_path, "ask.md", "do the thing\n")
    text = build_record(tmp_path, RUN, same_ask_as="warp-earlier")
    assert "Same ask as run warp-earlier." in text
    assert "do the thing" not in text


def test_a_shortened_row_is_recorded_whole(tmp_path):
    whole = "first words " * 30 + "last words"
    _run_file(tmp_path, "revisions.jsonl", json.dumps({"text": whole}) + "\n")
    _run_file(
        tmp_path,
        "requirements.md",
        f"## Q1 (revision)\n\n> first words\nFull text: state/warp/{RUN}/revisions.jsonl Q1\n",
    )
    text = build_record(tmp_path, RUN)
    assert f"> {whole}\n" in text and "<!-- sources:" in text
