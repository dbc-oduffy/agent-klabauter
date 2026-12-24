"""
coordinator_core.ops.dispatch_emit.run_close -- the run-close leg vocabulary, close-block
builder and close-job record.

Purpose: the shared interface of a landing op's ``close`` block. The inline
leg modules and ``close.background`` both speak ``LegResult``; the close-job record is how a
queued leg's outcome reaches the reader. The record also carries ``review_receipt``, the
range endpoints ``run_base_sha`` / ``terminal_sha`` and the ``inputs`` the deferred legs read;
``render_unreceipted`` words the ``review`` leg's detail.

Negative-spec:
  - No git, no subprocess, no heavy import: the landing op has an 80ms cold-import bar.
  - A run-bound leg nobody reported is ``failed`` ("leg did not run"), never absent.
  - A ``queued`` leg is not ``outstanding`` at reply time; ``read_close_job`` is what turns
    an unfinished one into ``failed``.
  - No detail or record carries an absolute, drive-lettered or backslashed path.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from coordinator_core.ops.dispatch_emit.ask_fanout_contract import ROWS_COMMITTED_KEY

#: Legs only a deferred close job pays: a close block that does not carry one reads it ``not-applicable``.
LAND_RUN_ONLY_LEGS: tuple[str, ...] = (
    "review-stamp",
    "coded-stamp",
    "sizing-ship",
    "deliverable-cascade",
    "close-commit",
)

RUN_BOUND_LEGS: tuple[str, ...] = (
    "review",
    "review-stamp",
    "coded-stamp",
    "sizing-ship",
    "plan-reconciliation",
    "deliverable-cascade",
    "lessons",
    "completion-entry",
    "baton-ship",
    "close-commit",
    "clean-clone-proof",
    "baton-drain",
    "orientation-refresh",
    "memo-lifecycle",
    "post-close",
    "symbol-knowledge",
    "scratch-reap",
)
SESSION_BOUND_LEGS: tuple[str, ...] = ("session-shape", "session-residue")
STATUSES: frozenset[str] = frozenset(
    {"ran", "discharged", "not-applicable", "queued", "failed", "session-bound"}
)

_DRIVE = re.compile(r"^[A-Za-z]:\S")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
DETAIL_CAP = 160
_TOKEN_EDGES = "\"'()[]{}<>,;`"


def ledger_discharges(status: object, ledger_met: object) -> bool:
    """A passed ledger can stand in only where the run has no criterion verdict."""
    return status in (None, "not_run") and isinstance(ledger_met, str) and bool(ledger_met.strip())


def rejudge_instruction(plan: object) -> str:
    return f'Judge the criterion again with emit-dispatch-workflow --plan "{plan}" --rejudge --as-agent-brief.'


def _unhygienic_token(text: str) -> Optional[str]:
    for raw in text.split():
        token = raw.strip(_TOKEN_EDGES)
        if "\\" in token or (token.startswith("/") and token != "/") or _DRIVE.match(token):
            return token
    return None


#: invariant: every token _unhygienic_token flags matches here, so scrub_detail output passes check_path_hygiene.
_PATHISH = re.compile(r"""[A-Za-z]:[\\/]\S*|(?<!\w)[A-Za-z]:[^\s"'()\[\]{},;`<>]\S*|\S*\\\S*|(?<!\w)/\S+""")


def scrub_detail(text: str, root: Optional[Union[str, os.PathLike]] = None) -> str:
    """Return *text* with whitespace collapsed, every non-repo-relative path made safe, capped at ``DETAIL_CAP``.

    A path token under *root* becomes its repo-relative POSIX form; any other path-shaped token
    becomes ``<path>``. The result passes ``check_path_hygiene``. Pure string work.
    """
    prefix = ""
    if root is not None:
        prefix = os.fspath(root).replace("\\", "/").rstrip("/").casefold() + "/"

    def _swap(match: "re.Match[str]") -> str:
        token = match.group(0)
        if prefix:
            norm = token.replace("\\", "/")
            # The prefix ends in "/" so <drive>:/repo-other never matches root <drive>:/repo.
            if norm.casefold().startswith(prefix) and len(norm) > len(prefix):
                rel = norm[len(prefix):]
                if not _unhygienic_token(rel):
                    return rel
        return "<path>"

    return _PATHISH.sub(_swap, " ".join(str(text).split()))[:DETAIL_CAP]


def check_path_hygiene(detail: str) -> None:
    """Raise ValueError when *detail* carries an absolute, drive-lettered or backslashed path."""
    bad = _unhygienic_token(detail)
    if bad is not None:
        raise ValueError(f"leg detail carries a non-repo-relative path: {bad!r}")


@dataclass(frozen=True)
class LegResult:
    """One leg's outcome; ``detail`` is refused if it names a non-repo-relative path."""

    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"unknown leg status: {self.status!r}")
        check_path_hygiene(self.detail)

    def to_dict(self) -> dict[str, str]:
        return {"status": self.status, "detail": self.detail}


#: On the review-stamp leg ``not-applicable`` means review did not run (reason in
#: ``REVIEW_SKIP_REASONS``); ``failed`` means review ran and no stamp was minted.
REVIEW_SKIP_REASONS: tuple[str, ...] = (
    "no-plan",
    "no-terminal-commit",
    "not-opted-in",
    "no-inventory-record",
    "not-queued",
    "no-review-outcome",
)


def review_skipped(reason: str, detail: str = "", root: Optional[Union[str, os.PathLike]] = None) -> LegResult:
    """A ``not-applicable`` review-stamp result naming *reason*; ValueError outside ``REVIEW_SKIP_REASONS``."""
    if reason not in REVIEW_SKIP_REASONS:
        raise ValueError(f"unknown review skip reason: {reason!r}")
    text = f"review skipped: {reason}" + (f": {detail}" if detail else "")
    return LegResult("not-applicable", scrub_detail(text, root))


def review_unminted(refusal: str, root: Optional[Union[str, os.PathLike]] = None) -> LegResult:
    """A ``failed`` review-stamp result: review ran and the stamp mint refused with *refusal*."""
    return LegResult("failed", scrub_detail(f"review ran, stamp not minted: {refusal}", root))


CLOSE_KINDS: tuple[str, ...] = ("plan-run", "mise-run", "xs-s-run", "run-less-xs-s")


def _check_kind(kind: str) -> None:
    if kind not in CLOSE_KINDS:
        raise ValueError(f"unknown close kind: {kind!r}")


