"""
coordinator_core.distill.manifest_schema — schema module for distill-ceremony
scope/disposal/curation manifests (schema_version 1).

Purpose: pure-schema module (pattern: coordinator_core/ops/ceremony/receipt_schema.py)
defining the shape, factory helpers, and structural validation for the JSON
artifacts the distill-ceremony op family (C10-C14) reads and writes:

  - scope-manifest        — distill.scope's Workflow INPUT JSON (run_id, batches,
                             wikiDirs, wikiSlugs, cohort annotations).
  - disposal-manifest      — distill.assemble_disposal_manifest's per-file guard
                             receipts, gains the stamp field-group once
                             distill.stamp_disposal writes it.
  - curation-status        — distill.curation_status's derived ledger
                             (state/ceremony/curation-status.json).

This module owns STRUCTURE and VALIDATION only — it performs no disk I/O and no
business logic (harvest/ripeness/guard computation stays in the op modules that
compose coordinator_core/distill/*, per DEC-5). Every manifest shape below carries
``schema_version`` as its FIRST key; an unknown FORWARD version (newer than this
module knows) is a fail-loud consumption error, a matching (or older, known)
version is silent — mirrors DoE's own disposal-manifest schema_version precedent
(artifact-distillation-harvest.md, itself mirroring DR-082).

Canonical-body sha: the disposal manifest is JSON, not markdown-with-frontmatter,
so "canonical body" is pinned explicitly here (F3):
  (a) the stamp field-group (``disposal_authorized_*``) is EXCLUDED from the
      hashed serialization — otherwise a re-stamp check that compares the sha
      against itself would be circular (stamping would perturb the hash it is
      checked against);
  (b) canonical serialization is ``json.dumps(..., sort_keys=True,
      separators=(",", ":"))`` so two processes hash identical bytes regardless
      of dict insertion order or platform-default separator whitespace.

Negative-spec: this module performs no writes, no subprocess calls, and makes no
PM-authorization or guard-verdict judgment calls — it only shapes and validates
the dicts the op tier assembles and stamps.

Spec backlink: pln-agent-klabauter-driven-ceremony-redesig-c7fe9a § C9
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "STAMP_FIELDS",
    "VALID_VERDICTS",
    "VALID_MECHANICAL_FATES",
    "VALID_ADMISSION_REASONS",
    "SCAN_BATCH_AGENTS",
    "SCAN_BATCH_TOKENS",
    "SCAN_BATCH_MINUTES",
    "SYNTHESIS_FIXED_AGENTS",
    "SYNTHESIS_FIXED_TOKENS",
    "SYNTHESIS_FIXED_MINUTES",
    "SYNTHESIS_TOPICS_PER_AGENT",
    "SYNTHESIS_PER_TOPIC_TOKENS",
    "SYNTHESIS_PER_CALL_MINUTES",
    "SYNTHESIS_CORPUS_FILES",
    "SYNTHESIS_CORPUS_TOPICS",
    "RUN_RECORD_FILE_NAMES",
    "RUN_RECORD_CORPUS_FILES",
    "RUN_RECORD_CORPUS_PASSAGES",
    "RUN_RECORD_CORPUS_CALLS",
    "PLAN_ADMISSION_MIN_BYTES",
    "GUIDE_BYTE_BUDGET",
    "ManifestSchemaError",
    "make_scope_manifest",
    "validate_scope_manifest",
    "make_guard_receipt",
    "make_disposal_row",
    "make_scan_stats",
    "make_disposal_manifest",
    "validate_disposal_manifest",
    "make_stamp",
    "apply_stamp",
    "stamp_complete",
    "stamp_absent",
    "stamp_partial",
    "make_curation_status",
    "validate_curation_status",
    "canonical_manifest_bytes",
    "compute_manifest_sha",
    "check_schema_version",
]


SCHEMA_VERSION: int = 1
"""Schema version integer for every manifest shape in this module — always the
first key written on disk. Not semver; mirrors receipt_schema.py's convention."""

