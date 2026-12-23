"""reverify_delivery: the one-stage script, the append-only superseding record, and mint's read of it."""

from __future__ import annotations

from coordinator_core.session_hub_path import session_dir_for

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import review_stamp as m
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _v5_fragment
from coordinator_core.ops.tests.test_review_stamp_superseding_record import (
    _git,
    _plan,
    _record,
    _repo,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_CLAIMS = [{"claim": "adds the frobnicator", "anchor": "no frob.py in diff"}]
_FAIL = {"verdict": "FAIL", "product_files": 1, "unbacked": _CLAIMS}


def _fail_record(tmp_path):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    record = _record(repo, head, delivery=_FAIL)
    return repo, record, record.relative_to(repo).as_posix()


def _supersede(repo, rel, verdict, unbacked=(), head_sha=None):
    return rd.record_delivery_verdict(
        repo_root=repo, supersedes=rel, plan_id="pln-example-abc123",
        head_sha=head_sha or _git(repo, "rev-parse", "HEAD"), verdict=verdict, unbacked=list(unbacked),
    )


def test_latest_supersession_wins_and_original_is_untouched(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    before = record.read_bytes()
    assert rd.latest_delivery_supersession(repo, rel) is None
    _supersede(repo, rel, "FAIL", _CLAIMS)
    _supersede(repo, rel, "PASS")
    assert rd.latest_delivery_supersession(repo, rel)["verdict"] == "PASS"
    assert rd.latest_delivery_supersession(repo, "other.md") is None
    assert record.read_bytes() == before


def test_a_verdict_older_than_a_rewritten_run_record_no_longer_supersedes_it(tmp_path):
    # A late-delta review re-runs the plan and rewrites the same plan-scoped run record; the
    # reverify recorded against the earlier run must not pull mint back to its head and tests.
    repo, record, rel = _fail_record(tmp_path)
    _supersede(repo, rel, "PASS", head_sha="832cd509b3")
    assert rd.latest_delivery_supersession(repo, rel)["head_sha"] == "832cd509b3"
    text = record.read_text(encoding="utf-8")
    record.write_text(text.replace("---\n", "---\nrecorded_at: '2999-01-01T00:00:00Z'\n", 1), encoding="utf-8")
    assert rd.latest_delivery_supersession(repo, rel) is None


def test_mint_accepts_a_superseding_pass(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    with pytest.raises(m.MintRefusal, match="'FAIL'"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    _supersede(repo, rel, "PASS")
    stamp = m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["delivery"]["verdict"] == "PASS"


def test_mint_still_refuses_a_superseding_fail_and_lists_claims(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    _supersede(repo, rel, "FAIL", [{"claim": "still missing", "anchor": "nothing"}])
    with pytest.raises(m.MintRefusal) as exc:
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert "still missing [lacked: nothing]" in str(exc.value)
    assert "frobnicator" not in str(exc.value)


def test_script_has_one_delivery_verifier_call_naming_prior_claims(tmp_path):
    script = rd.compose_reverify_script(
        fragment=_v5_fragment(), stage_schemas=_STAGE_SCHEMAS, plan_path="docs/plans/example.md",
        run_record_rel="state/x/rec.md", plan_id="pln-1", run_base_sha="a" * 40,
        head_sha="b" * 40, claims=_CLAIMS,
    )
    assert script.count("agent(") == 1
    assert "delivery-verifier" in script
    assert "adds the frobnicator" in script and "no frob.py in diff" in script
    assert "b" * 40 in script and "state/x/rec.md" in script
    assert "frozen diff" in script


def test_prior_claims_refuses_a_non_fail_record(tmp_path):
    repo = _repo(tmp_path)
    record = _record(repo, _git(repo, "rev-parse", "HEAD"), tests={"status": "pass", "run": 1, "failed": 0, "sidecar": None})
    with pytest.raises(rd.ReverifyRefused):
        rd.prior_unbacked_claims(record)


def test_a_task_output_resolves_to_the_plans_bookkeeping_record_and_emits_a_receipt(tmp_path, monkeypatch):
    """example-stats-repo passed the task .output; the plan's review-wave bookkeeping is the record,
    and the emitted script carries the receipt the foreign-emission hook demands."""
    repo, record, _ = _fail_record(tmp_path)
    share = repo / ".coordinator-local" / "subagent-share" / "sid-1"
    share.mkdir(parents=True)
    bookkeeping = share / "pln-example-abc123.review-wave-bookkeeping.md"
    bookkeeping.write_bytes(record.read_bytes())
    plan = repo / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("---\nplan_id: pln-example-abc123\nstatus: executing\n---\nbody\n", encoding="utf-8")
    task_output = tmp_path / "task.output"
    task_output.write_text("not a run record\n", encoding="utf-8")
    monkeypatch.setattr(rd, "_head_sha", lambda root: "b" * 40)
    out = repo / "docs" / "plans" / "p.reverify.workflow.mjs"
    result = rd.emit_reverify(
        repo_root=repo, plan_path=str(plan), run_record=str(task_output), out_path=str(out)
    )
    assert result["supersedes"].endswith("pln-example-abc123.review-wave-bookkeeping.md")
    assert result["receipt"] and (out.parent / (out.name + ".emitted.json")).is_file()


_NOT_MET = {"status": "not_met", "observation": "old", "sidecar": None}


def _fail_not_met(tmp_path):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    record = _record(repo, head, delivery=_FAIL, criterion=_NOT_MET)
    return repo, record, record.relative_to(repo).as_posix()


def _supersede_with(repo, rel, verdict, criterion):
    return rd.record_delivery_verdict(
        repo_root=repo, supersedes=rel, plan_id="pln-example-abc123",
        head_sha=_git(repo, "rev-parse", "HEAD"), verdict=verdict, unbacked=[], criterion=criterion,
    )


def test_reverify_pass_and_met_clears_a_frozen_not_met_criterion(tmp_path):
    repo, record, rel = _fail_not_met(tmp_path)
    with pytest.raises(m.MintRefusal):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    _supersede_with(repo, rel, "PASS", {"status": "met", "observation": "ran it"})
    stamp = m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["criterion"]["status"] == "met"


def test_reverify_not_met_criterion_still_refuses(tmp_path):
    repo, record, rel = _fail_not_met(tmp_path)
    _supersede_with(repo, rel, "PASS", {"status": "not_met", "observation": "still"})
    with pytest.raises(m.MintRefusal, match="not_met"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)


def test_old_shape_record_keeps_the_frozen_criterion(tmp_path):
    repo, record, rel = _fail_not_met(tmp_path)
    _supersede(repo, rel, "PASS")
    assert rd.latest_criterion_supersession(repo, rel) is None
    with pytest.raises(m.MintRefusal, match="not_met"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)


def test_script_runs_the_criterion_judge_and_returns_it():
    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {"kind": "judge", "agents": [{"agentType": "coordinator:criterion-judge", "model": "opus",
                                      "effort": "low", "schema": "judge-result"}]}
    )
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}},
                                                  "required": ["status"]}}
    script = rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md",
        run_record_rel="r.md", plan_id="pln-1", run_base_sha="a" * 40,
        head_sha="b" * 40, claims=_CLAIMS,
    )
    assert script.count("agent(") == 2
    assert "criterion: _judge" in script