def kind_presets(kind: str, *, plan_governs: bool) -> dict[str, LegResult]:
    """The run-bound legs *kind* does not owe, each ``not-applicable`` with the ledger's reason.

    *plan_governs* matters only for ``xs-s-run``: true for an S spec-dispatch plan, false for
    a minted XS spine. Every leg not returned is paid by its runner for every kind.
    """
    _check_kind(kind)
    if kind == "mise-run":
        return {
            "plan-reconciliation": LegResult(
                "not-applicable", "mise run: no governing plan; source rows coded on their plans"
            ),
            "memo-lifecycle": LegResult(
                "not-applicable", "mise run: memo lifecycle has no run home (ledger)"
            ),
        }
    if kind == "xs-s-run" and not plan_governs:
        return {"plan-reconciliation": LegResult("not-applicable", "XS run: no plan governs")}
    return {}


def build_close_block(
    run_id: str,
    applies: bool,
    legs: Mapping[str, LegResult],
    completion_entry: Any = None,
    *,
    kind: str = "plan-run",
    parts: Any = None,
    run_dir: Optional[Union[str, os.PathLike]] = None,
    arm: Optional[str] = None,
    tshirt: Optional[str] = None,
) -> dict[str, Any]:
    """Build ``{applies, kind, run_id, legs, outstanding, completion_entry}``.

    *parts* is a ``run_truth_contract.Close``; when given the block also carries ``outcome``,
    ``open_parts`` and ``missing_receipts``.

    *run_dir* is the run's ``state/warp/<run_id>``: when its ``receipts/`` dir exists, a mandatory
    stage (for *arm* and *tshirt*; unknown means every stage) with no receipt makes the block
    ``outcome: refused`` and names each stage in ``missing_receipts``. A run with no ``receipts/``
    dir predates the receipt writers: the block says ``receipts: not-applicable`` and never refuses.
    Trap: no compose stage calls the writer op (``stage_receipts`` ``dispatch.write_receipt``) yet, so a run
    whose receipts dir exists is refused for every mandatory stage no caller wrote, a false refusal of a
    valid run.

    ``outstanding`` is every run-bound leg whose status is ``failed``. With ``applies``
    false every run-bound leg is ``not-applicable``. *kind* must be in ``CLOSE_KINDS``.
    """
    _check_kind(kind)
    check_path_hygiene(run_id)
    out: dict[str, dict[str, str]] = {}
    for leg in RUN_BOUND_LEGS:
        if not applies:
            result = LegResult("not-applicable", "run does not land code")
        elif leg in LAND_RUN_ONLY_LEGS and leg not in legs:
            if leg == "review-stamp":
                result = review_skipped("not-queued")
            else:
                result = LegResult("not-applicable", "paid only by a deferred close job")
        else:
            result = legs.get(leg) or LegResult("failed", "leg did not run")
        out[leg] = result.to_dict()
    for leg in SESSION_BOUND_LEGS:
        out[leg] = LegResult("session-bound").to_dict()
    outstanding = [leg for leg in RUN_BOUND_LEGS if out[leg]["status"] == "failed"]
    block: dict[str, Any] = {
        "applies": applies,
        "kind": kind,
        "run_id": run_id,
        "legs": out,
        "outstanding": outstanding,
        "completion_entry": completion_entry,
    }
    if parts is not None:
        from coordinator_core.ops.dispatch_emit.run_close_parts import with_parts

        block = with_parts(block, parts)
    if run_dir is not None:
        from coordinator_core.ops.dispatch_emit import stage_receipts

        if not stage_receipts.has_receipts(run_dir):
            block["receipts"] = "not-applicable: run has no receipts dir (fired before the receipt writers)"
        else:
            gone = list(block.get("missing_receipts") or [])
            gone += [s for s in stage_receipts.missing(run_dir, arm, tshirt) if s not in gone]
            block["missing_receipts"] = gone
            if gone:
                block["outcome"] = "refused"
    return block


TEST_VERDICT_FILE = "test-leg.json"
_TEST_COUNT_TEXT = re.compile(r"\d+\s*/\s*\d+\s+failed|\b\d+\s+failed\b", re.IGNORECASE)


def final_test_verdict_line(
    root: Optional[Union[str, os.PathLike]], run_id: Optional[str]
) -> Optional[str]:
    """One ``ran`` line from the run's final test verdict (its ``test-leg.json``, the record the
    post-reverify leg rewrites), naming that record as its source; None when *root* or *run_id* is
    absent or the record holds no completed test count (a verdict with no count never replaces a leg's own line).
    """
    if root is None or not run_id:
        return None
    try:
        from coordinator_core.ops.dispatch_emit.landing_integrity import test_leg_record

        record = test_leg_record(Path(root), run_id)
    except Exception:  # noqa: BLE001 -- an unreadable record leaves the legs' own lines
        return None
    if not record:
        return None
    ran = record.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return None
    failed = record.get("tests_failed")
    if not isinstance(failed, int) or isinstance(failed, bool):
        failing = record.get("failing")
        failed = len(failing) if isinstance(failing, list) else None
    if failed is None:
        return None
    return f"tests: {ran} run / {failed} failed (final verdict: {TEST_VERDICT_FILE})"


def with_validation(
    block: dict[str, Any],
    sizing_text: Optional[str],
    root: Optional[Union[str, os.PathLike]] = None,
    *,
    test_run_id: Optional[str] = None,
) -> dict[str, Any]:
    """Set ``block["validation"]`` from the block's own legs, open parts and missing receipts, and return *block*.

    ``ran`` is each ``ran`` or ``discharged`` leg; ``not_checked`` is each ``failed``, ``queued``,
    ``not-applicable`` and ``session-bound`` leg with its status and detail, after the open parts and
    missing receipts. Call it after the block's last mutation.

    When the run's final ``test-leg.json`` verdict (run id *test_run_id*, else the block's) holds a
    test count, ``ran`` leads with that verdict's counts and source, and any leg line carrying a
    superseded failed-count is dropped from it.
    """
    from coordinator_core.ops.dispatch_emit.run_end_validation import build_validation

    legs = block.get("legs") if isinstance(block.get("legs"), Mapping) else {}

    def _named(leg: str, entry: Mapping[str, Any], with_status: bool) -> str:
        detail = str(entry.get("detail") or "")
        head = f"{leg} [{entry.get('status')}]" if with_status else leg
        return f"{head}: {detail}" if detail else head

    ran = [_named(leg, e, False) for leg, e in legs.items() if e.get("status") in ("ran", "discharged")]
    verdict_line = final_test_verdict_line(root, test_run_id or block.get("run_id"))
    if verdict_line:
        ran = [verdict_line, *(r for r in ran if not _TEST_COUNT_TEXT.search(r))]
    unchecked: list[str] = []
    for status in ("failed", "queued", "session-bound", "not-applicable"):
        unchecked += [_named(leg, e, True) for leg, e in legs.items() if e.get("status") == status]
    parts = [f"open part: {p}" for p in block.get("open_parts") or []]
    receipts = [f"missing receipt: {r}" for r in block.get("missing_receipts") or []]
    block["validation"] = build_validation(
        sizing_text, ran=ran, not_checked=[*parts, *receipts, *unchecked], root=root
    )
    return block


