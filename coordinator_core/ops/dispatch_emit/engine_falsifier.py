"""The recorded falsifier: `dispatch.record_falsifier` stores a command the engine saw fail, and
`apply_engine_verdict` writes the result of its detached rerun over the judge's.

Invariants: only exit 0 is a pass; an engine pass never raises a non-met criterion; a record is
write-once; nothing an agent wrote is read as proof that the command ran.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Iterator, Mapping, Optional

from coordinator_core.execute_plan_assemble.falsifier_run import FalsifierObservation, command_argv
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id

OP_NAME = "dispatch.record_falsifier"
RECORD_FILE = "falsifier.json"

_XS_KINDS = ("xs_test", "xs_none")
_KINDS = ("criterion", *_XS_KINDS)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_PASSED_RE = re.compile(r"\b[1-9]\d* passed\b")
_NON_CODE_REASON = "no failing test is possible: every declared write is non-code and no test target is owed"


#: Seconds `dispatch.record_falsifier` waits for its job before replying pending.
_RECORD_WAIT_S = 20.0

HELD_FILE = "falsifier-held.json"
_SETTLE_MODULE = "coordinator_core.ops.dispatch_emit.falsifier_settle"

#: Results of the current op call, so a landing that retries its body runs the command once.
_CALL_RESULTS: ContextVar[Optional[dict]] = ContextVar("engine_falsifier_call_results", default=None)


@contextmanager
def one_run_per_call() -> Iterator[None]:
    """Within this block a falsifier runs at most once per run, plan and size; a nested block shares the outer one."""
    if _CALL_RESULTS.get() is not None:
        yield
        return
    token = _CALL_RESULTS.set({})
    try:
        yield
    finally:
        _CALL_RESULTS.reset(token)


def _timeout_s() -> float:
    from coordinator_core.execute_plan_assemble.close_out_and_stamp import L_PLUS_FALSIFIER_TIMEOUT_S

    return L_PLUS_FALSIFIER_TIMEOUT_S


def _record_dir(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(root, run_id)


def close_job_dir(root: Path, run_id: str) -> Path:
    """Where the close keeps the run's falsifier job and held criterion: the record dir, or
    `.coordinator-local/falsifier-runs/<run>` for a run that had none when its first job started. That choice stays
    when a halt makes the record dir later.

    trap: never create a record dir here. `write_proof.unproven` judges every run that has one, so a run
    without records would be refused its whole landing."""
    home = _record_dir(root, run_id)
    local = Path(root) / ".coordinator-local" / "falsifier-runs" / run_id
    return home if home.is_dir() and not local.is_dir() else local


def _run_json(root: Path, run_id: str) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    try:
        return rl.read_run(_record_dir(root, run_id))
    except (OSError, ValueError):
        return None


def _predecessors(root: Path, run_id: str) -> list[str]:
    """`run_id` then its ancestors, nearest first: `resumed_from`, the `chain_parent` a staged run was
    expanded from, and a superseded ask id. Never a successor or a sibling run."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id

    out = [run_id]
    queue = [run_id]
    while queue and len(out) <= rl.CARRIED_HOP_CAP:
        run = _run_json(root, queue.pop(0)) or {}
        superseded = run.get(rl.SUPERSEDES_FIELD)
        for prev in (
            run.get(rl.RESUMED_FROM_FIELD),
            run.get(rl.CHAIN_PARENT_FIELD),
            superseded if is_ask_run_id(superseded) else None,
        ):
            if isinstance(prev, str) and safe_id(prev) and prev not in out:
                out.append(prev)
                queue.append(prev)
    return out


def _step_emitted(root: Path, lineage: list[str]) -> bool:
    from coordinator_core.ops.dispatch_emit.requirements_ledger import FALSIFIER_STEP_FIELD

    return any((_run_json(root, r) or {}).get(FALSIFIER_STEP_FIELD) is True for r in lineage)


