"""
coordinator_core.hooks.cater_subagent_start -- engine-side catering
composer for a SubagentStart payload (C2,
docs/plans/2026-08-21-catering-rides-subagentstart.md).

Coordinator-content-repo's former PreToolUse(Agent) hook (`enforce-agent-dispatch-mode.py`)
used to compose its own catering legs for an `Agent`-tool child, but those
legs (including the named-teammate clause, `_compose_teammate_clause`) were
retired from that hook at `10cd4cda9` (2026-08-21, -1001 lines).
`SubagentStart` is now the sole catering path for every child, named or
unnamed, Agent-tool or Workflow `agent()` spawn alike. `docs/research/
spike-verdicts/2026-08-21-subagentstart-additionalcontext-caters-a-workflow-
spawn.md` proved `SubagentStart` `hookSpecificOutput.additionalContext` is a
working per-child injection channel on both shapes of spawn, carrying every
input the existing assembler/provisioner already take (`agent_type`, `cwd`,
`session_id`).

This module composes three legs, in an order load-bearing for how a child
reads the result:

    sidecar offer (report_sidecar) OR miss notice
      -> injected contract blocks
      -> role framing (LAST, unconditional, outside any roster lookup)

A named dispatch's teammate NAME is reachable on this path -- `payload
["agent_type"]` carries it directly, unlike the retired Agent-path hook's
`tool_input.name` gate, which never existed here. There is no fourth,
teammate-clause leg to port: the delivery instruction that clause used to
inject now lives resident in DoE's own agent definitions (`03d81fa41`)
rather than in any hook-injected prose.

In-process only -- no subprocess. `provision_report.py`'s own
`_PROVISION_TIMEOUT_SECONDS = 10` exceeds this registration's entire 5s
`SubagentStart` budget (gating plan § Cost), so a guarded-subprocess call
would be unreachable and a harness-killed hook could strand a sidecar on
disk no child was ever told about -- `_provision` and
`assemble_contract_blocks_for_payload` are called directly, reusing
`coordinator_core.subagent_sandbox.provision_report` and
`coordinator_core.subagent_sandbox.engine` rather than re-deriving
eligibility/assembly logic.

Fail-open on every arm (AC5), matching `provision_report.py`'s contract
verbatim: `compose_catering` never raises, and a failure in any one leg
never suppresses the other two -- each leg is independently wrapped. A
type that resolved and is genuinely not on `policy.report_sidecar` stays
silent for the sidecar leg. This leg has no miss diagnostic of its own:
the one diagnostic that ever existed for an unenumerated-sidecar miss,
`_log_unenumerated_sidecar_miss`, lived on the deleted, uncalled
spawn-time provisioner module and was removed with it, so its absence
here is inherited, not a reviewed choice by this module. Whether this
leg should log the miss is open under DoE DR-151 and out of scope for
this module. That silence is distinct from the population that
genuinely lost a sidecar, which gets the miss notice instead
(`_resolve_sidecar_leg`): a NAMED dispatch whose
`subagent_type` never resolved (its `agent_type` is always the teammate
NAME, never a policy key, so the roster lookup could never have
succeeded for it either way), or a dispatch for which no type resolved
at all.

The `sidecar_path: <path>` and `sidecar_provisioning: missed` marker LINES
are the contract a consuming agent exact-line matches on
(`coordinator/agents/code-reviewer.md` § HARD RULE step 1); keep them
byte-stable, and prefer a literal over a constant when asserting them so
that contract stays visible at the assertion.

NO AGENT-PATH COUNTERPART EXISTS TO BE IDENTICAL TO, and this paragraph
used to claim one. Earlier revisions cited
`_compose_sidecar_offer_text` / `_compose_sidecar_miss_text` in DoE's
`enforce-agent-dispatch-mode.py` as the surviving twin of these strings.
Those functions are GONE: that hook's own docstring says sidecar
provisioning is "retired from this leg entirely" (read at coordinator-content-repo
`work/machine-a/2026-08-22to31`, file at `d29ee0aa9d`), and the identifiers
appear nowhere under `C:/coordinator-content-repo/coordinator/hooks/`. `SubagentStart`
is the SOLE catering path for every child, as this docstring's own opening
already states -- the two halves contradicted each other and the citation
half was the stale one.

Consequence worth stating, because a reviewer, an integrator and the EM
all reasoned about a divergence from code that does not exist: appending
`SIDECAR_MISS_NO_FOREIGN_WRITE` (2026-08-31) diverges this prose from
NOTHING, and no cross-repo memo is owed for it. A memo drafted on that
premise was discarded unsent after one grep against DoE's clone. Do not
re-derive the obligation from this paragraph's history --
that divergence is intentional here and unresolved there, tracked
separately from the marker-line guarantee above.

CONTRACT CHANGE (2026-08-21, agreed with coordinator-content-repo-6d, bug-backlog
`2026-08-21-named-dispatch-catering-resolves-contrac-0755d38ec8ea.yaml`):
`payload["contract_blocks"]` now arrives in one of TWO shapes, and this
module resolves which shape it got before handing anything to
`assemble_contract_blocks_for_payload`:

  (a) a LIST of block-name strings -- an already-selected row, TODAY's
      shape, kept byte-identical for the pre-cutover compatibility window
      (DoE's shim has not cut over on every deploy at once). Passed
      through untouched.
  (b) a MAPPING of `agent_type -> [block names]` -- the new shape. DoE's
      shim still locates and parses `subagent-sandbox-policy.yaml` itself
      (`__file__`-anchored; that boundary does not move), but stops
      pre-selecting a row, because only THIS plane can resolve which type
      a dispatch actually is: a NAMED dispatch's `payload["agent_type"]`
      is the teammate NAME, not a policy key (`resolve_effective_types`
      below), so a caller selecting the row off the raw field silently
      picks nothing for that population. This module tries the raw
      `agent_type` key first (the common, unnamed-dispatch path, no
      back-pointer read needed), then the back-pointer-resolved
      `subagent_type` -- `_resolve_contract_blocks_payload` /
      `_select_contract_blocks_row`.

Anything else (`None`, a string, an int, any other malformed value) is
passed through unchanged -- `assemble_contract_blocks_for_payload`'s own
existing validation handles it exactly as before this change: `None`/falsy
degrades silently to no blocks, any other non-list is reported to stderr by
that function and also degrades to no blocks. This module does not
duplicate that check.

Negative-spec: this module does NOT resolve block NAMES out of
`subagent-sandbox-policy.yaml` itself (i.e. it never reads that YAML file)
-- that stays DoE-owned (`enforce-agent-dispatch-mode.py ::
_resolve_contract_blocks`, keyed off their own policy file). What moved to
this plane is only ROW SELECTION within the map DoE now hands over whole --
picking which `agent_type`'s list of names applies to this dispatch, not
deriving the list itself. `assemble_contract_blocks_for_payload` still owns
turning the selected list of names into rendered block text
(`_assemble_contract_blocks`), exactly as it always has for the list shape.

Negative-spec: this module does NOT call `coordinator_core.dispatch.
provision` (the subagent-sidecar DECISION-OBJECT provisioner) -- that is a
distinct seam (`{"subagent_sidecar": <path>}`, a different marker, a
different document shape) that `enforce-agent-dispatch-mode.py :: main`
never calls either; the three legs ported here are exactly the ones that
hook composes for the Agent path.

AC9 (payload sizing) -- MEASURED, not assumed: for `coordinator:staff-eng`
(the widest `contract_blocks` row on disk, 11 blocks), the assembled
`injected_prompt_blocks` alone measures ~31.9K characters -- roughly 3x the
documented ~10,000-character `additionalContext` cliff BEFORE the sidecar
offer or role framing are added. This is a real finding, not a hypothetical
one; it is carried up in this chunk's own report rather than silently
declared "done" against a payload nobody sized. See that report for the
full breakdown and the plan-level disposition this needs.

The over-cap response is PER-BLOCK and largest-first, never the whole leg:
`compose_catering` displaces blocks in descending size until the composed
total fits, keeps every block that still fits inline in policy order, and
names the displaced ones in the companion-file pointer. Displacing the whole
leg because one 6K consumption contract blew the cap handed the child a
~150-char path in place of the small blocks beside it -- and a subagent never
sees CLAUDE.md, so a rule governing a delegate that does not arrive in its
prompt verbatim is a mechanism converted into compliance. Size order carries
that on its own: the verbatim-delivery blocks are the small ones. There is
deliberately no criticality field to annotate.
"""

from __future__ import annotations

