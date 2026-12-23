"""Shared post-fire predicate: once an EM main-thread session has launched a Workflow run, the
product paths a LIVE run owns (`is_product_path`) belong to it. A halted or landed run owns
nothing. The Edit/Write hook and the Bash write guard decide through this one module;
`GUARD_NAME` is in `deny_registry`, so `apply_guard_level` returns the deny envelope. Also holds
the two admissions every EM hand-write guard shares (`hand_work_admitted`): authorized terminal
engine-failure recovery, and a recorded PM turn that directed hand work. `prefire_active` is the
pre-fire twin: an EM main-thread session that never fired an engine-ask is refused product writes and
Agent spawns. The live verified Group EM holder is exempt only on the Agent route (the default
`holder_exempt`); product-write callers pass `holder_exempt=False`."""

from __future__ import annotations

import json
import os
import re
import time

from coordinator_core._hook_envelope import deny
from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session import record_homes

GUARD_NAME = "block-em-post-fire-product-write"

_POST_FIRE_DENY = (
    "A live engine run owns this path. Engine route for a gap in a fired run: workflow.revise, "
    "or a follow-up engine_ask.submit whose em_context quotes the receipt's gap line. "
    f"Commit via: `{COMMIT_ROUTE}`."
)

_NON_PRODUCT_TOP_DIRS = ("state", ".coordinator-local")

#: Registry name of the pre-fire deny: the enforcing twin of `hooks.em_submit_injection`.
PREFIRE_GUARD_NAME = "em-submit-injection"
_PREFIRE_DENY = (
    "No engine-ask fired yet: submit first with "
    'Workflow({name: "coordinator:engine-ask", args: {ask: "<the PM ask verbatim>"}}), then wait.'
)
_PREFIRE_FREE_TOP_DIRS = ("scratch",) + _NON_PRODUCT_TOP_DIRS
_PREFIRE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

_HAND_WORK_PHRASES = re.compile(
    r"\b(?:do it yourself|by hand|without the engine|edit directly)\b", re.IGNORECASE
)
_NEGATION_BEFORE = re.compile(r"\b(?:not|never|no|don'?t|dont|didn'?t|isn'?t)\W+(?:\w+\W+){0,3}$", re.IGNORECASE)


def pm_directed_hand_work(session_id: str, cwd: object = None) -> bool:
    """True when a recorded PM turn of `session_id` directs hand work ("do it yourself", "by hand",
    "without the engine", "edit directly") and is not negated just before the phrase. Any read
    failure answers False: the write stays denied."""
    if not session_id:
        return False
    try:
        from coordinator_core.ops import baton_pm_turns

        found = baton_pm_turns.read_turns(
            session_id, cwd if isinstance(cwd, str) and cwd else None, all_turns=True
        )
        for turn in found.get("turns") or []:
            text = str(turn.get("prompt", ""))
            for m in _HAND_WORK_PHRASES.finditer(text):
                if not _NEGATION_BEFORE.search(text[max(0, m.start() - 40) : m.start()]):
                    return True
    except Exception:
        return False
    return False


def hand_work_admitted(root: str, session_id: str, cwd: object = None) -> bool:
    """True when an EM main-session product write is admitted: terminal engine-failure recovery is
    authorized for `session_id` on `root`, or a recorded PM turn directed hand work. The caller
    keeps a PM-directed write inside the XS lane budget."""
    return terminal_recovery_authorized(root, session_id) or pm_directed_hand_work(session_id, cwd)


def terminal_recovery_authorized(root: str, session_id: str) -> bool:
    """`engine_route_state.terminal_engine_failure_recovery_authorized`; False without a root."""
    if not root or not session_id:
        return False
    try:
        from coordinator_core.session.engine_route_state import terminal_engine_failure_recovery_authorized

        return bool(terminal_engine_failure_recovery_authorized(root, session_id))
    except Exception:
        return False


_PUBLISH_SEGMENT_RE = re.compile(
    r"^(?:git(?:\s+-C\s+\S+)?\s+push\b|(?:\S*python[0-9.]*\s+)?(?:\S*/)?percolate-round(?:\.py)?\b)"
)


def is_publish_only(cmd: str) -> bool:
    """True when every `&&`/`;`/newline segment of `cmd` is a `git push` or a `percolate-round` run
    (a `2>&1` merge allowed): publishing commits already made, never a product write. Any pipe,
    other redirect, substitution or heredoc answers False."""
    text = cmd.replace("2>&1", "")
    if any(m in text for m in ("|", ">", "<", "`", "$(")):
        return False
    segments = [s.strip() for s in re.split(r"&&|;|\n", text) if s.strip()]
    return bool(segments) and all(_PUBLISH_SEGMENT_RE.match(s) for s in segments)


