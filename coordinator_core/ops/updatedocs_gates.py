"""
coordinator_core.ops.updatedocs_gates — JSON-RPC "updatedocs.gates" operation.

Purpose: run the `/update-docs` gate battery (the six per-phase shell-outs formerly
known as Phases 11f / 11g / 11h / 11h2 / 11i / 11j, plus the pre-flight/threshold
probes ported from `coordinator/bin/update-docs-probes.py`) and return ONE
structured per-gate verdict array instead of six independent exit-code dialects.

Source: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-updatedocs-gates-structured-
verdicts.md (kind: proposal, from coordinator-content-repo-em; ADOPTED). The measured cost this
op removes: each of the six gates re-taught its own exit-code dialect in prose
(11h alone spent a paragraph on why exit 2 != exit 1, a rule earned after a July
2026 incident where that gate silently no-opped for a week), and severity lived on
the PHASE rather than the FINDING — 11h2 halted a whole ceremony over 49
naming-invariant orphans at a measured 0% true-positive rate, while genuinely
reader-facing link breakage was merely informational.

The verdict enum IS the fix, not a convenience wrapper around one:
  - CLEAN         — the gate ran and found nothing to report.
  - FINDING       — the gate ran and found something; severity lives on the
                     GateResult, not on which gate produced it (§ below).
  - UNAVAILABLE   — the gate could NOT run (missing CLI, missing manifest,
                     unresolvable input). "Found nothing" and "looked at
                     nothing" are different verdicts and MUST NOT collapse —
                     collapsing them is the exact July-2026 incident.
  - CONTRADICTION — the gate's own output asserts something exists (a
                     nonzero warning/count) while its headline result claims
                     CLEAN. Modeled as a value so "never report found nothing
                     when the input asserted there was something" does not
                     need re-teaching per gate (memo's example: sync-plugin-
                     wiki's "clean (161 validated, 31 missing-bundled
                     warnings)" is this trap firing unmarked).

Severity rides the FINDING (`Severity.BLOCKING` / `Severity.INFORMATIONAL`), not
the phase — this is the highest-value item in the memo and the only version that
does not require re-litigating each phase's blocking-ness by hand every time a
gate's behavior changes.

Gate coverage this dispatch (5 of the historical battery — see Deferred below):
  fresh-scaffold-probe, repomap-gate, distill-threshold (pre-flight / cadence
  probes ported from update-docs-probes.py), 11f (lens-orthogonality), 11g
  (plugin-bundled-wiki), 11h (skill-anchor-links).

This op is READ-ONLY (COMPUTE_ONLY). 11i (queue-prune-sweep) and 11j
(reap-stale-subagent-sidecars) write, so they live in `updatedocs_sweeps`
(`updatedocs.sweeps`, MUTATING); naming either in `params["gates"]` is the
unknown-gate ValueError.

Deferred, NOT wired here: 11h2 (cross-reference coverage / verify-coverage).
Its backing implementation is `coordinator_core/ops/verify_coverage.py` /
`coverage_gate.py`, explicitly out of scope for this dispatch (other sessions
were editing those files concurrently) — wiring it is a follow-up chunk, not a
gap in this op's own contract; `updatedocs.gates` runs a NAMED SUBSET of gates
via `params["gates"]`, so adding 11h2 later is additive, not a reshape.

Repo-root resolution: this op is keyed "common_dir" in
coordinator_core/op_scopes.py, so the injected `repo_root` is the git COMMON
DIR (`<worktree>/.git`), not a worktree. Every gate below reads worktree-rooted
corpora (`docs/`, `archive/specs/`, `cross-repo/archive/`), so the handler
derives the worktree via `main_worktree_root()` exactly as its keying-table
peers `memo.triage` and `distill.scope` do. `params["repo_root"]` still
overrides, and `main_worktree_root` is ergonomically widened to accept a
worktree root unchanged, so an explicit worktree-shaped param stays correct.

NEGATIVE SPEC — do not "simplify" this back to using the injected root
directly. Joining a corpus onto `<worktree>/.git` yields a path that is absent
for most gates (UNAVAILABLE, merely useless) but REAL for some, and a gate whose
corpus resolved to a real-but-wrong directory reports CLEAN over an empty walk.
That happened: `distill-threshold` returned CLEAN with total 0 against a
Coordinator-content-repo tree holding 634 files in `archive/specs/`, because it counted
`.git/archive/specs`. UNAVAILABLE-on-missing-corpus tests do NOT cover this —
they assert on a path that is absent, and this failure needs a path that exists.
`test_gates_resolve_corpora_under_the_worktree_not_the_git_dir` pins the root.

Every external CLI this op shells out to (the coordinator-content-repo-owned `bin/verify-*`,
`bin/sync-plugin-wiki`, `bin/reap-stale-subagent-sidecars` scripts) is resolved
under `--settings-home` (default: `$COORDINATOR_SETTINGS_HOME` or
`~/.agent-coordinator-settings`) and is READ-ONLY from this op's perspective —
this file never edits a coordinator-content-repo-owned path, it only invokes already-shipped
CLIs there, exactly as `update-docs-probes.py` already did for
`check-rag-state.py` / `generate-repomap.py` / `prune-resolved-queue-entries.py`.

No silent caps: `params["gates"]` selects a named subset explicitly; an unknown
gate name is a ValueError, never a silent skip.

Negative-spec: this module does NOT decide `/update-docs` control flow (whether a
BLOCKING finding halts the ceremony) — that stays the calling skill's own
responsibility, reading `rollup()["halt"]`. It does NOT define "harvest debt" —
`distill-threshold`'s fire/no-fire arithmetic is ported unchanged from
`update-docs-probes.py`, not redesigned (memo's "adjacent gap" is explicitly a
separate, unshaped workstream). It does NOT touch `verify_coverage.py` /
`coverage_gate.py` (11h2) — see Deferred above.

Spec backlink: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-updatedocs-gates-
structured-verdicts.md
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core._settings_home import default_settings_home
from coordinator_core.distill.log_store import CANONICAL_LOG_RELPATH, read_log_text
from coordinator_core.external_tool_budget import bound_for
from coordinator_core.frontmatter.schema_validate import _lint_is_sidecar_file
from coordinator_core.git.run import run_git
from coordinator_core.ipc import register_op
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.project_doctrine import read_path
from coordinator_core.updatedocs._common import UpdatedocsTargetMissing
from coordinator_core.updatedocs.directory_md import (
    COUNT_FORMAT_HINT,
    DATE_FORMAT_HINT,
    compute_directory_md_drift,
)
from coordinator_core.updatedocs.memo_prune import compute_memo_prune_candidates
from coordinator_core.updatedocs.plan_prune import compute_plan_prune_candidates
from coordinator_core.updatedocs.readme_index import compute_readme_index_drift
from coordinator_core.win_portability import no_console_creationflags


class GateVerdict(str, Enum):
    """The transport IS the fix — see module docstring. A plain integer exit
    code has no room for "looked at nothing" vs "found nothing"; this enum
    does, and CONTRADICTION gives "the gate's own evidence disagrees with its
    headline" somewhere to live besides prose."""

    CLEAN = "clean"
    FINDING = "finding"
    UNAVAILABLE = "unavailable"
    CONTRADICTION = "contradiction"


