"""EM brief for the warp --ask arm: load, bound and render one clause every composed prompt prefixes."""

from __future__ import annotations

import hashlib
import os
import re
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
    """The brief inputs cannot be admitted; the message names the offending flag or path.

    ``reason`` is the typed context-path verdict id (see ``classify_context_path``) when the refusal
    came from a context path, else None. ``locations`` is the rulings-gate hit list of
    ``labelled_locations``, empty for any other refusal."""

    def __init__(
        self, message: str, reason: str | None = None, locations: Sequence[dict] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.locations: list[dict] = list(locations or [])


@dataclass(frozen=True)
class EmBrief:
    """``source`` is ``"inline"`` or the repo-relative brief-file path; ``context`` is repo-relative,
    except a session-scratchpad file, which is carried as an absolute posix path."""

    text: str
    source: str
    context: tuple[str, ...]
    advisories: tuple[str, ...] = ()
    session_id: str = ""
    session_provenance: str = ""
    context_checks: tuple[dict, ...] = ()


IN_REPO = "in-repo"
OWN_SCRATCHPAD = "own-scratchpad"
SESSION_ID_MISSING = "session-id-missing"
OTHER_SESSION_SCRATCHPAD = "other-session-scratchpad"
UNSUPPORTED_SCRATCH_SHAPE = "unsupported-scratch-shape"
OUTSIDE_REPO = "outside-repo"


@dataclass(frozen=True)
class ContextVerdict:
    """One typed answer to "may this caller's session read this ``--context`` file".

    ``reason`` is one of the module's reason ids; ``path`` is the resolved file and ``carried`` the form
    recorded on the receipt (repo-relative, or absolute posix for own scratchpad); ``message`` is the
    refusal text, empty when admitted."""

    reason: str
    path: Path
    carried: str
    message: str = ""

    @property
    def admitted(self) -> bool:
        return self.reason in (IN_REPO, OWN_SCRATCHPAD)


def _in_repo(repo_root: Path, raw: str) -> tuple[Path, str | None]:
    root = repo_root.resolve()
    # A Windows-typed backslash path names the same file on every host.
    p = Path(raw.replace("\\", "/"))
    resolved = (p if p.is_absolute() else root / p).resolve()
    try:
        return resolved, resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved, None


def _rel(repo_root: Path, raw: str, flag: str) -> tuple[Path, str]:
    resolved, rel = _in_repo(repo_root, raw)
    if rel is None:
        raise EmBriefRefused(f"{flag} {raw}: outside the repo root; accepted: a file inside the repo")
    return resolved, rel


def _scratch_layout(resolved: Path) -> tuple[str, ...] | None:
    """Components below a temp root when ``resolved`` has the ``claude[-<uid>]/<x>/<y>/scratchpad/..`` shape."""
    from coordinator_core.bash_guards._write_bump_applicability import _all_temp_roots

    try:
        real = os.path.normcase(os.path.realpath(str(resolved)))
        for root in _all_temp_roots():
            base = os.path.normcase(os.path.realpath(str(root)))
            cut = next((k for k in range(len(real) + 1) if real[:k].casefold() == base.casefold()), None)
            if cut is None or not real[cut:].startswith(os.sep):
                continue
            parts = tuple(real[cut + 1:].split(os.sep))
            first = parts[0].casefold()
            if len(parts) >= 5 and (first == "claude" or first.startswith("claude-")) and parts[3].casefold() == "scratchpad":
                return parts
    except (OSError, ValueError):
        return None
    return None


def _session_id_missing_message(raw: str) -> str:
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    return (
        f"--context {raw}: session id missing; an external file is admitted only from the caller's own session "
        f"scratchpad and no session id resolved. Set one of {', '.join(SESSION_ENV_PRECEDENCE)}"
    )


def classify_context_path(repo_root: Path, raw: str, session_id: str) -> ContextVerdict:
    """Classify one ``--context`` path for the caller session ``session_id`` ("" when none resolved).

    The one decision the CLI precheck and the emit share: admitted are an in-repo file and a file under
    ``<tempdir>/claude/<slug>/<session_id>/scratchpad/`` (the ``<scratchpad>/`` token resolves to the latter).
    The numeric ``claude/s/<n>`` layout is never compared to a session id."""
    if not session_id and raw.startswith(SCRATCHPAD_TOKEN + "/"):
        return ContextVerdict(SESSION_ID_MISSING, Path(raw), raw, _session_id_missing_message(raw))
    if session_id and raw.startswith(SCRATCHPAD_TOKEN + "/"):
        rest = raw[len(SCRATCHPAD_TOKEN) + 1:]
        base = Path(tempfile.gettempdir()).resolve() / "claude"
        for pad in sorted(base.glob(f"*/{session_id}/scratchpad")):
            resolved = (pad / rest).resolve()
            if _own_scratchpad(resolved, session_id) and resolved.exists():
                return ContextVerdict(OWN_SCRATCHPAD, resolved, resolved.as_posix())
        return ContextVerdict(
            OUTSIDE_REPO, Path(raw), raw,
            f"--context {raw}: no such file under this session's scratchpad ({session_id})",
        )
    resolved, rel = _in_repo(repo_root, raw)
    if rel is not None:
        return ContextVerdict(IN_REPO, resolved, rel)
    carried = resolved.as_posix()
    if _own_scratchpad(resolved, session_id):
        return ContextVerdict(OWN_SCRATCHPAD, resolved, carried)
    layout = _scratch_layout(resolved)
    if layout is not None and layout[1].casefold() == "s":
        shape = f"{layout[0]}/s/<n>/scratchpad"
        return ContextVerdict(
            UNSUPPORTED_SCRATCH_SHAPE, resolved, carried,
            f"--context {raw}: unsupported-scratch-shape {shape}; its numeric component is not a session id. "
            "Move the file into the repo"
            + (" or this session's own <tempdir>/claude/<slug>/<session-id>/scratchpad/" if session_id else ""),
        )
    if layout is not None:
        if not session_id:
            return ContextVerdict(SESSION_ID_MISSING, resolved, carried, _session_id_missing_message(raw))
        return ContextVerdict(
            OTHER_SESSION_SCRATCHPAD, resolved, carried,
            f"--context {raw}: other-session-scratchpad; it belongs to session {layout[2]}, not this session "
            f"({session_id})",
        )
    accepted = (
        "a file inside the repo or in this session's scratchpad" if session_id else "a file inside the repo"
    )
    return ContextVerdict(
        OUTSIDE_REPO, resolved, carried,
        f"--context {raw}: outside the repo root; accepted: {accepted}"
        + ("" if session_id else "; no session id resolved, so no external file is admitted"),
    )


def _own_scratchpad(resolved: Path, session_id: str) -> bool:
    from coordinator_core.bash_guards.block_subagent_destructive_action import _scratchpad_dir_of

    layout = _scratch_layout(resolved)
    if layout is None or layout[1].casefold() == "s":
        return False
    return _scratchpad_dir_of(str(resolved), session_id) is not None


def session_provenance(session_id: str, *, explicit: bool = False) -> str:
    """Where ``session_id`` came from: ``unresolved``, ``explicit-param`` (the caller's ``params['session_id']``
    claim, ``explicit=True``), ``transport-carried`` (the request's bound identity),
    ``env:<VAR>`` (the first ``SESSION_ENV_PRECEDENCE`` variable holding it) or ``unattributed``."""
    if not session_id:
        return "unresolved"
    if explicit:
        return "explicit-param"
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE, canonical_session_env_value, carried_session_id

    if carried_session_id() == session_id:
        return "transport-carried"
    for var in SESSION_ENV_PRECEDENCE:
        value = os.environ.get(var, "")
        if value and canonical_session_env_value(var, value) == session_id:
            return f"env:{var}"
    return "unattributed"


def context_check(repo_root: Path, raw: str, session_id: str) -> dict:
    """The two separate results for one ``--context`` path: ``precheck_exists`` (a stat only, never identity)
    and ``bound_to_caller`` (True only for the caller's own session scratchpad, None for an in-repo file,
    which needs no binding), plus the typed ``reason`` and the ``carried`` form."""
    verdict = classify_context_path(repo_root, raw, session_id)
    return {
        "path": raw,
        "precheck_exists": verdict.path.is_file(),
        "bound_to_caller": None if verdict.reason == IN_REPO else verdict.reason == OWN_SCRATCHPAD,
        "reason": verdict.reason,
    }


def recompute_precheck(
    repo_root: Path, claimed: Sequence[dict], declared: Sequence[str], session_id: str,
) -> list[dict]:
    """The precheck evidence the receipt records, recomputed at emit for the caller session: only entries
    whose ``path`` the brief declares survive, and no caller-supplied verdict field is copied."""
    wanted = {str(c) for c in declared}
    return [
        context_check(repo_root, str(c.get("path")), session_id)
        for c in claimed
        if isinstance(c, dict) and str(c.get("path")) in wanted
    ]


def _context_path(repo_root: Path, raw: str, session_id: str) -> tuple[Path, str]:
    """Resolved path and carried form for an admitted context file; the typed refusal otherwise."""
    verdict = classify_context_path(repo_root, raw, session_id)
    if not verdict.admitted:
        raise EmBriefRefused(verdict.message, reason=verdict.reason)
    return verdict.path, verdict.carried


def _source_line(source_text: str, line_text: str, row_id: str | None) -> int | None:
    """1-based line of ``source_text`` holding ``line_text`` (stripped), searched from the row's
    ``- id: <row_id>`` line forward so a repeated line names this row's, not an earlier row's."""
    lines = source_text.splitlines()
    start = 0
    if row_id:
        anchor = re.compile(rf"^\s*-\s+id:\s*['\"]?{re.escape(row_id)}['\"]?\s*$")
        start = next((i for i, ln in enumerate(lines) if anchor.match(ln)), 0)
    want = line_text.strip()
    if not want:
        return None
    for i in range(start, len(lines)):
        if lines[i].strip() == want:
            return i + 1
    for i in range(start, len(lines)):
        if want in lines[i]:
            return i + 1
    return None


def _remap_defect_lines(
    reply: dict, text: str, source_path: str, source_text: str | None, row_id: str | None,
) -> str:
    """``reply['message']`` with each defect's ``<source_path>:<text line>`` rewritten to the plan-file
    line, or ``<source_path>#row line <n>`` when the line is not found in ``source_text``."""
    message = str(reply.get("message", "refused by rulings.gate"))
    text_lines = text.split("\n")
    mapping: dict[str, str] = {}
    for d in reply.get("citation_defects") or []:
        n = d.get("line") if isinstance(d, dict) else None
        if not isinstance(n, int) or n <= 0:
            continue
        old = f"{source_path}:{n}"
        found = None
        if source_text is not None and n <= len(text_lines):
            found = _source_line(source_text, text_lines[n - 1], row_id)
        mapping[old] = f"{source_path}:{found}" if found else f"{source_path}#row line {n}"
    if not mapping:
        return message
    pattern = re.compile("|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)) + r"(?!\d)")
    return pattern.sub(lambda m: mapping[m.group(0)], message)


def labelled_locations(reply: dict, source: str) -> list[dict]:
    """Each ``rulings.gate`` location of ``reply`` as ``{source, sentence, line, text, ruling, kind}``:
    ``source`` names the field or file the gated text came from, ``sentence`` is the flagged phrase and
    ``kind`` the detector reason (``silent_override_value``) or, for a deferral or defect, its own kind."""
    out: list[dict] = []
    for loc in reply.get("locations") or []:
        if not isinstance(loc, dict):
            continue
        kind = loc.get("reason") if loc.get("kind") == "contradicted" else loc.get("kind")
        out.append({
            "source": source,
            "sentence": str(loc.get("phrase", "")),
            "line": loc.get("line"),
            "text": str(loc.get("text", "")),
            "ruling": str(loc.get("ruling") or ""),
            "kind": str(kind or ""),
        })
    return out


def location_clause(loc: dict) -> str:
    """One refusal-message clause for a location of ``labelled_locations``:
    ``[<source> line <n>: "<sentence>" -> <ruling> (<kind>)]``."""
    ruling = f" -> {loc['ruling']}" if loc.get("ruling") else ""
    return f'[{loc["source"]} line {loc["line"]}: "{loc["sentence"]}"{ruling} ({loc["kind"]})]'


def ruling_refusal(
    repo_root: Path, text: str, *, sizing: str | None = None, run_id: str | None = None,
    source_path: str | None = None, source_text: str | None = None, row_id: str | None = None,
) -> str | None:
    """The refusal when ``text`` (a brief or composed stage prompt) tells workers to relax, contradict
    or mis-cite a standing PM verbatim or ruling (``rulings.gate``), else None. Fulfil the verbatim or
    halt with ``protest_pm_verbatim``; a gate that cannot run refuses nothing.

    With ``source_path`` the defect locations read ``<source_path>:<line>`` of that file: ``source_text``
    is the file's text, and ``row_id`` anchors the search at the row's ``- id:`` line when ``text`` is one
    plan row. The refusal ends with the judged text's sha256."""
    return _ruling_refusal_parts(
        repo_root, text, sizing=sizing, run_id=run_id, source_path=source_path,
        source_text=source_text, row_id=row_id, source="",
    )[0]


def ruling_refusal_detail(
    repo_root: Path, text: str, *, source: str, sizing: str | None = None, run_id: str | None = None,
    source_path: str | None = None, source_text: str | None = None, row_id: str | None = None,
) -> tuple[str | None, list[dict]]:
    """``(refusal, locations)`` as ``ruling_refusal`` judges ``text``, with ``source`` labelling each
    location (``labelled_locations``). The refusal text appends one ``location_clause`` per location;
    both are empty when nothing refuses."""
    return _ruling_refusal_parts(
        repo_root, text, sizing=sizing, run_id=run_id, source_path=source_path,
        source_text=source_text, row_id=row_id, source=source,
    )


_FLAG_ONLY_DEFECT_KINDS = frozenset({"authority_laundering"})


def _flag_only_refusal(reply: dict) -> bool:
    """True when the refusal rests only on `authority_laundering` citation defects.

    trap: clears are per-sentence hash, so each halt-fix rewording re-tripped the same defect and looped a run
    (4c1bbc, four halts, three APM does_not_rewrite rulings; example-game-repo PM 2026-12-14 15:10Z ordered blocks removed).
    """
    if reply.get("deferred") or reply.get("contradicted") or reply.get("unnamed_deferrals"):
        return False
    defects = [d for d in (reply.get("citation_defects") or []) if isinstance(d, dict)]
    return bool(defects) and all(d.get("kind") in _FLAG_ONLY_DEFECT_KINDS for d in defects)


def _ruling_refusal_parts(
    repo_root: Path, text: str, *, sizing: str | None, run_id: str | None, source_path: str | None,
    source_text: str | None, row_id: str | None, source: str,
) -> tuple[str | None, list[dict]]:
    try:
        from coordinator_core.ops.rulings.gate import gate_text

        reply = gate_text(text, Path(repo_root), sizing=sizing, run_id=run_id, path=source_path or None)
    except Exception:  # noqa: BLE001 - an unreadable register never blocks a brief on its own account
        import logging

        logging.getLogger(__name__).warning("PM-ruling gate could not run: fail-open", exc_info=True)
        return None, []
    if reply.get("verdict") != "refuse":
        return None, []
    if _flag_only_refusal(reply):
        import logging

        logging.getLogger(__name__).warning("PM-ruling gate flag (not a halt): %s", reply.get("message", ""))
        return None, []
    kinds = ", ".join(dict.fromkeys(
        str(d.get("kind")) for d in (reply.get("citation_defects") or []) if isinstance(d, dict)
    ))
    message = (
        _remap_defect_lines(reply, text, source_path, source_text, row_id)
        if source_path else str(reply.get("message", "refused by rulings.gate"))
    )
    digest = reply.get("text_sha256")
    refusal = (
        "the brief relaxes, contradicts or mis-cites a standing PM verbatim or ruling"
        + (f" ({kinds})" if kinds else "")
        + f": {message}"
        + (f" (judged text_sha256 {digest})" if digest else "")
    )
    if not source:
        return refusal, []
    locations = labelled_locations(reply, source)
    return refusal + "".join(f" {location_clause(loc)}" for loc in locations), locations


def load_em_brief(
    repo_root: Path,
    *,
    brief: str | None,
    brief_file: str | None,
    context: Sequence[str] = (),
    session_id: str = "",
    session_explicit: bool = False,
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

    reason = fallback_refusal(text)
    locations: list[dict] = []
    if reason is None:
        reason, locations = ruling_refusal_detail(
            repo_root, text, source=f"em_brief:{source}" if brief_file else "em_brief",
            source_path=source if brief_file else None, source_text=text if brief_file else None,
        )
    if reason is not None:
        raise EmBriefRefused(reason, locations=locations)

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
    checks: list[dict] = []
    for raw in ctx_paths:
        path, rel = _context_path(repo_root, raw, session_id)
        if not path.is_file():
            raise EmBriefRefused(f"--context {raw}: no such file")
        ctx_rel.append(rel)
        checks.append(context_check(repo_root, raw, session_id))
    return EmBrief(
        text=text, source=source, context=tuple(ctx_rel), advisories=tuple(advisories),
        session_id=session_id, session_provenance=session_provenance(session_id, explicit=session_explicit), context_checks=tuple(checks),
    )


def brief_file_missing(repo_root: Path, brief_file: str | None) -> bool:
    """True when `brief_file` names an in-repo path that is not a file; a path outside the repo still refuses."""
    return bool(brief_file) and not _rel(repo_root, brief_file, "--brief-file")[0].is_file()


def check_em_brief_paths(
    repo_root: Path, *, brief_file: str | None, context: Sequence[str] = (), session_id: str,
) -> list[dict]:
    """Refuse a --brief-file or --context path that emit would refuse or that is absent: stats only, no read.

    ``session_id`` is the resolved caller session, the same value emit binds. Returns the ``context_check``
    result of each admitted ``--context`` path."""
    named = [("--brief-file", brief_file)] if brief_file else []
    checks: list[dict] = []
    for flag, raw in named + [("--context", c) for c in context if c]:
        path, _ = _context_path(repo_root, raw, session_id) if flag == "--context" else _rel(repo_root, raw, flag)
        if not path.is_file():
            raise EmBriefRefused(f"{flag} {raw}: no such file")
        if flag == "--context":
            checks.append(context_check(repo_root, raw, session_id))
    return checks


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
    if b.session_provenance:
        fields["caller_session"] = {"id": b.session_id, "provenance": b.session_provenance}
        fields["context_checks"] = [dict(c) for c in b.context_checks]
    return fields
