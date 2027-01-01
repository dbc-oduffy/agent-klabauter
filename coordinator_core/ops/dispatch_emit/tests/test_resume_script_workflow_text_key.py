"""A stored resume script is reused only while the workflow text embedded in it is unchanged."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb, halt_resume_record as hrr, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "run1"


def _plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugin"
    (root / "workflows").mkdir(parents=True)
    (root / "workflows" / "plan-blitz.mjs").write_text("plan v1", encoding="utf-8")
    (root / "workflows" / "roadmap-blitz.mjs").write_text("road v1", encoding="utf-8")
    monkeypatch.setattr(
        "coordinator_core.warm.caller_context.resolve_caller_context", lambda payload=None: SimpleNamespace(plugin_root=str(root))
    )
    return root


def test_hash_changes_with_either_source(tmp_path, monkeypatch) -> None:
    root = _plugin(tmp_path, monkeypatch)
    base = hrr.workflow_text_sha256()
    assert base == hrr.workflow_text_sha256()
    (root / "workflows" / "plan-blitz.mjs").write_text("plan v2", encoding="utf-8")
    plan_changed = hrr.workflow_text_sha256()
    assert plan_changed != base
    (root / "workflows" / "roadmap-blitz.mjs").write_text("road v2", encoding="utf-8")
    assert hrr.workflow_text_sha256() not in (base, plan_changed)


def test_unresolved_source_hashes_a_sentinel_unequal_to_resolved_and_to_the_other_source(tmp_path, monkeypatch) -> None:
    root = _plugin(tmp_path, monkeypatch)
    resolved = hrr.workflow_text_sha256()
    (root / "workflows" / "plan-blitz.mjs").unlink()
    no_plan = hrr.workflow_text_sha256()
    (root / "workflows" / "plan-blitz.mjs").write_text("plan v1", encoding="utf-8")
    (root / "workflows" / "roadmap-blitz.mjs").unlink()
    no_roadmap = hrr.workflow_text_sha256()
    assert len({resolved, no_plan, no_roadmap}) == 3


def test_matches_reads_a_record_stale_when_the_workflow_text_differs_or_is_absent(tmp_path, monkeypatch) -> None:
    root = _plugin(tmp_path, monkeypatch)
    (tmp_path / "plan.md").write_bytes(b"p")
    (tmp_path / "sizing.yaml").write_bytes(b"s")
    rd = tmp_path / "run"
    rd.mkdir()

    def current() -> dict:
        return {**hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"), "halt_head": "h"}

    stored = current()
    rec = {**hrr.build_record(composed_script_rel="s", hoisted_fragments={}, gate_verdict={}, landed_state_sha=None, fingerprint=stored), "resume_plan_rel": "plan.md"}
    assert hrr.matches(rec, current())
    (root / "workflows" / "plan-blitz.mjs").write_text("plan v2", encoding="utf-8")
    assert not hrr.matches(rec, current())
    legacy = {k: v for k, v in stored.items() if k != "workflow_text_sha256"}
    (root / "workflows" / "plan-blitz.mjs").write_text("plan v1", encoding="utf-8")
    assert not hrr.matches({**rec, "fingerprint": legacy}, current())


def _kept(tmp_path: Path, drop: str | None = None) -> Path:
    """A kept script whose resume record is current in every field the running engine compares, minus `drop`."""
    kept = record_dir(tmp_path, RUN) / hrb.COMPOSED_SCRIPT_FILE
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("// kept", encoding="utf-8")
    halted_run.write_halt_marker(kept.parent, halted="stopped", sizing_rel="sizing.yaml")
    fire_id, worker = hrb._stage_identity(tmp_path, RUN)
    fingerprint = {
        **hrr.fingerprint_for_run(tmp_path, kept.parent, "sizing.yaml", None),
        "fire_id": fire_id,
        "worker": worker,
        "revised_at": halted_run.revised_halt(kept.parent),
        "session_id": hrr.recorded_session_id(tmp_path, RUN),
    }
    fingerprint.pop(drop, None)
    rel = kept.relative_to(tmp_path).as_posix()
    hrr.write(kept.parent, {"schema": hrr.SCHEMA, "composed_script_rel": rel, "fingerprint": fingerprint})
    return kept


def test_kept_script_is_served_while_the_workflow_text_is_unchanged(tmp_path, monkeypatch) -> None:
    _plugin(tmp_path, monkeypatch)
    _kept(tmp_path)
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("rebuilt a current script"))
    assert hrb.recompose_script(tmp_path, RUN) == ("// kept", "")


def test_kept_script_recomposes_once_the_workflow_text_changes(tmp_path, monkeypatch) -> None:
    root = _plugin(tmp_path, monkeypatch)
    _kept(tmp_path)
    (root / "workflows" / "roadmap-blitz.mjs").write_text("road v2", encoding="utf-8")
    built = []
    monkeypatch.setattr(hrb, "build", lambda r, run_id: built.append(run_id))
    hrb.recompose_script(tmp_path, RUN)
    assert built == [RUN]


def test_kept_script_with_a_record_lacking_the_key_recomposes(tmp_path, monkeypatch) -> None:
    _plugin(tmp_path, monkeypatch)
    _kept(tmp_path, drop="workflow_text_sha256")
    built = []
    monkeypatch.setattr(hrb, "build", lambda r, run_id: built.append(run_id))
    hrb.recompose_script(tmp_path, RUN)
    assert built == [RUN]
