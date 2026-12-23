"""
coordinator_core.ops.tests.test_updatedocs_gates

Tests for the "updatedocs.gates" op and its gate battery
(coordinator_core.ops.updatedocs_gates).

Import guard: coordinator_core.ops.updatedocs_gates MUST be imported at module
load time so @register_op("updatedocs.gates") fires and populates _REGISTRY.

Coverage:
  (a) registry assertion — op name present in _REGISTRY after import
  (b) GateVerdict.UNAVAILABLE fires (not CLEAN) when an external CLI is absent
      — the core Pattern-A distinction this op exists to preserve
  (c) 11g-plugin-wiki: exit 0 with a nonzero "missing-bundled" count in stdout
      produces CONTRADICTION, never CLEAN — the memo's own worked example
  (d) 11h-skill-anchor-links: exit 1 (dead anchors) vs exit 2 (could not
      check) never collapse into the same verdict
  (e) rollup() is a pure function — severity determines "halt", not gate id
  (f) fresh-scaffold-probe fires on the 3-axis-AND fresh repo, not otherwise
  (g) distill-threshold fire/no-fire arithmetic preserved from the ported
      update-docs-probes.py logic
  (h) end-to-end: the "updatedocs.gates" op dispatch returns a verdict array
      + rollup for a `params["gates"]` subset
  (i) unknown gate id in params["gates"] raises ValueError (no silent skip)

Spec backlink: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-updatedocs-gates-
  structured-verdicts.md
"""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Import guard — fires @register_op("updatedocs.gates") as a side-effect.
# ---------------------------------------------------------------------------
import coordinator_core.ops.updatedocs_gates as udg  # noqa: F401
from coordinator_core.ipc import _REGISTRY


pytestmark = pytest.mark.complete


def _run(coro):
    if asyncio.iscoroutine(coro):
        return asyncio.run(coro)
    return coro


def _write_fake_cli(path: Path, exit_code: int, stdout: str = "", stderr: str = "") -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


# ---------------------------------------------------------------------------
# (a) registry
# ---------------------------------------------------------------------------


def test_op_registered() -> None:
    assert "updatedocs.gates" in _REGISTRY


# ---------------------------------------------------------------------------
# (b) UNAVAILABLE vs CLEAN — a missing CLI must never read as "clean"
# ---------------------------------------------------------------------------


def test_lens_orthogonality_unavailable_when_cli_missing(tmp_path: Path) -> None:
    result = udg._gate_lens_orthogonality(tmp_path, tmp_path / "no-such-settings-home", {})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert result.severity is None


def test_lens_orthogonality_clean_when_cli_exits_zero(tmp_path: Path) -> None:
    cli = tmp_path / "verify-parallel-review-lens-orthogonality"
    _write_fake_cli(cli, 0)
    result = udg._gate_lens_orthogonality(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.CLEAN


def test_lens_orthogonality_finding_when_cli_exits_nonzero(tmp_path: Path) -> None:
    cli = tmp_path / "verify-parallel-review-lens-orthogonality"
    _write_fake_cli(cli, 1)
    result = udg._gate_lens_orthogonality(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.INFORMATIONAL


# ---------------------------------------------------------------------------
# (c) 11g-plugin-wiki — CONTRADICTION, not CLEAN, on exit 0 + nonzero warnings
# ---------------------------------------------------------------------------


def test_plugin_wiki_contradiction_on_clean_exit_with_warnings(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 0, stdout="clean (161 validated, 31 missing-bundled warnings)\n")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.CONTRADICTION
    assert result.detail["missing_bundled"] == 31
    assert result.detail["validated"] == 161


def test_plugin_wiki_clean_when_no_warnings(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 0, stdout="clean (161 validated)\n")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.CLEAN


def test_plugin_wiki_dev_mirror_exit_5_is_blocking_finding(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 5, stdout="dev mirror found\n")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.BLOCKING


def test_plugin_wiki_exit_3_is_finding_carrying_missing_page_output(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 3, stdout="WARN: foo.md referenced by plugin file but absent from bundled wiki (/x/foo.md)\nFAIL: 1 cited wiki page(s) missing\n")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.BLOCKING
    assert "foo.md" in result.detail["stdout"]


def test_plugin_wiki_other_nonzero_exit_stays_unavailable(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 1, stdout="")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE


# ---------------------------------------------------------------------------
# (d) 11h-skill-anchor-links — exit 1 vs exit 2 never collapse
# ---------------------------------------------------------------------------


def test_skill_anchor_links_exit1_is_blocking_finding_not_unavailable(tmp_path: Path) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 1, stdout="dead anchor found\n")
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.BLOCKING


def test_skill_anchor_links_exit2_is_unavailable_not_clean(tmp_path: Path) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 2, stderr="doctrine-surfaces.json unresolvable\n")
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert result.severity is None


def test_skill_anchor_links_exit0_with_unresolved_is_finding_not_clean(tmp_path: Path) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 0, stdout="clean (40 total, 38 qualified, 2 unresolved)\n")
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.INFORMATIONAL


def test_skill_anchor_links_exit0_clean(tmp_path: Path) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 0, stdout="clean (40 total, 40 qualified, 0 unresolved)\n")
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.CLEAN


@pytest.mark.parametrize(
    "stdout,verdict",
    [
        ("summary: total=40 ok=38 qualified=2 dead=0 unresolved=0 historical=0\n", udg.GateVerdict.CLEAN),
        ("summary: total=0 ok=0 qualified=0 dead=0 unresolved=0 historical=0\n", udg.GateVerdict.UNAVAILABLE),
        ("clean (0 total, 0 qualified, 0 unresolved)\n", udg.GateVerdict.UNAVAILABLE),
        ("summary: total=3 ok=0 qualified=3 dead=0 unresolved=0 historical=0\n", udg.GateVerdict.UNAVAILABLE),
        ("", udg.GateVerdict.UNAVAILABLE),
    ],
)
def test_skill_anchor_links_clean_needs_a_nonzero_total(tmp_path: Path, stdout, verdict) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 0, stdout=stdout)
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == verdict


# ---------------------------------------------------------------------------
# (e) rollup() — pure function over the verdict array
# ---------------------------------------------------------------------------


