#!/usr/bin/env python3
"""agy sidecar entry: bring each conversation's leg up live at session start.

agy launches this once per agy process, from the declaration unimatrix-install.py writes under
<agy config>/sidecars/, with ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN in its env. The
credentials never leave process env: each leg is started through unimatrix-agy-hook-launch.py's start(),
which hands them to the leg's env only. Without both variables this exits 0 and the SessionStart hook's
pending leg and the in-turn queue drain stay in force.

The SessionStart hook has no credentials, so it hands the conversation id (never a token) to this
process over a loopback listener: `handoff_why()` reads STATE/agy-sidecars/<agy pid>.json for the port and a
per-process nonce, and sends one JSON line {"nonce", "conversationId", "cwd"}. Pending legs this agy
process already holds are upgraded once at start, for a SessionStart that ran before the sidecar did.
The process exits, removing its record, when its agy process is gone.

unimatrix-agy-hook-launch.py, unimatrix-agy-hook-pretool.py and unimatrix-roster.py are resolved beside this file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import secrets
import socket
import sys
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLL_SECS = 5.0
LINE_MAX = 1 << 16
TRACE_MAX_BYTES = 64 * 1024
TRACE_KEEP = 200


def load_sibling(name) -> types.ModuleType:
    """The sibling script as a module, loaded by path (its name is not importable)."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def record_dir(home) -> Path:
    """STATE/agy-sidecars under the settings home: one record per live sidecar, keyed by agy pid."""
    return Path(home) / "unimatrix" / "agy-sidecars"


