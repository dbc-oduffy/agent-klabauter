"""coordinator_core.merge_assemble — the compute-only READ-ONLY half of the
`merge-assemble` computed skill: `brief()` returns the ORDERED directive list
over the existing merge CLIs `merging-to-main/SKILL.md` currently hand-
sequences (`merge-recovery-and-tag-cut` resolve-tag-prefix/cut-tag,
`merge-gate-and-pr` pr-body, `check-no-illegal-paths`,
`orphan-branch-sweep`, plus the node
ceremony hard-gate) alongside the computed decision fields this module
derives itself: `branch_state` (the clean/needs-recovery/diverged
trichotomy), a version-bump PROPOSAL, and a `gate_verdicts` scaffold `apply()`
fills in as each gate actually runs.

`brief()` never mutates — every action is returned as a `directives[]` entry
naming an existing atomic CLI; `merge_assemble.apply` (the mutating half)
recomputes this brief in-process and dispatches through
`coordinator_core.contract.apply_base`'s shared directive-execution engine.

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: coordinator-content-repo:pln-b4-baton-branch-lifecycle-comp-780d48, chunk C6

`brief()` routes every construction through the shipped
`coordinator_core.contract.decision_object.envelope.build_envelope` /
`.judgment.build_judgment_point`/`build_disposition` constructors — matching
`baton_assemble`'s and `orient-assemble brief`'s shape (Review: code-reviewer —
Finding 1; this module used to hand-roll a divergent 6-key decision object
missing `artifact`/`preflight`/`decisions`/`narration`/`next_move`
outright). The four ad-hoc top-level keys the old shape carried now live in
their canonical envelope homes: `branch_state`/`release_tag_cut`/
`version_bump` (the merge target's computed state) moved into `artifact`;
`gate_verdicts` moved into `gates` — a relocation, not a redesign; every
value is preserved verbatim.

Negative-spec:
    - Do NOT re-derive the directive-dependency ordering, judgment-gating,
      session-identity propagation, or scoped-commit machinery here — that
      is `coordinator_core.contract.apply_base`'s job; this module only
      COMPUTES the decision object `apply_base`'s generic engine consumes.
    - Do NOT special-case merge's real divergence from `pickup_assemble`'s
      shape at this module's own call site (the DR-092 anti-pattern) — feed
      it back into `apply_base`'s own parameters instead (see that module's
      docstring, "PROVISIONAL through W3").
    - Do NOT hand-roll a parallel 8-key envelope or judgment-point dict
      literal — route every construction through
      `decision_object.envelope.build_envelope` / `.judgment.
      build_judgment_point`/`build_disposition`, matching every sibling
      assembler in this baton.
"""
from __future__ import annotations

import dataclasses
import os

from coordinator_core.git.run import REMOTE_BUDGET_SECS
from coordinator_core.release_tag_prefix import TagPrefixError, read_tag_prefix, tag_stem
import re
import subprocess
from pathlib import Path
from typing import Any, Optional


EXIT_OK = 0
EXIT_BUSINESS_FAIL = 1
EXIT_USAGE = 2
EXIT_TRANSPORT_FAIL = 3

BRANCH_STATE_CLEAN = "clean"
BRANCH_STATE_NEEDS_RECOVERY = "needs-recovery"
BRANCH_STATE_DIVERGED = "diverged"

NODE_CEREMONY_TEST_RELPATH = ("tests", "plugin-ecosystem", "run.js")

def node_ceremony_gate_entrypoint(plugin_root: Path) -> Path:
    """Resolves `NODE_CEREMONY_TEST_RELPATH` against the agent-coordinator
    plugin CONTENT root (the `coordinator/` dir of a DoE clone), never the
    merging repo: the plugin-ecosystem contract suite ships with the plugin."""
    return plugin_root.joinpath(*NODE_CEREMONY_TEST_RELPATH)


#: Every name one engine installs under: the d0 plugin-root lookup treats them as one engine.
ENGINE_NAME_ALIASES = ("agent-klabauter", "claude-klabauter", "agent-klabauter")


def engine_alias_plugin_root(config_dir: Path) -> Optional[str]:
    """The plugin content root (the dir holding `snippets/`) of an install made under any
    `ENGINE_NAME_ALIASES` name, found as `<config_dir>/plugins/<name>` or an
    `installed_plugins.json` key `<name>@...`; `None` when no such install has content.
    Never raises."""
    import json  # noqa: PLC0415

    def _content(base: Path) -> Optional[str]:
        for candidate in (base / "coordinator", base):
            if (candidate / "snippets").is_dir():
                return str(candidate)
        return None

    plugins = config_dir / "plugins"
    for name in ENGINE_NAME_ALIASES:
        found = _content(plugins / name)
        if found:
            return found
    try:
        registry = json.loads((plugins / "installed_plugins.json").read_text(encoding="utf-8"))
        entries = registry.get("plugins", {}) if isinstance(registry, dict) else {}
    except (OSError, ValueError):
        return None
    for key, installs in entries.items():
        if not isinstance(installs, list) or key.partition("@")[0] not in ENGINE_NAME_ALIASES:
            continue
        for install in installs:
            install_path = install.get("installPath") if isinstance(install, dict) else None
            found = _content(Path(install_path)) if install_path else None
            if found:
                return found
    return None


