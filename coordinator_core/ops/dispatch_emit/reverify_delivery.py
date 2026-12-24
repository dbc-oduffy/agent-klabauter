"""coordinator_core.ops.dispatch_emit.reverify_delivery -- re-run only the delivery-verifier
stage against HEAD and supersede a frozen FAIL.

`emit-dispatch-workflow --plan P --reverify-delivery RUN_RECORD` emits a one-stage Workflow
script; `record` turns its returned result into an append-only delivery-verdict record under
`state/delivery-verdicts/<YYYY-MM>/` that names the run record it supersedes.
`verdict_supersession.latest_delivery_supersession` is what `review_stamp.mint` reads in place of the frozen verdict;
the original run record is never edited.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from coordinator_core.completion_receipts.test_verdict import (
    TestVerdictRefused,
    bind_sidecar,
    record_test_verdict,
)
from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.delivery_credit import ancestor_refs, coded_row_landings
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.ops.review_mint.compose import _agent_call_literal, with_sidecar_clause
from coordinator_core.ops.review_mint.execute_review import (
    _DELIVERY_VERIFIER_AGENT_TYPE,
    _DELIVERY_VERIFIER_ROLE_PREAMBLE,
    _DELIVERY_VERIFIER_RUN_TYPE,
    CRITERION_JUDGE_PHASE_TITLE,
    NEW_GATE_CORPUS_PROBE_CLAUSE,
    guard_file_cap,
    _agent_opts_for,
    _schema_literal,
    compose_criterion_judge,
    criterion_judge_parts,
    delivery_supersession_clause,
    em_owned_clause,
    owner_repo_clause,
    owner_repo_roots,
    resolve_operative_criterion_for_plan,
)
from coordinator_core.ops.review_mint.roster import parse_execute_review
from coordinator_core.ops.dispatch_emit.verdict_supersession import (  # noqa: F401 -- re-exported for callers of this module
    DIFF_SHA_KEY,
    RECORD_KIND,
    REJUDGE_KIND,
    judged_file_hashes,
    record_final_tree_criterion,
    review_image,
    verdict_subject_stem,
    VERDICT_DIR,
    _frontmatter,
    latest_criterion_supersession,
    latest_delivery_supersession,
    latest_foreign_claims_supersession,
    latest_tests_supersession,
    record_sidecar_value,
    repo_rel,
)
from coordinator_core.ops.dispatch_emit.interpreter_pin import interpreter_clause
from coordinator_core.verify_coverage.contract import (
    RED_VERDICTS,
    REQUIREMENT_SCOPE_UNDECLARED,
    REQUIREMENT_SCOPE_UNDECLARED_REMEDY,
    UNCHECKABLE,
)
from coordinator_core.ops.dispatch_emit.wake_digest import stage_schema_literal
from coordinator_core.ops.workflow_scaffold import _js_string_literal

# Writes per-session subagent-share sidecars and a one-shot workflow script, not stamped artifacts.
GENERATES = []

_PHASE = "Delivery re-verify"
_CRITERION_STATUSES = ("met", "not_met")
_REJUDGE_STATUSES = (*_CRITERION_STATUSES, "indeterminate")
_LEGACY_INDETERMINATE = "indeterminate"


def _read_criterion_status(status: object) -> object:
    """Reader view of a recorded criterion status: a legacy `indeterminate` reads as `not_met`, never a pass."""
    return "not_met" if status == _LEGACY_INDETERMINATE else status
_TESTS_PHASE = "Tests re-run"
_TESTS_STATUSES = ("pass", "fail", "error")
_VERIFY_PHASE = "Verify"

_TESTS_FIELD = (
    ", tests: _tests ? { status: _tests.status ?? null, run: _tests.tests_run ?? null, "
    "failed: _tests.tests_failed ?? null, sidecar: _tests.sidecar_path ?? null, "
    "baseline_method: _tests.baseline_method ?? null, baseline: _tests.baseline ?? null } : null"
)
_OPEN_JUDGE_EVIDENCE = (
    "reason", "differs_from_baseline", "baseline_output", "clauses", "withheld_clauses",
    "falsifier", "observed", "roots_read", "failing", "failing_detail",
)
_CRITERION_FIELD = (
    ", criterion: _judge ? { status: _judge.status ?? null, "
    "observation: _judge.observation ?? null, coverage: _judge.coverage ?? null, "
    "register_rows: _judge.register_rows ?? null, judged_files: _judge.judged_files ?? null } : null"
)


def _plan_text(plan_path: Optional[str], repo_root: Optional[Path]) -> Optional[str]:
    if not plan_path or repo_root is None:
        return None
    path = Path(plan_path)
    try:
        return (path if path.is_absolute() else Path(repo_root) / path).read_text(encoding="utf-8")
    except OSError:
        return None


def _coverage_report(plan_path: Optional[str], repo_root: Optional[Path]) -> Optional[dict]:
    """The plan falsifier's instrument coverage against its `requirement_scope`, recomputed from the plan on disk."""
    text = _plan_text(plan_path, repo_root)
    if not text:
        return None
    from coordinator_core.ops.dispatch_emit import emit

    return emit._judge_coverage_report(text, emit._prime_exit_criterion_falsifier(text), Path(repo_root))


def _plan_pm_verbatims(plan_path: Optional[str], repo_root: Optional[Path]) -> List[Tuple[str, str]]:
    """The recorded PM verbatims of the sizing the plan cites, handed to every rejudge and reverify judge."""
    text = _plan_text(plan_path, repo_root)
    if not text or not text.startswith("---\n"):
        return []
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit.ask_compose import _sizing_pm_verbatims

    rel = rr._fm_scalar(text.split("\n---", 1)[0], "sizing_object")
    return _sizing_pm_verbatims(str(repo_root), rel) if rel else []


_UNCOVERED_VERDICTS = tuple(v for v in RED_VERDICTS if v != UNCHECKABLE)  # UNCHECKABLE: no verdict, never an observed uncovered path


def _met_over_red_coverage(
    criterion: dict, plan_path: Optional[str], repo_root: Optional[Path]
) -> dict:
    """`criterion`, with a `met` ruled over a red coverage recorded as `not_met` naming the verdict: the judge's
    own `coverage`, or the report recomputed here when the judge omitted it. `judge_status` always carries
    the status the judge returned."""
    criterion = {**criterion, "judge_status": criterion.get("judge_status") or criterion.get("status")}
    if criterion.get("status") != "met":
        return criterion
    claimed = criterion.get("coverage")
    verdict = claimed.get("verdict") if isinstance(claimed, dict) else None
    if verdict not in _UNCOVERED_VERDICTS:
        verdict = (_coverage_report(plan_path, repo_root) or {}).get("verdict")
    if verdict not in _UNCOVERED_VERDICTS:
        return criterion
    prior = criterion.get("observation")
    notes = [f"met over uncovered paths: {verdict}"]
    if verdict == REQUIREMENT_SCOPE_UNDECLARED:
        notes.append(REQUIREMENT_SCOPE_UNDECLARED_REMEDY)
    if prior:
        notes.append(str(prior))
    return {**criterion, "status": "not_met", "observation": "; ".join(notes)}


def _sidecar(call: str, plan_path: str, label: str) -> str:
    """Append the reverify sidecar clause, keyed by the plan stem, to one finished agent call."""
    return with_sidecar_clause(call, "reverify", Path(plan_path.replace("\\", "/")).stem or "run", label)


_Scope = Tuple[Optional[List[str]], str, List[str], str]


def _select_scope(repo_root: Optional[Path], base: Optional[str], head_sha: str) -> _Scope:
    """`(tests, error, unmapped, notice)`: the engine-computed test set for `base..head_sha`, or
    `(None, reason, [], "")` when the base is unknown or the selection raises. `notice` is the
    selector's narrowing statement, empty when nothing was dropped. `unmapped` names the
    changed files no selected test covers: when no test is selected, every non-`.py` file (a
    non-`.py` file beside selected tests is ordinary and never forbids a pass), and, when
    selection is not `fully_mapped`, every changed `.py` that is not itself a selected test."""
    # The literal "run_base_sha" is the unresolved-placeholder value of the caller's `base`.
    if repo_root is None or not base or base == "run_base_sha":
        return None, "run_base_sha or repo root unknown", [], ""
    from coordinator_core.ops.reverify_scope import select_tests

    try:
        picked = select_tests(Path(repo_root), base, head_sha)
    except ValueError as exc:
        return None, str(exc), [], ""
    tests = list(picked["tests"])
    unmapped = [p for p in picked["changed"] if not p.endswith(".py")] if not tests else []
    if not picked["fully_mapped"]:
        unmapped += [p for p in picked["changed"] if p.endswith(".py") and p not in tests]
    return tests, "", unmapped, picked.get("notice", "")


_BATCH_SIZE = guard_file_cap()

_NO_STDIN_ASSEMBLY = (
    "Run each batch's command exactly as written: literal paths through the scoped launcher, never bare "
    "`pytest` or `python -m pytest`; never assemble a command from stdin (`xargs`, a pipe, `$(...)`, "
    "a here-doc): the command guard denies it and no test runs. "
)


#: Tier markers a re-verify run excludes: a pending_fix or designed_red test is red by design, never evidence.
_TIER_MARKER_EXPR = "not pending_fix and not designed_red"
_TIER_MARKER_CLAUSE = (
    f'Each command carries `-m "{_TIER_MARKER_EXPR}"`, so a pending_fix or designed_red test is '
    "never run or reported failing. "
)


def _basetemp_root(repo_root: Optional[Path]) -> str:
    """The per-run pytest root, posix-spelled: `scoped_pytest.per_run_root`."""
    from coordinator_core.testing import scoped_pytest  # lazy: pulls psutil

    return scoped_pytest.per_run_root(repo_root if repo_root is not None else Path.cwd()).as_posix()


def _batch_command(batch: List[str], n: int, repo_root: Optional[Path]) -> str:
    """One batch's test command: the admitted scoped launcher over literal `batch` paths, the tier
    marker, and its own `--basetemp <root>/reverify-<n>`."""
    from coordinator_core.ops.dispatch_emit import emit  # lazy: emit imports this module

    launcher = emit._launcher_command(batch, " ".join(batch), repo_root)
    return f'{launcher} -q -m "{_TIER_MARKER_EXPR}" --basetemp {_basetemp_root(repo_root)}/reverify-{n}'


def _basetemp_clause(repo_root: Optional[Path]) -> str:
    """Explains each batch command's own `--basetemp` under the per-run root, so no batch reads
    or writes the shared `pytest-of-<user>` dir."""
    root = _basetemp_root(repo_root)
    return (
        f"Each command carries its own `--basetemp {root}/reverify-N`, N distinct per batch "
        f"(never the default basetemp, never one shared by two batches); create `{root}` first, as pytest "
        "does not create its parents. Never remove a batch directory (a subagent `rm -r` is denied by "
        "block-subagent-destructive-action); the warm basetemp sweep reaps it. Quote each batch's exact argv, `--basetemp` included, in `summary`. "
        "If every test errors at setup with zero tests run, return status `error` typed "
        "`test_infra_failure` and quote the first setup error text; never leave it empty. "
    )


_ADMIT_PEAK_SEED_GIB = 4
_ADMIT_PAUSE_S = 30
_ADMIT_PAUSE_MAX_S = 300
_ADMIT_NOTICE_PERIOD_S = 900
_ADMIT_KEY = "reverify-pytest"
#: Slot wait bound for the `admit` CLI: under the 600 s ceiling of an agent's shell tool call.
_ADMIT_SLOT_WAIT_S = 540.0

_SLOT_ADMIT_CMD = (
    "python -m coordinator_core.ops.dispatch_emit.reverify_delivery admit "
    f"--run {_ADMIT_KEY} --peak-gib <that batch's declared peak GiB>"
)

#: Per-batch memory admission: HOLD (exit 4) delays that one batch only, never the run or other work.
_ADMIT_GATE = (
    "Before each pytest batch, gate it on box memory: run "
    f"`python coordinator/bin/box-memory-snapshot.py --command-key {_ADMIT_KEY} "
    f"--admit-peak <largest peak GiB seen so far, {_ADMIT_PEAK_SEED_GIB} for the first batch> "
    "--register-pid <this shell's pid>`. Exit 0 (ADMIT): continue to the slot request. Exit 4 (HOLD): wait "
    f"{_ADMIT_PAUSE_S} seconds, doubling each time to at most {_ADMIT_PAUSE_MAX_S} seconds, and re-run the same admit "
    "until it admits; a HOLD never skips, fails or stops the batch, the run or any other work, and no count of HOLDs "
    f"ends the wait. Once every {_ADMIT_NOTICE_PERIOD_S} seconds of holding, state in `summary` that the batch is held "
    "on box memory and still waiting. Any other exit: do not start "
    "the batch; report it in `summary`. A batch whose peak is over 2 GiB then needs the Group EM's slot: run "
    f"`{_SLOT_ADMIT_CMD}` with a 600000 ms tool timeout; exit 0 starts the batch, exit 3 leaves it unrun (return status `error` naming "
    "the denial). After each batch run "
    f"`python coordinator/bin/box-memory-snapshot.py --command-key {_ADMIT_KEY} "
    "--release-pid <this shell's pid> --record-peak <that batch's peak GiB>`, so the next admit uses it. "
)


