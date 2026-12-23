"""SSH box transport: detect sessions on a remote box and relay a cross-box send over SSH.

A box record (``box_registry`` row) may carry ``transport: {kind: "ssh", host, invoke}``; the
default kind ``fs`` is the loopback path and is not handled here. ``invoke`` is the far box's
absolute path to its settings-home ``bin/coordinator-invoke`` (a non-interactive ssh session
loads no PATH). Optional row fields: ``remote_shell`` ("posix" default; "cmd" for a Windows far
box, whose OpenSSH runs the command through cmd.exe) and ``ssh`` (pinned path of the local ssh
binary), ``identity_file`` (a pinned key: the call adds ``-i <key> -o IdentitiesOnly=yes`` so
agent keys cannot exhaust the far box's MaxAuthTries) and ``tunnel_host`` (tried once, only after
ssh itself failed with exit 255 on ``host``). Both calls run the far box's own engine op through
``<ssh> -o BatchMode=yes -o ConnectTimeout=<n> <host> <invoke> <op> <json>``: no remote glob, no
local filesystem reach. The ssh child is spawned argv-form (never a shell); the ``runner``
parameter is injectable so tests spawn nothing. A remote round trip is outside the 500ms process
bar; callers run these off the hot path.

Containment (enforced in ``_remote_invoke`` and re-checked in ``_run``, refusal is a reason):
    - the host must be the ssh host (or ``tunnel_host``) of a ``box_registry`` row for the same
      ``box_id``, with the row's own ``invoke``, ``remote_shell``, ``ssh``, ``identity_file`` and
      ``tunnel_host``; an option-like ``identity_file`` or ``tunnel_host`` is refused;
    - the only remote command is that row's registered ``coordinator-invoke`` with an allowlisted op
      (``ALLOWED_OPS`` or a ``policy.remote_safe`` op), quoted for the row's remote shell;
    - argv-form with ``-o BatchMode=yes -o ConnectTimeout=<n>`` (keyed: led by
      ``-i <key> -o IdentitiesOnly=yes``);
    - at most one in-flight call per box and ``RATE_MAX_CALLS`` per ``RATE_WINDOW_S`` per box,
      fleet-wide on this machine: an O_EXCL lock file per box (a dead holder or an expired lock is
      reclaimed) and a shared rate-window file, both under ``box_registry.lock_dir()``; a refused
      ssh still spends its rate token, and a tunnel retry is admitted (and spends) as its own call.

Negative-spec:
    - Never raises: a failure is ``{"ok": False, "state": "unknown", "reason": ...}``; an
      empty session list is never returned for an unreachable box.
    - Every ssh call goes through ``_run`` (the single sanctioned spawn site), including
      ``run_remote_payload``'s stdin-carrying call.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import box_registry
from coordinator_core.win_portability import no_console_creationflags

DEFAULT_TIMEOUT_S = 30.0

#: Ops this module itself issues; the fallback's ops are admitted by ``policy.remote_safe``.
ALLOWED_OPS: frozenset = frozenset(
    {
        "session.peer_roster",
        "groupem.box_send",
        "groupem.suite_grant_receive",
        "groupem.box_key_pin",
        "groupem.suite_grant_revoke_receive",
        "groupem.box_key_pin_from_peer",
        "groupem.roll_call_reply",
        "groupem.admission_spool_read",
        # Issued by coordinator_core.percolate.fleet_adoption.
        "fleet.klabauter_freshness",
        "test_leg.remote_run",
        "test_leg.remote_poll",
        "agent_leg.remote_run",
        "agent_leg.remote_poll",
    }
)
RATE_MAX_CALLS = 12
RATE_WINDOW_S = 60.0
CONNECT_TIMEOUT_S = 10.0
LOCK_GRACE_S = 10.0

Runner = Callable[..., "subprocess.CompletedProcess"]

_clock: Callable[[], float] = time.time
_INVOKE_NAMES = frozenset({"coordinator-invoke", "coordinator-invoke.exe", "coordinator-invoke.cmd"})
_CMD_UNSAFE = re.compile(r'[&|<>^%!"]')
_CMD_JSON_ESCAPES = {c: "\\u%04x" % ord(c) for c in '&|<>^%!()'}


def _lock_path(box_id: str) -> Path:
    return box_registry.lock_dir() / f"{box_id}.lock"


def _rate_path(box_id: str) -> Path:
    return box_registry.lock_dir() / f"{box_id}.rate.json"


def _reset_limits() -> None:
    """Forget lock and rate state for every box (tests)."""
    try:
        names = os.listdir(box_registry.lock_dir())
    except OSError:
        return
    for name in names:
        try:
            os.unlink(box_registry.lock_dir() / name)
        except OSError:
            pass


def _own_start_epoch() -> int:
    try:
        import psutil

        return int(psutil.Process().create_time())
    except Exception:
        return 0


def _holder_stale(holder: dict) -> bool:
    """True when the lock's holder is provably dead or its hold has expired; any doubt is alive."""
    try:
        if float(holder["expires"]) < _clock():
            return True
        epoch = int(holder["start_epoch"])
        if not epoch:
            return False
        from coordinator_core.session import core

        return not core.stable_pid_alive(holder["pid"], "", str(epoch))
    except Exception:
        return False


