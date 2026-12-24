"""One isolated ceremony composition worker. No Claude-harness tools required."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.agent_pipe import bridge, notice_ledger
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.invoke_from_argv import _run_entrypoint

_retry_lock = threading.Lock()
_pending_scan = None
#: marker -> None (never attempted) or (failed attempts, next attempt not before, marker value) of a delivery still owed.
_pending_active = {}
_PENDING_RETRY_BASE_S = 60.0
_PENDING_RETRY_MAX_S = 900.0


def _write_json(path: Path, value: dict) -> None:
    atomic_write_bytes(path, json.dumps(value, indent=2).encode("utf-8"))


def _write_json_no_clobber(path: Path, value: dict) -> bool:
    """Publish `value` at `path` only if no file is there; False when a terminal record already exists."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.new")
    tmp.write_bytes(json.dumps(value, indent=2).encode("utf-8"))
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


def result_generation(raw: bytes) -> str:
    """Generation of a persisted result: the digest of its exact bytes."""
    return hashlib.sha256(raw).hexdigest()


def write_read_marker(run_dir: Path, run_id: str, raw: bytes) -> None:
    """Record that this exact result generation of `run_id` was read; atomic, never partial."""
    _write_json(run_dir / "read.marker", {"run_id": run_id, "generation": result_generation(raw)})


def _read_marker_matches(run_dir: Path, raw: bytes) -> bool:
    """True only for a complete read.marker bound to this run and this result generation."""
    try:
        marker = json.loads((run_dir / "read.marker").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(marker, dict) and marker.get("run_id") == run_dir.name
            and marker.get("generation") == result_generation(raw))