def portability_sweep_entrypoint() -> Path:
    """Resolves `coordinator/bin/portability-sweep.py` from this module's own
    location (D5 fix). The script has never existed in this repo's history
    (confirmed via `git log --all -- coordinator/bin/portability-sweep.py`)
    — presence is checked so an absent producer can be reported as an
    explicit `unavailable` gate verdict rather than surfacing as a
    `RuntimeError` from `_dispatch_in_process` that reads identically to any other
    dispatch failure (D5's defect: a missing producer currently reads as a
    clean sweep once a caller stops treating "exited 2" as fatal).

    `coordinator/bin/` is resolved from the engine clone through the one seam
    that computes it (`merge_assemble.apply` resolves through the same call) —
    `portability-sweep.py` is a producer this agent-klabauter install ships (or doesn't),
    never a path inside the target repo `repo_root` names (unlike
    `NODE_CEREMONY_TEST_RELPATH`).

    Resolved HERE rather than at module scope. This is the package's only
    consumer of the seam, and binding it at import pulled
    `ceremony_common.cli_dispatch` into the import closure of
    `merge_assemble.cli` — the leaf the warm route imports per invocation, and
    the closure `test_runtime_import_closure_excludes_heavy_modules` exists to
    keep thin. One call per invocation of a function nothing calls on the hot
    path is not a cost worth a module-scope constant."""
    from coordinator_core.ceremony_common.cli_dispatch import (  # noqa: PLC0415
        resolve_cli_script_root,
    )

    return resolve_cli_script_root() / "portability-sweep.py"


class _TransportFailure(Exception):
    pass