def _read_holder(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _unreadable_lock_aged(path: Path) -> bool:
    """A lock file with no parseable holder (writer died between create and write) is reclaimable once older than any live hold."""
    try:
        return _clock() - path.stat().st_mtime > DEFAULT_TIMEOUT_S + LOCK_GRACE_S
    except OSError:
        return False


def _reclaim(path: Path, observed: Optional[dict]) -> bool:
    """Remove the stale lock ``observed`` by renaming it aside; a lock that changed hands meanwhile is put back and refused."""
    current = _read_holder(path)
    if (current or {}).get("nonce") != (observed or {}).get("nonce"):
        return False
    aside = path.with_name(f"{path.name}.reclaim.{uuid.uuid4().hex}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    taken = _read_holder(aside)
    same = (taken is None and observed is None) or (
        taken is not None and observed is not None and taken.get("nonce") == observed.get("nonce")
    )
    if not same:
        # Residual race: if a new holder created the lock after our rename, the link fails and the
        # displaced holder loses its lock; the refusal still returns False (over-admits at most once).
        try:
            os.link(aside, path)
        except OSError:
            pass
    try:
        os.unlink(aside)
    except OSError:
        pass
    return same


def _acquire(box_id: str, hold_s: float) -> "tuple[Optional[str], Optional[str]]":
    """Take the box's cross-process lock: ``(nonce, None)`` or ``(None, refusal reason)``."""
    path = _lock_path(box_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None, "box_lock_unavailable"
    nonce = uuid.uuid4().hex
    record = json.dumps(
        {
            "pid": os.getpid(),
            "start_epoch": _own_start_epoch(),
            "nonce": nonce,
            "expires": _clock() + hold_s + LOCK_GRACE_S,
        }
    )
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except (FileExistsError, PermissionError):
            holder = _read_holder(path)
            if holder is None:
                if not _unreadable_lock_aged(path):
                    return None, "box_busy"
            elif not _holder_stale(holder):
                return None, "box_busy"
            if not _reclaim(path, holder):
                return None, "box_busy"
            continue
        except OSError:
            return None, "box_lock_unavailable"
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(record)
        return nonce, None
    return None, "box_busy"


def _unlock(box_id: str, nonce: str) -> None:
    path = _lock_path(box_id)
    holder = _read_holder(path)
    if holder is not None and holder.get("nonce") == nonce:
        try:
            os.unlink(path)
        except OSError:
            pass


def _spend_rate_token(box_id: str) -> Optional[str]:
    """Record one call in the shared window (caller holds the box lock); a refusal reason or None."""
    now = _clock()
    path = _rate_path(box_id)
    try:
        stamps = json.loads(path.read_text(encoding="utf-8"))
        window = [t for t in stamps if isinstance(t, (int, float)) and t <= now and now - t < RATE_WINDOW_S]
    except FileNotFoundError:
        window = []
    except (OSError, ValueError, TypeError):
        window = [now] * RATE_MAX_CALLS
        try:
            atomic_write_bytes(path, json.dumps(window).encode("utf-8"))
        except OSError:
            pass
    if len(window) >= RATE_MAX_CALLS:
        return "rate_limited"
    window.append(now)
    try:
        atomic_write_bytes(path, json.dumps(window).encode("utf-8"))
    except OSError:
        return "box_lock_unavailable"
    return None


def _admit(box_id: str, hold_s: float) -> "tuple[Optional[str], Optional[str]]":
    """Reserve the box's lock and one rate token: ``(nonce, None)`` or ``(None, refusal reason)``."""
    nonce, refused = _acquire(box_id, hold_s)
    if refused:
        return None, refused
    refused = _spend_rate_token(box_id)
    if refused:
        _unlock(box_id, nonce)
        return None, refused
    return nonce, None


def _registered(box: dict, host: str, invoke: str) -> Optional[str]:
    """None when ``box`` matches a ``box_registry`` row by id, host and invoke; else a refusal reason."""
    from coordinator_core.group_em import box_registry

    box_id = box.get("box_id")
    if not isinstance(box_id, str) or not box_id:
        return "box_not_registered"
    for row in box_registry.read_boxes():
        if row.get("box_id") != box_id:
            continue
        reg = row.get("transport")
        if (
            isinstance(reg, dict)
            and reg.get("kind") == "ssh"
            and reg.get("host") == host
            and reg.get("invoke") == invoke
            and reg.get("remote_shell", "posix") == (box.get("transport") or {}).get("remote_shell", "posix")
            and reg.get("ssh") == (box.get("transport") or {}).get("ssh")
            and reg.get("identity_file") == (box.get("transport") or {}).get("identity_file")
            and reg.get("tunnel_host") == (box.get("transport") or {}).get("tunnel_host")
        ):
            return None
        return "box_not_registered"
    return "box_not_registered"


def _op_allowed(op: str) -> bool:
    if op in ALLOWED_OPS:
        return True
    from coordinator_core.remote_engine import policy

    return policy.remote_safe(op)


def _shape_ok(argv: list) -> bool:
    """``<ssh> [-i <key> -o IdentitiesOnly=yes] -o BatchMode=yes -o ConnectTimeout=<n> <host> <remote>``."""
    if not (len(argv) in (7, 11) and isinstance(argv[0], str)):
        return False
    rest = argv[1:]
    if len(argv) == 11:
        if not (rest[0] == "-i" and not str(rest[1]).startswith("-") and rest[2:4] == ["-o", "IdentitiesOnly=yes"]):
            return False
        rest = rest[4:]
    return (
        re.split(r"[\\/]", argv[0])[-1] in box_registry.SSH_BINARY_NAMES
        and rest[0:2] == ["-o", "BatchMode=yes"]
        and rest[2] == "-o"
        and re.fullmatch(r"ConnectTimeout=\d{1,3}", str(rest[3])) is not None
        and not str(rest[4]).startswith("-")
    )


def _safe_arg(value: object) -> Optional[str]:
    if not isinstance(value, str) or not value or value.startswith("-"):
        return None
    return value


def _remote_command(shell: str, invoke: str, op: str, params: Optional[dict], stdin: bool = False) -> Optional[str]:
    """The single remote command string quoted for ``shell``; None when ``invoke`` cannot be quoted safely.

    ``stdin``: the op's params object is read from the call's stdin (``--params-file -``), not argv."""
    if stdin:
        if shell != "cmd":
            return shlex.quote(invoke) + " " + shlex.quote(op) + " --params-file -"
        if _CMD_UNSAFE.search(invoke) or _CMD_UNSAFE.search(op):
            return None
        return '"' + subprocess.list2cmdline([invoke, op, "--params-file", "-"]) + '"'
    text = json.dumps(params)
    if shell != "cmd":
        return shlex.quote(invoke) + " " + shlex.quote(op) + " " + shlex.quote(text)
    if _CMD_UNSAFE.search(invoke) or _CMD_UNSAFE.search(op):
        return None
    for ch, esc in _CMD_JSON_ESCAPES.items():
        text = text.replace(ch, esc)
    return '"' + subprocess.list2cmdline([invoke, op, text]) + '"'


def _run(argv: list, timeout: float, stdin_bytes: Optional[bytes] = None) -> "subprocess.CompletedProcess":
    if not _shape_ok(argv):
        raise ValueError("ssh argv outside the contained shape")
    if stdin_bytes is not None:
        raw = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            **no_console_creationflags(),
        )
        return subprocess.CompletedProcess(
            raw.args,
            raw.returncode,
            (raw.stdout or b"").decode("utf-8", "replace"),
            (raw.stderr or b"").decode("utf-8", "replace"),
        )
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )


def ssh_host(box: dict) -> Optional[str]:
    """The ssh host of ``box`` when its transport is ``{kind: ssh, host, ...}``; else None."""
    t = box.get("transport") if isinstance(box, dict) else None
    if not isinstance(t, dict) or t.get("kind") != "ssh":
        return None
    return _safe_arg(t.get("host"))


def _remote_invoke(
    box: dict, op: str, params: dict, runner: Optional[Runner], timeout: float,
    stdin_bytes: Optional[bytes] = None, memory: Optional[dict] = None,
) -> dict:
    host = ssh_host(box)
    if host is None:
        return _unknown("not_ssh_transport")
    invoke = box["transport"].get("invoke")
    if not isinstance(invoke, str) or not invoke:
        return _unknown("no_invoke_path")
    transport = box["transport"]
    shell = transport.get("remote_shell", "posix")
    if box_registry.transport_problem(transport):
        return _unknown("transport_row_invalid")
    ssh_bin = transport.get("ssh") or "ssh"
    if runner is None and shutil.which(ssh_bin) is None:
        return _unknown("ssh_absent")
    if re.split(r"[\\/]", invoke)[-1] not in _INVOKE_NAMES:
        return _unknown("invoke_not_coordinator_invoke")
    if not _op_allowed(op):
        return _unknown("op_not_allowed")
    not_registered = _registered(box, host, invoke)
    if not_registered:
        return _unknown(not_registered)
    remote = _remote_command(shell, invoke, op, params, stdin=stdin_bytes is not None)
    if remote is None:
        return _unknown("invoke_unquotable_for_shell")
    identity = transport.get("identity_file")
    tunnel = transport.get("tunnel_host")
    if (identity is not None and _safe_arg(identity) is None) or (
        tunnel is not None and _safe_arg(tunnel) is None
    ):
        return _unknown("transport_row_invalid")
    connect_s = max(1, math.ceil(min(timeout, CONNECT_TIMEOUT_S)))
    head = [ssh_bin] + (["-i", identity, "-o", "IdentitiesOnly=yes"] if identity else [])
    head += ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_s}"]
    hosts = [host] + ([tunnel] if tunnel and tunnel != host else [])
    if memory is not None:
        # Starts with the host that last answered; the other is dialled after ssh failed or timed out.
        first = int(memory.get("host_index") or 0) % len(hosts)
        for step in range(len(hosts)):
            at = (first + step) % len(hosts)
            res = _invoke_once(box["box_id"], head + [hosts[at], remote], runner, timeout, stdin_bytes)
            if res.get("reason") not in ("ssh_exit_255", "ssh_timeout"):
                # A local refusal (lock, rate cap, spawn failure) reached no host, so it pins none.
                if res.get("ok") or box_answered(res):
                    memory["host_index"] = at
                break
        return res
    for attempt, target in enumerate(hosts):
        res = _invoke_once(box["box_id"], head + [target, remote], runner, timeout, stdin_bytes)
        # LAN first; the tunnel is tried once, only after ssh itself failed (exit 255) on host.
        if res.get("reason") != "ssh_exit_255" or attempt == len(hosts) - 1:
            return res
    return res