def has_terminal_prior_fires(root: str, session_id: str) -> bool:
    """True when `session_id` fired at least one Workflow run on `root` and none is live: its runs
    are all halted, landed, superseded or closed. False on an empty id or root, a live run or any read failure."""
    if not root or not session_id:
        return False
    try:
        if live_run_ids(session_id, root):
            return False
        from coordinator_core.hooks import flag_em_poll_in_flight
        from coordinator_core.session import em_turn_count as etc

        if flag_em_poll_in_flight.session_workflow_run_ids(session_id):
            return True
        last = (etc.read_state(root, session_id, None) or {}).get("last_engine_run_id")
        return isinstance(last, str) and bool(last)
    except Exception:
        return False


#: `(root, engine run id)` pairs already read as landed or closed: terminal, so never re-read for the warm
#: engine's life. Halted is not cached: a refire resumes the same id and makes it live again.
_LANDED: set = set()

#: Seconds a run's landed/halted verdict is reused before its markers are read again. A refired
#: run reads live again once its entry ages out.
VERDICT_WINDOW_S = 2.0

#: Seconds one `live_run_ids` scan may spend before it stops and answers "no live run".
SCAN_BUDGET_S = 0.25

#: `(root, engine run id)` -> `(monotonic stamp, skip)`; `skip` is landed-or-halted.
_VERDICTS: dict = {}


def _now() -> float:
    return time.monotonic()


_SCOPE_TAINT = "_live_launches.tainted"


def _taint() -> None:
    """Mark the running `_live_launches` answer as built on a swallowed lookup error: not shareable."""
    from coordinator_core import warp_live

    scope = warp_live._LISTING_SCOPE.get()
    if scope is not None:
        scope[_SCOPE_TAINT] = True


def _native_run_ids(session_id: str, root: str) -> list:
    """Engine run ids a native (non-harness) session fired, from `native_live_run_ids` with the
    run this session last judged (`last_engine_run_id`) as the prior. Empty without `root` or on
    any read failure."""
    if not root:
        return []
    try:
        from coordinator_core.session import em_turn_count as etc
        from coordinator_core.session.engine_route_state import native_live_run_ids

        prior = (etc.read_state(root, session_id, None) or {}).get("last_engine_run_id")
        return native_live_run_ids(root, session_id, prior if isinstance(prior, str) else None)
    except Exception:
        _taint()
        return []


def live_run_ids(session_id: str, root: str) -> list:
    """Engine run ids this session launched that are neither halted, landed, superseded nor closed.
    Only an id naming an engine run is listed: a deferred-emit carry id (`defer-<hex12>`) and an id
    with no record dir are not (a pending `spooled-<id>` launch is). Empty on an empty id, any read
    failure, or a scan past `SCAN_BUDGET_S`: the record fails open. Each run's markers are read at
    most once per `VERDICT_WINDOW_S`. A superseded or closed run owns nothing, like a halted one."""
    return _live_launches(session_id, root)[0]