def test_record_cli_accepts_bare_and_wrapped_results_and_rejects_others(tmp_path, capsys):
    import json

    repo, _, rel = _fail_not_met(tmp_path)
    bare = {
        "reverify_delivery": {"plan_id": "pln-example-abc123", "head_sha": "h" * 40},
        "verdict": "PASS", "claims_unbacked": [],
        "criterion": {"status": "met", "observation": "ok"},
    }
    argv = ["record", "--run-record", rel, "--repo-root", str(repo), "--result-json"]
    assert rd.main(argv + [json.dumps(bare)]) == 0
    assert rd.main(argv + [json.dumps({"result": bare, "status": "completed"})]) == 0
    assert rd.main(argv + [json.dumps({"output": json.dumps(bare)})]) == 0
    assert rd.main(argv + [json.dumps({"nothing": 1})]) == 1
    recorded = rd.latest_criterion_supersession(repo, rel)
    assert recorded["status"] == "met" and recorded["judge_status"] == "met"


def _unscoped_m_plan(repo):
    """An M-sized plan with a command falsifier and no `requirement_scope`."""
    sizing = repo / "state" / "sizings" / "s.yaml"
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text("estimate:\n  tshirt: M\n", encoding="utf-8")
    plan = repo / "docs" / "plans" / "unscoped.md"
    plan.write_text(
        "---\nplan_id: pln-example-abc123\nsizing_object: state/sizings/s.yaml\n"
        "prime_exit_criterion:\n  statement: s\n  falsifier:\n    how: make check\n"
        "    expected_when_true: exit 0\n---\n\nbody\n",
        encoding="utf-8",
    )
    return "docs/plans/unscoped.md"


