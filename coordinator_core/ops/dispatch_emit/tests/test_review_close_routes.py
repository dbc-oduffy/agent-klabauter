"""Close routes for hand-landed work: --review-only row sources, --rejudge inputs, --box-terms."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks.block_dispatch_suite_invocation import _classify
from coordinator_core.ops.dispatch_emit import cli
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.emit import _meta_block, compose_script
from coordinator_core.ops.dispatch_emit.spine_read import coded_row_ids, read_spine
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_emit_dag import _write_row
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path
from coordinator_core.ops.review_stamp import MintRefusal, _not_coded_rows, mint
from coordinator_core.ops.tests.test_review_stamp_superseding_record import _git, _plan, _record, _repo
from coordinator_core.session import record_homes

# Real git repo built by the _unmet_run helper; needs a real process.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BASE = "abc1234def"
_SPINE = (
    "---\nplan_id: pln-x\nstatus: executing\n---\n\n# P\n\n## Tasks\n\n```yaml plan-tasks\n"
    "- id: C1\n  title: one\n  writes: [a.py]\n  disposition: coded\n"
    "- id: C2\n  title: two\n  writes: [b.py]\n  disposition: done\n"
    "- id: C3\n  title: three\n  writes: [c.py]\n```\n"
)


def _plan_file(tmp_path):
    path = tmp_path / "p.md"
    path.write_text(_SPINE, encoding="utf-8")
    return path


def _drive(tmp_path, monkeypatch, extra, *, run_base=True):
    """Run the CLI up to the engine hand-off; return the params it built."""
    captured = {}

    def fake(params, *a, **k):
        captured.update(params)
        return {"ok": True, "path": str(tmp_path / "o.workflow.mjs")}

    monkeypatch.setattr(cli, "_dispatch_emit", fake)
    monkeypatch.chdir(tmp_path)
    argv = ["--plan", str(_plan_file(tmp_path)), "--out", str(tmp_path / "o.workflow.mjs"), *extra]
    if run_base:
        argv += ["--run-base", _BASE]
    cli.main(argv)
    assert captured, "CLI never reached the engine"
    return captured


def test_coded_row_ids_folds_the_done_alias(tmp_path):
    assert coded_row_ids(_plan_file(tmp_path)) == {"C1", "C2"}


def test_keep_coded_returns_the_coded_row_as_a_row(tmp_path):
    plan = _plan_file(tmp_path)

    assert [r.id for r in read_spine(plan)] == ["C3"]
    assert [r.id for r in read_spine(plan, keep_coded=frozenset({"C1"}))] == ["C1", "C3"]


def test_review_only_with_no_source_derives_the_coded_rows(tmp_path, monkeypatch):
    params = _drive(tmp_path, monkeypatch, ["--review-only"])

    assert params["review_only_rows"] == ["C1", "C2"]
    assert params["run_base_sha"] == _BASE


def test_rows_flag_names_rows_explicitly(tmp_path, monkeypatch):
    params = _drive(tmp_path, monkeypatch, ["--review-only", "--rows", "C2, C3"])

    assert params["review_only_rows"] == ["C2", "C3"]


def test_checkpoint_subjects_union_with_rows(tmp_path, monkeypatch):
    run = tmp_path / "run.txt"
    run.write_text("x checkpoint(wave 1): 1 rows — C1", encoding="utf-8")

    params = _drive(tmp_path, monkeypatch, ["--review-only", str(run), "--rows", "C3"])

    assert params["review_only_rows"] == ["C1", "C3"]


def test_rows_without_review_only_is_a_usage_error(tmp_path):
    assert cli.main(["--plan", str(_plan_file(tmp_path)), "--rows", "C1"]) == cli.EXIT_USAGE


def test_review_only_script_composes_over_a_coded_row(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit as emit_mod
    from coordinator_core.ops.dispatch_emit.emit import emit_script

    monkeypatch.setattr(emit_mod, "_pin_review_terminal", lambda base, root: "f" * 40)

    script = emit_script(
        _plan_file(tmp_path),
        repo_root=tmp_path,
        review_only_rows=frozenset({"C1"}),
        run_base_sha=_BASE,
        review_roster_fragment=REVIEW_KW["review_roster_fragment"],
        review_stage_schemas=REVIEW_KW["review_stage_schemas"],
    )

    assert "Review-only: rows C1, base " + _BASE in script


def _unmet_run(tmp_path, status="not_met"):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    record = _record(
        repo, head, criterion={"status": status, "observation": "o", "sidecar": None},
        tests={"status": "pass", "run": 1, "failed": 0, "sidecar": None},
    )
    return repo, head, record


@pytest.mark.parametrize("status", ["not_met", "indeterminate"])
def test_rejudge_emits_from_a_recorded_unmet_delivery_verdict(tmp_path, monkeypatch, status):
    repo, head, record = _unmet_run(tmp_path, status)
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (record, {"verdict": "PASS"}))
    monkeypatch.setattr(rd, "_head_sha", lambda root: head)
    plan = _plan(repo)
    out = repo / "docs" / "plans" / "p.rejudge.workflow.mjs"

    result = rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))

    assert result["path"] == str(out) and out.exists()
    assert rd.recorded_unmet_criterion(repo, "x", str(plan)) == {"status": "not_met", "run_base_sha": head}


_STAMP_MET = (
    "review_stamp:\n  criterion: {status: met, observation: ok, sidecar: null}\n"
)


def _spined_plan(repo, rows, extra_fm=""):
    """Rewrite the repo's plan with a task spine of `(id, disposition)` rows."""
    plan = _plan(repo)
    text = plan.read_text(encoding="utf-8")
    head, _, rest = text.partition("\n---\n")
    body = "".join(f"- id: {i}\n  title: t\n  writes: [a.py]\n  disposition: {d}\n" for i, d in rows)
    plan.write_text(
        f"{head}\n{extra_fm}---\n{rest}\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8"
    )
    return plan


