"""Canonical paths, box identity, and safe-alias helpers for Unimatrix.

Stdlib-only and inert on import.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from pathlib import Path

_SAFE_ALIAS_RE = None


def settings_home_for(env, base) -> Path:
    """Settings home for override `env` and base `base`: the pinned ordered rule, stdlib-only.

    Override verbatim, except one equal to `<base>/.coordinator-claude-settings` while `<base>/.agent-coordinator-settings`
    exists. No override: the new directory if present, else the legacy one if present, else the new one.
    """
    new, legacy = Path(base) / ".agent-coordinator-settings", Path(base) / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale else Path(env)
    return legacy if legacy.exists() and not new.exists() else new


def settings_home() -> Path:
    """Authoritative coordinator settings root ($COORDINATOR_SETTINGS_HOME, else ~/.agent-coordinator-settings)."""
    return settings_home_for(os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home())


def state_dir(home=None) -> Path:
    """Unimatrix state directory under settings_home()."""
    return Path(home if home is not None else settings_home()) / "unimatrix"


def native_router(state=None) -> bool:
    """True when `<unimatrix state dir>/router/native-owner` exists: the native engine routes for this box, so nothing
    here starts, stops or replaces a router. The native engine writes the file, and removes it to hand the box back."""
    return (Path(state if state is not None else state_dir()) / "router" / "native-owner").exists()


def sessions_dir() -> Path:
    """Claude Code session registry directory (~/.claude/sessions)."""
    return Path.home() / ".claude" / "sessions"


def safe_alias(name) -> bool:
    """True when `name` is a valid 1..64 ASCII peer/inbox alias without path traversal or double dots."""
    global _SAFE_ALIAS_RE
    if _SAFE_ALIAS_RE is None:
        _SAFE_ALIAS_RE = re.compile(r"[A-Za-z0-9_-](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?")
    return (isinstance(name, str) and 1 <= len(name) <= 64 and ".." not in name
            and _SAFE_ALIAS_RE.fullmatch(name) is not None)


def is_ip_literal(host) -> bool:
    """True for an IPv4 or IPv6 literal (bracketed or zone-suffixed forms included)."""
    h = str(host).strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
        return True
    except ValueError:
        return False


def box_id(raw, ip_hosts=None) -> str:
    """The one box normaliser: drop any `user@`, keep the first dot label, drop a trailing `-lan`, lowercase.

    An IP literal has no host label: it maps through `ip_hosts` (ip -> member host name) to that
    host's label, and stays whole, never its first octet, when unmapped.
    """
    host = str(raw).rpartition("@")[2]
    if is_ip_literal(host):
        host = (ip_hosts or {}).get(host.strip("[]").lower(), host)
        if is_ip_literal(host):
            return host.strip("[]").lower()
    label = host.partition(".")[0].lower()
    return label[:-4] if label.endswith("-lan") else label


def local_box() -> str:
    """This box's id: box_id of the hostname, or the label its door gives a cloud session."""
    from _unimatrix import cloud_door

    return cloud_door.label() or box_id(socket.gethostname())
