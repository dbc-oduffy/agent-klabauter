"""peer_hunk_gate: co-declared peer holds and unresolved out-of-ask holds."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_token
from coordinator_core.session import core as session_core

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000c1"
OWN = "ask-own"
PATH = "pkg/execute_review.py"


def _stamped(tag: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{tag}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(  # a real repo: the halted-hold release parses the index and HEAD, and fails closed on a bare `.git` dir
        ["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    return root


def _run_dir(repo: Path, run_id: str) -> Path:
    rdir = repo / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    return rdir


def _declare(repo: Path, run_id: str, *writes: str) -> Path:
    rdir = _run_dir(repo, run_id)
    (rdir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": list(writes)}], "doc_writes": []}), encoding="utf-8"
    )
    return rdir


def _halt(rdir: Path) -> None:
    (rdir / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")


def test_co_declared_path_is_held_and_names_the_sibling(repo) -> None:
    _declare(repo, "run-b", PATH)
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH, "src/a.py"], [PATH, "src/a.py"])
    assert holds == [(PATH, "run-b")]
    assert "run-b" in peer_hunk_gate.refusal_message(holds, OWN)


def test_every_co_declaring_sibling_is_named_not_just_the_first(repo) -> None:
    for run_id in ("run-b", "run-c", "run-d"):
        _declare(repo, run_id, PATH)
        run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH])
    assert holds == [(PATH, "run-b"), (PATH, "run-c"), (PATH, "run-d")]
    message = peer_hunk_gate.refusal_message(holds, OWN, repo)
    assert all(run_id in message for run_id in ("run-b", "run-c", "run-d"))


def test_sibling_not_declaring_the_path_is_not_added_to_the_holders(repo) -> None:
    for run_id, declared in (("run-b", PATH), ("run-c", PATH), ("run-d", "other/d.py")):
        _declare(repo, run_id, declared)
        run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH])
    assert holds == [(PATH, "run-b"), (PATH, "run-c")]


def _release_fixture(repo: Path, status: str = "open", plan: str | None = None) -> str:
    (repo / "state/sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state/sizings/s.yaml").write_text(f"status: {status}\n", encoding="utf-8")
    halted = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 300))}-aaaaaa"
    rdir = _declare(repo, halted, PATH)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    marker = {
        "status": "halted", "sizing_rel": "state/sizings/s.yaml", **({"plan": plan} if plan else {}),
        "run_artifacts": {"withheld": {PATH: "peer-held"}},
    }
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    return halted


def test_halted_holder_withholds_nothing_and_a_synthetic_hold_names_both_release_calls(repo) -> None:
    halted = _release_fixture(repo)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []
    holds = [(PATH, halted)]
    message = peer_hunk_gate.refusal_message(holds, OWN, repo)
    assert "sizing.supersede {sizing_path: state/sizings/s.yaml, note: <why the run is no longer owed>}" in message
    assert f"dispatch.record_halted_run_landed {{run_id: {halted}" in message
    assert peer_hunk_gate.refusal_message(holds, OWN) == peer_hunk_gate.refusal_message(holds, OWN, None)
    assert "Release run" not in peer_hunk_gate.refusal_message(holds, OWN)
    _release_fixture(repo, "superseded")
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []


def test_halted_holder_never_withholds_for_any_landing_plan_and_a_live_holder_message_is_unchanged(repo) -> None:
    _release_fixture(repo, plan="docs/plans/p.md")
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], own_plan="docs/plans/p.md") == []
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], own_plan="docs/plans/q.md") == []
    _declare(repo, "run-live", "live/x.py")
    run_token.mint(repo, "run-live", "l.mjs", session_id=SELF)
    holds = [("live/x.py", "run-live")]
    assert peer_hunk_gate.refusal_message(holds, OWN, repo) == peer_hunk_gate.refusal_message(holds, OWN)


def test_junior_fresh_token_sibling_holds_nothing_against_a_senior_committer(repo) -> None:
    _declare(repo, "run-b", PATH)
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    senior = (0.0, OWN)
    junior = (time.time() + 600, OWN)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], minted_before=senior) == []
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], minted_before=junior) == [(PATH, "run-b")]
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, "run-b")]


def test_seniority_does_not_change_a_halted_holder_that_never_withholds(repo) -> None:
    _release_fixture(repo)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], minted_before=(0.0, OWN)) == []
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH], minted_before=(time.time() + 600, OWN)) == []


def test_own_only_path_is_not_held(repo) -> None:
    _declare(repo, "run-b", "other/b.py")
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []


def test_peer_claimed_path_the_run_does_not_declare_is_not_a_co_declared_hold(repo) -> None:
    _declare(repo, "run-b", PATH)
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], ["src/a.py"]) == []


def _spine_sibling(repo: Path, run_id: str) -> Path:
    rdir = _run_dir(repo, run_id)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/b.yaml"}), encoding="utf-8")
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "sizings" / "b.yaml").write_text('plan: "docs/plans/b.md"\n', encoding="utf-8")
    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "plans" / "b.md").write_text(
        "# B\n\n## Tasks\n\n```yaml plan-tasks\n- id: C0\n  writes:\n    - " + PATH + "\n```\n",
        encoding="utf-8",
    )
    return rdir


def test_live_sibling_declaring_only_in_plan_spine_is_held(repo) -> None:
    run_id = _stamped("7cc61e")
    _spine_sibling(repo, run_id)
    run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, run_id)]


def test_siblings_sharing_one_plan_parse_it_once_and_hold_as_before(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    run_ids = [_stamped(f"7cc6{n:02d}") for n in range(4)]
    for run_id in run_ids:
        _spine_sibling(repo, run_id)
        run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    parses: list = []
    real = peer_hunk_gate._plan_spine_writes
    monkeypatch.setattr(peer_hunk_gate, "_plan_spine_writes", lambda r, p: parses.append(p) or real(r, p))
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH, "src/a.py"], [PATH, "src/a.py"])
    assert holds == [(PATH, run_id) for run_id in sorted(run_ids)]
    assert parses == ["docs/plans/b.md"]


def test_read_batch_returns_small_objects_and_drops_oversize_and_non_object_files(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_record import JSON_READ_MAX_BYTES

    small, big, listy = tmp_path / "s.json", tmp_path / "b.json", tmp_path / "l.json"
    small.write_text('{"a": 1}', encoding="utf-8")
    big.write_text('{"a": "' + "x" * (JSON_READ_MAX_BYTES + 10) + '"}', encoding="utf-8")
    listy.write_text("[1]", encoding="utf-8")
    got = run_token._read_batch([str(small), str(big), str(listy), str(tmp_path / "absent.json")])
    assert got == {str(small): {"a": 1}}


def test_one_co_declared_call_resolves_the_record_home_once_not_per_sibling(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    run_ids = [_stamped(f"7cc7{n:02d}") for n in range(6)]
    for run_id in run_ids:
        _declare(repo, run_id, PATH)
        run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    homes: list = []
    real = run_token._record_home

    def probe(root):
        frame, liveness = sys._getframe(1), False
        while frame is not None:
            liveness = liveness or frame.f_code.co_filename.endswith(("warp_run_deliverable.py", "warp_live.py"))
            frame = frame.f_back
        if not liveness:
            homes.append(sys._getframe(1).f_code.co_name)
        return real(root)

    monkeypatch.setattr(run_token, "_record_home", probe)
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH])
    assert holds == [(PATH, run_id) for run_id in sorted(run_ids)]
    assert homes.count("_weigh_unlanded") == 1
    assert "_record_path" not in homes


def test_sibling_spines_returns_the_exception_for_an_unparseable_plan_and_sets_otherwise(repo) -> None:
    bad, good = _stamped("7cc6aa"), _stamped("7cc6bb")
    _spine_sibling(repo, bad)
    (repo / "docs" / "plans" / "b.md").write_text(
        "# B\n\n## Tasks\n\n```yaml plan-tasks\n- id: C0\n  writes: [unclosed\n```\n", encoding="utf-8"
    )
    _run_dir(repo, good)
    spines = peer_hunk_gate._sibling_spines(repo, [bad, good])
    assert isinstance(spines[bad], Exception)
    assert spines[good] == set()


def test_sibling_spines_inside_release_scope_parse_each_plan_once_across_calls(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_hold_release

    run_id = _stamped("7cc6cc")
    _spine_sibling(repo, run_id)
    parses: list = []
    real = peer_hunk_gate._plan_spine_writes
    monkeypatch.setattr(peer_hunk_gate, "_plan_spine_writes", lambda r, p: parses.append(p) or real(r, p))
    with halted_hold_release.release_scope():
        first = peer_hunk_gate._sibling_spines(repo, [run_id])
        second = peer_hunk_gate._sibling_spines(repo, [run_id])
    assert first == second and parses == ["docs/plans/b.md"]
    peer_hunk_gate._sibling_spines(repo, [run_id])
    assert len(parses) == 1  # outside the scope the unchanged plan is answered from run_dir_stat_cache
    plan = repo / "docs" / "plans" / "b.md"
    plan.write_text(plan.read_text(encoding="utf-8") + "\n<!-- edited -->\n", encoding="utf-8")
    peer_hunk_gate._sibling_spines(repo, [run_id])
    assert len(parses) == 2  # a changed stat re-parses


def test_many_siblings_share_one_sizing_read_and_one_deadline_check(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    run_ids = [_stamped(f"7cc8{n:02d}") for n in range(40)]
    for run_id in run_ids:
        _spine_sibling(repo, run_id)
    checks: list = []
    monkeypatch.setattr(peer_hunk_gate.land_deadline, "check", checks.append)
    reads: list = []
    real_read = Path.read_text
    monkeypatch.setattr(
        Path, "read_text", lambda self, *a, **k: reads.append(self.name) or real_read(self, *a, **k)
    )
    spines = peer_hunk_gate._sibling_spines(repo, run_ids)
    assert all(spines[r] == {PATH} for r in run_ids)
    assert checks == ["peer_hunk_gate.sibling_spine"]
    assert reads.count("b.yaml") == 1 and reads.count("b.md") == 1
    checks.clear()
    peer_hunk_gate._sibling_spines(repo, [])
    assert checks == []


def test_halted_sibling_declaring_but_not_withholding_holds_nothing(repo) -> None:
    run_id = _stamped("7cc61e")
    _halt(_spine_sibling(repo, run_id))
    _declare(repo, run_id, PATH)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []


def test_halted_sibling_withholding_the_path_holds_nothing(repo) -> None:
    run_id = _stamped("7cc61e")
    rdir = _declare(repo, run_id, PATH)
    (rdir / "halted.json").write_text(
        json.dumps({"status": "halted", "run_artifacts": {"withheld": {PATH: "peer-held"}}}), encoding="utf-8"
    )
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []


def test_live_sibling_with_missing_sizing_file_claims_nothing_and_does_not_raise(repo) -> None:
    run_id = _stamped("7cc61e")
    rdir = _run_dir(repo, run_id)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/gone.yaml"}), encoding="utf-8")
    run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    assert peer_hunk_gate._spine_writes(repo, run_id) == set()
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []


def test_unreadable_peer_spine_holds_the_wanted_paths(repo) -> None:
    run_id = _stamped("7cc61e")
    _spine_sibling(repo, run_id)
    (repo / "docs" / "plans" / "b.md").write_text(
        "# B\n\n## Tasks\n\n```yaml plan-tasks\n- id: C0\n  writes: [unclosed\n```\n", encoding="utf-8"
    )
    run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    import yaml

    with pytest.raises(yaml.YAMLError):
        peer_hunk_gate._spine_writes(repo, run_id)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH, "src/a.py"], [PATH]) == [(PATH, run_id)]
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], ["src/other.py"]) == []


def test_malformed_peer_spine_block_holds_the_wanted_paths(repo) -> None:
    run_id = _stamped("7cc61e")
    _spine_sibling(repo, run_id)
    block = "```yaml plan-tasks\n- id: C0\n  writes:\n    - other.py\n```\n"
    (repo / "docs" / "plans" / "b.md").write_text(f"# B\n\n## Tasks\n\n{block}\n{block}", encoding="utf-8")
    run_token.mint(repo, run_id, "b.mjs", session_id=SELF)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, run_id)]


def test_unreadable_record_gives_no_holds(repo) -> None:
    run_id = _stamped("badbad")
    rdir = _run_dir(repo, run_id)
    (rdir / "manifest.json").write_text("{not json", encoding="utf-8")
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/missing.yaml"}), encoding="utf-8")
    _halt(rdir)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == []
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []


def _sidecar(repo: Path, stem: str, finding: str, status: str | None, marked: bool = True) -> None:
    row = {"id": "finding-1", "file": PATH, "summary": FINDING}
    if marked:
        row["out_of_ask"] = True
    if status:
        row["status"] = status
    rows = json.dumps([row])
    ledger = f"\n## Findings Ledger\n\n```json\n{rows}\n```\n"
    body = f"---\nagent_type: reviewer\n---\n\n## Findings\n\n### Finding 1\n\n{finding}\n{ledger}"
    (repo / ".coordinator-local" / "subagent-share" / SELF / f"{stem}.md").write_text(body, encoding="utf-8")


def _record(repo: Path, run_id: str, *stems: str) -> None:
    share = repo / ".coordinator-local" / "subagent-share" / SELF
    share.mkdir(parents=True, exist_ok=True)
    (share / f"{run_id}.review-wave-bookkeeping.md").write_text(
        "---\nintegrated_from: " + json.dumps(list(stems)) + "\n---\n\nbody\n", encoding="utf-8"
    )


FINDING = "Out-of-ask hunks: failing_detail changes in execute_review.py belong to another run."


def test_out_of_ask_finding_naming_a_basename_is_held(repo) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, None)
    holds = peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH, "pkg/other.py"])
    assert holds == [(PATH, "rev-1", FINDING)]


def test_basename_shared_by_two_landing_paths_is_not_matched(repo) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, None)
    path = repo / ".coordinator-local" / "subagent-share" / SELF / "rev-1.md"
    path.write_text(path.read_text(encoding="utf-8").replace(f'"file": "{PATH}"', '"file": "execute_review.py"'), encoding="utf-8")
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH, "other/execute_review.py"]) == []


@pytest.mark.parametrize("status", ["applied", "em-rejected"])
def test_resolved_finding_is_not_held(repo, status) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, status)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []


def test_unmarked_row_is_not_held_even_when_prose_says_out_of_ask(repo) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, None, marked=False)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []


@pytest.mark.parametrize("prose", ["No out-of-ask hunks in execute_review.py.", "These hunks are not out-of-ask."])
def test_prose_negation_does_not_refuse_a_clean_landing(repo, prose) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", prose, None, marked=False)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []


def test_marked_row_holds_regardless_of_prose(repo) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", "No out-of-ask hunks.", None)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == [(PATH, "rev-1", FINDING)]


def test_marked_row_naming_another_file_is_not_held(repo) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", "x", None)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, ["pkg/other.py"]) == []


def _conformance_sidecar(repo: Path, stem: str, row: dict, prose: str = "") -> None:
    fm = "brief_conformance:\n  - " + json.dumps(row) + "\n"
    (repo / ".coordinator-local" / "subagent-share" / SELF / f"{stem}.md").write_text(
        f"---\nagent_type: reviewer\n{fm}---\n\n## Findings\n\n{prose}\n", encoding="utf-8"
    )


def test_unmet_brief_conformance_row_naming_the_path_is_held(repo) -> None:
    _record(repo, OWN, "rev-1")
    _conformance_sidecar(repo, "rev-1", {"item": "stay inside the ask", "status": "partial", "evidence": f"{PATH}: hunks"})
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH, "pkg/other.py"]) == [
        (PATH, "rev-1", "stay inside the ask")
    ]


def test_unmet_reviewer_schema_row_naming_the_path_in_file_line_is_held(repo) -> None:
    _record(repo, OWN, "rev-1")
    _conformance_sidecar(repo, "rev-1", {"brief_item": "stay inside the ask", "status": "unmet", "file_line": f"{PATH}:12"})
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == [(PATH, "rev-1", "stay inside the ask")]


def test_unmet_row_holding_only_a_requirement_id_is_held_under_that_id(repo) -> None:
    _record(repo, OWN, "rev-1")
    _conformance_sidecar(repo, "rev-1", {"requirement_id": "R1", "status": "unmet", "file_line": f"{PATH}:12"})
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == [(PATH, "rev-1", "R1")]
    _conformance_sidecar(repo, "rev-1", {"requirement": "keep the ask whole", "status": "unmet", "file_line": f"{PATH}:12"})
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == [(PATH, "rev-1", "keep the ask whole")]


def test_unmet_row_stands_when_a_met_verdict_exists_but_no_reviewed_snapshot_is_recorded(repo) -> None:
    from coordinator_core.ops.dispatch_emit.verdict_supersession import RECORD_KIND, VERDICT_DIR

    _record(repo, OWN, "rev-1")
    _conformance_sidecar(repo, "rev-1", {"requirement_id": "R2", "status": "unmet", "file_line": f"{PATH}:1"})
    (repo / "pkg").mkdir(exist_ok=True)
    (repo / PATH).write_text("changed\n", encoding="utf-8")
    verdict = repo / VERDICT_DIR / "2026-12" / "v.md"
    verdict.parent.mkdir(parents=True)
    record_rel = f".coordinator-local/subagent-share/{SELF}/{OWN}.review-wave-bookkeeping.md"
    verdict.write_text(
        "---\n" + json.dumps({
            "kind": RECORD_KIND, "supersedes": record_rel, "recorded_at": "2999-01-01T00:00:00Z",
            "delivery": {"verdict": "PASS"},
            "criterion": {"status": "met", "register_rows": [{"id": "R2", "status": "met"}]},
        }) + "\n---\n", encoding="utf-8",
    )
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == [(PATH, "rev-1", "R2")]


def test_met_or_unnamed_brief_conformance_row_is_not_held(repo) -> None:
    _record(repo, OWN, "rev-1")
    _conformance_sidecar(repo, "rev-1", {"item": "i", "status": "met", "evidence": f"{PATH}: ok"})
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []
    _conformance_sidecar(repo, "rev-1", {"item": "i", "status": "partial", "evidence": "see pkg/execute_review.py"}, PATH)
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []


def test_a_claim_read_that_raises_holds_every_declared_wanted_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    def boom(*_a, **_k):
        raise RuntimeError("claims unreadable")

    monkeypatch.setattr(sibling_claims, "sibling_run_claims", boom)
    holds = peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH, "src/a.py", "src/b.py"], [PATH, "src/a.py"])
    assert holds == [
        (PATH, peer_hunk_gate.UNREADABLE_PEER_CLAIMS),
        ("src/a.py", peer_hunk_gate.UNREADABLE_PEER_CLAIMS),
    ]
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], ["src/other.py"]) == []


def test_refusal_message_names_the_overlapping_run_and_header() -> None:
    text = peer_hunk_gate.refusal_message(
        [(PATH, "run-b")], OWN, None, {PATH: [("run-b", "@@ -60,1 +60,1 @@")]},
    )
    assert "run-b @@ -60,1 +60,1 @@" in text
    assert "Overlap" not in peer_hunk_gate.refusal_message([(PATH, "run-b")], OWN)


def test_constants_and_no_spawn(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)
    _declare(repo, "run-b", PATH)
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    assert peer_hunk_gate.co_declared_peer_holds(repo, OWN, [PATH], [PATH]) == [(PATH, "run-b")]
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, [PATH]) == []
    assert peer_hunk_gate.PEER_HUNKS_CO_DECLARED == "peer-hunks-co-declared"
    assert peer_hunk_gate.OUT_OF_ASK_HUNKS == "out-of-ask-hunks"


def _halt_withholding(repo: Path, run_id: str, paths: list) -> Path:
    """A halted marker for `run_id` withholding `paths`; returns its record dir."""
    rdir = _run_dir(repo, run_id)
    (rdir / "halted.json").write_text(json.dumps({
        "status": "halted", "run_artifacts": {"withheld": {p: "halt-record-only" for p in paths}},
    }), encoding="utf-8")
    return rdir


def test_withheld_clean_walks_the_index_once_for_all_prefetched_runs(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.ceremony import commit_companion
    from coordinator_core.ops.dispatch_emit import halted_hold_release as hr

    runs = [(_stamped(t), p) for t, p in (("aaaaaa", "a.py"), ("bbbbbb", "b.py"), ("cccccc", "c.py"))]
    records = [(_halt_withholding(repo, rid, [p]), {"status": "halted"}) for rid, p in runs]
    seen: list = []

    def fake_left_behind(root, held_by, sid, pathspec, contested=()) -> list[str]:
        seen.append(sorted(held_by[sid]))
        return ["b.py"]

    monkeypatch.setattr(commit_companion, "own_left_behind", fake_left_behind)
    with hr.blob_scope(repo):
        hr.prefetch_kept_blobs(repo, records)
        verdicts = [hr._withheld_clean(repo, rec) for rec, _m in records]
    assert verdicts == [True, False, True]
    assert seen == [["a.py", "b.py", "c.py"]]


def test_withheld_clean_outside_a_prefetch_tests_the_run_alone(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.ceremony import commit_companion
    from coordinator_core.ops.dispatch_emit import halted_hold_release as hr

    rec = _halt_withholding(repo, _stamped("dddddd"), ["d.py"])
    monkeypatch.setattr(commit_companion, "own_left_behind", lambda *a, **k: ["d.py"])
    with hr.blob_scope(repo):
        assert hr._withheld_clean(repo, rec) is False
    monkeypatch.setattr(commit_companion, "own_left_behind", lambda *a, **k: [])
    assert hr._withheld_clean(repo, rec) is True


def _stub_unproduced(monkeypatch, details: dict) -> None:
    from coordinator_core.ops.dispatch_emit import hunk_provenance
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import Finding

    monkeypatch.setattr(
        hunk_provenance, "unproduced_hunks",
        lambda root, run_id, paths, **k: [Finding(p, "foreign-hunk-unproduced", details[p]) for p in paths if p in details],
    )


def _landing(repo: Path, paths: list, declared: list) -> dict:
    return peer_hunk_gate.landing_holds(repo, SELF, OWN, None, paths, [], declared, declared, None)


def test_a_live_foreign_hunk_no_sibling_declares_is_held_under_the_unknown_owner(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_unproduced(monkeypatch, {PATH: "committed lines 3-4 were not produced by run ask-own; probable owner unknown"})
    assert peer_hunk_gate._live_sibling_holds(repo, OWN, None, [PATH], [PATH], None) == {PATH: "unknown"}


def test_a_foreign_hunk_attributed_to_a_halted_owner_is_not_a_live_hold(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(repo, "run-b", PATH)
    _halt(repo / "state" / "warp" / "run-b")
    _stub_unproduced(monkeypatch, {PATH: "committed lines 3 were not produced by run ask-own; probable owner run-b"})
    assert peer_hunk_gate._live_sibling_holds(repo, OWN, None, [PATH], [PATH], None) == {}


def test_unreadable_provenance_and_a_clean_path_hold_nothing_live(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_unproduced(monkeypatch, {PATH: "provenance unreadable: NoWriteBaseline: run has no write_baseline for the path"})
    assert peer_hunk_gate._live_sibling_holds(repo, OWN, None, [PATH, "src/a.py"], [PATH], None) == {}


def test_an_out_of_ask_path_no_peer_declares_is_held_under_the_reviewer_stem(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, None)
    _stub_unproduced(monkeypatch, {})
    assert _landing(repo, [PATH], [PATH]) == {PATH: "rev-1"}


def test_an_out_of_ask_path_with_an_attributed_owner_is_held_under_that_owner(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, None)
    _stub_unproduced(monkeypatch, {PATH: "committed lines 3 were not produced by run ask-own; probable owner run-z"})
    assert peer_hunk_gate._attributed_owners(repo, OWN, None, [PATH]) == {PATH: "run-z"}


def test_a_resolved_out_of_ask_row_and_a_clean_path_hold_nothing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(repo, OWN, "rev-1")
    _sidecar(repo, "rev-1", FINDING, "applied")
    _stub_unproduced(monkeypatch, {})
    assert _landing(repo, [PATH], [PATH]) == {}
