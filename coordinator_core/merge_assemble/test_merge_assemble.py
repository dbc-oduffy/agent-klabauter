from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.merge_assemble import (
    GATE_DIRECTIVE_IDS,
    _assert_resolves_depends_on_invariant,
    _resolve_release_notes_text,
    _resolve_ship_verdict_text,
    build_directives,
    build_gate_verdicts_scaffold,
    build_judgment_points,
    portability_sweep_entrypoint,
)
from coordinator_core.merge_assemble.apply import _fill_gate_verdicts


def test_d5_dispatches_without_a_supplied_portability_disposition() -> None:
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    d5 = next(d for d in directives if d["id"] == "d5")
    assert d5["depends_on"] is None


def test_portability_disposition_evidence_names_real_result_not_absence() -> None:
    points_without_result = build_judgment_points()
    without = next(p for p in points_without_result if p["id"] == "portability_disposition")
    assert "has not run yet" not in without["evidence"]

    points_with_result = build_judgment_points(
        portability_sweep_result="no non-portable path literals found"
    )
    with_result = next(
        p for p in points_with_result if p["id"] == "portability_disposition"
    )
    assert "no non-portable path literals found" in with_result["evidence"]

    proceed = next(d for d in with_result["dispositions"] if d["value"] == "proceed")
    assert "d5" not in proceed["resolves"]


def test_resolves_depends_on_invariant_passes_for_current_shape() -> None:
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    judgment_points = build_judgment_points()
    _assert_resolves_depends_on_invariant(directives, judgment_points)


def test_resolves_depends_on_invariant_catches_dangling_edge() -> None:
    directives = [
        {"id": "dX", "depends_on": None},
    ]
    judgment_points = [
        {
            "id": "some_point",
            "dispositions": [{"value": "proceed", "resolves": ["dX"]}],
        }
    ]
    with pytest.raises(RuntimeError):
        _assert_resolves_depends_on_invariant(directives, judgment_points)


def test_active_branch_guard_absent_from_scaffold_and_has_no_directive() -> None:
    scaffold = build_gate_verdicts_scaffold()
    assert "active_branch_guard" not in scaffold

    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    directive_ids = {d["id"] for d in directives}
    assert "active_branch_guard" not in directive_ids


def test_fill_gate_verdicts_populates_gates_key_from_a_run() -> None:
    report = {
        "landed": ["d0", "d1", "d2", "d4", "d5", "d6"],
        "results": [
            {"id": "d5", "already_satisfied": False, "detail": {"cli": "portability-sweep"}},
            {"id": "d6", "already_satisfied": False, "detail": {"cli": "check-no-illegal-paths"}},
        ],
    }
    gates = _fill_gate_verdicts(report)
    assert set(GATE_DIRECTIVE_IDS) <= set(gates)
    assert gates["portability_sweep"] == "passed"
    assert gates["check_no_illegal_paths"] == "passed"


def test_fill_gate_verdicts_marks_failed_directive_failed_and_rest_pending() -> None:
    report = {
        "error": "portability-sweep: exited 1: some failure",
        "failed_directive": "d5",
        "landed": ["d0", "d1", "d2", "d4"],
        "results": [],
    }
    gates = _fill_gate_verdicts(report)
    assert gates["portability_sweep"] == "failed"
    assert gates["check_no_illegal_paths"] == "pending"


def test_d4_pr_body_args_carry_ship_verdict_and_release_notes() -> None:
    directives = build_directives(
        Path("."),
        tag_prefix="v",
        proposed_tag="v1.2.3",
        ship_verdict_text="Ship — everything is green.",
        release_notes_text="Release v1.2.3: fixes A, B, C.",
    )
    d4 = next(d for d in directives if d["id"] == "d4")
    args = d4["args"]
    assert "--ship-verdict" in args
    assert args[args.index("--ship-verdict") + 1] == "Ship — everything is green."
    assert "--release-notes" in args
    assert args[args.index("--release-notes") + 1] == "Release v1.2.3: fixes A, B, C."