def _live_launches(session_id: str, root: str) -> tuple[list, list]:
    """`(run ids, carry ids)` of this session's live launches: `live_run_ids` plus the live deferred-emit
    carry ids it withholds, which `_carry_awaiting_emit` reads to hold the pre-emit window.

    Inside a `warp_live.listing_scope` the answer is computed once per (session, root). An answer whose
    launch-record map or native lookup raised, or that ran past the deadline, is not kept."""
    if not session_id:
        return [], []
    try:
        from pathlib import Path

        from coordinator_core import warp_live
        from coordinator_core.hooks import flag_em_poll_in_flight

        scope = warp_live._LISTING_SCOPE.get()
        memo_key = ("_live_launches", session_id, root)
        if scope is not None:
            if memo_key in scope:
                return list(scope[memo_key][0]), list(scope[memo_key][1])
            scope.pop(_SCOPE_TAINT, None)

        live = []
        carries = []
        deadline = _now() + SCAN_BUDGET_S
        harness_ids = flag_em_poll_in_flight.session_workflow_run_ids(session_id)
        engine_ids = _engine_run_id_map(session_id)
        candidates = []
        for harness_id in harness_ids:
            resolved = _spooled_run_id(engine_ids.get(harness_id, harness_id), root)
            if resolved and resolved not in candidates:
                candidates.append(resolved)
        for native_id in _native_run_ids(session_id, root):
            if native_id not in candidates:
                candidates.append(native_id)
        if not harness_ids and root:
            try:
                bound = _native_live_run_id(session_id, root, deadline=deadline)
            except Exception:
                _taint()
                bound = None
            if bound and bound not in candidates:
                candidates.append(bound)
        for engine_id in candidates:
            if engine_id in live or engine_id in carries:
                continue
            is_carry = bool(_CARRY_ID.fullmatch(engine_id))
            if root:
                if not is_carry and not _names_a_run(engine_id, root):
                    continue
                key = (os.path.normcase(os.path.abspath(root)), engine_id)
                if key in _LANDED:
                    continue
                stamp = _now()
                if stamp > deadline:
                    return [], []
                cached = _VERDICTS.get(key)
                if cached is not None and stamp - cached[0] < VERDICT_WINDOW_S:
                    skip = cached[1]
                else:
                    from coordinator_core.ops import warp_run_deliverable as wrd

                    if wrd._landed(Path(root), engine_id) or wrd._closed(Path(root), engine_id):
                        _LANDED.add(key)
                        continue
                    from coordinator_core.ops.dispatch_emit import live_run_index

                    skip = (
                        bool(wrd._halted(Path(root), engine_id))
                        or wrd._superseded(Path(root), engine_id)
                        or live_run_index.run_landed_by_hand(Path(root), engine_id)
                    )
                    _VERDICTS[key] = (stamp, skip)
                if skip:
                    continue
            (carries if is_carry else live).append(engine_id)
        if scope is not None and _SCOPE_TAINT not in scope and _now() < deadline:
            scope[memo_key] = (list(live), list(carries))
        return live, carries
    except Exception:
        return [], []


def _names_a_run(engine_id: str, root: str) -> bool:
    """True when `engine_id` names an engine run: it has a record dir, or it is a `spooled-<id>` launch
    `_spooled_run_id` kept because its spool entry is still pending or claimed (no run minted yet)."""
    return engine_id.startswith(_SPOOLED_PREFIX) or os.path.isdir(record_homes.record_path(root, "warp", engine_id))


_SPOOLED_PREFIX = "spooled-"


def _spooled_run_id(engine_id: str, root: str) -> str | None:
    """A `spooled-<spool id>` launch (a no-op script that only queued an ask) resolves to the run its
    entry minted, to itself while the entry is still pending, and to None once it is withdrawn or gone.

    invariant: the spooled launch never gets a terminal record of its own, so leaving it unresolved
    read it as a live run forever and every product path as live-owned."""
    if not engine_id.startswith(_SPOOLED_PREFIX) or not root:
        return engine_id
    from coordinator_core.ask_spool import record

    spool_id = engine_id[len(_SPOOLED_PREFIX):]
    try:
        header = record.read_entry(record.entry_path(root, spool_id, record.MINTED_SUFFIX))[0]
    except (OSError, ValueError):
        header = None
    if isinstance(header, dict):
        run_id = header.get("run_id")
        return run_id if isinstance(run_id, str) and run_id else None
    for suffix in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX):
        if os.path.exists(record.entry_path(root, spool_id, suffix)):
            return engine_id
    return None


def _native_live_run_id(session_id: str, root: str, *, deadline: float | None = None) -> str | None:
    from pathlib import Path

    from coordinator_core.session import em_turn_count
    from coordinator_core.session.engine_route_state import (
        PHASE_IN_FLIGHT,
        native_session_route_phase,
        unbound_native_route_phase,
    )

    repo_root = Path(root)
    phase = native_session_route_phase(repo_root, session_id)
    if phase is None:
        deadline = _now() + SCAN_BUDGET_S if deadline is None else deadline
        if _now() >= deadline:
            return None
        prior = (em_turn_count.read_state(repo_root, session_id, None) or {}).get("last_engine_run_id")
        if _now() >= deadline:
            return None
        phase = unbound_native_route_phase(repo_root, session_id, prior if isinstance(prior, str) else None)
        if _now() >= deadline:
            return None
    return phase.run_id if phase == PHASE_IN_FLIGHT else None


def fired(session_id: str, root: str = "") -> bool:
    """True when this session has a live Workflow launch: a run or a deferred-emit carry, launched, and
    not halted, landed, superseded or closed under `root`. Without `root` liveness is unknowable, so
    no run counts as live. False on an empty id or any read failure."""
    if not session_id or not root:
        return False
    return any(_live_launches(session_id, root))


_CARRY_ID = re.compile(r"defer-[0-9a-f]{12}")


