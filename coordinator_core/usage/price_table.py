"""The one engine-owned model-to-list-price table and per-message USD estimate.

Stdlib only, no I/O, no spawn: consumers outside this package (DoE's
session_spend.py) load it by file path via importlib.util.spec_from_file_location.
price_table.json beside this file publishes the same table for non-Python
consumers; test_price_table.py fails when the two disagree, so edit both.
List prices stand in for subscription-limit weight. A model or mode missing
here prices as None (unpriced), never as a guess.
"""

from __future__ import annotations

from typing import Mapping
import re

TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

CACHE_READ_MULT = 0.1
CACHE_WRITE_MULT = 1.25

# USD per 1M tokens, keyed by model family. tier_* apply when the message
# prompt (input + cache_read + cache_creation) exceeds tier_prompt_tokens.
PRICES: dict[str, dict[str, float]] = {
    "claude-opus-5-6": {"input": 4.0, "output": 20.0, "cache_read_mult": 0.05, "fast_multiplier": 2.0},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read_mult": 0.05, "fast_multiplier": 2.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0, "fast_multiplier": 2.0},
    "claude-opus-4-8": {"input": 5.0, "output": 25.0},
    "claude-opus-4-7": {"input": 5.0, "output": 25.0},
    "claude-opus-4-6": {"input": 5.0, "output": 25.0},
    "claude-opus-4-5": {"input": 5.0, "output": 25.0},
    "claude-sonnet-5-6": {"input": 2.0, "output": 10.0, "cache_read_mult": 0.05},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read_mult": 0.05},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "claude-haiku-5-5": {
        "input": 0.10,
        "output": 0.50,
        "tier_prompt_tokens": 100_000,
        "tier_input": 0.50,
        "tier_output": 2.50,
    },
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0},
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_read_mult": 0.025, "fast_multiplier": 2.0},
    "claude-mythos-5-2": {"input": 8.0, "output": 40.0, "cache_read_mult": 0.025, "fast_multiplier": 2.0},
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cache_read_mult": 0.025},
    "claude-mythos-5-1": {"input": 10.0, "output": 50.0, "cache_read_mult": 0.025},
    "claude-fable-5": {"input": 10.0, "output": 50.0},
    "claude-mythos-5": {"input": 10.0, "output": 50.0},
}

# These are API-equivalent list prices, not a claim about a subscription invoice.
RATE_PROVENANCE: dict[str, dict[str, str | None]] = {}
for _model in PRICES:  # Only the claude rows exist at this point.
    PRICES[_model]["cache_write_1h_mult"] = 2.0
    RATE_PROVENANCE[_model] = {
        "source": "https://platform.claude.com/docs/en/about-claude/pricing.md",
        "verified_at": "2026-12-22", "basis": "API list prices; 5m and 1h cache writes",
        "effective_from": None,
    }

# First-party model pages checked 2026-11-07. Cache writes use 30m retention.
for _model, _input, _output, _cache_mult in (
    ("gpt-6.2-sol", 2.0, 10.0, 0.05),
    ("gpt-6.1-sol", 2.0, 10.0, 0.05),
    ("gpt-6.1-terra", 1.0, 5.0, 0.05),
    ("gpt-6-astra", 10.0, 50.0, 0.1),
    ("gpt-6-luna", 0.1, 0.5, 0.1),
):
    PRICES[_model] = {
        "input": _input, "output": _output, "cache_read_mult": _cache_mult,
        "tier_prompt_tokens": 272_000, "tier_input": _input * 2, "tier_output": _output * 1.5,
        "fast_multiplier": 2.0, "flex_multiplier": 0.5, "batch_multiplier": 0.5,
    }
    if _model in {"gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-astra"}:
        PRICES[_model]["ultrafast_multiplier"] = 6.0  # List rate; 6.2 promo is 3x through 2027-02-28.
    RATE_PROVENANCE[_model] = {
        "source": f"https://developers.openai.com/api/docs/models/{_model}",
        "verified_at": "2026-11-07", "basis": "API list prices; 30m cache writes",
        "effective_from": None,  # The source states current rates, not their start date.
    }

# GPT-6.2 Sol read from the OpenAI pricing page 2026-11-19: Standard $2 in / $0.10 cached / $2.50
# cache write / $10 out per 1M; Fast 2x, Batch 0.5x, Ultrafast list 6x; >272K prompt 2x in / 1.5x out.
RATE_PROVENANCE["gpt-6.2-sol"].update(
    source="https://developers.openai.com/api/docs/pricing", verified_at="2026-11-19",
)

