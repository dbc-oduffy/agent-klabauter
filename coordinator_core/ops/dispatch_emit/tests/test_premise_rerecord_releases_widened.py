"""A halted run's resume record is keyed on the plan's premise sidecar, so a premise re-record stales it."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

PLAN_REL = "docs/plans/p.md"
SIDECAR_REL = "docs/plans/p.evidence.yaml"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _fingerprint(root: Path) -> dict:
    return {**hrr.fingerprint_of(root, PLAN_REL, None, "abc123"), "revised_at": None}


def test_premise_sidecar_change_stales_the_stored_record(tmp_path: Path) -> None:
    _write(tmp_path, PLAN_REL, "plan\n")
    _write(tmp_path, SIDECAR_REL, "premises: {C1: {verdict: widened}}\n")
    record = {"fingerprint": _fingerprint(tmp_path)}
    assert hrr.matches(record, _fingerprint(tmp_path))

    _write(tmp_path, SIDECAR_REL, "premises: {C1: {verdict: 'yes'}}\n")
    assert not hrr.matches(record, _fingerprint(tmp_path))


def test_a_plan_with_no_sidecar_keeps_matching(tmp_path: Path) -> None:
    _write(tmp_path, PLAN_REL, "plan\n")
    record = {"fingerprint": _fingerprint(tmp_path)}
    assert record["fingerprint"]["premise_sidecar_sha256"] is None
    assert hrr.matches(record, _fingerprint(tmp_path))


def test_a_record_stored_before_the_sidecar_key_is_stale_once_a_sidecar_exists(tmp_path: Path) -> None:
    _write(tmp_path, PLAN_REL, "plan\n")
    stored = _fingerprint(tmp_path)
    del stored["premise_sidecar_sha256"]
    _write(tmp_path, SIDECAR_REL, "premises: {}\n")
    assert not hrr.matches({"fingerprint": stored}, _fingerprint(tmp_path))