def _minted_without_emit(root: str, run_id: str) -> bool:
    """True when `run_id` has a record dir but no `manifest.json`: minted, its emit not yet run."""
    run_dir = record_homes.record_path(root, "warp", run_id)
    return os.path.isdir(run_dir) and not os.path.exists(os.path.join(run_dir, "manifest.json"))


def _carry_launched_at(session_id: str, carries: list) -> float:
    """Latest mtime of this session's launch records whose script is one of `carries`; 0.0 when none
    is readable."""
    latest = 0.0
    try:
        from coordinator_core import launch_records
        from coordinator_core.hooks import flag_em_poll_in_flight

        for name in launch_records.session_record_paths(flag_em_poll_in_flight._tmpdir(), session_id):
            record = flag_em_poll_in_flight.launch_record(name) or {}
            if _engine_id_of_script(str(record.get("scriptPath") or "")) in carries:
                latest = max(latest, os.path.getmtime(name))
    except Exception:
        pass
    return latest


def _carry_settled(root: str, session_id: str, launched_at: float = 0.0) -> bool:
    """True when the run this session last judged (`last_engine_run_id`) was touched at or after
    `launched_at` and has landed, halted, been superseded or closed: a run that ended before the carry
    launched is a prior run's, not the carry's. False on no such run or any read failure."""
    try:
        from pathlib import Path

        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.session import em_turn_count as etc

        last = (etc.read_state(root, session_id, None) or {}).get("last_engine_run_id")
        if not isinstance(last, str) or not last:
            return False
        if os.path.getmtime(record_homes.record_path(root, "warp", last)) < launched_at:
            return False
        return bool(
            wrd._landed(Path(root), last)
            or wrd._halted(Path(root), last)
            or wrd._superseded(Path(root), last)
            or wrd._closed(Path(root), last)
        )
    except Exception:
        return False


def _carry_awaiting_emit(live: list, carries: list, root: str, session_id: str) -> bool:
    """True when the only launch evidence is a deferred-emit carry script (`defer-<hex12>`, no record
    dir of its own): the run's emit has minted no run yet. A real live run (`live`), or a run of this
    carry that has since ended, ends the window; a halted or landed carry is not in `carries`."""
    if not carries or live:
        return False
    if any(os.path.isdir(record_homes.record_path(root, "warp", r)) for r in carries):
        return False
    return not _carry_settled(root, session_id, _carry_launched_at(session_id, carries))


def _window_refuses(path: str, root: str, session_id: str) -> bool:
    """True when `path` (normcase, absolute, inside `root`) is a repo product path the pre-emit window
    withholds: not under `scratch/`, and no terminal-recovery or PM hand-work admission applies."""
    rel = path[len(root) + 1 :] if path != root else ""
    if rel.split(os.sep, 1)[0] == "scratch":
        return False
    return not hand_work_admitted(root, session_id, root)


def _owned_by_live_run(path: str, base: str, session_id: str) -> bool:
    """True when `path` (normcase, absolute) is, or is a directory holding, a path a live run of
    this session declares: a manifest or commit-request path, a declared prefix, or a `writes:`
    entry of an engine row of the run's plan. A live run whose emit has not run (a deferred-emit
    carry with no minted run, or a minted run with no manifest) owns every product path outside
    `scratch/` unless a hand-work admission applies. Halted and landed runs own nothing."""
    from pathlib import Path

    from coordinator_core.ops import warp_run_deliverable as wrd

    root = os.path.abspath(base)
    held = path.rstrip(os.sep) + os.sep

    def hit(rel: str) -> bool:
        owned = os.path.normcase(os.path.abspath(os.path.join(root, rel)))
        return owned == path or owned.startswith(held)

    live, carries = _live_launches(session_id, root)
    unemitted = False
    for run_id in live:
        try:
            paths, prefixes, _unreadable = wrd._manifest_declared(run_id, Path(root))
        except Exception:
            paths, prefixes = (), ()
        if any(hit(p) for p in paths):
            return True
        for pre in prefixes:
            pre_abs = os.path.normcase(os.path.abspath(os.path.join(root, pre)))
            if path == pre_abs or path.startswith(pre_abs + os.sep):
                return True
        plan_known = False
        try:
            plan = _run_plan_file(root, run_id, session_id)
            plan_known = bool(plan)
            if plan:
                with open(plan, encoding="utf-8") as fh:
                    if any(hit(w) for w in _engine_row_writes(fh.read())):
                        return True
        except Exception:
            plan_known = True
        if not (paths or prefixes or plan_known) and _minted_without_emit(root, run_id):
            unemitted = True
    return (unemitted or _carry_awaiting_emit(live, carries, root, session_id)) and _window_refuses(path, root, session_id)


