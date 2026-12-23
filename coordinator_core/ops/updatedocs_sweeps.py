"""
coordinator_core.ops.updatedocs_sweeps — JSON-RPC "updatedocs.sweeps" operation.

Purpose: apply the `/update-docs` sweeps that WRITE — 11i (prune resolved-state
bloat from the queues), 11j (reap stale subagent-share sidecars) and 11k (derive the
docs/README Wikis table from docs/wiki). They left
`updatedocs.gates` so that op stays a read-only verdict battery; this op is the
mutating half and returns the same `{gates, rollup}` shape.

A dry run writes nothing: each sweep takes `dry_run` and words its result as pending.
A caller-substituted CLI is never run in a dry run, since it may ignore the flag.

Repo-root resolution: keyed "common_dir" in coordinator_core/op_scopes.py, so the
injected `repo_root` is the git COMMON DIR, not a worktree. The handler derives the
worktree via `main_worktree_root()` exactly as `updatedocs.gates` does.

NEGATIVE SPEC — do not "simplify" this back to using the injected root directly.
Joining a corpus onto `<worktree>/.git` yields a real-but-wrong directory: a sweep
over it reports CLEAN over an empty walk. See `updatedocs_gates` for the incident.
"""

from __future__ import annotations

import io
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session import record_homes
from coordinator_core.ops.updatedocs_gates import (
    _DETAIL_TAIL_CHARS,
    GateResult,
    GateVerdict,
    Severity,
    _resolve_cli,
    _run,
    _run_in_process,
    _settings_home,
    rollup,
)

# ---------------------------------------------------------------------------
# Sweep 11i: Prune resolved-state bloat from queues
# ---------------------------------------------------------------------------

_DEFAULT_QUEUES = (
    "state/coordinator-improvement-queue.md",
    "state/improvement-queue.md",
    "state/bug-backlog.md",
)

_YAML_QUEUE_FAMILIES = (
    ("bug-backlog", "prune-closed-bugs.py"),
    ("improvement-queue", "prune-closed-improvements.py"),
)


_WOULD_PRUNE_RE = re.compile(r"^would prune (\d+) line\(s\) from (.+)$", re.MULTILINE)
_YAML_SELECTED_RE = re.compile(r"(\d+) closed (?:bug|improvement)\(s\) selected for prune")


