"""coordinator_core.bash_guards.block_home_root_bash_write -- hard-deny twin of
``write_guards.block_home_root_write`` for the Bash and PowerShell surfaces.

Denies a redirect, ``tee`` or write cmdlet that CREATES a file directly in the
home dir. Targets come from the parse-only sink extractors; the predicate and
deny text live in ``write_guards._home_root``. A substring prefilter runs ahead
of tokenising and admits a command only when it can name the home dir (``~``,
``$HOME``, ``USERPROFILE`` or a home literal in native, forward-slash or MSYS
spelling) or when ``cwd`` is itself the home dir, so a relative target is still
judged. Spawns no process. Never fails closed.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    ResolutionConfidence,
    normalize_executable_basename,
    resolve_command_positions,
)
from coordinator_core.bash_guards._write_bump_sink_shapes import resolve_relative
from coordinator_core.bash_guards._dialect import (
    Dialect,
    dialect_from_tool_name,
    resolve_segments_for_dialect,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    _PS_REDIRECT_RE,
    _host_is_windows,
    extract_write_sink_targets_for_segment,
    extract_write_sink_targets_powershell,
    translate_msys_path,
)
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.write_guards._home_root import (
    creates_home_root_entry,
    deny_reason,
    home_roots,
)

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 62

_HOME_TOKENS = ("~", "$home", "${home}", "userprofile", "$env:home")

# Leading home-variable spellings, expanded to the env value before the predicate sees the target.
_HOME_VAR_RE = re.compile(
    r"^(?:\$\{?HOME\}?|\$env:HOME|\$\{?USERPROFILE\}?|\$env:USERPROFILE|%USERPROFILE%)(?=[\\/]|$)",
    re.IGNORECASE,
)


def _home_spellings() -> List[str]:
    """Casefolded forward-slash and MSYS spellings of every home root."""
    out: List[str] = []
    for root in home_roots():
        fwd = root.replace("\\", "/").lower()
        out.append(fwd)
        if len(fwd) > 2 and fwd[1] == ":" and fwd[2] == "/":
            out.append("/" + fwd[0] + fwd[2:])
    return out


def _cwd_is_home(cwd: Optional[str]) -> bool:
    if not cwd:
        return False
    native = translate_msys_path(cwd)
    if native is None:
        return False
    return os.path.normcase(os.path.normpath(native)) in home_roots()


def _prefilter(cmd: str, cwd: Optional[str]) -> bool:
    if _cwd_is_home(cwd):
        return True
    low = cmd.lower()
    if any(tok in low for tok in _HOME_TOKENS):
        return True
    flat = low.replace("\\", "/")
    return any(sp in flat for sp in _home_spellings())


def _expand_home_var(target: str, dialect: Optional[Dialect]) -> str:
    target = target.strip("\"'")
    match = _HOME_VAR_RE.match(target)
    if match:
        name = match.group(0).lower()
        key = "HOME" if "home" in name else "USERPROFILE"
        base = os.environ.get(key) or os.environ.get("HOME") or os.environ.get("USERPROFILE")
        target = (base or "~") + target[match.end():]
    if dialect is Dialect.POWERSHELL:
        target = target.replace("\\", "/")
    return target


_NON_REDIRECT_RE = re.compile(r"\[\[.*?\]\]|\(\([^()]*\)\)")
_ESCAPED_GT_RE = re.compile(r"(?<!\\)\\>")
_CD_HEADS = frozenset({"cd", "pushd", "chdir"})


def _mask_non_redirects(cmd: str) -> str:
    cmd = _NON_REDIRECT_RE.sub(":", cmd)
    return _ESCAPED_GT_RE.sub("_", cmd)


def _cd_destination(tokens: List[str], cwd: Optional[str]) -> Optional[str]:
    """The cwd after a `cd`/`pushd` segment, or None when the destination is not a literal path."""
    args = [t for t in tokens[1:] if not t.startswith("-")]
    if len(args) != 1 or "$" in args[0] or "`" in args[0] or args[0] == "-":
        return None
    dest = translate_msys_path(args[0]) or args[0]
    if cwd is None and not (dest.startswith("~") or os.path.isabs(dest)):
        return None
    resolved = resolve_relative(cwd or "", dest)
    return resolved if resolved and os.path.isabs(resolved) else None


def _bash_targets(cmd: str, cwd: Optional[str]) -> Iterable[Tuple[str, Optional[str]]]:
    """(raw target, cwd in force at that segment); the cwd is None once a `cd` makes it unknowable."""
    for rc in resolve_command_positions(_mask_non_redirects(cmd), preserve_windows_backslashes=_host_is_windows()):
        if rc.confidence == ResolutionConfidence.UNRESOLVED or not rc.tokens:
            continue
        head = normalize_executable_basename(rc.tokens[0])
        if head in _CD_HEADS:
            cwd = _cd_destination(rc.tokens, cwd)
        elif head == "popd":
            cwd = None
        for target in extract_write_sink_targets_for_segment(rc.tokens, head):
            yield target, cwd


def ps_home_var_redirects(tokens: List[str]) -> Iterable[str]:
    """`>`/`>>`/`N>` targets spelled with a leading home variable: the shared extractor drops every `$` target."""
    for i, tok in enumerate(tokens[1:], start=1):
        m = _PS_REDIRECT_RE.match(tok)
        if not m:
            continue
        target = (m.group(1) or (tokens[i + 1] if i + 1 < len(tokens) else "")).strip("\"'")
        if _HOME_VAR_RE.match(target):
            yield target


def _powershell_targets(cmd: str) -> Iterable[str]:
    segments = resolve_segments_for_dialect(cmd, Dialect.POWERSHELL, guard_name="block-home-root-bash-write")
    for tokens, _pipe in segments or ():
        if tokens:
            yield from extract_write_sink_targets_powershell(tokens, tokens[0].lower())
            yield from ps_home_var_redirects(tokens)


def _created_home_entry(cmd: str, cwd: Optional[str], dialect: Optional[Dialect]) -> Optional[str]:
    """The first expanded sink target that creates a home-root entry, else None."""
    if dialect is Dialect.POWERSHELL:
        targets: Iterable[Tuple[str, Optional[str]]] = ((t, cwd) for t in _powershell_targets(cmd))
    else:
        targets = _bash_targets(cmd, cwd)
    for raw, at_cwd in targets:
        target = _expand_home_var(raw, dialect)
        if "$" in target or "`" in target:
            continue
        if creates_home_root_entry(target, at_cwd):
            return target
    return None


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        tool_name = payload.get("tool_name") or ""
        if tool_name not in MATCHERS:
            return None
        tool_input = payload.get("tool_input") or {}
        cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
        cwd = payload.get("cwd")
        if not cmd or not _prefilter(cmd, cwd):
            return None
        target = _created_home_entry(cmd.replace("\r", ""), cwd, dialect_from_tool_name(tool_name))
        if target is None:
            return None
        return _deny(deny_reason(target))
    except Exception:
        return None


def _deny(reason: str) -> Any:
    """The deny record for `reason`; a non-strict guard level returns the leveled envelope instead."""
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, AlternativeRecord, Audience
    from coordinator_core.guard_messages.render import render

    summary, _, offer = reason.partition(" Instead: ")
    record = AlternativeRecord(
        verdict_kind="deny",
        guard_name="block-home-root-bash-write",
        summary=summary,
        em_text=reason,
        members=(
            AdaptableOffer(
                template=offer or "write under <repo>/scratch/ or the session scratchpad.",
                what_to_adapt="<repo>",
            ),
        ),
    )
    envelope = render(record, Audience.EM)
    leveled = apply_guard_level("block-home-root-bash-write", envelope)
    return record if leveled == envelope else leveled
