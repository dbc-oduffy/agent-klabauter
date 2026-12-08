"""
coordinator_core.review_assemble.exec_auth_stamp — mutating assembler for the
`/review` skill's execution-authorization stamp.

Purpose: `/review`'s "Cross-reference exit" gate (coordinator-content-repo
`coordinator/skills/review/SKILL.md` L197-200) narrates a three-step ORDINAL
sequence in prose -- land every plan-body edit the approval entails FIRST,
THEN compute the plan-body hash, THEN write the four
`execution_authorized_{by,at,sha,note}` frontmatter fields -- as an inline
step for the EM to carry out by hand. That is a SKILL-NARRATES-PROCEDURE
shape (DR-090): the step is pure sequencing ("then... then..."), not EM
judgment. This module collapses it to ONE named op --
`stamp_execution_authorization(plan_path, by, note, repo_root=None)` -- that
computes the plan-body hash and writes all four fields atomically. The
caller (the skill / the EM) supplies only `by` and `note` *after* every
plan-body edit the approval entails has already landed on disk; the hash
computation and the frontmatter write are both owned by this op, not
narrated by the skill prose.

`append_note` (CLI: `--append-note`, mutually exclusive with `--note`'s
default replace behaviour) supports the `/execute-plan` stale-bookkeeping
re-stamp path, which explicitly instructs the EM to APPEND the re-stamp
reason to `execution_authorized_note` rather than overwrite the PM's
verbatim utterance. Under `--append-note`, `note` is appended text, not the
new whole value: it lands after whatever is already in the field, separated
by a literal two-character `\n` marker -- NOT a real line break. A genuine
embedded newline would break every single-line-per-field frontmatter
primitive in this tree (`replace_fm_field`/`insert_fm_field` match one
physical line; see `serialize_yaml_scalar`'s own "does not handle
multi-line values" negative-spec) and reintroduce exactly the class of
silent corruption this module exists to prevent -- so the literal `\n`
marker is the append separator, not an actual newline byte. Appending onto
an absent or empty note behaves like a plain set (no leading separator).
Re-running an identical `--append-note` call is a no-op: the convergence
check for the note field asks whether the existing note already ENDS WITH
the given text, not whether it equals it, so a repeat append cannot grow
the field without bound.

Canonical hashing recipe (byte-identical to
`coordinator-content-repo coordinator/docs/wiki/planning/plan-execute-session-split.md` § Pinned conventions and to
`coordinator_core.pickup_brief.compute_execution_stamp_match`'s own
recipe): the plan BODY is everything below the second `---` frontmatter
delimiter line, hashed via the literal `git hash-object --stdin` blob-hash
algorithm -- byte-identical to what a reader re-deriving the hash with the
documented `awk ... | git hash-object --stdin` one-liner gets. Frontmatter
fields (including this op's own writes) never enter the hash -- only a
material change to the plan BODY invalidates a previously-computed stamp.

Shares an "exec-auth-stamp" contract family with
`coordinator_core.pickup_assemble.stamp_check` (the READ-side verb,
`coordinator_core/pickup_assemble/stamp_check.py`, built concurrently in a
sibling chunk of the same baton) -- both compute the same canonical
plan-body hash. This module and `pickup_brief.compute_execution_stamp_match`
both route through the ONE shared
`coordinator_core.frontmatter.primitives.canonical_body_sha` recipe (Review:
code-reviewer -- Finding 3, extracted from two independently
hand-maintained copies given the hash is authorization-staleness-detection
load-bearing; a one-sided drift between them would silently break that
detection) -- this module no longer hand-rolls its own hashing.

Rung side-effect (docs/plans/2026-08-20-the-rungs-get-writers.md, C3/C5):
both CLI verbs (`stamp` and `authorize-invocation`) fire `stamp-approved`
(`coordinator_core.ops.plan_status_transition`) as a SEPARATE lock and
commit once this module's own four-field write has returned `EXIT_OK` --
see `_fire_stamp_approved`. The `stamp` verb ALSO fires `stamp-reviewed`
first, `stamp` ONLY -- see `_fire_stamp_reviewed` for why
`authorize-invocation` must never fire it (a never-reviewed plan reaching
`/execute-plan` would otherwise get stamped `reviewed`, a status lie). This
is a CLI-verb-layer hook, not a mint-level one:
`stamp_execution_authorization`/`stamp_invocation_authorization` themselves
never flip plan status when called directly, in-process, by a caller other
than `main()`/`_main_authorize_invocation`.

Third verb, `mark-reviewed` (coordinator-content-repo memo 2026-08-27-coordinator-content-repo-em-stamp-
reviewed-bound-to-approval-ceremony): the EARLIER, dedicated producer of the
`reviewed` rung, reachable at review-integration completion rather than at PM
execution-approval, writing no authorization field at all -- see
`_main_mark_reviewed`. By the time `stamp` runs on a plan that went through it,
`stamp`'s own `stamp-reviewed` fire is an at-or-past rc-0 no-op.

Fourth verb, `restamp` (docs/plans/2026-09-23-exec-authorized-restamp-shape.md):
records a non-PM witness of the CURRENT body without disturbing the PM's own
`execution_authorized_{by,at,note}` words -- see
`restamp_execution_authorization`. It fires no rung, does not authenticate
`--by`, and never touches `execution_authorized_{by,at,note}`. `stamp
--append-note`/`stamp --note <identical text>` over a body that has moved
since it was stamped is refused (`fresh_authorization=False`, the default);
the refusal message names `restamp` as the EM-correction route and `stamp
--note "<new words>"`/`authorize-invocation` as the fresh-PM-act route. Any
landed write through `stamp_execution_authorization` (a genuinely new note,
`authorize-invocation`, or a first-time stamp) clears a stale restamp
quartet, since a landed write is itself a fresh witness of the current body.

Negative-spec:
  - Does NOT enforce the write-bar (has the PM actually named execution?).
    That judgment call stays the calling skill's, per
    `coordinator-content-repo coordinator/docs/wiki/planning/plan-execute-session-split.md` § Write-bar -- this op is a
    pure mutation once the skill has already decided to write.
  - The mints do NOT git-commit: frontmatter mutation only, via `locked_rmw`.
    The `authorize-invocation` CLI verb alone commits its own write
    (`_commit_own_write`, scoped to the plan path); `stamp` does not.
  - Does NOT touch any file other than the single target plan.
  - Does NOT re-derive a body-hash algorithm independently of the shared
    `coordinator_core.frontmatter.primitives.canonical_body_sha` recipe --
    both this module and `pickup_assemble` route through that one
    extracted function, never a local copy.
  - Does NOT emit a `coordinator_core.contract.decision_object` envelope --
    this op is a pure RMW mutation with no `judgment_points`/`directives`
    of its own (it IS the mutating primitive a directive would name, not a
    judgment-point producer). The canonical-constructor import path was
    verified importable as a dispatch-time sanity check (per this chunk's
    spec note) but is not consumed by this module's body.

Spec backlink: coordinator-content-repo:pln-computed-skills-b8-review-ci-c-ffa5ad, chunk C6
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from coordinator_core.argv_fidelity import ArgvFidelityError, refuse_newline_argv
from coordinator_core.frontmatter.primitives import (
    BlockScalar,
    append_fm_block_scalar_line,
    canonical_body_sha,
    insert_fm_field,
    read_fm_block_scalar,
    read_fm_field,
    read_fm_field_unquoted,
    rebuild,
    remove_fm_field,
    replace_fm_field,
    split_frontmatter,
    stamp_approved_body_sha,
)
from coordinator_core.ops.signoff_provenance import read_sizing_accepted
from coordinator_core.ops.sizing_acceptance import (
    ENGINE_SIZE_RULE,
    SOURCE_APM,
    SOURCE_PM,
    acceptance_source,
    acceptance_words,
    lacks_human_acceptance,
    sizing_acceptance_skipped,
)
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.pickup_assemble import resolve_repo_root

#: The four-field execution-authorization stamp, byte-identical to the
#: pinned convention (plan-execute-session-split.md § Pinned conventions).
EXEC_FIELDS: tuple[str, ...] = (
    "execution_authorized_by",
    "execution_authorized_at",
    "execution_authorized_sha",
    "execution_authorized_note",
)

#: The four-field restamp record (docs/plans/2026-09-23-exec-authorized-
#: restamp-shape.md § Design). Optional, and written or removed together --
#: never partially -- by `restamp_execution_authorization` and by the
#: fresh-witness clearing this module's own `stamp_execution_authorization`
#: does whenever a write actually lands (see its `fresh_authorization`
#: keyword and the clearing loop at the end of its `_mutate`).
RESTAMP_FIELDS: tuple[str, ...] = (
    "execution_restamped_by",
    "execution_restamped_at",
    "execution_restamped_from_sha",
    "execution_restamped_note",
)

EXIT_OK = 0
EXIT_BUSINESS_FAIL = 1
EXIT_USAGE = 2

#: Literal (non-newline) marker separating an appended reason from whatever
#: `execution_authorized_note` already held -- see `_append_note`.
NOTE_APPEND_SEPARATOR = "\\n"


def _append_note(current: Optional[str], addition: str) -> str:
    """Compute the new `execution_authorized_note` value for `--append-note`
    mode: *addition* landed after *current*, separated by
    `NOTE_APPEND_SEPARATOR`.

    An absent or empty *current* makes this a plain set (no leading
    separator) -- there is nothing to append after. Idempotent: if *current*
    already ends with *addition*, it is returned unchanged (a suffix match
    subsumes the separator-prefixed case, since anything ending in
    `NOTE_APPEND_SEPARATOR + addition` also ends in *addition*), so calling
    this twice with the same *addition* converges rather than growing the
    note without bound.

    Does NOT reflow, re-indent, or otherwise alter *current*'s own shape --
    it is preserved verbatim as the prefix.
    """
    if not current:
        return addition
    if current.endswith(addition):
        return current
    return current + NOTE_APPEND_SEPARATOR + addition


#: Header line `--supersede-note` writes between the correction and the
#: preserved old note.
SUPERSEDED_MARKER = "Superseded (inaccurate):"


#: Header line a PM stamp writes between the PM's words and the non-PM
#: sign-off note it countersigned. A countersign takes precedence over
#: `--append-note` and `--supersede-note`.
COUNTERSIGNED_MARKER = "Countersigned over APM:"


def _supersede_note(current: Optional[str], text: str, marker: str = SUPERSEDED_MARKER) -> str:
    """New `execution_authorized_note` for `--supersede-note`: *text* first,
    then *current* preserved verbatim below *marker*. Already
    superseded by *text* (current equals it or starts with the header-joined
    form) returns *current* unchanged, so a repeat cannot nest."""
    if not current:
        return text
    head = text + NOTE_APPEND_SEPARATOR + marker
    if current == text or current.startswith(head + NOTE_APPEND_SEPARATOR):
        return current
    return head + NOTE_APPEND_SEPARATOR + current


def _is_unterminated_quoted_scalar(raw: Optional[str]) -> bool:
    """True when *raw* -- a single physical line read by `read_fm_field` --
    opens a single- or double-quoted YAML scalar that never closes on that
    same line, i.e. the real value continues onto further physical lines
    `read_fm_field` never saw.

    Every frontmatter primitive this module writes through
    (`replace_fm_field`/`insert_fm_field`) matches ONE physical line
    (`read_fm_field`'s own docstring). `read_fm_block_scalar` catches the
    `|`/`>` block-scalar shape, but a quoted scalar YAML folds across lines
    with no such header -- `execution_authorized_note: 'Scope of this
    authorization: C1-C3 only. C4 stays gated\\n  on the DR-287 ruling...'`
    reads back here as an unterminated `'Scope of this authorization: ...`
    line. Writing over that line truncates the value and strands its
    continuation lines as bogus top-level keys (state/bug-backlog/2026-08-20-
    review-exec-auth-stamp-truncates-a-multi-898a8003e121.yaml) -- silent,
    since the document still parses. This is the single-line-only companion
    to that block-scalar catch, so the caller can refuse instead.

    A single-quoted scalar's `''` is the escaped-inner-quote form, not a
    close -- mirrors `_split_trailing_comment`'s own quote scanner. A
    double-quoted scalar's `\\"` is likewise an escaped inner quote, not a
    close. An empty or unquoted *raw* (ordinary single-line value, or a
    present-but-empty key) is never flagged.
    """
    if not raw:
        return False
    if raw.startswith("'"):
        body = raw[1:]
        i = 0
        while i < len(body):
            if body[i] == "'":
                if i + 1 < len(body) and body[i + 1] == "'":
                    i += 2
                    continue
                return False
            i += 1
        return True
    if raw.startswith('"'):
        body = raw[1:]
        i = 0
        while i < len(body):
            if body[i] == '\\':
                i += 2
                continue
            if body[i] == '"':
                return False
            i += 1
        return True
    return False


def _current_note_text(fm: str, block: Optional[BlockScalar]) -> Optional[str]:
    """The `execution_authorized_note` text a convergence test should compare
    against, for either value shape.

    A single-line note reads back through `read_fm_field_unquoted`. A block
    scalar does NOT: that reader returns only the `key:` line, so on a `|` or
    `>` note it yields the bare header sigil. Comparing an appended note
    against `"|"` never converges, so the caller re-stamped on every
    invocation -- the non-convergence half of the same defect that made the
    write itself refuse (cross-repo memo, example-retrieval-repo-em, 2026-08-20).

    The block's authored lines are joined with the same
    `NOTE_APPEND_SEPARATOR` the single-line path writes, so one `endswith`
    test serves both shapes.
    """
    if block is None:
        return read_fm_field_unquoted(fm, "execution_authorized_note")
    return NOTE_APPEND_SEPARATOR.join(block.lines)


def _canonical_body_sha(text: str, repo_root: Path) -> str:
    """Hash the plan BODY (everything below the second `---` frontmatter
    delimiter) via the shared `coordinator_core.frontmatter.primitives.
    canonical_body_sha` recipe -- byte-identical to a real
    `git hash-object --stdin` call over the same body (Review: code-reviewer
    -- Finding 3; no longer a local hand-rolled subprocess call). `repo_root`
    is retained for call-site-signature parity only -- the shared recipe
    needs no repo state, only the already-read text."""
    sha = canonical_body_sha(text)
    if sha is None:
        raise RuntimeError("canonical_body_sha: could not UTF-8-encode plan body text")
    return sha


def stamp_execution_authorization(
    plan_path: str,
    by: str,
    note: str,
    *,
    at: Optional[str] = None,
    repo_root: Optional[Path] = None,
    append_note: bool = False,
    fresh_authorization: bool = False,
    supersede_note: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Compute the plan-body hash and write all four
    `execution_authorized_*` fields onto *plan_path*'s own frontmatter,
    atomically, under `locked_rmw`.

    `at` defaults to today's UTC date (`YYYY-MM-DD`) when omitted -- pass it
    explicitly only for reproducible tests.

    `append_note=True` treats *note* as text to append to whatever
    `execution_authorized_note` already holds (see `_append_note`) instead
    of replacing it outright -- for the `/execute-plan` stale-bookkeeping
    re-stamp path, which must not clobber the PM's verbatim utterance.

    `supersede_note=True` (mutually exclusive with `append_note`) writes
    *note* as the new note with the old one preserved below
    `SUPERSEDED_MARKER` (see `_supersede_note`); it carries the same
    changed-body refusal as `append_note`, and refuses a block-scalar note.

    `fresh_authorization` (default `False`) marks this call as a genuine new
    PM witness of the CURRENT body, rather than an EM correction collapsing
    old PM words onto new content. It carries two refusals when `False` (the
    plain `stamp` CLI verb's shape) and lifts them when `True`
    (`stamp_invocation_authorization` always passes `True`, since a typed
    `/execute-plan` is itself a fresh PM act):
      - `append_note=True` over a body whose sha no longer matches the
        recorded `execution_authorized_sha` is refused (exit 1) -- appending
        re-attaches old PM words to new content. Use `restamp_execution_
        authorization` instead.
      - `append_note=False` with *note* identical to the existing
        `execution_authorized_note`, over a changed body, is refused
        (exit 1) for the same reason -- a repeated note is not a new witness.
    Whenever a write actually lands through this function (not the
    already-converged no-op), any existing `execution_restamped_*` quartet
    is removed: a landed write here is by construction a fresh witness of
    the current body, and `restamp_execution_authorization` is the only
    producer of that quartet.

    Returns `(exit_code, result_dict)`:
      - `EXIT_OK` with `{"applied": bool, "sha": str, "message": str}` on
        success. Idempotent: with `append_note=False`, re-stamping with the
        identical by/at/sha/note already present is a no-op (`applied=False`);
        with `append_note=True`, re-appending the identical text is a no-op
        once the existing note already ends with it -- see `_append_note`.
      - `EXIT_BUSINESS_FAIL` with `{"error": str}` when the repo root can't
        be resolved, the plan is unreadable, or has no parseable
        frontmatter.
    """
    root = repo_root or resolve_repo_root()
    if root is None:
        return EXIT_BUSINESS_FAIL, {"error": "could not resolve a git worktree root"}

    live_path = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    if not live_path.is_file():
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: not found"}

    try:
        text = live_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: could not read ({exc})"}

    if split_frontmatter(text) is None:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: no parseable frontmatter"}

    try:
        sha = _canonical_body_sha(text, root)
    except RuntimeError as exc:
        return EXIT_BUSINESS_FAIL, {"error": str(exc)}

    at_value = at or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    intended_exact = {
        "execution_authorized_by": by,
        "execution_authorized_at": at_value,
        "execution_authorized_sha": sha,
    }

    state: dict[str, Any] = {"applied": False}

    def _mutate(old_text: str) -> str:
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(f"{plan_path}: no parseable frontmatter (race)")

        fm = split.fm_text
        note_block = read_fm_block_scalar(fm, "execution_authorized_note")
        if note_block is None and _is_unterminated_quoted_scalar(
            read_fm_field(fm, "execution_authorized_note")
        ):
            # Refuse rather than silently truncate -- see
            # _is_unterminated_quoted_scalar's docstring for the corruption
            # this converts into a visible failure.
            raise MutateAbort(
                f"{plan_path}: execution_authorized_note is a multi-line "
                f"quoted YAML scalar; a single-line write would truncate it "
                f"and strand its continuation lines as bogus top-level keys. "
                f"Convert it to a `|` block scalar by hand before stamping."
            )
        current_note = _current_note_text(fm, note_block)

        # The note field's convergence test differs from the other three:
        # under append_note it asks "does the existing note already end with
        # this text?" (see _append_note), never exact equality -- an exact-
        # equality test would make every repeat append non-convergent and
        # grow the field without bound.
        if supersede_note and note_block is not None:
            raise MutateAbort(
                f"{plan_path}: execution_authorized_note is a block scalar "
                f"holding multi-line verbatim text; --supersede-note would "
                f"collapse it to one line."
            )
        if supersede_note and read_fm_field_unquoted(
            fm, "execution_authorized_sha"
        ) == sha and _supersede_note(current_note, note) == current_note:
            # Convergence ignores `at`: a repeat on a later day must not nest.
            state["applied"] = False
            return old_text
        already_converged = all(
            read_fm_field_unquoted(fm, field) == value
            for field, value in intended_exact.items()
        )
        if already_converged:
            if supersede_note:
                already_converged = False
            elif append_note:
                already_converged = (current_note or "").endswith(note)
            else:
                already_converged = current_note == note or (current_note or "").startswith(
                    note + NOTE_APPEND_SEPARATOR + COUNTERSIGNED_MARKER + NOTE_APPEND_SEPARATOR
                )
        if already_converged:
            state["applied"] = False
            return old_text

        # The append-over-changed-body and identical-note-over-changed-body
        # refusals (docs/plans/2026-09-23-exec-authorized-restamp-shape.md
        # design points 2-3): both collapse old PM words onto new content.
        # `fresh_authorization=True` lifts both -- the caller (`authorize-
        # invocation`, or a genuinely new `stamp --note`) IS itself the new
        # witness, not a collapse.
        existing_sha_field = read_fm_field_unquoted(fm, "execution_authorized_sha")
        body_changed_since_stamp = (
            existing_sha_field is not None and existing_sha_field != sha
        )
        if not fresh_authorization and body_changed_since_stamp:
            if append_note or supersede_note:
                raise MutateAbort(
                    f"{plan_path}: execution_authorized_sha no longer matches the live "
                    f"body; --{'supersede' if supersede_note else 'append'}-note "
                    f"cannot land over a changed body. Use "
                    f"`restamp --by <witness> --reason <text>` instead."
                )
            if current_note == note:
                raise MutateAbort(
                    f"{plan_path}: execution_authorized_sha no longer matches the live "
                    f"body; repeating the existing note cannot re-attach it to new "
                    f"content. Use `stamp --note \"<new words>\"` or "
                    f"`authorize-invocation` instead."
                )

        # A block-scalar note is appended INTO its block and then excluded
        # from the single-line writer below. `replace_fm_field` refuses that
        # shape by design -- correctly, since a single-line rewrite would
        # truncate the PM's verbatim multi-line words -- and routing an
        # append through it made `authorize-invocation` (i.e. /execute-plan
        # Phase 1 step 2) unrunnable on every plan whose note is a `|` or `>`
        # block, with no flag to get past it (cross-repo memo, example-retrieval-repo-em,
        # 2026-08-20). Appending is a different operation, so it takes the
        # different primitive rather than softening the guard.
        fields = list(EXEC_FIELDS)
        if note_block is not None and not append_note:
            # The replace-outright verb (`stamp --note`) over a block-scalar
            # note. Deliberately still refused -- that field holds the PM's
            # verbatim authorizing words, and collapsing a multi-line quote
            # to one line destroys evidence with no reconstruction. What is
            # NOT deliberate is surfacing it as a raw ValueError traceback
            # from a frontmatter primitive: this is the layer that knows the
            # verb the operator typed, so it owns the message.
            raise MutateAbort(
                f"{plan_path}: execution_authorized_note is a block scalar "
                f"holding multi-line verbatim text; --note would replace it "
                f"with a single line. Use `authorize-invocation` (or `stamp "
                f"--append-note`) to add a line instead."
            )
        if append_note and note_block is not None:
            fm = append_fm_block_scalar_line(fm, "execution_authorized_note", note)
            fields.remove("execution_authorized_note")
            final_note = note
        else:
            recorded_by = read_fm_field_unquoted(fm, "execution_authorized_by")
            if (
                _is_pm_shaped(by)
                and recorded_by
                and current_note
                and (
                    not _is_pm_shaped(recorded_by)
                    or NOTE_APPEND_SEPARATOR + COUNTERSIGNED_MARKER + NOTE_APPEND_SEPARATOR in current_note
                )
            ):
                final_note = _supersede_note(current_note, note, COUNTERSIGNED_MARKER)
            elif supersede_note:
                final_note = _supersede_note(current_note, note)
            else:
                final_note = _append_note(current_note, note) if append_note else note
        final_values = {**intended_exact, "execution_authorized_note": final_note}

        # Append-only insert (no `after_key`): a first-time stamp has no
        # prior execution_authorized_* fields to anchor after, so each
        # field lands at the end of the frontmatter block, in EXEC_FIELDS
        # order.
        for field in fields:
            value = final_values[field]
            numeric_quoting = field == "execution_authorized_sha"
            field_exists = read_fm_field_unquoted(fm, field) is not None
            # The frontmatter primitives raise ValueError for exactly one
            # class of thing: a value shape a single-line write would
            # corrupt. That is a MutateAbort condition here, not a crash --
            # letting it escape puts a raw traceback in front of an operator,
            # which is the failure this whole surface exists to stop.
            # Reached in particular by a MALFORMED block scalar (`|abc`,
            # `|0`): `read_fm_block_scalar` reads it as "not a block scalar"
            # and skips the append branch above, while `replace_fm_field`'s
            # looser one-character guard still refuses it (Review:
            # code-reviewer, discriminator mismatch). Narrowed to wrap only
            # the write call itself -- not the `read_fm_field_unquoted`
            # existence check above -- so a future field's unrelated
            # ValueError, if one is ever introduced elsewhere in this loop,
            # cannot get silently mislabelled as this shape refusal (Review:
            # code-reviewer).
            try:
                if field_exists:
                    fm = replace_fm_field(fm, field, value, numeric_quoting=numeric_quoting)
                else:
                    fm = insert_fm_field(fm, field, value, numeric_quoting=numeric_quoting)
            except ValueError as exc:
                raise MutateAbort(f"{plan_path}: cannot write {field} -- {exc}") from exc

        # A landed write here is by construction a fresh witness of the
        # current body (design point 4) -- clear any stale restamp quartet
        # so it does not keep claiming a correction the fresh act supersedes.
        for restamp_field in RESTAMP_FIELDS:
            if read_fm_field_unquoted(fm, restamp_field) is not None:
                fm = remove_fm_field(fm, restamp_field)

        state["applied"] = True
        return rebuild(split, fm)

    try:
        locked_rmw(live_path, _mutate, repo_root=root)
    except LockTimeout as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"lock timeout acquiring file lock: {exc}"}
    except MutateAbort as exc:
        return EXIT_BUSINESS_FAIL, {"error": str(exc.args[0]) if exc.args else "mutate aborted"}
    except OSError as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"cannot read/write plan file: {exc}"}

    message = (
        f"stamped execution_authorized_* onto {plan_path} (sha={sha})"
        if state["applied"]
        else f"{plan_path} already stamped with the identical execution_authorized_* fields -- no-op"
    )
    return EXIT_OK, {"applied": state["applied"], "sha": sha, "message": message}


