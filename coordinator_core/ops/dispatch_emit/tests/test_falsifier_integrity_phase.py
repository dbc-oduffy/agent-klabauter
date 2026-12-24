"""Blinding, can-report-red computation, and label stability of the falsifier-integrity phase."""

from __future__ import annotations

import subprocess
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import falsifier_integrity_phase as fip


@pytest.fixture(autouse=True)
def _rubric(tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp("rubric") / "falsifier-integrity-reviewer.md"
    path.write_text("rubric A\n", encoding="utf-8")
    monkeypatch.setattr(fip, "_reviewer_rubric_path", lambda: path)
    return path


_COVERED = {
    "verdict": "COVERED",
    "requirement_sites": [],
    "instrument_roots": [],
    "instrument_match": None,
    "missed_sites": [],
}


@pytest.fixture(autouse=True)
def _covered(monkeypatch):
    monkeypatch.setattr(fip, "instrument_coverage", lambda *a, **k: dict(_COVERED))


_PLAN = """---
title: x
prime_exit_criterion:
  statement: the gate can fail
  falsifier:
    how: {how}
    baseline_output: green today
    baseline_ref: abc1234
    expected_when_true: red
---
# Plan

## Acceptance Criteria
| AC-1 | secret |

```yaml plan-tasks
- id: C1
```
"""


def _repo(tmp_path: Path, how: str, name: str = "p1") -> str:
    (tmp_path / "tools").mkdir(exist_ok=True)
    (tmp_path / "tools" / "inst.py").write_text("print('ok')\n", encoding="utf-8")
    rel = f"docs/plans/{name}.md"
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_text(_PLAN.format(how=how), encoding="utf-8")
    return rel


def test_plans_with_falsifier_filters(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    (tmp_path / "docs/plans/none.md").write_text("---\ntitle: y\n---\n# P\n", encoding="utf-8")
    got = fip.plans_with_falsifier([a, "docs/plans/none.md"], repo_root=tmp_path)
    assert got == frozenset({a})


def test_py_instrument_yields_report(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("reports"))
    data = json.loads(inp.report_json)
    assert {"filename", "verdict", "findings"} <= set(data)
    assert data["filename"] == "tools/inst.py"
    assert inp.report_path == "reports/p1.json"
    assert inp.baseline_ref == "abc1234"
    assert inp.criterion == "the gate can fail"


def test_report_has_no_line_a_capped_reader_would_truncate(tmp_path, monkeypatch):
    a = _repo(tmp_path, "run tools/inst.py")
    findings = [{"code": "NO_EXIT_PATH", "line": i, "detail": "x" * 120} for i in range(40)]
    monkeypatch.setattr(
        fip, "_load_verdict_reaches_exit",
        lambda: lambda source, name: {"filename": name, "verdict": "NO_EXIT_PATH", "findings": findings},
    )
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("reports"))
    assert len(inp.report_json) > 1500
    assert max(len(line) for line in inp.report_json.splitlines()) <= 1500


def test_command_shaped_how_yields_none(tmp_path):
    a = _repo(tmp_path, "run pytest -q")
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("r"))
    assert inp.report_path is None and inp.report_json is None
    [spec] = fip.review_specs([inp])
    assert "no code to walk" in spec.prompt


def test_missing_py_file_yields_none(tmp_path):
    a = _repo(tmp_path, "run tools/absent.py")
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("r"))
    assert inp.report_json is None


def test_prompt_is_blinded_and_labels_are_ordinal_and_stable(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py", "stem-one")
    b = _repo(tmp_path, "run pytest", "other")
    inputs = fip.review_inputs([a, b], repo_root=tmp_path, report_dir=Path("r"))
    specs = fip.review_specs(inputs)
    assert [s.label for s in specs] == ["falsifier-integrity:1", "falsifier-integrity:2"]
    assert [s.label for s in fip.review_specs(inputs)] == [s.label for s in specs]
    for s in specs:
        for leak in ("docs/plans", "Acceptance", "plan-tasks", "secret"):
            assert leak not in s.prompt
        assert "stem-one" not in s.label
        assert s.agent_type == fip.REVIEWER_AGENT_TYPE
        assert s.model == fip.reviewer_agent_model()
        assert s.schema == "falsifier_integrity_result"


def test_sh_instrument_yields_report(tmp_path):
    a = _repo(tmp_path, "run tools/probe.sh")
    (tmp_path / "tools" / "probe.sh").write_text("#!/bin/sh\ngrep x y || true\n", encoding="utf-8")
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("reports"))
    assert json.loads(inp.report_json)["verdict"] == "NO_EXIT_PATH"
    assert inp.report_path == "reports/p1.json"


