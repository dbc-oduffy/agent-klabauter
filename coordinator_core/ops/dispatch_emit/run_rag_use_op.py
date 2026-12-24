"""`dispatch.run_rag_use`: the per-run rag-vs-grep receipt (`rag_use` of the wake digest) from agent transcripts.

Resolves the run's workflow dirs and worker rows exactly as `stage_rag_gate_op` does and builds the
receipt with `rag_prefetch.rag_use_receipt`, so the receipt verdict and the build-gate halt read one
rule (`rag_use.is_gated` / `rag_use.agent_rag_flags` / `rag_use.agent_rag_halt`). Read-only: no file written, no process spawned.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import headless_transcript, rag_prefetch, rag_use, stage_rag_gate_op, ue_edit_citations, ue_phase_map
from coordinator_core.session_hub_path import hub_for_common

_LOG = logging.getLogger(__name__)

OP_NAME = "dispatch.run_rag_use"


_TAIL_BYTES = 262144
_OUTAGE_RE = re.compile(
    r"project-rag(?:\s+(?:mcp|server|daemon|index|tools?))?\s+(?:(?:is|was|were|has been|had been|stayed|remained)\s+)?"
    r"(?:down|unreachable|timed out|not serving|an? outage)\b|\boutage\b[^.;,]{0,30}\bproject-rag"
    r"|project-rag(?:\s+(?:mcp|server|daemon|index|tools?))?\s+outage\b",
    re.IGNORECASE,
)
_OUTAGE_NEGATED_RE = re.compile(r"\b(?:not|no|never|no longer|without)\b|n't", re.IGNORECASE)
_OUTAGE_RECOVERED_RE = re.compile(r"\b(?:worked|recovered|retr(?:y|ied))\b", re.IGNORECASE)
_FRICTION_KIND = "retrieval_check_failed"


def _tail_lines(path: Path) -> list[str]:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[1:] if size > _TAIL_BYTES and lines else lines


def _friction_rows(root: str, rows: list[dict], session_id: str) -> list[dict]:
    """`retrieval_check_failed` rows of hook-friction.jsonl naming a worker `agent_id` or the run's `session_id`."""
    ids = {str(r.get("agent_id")) for r in rows if r.get("agent_id")}
    if session_id:
        ids.add(session_id)
    kept: list[dict] = []
    for line in _tail_lines(Path(root) / ".coordinator-local" / "hook-friction.jsonl"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or _FRICTION_KIND not in {str(v) for v in row.values()}:
            continue
        if any(str(row.get(k)) in ids for k in ("agent_id", "agentId", "session_id", "sessionId")):
            kept.append(row)
    return kept


def _final_report(transcript: Path) -> str:
    for line in reversed(_tail_lines(transcript)):
        try:
            msg = json.loads(line).get("message") or {}
        except (ValueError, AttributeError):
            continue
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        text = "\n".join(
            str(b.get("text") or "") for b in msg["content"] if isinstance(b, dict) and b.get("type") == "text"
        )
        if text.strip():
            return text
    return ""


def _outage_asserted(line: str) -> bool:
    """True when `line` states a project-rag outage: no negation before the outage word and no recovery word on the line."""
    m = _OUTAGE_RE.search(line)
    if not m or _OUTAGE_NEGATED_RE.search(line[: m.end()]):
        return False
    return not _OUTAGE_RECOVERED_RE.search(re.split(r"[.;]", line[m.end():], maxsplit=1)[0])


def _outage_reports(wf_dirs: list[Path], rows: list[dict]) -> list[str]:
    """Lines of each worker's final report naming a example-retrieval-repo outage, as `<label>: <line>`."""
    found: list[str] = []
    for wf in wf_dirs:
        for row in rows:
            agent_id = row.get("agent_id")
            path = wf / f"agent-{agent_id}.jsonl"
            if not agent_id or not path.is_file():
                continue
            for text_line in _final_report(path).splitlines():
                if _outage_asserted(text_line):
                    found.append(f"{row.get('label') or agent_id}: {text_line.strip()[:240]}")
    return found


def _with_metrics(rows: list[dict], metrics: list[dict]) -> list[dict]:
    """Copies of `rows` with `agent_type` filled and `ue_calls` raised from the gate-metrics rows of the same `agent_id`."""
    out: list[dict] = []
    for r in rows:
        aid = str(r.get("agent_id") or "")
        mine = [m for m in metrics if aid and str(m.get("agent_id") or "") == aid]
        row = dict(r)
        if not row.get("agent_type"):
            row["agent_type"] = next((m["agent_type"] for m in mine if m.get("agent_type")), row.get("agent_type"))
        if row.get("ue_calls") is not None:
            row["ue_calls"] = max(int(row["ue_calls"] or 0), sum(1 for m in mine if m.get("decision") == "retrieval"))
        out.append(row)
    return out


def _by_phase(rows: list[dict], friction: list[dict], metrics: list[dict]) -> dict:
    """Per-phase, per-agent retrievals, gate denies and metrics rows; a null or unmapped `agent_type` lands under `unmapped`."""
    phases: dict[str, dict[str, Any]] = {}
    for r in rows:
        aid = str(r.get("agent_id") or "")
        phase = ue_phase_map.phase_of(r.get("agent_type")) or "unmapped"
        slot = phases.setdefault(phase, {"retrievals": 0, "denies": 0, "metrics_rows": 0, "agents": []})
        entry = {
            "agent_id": aid,
            "agent_type": r.get("agent_type") or None,
            "retrievals": int(r.get("ue_calls") or 0),
            "denies": sum(1 for f in friction if aid and str(f.get("agent_id") or f.get("agentId") or "") == aid),
            "metrics_rows": sum(1 for m in metrics if aid and str(m.get("agent_id") or "") == aid),
        }
        slot["agents"].append(entry)
        for k in ("retrievals", "denies", "metrics_rows"):
            slot[k] += entry[k]
    return phases


def _uncited_rows(wf_dirs: list[Path], labels: Optional[set], root: str) -> list[dict]:
    """`ue_uncited_edits` rows for every started worker of the run; an agent whose transcript does not resolve or read gets a `transcript_unreadable` row."""
    from coordinator_core.usage import agent_usage
    from coordinator_core.workflow_watch.stall import _transcript_path

    rows: list[dict] = []
    for wf in wf_dirs:
        for agent_id, label in agent_usage.started_agents(str(wf / "journal.jsonl")):
            if label == stage_rag_gate_op._CLOSE_LABEL or (labels and label not in labels):
                continue
            transcript = _transcript_path(str(wf), agent_id)
            agent_type = agent_usage.agent_meta(str(wf), agent_id, transcript).get("agentType")
            if agent_type == stage_rag_gate_op._RELAY_AGENT_TYPE:
                continue
            try:
                if transcript is None:
                    found = [{"path": "", "reason": ue_edit_citations.TRANSCRIPT_UNREADABLE}]
                elif os.path.getsize(transcript) == 0:
                    found = []
                else:
                    found = ue_edit_citations.uncited_edits(Path(transcript), root)
            except Exception:  # noqa: BLE001 -- unknown is never silence
                found = [{"path": "", "reason": ue_edit_citations.TRANSCRIPT_UNREADABLE}]
            rows.extend(
                {"path": f["path"], "agent_id": agent_id, "agent_type": agent_type, "label": label, "reason": f["reason"]}
                for f in found
            )
    return sorted(rows, key=lambda r: (r["path"], r["agent_id"], r["reason"]))


_FOUND_FILE = "research-found-material.json"
_FOUND_BYTES = 1024 * 1024


def _load_findings(root: str, run_id: str) -> tuple[Optional[list[dict]], Optional[str]]:
    """`(findings, unreadable_reason)` from the run's research-found-material.json, read-only.

    Each row carries its `plugin` and its `finding_index` in the file (the doc `producer`'s plugin part when the row has none); rows marked
    `bearing: false` are dropped. An absent file is `(None, None)`; a file that cannot be read or does not
    conform is `(None, reason)`, never a pass.
    """
    from coordinator_core.session import record_homes

    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id) or run_id in (".", ".."):
        return None, f"run_id {run_id!r} is not a plain run name"
    path = Path(root) / record_homes.home_rel("warp") / run_id / _FOUND_FILE
    try:
        if not path.is_file():
            return None, None
        if path.stat().st_size > _FOUND_BYTES:
            return None, f"{_FOUND_FILE} exceeds {_FOUND_BYTES} bytes"
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{_FOUND_FILE} unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(doc, dict) or doc.get("schema") != "research-found-material":
        return None, f"{_FOUND_FILE} is not a research-found-material document"
    rows = doc.get("findings")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None, f"{_FOUND_FILE} findings is not a list of objects"
    producer = doc.get("producer")
    default_plugin = producer.split(":", 1)[0] if isinstance(producer, str) else ""
    return [{**r, "plugin": str(r.get("plugin") or default_plugin), "finding_index": i}
            for i, r in enumerate(rows) if r.get("bearing") is not False], None


