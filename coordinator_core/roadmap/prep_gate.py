"""
coordinator_core.roadmap.prep_gate — the mise-prep authoring bar, evaluated.

Purpose: answers one question about one plan, from disk alone — **is every input
a fire-time driver would otherwise have to ask a human about DECLARED?** A plan
that clears the bar may be certified for a hands-off run; a plan that does not is
reported class by class, because the four classes are fixed in four different
places.

The bar is ONE rule, not four. "Nothing to declare" is itself a declaration —
which is why the spine's ``writes: []`` is a different value from an absent
``writes:`` (``spine_read.UNDECLARED``), why ``census: []`` is a plan asserting
it rests on no counted premise, and why an ``external_gate`` entry's
``requires:`` is an author saying which side of DR-127 their cross-repo
dependency falls on. The four report classes are a routing aid, not four bars.

  SPINE          ``read_spine()`` succeeds, every row carries an executable ``body``
                 (not a title restatement), no row carries ``UNDECLARED`` writes,
                 ``build_waves()`` returns without ``WaveCycleError``. EXECUTED,
                 never reviewed — the predicate is the engine's own reader
                 answering, not a human reading a spine and agreeing.
  CENSUS         ``census:`` present in frontmatter, every entry declaring
                 ``question`` + ``command`` + ``result``. ``census: []`` passes.
  EXTERNAL_DEPS  Every row whose declared paths leave this repo carries an
                 ``external_gate``; every uncleared gate declares ``requires:``.
                 BOTH ``requires:`` values withhold only their own ROW and the
                 plan certifies on the rows that remain. They stay
                 distinguishable in the detail line because they route
                 differently once withheld: ``landed-work`` waits for a peer's
                 landing, ``commit-in-owner-repo`` needs a cross-repo commit
                 dispatched under per-session assent. A row's
                 ``output-consumption-runtime`` ``depends_on_plan`` edge exempts
                 only the top-level segments the NAMED sibling row creates, and a
                 row still waiting on it is withheld; an edge that can never land
                 refuses as kind ``predecessor-plan-dangling``.
  CI_RETIRED     No schedulable row's ``writes:``/``writes_under:`` names a path
                 under ``.github/workflows/`` — GitHub Actions is retired
                 fleet-wide.
  EXECUTOR_COMMIT No schedulable executor-performed row's ``body`` code span runs
                 a commit or a deploy that needs a committed sha. Executors never
                 commit; the fix is to split at an EM-owned commit boundary (the
                 executor row writes, a ``performer: em`` row depending on it
                 commits, then deploys). Body code spans only, never prose.
  EXECUTOR_MERGE No schedulable executor-performed row's ``body`` code span runs
                 ``git merge`` other than ``--ff-only``; the subagent guard always
                 denies it. The fix is an EM-owned ``branch.merge_into_workstream``
                 row the executor row depends on.
  EXECUTOR_HEAVY No schedulable row routed to ``coordinator:executor`` has a
                 ``body`` code span or a ``verification`` string that
                 ``bash_guards._heavy_command_class.classify`` reports heavy
                 (the guard-heavy-command-admission predicate; a lone
                 ``tsc --noEmit`` is the guard's executor carve-out and passes).
                 The fix is ``agent_type: coordinator:test-runner`` on the row.
  TEST_RUNNER_OUT_OF_ROLE No schedulable row declaring ``agent_type:
                 coordinator:test-runner`` has a timing-measurement
                 ``change_kind`` or a code span / ``verification`` running a full
                 or broad suite. The fix is ``performer: em``.
  NATIVE_TEST    A plan writing C++ names no runnable test target (pytest, JS/TS spec or
                 ``ue:`` target) and carries no em-performed ``test_criterion:
                 {kind: ue-automation, tests: [...]}`` row, so the run would halt
                 ``tests_not_run`` after its workers ran.
  GITIGNORED_WRITES No schedulable row whose every declared ``writes:`` path lies
                 under a root the gated tree's ``.gitignore`` declares untracked
                 (a coded resolve is commit-proven, so it could never close). The
                 fix is a committed evidence path in ``writes:``.
  PRIME_EXIT     ``prime_exit_criterion`` with a non-empty ``statement`` and a
                 non-empty ``derived_from``, at EVERY size — not only M/L/XL.
  REGISTER       A plan carrying ``register_claims`` names a sizing that carries
                 a ``requirement_register``, every claimed row id exists in it,
                 and every deferred/waived row in it carries a ``ruling``. A plan
                 whose ``sizing_object`` is register-bearing must carry
                 ``register_claims``, and when it names that same sizing its
                 ``rows`` must cover every register row. No ``register_claims``
                 on a non-register-bearing plan is a pass; a malformed claim is
                 SCHEMA's.

Domain vocabulary: the bar, a report class, a verdict (PREPPED / NOT-PREPPED),
a withheld row, a declared-empty.

Consumed by ``coordinator_core.ops.plan_prep_gate`` (the ``plan.prep_gate`` op,
which reports) and ``coordinator_core.ops.plan_stamp_prepped`` (the
``plan.stamp_prepped`` op, which refuses on a non-PREPPED verdict and stamps the
four-field attest under a lock). This module registers nothing and writes
nothing.

Read-side twin, and the authority for every predicate here: coordinator-content-repo
``coordinator/bin/mise-prep-gate.py``. That script and this module must agree —
they answer the same question over two different corpora, and a verdict that
depends on which one ran is not a bar. Where a predicate is restated here it is
restated to the letter; where it necessarily differs (see ``fleet_siblings``) the
difference is named.

Four legs (``_created_roots``, the STALE-PREFIX candidate, the archive-write
SPINE check, and refusal collapsing) are ported from that script at coordinator-content-repo
sha ``fbc7bf2bb9f58ef84a11254ef71f0c9391b220f6``; see
``coordinator_core/roadmap/tests/test_prep_gate_four_legs.py`` for one fixture
per leg.

Spec backlink: coordinator-content-repo coordinator/docs/wiki/mise-prepped-authoring-bar.md
               coordinator-content-repo coordinator/docs/wiki/mise-prepped-attest.md
               .coordinator-local/memo-outbox/sent/mise-prepped-shape-ruling.md

Budget: pure reads, ZERO spawns, no git. One bounded read per plan plus the
engine's own pure spine readers; cost scales with plan COUNT, not corpus bytes.
ONE PLAN PER CALL is a budget decision, not a convenience — see ``gate_plan``
for the measurement that forces it and the corpus-census surface it routes to.

Negative-spec:
  - Does NOT stamp, write, or mutate anything. A closed gate is REPORTED here;
    refusing on it is the caller's act — the doctrine for any gate reader,
    for the same reason: an authorization decision behind a derived read
    silently blocks work when the read goes stale rather than mis-reporting it.
  - Does NOT collapse the four classes into a boolean. The per-class split IS the
    product: the corpus's dominant defect (no spine block at all) and its rarest
    (a spine the reader refuses) differ by an order of magnitude and are fixed in
    different places, and a boolean reports the first under the name of the
    second.
  - Does NOT re-run a declared ``census[].command``. This module is spawn-free by
    contract; re-asking HEAD the same question is fire-time work for the runner,
    which is the whole reason the command is recorded rather than the answer
    alone. The bar checks that the question is ASKABLE.
  - Does NOT scan narrative prose. No predicate here fires on the SHAPE of a
    sentence: a check that did would teach authors to phrase around it and could
    not say what was missing. Every leg reads a declared field.
  - Does NOT read ``surface:`` as a path. Its own schema description admits "a
    single path or SUBSYSTEM" and the corpus uses that licence for values that
    are not paths; ``surface:`` is read only by the sibling-NAME leg, where prose
    cannot accidentally spell a repo shortname.
  - Does NOT refuse a whole plan for a ``landed-work`` gate. That withholding is
    ROW granularity; refusing the plan would discard schedulable rows alongside
    the blocked one.
  - Does NOT spawn to learn fleet repo names. The machine-local registry is read
    as a file through ``coordinator_core._fleet_names``, never by running
    ``machine-local``; the fleet list below is only the source-tree default that
    read is unioned with.
  - Does NOT import ``coordinator_core.ops.*`` at module scope. The spine readers
    are imported inside the predicate that needs them, so a module under ``ops/``
    importing this one cannot pull ``ops/__init__`` back through itself.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import yaml

from coordinator_core.bounded_io import run_bounded
from coordinator_core.roadmap import census
from coordinator_core.roadmap.post_stamp_clause import (
    doc_approval_body_refusal,
    doc_approval_refusal,
    post_stamp_body_refusal,
    post_stamp_refusal,
    suite_tier_body_refusal,
    suite_tier_refusal,
)
from coordinator_core.roadmap.wiring_clause import wiring_clause_refusal

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: The two verdicts, spelled exactly as the read-side twin spells them —
#: consumers on both sides of the repo boundary compare these strings.
PREPPED = "PREPPED"
NOT_PREPPED = "NOT-PREPPED"

#: RETIRED, and named rather than deleted because its ABSENCE is the operative
#: rule: a reader who does not know this was retired reads a plan touching a
#: sibling repo as un-fireable and reinstates the whole-plan refusal. PM ruling —
#: a plan is not rejected because part of it needs code in another repo. That
#: work is withheld and routed, exactly as ``landed-work`` already was. Nothing
#: produces this verdict; the constant and ``EXIT_REFUSED`` stay reserved so no
#: consumer's string comparison or exit-code mapping shifts under them.
REFUSED = "REFUSED"

#: A target whose engine call raised something no predicate turns into a DEFECT
#: (a version-skewed engine, a renamed symbol). Computed PER PLAN here (not only
#: at the CLI batch boundary `prep_gate_cli.py` already guarded) so a caller
#: that gates one plan at a time — `coordinator/bin/mise-prep-gate.py :: prep_gate`
#: among them — sees the same ENGINE-ERROR / author-fix distinction the batch
#: door already made. Routes to PM/engineering, never to the plan author.
ENGINE_ERROR = "ENGINE-ERROR"

#: Report-class order. Fixed, because the refusal message enumerates in it and a
#: message whose line order varies per plan is harder to diff than one that does
#: not.
CLASS_ORDER = (
    "SPINE", "CENSUS", "EXTERNAL_DEPS", "PRIME_EXIT", "CI_RETIRED", "EXECUTOR_COMMIT",
    "EXECUTOR_HEAVY", "TEST_RUNNER_OUT_OF_ROLE", "NATIVE_TEST", "EXECUTOR_MERGE", "GITIGNORED_WRITES",
    "CAPABILITIES", "SOURCE_PIN", "ANCHOR", "SCHEMA", "RULINGS", "REGISTER", "DONE_CLAUSE",
)

#: ``classes["CAPABILITIES"]["kind"]`` for an absent ``capabilities`` key; the
#: spelling is the seam check's ``UNDECLARED_CAPS``, restated so the gate does
#: not import the seam module.
CAPABILITIES_UNDECLARED_KIND = "capabilities-undeclared"

#: ``external_gate[].requires`` — the discriminant the three-way split turns on.
#: ``condition:`` is reader-facing prose the schema itself says no consumer parses
#: for truth, so the split cannot be read off it without guessing at a sentence.
REQUIRES_COMMIT = "commit-in-owner-repo"
REQUIRES_LANDED = "landed-work"
REQUIRES_VALUES = (REQUIRES_LANDED, REQUIRES_COMMIT)

#: Fleet repo shortnames, the vocabulary ``external_gate[].owner_repo`` accepts.
#: This literal is the SOURCE-TREE vocabulary only. The publish depersonalize
#: scrub rewrites these names in the shipped mirror (duplicates and placeholders
#: such as ``coordinator-content-repo``), so the shipped constant cannot name the
#: operator's real siblings. ``fleet_siblings`` therefore unions it with the
#: basenames of the machine-local registry's ``repos.*`` and
#: ``engine.working_repos.*`` paths (``_fleet_names``), read straight from the
#: TOML files — never by spawning ``machine-local``.
#:
#: EVERY FLEET NAME, INCLUDING THE DOCTRINE REPO'S, and the read-side twin's
#: ``SIBLING_REPOS`` carries the same eight. Neither half hard-omits a name:
#: both run over whichever repo the caller stands in, so the repo's own name is
#: subtracted at CALL time (``fleet_siblings``) rather than at authoring time. A
#: hard omission would be right only for a gate that could run over one corpus
#: alone; a gate that takes a repo root and finds the doctrine repo a sibling
#: must be able to name it.
FLEET_REPOS = (
    "agent-klabauter",
    "agent-klabauter",
    "project-rag",
    "coordinator-claude",
    "claude-unreal-holodeck",
    "example-cockpit-repo",
    "example-market-data-repo",
    "DoE-claude",
    "project-rag-ue-addon",
)

#: Keys every ``census[]`` entry declares. Presence-and-non-blank, never a value
#: check — the command is recorded so a runner can re-ask it, not so this module
#: can answer it.
CENSUS_ENTRY_KEYS = ("question", "command", "result")

#: Keys a typed (``kind:``) census entry declares in place of ``command``; its
#: field shape is ``census.typed_defect``, still presence-and-shape only.
CENSUS_TYPED_ENTRY_KEYS = ("question", "result")

#: Scaffold placeholders. A key whose value is still the generator's marker is
#: PRESENT and NON-BLANK, so every predicate here that tests "non-empty" would
#: pass it — which is the one way a live-emitted stub could clear this bar
#: without an author ever having answered it. That is the form-filling failure
#: the bar exists to prevent, so the markers are named and refused.
#:
#: This is what lets the PRODUCER emit `prime_exit_criterion` live (as
#: `coordinator/templates/plans/plan.md.tmpl` already does) instead of commented
#: out: a plan is then born with the key present and visibly unanswered, and the
#: gate still refuses it until it is answered. Key-absent and key-placeholder are
#: reported as different defects because the repairs differ — one adds a key, the
#: other replaces a marker.
PLACEHOLDER_MARKERS = ("<REPLACE:", "<replace:", "REPLACE ME", "TODO:", "TBD")


def is_placeholder(value: Any) -> bool:
    """True when ``value`` is still a scaffold marker rather than an answer.

    Substring, not prefix: a marker survives YAML block-scalar folding with
    leading whitespace and trailing prose around it.
    """
    if not isinstance(value, str):
        return False
    return any(marker in value for marker in PLACEHOLDER_MARKERS)


# ---------------------------------------------------------------------------
# Per-corpus inputs
# ---------------------------------------------------------------------------


def fleet_siblings(repo_root: Path) -> tuple:
    """``FLEET_REPOS`` minus the repo the scan is standing in.

    The discriminant is the worktree directory's own NAME, which is the only
    repo-identity fact available without a registry read. A row naming the repo
    it already lives in is a ``depends_on`` edge mis-spelled as a path, not a
    cross-repo dependency, and reporting it as one would fire the DR-127 leg on
    every plan that cites its own tree by name. That reasoning is why the
    subtraction happens; it is not a reason to omit a name from ``FLEET_REPOS``,
    because the repo being stood in changes per invocation and the constant does
    not.

    Case-folded, for the reason ``_path_leaves_repo`` folds case: a clone at
    ``coordinator-content-repo/`` and one at ``coordinator-content-repo/`` are the same repo, and a
    subtraction that missed on case would report every self-naming row in one of
    them as a cross-repo dependency.
    """
    from coordinator_core._fleet_names import sibling_repo_names

    own = repo_root.name.casefold()
    return tuple(n for n in sibling_repo_names(FLEET_REPOS) if n.casefold() != own)


def repo_root_names(repo_root: Path) -> frozenset:
    """Top-level entry names in ``repo_root``, for the ROOT-EXISTENCE leg.

    Read once per scan rather than per row: a directory listing is cheap, and
    doing it per path would turn a whole-corpus sweep into a stat storm on a
    shared box.
    """
    def _list() -> frozenset:
        return frozenset(entry.name for entry in repo_root.iterdir())

    try:
        names = run_bounded(f"root-iterdir:{repo_root}", _list, deadline=REPO_SCAN_DEADLINE_SECS, default=None)
    except OSError:
        return frozenset()
    if names is None:
        _scan_stalled("repo_root_names", repo_root)
        return frozenset()
    return names


# Healthy scans finish in single-digit ms; a stalled drive is dropped, never waited on
# (stall dumps 20261109T131053Z/131145Z: an iterdir/stat sweep held a pool worker 11.3s).
REPO_SCAN_DEADLINE_SECS = 1.0
REPO_SCAN_STALLED_ADVISORY = "repo_scan_stalled"


def _scan_stalled(scan: str, repo_root: Path) -> None:
    try:
        sys.stderr.write(
            f"prep_gate: {REPO_SCAN_STALLED_ADVISORY}: {scan} over {repo_root} exceeded "
            f"{REPO_SCAN_DEADLINE_SECS}s; ROOT-EXISTENCE runs without it\n"
        )
    except Exception:
        pass


def repo_nested_names(repo_root: Path, root_names: frozenset) -> Dict[str, tuple]:
    """Second-level directory names in ``repo_root``, mapped to the root entries
    holding them — the STALE-PREFIX candidate for the ROOT-EXISTENCE leg.

    Ported from coordinator-content-repo ``coordinator/bin/mise-prep-gate.py``
    (``_repo_nested_names``) at sha ``fbc7bf2bb9f58ef84a11254ef71f0c9391b220f6``.

    A value like ``cross-repo/inbox/x`` names a first segment this repo does
    not have at its root, but ``cross-repo`` exists one level down under
    ``state/``. That is a path written against a remembered layout, not a
    write into another team's tree, and the two take opposite repairs — one
    moves the prefix, the other declares an ``external_gate``. Reported as an
    undeclared cross-repo dependency, the author goes looking for a gate to
    add and the stale path survives the fix.

    One ``iterdir`` per root entry, read once per scan on the same reasoning
    ``repo_root_names`` gives: the depth is bounded by the root listing, and
    doing it per row would turn a corpus sweep into a stat storm. A name under
    more than one root entry is ambiguous and carries every parent, so the
    detail line offers candidates rather than asserting one.
    """
    def _scan() -> Dict[str, tuple]:
        nested: Dict[str, list] = {}
        for name in root_names:
            if name.startswith("."):
                continue
            try:
                children = [entry.name for entry in (repo_root / name).iterdir() if entry.is_dir()]
            except OSError:
                continue
            for child in children:
                nested.setdefault(child, []).append(name)
        return {child: tuple(sorted(parents)) for child, parents in nested.items()}

    try:
        found = run_bounded(f"nested-iterdir:{repo_root}", _scan, deadline=REPO_SCAN_DEADLINE_SECS, default=None)
    except OSError:
        return {}
    if found is None:
        _scan_stalled("repo_nested_names", repo_root)
        return {}
    return found


def repo_gitignored_roots(repo_root: Path) -> frozenset:
    """Top-level names ``repo_root``'s own ``.gitignore`` declares untracked —
    the GITIGNORE-ROOT exemption for the ROOT-EXISTENCE leg.

    Bug 8b41ec70da55 (example-cockpit-repo): a row reading
    ``node_modules/@anthropic-ai/claude-agent-sdk/sdk.d.ts`` was flagged as a
    nameless cross-repo write only because ``pnpm install`` had not run in the
    checkout being scanned — a first segment absent from ``root_names`` for
    install-state reasons, not because it names another team's tree. The
    verdict must not depend on install state, so the discriminant is read off
    the tree's own ``.gitignore`` rather than the directory listing — a
    first segment the repo itself declares it does not track is a
    build/install artifact of THIS repo.

    Literal top-level lines only (no glob expansion, no ``!`` negation, no
    nested-``.gitignore`` walk): the exemption exists for the specific
    "an installed dependency directory is declared ignored at the root"
    shape, and widening it to interpret gitignore glob syntax would let an
    author suppress this leg with a pattern that also happens to match a
    genuine sibling path.
    """
    gitignore = repo_root / ".gitignore"
    try:
        lines = gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return frozenset()
    roots: set = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("!"):
            continue
        normalized = stripped.replace("\\", "/").strip("/")
        if normalized and "/" not in normalized:
            roots.add(normalized)
    return frozenset(roots)


# ---------------------------------------------------------------------------
# Verdict primitives
# ---------------------------------------------------------------------------


#: kind -> (mechanical, repair template). Mechanical means a deterministic edit to
#: the plan file needing no judgment about the work; ``{detail}`` is the finding's
#: own detail, which names the offending paths. An unlisted kind (census counts,
#: premises, scope, engine errors, exception-named kinds) is (False, None).
# invariant: prep_gate's import closure must not pull coordinator_core.ops
# (test_import_closure_gains_no_ops_module). The slot is filled in _repair_fields.
_ANCHOR_GRAMMAR_SLOT = "__ANCHOR_GRAMMAR__"

_FINDING_CLASSIFICATION: Dict[str, Any] = {
    "external-dep-undeclared": (
        True,
        "edit external_gate: declare each external path, or move a sibling repo's "
        "path out of reads_at_head and quote it inline in the body — {detail}",
    ),
    "prime-exit-suite-tier": (
        True,
        "edit prime_exit_criterion statement: name the behaviour and the tests "
        "covering the touched files, not a suite tier — {detail}",
    ),
    "prime-exit-doc-approval": (
        True,
        "edit the prime_exit_criterion statement or the named row's `acceptance:`: drop the "
        "approval of a doc and name the check that proves its content — {detail}",
    ),
    "prime-exit-unwired": (
        True,
        "edit the prime_exit_criterion statement: name the entry point (`coordinator-invoke <op>`) "
        "and a runnable check (`python -m pytest <test file>` passes) — {detail}",
    ),
    "test-runner-out-of-role-row": (
        True,
        "per named row: if it writes nothing, add `performer: em`; if it writes files, keep its "
        "writes, remove the full-suite or timing command from it, and add a new `performer: em` "
        "verify row carrying that command with `depends_on` the writing row — {detail}",
    ),
    "register-citations": (
        True,
        "set `register_rows` on each named spine row to the claimed ids its own "
        "`traces_to_brief`/body already cites; give an orphan claimed id to the row whose "
        "trace quotes that row's source_text — {detail}",
    ),
    "done-clause-unmapped": (
        True,
        "append the clause verbatim to the named row's `acceptance:` beside its existing "
        "command — {detail}",
    ),
    "anchor-check-malformed": (
        True,
        "rewrite each named check as grep -c -F '<exact text>' <file> or a real regex with .*; "
        "rerun it at HEAD; never delete the premise — {detail}",
    ),
    "anchor-check-mismatch": (
        True,
        "rerun each named check at HEAD: fix the pattern, or correct the claim if the premise "
        "is false — {detail}",
    ),
    "anchor-check-unevaluable": (
        True,
        "rewrite each named check into the in-process form (no shell operator, no pipe): "
        + _ANCHOR_GRAMMAR_SLOT
        + ". A check that already parses in that form is left as written; only its pattern or "
        "expect is corrected. Rerun it at HEAD until its output meets expect — {detail}",
    ),
    "census-unscreenable": (
        True,
        "rewrite each named census entry's command into the allowed form (" + census.ALLOWED_FORM + "): "
        "drop `$( )` and backticks by piping the inner command, split a loop into N entries or "
        "one `grep -c` / `find | wc -l`, and move a live check (`node`, `gh`, `claude`, a running "
        "service) to the body's `## Execution-time evidence` list verbatim, keeping its question "
        "in the body. Keep each entry's `question`; rerun the rewritten command and set `result` "
        "to its output with `at <short HEAD sha>`; never delete an entry or a premise — {detail}",
    ),
}


def _repair_fields(status: str, kind: Optional[str], detail: str) -> Dict[str, Any]:
    mechanical, template = (False, None)
    if status in ("DEFECT", "REFUSE") and kind:
        mechanical, template = _FINDING_CLASSIFICATION.get(kind, (False, None))
    if mechanical and template and _ANCHOR_GRAMMAR_SLOT in template:
        from coordinator_core.ops import _anchor_check

        grammar = _anchor_check.GRAMMAR.replace("{", "{{").replace("}", "}}")
        template = template.replace(_ANCHOR_GRAMMAR_SLOT, grammar)
    repair = template.format(detail=detail) if mechanical and template else None
    return {"mechanical": bool(repair), "repair": repair}


def _pass(detail: str, withheld: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "status": "PASS", "kind": None, "detail": detail, "withheld": withheld or [],
        **_repair_fields("PASS", None, detail),
    }


def _defect(kind: str, detail: str, withheld: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "status": "DEFECT", "kind": kind, "detail": detail, "withheld": withheld or [],
        **_repair_fields("DEFECT", kind, detail),
    }


#: RETIRED with the REFUSED verdict it produced, and kept as the one shape that
#: reaches it, so a predicate reintroducing a whole-plan refusal has to name this
#: helper and be seen doing it rather than inventing a second refusal path. No
#: predicate calls it; see ``REFUSED`` for the ruling.
def _refuse(kind: str, detail: str, withheld: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "status": "REFUSE", "kind": kind, "detail": detail, "withheld": withheld or [],
        **_repair_fields("REFUSE", kind, detail),
    }


# ---------------------------------------------------------------------------
# Predicate: SPINE
# ---------------------------------------------------------------------------

#: SPINE defect kind for a spine that reads but leaves nothing to dispatch; ``plan.readiness_verdict``
#: keys on it to carry the defect's detail (the EM-owned row ids) into its reason.
ZERO_DISPATCHABLE_KIND = "zero-dispatchable-rows"

#: SPINE defect kind for a code-edit row with no writes and no direct epistemic-premise edge
#: naming the row whose premise-record supplies them, even when transitively held.
CODE_EDIT_WRITES_UNDECLARED_KIND = "code-edit-writes-undeclared"


def _starved_chain_detail(excluded: list) -> str:
    """`; root <id> (<reason>) starves <row> (via <chain>), ...; split ...` over the
    `withheld_by_owed_dependency` exclusions `read_spine` recorded, grouped by root.
    Empty when no row is withheld by an owed root."""
    prefix = "transitively gated via depends_on -> "
    by_root: Dict[str, Dict[str, Any]] = {}
    for entry in excluded or []:
        if entry.get("reason") != "withheld_by_owed_dependency":
            continue
        group = by_root.setdefault(
            str(entry.get("root")), {"reason": entry.get("root_reason"), "rows": []}
        )
        chain = str(entry.get("detail") or "").removeprefix(prefix).split(";")[0]
        group["rows"].append(f"{entry.get('id')} (via {chain})")
    if not by_root:
        return ""
    roots = "; ".join(
        f"root {root} ({group['reason']}) starves {', '.join(group['rows'])}"
        for root, group in by_root.items()
    )
    return f"; {roots}; split the gated execution row off: recording rows must not depend_on it"


def _spine(
    plan_path: Path,
    text: str,
    repo_root: Optional[Path] = None,
    plan_edge_cache: Optional[dict] = None,
) -> Dict[str, Any]:
    """``read_spine()`` + ``build_waves()``, EXECUTED. Never a review of shape.

    The absent-block case is reported separately from a parse error because the
    fixes differ and the counts differ by an order of magnitude. Collapsing them
    would report the corpus's dominant defect under the name of its rarest.

    ``read_spine`` re-reads ``plan_path`` rather than accepting ``text`` — that is
    its contract, and the one caller that holds bytes under a lock
    (``plan.stamp_prepped``) reads the same file it locked, so the two agree by
    construction. Not worth a second spine parser to avoid one bounded read.
    """
    from coordinator_core.ops.dispatch_emit.spine_read import (
        UNDECLARED,
        DanglingPlanDependencyError,
        InvalidChangeKindError,
        SpineReadError,
        em_owned_rows,
        executable_body,
        load_rows_memo,
        read_spine,
    )
    from coordinator_core.ops.dispatch_emit.wave_map import (
        WaveCycleError,
        _compute_held_out,
        _predecessors,
        build_waves,
    )

    from coordinator_core.frontmatter.body_blocks import LocateStatus

    # A raw substring test over the UNBLANKED body falls through to `read_spine()`
    # for a plan whose only ```yaml plan-tasks``` token lives inside an HTML
    # comment -- `coordinator-doc-new` scaffolds every new plan with exactly this
    # shape as documentation. `load_rows`/`locate_fenced_block` already blank
    # comments before matching, so the same reader used for EXTERNAL_DEPS'
    # `raw_spine_rows` decides presence here too, instead of a second, cheaper,
    # comment-blind guess.
    if load_rows_memo(text).status is LocateStatus.ABSENT:
        return _defect(
            "spine-absent",
            "no ```yaml plan-tasks block — a plan with no spine declares no scope to schedule",
        )
    from coordinator_core.ops.dispatch_emit.spine_read import (
        _UNDECLARED_GATE_KEY,
        KNOWN_ROW_KEYS,
    )

    # A key the reader neither consumes nor aliases (`ROW_KEY_ALIASES` spellings sit in
    # KNOWN_ROW_KEYS and read as their canonical key, so they pass) is dropped silently at stage.
    # `awaiting_gate` is exempt: read_spine refuses it with its own remedy (use external_gate).
    unknown = [
        f"{row.get('id', '?')}: {key}"
        for row in load_rows_memo(text).rows
        if isinstance(row, dict)
        for key in row
        if key not in KNOWN_ROW_KEYS and key != _UNDECLARED_GATE_KEY
        and key is not True and key != "on"  # YAML 1.1 reads an unquoted `on:` as boolean True
    ]
    if unknown:
        return _defect(
            "unknown-row-key",
            "plan-row key(s) the spine reader does not consume: " + "; ".join(unknown[:8])
            + " (rename to a known key or drop it)",
        )
    conflicting_routes = [
        str(row.get("id", "?"))
        for row in load_rows_memo(text).rows
        if isinstance(row, dict)
        and row.get("disposition", "open") == "open"
        and row.get("agent_type") == "coordinator:executor"
        and row.get("em_run") is True
    ]
    if conflicting_routes:
        return _defect(
            "conflicting-executor-route",
            "Rows " + ", ".join(conflicting_routes)
            + " declare both coordinator:executor and em_run: true. Choose one performer "
            "and keep any needs_slot admission requirement.",
        )
    from coordinator_core.ops.dispatch_emit.spine_read import _is_memo_send_row, memo_row_slug

    slugless = [
        str(row.get("id", "?"))
        for row in load_rows_memo(text).rows
        if isinstance(row, dict)
        and _is_memo_send_row(row)
        and row.get("disposition", "open") == "open"
        and row.get("performer") != "em"
        and memo_row_slug(row) is None
    ]
    if slugless:
        return _defect(
            "memo-send-slugless",
            f"open memo-send rows with no memo slug: {', '.join(slugless)} "
            "(set `receipt: <slug>`; a memo disposition is a memo.transition row per memo)",
        )
    excluded: list = []
    try:
        rows = read_spine(plan_path, exclusions=excluded, plan_edge_cache=plan_edge_cache)
    except DanglingPlanDependencyError:
        return _defect(
            "predecessor-plan-dangling",
            "spine not evaluated past a dangling depends_on_plan edge — EXTERNAL_DEPS names each",
        )
    except InvalidChangeKindError as exc:
        return _defect(type(exc).__name__, str(exc).strip().splitlines()[0])
    except SpineReadError as exc:
        return _defect(type(exc).__name__, str(exc).strip().splitlines()[0][:300])
    # Zero rows with nothing owed is a plan whose work is done, held or voided: it certifies.
    # Zero rows with rows owed by the EM and nothing waiting behind them is what `ask.stage` hands
    # over at fire time (`owed_handover`), so the gate passes it; a row waiting behind an owed root
    # still needs the plan split. Roots held
    # only by an unlanded `depends_on_plan`, and EM rows behind them, are dispatchable-later:
    # `em_owned_rows` drops an owed row whose own predecessors are still blocked.
    from coordinator_core.roadmap.post_publish_coupling import KIND as _COUPLING_KIND
    from coordinator_core.roadmap.post_publish_coupling import coupling_findings

    coupled = coupling_findings(load_rows_memo(text).rows)
    if coupled:
        return _defect(
            _COUPLING_KIND,
            " | ".join(f["message"] for f in coupled)[:600],
            withheld=sorted({f["row"] for f in coupled}),
        )
    owed = em_owned_rows(excluded)
    if not rows and owed:
        from coordinator_core.ops.dispatch_emit.ask_stage import _is_closed_exclusion
        from coordinator_core.ops.dispatch_emit.em_owed_halt import owed_handover

        try:
            plan_rel = plan_path.relative_to(repo_root).as_posix() if repo_root is not None else plan_path.as_posix()
        except ValueError:
            plan_rel = plan_path.as_posix()
        raw_by_id = {
            r.get("id"): r for r in load_rows_memo(text).rows if isinstance(r, dict) and isinstance(r.get("id"), str)
        }
        handover = owed_handover(plan_rel, [e for e in excluded if not _is_closed_exclusion(e)], raw_by_id)
        if handover is not None and not handover["waiting"]:
            return _pass(f"no row to dispatch; handed to the EM: {', '.join(owed)}")
        return _defect(
            ZERO_DISPATCHABLE_KIND,
            f"the spine derives zero dispatchable rows; owed by the EM: {', '.join(owed)}"
            + _starved_chain_detail(excluded),
        )
    # A row held out of the emit already -- because an earlier row's `epistemic-premise`
    # depends_on edge decides its writes, directly OR transitively through a chain of
    # non-epistemic-premise edges -- declares nothing a fire-time driver must resolve, since
    # `dispatch_emit.emit`/`build_waves` never requires its writes either. Ported from coordinator-content-repo
    # `coordinator/bin/mise-prep-gate.py`'s `_spine` (code-reviewer Finding 1,
    # 2026-09-08-hoexec-close/mise-prep-gate.md): a direct-edge-only check misses route 2 of
    # `_compute_held_out`'s walk, so the full transitive predecessor graph is passed here too.
    held = _compute_held_out(rows, _predecessors(rows))
    undeclared = [row.id for row in rows if row.writes is UNDECLARED and row.id not in held]
    if undeclared:
        return _defect(
            "writes-undeclared",
            f"rows with no writes: {', '.join(undeclared)} "
            "(a row that writes nothing declares `writes: []`; a row whose files an earlier "
            "row decides declares an epistemic-premise `depends_on` edge instead)",
        )
    no_derivation = [
        row.id for row in rows
        if row.change_kind == "code-edit"
        and row.writes is UNDECLARED
        and not row.writes_under
        and not any(
            isinstance(edge, dict) and edge.get("gate_kind") == "epistemic-premise"
            for edge in row.depends_on
        )
    ]
    if no_derivation:
        return _defect(
            CODE_EDIT_WRITES_UNDECLARED_KIND,
            f"code-edit rows with no writes and no direct epistemic-premise edge: "
            f"{', '.join(no_derivation)} (declare `writes:`, or add an epistemic-premise "
            "`depends_on` edge to the row whose premise-record carries writes)",
        )
    try:
        waves = build_waves(rows)
    except WaveCycleError as exc:
        return _defect("wave-cycle", str(exc).strip().splitlines()[0][:300])
    no_body = [row.id for row in rows if not executable_body(row.title, row.body)]
    if no_body:
        return _defect(
            "body-absent",
            f"rows with nothing to execute: {', '.join(no_body)} "
            "(a row's `body:` states the work, not only its title)",
            withheld=no_body,
        )
    archive_defect = _archive_writes_refused_in_wave(rows)
    if archive_defect is not None:
        return archive_defect
    shape_defect = _writes_shape_refused_at_emit(rows, repo_root)
    if shape_defect is not None:
        return shape_defect
    scratch_defect = _scratch_outputs_undeclared(rows, text)
    if scratch_defect is not None:
        return scratch_defect
    dr_defect = _new_dr_number_pinned(rows, repo_root)
    if dr_defect is not None:
        return dr_defect
    unordered = _consumes_not_after_producer(waves)
    if unordered:
        return _defect(
            "consumes-unordered",
            f"{len(unordered)} consumed path(s) are written by a row that does not land in a "
            "strictly earlier wave: " + "; ".join(unordered[:6])
            + ("; ..." if len(unordered) > 6 else "")
            + " (add a `depends_on` edge from the consumer to the producer; a "
            "producer that is the consumer's own descendant cannot be ordered by a derived edge)",
            withheld=sorted({item.split(" ", 1)[0] for item in unordered}),
        )
    unroutable, first = _unroutable_rows(waves)
    if unroutable:
        return _defect(type(first).__name__, str(first).strip()[:300], withheld=unroutable)
    return _pass(f"{len(rows)} dispatchable row(s) across {len(waves)} wave(s)")


_NEW_DR_WRITE_RE = re.compile(r"^docs/decisions/(DR-\d+)[-.]")


def _new_dr_number_pinned(rows: List[Any], repo_root: Optional[Path]) -> Optional[Dict[str, Any]]:
    """A row that writes a DR file whose number no existing decision carries
    has picked that number itself, and two plans picking independently land
    the same one. The number is allocated at write time
    (``coordinator-doc-new --type decision``), so the row declares the
    directory instead."""
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED

    if repo_root is None:
        return None
    decisions = Path(repo_root) / "docs" / "decisions"

    def _list_existing() -> set:
        return {
            m.group(1)
            for entry in decisions.iterdir()
            for m in [_NEW_DR_WRITE_RE.match(f"docs/decisions/{entry.name}")]
            if m
        }

    if not decisions.exists():
        sys.stderr.write(f"prep_gate: DR number check skipped, {decisions} absent\n")
        return None
    try:
        existing = run_bounded(f"dr-iterdir:{decisions}", _list_existing, default=None)
    except OSError:
        existing = None
    if existing is None:
        sys.stderr.write(f"prep_gate: DR number check skipped, {decisions} unreadable within deadline\n")
        return None
    pinned = [
        f"{row.id} ({value})"
        for row in rows
        if row.writes is not UNDECLARED
        for value in row.writes
        for match in [_NEW_DR_WRITE_RE.match(str(value).replace("\\", "/"))]
        if match and match.group(1) not in existing
    ]
    if not pinned:
        return None
    return _defect(
        "dr-number-pinned",
        f"rows pinning a new DR number: {', '.join(pinned)[:260]} — numbers are minted at "
        "write time, so plans that pick one collide. Fix: declare "
        "`writes_under: [docs/decisions/]` and create the record with "
        "`coordinator-doc-new --type decision`.",
    )

def _consumes_not_after_producer(waves: Sequence[Sequence[Any]]) -> List[str]:
    """``"<consumer> consumes <path> written by <producer>"`` for every ordering
    read (``reads:`` / ``consumes:``) none of whose producing rows lands in a
    strictly EARLIER wave than the consumer.

    The invariant is checked on the BUILT waves, not on declared ``depends_on``
    edges: ``wave_map._predecessors`` derives read-after-write edges, so a
    ``consumes:`` path is normally ordered without a hand-declared edge. It is
    left unordered only when that derivation was dropped -- the consumer is a
    declared ancestor of the producer -- and the Workflow then runs consumer and
    producer together. A path no row writes (a pre-existing file) is never a
    finding; ``reads_at_head:`` never orders and is not read here.
    """
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
    from coordinator_core.ops.dispatch_emit.wave_map import _is_ancestor, _normalize_path

    wave_of = {row.id: index for index, wave in enumerate(waves) for row in wave}
    producers = [
        (
            row,
            {_normalize_path(p) for p in row.writes} if row.writes is not UNDECLARED else set(),
            [_normalize_path(p) for p in row.writes_under],
        )
        for wave in waves
        for row in wave
    ]
    found: List[str] = []
    for wave in waves:
        for consumer in wave:
            for path in consumer.reads:
                norm = _normalize_path(path)
                writers = [
                    producer
                    for producer, written, prefixes in producers
                    if producer.id != consumer.id
                    and (
                        norm in written
                        or any(
                            norm == pre or _is_ancestor(pre, norm) or _is_ancestor(norm, pre)
                            for pre in prefixes
                        )
                    )
                ]
                # A path written twice (scaffold early, finalize late) is satisfied
                # by its earliest writer; only a path with NO earlier writer runs
                # beside its producer.
                if writers and all(wave_of[w.id] >= wave_of[consumer.id] for w in writers):
                    found.extend(
                        f"{consumer.id} consumes {path} written by {w.id}" for w in writers
                    )
    return found


def _archive_writes_refused_in_wave(rows: List[Any]) -> Optional[Dict[str, Any]]:
    """A dispatched row writing under ``archive/`` is BLOCKED in-wave: the
    engine's ``block_subagent_archive_write`` refuses every subagent write
    there outside its carve-outs, so the row's executor cannot land it.

    Restated from coordinator-content-repo ``coordinator/bin/mise-prep-gate.py``'s
    ``writes-archive-refused-in-wave`` leg (2026-09-11, reported by
    example-store-repo-fb, whose mise run halted on a chunk writing
    ``archive/specs/...``). The guard's own allow-predicates are CALLED, not
    restated; operator rows never reach here, since ``read_spine`` excludes
    them before this function's caller sees ``rows``.

    Checks BOTH ``writes:`` (concrete paths) and ``writes_under:`` (prefixes,
    for names chosen at run time — what archiving a resolved memo into a
    dated directory does). The guard's carve-outs are file-shaped
    (``.../<date>.md$``) and cannot be evaluated against a directory prefix,
    which is not a gap in this check: a prefix declares the NAMES are chosen
    later, so nothing here can know whether they will land inside a carve-out,
    and the guard refuses in-wave whenever they do not.
    """
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
    from coordinator_core.write_guards.block_subagent_archive_write import (
        refuses_path as _guard_refuses,
    )

    archive_writes = [
        f"{row.id} ({value})"
        for row in rows
        if row.writes is not UNDECLARED
        for value in row.writes
        if _guard_refuses(str(value))
    ]
    archive_writes += [
        f"{row.id} ({prefix}, writes_under)"
        for row in rows
        for prefix in getattr(row, "writes_under", ()) or ()
        if _guard_refuses(str(prefix))
    ]
    if not archive_writes:
        return None
    return _defect(
        "writes-archive-refused-in-wave",
        f"rows writing under archive/: {', '.join(archive_writes)[:260]} — "
        "block_subagent_archive_write refuses these to every dispatched executor. Fix: "
        "mark the row `execution_mode: operator` so the EM applies it, or move the write "
        "out of archive/. A value tagged `writes_under` names a PREFIX, so the guard's "
        "file-shaped carve-outs cannot be checked against it — concretize into `writes:` "
        "if the row only ever writes carve-out-shaped names.",
    )


SCRATCH_OUTPUTS_UNDECLARED_KIND = "scratch-outputs-undeclared"

_EVIDENCE_ASK_RE = re.compile(
    r"\b(retain|keep|save|record|capture|persist|dump)\b[^.\n]{0,60}\b(replay inputs?|metrics|measurements?|evidence(?! ledger))",
    re.IGNORECASE,
)


def _scratch_outputs_undeclared(rows: List[Any], text: str) -> Optional[Dict[str, Any]]:
    """SPINE defect for a ``writes: []`` row asking to retain replay inputs or metrics with no scratch_outputs."""
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED, load_rows_memo

    raw_by_id = {
        str(raw.get("id")): raw
        for raw in load_rows_memo(text).rows
        if isinstance(raw, dict)
    }
    flagged: List[str] = []
    for row in rows:
        if row.writes is UNDECLARED or row.writes or row.writes_under or getattr(row, "scratch_outputs", ()):
            continue
        raw = raw_by_id.get(str(row.id), {})
        haystack = f"{row.body or ''}\n{raw.get('acceptance') or ''}"
        if _EVIDENCE_ASK_RE.search(haystack):
            flagged.append(str(row.id))
    if not flagged:
        return None
    return _defect(
        SCRATCH_OUTPUTS_UNDECLARED_KIND,
        "; ".join(
            f"row {rid} asks for replay inputs or metrics but declares no scratch_outputs; "
            f"add scratch_outputs: [run_dir:evidence/evidence.json]"
            for rid in flagged
        ),
        withheld=flagged,
    )


def _writes_shape_refused_at_emit(
    rows: List[Any], repo_root: Optional[Path]
) -> Optional[Dict[str, Any]]:
    """A live row whose ``writes:`` entry is glob- or directory-shaped
    certifies here and is refused later, at ``dispatch.emit`` time:
    ``inventory_mint.py``'s ``_refuse_if_glob``/``_refuse_if_directory_shaped``
    raise on exactly these two shapes when minting a spine, and
    ``pathspec.py``'s ``DirectoryShapedWriteError`` (via ``_declared_paths``)
    raises the trailing-separator case again when an already-authored spine
    reaches emit. A bare path naming an existing directory passes emit and
    halts at the emitted workflow's claimability preflight instead, after an
    executor is spent (claude-klabauter#45 class B): its scoped-commit
    pathspec would stage every unrelated dirty file beneath it. Every one of
    these refusals fires AFTER this bar has already stamped
    ``mise_prepped_*`` — moving the check here catches it before the stamp,
    not after (example-retrieval-repo, 2026-09-07: 12 certified rows carried a
    directory-shaped write; DR-*-terminal-test-phase-refuse-vs-omit.md
    carried a bare glob).

    Glob detection reuses ``inventory_mint.is_glob_pathspec``, the commit
    preflight's own rule, so an App Router segment (``[id]``, ``(main)``)
    certifies here exactly when it commits there. Directory-shape
    detection reuses ``inventory_mint._refuse_if_directory_shaped``'s own
    two-spelling rule (trailing ``/``/``\\``, OR an existing directory on
    disk at ``repo_root`` — never ``pathspec.py``'s narrower trailing-
    separator-only check, which is deliberately NOT an on-disk test because
    spine derivation there must not depend on worktree state; THIS bar runs
    at authoring/certification time, when reading the worktree is exactly
    the point).

    Only rows ``read_spine`` already scheduled (open disposition, not
    deferred) reach here — a closed row is never dispatched, so nothing it
    declares is ever resolved by a driver.
    """
    from coordinator_core.ops.dispatch_emit.inventory_mint import is_glob_pathspec
    from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED

    root = repo_root or Path.cwd()
    # Two kinds, not one: a TRAILING SEPARATOR (`/` or `\`) is `pathspec.py`'s own
    # `DirectoryShapedWriteError` shape and is refused earliest, at spine-derivation
    # time -- its own kind (`writes-directory-shaped`) names that specifically. A
    # glob or a BARE path that merely happens to name an existing directory on this
    # worktree is caught later, at the emitted workflow's claimability preflight
    # (claude-klabauter#45 class B) -- `writes-unreadable-at-emit`. Distinguished
    # because the fix line is the same for both but the failure surface differs,
    # and a caller keying on `kind` must be able to tell which check actually fired.
    directory_shaped: List[str] = []
    unreadable: List[str] = []
    for row in rows:
        if row.writes is UNDECLARED:
            continue
        for value in row.writes:
            text = str(value)
            if is_glob_pathspec(text):
                unreadable.append(f"{row.id} ({text!r}, glob pathspec)")
                continue
            if text.endswith("/") or text.endswith("\\"):
                directory_shaped.append(f"{row.id} ({text!r}, directory-shaped)")
            elif (root / text).is_dir():
                unreadable.append(f"{row.id} ({text!r}, directory-shaped)")
    fix = (
        "Fix: name the files this row actually writes, or declare `writes_under: <dir>/` "
        "if the row chooses the filename at run time. Do not strip the trailing separator "
        "and leave a bare directory name — that clears this check and then strands the "
        "wave at the same directory-shaped write, one step later."
    )
    if directory_shaped:
        return _defect(
            "writes-directory-shaped",
            f"rows with a directory-shaped writes: entry (trailing separator): "
            f"{', '.join(directory_shaped)} — pathspec.py refuses this at spine-derivation "
            f"time. {fix}",
        )
    if unreadable:
        return _defect(
            "writes-unreadable-at-emit",
            f"rows with a glob or an existing-directory writes: entry: {', '.join(unreadable)} "
            "— the dispatch path refuses both shapes (inventory_mint.py at emit; an existing "
            f"directory at the emitted workflow's preflight). {fix}",
        )
    return None


def _unroutable_rows(waves: Sequence[Sequence[Any]]) -> "tuple[List[str], Optional[Exception]]":
    """The rows the emitter would refuse to route, judged by the emitter itself.

    ``emit._row_agent_type`` and ``emit.resolve_agent_model`` raise one of
    ``emit.ROW_ROUTING_ERRORS`` on a static spine fact (an unroutable type, or
    one with no resolvable model). Calling both here means a plan the gate
    certifies is one the emitter will route (coordinator-content-repo#75).
    """
    from coordinator_core.ops.dispatch_emit import emit

    ids: List[str] = []
    first: Optional[Exception] = None
    for wave in waves:
        for row in wave:
            try:
                emit.resolve_agent_model(
                    emit._row_agent_type(row), getattr(row, "agent_model", None)
                )
            except emit.ROW_ROUTING_ERRORS as exc:
                ids.append(row.id)
                first = first or exc
    return ids, first


# ---------------------------------------------------------------------------
# Predicate: CENSUS
# ---------------------------------------------------------------------------


def _census(fm: Dict[str, Any], repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """``census:`` present, every entry ``question`` + ``command`` + ``result``.

    A typed entry (``kind:`` present) declares ``question`` + ``result`` and the
    ``census.typed_defect`` shape instead of a command; it skips the command screen.

    Presence is the predicate, and ``census: []`` passes. Requiring the KEY asks
    the author one question a reader can falsify by reading the plan: does this
    plan rest on a counted premise? A ``census: []`` that is wrong is a defect a
    reviewer can point at; a missing census is one nobody can see.
    """
    if "census" not in fm:
        return _defect(
            "census-undeclared",
            "no census: key (a plan resting on no counted premise declares `census: []`)",
        )
    entries = fm.get("census")
    if entries is None:
        return _defect(
            "census-undeclared",
            "census: is empty rather than declared-empty (write `census: []`)",
        )
    if not isinstance(entries, list):
        return _defect("census-malformed", "census: is not a list")
    bad: List[str] = []
    unscreenable: List[str] = []
    tracked: Optional[frozenset] = None
    if repo_root is not None:
        # One ls-files for every python target in the plan, not one per entry.
        tracked = census.tracked_targets(
            repo_root,
            [
                c
                for e in entries
                if isinstance(e, dict) and not census.is_typed(e)
                for c in census.python_candidates(str(e.get("command") or ""), repo_root)
            ],
        )
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            bad.append(f"[{index}] not a mapping")
            continue
        typed = census.is_typed(entry)
        keys = CENSUS_TYPED_ENTRY_KEYS if typed else CENSUS_ENTRY_KEYS
        missing = [k for k in keys if not str(entry.get(k) or "").strip()]
        if missing:
            bad.append(f"[{index}] missing {', '.join(missing)}")
            continue
        unanswered = [k for k in keys if is_placeholder(entry.get(k))]
        if unanswered:
            bad.append(f"[{index}] scaffold placeholder in {', '.join(unanswered)}")
            continue
        if typed:
            typed_bad = census.typed_defect(entry)
            if typed_bad:
                bad.append(f"[{index}] {typed_bad}")
            continue
        bad_count = census.count_defect(entry)
        if bad_count:
            bad.append(f"[{index}] {bad_count}")
        refusal = census.screen(str(entry["command"]), repo_root, tracked)
        if refusal:
            unscreenable.append(f"[{index}] {refusal}")
    if bad:
        return _defect("census-incomplete", "; ".join(bad))
    if unscreenable:
        return _defect(
            "census-unscreenable",
            "; ".join(unscreenable) + f" -- allowed form: {census.ALLOWED_FORM}",
        )
    if not entries:
        return _pass("declared-empty — this plan rests on no counted premise")
    return _pass(f"{len(entries)} census entr(ies) screened")


# ---------------------------------------------------------------------------
# Predicate: EXTERNAL_DEPS
# ---------------------------------------------------------------------------


def _sibling_named(value: str, siblings: Sequence[str]) -> Optional[str]:
    """The fleet repo ``value`` begins with, or None.

    Backslashes fold to ``/`` and leading ``./`` / ``../`` segments drop, so
    ``..\\example-retrieval-repo\\x`` reads as ``example-retrieval-repo/x``. The name must end at a
    separator or the end of the value; ``-`` and ``_`` are name characters, so
    ``example-retrieval-repo-ue-addon`` is never ``example-retrieval-repo``.
    """
    folded = value.strip().replace("\\", "/").casefold()
    while folded.startswith(("./", "../")):
        folded = folded[folded.index("/") + 1 :]
    for sibling in siblings:
        key = sibling.casefold()
        if folded == key or (
            folded.startswith(key) and not (folded[len(key)].isalnum() or folded[len(key)] in "-_")
        ):
            return sibling
    return None


def _path_leaves_repo(
    field: str,
    value: str,
    root_names: frozenset,
    siblings: Sequence[str],
    created_roots: frozenset = frozenset(),
    nested_names: Optional[Dict[str, tuple]] = None,
    gitignored_roots: frozenset = frozenset(),
) -> Optional[str]:
    """Why ``value`` names something outside this repo, or None.

    Two legs, reading different fields on purpose:

    SIBLING-NAME (``writes:``, ``reads:``, ``surface:``) — the value begins with a
    fleet repo shortname. The match is on the name plus any non-alphanumeric
    separator rather than on one punctuation: an author writing
    ``agent-klabauter@coordinator_core/...`` has said the same thing as one writing
    ``agent-klabauter/coordinator_core/...``, and a leg that saw only one of them
    would report the corpus as mostly clean. A repo shortname is a NAME, not a
    path shape, so this leg reads ``surface:`` safely.

    The name match is CASE-FOLDED, and the separator rule is unchanged by that.
    The corpus does not agree with itself on the case of a fleet shortname — the
    doctrine repo is spelled both ``coordinator-content-repo`` and ``coordinator-content-repo`` by its own
    peers, in plan prose and in cross-repo archives — so a case-sensitive ``==``
    made a row declaring a genuine cross-repo surface in the corpus's OWN
    spelling invisible to this leg. Folding case widens which spellings are SEEN;
    it does not widen what counts as a separator, so ``agent_klabauter2/x`` is
    still not a match.

    ROOT-EXISTENCE (``writes:``, ``reads:`` only) — the value is a MULTI-SEGMENT
    path whose first segment is not an entry at this repo's root, so as a
    repo-relative path it cannot resolve here. It does NOT run against
    ``surface:``, whose schema description admits "a single path OR SUBSYSTEM";
    reading those values as paths reports prose.

    A SINGLE-SEGMENT value is exempt, and the exemption is structural rather than
    asserted. What this leg genuinely catches is a nameless path INTO another
    repo's tree (``coordinator_core/ops/foo.py``), and a path into a tree has a
    tree to be into: it carries a separator by construction. A value with no
    separator names one entry at THIS repo's root — the plan is creating it, and
    a plan is allowed to create a root-level file or directory. That was the
    false-positive shape this docstring previously named and dismissed as
    unobserved; it has since been observed (example-retrieval-repo
    ``docs/plans/2026-09-06-inbox-blitz-xs-s-bundle.md``, row T8, a new
    root-level ``ADOPTERS`` file), and the only way its author could pass the bar
    was to delete the declared write from ``writes:`` — the leg forced an
    UNDER-declaration, inverting the one rule the whole bar enforces. No author
    assertion clears this leg: the discriminant is read off the declared value's
    own shape, so it cannot be claimed, only spelled.

    The residual the exemption accepts, named rather than assumed away: a row
    declaring a sibling's whole tree as one bare directory name (``writes:
    [coordinator_core]``) reads as a new local root entry. It is bounded — such a
    row declares no file it would touch, so SPINE's write set is useless for it
    either way — and it is zero in both measured corpora.

    ``created_roots`` exempts a first segment this plan's own spine declares
    CREATING (``writes_under: <segment>/``, or a bare ``writes: <segment>``).
    Without it the leg fires hardest on exactly the plans whose job is to bring a
    new top-level directory into existence, and the only way through is an
    ``external_gate`` that would be a lie — no external party, no closure
    evidence, nothing to wait for. Measured by example-game-workbench-repo-b8: a
    workspace-skeleton plan refused 35 times across C1-C5 on ``ide/``, the
    directory it exists to create, whose author correctly declined to fabricate
    the gate. Ported from DoE c36c45dd0a, which owns the twin.

    This is the ONE exemption read off a declaration rather than off the value's
    own shape, and the distinction holds: ``writes_under: ide/`` is SPELLED, not
    claimed — an author who writes it falsely has under-declared their own
    writes, which is the defect this bar exists to catch, rather than asserted a
    private intention no reader can check. Deliberately narrow to the two
    spellings that name a DIRECTORY: reading the first segment off any ``writes:``
    path would exempt ``coordinator_core/ops/x.py`` too, since a path's first
    segment is always its own row's first segment, and writing deeper would buy
    an exemption. The laundering residual is identical IN KIND to the bare-segment
    one above.
    """
    stripped = value.strip()
    if not stripped:
        return None
    sibling = _sibling_named(stripped, siblings)
    if sibling is not None:
        return f"names {sibling}"
    if field == "surface":
        return None
    normalized = stripped.replace("\\", "/")
    if "/" not in normalized.strip("/"):
        return None
    if _is_settings_home_path(normalized):
        return None
    first = normalized.split("/")[0]
    if first and first in created_roots:
        return None
    if first and first in gitignored_roots:
        # GITIGNORE-ROOT (bug 8b41ec70da55): a first segment the SCANNED repo's
        # own `.gitignore` declares untracked is a build/install artifact of
        # THIS repo (an uninstalled `node_modules/`, e.g.), not a nameless path
        # into a sibling's tree -- and the verdict must not depend on whether
        # that dependency happens to be installed in the checkout being
        # scanned. See `repo_gitignored_roots` for why this reads the tree's
        # own declaration rather than a directory listing.
        return None
    if first and first not in root_names:
        # STALE-PREFIX candidate (ported from coordinator-content-repo ``mise-prep-gate.py``
        # ``_repo_nested_names`` at sha ``fbc7bf2bb9f58ef84a11254ef71f0c9391b220f6``):
        # a first segment absent from the root but present one level down is a
        # path written against a remembered layout, and its repair is to move
        # the prefix — not to declare an ``external_gate``, which is what a
        # bare "leaves the repo" verdict sends the author to do. The candidate
        # is named, never substituted: a value that does not resolve is
        # defective either way and only the author knows which repair it meant.
        parents = (nested_names or {}).get(first) or ()
        if parents:
            candidates = " or ".join(f"{parent}/{first}/" for parent in parents)
            return (
                f"first path segment {first!r} does not exist at this repo's root, but "
                f"{candidates} does — a stale path prefix, not a cross-repo write"
            )
        return f"first path segment {first!r} does not exist in this repo"
    return None


_SETTINGS_HOME_PREFIXES = (
    "~/.agent-coordinator-settings/",
    "~/.coordinator-claude-settings/",
    "$COORDINATOR_SETTINGS_HOME/",
    "${COORDINATOR_SETTINGS_HOME}/",
    "%COORDINATOR_SETTINGS_HOME%/",
    "$env:COORDINATOR_SETTINGS_HOME/",
)


def _is_settings_home_path(normalized: str) -> bool:
    """A path rooted at the machine-local settings home, which belongs to no repo.

    The ROOT-EXISTENCE leg catches a nameless path into another team's tree; the
    settings home is not one. Same bar as coordinator-content-repo ``mise-prep-gate.py``
    (``ff446da1b``), so a plan the authoring gate passes is one this stamp passes.
    The discriminant is read off the value's own spelling, never an author flag.

    Negative-spec: NOT a general "outside the repo is fine" — every other path
    the leg reports still reports; the trailing separator keeps a sibling
    directory sharing the stem out.
    """
    lowered = normalized.strip().strip('"').strip("'")
    folded = lowered.casefold()
    return any(folded.startswith(p.casefold()) for p in _SETTINGS_HOME_PREFIXES)


#: Dispositions ``dispatch_emit/spine_read.py`` treats as done, alongside
#: ``deferred: true`` or a non-empty ``deferred_until`` hold. A literal set
#: rather than an import: this gate is read by callers that have not loaded
#: the emitter, and a gate that needs another subsystem to answer is a gate
#: that fails for the wrong reason.
_UNSCHEDULABLE_DISPOSITIONS = frozenset({"coded", "spun_off", "backlogged", "wont_do", "voided", "delivered_elsewhere"})


def _row_is_unschedulable(row: Dict[str, Any]) -> bool:
    """Will the wave-builder decline to schedule this row at all?

    ``spine_read.py`` excludes a row that is explicitly ``deferred: true``,
    carries a non-empty ``deferred_until`` hold, or carries a closed
    disposition. Such a row is never dispatched, so nothing it declares is
    ever resolved by a driver -- which is what makes an unresolvable
    declaration on it moot rather than defective.
    """
    if row.get("deferred") is True or bool(row.get("deferred_until")):
        return True
    return str(row.get("disposition") or "").strip() in _UNSCHEDULABLE_DISPOSITIONS


def _path_is_unresolved_placeholder(value: str) -> bool:
    """True when a declared path is still an angle-bracketed stand-in.

    Carried as its own finding because the single-segment exemption in
    ``_path_leaves_repo`` would otherwise silently drop the one real catch the
    ROOT-EXISTENCE leg had at single-segment depth. Measured across both corpora,
    every single-segment value that leg reported was either a legitimate local
    entry or this: one ``<...>`` stand-in a generator left behind
    (``'<isolated-registration-surface-resolved-in-chunk>'``). The module's own
    prior measurement already called that value "itself a defect this bar should
    catch", so it is caught by name instead of as a side effect of depth.

    Reported separately from ``PLACEHOLDER_MARKERS`` because the shapes differ: a
    scaffolded FRONTMATTER key carries the generator's literal marker, while a
    hand-authored path carries the author's own bracketed stand-in. A gate never
    clears it — an ``external_gate`` says who owns a path, not what the path is.
    """
    return "<" in value or ">" in value


#: Path-declaring read fields on a spine row; `reads_at_head` never orders but is
#: still a declaration of a path this row touches.
READ_FIELDS = ("reads", "reads_at_head", "consumes")


def _row_declared_paths(row: Dict[str, Any]) -> List[tuple]:
    """``(field, value)`` for every path-shaped declaration on a row.

    ``surface:`` rides alongside ``writes:``/``reads:``/``reads_at_head:``/
    ``consumes:`` because it is where the corpus actually names cross-repo
    work. A gate reading only the array fields would call a plan clean on the
    strength of the field its author did not use. ``reads_at_head``/
    ``consumes`` are read exactly as ``reads`` is here -- the schema refuses a
    row mixing ``reads`` with either, so a row never carries more than one of
    the three, and each is reported under its own field name (DoE parity,
    commit 92ca01682).
    """
    out: List[tuple] = []
    for key in ("writes", *READ_FIELDS):
        value = row.get(key)
        if isinstance(value, list):
            out.extend((key, item) for item in value if isinstance(item, str))
    surface = row.get("surface")
    if isinstance(surface, str):
        out.append(("surface", surface))
    return out


def _gate_is_cleared(entry: Dict[str, Any]) -> bool:
    """``cleared: true`` and nothing else, matching
    ``spine_read._has_uncleared_execution_gate``.

    ``closure_evidence`` never clears a gate here either — the two readers must
    agree or a gate's visibility depends on which one saw it first.
    """
    return entry.get("cleared") is True


def _created_roots(rows: List[Dict[str, Any]]) -> frozenset:
    """Top-level directory names this spine declares it CREATES.

    Only the two spellings that name a DIRECTORY rather than a file inside one:
    a `writes_under:` entry, and a bare single-segment `writes:` entry. A
    multi-segment path is not read — see `_path_leaves_repo`'s `created_roots`
    paragraph for why depth must buy nothing here.
    """
    created: set = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        under = row.get("writes_under")
        values = list(under) if isinstance(under, list) else []
        writes = row.get("writes")
        if isinstance(writes, list):
            values += writes
        for value in values:
            if not isinstance(value, str):
                continue
            normalized = value.strip().replace("\\", "/").strip("/")
            if normalized and "/" not in normalized:
                created.add(normalized)
    return frozenset(created)


def _ungated_reads(row: Dict[str, Any], row_id: str) -> "tuple[dict, list]":
    """Validated ``external_reads_ungated`` entries for ``row``, as
    ``({(path, owner_repo_folded): entry}, findings)``.

    APM ruling (mirrors coordinator-content-repo ``coordinator/bin/mise-prep-gate.py``): an
    entry clears a SIBLING-NAME/ROOT-EXISTENCE hit on ``reads:`` only, never
    ``writes:``/``surface:`` — three shapes are refused here rather than
    silently ignored, each its own message because each names a different
    repair: (1) a path this row WRITES, so the field cannot launder a
    cross-repo write as an examined read; (2) a path absent from this row's
    ``reads:``, a stale acknowledgment; (3) a blank ``reason`` — the schema
    types ``reason`` ``minLength: 1``, but this gate reads raw YAML, not a
    schema-validated document, so the check is restated here the same way
    ``_external_deps`` already restates ``requires:``'s enum against raw
    text.
    """
    entries = row.get("external_reads_ungated")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    reads_set = {
        str(v).strip()
        for key in READ_FIELDS
        if isinstance(row.get(key), list)
        for v in row[key]
        if isinstance(v, str)
    }
    writes = row.get("writes") if isinstance(row.get("writes"), list) else []
    writes_set = {str(v).strip() for v in writes if isinstance(v, str)}
    writes_under = row.get("writes_under")
    if not isinstance(writes_under, list):
        writes_under = []
    writes_under_prefixes = [str(v) for v in writes_under if isinstance(v, str)]

    index: Dict[tuple, Dict[str, Any]] = {}
    findings: List[str] = []
    for i, entry in enumerate(entries):
        path = str(entry.get("path") or "").strip()
        owner_repo = str(entry.get("owner_repo") or "").strip()
        reason = str(entry.get("reason") or "").strip()
        if not path:
            findings.append(f"{row_id}: external_reads_ungated[{i}] has no path")
            continue
        if path in writes_set or any(path.startswith(prefix) for prefix in writes_under_prefixes):
            findings.append(
                f"{row_id}: external_reads_ungated[{i}] names {path!r}, which this row WRITES — "
                "the field only acknowledges a read, it never clears a write; declare a write "
                "with external_gate instead"
            )
            continue
        if path not in reads_set:
            findings.append(
                f"{row_id}: external_reads_ungated[{i}] names {path!r}, which is not in this "
                "row's reads: — a stale acknowledgment"
            )
            continue
        if not reason:
            findings.append(
                f"{row_id}: external_reads_ungated[{i}] ({path!r}) has an empty reason"
            )
            continue
        index[(path, owner_repo.casefold())] = entry
    return index, findings


def _matched_sibling(value: str, siblings: Sequence[str]) -> Optional[str]:
    """The SIBLING-NAME match ``_path_leaves_repo`` would report for ``value``, or
    None. Restated rather than returned from ``_path_leaves_repo`` (whose contract
    is a bare reason string, not a structured match) so ``_ungated_reads``
    correlation can key on the same sibling identity that function's own
    ``names {sibling}`` reason names — same fold/separator rule, not a second
    independent guess at it.
    """
    return _sibling_named(value, siblings)


def _gate_covers_reason(value: str, siblings: Sequence[str], gates: List[Dict[str, Any]]) -> bool:
    """Does ANY of ``gates`` actually cover the sibling ``value`` names?

    Finding 1 (code-reviewer, 2026-09-08-hoexec-close/mise-prep-gate.md): a row
    writing into ``agent-klabauter`` carrying an ``external_gate`` naming a
    DIFFERENT sibling (``example-retrieval-repo``) used to silence the undeclared-path
    defect on the strength of gate PRESENCE alone. Attaching an unrelated gate
    must be no better than attaching none. Correlated by ``owner_repo``,
    case-folded, against the SIBLING-NAME match — the same identity
    ``_matched_sibling`` already gives ``_ungated_reads``'s correlation, not a
    second independent guess at it.

    A ROOT-EXISTENCE hit (no sibling name — a nameless path into an
    unidentified tree) cannot be correlated this way, since there is no
    ``owner_repo`` to compare against; ANY gate still clears it there, matching
    this leg's own acknowledged blind spot on that shape.
    """
    sibling = _matched_sibling(value, siblings)
    if sibling is None:
        return bool(gates)
    target = sibling.casefold()
    return any(str(g.get("owner_repo") or "").strip().casefold() == target for g in gates)


_CI_RETIRED_PREFIX = ".github/workflows/"
CI_RETIRED_RULING = "coordinator/docs/wiki/portability/cross-platform-ci-discipline.md"


def _ci_retired(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Refuse a plan whose schedulable rows write under ``.github/workflows/``.

    Reads declared ``writes:``/``writes_under:`` only, never prose. A sibling
    under ``.github/`` (``CODEOWNERS``) is not a workflow and passes. Twin of
    coordinator-content-repo ``mise-prep-gate.py :: _ci_retired``.
    """
    hits: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        row_id = str(row.get("id") or "<row with no id>")
        for key in ("writes", "writes_under"):
            values = row.get(key)
            for value in values if isinstance(values, list) else []:
                if not isinstance(value, str):
                    continue
                normalized = value.strip().replace("\\", "/")
                while normalized.startswith("./"):
                    normalized = normalized[2:]
                if normalized.startswith(_CI_RETIRED_PREFIX):
                    hits.append(f"{row_id} ({value})")
    if not hits:
        return _pass("no row writes under .github/workflows/")
    return _defect(
        "ci-retired-workflow-write",
        f"rows writing under {_CI_RETIRED_PREFIX}: {', '.join(hits)[:260]} — GitHub Actions "
        f"is retired fleet-wide ({CI_RETIRED_RULING}). Fix: drop the workflow write; "
        "verification is local.",
        withheld=sorted({h.split(" ", 1)[0] for h in hits}),
    )


EXECUTOR_COMMIT_FIX = (
    "executors never commit and a deploy needs a committed sha. Fix: split at an "
    "EM-owned commit boundary: the executor row writes; a performer: em row "
    "depending on it commits, then deploys."
)


def _executor_commit(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Refuse a plan whose executor-performed rows tell the executor to commit or deploy.

    Reads each schedulable row's ``body`` code spans through
    ``em_only_act.executor_commit_act`` (prose never flags). Operator and
    memo-send rows are skipped: the send is the send op's own commit, and the executor's
    fixed brief is composed by ``memo_send_step_block``, not from the row body.
    """
    from coordinator_core.ops.dispatch_emit.em_only_act import executor_commit_act
    from coordinator_core.ops.dispatch_emit.spine_read import _is_memo_send_row, _is_operator_row

    hits: List[str] = []
    ids: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        if _is_operator_row(row) or _is_memo_send_row(row):
            continue
        span = executor_commit_act(row)
        if span is None:
            continue
        row_id = str(row.get("id") or "<row with no id>")
        ids.append(row_id)
        hits.append(f"{row_id} (`{span[:60]}`)")
    if not hits:
        return _pass("no executor row commits or deploys")
    return _defect(
        "executor-commit-row",
        f"rows an executor is told to commit or deploy in: {', '.join(hits)[:260]} — "
        f"{EXECUTOR_COMMIT_FIX}",
        withheld=sorted(set(ids)),
    )


EXECUTOR_MERGE_FIX = (
    "a subagent's git merge (not --ff-only) is always denied, so the row changes nothing. Fix: "
    "split at an EM-owned merge boundary: a performer: em branch.merge_into_workstream row the "
    "executor row depends on; its brief names the call `branch.merge_into_workstream {stage:true, "
    "run_id:<current run id>}`."
)


def _executor_merge(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Refuse a plan whose executor-performed rows tell the executor to run ``git merge``.

    Reads each schedulable row's ``body`` code spans through
    ``em_only_act.executor_merge_act`` (prose and ``--ff-only`` never flag); operator and
    memo-send rows are skipped as in ``_executor_commit``.
    """
    from coordinator_core.ops.dispatch_emit.em_only_act import executor_merge_act
    from coordinator_core.ops.dispatch_emit.spine_read import _is_memo_send_row, _is_operator_row

    hits: List[str] = []
    ids: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        if _is_operator_row(row) or _is_memo_send_row(row):
            continue
        span = executor_merge_act(row)
        if span is None:
            continue
        row_id = str(row.get("id") or "<row with no id>")
        ids.append(row_id)
        hits.append(f"{row_id} (`{span[:60]}`)")
    if not hits:
        return _pass("no executor row runs git merge")
    return _defect(
        "executor-merge-row",
        f"rows an executor is told to git merge in: {', '.join(hits)[:260]} — "
        f"{EXECUTOR_MERGE_FIX}",
        withheld=sorted(set(ids)),
    )


_RUN_FENCE = re.compile(r"^\s*(?:```|~~~)\s*([^\s`]*)")
_RUN_FENCE_LANGS = frozenset({"", "sh", "bash", "shell", "console", "powershell", "pwsh", "ps1"})
_RUN_STEP_LINE = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:step\s+\d+\s*[:.)-]\s*)?"
    r"(?:(?:run|re-run|execute|invoke)\b:?\s*)?`([^`\n]+)`",
    re.IGNORECASE,
)


