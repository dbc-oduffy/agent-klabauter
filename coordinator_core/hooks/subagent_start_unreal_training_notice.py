"""hooks.subagent_start_unreal_training_notice: SubagentStart Unreal Engine pointer line for declared-UE repos; advisory, fail-open."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES
from coordinator_core.ipc import register_op
from coordinator_core import request_cwd

ADDON_PACKAGE = "project_rag_ue_addon"
MESSAGING_DIR = "ue_messaging"
AGENT_SOLUTION_FILE = "ue-solution-agent.txt"

QUERY_POINTER = (
    "UNREAL ENGINE REPO: your UE training data is unreliable; look each UE fact up with "
    "project_semantic_search (project-rag) before you state it."
)


def _repo_root(cwd: str) -> Optional[Path]:
    start = Path(cwd or request_cwd.current())
    for d in (start, *start.parents):
        if (d / "coordinator.local.md").is_file():
            return d
        if (d / ".git").exists():
            break
    return None


def addon_path(filename: str) -> str:
    """Path of `ue_messaging/<filename>` in the installed addon package, never its content; "" on any failure."""
    try:
        spec = importlib.util.find_spec(ADDON_PACKAGE)
        if spec is None:
            return ""
        for location in spec.submodule_search_locations or ():
            candidate = Path(location) / MESSAGING_DIR / filename
            if candidate.is_file():
                return str(candidate)
    except Exception:
        return ""
    return ""


def notice(cwd: str) -> str:
    """One pointer line: the addon file path when installed, else the example-retrieval-repo query; "" when the repo does not declare unreal-engine."""
    from coordinator_core.ue_project_detection import declared_ue

    root = _repo_root(cwd)
    if root is None or declared_ue(root) is not True:
        return ""
    path = addon_path(AGENT_SOLUTION_FILE)
    if path:
        line = f"UNREAL ENGINE REPO: your UE training data is unreliable; read {path} before any UE fact."
        if len(line.encode("utf-8")) <= INJECTOR_CAP_BYTES:
            return line
    return QUERY_POINTER


@register_op("hooks.subagent_start_unreal_training_notice")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        cwd = payload.get("cwd")
        text = notice(cwd if isinstance(cwd, str) else "")
    except Exception:
        return no_advisory()
    if not text:
        return no_advisory()
    return context_only("SubagentStart", text)
