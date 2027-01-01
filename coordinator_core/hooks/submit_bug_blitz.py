"""coordinator_core.hooks.submit_bug_blitz — PreToolUse(Workflow): the EM's submission of a bug blitz
IS the running Workflow.

The EM's one act is `Workflow({name: "coordinator:bug-blitz", args: {targets: "red-set | backlog |
failing-tests: <node ids> | <path to a file or dir>"}})`. An inline node-id list is written one id per line to a file
in the run's own dir and parsed through the same parser as a file target. The harness resolves `name` to the plugin's `workflows/bug-blitz.js` stub before any
PreToolUse hook runs; this hook then parses the targets, mints one TF row per failing test file, emits the
bug grind through `dispatch.emit`'s queue route (run token, receipt, script), writes `decisions.json`
beside the receipt and answers allow + `updatedInput` = `{scriptPath, args}`, so the call the EM made
launches the emitted run in the background. Its completion notification is the EM's one wake.

`args` shape: `{targets: str}` plus optional `appetite`, `limit` (int), `budget_tokens` (int; absent means
no ceiling — engine runs are never capped by default — and rows past a named one are not admitted). Any other key
denies. `targets` names no suite tier and carries no Tier-U decision: verification runs through the
targeted test runner, so no grant record is ever written here.

A submission whose every named target is declined is denied, listing each declined row and its reason; no
run token is minted. Like every deny here, the op resolves it at the guard-level point, so at `log` level the
caller gets a clipped one-line advisory and the call runs unrewritten.

Negative spec: never launches a process — the harness runs the rewritten call. Never writes a Tier-U grant.
Never denies a Workflow call that does not name the stub. Never runs on main, the default branch or a
detached HEAD.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from coordinator_core.bug_blitz.contract import (
    SCRATCH_ROOT,
    STUB_NAME,
    MintRows,
    ParseResult,
    ParseTargets,
    TargetSpec,
    blitz_revisions_rel,
    blitz_script_rel,
    run_tag,
)
from coordinator_core.bug_blitz.evidence import BACKLOG_DIR
from coordinator_core.hooks._envelope import deny, no_advisory, payload_of, rewrite_input
from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.grind_commit_contract import BASELINE_DIRTY_KEY, run_write_roots, under_roots
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER

GUARD_NAME = "submit-bug-blitz"
SUBMIT_NAME = f"coordinator:{STUB_NAME}"
PROFILE = "bug"
QUEUE_DIR = BACKLOG_DIR
DECISIONS_FILE = "decisions.json"
SUBMIT_KEY_FILE = "submit-key.json"
_ALLOWED_ARGS = frozenset({"targets", "appetite", "limit", "budget_tokens", "rulings"})
_ARGS_SHAPE = (
    'args: {targets: "red-set | backlog | failing-tests: <node ids> | <path>"}, optional appetite, limit, budget_tokens, '
    'rulings ("<text>" | [{match, ruling}])'
)

EmitFn = Callable[[dict, Path], dict]
ResolveFn = Callable[[str, Path], TargetSpec]


def is_submission(payload: Mapping[str, Any]) -> bool:
    """True for a Workflow call naming the stub, bare or plugin-namespaced."""
    if payload.get("tool_name") != "Workflow":
        return False
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return False
    name = tool_input.get("name")
    return isinstance(name, str) and (name == STUB_NAME or name.endswith(":" + STUB_NAME))


def _refuse(text: str) -> dict:
    return deny("PreToolUse", f"{text}\nInstead: Submit shape: `Workflow({{name: \"{SUBMIT_NAME}\", {_ARGS_SHAPE}}})`.")


def _check_args(args: Any) -> tuple[Optional[dict], Optional[str]]:
    """(validated args, refusal)."""
    if isinstance(args, str):
        args = {"targets": args}
    if not isinstance(args, dict):
        return None, "args must be an object carrying targets."
    extra = sorted(set(args) - _ALLOWED_ARGS)
    if extra:
        return None, f"unknown args: {', '.join(extra)}."
    targets = args.get("targets")
    if not isinstance(targets, str) or not targets.strip():
        return None, "targets is required."
    appetite = args.get("appetite")
    if appetite is not None and not (isinstance(appetite, str) and appetite.strip()):
        return None, "appetite must be a non-empty string."
    for key in ("limit", "budget_tokens"):
        value = args.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            return None, f"{key} must be a positive integer."
    out = {**args, "targets": targets.strip()}
    out.pop("rulings", None)
    if args.get("rulings") is not None:
        from coordinator_core.bug_blitz.rulings import parse_rulings

        rulings, bad = parse_rulings(args["rulings"])
        if bad:
            return None, bad
        if rulings:
            out["rulings"] = rulings
    return out, None


def _branch_refusal(root: Path) -> Optional[str]:
    # Remedy leads: the harness clips a deny reason to ~80 chars.
    # The grind lands by commit on the checked-out branch, so only the two shapes where that
    # commit is unrecoverable or unreachable refuse: the default branch (a land there is a
    # merge to main) and a detached HEAD. Any other branch, work/* or a stamp branch like
    # <owner>/<box>/<topic>, is legitimate; day_branch_assert only warns on non-work/* too.
    from coordinator_core.git.git_state import head_branch

    branch = head_branch(root)
    if not branch or branch == "HEAD":
        return "Check out the day branch: HEAD is detached."
    if branch in _DEFAULT_BRANCHES:
        return f"Check out a work branch: {branch} is the default branch."
    return None


_DEFAULT_BRANCHES = frozenset({"main", "master"})


def _default_resolve(raw: str, root: Path) -> TargetSpec:
    from coordinator_core.bug_blitz.evidence import resolve_target

    return resolve_target(raw, root)


def _inline_ids(raw: str) -> Optional[list[str]]:
    from coordinator_core.bug_blitz.evidence import inline_node_ids

    return inline_node_ids(raw)


def _inline_file_name() -> str:
    from coordinator_core.bug_blitz.evidence import INLINE_FILE

    return INLINE_FILE


def _write_inline(ids: list[str], run_dir: Path) -> Path:
    from coordinator_core.bug_blitz.evidence import write_inline_targets

    return write_inline_targets(ids, run_dir)


def _no_inline_ids_text() -> str:
    from coordinator_core.bug_blitz.evidence import INLINE_PREFIX, accepted_forms

    return f"`{INLINE_PREFIX}` names no node ids. {accepted_forms()}"


def _clip(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} chars)"


def _default_parse(spec: TargetSpec) -> ParseResult:
    from coordinator_core.bug_blitz.evidence import parse_targets

    return parse_targets(spec)


def _open_surfaces(root: Path) -> Iterator[str]:
    """The surface file of each open backlog row, read one row at a time; "" for a row whose surface cannot be read."""
    for path in sorted((root / QUEUE_DIR).glob("*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            yield ""
            continue
        if re.search(r"^status:[ \t]*['\"]?open\b", text, re.MULTILINE):
            surface = re.search(r"^surface:[ \t]*['\"]?([^\s:'\"]+)", text, re.MULTILINE)
            yield surface.group(1) if surface else ""


def _runner_refusal(root: Path, files: Iterable[str]) -> Optional[str]:
    """Why every row of this submission would end `no-runner`, else None."""
    from coordinator_core.bug_blitz.targeted_run import runnerless

    without = runnerless(root, files)
    if not without:
        return None
    more = f" and {len(without) - 1} more" if len(without) > 1 else ""
    return (
        f"No test runner in {root.as_posix()} for {without[0]}{more}: every row would fail its verify step. "
        "Python needs an interpreter with pytest; JS/TS needs vitest under pnpm, npm or yarn, or jest under pnpm."
    )


def _default_mint(root: Path, run_id: str, tests: tuple, *, target_ref: str) -> list[str]:
    from coordinator_core.bug_blitz.mint import mint_tf_rows

    return mint_tf_rows(root, run_id, tests, target_ref=target_ref, run_dir=_run_dir(root, run_id))


def _run_dir(root: Path, run_id: str) -> Path:
    return root / SCRATCH_ROOT / run_id


def _apply_rulings(root: Path, run_id: str, rows: list[str], rulings: tuple) -> tuple[list[str], list[str]]:
    from coordinator_core.bug_blitz.rulings import apply_rulings

    return apply_rulings(root, run_id, rows, rulings, _run_dir(root, run_id))


def _rulings_line(applied: list[str], unmatched: list[str], given: bool) -> str:
    if not given:
        return ""
    line = f"Rulings applied to {len(applied)} row(s)."
    if unmatched:
        line += " Matched no row: " + "; ".join(f"'{m}'" for m in unmatched) + "."
    return line


def _settle_minted(root: Path, run_id: str) -> None:
    """Land the rows this submission minted or reused in one commit; raises when the commit was refused
    (the rows it created are reaped, so the emit would find none). An empty manifest commits nothing."""
    from coordinator_core.ops.dispatch_emit.minted_records import settle

    outcome = settle(root, root, run_id, _run_dir(root, run_id), message=f"bug-blitz {run_id}: mint TF rows")
    if outcome.get("refused"):
        raise ValueError(f"the mint commit was refused, minted rows removed: {outcome['refused']}")


def _default_emit(params: dict, repo_root: Path, *, tagged_row_ids: frozenset[str] | None = None) -> dict:
    from coordinator_core.ops.dispatch_emit.grind_compose import isolation_triage_skipped
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    with isolation_triage_skipped():
        return _dispatch_emit(params, repo_root, _tagged_row_ids=tagged_row_ids, _targeted_runner=True)


def _profile_dir() -> str:
    from coordinator_core.warm.caller_context import resolve_caller_context

    plugin_root = resolve_caller_context().plugin_root
    if not plugin_root:
        raise ValueError("the coordinator plugin root did not resolve; the bug profile is unreachable")
    return str(Path(plugin_root) / "queue-profiles")


def _repo_root(cwd: object) -> Optional[Path]:
    from coordinator_core.git.repo_root import show_toplevel

    top = show_toplevel(cwd if isinstance(cwd, str) and cwd else None)
    return Path(top) if top else None


def _baseline_dirty(root: Path, session_id: str) -> list[str]:
    """Which run-write-root paths did the firing session already claim: the run close never sweeps them.
    Read in-process from the session's own claim list."""
    if not session_id:
        return []
    from coordinator_core.session.scope import own_path_claims_in_process

    # Spawn-free reader: drops absolute-stored claim entries, so the baseline can under-report.
    roots = run_write_roots(PROFILE, [QUEUE_DIR])
    try:
        claims = own_path_claims_in_process(session_id, cwd=str(root))
    except Exception:  # advisory baseline: an unreadable claim list must not refuse an emitted run
        return []
    return [p for p in claims if under_roots(p, roots)]


