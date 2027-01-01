"""PostToolUse op: name each new or changed Python function that declares no return, and lint an edited hooks.json."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

from coordinator_core._hook_envelope import no_advisory, payload_of, post_advisory
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES
from coordinator_core.ipc import register_op
from coordinator_core.warm.caller_context import resolve_caller_context

MIRROR_PREFIXES = ("coordinator/bin/", "coordinator/lib/")
MIRROR_NOTE = "agent-klabauter-authored mirror: declare the return in agent-klabauter, not here"
TY_TIMEOUT_S = 5.0
TY_MAX_LINES = 5  # bounded further by INJECTOR_CAP_BYTES in _bounded


def _load_script(plugin_root: Optional[str], name: str, module_name: str) -> Optional[ModuleType]:
    if not plugin_root:
        return None
    path = Path(plugin_root) / "scripts" / name
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # trap: @dataclass resolves its own module through sys.modules
    spec.loader.exec_module(module)
    return module


def _is_hooks_json(path: Path) -> bool:
    return path.name == "hooks.json" and path.parent.name == "hooks"


def _check_hooks_json(path: Path, plugin_root: Optional[str]) -> Optional[str]:
    """Unlisted and pending-port non-door registrations of the edited hooks.json, or None."""
    if not path.is_file():
        return None
    lint = _load_script(plugin_root, "hook_door_lint.py", "_hook_door_lint")
    if lint is None:
        return None
    lines = []
    for f in lint.findings(hooks_json=path):
        where = f"{f['event']} [{f['matcher']}] {f['script']}"
        if f["status"] == "unlisted":
            lines.append(f"UNLISTED non-door registration: {where}")
        elif f["status"] == "pending-port":
            lines.append(f"pending-port: {where}")
    if not lines:
        return None
    return _bounded("WARM-DOOR-DEFAULT (A-HOOK-REGISTRATION-DEFAULTS-TO-THE-WARM-ENGINE-DOOR):", lines)


def _bounded(header: str, lines: list[str]) -> str:
    """`header` plus as many of `lines` as fit INJECTOR_CAP_BYTES; the rest is counted, not pasted."""
    kept: list[str] = []
    for i, line in enumerate(lines):
        rest = len(lines) - i - 1
        tail = f"\n(+{rest} more: rerun the gate on this file)" if rest else ""
        if len(("\n".join([header, *kept, line]) + tail).encode("utf-8")) > INJECTOR_CAP_BYTES:
            dropped = len(lines) - len(kept)
            return "\n".join([header, *kept]) + f"\n(+{dropped} more: rerun the gate on this file)"
        kept.append(line)
    return "\n".join([header, *kept])


def _anchor_dir(file_path: Path, cwd: Optional[str]) -> Path:
    """The file's own directory when it exists (its repo is the one that matters), else cwd."""
    if file_path.parent.is_dir():
        return file_path.parent
    return Path(cwd) if cwd else file_path.parent


def check(file_path: str, cwd: Optional[str] = None, plugin_root: Optional[str] = None) -> Optional[str]:
    """The advisory text for `file_path`, or None when it is clean, out of scope or unreadable."""
    path = Path(file_path)
    if _is_hooks_json(path):
        return _check_hooks_json(path, plugin_root)
    if path.suffix != ".py":
        return None
    gate = _load_script(plugin_root, "declaration_gate.py", "_declaration_gate")
    if gate is None:
        return None
    top = show_toplevel(str(_anchor_dir(path, cwd)))
    if top is None:
        return None
    repo_root = Path(top)
    abs_path = path if path.is_absolute() else repo_root / path
    if not abs_path.is_file():
        return None
    try:
        if not gate._is_scannable(gate._relative(repo_root, abs_path)):
            return None
    except ValueError:
        return None
    # external-constraint: an installed plugin may be older than this engine and have no `after_edit`.
    after_edit = getattr(gate, "after_edit", None)
    findings = after_edit(repo_root, abs_path) if after_edit else gate.scan(repo_root, [abs_path], "HEAD")[0]
    lines = []
    for f in findings:
        line = gate._render(f)
        if f["path"].startswith(MIRROR_PREFIXES):
            line += f" [{MIRROR_NOTE}]"
        lines.append(line)
    ty = gate.run_ty([abs_path], TY_TIMEOUT_S)
    if ty.ran and ty.returncode not in (0, None) and ty.output:
        lines.append("ty: " + " | ".join(ty.output.splitlines()[:TY_MAX_LINES]))
    if not lines:
        return None
    return _bounded("DECLARATION-GATE (A-NEW-PYTHON-FUNCTION-DECLARES-ITS-RETURN):", lines)


@register_op("hooks.postuse_declaration_gate")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        tool_input = payload.get("tool_input")
        file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        cwd = payload.get("cwd")
        if isinstance(file_path, str) and file_path:
            text = check(
                file_path,
                cwd if isinstance(cwd, str) else None,
                resolve_caller_context(payload).plugin_root,
            )
            if text:
                return post_advisory(text)
    except Exception:
        pass
    return no_advisory()