def _transcript_evidence(transcript: Optional[str]) -> tuple[list[str], list[str]]:
    """`(cited, tool_names)` from the agent's own assistant messages: lines carrying a `[rag: ...]` citation and the tool names it called."""
    lines: list[str] = []
    names: list[str] = []
    if not transcript:
        return lines, names
    try:
        with open(transcript, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if "[rag:" not in raw and '"tool_use"' not in raw:
                    continue
                try:
                    msg = json.loads(raw).get("message") or {}
                except (ValueError, AttributeError):
                    continue
                if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
                    continue
                for block in msg["content"]:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text":
                        lines.extend(ln.strip() for ln in str(block.get("text") or "").splitlines() if "[rag:" in ln)
                    elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                        names.append(block["name"])
    except OSError:
        return lines, names
    return lines, names


def _with_citations(rows: list[dict], wf_dirs: list[Path]) -> list[dict]:
    """Native rows with `cited` (the run's `[rag: ...]` citation lines) and `tool_names` per agent; headless rows are left as they are."""
    from coordinator_core.workflow_watch.stall import _transcript_path

    out: list[dict] = []
    for r in rows:
        row = dict(r)
        aid = row.get("agent_id")
        if aid and wf_dirs and "cited" not in row:
            for wf in wf_dirs:
                transcript = _transcript_path(str(wf), aid)
                if transcript:
                    row["cited"], names = _transcript_evidence(str(transcript))
                    row.setdefault("tool_names", names)
                    break
        out.append(row)
    return out


_TERMINAL_BYTES = 128 * 1024


def _terminal_record(root: str, fire_id: Optional[str]) -> tuple[Optional[dict], Optional[dict]]:
    """`(terminal_status, error)` from one bounded exact-identity read of the fire record; never the journal.

    `terminal_status` is the record's own status, copied verbatim and read-only; `pre_sizing` is True when
    `result.sizing` is empty. `(None, None)` when no fire id is known or no record exists. A record that cannot be
    read within the size and stability bounds is `(None, {error: terminal_record_unreadable})`; one whose embedded
    `fire_id` is not the requested id is `(None, {error: terminal_record_conflict})`, never returned under the name.
    """
    if not fire_id or not re.fullmatch(r"[0-9a-f]{32}", str(fire_id)):
        return None, None
    try:
        path = hub_for_common(headless_transcript.checkout_root(root) / ".git") / "workflow-fires" / f"{fire_id}.json"
        record = headless_transcript._object(headless_transcript._ReadBudget(_TERMINAL_BYTES).read(path, _TERMINAL_BYTES))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, {"error": "terminal_record_unreadable", "fire_id": fire_id, "reason": str(exc)}
    if record.get("fire_id") != fire_id:
        return None, {"error": "terminal_record_conflict", "fire_id": fire_id,
                      "reason": "the fire record's embedded fire_id is not the requested fire",
                      "embedded_fire_id": record.get("fire_id") if isinstance(record.get("fire_id"), str) else None}
    return _terminal_fields(record, fire_id), None


def _terminal_status(root: str, fire_id: Optional[str]) -> Optional[dict]:
    """The verified terminal status of `fire_id`, or None when it is absent, unreadable or conflicting."""
    return _terminal_record(root, fire_id)[0]


def _terminal_fields(record: dict, fire_id: str) -> dict:
    result = record.get("result")
    sizing = result.get("sizing") if isinstance(result, dict) else None
    return {
        "fire_id": fire_id,
        "state": record.get("state"),
        "exit_code": record.get("exit_code"),
        "outcome": record.get("outcome"),
        "outcome_basis": record.get("outcome_basis"),
        "error": record.get("error"),
        "status_checked_at": record.get("status_checked_at"),
        "pre_sizing": not sizing,
        "source": "fire_record",
    }


def _driver_workflow_dirs(root: str, fire_id: str, run_id: str) -> tuple[Optional[str], list[Path]]:
    """`(driver session id, workflow dirs)` of a native driver fire: the session its own fire record names, never the requester's.

    Empty when the record is absent, names another fire or run, names a headless artifact dir (read by
    `read_headless_evidence`), or names no driver session that holds the run's workflow dirs."""
    if not re.fullmatch(r"[0-9a-f]{32}", fire_id):
        return None, []
    try:
        from coordinator_core.usage import run_locate

        path = hub_for_common(headless_transcript.checkout_root(root) / ".git") / "workflow-fires" / f"{fire_id}.json"
        record = headless_transcript._object(headless_transcript._ReadBudget(_TERMINAL_BYTES).read(path, _TERMINAL_BYTES))
        driver = record.get("driver_session_id")
        if (record.get("fire_id") != fire_id or record.get("run_id") not in (None, run_id)
                or record.get("artifact_dir") or not isinstance(driver, str) or not driver):
            return None, []
        session_dir = run_locate.session_dir_for(driver)
        return driver, stage_rag_gate_op._run_dirs(session_dir, run_id) if session_dir is not None else []
    except (OSError, ValueError, RuntimeError):
        return None, []


def _attach_terminal(reply: dict, status: Optional[dict], error: Optional[dict]) -> None:
    if status:
        reply["terminal_status"] = status
    if error:
        reply["terminal_status_error"] = error


def _unreadable(reason: str) -> dict:
    return {"error": "transcript_unreadable", "reason": reason}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """The `rag_use` receipt for the workers of run `run_id`, plus the run's `halted_by` when one applies.

    Params: ``repo_root``, ``run_id``, optional ``session_id`` (else the caller's session), optional
    ``labels``, ``plugin_root`` (gated-roles file home), optional ``headless_fire_id`` (reads that
    headless fire alone, never the run's legacy workflow directories; an unreadable named fire is
    ``{error: "transcript_unreadable", unavailable_reason, headless_fire_id, reason}``). Returns ``{rag_use, halted_by?, terminal_status?}``
    where `terminal_status` is the headless fire record's own state/exit_code/outcome, copied apart from the
    journal-derived receipt and never rewritten or masked by it (a fire record that is over its cap, changes
    during the read or embeds another fire id is ``terminal_status_error``, with no ``terminal_status``); an
    unreadable run (no run id, session dir or workflow dir) is ``{error: "transcript_unreadable",
    reason}``, never zero counts. Tier none returns the receipt with no agents and never halts. An unused or
    under-cadence example-retrieval-repo is a ``fail`` agent verdict in the receipt (the flag), never a ``halted_by``; a UE run
    whose agents made zero UE-corpus calls, or left a research finding unmatched, is ``ue_retrieval.flag``, never a ``halted_by``. A
    transcript_unreadable reply is marked ``gate_evaluated: false``; a content verdict carries no ``gate_evaluated`` field.

    Reconcile route: re-call this op with an explicit ``repo_root`` to re-run the classification against that checkout; it reads the journal only and fires no worker.
    """
    return stage_rag_gate_op.mark_gate_evaluation(_receipt(params, repo_root))


def _receipt(params: dict, repo_root: Optional[Path]) -> dict:
    root = headless_transcript.checkout_text(params.get("repo_root") or repo_root or Path.cwd())
    run_id = str(params.get("run_id") or "")
    if not run_id:
        return _unreadable("run_id is required")
    raw_labels = params.get("labels")
    labels = {str(x) for x in raw_labels} if isinstance(raw_labels, list) and raw_labels else None
    headless: dict[str, Any] = {}
    codex_store: dict[str, str] = {}
    terminal_status: Optional[dict] = None
    terminal_error: Optional[dict] = None
    try:
        from coordinator_core.session import core
        from coordinator_core.usage import run_locate

        pinned = stage_rag_gate_op.pinned_fire(params)
        if pinned:
            driver_sid, wf_dirs = _driver_workflow_dirs(root, pinned, run_id)
            session_id = driver_sid or ""
            session_dir = None
            if wf_dirs:
                headless = {"fire_id": pinned, "backend": "claude", "driver_session_id": driver_sid, "unknown_workers": []}
                terminal_status, terminal_error = _terminal_record(root, pinned)
        else:
            session_id = str(params.get("session_id") or core.resolve_session_id(root) or "")
            session_dir = run_locate.session_dir_for(session_id) if session_id else None
            wf_dirs = stage_rag_gate_op._run_dirs(session_dir, run_id) if session_dir is not None else []
        rows: list[dict[str, Any]] = []
        for wf in wf_dirs:
            rows.extend(stage_rag_gate_op._worker_rows(wf, labels))
        if not wf_dirs:
            from coordinator_core.ops.dispatch_emit.headless_transcript import read_headless_evidence

            evidence = read_headless_evidence(root, run_id, expected_fire=params.get("headless_fire_id"))
            workers = [r for r in evidence.rows if r.get("label") != stage_rag_gate_op._CLOSE_LABEL
                       and r.get("agent_type") != stage_rag_gate_op._RELAY_AGENT_TYPE
                       and (not labels or r.get("label") in labels)]
            rows = [r for r in workers if r.get("rag_calls") is not None]
            terminal_status, terminal_error = _terminal_record(root, evidence.fire_id)
            if evidence.fire_id:
                headless = {"fire_id": evidence.fire_id, "backend": evidence.backend, "unknown_workers": [
                    {k: r.get(k) for k in ("agent_id", "label", "agent_type", "reason")}
                    for r in workers if r.get("rag_calls") is None
                ]}
            if not rows and pinned:
                reason = (f"no matching workflow in native Claude driver session {session_id!r}"
                          if session_id else evidence.reason)
                reply = {"error": "transcript_unreadable", **stage_rag_gate_op.fire_unavailable(pinned, reason)}
                _attach_terminal(reply, terminal_status, terminal_error)
                return {**reply, "headless_evidence": headless} if headless else reply
            store = stage_rag_gate_op.caller_store(session_id) if session_dir is None and session_id else {}
            rollout_reason = None
            if not rows and store:
                row, rollout_reason = headless_transcript.read_codex_rollout(Path(store["caller_session_file"]), session_id)
                if row is not None:
                    rows = [{**row, "agent_type": row.get("agent_type") or stage_rag_gate_op._CODEX_WORKER_TYPE}]
                    codex_store = store
            if not rows:
                native = (stage_rag_gate_op._session_note(session_id, store)
                          if session_dir is None else f"no workflow run names {run_id!r}")
                reply = {**_unreadable(f"{native}; {rollout_reason or evidence.reason or 'no readable headless worker evidence'}"),
                         **store}
                _attach_terminal(reply, terminal_status, terminal_error)
                return {**reply, "headless_evidence": headless} if headless else reply
    except Exception as exc:  # noqa: BLE001 -- unknown is never zero
        return _unreadable(f"transcript unreadable: {type(exc).__name__}: {exc}")
    if not rows and rag_use.is_ue_repo(root):
        return _unreadable(f"no worker rows for {run_id!r}")
    tier = rag_use.rag_tier(root)
    roles = rag_use.load_gated_roles(params.get("plugin_root") or None, session_id or None)
    out: dict[str, Any] = {
        "rag_use": rag_prefetch.rag_use_receipt({"agents": rows}, repo_root=root, roles=roles, tier=tier)
    }
    if headless:
        out["headless_evidence"] = headless
    out.update(codex_store)
    _attach_terminal(out, terminal_status, terminal_error)
    ue_halt = None
    if rag_use.is_ue_repo(root):
        metrics = ue_phase_map.read_gate_metrics(root, run_id)
        ue_rows = _with_citations(_with_metrics(rows, metrics), wf_dirs)
        friction = _friction_rows(root, rows, session_id)
        findings, findings_unreadable = _load_findings(root, run_id)
        outage = _outage_reports(wf_dirs, rows) if wf_dirs else [
            f"{r.get('label') or r.get('agent_id')}: {line.strip()[:240]}"
            for r in rows for line in (r.get("final_text") or "").splitlines() if _outage_asserted(line)
        ]
        check_command = rag_use.ue_retrieval_check_command(root, run_id)
        ue_halt = rag_use.ue_retrieval_verdict(
            findings=findings, check_command=check_command, ue=True, rows=ue_rows,
            friction_rows=friction, outage_reports=outage, metrics_rows=metrics,
        )
        ue_retrieval: dict[str, Any] = {"by_phase": _by_phase(ue_rows, friction, metrics)}
        out["ue_retrieval"] = ue_retrieval
        ue_flag = rag_use.ue_retrieval_flag(
            findings=findings, check_command=check_command, ue=True, rows=ue_rows,
            friction_rows=friction, outage_reports=outage, metrics_rows=metrics,
        )
        if ue_flag:
            ue_retrieval["flag"] = ue_flag
        if findings_unreadable:
            ue_retrieval["findings_unreadable"] = findings_unreadable
        if rag_use.example_game_repo_installed(root):
            out["ue_uncited_edits"] = _uncited_rows(wf_dirs, labels, root) if wf_dirs else [
                {"path": "", "reason": ue_edit_citations.TRANSCRIPT_UNREADABLE,
                 **{k: r.get(k) for k in ("agent_id", "agent_type", "label")}}
                for r in rows
            ]
        if ue_halt:
            # invariant: PM 2026-12-14 "things that should just be a _flag_ should not _abort_ the run": the
            # UE-retrieval verdict is the result's flag, never a halt.
            out["ue_retrieval"]["flag"] = ue_halt
    if tier != rag_use.TIER_NONE:
        serving: Any = None
        if tier == rag_use.TIER_UE:
            try:
                from coordinator_core.bash_guards._rag_serving import serving_state

                serving = serving_state(root)
            except Exception as exc:  # noqa: BLE001 -- unknown serving stays None, never False
                serving = None
                _LOG.warning("serves_repo failed for %s: %r", root, exc)
        halted_by = rag_use.agent_rag_halt(rows, tier=tier, roles=roles, serving=serving)
        if halted_by:
            out["halted_by"] = halted_by
    return out