import hashlib
import os
# NOT `import os`. `test_cater_subagent_start_budget.py :: test_module_source_
# never_spawns_a_process` flags the bare module import, because `os.system`/
# `os.popen`/`os.spawn*` are in its `_SPAWN_SIGNATURES` and an import cannot
# be told apart from them statically. The only use here was `os.replace` for
# an atomic rename -- no spawn -- but `Path.replace` is the exact equivalent
# and `Path` is already imported, so the gate stays strict rather than
# learning an exception. Keep it that way: this module has a 5s SubagentStart
# budget and a zero-added-spawn contract, and "does not import os at all" is
# a brighter line to hold than "imports os but promises not to call three of
# its functions".
import re
import secrets
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from hashlib import blake2b
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from coordinator_core._settings_home import claude_config_dir
from coordinator_core.content_root import read_content_root
from coordinator_core.data_root import content_root_for
from coordinator_core.git.repo_root import show_toplevel as _show_toplevel_no_spawn
from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.hooks._payload import field
from coordinator_core.ipc import register_op
from coordinator_core.session import scope as session_scope
from coordinator_core.session.machinery_paths import share_dir as _share_dir
from coordinator_core.subagent_sandbox.engine import (
    _NAMED_TEAMMATE_RE,
    load_policy,
    policy_unresolvable,
    resolve_effective_types,
    resolve_git_root,
)
from coordinator_core.subagent_sandbox.terse_reply import SIDECAR_INVITE_TEXT

#: Permissive canonical-shape match for THIS predicate only -- deliberately
#: NOT `engine._TEAMMATE_CANONICAL_RE` (bug-backlog `2026-08-25-separator-
#: name-miss-marker-hole`). `engine`'s regex VALIDATES a well-formed
#: canonical id (`[A-Za-z0-9_.-]+@session-...`) for callers that need to
#: reject a malformed one; this predicate CLASSIFIES whether a dispatch is
#: a named one AT ALL, and a classifier that inherits a validator's name-
#: charset restriction goes silent on exactly the population it exists to
#: catch -- a teammate named with a separator the validator excludes
#: (`feature/auth-review@session-...`, `docs/api-check@session-...`) whose
#: `subagent_type` never resolved. Matching on the SEPARATOR shape alone
#: (`<non-empty name>@session-<suffix>`) subsumes the strict pattern, so
#: this predicate no longer needs `_TEAMMATE_CANONICAL_RE` at all -- it is
#: not imported here; `engine`'s own module keeps using it for its
#: distinct (validating) job.
_NAMED_TEAMMATE_CANONICAL_SHAPE_RE = re.compile(r"^.+@session-.+$")
from coordinator_core.subagent_sandbox.provision_report import (
    _INTEGRATOR_AGENT_TYPE,
    _exit_interview_section,
    _frontmatter,
    _is_close_receipt_reviewer,
    _is_review_integrator,
    _provision,
    _receipt_agent_type,
    _sanitize_segment,
    _splice_integrator_receipt,
    _splice_review_receipt,
    assemble_contract_block_parts_for_payload,
)

#: Op name the SubagentStart shim relays this leg under (C3). Registered here,
#: not re-derived by the shim -- "no second registration" (plan Anti-scope):
#: this rides the existing SubagentStart registration's dispatch_ops_from_hook
#: call, ALONGSIDE "hooks.track_dispatched_agents" (the bookkeeping op), never
#: as a standalone hooks.json entry of its own.
OP_NAME = "hooks.cater_subagent_start"

#: Same machine-readable marker shape as DoE's Agent-path hook (Concern
#: B.3) -- consumer agents (`coordinator/agents/code-reviewer.md` § HARD
#: RULE step 1) key off this exact line, and AC2 asserts on it.
SIDECAR_PATH_MARKER_PREFIX = "sidecar_path: "

#: Same marker as `enforce-agent-dispatch-mode.py :: _compose_sidecar_miss_
#: text` -- AC5's partial-catering clause tests this exact line. Used ONLY
#: by the no-path miss body (`docs/plans/2026-08-25-a-missed-sidecar-
#: leaves-a-file-the-em-ca.md` AC3) -- the path-bearing miss body reuses
#: `SIDECAR_PATH_MARKER_PREFIX` instead, so a consumer keying off "sidecar_
#: path: " (the same key an ordinary offer uses) finds the sentinel too.
SIDECAR_MISS_MARKER = "sidecar_provisioning: missed"

#: Opening clause shared by all three `_compose_sidecar_miss_text` bodies.
#: The two markers above do NOT discriminate a miss: the path-bearing
#: sentinel body carries `SIDECAR_PATH_MARKER_PREFIX`, the same key an
#: ordinary offer uses, so a consumer keying off markers alone cannot tell
#: "you have a sidecar" from "provisioning missed, here is a sentinel".
#: This lead is the one string every miss body carries and no offer body
#: does.
SIDECAR_MISS_NOTICE_LEAD = "Sidecar provisioning missed"

#: The one act a sidecar-less agent must not take, stated because omitting it
#: was not neutral. Observed 2026-08-31: of two `review-integrator` dispatches
#: that got no scaffold, one skipped its stamp and said so; the other wrote its
#: `integrated_from` receipt into a CONCURRENTLY-RUNNING sibling's sidecar. That
#: receipt was well-formed, at column zero, in valid frontmatter, and attesting a
#: pairing that agent never performed -- and the `review_receipt` gate decides
#: "was this review integrated?" by reading exactly that field. A receipt in the wrong file is strictly worse than a missing one,
#: because absence is the case the guards are built to notice.
#:
#: Appended to every miss body, including the sentinel one: an agent holding a
#: sentinel still has no receipt file of its own, and the sentinel is not a
#: substitute for one.
#: `state/bug-backlog/2026-08-31-missing-sidecar-provisioning-sends-an-integrator-receipt-into-a-siblings-file.yaml`
SIDECAR_MISS_NO_FOREIGN_WRITE = (
    " Never write into another agent's sidecar -- report in your reply "
    "that you skipped it."
)

#: Same machine-readable "key: value" shape as `SIDECAR_PATH_MARKER_PREFIX`
#: (AC9 amendment) -- the pointer a spilled-blocks companion file leaves in
#: `additionalContext` in place of the inlined blocks text.
BLOCKS_COMPANION_MARKER_PREFIX = "blocks_path: "

#: Composed-TOTAL char cap (AC9 amendment). Sized to the largest composed
#: catering on disk (`coordinator:code-reviewer`, 3860 B) plus headroom; the
#: documented ~10,000-char `additionalContext` cliff (spike-verdict
#: 2026-08-21-subagentstart-additionalcontext-caters-a-workflow-spawn.md)
#: remains the hard ceiling this stays well under.
ADDITIONAL_CONTEXT_CHAR_CAP = 4_600

#: Prevalence counter (bug-backlog `2026-08-21-named-dispatch-catering-
#: resolves-contrac-0755d38ec8ea.yaml` deliverable 2) -- same machine-
#: readable "key: value" marker shape as `SIDECAR_PATH_MARKER_PREFIX` /
#: `SIDECAR_MISS_MARKER`, but this one is stderr-only diagnostic output,
#: never part of `additionalContext` (a spawned child must never see it).
#: Fires exactly once per dispatch where `payload["contract_blocks"]` is
#: the mapping shape AND row selection needed the back-pointer leg -- the
#: population that would have composed silently empty under the list-only
#: contract this module had before the fix.
NAMED_DISPATCH_ROW_RESOLVED_MARKER = "named_dispatch_contract_blocks_resolved: 1"


#: Snippet path, relative to the coordinator-claude plugin root, in either
#: of its two known on-disk shapes (see `_resolve_role_append_snippet_path`).
_ROLE_APPEND_RELATIVE = ("snippets", "agent-role-dispatched.md")

def _compose_sidecar_offer_text(sidecar_path: str) -> str:
    """Port of `enforce-agent-dispatch-mode.py ::
    _compose_sidecar_offer_text` -- same DR-091 "unconditional, not an
    offer" framing, same trailing machine-readable marker line, own line,
    newline-preceded. Trimmed of the DoE-local `_message_envelope.compose`/
    `render` prose-capping wrapper (a plugin-resident mechanism this repo
    does not own or import). The body is `SIDECAR_INVITE_TEXT`.
    """
    return (
        "\n\n" + SIDECAR_INVITE_TEXT + "\n" + SIDECAR_PATH_MARKER_PREFIX + sidecar_path
    )


#: Appended to the no-sentinel-path miss body when the dispatch's own `cwd`
#: does not resolve to any git repo at all (`_show_toplevel_no_spawn(cwd)`
#: returned `None`) -- the honest, nameable cause behind an otherwise-generic
#: "no scaffold" notice. This module never guesses a repo from an
#: unresolvable `cwd` (`_provision`'s own klabauter#47 refusal, module
#: docstring), so this is a DIAGNOSIS, not a workaround: it tells the reader
#: WHY provisioning could not happen, rather than leaving a miss that reads
#: identically to an internal engine defect. See
#: `state/bug-backlog/` for the incident this closes: a
#: `coordinator:overengineering-reviewer`/`coordinator:code-reviewer`/
#: `coordinator:review-integrator` dispatch fired with a payload `cwd` set to
#: a non-repo parent directory of several mounted checkouts (a cloud
#: container's ambient session cwd), never to the repo any of them worked in.
SIDECAR_MISS_NO_REPO_CWD_NOTE = (
    " Your dispatch cwd is not inside any git repository, so no repo could "
    "be resolved to hold a sidecar -- this is not an internal error; report "
    "which repo your work targets so the dispatcher can re-check its cwd."
)


