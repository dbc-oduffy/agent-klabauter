"""Month-tree readers return flat, sharded and moved records; engine writers that already write by month
use the path `write_rel` names."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from coordinator_core.completion_receipts.model import receipt_rel_path
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony.records_query import query_records
from coordinator_core.ops.dispatch_emit import reverify_delivery, verdict_supersession
from coordinator_core.ops.emit.sections import health
from coordinator_core.ops.review_mint.supersede import record_superseding_review
from coordinator_core.session.output_tree_layout import write_rel
from coordinator_core.usage import run_spend
from coordinator_core.win_portability import no_console_creationflags

_RECORD = "---\ntitle: {name}\ncreated: 2026-01-02\nstatus: active\nhealth: WATCH\n---\n\nbody\n"


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


@pytest.mark.parametrize(
    "record_type,tree,suffix",
    [
        ("review", "state/reviews", ".md"),
        ("health-status", "state/health", ".md"),
        ("subtractive-adjudication-record", "state/mise-inventory", "-adjudication.md"),
        ("ruling", "state/apm-rulings", ".md"),
        ("ruling", "state/rulings", ".md"),
    ],
)
def test_query_reads_flat_sharded_and_moved_records(tmp_path, record_type, tree, suffix):
    base = tmp_path / tree
    (base / "2026-01").mkdir(parents=True)
    (base / "drafts").mkdir()
    for rel in ("2026-01-01-flat", "2026-01/2026-01-02-sharded", "2026-01-03-moved", "drafts/2026-01-04-draft"):
        (base / f"{rel}{suffix}").write_text(_RECORD.format(name=rel.rpartition("/")[2]), encoding="utf-8")
    (base / f"2026-01-03-moved{suffix}").rename(base / "2026-01" / f"2026-01-03-moved{suffix}")

    paths = [r["path"] for r in query_records(record_type, tmp_path, limit=0)]

    assert sorted(paths) == [
        f"{tree}/2026-01-01-flat{suffix}",
        f"{tree}/2026-01/2026-01-02-sharded{suffix}",
        f"{tree}/2026-01/2026-01-03-moved{suffix}",
    ]


def test_health_section_reads_both_forms(tmp_path):
    base = tmp_path / "state" / "health"
    (base / "2026-01").mkdir(parents=True)
    for rel in ("2026-01-01-flat.md", "2026-01/2026-01-02-sharded.md"):
        (base / rel).write_text(_RECORD.format(name=rel[-10:]), encoding="utf-8")
    ctx = SimpleNamespace(
        central_state_root=tmp_path / "state", repo_name="r", provenance=lambda *a, **k: {},
    )

    records, malformed = health.collect(ctx)

    assert malformed == []
    assert sorted(r["path"] for r in records) == [
        "state/health/2026-01-01-flat.md", "state/health/2026-01/2026-01-02-sharded.md",
    ]


def test_completion_receipt_path_is_write_rel():
    concluded = "2026-03-04T05:06:07Z"
    assert receipt_rel_path("rcp-x-abcdef", concluded) == write_rel(
        "state/completion-receipts", "rcp-x-abcdef.md", concluded[:10]
    )


def test_spend_row_path_is_write_rel(tmp_path):
    out = run_spend.record_run(str(tmp_path), str(tmp_path), "wf-1", "other", scan={})
    assert out["spend_row"] == write_rel("state/spend", "wf-1.json", _month())


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_superseding_review_path_is_write_rel(tmp_path):
    def git(*args):
        return git_setup.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, capture_output=True, text=True, check=True, **no_console_creationflags(),
        ).stdout.strip()

    git("init", "-q")
    shas = []
    for name in ("a", "b"):
        (tmp_path / name).write_text(name)
        git("add", name)
        git("commit", "-q", "-m", f"{name}\n\nDeliverable-Id: dlv-sup-1")
        shas.append(git("rev-parse", "HEAD"))

    rel = record_superseding_review(
        repo_root=tmp_path, plan="pln-x-123456", commit_range={"base": shas[0], "head": shas[1]},
        wave_sidecar_paths=[], prep_sidecar=None, stage_returns=None, session_id="sess-1",
    )["record_path"]

    assert rel == write_rel("state/superseding-reviews", rel.rpartition("/")[2], _month())


def test_delivery_verdict_writers_use_write_rel_months(tmp_path, monkeypatch):
    monkeypatch.setattr(reverify_delivery, "_head_sha", lambda root: "a" * 40)
    written = [
        verdict_supersession.record_tests_supersession(
            repo_root=tmp_path, plan_id="pln-a", tests={"status": "PASS"}
        ),
        reverify_delivery.record_delivery_verdict(
            repo_root=tmp_path, supersedes="state/delivery-verdicts/old.md", plan_id="pln-a",
            head_sha="a" * 40, verdict="PASS", unbacked=[],
        ),
        reverify_delivery.record_criterion_rejudge(
            repo_root=tmp_path, plan_id="pln-a", head_sha="a" * 40,
            criterion={"status": "not_met"},
        ),
    ]
    for rel in written:
        name = rel.rpartition("/")[2]
        assert rel == write_rel("state/delivery-verdicts", name, _month())
        assert (tmp_path / rel).is_file()
