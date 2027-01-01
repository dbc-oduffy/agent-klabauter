"""Held ask-spool entries: a pending entry whose header names typed blockers and fires only once they clear.

A held entry is an ordinary pending `<id>.json` whose header carries `queued: true`, `typed_blockers`
(the `stage_wait` shape), `on_blocker_dead`, `held_at` and, for a non-Claude caller, `fire`. `evaluate`
reads files only; `refresh_commits` is the one writer of the `commit_landed` cache that `blocker_check`
reads, and runs git only on a changed HEAD (60 s apart) or a new blocker. A held entry has no deadline.
A `fire` spec naming a principal carries a `queue_grant` token the drain verifies before firing.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from coordinator_core.ask_spool import record
from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle, stage_wait

HELD = "held"
READY = "ready"
DEAD = "dead"

COMMIT_REFRESH_MIN_S = 60.0
CACHE_ENTRIES_MAX = 1024
FLAG_ROW = "held-blocker-dead"
FLAGGED_SUFFIX = ".flagged"
_NONCE_PREFIX = "held-"


@dataclass
class Release:
    """The release context of one mint: the drain opens it, `rehold` fills `blockers`, the drain reads it back."""

    repo_root: str
    spool_id: str
    blockers: Optional[list] = None
    on_blocker_dead: Optional[str] = None


_RELEASE: contextvars.ContextVar = contextvars.ContextVar("ask_spool_held_release", default=None)


@contextlib.contextmanager
def releasing(repo_root: str, spool_id: str) -> Iterator[Release]:
    """Open the release context around a mint of held entry `spool_id`; `rehold` inside it fills the yielded object."""
    context = Release(str(repo_root), spool_id)
    token = _RELEASE.set(context)
    try:
        yield context
    finally:
        _RELEASE.reset(token)


def current_release() -> Optional[Release]:
    """The innermost open `releasing` context, None outside a mint."""
    return _RELEASE.get()


def rehold(blockers: Iterable[object], *, on_blocker_dead: Optional[str] = None, now: Optional[float] = None) -> bool:
    """Name the blockers a mint under `releasing` must go back to held on; False outside one.

    Never writes the entry: the drain reads the context and rewrites the header."""
    context = _RELEASE.get()
    if context is None:
        return False
    context.blockers = _typed(context.repo_root, blockers, now)
    context.on_blocker_dead = _dead_policy(on_blocker_dead)
    return True


def _dead_policy(value: Optional[str]) -> Optional[str]:
    if value is not None and value not in stage_wait.ON_BLOCKER_DEAD:
        raise ValueError(f"held: on_blocker_dead {value!r} is not one of {stage_wait.ON_BLOCKER_DEAD}")
    return value


def _git_dirs(root: Path) -> Optional[tuple[Path, Path]]:
    """`(git dir, common dir)` of `root`; a linked worktree's `.git` file resolves through its `commondir`."""
    dotgit = Path(root) / ".git"
    try:
        if dotgit.is_dir():
            return dotgit, dotgit
        text = dotgit.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir:"):
            return None
        gitdir = Path(text[len("gitdir:"):].strip())
        gitdir = gitdir if gitdir.is_absolute() else Path(os.path.normpath(Path(root) / gitdir))
        pointer = gitdir / "commondir"
        if not pointer.is_file():
            return gitdir, gitdir
        common = Path(pointer.read_text(encoding="utf-8").strip())
        return gitdir, common if common.is_absolute() else Path(os.path.normpath(gitdir / common))
    except OSError:
        return None


