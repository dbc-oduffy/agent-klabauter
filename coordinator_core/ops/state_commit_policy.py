"""State commit policy: the one cross-box allowlist, blob thresholds and retention window for `state/`.

Every writer (git pre-commit CLI, `commit_v2` gates, halt/land commits) and the retention prune read
these constants and call `state_blob_violations`; no second check body exists.
"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Callable, Iterable, Optional

from coordinator_core.session.record_homes import home_rel

#: Top-level files of `state/warp/<run_id>/` that are committed, each with one reader: `module.function`
#: under `ops.dispatch_emit`, a full `coordinator_core.` dotted path, or `<sibling repo>:<path>`.
#: A file with no reader is not listed.
CROSS_BOX_RECORD_READERS: dict[str, str] = {
    "run.json": "example-cockpit-repo:src/lib/cockpit/working-on.ts",
    "manifest.json": "ask_contract.read_halt_record",
    "requirements.md": "ask_contract.requirement_first_lines",
    "pm-intent.md": "coordinator_core.distill.warp_record.asked_section",
    "ask.md": "halt_pauses._ask_record",
    "relayed-ask.md": "halt_pauses._ask_record",
    "run-outcome.json": "coordinator_core.distill.warp_consumed.classify_runs",
    "halted.json": "ask_contract.read_halt_record",
    "kept.json": "kept_work.read",
    "returns.json": "row_returns.read",
}
#: The names of `CROSS_BOX_RECORD_READERS`: the one allowlist every enumerator reads.
CROSS_BOX_RECORD_FILES = frozenset(CROSS_BOX_RECORD_READERS)
#: The kept files no prune, sweep or cleanup deletes; requirements.md is reduced to a shell once distilled.
PERMANENT_RUN_FILES = frozenset({"ask.md", "relayed-ask.md", "pm-intent.md", "requirements.md"})
#: A committed `state/` blob larger than this many bytes is refused.
STATE_BLOB_MAX_BYTES = 262144
#: The limit for text under `STATE_REFERENCE_PREFIX`: vendored reference pages, cited by path, that grow upstream.
STATE_REFERENCE_PREFIX = "state/reference/"
STATE_REFERENCE_BLOB_MAX_BYTES = 1048576
#: An uncommitted `state/warp/<run_id>/` dir idle longer than this many seconds is prunable.
STATE_RUN_RETENTION_SECONDS = 14 * 86400

STATE_PREFIX = "state/"
_BINARY_SNIFF_BYTES = 8000
#: Where a genuine gzip file is admitted as evidence, under `STATE_BLOB_MAX_BYTES`.
_GZIP_EVIDENCE_PREFIX = home_rel("run-evidence") + "/"
_GZIP_MAGIC = b"\x1f\x8b"
#: The remedy every state-blob refusal prints.
STATE_BLOB_REMEDY = (
    "state/ holds small text: evidence that a decision or handoff relies on goes in "
    f"{_GZIP_EVIDENCE_PREFIX}<topic>/, split (text) or gzip-compressed to .gz (text or binary) under the "
    "size limit; only throwaway output goes under paths.scratch_root, builds under paths.build_root"
)


def _norm(rel: str) -> str:
    return str(rel).replace("\\", "/").lstrip("/")


def _run_dir_file_name(rel: str) -> Optional[str]:
    parts = PurePosixPath(_norm(rel)).parts
    root = PurePosixPath(home_rel("warp")).parts
    if len(parts) != len(root) + 2 or parts[: len(root)] != root:
        return None
    return parts[-1]


def is_cross_box_record(rel: str) -> bool:
    """True when `rel` is a top-level allowlisted file of `state/warp/<run_id>/` (never a nested one)."""
    return _run_dir_file_name(rel) in CROSS_BOX_RECORD_FILES


def is_permanent_run_file(rel: str) -> bool:
    """True when `rel` is a top-level `PERMANENT_RUN_FILES` file of a run dir; deletion legs skip it."""
    return _run_dir_file_name(rel) in PERMANENT_RUN_FILES


def state_blob_violations(
    paths: Iterable[str],
    read_bytes: Callable[[str], Optional[bytes]],
    head_size: Optional[Callable[[str], Optional[int]]] = None,
    grandfathered: Optional[list[str]] = None,
) -> list[str]:
    """Refusal lines for `paths` under `state/` that are binary (NUL in the first 8000 bytes) or oversize.

    The limit is `STATE_BLOB_MAX_BYTES`, or `STATE_REFERENCE_BLOB_MAX_BYTES` under `STATE_REFERENCE_PREFIX`.
    `read_bytes(path)` returns the blob's bytes, or None when unreadable (skipped, fail-open).
    `head_size(path)` returns the size of the blob tracked at HEAD, or None when untracked; an oversize
    non-binary blob no larger than its HEAD blob is admitted and its path appended to `grandfathered`.
    Without `head_size` every oversize blob is refused. Spawns nothing; paths are normalised to posix
    and non-`state/` paths are ignored. A `.gz` file under `state/run-evidence/` that starts with the
    gzip magic and is within `STATE_BLOB_MAX_BYTES` is admitted.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        path = _norm(raw)
        if not path.startswith(STATE_PREFIX) or path in seen:
            continue
        seen.add(path)
        reference = path.startswith(STATE_REFERENCE_PREFIX) and ".." not in PurePosixPath(path).parts
        limit = STATE_REFERENCE_BLOB_MAX_BYTES if reference else STATE_BLOB_MAX_BYTES
        data = read_bytes(path)
        if data is None:
            continue
        if (
            path.startswith(_GZIP_EVIDENCE_PREFIX)
            and path.endswith(".gz")
            and ".." not in PurePosixPath(path).parts
            and data.startswith(_GZIP_MAGIC)
            and len(data) <= STATE_BLOB_MAX_BYTES
        ):
            continue
        if b"\x00" in data[:_BINARY_SNIFF_BYTES]:
            out.append(f"{path}: binary")
        elif len(data) > limit:
            tracked = head_size(path) if head_size is not None else None
            if tracked is not None and len(data) <= tracked:
                if grandfathered is not None:
                    grandfathered.append(path)
                continue
            out.append(f"{path}: {len(data)} bytes > {'STATE_REFERENCE_BLOB_MAX_BYTES' if reference else 'STATE_BLOB_MAX_BYTES'}")
    return out
