"""Fleet-wide memo claim: one compare-and-swap ref on the memo repo's shared remote.

The claim for memo ``<basename>`` is the ref ``refs/coordinator/memo-claims/<basename>``; its tip is a
parentless commit whose tree holds ``claim.json`` {session_id, box_id, at[, justification]}. A claim is
created by an atomic push whose lease expects the ref absent, so exactly one claimant wins. ``claim_sha``
is that commit's oid. Release and takeover are lease-guarded on that oid. A remote that cannot be reached
admits the claim and says so in ``fleet_check``; a reachable remote that definitively rejects the claim push
(a ref policy such as receive.hideRefs) refuses with a typed reason instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from coordinator_core.group_em import box_registry
from coordinator_core.ops.ceremony.git_native import GitResult, _git
from coordinator_core.session import host_session_registry

REF_PREFIX = "refs/coordinator/memo-claims/"
CLAIM_FILE = "claim.json"
_GIT_TIMEOUT = 30.0
_PERFORMED = "performed"


@dataclass(frozen=True)
class FleetClaim:
    """Verdict on one memo's fleet claim.

    ``admitted`` is True when the asking session holds (or may proceed without) the claim; the holder_*
    fields name whoever the ref records. ``fleet_check`` is "performed" or "unavailable (<reason>)".
    ``reason`` names why a refusal happened (empty on an admit). ``created`` is True only when this call
    pushed the claim ref; a re-entrant or unavailable admit leaves it False, so only a creator releases.
    """

    admitted: bool
    holder_sid: str = ""
    holder_box: str = ""
    claim_sha: str = ""
    at: str = ""
    fleet_check: str = _PERFORMED
    reason: str = ""
    justification: str = ""
    created: bool = False


def ref_name(memo_basename: str) -> str:
    """The claim ref for a memo basename; characters git refs reject are folded to ``_``.

    A folded name carries a short hash of the raw basename so distinct basenames never share a ref.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", memo_basename).strip(".") or "_"
    safe = safe.replace("..", "_")
    if safe.endswith(".lock"):
        safe = safe[: -len(".lock")] + "_lock"
    if safe != memo_basename:
        safe += "-" + hashlib.sha1(memo_basename.encode("utf-8")).hexdigest()[:8]
    return REF_PREFIX + safe


def _run(args, repo_root, *, env=None, input_data=None) -> GitResult:
    return _git(args, cwd=repo_root, timeout=_GIT_TIMEOUT, env=env, input_data=input_data)


def _remote_for(repo_root) -> tuple[Optional[str], str]:
    """The remote of the current branch's upstream, else the sole configured remote; (None, reason) otherwise."""
    branch = _run(["symbolic-ref", "--quiet", "--short", "HEAD"], repo_root)
    if branch.ok and branch.stdout.strip():
        cfg = _run(["config", "--get", f"branch.{branch.stdout.strip()}.remote"], repo_root)
        name = cfg.stdout.strip()
        if cfg.ok and name and name != ".":
            return name, ""
    remotes = _run(["remote"], repo_root)
    names = remotes.stdout.split() if remotes.ok else []
    if len(names) == 1:
        return names[0], ""
    if not names:
        return None, "no remote configured"
    return None, "no upstream remote and several remotes configured"


def _unavailable(session_id: str, box: str, reason: str) -> FleetClaim:
    return FleetClaim(
        admitted=True,
        holder_sid=session_id,
        holder_box=box,
        fleet_check=f"unavailable ({reason})",
    )


def _policy_refusal(push: GitResult, remote: str) -> Optional[FleetClaim]:
    """A refusal when ``push`` was definitively rejected by the remote's receive side; None for any other failure."""
    text = push.stderr
    if "[remote rejected]" not in text and "hook declined" not in text:
        return None
    tail = next((ln.strip() for ln in reversed(text.splitlines()) if "rejected" in ln or "declined" in ln), "rejected")
    return FleetClaim(
        admitted=False,
        reason=f"remote {remote} rejects memo claim refs by ref policy ({tail}); claim cannot be recorded fleet-wide",
    )


def _stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _commit_env() -> dict:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="fleet-memo-claim",
        GIT_AUTHOR_EMAIL="fleet-memo-claim@localhost",
        GIT_COMMITTER_NAME="fleet-memo-claim",
        GIT_COMMITTER_EMAIL="fleet-memo-claim@localhost",
    )
    return env