class Severity(str, Enum):
    """Attaches to a GateResult, never to a gate identity — the whole point
    of "severity rides the finding, not the phase" (memo's highest-value
    item, evidenced by 11h2's 0%-true-positive halts vs informational
    link-breakage findings)."""

    BLOCKING = "blocking"
    INFORMATIONAL = "informational"


@dataclass
class GateResult:
    """One gate's structured verdict.

    `severity` is only meaningful when `verdict` is FINDING or CONTRADICTION —
    CLEAN and UNAVAILABLE carry `severity=None` because "how bad is it" does
    not apply to "nothing was found" or "nothing could be checked".
    """

    gate_id: str
    verdict: GateVerdict
    summary: str
    severity: Optional[Severity] = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "verdict": self.verdict.value,
            "severity": self.severity.value if self.severity else None,
            "summary": self.summary,
            "detail": self.detail,
        }


def rollup(results: list[GateResult]) -> dict[str, Any]:
    """Pure function over the verdict array — no gate-by-gate special-casing.

    This is what lets a maintainer's Phase-14-style negative-spec ("do not
    re-add these eleven lines") degrade into an absence in a renderer instead
    of hand-maintained prose (memo's second bullet): the rollup only ever asks
    "what verdict, what severity", never "which gate is this".
    """
    blocking = [r.gate_id for r in results if r.severity == Severity.BLOCKING]
    informational = [r.gate_id for r in results if r.severity == Severity.INFORMATIONAL]
    unavailable = [r.gate_id for r in results if r.verdict == GateVerdict.UNAVAILABLE]
    contradiction = [r.gate_id for r in results if r.verdict == GateVerdict.CONTRADICTION]
    clean = [r.gate_id for r in results if r.verdict == GateVerdict.CLEAN]
    return {
        "halt": bool(blocking),
        "blocking": blocking,
        "informational": informational,
        "unavailable": unavailable,
        "contradiction": contradiction,
        "clean": clean,
        "gate_count": len(results),
    }


#: Ceiling on the serialized default reply, in bytes. The full per-file lists stay
#: reachable through `params["full_detail"]` or a single-gate `gates` subset.
_REPLY_BYTE_CAP = 32_768
#: Items kept per list/dict in a bounded detail; the dropped remainder is counted in `<key>_count`.
_DETAIL_SAMPLE_CAP = 10
#: Per-gate summary length kept in the bounded reply; `full_detail` leaves summaries uncut.
_SUMMARY_CHARS_CAP = 400


def _bound_detail(value: Any) -> Any:
    """Copy of a gate detail with every list/dict longer than `_DETAIL_SAMPLE_CAP`
    cut to a sample and its full length recorded beside it as `<key>_count`."""
    if isinstance(value, list):
        return [_bound_detail(v) for v in value[:_DETAIL_SAMPLE_CAP]]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, dict) and len(item) > _DETAIL_SAMPLE_CAP:
            out[key] = {k: _bound_detail(v) for k, v in list(item.items())[:_DETAIL_SAMPLE_CAP]}
            out[f"{key}_count"] = len(item)
        elif isinstance(item, list) and len(item) > _DETAIL_SAMPLE_CAP:
            out[key] = _bound_detail(item)
            out[f"{key}_count"] = len(item)
        else:
            out[key] = _bound_detail(item)
    return out


def _bounded_reply(results: list[GateResult]) -> dict[str, Any]:
    """The default reply: per-gate verdict + counts + a capped sample, never more
    than `_REPLY_BYTE_CAP` serialized bytes. Over the cap, the largest details are
    elided whole (`detail: {"elided": true}`) until the reply fits."""
    gates = []
    for r in results:
        d = r.to_dict()
        d["detail"] = _bound_detail(d["detail"])
        if len(d["summary"]) > _SUMMARY_CHARS_CAP:
            d["summary"] = d["summary"][: _SUMMARY_CHARS_CAP - 1] + "\u2026"
            d["summary_truncated"] = True
        gates.append(d)
    reply = {"gates": gates, "rollup": rollup(results), "bounded": True}
    while len(json.dumps(reply)) > _REPLY_BYTE_CAP:
        sized = [(len(json.dumps(g["detail"])), i) for i, g in enumerate(gates) if g["detail"] != {"elided": True}]
        if not sized:
            break
        gates[max(sized)[1]]["detail"] = {"elided": True}
    return reply


# log-size ceiling for the JSON-RPC
# response body; every gate function truncated stdout/stderr to the same
# literal magic number at 5+ call sites with no named rationale.
_DETAIL_TAIL_CHARS = 2000

# CLAUDE.md: "every op is held to an
# end-to-end invocation budget," but _run passed no timeout= to
# subprocess.run, so one hung external CLI could stall updatedocs.gates
# indefinitely. The per-CLI ceiling is now the named external-tool carve-out
# rather than this module's own literal; `_run`'s `timeout=` param narrows
# only — a caller passing a larger value is clamped back to the ceiling.
_CLI_SITE = "coordinator_core/ops/updatedocs_gates.py :: _run"
_GATE_CLI_BOUND_SECONDS = 10.0  # the gate CLIs cost ~0.1s cold; 100x headroom
_DEFAULT_CLI_TIMEOUT_SECONDS = min(bound_for(_CLI_SITE), _GATE_CLI_BOUND_SECONDS)


def _windows_pathext() -> tuple[str, ...]:
    """The host's own list of directly-executable suffixes, lowercased.

    Read from `PATHEXT` rather than hard-coded so a box that publishes its
    entrypoints under a non-default extension resolves them; the fallback is
    the Windows default value of that variable.

    Split on `";"`, never `os.pathsep`: `PATHEXT` is a Windows variable and is
    semicolon-delimited by definition, which `os.pathsep` only happens to equal
    WHEN ALREADY RUNNING ON WINDOWS. Off Windows `os.pathsep` is `":"`, so the
    whole value collapsed into one bogus suffix (`".com;.exe;.bat;.cmd"`) and
    no candidate ever resolved. That made every `sys.platform`-simulated
    Windows test in `test_updatedocs_gates.py` unpassable on a POSIX host --
    and simulating Windows from macOS is the entire reason those tests exist,
    Windows being first-class here. The character is identical on Windows, so
    this changes no real-Windows behaviour."""
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    return tuple(e.strip().lower() for e in raw.split(";") if e.strip().startswith("."))