def _staged(root: Path, run_id: str) -> bool:
    """True when the run, or a run it was expanded into, has a staged manifest."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    run = _run_json(root, run_id) or {}
    children = run.get(rl.SUCCESSORS_FIELD)
    ids = [run_id, run.get(rl.CONTINUED_BY_FIELD), *(children if isinstance(children, list) else [])]
    return any(
        isinstance(i, str) and safe_id(i) and (_record_dir(root, i) / "manifest.json").is_file() for i in ids
    )


def _record_path(root: Path, run_id: str) -> Path:
    return _record_dir(root, run_id) / RECORD_FILE


def _is_pytest(how: str) -> bool:
    argv = command_argv(how)
    if not argv:
        return False
    name = PurePosixPath(argv[0].replace("\\", "/")).name.lower().removesuffix(".exe")
    if name in ("pytest", "py.test"):
        return True
    return name.startswith("python") and argv[1:3] == ["-m", "pytest"]


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _refuse(why: str) -> dict:
    return {"recorded": False, "error": f"{OP_NAME} refused: {why}"}


def _record_run(root: Path, run_id: str, how: str, kind: str) -> Optional[FalsifierObservation]:
    """The observation of *how* from its own job, waiting `_RECORD_WAIT_S`; None while it still runs.

    A finished job for the same command is collected once, whatever HEAD has done since."""
    from coordinator_core.ops.dispatch_emit import falsifier_job

    job_dir = _record_dir(root, run_id) / "falsifier-record"
    job = falsifier_job.read(job_dir)
    if job is None or job.get("how") != how or (job.get("state") == "running" and not falsifier_job._live(job)):
        job = falsifier_job.start(root, job_dir, how, kind, [], _timeout_s(), None)
    deadline = time.monotonic() + _RECORD_WAIT_S
    while job.get("state") == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        job = falsifier_job.read(job_dir) or job
    if job.get("state") != "done":
        return None
    (job_dir / falsifier_job.JOB_FILE).unlink(missing_ok=True)
    exit_code = job.get("exit_code")
    return FalsifierObservation(
        ran=bool(job.get("ran")), exit_code=exit_code, output=str(job.get("output") or ""), passed=exit_code == 0,
    )


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.record_falsifier": run a falsifier now and record it for the run's close only if it fails.

    Params `{run_id, kind, authored_by}` plus, for kind `criterion` or `xs_test`, `{how, expected_when_true}`
    (`how` carries one backticked command, run without a shell in the repo root, in a detached job; a command
    still running after 20 s replies `{recorded: false, pending: true, next}` and the same call sent again
    collects its result), or for kind
    `xs_none` a non-blank `reason` recording that no failing test is possible. Writes `falsifier.json` in the
    run's record dir and replies `{recorded: true, path, falsifier_exit_code}`. Refuses with `{recorded: false, error}`
    and no write: no backticked command, an indeterminate run, a command that already passes, an `xs_test`
    that is not pytest exiting 1, an existing record, or a staged run (an XS record may still be made when
    the lineage has none)."""
    params = params if isinstance(params, dict) else {}
    if repo_root is None:
        return _refuse("no repo root on the request; call it from inside the repository")
    root = Path(repo_root)
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment; pass the run's own id")
    kind = params.get("kind")
    if kind not in _KINDS:
        return _refuse(f"kind must be one of {', '.join(_KINDS)}")
    authored_by = _text(params.get("authored_by"))
    if not authored_by:
        return _refuse("authored_by must name the agent that wrote the falsifier")
    uncovered = params.get("uncovered")
    uncovered = [] if uncovered is None else uncovered
    if not isinstance(uncovered, list) or not all(_text(one) for one in uncovered):
        return _refuse("uncovered must be a list of texts, one for each clause the command cannot see; [] for none")
    if kind == "xs_none" and uncovered:
        return _refuse("uncovered goes with a command; xs_none has none, so say it in reason")

    path = _record_path(root, run_id)
    if path.is_file():
        return _refuse(f"{run_id} already has a falsifier record, which is write-once; keep it")
    if _staged(root, run_id):
        if kind not in _XS_KINDS:
            return _refuse(f"{run_id} is already staged; a criterion falsifier is recorded before the plan legs")
        if any(_record_path(root, r).is_file() for r in _predecessors(root, run_id)):
            return _refuse(f"{run_id} already has a falsifier record in its lineage; keep it")

    record: dict = {"run_id": run_id, "kind": kind, "authored_by": authored_by}
    if kind == "xs_none":
        reason = _text(params.get("reason"))
        if not reason:
            return _refuse("xs_none needs a non-blank reason saying why no failing test is possible")
        record["reason"] = reason
        exit_code = None
    else:
        how, expected = _text(params.get("how")), _text(params.get("expected_when_true"))
        if not how or not _BACKTICK_RE.search(how):
            return _refuse("how must carry one backticked command, for example `python3 -m pytest path::test`")
        if not expected:
            return _refuse("expected_when_true must say what the command shows once the criterion holds")
        if kind == "xs_test" and not _is_pytest(how):
            return _refuse("an xs_test command must be pytest; record kind criterion or xs_none otherwise")
        observed = _record_run(root, run_id, how, kind)
        if observed is None:
            return {"recorded": False, "pending": True, "next": "send the same call again"}
        if not observed.ran:
            return _refuse(f"the run was indeterminate ({observed.output}); fix the command and record again")
        if observed.exit_code == 0:
            return _refuse("the command already passes; write one that fails until the change is made")
        if kind == "xs_test" and observed.exit_code != 1:
            return _refuse(
                f"an xs_test must exit 1 (a failing test), not {observed.exit_code} (collection or missing-file "
                f"error); import what the fix adds inside the test body. Output tail: {observed.output[-800:]}"
            )
        record.update(how=how, expected_when_true=expected)
        if uncovered:
            record["uncovered"] = uncovered
        record["observed"] = {"exit_code": observed.exit_code, "output": observed.output}
        exit_code = observed.exit_code

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
            fh.write("\n")
    except FileExistsError:
        return _refuse(f"{run_id} already has a falsifier record, which is write-once; keep it")
    # trap: a nonzero top-level `exit_code` makes the command line print this success as FAILED in-band.
    return {"recorded": True, "path": path.relative_to(root).as_posix(), "falsifier_exit_code": exit_code}


