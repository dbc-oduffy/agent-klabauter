"""Params parsing and refusal gates for dispatch.terminal_commit: halted params, budget, tests-not-run, landing integrity, dirt."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Sequence, Optional
from coordinator_core.git.run import run_git
from coordinator_core.ops.review_test_blocker import TEST_BLOCKER
from coordinator_core.ops.dispatch_emit import review_floor
from coordinator_core.ops.dispatch_emit.requirements_ledger import has_explicit_owed_by
from coordinator_core.ops.dispatch_emit.ledger_recovery import RECOVERY_WITHHELD_PARAM
from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY, REFUSED_OUTSIDE_SELECTED_ROWS
from coordinator_core.ops.dispatch_emit.write_baseline import (
    prior_pass_written as _prior_pass_written,
    pre_existing_dirt as _pre_existing_dirt_paths,
    NO_CHANGE_REFUSAL,
    DIRTY_BEFORE_RUN_KEY,
    MEANT_TO_LAND_KEY,
    unwritten as _unwritten_paths,
)
from coordinator_core.ops.dispatch_emit.commit_request import plan_deliverable_id, CommitRequest
from coordinator_core.ops.dispatch_emit.worktree_snapshot import read_rel as _read_rel

from coordinator_core.ops.dispatch_emit.terminal_commit_closeout import _cited_sizing
from coordinator_core.ops.dispatch_emit.terminal_commit_checkpoints import _plan_checkpoint_touched
from coordinator_core.ops.dispatch_emit.terminal_commit_review import (
    _delivery_not_rostered,
    _review_recorded_edits,
)


def _launcher_run_digest(data: dict, path_raw: str, run_id: Optional[str]) -> dict:
    """The child digest a launcher envelope `{parent_id, runs: [{run_id, status, result|error}]}` holds for ``run_id``.

    ``run_id`` may be omitted only when the envelope holds exactly one run.
    """
    runs = [r for r in data["runs"] if isinstance(r, dict)]
    ids = [r.get("run_id") for r in runs]
    if run_id is None:
        if len(runs) != 1:
            raise ValueError(
                f"{path_raw!r} is a launcher envelope of {len(runs)} runs {ids}: pass params.run_id to select one"
            )
        chosen = runs[0]
    else:
        matches = [r for r in runs if r.get("run_id") == run_id]
        if len(matches) != 1:
            raise ValueError(f"{path_raw!r} is a launcher envelope with no single run {run_id!r}; runs: {ids}")
        chosen = matches[0]
    result = chosen.get("result")
    if chosen.get("status") != "ok" or not isinstance(result, dict):
        raise ValueError(
            f"{path_raw!r} launcher run {chosen.get('run_id')!r} has status {chosen.get('status')!r}, "
            f"no digest: {chosen.get('error')!r}"
        )
    return result


def _xs_zero_slice_review(digest: dict) -> Optional[dict]:
    """The zero-slice `inline_review` of an XS digest whose review never ran, else ``None``.

    A docs/state-only XS run skips review by design (`_reviewWave = []`; a code-editing one runs or
    halts `review-floor`, and `_review_floor_note` records this empty form for it), but a digest composed with an
    integration stage derives `inline_review` from that stage's result and so carries null;
    the bookkeeping-stem form below is what the same run emits without one.
    """
    review = digest.get("review")
    run_id = digest.get("run_id")
    if (
        digest.get("arm") != "xs"
        or not isinstance(run_id, str)
        or not run_id
        or not isinstance(review, dict)
        or review.get("wave") != []
        or any(review.get(k) is not None for k in ("prep", "delivery", "integration"))
    ):
        return None
    from coordinator_core.ops.review_mint.wave_bookkeeping import review_wave_bookkeeping_stem

    return {
        "integration_stem": review_wave_bookkeeping_stem(run_id, None),
        "slices": 0,
        "fixes": 0,
        "wave_sidecar_paths": [],
        "wave_reviews": [],
        "prep": None,
        "delivery": None,
        "wave_not_run": [],
    }


def _halted_commit_params(digest: dict) -> Optional[dict]:
    """The `dispatch.terminal_commit` params of an XS digest that halted AT commit, else ``None``.

    Such a digest's `next_action` is `revise_and_refire` and carries no commit params; the run's
    script sits at its fixed scratch path and the ledger, incomplete ids and zero-slice review
    are in the digest itself.
    """
    halted = digest.get("halted_by")
    run_id = digest.get("run_id")
    review = _xs_zero_slice_review(digest)
    ledger = digest.get("ledger")
    items = ledger.get("items") if isinstance(ledger, dict) else None
    if (
        review is None
        or not isinstance(halted, dict)
        or halted.get("halted") != "commit"
        or not isinstance(items, list)
    ):
        return None
    return {
        **_halt_commit_base(digest, items),
        "inline_review": review,
        "arm": "xs",
    }


def _halt_commit_base(digest: dict, items: list) -> dict:
    """The params every halted-run commit shares: unfinished rows, script path, no holds, ledger verdict."""
    keep = ("id", "status", "essential", "wired", "superseded_by", "withheld_by", "post_commit_acts",
            "met_by", "root_read", "remaining", "gaps_closed")
    incomplete = digest.get("incomplete")
    return {
        "incomplete_chunks": [c for c in incomplete if isinstance(c, str)] if isinstance(incomplete, list) else [],
        "script_path": f"scratch/warp/{digest.get('run_id')}.workflow.mjs",
        "held": [],
        "ledger_verdict": {
            "items": [
                {
                    "essential": True, **{k: i[k] for k in keep if k in i},
                    **({"owed_by": i["owed_by"],
                        **({"status": "not_met"} if i.get("status") in ("met", "post_commit") else {})}
                       if has_explicit_owed_by(i) else {}),
                }
                for i in items if isinstance(i, dict)
            ]
        },
    }


def _posix_id(node_id: object) -> str:
    s = str(node_id).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _review_halt_commit_params(digest: dict, repo_root: Optional[Path] = None) -> Optional[dict]:
    """The `dispatch.terminal_commit` params of a digest halted `review_blocked`/`failing_test`, else ``None``.

    Every failing id is classified through `checkpoint_reds`: red at run_base is membership in the
    review `test` return's `pre_existing` list (`digest.review.reverify`), anything else is
    `introduced` and mints a fix row under ``repo_root``. The commit proceeds either way: `message`
    carries the commit-lines block and `doc_paths` the minted rows, so the committed ref holds them.
    With an introduced red and no ``repo_root`` there is nowhere to mint, so the result is ``None``.
    An unfinished row stays in `incomplete_chunks`, so it is not landed. The inline review mirrors
    the wave-bookkeeping form `wake_digest` emits, from the review stage returns the digest carries.
    """
    halted = digest.get("halted_by")
    run_id = digest.get("run_id")
    review = digest.get("review")
    ledger = digest.get("ledger")
    items = ledger.get("items") if isinstance(ledger, dict) else None
    if (
        not isinstance(halted, dict)
        or halted.get("halted") != "review_blocked"
        or halted.get("blocker") != TEST_BLOCKER
        or not isinstance(run_id, str)
        or not run_id
        or not isinstance(review, dict)
        or not isinstance(items, list)
    ):
        return None
    failing = halted.get("failing")
    reverify = review.get("reverify")
    if not isinstance(failing, list) or not failing or not isinstance(reverify, dict):
        return None
    pre_existing = reverify.get("pre_existing")
    if not isinstance(pre_existing, list):
        return None
    from coordinator_core.ops.dispatch_emit import checkpoint_reds

    classified = checkpoint_reds.classify(
        [_posix_id(n) for n in failing], [_posix_id(n) for n in pre_existing]
    )
    introduced = [c["id"] for c in classified if c["class"] == checkpoint_reds.INTRODUCED]
    rows: list = []
    if introduced:
        if repo_root is None:
            return None
        try:
            rows = checkpoint_reds.mint_fix_rows(repo_root, run_id, introduced)
        except OSError:
            return None
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import REVERIFY_KEY
    from coordinator_core.ops.review_mint.wave_bookkeeping import review_wave_bookkeeping_stem

    wave = review.get("wave")
    wave = [w for w in wave if isinstance(w, dict)] if isinstance(wave, list) else []
    prep = review.get("prep") if isinstance(review.get("prep"), dict) else None
    delivery = review.get("delivery") if isinstance(review.get("delivery"), dict) else None
    status = reverify.get("status_after")
    inline_review = {
        "integration_stem": review_wave_bookkeeping_stem(run_id, None),
        "slices": len(wave),
        "fixes": sum(int(w.get("applied") or 0) for w in wave),
        "prep_sidecar": prep.get("sidecar_path") if prep else None,
        "plan_id": run_id,
        "wave_sidecar_paths": [w["sidecar_path"] for w in wave if w.get("sidecar_path")],
        "wave_reviews": [
            {"agent_type": w.get("agent_type"), "sidecar_path": w["sidecar_path"], "verdict": w.get("verdict")}
            for w in wave if w.get("sidecar_path")
        ],
        "prep": None if prep is None else {
            "run_base_sha": prep.get("run_base_sha"),
            "product_files": prep.get("product_files"),
            "foreign_claims": prep.get("foreign_claims") or [],
            "slice_files": [f for s in (prep.get("slices") or []) if isinstance(s, dict) for f in (s.get("files") or [])],
        },
        "delivery": None if delivery is None else {
            "verdict": delivery.get("verdict"),
            "product_files": delivery.get("product_files"),
            "claims_unbacked": len(delivery.get("claims_unbacked") or []),
            "unbacked": [
                {"claim": c.get("claim"), "anchor": c.get("anchor")}
                for c in (delivery.get("claims_unbacked") or []) if isinstance(c, dict)
            ],
        },
        "wave_not_run": [],
        "tests": {"status": status, "skipped": [], "run": None, "failed": None, "sidecar": None},
        REVERIFY_KEY: {
            "status_before": reverify.get("status_before"),
            "status_after": status,
            "reverify_error": reverify.get("reverify_error"),
            "failing": reverify.get("failing") or [],
            "pre_existing": pre_existing,
            "foreign": reverify.get("foreign") or [],
            "reverted": [
                {"path": v.get("path"), "tests": v.get("tests") or []}
                for v in (reverify.get("reverted") or []) if isinstance(v, dict)
            ],
        },
    }
    block = checkpoint_reds.commit_lines(classified, [r["id"] for r in rows])
    return {
        **_halt_commit_base(digest, items),
        "inline_review": inline_review,
        "message": block,
        **({"doc_paths": [r["path"] for r in rows]} if rows else {}),
    }


def _params_from_task_output(path_raw: str, run_id: Optional[str] = None, repo_root: Optional[Path] = None) -> dict:
    """`next_action.params` out of a Workflow task-output file, bare or `{summary, logs, result}`-wrapped.

    Same envelope unwrap as `land-wave.py :: _wave_result`: a dict `result` is the digest. A
    launcher envelope (`result.runs`) yields the digest of the run ``run_id`` selects. An XS digest
    whose `inline_review` is null gets the zero-slice form (`_xs_zero_slice_review`).
    Raises ValueError naming the file when no `next_action.params` dict is found.
    """
    path = Path(path_raw)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read params.task_output_path {path_raw!r}: {exc}") from exc
    if isinstance(data, dict) and "next_action" not in data and isinstance(data.get("result"), dict):
        data = data["result"]
    if isinstance(data, dict) and "next_action" not in data and isinstance(data.get("runs"), list):
        data = _launcher_run_digest(data, path_raw, run_id)
    action = data.get("next_action") if isinstance(data, dict) else None
    found = action.get("params") if isinstance(action, dict) else None
    if not isinstance(found, dict):
        raise ValueError(
            f"{path_raw!r} carries no next_action.params: neither a digest nor a "
            "task-output envelope wrapping one"
        )
    if action.get("kind") == "revise_and_refire":
        recovered = _halted_commit_params(data)
        if recovered is not None:
            return recovered
    if action.get("kind") in ("revise_and_refire", "terminal_commit"):
        recovered = _review_halt_commit_params(data, repo_root)
        if recovered is not None:
            return recovered
    if found.get("inline_review") is None and action.get("kind") == "terminal_commit":
        synthesized = _xs_zero_slice_review(data)
        if synthesized is not None:
            found = {**found, "inline_review": synthesized}
    if isinstance(data, dict) and isinstance(data.get("arm"), str) and "arm" not in found:
        found = {**found, "arm": data["arm"]}
    return found


def _anchor_request(worktree_root: Path, params: dict, inline_review: Optional[dict]) -> Optional[CommitRequest]:
    """The zero-chunk request for a marker-less run whose review delivered PASS
    with no product file: it still owes the plan a fresh `Inline-Review`
    commit for `review_stamp` to anchor on. ``None`` for any other shape."""
    plan_rel = params.get("plan_path")
    if not isinstance(plan_rel, str) or not isinstance(inline_review, dict):
        return None
    delivery = inline_review.get("delivery")
    if _delivery_not_rostered(inline_review):
        delivery = inline_review.get("prep")
    elif not isinstance(delivery, dict) or delivery.get("verdict") != "PASS":
        return None
    if not isinstance(delivery, dict):
        return None
    files = delivery.get("product_files")
    if isinstance(files, bool) or not isinstance(files, int) or files != 0:
        return None
    plan_text = _read_rel(worktree_root, plan_rel)
    if plan_text is None:
        return None
    return CommitRequest(
        chunks=(), plan_path=plan_rel, deliverable_id=plan_deliverable_id(plan_text)
    )


def _new_file_rows(worktree_root: Path, absent: list, skip=None) -> Optional[list]:
    """`(added, 0, path)` rows for the untracked paths among ``absent``: one `ls-files --others`
    spawn, each file one row, its lines counted in-process (a NUL byte in the head means binary,
    zero lines). ``skip(rel)`` true leaves a path unread and unpriced. None when git could not
    answer."""
    listed = run_git(
        ["-C", str(worktree_root), "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "--", *absent]
    )
    if not listed.ok:
        return None
    rows = []
    for rel in listed.stdout.splitlines():
        if skip is not None and skip(rel):
            continue
        try:
            data = (worktree_root / rel).read_bytes()
        except OSError:
            data = b""
        lines = 0 if b"\0" in data[:8000] else data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        rows.append((lines, 0, rel))
    return rows


def _run_arm(worktree_root: Path, params: dict, request: CommitRequest) -> Optional[str]:
    """The run's arm: ``params['arm']`` (stamped from the digest), else the arm of the sizing the
    plan cites; None when neither resolves."""
    arm = params.get("arm")
    if isinstance(arm, str) and arm:
        return arm
    sizing = _cited_sizing(worktree_root, request.plan_path)
    if not sizing:
        return None
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, load_sizing, resolve_arm

    try:
        return resolve_arm(load_sizing(worktree_root, sizing))
    except (SizingFireRefused, OSError, ValueError, KeyError):
        return None


def _peer_adjusted_rows(
    worktree_root: Path, base: str, rows: list, request: CommitRequest
) -> Optional[list]:
    """``rows`` with each path a peer run committed ahead of this run's own work re-measured from
    that peer commit (``peer_path_bases``): one `git log` spawn, plus one numstat per distinct peer
    base. None when a re-measure fails. ``rows`` are already limited to the run's own paths."""
    from coordinator_core.ops.review_peer_bases import peer_path_bases

    plan_text = _read_rel(worktree_root, request.plan_path) if request.plan_path else None
    bases = peer_path_bases(
        worktree_root, base, None, [r[2] for r in rows], request.session_id or "",
        plan_deliverable_id(plan_text) if plan_text else None,
    )
    if not bases:
        return rows
    from coordinator_core.ops.dispatch_emit import xs_diff_budget

    out = [r for r in rows if r[2] not in bases]
    by_base: dict = {}
    for path, sha in bases.items():
        by_base.setdefault(sha, []).append(path)
    for sha, group in by_base.items():
        stat = run_git(
            ["-C", str(worktree_root), "--literal-pathspecs", "diff", "--numstat", "--no-renames", sha, "--", *group]
        )
        if not stat.ok:
            return None
        out.extend(xs_diff_budget.parse_numstat(stat.stdout))
    return out