def _write_verdict(root: Path, inp, **over):
    doc = {
        "falsifier_sha": inp.falsifier_sha,
        "plan_sha": inp.plan_sha,
        "verdict": "BROKEN",
        "tells": ["SCOPE-WIDER-THAN-CLAIM"],
    }
    doc.update(over)
    target = root / inp.cache_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc), encoding="utf-8")


def test_cache_miss_dispatches_a_reviewer_and_names_where_to_persist(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("state/mi/run.can-report-red"))
    assert inp.cached is None and inp.report_json is not None
    assert inp.cache_path == "state/mi/.can-report-red/p1.verdict.json"
    [spec] = fip.review_specs([inp])
    assert spec.schema == "falsifier_integrity_result"
    assert spec.cache_key == (inp.falsifier_sha, inp.plan_sha)
    assert spec.model == "sonnet"


def test_cache_hit_skips_the_reviewer_and_writes_no_report(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    report_dir = Path("state/mi/run.can-report-red")
    [miss] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, miss)
    [hit] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert hit.cached == {"verdict": "BROKEN", "tells": ["SCOPE-WIDER-THAN-CLAIM"]}
    assert hit.report_path is None and hit.report_json is None
    [spec] = fip.review_specs([hit])
    assert spec.schema == "cached_result" and spec.cache_key is None
    assert json.loads(spec.prompt) == {
        "verdict": "BROKEN",
        "tells": [{"tell": "SCOPE-WIDER-THAN-CLAIM", "status": "FIRED"}],
    }


def test_cache_is_shared_across_run_ids(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    [first] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("state/mi/run1.can-report-red"))
    _write_verdict(tmp_path, first, verdict="SOUND", tells=[])
    [second] = fip.review_inputs([a], repo_root=tmp_path, report_dir=Path("state/mi/run2.can-report-red"))
    assert second.cached == {"verdict": "SOUND", "tells": []}


def test_plan_edit_instrument_edit_and_corrupt_file_each_invalidate(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base)

    plan = tmp_path / a
    plan.write_text(plan.read_text(encoding="utf-8") + "\nedit\n", encoding="utf-8")
    [edited_plan] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert edited_plan.cached is None

    _write_verdict(tmp_path, edited_plan)
    (tmp_path / "tools" / "inst.py").write_text("print('changed')\n", encoding="utf-8")
    [edited_instrument] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert edited_instrument.cached is None

    (tmp_path / edited_instrument.cache_path).write_text("{not json", encoding="utf-8")
    [corrupt] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert corrupt.cached is None


def test_only_sound_and_broken_verdicts_are_ever_replayed(tmp_path):
    a = _repo(tmp_path, "run tools/inst.py")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base, verdict="UNREVIEWABLE", tells=[])
    [again] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert again.cached is None


def test_reviewer_model_is_the_engine_table_entry():
    from coordinator_core.ops.dispatch_emit import emit

    assert fip.reviewer_agent_model() == emit._AGENT_MODELS[fip.REVIEWER_AGENT_TYPE]


def test_rubric_identity_change_invalidates_cached_verdict(tmp_path, _rubric):
    a = _repo(tmp_path, "run tools/inst.py")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base)
    _rubric.write_text("rubric B\n", encoding="utf-8")
    [changed] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert changed.cached is None
    _rubric.write_text("rubric A\n", encoding="utf-8")
    [again] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert again.cached == {"verdict": "BROKEN", "tells": ["SCOPE-WIDER-THAN-CLAIM"]}


def test_rubric_identity_unresolved_neither_replays_nor_persists(tmp_path, monkeypatch):
    a = _repo(tmp_path, "run tools/inst.py")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base)
    monkeypatch.setattr(fip, "_reviewer_rubric_path", lambda: None)
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert inp.cached is None and inp.cache_path is None
    [spec] = fip.review_specs([inp])
    assert spec.cache_path is None and spec.cache_key is None


def test_rubric_identity_is_line_ending_stable(tmp_path, _rubric):
    _rubric.write_bytes(b"line1\nline2\n")
    lf = fip._reviewer_rubric_identity()
    _rubric.write_bytes(b"line1\r\nline2\r\n")
    assert fip._reviewer_rubric_identity() == lf != ""


