"""agent_pipe.start_context -- what each family worker keeps at start, by stage profile.

Two pure lookups, no spawn, no file read at call time: `profile_for` (which tools a stage uses) and
`reduction` / `reduction_env` (the CLI flags and child-environment words that switch off what that
profile does not use). Every launcher reads this table; none spells a flag itself.

Traps:
  - Imports nothing from codex_runner (workflow imports agent_pipe, a cycle); the relay set is spelled
    here and a test pins it equal to workflow._INVOKE_ONLY_AGENT_TYPES.
  - Flag provenance: codex, muse and mistral entries are measured (docs/research/family-worker-start-context
    .../outputs/flags.json, positive delta). agy and grok are out of quota; BASIS marks them calculated and
    their entries carry no live number.
  - No entry carries an auth, approval, sandbox, hook or permission flag, a flag a launcher already sets
    (grok --tools/--no-plan/--no-subagents, muse --contributor-mode), or agy --settings.
"""
from __future__ import annotations

from typing import Literal

Profile = Literal["relay", "read", "code"]

PROFILES: tuple[str, ...] = ("relay", "read", "code")

RELAY_AGENT_TYPES: frozenset[str] = frozenset({"coordinator:op-relay", "coordinator:git-commit-agent"})

READ_AGENT_TYPES: frozenset[str] = frozenset({
    "coordinator:code-reviewer", "coordinator:staff-eng", "coordinator:staff-ux", "coordinator:staff-data-sci",
    "coordinator:plan-reviewer", "coordinator:overengineering-reviewer", "coordinator:falsifier-integrity-reviewer",
    "coordinator:reviewer", "coordinator:review", "coordinator:plan-coverage-checker", "coordinator:docs-checker",
    "coordinator:prior-art-checker", "coordinator:premise-checker", "coordinator:delivery-verifier",
    "coordinator:exit-criterion-judge", "coordinator:criterion-judge",
})

FAMILY_ALIASES: dict[str, str] = {"vibe": "mistral"}

BASIS: dict[str, str] = {
    "codex": "measured", "muse": "measured", "mistral": "measured",
    "grok": "calculated", "agy": "calculated",
}

UNREDUCIBLE: dict[str, str] = {
    "agy": (
        "calculated, not measured (agy out of quota): 8117 relay, 12009 read, 13846 code tokens = 7552 recorded "
        "envelope floor (60-tool init) plus prompt chars over 4; no flag has a sized surface, --disable-slash-commands "
        "and --agent default failed with RESOURCE_EXHAUSTED 429 before any delta, and --settings is out of the stage argv"
    ),
}

_CODEX_BASE = (
    "--disable", "apps", "--disable", "plugins",
    "--disable", "multi_agent", "--disable", "image_generation", "--disable", "skill_search",
    "--disable", "tool_suggest", "--disable", "browser_use", "--disable", "computer_use", "--disable", "goals",
    "-c", 'web_search="disabled"',
)
_CODEX_NO_REPO_DOC = ("-c", "project_doc_max_bytes=0")

_GROK_BASE = ("--disable-web-search",)
_GROK_NO_RULES = ("--rules", "none")

_MUSE_BASE = ("--disable-web-tools",)

_VIBE_TOOLS = ("bash", "read_file", "write_file", "edit", "search_replace")
_VIBE_CODE = tuple(tok for tool in _VIBE_TOOLS for tok in ("--enabled-tools", tool))
#: A relay child (op-relay, git-commit-agent) runs one `coordinator-invoke` and reads its
#: staged prompt pointer (ask_staged_prompts): without read_file the pointer is denied by
#: the approval policy and the leg stops (lo-10 probe 021b24c8, agent 18, commit leg).
_VIBE_RELAY = ("--enabled-tools", "bash", "--enabled-tools", "read_file")

_ARGV: dict[tuple[str, str], tuple[str, ...]] = {
    ("codex", "relay"): _CODEX_BASE + _CODEX_NO_REPO_DOC,
    ("codex", "read"): _CODEX_BASE,
    ("codex", "code"): _CODEX_BASE,
    ("grok", "relay"): _GROK_BASE + _GROK_NO_RULES,
    ("grok", "read"): _GROK_BASE,
    ("grok", "code"): _GROK_BASE,
    ("agy", "relay"): (),
    ("agy", "read"): (),
    ("agy", "code"): (),
    ("muse", "relay"): _MUSE_BASE,
    ("muse", "read"): _MUSE_BASE,
    ("muse", "code"): _MUSE_BASE,
    ("mistral", "relay"): _VIBE_RELAY,
    ("mistral", "read"): _VIBE_CODE,
    ("mistral", "code"): _VIBE_CODE,
}

_VIBE_ENV_CODE = (
    ("VIBE_INCLUDE_PROJECT_CONTEXT", "false"), ("VIBE_ENABLE_SUBAGENTS", "false"),
    ("VIBE_ENABLE_CONNECTORS", "false"),
)
_VIBE_ENV_RELAY = _VIBE_ENV_CODE + (("VIBE_ENABLE_MCP", "false"),)

_ENV: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {
    ("mistral", "relay"): _VIBE_ENV_RELAY,
    ("mistral", "read"): _VIBE_ENV_CODE,
    ("mistral", "code"): _VIBE_ENV_CODE,
}


def profile_for(agent_type: str | None) -> Profile:
    """The stage profile an agent type runs as: relay (shell only), read (a named reviewer or checker), else code (None included)."""
    if agent_type in RELAY_AGENT_TYPES:
        return "relay"
    if agent_type in READ_AGENT_TYPES:
        return "read"
    return "code"


def _key(family: str, profile: str) -> tuple[str, str]:
    canonical = FAMILY_ALIASES.get(family, family)
    if canonical not in BASIS:
        raise ValueError(f"start_context: unknown family {family!r}")
    if profile not in PROFILES:
        raise ValueError(f"start_context: unknown profile {profile!r}")
    return canonical, profile


def reduction(family: str, profile: str) -> tuple[str, ...]:
    """argv tokens that switch off what `profile` does not use for `family` (vibe is mistral); empty for an unreducible family.

    Raises ValueError on an unknown family or profile. Appended to the launcher's argv before the prompt.
    """
    return _ARGV[_key(family, profile)]


def reduction_env(family: str, profile: str) -> tuple[tuple[str, str], ...]:
    """(KEY, VALUE) child-environment words for the same table; only vibe takes its per-run config overrides this way."""
    return _ENV.get(_key(family, profile), ())