STAMP_FIELDS: tuple[str, ...] = (
    "disposal_authorized_by",
    "disposal_authorized_at",
    "disposal_authorized_sha",
    "disposal_authorized_note",
)

VALID_VERDICTS: frozenset[str] = frozenset({"pass", "block"})

#: Fates distill.scope may decide from frontmatter alone, taking the row out of the scan
#: batches. "ephemeral" = the artifact's own distill_fate declares nothing is owed.
VALID_MECHANICAL_FATES: frozenset[str] = frozenset({"ephemeral"})

#: Per-run cost model the distill.scope fit prices against `run_budget.load("distill")`. A batch
#: is one dispatch, its scan agent; the run input arrives in the Workflow args. Tokens: a scan
#: batch is (SCAN_BATCH_BYTE_BUDGET 400_000 + GUIDE_BYTE_BUDGET) / 4 (bytes/4 proxy, an upper
#: bound). Minutes are wall-clock estimates pending the baseline measurement, not telemetry.
SCAN_BATCH_AGENTS: int = 1
SCAN_BATCH_TOKENS: int = 112_000
SCAN_BATCH_MINUTES: int = 3

#: Post-scan synthesis, priced as synth calls that each batch SYNTHESIS_TOPICS_PER_AGENT topics.
#: Tokens are total-class, measured by run wf_5a4c799e-a90 (coordinator-content-repo-9f r3, DoE 676f68b457,
#: klabauter 53c20b60b; 30 files, 3 agents, 121_531 tokens): SYNTHESIS_PER_TOPIC_TOKENS
#: 3_604 = 93_713 // 26, its 2 synth calls' tokens per topic. The default path carries no fixed term:
#: the judgment-corpus writer (27_818 tokens, 1 agent in r3) runs only when DoE prepare's mechanical
#: judgment_precheck finds a possible cluster (DoE 016d51a57e). Scope runs before prepare and cannot
#: see that verdict, so it charges the writer to no slice. Trap: a fixed term charged here was most
#: of the 243_966-token projection for a 1-file slice. Synth agents are priced
#: ceil(topics / SYNTHESIS_TOPICS_PER_AGENT), never 1 per topic; minutes per call are an estimate, not
#: telemetry. Topics exist only after clustering, so scope projects them as
#: ceil(files * SYNTHESIS_CORPUS_TOPICS / SYNTHESIS_CORPUS_FILES) (26 topics over 30 files). Topics
#: saturate (cumulative 2/6/9 per batch), so the linear ratio over-counts large slices: an over-count,
#: never an under-count. Not
#: `backlog_first_pass_tokens.SYNTHESIS_OVERHEAD_TOKENS_PER_TOPIC` (1_500), a digest-only pass.
SYNTHESIS_FIXED_AGENTS: int = 0
SYNTHESIS_FIXED_TOKENS: int = 0
SYNTHESIS_FIXED_MINUTES: int = 0
SYNTHESIS_TOPICS_PER_AGENT: int = 13
SYNTHESIS_PER_TOPIC_TOKENS: int = 93_713 // 26
SYNTHESIS_PER_CALL_MINUTES: int = 2
SYNTHESIS_CORPUS_FILES: int = 30
SYNTHESIS_CORPUS_TOPICS: int = 26

#: Run records under ``state/warp/<run>/`` with these names are settled by the lift step without a
#: model: no scan agent reads them. Only their surviving passages reach synthesis, measured by DoE
#: run 2026-12-23-15h20 (coordinator-content-repo 509a566729): 1,477 records left 18 passages in 5 synth calls.
RUN_RECORD_FILE_NAMES: tuple[str, ...] = ("run-outcome.json", "halted.json", "run.json")
RUN_RECORD_CORPUS_FILES: int = 1_477
RUN_RECORD_CORPUS_PASSAGES: int = 18
RUN_RECORD_CORPUS_CALLS: int = 5