@pytest.mark.parametrize(
    "judged, status, carries_remedy",
    [
        ({"status": "met", "observation": "ran it"}, "not_met", True),
        ({"status": "not_met", "observation": "ran it"}, "not_met", False),
    ],
)
def test_record_keeps_the_judge_status_beside_the_computed_one(tmp_path, capsys, judged, status, carries_remedy):
    import json

    repo = _repo(tmp_path)
    result = {
        "reverify_delivery": {"rejudge": True, "plan_id": "pln-example-abc123", "head_sha": "h" * 40,
                              "plan_path": _unscoped_m_plan(repo)},
        "criterion": judged,
    }
    assert rd.main(["record", "--repo-root", str(repo), "--result-json", json.dumps(result)]) == 0
    criterion = _recorded(repo, capsys.readouterr().out)
    assert criterion["status"] == status
    assert criterion["judge_status"] == judged["status"]
    assert ("falsifier.requirement_scope" in criterion["observation"]) is carries_remedy
    assert ("UNCHECKABLE" in criterion["observation"]) is carries_remedy


def test_record_keeps_met_over_an_uncheckable_coverage(tmp_path, capsys):
    import json

    repo = _repo(tmp_path)
    result = {
        "reverify_delivery": {"rejudge": True, "plan_id": "pln-example-abc123", "head_sha": "h" * 40},
        "criterion": {"status": "met", "observation": "ran it", "coverage": {"verdict": "UNCHECKABLE"}},
    }
    assert rd.main(["record", "--repo-root", str(repo), "--result-json", json.dumps(result)]) == 0
    criterion = _recorded(repo, capsys.readouterr().out)
    assert criterion["status"] == "met" and criterion["judge_status"] == "met"


def _recorded(repo, printed):
    rel = printed.strip().splitlines()[-1]
    return yaml.safe_load((repo / rel).read_text(encoding="utf-8").split("---\n")[1])["criterion"]


def _fix_forward(repo):
    (repo / "docs" / "plans" / "example.md").write_text(
        (repo / "docs" / "plans" / "example.md").read_text(encoding="utf-8") + "\nfix\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fix-forward")
    return _git(repo, "rev-parse", "HEAD")