def _read_selection(script: Path) -> tuple[list[dict], list[str], list[str], int]:
    """(declined, not_admitted, unselected, admitted_count) from the emit receipt beside the script.

    The receipt has no `entries` key and keys a declined row `id`; the caller derives entries.
    An unreadable receipt yields empty lists and 0 (every minted id then reads as an entry).
    """
    try:
        receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], [], [], 0
    if not isinstance(receipt, dict):
        return [], [], [], 0

    def _ids(key: str) -> list[str]:
        block = receipt.get(key)
        ids = block.get("row_ids") if isinstance(block, dict) else None
        return [str(i) for i in ids] if isinstance(ids, list) else []

    declined = [
        {"row_id": str(d.get("id", d.get("row_id"))), "path": d.get("path"), "reason": d.get("reason", "")}
        for d in (receipt.get("declined") or [])
        if isinstance(d, dict) and d.get("id", d.get("row_id")) is not None
    ]
    count = receipt.get("admitted_count")
    admitted = count if isinstance(count, int) and not isinstance(count, bool) else 0
    return declined, _ids("not_admitted"), _ids("unselected"), admitted


def _account(
    script: Path, parsed: Optional[ParseResult], minted: list[str], carried: Sequence[str] = (), selection: Optional[tuple] = None,
) -> list:
    if parsed is None:
        return []
    from coordinator_core.bug_blitz.accounting import account_targets

    declined, not_admitted, unselected, _ = selection or _read_selection(script)
    excluded = {d["row_id"] for d in declined} | set(not_admitted) | set(unselected)
    entries = [m for m in minted if m not in excluded]
    return account_targets(parsed.tests, minted, entries, declined, not_admitted, carried)


