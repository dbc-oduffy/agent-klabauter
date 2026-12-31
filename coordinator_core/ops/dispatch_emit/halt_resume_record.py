"""The halt-resume record: halt-time work stored beside `halted.json`, plus the bounded-read seam.

`resume.json` carries what a halted run already determined (composed script, hoisted fragments,
sizing gate verdict, landed-state sha) with a fingerprint of its inputs. A reader checks the
fingerprint and never recomputes. No git spawn and no listing here (the caller resolves the halted run first); every read is deadline-bound
through `bounded_read`, which a stalled disk cannot hold past its deadline.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Generator, Optional, Union

from coordinator_core.atomic_replace import atomic_write_bytes

RESUME_FILE = "resume.json"
REFIRE_LOG_FILE = "refire-launches.jsonl"
REFIRE_PENDING_FILE = "refire-pending.json"
BUILDING_FILE = "resume.building"
RECOMPOSE_TTL_S = 300.0
RECLAIM_DEADLINE_S = RECOMPOSE_TTL_S
RECLAIM_RECEIPTS_FILE = "resume.reclaim-receipts.jsonl"
SCHEMA = "halt-resume-record/1"
RECORD_FIELDS = ("composed_script_rel", "hoisted_fragments", "gate_verdict", "landed_state_sha")


class _Sentinel:
    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name

    def __bool__(self) -> bool:
        return False


MISSING = _Sentinel("MISSING")
STALLED = _Sentinel("STALLED")

_inflight: dict[str, threading.Event] = {}
#: Those of `_inflight` that outlived the deadline of the call that began them.
_given_up: set[threading.Event] = set()
_inflight_lock = threading.Lock()


OVERSIZE = _Sentinel("OVERSIZE")
DEFAULT_MAX_BYTES = 32 * 1024 * 1024


#: An OSError that says the file is not there; any other one (Windows: the file is being replaced) is read again
#: after each `DENIED_RETRY_S` pause before it counts as unreadable.
NOT_THERE = (FileNotFoundError, NotADirectoryError, IsADirectoryError)
DENIED_RETRY_S = (0.005, 0.01, 0.02)


def _read_file(path: Path) -> bytes:
    return path.read_bytes()


_idle_workers: list = []
_idle_lock = threading.Lock()


def _worker_loop(jobs: "queue.SimpleQueue") -> None:
    while True:
        job = jobs.get()
        try:
            job()
        finally:
            with _idle_lock:
                _idle_workers.append(jobs)


def _forget_workers_after_fork() -> None:
    """Trap: a forked child inherits the idle list but none of its threads, so a read handed to one stalls until
    its deadline and a live record reads as absent."""
    global _inflight_lock, _idle_lock
    _inflight_lock, _idle_lock = threading.Lock(), threading.Lock()
    _idle_workers.clear()
    _inflight.clear()
    _given_up.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_workers_after_fork)


def _run_on_worker(job) -> None:
    """Run `job` on an idle daemon worker, starting one only when none is idle. A worker stuck in a
    stalled read is not idle, so a later read never queues behind it."""
    with _idle_lock:
        jobs = _idle_workers.pop() if _idle_workers else None
    if jobs is None:
        jobs = queue.SimpleQueue()
        threading.Thread(target=_worker_loop, args=(jobs,), daemon=True).start()
    jobs.put(job)


def bounded_read(
    path: Union[str, Path],
    deadline_ms: float,
    max_bytes: int = DEFAULT_MAX_BYTES,
    await_inflight: bool = False,
) -> Union[bytes, _Sentinel]:
    """Bytes of `path`, `MISSING` when absent or unreadable, `OVERSIZE` when the file exceeds
    `max_bytes`, `STALLED` when the read outlives `deadline_ms`. The size check runs before the
    read, on the worker thread. The read runs on a daemon thread left to finish after a stall; at
    most one read per path is in flight. A second call while one is outstanding waits, within
    `deadline_ms`, for that read to finish and then reads with whatever deadline remains; once a
    caller gave that read up as stalled it returns `STALLED` at once, unless `await_inflight`.

    Trap: two threads that read one healthy file at the same moment are no stall; `STALLED` for the
    second one made a live record read as absent."""
    key = str(path)
    started = time.monotonic()
    done = threading.Event()
    with _inflight_lock:
        pending = _inflight.get(key)
        if pending is None:
            _inflight[key] = done
        given_up = pending is not None and pending in _given_up
    if pending is not None:
        if (given_up and not await_inflight) or not pending.wait(max(deadline_ms, 0) / 1000.0):
            return STALLED
        remaining_ms = deadline_ms - (time.monotonic() - started) * 1000.0
        return bounded_read(path, remaining_ms, max_bytes, await_inflight)
    box: list = []

    def work() -> None:
        try:
            for pause_s in (*DENIED_RETRY_S, None):
                try:
                    if Path(key).stat().st_size > max_bytes:
                        box.append(OVERSIZE)
                    else:
                        data = _read_file(Path(key))
                        box.append(OVERSIZE if len(data) > max_bytes else data)
                    break
                except NOT_THERE:
                    raise
                except OSError:
                    if pause_s is None:
                        raise
                    time.sleep(pause_s)
        except OSError:
            box.append(MISSING)
        except BaseException:
            box.append(MISSING)
        finally:
            with _inflight_lock:
                _inflight.pop(key, None)
                _given_up.discard(done)
            done.set()

    try:
        _run_on_worker(work)
    except BaseException:
        with _inflight_lock:
            _inflight.pop(key, None)
        done.set()
        return STALLED
    if not done.wait(max(deadline_ms, 0) / 1000.0):
        with _inflight_lock:
            if _inflight.get(key) is done:
                _given_up.add(done)
        return STALLED
    return box[0]


_write_inflight: dict[str, threading.Event] = {}
_daemon_writes_inflight = 0
_write_inflight_lock = threading.Lock()


def write_outstanding(path: Union[str, Path]) -> bool:
    """True while a `bounded_write` to `path` is still running, on its worker thread or inline."""
    with _write_inflight_lock:
        return str(path) in _write_inflight


def await_inflight_write(path: Union[str, Path], deadline_ms: float) -> bool:
    """Wait up to `deadline_ms` for the write in flight to `path` to finish: True when none is in flight or it finished, False on timeout."""
    with _write_inflight_lock:
        done = _write_inflight.get(str(path))
    if done is None:
        return True
    return done.wait(timeout=max(deadline_ms, 0.0) / 1000.0)


MAX_OUTSTANDING_WRITES = 8
_write_budget: contextvars.ContextVar = contextvars.ContextVar("bounded_write_budget", default=None)


@contextlib.contextmanager
def write_budget(total_ms: float) -> Generator[None]:
    """Every `bounded_write` inside the block (and in contexts copied from it) shares `total_ms` of caller wait: each waits at most what is left."""
    token = _write_budget.set([float(total_ms)])
    try:
        yield
    finally:
        _write_budget.reset(token)


def write_admitted(path: Union[str, Path], *, inline: bool = False) -> bool:
    """False when a `bounded_write` to `path` would be refused unstarted: one is outstanding for it, or, unless `inline`, `MAX_OUTSTANDING_WRITES` worker-thread writes are in flight."""
    with _write_inflight_lock:
        if str(path) in _write_inflight:
            return False
        return inline or _daemon_writes_inflight < MAX_OUTSTANDING_WRITES


def bounded_write(
    path: Union[str, Path], data: bytes, deadline_ms: float, *, preserve_mode: bool = True, sweep: bool = True, inline: bool = False
) -> Optional[_Sentinel]:
    """Atomically write `data` to `path`: `None` on success, `STALLED` when the write outlives
    `deadline_ms` (or the enclosing `write_budget`'s remainder); an `OSError` on the worker is re-raised here. The write keeps running on a daemon
    thread after a stall (it may still land). At most one write per path is in flight, so a second
    call while one is outstanding returns `STALLED` at once, as does any worker-thread call past `MAX_OUTSTANDING_WRITES` worker threads in flight.
    With `inline` the write runs on the calling thread (no worker, no wake), unbounded by `deadline_ms`, and an
    `OSError` propagates; it counts against no cap, so only an outstanding write to the same path returns `STALLED`."""
    budget = _write_budget.get()
    if budget is not None:
        deadline_ms = min(deadline_ms, budget[0])
    waited_from = time.monotonic()
    key = str(path)
    write_kw: dict = {"preserve_mode": preserve_mode}
    if not sweep:
        write_kw["sweep"] = False
    global _daemon_writes_inflight
    done = threading.Event()
    with _write_inflight_lock:
        if key in _write_inflight or (not inline and _daemon_writes_inflight >= MAX_OUTSTANDING_WRITES):
            return STALLED
        _write_inflight[key] = done
        if not inline:
            _daemon_writes_inflight += 1

    def release() -> None:
        global _daemon_writes_inflight
        with _write_inflight_lock:
            _write_inflight.pop(key, None)
            if not inline:
                _daemon_writes_inflight -= 1
        done.set()

    if inline:
        try:
            atomic_write_bytes(Path(key), data, **write_kw)
        finally:
            release()
        return None
    box: list = []

    def work() -> None:
        try:
            atomic_write_bytes(Path(key), data, **write_kw)
        except BaseException as exc:
            box.append(exc)
        finally:
            release()

    try:
        threading.Thread(target=work, daemon=True).start()
    except BaseException:
        release()
        return STALLED
    finished = done.wait(max(deadline_ms, 0) / 1000.0)
    if budget is not None:
        budget[0] = max(budget[0] - (time.monotonic() - waited_from) * 1000.0, 0.0)
    if not finished:
        return STALLED
    if box:
        raise box[0]
    return None


HINT_DIR = ".coordinator-local/halt-resume-hint"
HINT_READ_DEADLINE_MS = 50.0


def _hint_path(root: Union[str, Path], sizing_rel: str) -> Path:
    key = hashlib.sha256(sizing_rel.replace("\\", "/").encode("utf-8")).hexdigest()[:20]
    return Path(root) / HINT_DIR / f"{key}.txt"


def write_hint(root: Union[str, Path], sizing_rel: str, run_id: str) -> None:
    """Remember the halted run a refire of `sizing_rel` resumes, so a refire whose halted-run lookup stalls can still name it."""
    path = _hint_path(root, sizing_rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, run_id.encode("utf-8"))


def read_hint(root: Union[str, Path], sizing_rel: str) -> Optional[str]:
    """The run id `write_hint` stored for `sizing_rel`; None when absent, unreadable, unsafe or stalled past `HINT_READ_DEADLINE_MS`."""
    raw = bounded_read(_hint_path(root, sizing_rel), HINT_READ_DEADLINE_MS)
    if not isinstance(raw, bytes):
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    return text if text and all(c.isalnum() or c in "-_" for c in text) else None


_ABSENT = "absent"
_FILE_SHA_MEMO: dict = {}
_WORKFLOW_SHA_MEMO: dict = {}
_PROVIDER_ROOT_MEMO: dict = {}
_memo_lock = threading.Lock()


def _stat_sig(path: Path) -> Union[tuple, str, None]:
    """`(st_mtime_ns, st_size)` of `path`, `_ABSENT` for a file that does not exist, None when the stat
    fails any other way: None means "cannot prove unchanged", so a caller recomputes and never memoises."""
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return _ABSENT
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


_RACY_WINDOW_NS = 2_000_000_000


def _settled(sig: Union[tuple, str, None]) -> bool:
    """True when `sig` may key a memo entry: a file modified within `_RACY_WINDOW_NS` can be rewritten to the
    same size inside one timestamp tick, so its signature cannot prove the bytes unchanged (git's racy-clean rule)."""
    if not isinstance(sig, tuple):
        return sig is _ABSENT
    return time.time_ns() - sig[0] > _RACY_WINDOW_NS


def _sha256_file(path: Path) -> Optional[str]:
    """sha256 of the file's bytes (None when unreadable), memoised in-process on the file's `(mtime_ns, size)`:
    the stat is taken before the read, so a write landing mid-read leaves a signature the next call refuses."""
    sig = _stat_sig(path)
    if sig is _ABSENT:
        return None
    key = str(path)
    if sig is not None:
        with _memo_lock:
            hit = _FILE_SHA_MEMO.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    if isinstance(sig, tuple) and _settled(sig):
        with _memo_lock:
            _FILE_SHA_MEMO[key] = (sig, digest)
    return digest


def fingerprint_of(root: Union[str, Path], plan_rel: Optional[str], sizing_rel: Optional[str], halt_head: Optional[str]) -> dict:
    """The record's validity key: sha256 of the plan and sizing file bytes (None for an absent or
    unnamed file), the plan's `.evidence.yaml` sidecar (its premise verdicts decide which rows dispatch) and the
    HEAD at halt. Hashes bytes; spawns nothing."""
    root = Path(root)
    sidecar = (root / plan_rel).with_suffix(".evidence.yaml") if plan_rel else None
    return {
        "plan_sha256": _sha256_file(root / plan_rel) if plan_rel else None,
        "premise_sidecar_sha256": _sha256_file(sidecar) if sidecar else None,
        "sizing_sha256": _sha256_file(root / sizing_rel) if sizing_rel else None,
        "halt_head": halt_head,
    }


def inherited_stop_after(root: Union[str, Path], record_dir: Union[str, Path]) -> Optional[str]:
    """`plan` when the halted run's lineage still owes a park; None once the run's own halt is the park
    (a deliberate resume of a parked run stages), the run has already staged (its `manifest.json`
    exists, so the plan stage is behind it and a resume can only execute), or no ancestor carries
    one. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import lineage_stop_after, park_discharged

    if (Path(record_dir) / "manifest.json").is_file():
        return None
    marker = halted_run._read(Path(record_dir))
    if marker and park_discharged(marker):
        return None
    return lineage_stop_after(Path(root), Path(record_dir).name)


_ENGINE_IDENTITY: list = []

LAUNCH_IDENTITY_FIELD = "launch_engine_identity"
TERMINAL_SHA_FIELD = "terminal_engine_sha"


def _running_identity() -> dict:
    """The running engine's `engine_identity` as a dict (`sha`, `basis`, `source_head`), resolved once per
    process: an engine swap starts a new process, so a process never sees two answers. No spawn."""
    if not _ENGINE_IDENTITY:
        from coordinator_core.engine_version import engine_identity

        _ENGINE_IDENTITY.append(engine_identity()._asdict())
    return _ENGINE_IDENTITY[0]


def engine_sha() -> Optional[str]:
    """The running engine's identity sha (published stamp first, source head otherwise); None when unresolvable.
    The fingerprint compares it to the reading process's own, so a record composed by another engine reads stale."""
    return _running_identity()["sha"]


def workflow_text_sha256() -> str:
    """sha256 over the plan-blitz and roadmap-blitz source texts a composed resume script embeds, each read
    through its own loader (plugin root via `resolve_caller_context`). A source that does not resolve
    contributes a fixed per-source sentinel, never the empty string, so it reads unequal to a resolved one.
    Spawns nothing."""
    from coordinator_core.ops.dispatch_emit.ask_plan_blitz import AskPlanBlitzRefused, load_plan_blitz_text
    from coordinator_core.ops.dispatch_emit.ask_roadmap import ROADMAP_BLITZ_SOURCE, load_roadmap_blitz_text

    loaders = (("plan-blitz", load_plan_blitz_text), ("roadmap-blitz", load_roadmap_blitz_text))
    key = None
    sigs: tuple = ()
    if all(getattr(load, "__module__", "").startswith("coordinator_core.ops.dispatch_emit.ask_") for _, load in loaders):
        try:
            from coordinator_core.warm.caller_context import resolve_caller_context

            plugin_root = resolve_caller_context().plugin_root
        except Exception:
            plugin_root = None
        if plugin_root:
            sources = (Path(plugin_root) / "workflows" / "plan-blitz.mjs", Path(plugin_root).joinpath(*ROADMAP_BLITZ_SOURCE))
            sigs = tuple(_stat_sig(p) for p in sources)
            if all(s is not None for s in sigs):
                key = tuple(str(p) for p in sources)
                with _memo_lock:
                    hit = _WORKFLOW_SHA_MEMO.get(key)
                if hit is not None and hit[0] == sigs:
                    return hit[1]
    parts = []
    for name, load in loaders:
        try:
            text = load()
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        except (AskPlanBlitzRefused, OSError, UnicodeDecodeError):
            digest = f"unresolved:{name}"
        parts.append(f"{name}={digest}")
    result = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    if key is not None and all(_settled(s) for s in sigs):
        with _memo_lock:
            _WORKFLOW_SHA_MEMO[key] = (sigs, result)
    return result


def selected_agent_rel(selects: object) -> Optional[str]:
    """Plugin-relative agent file a declaration's `selects` (`<plugin>:<agent>`) names, else None."""
    if isinstance(selects, str) and ":" in selects:
        return f"agents/{selects.partition(':')[2]}.md"
    return None


def provider_prompt_sha256(roots: Optional[list] = None) -> str:
    """sha256 over the sorted (plugin, slot, declaration bytes, selected agent-file bytes) of every installed
    research-belt declaration for both slots, read directly over `installed_plugin_roots()` (or `roots`).
    Declarations are not filtered by write triggers, so an edit to any installed provider file changes the
    hash. A file that cannot be read contributes `unresolved:<plugin>`. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _plugin_name, installed_plugin_roots
    from coordinator_core.ops.dispatch_emit.research_belts import DECLARATION_FILE

    parts = []
    try:
        root_list = list(installed_plugin_roots() if roots is None else roots)
    except Exception:
        root_list = []
        parts.append("discovery-failed")
    memoise = getattr(_plugin_name, "__module__", "") == "coordinator_core.ops.dispatch_emit.plugin_review_overlay"
    for plugin_root in root_list:
        plugin_root = Path(plugin_root)
        key = str(plugin_root)
        if memoise:
            with _memo_lock:
                hit = _PROVIDER_ROOT_MEMO.get(key)
            if hit is not None and all(_stat_sig(Path(p)) == sig for p, sig in hit[0]):
                parts.extend(hit[1])
                continue
        root_parts, watched = _plugin_root_parts(plugin_root, DECLARATION_FILE, _plugin_name)
        parts.extend(root_parts)
        if memoise and watched is not None:
            with _memo_lock:
                _PROVIDER_ROOT_MEMO[key] = (watched, root_parts)
    return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()


def _plugin_root_parts(plugin_root: Path, declaration_file: dict, plugin_name) -> tuple:
    """`(parts, watched)` for one plugin root: the hash parts `provider_prompt_sha256` joins, and the
    `((path, sig), ...)` of every file whose bytes (or absence) decided them, taken before each read.
    `watched` is None when any stat or read failed, so the caller does not memoise that answer."""
    watched: Optional[list] = []

    def watch(path: Path) -> None:
        nonlocal watched
        sig = _stat_sig(path)
        if not _settled(sig):
            watched = None
        elif watched is not None:
            watched.append((str(path), sig))

    parts = []
    watch(plugin_root / ".claude-plugin" / "plugin.json")
    plugin = plugin_name(plugin_root)
    for slot in sorted(declaration_file):
        decl = plugin_root / declaration_file[slot]
        watch(decl)
        if not decl.is_file():
            continue
        try:
            raw = decl.read_bytes()
            decl_digest = hashlib.sha256(raw).hexdigest()
        except OSError:
            watched = None
            parts.append(f"{plugin}|{slot}|unresolved:{plugin}")
            continue
        agent_digest = f"unresolved:{plugin}"
        try:
            selects = json.loads(raw.decode("utf-8")).get("selects")
            agent_rel = selected_agent_rel(selects)
            if agent_rel:
                agent_file = plugin_root / agent_rel
                watch(agent_file)
                agent_digest = hashlib.sha256(agent_file.read_bytes()).hexdigest()
        except FileNotFoundError:
            pass
        except OSError:
            watched = None
        except (ValueError, AttributeError, UnicodeDecodeError):
            pass
        parts.append(f"{plugin}|{slot}|{decl_digest}|{agent_digest}")
    return parts, (tuple(watched) if watched is not None else None)


def recorded_session_id(root: Path, run_id: str) -> str:
    from coordinator_core.git.commit_trailers import _UUID_RE
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    session_id = (read_run_stage(root, run_id) or {}).get("session_id")
    return session_id if isinstance(session_id, str) and _UUID_RE.fullmatch(session_id) else ""


def fingerprint_for_run(
    root: Union[str, Path],
    record_dir: Union[str, Path],
    sizing_rel: Optional[str],
    plan_rel: Optional[str],
    landed_state_sha: Union[str, None, _Sentinel] = MISSING,
    workflow_text: Optional[str] = None,
    provider_text: Optional[str] = None,
) -> dict:
    """The one fingerprint both sides compute: `plan_rel` is the resolved resume plan (the producer
    derives it, the record stores it as `resume_plan_rel`, the reader passes the resolution it
    wants served) and the halt HEAD is `halted_run_base(record_dir)`, stable across peer commits.
    `landed_state_sha` joins the key only when given (the reader never computes it: that costs a
    git spawn). `engine_sha` names the engine that composes or reads, so a record composed by another
    engine reads stale. `workflow_text_sha256` (a producer passes the value it hashed before composing as
    `workflow_text`) keys the embedded workflow source text the same way, and `provider_prompt_sha256` (passed as
    `provider_text`) keys the installed research-belt provider prompt files. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit.halted_run import halted_run_base, revised_halt

    fp = fingerprint_of(root, plan_rel, sizing_rel, halted_run_base(Path(record_dir)))
    fp["resume_plan_rel"] = plan_rel
    fp["revised_at"] = revised_halt(Path(record_dir))
    fp["stop_after"] = inherited_stop_after(root, record_dir)
    fp["engine_sha"] = engine_sha()
    fp["workflow_text_sha256"] = workflow_text if workflow_text is not None else workflow_text_sha256()
    fp["provider_prompt_sha256"] = provider_text if provider_text is not None else provider_prompt_sha256()
    fp["session_id"] = recorded_session_id(Path(root), Path(record_dir).name)
    if landed_state_sha is not MISSING:
        fp["landed_state_sha"] = landed_state_sha
    return fp


def resolve_fingerprint_plan(root: Union[str, Path], record_dir: Union[str, Path], sizing_rel: str) -> Optional[str]:
    """The plan both sides hash, resolved from the run's bound plan, else the sizing and the halt marker
    (never from the resume record): the sizing's `plan:` edge, else `s_plan_path` at arm S, else the marker's
    halt plan. Spawns nothing; a sizing that will not load falls through to the marker's plan."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
    from coordinator_core.ops.dispatch_emit import sizing_fire
    from coordinator_core.ops.dispatch_emit.plan_bind_contract import bound_plan

    bound = bound_plan(Path(root), Path(record_dir).name)
    if bound:
        return bound.plan_path
    try:
        sizing = sizing_fire.load_sizing(Path(root), sizing_rel)
    except (OSError, ValueError, sizing_fire.SizingFireRefused):
        sizing = {}
    edge = sizing.get("plan")
    if isinstance(edge, str) and edge.strip():
        return edge
    try:
        if sizing_fire.resolve_arm(sizing) == sizing_fire.ARM_S:
            return sizing_fire.s_plan_path(sizing_rel)
    except sizing_fire.SizingFireRefused:
        pass
    marker = halted_run._read(Path(record_dir))
    plan = marker.get(HALT_PLAN_FIELD) if marker else None
    return plan if isinstance(plan, str) and plan else None


def claim_recompose(record_dir: Union[str, Path], now: float, ttl_s: float) -> bool:
    """True when the caller may spawn the recompose: it writes `resume.building`, which a spawn
    younger than `ttl_s` leaves standing so a refire does not stack a second one. The builder
    removes it when it ends."""
    stamp = Path(record_dir) / BUILDING_FILE
    fresh = json.dumps({"at": now, "deadline_at": now + RECLAIM_DEADLINE_S, "owner": None})
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with stamp.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(fresh)
        return True
    except FileExistsError:
        pass
    except OSError:
        return True
    parsed = _read_claim(stamp)
    if parsed is not None and not _builder_gone(parsed) and now - parsed[0] < ttl_s and now < parsed[3]:
        return False
    try:
        stamp.write_text(fresh, encoding="utf-8", newline="\n")
    except OSError:
        pass
    return True


def _read_claim(stamp: Path) -> Optional[tuple]:
    """`(claimed_at, builder_pid, builder_birth, deadline_at, owner)` of a `resume.building` claim. The pid and birth
    are None for a claim no builder has stamped yet or a legacy bare-timestamp claim; a claim with no `deadline_at`
    reads `claimed_at + RECOMPOSE_TTL_S`; `owner` is the builder's engine-children key or None. None when the file is
    unreadable or unparseable."""
    try:
        text = stamp.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        at = float(text)
        return at, None, None, at + RECOMPOSE_TTL_S, None
    except ValueError:
        pass
    try:
        data = json.loads(text)
        pid, birth, deadline, owner = data.get("pid"), data.get("birth"), data.get("deadline_at"), data.get("owner")
        at = float(data["at"])
        return (
            at,
            (int(pid) if pid is not None else None),
            (float(birth) if birth is not None else None),
            (float(deadline) if deadline is not None else at + RECOMPOSE_TTL_S),
            (owner if isinstance(owner, str) and owner else None),
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


# psutil create_time can differ by sub-second rounding between reads of the same live process.
_BIRTH_TOLERANCE_S = 2.0


def _process_birth(pid: int) -> Optional[float]:
    """Create time of live process `pid`; None when it is gone (or unreadable as gone)."""
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - NoSuchProcess, AccessDenied or no psutil all read as "not provably the builder"
        return None


def _process_provably_gone(pid: int) -> bool:
    """True only when psutil reports `pid` does not exist; an unreadable process or no psutil is assumed alive."""
    try:
        import psutil

        try:
            psutil.Process(pid)
        except psutil.NoSuchProcess:
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _builder_gone(parsed: tuple) -> bool:
    """True when the claim names a builder pid and that process is dead or now has a different birth time."""
    pid, birth = parsed[1], parsed[2]
    if pid is None:
        return False
    live = _process_birth(pid)
    if live is None:
        return _process_provably_gone(pid)
    return birth is not None and abs(live - birth) > _BIRTH_TOLERANCE_S


def stamp_recompose_builder(record_dir: Union[str, Path], pid: int) -> None:
    """Record the recomposing process's `pid` and birth time in the standing `resume.building` claim; never raises."""
    stamp = Path(record_dir) / BUILDING_FILE
    parsed = _read_claim(stamp)
    birth = _process_birth(pid)
    if parsed is None or birth is None:
        return
    owner = f"{pid}:{birth:.3f}"
    record = {"at": parsed[0], "pid": pid, "birth": birth, "deadline_at": parsed[3], "owner": owner}
    try:
        stamp.write_text(json.dumps(record), encoding="utf-8", newline="\n")
    except OSError:
        pass


def recompose_claim_builder_gone(record_dir: Union[str, Path]) -> bool:
    """True when the claim in `record_dir` names a builder pid that is dead or reused. False for a claim with no
    stamped builder (judged by age) or no claim."""
    parsed = _read_claim(Path(record_dir) / BUILDING_FILE)
    return parsed is not None and _builder_gone(parsed)


def recompose_in_flight(record_dir: Union[str, Path], now: float) -> bool:
    """True while a recompose claim younger than `RECOMPOSE_TTL_S` stands in `record_dir` and its stamped builder, when
    it has one, is still the live process that stamped it (a claim whose stamp is not yet parseable counts:
    `claim_recompose` is mid-write). Reads one file; spawns nothing."""
    stamp = Path(record_dir) / BUILDING_FILE
    if not stamp.exists():
        return False
    parsed = _read_claim(stamp)
    if parsed is None:
        return True
    return not _builder_gone(parsed) and now - parsed[0] < RECOMPOSE_TTL_S and now < parsed[3]


def _owner_state(parsed: tuple) -> str:
    """`gone` (stamped pid dead), `mismatch` (pid live with another birth), `alive` (stamped pid and birth match) or
    `unstamped` (no builder pid recorded). Unreadable processes read as alive."""
    pid, birth = parsed[1], parsed[2]
    if pid is None:
        return "unstamped"
    live = _process_birth(pid)
    if live is None:
        return "gone" if _process_provably_gone(pid) else "alive"
    if birth is not None and abs(live - birth) > _BIRTH_TOLERANCE_S:
        return "mismatch"
    return "alive"


def reclaim_recompose(record_dir: Union[str, Path], now: float) -> Optional[dict]:
    """Clear a stale `resume.building` claim in `record_dir`, reap its owner's recorded children, and append one receipt
    line to `resume.reclaim-receipts.jsonl`; return the receipt, or None when the claim is absent, still live, or a
    successor replaced it mid-reclaim.

    Stale means: the run is landed or closed (any owner); the stamped owner pid is gone (`owner_gone`) or live with another
    birth (`owner_mismatch`); or the claim is past its `deadline_at` (`expired`, the owner still alive when its pid and
    birth match: it is never signalled, only its recorded children are reaped). `outcome` is `respooled` while the run is
    still halted (the caller re-claims and spawns), else `reported`. Never raises."""
    try:
        return _reclaim_recompose(Path(record_dir), now)
    except Exception:  # noqa: BLE001 - a reclaim failure leaves the claim standing for the next caller
        return None


def _reclaim_recompose(record_dir: Path, now: float) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import halted_run

    stamp = record_dir / BUILDING_FILE
    try:
        mtime = stamp.stat().st_mtime
    except OSError:
        return None
    parsed = _read_claim(stamp)
    if parsed is None:
        parsed = (mtime, None, None, mtime + RECLAIM_DEADLINE_S, None)
    marker = halted_run._read(record_dir) or {}
    status = marker.get("status")
    state = _owner_state(parsed)
    if status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
        reason = "run_landed" if status == halted_run.STATUS_LANDED else "run_closed"
    elif state == "gone":
        reason = "owner_gone"
    elif state == "mismatch":
        reason = "owner_mismatch"
    elif now >= parsed[3]:
        reason = "expired"
    else:
        return None
    reaped: list = []
    skipped: list = []
    owner = parsed[4]
    if owner:
        from coordinator_core.ops import engine_children

        outcome = engine_children.reap_owner(owner)
        reaped, skipped = outcome.get("reaped", []), outcome.get("skipped", [])
    again = _read_claim(stamp)
    if again is None and stamp.exists():
        again = (mtime, None, None, 0.0, None)
    if again is None or again[0] != parsed[0]:
        return None
    try:
        stamp.unlink()
    except OSError:
        return None
    receipt = {
        "at": now,
        "run_id": record_dir.name,
        "reason": reason,
        "owner": owner,
        "owner_pid": parsed[1],
        "owner_birth": parsed[2],
        "owner_alive": state in ("alive", "unstamped") and parsed[1] is not None,
        "claimed_at": parsed[0],
        "deadline_at": parsed[3],
        "reaped": reaped,
        "skipped": skipped,
        "outcome": "respooled" if status == halted_run.STATUS_HALTED else "reported",
    }
    try:
        with open(record_dir / RECLAIM_RECEIPTS_FILE, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(receipt) + "\n")
    except OSError:
        pass
    return receipt


def claim_stamp(record_dir: Union[str, Path]) -> Optional[float]:
    """Claim time of the `resume.building` claim in `record_dir`; None when absent or unparseable."""
    parsed = _read_claim(Path(record_dir) / BUILDING_FILE)
    return None if parsed is None else parsed[0]


def release_recompose_if(record_dir: Union[str, Path], claimed_at: float) -> bool:
    """Remove the claim only while it still carries `claimed_at`, so a concurrent refire that already
    replaced a stale claim keeps its fresh one. True when this call removed it."""
    if claim_stamp(record_dir) != claimed_at:
        return False
    release_recompose(record_dir)
    return True


def release_recompose(record_dir: Union[str, Path]) -> None:
    try:
        (Path(record_dir) / BUILDING_FILE).unlink()
    except OSError:
        pass


def build_record(
    *,
    composed_script_rel: Optional[str],
    hoisted_fragments,
    gate_verdict,
    landed_state_sha: Optional[str],
    fingerprint: dict,
    resume_plan_rel: Optional[str] = None,
    retry_not_before: Optional[float] = None,
    stop_after: Optional[str] = None,
) -> dict:
    """A record dict in the on-disk shape; `retry_not_before` is set only on a refused build and
    `stop_after` only when the composed script carries the inherited park."""
    return {
        "stop_after": stop_after,
        "retry_not_before": retry_not_before,
        "schema": SCHEMA,
        "resume_plan_rel": resume_plan_rel,
        "composed_script_rel": composed_script_rel,
        "hoisted_fragments": hoisted_fragments,
        "gate_verdict": gate_verdict,
        "landed_state_sha": landed_state_sha,
        "fingerprint": dict(fingerprint),
    }


def _run_ended(record_dir: Path) -> bool:
    """True when the run's marker is `landed` or `closed`: it has nothing to resume, so no record writer touches its dir."""
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = halted_run._read(record_dir)
    return bool(marker) and marker.get("status") in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED)


def _stamp_launch_identity(target: Path, record: dict) -> None:
    """Pin `launch_engine_identity` on `record`: copied verbatim from the record already on disk, else the
    running engine's identity (the first write of the run). `terminal_engine_sha` is added only when the
    running engine's sha differs from the pinned launch sha, and never otherwise."""
    pinned = None
    try:
        prior = json.loads(target.read_bytes().decode("utf-8"))
        candidate = prior.get(LAUNCH_IDENTITY_FIELD) if isinstance(prior, dict) else None
        pinned = candidate if isinstance(candidate, dict) else None
    except (OSError, ValueError):
        pass
    running = _running_identity()
    record[LAUNCH_IDENTITY_FIELD] = pinned if pinned is not None else dict(running)
    record.pop(TERMINAL_SHA_FIELD, None)
    if record[LAUNCH_IDENTITY_FIELD].get("sha") != running["sha"]:
        record[TERMINAL_SHA_FIELD] = running["sha"]


def write(record_dir: Union[str, Path], record: dict) -> Path:
    """Atomically write `resume.json` into `record_dir` (created if absent); return its path. A run whose
    marker is `landed` or `closed` has nothing to resume: the write is dropped and the path returned.
    The record carries `launch_engine_identity` (pinned by the run's first write, never overwritten)."""
    record_dir = Path(record_dir)
    target = record_dir / RESUME_FILE
    if _run_ended(record_dir):
        return target
    record_dir.mkdir(parents=True, exist_ok=True)
    record = dict(record)
    _stamp_launch_identity(target, record)
    atomic_write_bytes(target, (json.dumps(record) + "\n").encode("utf-8"))
    return target


def _refire_line(
    script_path: Union[str, Path], kind: str, composed_by: Optional[str], now: float, tool_use_id: Optional[str],
) -> dict:
    line = {
        "script_path": Path(script_path).as_posix(),
        "script_sha256": _sha256_file(Path(script_path)),
        "kind": kind,
        "composed_by_engine_sha": composed_by,
        "engine_sha": engine_sha(),
        "launched_at": now,
    }
    if tool_use_id:
        line["tool_use_id"] = tool_use_id
    return line


def stage_refire_record(
    record_dir: Union[str, Path], script_path: Union[str, Path], kind: str, composed_by: Optional[str], now: float,
    tool_use_id: Optional[str] = None,
) -> None:
    """Park the launch line of a refire in `refire-pending.json` (one slot, newest launch wins) instead of
    `refire-launches.jsonl`: the log gains a line only when `promote_pending_refire` binds it to a fire. A launch
    that never binds leaves this file as its receipt. Dropped for a `landed` or `closed` run. Raises OSError on a
    failed write."""
    record_dir = Path(record_dir)
    if _run_ended(record_dir):
        return
    record_dir.mkdir(parents=True, exist_ok=True)
    line = _refire_line(script_path, kind, composed_by, now, tool_use_id)
    atomic_write_bytes(record_dir / REFIRE_PENDING_FILE, (json.dumps(line) + "\n").encode("utf-8"))


def _read_pending(record_dir: Union[str, Path]) -> Optional[dict]:
    try:
        entry = json.loads((Path(record_dir) / REFIRE_PENDING_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def promote_pending_refire(record_dir: Union[str, Path], fire_id: str) -> bool:
    """Append the parked refire line to `refire-launches.jsonl` stamped with `fire_id`, then remove the parked
    file. True when a line was appended; False when nothing is parked, the parked launch was refused, or the run
    ended. Never raises."""
    record_dir = Path(record_dir)
    pending = _read_pending(record_dir)
    if pending is None or not fire_id:
        return False
    try:
        if pending.get("refused") is True or _run_ended(record_dir):
            return False
        with open(record_dir / REFIRE_LOG_FILE, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({**pending, "fire_id": fire_id}) + "\n")
        (record_dir / REFIRE_PENDING_FILE).unlink(missing_ok=True)
    except OSError:
        return False
    return True


def write_refire_record(
    record_dir: Union[str, Path], script_path: Union[str, Path], kind: str, composed_by: Optional[str], now: float,
    tool_use_id: Optional[str] = None,
) -> None:
    """Append one line to `refire-launches.jsonl` in `record_dir`: the script a refire launched, its
    sha256 (None when unreadable), `kind` ("stored" or "launcher"), `composed_by` (the engine sha that
    composed it, None when unknown), the running `engine_sha` and `now`, and `tool_use_id` when given
    (what `mark_refire_refused` matches on). Dropped for a `landed` or `closed` run. Raises OSError on a failed write."""
    record_dir = Path(record_dir)
    if _run_ended(record_dir):
        return
    record_dir.mkdir(parents=True, exist_ok=True)
    line = _refire_line(script_path, kind, composed_by, now, tool_use_id)
    with open(record_dir / REFIRE_LOG_FILE, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(line) + "\n")


def mark_refire_refused(record_dir: Union[str, Path], tool_use_id: Optional[str] = None) -> bool:
    """Stamp `refused: true` on the newest `refire-launches.jsonl` line carrying `tool_use_id` (the newest line
    when None); True when a line was rewritten, False when the log is missing, unreadable or has no such line or it
    is already refused. A parked unbound launch (`refire-pending.json`) is stamped in preference to the log when it
    matches. Idempotent; never raises OSError."""
    pending = _read_pending(record_dir)
    if pending is not None and (tool_use_id is None or pending.get("tool_use_id") == tool_use_id):
        if pending.get("refused") is True:
            return False
        try:
            atomic_write_bytes(
                Path(record_dir) / REFIRE_PENDING_FILE, (json.dumps({**pending, "refused": True}) + "\n").encode("utf-8"),
            )
        except OSError:
            return False
        return True
    path = Path(record_dir) / REFIRE_LOG_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    for i in range(len(lines) - 1, -1, -1):
        try:
            entry = json.loads(lines[i])
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if tool_use_id is not None and entry.get("tool_use_id") != tool_use_id:
            continue
        if entry.get("refused") is True:
            return False
        lines[i] = json.dumps({**entry, "refused": True})
        try:
            atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"))
        except OSError:
            return False
        return True
    return False


_REFIRE_TAIL_BYTES = 65536


def latest_launcher(record_dir: Union[str, Path]) -> Optional[dict]:
    """The newest launch of a refire as `{script_path, launched_at, kind}`: the parked, not-yet-bound launch when
    one exists (`refire-pending.json`, always newer than the log), else the newest line of `refire-launches.jsonl`;
    None when neither is readable. Reads only the log's last 64 KiB; spawns nothing."""
    pending = _read_pending(record_dir)
    if pending is not None:
        script_path, launched_at, kind = pending.get("script_path"), pending.get("launched_at"), pending.get("kind")
        if (
            isinstance(script_path, str) and isinstance(kind, str)
            and not isinstance(launched_at, bool) and isinstance(launched_at, (int, float))
        ):
            return {"script_path": script_path, "launched_at": launched_at, "kind": kind}
    return _latest_logged_launcher(record_dir)


def _latest_logged_launcher(record_dir: Union[str, Path]) -> Optional[dict]:
    """`latest_launcher` over the log only."""
    try:
        with open(Path(record_dir) / REFIRE_LOG_FILE, "rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - _REFIRE_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    lines = [ln for ln in tail.splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        entry = json.loads(lines[-1].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(entry, dict):
        return None
    script_path, launched_at, kind = entry.get("script_path"), entry.get("launched_at"), entry.get("kind")
    if not isinstance(script_path, str) or not isinstance(kind, str) or isinstance(launched_at, bool) or not isinstance(launched_at, (int, float)):
        return None
    return {"script_path": script_path, "launched_at": launched_at, "kind": kind}


def read(record_dir: Union[str, Path], deadline_ms: float) -> Union[dict, _Sentinel]:
    """The record, `MISSING` (absent, corrupt or wrong schema), or `STALLED` (read past deadline)."""
    raw = bounded_read(Path(record_dir) / RESUME_FILE, deadline_ms)
    if raw is MISSING or raw is STALLED:
        return raw
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return MISSING
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or not isinstance(record.get("fingerprint"), dict):
        return MISSING
    return record


def matches(record: dict, fingerprint: dict) -> bool:
    """True when the record's fingerprint equals `fingerprint` on plan sha, sizing sha, halt HEAD and
    `revised_at` (a revise after the record was built leaves it stale), and also on
    `resume_plan_rel`, `landed_state_sha`, `stop_after`, `engine_sha`, `workflow_text_sha256`, `provider_prompt_sha256` and
    `session_id` when `fingerprint` carries them (a record with no stored one of these is stale). A None
    halt HEAD never matches (nothing pins the record to a halt), and the record's own plan and
    landed-state fields must agree with its stored fingerprint."""
    stored = record.get("fingerprint") or {}
    if stored.get("halt_head") is None or fingerprint.get("halt_head") is None:
        return False
    keys = ["plan_sha256", "sizing_sha256", "halt_head", "revised_at"]
    keys += [
        k
        for k in ("resume_plan_rel", "landed_state_sha", "stop_after", "engine_sha", "workflow_text_sha256", "provider_prompt_sha256", "premise_sidecar_sha256", "session_id")
        if k in fingerprint
    ]
    if not all(stored.get(k) == fingerprint.get(k) for k in keys):
        return False
    if "resume_plan_rel" in stored and stored["resume_plan_rel"] != record.get("resume_plan_rel"):
        return False
    if "landed_state_sha" in stored and stored["landed_state_sha"] != record.get("landed_state_sha"):
        return False
    return True


def in_backoff(record: dict, now: float) -> bool:
    """True while a refused build's `retry_not_before` (epoch seconds) is still ahead of `now`: the
    caller serves the stored refusal and spawns no recompose."""
    until = record.get("retry_not_before")
    return isinstance(until, (int, float)) and not isinstance(until, bool) and now < until


JSON_READ_DEADLINE_MS = 250.0
JSON_READ_MAX_BYTES = 4 * 1024 * 1024


def bounded_json_object(
    path: Union[str, Path], deadline_ms: float = JSON_READ_DEADLINE_MS, max_bytes: int = JSON_READ_MAX_BYTES
) -> Optional[dict]:
    """The JSON object in `path`; None when absent, unreadable, oversize, stalled, malformed or not an object."""
    got = bounded_json_state(path, deadline_ms, max_bytes)
    return got if isinstance(got, dict) else None


MALFORMED = _Sentinel("MALFORMED")


def bounded_json_state(
    path: Union[str, Path],
    deadline_ms: float = JSON_READ_DEADLINE_MS,
    max_bytes: int = JSON_READ_MAX_BYTES,
    await_inflight: bool = False,
) -> Union[dict, _Sentinel]:
    """The JSON object in `path`, or why not: `MISSING` (absent or unreadable), `STALLED` (read past
    `deadline_ms`), `MALFORMED` (oversize, not UTF-8 JSON, or not an object). `await_inflight` as in
    `bounded_read`."""
    raw = bounded_read(path, deadline_ms, max_bytes, await_inflight)
    if raw is MISSING or raw is STALLED:
        return raw
    if not isinstance(raw, bytes):
        return MALFORMED
    try:
        got = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return MALFORMED
    return got if isinstance(got, dict) else MALFORMED


HANDOUT_DIR = ".coordinator-local/start-handouts"
# trap: a shorter window re-offers a start still on its way; over state/warp (2026-12-23) hand-out to first stamp took 2-62 s at the median and 398-713 s at the 90th percentile.
HANDOUT_WINDOW_S = 900.0


def handout_path(rd: Path) -> Path:
    """Where the last hand-out of the run's start call is recorded: outside its record dir, where a start writes nothing."""
    rd = Path(rd)
    return rd.parents[2] / HANDOUT_DIR / f"{rd.name}.json"


def open_handout(rd: Path) -> Optional[dict]:
    """`{at, session}` of a hand-out made within the last `HANDOUT_WINDOW_S`, else None; anything unreadable, or dated
    in the future, is no hand-out."""
    try:
        data = json.loads(handout_path(rd).read_text(encoding="utf-8"))
        at, session = float(data["at"]), str(data.get("session") or "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return {"at": at, "session": session} if 0 <= time.time() - at < HANDOUT_WINDOW_S else None


def handout_utc(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def hand_out(reply: dict, rd: Path, session: str) -> dict:
    """`reply`, which carries the run's start call, with this hand-out recorded for `session`. An earlier open one is
    named in `earlier_handout` and the note. The start goes out whether or not the record can be written."""
    earlier = open_handout(rd)
    if earlier is not None:
        at, who = handout_utc(earlier["at"]), earlier["session"] or "an unnamed session"
        reply["earlier_handout"] = {"at": at, "session": earlier["session"], "age_s": round(time.time() - earlier["at"])}
        note = f"this run was already handed out at {at} to {who}; if that start is alive, don't launch a second"
        reply["note"] = "; ".join(filter(None, (reply.get("note"), note)))
    path = handout_path(rd)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps({"at": time.time(), "session": session}).encode("utf-8"))
    except OSError:
        pass
    return reply


def drop_handout(rd: Path) -> None:
    try:
        handout_path(rd).unlink()
    except OSError:
        pass