def _invoke_once(
    box_id: str, argv: list, runner: Optional[Runner], timeout: float, stdin_bytes: Optional[bytes] = None
) -> dict:
    """One admitted ssh call (box lock plus one rate token) and its parsed reply."""
    nonce, refused = _admit(box_id, timeout)
    if refused:
        return _unknown(refused)
    try:
        call = runner or _run
        proc = call(argv, timeout) if stdin_bytes is None else call(argv, timeout, stdin_bytes)
    except subprocess.TimeoutExpired:
        return _unknown("ssh_timeout")
    except OSError as exc:
        return _unknown(f"ssh_spawn_failed:{type(exc).__name__}:{exc}")
    except ValueError:
        return _unknown("ssh_argv_refused")
    finally:
        _unlock(box_id, nonce)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-300:]
        return {**_unknown(f"ssh_exit_{proc.returncode}"), "stderr": tail}
    try:
        data: Any = json.loads(proc.stdout or "")
    except ValueError:
        return _unknown("bad_reply")
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"]
    elif isinstance(data, dict) and "error" in data and "jsonrpc" in data:
        return _unknown("remote_error")
    if not isinstance(data, dict):
        return _unknown("bad_reply")
    return {"ok": True, "reply": data}


def _unknown(reason: str) -> dict:
    """The never-raises failure reply."""
    return {"ok": False, "state": "unknown", "reason": reason}