def _find_record(root: Path, lineage: list[str], xs: bool) -> tuple[Optional[str], Optional[dict]]:
    """(run id, record) of the nearest usable record; above XS only a `criterion` record is usable.
    An unreadable record file yields (run id, {}) so it is never skipped for an older one."""
    for rid in lineage:
        path = _record_path(root, rid)
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return rid, {}
        if not isinstance(record, dict) or record.get("kind") not in _KINDS:
            return rid, {}
        if xs or record["kind"] == "criterion":
            return rid, record
    return None, None


def _plan_how(root: Path, plan_rel: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(how, problem) from the plan's `prime_exit_criterion.falsifier`; (None, None) when it names none."""
    if not plan_rel:
        return None, None
    import yaml

    from coordinator_core.frontmatter.primitives import split_frontmatter

    try:
        split = split_frontmatter((root / plan_rel).read_text(encoding="utf-8"))
        doc = yaml.safe_load(split.fm_text) if split is not None else None
    except (OSError, ValueError, yaml.YAMLError):
        return None, f"the plan {plan_rel} could not be read"
    block = doc.get("prime_exit_criterion") if isinstance(doc, dict) else None
    falsifier = block.get("falsifier") if isinstance(block, dict) else None
    how = falsifier.get("how") if isinstance(falsifier, dict) else None
    return (how, None) if _text(how) else (None, None)


def _all_non_code(root: Path, run_id: str) -> bool:
    """True when the run's staged manifest declares no review-owed code path and no test target."""
    try:
        manifest = json.loads((_record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(manifest, dict)
        and manifest.get("review_code_paths") == []
        and not manifest.get("test_targets")
    )


def _outcome(observed: FalsifierObservation, kind: Optional[str]) -> dict:
    output = observed.output.strip() or f"exit {observed.exit_code} (no output)"
    out = {"exit_code": observed.exit_code, "output": output}
    if not observed.ran:
        return {**out, "status": "indeterminate", "reason": f"falsifier indeterminate: {output[-300:]}"}
    if observed.exit_code != 0:
        return {**out, "status": "fail", "reason": f"falsifier exited {observed.exit_code} at close"}
    if kind == "xs_test" and not _PASSED_RE.search(output):
        return {**out, "status": "fail", "reason": "the recorded test reported no passed test at close"}
    return {**out, "status": "pass", "reason": "falsifier exited 0 at close"}


def _operator_result(root: Path, plan_rel: Optional[str]) -> Optional[dict]:
    """The result of a plan declaring `falsifier.mode: operator`, judged on its attestation; None otherwise."""
    if not plan_rel:
        return None
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.git.run import git_out
    from coordinator_core.ops.operator_attestation import attested

    try:
        split = split_frontmatter((root / plan_rel).read_text(encoding="utf-8").replace("\r\n", "\n"))
    except (OSError, ValueError):
        return None
    if split is None:
        return None

    def run_git(args: list) -> str:
        out = git_out(["-C", str(root), *args])
        if out is None:
            raise RuntimeError("git command failed")
        return out

    receipt, problem = attested(split.fm_text, run_git=run_git)
    if receipt:
        return {"status": "not_applicable", "reason": receipt}
    if problem:
        return {"status": "indeterminate", "reason": problem}
    return None


def job_result(job: Mapping, kind: Optional[str]) -> dict:
    """The engine result of a finished `falsifier_job` job, with its `commit`, `blobs` and `elapsed_secs`."""
    exit_code = job.get("exit_code")
    observed = FalsifierObservation(
        ran=bool(job.get("ran")), exit_code=exit_code, output=str(job.get("output") or ""), passed=exit_code == 0,
    )
    out = _outcome(observed, kind)
    out.update({k: job[k] for k in ("commit", "blobs", "elapsed_secs") if k in job})
    return out


def _run_at_close(root: Path, run_id: str, plan_rel: Optional[str], how: str, kind: Optional[str]) -> dict:
    """The current result of the run's falsifier job; else start the job and return `pending`."""
    from coordinator_core.ops.dispatch_emit import falsifier_job

    try:
        job_dir = close_job_dir(root, run_id)
        paths = falsifier_job.declared_paths(root, run_id, plan_rel)
        stale = None
        job = falsifier_job.read(job_dir)
        if job is not None and job.get("state") == "done" and job.get("ran"):
            stale = falsifier_job.stale_reason(root, job, how, paths)
            if stale is None:
                return job_result(job, kind)
        job = falsifier_job.start(
            root, job_dir, how, kind, paths, _timeout_s(),
            {"module": _SETTLE_MODULE, "function": "settle", "run_id": run_id},
        )
        if job.get("state") == "done":
            moved = falsifier_job.stale_reason(root, job, how, paths) if job.get("ran") else None
            if moved is None:
                return job_result(job, kind)
            return {"exit_code": None, "output": moved, "status": "indeterminate", "reason": moved}
    except (OSError, ValueError) as exc:
        reason = f"the falsifier job could not start: {type(exc).__name__}: {exc}"
        return {"exit_code": None, "output": reason, "status": "indeterminate", "reason": reason}
    reason = f"{stale}; running it again" if stale else "falsifier running outside the op"
    return {
        "exit_code": None, "output": reason, "status": "indeterminate", "pending": True, "reason": reason,
        "next": "none needed: the engine closes the run itself when the command ends, and starts it again once if it dies",
    }


def read_held(root: Path, run_id: str) -> dict:
    """`falsifier-held.json` (`{held_criterion, restarts}`), {} when absent or unreadable."""
    try:
        doc = json.loads((close_job_dir(root, run_id) / HELD_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def write_held(root: Path, run_id: str, doc: Mapping) -> None:
    """Replace `falsifier-held.json` atomically."""
    path = close_job_dir(root, run_id) / HELD_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{HELD_FILE}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def hand_close_next(plan_rel: Optional[str]) -> str:
    """The EM's hand-close instruction for a result the engine could not decide."""
    return (
        "run the check yourself, then plan-status-transition stamp-implemented --plan "
        f"{plan_rel or '<plan>'} --falsifier-verdict pass --falsifier-output <output> --prose <what it showed>"
    )


def _engine_run(root: Path, run_id: str, plan_rel: Optional[str], xs: bool) -> dict:
    """`_judge_run`, once per op call, naming the EM's hand-close when the engine could not decide."""
    memo = _CALL_RESULTS.get()
    key = (str(root), run_id, plan_rel, xs)
    if memo is not None and key in memo:
        return dict(memo[key])
    engine = _judge_run(root, run_id, plan_rel, xs)
    if engine["status"] == "indeterminate" and not xs and "next" not in engine:
        engine["next"] = hand_close_next(plan_rel)
    if memo is not None:
        memo[key] = dict(engine)
    return engine


def _judge_run(root: Path, run_id: str, plan_rel: Optional[str], xs: bool) -> dict:
    from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id

    lineage = _predecessors(root, run_id)
    source, record = _find_record(root, lineage, xs)
    ask = any(is_ask_run_id(r) or _run_json(root, r) is not None for r in lineage)

    if not ask:
        operator = _operator_result(root, plan_rel)
        if operator is not None:
            return operator
    if record is not None:
        if record.get("kind") == "xs_none" and _text(record.get("reason")):
            return {"status": "not_possible", "reason": record["reason"], "record_run_id": source}
        how = _text(record.get("how"))
        observed = record.get("observed")
        seen = observed.get("exit_code") if isinstance(observed, dict) else None
        if not how or not isinstance(seen, int) or seen == 0:
            return {"status": "indeterminate", "reason": f"unreadable falsifier record of {source}"}
        return {**_run_at_close(root, run_id, plan_rel, how, record["kind"]), "record_run_id": source, "how": how}
    if not ask:
        how, problem = _plan_how(root, plan_rel)
        if problem:
            return {"status": "indeterminate", "reason": problem}
        if how:
            return {**_run_at_close(root, run_id, plan_rel, how, None), "how": how}
    if xs and _all_non_code(root, run_id):
        return {"status": "not_possible", "reason": _NON_CODE_REASON}
    if ask and not _step_emitted(root, lineage):
        return {"status": "not_applicable", "reason": "the run was emitted without the step that records a falsifier"}
    if ask:
        reason = "no recorded falsifier"
        if xs:
            reason += f": record a failing test ({OP_NAME} kind xs_test) or why none is possible (kind xs_none)"
        return {"status": "indeterminate", "reason": reason}
    return {"status": "not_applicable", "reason": "no falsifier recorded or named by the plan"}


def apply_engine_verdict(
    root: Path, run_id: str, plan_rel: Optional[str], inline_review: object, xs: bool,
    *, engine: Optional[dict] = None,
) -> Optional[dict]:
    """Write the run's falsifier result into `inline_review.criterion`, in place; the command runs in a
    detached job, so the result may be `indeterminate` with `pending: true`.

    Returns the `engine_run` mapping (`status` pass, fail, indeterminate, not_possible or
    not_applicable, plus `reason`) for the caller's reply, or None when there is no criterion. Any
    `engine_run` already on the criterion is discarded. A `met` criterion becomes `not_met` on fail
    and `indeterminate` on indeterminate; no other status changes. *engine* is a result this same
    call already computed, applied without rerunning; never pass one read from a caller's reply."""
    criterion = inline_review.get("criterion") if isinstance(inline_review, dict) else None
    if not isinstance(criterion, dict):
        return None
    held = criterion.get("falsifier")
    falsifier = dict(held) if isinstance(held, dict) else {}
    falsifier.pop("engine_run", None)
    engine = dict(engine) if engine else _engine_run(Path(root), run_id, plan_rel, xs)
    status = engine["status"]
    if engine.get("pending") and criterion.get("status") == "met":
        held_criterion = copy.deepcopy(criterion)
        if falsifier:
            held_criterion["falsifier"] = copy.deepcopy(falsifier)
        else:
            held_criterion.pop("falsifier", None)
        write_held(Path(root), run_id, {**read_held(Path(root), run_id), "held_criterion": held_criterion})
    falsifier["engine_run"] = engine
    criterion["falsifier"] = falsifier
    if status == "not_possible":
        falsifier["output"] = engine["reason"]
        criterion["falsifier_not_possible"] = engine["reason"]
        return dict(engine)
    if status == "not_applicable":
        return dict(engine)
    output = engine.get("output") or engine["reason"]
    falsifier.update(
        present=True,
        ran=engine.get("exit_code") is not None,
        verdict=status,
        exit_code=engine.get("exit_code"),
        output=output,
        output_anchor=output,
    )
    if status != "pass" and criterion.get("status") == "met":
        criterion["status"] = "not_met" if status == "fail" else "indeterminate"
        criterion["reason"] = engine["reason"]
        criterion["deviations"] = [*(criterion.get("deviations") or []), engine["reason"]]
    return dict(engine)
