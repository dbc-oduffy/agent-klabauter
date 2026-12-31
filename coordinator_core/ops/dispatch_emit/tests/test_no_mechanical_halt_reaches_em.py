"""Every halt kind is classified, and no mechanical kind can still reach the EM outside `remedy_or_halt`."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit.ask_contract import REGISTER_ROWS_UNCLAIMED_REFUSAL
from coordinator_core.ops.dispatch_emit.landing_targeted_tests import (
    REVERIFY_INDETERMINATE,
    REVIEW_REVERIFY_FAILED,
    REVIEW_REVERIFY_INDETERMINATE,
    LEG_TIMED_OUT,
    TARGETED_TESTS_FAILED,
    ZERO_FAIL_UNATTRIBUTED,
)

pytestmark = pytest.mark.complete

CORE = Path(__file__).resolve().parents[3]
DISPATCH_EMIT = CORE / "ops" / "dispatch_emit"
SCAN_ROOTS = (CORE / "ops", CORE / "bash_guards")
_NOT_A_KIND_SUFFIXES = ("_FIELD", "_FIELDS", "_TRAILER", "_UNCLOSED_REASON", "_RULE", "_PLACEHOLDER", "_ALTERNATIVE", "_KEY", "_TEXT")
REMEDY_CALL = "remedy_or_halt"

# Pseudo-kinds have no constant: a marker is a substring of the message a site emits for that condition.
PSEUDO_MESSAGE_MARKERS = {
    "arm-no-replan-leg": ("no re-plan leg",),
    "live-briefed-revise-refused": ("no row brief reads this revision",),
}


def _py_files(root: Path):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(CORE).as_posix()
        if "/tests/" in rel or p.name == "conftest.py" or p.name == "halt_remedy_class.py":
            continue
        yield p


def _module_str_constants(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    yield t.id, node.value.value


def _halt_constants() -> dict[str, str]:
    """Module-level HALT_* kind constants of dispatch_emit, name -> value. self_correction's HALT_* are
    stage labels and phases, not halt kinds."""
    found: dict[str, str] = {}
    for path in _py_files(DISPATCH_EMIT):
        if path.name == "self_correction.py" or "HALT_" not in path.read_text(encoding="utf-8"):
            continue
        for name, value in _module_str_constants(path):
            if name.startswith("HALT_") and not name.endswith(_NOT_A_KIND_SUFFIXES):
                found[f"{path.name}:{name}"] = value
    return found


def test_every_halt_constant_and_landing_refusal_code_is_classified() -> None:
    kinds = dict(_halt_constants())
    kinds.update({
        "REGISTER_ROWS_UNCLAIMED_REFUSAL": REGISTER_ROWS_UNCLAIMED_REFUSAL,
        "TARGETED_TESTS_FAILED": TARGETED_TESTS_FAILED,
        "REVIEW_REVERIFY_FAILED": REVIEW_REVERIFY_FAILED,
        "REVERIFY_INDETERMINATE": REVERIFY_INDETERMINATE,
        "REVIEW_REVERIFY_INDETERMINATE": REVIEW_REVERIFY_INDETERMINATE,
        "ZERO_FAIL_UNATTRIBUTED": ZERO_FAIL_UNATTRIBUTED,
        "LEG_TIMED_OUT": LEG_TIMED_OUT,
    })
    assert len(kinds) > 15, "enumeration found too few halt constants; the scan is broken"
    missing = {n: v for n, v in kinds.items() if v not in hrc.HALT_REMEDY}
    assert not missing, f"halt kinds missing from halt_remedy_class.HALT_REMEDY: {missing}"


def test_registry_shape_and_remedy_or_halt_bound() -> None:
    for kind, (cls, remedy) in hrc.HALT_REMEDY.items():
        assert cls in (hrc.DECISION, hrc.MECHANICAL), kind
        assert (remedy is not None) == (cls == hrc.MECHANICAL), kind
        assert hrc.is_mechanical(kind) == (cls == hrc.MECHANICAL)
    assert not hrc.is_mechanical("never-registered")

    calls: list[int] = []

    def flaky(n: int) -> str:
        calls.append(n)
        if n < 2:
            raise RuntimeError("not yet")
        return "done"

    assert hrc.remedy_or_halt("targeted-tests-failed", flaky, lambda f: "halted") == "halted"
    assert calls == [1]
    calls.clear()
    assert hrc.remedy_or_halt("targeted-tests-failed", flaky, lambda f: "halted", cleared=lambda f: True) == "done"
    assert calls == [1, 2]

    def always(n: int):
        raise RuntimeError(f"no {n}")

    halted = hrc.remedy_or_halt("targeted-tests-failed", always, lambda f: list(f))
    assert len(halted) == 1 and "attempt 1" in halted[0]
    witnessed = hrc.remedy_or_halt("targeted-tests-failed", always, lambda f: list(f), cleared=lambda f: len(f) < 7)
    assert len(witnessed) == 7 and "attempt 7" in witnessed[6]
    with pytest.raises(ValueError):
        hrc.remedy_or_halt("usage_limit", always, lambda f: f)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        f = node.func
        return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
    return None


def _is_emitting_site(node: ast.AST, parents: dict[ast.AST, ast.AST], message: bool = False) -> bool:
    """True when `node` sits in a raise/return value, outside a comparison, a dict, and remedy_or_halt.

    A `message` hit (a pseudo-kind's text) counts anywhere inside a function that is not a docstring.
    """
    cur, in_emit = node, message
    if message and isinstance(parents.get(node), ast.Expr):
        return False
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, ast.Compare) or (not message and isinstance(cur, (ast.Dict, ast.DictComp))):
            return False
        if _call_name(cur) == REMEDY_CALL:
            return False
        if isinstance(cur, (ast.Raise, ast.Return)):
            in_emit = True
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            break
    return in_emit


def _mechanical_kinds() -> dict[str, list[str]]:
    """Mechanical kind -> the literal values and constant names that denote it."""
    values = {k for k, (c, _) in hrc.HALT_REMEDY.items() if c == hrc.MECHANICAL}
    names: dict[str, set[str]] = {k: set() for k in values}
    for root in SCAN_ROOTS:
        for path in _py_files(root):
            text = path.read_text(encoding="utf-8")
            if not any(v in text for v in values):
                continue
            for name, value in _module_str_constants(path):
                if value in values:
                    names[value].add(name)
    return {k: sorted(v) for k, v in names.items()}


#: Sites a kind's name appears in without the EM ever being the remedy's owner. The first group are halt
#: records whose remedy IS the computed `next_action`/reason they carry (`HALT_REMEDY` names it); the second
#: are the same word used as an unrelated value (a git verdict, a landing plan's `refusal` key).
_REMEDY_CARRIED_IN_THE_RECORD = {
    ("arm-no-replan-leg", "ops/dispatch_emit/ledger_remaining_paths.py", "remaining_leg_plan"),
    ("live-briefed-revise-refused", "ops/dispatch_emit/requirements_ledger.py", "_handler"),
    ("halted-run", "ops/dispatch_emit/land_run.py", "_land_inner"),
    ("halted-run", "ops/dispatch_emit/terminal_commit.py", "_terminal_commit_inner"),
    ("dependents_unstarted", "ops/dispatch_emit/ask_contract.py", "dependents_unstarted_refire_next_action"),
    ("dependents_unstarted", "ops/dispatch_emit/emit.py", "_held_halt_record_js"),
    ("parked", "ops/dispatch_emit/ask_compose.py", "_blitz_stage_read_js"),
    ("parked", "ops/dispatch_emit/ask_contract.py", "parked_refire_next_action"),
    ("parked", "ops/dispatch_emit/ask_contract.py", "sized_xs_refire_next_action"),
    ("parked", "ops/dispatch_emit/ask_compose.py", "_sized_xs_halt_js"),
    ("parked", "ops/dispatch_emit/halted_run.py", "_parked_envelope"),
    ("no_dispatchable_executor", "ops/dispatch_emit/ask_compose.py", "_halt_next_action_text_helper_js"),
    ("review_scope_empty", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("overlay_inseparable", "ops/dispatch_emit/ask_compose.py", "_test_instruction_js"),
    ("overlay_inseparable", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("overlay_inseparable", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("overlay_inseparable", "ops/dispatch_emit/clean_overlay_verify.py", "name_inseparable"),
    ("halt-no-cause", "ops/dispatch_emit/halted_record_commit.py", "_commit_halted_record"),
    ("run-ended-unrecorded", "ops/dispatch_emit/halted_run.py", "_unrecorded_halt_kind"),
    ("run_failed", "ops/dispatch_emit/failed_fire_halt.py", "commit_written_halt"),
    ("premise_widened", "ops/dispatch_emit/halt_refire.py", "replan_halt_kind"),
    ("premise_widened", "ops/dispatch_emit/halt_refire.py", "_replan_js"),
    ("outside_footprint", "ops/dispatch_emit/halt_refire.py", "replan_halt_kind"),
    ("outside_footprint", "ops/dispatch_emit/halt_refire.py", "_replan_js"),
    ("test_verdict_empty", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("engine_path_fault", "ops/dispatch_emit/ask_compose.py", "_zero_run_halt_js"),
    ("test-leg-indeterminate", "ops/review_mint/execute_review.py", "_test_leg_indeterminate_halt_js"),
    ("export_missing_imports", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("tests_not_run", "ops/workflow_fire/headless.py", "_landed_verify_indeterminate"),
    ("overlay_incomplete", "ops/dispatch_emit/ask_compose.py", "_test_instruction_js"),
    ("overlay_incomplete", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("overlay_incomplete", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("overlay_incomplete", "ops/dispatch_emit/clean_overlay_verify.py", "_verify_seeds"),
    ("test_leg_receipt_missing", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("export_missing_imports", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("executor_error", "ops/dispatch_emit/executor_error_halt.py", "next_action_for"),
    ("land-deadline", "ops/dispatch_emit/land_run.py", "_deadline_halt"),
    # Name the marker's kind; `write_halt_marker` adds the refire to every sized halt.
    ("executor_error", "ops/dispatch_emit/executor_error_halt.py", "true_stop_kind"),
    ("executor_null_reply", "ops/dispatch_emit/executor_error_halt.py", "true_stop_kind"),
    ("ledger-check", "ops/dispatch_emit/land_run_halt.py", "marker_kind"),
    # The headless outcome label of a halt record the run wrote; its basis is built from `parked_refire_next_action`.
    ("parked", "ops/workflow_fire/fire.py", "classify_returned_segment_halts"),
    # Classifies the digest's own `halted_by` record (which carries the refire next_action) into an outcome label.
    ("parked", "ops/workflow_fire/intended_stop.py", "classify"),
}
#: Pauses the engine resumes itself: the run ends `halted`, and `unlanded_ask.tick` spools its resume once the
#: kind's `CAUSE_CLEARED` predicate holds (`pause_resume.auto_resume`). The EM is never the remedy's owner.
_PAUSE_THE_ENGINE_RESUMES = {
    ("co_tenant_dependency", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("co_tenant_dependency", "ops/dispatch_emit/land_run_joint.py", "_leg"),
    ("co_tenant_wait", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("co_tenant_wait", "ops/dispatch_emit/ask_compose.py", "_review_recover_js"),
    ("mirror_busy", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("mirror_busy", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("test_infra_failure", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("test_infra_failure", "ops/dispatch_emit/clean_overlay_verify.py", "_verify_seeds"),
    ("test_infra_failure", "ops/dispatch_emit/clean_overlay_verify.py", "zero_run_cause"),
    ("test_infra_failure", "ops/dispatch_emit/retest_targeted.py", "_zero_run_cause"),
    ("run_owned_collection_failure", "ops/dispatch_emit/ask_compose.py", "_test_instruction_js"),
    ("run_owned_collection_failure", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("run_owned_collection_failure", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
    ("run_owned_collection_failure", "ops/dispatch_emit/clean_overlay_verify.py", "_verify_seeds"),
    ("uncommitted_foreign_dependency", "ops/dispatch_emit/ask_compose.py", "_review_test_infra_halt_js"),
    ("uncommitted_foreign_dependency", "ops/dispatch_emit/ask_compose.py", "_test_verdict_empty_halt_js"),
}
_SAME_WORD_UNRELATED_VALUE = {
    ("cancelled", "ops/dispatch_emit/land_run.py", "_dispatch"),
    ("refusal", "ops/engine_ask_submit.py", "_own_start_route"),
    ("cancelled", "ops/dispatch_emit/unlanded_ask.py", "_recorded_stop"),
    ("refusal", "ops/dispatch_emit/land_run.py", "_land_inner"),
    ("refusal", "ops/dispatch_emit/terminal_commit.py", "_terminal_commit_inner"),
    ("parked", "ops/dispatch_emit/clean_overlay_verify.py", "_verify_seeds"),
    ("refusal", "ops/dispatch_emit/ue_research_route.py", "main"),
    ("refusal", "ops/review_prep.py", "_handle"),
    ("indeterminate", "ops/dispatch_emit/co_tenant_owner.py", "_probe_liveness"),
    ("parked", "ops/workflow_fire/fire.py", "_classify_outcome"),
    ("indeterminate", "ops/engine_ask_submit.py", "_fire_state"),
    ("indeterminate", "ops/staleness_git.py", "verdict_from_range"),
    ("indeterminate", "ops/fleet/_findings_reap.py", "_is_tracked"),
    ("indeterminate", "ops/introspect/verify_shipped.py", "_compute_verdict"),
    ("indeterminate", "ops/introspect/verify_shipped.py", "verify_shipped"),
    # The `refusal` key of a `start_args` reply quoted in a housekeeping line; no halt record is emitted.
    ("refusal", "ops/dispatch_emit/detached_emit.py", "start_minted"),
    # The git verb, a workflow phase label, a commit sha field, or a landing reply's `refused` stage: no halt marker.
    ("commit", "ops/ceremony/git_native.py", "commit_with_message_file"),
    ("commit", "ops/ceremony/git_native.py", "commit_with_message_file_pathspec_scoped"),
    ("commit", "ops/ceremony/hand_land.py", "hand_land"),
    ("commit", "ops/dispatch_emit/ask_compose.py", "_futile_close_call"),
    ("commit", "ops/dispatch_emit/ask_compose.py", "_invariant_retest_call"),
    ("commit", "ops/dispatch_emit/ask_compose.py", "_retest_await_call"),
    ("commit", "ops/dispatch_emit/ask_compose.py", "_stale_rerun_wait_call"),
    ("commit", "ops/dispatch_emit/grind_stages.py", "_compose_commit_agent_call"),
    ("commit", "ops/dispatch_emit/land_run.py", "_land_inner"),
    ("commit", "ops/dispatch_emit/run_close_parts.py", "part_from_row"),
    ("commit", "ops/plan_tasks_mutate.py", "_handler_core"),
    ("commit", "ops/plan_tasks_mutate.py", "em_discharge_closes"),
    ("commit", "ops/reconcile_merge_conclude.py", "_commit_merge"),
}
_NOT_A_REMEDY_SITE = _REMEDY_CARRIED_IN_THE_RECORD | _PAUSE_THE_ENGINE_RESUMES | _SAME_WORD_UNRELATED_VALUE


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return cur.name
    return "<module>"


def _offending_sites() -> dict[str, list[str]]:
    mech = _mechanical_kinds()
    out: dict[str, list[str]] = {k: [] for k in mech}
    seen: set[tuple[str, str, str]] = set()
    for root in SCAN_ROOTS:
        for path in _py_files(root):
            text = path.read_text(encoding="utf-8")
            needles = {n for ns in mech.values() for n in ns} | set(mech)
            needles |= {m for ms in PSEUDO_MESSAGE_MARKERS.values() for m in ms}
            if not any(n in text for n in needles):
                continue
            tree = ast.parse(text)
            parents = _parents(tree)
            rel = path.relative_to(CORE).as_posix()
            for node in ast.walk(tree):
                for kind, names in mech.items():
                    is_msg = isinstance(node, (ast.Constant, ast.JoinedStr)) and any(
                        m in (node.value if isinstance(node, ast.Constant) and isinstance(node.value, str)
                              else ast.unparse(node) if isinstance(node, ast.JoinedStr) else "")
                        for m in PSEUDO_MESSAGE_MARKERS.get(kind, ())
                    )
                    hit = (
                        (isinstance(node, ast.Name) and node.id in names)
                        or (isinstance(node, ast.Attribute) and node.attr in names)
                        or (isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == kind)
                        or is_msg
                    )
                    if hit and _is_emitting_site(node, parents, message=is_msg):
                        site = (kind, rel, _enclosing_function(node, parents))
                        if site in _NOT_A_REMEDY_SITE:
                            seen.add(site)
                        else:
                            out[kind].append(f"{rel}:{node.lineno}")
    out["stale-allowlist-entry"] = [f"{k}@{r}::{f}" for k, r, f in sorted(_NOT_A_REMEDY_SITE - seen)]
    return out


def _designed_red_unhonoured() -> list[str]:
    """review_blocked on a designed_red node: the Python test-blocker mirror must consult the marker."""
    src = (CORE / "ops" / "review_test_blocker.py").read_text(encoding="utf-8")
    return [] if "if not is_non_gating(" in src else ["ops/review_test_blocker.py: from_reverify never consults designed_red"]


def test_no_mechanical_halt_kind_reaches_the_em() -> None:
    sites = _offending_sites()
    sites["review_blocked-designed_red"] = _designed_red_unhonoured()
    bad = {k: v for k, v in sites.items() if v}
    assert not bad, "mechanical halt kinds still reaching the EM outside remedy_or_halt: " + "; ".join(
        f"{k} at {', '.join(v[:6])}" for k, v in sorted(bad.items())
    )


def test_every_pause_the_engine_resumes_has_a_cleared_cause_predicate() -> None:
    unbacked = sorted({kind for kind, _, _ in _PAUSE_THE_ENGINE_RESUMES if kind not in hrc.CAUSE_CLEARED})
    assert not unbacked, f"allowlisted as engine-resumed but no CAUSE_CLEARED predicate resumes them: {unbacked}"
