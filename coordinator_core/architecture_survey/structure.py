"""Model-free structure client: the atlas's needs as structure.json.

file-index is local (one `git ls-files`). Over rag, each door is asked once per run: a batched
`project_doc_links` door the cost record names (`needs.dead-paths.batched_door`) and marks
`cost_class: within`; `project_structure_map`, sent the recorded atlas mapping, for system-map,
edges and last-touch when the cost record opts `needs.edges` in (`fetch: true`); and the index
currency door when `index_currency.fetch` is true. A reply marked pending is waited on and asked
again within one bounded deadline per fetch. Without a door the need is written covered:false and
nothing is called, so example-retrieval-repo stays optional. Never a per-page call, never a daemon start.
Imports stdlib and coordinator_core only (cartography and git helpers load lazily).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from coordinator_core.architecture_survey import contract

DEAD_RESOLUTIONS: frozenset[str] = frozenset({"target_missing", "unresolved"})
PENDING_REASON = "batched-doc-links-door-pending"
OVER_BAR_REASON = "door-over-bar"
NOT_FETCHED_REASON = "not-fetched-by-this-client"
FILE_INDEX_SOURCE = "git-ls-files"
FETCH_CALLER_BAR_MS = 200.0
MAP_DOOR = "project_structure_map"
MAP_NEEDS = ("system-map", "edges", "last-touch")
DEFAULT_MAX_WAIT_S = 20.0
NO_DROPPED_PATHS_REASON = "dropped_paths: no door states it"

Post = Callable[[str, dict[str, Any], float], dict[str, Any]]


class StructureUnavailable(Exception):
    """example-retrieval-repo cannot answer for this repo now: daemon unreachable, or it answered for another project."""


def _address(costs: dict[str, Any]) -> str:
    """Resolve `${VAR:-default}` in the first token of transport.address_rule."""
    rule = str(costs["transport"]["address_rule"]).split()[0]
    return re.sub(r"\$\{(\w+):-([^}]*)\}", lambda m: os.environ.get(m.group(1)) or m.group(2), rule)


def _default_post(url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """POST one JSON-RPC tools/call; return the tool envelope parsed from the SSE `data:` line."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - loopback address from the cost record
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            raise StructureUnavailable("rag daemon unreachable (503)") from exc
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc.reason)) from exc
        raise StructureUnavailable(f"rag daemon unreachable ({exc.reason})") from exc
    for line in body.splitlines():
        if line.startswith("data:"):
            body = line[5:].strip()
            break
    return json.loads(json.loads(body)["result"]["content"][0]["text"])


def _call(post: Post, url: str, door: str, arguments: dict[str, Any], timeout_ms: float) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": door, "arguments": arguments},
    }
    return post(url, payload, timeout_ms / 1000.0)


def _degraded(envelope: dict[str, Any]) -> bool:
    verdict = envelope.get("verdict")
    return bool(envelope.get("degraded")) or (verdict is not None and verdict != "ok")


def _need(covered: bool, door: str | None, calls: int, reason: str | None, payload: Any) -> dict[str, Any]:
    return {"covered": covered, "door": door, "calls": calls, "reason": reason, "payload": payload}


def _uncalled_need(name: str, costs: dict[str, Any]) -> dict[str, Any]:
    spec = costs.get("needs", {}).get(name, {})
    door = spec.get("door")
    reason = spec.get("reason") or NOT_FETCHED_REASON
    if spec.get("covered") and door and costs.get("doors", {}).get(door, {}).get("cost_class") == "over-bar":
        return _need(False, None, 0, f"{OVER_BAR_REASON}: {reason}", None)
    if spec.get("covered"):
        return _need(False, None, 0, f"{NOT_FETCHED_REASON}: {reason}", None)
    return _need(False, None, 0, reason, None)


def _batched_door(costs: dict[str, Any]) -> str | None:
    """The batched dead-paths door, only when the cost record names it and marks it within the bar."""
    name = costs.get("needs", {}).get("dead-paths", {}).get("batched_door")
    if name and costs.get("doors", {}).get(name, {}).get("cost_class") == "within":
        return str(name)
    return None