def invoke_remote(
    box: dict,
    op: str,
    params: dict,
    runner: Optional[Runner] = None,
    *,
    timeout: float,
    memory: Optional[dict] = None,
) -> dict:
    """Run ``op`` on the far box's engine through ``_remote_invoke`` under the caller's ``timeout``.
    With ``memory`` (the caller's per-box dict) one ssh starts per call, a second only when the first
    host's ssh failed or timed out and the row names a tunnel host.

    ``timeout`` has no default: the caller sets the budget (``DEFAULT_TIMEOUT_S`` is too long for a
    fallback). Never raises; returns ``{"ok": True, "reply": {...}}`` or ``{"ok": False, "state":
    "unknown", "reason": ...}``. The caller decides whether ``op`` is safe to run remotely.
    """
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not timeout > 0
        or not isinstance(op, str)
        or not op
        or not isinstance(params, dict)
        or not isinstance(box, dict)
    ):
        return _unknown("bad_invoke_args")
    try:
        return _remote_invoke(box, op, params, runner, float(timeout), memory=memory)
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"invoke_failed:{type(exc).__name__}:{exc}")


def run_remote_payload(
    box: dict,
    op: str,
    stdin_bytes: bytes,
    runner: Optional[Runner] = None,
    *,
    timeout: float,
) -> dict:
    """``invoke_remote`` with the op's params JSON object read from ``stdin_bytes``; ``runner(argv, timeout, stdin_bytes)`` is injectable."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not timeout > 0
        or not isinstance(op, str)
        or not op
        or not isinstance(stdin_bytes, (bytes, bytearray))
        or not isinstance(box, dict)
    ):
        return _unknown("bad_invoke_args")
    try:
        return _remote_invoke(box, op, {}, runner, float(timeout), bytes(stdin_bytes))
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"invoke_failed:{type(exc).__name__}:{exc}")


def _relay_grant_command(envelope: dict) -> Optional[str]:
    """The relay's ``grant <grantee> <note> <ttl> <repo>`` command restating ``envelope``; None when it cannot.

    The far relay refuses any argv field that disagrees with the signed envelope, so every field is
    derived from the envelope, never supplied beside it.
    """
    from coordinator_core.group_em import suite_grant

    try:
        sid, box_id = envelope["grantee_session_id"], envelope["grantee_box_id"]
        issued = suite_grant._parse_iso(envelope["issued_at"])
        expires = suite_grant._parse_iso(envelope["expires_at"])
        note = str(envelope["note"]).strip()
        scope = envelope.get("scope_root")
    except (KeyError, TypeError):
        return None
    if issued is None or expires is None or not note or not isinstance(sid, str) or not isinstance(box_id, str):
        return None
    ttl, rem = divmod(round(expires - issued), 60)
    if rem or ttl <= 0 or (scope is not None and not (isinstance(scope, str) and scope)):
        return None
    return shlex.join(["grant", f"{box_id}:{sid}", note, str(ttl), scope or "-"])


def _run_relay(argv: list, timeout: float, stdin_text: str = "") -> "subprocess.CompletedProcess":
    """The single spawn site for the relay-key ssh: argv-form, the envelope line on stdin."""
    if not (
        len(argv) == 11
        and re.split(r"[\\/]", str(argv[0]))[-1] in box_registry.SSH_BINARY_NAMES
        and argv[1] == "-i"
        and not str(argv[2]).startswith("-")
        and argv[3:7] == ["-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
        and argv[7] == "-o"
        and re.fullmatch(r"ConnectTimeout=\d{1,3}", str(argv[8])) is not None
        and not str(argv[9]).startswith("-")
    ):
        raise ValueError("relay ssh argv outside the contained shape")
    return subprocess.run(
        argv,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        **no_console_creationflags(),
    )


def _relay_registered(box: dict, host: str, key: str) -> bool:
    for row in box_registry.read_boxes():
        if row.get("box_id") != box.get("box_id"):
            continue
        reg = row.get("transport")
        return (
            isinstance(reg, dict)
            and reg.get("kind") == "ssh"
            and reg.get("host") == host
            and reg.get("relay_key") == key
            and reg.get("ssh") == box["transport"].get("ssh")
        )
    return False


def _relay_revoke_command(envelope: dict) -> Optional[str]:
    """The relay's ``revoke <box>:<sid>`` command naming the grantee of the signed revoke ``envelope``."""
    try:
        sid, box_id = envelope["grantee_session_id"], envelope["grantee_box_id"]
    except (KeyError, TypeError):
        return None
    if not isinstance(sid, str) or not isinstance(box_id, str) or not sid or not box_id:
        return None
    return shlex.join(["revoke", f"{box_id}:{sid}"])


