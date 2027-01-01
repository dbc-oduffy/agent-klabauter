"""Is a warp run already working a sizing? The one liveness answer the submit hook and every
second entry to the same work read.

A run is live while its run-token record (`ops.dispatch_emit.run_token`: minted at emit,
redeemed when the in-run commit is attempted, inert after `TTL_SECONDS`) is present AND the submitting
session's transcript carries no terminal task notification for the harness task that ran it. The
token alone over-reports: a run that halts at a gate never commits, so its record outlives it.
The task is found through the submission record this module writes beside the run's briefs and
the `workflow-runs/<session>/<task>.json` record the PostToolUse(Workflow) capture
(`hooks.postuse_advisory_dispatch`) persists, matched on the script path.

An ownerless token (no session id, or no script path, on its record or submission) has no launch to
join and no transcript to read, so it reads ended on the unlaunched grace alone and is never spent.

A refused submission (no launch record and a lone non-launch `tool_result` for its stored
`tool_use_id`) reads ended. Its token retires normally. An explicit owner retry can
recover a refused raw Workflow from private escrow during the first hour.

A token owns a sizing only when its record names it: from the emit (a `--sizing` run) or from the
gate's `bind_sizing` (a raw ask). A raw ask's run is also reachable through `live_run_for_session`.
`unlaunched_run_for_sizing` names this session's token whose submitting call was refused (a
non-launch result for the stored `tool_use_id`). Launch records are read from the managed temp dir
and the legacy top-level dir.

Read-only except `record_submission`, the `managed_tempdir` mkdir on an unscoped lookup, and
`run_token.consume` of a run that ended on evidence (task terminal, halted returns included, or a
refused submitting call); the unlaunched-grace timer answers "not live" but never consumes. No spawn. Every read failure answers "not live": a wrong
"live" refuses a legitimate fire, a wrong "not live" costs at most a duplicate run.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Optional

from coordinator_core import launch_records as _launch_records_mod
from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import run_token as _run_token
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED as _STATUS_HALTED
from coordinator_core.temp_layout import legacy_top_level_path, managed_tempdir

# TRAP: `ask_contract` and `halted_run` load on first use, never at module import. The cold Bash hook
# imports this module to learn that a session holds no run, which needs neither.


def _ask_record_dir(repo_root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(repo_root, run_id)


def _halted_marker_path(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    return _ask_record_dir(root, run_id) / HALTED_FILE


def _ended_statuses() -> tuple[str, ...]:
    from coordinator_core.ops.dispatch_emit import halted_run

    return (_STATUS_HALTED, halted_run.STATUS_LANDED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED)


def __getattr__(name: str) -> Any:
    """The lazily loaded run constants other modules read off this one."""
    if name == "_ENDED_STATUSES":
        return _ended_statuses()
    if name in ("_HALTED_FILE", "_STATUS_CLOSED", "_STATUS_LANDED", "_STATUS_RESUMED", "_STATUS_SUPERSEDED"):
        from coordinator_core.ops.dispatch_emit import halted_run

        return getattr(halted_run, name[1:])
    if name == "RUN_DIR_ROOT":
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

        return RUN_DIR_ROOT
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


SUBMISSION_FILE = "submission.json"

#: A token whose launch was never captured is live only this long: past it, the Workflow call
#: that should have followed the emit is taken to have failed.
UNLAUNCHED_GRACE_SECONDS = 15 * 60

#: A freshly fired run's owner may not have registered its session row yet; a missing row counts
#: as an exited owner only after this long since the run was minted.
OWNER_ROW_GRACE_SECONDS = 120

#: A minted run (stage `minted` or absent) with no launch record and no recoverable launch result
#: is taken to have no runner this long after the mint: the Workflow call writes its launch record
#: within seconds of the emit.
MINTED_RUNNER_GRACE_SECONDS = 120

#: Transcript bytes searched for the terminal notification (the notification is appended after
#: the launch, so the tail holds it unless the session has run long past the run's end).
_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024

#: Transcript bytes before the tail window searched, by the run's task id, when the tail holds no
#: terminal notification: bounds the read of a session that ran long past the run's end.
_TRANSCRIPT_HEAD_BYTES = 64 * 1024 * 1024

#: Bytes read per step of the head-window scan.
_SCAN_CHUNK_BYTES = 1024 * 1024

_EVIDENCE = "evidence"
_REFUSED = "workflow-refused"
_TIMER = "timer"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")


def _submission_path(repo_root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    return Path(repo_root) / RUN_DIR_ROOT / run_id / SUBMISSION_FILE


def _head_sha_or_none(repo_root: Path) -> Optional[str]:
    try:
        from coordinator_core.git.git_state import head_sha

        return head_sha(repo_root)
    except Exception:
        return None


def record_submission(
    repo_root: Path,
    run_id: str,
    *,
    session_id: Optional[str],
    transcript_path: Optional[str],
    script_path: str,
    sizing_rel: Optional[str],
    tool_use_id: Optional[str] = None,
) -> None:
    """Write the run's submission record; the liveness read joins it to the harness task.

    `run_base_sha` is HEAD at submit (an in-process ref read, no spawn); null when HEAD is unreadable.
    """
    path = _submission_path(repo_root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "session_id": session_id or None,
        "transcript_path": transcript_path or None,
        "script_path": script_path,
        "sizing_rel": sizing_rel,
        "tool_use_id": tool_use_id or None,
        "submitted_at": time.time(),
        "run_base_sha": _head_sha_or_none(repo_root),
    }
    path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


class WorkflowRetry(NamedTuple):
    session_id: str
    tool_use_id: str
    ask_sha256: str
    transcript: Optional[str] = None

    def retired(self, root: Path, run_id: str) -> Optional[tuple[dict, str]]:
        pair = _run_token.refused_workflow(root, self.session_id, self.ask_sha256)
        if pair and pair[0]["run_id"] == run_id and workflow_refused(root, run_id):
            return pair
        return None

    def verdict(self, submission: dict) -> Optional[str]:
        """A new tool call needs the first call's refusal. No result can mean it is still starting."""
        call = _harness_call_id(submission)
        if (not self.session_id or self.session_id != submission.get("session_id")
                or not isinstance(call, str) or not call or not self.tool_use_id):
            return None
        path = submission.get("transcript_path")
        seen = ""
        if isinstance(path, str) and path:
            seen = _tail(path)
            if call not in seen:
                seen = _earlier_lines(path, call) + "\n" + seen
        results = [line for line in _lines_naming(seen, call) if '"tool_result"' in line]
        if results:
            return "refused" if len(results) == 1 and _call_refused(results[0], call) else None
        if submission.get("refused_call") == call:
            return "pending"
        return "retry" if self.tool_use_id == call else "pending"


def workflow_refused(root: Path, run_id: str, *, native_handoff: bool = False) -> bool:
    """Only an unstarted, non-waiting Workflow is still governed by its first refusal."""
    if not native_handoff and not _run_token.is_ask_run_id(run_id):
        return False
    from coordinator_core.ops.dispatch_emit import stage_wait, staged_stall
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    marker = _read_json(_halted_marker_path(root, run_id)) or {}
    if marker and marker.get("halted") != "minted_without_dispatch":
        return False
    stage = read_run_stage(root, run_id) or {}
    if (stage.get("stage") not in (None, "minted", "halted") or stage.get("driver_session_ids")
            or stage.get("warp_run") or stage.get("phase") or stage.get("plan_started_at")
            or stage.get("staged_at") or (stage.get("stage") == "halted" and not marker)):
        return False
    sub = _read_json(_submission_path(root, run_id)) or {}
    call = _harness_call_id(sub)
    if not isinstance(call, str) or not call or not sub.get("session_id"):
        return False
    if (stage_wait.read(root, run_id) is not None or _has_launch(sub, _launch_dirs(None))
            or staged_stall.fire_progress_epoch(root, run_id) is not None or any(
                row.get("execution_started") is True for _, row in staged_stall.fire_records_for_run(root, run_id)
            )):
        return False
    if sub.get("refused_call") == call:
        return True
    return WorkflowRetry(sub["session_id"], call, "").verdict(sub) == "refused"