def test_supersession_head_becomes_the_stamp_terminal_and_closeout_check_passes(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    original = _git(repo, "rev-parse", "HEAD")
    new_head = _fix_forward(repo)
    _supersede(repo, rel, "PASS", head_sha=new_head)
    stamp = m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["terminal_commit_sha"] == new_head != original
    assert stamp["terminal_tree_sha"] == _git(repo, "rev-parse", new_head + "^{tree}")
    assert m.check(_plan(repo), repo, supersession=True) is None


def test_record_without_head_sha_keeps_the_original_terminal(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    original = _git(repo, "rev-parse", "HEAD")
    _fix_forward(repo)
    path = _supersede(repo, rel, "PASS")
    f = repo / path
    f.write_text("".join(ln for ln in f.read_text().splitlines(True) if not ln.startswith("head_sha:")))
    stamp = m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["terminal_commit_sha"] == original


def test_remint_leaves_one_review_stamp_block_with_the_second_values(tmp_path):
    repo, record, rel = _fail_record(tmp_path)
    _supersede(repo, rel, "PASS")
    m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    new_head = _fix_forward(repo)
    _supersede(repo, rel, "PASS", head_sha=new_head)
    m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    text = _plan(repo).read_text(encoding="utf-8")
    assert text.count("review_stamp:\n") == 1
    assert f"terminal_commit_sha: {new_head}" in text


def _foreign_record(tmp_path, n):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    claims = [f"a.txt {head[:12]} peer{i}" for i in range(n)]
    prep = {"run_base_sha": head, "product_files": 1, "foreign_claims": claims, "slice_files": ["a.txt"]}
    record = _record(repo, head, delivery={"verdict": "PASS", "product_files": 1}, prep=prep)
    return repo, record, record.relative_to(repo).as_posix(), head, claims


def _record_live(repo, rel, record, head):
    frozen = rd._frozen_foreign_claims(repo, rd._frontmatter(record))
    return rd.record_delivery_verdict(
        repo_root=repo, supersedes=rel, plan_id="pln-example-abc123", head_sha=head, verdict="PASS",
        unbacked=[], foreign_claims=rd.live_foreign_claims(repo, frozen, head),
    )


def test_released_foreign_claims_are_cleared_by_reverify(tmp_path, monkeypatch):
    repo, record, rel, head, _ = _foreign_record(tmp_path, 7)
    monkeypatch.setattr(rd, "live_held_claims", lambda r, f: list(f))
    with pytest.raises(m.MintRefusal, match="7 foreign claim"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    monkeypatch.setattr(rd, "_claim_held", lambda path, cwd: False)
    _record_live(repo, rel, record, head)
    assert rd.latest_foreign_claims_supersession(repo, rel) == []
    stamp = m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["delivery"]["verdict"] == "PASS"


def test_a_still_held_foreign_claim_keeps_refusing(tmp_path, monkeypatch):
    repo, record, rel, head, claims = _foreign_record(tmp_path, 2)
    monkeypatch.setattr(rd, "live_held_claims", lambda r, f: list(f))
    monkeypatch.setattr(rd, "_claim_held", lambda path, cwd: False)
    monkeypatch.setattr(rd, "live_foreign_claims", lambda r, f, h: [claims[1]])
    _record_live(repo, rel, record, head)
    with pytest.raises(m.MintRefusal, match="1 foreign claim"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)


def test_a_claim_whose_commit_is_not_an_ancestor_stays_live(tmp_path, monkeypatch):
    repo, _, _, head, _ = _foreign_record(tmp_path, 0)
    monkeypatch.setattr(rd, "_claim_held", lambda path, cwd: False)
    off = "a.txt deadbeefdeadbeef peer"
    assert rd.live_foreign_claims(repo, [off, f"a.txt {head[:12]}"], head) == [off]


def test_old_record_keeps_the_frozen_foreign_claims(tmp_path, monkeypatch):
    repo, record, rel, head, _ = _foreign_record(tmp_path, 3)
    monkeypatch.setattr(rd, "live_held_claims", lambda r, f: list(f))
    _supersede(repo, rel, "PASS")
    assert rd.latest_foreign_claims_supersession(repo, rel) is None
    with pytest.raises(m.MintRefusal, match="3 foreign claim"):
        m.mint(_plan(repo), repo, build_test_path=None, superseding_record=record)


def test_blank_record_resolves_a_run_id_named_bookkeeping_by_its_plan_id(tmp_path, monkeypatch):
    repo, record, _ = _fail_record(tmp_path)
    share = repo / ".coordinator-local" / "subagent-share" / "sid-1"
    share.mkdir(parents=True)
    named = share / "ask-20261003T231507-1b2cb4.review-wave-bookkeeping.md"
    named.write_bytes(record.read_bytes())
    (share / "other-run.review-wave-bookkeeping.md").write_bytes(
        record.read_bytes().replace(b"pln-example-abc123", b"pln-other")
    )
    plan = repo / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("---\nplan_id: pln-example-abc123\nstatus: executing\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(rd, "_head_sha", lambda root: "b" * 40)
    out = repo / "docs" / "plans" / "p.reverify.workflow.mjs"
    result = rd.emit_reverify(repo_root=repo, plan_path=str(plan), run_record="", out_path=str(out))
    assert result["supersedes"].endswith("ask-20261003T231507-1b2cb4.review-wave-bookkeeping.md")


def _amended_repo(tmp_path, amendments):
    import yaml

    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    crit = {"statement": "ORIGINAL", "amendments": amendments}
    (tmp_path / "state" / "sizings" / "s.yaml").write_text(
        yaml.safe_dump({"exit_criterion": crit}), encoding="utf-8"
    )
    (tmp_path / "docs" / "plans" / "p.md").write_text(
        "---\nprime_exit_criterion:\n  statement: ORIGINAL\n  derived_from: state/sizings/s.yaml\n---\nbody\n",
        encoding="utf-8",
    )
    return tmp_path


def _judge_script(repo):
    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {"kind": "judge", "agents": [{"agentType": "coordinator:criterion-judge", "model": "opus",
                                      "effort": "low", "schema": "judge-result"}]}
    )
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}},
                                                  "required": ["status"]}}
    return rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path="docs/plans/p.md",
        run_record_rel="r.md", plan_id="pln-1", run_base_sha="a" * 40,
        head_sha="b" * 40, claims=_CLAIMS, repo_root=repo,
    )


