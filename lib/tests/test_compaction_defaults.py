import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import compaction_defaults as cd  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv(cd.WINDOW_ENV, raising=False)
    monkeypatch.delenv(cd.PCT_ENV, raising=False)


def _write_settings(tmp_path, data):
    (tmp_path / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def test_default_window_constant():
    assert cd.DEFAULT_AUTOCOMPACT_WINDOW == 400000
    assert cd.WINDOW_KEY == "autoCompactWindow"


def test_settings_reads_dict_and_degrades(tmp_path):
    assert cd._settings() == {}
    _write_settings(tmp_path, {"a": 1})
    assert cd._settings() == {"a": 1}
    (tmp_path / "settings.json").write_text("[1]", encoding="utf-8")
    assert cd._settings() == {}


def test_configured_window_precedence(tmp_path, monkeypatch):
    assert cd.configured_window() is None
    _write_settings(tmp_path, {cd.WINDOW_KEY: 300000, "env": {cd.WINDOW_ENV: "250000"}})
    assert cd.configured_window() == 250000.0
    monkeypatch.setenv(cd.WINDOW_ENV, "200000")
    assert cd.configured_window() == 200000.0
    monkeypatch.delenv(cd.WINDOW_ENV)
    _write_settings(tmp_path, {cd.WINDOW_KEY: 300000})
    assert cd.configured_window() == 300000.0


def test_threshold_uses_top_level_window_clamped_to_model():
    tokens, why = cd.threshold_tokens(1_000_000, {cd.WINDOW_KEY: 400000})
    assert tokens == 400000 - cd.BUFFER_TOKENS
    assert "window 400000" in why
    tokens, _ = cd.threshold_tokens(200000, {cd.WINDOW_KEY: 400000})
    assert tokens == 200000 - cd.BUFFER_TOKENS


def test_threshold_pct_override_lowers_budget():
    tokens, why = cd.threshold_tokens(1_000_000, {cd.WINDOW_KEY: 400000, "env": {cd.PCT_ENV: "40"}})
    assert tokens == 160000
    assert cd.PCT_ENV in why


MODEL = "claude-opus-5-5"


def test_model_numeric_window_overrides_top_level():
    settings = {cd.WINDOW_KEY: 400000, cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: 600000}}}
    tokens, why = cd.threshold_tokens(1_000_000, settings, model=MODEL)
    assert tokens == 600000 - cd.BUFFER_TOKENS
    assert f"modelSettings.{MODEL}.{cd.WINDOW_KEY}" in why
    tokens, why = cd.threshold_tokens(1_000_000, settings, model="claude-other-1")
    assert tokens == 400000 - cd.BUFFER_TOKENS
    assert "modelSettings" not in why


def test_model_auto_is_model_window():
    settings = {cd.WINDOW_KEY: 400000, cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: "auto"}}}
    tokens, why = cd.threshold_tokens(1_000_000, settings, model=MODEL)
    assert tokens == 1_000_000 - cd.BUFFER_TOKENS
    assert "auto" in why
    tokens, _ = cd.threshold_tokens(200000, settings, model=MODEL)
    assert tokens == 200000 - cd.BUFFER_TOKENS


@pytest.mark.parametrize("spelled", [MODEL, MODEL + "-20261101", MODEL + "[1m]", MODEL + "-20261101[1m]", "Claude-Opus-5-5"])
def test_model_spellings_match_canonical_key(spelled):
    settings = {cd.WINDOW_KEY: 400000, cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: 500000}}}
    tokens, _ = cd.threshold_tokens(1_000_000, settings, model=spelled)
    assert tokens == 500000 - cd.BUFFER_TOKENS


def test_env_window_beats_model_settings(monkeypatch):
    settings = {cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: 600000}}}
    monkeypatch.setenv(cd.WINDOW_ENV, "300000")
    tokens, why = cd.threshold_tokens(1_000_000, settings, model=MODEL)
    assert tokens == 300000 - cd.BUFFER_TOKENS
    assert cd.WINDOW_ENV in why