#: A plan/spec smaller than this is not admitted as a distill target.
PLAN_ADMISSION_MIN_BYTES: int = 12_000
#: Total guide bytes one scan agent may be told to open.
GUIDE_BYTE_BUDGET: int = 48_000

#: Why a candidate file was retained without a scan agent reading it. Never disposal-eligible.
VALID_ADMISSION_REASONS: frozenset[str] = frozenset(
    {"below_admission", "not_log_cited", "already_captured"}
)

_SCOPE_REQUIRED: tuple[str, ...] = (
    "schema_version",
    "run_id",
    "batches",
    "wiki_dirs",
    "wiki_slugs",
    "cohorts",
)

_GUARD_RECEIPT_REQUIRED: tuple[str, ...] = ("guard", "verdict", "evidence")

#: Required per-file disposal-row fields (retention_reason is OPTIONAL — present
#: only on retained/non-eligible rows; log_row is always present, possibly "").
_DISPOSAL_ROW_REQUIRED: tuple[str, ...] = (
    "path",
    "artifact_class",
    "guards_run",
    "eligible",
    "log_row",
)

_SCAN_STATS_REQUIRED: tuple[str, ...] = (
    "total_scanned",
    "eligible_count",
    "retained_count",
)

#: Required top-level fields for a disposal-manifest (BEFORE stamping — the
#: STAMP_FIELDS group is additive, written later by distill.stamp_disposal).
_DISPOSAL_REQUIRED: tuple[str, ...] = (
    "schema_version",
    "run_id",
    "rows",
    "scan_stats",
    "mass_throttle",
)

_CURATION_ARTIFACT_REQUIRED: tuple[str, ...] = (
    "harvested",
    "ripe",
    "prunable",
    "blocked_by",
    "last_touched",
)

_CURATION_REQUIRED: tuple[str, ...] = (
    "schema_version",
    "run_id",
    "generated_at",
    "artifacts",
    "unharvested_ripe_count",
    "last_run_id",
    "last_run_age_seconds",
    "prunable",
)


class ManifestSchemaError(Exception):
    pass


def make_scope_manifest(
    run_id: str,
    batches: list[list[str]],
    wiki_dirs: list[str],
    wiki_slugs: list[str],
    cohorts: dict[str, list[str]] | None = None,
    mechanical: list[dict[str, str]] | None = None,
    progress: dict[str, Any] | None = None,
    not_admitted: list[dict[str, str]] | None = None,
    deferred: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """``not_admitted`` ({path, cohort, reason in VALID_ADMISSION_REASONS}) and ``deferred``
    ({path, cohort}: admitted, past the scan-batch budget) name retained files no scan agent
    reads this run; each key is emitted only when supplied and neither is disposal-eligible.

    ``mechanical`` ({path, cohort, mechanical_fate} rows) names artifacts triaged out of
    ``batches`` by frontmatter alone; the key is emitted only when supplied. Triage only:
    delete guards still run at apply_disposal. No in-repo consumer reads ``mechanical`` yet
    (speculative: the disposal step that will take these rows is unnamed).

    ``progress`` is the bounded-run ledger ({remaining, unscanned, scan_complete, decided_by_op}):
    ``batches`` hold one slice of what is owed, ``remaining`` counts the rest, ``unscanned`` the
    artifacts a cold-cache read budget deferred, ``decided_by_op`` the per-reason counts of
    artifacts the engine settled without a reading agent. Emitted only when supplied.
    Speculative: no in-repo producer passes ``progress`` yet (``distill.scope`` does not)."""
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "batches": [list(batch) for batch in batches],
        "wiki_dirs": list(wiki_dirs),
        "wiki_slugs": list(wiki_slugs),
        "cohorts": dict(cohorts) if cohorts is not None else {},
    }
    if mechanical is not None:
        manifest["mechanical"] = [dict(row) for row in mechanical]
    if not_admitted is not None:
        manifest["not_admitted"] = [dict(row) for row in not_admitted]
    if deferred is not None:
        manifest["deferred"] = [dict(row) for row in deferred]
    if progress is not None:
        manifest["progress"] = dict(progress)
    return manifest


