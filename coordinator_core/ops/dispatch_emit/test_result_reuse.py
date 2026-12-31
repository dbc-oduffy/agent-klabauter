"""Content-keyed store of a run's recorded test-leg verdicts, so one commit and pathset is measured once.

The key is sha256 over the measured head sha, the sorted repo-relative POSIX targets and the git blob sha
of each overlay file the leg carries. Unknown is a miss: an unreadable store, an unreadable overlay, an
unsafe run id or a head that cannot be read never yields a hit. Only a `pass` or `fail` verdict is stored;
an error or infra result is re-measured, never replayed. The store lives in the run's record directory.
Each entry also holds its targets and per-test outcomes beside the verdict, which `node_verdict` reads.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Mapping, Optional, Sequence

from coordinator_core.git import call_io_scope, git_state
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.js_test_runner import repo_node_id

OP_NAME = "dispatch.test_result_reuse"
STORE_FILE = "test-result-reuse.json"
#: Verdicts worth replaying; everything else (error, indeterminate, infra) is measured again.
REUSABLE_STATUSES = ("pass", "fail")
#: Entries kept per run; the oldest are dropped first.
MAX_ENTRIES = 32
_ABSENT = "absent"


def blob_sha(data: bytes) -> str:
    """The git blob sha1 of `data`, computed in-process (no git spawn)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def normalize_targets(root: Path, targets: Sequence[str]) -> list[str]:
    """Sorted, de-duplicated POSIX targets; an absolute target under `root` becomes repo-relative."""
    out = set()
    for raw in targets:
        text = str(raw).replace("\\", "/")
        path = PurePosixPath(text)
        if path.is_absolute() or PureWindowsPath(text).is_absolute():
            try:
                text = path.relative_to(PurePosixPath(Path(root).as_posix())).as_posix()
            except ValueError:
                pass
        out.add(text)
    return sorted(out)


def node_only(targets: Sequence[str]) -> bool:
    """Whether this leg requests just one Python node and no other selectors."""
    return (len(targets) == 1 and not targets[0].startswith("-")
            and targets[0].partition("::")[0].endswith(".py") and "::" in targets[0])