PRICES["gpt-6.2-astra"] = {
    "input": 8.0, "output": 40.0, "cache_read_mult": 0.05,
    "tier_prompt_tokens": 272_000, "tier_input": 16.0, "tier_output": 60.0,
    "fast_multiplier": 2.0, "ultrafast_multiplier": 3.0,
}
RATE_PROVENANCE["gpt-6.2-astra"] = {
    "source": "https://developers.openai.com/api/docs/pricing",
    "verified_at": "2026-11-20", "basis": "API-equivalent estimate; current Ultrafast rate; not an invoice",
    "effective_from": None,
}

# GPT-6.3 Astra read from the OpenAI pricing page 2026-12-19: Standard $8 in / $0.40 cached / $10 30m
# cache write / $20 12h cache write / $40 out per 1M; >272K prompt $16 / $0.80 / $20 / $40 / $60.
# Fast 2x, Batch 0.5x. The page lists no Flex and the model page lists no Ultrafast: both stay unpriced.
PRICES["gpt-6.3-astra"] = {
    "input": 8.0, "output": 40.0, "cache_read_mult": 0.05,
    "tier_prompt_tokens": 272_000, "tier_input": 16.0, "tier_output": 60.0,
    "fast_multiplier": 2.0, "batch_multiplier": 0.5,
}
RATE_PROVENANCE["gpt-6.3-astra"] = {
    "source": "https://developers.openai.com/api/docs/pricing",
    "verified_at": "2026-12-19", "basis": "API-equivalent estimate; Standard, Fast and Batch; not an invoice",
    "effective_from": None,
}

# Standard text rate card checked 2026-11-24. Retention is a subset of all writes.
for _family in ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna"):
    PRICES[_family]["cache_write_12h_mult"] = 2.5

# Gemini 3.8 Flash standard paid tier through 2026-12-31; Google schedules $1.50/$7.50 (cache read
# $0.15) from 2027-01-01. Re-check the pricing page then. Cache writes carry no surcharge.
PRICES["gemini-3.8-flash"] = {"input": 0.75, "output": 3.75, "cache_read_mult": 0.1, "cache_write_mult": 1.0}
RATE_PROVENANCE["gemini-3.8-flash"] = {
    "source": "https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash",
    "verified_at": "2026-11-16", "basis": "API list prices, Standard paid tier, per 1M tokens; output includes thinking",
    "effective_from": None,  # The page states the rate for a window ending 2026-12-31, not its start.
}

# Gemini 4 family verified 2026-11-23: Carbon $4/$20 standard ($2/$10 intro thru 2026-11-30, 95% cache read
# discount), Neon $3/$15 standard (95% cache read discount), Hydrogen $1.50/$7.50 flat across 1M context.
for _gmodel, _ginput, _goutput, _gcache_mult, _gbasis in (
    ("gemini-4-carbon", 4.0, 20.0, 0.05,
     "API list prices, Standard paid tier ($4/$20; $2/$10 intro thru 2026-11-30), per 1M tokens; 95% cache read discount; output includes thinking"),
    ("gemini-4-neon", 3.0, 15.0, 0.05,
     "API list prices, Standard paid tier, per 1M tokens; 95% cache read discount; output includes thinking"),
    ("gemini-4-hydrogen", 1.5, 7.5, 0.1,
     "API list prices, Standard paid tier flat across 1M context, per 1M tokens; output includes thinking"),
):
    PRICES[_gmodel] = {
        "input": _ginput, "output": _goutput,
        "cache_read_mult": _gcache_mult, "cache_write_mult": 1.0,
    }
    RATE_PROVENANCE[_gmodel] = {
        "source": f"https://ai.google.dev/gemini-api/docs/pricing#{_gmodel}",
        "verified_at": "2026-11-23", "basis": _gbasis, "effective_from": None,
    }

PRICES["gemini-helium"] = {"input": 1.5, "output": 7.5, "cache_read_mult": 0.05, "cache_write_mult": 1.0}
RATE_PROVENANCE["gemini-helium"] = {
    "source": "https://ai.google.dev/gemini-api/docs/pricing#gemini-helium",
    "verified_at": "2026-12-23", "basis": "API list prices, Standard paid tier, per 1M tokens; output includes thinking",
    "effective_from": None,
}

_GEMINI_EFFORT = r"-(?:minimal|low|medium|high|xhigh|max)"
# A claude id matches its row only bare, `[1m]`, dated, or dated then `[1m]`.
_CLAUDE_SUFFIX = r"(-\d{8})?(\[1m\])?"


