"""Auto-compaction threshold derivation, shared by the status line and the imminent-compaction hook.

The harness compacts at `min(window - 33000, window * pct / 100)` (367K for a 400K window, 967K
for 1M; 33000 is `min(maxOutputTokens, 20000) + 13000`), where `window` is
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` (env), else the top-level `autoCompactWindow` user setting,
clamped to the model window, and `pct` is `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` when an operator sets
it. No percentage default is written. The statusline payload carries no threshold field, so
consumers derive it here from the configured inputs.

Installer helper: `python3 compaction_defaults.py --apply <settings.json>` writes the top-level
`autoCompactWindow = DEFAULT_AUTOCOMPACT_WINDOW` and `askUserQuestionTimeout = "10m"` when the
key is absent and never overwrites an operator value (an explicit "never" stays).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

MODEL_SETTINGS_KEY = "modelSettings"
DEFAULT_AUTOCOMPACT_WINDOW = 400000
PCT_ENV = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
WINDOW_KEY = "autoCompactWindow"
BUFFER_TOKENS = 33000
QUESTION_TIMEOUT_KEY = "askUserQuestionTimeout"
DEFAULT_QUESTION_TIMEOUT = "10m"
_INSTALL_DEFAULTS = (
    (WINDOW_KEY, DEFAULT_AUTOCOMPACT_WINDOW),
    (QUESTION_TIMEOUT_KEY, DEFAULT_QUESTION_TIMEOUT),
)


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return None


def settings_path() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(raw) if raw else Path.home() / ".claude") / "settings.json"


def _settings() -> dict:
    try:
        settings = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def _settings_env() -> dict:
    block = _settings().get("env")
    return block if isinstance(block, dict) else {}


def configured(name: str, settings_env: dict | None = None) -> float | None:
    """The process env value for `name`, else the `env` block of the user settings.

    Callers resolving several names pass one parsed `settings_env` so the file is read once.
    """
    if _number(os.environ.get(name)) is not None:
        return _number(os.environ.get(name))
    return _number((_settings_env() if settings_env is None else settings_env).get(name))


def pct_override_set(settings: dict | None = None) -> bool:
    """True when `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` is set in the process env or the settings `env` block."""
    settings = _settings() if settings is None else settings
    block = settings.get("env")
    return configured(PCT_ENV, block if isinstance(block, dict) else {}) is not None


def configured_window(settings: dict | None = None) -> float | None:
    """The configured compaction window: env var, then settings `env`, then top-level `autoCompactWindow`."""
    settings = _settings() if settings is None else settings
    env_block = settings.get("env")
    from_env = configured(WINDOW_ENV, env_block if isinstance(env_block, dict) else {})
    return from_env if from_env is not None else _number(settings.get(WINDOW_KEY))


def canonical_model(model: object) -> str:
    """The model id without a `[1m]`-style suffix, a trailing `-YYYYMMDD` date or a `@YYYYMMDD` date."""
    text = str(model or "").strip().lower()
    text = re.sub(r"\[[^\]]*\]$", "", text)
    text = re.sub(r"[@-]\d{8}(-v\d+:\d+)?$", "", text)
    return text


def model_window_setting(settings: dict, model: object) -> object:
    """The `modelSettings` entry's `autoCompactWindow` for `model` (a number, "auto" or None)."""
    block = settings.get(MODEL_SETTINGS_KEY)
    key = canonical_model(model)
    if not isinstance(block, dict) or not key:
        return None
    for name, entry in block.items():
        if isinstance(entry, dict) and canonical_model(name) == key and WINDOW_KEY in entry:
            return entry[WINDOW_KEY]
    return None


MIN_OBSERVED_PCT = 10.0
OBSERVED_WINDOW_SLACK = 0.9


