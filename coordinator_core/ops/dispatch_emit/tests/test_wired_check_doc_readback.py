"""A doc-only verify item is wired by a readback that carries the row's register requirement text."""

from __future__ import annotations

from pathlib import Path

import shutil

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import ask_contract, requirements_ledger as rl, wired_check

needs_grep = pytest.mark.skipif(shutil.which("grep") is None, reason="re-running a readback spawns grep from PATH")

PLAN = "docs/plans/2026-12/p.md"
REL = "state/sizings/2026-12-16-readback.yaml"
TEXT = "the doc names the fire_wait owner-live rule"
SECOND = "a different requirement the doc never states"


@pytest.fixture(autouse=True)
def _repo(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text(f"intro\n{TEXT} in full\n", encoding="utf-8")
    (tmp_path / "docs" / "untracked.md").write_text(f"{TEXT}\n", encoding="utf-8")
    monkeypatch.setattr(
        wired_check.census, "tracked_targets",
        lambda root, cands: frozenset(c for c in cands if c == "docs/x.md"),
    )
    monkeypatch.setattr(rl, "WIRED_RERUN_BUDGET_S", 30.0)


def _grep(pattern: str, path: str = "docs/x.md", flags: str = "-F") -> str:
    return f'grep {flags} "{pattern}" {path}'


@needs_grep
def test_matching_readback_passes(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT), 20, requirement_text=TEXT)
    assert got["passed"] is True


@needs_grep
def test_requirement_text_is_the_normalised_first_line(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT), 20, requirement_text=f"  the doc names   the fire_wait owner-live rule\nsecond line")
    assert got["passed"] is True


def test_pattern_without_the_requirement_text_is_demoted_unspawned(tmp_path: Path, monkeypatch) -> None:
    spawned: list = []
    monkeypatch.setattr(wired_check.subprocess, "run", lambda *a, **k: spawned.append(a))
    got = wired_check.rerun_wired_check(tmp_path, _grep("intro"), 20, requirement_text=TEXT)
    assert got["passed"] is False and got["reason"] == wired_check.READBACK_LACKS_TEXT and spawned == []


def test_a_regex_pattern_is_not_a_fixed_string_readback(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT, flags=""), 20, requirement_text=TEXT)
    assert got["reason"] == wired_check.READBACK_LACKS_TEXT


def test_untracked_doc_path_is_demoted(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT, "docs/untracked.md"), 20, requirement_text=TEXT)
    assert got["passed"] is False and got["reason"] == wired_check.READBACK_UNTRACKED


def test_path_escaping_the_repo_is_demoted(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT, "../x.md"), 20, requirement_text=TEXT)
    assert got["reason"] == wired_check.READBACK_UNTRACKED


def test_pipeline_is_never_a_readback(tmp_path: Path) -> None:
    got = wired_check.rerun_wired_check(tmp_path, _grep(TEXT) + " | wc -l", 20, requirement_text=TEXT)
    assert got["passed"] is False and got["reason"] == wired_check.NOT_RERUNNABLE


@needs_grep
def test_a_non_doc_grep_keeps_its_old_admission(tmp_path: Path) -> None:
    (tmp_path / "data.txt").write_text("alpha\n", encoding="utf-8")
    assert wired_check.rerun_wired_check(tmp_path, "grep -c alpha data.txt", 20, requirement_text=TEXT)["passed"] is True
    assert not wired_check.is_doc_readback("grep -c alpha data.txt")


@needs_grep
def test_a_caller_without_requirement_text_is_unchanged(tmp_path: Path) -> None:
    assert wired_check.rerun_wired_check(tmp_path, _grep("intro"), 20)["passed"] is True


def test_requirement_line_cap_mirrors_the_contract() -> None:
    assert wired_check.REQUIREMENT_LINE_CHARS == ask_contract.REQUIREMENT_LINE_CHARS


def _sizing(texts: list[str]) -> str:
    rows = [{"id": f"R{n}", "source_text": t, "anchor": t, "surface": "internal", "status": "open",
             "claimed_by": [PLAN], "wired": False, "met_by": []} for n, t in enumerate(texts, 1)]
    doc = {
        "schema": "sizing-object", "intent": "doc", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "requirement_register": {"rows": rows},
    }
    return yaml.safe_dump(doc, sort_keys=False)


def _land(tmp_path: Path, texts: list[str], command: str, demoted: list):
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / REL).write_text(_sizing(texts), encoding="utf-8")
    (tmp_path / ".git").mkdir()
    items = [{"id": f"R{n}", "status": "met", "wired": True, "command": command, "observed": "readback matched"}
             for n in range(1, len(texts) + 1)]
    rl.apply_verdict(tmp_path, REL, {"items": items}, run_id="run-1", sha="abc1234", wired_demoted=demoted)
    return rr.read_register((tmp_path / REL).read_text(encoding="utf-8")).rows


@needs_grep
def test_landing_a_matching_readback_is_met_and_wired(tmp_path: Path) -> None:
    demoted: list = []
    row = _land(tmp_path, [TEXT], _grep(TEXT), demoted)[0]
    assert row["status"] == "met" and row["wired"] is True and demoted == []


@needs_grep
def test_one_grep_cited_by_two_rows_credits_only_the_row_whose_text_it_carries(tmp_path: Path) -> None:
    demoted: list = []
    rows = _land(tmp_path, [TEXT, SECOND], _grep(TEXT), demoted)
    assert (rows[0]["status"], rows[0]["wired"]) == ("met", True)
    assert (rows[1]["status"], rows[1]["wired"]) == ("partial", False)
    assert demoted == [{"id": "R2", "command": _grep(TEXT), "reason": wired_check.READBACK_LACKS_TEXT}]


def test_landing_a_mismatched_pattern_is_partial_with_a_named_reason(tmp_path: Path) -> None:
    demoted: list = []
    row = _land(tmp_path, [TEXT], _grep("intro"), demoted)[0]
    assert row["status"] == "partial" and row["wired"] is False
    assert demoted[0]["reason"] == wired_check.READBACK_LACKS_TEXT
