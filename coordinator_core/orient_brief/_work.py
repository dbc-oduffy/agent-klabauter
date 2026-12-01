"""Work-state family: handoff triage and clean-ops directives (R0 rows REQ-W2..REQ-W9;
REQ-W1, stale plans, has no directive).

Zero spawns on a tree with no agent worktree. Every probe reads the files its question is
about; the only subprocesses are the two git reads that classify an agent worktree that
exists (REQ-W9), and the session-liveness stack is imported only when a ready handoff has a
claim-ledger directory (REQ-W2).

Import discipline: nothing here may pull `coordinator_core.ipc`, `invoke` or an assembler
(`test_orient_brief_import_closure.py`). The shipped ops that answer the same questions
(`records.query`, `plan.list_orphaned`, `plugin_health.scan`) sit behind that stack and cost
60-300ms a call, so each question is re-asked here against the files it is about.
`test_orient_brief_work.py` pins every re-ask against the shipped op on a fixture tree.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core import baton_index
from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_judgment_point,
)
from coordinator_core.contract.decision_object.reader_result import (
    ReaderResult,
    build_directive as _directive,
    cap_judgment_points,
    truncate_external_text,
)
from coordinator_core.lifecycle_constants import PLAN_ORPHAN_TERMINAL_STATUS
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.session_hub_path import hub_for_common

_LIST_CAP = 15
_GATE_STALE_DAYS = 6
_ORPHAN_AGE_DAYS = 14
_UNRECOGNIZED_STATUS_LINE_CAP = 10
_MEMO_CAP = 15
_MEMO_CUTOFF_DATE = "2026-05-21"
_HEAD_BYTES = 16384
_EXPECTED_EFFORT = "medium"

# Mirrors draft_plan_aging.py; test_orient_brief_work.py pins these against the shipped module.
_KNOWN_NON_TERMINAL_PLAN_STATUSES = frozenset(
    {"draft", "executing", "reviewed", "approved", "landed", "blocked"}
)
_CARRY_OBSERVABILITY_FIX_LANDED_ON = date(2026, 7, 31)
_PLAN_SIDECAR_SUFFIXES = (
    ".prior-art-check.md",
    ".review.md",
    ".docs-check.md",
    ".plan-coverage-check.md",
    ".plan-review-check.md",
)

_OPEN_FENCE_RE = re.compile(rb"\A(?:\xef\xbb\xbf)?\s*---[ \t]*\r?\n")
_CONSUMED_MARKER_RE = re.compile(rb"<!--\s*consumed:\s*\d{4}-\d{2}-\d{2}(?:\s+.*?)?\s*-->", re.I)
_MODEL_RE = re.compile(r'"model":\s*"([^"]*)"')
_AGENT_WORKTREE_MARKER = "/.claude/worktrees/agent-"
_BENIGN_WORKTREE_PATHS = frozenset({".claude/settings.local.json", ".last-cleanup"})
_BACKUP_DIR_RE = re.compile(r"^(?:_.*|.*\.bak|.*-bak-.*|.*\.preisource-bak-.*)$")
_SENTINEL_REL = Path("data") / "doctor-last-run.json"
_MEMO_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(.*)")
_MEMO_REASON = (
    "an inbound memo ask is never silently queued — the exits are Accept / Decline / Surface-to-PM"
)


# ---------------------------------------------------------------------------
# Frontmatter: the bytes between the fences, fields read by column-0 `key:`.
# ---------------------------------------------------------------------------


def _find_close(data: bytes, start: int) -> int:
    """Index of the newline that precedes the closing fence line, at or after `start`, or -1."""
    pos = start
    while True:
        i = data.find(b"\n---", pos)
        if i < 0:
            return -1
        end = data.find(b"\n", i + 1)
        if data[i + 1:end if end >= 0 else len(data)].rstrip(b" \t\r") == b"---":
            return i
        pos = i + 1


def _read_frontmatter(path: str, *, with_body: bool = False) -> Optional[tuple[bytes, bool, bytes]]:
    """`(frontmatter bytes, closed, body bytes)`, or None for an unreadable or unfenced file.

    Reads a head, and on to the end of the file when the closing fence is not in it or the body
    is wanted. The frontmatter bytes begin with the newline that ends the opening fence, so a
    field is always found as `\\nkey:`. The body is returned only when asked for.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read(_HEAD_BYTES)
            opened = _OPEN_FENCE_RE.match(data)
            if opened is None:
                return None
            start = opened.end() - 1
            close = _find_close(data, start)
            if close < 0 or with_body:
                data += fh.read()
                close = _find_close(data, start)
    except OSError:
        return None
    if close < 0:
        return data[start:], False, b""
    line_end = data.find(b"\n", close + 1)
    return data[start:close], True, data[line_end + 1:] if with_body and line_end >= 0 else b""


