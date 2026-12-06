"""
coordinator_core.ops.fleet.memo_draft — memo.draft native UDS op handler.

Purpose: Stage a NEW schema-valid outbox draft memo (status: draft) into the
CALLING repo's own .coordinator-local/memo-outbox/ tree — a local, non-cross-tree write.
Ported from the DoE cross-repo-memo CLI's `draft` verb per the 2026-07-17
DR-210 Option-A boundary move (agent-klabauter owns receiver-resolution + compose/
draft/list, not just send). UDS-only (no HTTP surface). Registered as
"memo.draft" via @register_op; classification and _OP_KEY_SCOPE entry are
wired in C7.

Spec backlink:
    docs/plans/2026-07-21-memo-tool-rebuild-full-ownership.md § C5 (AC5)
    DR-210: docs/decisions/DR-210-agent-klabauter-native-tooling-ownership-strangler.md
        § Amendment 2026-07-21 (receiver-resolution + compose/draft/list move)
    Parity source: DoE coordinator/bin/cross-repo-memo.py _cmd_draft /
        _compose_outbox_frontmatter (~line 1900-2090); footgun #4 source:
        cross-repo/inbox/2026-07-17-example-retrieval-repo-em-cross-repo-memo-cli-footguns.md

Negative-spec:
  - Does NOT write into a receiver's cross-repo/inbox/ tree — memo.send
    (mutating, cross-tree) owns that surface exclusively. memo.draft writes
    ONLY the CALLING repo's own .coordinator-local/memo-outbox/ (a local-tree write, not
    a cross-tree one — see C7's COMPUTE_ONLY classification rationale).
  - Does NOT grow a fleet-wide memo index — one file per draft topic, no
    aggregate manifest (DR-210 Open-Q §2 store-less-ness; mirrors AC8/
    strang-03 C6's test_no_memo_index pattern).
  - Does NOT validate --to against the receiver registry by default — the
    portable-draft default (classify_receiver absent or False) is UNCHANGED: a
    draft is still creatable when the receiver is unresolved on this machine,
    mirroring the DoE CLI's own "unresolved receivers still draft" fallthrough
    (a portable draft is valid on a machine where 'to' doesn't yet resolve).
    OPTIONAL receiver classification (classify_receiver: true) reuses the SAME
    resolution authority memo.send uses (_memo_resolver.resolve_receiver_inbox)
    to reject a publish-target or unknown `to` at draft time instead of
    deferring the error to send — see _classify_receiver_for_draft. This is a
    caller-opt-in hardening, not a change to the default: memo.list's own
    enumeration/near-match surface (C2/C4) is unaffected.
  - Does NOT overwrite an existing draft of the same topic — O_EXCL fail-loud
    (mirrors DoE _cmd_draft; memo.compose is the edit path for an existing draft).
  - Does NOT commit into the calling repo's tree — plain local file write,
    same non-committing posture as memo.send's receiver-side write.
  - Does NOT silently drop `scoped_to` (2026-07-21 break-class fix — memo.draft
    previously accepted `scoped_to_*` params and wrote a draft WITHOUT them,
    exit_code:0; same "frontmatter key vanishes silently with exit 0" defect
    class memo.send's C9/A11 fix closed). `scoped_to` is presence-triggered
    optional (mirrors memo.send._validate_scoped_to): absent entirely passes;
    present must be the COMPLETE triple (artifact + exactly one of
    version|sha + seam) or the draft call fails loud — see
    memo_draft._validate_scoped_to. When present and complete it renders as a
    REAL nested YAML mapping (memo_send._render_extra_field), never a
    double-quoted scalar.
"""

from __future__ import annotations

import datetime
import functools
import os
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import feature_refusal
from coordinator_core.ops.fleet._common import (
    build_act_result,
    build_dry_run_result,
    build_setup_error_result,
    main_worktree_root,
)
from coordinator_core.ops.fleet._outbox_enum import (  # noqa: F401 — re-exports
    legacy_outbox_dir,
    merged_outbox_drafts,
    outbox_dir,
)
from coordinator_core.ops.fleet._memo_summary import (
    SUMMARY_PLACEHOLDER,
    _SUMMARY_MAX_CHARS,
    validate_explicit_summary,
)
from coordinator_core.ops.fleet._memo_resolver import (
    AmbiguousReceiverError,
    PR_COMMENT_FALLBACK,
    RegistryReadError,
    never_inbox_mirror_refusal as _never_inbox_mirror_refusal,
    reroute_owner as _reroute_owner,
    resolve_receiver_inbox as _resolve_receiver_inbox,
    suggest_nearest_receiver as _suggest_nearest_receiver,
    unique_nearest_receiver as _unique_nearest_receiver,
)
from coordinator_core.ops.fleet._memo_compose import (
    resolve_and_assert_sender_id as _resolve_and_assert_sender_id,
    _SCOPED_TO_KNOWN_SUBKEYS,
    _TOPIC_SLUG_RE,
    _VALID_KINDS,
    _normalize_in_reply_to,
    _render_extra_field,
    _validate_space_param,
    _validate_supersedes_param,
    _yaml_quote,
)

_MODE = "draft"

