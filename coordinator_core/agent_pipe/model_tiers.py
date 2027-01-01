"""Conservative model routing roles, distinct from benchmark quality equivalence.

Only documented or locally catalogued choices are populated. A missing role is unknown,
not permission to invent a higher tier. In particular Terra's catalogue description does
not establish its quality tier, and no Fable/Mythos equivalent has been verified.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Iterable

TIERS = ("haiku", "sonnet", "opus", "fable", "mythos")
# Canonical `grok --reasoning-effort` levels. A named stage effort is kept.
# A workflow stage that omits effort does not receive one.
GROK_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
# PM: the Grok EM defaults to medium effort; a named --reasoning-effort overrides it.
GROK_EM_EFFORT = "medium"
GROK_EXECUTE_EFFORT = "medium"
# Canonical `agy --effort` levels (`agy --help`: low|medium|high|xhigh|max).
AGY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# PM: the Agy EM defaults to medium effort; a named --effort overrides it.
AGY_EM_EFFORT = "medium"
# external-constraint: `claude --help` lists --effort levels low, medium, high, xhigh, max.
CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Canonical `vibe --thinking` levels (`vibe -h`: off|low|medium|high|xhigh|max, or a
# level the model lists). Headless EM plans at high.
MISTRAL_EM_EFFORT = "high"
# trap: the reasoning levels of zai-glm and of the mistral-5 models are exactly low/high/max,
# with no medium, so the worker/executor slot lands on high.
ZAI_GLM_REASONING_LEVELS = ("low", "high", "max")
MISTRAL_ROLE_EFFORTS: dict[str, str] = {
    "scout": "low", "executor": "high", "em": "high", "planner": "max", "reviewer": "max",
}
# Pinned fallback when no catalog is readable; never a -flash/-fast id.
ZAI_GLM_PIN = "zai-glm-5-3"
# external-constraint: muse 1.4.25 reasoning_effort levels; muse-wonder-1.0 is the only model verified by a run, so every routing slot holds it.
MUSE_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
MUSE_EM_EFFORT = "high"
MUSE_EXECUTE_EFFORT = "medium"

def _load_table() -> dict:
    with (Path(__file__).with_name("model-tiers.json")).open(encoding="utf-8") as fh:
        return json.load(fh)


_TABLE = _load_table()

#: Compaction cap for muse launches, mirroring the Claude/Codex 400k auto-compact cap: a 1M-window
#: model compacts at 400k; a smaller window compacts late, at the window minus RESERVE_TOKENS
#: (the existing _AUTO_COMPACT_RESERVE_TOKENS precedent: capped output + buffer), never at a flat
#: fraction of a small window. Windows come from the provider catalog recorded in model-tiers.json.
CAP_TOKENS = 400_000
RESERVE_TOKENS = 33_000
MUSE_CONTEXT_WINDOWS: dict[str, int] = dict(_TABLE.get("muse_context_windows") or {})


def compaction_flags(model: object) -> list[str]:
    """`--context-compaction-*` flags for a muse launch of `model`; [] when the window is unknown
    or too small to leave the reserve. Hard threshold stays at the window edge (1.0)."""
    if not isinstance(model, str):
        return []
    window = MUSE_CONTEXT_WINDOWS.get(model)
    if not isinstance(window, int) or isinstance(window, bool) or window <= RESERVE_TOKENS:
        return []
    frac = min(CAP_TOKENS, window - RESERVE_TOKENS) / window
    text = f"{frac:.6f}".rstrip("0").rstrip(".")
    return ["--context-compaction-soft-threshold", text, "--context-compaction-hard-threshold", "1.0"]


FALLBACK_TIER: int = _TABLE["fallback_tier"]
LAUNCH_TIERS: dict[str, int] = dict(_TABLE["launch_tiers"])
TIER_NUMBERS: tuple[int, ...] = tuple(sorted(int(n) for n in _TABLE["tiers"]))
CLAUDE_ALIASES: dict[int, str] = {n: _TABLE["tiers"][str(n)]["claude"] for n in TIER_NUMBERS}
MODEL_SOURCES: dict[str, str] = {k: v for k, v in _TABLE["sources"].items() if k != "claude"}

# Accepted historical ID retained as metadata, never selected for new work: the official
# page deprecates Medium 3.5 on 2026-10-31 and directs new integrations to Large 4.
DEPRECATED_MODELS = {
    "mistral-medium-3-5": {
        "provider": "mistral", "replacement": "mistral-large-4", "deprecated_on": "2026-10-31",
        "source": "https://docs.mistral.ai/models/mistral-medium-3-5-26-04",
    },
    "grok-build": {
        "provider": "grok", "replacement": "grok-4.7", "deprecated_on": "2026-11-23",
        "source": "CLI alias, not a catalogued model id; grok models 2026-11-23",
    },
}

_EXPLICIT_STANDARD = frozenset({
    ("codex", "gpt-6.1-sol"),
    ("codex", "gpt-6-sol"), ("codex", "gpt-5.6-sol"), ("codex", "gpt-5.6-luna"),
    ("agy", "gemini-3.8-flash"), ("agy", "gemini-3.8-flash-medium"), ("agy", "gemini-4-neon"),
    ("agy", "gemini-4-hydrogen"),
    # Previous generation. Selectable, not a routing tier.
    ("grok", "grok-4.6"),
    ("muse", "muse-wonder-1.0"),
})
_EXPLICIT_FRONTIER = frozenset({("codex", "gpt-6-astra"), ("codex", "gpt-6.2-astra"), ("agy", "gemini-4-argon"), ("agy", "gemini-4-argon-high"), ("grok", "grok-4.7")})


def effort_for_role(family: str, role: str) -> str:
    """Thinking/effort level `family` runs for `role`. Mistral-family roles each have their
    own level; other families keep their named EM effort."""
    if family == "mistral":
        try:
            return MISTRAL_ROLE_EFFORTS[role]
        except KeyError:
            raise ValueError(f"unknown role {role!r}; known: {sorted(MISTRAL_ROLE_EFFORTS)}") from None
    return {"grok": GROK_EM_EFFORT, "agy": AGY_EM_EFFORT, "muse": MUSE_EM_EFFORT}.get(family, MISTRAL_EM_EFFORT)


def _zai_version(model: str) -> tuple[int, ...]:
    m = re.fullmatch(r"zai-glm-(\d+(?:\.\d+)*)", model)
    return tuple(int(p) for p in m.group(1).split(".")) if m else ()


def latest_zai_glm(available: Iterable[str]) -> str:
    """Newest published non-flash zai-glm id from `available`; ZAI_GLM_PIN when none qualify.

    -flash/-fast ids are never selected. Aliases like zai-glm-latest
    do not parse as versions and are ignored in favour of concrete ids.
    """
    candidates = [m for m in available if _zai_version(m) and "flash" not in m and "fast" not in m]
    if not candidates:
        return ZAI_GLM_PIN
    return max(candidates, key=_zai_version)


def _vibe_catalog_path() -> Path:
    """Model catalog cache under `$VIBE_HOME` (default `~/.vibe`), the same
    location vibe-coordinator's serve check reads."""
    home = os.environ.get("VIBE_HOME") or str(Path.home() / ".vibe")
    return Path(home) / "model_catalog_cache.json"


