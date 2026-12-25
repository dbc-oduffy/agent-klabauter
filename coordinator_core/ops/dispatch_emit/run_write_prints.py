"""Per-path post-write blob prints of a run: the bytes a run's chunk left in the tree when it returned.

Stored as `write_prints.json` (`{forward-slash path: blob sha | None}`) in the run record dir. A
later print of a path replaces the earlier one. Zero spawn; never raises on a bad record.

Beside it, `print_log.jsonl` is the append-only ledger of every distinct print: one
`{path, sha, at, window_start}` line each, where `window_start` (epoch seconds, or null) is the
earliest instant the write can have happened. Order between two runs' prints of one block is read
from it, never from `write_prints.json`.

Agent bindings live in each run's `agent_runs.json`, which is the truth. A per-checkout append-only binding
log under the engine record dir is the hint that finds an agent's runs without reading every run record dir.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence, Tuple

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import kept_work

PRINTS_FILE = "write_prints.json"
PRINT_LOG_FILE = "print_log.jsonl"
AGENT_RUNS_FILE = "agent_runs.json"
RESUMED_FILE = "resumed_live.json"
BOUND_SCAN_LIMIT = 200
BINDING_LOG = "bindings.jsonl"
BINDING_COMPLETE = "complete"
BINDING_DIRTY_PREFIX = "dirty-"
BINDING_LOCK = "bindings.lock"
BINDING_LOG_TAIL_BYTES = 4 * 1024 * 1024
BINDING_LOCK_WAIT_S = 0.05
_BINDING_LINE_HEAD = b'{"agent": '
#: invariant: a write is logged within WINDOW_SLACK_S of happening, so a peer print older than `window_start` came first.
WINDOW_SLACK_S = 1.0
TAIL_POLL_S = 0.2
_LOG_MEMO = "run-print-log"


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _prints_path(root: Path, run_id: str) -> Path:
    """`write_prints.json` beside the run's manifest (record dir). Raises ValueError on an unsafe run_id."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(Path(root), run_id) / PRINTS_FILE


def read(root: Path, run_id: str) -> Optional[dict[str, Optional[str]]]:
    """`{path: blob sha | None}` recorded for `run_id`, or None when absent or unreadable (unknown)."""
    try:
        data = json.loads(call_io_scope.record_text(_prints_path(root, run_id)))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {_norm(p): sha for p, sha in data.items() if isinstance(p, str) and (sha is None or isinstance(sha, str))}


def _print_and_store(root: Path, rel: str) -> Optional[str]:
    """Blob sha of `root/rel`, with the bytes written to the object store so a reader can resolve the
    print; a store that cannot take the write leaves the print unreadable (readers hold)."""
    try:
        data = (root / rel).read_bytes()
    except OSError:
        return None
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir

        return git_objects.write_object(resolve_git_common_dir(root), b"blob", data)
    except Exception:  # noqa: BLE001 -- sha still recorded; unreadable object holds the hunks
        return kept_work.blob_sha(data)


def _repo_relative(root: Path, path: str) -> Optional[str]:
    """`path` as a forward-slash path under `root`; None when blank or outside the tree."""
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_absolute():
        return _norm(path)
    try:
        return candidate.resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _unique_edit(root: Path, rel: str, tool_input: object) -> Optional[tuple[str, str, str]]:
    """`(old, new, text)` when `tool_input` is a single-replace `Edit` whose `new_string` occurs exactly
    once in the file now; else None. Only such an edit is checkable."""
    if not isinstance(tool_input, dict):
        return None
    old, new = tool_input.get("old_string"), tool_input.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str) or not new or tool_input.get("replace_all"):
        return None
    try:
        text = (root / rel).read_bytes().decode("utf-8")
    except (OSError, ValueError):
        return None
    return (old, new, text) if text.count(new) == 1 else None


def _peer_edit_since_last_print(root: Path, run_id: str, rel: str, tool_input: object) -> bool:
    """True when an `Edit` of `rel` provably started from bytes other than the run's last print of it,
    i.e. a peer edited the file between two run writes. Only a unique, single-replace edit is
    checkable; anything else is not a proof."""
    prior = (read(root, run_id) or {}).get(rel)
    if prior is None:
        return False
    edit = _unique_edit(root, rel, tool_input)
    if edit is None:
        return False
    old, new, text = edit
    return kept_work.blob_sha(text.replace(new, old, 1).encode("utf-8")) != prior


def _read_agents(root: Path, run_id: str) -> frozenset:
    """`_bound_agents` that raises OSError or ValueError instead of answering empty."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    data = json.loads((record_dir(root, run_id) / AGENT_RUNS_FILE).read_text(encoding="utf-8"))
    return frozenset(a for a in data if isinstance(a, str)) if isinstance(data, dict) else frozenset()


def _bound_agents(root: Path, run_id: str) -> frozenset:
    """Agent ids bound to `run_id` in its record dir's `agent_runs.json`; empty when absent or unreadable."""
    try:
        return _read_agents(root, run_id)
    except (OSError, ValueError):
        return frozenset()


def _binding_dir(root: Path) -> Optional[Path]:
    """This checkout's binding-log folder under the engine record dir; None without a git dir. Creates nothing."""
    import hashlib

    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    base = engine_record_dir(Path(root))
    if base is None:
        return None
    checkout = os.path.normcase(str(Path(root).resolve()))
    return base / f"bindings-{hashlib.sha256(checkout.encode('utf-8')).hexdigest()[:16]}"


def _binding_line(run_id: str, agent_id: str) -> bytes:
    return (json.dumps({"agent": agent_id, "run": run_id}, sort_keys=True) + "\n").encode("utf-8")