def _run_spans(body: str) -> List[str]:
    """Body spans that are acts: shell/untagged fenced lines and inline spans standing as a step.

    Trap: an inline span mid-sentence ("Then run `x`", "Measure with `x`"), or any line in a
    yaml/md/text fence, is read as quoted text and passes; only a line-initial step is an act.
    """
    spans: List[str] = []
    in_fence = False
    run_fence = False
    for line in body.splitlines():
        fence = _RUN_FENCE.match(line)
        if fence:
            in_fence = not in_fence
            run_fence = in_fence and fence.group(1).lower() in _RUN_FENCE_LANGS
            continue
        if in_fence:
            if run_fence:
                spans.append(line)
            continue
        step = _RUN_STEP_LINE.match(line)
        if step:
            spans.append(step.group(1))
    return spans


EXECUTOR_HEAVY_FIX = (
    "guard-heavy-command-admission denies a heavy command to coordinator:executor. "
    "Fix: declare `agent_type: coordinator:test-runner` on the row."
)
EXECUTOR_HEAVY_SPLIT_FIX = (
    "Fix: a row that writes files cannot be re-typed (test-runner has no Write tool); "
    "it keeps its writes and loses the command, and a new `<id>-V` verify row depends on it "
    "and carries the command, typed `coordinator:test-runner` or `performer: em` as the repair names."
)
_EXECUTOR_HEAVY_CATALOGUE_FIX = (
    f"{EXECUTOR_HEAVY_FIX} A row that also writes files: "
    "it keeps its writes and loses the command, and a new `<id>-V` verify row carries the command."
)


