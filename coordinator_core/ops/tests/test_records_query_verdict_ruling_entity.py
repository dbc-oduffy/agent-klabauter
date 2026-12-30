"""records.query rows for delivery-verdict and ruling carry path + observed_at and
validate against the cockpit DeliveryVerdictSummary / RulingSummary entities."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import jsonschema
import pytest

import coordinator_core.ops  # noqa: F401 — populates the op registry
from coordinator_core.contract.cockpit_schema.entities.delivery_verdict_summary import (
    DeliveryVerdictSummary,
)
from coordinator_core.contract.cockpit_schema.entities.ruling_summary import RulingSummary
from coordinator_core.ops.emit.validate import _entity_schema_path
from coordinator_core.ops.records_query import _handler

_VERDICT = """\
---
kind: delivery-verdict
plan_id: pln-x-111111
head_sha: b4f0251f6774ec0b4311615b45bb8aba9fd8fca2
recorded_at: '2026-10-13T12:26:52.469079Z'
session_id: ''
delivery:
  verdict: PASS
  unbacked: []
criterion:
  status: met
  observation: Falsifier passes.
  sidecar: null
foreign_claims: []
---
VERDICT-BODY-SENTINEL
"""

_REJUDGE = """\
---
kind: criterion-rejudge
plan_id: pln-x-111111
head_sha: b4f0251f6774ec0b4311615b45bb8aba9fd8fca2
recorded_at: '2026-10-14T12:26:52.469079Z'
session_id: s1
criterion:
  status: met
  observation: Observed.
  sidecar: null
  register_rows:
  - id: r1
    status: met
---
"""

_REVERIFY = """\
---
kind: tests-reverify
plan_id: pln-x-111111
recorded_at: '2026-10-15T12:26:52.469079Z'
session_id: s1
tests:
  status: pass
  run: 4
  failed: 0
  sidecar: null
  baseline: null