def record_retry(root: Path, run_id: str, call_id: str, transcript_path: Optional[str]) -> None:
    """Join liveness to the winning retry. Keep the original run base and submission identity."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    path = _submission_path(root, run_id)
    submission = _read_json(path)
    if submission is None:
        raise OSError("unreadable Workflow submission")
    submission.pop("refused_call", None)
    submission.update(tool_use_id=call_id, transcript_path=transcript_path, submitted_at=time.time())
    atomic_write_bytes(path, (json.dumps(submission, sort_keys=True) + "\n").encode("utf-8"))


def _harness_call_id(submission: dict) -> object:
    """The submission's `tool_use_id` when a harness call can have made it, else None.

    trap: a resume the engine mints itself records its recovery identity (a JSON list,
    `pending_oracle.recovery_identity`) in that field. The spool drain joins on it, but it names no
    call, so it proves no runner."""
    call = submission.get("tool_use_id")
    return None if isinstance(call, str) and call.startswith("[") else call


def _token_records(repo_root: Path) -> Iterator[dict]:
    yield from _run_token.live_records(repo_root)


def _token_record(repo_root: Path, run_id: str) -> Optional[dict]:
    """The run's fresh unclaimed token record by exact read; no directory listing (a listing per run is
    quadratic over the live siblings a landing weighs)."""
    return _run_token.live_record(repo_root, run_id)


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(call_io_scope.record_text(path))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _same_path(a: object, b: object) -> bool:
    if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
        return False
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _script_keys_match(recorded: Optional[str], wanted: Optional[str]) -> bool:
    """Two `_script_key`s name one script. Trap: a run token stores its script relative to the repo and the
    harness reports it absolute, so a relative `wanted` also matches a recorded path that ends with it."""
    if not recorded or not wanted:
        return False
    return recorded == wanted or (not os.path.isabs(wanted) and recorded.endswith(os.sep + wanted))


def _launch_dirs(tmpdir: Optional[str]) -> list[str]:
    """An explicit `tmpdir` alone; otherwise the managed dir, then the legacy top-level dir."""
    if tmpdir:
        return [tmpdir]
    managed = str(managed_tempdir())
    legacy = str(legacy_top_level_path(""))
    if os.path.normcase(os.path.normpath(legacy)) == os.path.normcase(os.path.normpath(managed)):
        return [managed]
    return [managed, legacy]


def _launched_task_ids(session_id: str, script_path: str, dirs: list[str]) -> list[str]:
    """Harness task ids this session launched `script_path` under, newest record last."""
    return [task_id for task_id, _ in _launch_records(session_id, script_path, dirs)]


_ScopeCache = dict[tuple, Any]
_LISTING_SCOPE: contextvars.ContextVar[Optional[_ScopeCache]] = contextvars.ContextVar(
    "warp_live_listing_scope", default=None
)


@contextlib.contextmanager
def listing_scope() -> Iterator[None]:
    """Share one `os.listdir` per launch dir, and one `live_run_for_session` answer per
    (root, session, transcript, tmpdir), across every call in the block: the legacy temp dir holds
    ~10^5 entries and each listing costs ~25ms. Nests (the outermost scope owns the cache). Trap: a
    launch record or token written, or a run ended, inside the block is not seen by it."""
    if _LISTING_SCOPE.get() is not None:
        yield
        return
    token = _LISTING_SCOPE.set({})
    try:
        yield
    finally:
        _LISTING_SCOPE.reset(token)


def _scoped(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with listing_scope():
            return fn(*args, **kwargs)

    return wrapper


def _launch_names(tmpdir: str, session_id: str) -> list[str]:
    """`<task>.json` names in the session's own record dir; `tmpdir` itself is never listed. The
    listing is cached per scope, keyed by (dir, session). Raises OSError when the dir is absent."""
    scope = _LISTING_SCOPE.get()
    key = (tmpdir, session_id)
    if scope is not None and key in scope:
        listed = scope[key]
    else:
        listed = os.listdir(_launch_records_mod.session_dir(tmpdir, session_id))
        if scope is not None:
            scope[key] = listed
    return [n for n in listed if n.endswith(".json")]


class LaunchSnapshot:
    """One session's launch-record filenames per launch dir, listed once, with each record read at
    most once. Scoped to a single caller's loop: it never outlives it, so nothing invalidates it."""

    def __init__(self, session_id: str, dirs: list[str]) -> None:
        self.session_id = session_id
        self.dirs = list(dirs)
        self._names: dict[str, list[str]] = {}
        self._records: dict[str, Optional[dict]] = {}
        self._tails: dict[str, str] = {}
        if _SAFE_ID_RE.match(session_id or ""):
            for tmpdir in self.dirs:
                try:
                    self._names[tmpdir] = _launch_names(tmpdir, session_id)
                except (OSError, ValueError):
                    continue

    def tail(self, path: str) -> str:
        if path not in self._tails:
            self._tails[path] = _tail(path)
        return self._tails[path]

    def names(self, tmpdir: str) -> list[str]:
        return self._names.get(tmpdir, [])

    def read(self, tmpdir: str, name: str) -> Optional[dict]:
        key = os.path.join(_launch_records_mod.session_dir(tmpdir, self.session_id), name)
        if key not in self._records:
            self._records[key] = _read_json(Path(key))
        return self._records[key]


_SESSION_INDEX_MAX = 32
_INDEX_RACY_SECONDS = 2.0


class _SessionIndex:
    """One session record dir's launch records, read once per change and keyed by normalised script
    path. `by_script[key][task_id] = (fired_at, record)`; `files` keeps each name's stat signature so
    a rescan re-reads only the files that moved. Immutable once built: a change builds a new one."""

    __slots__ = ("sig", "trusted", "files", "by_script")

    def __init__(self, sig, trusted, files, by_script) -> None:
        self.sig = sig
        self.trusted = trusted
        self.files = files
        self.by_script = by_script


#: Per-process index of session launch dirs, keyed by dir path; bounded by key count, oldest evicted.
_SESSION_INDEX: dict[str, _SessionIndex] = {}


def _script_key(path: object) -> Optional[str]:
    if not isinstance(path, str) or not path:
        return None
    return os.path.normcase(os.path.normpath(path))


def _build_session_index(directory: str, sig, held: Optional[_SessionIndex]) -> _SessionIndex:
    """Scan `directory`, reusing `held`'s record for every file whose stat signature is unchanged and
    old enough that a same-tick rewrite cannot hide. Raises OSError when the dir cannot be listed."""
    cutoff_ns = time.time_ns() - int(_INDEX_RACY_SECONDS * 1e9)
    files: dict[str, tuple] = {}
    by_script: dict[str, dict[str, tuple[float, dict]]] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name
            if not name.endswith(".json"):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            esig = (stat.st_mtime_ns, stat.st_size)
            prior = held.files.get(name) if held is not None else None
            if prior is not None and prior[0] == esig and stat.st_mtime_ns < cutoff_ns:
                record = prior[1]
            else:
                record = _read_json(Path(entry.path))
            files[name] = (esig, record)
            task_id = name[: -len(".json")]
            if not record or not _SAFE_ID_RE.match(task_id):
                continue
            key = _script_key(record.get("scriptPath"))
            if key is None:
                continue
            fired = record.get("fired_at")
            by_script.setdefault(key, {})[task_id] = (
                fired if isinstance(fired, (int, float)) else 0.0,
                record,
            )
    trusted = (time.time_ns() - sig[0]) > int(_INDEX_RACY_SECONDS * 1e9)
    return _SessionIndex(sig, trusted, files, by_script)