def resolve_mistral_model(catalog_path: Path | None = None) -> str:
    """Auto-upgraded mistral-family model: newest non-flash zai-glm in the vibe model
    catalog cache, else the pin. Reads no network."""
    path = catalog_path or _vibe_catalog_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ZAI_GLM_PIN
    ids: list[str] = []

    def _walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "id" and isinstance(value, str):
                    ids.append(value)
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(raw)
    return latest_zai_glm(ids)


def served_mistral_model(model: str) -> str:
    """`model`, or the tier-1 Nano with one stderr line where `model` is a Flash and Vibe's model list says the
    plan does not serve it. A list that is missing, broken or silent about `model` leaves it."""
    if not re.fullmatch(r"mistral-[\d-]+-flash", model):
        return model
    try:
        cache = json.loads(_vibe_catalog_path().read_text(encoding="utf-8"))
        newest = max(cache.values(), key=lambda entry: entry.get("stored_at_timestamp") or 0)
        listed = [m for m in newest["payload"]["models"]
                  if model == m.get("id") or model in (m.get("aliases") or ())]
        if not listed or any(not (m.get("requires") or {}).get("kind") for m in listed):
            return model
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return model
    nano = resolve("mistral", 1)[1]
    print(f"this plan does not serve {model}; starting {nano}", file=sys.stderr)
    return nano


class ModelSlotBlocked(LookupError):
    """The family has no verified model in the tier slot a role needs; never falls back."""

    def __init__(self, family: str, role: str, tier: str | int) -> None:
        self.family, self.role, self.tier = family, role, tier
        super().__init__(f"BLOCKED: {family} has no verified {tier} slot for role {role}")


def _coerce_tier(tier: object) -> int:
    """Tier number the table can answer for; None, bool, non-numeric and out-of-range give FALLBACK_TIER."""
    if isinstance(tier, bool):
        return FALLBACK_TIER
    if isinstance(tier, str) and tier.strip().isdecimal():
        tier = int(tier.strip())
    if isinstance(tier, int) and tier in TIER_NUMBERS:
        return tier
    return FALLBACK_TIER


