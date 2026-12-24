"""
coordinator_core.group_em.human_entry -- proof that a session's Group EM entry was a human-typed
`/group-em`, read from the session's own transcript; a Codex session's home-start is read from
its native rollout's harness-written `session_meta` line, a Grok session's from its native
`summary.json`, and that of any engine an operator-facing app runs from the app's own start record
(`operator_start`).

Ported from DoE `coordinator/hooks/scripts/_group_em_human_entry.py` (same names, same return
shape, so that copy can forward here). The transcript path is derived from the session id and
never accepted from a caller. Only a `type: user` line with `origin.kind: human` and STRING
`message.content` carrying the slash-command tag counts: tool results, cross-session deliveries
and Skill expansions arrive as list content or a non-human origin. Fails closed: None means
"not verified".
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from coordinator_core.atomic_replace import atomic_write_bytes

#: Generator-provenance declaration (coordinator_core/ops/generator_census). The verdict cache lands
#: beside the nomination record (`nomination._verdict_cache_path`), under `settings_home()`: an
#: operator-home cache, never a repo artifact. Same disposition as `nomination.py`.
GENERATES = []

REFUSAL = "GROUP-EM-NOT-HUMAN-ENTERED"
REFUSAL_MESSAGE = f"{REFUSAL}: no human-typed /group-em in this session's transcript; type /group-em yourself"

_COMMAND_MARKERS = (
    "<command-name>/group-em</command-name>",
    "<command-name>/coordinator:group-em</command-name>",
)


PENDING_WINDOW_SECONDS = 60.0

# A harness session id is a UUID; anything outside this alphabet (separators, `..`, glob
# metacharacters) could make the transcript glob match ANOTHER session's file.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def valid_session_id(session_id: object) -> bool:
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id))


def _parse_iso(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_FINAL_STATUSES = ("verified", "rejected")

#: The one home-start rejection a later read can overturn (the transcript's first cwd line may land
#: after the pending window); never cached, and a cached one is ignored.
_NO_START_ENTRY = "no-start-entry"

HOME_START = "home-start"
HOME_START_REFUSAL_MESSAGE = (
    f"{REFUSAL}: this session did not start interactively in the group-em home; "
    "type /group-em yourself"
)

# A `-p`/SDK launch records `sdk-cli`; only an interactive terminal launch records `cli`, so a
# headless spawn in the home cannot claim the PM's start. `cockpit` is an operator-start record.
_INTERACTIVE_ENTRYPOINTS = frozenset({"cli", "cockpit"})

_CWD_NEEDLE = b'"cwd"'

# external-constraint: Codex writes `session_meta.source` `cli`/`vscode` only for an interactive
# root thread; `exec`/`mcp` are headless and a dict `{"subagent": ...}` is a child.
_CODEX_INTERACTIVE_SOURCES = frozenset({"cli", "vscode"})
_CODEX_META_MAX_BYTES = 1 << 20
_CODEX_ROLLOUT_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([A-Za-z0-9_-]{1,128})\.jsonl$"
)

_GROK_SUMMARY_MAX_BYTES = 1 << 20

_Key = tuple[str, "str | None", "str | None"]


def _evidence_key(record: dict) -> _Key | None:
    """`(session_id, prompt_id, kind)` the verdict is keyed on; a None prompt_id with a None kind
    selects the legacy predicate. A home-start record carries its `claimed_at` in the second slot
    so a re-claim is judged afresh, and its kind in the third so it can never collide with the
    legacy key. None when the session id is unusable (the record can never verify)."""
    session_id = record.get("session_id")
    if not valid_session_id(session_id):
        return None
    evidence = record.get("entry_evidence")
    if isinstance(evidence, dict) and evidence.get("kind") == HOME_START:
        claimed_at = evidence.get("claimed_at")
        return session_id, claimed_at if isinstance(claimed_at, str) else "", HOME_START
    prompt_id = evidence.get("prompt_id") if isinstance(evidence, dict) else None
    if isinstance(prompt_id, str) and prompt_id:
        return session_id, prompt_id, None
    # Records written before claim-time prompt_id capture (no `entry_evidence`, or the earlier
    # `{uuid, transcript, timestamp}` shape). Their holders may be unable to re-enter, so they
    # verify on the original predicate: ANY human /group-em in the holder's own transcript.
    # Still unforgeable by a tool/CLI caller -- the transcript path derives from the session id.
    return session_id, None, None


def _read_cache(cache_path: Path | None, key: _Key) -> dict | None:
    if cache_path is None:
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if key[2] == HOME_START:
        stored = [data.get("session_id"), data.get("claimed_at"), data.get("kind")]
    else:
        stored = [data.get("session_id"), data.get("prompt_id"), data.get("kind")]
    if stored != list(key):
        return None
    return data


def _write_cache(cache_path: Path | None, key: _Key, verdict: dict, offsets: dict) -> None:
    """Best-effort atomic write; a lost write only costs a later reader one more tail scan.

    Lock-free by construction: `offsets` only ever cover bytes already scanned WITHOUT a match,
    so a stale pending write landing over a final verdict re-finds the entry on the next tail
    scan. A pending write also declines to replace a final verdict it can see."""
    if cache_path is None:
        return
    if verdict["status"] == "pending":
        prior = _read_cache(cache_path, key)
        if prior is not None and prior.get("status") in _FINAL_STATUSES:
            return
    payload = {"session_id": key[0], "offsets": offsets, **verdict}
    if key[2] is None:
        payload["prompt_id"] = key[1]
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(cache_path, json.dumps(payload).encode("utf-8"), preserve_mode=False)
    except OSError:
        pass


def resolve_entry_evidence(
    record: dict,
    now: float,
    projects_root: Path | None = None,
    cache_path: Path | None = None,
    codex_root: Path | None = None,
) -> dict:
    """Read-time verdict on a nomination record's entry evidence.

    Returns `{status: verified|pending|rejected, ...}`. Verified iff the record's OWN session
    transcript holds a human `/group-em` entry whose `promptId` equals the recorded `prompt_id`
    (a legacy record without one: any human `/group-em` entry -- see `_evidence_key`).
    Pending while that entry is absent and `claimed_at` is under 60s old (the hook fires before
    the harness writes the entry); rejected otherwise.

    `cache_path` is what makes this safe on per-tool-call hooks and the statusline: a final
    verdict is read back without opening the transcript, and a pending one resumes at the byte
    offsets already covered, so no transcript byte is scanned twice per (session, prompt_id)."""
    key = _evidence_key(record)
    if key is None:
        return {"status": "rejected", "reason": "bad-session-id"}
    session_id, prompt_id, kind = key
    cached = _read_cache(cache_path, key)
    if (
        cached is not None
        and cached.get("status") in _FINAL_STATUSES
        and not (kind == HOME_START and cached.get("reason") == _NO_START_ENTRY)
    ):
        return {k: v for k, v in cached.items() if k not in ("session_id", "offsets")}
    if kind == HOME_START:
        verdict = _home_start_verdict(session_id, key[1], now, projects_root, codex_root)
        if verdict.get("reason") != _NO_START_ENTRY:
            _write_cache(cache_path, key, verdict, {})
        return verdict
    prior_offsets = (cached or {}).get("offsets")
    found, offsets = _scan_transcripts(
        session_id, projects_root, prompt_id, prior_offsets if isinstance(prior_offsets, dict) else {}
    )
    if found:
        verdict = {"status": "verified", "prompt_id": prompt_id, **found}
    elif prompt_id is None:
        verdict = {"status": "rejected", "reason": "no-human-entry-legacy", "prompt_id": None}
    else:
        evidence = record.get("entry_evidence") or {}
        claimed = _parse_iso(evidence.get("claimed_at"))
        if claimed is not None and 0 <= now - claimed < PENDING_WINDOW_SECONDS:
            verdict = {
                "status": "pending", "prompt_id": prompt_id, "claimed_at": evidence.get("claimed_at")
            }
        else:
            verdict = {"status": "rejected", "reason": "no-matching-human-entry", "prompt_id": prompt_id}
    _write_cache(cache_path, key, verdict, offsets)
    return verdict


def _in_home(cwd: str) -> bool | None:
    """Whether `cwd` lies in the resolved group-em home; None when the home cannot be resolved.

    The import is lazy: hooks and the statusline import this module for prompt_id records and
    must not pay for a registry read they never use."""
    from coordinator_core.group_em import gem_home

    try:
        return gem_home.contains(gem_home.resolve_home(), cwd)
    except (gem_home.HomeRefused, OSError):
        return None


def _claude_cwd_entry(path: Path) -> dict | None:
    try:
        with path.open("rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    return None
                if _CWD_NEEDLE not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not (isinstance(entry, dict) and isinstance(entry.get("cwd"), str)):
                    continue
                return {
                    "transcript": str(path),
                    "uuid": entry.get("uuid"),
                    "timestamp": entry.get("timestamp"),
                    "cwd": entry["cwd"],
                    "entrypoint": entry.get("entrypoint"),
                }
    except OSError:
        return None
    return None


def _codex_start_entry(path: Path, session_id: str) -> dict | None:
    """The start entry of one Codex rollout, from its FIRST line only: the harness-written
    `session_meta` record. Conversation lines never take part, so text a model or user types
    cannot supply provenance. None when that line is absent, incomplete or not `session_meta`
    (missing evidence, never a verdict). `entrypoint` is `cli` only for an interactive root
    thread whose id is the requested one; any id disagreement sets `contradiction`."""
    try:
        with path.open("rb") as handle:
            line = handle.readline(_CODEX_META_MAX_BYTES)
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None
    try:
        meta = json.loads(line)
    except ValueError:
        return None
    if not (isinstance(meta, dict) and meta.get("type") == "session_meta"):
        return None
    payload = meta.get("payload")
    if not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    entry = {
        "transcript": str(path),
        "uuid": payload.get("id"),
        "timestamp": payload.get("timestamp") or meta.get("timestamp"),
        "cwd": cwd,
        "harness": "codex",
    }
    thread_id = payload.get("id")
    root_id = payload.get("session_id", thread_id)
    name_id = _codex_rollout_session_id(path)
    if thread_id != session_id or name_id != session_id:
        entry["contradiction"] = True
    source = payload.get("source")
    interactive = (
        isinstance(source, str)
        and source in _CODEX_INTERACTIVE_SOURCES
        and payload.get("thread_source") == "user"
        and not payload.get("parent_thread_id")
        and root_id == thread_id
    )
    entry["entrypoint"] = "cli" if interactive else f"codex:{json.dumps(source, sort_keys=True)}"
    return entry


def _grok_start_entry(path: Path, session_id: str) -> dict | None:
    """The start entry of one Grok session, from its harness-written `summary.json`. Conversation
    files never take part. `entrypoint` is `cli` only when the summary carries no `session_kind`
    (Grok writes `headless`/`subagent*` for every non-interactive launch); an id disagreement sets
    `contradiction`. None when the file is unreadable or carries no cwd."""
    try:
        with path.open("rb") as handle:
            summary = json.loads(handle.read(_GROK_SUMMARY_MAX_BYTES))
    except (OSError, ValueError):
        return None
    info = summary.get("info") if isinstance(summary, dict) else None
    if not isinstance(info, dict):
        return None
    cwd = info.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    kind = summary.get("session_kind")
    entry = {
        "transcript": str(path),
        "uuid": info.get("id"),
        "timestamp": summary.get("created_at"),
        "cwd": cwd,
        "harness": "grok",
        "entrypoint": "cli" if kind is None else f"grok:{kind}",
    }
    if info.get("id") != session_id or path.parent.name != session_id:
        entry["contradiction"] = True
    return entry


def _operator_start_entry(session_id: str) -> dict | None:
    """The start an operator made from an app's window. It names the session by its coordinator id,
    which no engine's own record does, so it answers alone."""
    from coordinator_core.group_em import operator_start

    record = operator_start.read(session_id)
    if record is None:
        return None
    return {
        "transcript": str(operator_start.record_path(session_id)),
        "uuid": session_id,
        "timestamp": record["started_at"],
        "cwd": record["cwd"],
        "harness": record["provider"],
        "entrypoint": record["host"],
    }


