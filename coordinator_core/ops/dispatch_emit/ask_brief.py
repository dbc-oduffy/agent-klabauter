"""EM brief for the warp --ask arm: load, bound and render one clause every composed prompt prefixes."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from coordinator_core.ops.corpus_fallback import fallback_refusal
from coordinator_core.ops.sizing_intake_contract import SCRATCHPAD_TOKEN
from coordinator_core.ops.workflow_scaffold import _js_string_literal

EM_BRIEF_VAR = "_EM_BRIEF"
EM_BRIEF_BYTE_CAP = 16 * 1024
_HEADER = "EM brief for this run — binding context; this prompt's task governs"


class EmBriefRefused(ValueError):
    """The brief inputs cannot be admitted; the message names the offending flag or path."""


@dataclass(frozen=True)
class EmBrief:
    """``source`` is ``"inline"`` or the repo-relative brief-file path; ``context`` is repo-relative,
    except a session-scratchpad file, which is carried as an absolute posix path."""

    text: str
    source: str
    context: tuple[str, ...]
    advisories: tuple[str, ...] = ()


def _rel(repo_root: Path, raw: str, flag: str) -> tuple[Path, str]:
    root = repo_root.resolve()
    # A Windows-typed backslash path names the same file on every host.
    p = Path(raw.replace("\\", "/"))
    resolved = (p if p.is_absolute() else root / p).resolve()
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        accepted = (
            "; accepted: a file inside the repo or in this session's scratchpad"
            if flag == "--context"
            else "; accepted: a file inside the repo"
        )
        raise EmBriefRefused(f"{flag} {raw}: outside the repo root{accepted}") from None
    return resolved, rel


def _in_session_scratchpad(resolved: Path, session_id: str | None) -> bool:
    """True for a file under ``<tempdir>/claude/<project-slug>/<session_id>/scratchpad/``.

    ``session_id=None`` admits any session's scratchpad (existence pre-check only); an empty
    string admits none.
    """
    if session_id != "" and _in_uid_scratchpad(resolved):
        return True
    try:
        parts = resolved.relative_to(Path(tempfile.gettempdir()).resolve()).parts
    except ValueError:
        return False
    if not (len(parts) >= 5 and parts[0] == "claude" and parts[3] == "scratchpad"):
        return False
    return session_id is None or (bool(session_id) and parts[2] == session_id)


def _in_uid_scratchpad(resolved: Path) -> bool:
    """True for a file under ``/tmp/claude-<uid>/s/<n>/scratchpad/`` owned by this uid.

    external-constraint: this harness layout carries no session id, so the binding is the
    uid-owned `claude-<uid>` parent the harness creates per user."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return False
    parts = resolved.parts
    for i, part in enumerate(parts):
        if part == f"claude-{getuid()}" and len(parts) > i + 4 and parts[i + 1] == "s" and parts[i + 3] == "scratchpad":
            return Path(*parts[: i + 1]).stat().st_uid == getuid()
    return False


def _context_path(repo_root: Path, raw: str, session_id: str | None = "") -> tuple[Path, str]:
    """Repo-relative form for an in-repo file; absolute posix form for one in the session's scratchpad."""
    if raw.startswith(SCRATCHPAD_TOKEN + "/") and session_id:
        rest = raw[len(SCRATCHPAD_TOKEN) + 1:]
        base = Path(tempfile.gettempdir()).resolve() / "claude"
        for pad in sorted(base.glob(f"*/{session_id}/scratchpad")):
            resolved = (pad / rest).resolve()
            if _in_session_scratchpad(resolved, session_id) and resolved.exists():
                return resolved, resolved.as_posix()
    try:
        return _rel(repo_root, raw, "--context")
    except EmBriefRefused:
        p = Path(raw.replace("\\", "/"))
        resolved = p.resolve() if p.is_absolute() else None
        if resolved is None or not _in_session_scratchpad(resolved, session_id):
            raise
        return resolved, resolved.as_posix()


