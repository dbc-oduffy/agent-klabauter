"""
coordinator_core.state_root — canonical state-root seam resolver.

Purpose: single entry point for resolving the coordinator state directory root.
Encodes the ratified state-placement taxonomy and DoE/agent-klabauter plane routing so
every state-writing caller resolves a root through one seam instead of
open-coding a root variable.

Port of: coordinator-state-root.sh (DoE 6fb5fb37, 2026-07-22).

COMPOSED — this module does NOT reimplement the four sibling resolver ladders. It
dispatches the 5-rule state-root routing on top of the already-native peers:
  - coordinator_core.content_root.read_content_root()                 (str, "" when unset)
  - coordinator_core.engine_root.coordinator_engine_root()            (str, raises)
  - coordinator_core.artifact_subject.classify()                     (engine|doctrine|cross-cutting)
  - coordinator_core.meta_repo_identity.is_meta_repo()               (bool, raises)

Spec backlinks:
  docs/plans/2026-07-03-stop-the-rot-agent-klabauter-state-home-placement.md § C2 / AC2
  docs/plans/2026-07-04-doe-authoring-repo-build-subject-matter-.md § W2.3
  docs/plans/2026-07-16-bash-clean-slate-residual-migration.md (de-bash W2)

Five routing rules (verbatim from the bash oracle's header):

  Rule 1  central=True, subject="doctrine"
            -> <content repo root>/state
            Fail-loud (StateRootError) if the content root cannot resolve. Does NOT
            fall back to agent-klabauter.

  Rule 2  central=True, subject="engine"
            -> <coordinator_engine_root()>/state

  Rule 3  central=True, artifact=<path>
            -> classify(<path>); map result:
                 doctrine      -> DoE state   (Rule 1)
                 engine        -> agent-klabauter state (Rule 2)
                 cross-cutting -> fail-loud: raise CrossCuttingStateRoot (rc 2),
                                  do NOT return a state path.

  Rule 4  central=True, no subject, no artifact  [BACKWARD-COMPAT DEFAULT]
            -> <coordinator_engine_root()>/state
            Every existing --central caller resolves to agent-klabauter, unchanged.

  Rule 5  central=False  [BACKWARD-COMPAT DEFAULT]
            -> <coordinator_engine_root()>/state  when cwd git root IS the meta-repo
               <git_root>/state                   when cwd git root is a sibling repo
                                                    AND is not the published mirror
                                                    (see "Published-mirror guard" below)
            Fail-loud on unresolvable git root.

  Published-mirror guard (applies to every rule that resolves agent-klabauter engine
  state — Rules 2, 4, and 5's meta-repo branch — AND Rule 5's sibling-repo
  branch): DR-132's two-tier gate means the resolved agent-klabauter root can now be
  a PUBLISHED engine mirror (`RESOLUTION_RESOLVED_ENGINE`), not only a live
  working tree (`RESOLUTION_LIVE_WORKING_TREE`). State must never be written
  into a published mirror — doing so leaks runtime/session artifacts
  (observed: operator-machine-codename-bearing filenames) into a public repo
  and can strand or split a state corpus. This module fail-louds
  (`StateRootError`) whenever engine-subject state would resolve under a
  `RESOLUTION_RESOLVED_ENGINE` root (Rules 2/4/5-meta), mirroring this
  module's existing fail-loud posture for other unresolvable/ambiguous cases
  (Rule 1, Rule 3's cross-cutting branch) once no registered live tree is
  reachable. It never INVENTS an alternative state location — the fallback
  leg below reads one the machine already registered, or refuses.

  Rule 5's sibling-repo branch gets the SAME guard applied to an arbitrary
  candidate git root rather than only "my own" agent-klabauter root: before treating
  a non-meta cwd git root as its own state root, it asks
  `coordinator_core.engine_root.published_engine_mirror_path()` (the same
  `repos.agent_klabauter` discriminator `_agent_klabauter_state()` already uses,
  exposed standalone) whether that git root IS the registered published
  mirror clone (e.g. a `agent-klabauter` checkout sitting on disk as an
  otherwise-ordinary sibling repo). If so: fail-loud, same rationale and
  same StateRootError shape as the engine-subject guard above — a mirror
  clone must never become a state root, whether reached via "this is the
  agent-klabauter engine root" (Rules 2/4/5-meta) or "this is just some sibling repo"
  (Rule 5 sibling). Bug backlog:
  `state/bug-backlog/2026-08-13-state-root-rule-5-cannot-tell-a-publishe-fd79452138b2.yaml`.

  A refusal is the LAST leg, not the only one. Before raising, the guard asks
  `_live_engine_source_root()` whether a live engine tree is registered to
  write to instead (`engine.source_root`, then `repos.agent_klabauter`, each
  mirror-checked). A dual-boot box runs the engine FROM the mirror by
  design, so refusing on the execution root alone made central state
  structurally unresolvable on every box whose session root is a sibling
  repo — see that function's docstring.

Public API:
    coordinator_state_root(central=False, subject=None, artifact=None, git_root=None) -> str
        Returns the resolved state-root path. Raises StateRootError (the rc-1
        shape) on any failure; raises CrossCuttingStateRoot (the rc-2 shape) when
        an artifact classifies cross-cutting (Rule 3). ``git_root`` (Rule 5 only)
        lets a caller that already resolved its own repo root pass it through
        explicitly instead of relying on cwd-based git-toplevel discovery.
    print_map() -> str
        Single-line JSON central map {doctrine, engine} — unresolvable subjects
        emit JSON null (never a hard error), mirroring ``--print-map``.
    main(argv) -> int
        CLI-shaped wrapper preserving the bash oracle's exit codes (0/1/2) for
        parity testing.

Argument rules (mirror the bash oracle):
    subject and artifact are mutually exclusive; passing both raises StateRootError.
    subject must be "engine" or "doctrine" when given.

Negative-spec (faithfully reproduced — do NOT "fix" mid-port):
    - Does NOT write any state; only resolves the path.
    - Does NOT fall back silently when git root is missing (Rule 5) — fail-loud.
    - Does NOT fall back to agent-klabauter when doctrine DoE root fails (Rule 1).
    - Does NOT auto-route a cross-cutting artifact (Rule 3) — fail-loud rc 2.
    - Does NOT reimplement any of the four sibling resolver ladders.
"""