def _resolve_cli(bin_dir: Path, name: str) -> Path:
    """Resolves a `bin/` entrypoint name to the file the host actually ships.

    The gate battery names its CLIs the way the authoring repo writes them —
    extensionless (`verify-skill-anchor-links`) or `.py`
    (`check-rag-state.py`). A deployed tree may publish the same entrypoint
    under a platform extension instead: on Windows the coordinator installer
    emits native forwarders (`verify-skill-anchor-links.exe`), so an
    exact-name `is_file()` test reports "CLI not found" for a CLI that is
    present.

    Candidate order follows the host's own executability rule rather than a
    per-OS name list. On Windows the `PATHEXT` forms come first — an
    extensionless file is not executable there at all, so a co-located
    extensionless script must lose to the forwarder that can actually run —
    then the name as written, the launcher-shim `.ps1`, and the source
    `.py`/extensionless forms. On POSIX the name as written wins and no
    extension is invented: `.exe` is never a candidate off Windows.

    Returns the canonical `bin_dir / name` when nothing resolves, so the
    caller's UNAVAILABLE message names the path it looked for."""
    base = name[:-3] if name.endswith(".py") else name
    candidates: list[str] = []
    if sys.platform == "win32":
        candidates.extend(base + ext for ext in _windows_pathext())
        candidates.append(name)
        candidates.append(base + ".ps1")
    else:
        candidates.append(name)
    candidates.extend((base, base + ".py"))

    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        resolved = bin_dir / candidate
        if resolved.is_file():
            return resolved
    return bin_dir / name


def _windows_exec_argv(cli_path: Path, args: list[str]) -> Optional[list[str]]:
    """Resolves the Windows-executable argv form of an extensionless CLI.
    `CreateProcess` (what `subprocess.run` uses under the hood on Windows)
    never honours a `#!` shebang line the way POSIX `execve` does — exec'ing
    `cli_path` directly there raises OSError (WinError 193 / ENOEXEC) before
    the CLI ever runs, which is exactly the gap the `.cmd`/`.ps1` launcher
    shim (`coordinator/bin/gen-launcher-shim.py`) exists to close for every
    `bin/` entrypoint. Checked in the shim's own precedence order — first
    co-located sibling that exists wins, no cascading past it even if a
    later candidate would also resolve, so the fallback to a raw shebang
    read stays a last resort rather than competing with an already-generated
    shim. Returns None (never raises) when nothing resolves; the caller
    treats that exactly like today's direct-exec OSError — UNAVAILABLE."""
    suffix = cli_path.suffix.lower()
    if suffix and cli_path.is_file():
        if suffix in _windows_pathext():
            return [str(cli_path), *args]
        if suffix == ".ps1":
            powershell = shutil.which("powershell") or shutil.which("pwsh")
            if powershell is None:
                return None
            return [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(cli_path), *args]

    cmd_sibling = Path(str(cli_path) + ".cmd")
    if cmd_sibling.is_file():
        return [str(cmd_sibling), *args]

    ps1_sibling = Path(str(cli_path) + ".ps1")
    if ps1_sibling.is_file():
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if powershell is None:
            return None
        # Mirrors gen_claude_author_launcher.smoke_launcher's own .ps1
        # invocation shape — the tree's one other site that spawns a
        # generated .ps1 launcher rather than merely rendering its text.
        return [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1_sibling), *args]

    py_sibling = Path(str(cli_path) + ".py")
    if py_sibling.is_file():
        return [sys.executable, str(py_sibling), *args]

    if cli_path.suffix:
        return None
    try:
        with cli_path.open("r", encoding="utf-8", errors="replace") as f:
            shebang = f.readline()
    except OSError:
        return None
    # A shebang naming anything other than a Python interpreter (sh/bash/
    # node/...) is not something this op can safely run in-process or via
    # sys.executable — that stays a genuine UNAVAILABLE, not an invented
    # interpreter substitution.
    if shebang.startswith("#!") and "python" in shebang.lower():
        return [sys.executable, str(cli_path), *args]
    return None


def _run(
    cli_path: Path,
    args: list[str],
    *,
    timeout: Optional[float] = None,
) -> Optional[subprocess.CompletedProcess]:
    """Run an external CLI, returning None (never raising) when it cannot even
    be spawned, OR when it hangs past `timeout` seconds — both are exactly
    what UNAVAILABLE exists to carry rather than an exception escaping the
    op (a timeout must never read as CLEAN; every call site already treats
    None as, at minimum, UNAVAILABLE — see module docstring's verdict enum).

    Interpreter selection is by file extension, never `os.access(X_OK)` —
    os.access(path, os.X_OK) is not a
    reliable executability signal cross-platform: on Windows it returns True
    for effectively any existing file, so a POSIX-only "exec directly" branch
    would fire there too and every shelled-out gate would go UNAVAILABLE; and
    on POSIX, a shell/extensionless CLI that lost its exec bit (a known
    git-on-Windows-checkout hazard) would fall into the sys.executable branch
    and hand a non-Python script to the interpreter instead of failing with a
    spawn OSError. `.py` CLIs always get the explicit `sys.executable` prefix
    (the pre-existing contract for check-rag-state.py / generate-repomap.py /
    prune-*.py); every other CLI (the extensionless coordinator-content-repo bin/ scripts)
    is exec'd directly on POSIX and relies on its own shebang, exactly as
    before this diff introduced those gates. On Windows, direct exec of an
    extensionless file cannot work at all (CreateProcess does not read
    shebangs) — see `_windows_exec_argv` for the launcher-shim-shaped
    resolution used there instead; POSIX behaviour below is unchanged.

    Deliberate isolation boundary — do not convert to an in-process import.
    Mechanism: crash containment — runs project-declared gate commands,
    which are external/third-party CLIs whose crash must not take down the
    caller. See
    state/audits/2026-08-06-self-spawn-isolation-boundary-classification.md.
    """
    return _run_reporting(cli_path, args, timeout=timeout)[0]


def _cli_argv(cli_path: Path, args: list[str]) -> Optional[list[str]]:
    """The argv that launches `cli_path` on this host, or None when no launcher resolves."""
    if cli_path.suffix == ".py":
        return [sys.executable, str(cli_path), *args]
    if sys.platform == "win32":
        return _windows_exec_argv(cli_path, args)
    return [str(cli_path), *args]


# invariant: at most one live generator per resolved repo root within this process.
_REPOMAP_HANDLES: dict[str, subprocess.Popen] = {}