def _batched_paths(tests: List[str], render: Optional[Callable[[List[str], int], str]] = None) -> str:
    """The selected paths, comma-joined for one batch, else numbered batches of `_BATCH_SIZE`.
    With `render(batch, n)`, each batch is its rendered command in backticks instead of bare paths."""
    batches = [tests[i : i + _BATCH_SIZE] for i in range(0, len(tests), _BATCH_SIZE)]
    if render is not None:
        if len(batches) == 1:
            return "run this command: `" + render(batches[0], 1) + "`"
        return "run each batch as its own command: " + " ".join(
            f"[batch {n}/{len(batches)}] `{render(b, n)}`;" for n, b in enumerate(batches, 1)
        ).rstrip(";")
    if len(tests) <= _BATCH_SIZE:
        return ", ".join(tests)
    return "run each batch as its own pytest invocation: " + " ".join(
        f"[batch {n}/{len(batches)}] " + " ".join(b) + ";" for n, b in enumerate(batches, 1)
    ).rstrip(";")


def _scope_clause(
    tests: Optional[List[str]],
    error: str,
    base: str,
    unmapped: Optional[List[str]] = None,
    notice: str = "",
    repo_root: Optional[Path] = None,
    recorded_run: str = "",
) -> str:
    """The set-naming sentence: explicit files, run nothing (empty), or an error leg (no set).
    Any `unmapped` file forbids a `pass`: no test is evidence for it. A non-empty `notice` is
    stated in `summary`."""
    if tests is None:
        return (
            f"No test set could be computed ({error}). Run nothing, no directory, tier or suite; "
            "return status `error` naming that reason. "
        )
    unmapped_clause = (
        "These changed files are covered by no test: " + ", ".join(unmapped) + ". "
        "Name them in `summary` and return status `error`, never `pass`. "
        if unmapped
        else ""
    )
    if not tests:
        if unmapped:
            return "Run nothing: no test covers the run's changes. " + unmapped_clause
        if recorded_run:
            return (
                "The run changed no test-covered file, but an earlier delivery's tests are recorded: "
                + recorded_run
            )
        return "The run changed no test-covered file: run nothing and report status `pass` with tests_run 0. "
    return (
        "Run these test files and only these; never a directory, tier or the full suite: "
        + _batched_paths(tests, lambda batch, n: _batch_command(batch, n, repo_root))
        + ". "
        + _NO_STDIN_ASSEMBLY
        + _TIER_MARKER_CLAUSE
        + _basetemp_clause(repo_root)
        + (_ADMIT_GATE if len(tests) > 1 else "")
        + unmapped_clause
        + (f"Scope notice: {notice} Quote it in `summary`. " if notice else "")
        + f"Re-run each red at the run base {base} in an export of it and list in `baseline.pre_existing` "
        "only ids measured red there; a red not re-run or whose export failed is `unverified`, never "
        "`pre_existing`; a base check that failed in the export itself (no `.git`) is `unverified`. "
    )


#: Said once in every prompt that names a commit: peers share the working tree, so a checkout moves HEAD under them.
_READ_NOT_CHECKOUT = (
    "Read any commit named here with `git show` or `git diff`; never check it out "
    "(no `git checkout`, `git switch`), because peers share this tree."
)


def _tests_prompt(
    head_sha: str,
    plan_path: str,
    base: str,
    repo_root: Optional[Path] = None,
    *,
    write_record: bool = False,
    scope: _Scope = (None, "no selection", [], ""),
    recorded_run: str = "",
    read_note: bool = True,
) -> str:
    """The scoped-test brief. `repo_root` is the repo whose pinned interpreter the clause names;
    `scope` is `_select_scope`'s result. `write_record` adds the test-runner's sidecar clause,
    which an agent without Write cannot honour. `read_note=False` omits the read-not-checkout
    sentence when the caller's prompt already carries it."""
    return (
        f"Run the plan's scoped tests at HEAD {head_sha}: {plan_path}, run_base_sha {base}. "
        f"{_READ_NOT_CHECKOUT + ' ' if read_note else ''}"
        f"{_scope_clause(scope[0], scope[1], base, scope[2], scope[3], repo_root, recorded_run)}"
        f"{interpreter_clause(repo_root)} "
        "Run them through the engine entry `emit-dispatch-workflow --retest-targeted "
        "--from-task-output <file> --isolated-export`, then `emit-dispatch-workflow --retest-targeted "
        "--poll --from-task-output <file>` until it is no longer running. "
        "Report the record's `export` and `live` results. "
        "If the export leg is refused or fails, return status `error` naming it; never report the `live` "
        "working-tree result in its place. "
        "Never build an export yourself: no git read-tree or checkout-index. "
        "Report raw evidence; do not gate. "
        + (
            "Write your record and return sidecar_path -- required. "
            "The engine stamps agent_type and target_plan on it at record time.\n"
            if write_record
            else "You have no Write tool: return it under `test` and omit sidecar_path.\n"
        )
        + f"plan_path: {plan_path}"
    )

#: The verifier has no Write tool; `record` persists its returned verdict.
_NO_SIDECAR_NOTE = "Return the verdict as your structured result only; the engine records it. Write no verdict file; the sidecar dir is for run notes only."
_DELIVERY_SIDECAR_AGENT_TYPE = "coordinator:delivery-verifier"


class ReverifyRefused(ValueError):
    """No script or record was produced; the message names why."""


def _delivery_block(record: dict) -> Optional[dict]:
    for holder in (record, record.get("inline_review"), record.get("review")):
        block = holder.get("delivery") if isinstance(holder, dict) else None
        if isinstance(block, dict):
            return block
    return None


def prep_of(repo_root: Path, record: dict) -> Optional[dict]:
    """The run record's `prep` block: inline, else its `prep_sidecar` frontmatter."""
    prep = record.get("prep")
    if isinstance(prep, dict):
        return prep
    rel = record.get("prep_sidecar")
    return _frontmatter(repo_root / rel) if rel else None


def load_delivery(repo_root: Optional[Path], record: dict, prep: Optional[dict] = None) -> Optional[dict]:
    """The one loader of a run record's frozen delivery block: the record's own frontmatter
    first, else the sidecar `prep.whole_diff_sidecars.delivery` names. `prep` is a caller's
    already-resolved prep block; `repo_root` None skips the sidecar fallback."""
    block = _delivery_block(record)
    if block is not None or repo_root is None:
        return block
    prep = prep if isinstance(prep, dict) else prep_of(repo_root, record)
    sidecars = prep.get("whole_diff_sidecars") if isinstance(prep, dict) else None
    rel = sidecars.get("delivery") if isinstance(sidecars, dict) else None
    fm = _frontmatter(repo_root / rel) if rel else None
    if isinstance(fm, dict) and fm.get("verdict") is None and fm.get("delivery_verdict") is not None:
        fm = {**fm, "verdict": fm["delivery_verdict"]}
    return fm


def _criterion_unsettled(record: dict) -> bool:
    """True when the run record's frozen criterion status is `not_met` or `not_run` (legacy `indeterminate` reads as `not_met`)."""
    for holder in (record, record.get("inline_review"), record.get("review")):
        block = holder.get("criterion") if isinstance(holder, dict) else None
        if isinstance(block, dict) and _read_criterion_status(block.get("status")) in ("not_met", "not_run"):
            return True
    return False


def _tests_stale(record: dict) -> bool:
    """True when the run record's frozen build/test status is `fail`, `error` or `not_run`."""
    for holder in (record, record.get("inline_review"), record.get("review")):
        block = holder.get("tests") if isinstance(holder, dict) else None
        if isinstance(block, dict) and block.get("status") in ("fail", "error", "not_run"):
            return True
    return False


#: Marks a `tests` block copied from the run record rather than measured by this re-verify.
CARRIED_KEY = "carried_from"
CARRIED_FROM_RUN_RECORD = "run-record"
_CARRIED_FIELDS = ("status", "run", "failed", "sidecar", "baseline_method", "baseline", "skipped")


def _passing_tests(record: dict) -> Optional[dict]:
    """The run record's passing tests block, marked as carried; `None` when stale or absent."""
    if _tests_stale(record):
        return None
    for holder in (record, record.get("inline_review"), record.get("review")):
        block = holder.get("tests") if isinstance(holder, dict) else None
        if isinstance(block, dict) and block.get("status") in ("pass", "pass-with-skips"):
            carried = {**{k: block.get(k) for k in _CARRIED_FIELDS}, CARRIED_KEY: CARRIED_FROM_RUN_RECORD}
            # A null verdict records only on status `pass`; the skip travels in its own field.
            if carried["status"] == "pass-with-skips":
                carried.update(status="pass", skipped=True)
            return carried
    return None


def _verifier_agent(review: Any) -> Any:
    return next((a for a in review.review_wave if a.agent_type == _DELIVERY_VERIFIER_AGENT_TYPE), None)


def _unsettled(record: dict) -> bool:
    return _criterion_unsettled(record) or _tests_stale(record)


def _null_slot(repo_root: Optional[Path], record: dict) -> bool:
    """True when the run's review ran (a `prep` block exists) but its delivery slot holds no verdict."""
    delivery = load_delivery(repo_root, record)
    if delivery is not None and delivery.get("verdict") is not None:
        return False
    prep = prep_of(repo_root, record) if repo_root is not None else record.get("prep")
    return isinstance(prep, dict)


def prior_unbacked_claims(
    record_path: Path, repo_root: Optional[Path] = None
) -> tuple[Dict[str, Any], List[dict]]:
    """`(record, claims)` of a run record's frozen delivery FAIL, each claim `{claim, anchor}`.
    A delivery PASS whose criterion is `not_met` (or `not_run`), or whose tests
    are `fail`/`error`, returns `(record, [])`: there is
    nothing to re-check claim by claim, but the verdict and criterion are stale. A null delivery
    slot on a run whose review ran returns `(record, [])` too: the verdict was never produced.
    Raises `ReverifyRefused` when the record is unreadable, or when delivery PASSed and nothing else
    is stale (nothing to supersede). `repo_root` enables the `whole_diff_sidecars` delivery fallback."""
    record = _frontmatter(record_path)
    if record is None:
        raise ReverifyRefused(f"reverify-delivery: cannot read run record {record_path}")
    owner = repo_root or _repo_of_record(record_path)
    delivery = load_delivery(owner, record)
    if _null_slot(owner, record):
        return record, []
    if delivery is not None and delivery.get("verdict") != "FAIL" and _unsettled(record):
        return record, []
    if delivery is None or delivery.get("verdict") != "FAIL":
        raise ReverifyRefused(
            f"reverify-delivery: {record_path} carries no delivery FAIL, unmet/not-run criterion or failed/not-run tests "
            "to re-verify"
        )
    items = delivery.get("unbacked")
    if not isinstance(items, list):
        items = delivery.get("claims_unbacked")
    claims = [
        {"claim": c.get("claim"), "anchor": c.get("anchor")}
        for c in (items if isinstance(items, list) else [])
        if isinstance(c, dict) and c.get("claim")
    ]
    if not claims:
        raise ReverifyRefused(
            f"reverify-delivery: {record_path} delivery FAIL names no unbacked claims"
        )
    return record, claims


#: The judge reads the tree as it stands when it runs; the emit-time HEAD is a floor, not the
#: commit to judge, so evidence a peer lands between emit and fire counts.
_JUDGE_NOW_HEAD = (
    "Judge the tree as it stands now (HEAD was {head_sha} at emit; later commits count): "
    "follow-up commits may have fixed what the prior run's judge saw. "
    + _READ_NOT_CHECKOUT
)


_JUDGED_FILES_SCHEMA = {
    "properties": {
        "judged_files": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"path": {"type": "string"}, "sha256": {"type": "string"}},
                "required": ["path", "sha256"],
            },
        },
    },
}
_JUDGED_FILES_PROMPT = (
    "\nTo clear findings, include judged_files with one {path, sha256} for every checkout file whose bytes support "
    "the decisions. Hash the exact bytes you examine with SHA-256; use repo-relative paths with forward slashes.\n"
)


def _register_rows_demand(evidence: Any) -> Tuple[str, dict]:
    """`(prompt clause, ledger schema)` binding a judge to return one `register_rows` verdict per claimed
    register row in `evidence`; `("", _JUDGED_FILES_SCHEMA)` when the plan claims none."""
    ids = [str(r.get("id")) for r in (getattr(evidence, "rows", None) or []) if isinstance(r, dict) and r.get("id")]
    if not ids:
        return "", _JUDGED_FILES_SCHEMA
    clause = (
        "\nThis plan claims register rows " + ", ".join(ids) + ". Return `register_rows` with one verdict "
        "per claimed row, each `claim` this-plan; a result that omits a claimed row leaves it unjudged "
        "and the stamp cannot mint.\n"
    )
    schema = {**_JUDGED_FILES_SCHEMA, "required": ["register_rows"]}
    return clause, schema


