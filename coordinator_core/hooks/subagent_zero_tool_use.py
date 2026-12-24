"""
coordinator_core.hooks.subagent_zero_tool_use — SubagentStop bookkeeping op.

Purpose: Mechanical subagent tool-use counting, Stage 1 (write side). Counts
`tool_use` content blocks in the subagent's own transcript JSONL
(`agent_transcript_path`) and, ONLY on a verified count, appends one durable record to
this session's per-session store. This is the write/decision-logic half of a
cross-repo contract with coordinator-content-repo — DoE owns the thin plumbing shim (hook
registration, the "has unsurfaced" sentinel, the surfaced-cursor) under the DR-047
transport-seam carve-out; this op owns the counting and the durable write.

Naming note (per DoE's 2026-07-25 finding, see
cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-store-records-every-count.md):
despite the `zero_tool_use` module/op name and the record's `kind: "zero-tool-use"`
field, this op writes ONE RECORD PER VERIFIED COUNT, not only zero. There is no
`if tool_use_count != 0` gate here, deliberately — see "Deliberately no zero-gate"
below. The name and `kind` identify the DETECTOR that produced the record (this
module owns exactly one kind, "zero-tool-use", per the future-multi-kind design
below), not a filter on the record's content. A verified zero is one value
`tool_use_count` can hold among many, not the thing that makes a record eligible to
be written. Any reader — this repo's or DoE's — that treats `kind == "zero-tool-use"`
as synonymous with "this agent did zero tool calls" will silently misreport every
healthy agent as a zero-tool-use detection; filter on the `tool_use_count` field
explicitly instead (see hooks.subagent_zero_tool_use_surface and
hooks.subagent_zero_tool_use_resolve, which do this).

The counting mechanism is spike-proven, not re-derived here: a deliberately-toolless
agent counted 0 `tool_use` blocks; a one-call agent counted 1 — both exactly reproduced
the harness notification's own `tool_uses` field. See
cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-detection-verdict-viable.md.

Negative-spec:
    Deliberately no zero-gate: do NOT add `if tool_use_count != 0` before the
    durable write. This store is a general per-session log of every verified
    tool-use count (see the Naming note above) — the full-count series supports
    "was this agent unusually quiet" / rate questions that a zero-only subset
    cannot, the data is already collected at zero marginal cost per this op's own
    counting pass, and discarding non-zero records to make the store's contents
    match its name is backwards: change the label, not the data. Callers that only
    want zero-count records filter at the read side (surface/resolve ops), not here.

    THE load-bearing rule of this op: an ABSENT or UNREADABLE transcript at
    `agent_transcript_path` MUST resolve to UNKNOWN and MUST NEVER be reported or
    recorded as a verified zero. 3 of 7 observed spike events had no transcript on
    disk at all — confirmed never written, not a flush race — making "no transcript"
    the COMMON case, not an edge case. On UNKNOWN this op writes NOTHING to the store
    and returns an envelope that cannot be confused with a verified 0.

    Do NOT register or handle a `TaskCompleted` case — DoE evaluated and rejected it
    (no `agent_id`, no transcript pointer in that payload); a handler here would be a
    dead trigger, never fired.

    Do NOT mark anything "surfaced" and do NOT perform "dispatched but no record
    arrived" reconciliation — both are deliberately DoE-side (their own per-session
    cursor and dispatch-tracking loop already own those concerns end-to-end; see the
    contract memo). This op's only job is: count, and durable-write on a verified
    count.

    Do NOT add atomicity/locking machinery to the durable write beyond a plain
    append — each session owns its own per-session store file; no cross-session or
    cross-process shared mutable state exists here to race.

Durable record schema (shared with hooks.subagent_zero_tool_use_surface, the read
side): one compact JSON object per line, fields in this exact order —
`kind` (literal "zero-tool-use", the discriminator), `session_id`, `agent_id`,
`agent_type`, `tool_use_count` (int, verified), `recorded_at` (ISO-8601 UTC,
Z-suffixed). `kind` is deliberate, not decorative: DR-084's claim primitive
(coordinator_core/session/claims.py) is handoff-frontmatter/mkdir-mutex shaped and is
explicitly negative-spec'd against hook-subprocess callers, so it cannot serve "return
unsurfaced records of kind K for session S" — this store is the general kind-
discriminated shape instead, built so a future detector can append records of a
different `kind` to the same per-session store and the surface op's filter still
works unmodified.

Store location: `.coordinator-local/coordinator-sessions/<session_id>/subagent-zero-tool-use.jsonl`
— a sibling of the `dispatched-agents.txt` / `push-failures-cursor.txt` per-session
convention this tree already uses (track_dispatched_agents.py, auto_push.py).

Spec backlink: cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-detection-engine-op-contract.md
"""