def _spawn_detached_once(
    key: str, cli_path: Path, args: list[str]
) -> tuple[Optional[str], Optional[str]]:
    """Start `cli_path` detached without waiting, single-flight per `key`.

    Returns `("started" | "running", None)` or `(None, failure)` where failure is
    `"spawn error: <OSError>" | "no launcher resolved"`. `poll()` on the prior
    handle reaps it, so no zombie accumulates. The child's exit code is never
    observed. Never raises."""
    prior = _REPOMAP_HANDLES.get(key)
    if prior is not None:
        if prior.poll() is None:
            return "running", None
        del _REPOMAP_HANDLES[key]
    argv = _cli_argv(cli_path, args)
    if argv is None:
        return None, "no launcher resolved"
    extra: dict[str, Any] = dict(no_console_creationflags())
    if sys.platform != "win32":
        extra["start_new_session"] = True
    try:
        _REPOMAP_HANDLES[key] = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=extra.pop("creationflags", 0),
            **extra,
        )
    except OSError as exc:
        return None, f"spawn error: {exc}"
    return "started", None


def _run_reporting(
    cli_path: Path,
    args: list[str],
    *,
    timeout: Optional[float] = None,
) -> tuple[Optional[subprocess.CompletedProcess], Optional[str]]:
    """`_run` plus the reason it produced no process: `(proc, None)` on completion,
    else `(None, "timed out after <N>s" | "spawn error: <OSError>" | "no launcher resolved")`.
    Never raises."""
    argv = _cli_argv(cli_path, args)
    if argv is None:
        return None, "no launcher resolved"
    # Resolved at call time (not a bound default) so a test/override can
    # tighten _DEFAULT_CLI_TIMEOUT_SECONDS without needing every caller to
    # thread an explicit timeout= through. The min() is what makes the caller's
    # `timeout=` narrow-only (DR-349 § 3): applied AFTER resolution, so a gate
    # can ask for less than the ceiling and can never ask for more.
    effective_timeout = min(
        _DEFAULT_CLI_TIMEOUT_SECONDS,
        _DEFAULT_CLI_TIMEOUT_SECONDS if timeout is None else timeout,
    )
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=effective_timeout,
            **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timed out after {effective_timeout:g}s"
    except OSError as exc:
        return None, f"spawn error: {exc}"
    return proc, None


def _run_in_process(fn: Callable[[], int]) -> subprocess.CompletedProcess:
    """Run an engine entrypoint that prints to the process streams and shape its
    result like `_run`'s, so a gate's verdict code is the same for either route.

    A raise reads as exit 1 with the exception on stderr, exactly what a crashed
    child process would have reported. Redirection is process-wide: only for
    entrypoints that write to `sys.stdout`/`sys.stderr` and take no stream argument.
    """
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn()
        except Exception as exc:  # noqa: BLE001 — a crashed gate callee is a failed gate, not a crashed op
            code = 1
            err.write(f"{type(exc).__name__}: {exc}\n")
    return subprocess.CompletedProcess([], code, out.getvalue(), err.getvalue())


def _settings_home(override: Optional[str]) -> Path:
    if override:
        return Path(override)
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if env:
        return Path(env)
    return default_settings_home(Path.home())


# ---------------------------------------------------------------------------
# Gate: fresh-scaffold-probe (pre-flight, ported from update-docs-probes.py)
# ---------------------------------------------------------------------------


def _tasks_holds_markdown(repo_root: Path, tasks_dir: Path) -> bool:
    """Does `tasks/` hold any `.md`, tracked or not (ignored files included)?

    One `git ls-files` spawn answers it; a non-git tree, a failed or timed-out spawn falls back to
    the disk walk. `--others` without `--exclude-standard` keeps gitignored files in the answer,
    since `tasks/` is usually ignored ephemera and the probe asks about disk, not the index.
    """
    proc = run_git(
        ["-C", str(repo_root), "ls-files", "-z", "--cached", "--others", "--", ":(glob)tasks/**/*.md"],
        timeout=2.0,
        binary=True,
    )
    if proc.returncode != 0:
        return any(tasks_dir.rglob("*.md"))
    return bool(proc.stdout_bytes.strip(b"\0"))


def _gate_fresh_scaffold_probe(repo_root: Path, _settings: Path, _overrides: dict) -> GateResult:
    """3-axis conjunctive freshly-scaffolded-repo probe. A FINDING (not a
    CLEAN) when it fires — "the repo is too fresh to run the rest of the
    battery" is itself the thing the caller needs to act on."""
    if read_path(repo_root) is None and not (repo_root / ".git" / "HEAD").is_file():
        return GateResult(
            "fresh-scaffold-probe",
            GateVerdict.UNAVAILABLE,
            "not at a resolvable repo root",
        )

    axis1 = not (repo_root / "docs" / "DIRECTORY.md").is_file() and not (repo_root / "DIRECTORY.md").is_file()
    completed_dir = repo_root / "archive" / "completed"
    axis2 = not completed_dir.is_dir() or not any(completed_dir.iterdir())
    tasks_dir = repo_root / "tasks"
    # Conjunctive: the tasks/ probe (a git spawn) runs only when both cheap axes already hold.
    axis3 = (
        axis1 and axis2
        and (not tasks_dir.is_dir() or not _tasks_holds_markdown(repo_root, tasks_dir))
    )

    if axis1 and axis2 and axis3:
        return GateResult(
            "fresh-scaffold-probe",
            GateVerdict.FINDING,
            "freshly-scaffolded repo — no DIRECTORY.md, no completed work, no distillable tasks/ artifacts",
            severity=Severity.INFORMATIONAL,
            detail={"axis1_no_index": axis1, "axis2_no_archive": axis2, "axis3_no_tasks": axis3},
        )
    return GateResult("fresh-scaffold-probe", GateVerdict.CLEAN, "repo has real content; proceed with the pipeline")


# ---------------------------------------------------------------------------
# Gate: repomap-gate (Phase 9b)
# ---------------------------------------------------------------------------


def _gate_repomap(repo_root: Path, settings_home: Path, overrides: dict) -> GateResult:
    bin_dir = settings_home / "bin"
    rag_state = overrides.get("rag_state")
    if not rag_state:
        if overrides.get("check_rag_state_cli"):
            proc = _run(Path(overrides["check_rag_state_cli"]), [])
        else:
            from coordinator_core.ops import check_rag_state

            proc = _run_in_process(lambda: check_rag_state.main([]))
        rag_state = proc.stdout.strip() if proc and proc.returncode == 0 else "unknown"
        if not rag_state:
            rag_state = "unknown"

    if rag_state == "fresh":
        return GateResult("repomap-gate", GateVerdict.CLEAN, "repomap skipped (RAG present + fresh)")

    generate_repomap_cli = Path(overrides["generate_repomap_cli"]) if overrides.get("generate_repomap_cli") else _resolve_cli(bin_dir, "generate-repomap.py")
    if not generate_repomap_cli.is_file():
        return GateResult(
            "repomap-gate",
            GateVerdict.UNAVAILABLE,
            f"generate-repomap.py unresolvable at {generate_repomap_cli}",
        )

    state, failure = _spawn_detached_once(
        str(repo_root.resolve()), generate_repomap_cli, ["--project-root", str(repo_root)]
    )
    if state is None:
        summary = (
            f"generate-repomap.py produced no result: {failure}"
            if failure
            else "generate-repomap.py could not be spawned"
        )
        return GateResult("repomap-gate", GateVerdict.UNAVAILABLE, summary)
    phrase = "already running in background" if state == "running" else "started in background"
    return GateResult(
        "repomap-gate",
        GateVerdict.FINDING,
        f"repomap regeneration {phrase} (rag_state={rag_state})",
        severity=Severity.INFORMATIONAL,
        detail={"background_regeneration": True},
    )