def landed_run_paths(session_id: str, root: str) -> frozenset:
    """Posix repo-relative paths in the recorded own delta of each run of this session that is recorded
    landed (`dispatch.record_halted_run_landed`). Empty on an empty id or root or any read failure."""
    if not session_id or not root:
        return frozenset()
    try:
        from pathlib import Path

        from coordinator_core.hooks import flag_em_poll_in_flight
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import live_run_index
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta

        base = Path(root)
        candidates = [_engine_run_id_map(session_id).get(r, r) for r in flag_em_poll_in_flight.session_workflow_run_ids(session_id)]
        candidates += [n for n in _native_run_ids(session_id, root) if n not in candidates]
        out: set = set()
        for run_id in candidates:
            if wrd._landed(base, run_id) or live_run_index.run_landed_by_hand(base, run_id):
                out.update(recorded_own_delta(base, run_id))
        return frozenset(out)
    except Exception:
        return frozenset()


_DOCTYPE_SUFFIXES = (".md", ".json", ".yaml", ".yml", ".toml", ".txt")


def _is_markdown_path(abs_path: str) -> bool:
    """True when the basename ends in a document-type suffix (`.md`, `.json`, `.yaml`, `.yml`,
    `.toml`, `.txt`), case-insensitive; such a document is never an EM product path."""
    return os.path.basename(str(abs_path)).lower().endswith(_DOCTYPE_SUFFIXES)


def is_product_path(abs_path: str, root: str, session_id: str) -> bool:
    """True for a path inside `root` that a live run of `session_id` declares (manifest or
    commit-request) and that is not under `state/` or `.coordinator-local/`, a
    bootstrap/out-of-repo dir, or the surface an open `performer: em` row names in `writes:`.
    The bare repo root counts as product."""
    from coordinator_core.hooks._em_write_budget import _is_bootstrap_or_out_of_repo

    if not abs_path or not root:
        return False
    if _is_markdown_path(abs_path):
        return False
    path = os.path.normcase(os.path.abspath(abs_path))
    base = os.path.normcase(os.path.abspath(root))
    if path != base and not path.startswith(base + os.sep):
        return False
    probe = abs_path
    if path != base:
        top = path[len(base) + 1 :].split(os.sep, 1)[0]
        if top in _NON_PRODUCT_TOP_DIRS:
            return False
    else:
        # the work-tree probe looks at the parent dir; give it the root's own
        probe = os.path.join(abs_path, ".")
    if _is_bootstrap_or_out_of_repo(probe):
        return False
    if path == base:
        return True
    if os.path.relpath(path, base).replace(os.sep, "/") in {
        os.path.normcase(p) for p in landed_run_paths(session_id, root)
    }:
        return False
    return _owned_by_live_run(path, base, session_id) and not _is_em_row_surface(path, base, session_id)


def _index_path(root: str) -> str:
    """`<gitdir>/index` for `root`, resolving a `.git` FILE's `gitdir:` line (linked worktree)."""
    dot_git = os.path.join(root, ".git")
    if os.path.isfile(dot_git):
        with open(dot_git, encoding="utf-8") as fh:
            line = fh.readline().strip()
        if not line.startswith("gitdir:"):
            raise ValueError("unreadable .git file")
        gitdir = line[len("gitdir:"):].strip()
        if not os.path.isabs(gitdir):
            gitdir = os.path.join(root, gitdir)
        return os.path.join(gitdir, "index")
    return os.path.join(dot_git, "index")


def _index_holds(data: bytes, rel: bytes) -> bool:
    """True when the v2/v3 index `data` has an entry for `rel`. Raises ValueError for a layout whose
    miss proves nothing: other versions (v4 prefix-compresses paths), a `link` (split index)
    extension, or a truncated file."""
    if len(data) < 12 or data[:4] != b"DIRC":
        raise ValueError("not a git index")
    version = int.from_bytes(data[4:8], "big")
    if version not in (2, 3):
        raise ValueError("unsupported index version")
    count = int.from_bytes(data[8:12], "big")
    pos = 12
    found = False
    for _ in range(count):
        if pos + 62 > len(data):
            raise ValueError("truncated index")
        flags = int.from_bytes(data[pos + 60 : pos + 62], "big")
        name_at = pos + 62 + (2 if version == 3 and flags & 0x4000 else 0)
        end = data.find(b"\x00", name_at)
        if end < 0:
            raise ValueError("truncated index")
        if data[name_at:end] == rel:
            found = True
        pos += (end - pos + 8) // 8 * 8
    ext_end = len(data) - 20
    while pos + 8 <= ext_end:
        sig = data[pos : pos + 4]
        if sig == b"link":
            raise ValueError("split index")
        pos += 8 + int.from_bytes(data[pos + 4 : pos + 8], "big")
    return found