def test_rejudge_refuses_a_met_stamp_with_nothing_recorded_unmet(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _spined_plan(repo, [("C1", "coded")], extra_fm=_STAMP_MET)
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (None, None))

    with pytest.raises(rd.ReverifyRefused, match="no unmet review_stamp criterion"):
        rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(repo / "o.workflow.mjs"))


def test_rejudge_emits_the_judge_only_script_for_an_unstamped_coded_plan(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _spined_plan(repo, [("C1", "coded"), ("C2", "done"), ("C3", "backlogged")])
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (None, None))
    out = repo / "o.workflow.mjs"

    rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))

    script = out.read_text(encoding="utf-8")
    assert script.count("agent(") == 1
    assert re.search(r'"?rejudge"?:\s*true', script)
    assert re.search(rf'"?run_base_sha"?:\s*"{head}"', script)


def test_rejudge_run_base_prefers_execution_authorized_sha(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _spined_plan(repo, [("C1", "coded")], extra_fm="execution_authorized_sha: deadbeef\n")
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (None, None))
    out = repo / "o.workflow.mjs"

    rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))

    assert re.search(r'"?run_base_sha"?:\s*"deadbeef"', out.read_text(encoding="utf-8"))


def test_rejudge_refuses_an_unstamped_plan_with_an_open_row(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _spined_plan(repo, [("C1", "coded"), ("C2", "open"), ("C3", "open")])
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (None, None))

    with pytest.raises(rd.ReverifyRefused, match="C2, C3"):
        rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(repo / "o.workflow.mjs"))


def test_rejudge_reads_a_discharged_row_as_the_stamp_does(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _spined_plan(repo, [("C1", "coded"), ("C2", "open"), ("C3", "open")])
    monkeypatch.setattr(rd, "resolve_delivery_in_force", lambda *a, **k: (None, None))
    out = repo / "o.workflow.mjs"
    sidecar = evidence_sidecar_path(plan)
    entry = {"commit": _git(repo, "rev-parse", "HEAD"), "evidence": "landed by hand"}

    sidecar.write_text(yaml.safe_dump({EM_DISCHARGE_KEY: {"C2": entry}}), encoding="utf-8")
    assert _not_coded_rows(plan) == ["C3"]
    with pytest.raises(rd.ReverifyRefused, match="rows not coded: C3$"):
        rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))

    sidecar.write_text(yaml.safe_dump({EM_DISCHARGE_KEY: {"C2": entry, "C3": entry}}), encoding="utf-8")
    assert _not_coded_rows(plan) == []
    rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))
    assert re.search(r'"?rejudge"?:\s*true', out.read_text(encoding="utf-8"))