def write_private_json(path, obj) -> None:
    """Atomically publish `obj` at `path`, the temp file created 0600 so the nonce is never world-readable."""
    tmp = Path(f"{path}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def handoff_why(conv, cwd, agy_pid, home, pid_alive, timeout=1.0) -> "str | None":
    """Ask `agy_pid`'s sidecar to start `conv`'s leg live: None on ok, else no-record, dead-sidecar, refused or bad-answer."""
    try:
        rec = json.loads((record_dir(home) / f"{agy_pid}.json").read_text(encoding="utf-8"))
        pid, port, nonce = int(rec["pid"]), int(rec["port"]), rec["nonce"]
    except (OSError, ValueError, KeyError, TypeError):
        return "no-record"
    if not pid_alive(pid):
        return "dead-sidecar"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.sendall((json.dumps({"nonce": nonce, "conversationId": conv, "cwd": cwd}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n") and len(buf) < LINE_MAX:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
    except OSError:
        return "refused"
    try:
        reply = json.loads(buf)
        if reply.get("error") in ("dead-leg", "owned-by-other-gui"):
            return reply["error"]
        return None if reply.get("ok") is True else "bad-answer"
    except (ValueError, AttributeError):
        return "bad-answer"


class Hub:
    """Starts legs live from this process's env on request; holds the record's nonce."""

    def __init__(self, launch, roster, agy_pid, nonce) -> None:
        self.launch, self.roster, self.agy_pid, self.nonce = launch, roster, agy_pid, nonce
        self.state = roster.settings_home() / "unimatrix" / "agy-legs"
        try:
            self.owner_stamp = roster._liveness().proc_start(agy_pid)
        except (OSError, TypeError, ValueError):
            self.owner_stamp = None

    def start_leg(self, conv, cwd=None, *, upgrade=False):
        if not self.owner_stamp:
            return "unverified-owner"
        return self.launch.start({"conversationId": conv, "agyPid": self.agy_pid, "cwd": cwd,
                                  "agyProcStart": self.owner_stamp, "upgradePending": upgrade},
                                 self.roster, self.state)

    def answer(self, line) -> dict:
        """The reply to one request line; a wrong nonce or a malformed conversation id starts nothing."""
        try:
            req = json.loads(line)
            conv = req["conversationId"]
            if not secrets.compare_digest(str(req.get("nonce", "")), self.nonce) or not self.launch.CONV_RE.fullmatch(conv):
                return {"ok": False}
            cwd = req.get("cwd")
            reason = self.start_leg(conv, cwd if isinstance(cwd, str) and cwd else None)
            if reason:
                return {"ok": False, "error": reason}
        except Exception:
            return {"ok": False}
        return {"ok": True}

    def upgrade_pending(self) -> None:
        """Make live every pending leg this agy process already holds (its SessionStart ran first)."""
        for path in self.state.glob("*.json"):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
                conv = path.stem
                if (rec.get("mode") == "pending" and rec.get("agy_pid") == self.agy_pid
                        and rec.get("conversation") == conv and self.launch.CONV_RE.fullmatch(conv)
                        and (not rec.get("spooled") or rec.get("agy_proc_start") == self.owner_stamp)):
                    self.start_leg(conv, rec.get("cwd"), upgrade=True)
            except (OSError, ValueError, AttributeError):
                continue


def serve(hub, srv, pid_alive) -> None:
    """Answer handoff lines until the agy process is gone."""
    srv.settimeout(POLL_SECS)
    while pid_alive(hub.agy_pid):
        try:
            if not hub.owner_stamp or hub.roster._liveness().proc_start(hub.agy_pid) != hub.owner_stamp:
                break
        except OSError:
            break
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        with conn:
            buf = b""
            deadline = time.monotonic() + 1.5  # one wall for the whole line: a per-recv timeout lets a dribbling client hold the single-threaded loop
            try:
                while not buf.endswith(b"\n") and len(buf) < LINE_MAX:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    conn.settimeout(left)
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                conn.sendall((json.dumps(hub.answer(buf)) + "\n").encode())
            except OSError:
                pass


def trace_launch(home, agy_pid, env, reason) -> None:
    """Append one JSON line (pids, which credential variables are present, exit_reason: "serving" when the sidecar goes on to serve; never values) to
    <home>/unimatrix/agy-sidecars.log, keeping only the newest TRACE_KEEP lines once it passes TRACE_MAX_BYTES.
    Never raises. Unlocked: concurrent sidecars may drop lines on the trim race, which a trace tolerates."""
    env = os.environ if env is None else env
    try:
        path = Path(home) / "unimatrix" / "agy-sidecars.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": time.time(), "pid": os.getpid(), "ppid": os.getppid(), "agy_pid": agy_pid,
                           "has_ls_address": bool(env.get("ANTIGRAVITY_LS_ADDRESS")),
                           "has_csrf_token": bool(env.get("ANTIGRAVITY_CSRF_TOKEN")), "exit_reason": reason})
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if path.stat().st_size > TRACE_MAX_BYTES:
            keep = path.read_text(encoding="utf-8", errors="replace").splitlines()[-TRACE_KEEP:]
            tmp = Path(f"{path}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    except Exception:
        pass


def main(env=None) -> int:
    """Run the sidecar. `env` only gates the credential check; legs inherit the real process env."""
    try:
        launch = load_sibling("unimatrix-agy-hook-launch")
        roster = launch.load_sibling("unimatrix-roster")
        agy_pid = load_sibling("unimatrix-agy-hook-pretool").agy_ancestor_pid()
    except Exception:
        # invariant: roster may be the import that failed, so its delivery_settings_home rule is inlined
        key, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
        new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
        if key and key.strip():
            stale = new.exists() and os.path.normcase(os.path.normpath(key)) == os.path.normcase(os.path.normpath(str(legacy)))
            home = new if stale else Path(key)
        else:
            home = legacy if legacy.exists() and not new.exists() else new
        trace_launch(home, os.getppid(), env, "import-failed")
        return 1
    try:
        home = roster.settings_home()
    except roster.MissingSettingsError:
        trace_launch(roster.delivery_settings_home(), agy_pid, env, "missing-settings-home")
        return 1
    has_creds = launch.ls_credentials(env) is not None
    if not has_creds:
        trace_launch(home, agy_pid, env, "no-credentials")
        return 0
    if agy_pid is None:
        trace_launch(home, None, env, "unverified-owner")
        return 1
    hub = Hub(launch, roster, agy_pid, secrets.token_hex(16))
    if not hub.owner_stamp:
        trace_launch(home, agy_pid, env, "unverified-owner")
        return 1
    trace_launch(home, agy_pid, env, "serving")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    record = record_dir(home) / f"{agy_pid}.json"
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        write_private_json(record, {"pid": os.getpid(), "agy_pid": agy_pid,
                                    "port": srv.getsockname()[1], "nonce": hub.nonce})
        hub.upgrade_pending()
        serve(hub, srv, roster.pid_alive)
    finally:
        srv.close()
        try:
            if json.loads(record.read_bytes()).get("nonce") == hub.nonce:
                record.unlink()
        except (OSError, ValueError, AttributeError):
            pass
    return 0


if __name__ == "__main__":
    if any(_a in ("-h", "--help") for _a in sys.argv[1:]):
        print("usage: unimatrix-agy-sidecar [-h]\nagy sidecar entry; agy launches it with ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN in env")
        raise SystemExit(0)
    sys.exit(main())