from __future__ import annotations

import datetime
import json
import os
import sys
from pathlib import Path

from coordinator_core._hook_envelope import payload_of
from coordinator_core.ipc import register_op
from coordinator_core.hooks._envelope import no_advisory
from coordinator_core.hooks._payload import field
from coordinator_core.lifecycle import git_common_dir, main_worktree_root
from coordinator_core.session_hub_path import hub_for_common


GENERATES: list = []


def _last_assistant_text(transcript_path: str) -> str:
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            if size > 512_000:
                fh.seek(size - 512_000)
                fh.readline()
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
    except OSError:
        return ""

    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ]
            joined = "\n".join(t for t in texts if t)
            if joined:
                return joined
        continue
    return ""


_PERSISTED_REPORT_HEADING = "## Persisted final report (SubagentStop)\n\n"


def _persist_final_report_sync(
    worktree_root: str, agent_id: str, text: str, session_id: str = ""
) -> None:
    """Best-effort: append `text` to this agent's already-provisioned report
    sidecar, so a lost final-report message is still visible where the
    parent reads before it would otherwise default.

    Reuses `subagent_sandbox.provision_report`'s existing pointer index
    (`_read_sidecar_pointer`, kind="report") to find the sidecar this SAME
    agent_id was provisioned at spawn time — the established
    `state/subagent-share/<session_id>/` convention, not a new location.
    No sidecar was provisioned (ineligible agent type, or provisioning
    itself failed) is the common, silent no-op case: nothing to append to.

    Every failure mode is a silent no-op, never a raise: absent text, no
    provisioned sidecar, an unreadable/unwritable sidecar file, or an
    import failure reaching the pointer index. Idempotent per sidecar via
    `_PERSISTED_REPORT_HEADING`'s presence check, so a duplicate SubagentStop
    delivery for the same agent never double-appends.

    The append is a write no PostToolUse hook sees. When ``session_id``
    already holds a fingerprint for the sidecar (the agent wrote it through
    Write/Edit), the fingerprint is re-recorded against the new bytes so the
    commit-time foreign-hunk check does not read this append as a foreign
    edit. A sidecar with no prior fingerprint stays unfingerprinted.
    """
    if not text or not agent_id:
        return
    try:
        from coordinator_core.subagent_sandbox.provision_report import _read_sidecar_pointer
    except Exception:  # noqa: BLE001 -- Stop path must never brick on an import
        return
    try:
        rel = _read_sidecar_pointer(worktree_root, agent_id, kind="report")
    except Exception:  # noqa: BLE001 -- pointer resolution reaches foreign code
        rel = None
    if not rel:
        return
    sidecar_path = Path(worktree_root) / rel
    try:
        existing = sidecar_path.read_text(encoding="utf-8")
    except OSError:
        return
    if _PERSISTED_REPORT_HEADING in existing:
        return
    try:
        with open(sidecar_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n" + _PERSISTED_REPORT_HEADING + text.strip() + "\n")
    except OSError:
        return
    if session_id:
        _refresh_fingerprint(worktree_root, session_id, rel, sidecar_path)


#: Envelope key carrying the shaped reply; present only when shaping is on. Never a `decision`.
#: trap: no production consumer reads this key; the live return-shaping seam is `updatedToolOutput` in `agent_postuse_dispatch`.
SHAPED_REPLY_KEY = "shaped_reply"

_FRICTION_LOG_REL = ".coordinator-local/hook-friction.jsonl"
_FRICTION_LOG_MAX_BYTES = 2 * 1024 * 1024
_STATUS_LINE_MAX = 160


def _status_line(text: str) -> str:
    from coordinator_core.subagent_sandbox import terse_reply as tr

    return tr.select_status_line(text, max_chars=_STATUS_LINE_MAX)


def _report_is_persisted(worktree_root: str, sidecar: str) -> bool:
    """True only when the sidecar on disk carries the persisted-report heading.

    `_persist_final_report_sync` swallows every write failure, so a reply may be shortened
    only after the full text is read back from the sidecar.
    """
    try:
        return _PERSISTED_REPORT_HEADING in (Path(worktree_root) / sidecar).read_text(encoding="utf-8")
    except OSError:
        return False


def _compose_shaped_reply(worktree_root: str, sidecar: str, text: str) -> str:
    """The terse reply (status line, sidecar marker, structured fields, shortening guard) for `text`."""
    from coordinator_core.subagent_sandbox import terse_reply as tr

    blank = tr.sidecar_verdict_blank(Path(worktree_root) / sidecar)
    reply = tr.compose_terse_reply(_status_line(text), sidecar, blank, tr.extract_structured_fields(text))
    return reply + "\n" + tr.SHORTENING_GUARD_TEXT.format(sidecar_path=sidecar)


def _shape_and_log_reply(
    worktree_root: str, session_id: str, agent_id: str, agent_type: str, text: str
) -> str | None:
    """Advisory-always, shaping-on-switch: log the would-be terse reply for an oversized or
    inline-body final message and return it only when `terse_reply.SHAPING_ENABLED`.

    Returns None when the text is already terse, no sidecar path is known (nothing to point
    at, so nothing may be dropped), or any step fails. Never raises, never blocks.
    """
    try:
        from coordinator_core.subagent_sandbox import terse_reply as tr
        from coordinator_core.subagent_sandbox.provision_report import _read_sidecar_pointer

        if not tr.needs_shaping(text):
            return None
        rel = None
        try:
            rel = _read_sidecar_pointer(worktree_root, agent_id, kind="report") if agent_id else None
        except Exception:  # noqa: BLE001 -- pointer resolution reaches foreign code
            rel = None
        marked = tr.parse_sidecar_marker(text)
        if marked and (Path(marked).is_absolute() or ".." in Path(marked).parts):
            marked = None
        sidecar = rel or marked
        reply = _compose_shaped_reply(worktree_root, sidecar, text) if sidecar else None
        row = {
            "ts": datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hook": "subagent_zero_tool_use",
            "kind": "terse_reply_advisory",
            "session_id": session_id,
            "agent_id": agent_id,
            "agent_type": agent_type,
            "shaping_enabled": bool(tr.SHAPING_ENABLED),
            "sidecar_path": sidecar,
            "advisory": tr.ADVISORY_TEXT.format(sidecar_path=sidecar or "(none provisioned)"),
            "would_be_reply": reply,
        }
        log_path = Path(worktree_root) / _FRICTION_LOG_REL
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if log_path.stat().st_size > _FRICTION_LOG_MAX_BYTES:
                os.replace(log_path, log_path.with_name(log_path.name + ".1"))
        except OSError:
            pass
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        if not (tr.SHAPING_ENABLED and reply and _report_is_persisted(worktree_root, sidecar)):
            return None
        return reply
    except Exception:  # noqa: BLE001 -- Stop path must never brick
        return None


def _refresh_fingerprint(
    worktree_root: str, session_id: str, rel: str, sidecar_path: Path
) -> None:
    try:
        from coordinator_core.session import touch_record

        rel_posix = rel.replace("\\", "/")
        if touch_record.last_seen_hash(session_id, rel_posix, worktree_root) is None:
            return
        new_hash = touch_record.compute_content_hash(sidecar_path)
        if new_hash is None:
            return
        touch_record.append_touch_claims(
            [rel_posix],
            session_id,
            worktree_root,
            content_hashes={rel_posix: new_hash},
            kind=touch_record.KIND_WRITE,
        )
    except Exception:  # noqa: BLE001 -- Stop path must never brick
        return


# Auto-mode subagents (harness 2.1.271+) deliver their report via this tool call;
# it is delivery, not work, so it must not lift a toolless agent off zero.
_NON_WORK_TOOLS = frozenset({"SubagentHandback"})


def _count_tool_use_blocks(transcript_path: str) -> int | None:
    """Return the verified tool_use content-block count, or None on UNKNOWN.
    `SubagentHandback` blocks are excluded (`_NON_WORK_TOOLS`).

    UNKNOWN covers: the file does not exist, is not a regular file, or cannot be
    opened/read for any OSError reason. A present-but-empty or all-malformed
    transcript is a VERIFIED count of 0, not UNKNOWN — the file itself was readable,
    so there is nothing ambiguous about a genuinely toolless run.

    Per-line tolerance: a line that is not valid JSON, or that does not parse to a
    JSON object, or whose "message"."content" is absent or not a list, is skipped
    (contributes 0 to the count) rather than aborting the whole count. A content
    block is counted when it is an element of that content list and is itself a
    dict with "type" == "tool_use".
    """
    try:
        with open(transcript_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return None

    count = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") not in _NON_WORK_TOOLS
            ):
                count += 1
    return count


def _append_record_sync(
    store_path: str, entry: dict, session_id: str, sessions_base: str, root: str
) -> None:
    """Append one compact-JSON record line to the per-session store (blocking I/O).

    Called exclusively via asyncio.to_thread() — must not be awaited directly.
    Failures are swallowed: observability loss is preferable to crashing the engine
    on a non-fatal bookkeeping write (mirrors agent_completion_log._append_audit_entry).

    The store directory IS the session directory, so this writer is a session-
    directory CONSTRUCTOR whether it means to be or not. It reaches the hub
    through ``session/core.py::init`` — the directory's one constructor — rather
    than through a bare ``makedirs``, because a directory minted here without a
    ``meta.json`` carries no ``stable_pid`` (K-006's F0 hazard: Layer-1 liveness
    disarmed), is invisible to ``liveness``'s registry-independent arms, and
    silently no-ops every later ``update_meta_field`` write (see that function's
    own docstring for the contract; this cited ``ensure_meta``, deleted
    2026-08-26, until the repoint). ``init`` self-creates the directory and is
    idempotent, so no ``makedirs`` is needed alongside it; both of its resolutions
    are handed over pre-resolved by the caller, so it spawns nothing.

    Negative-spec:
        - Do NOT restore a ``makedirs`` fallback for a failed ``init``. A
          half-initialised session directory is the defect; losing one
          observability line is not.
        - Guard on ``meta.json`` ABSENCE, never on directory absence — another
          bookkeeping writer reaching the hub first is how a record-less
          directory becomes reachable in the first place.
    """
    store_dir = os.path.dirname(store_path)
    if not os.path.isfile(os.path.join(store_dir, "meta.json")):
        try:
            from coordinator_core.session.core import init as _session_init

            _session_init(session_id, sessions_base=sessions_base, root=root or None)
        except Exception as exc:  # noqa: BLE001 -- bookkeeping write, never fatal
            print(
                f"subagent_zero_tool_use: cannot initialise session dir {store_dir}: {exc}",
                file=sys.stderr,
            )
            return
        if not os.path.isfile(os.path.join(store_dir, "meta.json")):
            print(
                f"subagent_zero_tool_use: session dir {store_dir} left uninitialised — "
                "record dropped",
                file=sys.stderr,
            )
            return
    try:
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with open(store_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except OSError as exc:
        print(f"subagent_zero_tool_use: cannot write {store_path}: {exc}", file=sys.stderr)
        return


def recounted(record: dict) -> dict:
    """Return `record` with a stored zero re-checked against its transcript.

    Trap: SubagentStop can fire before the agent's last transcript line is flushed. A
    Workflow agent whose only call is StructuredOutput was recorded as zero while its
    transcript, read a moment later, held that call (example-retrieval-repo, 2026-11-15). So a zero
    is confirmed at read time; only a zero record carries `agent_transcript_path`, so
    the store is never re-read for healthy agents. Pure: the store is not rewritten.
    """
    path = record.get("agent_transcript_path")
    if record.get("tool_use_count") != 0 or not isinstance(path, str) or not path:
        return record
    count = _count_tool_use_blocks(path)
    if not count:
        return record
    return {**record, "tool_use_count": count, "recounted": True}


@register_op("hooks.subagent_zero_tool_use")
async def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    import asyncio

    session_id = field(params, "session_id")
    agent_id = field(params, "agent_id")
    agent_type = field(params, "agent_type")
    transcript_path = field(params, "agent_transcript_path")

    if not repo_root or not session_id or not transcript_path:
        return no_advisory()

    tool_use_count = await asyncio.to_thread(_count_tool_use_blocks, transcript_path)

    if tool_use_count is None:
        return no_advisory()

    try:
        _common = git_common_dir(repo_root)
    except RuntimeError:
        _common = Path(str(repo_root))
    _sessions_base = hub_for_common(_common)
    store_path = str(_sessions_base / session_id / "subagent-zero-tool-use.jsonl")
    try:
        _worktree_root = str(main_worktree_root(_common))
    except Exception:  # noqa: BLE001 -- init resolves it itself on this arm
        _worktree_root = ""

    shaped_reply = None
    if _worktree_root:
        _final_text = await asyncio.to_thread(_last_assistant_text, transcript_path)
        if _final_text:
            await asyncio.to_thread(
                _persist_final_report_sync,
                _worktree_root,
                agent_id,
                _final_text,
                session_id,
            )
            shaped_reply = await asyncio.to_thread(
                _shape_and_log_reply,
                _worktree_root,
                session_id,
                agent_id,
                agent_type,
                _final_text,
            )

    recorded_at = (
        datetime.datetime.now(tz=datetime.timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    entry = {
        "kind": "zero-tool-use",
        "session_id": session_id,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "tool_use_count": tool_use_count,
        "recorded_at": recorded_at,
    }
    if tool_use_count == 0:
        entry["agent_transcript_path"] = transcript_path

    await asyncio.to_thread(
        _append_record_sync,
        store_path,
        entry,
        session_id,
        str(_sessions_base),
        _worktree_root,
    )

    if shaped_reply:
        return {SHAPED_REPLY_KEY: shaped_reply}
    return no_advisory()