def _session_index(tmpdir: str, session_id: str) -> Optional[_SessionIndex]:
    """The session's launch-record index, rebuilt only when the record dir's stat changed (one stat
    on a repeat call). None when the dir is absent or unlistable. A dir stamped within
    `_INDEX_RACY_SECONDS` of its scan is rescanned next time (its mtime cannot yet prove no later write).
    Trap: a directory stamp moves on create/delete/rename only; NTFS does not move it for an in-place
    rewrite of an existing record, so a writer must replace launch records by rename, never edit them."""
    try:
        directory = _launch_records_mod.session_dir(tmpdir, session_id)
    except (OSError, ValueError):
        return None
    sig = _stat_sig(directory)
    held = _SESSION_INDEX.get(directory)
    if sig is None:
        _SESSION_INDEX.pop(directory, None)
        return None
    if held is not None and held.sig == sig and held.trusted:
        return held
    try:
        built = _build_session_index(directory, sig, held)
    except OSError:
        _SESSION_INDEX.pop(directory, None)
        return None
    _SESSION_INDEX.pop(directory, None)
    while len(_SESSION_INDEX) >= _SESSION_INDEX_MAX:
        _SESSION_INDEX.pop(next(iter(_SESSION_INDEX)))
    _SESSION_INDEX[directory] = built
    return built


def _indexed_launch_records(session_id: str, script_path: str, dirs: list[str]) -> list[tuple[str, dict]]:
    """`_launch_records` answered from the stat-invalidated session index: no listing, no record read
    on a repeat call, whatever the record count."""
    key = _script_key(script_path)
    if key is None:
        return []
    found: dict[str, tuple[float, dict]] = {}
    for tmpdir in dirs:
        index = _session_index(tmpdir, session_id)
        if index is not None:
            for recorded, records in index.by_script.items():
                if _script_keys_match(recorded, key):
                    found.update(records)
    ordered = sorted(found.items(), key=lambda kv: (kv[1][0], kv[0]))
    return [(task_id, rec) for task_id, (_, rec) in ordered]


def _launch_records(
    session_id: str, script_path: str, dirs: list[str], snapshot: Optional[LaunchSnapshot] = None
) -> list[tuple[str, dict]]:
    """(task id, launch record) pairs for `script_path` in this session, newest record last."""
    if not _SAFE_ID_RE.match(session_id or ""):
        return []
    if snapshot is not None and (snapshot.session_id != session_id or snapshot.dirs != list(dirs)):
        snapshot = None
    if snapshot is None:
        return _indexed_launch_records(session_id, script_path, dirs)
    found: dict[str, tuple[float, dict]] = {}
    for tmpdir in dirs:
        for name in snapshot.names(tmpdir):
            task_id = name[:-len(".json")]
            if not _SAFE_ID_RE.match(task_id):
                continue
            record = snapshot.read(tmpdir, name)
            if record and _script_keys_match(_script_key(record.get("scriptPath")), _script_key(script_path)):
                fired = record.get("fired_at")
                found[task_id] = (fired if isinstance(fired, (int, float)) else 0.0, record)
    ordered = sorted(found.items(), key=lambda kv: (kv[1][0], kv[0]))
    return [(task_id, rec) for task_id, (_, rec) in ordered]


def _own_launch_ids(
    session_id: str,
    script_path: str,
    dirs: list[str],
    tool_use_id: object,
    minted_at: float,
    snapshot: Optional[LaunchSnapshot] = None,
) -> list[str]:
    """Task ids of the launches this mint submitted. A halted run re-fired under its own id shares
    the script path with its earlier launches, so the path alone never attributes a launch.

    A pending record (its filename suffix is a tool_use_id, not a task id) is never a launch. With
    a submitted `tool_use_id`, a record naming another one is an earlier launch; a record
    naming none (every capture names one) cannot be disproved and stays. Without a submitted id, a
    named record fired before the mint's whole second is an earlier launch."""
    own: list[str] = []
    for task_id, record in _launch_records(session_id, script_path, dirs, snapshot):
        if record.get("pending"):
            continue
        recorded = record.get("tool_use_id")
        if not (isinstance(recorded, str) and recorded):
            own.append(task_id)
            continue
        if isinstance(tool_use_id, str) and tool_use_id:
            if recorded != tool_use_id:
                continue
        else:
            fired = record.get("fired_at")
            if not isinstance(fired, (int, float)) or fired < int(minted_at):
                continue
        own.append(task_id)
    return own


def _tail(path: str) -> str:
    """The last `_TRANSCRIPT_TAIL_BYTES` of a transcript, read once per `listing_scope`."""
    scope = _LISTING_SCOPE.get()
    key = ("transcript-tail", path)
    if scope is not None and key in scope:
        return scope[key]
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _TRANSCRIPT_TAIL_BYTES))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    if scope is not None:
        scope[key] = text
    return text


def _lines_naming(text: str, needle: str) -> list[str]:
    """The lines of `text` holding `needle`, found by substring search. A transcript record is one line, so a
    regex or a JSON parse over these alone sees what it would see in the whole tail; guards ask on every call."""
    found = []
    at = text.find(needle)
    while at != -1:
        end = text.find("\n", at)
        end = len(text) if end == -1 else end
        found.append(text[text.rfind("\n", 0, at) + 1:end])
        at = text.find(needle, end)
    return found


def _task_ended(transcript_tail: str, task_id: str) -> bool:
    from coordinator_core.workflow_watch.terminal import _find_terminal_record

    return any(_find_terminal_record(line, task_id) is not None for line in _lines_naming(transcript_tail, task_id))


def _owner_exited(session_id: str, minted_at: Optional[float]) -> bool:
    """True when the session registry dir exists and `session_id` has a dead-pid row, or has no row
    and the supplied mint time is past the startup grace. Pass None to require a matching row."""
    try:
        from coordinator_core.group_em import session_registry

        directory = session_registry.registry_dir()
        if not directory.is_dir():
            return False
        from coordinator_core.git.call_io_scope import memo

        # invariant: inside one call_io_scope the registry dir is read once, not once per run checked.
        rows = memo("session-registry-rows", str(directory), lambda: session_registry.read_rows(directory))
        row = next((r for r in rows if r.session_id == session_id), None)
        if row is None:
            return minted_at is not None and time.time() - minted_at > OWNER_ROW_GRACE_SECONDS
        return row.pid > 0 and not session_registry.pid_alive(row.pid)
    except Exception:
        return False


def _codex_owner_exited(session_id: str, minted_at: float) -> Optional[bool]:
    """An exact Codex binding takes precedence over the Claude registry; None means no binding."""
    from coordinator_core.session import external_registry

    try:
        sid = external_registry._sid(session_id)
    except ValueError:
        return None
    try:
        directory = external_registry.registry_dir(provider="codex")
        row = json.loads((directory / f"{sid}.json").read_text(encoding="utf-8"))
        if not isinstance(row, dict) or (row.get("schema_version"), row.get("provider"), row.get("session_id")) != (
            1, "codex", sid
        ):
            return False
        if "ended_at" in row:
            stamp = row["ended_at"]
            return isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and minted_at <= stamp < math.inf
        if not external_registry._row_shape_ok(row, sid, ("codex",)):
            return False
        from coordinator_core.session.core import stable_pid_alive

        return not stable_pid_alive(row["pid"], stored_start_epoch=str(int(row["start_epoch"])))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, OverflowError, RuntimeError):
        return False


_LINE_STAMP_RE = re.compile(r'"timestamp"\s*:\s*"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z"')


def _lines_since(text: str, needle: str, since: float) -> str:
    """The transcript lines of `text` holding `needle` that were written at or after `since` (its whole second).
    A line with no timestamp cannot be dated and stays, except the harness's undated copy of an API request, which
    repeats old notifications."""
    from datetime import datetime, timezone

    kept = []
    for line in text.splitlines():
        if needle not in line or line.startswith('{"type":"api-request-blob"'):
            continue
        stamp = _LINE_STAMP_RE.search(line)
        if stamp is not None and datetime.fromisoformat(stamp.group(1)).replace(tzinfo=timezone.utc).timestamp() < int(since):
            continue
        kept.append(line)
    return "\n".join(kept)