def _is_pm_shaped(by: str) -> bool:
    """True when *by*'s first alphanumeric token casefolds to `"pm"` --
    the shape `restamp` refuses. A restamp records a non-PM witness; a real
    PM correction is a fresh `stamp --note`/`authorize-invocation`, not a
    restamp, so a PM-shaped `--by` here is always a mistake."""
    match = re.match(r"[^A-Za-z0-9]*([A-Za-z0-9]+)", by)
    if not match:
        return False
    return match.group(1).casefold() == "pm"


def restamp_execution_authorization(
    plan_path: str,
    by: str,
    reason: str,
    *,
    at: Optional[str] = None,
    repo_root: Optional[Path] = None,
    delegation: Optional[str] = None,
    delegation_source: Optional[str] = None,
    standing_quote: Optional[str] = None,
) -> tuple[int, dict[str, Any]]:
    """Record a non-PM witness of the CURRENT plan body without disturbing
    the PM's own `execution_authorized_{by,at,note}` words
    (docs/plans/2026-09-23-exec-authorized-restamp-shape.md § Design point
    1).

    Rebinds `execution_authorized_sha` to the live body sha and writes or
    updates the `execution_restamped_{by,at,from_sha,note}` quartet, in one
    `locked_rmw`. `execution_restamped_from_sha` always names the last body
    the PM actually witnessed: a CHAINED restamp (a second edit landing
    before any fresh PM act) keeps the existing `_from_sha` rather than
    overwriting it with the intermediate sha. `execution_restamped_note`
    accumulates through the same `NOTE_APPEND_SEPARATOR` convergence
    `_append_note` uses, so a repeated identical *reason* is a no-op.

    A REVERT restamp -- the live body sha equals the already-recorded
    `execution_restamped_from_sha` -- rebinds the sha and REMOVES the
    restamp quartet instead of updating it: the PM's original witness
    covers the body again, and keeping the quartet would leave
    `_from_sha == execution_authorized_sha`, which
    `_cf_execution_restamp_quartet` rejects.

    Fires no rung (`stamp-reviewed`/`stamp-approved`): a restamp is not an
    approval. Does not authenticate `--by`, and never touches
    `execution_authorized_{by,at,note}`.

    Refuses (`EXIT_USAGE`): a PM-shaped `by` (see `_is_pm_shaped`), or a
    *reason* containing a real newline.
    A plan with NO complete prior authorization (`execution_authorized_by`
    and `execution_authorized_sha` both needed) restamps only when given a
    delegation source (*delegation* + *delegation_source*, optional
    *standing_quote* -- `authorize-invocation --authorized-by-delegation`'s
    fields and validation). That is the executing-plan deadlock: a plan
    claimed without minting whose body then changed legitimately, which
    `stamp`/`authorize-invocation` refuse (APPROVED_BODY_CHANGED). One locked
    write then mints the delegated `execution_authorized_*` quartet over the
    live body and rebinds `approved_body_sha`. No `execution_restamped_*`
    quartet is written: there is no earlier witnessed body to name as
    `_from_sha`, and the delegated mint is itself the witness of the live
    body. Without a delegation source the no-quartet case refuses
    (`EXIT_BUSINESS_FAIL`) naming `--authorized-by-delegation`.

    Returns `(exit_code, result_dict)` in `stamp_execution_authorization`'s
    own shape (`applied`, `sha`, `message`).
    """
    if _is_pm_shaped(by):
        return EXIT_USAGE, {
            "error": (
                f"refusing to restamp: --by must name a non-PM witness (got {by!r}); "
                f"a PM correction is a fresh `stamp --note` or `authorize-invocation`"
            )
        }
    try:
        refuse_newline_argv(
            reason,
            flag_name="--reason",
            remedy=(
                "a real line break here would be truncated by a .cmd forwarder "
                "before it reaches this stamp; express the reason as one line"
            ),
        )
    except ArgvFidelityError as exc:
        return EXIT_USAGE, {"error": str(exc)}

    delegated = delegation is not None or delegation_source is not None
    if delegated or standing_quote is not None:
        refusal = _delegation_args_refusal(
            "restamp", delegation or "", delegation_source or "", standing_quote
        )
        if refusal is not None:
            return EXIT_USAGE, {"error": refusal}

    root = repo_root or resolve_repo_root()
    if root is None:
        return EXIT_BUSINESS_FAIL, {"error": "could not resolve a git worktree root"}

    live_path = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    if not live_path.is_file():
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: not found"}

    try:
        text = live_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: could not read ({exc})"}

    if split_frontmatter(text) is None:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: no parseable frontmatter"}

    try:
        sha = _canonical_body_sha(text, root)
    except RuntimeError as exc:
        return EXIT_BUSINESS_FAIL, {"error": str(exc)}

    at_value = at or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state: dict[str, Any] = {"applied": False}

    def _mutate(old_text: str) -> str:
        # A restamp is a named reviewer witnessing the live body, so it also
        # binds approved_body_sha -- else a mid-run re-review leaves the plan
        # gate refusing "body changed since approval" with no route out.
        new_text = _rebind(old_text)
        stamped = stamp_approved_body_sha(new_text)
        if stamped != new_text:
            state["applied"] = True
        return stamped

    def _rebind(old_text: str) -> str:
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(f"{plan_path}: no parseable frontmatter (race)")
        fm = split.fm_text

        existing_by = read_fm_field_unquoted(fm, "execution_authorized_by")
        existing_sha = read_fm_field_unquoted(fm, "execution_authorized_sha")
        if not existing_by or not existing_sha:
            if not delegated:
                raise MutateAbort(
                    f"{plan_path}: no prior execution authorization to restamp -- "
                    f"pass --authorized-by-delegation <authority> --delegation-source "
                    f"<ref> (stamp and authorize-invocation refuse a changed body)"
                )
            note = _compose_delegation_note(
                delegation.strip(), delegation_source.strip(), standing_quote
            )
            note = f"{note}; restamped over changed body: {reason}"
            new_fm = fm
            mint = {
                "execution_authorized_by": delegation.strip(),
                "execution_authorized_at": at_value,
                "execution_authorized_sha": sha,
                "execution_authorized_note": note,
            }
            for field, value in mint.items():
                numeric = field == "execution_authorized_sha"
                try:
                    if read_fm_field_unquoted(new_fm, field) is not None:
                        new_fm = replace_fm_field(new_fm, field, value, numeric_quoting=numeric)
                    else:
                        new_fm = insert_fm_field(new_fm, field, value, numeric_quoting=numeric)
                except ValueError as exc:
                    raise MutateAbort(f"{plan_path}: cannot write {field} -- {exc}") from exc
            state["applied"] = True
            return rebuild(split, new_fm)

        if sha == existing_sha:
            state["applied"] = False
            return old_text

        existing_from_sha = read_fm_field_unquoted(fm, "execution_restamped_from_sha")

        if existing_from_sha is not None and sha == existing_from_sha:
            # Revert-to-witnessed-sha: the PM's own witness covers the body
            # again, so the quartet is removed rather than rebound.
            new_fm = replace_fm_field(fm, "execution_authorized_sha", sha, numeric_quoting=True)
            for field in RESTAMP_FIELDS:
                if read_fm_field_unquoted(new_fm, field) is not None:
                    new_fm = remove_fm_field(new_fm, field)
            state["applied"] = True
            return rebuild(split, new_fm)

        from_sha = existing_from_sha if existing_from_sha is not None else existing_sha
        existing_note = read_fm_field_unquoted(fm, "execution_restamped_note")
        final_note = _append_note(existing_note, reason)

        new_fm = replace_fm_field(fm, "execution_authorized_sha", sha, numeric_quoting=True)
        quartet = {
            "execution_restamped_by": by,
            "execution_restamped_at": at_value,
            "execution_restamped_from_sha": from_sha,
            "execution_restamped_note": final_note,
        }
        for field, value in quartet.items():
            numeric = field == "execution_restamped_from_sha"
            try:
                if read_fm_field_unquoted(new_fm, field) is not None:
                    new_fm = replace_fm_field(new_fm, field, value, numeric_quoting=numeric)
                else:
                    new_fm = insert_fm_field(new_fm, field, value, numeric_quoting=numeric)
            except ValueError as exc:
                raise MutateAbort(f"{plan_path}: cannot write {field} -- {exc}") from exc

        state["applied"] = True
        return rebuild(split, new_fm)

    try:
        locked_rmw(live_path, _mutate, repo_root=root)
    except LockTimeout as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"lock timeout acquiring file lock: {exc}"}
    except MutateAbort as exc:
        return EXIT_BUSINESS_FAIL, {"error": str(exc.args[0]) if exc.args else "mutate aborted"}
    except OSError as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"cannot read/write plan file: {exc}"}

    message = (
        f"restamped execution_authorized_sha and approved_body_sha onto {plan_path} (sha={sha}, by={by})"
        if state["applied"]
        else f"{plan_path} already covers the live body -- no-op"
    )
    return EXIT_OK, {"applied": state["applied"], "sha": sha, "message": message}