def _latest_published_run_commit(worktree_root: Path, base: str, run_id: str) -> Optional[str]:
    """The newest commit in ``base..HEAD`` whose message carries this run's ``Run-Id:`` or
    ``Checkpoint-Run-Id:`` trailer (published run-owned work), else None. One `git log` spawn. A
    commit without the run's trailer never qualifies, so an unrelated commit cannot move the base."""
    if not run_id:
        return None
    from coordinator_core.ops.dispatch_emit import terminal_commit as _tc

    pattern = f"^(Checkpoint-)?Run-Id:[[:space:]]*{re.escape(run_id)}[[:space:]]*$"
    proc = _tc.run_git(
        ["-C", str(worktree_root), "log", "-1", "--format=%H", "-E", f"--grep={pattern}", f"{base}..HEAD"]
    )
    sha = proc.stdout.strip() if proc.ok else ""
    return sha or None


def _xs_over_budget_refusal(
    worktree_root: Path, params: dict, run_id: str, request: CommitRequest
) -> Optional[dict]:
    """The S-arm resize marker (``resize_arm``) when an XS-arm run's own diff against its measure
    base exceeds the XS budget, the ``xs-over-budget`` refusal when it cannot be measured, else None.
    Any other arm pays nothing.

    The measure base is the newest commit carrying this run's ``Run-Id:`` trailer (published
    run-owned work) between the run base and HEAD, else the run base.

    The measure is the chunks' declared paths and prefixes only (the pathspec on both git
    spawns), less bookkeeping paths, the plan and cited sizing, paths a live peer holds, and
    peer-committed hunks. An arm that cannot be resolved is not gated. A peer's commits or dirt
    elsewhere in the tree never count.

    Trap: `git diff <base>` is blind to untracked files, so an `ls-files --others` over the same
    pathspec prices them. An undeclared write is not measured.
    """
    from coordinator_core.ops.dispatch_emit import landing_integrity as _li
    from coordinator_core.ops.dispatch_emit import xs_diff_budget
    from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS

    if _run_arm(worktree_root, params, request) != ARM_XS:
        return None
    sizing = _cited_sizing(worktree_root, request.plan_path)
    exempt = [p for p in (request.plan_path, sizing) if p]
    bookkept = xs_diff_budget.BOOKKEEPING_PREFIXES
    base = _li.run_base_for(worktree_root, run_id, params)
    if base is not None:
        base = _latest_published_run_commit(worktree_root, base, run_id) or base
    owned = sorted({p.rstrip("/") for c in request.chunks for p in (*c.paths, *c.prefixes) if p})
    rows = None
    if base is not None and not owned:
        rows = []
    elif base is not None:
        stat = run_git(
            ["-C", str(worktree_root), "--literal-pathspecs", "diff", "--numstat", "--no-renames", base, "--", *owned]
        )
        if stat.ok:
            tracked = xs_diff_budget.product_rows(xs_diff_budget.parse_numstat(stat.stdout), exempt)
            tracked = _peer_adjusted_rows(worktree_root, base, tracked, request)
            fresh = _new_file_rows(
                worktree_root, owned, lambda rel: rel.startswith(bookkept) or rel in exempt
            )
            rows = None if tracked is None or fresh is None else tracked + fresh
    if rows is not None:
        held = _peer_held(worktree_root, request.session_id, [r[2] for r in rows], run_id=run_id)
        rows = [r for r in rows if r[2] not in held]
    if rows is None:
        return _error(
            "XS run diff is unmeasurable (no readable run base or git diff failed); "
            f"resize {sizing or 'the sizing'} to S or larger and refire",
            refused=xs_diff_budget.REFUSED_XS_OVER_BUDGET,
        )
    v = xs_diff_budget.verdict(rows)
    if v is None:
        return None
    marker = xs_diff_budget.resize_marker(v)
    marker["next_action"] = xs_diff_budget.resize_next_action(v, sizing)
    return marker