def _parse_binding(line: bytes) -> Optional[str]:
    """The run id of one whole log line, else None for a torn or malformed one."""
    try:
        run_id = json.loads(line)["run"]
    except (ValueError, KeyError, TypeError):
        return None
    return run_id if isinstance(run_id, str) else None


def _framed(line: bytes) -> bool:
    """Cheap shape check of a log line: a torn line that the next append ran into fails it."""
    return line.startswith(_BINDING_LINE_HEAD) and line.endswith(b"}") and line.count(b"{") == 1


def _append_bindings(folder: Path, pairs: list, *, repair: bool = False) -> bool:
    """Append one line per `(run_id, agent_id)` under the log lock; False when the lock is not taken. `repair`
    first rewrites a log holding torn lines without them. Raises OSError when the write fails."""
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / BINDING_LOCK
    if not _take_lock(lock, BINDING_LOCK_WAIT_S):
        return False
    try:
        log = folder / BINDING_LOG
        data = b"".join(_binding_line(run_id, agent_id) for run_id, agent_id in pairs)
        if repair and log.exists():
            old = log.read_bytes()
            lines = old.split(b"\n")
            good = [line for line in lines[:-1] if _framed(line) and _parse_binding(line) is not None]
            if lines[-1] or len(good) != len(lines) - 1:
                tmp = folder / f"{BINDING_LOG}.{os.getpid()}.{threading.get_ident()}.tmp"
                tmp.write_bytes(b"".join(line + b"\n" for line in good) + data)
                os.replace(tmp, log)
                return True
        with open(log, "ab") as handle:
            handle.write(data)
        return True
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _mark_dirty(folder: Path) -> None:
    """Leave a uniquely named marker so no reader trusts a log missing a binding; if that fails, withdraw
    the complete marker. Never raises."""
    try:
        import uuid

        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{BINDING_DIRTY_PREFIX}{uuid.uuid4().hex}").touch()
    except OSError:
        try:
            (folder / BINDING_COMPLETE).unlink()
        except OSError:
            pass


def _logged_runs(root: Path, agent_id: str) -> Optional[list]:
    """The newest `BOUND_SCAN_LIMIT` runs the binding log names for `agent_id`, unconfirmed; None when the
    log cannot be trusted (absent, incomplete, dirty, torn or unreadable). Never raises."""
    try:
        folder = _binding_dir(root)
        if folder is None or not (folder / BINDING_COMPLETE).is_file():
            return None
        if any(name.startswith(BINDING_DIRTY_PREFIX) for name in os.listdir(folder)):
            return None
        with open(folder / BINDING_LOG, "rb") as handle:
            start = max(0, handle.seek(0, os.SEEK_END) - BINDING_LOG_TAIL_BYTES)
            handle.seek(max(0, start - 1))
            lines = handle.read().split(b"\n")[:-1]  # trap: an unterminated last line is still being written
        if start:
            lines = lines[1:]
        needle = _BINDING_LINE_HEAD + json.dumps(agent_id).encode("utf-8") + b", "
        runs: dict = {}
        for line in reversed(lines):
            if not _framed(line):
                return None
            if len(runs) < BOUND_SCAN_LIMIT and line.startswith(needle):
                run_id = _parse_binding(line)
                if run_id is None:
                    return None
                runs.setdefault(run_id)
        return list(runs)
    except Exception:  # noqa: BLE001 -- an unusable log means the full scan
        return None


def _scan_bindings(root: Path) -> Tuple[list, bool]:
    """`([(run_id, agent ids)], clean)` for the `BOUND_SCAN_LIMIT` runs with the newest `agent_runs.json`, newest
    first. It stats every run record dir. `clean` is False when a file could not be read for a passing reason."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    stamped, found, clean = [], [], True
    try:
        children = list(record_dir(root, "x").parent.iterdir())
    except FileNotFoundError:
        children = []
    for child in children:
        try:
            stamped.append(((child / AGENT_RUNS_FILE).stat().st_mtime, child.name))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            clean = False
    stamped.sort(key=lambda pair: pair[0], reverse=True)
    for _, name in stamped[:BOUND_SCAN_LIMIT]:
        if not safe_id(name):
            continue
        try:
            found.append((name, _read_agents(root, name)))
        except (FileNotFoundError, ValueError):
            continue
        except OSError:
            clean = False
    return found, clean


def rebuild_binding_log(root: Path) -> list:
    """Scan the run record dirs, then write what the scan found into this checkout's binding log and mark it
    complete, so later `candidate_runs` calls do not scan. Returns the scan, `[(run_id, agent ids)]` newest
    first. A log write that fails leaves the log unmarked and never raises; a failing scan does raise."""
    try:
        folder = _binding_dir(root)
        # invariant: listed before the scan, so a marker left during it survives this build.
        markers = [] if folder is None or not folder.is_dir() else [
            folder / name for name in os.listdir(folder) if name.startswith(BINDING_DIRTY_PREFIX)
        ]
    except Exception:  # noqa: BLE001 -- the settings-home resolver can raise RuntimeError
        folder, markers = None, []
    found, clean = _scan_bindings(Path(root))
    if folder is None:
        return found
    try:
        pairs = [(run_id, agent_id) for run_id, agents in reversed(found) for agent_id in sorted(agents)]
        if clean and _append_bindings(folder, pairs, repair=True):
            (folder / BINDING_COMPLETE).touch()
            for marker in markers:
                marker.unlink(missing_ok=True)
        else:
            (folder / BINDING_COMPLETE).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- the next lookup scans again
        try:
            (folder / BINDING_COMPLETE).unlink(missing_ok=True)
        except OSError:
            pass
    return found


def _bind(root: Path, run_id: str, agent_id: str) -> None:
    """Add `agent_id` to the run's `agent_runs.json`; atomic replace. A new binding is appended to the binding
    log first, and a failed append leaves a dirty marker once the file is written."""
    from coordinator_core.locked_write import replace_with_retry
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    target = record_dir(root, run_id) / AGENT_RUNS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.with_name(f"{AGENT_RUNS_FILE}.lock")
    held = _take_lock(lock)
    try:
        merged = {a: True for a in _bound_agents(root, run_id)}
        folder, logged = None, True
        if agent_id not in merged:
            # invariant: the line lands before the replace, so no binding exists without one.
            try:
                folder = _binding_dir(root)
                logged = folder is None or _append_bindings(folder, [(run_id, agent_id)])
            except Exception:  # noqa: BLE001 -- the log never stops the bind
                logged = False
        merged[agent_id] = True
        tmp = target.with_name(f"{AGENT_RUNS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8", newline="\n")
        if not replace_with_retry(str(tmp), str(target)):
            tmp.unlink(missing_ok=True)
            raise PermissionError(f"binding not written, {target} stayed open")
        if not logged and folder is not None:
            _mark_dirty(folder)
    finally:
        if held:
            try:
                lock.unlink()
            except OSError:
                pass


def _take_lock(lock: Path, wait: float = 1.0) -> bool:
    """Create `lock` exclusively, spinning up to ~`wait` seconds; a lock older than 2s is a dead holder's and is
    broken. False when not taken."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 2.0:
                    lock.unlink()
                    continue
            except OSError:
                continue
        except PermissionError:
            pass  # invariant: Windows refuses the create while a released lock is still being deleted.
        except OSError:
            return False
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)