#: Shape a PM's typed command must have for the invocation mint to fire: a
#: literal slash command. The mint records a PM ACT, so its trigger has to be
#: a thing the PM literally typed -- never an EM inference, a peer's message,
#: or an intent-shaped remark (see this spinoff's anti-scope).
INVOCATION_COMMAND_PREFIX = "/"


def _compose_invocation_note(utterance: Optional[str], typed_command: str) -> str:
    """The `execution_authorized_note` value for an invocation-authorized
    mint: the command the PM typed, plus their verbatim words when there
    were any.

    An utterance, when present, is embedded unaltered (no reflow, no
    truncation, no paraphrase) -- a paraphrase here is the same class of
    failure as a stealth-skip, since the field would then record the EM's
    reading of consent rather than the consent itself.

    But the utterance is EVIDENCE, not the authorization. The typed command
    is the authorization (PM ruling, verbatim, 2026-08-19: *"my using
    `/execute-plan` should be registered as execution authorization. It's
    literally the command to do so."*), so a bare invocation with no
    accompanying words mints just as well and records exactly that. Demanding
    prose before the engine will honour a command the PM literally typed
    turns a consent primitive into a password prompt.
    """
    if utterance and utterance.strip():
        return f'PM verbatim: "{utterance}" (authorized by typed command: {typed_command})'
    return f"PM authorized by typed command: {typed_command} (no accompanying words)"