def operator_start_vouches(session_id: str, projects_root: Path | None = None) -> bool:
    """True when the session's start evidence is an operator-start record, not a transcript."""
    return not _claude_transcript_paths(session_id, projects_root) and _operator_start_entry(session_id) is not None


def earliest_cwd_entry(
    session_id: str,
    projects_root: Path | None = None,
    codex_root: Path | None = None,
    grok_root: Path | None = None,
) -> dict | None:
    """The session's earliest cwd-bearing start entry, or None.

    Claude: leading `last-prompt`/`mode` lines carry no cwd; the first cwd line is the
    SessionStart attachment, and each file is read only to it. Codex: the rollout's `session_meta`
    first line. Codex rollouts for one id that disagree on cwd or entrypoint yield an entry with
    `contradiction` set. Grok: the session's `summary.json` (`grok_root` defaults to the native
    store under `GROK_HOME`). An operator-start record outranks the Codex and Grok records: the
    app that wrote it runs the engine headless, so the engine's record cannot say who started it.
    It never outranks a Claude transcript, which can.
    Returns `{transcript, uuid, timestamp, cwd, entrypoint}`."""
    claude_paths = _claude_transcript_paths(session_id, projects_root)
    operator = None if claude_paths else _operator_start_entry(session_id)
    if operator is not None:
        return operator
    candidates = [
        entry
        for entry in (_claude_cwd_entry(path) for path in claude_paths)
        if entry is not None
    ]
    candidates += [
        entry
        for entry in (_grok_start_entry(path, session_id) for path in grok_session_paths(session_id, grok_root))
        if entry is not None
    ]
    codex = [
        entry
        for entry in (_codex_start_entry(path, session_id) for path in codex_rollout_paths(session_id, codex_root))
        if entry is not None
    ]
    if len({(e["cwd"], e["entrypoint"]) for e in codex}) > 1:
        return {**codex[0], "contradiction": True}
    candidates += codex
    best: dict | None = None
    best_ts = float("inf")
    for entry in candidates:
        ts = _parse_iso(entry.get("timestamp"))
        ts = float("inf") if ts is None else ts
        if best is None or ts < best_ts:
            best, best_ts = entry, ts
    return best