def validate_scope_manifest(manifest: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return [f"scope-manifest must be a dict; got {type(manifest).__name__}"]

    for field_name in _SCOPE_REQUIRED:
        if field_name not in manifest:
            errors.append(f"required field missing: {field_name!r}")
    if errors:
        return errors

    if not isinstance(manifest["run_id"], str) or not manifest["run_id"]:
        errors.append("run_id must be a non-empty string")
    if not isinstance(manifest["batches"], list):
        errors.append("batches must be a list")
    else:
        for idx, batch in enumerate(manifest["batches"]):
            if not isinstance(batch, list):
                errors.append(f"batches[{idx}] must be a list")
    if not isinstance(manifest["wiki_dirs"], list):
        errors.append("wiki_dirs must be a list")
    if not isinstance(manifest["wiki_slugs"], list):
        errors.append("wiki_slugs must be a list")
    if not isinstance(manifest["cohorts"], dict):
        errors.append("cohorts must be a dict")
    if "mechanical" in manifest:
        errors.extend(_validate_mechanical(manifest["mechanical"]))
    if "not_admitted" in manifest:
        errors.extend(_validate_path_rows(manifest["not_admitted"], "not_admitted", reason=True))
    if "deferred" in manifest:
        errors.extend(_validate_path_rows(manifest["deferred"], "deferred", reason=False))
    if "progress" in manifest:
        errors.extend(_validate_progress(manifest["progress"]))
    errors.extend(_validate_disjoint(manifest))
    return errors


def _validate_path_rows(rows: Any, key: str, *, reason: bool) -> list[str]:
    if not isinstance(rows, list):
        return [f"{key} must be a list"]
    errors: list[str] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"{key}[{idx}] must be a dict")
            continue
        if not isinstance(row.get("path"), str) or not row["path"]:
            errors.append(f"{key}[{idx}].path must be a non-empty string")
        if reason and row.get("reason") not in VALID_ADMISSION_REASONS:
            errors.append(
                f"{key}[{idx}].reason must be one of "
                f"{sorted(VALID_ADMISSION_REASONS)}; got {row.get('reason')!r}"
            )
    return errors


def _validate_disjoint(manifest: dict[str, Any]) -> list[str]:
    """A path may sit in only one of scannable (batches), mechanical, not_admitted, deferred."""
    seen: dict[str, str] = {}
    errors: list[str] = []
    sources: list[tuple[str, list[str]]] = []
    batches = manifest.get("batches")
    if isinstance(batches, list):
        sources.append(
            ("batches", [p for b in batches if isinstance(b, list) for p in b if isinstance(p, str)])
        )
    for key in ("mechanical", "not_admitted", "deferred"):
        rows = manifest.get(key)
        if isinstance(rows, list):
            sources.append(
                (key, [r["path"] for r in rows if isinstance(r, dict) and isinstance(r.get("path"), str)])
            )
    for key, paths in sources:
        for path in paths:
            prior = seen.setdefault(path, key)
            if prior != key:
                errors.append(f"path {path!r} appears in both {prior} and {key}")
    return errors


def _validate_progress(progress: Any) -> list[str]:
    if not isinstance(progress, dict):
        return ["progress must be a dict"]
    errors: list[str] = []
    for key in ("remaining", "unscanned"):
        value = progress.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"progress.{key} must be a non-negative int")
    if not isinstance(progress.get("scan_complete"), bool):
        errors.append("progress.scan_complete must be a bool")
    decided = progress.get("decided_by_op")
    if not isinstance(decided, dict) or not all(
        isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) for k, v in decided.items()
    ):
        errors.append("progress.decided_by_op must be a dict of str -> int")
    return errors