from __future__ import annotations

import json
import os
import sys
from typing import List, Optional

from coordinator_core.artifact_subject import Subject, classify, remediation_message
from coordinator_core.git import repo_root as _repo_root_seam
from coordinator_core.engine_root import (
    _load_shim,
    coordinator_engine_root,
    coordinator_engine_root_with_class,
    engine_source_root,
    is_published_engine_mirror,
    published_engine_mirror_path,
)
from coordinator_core.meta_repo_identity import (
    MetaRepoResolutionError,
    is_meta_repo,
)
from coordinator_core._content_root_primitive import repo_root_from_plugin_root_candidate
from coordinator_core.content_root import read_content_root

_STATE_SUBDIR = "state"

#: Review: code-reviewer — duplicated from the C3 shim's
#: `RESOLUTION_RESOLVED_ENGINE` module-level string constant
#: (`coordinator/lib/resolve-agent-klabauter/_resolve_agent_klabauter.py`) rather than loading
#: the shim just to read one string, mirroring the SAME duplication pattern
#: `coordinator_core.engine_root` already uses for
#: `_RESOLUTION_LIVE_WORKING_TREE_LITERAL` (see that module's comment for the
#: full rationale). Per the shim's own docstring, this string is "part of the
#: contract, not just its name" — if the shim's constant value ever changes,
#: this one must change with it.
_RESOLUTION_RESOLVED_ENGINE_LITERAL = "resolved-engine"


class StateRootError(RuntimeError):
    pass


class CrossCuttingStateRoot(StateRootError):

    def __init__(self, artifact: str, message: str) -> None:
        super().__init__(message)
        self.artifact = artifact
        self.message = message


def _state_of(root: str) -> str:
    return os.path.join(root, _STATE_SUBDIR)


def _content_repo_root() -> Optional[str]:
    """The content repo root (the content root's repo, not its plugin subdir), or None."""
    raw = read_content_root()
    return repo_root_from_plugin_root_candidate(raw) if raw else None


def _doe_state() -> str:
    content = _content_repo_root()
    if not content:
        raise StateRootError(
            "coordinator_state_root: cannot resolve the content doctrine root — "
            "repos.content_root is not set. Does NOT fall back to agent-klabauter for the "
            "doctrine subject. Remediate: machine-local set repos.content_root "
            "<path>, or re-run /coordinator:install."
        )
    return _state_of(content)