def test_d4_depends_on_version_bump_final() -> None:
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    d4 = next(d for d in directives if d["id"] == "d4")
    assert {"ship_verdict", "version_bump_final"} <= set(d4["depends_on"])


def test_version_bump_final_dispositions_resolve_d4() -> None:
    point = next(p for p in build_judgment_points() if p["id"] == "version_bump_final")
    by_value = {d["value"]: d["resolves"] for d in point["dispositions"]}
    assert set(by_value["confirmed"]) == {"d2", "d4"}
    assert set(by_value["override"]) == {"d2", "d4"}
    assert list(by_value["decline"]) == ["d4"]


def test_d4_pr_body_args_default_when_no_text_supplied() -> None:
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    d4 = next(d for d in directives if d["id"] == "d4")
    args = d4["args"]
    ship_verdict = args[args.index("--ship-verdict") + 1]
    release_notes = args[args.index("--release-notes") + 1]
    assert ship_verdict and isinstance(ship_verdict, str)
    assert release_notes and isinstance(release_notes, str)


def test_resolve_ship_verdict_text_reads_decisions_override() -> None:
    default = _resolve_ship_verdict_text({})
    overridden = _resolve_ship_verdict_text(
        {"ship_verdict": {"disposition": "ship", "value": "custom rationale"}}
    )
    assert overridden == "custom rationale"
    assert overridden != default


def test_resolve_release_notes_text_reads_decisions_override() -> None:
    default = _resolve_release_notes_text({}, cut_tag="v1.2.3")
    overridden = _resolve_release_notes_text(
        {"release_notes": "notes text"}, cut_tag="v1.2.3"
    )
    assert overridden == "notes text"
    assert default == "Release v1.2.3."


def test_d5_absent_producer_marks_directive_already_satisfied_with_reason() -> None:
    assert not portability_sweep_entrypoint().is_file()
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    d5 = next(d for d in directives if d["id"] == "d5")
    assert d5["already_satisfied"] is True
    assert "skipped_reason" in d5
    assert "portability-sweep" in d5["skipped_reason"]


def test_fill_gate_verdicts_reports_unavailable_for_missing_producer() -> None:
    directives = build_directives(Path("."), tag_prefix="v", proposed_tag="v1.2.3")
    report = {
        "landed": ["d0", "d1", "d2", "d4", "d5", "d6"],
        "results": [
            {"id": "d5", "already_satisfied": True, "detail": None},
            {"id": "d6", "already_satisfied": False, "detail": {"cli": "check-no-illegal-paths"}},
        ],
    }
    gates = _fill_gate_verdicts(report, directives)
    assert gates["portability_sweep"] == "unavailable"
    assert gates["check_no_illegal_paths"] == "passed"
    assert gates["portability_sweep"] not in ("passed", "failed", "pending")


def test_failed_halt_on_fail_gate_is_never_already_satisfied(tmp_path: Path) -> None:
    from coordinator_core.contract import apply_base
    from coordinator_core.merge_assemble.apply import _apply_force_bypass

    def _failing_gate(args, repo_root):
        raise RuntimeError("node-ceremony-gate: exited 1: Could not find run.js")

    directives = [{"id": "d0", "cli": "node-ceremony-gate", "args": [], "depends_on": None,
                   "already_satisfied": False}]
    table = {"node-ceremony-gate": _failing_gate}
    code, report = apply_base.execute_directives(
        _apply_force_bypass(directives, False), [], tmp_path, table, decisions={}
    )
    assert code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
    assert report["failed_directive"] == "d0"
    assert not any(r.get("already_satisfied") for r in report["results"])

    code, report = apply_base.execute_directives(
        _apply_force_bypass(directives, True), [], tmp_path, table, decisions={}
    )
    assert not any(r.get("already_satisfied") for r in report["results"])
    assert report["advisory_failures"][0]["directive_id"] == "d0"