def resolve(family: str, tier: object) -> tuple[int, str]:
    """(tier_used, model) for `family` at `tier`.

    An absent or unknown tier becomes FALLBACK_TIER; a null cell walks down to tier 1 within
    the family and the returned tier_used is the one actually answered. Raises ModelSlotBlocked
    when no cell at or below the tier is populated and ValueError for an unknown family.
    """
    if family not in _TABLE["tiers"]["1"]:
        raise ValueError(f"unknown family {family!r}; known: {sorted(_TABLE['tiers']['1'])}")
    requested = _coerce_tier(tier)
    for n in sorted((t for t in TIER_NUMBERS if t <= requested), reverse=True):
        cell = _TABLE["tiers"][str(n)][family]
        if cell is not None:
            return n, cell
    raise ModelSlotBlocked(family, "tier-table", requested)


_FRONTMATTER_FIELD = {key: re.compile(rf"^{key}:[ \t]*(.*?)[ \t]*$", re.MULTILINE) for key in ("tier", "model")}
_CLAUDE_ALIAS_TIERS = {alias: n for n, alias in CLAUDE_ALIASES.items()}


def _frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[3:end] if end != -1 else ""


def _field_value(block: str, key: str) -> str | None:
    match = _FRONTMATTER_FIELD[key].search(block)
    if match is None:
        return None
    return match.group(1).split(" #", 1)[0].strip().strip("'\"").strip().lower()


def tier_of_definition(text: str) -> int:
    """Tier an agent definition names: frontmatter `tier: N`, else the claude-column inverse of
    `model:`, else FALLBACK_TIER. A present but malformed `tier:` is FALLBACK_TIER, never an error."""
    block = _frontmatter(text if isinstance(text, str) else "")
    tier = _field_value(block, "tier")
    if tier is not None:
        return _coerce_tier(tier)
    model = _field_value(block, "model")
    return _CLAUDE_ALIAS_TIERS.get(model, FALLBACK_TIER) if model else FALLBACK_TIER


_AGENT_TIERS_BY_DIR: dict[Path | None, dict[str, int]] = {}


def agent_tiers() -> dict[str, int]:
    """`{agent name: tier}` from the installed agent definitions' declared tier.

    Built once per agents directory and cached for the process; later calls read no file. A
    definition that cannot be read is absent. No agents directory gives an empty map.
    """
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _agents_dir

    agents_dir = _agents_dir()
    if agents_dir not in _AGENT_TIERS_BY_DIR:
        tiers: dict[str, int] = {}
        for path in sorted(agents_dir.glob("*.md")) if agents_dir is not None else ():
            try:
                tiers[path.stem] = tier_of_definition(path.read_text(encoding="utf-8"))
            except OSError:
                continue
        _AGENT_TIERS_BY_DIR[agents_dir] = tiers
    return _AGENT_TIERS_BY_DIR[agents_dir]


def __getattr__(name: str) -> object:
    if name == "AGENT_TIERS":
        return agent_tiers()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def model_for_agent(family: str, agent_type: str, definition_text: str | None = None) -> str:
    """Model `family` runs for `agent_type`.

    `agent_type` naming a LAUNCH_TIERS entry (a headless launch with no definition) uses that
    tier; a `definition_text` sets the tier itself; otherwise the tier is the installed
    definition's entry in AGENT_TIERS. An agent type with no installed definition, or none at
    all, runs FALLBACK_TIER.
    """
    if definition_text is None and agent_type in LAUNCH_TIERS:
        return resolve(family, LAUNCH_TIERS[agent_type])[1]
    if definition_text is not None:
        return resolve(family, tier_of_definition(definition_text))[1]
    return resolve(family, agent_tiers().get(agent_type.rpartition(":")[2]))[1]


def model_tier(provider: str, model: str) -> str:
    """Known frontier/standard attribution tier; unknown model names remain unknown."""
    key = (provider.lower(), model.lower())
    # Grok Build documents its CLI default alias, but does not establish a fixed
    # underlying model quality tier. Routing a reviewer there is not provenance evidence.
    if key == ("grok", "grok-build"):
        return "unknown"
    if key in _EXPLICIT_FRONTIER:
        return "frontier"
    if key in _EXPLICIT_STANDARD:
        return "standard"
    if key[0] == "claude" or key[0] not in _TABLE["tiers"]["1"]:
        return "unknown"
    opus_tier = _CLAUDE_ALIAS_TIERS["opus"]
    if _TABLE["tiers"][str(opus_tier)][key[0]] == key[1]:
        return "frontier"
    for n in TIER_NUMBERS:
        if _TABLE["tiers"][str(n)][key[0]] == key[1]:
            return "standard"
    return "unknown"
