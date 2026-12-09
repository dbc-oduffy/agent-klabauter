"""walk_leg.repo_setting: the repo-declared walk setting read from `.coordinator/walk-leg.json`.

Every key is declared by the repo; none has a default.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Tuple

from coordinator_core.walk_leg.contract import WalkSettingMissing

SETTING_FILE = ".coordinator/walk-leg.json"
ROLE_PLACEHOLDER = "{role}"
SPEC_PLACEHOLDER = "{spec}"


@dataclass(frozen=True)
class WalkSetting:
    """The declared walk setting: argv lists plus the dev server's base URL."""

    debug_login: Tuple[str, ...]
    dev_server: Tuple[str, ...]
    base_url: str
    spec_runner: Tuple[str, ...]

    def debug_login_argv(self, role: str) -> list:
        """`debug_login` with `{role}` replaced by `role`."""
        return [a.replace(ROLE_PLACEHOLDER, role) for a in self.debug_login]

    def spec_runner_argv(self, spec: str) -> list:
        """`spec_runner` with `{spec}` replaced by `spec`."""
        return [a.replace(SPEC_PLACEHOLDER, spec) for a in self.spec_runner]


def _argv(raw: Dict[str, Any], key: str) -> Tuple[str, ...]:
    value = raw.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        raise WalkSettingMissing(key)
    return tuple(value)


def load_walk_setting(repo_root: Path) -> WalkSetting:
    """The walk setting declared in `repo_root/.coordinator/walk-leg.json`.

    Raises `WalkSettingMissing(key)` for an absent or unreadable file (key `debug_login`, the
    first key read) and for each absent or malformed key.
    """
    path = Path(repo_root) / SETTING_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise WalkSettingMissing("debug_login") from None
    if not isinstance(raw, dict):
        raise WalkSettingMissing("debug_login")
    debug_login = _argv(raw, "debug_login")
    dev_server = _argv(raw, "dev_server")
    base_url = raw.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise WalkSettingMissing("base_url")
    spec_runner = _argv(raw, "spec_runner")
    return WalkSetting(debug_login, dev_server, base_url, spec_runner)