def _carry_record(
    parsed: Optional[ParseResult],
    minted: list[str],
    selection: tuple,
    *,
    stamp: str,
    tag: str,
    depth: int,
    appetite: str,
    budget_tokens: Optional[int],
    target_ref: str,
    session_id: str,
) -> Optional[dict]:
    """The continuation record for the rows this blitz minted and its cap did not admit, else None.
    A backlog target mints none, so it carries none."""
    if parsed is None or not minted:
        return None
    from coordinator_core.bug_blitz.accounting import _nodeid, distinct_targets
    from coordinator_core.bug_blitz.continuation import carry

    _, not_admitted, _, admitted_count = selection
    owned = set(minted)
    targets = [
        {"nodeid": _nodeid(t), "test_file": t.file, "row_id": row_id}
        for t, row_id in zip(distinct_targets(parsed.tests), minted)
    ]
    return carry(
        [row_id for row_id in not_admitted if row_id in owned],
        parent_stamp=stamp,
        run_tag=tag,
        depth=depth,
        appetite=appetite,
        budget_tokens=budget_tokens,
        target_ref=target_ref,
        session_id=session_id,
        admitted_count=admitted_count,
        targets=targets,
    )


def _carried_tests(record: Mapping[str, Any]) -> tuple:
    """The failing tests a continuation run owes, rebuilt from the record's targets in carried-id order."""
    from coordinator_core.bug_blitz.contract import FailingTest

    by_row = {t.get("row_id"): t for t in record.get("targets") or [] if isinstance(t, dict)}
    tests = []
    for row_id in record.get("carried_row_ids") or []:
        target = by_row.get(row_id) or {}
        file = str(target.get("test_file") or "")
        nodeid = str(target.get("nodeid") or file)
        tests.append(FailingTest(file=file, name=nodeid[len(file) + 2 :] if nodeid.startswith(file + "::") else ""))
    return tuple(tests)