def _footprint_holds(root: Path, run_id: str, rel: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.live_run_writes import manifest_footprint

    try:
        manifest = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and rel in {_norm(p) for p in manifest_footprint(manifest)}


_RUN_STAMP_RE = re.compile(r"\d{8}T\d{6}")


def _in_flight_row_holds(root: Path, run_id: str, rel: str) -> bool:
    """True when a manifest row of `run_id` that has not returned (its id is absent from `returns.json`) names `rel`
    in its `writes`: the run still has a leg dispatched to write it."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        directory = record_dir(root, run_id)
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    try:
        returned = json.loads((directory / "returns.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        returned = {}
    done = set(returned) if isinstance(returned, dict) else set()
    rows = manifest.get("rows") if isinstance(manifest, dict) else None
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("id") in done:
            continue
        if any(isinstance(w, str) and _norm(w) == rel for w in row.get("writes") or ()):
            return True
    return False


def bind_leg(root: Path, run_id: str, agent_id: str) -> bool:
    """Bind `agent_id` to `run_id` in its `agent_runs.json` when the run's leg is dispatched, so the leg's first write
    resolves through the bound tier instead of a footprint tie. False for an unsafe run id or blank agent; never raises."""
    try:
        from coordinator_core.ops._path_guard import safe_id

        if not (agent_id and isinstance(run_id, str) and safe_id(run_id)):
            return False
        _bind(Path(root), run_id, agent_id)
        return True
    except Exception:  # noqa: BLE001 -- the first write then resolves from the other evidence
        return False


def _run_holds(root: Path, run_id: str, rel: str) -> bool:
    """True when `run_id`'s own-edits journal or write prints already hold `rel`."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if rel in (read(root, run_id) or {}):
        return True
    return bool(own_edit_journal.entries(record_dir(root, run_id)).get(rel))


def _resumed_marker(root: Path, run_id: str) -> dict:
    """The run's `resumed_live.json` marker, `{}` when absent or unreadable."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        data = json.loads((record_dir(root, run_id) / RESUMED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def register_resumed(root: Path, run_id: str, session_id: str = "") -> bool:
    """Mark `run_id` as resumed-live for the recorder: stamp `resumed_live.json` (resume time and the resuming
    session) in its record dir, which supersedes the halt marker for run lookup, and report whether the run's token
    record is live. The agents a resume dispatches are unknown here; `attribute` binds each at its first write that
    evidence ties to the run. The marker makes `session_id` an owner of the run. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        target = record_dir(Path(root), run_id) / RESUMED_FILE
        prior = _resumed_marker(Path(root), run_id)
        sessions = sorted({*(s for s in prior.get("sessions", []) if isinstance(s, str)), *([session_id] if session_id else [])})
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{RESUMED_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"resumed_at": time.time(), "sessions": sessions}, sort_keys=True), encoding="utf-8", newline="\n")
        os.replace(tmp, target)
        return run_token.live_record(Path(root), run_id) is not None
    except Exception:  # noqa: BLE001 -- the recorder then logs misses rather than journal
        return False


def _session_owns(root: Path, record: dict, session_id: str) -> bool:
    """True when `session_id` minted the live `record`, is an owner its run-stage names, or resumed the run."""
    # trap: a refire re-mints under the prior session; the session driving it is named only in run-stage.
    if record.get("session_id") == session_id:
        return True
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    if session_id in _owners(read_run_stage(root, record["run_id"]) or {}):
        return True
    return session_id in _resumed_marker(root, record["run_id"]).get("sessions", [])


