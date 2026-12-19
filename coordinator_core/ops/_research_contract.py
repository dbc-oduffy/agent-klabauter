"""coordinator_core.ops._research_contract — research-by-value-class vocabulary as data.

Purpose: one home for the value classes, appetites, sources, seed kinds, depths, tier table,
pipeline names and deep-roster roles shared by research.shape, the research emit route and the
chain composer. Pure: no I/O, no op registration.

Negative-spec: applies no tier logic (research_shape does); authors no manifest or template.
"""

from __future__ import annotations

from typing import Final, NotRequired, TypedDict

VALUE_CLASSES: Final = ("scouts", "corpus", "unblock", "spike")
APPETITES: Final = ("small", "medium", "large")
SOURCES: Final = ("web", "repo", "structured", "notebooklm")
# research.seeds[].kind -> the source (pipeline) a seed of that kind feeds. paper -> web is an
# inference: no destination was named for papers.
SEED_KINDS: Final = ("video", "doc", "repo", "paper")
SEED_KIND_SOURCE: Final[dict[str, str]] = {
    "repo": "repo",
    "video": "notebooklm",
    "doc": "web",
    "paper": "web",
}
DEPTHS: Final = ("standard", "deep", "deeper", "deepest")
TIERS: Final = ("scouts", "corpus", "unblock", "spike")
# A tier spelling an emitted script may still send, mapped to its current name.
LEGACY_TIER_ALIASES: Final[dict[str, str]] = {"deep": "unblock"}
# local-only: every output stays under machine-local research.local_root, outside every repo.
DESTINATIONS: Final = ("repo", "local-only")

# TIER_TABLE[value_class][appetite] -> tier: small moves down a notch, large up, clamped.
# corpus never rises to unblock: unblock is the stuck-delivery diagnostic, reached only by
# value_class unblock. More thoroughness is depth (standard < deep < deeper < deepest).
TIER_TABLE: Final[dict[str, dict[str, str]]] = {
    "scouts": {"small": "scouts", "medium": "scouts", "large": "corpus"},
    "corpus": {"small": "scouts", "medium": "corpus", "large": "corpus"},
    "unblock": {"small": "corpus", "medium": "unblock", "large": "unblock"},
    "spike": {"small": "spike", "medium": "spike", "large": "spike"},
}
SPIKE_CLASS: Final = "spike"

# A research block whose `sources` name any of these is raised from scouts to corpus. A scout
# question's repo/local target is read by that scout and does not floor the tier.
FLOOR_SOURCES: Final = frozenset({"repo", "structured", "notebooklm"})

SCOUTS_PIPELINE: Final = "scouts"
DEEP_PIPELINE: Final = "unblock"
PREFLIGHT_PIPELINE: Final = "nlm-preflight"
SPIKE_PIPELINE: Final = "spike"

# What each pipeline is for, named in the shape reason: class `unblock` resolves to the unblock
# diagnostic, which a comprehension ask must not run by mistake.
PIPELINE_JOBS: Final[dict[str, str]] = {
    SCOUTS_PIPELINE: "quick web scouts over the ask",
    SPIKE_PIPELINE: "bounded spike: web research plus local empirical probes to a viable/not-viable verdict",
    "web": "web corpus survey",
    "repo": "repo corpus survey",
    "structured": "structured-data corpus survey",
    "notebooklm": "NotebookLM corpus survey",
    DEEP_PIPELINE: "the unblock-us diagnostic (diagnose, decompose, challenge) for an EM stuck "
    "delivering, not a comprehension survey; use --research-class corpus to understand a subject, "
    "with --research-depth deep|deeper|deepest for more thoroughness",
}

# Deep roster: role members carry the role in DoE's templates, not in a persona.
UNBLOCK_ROLES: Final = ("diagnose", "decompose", "challenge")
UNBLOCK_ROLE_AGENT_TYPE: Final = "coordinator:spike-worker"

# One specialist per source in the deep roster; sources absent here get none.
# invariant: UE_SOURCE has no entry; its agent is resolved per repo by ue_research_route.route_for.
SOURCE_SPECIALIST: Final[dict[str, str]] = {
    "web": "coordinator:research-specialist",
    "repo": "coordinator:repo-specialist",
}

UE_SOURCE: Final = "unreal"

# The bound is load: every scout is one more Sonnet LLM on a box already running ~50.
MAX_SCOUT_QUESTIONS: Final = 8