def _edges_door(costs: dict[str, Any]) -> str | None:
    """The structure-map door, only when the cost record opts `needs.edges` into fetch (`fetch: true`).

    The door's recorded daemon cost class stays `over-bar`; the opt-in is the explicit, revertible
    decision that fetch's own process (caller_process_ms_median) is what the bar governs.
    """
    spec = costs.get("needs", {}).get("edges", {})
    door = spec.get("door")
    if not (door and spec.get("covered") and spec.get("fetch") is True):
        return None
    caller_ms = costs.get("doors", {}).get(door, {}).get("caller_process_ms_median")
    if not isinstance(caller_ms, (int, float)) or caller_ms > FETCH_CALLER_BAR_MS:
        return None
    return str(door)


@dataclass
class _Ask:
    """One door question and its latest outcome; `failure` is set instead of `envelope` when it has none."""

    door: str
    arguments: dict[str, Any]
    timeout_ms: float
    catch: tuple[type[BaseException], ...]
    envelope: dict[str, Any] | None = None
    failure: str | None = None
    calls: int = 0

    def pending_s(self) -> float | None:
        """Seconds the reply says to wait when it is marked pending, else None."""
        data = (self.envelope or {}).get("data")
        if not isinstance(data, dict) or data.get("pending") is not True:
            return None
        delay = data.get("retry_after_s")
        return float(delay) if isinstance(delay, (int, float)) and delay > 0 else 1.0