def _advance(request: dict) -> dict:
    from coordinator_core.ops.session_ceremonies import _run_dir

    prior = _run_dir(request["prior_run_id"])
    original = json.loads((prior / "request.json").read_text(encoding="utf-8"))
    for key in ("session_id", "repo_root", "ceremony"):
        if original[key] != request[key]:
            raise ValueError("prior phase belongs to a different caller, repository or ceremony")
    result = json.loads((prior / "result.json").read_text(encoding="utf-8"))
    envelope = result.get("decision_object") or {}
    original_directives = {row["id"]: row for row in envelope.get("directives", [])}
    # Recompute before any mutation: a persisted brief is evidence, not authority
    # to act on a target whose native directive changed since that brief.
    current = perform({**request, "phase": "brief"})
    if current.get("exit_code") != 0:
        return current
    envelope = current.get("decision_object") or {}
    directives = {row["id"]: row for row in envelope.get("directives", [])}
    points = {row["id"]: row for row in envelope.get("judgment_points", [])}
    from coordinator_core.contract import apply_base
    decisions, malformed = apply_base.normalize_decisions(request.get("decisions", {}))
    if malformed:
        raise ValueError(f"malformed judgment entries {malformed}")
    for key in decisions:
        if key not in points or apply_base.declared_disposition_for(points[key], decisions) is None:
            raise ValueError(f"unknown judgment or invalid disposition for {key}")
    outcomes = []
    landed = set()
    for key in request.get("directive_ids", []):
        if key not in directives:
            raise ValueError(f"unknown native directive {key}")
        directive = directives[key]
        old = original_directives.get(key)
        if old is None or any(old.get(field) != directive.get(field) for field in ("cli", "args", "depends_on")):
            raise ValueError(f"native directive changed since prior phase: {key}")
        open_, blocked = apply_base.directive_gate_open(directive, points, decisions)
        if not open_:
            raise ValueError(f"unresolved judgments gate {key}: {blocked}")
        if directive.get("already_satisfied") or directive.get("discharged_by"):
            continue
        dependencies = directive.get("depends_on") or []
        if isinstance(dependencies, str):
            dependencies = [dependencies]
        if any(dep not in points and dep not in landed and not directives.get(dep, {}).get("already_satisfied") for dep in dependencies):
            raise ValueError(f"unmet directive dependency for {key}")
        cli, argv = directive.get("cli"), directive.get("args", [])
        if not isinstance(cli, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", cli):
            raise ValueError(f"{key} requires a host action, not a native CLI")
        outcome = _run_entrypoint(cli, argv, request["repo_root"])
        outcomes.append({"id": key, **outcome})
        if outcome.get("exit_code") != 0:
            return {"state": "phase-failed", "exit_code": outcome.get("exit_code"),
                    "ceremony_completed": False, "directive_outcomes": outcomes}
        landed.add(key)
    refreshed = perform({**request, "phase": "brief"})
    for directive in refreshed["pending_actions"]["directives"]:
        key = directive.get("id")
        old = directives.get(key, {})
        if key in landed and all(directive.get(field) == old.get(field) for field in ("cli", "args", "depends_on")):
            directive["discharged_by"] = "ceremony-phase:" + request.get("_phase_run_id", "this-phase")
    refreshed["directive_outcomes"] = outcomes
    refreshed["decisions"] = decisions
    refreshed["phase"] = "advance"
    unresolved = refreshed["pending_actions"]["judgment_points"]
    refreshed["pending_actions"]["judgment_points"] = [p for p in unresolved if p.get("id") not in decisions or p != points.get(p.get("id"))]
    refreshed["ceremony_completed"] = _completed(request, refreshed)
    return refreshed


def _completed(request: dict, result: dict) -> bool:
    if result.get("exit_code") != 0 or result.get("workflow_fires") or result.get("pending_workflows"):
        return False
    pending = result.get("pending_actions", {})
    if pending.get("judgment_points") or any(
        not d.get("already_satisfied") and not d.get("discharged_by") for d in pending.get("directives", [])
    ):
        return False
    name, phase = request["ceremony"], request["phase"]
    if name == "workstream_start":
        return phase == "advance"
    if name == "quick_wrap":
        gates = (result.get("decision_object") or {}).get("gates", {})
        entry, close = gates.get("entry_test", {}), gates.get("run_close", {})
        return bool(request.get("work_finished") and "computed_failures" in entry and not entry["computed_failures"]
                    and gates.get("commit_outcome", {}).get("status") in ("committed", "empty")
                    and close.get("verdict") in ("applicable", "not-applicable")
                    and not (set(close.get("outstanding", [])) - {
                        row["id"] for row in result.get("directive_outcomes", []) if row.get("exit_code") == 0
                    }))
    if name in ("pickup", "handoff"):
        readiness = (result.get("decision_object") or {}).get("pickup_readiness") or {}
        if name == "handoff" and _owed_fill(request, result):
            return False
        return phase == "apply" and readiness.get("verdict") != "conflict"
    if name in ("workday_start", "workday_complete") and phase == "finish":
        from coordinator_core.ceremony_common.run import ledger, spec
        native = ledger.run_dir(Path(request["repo_root"]), spec.load_spec(name).run_dir_name, request["run_id"])
        return (native / "finished.json").is_file() and not any(row.get("status") == "failed" for row in ledger.read(native))
    return False


def _pin_file(request: dict) -> Path | None:
    sid = request.get("session_id")
    if not sid or not re.fullmatch(r"[A-Za-z0-9_.-]+", sid) or sid in (".", ".."):
        return None
    return Path(request["repo_root"]) / ".coordinator-local" / "subagent-share" / sid / "handoff-pinned-artifact.json"


def _owed_fill(request: dict, result: dict) -> list:
    """Reasons the handoff scaffold this run minted or resolved is still unfilled; empty when filled."""
    lineage = ((result.get("decision_object") or {}).get("artifact") or {}).get("lineage") or {}
    out = lineage.get("output_path")
    if not out:
        return []
    from coordinator_core.baton_assemble.apply import _unfilled_scaffold_reasons

    return _unfilled_scaffold_reasons(Path(request["repo_root"]), out)


def native_invocation(request: dict) -> tuple[str, list[str]]:
    name, phase = request["ceremony"], request["phase"]
    if name in ("workday_start", "workday_complete"):
        argv = [name.replace("_", "-"), phase]
        if phase == "finish":
            argv += ["--run-id", request["run_id"]]
            if request.get("agent_results"):
                argv += ["--agent-results", request["agent_results"]]
        else:
            for key, value in request.get("flags", {}).items():
                if not isinstance(key, str) or not key.startswith("--"):
                    raise ValueError("ceremony flags must be native named flags")
                if value is True:
                    argv.append(key)
                elif value is not False and value is not None:
                    if not isinstance(value, str):
                        raise ValueError("ceremony flag values must be strings or booleans")
                    argv += [key, value]
        return "ceremony-run", argv
    if name == "workstream_start":
        return "orient-assemble", ["brief", "--cadence", "session"]
    if name == "quick_wrap":
        return "quick-wrap-assemble", ["brief"]
    argv = [phase]
    if name == "handoff":
        argv += ["handoff"]
    if request.get("artifact_path"):
        if request["artifact_path"].startswith("-"):
            raise ValueError("artifact_path must not be a flag")
        argv += [request["artifact_path"]]
    if request.get("decisions") is not None:
        argv += ["--decisions", json.dumps(request["decisions"])]
    if name == "handoff" and request.get("title"):
        argv += ["--title", request["title"]]
    if phase != "brief":
        argv += ["--session-id", request["session_id"]]
    return ("pickup-assemble" if name == "pickup" else "baton-assemble"), argv


def _decision_object(stdout: str):
    decoder = json.JSONDecoder()
    fallback = None
    for index, char in enumerate(stdout):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(stdout[index:])
        except ValueError:
            continue
        if isinstance(value, dict):
            if any(key in value for key in ("directives", "judgment_points", "gates")):
                return value
            if fallback is None:
                fallback = value
    return fallback


def _fire(script: str, request: dict):
    from coordinator_core.warm.entry_seam import reentrant_dispatch_async

    return asyncio.run(reentrant_dispatch_async("workflow.fire", {
        "script_path": script, "notify_to": request.get("notify_to") or request["session_id"],
    }, repo_root=Path(request["repo_root"])))


def _bound_decisions_template(session_template: str, points: list, artifact_path: str) -> tuple:
    """Return (path, stale): a decisions template keyed by the brief artifact and its judgment inventory.

    An identical re-brief resolves to the same file, answers intact; any other brief gets its own file.
    A session-level template whose judgment ids differ from this brief is reported as
    `decisions-template-stale` and is never read or rewritten."""
    from coordinator_core.baton_assemble import _write_decisions_template

    inventory = [[p["id"], [d.get("value") for d in p.get("dispositions") or [] if isinstance(d, dict)]]
                 for p in points if isinstance(p, dict) and p.get("id")]
    digest = hashlib.sha256(json.dumps([artifact_path, inventory], sort_keys=True).encode("utf-8")).hexdigest()[:12]
    legacy = Path(session_template)
    bound = legacy.with_name(f"{legacy.stem}-{digest}{legacy.suffix}")
    stale = None
    try:
        existing = json.loads(legacy.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and set(existing) != {row[0] for row in inventory}:
            stale = {"code": "decisions-template-stale", "stale_path": str(legacy), "fresh_path": str(bound)}
    except (OSError, ValueError):
        pass
    if not _write_decisions_template(bound, points):
        return None, stale
    return str(bound), stale


def _native_pending_workflows(stdout: str, exit_code: object) -> list:
    """Workflow scripts the native driver left awaiting finish, proven by its own state on disk.

    A script counts only when the run exited 0 and sits in a native run dir whose digest is a `ran`
    digest of that run and whose single-flight lock is `awaiting-finish` for the run named in the
    dir's lock-run-id file. Stdout text alone never establishes a pending workflow."""
    if exit_code != 0:
        return []
    from coordinator_core.ceremony_common.run import single_flight
    from coordinator_core.ceremony_common.run.driver import DIGEST_FILE, LOCK_RUN_FILE, SCRIPT_FILE

    pending = []
    for script in re.findall(r'^Workflow\(\{\s*scriptPath:\s*"([^"]+)"\s*\}\)\s*$', stdout, re.MULTILINE):
        path = Path(script)
        try:
            digest = json.loads((path.parent / DIGEST_FILE).read_text(encoding="utf-8"))
            lock_run = (path.parent / LOCK_RUN_FILE).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        holder = single_flight._read_holder(path.parent.parent / single_flight._LOCK_NAME)
        if (path.name == SCRIPT_FILE and path.is_file() and isinstance(digest, dict)
                and digest.get("state") == "ran" and digest.get("run_id") == path.parent.name
                and holder and holder["run_id"] == lock_run
                and holder["phase"] == single_flight.PHASE_AWAITING_FINISH):
            pending.append(script)
    return pending


def perform(request: dict) -> dict:
    if request["phase"] == "advance":
        return _advance(request)
    if request["ceremony"] == "handoff" and request["phase"] == "apply" and not request.get("artifact_path"):
        pin = _pin_file(request)
        try:
            pinned = json.loads(pin.read_text(encoding="utf-8")).get("artifact_path") if pin else None
        except (OSError, ValueError, AttributeError):
            pinned = None
        if pinned:
            request = {**request, "artifact_path": pinned}
    entrypoint, argv = native_invocation(request)
    output = _run_entrypoint(entrypoint, argv, request["repo_root"])
    stdout = output.get("stdout", "")
    if request["ceremony"] == "handoff" and request["phase"] == "brief" and output.get("stderr"):
        output = {**output, "stderr": "".join(
            line for line in output["stderr"].splitlines(keepends=True)
            if not line.startswith("baton-assemble: apply with:"))}
    result = {**output, "ceremony": request["ceremony"], "phase": request["phase"],
              "state": "phase-done" if output.get("exit_code") == 0 else "phase-failed",
              "ceremony_completed": False, "decision_object": _decision_object(stdout)}
    # Native code owns the run and final receipts. Driver exit alone never
    # establishes that the ceremony's decisions and closing gates passed.
    if request["ceremony"] == "handoff" and request["phase"] == "brief" and output.get("exit_code") == 0:
        from coordinator_core.baton_assemble import handoff_apply_advice

        resolved = (((result["decision_object"] or {}).get("artifact") or {}).get("path")
                    or request.get("artifact_path") or "")
        request = {**request, "artifact_path": resolved}
        result["artifact_path"] = resolved
        pin = _pin_file(request)
        if pin and resolved:
            try:
                pin.parent.mkdir(parents=True, exist_ok=True)
                _write_json(pin, {"artifact_path": resolved})
            except OSError:
                pass
        owed = _owed_fill(request, result)
        if owed:
            result["fill_owed"] = owed
        advice = handoff_apply_advice(
            result["decision_object"] or {}, request.get("artifact_path") or "", request.get("title"),
            root=Path(request["repo_root"]), session_id=request.get("session_id"),
        )
        template = None
        if advice and advice["decisions_template"]:
            template, stale = _bound_decisions_template(
                advice["decisions_template"], (result["decision_object"] or {}).get("judgment_points") or [],
                request.get("artifact_path") or "")
            if stale:
                result["decisions_template_stale"] = stale
        if advice:
            result["decisions_template"] = template
        apply_params = {"phase": "apply", "decisions": {}}
        if request.get("session_id"):
            apply_params["session_id"] = request["session_id"]
        for key in ("artifact_path", "title"):
            if request.get(key):
                apply_params[key] = request[key]
        result["follow_up"] = {
            "op": "ceremony.handoff", "params": apply_params, "decisions_from": template,
            "then": {"op": "ceremony.result", "params": {"run_id": "<run_id returned by the apply call>"}},
        }
    scripts = _native_pending_workflows(stdout, output.get("exit_code"))
    result["workflow_fires"] = []
    if scripts and request.get("fire", True):
        for script in scripts:
            fired = _fire(script, request)
            result["workflow_fires"].append(fired)
        result["state"] = "workflow-dispatched"
    elif scripts:
        result["pending_workflows"] = scripts
        result["state"] = "awaiting-workflow"
    decision = result["decision_object"] or {}
    result["pending_actions"] = {
        "judgment_points": decision.get("judgment_points", []),
        "directives": decision.get("directives", []),
        "next_move": decision.get("next_move"),
    }
    # These obligations are durable and visible even if the caller compacts.
    result["completion_requirement"] = (
        "Resolve the native receipt's judgments/directives and inspect its closing gates. "
        "A successful phase or workflow driver does not certify ceremony completion."
    )
    result["ceremony_completed"] = _completed(request, result)
    if request["ceremony"] == "handoff" and request["phase"] == "apply" and result["ceremony_completed"]:
        pin = _pin_file(request)
        if pin:
            pin.unlink(missing_ok=True)
    return result


def _run(run_dir: Path) -> dict:
    request = json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
    request["_phase_run_id"] = run_dir.name
    try:
        if request.get("admission_key"):
            # A pipe token has no wall deadline: a descheduled admitting parent
            # is not a failed parent. EOF proves the startup writer disappeared.
            if sys.stdin.buffer.readline() != b"admitted\n":
                raise RuntimeError("parent closed ceremony startup before admission")
        result = perform(request)
    except Exception as exc:
        result = {"state": "phase-failed", "exit_code": 1, "ceremony_completed": False,
                  "error": f"{type(exc).__name__}: {exc}"}
    result["run_id"] = run_dir.name
    target = request.get("notify_to")
    # Persist the result before sending a notice: a notice always names readable truth.
    path = run_dir / "result.json"
    _write_json(path, result)
    if target:
        pending = run_dir.parent / "pending-notifications"
        pending.mkdir(exist_ok=True)
        _write_json(pending / (run_dir.name + ".json"), {"run_dir": str(run_dir), "target": target})
        _notify(run_dir, target, pending / (run_dir.name + ".json"))
        result = json.loads(path.read_text(encoding="utf-8"))
    return result


def run(run_dir: Path) -> dict:
    request = json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
    try:
        return _run(run_dir)
    finally:
        if request.get("admission_key"):
            from coordinator_core.bash_guards._heavy_command_class import release_spawn
            release_spawn(request["admission_key"], os.getpid())


def _notify(run_dir: Path, target: str, marker: Path) -> None:
    import psutil

    claim = run_dir / "notify.lock"
    try:
        if claim.exists() and time.time() - claim.stat().st_mtime > 30:
            try:
                owner = json.loads(claim.read_text(encoding="ascii"))
                pid = owner.get("pid", 0) if isinstance(owner, dict) else int(owner)
                witness = owner.get("birth") if isinstance(owner, dict) else None
                try:
                    live = psutil.Process(pid)
                    abandoned = witness is not None and live.create_time() != witness
                except psutil.NoSuchProcess:
                    abandoned = True
                except psutil.AccessDenied:
                    abandoned = False
            except (OSError, ValueError, TypeError):
                abandoned = True
            if abandoned:
                claim.unlink(missing_ok=True)
        fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "birth": psutil.Process(os.getpid()).create_time()}))
        _notify_claimed(run_dir, target, marker)
    finally:
        claim.unlink(missing_ok=True)