---
"""

_ZERO_CLAIM = _VERDICT.replace("verdict: PASS", "verdict: null").replace(
    "kind: delivery-verdict", "kind: delivery-verdict\nsupersedes: state/runs/r.md")

_REPO_ROOT = Path(__file__).resolve().parents[3]

_FENCED_RULING = """\
---
title: "APM ruling: sizing"
date: 2026-10-08
ruled_by: coordinator:apm
from: apm
created: 2026-10-08
---
RULING-BODY-SENTINEL
"""

_FENCELESS_RULING = "No fence here.\nFENCELESS-BODY-SENTINEL\n"


@pytest.fixture()
def repo(tmp_path: Path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "delivery-verdicts" / "2026-10").mkdir(parents=True)
    (root / "state" / "rulings").mkdir(parents=True)
    (root / "state" / "apm-rulings").mkdir(parents=True)
    (root / "state/delivery-verdicts/2026-10/v.md").write_text(_VERDICT, encoding="utf-8")
    (root / "state/rulings/fenced.md").write_text(_FENCED_RULING, encoding="utf-8")
    (root / "state/apm-rulings/fenceless.md").write_text(_FENCELESS_RULING, encoding="utf-8")
    return root / ".git"


def _rows(repo: Path, record_type: str, **extra) -> list[dict]:
    return _handler(
        params={"type": record_type, "format": "json", "limit": 0, **extra}, repo_root=repo
    )["records"]


def _ruling_entity(row: dict) -> RulingSummary:
    fm = row["frontmatter"]
    return RulingSummary.model_validate({
        "path": row["path"], "observed_at": row["observed_at"],
        "title": fm.get("title"), "from": fm.get("from"),
        "created": fm.get("created"), "source": fm.get("source"),
        "decision": fm.get("decision"), "pm_must_see": fm.get("pm_must_see"),
    })


def _verdict_entity(row: dict) -> DeliveryVerdictSummary:
    """The row as a consumer projects it: named keys only, an absent block as null."""
    fm = row["frontmatter"]

    def block(name: str, *keys: str) -> dict | None:
        raw = fm.get(name)
        return None if raw is None else {k: raw[k] for k in keys}

    tests = block("tests", "status", "run", "failed", "sidecar")
    if tests is not None:
        tests["skipped"] = fm["tests"].get("skipped", False)
    doc = {
        "path": row["path"],
        "kind": fm["kind"],
        "observed_at": row["observed_at"],
        "plan_id": fm.get("plan_id"),
        "head_sha": fm.get("head_sha"),
        "recorded_at": fm.get("recorded_at"),
        "session_id": fm.get("session_id"),
        "supersedes": fm.get("supersedes"),
        "delivery": block("delivery", "verdict", "unbacked"),
        "criterion": block("criterion", "status", "observation", "sidecar"),
        "tests": tests,
        "foreign_claims": fm.get("foreign_claims", []),
    }
    schema = json.loads(_entity_schema_path("delivery-verdict-summary").read_text(encoding="utf-8"))
    jsonschema.validate(doc, schema)
    return DeliveryVerdictSummary.model_validate(doc)


def test_every_verdict_record_kind_validates_against_entity_and_vendored_schema(repo):
    folder = repo.parent / "state/delivery-verdicts/2026-10"
    (folder / "rejudge.md").write_text(_REJUDGE, encoding="utf-8")
    (folder / "reverify.md").write_text(_REVERIFY, encoding="utf-8")
    (folder / "zero-claim.md").write_text(_ZERO_CLAIM, encoding="utf-8")
    by = {Path(r["path"]).stem: _verdict_entity(r) for r in _rows(repo, "delivery-verdict")}
    assert set(by) == {"v", "rejudge", "reverify", "zero-claim"}
    assert by["v"].kind == "delivery-verdict" and by["v"].delivery.verdict == "PASS"
    assert by["rejudge"].delivery is None and by["rejudge"].criterion.status == "met"
    assert by["reverify"].criterion is None and by["reverify"].tests.run == 4
    assert by["reverify"].tests.skipped is False
    assert by["zero-claim"].delivery.verdict is None
    assert by["zero-claim"].supersedes == "state/runs/r.md"


def test_every_verdict_record_in_this_repo_validates():
    corpus = _REPO_ROOT / "state" / "delivery-verdicts"
    files = list(corpus.rglob("*.md")) if corpus.is_dir() else []
    if not files:
        pytest.skip("no delivery-verdict corpus in this checkout")
    rows = _handler(
        params={"type": "delivery-verdict", "format": "json", "limit": 0}, repo_root=_REPO_ROOT / ".git"
    )["records"]
    kinds = Counter(_verdict_entity(r).kind for r in rows)
    print(dict(kinds))
    assert sum(kinds.values()) == len(files)


def test_fenced_and_fenceless_rulings_both_served_and_validate(repo):
    rows = {Path(r["path"]).name: r for r in _rows(repo, "ruling")}
    assert set(rows) == {"fenced.md", "fenceless.md"}
    fenced = _ruling_entity(rows["fenced.md"])
    assert fenced.title == "APM ruling: sizing" and fenced.from_ == "apm"
    fenceless = _ruling_entity(rows["fenceless.md"])
    assert fenceless.title is None and fenceless.pm_must_see is None


def test_fenceless_file_of_another_type_is_still_skipped(repo):
    handoffs = repo.parent / "state" / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "h.md").write_text("no fence\n", encoding="utf-8")
    assert _rows(repo, "handoff") == []


@pytest.mark.parametrize("record_type", ["delivery-verdict", "ruling"])
def test_observed_at_is_iso_utc_and_body_needs_include_body(repo, record_type):
    rows = _rows(repo, record_type)
    assert rows
    for row in rows:
        assert row["observed_at"].endswith("Z") and "T" in row["observed_at"]
        assert "body" not in row["frontmatter"]
    with_body = _rows(repo, record_type, include_body=True)
    assert with_body and all("BODY-SENTINEL" in r["frontmatter"]["body"] for r in with_body)
    assert all(r["observed_at"] for r in with_body)


def test_other_types_do_not_gain_observed_at(repo):
    handoffs = repo.parent / "state" / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "h.md").write_text("---\nkind: spinoff-roadmap\nstatus: open\n---\nb\n",
                                   encoding="utf-8")
    rows = _rows(repo, "handoff")
    assert rows and all("observed_at" not in r for r in rows)