def _home_start_reason(entry: dict) -> str | None:
    if entry.get("contradiction"):
        return "contradictory-evidence"
    in_home = _in_home(entry["cwd"])
    if in_home is None:
        return "home-unresolved"
    if not in_home:
        return "cwd-outside-home"
    if entry.get("entrypoint") not in _INTERACTIVE_ENTRYPOINTS:
        return "not-interactive"
    return None


def home_start_refusal(
    session_id: str,
    projects_root: Path | None = None,
    codex_root: Path | None = None,
    grok_root: Path | None = None,
) -> str | None:
    """Why a home-start claim is refused now, or None when nothing refutes it yet (including
    when the session has no cwd-bearing entry on disk)."""
    if not valid_session_id(session_id):
        return "bad-session-id"
    entry = earliest_cwd_entry(session_id, projects_root, codex_root, grok_root)
    return None if entry is None else _home_start_reason(entry)


def _home_start_verdict(
    session_id: str,
    claimed_at: str,
    now: float,
    projects_root: Path | None,
    codex_root: Path | None = None,
    grok_root: Path | None = None,
) -> dict:
    base = {"kind": HOME_START, "claimed_at": claimed_at}
    entry = earliest_cwd_entry(session_id, projects_root, codex_root, grok_root)
    if entry is None:
        claimed = _parse_iso(claimed_at)
        if claimed is not None and 0 <= now - claimed < PENDING_WINDOW_SECONDS:
            return {"status": "pending", **base}
        return {"status": "rejected", "reason": _NO_START_ENTRY, **base}
    reason = _home_start_reason(entry)
    if reason is not None:
        return {"status": "rejected", "reason": reason, **base}
    return {"status": "verified", **base, **entry}