def _build_commit(repo_root, record: dict) -> tuple[Optional[str], str]:
    blob = _run(["hash-object", "-w", "--stdin"], repo_root, input_data=json.dumps(record, sort_keys=True) + "\n")
    if not blob.ok:
        return None, blob.stderr.strip()
    tree = _run(["mktree", "-z"], repo_root, input_data=f"100644 blob {blob.stdout.strip()}\t{CLAIM_FILE}\0")
    if not tree.ok:
        return None, tree.stderr.strip()
    commit = _run(
        ["commit-tree", tree.stdout.strip(), "-m", f"memo claim {record.get('session_id', '')}"],
        repo_root,
        env=_commit_env(),
    )
    if not commit.ok:
        return None, commit.stderr.strip()
    return commit.stdout.strip(), ""


def _ls_remote(remote: str, ref: str, repo_root) -> tuple[bool, str, str]:
    """(reachable, oid-or-empty, error)."""
    res = _run(["ls-remote", remote, ref], repo_root)
    if not res.ok:
        return False, "", (res.stderr.strip().splitlines() or ["ls-remote failed"])[-1]
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return True, parts[0], ""
    return True, "", ""


def _holder_at(remote: str, ref: str, oid: str, repo_root) -> Optional[FleetClaim]:
    fetch = _run(["fetch", "--no-tags", "--quiet", remote, ref], repo_root)
    if not fetch.ok:
        return None
    shown = _run(["cat-file", "-p", f"{oid}:{CLAIM_FILE}"], repo_root)
    if not shown.ok:
        return None
    try:
        data = json.loads(shown.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return FleetClaim(
        admitted=False,
        holder_sid=str(data.get("session_id", "")),
        holder_box=str(data.get("box_id", "")),
        claim_sha=oid,
        at=str(data.get("at", "")),
        justification=str(data.get("justification", "")),
    )


def read_holder(memo_basename: str, repo_root) -> Optional[FleetClaim]:
    """The ref's recorded holder as an ``admitted=False`` FleetClaim; None when unclaimed or the remote is unreachable."""
    remote, _ = _remote_for(repo_root)
    if remote is None:
        return None
    ref = ref_name(memo_basename)
    reachable, oid, _err = _ls_remote(remote, ref, repo_root)
    if not reachable or not oid:
        return None
    return _holder_at(remote, ref, oid, repo_root)


def peek_holder(memo_basename: str, repo_root) -> tuple[str, str, Optional[FleetClaim]]:
    """Read the claim ref without writing it: ``(fetch_state, reason, holder)``.

    ``fetch_state`` is "performed" or "unavailable"; ``holder`` is None when unclaimed or unreadable
    (an unreadable ref reports "unavailable"). Reading objects needs a fetch of the claim commit; no ref
    or claim is created or changed.
    """
    remote, why = _remote_for(repo_root)
    if remote is None:
        return "unavailable", why, None
    ref = ref_name(memo_basename)
    reachable, oid, err = _ls_remote(remote, ref, repo_root)
    if not reachable:
        return "unavailable", err, None
    if not oid:
        return "performed", "", None
    holder = _holder_at(remote, ref, oid, repo_root)
    if holder is None:
        return "unavailable", "claim ref unreadable", None
    return "performed", "", holder


def acquire(memo_basename: str, repo_root, session_id: str, *, box_home: Optional[Path] = None) -> FleetClaim:
    """Claim the memo fleet-wide; admitted, re-entrant for the same session, or refused naming the holder.

    ``box_home`` overrides the settings home the box id is read from (tests; default the live home).
    """
    box = box_registry.ensure_identity(box_home)
    remote, why = _remote_for(repo_root)
    if remote is None:
        return _unavailable(session_id, box, why)
    ref = ref_name(memo_basename)
    at = _stamp()
    reachable, oid, lerr = _ls_remote(remote, ref, repo_root)
    if not reachable:
        return _unavailable(session_id, box, lerr)
    if not oid:
        sha, err = _build_commit(repo_root, {"session_id": session_id, "box_id": box, "at": at})
        if sha is None:
            return _unavailable(session_id, box, f"claim commit failed: {err}")
        push = _run(
            ["push", "--atomic", "--no-verify", f"--force-with-lease={ref}:", remote, f"{sha}:{ref}"],
            repo_root,
        )
        if push.ok:
            return FleetClaim(admitted=True, holder_sid=session_id, holder_box=box, claim_sha=sha, at=at, created=True)
        reachable, oid, lerr = _ls_remote(remote, ref, repo_root)
        if not reachable:
            return _unavailable(session_id, box, lerr)
        if not oid:
            policy = _policy_refusal(push, remote)
            if policy is not None:
                return policy
            tail = (push.stderr.strip().splitlines() or ["push rejected"])[-1]
            return _unavailable(session_id, box, f"push failed: {tail}")
    holder = _holder_at(remote, ref, oid, repo_root)
    if holder is None:
        return _unavailable(session_id, box, "claim ref unreadable")
    if holder.holder_sid == session_id:
        return FleetClaim(
            admitted=True,
            holder_sid=holder.holder_sid,
            holder_box=holder.holder_box,
            claim_sha=holder.claim_sha,
            at=holder.at,
        )
    return holder


def release(memo_basename: str, repo_root, session_id: str) -> bool:
    """Delete the claim ref only when it names ``session_id`` (lease on its oid); True when it is gone or never was ours to keep."""
    remote, _ = _remote_for(repo_root)
    if remote is None:
        return False
    ref = ref_name(memo_basename)
    reachable, oid, _err = _ls_remote(remote, ref, repo_root)
    if not reachable:
        return False
    if not oid:
        return True
    holder = _holder_at(remote, ref, oid, repo_root)
    if holder is None or holder.holder_sid != session_id:
        return False
    res = _run(["push", "--atomic", "--no-verify", f"--force-with-lease={ref}:{oid}", remote, f":{ref}"], repo_root)
    return res.ok


def take_over(
    memo_basename: str, repo_root, session_id: str, justification: str, *, box_home: Optional[Path] = None
) -> FleetClaim:
    """Swap the claim to ``session_id`` only on a positive host-gone witness for a same-box holder.

    Refuses (admitted=False, ``reason`` set) on empty justification, a live holder, a holder on another
    box (its own box runs the takeover), or no witness; recency never grants.
    """
    box = box_registry.ensure_identity(box_home)
    if not justification or not justification.strip():
        return FleetClaim(admitted=False, reason="--justification is required and must be non-empty")
    remote, why = _remote_for(repo_root)
    if remote is None:
        return _unavailable(session_id, box, why)
    ref = ref_name(memo_basename)
    reachable, oid, lerr = _ls_remote(remote, ref, repo_root)
    if not reachable:
        return _unavailable(session_id, box, lerr)
    if not oid:
        return acquire(memo_basename, repo_root, session_id, box_home=box_home)
    holder = _holder_at(remote, ref, oid, repo_root)
    if holder is None:
        return _unavailable(session_id, box, "claim ref unreadable")
    if holder.holder_sid == session_id:
        return FleetClaim(
            admitted=True,
            holder_sid=holder.holder_sid,
            holder_box=holder.holder_box,
            claim_sha=holder.claim_sha,
            at=holder.at,
        )
    if not box_registry.same_box(holder.holder_box, box):
        return _refused(holder, f"holder is on box {holder.holder_box}; run the takeover on that box, where its host binding can be probed")
    if not host_session_registry.host_gone(holder.holder_sid):
        return _refused(holder, "no positive host-gone witness for the holder; recency alone never grants a takeover")
    at = _stamp()
    sha, err = _build_commit(
        repo_root,
        {
            "session_id": session_id,
            "box_id": box,
            "at": at,
            "justification": justification.strip(),
            "took_over_from": holder.holder_sid,
            "took_over_sha": oid,
        },
    )
    if sha is None:
        return _unavailable(session_id, box, f"claim commit failed: {err}")
    push = _run(["push", "--atomic", "--no-verify", f"--force-with-lease={ref}:{oid}", remote, f"{sha}:{ref}"], repo_root)
    if not push.ok:
        policy = _policy_refusal(push, remote)
        if policy is not None:
            return policy
        fresh = read_holder(memo_basename, repo_root)
        if fresh is not None and fresh.claim_sha == oid:
            return _refused(
                holder,
                f"remote {remote} rejects updates to memo claim refs by ref policy; the claim ref is unchanged and cannot be taken over",
            )
        return _refused(fresh or holder, "claim changed during takeover; re-read the holder")
    return FleetClaim(
        admitted=True,
        holder_sid=session_id,
        holder_box=box,
        claim_sha=sha,
        at=at,
        justification=justification.strip(),
        created=True,
    )


def _refused(holder: FleetClaim, reason: str) -> FleetClaim:
    return FleetClaim(
        admitted=False,
        holder_sid=holder.holder_sid,
        holder_box=holder.holder_box,
        claim_sha=holder.claim_sha,
        at=holder.at,
        reason=reason,
    )


def refusal_text(claim: FleetClaim, memo_basename: str = "<basename>") -> str:
    """One register line naming holder, box and claim sha, with the wait and takeover routes."""
    if not claim.holder_sid and claim.reason:
        return f"memo {memo_basename} claim refused: {claim.reason}."
    line = (
        f"memo {memo_basename} is claimed fleet-wide: holder={claim.holder_sid} "
        f"box={claim.holder_box} claim_sha={claim.claim_sha} at={claim.at}"
    )
    if claim.reason:
        line += f" ({claim.reason})"
    return (
        f"{line}. Routes: wait for release; or on a positive host-gone witness run "
        f"`session-claim-cli take-over-claim memo {memo_basename} --justification ... ` on {claim.holder_box}."
    )