def _raw(fm: bytes, key: str) -> Optional[str]:
    """The text after `key:` on its first column-0 line of the frontmatter, or None."""
    i = fm.find(b"\n" + key.encode() + b":")
    if i < 0:
        return None
    start = i + len(key) + 2
    end = fm.find(b"\n", start)
    return fm[start:end if end >= 0 else len(fm)].decode("utf-8", "replace").rstrip("\r")


def _token(raw: Optional[str]) -> Optional[str]:
    """The shipped `extract_frontmatter_scalar` reading: first whitespace token, quotes stripped."""
    if raw is None:
        return None
    parts = raw.split()
    return parts[0].strip("\"'") if parts else ""


def _value(raw: Optional[str]) -> str:
    """A scalar read as a YAML value: the whole line, unquoted, trailing comment dropped."""
    if raw is None:
        return ""
    v = raw.strip()
    if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
        return v[1:-1]
    cut = v.find(" #")
    return v[:cut].rstrip() if cut >= 0 else v


# ---------------------------------------------------------------------------
# Handoffs: REQ-W2, REQ-W3. The scan also feeds REQ-W4's ownership index.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Handoff:
    name: str
    created: str
    status: str
    state: str
    deliverable: Optional[str]
    owns_plan: bool
    fm: bytes
    consumed: bool
    rel: str = ""
    title: str = ""


def _scan_handoffs(root: Path, index: Optional[baton_index.Index] = None) -> list[_Handoff]:
    """Every handoff's routing fields, flat folder and month folders, from the baton index. A
    still-`open` record carrying a consumed marker in its body is not actionable (REQ-W2/W3);
    the index folds that into `consumed`."""
    index = index if index is not None else baton_index.load(root)
    rows: list[_Handoff] = []
    for rel in sorted(index.handoffs):
        row = index.handoffs[rel]
        rows.append(
            _Handoff(
                rel.rsplit("/", 1)[-1],
                row.created,
                row.status,
                row.state,
                row.deliverable_id or None,
                _token(row.status) in ("open", "claimed"),
                b"",
                row.consumed,
                rel,
                row.title,
            )
        )
    return rows


def _title(row: _Handoff) -> str:
    """The display title. A plain one-line scalar is read here; a quoted, folded or block title
    goes through the shipped frontmatter parser, so it renders as the listing does."""
    if row.title:
        return row.title
    raw = _raw(row.fm, "title")
    if raw is None:
        return row.name
    v = raw.strip()
    if v and v[0] not in "\"'>|[{&*!%@`":
        cut = v.find(" #")
        text = v[:cut].rstrip() if cut >= 0 else v
        return row.name if text in ("null", "~") else text
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" and v[0] not in v[1:-1] and "\\" not in v:
        return v[1:-1] or row.name
    from coordinator_core.frontmatter.schema_validate import parse_frontmatter

    block = "---" + row.fm.decode("utf-8", "replace").replace("\r\n", "\n") + "\n---\n"
    fm = parse_frontmatter(block).get("frontmatter") or {}
    return str(fm.get("title") or row.name)


def _listing(rows: list[_Handoff], command: str, *, trailing_blank: bool) -> str:
    """The markdown listing, capped at 15 lines with a `+K more` line.

    The cap counts output lines, not records: a folded title spans several, and K is the
    line remainder. Trap: the listings this replaces counted the list's trailing newline as a
    line for every section except the first awaiting-gate one, so K reads one over the true
    remainder there. Parity is defined over this text (R0 section 4), so `trailing_blank`
    reproduces it; correcting the figure is an R0 amendment, not a P1 call.
    """
    lines = "\n".join(
        f"- [{_title(r)}]({r.rel or 'state/handoffs/' + r.name}) — {r.state or r.status or 'unknown'}"
        for r in rows
    ).split("\n")
    if len(lines) <= _LIST_CAP:
        return "\n".join(lines)
    more = len(lines) - _LIST_CAP + trailing_blank
    return "\n".join(lines[:_LIST_CAP]) + f"\n\n+{more} more — run `{command}` to see them all"


