"""Row-level box-environment requirement: parse a row's ``box_requires`` and check it against the emitting box's machine-local registry.

Pure in-process read of ``registry.toml`` / ``registry.local.toml`` (local wins); no subprocess.
Only key presence is checked; a value is never returned or logged.
"""

from __future__ import annotations

from typing import Mapping, NamedTuple, Optional

from coordinator_core import machine_resolver

REASON = "box-env-unmet"


class BoxRequires(NamedTuple):
    """A row's declared box environment: settings keys (``prefix.*`` globs allowed) and a serve-token key."""

    settings_keys: tuple
    serve_token: Optional[str]


class BoxCheck(NamedTuple):
    """``withhold`` is a ``(reason, detail)`` exclusion pair when keys are unmet; ``advisory`` is a
    DR-402 line when the registry could not be verified (the row then dispatches)."""

    withhold: Optional[tuple]
    advisory: Optional[str]


def parse(raw: Mapping) -> Optional[BoxRequires]:
    """The row's ``box_requires`` declaration, or None when absent, malformed or empty."""
    decl = raw.get("box_requires") if isinstance(raw, Mapping) else None
    if not isinstance(decl, Mapping):
        return None
    keys = decl.get("settings_keys")
    keys = tuple(k for k in keys if isinstance(k, str) and k) if isinstance(keys, (list, tuple)) else ()
    token = decl.get("serve_token")
    token = token if isinstance(token, str) and token else None
    if not keys and token is None:
        return None
    return BoxRequires(keys, token)


def _non_empty(value: object) -> bool:
    if value is None:
        return False
    return bool(value.strip()) if isinstance(value, str) else True


def _is_met(key: str, flat: Mapping) -> bool:
    if key.endswith(".*"):
        prefix = key[:-1]
        return any(k.startswith(prefix) and _non_empty(v) for k, v in flat.items())
    return _non_empty(flat.get(key))


def _read_strict() -> Optional[dict]:
    """Merged flat registry, or None when a present registry file is unreadable.

    trap: ``merged_flat_registry`` degrades an unreadable file to ``{}``, which reads as every key unmet.
    """
    reg_dir = machine_resolver.registry_dir()
    merged: dict = {}
    for name in ("registry.toml", "registry.local.toml"):
        part = machine_resolver._read_registry_file_strict(reg_dir / name)
        if part is None:
            return None
        merged.update(part)
    return merged


def check(raw: Mapping, flat: Optional[Mapping] = None) -> BoxCheck:
    """Withhold pair for a row whose declared keys are unset on this box; never raises.

    ``flat`` None reads the registry once (strict); an unreadable registry or a read that raises
    returns no withhold and an advisory. A row declaring nothing never reads the registry.
    """
    req = parse(raw)
    if req is None:
        return BoxCheck(None, None)
    if flat is None:
        try:
            flat = _read_strict()
        except Exception as exc:  # noqa: BLE001 - DR-402: a check that cannot run allows, and says so
            return BoxCheck(None, f"box_requires not verified: registry read raised {type(exc).__name__}")
        if flat is None:
            return BoxCheck(None, "box_requires not verified: machine-local registry file unreadable")
    wanted = list(req.settings_keys) + ([req.serve_token] if req.serve_token else [])
    missing = [k for k in wanted if not _is_met(k, flat)]
    if not missing:
        return BoxCheck(None, None)
    named = ", ".join(missing)
    detail = (
        f"EM STEP: box lacks {named}; run `machine-local set <key> <value>` on this box, "
        "or emit from a box that has them"
    )
    return BoxCheck((REASON, detail), None)