def _relay_keypin_command(payload: dict) -> Optional[str]:
    """The relay's ``keypin <box_id>`` command for ``payload`` (``{box_id, key_b64}``)."""
    try:
        box_id, key = payload["box_id"], payload["key_b64"]
    except (KeyError, TypeError):
        return None
    if not isinstance(box_id, str) or not box_id or box_id.startswith("-") or not isinstance(key, str) or not key:
        return None
    return shlex.join(["keypin", box_id])


def _deliver_grant_relay(box: dict, envelope: dict, runner: Optional[Callable], timeout: float) -> dict:
    """Hand ``envelope`` to the far box's ``unimatrix-relay`` ``grant`` mode over the box row's ``relay_key``."""
    command = _relay_grant_command(envelope)
    if command is None:
        return _unknown("grant_args_unrestatable")
    return _relay_deliver(box, command, json.dumps(envelope, separators=(",", ":")) + "\n", runner, timeout)


def _relay_deliver(
    box: dict, command: str, payload_line: str, runner: Optional[Callable], timeout: float
) -> dict:
    """Run one relay-mode ``command`` on the far box over the box row's ``relay_key``, ``payload_line`` on stdin.

    The far relay prints the arrival check's JSON reply and exits 0 only when accepted, 1 when it
    refused; any other exit or a non-JSON reply is an unknown, never an acceptance.
    """
    failure, proc, reply = _relay_exchange(box, command, payload_line, runner, timeout)
    if failure is not None:
        return failure
    if proc.returncode not in (0, 1) or not isinstance(reply, dict):
        return _relay_bad_reply(proc, "bad_reply" if proc.returncode in (0, 1) else f"ssh_exit_{proc.returncode}")
    if proc.returncode == 0 and reply.get("ok") is True:
        return {"ok": True, "reply": reply}
    return {"ok": False, "reason": str(reply.get("reason", "far_refused"))}


def _relay_bad_reply(proc: "subprocess.CompletedProcess", reason: str) -> dict:
    err = (proc.stderr or "").strip()
    tail = err[:300] if err.startswith("usage:") else err[-300:]
    return {**_unknown(reason), "stderr": tail}


def _relay_exchange(
    box: dict, command: str, payload_line: str, runner: Optional[Callable], timeout: float
) -> tuple:
    """The contained relay-key ssh round trip: ``(failure or None, proc, last stdout line as JSON or None)``."""
    host = ssh_host(box)
    key = box["transport"].get("relay_key")
    if host is None or not isinstance(key, str) or not key or key.startswith("-"):
        return _unknown("relay_key_invalid"), None, None
    if box_registry.transport_problem(box["transport"]):
        return _unknown("transport_row_invalid"), None, None
    ssh_bin = box["transport"].get("ssh") or "ssh"
    if runner is None and shutil.which(ssh_bin) is None:
        return _unknown("ssh_absent"), None, None
    if not _relay_registered(box, host, key):
        return _unknown("box_not_registered"), None, None
    return _relay_ssh(box["box_id"], host, key, ssh_bin, command, payload_line, runner, timeout)


def _relay_ssh(
    box_id: str, host: str, key: str, ssh_bin: str, command: str, payload_line: str,
    runner: Optional[Callable], timeout: float, connect_cap: float = CONNECT_TIMEOUT_S,
) -> tuple:
    """One admitted relay-key ssh call: ``(failure or None, proc, last stdout line as JSON or None)``."""
    connect_s = max(1, math.ceil(min(timeout, connect_cap)))
    argv = [ssh_bin, "-i", key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={connect_s}", host, command]
    nonce, refused = _admit(box_id, timeout)
    if refused:
        return _unknown(refused), None, None
    try:
        proc = (runner or _run_relay)(argv, timeout, payload_line)
    except subprocess.TimeoutExpired:
        return _unknown("ssh_timeout"), None, None
    except OSError as exc:
        return _unknown(f"ssh_spawn_failed:{type(exc).__name__}:{exc}"), None, None
    except ValueError:
        return _unknown("ssh_argv_refused"), None, None
    finally:
        _unlock(box_id, nonce)
    try:
        reply: Any = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        reply = None
    return None, proc, reply


def query_specs(
    box: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Relay ``specs`` over the row's ``relay_key``: ``{"ok": True, "reply": <probe_specs>}`` (exit 0, a JSON object with ``box``), else the unknown reply; never raises."""
    try:
        return _specs_result(*_relay_exchange(box, "specs", "", runner, timeout))
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"specs_failed:{type(exc).__name__}:{exc}")


def _specs_result(failure: Optional[dict], proc: Any, reply: Any) -> dict:
    """The ``specs`` verdict of one relay exchange: exit 0 and a JSON object naming its ``box``, else the failure."""
    if failure is not None:
        return failure
    if proc.returncode != 0:
        return _relay_bad_reply(proc, f"ssh_exit_{proc.returncode}")
    if not isinstance(reply, dict) or not isinstance(reply.get("box"), str) or not reply["box"]:
        return _relay_bad_reply(proc, "bad_reply")
    return {"ok": True, "reply": reply}


MEMBER_CONNECT_CAP_S = 5.0
_ANSWERED_STDERR = (
    "permission denied", "host key verification failed", "too many authentication failures",
    "connection refused", "connection reset", "connection closed by",
)


def box_answered(res: dict) -> bool:
    """True when the far side answered, even to refuse: a ``remote_error``, a ``bad_reply``, an ``ssh_exit_<n>``
    other than 255, or an ``ssh_exit_255`` whose stderr names a refusal (key, host key, refused/reset/closed)."""
    reason = str(res.get("reason") or "") if isinstance(res, dict) else ""
    if reason in ("remote_error", "bad_reply"):
        return True
    if not reason.startswith("ssh_exit_"):
        return False
    if reason != "ssh_exit_255":
        return True
    stderr = str(res.get("stderr") or "").lower()
    return any(marker in stderr for marker in _ANSWERED_STDERR)


def query_specs_member(
    box: dict,
    names: list,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    skip: Any = (),
    memory: Optional[dict] = None,
) -> dict:
    """Relay ``specs`` to a signature-verified Unimatrix member over its relay key; never raises.

    With ``memory`` (the caller's per-box dict) at most one route is dialled per call: the one that last
    answered, else the next one not yet tried; ``memory["more"]`` says an untried route remains.

    Host and key come only from ``member_box.member_routes(names)``; any ``transport`` on ``box`` is ignored and
    ``box["box_id"]`` only keys the lock and rate window. ``skip`` holds ``(host, key)`` pairs already tried.
    ``timeout`` is one budget across route lookup and every route (each connect capped at 5 s). The next route is
    tried only after ``ssh_exit_255`` or ``ssh_timeout``; when all fail the reply is the first failure in which
    the box answered (``box_answered``), else the last. Returns ``{"ok": True, "reply", "names"}`` or the unknown
    reply, with ``no_member_route:<why>`` when no route could be tried."""
    try:
        if memory is not None:
            return _dial_member_once(box, names, runner, timeout, memory)
        return _query_specs_member(box, names, runner, timeout, skip)
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"specs_failed:{type(exc).__name__}:{exc}")


