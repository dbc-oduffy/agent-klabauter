#!/usr/bin/env python3
"""Start the shipped agy leg for one conversation, replacing a stale one.

Run in the declared agy sidecar (unimatrix-agy-sidecar.py, in-process) and inside an agy run_command
(prefixed by unimatrix-agy-hook-pretool.py), where it and the leg inherit agy's language-server address
and token and the leg starts live, replacing a pending one; run by the SessionStart hook without
credentials, a verified Agy owner gets a pending record and an on-disk queue. Input:
`--conversation <id> --agy-pid <pid>`, else one JSON object on stdin {"conversationId", "agyPid"}.
The record it writes (see the pretool hook's docstring) stamps the agy pid and LS address the leg
was started under; the pretool hook compares against them.
Never fails the agent's command: every hook path exits 0 silently; only a router-started `--request` exits 1 on a refusal.

unimatrix-agy-leg.py and unimatrix-roster.py are resolved beside this file, so it runs from
coordinator/bin and from the installed <settings home>/unimatrix copy alike.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONV_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def load_sibling(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def detach_kwargs():
    """Popen kwargs that leave the child running after agy's run_command shell exits."""
    if os.name == "nt":
        flags = 0
        for name in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):  # never DETACHED_PROCESS: test_no_detached_process_spawn
            flags |= getattr(subprocess, name, 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def write_record(record, data):
    tmp = Path(f"{record}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, record)


def read_request(argv) -> dict:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--conversation")
    ap.add_argument("--agy-pid", type=int)
    ap.add_argument("--request")
    ns, _ = ap.parse_known_args(argv)
    if ns.request:
        try:
            req = json.loads(ns.request)
        except ValueError:
            return {}
        return req if isinstance(req, dict) else {}
    if ns.conversation:
        return {"conversationId": ns.conversation, "agyPid": ns.agy_pid}
    try:
        req = json.load(sys.stdin)
    except ValueError:
        return {}
    return req if isinstance(req, dict) else {}


def ls_credentials(env=None) -> "tuple | None":
    """(ls_address, token) from `env` (default os.environ), or None unless both are set."""
    env = os.environ if env is None else env
    ls, token = env.get("ANTIGRAVITY_LS_ADDRESS"), env.get("ANTIGRAVITY_CSRF_TOKEN")
    return (ls, token) if ls and token else None


def under_config_home(path) -> bool:
    """True when `path` is the agy config home (~/.gemini) or inside it: agy runs hooks and its sidecar there, so it is no launch dir."""
    try:
        home = os.path.normcase(os.path.abspath(Path.home() / ".gemini"))
        target = os.path.normcase(os.path.abspath(path))
        return target == home or target.startswith(home + os.sep)
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def launch_cwd(*candidates) -> "str | None":
    """The first candidate that is a non-empty string outside the agy config home, else None (a record stores no cwd rather than the config home)."""
    for cand in candidates:
        if isinstance(cand, str) and cand and not under_config_home(cand):
            return cand
    return None


def start(req, roster, state):
    """Launch the credentialed leg or register a durable queue for a verified owner."""
    conv = req.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not isinstance(conv, str) or not CONV_RE.fullmatch(conv):
        return
    state.mkdir(parents=True, exist_ok=True)
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from _unimatrix.agy_spool import _locked
    with _locked(state / f"{conv}.start"):
        return _start_locked(req, roster, state, conv)


def _start_locked(req, roster, state, conv) -> "str | None":
    from _unimatrix import proc
    ls = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    router = bool(req.get("routerStarted"))
    live = bool(ls and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")) and not router
    env = dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=conv)
    if router:
        env["AGY_LEG_ROUTER_STARTED"] = "1"
    if not live:
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)  # a token without an LS address would make a live leg with no target
    record = state / f"{conv}.json"
    old = {}
    owner_pid = req.get("agyPid")
    try:
        owner_stamp = proc.proc_start(owner_pid) if type(owner_pid) is int and owner_pid > 0 and proc.pid_alive(owner_pid) else None
    except OSError:
        owner_stamp = None
    if "agyProcStart" in req and req["agyProcStart"] != owner_stamp:
        return "unverified-owner"
    try:
        old = json.loads(record.read_text())
        old_cwd = old.get("cwd")
        owner = old.get("agy_pid")
        if type(owner) is int and owner > 0 and owner != owner_pid and roster.pid_alive(owner):
            old_birth = old.get("agy_proc_start")
            if not old_birth:
                return "owned-by-other-gui"
            try:
                if proc.proc_start(owner) == old_birth:
                    return "owned-by-other-gui"
            except OSError:
                return "owned-by-other-gui"
    except (OSError, ValueError, AttributeError):
        old_cwd = None
    if req.get("upgradePending"):
        if (not isinstance(old, dict) or old.get("mode") != "pending" or old.get("conversation") != conv
                or old.get("agy_pid") != owner_pid
                or (old.get("spooled") and proc.agy_pending_owner_state(old) != "live")):
            return "unverified-owner"
    cwd = launch_cwd(req["cwd"]) if router and "cwd" in req else launch_cwd(req.get("cwd"), os.getcwd(), old_cwd)  # invariant: a router request's cwd is the face's, null included
    try:
        old = json.loads(record.read_text())
        old_alive = roster.pid_alive(int(old["pid"]))
        if old_alive and old.get("procStart"):
            try:
                old_alive = proc.proc_start(int(old["pid"])) == old["procStart"]
            except OSError:
                return "unverified-leg"
        if router and old_alive:
            return
        old_live = old.get("mode", "live") == "live"
        old_ep = old.get("endpoint")
        old_ep_ok = os.name == "nt" or not (isinstance(old_ep, str) and os.path.isabs(old_ep)) or os.path.exists(old_ep)
        if old_alive and old_ep_ok and live and old_live and old.get("ls_address") == ls:
            if old.get("agy_pid") != req.get("agyPid") or old.get("cwd") != cwd:  # stamp it, or the hook asks again every call
                write_record(record, dict(old, agy_pid=owner_pid, agy_proc_start=owner_stamp, cwd=cwd))
            return  # already current for this language server
        if old_alive and old_ep_ok and not live and old.get("agy_pid") == owner_pid:
            return  # a pending start never replaces a leg of this agy process, live or pending
        if old_alive:
            if not old.get("procStart"):
                return "unverified-leg"
            os.kill(int(old["pid"]), signal.SIGTERM)  # stale, or pending being made live
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if not live and not router:
        if not owner_stamp:
            return "unverified-owner"
        pending = {"mode": "pending", "spooled": True, "conversation": conv, "cwd": cwd,
                   "agy_pid": owner_pid, "agy_proc_start": owner_stamp}
        if proc.agy_presence_held(conv):
            pending["presence_bound"] = True
        if isinstance(old, dict) and old.get("name") and old.get("cwd") == cwd:
            pending["name"] = old["name"]
        if old != pending:
            write_record(record, pending)
        return
    ep = roster.local_endpoint(f"agy-leg-{conv}")
    env["AGY_LEG_LOG"] = str(state / f"{conv}.log")
    if not router and isinstance(req.get("agyPid"), int) and req["agyPid"] > 0:
        env["AGY_LEG_PARENT_PID"] = str(req["agyPid"])
    no_console_kw = detach_kwargs()
    p = subprocess.Popen([roster.console_python(), str(HERE / "unimatrix-agy-leg.py"), ep], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         **no_console_kw)
    if p.poll() is not None:
        return "dead-leg"
    data = {"pid": p.pid, "conversation": conv, "endpoint": ep, "ls_address": ls,
            "cwd": cwd, "agy_pid": owner_pid, "agy_proc_start": owner_stamp, "mode": "live" if live else "pending"}
    if router:
        try:
            data["procStart"] = roster.proc_start(p.pid)
        except OSError:
            pass
    if router and isinstance(req.get("name"), str) and req["name"]:
        data["name"] = req["name"]
    elif isinstance(old, dict) and old.get("name") and old.get("cwd") == cwd:
        data["name"] = old["name"]
    write_record(record, data)


def main(argv=None):
    """Exit 0 always for hook callers; a router-started request exits 1 with the refusal on stderr."""
    router = False
    try:
        roster = load_sibling("unimatrix-roster")
        req = read_request(sys.argv[1:] if argv is None else argv)
        router = bool(req.get("routerStarted"))
        reason = start(req, roster, roster.settings_home() / "unimatrix" / "agy-legs")
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    if router and reason:
        print(reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    sys.exit(main())