def _apply_xs_resize(worktree_root: Path, request: CommitRequest, marker: dict) -> bool:
    """Amend the cited sizing to the marker's arm through ``sizing.resize``; True when amended. A
    missing sizing or a refused resize leaves the record as is (the run continues on the S-arm gates
    regardless) and rewords ``marker['next_action']`` to say so."""
    from coordinator_core.ops.dispatch_emit import xs_diff_budget

    sizing = _cited_sizing(worktree_root, request.plan_path)
    done = bool(sizing) and _resize_sizing(worktree_root, sizing, marker)
    if not done:
        m, b = marker["measured"], marker["budget"]
        marker["next_action"] = xs_diff_budget.resize_next_action(
            {"files": m["files"], "lines": m["lines"], "budget_files": b["files"], "budget_lines": b["lines"]},
            sizing, resized=False,
        )
    return done


def _resize_sizing(worktree_root: Path, sizing: str, marker: dict) -> bool:
    from coordinator_core.ops import sizing_resize

    m = marker["measured"]
    try:
        reply = sizing_resize._handler(
            {
                "sizing": sizing,
                "tshirt": marker["resize_arm"],
                "basis": f"XS run diff measured {m['files']} files, {m['lines']} lines at terminal commit",
            },
            repo_root=worktree_root,
        )
    except Exception:  # noqa: BLE001 -- the resize record is best-effort; the commit proceeds
        return False
    return not (isinstance(reply, dict) and reply.get("exit_code"))


_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.py$|[^/]*\.(test|spec)\.[jt]sx?$)")

_NOT_RUN_TEXT = re.compile(r"\bnot[ _]run\b", re.I)

REFUSED_TESTS_NOT_RUN = "tests-not-run"
REFUSED_REVIEW_OWED = "review-owed"


def _fresh_retest_covers_declared_tests(worktree_root: Path, run_id: Optional[str], tests: Sequence[str]) -> bool:
    """True when the run's fresh retest record (``landing_retest.fresh_targeted_verdict``: the targeted gate's
    staleness rules) passed and ran every declared test file, less the files it lists under ``dropped``. A
    declared directory prefix is covered by any ran file under it."""
    if not run_id or worktree_root is None:
        return False
    from coordinator_core.ops.dispatch_emit import landing_integrity as li
    from coordinator_core.ops.dispatch_emit import landing_retest

    fresh = landing_retest.fresh_targeted_verdict(worktree_root, run_id)
    if fresh is None or fresh.get("status") != "pass":
        return False
    ran = {li._node_file(t) for t in (fresh.get("tests") or []) if isinstance(t, str)}
    dropped = {li._node_file(str(t)) for t in (fresh.get("dropped") or [])}
    if not ran:
        return False
    return all(
        t in dropped or t in ran or (t.endswith("/") and any(r.startswith(t) for r in ran)) for t in tests
    )


REFUSED_SOURCE_ONLY = "source-only-binding"
OWED_TO_EM_REASON = "tests owed to the EM"


@dataclass
class SourceOnly:
    """A landing's source-only run: its record, its result (None before a drain) and the invariant
    tests the landing found owed."""

    record: dict
    result: Optional[dict]
    invariant_tests: list = field(default_factory=list)

    def owed(self) -> dict:
        """``{rows, tests}`` the EM still owes."""
        tests = list(self.record["owed"].get("tests") or ())
        named = {t.get("target") for t in tests}
        tests += [
            {"target": n, "reason": "repo-wide invariant test"} for n in self.invariant_tests if n not in named
        ]
        return {"rows": list(self.record["owed"].get("rows") or ()), "tests": tests}

    def owed_line(self) -> str:
        owed = self.owed()
        rows = ", ".join(str(r.get("id")) for r in owed["rows"]) or "none"
        tests = ", ".join(str(t.get("target")) for t in owed["tests"]) or "none"
        return f"owed to the EM: rows {rows}; tests {tests}"


def load_source_only(
    worktree_root: Path, run_id: Optional[str], script: Path
) -> tuple[Optional[dict], Optional[SourceOnly]]:
    """``(refusal, source_only)`` for a landing of ``script``: ``(None, None)`` when the run has no
    source-only record; a refusal when the record, the script, the stage or the result does not hold."""
    from coordinator_core.ops.dispatch_emit import source_only_contract as soc

    if not run_id:
        return None, None

    def _refused(why: str) -> tuple:
        return _error(f"source-only run {run_id}: {why}", refused=REFUSED_SOURCE_ONLY), None

    read = soc.read_record(worktree_root, run_id)
    if read.state == soc.RECORD_ABSENT:
        return None, None
    if read.state != soc.RECORD_VALID:
        return _refused(read.reason)
    record = read.record
    try:
        script_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        return _refused(f"the landing script is unreadable ({type(exc).__name__})")
    if script_sha != record["script_sha256"]:
        return _refused("the landing script differs from the recorded script sha256")
    binding = soc.verify_binding(
        worktree_root, run_id, record["receipt_sha256"], record["manifest_sha256"],
        check_spine=False, check_entry=False,
    )
    if binding.refusal:
        return _refused(binding.refusal)
    try:
        result = soc.read_result(worktree_root, run_id)
    except soc.SourceOnlyUnreadable as exc:
        return _refused(str(exc))
    return None, SourceOnly(record, result)


def _owed_tests_problem(tests: object, source: SourceOnly) -> Optional[str]:
    """Why a source-only run's ``inline_review.tests`` is not the honest ``owed`` claim, else None."""
    result = source.result
    if result is None or not all("reviewed_blob" in v for v in result["paths"].values()):
        return "the run has no sealed source-only result: it was not drained and reviewed"
    if not isinstance(tests, dict) or tests.get("status") != "owed" or tests.get("owed_to") != "em":
        return "inline_review.tests of a source-only run must read status owed, owed_to em"
    extra = sorted(set(tests) - {"status", "owed_to", "rows", "tests", "measured"})
    if extra:
        return f"inline_review.tests claims a result for owed tests: {', '.join(extra)}"
    owed = source.record["owed"]
    if tests.get("rows") != owed.get("rows") or tests.get("tests") != owed.get("tests"):
        return "inline_review.tests rows and tests differ from the recorded owed list"
    measured = result.get("exact_tests")
    if measured is not None and any(v["reviewed_blob"] != v["post_blob"] for v in result["paths"].values()):
        measured = {**measured, "before_review_edits": True}
    if tests.get("measured") != measured:
        return "inline_review.tests.measured differs from the run's recorded exact test result"
    return None


def _source_only_images(
    worktree_root: Path, run_id: str, paths: Sequence[str], source: SourceOnly
) -> tuple[dict, Optional[dict]]:
    """``(blobs, refusal)``: ``{path: blob}`` of the own image (``derive_own_delta``) of each fenced
    path in ``paths``; a refusal when one has none."""
    from coordinator_core.ops.dispatch_emit import kept_work, write_baseline
    from coordinator_core.ops.dispatch_emit.own_delta_live import derive_own_delta

    fence = {_norm_rel(p) for p in source.record["fence"]}
    fenced = [p for p in paths if _norm_rel(p) in fence]
    common = write_baseline.common_dir_for(worktree_root)
    held = (source.result or {}).get("paths") or {}
    deltas = derive_own_delta(worktree_root, run_id, fenced)
    blobs: dict = {}
    for path in fenced:
        rel = _norm_rel(path)
        delta = deltas.get(rel)
        image = delta.image if delta is not None and rel in held else None
        why = "not in the source-only result" if rel not in held else (delta.reason if delta else "")
        if image is not None:
            write_baseline.persist_raw(common, image)
            blobs[path] = kept_work.blob_sha(image)
            continue
        return {}, _error(
            f"landing refused {REFUSED_SOURCE_ONLY}: {path} has no own image: {why}",
            refused=REFUSED_SOURCE_ONLY,
        )
    return blobs, None