def _live_ledger_claims(root: Path, rels: list[str]) -> set[str]:
    """Repo-relative handoff paths among `rels` whose claim-ledger entry (keyed by basename) has a
    live holder, resolved at the record's own path."""
    from coordinator_core.git import repo_root as repo_root_seam

    common = repo_root_seam.git_common_dir(str(root))
    if not common:
        return set()
    try:
        present = set(os.listdir(hub_for_common(Path(common)) / "handoff-claims"))
    except OSError:
        return set()
    contested = [rel for rel in rels if rel.rsplit("/", 1)[-1] in present]
    if not contested:
        return set()
    from coordinator_core.claim_state import resolve_claim_state

    return {
        rel
        for rel in contested
        if resolve_claim_state(root / rel, common_dir=Path(common)).source == "ledger"
    }


def _handoff_directives(root: Path, rows: list[_Handoff]) -> list[dict[str, Any]]:
    """REQ-W2: which handoffs are actionable now (`ready_to_fire`, `open`, no live ledger claim),
    newest first. REQ-W3: which wait on a gate (`awaiting_gate`, `open`), newest first, then the
    subset older than 6 days under a separator. Each section caps at 15 on its own."""
    out: list[dict[str, Any]] = []
    ready = [r for r in rows if r.status == "open" and r.state == "ready_to_fire" and not r.consumed]
    gated = [r for r in rows if r.status == "open" and r.state == "awaiting_gate" and not r.consumed]

    if ready:
        claimed = _live_ledger_claims(root, [r.rel for r in ready])
        ready = sorted((r for r in ready if r.rel not in claimed), key=lambda r: r.created, reverse=True)
    if ready:
        command = "workday-start-handoff-triage ready"
        out.append(_directive("d-handoff-triage-ready", "workday-start-handoff-triage", ["ready"], _listing(ready, command, trailing_blank=True)))

    if gated:
        command = "workday-start-handoff-triage awaiting-gate"
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_GATE_STALE_DAYS)).strftime("%Y-%m-%d")
        stale = [r for r in gated if r.created and r.created < cutoff]
        detail = _listing(sorted(gated, key=lambda r: r.created, reverse=True), command, trailing_blank=False)
        if stale:
            detail += "\n--- awaiting_gate, older than 6d ---\n" + _listing(stale, command, trailing_blank=True)
        out.append(_directive("d-handoff-triage-awaiting-gate", "workday-start-handoff-triage", ["awaiting-gate"], detail))
    return out


def _unfired_directives(
    root: Path, index: baton_index.Index, now: Optional[datetime] = None
) -> list[dict[str, Any]]:
    """invariant: one line per unfired baton, never capped (PM ruling); the REQ-C12 byte bound excludes this directive."""
    found = baton_index.unfired(root, index, now or datetime.now(timezone.utc))
    if not found:
        return []
    session = resolve_current_session_id() or ""

    def authored_here(rel: str) -> bool:
        read = _read_frontmatter(str(root / rel)) if session else None
        return read is not None and _token(_raw(read[0], "authoring_session")) == session

    own = [u for u in found if authored_here(u.rel)]
    rest = [u for u in found if u not in own]
    lines = [
        f"- {'(yours) ' if u in own else ''}[{' '.join(truncate_external_text(u.title).split())}]({u.rel})"
        f" — reviewed and ready, unfired since {u.first_ready_at or u.created}; plan {u.plan}"
        f"{'; OVERDUE for the Group EM page' if u.overdue else ''}"
        for u in own + rest
    ]
    return [
        _directive("d-unfired-reviewed-batons", "workday-start-handoff-triage", ["ready"], "\n".join(lines))
    ]


# ---------------------------------------------------------------------------
# Plans: REQ-W4 (orphan tiers).
# ---------------------------------------------------------------------------