MUTATES = [".coordinator-local/memo-outbox/*.md"]


# outbox_dir / legacy_outbox_dir / merged_outbox_drafts live in `_outbox_enum`
# (imported above) and are re-exported here unchanged.


def resolve_outbox_draft_path(caller_worktree: Path, topic: str) -> Path:
    new_path = outbox_dir(caller_worktree) / f"{topic}.md"
    if new_path.exists():
        return new_path
    legacy_path = legacy_outbox_dir(caller_worktree) / f"{topic}.md"
    if legacy_path.exists():
        return legacy_path
    return new_path


# Placeholder body written into a fresh draft — guides the human/agent toward
# memo.compose (fill in body) then memo.send (deliver). Mirrors DoE's
# _cmd_draft placeholder comment.
#
# The summary-cap sentence below (2026-07-26 draft-time-discoverability fix,
# cross-repo/inbox/2026-07-26-coordinator-content-repo-em-memo-send-summary-cap-
# discoverable-at-draft-time.md) surfaces `_SUMMARY_MAX_CHARS` in the body the
# author is actually editing. A trailing YAML comment on the `summary:` line
# itself (the memo's first-suggested shape) was tried and rejected: both
# `coordinator_core.frontmatter.primitives.read_fm_field` and DoE's
# `cross-repo-memo` CLI `_parse_outbox_file` are line-oriented, no-comment-
# aware parsers — a trailing `# ...` on the summary line reads back as part
# of the field's VALUE (verified: `read_fm_field` returns
# '""  # one line, <= 120 chars' for a `summary: ""  # one line, <= 120
# chars` line), corrupting every downstream reader (memo.compose's summary
# re-derivation, the CLI's outbox validator). The body placeholder has no
# such parsing contract, so the notice lives here instead.
_BODY_PLACEHOLDER = (
    "<!-- Compose your memo body here (memo.compose), then deliver it via "
    "memo.send. -->\n"
    f"<!-- summary: one line, <= {_SUMMARY_MAX_CHARS} chars — memo.draft "
    f"and memo.send REFUSE an explicitly-authored summary over the cap "
    f"(memo.compose advises). A summary derived from your body at "
    f"memo.compose time self-truncates instead. "
    f"-->\n"
    "<!-- Claims about the receiver's tree — their repo is co-located and "
    "readable, so READ IT rather than disclosing that you didn't.\n"
    "     ABSENCE claim ('X is not in your tree'): name the scope you "
    "actually searched.\n"
    "     POSITIVE claim whose truth-condition is on their disk ('this "
    "routes/seeds/lands into yours'): cite file:line plus the branch or\n"
    "     commit you read it at, or send it as a question instead. Watch "
    "the custody verbs — seed, project, land, publish, route — they take\n"
    "     YOUR data as subject while the fact they assert lives on THEIRS. "
    "Resolve their branch live (git -C <peer> rev-parse\n"
    "     --abbrev-ref HEAD); a plan's `branch:` frontmatter is where it was "
    "authored, not their current checkout.\n"
    "     (multi-channel-claim-discipline.md § Generalization, § The fourth "
    "quadrant). -->\n"
)


# ---------------------------------------------------------------------------
# scoped_to validation — mirrors memo_send._validate_scoped_to (2026-07-21 fix,
# routed via the memo.draft "silently drops scoped_to" break-class finding —
# same defect class as memo.send's C9/A11 unknown-frontmatter-key drop). The
# _SCOPED_TO_KNOWN_SUBKEYS frozenset is IMPORTED from memo_send (single source
# of truth for the sub-key shape); the error MESSAGES here are deliberately
# memo.draft-namespaced rather than reusing memo_send._validate_scoped_to
# directly — that function's error text is hardcoded "memo.send: ..." and
# would misattribute a draft-time failure to the send op. The validation
# LOGIC (presence-triggered completeness: scoped_to absent entirely passes;
# scoped_to present must be the COMPLETE triple — artifact + exactly one of
# version|sha + seam — or the draft fails loud) is a byte-for-byte mirror.
#
# Negative-spec: does NOT accept a partial triple as "good enough" (same
# rejection as memo.send) — a draft carrying an incomplete pin is exactly the
# shape this gate exists to reject, never coerced into "treat as absent" or
# "treat as complete".
# ---------------------------------------------------------------------------