def model_family(model: str | None) -> str | None:
    """Return the PRICES key `model` starts with (dated suffixes drop), else None.

    A claude suffix must be `[1m]` and/or an 8-digit date, so `claude-opus-5` never claims
    an unlisted `claude-opus-5-7`.

    Gemini ids are also accepted in agy's display form (`Gemini 3.8 Flash (Medium)`); an effort
    suffix or date resolves to the family, any other suffix (`-lite`, `-tts`) is a different model.
    """
    if not model:
        return None
    if model.lower().startswith("gemini"):
        model = re.sub(r"\s*\([^)]*\)\s*$", "", model).strip().lower().replace(" ", "-")
        model = re.sub(r"^gemini-(carbon|neon|hydrogen)(?=-|$)", r"gemini-4-\1", model)
    for key in PRICES:
        if model.startswith(key):
            rest = model[len(key):]
            if key.startswith("claude-") and not re.fullmatch(_CLAUDE_SUFFIX, rest):
                continue
            if key.startswith("gpt-") and rest and not re.fullmatch(r"-\d{4}-?\d{2}-?\d{2}", rest):
                continue
            if key.startswith("gemini-") and rest and not re.fullmatch(rf"({_GEMINI_EFFORT})?(-\d{{4}}-?\d{{2}}-?\d{{2}})?", rest):
                continue
            return key
    return None


def _n(usage: Mapping, field: str) -> int:
    v = usage.get(field)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def tier_threshold(model: str | None) -> int | None:
    """Prompt tokens above which one message of `model` takes tier rates; None when it has no tier or no price."""
    family = model_family(model)
    return None if family is None else PRICES[family].get("tier_prompt_tokens")


def price_tokens(
    model: str | None, tokens: Mapping, *, over_tier: bool, speed: str | None
) -> float | None:
    """List-price USD for a token group sharing one model, speed and tier; None when unpriced.

    `tokens` counts `input`, `output`, `cache_read`, `cache_write` (all cache writes), and its
    subsets `write_1h` and `ttl_12h`; an absent count is 0. `over_tier` is decided per message
    against `tier_threshold`, never from a summed group.
    """
    family = model_family(model)
    if family is None:
        return None
    p = PRICES[family]
    inp, out = p["input"], p["output"]
    cache_write = _n(tokens, "cache_write")
    long_writes = tokens.get("ttl_12h", 0)
    if type(long_writes) is not int or not 0 <= long_writes <= cache_write:
        return None
    if long_writes and ("cache_write_12h_mult" not in p or speed not in (None, "default", "standard")):
        return None
    # An unlisted claude mode stays unpriced; fast on a model with no fast rate costs the standard rate.
    if family.startswith("claude-") and speed not in (None, "standard", "default", "fast", "priority"):
        return None
    hour_writes = 0
    if "cache_write_1h_mult" in p:
        hour_writes = max(0, min(_n(tokens, "write_1h"), cache_write - long_writes))
    if over_tier and "tier_prompt_tokens" in p:
        inp, out = p["tier_input"], p["tier_output"]
    selected_speed = "fast" if speed == "priority" else speed
    if family.startswith("gpt-") and selected_speed not in {None, "standard", "default", "fast", "ultrafast", "flex", "batch"}:
        return None
    if selected_speed in {"fast", "ultrafast", "flex", "batch"}:
        if family.startswith("gpt-") and f"{selected_speed}_multiplier" not in p:
            return None
        mult = p.get(f"{selected_speed}_multiplier", 1.0)
        inp, out = inp * mult, out * mult
    return (
        _n(tokens, "input") * inp
        + _n(tokens, "output") * out
        + _n(tokens, "cache_read") * inp * p.get("cache_read_mult", CACHE_READ_MULT)
        + (cache_write - long_writes - hour_writes) * inp * p.get("cache_write_mult", CACHE_WRITE_MULT)
        + hour_writes * inp * p.get("cache_write_1h_mult", 0)
        + long_writes * inp * p.get("cache_write_12h_mult", 0)
    ) / 1_000_000


def estimate_usd(model: str, usage: Mapping, speed: str | None = None) -> float | None:
    """List-price USD for ONE message; None for an unknown model, never 0.

    Pricing is per message because the Haiku tier keys on a single request's
    prompt size; sum the results, never price an aggregate. A missing or malformed
    `cache_creation` split counts every cache write as 5-minute.
    """
    split = usage.get("cache_creation")
    tokens = {
        "input": _n(usage, "input_tokens"),
        "output": _n(usage, "output_tokens"),
        "cache_read": _n(usage, "cache_read_input_tokens"),
        "cache_write": _n(usage, "cache_creation_input_tokens"),
        "write_1h": _n(split, "ephemeral_1h_input_tokens") if isinstance(split, Mapping) else 0,
        "ttl_12h": usage.get("ttl_12h_tokens", 0),
    }
    prompt = tokens["input"] + tokens["cache_read"] + tokens["cache_write"]
    threshold = tier_threshold(model)
    return price_tokens(model, tokens, over_tier=threshold is not None and prompt > threshold, speed=speed)
