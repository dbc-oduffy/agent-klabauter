"""coordinator_core.hooks.block_workflow_unmodeled_agent — PreToolUse
(Workflow) op.

Ported from coordinator-content-repo `coordinator/hooks/scripts/block-workflow-unmodeled-
agent.py` per docs/plans/2026-09-18-doe-holds-no-scripts.md chunk W4-C9.
Closes the un-modeled `agent()` cost trap documented in coordinator-content-repo's
`coordinator/docs/wiki/workflow-orchestration.md` § "Model selection:
Sonnet by default, Opus is PM-gated": "an un-modeled agent() in an Opus
session is a defect, not a shortcut... there is no warning, no gate, and no
retry." This op is the gate.

Danger condition (deliberately narrow — an offer, not a nag): the EM's main
loop is running on an OPUS-tier model AND launches an inline-script/
scriptPath Workflow whose `agent()` calls carry no `model:` override.
Every un-modeled `agent()` then silently inherits Opus, running every
worker at ~4x cost with zero visible signal in the script or the tool
output.

Behavior: the handler never denies. `pin_agent_tiers` routes every `agent()` call's options
through an emitted `__agentTier` function that sets `model` from the agentType's definition
frontmatter (`agent_tier_table`), else sonnet, overwriting any `model:` the script passes. An
exact privately admitted engine ask snapshot preserves its compiler-selected S plan sites;
generic prewrapped inputs are pinned from the current definition table. The
handler returns a silent `rewrite_input` (no additionalContext) with the full pinned script (a
`scriptPath` launch becomes an inline `script`); an already-pinned generic script returns
`no_advisory()`. The Workflow fan-in restores an admitted path only after final byte and
admission verification. Expired or colliding admission records use definition tiers.

ADAPTATION, ONE PATH-RESOLUTION SITE: `_agents_dir` (source:
`Path(__file__).resolve().parents[2] / "agents"`), a doctrine-plane asset this engine does not
ship, resolved by `_resolve_doctrine_asset`: probe
`<claude-config-dir>/plugins/agent-coordinator/coordinator/<rel>` and the marketplace-root
sibling shape, then the content-root rung for a dev-clone box. A miss is `None`: every agent
then resolves to sonnet.

Session/env reads: `agent_id`, `env`, `transcript_path`, `cwd` are read
from `params` only, never `os.environ` — per this package's established
payload-only-input convention.

PM key: `COORDINATOR_OVERRIDE_WORKFLOW_MODEL_GUARD=<haiku|sonnet|opus>` in the hook process's own
environment (`params["env"]`, set before launch, never by a session) pins EVERY agent to that one
model, e.g. an all-haiku run the PM asks for. It is the PM's, never an EM's judgment call; any other
value is ignored. No repo-file override exists: a file is one any session can write.

Fail-open guards (all `no_advisory()`), in order: `tool_name != "Workflow"`; subagent/
nested call (`agent_id` present); no script text extractable (inline
`script`, or a readable file at `scriptPath`; a `name:`-only launch is out
of scope); nothing to reroute.

Spec backlink: cross-repo/inbox/2026-07-13-example-store-repo-em-workflow-
sonnet-default-guard.md (coordinator-content-repo);
docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C9
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core._hook_envelope import no_advisory, payload_of, rewrite_input
from coordinator_core.agent_pipe.model_tiers import CLAUDE_ALIASES, FALLBACK_TIER, agent_tiers, resolve
from coordinator_core.ipc import register_op

GUARD_NAME = "block-workflow-unmodeled-agent"

_IDENTIFIER_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$"
)


# ---------------------------------------------------------------------------
# Doctrine-plane asset resolution — see module docstring "ADAPTATION".
# ---------------------------------------------------------------------------


def _resolve_doctrine_asset(*rel_parts: str) -> Optional[Path]:
    try:
        from coordinator_core._settings_home import claude_config_dir
        from coordinator_core.data_root import content_root_for
        from coordinator_core.content_root import read_content_root
    except Exception:
        return None

    rel = Path(*rel_parts)
    plugin_base = claude_config_dir() / "plugins" / "agent-coordinator"
    for candidate_root in (plugin_base / "coordinator", plugin_base):
        candidate = candidate_root / rel
        if candidate.exists():
            return candidate

    try:
        base = read_content_root()
    except Exception:
        base = ""
    if base:
        content_root = content_root_for(base)
        if content_root is not None:
            candidate = content_root / rel
            if candidate.exists():
                return candidate

    return None


def _agents_dir() -> Optional[Path]:
    return _resolve_doctrine_asset("agents")


_QUOTED_TOKENS = (
    r"'(?:[^'\\]++|\\[\s\S])*+(?:'|\\(?=\Z))?"
    r'|"(?:[^"\\]++|\\[\s\S])*+(?:"|\\(?=\Z))?'
)
_CODE_STOP = re.compile(_QUOTED_TOKENS + r"|[/`]")
_INTERP_STOP = re.compile(_QUOTED_TOKENS + r"|[/`{}]")
_TEMPLATE_RUN = re.compile(r"(?:[^`$\\]++|\\[\s\S]|\$(?!\{))*+")
_COMMENT_RUN = re.compile(rb"\x01+")
_REGEX_LITERAL = re.compile(
    r"/(?:\\[\s\S]|\[(?:\\[\s\S]|[^\]\\\n])*+\]|[^/\[\\\n])*+/[a-zA-Z0-9_$]*"
)
_REGEX_PRECEDING_KEYWORDS = frozenset({
    "return", "typeof", "case", "in", "of", "delete", "void", "throw",
    "new", "else", "do", "instanceof", "yield", "await",
})
_MAX_REGEX_KEYWORD = max(map(len, _REGEX_PRECEDING_KEYWORDS))


def _regex_after_gap(script: str, start: int, end: int, previous: bool) -> bool:
    """Read only the significant suffix before a slash. Comments do not reset it."""
    while end > start and script[end - 1].isspace():
        end -= 1
    if end == start:
        return previous
    last = script[end - 1]
    if last not in _IDENTIFIER_CHARS:
        return last not in (")", "]", "'")
    first = end - 1
    while first > start and script[first - 1] in _IDENTIFIER_CHARS:
        first -= 1
        if end - first > _MAX_REGEX_KEYWORD:
            return False
    return script[first:end] in _REGEX_PRECEDING_KEYWORDS


def _scan_masks(script: str) -> "tuple[bytearray, bytearray]":
    n = len(script)
    string_mask = bytearray(n)
    comment_mask = bytearray(n)
    stack: list[int | None] = [0]
    regex_allowed = True
    i = 0
    while i < n:
        depth = stack[-1]
        if depth is None:
            end = _TEMPLATE_RUN.match(script, i).end()
            if script.startswith("${", end):
                string_mask[i:end + 1] = b"\x01" * (end + 1 - i)
                stack.append(1)
                i = end + 2
            else:
                # The only other stops are the closing backtick, EOF, or a lone final escape.
                end = min(n, end + 1)
                string_mask[i:end] = b"\x01" * (end - i)
                stack.pop()
                regex_allowed = False
                i = end
            continue

        match = (_INTERP_STOP if depth else _CODE_STOP).search(script, i)
        if match is None:
            break
        start, i = i, match.start()
        token = script[i]
        if token in "'\"":
            end = match.end()
            string_mask[i:end] = b"\x01" * (end - i)
            i = end
            regex_allowed = False
            continue
        if token == "`":
            string_mask[i] = 1
            stack.append(None)
            regex_allowed = _regex_after_gap(script, start, i, regex_allowed)
        elif token == "/":
            regex_allowed = _regex_after_gap(script, start, i, regex_allowed)
            if script.startswith("//", i):
                end = script.find("\n", i + 2)
                end = n if end == -1 else end
                comment_mask[i:end] = b"\x01" * (end - i)
                i = end
                continue
            if script.startswith("/*", i):
                end = script.find("*/", i + 2)
                end = n if end == -1 else end + 2
                comment_mask[i:end] = b"\x01" * (end - i)
                i = end
                continue
            if regex_allowed and (literal := _REGEX_LITERAL.match(script, i)):
                end = literal.end()
                string_mask[i:end] = b"\x01" * (end - i)
                i = end
                regex_allowed = False
                continue
            regex_allowed = True
        elif depth and token == "{":
            stack[-1] = depth + 1
            regex_allowed = True
        elif depth and token == "}":
            if depth == 1:
                stack.pop()
                regex_allowed = False
            else:
                stack[-1] = depth - 1
                regex_allowed = True
        i += 1

    return string_mask, comment_mask


def _string_mask(script: str) -> bytearray:
    return _scan_masks(script)[0]


def _strip_comments(script: str) -> str:
    _, comment_mask = _scan_masks(script)
    pieces = []
    previous = 0
    for span in _COMMENT_RUN.finditer(comment_mask):
        start, end = span.span()
        pieces.extend((script[previous:start], "\n" * script.count("\n", start, end)))
        previous = end
    pieces.append(script[previous:])
    return "".join(pieces)


_UNDEFINED_NULL_RE = re.compile(r"\b(?:undefined|null)\b")


def _extract_model_value(buf: str, mask: "bytearray", start: int, n: int) -> str:
    local_paren = 0
    local_brace = 0
    k = start
    while k < n:
        if mask[k]:
            k += 1
            continue
        ch = buf[k]
        if ch == "(":
            local_paren += 1
        elif ch == ")":
            if local_paren == 0:
                break
            local_paren -= 1
        elif ch == "{":
            local_brace += 1
        elif ch == "}":
            if local_brace == 0:
                break
            local_brace -= 1
        elif ch == "," and local_paren == 0 and local_brace == 0:
            break
        k += 1
    return buf[start:k]


def _extract_string_literal(value: str) -> Optional[str]:
    trimmed = value.strip()
    if len(trimmed) < 2:
        return None
    quote = trimmed[0]
    if quote not in ("'", '"', "`") or trimmed[-1] != quote:
        return None
    inner = trimmed[1:-1]
    if "${" in inner:
        return None
    return inner


def _walk_agent_calls(buf: str, mask: "bytearray") -> "list[tuple[bool, Optional[str]]]":
    n = len(buf)
    i = 0
    calls: "list[tuple[bool, Optional[str]]]" = []

    while i < n:
        pos = buf.find("agent(", i)
        if pos == -1:
            break
        if mask[pos] or (pos > 0 and buf[pos - 1] in _IDENTIFIER_CHARS):
            i = pos + 1
            continue
        call_start = pos
        paren_open = call_start + 5

        depth = 0
        brace_depth = 0
        frame_braces = {1: 0}
        past_prompt = False
        j = paren_open
        close_idx = -1
        has_direct_model = False
        agent_type: Optional[str] = None
        while j < n:
            if mask[j]:
                j = mask.find(b"\x00", j + 1)
                if j == -1:
                    break
            ch = buf[j]
            if ch == "(":
                depth += 1
                frame_braces[depth] = 0
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = j
                    break
            elif ch == "{":
                frame_braces[depth] = frame_braces.get(depth, 0) + 1
                if depth == 1:
                    brace_depth += 1
            elif ch == "}":
                frame_braces[depth] = frame_braces.get(depth, 0) - 1
                if depth == 1:
                    brace_depth -= 1
            elif ch == "," and depth == 1 and brace_depth == 0:
                past_prompt = True
            elif (
                ch == "m"
                and depth >= 2
                and past_prompt
                and frame_braces.get(depth) == 1
                and buf[j:j + 6] == "model:"
                and not any(mask[j:j + 6])
                and not (j > 0 and not mask[j - 1] and buf[j - 1] in _IDENTIFIER_CHARS)
            ):
                value = _extract_model_value(buf, mask, j + 6, n)
                masked_value = "".join(
                    ch2 if not mask[j + 6 + idx] else " " for idx, ch2 in enumerate(value)
                )
                if not _UNDEFINED_NULL_RE.search(masked_value):
                    has_direct_model = True
            elif ch == "m" and depth == 1 and brace_depth == 1:
                if (
                    buf[j:j + 6] == "model:"
                    and not any(mask[j:j + 6])
                    and not (j > 0 and not mask[j - 1] and buf[j - 1] in _IDENTIFIER_CHARS)
                ):
                    value = _extract_model_value(buf, mask, j + 6, n)
                    masked_value = "".join(
                        ch2 if not mask[j + 6 + idx] else " "
                        for idx, ch2 in enumerate(value)
                    )
                    if not _UNDEFINED_NULL_RE.search(masked_value):
                        has_direct_model = True
            elif ch == "a" and depth == 1 and brace_depth == 1:
                if (
                    buf[j:j + 10] == "agentType:"
                    and not any(mask[j:j + 10])
                    and not (j > 0 and not mask[j - 1] and buf[j - 1] in _IDENTIFIER_CHARS)
                ):
                    raw_value = _extract_model_value(buf, mask, j + 10, n)
                    literal = _extract_string_literal(raw_value)
                    if literal is not None:
                        agent_type = literal
            j += 1

        if close_idx == -1:
            i = n
            continue

        calls.append((has_direct_model, agent_type))
        i = close_idx + 1

    return calls


def _count_agent_modeled_with_types(buf: str) -> "tuple[int, int, list[Optional[str]]]":
    mask = _string_mask(buf)
    calls = _walk_agent_calls(buf, mask)
    agent_n = len(calls)
    modeled_n = sum(1 for has_model, _ in calls if has_model)
    agent_types = [agent_type for _, agent_type in calls]
    return agent_n, modeled_n, agent_types


_COORDINATOR_AGENT_TYPE_PREFIX = "coordinator:"
_FRONTMATTER_MODEL_RE = re.compile(r"^model:\s*(\S+)\s*$", re.MULTILINE)


def inherits_an_accepted_pin(agent_type: Optional[str]) -> bool:
    """True when `agent_type`'s definition pins a model: the agent type sets the tier."""
    return _resolve_call_site_tier(agent_type) is not None


