"""Companion status bar; install callers use coordinator-invoke codex_status.snapshot."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import os
import sys
import uuid
from coordinator_core.group_em.atomic_record import holder_lock, LockTimeout

from coordinator_core._settings_home import settings_home
from .collect import advance, discover, load, registered_paths, rollout_for, save, sessions_root
from .model import descendants, ingest, missing_inputs, own_thread, summary, warn
from .render import render, registered_alias
from coordinator_core.tui_status.grok import budget_used, window_used


def _auto_compact_limit(row: dict | None = None) -> tuple[int | None, str | None]:
    """Resolve an observed session limit, selected profile, or version-matched model default."""
    import tomllib
    row = row or {}
    def valid(value):
        return isinstance(value, int) and not isinstance(value, bool) and value > 0
    scope = row.get("auto_compact_scope")
    limit = row.get("auto_compact_limit")
    basis = "observed session model_auto_compact_token_limit" if valid(limit) else None
    raw_window = row.get("raw_context_window")
    home = os.environ.get("CODEX_HOME")
    base = Path(home) if home else Path.home() / ".codex"
    try:
        with (base / "config.toml").open("rb") as handle:
            config = tomllib.loads(handle.read(_CONFIG_MAX_BYTES).decode("utf-8"))
        profile = row.get("profile", config.get("profile"))
        selected = config.get("profiles", {}).get(profile, {}) if isinstance(profile, str) else {}
        if scope is None:
            scope = selected.get("model_auto_compact_token_limit_scope", config.get("model_auto_compact_token_limit_scope"))
        if not valid(limit):
            limit = selected.get("model_auto_compact_token_limit", config.get("model_auto_compact_token_limit"))
            if valid(limit):
                basis = f"configured model_auto_compact_token_limit={limit} (profile={profile})"
        raw_window = row.get("raw_context_window", selected.get("model_context_window", config.get("model_context_window")))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if scope is not None and scope != "total":
        return None, None
    try:
        with (base / "models_cache.json").open("rb") as handle:
            catalog = json.loads(handle.read(_CATALOG_MAX_BYTES))
        if row.get("cli_version") and catalog.get("client_version") == row["cli_version"]:
            for model in catalog.get("models", []):
                if model.get("slug") != row.get("model"):
                    continue
                raw = raw_window if valid(raw_window) else model.get("context_window")
                default = model.get("auto_compact_token_limit")
                if row["cli_version"] == "0.171.0" and valid(raw):
                    default = min(default, raw * 9 // 10) if valid(default) else raw * 9 // 10
                if valid(default):
                    resolved = min(limit, default) if valid(limit) else default
                    return resolved, f"runtime model default ({row['cli_version']}, {model['slug']}); {basis or 'resolved raw context window'}"
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    observed_raw = row.get("raw_context_window")
    observed_model = row.get("model")
    if (row.get("cli_version") == "0.171.0" and valid(observed_raw)
            and isinstance(observed_model, str) and observed_model.strip()
            and observed_model != "unknown"):
        default = observed_raw * 9 // 10
        resolved = min(limit, default) if valid(limit) else default
        return resolved, f"runtime model default (0.171.0, {observed_model}); observed raw context window; {basis or 'native default'}"
    return (limit, basis) if valid(limit) else (None, None)


_CONFIG_MAX_BYTES = 256 * 1024
_CATALOG_MAX_BYTES = 1024 * 1024


def _read_toml(path: Path) -> dict | None:
    """The parsed file, {} when absent, None when unreadable or malformed (Codex refuses to start on it)."""
    import tomllib
    try:
        with path.open("rb") as handle:
            return tomllib.loads(handle.read(_CONFIG_MAX_BYTES).decode("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _profile_layer(base: Path, config: dict, profile) -> dict | None:
    """The selected profile's settings: `<CODEX_HOME>/<name>.config.toml` (profile v2) over legacy `[profiles.<name>]`; None when unresolvable."""
    if not isinstance(profile, str) or not profile.strip() or any(c in profile for c in "/\\") or profile.startswith("."):
        return None
    profiles = config.get("profiles")
    legacy = profiles.get(profile) if isinstance(profiles, dict) else None
    v2_path = base / f"{profile}.config.toml"
    v2 = _read_toml(v2_path)
    if v2 is None or (not v2 and not v2_path.exists() and not isinstance(legacy, dict)):
        return None
    return {**(legacy if isinstance(legacy, dict) else {}), **v2}


