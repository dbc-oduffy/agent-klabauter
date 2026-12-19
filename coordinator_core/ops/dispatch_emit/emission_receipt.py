"""coordinator_core.ops.dispatch_emit.emission_receipt -- the emission receipt's path, digest and
writer, and the review-input loader every emit route shares.

A leaf on purpose: `reverify_delivery` writes the same receipt and loads the same review
inputs, and importing them from `op` would put `op`'s whole import closure behind every importer
of `reverify_delivery` (`review_stamp`, `review_mint.share_stages`).
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.frontmatter.primitives import canonical_body_sha
from coordinator_core.ops.review_mint import op as review_mint_op
from coordinator_core.ops.review_mint.roster import RosterFragmentError, require_emit_route
from coordinator_core.session.core import resolve_session_id

# Generator-provenance: writes the receipt beside a caller-supplied, path-guarded script path --
# no fixed target, purely caller-named (same disposition as dispatch_emit/op.py).
GENERATES = []


#: `(loader identities, file stats)` -> `(fragment, stage_schemas)` of the last parse.
_REVIEW_INPUTS_MEMO: dict = {}


def _review_inputs_key() -> Optional[tuple]:
    """The memo key of the two review input files, None when either cannot be statted (the loaders then decide)."""
    try:
        root = review_mint_op._doe_content_root()
        stats = []
        for rel in (review_mint_op._REVIEW_ROSTER_FRAGMENT_RELPATH, review_mint_op._REVIEW_STAGE_SCHEMA_RELPATH):
            st = (root / rel).stat()
            stats.append((str(root / rel), st.st_mtime_ns, st.st_size))
        return (review_mint_op.load_fragment, review_mint_op.load_stage_schemas, *stats)
    except (OSError, ValueError):
        return None


def _load_review_inputs(route: str) -> tuple:
    """Return ``(fragment, stage_schemas)`` for ``route``; raise
    ``NoReviewStageError`` when either input is unloadable or the fragment's
    ``required_for_emit`` omits the route.

    The two JSON files parse once per `(mtime_ns, size)`; each call gets its own copies."""
    import copy

    from coordinator_core.ops.dispatch_emit.emit import NoReviewStageError

    key = _review_inputs_key()
    cached = _REVIEW_INPUTS_MEMO.get(key) if key is not None else None
    if cached is not None:
        fragment, stage_schemas = copy.deepcopy(cached)
    else:
        try:
            fragment = review_mint_op.load_fragment()
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise NoReviewStageError(f"review roster fragment unloadable ({exc})") from exc
        try:
            stage_schemas = review_mint_op.load_stage_schemas()
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise NoReviewStageError(str(exc)) from exc
        if key is not None:
            _REVIEW_INPUTS_MEMO.clear()
            _REVIEW_INPUTS_MEMO[key] = copy.deepcopy((fragment, stage_schemas))
    try:
        require_emit_route(fragment, route)
    except RosterFragmentError as exc:
        raise NoReviewStageError(str(exc)) from exc
    return fragment, stage_schemas


def emission_receipt_path(guarded_script_path: Path) -> Path:
    """The provenance sidecar's path for an ALREADY-GUARDED script path.

    ``<script>.mjs`` -> ``<script>.mjs.emitted.json``, beside the script: the
    script's own path is the only key the emitter and the fire-leg verifier
    share, so a registry keyed on it would be a second thing to keep in step
    with a file that already exists. Same rule as coordinator-content-repo's
    ``emit-dispatch-workflow.py :: emission_receipt_path`` — the two producers
    must agree on where the sidecar lands, not just on what is in it.

    Negative-spec:
      - Does NOT accept the caller's raw ``output_path``. The argument is the
        value ``contained_path`` returned; ``with_name`` on an unguarded input
        would place a write outside ``target_root``, which is the escape the
        guard exists to stop.
      - Does NOT create directories or probe the tree — pure path arithmetic.
    """
    return guarded_script_path.with_name(guarded_script_path.name + ".emitted.json")


def _script_sha256(guarded_script_path: Path) -> str:
    """Digest of the script's RAW BYTES as they landed on disk.

    Negative-spec: NEVER ``read_text()``. Universal-newline decoding collapses
    a CRLF ``.mjs`` to LF, so a text-mode digest disagrees with the verifier on
    a file nobody edited. The DoE-side consumer hashes ``read_bytes()``
    (``emit-dispatch-workflow.py :: script_sha256``); anything writing a
    receipt has to hash the same way or it writes a digest that reads as
    tampering.
    """
    return hashlib.sha256(guarded_script_path.read_bytes()).hexdigest()


def _landing_marker_lines(script_bytes: bytes) -> list:
    """The script's commit-request and ask-manifest marker lines, verbatim and in order.

    Negative-spec: imports both prefixes lazily; this module is a leaf and must not load
    ``commit_request`` or ``ask_contract`` at import.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX

    prefixes = (MARKER_PREFIX, ASK_MANIFEST_MARKER)
    text = script_bytes.decode("utf-8", errors="replace")
    return [ln for ln in text.splitlines() if ln.startswith(prefixes)]


