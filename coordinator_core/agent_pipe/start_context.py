"""agent_pipe.start_context -- what each family worker keeps at start, by stage profile.

Pure lookups, no spawn, no file read at call time: `profile_for` (which tools a stage uses),
`reduction` / `reduction_env` (the CLI flags and child-environment words that switch off what that
profile does not use), `depth_reduction` / `depth_reduction_env` (the extra cuts a small tier adds
on top of its profile), and `AGY_LEAN_HOME_OMISSIONS` / `agy_omits_mcp` (Agy's per-worker scratch
HOME omissions, applied in `agy_spawn_env.shape_agy_child`). Every launcher reads these tables;
none spells a flag itself.

Traps:
  - Imports nothing from codex_runner (workflow imports agent_pipe, a cycle); the relay set is spelled
    here and a test pins it equal to workflow._INVOKE_ONLY_AGENT_TYPES.
  - Flag provenance: codex, muse and mistral entries are measured (docs/research/family-worker-start-context
    .../outputs/flags.json, positive delta). agy and grok CLI flags are out of quota; BASIS marks them
    calculated, while agy's per-worker lean scratch HOME reduction (20024 -> 9971 Turn-1 input tokens
    on Machine-b Hydrogen) is recorded in UNREDUCIBLE["agy"] and shaped dynamically per worker.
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
    "coordinator:reviewer", "coordinator:review", "coordinator:docs-checker",
    "coordinator:prior-art-checker", "coordinator:premise-checker", "coordinator:delivery-verifier",
    "coordinator:criterion-judge",
})

FAMILY_ALIASES: dict[str, str] = {"vibe": "mistral"}

BASIS: dict[str, str] = {
    "codex": "measured", "muse": "measured", "mistral": "measured",
    "grok": "calculated", "agy": "calculated",
}

UNREDUCIBLE: dict[str, str] = {
    "agy": (
        "calculated, not measured for CLI flags (agy out of quota): 8117 relay, 12009 read, 13846 code tokens = 7552 recorded "
        "envelope floor (60-tool init) plus prompt chars over 4; no flag has a sized surface, --disable-slash-commands "
        "and --agent default failed with RESOURCE_EXHAUSTED 429 before any delta, and --settings is out of the stage argv; "
        "per-worker lean scratch HOME shaping (Machine-b Hydrogen probe: 20024 -> 9971 Turn-1 input tokens) omits "
        "GEMINI.md, skills/, agents/, rules/ and omits mcp_config.json on relay or without .project-rag"
    ),
}

AGY_LEAN_HOME_OMISSIONS: tuple[str, ...] = ("GEMINI.md", "skills", "agents", "rules")

_CODEX_BASE = (
    "--disable", "apps", "--disable", "plugins",
    "--disable", "multi_agent", "--disable", "image_generation", "--disable", "skill_search",
    "--disable", "tool_suggest", "--disable", "browser_use", "--disable", "computer_use", "--disable", "goals",
    "-c", 'web_search="disabled"',
)
_CODEX_NO_REPO_DOC = ("-c", "project_doc_max_bytes=0")

_GROK_BASE = ("--disable-web-search",)
_GROK_NO_RULES = ("--rules", "none")

_MUSE_BASE = ("--disable-web-tools", "--no-foreign-personal-context")
#: Not a measured start-context saving: keeps a stage worker's run out of the operator's muse session log.
MUSE_ISOLATION = ("--no-session-log",)

#: `index_builder` stays disabled.
_VIBE_RAG_TOOLS = ("re:^project_rag.*", "re:^this_repo.*", "re:^reference_library.*")
_VIBE_TOOLS = ("bash", "read_file", "write_file", "edit", "search_replace", *_VIBE_RAG_TOOLS)
_VIBE_CODE = tuple(tok for tool in _VIBE_TOOLS for tok in ("--enabled-tools", tool))
_VIBE_READ_TOOLS = ("read_file", *_VIBE_RAG_TOOLS)
_VIBE_READ = tuple(tok for tool in _VIBE_READ_TOOLS for tok in ("--enabled-tools", tool))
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
    ("mistral", "read"): _VIBE_READ,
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

# invariant: the per-tier start-context depth is keyed (family, profile, tier), added on top of
# the profile tables, and measured like every other entry (flags.json, positive delta); an
# unlisted tier adds nothing and depth never repeats a key the profile already sets, so the
# per-turn cached-input premium shrinks by the depth's saving on every turn of a run
# (PM ruling 2026-12-03: "fight the drivers of cost"; context reduction endorsed).
_VIBE_DEPTH_ENV = (
    ("VIBE_ENABLE_BACKGROUND_PROCESSES", "false"), ("VIBE_INCLUDE_COMMIT_SIGNATURE", "false"),
)
_DEPTH_ARGV: dict[tuple[str, str, int], tuple[str, ...]] = {}
_DEPTH_ENV: dict[tuple[str, str, int], tuple[tuple[str, str], ...]] = {
    ("mistral", profile, tier): _VIBE_DEPTH_ENV for profile in PROFILES for tier in (1, 2, 3)
}
# external-constraint: mistral resolves only tiers 1-3 (model-tiers.json null cells above);
# a tier outside the table keeps the profile base and is never an error.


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


def _depth_key(family: str, profile: str, tier: int) -> tuple[str, str, int]:
    """Validated (family, profile, tier) key; the family and profile rules match `reduction`."""
    if isinstance(tier, bool) or not isinstance(tier, int):
        raise ValueError(f"start_context: tier must be an integer tier number, got {tier!r}")
    return (*_key(family, profile), tier)


def depth_reduction(family: str, profile: str, tier: int) -> tuple[str, ...]:
    """argv tokens the tier's depth adds beyond `reduction`; no measured argv unit yet, so () today.

    A tier with no table entry adds nothing. Pure lookup: the same arguments return the same
    bytes on every call, so a run's trimmed start context is byte-identical on every turn.
    """
    return _DEPTH_ARGV.get(_depth_key(family, profile, tier), ())


def depth_reduction_env(family: str, profile: str, tier: int) -> tuple[tuple[str, str], ...]:
    """(KEY, VALUE) child-environment words the tier's depth adds beyond `reduction_env`.

    The launcher resolves the tier once at arm spawn (the same resolution that picks the
    model) and the depth is constant for the run; depth words never collide with the
    profile's own env keys.
    """
    return _DEPTH_ENV.get(_depth_key(family, profile, tier), ())


def agy_omits_mcp(profile: str, *, has_example_retrieval_repo: bool) -> bool:
    """Whether an Agy worker's lean scratch HOME omits `mcp_config.json` for `profile` and repo `.project-rag` presence.

    Pure lookup, zero IO/spawn; validates `profile` via `_key("agy", profile)` and raises `ValueError` on unknown profile.
    """
    _, canonical_profile = _key("agy", profile)
    return canonical_profile == "relay" or not has_example_retrieval_repo


def vibe_omits_mcp(profile: str, *, withheld: bool = False) -> bool:
    """Whether a Mistral/Vibe worker omits MCP (`VIBE_ENABLE_MCP=false`) for `profile` or an explicit repo opt-out."""
    _, canonical_profile = _key("mistral", profile)
    return canonical_profile == "relay" or withheld


def muse_isolation(*, enabled: bool = False) -> tuple[str, ...]:
    """Non-start-context Muse CLI isolation flags (`--no-session-log`) when `enabled`."""
    return MUSE_ISOLATION if enabled else ()