def _agent_klabauter_state() -> str:
    """Rule 2/4/5 helper: agent-klabauter engine state root. Raises StateRootError on
    failure OR when the resolved agent-klabauter root is a published engine mirror
    (`RESOLUTION_RESOLVED_ENGINE`) rather than a live working tree — see this
    module's docstring, "Published-mirror guard". Uses
    ``coordinator_engine_root_with_class()`` (not the class-less
    ``coordinator_engine_root()``) specifically so this check is possible;
    the ``RESOLUTION_LIVE_WORKING_TREE`` path below returns byte-identical to
    the prior class-less resolution."""
    try:
        agent_klabauter_root, resolution_class = coordinator_engine_root_with_class()
        if not agent_klabauter_root:
            raise RuntimeError(_load_shim().unresolved_engine_message().rstrip("\n"))
    except RuntimeError as exc:
        raise StateRootError(str(exc)) from exc
    if resolution_class == _RESOLUTION_RESOLVED_ENGINE_LITERAL:
        live_root = _live_engine_source_root(agent_klabauter_root)
        if live_root:
            return _state_of(live_root)
        raise StateRootError(
            "coordinator_state_root: engine-subject state resolved to a "
            f"PUBLISHED engine mirror ('{agent_klabauter_root}'), and no live "
            "working tree is registered to write to instead — refusing to "
            "write state into a published mirror. This would leak "
            "runtime/session artifacts (e.g. operator-machine identifiers) "
            "into a public repo and can strand or split a state corpus. "
            "Remediate: register the live engine tree — machine-local set "
            "engine.source_root <path-to-live-agent-klabauter> — or set "
            "COORDINATOR_ENGINE_ROOT explicitly to a working tree."
        )
    return _state_of(agent_klabauter_root)


def _live_engine_source_root(refused_root: str) -> Optional[str]:
    """Resolve the LIVE engine working tree for a state WRITE whose execution
    root is the published mirror, or None when no live tree is reachable.

    A dual-boot box runs the engine FROM the published mirror by design, so
    `coordinator_engine_root_with_class()` correctly answers "mirror" for
    execution routing. State is a write, not an execution: the mirror answer
    is the wrong target but it is not the whole answer, and refusing on it
    alone made central state structurally unresolvable on every box whose
    session root is a sibling repo rather than agent-klabauter itself — the ceremony
    surfaces that write central state (cruft-sweep's run log among them) then
    fail with no reachable escape hatch, on a box where the live tree is
    sitting in the registry the whole time.

    Ladder mirrors `coordinator_core.ops.queue_append`'s central-write
    resolver, the in-repo precedent for exactly this split:

      1. `engine.source_root` — the transform-proof key. Carries no repo
         token, so the publish identifier transform leaves it intact and a
         mirror-run engine reaches the live tree through it.
      2. `repos.agent_klabauter` — correct on a consumer install. Under the
         publish transform this key is rewritten to name the mirror, which is
         why the mirror check below is not optional: the rewritten key
         resolves the mirror to ITSELF, the exact laundering that lost two
         working files before it was caught.

    `refused_root` is the root the caller just classified as the published
    mirror, and every rung is checked against it FIRST. That check is the load-
    bearing one, because `is_published_engine_mirror` fail-OPENS by contract —
    it answers False on an unreadable registry or an unstamped mirror, which is
    correct for the refuse-on-True callers it was written for and exactly wrong
    in an accept-on-False position like this one. Under the publish transform
    `repos.agent_klabauter` is rewritten to name the mirror, so a fail-open there
    would hand back the mirror path as "the live tree" and land state in the
    published mirror — the precise leak this guard exists to prevent, reopened
    by its own fallback (review: code-reviewer, P1). Comparing against the root
    already known to be the mirror needs no registry read and cannot fail open.

    NEGATIVE SPEC — this does NOT relax the published-mirror guard. Every rung
    must clear both the identity check against `refused_root` and the mirror
    predicate; a failure of either yields None, which returns the caller to its
    refusal. It supplies the "write here instead" leg the guard never had, never
    a "write there anyway" one.
    """
    from coordinator_core.win_portability import same_path

    def _usable(candidate: Optional[str]) -> Optional[str]:
        candidate = (candidate or "").strip()
        if not candidate:
            return None
        if same_path(candidate, refused_root):
            return None
        if is_published_engine_mirror(candidate):
            return None
        return candidate

    live = _usable(engine_source_root())
    if live:
        return live
    from coordinator_core.machine_resolver import registry_get

    return _usable(registry_get("repos.agent_klabauter"))


def _resolve_git_root(git_root: Optional[str] = None) -> str:
    if git_root:
        return git_root
    resolved = _repo_root_seam.show_toplevel()
    if not resolved:
        raise StateRootError(
            "coordinator_state_root: git rev-parse --show-toplevel failed or "
            "returned empty — not inside a git repository. Remediation: run from "
            "within a git repository, or pass central=True for central state that "
            "is not repo-scoped."
        )
    return resolved


