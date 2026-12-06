"""`sizing-assemble --drop-stray-turns` and `--count-stray-turns`: a relayed sizing keeps only the
session turns its intent quotes; the count form reads without writing.

Run (from repo root):
    python3 -m pytest coordinator_core/sizing_assemble/test_drop_stray_turns.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import coordinator_core.sizing_assemble as sa
from coordinator_core.frontmatter.schema_validate import validate_frontmatter
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.sizing_record_register import _SIZING_SCHEMA_PATH

_REL = "state/sizings/2026-11/20261101-relayed.yaml"
_QUOTED = "please distill the relay slice into the cut list for the new warp plan"
_ASK = f"Remove stray turns. The PM said: {_QUOTED}. Also tidy the register."
_STRAY_LONG = "agy grok codex status bar line shows the wrong model name again today"


def _row(rid: str, text: str, anchor: str) -> dict:
    return {"id": rid, "source_text": text, "anchor": anchor, "surface": "internal",
            "status": "open", "claimed_by": []}


def _sizing(*, r1_anchor: str = "relayed", turns: tuple[int, ...] = (22, 23, 30)) -> str:
    texts = {22: "please do, yes", 23: _STRAY_LONG, 30: _QUOTED}
    rows = [_row("R1", _ASK, r1_anchor)]
    if 22 in turns:
        rows += [_row("T22.1", "please do", "pm_verbatims turn 22, clause 1"),
                 _row("T22", "please do, yes", "pm_verbatims turn 22")]
    if 23 in turns:
        rows.append(_row("T23", _STRAY_LONG, "pm_verbatims turn 23"))
    if 30 in turns:
        rows.append(_row("T30", _QUOTED, "pm_verbatims turn 30"))
    rows.append(_row("S1", "an unrelated scout row", "scout"))
    doc = {
        "schema": "sizing-object",
        "intent": _ASK,
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "spec-dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "routed",
        "premise": {"provenance": "read", "evidence": "fixture"},
        "pm_verbatims": [
            {"turn": t, "ts": "2026-11-30T15:54:23Z", "text": texts[t]} for t in turns
        ],
        "requirement_register": {
            "sources": [{"doc": _REL, "ref": "pm_verbatims, ask"}],
            "rows": rows,
        },
    }
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100000)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / _REL).parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(repo: Path, text: str, rel: str = _REL) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_drop_removes_unquoted_turns_and_both_t_row_id_forms(repo):
    path = _write(repo, _sizing())
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    doc = _load(path)
    assert [v["turn"] for v in doc["pm_verbatims"]] == [30]
    register = doc["requirement_register"]
    assert [r["id"] for r in register["rows"]] == ["R1", "T30", "S1"]
    assert register["rows"][0]["anchor"] == "relayed"
    assert register["rollup"]["open"] == 3
    assert rr.coverage_gaps(doc) == []
    assert validate_frontmatter(doc, _SIZING_SCHEMA_PATH) == []


def test_drop_on_a_clean_sizing_is_a_no_op(repo):
    path = _write(repo, _sizing(turns=(30,)))
    before = path.read_bytes()
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    assert path.read_bytes() == before


def test_second_drop_changes_nothing(repo):
    path = _write(repo, _sizing())
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    after_first = path.read_bytes()
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    assert path.read_bytes() == after_first


def test_a_sizing_with_no_relayed_r1_is_refused_and_unchanged(repo, capsys):
    path = _write(repo, _sizing(r1_anchor="ask"))
    before = path.read_bytes()
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_BUSINESS_FAIL
    assert "relayed" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_every_turn_stray_drops_the_pm_verbatims_key(repo):
    path = _write(repo, _sizing(turns=(22, 23)))
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    doc = _load(path)
    assert "pm_verbatims" not in doc
    assert [r["id"] for r in doc["requirement_register"]["rows"]] == ["R1", "S1"]
    assert validate_frontmatter(doc, _SIZING_SCHEMA_PATH) == []


def test_unrelated_turn_entry_of_a_dropped_turn_goes_with_it(repo):
    doc = yaml.safe_load(_sizing(turns=(23, 30)))
    doc["requirement_register"]["rows"] = [
        r for r in doc["requirement_register"]["rows"] if r["id"] != "T23"
    ]
    doc["requirement_register"]["unrelated_turns"] = [{"turn": 23, "reason": "chat"}]
    path = _write(repo, yaml.safe_dump(doc, sort_keys=False, width=100000))
    assert sa.main(["--drop-stray-turns", "--write", _REL]) == sa.EXIT_OK
    assert "unrelated_turns" not in _load(path)["requirement_register"]


def test_drop_outside_the_sizings_home_is_refused(repo):
    path = _write(repo, _sizing(), rel="docs/x.yaml")
    before = path.read_bytes()
    assert sa.main(["--drop-stray-turns", "--write", "docs/x.yaml"]) == sa.EXIT_BUSINESS_FAIL
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "argv",
    [["--drop-stray-turns"], ["--drop-stray-turns", "--write", _REL, "--json"],
     ["--count-stray-turns", "--write", _REL],
     ["--count-stray-turns", "--drop-stray-turns", "--write", _REL]],
)
def test_malformed_forms_are_usage_errors(repo, argv):
    _write(repo, _sizing())
    assert sa.main(argv) == sa.EXIT_USAGE


def test_count_reports_the_stray_sizings_without_writing(repo, capsys):
    stray = _write(repo, _sizing())
    clean = _write(repo, _sizing(turns=(30,)), rel="state/sizings/20261102-clean.yaml")
    plain = _write(repo, _sizing(r1_anchor="ask"), rel="state/sizings/20261103-plain.yaml")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (stray, clean, plain)}
    assert sa.main(["--count-stray-turns"]) == sa.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["scanned"] == 3
    assert report["relayed_r1"] == 2
    assert report["relayed_r1_with_t_rows"] == 2
    assert report["stray_sizings"] == 1
    assert report["stray_rows"] == 3
    assert report["stray"] == [{"sizing": _REL, "turns": [22, 23], "rows": ["T22.1", "T22", "T23"]}]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before} == before
