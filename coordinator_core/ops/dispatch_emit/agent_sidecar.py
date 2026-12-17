"""Per-agent sidecar dir and the heredoc-fallback clause every emitted Workflow agent brief ends with.

Pure functions, stdlib only, no I/O. Never imports ``emit`` (emit imports this module).
"""

from __future__ import annotations

import json
import re
from typing import Optional

from coordinator_core._settings_home import settings_home_basename
from coordinator_core.ops.dispatch_emit import invoke_form

SIDECAR_ROOT = ".coordinator-local/workflow-sidecars"
SIDECAR_DIR_MARKER_PREFIX = "sidecar_dir: "

#: Charset shared with the JS slug in ``sidecar_clause_js``; one literal so they cannot drift.
_SLUG_CHARSET = "A-Za-z0-9._-"
_SLUG_BAD_RE = re.compile(f"[^{_SLUG_CHARSET}]")
_JS_SLUG_EXPR = "String({x}).replace(/[^" + _SLUG_CHARSET + "]/g, '-')"

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

#: invariant: no coordinator CLI is reliably on PATH; a bareword exits 127 and drops every agent to the heredoc.
def _invoke_cli() -> str:
    return f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/{settings_home_basename()}}}/bin/coordinator-invoke"'


_INVOKE_SLOT = "\0invoke\0"
_CLAUSE_HEAD_TEMPLATE = (
    "\n\n"
    "Sidecar dir (yours, always writable): keep run notes there. Write files in it with "
    "`" + _INVOKE_SLOT + " sidecar.write --params-file - <<'JSON'` followed by "
    "`{\"dir\":\"<sidecar_dir>\",\"name\":\"<file>\",\"content\":\"...\"}` and a closing `JSON` line "
    "(JSON-escape newlines and quotes in content). "
    "If that op is unavailable, or the harness denies the Write tool on a file your task declares "
    "or on a file in this dir "
    "(\"Subagents should return findings as text\"), `mkdir -p` the dir and write it with a Bash heredoc, "
    "`cat > <path> <<'EOF'` -- never skip it -- and name the path in your report. "
    "Use the heredoc only for a path the Write tool refused; once Write has written a path, "
    "keep editing it with Write/Edit, never overwrite it by heredoc (blob drift at commit). "
    "A coordinator guard's denial stays a stop; the cat-heredoc advisory is not a denial. "
    "Quote the delimiter; a frontmatter file written this way skips the write guard, "
    "so report it as unvalidated. "
    "No Bash tool: put the content in your reply. "
    "A background-isolation refusal is not that denial: write nothing by Bash, reply `<STATUS>: <row id>`, "
    "then `REPORT-INBAND:`, then the report. "
    "A provisioned `sidecar_path:` file, when you have one, is still where that report goes.\n"
)


_WINDOWS_CLAUSE_HEAD = (
    "\n\n"
    "Sidecar dir (yours, always writable): keep run notes there. Write each file in it with the Write tool, "
    "which creates parent dirs; a file Write has written is edited with Write/Edit afterwards. "
    "Never write a sidecar through the shell: PowerShell does not run POSIX shell syntax. "
    "If the harness denies the Write tool on a file your task declares or on a file in this dir "
    "(\"Subagents should return findings as text\"), or refuses it with the background-isolation message, "
    "write nothing by shell: reply `<STATUS>: <row id>`, then `REPORT-INBAND:`, then the full content. "
    "A coordinator guard's denial stays a stop. "
    "A provisioned `sidecar_path:` file, when you have one, is still where that report goes.\n"
)


def _host_is_windows() -> bool:
    """True when the agent's shell is PowerShell; compose runs on the firing box, so compose-time host is fire-time host."""
    return invoke_form.host_shell() == invoke_form.POWERSHELL


def _clause_head() -> str:
    if _host_is_windows():
        return _WINDOWS_CLAUSE_HEAD
    return _CLAUSE_HEAD_TEMPLATE.replace(_INVOKE_SLOT, _invoke_cli())


def __getattr__(name: str) -> str:
    if name == "_INVOKE_CLI":
        return _invoke_cli()
    if name == "_CLAUSE_HEAD":
        return _clause_head()
    raise AttributeError(name)


def slug(segment: str) -> str:
    """Map every char outside ``[A-Za-z0-9._-]`` to ``-``."""
    return _SLUG_BAD_RE.sub("-", str(segment))


def _checked_segment(name: str, raw: str) -> str:
    seg = slug(raw)
    if not seg or seg in (".", ".."):
        raise ValueError(f"{name} {raw!r} yields an empty or dot-only sidecar path segment")
    if seg.endswith(".") or seg.endswith(" "):
        raise ValueError(f"{name} {raw!r} yields a trailing dot or space; Windows strips it")
    if seg.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"{name} {raw!r} is a Windows reserved device name")
    return seg