def is_empty_untracked(abs_path: str, root: str) -> bool:
    """True only for a regular, non-symlink, zero-byte file inside `root` whose repo-relative path
    the index does not hold. Fails closed (False) on a hit or on anything unreadable, including a
    v4 or split index. Spawns no process."""
    try:
        if os.path.islink(abs_path) or not os.path.isfile(abs_path):
            return False
        if os.path.getsize(abs_path) != 0:
            return False
        rel = os.path.relpath(os.path.abspath(abs_path), os.path.abspath(root))
        if rel.startswith("..") or os.path.isabs(rel):
            return False
        with open(_index_path(root), "rb") as fh:
            data = fh.read()
        return not _index_holds(data, rel.replace(os.sep, "/").encode("utf-8"))
    except (OSError, ValueError):
        return False


_ROW_START = re.compile(r"^\s*-\s+id:\s*['\"]?([^'\"\s]+)")
_KEY_LINE = re.compile(r"^\s*([A-Za-z_]+):\s*(.*?)\s*$")
_ITEM_LINE = re.compile(r"^\s*-\s+['\"]?(.+?)['\"]?\s*$")


def _plan_rows(plan_text: str) -> list[tuple[str, dict]]:
    """`(row_id, {writes, performer?, disposition?})` per plan row. A line scan, not a YAML parse: it
    runs on the deny path under the DR-344 bar."""
    rows: list[tuple[str, dict]] = []
    in_writes = False
    for line in plan_text.splitlines():
        start = _ROW_START.match(line)
        if start:
            rows.append((start.group(1), {"writes": []}))
            in_writes = False
            continue
        if not rows:
            continue
        info = rows[-1][1]
        if in_writes:
            item = _ITEM_LINE.match(line)
            if item:
                info["writes"].append(item.group(1))
                continue
            in_writes = False
        key = _KEY_LINE.match(line)
        if not key:
            continue
        name, value = key.groups()
        if name == "writes":
            in_writes = True
        elif name in ("performer", "disposition"):
            info[name] = value.strip("'\"")
        elif name == "em_run" and value.strip().lower() == "true":
            info.setdefault("performer", "em")
    return rows


def _open_em_row_writes(plan_text: str) -> list[tuple[str, list[str]]]:
    """`(row_id, writes)` for each plan row declaring `performer: em` with no disposition or
    `disposition: open`."""
    return [
        (rid, info["writes"])
        for rid, info in _plan_rows(plan_text)
        if info.get("performer") == "em" and info.get("disposition", "open") == "open"
    ]


def _engine_row_writes(plan_text: str) -> list[str]:
    """`writes:` of every plan row an engine run executes (any row not `performer: em`)."""
    return [w for _rid, info in _plan_rows(plan_text) if info.get("performer") != "em" for w in info["writes"]]


def _engine_run_id_map(session_id: str) -> dict:
    """`{wf_ id: engine run id}` from one pass over this session's launch records, each mapped to
    the `<run_id>.workflow.mjs` stem of its `scriptPath`. One pass per call, never one per run:
    the record count grows with every fire, and a per-run rescan put seconds on every Bash hook."""
    out: dict = {}
    try:
        from coordinator_core import launch_records
        from coordinator_core.hooks import flag_em_poll_in_flight

        for name in launch_records.session_record_paths(flag_em_poll_in_flight._tmpdir(), session_id):
            record = flag_em_poll_in_flight.launch_record(name)
            if not record:
                continue
            run_id = record.get("run_id")
            if not isinstance(run_id, str) or not run_id.startswith("wf_") or run_id in out:
                continue
            engine_id = _engine_id_of_script(str(record.get("scriptPath") or ""))
            if engine_id:
                out[run_id] = engine_id
    except Exception:
        _taint()
    return out


_LAUNCHER_STEM = re.compile(r"resume-(.+)-[0-9a-f]{6}\.launcher")