def candidate_runs(root: Path, session_id: str, agent_id: str, run_link: Optional[str] = None) -> list:
    """`[(run_id, why)]` for the runs a write by `agent_id` may belong to: the linked run, every live run the
    session owns, and the newest runs whose `agent_runs.json` binds the agent. `why` is `not live` for a run
    with no live token record and `ambiguous` for a live one. Empty when the agent is of no known run. Never raises.

    The bound runs come from this checkout's binding log, each confirmed against the run's own file. The first
    call in a checkout with no trustworthy log pays one scan of every run record dir (`rebuild_binding_log`)."""
    found: dict = {}
    try:
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import run_token

        records = list(run_token.live_records(Path(root)))
        live = {r["run_id"] for r in records}
        for record in sorted(records, key=lambda r: r["run_id"]):
            if _session_owns(Path(root), record, session_id):
                found[record["run_id"]] = "ambiguous"
        if isinstance(run_link, str) and safe_id(run_link):
            found.setdefault(run_link, "ambiguous" if run_link in live else "not live")
        logged = _logged_runs(Path(root), agent_id)
        if logged is None:
            bound = [run_id for run_id, agents in rebuild_binding_log(Path(root)) if agent_id in agents]
        else:
            bound = [r for r in logged if safe_id(r) and agent_id in _bound_agents(Path(root), r)]
        for run_id in bound:
            found.setdefault(run_id, "ambiguous" if run_id in live else "not live")
    except Exception:  # noqa: BLE001 -- partial candidates still name a miss
        pass
    if agent_id == SESSION_AGENT:
        found = {run_id: why for run_id, why in found.items() if not _sealed(Path(root), run_id)}
    return sorted(found.items())


def _linked_live_run(root: Path, run_link: object) -> Optional[str]:
    """`run_link` when it names a run whose run token is live, else None."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import run_token

    if not (isinstance(run_link, str) and safe_id(run_link)):
        return None
    return run_link if any(r["run_id"] == run_link for r in run_token.live_records(Path(root))) else None


def _record_dir_owner(runs: list, rel: str) -> Optional[str]:
    """The run of `runs` whose own record directory (`state/warp/<run id>/`) holds `rel`, else None. A path
    inside one run's record dir is that run's, whatever other runs its session has live."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    hits = [r for r in runs if rel.startswith(f"{RECORD_DIR_ROOT}/{r}/")]
    return hits[0] if len(hits) == 1 else None


_PROMPT_READ_BYTES = 524288
_PROMPT_FILE_LIMIT = 12
_NAMED_RUN_RE = re.compile(r"(?:warp|ask)-[0-9A-Za-z-]*?\d{8}T\d{6}-[0-9a-f]{6}")


def _session_workflows_dir(root: Path, session_id: str) -> Path:
    """Where the Claude harness keeps one transcript folder per workflow of `session_id`."""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / session_id / "subagents" / "workflows"


def _owned_by(root: Path, run_id: str, session_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    return session_id in _owners(read_run_stage(root, run_id) or {})


def _is_relayed_request(line: str) -> bool:
    """True when the transcript line is the harness's relayed-user-request message."""
    try:
        content = json.loads(line)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(content, str):
        return False
    head = content.split("\n", 1)[0]
    return head.startswith("[Workflow harness") and "user request]" in head


def _prompt_runs(root: Path, transcript: str, session_id: str, runs: Sequence[str]) -> list:
    """The runs of `session_id` named by the prompt that opens `transcript`. A relayed user request ahead of
    it is not the prompt: a run id it names counts for nothing."""
    with open(transcript, "rb") as handle:
        prompt = handle.readline(_PROMPT_READ_BYTES).decode("utf-8", "replace")
        if _is_relayed_request(prompt):
            prompt = handle.readline(_PROMPT_READ_BYTES).decode("utf-8", "replace")
    named = [r for r in runs if r in prompt]
    return named + [r for r in set(_NAMED_RUN_RE.findall(prompt)) - set(runs) if _owned_by(root, r, session_id)]


def _submission(root: Path, run_id: str) -> frozenset:
    """Every run of the multi-ask submission `run_id` belongs to (its record's `parent.json`), else empty."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rows = json.loads((record_dir(root, run_id) / "parent.json").read_text(encoding="utf-8"))["runs"]
        return frozenset(row["run_id"] for row in rows)
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()


def workflow_owner(root: Path, session_id: str, agent_id: str, runs: Sequence[str] = ()) -> Optional[Tuple[str, Path]]:
    """`(run, transcript)` of the workflow agent `agent_id`, else None: the one run named by the prompt of the
    first agent, oldest first, in that workflow's transcript folder to name any run of this session (`runs`
    are known to be). A prompt naming two of them settles nothing. Where that run has siblings from one
    submission, the sibling the agent's own prompt names wins."""
    from coordinator_core.ops._path_guard import safe_id

    if not (safe_id(session_id) and safe_id(agent_id)):
        return None
    name = f"agent-{agent_id}.jsonl"
    try:
        folders = [e.path for e in os.scandir(_session_workflows_dir(root, session_id))]
        folder = next((f for f in folders if os.path.exists(os.path.join(f, name))), None)
        if folder is None:
            return None
        files = [e for e in os.scandir(folder) if e.name.startswith("agent-") and e.name.endswith(".jsonl")]
        files.sort(key=lambda e: (getattr(e.stat(), "st_birthtime", e.stat().st_ctime), e.name))
        prompts = (_prompt_runs(root, e.path, session_id, runs) for e in files[:_PROMPT_FILE_LIMIT])
        first = next((named for named in prompts if named), [])
        if len(first) != 1:
            return None
        # trap: one launcher workflow hosts every run of a multi-ask submission, so the folder's first prompt
        # names the first sibling whichever run dispatched this agent.
        siblings = _submission(root, first[0])
        if len(siblings) > 1:
            own = siblings.intersection(_prompt_runs(root, os.path.join(folder, name), session_id, runs))
            if len(own) == 1:
                return next(iter(own)), Path(folder) / name
            if own or any(siblings.intersection(named) - set(first) for named in prompts):
                return None
        return first[0], Path(folder) / name
    except OSError:
        return None