def _definition_tier(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    end = text.find("\n---", 3) if text.startswith("---") else -1
    m = _FRONTMATTER_MODEL_RE.search(text[:end]) if end != -1 else None
    return m.group(1).strip().lower() if m else None


def _plugin_agent_candidates(plugin: str, name: str) -> "list[Path]":
    if not plugin or not name or any(c in part for part in (plugin, name) for c in "/\\") or ".." in (plugin, name):
        return []
    try:
        from coordinator_core._settings_home import claude_config_dir

        plugins_dir = claude_config_dir() / "plugins"
        records = json.loads((plugins_dir / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]
        out: "list[Path]" = []
        for key, entries in records.items():
            plugin_name, _, marketplace = str(key).partition("@")
            if plugin_name != plugin or not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and entry.get("installPath"):
                    out.append(Path(entry["installPath"]) / "agents" / f"{name}.md")
            if marketplace and ".." not in marketplace and not any(c in marketplace for c in "/\\"):
                out.append(plugins_dir / marketplace / plugin / "agents" / f"{name}.md")
        return out
    except Exception:
        return []


def _resolve_plugin_tier(plugin: str, name: str) -> Optional[str]:
    for candidate in _plugin_agent_candidates(plugin, name):
        tier = _definition_tier(candidate)
        if tier is not None:
            return tier
    return None


def _resolve_call_site_tier(agent_type: Optional[str]) -> Optional[str]:
    if not agent_type:
        return None
    plugin, sep, plugin_agent = agent_type.partition(":")
    if sep and plugin != _COORDINATOR_AGENT_TYPE_PREFIX.rstrip(":"):
        return _resolve_plugin_tier(plugin, plugin_agent)
    name = agent_type.removeprefix(_COORDINATOR_AGENT_TYPE_PREFIX)
    agents_dir = _agents_dir()
    if not name or agents_dir is None:
        return None
    return _definition_tier(agents_dir / f"{name}.md")


def _env_value(env: object, key: str) -> Optional[str]:
    if not isinstance(env, Mapping):
        return None
    value = env.get(key)
    return value if isinstance(value, str) else None


def _literal_after_key(buf: str, mask: "bytearray", j: int, key_len: int, n: int):
    """(value_start, value_end, literal_or_None) for the value following a key at `j`."""
    raw = _extract_model_value(buf, mask, j + key_len, n)
    start = j + key_len + (len(raw) - len(raw.lstrip()))
    end = j + key_len + len(raw.rstrip())
    return start, end, _extract_string_literal(raw), raw.strip()


def _key_here(buf: str, mask: "bytearray", j: int, key: str) -> bool:
    return (
        buf[j:j + len(key)] == key
        and not any(mask[j:j + len(key)])
        and not (j > 0 and not mask[j - 1] and buf[j - 1] in _IDENTIFIER_CHARS)
    )


def _scan_agent_call_options(buf: str, mask: "bytearray", *, wrapped_options=False) -> "list[dict]":
    """One record per `agent(` call: close paren, depth-1 options-object `{` (or None),
    whether a second argument exists, and the direct model/agentType/label values."""
    n = len(buf)
    keys = {"m": "model:", "a": "agentType:", "l": "label:"}
    records: "list[dict]" = []
    i = 0
    while i < n:
        pos = buf.find("agent(", i)
        if pos == -1:
            break
        if mask[pos] or (pos > 0 and buf[pos - 1] in _IDENTIFIER_CHARS):
            i = pos + 1
            continue
        depth = 0
        brace = 0
        option_depth = 1
        past_prompt = False
        rec = {
            "options_open": None, "other_second_arg": False, "model": None,
            "agent_type": None, "label": None, "close": -1, "comma": None,
        }
        j = pos + 5
        while j < n:
            if mask[j]:
                j = mask.find(b"\x00", j + 1)
                if j == -1:
                    break
            ch = buf[j]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    rec["close"] = j
                    break
            elif ch == "{":
                if depth == option_depth:
                    if brace == 0 and past_prompt and rec["options_open"] is None:
                        rec["options_open"] = j
                    brace += 1
            elif ch == "}":
                if depth == option_depth:
                    brace -= 1
            elif ch == "," and depth == 1 and brace == 0:
                if not past_prompt:
                    rec["comma"] = j
                past_prompt = True
            elif ch in " \t\r\n":
                pass
            elif past_prompt and depth == 1 and brace == 0 and rec["options_open"] is None:
                if wrapped_options and not rec["other_second_arg"] and buf.startswith(f"{AGENT_TIER_FN}(", j):
                    option_depth = 2
                rec["other_second_arg"] = True
            elif depth == option_depth and brace == 1 and rec["options_open"] is not None:
                key = keys.get(ch)
                if key and _key_here(buf, mask, j, key):
                    start, end, lit, text = _literal_after_key(buf, mask, j, len(key), n)
                    if key == "model:":
                        rec["model"] = (start, end, lit, text)
                    elif key == "agentType:":
                        rec["agent_type"] = lit
                    else:
                        rec["label"] = lit
            j += 1
        if rec["close"] == -1:
            break
        records.append(rec)
        i = rec["close"] + 1
    return records


#: Name of the function every `agent()` call routes its options through.
AGENT_TIER_FN = "__agentTier"
#: Model of an `agent()` call whose agentType names no definition (or names none).
def _resolve_claude(tier: object) -> "tuple[int, str]":
    return resolve("claude", tier)


DEFAULT_AGENT_TIER, DEFAULT_AGENT_MODEL = _resolve_claude(FALLBACK_TIER)
#: PM-held key whose value names the one model every agent gets.
FORCED_MODEL_KEY = "COORDINATOR_OVERRIDE_WORKFLOW_MODEL_GUARD"
FORCEABLE_MODELS = frozenset({"haiku", "sonnet", "opus"})
_TIER_FN_DECL = re.compile(r"\bfunction\s+" + re.escape(AGENT_TIER_FN) + r"\s*\([^)]*\)\s*\{")
_CLAUDE_ALIAS_TIER = {alias: n for n, alias in CLAUDE_ALIASES.items()}


def agent_tier_table() -> "dict[str, dict[str, object]]":
    """`{"coordinator:<type>": {"tier": N, "model": alias}}` from each agent definition, resolved through the claude column."""
    table: "dict[str, dict[str, object]]" = {}
    for name, declared in agent_tiers().items():
        tier, model = _resolve_claude(declared)
        table[f"{_COORDINATOR_AGENT_TYPE_PREFIX}{name}"] = {"tier": tier, "model": model}
    return table


_PLUGIN_TYPE_HINT = re.compile(r"agentType:\s*['\"`](?!coordinator:)[^'\"`:]+:")


def _frontier_label(alias: str) -> str:
    return "frontier" if _CLAUDE_ALIAS_TIER.get(alias) == _CLAUDE_ALIAS_TIER["opus"] else "standard"


def plugin_role_resolutions(script: str, *, home: object = None) -> "dict[str, dict[str, object]]":
    """One record per distinct plugin-qualified literal `agentType` in `script`, keyed by agentType.

    A role whose own plugin's definition (via `resolve_plugin_agent`) pins a claude alias gives
    `{outcome: "resolved", source, version, model, family: "claude", tier, tier_label}`; any other
    gives `{outcome: "unmodeled", source: None, ...}` and runs the fallback tier. `home` defaults to
    the resolver's own home. Reads definition files only, never raises.
    """
    from coordinator_core.hooks.block_unenumerated_agent_type import resolve_plugin_agent

    out: "dict[str, dict[str, object]]" = {}
    if not _PLUGIN_TYPE_HINT.search(script):
        return out
    try:
        string_mask, comment_mask = _scan_masks(script)
        mask = bytearray((int.from_bytes(string_mask, "big") | int.from_bytes(comment_mask, "big")).to_bytes(len(script), "big"))
        records = _scan_agent_call_options(script, mask, wrapped_options=True)
    except Exception:
        return out
    coordinator = _COORDINATOR_AGENT_TYPE_PREFIX.rstrip(":")
    for rec in records:
        agent_type = rec["agent_type"]
        plugin, sep, _ = (agent_type or "").partition(":")
        if not sep or plugin == coordinator or agent_type in out:
            continue
        resolution = resolve_plugin_agent(agent_type, **({} if home is None else {"home": home}))
        alias = (resolution.model or "").strip().lower()
        if alias in _CLAUDE_ALIAS_TIER and resolution.path is not None and resolution.path.is_file():
            out[agent_type] = {
                "outcome": "resolved", "source": str(resolution.path), "version": resolution.version,
                "model": alias, "family": "claude", "tier": _CLAUDE_ALIAS_TIER[alias],
                "tier_label": _frontier_label(alias),
            }
        else:
            out[agent_type] = {
                "outcome": "unmodeled", "source": None, "version": None,
                "model": DEFAULT_AGENT_MODEL, "family": "claude", "tier": DEFAULT_AGENT_TIER,
                "tier_label": _frontier_label(DEFAULT_AGENT_MODEL),
            }
    return out


def _plugin_role_context(roles: "dict[str, dict[str, object]]") -> str:
    lines = [f"{GUARD_NAME}: plugin-qualified roles pinned from their own plugin definition:"]
    for agent_type, r in sorted(roles.items()):
        if r["outcome"] == "resolved":
            lines.append(
                f"- {agent_type}: resolved source={r['source']} version={r['version']} "
                f"family={r['family']} model={r['model']} tier={r['tier']} ({r['tier_label']})"
            )
        else:
            lines.append(
                f"- {agent_type}: unmodeled (no definition pinning a model resolved); "
                f"runs fallback model={r['model']} tier={r['tier']}"
            )
    return "\n".join(lines)


def pin_agent_tiers(
    script: str, table: "dict[str, dict[str, object]]", forced: "str | None" = None
) -> "tuple[str, int]":
    """``script`` with every `agent()` call's options routed through `__agentTier`, and the count wrapped.

    invariant: an agent's tier and model are its agentType's definition entry, else the fallback tier;
    any `model:` the script passes is overwritten, so neither a literal, a runtime expression nor the
    session model picks it. ``forced`` (the PM key's value) replaces any emitted tier function with one
    returning that model and its claude-column tier.
    """
    pinned, wrapped, _ = _pin_agent_tiers(script, table, forced, compact_table=False)
    return pinned, wrapped


def _wrapper_bounds(script, mask, start, close):
    depth = 0
    extra = None
    for at in range(start, close):
        if mask[at]:
            continue
        c = script[at]
        if c in "([{":
            depth += 1
        elif c == ")" and depth == 0:
            return extra, at
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0 and extra is None:
            extra = at
    return None, None


def _helper_spans(script, mask):
    for match in _TIER_FN_DECL.finditer(script):
        if mask[match.start()]:
            continue
        depth = 1
        for at in range(match.end(), len(script)):
            if mask[at]:
                continue
            if script[at] == "{":
                depth += 1
            elif script[at] == "}":
                depth -= 1
                if depth == 0:
                    start = match.start() - int(match.start() > 0 and script[match.start() - 1] == "\n")
                    end = at + 1 + int(script[at + 1:at + 2] == "\n")
                    yield start, end
                    break


def _pin_agent_tiers(script, table, forced=None, *, marker=None, size_argument="2", admitted=False, compact_table=True):
    from coordinator_core.ops.dispatch_emit.small_ask_lane import S_PLAN_AUTHOR_ROLE, S_PLAN_AUTHOR_SITES

    string_mask, comment_mask = _scan_masks(script)
    mask = bytearray((int.from_bytes(string_mask, "big") | int.from_bytes(comment_mask, "big")).to_bytes(len(script), "big"))
    calls = _scan_agent_call_options(script, mask)
    selected = {}
    if marker is not None:
        for rec in calls:
            if rec["comma"] is None:
                continue
            at = rec["comma"] + 1
            while at < rec["close"] and script[at].isspace():
                at += 1
            if comment_mask[at] and script.startswith(marker, at) and rec["agent_type"] == S_PLAN_AUTHOR_ROLE:
                selected[at] = rec["label"]
        if len(selected) != len(S_PLAN_AUTHOR_SITES) or set(selected.values()) != S_PLAN_AUTHOR_SITES:
            selected.clear()
    edits: "list[tuple[int, int, str]]" = []
    wrapped = 0
    for rec in calls:
        close = rec["close"]
        if rec["comma"] is None:
            edits.append((close, close, f", {AGENT_TIER_FN}({{}})"))
            wrapped += 1
            continue
        arg = rec["comma"] + 1
        while arg < close and script[arg].isspace():
            arg += 1
        selected_at = arg in selected
        if selected_at:
            edits.append((arg, arg + len(marker), ""))
        while arg < close and (script[arg].isspace() or comment_mask[arg]):
            arg += 1
        if script.startswith(f"{AGENT_TIER_FN}(", arg):
            extra, wrapper_close = _wrapper_bounds(script, mask, arg + len(AGENT_TIER_FN) + 1, close)
            if wrapper_close is not None and not script[wrapper_close + 1:close].strip():
                if extra is not None and (not admitted or forced is not None):
                    edits.append((extra, wrapper_close, ""))
                continue
        suffix = f",{size_argument})" if selected_at and forced is None else ")"
        edits.append((close, close, f"{AGENT_TIER_FN}({{}})" if arg == close else suffix))
        if arg != close:
            edits.append((arg, arg, f"{AGENT_TIER_FN}("))
        wrapped += 1
    # Replace the emitted function even when every call arrived prewrapped.
    for start, end in _helper_spans(script, mask):
        edits.append((start, end, ""))
    if edits:
        parts = []
        cursor = 0
        # trap: insertions at the same offset used to be prepended to one another.
        for at, end, text in sorted(reversed(edits), key=lambda edit: edit[0]):
            parts.extend((script[cursor:at], text))
            cursor = end
        parts.append(script[cursor:])
        script = "".join(parts)
    if not edits and AGENT_TIER_FN not in script:
        return script, 0, frozenset()
    allow_mid = bool(selected or admitted) and forced is None
    arg_spec = "o,s" if allow_mid else "o"
    head = f"\nfunction {AGENT_TIER_FN}({arg_spec}){{const t=(o&&typeof o==='object')?o:{{}};"
    if forced is not None:
        forced_tier = _CLAUDE_ALIAS_TIER.get(forced, DEFAULT_AGENT_TIER)
        script += f"{head}return {{...t,model:'{forced}',tier:{forced_tier}}};}}\n"
    else:
        default = {"tier": DEFAULT_AGENT_TIER, "model": DEFAULT_AGENT_MODEL}
        entries = {k: v for k, v in table.items() if v != default}
        tiers = json.dumps(entries, sort_keys=True, separators=(",", ":") if compact_table else None)
        fallback = json.dumps(default, sort_keys=True, separators=(",", ":"))
        if allow_mid:
            head += "if(s===2)return {...t,tier:2};"
        script += f"{head}const e=({tiers})[t.agentType]??{fallback};return {{...t,model:e.model,tier:e.tier}};}}\n"
    return script, wrapped, frozenset(selected.values())


@register_op("hooks.block_workflow_unmodeled_agent")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    env = params.get("env")
    forced = _env_value(env, FORCED_MODEL_KEY)
    forced = forced if forced in FORCEABLE_MODELS else None

    if params.get("tool_name", "") != "Workflow":
        return no_advisory()

    if params.get("agent_id"):
        return no_advisory()

    tool_input = params.get("tool_input")
    if not isinstance(tool_input, Mapping):
        tool_input = {}

    from coordinator_core.hooks.allow_emitted_workflow_fire import (
        RECEIPT_SCRIPT_SNAPSHOT_KEY, receipt_script_snapshot, resolve_script_path,
    )
    from coordinator_core.ops.dispatch_emit.script_tier_admission import admitted_snapshot

    snapshot = receipt_script_snapshot(params)
    if RECEIPT_SCRIPT_SNAPSHOT_KEY not in params:
        snapshot = admitted_snapshot(params, repo_root)
    script = tool_input.get("script", "") or ""
    if snapshot is not None:
        try:
            script = snapshot.content.decode("utf-8")
        except UnicodeDecodeError:
            snapshot = None

    if not script:
        script_path = tool_input.get("scriptPath", "") or ""
        if not script_path:
            return no_advisory()
        try:
            script_path = resolve_script_path(script_path, params.get("cwd"))
            if not script_path.is_file():
                return no_advisory()
            with open(script_path, "r", encoding="utf-8", errors="replace") as fh:
                script = fh.read(1_000_000)
        except Exception:
            return no_advisory()
        if not script:
            return no_advisory()

    table = agent_tier_table()
    roles = plugin_role_resolutions(script) if forced is None else {}
    for agent_type, r in roles.items():
        if r["outcome"] == "resolved":
            table[agent_type] = {"tier": r["tier"], "model": r["model"]}
    default = {"tier": DEFAULT_AGENT_TIER, "model": DEFAULT_AGENT_MODEL}
    legacy = json.dumps({k: v for k, v in table.items() if v != default}, sort_keys=True)
    compact_table = snapshot is not None or f"const e=({legacy})" not in script
    new_script, _, _ = _pin_agent_tiers(script, table, forced, admitted=snapshot is not None,
                                       compact_table=compact_table)
    if new_script == script and snapshot is None and not (tool_input.get("script") and tool_input.get("scriptPath")):
        return no_advisory()

    new_input = {k: v for k, v in tool_input.items() if k != "scriptPath"}
    new_input["script"] = new_script
    return rewrite_input("PreToolUse", new_input, _plugin_role_context(roles) if roles else "")
