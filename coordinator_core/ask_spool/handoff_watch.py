"""One private ticket and one checkout receipt for a native Workflow handoff.

A ticket permits inspection of one run only. It never registers a repository. An owner that may still be there
is told to start its run; nothing is started for it.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from coordinator_core.ops.dispatch_emit import handoff_start

DAY = 86400
_BATCH = 8


def directory() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "state" / "native-handoffs"


def _folder(root: object) -> str:
    """One spelling per checkout: Windows callers name the same drive as `d:` and `D:`."""
    return os.path.normcase(os.path.abspath(str(root)))


def ticket(root: Path, run_id: str) -> Path:
    key = os.fsencode(_folder(root)) + b"\0" + run_id.encode()
    return directory() / (hashlib.sha256(key).hexdigest() + ".json")


def _read(path: Path) -> dict | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            return {}
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return {}


def _write(path: Path, data: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    atomic_write_bytes(path, json.dumps(data, sort_keys=True).encode(), preserve_mode=False, sweep=False)


def _script(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    return root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"


def _digest(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular run script")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def watch_owner(root: Path, run_id: str, stage: dict, state: dict) -> None:
    """An early grant can precede the ready message. It can only earn a reminder."""
    from coordinator_core.warm.recovery_roots import served_root_excluded

    target = ticket(root, run_id)
    if target.exists() or not root.is_absolute() or served_root_excluded(root):
        return
    original = stage.get("submitter_session_id") or stage.get("session_id")
    if not original or (original not in (state.get("direct_owner"), state.get("initial_owner"))
                        and not handoff_start._previous_delivery(run_id, original)):
        return
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(target, dict(root=str(root), run_id=run_id, ready_at=state["claimed_at"], notify_only=True))


def withdraw_owner(root: Path, run_id: str, grant: dict) -> None:
    """Withdraw only this failed grant's reminder. A ready ticket still belongs to the handoff."""
    path = ticket(root, run_id)
    if _read(path) == dict(root=str(root), run_id=run_id, ready_at=grant["claimed_at"], notify_only=True):
        path.unlink(missing_ok=True)


def remember(root: Path, run_id: str, recipient: str, now: float, script_path: str) -> None:
    from coordinator_core.agent_pipe import roster
    from coordinator_core.ops.dispatch_emit import ask_contract, run_token
    from coordinator_core.warm.recovery_roots import served_root_excluded

    if not root.is_absolute() or served_root_excluded(root):
        return
    rd = ask_contract.record_dir(root, run_id)
    if not rd.is_dir():
        return
    owner = (roster.resolve(recipient) or {}).get("id") or recipient
    target = ticket(root, run_id)
    marker = rd / handoff_start.READY
    script = _script(root, run_id)
    if os.path.abspath(root / script_path) != os.path.abspath(script):
        return
    sha = _digest(script)
    with ask_contract.run_stage_section(rd):
        stage = ask_contract.read_run_stage(root, run_id) or {}
        if (stage.get("stage") != "minted" or handoff_start.driver(stage)
                or (stage.get("submitter_session_id") or stage.get("session_id")) != owner
                or handoff_start.busy(handoff_start.recovery(rd))
                or marker.exists()):
            return
        # A failed direct grant can leave its reminder but no claim. Only a real ready delivery replaces it.
        previous = _read(target)
        if previous is not None and not (previous.get("notify_only") is True
                                         and previous.get("run_id") == run_id and previous.get("root") == str(root)):
            return
        token = run_token._read_rec(root, run_id) or {}
        proof = dict(run_id=run_id, owner=owner, ready_at=now, started_at=stage.get("started_at"),
                     minted_at=token.get("minted_at"), script_sha256=sha)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write(target, dict(proof, root=str(root)))
        _write(marker, proof)


def _clock_origin(entry: dict) -> float | None:
    ready, held = entry.get("ready_at"), entry.get("held_seconds", 0)
    if type(ready) in (float, int) and ready > 0 and type(held) in (float, int) and held >= 0:
        return ready + held
    return None


def _pause(path: Path, entry: dict, hold: Path, now: float) -> None:
    """Only the private timer changes. Do not touch the checkout or renew the start evidence."""
    if not entry or "paused_at" in entry:
        return
    origin = _clock_origin(entry)
    if origin is None or origin > now:
        return
    try:
        at = max(origin, min(hold.stat().st_mtime, now))
    except OSError:
        at = now
    if _read(path) == entry:
        _write(path, dict(entry, paused_at=at))