def _projects_root() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def _codex_sessions_root() -> Path:
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "sessions"


def _grok_sessions_root() -> Path:
    home = os.environ.get("GROK_HOME")
    return (Path(home) if home else Path.home() / ".grok") / "sessions"


def _codex_rollout_session_id(path: Path) -> str | None:
    match = _CODEX_ROLLOUT_RE.match(path.name)
    return match.group(1) if match else None


def codex_rollout_paths(session_id: str, codex_root: Path | None = None) -> list[Path]:
    """The Codex rollout files named for exactly `session_id` under the native session store
    (`<CODEX_HOME or ~/.codex>/sessions/YYYY/MM/DD/rollout-<stamp>-<id>.jsonl`)."""
    if not valid_session_id(session_id):
        return []
    root = codex_root or _codex_sessions_root()
    try:
        found = root.glob(f"*/*/*/rollout-*-{session_id}.jsonl")
        return sorted(p for p in found if _codex_rollout_session_id(p) == session_id)
    except OSError:
        return []


def grok_session_paths(session_id: str, grok_root: Path | None = None) -> list[Path]:
    """The Grok `summary.json` files for exactly `session_id` under the native session store
    (`<GROK_HOME or ~/.grok>/sessions/<quoted cwd>/<session_id>/summary.json`)."""
    if not valid_session_id(session_id):
        return []
    root = grok_root or _grok_sessions_root()
    try:
        with os.scandir(root) as entries:
            dirs = [entry.path for entry in entries if entry.is_dir()]
    except OSError:
        return []
    return sorted(
        path for path in (Path(d) / session_id / "summary.json" for d in dirs) if path.is_file()
    )


