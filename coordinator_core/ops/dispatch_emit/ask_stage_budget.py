"""Per-stage byte attribution of the composed ask script. It measures only: the size limits are the whole-script pins.

`stage_bytes` splits a composed script's UTF-8 bytes into `planBlitz`, `roadmapBlitz`, `staged`
(prompt bodies read by path; 0 until they are staged) and `core` (the rest). A stage is measured
from its wrap output (`wrap_stage` / `wrap_roadmap_stage`, comment-stripped or not, whichever the
script carries), never by matching JS braces.
"""

from __future__ import annotations

from typing import Mapping, Optional

STAGES = ("planBlitz", "roadmapBlitz", "staged", "core")


def _strip_variants(text: str) -> list[str]:
    from coordinator_core.ops.dispatch_emit import agent_body_dedupe, ask_compose
    from coordinator_core.ops.dispatch_emit.script_text import strip_comment_lines

    stripped = strip_comment_lines(text)
    base = [text, stripped, ask_compose._strip_docblocks(stripped)]
    return base + [agent_body_dedupe.strip_code_indentation(v) for v in base]


def stage_texts(plan_blitz_text: Optional[str] = None, roadmap_text: Optional[str] = None) -> dict[str, str]:
    """Wrap output per blitz stage; the plugin's real files when a text is not injected."""
    from coordinator_core.ops.dispatch_emit import ask_plan_blitz, ask_roadmap

    pb = plan_blitz_text if plan_blitz_text is not None else ask_plan_blitz.load_plan_blitz_text()
    rb = roadmap_text if roadmap_text is not None else ask_roadmap.load_roadmap_blitz_text()
    return {
        "planBlitz": ask_plan_blitz.wrap_stage(pb)[0],
        "roadmapBlitz": ask_roadmap.wrap_roadmap_stage(rb)[0],
    }


def _carried_bytes(script: str, name: str, wrapped: str) -> int:
    """Bytes of the `name` block in `script`: as many lines from its opening line as its wrap output has.

    The composer re-indents and hoists inside the block, so the wrap text is not a substring;
    its line count and closing `}` locate it. The comment-stripped or raw variant is chosen by
    how many lines still match the script's, whitespace aside. A block whose line count changed ends at
    the `}` before its `return NAME;` line; the minifier may join other statements onto either line.
    Raises ``ValueError`` for a block that is there and cannot be located: counted as 0 it would pass for core.
    """
    start = script.find(f"async function {name}(")
    if start < 0:
        return 0
    lines = script[start:].split("\n")
    best_score, best_bytes = -1, 0
    for variant in _strip_variants(wrapped):
        want = variant.rstrip("\n").split("\n")
        n = len(want)
        if n > len(lines) or lines[n - 1] != "}":
            continue
        score = sum(1 for got, exp in zip(lines, want) if got.strip() == exp.strip())
        if score > best_score:
            best_score = score
            best_bytes = len("\n".join(lines[:n]).encode("utf-8")) + 1
    if best_score >= 0:
        return best_bytes
    for i in range(len(lines) - 1):
        if lines[i].rstrip().endswith("}") and lines[i + 1].lstrip().startswith(f"return {name};"):
            return len("\n".join(lines[: i + 1]).encode("utf-8")) + 1
    raise ValueError(f"the {name} block is in the script and its end cannot be located")


def stage_bytes(script: str, wrapped: Optional[Mapping[str, str]] = None) -> dict[str, int]:
    """UTF-8 bytes of `script` per stage; the values sum to the script's size.

    `wrapped` maps `planBlitz` / `roadmapBlitz` to the wrap output the composer was given; when
    omitted, the plugin's real files are wrapped. A stage whose text the script does not carry is 0; one it carries
    and `_carried_bytes` cannot locate raises.
    """
    texts = wrapped if wrapped is not None else stage_texts()
    out = {"planBlitz": 0, "roadmapBlitz": 0, "staged": 0}
    for name in ("planBlitz", "roadmapBlitz"):
        if f"async function {name}(" in script and name in texts:
            out[name] = _carried_bytes(script, name, texts[name])
    out["core"] = len(script.encode("utf-8")) - sum(out.values())
    return out
