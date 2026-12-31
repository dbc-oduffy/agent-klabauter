"""Static ratchet: every named dispatch-pool holder has a disposition, and no new unbounded walk or wait appears."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_CORE = _ROOT / "coordinator_core"
_POOL_DIRS = ("ops/dispatch_emit", "ops/ceremony", "warm")
_WALK_CALLS = {"glob", "rglob"}


def _src(rel: str) -> str:
    return (_CORE / rel).read_text(encoding="utf-8")


def _function(rel: str, qualname: str) -> ast.AST:
    """The def whose dotted path ends with `qualname`; a renamed or deleted holder fails here."""
    found: list[ast.AST] = []

    def walk(node: ast.AST, path: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                dotted = ".".join(path + (child.name,))
                if dotted == qualname or dotted.endswith("." + qualname):
                    found.append(child)
                walk(child, path + (child.name,))
            else:
                walk(child, path)

    walk(ast.parse(_src(rel)), ())
    assert found, f"{rel}::{qualname} not found: holder renamed or deleted, update the table"
    return found[0]


def _called_names(rel: str, qualname: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_function(rel, qualname)):
        if isinstance(node, ast.Call):
            f = node.func
            names.add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "")
    return names


def _attr_chain(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _has_timeout(call: ast.Call) -> bool:
    return any(k.arg == "timeout" and not (isinstance(k.value, ast.Constant) and k.value.value is None) for k in call.keywords)


def _classify(call: ast.Call) -> str | None:
    """The unbounded walk or wait this call is, or None when it is bounded or not a walk or wait."""
    chain = _attr_chain(call.func)
    attr = call.func.attr if isinstance(call.func, ast.Attribute) else ""
    if attr in _WALK_CALLS:
        return attr
    if chain == "os.walk":
        return chain
    if chain == "subprocess.run":
        return None if _has_timeout(call) else chain
    if attr in {"wait", "communicate"}:
        bounded = bool(call.args) or _has_timeout(call)
        return None if bounded else attr
    return None


class _Scanner(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.stack: list[str] = []
        self.hits: Counter[str] = Counter()

    def _scope(self, node: ast.AST) -> None:
        self.stack.append(node.name)  # type: ignore[attr-defined]
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_Call(self, node: ast.Call) -> None:
        kind = _classify(node)
        if kind is not None:
            self.hits[f"{self.rel}::{'.'.join(self.stack) or '<module>'}::{kind}"] += 1
        self.generic_visit(node)


def _pool_sources() -> list[Path]:
    out: list[Path] = []
    for d in _POOL_DIRS:
        for p in (_CORE / d).rglob("*.py"):
            if "tests" in p.relative_to(_CORE).parts or p.name.startswith("test_"):
                continue
            out.append(p)
    return sorted(out)


def _observed() -> Counter[str]:
    total: Counter[str] = Counter()
    for p in _pool_sources():
        scanner = _Scanner(p.relative_to(_CORE).as_posix())
        scanner.visit(ast.parse(p.read_text(encoding="utf-8")))
        total.update(scanner.hits)
    return total


HOLDERS: tuple[tuple[str, str, str], ...] = (
    ("git/run.py", "run_git", "ceiling"),
    ("ops/dispatch_emit/research_emit.py", "run_id_for", "bounded:run_bounded"),
    ("ops/dispatch_emit/op.py", "_write_staged_prompt", "bounded:bounded_write"),
    ("rulings/store.py", "_read_ruling", "bounded:_bounded_read"),
    ("rulings/store.py", "_bounded_read", "bounded:join"),
    ("ops/dispatch_emit/run_token.py", "_cached_records", "open:filesystem compute, unbounded directory read"),
    ("ops/dispatch_emit/run_token.py", "_predates_halt", "open:filesystem compute"),
    ("ops/dispatch_emit/requirements_ledger.py", "read_run", "open:filesystem compute"),
    ("ops/ceremony/landed_names.py", "wt_file", "open:filesystem compute"),
    ("ops/_path_guard.py", "contained_path", "open:filesystem compute"),
    ("git/checkpoint_hunks.py", "live", "open:filesystem compute"),
    ("session/touch_record.py", "agent_owner_sid", "open:filesystem compute"),
    ("ops/test_leg_run.py", "_pytest", "open:long op by design, belongs off the dispatch pool"),
    ("invoke/__main__.py", "_dispatch_argv_body", "open:waits on one of the holders above"),
    ("ops/dispatch_emit/combined_landing.py", "_commit_index", "open:write-tree/commit-tree/update-ref spawn, bounded by run_git's budget and the pool ceiling"),
)

RATCHET: dict[str, int] = {
    'ops/ceremony/branch_resolution.py::_scan_session_scratch::os.walk': 1,
    'ops/ceremony/close_review.py::_record_tips::glob': 1,
    'ops/ceremony/commit_admission.py::skill_weight_check_worktree.changed::rglob': 1,
    'ops/ceremony/detached_render_commit.py::_run_git::subprocess.run': 1,
    'ops/ceremony/git_native.py::cat_file_batch_objects::subprocess.run': 1,
    'ops/ceremony/git_native.py::push_streamed::wait': 1,
    'ops/ceremony/receipt_emit.py::resolve_latest_receipt_path::glob': 1,
    'ops/ceremony/renderers.py::_index_handoffs_by_basename::rglob': 1,
    'ops/ceremony/wiki_candidates.py::_citing_pages::rglob': 1,
    'ops/dispatch_emit/ask_brief.py::classify_context_path::glob': 1,
    'ops/dispatch_emit/ask_compose.py::_answered_commissions_halt_reusable::glob': 1,
    'ops/dispatch_emit/ask_fanout.py::_in_a_parent_record::glob': 1,
    'ops/dispatch_emit/ask_gate.py::_credit_split_predecessors::glob': 1,
    'ops/dispatch_emit/ask_roadmap.py::roadmap_round_state::glob': 1,
    'ops/dispatch_emit/ask_route_witness.py::_split_siblings::glob': 1,
    'ops/dispatch_emit/ask_staged_prompts.py::_read_manifest::glob': 1,
    'ops/dispatch_emit/clean_overlay_verify.py::_expand_dirs::os.walk': 1,
    'ops/dispatch_emit/clean_overlay_verify.py::_run::communicate': 1,
    'ops/dispatch_emit/clean_overlay_verify.py::_snapshot_scope::glob': 1,
    'ops/dispatch_emit/clean_overlay_verify.py::_watched::wait': 1,
    'ops/dispatch_emit/cli.py::_lane_inventories::glob': 1,
    'ops/dispatch_emit/compose_size_probe.py::measure_ada_launcher_child::glob': 2,
    'ops/dispatch_emit/family_invoke_record.py::read::glob': 1,
    'ops/dispatch_emit/halt_pauses.py::_restore_record_files::rglob': 1,
    'ops/dispatch_emit/halt_pauses.py::_snapshot_record_files::rglob': 1,
    'ops/dispatch_emit/halted_record_ledger.py::_xs_spine_halt::glob': 1,
    'ops/dispatch_emit/hand_edit_record.py::_files_under::os.walk': 1,
    'ops/dispatch_emit/land_credited.py::_differing_unfiltered::os.walk': 1,
    'ops/dispatch_emit/land_leg_record.py::attempts::glob': 1,
    'ops/dispatch_emit/ledger_recovery.py::_snap_files::os.walk': 1,
    'ops/dispatch_emit/live_tree_run.py::run_live::communicate': 1,
    'ops/dispatch_emit/live_write_guard.py::_earlier_legs::glob': 1,
    'ops/dispatch_emit/minted_run.py::_recorded_emit_params::glob': 2,
    'ops/dispatch_emit/minted_run.py::reader_script_rel::glob': 1,
    'ops/dispatch_emit/objective_calibrate.py::_materialise::wait': 1,
    'ops/dispatch_emit/op.py::_research_route_setup::rglob': 1,
    'ops/dispatch_emit/owed_leg_queue.py::_leg_files::glob': 1,
    'ops/dispatch_emit/pending_oracle.py::open_flags::glob': 1,
    'ops/dispatch_emit/pipeline_manifest.py::load_manifest::rglob': 1,
    'ops/dispatch_emit/pipeline_run.py::stage_mailboxes::glob': 1,
    'ops/dispatch_emit/plan_linked_handoffs.py::_plan_files::glob': 1,
    'ops/dispatch_emit/plan_linked_handoffs.py::_plan_id_index::glob': 1,
    'ops/dispatch_emit/plan_linked_handoffs.py::linked_handoffs::glob': 1,
    'ops/dispatch_emit/plan_review_rounds.py::_trail_rounds::glob': 1,
    'ops/dispatch_emit/post_commit_observation.py::_observations::glob': 1,
    'ops/dispatch_emit/rag_health.py::basis_records_outage::glob': 1,
    'ops/dispatch_emit/requirements_ledger.py::_emit_receipt_witness::glob': 1,
    'ops/dispatch_emit/requirements_ledger.py::_parent_lists_run::glob': 1,
    'ops/dispatch_emit/requirements_ledger.py::_recorded_emit_params::glob': 2,
    'ops/dispatch_emit/requirements_ledger.py::_rulings_section::glob': 1,
    'ops/dispatch_emit/requirements_ledger.py::_sizing_path::rglob': 1,
    'ops/dispatch_emit/research_belts.py::_holds::glob': 1,
    'ops/dispatch_emit/research_leg_answer_route.py::_hash_dir::glob': 1,
    'ops/dispatch_emit/research_resume.py::_emitted::glob': 1,
    'ops/dispatch_emit/resume_gate.py::_transcript_mtime::glob': 1,
    'ops/dispatch_emit/retest_targeted.py::_run_argv::wait': 1,
    'ops/dispatch_emit/reverify_delivery.py::_bookkeeping_record::glob': 1,
    'ops/dispatch_emit/run_artifacts.py::_glob_files::glob': 1,
    'ops/dispatch_emit/run_close.py::run_less_close::glob': 1,
    'ops/dispatch_emit/run_close.py::session_run_closes::glob': 1,
    'ops/dispatch_emit/run_close_completion.py::_existing_entry::glob': 1,
    'ops/dispatch_emit/run_token.py::sweep_expired_escrows::glob': 1,
    'ops/dispatch_emit/sibling_status.py::_parent_of_run::glob': 1,
    'ops/dispatch_emit/stage_ancestry.py::find::glob': 1,
    'ops/dispatch_emit/stage_bound_plan_op.py::_BoundAmend._files::rglob': 1,
    'ops/dispatch_emit/stage_preview_op.py::_stable_listing::rglob': 1,
    'ops/dispatch_emit/stage_wait_status.py::_flag_of::glob': 1,
    'ops/dispatch_emit/terminal_commit_closeout.py::_seam_sidecars::glob': 1,
    'ops/dispatch_emit/terminal_commit_params_channel.py::_spawn_prompt_for_run::glob': 1,
    'ops/dispatch_emit/terminal_commit_params_channel.py::spawn_transcript_path::glob': 1,
    'ops/dispatch_emit/terminal_commit_review.py::_fixes_integrated_at::glob': 1,
    'ops/dispatch_emit/unlanded_ask_ledger.py::recover_sizing::glob': 1,
    'ops/dispatch_emit/verdict_supersession.py::_newest_supersession_entry::glob': 1,
    'ops/dispatch_emit/verdict_supersession.py::latest_criterion_record::glob': 1,
    'ops/dispatch_emit/verdict_supersession.py::latest_tests_record::glob': 1,
    'warm/client.py::_stall_dump_sentence::glob': 1,
    'warm/dispatch_fence.py::_sweep_stale::glob': 1,
    'warm/foreign_hook_child.py::Host._submit::wait': 1,
    'warm/foreign_hook_host.py::_running::glob': 1,
    'warm/foreign_hook_host.py::result::glob': 1,
    'warm/hang_restart.py::_box_io_saturated::glob': 1,
    'warm/hang_restart.py::_recent_dumps::glob': 1,
    'warm/hang_restart.py::_window_io_held::glob': 1,
    'warm/push_sweep_order.py::no_upstream_and_no_new_commits::rglob': 1,
    'warm/roll_request.py::_sweep::glob': 1,
    'warm/roll_request.py::serve::glob': 1,
    'warm/server.py::_ServerContext.serve_forever::wait': 1,
    'warm/server.py::_ServerContext.serve_forever_unix::wait': 1,
    'warm/server.py::_collect_worker_stacks::glob': 1,
    'warm/server.py::_prune_worker_stderr_logs::glob': 1,
    'warm/server.py::_stall_record_for::glob': 1,
    'warm/server.py::_write_stall_record::glob': 1,
    'warm/transport_registry.py::_iter_scan_files::rglob': 1,
}

# Why a ratcheted walk or wait stays bounded: one run's own folder cannot grow with the number of runs, a cap ends it,
# or it runs outside the pool.
BOUNDS: dict[str, str] = {
    'ops/dispatch_emit/ask_compose.py::_answered_commissions_halt_reusable::glob':
        "that run's pre-planning folder, one subfolder per research provider; needed to reuse answered research on a refire",
    'ops/dispatch_emit/ask_roadmap.py::roadmap_round_state::glob':
        "top level of that run's folder, one trail per review round; needed to number the next trail past every one it holds",
    'ops/dispatch_emit/ask_staged_prompts.py::_read_manifest::glob':
        "that run's prompts folder, read only when its manifest is empty; needed to refuse staged prompts nothing vouches for",
    'ops/dispatch_emit/hand_edit_record.py::_files_under::os.walk':
        "stops past FOLDER_LISTING_CAP files and answers None; needed to name what a hand edit of one folder touched",
    'ops/dispatch_emit/plan_review_rounds.py::_trail_rounds::glob':
        "one review trail of that run, one pointer per plan and reviewer; needed to count the rounds a plan used",
    'ops/dispatch_emit/rag_health.py::basis_records_outage::glob':
        "that run's pre-planning folder, one subfolder per provider; needed so a recorded outage is researched again",
    'ops/dispatch_emit/requirements_ledger.py::_emit_receipt_witness::glob':
        "top level of that run's record; the caller of an --only-incomplete emit picks the script name, so no fixed path exists; "
        "needed to let the emitting session revise its run",
    'ops/dispatch_emit/requirements_ledger.py::_rulings_section::glob':
        "the rulings register's verbatim folder, one file per month whatever the number of runs; names only, to say older months exist",
    'ops/dispatch_emit/research_leg_answer_route.py::_hash_dir::glob':
        "that run's answers, one file per question it asked; needed to see whether an answer landed since the last halt",
    'ops/dispatch_emit/research_resume.py::_emitted::glob':
        "top level of the run folder, one receipt per pipeline run and no file opened; needed to find a newer run of the same origin",
    'ops/dispatch_emit/stage_ancestry.py::find::glob':
        "that run's retained snapshots, only for a sha prefix under 12 characters",
    'ops/dispatch_emit/stage_bound_plan_op.py::_BoundAmend._files::rglob':
        "that run's record folder and script folder; needed to put them back whole when the bound stage fails",
    'warm/foreign_hook_child.py::Host._submit::wait':
        "not on the pool: a connection thread of the plugin-hook child process, which ends itself when a script passes its timeout",
    'warm/foreign_hook_host.py::_running::glob':
        "one record per live plugin-hook child of this engine; the same read removes the records of dead ones",
    'warm/foreign_hook_host.py::result::glob':
        "the live plugin-hook children of one repository; needed to ask each for a ticket whose holder is not recorded",
    'warm/roll_request.py::_sweep::glob':
        "not on the pool: the engine roll command; the folder keeps one day of roll requests, and this walk is what ends them",
    'warm/roll_request.py::serve::glob':
        "not on the pool: the engine roll command, over the roll requests nobody has taken yet",
}


def test_every_holder_has_a_valid_disposition():
    for rel, qual, disp in HOLDERS:
        kind, _, arg = disp.partition(":")
        assert kind in {"bounded", "ceiling", "open"}, (rel, qual, disp)
        assert bool(arg.strip()) == (kind != "ceiling"), f"{rel}::{qual}: {disp}"
        _function(rel, qual)


def test_bounded_holders_still_reach_their_helper():
    for rel, qual, disp in HOLDERS:
        if not disp.startswith("bounded:"):
            continue
        helper = disp.split(":", 1)[1]
        node = _function(rel, qual)
        called = {
            c.func.id if isinstance(c.func, ast.Name) else c.func.attr
            for c in ast.walk(node)
            if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))
        }
        assert helper in called, f"{rel}::{qual} no longer reaches {helper}"


def test_run_id_for_holds_no_unbounded_walk():
    assert not (_called_names("ops/dispatch_emit/research_emit.py", "run_id_for") & _WALK_CALLS)


def test_run_git_reads_the_pool_hold_ceiling():
    body = ast.unparse(_function("git/run.py", "run_git"))
    assert "pool_hold" in body and "ceiling()" in body and "wall_cap" in body


def test_run_git_ceiling_is_min_of_hold_and_explicit_wall_cap():
    body = ast.unparse(_function("git/run.py", "run_git"))
    assert "min(float(wall_cap), hold)" in body and "wall = min(wall, float(wall_cap))" in body


def test_pool_worker_init_sets_the_ceiling():
    assert "set_ceiling" in _called_names("warm/server.py", "_worker_process_init")


def test_ratchet_never_grows():
    observed = _observed()
    grown = {k: (RATCHET.get(k, 0), n) for k, n in observed.items() if n > RATCHET.get(k, 0)}
    assert not grown, f"new unbounded walk or wait on the dispatch pool (ratchet, observed): {grown}"


def test_every_bound_is_a_ratchet_entry_with_a_reason():
    for key, reason in BOUNDS.items():
        assert RATCHET.get(key) == 1, f"{key} is bounded but has no ratchet entry of 1"
        assert reason.strip(), f"{key} has an empty bound"


def test_ratchet_entries_are_current():
    observed = _observed()
    stale = {k: (n, observed.get(k, 0)) for k, n in RATCHET.items() if observed.get(k, 0) < n}
    assert not stale, f"lower or delete these ratchet entries (recorded, observed): {stale}"