def _gate_queue_prune_sweep(
    repo_root: Path, settings_home: Path, overrides: dict, *, dry_run: bool = False
) -> GateResult:
    bin_dir = settings_home / "bin"
    override_cli = overrides.get("prune_cli")
    prune_cli = Path(override_cli) if override_cli else None
    queues = overrides.get("queues") or list(_DEFAULT_QUEUES)

    overall_fail = False
    total_pruned = 0
    pending_entries = 0
    unknown: list[str] = []
    lines: list[str] = []

    failures: list[str] = []
    skipped: list[str] = []
    yaml_kinds = {kind for kind, _ in _YAML_QUEUE_FAMILIES}
    existing_queues = []
    for q in queues:
        if not (repo_root / q).is_file():
            continue
        kind = Path(q).stem
        if kind in yaml_kinds and Path(record_homes.home_dir(str(repo_root), kind)).is_dir():
            skipped.append(
                f"skipped legacy {q}: superseded by YAML family {record_homes.home_rel(kind)}/ "
                f"(migrate or delete {q}; it is no longer pruned)"
            )
            continue
        existing_queues.append(q)
    lines.extend(skipped)
    any_legacy_present = bool(existing_queues) or bool(skipped)
    before_counts = {
        q: sum(1 for _ in (repo_root / q).open("r", encoding="utf-8", errors="replace"))
        for q in existing_queues
    }

    if existing_queues:
        if override_cli and dry_run:
            unknown.append(f"prune_cli override not run in a dry run: {', '.join(existing_queues)}")
        elif override_cli:
            # A caller-substituted CLI (overrides["prune_cli"]) is not
            # guaranteed to accept multiple positionals the way our own
            # prune-resolved-queue-entries.py now does — keep the original
            # one-spawn-per-queue contract for this seam rather than
            # assuming multi-arg support it may not have.
            for queue in existing_queues:
                proc = _run(prune_cli, [str(repo_root / queue)])
                if proc is None or proc.returncode != 0:
                    overall_fail = True
                    lines.append(f"prune FAILED for {queue}")
                    first_err = next(
                        (ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()), "no stderr"
                    ) if proc is not None else "could not be spawned"
                    failures.append(f"{queue}: {first_err}")
        else:
            # The default callee prunes N queue files independently in one call
            # and reports each failure on stderr, so the sweep is one in-process
            # call; only an explicit prune_cli override spawns.
            from coordinator_core.cli_entry import run_op_main

            paths = [str(repo_root / q) for q in existing_queues]
            argv = ["--dry-run", *paths] if dry_run else paths
            proc = _run_in_process(
                lambda: run_op_main("coordinator_core.ops.prune_resolved_queue_entries", argv, cwd=str(repo_root))
            )
            if dry_run:
                queue_by_path = {str(repo_root / q): q for q in existing_queues}
                for count, path in _WOULD_PRUNE_RE.findall(proc.stdout or ""):
                    total_pruned += int(count)
                    lines.append(f"would prune {count} lines from {queue_by_path.get(path, path)}")
            if proc.returncode != 0:
                overall_fail = True
                stderr_lines = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()]
                lines.extend(stderr_lines or ["prune FAILED (nonzero exit, no stderr detail)"])
                named = [q for q in existing_queues if any(q in ln or str(repo_root / q) in ln for ln in stderr_lines)]
                failures.append(
                    f"{', '.join(named or existing_queues)}: {stderr_lines[0] if stderr_lines else 'no stderr'}"
                )

    for queue in existing_queues:
        queue_path = repo_root / queue
        after = sum(1 for _ in queue_path.open("r", encoding="utf-8", errors="replace"))
        pruned = before_counts[queue] - after
        total_pruned += pruned
        if pruned:
            lines.append(f"pruned {pruned} lines from {queue}")

    any_yaml_present = False
    for kind, cli_name in _YAML_QUEUE_FAMILIES:
        family_dir = f"state/{kind}"
        dir_path = Path(record_homes.home_dir(str(repo_root), kind))
        if not dir_path.is_dir():
            continue
        any_yaml_present = True
        cli_path = _resolve_cli(bin_dir, cli_name)
        if not cli_path.is_file():
            overall_fail = True
            lines.append(f"YAML prune CLI missing for {family_dir}: {cli_path}")
            failures.append(f"{family_dir}: prune CLI missing ({cli_path})")
            continue
        # A nonzero exit (partial-archive failure) must not collapse into CLEAN:
        # fold it into overall_fail like the legacy markdown leg above.
        cli_args = ["--repo-root", str(repo_root)]
        yaml_proc = _run(cli_path, [*cli_args, "--dry-run"] if dry_run else cli_args)
        if dry_run and yaml_proc is not None and yaml_proc.returncode == 0:
            stdout = yaml_proc.stdout or ""
            selected = _YAML_SELECTED_RE.search(stdout)
            if selected:
                pending_entries += int(selected.group(1))
                lines.append(f"would archive {selected.group(1)} closed entries from {family_dir}")
            elif "nothing to prune" not in stdout:
                unknown.append(f"{family_dir}: the prune CLI did not report what is pending")
        if yaml_proc is None or yaml_proc.returncode != 0:
            overall_fail = True
            exit_desc = "could not be spawned" if yaml_proc is None else f"exit {yaml_proc.returncode}"
            lines.append(f"YAML prune FAILED for {family_dir} ({exit_desc})")
            yaml_err = next(
                (ln.strip() for ln in ((yaml_proc.stderr if yaml_proc is not None else "") or "").splitlines() if ln.strip()),
                "no stderr",
            )
            failures.append(f"{family_dir}: {exit_desc}: {yaml_err}")

    if not any_legacy_present and not any_yaml_present:
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.UNAVAILABLE,
            f"no legacy markdown queues and no YAML queue families found under {repo_root} — verify repo_root",
        )

    if overall_fail:
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.FINDING,
            "queue prune failed (must not be bypassed): " + "; ".join(failures),
            Severity.BLOCKING,
            detail={"lines": lines, "failures": failures},
        )
    if dry_run and (total_pruned or pending_entries):
        notes = "".join(f"; {note}" for note in unknown)
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.FINDING,
            f"dry run: would prune {total_pruned} resolved-state line(s) and archive "
            f"{pending_entries} closed queue entries; nothing changed{notes}",
            Severity.INFORMATIONAL,
            detail={
                "lines": lines + unknown,
                "would_prune": total_pruned,
                "would_archive": pending_entries,
            },
        )
    if unknown:
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.UNAVAILABLE,
            "dry run: cannot tell what is pending: " + "; ".join(unknown),
            detail={"lines": lines + unknown},
        )
    if total_pruned:
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.FINDING,
            f"pruned {total_pruned} resolved-state line(s)",
            Severity.INFORMATIONAL,
            detail={"lines": lines, "total_pruned": total_pruned},
        )
    if skipped:
        return GateResult(
            "11i-queue-prune-sweep",
            GateVerdict.FINDING,
            ("dry run: " if dry_run else "") + "; ".join(skipped),
            Severity.INFORMATIONAL,
            detail={"lines": lines, "skipped": skipped},
        )
    clean = "dry run: nothing to prune" if dry_run else "queue prune clean (no resolved bloat found)"
    return GateResult("11i-queue-prune-sweep", GateVerdict.CLEAN, clean)