def _read_receipt(guarded_script_path: Path) -> Optional[dict]:
    try:
        data = json.loads(emission_receipt_path(guarded_script_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_script_admission(repo_root: Path, script_path: str) -> tuple[Path, object] | None:
    """Return a repo-contained script and its fire stamp, if any."""
    from coordinator_core.ops._path_guard import contained_path

    script = (repo_root / script_path).resolve()
    if contained_path(emission_receipt_path(script), [repo_root]) is None:
        return None
    return script, (_read_receipt(script) or {}).get("fire")


def receipt_landing_text(guarded_script_path: Path) -> Optional[str]:
    """The receipt's ``landing_markers`` joined by newlines, or ``None`` when the receipt is
    absent, unreadable, or carries no non-empty marker list."""
    receipt = _read_receipt(guarded_script_path)
    markers = receipt.get("landing_markers") if receipt else None
    if not isinstance(markers, list) or not markers:
        return None
    return "\n".join(str(m) for m in markers)


def receipt_unlanded(guarded_script_path: Path) -> bool:
    """True when a readable receipt exists and carries no ``landed`` stamp."""
    receipt = _read_receipt(guarded_script_path)
    return receipt is not None and not receipt.get("landed")


def stamp_landed(guarded_script_path: Path, sha: str) -> None:
    """Rewrite the receipt whole with ``landed: {sha, at}``. Best-effort: narrates on OSError,
    never raises, and does nothing when the receipt is absent."""
    receipt = _read_receipt(guarded_script_path)
    if receipt is None:
        return
    receipt["landed"] = {"sha": sha, "at": datetime.now().isoformat(timespec="seconds")}
    receipt_path = emission_receipt_path(guarded_script_path)
    try:
        receipt_path.write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    except (OSError, TypeError, ValueError) as exc:
        print(
            f"dispatch.emit: could not stamp {receipt_path} landed ({exc}).",
            file=sys.stderr,
        )


def _receipt_session_id(params: dict) -> str:
    """Who to record as the emitter: the caller's claim, or the fleet-canonical
    resolution, or "".

    Precedence: an explicit ``session_id`` param, then
    ``coordinator_core.session.core.resolve_session_id`` — the fleet's ONE
    session-identity resolver, which is the bound per-request identity
    ContextVar, then ``COORDINATOR_SESSION_ID``, then ``CLAUDE_SESSION_ID``,
    then ``CLAUDE_CODE_SESSION_ID``, then "".

    Reusing that resolver rather than reading an env var here is the whole
    point: a narrow read is what produced the bug this function exists to fix.
    A receipt written from a ``CLAUDE_SESSION_ID``-only read carried
    ``"session_id": ""`` on a host where ``CLAUDE_CODE_SESSION_ID`` was the
    populated tier (measured 2026-09-17, this container), and the fire gate
    then REFUSED the emission — "its receipt names session ; this session is
    7f8efcbc". Any fourth private copy of the ladder re-opens exactly that
    hole the next time a tier is added.

    Negative-spec:
      - Does NOT invent, mint, derive or uuid-generate an id. A phantom session
        id in a provenance record is worse than an absent one: it attributes an
        emission to a session that never ran, which is the false attribution
        the receipt exists to prevent. All tiers unset yields "", and the
        receipt says so honestly.
      - Does NOT re-derive the tier list. ``SESSION_ENV_PRECEDENCE`` lives in
        ``session.core`` and is read through ``resolve_session_id``, never
        copied.
    """
    claimed = params.get("session_id")
    if claimed:
        return str(claimed)
    return resolve_session_id() or ""


def _plan_body_provenance(plan_path: Optional[str]) -> dict:
    """``{"plan_body_sha", "plan_relpath"}`` for a readable plan inside a git checkout, else ``{}``.

    ``plan_body_sha`` is ``canonical_body_sha`` of the plan text (newline-normalised, frontmatter
    excluded); ``plan_relpath`` is the plan's POSIX path relative to the nearest ancestor holding
    ``.git``. A fire-time reader re-hashes ``<repo root>/<plan_relpath>`` and compares.

    Negative-spec:
      - Does NOT spawn: the root is a parent walk, not ``git rev-parse``.
      - Does NOT record an absolute path, nor a sha without its path: either missing yields
        ``{}`` so a reader treats the receipt as legacy and fails open.
    """
    if not plan_path:
        return {}
    try:
        resolved = Path(plan_path).resolve()
        root = next((p for p in resolved.parents if (p / ".git").exists()), None)
        if root is None:
            return {}
        sha = canonical_body_sha(resolved.read_text(encoding="utf-8"))
        rel = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return {}
    if sha is None:
        return {}
    return {"plan_body_sha": sha, "plan_relpath": rel}


def _emitting_host() -> Optional[str]:
    """The host kind of the emitting caller (``claude``, ``codex`` ...) on a positive signal, else None. Never raises."""
    try:
        from coordinator_core.ops.workflow_fire import native_route
        from coordinator_core.session.caller_env import effective_caller_env

        return native_route.resolve(effective_caller_env()).host
    except Exception:  # noqa: BLE001 - an unresolved host records nothing
        return None


def _write_emission_receipt(
    guarded_script_path: Path,
    plan_path: Optional[str],
    params: dict,
    extras: Optional[dict] = None,
    sha256: Optional[str] = None,
    script_bytes: Optional[bytes] = None,
) -> Optional[str]:
    """Write the provenance sidecar. Best-effort: never fails the emit.

    The script is the deliverable; the receipt is evidence ABOUT it. An
    unwritable receipt location (read-only directory, a directory sitting where
    the sidecar goes, a full disk) must return the same successful verdict as
    before this op wrote receipts at all — losing the evidence is a degradation,
    losing the emission is a regression. The failure is narrated on stderr and
    surfaced as a ``None`` ``receipt`` key in the reply, so it is visible rather
    than silent.

    ``plan_path`` is ``None`` on the queue route -- ``"plan"`` is then written
    as ``null``, and ``extras`` (``queue_emit.QueueEmission.receipt_extras``)
    is merged in under the same serialisation, never a forked one (module
    docstring § The receipt is a property of emitting).

    ``sha256``, when supplied, is used verbatim instead of a second
    ``_script_sha256`` call -- the caller (``_dispatch_emit``) already
    computed it once for its own reply (``"sha256"`` key, the digest a
    ``--fire``/``workflow.fire`` caller checks against before firing) and
    passes that same value through rather than reading the file twice.
    ``None`` (every pre-existing caller) computes it here, unchanged from
    before this parameter existed.

    ``script_bytes``, when supplied, are the exact bytes the caller just wrote to the
    script: the receipt reads nothing back (a read is a charged round trip on a slow
    disk), and the digest is taken over them unless ``sha256`` names it.

    Returns the receipt path as a string, or ``None`` if it could not be
    written.

    Negative-spec:
      - Does NOT re-raise. Every ``OSError`` (and an unserialisable value) is
        swallowed after narration.
      - Does NOT mutate the script, and reads it once for ``landing_markers``
        (plus the digest's own read when the caller supplied no ``sha256``). On a ``force`` overwrite
        the sidecar is rewritten whole, so its ``sha256`` names the bytes now on
        disk rather than a superseded emission's, and a prior ``landed`` stamp
        is dropped.
      - Does NOT let ``extras`` shadow ``landing_markers`` or ``landed``;
        ``landing_markers`` is always the script's own, and ``landed`` is only
        ever written by ``stamp_landed``.
    """
    receipt_path = emission_receipt_path(guarded_script_path)
    try:
        if script_bytes is None:
            script_bytes = guarded_script_path.read_bytes()
            if sha256 is None:
                sha256 = _script_sha256(guarded_script_path)
        elif sha256 is None:
            sha256 = hashlib.sha256(script_bytes).hexdigest()
        receipt = {
            "sha256": sha256,
            "session_id": _receipt_session_id(params),
            "emitted_at": datetime.now().isoformat(timespec="seconds"),
            "plan": Path(plan_path).name if plan_path else None,
        }
        receipt.update(_plan_body_provenance(plan_path))
        host = _emitting_host()
        if host:
            receipt["emit_host"] = host
        if extras:
            receipt.update(extras)
        receipt.pop("landed", None)
        receipt["landing_markers"] = _landing_marker_lines(script_bytes)
        atomic_write_bytes(
            receipt_path,
            (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
    except (OSError, TypeError, ValueError) as exc:
        print(
            f"dispatch.emit: wrote {guarded_script_path} but could not write its "
            f"provenance receipt {receipt_path} ({exc}). The script stands; it "
            "carries no emission provenance.",
            file=sys.stderr,
        )
        return None
    return str(receipt_path)