def _head_sha(repo_root: Path) -> str:
    proc = run_git(["rev-parse", "HEAD"], cwd=str(repo_root), timeout=30)
    if proc.returncode != 0:
        raise ReverifyRefused(f"reverify-delivery: git rev-parse HEAD failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


_run_rel = repo_rel


def _commit_credit_note(repo_root: Optional[Path], plan_path: str, base: str) -> str:
    """Brief text crediting the plan's `coded` rows: those at an ancestor of `base` are backed by
    construction; the rest name the plan's own commits, so a peer's commit in `base..HEAD` is not
    judged as the plan's; refs whose ancestry git could not read are named apart, never as the
    plan's own. Two git spawns total, three when a no-op row is re-keyed; empty when the spine names no coded SHA."""
    if repo_root is None:
        return ""
    by_ref, landed = coded_row_landings(plan_path, repo_root=repo_root, before=base)
    if not by_ref:
        return ""
    ok, unknown = ancestor_refs(repo_root, list(by_ref), base)
    before = [i for ref, ids in by_ref.items() if ref in ok for i in ids]
    own = [ref for ref in by_ref if ref not in ok and ref not in unknown]
    note = ""
    rekeyed = [f"{i} at {landed[i][:10]}" for i in before if i in landed]
    if rekeyed:
        note += (
            "Rows " + ", ".join(rekeyed) + " landed before this run's base; count them backed.\n"
        )
    if unknown:
        note += (
            "Ancestry of " + ", ".join(sorted(unknown)) + " to run_base_sha could not be read; "
            "decide it by the ancestry rule below and never judge them against base..HEAD.\n"
        )
    if before:
        note += (
            "Delivered before this run's base: rows " + ", ".join(before) + " are `coded` at an "
            "ancestor of run_base_sha; count them backed.\n"
        )
    if own:
        note += (
            "The plan's own commits are the `coded` rows' disposition_refs: " + ", ".join(own)
            + ". Judge those commits (`git show <sha>`), never the raw base..HEAD range: other "
            "sessions' commits and uncommitted edits in the shared tree are not this plan's "
            "delivery and are never a claim against it.\n"
        )
    if note:
        note += (
            "Ancestry rule: `git merge-base --is-ancestor <sha> <base>`; exit 0 is an ancestor, "
            "exit 1 is not, any other exit is unknown. Never infer non-ancestry from a sha's "
            "absence in a log range.\n"
        )
    return note


def _row_evidence_path(plan_path: str, repo_root: Optional[Path]) -> Optional[str]:
    """The plan's `evidence-append` sidecar as a repo-relative path, or None when it holds nothing.

    A claim backed by recorded evidence lives there, outside the plan body and outside any
    diff, so a verifier not pointed at it reports the claim unbacked."""
    from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path, has_recorded_evidence
    from coordinator_core.session.output_tree_layout import plan_sidecar_rel

    plan_file = Path(plan_path)
    located = repo_root is not None and not plan_file.is_absolute()
    if located:
        plan_file = Path(repo_root) / plan_sidecar_rel(str(repo_root), plan_path, ".md")
    if not has_recorded_evidence(plan_file):
        return None
    if located:
        return plan_sidecar_rel(str(repo_root), plan_path, ".evidence.yaml")
    return str(Path(plan_path).with_name(evidence_sidecar_path(plan_file).name)).replace("\\", "/")


_SHA_TOKEN = re.compile(r"\b[0-9a-fA-F]{7,40}\b")
_TEST_TOKEN = re.compile(r"[^\s\"'`]+\.py(?:::[^\s\"'`]+)?")


def _evidence_credit(repo_root: Optional[Path], plan_path: str, base: str) -> Tuple[str, str]:
    """`(note, recorded_run)` for the plan's `criterion_evidence` rows (sidecar, exit_code 0) whose
    commit is an ancestor of `base`. The commit is a `coded` row's disposition_ref or a sha the
    row's own clause or command names. A non-zero row is never credited. `note` names each
    credited row as backed delivery; `recorded_run` is the test-evidence sentence for a credited
    row whose command ran pytest (from any cwd), empty when none did."""
    if repo_root is None or not base:
        return "", ""
    from coordinator_core.ops.plan_tasks_mutate import read_criterion_evidence
    from coordinator_core.session.output_tree_layout import plan_sidecar_rel

    plan_file = Path(plan_path)
    if not plan_file.is_absolute():
        plan_file = Path(repo_root) / plan_sidecar_rel(str(repo_root), plan_path, ".md")
    rows = [
        r for r in read_criterion_evidence(plan_file)
        if isinstance(r, dict) and r.get("exit_code") == 0 and not isinstance(r.get("exit_code"), bool)
    ]
    if not rows:
        return "", ""
    coded, _landed = coded_row_landings(plan_path, repo_root=repo_root, before=base)
    named = [
        sorted({m.lower() for m in _SHA_TOKEN.findall(f"{r.get('clause', '')} {r.get('command', '')}")})
        for r in rows
    ]
    refs = sorted(set(coded) | {s for group in named for s in group})
    if not refs:
        return "", ""
    ok, _unknown = ancestor_refs(repo_root, refs, base)
    credited = []
    for row, group in zip(rows, named):
        commits = [s for s in sorted(coded) if s in ok] + [s for s in group if s in ok]
        if commits:
            credited.append((row, commits[0]))
    if not credited:
        return "", ""
    lines, runs = [], []
    for row, commit in credited:
        digest = str(row.get("output_sha256") or "")[:12]
        command = " ".join(str(row.get("command") or "").split())
        lines.append(
            f"- clause {str(row.get('clause') or '').strip()!r}: `{command}` exit 0, output sha {digest}, "
            f"commit {commit[:10]}"
        )
        if _PYTEST_WORD.search(command):
            targets = sorted(set(_TEST_TOKEN.findall(command)))
            runs.append(
                f"`{command}` exit 0 (output sha {digest}, commit {commit[:10]}, an ancestor of "
                f"run_base_sha)" + (f", test targets {', '.join(targets)}" if targets else "")
            )
    note = (
        "Earlier delivery proven by recorded criterion_evidence rows (exit 0, commit at an ancestor of "
        "run_base_sha); count each backed, never unbacked for lack of a diff in base..HEAD:\n"
        + "\n".join(lines) + "\n"
    )
    recorded = ""
    if runs:
        recorded = (
            "count this recorded run, made from another cwd, as the test evidence and run no test of "
            "your own for it: " + "; ".join(runs) + ". Report tests_run as the recorded run and status "
            "`pass`; never loop on empty targets. "
        )
    return note, recorded


def _register_evidence(plan_path: str, repo_root: Optional[Path]):
    """The plan's `JudgeEvidence` (register rows, PM words), or None when the plan is unreadable."""
    from coordinator_core.ops.requirement_register import plan_judge_evidence

    return plan_judge_evidence(plan_path, Path(repo_root) if repo_root is not None else Path.cwd())


def _source_only_work(repo_root: Path, record: dict) -> str:
    """Brief text naming the row's work as work-entry -> finished blobs, for a record whose run has a
    source-only result; "" otherwise. The run id is read from the record, its prep and the records it
    supersedes. Raises ``ReverifyRefused`` when the result is unreadable."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import source_only_contract as soc

    seen: set = set()
    node: Optional[dict] = record
    while node is not None:
        prep = prep_of(repo_root, node) or {}
        for run_id in (node.get("run_id"), node.get("run_key"), prep.get("run_id")):
            if not isinstance(run_id, str) or not safe_id(run_id):
                continue
            try:
                result = soc.read_result(repo_root, run_id)
            except soc.SourceOnlyUnreadable as exc:
                raise ReverifyRefused(f"reverify-delivery: {exc}") from exc
            if result is not None:
                return _row_work_clause(result)
        rel = node.get("supersedes")
        if not isinstance(rel, str) or rel in seen:
            break
        seen.add(rel)
        node = _frontmatter(repo_root / rel)
    return ""


def _row_work_clause(result: dict) -> str:
    lines = []
    for path, held in sorted(result["paths"].items()):
        entry = held["entry_blob"]
        post = held["reviewed_blob"] if "reviewed_blob" in held else held["post_blob"]
        if entry == post:
            continue
        if entry is None:
            lines.append(f"- {path}: created by the row, `git cat-file -p {post}`")
        elif post is None:
            lines.append(f"- {path}: deleted by the row, was `git cat-file -p {entry}`")
        else:
            lines.append(f"- {path}: `git diff {entry} {post}`")
    return (
        "This run recorded its work from work entry. The row's work is only these entry-to-finished changes:\n"
        + ("\n".join(lines) or "- (no file changed)")
        + "\nEarlier lines in the base..HEAD range, or already in a file at work entry, are not the row's: "
        "never credit them to it or charge it with them.\n"
    )


def compose_reverify_script(
    *,
    fragment: dict,
    stage_schemas: dict,
    plan_path: str,
    run_record_rel: str,
    plan_id: Optional[str],
    run_base_sha: Optional[str],
    head_sha: str,
    claims: List[dict],
    rerun_tests: bool = False,
    repo_root: Optional[Path] = None,
    host_degraded: bool = False,
    diff_sha: Optional[str] = None,
    carried_tests: Optional[dict] = None,
) -> str:
    """A Workflow script holding one delivery-verifier agent call, briefed with the prior FAIL's
    unbacked claims and told to verify them at `head_sha`, then the roster's criterion judge
    (when declared) against the same HEAD. `diff_sha` (a null-slot run's terminal commit) makes the
    verifier judge `run_base..diff_sha` and is carried in the result ident. `carried_tests` is
    returned as the result's `tests` when no tests leg runs."""
    review = parse_execute_review(fragment)
    agent = _verifier_agent(review)
    # A roster naming no verifier is delivery-exempt (review_stamp mint reads an absent verdict
    # as not-rostered), so the script still re-runs tests and the judge, with no delivery leg.
    claim_lines = "\n".join(
        f"- {c['claim']} [lacked: {c.get('anchor')}]" for c in claims
    )
    base = run_base_sha or "run_base_sha"
    criterion = resolve_operative_criterion_for_plan(plan_path, repo_root)
    if diff_sha:
        lead = (
            "Verify delivery for a run whose delivery verifier never returned a verdict. The reviewed "
            f"diff is `git diff {base}..{diff_sha}` (the run's terminal commit {diff_sha}); judge that "
            "diff, not HEAD, and verify the plan's deliverables against it. Return FAIL with "
            "claims_unbacked listing every claim unbacked, PASS only when all are backed.\n"
        )
    elif claims:
        lead = (
            "Re-verify delivery at HEAD. A prior verdict FAILed this run with the unbacked claims "
            "below; follow-up commits may have delivered them. Check EACH claim against the tree at "
            f"HEAD {head_sha} (the diff to judge is `git diff {base}..{head_sha}` plus the files as "
            "they stand at HEAD). Never judge from the original run's frozen diff: it predates the "
            "fixes. Return FAIL with claims_unbacked listing every claim still unbacked at HEAD, "
            "PASS only when all are backed.\n"
        )
    else:
        lead = (
            "Re-verify delivery at HEAD. The prior verdict PASSed but the run's exit criterion was "
            "not met; follow-up commits may have changed what is delivered. Verify the plan's "
            f"deliverables against the tree at HEAD {head_sha} (the diff to judge is "
            f"`git diff {base}..{head_sha}` plus the files as they stand at HEAD). Return FAIL with "
            "claims_unbacked listing every claim unbacked at HEAD, PASS only when all are backed.\n"
        )
    lead += _commit_credit_note(repo_root, plan_path, base)
    evidence_note, recorded_run = _evidence_credit(repo_root, plan_path, base)
    lead += evidence_note
    row_work = (
        _source_only_work(Path(repo_root), _frontmatter(Path(repo_root) / run_record_rel) or {}) if repo_root else ""
    )
    lead += row_work
    owned = _em_owned_rows(plan_path, repo_root)
    lead += em_owned_clause(owned).lstrip() + (chr(10) if owned else "")
    evidence_path = _row_evidence_path(plan_path, repo_root)
    if evidence_path:
        lead += (
            f"Row evidence recorded through evidence-append is in {evidence_path}; a claim it "
            "records is backed there, not only by the diff.\n"
        )
    delivery_note = delivery_supersession_clause(criterion).lstrip()
    prompt = (
        f"{_DELIVERY_VERIFIER_ROLE_PREAMBLE}\n\n"
        f"{lead}"
        f"{delivery_note}{chr(10) if delivery_note else ''}"
        f"{_READ_NOT_CHECKOUT}\n"
        f"{_NO_SIDECAR_NOTE}\n"
        f"{NEW_GATE_CORPUS_PROBE_CLAUSE}\n"
        f"plan_path: {plan_path}\n"
        f"run_base_sha: {base}\n"
        f"head_sha: {head_sha}\n"
        f"supersedes: {run_record_rel}\n"
        f"prior_unbacked_claims:\n{claim_lines or '(none)'}"
    )
    owner_rows = _owner_gate_rows(plan_path, repo_root)
    engine_rows = _engine_rows(plan_path, repo_root)
    if owner_rows or engine_rows:
        prompt += owner_repo_clause(owner_rows + engine_rows, owner_repo_roots())
    call = agent and _sidecar(
        _agent_call_literal(
            _DELIVERY_VERIFIER_RUN_TYPE,
            prompt,
            _PHASE,
            schema=True,
            as_arrow=False,
            agent_opts=_agent_opts_for(agent, emitted_agent_type=_DELIVERY_VERIFIER_RUN_TYPE),
            schema_literal=_schema_literal(agent.schema, stage_schemas),
        ),
        plan_path,
        f"delivery-{agent.agent_type}",
    )
    judge_kwargs = dict(
        stage_schemas=stage_schemas,
        plan_path=plan_path,
        run_base_sha=base,
        falsifier=None,
        criterion=criterion,
        prompt_head=_JUDGE_NOW_HEAD.format(head_sha=head_sha) + _JUDGED_FILES_PROMPT + owner_repo_clause(engine_rows, {})
        + row_work,
        ledger_schema=_JUDGED_FILES_SCHEMA,
        host_degraded=host_degraded,
        evidence_path=evidence_path,
        evidence=_register_evidence(plan_path, repo_root),
        em_owned_rows=owned,
        coverage_report=_coverage_report(plan_path, repo_root),
        pm_verbatims=_plan_pm_verbatims(plan_path, repo_root),
    )
    judge_call = compose_criterion_judge(review, sidecar_workflow="reverify", **judge_kwargs)
    phases = [_js_string_literal(_PHASE)] if call else []
    tests_lines = ""
    tests_field = ""
    tests_ident: dict[str, str] = {}
    verify_merge = rerun_tests and judge_call is not None
    scope = _select_scope(repo_root, run_base_sha, head_sha) if rerun_tests else (None, "no selection", [], "")
    judge_lines = ""
    criterion_field = ""
    if verify_merge:
        parts = criterion_judge_parts(review, **judge_kwargs)
        test_schema = json.loads(stage_schema_literal("test_result"))
        test_schema["required"] = [k for k in test_schema["required"] if k != "sidecar_path"]
        verify_schema = {
            "type": "object",
            "properties": {"test": test_schema, "judge": parts.schema},
            "required": ["judge"],
            "additionalProperties": False,
        }
        verify_prompt = (
            "Verify in two steps, in order, in one run.\n\n"
            "Step 1 -- scoped tests. " + _tests_prompt(head_sha, plan_path, base, repo_root, scope=scope, recorded_run=recorded_run, read_note=False)
            + "\n\nStep 2 -- criterion verdict. Only once the step 1 result is in, rule the criterion below. "
            "A failing, errored or degraded test result is evidence for your verdict, never the verdict itself. "
            "Return the verdict under `judge`.\n\n"
            + NEW_GATE_CORPUS_PROBE_CLAUSE + "\n\n"
            + parts.prompt
        )
        verify_call = _sidecar(
            _agent_call_literal(
                parts.agent_type,
                verify_prompt,
                _VERIFY_PHASE,
                schema=True,
                as_arrow=False,
                agent_opts=_agent_opts_for(review.judge, emitted_agent_type=parts.agent_type),
                schema_literal=json.dumps(verify_schema, sort_keys=True),
            ),
            plan_path,
            f"verify-{parts.agent_type}",
        )
        phases.append(_js_string_literal(_VERIFY_PHASE))
        tests_lines = (
            f"  phase({_js_string_literal(_VERIFY_PHASE)});\n"
            f"  const _verify = await {verify_call};\n"
            "  const _tests = _verify.test ?? null;\n"
            "  const _judge = _verify.judge ?? null;\n"
        )
        tests_field = _TESTS_FIELD
        criterion_field = _CRITERION_FIELD
        tests_ident["tests_agent_type"] = parts.agent_type
    elif rerun_tests:
        phases.append(_js_string_literal(_TESTS_PHASE))
        tests_prompt = _tests_prompt(head_sha, plan_path, base, repo_root, write_record=True, scope=scope, recorded_run=recorded_run)
        tests_type = review.prep.agent_type
        tests_ident["tests_agent_type"] = tests_type
        tests_call = _sidecar(
            _agent_call_literal(
                tests_type,
                tests_prompt,
                _TESTS_PHASE,
                schema=True,
                as_arrow=False,
                agent_opts=_agent_opts_for(review.prep),
                schema_literal=stage_schema_literal("test_result"),
            ),
            plan_path,
            f"tests-{tests_type}",
        )
        tests_lines = (
            f"  phase({_js_string_literal(_TESTS_PHASE)});\n"
            f"  const _tests = await {tests_call};\n"
        )
        tests_field = _TESTS_FIELD
    elif carried_tests is not None:
        tests_field = f", tests: {json.dumps(carried_tests, sort_keys=True, default=str)}"
    if judge_call is not None and not verify_merge:
        phases.append(_js_string_literal(CRITERION_JUDGE_PHASE_TITLE))
        judge_lines = (
            f"  phase({_js_string_literal(CRITERION_JUDGE_PHASE_TITLE)});\n"
            f"  const _judge = await {judge_call};\n"
        )
        criterion_field = _CRITERION_FIELD
    meta = (
        "export const meta = {\n"
        "  name: 'reverify-delivery',\n"
        "  description: 'Re-run the delivery verifier and criterion judge at HEAD over a prior delivery FAIL.',\n"
        f"  phases: [{', '.join(phases)}],\n"
        "};\n"
    )
    ident = {
        "supersedes": run_record_rel,
        "plan_id": plan_id,
        **({"review_image": binding} if repo_root and (binding := review_image(repo_root, run_record_rel)) else {}),
        "head_sha": head_sha,
        "plan_path": plan_path,
        "verifier_leg": bool(call),
        **({"diff_sha": diff_sha} if diff_sha else {}),
        **tests_ident,
    }
    return (
        "// Runs inside the Workflow runner; a top-level `return` is legal there.\n"
        f"{meta}\n"
        + (f"  phase({_js_string_literal(_PHASE)});\n  const _delivery = await {call};\n" if call else "  const _delivery = null;\n")
        + f"{tests_lines}"
        f"{judge_lines}"
        f"  return {{ reverify_delivery: {json.dumps(ident, sort_keys=True)}, "
        "verdict: _delivery?.verdict ?? null, "
        "claims_unbacked: (_delivery?.claims_unbacked ?? []).map(c => ({ claim: c && c.claim, anchor: c && c.anchor }))"
        f"{criterion_field}{tests_field} }};\n"
    )


def _refuse_unless_zero_claim_settled(
    unbacked: List[dict], criterion: Optional[dict], tests: Optional[dict]
) -> None:
    """A null verdict is recordable only as a delivery-exempt record: the result names no
    delivery claim, its criterion is `met` and its tests `pass`. Anything else raises with the
    remedy that clears it."""
    if unbacked:
        raise ReverifyRefused(
            "reverify-delivery: result verdict None carries unbacked claims; "
            "re-emit with --reverify-delivery so the delivery verifier returns PASS or FAIL"
        )
    criterion_status = (criterion or {}).get("status")
    tests_status = (tests or {}).get("status")
    if criterion_status != "met" or tests_status != "pass":
        raise ReverifyRefused(
            "reverify-delivery: result verdict None records only with criterion status 'met' and "
            f"tests status 'pass' (got criterion {criterion_status!r}, tests {tests_status!r}); "
            "settle the criterion with `review-stamp rejudge` and the tests with a passing "
            "test-runner sidecar passed as --build-test, then mint"
        )


#: A base-check failure whose text names the export itself failing (no `.git` in it) measured the
#: environment, not the test at the base.
_ENV_FAULT_RE = re.compile(r"not a git repository", re.IGNORECASE)


def _entry_id(entry: Any) -> str:
    return str(entry.get("id") if isinstance(entry, dict) else entry)


def _environment_fault_ids(tests: dict, pre_raw: List[Any]) -> set:
    """Ids in `baseline.pre_existing` whose recorded failure text is an export-environment fault.
    Text is read from a dict entry's fields and from `tests.failures` (id -> text, or dicts
    carrying `id` and any text field); such an id was never measured red at the base."""
    found: set = set()
    for entry in pre_raw:
        if isinstance(entry, dict) and _ENV_FAULT_RE.search(" ".join(str(v) for v in entry.values())):
            found.add(_entry_id(entry))
    failures = tests.get("failures")
    pairs = failures.items() if isinstance(failures, dict) else (
        (f.get("id"), " ".join(str(v) for v in f.values())) for f in failures or [] if isinstance(f, dict)
    )
    pre_ids = {_entry_id(e) for e in pre_raw}
    for fid, text in pairs:
        if str(fid) in pre_ids and _ENV_FAULT_RE.search(str(text)):
            found.add(str(fid))
    return found


NODE_MEASURED_METHOD = "head-node-measure"
from coordinator_core.ops.dispatch_emit.landing_targeted_tests import UNDECLARED_DIRT as UNDECLARED_DIRT_REASON


def _node_measured_foreign(baseline: dict) -> List[Any]:
    """`baseline.foreign` entries a node-measured baseline evidences: ids in `baseline.evidence` (red at a
    HEAD export) or recorded `undeclared-dirt` (red only on the live tree). An unevidenced foreign id stays charged."""
    reasons = baseline.get("foreign_reason")
    reasons = reasons if isinstance(reasons, dict) else {}
    evidence = {_entry_id(e) for e in baseline.get("evidence") or []}
    return [
        e for e in baseline.get("foreign") or []
        if _entry_id(e) in evidence or reasons.get(_entry_id(e)) == UNDECLARED_DIRT_REASON
    ]


def ruled_pre_existing_ids(repo_root: Any, run_key: Any, ids: Any) -> frozenset:
    """The subset of `ids` the EM ruled pre_existing on run `run_key` (its `pre_existing_ruled.jsonl`,
    resumed-from chain, lineage kin and live revise notes). The one reader every failing-test gate shares:
    review, reverify, overlay verify and the land gate. Fails closed: a blank key, an unsafe key or any
    read fault rules nothing."""
    wanted = [i for i in dict.fromkeys(ids or ()) if isinstance(i, str) and i]
    if not wanted or not isinstance(run_key, str) or not run_key:
        return frozenset()
    try:
        from coordinator_core.ops.pre_existing_ruling import ruled_pre_existing

        return frozenset(ruled_pre_existing(repo_root, run_key, wanted))
    except Exception:  # noqa: BLE001 -- an unreadable ruling rules nothing: the red keeps blocking
        return frozenset()


def charged_status(tests: Optional[dict], ruled: Any = ()) -> Optional[str]:
    """The tests status after pre_existing reds are set aside. `ruled` ids (an EM's recorded
    pre_existing ruling, `ruled_pre_existing_ids`) count as pre_existing without a base measurement,
    so a fail whose every failing id is ruled or base-measured is `pass`. A `fail` is `pass` only when
    every failing id is export-measured red at the run base (`baseline.pre_existing`): any
    `caused` or `unverified` id, any listed failing id outside that baseline, and a failed
    count above the baseline's size each keep it charged. A record naming neither a `failed`
    count nor any `failing` id measured nothing, so it stays charged. A baseline whose `method` is
    `head-node-measure` (node ids re-run at a HEAD export) also sets aside its `foreign` ids that are
    `evidence` or `undeclared-dirt`; its `caused` and `unverified` ids stay charged."""
    status = (tests or {}).get("status")
    baseline = (tests or {}).get("baseline")
    node_measured = isinstance(baseline, dict) and baseline.get("method") == NODE_MEASURED_METHOD
    ruled_ids = {str(i) for i in ruled or ()}
    if status == "fail" and ruled_ids:
        failing = [str(i) for i in (tests or {}).get("failing") or []]
        base_pre = {_entry_id(e) for e in (baseline or {}).get("pre_existing") or []} if isinstance(baseline, dict) else set()
        failed_count = (tests or {}).get("failed")
        open_ids = [
            _entry_id(e) for e in [*(baseline.get("caused") or []), *(baseline.get("unverified") or [])]
        ] if isinstance(baseline, dict) else []
        if failing and all(i in ruled_ids or i in base_pre for i in failing) and all(
            i in ruled_ids for i in open_ids
        ) and (not isinstance(failed_count, int) or failed_count <= len(failing)):
            return "pass"
    if status != "fail" or not isinstance(baseline, dict) or (tests.get("baseline_method") != "export" and not node_measured):
        return status
    pre_raw = list(baseline.get("pre_existing") or [])
    if node_measured:
        pre_raw += _node_measured_foreign(baseline)
    pre = {_entry_id(i) for i in pre_raw}
    env_faulted = _environment_fault_ids(tests, pre_raw)
    pre -= env_faulted
    outside = sorted(env_faulted)
    outside += [str(i) for i in baseline.get("caused") or []]
    outside += [str(u.get("id") if isinstance(u, dict) else u) for u in baseline.get("unverified") or []]
    outside += [str(i) for i in tests.get("failing") or [] if str(i) not in pre]
    failed = tests.get("failed")
    over_count = isinstance(failed, int) and failed > len(pre)
    measured = isinstance(failed, int) or bool(tests.get("failing"))
    return "pass" if pre and measured and not outside and not over_count else status


NULL_BASELINE_METHOD = "null-baseline-attribution"


def _needs_base_attribution(tests: Any) -> bool:
    """True for a failed test leg that names failing ids yet recorded no baseline method and no node-measured baseline."""
    if not isinstance(tests, dict) or tests.get("status") != "fail" or tests.get("baseline_method"):
        return False
    baseline = tests.get("baseline")
    if isinstance(baseline, dict) and baseline.get("method") == NODE_MEASURED_METHOD:
        return False
    return any(isinstance(i, str) and i for i in tests.get("failing") or [])


def attribute_null_baseline(tests: Any, measure: Any = None, base_sha: Optional[str] = None) -> Any:
    """`tests` with each failing id attributed at the run base, when its leg failed and recorded no baseline method.

    `measure(ids)` returns `(present, failed)` (the ids collectable at the base and those red there) or None
    when unmeasured; None, a raise, or no `measure` leaves every id `unverified`. An id red at the base is
    `pre_existing`; one green or absent there is `caused`. The result carries the export-method `baseline`
    shape, so `charged_status` charges only `caused` and `unverified` ids. Any other `tests` returns unchanged."""
    if not _needs_base_attribution(tests):
        return tests
    ids = list(dict.fromkeys(i for i in tests["failing"] if isinstance(i, str) and i))
    measured = None
    reason = "no base measurement available"
    if measure is not None:
        try:
            measured = measure(ids)
        except Exception as exc:  # noqa: BLE001 -- a mirror-busy or export fault leaves the ids unverified, never pre_existing
            reason = f"base measurement failed: {exc}"
    if measured is None:
        baseline = {"pre_existing": [], "caused": [], "unverified": [{"id": i, "reason": reason} for i in ids]}
    else:
        _, red = measured
        baseline = {
            "pre_existing": [i for i in ids if i in red],
            "caused": [i for i in ids if i not in red],
            "unverified": [],
        }
    baseline = {"method": NULL_BASELINE_METHOD, "base_sha": base_sha, **baseline}
    log = getattr(measure, "base_log", None)
    if measured is not None and baseline["pre_existing"] and isinstance(log, str) and Path(log).is_file():
        # `completion_receipts.verdict.baseline_clears` and the digest read this evidence off the named base log.
        baseline["evidence"] = list(baseline["pre_existing"])
        baseline["base_log"] = log
        baseline["base_root"] = getattr(measure, "base_root", None)
    return {**tests, "baseline_method": "export", "baseline": baseline}


def _base_export_measure(repo_root: Path, run_key: str, base_sha: str) -> Any:
    """The `measure` callable that re-runs ids once in a clean export of `base_sha` under the run's scratch dir."""
    from coordinator_core.ops.dispatch_emit import landing_export as le

    def measure(ids: List[str]) -> Any:
        import time

        from coordinator_core.ops.dispatch_emit import retest_targeted as rt
        from coordinator_core.testing import baseline_export

        export_root = le.run_export_root(repo_root, run_key).with_name("export-null-baseline")
        try:
            le.build_head_export(repo_root, export_root, [], base_sha)
            return rt._measure(
                rt._run_argv, export_root, ids, export_root.with_name("null-baseline.log"),
                time.monotonic() + rt.RETEST_CHILD_TIMEOUT_SECS,
            )
        finally:
            baseline_export.remove(export_root)

    measure.base_log = str(le.run_export_root(repo_root, run_key).with_name("null-baseline.log"))
    measure.base_root = str(le.run_export_root(repo_root, run_key).with_name("export-null-baseline"))
    return measure


def attribute_at_run_base(repo_root: Path, run_key: Optional[str], tests: Any) -> Any:
    """`attribute_null_baseline` over the run's recorded base sha, measured through the clean export route."""
    if not _needs_base_attribution(tests):
        return tests
    base = None
    if isinstance(run_key, str) and run_key:
        try:
            from coordinator_core.ops.dispatch_emit import landing_retest

            base = landing_retest.run_base_for(Path(repo_root), run_key, {})
        except Exception:  # noqa: BLE001 -- an unreadable base measures nothing: the ids stay unverified
            base = None
    measure = _base_export_measure(Path(repo_root), run_key, base) if base else None
    return attribute_null_baseline(tests, measure, base)


def wiring_downgrade(
    repo_root: Path, plan_path: Optional[str], verdict: Optional[str], unbacked: List[dict]
) -> Tuple[Optional[str], List[dict]]:
    """A PASS for a plan whose `wiring:` has a non-wired part becomes FAIL with one
    `{part, status, reason}` unbacked entry per such part. Any other verdict, or a plan path that
    does not resolve to a file, passes through; `unbacked` is copied, never mutated."""
    if verdict != "PASS" or not plan_path:
        return verdict, unbacked
    from coordinator_core.ops import wiring_contract

    path = Path(plan_path)
    path = path if path.is_absolute() else Path(repo_root) / path
    fm = _frontmatter(path) if path.is_file() else None
    if not isinstance(fm, dict):
        return verdict, unbacked
    bad = [v for v in wiring_contract.part_verdicts(fm, Path(repo_root)) if v["status"] != wiring_contract.STATUS_WIRED]
    if not bad:
        return verdict, unbacked
    entries = [{"part": v["id"], "status": v["status"], "reason": v["reason"]} for v in bad]
    return "FAIL", list(unbacked) + entries


def _recorded_criterion(repo_root: Path, criterion: dict) -> dict:
    record = {
        "status": criterion["status"],
        "judge_status": criterion.get("judge_status") or criterion["status"],
        "observation": criterion.get("observation"),
        "sidecar": None,
    }
    if criterion["status"] == "indeterminate":
        record.update({key: criterion[key] for key in ("coverage", *_OPEN_JUDGE_EVIDENCE) if key in criterion})
    rows = criterion.get("register_rows")
    if isinstance(rows, list):
        record["register_rows"] = [row for row in rows if isinstance(row, dict)]
    hashes = judged_file_hashes(repo_root, criterion.get("judged_files"))
    if hashes:
        record["judged_files"] = [{"path": path, "sha256": digest} for path, digest in hashes.items()]
    return record


def record_delivery_verdict(
    *,
    repo_root: Path,
    supersedes: str,
    plan_id: Optional[str],
    head_sha: str,
    verdict: Optional[str],
    unbacked: List[dict],
    session_id: str = "",
    criterion: Optional[dict] = None,
    tests: Optional[dict] = None,
    foreign_claims: Optional[List[str]] = None,
    run_key: Optional[str] = None,
    diff_sha: Optional[str] = None,
    plan_path: Optional[str] = None,
    judged_review: Optional[dict] = None,
    verifier_leg: Optional[bool] = None,
) -> str:
    """Exclusive-create the superseding delivery-verdict record; returns its repo-relative path.
    `verifier_leg` is whether the script emitted a delivery verifier: `True` refuses a null
    verdict, `False` marks a null-verdict record `delivery.exempt`, `None` does neither.
    `diff_sha` binds the record to the reviewed terminal commit a null-slot re-run judged.
    `plan_path` lets a PASS be downgraded to FAIL when that plan's `wiring:` has a non-wired part."""
    if verdict is None:
        if verifier_leg:
            raise ReverifyRefused(
                "reverify-delivery: the delivery verifier leg returned no verdict; re-emit with "
                "--reverify-delivery and fire again"
            )
        _refuse_unless_zero_claim_settled(unbacked, criterion, tests)
    elif verdict not in ("PASS", "FAIL"):
        raise ReverifyRefused(f"reverify-delivery: result verdict {verdict!r} is neither PASS nor FAIL")
    verdict, unbacked = wiring_downgrade(repo_root, plan_path, verdict, unbacked)
    now = datetime.now(timezone.utc)
    stem = verdict_subject_stem(Path(supersedes).stem)
    rel = VERDICT_DIR / now.strftime("%Y-%m") / f"{stem}.{now.strftime('%Y%m%dT%H%M%S%fZ')}.md"
    fm = {
        "kind": RECORD_KIND,
        "supersedes": supersedes,
        "plan_id": plan_id,
        "head_sha": head_sha,
        "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "session_id": session_id,
        "delivery": {"verdict": verdict, "unbacked": unbacked if verdict == "FAIL" else []},
    }
    if verdict is None and verifier_leg is False:
        fm["delivery"]["exempt"] = True
    if diff_sha:
        fm[DIFF_SHA_KEY] = diff_sha
    if criterion is not None:
        criterion = _met_over_red_coverage(criterion, plan_path, repo_root)
        status = criterion.get("status")
        if status not in _CRITERION_STATUSES:
            raise ReverifyRefused(f"reverify-delivery: criterion status {status!r} is not one of {_CRITERION_STATUSES}")
        fm["criterion"] = _recorded_criterion(repo_root, criterion)
    if tests is not None:
        tests = attribute_at_run_base(repo_root, run_key, tests)
        status = charged_status(tests, ruled_pre_existing_ids(repo_root, run_key, tests.get("failing") or ()))
        # The re-verify workflow emits `pass-with-skips`; every reader takes the record's status as
        # the terminal verdict, so it lands as `pass` and the skip as its own field.
        skipped = status == "pass-with-skips"
        if skipped:
            status = "pass"
        if status not in _TESTS_STATUSES:
            raise ReverifyRefused(f"reverify-delivery: tests status {status!r} is not one of {_TESTS_STATUSES}")
        fm["tests"] = {
            "status": status,
            "run": tests.get("run"),
            "failed": tests.get("failed"),
            "sidecar": record_sidecar_value(repo_root, tests.get("sidecar")),
        }
        for key in ("baseline_method", "baseline", CARRIED_KEY):
            if tests.get(key) is not None:
                fm["tests"][key] = tests[key]
        if skipped or tests.get("skipped"):
            fm["tests"]["skipped"] = True
    if foreign_claims is not None:
        fm["foreign_claims"] = list(foreign_claims)
    if isinstance(judged_review, dict) and judged_review.get("record") == supersedes:
        record_final_tree_criterion(repo_root, judged_review, fm)
    target = repo_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "x", encoding="utf-8", newline="\n") as fh:
        fh.write("---\n" + yaml.safe_dump(fm, default_flow_style=False, sort_keys=False) + "---\n")
    declare_write(str(target))
    return rel.as_posix()


def settle_tests_sidecar(
    repo_root: Path,
    tests: Optional[dict],
    *,
    plan_path: Optional[str] = None,
    agent_type: Optional[str] = None,
) -> bool:
    """Write the re-run verdict into the test-runner sidecar through `record_test_verdict`
    (`test_verdict`, `target_plan`, `agent_type`). When the writer refuses (already verdicted,
    contradictory counts, foreign owner), fall back to `bind_sidecar`: binding alone, `status`
    untouched. Returns whether the sidecar was rewritten. Carried tests are never written back."""
    if not tests or tests.get(CARRIED_KEY) or tests.get("status") not in (*_TESTS_STATUSES, "pass-with-skips") or not tests.get("sidecar"):
        return False
    result = {
        "status": tests["status"],
        "tests_run": tests.get("run"),
        "tests_failed": tests.get("failed"),
        "sidecar_path": str(tests["sidecar"]),
    }
    for key in ("baseline_method", "baseline"):
        if tests.get(key) is not None:
            result[key] = tests[key]
    try:
        record_test_verdict(repo_root, result, plan_path=plan_path, agent_type=agent_type)
    except TestVerdictRefused:
        return bind_sidecar(repo_root, str(tests["sidecar"]), plan_path=plan_path, agent_type=agent_type)
    return True


def persist_delivery_sidecar(
    *,
    repo_root: Path,
    plan_path: Optional[str],
    session_id: str,
    head_sha: str,
    verdict: str,
    unbacked: List[dict],
) -> Optional[str]:
    """Write the verifier's returned verdict into a provisioned `delivery-verifier` run-report in
    the session share dir, `agent_type` and `target_plan` stamped here: the verifier has no Write
    tool. Exclusive-create per `(plan, head)`; returns the repo-relative path, or `None` when the
    result names no plan, no session id, or a segment is unsafe (no shared fallback bucket)."""
    from coordinator_core.session.machinery_paths import share_dir
    from coordinator_core.subagent_sandbox.provision_report import _build_doc_text, _sanitize_segment

    stem = _sanitize_segment(Path(plan_path).stem) if plan_path else None
    session = _sanitize_segment(session_id) if session_id else None
    if stem is None or session is None:
        return None
    now = datetime.now(timezone.utc)
    doc = _build_doc_text(
        _DELIVERY_SIDECAR_AGENT_TYPE, now.isoformat(), "run-report",
        lead_session_id=session_id, target_plan=plan_path,
    )
    split = split_frontmatter(doc)
    if split is None:
        return None
    add = {"verdict": verdict, "head_sha": head_sha, "claims_unbacked": unbacked if verdict == "FAIL" else []}
    fm_text = split.fm_text if split.fm_text.endswith("\n") else split.fm_text + "\n"
    fm_text += yaml.safe_dump(add, default_flow_style=False, sort_keys=False)
    doc = doc.replace(split.fm_text, fm_text, 1) + f"\n# Delivery verdict: {verdict}\n"
    target = Path(share_dir(str(repo_root), session)) / f"{stem}.delivery-reverify.{head_sha[:12]}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(doc)
    except FileExistsError:
        pass
    else:
        declare_write(str(target))
    return target.relative_to(repo_root).as_posix() if target.is_relative_to(repo_root) else target.as_posix()


_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def _claim_held(path: str, cwd: str) -> bool:
    """True when a live session holds a blocking (write or unknown-kind) claim on `path`, or the
    ledger cannot answer. A read-kind touch never holds."""
    from coordinator_core.session import claim_index, liveness, touch_record

    try:
        found = claim_index.lookup([path], cwd=cwd)
        claimants = found.get(path, [])
        if claim_index.UNANSWERABLE in claimants:
            return True
        kinds = (found.recorded_kind or {}).get(path, {})
        return any(
            touch_record.kind_blocks_a_peer_commit(kinds.get(sid)) and liveness.session_live(sid, cwd)
            for sid in claimants
        )
    except Exception:  # noqa: BLE001 - an unanswerable ledger must keep the claim blocking
        return True


def live_held_claims(repo_root: Path, frozen: List[Any]) -> List[str]:
    """The subset of `frozen` (`"<path> ..."` strings) whose path a live session still holds a
    blocking claim on, answered by one `claim_index.lookup` over every path. An unanswerable
    ledger returns every claim (fail closed)."""
    from coordinator_core.session import claim_index, liveness, touch_record

    claims = [str(c) for c in frozen]
    if not claims:
        return []
    cwd = str(repo_root)
    paths = sorted({c.split(" ", 1)[0] for c in claims})
    try:
        found = claim_index.lookup(paths, cwd=cwd)
        live_by_sid: Dict[str, bool] = {}
        held = set()
        for path in paths:
            claimants = found.get(path, [])
            if claim_index.UNANSWERABLE in claimants:
                return claims
            kinds = (found.recorded_kind or {}).get(path, {})
            for sid in claimants:
                if not touch_record.kind_blocks_a_peer_commit(kinds.get(sid)):
                    continue
                if sid not in live_by_sid:
                    live_by_sid[sid] = bool(liveness.session_live(sid, cwd))
                if live_by_sid[sid]:
                    held.add(path)
                    break
    except Exception:  # noqa: BLE001 - an unanswerable ledger must keep the claims blocking
        return claims
    return [c for c in claims if c.split(" ", 1)[0] in held]


def live_foreign_claims(repo_root: Path, frozen: List[Any], head_sha: str) -> List[str]:
    """The subset of `frozen` (`"<path> ..."` strings) still blocking at `head_sha`: its path is
    held by a live session, or a commit it names is not an ancestor of `head_sha`."""
    cwd = str(repo_root)
    live: List[str] = []
    for claim in frozen:
        text = str(claim)
        path = text.split(" ", 1)[0]
        if _claim_held(path, cwd):
            live.append(text)
            continue
        for sha in _SHA_RE.findall(text):
            proc = run_git(["merge-base", "--is-ancestor", sha, head_sha], cwd=cwd, timeout=30)
            if proc.returncode != 0:
                live.append(text)
                break
    return live


def _frozen_foreign_claims(repo_root: Path, record: dict) -> Optional[List[Any]]:
    prep = prep_of(repo_root, record)
    claims = prep.get("foreign_claims") if isinstance(prep, dict) else None
    return claims if isinstance(claims, list) else None


_BOOKKEEPING_GLOB = ".coordinator-local/subagent-share/*/*.review-wave-bookkeeping.md (plan_id: <plan_id>)"


def _plan_id_of(plan_path: str) -> Optional[str]:
    fm = _frontmatter(Path(plan_path))
    return str(fm["plan_id"]) if fm and fm.get("plan_id") else None


def _is_run_record(fm: Optional[Dict[str, Any]]) -> bool:
    """True for run-record frontmatter; a completion receipt carries plan keys but no delivery."""
    if not fm or fm.get("schema") == "completion-receipt":
        return False
    return any(k in fm for k in ("delivery", "prep", "commit_range", "inline_review", "review"))


def _has_reverifiable(repo_root: Path, fm: Dict[str, Any]) -> bool:
    block = load_delivery(repo_root, fm)
    if _null_slot(repo_root, fm):
        return True
    return bool(block) and (block.get("verdict") == "FAIL" or _unsettled(fm))


def _terminal_of(repo_root: Path, plan_id: str, plan_path: Optional[str]) -> Optional[tuple[str, Path]]:
    """`(terminal_sha, integration_sidecar_path)` of the run's `Inline-Review` commit; `None` when none resolves."""
    from coordinator_core.ops.review_stamp import MintRefusal, _resolve_terminal_commit

    try:
        sha, path, _data = _resolve_terminal_commit(
            repo_root, plan_id, Path(plan_path) if plan_path else None
        )
    except MintRefusal:
        return None
    return sha, path


def _trailer_record(repo_root: Path, plan_id: str, plan_path: Optional[str]) -> Optional[Path]:
    found = _terminal_of(repo_root, plan_id, plan_path)
    return found[1] if found else None


def resolve_delivery_in_force(
    repo_root: Path,
    plan_id: Optional[str],
    plan_path: Optional[str] = None,
    run_record: Optional[str] = None,
) -> tuple[Optional[Path], Optional[dict]]:
    """`(run_record_path, delivery_block)` in force for a plan: the given run record when it is
    one, else the `Inline-Review: applies <stem>` record carrying a re-verifiable delivery, else
    the plan's review-wave bookkeeping record. The block is the newest superseding verdict's,
    else the record's frozen one. `(None, None)` when nothing resolves."""
    path: Optional[Path] = None
    if run_record and run_record.strip():
        given = Path(run_record)
        given = given if given.is_absolute() else repo_root / given
        if _is_run_record(_frontmatter(given)):
            path = given
    if path is None and plan_id:
        cand = _trailer_record(repo_root, plan_id, plan_path)
        fm = _frontmatter(cand) if cand else None
        if cand is not None and fm and _has_reverifiable(repo_root, fm):
            path = cand
    if path is None:
        path = _bookkeeping_record(repo_root, plan_id)
    if path is None:
        return None, None
    block = latest_delivery_supersession(repo_root, _run_rel(repo_root, path))
    if block is None:
        fm = _frontmatter(path)
        block = load_delivery(repo_root, fm) if fm else None
    return path, block


def _bookkeeping_record(repo_root: Path, plan_id: Optional[str]) -> Optional[Path]:
    """The newest review-wave bookkeeping record for `plan_id` carrying a delivery FAIL."""
    if not plan_id:
        return None
    share = repo_root / ".coordinator-local" / "subagent-share"
    candidates = sorted(
        share.glob("*/*.review-wave-bookkeeping.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in candidates:
        fm = _frontmatter(path)
        if not fm or str(fm.get("plan_id")) != plan_id:
            continue
        block = load_delivery(repo_root, fm)
        if _null_slot(repo_root, fm) or (block and (block.get("verdict") == "FAIL" or _unsettled(fm))):
            return path
    return None


def _typed_script(script: str, agent_type_host: Optional[str]) -> str:
    """`script` with every agentType the emitting session cannot spawn substituted, or the refusal."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _receipt_session_id
    from coordinator_core.ops.dispatch_emit.emit import check_agent_types_resolve, resolve_script_agent_types
    from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

    session_id = _receipt_session_id({})
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT") or resolve_plugin_root()
    script, loaded = resolve_script_agent_types(
        script,
        session_id=session_id,
        claude_plugin_root=plugin_root,
        agent_type_host=agent_type_host,
    )
    check_agent_types_resolve(
        script,
        claude_plugin_root=plugin_root,
        agent_type_host=agent_type_host,
        loaded=loaded,
        session_id=session_id,
    )
    return script


def emit_reverify(
    *, repo_root: Path, plan_path: str, run_record: str, out_path: str, agent_type_host: Optional[str] = None
) -> dict:
    from coordinator_core.ops.dispatch_emit.emit import _AGENT_TYPE_HOST_DEGRADED
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted

    blank = not run_record.strip()
    record_file = Path(run_record)
    if not blank and not record_file.is_absolute():
        record_file = repo_root / record_file
    if not blank and record_file.is_absolute() and _is_run_record(_frontmatter(record_file)):
        owner = _repo_of_record(record_file)
        if owner != repo_root.resolve():
            repo_root = owner
    if blank or not _is_run_record(_frontmatter(record_file)):
        # Blank, or not a run record (a task .output or completion receipt): resolve from the plan.
        plan_id = _plan_id_of(plan_path)
        found = resolve_delivery_in_force(repo_root, plan_id, plan_path)[0]
        if found is None:
            glob = _BOOKKEEPING_GLOB.replace("<plan_id>", plan_id or "<plan_id>")
            what = "no run record given" if blank else f"cannot read run record {record_file}"
            raise ReverifyRefused(
                f"reverify-delivery: {what}, and no {glob} carries this plan's delivery FAIL"
            )
        record_file = found
    record, claims = prior_unbacked_claims(record_file, repo_root)
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    raw_prep = record.get("prep")
    prep = raw_prep if isinstance(raw_prep, dict) else {}
    raw_range = record.get("commit_range")
    commit_range = raw_range if isinstance(raw_range, dict) else {}
    plan_id = record.get("plan_id")
    if not plan_id:
        split = split_frontmatter(Path(plan_path).read_text(encoding="utf-8", errors="replace"))
        plan_id = read_fm_field_unquoted(split.fm_text, "plan_id") if split else None
    diff_sha = None
    if _null_slot(repo_root, record):
        terminal = _terminal_of(repo_root, str(plan_id), plan_path) if plan_id else None
        if terminal is None:
            raise ReverifyRefused(
                f"reverify-delivery: {record_file} has a null delivery slot and no Inline-Review "
                "terminal commit resolves for the plan; nothing to bind the re-run verdict to"
            )
        diff_sha = terminal[0]
    rel = _run_rel(repo_root, record_file)
    carried = _passing_tests(record)
    # Without a verifier leg a null verdict records only on passing tests, so absent ones are run.
    rerun = _tests_stale(record) or (carried is None and _verifier_agent(parse_execute_review(fragment)) is None)
    script = compose_reverify_script(
        fragment=fragment,
        stage_schemas=schemas,
        plan_path=plan_path,
        run_record_rel=rel,
        plan_id=plan_id,
        run_base_sha=prep.get("run_base_sha") or commit_range.get("base"),
        head_sha=_head_sha(repo_root),
        claims=claims,
        rerun_tests=rerun,
        carried_tests=None if rerun else carried,
        repo_root=repo_root,
        host_degraded=agent_type_host == _AGENT_TYPE_HOST_DEGRADED,
        diff_sha=diff_sha,
    )
    script = _typed_script(script, agent_type_host)
    Path(out_path).write_text(deliver_script(script), encoding="utf-8", newline="\n")
    from coordinator_core.ops.dispatch_emit.emission_receipt import _write_emission_receipt

    receipt = _write_emission_receipt(
        Path(out_path), plan_path, {}, extras={"route": "reverify-delivery", "supersedes": rel}
    )
    return {"path": out_path, "supersedes": rel, "claims": len(claims), "receipt": receipt}


_PRIME_RUN_MARKER = "prime pytest run:"
_PRIME_RUN_JUDGE_CLAUSE = (
    "\nThe plan's prime pytest command was run for you by coordinator:test-runner; its result is "
    f"appended after this brief under `{_PRIME_RUN_MARKER}`. Rule on that result and never run "
    "pytest yourself: a guard denies it to any agent but the test-runner."
)
_PRIME_RUN_PHASE = "Prime pytest run"
_PRIME_RUN_AGENT_TYPE = "coordinator:test-runner"
_PRIME_RUN_EFFORT = "low"
_PYTEST_WORD = re.compile(r"\bpytest\b")
_BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")


def _prime_pytest_commands(plan_path: str, repo_root: Optional[Path]) -> List[str]:
    """The pytest commands the plan's prime exit criterion names: `falsifier.how` when it runs
    pytest, else each backticked span of the operative criterion statement that does. Empty for a
    plan whose prime criterion is not a pytest command."""
    from coordinator_core.ops.dispatch_emit import emit

    text = _plan_text(plan_path, repo_root)
    if not text:
        return []
    found: List[str] = []
    falsifier = emit._prime_exit_criterion_falsifier(text)
    if falsifier and _PYTEST_WORD.search(falsifier["how"]):
        found.append(falsifier["how"])
    operative = resolve_operative_criterion_for_plan(plan_path, repo_root)
    statement = operative.statement if operative is not None else emit._prime_exit_criterion_statement(text)
    for span in _BACKTICK_SPAN.findall(statement or ""):
        span = " ".join(span.split())
        if _PYTEST_WORD.search(span) and span not in found:
            found.append(span)
    return found


def _prime_run_prompt(commands: List[str], head_sha: str, plan_path: str, repo_root: Optional[Path]) -> str:
    """The test-runner brief for the plan's prime pytest command(s)."""
    listed = "\n".join(f"- `{c}`" for c in commands)
    return (
        f"Run the plan's prime pytest command at HEAD {head_sha}: {plan_path}. "
        f"{_READ_NOT_CHECKOUT} "
        f"{interpreter_clause(repo_root)} "
        f"Run each of these from the repo root, as written and nothing else:\n{listed}\n"
        "Report raw evidence: status, tests_run, tests_failed, and in `summary` each failing node id "
        "with its first error line. Do not gate and do not edit. "
        "No sidecar is required: omit sidecar_path.\n"
        f"plan_path: {plan_path}"
    )


def _prime_run_schema() -> dict:
    schema = json.loads(stage_schema_literal("test_result"))
    schema["required"] = [k for k in schema["required"] if k != "sidecar_path"]
    return schema


def _rejudge_prime_run(
    plan_path: str, head_sha: str, repo_root: Optional[Path]
) -> Optional[Dict[str, Any]]:
    """The test-runner step ahead of the rejudge judge `{agent_type, effort, prompt, schema}`, or
    `None` when the plan's prime criterion names no pytest command."""
    commands = _prime_pytest_commands(plan_path, repo_root)
    if not commands:
        return None
    return {
        "agent_type": _PRIME_RUN_AGENT_TYPE,
        "effort": _PRIME_RUN_EFFORT,
        "prompt": _prime_run_prompt(commands, head_sha, plan_path, repo_root),
        "schema": _prime_run_schema(),
    }


def _rejudge_judge_kwargs(
    stage_schemas: dict,
    plan_path: str,
    run_base_sha: Optional[str],
    head_sha: str,
    repo_root: Optional[Path],
    host_degraded: bool,
    prime: Optional[Dict[str, Any]],
) -> dict:
    """The judge-call keywords the rejudge script and the Agent-tool brief both render from; `prime`
    is the one `_rejudge_prime_run` result the caller also renders its prime phase from."""
    prime_clause = _PRIME_RUN_JUDGE_CLAUSE if prime else ""
    evidence = _register_evidence(plan_path, repo_root)
    rows_clause, ledger_schema = _register_rows_demand(evidence)
    return {
        "stage_schemas": stage_schemas,
        "plan_path": plan_path,
        "run_base_sha": run_base_sha or "run_base_sha",
        "falsifier": None,
        "criterion": resolve_operative_criterion_for_plan(plan_path, repo_root),
        "prompt_head": _JUDGE_NOW_HEAD.format(head_sha=head_sha)
        + _JUDGED_FILES_PROMPT
        + rows_clause
        + prime_clause
        + owner_repo_clause(_engine_rows(plan_path, repo_root), {}),
        "host_degraded": host_degraded,
        "ledger_schema": ledger_schema,
        "evidence_path": _row_evidence_path(plan_path, repo_root),
        "evidence": evidence,
        "em_owned_rows": _em_owned_rows(plan_path, repo_root),
        "coverage_report": _coverage_report(plan_path, repo_root),
        "pm_verbatims": _plan_pm_verbatims(plan_path, repo_root),
    }


def _rejudge_ident(
    plan_id: Optional[str], head_sha: str, plan_path: str, run_base_sha: Optional[str],
    judged_review: Optional[dict] = None,
) -> dict:
    return {
        "rejudge": True, "plan_id": plan_id, "head_sha": head_sha, "plan_path": plan_path,
        "run_base_sha": run_base_sha,
        **({"review_image": judged_review} if judged_review else {}),
    }


def compose_rejudge_script(
    *,
    fragment: dict,
    stage_schemas: dict,
    plan_path: str,
    plan_id: Optional[str],
    run_base_sha: Optional[str],
    head_sha: str,
    repo_root: Optional[Path] = None,
    host_degraded: bool = False,
    judged_review: Optional[dict] = None,
) -> str:
    """A Workflow script holding the roster's criterion judge, run at HEAD, behind a test-runner
    phase when the plan's prime criterion names a pytest command (its result is appended to the
    judge prompt); its returned `criterion` is what `record` turns into a `criterion-rejudge` record."""
    review = parse_execute_review(fragment)
    prime = _rejudge_prime_run(plan_path, head_sha, repo_root)
    call = compose_criterion_judge(
        review,
        prompt_suffix_js=(
            f'"\\n\\n{_PRIME_RUN_MARKER} " + JSON.stringify(_prime)' if prime else None
        ),
        **_rejudge_judge_kwargs(
            stage_schemas, plan_path, run_base_sha, head_sha, repo_root, host_degraded, prime
        ),
    )
    if call is None:
        raise ReverifyRefused("rejudge: the review roster declares no criterion judge")
    ident = _rejudge_ident(plan_id, head_sha, plan_path, run_base_sha, judged_review)
    phases = [_js_string_literal(CRITERION_JUDGE_PHASE_TITLE)]
    prime_lines = ""
    if prime:
        prime_call = _sidecar(
            _agent_call_literal(
                prime["agent_type"],
                prime["prompt"],
                _PRIME_RUN_PHASE,
                schema=True,
                as_arrow=False,
                agent_opts={prime["agent_type"]: {"effort": prime["effort"]}},
                schema_literal=json.dumps(prime["schema"], sort_keys=True),
            ),
            plan_path,
            f"prime-{prime['agent_type']}",
        )
        phases.insert(0, _js_string_literal(_PRIME_RUN_PHASE))
        prime_lines = (
            f"  phase({_js_string_literal(_PRIME_RUN_PHASE)});\n"
            f"  const _prime = await {prime_call};\n"
        )
    return (
        "// Runs inside the Workflow runner; a top-level `return` is legal there.\n"
        "export const meta = {\n"
        "  name: 'rejudge-criterion',\n"
        "  description: 'Run only the criterion judge at HEAD over the exit criterion of the plan.',\n"
        f"  phases: [{', '.join(phases)}],\n"
        "};\n\n"
        f"{prime_lines}"
        f"  phase({_js_string_literal(CRITERION_JUDGE_PHASE_TITLE)});\n"
        f"  const _judge = await {call};\n"
        f"  return {{ reverify_delivery: {json.dumps(ident, sort_keys=True)}, "
        "criterion: _judge ? { status: _judge.status ?? null, observation: _judge.observation ?? null, "
        "register_rows: _judge.register_rows ?? null, coverage: _judge.coverage ?? null, "
        "judged_files: _judge.judged_files ?? null, ...(_judge.status === 'indeterminate' ? { "
        + ", ".join(f"{key}: _judge.{key}" for key in _OPEN_JUDGE_EVIDENCE)
        + " } : {}) } : null };\n"
    )


def recorded_unmet_criterion(
    repo_root: Path, plan_id: Optional[str], plan_path: Optional[str] = None
) -> Optional[dict]:
    """`{status, run_base_sha}` when the delivery verdict in force for a plan records its exit
    criterion `not_met` (legacy `indeterminate` reads as `not_met`; the newest superseding verdict's, else the run record's
    frozen one); `None` when nothing resolves or the criterion is not unmet."""
    path, _block = resolve_delivery_in_force(repo_root, plan_id, plan_path)
    fm = _frontmatter(path) if path else None
    if not fm:
        return None
    criterion = latest_criterion_supersession(repo_root, _run_rel(repo_root, path))
    if criterion is None:
        for holder in (fm, fm.get("inline_review"), fm.get("review")):
            block = holder.get("criterion") if isinstance(holder, dict) else None
            if isinstance(block, dict) and block.get("status"):
                criterion = block
                break
    status = _read_criterion_status(criterion.get("status")) if criterion else None
    if status != "not_met":
        return None
    prep = prep_of(repo_root, fm)
    return {"status": status, "run_base_sha": prep.get("run_base_sha") if isinstance(prep, dict) else None}


def _refuse_open_rows(plan_path: str) -> None:
    """Raise unless every spine row is `coded`, deferred (spun off, backlogged, wont_do, voided), or closed by an
    `em-discharge` or another repo's landing (`drop_em_discharged`, as in the stamp's `_not_coded_rows`)."""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        SpineReadError,
        drop_em_discharged,
        load_rows_memo,
        with_canonical_disposition,
    )

    try:
        text = Path(plan_path).read_text(encoding="utf-8", errors="replace")
        result = load_rows_memo(text)
        rows = [with_canonical_disposition(r) for r in result.rows]
    except (SpineReadError, OSError, AttributeError, TypeError) as exc:
        raise ReverifyRefused(f"rejudge: {plan_path} task spine unreadable: {exc}") from exc
    open_ids = [
        str(r.get("id")) for r in rows
        if isinstance(r, dict) and r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
    ]
    open_ids = drop_em_discharged(plan_path, text, result.rows, open_ids)
    if not rows or open_ids:
        named = ", ".join(open_ids) if open_ids else "no spine rows"
        raise ReverifyRefused(f"rejudge: {plan_path} has rows not coded: {named}")


def _hand_worked_run_base(repo_root: Path, plan_path: str, fm: Any) -> Optional[str]:
    """Where the plan's work started: its `execution_authorized_sha`, else the commit that
    added the plan file (one git read); `None` when neither resolves."""
    authorized = fm.get("execution_authorized_sha") if isinstance(fm, dict) else None
    if authorized:
        return str(authorized)
    rel = _run_rel(repo_root, Path(plan_path).resolve())
    # An untracked plan makes `git log` walk all history; the index lookup bounds that.
    if run_git(["ls-files", "--error-unmatch", "--", rel], cwd=str(repo_root), timeout=30).returncode != 0:
        return None
    proc = run_git(
        ["log", "--diff-filter=A", "--max-count=1", "--format=%H", "--", rel],
        cwd=str(repo_root), timeout=30,
    )
    sha = proc.stdout.strip() if proc.returncode == 0 else ""
    return sha or None


def _register_gate_demotes(repo_root: Path, plan_path: str, criterion: dict) -> bool:
    """True when `register_gate.register_gate` would demote this met stamp criterion to
    `not_met`; the gate runs on a copy, so nothing is written."""
    from coordinator_core.ops.dispatch_emit.register_gate import register_gate

    try:
        plan_rel = Path(plan_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return False
    return register_gate(repo_root, plan_rel, {"criterion": dict(criterion)}) is not None


def _rejudge_subject(repo_root: Path, plan_path: str) -> "tuple[Optional[str], Optional[str]]":
    """`(plan_id, run_base_sha)` of a plan eligible for a criterion rejudge; raises
    `ReverifyRefused` for one that is not."""
    text = Path(plan_path).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    split = split_frontmatter(text)
    try:
        fm = (yaml.safe_load(split.fm_text) or {}) if split else {}
    except yaml.YAMLError:
        fm = {}
    stamp = fm.get("review_stamp") if isinstance(fm, dict) else None
    criterion = stamp.get("criterion") if isinstance(stamp, dict) else None
    plan_id = str(fm.get("plan_id") or "") or None if isinstance(fm, dict) else None
    if isinstance(criterion, dict) and (
        criterion.get("status") != "met" or _register_gate_demotes(repo_root, plan_path, criterion)
    ):
        run_base_sha = stamp.get("run_base_sha")
    else:
        recorded = recorded_unmet_criterion(repo_root, plan_id, plan_path)
        if recorded is not None:
            run_base_sha = recorded.get("run_base_sha")
        elif stamp is None:
            _refuse_open_rows(plan_path)
            run_base_sha = _hand_worked_run_base(repo_root, plan_path, fm)
        else:
            raise ReverifyRefused(
                f"rejudge: {plan_path} carries no unmet review_stamp criterion and no recorded "
                "delivery verdict with an unmet exit criterion to re-judge"
            )
    return plan_id, run_base_sha


def _rejudge_review(repo_root: Path, plan_id: Optional[str], review_record: Optional[str]) -> Optional[dict]:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.emission_receipt import _receipt_session_id
    from coordinator_core.ops.review_mint.wave_bookkeeping import review_wave_bookkeeping_stem

    if review_record is None:
        session = _receipt_session_id({})
        if not plan_id or not session or not safe_id(session):
            return None
        stem = review_wave_bookkeeping_stem(plan_id, session)
        relative = f".coordinator-local/subagent-share/{session}/{stem}.md"
    else:
        relative = repo_rel(repo_root, review_record)
    binding = review_image(repo_root, relative)
    fm = _frontmatter(repo_root / binding["record"]) if binding else None
    if not fm or fm.get("plan_id") != plan_id:
        if review_record is not None:
            raise ReverifyRefused("rejudge: review record is missing or belongs to another plan")
        return None
    return binding


def emit_rejudge_brief(
    *, repo_root: Path, plan_path: str, agent_type_host: Optional[str] = None, review_record: Optional[str] = None
) -> dict:
    """The criterion judge as an Agent-tool brief `{agent_type, model, prompt, schema, ident}`,
    under the refusals `emit_rejudge` applies; writes nothing and fires nothing. Its prompt and
    schema are the ones the rejudge script embeds. A plan whose prime criterion names a pytest
    command adds `prime_run` `{agent_type, prompt, schema, judge_prompt_suffix}`: run it first and
    append its result to the judge prompt behind `judge_prompt_suffix`."""
    from coordinator_core.ops.dispatch_emit.emit import _AGENT_TYPE_HOST_DEGRADED
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN

    plan_id, run_base_sha = _rejudge_subject(repo_root, plan_path)
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    head_sha = _head_sha(repo_root)
    prime = _rejudge_prime_run(plan_path, head_sha, repo_root)
    parts = criterion_judge_parts(
        parse_execute_review(fragment),
        **_rejudge_judge_kwargs(
            schemas, plan_path, run_base_sha, head_sha, repo_root,
            agent_type_host == _AGENT_TYPE_HOST_DEGRADED, prime,
        ),
    )
    if parts is None:
        raise ReverifyRefused("rejudge: the review roster declares no criterion judge")
    brief = {
        "agent_type": parts.agent_type,
        "model": parts.model,
        "prompt": parts.prompt,
        "schema": parts.schema,
        "ident": _rejudge_ident(plan_id, head_sha, plan_path, run_base_sha,
                                _rejudge_review(repo_root, plan_id, review_record)),
    }
    if prime is not None:
        brief["prime_run"] = {
            "agent_type": prime["agent_type"],
            "prompt": prime["prompt"],
            "schema": prime["schema"],
            "judge_prompt_suffix": f"\n\n{_PRIME_RUN_MARKER} <the prime_run agent's result as JSON>",
        }
    return brief


def emit_rejudge(
    *, repo_root: Path, plan_path: str, out_path: str, agent_type_host: Optional[str] = None,
    review_record: Optional[str] = None,
) -> dict:
    """Emit the judge-only script for a plan whose `review_stamp` records an unmet criterion,
    whose delivery verdict records one, or that carries no `review_stamp` and has every row coded."""
    from coordinator_core.ops.dispatch_emit.emit import _AGENT_TYPE_HOST_DEGRADED
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs, _write_emission_receipt
    from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN

    plan_id, run_base_sha = _rejudge_subject(repo_root, plan_path)
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    script = compose_rejudge_script(
        fragment=fragment,
        stage_schemas=schemas,
        plan_path=plan_path,
        plan_id=plan_id,
        run_base_sha=run_base_sha,
        head_sha=_head_sha(repo_root),
        repo_root=repo_root,
        host_degraded=agent_type_host == _AGENT_TYPE_HOST_DEGRADED,
        judged_review=_rejudge_review(repo_root, plan_id, review_record),
    )
    script = _typed_script(script, agent_type_host)
    Path(out_path).write_text(deliver_script(script), encoding="utf-8", newline="\n")
    receipt = _write_emission_receipt(Path(out_path), plan_path, {}, extras={"route": "rejudge-criterion"})
    return {"path": out_path, "receipt": receipt}


def record_criterion_rejudge(
    *,
    repo_root: Path,
    plan_id: Optional[str],
    head_sha: str,
    criterion: Optional[dict],
    session_id: str = "",
    run_base_sha: Optional[str] = None,
    plan_path: Optional[str] = None,
    judged_review: Optional[dict] = None,
) -> str:
    """Exclusive-create the `criterion-rejudge` record from the judge's returned `criterion`;
    returns its repo-relative path. Carries no delivery block, so delivery supersession
    never reads it. A `met` over a red coverage lands as `not_met`."""
    if criterion:
        criterion = _met_over_red_coverage(criterion, plan_path, repo_root)
    status = (criterion or {}).get("status")
    if not plan_id or status not in _REJUDGE_STATUSES:
        raise ReverifyRefused(
            f"rejudge: needs a plan_id and a criterion status in {_REJUDGE_STATUSES}, got {status!r}"
        )
    try:
        judged_head = _head_sha(repo_root)
    except ReverifyRefused:
        judged_head = head_sha
    now = datetime.now(timezone.utc)
    stem = verdict_subject_stem(plan_id)
    rel = VERDICT_DIR / now.strftime("%Y-%m") / f"{stem}.rejudge.{now.strftime('%Y%m%dT%H%M%S%fZ')}.md"
    fm = {
        "kind": REJUDGE_KIND,
        "plan_id": plan_id,
        "head_sha": judged_head,
        "emitted_head_sha": head_sha,
        "run_base_sha": run_base_sha,
        "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "session_id": session_id,
        "criterion": _recorded_criterion(repo_root, criterion),
    }
    if isinstance(judged_review, dict) and isinstance(record := judged_review.get("record"), str):
        current = review_image(repo_root, record)
        review = _frontmatter(repo_root / current["record"]) if current == judged_review else None
        if review and review.get("plan_id") == plan_id:
            record_final_tree_criterion(repo_root, judged_review, fm)
    target = repo_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "x", encoding="utf-8", newline="\n") as fh:
        fh.write("---\n" + yaml.safe_dump(fm, default_flow_style=False, sort_keys=False) + "---\n")
    declare_write(str(target))
    return rel.as_posix()


def _unwrap_task_output(result: Any) -> dict:
    """The result inside a Workflow task-output wrapper (`result`/`output`/`return_value`,
    possibly JSON text); anything else raises."""
    if isinstance(result, dict):
        for key in ("result", "output", "return_value", "returnValue"):
            inner = result.get(key)
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    continue
            if isinstance(inner, dict) and "reverify_delivery" in inner:
                return inner
    raise ValueError("result carries no reverify_delivery payload, bare or in a task-output wrapper")


def _em_owned_rows(plan_path: str, repo_root: Optional[Path]) -> List[str]:
    """The plan's EM-owned rows as the emit run saw them; empty when the spine cannot be read,
    since a re-verify must still run against a plan whose spine has since changed shape."""
    from coordinator_core.ops.dispatch_emit.spine_read import em_owned_rows, read_spine

    plan_file = Path(plan_path)
    if not plan_file.is_absolute() and repo_root is not None:
        plan_file = Path(repo_root) / plan_file
    exclusions: list = []
    try:
        read_spine(plan_file, exclusions=exclusions, schema_preflight=False)
    except Exception:
        return []
    return em_owned_rows(exclusions)


def _owner_gate_rows(plan_path: str, repo_root: Optional[Path]) -> List[dict]:
    """``{id, owner_repo, closure_key?}`` for each uncleared execution-blocking ``external_gate``
    entry naming an ``owner_repo``, row-level or frontmatter; empty when the spine is unreadable."""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        _frontmatter_external_gates,
        _has_uncleared_execution_gate,
        load_rows_memo,
    )

    plan_file = Path(plan_path)
    if not plan_file.is_absolute() and repo_root is not None:
        plan_file = Path(repo_root) / plan_file
    try:
        source = plan_file.read_text(encoding="utf-8")
        raw_rows = list(load_rows_memo(source).rows)
        row_ids = {r.get("id") for r in raw_rows if isinstance(r.get("id"), str)}
        fm_gates = _frontmatter_external_gates(source, row_ids)
    except Exception:
        return []
    out: List[dict] = []
    for raw in raw_rows:
        row_id = raw.get("id")
        own = raw.get("external_gate")
        entries = list(own) if isinstance(own, list) else []
        entries.extend(fm_gates.get(row_id, ()))
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("owner_repo"):
                continue
            if not _has_uncleared_execution_gate({"external_gate": [entry]}):
                continue
            item = {"id": row_id, "owner_repo": entry["owner_repo"]}
            if entry.get("closure_key"):
                item["closure_key"] = str(entry["closure_key"])
            out.append(item)
    return out


def _engine_rows(plan_path: str, repo_root: Optional[Path]) -> List[dict]:
    """Engine-plane rows of the plan at `plan_path` (its raw spine rows, its sizing's register
    rows, its evidence sidecar; `repo_root` as cwd), minus rows on the gated owner path; empty
    when the plan is unreadable."""
    from coordinator_core.ops.dispatch_emit.engine_owned_rows import engine_owner_rows
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    plan_file = Path(plan_path)
    if not plan_file.is_absolute() and repo_root is not None:
        plan_file = Path(repo_root) / plan_file
    try:
        raw_rows = [r for r in load_rows_memo(plan_file.read_text(encoding="utf-8")).rows if isinstance(r, dict)]
    except Exception:
        return []
    gated = {g["id"] for g in _owner_gate_rows(plan_path, repo_root)}
    raw_rows = [r for r in raw_rows if r.get("id") not in gated]
    evidence = _register_evidence(plan_path, repo_root)
    evidence_rel = _row_evidence_path(plan_path, repo_root)
    evidence_text = ""
    if evidence_rel:
        evidence_file = Path(evidence_rel)
        if not evidence_file.is_absolute() and repo_root is not None:
            evidence_file = Path(repo_root) / evidence_file
        try:
            evidence_text = evidence_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            evidence_text = ""
    cwd = repo_root if repo_root is not None else _repo_of_cwd()
    return engine_owner_rows(raw_rows, list(evidence.rows) if evidence else [], evidence_text, cwd)


def _repo_of_record(record: Path) -> Path:
    """The repo owning a run record: the parent of its `.coordinator-local` (or `.git`) ancestor;
    the checkout enclosing the cwd when the record sits under neither."""
    start = record.resolve()
    for parent in start.parents:
        if parent.name == ".coordinator-local" or (parent / ".git").exists():
            return parent.parent if parent.name == ".coordinator-local" else parent
    return _repo_of_cwd()


def _repo_of_cwd() -> Path:
    """The checkout enclosing the cwd; the cwd itself outside any. A verdict written relative to
    a subdirectory lands where `review-stamp mint` never reads it."""
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / ".git").exists():
            return candidate
    return cwd


