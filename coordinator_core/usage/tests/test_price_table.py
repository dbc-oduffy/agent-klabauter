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
    ) == pytest.approx(0.4)
    assert pt.estimate_usd(
        "claude-opus-5-5", {"cache_creation_input_tokens": 1_000_000}, None
    ) == pytest.approx(5.0)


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
    assert pt.estimate_usd("claude-sonnet-4-6", {"input_tokens": 5}, None) is None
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
        tier = m.get("long_prompt_tier")
        if "tier_prompt_tokens" in p:
            assert tier["prompt_tokens_over"] == p["tier_prompt_tokens"]
            assert tier["input"] == approx(p["tier_input"])
            assert tier["output"] == approx(p["tier_output"])
            assert tier["cache_read"] == approx(p["tier_input"] * p.get("cache_read_mult", pt.CACHE_READ_MULT))
            assert tier["cache_creation"] == approx(p["tier_input"] * pt.CACHE_WRITE_MULT)
        else:
            assert tier is None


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
