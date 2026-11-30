"""
coordinator_core.ops.review_findings_ledger — the reviewer-applies-own-findings
ledger op (retires `append_integrator_dispositions` / `fan_out_integrator`;
Coordinator-content-repo docs/plans/2026-09-26-retire-review-integrator.md, row M2).

Purpose: the review-integrator agent is retired. A reviewer now applies every
finding it logs directly to the reviewed artifact, then records one row per
finding in its own sidecar under a `## Findings Ledger` heading (a fenced
```json array). This module is the sole engine surface for that record:

  - `verify --sidecar <p>`: confirm the ledger's row count equals the
    reviewer's declared findings count, confirm each row's evidence
    (`applied` rows: `after` present in `file` now, `before` present at a
    recorded baseline and absent now; `em-rejected` rows: a non-empty
    `reason`; `suspended` rows: refused unless the sidecar frontmatter
    carries `verdict: REJECTED` or `verdict: PIVOT`; `handed-to-em` rows:
    accepted under any verdict, counted apart),
    and stamp `findings_ledger:` frontmatter plus `verified: true` per row on
    success.
  - `reject --sidecar <p> --finding <id> --reason <text>`: EM-only (denied to
    subagents by `bash_guards.block_subagent_findings_reject`, M3). Restores
    `before` over `after` in the target file, marks the row `em-rejected`.
  - `targets --add <path> [<path> ...]`: EM-only. Registers the review target
    set a confined reviewer may write to
    (`.coordinator-local/coordinator-sessions/<session_id>/review-targets.txt`),
    read by the re-scoped `write_guards.block_confined_agent_write` (M1).
    `--session-id` defaults from the hook-provided session-id env
    (`resolve_session_id`'s own precedence) when omitted.
    `--agent-key <agent id|provision key>` writes `review-targets.<key>.txt`
    instead: that dispatch is then confined to its own set alone.

`read_ledger(path)` is the public read-only view (stamp presence + rows) for
callers that must not stamp, such as `plan.readiness_verdict`.

Zero git spawns. All comparisons are in-process and CRLF-normalized.

Negative-spec:
  - Does NOT adjudicate a reviewer-vs-reviewer contest. A later reviewer's
    edit that removes an earlier row's recorded `after` is not detected by
    `verify` re-deriving evidence for that row a second time — the EM reads
    each ledger directly; no adjudication lane is added here.
  - Does NOT touch `state/review-trail/*.json` — a separate ledger.
  - Does NOT check that a finding landed in the RIGHT place, only that the
    claimed text transition actually happened.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.session.claimed_write import replace_text

# Generator-provenance declaration (coordinator_core/ops/generator_census). `verify`/`reject`
# mutate whichever sidecar and reviewed-artifact file the caller names; the
# set is data-dependent, never a fixed artifact.
MUTATES = [".coordinator-local/subagent-share/**/*.md", "**/*"]

_LEDGER_HEADING = "## Findings Ledger"
_FINDINGS_HEADING = "## Findings"
_EXIT_INTERVIEW_HEADING = "## Exit interview"

_STATUS_APPLIED = "applied"
_STATUS_EM_REJECTED = "em-rejected"
_STATUS_SUSPENDED = "suspended"
#: Sidecar-frontmatter `verdict:` values under which `verify` accepts `suspended` rows.
_SUSPENDING_VERDICTS = frozenset({"REJECTED", "PIVOT"})
#: A ruling-only reviewer's finding the EM takes custody of; needs no premise verdict.
_STATUS_HANDED_TO_EM = "handed-to-em"
_VALID_STATUSES = (_STATUS_APPLIED, _STATUS_EM_REJECTED, _STATUS_SUSPENDED, _STATUS_HANDED_TO_EM)
_OUT_OF_ASK_STATUSES = ("open", "applied", "em_rejected", _STATUS_EM_REJECTED)

#: Refusals kept from `append_integrator_dispositions` (§ Contract, M2): this
#: op's `verify`/`reject` may only ever target a real, still-open reviewer
#: findings sidecar — never an arbitrary file, never the caller's own
#: run-report. Membership mirrors that module's own re-derivation exactly
#: (coordinator-content-repo `subagent-sandbox-policy.yaml` `report_type_map:` rows routed
#: to the `review-findings`/`staff-eng-review` templates); ported rather than
#: re-derived, since the underlying policy file has not moved.
_REVIEWER_AGENT_TYPES = frozenset(
    {
        "coordinator:code-reviewer",
        "coordinator:code-reviewer-weekly",
        "coordinator:plan-coverage-checker",
        "coordinator:parallel-review-synthesizer",
        "coordinator:security-audit-worker",
        "coordinator:dep-cve-auditor",
        "coordinator:test-evidence-parser",
        "coordinator:staff-eng",
        "coordinator:staff-data-sci",
        "coordinator:senior-front-end",
        "coordinator:staff-ux",
        "coordinator:vp-product",
        "coordinator:eng-director",
        "coordinator:overengineering-reviewer",
        "coordinator:apm",
        "coordinator:premise-checker",
        "coordinator:falsifier-integrity-reviewer",
        "coordinator:subtractive-adjudicator",
        "coordinator:blitz-em",
        "coordinator:plan-reviewer",
    }
)

#: `coordinator-doc-new --type review-findings`'s self-persist fallback
#: stamps this literal into `agent_type:` — a doc-TYPE token, not an agent
#: identity. Ported from `append_integrator_dispositions._REVIEWER_DOC_TYPE_TOKENS`.
_REVIEWER_DOC_TYPE_TOKENS = frozenset({"review-findings"})

#: Plugin-domain reviewers (`game-dev:staff-game-dev`): any non-`coordinator`
#: plugin namespace with a `staff-*` agent. `coordinator:*` stays enumerated.
_PLUGIN_DOMAIN_REVIEWER_RE = re.compile(r"^(?!coordinator:)[a-z0-9][a-z0-9-]*:staff-[a-z0-9-]+$")

_AGENT_TYPE_RE = re.compile(r"^agent_type:[ \t]*(.*)$")

_FENCE_DELIM_RE = re.compile(r"(?m)^```[A-Za-z0-9_-]*[ \t]*\r?$")


class LedgerError(ValueError):
    """Raised for every fail-loud validation failure in this module."""


def _normalize_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_path(value: str) -> str:
    normalized = value.replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def _ledger_plan_files(rows: List[Dict[str, Any]]) -> List[str]:
    return sorted(
        {
            _normalize_path(str(row.get("file") or ""))
            for row in rows
            if _normalize_path(str(row.get("file") or "")).startswith("docs/plans/")
            and str(row.get("file") or "").endswith(".md")
        }
    )


def _reviewed_plan_read_conflicts(rows: List[Dict[str, Any]], repo_root: Path) -> List[str]:
    """A failure line for every targeted plan whose spine names a path in both
    `reads_at_head` and `consumes`/`reads` -- the row `dispatch.emit` refuses,
    caught here before the restamp is owed. Any other spine defect is silent."""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        ContradictoryReadDeclarationError,
        read_spine,
    )

    errors: List[str] = []
    for plan_rel in _ledger_plan_files(rows):
        plan_path = repo_root / plan_rel
        if not plan_path.is_file():
            continue
        try:
            read_spine(plan_path)
        except ContradictoryReadDeclarationError as exc:
            errors.append(f"{plan_rel}: {exc} -- dispatch.emit refuses; verify refuses until fixed")
        except Exception:  # noqa: BLE001 - only the contradiction is this check's to report
            continue
    return errors


def _reviewed_plan_parse_errors(rows: List[Dict[str, Any]], repo_root: Path) -> List[str]:
    """A parse error, with the parser's own line/column, for every
    `docs/plans/*.md` this ledger's rows touch whose frontmatter no longer
    parses -- `[]` when every one parses (the overwhelmingly common case,
    including no plan rows at all).

    F24b (gh-klabauter#71): the review-integrator that used to re-YAML-parse
    a plan after every write is retired (this op's own module docstring),
    so nothing else re-checks a plan a reviewer just edited. `verify` is the
    review-complete signal (`_fire_stamp_reviewed_for_plans` stamps `status:
    reviewed` right after a clean verify) -- refusing HERE, before that
    stamp, is the one remaining place that catches a reviewer's edit having
    broken the plan's own frontmatter, rather than certifying review-complete
    over a document nothing can read frontmatter off any more.

    Same plan-selection rule `_fire_stamp_reviewed_for_plans` uses (`file`
    normalized, `docs/plans/` prefix, `.md` suffix) -- restated rather than
    shared because that function reads `new_rows` (post-stamp) and this one
    must run BEFORE any row is stamped, over the rows as read from disk.
    """
    from coordinator_core.frontmatter.primitives import split_frontmatter

    import yaml

    plans = _ledger_plan_files(rows)
    errors: List[str] = []
    for plan_rel in plans:
        plan_path = repo_root / plan_rel
        if not plan_path.is_file():
            continue
        try:
            plan_text = plan_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        split = split_frontmatter(plan_text)
        if split is None:
            continue
        try:
            yaml.safe_load(split.fm_text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            location = f"line {mark.line + 1}, column {mark.column + 1}" if mark else "unknown location"
            problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
            errors.append(
                f"{plan_rel}: frontmatter no longer parses ({location}: {problem}) -- "
                "verify refuses until it is repaired"
            )
    return errors


def _find_heading(text: str, heading: str) -> Optional[int]:
    """Index of `heading` where it occurs as a REAL ATX heading line, or None.

    Line-anchored, exact — a prose mention of the heading (common in this
    module's own docs) must never be read as the real boundary."""
    match = re.search(rf"(?m)^{re.escape(heading)}[ \t]*$", text)
    return match.start() if match is not None else None


def _find_findings_heading(text: str) -> Optional[Tuple[int, int]]:
    """`(start, end_of_heading_line)` of the reviewer's `## Findings` heading,
    tolerating a qualifier after the word (`## Findings (3 blocking)`,
    `## Findings table (plan order)`) — ported from
    `append_integrator_dispositions._find_findings_heading` (same rationale:
    the premise-check pass's own heading wording)."""
    match = re.search(rf"(?m)^{re.escape(_FINDINGS_HEADING)}\b[^\n]*$", text)
    return (match.start(), match.end()) if match is not None else None


def _extract_findings_section(text: str) -> Optional[str]:
    """Body of the `## Findings` section, ending at whichever of
    `## Exit interview`, `## Findings Ledger`, or end-of-document comes
    first. Returns None if the heading is absent."""
    span = _find_findings_heading(text)
    if span is None:
        return None
    rest = text[span[1]:]
    end = len(rest)
    for boundary in (_EXIT_INTERVIEW_HEADING, _LEDGER_HEADING):
        idx = _find_heading(rest, boundary)
        if idx is not None and idx < end:
            end = idx
    return rest[:end]


def _iter_fenced_blocks(text: str):
    """Yield the body of every CONSECUTIVE pair of fence-delimiter lines, in
    document order — ported from `append_integrator_dispositions._iter_fenced_blocks`."""
    delimiters = list(_FENCE_DELIM_RE.finditer(text))
    for opening, closing in zip(delimiters, delimiters[1:]):
        body_start = opening.end()
        if body_start < len(text) and text[body_start] == "\n":
            body_start += 1
        body = text[body_start:closing.start()]
        if body.endswith("\n"):
            body = body[:-1]
        if body.endswith("\r"):
            body = body[:-1]
        yield body


def _iter_json_findings_payloads(text: str):
    for body in _iter_fenced_blocks(text):
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("findings"), list):
            yield parsed["findings"]
        elif isinstance(parsed, list):
            # A bare top-level array under an envelope-less block (some
            # personas emit the array directly, with no wrapping object).
            yield parsed


def _declared_findings_count(text: str) -> Optional[int]:
    """The reviewer's own declared findings count: the union of every
    fenced JSON findings array, or (absent one) the number of
    `### Finding N` sub-headings inside the `## Findings` section, or
    (absent both) `None` — meaning nothing to check the ledger against, and
    `verify` trusts the ledger's own row count in that case."""
    # Scoped to the reviewer's OWN `## Findings` section only — the ledger's
    # own fenced ```json array (a list of ROWS, not findings) sits later in
    # the same document and must never be mistaken for a findings payload.
    section = _extract_findings_section(text)
    total = 0
    saw_json = False
    if section is not None:
        for findings in _iter_json_findings_payloads(section):
            saw_json = True
            total += len(findings)
    if saw_json:
        return total

    if section is not None:
        subheadings = re.findall(r"(?m)^###\s+Finding\b", section)
        if subheadings:
            return len(subheadings)
    return None


def _frontmatter_bounds(text: str) -> Optional[Tuple[int, int]]:
    """`(body_start, body_end)` of the frontmatter block, `body_end` at the
    closing `---` line's own offset (an insert there lands at column zero)."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != "---":
        return None
    start = len(lines[0])
    offset = start
    for line in lines[1:]:
        if line.rstrip() == "---":
            return (start, offset)
        offset += len(line)
    return None


def _extract_frontmatter_key(head: str, key: str) -> Optional[str]:
    match = re.search(rf"(?m)^{re.escape(key)}:[ \t]*(.*)$", head)
    return match.group(1).strip() if match else None


def _extract_baseline_sha256_block(head: str) -> Dict[str, str]:
    """Parse the `baseline_sha256:` frontmatter mapping (one `  <file>: <hex>`
    line per touched file, stamped at dispatch time — before this op ever
    runs). Returns {} when the key is absent or empty."""
    match = re.search(r"(?m)^baseline_sha256:[ \t]*$", head)
    if match is None:
        return {}
    out: Dict[str, str] = {}
    pos = match.end() + 1 if match.end() < len(head) else len(head)
    line_re = re.compile(r'^[ \t]+["\']?([^"\':]+)["\']?:[ \t]*["\']?([0-9a-fA-F]{64})["\']?[ \t]*$')
    while pos < len(head):
        next_end = head.find("\n", pos)
        segment = head[pos:] if next_end == -1 else head[pos:next_end]
        m2 = line_re.match(segment)
        if m2 is None:
            break
        out[_normalize_path(m2.group(1).strip())] = m2.group(2).lower()
        pos = len(head) if next_end == -1 else next_end + 1
    return out


def _sha256(text: str) -> str:
    return hashlib.sha256(_normalize_crlf(text).encode("utf-8")).hexdigest()


def _ledger_span(text: str) -> Optional[Tuple[int, int, int, int]]:
    """`(heading_start, fence_open_end, fence_body_start, fence_body_end)` of
    the first fenced block following `## Findings Ledger`, or None."""
    heading_idx = _find_heading(text, _LEDGER_HEADING)
    if heading_idx is None:
        return None
    rest = text[heading_idx:]
    delimiters = list(_FENCE_DELIM_RE.finditer(rest))
    for opening, closing in zip(delimiters, delimiters[1:]):
        body_start = opening.end()
        if body_start < len(rest) and rest[body_start] == "\n":
            body_start += 1
        return (
            heading_idx,
            heading_idx + opening.start(),
            heading_idx + body_start,
            heading_idx + closing.start(),
        )
    return None


def _parse_ledger_rows(text: str) -> Optional[List[Dict[str, Any]]]:
    span = _ledger_span(text)
    if span is None:
        return None
    _h, _fo, body_start, body_end = span
    body = text[body_start:body_end]
    if body.endswith("\n"):
        body = body[:-1]
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, ValueError) as exc:
        raise LedgerError(f"`{_LEDGER_HEADING}` fenced block is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list):
        raise LedgerError(f"`{_LEDGER_HEADING}` fenced block must be a JSON array of rows")
    for row in parsed:
        if not isinstance(row, dict):
            raise LedgerError(f"`{_LEDGER_HEADING}` row is not an object: {row!r}")
    return parsed


def _rewrite_ledger_rows(text: str, rows: List[Dict[str, Any]]) -> str:
    span = _ledger_span(text)
    if span is None:
        raise LedgerError(f"cannot rewrite ledger — no `{_LEDGER_HEADING}` block found")
    _h, _fo, body_start, body_end = span
    rendered = json.dumps(rows, indent=2)
    return text[:body_start] + rendered + "\n" + text[body_end:]


def _stamp_frontmatter_key(text: str, key: str, value: str) -> str:
    """Replace an existing top-level `key:` line, or insert one at column
    zero just before the closing `---`, leaving every other line untouched."""
    bounds = _frontmatter_bounds(text)
    if bounds is None:
        raise LedgerError("sidecar carries no `---` frontmatter block to stamp")
    start, end = bounds
    head, rest = text[:end], text[end:]
    key_re = re.compile(rf"(?m)^{re.escape(key)}:.*$")
    if key_re.search(head[start:]):
        head = head[:start] + key_re.sub(lambda _m: f"{key}: {value}", head[start:], count=1)
    else:
        head = head + f"{key}: {value}\n"
    return head + rest


def _extract_frontmatter_agent_type(text: str) -> str:
    bounds = _frontmatter_bounds(text)
    if bounds is None:
        return ""
    head = text[: bounds[1]]
    for line in head.splitlines():
        match = _AGENT_TYPE_RE.match(line.strip())
        if match:
            return match.group(1).strip()
    return ""


def _check_sidecar_scope(sidecar_path: Path, repo_root: Path, text: str) -> None:
    """Refusals kept from `append_integrator_dispositions` (§ Contract): the
    target must be a real, still-open reviewer findings sidecar under a
    `subagent-share` path segment, carrying a reviewer-family `agent_type`."""
    try:
        rel = sidecar_path.resolve().relative_to(repo_root.resolve())
        rel_normalized = _normalize_path(str(rel))
    except ValueError:
        rel_normalized = _normalize_path(str(sidecar_path))

    if not any(segment == "subagent-share" for segment in rel_normalized.split("/")):
        raise LedgerError(
            "target must live under <machinery_root>/subagent-share/<session_id>/ "
            f"(the reviewer's own provisioned sidecar) — got: {sidecar_path}"
        )

    agent_type = _extract_frontmatter_agent_type(text)
    if (
        agent_type not in _REVIEWER_AGENT_TYPES
        and agent_type not in _REVIEWER_DOC_TYPE_TOKENS
        and not _PLUGIN_DOMAIN_REVIEWER_RE.match(agent_type)
    ):
        accepted = sorted(_REVIEWER_AGENT_TYPES) + sorted(_REVIEWER_DOC_TYPE_TOKENS)
        raise LedgerError(
            f"target's frontmatter agent_type is {agent_type!r}, which is not one "
            f"of the values this tool acts on ({', '.join(accepted)}) — it only "
            "ever acts on a sidecar whose deliverable IS a finding set, never a "
            "run-report or your OWN sidecar."
        )


def _row_status(row: Dict[str, Any]) -> str:
    return row.get("status") or _STATUS_APPLIED


_LineRanges = Optional[List[Tuple[int, int]]]
RunDiff = Dict[str, _LineRanges]


def _run_diff_key(raw: str) -> str:
    path = _normalize_path(raw)
    while path.startswith("./"):
        path = path[2:]
    return path


def normalize_run_diff(source: Any) -> RunDiff:
    """A run diff as ``{posix path: line ranges or None}``. ``source`` is a mapping
    (``path -> [(start, end), ...]`` or ``None`` for "file changed, hunks unknown") or an
    iterable of paths. ``None`` ranges mean only the file is checked. Separators fold the
    way ``_normalize_path`` does; a leading ``./`` is dropped."""
    items = source.items() if isinstance(source, dict) else ((p, None) for p in source)
    out: RunDiff = {}
    for raw, ranges in items:
        if not isinstance(raw, str) or not raw.strip():
            continue
        path = _run_diff_key(raw.strip())
        out[path] = None if ranges is None else [(int(a), int(b)) for a, b in ranges]
    return out


def applied_row_in_run_diff(row: Dict[str, Any], run_diff: RunDiff) -> bool:
    """True when the run's diff carries an ``applied`` row's file and, where the row names an
    integer ``line`` and the diff holds hunk ranges for that file, a hunk covering it. A row
    with no ``file`` cites nothing and is unevidenced (False); the caller screens ``out_of_ask`` rows."""
    file_rel = row.get("file")
    if not file_rel:
        return False
    path = _run_diff_key(str(file_rel))
    if path not in run_diff:
        return False
    ranges = run_diff[path]
    line = row.get("line")
    if ranges is None or not isinstance(line, int) or isinstance(line, bool):
        return True
    return any(start <= line <= end for start, end in ranges)


def rows_not_in_run_diff(rows: List[Dict[str, Any]], run_diff: RunDiff) -> List[Dict[str, Any]]:
    """The ``applied`` rows (peer-hunk ``out_of_ask`` markers excluded) the run's diff does not
    carry, including rows citing no ``file``."""
    return [
        r for r in rows
        if _row_status(r) == _STATUS_APPLIED
        and r.get("out_of_ask") is not True
        and not applied_row_in_run_diff(r, run_diff)
    ]


def diff_evidenced_rows(rows: List[Dict[str, Any]], run_diff: RunDiff) -> List[Dict[str, Any]]:
    """The ``applied`` rows (``out_of_ask`` excluded) whose cited file/hunk the run's diff
    carries: the one source of the diff-evidenced applied count."""
    return [
        r for r in rows
        if _row_status(r) == _STATUS_APPLIED
        and r.get("out_of_ask") is not True
        and applied_row_in_run_diff(r, run_diff)
    ]


def read_ledger(sidecar_path: Path) -> Optional[Tuple[bool, List[Dict[str, Any]]]]:
    """Read-only view of a sidecar's ledger: `(stamped, rows)`, or None when the
    file is unreadable or carries no parseable ledger. `stamped` is True iff
    frontmatter carries a non-empty `findings_ledger:` key. Never writes."""
    try:
        text = _normalize_crlf(Path(sidecar_path).read_text(encoding="utf-8"))
        rows = _parse_ledger_rows(text)
    except (OSError, UnicodeDecodeError, LedgerError):
        return None
    if rows is None:
        return None
    bounds = _frontmatter_bounds(text)
    stamp = _extract_frontmatter_key(text[: bounds[1]], "findings_ledger") if bounds else None
    return bool(stamp), rows


class VerifyOutcome:
    def __init__(self, ok: bool, failures: Optional[List[str]] = None, stamp: Optional[Dict[str, Any]] = None) -> None:
        self.ok = ok
        self.failures = failures or []
        self.stamp = stamp or {}


def _verify_applied_row(
    row: Dict[str, Any], repo_root: Path, baseline_sha256: Dict[str, str]
) -> Optional[str]:
    """Returns an error string on failure, else None."""
    finding_id = row.get("id", "<unknown>")
    file_rel = row.get("file")
    if not file_rel:
        return f"{finding_id}: row carries no `file`"
    file_rel_norm = _normalize_path(str(file_rel))
    target = repo_root / file_rel_norm
    if not target.is_file():
        return f"{finding_id}: file not found on disk: {file_rel_norm}"
    current = _normalize_crlf(target.read_text(encoding="utf-8", errors="replace"))
    before = _normalize_crlf(str(row.get("before") or ""))
    after = _normalize_crlf(str(row.get("after") or ""))

    if not before and not after:
        return f"{finding_id}: both `before` and `after` are empty"

    baseline_hash = baseline_sha256.get(file_rel_norm)

    if not after:
        # Deletion: `before` must be non-empty, absent now, present at baseline.
        if before in current:
            return f"{finding_id}: `before` text is still present in {file_rel_norm} — deletion not applied"
        if baseline_hash is not None:
            # Weaker check for deletion (position of the removed span is not
            # recorded): the file must have actually changed since baseline.
            if _sha256(current) == baseline_hash:
                return (
                    f"{finding_id}: {file_rel_norm} hashes identical to its recorded baseline — "
                    "no edit landed"
                )
        return None

    if not before:
        # Insertion: `after` must be present now and must NOT have existed at
        # baseline (checked by absence-from-baseline-hash reconstruction: the
        # file with this occurrence of `after` removed must hash to baseline).
        if after not in current:
            return f"{finding_id}: `after` text not found in {file_rel_norm} — insertion not applied"
        if baseline_hash is not None:
            reconstructed = current.replace(after, "", 1)
            if _sha256(reconstructed) != baseline_hash and _sha256(current) == baseline_hash:
                return (
                    f"{finding_id}: {file_rel_norm} hashes identical to its recorded baseline — "
                    "no edit landed"
                )
        return None

    # Replacement.
    if after not in current:
        return f"{finding_id}: `after` text not found in {file_rel_norm} — replacement not applied"
    # invariant: an append, prepend or wrap has `before` inside `after`, so the
    # applied occurrence of `after` is removed before testing for a leftover.
    remainder = current.replace(after, "", 1) if before in after else current
    if before in remainder:
        return f"{finding_id}: `before` text is still present in {file_rel_norm} — replacement not applied"
    if baseline_hash is not None:
        reconstructed = current.replace(after, before, 1)
        if _sha256(reconstructed) != baseline_hash:
            return (
                f"{finding_id}: {file_rel_norm} does not reconcile against its recorded baseline "
                "once this row's edit is reversed — the claimed `before`/`after` pair does not "
                "match what actually happened"
            )
    return None


def verify(sidecar_path: Path, *, repo_root: Path) -> VerifyOutcome:
    if not sidecar_path.is_file():
        raise LedgerError(f"sidecar not found: {sidecar_path}")
    text = sidecar_path.read_text(encoding="utf-8", errors="replace")
    _check_sidecar_scope(sidecar_path, repo_root, text)

    rows = _parse_ledger_rows(text)
    if rows is None:
        raise LedgerError(f"no `{_LEDGER_HEADING}` block found in {sidecar_path}")

    declared_count = _declared_findings_count(text)
    if declared_count is not None and len(rows) != declared_count:
        return VerifyOutcome(
            False,
            [
                f"ledger has {len(rows)} row(s) but the reviewer declared "
                f"{declared_count} finding(s) — every finding must have exactly one row"
            ],
        )

    bounds = _frontmatter_bounds(text)
    head = text[: bounds[1]] if bounds else ""
    baseline_sha256 = _extract_baseline_sha256_block(head)
    premise_verdict = (_extract_frontmatter_key(head, "verdict") or "").strip("\"'").upper()

    failures: List[str] = list(_reviewed_plan_parse_errors(rows, repo_root))
    failures.extend(_reviewed_plan_read_conflicts(rows, repo_root))
    seen_ids = set()
    applied = em_rejected = suspended = handed_to_em = 0
    new_rows: List[Dict[str, Any]] = []
    for row in rows:
        finding_id = row.get("id")
        if not finding_id:
            failures.append("a ledger row carries no `id`")
            new_rows.append(row)
            continue
        if finding_id in seen_ids:
            failures.append(f"{finding_id}: duplicate row id")
        seen_ids.add(finding_id)

        if row.get("out_of_ask") is True:
            # Peer-hunk marker: no before/after evidence exists to check, and a
            # missing `status` stays missing (it reads as unresolved downstream).
            raw_status = row.get("status")
            if raw_status is not None and raw_status not in _OUT_OF_ASK_STATUSES:
                failures.append(f"{finding_id}: unrecognized out_of_ask status {raw_status!r}")
                new_rows.append(row)
                continue
            marked = dict(row)
            marked["verified"] = True
            new_rows.append(marked)
            continue

        status = _row_status(row)
        if status not in _VALID_STATUSES:
            failures.append(f"{finding_id}: unrecognized status {status!r}")
            new_rows.append(row)
            continue

        if row.get("superseded_by"):
            # A later reviewer's edit superseded this row's own evidence —
            # satisfied by naming the finding it defers to, never
            # re-deriving evidence for a text span that no longer exists.
            new_rows.append(row)
            applied += 1
            continue

        if status == _STATUS_APPLIED:
            error = _verify_applied_row(row, repo_root, baseline_sha256)
            if error:
                failures.append(error)
                new_rows.append(row)
                continue
            applied += 1
        elif status == _STATUS_EM_REJECTED:
            if not row.get("reason"):
                failures.append(f"{finding_id}: em-rejected row carries no `reason`")
                new_rows.append(row)
                continue
            em_rejected += 1
        elif status == _STATUS_SUSPENDED:
            if premise_verdict not in _SUSPENDING_VERDICTS:
                failures.append(
                    f"{finding_id}: suspended row needs a sidecar frontmatter `verdict:` "
                    f"of {'/'.join(sorted(_SUSPENDING_VERDICTS))}, found {premise_verdict or 'none'}"
                )
                new_rows.append(row)
                continue
            suspended += 1
        elif status == _STATUS_HANDED_TO_EM:
            handed_to_em += 1

        stamped_row = dict(row)
        stamped_row["verified"] = True
        new_rows.append(stamped_row)

    if failures:
        return VerifyOutcome(False, failures)

    verified_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_text = _rewrite_ledger_rows(text, new_rows)
    stamp_value = (
        "{rows: %d, applied: %d, em_rejected: %d, suspended: %d, handed_to_em: %d, verified_at: %s}"
        % (len(new_rows), applied, em_rejected, suspended, handed_to_em, verified_at)
    )
    new_text = _stamp_frontmatter_key(new_text, "findings_ledger", stamp_value)
    replace_text(sidecar_path, new_text)
    _fire_stamp_reviewed_for_plans(new_rows, repo_root)
    return VerifyOutcome(
        True,
        stamp={
            "rows": len(new_rows),
            "applied": applied,
            "em_rejected": em_rejected,
            "suspended": suspended,
            "handed_to_em": handed_to_em,
            "verified_at": verified_at,
        },
    )


def _fire_stamp_reviewed_for_plans(rows: List[Dict[str, Any]], repo_root: Path) -> None:
    """A verified ledger is the review-complete signal for every plan its rows
    touched, whichever route dispatched the reviewer — `/review`'s exit is not
    the only way in. `stamp-reviewed` is an rc-0 no-op at or past `reviewed`.
    A rung failure goes to stderr and never fails the verify."""
    plans = sorted(
        {
            _normalize_path(str(row.get("file") or ""))
            for row in rows
            if _normalize_path(str(row.get("file") or "")).startswith("docs/plans/")
            and str(row.get("file") or "").endswith(".md")
        }
    )
    if not plans:
        return
    from coordinator_core.ops import plan_status_transition

    for plan_rel in plans:
        plan_path = repo_root / plan_rel
        if not plan_path.is_file():
            continue
        rc = plan_status_transition.main(["stamp-reviewed", "--plan", str(plan_path)])
        if rc != 0:
            print(
                f"review-findings-ledger: stamp-reviewed failed for {plan_rel} (exit {rc}) "
                "-- the ledger verify itself passed",
                file=sys.stderr,
            )


def reject(sidecar_path: Path, finding_id: str, reason: str, *, repo_root: Path) -> str:
    """Restore `before` over `after` in the finding's file, mark the row
    `em-rejected` with `reason`. Returns the target file's repo-relative path.

    Refuses (raises `LedgerError`) unless the row's own `after` text occurs
    exactly once in the current file at reject time — a later reviewer's
    edit may have removed it, and a naive restore would silently clobber
    unrelated text or no-op."""
    if not reason or not reason.strip():
        raise LedgerError("--reason must be a non-empty one-line explanation")
    if not sidecar_path.is_file():
        raise LedgerError(f"sidecar not found: {sidecar_path}")
    text = sidecar_path.read_text(encoding="utf-8", errors="replace")
    _check_sidecar_scope(sidecar_path, repo_root, text)
    rows = _parse_ledger_rows(text)
    if rows is None:
        raise LedgerError(f"no `{_LEDGER_HEADING}` block found in {sidecar_path}")

    target_row = None
    for row in rows:
        if row.get("id") == finding_id:
            target_row = row
            break
    if target_row is None:
        raise LedgerError(f"no ledger row with id {finding_id!r} in {sidecar_path}")

    file_rel = _normalize_path(str(target_row.get("file") or ""))
    if not file_rel:
        raise LedgerError(f"{finding_id}: row carries no `file`")
    after = _normalize_crlf(str(target_row.get("after") or ""))
    before = _normalize_crlf(str(target_row.get("before") or ""))
    target_path = repo_root / file_rel
    if not target_path.is_file():
        raise LedgerError(f"{finding_id}: file not found on disk: {file_rel}")

    file_text = _normalize_crlf(target_path.read_text(encoding="utf-8", errors="replace"))
    if after:
        occurrences = file_text.count(after)
        if occurrences == 0:
            raise LedgerError(
                f"{finding_id}: `after` text not found in {file_rel} — nothing to revert "
                "(a later edit may have already changed this span)"
            )
        if occurrences > 1:
            raise LedgerError(
                f"{finding_id}: `after` text occurs {occurrences} times in {file_rel} — "
                "refusing an ambiguous revert; narrow the row's recorded text"
            )
        new_file_text = file_text.replace(after, before, 1)
    else:
        # Insertion being rejected with nothing to remove is a no-op revert.
        new_file_text = file_text

    replace_text(target_path, new_file_text)

    target_row["status"] = _STATUS_EM_REJECTED
    target_row["reason"] = reason.strip()
    target_row.pop("verified", None)
    new_text = _rewrite_ledger_rows(text, rows)
    replace_text(sidecar_path, new_text)
    return file_rel


_AGENT_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _session_targets_path(repo_root: Path, session_id: str, agent_key: Optional[str] = None) -> Path:
    name = "review-targets.txt" if agent_key is None else f"review-targets.{agent_key}.txt"
    from coordinator_core.session_hub_path import session_dir_for

    return session_dir_for(repo_root / ".git", session_id) / name


def targets_add(
    repo_root: Path, session_id: str, paths: List[str], agent_key: Optional[str] = None
) -> List[str]:
    """Append `paths` (repo-relative, forward-slash) to the review-targets file,
    de-duplicated, and return the full set after the append. Refuses an
    absolute path or a drive letter. With `agent_key` (a dispatch's agent id or
    provision key) the set is that dispatch's own and, once it exists, replaces
    the session-wide set for that agent in `block_confined_agent_write`."""
    if agent_key is not None and not _AGENT_KEY_RE.match(agent_key):
        raise LedgerError(
            f"targets --agent-key {agent_key!r} must match [A-Za-z0-9._-]+ (an agent id or provision key)"
        )
    normalized: List[str] = []
    for raw in paths:
        # Checked textually, not via `Path(raw)` — on POSIX, `pathlib.Path`
        # never recognizes a Windows drive letter (`.drive` is always ""),
        # so this must catch a `C:foo.py`-shaped path regardless of the host
        # platform this op happens to run on.
        if raw.startswith("/") or raw.startswith("\\") or re.match(r"^[A-Za-z]:", raw):
            raise LedgerError(
                f"targets --add refuses an absolute or drive-lettered path: {raw!r} — "
                "pass a repo-relative forward-slash path"
            )
        normalized.append(_normalize_path(raw))

    # A non-repo root would mint `<root>/.git/` here, and every `.git`-walking guard then reads
    # that directory (e.g. the session scratchpad) as a foreign repo and refuses writes into it.
    if not (Path(repo_root) / ".git").is_dir():
        raise LedgerError(f"targets: {repo_root} is not a git repository root")
    target_file = _session_targets_path(repo_root, session_id, agent_key)
    existing: List[str] = []
    if target_file.is_file():
        existing = [
            line.strip()
            for line in target_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    merged = list(existing)
    for entry in normalized:
        if entry not in merged:
            merged.append(entry)

    target_file.parent.mkdir(parents=True, exist_ok=True)
    replace_text(target_file, "\n".join(merged) + ("\n" if merged else ""))
    return merged


def plan_targets(plan_path: Path, root: Optional[Path] = None) -> List[str]:
    """The plan file (repo-relative to `root` when given), then the union of its spine's declared `writes`, in row order, de-duplicated.
    A row whose `writes` is UNDECLARED raises LedgerError naming the row, unless it is held by an `epistemic-premise` edge (skipped)."""
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED, SpineReadError, read_spine

    try:
        rows = read_spine(plan_path)
    except (SpineReadError, ValueError, OSError) as exc:
        raise LedgerError(f"--from-plan {plan_path}: {exc}") from exc
    def _premise_held(row) -> bool:
        return any(
            isinstance(e, dict) and e.get("gate_kind") == "epistemic-premise"
            for e in (row.depends_on or ())
        )

    # An epistemic-premise row has no surface until its premise lands; dispatch.emit holds it too.
    rows = [row for row in rows if not (row.writes is UNDECLARED and _premise_held(row))]
    undeclared = [row.id for row in rows if row.writes is UNDECLARED]
    if undeclared:
        raise LedgerError(
            f"--from-plan {plan_path}: row(s) {', '.join(undeclared)} declare no `writes:` — "
            "declare it (`writes: []` for none) or pass explicit --add paths"
        )
    # The plan file itself is a target: a reviewer applies plan findings in place.
    plan_rel = plan_path
    if root is not None and plan_path.is_absolute():
        try:
            plan_rel = plan_path.resolve().relative_to(Path(root).resolve())
        except ValueError as exc:
            raise LedgerError(f"--from-plan {plan_path}: not under the repo root {root}") from exc
    merged: List[str] = [plan_rel.as_posix()]
    for row in rows:
        for path in row.writes:
            if path not in merged:
                merged.append(path)
    return merged


def _resolve_git_root(cwd: Optional[str] = None) -> Path:
    root = show_toplevel(cwd)
    if root is None:
        raise LedgerError(f"cannot resolve git repo root from {cwd or '.'}")
    return Path(root)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review-findings-ledger",
        description=(
            "The reviewer-applies-own-findings ledger: verify a sidecar's "
            "`## Findings Ledger` block, EM-only reject a finding, or "
            "EM-only register the session's confined-reviewer write targets."
        ),
    )
    parser.add_argument("--root", default=None, help="Repo root (default: git rev-parse from cwd).")
    sub = parser.add_subparsers(dest="command", required=True)

    verify_p = sub.add_parser("verify", help="Verify a reviewer sidecar's findings ledger.")
    verify_p.add_argument("--sidecar", required=True)

    reject_p = sub.add_parser("reject", help="EM-only: revert one finding and record why.")
    reject_p.add_argument("--sidecar", required=True)
    reject_p.add_argument("--finding", required=True)
    reject_p.add_argument("--reason", required=True)

    targets_p = sub.add_parser("targets", help="EM-only: register review targets for this session.")
    # nargs="+" so `--add a b c` registers three paths in one call — `--add`
    # previously accepted exactly one path per flag occurrence, forcing a
    # shell loop for a multi-path writes: list (memo friction item 2).
    targets_p.add_argument("--add", nargs="+", action="extend", default=[], dest="add")
    targets_p.add_argument(
        "--from-plan",
        default=None,
        help="Plan path: register the union of its spine rows' declared writes (adds to any --add paths).",
    )
    targets_p.add_argument(
        "--agent-key",
        default=None,
        help="Scope the targets to one dispatch (agent id or provision key) instead of the whole session.",
    )
    targets_p.add_argument(
        "--session-id",
        default=None,
        help=(
            "The invoking EM session's own id (keys the same sandbox roots the "
            "write guard reads). Defaults from the hook-provided session-id env "
            "(COORDINATOR_SESSION_ID > CLAUDE_SESSION_ID > CLAUDE_CODE_SESSION_ID, "
            "same precedence as coordinator_core.session.core.resolve_session_id) "
            "when omitted."
        ),
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        git_root = Path(args.root) if args.root else _resolve_git_root()
    except LedgerError as exc:
        print(f"review-findings-ledger: {exc}", file=sys.stderr)
        return 2

    if args.command == "verify":
        try:
            outcome = verify(Path(args.sidecar), repo_root=git_root)
        except LedgerError as exc:
            print(f"review-findings-ledger: {exc}", file=sys.stderr)
            return 2
        if not outcome.ok:
            print("review-findings-ledger: verify FAILED:", file=sys.stderr)
            for failure in outcome.failures:
                print(f"  - {failure}", file=sys.stderr)
            return 1
        print(f"review-findings-ledger: OK — {outcome.stamp}")
        return 0

    if args.command == "reject":
        try:
            touched = reject(Path(args.sidecar), args.finding, args.reason, repo_root=git_root)
        except LedgerError as exc:
            print(f"review-findings-ledger: {exc}", file=sys.stderr)
            return 1
        print(f"review-findings-ledger: OK — reverted {args.finding} in {touched}")
        return 0

    if args.command == "targets":
        paths = list(args.add)
        if args.from_plan:
            try:
                paths += plan_targets(Path(args.from_plan), git_root)
            except LedgerError as exc:
                print(f"review-findings-ledger: {exc}", file=sys.stderr)
                return 1
        if not paths:
            print(
                "review-findings-ledger: targets requires --add <path> or --from-plan <plan> "
                "(with at least one declared write)",
                file=sys.stderr,
            )
            return 2
        session_id = args.session_id
        if not session_id:
            from coordinator_core.session.core import resolve_session_id

            session_id = resolve_session_id()
            if not session_id:
                print(
                    "review-findings-ledger: --session-id was not given and no "
                    "session-id env (COORDINATOR_SESSION_ID / CLAUDE_SESSION_ID / "
                    "CLAUDE_CODE_SESSION_ID) is set — pass --session-id explicitly",
                    file=sys.stderr,
                )
                return 2
        try:
            merged = targets_add(git_root, session_id, paths, args.agent_key)
        except LedgerError as exc:
            print(f"review-findings-ledger: {exc}", file=sys.stderr)
            return 1
        print(f"review-findings-ledger: OK — {len(merged)} target(s) registered for session {session_id}")
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