def _tests_not_run_refusal(
    worktree_root: Path, params: dict, request: CommitRequest, inline_review: dict,
    source: Optional[SourceOnly] = None,
) -> Optional[dict]:
    """The ``review-owed`` refusal (any arm) when a ``REQUIRES_CHANGES`` reviewer's findings are not
    all in the landed tree or no ledger resolves a standing verdict
    (``terminal_commit_review.review_owed_refusal``). Else the ``tests-not-run`` refusal, at every
    arm, when the run declares a test file yet its ``inline_review.tests.status`` is ``not_run`` (unless a fresh
    passing retest record ran every declared test file) or
    its ledger verdict calls an item ``met`` on evidence that says the tests were not run, else
    None. Runs declaring no test file are not gated. The ledger-text arm is skipped when
    ``inline_review.tests.owed_to`` is ``em`` and no declared path is ``.py`` (a UE automation
    criterion owed to the EM)."""
    from coordinator_core.ops.dispatch_emit.terminal_commit_review import review_owed_refusal, run_agent_pin_events

    chunks = getattr(request, "chunks", None)
    unfinished = set(params.get("incomplete_chunks") or ()) - set(params.get("landed_chunks") or ())
    within = [p for c in chunks if c.id not in unfinished for p in c.paths] if chunks is not None else None
    session = params.get("session_id")
    run_id = params.get("run_id") if isinstance(params.get("run_id"), str) else None
    owed = review_owed_refusal(
        worktree_root, inline_review, within,
        run_agent_pin_events(worktree_root, session if isinstance(session, str) else None, run_id, inline_review),
        run_id,
    )
    if owed is not None:
        return _error(
            f"{owed}; apply them or dispose each (rejected/suspended) in the reviewer's ledger, then re-fire",
            refused=REFUSED_REVIEW_OWED,
        )
    tests = inline_review.get("tests") if isinstance(inline_review.get("tests"), dict) else {}
    if source is not None:
        problem = _owed_tests_problem(inline_review.get("tests"), source)
        return None if problem is None else _error(problem, refused=REFUSED_TESTS_NOT_RUN)
    if tests.get("status") == "owed":
        return _error(
            "inline_review.tests.status is owed but the run has no source-only record",
            refused=REFUSED_TESTS_NOT_RUN,
        )
    declared = [p for c in request.chunks for p in (*c.paths, *c.prefixes) if p]
    if not any(_TEST_PATH.search(p) for p in declared):
        return None
    if tests.get("status") == "not_run" and not _fresh_retest_covers_declared_tests(
        worktree_root, run_id, [p for p in declared if _TEST_PATH.search(p)]
    ):
        return _error(
            "inline_review.tests.status is not_run and the diff declares a test file; "
            "run the scoped tests (named test files only) and re-fire with their result",
            refused=REFUSED_TESTS_NOT_RUN,
        )
    if tests.get("owed_to") == "em" and not any(p.lower().endswith(".py") for p in declared):
        return None
    verdict = params.get("ledger_verdict")
    items = verdict.get("items") if isinstance(verdict, dict) else None
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or item.get("status") != "met":
            continue
        text = " ".join(str(v) for k, v in item.items() if k != "id" and isinstance(v, (str, list)))
        if _NOT_RUN_TEXT.search(text):
            return _error(
                f"ledger item {item.get('id')!r} is met on evidence saying its tests were not run; "
                "run the scoped tests and re-judge",
                refused=REFUSED_TESTS_NOT_RUN,
            )
    return None