def test_no_model_arg_ignores_model_settings():
    settings = {cd.WINDOW_KEY: 400000, cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: 600000}}}
    tokens, _ = cd.threshold_tokens(1_000_000, settings)
    assert tokens == 400000 - cd.BUFFER_TOKENS


def test_model_settings_garbage_falls_back_to_top_level():
    settings = {cd.WINDOW_KEY: 400000, cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: "bogus"}}}
    tokens, _ = cd.threshold_tokens(1_000_000, settings, model=MODEL)
    assert tokens == 400000 - cd.BUFFER_TOKENS


def test_threshold_unknown_window():
    assert cd.threshold_tokens(None, {}) == (None, "window size unknown")


def test_threshold_accepts_bare_env_dict():
    tokens, _ = cd.threshold_tokens(1_000_000, {cd.WINDOW_ENV: "500000"})
    assert tokens == 500000 - cd.BUFFER_TOKENS


def test_threshold_reads_settings_file_when_none(tmp_path):
    _write_settings(tmp_path, {cd.WINDOW_KEY: 400000})
    tokens, _ = cd.threshold_tokens(1_000_000)
    assert tokens == 400000 - cd.BUFFER_TOKENS


def test_apply_default_sets_when_absent_never_overwrites():
    settings = {}
    assert cd.apply_default(settings) is True
    assert settings == {cd.WINDOW_KEY: 400000, cd.QUESTION_TIMEOUT_KEY: "10m"}
    operator = {cd.WINDOW_KEY: 123, cd.QUESTION_TIMEOUT_KEY: "never"}
    assert cd.apply_default(operator) is False
    assert operator == {cd.WINDOW_KEY: 123, cd.QUESTION_TIMEOUT_KEY: "never"}


def test_question_timeout_default_written_when_missing():
    settings = {cd.WINDOW_KEY: 123}
    assert cd.apply_default(settings) is True
    assert settings == {cd.WINDOW_KEY: 123, cd.QUESTION_TIMEOUT_KEY: "10m"}


@pytest.mark.parametrize("value", ["5m", "60s", "never"])
def test_question_timeout_operator_value_kept(value):
    settings = {cd.WINDOW_KEY: 123, cd.QUESTION_TIMEOUT_KEY: value}
    assert cd.apply_default(settings) is False
    assert settings[cd.QUESTION_TIMEOUT_KEY] == value


def test_question_timeout_file_round_trip(tmp_path):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({cd.WINDOW_KEY: 5, cd.QUESTION_TIMEOUT_KEY: "never"}), encoding="utf-8")
    assert cd.apply_default_to_file(target) is False
    assert json.loads(target.read_text(encoding="utf-8"))[cd.QUESTION_TIMEOUT_KEY] == "never"
    target.write_text(json.dumps({cd.WINDOW_KEY: 5}), encoding="utf-8")
    assert cd.apply_default_to_file(target) is True
    assert json.loads(target.read_text(encoding="utf-8"))[cd.QUESTION_TIMEOUT_KEY] == "10m"


def test_apply_default_to_file_writes_lf_and_is_idempotent(tmp_path):
    target = tmp_path / "out" / "settings.json"
    assert cd.apply_default_to_file(target) is True
    raw = target.read_bytes()
    assert b"\r" not in raw
    assert json.loads(raw)[cd.WINDOW_KEY] == 400000
    assert json.loads(raw)[cd.QUESTION_TIMEOUT_KEY] == "10m"
    assert cd.apply_default_to_file(target) is False


def test_apply_default_to_file_keeps_other_keys(tmp_path):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"env": {"X": "1"}}), encoding="utf-8")
    assert cd.apply_default_to_file(target) is True
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data == {"env": {"X": "1"}, cd.WINDOW_KEY: 400000, cd.QUESTION_TIMEOUT_KEY: "10m"}