#: the agent id of an edit made in the session itself; it needs no evidence.
SESSION_AGENT = "em"


def _agent_prompt(root: Path, session_id: str, agent_id: str) -> Optional[str]:
    """The task prompt of `agent_id`'s own transcript (Agent-tool or workflow agent), else None when unreadable."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

    if not (safe_id(session_id) and safe_id(agent_id)):
        return None
    name = f"agent-{agent_id}.jsonl"
    workflows = _session_workflows_dir(root, session_id)
    try:
        path = workflows.parent / name
        if not path.is_file():
            path = next((Path(e.path) / name for e in os.scandir(workflows) if os.path.isfile(os.path.join(e.path, name))), None)
        if path is None:
            return None
        with open(path, "rb") as handle:
            for _ in range(chan.MAX_PROMPT_RECORDS):
                more, content = chan._read_record_content(handle)
                if not more:
                    return None
                if content is not None and not content.startswith(chan.RELAY_HEADER):
                    return content
    except (OSError, ValueError):
        return None
    return None


def _owns_run(root: Path, run_id: str, session_id: str) -> bool:
    """True when `session_id` owns `run_id`, live or not."""
    from coordinator_core.ops.dispatch_emit import run_token

    record = next((r for r in run_token.live_records(root) if r["run_id"] == run_id), None)
    if record is not None:
        return _session_owns(root, record, session_id)
    return _owned_by(root, run_id, session_id) or session_id in _resumed_marker(root, run_id).get("sessions", [])


def _is_terminal(root: Path, run_id: str) -> bool:
    """True when the run's `halted.json` says it ended (landed, superseded or closed)."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
        return marker is not None and halted_run.payload_is_terminal(marker)
    except (OSError, ValueError):
        return False


def _sealed(root: Path, run_id: str) -> bool:
    """True when the session's own edits must leave no trace in `run_id`'s record dir: the run ended or is held.
    Its token stays fresh for a day after either, so a live token does not settle this."""
    from coordinator_core.ops.dispatch_emit import run_hold

    return _is_terminal(root, run_id) or run_hold.blocks_launch(root, run_id)


def _bound_to(root: Path, agent_id: str, runs: Sequence[str]) -> list:
    """Runs whose `agent_runs.json` binds `agent_id`: the live `runs` and the binding log's."""
    logged = _logged_runs(root, agent_id)
    if logged is None:
        logged = [run_id for run_id, agents in rebuild_binding_log(root) if agent_id in agents]
    from coordinator_core.ops._path_guard import safe_id

    return sorted(r for r in {*runs, *logged} if safe_id(r) and agent_id in _bound_agents(root, r))


def _decide(root: Path, session_id: str, agent_id: str, run_id: str, *, bind: bool = True) -> Tuple[Optional[str], list]:
    """The verdict for a run that evidence names: it, or one miss to it when it is terminal."""
    if _is_terminal(root, run_id):
        return None, [(run_id, "terminal")]
    if bind:
        _bind(root, run_id, agent_id)
    return run_id, []


def _path_tiers(root: Path, runs: list, rel: str) -> Optional[str]:
    """The run of `runs` the path alone picks, else None. Choosing among runs only; never evidence."""
    inside = _record_dir_owner(runs, rel)
    if inside is not None:
        return inside
    dispatched_now = [r for r in runs if _in_flight_row_holds(root, r, rel)]
    if len(dispatched_now) > 1:
        from coordinator_core.ops.dispatch_emit.run_hunk_claims import own_lineage

        # A run's earlier attempt keeps its un-returned rows: the newest attempt of one lineage is the writer.
        newest = max(dispatched_now, key=lambda r: ((_RUN_STAMP_RE.findall(r) or [""])[-1], r))
        if set(dispatched_now) - {newest} <= own_lineage(root, newest, dict.fromkeys(dispatched_now, True)):
            dispatched_now = [newest]
    if len(dispatched_now) == 1:
        return dispatched_now[0]
    holders = [r for r in runs if _run_holds(root, r, rel)]
    if len(holders) == 1:
        return holders[0]
    owners = [r for r in runs if _footprint_holds(root, r, rel)]
    if len(owners) == 1:
        return owners[0]
    if not owners:
        return runs[0] if len(runs) == 1 else None
    resumed = [r for r in owners if _resumed_marker(root, r)]
    if len(resumed) == 1:
        return resumed[0]
    dispatched = [r for r in owners if _in_flight_row_holds(root, r, rel)]
    return dispatched[0] if len(dispatched) == 1 else None


