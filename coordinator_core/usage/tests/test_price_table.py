"""Pins every R1 price number in coordinator_core/usage/price_table.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_PATH = Path(__file__).resolve().parents[1] / "price_table.py"


@pytest.fixture(scope="module")
def pt():
    spec = importlib.util.spec_from_file_location("price_table_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stdlib_only_imports():
    src = _PATH.read_text(encoding="utf-8")
    assert "coordinator_core" not in src.replace("coordinator_core/usage", "")
    assert "subprocess" not in src
    assert "open(" not in src


def test_token_fields(pt):
    assert pt.TOKEN_FIELDS == (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )


def test_opus_list_price(pt):
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert pt.estimate_usd("claude-opus-5-5", u, None) == pytest.approx(24.0)


def test_opus_fast_doubles(pt):
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert pt.estimate_usd("claude-opus-5-5", u, "fast") == pytest.approx(48.0)
    assert pt.estimate_usd("claude-opus-5-5", u, "standard") == pytest.approx(24.0)


def test_cache_multipliers(pt):
    assert pt.estimate_usd(
        "claude-opus-5-5", {"cache_read_input_tokens": 1_000_000}, None
    ) == pytest.approx(0.2)
    assert pt.estimate_usd(
        "claude-opus-5-5", {"cache_creation_input_tokens": 1_000_000}, None
    ) == pytest.approx(5.0)


# model, input, output, cache read, 5m write, 1h write, fast multiplier (None: no fast rate listed, standard rate)
_CLAUDE_COMPONENT_RATES = [
    ("claude-opus-5-6", 4, 20, 0.2, 5, 8, 2),
    ("claude-opus-5-5", 4, 20, 0.2, 5, 8, 2),
    ("claude-sonnet-5-6", 2, 10, 0.1, 2.5, 4, None),
    ("claude-sonnet-5-5", 2, 10, 0.1, 2.5, 4, None),
    ("claude-fable-5-2", 8, 40, 0.2, 10, 16, 2),
    ("claude-fable-5-1", 10, 50, 0.25, 12.5, 20, None),
    ("claude-fable-5", 10, 50, 1.0, 12.5, 20, None),
    ("claude-haiku-5-5", 0.1, 0.5, 0.01, 0.125, 0.2, None),
]


@pytest.mark.parametrize("model,inp,out,read,w5,w1h,fast", _CLAUDE_COMPONENT_RATES)
def test_claude_rates_by_component(pt, model, inp, out, read, w5, w1h, fast):
    n = 10_000  # below the Haiku tier threshold

    def cost(usage, speed=None):
        return pt.estimate_usd(model, usage, speed)

    hour = {"cache_creation_input_tokens": n, "cache_creation": {"ephemeral_1h_input_tokens": n}}
    mixed = {"cache_creation_input_tokens": n, "cache_creation": {"ephemeral_1h_input_tokens": 4_000}}
    assert cost({"input_tokens": n}) == pytest.approx(n * inp / 1e6)
    assert cost({"output_tokens": n}) == pytest.approx(n * out / 1e6)
    assert cost({"cache_read_input_tokens": n}) == pytest.approx(n * read / 1e6)
    assert cost({"cache_creation_input_tokens": n}) == pytest.approx(n * w5 / 1e6)
    assert cost(hour) == pytest.approx(n * w1h / 1e6)
    assert cost(mixed) == pytest.approx((6_000 * w5 + 4_000 * w1h) / 1e6)
    for speed in ("standard", "default"):
        assert cost({"input_tokens": n}, speed) == pytest.approx(n * inp / 1e6)
    for speed in ("fast", "priority"):
        if fast is None:
            assert cost({"input_tokens": n}, speed) == pytest.approx(n * inp / 1e6)
        else:
            assert cost({"input_tokens": n, "output_tokens": n}, speed) == pytest.approx(n * (inp + out) * fast / 1e6)
    for speed in ("batch", "flex", "ultrafast", "unknown"):
        assert cost({"input_tokens": n}, speed) is None
    assert pt.RATE_PROVENANCE[model]["verified_at"] == "2026-12-22"


def test_haiku_tier_prices_1h_writes(pt):
    u = {"cache_creation_input_tokens": 200_000, "cache_creation": {"ephemeral_1h_input_tokens": 200_000}}
    assert pt.estimate_usd("claude-haiku-5-5", u) == pytest.approx(200_000 * 1.0 / 1e6)


def test_non_claude_models_ignore_the_1h_detail(pt):
    u = {"cache_creation_input_tokens": 1_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    assert pt.estimate_usd("gemini-3.8-flash", u) == pytest.approx(0.75)


def test_claude_suffixes_resolve_and_other_versions_stay_unpriced(pt):
    for key, *_ in _CLAUDE_COMPONENT_RATES:
        for suffix in ("", "-20261201", "[1m]", "-20261201[1m]"):
            assert pt.model_family(key + suffix) == key
    for other in ("claude-fable-5-3", "claude-opus-5-7", "claude-opus-5-5-mini", "claude-opus-5-55",
                  "claude-opus-5-5[1m]-20261201", "claude-sonnet-5-6-fast"):
        assert pt.model_family(other) is None
        assert pt.estimate_usd(other, {"input_tokens": 5}) is None


def test_haiku_base_and_tier(pt):
    base = {"input_tokens": 100_000, "output_tokens": 1_000_000}
    assert pt.estimate_usd("claude-haiku-5-5", base, None) == pytest.approx(0.01 + 0.5)
    over = {"input_tokens": 100_001, "output_tokens": 1_000_000}
    assert pt.estimate_usd("claude-haiku-5-5", over, None) == pytest.approx(
        100_001 * 0.5 / 1e6 + 2.5
    )


def test_haiku_tier_counts_cache_in_prompt(pt):
    u = {"input_tokens": 10, "cache_read_input_tokens": 100_000}
    assert pt.estimate_usd("claude-haiku-5-5", u, None) == pytest.approx(
        (10 * 0.5 + 100_000 * 0.5 * 0.1) / 1e6
    )


def test_dated_suffix_normalised(pt):
    assert pt.model_family("claude-opus-5-5-20260801") == "claude-opus-5-5"
    assert pt.model_family("claude-haiku-5-5") == "claude-haiku-5-5"


def test_unknown_model_is_none_not_zero(pt):
    for unknown in ("claude-mystery-9", "claude-opus-5-7", "claude-opus-5-5-fast", "claude-opus-5[2m]"):
        assert pt.model_family(unknown) is None
        assert pt.estimate_usd(unknown, {"input_tokens": 5}, None) is None
        assert pt.tier_threshold(unknown) is None
    assert pt.estimate_usd("", {"input_tokens": 5}, None) is None
    assert pt.model_family(None) is None


def test_opus_costs_more_than_three_haiku(pt):
    opus = pt.estimate_usd(
        "claude-opus-5-5", {"input_tokens": 4_000, "output_tokens": 600, "cache_read_input_tokens": 40_000}, None
    )
    haiku = 3 * pt.estimate_usd(
        "claude-haiku-5-5", {"input_tokens": 20_000, "output_tokens": 2_000, "cache_read_input_tokens": 40_000}, None
    )
    assert opus > haiku


def _json_table():
    return json.loads((_PATH.with_name("price_table.json")).read_text(encoding="utf-8"))


def test_json_matches_python_table(pt):
    data = _json_table()
    assert isinstance(data["schema_version"], int)
    assert data["cache_read_mult"] == pt.CACHE_READ_MULT
    assert data["cache_write_mult"] == pt.CACHE_WRITE_MULT
    assert set(data["models"]) == set(pt.PRICES)
    approx = pytest.approx
    for key, p in pt.PRICES.items():
        m = data["models"][key]
        assert m["input"] == approx(p["input"])
        assert m["output"] == approx(p["output"])
        assert m["cache_read"] == approx(p["input"] * p.get("cache_read_mult", pt.CACHE_READ_MULT))
        assert m["cache_creation"] == approx(p["input"] * p.get("cache_write_mult", pt.CACHE_WRITE_MULT))
        assert m.get("fast_multiplier") == p.get("fast_multiplier")
        if key.startswith("claude-"):
            assert m["cache_creation_1h"] == approx(p["input"] * p["cache_write_1h_mult"])
            assert m["provenance"] == pt.RATE_PROVENANCE[key]
            if "tier_prompt_tokens" in p:
                assert m["long_prompt_tier"]["cache_creation_1h"] == approx(p["tier_input"] * p["cache_write_1h_mult"])
        else:
            assert "cache_creation_1h" not in m
        tier = m.get("long_prompt_tier")
        if "tier_prompt_tokens" in p:
            assert tier["prompt_tokens_over"] == p["tier_prompt_tokens"]
            assert tier["input"] == approx(p["tier_input"])
            assert tier["output"] == approx(p["tier_output"])
            assert tier["cache_read"] == approx(p["tier_input"] * p.get("cache_read_mult", pt.CACHE_READ_MULT))
            assert tier["cache_creation"] == approx(p["tier_input"] * pt.CACHE_WRITE_MULT)
        else:
            assert tier is None
        if "cache_write_1h_mult" in p:
            assert m["cache_creation_1h"] == approx(p["input"] * p["cache_write_1h_mult"])
            if tier is not None:
                assert tier["cache_creation_1h"] == approx(p["tier_input"] * p["cache_write_1h_mult"])
            assert m["provenance"] == pt.RATE_PROVENANCE[key]
        else:
            assert "cache_creation_1h" not in m


# model id, input, output, cache read, 5-minute write, 1-hour write, fast multiplier (USD per 1M)
_CLAUDE_RATES = [
    ("claude-opus-5-6", 4, 20, 0.2, 5, 8, 2),
    ("claude-opus-5-5", 4, 20, 0.2, 5, 8, 2),
    ("claude-opus-5", 5, 25, 0.5, 6.25, 10, 2),
    ("claude-opus-4-8", 5, 25, 0.5, 6.25, 10, 1),
    ("claude-opus-4-7", 5, 25, 0.5, 6.25, 10, 1),
    ("claude-opus-4-6", 5, 25, 0.5, 6.25, 10, 1),
    ("claude-opus-4-5", 5, 25, 0.5, 6.25, 10, 1),
    ("claude-sonnet-5-6", 2, 10, 0.1, 2.5, 4, 1),
    ("claude-sonnet-5-5", 2, 10, 0.1, 2.5, 4, 1),
    ("claude-sonnet-5", 2, 10, 0.2, 2.5, 4, 1),
    ("claude-sonnet-4-6", 3, 15, 0.3, 3.75, 6, 1),
    ("claude-haiku-4-5", 1, 5, 0.1, 1.25, 2, 1),
    ("claude-fable-5-2", 8, 40, 0.2, 10, 16, 2),
    ("claude-mythos-5-2", 8, 40, 0.2, 10, 16, 2),
    ("claude-fable-5-1", 10, 50, 0.25, 12.5, 20, 1),
    ("claude-mythos-5-1", 10, 50, 0.25, 12.5, 20, 1),
    ("claude-fable-5", 10, 50, 1.0, 12.5, 20, 1),
    ("claude-mythos-5", 10, 50, 1.0, 12.5, 20, 1),
]
# The tiered row: prompt size, then the same five rates.
_HAIKU_55_RATES = [(100_000, 0.10, 0.50, 0.01, 0.125, 0.2), (100_001, 0.50, 2.50, 0.05, 0.625, 1.0)]


def _write(total, hour):
    return {"cache_creation_input_tokens": total, "cache_creation": {"ephemeral_1h_input_tokens": hour}}


@pytest.mark.parametrize("model,inp,out,read,w5m,w1h,fast", _CLAUDE_RATES)
def test_claude_row_prices_every_component(pt, model, inp, out, read, w5m, w1h, fast):
    million = 1_000_000
    for usage, rate in (
        ({"input_tokens": million}, inp),
        ({"output_tokens": million}, out),
        ({"cache_read_input_tokens": million}, read),
        ({"cache_creation_input_tokens": million}, w5m),
        (_write(million, million), w1h),
    ):
        assert pt.estimate_usd(model, usage) == pytest.approx(rate)
        assert pt.estimate_usd(model, usage, "fast") == pytest.approx(rate * fast)
    for suffix in ("", "[1m]", "-20260101", "-20260101[1m]"):
        assert pt.model_family(model + suffix) == model
    assert pt.tier_threshold(model) is None


@pytest.mark.parametrize("prompt,inp,out,read,w5m,w1h", _HAIKU_55_RATES)
def test_haiku_55_row_prices_every_component_on_both_sides_of_the_tier(pt, prompt, inp, out, read, w5m, w1h):
    assert pt.tier_threshold("claude-haiku-5-5") == 100_000
    usage = dict(_write(3000, 2000), input_tokens=prompt - 4000, cache_read_input_tokens=1000, output_tokens=500)
    assert pt.estimate_usd("claude-haiku-5-5", usage) == pytest.approx(
        ((prompt - 4000) * inp + 500 * out + 1000 * read + 1000 * w5m + 2000 * w1h) / 1e6)


def test_every_claude_row_is_covered(pt):
    covered = {row[0] for row in _CLAUDE_RATES} | {"claude-haiku-5-5"}
    assert covered == {key for key in pt.PRICES if key.startswith("claude-")}


@pytest.mark.parametrize("split", [None, "x", {}, {"ephemeral_1h_input_tokens": "9"},
                                   {"ephemeral_1h_input_tokens": True}, {"ephemeral_1h_input_tokens": -5}])
def test_missing_or_malformed_write_split_is_all_five_minute(pt, split):
    usage = {"cache_creation_input_tokens": 1_000_000, "cache_creation": split}
    assert pt.estimate_usd("claude-opus-5-6", usage) == pytest.approx(5.0)


def test_write_split_above_the_total_is_clamped(pt):
    assert pt.estimate_usd("claude-opus-5-6", _write(1_000_000, 3_000_000)) == pytest.approx(8.0)


def test_price_tokens_prices_a_group_with_the_given_tier_flag(pt):
    tokens = {"input": 1_000_000, "cache_write": 1_000_000, "write_1h": 500_000}
    assert pt.price_tokens("claude-haiku-5-5", tokens, over_tier=False, speed=None) == pytest.approx(
        0.1 + 0.0625 + 0.1)
    assert pt.price_tokens("claude-haiku-5-5", tokens, over_tier=True, speed=None) == pytest.approx(
        0.5 + 0.3125 + 0.5)
    assert pt.price_tokens("claude-opus-5-7", tokens, over_tier=False, speed=None) is None


def test_gemini_flash_prices_at_list_and_has_provenance(pt):
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert pt.estimate_usd("Gemini 3.8 Flash (Medium)", u) == pytest.approx(4.5)
    assert pt.estimate_usd("gemini-3.8-flash", {"cache_read_input_tokens": 1_000_000}) == pytest.approx(0.075)
    assert pt.estimate_usd("gemini-3.8-flash", {"cache_creation_input_tokens": 1_000_000}) == pytest.approx(0.75)
    prov = pt.RATE_PROVENANCE["gemini-3.8-flash"]
    assert prov["source"].startswith("https://ai.google.dev/gemini-api/docs/pricing")
    assert prov["verified_at"]


def test_gemini_family_resolves_effort_and_display_forms_but_not_other_models(pt):
    for ok in ("Gemini 3.8 Flash (Medium)", "gemini-3.8-flash-high", "gemini-3.8-flash", "gemini-3.8-flash-2026-11-01"):
        assert pt.model_family(ok) == "gemini-3.8-flash"
    for other in ("Gemini 3.8 Flash TTS", "gemini-3.8-flash-lite", "Gemini 3.1 Pro", "gemini-4-argon-high"):
        assert pt.model_family(other) is None
        assert pt.estimate_usd(other, {"input_tokens": 5}) is None


def test_gpt_62_sol_prices_cached_input_at_list_and_has_provenance(pt):
    assert pt.model_family("gpt-6.2-sol") == "gpt-6.2-sol"
    assert pt.model_family("gpt-6.2-sol-2026-11-01") == "gpt-6.2-sol"
    assert pt.model_family("gpt-6.2-sol-mini") is None
    u = {"input_tokens": 100_000, "cache_read_input_tokens": 100_000, "output_tokens": 100_000}
    assert pt.estimate_usd("gpt-6.2-sol", u) == pytest.approx(0.2 + 0.01 + 1.0)
    assert pt.estimate_usd("gpt-6.2-sol", {"input_tokens": 300_000}) == pytest.approx(1.2)
    assert pt.estimate_usd("gpt-6.2-sol", {"input_tokens": 200_000}, speed="fast") == pytest.approx(0.8)
    prov = pt.RATE_PROVENANCE["gpt-6.2-sol"]
    assert prov["source"] == "https://developers.openai.com/api/docs/pricing"
    assert prov["verified_at"] == "2026-11-19"
    assert _json_table()["models"]["gpt-6.2-sol"]["provenance"]["verified_at"] == prov["verified_at"]


def test_sonnet_prices_at_list(pt):
    assert pt.estimate_usd("claude-sonnet-5-5", {"input_tokens": 1_000_000, "output_tokens": 1_000_000}) == 12.0


@pytest.mark.parametrize('tier,mult', [(None, 1), ('fast', 2), ('ultrafast', 3)])
@pytest.mark.parametrize('prompt', [272000, 272001])
def test_astra_current_rates_and_complete_request_threshold(pt, tier, mult, prompt):
    usage = {'input_tokens': prompt - 100000, 'cache_read_input_tokens': 100000,
             'output_tokens': 1000}
    inp, out, cache = (8, 40, .4) if prompt == 272000 else (16, 60, .8)
    assert pt.estimate_usd('gpt-6.2-astra', usage, tier) == pytest.approx(
        ((prompt - 100000) * inp + 100000 * cache + 1000 * out) * mult / 1e6)
    assert pt.estimate_usd('gpt-6.2-astra', usage, 'unknown') is None
    assert pt.estimate_usd('gpt-6.2-astra-mini', usage) is None
    assert _json_table()['models']['gpt-6.2-astra']['ultrafast_multiplier'] == 3


@pytest.mark.parametrize('prompt,inp,out,cache,w30,w12', [
    (272000, 8, 40, .4, 10, 20), (272001, 16, 60, .8, 20, 40)])
@pytest.mark.parametrize('model', ['gpt-6.3-astra', 'gpt-6.3-astra-2026-12-19'])
def test_gpt_63_astra_rates_by_component(pt, model, prompt, inp, out, cache, w30, w12):
    assert pt.model_family(model) == 'gpt-6.3-astra'
    base = prompt - 3000
    usage = {'input_tokens': base, 'cache_read_input_tokens': 1000, 'cache_creation_input_tokens': 2000,
             'output_tokens': 500}
    short = (base * inp + 1000 * cache + 2000 * w30 + 500 * out) / 1e6
    assert pt.estimate_usd(model, usage) == pytest.approx(short)
    assert pt.estimate_usd(model, usage, 'fast') == pytest.approx(short * 2)
    assert pt.estimate_usd(model, usage, 'priority') == pytest.approx(short * 2)
    assert pt.estimate_usd(model, usage, 'batch') == pytest.approx(short * .5)
    long_cache = dict(usage, ttl_12h_tokens=2000)
    assert pt.estimate_usd(model, long_cache) == pytest.approx(
        (base * inp + 1000 * cache + 2000 * w12 + 500 * out) / 1e6)
    assert pt.estimate_usd(model, long_cache, 'fast') is None
    mixed = dict(usage, ttl_12h_tokens=500)
    assert pt.estimate_usd(model, mixed) == pytest.approx(
        (base * inp + 1000 * cache + 1500 * w30 + 500 * w12 + 500 * out) / 1e6)


def test_gpt_63_astra_unlisted_modes_and_models_stay_unpriced(pt):
    usage = {'input_tokens': 1000, 'output_tokens': 1000}
    for speed in ('ultrafast', 'flex', 'unknown'):
        assert pt.estimate_usd('gpt-6.3-astra', usage, speed) is None
    assert pt.model_family('gpt-6.3-astra-healthcare') is None
    assert pt.estimate_usd('gpt-6.3-astra-healthcare', usage) is None
    assert pt.estimate_usd('gpt-6.3-astra-mini', usage) is None


def test_gpt_63_astra_provenance_and_json_twin(pt):
    prov = pt.RATE_PROVENANCE['gpt-6.3-astra']
    assert prov['source'] == 'https://developers.openai.com/api/docs/pricing'
    assert prov['verified_at'] == '2026-12-19'
    m = _json_table()['models']['gpt-6.3-astra']
    assert m['provenance'] == prov
    assert m['batch_multiplier'] == 0.5 and 'ultrafast_multiplier' not in m and 'flex_multiplier' not in m
    assert m['cache_creation_12h_standard'] == 20.0
    assert m['long_prompt_tier']['cache_creation_12h_standard'] == 40.0


@pytest.mark.parametrize("name", ["gemini-helium", "gemini-helium-high", "Gemini Helium (Medium)"])
def test_gemini_helium_rates(pt, name):
    million = 1_000_000
    assert pt.model_family(name) == "gemini-helium"
    for field, rate in (
        ("input_tokens", 1.5), ("output_tokens", 7.5),
        ("cache_read_input_tokens", 0.075), ("cache_creation_input_tokens", 1.5),
    ):
        assert pt.estimate_usd(name, {field: million}) == pytest.approx(rate)


def test_gemini_helium_provenance_and_json_twin(pt):
    prov = pt.RATE_PROVENANCE["gemini-helium"]
    assert prov["source"] == "https://ai.google.dev/gemini-api/docs/pricing#gemini-helium"
    assert prov["verified_at"] == "2026-12-23"
    m = _json_table()["models"]["gemini-helium"]
    assert m["provenance"] == prov
    assert (m["input"], m["output"], m["cache_read"], m["cache_creation"]) == (1.5, 7.5, 0.075, 1.5)


@pytest.mark.parametrize("name", ["carbon", "neon", "hydrogen"])
def test_gemini_names_with_and_without_the_4_share_a_family(pt, name):
    family = f"gemini-4-{name}"
    display = name.title()
    for raw in (
        family, f"{family}-high", f"Gemini 4 {display} (Medium)",
        f"gemini-{name}", f"gemini-{name}-xhigh", f"Gemini {display} (Medium)", f"Gemini {display}",
    ):
        assert pt.model_family(raw) == family, raw
    for other in (f"gemini-{name}-lite", f"Gemini {display} TTS", f"gemini-{name}x"):
        assert pt.model_family(other) is None, other


def test_gemini_4_family_prices_efforts_and_provenance(pt):
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert pt.estimate_usd("gemini-4-carbon", u) == pytest.approx(24.0)
    assert pt.estimate_usd("gemini-4-carbon", {"cache_read_input_tokens": 1_000_000}) == pytest.approx(0.2)
    assert pt.estimate_usd("gemini-4-neon", u) == pytest.approx(18.0)
    assert pt.estimate_usd("gemini-4-neon", {"cache_read_input_tokens": 1_000_000}) == pytest.approx(0.15)
    assert pt.estimate_usd("gemini-4-hydrogen", u) == pytest.approx(9.0)
    assert pt.estimate_usd("gemini-4-hydrogen", {"cache_read_input_tokens": 1_000_000}) == pytest.approx(0.15)
    for raw, fam in (
        ("Gemini 4 Carbon (High)", "gemini-4-carbon"),
        ("gemini-4-neon-xhigh", "gemini-4-neon"),
        ("gemini-4-hydrogen-max", "gemini-4-hydrogen"),
    ):
        assert pt.model_family(raw) == fam
    for key in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"):
        assert pt.RATE_PROVENANCE[key]["verified_at"] == "2026-11-23"
