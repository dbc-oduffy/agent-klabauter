"""Pins the post-landing proof-class vocabulary of a requirement-register row and its schema."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

from coordinator_core.ops import requirement_register as rr

_SCHEMA = Path(rr.__file__).resolve().parents[1] / "frontmatter" / "schemas" / "sizing-object.schema.json"


def _row_schema() -> dict:
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    return schema["properties"]["requirement_register"]["properties"]["rows"]["items"]


def _row(**extra) -> dict:
    row = {"id": "R1", "source_text": "t", "surface": "internal", "status": "open"}
    row.update(extra)
    return row


def _valid(row: dict) -> bool:
    return not list(jsonschema.Draft202012Validator(_row_schema()).iter_errors(row))


def test_is_post_landing_both_sides():
    assert rr.is_post_landing({rr.ROW_PROOF_CLASS: rr.PROOF_POST_LANDING})
    assert not rr.is_post_landing({})
    assert not rr.is_post_landing({rr.ROW_PROOF_CLASS: "other"})
    assert not rr.is_post_landing(None)  # type: ignore[arg-type]


def test_constants():
    assert (rr.ROW_PROOF_CLASS, rr.PROOF_POST_LANDING) == ("proof_class", "post_landing")
    assert (rr.ROW_OWED, rr.ROW_POST_SERVE) == ("owed", "post_serve")
    assert (rr.POST_SERVE_DISCHARGED, rr.POST_SERVE_REOPENED) == ("discharged", "reopened")
    assert rr.STATUSES == ("open", "partial", "met", "deferred", "waived")


def test_schema_accepts_post_landing_row():
    row = _row(
        proof_class="post_landing",
        owed={"sha": "abc", "run_id": "r", "at": "2026-12-11"},
        post_serve={"verdict": "discharged", "sha": "abc", "evidence": "canary ok", "at": "2026-12-12"},
    )
    assert _valid(row)
    assert _valid(_row())


@pytest.mark.parametrize(
    "extra",
    [
        {"proof_class": "later"},
        {"owed": {"sha": "abc", "run_id": "r"}},
        {"owed": {"sha": "abc", "run_id": "r", "at": "x", "extra": 1}},
        {"post_serve": {"verdict": "maybe", "sha": "a", "evidence": "e", "at": "x"}},
        {"post_serve": {"verdict": "reopened", "sha": "a", "evidence": "e", "at": "x", "z": 1}},
    ],
)
def test_schema_still_refuses_malformed(extra):
    assert not _valid(copy.deepcopy(_row(**extra)))
