"""A first stage adopts the submitting session's own dirty paths; a peer-claimed path stays foreign."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, land_run, measured_rev, own_checkpoint_paths, requirements_ledger
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo
from coordinator_core.session import scope, touch_record

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING_REL = "state/sizings/2026-12-04-fixture.yaml"
RUN = "warp-2026-12-04-fixture-cdffc5-20261204T051056-f97c57"
OWN_A = "pkg/own_a.py"
OWN_B = "pkg/own_b.py"
PEER = "pkg/peer.py"
WRITES = [OWN_A, OWN_B, PEER]
S = "sess-own"
P = "sess-peer"
PLAN = "docs/plans/p.md"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Three committed files edited dirty; S last touched OWN_A and OWN_B, a live peer P claims PEER."""
    root = seed_repo(tmp_path / "repo")
    _put(root, ".gitignore", "state/\nscratch/\n.coordinator-local/\n")
    _put(root, "pkg/__init__.py", "")
    for rel in WRITES:
        _put(root, rel, "V = 1\n")
    _git(["add", ".gitignore", "pkg"], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    _put(root, SIZING_REL, yaml.safe_dump({
        "schema": "sizing-object",
        "name": "adopt fixture",
        "intent": f"Fix {OWN_A} and {OWN_B}.",
        "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "ok", "accepted": None},
    }))
    for rel in WRITES:
        _put(root, rel, "V = 2  # dirty before the run began\n")
    own = {p: touch_record.compute_content_hash(root / p) for p in (OWN_A, OWN_B, PEER)}
    monkeypatch.setattr(
        touch_record, "last_seen_hashes",
        lambda sid, paths, r: {p: own.get(p) for p in paths} if sid == S else {},
    )
    monkeypatch.setattr(
        scope, "contested_by_live_peers",
        lambda paths, sid, cwd=None: {p: [P] for p in paths if p == PEER and sid != P},
    )
    return root


def _stage(root: Path, **kw):
    return ask_stage.stage(root, run_id=RUN, sizing_rel=SIZING_REL, writes=list(WRITES), **kw)


def _manifest(root: Path) -> dict:
    return json.loads((ask_stage.record_dir(root, RUN) / "manifest.json").read_text(encoding="utf-8"))


def test_the_submitting_sessions_own_dirty_paths_are_adopted_out_of_baseline_and_marker(repo):
    staged = _stage(repo, session_id=S)
    recorded = _manifest(repo)

    assert set(staged.session_adopted) == {OWN_A, OWN_B}
    assert not {OWN_A, OWN_B} & set(staged.foreign_at_baseline) and not {OWN_A, OWN_B} & set(staged.write_baseline)
    assert set(recorded["session_adopted"]) == {OWN_A, OWN_B}
    assert not {OWN_A, OWN_B} & (set(recorded["foreign_at_baseline"]) | set(recorded["write_baseline"]))


def test_the_stage_records_the_adopted_bytes_and_a_later_stage_keeps_them(repo):
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    _stage(repo, session_id=S)
    first = hand_edit_record.adopted_blobs(repo, RUN)
    _put(repo, OWN_A, "V = 3  # typed after the stage\n")
    hand_edit_record.record_adopted(repo, RUN, [OWN_A])

    assert set(first) == {OWN_A, OWN_B}
    assert first[OWN_A]["blob"] == _git(["hash-object", OWN_B], repo).strip()
    assert hand_edit_record.adopted_blobs(repo, RUN) == first


def test_the_stage_records_a_draft_the_ask_names_unless_it_changed_since_the_submit(repo):
    from coordinator_core.ops.dispatch_emit import adopted_draft, hand_edit_record

    run_json = ask_stage.record_dir(repo, RUN) / "run.json"
    run_json.parent.mkdir(parents=True, exist_ok=True)
    run_json.write_text(json.dumps({"run_id": RUN}), encoding="utf-8")
    named = _git(["hash-object", OWN_A], repo).strip()
    assert adopted_draft.record_adoption(repo, run_json, {OWN_A: named, OWN_B: named})
    _put(repo, OWN_B, "V = 3  # typed after the submit\n")
    _stage(repo)

    recorded = hand_edit_record.adopted_blobs(repo, RUN)
    assert set(recorded) == {OWN_A} and recorded[OWN_A]["blob"] == named


def test_a_path_a_live_peer_claims_stays_foreign_and_baselined(repo):
    staged = _stage(repo, session_id=S)

    assert PEER in staged.foreign_at_baseline and PEER in staged.write_baseline
    assert PEER not in staged.session_adopted


def test_without_a_session_id_nothing_is_adopted_and_the_manifest_has_no_key(repo):
    staged = _stage(repo)

    assert staged.session_adopted == ()
    assert "session_adopted" not in _manifest(repo)
    assert {OWN_A, OWN_B, PEER} <= set(staged.foreign_at_baseline)


def test_a_takeover_restage_keeps_its_recorded_answer_and_adopts_nothing(repo):
    from coordinator_core.ops.dispatch_emit import resume_gate

    _stage(repo)
    rec = ask_stage.record_dir(repo, RUN)
    resume_gate.record_takeover(rec, "dead-session", "live-session", "driver died")

    staged = _stage(repo, session_id=S)

    assert staged.session_adopted == ()
    assert {OWN_A, OWN_B} <= set(staged.foreign_at_baseline)


def test_the_landing_gate_counts_adopted_paths_as_written_and_the_peer_path_as_foreign_dirt(repo, monkeypatch):
    _stage(repo, session_id=S)
    run_dir = repo / "state" / "warp" / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = ask_stage.record_dir(repo, RUN) / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["rows"] = [{"register_rows": ["R1"], "writes": [OWN_A, OWN_B]}, {"register_rows": ["R2"], "writes": [PEER]}]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(requirements_ledger, "read_ledger", lambda *_a, **_k: SimpleNamespace(items=[], all_of_pm_ask=False))
    monkeypatch.setattr(requirements_ledger, "judge", lambda *_a, **_k: {"pass": True, "failures": [], "open": []})
    monkeypatch.setattr(requirements_ledger, "noted_paths", lambda *_a, **_k: [])
    monkeypatch.setattr(measured_rev, "measured_rev_drift", lambda *_a, **_k: [])
    monkeypatch.setattr(own_checkpoint_paths, "checkpoint_landed_paths", lambda *_a, **_k: frozenset())

    out = land_run._ledger_gate(
        repo, run_dir, {"items": [{"id": "R1", "status": "met"}, {"id": "R2", "status": "met"}]},
        manifest, [], {}, None, {"prep": {"run_base_sha": "abc"}}, None, PLAN,
    )[0]

    text = json.dumps(out)
    assert out is not None and "pre-existing-dirt: " + PEER in text
    assert OWN_A not in text and OWN_B not in text
    assert wb.unwritten(repo, json.loads(manifest.read_text(encoding="utf-8"))["write_baseline"], [OWN_A, OWN_B]) == []