# ---------------------------------------------------------------------------
# Sweep 11j: Reap stale subagent-share sidecars
# ---------------------------------------------------------------------------

# The reap's own count line reads "N stale subagent-share sidecar(s) reaped"; the
# leading "reaped N" form is the older shape and is still accepted.
_REAPED_RE = re.compile(r"reaped\s+(\d+)|(\d+)\s+stale subagent-share sidecar\(s\) reaped", re.IGNORECASE)


_WOULD_REAP_RE = re.compile(r"(\d+)\s+stale subagent-share sidecar\(s\) would be reaped")


def _gate_reap_stale_sidecars(
    repo_root: Path, settings_home: Path, overrides: dict, *, dry_run: bool = False
) -> GateResult:
    if overrides.get("cli") and dry_run:
        return GateResult(
            "11j-reap-stale-sidecars",
            GateVerdict.UNAVAILABLE,
            "dry run: cli override not run, so what is pending is unknown",
        )
    if overrides.get("cli"):
        cli = Path(overrides["cli"])
        if not cli.exists():
            return GateResult("11j-reap-stale-sidecars", GateVerdict.UNAVAILABLE, f"CLI not found at {cli}")
        proc = _run(cli, ["--repo-root", str(repo_root)])
        if proc is None:
            return GateResult("11j-reap-stale-sidecars", GateVerdict.UNAVAILABLE, "CLI could not be spawned")
    else:
        from coordinator_core.session.liveness import session_live
        from coordinator_core.sidecar_reap import reap_stale_sidecars

        out, err = io.StringIO(), io.StringIO()
        try:
            code = reap_stale_sidecars(str(repo_root), session_live, dry_run=dry_run, out=out, err=err)
        except Exception as exc:  # noqa: BLE001 — a crashed reap is a failed gate, not a crashed op
            code = 1
            err.write(f"{type(exc).__name__}: {exc}\n")
        proc = subprocess.CompletedProcess([], code, out.getvalue(), err.getvalue())
    if proc.returncode != 0:
        return GateResult(
            "11j-reap-stale-sidecars",
            GateVerdict.FINDING,
            f"reap failed (exit {proc.returncode}) — surface, do not skip",
            Severity.BLOCKING,
            detail={"stderr": proc.stderr[-_DETAIL_TAIL_CHARS:]},
        )
    if dry_run:
        pending = _WOULD_REAP_RE.search(proc.stdout or "")
        if pending:
            count = int(pending.group(1))
            return GateResult(
                "11j-reap-stale-sidecars",
                GateVerdict.FINDING,
                f"dry run: would reap {count} stale sidecar(s); nothing changed",
                Severity.INFORMATIONAL,
                detail={"would_reap": count},
            )
        return GateResult("11j-reap-stale-sidecars", GateVerdict.CLEAN, "dry run: no stale sidecar to reap")
    reaped_match = _REAPED_RE.search(proc.stdout or "")
    reaped = int(reaped_match.group(1) or reaped_match.group(2)) if reaped_match else 0
    if reaped:
        return GateResult(
            "11j-reap-stale-sidecars",
            GateVerdict.FINDING,
            f"reaped {reaped} stale sidecar(s)",
            Severity.INFORMATIONAL,
            detail={"reaped": reaped},
        )
    return GateResult("11j-reap-stale-sidecars", GateVerdict.CLEAN, "subagent-share sidecar reap clean (nothing stale)")


