"""Pins the stage-family resolver: closed enum, absent means claude."""
from __future__ import annotations

import re

import pytest

from coordinator_core.codex_runner import grok
from coordinator_core.ops.dispatch_emit import stage_family as sf


def test_absent_is_claude():
    assert sf.resolve(None) == "claude"
    assert sf.resolve("") == "claude"


@pytest.mark.parametrize("fam", ["claude", "codex", "grok", "agy", "mistral", "muse"])
def test_known_families_resolve(fam):
    assert sf.resolve(fam) == fam


@pytest.mark.parametrize("bad", ["gpt", "Codex", " codex", 3])
def test_unknown_family_refused_naming_set(bad):
    with pytest.raises(ValueError, match=r"claude\|codex\|grok\|agy\|mistral\|muse"):
        sf.resolve(bad)


def test_runner_agent_only_for_non_claude():
    assert sf.runner_agent("claude") is None
    assert sf.runner_agent(None) is None
    for fam in ("codex", "grok", "agy", "mistral", "muse"):
        assert sf.runner_agent(fam) == "coordinator:family-stage-runner"
    with pytest.raises(ValueError):
        sf.runner_agent("gpt")


def test_brief_names_runner_fields():
    b = sf.runner_brief("codex", "size", "scratch/x/p.md", "scratch/x")
    assert "family: codex" in b and "stage: size" in b
    assert "prompt: scratch/x/p.md" in b and "scratch: scratch/x" in b
    assert "writes:" not in b


@pytest.mark.parametrize("stage", ["size", "review", "write"])
def test_every_runner_brief_tells_the_runner_to_report_vendor_model(stage):
    b = sf.runner_brief("grok", stage, "p.md", "scratch/x", ["a.py"])
    assert sf.VENDOR_MODEL_LINE in b and f"`{sf.VENDOR_MODEL_KEY}`" in b


def test_write_stage_lists_paths_and_requires_them():
    b = sf.runner_brief("agy", "write", "p.md", "scratch\\x", ["a.py", "b.py"])
    assert "scratch: scratch/x" in b and "  - a.py" in b and "  - b.py" in b
    with pytest.raises(ValueError, match="write paths"):
        sf.runner_brief("agy", "write", "p.md", "scratch/x", [])


def _res(family, verdict="OK", stage="research", **extra):
    return {
        "family": family, "stage": stage, "exit_code": 0 if verdict == "OK" else 1,
        "output_path": "scratch/x/out.md", "verdict": verdict, **extra,
    }


def test_scout_and_research_are_stages_and_roles():
    assert {"scout", "research"} <= set(sf.STAGES)
    assert sf.ROLES == ("scout", "research", "review")
    assert sf.FALLBACK == "claude" and sf.FALLBACK_VERDICTS == ("BLOCKED", "FAILED")
    assert "stage: scout" in sf.runner_brief("grok", "scout", "p.md", "scratch/x")


def test_record_keeps_failed_family_then_fallback():
    agy = _res("agy", "FAILED", blocked_reason="vendor 429")
    rec = sf.stage_record("research", agy, _res("claude"))
    assert rec["stage_role"] == "research"
    assert [a["family"] for a in rec["attempts"]] == ["agy", "claude"]
    assert rec["attempts"][0]["blocked_reason"] == "vendor 429"
    assert "fallback_for" not in rec["attempts"][0]
    assert rec["attempts"][1]["fallback_for"] == "agy"
    assert rec["reported_family"] == "claude"


def test_record_without_fallback_reports_family():
    rec = sf.stage_record("review", _res("codex", stage="review"))
    assert rec["attempts"] == [_res("codex", stage="review", vendor_model=None)]
    assert rec["reported_family"] == "codex"
    blocked = sf.stage_record("review", _res("codex", "BLOCKED", blocked_reason="auth"))
    assert blocked["reported_family"] == "codex"