def _notify_claimed(run_dir: Path, target: str, marker: Path) -> None:
    path = run_dir / "result.json"
    if not path.is_file():
        from coordinator_core.ops.session_ceremonies import result as read_result
        result = read_result({"run_id": run_dir.name})
        if result.get("state") in ("running", "indeterminate"):
            return
        _write_json_no_clobber(path, result)
    raw = path.read_bytes()
    result = json.loads(raw.decode("utf-8"))
    if result.get("notified_at") or _read_marker_matches(run_dir, raw):
        marker.unlink(missing_ok=True)
        return
    if _recipient_ended(target):
        return
    from coordinator_core.ops.session_ceremonies import ceremony_verdict, verdict_notice_text
    result["verdict"] = ceremony_verdict(result)[0]
    text = verdict_notice_text(run_dir.name, result)
    try:
        delivery = notice_ledger.deliver(run_dir.name, "ceremony.run", target, text)
        transport = run_dir / "notify-transport.json"
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        try:
            recorded = json.loads(transport.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            recorded = {}
        if delivery.status == notice_ledger.ALREADY_DELIVERED:
            result["notify_status"] = recorded.get(fingerprint, "unknown") if isinstance(recorded, dict) else "unknown"
            result["dedup"] = "already_routed"
        else:
            result["notify_status"] = delivery.status
            result.pop("dedup", None)
            result.pop("notify_transport_unrecorded", None)
            if delivery.status in ("queued", "delivered", "handed-off") and isinstance(recorded, dict):
                try:
                    atomic_write_bytes(transport, json.dumps({**recorded, fingerprint: delivery.status}).encode("utf-8"))
                except OSError:
                    result["notify_transport_unrecorded"] = True
        if delivery.status in ("refused", "unroutable"):
            result["notify_error"] = getattr(delivery, "reason", None) or delivery.status
        if delivery.status not in ("refused", "unroutable"):
            result["notified_at"] = datetime.now(timezone.utc).isoformat()
            result.pop("notify_error", None)
    except Exception as exc:
        result["notify_error"] = str(exc)
    _write_json(path, result)
    if result.get("notified_at"):
        marker.unlink(missing_ok=True)


def _recipient_ended(target):
    try:
        from coordinator_core.ops.workflow_fire.completion import recipient_ended
        return recipient_ended(target)
    except ImportError:
        return False


def _note_ended_terminal_reads(value) -> None:
    """Note the files `_ended_terminal_notice(value)` reads: the run's result and the recipient's rows."""
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.warm import idle_watch

    idle_watch.note_path(Path(value["run_dir"]) / "result.json")
    completion._note_recipient_rows(value.get("target"))


def _ended_terminal_notice(value) -> bool:
    _note_ended_terminal_reads(value)
    return _recipient_ended(value.get("target")) and (Path(value["run_dir"]) / "result.json").is_file()


#: Markers examined by the unfinished discovery scan: marker -> (stat signature, value of an ended-terminal marker).
_pending_seen: dict = {}


def _marker_signature(marker: Path) -> "tuple | None":
    try:
        st = os.stat(marker)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _renote_scanned_markers() -> None:
    """A finished scan's gate recording holds only its last batch: note every marker the scan examined,
    and an ended-terminal marker's result and recipient rows. A marker that changed since it was read runs the leg again."""
    from coordinator_core.warm import idle_watch

    for marker, (signature, ended_value) in _pending_seen.items():
        idle_watch.note_path(marker)
        if _marker_signature(marker) != signature:
            idle_watch.note_unknown()
        if ended_value is not None:
            _note_ended_terminal_reads(ended_value)
    _pending_seen.clear()


def retry_pending_notifications() -> bool:
    """Discover eight and rotate one active delivery per tick, retaining I/O failures. Run through the idle
    watch: unchanged markers, results and recipient rows with nothing active, or every owed delivery waiting out its
    backoff after a failed attempt, skip the tick."""
    from coordinator_core.ops.session_ceremonies import _runs
    from coordinator_core.warm import idle_watch

    return idle_watch.GATE.run(("ceremony-notices", str(_runs())), _retry_pending_notifications, time.time())


def _note_backed_off_markers() -> None:
    """Note what each owed delivery waiting out its backoff depends on: the marker, the run's result and the recipient's
    rows, and the earliest moment a retry is due; a settled pass then reads nothing until one changes."""
    from coordinator_core.warm import idle_watch

    for marker, held in _pending_active.items():
        idle_watch.note_path(marker)
        if held is None:
            idle_watch.note_unknown()
            continue
        idle_watch.note_due(held[1])
        if held[2] is not None:
            _note_ended_terminal_reads(held[2])


def _retry_pending_notifications() -> bool:
    global _pending_scan
    from coordinator_core.ops.session_ceremonies import _runs
    from coordinator_core.warm import idle_watch
    pending = _runs() / "pending-notifications"
    idle_watch.note_path(pending)
    if not pending.is_dir():
        return False
    if not _retry_lock.acquire(blocking=False):
        idle_watch.note_unknown()
        return bool(_pending_active)
    try:
        if _pending_scan is None:
            _pending_scan = os.scandir(pending)
        for _ in range(8):
            entry = next(_pending_scan, None)
            if entry is None:
                _pending_scan.close()
                _pending_scan = None
                _renote_scanned_markers()
                break
            if entry.name.endswith(".json"):
                marker = Path(entry.path)
                idle_watch.note_path(marker)
                signature = _marker_signature(marker)
                ended_value = None
                try:
                    value = json.loads(marker.read_text(encoding="utf-8"))
                    if not isinstance(value, dict):
                        raise ValueError("pending marker must be an object")
                    if _ended_terminal_notice(value):
                        _pending_seen[marker] = (signature, value)
                        continue
                except (OSError, ValueError):
                    pass
                _pending_seen[marker] = (signature, ended_value)
                _pending_active.setdefault(marker, None)
        now = time.time()
        if _pending_scan is not None:
            idle_watch.note_unknown()
        if _pending_active:
            idle_watch.note_busy()
        marker = next((m for m, held in _pending_active.items() if held is None or held[1] <= now), None)
        if marker is None:
            _note_backed_off_markers()
            return bool(_pending_active)
        idle_watch.note_unknown()
        previous = _pending_active.pop(marker, None)
        attempts = previous[0] if previous else 0
        _pending_active[marker] = None
        value = None
        try:
            idle_watch.note_path(marker)
            value = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("pending marker must be an object")
            if _ended_terminal_notice(value):
                _pending_active.pop(marker, None)
                return bool(_pending_active)
            _notify(Path(value["run_dir"]), value["target"], marker)
        except FileNotFoundError:
            if not marker.exists():
                _pending_active.pop(marker, None)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not marker.exists():
            _pending_active.pop(marker, None)
        elif marker in _pending_active:
            delay = min(_PENDING_RETRY_MAX_S, _PENDING_RETRY_BASE_S * 2 ** min(attempts, 10))
            _pending_active[marker] = (attempts + 1, time.time() + delay, value if isinstance(value, dict) else None)
        return bool(_pending_active)
    except OSError:
        return True
    finally:
        _retry_lock.release()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