def _dial_member_once(box: dict, names: list, runner: Optional[Runner], timeout: float, memory: dict) -> dict:
    from coordinator_core.group_em import member_box

    memory["more"] = False
    if runner is None and shutil.which("ssh") is None:
        return _unknown("ssh_absent")
    try:
        # The remembered route is only a preference: it is dialled only while the membership still yields it.
        routes = {
            (r["host"], r["key"]): list(r["names"])
            for r in member_box.member_routes(names)
            if _safe_arg(r["host"]) is not None and member_box._usable_key(r["key"])
        }
    except LookupError as exc:
        return _unknown(f"no_member_route:{exc}")
    if not routes:
        return _unknown("no_member_route:no_route")
    tried = {tuple(p) for p in memory.get("tried") or ()} & set(routes)
    pick = tuple(memory.get("route") or ())
    if pick not in routes:
        pick = next((r for r in routes if r not in tried), None)
        if pick is None:
            tried, pick = set(), next(iter(routes))
    res = _specs_result(*_relay_ssh(
        box["box_id"], pick[0], pick[1], "ssh", "specs", "", runner, float(timeout), MEMBER_CONNECT_CAP_S))
    if res.get("reason") in ("ssh_exit_255", "ssh_timeout"):
        tried.add(pick)
        memory.pop("route", None)
        memory["tried"] = [list(r) for r in sorted(tried)]
        memory["more"] = len(tried) < len(routes)
        # As in the multi-route call: a route on which the box answered outranks a later silent one.
        if box_answered(res):
            memory["member_answer"] = res
        if not memory["more"]:
            res = memory.pop("member_answer", res)
    elif res.get("reason") not in ("box_busy", "rate_limited", "box_lock_unavailable"):
        memory["route"], memory["tried"] = list(pick), []
        memory.pop("member_answer", None)
    return {**res, "names": routes[pick]} if res.get("ok") else res


def _query_specs_member(box: dict, names: list, runner: Optional[Runner], timeout: float, skip: Any) -> dict:
    from coordinator_core.group_em import member_box

    box_id = box.get("box_id") if isinstance(box, dict) else None
    if (
        not isinstance(box_id, str) or not box_id
        or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0
    ):
        return _unknown("bad_invoke_args")
    if runner is None and shutil.which("ssh") is None:
        return _unknown("ssh_absent")
    # perf_counter: the Windows monotonic tick (~15ms) lets a smaller budget read as unspent.
    deadline = time.perf_counter() + float(timeout)
    skipped = {tuple(pair) for pair in skip}
    failures: list = []
    expired = False
    why = "no_route"
    routes = member_box.member_routes(names)
    while True:
        if deadline - time.perf_counter() <= 0:
            expired = True
            break
        try:
            route = next(routes)
        except StopIteration:
            break
        except LookupError as exc:
            why = str(exc) or why
            break
        host, key = route["host"], route["key"]
        if (host, key) in skipped:
            continue
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            expired = True
            break
        if _safe_arg(host) is None or not member_box._usable_key(key):
            continue
        res = _specs_result(*_relay_ssh(
            box_id, host, key, "ssh", "specs", "", runner, remaining, MEMBER_CONNECT_CAP_S))
        if res.get("ok"):
            return {**res, "names": list(route["names"])}
        if res.get("reason") not in ("ssh_exit_255", "ssh_timeout"):
            return res
        failures.append(res)
    if not failures:
        return _unknown("no_member_route:lookup_timeout" if expired else f"no_member_route:{why}")
    return next((f for f in failures if box_answered(f)), failures[-1])


