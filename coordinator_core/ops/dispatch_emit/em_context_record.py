"""The EM-context body recorded by digest at submit, so a fire that lost the brief text can recover it.

The record lives at the repo-relative `state/em-context/<digest>.md`, durable and outside `scratch/` (reaped).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.sizing_intake_contract import _em_body, em_context_digest

RECORD_DIR = "state/em-context"
RECOMPOSE_ACTION = "recompose"

SITE_INLINE_MISSING_BLOCK = "inline-brief-missing-block"
SITE_BRIEF_FILE_MISSING = "brief-file-missing"
SITE_BRIEF_FILE_MISSING_BLOCK = "brief-file-missing-block"
SITE_TRUNCATED = "em-brief-truncated"
SITE_NO_BRIEF = "no-brief-carried"
SITE_RECORD_MISSING = "record-missing"


def _record_path(root: Path, digest: str) -> Path:
    return Path(root) / RECORD_DIR / f"{digest}.md"


def record(root: Path, body: str) -> str:
    """Write the EM-context body to `state/em-context/<digest>.md` and return its digest; idempotent."""
    text = _em_body(body)
    digest = em_context_digest(text)
    path = _record_path(root, digest)
    if recorded(root, digest) is None:
        atomic_write_bytes(path, text.encode("utf-8"))
    return digest


def recorded(root: Path, digest: str) -> Optional[str]:
    """The body recorded under `digest`, or None when absent or its content does not hash to `digest`; a digest that is not a bare hex name never reads outside the record dir."""
    if not isinstance(digest, str) or not (digest.isascii() and digest.isalnum()):
        return None
    try:
        text = _record_path(root, digest).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if em_context_digest(text) == digest else None


def drop_site(params: dict, em_brief_text: Optional[str], root: Path) -> str:
    """Which carrier lost the EM-context block for `params`' digest, as one of the SITE_* names.

    `brief-file-missing[-block]:<path>` names the spill file; `record-missing` is appended after the carrier
    site when no body is recorded under the digest."""
    if params.get("ask_brief"):
        site = SITE_INLINE_MISSING_BLOCK
    elif params.get("ask_brief_file"):
        rel = str(params["ask_brief_file"])
        try:
            (Path(root) / rel).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            site = f"{SITE_BRIEF_FILE_MISSING}:{rel}"
        else:
            site = f"{SITE_BRIEF_FILE_MISSING_BLOCK}:{rel}"
    elif em_brief_text:
        site = SITE_TRUNCATED
    else:
        site = SITE_NO_BRIEF
    if recorded(root, str(params.get("em_context_digest") or "")) is None:
        return f"{site}+{SITE_RECORD_MISSING}"
    return site
