"""research.shape: the value_class x appetite table, the scouts floor, preflight and ordering."""

from __future__ import annotations

import pytest

from coordinator_core.ops.research_shape import _research_shape, shape

TABLE = {
    ("scouts", "small"): "scouts",
    ("scouts", "medium"): "scouts",
    ("scouts", "large"): "corpus",
    ("corpus", "small"): "scouts",
    ("corpus", "medium"): "corpus",
    ("corpus", "large"): "corpus",
    ("unblock", "small"): "corpus",
    ("unblock", "medium"): "unblock",
    ("unblock", "large"): "unblock",
}


@pytest.mark.parametrize(("vc", "ap"), list(TABLE))
def test_tier_for_every_pair(vc, ap):
    assert shape({"value_class": vc, "appetite": ap})["tier"] == TABLE[(vc, ap)]


def test_absent_appetite_reads_medium():
    assert shape({"value_class": "corpus"})["tier"] == "corpus"


@pytest.mark.parametrize("src", ["repo", "structured", "notebooklm"])
def test_floor_fires_at_scouts(src):
    r = shape({"value_class": "scouts", "appetite": "small", "sources": [src]})
    assert r["tier"] == "corpus"
    assert "floor" in r["reason"]


def test_floor_never_fires_for_web():
    r = shape({"value_class": "scouts", "appetite": "small", "sources": ["web"]})
    assert r["tier"] == "scouts" and r["pipelines"] == ["scouts"]
    assert "floor" not in r["reason"]


@pytest.mark.parametrize("vc", ["scouts", "corpus", "unblock"])
@pytest.mark.parametrize("ap", ["small", "medium", "large"])
def test_preflight_first_iff_notebooklm(vc, ap):
    with_nlm = shape({"value_class": vc, "appetite": ap, "sources": ["web", "notebooklm"]})
    assert with_nlm["pipelines"][0] == "nlm-preflight"
    without = shape({"value_class": vc, "appetite": ap, "sources": ["web", "repo"]})
    assert "nlm-preflight" not in without["pipelines"]


def test_corpus_keeps_sources_order_and_defaults_to_web():
    r = shape({"value_class": "corpus", "sources": ["structured", "repo", "web"]})
    assert r["pipelines"] == ["structured", "repo", "web"]
    assert shape({"value_class": "corpus"})["pipelines"] == ["web"]


def test_unblock_class_runs_the_unblock_pipeline():
    assert shape({"value_class": "unblock", "appetite": "medium"})["pipelines"] == ["unblock"]


def test_corpus_large_stays_corpus_with_source_pipelines_never_unblock():
    r = shape({"value_class": "corpus", "appetite": "large", "sources": ["notebooklm", "web", "structured"]})
    assert r["tier"] == "corpus"
    assert r["pipelines"] == ["nlm-preflight", "notebooklm", "web", "structured"]
    assert "unblock" not in r["pipelines"]


def test_unblock_class_alone_reaches_unblock_at_large():
    assert shape({"value_class": "unblock", "appetite": "large"})["pipelines"] == ["unblock"]


def test_unknown_value_class_refused():
    with pytest.raises(ValueError):
        shape({"value_class": "bogus"})
    with pytest.raises(ValueError):
        shape({})


def test_deepest_flags_the_repo_pipeline_only():
    assert shape({"value_class": "corpus", "sources": ["web", "repo"], "depth": "deepest"})["flags"] == {
        "repo": {"sonnet_scouts": "true", "deepest": "true"}
    }
    assert shape({"value_class": "corpus", "sources": ["web"], "depth": "deepest"})["flags"] == {}


def test_deeper_runs_sonnet_scouts_and_standard_keeps_haiku():
    assert shape({"value_class": "corpus", "sources": ["repo"], "depth": "deeper"})["flags"] == {
        "repo": {"sonnet_scouts": "true"}
    }
    assert shape({"value_class": "corpus", "sources": ["repo"]})["flags"] == {}


def test_unblock_reason_names_the_unblock_diagnostic():
    reason = shape({"value_class": "unblock"})["reason"]
    assert "unblock-us diagnostic" in reason and "--research-class corpus" in reason


def _seed(kind, url="https://x.test/a"):
    return {"kind": kind, "url": url}


