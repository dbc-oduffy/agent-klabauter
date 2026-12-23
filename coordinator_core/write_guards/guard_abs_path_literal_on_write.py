"""coordinator_core.write_guards.guard_abs_path_literal_on_write -- records, never denies, a write that adds a
literal absolute path or drive root to a text target.

Appends one line to the session repo's ``.coordinator-local/hook-friction.jsonl`` and returns None. A reasoned
``abs-path-ok:`` line is exempt (never for a data root, never in a JSON registry), as is anything under
``archive/`` and the ``**Path:**`` line of a ``scratch/warp/<run>/scope.md``.

Trap: PRIORITY must stay below every advisory that can fire, because the advisory phase stops at the first one
that does.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Optional

CLASS = "advisory"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 2

_GUARD_ID = "guard-abs-path-literal-on-write"
_SHOWN = 3
#: Text past this size, or holding a longer line, is generated or minified: it is not recorded, so the scan stays
#: a small part of the hook deadline. The same goes for a change holding more than `_MAX_FOUND` literals.
_MAX_CHARS = 1_000_000
_MAX_LINE = 20_000
_MAX_FOUND = 500
_SUFFIXES = (
    ".md", ".mdx", ".txt", ".py", ".pyi", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".cmd", ".bat", ".json",
    ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".js", ".mjs", ".cjs", ".ts", ".tsx",
    ".jsx", ".cs", ".cpp", ".h", ".hpp", ".c", ".go", ".rs", ".rb", ".xml", ".html", ".tmpl", ".ipynb",
    ".plist", ".service", ".mcp",
)
_PATH_FIELD_LINE = re.compile(r"^\*\*Path:\*\*[ \t]")


def _parts(target: str) -> tuple:
    return tuple(p.casefold() for p in PureWindowsPath(target).parts)


def _target(tool_input: dict) -> str:
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_scope_path_field(target: str, line_text: str) -> bool:
    parts = _parts(target)
    if len(parts) < 4 or parts[-1] != "scope.md" or parts[-4:-2] != ("scratch", "warp"):
        return False
    return bool(_PATH_FIELD_LINE.match(line_text))


def _is_json_registry(target: str) -> bool:
    path = PureWindowsPath(target)
    if path.suffix.casefold() != ".json":
        return False
    return "machine-local" in _parts(target) or path.stem.casefold().startswith("registry")


def _reconstruct_after(tool_name: str, tool_input: dict, before: str) -> Optional[str]:
    """The written content, or None when the payload cannot be rebuilt."""
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None
    if tool_name == "NotebookEdit":
        if tool_input.get("edit_mode") == "delete":
            return ""
        source = tool_input.get("new_source")
        return source if isinstance(source, str) else None
    edits = [tool_input] if tool_name == "Edit" else tool_input.get("edits")
    if not isinstance(edits, list) or not edits:
        return None
    text = before
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        old, new = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        if old == "":
            if text:
                return None
            text = new
            continue
        if old not in text:
            return None
        text = text.replace(old, new) if edit.get("replace_all") is True else text.replace(old, new, 1)
    return text


def _too_big(text: str) -> bool:
    return len(text) > _MAX_CHARS or any(len(line) > _MAX_LINE for line in text.splitlines())


def _reason(target: str, findings: list, registry_json: bool) -> str:
    from coordinator_core.write_guards._abs_path_literal import RESOLVE_HINT, replacement_hint

    shown = ", ".join(f"`{f.literal}`" for f in findings[:_SHOWN])
    if len(findings) > _SHOWN:
        shown += f", +{len(findings) - _SHOWN} more"
    head = f"{target}: write introduces {len(findings)} literal absolute path(s): {shown}."
    if registry_json:
        return (
            f"{head} {RESOLVE_HINT} A JSON registry cannot carry an `abs-path-ok:` "
            "marker: set the row with `machine-local set <key> <value>` and a reasoned "
            "`abs-path-ok: <reason>` marker in that command."
        )
    parts = [head]
    seen = set()
    for f in findings:
        if f.root_class not in seen:
            seen.add(f.root_class)
            parts.append(replacement_hint(f))
    return " ".join(parts)


def _record(cwd: str, text: str) -> None:
    from coordinator_core.write_guards import _repo_root

    root = Path(_repo_root.resolve_repo_root(cwd) or cwd)
    path = root / ".coordinator-local" / "hook-friction.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "guard_id": _GUARD_ID,
        "event": "PreToolUse",
        "deny_text": text,
        "cwd": cwd,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def check(payload: dict) -> None:
    """Record the absolute-path literals this call adds; always returns None."""
    try:
        tool_name = payload.get("tool_name")
        tool_input = payload.get("tool_input")
        cwd = payload.get("cwd")
        if tool_name not in MATCHERS or not isinstance(tool_input, dict) or not isinstance(cwd, str) or not cwd:
            return None
        target = _target(tool_input)
        if not target.endswith(_SUFFIXES) or "archive" in _parts(target):
            return None
        path = Path(target)
        if not path.is_absolute():
            path = Path(cwd) / path
        before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        after = _reconstruct_after(tool_name, tool_input, before)
        if after is None or _too_big(before) or _too_big(after):
            return None

        from coordinator_core.write_guards._abs_path_literal import is_marked, new_literals

        registry_json = _is_json_registry(target)
        findings = [
            f
            for f in new_literals(before, after, _MAX_FOUND)
            if (registry_json or not is_marked(f.line_text, f)) and not _is_scope_path_field(target, f.line_text)
        ]
        if findings:
            _record(cwd, _reason(target, findings, registry_json))
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the edit
        return None
    return None