# ---------------------------------------------------------------------------
# Gate: distill-threshold (Phase 13, steps 1-2)
# ---------------------------------------------------------------------------

_RUN_HEADER_RE = re.compile(r"^##\s+Run\s+(\d{4}-\d{2}-\d{2})", re.MULTILINE)
_LEGACY_ROW_DATE_RE = re.compile(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|", re.MULTILINE)


def _last_distillation_days_ago(log_path: Path, repo_root: Optional[Path] = None) -> Optional[int]:
    """Days since the newer of the log's run dates and the committed distill watermark's
    ``run_date`` (a run that harvests nothing appends no header but still promotes)."""
    from coordinator_core.run_watermark import committed_run_date

    text = read_log_text(log_path, errors="replace") or ""
    dates = _RUN_HEADER_RE.findall(text) + _LEGACY_ROW_DATE_RE.findall(text)
    wm_date = committed_run_date(repo_root, "distill") if repo_root is not None else None
    if wm_date:
        dates.append(wm_date)
    if not dates:
        return None
    latest = max(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc) for d in dates)
    delta = datetime.now(timezone.utc) - latest
    return max(delta.days, 0)


#: Scannable count at which the gate fires; the count stops here, so ``detail.total`` is a lower bound at it.
_DISTILL_THRESHOLD_TOTAL = 50


def _gate_distill_threshold(repo_root: Path, _settings: Path, overrides: dict) -> GateResult:
    from coordinator_core.distill.harvest_debt import DistillationLogMissingError, DistillationLogUnparseableError
    from coordinator_core.ops.distill_scope import scannable_count

    log_path = Path(overrides["log_path"]) if overrides.get("log_path") else repo_root / CANONICAL_LOG_RELPATH
    try:
        # The count is what distill.scope still owes past the run watermark: an absent log is its empty baseline; an unparseable one it refuses, so this gate cannot count.
        total = scannable_count(
            repo_root, log_path=str(log_path), cap=_DISTILL_THRESHOLD_TOTAL, owed_since_watermark=True
        )
    except (DistillationLogMissingError, DistillationLogUnparseableError) as exc:
        return GateResult("distill-threshold", GateVerdict.UNAVAILABLE, f"distill.scope cannot count: {exc}")
    days_ago = _last_distillation_days_ago(log_path, repo_root)

    if total >= _DISTILL_THRESHOLD_TOTAL:
        reason, fire = f"total count {total} >= {_DISTILL_THRESHOLD_TOTAL}", True
    elif days_ago is not None and days_ago > 14:
        reason, fire = f"last distillation {days_ago} days ago (> 14)", True
    elif days_ago is None and total >= 20:
        reason, fire = f"no distillation date in log and total count {total} >= 20", True
    else:
        reason = f"total count {total}, last distillation {days_ago if days_ago is not None else 'never'} days ago"
        fire = False

    detail = {"total": total, "days_ago": days_ago, "reason": reason}
    if fire:
        return GateResult(
            "distill-threshold", GateVerdict.FINDING, f"harvest threshold met — {reason}", Severity.INFORMATIONAL, detail
        )
    return GateResult("distill-threshold", GateVerdict.CLEAN, f"harvest threshold not met — {reason}", detail=detail)


# ---------------------------------------------------------------------------
# Gate 11f: Parallel-review lens-orthogonality check
# ---------------------------------------------------------------------------


def _gate_lens_orthogonality(_repo_root: Path, settings_home: Path, overrides: dict) -> GateResult:
    cli = Path(overrides["cli"]) if overrides.get("cli") else _resolve_cli(settings_home / "bin", "verify-parallel-review-lens-orthogonality")
    if not cli.exists():
        return GateResult("11f-lens-orthogonality", GateVerdict.UNAVAILABLE, f"CLI not found at {cli}")
    proc = _run(cli, [])
    if proc is None:
        return GateResult("11f-lens-orthogonality", GateVerdict.UNAVAILABLE, "CLI could not be spawned")
    if proc.returncode == 0:
        return GateResult("11f-lens-orthogonality", GateVerdict.CLEAN, "lens-domain orthogonality clean")
    return GateResult(
        "11f-lens-orthogonality",
        GateVerdict.FINDING,
        "lens-domain collision detected — rename the colliding domain or drop the reviewer from the parallel pool",
        Severity.INFORMATIONAL,
        detail={"exit_code": proc.returncode, "stdout": proc.stdout[-_DETAIL_TAIL_CHARS:]},
    )


# ---------------------------------------------------------------------------
# Gate 11g: Plugin-bundled wiki validate
# ---------------------------------------------------------------------------

_MISSING_BUNDLED_RE = re.compile(r"(\d+)\s+missing-bundled", re.IGNORECASE)
_VALIDATED_RE = re.compile(r"(\d+)\s+validated", re.IGNORECASE)


