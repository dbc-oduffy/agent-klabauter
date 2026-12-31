"""Fan-out grouping rule and agent-cost reporting shared by every dispatch_emit composer.

`propose_groups` answers which small adjacent units share one agent; `FanoutCost` answers how many
agents a script starts and what their startup costs; `with_fanout` / `read_fanout` carry that into
the script's `export const meta` literal and back out to the emit reply. A group is one agent that
owns several members' assignments and ends with one `<ID>: <STATUS> <one line>` line per member
(`group_prompt`, `GROUP_MEMBER_RESULT_JS`); a member whose line is missing reads as no result.

Constants:
- `UNITS_PER_AGENT` 2: three scouts over six questions, so a group's wall clock is two small units.
- `RUNTIME_GROUP_MAX_ITEMS` 8: items one agent may own in a run-time list before its prompt context
  outweighs one `STARTUP_TOKENS_PER_AGENT` startup; a longer list is chunked (`RUNTIME_GROUP_JS`).
- `GROUP_MIN_UNITS` 3: under three units there is nothing to batch.
- `LARGE_UNIT_BYTES` 16000 (about 4k tokens of prompt): a unit past this does enough work on its
  own to amortise its startup and stays solo.
- `GROUP_CONTEXT_CAP_BYTES` 31000 (about 7.75k tokens; an ask row brief's fixed prompt measures ~15.3k
  bytes (preamble 5.6k, row excerpts 4.0k, stop rules 2.5k, write scope 3.2k) and a group prompt
  embeds each member's whole prompt, so a pair must clear 2x that): a pair of mid-size units past this stays split
  so one agent's prompt context stays well under its own startup load.
- `STARTUP_TOKENS_PER_AGENT` 53193 = `STARTUP_TOKENS_BEFORE_SCOPING` 54000 - `SCOPED_LAUNCH_REMOVED_TOKENS` 807.
  The 807 is the per-agent bytes the scoped MCP launch and the once-per-session rag line remove,
  over 4 bytes per token, from the plan's C0/C1 evidence rows: baseline agent-1 mcp_instruction_bytes
  4877 + hook_context_bytes 711 = 5588; after 2264 + 94 = 2358; (5588 - 2358) / 4 = 807.
  The 54000 base: tokens per agent call of the post-a722ba grind receipt, run
  20261118T182350Z (example-market-data-repo one-row lessons grind, triage + verify with a scripted
  close): 107,967 tokens over 2 agent calls = 53,984 per call (n=1 run, 2 calls; no other
  post-a722ba run record exists in this repo's `state/queue-grind/*/runs`). It supersedes the
  2026-10-19 first-usage median of 31,000 (n=23 transcripts, p10 24.0k, p90 50.1k, max 50.8k),
  whose startup-only reading undercounted a call's work. A calibrated literal, never read at
  emit time; recalibrate when a second post-a722ba record lands.

Imports stay stdlib plus `_js_string_literal`; no composer, subprocess or path read.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from coordinator_core.ops.workflow_scaffold import _js_string_literal

FANOUT_GROUP_MODES = ("auto", "split")
UNITS_PER_AGENT = 2
RUNTIME_GROUP_MAX_ITEMS = 8
GROUP_MIN_UNITS = 3
LARGE_UNIT_BYTES = 16_000
GROUP_CONTEXT_CAP_BYTES = 31_000
ASK_UNITS_PER_AGENT = 4
ASK_SMALL_UNIT_BYTES = 6_000
ASK_BRIEF_BASE_BYTES = 4_000
STARTUP_TOKENS_BEFORE_SCOPING = 54_000
BASELINE_MCP_INSTRUCTION_BYTES = 4877
BASELINE_HOOK_CONTEXT_BYTES = 711
SCOPED_MCP_INSTRUCTION_BYTES = 2264
SCOPED_HOOK_CONTEXT_BYTES = 94
BYTES_PER_TOKEN = 4
SCOPED_LAUNCH_REMOVED_TOKENS = (
    BASELINE_MCP_INSTRUCTION_BYTES
    + BASELINE_HOOK_CONTEXT_BYTES
    - (SCOPED_MCP_INSTRUCTION_BYTES + SCOPED_HOOK_CONTEXT_BYTES)
) // BYTES_PER_TOKEN
STARTUP_TOKENS_PER_AGENT = STARTUP_TOKENS_BEFORE_SCOPING - SCOPED_LAUNCH_REMOVED_TOKENS

BASES = ("exact", "lower-bound", "expected")

# One `agent(` dispatch site. Unlike `_workflow_contract._AGENT_CALL_SITE` (`\bagent\s*\(`, which
# also matches a `.agent(` member call), the lookbehind refuses `_rows.agent(` and `xagent(`.
# Count over `_workflow_contract.scrub(text)` so an `agent(` inside a string or comment is no site.
AGENT_CALL_RE = re.compile(r"(?<![\w.])agent\(")

_META_START = re.compile(r"export\s+const\s+meta\s*=\s*\{")
# Trap: also matches `fanout: {` inside a quoted meta value such as the description.
_FANOUT_KEY = re.compile(r"\bfanout\s*:\s*(?=\{)")
# The emitted script's shortener unquotes object keys; string values pass through whole.
_STRING_OR_BARE_KEY = re.compile(r'("(?:[^"\\]|\\.)*")|(?<=[{,])(\s*)([A-Za-z_$][\w$]*)(?=\s*:)')
# Shapes check_meta_pure_literal refuses: interpolation, backtick, spread, a call.
_IMPURE = re.compile(r"\$\{|`|\.\.\.|[A-Za-z_$][\w$]*\s*\(")


@dataclass(frozen=True)
class Unit:
    """One fan-out unit: `key` is its adjacency key (units group only with equal-key neighbours),
    `size_bytes` the bytes of the prompt or brief the agent would carry."""

    id: str
    key: str
    size_bytes: int


def propose_groups(
    units: "list[Unit] | tuple[Unit, ...]", mode: str = "auto", per_agent: int = UNITS_PER_AGENT
) -> tuple[tuple[str, ...], ...]:
    """Contiguous, order-preserving groups of unit ids; every unit lands in exactly one group.

    `mode="split"` or fewer than `GROUP_MIN_UNITS` units: one group per unit. Otherwise a unit joins
    its predecessor's group only when keys match, neither is over `LARGE_UNIT_BYTES`, the group has
    fewer than `UNITS_PER_AGENT` members and the pair stays within `GROUP_CONTEXT_CAP_BYTES`. A group
    grows past `UNITS_PER_AGENT` up to `per_agent` only while every member, the joiner included, is
    at most `ASK_SMALL_UNIT_BYTES`; `GROUP_CONTEXT_CAP_BYTES` bounds the sum either way.
    """
    if mode not in FANOUT_GROUP_MODES:
        raise ValueError(f"fanout_group must be one of {FANOUT_GROUP_MODES}, got {mode!r}")
    if mode == "split" or len(units) < GROUP_MIN_UNITS:
        return tuple((u.id,) for u in units)
    groups: list[list[Unit]] = []
    for unit in units:
        open_group = groups[-1] if groups else None
        if (
            open_group is not None
            and (
                len(open_group) < UNITS_PER_AGENT
                or (
                    len(open_group) < per_agent
                    and unit.size_bytes <= ASK_SMALL_UNIT_BYTES
                    and all(m.size_bytes <= ASK_SMALL_UNIT_BYTES for m in open_group)
                )
            )
            and open_group[0].key == unit.key
            and unit.size_bytes <= LARGE_UNIT_BYTES
            and open_group[0].size_bytes <= LARGE_UNIT_BYTES
            and sum(m.size_bytes for m in open_group) + unit.size_bytes <= GROUP_CONTEXT_CAP_BYTES
        ):
            open_group.append(unit)
        else:
            groups.append([unit])
    return tuple(tuple(m.id for m in g) for g in groups)


@dataclass(frozen=True)
class FanoutCost:
    """How many agents a script starts: `units` fan-out units in `agents` agents. `basis` is
    "exact" when the count is fixed at emit, "lower-bound" when run-time legs add more, and
    "expected" when it is the expected-case count of every leg the script spawns on its happy path
    (per-row and per-hand-back legs included)."""

    units: int
    agents: int
    basis: str
    startup_tokens_per_agent: int = STARTUP_TOKENS_PER_AGENT
    groups: tuple[tuple[str, ...], ...] = ()
    row_total_tokens: int | None = None

    def __post_init__(self) -> None:
        if self.basis not in BASES:
            raise ValueError(f"basis must be one of {BASES}, got {self.basis!r}")

    @property
    def startup_tokens_total(self) -> int:
        return self.agents * self.startup_tokens_per_agent

    def meta_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "expectedAgents": self.agents,
            "basis": self.basis,
            "units": self.units,
            "startupTokensPerAgent": self.startup_tokens_per_agent,
            "startupTokensTotal": self.startup_tokens_total,
        }
        if self.row_total_tokens is not None:
            out["rowTotalTokensTotal"] = self.row_total_tokens
        if self.groups:
            out["groups"] = [list(g) for g in self.groups]
        return out


def _meta_span(text: str) -> tuple[int, int] | None:
    """(index after the opening brace, index of the matching close brace) of the meta literal,
    skipping braces inside quoted strings."""
    m = _META_START.search(text)
    if not m:
        return None
    depth, quote, i = 1, "", m.end()
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return m.end(), i
        i += 1
    return None


def with_fanout(meta_text: str, cost: FanoutCost) -> str:
    """`meta_text` (a script or its meta block) with one pure-literal `fanout: {...}` entry added
    inside the `export const meta` literal. Raises ValueError when there is no meta literal, it
    already has a `fanout` entry, or the rendered value would not be a pure literal."""
    span = _meta_span(meta_text)
    if span is None:
        raise ValueError("no `export const meta = {` literal to add fanout to")
    start, close = span
    if _FANOUT_KEY.search(meta_text, start, close):
        raise ValueError("meta already carries a fanout entry")
    rendered = json.dumps(cost.meta_dict(), ensure_ascii=True, separators=(", ", ": "))
    if _IMPURE.search(rendered):
        raise ValueError("fanout ids must not contain a call, backtick, spread or interpolation shape")
    body = meta_text[start:close].rstrip()
    comma = "" if body.endswith(("{", ",")) else ","
    return f"{meta_text[:start]}{body}{comma}\n  fanout: {rendered},\n{meta_text[close:]}"


def read_fanout(script: str) -> dict[str, Any] | None:
    """The `fanout` object of the script's meta literal, or None when it carries none."""
    span = _meta_span(script)
    if span is None:
        return None
    m = _FANOUT_KEY.search(script, span[0], span[1])
    if not m:
        return None
    try:
        quoted = _STRING_OR_BARE_KEY.sub(
            lambda k: k.group(1) or f'{k.group(2)}"{k.group(3)}"', script[m.end():span[1]]
        )
        value, _ = json.JSONDecoder().raw_decode(quoted)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


