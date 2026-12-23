"""run_pins: pin sizing/plan/handoff bytes into the run record and resolve them after the originals vanish."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_pins
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = pytest.mark.complete

RUN = "ask-20261211T131844-7ab0fc"
SIZING = "state/sizings/2026-12/s.yaml"
PLAN = "docs/plans/2026-12/p.md"
HANDOFF = "docs/handoffs/h.md"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for rel, body in ((SIZING, "sizing: 1\n"), (PLAN, "# plan\n"), (HANDOFF, "# handoff\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    return root


def _rels() -> dict:
    return {"sizing": SIZING, "plan": PLAN, "handoff": HANDOFF}


def test_pin_then_resolve_after_the_originals_are_deleted(repo) -> None:
    run_pins.pin(repo, RUN, _rels())
    for rel in (SIZING, PLAN, HANDOFF):
        (repo / rel).unlink()
    assert run_pins.resolve(repo, RUN, SIZING).read_text(encoding="utf-8") == "sizing: 1\n"
    assert run_pins.resolve(repo, RUN, PLAN).read_text(encoding="utf-8") == "# plan\n"
    assert run_pins.resolve(repo, RUN, HANDOFF).read_text(encoding="utf-8") == "# handoff\n"
    assert run_pins.resolve(repo, RUN, "docs/other.md") is None


def test_manifest_records_kind_rel_and_sha256_under_the_record_dir(repo) -> None:
    run_pins.pin(repo, RUN, _rels())
    manifest = json.loads((record_dir(repo, RUN) / "pinned" / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest) == {"sizing", "plan", "handoff"}
    assert manifest["plan"]["rel"] == PLAN and len(manifest["plan"]["sha256"]) == 64


def test_repin_of_the_same_bytes_writes_nothing_and_changed_bytes_repin(repo) -> None:
    run_pins.pin(repo, RUN, _rels())
    pdir = record_dir(repo, RUN) / "pinned"
    before = {p: p.stat().st_mtime_ns for p in pdir.rglob("*") if p.is_file()}
    run_pins.pin(repo, RUN, _rels())
    assert {p: p.stat().st_mtime_ns for p in pdir.rglob("*") if p.is_file()} == before
    (repo / PLAN).write_text("# plan v2\n", encoding="utf-8")
    run_pins.pin(repo, RUN, _rels())
    assert run_pins.resolve(repo, RUN, PLAN).read_text(encoding="utf-8") == "# plan v2\n"


def test_missing_none_unsafe_and_unknown_sources_are_skipped_without_raising(repo) -> None:
    out = run_pins.pin(repo, RUN, {"sizing": SIZING, "plan": "docs/gone.md", "handoff": None, "extra": PLAN})
    assert set(out) == {"sizing"}
    assert run_pins.pin(repo, RUN, {"plan": "../escape.md", "handoff": "/abs.md"}).keys() == {"sizing"}


def test_a_bare_dot_source_is_skipped_not_raised(repo) -> None:
    assert run_pins.pin(repo, RUN, {"sizing": SIZING, "plan": ".", "handoff": "./"}).keys() == {"sizing"}


def test_a_skipped_source_keeps_the_earlier_pin(repo) -> None:
    run_pins.pin(repo, RUN, _rels())
    (repo / SIZING).unlink()
    assert set(run_pins.pin(repo, RUN, {"sizing": SIZING})) == {"sizing", "plan", "handoff"}
    assert run_pins.resolve(repo, RUN, SIZING) is not None


def test_resolve_refuses_a_pinned_copy_whose_bytes_drifted(repo) -> None:
    out = run_pins.pin(repo, RUN, _rels())
    out["plan"]["path"].write_text("tampered", encoding="utf-8")
    assert run_pins.resolve(repo, RUN, PLAN) is None
    assert run_pins.resolve(repo, RUN, SIZING) is not None