def _gate_plugin_wiki(_repo_root: Path, settings_home: Path, overrides: dict) -> GateResult:
    cli = Path(overrides["cli"]) if overrides.get("cli") else _resolve_cli(settings_home / "bin", "sync-plugin-wiki")
    if not cli.exists():
        return GateResult("11g-plugin-wiki", GateVerdict.UNAVAILABLE, f"CLI not found at {cli}")
    proc = _run(cli, [])
    if proc is None:
        return GateResult("11g-plugin-wiki", GateVerdict.UNAVAILABLE, "CLI could not be spawned")

    stdout = proc.stdout or ""
    missing_match = _MISSING_BUNDLED_RE.search(stdout)
    missing_count = int(missing_match.group(1)) if missing_match else 0
    validated_match = _VALIDATED_RE.search(stdout)
    validated_count = int(validated_match.group(1)) if validated_match else None

    if proc.returncode == 5:
        return GateResult(
            "11g-plugin-wiki",
            GateVerdict.FINDING,
            "dev-side wiki mirror exists at ~/.claude/docs/wiki/ — resolve or override COORDINATOR_OVERRIDE_WIKI_MIRROR=1",
            Severity.BLOCKING,
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    if proc.returncode == 3:
        return GateResult(
            "11g-plugin-wiki",
            GateVerdict.FINDING,
            "plugin-cited wiki page(s) absent from the bundled wiki (sync-plugin-wiki exit 3) — see detail.stdout WARN lines",
            Severity.BLOCKING,
            detail={"exit_code": 3, "stdout": stdout[-_DETAIL_TAIL_CHARS:], "missing_bundled": missing_count},
        )
    if proc.returncode != 0:
        return GateResult(
            "11g-plugin-wiki",
            GateVerdict.UNAVAILABLE,
            f"sync-plugin-wiki exited unexpectedly (exit {proc.returncode})",
            detail={"exit_code": proc.returncode, "stderr": proc.stderr[-_DETAIL_TAIL_CHARS:]},
        )

    # exit 0. Never collapse "0 missing-bundled warnings present" into CLEAN —
    # this is the memo's own worked example of the trap.
    #
    # regex-over-freetext is the sole
    # CONTRADICTION-detection mechanism and is fragile to upstream wording
    # drift (a coordinator-content-repo-owned CLI this repo does not control). The memo's
    # own worked example ("clean (161 validated, 31 missing-bundled
    # warnings)") always carries a "N validated" count on exit 0 — if that
    # shape stops matching, missing_count silently defaults to 0 and this
    # gate reports the exact CLEAN-when-not-clean trap it exists to prevent.
    # Canary: on exit 0, the "N validated" count MUST parse; if it doesn't,
    # surface UNAVAILABLE-with-parse-warning rather than trust a silent
    # zero-default into CLEAN.
    if validated_match is None:
        return GateResult(
            "11g-plugin-wiki",
            GateVerdict.UNAVAILABLE,
            "sync-plugin-wiki exited 0 but output did not match the expected "
            "'N validated' shape — parse may be stale against upstream wording",
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    if missing_count > 0:
        return GateResult(
            "11g-plugin-wiki",
            GateVerdict.CONTRADICTION,
            f"reported clean but carries {missing_count} missing-bundled warning(s) — validated={validated_count}",
            Severity.INFORMATIONAL,
            detail={"validated": validated_count, "missing_bundled": missing_count},
        )
    return GateResult(
        "11g-plugin-wiki",
        GateVerdict.CLEAN,
        f"plugin-bundled wiki clean (validated={validated_count})",
        detail={"validated": validated_count},
    )


# ---------------------------------------------------------------------------
# Gate 11h: Super-skill anchor-link check
# ---------------------------------------------------------------------------

_UNRESOLVED_RE = re.compile(r"(\d+)\s+unresolved", re.IGNORECASE)
_ANCHOR_TOTAL_RE = re.compile(r"\btotal=(\d+)|\b(\d+)\s+total\b", re.IGNORECASE)
_ANCHOR_NONE_TESTED_RE = re.compile(r"^summary:.*\bok=0\b.*\bdead=0\b", re.MULTILINE)


def _gate_skill_anchor_links(_repo_root: Path, settings_home: Path, overrides: dict) -> GateResult:
    """Never collapse exit 1 into exit 2 — "found dead anchors" and "could not
    check" are different verdicts (the incident this whole op exists to
    prevent from recurring). CLEAN needs a readable, nonzero checked total: an
    installed checker may exit 0 having checked nothing."""
    cli = Path(overrides["cli"]) if overrides.get("cli") else _resolve_cli(settings_home / "bin", "verify-skill-anchor-links")
    if not cli.exists():
        return GateResult("11h-skill-anchor-links", GateVerdict.UNAVAILABLE, f"CLI not found at {cli}")
    proc = _run(cli, [])
    if proc is None:
        return GateResult("11h-skill-anchor-links", GateVerdict.UNAVAILABLE, "CLI could not be spawned")

    stdout = proc.stdout or ""
    if proc.returncode == 2:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            "could not check anchor links — coverage you do not have, not a finding",
            detail={"stderr": proc.stderr[-_DETAIL_TAIL_CHARS:]},
        )
    if proc.returncode == 1:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.FINDING,
            "dead anchor citation(s) found — repoint, lift the section, or qualify as global",
            Severity.BLOCKING,
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    if proc.returncode != 0:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            f"unexpected exit code {proc.returncode}",
            detail={"stderr": proc.stderr[-_DETAIL_TAIL_CHARS:]},
        )

    totals = _ANCHOR_TOTAL_RE.findall(stdout)
    total = int(totals[-1][0] or totals[-1][1]) if totals else None
    if total == 0:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            "nothing was checked: verify-skill-anchor-links reported total=0",
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )

    unresolved_match = _UNRESOLVED_RE.search(stdout)
    # Same regex-brittleness concern as
    # 11g's _VALIDATED_RE (see that gate's canary comment). Unlike 11g, there
    # is no documented worked example proving "N unresolved" always appears
    # on a clean exit 0 here, so a silent-absence default to 0 is left as-is
    # (a false UNAVAILABLE on legitimately clean output would be worse) —
    # but the word "unresolved" appearing WITHOUT a parseable count is a
    # strong, unambiguous signal the wording drifted underneath the regex,
    # and that failure mode must be loud, not silent.
    if unresolved_match is None and "unresolved" in stdout.lower():
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            "verify-skill-anchor-links mentions 'unresolved' but the count "
            "did not parse — parse may be stale against upstream wording",
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    unresolved = int(unresolved_match.group(1)) if unresolved_match else 0
    if unresolved > 0:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.FINDING,
            f"anchor links clean of dead citations but {unresolved} unresolved (non-fatal, must still be surfaced)",
            Severity.INFORMATIONAL,
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    if total is None:
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            "verify-skill-anchor-links printed no readable total — cannot tell whether anything was checked",
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    if _ANCHOR_NONE_TESTED_RE.search(stdout):
        return GateResult(
            "11h-skill-anchor-links",
            GateVerdict.UNAVAILABLE,
            "nothing was checked: verify-skill-anchor-links reported ok=0 dead=0",
            detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]},
        )
    return GateResult("11h-skill-anchor-links", GateVerdict.CLEAN, "super-skill anchor links clean", detail={"stdout": stdout[-_DETAIL_TAIL_CHARS:]})


# ---------------------------------------------------------------------------
# Gates: doc-index drift and prune candidates (bucket-2 extraction)
#
# Four detectors backed by coordinator_core.updatedocs. Each compute function
# raises a typed missing-path error rather than returning an empty result, and
# each gate below converts that to UNAVAILABLE — never CLEAN. That mapping is
# the point of these four: the 2026-09-02 boundary audit found "engine
# unreachable" indistinguishable from "found nothing" at nine of ten fallback
# sites in the ceremony this file serves, and a detector that reports an absent
# corpus as "nothing to do" adds a tenth.
#
# All four are INFORMATIONAL. Drift in a doc index is not a reason to halt
# /update-docs; the audit's evidence against Phase 11h2's unconditional halt
# applies here too.
# ---------------------------------------------------------------------------