def test_rollup_halts_on_any_blocking_finding() -> None:
    results = [
        udg.GateResult("g1", udg.GateVerdict.CLEAN, "clean"),
        udg.GateResult("g2", udg.GateVerdict.FINDING, "bad", severity=udg.Severity.BLOCKING),
        udg.GateResult("g3", udg.GateVerdict.FINDING, "meh", severity=udg.Severity.INFORMATIONAL),
    ]
    r = udg.rollup(results)
    assert r["halt"] is True
    assert r["blocking"] == ["g2"]
    assert r["informational"] == ["g3"]
    assert r["clean"] == ["g1"]
    assert r["gate_count"] == 3


def test_rollup_no_halt_when_only_informational() -> None:
    results = [
        udg.GateResult("g1", udg.GateVerdict.FINDING, "meh", severity=udg.Severity.INFORMATIONAL),
    ]
    r = udg.rollup(results)
    assert r["halt"] is False


def test_rollup_tracks_unavailable_and_contradiction_separately() -> None:
    results = [
        udg.GateResult("g1", udg.GateVerdict.UNAVAILABLE, "no cli"),
        udg.GateResult("g2", udg.GateVerdict.CONTRADICTION, "clean but warnings", severity=udg.Severity.INFORMATIONAL),
    ]
    r = udg.rollup(results)
    assert r["unavailable"] == ["g1"]
    assert r["contradiction"] == ["g2"]
    assert r["halt"] is False


# ---------------------------------------------------------------------------
# (f) fresh-scaffold-probe — 3-axis AND
# ---------------------------------------------------------------------------


