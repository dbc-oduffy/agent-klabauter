"""coordinator-doc-new's plan, health-status and degradation-audit paths land in a month folder."""

from __future__ import annotations

import datetime
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_CLI_PATH = Path(__file__).resolve().parent.parent / "coordinator-doc-new.py"
_TODAY = "2026-11-03"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("coordinator_doc_new_month_under_test", _CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "doc_type, expected",
    [
        ("plan", f"docs/plans/2026-11/{_TODAY}-a-title.md"),
        ("health-status", f"state/health/2026-11/{_TODAY}-health-summary.md"),
    ],
)
def test_default_path_is_the_month_shard(cli, monkeypatch, doc_type, expected):
    monkeypatch.setattr(cli, "_today", lambda: _TODAY)
    assert cli._default_output_path(doc_type, "A title", None).replace("\\", "/") == expected


def test_existing_flat_health_summary_stays_put(cli, tmp_path):
    flat = tmp_path / "state" / "health" / f"{_TODAY}-health-summary.md"
    flat.parent.mkdir(parents=True)
    flat.write_text("x\n", encoding="utf-8")
    shard = tmp_path / "state" / "health" / "2026-11" / flat.name
    assert Path(cli._place_in_output_tree(str(shard), explicit=False)) == flat


def test_degradation_audit_lands_in_the_month_folder(cli, tmp_path):
    cli._write_deliverable_carry_degradation(str(tmp_path), "handoff", ValueError("boom"), None, "t")
    today = datetime.date.today().isoformat()
    name = f"{today}-handoff-deliverable-carry-degradation.jsonl"
    assert (tmp_path / "state" / "audits" / today[:7] / name).is_file()
    assert not (tmp_path / "state" / "audits" / name).exists()