def _pair(root: Path, run_id: str, rd: Path) -> tuple[dict | None, dict | None]:
    return _read(rd / handoff_start.READY), _read(ticket(root, run_id))


def _may_be_there(root: Path, owner: str) -> bool:
    """Whether the start is the owner's: a Claude Code session that lives, or of which only a time is known, which
    proves no end. What cannot be read stands for "do not start"."""
    from coordinator_core.agent_pipe import roster
    from coordinator_core.session import liveness

    try:
        live, basis = liveness.session_live_with_basis(owner, cwd=str(root))
        if not live and basis not in ("recency-window", "recency-window-mtime"):
            return False
        return ((roster.resolve(owner) or {}).get("kind") or "claude") == "claude"
    except Exception:  # noqa: BLE001 - an unreadable witness is no death verdict
        return True


def _valid(root: Path, run_id: str, marker: dict, entry: dict, stage: dict) -> bool:
    from coordinator_core.ops.dispatch_emit import run_token

    entry = {k: v for k, v in entry.items() if k not in ("held_seconds", "told")}
    if not (marker and entry and not entry.get("notify_only")
            and _folder(entry.get("root")) == _folder(root) and entry == dict(marker, root=entry["root"])
            and marker.get("run_id") == run_id and marker.get("owner")
            and marker["owner"] == (stage.get("submitter_session_id") or stage.get("session_id"))
            and marker.get("started_at") == stage.get("started_at")
            and type(marker.get("ready_at")) in (float, int)):
        return False
    token = run_token._read_rec(root, run_id) or {}
    if not marker.get("minted_at") or token.get("minted_at") != marker["minted_at"]:
        return False
    try:
        return marker.get("script_sha256") == _digest(_script(root, run_id))
    except (OSError, ValueError):
        return False


def _retire(root: Path, run_id: str, rd: Path) -> None:
    marker = rd / handoff_start.READY
    if rd.is_dir() and _read(marker) != {"retired": True}:
        _write(marker, {"retired": True})
    ticket(root, run_id).unlink(missing_ok=True)