def _validate_mechanical(rows: Any) -> list[str]:
    if not isinstance(rows, list):
        return ["mechanical must be a list"]
    errors: list[str] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"mechanical[{idx}] must be a dict")
            continue
        if not isinstance(row.get("path"), str) or not row["path"]:
            errors.append(f"mechanical[{idx}].path must be a non-empty string")
        if row.get("mechanical_fate") not in VALID_MECHANICAL_FATES:
            errors.append(
                f"mechanical[{idx}].mechanical_fate must be one of "
                f"{sorted(VALID_MECHANICAL_FATES)}; got {row.get('mechanical_fate')!r}"
            )
    return errors


def make_guard_receipt(guard: str, verdict: str, evidence: Any = "") -> dict[str, Any]:
    """Return a schema-valid per-guard receipt dict.

    ``verdict`` must be "pass" or "block" (VALID_VERDICTS). ``evidence`` is
    free-form (str or dict) — whatever the guard's own check function returns
    as its detail (mirrors delete_guard.GuardResult.detail).
    """
    return {"guard": guard, "verdict": verdict, "evidence": evidence}


def make_disposal_row(
    path: str,
    artifact_class: str,
    guards_run: list[dict[str, Any]],
    eligible: bool,
    retention_reason: str | None = None,
    log_row: str = "",
) -> dict[str, Any]:
    """Return a schema-valid per-file disposal-manifest row.

    ``retention_reason`` is OPTIONAL (key present only when supplied) — a
    retained (non-eligible) row is expected to carry one (validated below); an
    eligible row normally omits it.
    """
    row: dict[str, Any] = {
        "path": path,
        "artifact_class": artifact_class,
        "guards_run": list(guards_run),
        "eligible": eligible,
        "log_row": log_row,
    }
    if retention_reason is not None:
        row["retention_reason"] = retention_reason
    return row


def make_scan_stats(
    total_scanned: int, eligible_count: int, retained_count: int
) -> dict[str, int]:
    return {
        "total_scanned": total_scanned,
        "eligible_count": eligible_count,
        "retained_count": retained_count,
    }