# Per-question scout targets: web (default), a named repo path, a local-box probe, the ue-addon route.
SCOUT_TARGETS: Final = ("web", "repo", "local", UE_SOURCE)
DEFAULT_SCOUT_TARGET: Final = "web"
SCOUT_MODES: Final = ("split", "combine")
DEFAULT_SCOUT_MODE: Final = "split"
# The one fan-out item of a combine run and of a bare ask.
COMBINED_SCOUT_ITEM: Final = "question"
# Opens each target line of a question's ask.md section (one line per target); a web-only
# question carries none.
TARGET_LINE_PREFIX: Final = "Target: "
# dispatch.emit params the CLI sends and the research route reads.
SCOUT_QUESTIONS_PARAM: Final = "scout_questions"
SCOUT_MODE_PARAM: Final = "scout_mode"

# Scouts-segment names: list of local-target question slugs, and the flag true iff it is non-empty.
PROBES_LIST: Final = "probes"
LOCAL_PROBE_FLAG: Final = "local_probe"
# Splits a target entry string: source, then (local only) probe id, then arg.
TARGET_ENTRY_SEP: Final = ":"
# A local arg is substituted into a shell command; only this charset (fullmatch) is admitted.
PROBE_ARG_PATTERN: Final = r"[A-Za-z0-9._-]+"
# DoE's probe allowlist, relative to the content root; a probe whose ref is PROBE_NO_REF takes no arg.
SCOUTS_ASK_FRAGMENT: Final = "contract/scouts-ask-fragment.json"
PROBE_ALLOWLIST_KEY: Final = "probe_allowlist"
PROBE_NO_REF: Final = "none"
# A CLI probe (DoE probe_rules.cli_class) fronts a local command-line tool: its entry has
# PROBE_CLASS_KEY == PROBE_CLI_CLASS, names the tool under PROBE_TOOL_KEY, and carries under
# PROBE_VERBS_KEY a MAP of verb -> the question it answers. The verb set is the map's keys, each
# fullmatching PROBE_ARG_PATTERN; the ref is prose. The target grammar is `local:<probe id>:<verb>`;
# the verb takes the arg slot and must be a key of the entry's verbs map.
# An allowlist entry's per-OS command text: `commands[<host OS key>]`, `{ref}` standing for the target's arg.
PROBE_COMMANDS_KEY: Final = "commands"
PROBE_REF_TOKEN: Final = "{ref}"
HOST_OS_KEYS: Final[dict[str, str]] = {"darwin": "macOS", "win32": "Windows"}
HOST_OS_DEFAULT: Final = "Linux"
PROBE_CLASS_KEY: Final = "class"
PROBE_CLI_CLASS: Final = "cli"
PROBE_TOOL_KEY: Final = "tool"
PROBE_VERBS_KEY: Final = "verbs"
# Keys of the sizing object's research block.
QUESTION_MODE_KEY: Final = "question_mode"
QUESTION_TARGETS_KEY: Final = "question_targets"
QUESTION_TARGET_NEED_KEY: Final = "need"
TARGET_NEEDS: Final = ("optional", "required")
UE_SKIP_REMEDY: Final = (
    "declare a pre-planning provider in example-retrieval-repo-ue-addon, or resubmit the UE part "
    "separately (sizing-assemble --amend-research <sizing>)"
)
PROBE_SKIP_REMEDY: Final = (
    "name a probe from the allowlist with an allowed verb and arg, or resubmit the local part separately "
    "(sizing-assemble --amend-research <sizing>)"
)
# research.primary names the source whose segments run first and whose findings outrank the rest.
PRIMARY_KEY: Final = "primary"
PRIMARIES: Final = ("repo",)


def seed_sources(seeds) -> list[str]:
    """Sources fed by `seeds` ({kind, url} mappings), first-seen order, no repeats; None or [] -> [].

    Raises ValueError on a kind outside SEED_KINDS.
    """
    out: list[str] = []
    for seed in seeds or ():
        kind = seed.get("kind")
        if kind not in SEED_KIND_SOURCE:
            raise ValueError(f"research.seeds kind {kind!r} is not one of {list(SEED_KINDS)}")
        if SEED_KIND_SOURCE[kind] not in out:
            out.append(SEED_KIND_SOURCE[kind])
    return out


class ScoutTarget(TypedDict):
    """One target (SCOUT_TARGETS) and its ref ("" for web)."""

    target: str
    ref: str
    need: NotRequired[str]


class SkippedTarget(TypedDict):
    """A target the emit left out: its question index, target, reason and remedy."""

    question: int
    target: str
    reason: str
    remedy: str


class ScoutQuestion(TypedDict):
    """One scout question: its text and its ordered, non-empty list of targets."""

    text: str
    targets: list[ScoutTarget]


class ShapeResult(TypedDict):
    """research.shape return: tier, the reason (names the notch and any floor), ordered manifests, per-pipeline flags."""

    tier: str
    reason: str
    pipelines: list[str]
    flags: dict[str, dict[str, str]]
    primary: NotRequired[str]