def _ask_all(
    post: Post,
    url: str,
    asks: list[_Ask],
    max_wait_s: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Ask every door once, then re-ask the pending ones, all inside one `max_wait_s` deadline."""
    start = clock()
    deadline = start + max_wait_s

    def ask(item: _Ask) -> None:
        left = deadline - clock()
        if left <= 0:
            if item.envelope is None:
                item.failure = "door-failed: wait budget spent before the call"
            return
        item.calls += 1
        try:
            item.envelope = _call(post, url, item.door, item.arguments, min(item.timeout_ms, left * 1000))
        except item.catch as exc:
            item.envelope = None
            item.failure = f"door-failed: {type(exc).__name__}"

    for item in asks:
        ask(item)
    while True:
        waiting = [item for item in asks if item.pending_s() is not None]
        if not waiting:
            return
        delay = min(item.pending_s() for item in waiting)
        if clock() + delay >= deadline:
            break
        sleep(delay)
        for item in waiting:
            ask(item)
    for item in waiting:
        item.envelope = None
        item.failure = f"door-pending: waited {round(clock() - start)}s"


def _max_wait_s(costs: dict[str, Any]) -> float:
    pending = costs.get("doors", {}).get(MAP_DOOR, {}).get("pending") or {}
    return float(pending.get("max_wait_s", DEFAULT_MAX_WAIT_S))


def _map_needs(door: str | None, calls: int, reason: str) -> dict[str, dict[str, Any]]:
    """The three structure-map needs, all uncovered for one reason; the call count sits on edges."""
    return {name: _need(False, door, calls if name == "edges" else 0, reason, None) for name in MAP_NEEDS}


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _rows(data: dict[str, Any], key: str) -> list[dict[str, Any]] | None:
    value = data.get(key)
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else None


def _place(row: dict[str, Any], older: str = "path") -> Any:
    """The repo-relative file a reply row is about.

    external-constraint: example-retrieval-repo names it `file_path`; a server from before that change says `path`, or `file` for a page.
    """
    return row.get("file_path") or row.get(older)


def _truncated(data: dict[str, Any], key: str) -> bool:
    block = data.get("truncation")
    return isinstance(block, dict) and key in (block.get("lists") or {})


def _structure_map_needs(
    ask: _Ask, mapping: dict[str, list[str]]
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str] | None]:
    """One `project_structure_map` answer -> (the three needs, `systems` rows, unindexed paths or None).

    Each need is covered on its own fields. Only names in `mapping` are kept: the door also
    returns buckets of its own for unmapped files.
    """
    door = ask.door
    envelope = ask.envelope
    if envelope is None:
        return _map_needs(door, ask.calls, str(ask.failure)), [], None
    data = envelope.get("data")
    if _degraded(envelope) or not isinstance(data, dict):
        return _map_needs(door, ask.calls, "door-degraded"), [], None

    tier = (envelope.get("provenance") or {}).get("shortened_tier")
    lost = "door-reply-shortened" if isinstance(tier, int) and tier > 0 else "door-reply-missing-fields"
    shared: dict[str, Any] = {"limits": data.get("limits")}
    cache = data.get("door_cache")
    if isinstance(cache, dict) and cache.get("stale"):
        shared["door_cache"] = cache
    mapped = {path for paths in mapping.values() for path in paths}
    needs: dict[str, dict[str, Any]] = {}

    def set_need(name: str, reason: str | None, payload: Any) -> None:
        calls = ask.calls if name == "edges" else 0
        needs[name] = _need(reason is None, door, calls, reason, payload if reason is None else None)

    systems: list[dict[str, Any]] = []
    answered = _rows(data, "systems")
    atlas_rows = [row for row in answered or [] if row.get("name") in mapping]
    if _truncated(data, "systems"):
        set_need("system-map", "door-reply-truncated", None)
    elif not atlas_rows or not all(
        _is_count(row.get("file_count")) and _is_count(row.get("line_count")) for row in atlas_rows
    ):
        set_need("system-map", lost, None)
    else:
        for row in sorted(atlas_rows, key=lambda r: r["name"]):
            name, lines = row["name"], row["line_count"]
            digest = hashlib.sha256(
                "\0".join([*sorted(mapping[name]), str(lines)]).encode("utf-8", "surrogateescape")
            ).hexdigest()
            systems.append({"name": name, "file_count": row["file_count"], "line_count": lines,
                            "fingerprint": digest})
        counted = {s["name"] for s in systems}
        set_need("system-map", None, {
            "systems": [{k: s[k] for k in ("name", "file_count", "line_count")} for s in systems],
            "uncounted": sorted(set(mapping) - counted),
            **shared,
        })

    edges = _rows(data, "edges")
    if _truncated(data, "edges"):
        set_need("edges", "door-reply-truncated", None)
    elif edges is None or not all({"from_system", "to_system", "weight"} <= set(e) for e in edges):
        set_need("edges", lost, None)
    else:
        kept = [e for e in edges if e["from_system"] in mapping and e["to_system"] in mapping]
        set_need("edges", None, {"edges": kept, "edges_left_out": len(edges) - len(kept), **shared})

    files = _rows(data, "files")
    atlas_files = [row for row in files or [] if _place(row) in mapped]
    if _truncated(data, "files"):
        set_need("last-touch", "door-reply-truncated", None)
    elif data.get("last_touch_unavailable"):
        set_need("last-touch", str(data["last_touch_unavailable"]), None)
    elif not atlas_files or not all("last_touch" in row for row in atlas_files):
        set_need("last-touch", lost, None)
    else:
        touched = []
        for row in atlas_files:
            touch = row["last_touch"] or {}
            touched.append({"path": _place(row), "sha": touch.get("sha"), "committed_at": touch.get("committed_at")})
        set_need("last-touch", None, {"head": data.get("index_commit"), "files": touched})

    unindexed = None
    if files is not None and not _truncated(data, "files"):
        unindexed = sorted(mapped - {_place(row) for row in files})
    return needs, systems, unindexed


def _index_door(costs: dict[str, Any]) -> str | None:
    """The currency door, only when the cost record opts it into fetch and its caller cost is within the bar."""
    spec = costs.get("index_currency") or {}
    door = spec.get("door")
    if not (door and spec.get("fetch") is True):
        return None
    caller_ms = costs.get("doors", {}).get(door, {}).get("caller_process_ms_median")
    if not isinstance(caller_ms, (int, float)) or caller_ms > FETCH_CALLER_BAR_MS:
        return None
    return str(door)


def _build_stamp(ask: _Ask, repo_root: Path, source_name: str) -> tuple[str | None, str | None]:
    """(build sha, note) for the live branch from the currency reply; sha None means the note says why.

    The door lists one row per (branch, sha), most symbols first; the first row for the branch is taken.
    """
    from coordinator_core.git.git_state import head_branch

    envelope = ask.envelope
    if envelope is None:
        return None, str(ask.failure)
    named = (envelope.get("provenance") or {}).get("source_name")
    if named and named != source_name:
        return None, "rag answered for another project"
    if _degraded(envelope):
        return None, "door-degraded"
    data = envelope.get("data") or {}
    try:
        layer = data["refs"]["l2"]
        rows = [(row["branch"], row["git_sha"]) for row in layer["branches"]]
    except (KeyError, TypeError):
        return None, "the reply states no branch stamps"
    live = head_branch(repo_root)
    shas = [sha for branch, sha in rows if live and branch in (live, f"{live}+dirty")]
    if not shas:
        cut = " in a truncated list" if layer.get("branches_truncated") else ""
        return None, f"no index stamp for branch {live}{cut}"
    sha = shas[0]
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,64}", sha):
        return None, f"the stamp for branch {live} is not a commit id"
    notes = []
    if len(shas) > 1:
        notes.append(f"stamp covering the most symbols of {len(shas)} for branch {live}")
    cache = data.get("door_cache")
    if isinstance(cache, dict) and cache.get("stale"):
        notes.append(f"stamp from a stale reply, age {cache.get('age_s')}s")
    return sha, "; ".join(notes) or None


def _index_block(ask: _Ask | None, repo_root: Path, source_name: str, unindexed: list[str] | None) -> dict[str, Any]:
    """The `index` block: a measured build commit and distance, or state unmeasured with the reason."""
    from coordinator_core.git.run import run_git

    commit: str | None = None
    behind: int | None = None
    if ask is None:
        note: str | None = "index stamp not read: index_currency is not fetched per the cost record"
    else:
        try:
            sha, note = _build_stamp(ask, repo_root, source_name)
            if sha is not None:
                proc = run_git(["-C", str(repo_root), "rev-list", "--count", f"{sha}..HEAD"])
                if proc.returncode == 0:
                    commit, behind = sha, int(proc.stdout.strip())
                else:
                    note = f"index stamp {sha} is unknown to git"
        except Exception as exc:  # noqa: BLE001 - currency is optional; no failure of it may end the fetch
            note = f"door-failed: {type(exc).__name__}"
    reasons = [note] if note else []
    reasons.append(NO_DROPPED_PATHS_REASON)
    if unindexed is None:
        reasons.append("unindexed: no untruncated file list")
    state = "unmeasured" if behind is None else ("current" if behind == 0 else "behind")
    return {"commit": commit, "commits_behind": behind, "state": state, "dropped_paths": None,
            "unindexed": unindexed, "reason": "; ".join(reasons)}


def _file_index_need(repo_root: str | Path) -> dict[str, Any]:
    """Per-file rows from one `git ls-files -z` mapped by the recorded atlas rule; junk dirs never appear."""
    from coordinator_core.cartography.atlas_record import expand_recorded_mapping, load_recorded_atlas
    from coordinator_core.git.run import run_git

    atlas = load_recorded_atlas(repo_root)
    if atlas.error is not None:
        return _need(False, None, 0, f"{atlas.error}: {atlas.error_detail}", None)
    proc = run_git(["-C", str(repo_root), "ls-files", "-z"], binary=True)
    if proc.returncode != 0:
        return _need(False, None, 0, f"git-ls-files-failed: exit {proc.returncode}", None)
    tracked = [p.decode("utf-8", "surrogateescape") for p in proc.stdout_bytes.split(b"\0") if p]
    expansion = expand_recorded_mapping(tracked, atlas)
    rows = [{"path": path, "system": system}
            for system in sorted(expansion.by_system) for path in expansion.by_system[system]]
    return _need(True, FILE_INDEX_SOURCE, 0, None, rows)


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _same_root(a: str | Path, b: str | Path) -> bool:
    return _norm(a) == _norm(b)


def _inside(cwd: str | Path, root: str | Path) -> bool:
    c, r = _norm(cwd), _norm(root)
    return c == r or c.startswith(r.rstrip(os.sep) + os.sep)


def _identity(post: Post, url: str, repo_root: str, costs: dict[str, Any]) -> str | None:
    """Prove rag answers for repo_root; return the project name its envelope states, if any."""
    binding = costs["transport"]["project_binding"]
    if binding.get("rule") == "cwd" and not _inside(os.getcwd(), repo_root):
        raise StructureUnavailable("working directory is outside repo_root; rag binds by cwd")
    door = binding["identity_door"]
    timeout_ms = costs.get("doors", {}).get(door, {}).get("timeout_ms", 1000)
    envelope = _call(post, url, door, {}, timeout_ms)
    node: Any = envelope
    for part in binding["identity_field"].split("."):
        node = node.get(part) if isinstance(node, dict) else None
    if not isinstance(node, str) or not _same_root(node, repo_root):
        raise StructureUnavailable("rag answered for another project")
    return (envelope.get("provenance") or {}).get("source_name")


def _dead_rows(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    data = envelope.get("data") or {}
    blocks = data.get("results") if isinstance(data.get("results"), list) else [data]
    rows: list[dict[str, Any]] = []
    for block in blocks:
        for link in block.get("outbound") or []:
            if link.get("resolution") in DEAD_RESOLUTIONS:
                rows.append({
                    "page": _place(block, "file"),
                    "target": link.get("target"),
                    "link_kind": link.get("link_kind"),
                    "resolution": link.get("resolution"),
                })
    return rows


def _dead_paths(
    post: Post, url: str, door: str, atlas_pages: list[str], costs: dict[str, Any], source_name: str | None
) -> dict[str, Any]:
    timeout_ms = costs["doors"][door].get("timeout_ms", 1000)
    try:
        envelope = _call(post, url, door, {"paths": list(atlas_pages)}, timeout_ms)
    except (TimeoutError, OSError, ValueError, KeyError) as exc:
        return _need(False, door, 1, f"door-failed: {type(exc).__name__}", None)
    named = (envelope.get("provenance") or {}).get("source_name")
    if source_name and named and named != source_name:
        raise StructureUnavailable("rag answered for another project")
    if _degraded(envelope):
        return _need(False, door, 1, "door-degraded", None)
    return _need(True, door, 1, None, {"dead": _dead_rows(envelope)})


def _run_id(run_dir: Path) -> str:
    if re.match(r"^[0-9]{8}T[0-9]{6}Z", run_dir.name):
        return run_dir.name
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def fetch(
    repo_root: str | Path,
    run_dir: str | Path,
    atlas_pages: list[str],
    *,
    costs: dict[str, Any],
    post: Post | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Write `<run_dir>/structure.json` and return it; raise StructureUnavailable when rag cannot answer.

    Fetched: file-index (one local `git ls-files`, no rag); system-map, edges and last-touch (one
    structure-map answer over the atlas mapping, only when `costs` opts `needs.edges` in);
    dead-paths (one batched door `costs` marks within the bar); the index block (the currency door
    when `index_currency.fetch`). Every other need, and any fetched one without its door, is written
    covered:false with its reason and no call. An unreachable daemon or a foreign project raises on
    the needs' doors, never on the currency door. A pending reply is waited on (`sleep`) and asked
    again until the cost record's `max_wait_s`; a failed or degraded call is never retried.
    """
    run_dir = Path(run_dir)
    root = Path(repo_root).resolve()
    door = _batched_door(costs)
    map_door = _edges_door(costs)
    index_door = _index_door(costs)
    dead = _need(False, None, 0, PENDING_REASON, None)
    needs = {n: _uncalled_need(n, costs) for n in contract.NEEDS}
    needs["file-index"] = file_index = _file_index_need(repo_root)

    post_fn = post or _default_post
    url = _address(costs) if door or map_door or index_door else ""
    source_name = None
    if door is not None:
        try:
            source_name = _identity(post_fn, url, str(repo_root), costs)
        except (TimeoutError, OSError, ValueError, KeyError) as exc:
            raise StructureUnavailable(f"identity probe failed: {type(exc).__name__}") from exc
        dead = _dead_paths(post_fn, url, door, atlas_pages, costs, source_name)
    needs["dead-paths"] = dead
    expected_name = source_name or root.name

    mapping: dict[str, list[str]] = {}
    for row in file_index["payload"] or []:
        mapping.setdefault(row["system"], []).append(row["path"])
    map_ask = index_ask = None
    if map_door is not None:
        if mapping:
            map_ask = _Ask(map_door, {"project_root": str(root), "mapping": mapping},
                           costs["doors"][map_door].get("timeout_ms", 1000),
                           (TimeoutError, OSError, ValueError, KeyError))
        else:
            needs.update(_map_needs(None, 0, file_index["reason"] or "no file is mapped to an atlas system"))
    if index_door is not None:
        index_ask = _Ask(index_door, {"project_root": str(root)},
                         costs["doors"][index_door].get("timeout_ms", 1000), (Exception,))
    asks = [ask for ask in (map_ask, index_ask) if ask is not None]
    if asks:
        _ask_all(post_fn, url, asks, _max_wait_s(costs), sleep, clock)

    systems: list[dict[str, Any]] = []
    unindexed: list[str] | None = None
    if map_ask is not None:
        named = ((map_ask.envelope or {}).get("provenance") or {}).get("source_name")
        if named and named != expected_name:
            raise StructureUnavailable("rag answered for another project")
        map_needs, systems, unindexed = _structure_map_needs(map_ask, mapping)
        needs.update(map_needs)

    structure = {
        "run_id": _run_id(run_dir),
        "index": _index_block(index_ask, root, expected_name, unindexed),
        "needs": needs,
        "systems": systems,
    }
    errors = contract.validate_structure(structure)
    if errors:
        raise ValueError("invalid structure: " + "; ".join(errors))
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "structure.json").write_text(json.dumps(structure, indent=2) + "\n", encoding="utf-8")
    return structure
