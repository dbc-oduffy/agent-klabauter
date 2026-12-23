"""coordinator_core.hooks.assert_em_role — SessionStart(*) op: asserts EM
identity to the main coordinator session: one identity line, one pointer line
to the role doc, the repo EM-context snippet, and advisory incident/hardware lines.

Arrival note (W4-C10, docs/plans/2026-09-18-doe-holds-no-scripts.md): ported
from coordinator-content-repo `coordinator/hooks/scripts/assert-em-role.py`. This is a
standalone top-level SessionStart registration in DoE's own hooks.json,
deliberately NOT folded into either dispatcher fan-in landed alongside it —
its own docstring records the measured reason (a shared-stdout fan-in
truncated its payload before it reached actual session context in 271 of 279
archived sessions). Composed neither into `sessionstart_dispatch.py` nor
`sessionstart_async_dispatch.py` here either, for the same reason: its
op-level envelope is delivered on its own, not folded into a concatenated
aggregate.

ADAPTATION (class 1): the PLUGIN-root manifest anchor
(`_PLUGIN_ROOT / "snippets"`, previously `Path(__file__).resolve().parents[2]`
under DoE's own `coordinator/hooks/scripts/` tree) is replaced with
`CLAUDE_PLUGIN_ROOT`-anchored resolution — this op's own `__file__` never sits
under the doctrine plugin tree, matching the convention every other displaced-
doctrine-asset arrival in this row uses. The Group EM clause reads the engine's own
`coordinator_core.group_em.nomination.read_authoritative` -- the bin CLI is a
trampoline that exports no record readers.
The REPO-slot manifest entry (`.claude/em-context.md`) and the peer-
contention/session-registry reads are unchanged — both were already
payload-cwd/`CLAUDE_PROJECT_DIR`-anchored, never `__file__`-anchored, in the
source script.

Op contract: `params` reaches this op in either shape a `hooks.*` handler
receives — wrapped as `params["payload"]` by both engine doors, flat by the
cold chain; `_envelope.payload_of` reads both, supplying `cwd` and
`session_id`. Returns
`context_only("SessionStart", <manifest text>)` — the concatenated PLUGIN/REPO
snippet bodies, per-entry error banners, and the bounded peer-contention/
Group-EM lines, matching the source script's raw-stdout emission byte-for-
byte in content (never `no_advisory()`: the source script always writes at
least a leading newline, so this op always returns SOME text).

Negative-spec:
    Does NOT read stdin with a bounded background thread — this op already
    receives its payload as a parsed dict (the JSON-RPC contract), so the
    source script's `_read_stdin(timeout=2.0)` thread-based guard against a
    hanging raw stdin read has no analogue; dropped, not ported.
    Does NOT anchor the manifest under `Path(__file__)` — see ADAPTATION.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C10
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from coordinator_core.hooks._envelope import context_only, payload_of
from coordinator_core.ipc import register_op
from coordinator_core import request_cwd

_ROOT_PLUGIN = "PLUGIN"
_ROOT_REPO = "REPO"

_EM_SNIPPET_MANIFEST = [
    (_ROOT_REPO, ".claude/em-context.md"),
]

_EM_IDENTITY_LINE = "You are the EM for this session.\n"
_ROLE_POINTER_LINE = (
    "EM resources (Unimatrix, engine-ask, role doctrine): docs/wiki/em-resources.md\n"
)

#: See DoE source script's own docstring for the byte-budget derivation this
#: constant is pinned to (coordinator/tests/baselines/em-payload-budget.json,
#: legs.em_context).
_REPO_SNIPPET_SOFT_CAP_BYTES = 815

_INCIDENT_KEY_CAP = 3
_INCIDENT_LINE = (
    "assert-em-role: live incident claim(s) in this repo: {keys} -- discovery "
    "only; session-liveness-cli incident-peers <key> for addresses.\n"
)


_HARDWARE_LINE = "assert-em-role: this box: {hw} -- 'the box is slow' is never a conclusion.\n"


def _incident_claims_line(repo_root) -> str:
    """One advisory line naming live incident-claim keys; "" when none."""
    if repo_root is None:
        return ""
    from coordinator_core.session import incident_claims

    counts: "dict[str, int]" = {}
    for holder in incident_claims.list_peers(str(repo_root)):
        counts[holder.key] = counts.get(holder.key, 0) + 1
    if not counts:
        return ""
    keys = sorted(counts)
    shown = ", ".join(f"{k} ({counts[k]} session(s))" for k in keys[:_INCIDENT_KEY_CAP])
    if len(keys) > _INCIDENT_KEY_CAP:
        shown += f", +{len(keys) - _INCIDENT_KEY_CAP} more"
    return _INCIDENT_LINE.format(keys=shown)


def _hardware_line() -> str:
    """One advisory line naming this box's CPU, cores and RAM; unknown fields omitted, "" when all unknown."""
    from coordinator_core import env_locality

    hw = env_locality.box_hardware()
    bits = []
    if hw.cpu_brand:
        bits.append(hw.cpu_brand)
    if hw.physical_cores or hw.logical_cores:
        phys = hw.physical_cores if hw.physical_cores else "?"
        logi = hw.logical_cores if hw.logical_cores else "?"
        bits.append(f"{phys} physical / {logi} logical cores")
    if hw.ram_bytes:
        bits.append(f"{round(hw.ram_bytes / 2**30)}GB RAM")
    if not bits:
        return ""
    return _HARDWARE_LINE.format(hw=", ".join(bits))


