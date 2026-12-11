
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _clear_clone_root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_CLONE_ROOT", raising=False)


@pytest.fixture(autouse=True)
def _no_real_settle_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    tlr = sys.modules.get("coordinator_core.ops.test_leg_run")
    if tlr is not None:
        monkeypatch.setattr(tlr, "RETRY_DELAY_S", 0.0)


def stub_own_write_claims(monkeypatch: pytest.MonkeyPatch, session: str) -> None:
    """`session` holds a live write claim on every path: the claim witness review_prep adoption requires."""
    from coordinator_core.session import claim_index, liveness

    class _Found(dict):
        recorded_kind = None

    def lookup(paths, **kw):
        found = _Found({p: [session] for p in paths})
        found.recorded_kind = {p: {session: "write"} for p in paths}
        return found

    monkeypatch.setattr(claim_index, "lookup", lookup)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid == session)


def build_spec_backlink_corpus(root: Path) -> dict[str, Path]:
    docs_plans = root / "docs" / "plans"
    archive_specs_dir = root / "archive" / "specs" / "2026-08"
    state_sizings = root / "state" / "sizings"
    docs_plans.mkdir(parents=True, exist_ok=True)
    archive_specs_dir.mkdir(parents=True, exist_ok=True)
    state_sizings.mkdir(parents=True, exist_ok=True)

    def _plan_frontmatter(
        title: str,
        plan_id: str | None,
        deliverable_id: str | None,
        *,
        plan_id_present: bool = True,
        deliverable_id_present: bool = True,
    ) -> str:
        lines = [
            "---",
            f'title: "{title}"',
            "created: 2026-08-13",
            "author: agent-klabauter-em",
            "status: draft",
        ]
        if plan_id_present:
            value = "null" if plan_id is None else f'"{plan_id}"'
            lines.append(f"plan_id: {value}")
        if deliverable_id_present:
            value = "null" if deliverable_id is None else f'"{deliverable_id}"'
            lines.append(f"deliverable_id: {value}")
        lines.append("scope_mode: feature")
        lines.append("---")
        lines.append("")
        lines.append(f"# {title}")
        lines.append("")
        return "\n".join(lines)


    plan_full = docs_plans / "2026-08-13-fixture-plan-full.md"
    plan_full.write_text(
        _plan_frontmatter(
            "fixture plan full",
            "pln-fixture-plan-full-aaaaaa",
            "dlv-fixture-plan-full-bbbbbb",
        ),
        encoding="utf-8",
    )

    plan_dlv_only = docs_plans / "2026-08-13-fixture-plan-dlv-only.md"
    plan_dlv_only.write_text(
        _plan_frontmatter(
            "fixture plan dlv only",
            None,
            "dlv-fixture-plan-dlv-only-cccccc",
            plan_id_present=False,
        ),
        encoding="utf-8",
    )

    plan_pln_only = docs_plans / "2026-08-13-fixture-plan-pln-only.md"
    plan_pln_only.write_text(
        _plan_frontmatter(
            "fixture plan pln only",
            "pln-fixture-plan-pln-only-dddddd",
            None,
            deliverable_id_present=False,
        ),
        encoding="utf-8",
    )

    plan_null_ids = docs_plans / "2026-08-13-fixture-plan-null-ids.md"
    plan_null_ids.write_text(
        _plan_frontmatter("fixture plan null ids", None, None),
        encoding="utf-8",
    )

    plan_no_ids = docs_plans / "2026-08-13-fixture-plan-no-ids.md"
    plan_no_ids.write_text(
        _plan_frontmatter(
            "fixture plan no ids",
            None,
            None,
            plan_id_present=False,
            deliverable_id_present=False,
        ),
        encoding="utf-8",
    )

    shared_dlv = "dlv-fixture-shared-eeeeee"
    plan_ambiguous_a = docs_plans / "2026-08-13-fixture-plan-ambiguous-a.md"
    plan_ambiguous_a.write_text(
        _plan_frontmatter(
            "fixture plan ambiguous a",
            "pln-fixture-plan-ambiguous-a-ffffff",
            shared_dlv,
        ),
        encoding="utf-8",
    )
    plan_ambiguous_b = docs_plans / "2026-08-13-fixture-plan-ambiguous-b.md"
    plan_ambiguous_b.write_text(
        _plan_frontmatter(
            "fixture plan ambiguous b",
            "pln-fixture-plan-ambiguous-b-111111",
            shared_dlv,
        ),
        encoding="utf-8",
    )


    archived_full = archive_specs_dir / "2026-08-01-fixture-archived-full.md"
    archived_full.write_text(
        _plan_frontmatter(
            "fixture archived full",
            "pln-fixture-archived-full-222222",
            "dlv-fixture-archived-full-333333",
        ),
        encoding="utf-8",
    )

    archived_no_ids = archive_specs_dir / "2026-08-01-fixture-archived-no-ids.md"
    archived_no_ids.write_text(
        _plan_frontmatter(
            "fixture archived no ids",
            None,
            None,
            plan_id_present=False,
            deliverable_id_present=False,
        ),
        encoding="utf-8",
    )


    sizing_with_dlv = state_sizings / "2026-08-13-fixture-sizing-with-dlv.yaml"
    sizing_with_dlv.write_text(
        "\n".join(
            [
                "schema: sizing-object",
                'intent: "fixture sizing with a deliverable_id"',
                "intent_source: pm-verbatim",
                'deliverable_id: "dlv-fixture-sizing-with-dlv-444444"',
                "estimate:",
                "  tshirt: XS",
                "  provisional: true",
                "route: dispatch",
                "",
            ]
        ),
        encoding="utf-8",
    )

    sizing_without_dlv = state_sizings / "2026-08-13-fixture-sizing-without-dlv.yaml"
    sizing_without_dlv.write_text(
        "\n".join(
            [
                "schema: sizing-object",
                'intent: "fixture sizing without a deliverable_id"',
                "intent_source: pm-verbatim",
                "estimate:",
                "  tshirt: S",
                "  provisional: true",
                "route: dispatch",
                "",
            ]
        ),
        encoding="utf-8",
    )


    citing_file = root / "coordinator_core" / "fixture_citer.py"
    citing_file.parent.mkdir(parents=True, exist_ok=True)
    citing_file.write_text(
        "\n".join(
            [
                '"""',
                "Fixture module carrying one real spec-backlink citation line and",
                "one decoy prose mention that must NOT be treated as a citation.",
                '"""',
                "",
                "# Spec backlink: docs/plans/2026-08-13-fixture-plan-full.md § AC1",
                "",
                "def note() -> str:",
                '    """See docs/plans/2026-08-13-fixture-plan-full.md for background',
                "    (mentioned here in prose, not as a backlink citation line).",
                '    """',
                '    return "fixture"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    return {
        "root": root,
        "docs_plans": docs_plans,
        "archive_specs_dir": archive_specs_dir,
        "state_sizings": state_sizings,
        "plan_full": plan_full,
        "plan_dlv_only": plan_dlv_only,
        "plan_pln_only": plan_pln_only,
        "plan_null_ids": plan_null_ids,
        "plan_no_ids": plan_no_ids,
        "plan_ambiguous_a": plan_ambiguous_a,
        "plan_ambiguous_b": plan_ambiguous_b,
        "archived_full": archived_full,
        "archived_no_ids": archived_no_ids,
        "sizing_with_dlv": sizing_with_dlv,
        "sizing_without_dlv": sizing_without_dlv,
        "citing_file": citing_file,
    }


@pytest.fixture
def spec_backlink_corpus(tmp_path: Path) -> dict[str, Path]:
    return build_spec_backlink_corpus(tmp_path)