def attribute(
    root: Path, session_id: str, agent_id: str, rel: str, run_link: Optional[str] = None
) -> Tuple[Optional[str], list]:
    """`(run, misses)` for a write of `rel` by `agent_id`; `misses` is `[(run_id, why)]` and empty when `run` is
    set or the agent belongs to no run.

    Evidence decides, in order: a live `run_link`; the run binding the agent; the one run the agent's own spawn
    prompt names; the run its workflow folder names. A named run the session owns need not be live, but a
    terminal one takes only a miss. A binding that contradicts the workflow is a miss to both. A readable
    agent with no evidence gets nothing; an unreadable one a miss. The session itself (`SESSION_AGENT`) is
    resolved by the path tiers over its live runs that are neither ended nor held (`_sealed`). Binds the agent to the run found. Zero spawn; never raises.
    """
    root = Path(root)
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        linked = _linked_live_run(root, run_link)
        if linked is not None and not (agent_id == SESSION_AGENT and _sealed(root, linked)):
            _bind(root, linked, agent_id)
            return linked, []
        runs = sorted({r["run_id"] for r in run_token.live_records(root) if _session_owns(root, r, session_id)})
        if agent_id == SESSION_AGENT:
            runs = [r for r in runs if not _sealed(root, r)]
        rel = _norm(rel)
        bound = [r for r in _bound_to(root, agent_id, runs) if _owns_run(root, r, session_id)]
        if agent_id == SESSION_AGENT:
            found = bound[0] if len(bound) == 1 and bound[0] in runs else (_path_tiers(root, runs, rel) if runs else None)
            if found is None:
                return None, candidate_runs(root, session_id, agent_id, run_link)
            _bind(root, found, agent_id)
            return found, []
        owned = workflow_owner(root, session_id, agent_id, runs)
        launched = owned[0] if owned and _owns_run(root, owned[0], session_id) else None
        live_bound = [r for r in bound if not _is_terminal(root, r)]
        bound = live_bound or bound
        prompt = _agent_prompt(root, session_id, agent_id)
        named = set()
        if prompt:
            named = {r for r in runs if r in prompt}
            named |= {r for r in _NAMED_RUN_RE.findall(prompt) if _owns_run(root, r, session_id)}
        if len(bound) == 1:
            # invariant: the folder's owner does not overrule an own prompt that names the bound run.
            if launched not in (None, bound[0]) and named != {bound[0]}:
                return None, sorted((r, "contradicted") for r in {bound[0], launched})
            return _decide(root, session_id, agent_id, bound[0], bind=False)
        if bound:
            tied = _path_tiers(root, bound, rel)
            if tied is None or launched not in (None, tied):
                return None, [(r, "ambiguous") for r in bound]
            return _decide(root, session_id, agent_id, tied, bind=False)
        if len(named) == 1:
            return _decide(root, session_id, agent_id, next(iter(named)))
        if launched is not None:
            return _decide(root, session_id, agent_id, launched)
        if isinstance(run_link, str) and _owns_run(root, run_link, session_id):
            return _decide(root, session_id, agent_id, run_link)
        if prompt is None:
            return None, candidate_runs(root, session_id, agent_id, run_link)
        if isinstance(run_link, str):
            return None, [m for m in candidate_runs(root, session_id, agent_id, run_link) if m[0] == run_link]
        return None, []
    except Exception:  # noqa: BLE001 -- unresolved: the checkpoint withholds
        return None, []


def resolve_run(
    root: Path, session_id: str, agent_id: str, rel: str, run_link: Optional[str] = None
) -> Optional[str]:
    """The run that owns a write of `rel` by `agent_id`, else None; see `attribute`."""
    return attribute(root, session_id, agent_id, rel, run_link)[0]


def _ignored_untracked(root: Path, rel: str) -> bool:
    """True when git ignores `rel` and the index does not track it: a per-machine file no mirror can hold.
    The matcher runs first so the common write pays no index parse; any failure keeps the print."""
    try:
        from coordinator_core.git.ignore_match import IgnoreMatcher

        key = _norm(rel)
        if IgnoreMatcher(root).ignored(key, False) is not True:
            return False
        from coordinator_core.git.git_state import read_index_paths

        return key not in read_index_paths(root)
    except Exception:  # noqa: BLE001 -- keep the print
        return False


def record_write(
    root: Path, session_id: str, agent_id: str, path: str, tool_input: object = None,
    run_link: Optional[str] = None,
) -> Optional[str]:
    """Print `path` for the live run that owns the subagent's write at the moment its executor wrote it.

    Only a subagent write counts (`agent_id` set): the EM's own hand edits are not the run's bytes.
    Records nothing when `resolve_run` finds no unique run (`run_link` as there), or the path is outside `root`.
    An `Edit` (`tool_input`) that started from bytes other than the run's last print drops the print,
    so the checkpoint withholds the path rather than absorbing the peer's edit.
    Returns the run id recorded for, else None. Zero spawn; never raises.
    """
    if not (session_id and agent_id):
        return None
    try:
        rel = _repo_relative(Path(root), path)
        if rel is None or _ignored_untracked(Path(root), rel):
            return None
        run_id = resolve_run(Path(root), session_id, agent_id, rel, run_link)
        if run_id is None:
            return None
        if _peer_edit_since_last_print(Path(root), run_id, rel, tool_input):
            drop(Path(root), run_id, rel)
            return run_id
        own_time = time.time() - WINDOW_SLACK_S if _unique_edit(Path(root), rel, tool_input) else None
        record(Path(root), run_id, [rel], window_start=own_time)
        return run_id
    except Exception:  # noqa: BLE001 -- no print: the checkpoint withholds the file
        return None