def coordinator_state_root(
    central: bool = False,
    subject: Optional[str] = None,
    artifact: Optional[str] = None,
    git_root: Optional[str] = None,
) -> str:
    if subject is not None and artifact is not None:
        raise StateRootError(
            "coordinator_state_root: subject and artifact are mutually exclusive; "
            "specify at most one"
        )

    if central:
        if subject is not None:
            if subject == "doctrine":
                return _doe_state()
            if subject == "engine":
                return _agent_klabauter_state()
            raise StateRootError(
                f"coordinator_state_root: unknown subject value '{subject}'; "
                "expected 'engine' or 'doctrine'"
            )

        if artifact is not None:
            classified = classify(artifact)
            if classified == Subject.DOCTRINE:
                return _doe_state()
            if classified == Subject.ENGINE:
                return _agent_klabauter_state()
            # Subject.CROSS_CUTTING: fail-loud, preserve exit-2 semantics.
            raise CrossCuttingStateRoot(artifact, remediation_message(artifact))

        # Rule 4: central with no subject and no artifact. BACKWARD-COMPAT DEFAULT.
        return _agent_klabauter_state()

    # Rule 5: default branch (central=False). BACKWARD-COMPAT DEFAULT.
    # Call _resolve_git_root() zero-arg when no override is supplied (matches
    # its long-standing zero-arg call shape byte-for-byte) and only pass
    # git_root through when a caller actually supplied one.
    resolved_git_root = _resolve_git_root(git_root) if git_root else _resolve_git_root()
    try:
        meta = is_meta_repo(resolved_git_root)
    except MetaRepoResolutionError as exc:
        raise StateRootError(str(exc)) from exc

    if meta:
        return _agent_klabauter_state()
    _mirror = published_engine_mirror_path()
    if _mirror and os.path.realpath(_mirror) == os.path.realpath(resolved_git_root):
        raise StateRootError(
            "coordinator_state_root: cwd's git root "
            f"('{resolved_git_root}') is the PUBLISHED engine mirror "
            "(repos.agent_klabauter) — refusing to treat it as a per-repo "
            "state root. This would leak runtime/session artifacts (e.g. "
            "operator-machine identifiers) into a public repo and can strand "
            "or split a state corpus. Remediate: run from a live working-tree "
            "checkout instead of the published mirror clone."
        )
    return _state_of(resolved_git_root)


def coordinator_state_root_central() -> str:
    try:
        return coordinator_state_root(central=True)
    except StateRootError:
        return ""


def print_map() -> str:
    subjects: dict = {}

    content = _content_repo_root()
    if content:
        subjects["doctrine"] = _state_of(content)
    else:
        sys.stderr.write(
            "coordinator_state_root --print-map: doctrine root unresolvable — "
            "WARN+skip semantics apply\n"
        )
        subjects["doctrine"] = None

    try:
        engine_root, resolution_class = coordinator_engine_root_with_class()
        if not engine_root:
            raise RuntimeError("unresolved engine root")
        if resolution_class == _RESOLUTION_RESOLVED_ENGINE_LITERAL:
            sys.stderr.write(
                "coordinator_state_root --print-map: engine root resolved to a "
                "PUBLISHED engine mirror — refusing to report it as the state "
                "map's engine root (state is never written into a published "
                "mirror); WARN+skip semantics apply\n"
            )
            subjects["engine"] = None
        else:
            subjects["engine"] = _state_of(engine_root)
    except RuntimeError:
        sys.stderr.write(
            "coordinator_state_root --print-map: engine root unresolvable — "
            "WARN+skip semantics apply\n"
        )
        subjects["engine"] = None

    return json.dumps(
        {"schema": "coordinator-state-root-map/v1", "subjects": subjects},
        separators=(",", ":"),
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    central = False
    subject: Optional[str] = None
    artifact: Optional[str] = None
    want_print_map = False

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--central":
            central = True
            i += 1
        elif arg == "--subject":
            if i + 1 >= len(args) or not args[i + 1]:
                sys.stderr.write(
                    "coordinator_state_root: --subject requires an argument: "
                    "engine or doctrine\n"
                )
                return 1
            subject = args[i + 1]
            i += 2
        elif arg == "--artifact":
            if i + 1 >= len(args) or not args[i + 1]:
                sys.stderr.write(
                    "coordinator_state_root: --artifact requires an argument: "
                    "an artifact path\n"
                )
                return 1
            artifact = args[i + 1]
            i += 2
        elif arg == "--print-map":
            want_print_map = True
            i += 1
        else:
            sys.stderr.write(
                f"coordinator_state_root: unknown flag '{arg}'; valid flags: "
                "--central, --subject, --artifact, --print-map\n"
            )
            return 1

    if want_print_map:
        if subject is not None or artifact is not None:
            sys.stderr.write(
                "coordinator_state_root: --print-map cannot be combined with "
                "--subject/--artifact\n"
            )
            return 1
        sys.stdout.write(print_map())
        return 0

    try:
        path = coordinator_state_root(central=central, subject=subject, artifact=artifact)
    except CrossCuttingStateRoot as exc:
        sys.stderr.write(exc.message + "\n")
        return 2
    except StateRootError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1

    sys.stdout.write(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