def ruling_refusal(
    repo_root: Path, text: str, *, sizing: str | None = None, run_id: str | None = None,
) -> str | None:
    """The refusal when ``text`` (a brief or composed stage prompt) tells workers to relax, contradict
    or mis-cite a standing PM verbatim or ruling (``rulings.gate``), else None. Fulfil the verbatim or
    halt with ``protest_pm_verbatim``; a gate that cannot run refuses nothing."""
    try:
        from coordinator_core.ops.rulings.gate import gate_text

        reply = gate_text(text, Path(repo_root), sizing=sizing, run_id=run_id)
    except Exception:  # noqa: BLE001 - an unreadable register never blocks a brief on its own account
        import logging

        logging.getLogger(__name__).warning("PM-ruling gate could not run: fail-open", exc_info=True)
        return None
    if reply.get("verdict") != "refuse":
        return None
    kinds = ", ".join(dict.fromkeys(
        str(d.get("kind")) for d in (reply.get("citation_defects") or []) if isinstance(d, dict)
    ))
    return (
        "the brief relaxes, contradicts or mis-cites a standing PM verbatim or ruling"
        + (f" ({kinds})" if kinds else "")
        + f": {reply.get('message', 'refused by rulings.gate')}"
    )


def load_em_brief(
    repo_root: Path,
    *,
    brief: str | None,
    brief_file: str | None,
    context: Sequence[str] = (),
    session_id: str = "",
) -> EmBrief | None:
    """None when brief, brief_file and context are all empty; EmBriefRefused otherwise on bad input."""
    if brief and brief_file:
        raise EmBriefRefused("--brief and --brief-file are mutually exclusive")
    ctx_paths = tuple(c for c in context if c)
    if not brief and not brief_file and not ctx_paths:
        return None

    if brief_file:
        path, source = _rel(repo_root, brief_file, "--brief-file")
        if not path.is_file():
            raise EmBriefRefused(f"--brief-file {brief_file}: no such file")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise EmBriefRefused(f"--brief-file {brief_file}: unreadable ({exc.__class__.__name__})") from None
        if not text.strip():
            raise EmBriefRefused(f"--brief-file {brief_file}: empty")
    else:
        text, source = brief or "", "inline"

    reason = fallback_refusal(text) or ruling_refusal(repo_root, text)
    if reason is not None:
        raise EmBriefRefused(reason)

    advisories: list[str] = []
    spill_rel: str | None = None
    if len(text.encode("utf-8")) > EM_BRIEF_BYTE_CAP:
        full = text
        text = full.encode("utf-8")[:EM_BRIEF_BYTE_CAP].decode("utf-8", errors="ignore")
        if brief_file:
            spill_rel = source
        else:
            digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:12]
            spill_path = repo_root / "scratch" / "em-brief-spill" / f"{digest}.md"
            spill_path.parent.mkdir(parents=True, exist_ok=True)
            spill_path.write_text(full, encoding="utf-8", newline="\n")
            spill_rel = spill_path.relative_to(repo_root).as_posix()
        advisories.append(
            f"brief over {EM_BRIEF_BYTE_CAP} bytes: head kept inline, full text at {spill_rel} (read first)"
        )

    ctx_rel: list[str] = [spill_rel] if spill_rel else []
    for raw in ctx_paths:
        path, rel = _context_path(repo_root, raw, session_id)
        if not path.is_file():
            raise EmBriefRefused(f"--context {raw}: no such file")
        ctx_rel.append(rel)
    return EmBrief(text=text, source=source, context=tuple(ctx_rel), advisories=tuple(advisories))


def brief_file_missing(repo_root: Path, brief_file: str | None) -> bool:
    """True when `brief_file` names an in-repo path that is not a file; a path outside the repo still refuses."""
    return bool(brief_file) and not _rel(repo_root, brief_file, "--brief-file")[0].is_file()


def check_em_brief_paths(repo_root: Path, *, brief_file: str | None, context: Sequence[str] = ()) -> None:
    """Refuse a --brief-file or --context path that is outside the repo or absent: stats only, no read."""
    named = [("--brief-file", brief_file)] if brief_file else []
    for flag, raw in named + [("--context", c) for c in context if c]:
        path, _ = _context_path(repo_root, raw, None) if flag == "--context" else _rel(repo_root, raw, flag)
        if not path.is_file():
            raise EmBriefRefused(f"{flag} {raw}: no such file")


def _clause(b: EmBrief) -> str:
    parts = [_HEADER, b.text.strip()]
    if b.context:
        parts.append("Read each context file first: " + ", ".join(b.context))
    return "\n".join(parts) + "\n\n"


def brief_decl_js(b: EmBrief) -> str:
    return f"const {EM_BRIEF_VAR} = {_js_string_literal(_clause(b))};"


def receipt_fields(b: EmBrief) -> dict:
    fields = {
        "source": b.source,
        "sha256": hashlib.sha256(b.text.encode("utf-8")).hexdigest(),
        "context": list(b.context),
    }
    if b.advisories:
        fields["advisories"] = list(b.advisories)
    return fields