CONTEXT_2_1_336 = {
    "context_window_size": 1_000_000,
    "used_percentage": 31,
    "current_usage": {
        "input_tokens": 1,
        "output_tokens": 8,
        "cache_creation_input_tokens": 1802,
        "cache_read_input_tokens": 122306,
    },
}
AUTO_SETTINGS = {cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: "auto"}}}


def test_observed_window_recovers_autocompact_window_from_payload():
    window = cd.observed_window(CONTEXT_2_1_336, 1_000_000)
    assert window == pytest.approx(400377, rel=0.001)


def test_observed_window_none_when_percentage_is_of_model_window():
    context = {
        "used_percentage": 18,
        "current_usage": {"input_tokens": 2, "cache_creation_input_tokens": 1632, "cache_read_input_tokens": 180491},
    }
    assert cd.observed_window(context, 1_000_000) is None


@pytest.mark.parametrize(
    "context",
    [
        {"used_percentage": 5, "current_usage": {"cache_read_input_tokens": 20000}},
        {"used_percentage": 31},
        {"used_percentage": 31, "current_usage": {"input_tokens": 0}},
        {"used_percentage": None, "current_usage": {"input_tokens": 5}},
        "not a dict",
    ],
)
def test_observed_window_none_without_usable_reading(context):
    assert cd.observed_window(context, 1_000_000) is None


def test_auto_window_without_observation_is_model_window():
    tokens, _ = cd.threshold_tokens(1_000_000, AUTO_SETTINGS, model=MODEL)
    assert tokens == 1_000_000 - cd.BUFFER_TOKENS


@pytest.mark.parametrize("settings", [AUTO_SETTINGS, {}, {cd.WINDOW_KEY: "auto"}])
def test_auto_or_absent_window_uses_observed_harness_window(settings):
    observed = cd.observed_window(CONTEXT_2_1_336, 1_000_000)
    tokens, why = cd.threshold_tokens(1_000_000, settings, model=MODEL, observed=observed)
    assert tokens == pytest.approx(observed - cd.BUFFER_TOKENS)
    assert 360_000 < tokens < 375_000
    assert "used_percentage" in why
    tokens_used = 124117
    assert 31 <= tokens_used / tokens * 100 <= 36


def test_observed_window_never_overrides_operator_number(monkeypatch):
    observed = 400_000.0
    tokens, _ = cd.threshold_tokens(1_000_000, {cd.WINDOW_KEY: 600000}, model=MODEL, observed=observed)
    assert tokens == 600000 - cd.BUFFER_TOKENS
    settings = {cd.MODEL_SETTINGS_KEY: {MODEL: {cd.WINDOW_KEY: 700000}}}
    tokens, _ = cd.threshold_tokens(1_000_000, settings, model=MODEL, observed=observed)
    assert tokens == 700000 - cd.BUFFER_TOKENS
    monkeypatch.setenv(cd.WINDOW_ENV, "500000")
    tokens, _ = cd.threshold_tokens(1_000_000, AUTO_SETTINGS, model=MODEL, observed=observed)
    assert tokens == 500000 - cd.BUFFER_TOKENS


def test_observed_window_above_model_window_is_ignored():
    tokens, _ = cd.threshold_tokens(200000, AUTO_SETTINGS, model=MODEL, observed=900_000.0)
    assert tokens == 200000 - cd.BUFFER_TOKENS


def test_pct_override_still_applies_to_observed_window():
    settings = {"env": {cd.PCT_ENV: "50"}}
    tokens, _ = cd.threshold_tokens(1_000_000, settings, model=MODEL, observed=400_000.0)
    assert tokens == 200000


def test_every_copy_of_the_compaction_reserve_agrees():
    from coordinator_core.hooks import postuse_advisory_dispatch, postuse_subagent_compaction_warning

    assert (
        cd.BUFFER_TOKENS
        == postuse_advisory_dispatch._AUTO_COMPACT_RESERVE_TOKENS
        == postuse_subagent_compaction_warning._BUFFER_TOKENS
    )