def deliver_grant(
    box: dict,
    envelope: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Hand a signed grant envelope to the far box.

    A box row whose ssh transport carries ``relay_key`` (the unimatrix key) is reached through the
    far ``unimatrix-relay`` ``grant`` mode, with ``runner(argv, timeout, stdin_text)`` injectable;
    any other ssh box goes through its ``groupem.suite_grant_receive`` op. Returns
    ``{"ok": True, "reply": {...}}`` only when the far box replies ``ok: true``; a far refusal is
    ``{"ok": False, "reason": <far reason>}``, an unreachable box the usual unknown reply.
    """
    transport = box.get("transport") if isinstance(box, dict) else None
    if isinstance(transport, dict) and transport.get("relay_key") is not None:
        return _deliver_grant_relay(box, envelope, runner, timeout)
    res = _remote_invoke(box, "groupem.suite_grant_receive", {"envelope": envelope}, runner, timeout)
    if not res["ok"]:
        return res
    reply = res["reply"]
    if reply.get("ok") is True:
        return res
    return {"ok": False, "reason": str(reply.get("reason", "far_refused"))}


def _deliver_via(
    box: dict,
    relay_command: Optional[str],
    payload: dict,
    op: str,
    params: dict,
    runner: Optional[Runner],
    timeout: float,
) -> dict:
    """One far call: the relay mode when the row carries ``relay_key``, else the allowlisted op ``op``."""
    transport = box.get("transport") if isinstance(box, dict) else None
    if isinstance(transport, dict) and transport.get("relay_key") is not None:
        if relay_command is None:
            return _unknown("relay_args_unrestatable")
        return _relay_deliver(box, relay_command, json.dumps(payload, separators=(",", ":")) + "\n", runner, timeout)
    res = _remote_invoke(box, op, params, runner, timeout)
    if not res["ok"]:
        return res
    reply = res["reply"]
    if reply.get("ok") is True:
        return res
    return {"ok": False, "reason": str(reply.get("reason", "far_refused"))}


def _not_answered(reason: str) -> dict:
    return {"ok": False, "answered": False, "reason": reason}


def query_freshness(
    box: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Ask the far box's engine for its klabauter clone's freshness (the relay ``freshness`` mode when
    the row carries ``relay_key``, else the ``fleet.klabauter_freshness`` op); never raises.

    Returns ``{"ok": True, "answered": True, "reply": {"box_id", "result"}}`` when the far engine
    replied with a ``FreshnessResult``; otherwise ``{"ok": False, "answered": False, "reason": ...}``
    for every transport failure and for a far engine that could not run. A far relay that predates the
    verb answers its usage line: reason ``relay_mode_absent``. The caller's ``timeout`` bounds the probe.
    """
    try:
        transport = box.get("transport") if isinstance(box, dict) else None
        if isinstance(transport, dict) and transport.get("relay_key") is not None:
            res = _relay_deliver(box, "freshness", "", runner, timeout)
            if not res["ok"]:
                if res.get("reason") == "bad_reply" and str(res.get("stderr", "")).startswith("usage:"):
                    return _not_answered("relay_mode_absent")
                return _not_answered(str(res.get("reason", "far_refused")))
            far_id, result = res["reply"].get("box_id"), res["reply"].get("result")
        else:
            res = _remote_invoke(box, "fleet.klabauter_freshness", {"fetch": True}, runner, timeout)
            if not res["ok"]:
                return _not_answered(str(res.get("reason", "far_refused")))
            far_id, result = box.get("box_id"), res["reply"]
            if isinstance(result, dict) and result.get("ok") is False:
                return _not_answered(str(result.get("reason", "far_refused")))
        if not isinstance(result, dict):
            return _not_answered("bad_reply")
        return {"ok": True, "answered": True, "reply": {"box_id": far_id, "result": result}}
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _not_answered(f"freshness_failed:{type(exc).__name__}:{exc}")


def deliver_revoke(
    box: dict,
    envelope: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Hand a signed revoke envelope to the far box (relay ``revoke`` mode, else its
    ``groupem.suite_grant_revoke_receive`` op); same reply shape as ``deliver_grant``."""
    return _deliver_via(
        box, _relay_revoke_command(envelope), envelope,
        "groupem.suite_grant_revoke_receive", {"envelope": envelope}, runner, timeout,
    )


def deliver_key_pin(
    box: dict,
    payload: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Ask the far box to pin ``payload`` (``{box_id, key_b64}``: this box's own key) through its relay
    ``keypin`` mode, else its ``groupem.box_key_pin_from_peer`` op; same reply shape as ``deliver_grant``.

    The op fallback sends no ``peer``, so the far op refuses ``no_peer``: only the relay mode (whose
    forced command supplies ``--peer``) can pin."""
    return _deliver_via(
        box, _relay_keypin_command(payload), payload,
        "groupem.box_key_pin_from_peer", dict(payload) if isinstance(payload, dict) else {}, runner, timeout,
    )


_ROLL_CALL_UNJUDGED = ("no_peer", "bad_payload")


def relay_roll_call_reply(
    box: dict,
    params: dict,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Hand a roll-call reply to the issuing box's relay ``roll-call-reply`` mode; never raises.

    ``{"ok": True, "reply": <object>}`` when the issuing box judged the reply (a refusal and its
    ``refusals`` rows arrive whole); ``{"ok": False, "reason"}`` when it did not (``no_peer``,
    ``bad_payload``, ``door_*``, ``roll_call_reply_failed*``), on a transport failure, or
    ``relay_mode_absent`` for a relay that predates the mode."""
    try:
        failure, proc, reply = _relay_exchange(
            box, "roll-call-reply", json.dumps(params, separators=(",", ":")) + "\n", runner, timeout
        )
        if failure is not None:
            return failure
        if proc.returncode in (0, 1) and isinstance(reply, dict):
            reason = reply.get("reason")
            if reply.get("ok") is False and isinstance(reason, str) and (
                reason in _ROLL_CALL_UNJUDGED or reason.startswith(("door_", "roll_call_reply_failed"))
            ):
                return {"ok": False, "reason": reason}
            return {"ok": True, "reply": reply}
        if str(proc.stderr or "").strip().startswith("usage:"):
            return _unknown("relay_mode_absent")
        return _relay_bad_reply(proc, "bad_reply" if proc.returncode in (0, 1) else f"ssh_exit_{proc.returncode}")
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"roll_call_reply_failed:{type(exc).__name__}:{exc}")


def read_admission_spool(
    box: dict,
    offset: int,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """The far box's admission-spool lines past ``offset``: ``{"ok": True, "reply": {...}}`` or ``{"ok": False, "reason"}``; never raises."""
    try:
        res = _deliver_via(
            box, f"admission-spool {int(offset)}", {}, "groupem.admission_spool_read",
            {"offset": int(offset)}, runner, timeout,
        )
        if res.get("reason") == "bad_reply" and str(res.get("stderr", "")).startswith("usage:"):
            return _unknown("relay_mode_absent")
        return res
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _unknown(f"admission_spool_read_failed:{type(exc).__name__}:{exc}")


def list_remote_sessions(
    box: dict,
    run: Optional[str] = None,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Sessions on the far box via its ``session.peer_roster`` op, each row tagged ``box_id``.

    ``box`` is a registry record carrying ``box_id`` and an ssh ``transport``. ``run`` keeps only
    rows whose ``name`` or ``ref`` contains it. Returns ``{"ok": True, "box_id", "sessions": [...]}``
    or ``{"ok": False, "reason"}``.
    """
    res = _remote_invoke(box, "session.peer_roster", {}, runner, timeout)
    if not res["ok"]:
        return res
    rows = res["reply"].get("rows")
    if not isinstance(rows, list):
        return _unknown("bad_reply")
    box_id = box.get("box_id")
    sessions = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if run is not None and run not in str(row.get("name", "")) + str(row.get("ref", "")):
            continue
        sessions.append({**row, "box_id": box_id})
    return {"ok": True, "box_id": box_id, "sessions": sessions}


def send(
    box: dict,
    to_session: str,
    text: str,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    from_session: Optional[str] = None,
    from_box: Optional[str] = None,
    home: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict:
    """Relay one line to ``to_session`` on the far box through its ``groupem.box_send`` op.

    One ssh call. The far op is sent ``local: true`` so it delivers into its own inbox; the near
    box's name for it is never looked up in the far registry. With ``from_session`` and
    ``from_box`` the params also carry them plus ``sig``, this box's ``box_key`` signature over
    ``{from_box, from_session, to_session, text, ts}``; the far op stamps the sender only when
    ``sig`` verifies under the key it pinned for ``from_box`` and ``ts`` is within its freshness window.
    Returns the far op's reply (``{sent, ...}``) as ``{"ok": True, "reply": ...}``,
    or ``{"ok": False, "reason"}`` for a transport failure.
    """
    params: dict = {"local": True, "to_session": to_session, "text": text}
    if from_session and from_box:
        from coordinator_core.group_em import box_key

        claim = {
            "from_box": from_box,
            "from_session": from_session,
            "to_session": to_session,
            "text": text,
            "ts": int(time.time() if now is None else now),
        }
        params["ts"] = claim["ts"]
        params["from_box"] = from_box
        params["from_session"] = from_session
        params["sig"] = box_key.sign(claim, home)["sig"]
    return _remote_invoke(box, "groupem.box_send", params, runner, timeout)


def send_outcome(
    box: dict,
    to_session: str,
    text: str,
    runner: Optional[Runner] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    from_session: Optional[str] = None,
    from_box: Optional[str] = None,
    home: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict:
    """`send`, reported as what actually happened; neither ``enqueued`` nor ``transport_ok`` is an ACK.

    ``{"outcome": "enqueued" | "far_declined" | "transport_failed", "transport_ok", "enqueued",
    "acked": False, "reason", "reply"}``. ``enqueued``: the far ``groupem.box_send`` accepted the line
    into its inbox (the recipient has not read it). ``far_declined``: ssh round trip completed and the
    far op reported ``sent`` false. ``transport_failed``: no far reply. ``acked`` is always False:
    a recipient's own response is the only ACK. Never raises.
    """
    try:
        res = send(
            box, to_session, text, runner=runner, timeout=timeout, from_session=from_session,
            from_box=from_box, home=home, now=now,
        )
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        res = _unknown(f"send_failed:{type(exc).__name__}:{exc}")
    if not res.get("ok"):
        return {
            "outcome": "transport_failed", "transport_ok": False, "enqueued": False,
            "acked": False, "reason": res.get("reason"), "reply": None,
        }
    reply = res.get("reply") if isinstance(res.get("reply"), dict) else {}
    enqueued = reply.get("sent") is True
    return {
        "outcome": "enqueued" if enqueued else "far_declined", "transport_ok": True,
        "enqueued": enqueued, "acked": False,
        "reason": None if enqueued else str(reply.get("reason") or "far_not_sent"), "reply": reply,
    }