def _gate_docs_readme_index_drift(repo_root: Path, _settings: Path, _overrides: dict) -> GateResult:
    """Which docs/ artifacts are missing from, or dead in, docs/README.md."""
    try:
        drift = compute_readme_index_drift(repo_root)
    except UpdatedocsTargetMissing as exc:
        return GateResult(
            "docs-readme-index-drift",
            GateVerdict.UNAVAILABLE,
            f"cannot check: {exc.missing_path} does not exist",
            detail={"missing_path": str(exc.missing_path)},
        )

    drifted = [s for s in drift.sections if s.missing or s.dead]
    if not drifted:
        return GateResult(
            "docs-readme-index-drift",
            GateVerdict.CLEAN,
            "docs/README.md indexes every artifact and links nothing absent",
        )

    total_missing = sum(len(s.missing) for s in drifted)
    total_dead = sum(len(s.dead) for s in drifted)
    return GateResult(
        "docs-readme-index-drift",
        GateVerdict.FINDING,
        f"{len(drifted)} section(s) drifted — {total_missing} unindexed, {total_dead} dead link(s)",
        severity=Severity.INFORMATIONAL,
        detail={
            "sections": [
                {
                    "section": s.section,
                    "linked": s.linked,
                    "on_disk": s.on_disk,
                    "missing": s.missing,
                    "dead": s.dead,
                    "missing_titles": s.missing_titles,
                }
                for s in drifted
            ],
        },
    )


#: Discovery order for a repo's source index, per `source-index-maintenance.md`
#: ("default location: project root; match project convention if different").
#: Anything past these two is found by a single one-level listing of the root.
_DIRECTORY_MD_FIXED_CANDIDATES = ("DIRECTORY.md", "docs/DIRECTORY.md")


def _discover_directory_md(repo_root: Path) -> str | None:
    """Which DIRECTORY.md does THIS repo keep, as a repo-relative path?

    Negative spec: never returns a path hardcoded to one repo's layout. A
    hardcoded `coordinator_core/DIRECTORY.md` read UNAVAILABLE forever on
    every consumer of this ceremony except agent-klabauter, which is the
    silent-failure route this function exists to close.

    Cost: at most two `is_file` probes plus one non-recursive listing of the
    repo root — no walk, no spawn.
    """
    for rel in _DIRECTORY_MD_FIXED_CANDIDATES:
        if (repo_root / rel).is_file():
            return rel
    try:
        children = sorted(p.name for p in repo_root.iterdir() if p.is_dir())
    except OSError:
        return None
    for name in children:
        if name.startswith("."):
            continue
        if (repo_root / name / "DIRECTORY.md").is_file():
            return f"{name}/DIRECTORY.md"
    return None


def _gate_directory_md_staleness(repo_root: Path, _settings: Path, overrides: dict) -> GateResult:
    """Do a DIRECTORY.md's asserted counts and refresh date still match disk?

    `overrides["directory_md"]` pins which DIRECTORY.md to check; absent an
    override the path is discovered from the repo under inspection
    (`_discover_directory_md`), never assumed. Repos disagree about where the
    index lives — root, `docs/`, or a package directory — and a gate that
    named one layout reports UNAVAILABLE forever on every other.
    """
    rel = overrides.get("directory_md") or _discover_directory_md(repo_root)
    if rel is None:
        missing = repo_root / _DIRECTORY_MD_FIXED_CANDIDATES[0]
        return GateResult(
            "directory-md-staleness",
            GateVerdict.UNAVAILABLE,
            f"cannot check: no DIRECTORY.md found at the repo root, under docs/, "
            f"or in any top-level directory of {repo_root}",
            detail={"missing_path": str(missing)},
        )
    target = repo_root / rel
    try:
        drift = compute_directory_md_drift(target)
    except UpdatedocsTargetMissing as exc:
        return GateResult(
            "directory-md-staleness",
            GateVerdict.UNAVAILABLE,
            f"cannot check: {exc.missing_path} does not exist",
            detail={"missing_path": str(exc.missing_path)},
        )

    mismatched = [c for c in drift.count_claims if not c.matches]
    detail = {
        "directory_md": rel,
        "refreshed_on": drift.refreshed_on.isoformat() if drift.refreshed_on else None,
        "age_days": drift.age_days,
        "mismatched_counts": [
            {"claim_site": c.claim_site, "asserted": c.asserted, "actual": c.actual}
            for c in mismatched
        ],
    }

    reasons = []
    if drift.refreshed_on is None:
        # Not the same as "refreshed today" — an unparseable date means the
        # document's own freshness claim could not be read, which is a finding
        # about the document, not a clean bill of health.
        reasons.append(f"no readable `Last refreshed:` date; {DATE_FORMAT_HINT}")
        detail["date_format_hint"] = DATE_FORMAT_HINT
    if not drift.count_claims:
        # No checkable count: silence would read as a clean bill of health.
        reasons.append(f"no count assertion found; {COUNT_FORMAT_HINT}")
        detail["format_hint"] = COUNT_FORMAT_HINT
    if mismatched:
        reasons.append(f"{len(mismatched)} count claim(s) disagree with disk")

    if not reasons:
        return GateResult(
            "directory-md-staleness",
            GateVerdict.CLEAN,
            f"{rel} is internally consistent with disk",
            detail=detail,
        )
    return GateResult(
        "directory-md-staleness",
        GateVerdict.FINDING,
        f"{rel}: " + "; ".join(reasons),
        severity=Severity.INFORMATIONAL,
        detail=detail,
    )


def _prune_gate(
    gate_id: str,
    compute_fn: Callable[..., Any],
    repo_root: Path,
    overrides: dict,
) -> GateResult:
    """Shared body for the two prune gates below.

    Both predicates now emit the identical `prunable`/`retained`/
    `indeterminate` list[str] shape (Kira's finding 1/2 unification), so the
    two `_gate_*` functions differed only in gate id, compute function, and
    one CLEAN message string. This is the table that difference collapses to;
    `_gate_plans_prune_candidates` / `_gate_archive_memo_prune_candidates`
    below close over it with their own name and compute function.
    """
    kwargs = {}
    if "age_days" in overrides:
        kwargs["age_days"] = overrides["age_days"]
    try:
        result = compute_fn(repo_root, **kwargs)
    except UpdatedocsTargetMissing as exc:
        return GateResult(
            gate_id,
            GateVerdict.UNAVAILABLE,
            f"cannot check: {exc.missing_path} does not exist",
            detail={"missing_path": str(exc.missing_path)},
        )

    # A sidecar (`<plan>.premise-check.md`) carries no plan status, so the predicate
    # would file it as indeterminate; it is not a candidate of its own corpus.
    prunable = [p for p in result.prunable if not _lint_is_sidecar_file(p)]
    indeterminate = [p for p in result.indeterminate if not _lint_is_sidecar_file(p)]
    retained = [p for p in result.retained if not _lint_is_sidecar_file(p)]
    detail = {
        "prunable": prunable,
        "indeterminate": indeterminate,
        "retained_count": len(retained),
    }
    if not prunable and not indeterminate:
        return GateResult(
            gate_id,
            GateVerdict.CLEAN,
            f"no candidate is prune-eligible ({len(retained)} retained)",
            detail=detail,
        )
    return GateResult(
        gate_id,
        GateVerdict.FINDING,
        f"{len(prunable)} prune candidate(s), {len(indeterminate)} indeterminate",
        severity=Severity.INFORMATIONAL,
        detail=detail,
    )


