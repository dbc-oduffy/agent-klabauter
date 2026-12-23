"""
coordinator_core.session.peer_roster — live cwd-filtered peer roster.

Purpose: the resolver (`coordinator_core.session.reachability`) answers "how
do I reach the session that holds THIS uuid." Nothing answered "who else is
working in this repo right now" — the question the PM actually asked next
(2026-08-13, spinning this off the resolver's own baton). This module is a
sibling READ over the same `harness_registry.snapshot()`: no second parser,
no duplicated ref/address derivation, no durable file.

Spec backlink: `state/handoffs/2026-08-13-live-peer-roster.md` §§ 1-3.

Negative-spec (Anti-scope, same handoff):
    - No durable roster file, cache, or published registry — `snapshot()`
      is read fresh, once, per `build_roster()` call, and nothing here
      persists a result across calls.
    - Never imports or calls `coordinator_core.session.liveness.
      session_live()` — a roster row is a live-registry CANDIDATE, not a
      reachability guarantee, and this module never claims otherwise.
    - Never reads `~/.claude/teams/`.
    - Never re-derives the `name`/`ref` rules — every row's `address`/`name`/
      `ref` comes from `reachability.resolve_candidates()`, unchanged.
    - No fleet orchestration: this module only reads and filters a snapshot;
      it schedules, assigns, and supervises nothing.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set

from coordinator_core._settings_home import settings_home
from coordinator_core.session import harness_registry
from coordinator_core.session import reachability
from coordinator_core import request_cwd


ROLE_EM = "em"
ROLE_WORKER_LEG = "worker_leg"
ROLE_SUBAGENT = "subagent"

SEND_VIA_HARNESS = "SendMessage"
SEND_VIA_UNIMATRIX = "unimatrix-send"


class EmptySnapshotError(RuntimeError):
    """The registry answered with no records at all, box-wide.

    Raised only when a caller opts in via `build_roster(...,
    raise_on_empty_snapshot=True)`. Separate from `raise_on_failure` because
    it is a separate claim: that flag re-raises an exception, and
    `harness_registry.snapshot()` structurally cannot produce one -- it
    catches every internal failure at its own boundary, including a registry
    directory that is absent or not a directory, and answers `{}`. So the
    read failure that actually happens on this box arrives as an empty dict,
    and a caller that only re-raises exceptions never sees it.

    WHY EMPTY IS A FAILED READ, NOT AN OBSERVATION. `snapshot()` includes
    the CALLING session's own record (`build_roster`'s Self-handling note,
    verified live 2026-08-13). A process running under the harness is
    therefore always at least one record, and zero box-wide means the scan
    found nothing where it must have found the caller -- an unresolvable or
    empty registry directory, not an empty box. This is a box-wide count
    taken BEFORE any cwd filter, so it never confuses "no peers in this
    repo" (a legitimate, quiet `[]`) with "no sessions on this machine".

    A caller running OUTSIDE the harness has no record of its own and could
    in principle see a genuinely empty box. Raising is still the right
    answer there: a box with zero sessions has nobody to read the result.
    """


@dataclass(frozen=True)
class PeerRow:
    """One live session, filtered into the roster and resolved to its own
    `SendMessage` address.

    `address`/`name`/`ref` come from `reachability.resolve_candidates()` —
    `None` for a session whose record lacks a usable `name`/
    `messaging_socket_path` (same degrade-to-`None` contract as
    `reachability.Candidate`, never a guessed or bare-UUID address).
    `status` is display-only (`harness_registry.RegistryRecord.status`'s own
    negative-spec) — never treated as a liveness signal here or by any
    caller. `running_seconds` is a plain number (`time.time() -
    start_epoch`), not formatted prose. `is_self` is `True` exactly for the
    row identified as the caller's own session -- see `build_roster`'s
    docstring for why that row is never silently dropped or silently
    unmarked, and for the two-signal resolution behind it.

    `self_determination` is `"resolved"` when the calling session's own
    identity WAS determined this call (whether or not that session's row
    survives into THIS roster's cwd filter -- a resolved-but-filtered-out
    self is a legitimate outcome, not a defect), or `"unresolved"` when
    neither resolution signal could name it. Carried on every row (not a
    side-channel) so a consumer holding just the rows can still tell "you
    are not in this list because your session is outside this repo" apart
    from "we could not work out which row is you" without a second call --
    see `build_roster`'s docstring.

    `messaging_available` is `reachability.messaging_available()` read off
    the SAME snapshot this roster was built from: `False` means no record
    on the box carries a messaging socket, so the harness's cross-session
    inbox is unbound box-wide and EVERY row's `address` is `None` for that
    one harness-wide reason -- not because these particular peers are
    gone, and not because their records drifted. It is a fact about the
    harness, never about the row it rides on, and it is carried per row
    for the same reason `self_determination` is: `build_roster` returns a
    plain `List[PeerRow]`, so a consumer holding only the rows has no
    side-channel to read it from, and a roster-level slot would need a
    second call or a changed return type for every existing caller.

    Negative-spec: a `True` value is NOT a per-row reachability claim. A
    row can still carry `address=None` while `messaging_available` is
    `True` -- that is the per-peer case (`NotReachableReason.
    PEER_INBOX_ABSENT`/`NO_PEER_NAME`), and the two must not be read as
    the same fact. This field does not re-derive `reachability.
    _not_reachable_reason`'s per-id classification; it reports only the
    harness-wide predicate that classification's first branch consults.

    Joined discovery fields: `repo` is the nearest `.git` ancestor of the
    registry record's cwd (stat walk, no spawn), `None` for a row with no
    registry record, never guessed. `provider` is the record's provider, else
    its router vendor, else `"claude"`; `kind` is unchanged. `box` is the
    Unimatrix box id (`_unimatrix.paths.box_id`; a local row carries
    `local_box()`). `unimatrix_address` is the exact `unimatrix-send --to`
    name, joined on native session id (a face `target`, a codex binding's
    projected address) or a local Claude record's own name; `None` when two
    live local records share the name or no endpoint is registered. A
    foreign-box face is `<name>.<box>`, never the local name. `ready` is
    `unimatrix_address` set and its endpoint existing.
    """

    session_id: str
    address: Optional[str]
    name: Optional[str]
    ref: Optional[str]
    cwd: Optional[str]
    status: Optional[str]
    running_seconds: float
    is_self: bool
    self_determination: str
    messaging_available: bool
    kind: str = "claude"
    pid: Optional[int] = None
    role: str = ROLE_EM
    send_via: Optional[str] = None
    repo: Optional[str] = None
    provider: str = "claude"
    box: Optional[str] = None
    unimatrix_address: Optional[str] = None
    ready: bool = False


class _FaceJoin(NamedTuple):
    """Live local router faces, the face each binding sid joined, and the faces a binding claimed."""

    by_sid: Dict[str, "harness_registry.VendorFaceRecord"]
    consumed: Set[str]
    live: Dict[str, "harness_registry.VendorFaceRecord"]


_NO_JOIN = _FaceJoin({}, set(), {})


_UNIMATRIX_MODULES: Dict[str, object] = {}


def _unimatrix_module(name: str) -> Optional[object]:
    """`coordinator/bin/_unimatrix/<name>.py` loaded once by file path; None when it cannot load."""
    if name not in _UNIMATRIX_MODULES:
        module = None
        try:
            import importlib.util

            path = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "_unimatrix" / f"{name}.py"
            spec = importlib.util.spec_from_file_location(f"_peer_roster_unimatrix_{name}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception:
            module = None
        _UNIMATRIX_MODULES[name] = module
    return _UNIMATRIX_MODULES[name]


_CALL_MEMO: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "peer_roster_call_memo", default=None
)


def _memoised(key: tuple, compute: Callable[[], Any]) -> Any:
    """`compute()` once per key inside one `build_roster` call; uncached outside one."""
    memo = _CALL_MEMO.get()
    if memo is None:
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]


def _local_box() -> Optional[str]:
    def compute() -> Optional[str]:
        paths = _unimatrix_module("paths")
        try:
            return paths.local_box() if paths is not None else None
        except Exception:
            return None

    return _memoised(("local_box",), compute)


def _box_of(raw: Optional[str]) -> Optional[str]:
    """The Unimatrix box id of a row's `box` field; the local box when the field is absent."""
    if not raw:
        return _local_box()
    paths = _unimatrix_module("paths")
    try:
        return paths.box_id(raw) if paths is not None else None
    except Exception:
        return None


