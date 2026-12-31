"""
coordinator_core.hooks.project_orientation — warm-door port of coordinator-content-repo's
`coordinator/hooks/scripts/project-orientation.py`, **`--lightweight` LEG
ONLY**.

SCOPE FENCE (per this chunk's own row body — measure-first rule), coverage
established against the source script's own `main()` at coordinator-content-repo HEAD:
the source's ONLY production invocation is `sessionstart-dispatch.py`'s
`REGISTRY` entry, `argv=["--lightweight"]` — "no other caller exists,
repo-wide grep" (source module docstring). `main()`'s non-lightweight
("full/legacy") branch — `resolve_repo_root()`'s `git rev-parse` spawn,
`handle_cache_present()`'s three git-diff spawns, and the whole `full_mode()`
function (scc, git log, pointer-doc scan) — is dead weight on the reachable
leg and is NOT PORTED. Porting it would be exactly the "porting lines that
are already unreachable" waste `docs/reference/warm-hook-migration.md`
names. `resolve_repo_root`, `handle_cache_present`, `full_mode`,
`_count_lines`, `_pointer_doc`, `_resolve_scc_cmd` have no analogue here.

`params` reaches this op in either shape a `hooks.*` handler receives —
wrapped as `params["payload"]` by both engine doors, flat by the cold chain;
`_envelope.payload_of` reads both. Every input comes from that payload —
never from `os.environ` or this process's own `cwd`/session. The resident
engine serves ~50 concurrent
sessions; env/cwd reads that the source script (a per-invocation CLI) took
from its own process now read `payload["env"]`/`payload["cwd"]` instead,
matching the sibling `hooks.*` ops in this family
(`plan_persistence_check`, `runtime_tripwire_em_check`). `_read_stdin()` (the
source's B-F2 stdin-drain defensiveness) has no analogue — the warm door
never has a stdin pipe to drain; the payload already carries everything the
harness would otherwise have written there.

Zero-spawn throughout, matching the source's own 2026-07-15 PM directive
(every subprocess spawn costs ~200-500ms on Windows, and this hook's output
gates first-token-to-context on every SessionStart). Where the source
already had a zero-spawn boot variant (`resolve_repo_root_boot`,
`handle_cache_present_boot`, `_read_current_branch_boot`,
`_read_current_full_sha_boot`), this module either ports that variant or —
where agent-klabauter already carries the identical zero-spawn primitive — calls
the existing one instead of re-deriving it:
    - `resolve_repo_root_boot()` -> `coordinator_core.git.repo_root.
      show_toplevel` (memoized, non-spawning parent walk) fed
      `payload["env"]["CLAUDE_PROJECT_DIR"]` first, `payload["cwd"]` second —
      same two-rung order the source used, minus its manual `.git`-marker
      walk (show_toplevel already does that walk, and does it memoized).
    - `_read_current_branch_boot()` / `_read_current_full_sha_boot()` ->
      `coordinator_core.git.git_state.head_branch` /
      `coordinator_core.git.git_state.head_sha` (already-ported, zero-spawn
      `.git/HEAD` + packed-refs readers; PORTED (residue) only for the
      thin adaptation these two callers need — see `_branch_boot`/
      `_sha_boot` below for the return-shape reconciliation).
    - `_claude_home()` / `_settings_home()` -> `coordinator_core.
      _settings_home.home_dir()` / `settings_home()` (the canonical
      resolver this row's body names — "Import the support layer, never a
      DoE path").
    - `_resolve_agent_klabauter_root_native()` (the fuller, still-zero-spawn-on-rungs
      1/1.5 ladder; rung 2 shells `machine-local` and is never reached on
      this boot leg — see below) -> `coordinator_core.engine_root.
      coordinator_engine_root_with_class()`, wrapped fail-open (raises on a
      hard miss — `RuntimeError` from the shim-load rung, or whatever the
      shim's own gate raises; every caller here degrades to "no engine
      resolvable" on any exception, never raising into the boot path).

`engine_resolution_banner()` — REDUCED SCOPE, not a straight port. The
source's version answers "which sibling agent-klabauter checkout will THIS session's
hooks execute", including a publish-mirror roster (`resolve_publish_mirror_
roster`), a provenance suffix (env-override / published-fallback /
published-legacy-gate; the live-tree provenances are dropped because a
Agent-klabauter tree is never the engine), and a
`CLAUDE_PLUGIN_ROOT`-divergence line (`_w_live_plugin_root_line`) — all of
it DoE-side machinery for a script running OUTSIDE the engine, reasoning
about which sibling checkout answers it. Hosted here, INSIDE the engine's
own warm process, the question "which checkout answered this hook fire" has
one honest answer — this process's own resolved root and class, via the
same `coordinator_engine_root_with_class()` this module already imports —
and the roster/provenance/plugin-root legs (DoE-plane concepts: publish
targets, `CLAUDE_PLUGIN_ROOT`, dev-vs-install layout) have no live consumer
once the code that asks the question and the code that answers it are the
same process. Ported: the class line (published engine / live working
tree) plus the branch suffix (`coordinator_core.git.git_state.head_branch`,
zero-spawn). NOT ported: `resolve_publish_mirror_roster`,
`resolve_own_publish_target_keys`, the provenance suffix, and
`_w_live_plugin_root_line`/`_paths_differ` (no other caller — dropped with
this banner's roster leg). No provenance is kept: a agent-klabauter tree is
never the engine, so a live-working-tree class or an unresolvable engine reads
"Engine: none - fetch agent-klabauter" (no extra resolver call).

`foreign_path_filter.session_repo_is_plane` (this row's other write) is
consumed by nothing on the ported surface once the mirror-roster leg above
is out of scope — its sibling module docstring notes it stands alone as a
generic plane-repo predicate; kept as its own file per this row's declared
`writes`.

Response shape: `context_only("SessionStart", text)` — the additionalContext
envelope shape `hooks/_envelope.py` already exports, matching every other
context-emitting hook op in this package. Never raises: every banner
section is independently try/except-wrapped exactly as the source script's
`main()` wraps each call, so one banner's failure never suppresses its
siblings or the cache/lightweight tail.

Measurement (this row's own "measure-first" instruction): see
`state/audits/doe-script-arrivals/W4-C11.yaml` — cold-import + a representative
fire, both well under the 500ms bar; every banner section on this leg is a
handful of `stat()`/small-file reads, no spawn.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Mapping, Optional

from coordinator_core._settings_home import home_dir, settings_home
from coordinator_core.engine_root import (
    _RESOLUTION_LIVE_WORKING_TREE_LITERAL as RESOLUTION_LIVE_WORKING_TREE,
    _RESOLUTION_RESOLVED_ENGINE_LITERAL as RESOLUTION_RESOLVED_ENGINE,
    coordinator_engine_root_with_class,
)
from coordinator_core.git.git_state import head_branch, head_sha
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.hooks._envelope import context_only, payload_of
from coordinator_core.hooks.scratch_size_probe import (
    SCRATCH_WARN_BYTES,
    WALK_ENTRY_LIMIT,
    read_scratch,
)
from coordinator_core.ipc import register_op
from coordinator_core.timestamps import with_age
from coordinator_core import request_cwd

_GENERATED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_CURRENCY_BANNER_STALE_HOURS = 24
_ORIENTATION_STALENESS_GRACE_MINUTES_DEFAULT = 30
_ORIENTATION_STALENESS_DRIFT_MAX_ENTRIES_DEFAULT = 5
_REFLOG_TAIL_WINDOW_BYTES = 65536


def _env_get(env: Mapping[str, Any], name: str) -> str:
    val = env.get(name) if isinstance(env, Mapping) else None
    return val if isinstance(val, str) else ""


def _mtime_epoch(path: Path) -> Optional[int]:
    try:
        return int(path.stat().st_mtime)
    except Exception:
        return None


def _resolve_repo_root(env: Mapping[str, Any], cwd: str) -> Optional[str]:
    """Zero-spawn repo-root resolution: `CLAUDE_PROJECT_DIR` first (trusted
    as-is, matching the source's `resolve_repo_root_boot` rung 1), else a
    memoized, non-spawning parent walk from `cwd` via `show_toplevel`."""
    env_root = _env_get(env, "CLAUDE_PROJECT_DIR")
    if env_root and Path(env_root).is_dir():
        return env_root
    if cwd:
        return show_toplevel(cwd)
    return None


def _resolve_agent_klabauter_root_fast() -> Optional[str]:
    try:
        root, _klass = coordinator_engine_root_with_class()
    except Exception:
        return None
    return root if root and Path(root).is_dir() else None


def _resolve_state_root(repo_root: Optional[str]) -> str:
    if not repo_root:
        return str(Path(".") / "state")

    try:
        meta_dir = home_dir() / ".claude"
        is_meta = Path(repo_root).resolve() == meta_dir.resolve()
    except Exception:
        is_meta = False

    if not is_meta:
        return str(Path(repo_root) / "state")

    agent_klabauter_root = _resolve_agent_klabauter_root_fast()
    if agent_klabauter_root:
        return str(Path(agent_klabauter_root) / "state")
    return str(Path(repo_root) / "state")


def _branch_boot(repo_root: Optional[str]) -> str:
    if not repo_root:
        return ""
    try:
        branch = head_branch(repo_root)
    except Exception:
        return ""
    if not branch or branch == "HEAD":
        return ""
    return branch


def _sha_boot(repo_root: Optional[str]) -> str:
    if not repo_root:
        return ""
    try:
        return head_sha(repo_root) or ""
    except Exception:
        return ""


def _staleness_banner(
    out: List[str],
    env: Mapping[str, Any],
    *,
    env_off_var: str,
    get_age_hours,
    stale_threshold: int,
    very_stale_threshold: int,
    stale_message,
    very_stale_message,
) -> None:
    if _env_get(env, env_off_var):
        return
    age_hours = get_age_hours()
    if age_hours is None:
        return
    if age_hours >= very_stale_threshold:
        out.append("\n")
        out.append(very_stale_message(age_hours))
    elif age_hours >= stale_threshold:
        out.append(stale_message(age_hours))


def _repomap_staleness_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    def _get_age_hours() -> Optional[int]:
        rm_repomap = Path(repo_root or ".") / ".claude" / "repomap.md"
        if not rm_repomap.is_file():
            return None
        epoch = _mtime_epoch(rm_repomap)
        if epoch is None:
            return None
        return (int(time.time()) - epoch) // 3600

    _staleness_banner(
        out,
        env,
        env_off_var="COORDINATOR_REPOMAP_STATUS_OFF",
        get_age_hours=_get_age_hours,
        stale_threshold=24,
        very_stale_threshold=168,
        very_stale_message=lambda h: (
            f"── ⚠ Repo map VERY STALE: {h}h old — regenerate via /update-docs ──\n"
        ),
        stale_message=lambda h: (
            f"── Repo map stale: {h}h old — refresh via /update-docs ──\n"
        ),
    )


def _exec_summary_staleness_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    def _get_age_hours() -> Optional[int]:
        es_doc = Path(repo_root or ".") / "docs" / "exec-summary.md"
        if not es_doc.is_file():
            return None
        epoch = _mtime_epoch(es_doc)
        if epoch is None:
            return None
        return (int(time.time()) - epoch) // 3600

    _staleness_banner(
        out,
        env,
        env_off_var="COORDINATOR_EXECSUMMARY_STATUS_OFF",
        get_age_hours=_get_age_hours,
        stale_threshold=24,
        very_stale_threshold=168,
        very_stale_message=lambda h: (
            f"── ⚠ Exec-summary VERY STALE: {h}h old — refresh via /workweek-start ──\n"
        ),
        stale_message=lambda h: (
            f"── Exec-summary stale: {h}h old — refresh via /workweek-start ──\n"
        ),
    )


def _parse_peer_last_checked_epoch(raw: str) -> int:
    if not raw or raw.lower() == "null":
        return 0
    try:
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _peer_recheck_staleness_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    def _get_age_hours() -> Optional[int]:
        peers_dir = Path(repo_root or ".") / "state" / "peers"
        if not peers_dir.is_dir():
            return None
        try:
            entries = [p for p in peers_dir.iterdir() if p.is_file() and p.suffix in (".yaml", ".yml")]
        except Exception:
            return None
        if not entries:
            return None
        oldest_epoch: Optional[int] = None
        for entry in entries:
            try:
                text = entry.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            raw = _extract_cache_field(text, "last_checked")
            epoch = _parse_peer_last_checked_epoch(raw)
            if oldest_epoch is None or epoch < oldest_epoch:
                oldest_epoch = epoch
        if oldest_epoch is None:
            return None
        return (int(time.time()) - oldest_epoch) // 3600

    _staleness_banner(
        out,
        env,
        env_off_var="COORDINATOR_PEER_RECHECK_STATUS_OFF",
        get_age_hours=_get_age_hours,
        stale_threshold=168,
        very_stale_threshold=720,
        very_stale_message=lambda h: (
            f"── ⚠ Peer set VERY STALE: oldest re-check {h}h old — run a code-comparison "
            "re-check against your peers (see state/peers/*.yaml, "
            "coordinator/pipelines/deep-research/repo-driver.md) ──\n"
        ),
        stale_message=lambda h: (
            f"── Peer set stale: oldest re-check {h}h old — consider a code-comparison "
            "re-check against your peers (state/peers/*.yaml) ──\n"
        ),
    )


def _harness_version_drift_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    if _env_get(env, "COORDINATOR_HARNESS_DRIFT_STATUS_OFF"):
        return

    pin_path = Path(repo_root or ".") / "state" / "reference" / "anthropic-docs" / "reconciled-against.json"
    if not pin_path.is_file():
        return
    try:
        pin_data = json.loads(pin_path.read_text(encoding="utf-8"))
    except Exception:
        return

    pinned = pin_data.get("reconciled_against_harness_version") if isinstance(pin_data, dict) else None
    if not isinstance(pinned, str) or not pinned:
        return

    try:
        versions_dir = home_dir() / ".local" / "share" / "claude" / "versions"
        if not versions_dir.is_dir():
            return
        entries = os.listdir(versions_dir)
    except Exception:
        return

    def _parse(v: str) -> Optional[tuple]:
        parts = v.split(".")
        if not parts:
            return None
        out_parts = []
        for p in parts:
            if not p.isdigit():
                return None
            out_parts.append(int(p))
        return tuple(out_parts)

    pinned_tuple = _parse(pinned)
    if pinned_tuple is None:
        return

    newest_tuple: Optional[tuple] = None
    newest_str: Optional[str] = None
    for entry in entries:
        candidate = _parse(entry)
        if candidate is None:
            continue
        if newest_tuple is None or candidate > newest_tuple:
            newest_tuple = candidate
            newest_str = entry

    if newest_tuple is None or newest_str is None or newest_tuple <= pinned_tuple:
        return

    leading_match = newest_tuple[:-1] == pinned_tuple[:-1] and len(newest_tuple) == len(pinned_tuple)
    n_desc = f"{newest_tuple[-1] - pinned_tuple[-1]} release(s)" if leading_match else "major/minor move"
    small_patch_move = leading_match and (newest_tuple[-1] - pinned_tuple[-1]) < 5

    if small_patch_move:
        out.append(
            f"── Harness moved: {pinned} → {newest_str} ({n_desc}) — vendored Claude Code "
            f"docs reconciled at {pinned}; re-read what shipped in the gap ──\n"
        )
    else:
        out.append("\n")
        out.append(
            f"── ⚠ Harness drift: {pinned} → {newest_str} — vendored Claude Code docs are "
            f"{n_desc} behind; re-read the delta, then set "
            f"reconciled_against_harness_version to {newest_str} in "
            "state/reference/anthropic-docs/reconciled-against.json ──\n"
        )


def _local_surface_probe_value(parsed: dict, json_path: str):
    if not isinstance(parsed, dict):
        return None
    return parsed.get(json_path)


def _local_install_surface_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    if _env_get(env, "COORDINATOR_INSTALL_SURFACE_STATUS_OFF"):
        return

    manifest_path = Path(repo_root or ".") / "coordinator" / "docs" / "install" / "agent-install-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(manifest, dict):
        return

    surfaces = manifest.get("required_local_surfaces")
    if not isinstance(surfaces, list):
        return

    file_cache: dict = {}
    for entry in surfaces:
        if not isinstance(entry, dict):
            continue
        surface_id = entry.get("id")
        probe = entry.get("probe")
        install = entry.get("install") if isinstance(entry.get("install"), dict) else {}
        remediation = install.get("remediation")
        if not isinstance(surface_id, str) or not isinstance(probe, dict):
            continue
        if not isinstance(remediation, str) or not remediation:
            continue

        kind = probe.get("kind")
        if kind not in ("json_key_present", "json_object_key_true"):
            continue

        location = probe.get("location")
        relative_path = probe.get("relative_path")
        json_path = probe.get("json_path")
        if location != "install_root" or not isinstance(relative_path, str) or not isinstance(json_path, str):
            continue

        try:
            target_path = home_dir() / relative_path
            cache_key = str(target_path)
        except Exception:
            continue

        if cache_key not in file_cache:
            try:
                file_cache[cache_key] = json.loads(target_path.read_text(encoding="utf-8"))
            except Exception:
                file_cache[cache_key] = None

        target_parsed = file_cache[cache_key]
        if not isinstance(target_parsed, dict):
            continue

        if kind == "json_key_present":
            present = _local_surface_probe_value(target_parsed, json_path) is not None
        else:
            key = probe.get("key")
            if not isinstance(key, str):
                continue
            obj = _local_surface_probe_value(target_parsed, json_path)
            present = isinstance(obj, dict) and bool(obj.get(key))

        if present:
            continue

        out.append(f"── ⚠ Install surface missing on THIS machine: {surface_id} — {remediation} ──\n")


def _install_currency_banner(out: List[str], env: Mapping[str, Any]) -> None:
    if _env_get(env, "COORDINATOR_CURRENCY_STATUS_OFF"):
        return
    try:
        cache_path = home_dir() / ".claude" / "plugins" / "coordinator-claude" / "data" / "doctor-last-run.json"
    except Exception:
        return
    try:
        cache_text = cache_path.read_text(encoding="utf-8")
    except Exception:
        from coordinator_core.hooks.day_branch_assert import is_cloud_session

        if is_cloud_session(env if isinstance(env, dict) else None):
            # A cloud container's per-box caches start empty by construction.
            out.append(
                "── Install currency: not yet recorded on this cloud container (expected on a "
                "fresh one) — /workday-start populates it ──\n"
            )
        else:
            out.append(
                "── Install currency: absent — no doctor-last-run.json cache found; "
                "/workday-start populates it ──\n"
            )
        return

    parsed = None
    try:
        parsed = json.loads(cache_text)
    except Exception:
        parsed = None

    ran_at_raw = parsed.get("ran_at") if isinstance(parsed, dict) else None
    age_hours: Optional[float] = None
    if isinstance(ran_at_raw, str) and ran_at_raw:
        try:
            ran_at_dt = datetime.strptime(ran_at_raw, _GENERATED_AT_FORMAT).replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - ran_at_dt).total_seconds() / 3600.0
        except Exception:
            age_hours = None

    if not isinstance(parsed, dict) or age_hours is None:
        out.append(
            "── Install currency: stale-unknown (verdict cache unparseable) — "
            "/workday-start refreshes it ──\n"
        )
        return

    if age_hours >= _CURRENCY_BANNER_STALE_HOURS:
        out.append(
            f"── Install currency: stale ({age_hours:.0f}h > {_CURRENCY_BANNER_STALE_HOURS}h) "
            "— /workday-start ──\n"
        )
        return

    advisory_notes = parsed.get("advisory_notes")
    if advisory_notes is not None and not isinstance(advisory_notes, list):
        out.append(
            "── Install currency: stale-unknown (verdict cache malformed — advisory_notes is "
            "not a list) — /workday-start refreshes it ──\n"
        )
        return

    p19_line: Optional[str] = None
    if isinstance(advisory_notes, list):
        for note in advisory_notes:
            if isinstance(note, str) and note.startswith("P-19: "):
                p19_line = note
                break
    if p19_line:
        out.append(f"── {p19_line} ──\n")


def _newer_index_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    """Notice from the box-local newer-index marker alone: one file read, no spawn, no network."""
    if not repo_root:
        return
    from coordinator_core.index_distribution import newer_index_marker as nim

    marker = nim.read_marker(repo_root)
    if not nim.is_fresh(marker, time.time()):
        out.append("── Newer index: stale-unknown (marker missing or older than a day) — /workday-start refreshes it ──\n")
        return
    if nim.newer_available(marker):
        out.append(
            f"── Newer {marker.get('kind')} index available — fetch with: structural-index-refresh --root {repo_root} ──\n"
        )


_STRUCTURAL_INDEX_STALE_HOURS = 24
_STRUCTURAL_REFRESH_PENDING_HOURS = 3


def _pushed_branch_moved_at(repo_root: str) -> Optional[float]:
    """When this clone last saw origin's copy of the checked-out branch move, from that ref's log; None if unknown."""
    from coordinator_core.git.git_state import resolve_git_common_dir

    try:
        branch = head_branch(repo_root)
        if not branch:
            return None
        log = Path(resolve_git_common_dir(repo_root)) / "logs" / "refs" / "remotes" / "origin" / branch
        with log.open("rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - 4096))
            line = handle.read().splitlines()[-1]
        return float(line.split(b"\t", 1)[0].split()[-2])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def _structural_index_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    """Names a structural-index refresh that failed, never finished or fell behind the pushed branch: small file
    reads, no spawn. Silent for a repository without an index, a current one, and an old one nobody pushed past."""
    if not repo_root or _env_get(env, "COORDINATOR_STRUCTURAL_INDEX_REFRESH_OFF"):
        return
    index_dir = Path(repo_root) / ".structural-index"

    def read(name: str) -> dict:
        try:
            data = json.loads((index_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def age_hours(stamp: Any) -> Optional[float]:
        try:
            then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None
        return (datetime.now(timezone.utc) - then).total_seconds() / 3600

    last, status = read("refresh-last.json"), read("status.json")
    checked = age_hours(status.get("checked_at"))
    good = f"last good one {checked:.0f}h ago" if checked is not None else "no good one on record"
    code = last.get("exit_code")
    if last.get("pending"):
        started = age_hours(last.get("started_at"))
        if started is not None and started > _STRUCTURAL_REFRESH_PENDING_HOURS:
            out.append(f"── Structural index: refresh started {started:.0f}h ago never finished; {good} ──\n")
        return
    # 3: another refresh held the lock and records its own outcome.
    if isinstance(code, int) and code not in (0, 3):
        tail = last.get("stderr_tail")
        why = str(tail[-1]).strip()[:120] if isinstance(tail, list) and tail else "no error text"
        out.append(f"── Structural index: last refresh failed (exit {code}: {why}); {good} ──\n")
        return
    if checked is None or checked <= _STRUCTURAL_INDEX_STALE_HOURS:
        return
    moved = _pushed_branch_moved_at(repo_root)
    if moved is not None and moved > time.time() - checked * 3600:
        out.append(f"── Structural index: stale, {good} — /workday-start refreshes it ──\n")


def _corpus_currency_banner(out: List[str], env: Mapping[str, Any]) -> None:
    if _env_get(env, "COORDINATOR_CURRENCY_STATUS_OFF"):
        return
    try:
        sentinel_path = (
            home_dir() / ".claude" / "plugins" / "coordinator-claude" / "data" / "corpus-currency-last-run.json"
        )
    except Exception:
        return
    try:
        sentinel_text = sentinel_path.read_text(encoding="utf-8")
    except Exception:
        return

    parsed = None
    try:
        parsed = json.loads(sentinel_text)
    except Exception:
        parsed = None

    ran_at_raw = parsed.get("ran_at") if isinstance(parsed, dict) else None
    age_hours: Optional[float] = None
    if isinstance(ran_at_raw, str) and ran_at_raw:
        try:
            ran_at_dt = datetime.strptime(ran_at_raw, _GENERATED_AT_FORMAT).replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - ran_at_dt).total_seconds() / 3600.0
        except Exception:
            age_hours = None

    if not isinstance(parsed, dict) or age_hours is None:
        out.append(
            "── Corpus currency: stale-unknown (verdict cache unparseable) — "
            "/workday-start refreshes it ──\n"
        )
        return

    if age_hours >= _CURRENCY_BANNER_STALE_HOURS:
        out.append(
            f"── Corpus currency: stale ({age_hours:.0f}h > {_CURRENCY_BANNER_STALE_HOURS}h) "
            "— /workday-start ──\n"
        )
        return

    bands_present = "bands" in parsed
    bands = parsed.get("bands")
    if bands_present and not isinstance(bands, list):
        out.append(
            "── Corpus currency: stale-unknown (verdict cache malformed — bands is not a "
            "list) — /workday-start refreshes it ──\n"
        )
        return
    if not isinstance(bands, list):
        return

    for band in bands:
        if not isinstance(band, dict) or band.get("verdict") != "behind":
            continue
        name = band.get("band")
        remount_command = band.get("remount_command")
        out.append(f"── Corpus currency: {name} is behind — refresh: {remount_command} ──\n")


def _load_tier_last_run_module():
    try:
        import importlib.util

        root, _klass = _resolve_engine_root_with_class()
        if not root:
            return None
        module_path = Path(root).resolve().parent / "coordinator" / "bin" / "tier-last-run.py"
        spec = importlib.util.spec_from_file_location("_tier_last_run_c2", module_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def _tier_currency_banner(out: List[str], env: Mapping[str, Any], repo_root: Optional[str]) -> None:
    if _env_get(env, "COORDINATOR_CURRENCY_STATUS_OFF"):
        return

    root = Path(repo_root).resolve() if repo_root else Path(request_cwd.current())
    module = _load_tier_last_run_module()
    if module is None:
        return

    try:
        entries = module._ceremony_entries(root)
    except Exception:
        return
    if not entries:
        return

    state_path = root / "state" / "tier-last-run.json"
    state = module._load_state(state_path)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not name:
            continue
        record = state.get(name)
        if not isinstance(record, dict) or "ran_at" not in record:
            out.append(
                f"── {name}: unknown — no run recorded; "
                f"`python3 {settings_home() / 'bin' / 'tier-last-run.py'} record --entry {name} "
                "--cmd <cmd-run> --exit <code>` records one ──\n"
            )
            continue

        ran_at_raw = record.get("ran_at")
        age_hours: Optional[float] = None
        if isinstance(ran_at_raw, str) and ran_at_raw:
            try:
                ran_at_dt = datetime.strptime(ran_at_raw, module._ISO_FORMAT)
                if ran_at_dt.tzinfo is None:
                    ran_at_dt = ran_at_dt.replace(tzinfo=timezone.utc)
                age_hours = (datetime.now(timezone.utc) - ran_at_dt).total_seconds() / 3600.0
            except Exception:
                age_hours = None

        if age_hours is None:
            out.append(f"── {name}: stale (ran_at unparseable) — record a fresh run to clear ──\n")
            continue

        human_age = module._format_age(ran_at_raw)
        if age_hours < 0 or age_hours >= _CURRENCY_BANNER_STALE_HOURS:
            out.append(
                f"── {name}: stale ({human_age}, refresh window is "
                f"{_CURRENCY_BANNER_STALE_HOURS}h) ──\n"
            )
            continue
        out.append(f"── {name}: last ran {human_age} ──\n")


def _resolve_engine_root_with_class() -> tuple:
    try:
        return coordinator_engine_root_with_class()
    except Exception:
        return None, None


_NO_ENGINE_BANNER = (
    "── Engine: none - fetch agent-klabauter "
    "(github.com/dbc-oduffy/agent-klabauter) ──\n"
)


def _engine_resolution_banner(out: List[str]) -> None:
    """Names the published engine, or says to fetch it; a agent-klabauter tree is never reported as the engine."""
    root, klass = _resolve_engine_root_with_class()
    if not root or klass != RESOLUTION_RESOLVED_ENGINE:
        out.append(_NO_ENGINE_BANNER)
        return

    branch_suffix = ""
    try:
        branch = _branch_boot(root)
        if branch:
            branch_suffix = f" (branch {branch})"
        else:
            sha = _sha_boot(root)
            if sha:
                branch_suffix = f" (detached at {sha[:8]})"
    except Exception:
        branch_suffix = ""

    out.append(f"── Engine: published mirror{branch_suffix}: {root} ──\n")


def _extract_cache_field(cache_text: str, key: str) -> str:
    prefix = f"{key}:"
    for line in cache_text.splitlines():
        if line.startswith(prefix):
            val = line[len(prefix):].strip().strip("\"'")
            val = val.replace(" ", "")
            return val
    return ""


def _extract_cache_head(cache_text: str) -> str:
    return _extract_cache_field(cache_text, "git_head_at_generation")


def _cache_age_minutes(cache_text: str) -> Optional[float]:
    raw = _extract_cache_field(cache_text, "generated_at")
    if not raw:
        return None
    try:
        parsed = datetime.strptime(raw, _GENERATED_AT_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    delta = datetime.now(timezone.utc) - parsed
    return delta.total_seconds() / 60.0


def _render_age(minutes: float) -> str:
    seconds = minutes * 60.0
    if seconds <= 0:
        return "0s"
    if seconds < 60:
        return f"{int(seconds)}s"
    if minutes < 60:
        return f"{int(minutes)}m"
    hours = minutes / 60.0
    if hours < 24:
        return f"{int(hours)}h"
    return f"{int(hours / 24)}d"


def _orientation_staleness_grace_minutes(env: Mapping[str, Any]) -> float:
    raw = _env_get(env, "COORDINATOR_ORIENTATION_STALENESS_GRACE_MINUTES")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return float(_ORIENTATION_STALENESS_GRACE_MINUTES_DEFAULT)


def _orientation_staleness_drift_max_entries(env: Mapping[str, Any]) -> int:
    raw = _env_get(env, "COORDINATOR_ORIENTATION_STALENESS_DRIFT_MAX_ENTRIES")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return int(_ORIENTATION_STALENESS_DRIFT_MAX_ENTRIES_DEFAULT)


def _head_drift_is_small_boot(env: Mapping[str, Any], repo_root: Optional[str], cache_head: str) -> Optional[bool]:
    if not repo_root or not cache_head:
        return None
    path = Path(repo_root) / ".git" / "logs" / "HEAD"
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _REFLOG_TAIL_WINDOW_BYTES:
                handle.seek(size - _REFLOG_TAIL_WINDOW_BYTES)
                handle.readline()
            chunk = handle.read()
    except Exception:
        return None

    positions = []
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        parts = line.split(" ", 2)
        if len(parts) >= 2 and len(parts[1]) >= len(cache_head):
            positions.append(parts[1])
    if not positions:
        return None

    recent = list(dict.fromkeys(reversed(positions)))
    max_entries = _orientation_staleness_drift_max_entries(env)
    for depth, sha in enumerate(recent):
        if sha.startswith(cache_head):
            return depth <= max_entries
    return False


def _orientation_cache_staleness_banner(
    out: List[str], env: Mapping[str, Any], repo_root: Optional[str], cache_text: Optional[str]
) -> None:
    if _env_get(env, "COORDINATOR_ORIENTATION_STALENESS_OFF"):
        return
    if not cache_text:
        return

    cache_head = _extract_cache_head(cache_text)
    if not cache_head:
        out.append("\n")
        out.append(
            "── Orientation cache freshness UNVERIFIABLE — refresh: "
            f"{settings_home() / 'bin' / 'regenerate-orientation-cache'} --invoker workday-start"
            " · read: orientation.read_cache ──\n"
        )
        return

    current_sha = _sha_boot(repo_root)
    if not current_sha:
        return
    if current_sha.startswith(cache_head):
        return

    age_minutes = _cache_age_minutes(cache_text)
    grace_minutes = _orientation_staleness_grace_minutes(env)
    if age_minutes is not None and age_minutes < grace_minutes:
        drift_is_small = _head_drift_is_small_boot(env, repo_root, cache_head)
        if drift_is_small is not False:
            return

    generated_at = _extract_cache_field(cache_text, "generated_at")
    short_head = current_sha[: len(cache_head)]
    cli = settings_home() / "bin" / "regenerate-orientation-cache"
    out.append("\n")
    out.append(
        f"── Orientation cache STALE: {cache_head}→{short_head} "
        f"({with_age(generated_at)}) — refresh: {cli} --invoker workday-start"
        " · read: orientation.read_cache ──\n"
    )


def _handle_cache_present_boot(out: List[str], cache_text: Optional[str]) -> bool:
    """Report whether a cache exists; emits no bytes (the staleness banner is the only cache line, `orientation.read_cache` the on-demand read)."""
    return cache_text is not None


def _lightweight_branch(out: List[str], repo_root: Optional[str]) -> None:
    out.append("\n")
    out.append("── Orientation (lightweight — /clear) ──\n")
    branch = _branch_boot(repo_root)
    if branch:
        out.append(f"  Branch: {branch}\n")


def _scratch_size(nbytes: int) -> str:
    mb = nbytes / (1024 * 1024)
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.1f} MB"


SCRATCH_LOW_DISK_FREE_FRACTION = 0.10
SCRATCH_TRIGGER_INTERVAL_SECS = 3600
_SCRATCH_TRIGGER_STAMP = Path(".coordinator-local") / "scratch-hygiene-trigger.stamp"


def _free_fraction(repo_root: str) -> Optional[float]:
    """Free share of the volume holding ``repo_root`` (one statvfs); None when unreadable."""
    try:
        usage = shutil.disk_usage(repo_root)
    except (OSError, ValueError):
        return None
    return usage.free / usage.total if usage.total else None


def _claim_scratch_trigger(repo_root: str) -> bool:
    """True when no trigger launched within SCRATCH_TRIGGER_INTERVAL_SECS; stamps the claim."""
    stamp = Path(repo_root) / _SCRATCH_TRIGGER_STAMP
    try:
        if time.time() - stamp.stat().st_mtime < SCRATCH_TRIGGER_INTERVAL_SECS:
            return False
    except OSError:
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text("", encoding="utf-8")
    except OSError:
        return False
    return True


def _launch_scratch_hygiene(repo_root: str, params: str) -> bool:
    """Start fleet.scratch_hygiene detached, stdio disowned; False when the spawn failed."""
    argv = [str(settings_home() / "bin" / "coordinator-invoke"), "fleet.scratch_hygiene", params]
    kwargs: dict = {}
    if hasattr(os, "fork"):
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    try:
        subprocess.Popen(
            argv,
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **kwargs,
        )
    except (OSError, ValueError):
        return False
    return True


def _scratch_size_banner(out: List[str], repo_root: Optional[str], source: str = "unknown") -> None:
    """Warn, and launch fleet.scratch_hygiene in the background, when scratch is over
    SCRATCH_WARN_BYTES, its read hit the entry bound, or the volume is under
    SCRATCH_LOW_DISK_FREE_FRACTION free; silent and idle otherwise. A held repo gets the hold and its
    end in place of the remedy, and no launch.

    Both reads are bounded (read_scratch, one statvfs); at most one launch per
    SCRATCH_TRIGGER_INTERVAL_SECS.
    """
    if not repo_root:
        return
    scratch = Path(repo_root) / "scratch"
    state_scratch = Path(repo_root) / "state" / "scratch"
    read = read_scratch([scratch, state_scratch])
    free = _free_fraction(repo_root)
    low_disk = free is not None and free < SCRATCH_LOW_DISK_FREE_FRACTION
    over_size = read.bytes > SCRATCH_WARN_BYTES or read.over_entries
    if read.finished and not over_size and not low_disk:
        return
    fields = {"repo_root": str(repo_root), "cadence": "workday_complete", "apply": True}
    params = json.dumps({**fields, "trigger": f"session-start:{source}"})
    manual = json.dumps({**fields, "trigger": "manual:scratch-banner"})
    remedy = (
        f"{shlex.quote(str(settings_home() / 'bin' / 'coordinator-invoke'))} fleet.scratch_hygiene '{manual}' "
        f"(rerun until nothing deletes; keep: scratch-hold/)"
    )
    size = _scratch_size(read.bytes)
    if read.finished and over_size:
        head = f"Scratch is {size} (over 500 MB)"
    elif read.finished:
        head = f"Scratch is {size}, volume {free:.0%} free (under {SCRATCH_LOW_DISK_FREE_FRACTION:.0%})"
    elif read.over_entries:
        head = f"Scratch holds over {WALK_ENTRY_LIMIT} entries"
    else:
        head = f"Scratch read stopped at its time allowance ({read.entries} entries)"
    from coordinator_core.ops.records_off_switch import hold_text

    held = hold_text(repo_root)
    if held:
        out.append(f"── ⚠ {head} — {held}; nothing to run ──\n")
        return
    lead = "resolve"
    if (over_size or low_disk) and _claim_scratch_trigger(repo_root):
        if _launch_scratch_hygiene(str(repo_root), params):
            lead = "cleanup started in the background; to continue"
        else:
            (Path(repo_root) / _SCRATCH_TRIGGER_STAMP).unlink(missing_ok=True)
    out.append(f"── ⚠ {head} — {lead}: {remedy} ──\n")


_DELETION_NAMES_SHOWN = 5


def _first_names(names: List[str]) -> str:
    shown = ", ".join(names[:_DELETION_NAMES_SHOWN])
    more = len(names) - _DELETION_NAMES_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


def _indexed_paths(repo_root: str, wanted: set) -> Optional[set]:
    """Those of ``wanted`` the git index still holds; None when the index cannot be read."""
    from coordinator_core.git import git_index, git_state

    unmerged: set = set()
    try:
        try:
            found = git_index.locate_entries(repo_root, wanted=wanted, unmerged_out=unmerged)
            if found is None:
                found = git_index.parse_index_identity(repo_root, wanted, unmerged_out=unmerged)
        except git_index.IndexV4Unsupported:
            found = git_state.read_index(repo_root)
    except Exception:
        return None
    return wanted & (set(found) | unmerged)


def _scratch_deletions_banner(out: List[str], repo_root: Optional[str]) -> None:
    """What the deletion log says the repo must hear: entries tracked code names, deleted tracked
    files still missing, and deletions that could not be checked or logged."""
    if not repo_root:
        return
    from coordinator_core.ops import deletion_log

    rows = deletion_log.read_notices(repo_root)
    if not rows:
        return

    named: dict = {}
    unchecked: dict = {}
    unlogged: dict = {}
    for row in rows:
        path = str(row.get("path"))
        if row.get("event") == "failed" and os.path.lexists(os.path.join(repo_root, path)):
            continue
        if row.get("named_by"):
            named.setdefault(path, f"{path} ({', '.join(row['named_by'])})")
        if row.get("lookup_error") or row.get("tracked") == "unknown":
            unchecked[path] = None
        if "repo" in row:
            unlogged[path] = None

    if named:
        noun = "entry that tracked code names" if len(named) == 1 else "entries that tracked code names"
        out.append(
            f"── ⚠ Scratch cleanup deleted {len(named)} {noun}: {_first_names(list(named.values()))} — "
            f"move needed files out of scratch/. Log: {deletion_log.LOG_RELPATH} ──\n"
        )

    tracked_rows = [row for row in rows if isinstance(row.get("tracked"), list) and row["tracked"]]
    if tracked_rows:
        _tracked_deletions_line(out, repo_root, tracked_rows)

    for paths, what in ((unchecked, "checked"), (unlogged, "logged here")):
        if paths:
            noun = "deletion" if len(paths) == 1 else "deletions"
            out.append(
                f"── ⚠ Scratch cleanup: {len(paths)} {noun} could not be {what}: "
                f"{_first_names(list(paths))} ──\n"
            )


_RESTORE_PATHS_MAX = 10


def _restore_command(repo_root: str, paths: List[str]) -> str:
    """A command that brings deleted tracked ``paths`` back and touches no file still on disk."""
    # trap: git globs a pathspec, so a[1].txt would also overwrite a1.txt.
    git = ["git", "--literal-pathspecs", "-C", str(repo_root)]
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    if len(paths) <= _RESTORE_PATHS_MAX:
        return quote([*git, "restore", "--", *paths])
    tops = sorted({"state/scratch" if p.startswith("state/scratch/") else p.split("/", 1)[0] for p in paths})
    listed = quote([*git, "ls-files", "--deleted", "-z", "--", *tops])
    return f"{listed} | {quote([*git, 'restore', '--pathspec-from-file=-', '--pathspec-file-nul'])}"


def _tracked_deletions_line(out: List[str], repo_root: str, rows: List[dict]) -> None:
    def on_disk(name: str) -> bool:
        return os.path.lexists(os.path.join(repo_root, name))

    gone = {name for row in rows for name in row["tracked"] if not on_disk(name)}
    if not gone:
        return
    held = _indexed_paths(repo_root, gone)
    if held is not None:
        gone = held
    missing: dict = {}
    edited: dict = {}
    restore: dict = {}
    for row in rows:
        here = [name for name in row["tracked"] if name in gone]
        if not here:
            continue
        missing.update(dict.fromkeys(here))
        edited.update(dict.fromkeys(n for n in row.get("tracked_changed") or () if n in gone))
        # trap: restoring the whole entry would overwrite a file that has since come back.
        whole = not any(on_disk(name) for name in row["tracked"])
        restore.update(dict.fromkeys([str(row.get("path"))] if whole else here))
    if not missing:
        return
    line = f"── ⚠ Scratch cleanup deleted git-tracked files: {_first_names(list(missing))}."
    if held is not None:
        line += (
            f" The deletion is uncommitted. Restore: {_restore_command(repo_root, list(restore))} "
            "(then move them out of scratch/)."
        )
    if edited:
        line += f" Edits that git cannot restore: {_first_names(list(edited))}"
    out.append(f"{line} ──\n")


BANNER_DETAIL_ENV = "COORDINATOR_BANNER_DETAIL"
_BLOCKING_MARKERS = ("Install surface missing", "⚠ Scratch ")
_INFO_MARKERS = ("── Engine:", ": last ran ")
_HEAD_MAX = 48


def _warning_head(line: str) -> str:
    text = line.strip().strip("─").strip().lstrip("⚠").strip()
    return text.split(" — ")[0].split(": ", 1)[0][:_HEAD_MAX] if text else ""


def _collapse_banner(lines: List[str], detail: bool) -> List[str]:
    """Render collected banner legs: informational and blocking lines verbatim, other warnings as one count line.

    Fewer than two collapsible warnings pass through unchanged; `detail` (env BANNER_DETAIL_ENV) disables the collapse.
    """
    if detail:
        return lines
    collapsible = [
        i for i, ln in enumerate(lines)
        if ln.strip()
        and not any(m in ln for m in _BLOCKING_MARKERS)
        and not any(m in ln for m in _INFO_MARKERS)
    ]
    if len(collapsible) < 2:
        return lines
    dropped = set(collapsible)
    warnings = [lines[i] for i in collapsible]
    kept = [ln for i, ln in enumerate(lines) if i not in dropped and ln.strip()]
    heads = "; ".join(h for h in (_warning_head(w) for w in warnings) if h)
    summary = (
        f"⚠ {len(warnings)} session warnings ({heads}) — detail: "
        f"{BANNER_DETAIL_ENV}=1, restart\n"
    )
    return ["\n", summary, *kept]


@register_op("hooks.project_orientation")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)

    env = payload.get("env")
    if not isinstance(env, Mapping):
        env = {}

    cwd = payload.get("cwd") or ""
    if not isinstance(cwd, str):
        cwd = ""

    session_repo_root = _resolve_repo_root(env, cwd)
    state_root = _resolve_state_root(session_repo_root)
    cache = Path(state_root) / "orientation_cache.md"

    cache_text: Optional[str] = None
    try:
        if cache.is_file():
            cache_text = cache.read_text(encoding="utf-8", errors="replace")
    except Exception:
        cache_text = None

    out: List[str] = []

    source = payload.get("source")
    if not isinstance(source, str) or not source:
        source = "unknown"

    legs = (
        lambda o: _repomap_staleness_banner(o, env, session_repo_root),
        lambda o: _exec_summary_staleness_banner(o, env, session_repo_root),
        lambda o: _peer_recheck_staleness_banner(o, env, session_repo_root),
        lambda o: _harness_version_drift_banner(o, env, session_repo_root),
        lambda o: _orientation_cache_staleness_banner(o, env, session_repo_root, cache_text),
        _engine_resolution_banner,
        lambda o: _local_install_surface_banner(o, env, session_repo_root),
        lambda o: _install_currency_banner(o, env),
        lambda o: _corpus_currency_banner(o, env),
        lambda o: _newer_index_banner(o, env, session_repo_root),
        lambda o: _structural_index_banner(o, env, session_repo_root),
        lambda o: _tier_currency_banner(o, env, session_repo_root),
        lambda o: _scratch_size_banner(o, session_repo_root, source),
        lambda o: _scratch_deletions_banner(o, session_repo_root),
    )
    lines: List[str] = []
    for leg in legs:
        buf: List[str] = []
        try:
            leg(buf)
        except Exception:
            pass
        lines.extend(buf)
    out.extend(_collapse_banner(lines, _env_get(env, BANNER_DETAIL_ENV).strip() == "1"))

    try:
        if _handle_cache_present_boot(out, cache_text):
            return context_only("SessionStart", "".join(out))
    except Exception:
        pass

    try:
        _lightweight_branch(out, session_repo_root)
    except Exception:
        pass

    return context_only("SessionStart", "".join(out))
