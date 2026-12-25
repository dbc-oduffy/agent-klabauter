"""Home variable expansion for the drive-root check."""

from __future__ import annotations
import os
import re
from typing import Optional
from coordinator_core.bash_guards._dialect import Dialect

_HOME_VAR_RE = re.compile(
    r"^(?:\$\{?HOME\}?|\$env:HOME|\$\{?USERPROFILE\}?|\$env:USERPROFILE|%USERPROFILE%)(?=[\\/]|$)",
    re.IGNORECASE,
)


def _expand_home_var(target: str, dialect: Optional[Dialect]) -> str:
    target = target.strip("\"'")
    match = _HOME_VAR_RE.match(target)
    if match:
        name = match.group(0).lower()
        key = "HOME" if "home" in name else "USERPROFILE"
        base = os.environ.get(key) or os.environ.get("HOME") or os.environ.get("USERPROFILE")
        target = (base or "~") + target[match.end():]
    if dialect is Dialect.POWERSHELL:
        target = target.replace("\\", "/")
    return target