def stamp_invocation_authorization(
    plan_path: str,
    utterance: Optional[str],
    typed_command: str,
    *,
    at: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """Mint execution authorization from a PM's LITERAL invocation of the
    command that means "execute this" -- so `/execute-plan` on a
    PM-approved plan is itself the authorization, instead of demanding a
    stamp only `/review`'s cross-reference exit could ever have written.

    Not a second stamping surface: this composes a note and delegates the
    whole four-field write to `stamp_execution_authorization`, which stays
    the sole mint. `by` is always `PM` -- the invocation IS the PM act, and
    a caller-chosen `by` would let a non-PM route wear the PM's attribution.

    Convergence (stricter than the plain `--append-note` path). Re-invoking
    on an already-authorized plan whose BODY is unchanged is a no-op even
    across a date boundary: the delegate's own convergence test compares
    `execution_authorized_at` exactly, so a bare re-delegate would re-stamp
    tomorrow purely because the default `at` moved. This function therefore
    preserves the recorded `at` whenever the stamped sha still matches the
    live body, and only takes a fresh timestamp when the sha differs (a
    genuinely new authorization against changed content). The note is
    appended, never replaced -- an earlier `/review` stamp's verbatim
    utterance is evidence too.

    `utterance` is OPTIONAL and an absent one is not a refusal: the typed
    command is the authorization, the words are evidence (see
    `_compose_invocation_note`). The only trigger check that survives is
    that `typed_command` really is a literal slash command -- that is what
    keeps the mint recording a PM ACT rather than an EM inference, and it
    does not need prose to do it.

    Refuses (EXIT_USAGE) an utterance carrying a real newline (a single
    embedded line break breaks every single-line-per-field frontmatter
    primitive in this tree -- see the module docstring's
    `NOTE_APPEND_SEPARATOR` note) and a `typed_command` that is not a
    literal slash command.

    Spine-population decision (RECORDED, per this baton's spec): this mint
    does NOT inspect the plan's `writes:` / `depends_on:` spine and does NOT
    refuse an unpopulated one. Authorization and executability are different
    questions; folding the second into the first would put a scheduling
    concern inside a consent primitive, and executability already has two
    owners -- `/execute-plan` Phase 1.4 and `dispatch.emit`'s
    `NoWritesDeclaredError`. A plan can be authorized and not yet runnable;
    those are separate refusals with separate remedies.

    Returns `(exit_code, result_dict)` in `stamp_execution_authorization`'s
    own shape, plus `note` (the composed value) on the OK arms.
    """
    if utterance and any(ch in utterance for ch in (chr(10), chr(13))):
        return EXIT_USAGE, {
            "error": (
                "refusing to mint: the utterance contains a real line break, which no "
                "single-line frontmatter field can hold -- pass it as one line"
            )
        }
    if not typed_command.startswith(INVOCATION_COMMAND_PREFIX):
        return EXIT_USAGE, {
            "error": (
                f"refusing to mint: --typed-command must be the literal slash command the PM "
                f"typed (got {typed_command!r})"
            )
        }

    root = repo_root or resolve_repo_root()
    if root is None:
        return EXIT_BUSINESS_FAIL, {"error": "could not resolve a git worktree root"}

    live_path = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    if not live_path.is_file():
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: not found"}

    try:
        text = live_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: could not read ({exc})"}

    split = split_frontmatter(text)
    if split is None:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: no parseable frontmatter"}

    from coordinator_core.frontmatter.primitives import (
        APPROVED_BODY_CHANGED,
        APPROVED_BODY_UNVERIFIABLE,
        check_approved_body,
    )

    approved_state, approved_msg = check_approved_body(text)
    if approved_state == APPROVED_BODY_CHANGED:
        return EXIT_BUSINESS_FAIL, {"error": f"refusing to mint: {plan_path}: {approved_msg}"}
    approved_warning = approved_msg if approved_state == APPROVED_BODY_UNVERIFIABLE else None

    try:
        sha = _canonical_body_sha(text, root)
    except RuntimeError as exc:
        return EXIT_BUSINESS_FAIL, {"error": str(exc)}

    note = _compose_invocation_note(utterance, typed_command)

    # This pre-read is advisory only -- it decides which `at` to hand the
    # delegate. The authoritative convergence test is the delegate's own,
    # inside `locked_rmw`; a concurrent write between these two reads costs
    # at worst a redundant identical stamp, never a lost one.
    fm = split.fm_text
    existing_sha = read_fm_field_unquoted(fm, "execution_authorized_sha")
    existing_note = _current_note_text(
        fm, read_fm_block_scalar(fm, "execution_authorized_note")
    ) or ""
    existing_at = read_fm_field_unquoted(fm, "execution_authorized_at")
    body_unchanged_since_stamp = existing_sha == sha

    if body_unchanged_since_stamp and existing_note.endswith(note):
        return EXIT_OK, {
            "applied": False,
            "sha": sha,
            "note": note,
            "message": (
                f"{plan_path} is already execution-authorized by this invocation against "
                "unchanged plan content -- no-op"
            ),
        }

    at_value = at or (existing_at if body_unchanged_since_stamp and existing_at else None)

    exit_code, result = stamp_execution_authorization(
        plan_path,
        "PM",
        note,
        at=at_value,
        repo_root=root,
        append_note=True,
        fresh_authorization=True,
    )
    if exit_code == EXIT_OK:
        result["note"] = note
        if approved_warning:
            result["warning"] = approved_warning
    return exit_code, result


#: Sizing statuses an execution may still be authorized from (the same pair
#: `emit-wave-fire --from-sizing` fires from).
_SIZING_AUTHORIZABLE_STATUS = ("sized", "routed")


def _engine_rule_refusal(text: str, root: Path, sizing_rel: str) -> Optional[str]:
    """Why the engine size rule may not authorize this plan, or None: it carries a deviation,
    ruling override or approved cut, or the PM-ruling gate finds a defect in it. Fail-open only on a
    gate that cannot run; an override defect always refuses."""
    from coordinator_core.ops.rulings.gate import gate_text
    from coordinator_core.roadmap.prep_gate import _blank_engine_stamp, engine_rule_override_defect

    parts = split_frontmatter(text)
    import yaml

    try:
        fm = yaml.safe_load(parts.fm_text) if parts is not None else {}
    except yaml.YAMLError:
        fm = {}
    override = engine_rule_override_defect(fm if isinstance(fm, dict) else {}, assume_engine=True)
    if override:
        return override
    try:
        reply = gate_text(_blank_engine_stamp(text), root, sizing=sizing_rel)
    except Exception:  # noqa: BLE001 - an unreadable gate never blocks a stamp on its own account
        import logging

        logging.getLogger(__name__).warning("PM-ruling gate could not run: fail-open", exc_info=True)
        return None
    if reply.get("verdict") != "refuse":
        return None
    detail = str(reply.get("message") or "the PM-ruling gate refused the plan")
    return f"the engine size rule cannot authorize a plan the PM-ruling gate refuses: {detail}"


def stamp_sizing_authorization(
    plan_path: str,
    sizing_path: str,
    *,
    at: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """Mint execution authorization from an ACCEPTED sizing, for pm/ceo mode,
    where the execute decision is not a further PM ask and there is no typed
    command or utterance to record.

    Reads the sizing's top-level `interaction_mode` and `status` and its
    `exit_criterion.accepted` mapping (`{pm_quote, on, mode}`, written by
    `sizing.accept_exit_criterion`). Refuses (EXIT_BUSINESS_FAIL) a sizing
    that is unreadable, has no non-empty `accepted.pm_quote`, is not in
    `_SIZING_AUTHORIZABLE_STATUS`, or whose mode is `hands-on` (hands-on
    authorizes by the PM's own execution words, never by sizing acceptance).

    The note names the mode and the sizing path only: the sizing's `pm_quote`
    is the PM's acceptance of the exit criterion, never an execution
    utterance, so it is not copied. Delegates the four-field write, with the
    same convergence rules as `stamp_invocation_authorization`, to
    `stamp_execution_authorization`.
    """
    root = repo_root or resolve_repo_root()
    if root is None:
        return EXIT_BUSINESS_FAIL, {"error": "could not resolve a git worktree root"}

    sizing_rel = sizing_path.replace("\\", "/")
    sizing_file = Path(sizing_path) if Path(sizing_path).is_absolute() else root / sizing_rel
    import yaml

    try:
        doc = yaml.safe_load(sizing_file.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return EXIT_BUSINESS_FAIL, {"error": f"{sizing_path}: could not read sizing ({exc})"}
    if not isinstance(doc, dict):
        return EXIT_BUSINESS_FAIL, {"error": f"{sizing_path}: not a sizing object"}

    ec = doc.get("exit_criterion")
    accepted = ec.get("accepted") if isinstance(ec, dict) else None
    estimate = doc.get("estimate")

    # A null acceptance is the engine's to discharge, from the recorded route and size.
    engine_rule = lacks_human_acceptance(accepted) and sizing_acceptance_skipped(
        doc.get("route"), estimate.get("tshirt") if isinstance(estimate, dict) else None
    )
    if not engine_rule and not acceptance_words(accepted):
        return EXIT_BUSINESS_FAIL, {
            "error": f"refusing to mint: {sizing_path}: exit_criterion.accepted is not recorded -- "
            f"accept it first (sizing-accept-exit-criterion)"
        }
    status = doc.get("status")
    if status not in _SIZING_AUTHORIZABLE_STATUS:
        return EXIT_BUSINESS_FAIL, {
            "error": f"refusing to mint: {sizing_path}: status is {status!r}, "
            f"not one of {list(_SIZING_AUTHORIZABLE_STATUS)}"
        }
    mode = str(
        doc.get("interaction_mode") or (accepted.get("mode") if isinstance(accepted, dict) else "") or ""
    ).strip()
    if engine_rule:
        if mode not in ("hands-on", "pm", "ceo"):
            return EXIT_BUSINESS_FAIL, {
                "error": f"refusing to mint: {sizing_path}: interaction mode is {mode or 'absent'!r}"
            }
    elif mode not in ("pm", "ceo"):
        return EXIT_BUSINESS_FAIL, {
            "error": f"refusing to mint: {sizing_path}: interaction mode is {mode or 'absent'!r}; "
            f"sizing acceptance authorizes only pm/ceo -- hands-on needs "
            f"`--typed-command` with the PM's own words"
        }

    live_path = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    if not live_path.is_file():
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: not found"}
    text = live_path.read_text(encoding="utf-8", errors="replace")
    if split_frontmatter(text) is None:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: no parseable frontmatter"}

    from coordinator_core.frontmatter.primitives import APPROVED_BODY_CHANGED, check_approved_body

    approved_state, approved_msg = check_approved_body(text)
    if approved_state == APPROVED_BODY_CHANGED:
        return EXIT_BUSINESS_FAIL, {"error": f"refusing to mint: {plan_path}: {approved_msg}"}

    if engine_rule:
        refusal = _engine_rule_refusal(text, root, sizing_rel)
        if refusal:
            return EXIT_BUSINESS_FAIL, {"error": f"refusing to mint: {plan_path}: {refusal}"}
        # `by` names the rule, never "PM": nobody was asked.
        by = ENGINE_SIZE_RULE
        note = (
            f"authorized by engine-size-rule (mode={mode}, route={doc.get('route')}, "
            f"tshirt={estimate.get('tshirt')}): {sizing_rel}"
        )
    else:
        source = acceptance_source(accepted) or SOURCE_PM
        by = source.upper()
        src = ""
        if source == SOURCE_APM:
            record = read_sizing_accepted(accepted)
            ref = f", ruling_ref={record.ruling_ref}" if record and record.ruling_ref else ""
            src = f", source=apm{ref}"
        note = f"authorized by accepted sizing (mode={mode}{src}): {sizing_rel}"
    fm = split_frontmatter(text).fm_text
    unchanged = read_fm_field_unquoted(fm, "execution_authorized_sha") == _canonical_body_sha(text, root)
    existing_at = read_fm_field_unquoted(fm, "execution_authorized_at")
    existing_note = _current_note_text(
        fm, read_fm_block_scalar(fm, "execution_authorized_note")
    ) or ""
    if unchanged and existing_note.endswith(note):
        return EXIT_OK, {
            "applied": False,
            "sha": read_fm_field_unquoted(fm, "execution_authorized_sha"),
            "note": note,
            "message": f"{plan_path} is already authorized by this sizing against unchanged plan content -- no-op",
        }

    exit_code, result = stamp_execution_authorization(
        plan_path,
        by,
        note,
        at=at or (existing_at if unchanged and existing_at else None),
        repo_root=root,
        append_note=True,
        fresh_authorization=True,
    )
    if exit_code == EXIT_OK:
        result["note"] = note
    return exit_code, result


def _compose_delegation_note(
    authority: str, source: str, standing_quote: Optional[str]
) -> str:
    """The note for a delegation-authorized mint. A standing-direction quote
    is labelled as applying to all plans so a reader never takes it for a
    plan-specific utterance."""
    if standing_quote:
        return (
            f"PM standing direction (applies to all plans, not this plan "
            f'specifically): "{standing_quote}" (source: {source}); '
            f"authorized by delegation: {authority}"
        )
    return f"authorized by delegation: {authority} (source: {source})"


def _delegation_args_refusal(
    verb: str, authority: str, source: str, standing_quote: Optional[str]
) -> Optional[str]:
    """The refusal message for a malformed delegation triple, else None."""
    for label, value in (("--authorized-by-delegation", authority), ("--delegation-source", source)):
        if not value or not value.strip():
            return f"refusing to {verb}: {label} must not be empty"
    if standing_quote is not None and not standing_quote.strip():
        return f"refusing to {verb}: --standing-direction-quote must not be empty"
    for value in (authority, source, standing_quote or ""):
        if any(ch in value for ch in (chr(10), chr(13))):
            return (
                f"refusing to {verb}: a real line break cannot be held by a "
                "single-line frontmatter field -- pass each value as one line"
            )
    return None


def stamp_delegation_authorization(
    plan_path: str,
    authority: str,
    source: str,
    *,
    standing_quote: Optional[str] = None,
    at: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """Mint execution authorization recorded as a PM standing direction or a
    Group EM delegation, where no typed command or plan-specific utterance
    exists to record.

    Records the sizing arm's fields and body-sha/approved semantics: `by` is
    `PM`, the note is appended, and the quote (if any) lives only inside the
    note, never as an utterance or pm_quote. Refuses (EXIT_USAGE) an empty or
    whitespace *authority* or *source*, an empty/whitespace *standing_quote*,
    and any value carrying a real line break.
    """
    refusal = _delegation_args_refusal("mint", authority, source, standing_quote)
    if refusal is not None:
        return EXIT_USAGE, {"error": refusal}

    root = repo_root or resolve_repo_root()
    if root is None:
        return EXIT_BUSINESS_FAIL, {"error": "could not resolve a git worktree root"}

    live_path = Path(plan_path) if Path(plan_path).is_absolute() else root / plan_path
    if not live_path.is_file():
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: not found"}
    text = live_path.read_text(encoding="utf-8", errors="replace")
    split = split_frontmatter(text)
    if split is None:
        return EXIT_BUSINESS_FAIL, {"error": f"{plan_path}: no parseable frontmatter"}

    from coordinator_core.frontmatter.primitives import APPROVED_BODY_CHANGED, check_approved_body

    approved_state, approved_msg = check_approved_body(text)
    if approved_state == APPROVED_BODY_CHANGED:
        return EXIT_BUSINESS_FAIL, {"error": f"refusing to mint: {plan_path}: {approved_msg}"}

    note = _compose_delegation_note(authority.strip(), source.strip(), standing_quote)
    fm = split.fm_text
    sha = _canonical_body_sha(text, root)
    unchanged = read_fm_field_unquoted(fm, "execution_authorized_sha") == sha
    existing_at = read_fm_field_unquoted(fm, "execution_authorized_at")
    existing_note = _current_note_text(
        fm, read_fm_block_scalar(fm, "execution_authorized_note")
    ) or ""
    if unchanged and existing_note.endswith(note):
        return EXIT_OK, {
            "applied": False,
            "sha": sha,
            "note": note,
            "message": f"{plan_path} is already authorized by this delegation against unchanged plan content -- no-op",
        }

    # `by` names the delegate, never "PM": the PM did not act on this plan.
    exit_code, result = stamp_execution_authorization(
        plan_path,
        authority.strip(),
        note,
        at=at or (existing_at if unchanged and existing_at else None),
        repo_root=root,
        append_note=True,
        fresh_authorization=True,
    )
    if exit_code == EXIT_OK:
        result["note"] = note
    return exit_code, result


def _fire_stamp_reviewed(plan_path: str) -> None:
    """Fire ``stamp-reviewed`` (``coordinator_core.ops.plan_status_transition``)
    as a SEPARATE lock and commit, after this module's own exec-auth stamp
    write has already returned `EXIT_OK` -- same shape as
    `_fire_stamp_approved`, but hooked ONLY at the `stamp` CLI verb (the
    `/review` cross-reference exit), never at `authorize-invocation`.

    Placement is deliberate, not incidental (docs/plans/2026-08-20-the-
    rungs-get-writers.md, C5): `authorize-invocation` is `/execute-plan`'s
    PM-invocation mint and reaches this binary for a plan that may never
    have been reviewed at all. Firing `stamp-reviewed` from there would
    write `reviewed` onto a never-reviewed plan -- a new status lie. The
    `stamp` verb, by construction, only runs once `/review`'s cross-
    reference exit has actually happened, so it is the only call site
    entitled to claim the plan was reviewed.

    The flip is unconditional on integration having happened (the `stamp`
    verb having been reached at all) -- NOT on the verdict. A BLOCKED
    review that was never integrated never reaches the `stamp` verb, so
    there is no verdict branch to write here.

    A `stamp-reviewed` failure is reported to stderr but never turns this
    op's own exit code non-zero -- same additive-side-effect contract as
    `_fire_stamp_approved`.
    """
    import sys

    from coordinator_core.ops import plan_status_transition

    rc = plan_status_transition.main(["stamp-reviewed", "--plan", plan_path])
    if rc != 0:
        print(
            f"review-exec-auth-stamp: stamp-reviewed rung advance failed for "
            f"{plan_path} (exit {rc}) -- the exec-auth stamp itself still landed",
            file=sys.stderr,
        )


def _fire_stamp_approved(plan_path: str, result: Optional[dict] = None) -> None:
    """Fire ``stamp-approved`` (``coordinator_core.ops.plan_status_transition``)
    as a SEPARATE lock and commit, after this module's own exec-auth stamp
    write has already returned `EXIT_OK` (AC8/AC9) -- never composed into
    the same `locked_rmw` transaction as the four-field write above. This
    module's own negative-spec ("Does NOT git-commit. Frontmatter mutation
    only, via `locked_rmw`") stays true of that write; `stamp-approved` owns
    its own lock and its own commit end-to-end, via the completed native
    port (`coordinator_core.ops.plan_status_transition.main`), the same
    in-process call shape `cs_stamp_plan_implemented`
    (`coordinator_core.archive_stamp`) already uses for its own rung verb.

    Hooked at the CLI-verb layer -- `main()`'s `stamp` verb and
    `_main_authorize_invocation` -- not inside the mint
    (`stamp_execution_authorization`): the mint cannot discriminate which
    caller reached it, so hooking there would reach BOTH auth paths with no
    opt-out. The CLI-verb layer is a placement decision (docs/plans/2026-08-
    20-the-rungs-get-writers.md, C3), not a free choice: `stamp-approved`
    fires from BOTH `stamp` and `authorize-invocation`, on purpose --
    `approved` already means "authorized to execute" to its only live
    consumer (`_PLAN_ROUTABLE_STATUSES`, which sits behind the auth stamp),
    so letting both paths reach it tells the truth about what the rung is
    for. The accepted cost: a direct in-process caller of either mint
    function (`stamp_execution_authorization` / `stamp_invocation_
    authorization`) never flips the rung -- only the CLI verbs do,
    matching this codebase's production call sites.

    A `stamp-approved` failure is reported to stderr but never turns this
    op's own exit code non-zero: the exec-auth stamp already landed and
    returned `EXIT_OK`, and this rung-advance is an additive side effect of
    that success, not a precondition for it. A failure is also named in the
    caller's JSON ``result`` (``rung_advance: failed``) when one is passed, so a
    ready path cannot end unstamped in silence.
    """
    import sys

    from coordinator_core.ops import plan_status_transition

    rc = plan_status_transition.main(["stamp-approved", "--plan", plan_path])
    if rc != 0:
        if result is not None:
            result["rung_advance"] = "failed"
        print(
            f"review-exec-auth-stamp: stamp-approved rung advance failed for "
            f"{plan_path} (exit {rc}) -- the exec-auth stamp itself still landed",
            file=sys.stderr,
        )


def _commit_own_write(plan_path: str, result: dict) -> None:
    """Commit the plan path scoped to that one path, after a landed
    `authorize-invocation` mint and BEFORE `_fire_stamp_approved`, so the
    four-field write is never left uncommitted. First-commits the plan when it
    is absent from HEAD.

    The mint returns no text, so the committed bytes are the on-disk text read
    back here; they are committed only if their body hash still equals the
    mint's `result["sha"]` (a body edited in between is not absorbed).

    A no-op mint (`applied` false) commits nothing. A failure is named in
    *result* (`own_write_commit: failed`) and on stderr; it never changes the
    caller's exit code. Only the body hash is checked, so a frontmatter edit
    landing between the mint and this read is committed with the stamp.
    """
    import sys

    from coordinator_core.ops import plan_status_transition as pst

    if not result.get("applied"):
        return

    def _fail(why: str) -> None:
        result["own_write_commit"] = "failed"
        print(
            f"review-exec-auth-stamp: committing the stamp write for {plan_path} "
            f"failed ({why}) -- the exec-auth stamp itself still landed",
            file=sys.stderr,
        )

    given = Path(plan_path)
    root = resolve_repo_root(given.parent if given.is_absolute() else None)
    if root is None:
        return _fail("could not resolve a git worktree root")
    live = given if given.is_absolute() else root / plan_path
    relpath, err = pst._relpath_for_commit(live, root)
    if relpath is None:
        return _fail(err or "unresolvable path")
    if not pst._head_resolves(root):
        return _fail("HEAD does not resolve")
    try:
        text = live.read_text(encoding="utf-8")
    except OSError as exc:
        return _fail(f"could not read ({exc})")
    if canonical_body_sha(text) != result.get("sha"):
        return _fail("plan body changed after the stamp")
    split = split_frontmatter(text)
    deliverable_id = read_fm_field_unquoted(split.fm_text, "deliverable_id") if split else None
    commit = pst._commit_plan_flip(
        root,
        relpath,
        f"review-exec-auth-stamp: authorize-invocation stamp on {relpath}\n",
        text,
        deliverable_id,
        new_file=not pst._plan_tracked_in_head(root, relpath),
    )
    if not commit.ok:
        _fail((commit.stderr or "").strip()[:200])


USAGE = (
    "usage: review-exec-auth-stamp stamp <plan-path> --by <who> "
    "(--note <note> | --append-note <text> | --supersede-note <text>) [--at <YYYY-MM-DD>]\n"
    "       review-exec-auth-stamp authorize-invocation <plan-path> "
    "(--typed-command </command> [--utterance <PM's verbatim words>] | "
    "--authorized-by-sizing <repo-relative sizing path> | "
    "--authorized-by-delegation <authority> --delegation-source <ref> "
    "[--standing-direction-quote <PM's verbatim words>]) [--at <YYYY-MM-DD>]\n"
    "       review-exec-auth-stamp mark-reviewed <plan-path>\n"
    "       review-exec-auth-stamp restamp <plan-path> --by <witness> "
    "--reason <one line> [--at <YYYY-MM-DD>] "
    "[--authorized-by-delegation <authority> --delegation-source <ref> "
    "[--standing-direction-quote <PM verbatim words>]]"
)


def _main_restamp(rest: list[str]) -> int:
    """`restamp <plan-path> --by <witness> --reason <one line> [--at
    <YYYY-MM-DD>]` -- the non-PM correction verb (see
    `restamp_execution_authorization`). Fires no rung."""
    import json
    import sys

    if not rest or rest[0].startswith("--"):
        print("review-exec-auth-stamp: missing required <plan-path>", file=sys.stderr)
        return EXIT_USAGE
    plan_path = rest[0]

    by: Optional[str] = None
    reason: Optional[str] = None
    at: Optional[str] = None
    delegation: Optional[str] = None
    delegation_source: Optional[str] = None
    standing_quote: Optional[str] = None
    i = 1
    while i < len(rest):
        arg = rest[i]
        if arg == "--by" and i + 1 < len(rest):
            by = rest[i + 1]
            i += 2
        elif arg == "--reason" and i + 1 < len(rest):
            reason = rest[i + 1]
            i += 2
        elif arg == "--at" and i + 1 < len(rest):
            at = rest[i + 1]
            i += 2
        elif arg == "--authorized-by-delegation" and i + 1 < len(rest):
            delegation = rest[i + 1]
            i += 2
        elif arg == "--delegation-source" and i + 1 < len(rest):
            delegation_source = rest[i + 1]
            i += 2
        elif arg == "--standing-direction-quote" and i + 1 < len(rest):
            standing_quote = rest[i + 1]
            i += 2
        else:
            print(f"review-exec-auth-stamp: unrecognized argument: {arg}", file=sys.stderr)
            return EXIT_USAGE

    if (delegation is None) != (delegation_source is None) or (
        standing_quote is not None and delegation is None
    ):
        print(
            "review-exec-auth-stamp: --authorized-by-delegation and --delegation-source "
            "are required together (--standing-direction-quote needs both)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if by is None or reason is None:
        print(
            "review-exec-auth-stamp: --by and --reason are required",
            file=sys.stderr,
        )
        return EXIT_USAGE

    exit_code, result = restamp_execution_authorization(
        plan_path,
        by,
        reason,
        at=at,
        delegation=delegation,
        delegation_source=delegation_source,
        standing_quote=standing_quote,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return exit_code


def _main_mark_reviewed(rest: list[str]) -> int:
    """`mark-reviewed <plan-path>` -- the review-integration rung verb: flips
    the plan `draft -> reviewed` and NOTHING else.

    Exists because `reviewed` is a real transitory state a plan occupies
    between review-integration completion and the PM being asked about
    execution (coordinator-content-repo `coordinator/docs/wiki/coordinator-tripwires/
    plan-status-ladder.md`: `reviewed` is earned when *"review integration
    completes"*). Before this verb the only producer of that rung was
    `_fire_stamp_reviewed` on the `stamp` verb, which runs at PM
    EXECUTION-approval and is superseded by `_fire_stamp_approved` in the
    same invocation -- so no plan was ever observed at `reviewed`, and a
    fully reviewed-and-integrated plan awaiting the PM read `draft`,
    indistinguishable from one nobody had looked at (coordinator-content-repo memo
    2026-08-27-coordinator-content-repo-em-stamp-reviewed-bound-to-approval-ceremony).

    Divergence from `_fire_stamp_reviewed`'s additive-side-effect contract,
    deliberate: the rung advance IS this verb's whole job, not a side effect
    of a stamp that already landed, so a rung failure IS this verb's exit
    code. It never fails open.

    The `stamp` verb keeps its own `_fire_stamp_reviewed` fire: once this
    earlier verb has run, that one is an at-or-past rc-0 no-op
    (`plan_status_transition._stamp_rung`, AC4), and it stays the only
    producer for a `/review` that never reached `mark-reviewed`.

    Writes no `execution_authorized_*` field: authorization is the PM's act
    at the `stamp` verb, and a reviewed plan is explicitly NOT an authorized
    one.
    """
    import sys

    from coordinator_core.ops import plan_status_transition

    if not rest or rest[0].startswith("--"):
        print("review-exec-auth-stamp: missing required <plan-path>", file=sys.stderr)
        return EXIT_USAGE
    plan_path = rest[0]
    if len(rest) > 1:
        print(
            f"review-exec-auth-stamp: unrecognized argument: {rest[1]}",
            file=sys.stderr,
        )
        return EXIT_USAGE

    # `plan_status_transition.main` only ever returns 0 or 1 (verified by
    # reading every `return` in `main`/`_stamp_rung`/`_stamp_reviewed` --
    # There
    # is no callee-side usage code to pass through, so the two-way outcome
    # space below is honest rather than implying a distinction the callee
    # does not make.
    rc = plan_status_transition.main(["stamp-reviewed", "--plan", plan_path])
    return EXIT_OK if rc == 0 else EXIT_BUSINESS_FAIL


_SESSION_ID_ENV_VARS = ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


def _autonomous_session_active(env: Optional[Any] = None) -> bool:
    """True when the invoking session (session-id env var) has an
    autonomous-run sentinel file. Env lookup plus stat; no spawn. An
    unresolvable session id reads as not autonomous."""
    import os

    from coordinator_core.session.autonomous_sentinel import sentinel_read_path

    env = os.environ if env is None else env
    for var in _SESSION_ID_ENV_VARS:
        sid = env.get(var)
        if sid:
            path = sentinel_read_path(sid)
            return path is not None and path.is_file()
    return False


def _main_authorize_invocation(rest: list[str]) -> int:
    """`authorize-invocation <plan-path> --utterance <text> --typed-command
    </cmd> [--at <YYYY-MM-DD>]` — the PM-invocation mint (see
    `stamp_invocation_authorization`). `--by` is deliberately NOT an
    argument: this verb only ever writes `PM`."""
    import json
    import sys

    if not rest or rest[0].startswith("--"):
        print("review-exec-auth-stamp: missing required <plan-path>", file=sys.stderr)
        return EXIT_USAGE
    plan_path = rest[0]

    utterance: Optional[str] = None
    typed_command: Optional[str] = None
    sizing_path: Optional[str] = None
    delegation: Optional[str] = None
    delegation_source: Optional[str] = None
    standing_quote: Optional[str] = None
    at: Optional[str] = None
    i = 1
    while i < len(rest):
        arg = rest[i]
        if arg == "--utterance" and i + 1 < len(rest):
            utterance = rest[i + 1]
            i += 2
        elif arg == "--typed-command" and i + 1 < len(rest):
            typed_command = rest[i + 1]
            i += 2
        elif arg == "--authorized-by-sizing" and i + 1 < len(rest):
            sizing_path = rest[i + 1]
            i += 2
        elif arg == "--authorized-by-delegation" and i + 1 < len(rest):
            delegation = rest[i + 1]
            i += 2
        elif arg == "--delegation-source" and i + 1 < len(rest):
            delegation_source = rest[i + 1]
            i += 2
        elif arg == "--standing-direction-quote" and i + 1 < len(rest):
            standing_quote = rest[i + 1]
            i += 2
        elif arg == "--at" and i + 1 < len(rest):
            at = rest[i + 1]
            i += 2
        else:
            print(f"review-exec-auth-stamp: unrecognized argument: {arg}", file=sys.stderr)
            return EXIT_USAGE

    if delegation is not None or delegation_source is not None or standing_quote is not None:
        if delegation is None or delegation_source is None:
            print(
                "review-exec-auth-stamp: --authorized-by-delegation and --delegation-source "
                "are required together (--standing-direction-quote needs both)",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if typed_command is not None or utterance is not None or sizing_path is not None:
            print(
                "review-exec-auth-stamp: --authorized-by-delegation is mutually exclusive "
                "with --typed-command, --utterance and --authorized-by-sizing",
                file=sys.stderr,
            )
            return EXIT_USAGE
        exit_code, result = stamp_delegation_authorization(
            plan_path, delegation, delegation_source, standing_quote=standing_quote, at=at
        )
        if exit_code == EXIT_OK:
            _commit_own_write(plan_path, result)
            _fire_stamp_approved(plan_path, result)
        print(json.dumps(result, indent=2, sort_keys=True))
        return exit_code

    if sizing_path is not None:
        if typed_command is not None or utterance is not None:
            print(
                "review-exec-auth-stamp: --authorized-by-sizing is mutually exclusive "
                "with --typed-command and --utterance",
                file=sys.stderr,
            )
            return EXIT_USAGE
        exit_code, result = stamp_sizing_authorization(plan_path, sizing_path, at=at)
        if exit_code == EXIT_OK:
            _commit_own_write(plan_path, result)
            _fire_stamp_approved(plan_path, result)
        print(json.dumps(result, indent=2, sort_keys=True))
        return exit_code

    # `--utterance` is deliberately optional: a bare `/execute-plan` with no
    # accompanying words is still a PM act, and the mint records it as one.
    if typed_command is None:
        print(
            "review-exec-auth-stamp: --typed-command is required",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if _autonomous_session_active():
        print(
            "review-exec-auth-stamp: refusing --typed-command: this session is autonomous, "
            "so the command was not a PM act; use --authorized-by-delegation <authority> "
            "--delegation-source <ref>",
            file=sys.stderr,
        )
        return EXIT_USAGE

    exit_code, result = stamp_invocation_authorization(
        plan_path, utterance, typed_command, at=at
    )
    if exit_code == EXIT_OK:
        _commit_own_write(plan_path, result)
        _fire_stamp_approved(plan_path, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return exit_code


def main(argv: list[str]) -> int:
    """`review-exec-auth-stamp stamp <plan-path> --by <who> (--note <note> | --append-note <text>) [--at <date>]`

    `--note` replaces `execution_authorized_note` outright (the long-standing
    default -- unchanged, so no existing caller's behaviour shifts).
    `--append-note` instead appends its text to whatever the field already
    holds (see `stamp_execution_authorization`'s `append_note` docstring).
    The two are mutually exclusive.

    `authorize-invocation` is the second verb: the PM-invocation mint, which
    supplies its own `by`/`note` and delegates to the same single stamping
    surface -- see `_main_authorize_invocation`.

    `mark-reviewed` is the third verb: the review-integration rung advance,
    which writes no authorization field at all -- see `_main_mark_reviewed`.
    """
    import json
    import sys

    if argv[:1] and argv[0] in ("--help", "-h"):
        print(USAGE)
        return EXIT_OK

    if argv[:1] and argv[0] == "authorize-invocation":
        return _main_authorize_invocation(argv[1:])

    if argv[:1] and argv[0] == "mark-reviewed":
        return _main_mark_reviewed(argv[1:])

    if argv[:1] and argv[0] == "restamp":
        return _main_restamp(argv[1:])

    if not argv or argv[0] != "stamp":
        print(USAGE, file=sys.stderr)
        return EXIT_USAGE

    rest = argv[1:]
    if not rest or rest[0].startswith("--"):
        print("review-exec-auth-stamp: missing required <plan-path>", file=sys.stderr)
        return EXIT_USAGE
    plan_path = rest[0]

    by: Optional[str] = None
    note: Optional[str] = None
    append_note_text: Optional[str] = None
    supersede_text: Optional[str] = None
    at: Optional[str] = None
    i = 1
    while i < len(rest):
        arg = rest[i]
        if arg == "--by" and i + 1 < len(rest):
            by = rest[i + 1]
            i += 2
        elif arg == "--note" and i + 1 < len(rest):
            note = rest[i + 1]
            i += 2
        elif arg == "--append-note" and i + 1 < len(rest):
            append_note_text = rest[i + 1]
            i += 2
        elif arg == "--supersede-note" and i + 1 < len(rest):
            supersede_text = rest[i + 1]
            i += 2
        elif arg == "--at" and i + 1 < len(rest):
            at = rest[i + 1]
            i += 2
        else:
            print(f"review-exec-auth-stamp: unrecognized argument: {arg}", file=sys.stderr)
            return EXIT_USAGE

    if sum(v is not None for v in (note, append_note_text, supersede_text)) > 1:
        print(
            "review-exec-auth-stamp: --note, --append-note and --supersede-note are mutually exclusive",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        refuse_newline_argv(
            supersede_text,
            flag_name="--supersede-note",
            remedy="express the superseding text as a single line.",
        )
        refuse_newline_argv(
            note,
            flag_name="--note",
            remedy=(
                "a real line break here would be truncated by a .cmd "
                "forwarder before it reaches this stamp; there is no "
                "--note-file leg (the field's own PM-verbatim block-scalar "
                "shape is written another way -- see this module's "
                "docstring), so express the note as a single line."
            ),
        )
        refuse_newline_argv(
            append_note_text,
            flag_name="--append-note",
            remedy=(
                "a real line break here would be truncated by a .cmd "
                "forwarder before it reaches this stamp; there is no "
                "--append-note-file leg, so express the appended text as a "
                "single line."
            ),
        )
    except ArgvFidelityError as exc:
        print(f"review-exec-auth-stamp: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if by is None or (note is None and append_note_text is None and supersede_text is None):
        print(
            "review-exec-auth-stamp: --by and one of --note/--append-note/--supersede-note are required",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if supersede_text is not None and not supersede_text.strip():
        print("review-exec-auth-stamp: --supersede-note must not be empty", file=sys.stderr)
        return EXIT_USAGE

    append_note = append_note_text is not None
    note_value = next(v for v in (append_note_text, supersede_text, note) if v is not None)

    exit_code, result = stamp_execution_authorization(
        plan_path,
        by,
        note_value,
        at=at,
        append_note=append_note,
        supersede_note=supersede_text is not None,
    )
    if exit_code == EXIT_OK:
        _fire_stamp_reviewed(plan_path)
        _fire_stamp_approved(plan_path, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return exit_code