def _validate_scoped_to(dry_run: bool, value: Any):
    if value is None:
        return None
    if not isinstance(value, dict):
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: scoped_to must be a mapping, got {type(value).__name__}",
        )
    unknown_subkeys = set(value.keys()) - _SCOPED_TO_KNOWN_SUBKEYS
    if unknown_subkeys:
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: scoped_to has unrecognized sub-key(s) {sorted(unknown_subkeys)} "
            f"— known sub-keys: {sorted(_SCOPED_TO_KNOWN_SUBKEYS)}",
        )
    for subkey in _SCOPED_TO_KNOWN_SUBKEYS:
        sub_val = value.get(subkey)
        if sub_val is not None and not isinstance(sub_val, str):
            return build_setup_error_result(
                _MODE, dry_run,
                f"memo.draft: scoped_to.{subkey} must be a string, got "
                f"{type(sub_val).__name__}",
            )
    artifact = value.get("artifact")
    if not artifact:
        return build_setup_error_result(
            _MODE, dry_run,
            "memo.draft: scoped_to.artifact is required (non-empty string) "
            "whenever scoped_to is present — a draft declaring scoped_to at all "
            "is a change-control memo and must carry the complete triple "
            "(artifact + exactly one of version|sha + seam), or omit scoped_to "
            "entirely for a directional ask",
        )
    seam = value.get("seam")
    if not seam:
        return build_setup_error_result(
            _MODE, dry_run,
            "memo.draft: scoped_to.seam is required (non-empty string) "
            "whenever scoped_to is present — see scoped_to.artifact error for "
            "the complete-triple rationale",
        )
    version = value.get("version")
    sha = value.get("sha")
    if bool(version) == bool(sha):
        reason = "neither version nor sha was supplied" if not version and not sha \
            else "both version and sha were supplied"
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: scoped_to requires exactly one of version|sha ({reason}) "
            f"— see scoped_to.artifact error for the complete-triple rationale",
        )
    return None


_DISCHARGES_KNOWN_SUBKEYS = frozenset({"closure_key", "evidence", "landed_at"})


def _validate_discharges(dry_run: bool, value: Any):
    """Return a setup-error envelope for a malformed `discharges` param, else None.

    Shape is gate_liveness.emit_discharge's: `closure_key` {kind, id} is
    required whenever the block is present; `evidence` and `landed_at` are
    optional and checked only when supplied (`landed_at` defaults to today at
    compose time).
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: discharges must be a mapping, got {type(value).__name__}",
        )
    unknown = set(value.keys()) - _DISCHARGES_KNOWN_SUBKEYS
    if unknown:
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: discharges has unrecognized sub-key(s) {sorted(unknown)} "
            f"— known sub-keys: {sorted(_DISCHARGES_KNOWN_SUBKEYS)}",
        )
    from coordinator_core.ops.gate_liveness.emit_discharge import (
        validate_closure_key,
        validate_discharge_evidence,
        validate_landed_at,
    )

    errors = [validate_closure_key(value.get("closure_key"))]
    if value.get("evidence") is not None:
        errors.append(validate_discharge_evidence(value["evidence"]))
    if value.get("landed_at") is not None:
        errors.append(validate_landed_at(value["landed_at"]))
    message = next((e for e in errors if e is not None), None)
    if message is not None:
        return build_setup_error_result(_MODE, dry_run, f"memo.draft: discharges: {message}")
    return None


_KNOWN_REPO_PREFIXES = (
    "project-rag", "agent-klabauter", "coordinator-content-repo", "coordinator-claude",
    "agent-klabauter",
)

@functools.lru_cache(maxsize=1)
def _display_name_re() -> "re.Pattern[str]":
    """Display-name pattern over the literal prefixes plus registry names; the
    registry is read at first use, not at import."""
    from coordinator_core._fleet_names import sibling_repo_names

    prefixes = sibling_repo_names(_KNOWN_REPO_PREFIXES)
    return re.compile(
        r"\b(?:%s)-[0-9a-f]{1,3}\b" % "|".join(re.escape(p) for p in prefixes),
        re.IGNORECASE,
    )

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

_CLAIM_REF_RE = re.compile(r"\bclaim\b|\bsession[\s-]?id\b", re.IGNORECASE)

_DISPLAY_NAME_PROXIMITY_CHARS = 80


def detect_unqualified_display_names(text: Optional[str]) -> list:
    """Distinct session-style display names (`<repo>-<nn>`) in `text` with no
    UUID or claim-reference within `_DISPLAY_NAME_PROXIMITY_CHARS` chars —
    in first-seen order. Empty list on no text or no unqualified mention.

    A display name is reused across sessions, so naming an owner by it alone
    leaves a later reader unable to find who was actually meant (2026-09-25
    coordinator-content-repo report, item 3). A UUID or claim-reference nearby
    disambiguates it, so only the unqualified case is returned.
    """
    if not text:
        return []
    seen: list = []
    seen_set: set = set()
    for match in _display_name_re().finditer(text):
        start = max(0, match.start() - _DISPLAY_NAME_PROXIMITY_CHARS)
        end = min(len(text), match.end() + _DISPLAY_NAME_PROXIMITY_CHARS)
        window = text[start:end]
        if _UUID_RE.search(window) or _CLAIM_REF_RE.search(window):
            continue
        candidate = match.group(0)
        if candidate not in seen_set:
            seen_set.add(candidate)
            seen.append(candidate)
    return seen


def owner_name_advisory(op: str, names: list) -> Optional[str]:
    if not names:
        return None
    return (
        "%s: owner named by session display name only (%s). Add the session "
        "id or claim ref beside it." % (op, ", ".join(names))
    )


REJECTION_CLASS_UNKNOWN_RECEIVER = "unknown_receiver"
REJECTION_CLASS_REGISTRY_ERROR = "registry_error"
REJECTION_CLASS_AMBIGUOUS_RECEIVER = "ambiguous_receiver"
REJECTION_CLASS_PUBLISH_TARGET = "publish_target_rejected"
REJECTION_CLASS_SELF_ADDRESSED = "self_addressed"


def _classify_receiver_for_draft(to: str, dry_run: bool):
    """Validate `to` against the shared receiver-resolution authority.

    Returns one of three shapes:
      - `str` -- the owner, when `to` addresses a publish mirror or a manifest
        redirect alias (`_memo_resolver.reroute_owner`): a mirror is not a
        receiver, so the draft is addressed to its owner, the same
        substitution the did-you-mean auto-accept below makes.
      - `None` when `to` resolves cleanly as typed (proceed to draft as
        normal — this covers both a directly-registered sibling repo and a
        central-receiver id, since resolve_receiver_inbox already unifies
        both branches).
      - `str` — 2026-07-24 papercut fix (sibling-EM report): when `to` does
        NOT resolve as typed but `_memo_resolver.unique_nearest_receiver`
        finds EXACTLY ONE registered candidate within similarity cutoff (e.g.
        'agent-klabauter-em' -> 'agent-klabauter-em'), that candidate is auto-accepted
        rather than rejected — the caller MUST substitute this string for the
        original `to` before proceeding (see `_memo_draft`'s call site). A
        one-line "resolved 'X' -> 'Y'" note belongs on stderr at the CLI
        layer, not inside this op's frozen wire envelope. Two or more
        candidates within cutoff is a genuine ambiguity, not an auto-accept —
        falls through to the UNKNOWN RECEIVER envelope below unchanged.
      - `dict` — a build_setup_error_result envelope, with a distinct,
        greppable reason string per failure class (logged daemon-side per
        build_setup_error_result's contract — the frozen wire envelope carries no
        reason field; see test_memo_send.py's caplog-based assertion pattern for
        the established convention this mirrors), AND a distinct `rejection_class`
        wire field (2026-07-21 addition — see module-level REJECTION_CLASS_*
        constants) so a caller can branch on the failure class WITHOUT parsing
        log text:

      - UNKNOWN RECEIVER (rejection_class="unknown_receiver"): `to` does not
        resolve to any registered receiver on this machine (nor auto-accept
        to a unique did-you-mean candidate — see the `str` case above) —
        mirrors DoE's unknown-receiver rejection
        (DoE: exit 2), including the same "did you mean?" nearest-match
        suggestion resolve_receiver_inbox's sibling suggest_nearest_receiver
        already produces for memo.send/memo.list.
      - REGISTRY ERROR (rejection_class="registry_error"): the machine-local
        registry file(s) exist but could not be read/parsed — mirrors DoE's
        registry-error rejection (DoE: exit 3).
      - AMBIGUOUS RECEIVER (rejection_class="ambiguous_receiver"): `to`
        resolves to more than one candidate in the machine-local registry —
        _resolve_receiver_inbox raised AmbiguousReceiverError. This IS a
        receiver-classification rejection (the caller cannot proceed to draft
        without disambiguating `to`), so it carries rejection_class exactly
        like the other three — leaving it bare would falsify the "present
        iff classification rejection" invariant below (a real defect caught
        in PM review of the initial 3-value cut).