def reuse_key(head_sha: str, targets: Sequence[str], overlay: Mapping[str, str], extra: Sequence[str] = ()) -> str:
    """sha256 over `head_sha`, the sorted `targets`, each overlay `path` with its blob sha and the sorted `extra` tokens."""
    payload = {"head": head_sha, "targets": sorted(targets),
               "overlay": sorted((p, s) for p, s in overlay.items()), "extra": sorted(extra)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def overlay_blob_shas(root: Path, run_id: str) -> Optional[dict[str, str]]:
    """`{path: blob sha}` of the run's declared overlay at the bytes the leg would carry; None when unreadable."""
    from coordinator_core.ops import test_leg_run

    try:
        paths, overrides = test_leg_run._declared_overlay(root, run_id)
        shas: dict[str, str] = {}
        for rel in paths:
            data = overrides.get(rel)
            if data is None:
                try:
                    path = contained_path(Path(root) / rel, [Path(root)])
                    if path is None:
                        return None
                    data = path.read_bytes()
                except FileNotFoundError:
                    shas[rel] = _ABSENT
                    continue
            shas[rel] = blob_sha(data)
        return shas
    except Exception:  # noqa: BLE001 -- an unreadable overlay is a miss, never a guess
        return None


def key_for(root, run_id: Optional[str], targets: Sequence[str], *, head_sha: Optional[str] = None,
            extra: Sequence[str] = ()) -> Optional[str]:
    """The reuse key for the run's leg at `head_sha` (default: the tree's HEAD); None when any input is unreadable."""
    if not isinstance(run_id, str) or not safe_id(run_id) or not targets:
        return None
    try:
        root = Path(root)
        head = head_sha or git_state.head_sha(root)
        if not head:
            return None
        overlay = _scoped_overlay(root, run_id)
        if overlay is None:
            return None
        return reuse_key(head, normalize_targets(root, targets), overlay, extra)
    except Exception:  # noqa: BLE001
        return None


def _scoped_overlay(root: Path, run_id: str) -> Optional[dict[str, str]]:
    """`overlay_blob_shas` inside one `call_io_scope`, so the overlay split reads the co-tenant indexes once,
    not once per path."""
    if call_io_scope.scope_open():
        return overlay_blob_shas(root, run_id)
    with call_io_scope.call_io_scope():
        return overlay_blob_shas(root, run_id)


def _store_path(root, run_id: str) -> Optional[Path]:
    try:
        directory = record_dir(Path(root), run_id)
        path = directory / STORE_FILE
        if contained_path(directory, [Path(root)]) is None or contained_path(path, [directory]) is None:
            return None
        return path
    except (ValueError, OSError, RuntimeError):
        return None


def _read_store(path: Optional[Path]) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


_UNCHECKED = object()


def lookup(root, run_id: Optional[str], key: Optional[str], *, base_sha=_UNCHECKED, node_only: bool = False) -> Optional[dict]:
    """The stored verdict, or None. A `base_sha` given must equal the recorded one; an entry with no `nodes` map, and a
    `node_only` pass without node evidence, is a miss, so it is measured again."""
    if not run_id or not key:
        return None
    entry = _read_store(_store_path(root, run_id)).get(key)
    if not isinstance(entry, dict) or entry.get("key") != key or not isinstance(entry.get("nodes"), dict):
        return None
    result = entry.get("result")
    if not isinstance(result, dict) or result.get("status") not in REUSABLE_STATUSES:
        return None
    if base_sha is not _UNCHECKED and entry.get("base_sha") != base_sha:
        return None
    if result.get("js_runner") and any(repo_node_id(str(i)) != str(i) for i in result.get("failing") or ()):
        return None  # named before `repo_node_id`: no reader could match or rerun these ids
    if node_only and result.get("status") == "pass" and result.get("pytest_node_evidence") is None:
        return None
    return result


#: Result keys by which a leg says that a peer's edit may have made it green.
_PEER_KEYS = ("peer_edits_unread", "peer_edits_shared", "peer_edits_unclaimed_tests", "peer_edits_data_unchecked")


def _pass_proves_nothing(result: Mapping, head_sha: str) -> bool:
    """True when a pass in this leg may come from a peer's uncommitted edit or was not measured at `head_sha`."""
    verdict = result.get("peer_edits_verdict")
    return bool(
        result.get("over_budget") or result.get("incomplete_evidence") or result.get("revision_check_skipped")
        or result.get("head_sha") not in (None, head_sha)
        or verdict not in (None, "pass") or (result.get("peer_edits") and verdict != "pass")
        or any(result.get(k) for k in _PEER_KEYS)
    )


def node_verdict(root, run_id: Optional[str], node: str, *, head_sha: Optional[str]) -> tuple[str, int]:
    """`(state, matched tests)` for `node` from the newest stored leg at `head_sha` and the current overlay;
    state is passed, failed, skipped, not-run or unmeasured. A node that is not itself a test id (a
    parametrized function, a class, a file) is failed by any leg that failed a matched test, is otherwise answered
    only by a leg whose targets cover all of it, and is passed only when every matched test passed. A pass of a leg
    that `_pass_proves_nothing` names is passed over; its failure still counts. Reads only;
    any unreadable input is unmeasured."""
    unmeasured = ("unmeasured", 0)
    if not run_id or not node or not head_sha:
        return unmeasured
    try:
        root = Path(root)
        entries = _read_store(_store_path(root, run_id))
        if not entries:
            return unmeasured
        overlay = _scoped_overlay(root, run_id)
        if overlay is None:
            return unmeasured
        alone = normalize_targets(root, [node])
        asked_alone = False
        for key, entry in reversed(list(entries.items())):
            if not isinstance(entry, dict) or entry.get("key") != key:
                continue
            result, nodes, targets = entry.get("result"), entry.get("nodes"), entry.get("targets")
            if (not isinstance(result, dict) or result.get("status") not in REUSABLE_STATUSES
                    or not isinstance(nodes, dict) or not isinstance(targets, list)
                    or reuse_key(head_sha, targets, overlay, entry.get("extra") or ()) != key):
                continue
            void = _pass_proves_nothing(result, head_sha)
            if node in nodes and not (void and nodes[node] == "passed"):
                return nodes[node], 1
            covered = (not any(t.startswith("-") for t in targets)
                       and any(node == t or node.startswith((t + "::", t.rstrip("/") + "/")) for t in targets))
            found = [v for i, v in nodes.items() if i.startswith((node + "[", node + "::"))]
            # A partial leg cannot pass a group, but its failure is not outvoted by an older full pass.
            if found and (covered or "failed" in found):
                state = next((s for s in ("failed", "skipped", "not-run") if s in found), "passed")
                if not (void and state == "passed"):
                    return state, len(found)
            asked_alone = asked_alone or (targets == alone and not void)
        return ("not-run", 0) if asked_alone else unmeasured
    except Exception:  # noqa: BLE001 -- unknown is unmeasured, never a credit
        return unmeasured


def record(root, run_id: Optional[str], key: Optional[str], result: Mapping, *, base_sha: Optional[str] = None,
           targets: Sequence[str] = (), nodes: Optional[Mapping[str, str]] = None, extra: Sequence[str] = ()) -> bool:
    """Store `result` under `key`, with the leg's `targets`, `nodes` outcomes and the key's `extra` tokens beside
    it; True when written.
    A non-reusable status, a reused result or any write failure stores nothing."""
    if not run_id or not key or result.get("status") not in REUSABLE_STATUSES or result.get("reused"):
        return False
    path = _store_path(root, run_id)
    if path is None:
        return False
    try:
        entries = _read_store(path)
        entries.pop(key, None)
        entries[key] = {"key": key, "base_sha": base_sha, "result": dict(result),
                        "targets": normalize_targets(root, targets), "nodes": dict(nodes or {}), "extra": sorted(extra)}
        while len(entries) > MAX_ENTRIES:
            entries.pop(next(iter(entries)))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        return False


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.test_result_reuse": the recorded test verdict for this run, head and targets, if any.

    Params `{run_id, repo_root?, targets, base_sha?}`. Reply `{hit: true, result}` with the recorded verdict
    (`reused: true` added), or `{hit: false}`. Reads only: it never runs pytest and writes nothing; any unknown
    (unreadable store, overlay or HEAD, unsafe run id, a `base_sha` that differs from the recorded one) is a miss."""
    params = params if isinstance(params, dict) else {}
    root = params.get("repo_root") or repo_root
    run_id = params.get("run_id")
    targets = params.get("targets")
    if not root or not isinstance(run_id, str) or not run_id:
        return {"error": f"{OP_NAME} requires repo_root and run_id"}
    if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
        return {"error": f"{OP_NAME} requires targets: a list of strings"}
    key = key_for(root, run_id, targets)
    kwargs = {"base_sha": params["base_sha"]} if "base_sha" in params else {}
    found = lookup(root, run_id, key, node_only=node_only(targets), **kwargs)
    if found is None:
        return {"hit": False}
    return {"hit": True, "result": {**found, "reused": True}}