def test_fresh_scaffold_probe_fires_on_all_three_axes(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    result = udg._gate_fresh_scaffold_probe(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.INFORMATIONAL


def test_fresh_scaffold_probe_fires_with_only_agents_md(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("x")
    result = udg._gate_fresh_scaffold_probe(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.FINDING


def test_fresh_scaffold_probe_clean_when_content_present(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    (tmp_path / "DIRECTORY.md").write_text("x")
    result = udg._gate_fresh_scaffold_probe(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.CLEAN


def test_fresh_scaffold_probe_unavailable_outside_repo_root(tmp_path: Path) -> None:
    result = udg._gate_fresh_scaffold_probe(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE


def test_fresh_scaffold_probe_spawns_nothing_when_an_index_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    (tmp_path / "DIRECTORY.md").write_text("x")
    (tmp_path / "tasks").mkdir()
    calls = []
    monkeypatch.setattr(udg, "run_git", lambda *a, **k: calls.append(a))
    result = udg._gate_fresh_scaffold_probe(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.CLEAN
    assert calls == []


def test_tasks_markdown_falls_back_to_disk_walk_outside_git(tmp_path: Path) -> None:
    (tmp_path / "tasks" / "x").mkdir(parents=True)
    (tmp_path / "tasks" / "x" / "n.md").write_text("x")
    assert udg._tasks_holds_markdown(tmp_path, tmp_path / "tasks") is True
    (tmp_path / "tasks" / "x" / "n.md").unlink()
    assert udg._tasks_holds_markdown(tmp_path, tmp_path / "tasks") is False


# ---------------------------------------------------------------------------
# (g) distill-threshold arithmetic
# ---------------------------------------------------------------------------


_ADMISSIBLE_BODY = "weighty body\n" * 1000


def _cite_in_daily_log(root, paths) -> None:
    """An unharvested daily log naming ``paths``: the citation that admits a plan."""
    log = root / "archive" / "daily-summaries" / "2026-11-02.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(f"- shipped {p}\n" for p in paths), encoding="utf-8")


def _implemented_plans(root, n, *, status: str = "implemented") -> None:
    """``n`` plans heavy enough to clear the weight floor, all cited by a daily log."""
    plans = root / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (plans / f"2026-11-01-p{i}.md").write_text(
            f"---\nstatus: {status}\n---\n{_ADMISSIBLE_BODY}", encoding="utf-8"
        )
    if status == "implemented":
        _cite_in_daily_log(root, [f"docs/plans/2026-11-01-p{i}.md" for i in range(n)])


def _empty_log(root) -> None:
    log = root / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("# Columns: run | path | disposition | fate\n", encoding="utf-8")


def test_distill_threshold_fires_at_50_plus(tmp_path: Path) -> None:
    _empty_log(tmp_path)
    _implemented_plans(tmp_path, 50)
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.detail["total"] == 50  # 50 plans plus the citing log, clamped at the threshold cap


def test_distill_threshold_clean_below_threshold(tmp_path: Path) -> None:
    _empty_log(tmp_path)
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.CLEAN


def test_distill_threshold_does_not_count_unripe_plans(tmp_path: Path) -> None:
    """The old glob counted every docs/plans/*.md; only implemented plans are scannable."""
    _empty_log(tmp_path)
    _implemented_plans(tmp_path, 60, status="draft")
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    assert result.detail["total"] == 0
    assert result.verdict == udg.GateVerdict.CLEAN


def test_distill_threshold_missing_log_counts_against_an_empty_baseline(tmp_path: Path) -> None:
    """An absent log is distill.scope's empty baseline (dd57eaf5f8), so a fresh repo's backlog fires."""
    _implemented_plans(tmp_path, 60)
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.detail["days_ago"] is None and result.detail["total"] >= 20


def test_distill_threshold_total_equals_compute_scope_scannable(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_scope import PM_RULING_2026_08_06_COHORT_SPECS, compute_scope

    _empty_log(tmp_path)
    _implemented_plans(tmp_path, 7)
    specs = tmp_path / "archive" / "specs"
    specs.mkdir(parents=True)
    (specs / "2026-07-01-alpha.md").write_text(f"---\nstatus: implemented\n---\n{_ADMISSIBLE_BODY}", encoding="utf-8")
    (specs / "2026-07-02-beta.md").write_text("---\nstatus: draft\n---\nbody\n", encoding="utf-8")
    spec_log = tmp_path / "archive" / "daily-summaries" / "2026-11-03.md"
    spec_log.write_text("- shipped archive/specs/2026-07-01-alpha.md\n", encoding="utf-8")

    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    scope = compute_scope(tmp_path, run_id="t", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True)
    # Logs are triage-only (188eb970cd): 7 plans + the cited spec, never the log itself.
    assert result.detail["total"] == scope.counts["scannable"] + scope.counts["deferred"] == 8


def _cite_plans_in_page(root, name: str, n: int, *, header: str) -> None:
    page = root / "docs" / "wiki" / name
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(header + "".join(f"- docs/plans/2026-11-01-p{i}.md\n" for i in range(n)), encoding="utf-8")


def test_distill_threshold_does_not_fire_when_a_guide_already_captures_every_file(tmp_path: Path) -> None:
    """A wiki guide's citation is capture: scope admits nothing, so the gate counts 0 and stays clean."""
    from coordinator_core.ops.distill_scope import PM_RULING_2026_08_06_COHORT_SPECS, compute_scope

    _empty_log(tmp_path)
    _implemented_plans(tmp_path, 55)
    _cite_plans_in_page(tmp_path, "guide.md", 55, header="# Guide\n\n")
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    scope = compute_scope(tmp_path, run_id="t", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True)
    assert result.verdict == udg.GateVerdict.CLEAN
    assert result.detail["total"] == scope.counts["scannable"] + scope.counts["deferred"] == 0


def test_distill_threshold_counts_what_scope_admits_when_only_a_pointer_page_cites_the_files(tmp_path: Path) -> None:
    """A stamped pointer page is not capture (_is_pointer_page): scope still hands an agent every file, and so does the gate."""
    from coordinator_core.distill._common import POINTER_PAGE_STAMP
    from coordinator_core.ops.distill_scope import PM_RULING_2026_08_06_COHORT_SPECS, compute_scope

    _empty_log(tmp_path)
    _implemented_plans(tmp_path, 55)
    _cite_plans_in_page(tmp_path, "durable-pointer-index.md", 55, header=f"# Pointer index\n\nGenerated by `{POINTER_PAGE_STAMP}`.\n\n")
    result = udg._gate_distill_threshold(tmp_path, tmp_path, {})
    scope = compute_scope(tmp_path, run_id="t", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True)
    admitted = scope.counts["scannable"] + scope.counts["deferred"]
    assert admitted == 55
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.detail["total"] == min(admitted, udg._DISTILL_THRESHOLD_TOTAL)


def _write_distill_watermark(root: Path, run_date: str | None) -> None:
    body = {"base_sha": "H1", "cursor": "z", "pass_complete": True}
    if run_date is not None:
        body["run_date"] = run_date
    p = root / "state" / "run-watermarks" / "distill.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body), encoding="utf-8")


def test_distill_threshold_old_watermark_date_still_fires_and_dateless_watermark_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    log = tmp_path / "state" / "distillation-log.md"
    log.write_text("# log\n\n## Run 2026-07-22-23h55\n", encoding="utf-8")
    _write_distill_watermark(tmp_path, "2026-08-01")
    assert udg._last_distillation_days_ago(log, tmp_path) > 14
    _write_distill_watermark(tmp_path, None)
    assert udg._last_distillation_days_ago(log, tmp_path) > 14


# ---------------------------------------------------------------------------
# (h) end-to-end op dispatch
# ---------------------------------------------------------------------------


def test_op_end_to_end_runs_requested_subset(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    (tmp_path / "DIRECTORY.md").write_text("x")
    _empty_log(tmp_path)
    reply = _run(
        udg._updatedocs_gates(
            {"repo_root": str(tmp_path), "gates": ["fresh-scaffold-probe", "distill-threshold"]},
            repo_root=None,
        )
    )
    gate_ids = [g["gate_id"] for g in reply["gates"]]
    assert gate_ids == ["fresh-scaffold-probe", "distill-threshold"]
    assert reply["rollup"]["gate_count"] == 2
    assert all(g["verdict"] == "clean" for g in reply["gates"])


def test_op_crashing_gate_is_unavailable_and_siblings_keep_their_verdicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    (tmp_path / "DIRECTORY.md").write_text("x")
    _empty_log(tmp_path)

    def _boom(*_a):
        raise RuntimeError("probe blew up")

    monkeypatch.setitem(udg._GATES, "fresh-scaffold-probe", _boom)
    reply = _run(
        udg._updatedocs_gates(
            {"repo_root": str(tmp_path), "gates": ["fresh-scaffold-probe", "distill-threshold"]},
            repo_root=None,
        )
    )
    by_id = {g["gate_id"]: g for g in reply["gates"]}
    assert by_id["fresh-scaffold-probe"]["verdict"] == "unavailable"
    assert "RuntimeError" in by_id["fresh-scaffold-probe"]["summary"]
    assert by_id["distill-threshold"]["verdict"] == "clean"
    assert reply["rollup"]["gate_count"] == 2


def test_default_invocation_envelope_carries_result_through_a_pipe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Default (no `gates` param) dispatch, serialised and read back as a piped
    consumer would: the envelope has `result` even when a gate crashes."""
    import json

    from coordinator_core import ipc

    (tmp_path / "CLAUDE.md").write_text("x")
    _empty_log(tmp_path)

    def _boom(*_a):
        raise RuntimeError("probe blew up")

    monkeypatch.setattr(ipc, "is_unstamped_dispatch_allowed", lambda: True)
    monkeypatch.setitem(udg._GATES, "fresh-scaffold-probe", _boom)
    for gate_id in list(udg._GATES):
        if gate_id not in ("fresh-scaffold-probe", "distill-threshold"):
            monkeypatch.setitem(
                udg._GATES, gate_id, lambda *_a, _g=gate_id: udg.GateResult(_g, udg.GateVerdict.CLEAN, "stub")
            )
    envelope = _run(
        ipc.dispatch_message(
            {"jsonrpc": "2.0", "id": 1, "method": "updatedocs.gates",
             "_origin_worktree": str(Path(__file__).resolve().parents[3]), "params": {"repo_root": str(tmp_path)}}
        )
    )
    parsed = json.loads(json.dumps(envelope))
    assert "result" in parsed and "error" not in parsed
    by_id = {g["gate_id"]: g["verdict"] for g in parsed["result"]["gates"]}
    assert by_id["fresh-scaffold-probe"] == "unavailable"


def test_op_unknown_gate_raises_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _run(udg._updatedocs_gates({"repo_root": str(tmp_path), "gates": ["not-a-real-gate"]}, repo_root=None))


# ---------------------------------------------------------------------------
# (j) _run interpreter selection — regression guard for the P1 os.access(X_OK)
# defect: a .py CLI MUST always get the explicit sys.executable prefix,
# regardless of its own executable bit (a checked-out .py never needs +x —
# os.access(X_OK) on Windows would report True for ANY file and mask this).
# ---------------------------------------------------------------------------


def test_run_execs_py_cli_via_sys_executable_even_without_exec_bit(tmp_path: Path) -> None:
    cli = tmp_path / "check-rag-state.py"
    cli.write_text("import sys\nsys.stdout.write('ran')\nsys.exit(0)\n", encoding="utf-8")
    # Deliberately no chmod +x — a shell-exec-direct branch would fail to
    # spawn this at all on POSIX; the sys.executable branch does not care.
    proc = udg._run(cli, [])
    assert proc is not None
    assert proc.returncode == 0
    assert proc.stdout == "ran"


def test_run_non_py_cli_execs_directly_not_via_interpreter(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    _write_fake_cli(cli, 0, stdout="ok")
    proc = udg._run(cli, [])
    assert proc is not None
    assert proc.returncode == 0


# ---------------------------------------------------------------------------
# (k) _run timeout — a hung CLI must surface as UNAVAILABLE, never CLEAN,
# and must never raise TimeoutExpired out of _run.
# ---------------------------------------------------------------------------


def test_run_timeout_returns_none_not_raise(tmp_path: Path) -> None:
    cli = tmp_path / "hangs.py"
    cli.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    proc = udg._run(cli, [], timeout=0.05)
    assert proc is None


def test_default_cli_timeout_is_tight_and_never_above_registry_bound() -> None:
    from coordinator_core.external_tool_budget import bound_for

    assert udg._DEFAULT_CLI_TIMEOUT_SECONDS <= 10.0
    assert udg._DEFAULT_CLI_TIMEOUT_SECONDS <= bound_for(udg._CLI_SITE)


def test_lens_orthogonality_unavailable_not_clean_on_timeout(tmp_path: Path) -> None:
    cli = tmp_path / "verify-parallel-review-lens-orthogonality"
    cli.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    orig_timeout = udg._DEFAULT_CLI_TIMEOUT_SECONDS
    udg._DEFAULT_CLI_TIMEOUT_SECONDS = 0.05
    try:
        result = udg._gate_lens_orthogonality(tmp_path, tmp_path, {"cli": str(cli)})
    finally:
        udg._DEFAULT_CLI_TIMEOUT_SECONDS = orig_timeout
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert result.verdict != udg.GateVerdict.CLEAN


# The 11i / 11j sweeps live in test_updatedocs_sweeps.py (updatedocs.sweeps).


# ---------------------------------------------------------------------------
# (m) regex-canary — a parse-shape drift on the sole CONTRADICTION-detection
# mechanism must surface as UNAVAILABLE, never silently default to CLEAN.
# ---------------------------------------------------------------------------


def test_plugin_wiki_unavailable_when_validated_count_does_not_parse(tmp_path: Path) -> None:
    cli = tmp_path / "sync-plugin-wiki"
    _write_fake_cli(cli, 0, stdout="all good, nothing to report\n")
    result = udg._gate_plugin_wiki(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert result.verdict != udg.GateVerdict.CLEAN


def test_skill_anchor_links_unavailable_when_unresolved_word_present_but_uncounted(tmp_path: Path) -> None:
    cli = tmp_path / "verify-skill-anchor-links"
    _write_fake_cli(cli, 0, stdout="clean, some unresolved somewhere\n")
    result = udg._gate_skill_anchor_links(tmp_path, tmp_path, {"cli": str(cli)})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert result.verdict != udg.GateVerdict.CLEAN


# ---------------------------------------------------------------------------
# (n) Windows extensionless-CLI exec resolution — `_windows_exec_argv`
# precedence (P1: CreateProcess does not honour a shebang; the fix mirrors
# the .cmd/.ps1/.py launcher-shim shape gen-launcher-shim.py already
# generates for every bin/ entrypoint). Monkeypatches `udg.sys.platform` so
# the branch is exercised deterministically regardless of the host OS this
# suite happens to run on.
# ---------------------------------------------------------------------------


def test_windows_exec_argv_cmd_sibling_wins_over_bare_extensionless_file(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    _write_fake_cli(cli, 0)  # bare file with a python shebang — must lose to .cmd
    cmd_sibling = tmp_path / "verify-something.cmd"
    cmd_sibling.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
    argv = udg._windows_exec_argv(cli, ["--flag"])
    assert argv == [str(cmd_sibling), "--flag"]


def test_windows_exec_argv_ps1_sibling_used_when_no_cmd_sibling(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    ps1_sibling = tmp_path / "verify-something.ps1"
    ps1_sibling.write_text("exit 0\n", encoding="utf-8")
    argv = udg._windows_exec_argv(cli, ["x"])
    if argv is None:
        pytest.skip("no powershell/pwsh on PATH to resolve the .ps1 sibling")
    assert argv[-2:] == [str(ps1_sibling), "x"]


def test_windows_exec_argv_py_sibling_used_when_no_cmd_or_ps1(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    py_sibling = tmp_path / "verify-something.py"
    py_sibling.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    argv = udg._windows_exec_argv(cli, [])
    assert argv == [sys.executable, str(py_sibling)]


def test_windows_exec_argv_python_shebang_falls_back_to_sys_executable(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    _write_fake_cli(cli, 0)  # no .cmd/.ps1/.py sibling — only the shebang read remains
    argv = udg._windows_exec_argv(cli, [])
    assert argv == [sys.executable, str(cli)]


def test_windows_exec_argv_non_python_shebang_stays_unavailable(tmp_path: Path) -> None:
    cli = tmp_path / "verify-something"
    cli.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    argv = udg._windows_exec_argv(cli, [])
    assert argv is None


def test_run_non_python_shebang_extensionless_cli_is_unavailable_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(udg.sys, "platform", "win32")
    cli = tmp_path / "verify-something"
    cli.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    proc = udg._run(cli, [])
    assert proc is None


def test_run_posix_argv_unchanged_by_the_windows_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """POSIX behaviour must stay byte-identical: the extensionless CLI is
    still handed to subprocess.run() directly, with no launcher-shim
    resolution in between — regardless of which OS actually runs this test."""
    monkeypatch.setattr(udg.sys, "platform", "linux")
    cli = tmp_path / "verify-something"
    _write_fake_cli(cli, 0, stdout="posix-direct")
    captured: dict[str, list[str]] = {}
    orig_subprocess_run = udg.subprocess.run

    def _spy(argv, **kwargs):
        captured["argv"] = argv
        if sys.platform != "win32":
            return orig_subprocess_run(argv, **kwargs)
        # The real host is Windows and cannot direct-exec a shebang file —
        # fabricate a result so this asserts argv shape only, not execution.
        import subprocess as _subprocess

        return _subprocess.CompletedProcess(argv, 0, "posix-direct", "")

    monkeypatch.setattr(udg.subprocess, "run", _spy)
    udg._run(cli, ["--x"])
    assert captured["argv"] == [str(cli), "--x"]


# ---------------------------------------------------------------------------
# (j) The four bucket-2 doc-index / prune gates
#
# One UNAVAILABLE test per gate, each asserting explicitly that the verdict is
# not CLEAN. The 2026-09-02 boundary audit found "engine unreachable"
# indistinguishable from "found nothing" at nine of ten fallback sites in the
# ceremony this file serves; these four are where a tenth would be added, so
# the distinction is pinned per gate rather than once for the group.
# ---------------------------------------------------------------------------

_BUCKET2_GATES = (
    "docs-readme-index-drift",
    "directory-md-staleness",
    "plans-prune-candidates",
    "archive-memo-prune-candidates",
)


@pytest.mark.parametrize("gate_id", _BUCKET2_GATES)
def test_bucket2_gate_is_unavailable_not_clean_when_target_absent(gate_id, tmp_path: Path) -> None:
    """An absent corpus is UNAVAILABLE, never CLEAN.

    tmp_path is an empty directory: every one of these gates' targets is
    missing. A gate that reported CLEAN here would be telling the ceremony
    "nothing to do" about a corpus it never looked at.
    """
    result = udg._GATES[gate_id](tmp_path, tmp_path, {})
    assert result.verdict is udg.GateVerdict.UNAVAILABLE
    assert result.verdict is not udg.GateVerdict.CLEAN
    assert result.severity is None
    assert "missing_path" in result.detail


@pytest.mark.parametrize("gate_id", _BUCKET2_GATES)
def test_bucket2_gate_is_registered(gate_id) -> None:
    assert gate_id in udg._GATES


# ---------------------------------------------------------------------------
# directory-md-staleness takes its index path from the repo, not from agent-klabauter.
#
# The gate hardcoded `coordinator_core/DIRECTORY.md`, so it read UNAVAILABLE
# forever on every consumer of this ceremony except agent-klabauter — including
# coordinator-content-repo, whose index is `./DIRECTORY.md`. Reported by coordinator-content-repo-3f,
# state/bug-backlog/2026-09-02-directory-md-staleness-hardcodes-agent_klabauters-index-path.yaml.
# ---------------------------------------------------------------------------

_INDEX_BODY = "# DIRECTORY\n\nLast refreshed: 2026-09-02\n"


def _run_directory_md_gate(root, overrides=None):
    return udg._GATES["directory-md-staleness"](root, root, overrides or {})


def test_directory_md_gate_finds_a_root_level_index(tmp_path: Path) -> None:
    """coordinator-content-repo's shape: the index is `./DIRECTORY.md`."""
    (tmp_path / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    result = _run_directory_md_gate(tmp_path)

    assert result.verdict is not udg.GateVerdict.UNAVAILABLE
    assert result.detail["directory_md"] == "DIRECTORY.md"


def test_directory_md_gate_finds_a_package_level_index(tmp_path: Path) -> None:
    """agent-klabauter's shape: the index is under a top-level package dir."""
    pkg = tmp_path / "coordinator_core"
    pkg.mkdir()
    (pkg / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    result = _run_directory_md_gate(tmp_path)

    assert result.verdict is not udg.GateVerdict.UNAVAILABLE
    assert result.detail["directory_md"] == "coordinator_core/DIRECTORY.md"


def test_directory_md_gate_prefers_the_root_index_over_a_package_one(tmp_path: Path) -> None:
    (tmp_path / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")
    pkg = tmp_path / "coordinator_core"
    pkg.mkdir()
    (pkg / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    assert _run_directory_md_gate(tmp_path).detail["directory_md"] == "DIRECTORY.md"


def test_directory_md_gate_honours_an_explicit_override(tmp_path: Path) -> None:
    (tmp_path / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")
    nested = tmp_path / "engine"
    nested.mkdir()
    (nested / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    result = _run_directory_md_gate(tmp_path, {"directory_md": "engine/DIRECTORY.md"})

    assert result.detail["directory_md"] == "engine/DIRECTORY.md"


def test_directory_md_gate_with_date_but_no_count_is_a_hinted_finding_not_clean(tmp_path: Path) -> None:
    (tmp_path / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    result = _run_directory_md_gate(tmp_path)

    assert result.verdict is udg.GateVerdict.FINDING
    assert "no count assertion found" in result.summary
    assert result.detail["format_hint"]


def test_directory_md_gate_without_date_carries_the_date_hint(tmp_path: Path) -> None:
    (tmp_path / "DIRECTORY.md").write_text("# DIRECTORY\n\n1 `*.py` files\n", encoding="utf-8")

    result = _run_directory_md_gate(tmp_path)

    assert result.verdict is udg.GateVerdict.FINDING
    assert result.detail["date_format_hint"] == udg.DATE_FORMAT_HINT


def test_directory_md_gate_bold_date_and_mismatched_count_is_a_finding(tmp_path: Path) -> None:
    for i in range(3):
        (tmp_path / f"m{i}.py").write_text("", encoding="utf-8")
    (tmp_path / "DIRECTORY.md").write_text(
        "**Last refreshed:** 2026-10-12\n\n1,402 `*.py` files in lib\n", encoding="utf-8"
    )

    result = _run_directory_md_gate(tmp_path)

    assert result.verdict is udg.GateVerdict.FINDING
    assert result.detail["mismatched_counts"][0]["asserted"] == 1402
    assert result.detail["mismatched_counts"][0]["actual"] == 3
    assert "no readable" not in result.summary


def test_directory_md_gate_matching_count_with_date_is_clean(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "DIRECTORY.md").write_text(
        "Last updated: 2026-10-12\n1 `*.py` files\n", encoding="utf-8"
    )

    assert _run_directory_md_gate(tmp_path).verdict is udg.GateVerdict.CLEAN


def test_directory_md_discovery_does_not_recurse(tmp_path: Path) -> None:
    """Two levels down is not discovery — it is a walk this gate must not do."""
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "DIRECTORY.md").write_text(_INDEX_BODY, encoding="utf-8")

    assert udg._discover_directory_md(tmp_path) is None


def test_bucket2_gates_are_informational_never_blocking(tmp_path: Path) -> None:
    """None of the four may halt /update-docs.

    Doc-index drift is not a reason to stop the ceremony. This is the concrete
    guard against repeating Phase 11h2's unconditional halt, whose blocking
    severity was attached to the phase rather than to the finding.
    """
    docs = tmp_path / "docs"
    (docs / "plans").mkdir(parents=True)
    (docs / "README.md").write_text("# Index\n\n## Plans\n", encoding="utf-8")
    (tmp_path / "cross-repo" / "archive").mkdir(parents=True)
    (tmp_path / "coordinator_core").mkdir()
    (tmp_path / "coordinator_core" / "DIRECTORY.md").write_text("# map\n", encoding="utf-8")
    (docs / "plans" / "p.md").write_text("---\nstatus: implemented\n---\n", encoding="utf-8")

    results = [udg._GATES[g](tmp_path, tmp_path, {}) for g in _BUCKET2_GATES]
    for result in results:
        assert result.severity is not udg.Severity.BLOCKING

    rolled = udg.rollup(results)
    assert rolled["halt"] is False
    assert rolled["blocking"] == []


def test_bucket2_gate_ids_do_not_bypass_the_unknown_id_guard() -> None:
    """Adding four gates must not weaken the no-silent-skip contract."""
    with pytest.raises(ValueError):
        udg._updatedocs_gates({"gates": ["docs-readme-index-drift", "not-a-real-gate"]})


def test_memo_prune_gate_survives_an_actual_prune_candidate(tmp_path: Path) -> None:
    """Regression: the gate raised AttributeError the moment a memo qualified.

    It iterated `c.path` over MemoPruneResult's `list[str]`, copied from the
    plan gate above it whose lists hold candidate objects. Eighty-seven tests
    and a correctness review missed it because no test ever drove a PRUNABLE
    memo through the gate — the live corpus yields zero, so every run took the
    empty path.
    """
    import os
    import time

    archive = tmp_path / "cross-repo" / "archive"
    archive.mkdir(parents=True)
    memo = archive / "old.md"
    memo.write_text("---\nstatus: actioned\n---\n", encoding="utf-8")
    old = time.time() - 200 * 86400
    os.utime(memo, (old, old))

    result = udg._GATES["archive-memo-prune-candidates"](tmp_path, tmp_path, {})

    assert result.verdict is udg.GateVerdict.FINDING
    assert result.detail["prunable"] == ["cross-repo/archive/old.md"]


def test_gates_resolve_corpora_under_the_worktree_not_the_git_dir(tmp_path: Path) -> None:
    """A corpus must never be joined onto the injected common dir.

    Regression for the defect coordinator-content-repo found on 2026-09-02: `updatedocs.gates`
    is keyed "common_dir", so the injected `repo_root` is `<worktree>/.git`.
    Every corpus join landed under `.git`, the walks counted zero, and
    `distill-threshold` reported CLEAN over a populated tree.

    This asserts on a corpus that EXISTS in the worktree. The per-gate
    UNAVAILABLE tests cannot catch this: they assert on an absent path, and the
    failure mode here is a path that resolves somewhere real and wrong.
    """
    worktree = tmp_path / "repo"
    (worktree / ".git").mkdir(parents=True)
    _empty_log(worktree)
    _implemented_plans(worktree, 3)

    # Dispatch injects the COMMON DIR, exactly as the live engine does.
    out = udg._updatedocs_gates({"gates": ["distill-threshold"]}, repo_root=worktree / ".git")
    gate = out["gates"][0]

    assert gate["detail"]["total"] == 3, (
        f"gate counted {gate['detail']['total']} of 3 plans (the daily log is triage-only) — corpus resolved off the worktree"
    )
    assert gate["verdict"] != "clean" or gate["detail"]["total"] > 0


# ---------------------------------------------------------------------------
# (l) CLI resolution is platform-aware
#
# The deployed coordinator settings tree publishes each bin/ entrypoint as a
# native forwarder (`verify-skill-anchor-links.exe`) while this module names
# them the way the authoring repo writes them (extensionless, or `.py`). An
# exact-name resolver reported "CLI not found" for four gates whose binaries
# were present, which reads UNAVAILABLE — the verdict reserved for "could not
# look" — from a box where the gate could have run. These pin resolution
# against a platform-blind resolver, in both directions: Windows must find the
# PATHEXT form, POSIX must never invent one.
# ---------------------------------------------------------------------------


def test_resolve_cli_finds_the_pathext_executable_when_the_bare_name_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(udg.sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    forwarder = tmp_path / "verify-skill-anchor-links.exe"
    forwarder.write_bytes(b"MZ")
    assert udg._resolve_cli(tmp_path, "verify-skill-anchor-links") == forwarder


def test_resolve_cli_prefers_the_executable_over_a_co_located_extensionless_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows an extensionless file cannot be exec'd at all.

    A settings tree that carries both forms for one entrypoint must resolve to
    the forwarder — resolving to the script would spawn nothing and report
    UNAVAILABLE with the executable sitting beside it.
    """
    monkeypatch.setattr(udg.sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    (tmp_path / "sync-plugin-wiki").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    forwarder = tmp_path / "sync-plugin-wiki.exe"
    forwarder.write_bytes(b"MZ")
    assert udg._resolve_cli(tmp_path, "sync-plugin-wiki") == forwarder


def test_resolve_cli_maps_a_py_name_onto_the_forwarder_that_replaced_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(udg.sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    forwarder = tmp_path / "check-rag-state.exe"
    forwarder.write_bytes(b"MZ")
    assert udg._resolve_cli(tmp_path, "check-rag-state.py") == forwarder


def test_resolve_cli_never_invents_a_windows_extension_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`.exe` beside a POSIX CLI is not that CLI."""
    monkeypatch.setattr(udg.sys, "platform", "linux")
    (tmp_path / "sync-plugin-wiki.exe").write_bytes(b"MZ")
    assert udg._resolve_cli(tmp_path, "sync-plugin-wiki") == tmp_path / "sync-plugin-wiki"


def test_resolve_cli_keeps_the_name_as_written_when_it_exists_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(udg.sys, "platform", "linux")
    cli = tmp_path / "sync-plugin-wiki"
    cli.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    assert udg._resolve_cli(tmp_path, "sync-plugin-wiki") == cli


def test_resolve_cli_returns_the_canonical_path_when_nothing_resolves(tmp_path: Path) -> None:
    """UNAVAILABLE must still name the path the gate looked for."""
    assert udg._resolve_cli(tmp_path, "sync-plugin-wiki") == tmp_path / "sync-plugin-wiki"


def test_windows_exec_argv_execs_a_pathext_binary_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    forwarder = tmp_path / "reap-stale-subagent-sidecars.exe"
    forwarder.write_bytes(b"MZ")
    assert udg._windows_exec_argv(forwarder, ["--repo-root", "x"]) == [str(forwarder), "--repo-root", "x"]


# ---------------------------------------------------------------------------
# In-process default route: check-rag-state spawns nothing.
# ---------------------------------------------------------------------------


def _no_spawn(*args, **kwargs):
    raise AssertionError(f"default route must not spawn: {args}")


def test_repomap_gate_default_route_reads_check_rag_state_in_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import check_rag_state

    monkeypatch.setattr(udg, "_run", _no_spawn)
    monkeypatch.setattr(udg, "_run_reporting", _no_spawn)
    monkeypatch.setattr(check_rag_state, "main", lambda argv: (print("fresh"), 0)[1])
    result = udg._gate_repomap(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.CLEAN
    assert "RAG present + fresh" in result.summary


def test_repomap_gate_default_route_nonzero_check_rag_state_reads_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import check_rag_state

    monkeypatch.setattr(check_rag_state, "main", lambda argv: (print("fresh"), 1)[1])
    result = udg._gate_repomap(tmp_path, tmp_path, {"generate_repomap_cli": str(tmp_path / "absent.py")})
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert "generate-repomap.py unresolvable" in result.summary


# ---------------------------------------------------------------------------
# repomap-gate names why the generator produced no result.
# ---------------------------------------------------------------------------


def _repomap_gate(tmp_path, script):
    cli = tmp_path / "generate-repomap.py"
    cli.write_text(script, encoding="utf-8")
    return udg._gate_repomap(tmp_path, tmp_path, {"rag_state": "absent", "generate_repomap_cli": str(cli)})


@pytest.fixture(autouse=True)
def _reap_repomap_handles():
    udg._REPOMAP_HANDLES.clear()
    yield
    for proc in udg._REPOMAP_HANDLES.values():
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    udg._REPOMAP_HANDLES.clear()


def test_repomap_gate_slow_regeneration_returns_without_waiting(tmp_path: Path) -> None:
    import time

    start = time.perf_counter()
    result = _repomap_gate(tmp_path, "import time\ntime.sleep(5)\n")
    elapsed = time.perf_counter() - start
    assert elapsed < 0.5
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.severity == udg.Severity.INFORMATIONAL
    assert "timed out" not in result.summary
    assert "background" in result.summary
    assert result.detail == {"background_regeneration": True}


def test_repomap_gate_second_call_while_running_spawns_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[list[str]] = []
    real_popen = udg.subprocess.Popen

    def _counting(argv, *args, **kwargs):
        spawned.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(udg.subprocess, "Popen", _counting)
    first = _repomap_gate(tmp_path, "import time\ntime.sleep(5)\n")
    cli = tmp_path / "generate-repomap.py"
    second = udg._gate_repomap(tmp_path, tmp_path, {"rag_state": "absent", "generate_repomap_cli": str(cli)})
    assert len(spawned) == 1
    assert "started in background" in first.summary
    assert "already running" in second.summary
    assert second.verdict == udg.GateVerdict.FINDING


def test_repomap_gate_respawns_after_the_prior_run_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[list[str]] = []
    real_popen = udg.subprocess.Popen

    def _counting(argv, *args, **kwargs):
        spawned.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(udg.subprocess, "Popen", _counting)
    _repomap_gate(tmp_path, "pass\n")
    udg._REPOMAP_HANDLES[str(tmp_path.resolve())].wait(timeout=30)
    cli = tmp_path / "generate-repomap.py"
    second = udg._gate_repomap(tmp_path, tmp_path, {"rag_state": "absent", "generate_repomap_cli": str(cli)})
    assert len(spawned) == 2
    assert "started in background" in second.summary


def test_repomap_gate_spawn_oserror_names_spawn_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(udg.subprocess, "Popen", _boom)
    result = _repomap_gate(tmp_path, "print('x')\n")
    assert result.verdict == udg.GateVerdict.UNAVAILABLE
    assert "spawn error: exec format error" in result.summary
    assert "timed out" not in result.summary


def test_repomap_gate_nonzero_exit_is_not_observed_by_the_gate(tmp_path: Path) -> None:
    result = _repomap_gate(tmp_path, "import sys\nsys.exit(3)\n")
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.detail == {"background_regeneration": True}
    assert "failed" not in result.summary


def test_updatedocs_gates_absent_explicit_root_raises_target_missing(tmp_path: Path) -> None:
    absent = tmp_path / "absent-target"
    with pytest.raises(udg.UpdatedocsTargetMissing) as info:
        udg._updatedocs_gates({"repo_root": str(absent), "gates": ["fresh-scaffold-probe"]})
    assert info.value.missing_path == absent


def test_updatedocs_gates_existing_explicit_root_still_runs_gates(tmp_path: Path) -> None:
    reply = udg._updatedocs_gates({"repo_root": str(tmp_path), "gates": ["fresh-scaffold-probe"]})
    assert [g["gate_id"] for g in reply["gates"]] == ["fresh-scaffold-probe"]


def test_updatedocs_gates_injected_root_with_no_docs_stays_a_gates_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(udg, "main_worktree_root", lambda p: p)
    reply = udg._updatedocs_gates({"gates": ["fresh-scaffold-probe"]}, repo_root=tmp_path)
    assert len(reply["gates"]) == 1


def test_run_reporting_distinguishes_timeout_from_spawn_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "hangs.py"
    cli.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    proc, why = udg._run_reporting(cli, [], timeout=0.05)
    assert proc is None and why.startswith("timed out after")
    monkeypatch.setattr(udg.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    proc, why = udg._run_reporting(cli, [])
    assert proc is None and why == "spawn error: nope"


# ---------------------------------------------------------------------------
# Bounded default reply; plan sidecars are not plans.
# ---------------------------------------------------------------------------


def _big_decisions_repo(tmp_path, n: int = 400):
    docs = tmp_path / "docs"
    (docs / "decisions").mkdir(parents=True)
    for i in range(n):
        (docs / "decisions" / f"DR-{i:04d}-{'x' * 40}.md").write_text(f"# D{i}\n", encoding="utf-8")
    (docs / "README.md").write_text("## Decisions\n\nTBD.\n", encoding="utf-8")
    return tmp_path


def test_default_reply_is_a_bounded_summary_with_counts(tmp_path: Path) -> None:
    root = _big_decisions_repo(tmp_path)
    params = {"repo_root": str(root), "gates": ["docs-readme-index-drift"]}
    full = udg._updatedocs_gates({**params, "full_detail": True})
    reply = udg._updatedocs_gates(params)
    assert len(json.dumps(full)) > udg._REPLY_BYTE_CAP
    assert len(json.dumps(reply)) <= udg._REPLY_BYTE_CAP
    assert reply["bounded"] is True and full["bounded"] is False
    gate = reply["gates"][0]
    assert gate["verdict"] == "finding"
    section = gate["detail"]["sections"][0]
    assert section["missing_count"] == 400
    assert len(section["missing"]) == udg._DETAIL_SAMPLE_CAP
    assert len(full["gates"][0]["detail"]["sections"][0]["missing"]) == 400
    assert reply["rollup"] == full["rollup"]


def test_reply_over_the_cap_elides_the_largest_detail_not_the_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _big_decisions_repo(tmp_path)
    monkeypatch.setattr(udg, "_REPLY_BYTE_CAP", 1500)
    reply = udg._updatedocs_gates({"repo_root": str(root), "gates": ["docs-readme-index-drift"]})
    gate = reply["gates"][0]
    assert gate["detail"] == {"elided": True}
    assert gate["verdict"] == "finding" and gate["summary"]


def test_a_cut_summary_is_marked_and_a_short_one_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    long_text, short_text = "x" * 900, "short"
    results = [
        udg.GateResult("a-gate", udg.GateVerdict.CLEAN, long_text),
        udg.GateResult("b-gate", udg.GateVerdict.CLEAN, short_text),
    ]
    a, b = udg._bounded_reply(results)["gates"]
    assert a["summary_truncated"] is True
    assert len(a["summary"]) == udg._SUMMARY_CHARS_CAP and a["summary"].endswith("\u2026")
    assert b["summary"] == short_text and "summary_truncated" not in b


def test_short_detail_lists_pass_through_unbounded(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    (docs / "decisions").mkdir(parents=True)
    for i in range(3):
        (docs / "decisions" / f"d{i}.md").write_text("# D\n", encoding="utf-8")
    (docs / "README.md").write_text("## Decisions\n\nTBD.\n", encoding="utf-8")
    reply = udg._updatedocs_gates({"repo_root": str(tmp_path), "gates": ["docs-readme-index-drift"]})
    section = reply["gates"][0]["detail"]["sections"][0]
    assert section["missing"] == ["d0.md", "d1.md", "d2.md"]
    assert "missing_count" not in section


def test_plans_prune_gate_never_lints_a_plan_sidecar_as_a_plan(tmp_path: Path) -> None:
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "2026-01-01-a.md").write_text("---\nstatus: executing\n---\n# A\n", encoding="utf-8")
    (plans / "2026-01-01-a.premise-check.md").write_text("no frontmatter\n", encoding="utf-8")
    result = udg._gate_plans_prune_candidates(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.CLEAN
    assert result.detail["indeterminate"] == []
    assert result.detail["retained_count"] == 1


def test_plans_prune_gate_still_reports_a_real_plan_without_status(tmp_path: Path) -> None:
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "2026-01-01-b.md").write_text("no frontmatter\n", encoding="utf-8")
    result = udg._gate_plans_prune_candidates(tmp_path, tmp_path, {})
    assert result.verdict == udg.GateVerdict.FINDING
    assert result.detail["indeterminate"] == ["docs/plans/2026-01-01-b.md"]


def _handoff(path: Path, **fm) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{k}: {v}\n" for k, v in fm.items())
    path.write_text(f"---\n{body}---\nbody\n")


def test_blocked_by_batch_answers_every_candidate_in_one_reply(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    _handoff(tmp_path / "archive/handoffs/a.md", stub_id="stub-a", kind="session-handoff", status="consumed")
    _handoff(tmp_path / "archive/handoffs/b.md", stub_id="stub-b", kind="session-handoff", status="consumed")
    _handoff(
        tmp_path / "state/handoffs/live.md",
        stub_id="stub-live", kind="session-handoff", status="open", deployment_state="ready",
        blocked_by="[stub-a]",
    )
    reply = _run(
        udg._updatedocs_gates(
            {
                "repo_root": str(tmp_path),
                "gates": ["fresh-scaffold-probe"],
                "blocked_by": ["archive/handoffs/a.md", "archive/handoffs/b.md"],
            },
            repo_root=None,
        )
    )
    states = {k: v["state"] for k, v in reply["blocked_by"].items()}
    assert states["archive/handoffs/a.md"] == "dependents"
    assert states["archive/handoffs/b.md"] == "none"


def test_blocked_by_absent_leaves_reply_unchanged(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("x")
    reply = _run(
        udg._updatedocs_gates(
            {"repo_root": str(tmp_path), "gates": ["fresh-scaffold-probe"]}, repo_root=None
        )
    )
    assert "blocked_by" not in reply