def _declared_reconcile(run_dir: Optional[Path], delivered: Sequence[str]) -> dict:
    """``renamed``/``undelivered`` of the run's caller-declared writes (``declared_writes.json``)
    against the landing set. Empty when the run declared none; no git spawn."""
    if run_dir is None:
        return {}
    try:
        declared = json.loads((run_dir / "declared_writes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(declared, list) or not declared:
        return {}
    from coordinator_core.ops.dispatch_emit.declared_writes_reconcile import reconcile

    out = reconcile([p for p in declared if isinstance(p, str)], delivered)
    reply = {"renamed": out["renamed"], "undelivered": out["undelivered"]}
    if out["undelivered"]:
        reply["undeclared"] = out["undeclared"]
    return reply


def _review_floor_note(
    request: CommitRequest, inline_review: object, prep_from_disk: bool, root: Path,
) -> Optional[str]:
    """The advisory sentence when the run's floor code set (``review_floor.floor_code_paths``) is
    non-empty and the review wave returned no sidecar-backed verdict (sidecars resolve against
    ``root``), else None. The landing proceeds and records the note; a run declaring no code path pays nothing."""
    code = review_floor.floor_code_paths(request, inline_review, prep_from_disk)
    return review_floor.floor_reason(code, review_floor.verdict_count(inline_review, root))


REFUSED_UNREVIEWED = "unreviewed"


def _staged_outside_slices_provenance(inline_review: object, staged: Sequence[str]) -> list:
    """One ``unreviewed`` provenance row per review-owed ``staged`` path that no ``inline_review.prep``
    ``slice_files`` entry covers (``review_floor.slice_gap_paths``); the land proceeds. An absent or
    empty slice list is not a comparison: the zero-product-file floor stays a trailer note. No git."""
    prep = inline_review.get("prep") if isinstance(inline_review, dict) else None
    reviewed = prep.get("slice_files") if isinstance(prep, dict) else None
    if not (isinstance(reviewed, list) and reviewed):
        return []
    return [_provenance_entry(REFUSED_UNREVIEWED, "landed path sits in no reviewed slice", p)
            for p in review_floor.slice_gap_paths(staged, reviewed)]


def _norm_rel(path: str) -> str:
    return PurePosixPath(str(path).strip().replace("\\", "/")).as_posix()


def _selected_rows_fence_findings(
    worktree_root: Path, run_id: Optional[str], changed: Sequence[str], plan: Optional[str] = None
) -> list:
    """``outside-selected-rows`` findings, one per changed path outside a selected-rows stage's fence.

    Applies only to a run whose stage manifest carries ``FENCE_KEY`` or whose ``run-stage.json`` records a
    selected-rows stage; any other run returns ``[]``. The run's own record directory, its ``plan`` and the
    sizing that plan cites (landing bookkeeping no row declares) are exempt. A stage
    record naming a selected-rows stage whose manifest is unreadable or lacks the fence refuses every
    changed path. No git."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import Finding

    if not run_id:
        return []
    try:
        record = record_dir(Path(worktree_root), run_id)
    except ValueError:
        return []
    fence = None
    try:
        manifest = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
        if isinstance(manifest, dict) and isinstance(manifest.get(FENCE_KEY), list):
            fence = {_norm_rel(p) for p in manifest[FENCE_KEY] if isinstance(p, str)}
    except (OSError, ValueError):
        pass
    if fence is None:
        try:
            stage = json.loads((record / "run-stage.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not (isinstance(stage, dict) and stage.get(FENCE_KEY)):
            return []
        fence = set()
        detail = "the run's stage record names a selected-rows stage but its manifest carries no readable fence"
    else:
        detail = "path is outside the selected rows' declared writes"
    try:
        exempt = record.resolve().relative_to(Path(worktree_root).resolve()).as_posix()
    except ValueError:
        exempt = None
    if plan:
        fence = fence | {_norm_rel(plan)}
        sizing = _cited_sizing(Path(worktree_root), plan)
        if sizing:
            fence.add(_norm_rel(sizing))
    out = []
    for p in changed:
        rel = _norm_rel(p)
        if rel in fence or (exempt is not None and (rel == exempt or rel.startswith(exempt + "/"))):
            continue
        out.append(Finding(p, REFUSED_OUTSIDE_SELECTED_ROWS, detail))
    return out


def _error(message: str, **extra: object) -> dict:
    result: dict = {"committed": False, "sha": None, "error": message}
    result.update(extra)
    return result


def _merge_landing_plan(
    worktree_root: Path, all_paths: list, deleted_paths: list, *, product: set,
) -> Optional[dict]:
    """Delegates to ``merge_landing.landing_plan`` with no owner, so any open merge is treated as
    this route's own (the merge rule is unchanged here)."""
    from coordinator_core.ops.dispatch_emit import merge_landing

    return merge_landing.landing_plan(worktree_root, all_paths, deleted_paths, product=product)


def _land_merge_artifacts(
    commit_v2, repo_root: Path, artifacts: dict, message: str, merge_sha: str,
    session_id: Optional[str],
) -> dict:
    """One ordinary single-parent commit for the run artifacts the merge commit left out; the
    merge commit stands whatever this returns."""
    if not artifacts["paths"] and not artifacts["deleted"]:
        return {"committed": False, "nothing_to_commit": True}
    subject = (message.splitlines() or ["run artifacts"])[0]
    params: dict = {
        "paths": artifacts["paths"],
        "message": f"{subject} (run artifacts)\n\nFollows merge commit {merge_sha[:12]}.\n",
        "carry_own_left_behind": False,
        "carry_stopped_runs": False,
    }
    if artifacts["deleted"]:
        params["deleted_paths"] = artifacts["deleted"]
    if session_id is not None:
        params["session_id"] = session_id
    try:
        out = commit_v2(params, repo_root)
    except Exception as exc:  # the merge already landed; report, never raise
        return {"committed": False, "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(out, dict):
        return {"committed": False, "error": f"unexpected commit_v2 reply: {out!r}"}
    return {k: out.get(k) for k in ("committed", "sha", "error", "refused") if k in out}


def _retest_covers_targeted_set(li, params: dict, fresh: Optional[dict]) -> bool:
    """True when ``fresh`` (a valid retest record) ran every file of the run's recorded targeted
    set, less the files the record lists under ``dropped``. No fresh record, or one that ran no
    test: False (a retest that ran nothing supersedes nothing)."""
    if fresh is None:
        return False
    from coordinator_core.ops.dispatch_emit import retest_targeted

    required = {
        f for f in retest_targeted._recorded_targeted_set(params, li.targeted_test_verdict(params))
    }
    dropped = {li._node_file(str(t)) for t in (fresh.get("dropped") or [])}
    ran = {li._node_file(t) for t in (fresh.get("tests") or []) if isinstance(t, str)}
    return bool(ran) and (required - dropped) <= ran


def _names_every_failure(status: object, count: object, ids: list) -> bool:
    """False for a red verdict that names no test, or fewer than its own failure count."""
    failed = count if isinstance(count, int) else 0
    return len(set(ids)) >= failed and (bool(ids) or status not in ("fail", "error"))


def _retest_settles_disagreement(li, params: dict, fresh: Optional[dict]) -> bool:
    """True when ``fresh`` is a green retest covering the recorded targeted set, with nothing dropped, whose log shows
    a pass for every test either verdict names failing. A red one landed as foreign or unmeasured, a named test that was
    skipped, deselected or not selected, and a red verdict that leaves a failure unnamed settle nothing."""
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
    from coordinator_core.ops.dispatch_emit import retest_targeted

    if fresh is None or fresh.get("status") != "pass" or fresh.get("dropped") or fresh.get("failed_tests"):
        return False
    if fresh.get(retest_targeted.PYTEST_STATUS_KEY, "pass") != "pass":
        return False
    aggregate = ltt.targeted_test_verdict(params) or {}
    if not retest_targeted._recorded_targeted_set(params, aggregate) or not _retest_covers_targeted_set(li, params, fresh):
        return False
    reverify = ltt.reverify_record(params) or {}
    listed = ltt._aggregate_failing(aggregate)
    if not _names_every_failure(aggregate.get("status"), aggregate.get("tests_failed"), listed):
        return False
    if not _names_every_failure(ltt.reverify_verdict(reverify), reverify.get("tests_failed"), reverify.get("failing") or []):
        return False
    named = {*listed, *ltt.reverify_live_failing(reverify)}
    passed = fresh.get("passed_tests")
    return bool(named) and isinstance(passed, list) and all(n in passed for n in named)


def _claim_provenance(findings: list) -> tuple[list, list]:
    """``(refusing, provenance)``: the claim findings (peer hunks, out-of-ask, unresolved importer)
    leave the refusal list and are recorded; a reason ``is_refusal`` names stays. No process spawn."""
    from coordinator_core.ops.dispatch_emit import landing_integrity

    return landing_integrity.split_claim_provenance(findings)


def _provenance_entry(reason: str, detail: str, path: str) -> dict:
    """A ``provenance`` row on a landed reply: ``reason`` is a ``PROVENANCE_KINDS`` member, so the
    finding is recorded and never denies the land."""
    return {"path": path, "reason": reason, "detail": detail}


def _reverify_export_foreign(params: dict, fresh: Optional[dict]) -> tuple:
    """``(foreign, all_foreign)`` for the review re-verify's failing ids read against the fresh
    isolated-export retest record: ``foreign`` the posix-normalised ids it names foreign (red at HEAD, or
    green at HEAD plus the run's blobs); ``all_foreign`` true when it names some and every failing id not
    already red at the run base is among them. No record or no measurement: ``(set(), False)``. Pure read."""
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

    if fresh is None:
        return set(), False
    record = ltt.reverify_record(params)
    if record is None or ltt.reverify_verdict(record) != "fail":
        return set(), False

    live = ltt.reverify_live_failing(record)
    foreign = set(ltt.reverify_export_split(fresh, live)[1])
    return foreign, bool(foreign) and all(n in foreign for n in live)


def _landing_integrity_gate(
    worktree_root: Path, all_paths: list, deleted_paths: list, record_abs: Optional[Path],
    params: dict, run_id: Optional[str], plan: Optional[str] = None,
    *, residue_py: Sequence[str] = (), residue_known: bool = True, merge_open: bool = False,
    own_declared: Sequence[str] = (), session_id: Optional[str] = None,
    carried_paths: Optional[Sequence[str]] = None, minted_before: Optional[tuple] = None,
    landed_text: Optional[Callable[[str], Optional[str]]] = None,
    withheld: Sequence[str] = (), landing_blobs: Optional[Mapping[str, str]] = None,
    source: Optional[SourceOnly] = None,
) -> dict:
    """Pre-commit integrity findings over the product landing set (unparseable ``.py``, a landing
    ``.py`` importing a name only a ``withheld`` path binds (``import-closure-untracked``), an
    import-closure hit where a ``.py`` the commit deletes (or a top-level def/class it removes) is
    still imported by a residue or landing ``.py``: ``import-closure-untracked`` naming the importer,
    with ``residue_import_check: "head-importers"`` when ``residue_known`` is false (the importers are
    then read from HEAD, ``landing_integrity.committed_image_import_findings``); a
    blob dropping lines a foreign commit added since the run base, and the test verdict
    (a valid fresh retest verdict, else the carried one) naming a run-caused failure:
    ``targeted-tests-failed``, with ``targeted_tests_check`` always set and ``retested_tests`` on
    ``pass-on-retest``), and the run's review re-verify ending red on a test file that is landing
    or imports a landing module: ``review-reverify-failed``, with ``reverify_check`` always set
    (``absent`` | ``pass`` | ``fail-off-landing`` | ``fail``). A fresh ``pass-on-retest`` clears
    the re-verify findings only when every implicated test file is among the files that retest
    ran (its record's ``tests`` node ids); a retest record naming no files clears nothing, since a
    retest that never ran the red file is no evidence it went green. Returns ``{}``-like extras:
    ``refused`` + ``integrity`` on any finding, ``since_base_check: "no-base"`` when the run has
    no recorded base so the overlap arm was skipped. The co-declared peer-hunk arm tests only
    ``carried_paths`` (None: every landing path), and a fresh-token sibling minted at or after
    ``minted_before`` is junior and holds nothing. ``landed_text(rel)`` supplies the bytes the
    commit lands for a path (a kept blob), so the residue import check judges those and not the
    worktree; None judges ``landing_blobs`` (``{path: kept blob sha}``) over the worktree bytes."""
    from coordinator_core.ops.dispatch_emit import landing_integrity as li
    from coordinator_core.ops.dispatch_emit import landing_retest
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests

    skip = set(deleted_paths)
    if record_abs is not None:
        try:
            skip.add(Path(record_abs).resolve().relative_to(Path(worktree_root).resolve()).as_posix())
        except ValueError:
            pass
    paths = [p for p in all_paths if p not in skip]
    findings = li.unparseable_py(worktree_root, paths)
    fenced_check = list(all_paths)
    if source is not None and run_id:
        from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate

        # The landing's own tracked summary of the run is written by this op, not by a row.
        own_outcome = outcome_locate(worktree_root, run_id)
        fenced_check = [p for p in fenced_check if p != own_outcome]
    findings += _selected_rows_fence_findings(worktree_root, run_id, fenced_check, plan)
    if landed_text is None:
        landed_text = li.committed_image_text(worktree_root, li.landing_py_bytes(worktree_root, paths, landing_blobs))
    findings += li.withheld_closure_findings(
        worktree_root, paths, deleted_paths, withheld, landed_text=landed_text,
    )
    extra: dict = {}
    if not residue_known:
        extra["residue_import_check"] = "head-importers"
    committed = li.committed_image_import_findings(
        worktree_root, paths, deleted_paths, {}, residue_py=residue_py if residue_known else None,
        landed_text=landed_text,
    )
    seen = {(f.path, f.reason, f.detail) for f in findings}
    findings += [
        landing_targeted_tests.Finding(f.path, f.reason, f.detail)
        for f in committed if (f.path, f.reason, f.detail) not in seen
    ]
    base = li.run_base_for(worktree_root, run_id, params)
    if merge_open:
        # A conflict resolution taking the other side drops this side's lines by design.
        extra["since_base_check"] = "skipped-merge"
    elif base is None:
        extra["since_base_check"] = "no-base"
    else:
        findings += li.since_base_findings(worktree_root, paths, base, run_id=run_id, plan=plan)
    # A declared landing path carries a co-declaring live run's hunks, or a reviewer's unresolved
    # out-of-ask finding names it: a path-level commit cannot split either off.
    from coordinator_core.ops.dispatch_emit import peer_hunk_gate

    # Only a carried path can absorb a peer's hunks; `carried_paths` (None: every landing path).
    carried_set = None if carried_paths is None else set(carried_paths)
    contested = paths if carried_set is None else [p for p in paths if p in carried_set]
    from coordinator_core.ops.dispatch_emit import merge_ancestry_release

    peer_holds = merge_ancestry_release.release(
        worktree_root,
        peer_hunk_gate.co_declared_peer_holds(
            worktree_root, run_id, contested, own_declared, own_plan=plan, minted_before=minted_before,
        ),
    )
    for index, (held_path, sibling) in enumerate(peer_holds):
        findings.append(landing_targeted_tests.Finding(
            held_path, peer_hunk_gate.PEER_HUNKS_CO_DECLARED,
            peer_hunk_gate.refusal_message(peer_holds, run_id or "", worktree_root) if index == 0
            else f"{sibling}: also declared by that unlanded run, whose hunks a path commit cannot split off",
        ))
    hp_settled: dict = {}
    if run_id and not merge_open:
        # A conflict resolution rewrites hunks by design. A declared path with no recorded write_baseline
        # blob cannot show which of its hunks are the run's: `unproduced_hunks` withholds it.
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, hunk_provenance

        hp_base = halted_hunk_attribution._baseline(worktree_root, run_id)
        if hp_base is None:
            # Only a path the run's manifest declares is the run's to prove; the rest has no record to read.
            try:
                declared = hunk_provenance.run_invariants(worktree_root, run_id).declared()
            except Exception:  # noqa: BLE001 -- no readable manifest declares nothing
                declared = frozenset()
            untouched = {p for p in contested if p not in declared}
        else:
            from coordinator_core.ops.dispatch_emit import write_baseline

            # A path the run left byte-identical to its baseline holds no hunk the run could own
            # or disown: the pre-existing-dirt gates judge it, not the foreign-hunk check.
            untouched = set(write_baseline.unwritten(worktree_root, hp_base, contested))
        hp_advisories: list = []
        findings += hunk_provenance.unproduced_hunks(
            worktree_root, run_id, [p for p in contested if p not in untouched], own_plan=plan,
            advisories=hp_advisories, settled=hp_settled,
        )
        if hp_advisories:
            extra["hunk_provenance_advisory"] = hp_advisories
    if run_id and session_id:
        for held_path, stem, line in peer_hunk_gate.out_of_ask_holds(
            worktree_root, session_id, run_id, paths,
        ):
            findings.append(landing_targeted_tests.Finding(held_path, peer_hunk_gate.OUT_OF_ASK_HUNKS, f"{stem}: {line}"))
    # Trap: ``inline_review.tests.status`` is already baseline-aware (a baseline-cleared run folds
    # to ``pass``), so a carried ``fail`` here is run-caused or a failed row verification.
    if source is None:
        tested, tcheck = li.landing_test_gate(worktree_root, params, run_id, paths)
    else:
        # A source-only landing measures and starts nothing: the invariant tests are owed.
        tested, tcheck = li.GateFindings(), "owed"
        source.invariant_tests = list(li.landing_invariant_nodes(worktree_root, paths, run_id))
    findings += tested
    extra["targeted_tests_check"] = tcheck
    if getattr(tested, "foreign_evidence", None):
        extra["targeted_tests_foreign"] = tested.foreign_evidence
    if tested.deleted_note:
        extra["targeted_tests_note"] = tested.deleted_note
    fresh_any = landing_retest.fresh_targeted_verdict(worktree_root, run_id) if run_id else None
    fresh_record = fresh_any if tcheck == "pass-on-retest" else None
    if fresh_record is not None:
        extra["retested_tests"] = fresh_record.get("tests")
    red = landing_targeted_tests.reverify_red_findings(worktree_root, params, paths, fresh=fresh_any)
    record = landing_targeted_tests.reverify_record(params)
    unverified = landing_targeted_tests.reverify_unverified_reds(params)
    export_foreign, all_foreign = _reverify_export_foreign(params, fresh_any)
    unverified = [n for n in unverified if landing_targeted_tests.norm_node_id(n) not in export_foreign]
    if unverified:
        extra["reverify_unverified"] = unverified
    if record is None:
        extra["reverify_check"] = "absent"
    elif landing_targeted_tests.reverify_verdict(record) != "fail":
        extra["reverify_check"] = "pass"
    elif red:
        extra["reverify_check"] = "fail"
    elif all_foreign:
        extra["reverify_check"] = "fail-foreign-only"
        extra["reverify_foreign"] = sorted(export_foreign)
    else:
        extra["reverify_check"] = "fail-off-landing"
    if tcheck == "pass-on-retest" and _retest_covers_targeted_set(li, params, fresh_record):
        # A fresh passing retest of the whole targeted set supersedes a re-verify that never ran.
        red = [f for f in red if f.reason != landing_targeted_tests.REVIEW_REVERIFY_INDETERMINATE]
    if red and tcheck == "pass-on-retest":
        ran = {li._node_file(t) for t in (extra.get("retested_tests") or []) if isinstance(t, str)}
        if ran and all(f.path in ran for f in red):
            red = []
    findings += red
    disagreement = landing_targeted_tests.verdict_disagreement(params, fresh=fresh_any)
    if disagreement is not None and _retest_settles_disagreement(li, params, fresh_record):
        extra["verdict_check"] = "settled-by-retest"
        if fresh_record.get("skips"):
            extra["retest_skips"] = fresh_record["skips"]
    elif disagreement is not None:
        findings.append(disagreement)
        extra["verdict_check"] = "disagree"
    findings, provenance = _claim_provenance(findings)
    if provenance:
        extra["provenance"] = [{"path": f.path, "reason": f.reason, "detail": f.detail} for f in provenance]
    if hp_settled:
        # A non-live peer's hunk never refuses: the commit carries a blob of only this run's hunks.
        extra["supplied_blobs"] = {p: s["blob"] for p, s in hp_settled.items()}
        from coordinator_core.ops.dispatch_emit.release_halted_path import release_call

        calls = {p: release_call(worktree_root, s["owner"], p) for p, s in hp_settled.items()}
        extra.setdefault("provenance", []).extend(
            {
                "path": p, "reason": "foreign-hunk-settled",
                "detail": f"lines {s['lines']} belong to run {s['owner']} (not live): left dirty in the worktree, "
                "not committed" + (f"; release with {calls[p]}" if calls[p] else ""),
            }
            for p, s in hp_settled.items()
        )
    findings, advisory = landing_targeted_tests.split_test_advisory(findings)
    leaks = list(getattr(tested, "leak_advisory", ()) or ())
    if advisory or leaks:
        extra["advisory"] = [*landing_targeted_tests.advisory_entries(advisory), *leaks]
    if findings:
        extra["refused"] = findings[0].reason
        extra["integrity"] = [
            {"path": f.path, "reason": f.reason, "detail": f.detail} for f in findings
        ]
    return extra


def _freed_import_targets(
    worktree_root: Path, integrity: Sequence[dict], landing: Sequence[str], deleted: Sequence[str], *,
    barred: Sequence[str], run_id: Optional[str], plan: Optional[str], session_id: Optional[str],
    script_path: object, run_base: Optional[str], minted_before: Optional[tuple],
) -> list:
    """Each modified ``.py`` a ``lost-definition`` finding in ``integrity`` reads a name from, that a
    halted sibling run's withhold index lists but no still-held run holds this landing (not ``barred``,
    not peer-held): the landing adds it instead of refusing. Any other target, and one still held,
    stays out and its finding refuses."""
    from coordinator_core.authoring_leaks import import_closure
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, landing_integrity as li
    from coordinator_core.ops.dispatch_emit.land_run import _peer_held
    from coordinator_core.ops.dispatch_emit import terminal_commit as _tc

    pairs = import_closure.withheld_symbol_pairs(
        worktree_root, [(f["path"], f["detail"]) for f in integrity if f["reason"] == li.LOST_DEFINITION],
    )
    out = {*landing, *deleted, *barred}
    candidates = sorted(t for t in set(pairs.values()) if t not in out and (worktree_root / t).is_file())
    indexed = halted_withheld_index.withheld_by_path(worktree_root) if candidates else {}
    targets = [t for t in candidates if t in indexed]
    if not targets:
        return []
    targets = [t for t in targets if t not in _tc.foreign_halted_withheld(worktree_root, run_id, plan, targets)]
    held = _peer_held(
        worktree_root, targets, session_id, run_id, script_path, plan_rel=plan, run_base=run_base,
        minted_before=minted_before,
    ) if targets else {}
    return [t for t in targets if not held.get(t)]


def _missing_run_outcome(params: object) -> Optional[dict]:
    """Refusal naming every run-outcome param the caller omitted, else ``None``.

    The emitted script's marker records what the run promised (chunks, paths),
    never how it ended: ``incomplete_chunks`` and the review-stage
    ``inline_review`` exist only in the run's result digest
    (``next_action.params``), so a bare ``script_path`` cannot supply them.
    Deriving them from chunk reports would land code the review wave never saw,
    which the deterministic-review ruling forbids. Checked once, ahead of the
    per-field validation, so the caller learns every gap in one reply.
    """
    if not isinstance(params, dict) or not isinstance(params.get("script_path"), str):
        return None
    absent = [
        name for name in ("incomplete_chunks", "inline_review") if params.get(name) is None
    ]
    if "incomplete_chunks" not in absent:
        return None
    return _error(
        f"params {absent} not passed. The run outcome is not derivable from "
        f"script_path {params['script_path']!r} (it carries only the commit-request marker: "
        "chunks and declared paths) and no params.task_output_path was given. Pass "
        "task_output_path=<the run's task-output file> (its next_action.params supplies "
        "incomplete_chunks and inline_review), or pass incomplete_chunks and inline_review "
        "from the digest's terminal_commit_cli line. A run that died before its review "
        "stage has no inline_review to pass: re-emit it review-only (emit-dispatch-workflow "
        "--inventory <inv> --review-only --rows <DONE ids> --run-base <sha>) and land from "
        "that run's terminal_commit_cli line",
        refused="missing-run-outcome",
        missing=absent,
    )


_DRIFT_PREFIX = "measured-rev-drift: "


def _reason_without_own_touched(reason: str, run_dir: Path, worktree_root: Path) -> Optional[str]:
    """`reason` (a ``measured-rev-drift: a, b`` one) minus the paths `drift_attribution.own_touched`
    clears; None when none is left. A live-overlap clause is kept verbatim with the paths it names."""
    from coordinator_core.ops.dispatch_emit import drift_attribution, measured_rev

    head, marker, tail = reason[len(_DRIFT_PREFIX):].partition(measured_rev.LIVE_OVERLAP_MARKER)
    paths = [p for p in head.split(", ") if p]
    own = set(drift_attribution.own_touched(worktree_root, run_dir, paths))
    left = [p for p in paths if p not in own]
    return _DRIFT_PREFIX + ", ".join(left) + marker + tail if left else None


def _measured_rev_drift_refusal(
    run_dir: Path, worktree_root: Path, verdict: dict, ledger: object, inline_review: object = None,
    resume_ledger: object = None,
) -> Optional[dict]:
    """A ``ledger-unmet`` refusal (reason ``measured-rev-drift``) when a ``met`` item stands on a
    measurement whose recorded blobs no longer match the worktree; None when nothing drifted, no
    item is ``met``, or the run recorded no measurement. When ``inline_review`` shows the test leg
    left no review (``land_run.test_leg_failure``) the refusal is ``test-infra`` instead
    (``land_run.test_infra_refusal``, no ledger failures): the stale measurement is the leg's
    failure, not the requirement's."""
    from coordinator_core.ops.dispatch_emit import measured_rev
    from coordinator_core.ops.dispatch_emit.land_run import (
        TEST_LEG_INFRA_CAUSE,
        TEST_LEG_INFRA_RETRY,
        leg_stale_met_failures,
        remeasure_stale_gap,
        test_infra_refusal,
        test_leg_failure,
        test_leg_superseded_by_reverify,
    )

    stale = [
        f for f in leg_stale_met_failures(verdict.get("items"), "", inline_review, resume_ledger)
        if f["id"] is not None
    ]
    met = [str(f["id"]) for f in stale]
    if not met:
        return None
    try:
        drifted = measured_rev.foreign_drift(run_dir, worktree_root)
    except measured_rev.MeasureUnavailable as exc:
        reason = detail = exc.reason()
    except (OSError, ValueError) as exc:
        reason, detail = "measured-rev-record-unreadable", f"measured-rev record unreadable ({exc})"
    else:
        if not drifted:
            return None
        reason = detail = "measured-rev-drift: " + ", ".join(drifted)
    if test_leg_superseded_by_reverify(reason, inline_review):
        return None
    fresh = remeasure_stale_gap(reason, inline_review, run_dir, worktree_root)
    if fresh is None:
        return None
    if fresh != reason:
        reason = detail = fresh
    if test_leg_failure(inline_review) is not None and reason.startswith(_DRIFT_PREFIX):
        reason = detail = _reason_without_own_touched(reason, run_dir, worktree_root)
        if reason is None:
            return None
    infra = test_infra_refusal(reason, inline_review)
    if infra is not None:
        return infra
    # An unreadable record with a failed test leg is not a drift reason `test_infra_refusal` takes: it stays a ledger refusal, marked as the leg's fault.
    infra = {"cause": TEST_LEG_INFRA_CAUSE, "retry": TEST_LEG_INFRA_RETRY} if test_leg_failure(inline_review) is not None else {}
    return _error(
        f"the requirements are not met: {', '.join(met)}: {detail}. Re-measure and re-run the ledger check",
        refused="ledger-unmet",
        **infra,
        ledger_failures=[{"id": f["id"], "reason": reason, **({"cause": f["cause"]} if "cause" in f else {})} for f in stale],
        ledger_items=len(ledger.items),
        all_of_pm_ask=ledger.all_of_pm_ask,
        awaiting_operator=[],
    )


def _readable_manifest(manifest_path: Optional[Path]) -> Optional[StageManifest]:
    if manifest_path is None:
        return None
    try:
        return StageManifest.from_json(json.loads(Path(manifest_path).read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _pre_existing_dirt_refusal(
    worktree_root: Path, manifest: Optional[StageManifest], verdict: dict, ledger: object,
    plan_rel: Optional[str] = None, run_dir: Optional[Path] = None,
) -> Optional[dict]:
    """A ``ledger-unmet`` refusal (reason ``pre-existing-dirt``) when a ``met``/``post_commit`` item's
    claiming chunks are all non-kept and every declared write of them still equals the stage-time
    baseline: the run wrote none of it. Only paths present in the tree, not landed by a same-plan
    checkpoint (``plan_rel``) and not recorded as written by an earlier pass of the run
    (``run_dir``'s record files) are named as dirt; none left, no refusal. None otherwise, or when
    the manifest carries no baseline."""
    if manifest is None or not manifest.write_baseline:
        return None
    prior = frozenset()
    if run_dir is not None:
        from coordinator_core.ops.dispatch_emit.plan_residue import own_plan_residue
        from coordinator_core.ops.dispatch_emit.write_baseline import (
            predecessor_withheld,
            predecessor_wrote,
            prior_attempt_reported,
        )

        prior = _prior_pass_written(worktree_root, run_dir) | predecessor_withheld(
            worktree_root, _cited_sizing(worktree_root, plan_rel), run_dir
        ) | own_plan_residue(worktree_root, run_dir) | predecessor_wrote(
            worktree_root, run_dir, manifest.write_baseline
        ) | prior_attempt_reported(worktree_root, plan_rel, [(r.id, r.writes) for r in manifest.rows])
    from coordinator_core.ops.dispatch_emit import terminal_commit as _tc

    failures: list = []
    for item in verdict.get("items") or []:
        if not isinstance(item, dict) or item.get("status") not in ("met", "post_commit"):
            continue
        iid = str(item.get("id"))
        rows = [r for r in manifest.rows if iid in r.register_rows]
        if not rows or any(r.kept_from or r.adopts_stranded for r in rows):
            continue
        writes = [p for r in rows for p in r.writes]
        if not writes or len(_unwritten_paths(worktree_root, manifest.write_baseline, writes)) != len(set(writes)):
            continue
        dirt = _pre_existing_dirt_paths(
            worktree_root, manifest.write_baseline, writes,
            _tc._plan_checkpoint_touched(worktree_root, plan_rel, writes) | prior,
        )
        if dirt:
            from coordinator_core.ops.dispatch_emit.write_baseline import delivered_at_head

            delivered = delivered_at_head(worktree_root, plan_rel, dirt)
            dirt = [p for p in dirt if p.replace("\\", "/") not in delivered]
        if dirt:
            failures.append({"id": iid, "reason": "pre-existing-dirt: " + ", ".join(sorted(set(dirt)))})
    if not failures:
        return None
    return _error(
        "the requirements are not met: "
        + "; ".join(f"{f['id']}: {f['reason']}" for f in failures)
        + ". The run did not write these paths; land the dirt through a reviewed run, or workflow.revise {claim: true, add_paths, verbatim} (verbatim non-empty)",
        refused="ledger-unmet",
        ledger_failures=failures,
        ledger_items=len(ledger.items),
        all_of_pm_ask=ledger.all_of_pm_ask,
        awaiting_operator=[],
    )


def _live_claimed_inherited(root: Path, inherited: dict, claims: dict, chunk_declared: set) -> set:
    """Inherited paths a non-halted (live) sibling claims: inheritance overrides only a halted run's
    hold, so these stay withheld unless the request itself declares them."""
    if not inherited:
        return set()
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit.sibling_claims import _norm as claim_norm

    out: set = set()
    for path in inherited:
        owner = claims.get(claim_norm(path))
        if path not in chunk_declared and owner is not None and not warp_run_deliverable._halted(root, owner):
            out.add(path)
    return out


def _drop_inherited_withheld(
    root: Path, withheld: dict, inherited: dict, run_id: Optional[str], plan_rel: Optional[str],
) -> dict:
    """``withheld`` minus the refire's inherited paths; a path another halted run still holds stays."""
    mine = [p for p in inherited if p in withheld]
    if not mine:
        return withheld
    from coordinator_core.ops.dispatch_emit import terminal_commit as _tc

    foreign = _tc.foreign_halted_withheld(root, run_id, plan_rel, mine)
    return {p: why for p, why in withheld.items() if p not in inherited or p in foreign}


def _no_change_refusal(
    worktree_root: Path, manifest: Optional[StageManifest], request: CommitRequest, inline_review: object,
    run_dir: Optional[Path] = None,
) -> Optional[dict]:
    """The ``no-change`` refusal when the run changed none of the product paths it meant to land:
    every declared path of every non-kept row chunk still equals the stage-time baseline and neither
    the review nor an earlier pass of the run (``run_dir``'s record files) recorded a write to
    them. None when the manifest has no baseline, a row adopts stranded dirt, or any path was
    written."""
    if manifest is None or not manifest.write_baseline or request.review_only or not request.chunks:
        return None
    rows = {r.id: r for r in manifest.rows}
    if any(r.adopts_stranded for r in rows.values()):
        return None
    meant = sorted({
        p for c in request.chunks if c.id in rows and not rows[c.id].kept_from for p in c.paths
    })
    if not meant:
        return None
    unchanged = set(_unwritten_paths(worktree_root, manifest.write_baseline, meant))
    if unchanged != set(meant) or _review_recorded_edits(inline_review) & set(meant):
        return None
    if run_dir is not None and _prior_pass_written(worktree_root, run_dir) & set(meant):
        return None
    from coordinator_core.git.git_state import IndexParseError, read_index
    from coordinator_core.ops.dispatch_emit import kept_work

    try:
        index = read_index(worktree_root)
    except (IndexParseError, OSError):
        index = {}
    dirty = [
        p for p in meant
        if manifest.write_baseline.get(p) is not None
        and (p not in index or not kept_work.matches_committed(worktree_root, p, manifest.write_baseline[p], index[p].sha))
    ]
    route = (
        "the dirt predates the run: land it through a reviewed run of its own"
        if dirty else "revise the ask"
    )
    return _error(
        f"the run changed none of the paths it meant to land: {', '.join(meant)}; {route}",
        refused=NO_CHANGE_REFUSAL,
        **{MEANT_TO_LAND_KEY: meant, DIRTY_BEFORE_RUN_KEY: dirty},
    )


def _recovery_withheld_param(params: dict) -> list:
    raw = params.get(RECOVERY_WITHHELD_PARAM)
    return [c for c in raw if isinstance(c, str)] if isinstance(raw, list) else []


def _recovery_withheld_reasons(run_dir: Path, ids: Sequence[str]) -> tuple[dict, list]:
    """(``{chunk: open-row reason}``, unbacked ids) for the chunks ``params.recovery_withheld`` names.
    A chunk is backed when the run dir's ``recovery.json`` records it ``exhausted`` (at the attempt
    cap), ``blocked`` or ``held``. The record is written by the re-verify agent: this catches a param
    the record does not support, not an agent misreporting its own attempts."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr

    try:
        chunks = json.loads((run_dir / lr.RECOVERY_RECORD_FILE).read_text(encoding="utf-8")).get("chunks")
    except (OSError, ValueError, AttributeError):
        chunks = None
    from coordinator_core.ops.dispatch_emit.land_run import _recovery_backing  # trap: land_run imports this module back

    return _recovery_backing(chunks if isinstance(chunks, dict) else {}, ids)


def _peer_held(
    worktree_root: Path, session_id: Optional[str], paths: list, *, run_id: Optional[str] = None
) -> set:
    """The paths another session's touch claim, or a live peer run's declared writes, holds: a
    peer's in-flight edit sitting in one of this run's directories, not this run's residue.
    ``run_id`` keeps the caller's own run from holding its own declared paths. A peer whose last-seen
    hash is the HEAD blob's holds nothing (``land_run._without_landed_claimants``): at most one batched
    blob read, only when a peer holds; that read is in-process, and spawns one ``git cat-file`` only
    when the object store cannot resolve it."""
    if not paths:
        return set()
    held: set = set()
    if session_id:
        from coordinator_core.session import claim_index

        try:
            answer = claim_index.classify_paths(session_id, paths, cwd=str(worktree_root))
        except Exception:
            return set()
        from coordinator_core.ops.dispatch_emit.land_run import _foreign_peers, _without_landed_claimants

        peers = {p: _foreign_peers(o.peers, session_id) for p, o in answer.by_path.items()
                 if o.verdict == claim_index.OWNERSHIP_PEER}
        held = set(_without_landed_claimants(worktree_root, {p: s for p, s in peers.items() if s}))
    from coordinator_core.ops import warp_run_deliverable

    try:
        run_claims = warp_run_deliverable.live_run_write_claims(
            worktree_root, paths, exclude_session=session_id or "", cwd=str(worktree_root),
            exclude_run=run_id,
        )
    except Exception:
        run_claims = None
    return held | set(run_claims or ())


def _snapshot_unavailable_refusal(recorded_pc: dict) -> dict:
    """The refusal when recorded post-checkpoint hunks exist but the worktree snapshot could not be read,
    so their dirt cannot be checked."""
    return _error(
        "recorded post-checkpoint hunk(s) cannot be checked: the worktree snapshot is unavailable ("
        + ", ".join(sorted(recorded_pc)) + ")",
        refused="own-post-checkpoint-hunks-unverifiable",
        paths=sorted(recorded_pc),
    )


def _unclaimed_refusal(recorded_pc: dict, unclaimed: list) -> dict:
    """The one refusal for own post-checkpoint hunks outside a landing. Trap: the early zero-landing
    site and the pre-commit site must refuse with this single message and token."""
    return _error(
        "own post-checkpoint hunk(s) are dirty and outside this landing: "
        + ", ".join(f"{p} (recorded in {recorded_pc[p]})" for p in unclaimed)
        + ". Re-stage so the kept-review chunk carries them, or withhold each with a reason "
        "through workflow.revise withhold_paths",
        refused="own-post-checkpoint-hunks-unclaimed",
        paths=unclaimed,
    )


def refusal_record_commit(worktree_root: Path, repo_root: Path, params: dict, reply: dict) -> dict:
    """One record-only `commit_v2` of a refused run's owed record paths: `{record_commit: {sha (the tip when commit_v2 split the paths in two), paths}}` or `{record_commit: {error}}`, `{}` when none owed."""
    run_id = params.get("run_id") if isinstance(params, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return {}
    from coordinator_core import dispatch_abandon
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit.ask_contract import DELIVERY_NOTE_DIR, RECORD_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.halt_record_pathspec import run_record_pathspec
    from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set
    from coordinator_core.ops.dispatch_emit.shipped_claims import SHIPPED_CLAIM_REFUSED
    from coordinator_core.warm.entry_seam import OpUnavailableError

    try:
        if not record_dir(worktree_root, run_id).is_dir():
            return {}
        owed = run_record_set(worktree_root, run_id)
        paths = [*owed.untracked, *owed.dirty_tracked]
        if reply.get("refused") == SHIPPED_CLAIM_REFUSED:
            # trap: the note is what was refused; committing it would publish the unbacked claim.
            paths = [p for p in paths if p != f"{DELIVERY_NOTE_DIR}/{run_id}.md"]
        if not paths:
            return {}
        supplied: dict = {}
        refused, foreign = hrc._peer_hunks_excluded(worktree_root, run_id, list(owed.dirty_tracked), supplied)
        paths = [p for p in paths if p not in refused]
        if not paths:
            return {"record_commit": {"error": "every owed record path holds a peer hunk", "withheld": sorted(refused)}}
        left = dispatch_abandon.remaining()
        if left is not None and left - dispatch_abandon.REPLY_MARGIN_SECS <= 0:
            return {"record_commit": {"error": f"ceremony.commit_v2 step not started: {left:.1f}s left before the dispatch deadline"}}
        commit_params: dict = {
            "paths": paths,
            "message": f"warp run {run_id}: record of refused terminal ({reply.get('refused')})",
            "carry_stopped_runs": False,
            hrc.ALLOW_SET_PARAM: run_record_pathspec(run_id, f"{RECORD_DIR_ROOT}/{run_id}", named=paths),
        }
        if supplied:
            commit_params["supplied_blobs"] = supplied
        session_id = params.get("session_id")
        from coordinator_core.git.commit_trailers import _UUID_RE

        if isinstance(session_id, str) and _UUID_RE.fullmatch(session_id):
            commit_params["session_id"] = session_id
        landed = hrc._commit_v2_retrying_ref_cas(worktree_root, repo_root, commit_params)
    except OpUnavailableError:
        return {"record_commit": {"error": "ceremony.commit_v2 is not registered"}}
    except Exception as exc:  # noqa: BLE001 -- the refusal stands whatever the record commit does
        return {"record_commit": {"error": f"{type(exc).__name__}: {exc}"}}
    if not isinstance(landed, dict) or not landed.get("committed"):
        why = landed.get("error") or landed.get("refused") if isinstance(landed, dict) else repr(landed)
        return {"record_commit": {"error": str(why or "ceremony.commit_v2 committed nothing")}}
    process_sha = landed.get("process_sha")
    out: dict = {"sha": process_sha or landed.get("sha"), "paths": sorted(paths)}
    if process_sha:
        out["shas"] = [landed.get("sha"), process_sha]
    for key, value in foreign.items():
        out.setdefault(key, value)
    if refused:
        out["withheld"] = sorted(refused)
    return {"record_commit": out}