GROUP_MEMBER_RESULT_JS = """\
function _memberResult(text, id) {
  const lines = String(text == null ? '' : text).split(/\\r?\\n/);
  const esc = id.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
  const re = new RegExp('(?:^|[^\\\\w.\\\\-/])[*_`]*' + esc + '[*_`]*\\\\s*:[*_`\\\\s]*(DONE|PARTIAL|BLOCKED|CHECKPOINT)(?![\\\\w-])[*_`]*(.*)$', 'i');
  // trap: only a line that names the member counts; a shared one would release the rows behind unfinished work.
  const gate = new RegExp('^[\\\\s>*_`-]*' + esc + '[*_`]*\\\\s*:[*_`\\\\s]*(gate-blocker[*_`]*\\\\s*:.*)$', 'i');
  const own = lines.map((l) => gate.exec(l)).find((m) => m);
  const owed = own ? '\\n' + own[1].trim() : '';
  for (let i = lines.length - 1; i >= 0; i--) {
    const m = re.exec(lines[i]);
    if (m) return (m[1].toUpperCase() + ': ' + m[2].replace(/^[:\\s]+/, '').trim()).trim() + (m[1].toUpperCase() === 'PARTIAL' ? owed : '');
  }
  const st = /^[\\s>*_`-]*(DONE|PARTIAL|BLOCKED|CHECKPOINT)(?:_WITH_CONCERNS)?[*_`]*\\s*:[*_`\\s]*(.*)$/i;
  const named = new RegExp('(?:^|[^\\\\w-])' + esc + '(?![\\\\w-])', 'i');
  const found = [];
  for (const line of lines) {
    const m = st.exec(line);
    if (m) found.push([m[1].toUpperCase() + ': ' + m[2].trim(), named.test(m[2])]);
  }
  for (let i = found.length - 1; i >= 0; i--) if (found[i][1]) return found[i][0].trim();
  // trap: a lone checkpoint names one member's path; another member must never continue from it.
  return found.length === 1 && !found[0][0].startsWith('CHECKPOINT') ? found[0][0].trim() : null;
}
"""