def _usable(value) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _configured_setting(row: dict | None, key: str) -> tuple[str | None, bool]:
    """`key` from the selected profile, else top-level Codex config; the flag is False when config or profile is unresolvable."""
    row = row or {}
    home = os.environ.get("CODEX_HOME")
    base = Path(home) if home else Path.home() / ".codex"
    config = _read_toml(base / "config.toml")
    if config is None:
        return None, False
    profile = row.get("profile", config.get("profile"))
    if profile is not None:
        selected = _profile_layer(base, config, profile)
        if selected is None:
            return None, False
        found = _usable(selected.get(key))
        if found:
            return found, True
    return _usable(config.get(key)), True


def _configured_model(row: dict | None) -> str | None:
    """Codex's fallback for a session model the rollout has not recorded yet: profile, then top-level config `model`."""
    return _configured_setting(row, "model")[0]


def _configured_effort(row: dict | None) -> str | None:
    """Codex's fallback for a session effort the rollout omits: profile or top-level config, then the version-matched model default."""
    row = row or {}
    home = os.environ.get("CODEX_HOME")
    base = Path(home) if home else Path.home() / ".codex"
    found, resolvable = _configured_setting(row, "model_reasoning_effort")
    if found or not resolvable:
        return found
    try:
        with (base / "models_cache.json").open("rb") as handle:
            catalog = json.loads(handle.read(_CATALOG_MAX_BYTES))
        if row.get("cli_version") and catalog.get("client_version") == row["cli_version"]:
            for model in catalog.get("models", []):
                if model.get("slug") == row.get("model"):
                    return _usable(model.get("default_reasoning_level"))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def snapshot(params: dict) -> dict:
    from coordinator_core.session.core import attributable_session_id
    sid = params.get("session_id") or attributable_session_id()
    if not isinstance(sid, str) or str(uuid.UUID(sid)) != sid.lower():
        raise ValueError("a genuine session UUID is required")
    sid = sid.lower()
    cache = settings_home() / "state" / "codex-status" / f"{sid}.json"
    with holder_lock(cache, timeout=0.05, poll_interval=0.005):
        return _snapshot_locked(params, sid, cache)


def _snapshot_sources(paths, state):
    """Discover descendants as their parent records are consumed by one bounded read."""
    seen_paths = set(paths)
    yield from dict.fromkeys(paths)
    journals = settings_home() / "state" / "codex-usage"
    checked = set()
    while pending := descendants(state) - checked:
        checked.update(pending)
        for sid in sorted(pending):
            try:
                uid = uuid.UUID(sid)
            except (ValueError, TypeError, AttributeError):
                continue
            journal = journals / f"{uid}.jsonl"
            if journal not in seen_paths and journal.is_file():
                seen_paths.add(journal)
                yield journal


def _snapshot_locked(params, sid, cache) -> dict:
    state = load(cache, sid)
    claimed = params.get("own_thread_id")
    if isinstance(claimed, str):
        try:
            claimed = str(uuid.UUID(claimed))
        except ValueError:
            claimed = None
        if claimed and claimed != sid:
            state["own_thread"] = claimed
        elif claimed == sid:
            state.pop("own_thread", None)
    paths = [Path(p) for p in params.get("rollouts", [])]
    for directory in params.get("discover_dirs", []):
        found, complete = discover(Path(directory), sid)
        paths.extend(found)
        if not complete:
            warn(state, "selected rollout-directory discovery is incomplete")
    known, registry_complete = registered_paths(settings_home() / "host-sessions" / "codex", sid, state)
    paths.extend(known)
    if not registry_complete:
        warn(state, "registered transcript discovery is incomplete")
    # Retain previously registered sources so a resumed render includes closed
    # subagents and older dates, rather than shrinking lifetime spend.
    paths.extend(Path(p) for p in state["files"])
    thread_id = own_thread(state)
    if not any(p.name.endswith(f"-{thread_id}.jsonl") for p in paths):
        own = rollout_for(thread_id)
        if own is not None:
            paths.insert(0, own)
        else:
            warn(state, "thread rollout not found by session id in today's or yesterday's sessions; pass an explicit rollout")
    paths = list(dict.fromkeys(paths))
    if not paths:
        warn(state, "no registered transcript path; provide an explicit root rollout")
    # A producer may supply a durable native event journal from workflows whose
    # backend persisted the actual child UUID, parent UUID and observed usage.
    paths.extend(Path(journal) for journal in params.get("event_journals", []))
    # One cumulative budget covers known sources and journals discovered during this refresh.
    budget = params.get("byte_budget", 4 * 1024 * 1024)
    advance(state, _snapshot_sources(paths, state), byte_budget=budget)
    manifest = params.get("coverage_manifest")
    if manifest:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
        if data.get("session_id") != sid:
            raise ValueError("coverage manifest belongs to a different session")
        state["coverage"] = {key: data.get("coverage", {}).get(key) is True for key in ("subagents", "workflows")}
    save(cache, state)
    value = _snapshot_value(state, sid, cache)
    if value["backlog_complete"] and value.get("captured_at") and value.get("remaining_percent") is not None:
        from coordinator_core.session.context_usage_sidecar import write_usage
        try:
            write_usage(sid, {"used_percentage": 100 - value["remaining_percent"],
                              "remaining_percentage": value["remaining_percent"],
                              "context_window_size": value["context_window"]}, now=value["captured_at"])
        except OSError:
            value["warnings"] = [*value["warnings"], "context advisory sidecar could not be refreshed"]
    return value