def _engine_id_of_script(script_path: str) -> str | None:
    """The engine run id a launched script runs: `<run>.workflow.mjs` -> `<run>`; a run's own
    `<run>/resume-script.workflow.mjs` -> `<run>`; `resume-<run>-<hex6>.launcher.workflow.mjs`
    -> `<run>`. Mapping the last two to their stems named no real run, so the run never read as
    halted or landed and stayed live for the life of the session."""
    parts = script_path.replace("\\", "/").split("/")
    name = parts[-1]
    if not name.endswith(".workflow.mjs") or len(name) <= len(".workflow.mjs"):
        return None
    stem = name[: -len(".workflow.mjs")]
    if stem == "resume-script":
        return parts[-2] if len(parts) >= 2 and parts[-2] else None
    launcher = _LAUNCHER_STEM.fullmatch(stem)
    return launcher.group(1) if launcher else stem


def _engine_run_id(run_id: str, session_id: str) -> str:
    """The engine run id behind a harness `wf_` id. Any other id, or an unmappable one, comes back
    unchanged."""
    if not run_id.startswith("wf_"):
        return run_id
    return _engine_run_id_map(session_id).get(run_id, run_id)


def _run_plan_file(root: str, run_id: str, session_id: str = "") -> str | None:
    """The plan file a run's sizing names, else the run's own minted spine."""
    run_id = _engine_run_id(run_id, session_id)
    run_dir = record_homes.record_path(root, "warp", run_id)
    try:
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as fh:
            sizing_rel = json.load(fh).get("sizing_rel")
        if isinstance(sizing_rel, str) and sizing_rel:
            with open(os.path.join(root, sizing_rel), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("plan:"):
                        plan = line[5:].strip().strip("'\"")
                        if plan:
                            return os.path.join(root, plan)
                        break
        for name in os.listdir(run_dir):
            if name.endswith(".spine.md"):
                return os.path.join(run_dir, name)
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _is_em_row_surface(path: str, base: str, session_id: str) -> bool:
    """True when `path` (normcased, absolute) is named in `writes:` of an open `performer: em` row of
    a run this session fired. Any read failure answers False: the path stays product."""
    try:
        from coordinator_core.hooks import flag_em_poll_in_flight

        root = os.path.abspath(base)
        harness_ids = flag_em_poll_in_flight.session_workflow_run_ids(session_id)
        run_ids = list(harness_ids)
        run_ids += [r for r in _native_run_ids(session_id, root) if r not in run_ids]
        try:
            native = None if harness_ids else _native_live_run_id(session_id, root)
        except Exception:
            native = None
        if native and native not in run_ids:
            run_ids.append(native)
        for run_id in run_ids:
            plan = _run_plan_file(root, run_id, session_id)
            if not plan:
                continue
            with open(plan, encoding="utf-8") as fh:
                rows = _open_em_row_writes(fh.read())
            hits = [rid for rid, writes in rows if any(
                os.path.normcase(os.path.abspath(os.path.join(root, w))) == path for w in writes)]
            if not hits:
                continue
            from pathlib import Path

            from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

            discharged = read_em_discharges(Path(plan))
            if any(rid not in discharged for rid in hits):
                return True
    except Exception:
        return False
    return False


def _deny_text(paths: tuple[str, ...]) -> str:
    """The generic advisory, or the CLAUDE.md variant naming the EM grant route when any of `paths`
    is CLAUDE.md-class. Any import or classify failure answers the generic text."""
    try:
        from coordinator_core.claude_md_budget import is_claude_md_class
        from coordinator_core.session.claude_md_grant import GRANT_CLI_COMMAND

        hit = next((p for p in paths if is_claude_md_class(p)), None)
        if hit is not None:
            name = "AGENTS.md" if hit.replace("\\", "/").rsplit("/", 1)[-1] == "AGENTS.md" else "CLAUDE.md"
            return (
                f"{name} edit in a fired run: with the PM's approval run "
                f"`{GRANT_CLI_COMMAND}` from the repo that holds the {name}, then send the edit "
                "through workflow.revise. "
                f"Commit via: `{COMMIT_ROUTE}`."
            )
    except Exception:
        pass
    return _POST_FIRE_DENY


def deny_record(guard_name: str, envelope: object) -> object | None:
    """The Bash chain's `AlternativeRecord` deny for a PreToolUse deny `envelope` (the shape the chain
    admits from a guard), carrying its reason text and the engine route as the offered alternative.
    None when `envelope` is not a deny."""
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    if not isinstance(hso, dict) or hso.get("permissionDecision") != "deny":
        return None
    from coordinator_core.bash_guards._rewrite_support import _deny_record, _offer

    reason = str(hso.get("permissionDecisionReason") or guard_name)
    return _deny_record(
        guard_name,
        reason,
        (_offer('Workflow({name: "coordinator:engine-ask", args: {ask: "<the request, verbatim>"}})', "<the request, verbatim>"),),
        em_text=reason,
    )


def deny_envelope(session_id: str = "", cwd: str | None = None, paths: tuple[str, ...] = ()) -> dict | None:
    """The would-be PreToolUse deny passed through `apply_guard_level`: None, with the fire recorded
    under `session_id`/`cwd` when given, because the guard is unregistered."""
    return apply_guard_level(
        GUARD_NAME, deny("PreToolUse", _deny_text(paths)), session_id=session_id, cwd=cwd)


def prefire_active(
    payload: dict, session_id: str = "", root: str = "", *, holder_exempt: bool = True
) -> bool:
    """True for an EM main-thread session with no engine-ask fire recorded
    (`session_route_phase` unfired) and no hand-work admission. `holder_exempt` (the Agent-route
    default) answers False for the live verified Group EM holder. Product-write callers pass
    `holder_exempt=False`. Any read failure answers False."""
    try:
        from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root
        from coordinator_core.session.engine_route_state import (
            PHASE_UNFIRED,
            is_non_em_worker_payload,
            session_route_phase,
        )

        if is_non_em_worker_payload(payload):
            return False
        session_id = session_id or payload.get("session_id") or ""
        root = root or _repo_root(payload) or ""
        if not session_id or not root or session_route_phase(root, session_id) != PHASE_UNFIRED:
            return False
        if holder_exempt and _is_group_em_holder(root, session_id):
            return False
        return not hand_work_admitted(root, session_id, payload.get("cwd") or root)
    except Exception:
        return False


def _is_group_em_holder(root: str, session_id: str) -> bool:
    """True when `session_id` is the live, verified Group EM holder (`nomination.identify`)."""
    from coordinator_core.group_em import nomination

    identity = nomination.identify(root)
    holder = identity.get("holder") or {}
    return identity.get("state") == "live" and str(holder.get("session_id") or "") == session_id


def prefire_envelope(session_id: str = "", cwd: str | None = None) -> dict | None:
    """The one-line engine-ask deny, passed through `apply_guard_level` under `PREFIRE_GUARD_NAME`."""
    return apply_guard_level(
        PREFIRE_GUARD_NAME, deny("PreToolUse", _PREFIRE_DENY), session_id=session_id, cwd=cwd)


def prefire_product_path(abs_path: str, root: str) -> bool:
    """True for a path inside `root` outside `scratch/`, `state/` and `.coordinator-local/` and not a
    bootstrap or out-of-repo dir."""
    from coordinator_core.hooks._em_write_budget import _is_bootstrap_or_out_of_repo

    if _is_markdown_path(abs_path):
        return False
    path = os.path.normcase(os.path.abspath(abs_path))
    base = os.path.normcase(os.path.abspath(root))
    if path != base and not path.startswith(base + os.sep):
        return False
    if path != base and path[len(base) + 1 :].split(os.sep, 1)[0] in _PREFIRE_FREE_TOP_DIRS:
        return False
    return not _is_bootstrap_or_out_of_repo(abs_path)


def _write_paths(tool_input: dict, base: str) -> list:
    """Absolute paths an Edit/Write/MultiEdit/NotebookEdit call names, relative ones against `base`."""
    raw = [tool_input.get("file_path"), tool_input.get("notebook_path")]
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        raw.extend(e.get("file_path") for e in edits if isinstance(e, dict))
    return [p if os.path.isabs(p) else os.path.join(base, p) for p in raw if isinstance(p, str) and p]


def prefire_write_deny(payload: dict) -> dict | None:
    """The pre-fire deny for an Edit/Write/MultiEdit/NotebookEdit payload that names a repo product
    path in an EM main-thread session that has not fired an engine-ask; None otherwise. Fail-open."""
    try:
        if payload.get("tool_name") not in _PREFIRE_WRITE_TOOLS:
            return None
        from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root

        tool_input = payload.get("tool_input")
        root = _repo_root(payload)
        if not root or not isinstance(tool_input, dict):
            return None
        paths = _write_paths(tool_input, payload.get("cwd") or root)
        if not any(prefire_product_path(p, root) for p in paths):
            return None
        if not prefire_active(payload, "", root, holder_exempt=False):
            return None
        return prefire_envelope(payload.get("session_id") or "", payload.get("cwd"))
    except Exception:
        return None