#: The group prompt's header after its member ids; the ask composer builds the same header at run time.
GROUP_HEADER_TAIL = (
    ". Do each one fully and separately, as if it were your only task. End your reply with exactly one "
    "line per assignment, in the form `<ID>: <STATUS> <one line>` (STATUS is DONE, PARTIAL or BLOCKED), "
    "after all the work. Where a brief asks for a `gate-blocker:` line, give it once per assignment it holds for, "
    "as a line of its own above those: `<ID>: gate-blocker: <kind>: <detail>`.\n\n"
)


#: Follows the header where a member can be continued: the ask composer's rows. The ceiling message asks for one bare
#: `CHECKPOINT: <path>`, which speaks for one member only.
GROUP_CHECKPOINT_CLAUSE = (
    "If you are told that you are past the context ceiling, stop the work: for each assignment not finished, one you "
    "have not started included, write the checkpoint file its brief names and give its line as "
    "`<ID>: CHECKPOINT <that path>`. A new executor continues each one.\n\n"
)


#: JS twin of `group_prompt` for a list known only at run time: `groupPromptOf(ids, prompts)`.
RUNTIME_GROUP_JS = (
    "function groupPromptOf(ids, prompts) {\n"
    "  return 'You own ' + ids.length + ' assignments, in this order: ' + ids.join(', ') + "
    + _js_string_literal(GROUP_HEADER_TAIL)
    + " + ids.map((id, i) => '=== Assignment ' + id + ' ===\\n' + prompts[i] + '\\n\\n').join('');\n"
    "}\n"
)


def group_prompt(member_prompts_js: list[str] | tuple[str, ...], member_ids: list[str] | tuple[str, ...]) -> str:
    """A JS expression building one agent's prompt over several members.

    `member_prompts_js` are JS expressions for each member's own filled prompt, in `member_ids`
    order. The header tells the agent it owns every assignment, in order, and must end its reply
    with one `<ID>: <STATUS> <one line>` line per member.
    """
    if len(member_prompts_js) != len(member_ids) or not member_ids:
        raise ValueError("group_prompt needs one prompt expression per member id")
    ids = ", ".join(member_ids)
    header = f"You own {len(member_ids)} assignments, in this order: {ids}{GROUP_HEADER_TAIL}"
    parts = [_js_string_literal(header)]
    for member_id, prompt in zip(member_ids, member_prompts_js):
        parts.append(_js_string_literal(f"=== Assignment {member_id} ===\n"))
        parts.append(f"({prompt})")
        parts.append(_js_string_literal("\n\n"))
    return " + ".join(parts)