def test_seeds_alone_replace_the_default_source():
    r = shape({"value_class": "corpus", "seeds": [_seed("repo"), _seed("video"), _seed("doc")]})
    assert r["pipelines"] == ["nlm-preflight", "repo", "notebooklm", "web"]


def test_seeded_source_follows_declared_sources():
    r = shape({"value_class": "corpus", "sources": ["web"], "seeds": [_seed("video")]})
    assert r["pipelines"] == ["nlm-preflight", "web", "notebooklm"]


def test_any_seed_floors_scouts_to_corpus():
    r = shape({"value_class": "scouts", "appetite": "small", "seeds": [_seed("doc")]})
    assert r["tier"] == "corpus" and r["pipelines"] == ["web"]
    assert "floor raised scouts to corpus (seeds)" in r["reason"]


def test_unblock_runs_a_seeded_repo_before_the_team():
    r = shape({"value_class": "unblock", "sources": ["web"], "seeds": [_seed("repo")]})
    assert r["pipelines"] == ["repo", "unblock"]
    assert r["pipelines"].index("repo") < r["pipelines"].index("unblock")


def test_primary_repo_orders_repo_first_and_preflight_before_notebooklm():
    r = shape({"value_class": "corpus", "sources": ["web", "notebooklm", "repo"], "primary": "repo"})
    assert r["pipelines"] == ["repo", "web", "nlm-preflight", "notebooklm"]
    assert r["primary"] == "repo"


def test_primary_repo_stays_its_own_pipeline_at_unblock():
    r = shape({"value_class": "unblock", "sources": ["web", "repo"], "primary": "repo"})
    assert r["pipelines"] == ["repo", "unblock"] or r["pipelines"][0] == "repo"
    assert r["pipelines"][-1] == "unblock"


def test_primary_absent_is_unchanged():
    block = {"value_class": "corpus", "sources": ["web", "notebooklm", "repo"]}
    r = shape(block)
    assert "primary" not in r
    assert r["pipelines"] == ["nlm-preflight", "web", "notebooklm", "repo"]


def test_primary_repo_without_repo_source_refused():
    with pytest.raises(ValueError):
        shape({"value_class": "corpus", "sources": ["web"], "primary": "repo"})


def test_unknown_primary_refused():
    with pytest.raises(ValueError):
        shape({"value_class": "corpus", "sources": ["web", "repo"], "primary": "web"})


def test_unknown_seed_kind_raises():
    with pytest.raises(ValueError):
        shape({"value_class": "corpus", "seeds": [_seed("podcast")]})


def test_depth_deep_corpus_runs_the_corpus_pipelines():
    r = _research_shape({"research": {"value_class": "corpus", "depth": "deep"}})
    assert r["tier"] == "corpus" and r["pipelines"] == ["web"]
    assert "unblock" not in r["pipelines"] and "unblock-us" not in r["reason"]


def test_depth_deep_runs_sonnet_scouts_on_the_repo_pipeline_only():
    assert shape({"value_class": "corpus", "sources": ["web", "repo"], "depth": "deep"})["flags"] == {
        "repo": {"sonnet_scouts": "true"}
    }
    assert shape({"value_class": "corpus", "sources": ["web"], "depth": "deep"})["flags"] == {}


@pytest.mark.parametrize("ap", ["small", "medium", "large"])
def test_spike_is_tier_spike_with_the_spike_pipeline(ap):
    out = shape({"value_class": "spike", "appetite": ap})
    assert out["tier"] == "spike"
    assert out["pipelines"] == ["spike"]
    assert out["flags"] == {}


def test_spike_ignores_sources_and_seeds():
    out = shape({"value_class": "spike", "sources": ["repo", "notebooklm"], "seeds": [{"kind": "video", "url": "u"}]})
    assert out["tier"] == "spike" and out["pipelines"] == ["spike"]


@pytest.mark.parametrize("depth", ["standard", "deep", "deepest"])
def test_spike_ignores_depth(depth):
    out = shape({"value_class": "spike", "depth": depth, "sources": ["repo"]})
    assert out["tier"] == "spike" and out["pipelines"] == ["spike"]
    assert out["flags"] == {}


def test_spike_still_refuses_a_bad_appetite():
    with pytest.raises(ValueError):
        shape({"value_class": "spike", "appetite": "huge"})


def test_value_class_deep_is_refused():
    with pytest.raises(ValueError):
        shape({"value_class": "deep"})