def _not_run_line(accounts: list) -> str:
    rest = [a for a in accounts if a.disposition not in ("row", "carried")]
    if not rest:
        return ""
    named = "; ".join(dict.fromkeys(f"{a.row_id or a.nodeid} ({a.reason})" for a in rest))
    return f"{len(rest)} of {len(accounts)} targets not run: {named}."


def _all_declined_text(accounts: list, decisions_rel: str) -> str:
    """The refusal for a submission whose every named target was declined, else "" (no accounts, or any
    target admitted, carried or dropped)."""
    if not accounts or any(a.disposition != "declined" for a in accounts):
        return ""
    listed = "\n".join(dict.fromkeys(f"- {a.row_id} ({a.reason})" for a in accounts))
    # Trap: the guard-level advisory clips this text, so the full list's path goes in the first line.
    return (
        f"No target was run: every named target ({len(accounts)}) was declined (all of them: {decisions_rel}).\n"
        f"{listed}\n"
        "Instead: fix what each reason names, then submit again. The rows stay in the backlog."
    )


def _write_decisions(
    run_dir: Path,
    parsed: Optional[ParseResult],
    minted: list[str],
    target_ref: str,
    baseline_dirty: list[str],
    accounts: Optional[list] = None,
) -> None:
    record = {
        BASELINE_DIRTY_KEY: baseline_dirty,
        "commit_authority": {"basis": "submission"},
        "suite": "not-run (targeted-runner)",
        "verify": "targeted-tests",
        "target": target_ref,
        "parse": {"parsed": len(parsed.tests)} if parsed is not None else None,
        # Repo-relative row paths: grind_rows.cmd_run_record reads this list under
        # grind_commit_contract.MINTED_KEY as land-set paths.
        "minted": [f"{QUEUE_DIR}/{row_id}.yaml" for row_id in minted],
        "targets": [a.to_json() for a in accounts or []],
    }
    (run_dir / DECISIONS_FILE).write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def _submit_key(
    session_id: str, target: str, rulings: Sequence[Any], appetite: object, limit: object, budget_tokens: object,
    target_digest: str = "",
) -> str:
    """Digest of the inputs that make two submits the same submission."""
    import hashlib

    body = {
        "session_id": session_id,
        "target": target,
        "target_digest": target_digest,
        "rulings": [[r.match, r.text] for r in rulings],
        "appetite": appetite,
        "limit": limit,
        "budget_tokens": budget_tokens,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def _target_digest(path: str) -> str:
    """Digest of the target's content: a file's bytes, a directory's (relative path, size, mtime) entries; "" when
    unreadable or no path."""
    import hashlib

    if not path:
        return ""
    target = Path(path)
    try:
        if target.is_dir():
            entries = sorted(
                (p.relative_to(target).as_posix(), st.st_size, st.st_mtime_ns)
                for p in target.rglob("*")
                if p.is_file()
                for st in (p.stat(),)
            )
            return hashlib.sha256(json.dumps(entries).encode("utf-8")).hexdigest()
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return ""


def _write_submit_key(run_dir: Path, key: str, session_id: str, stamp: str) -> None:
    """Atomically write the run dir's submit key; best-effort, a failed write only forgoes reuse."""
    import os

    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        if (run_dir / SUBMIT_KEY_FILE).exists():
            return
        tmp = run_dir / (SUBMIT_KEY_FILE + ".tmp")
        tmp.write_text(
            json.dumps({"key": key, "session_id": session_id, "stamp": stamp}, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, run_dir / SUBMIT_KEY_FILE)
    except OSError:
        pass


_REUSE_SCAN_LIMIT = 64


def _find_unfired_mint(root: Path, session_id: str, key: str) -> Optional[tuple[str, Path]]:
    """(stamp, script) of this session's newest unfired run carrying `key`, else None.

    Unfired: its run token record is still live (a fired run's record is claimed or spent) and its script
    is on disk. A tokenless run is never reused."""
    import time

    from coordinator_core.ops.dispatch_emit import run_token

    base = root / SCRATCH_ROOT
    try:
        run_dirs = sorted((d for d in base.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
    except OSError:
        return None
    run_dirs = run_dirs[:_REUSE_SCAN_LIMIT]
    for run_dir in run_dirs:
        try:
            record = json.loads((run_dir / SUBMIT_KEY_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("key") != key or record.get("session_id") != session_id:
            continue
        script = root / blitz_script_rel(run_dir.name)
        minted_at = run_token.minted_at(root, run_dir.name)
        if minted_at is None or time.time() - minted_at >= run_token.TTL_SECONDS or not script.is_file():
            continue
        return run_dir.name, script
    return None


def _reuse_envelope(root: Path, stamp: str, script: Path, session_id: str) -> dict:
    """The fire rewrite for an existing unfired run: its script, a fresh token that keeps the run's earlier
    ones admitted, and nothing minted. A deny when that run's token record could not be read: its runner may be alive."""
    fire_args = {
        "run_stamp": stamp,
        "script_path": str(script),
        "profile_dir": _profile_dir(),
        "repo_root": root.as_posix(),
    }
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        fire_args["run_token"] = run_token.mint(
            root, stamp, str(script), session_id=session_id or None, kind="grind", carry_prior=True
        )
    except run_token.TokenUnreadable as exc:
        return deny("PreToolUse", f"run-token-unreadable: {exc}")
    except (OSError, ValueError):
        pass
    envelope = rewrite_input(
        "PreToolUse",
        {"scriptPath": str(script), "args": fire_args},
        f"Submitted to the engine as run {stamp} (reused: this identical submission was already emitted and "
        "has not fired). It runs to one terminal commit in the background; its completion notification is "
        "your one wake. Do not poll or verify this run meanwhile; unrelated work proceeds.",
    )
    hso = envelope["hookSpecificOutput"]
    hso["permissionDecision"] = "allow"
    hso["permissionDecisionReason"] = f"Bug blitz submission: reused run {stamp}; nothing minted this call."
    return envelope


def evaluate(
    payload: Mapping[str, Any],
    *,
    parse: Optional[ParseTargets] = None,
    mint: Optional[MintRows] = None,
    emit: Optional[EmitFn] = None,
    resolve: Optional[ResolveFn] = None,
    run_id: Optional[str] = None,
    continuation: Optional[Mapping[str, Any]] = None,
) -> dict:
    """The PreToolUse envelope for a Workflow call: the fire rewrite for a submission, else nothing.

    `continuation` is a parent run's continuation record: the run then selects exactly its carried rows
    under the parent's run tag and mints nothing. It is a keyword, never a Workflow arg.

    A deny is logged whole and leads with its cause (`submit_engine_ask._durable_refusal`)."""
    envelope = _evaluate(
        payload, parse=parse, mint=mint, emit=emit, resolve=resolve, run_id=run_id, continuation=continuation
    )
    if not is_submission(payload):
        return envelope
    from coordinator_core.hooks.submit_engine_ask import _durable_refusal

    return _durable_refusal(payload, envelope)


_LOCK_WAIT_SECONDS = 2.0
_LOCK_STALE_SECONDS = 120.0


class _SessionLock:
    """Serializes one session's submits so the find-then-mint window cannot admit two identical mints.

    A directory lock; a wait past `_LOCK_WAIT_SECONDS` proceeds unlocked (fail-open), a lock older than
    `_LOCK_STALE_SECONDS` is broken."""

    def __init__(self, root: Path, session_id: str) -> None:
        import hashlib

        name = ".submit-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16] + ".lock"
        self._path = root / SCRATCH_ROOT / name
        self._held = False

    def __enter__(self) -> "_SessionLock":
        import os
        import time

        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return self
        while True:
            try:
                os.mkdir(self._path)
                self._held = True
                return self
            except FileExistsError:
                try:
                    if time.time() - self._path.stat().st_mtime > _LOCK_STALE_SECONDS:
                        grave = self._path.with_name(self._path.name + f".stale-{os.getpid()}-{time.monotonic_ns()}")
                        os.rename(self._path, grave)
                        os.rmdir(grave)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.02)
            except OSError:
                return self

    def __exit__(self, *exc: object) -> None:
        import os

        if self._held:
            try:
                os.rmdir(self._path)
            except OSError:
                pass


def _forget_unfinished_key(root: Path, stamp: str) -> None:
    """Drop the submit key a refused submission left, and its run dir when nothing else is in it."""
    run_dir = _run_dir(root, stamp)
    try:
        if any(p.name != SUBMIT_KEY_FILE for p in run_dir.iterdir()):
            return
        (run_dir / SUBMIT_KEY_FILE).unlink()
        run_dir.rmdir()
    except OSError:
        pass


def _is_deny(envelope: Mapping[str, Any]) -> bool:
    hso = envelope.get("hookSpecificOutput")
    return isinstance(hso, dict) and hso.get("permissionDecision") == "deny"


def _evaluate(
    payload: Mapping[str, Any],
    *,
    parse: Optional[ParseTargets],
    mint: Optional[MintRows],
    emit: Optional[EmitFn],
    resolve: Optional[ResolveFn],
    run_id: Optional[str],
    continuation: Optional[Mapping[str, Any]] = None,
) -> dict:
    if not is_submission(payload):
        return no_advisory()
    session_id = payload.get("session_id")
    root = _repo_root(payload.get("cwd")) if continuation is None and isinstance(session_id, str) and session_id else None
    if root is None:
        return _evaluate_locked(
            payload, parse=parse, mint=mint, emit=emit, resolve=resolve, run_id=run_id, continuation=continuation
        )
    stamp = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stamp_owned_earlier = (_run_dir(root, stamp) / SUBMIT_KEY_FILE).exists()
    with _SessionLock(root, str(session_id)):
        envelope = _evaluate_locked(
            payload, parse=parse, mint=mint, emit=emit, resolve=resolve, run_id=stamp, continuation=continuation
        )
    if _is_deny(envelope) and not stamp_owned_earlier:
        _forget_unfinished_key(root, stamp)
    return envelope


def _evaluate_locked(
    payload: Mapping[str, Any],
    *,
    parse: Optional[ParseTargets],
    mint: Optional[MintRows],
    emit: Optional[EmitFn],
    resolve: Optional[ResolveFn],
    run_id: Optional[str],
    continuation: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Run the submission; a deny drops the inline-targets file this call wrote."""
    stamp = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    inline_path: Optional[Path] = None
    if continuation is None and is_submission(payload):
        root = _repo_root(payload.get("cwd"))
        args = payload["tool_input"].get("args")
        raw = args.get("targets") if isinstance(args, dict) else None
        if root is not None and isinstance(raw, str):
            try:
                is_inline = _inline_ids(raw) is not None
            except Exception:
                is_inline = False
            candidate = _run_dir(root, stamp) / _inline_file_name()
            if is_inline and not candidate.exists():
                inline_path = candidate
    envelope = _evaluate_body(
        payload, parse=parse, mint=mint, emit=emit, resolve=resolve, run_id=stamp, continuation=continuation
    )
    if inline_path is not None and _is_deny(envelope):
        inline_path.unlink(missing_ok=True)
    return envelope


def _evaluate_body(
    payload: Mapping[str, Any],
    *,
    parse: Optional[ParseTargets],
    mint: Optional[MintRows],
    emit: Optional[EmitFn],
    resolve: Optional[ResolveFn],
    run_id: Optional[str],
    continuation: Optional[Mapping[str, Any]] = None,
) -> dict:
    if not is_submission(payload):
        return no_advisory()
    if payload.get("agent_id"):
        return deny("PreToolUse", "Only the EM submits a bug blitz; return it in your report.")

    args, refusal = _check_args(payload["tool_input"].get("args"))
    if refusal or args is None:
        return _refuse(refusal or "args malformed.")

    root = _repo_root(payload.get("cwd"))
    if root is None:
        return _refuse(f"{payload.get('cwd') or 'the session cwd'} is in no git repo.")
    branch_refusal = _branch_refusal(root)
    if branch_refusal:
        return _refuse(branch_refusal)

    stamp = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target_raw = args["targets"]
    key_target = ""
    parsed: Optional[ParseResult] = None
    minted: list[str] = []
    overrides: dict = {}
    carried_ids: list[str] = [str(i) for i in (continuation or {}).get("carried_row_ids") or []]
    if continuation is not None:
        if not carried_ids:
            return _refuse("the continuation record carries no rows.")
        if not continuation.get("run_tag"):
            return _refuse("the continuation record carries no run tag.")
        target_raw = str(continuation.get("target_ref") or target_raw)
        spec = TargetSpec(kind="continuation", path="")
    else:
        try:
            ids = _inline_ids(target_raw)
            if ids is not None:
                if not ids:
                    return _refuse(_no_inline_ids_text())
                key_target = f"failing-tests: {' '.join(ids)}"
                target_raw = _write_inline(ids, _run_dir(root, stamp)).as_posix()
            spec = (resolve or _default_resolve)(target_raw, root)
        except Exception as exc:  # the resolve refusal text is the whole message
            return _refuse(f"{exc} [targets: {_clip(target_raw)}]")
    # The resolved absolute path, so a relative spelling and its absolute one reach mint and decisions.json alike.
    if spec.path and Path(spec.path).is_absolute():
        target_raw = Path(spec.path).as_posix()
    rulings = () if continuation is not None else args.get("rulings") or ()
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
    submit_key = ""
    if continuation is None and session_id:
        target_digest = _target_digest(spec.path)
        submit_key = _submit_key(
            session_id, key_target or target_raw, rulings, args.get("appetite"), args.get("limit"),
            args.get("budget_tokens"), target_digest,
        )
        prior = _find_unfired_mint(root, session_id, submit_key)
        if prior is not None:
            if key_target:
                (_run_dir(root, stamp) / _inline_file_name()).unlink(missing_ok=True)
            return _reuse_envelope(root, prior[0], prior[1], session_id)
        _write_submit_key(_run_dir(root, stamp), submit_key, session_id, stamp)
    applied: list[str] = []
    unmatched: list[str] = []
    skipped_bare = ""
    if continuation is not None:
        parsed = ParseResult(tests=_carried_tests(continuation))
        minted = carried_ids
        overrides["where"] = [[["status", "==", "open"], ["tags", "contains", str(continuation.get("run_tag") or "")]]]
    elif spec.kind != "backlog":
        try:
            parsed = (parse or _default_parse)(spec)
            if not parsed.tests:
                raise ValueError("no failing test parsed")
            no_runner = _runner_refusal(root, [t.file for t in parsed.tests])
            if no_runner:
                return _refuse(no_runner)
            minted = (mint or _default_mint)(root, stamp, parsed.tests, target_ref=target_raw)
            if rulings:
                applied, unmatched = _apply_rulings(root, stamp, [f"{QUEUE_DIR}/{m}.yaml" for m in minted], rulings)
            _settle_minted(root, stamp)
        except Exception as exc:  # the parse and mint refusal text is the whole message
            return _refuse(f"{exc} [targets: {target_raw}]")
        overrides["where"] = [[["status", "==", "open"], ["tags", "contains", run_tag(stamp)]]]
    elif rulings:
        bare = [r for r in rulings if r.match is None]
        if bare:
            rulings = tuple(r for r in rulings if r.match is not None)
            skipped_bare = (
                "A bare-string ruling names no row on a backlog target and was applied to none; "
                "give rulings as a list of {match, ruling}."
            )
    if spec.kind == "backlog":
        no_runner = _runner_refusal(root, _open_surfaces(root))
        if no_runner:
            return _refuse(no_runner)
    if rulings and spec.kind == "backlog":
        try:
            from coordinator_core.bug_blitz.rulings import open_row_paths

            applied, unmatched = _apply_rulings(root, stamp, open_row_paths(root, rulings), rulings)
            if applied:
                _settle_minted(root, stamp)
        except Exception as exc:  # the rulings refusal text is the whole message
            return _refuse(f"{exc} [targets: {target_raw}]")
    if continuation is not None:
        budget_tokens = continuation.get("budget_tokens")
        appetite = continuation.get("appetite") or args.get("appetite") or "sweep"
    else:
        budget_tokens = args.get("budget_tokens")
        appetite = args.get("appetite") or ("sweep" if minted else "standard")
        if args.get("limit") is not None:
            overrides["limit"] = args["limit"]
    if budget_tokens is not None:
        overrides["budget_tokens"] = budget_tokens

    out_path = str(root / blitz_script_rel(stamp))
    params: dict = {
        "queue": [QUEUE_DIR],
        "profile": PROFILE,
        "profile_dir": _profile_dir(),
        "appetite": appetite,
        "output_path": out_path,
        "session_id": session_id,
        "preamble": f"{REVISIONS_MARKER} Revisions file: {blitz_revisions_rel(stamp)}",
    }
    if overrides:
        params["overrides"] = overrides
    try:
        if emit is not None:
            result = emit(params, root)
        else:
            result = _default_emit(params, root, tagged_row_ids=frozenset(minted) if parsed is not None else None)
    except Exception as exc:  # the engine's refusal text is the whole message
        return _refuse(f"The engine refused the submission: {exc}")

    script = result.get("path") if isinstance(result, dict) else None
    if not script or result.get("ok") is False:
        detail = result.get("findings") if isinstance(result, dict) else result
        return _refuse(f"The engine emitted no run: {detail}")

    selection = _read_selection(Path(script))
    depth = int(continuation.get("depth") or 0) + 1 if continuation is not None else 0
    record = _carry_record(
        parsed, minted, selection,
        stamp=stamp,
        tag=str(continuation.get("run_tag")) if continuation is not None else run_tag(stamp),
        depth=depth,
        appetite=appetite,
        budget_tokens=budget_tokens,
        target_ref=target_raw,
        session_id=session_id,
    )
    carried = record["carried_row_ids"] if record else []
    try:
        accounts = _account(Path(script), parsed, minted, carried, selection)
        _write_decisions(
            Path(script).parent, parsed, minted, target_raw, _baseline_dirty(root, session_id), accounts,
        )
    except OSError as exc:
        return _refuse(f"decisions.json not written: {exc}")
    decisions_rel = (Path(blitz_script_rel(stamp)).parent / DECISIONS_FILE).as_posix()
    nothing_to_run = _all_declined_text(accounts, decisions_rel)
    if nothing_to_run:
        rulings_line = _rulings_line(applied, unmatched, bool(rulings))
        return deny("PreToolUse", "\n".join(part for part in (nothing_to_run, rulings_line) if part))

    try:
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import mint_run_parent

        mint_run_parent(root, stamp, label="bug-blitz")
    except (OSError, ValueError):
        pass  # best-effort: a missing parent record only leaves workflow.revise refusing this run id
    fire_args = {
        "run_stamp": stamp,
        "script_path": str(script),
        "profile_dir": params["profile_dir"],
        "repo_root": root.as_posix(),
    }
    minted_token = False
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        fire_args["run_token"] = run_token.mint(root, stamp, str(script), session_id=session_id or None, kind="grind")
        minted_token = True
    except (OSError, ValueError):
        pass  # fail-open by design: tokenless, the grind hands finished rows back uncommitted (pinned by test_mint_failure_submits_without_a_token)
    if record:
        from coordinator_core.bug_blitz.continuation import write_record

        try:
            write_record(Path(script).parent, {**record, "parent_token": minted_token})
        except OSError as exc:
            if minted_token:
                run_token.discard(root, stamp)
            return _refuse(f"continuation.json not written: {exc}")
    new_input = {"scriptPath": str(script), "args": fire_args}
    envelope = rewrite_input(
        "PreToolUse",
        new_input,
        f"Submitted to the engine as run {stamp}. It runs to one terminal commit in the background; its "
        "completion notification is your one wake. Do not poll or "
        "verify this run meanwhile; unrelated work proceeds.",
    )
    hso = envelope["hookSpecificOutput"]
    hso["permissionDecision"] = "allow"
    hso["permissionDecisionReason"] = " ".join(
        part
        for part in (
            f"Bug blitz submission: emitted {Path(script).name} this call.",
            f"{len(carried)} rows carried to a continuation run." if carried else "",
            _not_run_line(accounts),
            _rulings_line(applied, unmatched, bool(rulings)),
            skipped_bare,
        )
        if part
    )
    return envelope


@register_op("hooks.submit_bug_blitz")
def _handler(params: dict, repo_root=None) -> dict:
    """PreToolUse(Workflow) door onto `evaluate`; a deny resolves at the guard-level policy point."""
    payload = payload_of(params)
    from coordinator_core.machine_profile import apply_guard_level

    return apply_guard_level(GUARD_NAME, evaluate(payload)) or no_advisory()


__all__ = ["GUARD_NAME", "SUBMIT_NAME", "evaluate", "is_submission"]