def sidecar_dir(workflow: str, run_key: str, label: str) -> str:
    """Repo-relative forward-slash dir, trailing slash: ``<root>/<workflow>/<run_key>/<label>/``.

    Raises ValueError on an empty segment, a trailing dot/space, or a Windows reserved device name.
    """
    parts = [
        _checked_segment("workflow", workflow),
        _checked_segment("run_key", run_key),
        _checked_segment("label", label),
    ]
    return f"{SIDECAR_ROOT}/{'/'.join(parts)}/"


_OWN_DIR_RE = re.compile(r"^sidecar_dir:[ \t]*(\S+)[ \t]*$", re.MULTILINE)
_OWN_FILE_RE = re.compile(r"^(?:sidecar_path|output_path):[ \t]*(\S+)[ \t]*$", re.MULTILINE)
_UNSAFE_PATH_RE = re.compile(r"[*?\[\]{}!\\]|(?:^|/)\.\.(?:/|$)|^/|^[A-Za-z]:|^~")


def own_write_rules(prompt: str, repo_root: str, *, windows: bool) -> list[str]:
    """`Write(...)`/`Edit(...)` allow rules for the sidecar dir and report files `prompt` declares for its own leg.

    The dir is the `sidecar_dir:` marker (it must sit under ``SIDECAR_ROOT``) and admits only its own subtree;
    each `sidecar_path:`/`output_path:` line admits that one file. A declared path that is absolute, climbs
    with `..`, or carries a glob character is ignored, so a prompt never widens its own grant. Each rule is
    spelled with the absolute `repo_root`: POSIX gets the `//abs` form; Windows gets the drive-letter
    forward-slash, drive-letter backslash and `//c/...` forms.
    """
    targets: list[tuple[str, bool]] = []
    for raw in _OWN_DIR_RE.findall(prompt):
        rel = raw.rstrip("/")
        if rel.startswith(SIDECAR_ROOT + "/") and not _UNSAFE_PATH_RE.search(rel):
            targets.append((rel + "/**", True))
    for raw in _OWN_FILE_RE.findall(prompt):
        if not raw.endswith("/") and not _UNSAFE_PATH_RE.search(raw):
            targets.append((raw, False))
    root = str(repo_root).replace("\\", "/").rstrip("/")
    rules: list[str] = []
    for rel, _is_dir in dict.fromkeys(targets):
        full = f"{root}/{rel}"
        if windows:
            drive = re.match(r"^([A-Za-z]):/", full)
            if drive is None:
                continue
            spellings = [full, full.replace("/", "\\"), f"//{drive.group(1).lower()}/{full[3:]}"]
        else:
            spellings = [f"/{full}" if full.startswith("/") else full]
        for spelling in spellings:
            for tool in ("Write", "Edit"):
                rule = f"{tool}({spelling})"
                if rule not in rules:
                    rules.append(rule)
    return rules


#: Agent types that run one `coordinator-invoke` (start_context.RELAY_AGENT_TYPES) and write no run notes.
_OP_RELAY_AGENT_TYPES = frozenset({"coordinator:op-relay", "coordinator:git-commit-agent"})


def clause_applies(agent_type: Optional[str] = None, read_only: bool = False) -> bool:
    """False for an op-relay agent type or a read_only agent: neither writes a sidecar, so neither is handed the heredoc clause."""
    return not (read_only or agent_type in _OP_RELAY_AGENT_TYPES)


def sidecar_clause(dir: str, agent_type: Optional[str] = None, read_only: bool = False) -> str:  # noqa: A002 - name fixed by the plan contract
    """Literal prompt tail starting ``\\n\\n``; its last line is ``sidecar_dir: <dir>``. Empty when `clause_applies` is False."""
    if not clause_applies(agent_type, read_only):
        return ""
    return f"{_clause_head()}{SIDECAR_DIR_MARKER_PREFIX}{dir}"


def sidecar_clause_js(workflow: str, run_key: str, label_js: str) -> str:
    """JS expression yielding the same text as ``sidecar_clause`` for a label known only at fire time.

    ``label_js`` is a JS expression; workflow and run_key are validated and slugged here.
    """
    prefix = sidecar_dir(workflow, run_key, "x")[: -len("x/")]
    head = json.dumps(f"{_clause_head()}{SIDECAR_DIR_MARKER_PREFIX}{prefix}")
    return f"({head} + {_JS_SLUG_EXPR.format(x=label_js)} + '/')"