def _endpoint_exists(endpoint: Optional[str]) -> bool:
    transport = _unimatrix_module("transport")
    if not endpoint or transport is None:
        return False
    try:
        return bool(transport.endpoint_exists(endpoint))
    except Exception:
        return False


def _repo_of(cwd: Optional[str]) -> Optional[str]:
    """Nearest ancestor of `cwd` (itself included) holding `.git`; no git spawn."""
    if not cwd:
        return None

    def compute() -> Optional[str]:
        try:
            here = Path(cwd)
            for candidate in (here, *here.parents):
                if (candidate / ".git").exists():
                    return str(candidate)
        except OSError:
            return None
        return None

    return _memoised(("repo_of", cwd), compute)


def _sendable(name: Optional[str], box: Optional[str], endpoint: Optional[str]) -> tuple:
    """`(unimatrix_address, ready)` for a router name on `box`: box-suffixed once when `box` is foreign."""
    if not name:
        return None, False
    local = _local_box()
    suffixed = box is None or box == local or name.lower().endswith(f".{box}".lower())
    address = name if suffixed else f"{name}.{box}"
    return address, _endpoint_exists(endpoint)


def _peers_json_targets() -> Dict[tuple, Set[str]]:
    """`(name, vendor)` to the targets peers.json gives it; an unreadable file yields no rows."""
    try:
        rows = json.loads((settings_home() / "unimatrix" / "peers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: Dict[tuple, Set[str]] = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("name", "vendor", "target")):
            out.setdefault((row["name"], row["vendor"]), set()).add(row["target"])
    return out


def _join_vendor_faces(snapshot: dict, *, raise_on_failure: bool = False) -> _FaceJoin:
    """Join each live non-Codex engine binding to the one local router face that addresses it.

    A face qualifies when it is local, not a transport, has a socket, a name and a live process.
    Match order per binding: face target is the sid; same-vendor face named as the binding,
    `<vendor>-<sid>` or (mistral) `vibe-<sid>`; peers.json row of that name and vendor whose only
    target is the sid. Two faces for a sid, or two sids for a face, leave that sid unaddressed.
    Codex bindings are never joined. A DISABLED router joins nothing.
    """
    try:
        if (settings_home() / "unimatrix" / "DISABLED").exists():
            return _NO_JOIN
        live = {
            fsid: face for fsid, face in snapshot.items()
            if isinstance(face, harness_registry.VendorFaceRecord) and not face.far
            and not face.transport and face.name and face.messaging_socket_path
            and _process_alive(face.pid, face.start_epoch)
        }
        peers: Optional[dict] = None
        matches: Dict[str, List[str]] = {}
        for sid, binding in snapshot.items():
            if (not isinstance(binding, harness_registry.HostSessionRegistryRecord)
                    or binding.provider == "codex"
                    or not _process_alive(binding.pid, binding.start_epoch)):
                continue
            vendor = binding.provider
            hits = [fsid for fsid, face in live.items() if face.target == sid]
            same = {fsid: face for fsid, face in live.items() if face.vendor == vendor}
            if not hits:
                names = {binding.name, f"{vendor}-{sid}"}
                if vendor == "mistral":
                    names.add(f"vibe-{sid}")
                hits = [fsid for fsid, face in same.items() if face.name in names]
            if not hits and same:
                peers = _peers_json_targets() if peers is None else peers
                hits = [fsid for fsid, face in same.items() if peers.get((face.name, vendor)) == {sid}]
            if hits:
                matches[sid] = hits
        claims = Counter(fsid for hits in matches.values() for fsid in hits)
        by_sid = {
            sid: live[hits[0]] for sid, hits in matches.items()
            if len(hits) == 1 and claims[hits[0]] == 1
        }
        return _FaceJoin(by_sid, set(claims), live)
    except Exception:
        if raise_on_failure:
            raise
        return _NO_JOIN


def _unjoined_face_rows(
    snapshot: dict,
    join: _FaceJoin,
    *,
    repo_root: Optional[str],
    self_determination: str,
    now: float,
    external: dict,
    roles: bool = True,
) -> List[PeerRow]:
    """One row per live local face no binding claimed; `repo_root` filters on the face's cwd.

    Faces sharing a target are one row with no address. A Codex face is listed only when its
    target has no binding, and never carries an address.
    """
    groups: Dict[str, List[tuple]] = {}
    for fsid, face in join.live.items():
        if fsid in join.consumed:
            continue
        bound = snapshot.get(face.target)
        if face.vendor == "codex" and bound is not None and not isinstance(
            bound, harness_registry.VendorFaceRecord
        ):
            continue
        if repo_root is not None and not _cwd_within_repo(face.cwd, repo_root):
            continue
        groups.setdefault(face.target or fsid, []).append((fsid, face))
    rows: List[PeerRow] = []
    for sid, faces in groups.items():
        fsid, face = faces[0]
        address = face.name if len(faces) == 1 and face.vendor != "codex" else None
        rows.append(
            PeerRow(
                session_id=sid,
                address=address,
                name=face.name,
                ref=None,
                cwd=face.cwd,
                status="pending" if face.leg_mode == "pending" else face.status,
                running_seconds=max(0.0, now - face.start_epoch),
                is_self=False,
                self_determination=self_determination,
                messaging_available=address is not None,
                kind=face.vendor or "unknown",
                pid=None,
                role=_role_of(fsid, face, external) if roles else ROLE_EM,
                send_via=SEND_VIA_UNIMATRIX if address is not None else None,
                provider=face.vendor or "unknown",
                box=_box_of(face.box),
                unimatrix_address=address,
                ready=address is not None and _endpoint_exists(face.messaging_socket_path),
            )
        )
    return rows


def _external_rows() -> dict:
    """Engine-owned registry rows by session id; any read failure yields no rows."""
    try:
        from coordinator_core.session import host_session_registry

        return host_session_registry.snapshot()
    except Exception:
        return {}


def _cmdline_of(pid: int) -> Optional[List[str]]:
    """The process argv via psutil, or None when it cannot be read (no spawn)."""
    try:
        import psutil

        return list(psutil.Process(pid).cmdline())
    except Exception:
        return None


def _is_print_process(pid: object) -> bool:
    """True when the pid's argv carries `-p` or `--print` (a headless claude worker)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    argv = _cmdline_of(pid)
    if not argv:
        return False
    return any(arg == "-p" or arg == "--print" or arg.startswith("--print=") for arg in argv[1:])


def _role_of(sid: str, record: object, external: dict) -> str:
    """`worker_leg` for a non-em engine binding or a claude -p/--print process, `subagent` for an agent_id row, else `em`."""
    row = external.get(sid)
    if row is None:
        if getattr(record, "provider", "claude") != "claude":
            return ROLE_WORKER_LEG
        return ROLE_WORKER_LEG if _is_print_process(getattr(record, "pid", None)) else ROLE_EM
    if row.get("agent_id"):
        return ROLE_SUBAGENT
    return ROLE_EM if row.get("role") == "em" else ROLE_WORKER_LEG


def _worker_rows(
    repo_root: str, box_wide: bool, messaging_available: bool, now: float
) -> List[PeerRow]:
    """Live codex worker records as `kind="codex"` rows; any read failure yields no rows."""
    try:
        from coordinator_core.codex_runner import roster

        records = roster.live_records()
    except Exception:
        return []
    rows: List[PeerRow] = []
    for rec in records:
        try:
            provider = str(rec.get("provider") or "codex")
            cwd = rec.get("cwd")
            if not box_wide and not _cwd_within_repo(cwd, repo_root):
                continue
            rows.append(
                PeerRow(
                    session_id=f"{provider}:{rec['run_id']}",
                    address=None,
                    name=f"{provider}-{rec.get('mode')}",
                    ref=None,
                    cwd=cwd,
                    status="running",
                    running_seconds=max(0.0, now - float(rec.get("start_epoch") or now)),
                    is_self=False,
                    self_determination="resolved",
                    messaging_available=messaging_available,
                    kind=provider,
                    pid=int(rec["pid"]),
                    role=ROLE_WORKER_LEG,
                    provider=provider,
                    box=_local_box(),
                )
            )
        except Exception:
            continue
    return rows


class _LivenessSnapshot:
    """Per-pid liveness answers shared by one roster call: each (pid, epoch) is read once.

    invariant: reads only the pids the roster names; a whole-box `process_iter` costs seconds on Windows.
    """

    def __init__(self) -> None:
        self._seen: Dict[tuple, bool] = {}

    def alive(self, pid: int, start_epoch: float) -> bool:
        from coordinator_core.session import core

        key = (pid, int(round(start_epoch)))
        if key not in self._seen:
            self._seen[key] = core.stable_pid_alive(pid, "", str(key[1]))
        return self._seen[key]


_ACTIVE_SNAPSHOT: contextvars.ContextVar[Optional[_LivenessSnapshot]] = contextvars.ContextVar(
    "peer_roster_liveness_snapshot", default=None
)


@contextlib.contextmanager
def _liveness_snapshot() -> Iterator[None]:
    """One process enumeration shared by every `_process_alive` inside the block.

    Re-entrant: an inner block reuses the outer snapshot. Discarded on exit, never kept across calls.
    """
    if _ACTIVE_SNAPSHOT.get() is not None:
        yield
        return
    token = _ACTIVE_SNAPSHOT.set(_LivenessSnapshot())
    try:
        yield
    finally:
        _ACTIVE_SNAPSHOT.reset(token)


def _process_alive(pid: int, start_epoch: float) -> bool:
    """True iff `pid` is a live process born at `start_epoch`; in-process, no spawn.

    Inside `_liveness_snapshot()` each pid is read once per call; outside it, every call reads the pid.
    """
    from coordinator_core.session import core

    active = _ACTIVE_SNAPSHOT.get()
    if active is not None:
        return active.alive(pid, start_epoch)
    return core.stable_pid_alive(pid, "", str(int(round(start_epoch))))


def _normalize_path(path: str) -> str:
    return _memoised(
        ("normalize", path),
        lambda: os.path.normcase(os.path.normpath(os.path.realpath(path))),
    )


def _cwd_within_repo(cwd: Optional[str], repo_root: str) -> bool:
    if not cwd:
        return False
    norm_cwd = _normalize_path(cwd)
    norm_root = _normalize_path(repo_root)
    return norm_cwd == norm_root or norm_cwd.startswith(norm_root + os.sep)


def _with_liveness_snapshot(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run `fn` inside one `_liveness_snapshot()` block."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            from coordinator_core.session import host_session_registry

            one_scan: Any = host_session_registry.one_snapshot()
        except Exception:
            one_scan = contextlib.nullcontext()
        token = _CALL_MEMO.set({}) if _CALL_MEMO.get() is None else None
        try:
            with _liveness_snapshot(), one_scan:
                return fn(*args, **kwargs)
        finally:
            if token is not None:
                _CALL_MEMO.reset(token)

    return wrapper


@_with_liveness_snapshot
def build_roster(
    repo_root: Optional[str] = None,
    *,
    raise_on_failure: bool = False,
    raise_on_empty_snapshot: bool = False,
    box_wide: bool = False,
    discovery: bool = False,
    roles: bool = True,
) -> List[PeerRow]:
    """Return every session whose process is alive and whose `cwd` is within `repo_root`.

    A registry record whose pid is dead (or recycled, by birth instant) is dropped via
    `core.stable_pid_alive`, so the far snapshot published from this roster inherits the filter.

    `repo_root` defaults to `os.getcwd()` (the CALLING process's own
    directory) when omitted — never an unfiltered dump of the whole
    snapshot (spec § 2: "Do not collapse these into an unfiltered dump").
    Pass a sibling repo's absolute path for the "who is in repo X" view.

    Reads `harness_registry.snapshot()` exactly once. Ref-widening and
    name-collision detection run over the WHOLE snapshot via
    `reachability.resolve_candidates()` BEFORE this function's cwd filter
    is applied — filtering the resolved rows afterward is the only order
    that keeps every row's ref/address identical to what an unfiltered
    caller would see for that same session (spec § "Critical", same
    invariant `resolve_candidates()`'s own docstring pins).

    Self-handling: the harness excludes the calling session from its own
    `ListAgents` view, but `snapshot()` includes it (verified live,
    2026-08-13) -- so the calling session's own row, when its `cwd` also
    matches the filter, is marked `is_self=True` explicitly, never silently
    dropped and never silently left indistinguishable from a peer.

    Self resolution checks `reachability._canonical_self_sid()` first --
    the per-request carried identity, authoritative when present, exactly
    mirroring `reachability.resolve_address`'s own precedence (see that
    accessor's docstring for why: a warm-served request's `self_record()`
    otherwise always resolves to the server's spawner). Only when it
    returns `None` do the legacy TWO independent signals below apply,
    mirroring `reachability.resolve_address`'s own `own_session`
    classification for that case (same rationale, same fallback):

      1. `harness_registry.self_record()` -- the primary, pid-keyed signal.
      2. `reachability._socket_env_self_match` -- `CLAUDE_CODE_MESSAGING_SOCKET`
         compared, as an opaque string, against a snapshot record's own
         `messaging_socket_path`. A second, independent signal because
         signal 1 can decline for a session whose `CLAUDE_PID` IS correctly
         set: measured live 2026-08-13 from inside this very session,
         `_resolve_claude_pid_from_env()` returned `env-miss:name-mismatch`
         -- the expected-name check (`comm == "claude"`) compares against
         this build's ACTUAL process name, which on this box (Claude Code
         2.1.231) is the literal version string `"2.1.231"` (confirmed via
         both `psutil.Process(pid).name()` and `ps -o comm=`; the on-disk
         binary itself is `~/.local/share/claude/versions/2.1.231`, not a
         `claude`-named executable) -- see
         `state/subagent-share/cfc55b39-d5fb-4f2f-b347-3df9c34a83e9/self-record-report.md`
         for the full finding, corroborated independently by a sibling
         `posix-parent-miss:name-mismatch` capture
         (`state/bug-backlog/2026-08-13-stable-pid-capture-can-miss-leaving-a-li-3800b09f19b5.yaml`).
         This module does NOT reimplement that comparison -- it imports the
         one, already-reviewed helper `reachability` already exports for
         exactly this purpose, rather than growing a second divergent
         parser of the same env var.

    Neither signal firing (both `self_record()` declining AND no snapshot
    record's `messaging_socket_path` matching `CLAUDE_CODE_MESSAGING_SOCKET`)
    is a real, expected outcome -- e.g. a headless/non-interactive caller
    with neither env var set -- and is never collapsed into "no self in this
    repo": every returned row's `self_determination` is `"unresolved"` in
    that case (`"resolved"` otherwise), so a consumer can always tell the
    two apart. See `PeerRow.self_determination`'s own docstring.

    Every row also carries `messaging_available`, read once from
    `reachability.messaging_available(snapshot)` off the snapshot already
    taken above -- no second `harness_registry.snapshot()` scan (that
    module's one-fresh-scan-per-call contract stays literally true, and a
    second read would give a torn view), and no local re-derivation of the
    predicate. It answers the question a roster of `address: null` rows
    otherwise leaves open: `False` means the harness's cross-session inbox
    is unbound box-wide, so no peer has an address at all -- the rows are
    live sessions nobody on this box can message, not stale or missing
    records. See `PeerRow.messaging_available`.

    Degrades to an empty list on any internal failure -- an
    absent/unreadable registry, a `self_record()` failure -- rather than
    raising; same advisory-read discipline as `reachability.resolve_address`.
    Note: an empty-list degrade collapses `self_determination` along with
    everything else -- a caller needing to distinguish "no live sessions in
    this repo" from "self undeterminable" needs a non-empty roster to read
    the field from; this mirrors the existing degrade-to-`[]` contract and is
    not a new gap this change introduces.

    BOTH LEGS `raise_on_failure` RE-RAISES ARE INERT AGAINST TODAY'S
    `harness_registry` (review-integrator, per overengineering-reviewer
    dispatch, verified against source rather than taken from the finding as
    given -- the finding itself claimed the opposite and was not applied).
    `harness_registry.snapshot()` (`harness_registry.py:552`) and
    `harness_registry.self_record()` (`harness_registry.py:624`) each end in
    a blanket `except Exception: return {}` / `return None` by explicit
    contract, so neither can produce the exception this flag re-raises; a
    caller relying on `raise_on_failure` to see a registry outage will not.
    Left in place rather than deleted (pre-existing signature;
    `coordinator/bin/session-reachability-cli.py`'s exit-code table depends
    on it) -- do not re-derive this by reading the call site alone next time.

    `raise_on_failure` (default `False`, additive/backward-compatible --
    every existing caller, e.g. `coordinator_core.ops.session_peer_roster`'s
    op veneer, is unaffected and keeps the original never-raise degrade)
    exists ONLY so a caller that itself already wraps this call in its own
    `except Exception` can tell "no live peers in this repo" (a genuine
    empty snapshot/filter result, `[]`) apart from "the registry itself was
    unreadable" (an internal exception) -- the two outcomes this function's
    own internal `except Exception: return []` otherwise collapses
    indistinguishably at the CLI boundary
    (`coordinator/bin/session-reachability-cli.py`'s exit-code table already
    maps a raised exception to `_TRANSPORT_FAIL`, but never saw one because
    this function swallowed it first). When `True`, the internal
    `harness_registry.snapshot()` failure and a `self_record()` failure are
    RE-RAISED to the caller instead of degraded to `[]`/`None`; every other
    empty-roster path (an empty snapshot, or a snapshot with no row inside
    `repo_root`) still returns `[]` exactly as before -- those are not
    failures.

    `raise_on_empty_snapshot` (default `False`, additive, independent of the
    flag above) raises `EmptySnapshotError` when the box-wide snapshot has NO
    records -- a separate flag because it is a separate claim from
    `raise_on_failure`; full incident and rationale at `EmptySnapshotError`,
    the fact's home. The check runs BEFORE the cwd filter, so a repo with no
    peers still returns a quiet `[]` under this flag, exactly as before.

    `box_wide` (default `False`) skips the cwd filter: every live session on
    the box, `repo_root` ignored. Self marking and ref widening are unchanged.

    `discovery` (default `False`, default output unchanged) lists every local vendor session with
    the address to send to: box-wide unless `repo_root` is given, far and transport faces dropped,
    each non-Codex binding given its router face's name (`_join_vendor_faces`), each unclaimed
    local face listed as its own row. `send_via` names the send command, and `messaging_available`
    is per row: `address is not None`.

    `roles` (default `True`) derives each row's `role`, which reads a process argv per Claude row
    and the engine registry. `False` skips both and every row carries `PeerRow.role`'s default.
    """
    face_filter_root = repo_root if discovery and repo_root else None
    if discovery and not repo_root:
        box_wide = True
    try:
        snapshot = harness_registry.snapshot()
    except Exception:
        if raise_on_failure:
            raise
        return []

    if not snapshot:
        if raise_on_empty_snapshot:
            raise EmptySnapshotError(
                "harness registry snapshot is empty box-wide; the calling session's "
                "own record must appear in it, so this is a failed read, not an "
                "empty box"
            )
        return []

    effective_root = repo_root if repo_root else request_cwd.current()

    try:
        self_sid = reachability._canonical_self_sid()
    except Exception:
        self_sid = None
    legacy_self_signals = self_sid is None

    if legacy_self_signals:
        try:
            self_info = harness_registry.self_record()
        except Exception:
            if raise_on_failure:
                raise
            self_info = None
        self_sid = self_info[0] if self_info is not None else None

    if legacy_self_signals and self_sid is None:
        for candidate_sid in snapshot:
            try:
                matched = reachability._socket_env_self_match(candidate_sid, snapshot)
            except Exception:
                matched = False
            if matched:
                self_sid = candidate_sid
                break

    self_determination = "resolved" if self_sid is not None else "unresolved"
    harness_messaging_available = reachability.messaging_available(snapshot)

    candidates_by_sid = {
        candidate.session_id: candidate
        for candidate in reachability.resolve_candidates(snapshot)
    }

    now = time.time()
    external = _external_rows() if roles else {}
    rows: List[PeerRow] = []
    join = _join_vendor_faces(snapshot, raise_on_failure=raise_on_failure) if discovery else _NO_JOIN
    plain_names = Counter(
        r.name for r in snapshot.values()
        if type(r) is harness_registry.RegistryRecord and r.name and _process_alive(r.pid, r.start_epoch)
    )
    for sid, record in snapshot.items():
        if discovery and isinstance(record, harness_registry.VendorFaceRecord):
            continue
        if not box_wide and not _cwd_within_repo(record.cwd, effective_root):
            continue
        if not _process_alive(record.pid, record.start_epoch):
            continue

        candidate = candidates_by_sid.get(sid)
        address = candidate.address if candidate is not None else None
        name = candidate.name if candidate is not None else record.name
        ref = candidate.ref if candidate is not None else None
        running_seconds = max(0.0, now - record.start_epoch)
        kind = getattr(record, "provider", "claude")

        provider = getattr(record, "provider", None) or getattr(record, "vendor", None) or "claude"
        box = _box_of(getattr(record, "box", None))
        if isinstance(record, harness_registry.HostSessionRegistryRecord):
            joined_face = join.by_sid.get(sid)
            if getattr(record, "unimatrix_address", None):
                uni_address, ready = record.unimatrix_address, bool(record.unimatrix_ready)
            elif joined_face is not None and kind != "codex":
                uni_address, ready = _sendable(joined_face.name, box, joined_face.messaging_socket_path)
            else:
                uni_address, ready = None, False
        elif isinstance(record, harness_registry.VendorFaceRecord):
            uni_address, ready = _sendable(record.name, box, record.messaging_socket_path)
        elif record.name and record.messaging_socket_path and plain_names[record.name] == 1:
            uni_address, ready = _sendable(record.name, box, record.messaging_socket_path)
        else:
            uni_address, ready = None, False

        if discovery:
            face = join.by_sid.get(sid)
            if face is not None and kind != "codex":
                address = name = face.name
                ref = None
                send_via: Optional[str] = SEND_VIA_UNIMATRIX
            elif address is not None:
                send_via = SEND_VIA_UNIMATRIX if kind == "codex" else SEND_VIA_HARNESS
            else:
                send_via = None
            row_messaging = address is not None
        else:
            send_via = None
            row_messaging = harness_messaging_available

        rows.append(
            PeerRow(
                session_id=sid,
                address=address,
                name=name,
                ref=ref,
                cwd=record.cwd,
                status=record.status,
                running_seconds=running_seconds,
                is_self=(sid == self_sid),
                self_determination=self_determination,
                messaging_available=row_messaging,
                kind=kind,
                pid=record.pid,
                role=_role_of(sid, record, external) if roles else ROLE_EM,
                send_via=send_via,
                repo=_repo_of(record.cwd),
                provider=provider,
                box=box,
                unimatrix_address=uni_address,
                ready=ready,
            )
        )
    if discovery:
        rows.extend(
            _unjoined_face_rows(
                snapshot,
                join,
                repo_root=face_filter_root,
                self_determination=self_determination,
                now=now,
                external=external,
                roles=roles,
            )
        )
    rows.extend(
        _worker_rows(effective_root, box_wide, False if discovery else harness_messaging_available, now)
    )
    return rows