def _compose_sidecar_miss_text(
    sentinel_path: str = "", *, is_named: bool = False, no_repo_cwd: bool = False
) -> str:
    """Parameterized over two authored bodies (`docs/plans/2026-08-25-a-
    missed-sidecar-leaves-a-file-the-em-ca.md` AC3), replacing the retired
    single-body `enforce-agent-dispatch-mode.py ::
    _compose_sidecar_miss_text` port -- an eligible type whose provisioning
    came back empty is TOLD, never left to read silence as ineligibility
    (AC5's partial-catering clause).

    `sentinel_path` non-empty (`_resolve_sidecar_leg` wrote a sentinel, or
    reused an existing one): tell the child the sentinel exists and name
    its literal path via `SIDECAR_PATH_MARKER_PREFIX`, same marker shape an
    ordinary sidecar offer uses. `sentinel_path` empty (no sentinel is
    possible or the write itself failed): the no-path body, which never
    tells the child to derive or scaffold its own path -- that instruction
    (`the path your agent definition names`) is retired for both bodies;
    the string is gone by construction (AC3).

    `no_repo_cwd` is only ever true alongside an empty `sentinel_path` --
    a sentinel write itself requires a resolved `git_root`
    (`_write_miss_sentinel`'s own `if not git_root: return ""` gate), so a
    non-repo `cwd` can never reach the sentinel-bearing branch below.
    """
    if sentinel_path:
        return (
            "\n\n"
            + SIDECAR_MISS_NOTICE_LEAD
            + ", but a sentinel scaffold was written for you -- persist your "
            "findings there as normal, and say in them that provisioning "
            "missed."
            + SIDECAR_MISS_NO_FOREIGN_WRITE
            + "\n"
            + SIDECAR_PATH_MARKER_PREFIX
            + sentinel_path
        )
    if is_named:
        # A NAMED teammate's final assistant text is NOT returned to the
        # dispatcher -- delivery is an explicit `SendMessage`, per that
        # tool's own contract ("Your plain text output is NOT visible to
        # other agents"). The unnamed body below tells the child to report
        # "inline in your reply", which for this population names the one
        # channel that goes nowhere: six named `general-purpose` agents
        # dispatched 2026-08-26 each wrote a complete 7-13K report, ended
        # `stop_reason: end_turn`, surfaced to the EM as a bare idle notice,
        # and were recovered only by reading their transcripts off disk.
        # They followed this instruction exactly.
        return (
            "\n\n"
            + SIDECAR_MISS_NOTICE_LEAD
            + " -- "
            "no scaffold exists on disk, and you are a NAMED teammate, whose "
            "final reply text is not returned to the dispatcher. Deliver your "
            "findings with SendMessage to the session that dispatched you, "
            "and say in them that provisioning missed. Ending your turn "
            "without sending delivers nothing."
            + SIDECAR_MISS_NO_FOREIGN_WRITE
            + (SIDECAR_MISS_NO_REPO_CWD_NOTE if no_repo_cwd else "")
            + "\n"
            + SIDECAR_MISS_MARKER
        )
    return (
        "\n\n"
        + SIDECAR_MISS_NOTICE_LEAD
        + " -- no scaffold. Report inline in your reply; say provisioning "
        "missed."
        + SIDECAR_MISS_NO_FOREIGN_WRITE
        + (SIDECAR_MISS_NO_REPO_CWD_NOTE if no_repo_cwd else "")
        + "\n"
        + SIDECAR_MISS_MARKER
    )


def _compose_blocks_pointer_text(
    blocks_rel_path: str, spilled_names: Sequence[str] = ()
) -> str:
    """Short pointer for a spilled-blocks companion file (AC9 amendment) --
    same machine-readable marker shape as `_compose_sidecar_offer_text`, own
    line, newline-preceded. Deliberately terse: the whole point of spilling
    is a deterministically small `additionalContext`.

    `spilled_names` names the blocks that are IN the file, because the spill
    is per-block (largest-first) and not the whole leg: a pointer that named
    nothing would read as "your contract is elsewhere" to a child whose
    remaining blocks are inline directly above it.
    """
    named = ", ".join(spilled_names)
    subject = f"These contract blocks ({named})" if named else "These contract blocks"
    return (
        subject
        + " are part of your dispatch contract and are in the file below "
        "rather than inline -- reading it is expected, not optional.\n"
        + BLOCKS_COMPANION_MARKER_PREFIX
        + blocks_rel_path
    )


def _resolve_blocks_companion_path(
    payload: Dict[str, Any], cwd: Optional[str], sidecar_path: str
) -> Optional[Tuple[Path, str]]:
    """Resolve the on-disk path (and its repo-relative string) for a
    spilled contract-blocks companion file. Anchored in the SAME per-session
    share directory `_provision` already resolves (`state/subagent-share/
    <session_id>/`) -- never re-derives that directory by hand.

    When a sidecar was provisioned this dispatch, its own path already
    carries a collision-safe discriminator (either the caller's
    `provision_key` or `_provision`'s own random nonce) -- reuse that exact
    stem with a `.blocks.md` suffix so the companion file sits beside the
    sidecar under the identical discriminator, without minting a second one.
    When no sidecar was provisioned this dispatch (ineligible type, or a
    provisioning miss), derive the same session-keyed directory `_provision`
    uses and mint an independent nonce-suffixed name -- the 2026-08-15
    concurrent-same-type incident is exactly what a nonce exists to prevent.
    """
    # `repo_root.show_toplevel` walks and never spawns -- the same repoint C2
    # made on the main compose path, applied here too. This leg was MISSED by
    # that pass and only fires on the over-cap companion spill, so a probe on
    # an under-cap agent type (code-reviewer) reads zero spawns while an
    # over-cap one (staff-eng) still pays a `git rev-parse`. Eligibility is the
    # same as C2's: this resolver feeding a lookup whose wrong answer is a
    # MISS, never a wrong verdict -- the function returns None and the caller
    # falls back to inline blocks.
    git_root = _show_toplevel_no_spawn(cwd)
    if not git_root:
        return None
    session_id = payload.get("session_id") or None
    if not session_id:
        return None
    sanitized_session_id = _sanitize_segment(str(session_id))
    if sanitized_session_id is None:
        return None

    session_dir = Path(_share_dir(git_root, sanitized_session_id))

    if sidecar_path:
        sidecar_leaf = Path(sidecar_path).name
        stem = sidecar_leaf[:-3] if sidecar_leaf.endswith(".md") else sidecar_leaf
        leaf_name = f"{stem}.blocks.md"
    else:
        leaf_name = f"blocks-{secrets.token_hex(4)}.md"

    session_dir.mkdir(parents=True, exist_ok=True)
    companion_path = session_dir / leaf_name
    rel_dir = os.path.relpath(session_dir, git_root).replace(os.sep, "/")
    return companion_path, f"{rel_dir}/{leaf_name}"