def _terminal_result_names_run(text: str, run_id: str) -> bool:
    """True when a terminal task notification in `text` carries a result with a `run_id` key set to `run_id`.
    Trap: another run's result may quote a command naming this run; text inside a string value is escaped deeper
    than the result's own keys, so the key must sit at the depth of the result's first quote."""
    if run_id not in text:
        return False
    from coordinator_core.workflow_watch.terminal import _TASK_NOTIFICATION_RE, _TERMINAL_STATUSES

    def names(result: str) -> bool:
        first = re.search(r'(\\*)"', result)
        if first is None:
            return False
        quote = r"(?<!\\)" + re.escape(first.group(1)) + '"'
        return re.search(quote + "run_id" + quote + r"\s*:\s*" + quote + re.escape(run_id) + quote, result) is not None

    return any(
        m.group("status") in _TERMINAL_STATUSES and m.group("result") and names(m.group("result"))
        for m in _TASK_NOTIFICATION_RE.finditer(text)
    )


def _result_names_run(
    session_id: str, transcript_path: Optional[str], tail: str, run_id: str, minted_at: float = 0.0
) -> bool:
    """True when the owner session's transcript holds a terminal workflow notification whose result
    names `run_id`: the end of a run whose task cannot be joined by script path or tool_use_id.
    Reads the tail window, then the head window by `run_id`. Trap: a resumed run keeps its id, so a notification
    older than `minted_at` is an earlier attempt's end and proves nothing about this one. Never raises."""
    try:
        if transcript_path:
            paths = [transcript_path]
        else:
            if not _SAFE_ID_RE.match(session_id):
                return False
            from coordinator_core.group_em.human_entry import transcript_paths

            paths = [str(p) for p in transcript_paths(session_id)]
            tail = ""
        for path in paths:
            window = tail or _tail(path)
            if minted_at:
                window = _lines_since(window, run_id, minted_at)
            if _terminal_result_names_run(window, run_id):
                return True
            earlier = _earlier_lines(path, run_id)
            if _terminal_result_names_run(_lines_since(earlier, run_id, minted_at) if minted_at else earlier, run_id):
                return True
        return False
    except Exception:
        return False


def _stage_minted(root: Path, run_id: str) -> bool:
    """True when `run-stage.json` reads `minted` (or no stage) or is absent and carries no
    `plan_started_at`. Any other stage, a plan-phase stamp, an unreadable or malformed file, or an
    unsafe run id is False: unknown never shortens a grace, and a run in plan has a runner."""
    try:
        path = _ask_record_dir(root, run_id) / "run-stage.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True
        return isinstance(data, dict) and data.get("stage") in (None, "minted") and "plan_started_at" not in data
    except Exception:
        return False


@_scoped
def runner_unproven(
    repo_root: Path,
    run_id: str,
    *,
    now: Optional[float] = None,
    tmpdir: Optional[str] = None,
    record: Optional[dict] = None,
    retry: Optional[WorkflowRetry] = None,
    native_handoff: bool = False,
) -> bool:
    """True only when `run_id` has a live token record, its stage is minted or absent, no launch
    record joins it, its submission names neither a call nor a transcript, and it was minted more
    than `MINTED_RUNNER_GRACE_SECONDS` before `now`. The default reads records only. Never
    spends the token. No spawn. A caller already holding the live
    token record of `run_id` passes it as `record`, which skips the token listing.

    A native handoff verified against its private receipt may name the submitting Workflow.
    Only a repeated Workflow from the original session can ask inside the grace period.
    Then the recorded call identifies the submission whose launch must be checked, including
    its transcript. The initial start gate rechecks this under the run-stage lock."""
    try:
        root = Path(repo_root)
        if record is None or record.get("run_id") != run_id:
            record = _token_record(root, run_id)
            if record is None and retry:
                parked = retry.retired(root, run_id)
                record = parked[0] if parked else None
        if record is None or _run_token.is_unreadable(record):
            return False
        if not _stage_minted(root, run_id) or _holds_ended_marker(root, run_id):
            return False
        if _fire_hosts_run(root, run_id):
            return False
        submission = _read_json(_submission_path(root, run_id)) or {}
        session_id = submission.get("session_id") or record.get("session_id")
        script = submission.get("script_path") or record.get("script_path")
        if not (isinstance(session_id, str) and session_id and isinstance(script, str) and script):
            return False
        minted_at = float(record["minted_at"])
        if retry is not None:
            return (record.get("session_id") == retry.session_id and record.get("ask_sha256") == retry.ask_sha256
                    and submission.get("run_id") == run_id and retry.verdict(submission) in ("retry", "refused")
                    and not _run_token._retry_expired(record, time.time() if now is None else now)
                    and not _launch_records(session_id, script, _launch_dirs(tmpdir)))
        if (time.time() if now is None else now) - minted_at <= MINTED_RUNNER_GRACE_SECONDS:
            return False
        tool_use_id = _harness_call_id(submission)
        if _own_launch_ids(session_id, script, _launch_dirs(tmpdir), tool_use_id, minted_at):
            return False
        # A submitted call or transcript is a runner this record-only check cannot disprove.
        return native_handoff or not (tool_use_id or submission.get("transcript_path"))
    except Exception:
        return False


@_scoped
def minted_only_stranded(
    repo_root: Path, run_id: str, *, now: Optional[float] = None, record: Optional[dict] = None
) -> bool:
    """True when `run_id` has a live token record, never left stage `minted` (no work past the mint), has no
    live emit holder and no live headless fire, and was minted more than `MINTED_RUNNER_GRACE_SECONDS` before
    `now`: whatever launch it recorded never advanced it, so it is stranded, never live. Records only; every
    read failure answers False. Never spends the token. No spawn. A caller already holding the live
    token record of `run_id` passes it as `record`, which skips the token listing."""
    try:
        from coordinator_core.ops.dispatch_emit import minted_run

        root = Path(repo_root)
        if record is None or record.get("run_id") != run_id:
            record = _token_record(root, run_id)
        if record is None or _holds_ended_marker(root, run_id):
            return False
        run_dir = _ask_record_dir(root, run_id)
        if not (minted_run.is_minted_only(run_dir) and minted_run._never_staged(run_dir)):
            return False
        if (time.time() if now is None else now) - float(record["minted_at"]) <= MINTED_RUNNER_GRACE_SECONDS:
            return False
        return not (minted_run.emit_live(root, run_id) or _fire_hosts_run(root, run_id))
    except Exception:
        return False