@pytest.mark.parametrize("sub", ["agents", "coordinator/agents"])
def test_rubric_path_resolves_under_content_root_in_both_layouts(tmp_path, monkeypatch, sub):
    from coordinator_core import content_root

    monkeypatch.undo()
    monkeypatch.setattr(content_root, "read_content_root", lambda: str(tmp_path))
    assert fip._reviewer_rubric_path() is None
    target = tmp_path / sub / "falsifier-integrity-reviewer.md"
    target.parent.mkdir(parents=True)
    target.write_text("rubric", encoding="utf-8")
    assert fip._reviewer_rubric_path() == target


def test_rubric_path_is_none_when_content_root_unset(monkeypatch):
    from coordinator_core import content_root

    monkeypatch.undo()
    monkeypatch.setattr(content_root, "read_content_root", lambda: "")
    assert fip._reviewer_rubric_path() is None


def test_rubric_identity_unreadable_rubric_is_unresolved(_rubric):
    _rubric.write_bytes(b"\xff\xfe\x00bad")
    assert fip._reviewer_rubric_identity() == ""


_SCOPE_BLOCK = (
    "    requirement_scope:\n"
    "      sites_command: find tools/b -name '*.py'\n"
    "      roots: [tools/a]\n"
)


def _scoped_repo(tmp_path: Path, instrument_roots: str, scope: bool = True) -> str:
    (tmp_path / "tools" / "b").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tools" / "b" / "y.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tools" / "inst.py").write_text(f"ROOTS = {instrument_roots}\n", encoding="utf-8")
    rel = "docs/plans/p1.md"
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    text = _PLAN.format(how="run tools/inst.py")
    if scope:
        text = text.replace("    expected_when_true: red\n", "    expected_when_true: red\n" + _SCOPE_BLOCK)
    (tmp_path / rel).write_text(text, encoding="utf-8")
    return rel


@pytest.fixture
def _real_coverage(monkeypatch):
    from coordinator_core.verify_coverage import coverage as real

    monkeypatch.setattr(fip, "instrument_coverage", real.instrument_coverage)
    monkeypatch.setattr(real, "_run_sites", lambda command, root: ("tools/b/y.py\n", ""))


def _review(tmp_path, rel):
    [inp] = fip.review_inputs([rel], repo_root=tmp_path, report_dir=Path("state/mi/run.can-report-red"))
    return inp, fip.review_specs([inp])[0]


