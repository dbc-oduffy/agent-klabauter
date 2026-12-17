"""The Research Rules line a headless scout prompt carries, and the zero-research verdict on its reply.

`research-rules-gate.py` ships only in the installed plugin, so a scout cannot find it from the repo; the
engine resolves its absolute path from the plugin root at compose time and names it, with the chunk files
and the output path, in the prompt. A root or script that does not resolve is a typed refusal line naming
the root, never a repo-relative guess.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

SCOUT_STAGES = {
    "coordinator:repo-scout": "scout",
    "coordinator:research-scout": "scout",
    "coordinator:prior-art-checker": "prior-art",
}
GATE_REL = ("pipelines", "deep-research", "research-rules-gate.py")
GATE_NAME = GATE_REL[-1]
REFUSAL = "Research Rules: REFUSED"

_CHUNK_FILE = re.compile(r"[\w./\\:-]*(?:chunk|inventory)[\w./\\-]*\.md", re.IGNORECASE)
_BLOCKED_REPLY = re.compile(r"^\W*(?:scout\s+)?blocked\b", re.IGNORECASE)


def resolve_gate() -> tuple[Optional[Path], str]:
    """`(gate path, "")` when the plugin root resolves and holds the gate script, else `(None, reason)`."""
    from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

    root = resolve_plugin_root()
    if not root:
        return None, "plugin root unresolved (CLAUDE_PLUGIN_ROOT unset and no installed coordinator plugin found)"
    gate = Path(root).joinpath(*GATE_REL)
    if not gate.is_file():
        return None, f"{GATE_NAME} not found under plugin root {root}"
    return gate, ""


def gate_line(agent_type: Optional[str], prompt: str, artifact_dir: Path) -> str:
    """The Research Rules line for a scout persona's prompt; "" for any other agent or a prompt that
    already names the gate script."""
    stage = SCOUT_STAGES.get(agent_type or "")
    if stage is None or GATE_NAME in prompt:
        return ""
    artifact_dir = Path(artifact_dir)
    gate, reason = resolve_gate()
    if gate is None:
        return f"{REFUSAL} -- {reason}. Run no research; reply `Scout BLOCKED: {reason}`."
    brief = artifact_dir / "prompt.txt"
    chunks = sorted(dict.fromkeys(_CHUNK_FILE.findall(prompt)))
    chunk_text = ", ".join(chunks) if chunks else f"none named in the dispatch; the brief is {brief}"
    return (
        f"Research Rules: run `python \"{gate}\" brief --stage {stage} --brief \"{brief}\"` first and follow what it "
        f"prints. Chunk files: {chunk_text}. Output path: {artifact_dir / 'last.txt'} (your final reply)."
    )


def zero_research_reason(agent_type: Optional[str], reply: Optional[str]) -> Optional[str]:
    """Why a scout's reply is red: it opens `BLOCKED`, so no research ran. None for a non-scout or a real reply."""
    if (agent_type or "") not in SCOUT_STAGES or not isinstance(reply, str):
        return None
    if _BLOCKED_REPLY.match(reply):
        return f"scout ran zero research: {reply.strip()[:300]}"
    return None