def test_record_carries_the_run_base_of_the_emitted_script(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")

    rel = rd.record_criterion_rejudge(
        repo_root=repo, plan_id="pln-x", head_sha=head,
        criterion={"status": "met", "observation": "o"}, run_base_sha="b" * 40,
    )

    fm = yaml.safe_load((repo / rel).read_text(encoding="utf-8").split("---\n")[1])
    assert fm["run_base_sha"] == "b" * 40 and fm["head_sha"] == head


def test_mint_refuses_not_met_until_a_met_rejudge_record_follows(tmp_path):
    repo, head, record = _unmet_run(tmp_path)
    with pytest.raises(MintRefusal, match="criterion"):
        mint(_plan(repo), repo, build_test_path=None, superseding_record=record)

    plan_id = yaml.safe_load(_plan(repo).read_text(encoding="utf-8").split("---\n")[1])["plan_id"]
    path = Path(record_homes.home_dir(str(repo), "delivery-verdicts")) / "2026-10" / "x.rejudge.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"kind": "criterion-rejudge", "plan_id": plan_id, "head_sha": head,
          "recorded_at": "2026-10-02T00:00:00.000000Z",
          "criterion": {"status": "met", "observation": "judged", "sidecar": None}}
    path.write_text("---\n" + yaml.safe_dump(fm) + "---\n", encoding="utf-8")

    stamp = mint(_plan(repo), repo, build_test_path=None, superseding_record=record)
    assert stamp["criterion"]["status"] == "met"


def _terms(tmp_path, text="no next build\nno pnpm build (12 GB)\n"):
    path = tmp_path / "terms.txt"
    path.write_text(text, encoding="utf-8")
    return path


def test_box_terms_reach_every_brief_via_the_preamble(tmp_path, monkeypatch):
    params = _drive(tmp_path, monkeypatch, ["--box-terms", str(_terms(tmp_path))], run_base=False)

    assert params["box_terms"] == ["no next build", "no pnpm build (12 GB)"]
    assert params["preamble"] == (
        "Box terms (from the driver; binding):\n- no next build\n- no pnpm build (12 GB)"
    )


def test_box_terms_append_after_a_named_preamble(tmp_path, monkeypatch):
    pre = tmp_path / "pre.md"
    pre.write_text("POSTURE", encoding="utf-8")

    params = _drive(
        tmp_path, monkeypatch, ["--preamble", str(pre), "--box-terms", str(_terms(tmp_path))], run_base=False
    )

    assert params["preamble"].startswith("POSTURE\n\nBox terms (from the driver; binding):")


def test_empty_or_unreadable_box_terms_refused(tmp_path):
    base = ["--plan", str(_plan_file(tmp_path)), "--out", str(tmp_path / "o.workflow.mjs"), "--box-terms"]

    assert cli.main([*base, str(_terms(tmp_path, "\n  \n"))]) == cli.EXIT_USAGE
    assert cli.main([*base, str(tmp_path / "missing.txt")]) == cli.EXIT_USAGE


def test_box_terms_recorded_in_script_meta_and_guard_clean():
    script = compose_script(
        [[_write_row("C1")]],
        name="wf", description="d", box_terms=("no next build", "no pnpm build"),
        preamble="Box terms (from the driver; binding):\n- no next build",
        **REVIEW_KW,
    )

    assert "boxTerms: ['no next build', 'no pnpm build']" in script.replace('"', "'")
    assert "Box terms (from the driver; binding)" in script
    assert [h for h in _classify(script, None) if h.position == "imperative"] == []


def test_no_box_terms_leaves_meta_unchanged():
    assert "boxTerms" not in _meta_block("wf", "d", ["P"])


@pytest.mark.parametrize("route", [["--rejudge"], ["--reverify-delivery", "run.json"]])
def test_close_route_fire_fires_and_prints_the_handle(tmp_path, monkeypatch, capsys, route):
    import coordinator_core.ops.workflow_fire.fire as fire_module

    script = tmp_path / "p.workflow.mjs"
    script.write_text("// emitted\n", encoding="utf-8")
    monkeypatch.setattr(rd, "emit_rejudge", lambda **_: {"path": str(script)})
    monkeypatch.setattr(rd, "emit_reverify", lambda **_: {"path": str(script)})
    fired = []
    monkeypatch.setattr(fire_module, "fire_workflow", lambda path, cwd=None, run_id=None: fired.append(path) or {"fire_id": "f1"})

    code = cli.main([*route, "--plan", str(tmp_path / "p.md"), "--repo-root", str(tmp_path), "--fire"])

    assert code == 0 and fired == [str(script)]
    document = json.loads(capsys.readouterr().out)
    assert document["fire"] == {"fire_id": "f1"} and document["path"] == str(script)


def test_box_terms_default_to_the_machine_local_path(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver

    terms = _terms(tmp_path)
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(terms) if key == cli.BOX_TERMS_KEY else None
    )

    params = _drive(tmp_path, monkeypatch, [], run_base=False)

    assert params["box_terms"] == ["no next build", "no pnpm build (12 GB)"]