def test_absent_runner_is_skipped_not_already_satisfied(tmp_path: Path, monkeypatch, capsys) -> None:
    from coordinator_core.merge_assemble.apply import _dispatch_node_ceremony_gate
    from coordinator_core.subagent_sandbox import provision_report

    plugin = tmp_path / "plugin"
    plugin.mkdir()
    monkeypatch.setattr(provision_report, "resolve_plugin_root", lambda: str(plugin))
    d0 = next(d for d in build_directives(tmp_path, tag_prefix="v", proposed_tag="v1.0.0") if d["id"] == "d0")
    assert d0["already_satisfied"] is False
    detail = _dispatch_node_ceremony_gate([], tmp_path)
    assert detail["skipped"] == "runner_absent"
    assert detail["loud"] is True
    assert detail["path"] == str(plugin / "tests" / "plugin-ecosystem" / "run.js")
    assert "runner_absent" in capsys.readouterr().err


def test_d0_resolves_the_runner_under_the_plugin_root_not_the_merging_repo(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from coordinator_core.merge_assemble import apply as apply_mod
    from coordinator_core.subagent_sandbox import provision_report

    plugin = tmp_path / "plugin"
    runner = plugin / "tests" / "plugin-ecosystem" / "run.js"
    runner.parent.mkdir(parents=True)
    runner.write_text("// stub", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(provision_report, "resolve_plugin_root", lambda: str(plugin))
    seen = {}

    def _fake_run(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw["cwd"]
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(apply_mod.subprocess, "run", _fake_run)
    detail = apply_mod._dispatch_node_ceremony_gate([], repo)
    assert seen["cmd"] == ["node", "--test", str(runner)]
    assert seen["cwd"] == str(repo)
    assert "skipped" not in detail


def _run_d0_capturing_env(tmp_path: Path, monkeypatch) -> dict:
    from types import SimpleNamespace

    from coordinator_core.merge_assemble import apply as apply_mod
    from coordinator_core.subagent_sandbox import provision_report

    plugin = tmp_path / "plugin"
    runner = plugin / "tests" / "plugin-ecosystem" / "run.js"
    runner.parent.mkdir(parents=True)
    runner.write_text("// stub", encoding="utf-8")
    monkeypatch.setattr(provision_report, "resolve_plugin_root", lambda: str(plugin))
    seen: dict = {}

    def _fake_run(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(apply_mod.subprocess, "run", _fake_run)
    apply_mod._dispatch_node_ceremony_gate([], tmp_path)
    return seen["env"]


def test_d0_child_env_keeps_an_already_set_engine_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", "/exported/engine")
    monkeypatch.setenv("SOME_INHERITED_VAR", "kept")
    env = _run_d0_capturing_env(tmp_path, monkeypatch)
    assert env["COORDINATOR_ENGINE_ROOT"] == "/exported/engine"
    assert env["SOME_INHERITED_VAR"] == "kept"


def test_d0_child_env_defaults_to_the_running_engine_root(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.merge_assemble import apply as apply_mod

    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    env = _run_d0_capturing_env(tmp_path, monkeypatch)
    engine_root = Path(apply_mod.__file__).resolve().parents[2]
    assert Path(env["COORDINATOR_ENGINE_ROOT"]) == engine_root
    assert (engine_root / "coordinator" / "bin").is_dir()


def test_unresolvable_plugin_root_is_reported_loudly(tmp_path: Path, monkeypatch, capsys) -> None:
    from coordinator_core.merge_assemble.apply import _dispatch_node_ceremony_gate
    from coordinator_core.subagent_sandbox import provision_report

    monkeypatch.setattr(provision_report, "resolve_plugin_root", lambda: None)
    detail = _dispatch_node_ceremony_gate([], tmp_path)
    assert detail["skipped"] == "plugin_root_unresolved"
    assert detail["loud"] is True and "unresolvable" in detail["message"]
    assert "unresolvable" in capsys.readouterr().err