def test_judge_prompt_carries_latest_sizing_amendment_as_operative(tmp_path):
    repo = _amended_repo(tmp_path, [{"statement": "FIRST AMENDED"}, {"statement": "LATEST AMENDED"}])
    script = _judge_script(repo)
    assert "operative exit criterion" in script and "LATEST AMENDED" in script
    assert "FIRST AMENDED" not in script
    assert "superseded" in script and "ORIGINAL" in script


def test_judge_prompt_is_unchanged_when_the_sizing_has_no_amendments(tmp_path):
    script = _judge_script(_amended_repo(tmp_path, []))
    assert "operative exit criterion" not in script


def _result_json(head):
    import json

    return json.dumps({"verdict": "PASS", "claims_unbacked": [],
                       "reverify_delivery": {"plan_id": "pln-example-abc123", "head_sha": head}})


def test_record_persists_an_empty_live_list_that_supersedes_the_frozen_claims(tmp_path, monkeypatch):
    repo, record, rel, head, _ = _foreign_record(tmp_path, 4)
    monkeypatch.setattr(rd, "_claim_held", lambda path, cwd: False)
    assert rd.main(["record", "--run-record", str(record), "--result-json", _result_json(head),
                    "--repo-root", str(repo)]) == 0
    assert rd.latest_foreign_claims_supersession(repo, rel) == []


def test_record_persists_a_list_even_when_the_run_record_froze_no_claims(tmp_path):
    repo, record, rel, head, _ = _foreign_record(tmp_path, 0)
    text = record.read_text(encoding="utf-8").replace("foreign_claims: []\n", "")
    record.write_text(text, encoding="utf-8")
    assert rd.main(["record", "--run-record", str(record), "--result-json", _result_json(head),
                    "--repo-root", str(repo)]) == 0
    assert rd.latest_foreign_claims_supersession(repo, rel) == []


def test_record_without_repo_root_writes_into_the_run_records_repo(tmp_path, monkeypatch):
    repo, record, rel, head, _ = _foreign_record(tmp_path, 1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(rd, "_claim_held", lambda path, cwd: False)
    assert rd.main(["record", "--run-record", str(record), "--result-json", _result_json(head)]) == 0
    assert rd.latest_foreign_claims_supersession(repo, rel) == []
    assert not (elsewhere / rd.VERDICT_DIR).exists()


def _peer_touch(root, sid, path, kind, monkeypatch):
    import os

    from coordinator_core.session import touch_record

    os.makedirs(os.path.join(root, ".git"), exist_ok=True)
    sid_dir = str(session_dir_for(os.path.join(root, ".git"), sid))
    os.makedirs(sid_dir, exist_ok=True)
    touch_record.append_event(
        touch_record.sink_path(sid_dir), session_id=sid, agent_id=None,
        verb=touch_record.VERB_TOUCH, path=path, kind=kind,
    )
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda *a, **k: True)


