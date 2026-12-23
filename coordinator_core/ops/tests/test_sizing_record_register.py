"""
coordinator_core.ops.tests.test_sizing_record_register — the "sizing.record_register" writer.

Run (from repo root):
    python3 -m pytest coordinator_core/ops/tests/test_sizing_record_register.py -q
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.sizing_record_register as mod
from coordinator_core.authz.classification import OP_CLASSIFICATION
from coordinator_core.frontmatter.schema_validate import validate_frontmatter
from coordinator_core.op_scopes import _OP_KEY_SCOPE
from coordinator_core.ops._registry_map import OP_MODULE_MAP

_REL = "state/sizings/20260101-a.yaml"

_BASE = [
    "schema: sizing-object",
    "intent: Test intent, verbatim.",
    "estimate:",
    "  tshirt: XL",
    "  provisional: true",
    "route: pm-decision",
    "detents: []",
    "fork: null",
    "xl_exit: null",
    "status: routed",
    "premise:",
    "  provenance: read",
    "  evidence: test fixture",
]

_RULING = {"source": "pm", "quote": "later", "ref": "t1", "on": "2026-10-09"}


def _row(rid: str, **extra) -> dict:
    return {"id": rid, "source_text": f"text {rid}", "surface": "api", "status": "open", **extra}


def _register(*rows: dict, **extra) -> dict:
    return {"sources": [{"doc": "docs/x.md", "ref": "abc"}], "rows": list(rows), **extra}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _seed(repo: Path, newline: str = "\n") -> Path:
    path = repo / _REL
    path.parent.mkdir(parents=True)
    path.write_bytes((newline.join(_BASE) + newline).encode("utf-8"))
    return path


def _run(repo: Path, register, **extra) -> dict:
    params = {"sizing": _REL, "register": register, **extra}
    return mod._handler(params, repo_root=repo / ".git")


def _doc(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_registration_quad() -> None:
    assert OP_CLASSIFICATION["sizing.record_register"].name == "MUTATING"
    assert OP_MODULE_MAP["sizing.record_register"] == mod.__name__
    assert _OP_KEY_SCOPE["sizing.record_register"] == "common_dir"


def test_valid_write_validates_against_schema(repo):
    p = _seed(repo)
    r = _run(repo, _register(_row("a"), _row("b")))
    assert r["exit_code"] == 0 and r["applied"] is True, r
    doc = _doc(p)
    assert [x["id"] for x in doc["requirement_register"]["rows"]] == ["a", "b"]
    assert validate_frontmatter(doc, mod._SIZING_SCHEMA_PATH) == []
    assert doc["route"] == "pm-decision"


def test_input_rollup_is_replaced_by_computed(repo):
    p = _seed(repo)
    bogus = {"open": 99, "partial": 0, "met": 0, "deferred": 0, "waived": 0}
    r = _run(repo, _register(_row("a"), _row("b", status="partial"), rollup=bogus))
    assert r["exit_code"] == 0, r
    rollup = _doc(p)["requirement_register"]["rollup"]
    assert rollup["open"] == 1 and rollup["partial"] == 1
    assert rollup["coverage"] == {"met": 0, "total": 2}
    assert r["rollup"]["open"] == 1


def test_sources_kept_verbatim(repo):
    p = _seed(repo)
    reg = _register(_row("a"))
    reg["sources"] = [{"doc": "docs/x.md", "ref": "abc"}, {"doc": "docs/y.md", "ref": "§2"}]
    assert _run(repo, reg)["exit_code"] == 0
    assert _doc(p)["requirement_register"]["sources"] == reg["sources"]


@pytest.mark.parametrize(
    "params",
    [
        {"sizing": "", "register": {"x": 1}},
        {"sizing": _REL},
        {"sizing": _REL, "register": ["not", "a", "mapping"]},
        {"sizing": "../../etc/x.yaml", "register": _register(_row("a"))},
        {"sizing": "state/sizings/absent.yaml", "register": _register(_row("a"))},
        {"sizing": _REL, "register": _register(_row("a"), _row("a"))},
        {"sizing": _REL, "register": _register(_row("a", status="deferred"))},
        {"sizing": _REL, "register": _register(_row("a", surface="bogus"))},
        {
            "sizing": _REL,
            "register": _register({"id": "a", "surface": "api", "status": "open"}),
        },
    ],
)
def test_refusals_leave_bytes_unchanged(repo, params):
    p = _seed(repo)
    before = p.read_bytes()
    r = mod._handler(params, repo_root=repo / ".git")
    assert r["exit_code"] == 1 and r["applied"] is False and r["error"], r
    assert p.read_bytes() == before


def test_refusal_messages_name_ids(repo):
    _seed(repo)
    assert "a" in _run(repo, _register(_row("a"), _row("a")))["error"]
    assert "z" in _run(repo, _register(_row("z", status="waived")))["error"]


def _seed_with_turn(repo: Path, text: str) -> Path:
    path = _seed(repo)
    path.write_text(
        path.read_text(encoding="utf-8") + f"pm_verbatims:\n- turn: 1\n  ts: '2026-10-22T15:21:47Z'\n  text: {text}\n",
        encoding="utf-8",
    )
    return path


def test_supersede_records_when_a_row_carries_the_turn_verbatim(repo):
    path = _seed_with_turn(repo, "fix the coverage check")
    assert _run(repo, _register(_row("R0")), supersede=True)["exit_code"] != 0
    out = _run(repo, _register(_row("R1", source_text="> fix the coverage check (relayed)")), supersede=True)
    assert out["exit_code"] == 0 and out["applied"] is True
    assert _doc(path)["requirement_register"]["rows"][0]["id"] == "R1"


def test_supersede_refuses_when_no_row_carries_any_of_the_turn(repo):
    path = _seed_with_turn(repo, "fix the coverage check")
    before = path.read_bytes()
    out = _run(repo, _register(_row("R1", source_text="something else entirely")), supersede=True)
    assert out["exit_code"] == 1 and "turn 1" in out["message"]
    assert path.read_bytes() == before


def test_ruled_deferred_row_is_accepted(repo):
    _seed(repo)
    r = _run(repo, _register(_row("a", status="deferred", ruling=_RULING)))
    assert r["exit_code"] == 0, r


def test_identical_rewrite_is_a_noop(repo):
    p = _seed(repo)
    assert _run(repo, _register(_row("a")))["applied"] is True
    before = p.read_bytes()
    r = _run(repo, _register(_row("a")))
    assert r["exit_code"] == 0 and r["applied"] is False
    assert p.read_bytes() == before


def test_different_register_needs_supersede(repo):
    p = _seed(repo)
    _run(repo, _register(_row("a")))
    before = p.read_bytes()
    r = _run(repo, _register(_row("a"), _row("b")))
    assert r["exit_code"] == 1 and "supersede" in r["error"]
    assert p.read_bytes() == before
    r = _run(repo, _register(_row("a"), _row("b")), supersede=True)
    assert r["exit_code"] == 0 and r["applied"] is True
    assert len(_doc(p)["requirement_register"]["rows"]) == 2


@pytest.mark.parametrize("extra", [{}, {"supersede": True}])
def test_row_defaults_in_every_mode(repo, extra):
    p = _seed(repo)
    bare = {"id": "a", "source_text": "text a"}
    r = _run(repo, {"sources": [{"doc": "d.md", "ref": "r"}], "rows": [bare]}, **extra)
    assert r["exit_code"] == 0, r
    row = _doc(p)["requirement_register"]["rows"][0]
    assert (row["status"], row["surface"], row["claimed_by"]) == ("open", "internal", [])
    again = _run(repo, {"sources": [{"doc": "d.md", "ref": "r"}], "rows": [bare]}, **extra)
    assert again["exit_code"] == 0 and again["applied"] is False


@pytest.mark.parametrize(
    "sources",
    [None, [], [{"doc": "d.md"}], [{"doc": "d.md", "ref": ""}], ["d.md"]],
    ids=["missing", "empty", "doc_only", "blank_ref", "not_mapping"],
)
def test_empty_sources_refused_with_shape(repo, sources):
    p = _seed(repo)
    before = p.read_bytes()
    reg = {"rows": [_row("a")]}
    if sources is not None:
        reg["sources"] = sources
    r = _run(repo, reg)
    assert r["exit_code"] == 1 and r["applied"] is False and "{doc, ref}" in r["error"], r
    assert p.read_bytes() == before


def _seed_unbacked_unrelated(repo: Path) -> Path:
    path = _seed_with_turn(repo, "fix the coverage check")
    doc = _doc(path)
    doc["requirement_register"] = _register(_row("a"), unrelated_turns=[{"turn": 1, "reason": "conversational"}])
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_amend_keeps_an_on_disk_unbacked_unrelated_entry(repo):
    p = _seed_unbacked_unrelated(repo)
    r = _run(repo, {"rows": [{"id": "b", "source_text": "text b"}]}, amend=True)
    assert r["exit_code"] == 0 and r["applied"] is True, r
    assert _doc(p)["requirement_register"]["unrelated_turns"] == [{"turn": 1, "reason": "conversational"}]


def test_amend_refuses_a_new_or_changed_unbacked_unrelated_entry(repo):
    p = _seed_unbacked_unrelated(repo)
    before = p.read_bytes()
    r = _run(repo, {"unrelated_turns": [{"turn": 1, "reason": "off topic"}]}, amend=True)
    assert r["exit_code"] == 1 and r["applied"] is False and "turn 1" in str(r), r
    assert p.read_bytes() == before


def test_amend_without_sources_on_recorded_register_records(repo):
    p = _seed(repo)
    assert _run(repo, _register(_row("a")))["applied"] is True
    r = _run(repo, {"rows": [{"id": "b", "source_text": "text b"}]}, amend=True)
    assert r["exit_code"] == 0 and r["applied"] is True, r
    assert [x["id"] for x in _doc(p)["requirement_register"]["rows"]] == ["a", "b"]


def test_crlf_sizing_stays_crlf(repo):
    p = _seed(repo, newline="\r\n")
    assert _run(repo, _register(_row("a")))["exit_code"] == 0
    raw = p.read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_no_process_spawned(repo, monkeypatch):
    _seed(repo)

    def boom(*a, **k):
        raise AssertionError("spawn on the op path")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert _run(repo, _register(_row("a")))["exit_code"] == 0


def test_visual_surface_row_records_and_unknown_surface_is_refused(repo):
    p = _seed(repo)
    r = _run(repo, _register(_row("v", surface="visual")))
    assert r["exit_code"] == 0 and r["applied"] is True, r
    doc = _doc(p)
    assert doc["requirement_register"]["rows"][0]["surface"] == "visual"
    assert validate_frontmatter(doc, mod._SIZING_SCHEMA_PATH) == []
    before = p.read_bytes()
    bad = _run(repo, _register(_row("w", surface="hologram")), supersede=True)
    assert bad["exit_code"] != 0 and p.read_bytes() == before


@pytest.mark.parametrize("overlay", [
    {"rows": [{"id": "R1", "status": "deferred", "ruling": _RULING}]},
    {"rows": [{"id": "R1", "status": "waived", "ruling": _RULING}]},
    {"rows": [{"id": "R1", "anchor": "design note"}]},
    {"rows": [{"id": "R1", "source_text": "Accept sparse grading"}]},
    {"drop": ["R1"]},
])
def test_original_pm_obligation_survives_unverified_amendment(repo, overlay):
    path = _seed(repo)
    assert _run(repo, _register(_row("R1", anchor="pm_verbatims turn 1")))["applied"]
    before = path.read_bytes()
    result = _run(repo, overlay, amend=True)
    assert result["exit_code"] == 1 and "R1" in result["error"]
    assert path.read_bytes() == before


_TURN_1, _TURN_2 = "fix the coverage check", "add retry to the uploader"
_QUOTED = f'"{_TURN_1}" is another ask; rule-out:T2'


def _seed_swept(repo: Path, *turns: str) -> Path:
    path = _seed(repo)
    numbered = list(enumerate(turns or (_TURN_1, _TURN_2), start=1))
    path.write_text(
        path.read_text(encoding="utf-8")
        + "pm_verbatims:\n" + "".join(f"- turn: {n}\n  text: {t}\n" for n, t in numbered),
        encoding="utf-8",
    )
    rows = [_row(f"R{n}", source_text=t, anchor=f"pm_verbatims turn {n}") for n, t in numbered]
    assert _run(repo, _register(*rows))["applied"]
    return path


@pytest.mark.parametrize("overlay", [
    {"drop": ["R1"]},
    {"drop": ["R1"], "unrelated_turns": [{"turn": 1, "reason": "another ask; rule-out:T2"}]},
    {"drop": ["R1"], "unrelated_turns": [{"turn": 2, "reason": f'"{_TURN_2}" is another ask; rule-out:T1'}]},
    {"drop": ["R1", "R2"], "unrelated_turns": [{"turn": 1, "reason": _QUOTED}]},
], ids=["no_entry", "no_quote", "other_turn", "one_named_one_not"])
def test_pm_row_drop_without_a_backed_entry_is_refused(repo, overlay):
    path = _seed_swept(repo)
    before = path.read_bytes()
    result = _run(repo, overlay, amend=True)
    assert result["exit_code"] == 1 and result["applied"] is False, result
    assert path.read_bytes() == before


def test_pm_row_of_a_backed_unrelated_turn_is_dropped_and_the_entry_stays(repo):
    path = _seed_swept(repo)
    entry = {"turn": 1, "reason": _QUOTED}
    result = _run(repo, {"drop": ["R1"], "unrelated_turns": [entry]}, amend=True)
    assert result["exit_code"] == 0 and result["applied"] is True, result
    register = _doc(path)["requirement_register"]
    assert [r["id"] for r in register["rows"]] == ["R2"] and register["unrelated_turns"] == [entry]


_TURN_3 = "rename the export button"


def _entry(turn: int, out: int) -> dict:
    return {"turn": turn, "reason": f'"{(_TURN_1, _TURN_2, _TURN_3)[turn - 1]}" is another ask; rule-out:T{out}'}


@pytest.mark.parametrize("turns, outs", [
    ((_TURN_1, _TURN_2), ((1, 2), (2, 1))),
    ((_TURN_1, _TURN_2, _TURN_3), ((1, 2), (2, 3), (3, 1))),
    ((_TURN_1, _TURN_2, _TURN_3), ((1, 2), (2, 3))),
], ids=["pair", "ring", "chain"])
def test_turns_that_rule_each_other_out_keep_their_rows(repo, turns, outs):
    path = _seed_swept(repo, *turns)
    before = path.read_bytes()
    overlay = {
        "drop": [f"R{t}" for t, _ in outs], "unrelated_turns": [_entry(t, o) for t, o in outs],
        "rows": [_row("R9", anchor="em_brief a")],
    }
    result = _run(repo, overlay, amend=True)
    assert result["exit_code"] == 1 and result["applied"] is False, result
    assert path.read_bytes() == before


def test_a_turn_an_earlier_drop_was_ruled_out_by_cannot_be_dropped_later(repo):
    path = _seed_swept(repo, _TURN_1, _TURN_2, _TURN_3)
    assert _run(repo, {"drop": ["R1"], "unrelated_turns": [_entry(1, 2)]}, amend=True)["applied"]
    before = path.read_bytes()
    result = _run(repo, {"drop": ["R2"], "unrelated_turns": [_entry(2, 3)]}, amend=True)
    assert result["exit_code"] == 1 and "R2" in result["error"], result
    assert path.read_bytes() == before


def test_a_turn_ruled_out_by_one_without_a_row_keeps_its_row(repo):
    path = _seed(repo)
    path.write_text(
        path.read_text(encoding="utf-8") + f"pm_verbatims:\n- turn: 1\n  text: {_TURN_1}\n- turn: 2\n  text: {_TURN_2}\n",
        encoding="utf-8",
    )
    rows = [_row("R1", source_text=_TURN_1, anchor="pm_verbatims turn 1"), _row("R2", source_text=_TURN_2, anchor="em_brief a")]
    assert _run(repo, _register(*rows))["applied"]
    result = _run(repo, {"drop": ["R1"], "unrelated_turns": [_entry(1, 2)]}, amend=True)
    assert result["exit_code"] == 1 and "R1" in result["error"], result