def _fire_hosts_run(repo_root: Path, run_id: str) -> bool:
    """True when a pending or running headless fire with a live driver pid names `run_id`: the fire is
    the runner of a headless-routed run, whatever the placeholder Workflow call reported. Registry reads
    only; a read failure answers False (the harness verdicts stand)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        return bool(halted_run.fire_live(Path(repo_root), run_id))
    except Exception:
        return False


def _run_ended(
    session_id: object,
    script_path: object,
    transcript_path: object,
    minted_at: float,
    dirs: list[str],
    tool_use_id: object = None,
    snapshot: Optional[LaunchSnapshot] = None,
    run_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
    *,
    records_only: bool = False,
    submitted_at: Optional[float] = None,
) -> Optional[str]:
    """`_run_ended_by_harness`, except a run named by a live headless fire is never over: None."""
    ended = _run_ended_by_harness(
        session_id, script_path, transcript_path, minted_at, dirs, tool_use_id, snapshot, run_id, repo_root,
        records_only=records_only, submitted_at=submitted_at,
    )
    if ended is not None and run_id and repo_root is not None and _fire_hosts_run(Path(repo_root), run_id):
        return None
    return ended


def _run_ended_by_harness(
    session_id: object,
    script_path: object,
    transcript_path: object,
    minted_at: float,
    dirs: list[str],
    tool_use_id: object = None,
    snapshot: Optional[LaunchSnapshot] = None,
    run_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
    *,
    records_only: bool = False,
    submitted_at: Optional[float] = None,
) -> Optional[str]:
    """Why the run is over, else None while it is live: `_EVIDENCE` for a terminal task,
    `_REFUSED` for a refused submitting call, and `_TIMER`
    once the unlaunched grace has passed, which is not evidence and never spends the token. A run
    whose stage is minted (or absent) and that has no launch ages out on `MINTED_RUNNER_GRACE_SECONDS`
    instead; it needs `repo_root` and `run_id` to read the stage.

    A run started inside a deferred-emit script has no launch record under its own script and no
    submission: its terminal notification is found by the `run_id` its result names. Trap: a halting run mints its
    next attempt's token before its own finish notice is written, so that notice is newer than `minted_at`; only a
    notice since `submitted_at`, when the attempt was submitted, ends it.

    With `records_only`, no transcript is read: live unless the owner exited (`_EVIDENCE`) or a
    no-launch grace passed (`_TIMER`); a run with launch ids reads live. Trap: a deferred-emit run has no
    launch ids of its own, so it reads over after the grace here; the transcript path alone finds it."""
    if not (isinstance(session_id, str) and session_id) or not isinstance(script_path, str):
        # An ownerless token is the unlaunched state with no owner to read: it ages out on the
        # same bound and is never spent.
        return _TIMER if time.time() - minted_at > UNLAUNCHED_GRACE_SECONDS else None
    task_ids = _own_launch_ids(session_id, script_path, dirs, tool_use_id, minted_at, snapshot)
    has_transcript = not records_only and isinstance(transcript_path, str) and bool(transcript_path)
    tail = None
    if not task_ids and has_transcript and isinstance(tool_use_id, str) and tool_use_id:
        tail = snapshot.tail(transcript_path) if snapshot is not None else _tail(transcript_path)
        if tail:
            seen = tail if tool_use_id in tail else _earlier_lines(transcript_path, tool_use_id) + "\n" + tail
            if _call_refused(seen, tool_use_id):
                return _REFUSED
            recovered = _launch_task_id(seen, tool_use_id)
            if recovered:
                task_ids = [recovered]
    exited = _codex_owner_exited(session_id, minted_at)
    if exited is None:
        exited = _owner_exited(session_id, minted_at if task_ids else None)
    if exited:
        return _EVIDENCE
    if not task_ids:
        if not records_only and run_id:
            if tail is None and has_transcript:
                tail = snapshot.tail(transcript_path) if snapshot is not None else _tail(transcript_path)
            since = max(minted_at, submitted_at) if submitted_at is not None else minted_at
            if _result_names_run(session_id, transcript_path if has_transcript else None, tail or "", run_id, since):
                return _EVIDENCE
        grace = UNLAUNCHED_GRACE_SECONDS
        if run_id and repo_root is not None and _stage_minted(Path(repo_root), run_id):
            grace = MINTED_RUNNER_GRACE_SECONDS
        return _TIMER if time.time() - minted_at > grace else None
    if tail is None and has_transcript:
        tail = snapshot.tail(transcript_path) if snapshot is not None else _tail(transcript_path)
    if not tail:
        return None
    task_id = task_ids[-1]
    if _task_ended(tail, task_id) or _task_gone(tail, task_id):
        return _EVIDENCE
    earlier = _earlier_lines(transcript_path, task_id)
    return _EVIDENCE if earlier and (_task_ended(earlier, task_id) or _task_gone(earlier, task_id)) else None


#: Per-process memo of `_earlier_lines`, keyed (path, needle): a repeat call reads only the bytes
#: appended since the last scan. Bounded by key count (oldest evicted) and by matched bytes per key;
#: the product (16 x 4MiB = 64MiB) is the per-process ceiling in the long-lived engine.
_EARLIER_MEMO_MAX_KEYS = 16
_EARLIER_MEMO_MAX_BYTES = 4 * 1024 * 1024
_EARLIER_PROBE_BYTES = 64


class _EarlierMemo:
    """What one scan of [.., stop) learned. `lines` holds the matching lines that end before `done`
    (the offset after the last newline at or before `stop`) as (start offset, line); `trailing` is
    the matching partial line in [done, stop), re-read once the file grows past `stop`. `probe` is
    the bytes just before `done`: a replaced file whose size still permits reuse fails it."""

    __slots__ = ("done", "stop", "probe", "lines", "trailing")

    def __init__(self, done, stop, probe, lines, trailing) -> None:
        self.done = done
        self.stop = stop
        self.probe = probe
        self.lines = lines
        self.trailing = trailing


_EARLIER_MEMO: dict[tuple[str, str], _EarlierMemo] = {}


def _memo_still_valid(handle, memo: _EarlierMemo, start: int, stop: int) -> bool:
    """False when the file shrank, the window slid past the memo's scanned bytes, or the bytes
    before `memo.done` changed (truncation, replacement). Replacement is detected by a short probe
    only: a rewrite that keeps those bytes and grows reuses the memo."""
    if stop < memo.stop or memo.done < start:
        return False
    if not memo.probe:
        return memo.done == 0
    handle.seek(memo.done - len(memo.probe))
    return handle.read(len(memo.probe)) == memo.probe


def _clip_to_window(entries, start: int, key: bytes) -> list[bytes]:
    """The lines of (offset, line) `entries` as a fresh scan from `start` would see them: a line
    straddling `start` is cut there and kept only if the cut still holds `key`."""
    kept: list[bytes] = []
    for offset, line in entries:
        if offset < start:
            line = line[start - offset:]
            if key not in line:
                continue
        kept.append(line)
    return kept


def _earlier_lines(path: str, needle: str) -> str:
    """The lines holding `needle` in the `_TRANSCRIPT_HEAD_BYTES` before the tail window: a run
    that ended in a session that kept going has its launch and terminal notification there.
    Streams the window in `_SCAN_CHUNK_BYTES` reads and keeps only matching lines plus the open
    partial line, so memory is bounded by the chunk and the longest line, never the window (a
    window with no newline at all degrades to holding it, re-copied per chunk); a
    line straddling the tail boundary is split across both windows and matches neither.

    Memoised per (path, needle) in `_EARLIER_MEMO`: a repeat call scans [memo.done, stop) only, and
    the memo is dropped when the file shrinks or its scanned prefix changes."""
    key = needle.encode("utf-8")
    memo_key = (path, needle)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            stop = max(0, handle.tell() - _TRANSCRIPT_TAIL_BYTES)
            start = max(0, stop - _TRANSCRIPT_HEAD_BYTES)
            memo = _EARLIER_MEMO.get(memo_key)
            if memo is not None and not _memo_still_valid(handle, memo, start, stop):
                memo = None
            if memo is not None and memo.stop == stop:
                entries = list(memo.lines)
                if memo.trailing is not None:
                    entries.append(memo.trailing)
                return b"\n".join(_clip_to_window(entries, start, key)).decode("utf-8", errors="replace")
            found: list[tuple[int, bytes]] = list(memo.lines) if memo is not None else []
            position = memo.done if memo is not None else start
            handle.seek(position)
            remaining = stop - position
            carry = b""
            carry_offset = position
            while remaining > 0:
                chunk = handle.read(min(_SCAN_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                data = carry + chunk
                cut = data.rfind(b"\n") + 1
                base = carry_offset
                carry = data[cut:]
                carry_offset = base + cut
                at = data.find(key, 0, cut) if cut else -1
                while at != -1:
                    line_start = data.rfind(b"\n", 0, at) + 1
                    line_end = data.find(b"\n", at)
                    # rstrip(b"\r"): a CRLF transcript's lines match the LF-split tail's.
                    found.append((base + line_start, data[line_start:line_end].rstrip(b"\r")))
                    at = data.find(key, line_end + 1, cut)
            trailing = (carry_offset, carry.rstrip(b"\r")) if key in carry else None
            probe_from = max(0, carry_offset - min(_EARLIER_PROBE_BYTES, _SCAN_CHUNK_BYTES))
            handle.seek(probe_from)
            probe = handle.read(carry_offset - probe_from)
    except OSError:
        return ""
    stored = [(o, ln) for o, ln in found if o + len(ln) > start]
    _EARLIER_MEMO.pop(memo_key, None)
    if remaining <= 0 and sum(len(ln) for _, ln in stored) <= _EARLIER_MEMO_MAX_BYTES:
        while len(_EARLIER_MEMO) >= _EARLIER_MEMO_MAX_KEYS:
            _EARLIER_MEMO.pop(next(iter(_EARLIER_MEMO)), None)
        _EARLIER_MEMO[memo_key] = _EarlierMemo(carry_offset, stop, probe, stored, trailing)
    entries = stored + ([trailing] if trailing is not None else [])
    return b"\n".join(_clip_to_window(entries, start, key)).decode("utf-8", errors="replace")


def _task_gone(transcript_tail: str, task_id: str) -> bool:
    """True when the tail holds the harness's `No task found with ID: <task_id>` result: the harness
    never ran it, or reaped it, so no terminal notification can follow. Trap: prose that quotes
    `No task found` beside the id (a peer's ask, a log excerpt) must not spend a live token."""
    return f"No task found with ID: {task_id}" in transcript_tail


def _launch_task_id(transcript_tail: str, tool_use_id: str) -> Optional[str]:
    """The harness task id of the lone `async_launched` result for `tool_use_id` in the tail, for
    a run whose `workflow-run-*` launch record temp cleanup removed."""
    launch = _launch_result(transcript_tail, tool_use_id)
    task_id = launch.get("taskId") if launch else None
    return task_id if isinstance(task_id, str) and _SAFE_ID_RE.match(task_id) else None


def _launch_result(transcript_tail: str, tool_use_id: str) -> Optional[dict]:
    """The `toolUseResult` dict of the lone `async_launched` tool_result for `tool_use_id`."""
    for line in _lines_naming(transcript_tail, tool_use_id):
        if '"tool_result"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        message = obj.get("message") if isinstance(obj, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        if len(blocks) != 1 or blocks[0].get("tool_use_id") != tool_use_id:
            continue
        launch = obj.get("toolUseResult")
        if isinstance(launch, dict) and launch.get("status") == "async_launched":
            return launch
        return None
    return None


def _run_transcript_dir(
    session_id: str,
    script_path: object,
    transcript_path: object,
    tool_use_id: object,
    dirs: list[str],
) -> Optional[str]:
    """Where this run's workflow writes its agents' transcripts: the newest launch record's
    `transcript_dir`, else the submitting call's launch result `transcriptDir`; None when neither
    is recoverable (unknown attribution), never raises."""
    try:
        if isinstance(script_path, str) and script_path:
            for _, record in reversed(_launch_records(session_id, script_path, dirs)):
                found = record.get("transcript_dir")
                if isinstance(found, str) and found:
                    return found
        if isinstance(transcript_path, str) and transcript_path and isinstance(tool_use_id, str) and tool_use_id:
            tail = _tail(transcript_path)
            seen = tail if tool_use_id in tail else _earlier_lines(transcript_path, tool_use_id) + "\n" + tail
            launch = _launch_result(seen, tool_use_id)
            found = launch.get("transcriptDir") if launch else None
            if isinstance(found, str) and found:
                return found
    except Exception:
        return None
    return None


def size_stage_run(
    repo_root: Path, session_id: Optional[str], spawn_dir: Optional[str]
) -> Optional[str]:
    """The run id of a live raw-ask run (token kind "ask"; a grind token never names) of this
    session that has bound no sizing and whose launch
    `transcript_dir` is `spawn_dir`: the writer is one of that run's own spawns, in its size stage.

    Unknown attribution (no session, no spawn dir, no recoverable transcript dir) answers None,
    so an agent outside the run is never named."""
    if not session_id or not spawn_dir:
        return None
    root = Path(repo_root)
    dirs = _launch_dirs(None)
    for record in _token_records(root):
        if record.get("session_id") != session_id or record.get("kind", "ask") != "ask":
            continue
        if _run_token.is_unreadable(record):
            continue
        run_id = record["run_id"]
        submission = _read_json(_submission_path(root, run_id)) or {}
        if record.get("sizing_rel") is not None or submission.get("sizing_rel"):
            continue
        script = submission.get("script_path") or record.get("script_path")
        transcript = submission.get("transcript_path")
        tool_use_id = submission.get("tool_use_id")
        if _run_ended(session_id, script, transcript, float(record["minted_at"]), dirs, tool_use_id) is not None:
            continue
        if _same_path(_run_transcript_dir(session_id, script, transcript, tool_use_id, dirs), spawn_dir):
            return run_id
    return None


def _launched_after(root: Path, run_id: str, since: float, record: Optional[dict], dirs: list[str]) -> bool:
    """True when the run's submission record or a non-pending launch record is newer than `since`, or the token record
    that names the launch could not be read."""
    try:
        if _submission_path(root, run_id).stat().st_mtime > since:
            return True
    except OSError:
        pass
    if record is None:
        record = _token_record(root, run_id)
    if _run_token.is_unreadable(record):
        return True
    session_id = (record or {}).get("session_id")
    script = (record or {}).get("script_path")
    if not (isinstance(session_id, str) and session_id and isinstance(script, str) and script):
        return False
    for _task_id, launch in _launch_records(session_id, script, dirs):
        fired = launch.get("fired_at")
        if not launch.get("pending") and isinstance(fired, (int, float)) and fired > since:
            return True
    return False


def _marker_once(path: Path) -> Optional[dict]:
    """`_read_json(path)`, parsed once per call scope while the file on disk stays the same one.

    Trap: only the parsed file is held, never an answer drawn from it: a run can gain a runner or a new
    marker within one call, and a held "no runner" would release a live run."""
    from coordinator_core.git import call_io_scope

    try:
        st = path.stat()
    except OSError:
        return None
    stamp = f"{path}|{st.st_ino}|{st.st_mtime_ns}|{st.st_ctime_ns}|{st.st_size}"
    return call_io_scope.memo("no-runner-marker", stamp, lambda: _read_json(path))


def run_has_no_runner(
    repo_root: Path, run_id: str, *, record: Optional[dict] = None, tmpdir: Optional[str] = None
) -> bool:
    """True when no fire hosts `run_id` and its records prove no runner: a `halted` marker whose cause
    is `minted_without_dispatch` or `abandoned_at_minted`; a `resumed` marker with the stage still
    `minted` and no submission or launch newer than the marker; or `runner_unproven`. The one
    predicate `_record_live`, `workflow.revise` and the resume gate share. Read-only; every read
    failure answers False (unknown is not dead)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.warp_run_deliverable import ABANDONED_AT_MINTED

        root = Path(repo_root)
        if _fire_hosts_run(root, run_id):
            return False
        marker_path = _halted_marker_path(root, run_id)
        marker = _marker_once(marker_path)
        if marker:
            status = marker.get("status")
            if status == _STATUS_HALTED:
                causes = ("minted_without_dispatch", ABANDONED_AT_MINTED)
                return any(marker.get(k) in causes for k in ("halted", halted_run.HALT_REASON_FIELD))
            if status == halted_run.STATUS_RESUMED:
                return _stage_minted(root, run_id) and not _launched_after(
                    root, run_id, marker_path.stat().st_mtime, record, _launch_dirs(tmpdir)
                )
        extra = {k: v for k, v in (("tmpdir", tmpdir), ("record", record)) if v is not None}
        return bool(runner_unproven(root, run_id, **extra))
    except Exception:
        return False


def _holds_ended_marker(root: Path, run_id: str) -> bool:
    """True when the run's record dir holds a `halted`, `landed`, `superseded` or `closed` marker:
    such a run is never working, whatever an unconsumed token says. A `resumed` marker is live
    again here; the index sweep and `live_footprints` use `run_is_over`."""
    marker = _read_json(_halted_marker_path(root, run_id))
    return bool(marker) and marker.get("status") in _ended_statuses()


def run_is_over(root: Path, run_id: str) -> bool:
    """True when a run holds no write claim: an ended marker, or a `resumed` one (a successor run
    owns the work). One `halted.json` read; an unreadable or absent marker answers False."""
    marker = _read_json(_halted_marker_path(root, run_id))
    if not marker:
        return False
    from coordinator_core.ops.dispatch_emit.halted_run import STATUS_RESUMED

    return marker.get("status") in _ended_statuses() + (STATUS_RESUMED,)


def _has_launch(record: dict, dirs: list[str]) -> bool:
    """True when a launch record joins the token's session and script. A token with no submission
    record and no launch was emitted and never fired: the Workflow call writes the submission
    before it launches, so an in-flight call is never read as unfired."""
    session_id = record.get("session_id")
    script = record.get("script_path")
    if not (isinstance(session_id, str) and session_id and isinstance(script, str) and script):
        return False
    return bool(_launch_records(session_id, script, dirs))


def _unfired(root: Path, record: dict, dirs: list[str]) -> bool:
    """True for a token with no submission record and no launch, whether or not `run.json` was
    written: nothing ever fired it, so it holds no claim on its sizing. Never spends the token. A record that could
    not be read names no launch to look for, so it is never unfired."""
    if _run_token.is_unreadable(record):
        return False
    run_id = record["run_id"]
    if _read_json(_submission_path(root, run_id)):
        return False
    return not _has_launch(record, dirs)


def _retire_refused(root: Path, record: dict, sub: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, run_stage_section, RunStageLockTimeout

    rid = record["run_id"]
    if not record.get("ask_sha256") or not _run_token.is_ask_run_id(rid):
        _run_token.consume(root, rid)
        return
    try:
        with run_stage_section(_ask_record_dir(root, rid)):
            path = _submission_path(root, rid)
            # A concurrent retry may already have replaced this invocation.
            if _read_json(path) != sub or _run_token._read_rec(root, rid) != record:
                return
            stage = read_run_stage(root, rid) or {}
            owner = sub.get("session_id")
            call = _harness_call_id(sub)
            if (not owner or not call or record.get("session_id") != owner or stage.get("stage") != "minted"
                    or stage.get("driver_session_ids") or sub.get("stage_only")
                    or not workflow_refused(root, rid)):
                _run_token.consume(root, rid)
                return
            atomic_write_bytes(path, (json.dumps(dict(sub, refused_call=call), sort_keys=True) + "\n").encode())
            _run_token.consume(root, rid, retired_cause={"reason": _REFUSED},
                               refused_workflow=not _run_token._retry_expired(record, time.time()))
    except (RunStageLockTimeout, OSError, ValueError):
        return


def _record_live(
    root: Path,
    record: dict,
    session_id: Optional[str],
    transcript_path: Optional[str],
    dirs: list[str],
    *,
    ended_on_evidence: bool = False,
    snapshot: Optional[LaunchSnapshot] = None,
    records_only: bool = False,
) -> bool:
    """True while the run is live; with `ended_on_evidence`, True only when the run ended on the
    harness's evidence (the one site that consumes the token). `records_only` reads no transcript
    and never spends the token or writes a halt marker; it has no meaning with `ended_on_evidence`."""
    run_id = record["run_id"]
    records_only = records_only and not ended_on_evidence
    if not ended_on_evidence and _holds_ended_marker(root, run_id):
        return False
    if not ended_on_evidence and run_has_no_runner(root, run_id, record=record):
        return False
    if _run_token.is_unreadable(record):
        return not ended_on_evidence
    submission = _read_json(_submission_path(root, run_id)) or {}
    run_session = submission.get("session_id") or record.get("session_id")
    transcript = submission.get("transcript_path") or (
        transcript_path if run_session and run_session == session_id else None
    )
    script = submission.get("script_path") or record.get("script_path")
    submitted_at = submission.get("submitted_at")
    if isinstance(submitted_at, bool) or not isinstance(submitted_at, (int, float)):
        submitted_at = None
    ended = _run_ended(
        run_session,
        script,
        transcript,
        float(record["minted_at"]),
        dirs,
        submission.get("tool_use_id"),
        snapshot,
        run_id,
        root,
        records_only=records_only,
        submitted_at=submitted_at,
    )
    if ended == _REFUSED and not records_only:
        _retire_refused(root, record, submission)
    elif ended == _EVIDENCE and not records_only:
        _run_token.consume(root, run_id)
    if ended_on_evidence:
        return ended in (_EVIDENCE, _REFUSED)
    if records_only:
        return ended is None
    if ended is None and _halted_on_usage_limit(
        root, run_id, record, submission, run_session, transcript, script, dirs
    ):
        return False
    return ended is None


def _halted_on_usage_limit(
    root: Path,
    run_id: str,
    record: dict,
    submission: dict,
    run_session: object,
    transcript: object,
    script: object,
    dirs: list[str],
) -> bool:
    """True when this call wrote the run's `usage_limit` halt marker, so the run stops reading live.
    The token is not consumed: a halt is resumable. Never raises."""
    try:
        if not isinstance(run_session, str) or not run_session:
            return False
        transcript_dir = _run_transcript_dir(run_session, script, transcript, submission.get("tool_use_id"), dirs)
        if not transcript_dir:
            return False
        from coordinator_core.ops.dispatch_emit.usage_limit_halt import halt_run_on_usage_limit

        written = halt_run_on_usage_limit(
            _ask_record_dir(root, run_id),
            os.path.join(transcript_dir, "journal.jsonl"),
            sizing_rel=record.get("sizing_rel") or submission.get("sizing_rel"),
            script_path=script if isinstance(script, str) and script else None,
            now=time.time(),
            require_all_legs=True,
        )
        return written is not None
    except Exception:
        return False


def run_ended_on_evidence(
    repo_root: Path,
    record: dict,
    *,
    tmpdir: Optional[str] = None,
    snapshot: Optional[LaunchSnapshot] = None,
) -> bool:
    """True on owner exit evidence, a terminal or stopped task, a gone task, or a refused call.
    Expiry of the no-launch grace alone returns False.
    `record` is a token record (`run_id`, `minted_at`, `script_path`, `session_id`). Spends the
    token on an evidence end, as `_record_live` does."""
    dirs = snapshot.dirs if snapshot is not None else _launch_dirs(tmpdir)
    if _unfired(Path(repo_root), record, dirs):
        return False
    return _record_live(
        Path(repo_root), record, None, None, dirs, ended_on_evidence=True, snapshot=snapshot
    )


@_scoped
def live_run_for_sizing(
    repo_root: Path,
    sizing_rel: str,
    *,
    session_id: Optional[str] = None,
    transcript_path: Optional[str] = None,
    tmpdir: Optional[str] = None,
) -> Optional[str]:
    """The run id of a live run whose token names `sizing_rel`, else None.

    `session_id`/`transcript_path` are the asking session's: they stand in for a run emitted
    without a submission record (a CLI emit) when that run is this session's own. A token whose
    emitted run has no submission record and no launch is unfired and reads not live (never spent)."""
    root = Path(repo_root)
    rel = _run_token.normalize_sizing_rel(root, sizing_rel)
    if not rel:
        return None
    dirs = _launch_dirs(tmpdir)
    for record in _token_records(root):
        named = record.get("sizing_rel")
        if not isinstance(named, str) or _run_token.normalize_sizing_rel(root, named) != rel:
            continue
        if _unfired(root, record, dirs):
            continue
        if _record_live(root, record, session_id, transcript_path, dirs):
            return record["run_id"]
    return None


@_scoped
def run_for_ask(
    repo_root: Path,
    ask_sha256: str,
    *,
    session_id: Optional[str] = None,
    transcript_path: Optional[str] = None,
    tmpdir: Optional[str] = None,
    retry: Optional[WorkflowRetry] = None,
) -> Optional[tuple[str, str, Optional[str]]]:
    """The run holding the raw ask whose normalized hash is `ask_sha256`, as `(state, run_id,
    sizing_rel)`: state "live" for a running one, "halted" for a not-live one whose gate bound a
    sizing. None when no held record carries the hash. One record listing; no spawn, no walk.
    A live holder wins over a halted one. The submit hook can also ask for "retry" before
    `_record_live` consumes a refused Workflow's token. Only the initial start gate may start it."""
    root = Path(repo_root)
    dirs = _launch_dirs(tmpdir)
    halted: Optional[tuple[str, str, Optional[str]]] = None
    for record in _run_token.held_records(root):
        if record.get("ask_sha256") != ask_sha256 or _unfired(root, record, dirs):
            continue
        sizing = record.get("sizing_rel")
        sizing = sizing if isinstance(sizing, str) and sizing else None
        if retry and session_id and session_id == retry.session_id == record.get("session_id"):
            rid = record["run_id"]
            from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

            if (not (read_run_stage(root, rid) or {}).get("driver_session_ids")
                    and not _run_token._retry_expired(record, time.time())):
                if runner_unproven(root, rid, record=record, tmpdir=tmpdir, retry=retry):
                    return ("retry", rid, sizing)
                if (_stage_minted(root, rid) and not _holds_ended_marker(root, rid)
                        and retry.verdict(_read_json(_submission_path(root, rid)) or {}) == "pending"
                        and not _has_launch(record, dirs)):
                    return ("pending", rid, sizing)
        if _record_live(root, record, session_id, transcript_path, dirs):
            return ("live", record["run_id"], sizing)
        if sizing and halted is None:
            halted = ("halted", record["run_id"], sizing)
    if retry and session_id == retry.session_id and ask_sha256 == retry.ask_sha256:
        parked = _run_token.refused_workflow(root, session_id, ask_sha256)
        if parked:
            rec = parked[0]
            rid = rec["run_id"]
            if runner_unproven(root, rid, record=rec, tmpdir=tmpdir, retry=retry):
                return ("retry", rid, rec.get("sizing_rel"))
            if (_stage_minted(root, rid) and not _holds_ended_marker(root, rid)
                    and retry.verdict(_read_json(_submission_path(root, rid)) or {}) == "pending"):
                return ("pending", rid, rec.get("sizing_rel"))
    return halted


@_scoped
def live_run_for_session(
    repo_root: Path,
    session_id: Optional[str],
    *,
    transcript_path: Optional[str] = None,
    tmpdir: Optional[str] = None,
) -> Optional[str]:
    """The run id of a live run whose token names `session_id`, sizing-bound or raw ask. Inside a
    `listing_scope` the answer is computed once per (root, session, transcript, tmpdir); across
    scopes a record's not-live verdict is reused while every input's stat is unchanged."""
    if not session_id:
        return None
    root = Path(repo_root)
    scope = _LISTING_SCOPE.get()
    memo_key = ("live_run_for_session", str(root), session_id, transcript_path, tmpdir)
    if scope is not None and memo_key in scope:
        return scope[memo_key]
    answer: Optional[str] = None
    stats: dict = {}
    records = _run_token.session_records(root, session_id)
    # Resolved only when a record needs judging: most sessions hold none.
    dirs = _launch_dirs(tmpdir) if records else []
    for record in records:
        cache_key = (str(root), record["run_id"], session_id, transcript_path, tuple(dirs))
        if _not_live_cached(cache_key, stats):
            continue
        read = _liveness_inputs(root, record, transcript_path, dirs)
        if _unfired(root, record, dirs):
            _remember_not_live(root, record, cache_key, read)
            continue
        if _record_live(root, record, session_id, transcript_path, dirs):
            answer = record["run_id"]
            break
        if not _run_token.is_unreadable(record):
            _remember_not_live(root, record, cache_key, read)
    if scope is not None:
        scope[memo_key] = answer
    return answer


#: Not-live verdicts of `live_run_for_session`, keyed (root, run_id, session, transcript, dirs) and
#: holding the (path, stat signature) pairs the verdict read. Bounded by key count, oldest evicted.
#: A live answer is never stored.
_NOT_LIVE_MAX = 512
_NOT_LIVE: dict[tuple, "_Reads"] = {}


def _stat_sig(path: str) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


_Reads = tuple[tuple[str, Optional[tuple[int, int]]], ...]


def _liveness_inputs(
    root: Path, record: dict, transcript_path: Optional[str], dirs: list[str]
) -> _Reads:
    """(path, stat signature) for every path a record's liveness verdict reads, taken before the
    verdict: the submission, the halted marker, the run stage, each launch dir of the record's and
    the submitting session, and the asking and the submitting transcripts."""
    run_id = record["run_id"]
    submission = _read_json(_submission_path(root, run_id)) or {}
    record_dir = _ask_record_dir(root, run_id)
    paths = [
        str(_submission_path(root, run_id)),
        str(_halted_marker_path(root, run_id)),
        str(record_dir / "run-stage.json"),
    ]
    sessions = {s for s in (record.get("session_id"), submission.get("session_id")) if isinstance(s, str)}
    for session in sorted(sessions):
        if not _SAFE_ID_RE.match(session):
            continue
        for tmpdir in dirs:
            try:
                paths.append(str(_launch_records_mod.session_dir(tmpdir, session)))
            except (OSError, ValueError):
                continue
    for transcript in (transcript_path, submission.get("transcript_path")):
        if isinstance(transcript, str) and transcript:
            paths.append(transcript)
    return tuple((path, _stat_sig(path)) for path in paths)


def _not_live_cached(cache_key: tuple, stats: Optional[dict] = None) -> bool:
    """True when this record was judged not live and no input has changed since. `stats` shares one
    stat per path across the records of one call (every token of a session names the same launch
    dir and transcript)."""
    held = _NOT_LIVE.get(cache_key)
    if held is None:
        return False
    if stats is None:
        stats = {}
    for path, sig in held:
        if path not in stats:
            stats[path] = _stat_sig(path)
        if stats[path] != sig:
            break
    else:
        return True
    _NOT_LIVE.pop(cache_key, None)
    return False


def _remember_not_live(root: Path, record: dict, cache_key: tuple, read: _Reads) -> None:
    """Store a not-live verdict against the stat signatures taken before it. A token the verdict
    consumed is gone and never stored: the next call must reach `_record_live` if it reappears."""
    if _run_token.minted_at(root, record["run_id"]) is None:
        return
    if len(_NOT_LIVE) >= _NOT_LIVE_MAX:
        _NOT_LIVE.pop(next(iter(_NOT_LIVE)))
    _NOT_LIVE[cache_key] = read


def _call_refused(transcript_tail: str, tool_use_id: str) -> bool:
    """True only when the transcript holds a lone `tool_result` for `tool_use_id` that is not an
    `async_launched` launch. A call with no result yet, a launch, or a result line carrying
    several results (its `toolUseResult` is unattributable) is not refused."""
    for line in _lines_naming(transcript_tail, tool_use_id):
        if '"tool_result"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        message = obj.get("message") if isinstance(obj, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        if len(blocks) != 1 or blocks[0].get("tool_use_id") != tool_use_id:
            continue
        launch = obj.get("toolUseResult")
        launched = isinstance(launch, dict) and launch.get("status") == "async_launched"
        return not launched
    return False


@_scoped
def unlaunched_run_for_sizing(
    repo_root: Path,
    sizing_rel: str,
    session_id: Optional[str],
    *,
    tmpdir: Optional[str] = None,
) -> Optional[str]:
    """The run id of this session's token for `sizing_rel` whose submitting call was refused.

    Superseded only on positive evidence: no joined launch record AND the submission's
    `tool_use_id` has a non-launch `tool_result` in the transcript. A call still in flight (no
    result yet), a call absent from the transcript, a submission that stored no id, and a token
    of another session all read "not unlaunched"; the grace period retires the rest."""
    if not session_id:
        return None
    root = Path(repo_root)
    rel = _run_token.normalize_sizing_rel(root, sizing_rel)
    if not rel:
        return None
    dirs = _launch_dirs(tmpdir)
    for record in _token_records(root):
        named = record.get("sizing_rel")
        if not isinstance(named, str) or _run_token.normalize_sizing_rel(root, named) != rel:
            continue
        submission = _read_json(_submission_path(root, record["run_id"])) or {}
        if (submission.get("session_id") or record.get("session_id")) != session_id:
            continue
        script = submission.get("script_path") or record.get("script_path")
        if isinstance(script, str) and _launched_task_ids(session_id, script, dirs):
            continue
        tool_use_id = submission.get("tool_use_id")
        transcript = submission.get("transcript_path")
        if not isinstance(tool_use_id, str) or not tool_use_id or not isinstance(transcript, str):
            continue
        tail = _tail(transcript)
        if tail and _call_refused(tail, tool_use_id):
            return record["run_id"]
    return None