def _run_git(
    args: list[str], cwd: Path, *, timeout: Optional[float] = None, env: Optional[dict] = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def resolve_repo_root(start: Optional[Path] = None) -> Optional[Path]:
    cwd = start or Path.cwd()
    from coordinator_core.git.repo_root import show_toplevel  # noqa: PLC0415

    top = show_toplevel(str(cwd))
    return Path(top) if top else None


def compute_branch_state(repo_root: Path) -> str:
    try:
        proc = _run_git(["rev-list", "--left-right", "--count", "origin/main...HEAD"], repo_root)
    except (OSError, subprocess.SubprocessError):
        return BRANCH_STATE_DIVERGED
    if proc.returncode != 0:
        return BRANCH_STATE_DIVERGED
    parts = proc.stdout.split()
    if len(parts) != 2:
        return BRANCH_STATE_DIVERGED
    try:
        behind, ahead = int(parts[0]), int(parts[1])
    except ValueError:
        return BRANCH_STATE_DIVERGED
    if behind == 0 and ahead == 0:
        return BRANCH_STATE_CLEAN
    if behind > 0:
        return BRANCH_STATE_NEEDS_RECOVERY
    return BRANCH_STATE_DIVERGED



_SEMVER_TAG = re.compile(r"^(.*?)(\d+)\.(\d+)\.(\d+)$")


def parse_ls_remote_tags(stdout: str) -> set[str]:
    """Tag names from `git ls-remote --tags` output (peeled `^{}` lines folded in)."""
    names: set[str] = set()
    for line in stdout.splitlines():
        _, _, ref = line.partition("\t")
        ref = ref.strip()
        if ref.startswith("refs/tags/"):
            names.add(ref[len("refs/tags/"):].removesuffix("^{}"))
    return names


def next_free_patch_tag(tag: str, taken: set[str]) -> Optional[str]:
    """First `X.Y.(Z+n)` for n >= 1 not in `taken`; `None` when `tag` is not
    `<prefix>X.Y.Z`. A gap is honoured: taken {Z, Z+2} yields Z+1."""
    m = _SEMVER_TAG.match(tag)
    if not m:
        return None
    prefix, major, minor, patch = m.group(1), m.group(2), m.group(3), int(m.group(4))
    candidate = f"{prefix}{major}.{minor}.{patch + 1}"
    while candidate in taken:
        patch += 1
        candidate = f"{prefix}{major}.{minor}.{patch + 1}"
    return candidate


def origin_tag_names(repo_root: Path) -> set[str]:
    """One batched `git ls-remote --tags origin` — the only way to see tags a
    peer pushed that this clone has not fetched; no per-tag spawns. Empty set
    when origin is unreachable (the proposal then rests on local tags)."""
    try:
        proc = _run_git(
            ["ls-remote", "--tags", "origin"],
            repo_root,
            timeout=REMOTE_BUDGET_SECS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return parse_ls_remote_tags(proc.stdout) if proc.returncode == 0 else set()


def compute_version_bump_proposal(
    repo_root: Path, *, tag_prefix: str = "v", taken_out: Optional[set[str]] = None
) -> dict[str, Any]:
    """Computes a PROPOSAL only (judgment residue `version_bump_final` is
    what the EM/PM confirms the final number on — see negative-spec in the
    module docstring: this function never claims to pick the real number).
    Reads the latest local `<tag_prefix>X.Y.Z` tag (`git tag --list
    '<prefix>*' --sort=-v:refname`, first line) and proposes the next patch
    tag that is free both locally and on origin; `current`/`proposed` are both
    `None` when no matching tag exists yet (first release). When the repo
    declares a version (`_declared_package_version`) it is named under
    `declared`, and when it is ahead of the latest tag and free it is the
    proposal (`bump: "declared"`) instead of a patch bump. A caller passing
    `taken_out` receives the taken-tag set the proposal was computed against."""
    try:
        proc = _run_git(["tag", "--list", f"{tag_prefix}*", "--sort=-v:refname"], repo_root)
    except (OSError, subprocess.SubprocessError):
        return {"current": None, "proposed": None, "bump": "patch"}
    if proc.returncode != 0:
        return {"current": None, "proposed": None, "bump": "patch"}
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return _first_tag_of_series(repo_root, tag_prefix, taken_out)
    current = lines[0]
    if _parse_version_tag(current, tag_prefix) is None:
        return {"current": current, "proposed": None, "bump": "patch"}
    taken = set(lines) | origin_tag_names(repo_root)
    if taken_out is not None:
        taken_out |= taken
    declared = _declared_package_version(repo_root)
    result: dict[str, Any] = {"current": current, "bump": "patch"}
    if declared is not None:
        result["declared"] = declared
        declared_tag = f"{tag_prefix}{declared}"
        declared_parts = _parse_version_tag(declared_tag, tag_prefix)
        current_parts = _parse_version_tag(current, tag_prefix)
        if (
            declared_parts is not None
            and current_parts is not None
            and declared_parts > current_parts
            and declared_tag not in taken
        ):
            return {**result, "proposed": declared_tag, "bump": "declared"}
    result["proposed"] = next_free_patch_tag(current, taken)
    return result


def _first_tag_of_series(
    repo_root: Path, stem: str, taken_out: Optional[set[str]]
) -> dict[str, Any]:
    """The proposal for a series with no tag yet: the version the bundle
    manifest declares when `<stem><declared>` is not on origin, else none."""
    none_yet: dict[str, Any] = {"current": None, "proposed": None, "bump": "patch"}
    declared = _declared_bundle_version(repo_root)
    if declared is None:
        return none_yet
    declared_tag = f"{stem}{declared}"
    if _parse_version_tag(declared_tag, stem) is None:
        return none_yet
    taken = origin_tag_names(repo_root)
    if taken_out is not None:
        taken_out |= taken
    if declared_tag in taken:
        return none_yet
    return {"current": None, "declared": declared, "proposed": declared_tag, "bump": "declared"}


def _declared_bundle_version(repo_root: Path) -> Optional[str]:
    """`plugin.json` version of the agent-coordinator
    bundle under `repo_root`; `None` when the repo holds no such bundle."""
    import contextlib  # noqa: PLC0415
    import io  # noqa: PLC0415

    from coordinator_core.ops import check_version_consistency as cvc  # noqa: PLC0415

    try:
        with contextlib.redirect_stderr(io.StringIO()):
            surfaces = cvc.locate_surfaces(str(repo_root))
            if surfaces is None:
                return None
            version = cvc._extract_json_version(surfaces["plugin_json"])
    except (OSError, ValueError, cvc._GateFailure):
        return None
    return version or None


def _declared_package_version(repo_root: Path) -> Optional[str]:
    """The version the repo declares for itself: `pyproject.toml`
    `[project].version`, else `package.json` `version`. `None` when neither
    file yields a plain `X.Y.Z` string. File reads only, no spawn."""
    import json  # noqa: PLC0415
    import tomllib  # noqa: PLC0415

    candidates = (
        ("pyproject.toml", lambda raw: tomllib.loads(raw).get("project", {}).get("version")),
        ("package.json", lambda raw: json.loads(raw).get("version")),
    )
    for name, extract in candidates:
        try:
            value = extract((repo_root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, str) and _parse_version_tag(f"v{value}", "v") is not None:
            return value
    return None


def _parse_version_tag(value: str, tag_prefix: str) -> Optional[tuple[int, int, int]]:
    if not value or not value.startswith(tag_prefix):
        return None
    body = value[len(tag_prefix):]
    segments = body.split(".")
    if len(segments) != 3 or not all(seg.isascii() and seg.isdigit() for seg in segments):
        return None
    return tuple(int(seg) for seg in segments)  # type: ignore[return-value]


_VERSION_BUMP_FINAL_BARE_DECLINE = ("decline",)

_VERSION_BUMP_FINAL_BUMPS = ("patch", "minor")

VERSION_BUMP_FINAL_DISPOSITIONS = ("confirmed", "override", *_VERSION_BUMP_FINAL_BUMPS, "decline")


def _accepted_values_text() -> str:
    return (
        "accepted values: "
        + ", ".join(f'"{v}"' for v in VERSION_BUMP_FINAL_DISPOSITIONS)
        + " (override takes a value of the form <tag_prefix>MAJOR.MINOR.PATCH)"
    )


def normalize_decisions(decisions: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Normalizes a bare-string `version_bump_final` decisions entry into
    the mapping shape `disposition_resolves_directive` requires — done in
    exactly ONE place so `brief()` and `apply()` can never disagree about
    what a decisions map means: `apply()` recomputes `brief()` in-process
    and then hands the SAME normalized map to `execute_directives`, so both
    halves must read this function's output, never re-derive their own.
    Idempotent — an already-mapping entry (or any other entry shape) is
    returned unchanged. `None`/empty input normalizes to `{}`.

    Two bare-string shapes are distinguished (C2,
    docs/plans/2026-09-06-declined-judgment-answer-is-not-silence.md): a
    string matching a declared non-version disposition value on the point
    (`_VERSION_BUMP_FINAL_BARE_DECLINE`, e.g. `"decline"`) normalizes
    to `{"disposition": "decline"}` — a plain disposition, not an override.
    Any OTHER bare string (the sender's shape 2, e.g.
    `{"version_bump_final": "v0.16.0"}`) still normalizes to
    `{"disposition": "override", "value": "v0.16.0"}`, exactly as before —
    that path, and `_resolve_version_override`'s fail-loud on a malformed
    override, are unchanged.

    NOT a uniform copy contract: either string-entry branch returns a
    shallow copy (`dict(decisions)`), but the already-normalized-dict
    branch returns the SAME object reference as `decisions` — callers must
    not rely on the return value being a distinct object from the input.
    (Review: code-reviewer — Finding: aliasing asymmetry between branches.)
    """
    if not decisions:
        return {}
    entry = decisions.get("version_bump_final")
    if isinstance(entry, str):
        normalized = dict(decisions)
        if entry in _VERSION_BUMP_FINAL_BARE_DECLINE or entry in _VERSION_BUMP_FINAL_BUMPS:
            normalized["version_bump_final"] = {"disposition": entry}
        else:
            normalized["version_bump_final"] = {"disposition": "override", "value": entry}
        return normalized
    return decisions


def _resolve_version_override(
    decisions: dict[str, Any], tag_prefix: str
) -> tuple[Optional[str], Optional[str]]:
    entry = (decisions or {}).get("version_bump_final")
    if not isinstance(entry, dict) or entry.get("disposition") != "override":
        return None, None
    value = entry.get("value")
    parsed = _parse_version_tag(value, tag_prefix) if isinstance(value, str) else None
    if parsed is None:
        return None, (
            f"version_bump_final override {value!r} does not match "
            f"the required {tag_prefix}MAJOR.MINOR.PATCH shape; {_accepted_values_text()}"
        )
    major, minor, patch = parsed
    return f"{tag_prefix}{major}.{minor}.{patch}", None


def _unrecognized_disposition_error(decisions: dict[str, Any]) -> Optional[str]:
    entry = (decisions or {}).get("version_bump_final")
    if not isinstance(entry, dict):
        return None
    disposition = entry.get("disposition")
    if disposition in VERSION_BUMP_FINAL_DISPOSITIONS:
        return None
    return (
        f"version_bump_final disposition {disposition!r} is not recognized; "
        f"{_accepted_values_text()}"
    )


def _resolve_bump_disposition_tag(
    decisions: dict[str, Any],
    version_bump: dict[str, Any],
    taken: set[str],
    tag_prefix: str,
) -> tuple[Optional[str], Optional[str]]:
    """The tag a `patch`/`minor` disposition cuts, or a named reason and no tag."""
    entry = (decisions or {}).get("version_bump_final")
    if not isinstance(entry, dict) or entry.get("disposition") not in _VERSION_BUMP_FINAL_BUMPS:
        return None, None
    disposition = entry["disposition"]
    current = version_bump.get("current")
    parsed = _parse_version_tag(current, tag_prefix) if isinstance(current, str) else None
    if parsed is None:
        return None, (
            f"version_bump_final {disposition!r} needs a latest {tag_prefix}MAJOR.MINOR.PATCH "
            "tag to bump from, and none exists; supply "
            f"{{\"disposition\": \"override\", \"value\": \"{tag_prefix}MAJOR.MINOR.PATCH\"}}"
        )
    major, minor, _patch = parsed
    if disposition == "patch":
        patch_tag = next_free_patch_tag(current, taken)
        if patch_tag is None:
            return None, f"version_bump_final \"patch\" found no free patch tag after {current}; supply an explicit override"
        return patch_tag, None
    minor_tag = f"{tag_prefix}{major}.{minor + 1}.0"
    if minor_tag in taken:
        return None, (
            f"version_bump_final \"minor\" would cut {minor_tag}, which is already taken; "
            "supply an explicit override or choose \"patch\""
        )
    return minor_tag, None


GATE_DIRECTIVE_IDS: dict[str, str] = {
    "portability_sweep": "d5",
    "check_no_illegal_paths": "d6",
}


def build_gate_verdicts_scaffold() -> dict[str, str]:
    """The `gate_verdicts` scaffold `brief()` returns — every gate this
    module's directives run is `"pending"` at compute time. `apply()` (the
    mutating half) fills in the real verdict for each key named in
    `GATE_DIRECTIVE_IDS` from `execute_directives`' own
    `report["results"]`/`report["failed_directive"]` once dispatch has run
    (C3 fix — previously documented but never implemented: no `gates` key
    was ever written to `apply()`'s report). `active_branch_guard` is
    deliberately absent — `build_directives` emits no directive for it, so
    there is no CLI result that could ever fill it in; see
    `GATE_DIRECTIVE_IDS`'s docstring.

    Four terminal-or-pending values are possible once `apply()`'s
    `_fill_gate_verdicts` has run (D5 fix): `"pending"` (never reached this
    run), `"passed"`, `"failed"`, and `"unavailable"` — the last one only
    for a gate whose directive was marked `already_satisfied` with a
    `skipped_reason` naming an absent producer (`portability_sweep`/`d5`
    when `coordinator/bin/portability-sweep.py` does not exist). A missing
    producer must never be reported `"passed"` — that ambiguity is the
    defect D5 exists to close."""
    return {
        "portability_sweep": "pending",
        "check_no_illegal_paths": "pending",
    }


def build_judgment_points(
    *, portability_sweep_result: Optional[str] = None
) -> list[dict[str, Any]]:
    from coordinator_core.contract.decision_object.judgment import (  # noqa: PLC0415
        build_disposition,
        build_judgment_point,
    )

    return [
        build_judgment_point(
            None,
            id="ship_verdict",
            question="Every gate has reported — ship this merge, or hold?",
            dispositions=[
                build_disposition("ship", resolves=["d2", "d4"]),
                build_disposition("hold"),
            ],
            evidence=(
                "gate_verdicts scaffold is all-pending at compute time — "
                "apply() fills in the real verdict for each gate as it runs"
            ),
            reason="insufficient-evidence",
        ),
        build_judgment_point(
            None,
            id="version_bump_final",
            question=(
                "Confirm the proposed version bump is the number to cut "
                "(decisions[\"version_bump_final\"] = {\"disposition\": \"confirmed\"}), "
                "cut the next minor or the next free patch of the latest tag "
                "(\"minor\" or \"patch\", as {\"disposition\": \"minor\"} or the bare "
                "string), override it by supplying "
                "decisions[\"version_bump_final\"] = "
                "{\"disposition\": \"override\", \"value\": \"<tag_prefix>MAJOR.MINOR.PATCH\"} "
                "(a bare string of that shape is also accepted and normalized "
                "the same way), or decline to cut any tag this merge via "
                "decisions[\"version_bump_final\"] = {\"disposition\": \"decline\"} "
                "(or the bare string \"decline\") — decline composes the PR "
                "body (d4) but plans no tag (d2); an unanswered point blocks "
                "the PR body"
            ),
            dispositions=[
                build_disposition("confirmed", resolves=["d2", "d4"]),
                build_disposition("override", resolves=["d2", "d4"]),
                build_disposition("patch", resolves=["d2", "d4"]),
                build_disposition("minor", resolves=["d2", "d4"]),
                build_disposition("decline", resolves=["d4"]),
            ],
            evidence=(
                "version_bump is a PROPOSAL only (patch-bump default, "
                "compute_version_bump_proposal) — the PM/EM confirms the "
                "final released number, overrides it outright, or declines to "
                "cut a tag this merge via this judgment point's own decisions "
                "entry; with no entry d4 and d2 are both blocked; with decline "
                "only d2 is, and it reports under "
                "declined_judgment_points rather than unresolved_judgment_points"
            ),
            reason="insufficient-evidence",
        ),
        build_judgment_point(
            None,
            id="portability_disposition",
            question="Proceed with the portability sweep finding, or defer it?",
            dispositions=[
                build_disposition("proceed"),
                build_disposition("defer"),
            ],
            evidence=(
                f"portability-sweep (d5) real finding: {portability_sweep_result}"
                if portability_sweep_result
                else (
                    "portability-sweep (d5) runs UNGATED in this same pass and "
                    "feeds this judgment point — no result has landed in this "
                    "compute yet; re-run with decisions[\"portability_sweep_"
                    "result\"] set to d5's reported finding once the halted "
                    "pass's report has it"
                )
            ),
            reason="insufficient-evidence",
        ),
        build_judgment_point(
            None,
            id="ci_failure_interpretation",
            question="A CI gate failed — flaky retry, or a real failure?",
            dispositions=[
                build_disposition("flaky-retry"),
                build_disposition("real-failure"),
            ],
            evidence="no CI failure has occurred yet at compute time",
            reason="insufficient-evidence",
        ),
        build_judgment_point(
            None,
            id="merge_conflict_resolution",
            question="A merge conflict occurred during d2's cut — has it been resolved?",
            dispositions=[build_disposition("resolved")],
            evidence="no merge conflict has occurred yet at compute time",
            reason="insufficient-evidence",
        ),
    ]


_CEREMONY_NAME = "merging-to-main"

#: Stored VERBATIM in the grant record's `note` (`write_tier_u_grant` never
#: normalizes it), so an auditor reading a live grant can tell what minted
#: it. Under `/workweek-complete` Step 16's nested invocation this write
#: REPLACES workweek's grant (one grant file per session); the guard then
#: resolves the nesting correctly — the post-suite handback names this
#: ceremony and matches, and workweek's outer handback finds nothing of
#: its own and no-ops. Both of workweek's Tier-U consumers fire before
#: Step 16, so nothing downstream of the replacement needs the outer grant.
_TIER_U_GRANT_NOTE = (
    "implicit ceremony grant: /merging-to-main — minted after the node "
    "ceremony gate, for the pre-merge suite that runs after apply; handed "
    "back by the guarded revoke once that suite and its re-validation have "
    "run"
)

_DEFAULT_SHIP_VERDICT_TEXT = (
    "Ship — every hard gate reported and the ship_verdict judgment point "
    "resolved to \"ship\"."
)


def _resolve_ship_verdict_text(decisions: dict[str, Any]) -> str:
    """Reads an optional free-text override off the SAME `decisions
    ["ship_verdict"]` entry `disposition_resolves_directive` already reads
    for gating (its `"value"` key, alongside the existing `"disposition"`
    key) — not a second parallel decisions key, so a caller supplying
    rationale text does so on the one entry that already carries this
    judgment point's decision. Falls back to `_DEFAULT_SHIP_VERDICT_TEXT`
    when no non-empty string `value` is present."""
    entry = (decisions or {}).get("ship_verdict")
    if isinstance(entry, dict):
        value = entry.get("value")
        if isinstance(value, str) and value.strip():
            return value
    return _DEFAULT_SHIP_VERDICT_TEXT


def _resolve_release_notes_text(decisions: dict[str, Any], *, cut_tag: str) -> str:
    entry = (decisions or {}).get("release_notes")
    if isinstance(entry, str) and entry.strip():
        return entry
    if isinstance(entry, dict):
        value = entry.get("value")
        if isinstance(value, str) and value.strip():
            return value
    return f"Release {cut_tag}."


def build_directives(
    repo_root: Path,
    *,
    tag_prefix: str,
    proposed_tag: Optional[str],
    ship_verdict_text: str = _DEFAULT_SHIP_VERDICT_TEXT,
    release_notes_text: Optional[str] = None,
) -> list[dict[str, Any]]:
    """The ORDERED directive list over the existing merge CLIs
    `merging-to-main/SKILL.md` currently hand-sequences. `d0` is the node
    ceremony hard-gate — always first, `depends_on: None` so it auto-fires
    unless `apply()`'s `--force` bypass marks it `already_satisfied`
    (chunk C6 AC: "preserve the node ceremony gate ... + its --force
    bypass"). Every other directive's `cli` name resolves through
    `merge_assemble.apply`'s own closed `_CLI_DISPATCH` table — never a
    brief-derived import.

    **`d0` is presence-conditional on its own entrypoint.** The suite it runs
    is agent-coordinator's plugin-ecosystem contract suite; in a repo that
    does not carry that suite the dispatch is a `MODULE_NOT_FOUND` abort on
    the FIRST hard gate, which wedges the whole ceremony over a subject the
    repo does not own. Absence therefore lands `d0` as `already_satisfied`
    with `skipped_reason` naming the missing path — a narrated no-op, not a
    silent pass. Presence still gates hard: a suite that exists and fails
    aborts the run exactly as before.

    **`d4`'s `pr-body` args are frozen HERE from resolved values (D4 fix),
    never left to default-fill downstream.** `merge-gate-and-pr.py`'s
    `pr-body` subcommand declares `--ship-verdict`/`--release-notes` as
    `required=True` with no default — the prior shape omitted both, so
    every `/merge-to-main` run hit `exited 2` (argparse usage error) at
    this exact directive, the ceremony's only hard-blocking defect (D4).
    `ship_verdict_text`/`release_notes_text` are computed by `brief()` (via
    `_resolve_ship_verdict_text`/`_resolve_release_notes_text`) from the
    SAME resolved `decisions`/`cut_tag` this function already threads into
    `d2`'s `cut-tag` arg — argument threading, not new behaviour.

    **`d4` depends on `version_bump_final`:** "no tag" must be a recorded
    decision before the PR body exists (memo
    2026-10-22-coordinator-content-repo-em-doe-version-bump-final-merge-guard). Trap:
    `decline` must resolve `d4` (not `d2`), or a declined run can never
    reach a PR.

    **`d5` is presence-conditional on `portability_sweep_entrypoint()`
    (D5 fix).** `coordinator/bin/portability-sweep.py` has never existed in
    this repo (confirmed via git history) — dispatching it unconditionally
    raises `RuntimeError` from `_dispatch_in_process`/`_dispatch_result`, which
    reads identically to "the sweep ran and found something," silently
    passing a gate nothing actually checked. Absence lands `d5` as
    `already_satisfied` with `skipped_reason` naming the missing CLI, the
    same narrated-no-op shape `d0` already uses — `apply()`'s
    `_fill_gate_verdicts` reads that `skipped_reason` to report
    `gates["portability_sweep"] = "unavailable"`, distinct from both
    `"passed"` and `"failed"`.

    **`d_grant_handback` is a deferred narrated no-op, never an apply-time
    dispatch.** The grant exists to authorize the pre-merge project suite
    and the Step 6 re-validation, both agent Bash runs that happen AFTER
    `apply()` returns (`d0` and the other gates run engine-side and are
    never guard-checked). Revoking at the end of `apply()` therefore
    destroyed the grant before its only consumers fired. The directive keeps
    its id, its guarded args and its order after `d_grant_write` so the
    contract stays visible (`test_ceremony_grant_seams`), and lands
    `already_satisfied` with a `skipped_reason` naming the guarded revoke
    to run once the suite is done. `_compensate_grant_write` still hands
    the grant back when apply aborts: an aborted ceremony runs no suite."""
    cut_tag = proposed_tag or f"{tag_prefix}0.0.0"
    if release_notes_text is None:
        release_notes_text = f"Release {cut_tag}."
    node_gate: dict[str, Any] = {
        "id": "d0",
        "cli": "node-ceremony-gate",
        "args": [],
        "depends_on": None,
        "already_satisfied": False,
    }
    portability_script = portability_sweep_entrypoint()
    portability_absent = not portability_script.is_file()
    portability_gate: dict[str, Any] = {
        "id": "d5",
        "cli": "portability-sweep",
        "args": [str(repo_root), "--diff-only", "origin/main..HEAD", "--report-format", "md"],
        "depends_on": None,
        "already_satisfied": portability_absent,
    }
    if portability_absent:
        portability_gate["skipped_reason"] = (
            f"portability-sweep CLI not installed ({portability_script}) — "
            "gate reports unavailable, not passed"
        )
    return [
        node_gate,
        {
            "id": "d_grant_write",
            "cli": "tier-u-grant",
            "args": [
                "grant",
                "ceremony",
                _TIER_U_GRANT_NOTE,
                "--ceremony",
                _CEREMONY_NAME,
            ],
            "depends_on": None,
            "already_satisfied": False,
        },
        {
            "id": "d1",
            "cli": "merge-recovery-and-tag-cut",
            "args": ["resolve-tag-prefix", "--config", "coordinator.local.md"],
            "depends_on": None,
            "already_satisfied": False,
        },
        {
            "id": "d2",
            "cli": "merge-recovery-and-tag-cut",
            "args": ["plan-tag", cut_tag],
            "depends_on": ["version_bump_final", "ship_verdict"],
            "already_satisfied": False,
        },
        {
            "id": "d4",
            "cli": "merge-gate-and-pr",
            "args": [
                "pr-body",
                "--ship-verdict",
                ship_verdict_text,
                "--release-notes",
                release_notes_text,
                "--commit-range",
                "main..HEAD",
            ],
            "depends_on": ["ship_verdict", "version_bump_final"],
            "already_satisfied": False,
        },
        portability_gate,
        {
            "id": "d6",
            "cli": "check-no-illegal-paths",
            "args": [],
            "depends_on": None,
            "already_satisfied": False,
        },
        {
            "id": "d8",
            "cli": "orphan-branch-sweep",
            "args": ["--format", "text", "--severity-min", "warning"],
            "depends_on": None,
            "already_satisfied": False,
        },
        {
            "id": "d_grant_handback",
            "cli": "tier-u-grant",
            "args": ["revoke", "--only-ceremony", _CEREMONY_NAME],
            "depends_on": None,
            "already_satisfied": True,
            "skipped_reason": (
                "grant handback is a POST-suite step — the Tier-U grant authorizes "
                "the pre-merge project suite and its Step 6 re-validation, which run "
                "after apply returns; revoking here would destroy it before either "
                "fires. Run it once validation has passed: `tier-u-grant-cli revoke "
                f"--only-ceremony {_CEREMONY_NAME}` (guarded: a grant this ceremony did not mint is left alone)"
            ),
        },
    ]


def _assert_resolves_depends_on_invariant(
    directives: list[dict[str, Any]], judgment_points: list[dict[str, Any]]
) -> None:
    depends_on_by_directive_id = {
        directive["id"]: set(directive.get("depends_on") or [])
        for directive in directives
    }
    for point in judgment_points:
        point_id = point["id"]
        for disposition in point.get("dispositions", []):
            for directive_id in disposition.get("resolves") or []:
                gating = depends_on_by_directive_id.get(directive_id, set())
                if point_id not in gating:
                    raise RuntimeError(
                        f"judgment point {point_id!r} resolves directive "
                        f"{directive_id!r}, but that directive's depends_on "
                        f"{sorted(gating)!r} does not name {point_id!r} — "
                        "dangling resolves edge"
                    )


@dataclasses.dataclass(frozen=True)
class BriefResult:
    decision_object: dict[str, Any]
    exit_code: int


def brief(
    *,
    decisions: Optional[dict[str, Any]] = None,
    repo_root: Optional[Path] = None,
    tag_prefix: Optional[str] = None,
) -> BriefResult:
    """Computes and returns the merge decision object: `branch_state`,
    `version_bump` (the PROPOSAL, plus an `override` key when one is in
    play), `gate_verdicts` (scaffold — `apply()` fills real verdicts in),
    `directives[]` (the ordered CLI list), and `judgment_points[]` (the
    five-item judgment residue). `decisions` DOES feed control flow here
    now: a `version_bump_final` entry resolved to `override` (mapping
    shape `{"disposition": "override", "value": "<tag>"}`, or a bare
    string normalized into that shape by `normalize_decisions`) is what
    `build_directives` freezes into `d2`'s `cut-tag` args instead of the
    patch-bump proposal — `compute_version_bump_proposal` only ever
    proposes a patch bump, so the override channel is the only way a
    PM-chosen minor/major number reaches the cut. A malformed override
    fails loud through this function's own `EXIT_BUSINESS_FAIL` error
    channel rather than silently falling back to the proposal.
    `tag_prefix=None` reads the repo's declared `tag_prefix`; either form is
    reduced to its stem here, the only resolution point."""
    root = repo_root or resolve_repo_root()
    if root is None:
        return BriefResult(
            decision_object={
                "error": "could not resolve a git worktree root",
                "narration": "merge-assemble brief: no enclosing git worktree found.",
                "next_move": "Run from inside a git working tree, or pass --repo-root.",
            },
            exit_code=EXIT_TRANSPORT_FAIL,
        )

    try:
        tag_prefix = tag_stem(read_tag_prefix(root) if tag_prefix is None else tag_prefix)
    except TagPrefixError as exc:
        return BriefResult(
            decision_object={
                "error": str(exc),
                "narration": f"merge-assemble brief: {exc}",
                "next_move": "Fix tag_prefix in coordinator.local.md (unquoted, e.g. `tag_prefix: agent-coordinator-`) and re-run.",
            },
            exit_code=EXIT_BUSINESS_FAIL,
        )

    effective_decisions = normalize_decisions(decisions)

    disposition_error = _unrecognized_disposition_error(effective_decisions)
    if disposition_error:
        return BriefResult(
            decision_object={
                "error": disposition_error,
                "narration": f"merge-assemble brief: {disposition_error}",
                "next_move": "Supply a recognized version_bump_final disposition and re-run.",
            },
            exit_code=EXIT_BUSINESS_FAIL,
        )

    branch_state = compute_branch_state(root)
    taken_tags: set[str] = set()
    version_bump = compute_version_bump_proposal(root, tag_prefix=tag_prefix, taken_out=taken_tags)

    override_tag, override_error = _resolve_version_override(effective_decisions, tag_prefix)
    if override_error:
        return BriefResult(
            decision_object={
                "error": override_error,
                "narration": f"merge-assemble brief: {override_error}",
                "next_move": (
                    "Supply decisions[\"version_bump_final\"] as "
                    "{\"disposition\": \"override\", \"value\": "
                    f"\"{tag_prefix}MAJOR.MINOR.PATCH\"}}"
                    " (or a bare string of that shape) and re-run."
                ),
            },
            exit_code=EXIT_BUSINESS_FAIL,
        )

    bump_tag, bump_error = _resolve_bump_disposition_tag(
        effective_decisions, version_bump, taken_tags, tag_prefix
    )
    if bump_error:
        return BriefResult(
            decision_object={
                "error": bump_error,
                "narration": f"merge-assemble brief: {bump_error}",
                "next_move": f"Resolve version_bump_final differently ({_accepted_values_text()}) and re-run.",
            },
            exit_code=EXIT_BUSINESS_FAIL,
        )

    version_bump_final_entry = effective_decisions.get("version_bump_final")
    declined_version_bump = (
        isinstance(version_bump_final_entry, dict)
        and version_bump_final_entry.get("disposition") == "decline"
    )
    if declined_version_bump:
        cut_tag_input = None
    else:
        cut_tag_input = (
            override_tag
            if override_tag is not None
            else bump_tag if bump_tag is not None else version_bump.get("proposed")
        )
    if bump_tag is not None:
        version_bump = {**version_bump, "requested": version_bump_final_entry["disposition"]}
    if override_tag is not None:
        version_bump = {**version_bump, "override": override_tag}

    gate_verdicts = build_gate_verdicts_scaffold()
    resolved_cut_tag = cut_tag_input or f"{tag_prefix}0.0.0"
    directives = build_directives(
        root,
        tag_prefix=tag_prefix,
        proposed_tag=cut_tag_input,
        ship_verdict_text=_resolve_ship_verdict_text(effective_decisions),
        release_notes_text=_resolve_release_notes_text(effective_decisions, cut_tag=resolved_cut_tag),
    )
    judgment_points = build_judgment_points(
        portability_sweep_result=effective_decisions.get("portability_sweep_result")
    )
    _assert_resolves_depends_on_invariant(directives, judgment_points)

    narration = (
        f"merge-assemble brief: branch_state={branch_state!r}, "
        f"{len(directives)} directive(s), {len(judgment_points)} judgment point(s)."
    )
    if override_tag is not None:
        narration += (
            f" version-bump OVERRIDE in effect: cutting {override_tag!r} "
            f"(proposal was {version_bump.get('proposed')!r})."
        )

    from coordinator_core.contract.decision_object.envelope import build_envelope  # noqa: PLC0415

    envelope = build_envelope(
        artifact={
            "branch_state": branch_state,
            "release_tag_cut": cut_tag_input,
            "version_bump": version_bump,
        },
        preflight={},
        gates=gate_verdicts,
        directives=directives,
        judgment_points=judgment_points,
        decisions=effective_decisions,
        narration=narration,
        next_move="Resolve the open judgment point(s), then re-run apply.",
    )
    return BriefResult(decision_object=envelope, exit_code=EXIT_OK)


def _usage(prog: str) -> int:
    import sys

    print(f"usage: {prog} apply [--session-id <id>] [--force] [--decisions <json>]", file=sys.stderr)
    return EXIT_USAGE


def main(argv: list[str]) -> int:
    import sys

    if not argv:
        return _usage("merge-assemble")

    if argv[0] in ("--help", "-h"):
        print("usage: merge-assemble apply [--session-id <id>] [--force] [--decisions <json>]")
        return EXIT_OK

    subcmd, rest = argv[0], argv[1:]

    if subcmd == "apply":
        from coordinator_core.merge_assemble.apply import main_apply

        return main_apply(rest)

    print(f"merge-assemble: unknown subcommand {subcmd!r}", file=sys.stderr)
    return _usage("merge-assemble")