def drop(root: Path, run_id: str, rel: str) -> None:
    """Remove the run's print of `rel`, so a checkpoint withholds and names it. Its logged prints stay
    in `print_log.jsonl`, read back marked `dropped`."""
    key = _norm(rel)
    _append_log_lines(root, run_id, [{"path": key, "at": time.time(), "drop": True}])
    merged = read(root, run_id) or {}
    if merged.pop(key, 0) == 0:
        return
    target = _prints_path(root, run_id)
    tmp = target.with_name(f"{PRINTS_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, target)


def record(root: Path, run_id: str, paths: Iterable[str], *, window_start: Optional[float] = None) -> None:
    """Merge the current blob print of each of `paths` (None when absent) into the run's prints,
    latest write wins; atomic replace. An unreadable existing record is replaced, not extended.
    Each distinct print is also appended to the ledger with `window_start` (epoch seconds, None when
    the write's earliest instant is unknown); a ledger failure never fails the print."""
    target = _prints_path(root, run_id)
    merged = read(root, run_id) or {}
    shas: dict[str, Optional[str]] = {}
    for rel in paths:
        key = _norm(rel)
        merged[key] = shas[key] = _print_and_store(Path(root), key)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{PRINTS_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, target)
    log_prints(root, run_id, shas, window_start=window_start)


def _log_path(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(Path(root), run_id) / PRINT_LOG_FILE


_STAT_CACHE: dict[tuple, tuple[tuple[int, int], object]] = {}
_STAT_CACHE_MAX = 512
_STAT_SETTLE_NS = 2_000_000_000


def stat_cached(path: Path, parse: Callable[[bytes], object]) -> Optional[object]:
    """`parse(raw bytes)` of `path`, reused across calls while its (mtime_ns, size) is unchanged; None when
    unreadable. invariant: a file modified within `_STAT_SETTLE_NS` is never cached, so a same-size rewrite
    inside one mtime tick cannot serve stale bytes. invariant: an entry belongs to the parser that made it, and `parse`
    depends on the bytes alone. Callers never mutate the result."""
    key = (str(path), getattr(parse, "__code__", parse))
    try:
        st = os.stat(path)
    except OSError:
        _STAT_CACHE.pop(key, None)
        return None
    sig = (st.st_mtime_ns, st.st_size)
    hit = _STAT_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    try:
        value = parse(path.read_bytes())
    except OSError:
        return None
    if time.time_ns() - st.st_mtime_ns > _STAT_SETTLE_NS:
        if len(_STAT_CACHE) >= _STAT_CACHE_MAX:
            _STAT_CACHE.clear()
        _STAT_CACHE[key] = (sig, value)
    return value


def _read_log(root: Path, run_id: str) -> list[dict]:
    """Ledger entries in file order; a torn or malformed line is skipped, and a `drop` marker flags
    every earlier entry of its path `dropped`. [] when absent or unreadable."""
    try:
        path = _log_path(root, run_id)
    except ValueError:
        return []
    parsed = stat_cached(path, _parse_log)
    return parsed if parsed is not None else []


def _parse_log(raw: bytes) -> list[dict]:
    entries: list[dict] = []
    # trap: the last segment has no newline until its writer finishes; it is never a complete line.
    for line in raw.split(b"\n")[:-1]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        if item.get("drop") is True:
            for earlier in entries:
                if earlier["path"] == item["path"]:
                    earlier["dropped"] = True
        elif isinstance(item.get("sha"), str):
            at, start = item.get("at"), item.get("window_start")
            entries.append(
                {
                    "path": item["path"],
                    "sha": item["sha"],
                    "at": at if isinstance(at, (int, float)) else None,
                    "window_start": start if isinstance(start, (int, float)) else None,
                    "dropped": False,
                }
            )
    return entries


def print_log(root: Path, run_id: str) -> list[dict]:
    """The run's ledger as `[{path, sha, at, window_start, dropped}]` in append order; [] when absent,
    unreadable or the run id is unsafe. Computed once per `call_io_scope`; callers never mutate it."""
    from coordinator_core.git import call_io_scope

    try:
        return call_io_scope.memo(_LOG_MEMO, f"{root}\0{run_id}", lambda: _read_log(Path(root), run_id))
    except Exception:  # noqa: BLE001 -- no ledger evidence
        return []


def _append_log_lines(root: Path, run_id: str, items: list[dict]) -> None:
    """Append each of `items` as one whole line; never raises."""
    if not items:
        return
    try:
        from coordinator_core.atomic_append import append_line
        from coordinator_core.git import call_io_scope

        sink = _log_path(Path(root), run_id)
        sink.parent.mkdir(parents=True, exist_ok=True)
        for item in items:
            append_line(sink, (json.dumps(item, sort_keys=True) + "\n").encode("utf-8"))
        call_io_scope.invalidate(_LOG_MEMO)
    except Exception:  # noqa: BLE001 -- the ledger is evidence only; the print stands without it
        pass


def log_prints(
    root: Path, run_id: str, shas: dict[str, Optional[str]], *, window_start: Optional[float] = None
) -> None:
    """Append `{path, sha, at, window_start}` to the ledger for each `shas` entry whose sha the path
    does not already hold undropped; an absent file (None) logs nothing. Never raises."""
    try:
        held = {(e["path"], e["sha"]) for e in _read_log(Path(root), run_id) if not e["dropped"]}
        now = time.time()
        _append_log_lines(
            root,
            run_id,
            [
                {"path": key, "sha": sha, "at": now, "window_start": window_start}
                for key, sha in shas.items()
                if sha is not None and (key, sha) not in held
            ],
        )
    except Exception:  # noqa: BLE001 -- the ledger is evidence only
        pass
    _index_prints(root, run_id, shas)


def _index_prints(root: Path, run_id: str, shas: dict[str, Optional[str]]) -> None:
    """Append a `written` own-delta entry for each print in `shas` that has a blob. Advisory: a failed append
    leaves the print and the ledger standing. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import own_delta_index
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        entries = [
            own_delta_index.Entry(path=_norm(key), kind="written", blob=sha, source="run_write_prints.log_prints")
            for key, sha in shas.items()
            if sha is not None and _norm(key)
        ]
        if entries:
            own_delta_index.append(record_dir(Path(root), run_id), entries)
    except Exception:  # noqa: BLE001 -- the index is advisory; the reader falls back
        pass


def _completed_changes(raw: str) -> list[tuple[str, str]]:
    """`(path, kind)` of the completed `file_change` item on one codex event line; [] for any other line."""
    try:
        item = json.loads(raw).get("item")
    except (ValueError, AttributeError):
        return []
    if not isinstance(item, dict) or item.get("type") != "file_change" or item.get("status") != "completed":
        return []
    changes = (c for c in item.get("changes") or () if isinstance(c, dict))
    return [(c["path"], str(c.get("kind") or "")) for c in changes if isinstance(c.get("path"), str) and c["path"]]


def codex_written_paths(stdout_path: Path) -> list[str]:
    """Paths of every completed `file_change` item in a codex `--json` event stream, in first-seen
    order, as written (absolute or relative). Trap: a codex worker writes through apply_patch, which
    no PostToolUse hook sees, so `record_write` never prints it; the stream is the only record."""
    seen: dict[str, None] = {}
    try:
        lines = Path(stdout_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        for path, _kind in _completed_changes(raw):
            seen.setdefault(path)
    return list(seen)


def codex_deleted_paths(stdout_path: Path) -> list[str]:
    """Paths whose last completed `file_change` in a codex event stream is a deletion."""
    last: dict[str, bool] = {}
    try:
        lines = Path(stdout_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        for path, kind in _completed_changes(raw):
            last[path] = kind == "delete"
    return [path for path, gone in last.items() if gone]


def record_codex_writes(
    root: Path, run_id: str, stdout_path: Path, *, window_start: Optional[float] = None
) -> list[str]:
    """Print each path a codex row's `file_change` events wrote, for `run_id`, so the checkpoint reads
    them as the run's own bytes; `window_start` is the leg's start when the stream was not tailed.
    What a tailer did not journal is journaled here by the same rule (``codex_steps.settle_leg``).
    Returns the repo-relative paths printed. Zero spawn; never raises."""
    try:
        rels = [r for r in (_repo_relative(Path(root), p) for p in codex_written_paths(stdout_path)) if r]
        if rels:
            from coordinator_core.ops.dispatch_emit import codex_steps

            gone = (_repo_relative(Path(root), p) for p in codex_deleted_paths(stdout_path))
            codex_steps.settle_leg(Path(root), run_id, [_norm(r) for r in rels], {_norm(r) for r in gone if r})
            record(Path(root), run_id, rels, window_start=window_start)
        return rels
    except Exception:  # noqa: BLE001 -- no print: the checkpoint withholds the file
        return []


class CodexWriteTailer:
    """Daemon thread logging each completed `file_change` of a growing codex `stdout.jsonl` to the
    ledger as it arrives, with `window_start` the time it was seen less `WINDOW_SLACK_S`, and journaling what it
    changed (``codex_steps``).

    Reads only new bytes, whole lines, every `TAIL_POLL_S`; `stop()` drains once more, then joins.
    Never writes `write_prints.json`. Any failure ends the thread and
    changes nothing else; zero spawn.
    """

    def __init__(self, root: Path, run_id: str, stdout_path: Path, *, poll_s: float = TAIL_POLL_S, clock=time.time) -> None:
        self.root, self.run_id, self.path = Path(root), run_id, Path(stdout_path)
        self._poll_s, self._clock = poll_s, clock
        self._offset, self._pending = 0, b""
        self._stop = threading.Event()
        self.error: Optional[BaseException] = None
        from coordinator_core.ops.dispatch_emit import codex_steps

        self._steps = codex_steps.StepJournal(self.root, run_id, self.path.parent.name)
        self._thread = threading.Thread(target=self._run, daemon=True, name="codex-write-print-tailer")

    def start(self) -> "CodexWriteTailer":
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        """End the tail after one final read of the stream, and join; never raises."""
        self._stop.set()
        try:
            self._thread.join(timeout=timeout)
        except RuntimeError:
            pass

    def _run(self) -> None:
        try:
            while True:
                stopping = self._stop.is_set()
                self._drain()
                if stopping:
                    self._steps.close()
                    return
                self._stop.wait(self._poll_s)
        except Exception as exc:  # noqa: BLE001 -- the end-of-leg print is the fallback
            self.error = exc

    def _drain(self) -> None:
        data = b""
        try:
            if self.path.stat().st_size < self._offset:
                self._offset, self._pending = 0, b""
            with self.path.open("rb") as stream:
                stream.seek(self._offset)
                data = stream.read()
        except OSError:
            pass
        self._offset += len(data)
        *whole, self._pending = (self._pending + data).split(b"\n")
        seen = self._clock()
        for raw in whole:
            line = raw.decode("utf-8", errors="replace")
            self._steps.note_command(line)
            for path, kind in _completed_changes(line):
                rel = _repo_relative(self.root, path)
                if rel:
                    # invariant: journaled first; the end of the leg skips a path whose last print is the file as it is.
                    self._steps.step(_norm(rel), kind)
                    log_prints(
                        self.root, self.run_id, {rel: _print_and_store(self.root, rel)},
                        window_start=seen - WINDOW_SLACK_S,
                    )
        self._steps.look()


def tail_codex_writes(root: Path, run_id: str, stdout_path: Path) -> Optional[CodexWriteTailer]:
    """Start a `CodexWriteTailer` on `stdout_path`; None when it cannot start. Never raises."""
    try:
        return CodexWriteTailer(root, run_id, stdout_path).start()
    except Exception:  # noqa: BLE001 -- the end-of-leg print is the fallback
        return None
