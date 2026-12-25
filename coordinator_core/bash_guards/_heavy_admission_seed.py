"""Heavy admission defaults shared by installation and the read-only launch check."""

from __future__ import annotations

from typing import Callable, Optional

from coordinator_core.bash_guards._heavy_admission_contract import (
    KEY_FREE_RAM_FLOOR_MB,
    KEY_LEASE_RESERVE_MB,
    KEY_SESSION_BACKGROUND_CAP,
    KEY_SESSION_HEAVY_CAP,
    KEY_VITEST_MAX_WORKERS,
    KEY_WORKER_RSS_CEILING_MB,
    MACHINE_LOCAL_KEYS,
)

_FLOOR_MIN_MB = 1536
_FLOOR_MAX_MB = 8192
# example-stats-repo caps each vitest worker heap at 4096 MB (3a6aa0a); one over that is a runaway.
_WORKER_RSS_CEILING_MB = 4096


def derive_defaults(total_mb: int) -> dict:
    """Map host total RAM (MB) to the heavy_admission values, keyed by contract key name."""
    floor = min(_FLOOR_MAX_MB, max(_FLOOR_MIN_MB, total_mb // 10))
    if total_mb < 24 * 1024:
        heavy_cap = 1
    elif total_mb < 64 * 1024:
        heavy_cap = 2
    else:
        heavy_cap = 3
    return {
        KEY_FREE_RAM_FLOOR_MB: floor,
        KEY_SESSION_HEAVY_CAP: heavy_cap,
        KEY_SESSION_BACKGROUND_CAP: heavy_cap + 2,
        KEY_LEASE_RESERVE_MB: 1024 if total_mb < 24 * 1024 else 2048,
        KEY_VITEST_MAX_WORKERS: heavy_cap * 2,
        KEY_WORKER_RSS_CEILING_MB: _WORKER_RSS_CEILING_MB,
    }


def _host_total_mb() -> Optional[int]:
    import sys

    from coordinator_core.telemetry import host_sampler

    if sys.platform == "win32":
        reader = host_sampler._windows_memory_mb
    elif sys.platform == "darwin":
        reader = host_sampler._darwin_memory_mb
    else:
        reader = host_sampler._posix_memory_mb
    total = reader()[2]
    return int(total) if total and total > 0 else None


def _values(data: dict) -> dict:
    """An invalid value, even an empty table, is present. Never supply a default over it."""
    from coordinator_core import machine_resolver as mr

    table = data.get("heavy_admission", {})
    # Use the reader's precedence when a flat key and a TOML table spell the same setting.
    flat = mr._flatten(data)
    return {
        key: flat.get(key) for key in MACHINE_LOCAL_KEYS
        if key in data or not isinstance(table, dict) or key.partition(".")[2] in table
    }


def _read_keys() -> dict:
    from coordinator_core import machine_resolver as mr

    root = mr.registry_dir()
    values = {}
    for name in ("registry.toml", "registry.local.toml"):
        path = root / name
        data = mr._load_toml_strict("heavy_admission", path)
        if not data and path.is_symlink() and not path.exists():
            raise mr.RegistryUnreadable("heavy_admission", f"{path} is a broken link")
        values.update(_values(data))
    return values


def _defaults(existing: dict, total_mb: Optional[int] = None) -> dict:
    if all(k in existing for k in MACHINE_LOCAL_KEYS):
        return {}
    if total_mb is None:
        try:
            total_mb = _host_total_mb()
        except (OSError, ValueError, OverflowError):
            return {}
    if not total_mb or total_mb < 0:
        return {}
    return {k: v for k, v in derive_defaults(total_mb).items() if k not in existing}


def effective_config() -> dict:
    from coordinator_core import machine_resolver as mr

    try:
        config = _read_keys()
    except mr.RegistryUnreadable:
        # A damaged file cannot establish absence. Keep the original reader and refusal.
        return mr.merged_flat_registry()
    config.update(_defaults(config))
    return config


def _write_missing(defaults: dict) -> dict:
    from coordinator_core import machine_resolver as mr

    root = mr.registry_dir()
    written = {}

    def transform(old: str) -> str:
        # The registry writer retries a stale snapshot. Recheck presence on every attempt.
        present = _values(mr._load_toml_strict("heavy_admission", root / "registry.toml"))
        present.update(_values(mr._parse_toml_text_strict(old)))
        written.clear()
        old = old.replace("\r\n", "\n")  # trap: the line rewrite reads "\n" only; a CRLF file was refused whole
        for key, value in defaults.items():
            if key not in present:
                old = mr._registry_set_text(old, key, str(value)) or old
                written[key] = value
        return old

    mr._replace_registry_or_raise(root, transform, None, "heavy_admission")
    return written


def seed_if_absent(
    total_mb: Optional[int] = None,
    *,
    get: Optional[Callable[[], dict]] = None,
    put: Optional[Callable[[str, str], None]] = None,
) -> dict:
    """Seed only absent keys. The product writer publishes the whole change in one replacement."""
    defaults = _defaults((get or _read_keys)(), total_mb)
    if not defaults:
        return {}
    if put is None:
        return _write_missing(defaults)
    written = {}
    for key, value in defaults.items():
        try:
            put(key, str(value))
        except (OSError, ValueError):
            continue
        written[key] = value
    return written


def setup_report() -> str:
    """One non-fatal install result, empty when all keys were already present."""
    from coordinator_core import machine_resolver as mr

    try:
        written = seed_if_absent()
        actual = _read_keys()
    except mr.RegistryUnreadable as exc:
        return "[ADVISORY] heavy_admission registry unreadable: " + " ".join(str(exc).splitlines())
    except (OSError, ValueError) as exc:
        path = mr.registry_dir() / "registry.local.toml"
        return f"[ADVISORY] heavy_admission write failed for {path} ({type(exc).__name__})"
    if written:
        if any(str(actual.get(k)) != str(v) for k, v in written.items()):
            return f"[ADVISORY] heavy_admission readback failed in {mr.registry_dir()}"
        return f"[OK] heavy_admission seeded: {', '.join(sorted(written))}"
    if any(key not in actual for key in MACHINE_LOCAL_KEYS):
        return "[ADVISORY] heavy_admission not seeded: total RAM unreadable"
    return ""