def _agent_definitions_dir() -> Optional[Path]:
    """DoE's ``coordinator/agents`` directory, or None when no doctrine asset resolves."""
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _agents_dir

    return _agents_dir()


def _roles_admitting_build_and_measure() -> List[str]:
    """Roles whose DoE definition frontmatter declares ``admits: [build, measure]``.

    Read from the agent definitions on every call; never a list kept here. Empty when
    no definition declares both, or the definitions directory does not resolve.
    """
    agents = _agent_definitions_dir()
    if agents is None or not agents.is_dir():
        return []
    roles: List[str] = []
    for path in sorted(agents.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        parts = text.split("---", 2)
        if not text.startswith("---") or len(parts) < 3:
            continue
        try:
            front = yaml.safe_load(parts[1])
        except yaml.YAMLError:
            continue
        admits = front.get("admits") if isinstance(front, dict) else None
        if isinstance(admits, str):
            admits = [admits]
        if isinstance(admits, list) and {"build", "measure"} <= {
            str(a).strip().lower() for a in admits
        }:
            roles.append(f"coordinator:{path.stem}")
    return roles


def build_measure_remedy() -> str:
    """The remedy for a build or measure command: a role that admits both, else the EM leg.

    The role is the one ``_roles_admitting_build_and_measure`` finds. With none, the row is
    ``performer: em``, which the in-wave repair applies mechanically.
    """
    roles = _roles_admitting_build_and_measure()
    if roles:
        return (
            f"Fix: build and measure steps go to one role whose definition admits both: "
            f"declare `agent_type: {roles[0]}` on the row."
        )
    return (
        "Fix: no agent definition declares `admits: [build, measure]`, so neither "
        "coordinator:executor nor coordinator:test-runner may run it; declare "
        "`performer: em` on the row. Coordinator-content-repo-em owes that role (memo, coordinated with "
        "doe run 9d7129)."
    )


_BUILD_MEASURE_CLASSES = frozenset({"build", "ue", "reindex"})


def _is_build_class(cls: Any) -> bool:
    heavy = getattr(cls, "heavy_class", None)
    return getattr(heavy, "value", None) in _BUILD_MEASURE_CLASSES and not getattr(
        cls, "noemit_tsc", False
    )


def _routes_to_executor(row: Dict[str, Any]) -> bool:
    """True when the emitter would hand this row to ``coordinator:executor``."""
    from coordinator_core.ops.dispatch_emit.emit import _is_immutable_body_path

    declared = row.get("agent_type")
    if isinstance(declared, str) and declared.strip():
        return declared.strip() == "coordinator:executor"
    writes = row.get("writes")
    return not (
        isinstance(writes, list) and writes and any(
            isinstance(p, str) and _is_immutable_body_path(p) for p in writes
        )
    )


def _verify_row_id(row_id: str, taken: set) -> str:
    """``<id>-V``, else ``<id>-V2``, ``-V3``… the first not in ``taken``; the pick is added to it."""
    candidate = f"{row_id}-V"
    n = 1
    while candidate in taken:
        n += 1
        candidate = f"{row_id}-V{n}"
    taken.add(candidate)
    return candidate


def _executor_heavy_repair(
    row: Dict[str, Any],
    cls: Any,
    repo_root: Path,
    span: str = "",
    taken_ids: Optional[set] = None,
) -> str:
    """One row edit that clears this hit and re-gates PASS on EXECUTOR_HEAVY and TEST_RUNNER_OUT_OF_ROLE.

    Target type: a build-class command takes the ``build_measure_remedy`` target (a role admitting
    build and measure, else ``performer: em``); any other takes ``coordinator:test-runner`` unless
    that role refuses the span, then ``performer: em``. A row that writes files keeps its writes
    and loses the command; a new verify row ``<id>-V`` depends on it and carries the command.
    ``taken_ids`` is the spine's id set; the verify id is added to it.
    """
    row_id = str(row.get("id") or "<row with no id>")
    if _is_build_class(cls):
        roles = _roles_admitting_build_and_measure()
        target = f"`agent_type: {roles[0]}`" if roles else "`performer: em`"
    elif _span_out_of_role_for_test_runner(span, repo_root):
        target = "`performer: em`"
    else:
        target = "`agent_type: coordinator:test-runner`"
    writes = row.get("writes")
    if not (isinstance(writes, list) and writes):
        return f"row {row_id}: declare {target} (command `{span}`)"
    verify_id = _verify_row_id(row_id, taken_ids if taken_ids is not None else set())
    return (
        f"row {row_id}: keep its writes, remove the command `{span}`, then "
        f"add row {verify_id} with `depends_on: {row_id}`, running `{span}`, declaring {target}"
    )


def _executor_heavy(rows: List[Dict[str, Any]], repo_root: Path) -> Dict[str, Any]:
    """Refuse a plan whose executor-routed rows run a command the heavy-admission guard denies.

    Predicate is ``_heavy_command_class.classify``, the guard's own classifier, over each
    body code span and the row's ``verification`` string, classified against ``repo_root``
    (the gated plan's tree, never process cwd). A refused row that declares ``writes`` gets
    the split remedy; one that does not gets the declare-test-runner remedy. Memo-send rows
    are skipped: the send is the send op's own commit, and the executor's brief is fixed.
    """
    from coordinator_core.bash_guards._heavy_command_class import classify
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
    from coordinator_core.ops.dispatch_emit.spine_read import _is_memo_send_row, _is_operator_row

    hits: List[str] = []
    ids: List[str] = []
    fixes: set = set()
    repairs: List[str] = []
    taken_ids = {str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")}
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        if _is_operator_row(row) or _is_memo_send_row(row) or row_is_em_performed(row):
            continue
        if not _routes_to_executor(row):
            continue
        spans: List[str] = []
        if isinstance(row.get("body"), str):
            spans.extend(_run_spans(row["body"]))
        if isinstance(row.get("verification"), str):
            spans.append(row["verification"])
        for span in spans:
            span = span.strip()
            cls = classify(span, None, str(repo_root)) if span else None
            if cls is not None and cls.heavy_class is not None and not cls.noemit_tsc:
                row_id = str(row.get("id") or "<row with no id>")
                ids.append(row_id)
                hits.append(f"{row_id} (`{span[:60]}`)")
                writes = row.get("writes")
                if _is_build_class(cls):
                    fixes.add(build_measure_remedy())
                else:
                    fixes.add(
                        EXECUTOR_HEAVY_SPLIT_FIX
                        if isinstance(writes, list) and writes
                        else EXECUTOR_HEAVY_FIX
                    )
                repairs.append(_executor_heavy_repair(row, cls, repo_root, span, taken_ids))
                break
    if not hits:
        return _pass("no executor row runs a heavy command")
    result = _defect(
        "executor-heavy-command-row",
        f"executor rows running a heavy command: {', '.join(hits)[:260]} — "
        f"{' '.join(sorted(fixes, reverse=True))}",
        withheld=sorted(set(ids)),
    )
    result["mechanical"] = True
    result["repair"] = "; ".join(repairs)
    return result


TEST_RUNNER_OUT_OF_ROLE_FIX = (
    "coordinator:test-runner refuses a timing measurement and a full or broad suite: a dispatched "
    "subagent never runs one, only the EM does. Fix: a row that writes nothing declares "
    "`performer: em`; a row that writes files keeps its writes and loses the command, and a new "
    "`performer: em` verify row carries the same command and depends on it. A timing measurement "
    "runs `python -m coordinator_core.benchmarks.measure`."
)
_TIMING_CHANGE_KIND = re.compile(r"\b(?:timing|measure\w*|benchmark\w*)\b", re.IGNORECASE)
_BROAD_SUITE_WORKER_CAP = 1 << 30


def _is_path_scoped_pnpm_test(span: str) -> bool:
    """True for ``pnpm test <path ...>``: a positional (non-flag) argument scopes the run.

    ``classify`` keeps reporting it TEST_TIER for the admission guard; only this gate reads it as scoped.
    Trap: a flag's separate value (``--reporter verbose``) counts as a positional, so it reads as scoped.
    """
    import shlex

    try:
        argv = shlex.split(span)
    except ValueError:
        return False
    if len(argv) < 3 or argv[0] != "pnpm" or argv[1] != "test":
        return False
    return any(not a.startswith("-") for a in argv[2:])


def _span_out_of_role_for_test_runner(span: str, repo_root: Path) -> bool:
    """True when ``span`` is an act ``coordinator:test-runner`` refuses: a full or broad suite, or a build.

    Shared by ``_test_runner_out_of_role`` and ``_executor_heavy_repair`` so the repair target
    can never be a row the out-of-role gate refuses.
    """
    from coordinator_core.bash_guards._heavy_command_class import HeavyClass, classify

    span = span.strip()
    if not span or _is_path_scoped_pnpm_test(span):
        return False
    cls = classify(span, None, str(repo_root), _BROAD_SUITE_WORKER_CAP)
    return cls is not None and (cls.heavy_class is HeavyClass.TEST_TIER or _is_build_class(cls))


def _test_runner_out_of_role(rows: List[Dict[str, Any]], repo_root: Path) -> Dict[str, Any]:
    """Refuse a row declaring ``coordinator:test-runner`` whose act test-runner cannot perform.

    Out of role: a ``change_kind`` naming a timing measurement, or a body code span /
    ``verification`` string that ``classify`` reports TEST_TIER with every worker-capped
    explicit-test-file run admitted (so only a full or broad suite trips). Targeted verify rows
    pass. Memo-send rows are skipped: the send is the send op's own commit, and the executor's
    brief is fixed. Pure over the parsed row; ``repo_root`` is the gated plan's tree, never process cwd.
    """
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
    from coordinator_core.ops.dispatch_emit.spine_read import _is_memo_send_row, _is_operator_row

    hits: List[str] = []
    ids: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        if _is_operator_row(row) or _is_memo_send_row(row) or row_is_em_performed(row):
            continue
        declared = row.get("agent_type")
        if not (isinstance(declared, str) and declared.strip() == "coordinator:test-runner"):
            continue
        act: Optional[str] = None
        kind = row.get("change_kind")
        if isinstance(kind, str) and _TIMING_CHANGE_KIND.search(kind):
            act = f"change_kind `{kind.strip()[:40]}`"
        else:
            spans: List[str] = []
            if isinstance(row.get("body"), str):
                spans.extend(_run_spans(row["body"]))
            if isinstance(row.get("verification"), str):
                spans.append(row["verification"])
            for span in spans:
                span = span.strip()
                if _is_path_scoped_pnpm_test(span):
                    continue
                if _span_out_of_role_for_test_runner(span, repo_root):
                    act = f"`{span[:60]}`"
                    break
        if act is None:
            continue
        row_id = str(row.get("id") or "<row with no id>")
        ids.append(row_id)
        hits.append(f"{row_id} ({act})")
    if not hits:
        return _pass("no test-runner row measures timing or runs a broad suite")
    return _defect(
        "test-runner-out-of-role-row",
        f"test-runner rows doing work it refuses: {', '.join(hits)[:260]} — "
        f"{TEST_RUNNER_OUT_OF_ROLE_FIX} {build_measure_remedy()}",
        withheld=sorted(set(ids)),
    )


def _native_test(
    plan_path: Path, text: str, fm: Mapping[str, Any], repo_root: Path, rows: List[Dict[str, Any]],
    sizing_cache: Optional[Dict[str, Optional[bytes]]] = None,
) -> Dict[str, Any]:
    """Refuse a plan that writes C++ with no runnable test target and no owed native test row."""
    from coordinator_core.ops.dispatch_emit import native_test_criterion as ntc

    if not any(ntc._is_cpp_path(p) for r in rows if isinstance(r, dict) and isinstance(r.get("writes"), list) for p in r["writes"]):
        return _pass("no row writes C++")
    sizing_data: Optional[Mapping] = None
    sizing = _sizing_of(fm)
    if sizing:
        raw = _read_sizing_register(repo_root, sizing, sizing_cache)
        if raw is not None:
            try:
                loaded = yaml.safe_load(raw.decode("utf-8", errors="replace"))
            except yaml.YAMLError:
                loaded = None
            sizing_data = loaded if isinstance(loaded, dict) else None
    detail = ntc.native_test_gap(plan_path, text, rows, repo_root, sizing_data)
    if detail is None:
        return _pass("C++ writes have a runnable test target or an owed native test row")
    return _defect("native-test-criterion-absent", detail)


GITIGNORED_WRITES_FIX = (
    "`plan.tasks.mutate resolve` with `disposition: coded` proves a row by a commit touching a "
    "declared write, and a gitignored path is never committed. Fix: declare a committed "
    "evidence path in `writes:` (e.g. `<plan-slug>.evidence.yaml` beside the plan) and keep the "
    "scratch output as a byproduct."
)


def _capabilities(fm: Dict[str, Any]) -> Dict[str, Any]:
    """An absent ``capabilities`` key is a defect; ``capabilities: []`` declares none.

    Presence only: the schema and the seam check own the shape.
    """
    if "capabilities" not in fm:
        return _defect(
            CAPABILITIES_UNDECLARED_KIND,
            "plan frontmatter declares no capabilities key; `capabilities: []` declares none",
        )
    return _pass("capabilities key declared")


def _source_pin(fm: Dict[str, Any]) -> Dict[str, Any]:
    """Re-hash a declared ``local_source_identity``; an absent key passes."""
    if "local_source_identity" not in fm:
        return _pass("no local_source_identity declared")
    from coordinator_core.roadmap.local_source_identity import verify_identity

    identity = fm["local_source_identity"]
    result = verify_identity(identity)
    if result["ok"]:
        n = len(identity["files"])
        return _pass(f"local source identity verified: {n} files under {identity['root']}")
    return _defect(result["kind"], result["detail"])


def _anchors(fm: Dict[str, Any], text: str, edge_root: Any) -> Dict[str, Any]:
    """Dry-run every declared anchor check against the tree at authoring time.

    An elided (`...`) pattern that fails is ``anchor-check-malformed``; any other failing
    check is ``anchor-check-mismatch``. No spine rows are passed (the run-wrote-file refusal
    is readiness's concern) and ``base_ref`` is ``premise_ref`` (run base, else HEAD): the tree is never
    read as landed; one cat-file spawn.
    """
    if not fm.get("anchor_premises"):
        return _pass("no anchor premises declared")
    from coordinator_core.ops import _anchor_check, _anchor_premise
    from coordinator_core.ops.dispatch_emit.ask_contract import UNCOMMITTED_NOT_LANDED, premise_ref

    root = Path(edge_root)
    anchors, _findings = _anchor_premise.parse_anchors(fm, root)
    verdicts = _anchor_premise.anchor_verdicts(anchors, [], [], text, root, base_ref=premise_ref(root, fm.get("sizing_object")))
    by_id = {a["id"]: a for a in anchors}
    malformed: List[str] = []
    mismatched: List[str] = []
    uncommitted: List[str] = []
    unevaluable: List[str] = []
    for entry in verdicts:
        if entry["verdict"] == "RESOLVES":
            continue
        if str(entry.get("observed") or "").startswith(UNCOMMITTED_NOT_LANDED):
            uncommitted.append(f"{entry['id']}: {entry['observed']}")
            continue
        check = by_id[entry["id"]].get("check") or {}
        pattern = _anchor_check.elided_pattern(str(check.get("command") or ""))
        if pattern is not None:
            malformed.append(f"{entry['id']}: {pattern}")
        elif entry["verdict"] == "CONTRADICTED":
            observed = " then ".join(str(entry["observed"]).split()) or "none"
            mismatched.append(f"{entry['id']}: observed {observed}, expected {check.get('expect')}")
        elif entry["verdict"] is None and entry.get("observed"):
            unevaluable.append(f"{entry['id']}: {entry['observed']}")
    if malformed:
        return _defect("anchor-check-malformed", "; ".join(malformed))
    if mismatched:
        return _defect("anchor-check-mismatch", "; ".join(mismatched))
    if unevaluable:
        return _defect("anchor-check-unevaluable", "; ".join(unevaluable))
    if uncommitted:
        return _defect("anchor-check-uncommitted", "; ".join(uncommitted))
    return _pass("every declared anchor check holds at the base ref")


def _gitignored_writes(rows: List[Dict[str, Any]], gitignored_roots: frozenset) -> Dict[str, Any]:
    """Refuse a row whose every declared write lies under a root the gated tree's ``.gitignore`` ignores.

    A coded resolve is commit-proven, so a row declaring only untracked writes can never close
    as coded. One tracked write is enough to pass. Roots are ``repo_gitignored_roots``' literal
    top-level names (no glob or negation); segments compare posix-normalised. Pure, no spawn.
    """
    if not gitignored_roots:
        return _pass("no gitignored roots declared")
    hits: List[str] = []
    ids: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or _row_is_unschedulable(row):
            continue
        writes = row.get("writes")
        if not isinstance(writes, list):
            continue
        paths = [w for w in writes if isinstance(w, str) and w.strip()]
        if not paths:
            continue
        firsts = [
            next((s for s in p.strip().replace("\\", "/").split("/") if s not in ("", ".")), "")
            for p in paths
        ]
        if all(f in gitignored_roots for f in firsts):
            row_id = str(row.get("id") or "<row with no id>")
            ids.append(row_id)
            hits.append(f"{row_id} ({', '.join(sorted(set(firsts)))}/)")
    if not hits:
        return _pass("no row declares only gitignored writes")
    return _defect(
        "gitignored-writes-row",
        f"rows whose every write is gitignored: {', '.join(hits)[:260]} — {GITIGNORED_WRITES_FIX}",
        withheld=sorted(set(ids)),
    )


def _sibling_plan_edges(
    row: Dict[str, Any], row_id: str, repo_root: Optional[Path], cache: dict
) -> "tuple[frozenset, List[str], List[str]]":
    """``(exempt, waiting, dangling)`` for one row's ``depends_on_plan`` edges.

    Every edge is classified by ``spine_read.resolve_plan_edge`` — the emitter's
    own evaluation — so gate and emitter cannot disagree about which edges
    dangle. ``exempt`` is the top-level segments the NAMED predecessor row
    creates, from an ``output-consumption-runtime`` edge only. An em-performed
    row is never scheduled, so its edges are not read (as ``read_spine``).
    """
    from coordinator_core.ops.dispatch_emit import spine_read
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed

    edges = row.get("depends_on_plan")
    if (
        not edges
        or row_is_em_performed(row)
        or (spine_read._is_memo_send_row(row) and not spine_read.memo_row_dispatchable(row))
    ):
        return frozenset(), [], []
    if not isinstance(edges, list):
        return frozenset(), [], [f"row {row_id!r} depends_on_plan is {edges!r}, not a list"]
    exempt: set = set()
    waiting: List[str] = []
    dangling: List[str] = []
    for edge in edges:
        try:
            resolved = spine_read.resolve_plan_edge(f"row {row_id!r}", edge, repo_root, cache)
        except (spine_read.DanglingPlanDependencyError, spine_read.MalformedDependencyEdgeError) as exc:
            dangling.append(str(exc))
            continue
        if resolved.named_row is not None and edge.get("gate_kind") == "output-consumption-runtime":
            exempt |= _created_roots([resolved.named_row])
        if resolved.hold is not None:
            waiting.append(f"{row_id}: {resolved.hold}")
    return frozenset(exempt), waiting, dangling


def _frontmatter_edge_dangling(edges: Any, repo_root: Optional[Path], cache: dict) -> List[str]:
    """Dangling findings among the plan's frontmatter ``depends_on_plan`` edges."""
    from coordinator_core.ops.dispatch_emit import spine_read

    if not edges:
        return []
    if not isinstance(edges, list):
        return [f"plan frontmatter depends_on_plan is {edges!r}, not a list"]
    found: List[str] = []
    for edge in edges:
        try:
            spine_read.resolve_plan_edge("plan frontmatter", edge, repo_root, cache)
        except (spine_read.DanglingPlanDependencyError, spine_read.MalformedDependencyEdgeError) as exc:
            found.append(str(exc))
    return found


def _external_deps(
    rows: List[Dict[str, Any]],
    root_names: frozenset,
    siblings: Sequence[str],
    nested_names: Optional[Dict[str, tuple]] = None,
    gitignored_roots: frozenset = frozenset(),
    *,
    repo_root: Optional[Path] = None,
    plan_edges: Any = None,
    plan_edge_cache: Optional[dict] = None,
) -> Dict[str, Any]:
    """The three-way split, at the granularity each leg earns.

    UNDECLARED (row leaves the repo, no gate) and MISSING-REQUIRES (gate present,
    discriminant absent) are both NOT-PREPPED: an author fixes them here.

    BOTH ``requires:`` values withhold their own row and nothing else; the plan
    certifies on the rows that remain.

    COMMIT-IN-OWNER-REPO used to refuse the whole plan, reasoning that a
    hands-off run has no session in which to obtain the per-session assent a
    cross-repo commit needs. That is sound about the ROW and wrong about the
    PLAN: withholding the row already keeps the run from writing into a sibling's
    tree unassented, and refusing on top of that discarded every row which had
    nothing to do with the sibling. It is the same argument this leg already made
    for LANDED-WORK — refusing the plan would discard every schedulable row
    alongside the blocked one — which had never been applied to the other value.

    The two remain distinguishable in the detail line because they route
    differently once withheld: LANDED-WORK waits for a peer's landing, and
    COMMIT-IN-OWNER-REPO needs a cross-repo commit dispatched. Both are the
    successor's work, never a reason to refuse the plan.
    """
    created_roots = _created_roots(rows)
    undeclared: Dict[str, int] = {}
    placeholders: List[str] = []
    missing_requires: List[str] = []
    bad_requires: List[str] = []
    commit_gated: List[str] = []
    unkeyed_landed: List[str] = []
    unclearable: set = set()
    schedulable: List[str] = []
    withheld: List[str] = []
    cache: dict = {} if plan_edge_cache is None else plan_edge_cache
    dangling: List[str] = _frontmatter_edge_dangling(plan_edges, repo_root, cache)
    waiting: List[str] = []

    for row in rows:
        row_id = str(row.get("id") or "<row with no id>")
        gates = row.get("external_gate")
        gates = [g for g in gates if isinstance(g, dict)] if isinstance(gates, list) else []
        # A row the wave-builder will not schedule declares nothing a fire-time driver
        # must resolve, because no driver will fire it: `dispatch_emit/spine_read.py`
        # excludes `deferred: true` and closed-disposition rows from every wave, so
        # their declared paths are never opened. Refusing the whole plan over a
        # placeholder in one of them discards the rows that had nothing to do with it —
        # the same reasoning this function already applies to a withheld cross-repo row.
        #
        # Measured case (coordinator-content-repo
        # docs/plans/2026-07-30-boot-payload-residue-curation-and-dispatch-guards.md):
        # C8b declares `writes: ~/.claude/projects/<project>/memory/` and is
        # `deferred: true` / `pm_approved: false`, withheld behind a FRONTMATTER-level
        # `external_gate: EG1`. An integrator had removed the ROW-level external_gate on
        # correct grounds — the schema types it {owner_repo, condition} for a CROSS-REPO
        # blocker, and EG1 names a machine-local store, not a sibling repo. Both sides
        # were right and the plan still could not certify, because the row was withheld
        # by a mechanism this leg does not read. Scoped to the placeholder leg only.
        #
        # Skipped, NOT withheld: `withheld` becomes `mise_prepped_findings`, which the
        # attest contract (coordinator-content-repo coordinator/docs/wiki/mise-prepped-attest.md)
        # defines as rows held by an uncleared external_gate — work waiting on
        # somebody else. A coded or wont_do row is finished, and a deferred one is
        # out of scope; listing them made a 59-of-70-coded plan on example-game-repo read as a
        # PARTIAL-FIRE excluding 62 rows.
        if _row_is_unschedulable(row):
            continue
        schedulable.append(row_id)
        row_exempt, row_waiting, row_dangling = _sibling_plan_edges(row, row_id, repo_root, cache)
        dangling += row_dangling
        if row_waiting:
            waiting += row_waiting
            withheld.append(row_id)
        row_created = created_roots | row_exempt
        ungated_index, ungated_findings = _ungated_reads(row, row_id)
        for finding in ungated_findings:
            undeclared[finding] = undeclared.get(finding, 0) + 1
        for field, value in _row_declared_paths(row):
            if field != "surface" and _path_is_unresolved_placeholder(value):
                placeholders.append(
                    f"{row_id}: {field} {value.strip()!r} is an unreplaced placeholder, "
                    "not a path (no external_gate clears it)"
                )
                continue
            reason = _path_leaves_repo(
                field, value, root_names, siblings, row_created, nested_names, gitignored_roots
            )
            # external_reads_ungated clears a reads: hit only — never writes:/surface: —
            # per the APM ruling this field exists to serve. Keyed on (path,
            # case-folded owner_repo) against the matched sibling identity, mirroring
            # DoE's SIBLING-NAME correlation; a value with no sibling match (the
            # ROOT-EXISTENCE leg) is not cleared by this field, matching DoE's own
            # acknowledged blind spot there.
            if reason and field in READ_FIELDS:
                sibling = _matched_sibling(value, siblings)
                if sibling is not None:
                    key = (value.strip(), sibling.casefold())
                    if key in ungated_index:
                        reason = None
            if reason and not _gate_covers_reason(value, siblings, gates):
                # One line per DISTINCT fact, with a count. This leg reports a first
                # SEGMENT, so a row writing eleven files under one new directory
                # produced eleven byte-identical lines and one plan produced 35
                # (example-game-workbench-repo's idex-02). A defect restated once per value
                # reads as that many defects and buries the repair under them.
                line = f"{row_id}: {field} {reason}, no external_gate"
                undeclared[line] = undeclared.get(line, 0) + 1
        for index, entry in enumerate(gates):
            if _gate_is_cleared(entry):
                continue
            requires = entry.get("requires")
            if requires is None:
                missing_requires.append(
                    f"{row_id}: external_gate[{index}] has no requires: "
                    f"({' | '.join(REQUIRES_VALUES)})"
                )
            elif requires not in REQUIRES_VALUES:
                bad_requires.append(
                    f"{row_id}: external_gate[{index}] requires: {requires!r} is not "
                    f"{' | '.join(REQUIRES_VALUES)}"
                )
            elif requires == REQUIRES_COMMIT:
                owner = entry.get("owner_repo") or "a sibling repo"
                commit_gated.append(f"{row_id}: commit into {owner}")
                withheld.append(row_id)
                unclearable.add(row_id)
            else:
                withheld.append(row_id)
                if not entry.get("closure_key"):
                    unkeyed_landed.append(
                        f"{row_id}: external_gate[{index}] requires landed-work but "
                        "carries no closure_key — it has no clearance path; add "
                        "closure_key: {kind: deliverable|memo-thread, id}"
                    )
                    unclearable.add(row_id)

    collapsed = [
        line if count == 1 else f"{line} (x{count})"
        for line, count in undeclared.items()
    ]
    defects = collapsed + missing_requires + bad_requires
    if placeholders:
        # Its own kind, not folded into external-dep-undeclared: the repair
        # differs — one replaces a stand-in with the path it stands for, the
        # other adds a gate — and a tally that names only the second sends the
        # author to the wrong fix.
        return _defect("path-placeholder", "; ".join(placeholders + defects), withheld=withheld)
    if dangling:
        return _defect(
            "predecessor-plan-dangling",
            "; ".join(dangling + defects),
            withheld=withheld,
        )
    if defects:
        detail = "; ".join(defects)
        if any("first path segment" in line for line in collapsed):
            # Name the spelling rather than the rule. A plan whose job is to create
            # the directory the refusal names has one correct repair and one lie
            # available, and an author told only "declare it" reaches for the lie.
            detail += (
                " — if this plan CREATES the top-level directory a refusal names, "
                "declare it where this check reads: `writes_under: <segment>/` on "
                "the row that creates it. Writing files deeper inside it does not "
                "declare that the tree gains a root"
            )
        return _defect("external-dep-undeclared", detail, withheld=withheld)
    if unkeyed_landed:
        return _defect("external-gate-unclearable", "; ".join(unkeyed_landed), withheld=withheld)
    if schedulable and all(row_id in unclearable for row_id in schedulable):
        # Asks whether any row can ever clear, not whether every row is withheld:
        # a row waiting on a sibling plan edge or a keyed gate is clearable.
        detail = (
            f"no schedulable row can clear in this run: {', '.join(schedulable)} "
            "each need a cross-repo commit or an unkeyed landed-work gate"
        )
        if commit_gated:
            detail += (
                f" — cross-repo commit ({'; '.join(commit_gated)}): the run belongs in "
                "the owner repo (engine-ask with `repo:` naming it)"
            )
        return _defect("no-row-can-clear", detail, withheld=withheld)
    if withheld:
        # Both populations named, because the withheld set alone says a row is
        # held and not what would release it — one waits for a peer's landing,
        # the other needs a commit dispatched into a tree this run may not write.
        detail = f"{len(set(withheld))} row(s) withheld: {', '.join(sorted(set(withheld)))}"
        if commit_gated:
            detail += (
                f" — of which needing a cross-repo commit ({'; '.join(commit_gated)}), "
                "to be dispatched under per-session assent rather than refused"
            )
        if waiting:
            detail += f" — sibling-plan predecessors: {'; '.join(waiting)}"
        return _pass(detail, withheld=withheld)
    return _pass("no declared path leaves this repo")


# ---------------------------------------------------------------------------
# Predicate: PRIME_EXIT
# ---------------------------------------------------------------------------


#: Matches ``prime_exit_criterion.derived_from`` values this rung will even
#: attempt to resolve — a sizing path under ``state/sizings/``. Anything else
#: (a goal KR, free prose, a foreign-repo sentinel) is out of this rung's
#: business and keeps today's verdict, per Design § Inheritance, gate side.
_SIZING_DERIVED_FROM_RE = re.compile(r"^state/sizings/.+\.ya?ml$")


def _read_sizing_exit_criterion(repo_root: Path, derived_from: str) -> Optional[Dict[str, Any]]:
    """The cited sizing's ``exit_criterion`` mapping, or ``None``.

    Deliberately does NOT import ``ops/deliverable_cascade`` (Design § Inheritance,
    gate side): that module pulls in ``ipc``, ``claim_state``, ``git_native`` and
    ``locked_write`` at module level, which would invert the roadmap→ops layering
    and add a cold-import cost to every ``gate_plan`` call. This helper is a local,
    guarded ``yaml.safe_load`` instead — no side effects, and any failure (missing
    file, path escaping ``repo_root``, unparsable YAML, non-mapping content) is a
    silent ``None``, because this rung is a no-op on anything it cannot resolve:
    never a DEFECT and never an exception.
    """
    if not _SIZING_DERIVED_FROM_RE.match(derived_from):
        return None
    try:
        root = repo_root.resolve()
        candidate = (root / derived_from).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    try:
        loaded = yaml.safe_load(candidate.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(loaded, dict):
        return None
    criterion = loaded.get("exit_criterion")
    return criterion if isinstance(criterion, dict) else None


def _falsifier_shape_defect(
    fm: Dict[str, Any], repo_root: Optional[Path]
) -> Optional[str]:
    """The falsifier's OWN authoring-time SHAPE defects -- misnesting and a
    non-sha-shaped `baseline_ref` -- read through the SAME predicates
    `close_out_and_stamp._evaluate_goal_falsifier_gate` judges them by
    (`_falsifier_misnested`, `_falsifier_block`, the same size/date gate),
    reused rather than restated so this bar and the terminal close-out gate
    cannot disagree about the same plan (gh-klabauter#71, F23b).

    Deliberately NARROWER than that gate: both defects here are checkable
    from the plan's OWN bytes alone -- a `falsifier:` key nested one level
    too shallow, or a `baseline_ref` that is not even sha-shaped, are wrong
    regardless of whether the plan has executed. `_verify_baseline_ref`'s
    own git-ancestry half (does the sha exist, does `HEAD` reach it) is
    NOT reused here -- this module is a ZERO-SPAWN bar by contract (see its
    own module docstring's Budget section), and a git spawn per corpus plan
    is exactly the cost that contract exists to keep off this path.
    `exit_criterion_met` absence and a non-`pass` verdict are not reused
    either -- both describe an OBSERVATION made after the work runs, which
    this pre-execution bar has nothing to observe yet.

    `None` on anything the goal gate itself would decline on (no
    `prime_exit_criterion`, grandfathered, S/XS, a taken exemption, a
    correctly-nested well-formed falsifier) -- never raises, never spawns."""
    if repo_root is None:
        return None
    try:
        # `close_out_and_stamp.falsifier_shape` -- NOT `close_out_and_stamp`
        # itself: that module's top-level imports pull in git commit
        # machinery, ceremony, and session plumbing, which is fine for a
        # terminal once-per-close-out gate but not for this per-plan,
        # ZERO-SPAWN corpus hot path. See `falsifier_shape.py`'s own module
        # docstring for the measured brightline regression that import
        # caused. `close_out_and_stamp.py` imports these SAME names back
        # (re-export) -- this is the one definition, not a second copy.
        from coordinator_core.execute_plan_assemble.falsifier_shape import (
            _BASELINE_REF_CROSS_REPO_RE,
            _DISPOSITION_REF_SHA_RE,
            _falsifier_block,
            _falsifier_exemption,
            _falsifier_misnested,
            _plan_created_on_or_after_grandfather,
            _plan_is_m_plus,
        )
    except Exception:
        return None
    prime = fm.get("prime_exit_criterion")
    if not isinstance(prime, dict):
        return None
    try:
        misnested = _falsifier_misnested(fm)
        falsifier = _falsifier_block(prime)
        effective = falsifier if falsifier is not None else (fm.get("falsifier") if misnested else None)
    except Exception:
        return None

    # Cheap, I/O-free candidates first (pure dict/regex reads): the common
    # case -- a correctly-nested, well-shaped falsifier, or none declared at
    # all -- exits here on every one of a corpus's plans without ever
    # touching disk. `_plan_is_m_plus` below reads a file, and this bar is a
    # ZERO-SPAWN, per-plan corpus hot path (module Budget section) -- paying
    # that read on every prime_exit-carrying plan, defect or not, is what
    # pushed the real-corpus worst case over the 500ms brightline the first
    # time this predicate ran unconditionally
    # (`test_every_real_plan_holds_the_brightline`, 2026-09-27). Deferred
    # until a candidate defect exists to gate.
    candidates: List[str] = []
    if misnested:
        candidates.append(
            "plan declares a top-level falsifier: key as a sibling of "
            "prime_exit_criterion instead of nesting it under "
            "prime_exit_criterion.falsifier"
        )
    if isinstance(effective, dict):
        baseline_ref = effective.get("baseline_ref")
        if isinstance(baseline_ref, str) and baseline_ref.strip():
            stripped = baseline_ref.strip()
            if not _DISPOSITION_REF_SHA_RE.match(stripped) and not _BASELINE_REF_CROSS_REPO_RE.match(
                stripped
            ):
                candidates.append(
                    "prime_exit_criterion.falsifier.baseline_ref is not a "
                    f"resolvable sha shape: {baseline_ref!r}"
                )
    if not candidates:
        return None

    # A candidate exists -- NOW pay for the size/date gate (one file read)
    # to decide whether it is actually in scope, same bounds the goal gate
    # itself uses: a taken exemption, an S/XS plan, or one created before
    # the grandfather date never refuses on these, regardless of what its
    # falsifier looks like.
    try:
        if _falsifier_exemption(prime) is not None:
            return None
        if not _plan_created_on_or_after_grandfather(fm):
            return None
        if not _plan_is_m_plus(fm, repo_root):
            return None
    except Exception:
        return None
    return "; ".join(candidates)


_UNWIRED_MARKER = re.compile(r";\s*UNWIRED\s*:")


def _inherited_clauses(sizing_statement: str) -> str:
    """The sizing clauses a plan must keep: everything before ``; UNWIRED:``, whitespace-normalised."""
    marker = _UNWIRED_MARKER.search(sizing_statement)
    prefix = sizing_statement[: marker.start()] if marker else sizing_statement
    return " ".join(prefix.split())


_KEPT_TAIL_LEAD = " ;.,:\u2013\u2014"


def _engine_rule_statement_kept(plan_statement: str, sizing_statement: str) -> bool:
    """True when the plan statement keeps every clause of the sizing statement that precedes
    its ``; UNWIRED:`` marker, whitespace-normalised; the whole statement when it has no marker.
    Punctuation right after the kept clauses is drift the engine realigns, not a dropped clause."""
    kept = _inherited_clauses(sizing_statement)
    if not kept:
        return False
    plan = " ".join(plan_statement.split())
    if not plan.startswith(kept):
        return False
    if len(plan) == len(kept) or plan[len(kept)] in "; \t":
        return True
    return _punctuated_tail_is_wiring(plan[len(kept):])


def _punctuated_tail_is_wiring(remainder: str) -> bool:
    """True when ``remainder`` (punctuation, then text) leads into the entry point or runnable check,
    never a qualifier that could relax the kept clauses."""
    if remainder[:1] not in _KEPT_TAIL_LEAD:
        return False
    return remainder.lstrip(_KEPT_TAIL_LEAD).lower().startswith(("entry point:", "runnable check:"))


def _separator_realignment(plan_statement: str, kept: str) -> Optional[str]:
    """The statement the engine reports reading when ``plan_statement`` follows the kept clauses with
    punctuation other than ``;`` (the witness shape): clauses verbatim, then ``; `` and the
    appended text. None when the separator is already ``;``/whitespace or nothing follows."""
    plan = " ".join(plan_statement.split())
    if not kept or not plan.startswith(kept) or len(plan) == len(kept):
        return None
    if plan[len(kept)] in "; \t" or not _punctuated_tail_is_wiring(plan[len(kept):]):
        return None
    tail = plan[len(kept):].lstrip(_KEPT_TAIL_LEAD)
    return f"{kept}; {tail}" if tail else kept


def _squash_ws(value: Any) -> str:
    """Collapse every whitespace run in str(value or "") to one space, trimmed."""
    return " ".join(str(value or "").split())


def _prime_exit(
    fm: Dict[str, Any], repo_root: Optional[Path] = None, text: Optional[str] = None
) -> Dict[str, Any]:
    """``prime_exit_criterion.statement`` and ``.derived_from`` non-empty, at
    every size.

    The mandate widens WHERE an existing instrument runs; it builds nothing. It is
    a read-side predicate rather than a ``required`` entry in plan.schema.json for
    the reason the falsifier's own M/L/XL rule is read-side: making it structurally
    required would retroactively invalidate every plan that does not carry one, and
    the only way to revalidate those is to write criteria onto plans nobody
    authored them for.

    ``falsifier`` is deliberately NOT required — its proportionality rule is
    unchanged and is not this bar's business.

    A second, additive rung (Design § Inheritance, gate side / C5): when
    ``derived_from`` resolves under ``repo_root`` to a ``state/sizings/*.yaml``
    record whose ``exit_criterion.accepted`` is non-null, the plan's statement
    must match it (modulo whitespace normalisation) or the verdict is
    ``prime-exit-diverges-from-sizing``. An unresolvable path, a foreign-repo
    path, or a sizing with no or unaccepted ``exit_criterion`` leaves the verdict
    exactly as it was before this rung existed — this rung never turns a PASS
    into an exception, and it is itself a no-op: never a DEFECT on its own account
    beyond the one divergence case above.
    """
    criterion = fm.get("prime_exit_criterion")
    if not isinstance(criterion, dict):
        return _defect(
            "prime-exit-absent",
            "no prime_exit_criterion (required at every size, not only M/L/XL)",
        )
    statement = criterion.get("statement")
    if not str(statement or "").strip():
        return _defect("prime-exit-empty", "prime_exit_criterion carries no statement")
    if is_placeholder(statement):
        return _defect(
            "prime-exit-placeholder",
            "prime_exit_criterion.statement is still a scaffold placeholder "
            "(replace the <REPLACE: ...> marker with the falsifiable sentence)",
        )
    post_stamp = post_stamp_refusal(statement)
    if post_stamp is not None:
        return _defect("prime-exit-post-stamp", post_stamp)
    body_post_stamp = post_stamp_body_refusal(text) if text else None
    if body_post_stamp is not None:
        return _defect("prime-exit-post-stamp", body_post_stamp)
    suite_tier = suite_tier_refusal(statement) or (suite_tier_body_refusal(text) if text else None)
    if suite_tier is not None:
        return _defect("prime-exit-suite-tier", suite_tier)
    doc_approval = (
        doc_approval_refusal(statement)
        or (doc_approval_body_refusal(text) if text else None)
        or (_row_doc_approval_refusal(text) if text else None)
    )
    if doc_approval is not None:
        return _defect("prime-exit-doc-approval", doc_approval)
    derived_from = criterion.get("derived_from")
    if not str(derived_from or "").strip():
        return _defect(
            "prime-exit-underived",
            "prime_exit_criterion has no derived_from (a link, not a self-declaration)",
        )
    if is_placeholder(derived_from):
        return _defect(
            "prime-exit-placeholder",
            "prime_exit_criterion.derived_from is still a scaffold placeholder "
            "(replace it with the sizing object or goal KR it derives from)",
        )
    inherits_accepted = False
    realigned: Optional[str] = None
    if repo_root is not None:
        sizing_exit = _read_sizing_exit_criterion(repo_root, str(derived_from).strip())
        accepted = sizing_exit.get("accepted") if isinstance(sizing_exit, dict) else None
        # The engine's skip record names no accepted criterion for a plan to inherit; this leaf
        # stays free of ops imports (test_import_closure_gains_no_ops_module).
        if isinstance(accepted, dict) and accepted.get("source") == "engine-size-rule":
            kept = _engine_rule_statement_kept(str(statement), str(sizing_exit.get("statement") or ""))
            if not kept:
                return _defect(
                    "prime-exit-diverges-from-sizing",
                    "prime_exit_criterion.statement drops or relaxes a clause of the exit_criterion "
                    f"on {derived_from}; the engine size rule authorizes no rewrite of it (keep every "
                    "clause before `; UNWIRED:` verbatim; the engine realigns only text appended after "
                    "them, so restore the dropped clause and keep the entry point and runnable check after `; `)",
                )
            sizing_text = _squash_ws(sizing_exit.get("statement"))
            if _UNWIRED_MARKER.search(sizing_text) and _squash_ws(statement) != sizing_text:
                realigned = (
                    f"realigned: sizing exit_criterion on {derived_from} carries stale UNWIRED text; "
                    "the plan keeps every clause before it and supplies the entry point and runnable check"
                )
            drift = _separator_realignment(str(statement), _inherited_clauses(sizing_text))
            if drift is not None:
                drift_note = (
                    f"realigned: statement followed the inherited clauses of {derived_from} with "
                    f"punctuation other than `;`; the engine reads it as: {drift}"
                )
                realigned = f"{realigned}; {drift_note}" if realigned else drift_note
        elif isinstance(accepted, dict):
            inherits_accepted = True
            sizing_statement = _squash_ws(sizing_exit.get("statement"))
            if _squash_ws(statement) != sizing_statement:
                drift = _separator_realignment(str(statement), sizing_statement)
                if drift is None:
                    return _defect(
                        "prime-exit-diverges-from-sizing",
                        "prime_exit_criterion.statement drops or relaxes a clause of the accepted "
                        f"exit_criterion on {derived_from}; the engine realigns text appended after "
                        "the inherited clauses itself and never rewrites a dropped or relaxed clause "
                        "(restore the clauses verbatim; put runnable checks after a `; ` separator)",
                    )
                realigned = (
                    f"realigned: statement followed the accepted exit_criterion of {derived_from} with "
                    f"punctuation other than `;`; the engine reads it as: {drift}"
                )
    if not inherits_accepted:
        unwired = wiring_clause_refusal(statement)
        if unwired is not None:
            companion = _wiring_companion_text(criterion, text)
            if companion and wiring_clause_refusal(f"{statement} {companion}") is None:
                unwired = None
        if unwired is not None:
            suggested = _suggested_wiring_statement(text)
            if suggested is not None:
                unwired = f"{unwired} suggested statement: {suggested}"
            return _defect("prime-exit-unwired", unwired)
    shape_defect = _falsifier_shape_defect(fm, repo_root)
    if shape_defect is not None:
        return _defect("prime-exit-falsifier-shape", shape_defect)
    if realigned is not None:
        return {**_pass(f"declared; {realigned}"), "realignment": realigned}
    return _pass("declared")


def _em_owned_exit_warnings(
    plan_path: Path, text: str, fm: Dict[str, Any], plan_edge_cache: Optional[dict] = None
) -> List[str]:
    """Non-verdict warning when every row delivering the prime exit criterion is EM-owned.

    Delivering rows are the open rows the criterion's statement or falsifier cites by id, else
    every open row. A hands-off run performs none of ``EM_OWNED_REASONS``, so it would stop
    after the dispatchable rows with the criterion untouched. Never raises, never changes a verdict."""
    try:
        from coordinator_core.ops.dispatch_emit.spine_read import (
            EM_OWNED_REASONS,
            _is_memo_send_row,
            _is_operator_row,
            read_spine,
        )
        from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed

        raw = [r for r in raw_spine_rows(text) if isinstance(r, dict)]
        # Cheap precheck: a spine with no EM-owned shape skips the second spine read.
        if not any(
            row_is_em_performed(r) or _is_operator_row(r) or _is_memo_send_row(r) for r in raw
        ):
            return []
        exclusions: List[Dict[str, Any]] = []
        rows = read_spine(plan_path, exclusions=exclusions, plan_edge_cache=plan_edge_cache)
        skipped = {
            e["id"]: e.get("reason") for e in exclusions if e.get("reason") != "disposition"
        }
        open_ids = [r.id for r in rows] + list(skipped)
        criterion = fm.get("prime_exit_criterion")
        blob = json.dumps(criterion, default=str) if isinstance(criterion, dict) else ""
        cited = [
            i for i in open_ids if re.search(rf"(?<![\w-]){re.escape(str(i))}(?![\w-])", blob)
        ]
        delivering = cited or open_ids
        if delivering and all(skipped.get(i) in EM_OWNED_REASONS for i in delivering):
            return [
                "prime exit criterion rests only on EM-owned rows "
                f"({', '.join(delivering)}); a hands-off run does not perform them"
            ]
    except Exception:  # noqa: BLE001 - a warning leg never fails the gate
        return []
    return []


_RUNTIME_CODE_SUFFIXES = (".py", ".ts", ".js", ".mjs", ".cs", ".cpp", ".h", ".ps1", ".rs")


def _is_runtime_code_write(path: str) -> bool:
    """True for a code-file write outside a test tree; docs and tests are not runtime seams."""
    parts = [s for s in str(path).replace("\\", "/").split("/") if s]
    if not parts or not parts[-1].lower().endswith(_RUNTIME_CODE_SUFFIXES):
        return False
    base = parts[-1].lower()
    if any(s in ("tests", "test") for s in parts[:-1]):
        return False
    return not (base.startswith("test_") or ".test." in base or base == "conftest.py")


def _wiring_stub(rows: List[tuple]) -> str:
    lines = ["wiring:"]
    for rid, built in rows:
        lines += [f"  - id: {rid}", "    status: not_built", f"    built_path: {built}"]
    return "\n".join(lines)


def _unconsumed_parts(wiring: List[Any]) -> List[tuple]:
    """`(part id, entry)` per `produces` entry no other part `consumes`, for parts naming no consumer."""
    parts = [p for p in wiring if isinstance(p, dict) and p.get("status") != "off_route"]

    def _strs(p: Dict[str, Any], key: str) -> List[str]:
        v = p.get(key)
        return [e for e in v if isinstance(e, str)] if isinstance(v, list) else []

    out = []
    for i, p in enumerate(parts):
        if p.get("consumer") or p.get("consumers"):
            continue
        used = {e for j, q in enumerate(parts) if j != i for e in _strs(q, "consumes")}
        out.extend((str(p.get("id", "?")), e) for e in _strs(p, "produces") if e not in used)
    return out


def _wiring_route_warnings(
    text: str, fm: Dict[str, Any], repo_root: Optional[Path]
) -> List[str]:
    """Advisory lines for a plan with no declared consumer; never raises, never changes a verdict."""
    out: List[str] = []
    try:
        wiring = fm.get("wiring")
        if "wiring" not in fm or wiring is None:
            built = []
            for r in raw_spine_rows(text):
                if str(r.get("disposition") or "open") != "open":
                    continue
                writes = r.get("writes")
                code = [w for w in (writes if isinstance(writes, list) else []) if isinstance(w, str) and _is_runtime_code_write(w)]
                if code:
                    built.append((str(r.get("id", "?")), code[0]))
            if built:
                out.append(
                    "plan rows write runtime code but declare no `wiring:`; paste and complete "
                    "(`wiring: []` states there is no runtime seam):\n" + _wiring_stub(built)
                )
        elif isinstance(wiring, list):
            gaps = _unconsumed_parts(wiring)
            if gaps:
                out.append(
                    "wiring parts produce what no part consumes and name no consumer: "
                    + ", ".join(f"{pid} ({entry})" for pid, entry in gaps)
                    + "; add the consuming part or a `consumer:` naming it"
                )
        criterion = fm.get("prime_exit_criterion")
        derived = criterion.get("derived_from") if isinstance(criterion, dict) else None
        if repo_root is not None and str(derived or "").strip():
            sizing_exit = _read_sizing_exit_criterion(repo_root, str(derived).strip())
            accepted = sizing_exit.get("accepted") if isinstance(sizing_exit, dict) else None
            if isinstance(accepted, dict) and accepted.get("source") != "engine-size-rule":
                refusal = wiring_clause_refusal(sizing_exit.get("statement"))
                if refusal is not None:
                    out.append(f"inherited accepted criterion on {derived}: {refusal}")
    except Exception as exc:  # noqa: BLE001 - a warning leg never fails the gate
        out.append(f"wiring advisory leg raised {type(exc).__name__}: {exc}".splitlines()[0][:300])
    return out


_EXIT_CRITERIA_HEADING = re.compile(r"^##[ \t]+Exit criteria\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
_NEXT_H2 = re.compile(r"^##[ \t]+\S", re.MULTILINE)


def _wiring_companion_text(criterion: Dict[str, Any], text: Optional[str]) -> str:
    """The criterion's falsifier text, the plan's `## Exit criteria` section and the spine rows' acceptance/body: the only places besides the statement that may name its wiring."""

    def flatten(value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(flatten(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return " ".join(flatten(v) for v in value)
        return "" if value is None else str(value)

    parts = [flatten(criterion.get("falsifier"))]
    if text:
        head = _EXIT_CRITERIA_HEADING.search(text)
        if head:
            rest = text[head.end():]
            nxt = _NEXT_H2.search(rest)
            parts.append(rest[: nxt.start()] if nxt else rest)
        parts.extend(
            str(r.get(k) or "")
            for r in raw_spine_rows(text)
            if isinstance(r, dict)
            for k in ("acceptance", "body")
        )
    return " ".join(p for p in parts if p.strip())


def _suggested_wiring_statement(text: Optional[str]) -> Optional[str]:
    """A statement built from entry points and pytest paths named in the rows' acceptance and body, if it passes."""
    if not text:
        return None
    try:
        from coordinator_core.roadmap.wiring_clause import named_wiring

        blob = " ".join(
            str(r.get(k) or "") for r in raw_spine_rows(text) for k in ("acceptance", "body")
        )
        entries, checks = named_wiring(blob)
        if not entries or not checks:
            return None
        statement = f"{entries[0]}; {checks[0]}"
        return statement if wiring_clause_refusal(statement) is None else None
    except Exception:  # noqa: BLE001 - a suggestion never fails the gate
        return None


#: The plan schema this gate validates against, resolved off this module's own
#: location for the reason `_UPGRADE_SCRIPT` is: it names the tree that actually
#: answered, not whichever tree a caller's cwd happens to sit in.
_PLAN_SCHEMA = (
    Path(__file__).resolve().parents[1] / "frontmatter" / "schemas" / "plan.schema.json"
)

#: Schema error fields whose defect another class already reports. Suppressed so
#: the message states one fact once: a plan with no `prime_exit_criterion` would
#: otherwise be told so twice, by PRIME_EXIT and again by the schema walk.
_SCHEMA_FIELDS_OWNED_ELSEWHERE = ("prime_exit_criterion",)

#: The mise-prep attest. Excluded from the schema walk ALWAYS — not as noise
#: reduction but because a gate cannot condition on its own output. These four
#: fields are what `plan.stamp_prepped` WRITES after this bar passes, and a
#: partial hand-written quartet is a schema error whose documented repair is a
#: full re-stamp. Letting it defect here deadlocks that repair: the gate refuses
#: the plan over the exact malformation the stamp it is blocking would fix.
#:
#: Anchored to the field path's top-level segment (Review: coordinator:code-
#: reviewer) — not a substring match, which would also suppress an unrelated
#: field whose name merely happened to contain "mise_prepped".
_SCHEMA_STAMP_FIELD_PREFIX = "mise_prepped"


def _is_stamp_field_error(error: Mapping[str, Any]) -> bool:
    """True when every field an error names belongs to the mise-prep stamp quartet.

    THIS GATE MUST NOT REFUSE OVER THE STAMP IT IS ABOUT TO WRITE. The quartet
    is engine-written metadata, not plan content, so a half-written stamp has
    to stay repairable BY re-stamping -- otherwise the damage blocks its own
    repair path and the plan is bricked out of certification forever.

    The predicate this replaces could never fire (2026-09-18). It compared
    `field.split(".")[0]` against the bare prefix `"mise_prepped"`, but these
    fields are underscore-suffixed (`mise_prepped_by`, `mise_prepped_at`, ...)
    and carry no dot at all, so `split(".")[0]` returned the WHOLE name and the
    comparison was false for every stamp field that has ever existed -- dead
    code written for a dotted-path shape the schema does not use. On top of
    that, `_cf_mise_prepped_stamp_quartet` reports its `field` as a
    COMMA-JOINED list of the missing members (`", ".join(missing)`), which no
    single-name comparison could match either.

    Net effect while it was dead: a plan carrying a partial hand-written
    quartet was graded SCHEMA/DEFECT and `plan.stamp_prepped` refused it
    NOT-PREPPED, telling the author to hand-correct engine-owned fields -- the
    exact outcome the exemption exists to prevent.

    Prefix-matched over every comma-separated member so both shapes resolve,
    and deliberately ALL-of rather than ANY-of: an error naming a stamp field
    alongside a genuine plan-content field is a real defect and must survive.
    """
    raw = str(error.get("field") or "")
    names = [n.strip() for n in raw.split(",") if n.strip()]
    if not names:
        return False
    return all(n.split(".")[0].startswith(_SCHEMA_STAMP_FIELD_PREFIX) for n in names)


#: ``classes["RULINGS"]["kind"]`` for a plan that defers or contradicts an accepted PM ruling.
RULINGS_KIND = "ruling-deferred-or-contradicted"


_RULING_LOCATIONS_SHOWN = 12


def _ruling_locations(locations: List[Dict[str, Any]]) -> str:
    """Where in the plan each RULINGS finding matched: line number, matched phrase and line text."""
    if not locations:
        return ""
    rows = []
    for loc in locations[:_RULING_LOCATIONS_SHOWN]:
        tag = ", ".join(str(loc[k]) for k in ("ruling", "reason") if loc.get(k)) or "unnamed"
        rows.append(f"line {loc['line']} '{loc['phrase']}' [{tag}]: {loc['text']}")
    more = len(locations) - _RULING_LOCATIONS_SHOWN
    tail = f" (+{more} more)" if more > 0 else ""
    return " Matched: " + " | ".join(rows) + tail + "."


_ENGINE_RULE = "engine-size-rule"
_STAMP_FIELD_RE = re.compile(r"^(execution_authorized_by|execution_authorized_note)\s*:")
_ENGINE_STAMP_RE = re.compile(r"""^execution_authorized_by\s*:\s*["']?engine-size-rule["']?\s*(?:#.*)?$""")
_ENGINE_RULE_CUT_BUCKETS = ("defer", "ruled_out", "spun_off")


def _blank_engine_stamp(text: str) -> str:
    """``text`` with the frontmatter ``execution_authorized_by`` / ``execution_authorized_note``
    lines of an engine-size-rule stamp blanked, line numbers kept: the stamp names the rule that
    skipped the touchpoint, and is judged by ``engine_rule_override_defect``, not as prose."""
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return text
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None or not any(_ENGINE_STAMP_RE.match(ln.rstrip()) for ln in lines[1:end]):
        return text
    blanking = False
    for i in range(1, end):
        if _STAMP_FIELD_RE.match(lines[i]):
            blanking = True
        elif lines[i][:1] not in (" ", "\t"):
            blanking = False
        if blanking:
            lines[i] = ""
    return "\n".join(lines)


def engine_rule_override_defect(fm: Mapping[str, Any], *, assume_engine: bool = False) -> Optional[str]:
    """Why an engine-size-rule authorization cannot stand over this plan, else None.

    The engine size rule skips the XS-L touchpoint pause and nothing else: a plan carrying a
    ``deviation``, a ``ruling`` / ``pm_ruling`` override or an approved ``defer`` / ``ruled_out`` /
    ``spun_off`` cut is a change to what the PM ruled, which only the PM or APM signs. Applies
    when the plan is stamped by the rule, or when ``assume_engine`` (the stamp about to be written).
    """
    by = str(fm.get("execution_authorized_by") or "").strip().strip("\"'")
    if not (assume_engine or by == _ENGINE_RULE):
        return None
    found = [k for k in ("deviation", "ruling", "pm_ruling") if fm.get(k)]
    approvals = fm.get("grouping_approvals")
    for bucket in _ENGINE_RULE_CUT_BUCKETS:
        block = approvals.get(bucket) if isinstance(approvals, dict) else None
        if isinstance(block, dict) and block.get("status") not in (None, "pending"):
            found.append(f"grouping_approvals.{bucket}")
    if not found:
        return None
    return (
        f"execution_authorized_by: {_ENGINE_RULE} cannot cover a plan carrying {', '.join(found)}: the engine "
        "size rule skips only the interactive touchpoint and never authorizes departing from a PM verbatim, "
        "PM ruling or register row; a PM or APM sign-off must"
    )


def _sizing_of(fm: Mapping[str, Any]) -> Optional[str]:
    value = str(fm.get("sizing_object") or "").strip()
    if _SIZING_DERIVED_FROM_RE.match(value):
        return value
    criterion = fm.get("prime_exit_criterion")
    derived = str(criterion.get("derived_from") or "").strip() if isinstance(criterion, dict) else ""
    return derived if _SIZING_DERIVED_FROM_RE.match(derived) else None


def _rulings(text: str, repo_root: Path, fm: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Gate the already-read plan ``text`` against the accepted PM rulings register.

    A prep-gate finding, not a deny guard: the detector's refuse becomes a DEFECT
    carrying the ruling ids and its route. Register read and detection are in-process.
    The plan's own sizing adds its PM verbatims to the register; an engine-size-rule stamp
    is judged by ``engine_rule_override_defect``.
    """
    from coordinator_core.ops.rulings.gate import gate_text

    fm = fm or {}
    override = engine_rule_override_defect(fm)
    reply = gate_text(_blank_engine_stamp(text), Path(repo_root), sizing=_sizing_of(fm))
    if reply.get("verdict") != "refuse" and override is None:
        return _pass("no accepted PM ruling deferred or contradicted")
    ids = list(reply.get("deferred") or []) + [
        i for i in (reply.get("contradicted") or []) if i not in (reply.get("deferred") or [])
    ]
    unnamed = len(reply.get("unnamed_deferrals") or [])
    parts = []
    if override is not None:
        parts.append(override)
    if ids:
        parts.append(f"defers or contradicts accepted ruling(s) {', '.join(ids)}")
    if unnamed:
        parts.append(f"{unnamed} unnamed defer-to-PM phrase(s)")
    cites = reply.get("citation_defects") or []
    if cites:
        parts.append("citation defects: " + "; ".join(
            f"{d.get('kind')} {d.get('citation')}" if isinstance(d, dict) else str(d) for d in cites[:5]
        ))
    route = reply.get("route") or "coordinator:apm"
    verbatims = "".join(
        f' PM verbatim behind {rid}: "{text}".' for rid, text in (reply.get("pm_verbatims") or {}).items()
    )
    return _defect(
        RULINGS_KIND,
        f"{'; '.join(parts)}.{_ruling_locations(reply.get('locations') or [])} Route: {route}. "
        "Fix: drop the deferral, or cite the newer PM turn "
        "(`pm_turn: <ref> <YYYY-MM-DD> <ruling-id>`); an unruled question goes to the route "
        "as a named question; a follow-up ask is no exit: add a plan-tasks row whose "
        f"traces_to_brief or body cites the ruling id.{verbatims}",
    )


def _schema(
    fm: Dict[str, Any], prime_exit: Dict[str, Any], parse_error: Optional[str] = None
) -> Dict[str, Any]:
    """``plan.schema.json`` over the frontmatter this gate is about to certify.

    example-retrieval-repo, 2026-09-11: a plan reached approved AND certified carrying
    ``prime_exit_criterion.derived_from`` with a paragraph of prose where the
    schema wants ``^state/sizings/.+\\.yaml$``. The prep gate passed it because
    its own predicates check PRESENCE and non-placeholder-ness, never SHAPE —
    two different questions about the same field. Only the frontmatter-schema
    hook caught it, and only because the author happened to edit the file for an
    unrelated reason, which is not a mechanism.

    Advisory about its own instrument, never about the plan: a schema that
    cannot be read or does not parse PASSES here. A gate that fails closed on a
    missing schema file would refuse every plan in a tree whose vendored schemas
    have not been re-published yet, which is a defect in this gate, not in the
    plans.

    F24b: ``parse_error``, when given, means the PLAN's own frontmatter --
    not the schema -- failed to parse. Reported as the parse error itself and
    nothing else: a schema walk over ``plan_frontmatter``'s fail-safe ``{}``
    would otherwise report every required field missing, which is a true
    but misleading restatement of "this YAML did not parse at all".
    """
    if parse_error is not None:
        return _defect("frontmatter-parse-error", parse_error)
    try:
        from coordinator_core.frontmatter.schema_validate import validate_frontmatter

        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
    except Exception:
        return _pass("not checked: plan.schema.json is unreadable beside this engine")
    errors = [e for e in errors if not _is_stamp_field_error(e)]
    if prime_exit["status"] != "PASS":
        errors = [
            e
            for e in errors
            if not str(e.get("field") or "").startswith(_SCHEMA_FIELDS_OWNED_ELSEWHERE)
        ]
    if not errors:
        return _pass("valid")
    detail = "; ".join(
        f"{e.get('field')}: {e.get('error')}" for e in errors[:4]
    )
    if len(errors) > 4:
        detail += f" (+{len(errors) - 4} more)"
    return _defect("schema-invalid", f"frontmatter violates plan.schema.json — {detail}")


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


def plan_frontmatter(text: str) -> Dict[str, Any]:
    """The plan's frontmatter as a mapping, or ``{}`` when it has none or it does
    not parse.

    Splitting is delegated to ``primitives.split_frontmatter`` — a second
    frontmatter locator is a second place the rule can drift from the one every
    other reader in this engine uses.

    A YAML parse failure and a genuinely EMPTY/absent frontmatter block both
    collapse to ``{}`` here on purpose — every existing predicate over the
    returned mapping (``_census``, ``_prime_exit``, ...) needs nothing more
    than "no fields to read". A caller that needs to tell the two apart (F24b,
    gh-klabauter#71: a YAML parse error was reported as "title/created/author/
    status: required field missing", which sent an author hunting for four
    fields that were never the problem) reads ``frontmatter_parse_error``
    instead, which is the ONLY place that distinction is checked.
    """
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.dispatch_emit.spine_read import load_frontmatter_doc

    split = split_frontmatter(text)
    if split is None:
        return {}
    try:
        loaded = load_frontmatter_doc(split.fm_text)
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def frontmatter_parse_error(text: str) -> Optional[str]:
    """The frontmatter's own YAML parse error, with the parser's line/column,
    or ``None`` when it parses (or there is no frontmatter block at all --
    that is a SPINE/absent-block concern, never a parse error).

    F24b (gh-klabauter#71): wherever this bar reports a defect derived from
    an UNPARSEABLE frontmatter, it must say so as a parse error, not as
    "required field X missing" -- the schema walk over ``plan_frontmatter``'s
    fail-safe ``{}`` cannot tell a plan that never declared ``title:`` from
    one whose YAML a stray tab or an unclosed quote broke, and reported both
    the same way. This reads the same bytes a SECOND time only to recover
    that ONE distinction; ``plan_frontmatter`` itself stays the single
    parse-or-empty reader every other predicate already depends on.
    """
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.dispatch_emit.spine_read import load_frontmatter_doc

    split = split_frontmatter(text)
    if split is None:
        return None
    try:
        load_frontmatter_doc(split.fm_text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            location = f"line {mark.line + 1}, column {mark.column + 1}"
        else:
            location = "unknown location"
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        return f"YAML parse error at {location}: {problem}"
    return None


def raw_spine_rows(text: str) -> List[Dict[str, Any]]:
    """Every spine row AS AUTHORED, including the ones ``read_spine`` excludes.

    ``read_spine`` drops a row carrying an uncleared execution gate — correctly,
    for dispatch. Those rows are this bar's whole subject, so EXTERNAL_DEPS reads
    the raw block. Reading the filtered list would make a plan look cleanest at
    exactly the moment its gates were most numerous.

    An unreadable block yields no rows, which makes EXTERNAL_DEPS pass vacuously —
    deliberately. SPINE has already reported the same file as unreadable in the
    same message, and a second finding derived from rows nobody could parse would
    name a defect that may not exist.
    """
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    result = load_rows_memo(text)
    if result.status is not LocateStatus.LOCATED:
        return []
    return [_with_canonical_disposition(row) for row in result.rows]


#: Authored aliases for a canonical disposition, folded where rows are read so
#: every class sees one spelling. Spines written before ``coded`` was enforced say
#: ``done``.
_DISPOSITION_ALIASES = {"done": "coded"}


def _with_canonical_disposition(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    alias = _DISPOSITION_ALIASES.get(str(row.get("disposition") or "").strip())
    return {**row, "disposition": alias} if alias else row


# ---------------------------------------------------------------------------
# The bar
# ---------------------------------------------------------------------------


_REGISTER_SIZING_RE = re.compile(r"^state/sizings/.+\.yaml$")

_REGISTER_FIX = (
    "  fix: write the register with `sizing-assemble --register <yaml> --write <sizing>`, "
    "claim every row in `register_claims.rows`, or record the missing ruling; mise-prep-upgrade "
    "derives none of these"
)


def _read_sizing_register(
    repo_root: Path, sizing: str, cache: Optional[Dict[str, Optional[bytes]]] = None
) -> Optional[bytes]:
    """The sizing's bytes; ``cache`` (keyed by ``sizing``) lets REGISTER and DONE_CLAUSE share one read."""
    if cache is not None and sizing in cache:
        return cache[sizing]
    try:
        root = repo_root.resolve()
        candidate = (root / sizing).resolve()
        candidate.relative_to(root)
        data: Optional[bytes] = candidate.read_bytes()
    except (OSError, ValueError):
        data = None
    if cache is not None:
        cache[sizing] = data
    return data


def _cited_register_ids(row: Any) -> set:
    cited = row.get("register_rows") if isinstance(row, dict) else None
    if isinstance(cited, str):
        cited = [cited]
    return {str(c) for c in cited} if isinstance(cited, list) else set()


def row_is_open(row: Any) -> bool:
    """True for a spine row whose disposition is ``open`` (the schema default)."""
    if not isinstance(row, dict):
        return False
    return (str(row.get("disposition") or "").strip() or "open") == "open"


def duplicate_open_register_claims(rows: Sequence[Any]) -> Dict[str, List[str]]:
    """``{register id: [row ids]}`` for each id cited by two or more open rows; a closed row never counts."""
    claimants: Dict[str, List[str]] = {}
    for row in rows:
        if not row_is_open(row):
            continue
        for reg in sorted(_cited_register_ids(row)):
            claimants.setdefault(reg, []).append(str(row.get("id")))
    return {reg: ids for reg, ids in claimants.items() if len(ids) > 1}


def _register_citations(rows: Sequence[Any], claimed: set) -> Optional[Dict[str, Any]]:
    """A non-deferred spine row must cite a claimed id; every claimed id must be cited by one."""
    live = [r for r in rows if isinstance(r, dict) and r.get("disposition") != "deferred"]
    if not live:
        return None
    uncited = [str(r.get("id")) for r in live if not (_cited_register_ids(r) & claimed)]
    seen: set = set()
    for r in live:
        seen |= _cited_register_ids(r)
    orphans = sorted(claimed - seen)
    parts = []
    if uncited:
        parts.append(f"spine row(s) citing no claimed register row: {', '.join(uncited)}")
    if orphans:
        parts.append(f"claimed register row(s) cited by no non-deferred spine row: {', '.join(orphans)}")
    if not parts:
        return None
    return _defect("register-citations", "; ".join(parts) + "; set `register_rows` on each row")


def _untraced_step_rows(register: Any, claimed: Sequence[Any], plan_text: str) -> List[str]:
    """Claimed method-step row ids that have no `method-trace` fence in the plan body."""
    from coordinator_core.ops import method_step
    from coordinator_core.ops import requirement_register as rr

    ids = {str(c) for c in claimed}
    traced = method_step.parse_traces(plan_text)
    return [
        str(r[rr.ROW_ID])
        for r in register.rows
        if str(r[rr.ROW_ID]) in ids
        and method_step.is_method_step(r)
        and str(r[rr.ROW_ID]) not in traced
    ]


def _inherited_deviations(
    fm: Dict[str, Any], repo_root: Path, cache: Optional[dict] = None
) -> List[str]:
    """`<plan> <row>` per predecessor `method-trace` carrying `deviation` that no
    `anchor_premises` claim of this plan names (predecessor path and row id both)."""
    from coordinator_core.ops import method_step
    from coordinator_core.roadmap.plan_gate import archived_plan_path

    edges = fm.get("depends_on_plan")
    if not isinstance(edges, list):
        return []
    premises = fm.get("anchor_premises")
    claims = [
        str(p.get("claim") or "").replace("\\", "/")
        for p in (premises if isinstance(premises, list) else [])
        if isinstance(p, dict)
    ]
    cache = cache if cache is not None else {}
    found: List[str] = []
    for edge in edges:
        rel = str(edge.get("plan") or "").replace("\\", "/") if isinstance(edge, dict) else ""
        if not rel or ".." in rel.split("/") or rel.startswith("/"):
            continue
        key = (rel, "method-step-text")
        if key not in cache:
            target = repo_root / rel
            if not target.is_file():
                target = archived_plan_path(repo_root, rel) or target
            try:
                cache[key] = target.read_text(encoding="utf-8")
            except OSError:
                cache[key] = None
        text = cache[key]
        if text is None:
            continue
        for row_id, trace in method_step.parse_traces(text).items():
            if trace.get("deviation") is None:
                continue
            if any(rel in c and row_id in c for c in claims):
                continue
            found.append(f"{rel} {row_id}")
    return found


def _register(
    fm: Dict[str, Any],
    repo_root: Optional[Path],
    spine_rows: Optional[Sequence[Any]] = None,
    sizing_cache: Optional[Dict[str, Optional[bytes]]] = None,
    plan_text: Optional[str] = None,
    plan_edge_cache: Optional[dict] = None,
) -> Dict[str, Any]:
    """REGISTER: the claims resolve and cover the register (``_register_claims``); then, with
    ``plan_text``, no predecessor plan's deviated method step is inherited unnamed."""
    result = _register_claims(fm, repo_root, spine_rows, sizing_cache, plan_text)
    if result["status"] != "PASS" or plan_text is None or repo_root is None:
        return result
    inherited = _inherited_deviations(fm, repo_root, plan_edge_cache)
    if not inherited:
        return result
    return _defect(
        "method-step-inherited-deviation",
        "method-step-inherited-deviation: depends_on_plan predecessor delivers a method step by "
        f"deviation: {', '.join(inherited)}; name each predecessor path and row id in an "
        "`anchor_premises` claim, or re-deliver the step",
    )


def _register_claims(
    fm: Dict[str, Any],
    repo_root: Optional[Path],
    spine_rows: Optional[Sequence[Any]] = None,
    sizing_cache: Optional[Dict[str, Optional[bytes]]] = None,
    plan_text: Optional[str] = None,
) -> Dict[str, Any]:
    """REGISTER: `register_claims` resolves against, and covers, the sizing's register."""
    from coordinator_core.ops import requirement_register as rr

    cited = fm.get("sizing_object")
    cited = cited if isinstance(cited, str) and _REGISTER_SIZING_RE.match(cited) else None
    if "register_claims" not in fm:
        if cited is None or repo_root is None:
            return _pass("not applicable: no register_claims")
        cited_data = _read_sizing_register(repo_root, cited, sizing_cache)
        if cited_data is not None and rr.has_register_key(cited_data):
            cited_register = rr.read_register(cited_data.decode("utf-8", errors="replace"))
            if cited_register is not None:
                return _defect(
                    "register-claims-missing",
                    f"sizing_object {cited} carries a requirement_register, "
                    "but the plan has no register_claims",
                )
        return _pass("not applicable: no register_claims")
    if repo_root is None:
        return _pass("not checked: no repo root")
    claims = fm.get("register_claims")
    sizing = claims.get("sizing") if isinstance(claims, dict) else None
    rows = claims.get("rows") if isinstance(claims, dict) else None
    if (
        not isinstance(sizing, str)
        or not _REGISTER_SIZING_RE.match(sizing)
        or not isinstance(rows, list)
        or not rows
    ):
        return _pass("not checked: register_claims malformed — SCHEMA reports it")
    data = _read_sizing_register(repo_root, sizing, sizing_cache)
    if data is None:
        return _defect(
            "register-sizing-missing",
            f"register_claims names {sizing}, which is absent, unreadable or outside the repo",
        )
    register = rr.read_register(data.decode("utf-8", errors="replace"))
    if register is None:
        return _defect(
            "register-absent",
            f"register_claims names {sizing}, which carries no requirement_register",
        )
    unknown = rr.unknown_row_ids(register, rows)
    unruled = rr.unruled_rows(register.rows)
    if unknown or unruled:
        parts = []
        if unknown:
            parts.append(f"claimed row id(s) absent from {sizing}: {', '.join(unknown)}")
        if unruled:
            parts.append(f"deferred/waived row(s) with no ruling: {', '.join(unruled)}")
        return _defect("register-row-unknown" if unknown else "register-row-unruled", "; ".join(parts))
    pins = claims.get(rr.PINS_KEY)
    if rr.PINS_KEY in claims and pins is not None and not isinstance(pins, dict):
        return _defect(
            "register-pin-missing",
            "register_claims.pins is not an id-to-pin mapping; re-scaffold the plan",
        )
    if isinstance(pins, dict) and pins:
        unpinned = [str(r) for r in rows if str(r) not in {str(k) for k in pins}]
        if unpinned:
            return _defect(
                "register-pin-missing",
                f"register_claims.pins omit {len(unpinned)} claimed row(s): {', '.join(unpinned)}; "
                "re-scaffold the plan",
            )
        drift = rr.pin_drift(register, pins)
        if drift:
            more = f" (+{len(drift) - 1} more)" if len(drift) > 1 else ""
            return _defect(
                rr.REGISTER_PIN_DRIFT_KIND,
                f"register row {drift[0]['id']}: source_text changed since the plan pinned it"
                f"{more}; {rr.PIN_DRIFT_REMEDY}",
            )
    if sizing == cited:
        claimed = {str(r) for r in rows}
        missing = [str(r[rr.ROW_ID]) for r in register.rows if str(r[rr.ROW_ID]) not in claimed]
        if missing:
            return _defect(
                "register-rows-unclaimed",
                f"register_claims.rows omit {len(missing)} row(s) of {sizing}: {', '.join(missing)}",
            )
    if plan_text is not None:
        untraced = _untraced_step_rows(register, rows, plan_text)
        if untraced:
            from coordinator_core.ops import method_step

            return _defect(
                "register-method-trace-missing",
                f"REGISTER: method-step row {', '.join(untraced)} has no method-trace block; "
                + method_step.FENCE_SHAPE,
            )
    if spine_rows:
        defect = _register_citations(spine_rows, {str(r) for r in rows})
        if defect is not None:
            return defect
    return _pass(f"{len(rows)} claimed row(s) resolve in {sizing}")


_TEST_MARKER = "Test: "
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _done_clauses(sizing_doc: Any) -> List[str]:
    """PM done-clauses of a parsed sizing: ``acceptance_rows[].check`` plus the ``Test: `` clauses
    of open/partial register rows. De-duplicated, in first-seen order."""
    if not isinstance(sizing_doc, dict):
        return []
    found: List[str] = []
    acceptance = sizing_doc.get("acceptance_rows")
    for item in acceptance if isinstance(acceptance, list) else []:
        check = item.get("check") if isinstance(item, dict) else None
        if isinstance(check, str) and check.strip():
            found.append(check.strip())
    register = sizing_doc.get("requirement_register")
    rows = register.get("rows") if isinstance(register, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("status") not in ("open", "partial"):
            continue
        text = row.get("source_text")
        if not isinstance(text, str) or _TEST_MARKER not in text:
            continue
        tail = text.rsplit(_TEST_MARKER, 1)[1].split(". ", 1)[0]
        for piece in tail.split("; "):
            clause = piece.strip().rstrip(".").strip()
            if clause:
                found.append(clause)
    return list(dict.fromkeys(found))


def _clause_slug(clause: str) -> str:
    return _NON_ALNUM_RE.sub("_", clause.lower()).strip("_")


def _row_acceptance_counts(row: Dict[str, Any]) -> bool:
    """A coded row shipped, so its acceptance still carries the clause; every other
    unschedulable row never runs."""
    if row.get("deferred") is True or bool(row.get("deferred_until")):
        return False
    disposition = str(row.get("disposition") or "").strip()
    return disposition == "coded" or disposition not in _UNSCHEDULABLE_DISPOSITIONS


def _row_doc_approval_refusal(text: str) -> Optional[str]:
    """Refusal for the first live spine row whose `acceptance:` requires approval of a doc."""
    for row in raw_spine_rows(text):
        if not isinstance(row, dict) or not _row_acceptance_counts(row):
            continue
        refusal = doc_approval_refusal(row.get("acceptance"))
        if refusal is not None:
            return f"row {row.get('id')} acceptance: {refusal}"
    return None


def _done_clause(
    fm: Dict[str, Any],
    repo_root: Optional[Path],
    spine_rows: Optional[Sequence[Any]] = None,
    sizing_cache: Optional[Dict[str, Optional[bytes]]] = None,
) -> Dict[str, Any]:
    """DONE_CLAUSE: every sizing done-clause appears in some live spine row's ``acceptance``."""
    sizing = fm.get("sizing_object")
    if not isinstance(sizing, str) or repo_root is None:
        return _pass("not applicable: no sizing_object")
    data = _read_sizing_register(repo_root, sizing, sizing_cache)
    if data is None:
        return _pass(f"not applicable: {sizing} unreadable")
    if b"acceptance_rows" not in data and _TEST_MARKER.encode() not in data:
        return _pass("not applicable: sizing carries no done-clause")
    try:
        from coordinator_core.ops import requirement_register as rr

        clauses = _done_clauses(rr._load(data.decode("utf-8", errors="replace")))
    except Exception:  # noqa: BLE001 - tolerant reader: an unparseable sizing yields no clause
        clauses = []
    if not clauses:
        return _pass("not applicable: sizing carries no done-clause")
    commands = [
        row["acceptance"]
        for row in spine_rows or ()
        if isinstance(row, dict)
        and isinstance(row.get("acceptance"), str)
        and _row_acceptance_counts(row)
    ]
    unmapped = [
        c for c in clauses
        if not any(c in cmd or _clause_slug(c) in cmd for cmd in commands)
    ]
    if unmapped:
        quoted = "; ".join(f'"{c}"' for c in unmapped)
        return _defect(
            "done-clause-unmapped",
            f"{len(unmapped)} done-clause(s) of {sizing} carried by no row's `acceptance:`: {quoted}; "
            "add an `acceptance:` command carrying it verbatim to the row that proves it",
        )
    return _pass(f"{len(clauses)} done-clause(s) of {sizing} carried by row acceptance")


def _apply_constraint_waivers(fm: Dict[str, Any], classes: Dict[str, Any]) -> None:
    """Honour the plan's ``constraint_waived``: a DEFECT whose kind is a waived, waivable
    constraint id becomes a PASS naming the waiver. A malformed, reasonless, unknown or
    non-waivable entry is a defect, reported on SCHEMA. A plan without the field is untouched."""
    from coordinator_core.roadmap.authoring_constraints import WAIVER_FIELD, read_waivers

    if WAIVER_FIELD not in fm:
        return
    reading = read_waivers(fm)
    for key, value in list(classes.items()):
        if value.get("status") == "DEFECT" and value.get("kind") in reading.waived:
            cid = value["kind"]
            classes[key] = _pass(f"waived: {cid} ({reading.waived[cid]})")
    if not reading.problems:
        return
    detail = "; ".join(f"{p['kind']}: {p['detail']}" for p in reading.problems)
    schema = classes.get("SCHEMA")
    if schema is not None and schema.get("status") == "PASS":
        classes["SCHEMA"] = _defect("constraint-waiver-invalid", f"{WAIVER_FIELD} — {detail}")
    elif schema is not None and schema.get("status") == "DEFECT":
        schema["detail"] = f"{schema['detail']}; {WAIVER_FIELD} — {detail}"


def evaluate_plan(
    plan_path: Path,
    *,
    text: Optional[str] = None,
    root_names: frozenset,
    siblings: Sequence[str],
    repo_root: Optional[Path] = None,
    nested_names: Optional[Dict[str, tuple]] = None,
    gitignored_roots: frozenset = frozenset(),
) -> Dict[str, Any]:
    """The whole bar over one plan. Returns a report; writes nothing.

    ``text`` is the plan's bytes when the caller already holds them — the write
    op holds them under a lock and must gate the exact document it is about to
    stamp, or the recorded sha certifies a body the bar never saw. Omitted, the
    file is read here.

    ``repo_root`` is forwarded to SPINE's directory-existence rung
    (``_writes_shape_refused_at_emit``) — omitted, it falls back to the
    process cwd, matching ``inventory_mint.py``'s own convention for a
    caller with no worktree root at hand.
    """
    if text is None:
        text = plan_path.read_text(encoding="utf-8", errors="replace")
    fm = plan_frontmatter(text)
    parse_error = frontmatter_parse_error(text)
    try:
        from coordinator_core.ops.dispatch_emit.spine_read import _repo_root_of

        edge_root = repo_root if repo_root is not None else _repo_root_of(plan_path)
        plan_edge_cache: dict = {}
        sizing_cache: Dict[str, Optional[bytes]] = {}
        prime_exit = _prime_exit(fm, repo_root, text)
        prime_exit["warnings"] = _em_owned_exit_warnings(plan_path, text, fm, plan_edge_cache)
        prime_exit["wiring_warnings"] = _wiring_route_warnings(text, fm, repo_root)
        classes = {
            "SPINE": _spine(plan_path, text, repo_root, plan_edge_cache),
            "CENSUS": _census(fm, edge_root),
            "EXTERNAL_DEPS": _external_deps(
                raw_spine_rows(text),
                root_names,
                siblings,
                nested_names,
                gitignored_roots,
                repo_root=edge_root,
                plan_edges=fm.get("depends_on_plan"),
                plan_edge_cache=plan_edge_cache,
            ),
            "PRIME_EXIT": prime_exit,
            "CI_RETIRED": _ci_retired(raw_spine_rows(text)),
            "EXECUTOR_COMMIT": _executor_commit(raw_spine_rows(text)),
            "EXECUTOR_HEAVY": _executor_heavy(raw_spine_rows(text), Path(edge_root)),
            "TEST_RUNNER_OUT_OF_ROLE": _test_runner_out_of_role(
                raw_spine_rows(text), Path(edge_root)
            ),
            "NATIVE_TEST": _native_test(
                plan_path, text, fm, Path(edge_root), raw_spine_rows(text), sizing_cache
            ),
            "EXECUTOR_MERGE": _executor_merge(raw_spine_rows(text)),
            "GITIGNORED_WRITES": _gitignored_writes(raw_spine_rows(text), gitignored_roots),
            "CAPABILITIES": _capabilities(fm),
            "SOURCE_PIN": _source_pin(fm),
            "ANCHOR": _anchors(fm, text, edge_root),
            "SCHEMA": _schema(fm, prime_exit, parse_error),
            "RULINGS": _rulings(text, edge_root, fm),
            "REGISTER": _register(
                fm, repo_root, raw_spine_rows(text), sizing_cache, text, plan_edge_cache
            ),
            "DONE_CLAUSE": _done_clause(fm, repo_root, raw_spine_rows(text), sizing_cache),
        }
    except Exception as exc:  # noqa: BLE001 - defense in depth, see ENGINE_ERROR
        # A predicate raising anything OTHER than its own documented exception
        # (SpineReadError et al, already turned into a DEFECT above) is a
        # version-skewed engine, not an authoring gap -- reported as its own
        # status ("ERROR") so the verdict below routes it to ENGINE_ERROR
        # rather than NOT_PREPPED, the same distinction the CLI batch loop
        # already makes at `prep_gate_cli.py :: _engine_error_report`.
        kind = type(exc).__name__
        detail = f"{kind}: {exc}".strip().splitlines()[0][:300]
        classes = {
            "SPINE": {
                "status": "ERROR", "kind": "engine-error", "detail": detail, "withheld": [],
                "mechanical": False, "repair": None,
            }
        }
    _apply_constraint_waivers(fm, classes)
    if any(v["status"] == "ERROR" for v in classes.values()):
        verdict = ENGINE_ERROR
    elif any(v["status"] == "REFUSE" for v in classes.values()):
        verdict = REFUSED
    elif any(v["status"] == "DEFECT" for v in classes.values()):
        verdict = NOT_PREPPED
    else:
        verdict = PREPPED
    withheld = sorted({r for v in classes.values() for r in v["withheld"]})
    status = str(fm.get("status") or "").strip()
    terminal = status in _terminal_statuses()
    message = refusal_message(plan_path, verdict, classes, withheld, terminal=terminal, status=status)
    prime = classes.get("PRIME_EXIT") or {}
    for warning in [*(prime.get("warnings") or []), *(prime.get("wiring_warnings") or [])]:
        message += "\n  advisory: " + str(warning).replace("\n", "\n    ")
    register_duplicates = duplicate_open_register_claims(raw_spine_rows(text))
    for reg, row_ids in register_duplicates.items():
        message += f"\n  advisory: register row {reg} is claimed by open rows {', '.join(row_ids)}"
    return {
        "path": plan_path.as_posix(),
        "verdict": verdict,
        "withheld_rows": withheld,
        "register_duplicates": register_duplicates,
        "classes": classes,
        "terminal": terminal,
        "message": message,
    }


def _terminal_statuses() -> frozenset:
    """Plan statuses meaning "already ran" -- prep is a pre-execution property.

    Imported, never hand-listed: the plans this bar reports as owing nothing
    must be exactly the ones the archive op moves out of `docs/plans/`, or the
    two readers disagree about which plans are still live.
    """
    from coordinator_core.lifecycle_constants import PLAN_ARCHIVABLE_STATUS

    return frozenset(PLAN_ARCHIVABLE_STATUS)


#: The converter this gate routes a NOT-PREPPED author to. It is a SIBLING of this
#: engine — `<engine root>/coordinator/bin/mise-prep-upgrade.py` — so it is resolved
#: off this module's own location, which is the only thing that reliably names the
#: tree that actually answered.
_UPGRADE_SCRIPT = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "mise-prep-upgrade.py"


def _upgrade_fix_line() -> str:
    """The NOT-PREPPED `fix:` line, naming a path its READER can run.

    This message is emitted through `plan.prep_gate` into whatever repo is being
    gated, and the bare relative literal it used to carry —
    `coordinator/bin/mise-prep-upgrade.py` — resolves against THAT repo, where it
    does not exist. Measured on example-retrieval-repo-ue-addon: every NOT-PREPPED verdict the
    op returned named a file absent from the repo it was talking about.

    It is the same defect coordinator-claude's own `mise-prep-gate.py` was repaired
    for, and the two doors disagreed for exactly as long as this one went unfixed:
    the CLI resolved the converter absolutely while the op printed a dead relative
    path for the same plan and the same verdict. A bar that answers differently
    depending on which door you came through is not one bar.

    Fail-open on the repair line — an unresolvable converter is not worth failing a
    verdict over — but never a silent guess: an unnamed path is reported as unnamed
    rather than printed as a specific, plausible, dead one.
    """
    if _UPGRADE_SCRIPT.is_file():
        return (
            f"  fix: python {_UPGRADE_SCRIPT} <plan>  "
            "(derives what the body already declares; never invents a census or a criterion)"
        )
    return (
        "  fix: the mise-prep converter is not present beside this engine — reinstall or "
        "republish agent-klabauter, then rerun"
    )


def _only_schema_defect(classes: Dict[str, Any]) -> bool:
    """True when SCHEMA is the only class not passing.

    The discriminator for which repair line to print. Scoped to SCHEMA ALONE
    on purpose: a plan that also misses a census or a prime_exit_criterion has
    derivable work the converter really can do, and routing it away from the
    converter over a co-occurring shape error would cost more than it saves.
    """
    failing = [k for k, v in classes.items() if v["status"] != "PASS"]
    return failing == ["SCHEMA"]


#: `EXTERNAL_DEPS`'s two declaration paths, the repair menu `_authoring_fix_lines`
#: offers for it. Kept as one place so the CLI's per-class refusal detail and this
#: catalogue cannot name a field the other has renamed out from under it.
def _authoring_fix_lines(failing_classes: "Sequence[str] | set") -> List[str]:
    """Repair lines for a SET of failing class names -- a catalogue, not a
    per-report message. Used where a caller wants the standing repair menu for
    a class (e.g. to check its wording stays current) independent of any one
    plan's report.

    `EXTERNAL_DEPS` names both live declaration paths: `external_gate` for a
    row whose write/read genuinely leaves the repo, `external_reads_ungated`
    (APM ruling) for a row that only EXAMINES a sibling path and never lands
    into it, and `writes_under: [<segment>/]` for a row that CREATES a new
    top-level directory rather than depending on one.
    """
    lines: List[str] = []
    if "EXTERNAL_DEPS" in failing_classes:
        lines.append(
            "  fix: declare `external_gate` on the row for a path that genuinely leaves "
            "this repo, or `external_reads_ungated` (path/owner_repo/reason) for a row "
            "that only reads a sibling path without landing into it; a row CREATING a "
            "new top-level directory declares `writes_under: [<segment>/]` instead of a "
            "gate; a row whose top-level directory a SIBLING plan's row creates declares "
            "`depends_on_plan: [{plan, chunk, gate_kind: output-consumption-runtime}]`"
        )
    if "CENSUS" in failing_classes:
        lines.append(
            "  fix: declare `census: []` if this plan rests on no counted premise, or "
            "one entry per counted claim with question/command/result all filled in; "
            "each command a read-only pipeline the revalidator can re-run, and a counted "
            "result carries `count: <int>` so a re-run compares the number, not the prose"
        )
    if "PRIME_EXIT" in failing_classes:
        lines.append(
            "  fix: declare `prime_exit_criterion.statement` and `.derived_from` "
            "(a sizing object or goal KR, never a self-declaration)"
        )
    if "EXECUTOR_COMMIT" in failing_classes:
        lines.append(f"  fix: {EXECUTOR_COMMIT_FIX}")
    if "EXECUTOR_MERGE" in failing_classes:
        lines.append(f"  fix: {EXECUTOR_MERGE_FIX}")
    if "EXECUTOR_HEAVY" in failing_classes:
        lines.append(f"  fix: {_EXECUTOR_HEAVY_CATALOGUE_FIX} Build or measure command: {build_measure_remedy()}")
    if "TEST_RUNNER_OUT_OF_ROLE" in failing_classes:
        lines.append(f"  fix: {TEST_RUNNER_OUT_OF_ROLE_FIX} {build_measure_remedy()}")
    if "GITIGNORED_WRITES" in failing_classes:
        lines.append(f"  fix: {GITIGNORED_WRITES_FIX}")
    if "CAPABILITIES" in failing_classes:
        lines.append(
            "  fix: declare `capabilities: []` for a plan with no user-facing capability, "
            "or entries with role/click_path/ui_consumer; mise-prep-upgrade derives `[]` "
            "where the body names no UI consumer"
        )
    if "SOURCE_PIN" in failing_classes:
        lines.append(
            "  fix: re-record `local_source_identity` (root plus per-file sha256) "
            "or restore the named file"
        )
    if "REGISTER" in failing_classes:
        lines.append(_REGISTER_FIX)
    return lines


def refusal_message(
    plan_path: Path,
    verdict: str,
    classes: Dict[str, Any],
    withheld: Sequence[str],
    *,
    terminal: bool = False,
    status: str = "",
) -> str:
    """ONE message enumerating every missing declaration at once.

    A bar that reports its failures one at a time makes an author iterate through
    four round trips to learn one thing, each trip re-reading a plan that has not
    changed. Register: one fact per line, the terse alternative where one exists,
    and no override key — there is no way to pass this bar except by declaring
    what it names.

    Prep is a pre-execution property, and `terminal` (a plan whose `status:` is
    already archivable, see `_terminal_statuses`) says so instead of a fix line:
    reported 2026-09-11 by example-store-repo-fb — four agents, ~900k tokens, authoring
    census rows and exit criteria for 28 plans that had already shipped, because
    every reader took the NOT-PREPPED count as a work queue. The verdict itself
    stays unchanged on purpose — the whole-corpus denominator measures bar
    ADOPTION — only the refusal stops reading as work owed.
    """
    name = plan_path.name
    if verdict == ENGINE_ERROR:
        lines = [f"mise-prep: {ENGINE_ERROR} — {name}"]
        for key, value in classes.items():
            if value["status"] != "ERROR":
                continue
            lines.append(f"  {key:<14} {value['detail']}")
        lines.append("  route: PM/engineering — an engine defect, not an authoring gap.")
        return "\n".join(lines)
    if verdict == PREPPED:
        tail = f" ({len(withheld)} row(s) withheld: {', '.join(withheld)})" if withheld else ""
        return f"mise-prep: PREPPED — {name}{tail}"
    lines = [f"mise-prep: {verdict} — {name}"]
    for key in CLASS_ORDER:
        value = classes.get(key)
        if value is None or value["status"] == "PASS":
            continue
        lines.append(f"  {key:<14} {value['detail']}")
    register_failing = classes.get("REGISTER", {}).get("status", "PASS") != "PASS"
    if register_failing and verdict != REFUSED and not terminal:
        lines.append(_REGISTER_FIX)
    if verdict == REFUSED:
        lines.append("  route: PM, not the plan author.")
    elif terminal:
        lines.append(
            f"  status: {status} — this plan has already run; nothing is owed here "
            "(prep is a pre-execution property)."
        )
    elif any(
        v["status"] == "DEFECT" and v["kind"] == "predecessor-plan-dangling"
        for v in classes.values()
    ):
        lines.append(
            "  fix: delete or repoint the dangling depends_on_plan edge(s); a predecessor "
            "moved to archive/ may already be satisfied"
        )
    elif any(
        v["status"] == "DEFECT" and v["kind"] == "prime-exit-underived" for v in classes.values()
    ):
        # No admissible value exists for THIS plan: `derived_from`'s pattern admits
        # only a sizing object, a blitz-trail artifact, or a goal KR, and a
        # pre-sizing-regime plan has none of the three. mise-prep-upgrade DOES
        # derive this field when a sizing object exists, so pointing the author at
        # it here would have them run it, see "0 would change", and reach for the
        # nearest goal KR next -- an answer that does not actually support the
        # statement. Named here rather than left for the author to discover.
        lines.append(
            "  fix: mise-prep-upgrade would report 0 would change for this field — it "
            "derives derived_from only from an existing sizing object. Do not point it "
            "at the nearest goal KR unless that KR genuinely derives this statement; "
            "raise a schema question about what a pre-sizing-regime plan should cite "
            "instead"
        )
    elif _only_schema_defect(classes):
        # The converter DERIVES missing declarations from the plan's own body.
        # It cannot repair a value that is present and the wrong SHAPE, so for
        # a schema-only refusal it writes nothing and reports `0 would be
        # written` — a repair line pointing at a no-op, which costs the author
        # the run it takes to discover that. (example-retrieval-repo, 2026-09-11: ran
        # `--upgrade` across the whole refused set and got exactly that.)
        lines.append(
            "  fix: correct the named field(s) in the plan's frontmatter by hand — "
            "mise-prep-upgrade derives missing declarations and cannot repair a "
            "value that is present and the wrong shape. An engine-written field "
            "(execution_authorized_*) has a producer and is repaired there instead, "
            "never by hand here"
        )
    else:
        # NOT-PREPPED only. A plan authored before this bar existed is missing
        # keys its generator never emitted, and the repair is mechanical for the
        # part that is derivable from the plan's own body. Naming the converter
        # here is what stops each session rediscovering it — a runnable script,
        # never a slash command, because what fails here may have no session.
        # A census command in a refused FORM is stated, not missing: the converter
        # derives nothing for it, so it is named only when another class owes it work.
        unscreenable = classes.get("CENSUS", {}).get("kind") == "census-unscreenable"
        if unscreenable:
            lines.append(
                "  fix: mechanical repair — rewrite each named census command into the allowed "
                "read-only form (grep/find/wc/jq, git <read>), keeping its question; "
                "mise-prep-upgrade converts the shapes it rewrites and derives missing "
                "declarations"
            )
        if (not unscreenable or any(
            k != "CENSUS" and v["status"] != "PASS" for k, v in classes.items()
        )) and not (register_failing and all(
            k == "REGISTER" or v["status"] == "PASS" for k, v in classes.items()
        )) and not all(
            k in (
                "EXECUTOR_COMMIT", "EXECUTOR_MERGE", "EXECUTOR_HEAVY", "TEST_RUNNER_OUT_OF_ROLE",
                "NATIVE_TEST", "GITIGNORED_WRITES", "RULINGS",
            )
            or v["status"] == "PASS"
            for k, v in classes.items()
        ):
            lines.append(_upgrade_fix_line())
    return "\n".join(lines)


def gate_plan(worktree_root: Path, plan_path: Path, *, text: Optional[str] = None) -> Dict[str, Any]:
    """The bar over ONE plan, with the two per-corpus inputs derived here.

    The single entrypoint both ops use, so the read op and the write op cannot
    resolve ``root_names``/``siblings`` differently and disagree about the same
    plan. ``text`` is forwarded to ``evaluate_plan`` — see its docstring for why
    the write op supplies it.

    ONE PLAN PER CALL, and that is a budget decision recorded rather than a
    convenience. Measured on this repo's real corpus (422 plans,
    ``docs/plans/*.md``, process time, warm interpreter): a single plan costs
    1.4ms at the median and 182ms at the worst, so one call sits under the 500ms
    brightline with margin. The same scan over the WHOLE corpus costs 5.9s —
    over the bar by an order of magnitude, and 5.9s of a box ~50 peer sessions
    are queued behind. The cost is concentrated in ``read_spine``'s own YAML
    work (3.8s of the 5.9s), which this module consumes and does not own, so
    there is no local fix that makes a corpus sweep an op. The probe op's set form
    loops ``gate_plan_with_corpus`` under one ``CorpusInputs`` (warm about 10.0s
    over 448 plans, C25), and a probe verdict store keeps an unchanged plan out of
    that loop (EM 01:17Z); ``gate_plan`` itself stays one plan. A corpus CENSUS is a
    different question with a different budget and it already has a home: DoE's
    ``coordinator/bin/mise-prep-gate.py --tally``, human-invoked, outside the
    per-op budget. Re-measure with
    ``coordinator_core/roadmap/tests/test_prep_gate.py::test_every_real_plan_holds_the_brightline``;
    do not raise the number.
    """
    from coordinator_core.git.call_io_scope import call_io_scope

    root_names = repo_root_names(worktree_root)
    with call_io_scope():
        return evaluate_plan(
            plan_path,
            text=text,
            root_names=root_names,
            siblings=fleet_siblings(worktree_root),
            repo_root=worktree_root,
            nested_names=repo_nested_names(worktree_root, root_names),
            gitignored_roots=repo_gitignored_roots(worktree_root),
        )


class CorpusInputs:
    """The per-corpus facts every predicate reads, resolved ONCE per repo root
    rather than once per plan — the same reasoning `gate_plan` already gives for
    computing them per call. A caller gating many plans in the same repo root
    (a directory walk, a corpus tally) derives this once and reuses it, instead
    of re-``iterdir``-ing the repo root once per plan.
    """

    __slots__ = ("repo_root", "root_names", "siblings", "nested_names", "gitignored_roots")

    def __init__(
        self,
        repo_root: Path,
        root_names: frozenset,
        siblings: tuple,
        nested_names: Dict[str, tuple],
        gitignored_roots: frozenset = frozenset(),
    ):
        self.repo_root = repo_root
        self.root_names = root_names
        self.siblings = siblings
        self.nested_names = nested_names
        self.gitignored_roots = gitignored_roots


def corpus_inputs(repo_root: Path) -> CorpusInputs:
    """``CorpusInputs`` for ``repo_root`` — the read-once twin of ``gate_plan``'s
    own per-call derivation, for a caller gating more than one plan standing in
    the same repo.
    """
    root_names = repo_root_names(repo_root)
    return CorpusInputs(
        repo_root=repo_root,
        root_names=root_names,
        siblings=fleet_siblings(repo_root),
        nested_names=repo_nested_names(repo_root, root_names),
        gitignored_roots=repo_gitignored_roots(repo_root),
    )


def gate_plan_with_corpus(plan_path: Path, corpus: CorpusInputs, *, text: Optional[str] = None) -> Dict[str, Any]:
    """``evaluate_plan`` against an already-resolved ``CorpusInputs`` — the
    plan-first, corpus-second calling shape a directory walk wants, alongside
    ``gate_plan``'s repo-root-first, per-call shape.
    """
    from coordinator_core.git.call_io_scope import call_io_scope

    with call_io_scope():
        return evaluate_plan(
            plan_path,
            text=text,
            root_names=corpus.root_names,
            gitignored_roots=corpus.gitignored_roots,
            siblings=corpus.siblings,
            repo_root=corpus.repo_root,
            nested_names=corpus.nested_names,
        )


# ---------------------------------------------------------------------------
# The attest, read back
# ---------------------------------------------------------------------------

#: The four-field mise-prep attest, in the order it is written. Declared once
#: here because both ops and the cross-field rule name the same four keys, and
#: three hand-copies of a quartet is how one of them loses a member.
STAMP_FIELDS = (
    "mise_prepped_by",
    "mise_prepped_at",
    "mise_prepped_sha",
    "mise_prepped_findings",
)

#: The four states a consumer resolves, spelled as DoE's consumer contract
#: spells them (coordinator/docs/wiki/mise-prepped-attest.md § Four states).
CERTIFIED = "CERTIFIED"
STALE = "STALE"
UNSTAMPED = "UNSTAMPED"
MALFORMED = "MALFORMED"


def read_stamp(text: str) -> Dict[str, Any]:
    """Resolve the plan's mise-prep attest to exactly one of four states.

    THE PREDICATE IS THE RECOMPUTED SHA, NEVER FIELD PRESENCE. A reader that
    checks presence accepts a certification of a document that no longer exists,
    and in a world where planning runs waves ahead of execution the stamp-to-fire
    window is wide by construction — a stale stamp is the normal case, not an
    edge case.

    STALE and UNSTAMPED are different words on purpose: a reader told "not
    certified" re-stamps, a reader told "the body changed" re-gates, and the
    wrong repair re-stamps a plan whose defects were never re-checked.

    ``mise_prepped_findings: []`` is PRESENT — a declared-empty, structurally
    different from an absent key, exactly as ``writes: []`` is. Treating it as
    absent would report every clean certification MALFORMED.

    The recipe is ``primitives.approval_body_sha`` — the plan BODY, frontmatter
    excluded, spine disposition bookkeeping neutralised, which is what lets a stamp
    survive its own write, every later ``status`` flip and a ``--coded`` resolve.
    A stamp minted over ``canonical_body_sha`` still reads CERTIFIED. Never ``blitz_land :: _git_blob_sha``, which hashes the
    whole file.
    """
    from coordinator_core.frontmatter.primitives import approval_body_sha, canonical_body_sha

    fm = plan_frontmatter(text)
    body_sha = approval_body_sha(text)
    present = [f for f in STAMP_FIELDS if f in fm]
    recorded_sha = fm.get("mise_prepped_sha")
    recorded_sha = str(recorded_sha).strip() if recorded_sha is not None else None
    findings = fm.get("mise_prepped_findings")
    base = {
        "recorded_by": fm.get("mise_prepped_by"),
        "recorded_at": fm.get("mise_prepped_at"),
        "recorded_sha": recorded_sha,
        "findings": findings if isinstance(findings, list) else None,
        "body_sha": body_sha,
    }
    if not present:
        return {"state": UNSTAMPED, **base}
    if len(present) != len(STAMP_FIELDS):
        base["missing"] = [f for f in STAMP_FIELDS if f not in fm]
        return {"state": MALFORMED, **base}
    if recorded_sha and body_sha and recorded_sha.lower() in (body_sha.lower(), (canonical_body_sha(text) or "").lower()):
        return {"state": CERTIFIED, **base}
    return {"state": STALE, **base}