def head_sha(root: Path) -> Optional[str]:
    """HEAD's commit sha from `.git` files (HEAD, its ref file, packed-refs); None when unreadable. Spawns nothing."""
    dirs = _git_dirs(root)
    if dirs is None:
        return None
    gitdir, common = dirs
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head if blocker_check._SHA.fullmatch(head) else None
    ref = head[len("ref:"):].strip()
    for base in dict.fromkeys((gitdir, common)):
        try:
            value = (base / ref).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if blocker_check._SHA.fullmatch(value):
            return value
    try:
        packed = (common / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in packed.splitlines():
        sha, _, name = line.partition(" ")
        if name.strip() == ref and blocker_check._SHA.fullmatch(sha):
            return sha
    return None


def _stat_sig(path: Path) -> Optional[list]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def git_signature(root: Path) -> list:
    """What changes when HEAD moves: the HEAD reflog's stat, else HEAD, its ref file and packed-refs, plus HEAD's sha."""
    dirs = _git_dirs(root)
    if dirs is None:
        return []
    gitdir, common = dirs
    sig = [_stat_sig(gitdir / "logs" / "HEAD")]
    if sig[0] is None:
        sig = [_stat_sig(gitdir / "HEAD"), _stat_sig(common / "packed-refs")]
        try:
            head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        except OSError:
            head = ""
        if head.startswith("ref:"):
            ref = head[len("ref:"):].strip()
            sig.append(_stat_sig(gitdir / ref) or _stat_sig(common / ref))
    return [*sig, head_sha(root)]


def _typed(root: str, blockers: Iterable[object], now: Optional[float]) -> list[dict]:
    """Blockers as `{kind, ref, ...}` objects, sorted and deduplicated; a path `commit_landed` blocker gets
    `base` (HEAD now) and `base_at` when it has none. ValueError on an empty set or an unusable `commit_landed` ref."""
    stamp = time.time() if now is None else now
    unique: dict = {}
    for blocker in blockers:
        normal = stage_wait._normalise_blocker(blocker)
        if normal is None:
            continue
        if normal["kind"] == "commit_landed":
            problem = blocker_check.commit_ref_problem(normal["ref"])
            if problem:
                raise ValueError(problem)
            if not blocker_check._SHA.fullmatch(normal["ref"]) and not normal.get("base"):
                base = head_sha(blocker_check._served_root(normal.get("repo")) or Path(root))
                if base:
                    normal = {**normal, "base": base, "base_at": stamp}
        unique[(normal["kind"], normal["ref"], normal.get("base", ""), str(normal.get("repo", "")))] = normal
    if not unique:
        raise ValueError("held: blockers must be non-empty")
    return [unique[key] for key in sorted(unique)]


def _hold_fields(typed: list, on_blocker_dead: Optional[str], fire: Optional[dict], now: Optional[float]) -> dict:
    fields = {
        "queued": True,
        "typed_blockers": typed,
        "on_blocker_dead": _dead_policy(on_blocker_dead) or stage_wait.ON_BLOCKER_DEAD[0],
        "held_at": time.time() if now is None else now,
    }
    if fire:
        fields["fire"] = dict(fire)
    return fields


def _rewrite_header(path: str, header: dict, payload: bytes) -> None:
    tmp = f"{path}.{os.getpid()}-{secrets.token_hex(4)}{record.TMP_SUFFIX}"
    body = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + payload
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, record.FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _hold_existing(root: str, spool_id: str, fields: dict, grant: Optional[Callable[[bytes], str]] = None) -> None:
    """Add the hold to a pending entry that is not yet held; a claimed or vanished one is left as it is.

    A held twin with no `fire` stays; one whose grant verifies keeps its id, spec and grant; a spec-bearing one
    without a verifying grant takes the caller's spec and a new grant over the twin's stored bytes."""
    path = record.entry_path(root, spool_id)
    try:
        header, payload = record.read_entry(path)
    except (OSError, ValueError):
        return
    if os.path.exists(record.entry_path(root, spool_id, record.CLAIMED_SUFFIX)):
        return
    fire = fields.get("fire")
    if header.get("queued"):
        stored = header.get("fire")
        if not (isinstance(stored, dict) and isinstance(fire, dict)):
            return
        from coordinator_core.ops.workflow_fire import queue_grant

        if queue_grant.verify(stored, hashlib.sha256(payload).hexdigest(), root):
            return
        queue_grant.revoke(stored.get("token"))
        header = {k: v for k, v in header.items() if k != "fire"}
    if grant is not None and isinstance(fire, dict) and fire.get("principal"):
        fields = {**fields, "fire": {**fire, "token": grant(payload)}}
    _rewrite_header(path, {**header, **fields}, payload)


def hold(
    root: object,
    payload: object,
    blockers: Iterable[object],
    *,
    session_id: str,
    tool_use_id: Optional[str] = None,
    on_blocker_dead: Optional[str] = None,
    fire: Optional[dict] = None,
    grant: Optional[Callable[[bytes], str]] = None,
    reason: str = "held",
    now: Optional[float] = None,
) -> str:
    """Spool `payload` (the hook payload, a dict or its JSON bytes) held on `blockers`; the spool id.

    A payload a pending entry already asks (`record.pending_duplicate`) returns that entry's id, held on
    `blockers` if it was not yet. Otherwise a caller with no `tool_use_id` gets a fresh nonce, so a
    resubmission after a minted or withdrawn twin queues a new entry instead of returning the dead id.
    `grant(stored_bytes)` returns the token stored in `fire` for a `fire` that names a principal; the drain
    verifies it at fire time."""
    repo = str(root)
    parsed: Optional[dict] = None
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        parsed = loaded if isinstance(loaded, dict) else None
    else:
        parsed = payload if isinstance(payload, dict) else None
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    fields = _hold_fields(_typed(repo, blockers, now), on_blocker_dead, fire, now)
    issued_deadline = fire.get("issued_deadline") if fire else None
    twin = record.pending_duplicate(repo, parsed, issued_deadline=issued_deadline) if parsed else None
    if twin:
        _hold_existing(repo, twin, fields, grant)
        return twin
    if grant is not None and fire and fire.get("principal"):
        fields["fire"] = {**fields["fire"], "token": grant(raw)}
    tool_use_id = tool_use_id or _NONCE_PREFIX + secrets.token_hex(8)
    if fire and "issued_deadline" in fire:
        from coordinator_core.ops.workflow_fire import queue_grant

        spool_id = record.spool_id_for(session_id, tool_use_id, raw)
        queue_grant.bind_issued_spool(repo, spool_id, raw, fields["fire"])
    spool_id, _ = record.spool_ask(
        repo, raw, session_id=session_id, tool_use_id=tool_use_id,
        reason=reason, spooled_at=now, header_extra=fields,
    )
    return spool_id


def held_entries(root: object) -> list[tuple[str, dict]]:
    """`(spool_id, header)` of each pending entry that is held, name order; an unreadable entry is skipped."""
    repo = str(root)
    out: list = []
    _watch(record.spool_dir(repo))
    for spool_id in record.list_pending(repo):
        try:
            _watch(record.entry_path(repo, spool_id))
            header, _ = record.read_entry(record.entry_path(repo, spool_id))
        except (OSError, ValueError):
            continue
        if header.get("queued"):
            out.append((spool_id, header))
    return out


def _run_sizing(root: Path, run_id: str) -> set[str]:
    """The normalized `sizing_rel`s that `run_id`'s record and scratch `run.json` name: at most two small reads."""
    from coordinator_core.ops.dispatch_emit import ask_contract, run_token

    if not run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id:
        return set()
    names: set = set()
    for base in (ask_contract.RECORD_DIR_ROOT, ask_contract.RUN_DIR_ROOT):
        try:
            data = json.loads((root / base / run_id / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        named = data.get("sizing_rel") if isinstance(data, dict) else None
        if isinstance(named, str) and named:
            names.add(run_token.normalize_sizing_rel(root, named))
    return names


def _sizing_runs(root: Path, wanted: set) -> dict[str, set[str]]:
    """`{normalized sizing: run ids}` for each sizing in `wanted`, from every record and scratch run dir.

    One pass over the run dirs for the whole set; `waiting_on` never takes it."""
    from coordinator_core.ops.dispatch_emit import ask_contract, run_token

    found: dict = {}
    for base in (ask_contract.RECORD_DIR_ROOT, ask_contract.RUN_DIR_ROOT):
        try:
            children = sorted((root / base).iterdir())
        except OSError:
            continue
        for child in children:
            try:
                data = json.loads((child / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            named = data.get("sizing_rel") if isinstance(data, dict) else None
            if isinstance(named, str) and named:
                sizing = run_token.normalize_sizing_rel(root, named)
                if sizing in wanted:
                    found.setdefault(sizing, set()).add(child.name)
    return found


def _held_run_end_refs(repo: Path) -> dict[str, set[str]]:
    """`{normalized sizing: run_end blocker ids}` over the held entries whose payload coalesces on a sizing."""
    from coordinator_core.ops.dispatch_emit import run_token

    out: dict = {}
    for spool_id, header in held_entries(repo):
        refs = {
            str(b["ref"]) for b in header.get("typed_blockers") or ()
            if isinstance(b, dict) and b.get("kind") == "run_end" and b.get("ref")
        }
        if not refs:
            continue
        try:
            _, raw = record.read_entry(record.entry_path(str(repo), spool_id))
            key = record.coalesce_key(json.loads(raw))
        except (OSError, ValueError):
            continue
        if not key or not key.startswith("sizing:"):
            continue
        out.setdefault(run_token.normalize_sizing_rel(repo, key[len("sizing:"):]), set()).update(refs)
    return out


def waiting_on(root: object, run_id: str) -> tuple[str, ...]:
    """The `run_end` blocker ids `run_id` waits on as a held refire: `waiting_runs(root).get(run_id, ())`.

    Reads the held entries and the one run's `run.json`, never the run dirs. Pure read of files."""
    repo = Path(str(root))
    held_refs = _held_run_end_refs(repo)
    if not held_refs:
        return ()
    refs: set = set()
    for sizing in _run_sizing(repo, run_id):
        refs |= held_refs.get(sizing, set())
    return tuple(sorted(refs))


def waiting_runs(root: object) -> dict[str, tuple[str, ...]]:
    """`{submitting run id: run_end blocker ids}` of the held entries: the runs parked behind the spool after-queue.

    The header persists no run id, so a held entry's payload sizing resolves to every run dir whose
    `run.json` names that sizing, in one pass over the run dirs for all held sizings. A caller asking about one
    run uses `waiting_on`. Pure read of files; an unreadable entry or run dir is skipped."""
    repo = Path(str(root))
    held_refs = _held_run_end_refs(repo)
    out: dict = {}
    if not held_refs:
        return out
    for sizing, run_ids in _sizing_runs(repo, set(held_refs)).items():
        for run_id in run_ids:
            out[run_id] = tuple(sorted({*out.get(run_id, ()), *held_refs[sizing]}))
    return out


def dead_idents(dead: list) -> list:
    """Sorted `kind:ref` identities of the dead blockers: the key a PM flag's marker records."""
    return sorted(f"{b['kind']}:{b['ref']}" for b in dead)


def flag_closed(path: Path) -> bool:
    """True when the PM flag at `path` was removed or closed: the release signal for a dead-blocker hold."""
    return not path.exists() or path.with_name(path.name[: -len(".json")] + pending_oracle._CLOSED_SUFFIX).exists()


def _surface_dead(root: Path, spool_id: str, dead: list) -> str:
    """One PM flag per dead set, keyed on the spool id: `dead` while it stands, `ready` once it is removed."""
    idents = dead_idents(dead)
    marker = Path(record.entry_path(str(root), spool_id, FLAGGED_SUFFIX))
    flag = pending_oracle.flag_path(root, spool_id, FLAG_ROW)
    try:
        flagged = json.loads(marker.read_text(encoding="utf-8")).get("dead")
    except (OSError, ValueError, AttributeError):
        flagged = None
    if flagged == idents:
        return READY if flag_closed(flag) else DEAD
    try:
        pending_oracle.write_pm_flag(
            root, spool_id, FLAG_ROW,
            {
                "owner": f"held ask {spool_id}: blocker will never clear: {', '.join(idents)}",
                "requester_citation": f"remove {flag} to release held entry {spool_id}, or withdraw the entry",
            },
        )
        marker.write_text(json.dumps({"dead": idents}), encoding="utf-8")
    except (OSError, ValueError):
        pass
    return DEAD


_RESUMABLE_PAUSE = "commit"


def _terminal_marker(root: Path, ref: str) -> Optional[dict]:
    """The run's marker when it is terminal (halted past a commit pause, superseded, landed or closed), else None."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_run

    try:
        marker = halted_run.read_strict(co_tenant_owner.record_dir(root, ref))
    except (ValueError, OSError):
        return None
    if not marker:
        return None
    status = marker.get("status")
    if status == halted_run.STATUS_HALTED:
        terminal = marker.get("halted") != _RESUMABLE_PAUSE
    else:
        terminal = status in (halted_run.STATUS_SUPERSEDED, halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED)
    return marker if terminal else None


def _marker_transition_time(root: Path, ref: str, marker: dict) -> Optional[float]:
    """Epoch seconds the marker went terminal: `superseded_evidence.at`, else `revised_at`, else the
    marker file's mtime (last resort: revise and re-arm flows rewrite the file, so its mtime drifts later)."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_run
    from coordinator_core.warm.live_runs import _parse_ts

    evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
    candidates = [evidence.get("at") if isinstance(evidence, dict) else None, marker.get(halted_run.REVISED_AT_FIELD)]
    for raw in candidates:
        ts = _parse_ts(raw)
        if ts is not None:
            return ts.timestamp()
    try:
        return (Path(co_tenant_owner.record_dir(root, ref)) / halted_run.HALTED_FILE).stat().st_mtime
    except OSError:
        return None


def _stage_activity_time(root: Path, ref: str) -> Optional[float]:
    """Epoch seconds of the run's last `run-stage.json` stamp (`last_activity_at`, else the file's mtime)."""
    from coordinator_core.session import record_homes
    from coordinator_core.warm.live_runs import _parse_ts, _read_stage

    rec = Path(record_homes.home_dir(str(Path(root)), "warp")) / ref / "run-stage.json"
    data = _read_stage(rec)
    if data is None:
        return None
    ts = _parse_ts(data.get("last_activity_at"))
    if ts is not None:
        return ts.timestamp()
    try:
        return rec.stat().st_mtime
    except OSError:
        return None


def owner_outlives_marker(root: Path, run_id: str) -> bool:
    """True when the run's owner session still holds it. With a terminal marker the owner holds only if it
    stamped `run-stage.json` after the marker went terminal: one that went quiet before it abandoned the run.
    Without a terminal marker this is `live_runs.run_owner_holds` unchanged."""
    from coordinator_core.warm import live_runs

    if not live_runs.run_owner_holds(root, run_id):
        return False
    marker = _terminal_marker(root, run_id)
    if marker is None:
        return True
    transition = _marker_transition_time(root, run_id, marker)
    activity = _stage_activity_time(root, run_id)
    if transition is None or activity is None:
        return True
    return activity > transition


def _terminal_release(root: Path, blocker: dict) -> Optional[bool]:
    """None when the blocker is not a `run_end` over a terminal marker; else whether that run has let go: False while a fire is live or the owner stamped the run after the marker."""
    from coordinator_core.ops.dispatch_emit import halted_run

    ref = str(blocker.get("ref") or "")
    if blocker.get("kind", "run_end") != "run_end" or not ref or ref.startswith(blocker_check.SPOOL_REF_PREFIX):
        return None
    if _terminal_marker(root, ref) is None:
        return None
    return not (halted_run.fire_live(root, ref) or owner_outlives_marker(root, ref))


def _owner_halted(root: Path, blocker: dict) -> bool:
    """True when a `run_end` blocker's run holds a terminal marker (halted, superseded, landed or closed): a terminal run holds nothing, so the entry behind it releases. Only `resumed` holds. A live fire holds, and so does an owner that stamped the run after the marker."""
    return _terminal_release(root, blocker) is True


def evaluate(root: object, header: dict) -> str:
    """`ready` when every blocker has cleared (or `on_blocker_dead: proceed` and the rest cleared), `dead` while a
    dead blocker's PM flag stands, else `held`. Spawns nothing; its one write is the PM flag and marker for a newly dead set
    (`_surface_dead`). A blocker that cannot be evaluated stays held."""
    base = Path(str(root))
    proceed = header.get("on_blocker_dead") == "proceed"
    dead: list = []
    waiting = False
    for blocker in stage_wait.typed_blockers(header):
        try:
            released = _terminal_release(base, blocker)
        except Exception:  # noqa: BLE001 -- an unreadable terminal marker falls through to the blocker check
            released = None
        if released:
            continue
        if released is False:
            # trap: the blocker check reads a driven-but-terminal run as ended, which would fire the entry.
            waiting = True
            continue
        try:
            verdict = blocker_check.evaluate(base, blocker)
        except Exception:  # noqa: BLE001 -- an unevaluable blocker holds the entry; it never fires it
            waiting = True
            continue
        if verdict.state == blocker_check.DEAD:
            dead.append(blocker)
        elif verdict.state != blocker_check.CLEARED:
            waiting = True
    if dead and not proceed:
        return _surface_dead(base, str(header.get("spool_id") or ""), dead)
    return HELD if waiting else READY


def _load_cache(root: Path) -> dict:
    cache = blocker_check.read_commit_cache(root)
    if not isinstance(cache.get("entries"), dict):
        cache["entries"] = {}
    return cache


def _run_git(root: Path, args: list) -> Optional[str]:
    """stdout of one `git` call in `root`; None on a non-zero exit, a timeout or a spawn error."""
    done = run_git(
        ["--no-optional-locks", "-c", "core.quotepath=off", "-C", str(root), *args],
        timeout=0.5,
    )
    return done.stdout if done.returncode == 0 else None


def _parse_log(text: str) -> dict:
    """`{sha: {parents, files}}` in log order from `--format=%x01%H %P --name-only`."""
    commits: dict = {}
    current = None
    for line in text.splitlines():
        if line.startswith("\x01"):
            parts = line[1:].split()
            if not parts:
                current = None
                continue
            current = {"parents": parts[1:], "files": set()}
            commits[parts[0]] = current
        elif line and current is not None:
            current["files"].add(line)
    return commits


def _reach(commits: dict, start: str, stop: str) -> tuple[set, bool]:
    """Commits reachable from `start` inside `commits`, and whether an edge into `stop` was seen."""
    seen: set = set()
    saw_stop = False
    stack = [start]
    while stack:
        sha = stack.pop()
        if sha in seen or sha not in commits:
            continue
        seen.add(sha)
        for parent in commits[sha]["parents"]:
            saw_stop = saw_stop or parent == stop
            stack.append(parent)
    return seen, saw_stop


def _touches(files: set, path: str) -> bool:
    prefix = path + "/"
    return any(f == path or f.startswith(prefix) for f in files)


def _resolve_paths(root: Path, todo: dict, results: dict, moment: float) -> None:
    """Judge path blockers `{identity: blocker}` with one `git log HEAD --not <oldest base>`; a blocker whose base
    that range cannot cut (not the oldest base, nor a descendant of it inside the output) is judged by a recursive
    call over the rest, so the git calls are bounded by the number of unrelated base chains.

    trap: passing every base to one `--not` would hide commits a newer base contains."""
    if not todo:
        return
    oldest = min(todo, key=lambda i: (todo[i].get("base_at") or 0.0, i))
    base = todo[oldest]["base"]
    text = _run_git(
        root, ["log", "--no-renames", "--name-only", "--format=%x01%H %P", "HEAD", "--not", base]
    )
    if text is None:
        for ident, blocker in todo.items():
            if blocker["base"] == base:
                results[ident] = {"state": "pending", "reason": "git-failed", "at": moment}
        _resolve_paths(root, {i: b for i, b in todo.items() if b["base"] != base}, results, moment)
        return
    commits = _parse_log(text)
    rest: dict = {}
    for ident, blocker in todo.items():
        if blocker["base"] == base:
            hidden: set = set()
        else:
            hidden, saw_oldest = _reach(commits, blocker["base"], base)
            if blocker["base"] not in commits or not saw_oldest:
                rest[ident] = blocker
                continue
        path = blocker_check.commit_ref_path(blocker["ref"])
        hit = next((sha for sha, c in commits.items() if sha not in hidden and _touches(c["files"], path)), None)
        results[ident] = {"state": "cleared", "sha": hit, "at": moment} if hit else {"state": "live", "at": moment}
    _resolve_paths(root, rest, results, moment)


def _resolve_shas(root: Path, todo: dict, results: dict, moment: float) -> None:
    """Judge sha blockers with `rev-list --ignore-missing --no-walk` (existence) and `rev-list <existing> --not HEAD`
    (a listed sha is not an ancestor of HEAD); a missing sha stays live."""
    if not todo:
        return
    shas = sorted({b["ref"] for b in todo.values()})
    listed = _run_git(root, ["rev-list", "--ignore-missing", "--no-walk", *shas])
    if listed is None:
        failed = {"state": "pending", "reason": "git-failed", "at": moment}
        results.update({ident: failed for ident in todo})
        return
    existing = sorted(set(listed.split()) & set(shas))
    behind = _run_git(root, ["rev-list", *existing, "--not", "HEAD"]) if existing else ""
    if behind is None:
        results.update({ident: {"state": "pending", "reason": "git-failed", "at": moment} for ident in todo})
        return
    not_ancestors = set(behind.split())
    for ident, blocker in todo.items():
        sha = blocker["ref"]
        if sha in existing and sha not in not_ancestors:
            results[ident] = {"state": "cleared", "sha": sha, "at": moment}
        else:
            results[ident] = {"state": "live", "at": moment}


def _refresh_root(root: Path, blockers: list, now: Optional[float]) -> bool:
    cache_path = blocker_check.commit_cache_path(root)
    if cache_path is None:
        return False
    cache = _load_cache(root)
    entries: dict = cache["entries"]
    wanted = {i: b for b in blockers if (i := blocker_check.commit_identity(b)) is not None}
    open_ = {i: b for i, b in wanted.items() if (entries.get(i) or {}).get("state") != "cleared"}
    if not open_:
        return False
    moment = time.time() if now is None else now
    signature = git_signature(root)
    new = {i: b for i, b in open_.items() if i not in entries}
    recheck = signature != cache.get("sig") and moment - float(cache.get("checked_at") or 0.0) >= COMMIT_REFRESH_MIN_S
    todo = open_ if recheck else new
    if not todo:
        return False
    head = head_sha(root)
    results: dict = {}
    paths: dict = {}
    shas: dict = {}
    for ident, blocker in todo.items():
        if ident.startswith("sha:"):
            if blocker["ref"] == head:
                results[ident] = {"state": "cleared", "sha": head, "at": moment}
            else:
                shas[ident] = blocker
        elif blocker["base"] == head:
            results[ident] = {"state": "live", "at": moment}
        else:
            paths[ident] = blocker
    ran = bool(paths or shas)
    _resolve_paths(root, paths, results, moment)
    _resolve_shas(root, shas, results, moment)
    entries.update(results)
    if len(entries) > CACHE_ENTRIES_MAX:
        for ident in [i for i, e in entries.items() if e.get("state") == "cleared"][: len(entries) - CACHE_ENTRIES_MAX]:
            del entries[ident]
    failed = any(r.get("state") == "pending" for r in results.values())
    if recheck:
        cache["checked_at"] = moment
        if not failed:
            cache["sig"] = signature
    if not failed:
        cache.setdefault("sig", signature)
    cache.setdefault("checked_at", moment)
    from coordinator_core.atomic_replace import atomic_write_bytes

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(cache_path, json.dumps(cache, sort_keys=True).encode("utf-8"), preserve_mode=False)
    return ran


_WAIT_BLOCKER_RACY_NS = 2_000_000_000
_WAIT_BLOCKER_CACHE_MAX = 512
_WAIT_BLOCKER_CACHE: dict = {}


def _wait_commit_blockers(path: Path) -> list[dict]:
    """`commit_landed` blockers of the unstarted stage_wait record at `path`, parsed once per stat change.

    A record stamped within `_WAIT_BLOCKER_RACY_NS` of the read is re-read next call, not kept."""
    try:
        stat = path.stat()
    except OSError:
        return []
    sig = (stat.st_mtime_ns, stat.st_size)
    key = str(path)
    kept = _WAIT_BLOCKER_CACHE.get(key)
    if kept is not None and kept[0] == sig:
        return list(kept[1])
    try:
        wait = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found: list[dict] = []
    if isinstance(wait, dict) and not wait.get("started"):
        found = [b for b in stage_wait.typed_blockers(wait) if b.get("kind") == "commit_landed"]
    if time.time_ns() - stat.st_mtime_ns > _WAIT_BLOCKER_RACY_NS:
        if len(_WAIT_BLOCKER_CACHE) >= _WAIT_BLOCKER_CACHE_MAX:
            _WAIT_BLOCKER_CACHE.pop(next(iter(_WAIT_BLOCKER_CACHE)))
        _WAIT_BLOCKER_CACHE[key] = (sig, found)
    return list(found)


def commit_blockers(root: str, entries: Optional[list] = None) -> list[dict]:
    """Every `commit_landed` blocker of the held `entries` (read from `root` when None) or an unstarted stage_wait record under `root`.

    An absent wait directory costs nothing; a wait record is parsed only when its (mtime_ns, size) moved."""
    entries = held_entries(root) if entries is None else entries
    out = [
        b for _, header in entries for b in stage_wait.typed_blockers(header) if b.get("kind") == "commit_landed"
    ]
    directory = stage_wait._wait_dir(Path(root))
    if directory is None:
        return out
    _watch(directory)
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return out
    for name in names:
        _watch(directory / name)
        out.extend(_wait_commit_blockers(directory / name))
    return out


def _watch(path: object) -> None:
    """Record `path` in the idle-watch recording of the leg now running; a no-op outside one."""
    from coordinator_core.warm import idle_watch

    idle_watch.note_path(path)


def _unknown() -> None:
    from coordinator_core.warm import idle_watch

    idle_watch.note_unknown()


def _watch_git(root: Path) -> None:
    """Record every file `git_signature` and `head_sha` read."""
    dirs = _git_dirs(root)
    _watch(Path(root) / ".git")
    if dirs is None:
        return
    gitdir, common = dirs
    for path in (gitdir / "logs" / "HEAD", gitdir / "HEAD", common / "packed-refs"):
        _watch(path)
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return
    if head.startswith("ref:"):
        ref = head[len("ref:"):].strip()
        _watch(gitdir / ref)
        _watch(common / ref)


def watch_commits(root: str, entries: Optional[list] = None) -> bool:
    """Record what the `commit_landed` verdicts of `root` depend on: the wait records, the cache, and the git refs once every open blocker is judged at the current HEAD.

    Until then (a blocker the cache has not judged, a failed judgement, HEAD moved since the last one, or a blocker naming another `repo`) the leg is marked unknown so the next tick runs: `refresh_commits` ignores a HEAD change within `COMMIT_REFRESH_MIN_S` of its last run."""
    base = Path(str(root))
    blockers = commit_blockers(str(root), entries)
    if not blockers:
        return False
    cache_path = blocker_check.commit_cache_path(base)
    if cache_path is not None:
        _watch(cache_path)
    if any(b.get("repo") is not None for b in blockers):
        _unknown()
        return True
    cache = _load_cache(base)
    cached: dict = cache["entries"]
    idents = {i for b in blockers if (i := blocker_check.commit_identity(b)) is not None}
    open_ = [i for i in idents if (cached.get(i) or {}).get("state") != "cleared"]
    if not open_:
        return True
    _watch_git(base)
    if any(i not in cached or (cached[i] or {}).get("state") == "pending" for i in open_) or cache.get("sig") != git_signature(base):
        _unknown()
    return True


def watch_blockers(root: str, header: dict) -> None:
    """Record what `evaluate` of the held entry `header` reads, other than the commit cache.

    A blocker on a run (`run_end`, `run_landed`, or a `spool:` ref whose entry minted a run) reads token, marker, stage, fire and session state with time bounds: it marks the leg unknown. Every other kind reads the files named here."""
    base = Path(str(root))
    spool_id = str(header.get("spool_id") or "")
    if spool_id:
        flagged = Path(record.entry_path(str(root), spool_id, FLAGGED_SUFFIX))
        _watch(flagged)
        if flagged.exists():
            try:
                flag = pending_oracle.flag_path(base, spool_id, FLAG_ROW)
                _watch(flag)
                _watch(flag.with_name(flag.name[: -len(".json")] + pending_oracle._CLOSED_SUFFIX))
            except Exception:  # noqa: BLE001 -- an unlocatable flag cannot be watched
                _unknown()
    for blocker in stage_wait.typed_blockers(header):
        kind, ref = blocker.get("kind", "run_end"), blocker.get("ref")
        if blocker.get("repo") is not None:
            _unknown()
        elif kind in ("run_end", "run_landed") and isinstance(ref, str):
            if not ref.startswith(blocker_check.SPOOL_REF_PREFIX):
                _unknown()
                continue
            sid = ref[len(blocker_check.SPOOL_REF_PREFIX):]
            if not blocker_check._SPOOL_ID.fullmatch(sid):
                continue
            for suffix in (
                record.MINTED_SUFFIX, record.WITHDRAWN_SUFFIX, record.LEGACY_WITHDRAWN_SUFFIX,
                record.PENDING_SUFFIX, record.CLAIMED_SUFFIX,
            ):
                _watch(record.entry_path(str(root), sid, suffix))
            if blocker_check.spool_minted_run(base, ref):
                _unknown()
        elif kind == "file_state" and isinstance(ref, str) and ref:
            pure = blocker_check.commit_ref_path(ref)
            if pure is not None:
                _watch(base / pure)
        elif kind == "oracle_check" and isinstance(ref, str) and isinstance(blocker.get("row"), str):
            try:
                _watch(pending_oracle.flag_path(base, ref, blocker["row"]))
            except (OSError, ValueError):
                _unknown()
        elif kind == "remote_run" and isinstance(ref, str):
            path = blocker_check.remote_result_path(base, ref)
            if path is not None:
                _watch(path)


def refresh_commits(root: object, *, now: Optional[float] = None) -> bool:
    """Refresh the `commit_landed` cache for the held entries and parked records under `root`; True when git ran.

    Git runs only for a blocker the cache has not judged, or, once 60 s have passed, after HEAD's signature
    changed. An unchanged HEAD with no new blocker spawns nothing. A blocker naming a `repo` is judged against
    that repo's own cache."""
    repo = str(root)
    groups: dict = {}
    for blocker in commit_blockers(repo):
        served = blocker_check._served_root(blocker.get("repo")) if blocker.get("repo") is not None else None
        groups.setdefault(str(served or repo), []).append(blocker)
    ran = False
    for group_root, blockers in groups.items():
        ran = _refresh_root(Path(group_root), blockers, now) or ran
    return ran