def _consumer_repo_root(payload: dict) -> "Optional[Path]":
    candidates = [os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd")]
    start = None
    for candidate in candidates:
        if candidate:
            try:
                start = Path(candidate).resolve()
            except OSError:
                continue  # unresolvable candidate path; try the next one
            break
    if start is None:
        try:
            start = Path(request_cwd.current()).resolve()
        except OSError:
            return None

    for directory in (start, *start.parents):
        if (directory / ".git").exists():
            return directory
    return start


def _resolve_claude_config_dir() -> "Optional[Path]":
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        try:
            return Path(override).resolve()
        except OSError:
            return None
    home_override = os.environ.get("CLAUDE_HOME")
    try:
        home = Path(home_override).resolve() if home_override else Path.home()
    except OSError:
        return None
    return home / ".claude"


def _gem_display_name(repo_root, session_id: str, nominated_name) -> str:
    name = str(nominated_name or "").strip()
    if name:
        return name
    try:
        watch = json.loads(
            (Path(str(repo_root)) / "state" / "group-em-watch.json").read_text(
                encoding="utf-8"
            )
        )
        if str(watch.get("holder_session_id") or "") == session_id:
            holder_name = str(watch.get("holder_name") or "").strip()
            if holder_name:
                return holder_name
    except Exception:
        pass  # absent/malformed watch file is the cold-start case
    try:
        from coordinator_core.hooks.peer_identity import roster_name

        roster = roster_name(session_id)
        if roster:
            return roster
    except Exception:
        pass  # roster unreadable: fall through to the literal
    return "name unrecorded"


def _exc_reason(exc: Exception) -> str:
    strerror = getattr(exc, "strerror", None)
    if strerror:
        return str(strerror)
    return type(exc).__name__


def _compose_missing_snippet_banner(rel_path: str, exc: Exception, root: str) -> str:
    reason = _exc_reason(exc)
    if root == _ROOT_PLUGIN:
        return (
            f"assert-em-role: {rel_path} MISSING ({reason}) -- EM role not "
            f"fully asserted; restore coordinator/snippets/{rel_path}.\n\n"
        )
    return (
        f"assert-em-role: {rel_path} unreadable ({reason}) -- its content was "
        f"not delivered this session.\n\n"
    )


def _compose_oversize_repo_banner(rel_path: str, byte_len: int) -> str:
    return (
        f"assert-em-role: {rel_path} is {byte_len}B, over its "
        f"{_REPO_SNIPPET_SOFT_CAP_BYTES}B share of the 1,700B ceiling "
        f"(2KB-First Rule, doctrine-channel-purposes.md:175). Delivered "
        f"anyway -- consider a wiki.\n\n"
    )


@register_op("hooks.assert_em_role")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)

    consumer_repo_root = _consumer_repo_root(payload)

    parts: "list[str]" = [_EM_IDENTITY_LINE, _ROLE_POINTER_LINE]
    for root, rel_path in _EM_SNIPPET_MANIFEST:
        if consumer_repo_root is None:
            continue
        snippet_path = consumer_repo_root / rel_path
        if not snippet_path.exists():
            continue

        try:
            snippet_text = snippet_path.read_text(encoding="utf-8")
        except OSError as exc:
            parts.append(_compose_missing_snippet_banner(rel_path, exc, root))
            continue

        if root == _ROOT_REPO and len(snippet_text.encode("utf-8")) > _REPO_SNIPPET_SOFT_CAP_BYTES:
            parts.append(_compose_oversize_repo_banner(rel_path, len(snippet_text.encode("utf-8"))))

        parts.append(snippet_text)
        parts.append("\n")

    try:
        incident_line = _incident_claims_line(consumer_repo_root)
        if incident_line:
            parts.append(incident_line)
    except Exception:
        pass  # advisory text only; a lookup failure must not block SessionStart

    try:
        hardware_line = _hardware_line()
        if hardware_line:
            parts.append(hardware_line)
    except Exception:
        pass  # advisory text only; a hardware read failure must not block SessionStart

    return context_only("SessionStart", "".join(parts))