"""
    normalized = to.strip().lower()

    owner = _reroute_owner(to)
    if owner:
        return owner

    try:
        inbox_dir, receiver_repo_path, all_repos = _resolve_receiver_inbox(to)
    except RegistryReadError as exc:
        result = build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: machine-local registry could not be read: {exc.reason} "
            f"(no folder-scan fallback — fix the registry file or re-run "
            f"machine-local setup).",
        )
        result["rejection_class"] = REJECTION_CLASS_REGISTRY_ERROR
        return result
    except AmbiguousReceiverError as exc:
        result = build_setup_error_result(_MODE, dry_run, f"memo.draft: {exc}")
        result["rejection_class"] = REJECTION_CLASS_AMBIGUOUS_RECEIVER
        return result

    mirror_refusal = _never_inbox_mirror_refusal(to, receiver_repo_path)
    if mirror_refusal is not None:
        result = build_setup_error_result(_MODE, dry_run, f"memo.draft: {mirror_refusal}")
        result["rejection_class"] = REJECTION_CLASS_PUBLISH_TARGET
        return result

    if inbox_dir is not None:
        return None

    unique_match = _unique_nearest_receiver(to, all_repos)
    if unique_match is not None:
        return unique_match

    suggestion = _suggest_nearest_receiver(to, all_repos)
    suggestion_clause = f" Did you mean {suggestion!r}?" if suggestion else ""
    result = build_setup_error_result(
        _MODE, dry_run,
        f"memo.draft: UNKNOWN RECEIVER — {to!r} does not resolve to any "
        f"registered receiver on this machine.{suggestion_clause} Register "
        f"the receiver repo first (machine-local set repos.<name> "
        f"<abs-path-to-repo>), or check for a typo in `to`. {PR_COMMENT_FALLBACK}",
    )
    result["rejection_class"] = REJECTION_CLASS_UNKNOWN_RECEIVER
    return result


def _validate_draft_params(params: dict):
    dry_run = params.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return build_setup_error_result(
            _MODE, dry_run,
            "memo.draft: dry_run must be bool, got " + repr(type(dry_run).__name__),
        )

    topic = params.get("topic")
    if not topic or not isinstance(topic, str):
        return build_setup_error_result(
            _MODE, dry_run, "memo.draft: topic is required (non-empty string)",
        )
    if not _TOPIC_SLUG_RE.fullmatch(topic):
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: topic {topic!r} is invalid — must match [a-z0-9][a-z0-9-]* "
            f"(lowercase alphanum and hyphens only, starting with alphanum). "
            f"Path chars (/, .., absolute paths) are not permitted.",
        )

    to = params.get("to")
    if not to or not isinstance(to, str):
        return build_setup_error_result(
            _MODE, dry_run, "memo.draft: to (receiver EM identity) is required (non-empty string)",
        )

    title = params.get("title")
    if not title or not isinstance(title, str):
        return build_setup_error_result(
            _MODE, dry_run, "memo.draft: title is required (non-empty string)",
        )

    summary: Optional[str] = params.get("summary") or None
    summary_cap_error = validate_explicit_summary("draft", summary)
    if summary_cap_error is not None:
        return build_setup_error_result(_MODE, dry_run, summary_cap_error)

    # `kind` is REQUIRED here, matching memo.send's own gate on the same
    # field. Drafting without it mints an artifact this op's own send verb
    # will refuse — nine such drafts had to be backfilled by hand
    # (state/bug-backlog/2026-08-25-the-memo-outbox-does-not-clean-itself-up-
    # after-a-send.yaml). Defaulting to `ask` is the wrong half to give: the
    # reader-side `ask` default exists for RECEIVED memos that predate the
    # field, and ask/proposal are premise-bearing, so a silently-mislabelled
    # fyi buys a real sender-side premise check it never needed.
    kind: Optional[str] = params.get("kind") or None
    if kind is None:
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: kind is required (one of: {', '.join(_VALID_KINDS)}). "
            f"memo.send refuses a draft without it, so a kindless draft can "
            f"never be delivered.",
        )
    if kind not in _VALID_KINDS:
        return build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: kind {kind!r} is not a valid enum value "
            f"(must be one of: {', '.join(_VALID_KINDS)}). "
            f"Answering an inbound memo: use in_reply_to, not a new kind.",
        )

    scoped_to = params.get("scoped_to")
    scoped_to_error = _validate_scoped_to(dry_run, scoped_to)
    if scoped_to_error is not None:
        return scoped_to_error

    discharges = params.get("discharges")
    discharges_error = _validate_discharges(dry_run, discharges)
    if discharges_error is not None:
        return discharges_error

    classify_receiver = params.get("classify_receiver", False)
    if not isinstance(classify_receiver, bool):
        return build_setup_error_result(
            _MODE, dry_run,
            "memo.draft: classify_receiver must be bool when present, got "
            + repr(type(classify_receiver).__name__),
        )

    in_reply_to_raw = params.get("in_reply_to")
    in_reply_to: Optional[str] = None
    if in_reply_to_raw is not None:
        if not isinstance(in_reply_to_raw, str) or not in_reply_to_raw.strip():
            return build_setup_error_result(
                _MODE, dry_run,
                "memo.draft: in_reply_to must be a non-empty string when supplied",
            )
        in_reply_to = _normalize_in_reply_to(in_reply_to_raw)

    # space / supersedes (2026-07-28) — the two sender-declared fields the
    # inbox-blitz proposal asked for, offered here so a drafting EM is prompted
    # for them at authoring time rather than having to hand-add them after
    # memo.send. Both are deliberately un-vocabulary-checked: `space` is a
    # grouping hint the receiver may override, and a supersession reference is
    # a memo basename this op cannot resolve (the sender's draft may name a
    # memo in the RECEIVER's tree). Shape checks only — validation shared with
    # memo.send (Review: code-reviewer Finding 2, slice 1) via
    # memo_send._validate_space_param / _validate_supersedes_param.
    supersedes, supersedes_error = _validate_supersedes_param(
        _MODE, params.get("supersedes"), dry_run,
    )
    if supersedes_error is not None:
        return supersedes_error

    space, space_error = _validate_space_param(_MODE, params.get("space"), dry_run)
    if space_error is not None:
        return space_error

    display_name_advisory = owner_name_advisory("memo.draft", 
        detect_unqualified_display_names(f"{title}\n{summary or ''}")
    )

    return (
        dry_run, topic, to, title, summary, kind, scoped_to, classify_receiver,
        in_reply_to, space, supersedes, display_name_advisory, discharges,
    )


def compose_draft_frontmatter(
    *,
    from_id: str,
    to: str,
    title: str,
    today: str,
    summary: Optional[str],
    kind: Optional[str],
    scoped_to: Optional[dict] = None,
    in_reply_to: Optional[str] = None,
    space: Optional[str] = None,
    supersedes: Optional[str | list[str]] = None,
    discharges: Optional[dict] = None,
) -> str:
    """Compose the YAML frontmatter block for a NEW outbox draft.

    status is always "draft" (never "open" — this is a local, undelivered
    staging file; memo.send is what promotes it to a delivered "open" memo).
    summary's KEY is always present. When `summary` is None (no usable
    summary resolves — nothing supplied, or the caller deliberately withheld
    an over-cap one to keep it out of this field), the VALUE written is
    `_memo_summary.SUMMARY_PLACEHOLDER` — the self-measuring ruler, not `""`
    (2026-08-07 AC3; previously an empty string) — so a fresh draft's
    `summary:` line prompts the author with the cap inline rather than
    looking like a filled-in blank. `memo.compose`/`memo.send` treat the
    placeholder as absent and fall through to body-derivation (C3), so it
    can never reach a delivered memo.

    scoped_to (2026-07-21 fix — memo.draft was silently dropping this block;
    same defect class memo.send's C9/A11 fix closed for unknown params):
    when present, rendered via memo_send._render_extra_field as a REAL nested
    YAML mapping — never coerced through _yaml_quote into a single
    double-quoted scalar string — so it round-trips as a mapping on re-parse.
    Rendered strictly AFTER kind: (mirrors _compose_memo's field ordering).

    supersedes / space (2026-07-28 inbox-blitz addition): rendered strictly
    AFTER in_reply_to: and BEFORE scoped_to:, mirroring _compose_memo's own
    ordering so a draft's frontmatter and the memo memo.send eventually
    delivers agree field-for-field. `supersedes` accepts the bare-string or
    list form and renders each the same way _compose_memo does.

    in_reply_to (2026-07-25 write-side addition): when present, rendered as a
    plain top-level scalar line, strictly AFTER kind: and BEFORE scoped_to:
    (mirrors memo_send._compose_memo's field ordering). Value is expected
    pre-normalized to a bare basename by the caller (memo_draft._memo_draft,
    via memo_send._normalize_in_reply_to) — this composer only renders what
    it is given, same discipline as scoped_to above.

    summary is capped at _SUMMARY_MAX_CHARS the same way memo.compose /
    memo.send / --self-receipt cap it, so all four summary-writing paths
    agree on the same shared cap (defense-in-depth — a draft's summary is
    re-derived and re-capped from scratch at memo.compose/memo.send time
    regardless, so this alone was never a path to an over-cap delivered memo).
    As of 2026-07-26, `_memo_draft`'s own `_validate_draft_params` already
    fails loud on an explicitly-authored over-cap summary before this
    function is ever called from that path, so the truncation below is
    unreachable via memo.draft — it is retained purely as the same
    defense-in-depth belt-and-braces every other summary-writing path
    already carries (and memo.compose's resolved_summary, already validated
    <= cap by the time it reaches here, never exercises it either).

    Mirrors DoE cross-repo-memo._compose_outbox_frontmatter. topic lives in
    the filename, NOT in frontmatter (same convention as _compose_memo).
    """
    resolved_summary = summary if summary is not None else SUMMARY_PLACEHOLDER
    if len(resolved_summary) > _SUMMARY_MAX_CHARS:
        resolved_summary = resolved_summary[: _SUMMARY_MAX_CHARS - 1] + "…"

    lines = [
        "---",
        f"title: {_yaml_quote(title)}",
        f"from: {_yaml_quote(from_id)}",
        f"to: {_yaml_quote(to)}",
        f"created: {today}",
        "status: draft",
        "delivery_mode: receiver-repo",
        f"summary: {_yaml_quote(resolved_summary)}",
    ]
    if kind is not None:
        lines.append(f"kind: {_yaml_quote(kind)}")
    if in_reply_to:
        lines.append(f"in_reply_to: {_yaml_quote(in_reply_to)}")
    if supersedes:
        if isinstance(supersedes, list):
            lines.append(_render_extra_field("supersedes", supersedes))
        else:
            lines.append(f"supersedes: {_yaml_quote(supersedes)}")
    if space:
        lines.append(f"space: {_yaml_quote(space)}")
    if scoped_to:
        lines.append(_render_extra_field("scoped_to", scoped_to))
    if discharges:
        lines.append(_render_extra_field("discharges", discharges))
    lines.append("---")
    return "\n".join(lines) + "\n"


def _write_draft_file(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


@register_op("memo.draft")
def _memo_draft(params: dict, repo_root=None) -> dict:
    """JSON-RPC 'memo.draft' UDS op handler.

    Stage a NEW schema-valid draft memo into the CALLING repo's own
    .coordinator-local/memo-outbox/<topic>.md. Local-tree write (not cross-tree) — the
    calling repo is both the writer and the target, unlike memo.send.

    repo_root arg: git common dir from _OP_KEY_SCOPE = "common_dir" (wired
    in C7). Used to derive the caller's worktree via main_worktree_root(common_dir)
    — this IS the write target for memo.draft (unlike memo.send, where
    repo_root is ancillary and the receiver path is always registry-derived).

    dry_run:true  → validate params; compute target path; report collision
                    state; return candidate preview envelope WITHOUT any write.
    dry_run:false → validate + O_EXCL write of a fresh draft file.

    Params (all wire-supplied via JSON-RPC params dict):
        dry_run (bool, required): preview (true) vs. act (false).
        topic   (str, required):  topic slug — [a-z0-9][a-z0-9-]* only.
        to      (str, required):  receiver EM identity (e.g. "example-retrieval-repo-em").
                                   NOT validated against the receiver registry by
                                   default — a draft may name an unresolved
                                   receiver; memo.send enforces resolution. See
                                   classify_receiver below for the OPTIONAL
                                   draft-time validation opt-in.
        title   (str, required):  memo title.
        from_id (str, optional):  sender identity; defaults to the CALLING repo's
                                   own resolved receiver identity (see
                                   `_memo_compose.resolve_and_assert_sender_id`) —
                                   never a fixed literal (DoE e267d18336).
        summary (str, optional):  tl;dr ≤240 chars; left empty-string when absent
                                   (filled in / re-derived by memo.compose once
                                   a body exists — footgun #4).
        kind    (str, REQUIRED):  one of `memo_kinds.VALID_KINDS` -- read the
                                  constant, never a list copied here. Gated here
                                  as well as at send, so `draft` cannot mint
                                  an artifact `send` will refuse.
        scoped_to (dict, optional): {artifact, exactly one of version|sha, seam} —
                                    nested mapping, round-trips as YAML (mirrors
                                    memo.send). Presence-triggered completeness:
                                    omit entirely for a directional ask; supply
                                    the COMPLETE triple for a change-control
                                    memo — a partial triple fails loud (2026-07-21
                                    fix — memo.draft previously silently dropped
                                    this field, exit_code:0, same defect class
                                    as memo.send's C9/A11 finding).
        discharges (dict, optional): {closure_key: {kind, id}, evidence?,
                                    landed_at?} — rendered as a nested
                                    mapping; memo.send carries it into the
                                    delivered memo frontmatter. `landed_at`
                                    defaults to today. A malformed block
                                    fails loud.
        classify_receiver (bool, optional): default False (the portable-draft
                                    default — UNCHANGED, see negative-spec).
                                    When true, `to` is classified using the
                                    SAME resolution authority memo.send uses
                                    (_memo_resolver.resolve_receiver_inbox) —
                                    see _classify_receiver_for_draft. A
                                    publish-target or unknown `to` fails the
                                    draft loud instead of deferring the error
                                    to send.
        in_reply_to (str, optional): basename (or path, normalized to
                                    basename) of the inbound memo this draft
                                    will reply to when sent. Normalized here
                                    (memo_send._normalize_in_reply_to) but NOT
                                    existence-checked at draft time — that
                                    gate is send-time only
                                    (memo_send._validate_in_reply_to_exists),
                                    since a draft may be staged before the
                                    sender's own inbox/archive state settles.
        space   (str, optional):     sender-declared thread/problem-space hint,
                                    offered at draft time so the sender names
                                    the thread they already know they are in.
                                    Non-authoritative — the receiver may
                                    override it — so it is shape-checked only,
                                    never matched against a vocabulary.
        supersedes (str | list[str], optional): prior memo reference(s) this
                                    draft retires. List entries that are not
                                    non-empty strings fail loud rather than
                                    being pruned. NOT existence-checked here
                                    for the same reason in_reply_to isn't at
                                    draft time — and additionally because a
                                    superseded memo commonly lives in the
                                    RECEIVER's tree, which this op cannot read.

    Returns:
        An explicit `summary` over `_SUMMARY_MAX_CHARS` returns an
        exit_code:1 setup-error envelope (message from
        `_memo_summary.validate_explicit_summary("draft", ...)`) in both
        dry_run and act modes; nothing is written.

        Both the dry_run preview candidate and the act-path acted item carry
        an additive `display_name_advisory` field (str | None) — None when neither `title` nor `summary` names a
        session-style display name (`<repo>-<nn>`) without a nearby session
        id (UUID) or claim reference, else the advisory message. This NEVER
        blocks the draft either — see `detect_unqualified_display_names` /
        `owner_name_advisory` above.

        On a classify_receiver:true rejection, the exit_code:1 setup-error
        envelope carries an ADDITIONAL `rejection_class` wire field (str,
        2026-07-21 addition — coordinator content repo-central-em consult: their CLI
        previously mapped these to distinct process exit codes and could not
        reconstruct the split once collapsed to a single exit_code:1). One of:
            "unknown_receiver"        — `to` does not resolve to any
                registered receiver (DoE's prior exit 2).
            "registry_error"          — the machine-local registry could not
                be read/parsed (DoE's prior exit 3).
            "ambiguous_receiver"      — `to` resolves to more than one
                candidate in the machine-local registry
                (AmbiguousReceiverError).
        See module-level REJECTION_CLASS_* constants — this is a stable,
        greppable, append-only cross-repo contract; do not rename an existing
        value or reuse one across two different causes.

        Invariant: `rejection_class` is present iff the exit_code:1 envelope
        came from _classify_receiver_for_draft (a receiver-classification
        rejection). It is additive and non-breaking — every existing envelope
        field (exit_code, mode, dry_run, candidates, acted, skipped, failed)
        keeps its current name/type/value; a consumer that ignores the new
        key sees no change. It is NEVER present on an ordinary
        param-validation setup error (missing/bad-typed field, invalid kind,
        malformed scoped_to, non-bool classify_receiver, missing repo_root,
        etc.) — those setup errors are NOT receiver-classification rejections
        and must not carry this field.

    Negative-spec (see module docstring for the full set):
        - Does NOT write into a receiver's inbox — local outbox only.
        - Does NOT validate `to` by default (classify_receiver absent/False) —
          the portable-draft default is unchanged; memo.list/C2/C4 own
          receiver enumeration/near-match independently of this opt-in.
        - Does NOT overwrite an existing draft (O_EXCL fail-loud).
        - Does NOT silently drop scoped_to (2026-07-21 fix) — it either
          arrives in the draft file as a complete nested mapping, or the
          whole draft call fails loud via _validate_scoped_to.
        - Does NOT add `rejection_class` to non-classification setup errors
          (2026-07-21 addition) — the field's presence is itself meaningful:
          present iff this was a receiver-classification rejection from
          _classify_receiver_for_draft. A param-validation failure (e.g.
          `classify_receiver must be bool`) never carries it.
    """
    validated = _validate_draft_params(params)
    if isinstance(validated, dict):
        return validated

    (dry_run, topic, to, title, summary, kind, scoped_to, classify_receiver,
     in_reply_to, space, supersedes, display_name_advisory, discharges) = validated
    if discharges and discharges.get("landed_at") is None:
        discharges = {**discharges, "landed_at": datetime.date.today().isoformat()}

    refusal = feature_refusal("cross_repo_memos")
    if refusal:
        return build_setup_error_result(_MODE, dry_run, refusal)

    if classify_receiver:
        classification = _classify_receiver_for_draft(to, dry_run)
        if isinstance(classification, dict):
            return classification
        if isinstance(classification, str):
            # Unique did-you-mean auto-accept (2026-07-24 papercut fix) —
            # substitute the resolved id so the draft's `to:` frontmatter and
            # the acted-envelope `to` field both carry the RESOLVED receiver,
            # never the caller's unresolved literal. The CLI diffs the acted
            # envelope's `to` against the raw `--to` it sent to print the
            # "resolved 'X' -> 'Y'" stderr note — see _cmd_draft.
            to = classification

    if repo_root is None:
        return build_setup_error_result(
            _MODE, dry_run,
            "memo.draft: no repo_root supplied — memo.draft writes into the CALLING "
            "repo's own .coordinator-local/memo-outbox/ and requires a resolved worktree "
            "(common_dir-keyed op).",
        )
    caller_worktree = main_worktree_root(Path(repo_root))

    today = datetime.date.today().isoformat()

    target_path = resolve_outbox_draft_path(caller_worktree, topic)

    collision_exists = target_path.exists()

    if dry_run:
        return build_dry_run_result(_MODE, [{
            "id": str(target_path),
            "topic": topic,
            "to": to,
            "target_path": str(target_path),
            "collision": collision_exists,
            "note": (
                "collision: an outbox draft with this topic already exists — "
                "use memo.compose to edit it."
                if collision_exists else None
            ),
            "display_name_advisory": display_name_advisory,
        }])

    try:
        from_id: str = _resolve_and_assert_sender_id(
            params.get("from_id"), root=str(caller_worktree)
        )
    except ValueError as exc:
        return build_setup_error_result(_MODE, dry_run, f"memo.draft: {exc}")

    # A memo to yourself lands in your own inbox and is never acted on; the
    # sender owns the fix, so it goes in this session or a backlog row.
    if to.strip().lower() == from_id.strip().lower():
        result = build_setup_error_result(
            _MODE, dry_run,
            f"memo.draft: SELF-ADDRESSED -- {to!r} is the sending EM. Fix it now, or queue a backlog row.",
        )
        result["rejection_class"] = REJECTION_CLASS_SELF_ADDRESSED
        return result

    if collision_exists:
        return build_act_result(_MODE, [], [], [{
            "id": str(target_path),
            "reason": (
                f"collision: outbox draft {topic!r} already exists at {target_path} "
                f"— refuse (no clobber). Use memo.compose to edit it, or remove "
                f"the file to start over."
            ),
        }])

    content = compose_draft_frontmatter(
        from_id=from_id, to=to, title=title, today=today,
        summary=summary, kind=kind,
        scoped_to=scoped_to, in_reply_to=in_reply_to, space=space,
        supersedes=supersedes, discharges=discharges,
    ) + "\n" + _BODY_PLACEHOLDER

    try:
        _write_draft_file(target_path, content)
    except FileExistsError:
        return build_act_result(_MODE, [], [], [{
            "id": str(target_path),
            "reason": (
                f"collision (race): outbox draft {topic!r} appeared between "
                f"collision-check and O_EXCL write — refuse (no clobber)."
            ),
        }])
    except OSError as exc:
        return build_act_result(_MODE, [], [], [{
            "id": str(target_path),
            "reason": f"write-failed: {exc}",
        }])

    result = build_act_result(
        _MODE,
        [{
            "id": str(target_path), "written": True, "topic": topic, "to": to,
            "display_name_advisory": display_name_advisory,
        }],
        [],
        [],
    )
    result["_scope_touch_paths"] = [str(target_path)]
    return result
