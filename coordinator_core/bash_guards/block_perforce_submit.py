"""coordinator_core.bash_guards.block_perforce_submit -- PreToolUse(Bash,
PowerShell) hard deny: no shell command puts a changelist on Perforce from a
box under the no-submit policy.

Box policy (PM, 2026-10-05): FIFA code may be read, synced, built, run and
edited locally; it is never submitted. A shelve is server-visible, so it is
denied with the submit. ``check_mcp`` also exposes the same floor for named
Example-Game-Repo source-control operations; arbitrary MCP argument text is never shell code.

Armed by either (a) any registered external workspace with vcs = p4
(`external_workspaces.<name>.vcs`), which holds even when the policy key is
empty, or (b) the machine-local key `policy.p4_no_submit` (a list of the box's
depot identifiers). Neither: allow; an unreadable registry fails closed. Armed: deny regardless of which
server or client the command names (fail closed), for
  - `p4 [global opts] <verb>` where verb writes to the server
    (`SERVER_WRITE_VERBS`), and `git p4 submit` / `git-p4 submit`;
  - a p4 command whose subcommand is hidden behind `$(...)`, backticks or a
    variable;
  - a P4Python submit/shelve name, unless the whole Bash command is one search
    command (``_is_single_search``).
`sync`, `edit`, `revert`, `opened`, `unshelve`, `resolve` and text that only
mentions p4 (`echo "p4 submit"`, `grep "p4 submit"`) are allowed.

No override: the PM made it a hard requirement.
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling,
    resolve_command_positions,
    token_matches_binary,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
_POSIX_QUOTING_TOOL_NAMES = ("Bash",)
PRIORITY = 42

POLICY_KEY = "policy.p4_no_submit"

#: Verbs that write a changelist, or its content, to the server.
SERVER_WRITE_VERBS = frozenset(
    {"submit", "shelve", "reshelve", "populate", "unsubmit", "resubmit", "obliterate"}
)
#: p4 global options that take a value.
_P4_GLOBAL_OPT_WITH_ARG = frozenset(
    {"-c", "-C", "-d", "-H", "-L", "-p", "-P", "-Q", "-r", "-u", "-x", "-z"}
)
_PRE_FILTER_RE = re.compile(r"(?i)\bp4|submit|shelve|populate")
_P4PYTHON_RE = re.compile(
    r"""(?ix)
    \brun_(?:submit|shelve|populate)\b
    | \bsave_submit\b
    | \brun\(\s*['"](?:submit|shelve|reshelve|populate)['"]
    """
)


def _registers_p4_workspace() -> bool:
    """True when any registered external workspace has vcs == p4."""
    from coordinator_core.machine_resolver import external_workspace_roots

    return any(
        str(entry.get("vcs", "")).strip().lower() == "p4"
        for entry in external_workspace_roots().values()
    )


def _armed() -> bool:
    from coordinator_core.machine_resolver import (
        external_workspace_registry_readable,
        load_flat_registry_file,
        registry_dir,
    )

    try:
        if _registers_p4_workspace() or not external_workspace_registry_readable():
            return True
    except Exception:  # noqa: BLE001 -- an unreadable registry cannot prove the box unarmed
        return True
    try:
        reg_dir = registry_dir()
        for fname in ("registry.local.toml", "registry.toml"):
            flat = load_flat_registry_file(reg_dir / fname)
            if POLICY_KEY in flat:
                return bool(flat[POLICY_KEY])
    except Exception:  # noqa: BLE001 -- an unreadable registry cannot prove the box unarmed
        return True
    return False


def _hidden(tok: str) -> bool:
    return tok.startswith("$") or "$(" in tok or "`" in tok or tok.startswith("%")


def _p4_offence(tokens: List[str]) -> Optional[str]:
    if not tokens:
        return None
    if token_matches_binary(tokens[0], "git-p4") or (
        token_matches_binary(tokens[0], "git") and len(tokens) > 1 and tokens[1] == "p4"
    ):
        rest = tokens[1:] if token_matches_binary(tokens[0], "git-p4") else tokens[2:]
        return "git p4 submit" if rest and rest[0].lower() == "submit" else None
    if not token_matches_binary(tokens[0], "p4"):
        return None
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 2 if tokens[i] in _P4_GLOBAL_OPT_WITH_ARG else 1
    if i >= len(tokens):
        return None
    verb = tokens[i]
    if _hidden(verb):
        return f"p4 {verb} (subcommand not readable)"
    verb = verb.lower()
    return f"p4 {verb}" if verb in SERVER_WRITE_VERBS else None


#: Shell syntax a released search command may hold only inside single quotes.
_SHELL_CHARS = frozenset("\n;&|<>`$(){}\\")


def _is_single_search(cmd: str) -> bool:
    """True when all of ``cmd`` is one grep, rg or ``git grep`` command with no
    option that runs a program or writes a file. Any doubt is False."""
    quote = ""
    glob = False
    for c in cmd:
        glob = glob or (not quote and c in "*?[")
        if quote == "'":
            if c == "'":
                quote = ""
        # An unquoted `#` starts a comment, whose quotes would desync this scan.
        elif c in _SHELL_CHARS or (c == "#" and not quote):
            return False
        elif quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
    if quote:
        return False
    words = cmd.split() if exceeds_tokenizable_ceiling(cmd) else shlex.split(cmd)
    if words[:1] in (["grep"], ["egrep"], ["fgrep"]):
        return True
    # An unquoted glob can expand to a planted file named like a refused option.
    if glob:
        return False
    if words[:1] == ["rg"]:
        # `-z` / `--search-zip` runs external decompressors.
        return not any(
            a.startswith(("--pre", "--hostname-bin", "--search-zip")) or re.match(r"-[^-]*z", a) for a in words[1:]
        )
    if words[:2] == ["git", "grep"]:
        # git accepts abbreviated long options; `-O` also hides in a short-flag cluster.
        return not any(a.startswith(("--op", "--textc")) or re.match(r"-[^-]*O", a) for a in words[2:])
    return False


def _offence(cmd: str, tool_name: str) -> Optional[str]:
    for resolved in resolve_command_positions(cmd):
        found = _p4_offence(resolved.tokens)
        if found:
            return found
    m = _P4PYTHON_RE.search(cmd)
    if m is None or (tool_name in _POSIX_QUOTING_TOOL_NAMES and _is_single_search(cmd)):
        return None
    return f"P4Python `{m.group(0)}`"


ANCHOR = "P4-SUBMIT-AND-SHELVE-ARE-DENIED-ON-A-NO-SUBMIT-BOX"


def _deny_record(what: str) -> Any:
    from coordinator_core.bash_guards._rewrite_support import _deny_record as _build
    from coordinator_core.guard_messages.alternative_record import EscalationRoute

    return _build(
        "block-perforce-submit",
        f"BLOCKED: {what} writes to Perforce; this box never submits. {ANCHOR}.",
        (
            EscalationRoute(
                report_what="the changelist, left opened locally",
                authorize_what="a human submitting it",
            ),
        ),
        em_text=(
            f"BLOCKED: {what} writes to Perforce; this box never submits. {ANCHOR}. "
            "Alternative: leave the change opened; a human submits it."
        ),
    )


def check(payload: Dict[str, Any]) -> Any:
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd or not _PRE_FILTER_RE.search(cmd):
        return None
    offence = _offence(cmd.replace("\r", ""), payload["tool_name"])
    if offence is None or not _armed():
        return None
    return _deny_record(offence)


def check_mcp(payload: Dict[str, Any]) -> Any:
    """Recognize explicit Example-Game-Repo submit/shelve tools, sharing box policy.

    Domain dispatchers and Python indirection need their own native contracts;
    this deliberately does not scan descriptions or changelist text for verbs.
    """
    name = payload.get("tool_name")
    if not isinstance(name, str) or not name.startswith("mcp__"):
        return None
    parts = name.split("__", 2)
    if len(parts) != 3 or "holodeck" not in parts[1].lower():
        return None
    operation = parts[2].lower()
    if not re.fullmatch(r"source_control_(?:submit|shelve|check_?in)\w*|(?:submit|shelve)_changelist", operation):
        return None
    return _deny_record(f"MCP {operation}") if _armed() else None