def _spill_blocks_to_companion(
    payload: Dict[str, Any],
    cwd: Optional[str],
    sidecar_path: str,
    injected_blocks: str,
    *,
    resolved: Optional[Tuple[Path, str]] = None,
) -> Optional[str]:
    """Write `injected_blocks` to its companion file and return the
    resulting repo-relative path, or `None` on any failure. Callers wrap
    this in their own try/except (AC9's fail-open contract) -- this
    function itself does not swallow exceptions, so a caller can tell a
    resolution/write failure apart from "nothing to spill".

    `resolved` lets a caller that already resolved the companion path hand
    it back in. That is not an optimisation: the no-sidecar branch of
    `_resolve_blocks_companion_path` mints a fresh random nonce per call, so
    a caller that needs the path BEFORE deciding what to write (the pointer
    text is itself charged against the cap) must not resolve twice or it
    names one file and writes another.
    """
    if resolved is None:
        resolved = _resolve_blocks_companion_path(payload, cwd, sidecar_path)
    if resolved is None:
        return None
    companion_path, rel_path = resolved
    try:
        with open(companion_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(injected_blocks)
    except OSError:
        return None
    return rel_path


def _plan_blocks_spill(
    block_parts: Sequence[Tuple[str, str]],
    overhead_chars: int,
    blocks_rel_path: str,
) -> List[int]:
    """Indices of `block_parts` to move to the companion file, so that the
    composed total (`overhead_chars` + the blocks leg, pointer included)
    lands at or under `ADDITIONAL_CONTEXT_CHAR_CAP`.

    LARGEST-FIRST, fewest blocks displaced: blocks are considered for spill
    in descending body size and the first prefix of that order which brings
    the total under the cap wins. Size order is the whole policy -- there is
    no criticality field, no per-row annotation and no judgement about which
    block matters, and the property that makes it the right rule is that the
    small blocks are the ones whose whole value is verbatim delivery (a
    subagent never sees CLAUDE.md, so a rule governing a delegate has to
    appear in its prompt), while the 6KB consumption contracts that blow the
    cap are the ones a pointer serves adequately. Ties break toward the
    earlier index, only so the result is deterministic.

    Never permutes: the kept indices are returned to the caller implicitly,
    in the caller's own order (this function returns only what to DROP).
    When even spilling everything does not fit, every index is returned --
    the pre-existing all-or-nothing outcome, which is the floor here rather
    than the default.
    """
    count = len(block_parts)
    by_size_desc = sorted(range(count), key=lambda i: (-len(block_parts[i][1]), i))

    for cut in range(1, count + 1):
        spilled = set(by_size_desc[:cut])
        segments = [body for i, (_name, body) in enumerate(block_parts) if i not in spilled]
        segments.append(
            _compose_blocks_pointer_text(
                blocks_rel_path,
                [block_parts[i][0] for i in range(count) if i in spilled],
            )
        )
        if overhead_chars + len("\n\n" + "\n\n".join(segments)) <= ADDITIONAL_CONTEXT_CHAR_CAP:
            return sorted(spilled)

    return list(range(count))


def _resolve_role_append_snippet_path() -> Optional[Path]:
    """Locate `snippets/agent-role-dispatched.md` under the coordinator-claude
    plugin's CONTENT root -- never a hardcoded plugin path. This module lives
    in agent-klabauter, a different on-disk checkout than the coordinator-claude
    plugin the snippet ships in, so the Agent-path hook's own
    `Path(__file__).resolve().parents[2]` colocated resolution (that hook
    lives INSIDE the plugin it reads from) has nothing to anchor against
    here.

    Mirrors `provision_report.resolve_plugin_root()`'s (C4) fleet-fixing
    THIRD rung ADDED to the two shapes this function already probed --
    `<claude_config_dir>/plugins/coordinator-claude` in both known shapes
    (DoE dev-clone nested under `coordinator/`, marketplace/OSS-mirror at
    that root directly), then the fleet's own content-root pointer file (the
    rung this defect's fleet-box case needs: a plugin root whose live clone
    sits OUTSIDE `.claude` entirely, where `<claude_config_dir>/plugins/
    coordinator-claude` holds only `coordinator/bin`). Does NOT add
    `resolve_plugin_root`'s own leading `CLAUDE_PLUGIN_ROOT` env-var rung --
    that rung is scoped to the contract-blocks leg's own test fixtures
    (`git_repo`, `coordinator_core/hooks/tests/test_cater_subagent_start_
    named_dispatch.py`), which legitimately point it at a snippets root
    that carries contract-block snippets but not this artifact; consulting
    it here would wrongly prefer that root over one that actually has
    `agent-role-dispatched.md`. AC6 ("0 additional process spawns", this
    module's own budget test) additionally treats a bare `import os` as a
    spawn-shaped signature regardless of use, ruling that rung out on this
    leg on process-budget grounds too.

    Does NOT delegate to `resolve_plugin_root()` itself, and does not
    duplicate its `_has_content` probe (`snippets/` existing as a
    directory): that function is shared with the contract-blocks leg, whose
    own test fixtures legitimately point `CLAUDE_PLUGIN_ROOT` at a
    snippets directory that holds contract-block snippets but NOT
    `agent-role-dispatched.md` -- stopping at the first rung with a
    `snippets/` dir (as `resolve_plugin_root` does) would wrongly short-
    circuit before reaching the rung that actually has this artifact. Kept
    (module's own docstring, and this function's own prior version):
    probe for THIS function's own artifact directly at every rung, not a
    directory's mere existence standing in as a proxy for it.

    Returns ``None`` on no match at any rung; the caller fails open to ""
    (Concern D's role-framing leg simply does not fire).
    """

    def _artifact_at(root: Path) -> Optional[Path]:
        candidate = root.joinpath(*_ROLE_APPEND_RELATIVE)
        return candidate if candidate.is_file() else None

    plugin_base = claude_config_dir() / "plugins" / "coordinator-claude"
    for candidate_root in (plugin_base / "coordinator", plugin_base):
        found = _artifact_at(candidate_root)
        if found is not None:
            return found

    try:
        base = read_content_root()
    except OSError:
        base = ""
    if base:
        content_root = content_root_for(base)
        if content_root is not None:
            found = _artifact_at(content_root)
            if found is not None:
                return found

    return None


def _load_role_append() -> str:
    """Fail-open snippet read -- matches every other leg's fail-open
    contract (missing file, unreadable, wrong shape all degrade to "")."""
    try:
        path = _resolve_role_append_snippet_path()
        if path is None:
            return ""
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _select_contract_blocks_row(
    contract_blocks: Mapping, agent_type: str, subagent_type: str
) -> Tuple[Optional[List[str]], Optional[str], bool]:
    """Select `agent_type`'s (or, failing that, `subagent_type`'s) row out
    of a mapping-shaped `payload["contract_blocks"]`. Returns
    ``(selected_or_None, matched_key_or_None, via_backpointer)``.

    Order matters (module docstring): `agent_type` first -- the common,
    unnamed-dispatch path, no back-pointer semantics involved -- then
    `subagent_type`, the back-pointer-resolved leg that only a NAMED
    dispatch needs. `via_backpointer` is True only when the SECOND leg is
    what matched -- exactly the population the prevalence counter
    (`NAMED_DISPATCH_ROW_RESOLVED_MARKER`) exists to measure. Neither key
    present is a lookup-miss, not an error: several catered types
    (`coordinator:git-commit-agent`, `coordinator:atlas-clarity-reviewer`)
    legitimately carry no `contract_blocks` row at all.
    """
    if agent_type and agent_type in contract_blocks:
        return contract_blocks.get(agent_type), agent_type, False
    if subagent_type and subagent_type in contract_blocks:
        return contract_blocks.get(subagent_type), subagent_type, True
    return None, None, False


def _resolve_contract_blocks_payload(
    payload: Dict[str, Any], agent_type: str, subagent_type: str
) -> Dict[str, Any]:
    """Return `payload`, or a shallow-copied patched version of it, ready
    for `assemble_contract_blocks_for_payload` to consume.

    Only the MAPPING shape is patched (module docstring, deliverable 1):
    `payload["contract_blocks"]` is replaced with the selected row's list
    of block names, so the downstream assembler sees exactly the shape it
    has always consumed. The LIST shape and every other value (`None`, a
    string, an int, ...) pass through byte-identical -- this function
    never touches a payload it did not itself recognize as a mapping.

    Emits the prevalence counter (deliverable 4) when row selection needed
    the back-pointer leg, and a stderr diagnostic (deliverable 3) ONLY for
    the genuinely-anomalous case: a row that IS present in the map but
    resolves to an empty/falsy list. A type absent from the map entirely,
    with no back-pointer type either, is the legitimate "no row for this
    type" case and stays silent, matching the sidecar leg's own posture
    toward an unenumerated type.
    """
    raw = payload.get("contract_blocks")
    if not isinstance(raw, Mapping):
        return payload

    selected, matched_key, via_backpointer = _select_contract_blocks_row(
        raw, agent_type, subagent_type
    )
    if via_backpointer:
        print(NAMED_DISPATCH_ROW_RESOLVED_MARKER, file=sys.stderr)
    if matched_key is not None and not selected:
        print(
            "cater_subagent_start: contract_blocks row present but empty "
            f"for {matched_key!r}",
            file=sys.stderr,
        )

    patched = dict(payload)
    patched["contract_blocks"] = selected if selected else []
    return patched


def _is_named_teammate_agent_id(agent_id: str) -> bool:
    """True iff `agent_id` is a named-teammate id, in either shape
    `resolve_effective_types` can hand back -- the EM-side canonical
    `<name>@session-<short>` form, or the subagent-side raw
    `a<name>-<16hex>` form (the Staff Engineer F4 fallback, when `_canonical_
    agent_id` could not canonicalize because `session_id` was absent or
    too short).

    AC2 of the governing plan says not to mint a third spelling of this
    predicate, and for the subagent-side shape that still holds --
    `_NAMED_TEAMMATE_RE` is reused verbatim below. The canonical-shape arm
    diverges deliberately (bug-backlog `2026-08-25-separator-name-miss-
    marker-hole`): `engine._TEAMMATE_CANONICAL_RE` VALIDATES a well-formed
    canonical id for callers that must reject a malformed one, but this
    predicate's job is to CLASSIFY whether a dispatch is named AT ALL --
    a classifier that inherits a validator's name-charset restriction goes
    silent on exactly the malformed-but-real inputs it most needs to flag.
    `_canonical_agent_id` genuinely mints ids like
    `feature/auth-review@session-11111111` for a teammate named with a
    `/`, and such a dispatch whose `subagent_type` never resolved must
    still hit the roster-miss branch below, not go silent. So this arm
    matches permissively on the SEPARATOR shape
    (`_NAMED_TEAMMATE_CANONICAL_SHAPE_RE`, `<non-empty name>@session-
    <suffix>`) rather than `engine`'s stricter charset -- that shape
    subsumes the strict pattern, so this is still only two arms, not a
    third spelling: an unnamed dispatch's bare-hex id (no `@`) matches
    neither."""
    return bool(
        _NAMED_TEAMMATE_CANONICAL_SHAPE_RE.fullmatch(agent_id)
        or _NAMED_TEAMMATE_RE.fullmatch(agent_id)
    )


def _compute_sentinel_leaf(agent_id: str) -> Optional[str]:
    """Collision-free-by-construction leaf for the miss-leg sentinel (AC4).

    `_sanitize_segment` MANGLES rather than rejects (retracted-premise
    section, governing plan): it strips `[^A-Za-z0-9._@-]` and returns
    `None` only for the degenerate empty/dot/dotdot results, so sanitizing
    ALONE is non-injective -- two distinct teammate names can mangle onto
    one sanitized stem, and an idempotent-hit write would then have the
    second dispatch silently reuse the first's sentinel (report
    misattribution). The digest is over the RAW `agent_id`, before
    sanitization, so two names that mangle identically still diverge in
    their digest and get distinct leaves. Deterministic and spawn-free --
    derivable by an EM from `(teammate name, session short id)` alone,
    with no on-disk lookup.

    Returns `None` when `agent_id` sanitizes to a degenerate result (should
    not occur for a well-formed canonical id, but the caller must not write
    a path-less sentinel either way)."""
    sanitized = _sanitize_segment(agent_id)
    if sanitized is None:
        return None
    digest = blake2b(agent_id.encode("utf-8"), digest_size=4).hexdigest()
    return f"{sanitized}-{digest}"


def _compute_unnamed_sentinel_leaf(agent_type: str) -> Optional[str]:
    """Leaf for the miss-leg sentinel of a dispatch that carries NO
    `agent_id` at all -- the population `_compute_sentinel_leaf` cannot
    serve, because its whole key is that id.

    An absent `agent_id` is not a malformed payload. Several live harness
    shapes spawn an unnamed child with the field empty or missing, and
    `_provision` already handles that population by name: its
    `provision_key`/`derived_key` resolution falls through to a random-nonce
    leaf whenever `agent_id` is falsy, and the sidecars it writes there
    carry `agent_id: ''` in their receipt block. This function is that same
    fallback on the miss leg, so the two legs cover the same population
    rather than one silently covering less than the other.

    Nonce, not digest: with no `agent_id` there is nothing stable to key on,
    so there is no identity to be idempotent about and a re-fired dispatch
    is MEANT to open a new doc -- `_provision`'s own nonce branch states the
    same rationale. Readers SCAN the session share directory and classify on
    frontmatter, never on a derived path.

    Returns `None` when `agent_type` sanitizes to a degenerate result -- the
    caller must not write a path-less sentinel.
    """
    sanitized = _sanitize_segment(agent_type)
    if sanitized is None:
        return None
    return f"{sanitized}-{secrets.token_hex(4)}"


def _write_miss_sentinel(
    payload: Dict[str, Any],
    cwd: Optional[str],
    agent_id: str,
    agent_type: str,
    leaf: Optional[str] = None,
) -> str:
    """Write (or idempotently reuse) the miss-leg sentinel scaffold for a
    dispatch that lost its report sidecar to the provisioning race
    (`docs/plans/2026-08-25-a-missed-sidecar-leaves-a-file-the-em-ca.md`
    AC1/AC4/AC5/AC7). Returns the sentinel's repo-relative path, or `""` on
    any failure or when no sentinel is derivable.

    The sentinel is never child-created (that plan's own anti-scope) --
    agent-klabauter writes it eagerly, before the child's first tool call, so an EM
    polling the derivable path never has to distinguish not-yet-written
    from never-provisioned.

    FAIL-OPEN (AC7): the try/except lives HERE, around the write, not in
    `compose_catering`'s outer wrap -- that wrap zeroes both `_resolve_
    sidecar_leg` return values on an exception, which would drop the miss
    marker text entirely, strictly worse than today.

    ATOMICITY (anti-scope): write to a `.tmp-<nonce>` sibling and
    `Path.replace` onto the target, never bare `open(path, "x")` then a
    separate `write()` -- a hook killed between those two steps would leave
    a zero-byte sentinel with no frontmatter key, which an existence-only
    idempotent-hit check would then reuse forever. An existing file at the
    target path IS treated as an idempotent hit (no second write, no
    touch-claim) -- mirrors `_provision`'s own idempotent-hit contract for
    a re-fired dispatch against the same derived leaf.

    SCAFFOLD (AC5): stamps `provisioning: missed` and `scaffold_sha256:
    <hex over the body-below-frontmatter>` into the frontmatter emitted by
    `_frontmatter` (reused, not reimplemented) -- a file present but
    lacking the declared `scaffold_sha256` key is a corrupt/foreign
    scaffold, not a byte-identical-to-template baseline that would drift
    with the template.

    TOUCH-CLAIM: mirrors `_provision`/`_provision_plan_derivable_doc` --
    `session_scope.touch_written_path` fires only on the branch that
    actually wrote bytes, never on an idempotent hit.
    """
    try:
        # `leaf` pre-resolved by the caller is the no-`agent_id` population
        # (`_compute_unnamed_sentinel_leaf`); everything else keys on the id.
        if leaf is None:
            leaf = _compute_sentinel_leaf(agent_id)
        if leaf is None:
            return ""

        # Non-spawning root read, matching this module's own contract
        # ("In-process only -- no subprocess", module docstring) and the
        # sibling legs at `compose_catering`/`assemble_contract_blocks_for_
        # payload`. `resolve_git_root` shells out to `git rev-parse
        # --show-toplevel`; the race arm never reached `_provision`, so it
        # carried NO spawn before this leg existed, and reintroducing one
        # here would break the plan's own zero-added-spawn criterion on the
        # SubagentStart hot path.
        #
        # UNLIKE its read-only siblings, this leg WRITES a receipt-bearing
        # sentinel (the frontmatter splice below) -- "a wrong answer here
        # only means a lookup miss, never a wrong verdict" is true for
        # `compose_catering`'s backpointer read and for
        # `assemble_contract_blocks_for_payload`'s snippet lookup, both of
        # which only ever fail open to absence, but it is FALSE here: a
        # falsy `cwd` handed to `_show_toplevel_no_spawn` walks from this
        # PROCESS's own ambient cwd instead of refusing, which for a
        # multi-repo plan-blitz dispatch is a REAL repo that is simply not
        # this dispatch's target -- exactly how klabauter#47's "durable
        # wrong record" gets written: a sentinel filed under the
        # wrong repo's `state/subagent-share/` that readers then trust. So this leg
        # refuses BEFORE the walk when the caller gave it no target at all,
        # rather than letting an ambient guess stand in for one.
        if not cwd:
            return ""
        git_root = _show_toplevel_no_spawn(cwd)
        if not git_root:
            return ""

        session_id = payload.get("session_id") or None
        if not session_id:
            return ""
        sanitized_session_id = _sanitize_segment(str(session_id))
        if sanitized_session_id is None:
            return ""

        session_dir = Path(_share_dir(git_root, sanitized_session_id))
        session_dir.mkdir(parents=True, exist_ok=True)

        doc_path = session_dir / f"{leaf}.md"
        rel_path = os.path.relpath(doc_path, git_root).replace(os.sep, "/")

        if doc_path.exists():
            # Idempotent hit: a re-fired dispatch against the same derived
            # leaf reuses the existing sentinel rather than clobbering it.
            # No touch-claim here -- this call did not write the bytes.
            return rel_path

        body = "## Run notes\n\n## Observations\n\n" + _exit_interview_section()
        scaffold_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()

        spawned_at = datetime.now(timezone.utc).isoformat()
        frontmatter = _frontmatter(agent_type, spawned_at, str(session_id))
        closing_marker = "---\n\n"
        assert frontmatter.endswith(closing_marker)
        frontmatter = (
            frontmatter[: -len(closing_marker)]
            + "provisioning: missed\n"
            + f"scaffold_sha256: {scaffold_sha256}\n"
            + closing_marker
        )
        doc_text = frontmatter + body

        # The receipt makes the sentinel LEGIBLE to the routing guard, which
        # is most of why the miss leg is worth a file at all. `_provision`
        # splices these onto an ordinary sidecar at dispatch; a sentinel
        # without them is a file the guard scans past, leaving a dispatch that
        # ran indistinguishable from one that never happened. Same seam, same
        # resolved-not-raw stamped type, and the same by-construction mutual
        # exclusion (`_INTEGRATOR_AGENT_TYPE` is not in CLOSE_RECEIPT_REVIEWERS)
        # -- see `provision_report._splice_integrator_receipt`.
        if _is_close_receipt_reviewer(agent_type, ""):
            from coordinator_core.reviewer_vocabulary import CLOSE_RECEIPT_REVIEWERS

            doc_text = _splice_review_receipt(
                doc_text,
                str(session_id),
                agent_id or "",
                _receipt_agent_type(agent_type or "", "", CLOSE_RECEIPT_REVIEWERS),
                spawned_at,
            )
        elif _is_review_integrator(agent_type, ""):
            doc_text = _splice_integrator_receipt(
                doc_text,
                str(session_id),
                agent_id or "",
                _receipt_agent_type(agent_type or "", "", {_INTEGRATOR_AGENT_TYPE}),
                spawned_at,
            )

        tmp_path = session_dir / f"{leaf}.tmp-{secrets.token_hex(4)}.md"
        with open(tmp_path, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(doc_text)
        tmp_path.replace(doc_path)

        # SUBSUME: touch-claim (docs/plans/2026-08-05-in-process-writers-
        # declare-their-writes.md C2), same rationale as `_provision`'s own
        # create branch -- `session_id` here is the RAW payload["session_id"]
        # (the dispatching session).
        session_scope.touch_written_path(str(session_id), rel_path, git_root)

        return rel_path
    except Exception:
        return ""


def _no_repo_cwd_diagnosis(sentinel_path: str, cwd: Optional[str]) -> bool:
    """DIAGNOSIS, not a re-derivation attempt (module docstring, klabauter#47):
    only meaningful once `sentinel_path` is already known empty -- a resolved
    `git_root` would have let `_write_miss_sentinel` succeed, so this can
    only ever be true alongside the no-path body. Shared by both miss-return
    arms in `_resolve_sidecar_leg` rather than each re-deriving the same
    `_show_toplevel_no_spawn(cwd)` check.
    """
    return not sentinel_path and (not cwd or _show_toplevel_no_spawn(cwd) is None)


def _resolve_sidecar_leg(
    payload: Dict[str, Any],
    cwd: Optional[str],
    agent_id: str,
    agent_type: str,
    subagent_type: str,
) -> tuple[str, str]:
    """Resolve the sidecar-offer/miss-notice leg. Returns
    ``(sidecar_path, sidecar_text)``.

    Separates two silences that a single "no type is on the roster" branch
    used to conflate (bug-backlog `2026-08-25-sidecar-provisioning-missed-
    never-fires-f49eb749c024.yaml`; plan `docs/plans/2026-08-25-a-named-
    dispatch-keeps-its-report.md` AC5):

      - a NAMED dispatch (`agent_id` in either named-teammate shape --
        `_is_named_teammate_agent_id`) whose `subagent_type` did NOT
        resolve (the back-pointer row was not yet written, or was never
        written) emits the miss notice. THIS is the population that
        genuinely lost a sidecar: for a named dispatch, `agent_type` is
        always the teammate NAME (never a `report_sidecar` policy key --
        `resolve_effective_types`'s own contract), so the roster lookup
        below is structurally incapable of finding it there; only the
        back-pointer-resolved `subagent_type` could ever have matched, and
        it did not. Every such dispatch ALSO gets a sentinel written
        eagerly here (`_write_miss_sentinel`, `docs/plans/2026-08-25-a-
        missed-sidecar-leaves-a-file-the-em-ca.md`), and the miss notice
        names its literal path -- both the canonical `<name>@session-<short>`
        shape and the raw `a<name>-<16hex>` fallback (`session_id` absent or
        shorter than 8 chars). The consumer is the scanning
        `subagent_sidecar_fill_check` (and an EM listing the share
        directory), never a derived path, so what makes a sentinel findable
        is its existence; the leaf is digest-keyed on the raw id, so the raw
        shape cannot collide with a canonical one. A payload with no
        `session_id` (or no git root) still yields the no-path body, via
        `_write_miss_sentinel`'s own guards.
      - NO type resolved at all (`agent_type` and `subagent_type` both
        falsy) ALSO emits the miss notice -- the resolver-exception arm
        (`compose_catering`'s own `except` catching a `resolve_effective_
        types` raise) and any other payload shape that yields empty legs
        for both. `agent_id` here is whatever the payload
        carried -- empty on the resolver-raise path, but a real bare-hex id
        for an unnamed dispatch that resolved no type at all -- and no arm
        below re-derives a name from it, so no sentinel is possible either
        way; always the no-path body.
      - an UNNAMED dispatch (bare-hex or unresolvable `agent_id`) whose
        `agent_type` resolved but is genuinely absent from `policy.
        report_sidecar` stays SILENT (unchanged) -- `compose_catering`
        runs for every SubagentStart, so this is the majority population,
        and it matches the Agent-path hook's own `_is_report_sidecar_
        eligible` gate on the miss notice verbatim. Firing the marker here
        would broadcast a miss instruction to types whose definitions were
        never catered a sidecar at all.
      - an eligible type whose `_provision` came back empty also emits the
        miss notice (unchanged) -- an eligible dispatch is told, never
        left to read silence as ineligibility. A sentinel is written and
        named for every such dispatch, the raw `a<name>-<16hex>`
        named-teammate shape included. A dispatch carrying no `agent_id` at all is
        served too, on a leaf minted the way `_provision` mints its own --
        that population is unnamed, not malformed, and excluding it left
        the scanning guard blind to exactly the dispatches this leg exists
        to make legible.

    `agent_id`/`agent_type`/`subagent_type` arrive pre-resolved from the
    caller (`compose_catering`) rather than re-derived here --
    `resolve_effective_types`'s back-pointer read is in-process file I/O,
    not a process spawn, but this module still resolves it exactly once
    per dispatch (brightline: "add no second one") now that the
    contract-blocks leg needs `agent_type`/`subagent_type` too.

    `policy_path=None` on both `load_policy` and `_provision` reuses
    `load_policy`'s own fallback (env var, then `CLAUDE_PLUGIN_ROOT`, then the
    plugin content-root rungs). A policy that resolves nowhere emits the miss
    notice for every dispatch, since eligibility is unknowable.
    """
    if not agent_type and not subagent_type:
        # Nothing-resolved arm: no name leg exists to key a sentinel off
        # (AC3), whether `agent_id` is empty (resolver raised) or a bare-hex
        # unnamed id -- the no-path body, unconditionally.
        return "", _compose_sidecar_miss_text()

    if not subagent_type and agent_id and _is_named_teammate_agent_id(agent_id):
        # Every named shape gets a sentinel, the raw `a<name>-<16hex>`
        # fallback included. `subagent_sidecar_fill_check` finds unfilled
        # sidecars by SCANNING the session share directory, so findability is
        # existence, not derivability; withholding the file from the raw shape
        # left the one population that lost six reports with nothing for the
        # fill-check to surface. The leaf digests the RAW id, so a raw id
        # cannot collide with a canonical one. The raw form is reached only
        # when `session_id` is absent (`_write_miss_sentinel` returns "" on
        # its own guard, taking the no-path body) or shorter than the 8 chars
        # canonicalization needs.
        sentinel_path = _write_miss_sentinel(payload, cwd, agent_id, agent_type)
        no_repo_cwd = _no_repo_cwd_diagnosis(sentinel_path, cwd)
        return sentinel_path, _compose_sidecar_miss_text(
            sentinel_path, is_named=True, no_repo_cwd=no_repo_cwd
        )

    policy = load_policy(None)

    sidecar_eligible = bool(
        (agent_type and agent_type in policy.report_sidecar)
        or (subagent_type and subagent_type in policy.report_sidecar)
    )
    if not sidecar_eligible:
        # An absent policy cannot say "ineligible"; only a policy that loaded may stay silent.
        if not (policy.is_empty and policy_unresolvable()):
            return "", ""
    else:
        sidecar_path = _provision(payload, None, cwd) or ""
        if sidecar_path:
            return sidecar_path, _compose_sidecar_offer_text(sidecar_path)

    # An eligible type whose `_provision` came back empty gets a sentinel for
    # every `agent_id` shape, named or not, as above.
    #
    # The stamped type is RESOLVED against the same vocabulary the
    # `sidecar_eligible` gate just consulted, not raw `agent_type`. That gate
    # reads BOTH legs, so a named dispatch admitted via `subagent_type` would
    # otherwise be recorded under `agent_type` -- which for a named dispatch is
    # the teammate's NAME, as this function's own docstring states. Two-leg
    # gate, one-leg record: the same asymmetry fixed in `provision_report`'s
    # receipt stamp and, earlier, in `block_reviewer_bash_outside_allowlist`'s
    # `effective_type` selection (its Divergence 16). Nothing reads this field
    # programmatically today, so this is a correctness-of-record fix rather
    # than a live-defect one -- but the sentinel is a file an EM opens and
    # reads, and it named the wrong agent.
    # An UNNAMED dispatch gets a sentinel too. Readers SCAN
    # `state/subagent-share/<session>/` and classify on frontmatter, never
    # on a derived path. With no file at all, a dispatch that ran correctly
    # reads as one that never happened.
    #
    # It is also the sidecar-less agent's own place to write. Without one, the
    # observed alternatives are both bad: skip the stamp (routing invisible),
    # or write into a still-running sibling's file -- a present, parseable
    # stamp about someone else's work, which is strictly worse than absence
    # (P1, state/bug-backlog/2026-08-31-missing-sidecar-provisioning-sends-an-
    # integrator-receipt-into-a-siblings-file.yaml).
    #
    # A dispatch carrying NO `agent_id` is served as well: an absent id is the
    # ordinary shape for an unnamed child on several live harnesses, and
    # `_provision`'s nonce branch already serves it (its sidecars carry
    # `agent_id: ''`). The leaf cannot key on the id, so it is minted the way
    # `_provision` mints its own -- `_compute_unnamed_sentinel_leaf`.
    stamped_type = _receipt_agent_type(
        agent_type or "", subagent_type or "", policy.report_sidecar
    )
    sentinel_path = ""
    if agent_id:
        sentinel_path = _write_miss_sentinel(payload, cwd, agent_id, stamped_type)
    else:
        sentinel_path = _write_miss_sentinel(
            payload,
            cwd,
            "",
            stamped_type,
            leaf=_compute_unnamed_sentinel_leaf(stamped_type),
        )
    no_repo_cwd = _no_repo_cwd_diagnosis(sentinel_path, cwd)
    return sentinel_path, _compose_sidecar_miss_text(
        sentinel_path,
        is_named=bool(agent_id and _is_named_teammate_agent_id(agent_id)),
        no_repo_cwd=no_repo_cwd,
    )


DOCS_CHECKER_AGENT_TYPE = "coordinator:docs-checker"
DOCS_CHECKER_RAG_CLAUSE = (
    "project-rag is installed: use it for every claim you check. If its tools are absent or a "
    "structural call fails, reply verdict rag_down with ABORT: example-retrieval-repo cannot answer. A "
    "semantic miss, partial_coverage or semantic timeout is not a failure: read the source and cite file:line"
)


def _compose_docs_checker_rag_leg(
    payload: Dict[str, Any], cwd: Optional[str], agent_type: str, subagent_type: str
) -> str:
    """The heavy-use / abort clause for a UE docs-checker with example-retrieval-repo installed, else "".

    Also persists the child's `{run_id, stage}` beside its Workflow run when the payload
    resolves to one. Spawns nothing; a lookup miss never suppresses the clause.
    """
    if DOCS_CHECKER_AGENT_TYPE not in (agent_type, subagent_type, payload.get("agent_type")):
        return ""
    root = cwd or payload.get("cwd")
    if not isinstance(root, str) or not root:
        return ""
    from coordinator_core.ops.dispatch_emit import rag_use

    if not (rag_use.rag_installed(root) and rag_use.is_ue_repo(root)):
        return ""
    try:
        from coordinator_core.ops.dispatch_emit import run_stage_lookup

        found = run_stage_lookup.resolve(payload)
        if found:
            run_dir, hit = found
            run_stage_lookup.record(
                run_dir,
                str(payload.get("agent_id") or payload.get("session_id")),
                hit["run_id"],
                hit["stage"],
            )
    except Exception:
        pass
    return "\n\n" + DOCS_CHECKER_RAG_CLAUSE


_RAG_MARKER_TTL_SECONDS = 7 * 24 * 3600


def _reap_stale_rag_markers(store: Path, now: Optional[float] = None) -> None:
    """Delete markers in ``store`` untouched for ``_RAG_MARKER_TTL_SECONDS``; never raises."""
    import time

    cutoff = (time.time() if now is None else now) - _RAG_MARKER_TTL_SECONDS
    try:
        for entry in store.iterdir():
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
    except OSError:
        return


def _claim_rag_line_once(payload: Dict[str, Any]) -> bool:
    """True when this (session, agent) has not yet been handed the example-retrieval-repo line; claims it.

    The claim is a marker file under `<settings-home>/state/rag-line-once/`, named by a hash of
    the session and agent ids and created exclusively, so concurrent starts of one agent race to
    a single winner. A payload with no session id, or a marker store that cannot be written,
    claims nothing and returns True: the line is never lost to a state fault.
    """
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return True
    try:
        from coordinator_core._settings_home import settings_home

        key = f"{session_id}\0{payload.get('agent_id') or ''}"
        marker = settings_home() / "state" / "rag-line-once" / blake2b(key.encode("utf-8"), digest_size=16).hexdigest()
        marker.parent.mkdir(parents=True, exist_ok=True)
        with open(marker, "x"):
            _reap_stale_rag_markers(marker.parent)
            return True
    except FileExistsError:
        return False
    except Exception:
        return True


def _compose_example_retrieval_repo_leg(payload: Dict[str, Any], cwd: Optional[str], already: str) -> str:
    """The example-retrieval-repo-first line for any worker on a example-retrieval-repo-served repo, else "".

    Withheld when `already` (the legs composed so far) or the worker's own spawn prompt carries
    the line or the example-retrieval-repo plugin's `EXAMPLE-RETRIEVAL-REPO-FIRST` token, and when this (session,
    agent) was already handed it. No subprocess; a lookup miss or error yields "".
    """
    from coordinator_core.ops.dispatch_emit import emit

    if emit._carries_example_retrieval_repo_line(already):
        return ""
    root = cwd or payload.get("cwd")
    if not isinstance(root, str) or not root:
        return ""
    line = emit._example_retrieval_repo_brief_line(_show_toplevel_no_spawn(root) or root)
    if not line:
        return ""
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

    prompt = chan.read_spawn_prompt(chan.spawn_transcript_path(payload))
    if emit._carries_example_retrieval_repo_line(prompt):
        return ""
    if not _claim_rag_line_once(payload):
        return ""
    return "\n\n" + line


_OP_RELAY_AGENT_TYPE = "coordinator:op-relay"


def _compose_ue_citation_leg(
    payload: Dict[str, Any],
    cwd: Optional[str],
    already: str,
    agent_type: str,
    subagent_type: str,
) -> str:
    """The cite-every-UE-fact clause for any worker but op-relay on a UE repo with example-game-repo, else "".

    Dedupes on `CITATION_MARK` against `already` and the worker's own spawn prompt. No
    subprocess; a lookup miss or error yields "".
    """
    if _OP_RELAY_AGENT_TYPE in (agent_type, subagent_type, payload.get("agent_type")):
        return ""
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import CITATION_MARK, ue_citation_clause

    if CITATION_MARK in already:
        return ""
    root = cwd or payload.get("cwd")
    if not isinstance(root, str) or not root:
        return ""
    clause = ue_citation_clause(_show_toplevel_no_spawn(root) or root)
    if not clause:
        return ""
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

    prompt = chan.read_spawn_prompt(chan.spawn_transcript_path(payload))
    if prompt and CITATION_MARK in prompt:
        return ""
    return "\n\n" + clause


_RUN_ID_IN_PROMPT_RE = re.compile(
    r"(?:workflow-sidecars/[A-Za-z0-9_-]+|(?:state|scratch)/warp)/([A-Za-z0-9][A-Za-z0-9._-]{0,200})/"
)


def _run_phase_for_stage(stage: str) -> str:
    """The run-stage `phase` a Workflow stage label starts, or "" for a label that starts none."""
    if "review" in stage:
        return "review"
    if stage in ("plan", "plan-revise", "plan-patch", "plan-prep-repair"):
        return "plan-author"
    return ""


def _advance_run_phase(payload: Dict[str, Any], cwd: Optional[str]) -> None:
    """Stamp the agent-klabauter run's run-stage `phase` when this child is its plan-author or review stage.

    Any agent type: the Workflow child resolves through `run_stage_lookup`, its stage label picks
    the phase, and the run id comes from the spawn prompt's sidecar or `warp/<run>` path. In-process
    reads and at most one atomic write; a miss or error is silent.
    """
    try:
        from coordinator_core.ops.dispatch_emit import run_stage_lookup
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_agent_dispatch_at

        found = run_stage_lookup.resolve(payload)
        phase = _run_phase_for_stage(found[1]["stage"]) if found else ""
        if not phase:
            return
        root = _show_toplevel_no_spawn(cwd or payload.get("cwd"))
        prompt = chan.read_spawn_prompt(chan.spawn_transcript_path(payload))
        match = _RUN_ID_IN_PROMPT_RE.search(prompt.replace("\\", "/")) if prompt else None
        if not root or not match:
            return
        stamp_agent_dispatch_at(record_dir(Path(root), match.group(1)), phase)
    except Exception:
        return


COMMIT_AGENT_TYPE = "coordinator:git-commit-agent"


def _compose_params_prewrite_leg(
    payload: Dict[str, Any], cwd: Optional[str], agent_type: str, subagent_type: str
) -> str:
    """Write the run's land_run params file before a commit agent's first tool call; "" unless it refuses.

    Fires only for `coordinator:git-commit-agent` whose spawn prompt holds one params block. The
    write goes only through `prewrite_for_spawn` (run-token check intact); a refusal leg comes
    back as one line. A prompt that cannot be read or holds no block stays silent: an ordinary
    commit agent has none. One file write, no subprocess.
    """
    if COMMIT_AGENT_TYPE not in (agent_type, subagent_type, payload.get("agent_type")):
        return ""
    root = cwd or payload.get("cwd")
    if not isinstance(root, str) or not root:
        return ""
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

    prompt = chan.read_spawn_prompt(chan.spawn_transcript_path(payload))
    if chan.prompt_params(prompt) is None:
        return ""
    _path, leg = chan.prewrite_for_spawn(_show_toplevel_no_spawn(root) or root, prompt)
    if leg is None:
        return ""
    return f"\n\nparams file not written ({leg}); return error naming it and run nothing."


def compose_catering(payload: Dict[str, Any], *, cwd: Optional[str] = None) -> str:
    """Compose the SubagentStart `hookSpecificOutput.additionalContext`
    catering string for `payload`, or `""` when there is nothing to cater.

    Ports the Agent-path composition ORDER verbatim (module docstring):
    sidecar offer OR miss notice -> injected contract blocks -> role
    framing, role framing LAST and unconditional. Fail-open on every arm
    (AC5): each leg is independently wrapped, so one leg's exception never
    suppresses another -- an unhandled exception anywhere in this function
    is still impossible by construction (every leg below is its own
    try/except), but the whole function is additionally defensive against
    a malformed `payload` (non-dict) up front.

    Never raises. The caller (the SubagentStart shim relaying this op,
    C3) must never see this function brick a spawn.
    """
    if not isinstance(payload, dict):
        return ""

    agent_id = ""
    agent_type = ""
    subagent_type = ""
    try:
        # Non-spawning root read (C2, state/dispatch-briefs/2026-08-21-
        # catering-costs-what-the-work-costs/C2.md): eligible per
        # `resolve_git_root_cheap`'s own stated rule -- every leg fed by
        # `agent_type`/`subagent_type` below fails open to "" on a miss, so a
        # wrong/absent root here only means "this lookup missed", never a
        # wrong VERDICT. `repo_root.show_toplevel` walks and never spawns.
        git_root = _show_toplevel_no_spawn(cwd)
        agent_id, agent_type, subagent_type = resolve_effective_types(payload, git_root)
    except Exception:
        agent_id, agent_type, subagent_type = "", "", ""

    sidecar_path = ""
    sidecar_text = ""
    try:
        sidecar_path, sidecar_text = _resolve_sidecar_leg(
            payload, cwd, agent_id, agent_type, subagent_type
        )
    except Exception:
        sidecar_path, sidecar_text = "", ""

    block_parts: List[Tuple[str, str]] = []
    try:
        resolved_payload = _resolve_contract_blocks_payload(
            payload, agent_type, subagent_type
        )
        block_parts = list(
            assemble_contract_block_parts_for_payload(
                resolved_payload, cwd=cwd, report_sidecar_path=sidecar_path
            )
            or ()
        )
    except Exception:
        block_parts = []
    injected_blocks = "\n\n".join(body for _name, body in block_parts)

    role_append = ""
    try:
        role_append = _load_role_append()
    except Exception:
        role_append = ""

    blocks_leg_text = ("\n\n" + injected_blocks) if injected_blocks else ""

    docs_checker_text = ""
    try:
        docs_checker_text = _compose_docs_checker_rag_leg(
            payload, cwd, agent_type, subagent_type
        )
    except Exception:
        docs_checker_text = ""

    params_text = ""
    try:
        params_text = _compose_params_prewrite_leg(payload, cwd, agent_type, subagent_type)
    except Exception:
        params_text = ""

    rag_text = ""
    try:
        rag_text = _compose_example_retrieval_repo_leg(
            payload, cwd, sidecar_text + blocks_leg_text + docs_checker_text
        )
    except Exception:
        rag_text = ""

    ue_text = ""
    try:
        ue_text = _compose_ue_citation_leg(
            payload, cwd, sidecar_text + blocks_leg_text + docs_checker_text + rag_text,
            agent_type, subagent_type,
        )
    except Exception:
        ue_text = ""

    _advance_run_phase(payload, cwd)

    parts: list[str] = []
    blocks_idx = -1
    if sidecar_text:
        parts.append(sidecar_text)
    if blocks_leg_text:
        blocks_idx = len(parts)
        parts.append(blocks_leg_text)
    if docs_checker_text:
        parts.append(docs_checker_text)
    if params_text:
        parts.append(params_text)
    if rag_text:
        parts.append(rag_text)
    if ue_text:
        parts.append(ue_text)
    if role_append:
        parts.append("\n\n" + role_append)

    # AC9 amendment -- per-block, largest-first: measure the composed TOTAL
    # (all three legs, the shape the harness actually sees) and displace only
    # as many blocks, biggest first, as it takes to fit. A type already under
    # the cap keeps its blocks inline, byte-identical to today (AC1); an
    # over-cap type keeps every block that still fits inline, in policy order,
    # and the pointer names the ones that moved. Spilling the whole leg for
    # one oversized block delivered a ~150-char file path in place of the
    # small verbatim-delivery blocks riding beside it.
    if injected_blocks and sum(len(p) for p in parts) > ADDITIONAL_CONTEXT_CHAR_CAP:
        blocks_rel_path = None
        spilled_indices: List[int] = []
        spilled: set[int] = set()
        try:
            resolved_companion = _resolve_blocks_companion_path(
                payload, cwd, sidecar_path
            )
            if resolved_companion is not None:
                overhead_chars = sum(
                    len(p) for i, p in enumerate(parts) if i != blocks_idx
                )
                spilled_indices = _plan_blocks_spill(
                    block_parts, overhead_chars, resolved_companion[1]
                )
                spilled = set(spilled_indices)
                blocks_rel_path = _spill_blocks_to_companion(
                    payload,
                    cwd,
                    sidecar_path,
                    "\n\n".join(block_parts[i][1] for i in spilled_indices),
                    resolved=resolved_companion,
                )
        except Exception:
            blocks_rel_path = None
        if blocks_rel_path:
            segments = [
                body for i, (_name, body) in enumerate(block_parts) if i not in spilled
            ]
            segments.append(
                _compose_blocks_pointer_text(
                    blocks_rel_path, [block_parts[i][0] for i in spilled_indices]
                )
            )
            parts[blocks_idx] = "\n\n" + "\n\n".join(segments)
        # A resolution/write failure falls back to the inline blocks leg
        # already sitting in `parts[blocks_idx]` -- today's behaviour, over
        # cap but never worse, never silent, never raised (AC9 fail-open).

    return "".join(parts)


#: Repo roots with a cadence reap running; stops a second SubagentStart from queuing a duplicate while the stamp is still being claimed.
_REAP_INFLIGHT: set = set()


def _kick_untracked_reap(cwd: Optional[str]) -> None:
    """Start the cadence sidecar reap detached on the engine's executor when it is due.

    The hook pays one `stat` (`reap_is_due`); the scan and removals run off the
    event loop and are never awaited. Never raises, never spawns a process.
    """
    root = None
    try:
        import asyncio

        from coordinator_core import sidecar_reap
        from coordinator_core.session.liveness import session_live

        root = _show_toplevel_no_spawn(cwd) if cwd else None
        if not root or root in _REAP_INFLIGHT or not sidecar_reap.reap_is_due(root):
            return

        def _run() -> None:
            try:
                sidecar_reap.reap_untracked_if_due(root, session_live)
            except Exception:
                pass
            finally:
                _REAP_INFLIGHT.discard(root)

        _REAP_INFLIGHT.add(root)
        asyncio.get_running_loop().run_in_executor(None, _run)
    except Exception:
        _REAP_INFLIGHT.discard(root)


@register_op(OP_NAME)
async def _handler(params: dict, repo_root=None) -> dict:
    """SubagentStart relay target (C3) -- registration only, no second hooks.json
    entry (module docstring, "no second registration"). The existing SubagentStart
    shim relays this op via `ipc.py :: dispatch_ops_from_hook` ALONGSIDE
    `hooks.track_dispatched_agents`, bookkeeping op FIRST.

    Order is load-bearing, not this handler's to enforce: `dispatch_ops_from_hook`
    is sequential by contract, and `resolve_effective_types` (called inside
    `compose_catering` -> `_resolve_sidecar_leg`) resolves a named dispatch's
    `subagent_type` through a back-pointer into `dispatched-agents.txt` -- the
    file the bookkeeping leg writes on this SAME event. Called before that write
    lands, a named teammate's back-pointer read is a lookup-miss (empty string,
    fail-open per `_read_backpointer_subagent_type`'s own contract) -- never an
    error, just a silently worse catering result. This handler assumes its
    caller places the bookkeeping op first, exactly as the module docstring and
    the owning plan's chunk ordering direct; it does not (and cannot, from
    inside a single relayed op) verify that its caller obeyed that ordering.

    `params` IS the SubagentStart payload verbatim -- the same shape
    `compose_catering` and `resolve_effective_types` already consume
    (`agent_type`, `agent_id`, `cwd`, `session_id`), not a re-shaped subset.

    Runs `compose_catering` off the event loop (`asyncio.to_thread`) --
    `_provision`'s sidecar write and the role-append snippet read are both
    synchronous file I/O, and this module's own async-handler-discipline peers
    (`hooks.track_dispatched_agents`) hold the same rule for write-shaped work.

    Returns a `context_only("SubagentStart", ...)` envelope when
    `compose_catering` has something to say, `no_advisory()` (empty dict) when
    it does not -- fail-open on every arm (AC5): `compose_catering` itself never
    raises, so there is nothing for this handler to catch.
    """
    params = payload_of(params)

    import asyncio

    cwd = field(params, "cwd") or None
    text = await asyncio.to_thread(compose_catering, params, cwd=cwd)
    _kick_untracked_reap(cwd)
    if not text:
        return no_advisory()
    return context_only("SubagentStart", text)