# ---------------------------------------------------------------------------
# Sweep 11k: Regenerate the docs/README "Wikis and Guides" table
# ---------------------------------------------------------------------------


def _gate_readme_wikis_table(
    repo_root: Path, settings_home: Path, overrides: dict, *, dry_run: bool = False
) -> GateResult:
    from coordinator_core.updatedocs._common import UpdatedocsTargetMissing
    from coordinator_core.updatedocs.readme_wikis import sync_readme_wikis

    try:
        result = sync_readme_wikis(repo_root, dry_run=dry_run)
    except UpdatedocsTargetMissing as exc:
        return GateResult("11k-readme-wikis-table", GateVerdict.UNAVAILABLE, str(exc))
    prefix = "dry run: " if dry_run else ""
    if result.changed:
        verb = "would rewrite" if dry_run else "rewrote"
        return GateResult(
            "11k-readme-wikis-table",
            GateVerdict.FINDING,
            f"{prefix}{verb} docs/README.md Wikis table "
            f"({result.rows} rows, +{result.added} added, -{result.dropped} dropped)",
            Severity.INFORMATIONAL,
            detail={"rows": result.rows, "added": result.added, "dropped": result.dropped},
        )
    return GateResult(
        "11k-readme-wikis-table", GateVerdict.CLEAN, f"{prefix}docs/README.md Wikis table already derived"
    )


_SWEEPS: dict[str, Callable[..., GateResult]] = {
    "11i-queue-prune-sweep": _gate_queue_prune_sweep,
    "11j-reap-stale-sidecars": _gate_reap_stale_sidecars,
    "11k-readme-wikis-table": _gate_readme_wikis_table,
}


@register_op("updatedocs.sweeps")
def _updatedocs_sweeps(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "updatedocs.sweeps" handler — applies the queue prune, the sidecar
    reap and the README Wikis table and returns {"gates": [...], "rollup": {...}}.

    Params (all optional):
        repo_root      (str) — worktree root; default: the injected common dir
                         translated through main_worktree_root(), else cwd.
        settings_home  (str) — override for $COORDINATOR_SETTINGS_HOME resolution.
        gates          (list[str]) — named sweeps to run, in the order given;
                         default: all. An unknown id, an empty list or a non-list
                         is a ValueError before any sweep runs.
        dry_run        (bool) — default false. True writes, deletes and commits
                         nothing; a pending or clean summary starts "dry run:"
                         and the reply carries "dry_run": true.
        overrides      (dict[str, dict]) — per-sweep keyword overrides keyed by
                         sweep id, for test/diagnostic use.
    """
    requested = params.get("gates")
    if requested is None:
        requested = list(_SWEEPS)
    if not isinstance(requested, list) or not requested:
        raise ValueError(
            f"updatedocs.sweeps: gates must be a non-empty list of sweep ids — known: {sorted(_SWEEPS)}"
        )
    unknown = [g for g in requested if not isinstance(g, str) or g not in _SWEEPS]
    if unknown:
        raise ValueError(f"updatedocs.sweeps: unknown gate id(s) {unknown} — known: {sorted(_SWEEPS)}")
    dry_run = bool(params.get("dry_run"))
    explicit = params.get("repo_root")
    if explicit:
        root = Path(explicit)
    elif repo_root is not None:
        root = main_worktree_root(Path(repo_root))
    else:
        root = Path.cwd()
    settings_home = _settings_home(params.get("settings_home"))
    overrides_by_gate: dict[str, dict] = params.get("overrides") or {}
    results = [
        _SWEEPS[sweep_id](root, settings_home, overrides_by_gate.get(sweep_id, {}), dry_run=dry_run)
        for sweep_id in dict.fromkeys(requested)
    ]
    reply = {
        "gates": [r.to_dict() for r in results],
        "rollup": rollup(results),
    }
    if dry_run:
        reply["dry_run"] = True
    return reply