def cached_snapshot(sid: str) -> dict:
    """Render existing accounting state without discovering or advancing transcripts."""
    cache = settings_home() / "state" / "codex-status" / f"{sid}.json"
    return _snapshot_value(load(cache, sid), sid, cache)


def _snapshot_value(state: dict, sid: str, cache: Path) -> dict:
    thread_ids = [t for t in dict.fromkeys(
        [state["root"], own_thread(state), *(i for i, row in state["threads"].items() if not row.get("parent"))]) if t != sid]
    value = summary(state, registered_alias(sid, *thread_ids) if thread_ids else registered_alias(sid))
    if value.get("effort") is None:
        value["effort"] = _configured_effort(state["threads"].get(state["root"]))
    if value.get("model") is None:
        value["model"] = _configured_model(state["threads"].get(state["root"]))
    limit, basis = _auto_compact_limit(state["threads"].get(sid))
    window = value.get("context_window")
    if limit and isinstance(window, (int, float)) and not isinstance(window, bool) and window > 0:
        used = budget_used(value.get("remaining_percent"), min(100, 100 * limit / window))
        if used is not None:
            value["context_percent"] = used
            value["context_percent_basis"] = "compaction"
            value["context_basis"] = basis
            value["auto_compact_token_limit"] = limit
    if "context_percent" not in value:
        used = window_used(value.get("remaining_percent"))
        if used is not None:
            value["context_percent"] = used
            value["context_percent_basis"] = "window"
    from .hook import current_workflow
    value["workflow"] = current_workflow(sid)
    value["text"] = render(value)
    reasons = missing_inputs(state, value, str(sessions_root()))
    if reasons:
        value["missing_inputs"] = reasons
    value["cache_path"] = str(cache)
    value["pricing_basis"] = "last-known API-equivalent list rates; standard when service tier is absent; not an invoice"
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-id")
    parser.add_argument("--rollout", action="append", default=[])
    parser.add_argument("--discover-dir", action="append", default=[])
    parser.add_argument("--event-journal", action="append", default=[])
    parser.add_argument("--coverage-manifest")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--ingest-events", action="store_true", help="Consume native app-server JSON notifications from stdin once.")
    args = parser.parse_args(argv)
    params = {"session_id": args.session_id, "rollouts": args.rollout,
              "discover_dirs": args.discover_dir, "event_journals": args.event_journal,
              "coverage_manifest": args.coverage_manifest}
    try:
        if args.ingest_events:
            sid = args.session_id or os.environ.get("CODEX_THREAD_ID")
            if not sid:
                raise ValueError("--session-id is required")
            sid = str(uuid.UUID(sid))
            cache = settings_home() / "state" / "codex-status" / f"{sid}.json"
            source = {}
            remaining = 4 * 1024 * 1024
            for _ in range(64):
                if remaining <= 0:
                    break
                line = sys.stdin.readline(min(remaining, 512 * 1024))
                if not line:
                    break
                remaining -= len(line.encode("utf-8"))
                event = json.loads(line)
                with holder_lock(cache, timeout=0.05, poll_interval=0.005):
                    state = load(cache, sid)
                    ingest(state, event, source)
                    save(cache, state)
        value = snapshot(params)
    except (ValueError, OSError, TypeError, KeyError, LockTimeout) as exc:
        parser.error(str(exc))
    print(json.dumps(value) if args.json else render(value, styled=True))
    if not args.json:
        for reason in value.get("missing_inputs") or ():
            print(f"missing: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