def test_missed_site_is_a_fired_tell_the_reviewer_cannot_clear(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a",)')
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report["verdict"] == "SCOPE_SMALLER_THAN_REQUIREMENT"
    assert "tools/b/y.py" in inp.coverage_report["missed_sites"]
    assert spec.schema == "cached_result" and spec.cache_key is None
    assert json.loads(spec.prompt) == {
        "verdict": "BROKEN",
        "tells": [{"tell": "SCOPE_SMALLER_THAN_REQUIREMENT", "status": "FIRED"}],
    }


def test_covering_roots_dispatch_the_reviewer_with_the_coverage_report(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a", "tools/b")')
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report["verdict"] == "COVERED"
    assert spec.schema == "falsifier_integrity_result"
    assert "coverage_report: " in spec.prompt and "tools/b/y.py" in spec.prompt


def test_instrument_own_match_constant_that_misses_a_site_is_a_fired_tell(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a", "tools/b")')
    inst = tmp_path / "tools" / "inst.py"
    inst.write_text(inst.read_text(encoding="utf-8") + 'MATCH = "never_in_site"\n', encoding="utf-8")
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report["instrument_match"] == "never_in_site"
    assert inp.coverage_report["verdict"] == "SCOPE_SMALLER_THAN_REQUIREMENT"
    assert inp.coverage_report["missed_sites"] == ["tools/b/y.py"]
    assert json.loads(spec.prompt)["verdict"] == "BROKEN"


def test_undeclared_requirement_scope_is_a_named_red(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a",)', scope=False)
    _sized(tmp_path, rel, "M")
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report["verdict"] == "REQUIREMENT_SCOPE_UNDECLARED"
    assert json.loads(spec.prompt)["tells"] == [{"tell": "REQUIREMENT_SCOPE_UNDECLARED", "status": "FIRED"}]


def test_coverage_red_misses_a_cached_sound_verdict_and_forces_broken(tmp_path, monkeypatch):
    a = _repo(tmp_path, "run tools/inst.py")
    _sized(tmp_path, a, "M")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base, verdict="SOUND", tells=[])
    red = dict(_COVERED, verdict="SCOPE_SMALLER_THAN_REQUIREMENT", missed_sites=["m.py"])
    monkeypatch.setattr(fip, "instrument_coverage", lambda *a, **k: dict(red))
    [inp] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert inp.cached is None
    [spec] = fip.review_specs([inp])
    assert json.loads(spec.prompt)["verdict"] == "BROKEN"


def test_a_new_requirement_site_misses_the_cache(tmp_path, monkeypatch):
    a = _repo(tmp_path, "run tools/inst.py")
    _sized(tmp_path, a, "M")
    report_dir = Path("state/mi/run.can-report-red")
    [base] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    _write_verdict(tmp_path, base, verdict="SOUND", tells=[])
    wider = dict(_COVERED, requirement_sites=["new_site.py"])
    monkeypatch.setattr(fip, "instrument_coverage", lambda *a, **k: dict(wider))
    [after] = fip.review_inputs([a], repo_root=tmp_path, report_dir=report_dir)
    assert after.cached is None
    assert after.falsifier_sha != base.falsifier_sha


def _sized(tmp_path: Path, rel: str, tshirt: str) -> None:
    sizing = tmp_path / "state" / "sizings" / "s.yaml"
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text(f"estimate:\n  tshirt: {tshirt}\n", encoding="utf-8")
    plan = tmp_path / rel
    text = plan.read_text(encoding="utf-8")
    plan.write_text(text.replace("---\n", "---\nsizing_object: state/sizings/s.yaml\n", 1), encoding="utf-8")


@pytest.mark.parametrize("tshirt", ["XS", "S"])
def test_a_plan_sized_below_m_without_scope_is_not_a_requirement_scope_red(tmp_path, _real_coverage, tshirt):
    rel = _scoped_repo(tmp_path, '("tools/a",)', scope=False)
    _sized(tmp_path, rel, tshirt)
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report is None
    assert spec.schema == "falsifier_integrity_result"


@pytest.mark.parametrize("tshirt", ["M", "L", "XL"])
def test_a_plan_sized_m_or_above_without_scope_is_still_the_named_red(tmp_path, _real_coverage, tshirt):
    rel = _scoped_repo(tmp_path, '("tools/a",)', scope=False)
    _sized(tmp_path, rel, tshirt)
    inp, _ = _review(tmp_path, rel)
    assert inp.coverage_report["verdict"] == "REQUIREMENT_SCOPE_UNDECLARED"


def test_an_unsized_plan_without_scope_keeps_its_prior_result(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a",)', scope=False)
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report is None
    assert spec.schema == "falsifier_integrity_result"
    assert "coverage_report" not in spec.prompt


def test_a_command_shaped_how_on_an_m_plus_plan_keeps_no_code_to_walk(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a",)', scope=False)
    plan = tmp_path / rel
    plan.write_text(plan.read_text(encoding="utf-8").replace("run tools/inst.py", "rg -c foo ."), encoding="utf-8")
    _sized(tmp_path, rel, "L")
    inp, spec = _review(tmp_path, rel)
    assert inp.coverage_report is None
    assert spec.schema == "falsifier_integrity_result"
    assert "can_report_red_report: no code to walk" in spec.prompt


def test_a_small_plan_that_declares_a_scope_is_still_checked(tmp_path, _real_coverage):
    rel = _scoped_repo(tmp_path, '("tools/a",)')
    _sized(tmp_path, rel, "S")
    inp, _ = _review(tmp_path, rel)
    assert inp.coverage_report["verdict"] == "SCOPE_SMALLER_THAN_REQUIREMENT"


def _run_return_js(reply: dict) -> dict:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    body = "\n".join(fip.reviewer_return_js("'reports/p1/C1.md'"))
    script = (
        "const _verdictReports = []; const r = {id: 'C1'};"
        f"const _v = {json.dumps(reply)};"
        f"const out = (() => {{ {body} }})();"
        "console.log(JSON.stringify({out, reports: _verdictReports}));"
    )
    done = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(done.stdout)


_FULL_REPLY = {
    "verdict": "BROKEN",
    "tells": [
        {"tell": "T1", "status": "FIRED", "note": "prose-note"},
        {"tell": "T2", "status": "CLEAR", "note": "more-prose"},
    ],
    "contamination": "contamination-prose",
    "body": "BODY-PROSE-LONG",
}


def test_reviewer_return_carries_only_structured_fields_and_the_sidecar_marker():
    result = _run_return_js(_FULL_REPLY)
    assert result["out"] == 'DONE: C1 verdict BROKEN tells ["T1"]\nSidecar: reports/p1/C1.md'
    for prose in ("BODY-PROSE-LONG", "contamination-prose", "prose-note", "T2"):
        assert prose not in result["out"]


def test_reviewer_full_reply_is_persisted_engine_side_at_the_sidecar_path():
    result = _run_return_js(_FULL_REPLY)
    [report] = result["reports"]
    assert report["path"] == "reports/p1/C1.md"
    assert json.loads(report["text"]) == _FULL_REPLY


def test_reviewer_return_with_no_tells_array_still_returns_a_verdict_line():
    result = _run_return_js({"verdict": "UNREVIEWABLE", "contamination": "", "body": "b"})
    assert result["out"].startswith('DONE: C1 verdict UNREVIEWABLE tells []\nSidecar: ')


def test_python_dash_m_module_resolves_to_its_source_file(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    assert fip.resolve_instrument("python -m pkg.mod --flag", tmp_path) == ("pkg/mod.py", None)


def test_python_dash_m_package_resolves_to_dunder_main(tmp_path):
    (tmp_path / "pkg" / "mod").mkdir(parents=True)
    (tmp_path / "pkg" / "mod" / "__main__.py").write_text("x = 1\n", encoding="utf-8")
    assert fip.resolve_instrument("python3 -m pkg.mod", tmp_path) == ("pkg/mod/__main__.py", None)


def test_python_dash_m_unresolvable_module_stays_uncheckable(tmp_path):
    assert fip.resolve_instrument("python -m pkg.missing", tmp_path) == (None, None)
    assert fip.resolve_instrument("python -m pytest", tmp_path) == (None, None)


def test_consumed_fields_are_the_verdict_and_tells_only():
    assert fip.CALLER_CONSUMED_FIELDS == ("verdict", "tells")


def test_wrapper_runner_resolves_wrapped_test_instrument_and_rejects_ambiguous_multi_file(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.emit import _judge_coverage_report
    from coordinator_core.verify_coverage import coverage

    (tmp_path / "coordinator.local.md").write_text(
        '---\nfast_test_cmd: "python3 bin/run-fast-tests.py"\n---\n', encoding="utf-8",
    )
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "run-fast-tests.py").write_text("print('wrapper')\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    target = "tests/test_project_chunker_host_overlap.py"
    (tmp_path / target).write_text('ROOTS = ("src",)\n', encoding="utf-8")
    other = "tests/test_second_target.py"
    (tmp_path / other).write_text('ROOTS = ("src",)\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: ("src/m.py\n", ""))

    cmd = f"python3 bin/run-fast-tests.py {target}"
    assert fip.instrument_path(cmd, tmp_path) == target
    assert fip.instrument_path(f"python3 {target}", tmp_path) == target
    assert fip.instrument_path("python3 bin/run-fast-tests.py", tmp_path) == "bin/run-fast-tests.py"

    plan = (
        f"---\nprime_exit_criterion:\n  falsifier:\n    how: {cmd}\n    requirement_scope:\n"
        "      sites_command: git ls-files src\n      roots: [src]\n---\n# plan\n"
    )
    assert _judge_coverage_report(plan, {"how": cmd}, tmp_path)["verdict"] == "COVERED"

    # Ambiguous multi-target under a declared wrapper fails clearly as UNCHECKABLE.
    ambig_wrapped = f"python3 bin/run-fast-tests.py {target} {other}"
    assert fip.instrument_path(ambig_wrapped, tmp_path) is None
    rep1 = _judge_coverage_report(plan, {"how": ambig_wrapped}, tmp_path)
    assert rep1["verdict"] == "UNCHECKABLE" and "ambiguous instrument" in rep1["detail"]

    # Two undeclared scripts never pick one merely because it carries ROOTS.
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "plain.py").write_text("x = 1\n", encoding="utf-8")
    ambig_pair = f"python3 tools/plain.py {target}"
    assert fip.instrument_path(ambig_pair, tmp_path) is None
    rep2 = _judge_coverage_report(plan, {"how": ambig_pair}, tmp_path)
    assert rep2["verdict"] == "UNCHECKABLE" and "ambiguous instrument" in rep2["detail"]