def make_disposal_manifest(
    run_id: str,
    rows: list[dict[str, Any]],
    scan_stats: dict[str, int],
    mass_throttle: bool = False,
) -> dict[str, Any]:
    """Return a schema-valid disposal-manifest dict (pre-stamp).

    ``mass_throttle`` is the manifest-level flag C12 sets when the
    eligible/total ratio (or a zero-total-scanned edge case) crosses its named
    module-constant threshold (F2) — this module only carries the field, the
    threshold logic itself lives in the C12 op module.

    The STAMP_FIELDS group is NOT included here — distill.stamp_disposal
    (C13) adds it additively via apply_stamp() at PM-approval time.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "rows": list(rows),
        "scan_stats": dict(scan_stats),
        "mass_throttle": mass_throttle,
    }


def validate_disposal_manifest(manifest: dict[str, Any]) -> list[str]:
    """Validate a disposal-manifest dict (pre- or post-stamp).

    Structural checks only: required fields present + typed; a retained
    (eligible=False) row MUST carry a non-empty retention_reason (AC3 —
    no bare "eligible: false" without a reason); guards_run must be non-empty
    (AC3 — no bare "eligible: true" without receipts) and each receipt's
    verdict must be one of VALID_VERDICTS. STAMP_FIELDS, when present, are
    validated as all-four-or-none (partial stamps are a schema error).
    """
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return [f"disposal-manifest must be a dict; got {type(manifest).__name__}"]

    for field_name in _DISPOSAL_REQUIRED:
        if field_name not in manifest:
            errors.append(f"required field missing: {field_name!r}")
    if errors:
        return errors

    if not isinstance(manifest["run_id"], str) or not manifest["run_id"]:
        errors.append("run_id must be a non-empty string")
    if not isinstance(manifest["mass_throttle"], bool):
        errors.append("mass_throttle must be a bool")

    scan_stats = manifest["scan_stats"]
    if not isinstance(scan_stats, dict):
        errors.append("scan_stats must be a dict")
    else:
        for field_name in _SCAN_STATS_REQUIRED:
            if field_name not in scan_stats:
                errors.append(f"scan_stats missing field: {field_name!r}")
            elif not isinstance(scan_stats[field_name], int):
                errors.append(f"scan_stats.{field_name} must be an int")

    rows = manifest["rows"]
    if not isinstance(rows, list):
        errors.append("rows must be a list")
    else:
        for idx, row in enumerate(rows):
            errors.extend(_validate_disposal_row(row, idx))

    if errors:
        return errors

    present_stamp_fields = [f for f in STAMP_FIELDS if f in manifest]
    if present_stamp_fields and len(present_stamp_fields) != len(STAMP_FIELDS):
        missing = sorted(set(STAMP_FIELDS) - set(present_stamp_fields))
        errors.append(
            "partial disposal-authorization stamp: present "
            f"{sorted(present_stamp_fields)}, missing {missing} "
            "(all-four-or-none)"
        )

    return errors


def _validate_disposal_row(row: Any, idx: int) -> list[str]:
    errors: list[str] = []
    if not isinstance(row, dict):
        return [f"rows[{idx}] must be a dict; got {type(row).__name__}"]

    for field_name in _DISPOSAL_ROW_REQUIRED:
        if field_name not in row:
            errors.append(f"rows[{idx}] missing field: {field_name!r}")
    if errors:
        return errors

    if not isinstance(row["path"], str) or not row["path"]:
        errors.append(f"rows[{idx}].path must be a non-empty string")
    if not isinstance(row["artifact_class"], str) or not row["artifact_class"]:
        errors.append(f"rows[{idx}].artifact_class must be a non-empty string")
    if not isinstance(row["eligible"], bool):
        errors.append(f"rows[{idx}].eligible must be a bool")
    if not isinstance(row["log_row"], str):
        errors.append(f"rows[{idx}].log_row must be a string")

    guards_run = row["guards_run"]
    if not isinstance(guards_run, list) or not guards_run:
        errors.append(
            f"rows[{idx}].guards_run must be a non-empty list "
            "(AC3 — no bare eligible without receipts)"
        )
    else:
        for gidx, receipt in enumerate(guards_run):
            if not isinstance(receipt, dict):
                errors.append(f"rows[{idx}].guards_run[{gidx}] must be a dict")
                continue
            for field_name in _GUARD_RECEIPT_REQUIRED:
                if field_name not in receipt:
                    errors.append(
                        f"rows[{idx}].guards_run[{gidx}] missing field: {field_name!r}"
                    )
            if receipt.get("verdict") not in VALID_VERDICTS:
                errors.append(
                    f"rows[{idx}].guards_run[{gidx}].verdict must be one of "
                    f"{sorted(VALID_VERDICTS)}; got {receipt.get('verdict')!r}"
                )

    if row["eligible"] is False:
        reason = row.get("retention_reason")
        if not reason or not isinstance(reason, str):
            errors.append(
                f"rows[{idx}]: retained (eligible=False) row must carry a "
                "non-empty retention_reason"
            )

    return errors


def make_stamp(by: str, at: str, sha: str, note: str) -> dict[str, str]:
    return {
        "disposal_authorized_by": by,
        "disposal_authorized_at": at,
        "disposal_authorized_sha": sha,
        "disposal_authorized_note": note,
    }


def apply_stamp(manifest: dict[str, Any], by: str, at: str, sha: str, note: str) -> dict[str, Any]:
    stamped = dict(manifest)
    stamped.update(make_stamp(by, at, sha, note))
    return stamped


def stamp_complete(manifest: dict[str, Any]) -> bool:
    """True if all four STAMP_FIELDS are present and non-empty."""
    return all(manifest.get(f) for f in STAMP_FIELDS)


def stamp_absent(manifest: dict[str, Any]) -> bool:
    """True if none of the four STAMP_FIELDS are present."""
    return not any(f in manifest for f in STAMP_FIELDS)


def stamp_partial(manifest: dict[str, Any]) -> bool:
    """True if SOME but not all STAMP_FIELDS are present — an invalid state."""
    present = [f for f in STAMP_FIELDS if f in manifest]
    return 0 < len(present) < len(STAMP_FIELDS)


def make_curation_status(
    run_id: str,
    generated_at: str,
    artifacts: dict[str, dict[str, Any]],
    unharvested_ripe_count: int,
    last_run_id: str | None,
    last_run_age_seconds: float | None,
    prunable: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": generated_at,
        "artifacts": dict(artifacts),
        "unharvested_ripe_count": unharvested_ripe_count,
        "last_run_id": last_run_id,
        "last_run_age_seconds": last_run_age_seconds,
        "prunable": list(prunable),
    }


def validate_curation_status(manifest: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return [f"curation-status must be a dict; got {type(manifest).__name__}"]

    for field_name in _CURATION_REQUIRED:
        if field_name not in manifest:
            errors.append(f"required field missing: {field_name!r}")
    if errors:
        return errors

    if not isinstance(manifest["run_id"], str) or not manifest["run_id"]:
        errors.append("run_id must be a non-empty string")
    if not isinstance(manifest["unharvested_ripe_count"], int):
        errors.append("unharvested_ripe_count must be an int")
    if manifest["last_run_id"] is not None and not isinstance(manifest["last_run_id"], str):
        errors.append("last_run_id must be a string or null")
    age = manifest["last_run_age_seconds"]
    if age is not None and not isinstance(age, (int, float)):
        errors.append("last_run_age_seconds must be a number or null")

    artifacts = manifest["artifacts"]
    if not isinstance(artifacts, dict):
        errors.append("artifacts must be a dict")
    else:
        for path, entry in artifacts.items():
            if not isinstance(entry, dict):
                errors.append(f"artifacts[{path!r}] must be a dict")
                continue
            for field_name in _CURATION_ARTIFACT_REQUIRED:
                if field_name not in entry:
                    errors.append(f"artifacts[{path!r}] missing field: {field_name!r}")

    prunable = manifest["prunable"]
    if not isinstance(prunable, list):
        errors.append("prunable must be a list")
    else:
        for idx, entry in enumerate(prunable):
            if not isinstance(entry, dict):
                errors.append(f"prunable[{idx}] must be a dict")
                continue
            if "path" not in entry:
                errors.append(f"prunable[{idx}] missing field: 'path'")
            if "reasons" not in entry:
                errors.append(f"prunable[{idx}] missing field: 'reasons'")
            elif not isinstance(entry["reasons"], list):
                errors.append(f"prunable[{idx}].reasons must be a list")

    return errors


def canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Return the canonical byte serialization used for sha computation.

    Excludes the STAMP_FIELDS group (F3 — hashing the stamp would make the
    idempotent-when-equal re-stamp check in distill.stamp_disposal circular:
    stamping would perturb the hash it is checked against). Uses
    ``json.dumps(..., sort_keys=True, separators=(",", ":"))`` so two
    processes on either platform hash identical bytes regardless of dict
    insertion order or platform default separator whitespace.
    """
    body = {k: v for k, v in manifest.items() if k not in STAMP_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_manifest_sha(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()


def check_schema_version(manifest: dict[str, Any], *, known_version: int = SCHEMA_VERSION) -> None:
    version = manifest.get("schema_version")
    if version is None:
        raise ManifestSchemaError("manifest missing required field: 'schema_version'")
    if not isinstance(version, int) or isinstance(version, bool):
        raise ManifestSchemaError(
            f"schema_version must be an int; got {type(version).__name__}: {version!r}"
        )
    if version > known_version:
        raise ManifestSchemaError(
            f"manifest schema_version={version} is newer than this module's "
            f"known SCHEMA_VERSION={known_version} — refusing to consume "
            "(unknown-forward-version fail-loud)"
        )