def test_a_live_read_only_claimant_is_not_a_foreign_claim(tmp_path, monkeypatch):
    import os

    from coordinator_core.session import touch_record

    root = os.path.realpath(str(tmp_path))
    _peer_touch(root, "peer-reader", "pkg/mod.py", touch_record.KIND_READ, monkeypatch)
    monkeypatch.setattr(rd, "run_git", lambda *a, **k: pytest.fail("no sha in claim"))
    assert rd.live_foreign_claims(Path(root), ["pkg/mod.py peer"], "HEAD") == []


@pytest.mark.parametrize("kind_name", ["KIND_WRITE", None])
def test_a_live_write_or_unknown_claimant_still_blocks(tmp_path, monkeypatch, kind_name):
    import os

    from coordinator_core.session import touch_record

    root = os.path.realpath(str(tmp_path))
    kind = getattr(touch_record, kind_name) if kind_name else None
    _peer_touch(root, "peer-writer", "pkg/mod.py", kind, monkeypatch)
    _peer_touch(root, "peer-reader", "pkg/mod.py", touch_record.KIND_READ, monkeypatch)
    assert rd.live_foreign_claims(Path(root), ["pkg/mod.py peer"], "HEAD") == ["pkg/mod.py peer"]


def _judge_fragment():
    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {"kind": "judge", "agents": [{"agentType": "coordinator:criterion-judge", "model": "opus",
                                      "effort": "low", "schema": "judge-result"}]}
    )
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}},
                                                  "required": ["status"]}}
    return fragment, schemas


def test_every_prompt_naming_a_commit_says_read_it_never_check_it_out():
    fragment, schemas = _judge_fragment()
    kw = dict(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", run_record_rel="r.md",
        plan_id="pln-1", run_base_sha="a" * 40, head_sha="b" * 40, claims=_CLAIMS,
    )
    sentence = rd._READ_NOT_CHECKOUT
    assert "git show" in sentence and "git diff" in sentence and "never check it out" in sentence
    judged = rd.compose_reverify_script(**kw)
    merged = rd.compose_reverify_script(rerun_tests=True, **kw)
    assert judged.count(sentence) == 2  # delivery verifier + judge, once each
    assert merged.count(sentence) == 2  # delivery verifier + the merged tests-and-judge leg, once each
    assert "Step 1 -- scoped tests" in merged and "--isolated-export" in merged
    assert rd._tests_prompt("b" * 40, "p.md", "a" * 40).count(sentence) == 1
    assert rd._tests_prompt("b" * 40, "p.md", "a" * 40, read_note=False).count(sentence) == 0
    assert rd._prime_run_prompt(["pytest x"], "b" * 40, "p.md", None).count(sentence) == 1


def test_the_diff_sha_delivery_prompt_carries_the_sentence_once():
    fragment, schemas = _judge_fragment()
    script = rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", run_record_rel="r.md",
        plan_id="pln-1", run_base_sha="a" * 40, head_sha="b" * 40, claims=[], diff_sha="c" * 40,
    )
    assert script.count(rd._READ_NOT_CHECKOUT) == 2


def test_degraded_host_reverify_script_names_no_all_tools_type_and_merges_tests_and_judge():
    import re

    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {"kind": "judge", "agents": [{"agentType": "coordinator:criterion-judge", "model": "opus",
                                      "effort": "low", "schema": "judge-result"}]}
    )
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}},
                                                  "required": ["status"]}}
    kw = dict(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", run_record_rel="r.md",
        plan_id="pln-1", run_base_sha="a" * 40, head_sha="b" * 40, claims=_CLAIMS, rerun_tests=True,
    )
    normal = rd.compose_reverify_script(**kw)
    degraded = rd.compose_reverify_script(host_degraded=True, **kw)
    assert degraded == normal
    assert "general-purpose" not in degraded
    assert normal.count("agent(") == 2  # delivery verifier + the merged verify leg
    assert "criterion: _judge" in degraded
    assert re.search(r"agentType:\s*'coordinator:code-reviewer'", degraded)