def _gate_plans_prune_candidates(repo_root: Path, _settings: Path, overrides: dict) -> GateResult:
    """Which docs/plans/ entries satisfy all three ripeness-safety legs.

    Prunes nothing: the disposal decision stays with the ceremony and its
    existing guards.
    """
    return _prune_gate(
        "plans-prune-candidates", compute_plan_prune_candidates, repo_root, overrides
    )


def _gate_archive_memo_prune_candidates(repo_root: Path, _settings: Path, overrides: dict) -> GateResult:
    """Which cross-repo/archive memos satisfy the prune predicate.

    Zero prunable is a legitimate, expected answer on a young archive — which
    is exactly why an absent archive directory must reach the caller as
    UNAVAILABLE and not as this gate's CLEAN.
    """
    return _prune_gate(
        "archive-memo-prune-candidates", compute_memo_prune_candidates, repo_root, overrides
    )


# ---------------------------------------------------------------------------
# Battery registry
# ---------------------------------------------------------------------------

_GateFn = Callable[[Path, Path, dict], GateResult]

_GATES: dict[str, _GateFn] = {
    "fresh-scaffold-probe": _gate_fresh_scaffold_probe,
    "repomap-gate": _gate_repomap,
    "distill-threshold": _gate_distill_threshold,
    "11f-lens-orthogonality": _gate_lens_orthogonality,
    "11g-plugin-wiki": _gate_plugin_wiki,
    "11h-skill-anchor-links": _gate_skill_anchor_links,
    "docs-readme-index-drift": _gate_docs_readme_index_drift,
    "directory-md-staleness": _gate_directory_md_staleness,
    "plans-prune-candidates": _gate_plans_prune_candidates,
    "archive-memo-prune-candidates": _gate_archive_memo_prune_candidates,
}
"""Deferred, deliberately absent: 11h2 (cross-reference coverage) — its backing
`verify_coverage.py` / `coverage_gate.py` was out of scope for this dispatch.
Adding it later is additive (a new key here), not a reshape of this table."""


def _run_gate(gate_id: str, root: Path, settings_home: Path, overrides: dict) -> GateResult:
    """Run one gate; a gate that raises is UNAVAILABLE, never an op-level error.

    An escaping exception would turn the whole reply into a JSON-RPC error
    envelope with no `result` key, discarding every other gate's verdict.
    """
    try:
        return _GATES[gate_id](root, settings_home, overrides)
    except Exception as exc:  # noqa: BLE001 — one crashed gate must not erase the battery's verdicts
        return GateResult(
            gate_id,
            GateVerdict.UNAVAILABLE,
            f"gate raised {type(exc).__name__}: {exc}",
            detail={"exception": type(exc).__name__},
        )


@register_op("updatedocs.gates")
def _updatedocs_gates(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "updatedocs.gates" handler — runs the named gate subset and
    returns {"gates": [...], "rollup": {...}}.

    Params (all optional):
        repo_root      (str) — repo root to scope gates against; default cwd.
                         Explicit param, NOT the injected `_origin_worktree`
                         (this op is registered scope="none" — see module
                         docstring).
        settings_home  (str) — override for $COORDINATOR_SETTINGS_HOME
                         resolution (external coordinator-content-repo CLI location).
        gates          (list[str]) — named subset to run; default: all gates
                         in the registry. An unknown name is a ValueError,
                         never a silent skip (no silent caps).
        overrides      (dict[str, dict]) — per-gate keyword overrides (CLI
                         paths, injected states) for test/diagnostic use,
                         keyed by gate_id — mirrors update-docs-probes.py's
                         existing --*-cli override flags.
        full_detail    (bool) — default false: each gate's detail is a bounded
                         sample with `<key>_count` totals and the whole reply
                         stays under `_REPLY_BYTE_CAP`. True returns every list.
        blocked_by     (list[str]) — handoff paths (repo-relative or absolute);
                         the reply gains `blocked_by`: {path: reply} from ONE
                         corpus pass of `blocked_by_dependents_many`, each reply
                         carrying a tri-state `state`.
    """
    # Injected `repo_root` is the git COMMON DIR (op_scopes: "common_dir"), and every
    # gate reads worktree-rooted corpora — see the module docstring's negative spec.
    # Only the injected value is translated: an explicit params["repo_root"] is already
    # worktree-shaped by contract, and main_worktree_root() REFUSES a non-git path
    # rather than guessing, so applying it there would turn a diagnostic call against a
    # plain directory into an uncaught ValueError instead of running the gates.
    explicit = params.get("repo_root")
    if explicit:
        root = Path(explicit)
        if not root.is_dir():
            raise UpdatedocsTargetMissing(root)
    elif repo_root is not None:
        root = main_worktree_root(Path(repo_root))
    else:
        root = Path.cwd()
    settings_home = _settings_home(params.get("settings_home"))
    requested = params.get("gates") or list(_GATES.keys())
    unknown = [g for g in requested if g not in _GATES]
    if unknown:
        raise ValueError(f"updatedocs.gates: unknown gate id(s) {unknown} — known: {sorted(_GATES)}")

    overrides_by_gate: dict[str, dict] = params.get("overrides") or {}
    results: list[GateResult] = []
    for gate_id in requested:
        results.append(_run_gate(gate_id, root, settings_home, overrides_by_gate.get(gate_id, {})))

    reply = (
        {"gates": [r.to_dict() for r in results], "rollup": rollup(results), "bounded": False}
        if params.get("full_detail")
        else _bounded_reply(results)
    )
    candidates = params.get("blocked_by")
    if candidates:
        reply["blocked_by"] = _blocked_by_batch(root, candidates)
    return reply


def _blocked_by_batch(root: Path, candidates: list[str]) -> dict[str, dict]:
    """One `blocked_by_dependents_many` pass over `candidates`, keyed by the path as given."""
    from coordinator_core.ops.handoff_children import blocked_by_dependents_many

    keyed = {c: (Path(c) if Path(c).is_absolute() else root / c) for c in candidates}
    replies = blocked_by_dependents_many(list(keyed.values()), root)
    return {c: replies[str(p)] for c, p in keyed.items()}
