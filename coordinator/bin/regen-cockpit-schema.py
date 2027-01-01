#!/usr/bin/env python3
"""regen-cockpit-schema.py — Regenerate the canonical cockpit-contract schema.

Purpose: thin, discoverable entrypoint that regenerates
coordinator/cockpit-contract/schema/*.json by invoking agent-klabauter's Python
emitter. Agent-klabauter (agent-klabauter) owns the emitter ENGINE
(coordinator_core.contract.cockpit_schema.emit_schema) — this DoE-side
script is only a wrapper that resolves the sibling repo's SOURCE tree,
trampolines the CURRENT interpreter (sys.executable) into it by setting
AGENT_KLABAUTER_ROOT and prepending agent_klabauter_root to PYTHONPATH, and spawns the
emitter under it. It does NOT resolve or depend on agent-klabauter's private
virtual environment in any form — per agent-klabauter's cross-repo boundary memo
(2026-07-21), that environment's contents, location, and existence are
Agent-klabauter-internal, may change without notice, and are not a supported
consumption channel for any other repo. The supported contract is:
reach agent-klabauter's SOURCE tree, under an interpreter that satisfies
Agent-klabauter's declared requirements (pydantic>=2, psutil>=5.9). This script
fails loud with remediation when that requirement isn't met rather than
silently leaving the schema stale.

Windows de-bash campaign (Category C — inline `python -m` veneer): this
replaces the former bash forwarder (regen-cockpit-schema.sh, DoE 23d34a4c,
2026-07-19, which shelled out to a agent-klabauter-resident interpreter via
`set -euo pipefail` plumbing). No shell is spawned anywhere in this module —
the emitter is invoked directly via subprocess.run() with an argv list, never
through a shell string.

Spec backlink: coordinator-content-repo:pln-decommission-cockpit-contract--73331e (chunk C2).
Spec backlink: docs/plans/2026-07-19-debash-coordinator-windows.md (Wave 1, Category C).

Usage:
    python coordinator/bin/regen-cockpit-schema.py
    python coordinator/bin/regen-cockpit-schema.py --advance-ref

Negative-spec: does NOT invoke bash, sh, or any shell. Does NOT resolve,
reference, or spawn any interpreter from a sibling repo's private virtual
environment — that environment is not a supported consumption channel
(2026-07-21 cross-repo boundary; this repo's own retired-venv ruling,
2026-07-21, applies equally). Does NOT fall back to a DoE-resident emitter
— a source-trampoline into agent-klabauter's SOURCE tree, run under an interpreter
satisfying agent-klabauter's declared requirements, is a hard prerequisite; there is
no legacy path to strangle back to (Category C never had a bash-fallback
leg, unlike the Category-B strangler facades). Does NOT, and must NOT ever,
execute `git push` against origin — not now, and not as a "convenience"
added later. Per agent-klabauter's emitter-ownership scope (DR-060), this module
authors and regenerates the schema BYTES; it has no relationship to pushing
a release tag. A push added here would silently hand this script a publish
responsibility it was never scoped to hold. The only guard that ever
enforced this invariant (asserting `git push` never appears in this regen
script) migrated into agent-klabauter's tree with `b644d5a9`; nothing on DoE's side
has watched this seam since, which is precisely why a future reader must
resist the temptation to "just add a push here." DoE asked agent-klabauter to take
on the publish step directly (2026-07-25); agent-klabauter declined on engineering
grounds, and DoE agreed to a push-triggered GitHub Action in its own repo
instead — ratified 2026-07-25, not yet built as of that date (see the
tag-advance section below for the current build status).

Tag-advance re-homing (AC8, docs/plans/2026-07-04-doe-emission-conformance-fixture.md;
coordinator/docs/wiki/emission-conformance-contract.md § Dedicated-Ref Freshness
Protocol): the `cockpit-contract-release` local tag advance used to live in the
now-deleted `gen-emission-conformance.sh` (removed 2026-07-08, commit 454bc0ab,
when conformance ownership moved to agent-klabauter). The advance rode along as
collateral and was never re-homed — this is the ONLY entrypoint that regenerates
the schema, so it is the correct new home. `--advance-ref` is opt-in and NEVER
the default: a bare drift-check run of this script (no flag) must not touch the
tag, or it would spuriously advance the release ref on every no-op invocation
(AC8 violation). The tag is advanced locally only — `git tag -f`, never pushed to
origin — and only when the regen actually changed the schema output. The origin
push is DoE's surface, not agent-klabauter's, and this script deliberately does not own
it and never will (see the module-level Negative-spec above for why staying
push-free is a governance requirement, not a gap). The release ref's publish
mechanism is DoE's `.github/scripts/publish_cockpit_contract.py`, which
publishes BOTH the moving `cockpit-contract-release` ref and the immutable
per-version alias (`cockpit-contract-<CONTRACT_VERSION>`) from DoE's clone to
DoE's origin. As of 2026-08-23 that script exists and has been exercised (4.0.0
published both refs), but the GitHub Action that was meant to trigger it does
not — coordinator-content-repo has `.github/scripts/` and no `.github/workflows/` — so the
publish is an operator-run script, not an automatic one. Verify before relying
on this: the presence of a workflow file under coordinator-content-repo's `.github/workflows/`
is the ground truth, not this docstring's age. Until it is automated, the origin tag can
sit stale relative to the local `git tag -f` advance below, and any reader
pinned to the origin ref — agent-klabauter's own freshness probe
(`coordinator_core/ops/emit/doe_drift.py`) and the default re-vendor path
(`bin/agent-klabauter-revendor-cockpit-contract.py`, which defaults to
`refs/tags/cockpit-contract-release`) — may read an OLD contract version
until DoE's side lands and starts running the Action. Agent-klabauter performs no
cross-repo remote write, here or anywhere else, and this script's no-push
invariant is unconditional regardless of what DoE's own publish mechanism is
or whether it has shipped yet. (This module previously claimed the push
"rides `/merge-to-main`"; that mechanism never existed — DoE's
`/merge-to-main` cuts and pushes `v*` release tags only, and this ref is
untouched by it.)

Two-step tag-advance contract (fixed 2026-07-22 — the tag must point at the
COMMIT that contains the regenerated schema, not the pre-schema HEAD):

    1. Regenerate, then land the schema with the scoped safe-commit:
       regen-cockpit-schema
       coordinator-safe-commit "<subject>" -- coordinator/cockpit-contract/schema/
    2. Advance the tag to that landed revision:
       regen-cockpit-schema --advance-ref

`--advance-ref` REFUSES (exit 2) when `coordinator/cockpit-contract/schema/` has
uncommitted changes — advancing the tag over a dirty schema dir would land it on
the commit BEFORE the regenerated schema, so a downstream consumer re-vendoring
from the tag would pick up stale bytes. When the schema dir is clean, the tag is
advanced only if the committed schema at HEAD actually differs from what the tag
currently points at (or the tag doesn't exist yet) — a no-op re-run of
`--advance-ref` over an already-tagged commit leaves the tag untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

_BIN_DIR = os.path.dirname(os.path.abspath(__file__))

def _bootstrap_imports() -> None:
    global cc_invoke, _DoeUnresolvable, content_root
    global machine_local_dump_repos, _is_stamped_published_root
    global no_console_creationflags

    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)

    from cli_shared import _is_stamped_published_root, machine_local_dump_repos
    from coordinator_registry import _DoeUnresolvable, content_root
    from coordinator_core.win_portability import no_console_creationflags

_EMITTER_MODULE = "coordinator_core.contract.cockpit_schema.emit_schema"
_RELEASE_TAG = "cockpit-contract-release"
_CONTRACT_SCHEMA_FILENAME = "cockpit-contract.schema.json"


def _resolve_content_root() -> str:
    """Resolve the content repo root via the shared machine-local registry ladder.

    This does NOT derive the root from this script's own location. That was
    correct while this executable lived in coordinator-content-repo (SCRIPT_DIR/../.. IS
    the content root there — the old `git rev-parse --show-toplevel` with
    cwd=_BIN_DIR mirrored the retired bash oracle exactly), but this file
    has since migrated to agent-klabauter. Self-location now resolves to the
    agent-klabauter repo root, which has no `coordinator/cockpit-contract/schema/`
    at all — silently composing a nonexistent out_dir for DoE's 30 frozen
    schema files instead of failing loud. This is the sole regeneration
    path DoE's D13/D21 release gate depends on, so a silent wrong-root
    write here is the highest-stakes shape this bug takes anywhere in the
    migration. A future reader must not "restore" __file__/git-toplevel
    resolution to regain oracle parity — that is precisely what broke it.

    Resolution chain: content_root() (machine-local repos.content_root and
    its pointer rungs -> raise _DoeUnresolvable). Fails loud
    (sys.exit(2)) on an unresolvable root, keeping this function's existing
    exit-2 contract with callers.
    """
    _bootstrap_imports()
    try:
        root = content_root()
    except _DoeUnresolvable as exc:
        print(
            f"ERROR: could not resolve the coordinator content repo root ({exc}). "
            "Set repos.content_root in the machine-local registry.",
            file=sys.stderr,
        )
        sys.exit(2)
    if not os.path.isdir(root):
        print(f"ERROR: resolved content repo root does not exist: {root}", file=sys.stderr)
        sys.exit(2)
    return root


def _authoring_engine_roots() -> list[str]:
    """Registered checkouts holding the emitter's source and no published-engine stamp.

    invariant: selected by content, never by registry key or COORDINATOR_ENGINE_ROOT. The env var names
    the published engine, whose emitter bytes are scrubbed, and a key literal here is rewritten on publish.
    """
    emitter = os.path.join(*_EMITTER_MODULE.split(".")) + ".py"
    found: dict[str, str] = {}
    for root in machine_local_dump_repos().values():
        if os.path.isfile(os.path.join(root, emitter)) and not _is_stamped_published_root(root):
            found.setdefault(os.path.normcase(os.path.realpath(root)), root)
    return list(found.values())


def _build_trampoline_env(mak_root: str) -> dict[str, str]:
    """Build the subprocess env for a source-trampoline spawn into the engine repo.

    Passes os.environ through, sets AGENT_KLABAUTER_ROOT, and puts mak_root first on
    PYTHONPATH, ahead of any engine an ambient value names. Mirrors
    `_build_subprocess_env()` in `coordinator/bin/lib/cc_invoke.py` — this is
    the same sanctioned source-trampoline pattern, not a fresh convention.
    This reaches the engine repo's SOURCE tree only; it never resolves or spawns
    an engine-resident interpreter (see module docstring).

    C11: also sets `COORDINATOR_ENGINE_ROOT` alongside `AGENT_KLABAUTER_ROOT` (same
    dual-write rename-window shape `_build_subprocess_env()` now uses), so a
    child reading either name resolves correctly during the rename window.
    """
    env: dict[str, str] = {**os.environ, "AGENT_KLABAUTER_ROOT": mak_root, "COORDINATOR_ENGINE_ROOT": mak_root}
    rest = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p != mak_root]
    env["PYTHONPATH"] = os.pathsep.join([mak_root, *rest])
    return env


def _schema_dir_dirty(repo_root: str, out_dir: str) -> bool:
    _bootstrap_imports()
    rel_out_dir = os.path.relpath(out_dir, repo_root)
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--", rel_out_dir],
            cwd=repo_root,
            capture_output=True,
            text=True,
            **no_console_creationflags(),
        )
    except OSError as exc:
        print(f"ERROR: could not check git status for {rel_out_dir}: {exc}", file=sys.stderr)
        sys.exit(2)
    if result.returncode != 0:
        print(f"ERROR: 'git status --porcelain -- {rel_out_dir}' failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return bool(result.stdout.strip())


def _schema_differs_from_tag(repo_root: str, out_dir: str) -> bool:
    """Return True iff the COMMITTED schema at HEAD differs from what the
    `cockpit-contract-release` tag currently points at (AC8: only a real
    change to committed schema content should advance the tag).

    Preconditions: the caller has already confirmed out_dir is clean (see
    `_schema_dir_dirty`) — this compares committed content only, never the
    working tree.

    Returns True unconditionally when the tag does not exist yet (first-time
    creation, nothing to diff against). Otherwise scopes a `git diff --quiet`
    between the tag and HEAD to out_dir: exit 0 means no diff (returns
    False), exit 1 means a diff exists (returns True), any other exit is a
    git failure and is fatal (sys.exit(2)) rather than silently treated as
    either outcome.
    """
    _bootstrap_imports()
    rel_out_dir = os.path.relpath(out_dir, repo_root)
    try:
        tag_check = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{_RELEASE_TAG}^{{commit}}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            **no_console_creationflags(),
        )
    except OSError as exc:
        print(f"ERROR: could not check for tag {_RELEASE_TAG}: {exc}", file=sys.stderr)
        sys.exit(2)
    if tag_check.returncode != 0:
        return True

    try:
        diff = subprocess.run(
            ["git", "diff", "--quiet", _RELEASE_TAG, "HEAD", "--", rel_out_dir],
            cwd=repo_root,
            capture_output=True,
            text=True,
            **no_console_creationflags(),
        )
    except OSError as exc:
        print(f"ERROR: could not diff {_RELEASE_TAG}..HEAD for {rel_out_dir}: {exc}", file=sys.stderr)
        sys.exit(2)
    if diff.returncode == 0:
        return False
    if diff.returncode == 1:
        return True
    print(
        f"ERROR: 'git diff --quiet {_RELEASE_TAG} HEAD -- {rel_out_dir}' failed: {diff.stderr.strip()}",
        file=sys.stderr,
    )
    sys.exit(2)


def _read_contract_version(out_dir: str) -> str:
    schema_path = os.path.join(out_dir, _CONTRACT_SCHEMA_FILENAME)
    try:
        with open(schema_path, "r", encoding="utf-8") as f:
            schema = json.load(f)
    except OSError as exc:
        print(f"ERROR: could not read {schema_path}: {exc}", file=sys.stderr)
        sys.exit(2)
    except json.JSONDecodeError as exc:
        print(f"ERROR: {schema_path} is not valid JSON: {exc}", file=sys.stderr)
        sys.exit(2)
    version = schema.get("version")
    if not version:
        print(f"ERROR: {schema_path} has no top-level \"version\" field.", file=sys.stderr)
        sys.exit(2)
    return version


def _advance_release_tag(repo_root: str, out_dir: str) -> None:
    """Force-move the LOCAL `cockpit-contract-release` ANNOTATED tag to HEAD.

    Writes an annotated tag (`git tag -f -a ... -m ...`), never a lightweight
    one — a bare `git tag -f <name>` creates a lightweight tag and either
    drops or staleifies the annotation message. The message names the actual
    CONTRACT_VERSION, read from the top-level `"version"` field of the
    regenerated `cockpit-contract.schema.json` in out_dir (see
    `_read_contract_version`), so the tag message can never silently drift
    from the schema it points at.

    Local only. Does NOT push, and must NEVER push — see the module-level
    Negative-spec: under DR-060, publishing this tag to origin is DoE's
    initiative, not agent-klabauter's, and this function adding a push would silently
    transfer the publish button to agent-klabauter's tree. Today the origin push is an
    operator-run step performed in the coordinator-content-repo clone, via
    `.github/scripts/publish_cockpit_contract.py` — NOT a bare
    `git push origin refs/tags/cockpit-contract-release`, which advances the
    moving ref alone and skips the immutable `cockpit-contract-<version>` alias
    that consumers pin to. DoE is separately wiring a workflow to trigger that
    script; it is not shipped yet, so the push stays operator-run for now and
    will remain DoE's regardless. Never an automatic side-effect of a schema
    regen and never wired to `/merge-to-main` (that command cuts and pushes
    `v*` release tags only; this ref is a separate seam DoE owns). Fails loud
    on any git error; never swallowed.
    """
    _bootstrap_imports()
    version = _read_contract_version(out_dir)
    message = f"{_RELEASE_TAG} -> CONTRACT_VERSION {version}"
    try:
        result = subprocess.run(
            ["git", "tag", "-f", "-a", _RELEASE_TAG, "-m", message],
            cwd=repo_root,
            capture_output=True,
            text=True,
            **no_console_creationflags(),
        )
    except OSError as exc:
        print(f"ERROR: could not advance tag {_RELEASE_TAG}: {exc}", file=sys.stderr)
        sys.exit(2)
    if result.returncode != 0:
        print(f"ERROR: 'git tag -f -a {_RELEASE_TAG}' failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    print(
        f"Advanced local annotated tag {_RELEASE_TAG} -> HEAD (CONTRACT_VERSION {version})."
    )
    print(
        "  NOT pushed — publishing this tag to origin is DoE's step to take, not "
        "agent-klabauter's. Until DoE performs it (or their own automated publish step "
        "lands), the origin tag stays stale. In the coordinator doctrine repo clone:"
    )
    print(f"    git -C {repo_root} push origin refs/tags/{_RELEASE_TAG}")


def main(argv: list[str] | None = None) -> int:
    """
    Deliberate isolation boundary — do not convert to an in-process
    import. This is env isolation: the emitter runs under a
    trampoline_env / PYTHONPATH that this process must not adopt for
    itself, over `contract.cockpit_schema.emit_schema`, DoE's frozen-bytes
    schema contract (see CLAUDE.md's cockpit-contract note — touch
    nothing else about this neighbourhood). Reason recorded in
    state/audits/2026-08-06-self-spawn-isolation-boundary-classification.md.
    """
    _bootstrap_imports()
    parser = argparse.ArgumentParser(description="Regenerate the canonical cockpit-contract schema.")
    parser.add_argument(
        "--advance-ref",
        action="store_true",
        help=(
            f"Opt-in, two-step. Step 1: regen, then commit "
            "coordinator/cockpit-contract/schema/. Step 2: re-run with --advance-ref "
            f"to force-advance the LOCAL '{_RELEASE_TAG}' tag to HEAD. Refuses (exit 2) "
            "if the schema dir has uncommitted changes — the tag must point at the "
            "commit containing the regenerated schema, not the pre-schema HEAD. Only "
            "advances when the committed schema differs from what the tag currently "
            "points at (or the tag doesn't exist yet). Never the default — a bare "
            "drift-check run must not touch the tag (AC8). Never pushes."
        ),
    )
    args = parser.parse_args(argv)

    repo_root = _resolve_content_root()

    roots = _authoring_engine_roots()
    if len(roots) > 1:
        print("ERROR: more than one registered engine source checkout; nothing was written:", file=sys.stderr)
        for root in roots:
            print(f"  {root}", file=sys.stderr)
        print("  Leave only the authoring checkout registered under repos.*, then re-run.", file=sys.stderr)
        return 2
    mak_root = roots[0] if roots else ""
    if not mak_root:
        # foreign-identity: NOT-REACHABLE — basis: DELIBERATE INVOCATION, not true
        # unreachability. Schema-regen maintenance CLI (Usage: `python
        # coordinator/bin/regen-cockpit-schema.py`, deliberately typed); a third-repo
        # session cannot hit this ambiently, but a foreign-repo operator CAN reach it
        # by typing the command — matching the audit's row 9/16 precedent for
        # deliberately-invoked maintenance ops.
        print("ERROR: no engine source checkout is registered on this machine; nothing was written.", file=sys.stderr)
        print("  A published engine copy cannot emit the cockpit-contract schema: its emitter text is rewritten on publish.", file=sys.stderr)
        print("  Register the engine's source checkout under a machine-local repos.* key", file=sys.stderr)
        print("  (machine-local set repos.<name> <path>), at a landed revision.", file=sys.stderr)
        print("  Then re-run through the installed launcher: regen-cockpit-schema", file=sys.stderr)
        return 2

    trampoline_env = _build_trampoline_env(mak_root)

    probe = subprocess.run(
        [sys.executable, "-P", "-c", f"import {_EMITTER_MODULE} as m; print(m.__file__)"],
        env=trampoline_env,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    if probe.returncode != 0:
        print(f"ERROR: emitter module {_EMITTER_MODULE} not importable", file=sys.stderr)
        print(f"  from this interpreter ({sys.executable}) via agent-klabauter's source tree ({mak_root}).", file=sys.stderr)
        print("  Prerequisite: the interpreter running this script must satisfy agent-klabauter's declared", file=sys.stderr)
        print("  requirements (pydantic>=2, psutil>=5.9). Provision one per agent-klabauter's own setup docs", file=sys.stderr)
        print(f"  ({mak_root}/scripts/setup.sh or setup.ps1), then re-run this script under it.", file=sys.stderr)
        return 2

    loaded = (probe.stdout.strip().splitlines() or [""])[-1]
    expected = os.path.join(mak_root, *_EMITTER_MODULE.split(".")) + ".py"
    if os.path.normcase(os.path.realpath(loaded)) != os.path.normcase(os.path.realpath(expected)):
        print(f"ERROR: the emitter loaded from {loaded or 'an unknown path'}, not {expected}; nothing was written.", file=sys.stderr)
        return 2

    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from coordinator_data_root import content_root_or_private

    out_dir = os.path.join(content_root_or_private(repo_root), "cockpit-contract", "schema")
    print(f"Regenerating cockpit-contract schema via agent-klabauter emitter ({sys.executable})...")
    env = dict(trampoline_env)
    env["COCKPIT_SCHEMA_OUT_DIR"] = out_dir
    result = subprocess.run(
        [sys.executable, "-P", "-m", _EMITTER_MODULE],
        env=env,
        **no_console_creationflags(),
        capture_output=True,
        text=True,
    )
    # Success-path stdout/stderr from the agent-klabauter emitter subprocess is not
    # relayed here — this script prints its own "Done." summary below, and
    # no test/wiki contract in this repo asserts on the emitter's own
    # success-path output. `_EMITTER_MODULE` is a agent-klabauter source
    # module outside this repo; if it turns out to emit load-bearing
    # progress output on success, switch this to unconditional relay.
    # (Review: code-reviewer — Finding 6, 2026-07-22.)
    if result.returncode != 0:
        if result.stdout:
            print(result.stdout, file=sys.stderr, end="" if result.stdout.endswith("\n") else "\n")
        if result.stderr:
            print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n")
        return result.returncode

    print(
        "Done. Verify no unexpected drift: git diff --exit-code -- coordinator/cockpit-contract/schema/ "
        "(should be empty unless a real contract change occurred)."
    )

    if args.advance_ref:
        if _schema_dir_dirty(repo_root, out_dir):
            print(
                "ERROR: --advance-ref refused — coordinator/cockpit-contract/schema/ has "
                "uncommitted changes.",
                file=sys.stderr,
            )
            print(
                "  The release tag must point at the COMMIT that contains the regenerated "
                "schema, committed and clean — not the pre-schema HEAD.",
                file=sys.stderr,
            )
            print("  Land the schema first, then re-run with --advance-ref:", file=sys.stderr)
            print(
                "    1. coordinator-safe-commit \"<subject>\" -- "
                "coordinator/cockpit-contract/schema/",
                file=sys.stderr,
            )
            print(
                "    2. regen-cockpit-schema --advance-ref   (installed launcher; the tag "
                "advances to the landed revision)",
                file=sys.stderr,
            )
            return 2

        if _schema_differs_from_tag(repo_root, out_dir):
            _advance_release_tag(repo_root, out_dir)
        else:
            print(
                f"--advance-ref: committed schema already matches {_RELEASE_TAG} — nothing to "
                f"signal, tag unchanged."
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