def _is_plan_sidecar(name: str, names: frozenset[str]) -> bool:
    if name.endswith(_PLAN_SIDECAR_SUFFIXES):
        return True
    parts = name[: -len(".md")].split(".")
    return any(".".join(parts[:i]) + ".md" in names for i in range(1, len(parts)))


def _plan_created(token: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat(token.strip()) if token else None
    except ValueError:
        return None


def _plan_directives(
    root: Path, handoffs: list[_Handoff], today: date, index: Optional[baton_index.Index] = None
) -> list[dict[str, Any]]:
    """REQ-W4: the tiered orphan census over `docs/plans` and its month folders — P1 authorized
    orphans one line each, the P3 parked count, the legacy-unjoinable count, and
    unrecognized-status plans. A plan is owned when an `open`/`claimed` handoff carries its
    `deliverable_id`. A plan the index reads as terminal is skipped unread.
    """
    index = index if index is not None else baton_index.load(root)
    owners = {h.deliverable for h in handoffs if h.owns_plan and h.deliverable}

    authorized: list[tuple[str, str]] = []
    unrecognized: list[tuple[str, Optional[str]]] = []
    parked = legacy = 0

    for rel in sorted(index.plans):
        row = index.plans[rel]
        status = row.status
        if status in PLAN_ORPHAN_TERMINAL_STATUS:
            continue
        if status not in _KNOWN_NON_TERMINAL_PLAN_STATUSES:
            unrecognized.append((rel, status))
        if row.deliverable_id and row.deliverable_id in owners:
            continue
        created = _plan_created(row.created or None)
        if created is not None and created < _CARRY_OBSERVABILITY_FIX_LANDED_ON:
            legacy += 1
            continue
        authority = row.authorized_by
        if authority not in ("", "null"):
            authorized.append((rel, authority))
            continue
        if ((today - created).days if created is not None else _ORPHAN_AGE_DAYS) >= _ORPHAN_AGE_DAYS:
            parked += 1

    out: list[dict[str, Any]] = []
    tiers = [
        f"P1 authorized_orphan: {rel} (execution_authorized_by={truncate_external_text(by)})"
        for rel, by in authorized[:_LIST_CAP]
    ]
    if len(authorized) > _LIST_CAP:
        tiers.append(f"P1 authorized_orphan: +{len(authorized) - _LIST_CAP} more")
    if parked:
        tiers.append(f"P3 parked: {parked} unowned plan(s), no authorization, age >= {_ORPHAN_AGE_DAYS}d")
    if legacy:
        tiers.append(
            f"legacy_unjoinable: {legacy} plan(s) predate the carry-observability fix — "
            "unjoinable, excluded from P1/P3"
        )
    for rel, status in unrecognized[:_UNRECOGNIZED_STATUS_LINE_CAP]:
        tiers.append(f"unrecognized_status: {rel} (status={truncate_external_text(str(status))!r})")
    if len(unrecognized) > _UNRECOGNIZED_STATUS_LINE_CAP:
        tiers.append(f"unrecognized_status: +{len(unrecognized) - _UNRECOGNIZED_STATUS_LINE_CAP} more")
    if tiers:
        out.append(_directive("d-plan-orphan-tiers", "list-orphaned-plans", [], "\n".join(tiers)))
    return out


# ---------------------------------------------------------------------------
# Environment: REQ-W5 (effort and model drift), REQ-W8 (RAG state).
# ---------------------------------------------------------------------------


def _read_effort(path: Path) -> Optional[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("effortLevel") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def _resolve_effort(proj: Path, user_claude: Path) -> tuple[Optional[str], Optional[Path]]:
    """The first settings file, in the harness's precedence order, that pins an effort."""
    for candidate in (
        proj / ".claude" / "settings.local.json",
        proj / ".claude" / "settings.json",
        user_claude / "settings.local.json",
        user_claude / "settings.json",
    ):
        value = _read_effort(candidate)
        if value:
            return value, candidate
    return None, None


def _transcript_path(user_claude: Path, session_id: str, proj: Path) -> Optional[Path]:
    """The session transcript: the harness's own project directory for `proj` first, then one
    stat per project directory."""
    if not session_id:
        return None
    projects = user_claude / "projects"
    name = f"{session_id}.jsonl"
    direct = projects / re.sub(r"[^A-Za-z0-9]", "-", str(proj)) / name
    if direct.is_file():
        return direct
    try:
        with os.scandir(projects) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                candidate = Path(entry.path) / name
                if entry.is_dir() and candidate.is_file():
                    return candidate
    except OSError:
        return None
    flat = projects / name
    return flat if flat.is_file() else None


def _latest_model(path: Path) -> str:
    """The last `"model"` value in the transcript, read from the tail and widened only when the
    tail holds none."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            window = 1 << 18
            while True:
                fh.seek(max(0, size - window))
                found = _MODEL_RE.findall(fh.read().decode("utf-8", "replace"))
                if found:
                    return found[-1]
                if window >= size:
                    return ""
                window <<= 2
    except OSError:
        return ""


def _em_environment_points(env: dict[str, str]) -> list[dict[str, Any]]:
    """REQ-W5: is the EM's effort pinned to medium, and is the session model Opus?

    Each drift is one reportable judgment point; a clean environment emits nothing. Reads the
    harness environment (settings files, session transcript), never the target repo.
    """
    home = env.get("HOME") or env.get("USERPROFILE") or ""
    user_claude = Path(home) / ".claude" if home else Path(".claude")
    proj = Path(env.get("CLAUDE_PROJECT_DIR") or env.get("PWD") or os.getcwd())
    points: list[dict[str, Any]] = []

    effort, source = _resolve_effort(proj, user_claude)
    if effort != _EXPECTED_EFFORT:
        if effort is None:
            question = f"EM effort is not pinned in any settings file; pin it to {_EXPECTED_EFFORT}?"
            evidence = "no effortLevel in project-local, project, user-local or user settings"
        else:
            question = f"EM effort is pinned to {effort!r}, not {_EXPECTED_EFFORT}; switch it back?"
            evidence = f"effortLevel={effort!r} in {source}"
        points.append(
            build_judgment_point(
                {
                    "disposition": "pin",
                    "rationale": f"an unpinned or raised effort silently inflates cost; {_EXPECTED_EFFORT} is the EM default",
                },
                id="j-em-env-effort",
                question=question,
                dispositions=[build_disposition("pin"), build_disposition("leave")],
                evidence=evidence,
                reason="recommendation-forbidden",
                reportable=True,
            )
        )

    transcript = _transcript_path(user_claude, env.get("CLAUDE_CODE_SESSION_ID", ""), proj)
    model = _latest_model(transcript) if transcript else ""
    if model and "opus" not in model:
        points.append(
            build_judgment_point(
                {
                    "disposition": "switch",
                    "rationale": "EM work runs on Opus; a different model drifts judgment quality",
                },
                id="j-em-env-model",
                question=f"Session transcript shows model {model!r}, not Opus; switch back?",
                dispositions=[build_disposition("switch"), build_disposition("leave")],
                evidence=f"latest model in the session transcript: {model}",
                reason="recommendation-forbidden",
                reportable=True,
            )
        )
    return points


def _rag_directive() -> list[dict[str, Any]]:
    """REQ-W8: is the example-retrieval-repo state stale or unknown (author machine profile only)?"""
    from coordinator_core.ops.check_rag_state import check_rag_state

    state, _ = check_rag_state()
    if state not in ("stale", "unknown"):
        return []
    return [
        _directive(
            "d-rag-staleness-regen",
            "generate-repomap",
            [],
            f"example-retrieval-repo state={state!r} — regenerate repomap. `generate-repomap` regenerates "
            "the repomap only; it is not a substitute for the full `/update-docs` skill.",
        )
    ]


# ---------------------------------------------------------------------------
# Addon health: REQ-W6.
# ---------------------------------------------------------------------------


def _addon_roots() -> tuple[Path, Path, Optional[Path], Optional[Path]]:
    """`(plugins, consumer, settings-home plugins, settings-home consumer)` sentinel roots. An
    explicit override replaces its lane entirely, settings-home mirror included."""
    from coordinator_core._settings_home import settings_home

    plugins_override = os.environ.get("COORDINATOR_PLUGINS_ROOT")
    consumer_override = os.environ.get("COORDINATOR_CONSUMER_HEALTH_ROOT")
    claude_home = Path(os.environ.get("CLAUDE_HOME") or str(Path.home())) / ".claude"
    sh = settings_home()
    return (
        Path(plugins_override) if plugins_override else claude_home / "plugins",
        Path(consumer_override) if consumer_override else claude_home,
        None if plugins_override else sh / "plugins",
        None if consumer_override else sh,
    )


def _sentinel_dirs(root: Optional[Path], *, skip_backups: bool) -> list[Path]:
    """Directories under `root` holding a sentinel, in name order."""
    if root is None:
        return []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [
        root / n
        for n in names
        if not (skip_backups and _BACKUP_DIR_RE.match(n)) and (root / n / _SENTINEL_REL).is_file()
    ]


def _verdict_lines() -> list[str]:
    plugins, consumer, sh_plugins, sh_consumer = _addon_roots()
    sh_plugin_dirs = _sentinel_dirs(sh_plugins, skip_backups=True)
    sh_consumer_dirs = _sentinel_dirs(sh_consumer, skip_backups=False)
    sh_plugin_names = {d.name for d in sh_plugin_dirs}
    sh_consumer_names = {d.name for d in sh_consumer_dirs}
    ordered = (
        [d for d in _sentinel_dirs(plugins, skip_backups=True) if d.name not in sh_plugin_names]
        + [d for d in _sentinel_dirs(consumer, skip_backups=False) if d.name not in sh_consumer_names]
        + sh_plugin_dirs
        + sh_consumer_dirs
    )
    lines: list[str] = []
    for plugin_dir in ordered:
        sentinel = plugin_dir / _SENTINEL_REL
        plugin = plugin_dir.name
        try:
            data = json.loads(sentinel.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a malformed sentinel is one finding, not a crash
            continue
        verdict = str(data.get("verdict", "") or "")
        hint = str(data.get("hint", "") or "")
        plugin = str(data.get("plugin", "") or "") or plugin
        probes = ",".join(data.get("red_probes") or [])

        if verdict == "RED":
            hint_clause = f" — {hint}." if hint else ""
            probe_clause = f" ({probes})" if probes else ""
            lines.append(f"[health] {plugin}: doctor RED{probe_clause}{hint_clause} Run /{plugin}:doctor for details.")
    return lines


def _addon_health_directives() -> list[dict[str, Any]]:
    """REQ-W6: is any installed addon, or the coordinator doctor, red?

    One directive per report line, naming `scan-addon-health --red-only`. Reads the
    sentinel files directly.
    """
    return [
        _directive(f"d-addon-health-{i}", "scan-addon-health", ["--red-only"], line)
        for i, line in enumerate(_verdict_lines(), 1)
    ]


# ---------------------------------------------------------------------------
# Cross-repo memos: REQ-W7.
# ---------------------------------------------------------------------------


def _memo_fields(path: str) -> dict[str, str]:
    read = _read_frontmatter(path)
    if read is None or not read[1]:
        return {}
    fields: dict[str, str] = {}
    for line in read[0].decode("utf-8", "replace").splitlines():
        match = _MEMO_LINE_RE.match(line)
        if match:
            v = match.group(2).strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            fields[match.group(1)] = v
    return fields


def _memo_points(root: Path) -> list[dict[str, Any]]:
    """REQ-W7: which inbound cross-repo memos await action?

    One judgment point per `open`/`in_progress` memo dated after the cutover, action-required
    before fyi and most recent first within a band, capped at 15 with one overflow point.
    Absent when the `cross_repo_memos` feature is off or the inbox is absent.
    """
    from coordinator_core.machine_profile import feature_enabled
    from coordinator_core.memo_corpus import memo_corpus_root

    if not feature_enabled("cross_repo_memos"):
        return []
    inbox = Path(memo_corpus_root(str(root))) / "inbox"
    try:
        names = sorted(os.listdir(inbox))
    except OSError:
        return []
    entries: list[tuple[str, str, str]] = []
    for name in names:
        if not name.endswith(".md"):
            continue
        fm = _memo_fields(str(inbox / name))
        status = fm.get("status", "").strip()
        created = fm.get("created", "").strip()
        if status not in ("open", "in_progress") or (created and created <= _MEMO_CUTOFF_DATE):
            continue
        kind = fm.get("kind", "ask").strip() or "ask"
        title = fm.get("title", "").strip().replace("|", "–")
        if status == "in_progress":
            who = fm.get("picked_up_by", "").strip().replace("|", "–") or "unknown"
            title = f"{title} [CLAIMED by {who}]"
        band = "1" if kind == "fyi" else "0"
        entries.append((band, created, f"{band}|{created}|{fm.get('from', '').strip()}|{title}|{kind}"))
    entries.sort(key=lambda e: e[2])
    entries.sort(key=lambda e: e[1], reverse=True)
    entries.sort(key=lambda e: e[0])

    points = [
        build_judgment_point(
            None,
            id=f"j-memo-{i}",
            question=f"Inbound cross-repo memo pending action: {line}",
            dispositions=[
                build_disposition("accept"),
                build_disposition("decline"),
                build_disposition("surface_to_pm"),
            ],
            evidence=f"{line} | reason: {_MEMO_REASON}",
            reason="recommendation-forbidden",
        )
        for i, (_, _, line) in enumerate(entries, 1)
    ]
    return cap_judgment_points(
        points,
        cap=_MEMO_CAP,
        overflow_id="j-overflow-memo",
        item_label="inbound memos",
        list_command="workday-start-cross-repo-memo-surface",
    )


# ---------------------------------------------------------------------------
# Agent worktrees: REQ-W9.
# ---------------------------------------------------------------------------


def _active_branch(root: Path) -> str:
    """The checked-out branch name, read from HEAD. Empty when detached or unresolvable."""
    dot_git = root / ".git"
    try:
        if dot_git.is_file():
            pointer = dot_git.read_text(encoding="utf-8").strip()
            head_dir = Path(pointer[len("gitdir:"):].strip()) if pointer.startswith("gitdir:") else None
        else:
            head_dir = dot_git
        head = (head_dir / "HEAD").read_text(encoding="utf-8").strip() if head_dir else ""
    except OSError:
        return ""
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else ""


def _agent_worktrees(root: Path) -> list[str]:
    """Paths of the repo's agent worktrees, from the admin directory git keeps per linked
    worktree. No agent worktree means no spawn."""
    from coordinator_core.git import repo_root as repo_root_seam

    common = repo_root_seam.git_common_dir(str(root))
    if not common:
        return []
    admin = Path(common) / "worktrees"
    try:
        names = sorted(os.listdir(admin))
    except OSError:
        return []
    found = []
    for name in names:
        try:
            gitdir = (admin / name / "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        path = gitdir.replace("\\", "/")
        if path.endswith("/.git"):
            path = path[: -len("/.git")]
        if _AGENT_WORKTREE_MARKER in path:
            found.append(path)
    return found


def _git_lines(path: str, *args: str) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", path, *args],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line for line in proc.stdout.splitlines() if line] if proc.returncode == 0 else []


def _porcelain_path(line: str) -> str:
    return (line[3:] if len(line) >= 3 and line[2] == " " else line[2:]).strip('"')


def _classify_worktree(path: str, compare_ref: str) -> tuple[str, int, int]:
    """`(state, commits_ahead, dirty_count)`. Two spawns, each needed to tell a reapable worktree
    from one a human must look at: the commit count against the active branch, and the porcelain
    status."""
    counted = _git_lines(path, "rev-list", "--count", f"{compare_ref}..HEAD") or ["0"]
    try:
        ahead = int(counted[0])
    except ValueError:
        ahead = 0
    dirty = _git_lines(path, "status", "--porcelain")
    benign = bool(dirty) and all(_porcelain_path(line) in _BENIGN_WORKTREE_PATHS for line in dirty)
    if dirty and benign and ahead == 0:
        return "dirty-benign", ahead, len(dirty)
    if dirty:
        return "dirty", ahead, len(dirty)
    return ("commits-clean" if ahead else "empty-clean"), ahead, 0


def _worktree_entries(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """REQ-W9: which agent-created worktrees of the target repo exist?

    A clean state (`empty-clean`, `dirty-benign`, `commits-clean`) becomes a reap directive;
    any other state a judgment point. Absent when the repo has no resolvable active branch or
    no agent worktree.
    """
    paths = _agent_worktrees(root)
    branch = _active_branch(root) if paths else ""
    if not paths or not branch:
        return [], []
    directives: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []
    for path in paths:
        if not Path(path).is_dir():
            continue
        state, ahead, dirty = _classify_worktree(path, branch)
        if state != "dirty":
            directives.append(
                _directive(
                    f"d-worktree-reap-{len(directives) + 1}",
                    "agent-worktree-sweep",
                    ["--reap"],
                    f"agent worktree {path} is {state} ({ahead} commit(s) ahead of {branch}, {dirty} dirty file(s)).",
                )
            )
        else:
            points.append(
                build_judgment_point(
                    None,
                    id=f"j-worktree-dirty-{len(points) + 1}",
                    question=(
                        f"Agent worktree {path} has uncommitted changes ({dirty} dirty file(s), "
                        f"{ahead} commit(s) ahead of {branch}); who handles it?"
                    ),
                    dispositions=[build_disposition("pm_reviews_manually"), build_disposition("leave_for_now")],
                    evidence=f"{dirty} dirty file(s) outside the benign allowlist",
                    reason="recommendation-forbidden",
                )
            )
    return directives, points


# ---------------------------------------------------------------------------
# The family seam.
# ---------------------------------------------------------------------------


def _guarded(probe: str, fn: Callable[[], Any], default: Any) -> Any:
    """One probe failing must not silence its siblings: one stderr line, the probe's entries absent."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        print(f"orient-assemble: work/{probe}: {type(exc).__name__}", file=sys.stderr)
        return default


_UNLANDED_NAMED = 10


def _unlanded_points(root: Path) -> list[dict[str, Any]]:
    """One point listing PM asks whose newest run ended with no landed commit and no live successor.

    Names at most `_UNLANDED_NAMED` asks, newest first, plus the total; empty when the ledger is.
    """
    from coordinator_core.ops.dispatch_emit import unlanded_ask_ledger

    asks = unlanded_ask_ledger.open_asks(root)
    if not asks:
        return []
    asks = sorted(asks, key=lambda e: e["ended"], reverse=True)
    lines = []
    for e in asks[:_UNLANDED_NAMED]:
        cause = str(e.get("cause", "")).replace("|", "–")
        call = str(e.get("call", "")).replace("|", "–")
        lines.append(f"{e.get('run', e['stem'])} ({cause}) resume: {call}")
    total = len(asks)
    more = f" (+{total - _UNLANDED_NAMED} more not shown)" if total > _UNLANDED_NAMED else ""
    detail = "; ".join(lines)
    return [
        build_judgment_point(
            None,
            id="j-unlanded-asks",
            question=f"{total} PM ask(s) ended with no landed commit and no live run: resume or close each.",
            dispositions=[
                build_disposition("accept"),
                build_disposition("decline"),
                build_disposition("surface_to_pm"),
            ],
            evidence=f"{detail}{more}",
            reason="recommendation-forbidden",
        )
    ]


def _register_stall_points(root: Path) -> list[dict[str, Any]]:
    """Week only: the requirement-register stall point, empty when nothing has stalled."""
    from coordinator_core.ops.requirement_register import stall_judgment_point, stall_report

    point = stall_judgment_point(stall_report(root, date.today()), id="j-requirement-register-stall")
    return [point] if point else []


def collect(cadence: str, *, repo_root: Path) -> ReaderResult:
    root = Path(repo_root)
    directives: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []

    directives += _guarded("addon-health", _addon_health_directives, [])
    directives += _guarded("rag-staleness", _rag_directive, [])
    index = _guarded("baton-index", lambda: baton_index.load(root), None)
    handoffs = _guarded("handoffs", lambda: _scan_handoffs(root, index), [])
    if index is not None:
        directives += _guarded("unfired-batons", lambda: _unfired_directives(root, index), [])
    directives += _guarded("plans", lambda: _plan_directives(root, handoffs, date.today(), index), [])
    directives += _guarded("handoff-triage", lambda: _handoff_directives(root, handoffs), [])
    reap, dirty_points = _guarded("worktrees", lambda: _worktree_entries(root), ([], []))
    directives += reap

    points += _guarded("em-environment", lambda: _em_environment_points(dict(os.environ)), [])
    points += _guarded("unlanded-asks", lambda: _unlanded_points(root), [])
    if cadence != "session":
        points += _guarded("memos", lambda: _memo_points(root), [])
        points += _guarded("register-stall", lambda: _register_stall_points(root), [])
    return ReaderResult(directives=directives, judgment_points=points + dirty_points)
