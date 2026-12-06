"""One bounded UTF-8 output reader and the terse EM reply shared by worker/persona result assembly."""
import logging
from pathlib import Path
from typing import Optional

from coordinator_core.subagent_sandbox import terse_reply as _terse
from coordinator_core.subagent_sandbox.terse_reply import (
    ADVISORY_TEXT,
    SIDECAR_INVITE_TEXT,
    SIDECAR_MARKER,
    compose_terse_reply,
    extract_structured_fields,
    needs_shaping,
    sidecar_verdict_blank,
)

_LOG = logging.getLogger(__name__)
OUTPUT_LIMIT_BYTES = 1_048_576
SIDECAR_FILENAME = "report.md"
_STATUS_LINE_MAX = 160


def resolve_sidecar(run_dir: Path, assignment: Optional[dict] = None) -> Path:
    """The run's sidecar: ``assignment["sidecar_path"]`` when the caller issued one, else ``run_dir/report.md``."""
    named = (assignment or {}).get("sidecar_path")
    return Path(named) if isinstance(named, str) and named.strip() else Path(run_dir) / SIDECAR_FILENAME


def brief_with_invite(task: str, sidecar_path: Path) -> str:
    """``task`` followed by the sidecar invite and the ``Sidecar: <path>`` marker."""
    return f"{task}\n\n{SIDECAR_INVITE_TEXT}\n{SIDECAR_MARKER}{sidecar_path}\n"


def reply_for_em(text: str, run_dir: Path, sidecar_path: Optional[Path] = None) -> str:
    """Persist the full ``text`` to the sidecar and return the reply for the EM.

    An existing sidecar gains a ``## Run Report`` section; a missing one is created. When ``text`` is over
    budget or carries the report body inline the advisory is logged; the terse reply (status line,
    ``Sidecar: <path>``, the structured fields) replaces ``text`` only while ``terse_reply.SHAPING_ENABLED``
    is true, otherwise ``text`` is returned unchanged.
    """
    sidecar = Path(sidecar_path) if sidecar_path else Path(run_dir) / SIDECAR_FILENAME
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    section = f"\n## Run Report\n\n{text}\n"
    if sidecar.is_file():
        with sidecar.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(section)
    else:
        sidecar.write_text(section.lstrip("\n"), encoding="utf-8", newline="\n")
    if not needs_shaping(text):
        return text
    shaping = bool(_terse.SHAPING_ENABLED)
    _LOG.warning("%s [shaping=%s chars=%d]", ADVISORY_TEXT.format(sidecar_path=sidecar), shaping, len(text))
    if not shaping:
        return text
    first = next(
        (s for s in (line.strip() for line in text.splitlines())
         if s and not s.startswith(("#", "```")) and not extract_structured_fields(s)),
        "run complete",
    )
    return compose_terse_reply(first[:_STATUS_LINE_MAX], str(sidecar), sidecar_verdict_blank(sidecar),
                               fields=extract_structured_fields(text))


def read_output(path: Path) -> tuple[str, dict]:
    with path.open("rb") as stream:
        data = stream.read(OUTPUT_LIMIT_BYTES + 1)
    # Provider stdout is written as UTF-8 by the shared text supervisor. Ignore
    # only a partial multibyte character at the byte boundary, never exceed it.
    text = data[:OUTPUT_LIMIT_BYTES].decode("utf-8", errors="ignore")
    return text, {"output_truncated": len(data) > OUTPUT_LIMIT_BYTES,
                  "output_limit_bytes": OUTPUT_LIMIT_BYTES,
                  "output_bytes": len(text.encode("utf-8"))}