def _claude_transcript_paths(session_id: str, projects_root: Path | None = None) -> list[Path]:
    if not session_id or any(sep in session_id for sep in ("/", "\\", "..")):
        return []
    root = projects_root or _projects_root()
    try:
        return sorted(root.glob(f"*/{session_id}.jsonl"))
    except OSError:
        return []


def transcript_paths(
    session_id: str, projects_root: Path | None = None, codex_root: Path | None = None
) -> list[Path]:
    """Every transcript the harness wrote for `session_id`: Claude project transcripts, then
    Codex rollouts."""
    return _claude_transcript_paths(session_id, projects_root) + codex_rollout_paths(
        session_id, codex_root
    )


def _is_human_group_em_entry(entry: dict) -> bool:
    if entry.get("type") != "user":
        return False
    origin = entry.get("origin")
    if not (isinstance(origin, dict) and origin.get("kind") == "human"):
        return False
    content = (entry.get("message") or {}).get("content")
    return isinstance(content, str) and any(m in content for m in _COMMAND_MARKERS)


def find_human_entry(
    session_id: str, projects_root: Path | None = None, prompt_id: str | None = None
) -> dict | None:
    """The latest human-typed `/group-em` in `session_id`'s transcript, or None.

    With `prompt_id`, only an entry whose `promptId` equals it counts.
    Returns `{transcript, uuid, timestamp}`, the evidence a peer can re-check."""
    if not valid_session_id(session_id):
        return None
    return _scan_transcripts(session_id, projects_root, prompt_id, {})[0]


def _scan_transcripts(
    session_id: str, projects_root: Path | None, prompt_id: str | None, offsets: dict
) -> tuple[dict | None, dict]:
    """Scan each transcript from its byte offset in `offsets`; return (latest match, offsets).

    Offsets advance only past complete lines (a line mid-write is rescanned next time) and reset
    to 0 when a file is shorter than its offset. Bytes-level needles keep `json.loads` off every
    line that cannot match -- including the prompt id itself when one is required."""
    found = None
    new_offsets: dict = {}
    needles = [b"command-name>/", b"group-em"]
    if prompt_id is not None:
        needles.append(prompt_id.encode("utf-8"))
    for path in _claude_transcript_paths(session_id, projects_root):
        start = offsets.get(str(path))
        try:
            with path.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if not isinstance(start, int) or not 0 <= start <= size:
                    start = 0
                handle.seek(start)
                position = start
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    position += len(line)
                    if not all(needle in line for needle in needles):
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if (
                        isinstance(entry, dict)
                        and (prompt_id is None or entry.get("promptId") == prompt_id)
                        and _is_human_group_em_entry(entry)
                    ):
                        found = {
                            "transcript": str(path),
                            "uuid": entry.get("uuid"),
                            "timestamp": entry.get("timestamp"),
                        }
        except OSError:
            continue
        new_offsets[str(path)] = position
    return found, new_offsets