def check(root: Path, run_id: str, stage: dict, now: float, *, deliver: bool = True) -> dict | None:
    """None for an unrelated run, {} to leave it down, a checked proof to consider starting."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, run_hold
    from coordinator_core.ops.workflow_fire.native_route import minted_start_command

    rd = ask_contract.record_dir(root, run_id)
    marker, entry = _pair(root, run_id, rd)
    if marker is None and entry is None:
        return None
    if marker == {"retired": True} and not (entry or {}).get("notify_only"):
        if entry is not None and deliver:
            ticket(root, run_id).unlink(missing_ok=True)
        return {}
    owner = stage.get("submitter_session_id") or stage.get("session_id")
    checkout_hold = auto_resume_gate.held(root)
    if checkout_hold or run_hold.blocks_launch(root, run_id):
        if entry and deliver:
            hold = root / checkout_hold if checkout_hold else rd / run_hold.HELD_FILE
            _pause(ticket(root, run_id), entry, hold, now)
        return {}
    at = _clock_origin(entry or marker or {})
    if entry and "paused_at" in entry:
        since = entry["paused_at"]
        path = ticket(root, run_id)
        if not deliver or _read(path) != entry:
            return {}
        if at is not None and type(since) in (int, float) and at <= since <= now:
            entry.pop("paused_at")
            entry["held_seconds"] = entry.get("held_seconds", 0) + (now - since)
            _write(path, entry)
            at = _clock_origin(entry)
        else:
            at = None
    expired = at is not None and now - at >= DAY
    if not stage or stage.get("stage") != "minted" or not drain._never_launched_candidate(root, run_id, stage):
        if deliver:
            _retire(root, run_id, rd)
        return {}
    if auto_resume_gate.barred(root, run_id):
        if deliver and (expired or auto_resume_gate.landed(root, run_id)):
            _retire(root, run_id, rd)
        return {}
    state = handoff_start.recovery(rd)
    if state.get("fired") or state.get("notified_at") or not handoff_start._unlaunched(
        root, run_id, stage, state.get("owner") or owner, state.get("previous_owners", ()),
    ):
        if deliver:
            _retire(root, run_id, rd)
        return {}
    valid_time = type(at) in (float, int) and 0 < at <= now
    waiting = valid_time and now - at < drain.NEVER_LAUNCHED_SECONDS
    if handoff_start.busy(state):
        if waiting and state.get("starting") == "owner":
            return {}
        if deliver:
            handoff_start.remind(root, run_id, now, drain.NEVER_LAUNCHED_SECONDS)
            if expired or handoff_start.recovery(rd).get("notified_at"):
                _retire(root, run_id, rd)
        return {}
    if waiting:
        return {}
    from coordinator_core import warp_live

    if warp_live.workflow_refused(root, run_id, native_handoff=True):
        if deliver:
            _retire(root, run_id, rd)
        return {}
    if expired or not valid_time or not _valid(root, run_id, marker or {}, entry or {}, stage):
        if deliver:
            why = "expired" if expired else "could not be verified"
            text = f"The handoff for {run_id} {why}. Check the run before using {minted_start_command(run_id)}."
            if handoff_start.notify(root, run_id, owner, "unverified", text) or expired:
                _retire(root, run_id, rd)
        return {}
    if _may_be_there(root, marker["owner"]):
        if deliver and not entry.get("told") and _read(ticket(root, run_id)) == entry:
            text = (f"Run {run_id} waits for its session, and the engine does not start it while that session lives. "
                    f"Start it with {minted_start_command(run_id)}.")
            if handoff_start.notify(root, run_id, owner, "kept", text):
                _write(ticket(root, run_id), dict(entry, told=now))
        return {}
    return marker


def _visit(path: Path, now: float) -> float | None:
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import ask_contract, run_token
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import (
        HOLD_MARKER_PARTS, automatic_recovery_held, repo_root_is_checkout,
    )
    from coordinator_core.warm.recovery_roots import eligible

    entry = _read(path) or {}
    run_id, raw = entry.get("run_id"), entry.get("root")
    if (not isinstance(raw, str) or not isinstance(run_id, str) or not drain._SAFE_NAME.fullmatch(run_id)
            or not run_id.startswith(drain._NEVER_LAUNCHED_PREFIXES) or not Path(raw).is_absolute()):
        if now - path.lstat().st_mtime >= DAY:
            path.unlink(missing_ok=True)
        return
    root = Path(raw)
    if ticket(root, run_id) != path or not repo_root_is_checkout(root):
        path.unlink(missing_ok=True)
        return
    if automatic_recovery_held(root):
        _pause(path, entry, root.joinpath(*HOLD_MARKER_PARTS), now)
        return
    if not eligible(root, frozenset({root})):
        if now - float(entry.get("ready_at") or 0) >= DAY:
            path.unlink(missing_ok=True)
        return
    stage = ask_contract.read_run_stage(root, run_id) or {}
    proof = check(root, run_id, stage, now)
    if not proof:
        at = _clock_origin((_read(path) or {}) if "paused_at" in entry else entry)
        if type(at) in (float, int) and 0 < at <= now < at + drain.NEVER_LAUNCHED_SECONDS:
            return at + drain.NEVER_LAUNCHED_SECONDS
        return None
    held = run_token.held_records(root)

    def superseders():
        names = [name for name, stamp in drain._dir_listing(root / ask_contract.RECORD_DIR_ROOT) or ()
                 if name.startswith("warp-") and now - stamp <= drain.MINTED_SWEEP_LOOKBACK_SECONDS]
        return drain._superseders(root, names)

    counts = dict(never_launched=0, refired=0, closed=0)
    drain._handle_never_launched(root, run_id, stage, now, now - proof["ready_at"], lambda: held,
                                 drain._default_fire, counts, [1], superseders=superseders)


class Pending:
    """Single listener, bounded traversal. A quiet empty folder costs one stat."""
    def __init__(self):
        self._entries = None
        self._next = None
        self._stamp = None
        self._again = 0.0

    def _advance(self) -> bool:
        self._next = next(self._entries, None)
        if self._next is None:
            self._entries.close()
            self._entries = None
            return False
        return True

    def due(self, now: float) -> bool:
        if self._next is not None:
            return True
        root = directory()
        try:
            st = root.stat()
        except FileNotFoundError:
            return False
        stamp = (root, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
        if self._stamp == stamp and now < self._again:
            return False
        self._entries = os.scandir(root)
        self._stamp = stamp
        self._again = float("inf")
        return self._advance()

    def visit(self, now: float) -> None:
        for _ in range(_BATCH):
            entry = self._next
            try:
                if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    self._again = min(self._again, now + 15)
                    due = _visit(Path(entry.path), now)
                    if due is not None:
                        self._again = min(self._again, due)
            except (OSError, ValueError, RuntimeError):
                pass
            if not self._advance():
                break
