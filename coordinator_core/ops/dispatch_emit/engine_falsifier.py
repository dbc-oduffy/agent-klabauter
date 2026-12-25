"""The recorded falsifier: `dispatch.record_falsifier` stores a command the engine saw fail, and
`apply_engine_verdict` reruns it at close and writes the engine's own verdict over the judge's.

Invariants: only exit 0 is a pass; an engine pass never raises a non-met criterion; a record is
write-once; nothing an agent wrote is read as proof that the command ran.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional

from coordinator_core.execute_plan_assemble.falsifier_run import FalsifierObservation, command_argv, run_recorded_falsifier
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id

OP_NAME = "dispatch.record_falsifier"
RECORD_FILE = "falsifier.json"

_XS_KINDS = ("xs_test", "xs_none")
_KINDS = ("criterion", *_XS_KINDS)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_PASSED_RE = re.compile(r"\b[1-9]\d* passed\b")
_NON_CODE_REASON = "no failing test is possible: every declared write is non-code and no test target is owed"


#: Seconds of an op's remaining time the rerun leaves for the landing around it.
_LANDING_HEADROOM_S = 5.0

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


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.record_falsifier": run a falsifier now and record it for the run's close only if it fails.

    Params `{run_id, kind, authored_by}` plus, for kind `criterion` or `xs_test`, `{how, expected_when_true}`
    (`how` carries one backticked command, run without a shell in the repo root, 20 s bound), or for kind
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
        observed = run_recorded_falsifier(how, repo_root=root, timeout_s=_timeout_s())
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


def _run_at_close(root: Path, how: str, kind: Optional[str]) -> dict:
    """Run the command outside the landing's own leg budget, inside what the caller's timeout leaves."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    with land_deadline.excepted() as left:
        bound = _timeout_s()
        if left is not None:
            bound = min(bound, left - _LANDING_HEADROOM_S)
        if bound <= 0:
            reason = "falsifier not run: too little of the op's time was left"
            return {"exit_code": None, "output": reason, "status": "indeterminate", "reason": reason}
        return _outcome(run_recorded_falsifier(how, repo_root=root, timeout_s=bound), kind)


def _engine_run(root: Path, run_id: str, plan_rel: Optional[str], xs: bool) -> dict:
    """`_judge_run`, once per op call, naming the EM's hand-close when the engine could not decide."""
    memo = _CALL_RESULTS.get()
    key = (str(root), run_id, plan_rel, xs)
    if memo is not None and key in memo:
        return dict(memo[key])
    engine = _judge_run(root, run_id, plan_rel, xs)
    if engine["status"] == "indeterminate" and not xs:
        engine["next"] = (
            "run the check yourself, then plan-status-transition stamp-implemented --plan "
            f"{plan_rel or '<plan>'} --falsifier-verdict pass --falsifier-output <output> --prose <what it showed>"
        )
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
        return {**_run_at_close(root, how, record["kind"]), "record_run_id": source, "how": how}
    if not ask:
        how, problem = _plan_how(root, plan_rel)
        if problem:
            return {"status": "indeterminate", "reason": problem}
        if how:
            return {**_run_at_close(root, how, None), "how": how}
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
    """Rerun the run's falsifier and write the result into `inline_review.criterion`, in place.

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