def test_record_refusals():
    with pytest.raises(ValueError, match="blocked_reason"):
        sf.stage_record("research", _res("agy", "FAILED"))
    with pytest.raises(ValueError, match="fallback result given"):
        sf.stage_record("research", _res("agy", "OK"), _res("claude"))
    with pytest.raises(ValueError, match="fallback result given"):
        sf.stage_record("research", _res("agy", "WARN"), _res("claude"))
    bad = _res("agy", "FAILED", blocked_reason="x")
    del bad["exit_code"]
    with pytest.raises(ValueError, match="exit_code"):
        sf.stage_record("research", bad)
    fb = _res("claude")
    del fb["output_path"]
    with pytest.raises(ValueError, match="output_path"):
        sf.stage_record("research", _res("agy", "FAILED", blocked_reason="x"), fb)
    with pytest.raises(ValueError, match="stage role"):
        sf.stage_record("size", _res("agy"))


def test_family_attempt_carries_vendor_model_beside_exit_code_and_stage():
    rec = sf.stage_record("review", _res("grok", stage="review", vendor_model="grok-4"))
    attempt = rec["attempts"][0]
    assert (attempt["vendor_model"], attempt["exit_code"], attempt["stage"]) == ("grok-4", 0, "review")
    assert "vendor_model" not in sf._RESULT_KEYS


def test_fallback_keeps_its_own_model_distinct_from_the_vendor_model():
    fam = _res("grok", "FAILED", blocked_reason="429", vendor_model="grok-4")
    rec = sf.stage_record("research", fam, _res("claude", model="sonnet"))
    vendor, fallback = rec["attempts"]
    assert vendor["vendor_model"] == "grok-4" and "model" not in vendor
    assert fallback["model"] == "sonnet" and "vendor_model" not in fallback


@pytest.mark.parametrize("extra", [{}, {"vendor_model": None}, {"vendor_model": ""}, {"vendor_model": "  "}])
def test_unreported_vendor_model_is_an_explicit_null_never_the_fallback_model(extra):
    fam = _res("agy", "FAILED", blocked_reason="x", **extra)
    rec = sf.stage_record("research", fam, _res("claude", model="sonnet"))
    assert "vendor_model" in rec["attempts"][0] and rec["attempts"][0]["vendor_model"] is None


def test_non_string_vendor_model_is_refused():
    with pytest.raises(ValueError, match="vendor_model"):
        sf.stage_record("research", _res("agy", vendor_model=7))


_BOX = {
    "USERPROFILE": r"C:\Users\box",
    "HOME": r"C:\Users\box",
    "APPDATA": r"C:\Users\box\AppData\Roaming",
    "LOCALAPPDATA": r"C:\Users\box\AppData\Local",
    "GROK_HOME": r"C:\Users\box\.grok",
    "XAI_API_KEY": "secret",
    "OPENAI_API_KEY": "secret",
}


def test_grok_spawn_env_keeps_every_sign_in_locator_the_brief_names(monkeypatch):
    """Binds the brief to the spawn: each env name SIGN_IN_LINE promises is one _build_env forwards."""
    named = re.findall(r"\b[A-Z][A-Z_]{2,}\b", sf.SIGN_IN_LINE.split(";", 1)[0])
    assert named, sf.SIGN_IN_LINE
    box = {**_BOX, **{k: f"v-{k}" for k in named if k not in _BOX}}
    monkeypatch.setenv("GROK_HOME", box["GROK_HOME"])  # caller-forwarded: a child takes the caller's value, never the base's
    env = grok._build_env(box, windows=True)
    assert {k: env.get(k) for k in named} == {k: box[k] for k in named}


def test_grok_spawn_env_drops_api_keys():
    env = grok._build_env(_BOX, windows=True)
    assert "XAI_API_KEY" not in env and "OPENAI_API_KEY" not in env


def test_grok_spawn_env_without_profile_has_none():
    assert "USERPROFILE" not in grok._build_env({"PATH": r"C:\bin"}, windows=True)


def test_brief_refuses_bad_stage_family_and_scratch():
    with pytest.raises(ValueError, match="size|plan|review|write|other"):
        sf.runner_brief("codex", "build", "p.md", "scratch/x")
    with pytest.raises(ValueError, match="claude"):
        sf.runner_brief("gpt", "size", "p.md", "scratch/x")
    with pytest.raises(ValueError, match="scratch/"):
        sf.runner_brief("codex", "size", "p.md", "/tmp/x")