def _json_arg(raw: str) -> dict:
    """A JSON object given inline or as a file path."""
    if not raw.lstrip().startswith("{"):
        raw = Path(raw).read_text(encoding="utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def admit_slot(run: str, peak_gib: float, session_id: str = "", host: Any = None, **wait_kw: Any) -> dict:
    """Admit a reverify pytest batch declared at `peak_gib` through `admit_before_spawn`: a memory
    HOLD over the slot threshold waits for the Group EM's grant. Returns `{"admitted", "reason"}`."""
    from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn

    admission = admit_before_spawn(run, peak_gib, host=host, wait_kw=wait_kw, session_id=session_id)
    return {"admitted": admission.admitted, "reason": admission.reason}


def main(argv: "Optional[list[str]]" = None) -> int:
    parser = argparse.ArgumentParser(prog="reverify-delivery")
    sub = parser.add_subparsers(dest="cmd", required=True)
    adm = sub.add_parser("admit", help="request a Group EM memory slot for one pytest batch; exit 3 if denied")
    adm.add_argument("--run", required=True)
    adm.add_argument("--peak-gib", type=float, required=True)
    rec = sub.add_parser("record", help="write the superseding delivery-verdict from the Workflow result")
    rec.add_argument("--run-record", default=None, help="required except for a judge-only rejudge result")
    rec.add_argument("--result-json", default=None, help="the Workflow's returned JSON, or a path to it")
    rec.add_argument(
        "--judge-json", default=None,
        help="an Agent-dispatched criterion judge's returned JSON, or a path to it; needs --ident",
    )
    rec.add_argument(
        "--ident", default=None,
        help="the `ident` of `emit-dispatch-workflow --rejudge --as-agent-brief` (or the whole brief), "
        "as JSON or a path to it",
    )
    rec.add_argument("--repo-root", default=None)
    rec.add_argument("--session-id", default="")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.cmd == "admit":
        result = admit_slot(args.run, args.peak_gib, timeout_s=_ADMIT_SLOT_WAIT_S)
        print(f"{'ADMITTED' if result['admitted'] else 'DENIED'} reason={result['reason']}")
        return 0 if result["admitted"] else 3
    try:
        if args.judge_json is not None:
            if args.result_json is not None or args.run_record or args.ident is None:
                raise ValueError("--judge-json takes --ident and excludes --result-json and --run-record")
            ident = _json_arg(args.ident)
            ident = ident.get("ident", ident)
            if not ident.get("rejudge"):
                raise ValueError("--ident is not a rejudge ident")
            judged = _json_arg(args.judge_json)
            print(record_criterion_rejudge(
                repo_root=Path(args.repo_root) if args.repo_root else _repo_of_cwd(),
                plan_id=ident.get("plan_id"),
                head_sha=ident["head_sha"],
                criterion={
                    key: judged[key]
                    for key in ("status", "observation", "register_rows", "coverage", "judged_files", *_OPEN_JUDGE_EVIDENCE)
                    if key in judged
                },
                session_id=args.session_id,
                run_base_sha=ident.get("run_base_sha"),
                plan_path=ident.get("plan_path"),
                judged_review=ident.get("review_image"),
            ))
            return 0
        if args.result_json is None:
            raise ValueError("--result-json or --judge-json is required")
        result = _json_arg(args.result_json)
        if "reverify_delivery" not in result:
            result = _unwrap_task_output(result)
        ident = result["reverify_delivery"]
        if ident.get("rejudge"):
            print(record_criterion_rejudge(
                repo_root=Path(args.repo_root) if args.repo_root else _repo_of_cwd(),
                plan_id=ident.get("plan_id"),
                head_sha=ident["head_sha"],
                criterion=result.get("criterion"),
                session_id=args.session_id,
                run_base_sha=ident.get("run_base_sha"),
                plan_path=ident.get("plan_path"),
                judged_review=ident.get("review_image"),
            ))
            return 0
        if not args.run_record:
            raise ValueError("--run-record is required for a delivery re-verify result")
        repo_root = Path(args.repo_root) if args.repo_root else _repo_of_record(Path(args.run_record))
        run_record = _frontmatter(Path(args.run_record)) or {}
        frozen = _frozen_foreign_claims(repo_root, run_record)
        rel = record_delivery_verdict(
            repo_root=repo_root,
            supersedes=_run_rel(repo_root, Path(args.run_record)),
            plan_id=ident.get("plan_id"),
            head_sha=ident["head_sha"],
            verdict=result.get("verdict"),
            unbacked=result.get("claims_unbacked") or [],
            session_id=args.session_id,
            criterion=result.get("criterion") or None,
            tests=result.get("tests") or None,
            foreign_claims=live_foreign_claims(repo_root, frozen or [], ident["head_sha"]),
            run_key=next((run_record[k] for k in ("run_id", "run_key") if isinstance(run_record.get(k), str)), None),
            diff_sha=ident.get("diff_sha"),
            plan_path=ident.get("plan_path"),
            judged_review=ident.get("review_image"),
            verifier_leg=ident.get("verifier_leg"),
        )
        settle_tests_sidecar(
            repo_root,
            result.get("tests") or None,
            plan_path=ident.get("plan_path"),
            agent_type=ident.get("tests_agent_type"),
        )
        if result.get("verdict") is not None:
            sidecar_verdict, sidecar_unbacked = wiring_downgrade(
                repo_root, ident.get("plan_path"), result["verdict"], result.get("claims_unbacked") or []
            )
            persist_delivery_sidecar(
                repo_root=repo_root,
                plan_path=ident.get("plan_path"),
                session_id=args.session_id,
                head_sha=ident["head_sha"],
                verdict=sidecar_verdict,
                unbacked=sidecar_unbacked,
            )
    except (OSError, ValueError, KeyError) as exc:
        print(f"reverify-delivery: {exc}", file=sys.stderr)
        return 1
    print(rel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