def receipt_inputs(sizing_text: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(arm, tshirt)`` of a sizing document for ``build_close_block``; unreadable or unsized is
    ``(None, None)``, which makes every stage mandatory."""
    if not sizing_text:
        return None, None
    try:
        import yaml

        doc = yaml.safe_load(sizing_text)
        from coordinator_core.ops.dispatch_emit.sizing_fire import resolve_arm

        est = doc.get("estimate") if isinstance(doc, dict) else None
        return resolve_arm(doc), (est.get("tshirt") if isinstance(est, dict) else None)
    except Exception:  # noqa: BLE001 -- an unreadable sizing must fail safe to every-stage-mandatory
        return None, None


def render_unreceipted(
    uncovered: Iterable[str],
    *,
    truncated: bool,
    cap: int,
) -> str:
    """The ``review`` leg detail naming unreceipted ancestor commits, at most ``DETAIL_CAP`` chars.

    *uncovered* is newest first; shas render as 12 chars and what does not fit becomes
    ``(+N more)``. A *truncated* walk names where review scope stopped (the oldest uncovered
    sha) and still leads with the newest uncovered sha.
    """
    shas = [sha[:12] for sha in uncovered]
    if truncated:
        stop = shas[-1] if shas else ""
        text = f"range truncated at {cap} commits"
        if stop:
            text += f"; review scope not computed past {stop}"
        if shas:
            text += f"; newest uncovered {shas[0]}"
        return text[:DETAIL_CAP]
    head = f"{len(shas)} unreceipted ancestor commits"
    if not shas:
        return head
    head += ": "
    shown: list[str] = []
    for index, sha in enumerate(shas):
        rest = len(shas) - index - 1
        candidate = ", ".join([*shown, sha])
        suffix = f" (+{rest} more)" if rest else ""
        if shown and len(head) + len(candidate) + len(suffix) > DETAIL_CAP:
            break
        shown.append(sha)
    hidden = len(shas) - len(shown)
    return head + ", ".join(shown) + (f" (+{hidden} more)" if hidden else "")


def close_job_path(run_id: str) -> str:
    """Repo-relative forward-slash path of the run's close-job record."""
    return f".coordinator-local/close-jobs/{run_id}.json"


def _job_file(root: Path, run_id: str) -> Path:
    return Path(root) / close_job_path(run_id)


def settle_run_stage(root: Path, run_id: object) -> bool:
    """Stamp the run's ``run-stage.json`` ``landed`` when it still reads ``minted`` or ``staged``;
    True when it wrote. Never creates the record, never moves a ``halted`` or ``landed`` stage, never
    raises. A landing or close that ran in a different engine process than the staging reaches the run
    through its id, not through the manifest the staging process held."""
    if not isinstance(run_id, str) or not run_id:
        return False
    try:
        from coordinator_core.ops.dispatch_emit import ask_contract

        bare = bare_run_id(run_id)
        stage = (ask_contract.read_run_stage(Path(root), bare) or {}).get("stage")
        if stage not in ("minted", "staged"):
            return False
        ask_contract.stamp_run_stage_at(ask_contract.record_dir(Path(root), bare), "landed", warp_run=bare)
        return True
    except (ValueError, OSError):
        return False


def _landed_clean(record: Mapping[str, Any]) -> bool:
    """True when the close-job record names a terminal commit and no unfinished, unlanded or not-met work."""
    inputs = record.get("inputs") if isinstance(record.get("inputs"), dict) else {}
    criterion = record.get("criterion")
    return bool(
        record.get("terminal_sha") and not inputs.get("incomplete") and not inputs.get("unlanded")
        and not (isinstance(criterion, Mapping) and criterion.get("status") == "not_met")
    )


def _write_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


#: Record key, always true. A record without it was queued by an engine that recorded no falsifier result.
ENGINE_RUN_EXPECTED_KEY = "engine_run_expected"


def write_close_job(
    root: Path,
    run_id: str,
    queued_legs: Iterable[str],
    deadline: datetime,
    *,
    session_id: Optional[str] = None,
    plan_rel: Optional[str] = None,
    source_memo: Optional[str] = None,
    claimed_batons: Iterable[str] = (),
    completion_entry: Optional[str] = None,
    settled: Optional[Mapping[str, LegResult]] = None,
    review_receipt: Optional[str] = None,
    run_base_sha: Optional[str] = None,
    terminal_sha: Optional[str] = None,
    criterion: Optional[Mapping[str, Any]] = None,
    falsifier_broken: Optional[Sequence[str]] = None,
    inputs: Optional[Mapping[str, Any]] = None,
) -> str:
    """Write the record in one atomic write; return its repo-relative path.

    *inputs* is the JSON-plain mapping the close job's legs read beyond the fields below; its keys
    are ``CLOSE_INPUT_KEYS`` (an unknown key is refused).

    Beyond the queued legs and deadline it carries the session attribution
    ``session_run_closes`` reads and the inline legs *settled* at write time. *review_receipt*
    is the repo-relative path whose ``review_stamp`` proves the review; the two shas are the
    run's range endpoints, full 40-hex or ``None``. *criterion* is the judge's verdict as
    returned (not a leg detail, so not path-checked); *falsifier_broken* is the fired tells,
    an empty list meaning BROKEN with none named.
    """
    _check_criterion(criterion)
    _check_falsifier_broken(falsifier_broken)
    _check_inputs(inputs)
    for name, sha in (("run_base_sha", run_base_sha), ("terminal_sha", terminal_sha)):
        if sha is not None and not _FULL_SHA.match(sha):
            raise ValueError(f"{name} is not a full 40-hex sha: {sha!r}")
    legs = {leg: {"status": "queued", "detail": ""} for leg in queued_legs}
    for leg in legs:
        if leg not in RUN_BOUND_LEGS:
            raise ValueError(f"not a run-bound leg: {leg!r}")
    settled_dict: dict[str, dict[str, str]] = {}
    for leg, result in (settled or {}).items():
        if leg not in RUN_BOUND_LEGS:
            raise ValueError(f"not a run-bound leg: {leg!r}")
        if leg in legs:
            raise ValueError(f"leg both queued and settled: {leg!r}")
        settled_dict[leg] = result.to_dict()
    batons = list(claimed_batons)
    for text in (run_id, session_id, plan_rel, source_memo, completion_entry, review_receipt, *batons):
        if text is not None:
            check_path_hygiene(text)
    _write_atomic(
        _job_file(root, run_id),
        {
            "run_id": run_id,
            "deadline": deadline.isoformat(),
            "legs": legs,
            "session_id": session_id,
            "plan_rel": plan_rel,
            "source_memo": source_memo,
            "claimed_batons": batons,
            "completion_entry": completion_entry,
            "settled": settled_dict,
            "review_receipt": review_receipt,
            "run_base_sha": run_base_sha,
            "terminal_sha": terminal_sha,
            "criterion": None if criterion is None else dict(criterion),
            "falsifier_broken": None if falsifier_broken is None else list(falsifier_broken),
            "inputs": {} if inputs is None else dict(inputs),
            ENGINE_RUN_EXPECTED_KEY: True,
        },
    )
    if _landed_clean({"terminal_sha": terminal_sha, "inputs": inputs, "criterion": criterion}):
        settle_run_stage(root, run_id)
    return close_job_path(run_id)


#: What a landing hands the close job's legs. ``credited_rows``: spine row ids the landing credited
#: (default: the terminal commit's ``Lands-Chunks:`` ids). ``resume_halt_sha``: the halt commit a ledger
#: resume continues. ``review_record``: repo-relative run record the review stamp is minted from.
#: ``ledger_met``: the passed requirements ledger's observation; ``ledger_judged``: the register row ids it
#: already judged. ``incomplete``: row ids still unfinished
#: (the plan is not flipped). ``review_only``: ``{open_rows, run_base, rows: [{id, paths}]}`` of a review-only run.
#: ``sibling_blocked``: ``sibling_blockers`` entries, one per open row waiting on a non-landed sibling run.
#: ``landed_paths``: the paths the landing commit carried; the close job releases the session's claims on them.
#: ``unlanded``: row ids the landing credited but whose paths did not land; a reclose keeps the criterion not_met while it is non-empty.
#: ``unlanded_paths``: ``{row id: [repo-relative paths]}`` for each ``unlanded`` row; a reclose drops the rows whose paths since landed.
#: ``landed_shas``: every full sha the accepted landing record names; ``coded-stamp`` credits an open row whose declared writes they changed.
#: ``engine_run``: ``apply_engine_verdict``'s result, for a record whose criterion carries none; the implemented flip reads it.
CLOSE_INPUT_KEYS: frozenset[str] = frozenset(
    {
        "credited_rows", "resume_halt_sha", "resume_run_id", "review_record", "ledger_met", "ledger_judged",
        "incomplete", "review_only", "sibling_blocked", "landed_paths", "unlanded", "unlanded_paths", "landed_shas",
        "engine_run",
    }
)


def _check_inputs(inputs: Any) -> None:
    if inputs is None:
        return
    if not isinstance(inputs, Mapping):
        raise ValueError(f"inputs is not a mapping: {type(inputs).__name__}")
    unknown = sorted(set(inputs) - CLOSE_INPUT_KEYS)
    if unknown:
        raise ValueError(f"unknown close input(s): {', '.join(unknown)}")


UNCHANGED: Any = object()


def _check_criterion(criterion: Any) -> None:
    if criterion is not None and not isinstance(criterion, Mapping):
        raise ValueError(f"criterion is not a mapping: {type(criterion).__name__}")


def _check_falsifier_broken(value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, (list, tuple)) or not all(isinstance(i, str) for i in value):
        raise ValueError("falsifier_broken is not a list of str")


def amend_close_job(
    root: Path,
    run_id: str,
    *,
    criterion: Optional[Mapping[str, Any]] = None,
    falsifier_broken: Any = UNCHANGED,
    review_receipt: Optional[str] = None,
    settled: Optional[Mapping[str, LegResult]] = None,
    queue: Iterable[str] = (),
    deadline: Optional[datetime] = None,
    run_base_sha: Optional[str] = None,
    unlanded: Optional[Iterable[str]] = None,
    inputs: Optional[Mapping[str, Any]] = None,
) -> None:
    """Change only the given fields of an existing record, in one atomic write.

    *inputs*, when given, is merged over the record's ``inputs`` (a key valued ``None`` is dropped).

    *unlanded*, when given, is the row ids still unlanded: ``inputs.unlanded`` and ``inputs.unlanded_paths``
    keep only those rows, and both keys are dropped when none remain.

    ``falsifier_broken=None`` writes null (mark read, not BROKEN); ``UNCHANGED`` leaves the
    key as it was, absent included. *queue* sets each named run-bound leg ``queued`` and
    requires *deadline*; legs still ``queued`` past the old deadline are written ``failed``
    before it is replaced. A *settled* leg replaces that leg's queued or failed entry; *run_base_sha*
    overwrites the recorded base.
    """
    _check_criterion(criterion)
    if falsifier_broken is not UNCHANGED:
        _check_falsifier_broken(falsifier_broken)
    if review_receipt is not None:
        check_path_hygiene(review_receipt)
    queued = list(queue)
    if queued and deadline is None:
        raise ValueError("queue requires deadline")
    for leg in queued:
        if leg not in RUN_BOUND_LEGS:
            raise ValueError(f"not a run-bound leg: {leg!r}")
    settled_dict: dict[str, dict[str, str]] = {}
    for leg, result in (settled or {}).items():
        if leg not in RUN_BOUND_LEGS:
            raise ValueError(f"not a run-bound leg: {leg!r}")
        if leg in queued:
            raise ValueError(f"leg both queued and settled: {leg!r}")
        settled_dict[leg] = result.to_dict()
    record = _load(root, run_id)
    if record is None:
        raise FileNotFoundError(close_job_path(run_id))
    for leg in settled_dict:
        record["legs"].pop(leg, None)  # the new settlement supersedes a prior queued/failed entry
    if criterion is not None:
        record["criterion"] = dict(criterion)
    if falsifier_broken is not UNCHANGED:
        record["falsifier_broken"] = None if falsifier_broken is None else list(falsifier_broken)
    if review_receipt is not None:
        record["review_receipt"] = review_receipt
    if run_base_sha is not None:
        record["run_base_sha"] = run_base_sha
    if unlanded is not None and isinstance(record.get("inputs"), dict):
        remaining = sorted(set(unlanded))
        inputs = record["inputs"]
        paths = inputs.get("unlanded_paths")
        if remaining:
            inputs["unlanded"] = remaining
            if isinstance(paths, dict):
                inputs["unlanded_paths"] = {r: p for r, p in paths.items() if r in remaining}
        else:
            inputs.pop("unlanded", None)
            inputs.pop("unlanded_paths", None)
    if inputs is not None:
        _check_inputs(inputs)
        merged_inputs = dict(record["inputs"]) if isinstance(record.get("inputs"), dict) else {}
        for key, value in inputs.items():
            if value is None:
                merged_inputs.pop(key, None)
            else:
                merged_inputs[key] = value
        record["inputs"] = merged_inputs
    if settled_dict:
        merged = record.get("settled")
        record["settled"] = {**(merged if isinstance(merged, dict) else {}), **settled_dict}
    if deadline is not None:
        try:
            old = datetime.fromisoformat(str(record.get("deadline", "")))
            now = datetime.now(old.tzinfo)
        except ValueError:
            now = datetime.now(deadline.tzinfo)
        for leg, result in _resolve(record, run_id, now).items():
            entry = record["legs"][leg]
            if result.status == "failed" and isinstance(entry, dict) and entry.get("status") == "queued":
                record["legs"][leg] = result.to_dict()
        record["deadline"] = deadline.isoformat()
    for leg in queued:
        record["legs"][leg] = {"status": "queued", "detail": ""}
    _write_atomic(_job_file(root, run_id), record)
    if _landed_clean(record):
        settle_run_stage(root, run_id)


def _load(root: Path, run_id: str) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(_job_file(root, run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("legs"), dict) else None


def bare_run_id(stem: str) -> str:
    """A run id without the emitted script's ``.workflow`` suffix: the close-job record's key keeps it,
    a digest's ``run_id`` does not."""
    return stem[: -len(".workflow")] if stem.endswith(".workflow") else stem


def own_close_key(run_id: str, script_stem: str) -> str:
    """The close-job record key for the run being closed: *script_stem*, unless it is an emitted
    ``.workflow`` script of a different run than *run_id*, which re-keys to ``<run_id>.workflow``."""
    if script_stem.endswith(".workflow") and run_id and bare_run_id(script_stem) != bare_run_id(run_id):
        return f"{bare_run_id(run_id)}.workflow"
    return script_stem


def resolve_close_job_stem(root: Path, run_id: str) -> Optional[str]:
    """Return the stem of the run's on-disk close-job record, or None when neither exists.

    *run_id* wins when it reads a record; else ``<run_id>.workflow``. A *run_id* already
    ending ``.workflow`` is never suffixed a second time.
    """
    candidates = [run_id]
    if not run_id.endswith(".workflow"):
        candidates.append(f"{run_id}.workflow")
    for stem in candidates:
        if _load(root, stem) is not None:
            return stem
    return None


def record_leg_outcome(
    root: Path, run_id: str, leg: str, status: str, detail: str = ""
) -> None:
    """Record *leg*'s outcome in the run's close-job record (the job's only write)."""
    result = LegResult(status, detail)
    record = _load(root, run_id)
    if record is None:
        raise FileNotFoundError(close_job_path(run_id))
    if leg not in record["legs"]:
        raise ValueError(f"leg not queued in {close_job_path(run_id)}: {leg!r}")
    record["legs"][leg] = result.to_dict()
    _write_atomic(_job_file(root, run_id), record)


def read_close_job(
    root: Path,
    run_id: str,
    now: datetime,
    legs: Iterable[str] = (),
) -> dict[str, LegResult]:
    """Resolve each queued leg to its recorded outcome.

    A leg is ``failed`` when the record is absent (*legs* names the legs owed then) or
    the deadline has passed with the leg still unrecorded; otherwise it stays ``queued``.
    """
    record = _load(root, run_id)
    if record is None:
        return {leg: LegResult("failed", "job record missing") for leg in legs}
    return _resolve(record, run_id, now)


def _resolve(record: dict[str, Any], run_id: str, now: datetime) -> dict[str, LegResult]:
    deadline_text = str(record.get("deadline", ""))
    try:
        late = now > datetime.fromisoformat(deadline_text)
    except ValueError:
        late = True
    resolved: dict[str, LegResult] = {}
    for leg, entry in record["legs"].items():
        status = entry.get("status") if isinstance(entry, dict) else None
        if status in STATUSES and status != "queued":
            resolved[leg] = LegResult(status, str(entry.get("detail", "")))
        elif late:
            resolved[leg] = LegResult("failed", f"job not finished by {deadline_text}")
        else:
            resolved[leg] = LegResult("queued", f"job record {close_job_path(run_id)}")
    return resolved


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


STATUS_WRITE_KEY = "status_write"
STATUS_WRITE_DEADLINE_MISSED = "deadline-missed"
_MISSED: Any = object()


def _status_write_missed(run_id: str, path: Path, phase: str) -> dict[str, Any]:
    """The sibling_release reply when the status file's read or write missed its deadline.

    Releases nothing: successor release is predicated on a status write nobody observed. A late
    write may still land, so ``path`` is the file to re-read to reconcile.
    """
    return {
        "released": [],
        "blocked": [],
        STATUS_WRITE_KEY: STATUS_WRITE_DEADLINE_MISSED,
        "phase": phase,
        "run_id": run_id,
        "path": path.as_posix(),
    }


def sibling_release(
    root: Path,
    run_id: str,
    landed_sha: Optional[str],
    rows_committed: bool = False,
    closed_by: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Close *run_id*'s sibling status and name what the close frees.

    ``None`` unless the run's own status file exists (the slice bind wrote it) or a join waits on it
    (``join_waiters_rel``; the file is then created, and the waiting joins' released fire calls are
    appended to ``released``, with ``join_parents`` naming them). Otherwise rewrites only
    that file (``landed`` with *landed_sha*, or ``halted`` when it is ``None``), reads the write-once
    parent record and every sibling's status file, and returns ``{parent_id, released: [fire call],
    blocked: [{run_id, slice_sizing}]}``. A halted run releases no ``after``
    successor, unless it halted with *rows_committed* (every row's work landed) or *closed_by* (the plan
    or other evidence that closed it outside the engine): either mark is stored in its status file, survives
    a later halted rewrite, and such a predecessor releases its successors as a landed one does. ``blocked``
    names each waiting run behind a halted-with-open-rows or blocked predecessor. A waiting run carrying a
    supersession marker is never released and never blocked; it is reported under ``superseded:
    [{run_id, superseded_by}]``, a key present only when non-empty. A ``landed``
    status is never rewritten as halted: that call returns ``None`` and writes nothing.
    """
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.session import claimed_write

    from coordinator_core.bounded_io import run_bounded

    base = Path(root)
    own = base / contract.status_rel(run_id)
    prior = run_bounded(f"sibling-release-read:{own}", lambda: _read_json(own), default=_MISSED)
    if prior is _MISSED:
        return _status_write_missed(run_id, own, "read")
    joins: list[str] = []
    if prior is None:
        joins = _join_waiters(base, run_id, contract)
        if not joins:
            return None
        prior = {}
    if not landed_sha and prior.get("status") == contract.STATUS_LANDED:
        return None  # invariant: a landed run is never halted
    entry: dict[str, Any] = {"status": contract.STATUS_HALTED}
    if landed_sha:
        entry = {"status": contract.STATUS_LANDED, "sha": landed_sha}
    elif rows_committed or (
        prior.get("status") == contract.STATUS_HALTED and prior.get(ROWS_COMMITTED_KEY) is True
    ):
        entry[ROWS_COMMITTED_KEY] = True
    if not landed_sha:
        kept = closed_by or (
            prior.get(contract.CLOSED_BY_KEY) if prior.get("status") == contract.STATUS_HALTED else None
        )
        if isinstance(kept, str) and kept:
            entry[contract.CLOSED_BY_KEY] = kept
    if isinstance(prior.get("parent_id"), str):
        entry["parent_id"] = prior["parent_id"]
    payload = json.dumps(entry, sort_keys=True) + "\n"
    wrote = run_bounded(
        f"sibling-release-write:{own}",
        lambda: claimed_write.replace_text(own, payload) or True,
        default=_MISSED,
    )
    if wrote is _MISSED:
        return _status_write_missed(run_id, own, "write")

    parent_id = entry.get("parent_id") or _own_parent_id(base, run_id, contract)
    parent = _load_parent(base, parent_id, contract) if parent_id else None
    reply: Optional[dict[str, Any]] = None
    if parent is not None:
        _, reply = release_view(base, parent, own_run_id=run_id, reconcile=True)
    if not joins:
        joins = _join_waiters(base, run_id, contract)
    for jid in joins:
        if parent is not None and jid == parent.parent_id:
            continue
        jparent = _load_parent(base, jid, contract)
        if jparent is None:
            continue
        _, jreply = release_view(base, jparent, own_run_id=run_id, reconcile=True)
        if reply is None:
            reply = {"released": [], "blocked": []}
        reply["released"] = [*reply["released"], *jreply["released"]]
        reply["blocked"] = [*reply["blocked"], *jreply["blocked"]]
        reply.setdefault("join_parents", []).append(jid)
    return reply


def _load_parent(base: Path, parent_id: str, contract: Any) -> Optional[Any]:
    from coordinator_core.ops._path_guard import safe_id

    if not safe_id(parent_id):
        return None
    data = _read_json(base / contract.parent_record_rel(parent_id))
    if data is None:
        return None
    try:
        return contract.ParentRecord.from_json(data)
    except (ValueError, KeyError, TypeError):
        return None


def _join_waiters(base: Path, run_id: str, contract: Any) -> list[str]:
    """Parent ids whose join waits on *run_id* (``join-waiters.json``: a list, or ``{parents: [...]}``)."""
    path = base / contract.join_waiters_rel(run_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("parents", data.get("waiters", []))
    if not isinstance(data, list):
        return []
    return list(dict.fromkeys(x for x in data if isinstance(x, str) and x))


def _external_state(
    base: Path, ref: Any, own_run_id: Optional[str], reconcile: bool, contract: Any
) -> Optional[str]:
    """A join input's status. A LOCAL running input other than *own_run_id* is reconciled against HEAD
    (written when *reconcile*, read-only otherwise); a foreign input is a status-file read, never git."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import sibling_hold

    if not safe_id(ref.run_id):
        return None
    if not ref.repo and ref.run_id != own_run_id:
        data = _read_json(base / contract.status_rel(ref.run_id))
        if data and data.get("status") == contract.STATUS_RUNNING:
            if reconcile:
                if sibling_hold.reconcile_running(base, ref.run_id):
                    return contract.STATUS_LANDED
            elif sibling_hold._terminal_landing_head(base, ref.run_id):
                return contract.STATUS_LANDED
    return contract.external_status(base, ref)


def _tracked_marker(base: Path, run_id: str) -> Optional[dict[str, Any]]:
    """The run's tracked `halted.json` marker, or None when absent, unreadable or the id is unsafe."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        return halted_run._read(ask_contract.record_dir(base, run_id))
    except ValueError:
        return None


def _landed_marker_head(base: Path, run_id: str) -> Optional[str]:
    """The landed sha of *run_id*'s HEAD-tree `halted.json` marker when reachable from HEAD, else None (`sibling_hold.landed_marker_head`)."""
    from coordinator_core.ops.dispatch_emit import sibling_hold

    return sibling_hold.landed_marker_head(base, run_id)


def _slice_rules_out_builds(base: Path, slice_sizing: Any) -> bool:
    """True when the slice sizing at *slice_sizing* has no `research` block and its ask rules out builds.

    An unreadable, missing or non-mapping sizing is False (the run releases as before); never raises.
    """
    if not isinstance(slice_sizing, str) or not slice_sizing:
        return False
    try:
        import yaml

        from coordinator_core.ops.dispatch_emit.read_only_ask import sizing_rules_out_builds

        root = Path(base).resolve()
        path = (root / slice_sizing).resolve()
        if not path.is_relative_to(root):
            return False
        sizing = yaml.safe_load(path.read_text(encoding="utf-8"))
        return isinstance(sizing, dict) and not sizing.get("research") and sizing_rules_out_builds(sizing)
    except Exception:
        return False


def release_view(
    base: Path,
    parent: Any,
    *,
    own_run_id: Optional[str] = None,
    reconcile: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Read every sibling's status file and compute what a close frees, in fanout order.

    Returns ``(statuses, {parent_id, released, blocked[, superseded]})`` with ``statuses`` keyed run id
    in fanout order. With *reconcile* a ``running`` sibling other than *own_run_id* whose terminal commit
    is on HEAD is rewritten ``landed`` (``sibling_hold.reconcile_running``); without it the same
    sibling reads ``landed`` from HEAD but nothing is written.
    """
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import sibling_hold
    from coordinator_core.warp_fire import fire_command

    statuses: dict[str, str] = {}
    complete: set[str] = set()
    for run in parent.runs:
        data = _read_json(base / contract.status_rel(run.run_id))
        status = data.get("status") if data else None
        if status == contract.STATUS_RUNNING and run.run_id != own_run_id:
            if reconcile:
                if sibling_hold.reconcile_running(base, run.run_id):
                    status = contract.STATUS_LANDED
            elif safe_id(run.run_id) and sibling_hold._terminal_landing_head(base, run.run_id):
                status = contract.STATUS_LANDED
        record = data
        if data is None:
            # invariant: scratch status files are reapable; only an absent one yields to the tracked halted.json, an explicit status never does.
            marker = _tracked_marker(base, run.run_id)
            marker_status = marker.get("status") if marker else None
            if marker_status == contract.STATUS_HALTED or (
                marker_status == contract.STATUS_LANDED
                and safe_id(run.run_id)
                and _landed_marker_head(base, run.run_id)
            ):
                status, record = marker_status, marker
        statuses[run.run_id] = status if status in contract.RUN_STATUSES else run.status
        if status == contract.STATUS_HALTED and record and (
            record.get(ROWS_COMMITTED_KEY) is True or record.get(contract.CLOSED_BY_KEY)
        ):
            complete.add(run.run_id)
    ext_dead: set[str] = set()
    for run in parent.runs:
        for ref in run.after_external:
            key = contract.external_key(ref)
            if key in statuses:
                continue
            ext = _external_state(base, ref, own_run_id, reconcile, contract)
            if ext is None:
                continue
            statuses[key] = ext
            if ext == contract.STATUS_HALTED:
                ext_dead.add(key)
    as_landed = {rid: (contract.STATUS_LANDED if rid in complete else st) for rid, st in statuses.items()}
    waiting_ids = {r.run_id for r in parent.runs if statuses.get(r.run_id, r.status) in (contract.STATUS_AFTER, contract.STATUS_QUEUED)}
    # invariant: a credit stands only on the HEAD-tree landing that `_slice_deny` reads; a worktree-only marker or an explicit running status earns none.
    for pred in sorted({p for r in parent.runs if r.run_id in waiting_ids for p in r.after}):
        if (
            statuses.get(pred) not in (None, contract.STATUS_LANDED, contract.STATUS_RUNNING)
            and safe_id(pred)
            and _landed_marker_head(base, pred)
        ):
            as_landed[pred] = contract.STATUS_LANDED
    complete |= {rid for rid, st in as_landed.items() if st == contract.STATUS_LANDED and statuses.get(rid) == contract.STATUS_HALTED}
    waiting = (contract.STATUS_AFTER, contract.STATUS_QUEUED)
    superseded: list[dict[str, str]] = []
    for run in parent.runs:
        if statuses[run.run_id] in waiting:
            by = contract.read_superseded_by(base, run.run_id)
            if by is not None:
                superseded.append({"run_id": run.run_id, "superseded_by": by})
    skip = frozenset(item["run_id"] for item in superseded)
    freed = contract.release(parent, as_landed, skip)
    by_id = {r.run_id: r for r in parent.runs}
    read_only_held = frozenset(rid for rid in freed if _slice_rules_out_builds(base, by_id[rid].slice_sizing))
    freed = tuple(rid for rid in freed if rid not in read_only_held)
    dead = {
        rid
        for rid, st in statuses.items()
        if st == contract.STATUS_HALTED and rid not in complete and rid not in ext_dead
    } | read_only_held
    blocked: list[dict[str, str]] = []
    for run in parent.runs:
        if statuses[run.run_id] not in waiting or run.run_id in skip:
            continue
        if run.run_id in read_only_held:
            blocked.append({"run_id": run.run_id, "slice_sizing": run.slice_sizing, "reason": "read_only_ask"})
            continue
        if any(p in dead for p in run.after) or any(
            contract.external_key(x) in ext_dead for x in run.after_external
        ):
            dead.add(run.run_id)
            blocked.append({"run_id": run.run_id, "slice_sizing": run.slice_sizing})
    reply: dict[str, Any] = {
        "parent_id": parent.parent_id,
        "released": [fire_command(by_id[rid].slice_sizing) for rid in freed],
        "blocked": blocked,
    }
    if superseded:
        reply["superseded"] = superseded
    return statuses, reply


def close_halted_runs_for_plan(root: Path, plan_rel: str, sizing_rel: str) -> dict[str, Any]:
    """Close the halted run(s) naming *sizing_rel* under *plan_rel* and gather what each close frees.

    Returns ``{closed: [run_id], released: [fire call], superseded: [{run_id, superseded_by}]}``. The
    status file is the one a run's own close writes; a halted run with none (never bound) is skipped.
    No subprocess, no git.
    """
    from coordinator_core.ops.dispatch_emit import halted_run

    base = Path(root)
    out: dict[str, Any] = {"closed": [], "released": [], "superseded": []}
    found = (
        halted_run.halted_ask_run_for(base, sizing_rel),
        halted_run.halted_run_for(base, sizing_rel),
    )
    for rid in dict.fromkeys(r for r in found if r):
        reply = sibling_release(base, rid, None, closed_by=plan_rel)
        if reply is None:
            continue
        if reply.get(STATUS_WRITE_KEY):
            out.setdefault("unclosed", []).append({"run_id": rid, "path": reply["path"]})
            continue
        out["closed"].append(rid)
        out["released"].extend(x for x in reply["released"] if x not in out["released"])
        out["superseded"].extend(reply.get("superseded", ()))
    return out


ABANDONED_WITH_KEY = "abandoned_with"
RESEARCH_LABEL = "research"


def close_builds_held_after(root: Path, run_id: str, reason: str) -> list[str]:
    """Close each build sibling held ``after`` the abandoned research run *run_id*; return their run ids.

    Only a research-labelled run of a split parent record counts. Each waiting dependent gets a
    ``halted`` status file naming *reason* and ``abandoned_with``, and the parent record's run entry
    becomes ``halted`` with *reason* as its ``hold_reason``. Nothing is fired. A dependent already
    running, landed, halted or superseded is left alone, as is a run with no parent record.
    """
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.session import claimed_write

    base = Path(root)
    own = _read_json(base / contract.status_rel(run_id))
    parent_id = own.get("parent_id") if own else None
    if not isinstance(parent_id, str) or not parent_id:
        parent_id = _own_parent_id(base, run_id, contract)
    if not parent_id:
        return []
    record_path = base / contract.parent_record_rel(parent_id)
    data = _read_json(record_path)
    if data is None:
        return []
    try:
        parent = contract.ParentRecord.from_json(data)
    except (ValueError, KeyError, TypeError):
        return []
    if not any(r.run_id == run_id and r.label == RESEARCH_LABEL for r in parent.runs):
        return []
    waiting = (contract.STATUS_AFTER, contract.STATUS_QUEUED)
    closed: list[str] = []
    for run in parent.runs:
        if run_id not in run.after:
            continue
        status_path = base / contract.status_rel(run.run_id)
        prior = _read_json(status_path)
        status = prior.get("status") if prior else run.status
        if status not in waiting or contract.read_superseded_by(base, run.run_id) is not None:
            continue
        entry = {
            "status": contract.STATUS_HALTED,
            "parent_id": parent_id,
            "reason": reason,
            ABANDONED_WITH_KEY: run_id,
        }
        claimed_write.replace_text(status_path, json.dumps(entry, sort_keys=True) + "\n")
        closed.append(run.run_id)
    if closed:
        for item in data.get("runs", ()):
            if item.get("run_id") in closed:
                item["status"] = contract.STATUS_HALTED
                item["hold_reason"] = reason
        claimed_write.replace_text(record_path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    return closed


def _own_parent_id(base: Path, run_id: str, contract: Any) -> Optional[str]:
    copy = _read_json(base / contract.run_parent_copy_rel(run_id))
    parent_id = copy.get("parent_id") if copy else None
    return parent_id if isinstance(parent_id, str) and parent_id else None


DISCHARGED_BY_KEY = "discharged_by"
DISCHARGING_STATUSES: frozenset[str] = frozenset({"ran", "discharged"})


@dataclass(frozen=True)
class RunClose:
    """One close that may have paid legs: a plan-run's record or a run-less entry.

    For a run-less close ``run_id`` is the entry's repo-relative path and ``legs`` holds
    only ``completion-entry``.
    """

    run_id: str
    plan_rel: Optional[str] = None
    source_memo: Optional[str] = None
    claimed_batons: tuple[str, ...] = ()
    completion_entry: Optional[str] = None
    legs: Mapping[str, LegResult] | None = None
    review_receipt: Optional[str] = None
    run_base_sha: Optional[str] = None
    terminal_sha: Optional[str] = None


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _parse_close(record: dict[str, Any], run_id: str, now: datetime) -> RunClose:
    legs: dict[str, LegResult] = {}
    settled = record.get("settled") or {}
    if not isinstance(settled, dict):
        raise ValueError("settled is not a mapping")
    for leg, entry in settled.items():
        if leg not in RUN_BOUND_LEGS or not isinstance(entry, dict):
            raise ValueError(f"bad settled leg: {leg!r}")
        legs[leg] = LegResult(str(entry.get("status")), str(entry.get("detail", "")))
    legs.update(_resolve(record, run_id, now))
    batons = record.get("claimed_batons") or []
    if not isinstance(batons, list):
        raise ValueError("claimed_batons is not a list")
    return RunClose(
        run_id=run_id,
        plan_rel=_str_or_none(record.get("plan_rel")),
        source_memo=_str_or_none(record.get("source_memo")),
        claimed_batons=tuple(str(b) for b in batons),
        completion_entry=_str_or_none(record.get("completion_entry")),
        legs=legs,
        review_receipt=_str_or_none(record.get("review_receipt")),
        run_base_sha=_str_or_none(record.get("run_base_sha")),
        terminal_sha=_str_or_none(record.get("terminal_sha")),
    )


def session_run_closes(
    root: Path, sid: str, now: datetime, since: Optional[float] = None
) -> tuple[list[RunClose], list[str]]:
    """Return ``(closes, unreadable)`` for the plan-run records *sid* wrote, oldest first.

    Files with ``st_mtime`` before *since* (epoch seconds) are skipped on ``stat`` alone.
    A record without ``session_id`` (WS1 era) is never attributed. A malformed record is
    named in *unreadable* (repo-relative), never dropped.
    """
    jobs = Path(root) / ".coordinator-local" / "close-jobs"
    found: list[tuple[float, str, RunClose]] = []
    unreadable: list[str] = []
    for path in jobs.glob("*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if since is not None and mtime < since:
            continue
        rel = close_job_path(path.stem)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("legs"), dict):
                raise ValueError("not a close-job record")
            if data.get("session_id") != sid:
                continue
            found.append((mtime, path.stem, _parse_close(data, path.stem, now)))
        except (OSError, ValueError):
            unreadable.append(rel)
    found.sort(key=lambda item: (item[0], item[1]))
    return [close for _, _, close in found], sorted(unreadable)


def run_less_close(root: Path, sid: str) -> Optional[RunClose]:
    """The close keyed on *sid*'s own filled completion entry, or ``None``.

    One glob on the session's sid6 suffix. The entry must carry ``authored_by == sid``,
    no ``run_id`` and no scaffold residue; it pays only ``completion-entry``.
    """
    from coordinator_core.frontmatter.schema_validate import parse_frontmatter
    from coordinator_core.ops.coordinator_complete_entry import scaffold_residue_fields

    base = Path(root)
    for path in sorted(base.glob(f"archive/completed/*/*-{sid[-6:]}.md"), reverse=True):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = parse_frontmatter(text).get("frontmatter") or {}
        if fm.get("authored_by") != sid or fm.get("run_id"):
            continue
        if scaffold_residue_fields(str(path)):
            continue
        rel = path.relative_to(base).as_posix()
        return RunClose(
            run_id=rel,
            completion_entry=rel,
            legs={"completion-entry": LegResult("ran", rel)},
        )
    return None


def session_closes(
    root: Path, sid: str, now: datetime, since: Optional[float] = None
) -> tuple[list[RunClose], list[str]]:
    """``session_run_closes`` with *sid*'s run-less close (if any) prepended, oldest first."""
    closes, unreadable = session_run_closes(root, sid, now, since)
    run_less = run_less_close(root, sid)
    if run_less is not None:
        closes = [run_less, *closes]
    return closes, unreadable


def dir_birth_time(path: Path) -> Optional[float]:
    """Creation time (epoch seconds) of *path*, or ``None`` when the platform has none.

    Never ``st_mtime`` (advances per entry added) and never POSIX ``st_ctime`` (inode change).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    birth = getattr(st, "st_birthtime", None)
    if birth is None and os.name == "nt":
        birth = st.st_ctime
    return None if birth is None else float(birth)


def discharge(
    directives: Iterable[dict[str, Any]],
    leg_of: Callable[[dict[str, Any]], Optional[str]],
    closes: Iterable[RunClose],
    eligible: Optional[Callable[[dict[str, Any], RunClose], bool]] = None,
    unreadable: Iterable[str] = (),
) -> dict[str, Any]:
    """Stamp ``discharged_by`` on every directive and return the gate payload.

    ``leg_of`` maps a directive to its run-bound leg (``None`` for an unmapped one).
    A mapped directive is discharged by the latest close (last in *closes*) whose leg
    status is in ``DISCHARGING_STATUSES`` and for which ``eligible`` holds. Payload:
    ``{applies, run_ids, outstanding, discharged, verdict, reason}``; ``verdict`` is
    ``indeterminate`` whenever *unreadable* is non-empty.
    """
    ordered = list(closes)
    applies = bool(ordered)
    discharged: dict[str, str] = {}
    outstanding: list[str] = []
    for directive in directives:
        directive[DISCHARGED_BY_KEY] = None
        leg = leg_of(directive)
        if leg is None:
            continue
        did = str(directive.get("id"))
        for close in reversed(ordered):
            result = (close.legs or {}).get(leg)
            if result is None or result.status not in DISCHARGING_STATUSES:
                continue
            if eligible is not None and not eligible(directive, close):
                continue
            directive[DISCHARGED_BY_KEY] = close.run_id
            discharged[did] = close.run_id
            break
        else:
            if applies:
                outstanding.append(did)
    bad = list(unreadable)
    if bad:
        verdict, reason = "indeterminate", f"unreadable close-job records: {', '.join(bad)}"
    else:
        verdict, reason = ("applicable" if applies else "not-applicable"), ""
    return {
        "applies": applies,
        "run_ids": [close.run_id for close in ordered],
        "outstanding": outstanding,
        "discharged": discharged,
        "verdict": verdict,
        "reason": reason,
    }