def observed_window(context: object, window_size: object) -> float | None:
    """The compaction window the harness's own `used_percentage` is measured against, or None.

    Newer harnesses report `used_percentage` against the autocompact window, not
    `context_window_size`. Dividing the live context tokens (`current_usage`: input + cache
    creation + cache read) by that percentage recovers the window. None unless the percentage is
    at least `MIN_OBSERVED_PCT` (integer rounding makes lower readings too coarse), the tokens are
    present, and the implied window sits clearly below the model window (a payload whose
    percentage is relative to the model window implies a window at or above it).
    """
    model_window = _number(window_size)
    if model_window is None or not isinstance(context, dict):
        return None
    pct = _number(context.get("used_percentage"))
    usage = context.get("current_usage")
    if pct is None or pct < MIN_OBSERVED_PCT or not isinstance(usage, dict):
        return None
    parts = [
        _number(usage.get(k))
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    ]
    tokens = sum(p for p in parts if p is not None)
    if tokens <= 0:
        return None
    implied = tokens * 100.0 / pct
    return implied if implied < model_window * OBSERVED_WINDOW_SLACK else None


def threshold_tokens(
    window_size: object,
    settings: dict | None = None,
    *,
    model: str | None = None,
    observed: float | None = None,
) -> tuple[float | None, str]:
    """(tokens at which auto-compaction fires, provenance) or (None, why-unknown).

    `settings` is the parsed user settings dict. A bare `env` block (no `env` or `autoCompactWindow`
    key) is accepted as `{"env": block}` for callers that still pass `_settings_env()`.
    Window precedence: `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, then `modelSettings[model].autoCompactWindow`
    (a number), then top-level `autoCompactWindow` (a number), else the model window. Where none of
    those is a number (absent, or `"auto"`), the harness chooses the window: `observed` (from
    `observed_window`) is used when given, else the model window. `observed` never overrides an
    operator-set number.
    """
    model_window = _number(window_size)
    if model_window is None:
        return None, "window size unknown"
    if settings is None:
        settings = _settings()
    elif "env" not in settings and WINDOW_KEY not in settings and MODEL_SETTINGS_KEY not in settings:
        settings = {"env": settings}
    env_block = settings.get("env")
    env_block = env_block if isinstance(env_block, dict) else {}
    from_env = configured(WINDOW_ENV, env_block)
    source = WINDOW_ENV
    if from_env is not None:
        configured_value = from_env
    else:
        per_model = model_window_setting(settings, model) if model else None
        if isinstance(per_model, str) and per_model.strip().lower() == "auto":
            configured_value, source = model_window, f"modelSettings.{canonical_model(model)}.{WINDOW_KEY}=auto"
        elif _number(per_model) is not None:
            configured_value, source = _number(per_model), f"modelSettings.{canonical_model(model)}.{WINDOW_KEY}"
        else:
            configured_value, source = _number(settings.get(WINDOW_KEY)), WINDOW_KEY
    harness_chosen = from_env is None and (
        configured_value is None or source.endswith(f"{WINDOW_KEY}=auto")
    )
    observed_value = _number(observed)
    if harness_chosen and observed_value is not None and observed_value < model_window:
        configured_value = observed_value
        source = "harness used_percentage"
    window = min(configured_value or model_window, model_window)
    pct = configured(PCT_ENV, env_block)
    budget = window - BUFFER_TOKENS
    if pct is not None:
        budget = min(budget, window * pct / 100.0)
        return budget, f"{PCT_ENV}={pct:g} of {window:g}"
    if configured_value is None:
        return budget, f"window {window:g} minus {BUFFER_TOKENS}"
    return budget, f"{source} window {window:g} minus {BUFFER_TOKENS}"


def apply_default(settings: dict) -> bool:
    """Set each installer default in `settings` whose key is absent. True when changed."""
    changed = False
    for key, value in _INSTALL_DEFAULTS:
        if key not in settings:
            settings[key] = value
            changed = True
    return changed


def apply_default_to_file(path: Path) -> bool:
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return False
    if not isinstance(settings, dict) or not apply_default(settings):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
    try:
        tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return True


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--apply":
        print("applied" if apply_default_to_file(Path(sys.argv[2])) else "unchanged")
    else:
        print(f"usage: {sys.argv[0]} --apply <settings.json>", file=sys.stderr)
        sys.exit(2)
