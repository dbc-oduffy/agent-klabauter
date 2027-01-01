#!/usr/bin/env python3
"""Release gate: a probe from at least one other enrolled box must reach a session on this box.

For each far box in the signed membership roster, ssh to it over its `unimatrix-control-<box>` alias with
its control key (`~/.ssh/unimatrix_control_<box>`; the relay key is a forced command and cannot run a
shell) and run its `unimatrix-send` to a live local session with a unique probe line, then poll this
box's relay `receipts <session-id> <since>` for a new delivery digest within a per-box poll budget. One
line per box: `arrived`, `queued-then-arrived` or `missing` (with the hop that lost it). Every box is
probed and printed. With the machine-local key `unimatrix.inbound_gate_boxes` unset, one arrived or
queued-then-arrived box passes. With it set, one arrived listed box passes (a listed box with no control key or
a dead host stays printed and is named on stderr) and the others print `[not required]`. Exit 1 names the
missing boxes when none delivered; exit 2 when the roster is unusable or no local target session exists. The
probe addresses the target `<name>.<box>`, `<name>`, `<repo>-<id>-<box>`, then its session id, in one ssh call. `<name>` is the
name this box's relay roster publishes for the session (the minted name of a retitled Claude session), never the
harness display title.

    unimatrix-inbound-gate.py [--to NAME --session-id SID] [--timeout SECONDS] [--interval SECONDS] [--send-command CMD] [--key PATH]
    (required boxes: machine-local key unimatrix.inbound_gate_boxes)

The receipts oracle matches a digest absent from the baseline taken before the probe (the relay's
digest covers the wire line, which the sender wraps, so the probe text cannot be hashed ahead);
rows are never filtered by a sender field (the deployed relay records none); box names compare case-folded.
Boxes probe one at a time, so a digest new since the baseline is that box's probe.

When the alias's dial fails before any command ran (`_NOT_CONNECTED`: ssh's own connect, resolve, banner or
host-key-verification line) the pinned ssh-config HostName may be stale after the far box changed network.
Only then `live_routes` yields up to `ROUTES_TRIED` live addresses (fresh mDNS A records, the machine-local
`unimatrix.addresses.<box>` list, the `<box>-lan` alias HostName, `.local` names, the roster host), each
TCP-checked, and the probe is redialled over the same alias with `HostName=<address>`,
`StrictHostKeyChecking=yes` and the alias's host-key identity: a different machine at that address is refused.
The healthy path runs one ssh and no lookup. Nothing live leaves the existing single connect-timeout retry.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_INTERVAL_S = 1.0
SSH_TIMEOUT_S = 60
# Interpreter candidates tried on the far box in order (homebrew first: a stock /usr/bin/python3 may be 3.9).
_PY_CANDIDATES = ("/opt/homebrew/bin/python3", "python3", '"$HOME/.pyenv/shims/python3"', "/usr/local/bin/python3",
                  "/usr/bin/python3")
_FAR_SETTINGS_HOME_SH = (
    'H="${COORDINATOR_SETTINGS_HOME:-}"; N="$HOME/.agent-coordinator-settings"; L="$HOME/.coordinator-claude-settings"; '
    'if [ -z "$H" ]; then H="$N"; if [ ! -e "$N" ] && [ -e "$L" ]; then H="$L"; fi; '
    'elif [ "${H%/}" = "$L" ] && [ -e "$N" ]; then H="$N"; fi; ')
_FAR_SEND_PATH = "$H/bin/unimatrix-send"
REQUIRED_KEY = "unimatrix.inbound_gate_boxes"

ARRIVED = "arrived"
QUEUED = "queued-then-arrived"
MISSING = "missing"

# ssh's own connect-timeout stderr; the runner's TimeoutExpired (a hung command) never matches, so a probe is not resent.
_CONNECT_TIMEOUT = re.compile(r"(?:Connection|Operation) timed out|Connection timeout", re.I)
RETRY_NOTE = "ssh retried once after connect timeout"
# trap: anchored at a line start so a mid-session fault never matches; a probe that may have run is not resent.
_NOT_CONNECTED = re.compile(r"^(?:ssh: connect to host |ssh: Could not resolve hostname |"
                            r"Connection timed out during banner exchange|Host key verification failed)", re.I | re.M)
ROUTES_TRIED = 4
# The probe sends as the engine-notice sender; a far send that lacks the flag (argparse) or a far router that
# refuses the fixed sender is an older install, not a delivery fault.
_ENGINE_NOTICE_SKEW = re.compile(r"unrecognized arguments:[^\n]*--engine-notice|"
                                 r"agent-klabauter-engine[^\n]*(?:not a registered session|unknown)|"
                                 r"engine notices require", re.I)
SKEW_NOTE = ("far box's installed unimatrix-send/router predates --engine-notice (version skew); "
             "sync its bin/lib from agent-klabauter")

READ_KEY = object()  # main(required=READ_KEY) reads REQUIRED_KEY; an explicit set or None (any one box) skips the read

# Registry fields that mark a mirror of a far session; the router and relay exclude the same set.
_MIRROR_MARKERS = ("unimatrixRemote", "macSocketPath", "unimatrixMirror", "farPid")
_OWN_SESSION_ENV_VARS = (
    "CLAUDE_CODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "COORDINATOR_SESSION_ID",
    "CODEX_SESSION_ID",
)


def _sibling(rel: str, key: str) -> Any:
    mod = sys.modules.get(key)
    if mod is None:
        spec = importlib.util.spec_from_file_location(key, HERE / rel)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {rel}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return mod


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _text(stream: Any) -> str:
    return stream.decode("utf-8", "replace") if isinstance(stream, bytes) else (stream or "")


def decode_clixml(text: str) -> str:
    """`text` with a `#< CLIXML` PowerShell reply replaced by the strings it carries (error and output
    streams, `_x000D_`-style escapes decoded); progress records carry none. Text that is not CLIXML, or
    does not parse, is returned unchanged."""
    if not text.lstrip().startswith("#< CLIXML"):
        return text
    import xml.etree.ElementTree as ET
    body = text.lstrip()[len("#< CLIXML"):].strip()
    try:
        root = ET.fromstring(f"<R>{body}</R>")
    except ET.ParseError:
        return text
    parts = [re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), el.text)
             for el in root.iter() if el.tag.rpartition("}")[2] == "S" and el.text]
    return "".join(parts).strip()


def new_probe(box: str) -> str:
    """A probe line unique to this run and box; plain words so it needs no shell quoting."""
    return f"inbound-gate-probe from {box} {uuid.uuid4().hex[:12]}"


def _relay() -> Any:
    return _sibling("unimatrix-relay.py", "unimatrix_inbound_gate_relay")


def _roster_namer() -> Any:
    """row -> the name this box's relay roster publishes for it (`protocol.minted_name` over the router's minted
    memo, the same pair the relay's `_with_minted_name` uses); the harness display title never comes back for a
    non-derived Claude row. A load failure degrades to the registry name."""
    try:
        relay = _relay()
        protocol, memo = relay._core_module("protocol"), relay._minted_memo()

        def roster(row: dict) -> str:
            try:
                return protocol.minted_name(row, memo) or row["name"]
            except Exception:
                return row["name"]

        return roster
    except Exception as exc:
        print(f"inbound gate: relay roster names unavailable ({exc}); probing by registry name", file=sys.stderr)
        return lambda row: row["name"]


def _listed_name(name: str, box: str | None) -> str:
    """The `<repo>-<id>-<box>` form of roster `name` (`protocol.listed_name`), else "" when it cannot be built."""
    if not box:
        return ""
    try:
        return str(_relay()._core_module("protocol").listed_name(name, box) or "")
    except Exception as exc:
        print(f"inbound gate: no <repo>-<id>-<box> name for {name!r} ({exc})", file=sys.stderr)
        return ""


def local_target(entries: Any, name: str | None = None, session_id: str | None = None,
                 roster_name: Any = None) -> tuple[str, str] | None:
    """(name, session id) of the local session the probes go to, or None.

    An explicit name+id wins; else the entry named `name`, else the first live non-mirror, non-transport entry,
    named as `roster_name(row)` (default `_roster_namer()`) publishes it: far senders resolve that name, never
    the harness display title."""
    if name and session_id:
        return name, session_id
    roster_name = roster_name or _roster_namer()
    rows = [e for e in entries if isinstance(e, dict) and isinstance(e.get("name"), str)
            and isinstance(e.get("sessionId"), str) and not any(e.get(k) for k in _MIRROR_MARKERS)
            and not e.get("unimatrixTransport") and e.get("vendor") != "transport"]
    if name:
        rows = [e for e in rows if e["name"] == name]
    else:
        # A far box resolves `<name>.<box>` and refuses a name two sessions share, so prefer a unique one.
        counts: dict[str, int] = {}
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("name"), str):
                rn = roster_name(e)
                counts[rn] = counts.get(rn, 0) + 1
        rows = [e for e in rows if counts[roster_name(e)] == 1] or rows
        # An external-vendor leg (agy/grok/codex) is the wrong probe sink: far boxes carry extra mirror rows
        # for it (2026-11-26: every probe refused "ambiguous" on an agy leg) and a pending leg may not listen.
        # trap: an arbitrary first row is some peer's live EM inbox (2026-11-28: probes landed in example-game-repo's EM);
        # the publishing session itself is the sink, else the group EM, whose lane the transport is.
        own_ids = {v for k in _OWN_SESSION_ENV_VARS if (v := (os.environ.get(k) or "").strip())}

        def _is_own(e: dict) -> bool:
            if not own_ids:
                return False
            return e["sessionId"] in own_ids or (isinstance(e.get("target"), str) and e["target"] in own_ids)

        rows.sort(key=lambda e: (not _is_own(e), not roster_name(e).startswith("group-em"),
                                 e.get("vendor") not in (None, "claude"), bool(e.get("leg_mode"))))
    if not rows:
        return None
    return (name or roster_name(rows[0]), rows[0]["sessionId"])


def _digests(rows: Any) -> set:
    """Digests of the receipt rows, whatever other keys they carry: arrival is a digest absent from the
    pre-probe baseline."""
    return {r["digest"] for r in rows if isinstance(r, dict) and r.get("digest")}


def _fold(name: str) -> str:
    return str(name).strip().lower()


def control_route(box: str, ssh_dir: Path | None = None) -> tuple[str, str] | str:
    """(ssh alias, control key path) of far `box`, or the reason there is none.

    The key is `~/.ssh/unimatrix_control_<name>` and the alias `unimatrix-control-<name>` (unimatrix-install.py
    control_key / CONTROL_ALIAS_PREFIX naming); `<name>` is the box id as the roster spells it, else lowercased,
    else with every non-alphanumeric dropped (roster `Mac-mini` is installed as `macmini`). Never mints a key."""
    ui = _sibling("unimatrix-install.py", "unimatrix_inbound_gate_install")
    names: list[str] = []
    for cand in (ui._ALIAS_UNSAFE.sub("-", box), ui._ALIAS_UNSAFE.sub("-", box).lower(),
                 re.sub(r"[^a-z0-9]", "", box.lower())):
        if cand and cand not in names:
            names.append(cand)
    ssh_dir = ssh_dir or Path.home() / ".ssh"
    # A case-insensitive filesystem answers is_file() for a spelling the ssh Host alias does not match.
    present = set(os.listdir(ssh_dir)) if ssh_dir.is_dir() else set()
    for name in names:
        key = ssh_dir / f"unimatrix_control_{name}"
        if key.name in present and key.is_file():
            return f"{ui.CONTROL_ALIAS_PREFIX}{name}", str(key)
    return f"no control key {ssh_dir / ('unimatrix_control_' + names[0])} (nor {', '.join(names[1:]) or 'other spellings'}); " \
           f"run unimatrix-install.py --control-key {box}"


def required_boxes(read: Any = None) -> set[str] | None:
    """Folded box names of the `unimatrix.inbound_gate_boxes` machine-local key (comma or space separated), or
    None when the key is unset."""
    value = (read or _sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux").machine_local_value)(REQUIRED_KEY)
    names = {_fold(n) for n in re.split(r"[,\s]+", value or "") if n}
    return names or None


def far_send_command() -> str:
    """Shell prefix that runs the far box's installed `unimatrix-send` by path under an interpreter the far box
    resolves itself: the first of `_PY_CANDIDATES` that is python >= 3.11; none is a typed `no python3>=3.11` exit
    127 (reported missing at hop send), never a silent run under an older python.

    The non-interactive ssh PATH carries neither the settings-home `bin/` nor a usable python everywhere, so
    neither is assumed; the snippet is plain sh that zsh and bash both accept."""
    cands = " ".join(_PY_CANDIDATES)
    return ('s() ( ' + _FAR_SETTINGS_HOME_SH + 'F="' + _FAR_SEND_PATH + '"; if [ "$(head -c 2 "$F")" = "#!" ]; then '
            'for c in ' + cands + '; do if "$c" -c "import sys; sys.exit(sys.version_info < (3, 11))" '
            '>/dev/null 2>&1; then PY="$c"; break; fi; done; [ -n "$PY" ] || { echo "no python3>=3.11 on this box" >&2; exit 127; }; '
            'exec "$PY" "$F" "$@"; fi; exec "$F" "$@"); s')


def _windows_probe_command(addresses: Any, text: str) -> str:
    """Carry literal arguments across either Windows SSH login shell; `addresses` are tried in order until one sends."""
    def literal(value):
        return "'" + value.replace("'", "''") + "'"

    recipients = ", ".join(literal(target) for target in dict.fromkeys(addresses))
    script = f"""
$ProgressPreference = 'SilentlyContinue'
$root = $env:COORDINATOR_SETTINGS_HOME
$new = Join-Path $HOME '.agent-coordinator-settings'
$old = Join-Path $HOME '.coordinator-claude-settings'
if (!$root) {{ if ((Test-Path $old) -and !(Test-Path $new)) {{ $root = $old }} else {{ $root = $new }} }}
elseif ((Test-Path $new) -and ($root.TrimEnd('\\', '/') -ieq $old)) {{ $root = $new }}
$sender = Join-Path $root 'unimatrix/unimatrix-send.py'
foreach ($python in 'py', 'python', 'python3') {{
    $exe = Get-Command $python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$exe) {{ continue }}
    $prefix = @()
    if ($python -eq 'py') {{ $prefix = @('-3') }}
    & $exe.Source @prefix -c 'import sys; sys.exit(sys.version_info < (3, 11))'
    if ($LASTEXITCODE -ne 0) {{ continue }}
    foreach ($recipient in @({recipients})) {{
        & $exe.Source @prefix $sender --to $recipient --engine-notice {literal(text)}
        if ($LASTEXITCODE -eq 0) {{ exit 0 }}
    }}
    exit $LASTEXITCODE
}}
exit 127
"""
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -OutputFormat Text -EncodedCommand {encoded}"


def probe_box(member: dict, target: tuple[str, str], *, run_ssh: Any, fetch_receipts: Any, key: str,
              send_command: str | None = None, timeout: float = DEFAULT_TIMEOUT_S,
              interval: float = DEFAULT_INTERVAL_S, sleep: Any = time.sleep, now: Any = time.time,
              local_box: str | None = None, live_routes: Any = None) -> tuple[str, str, str, str]:
    """Probe one far box: (box, status, hop, detail).

    `live_routes(member)` (None = no fallback) yields `(address, [ssh option, ...])` after a dial that failed
    before its command ran; the first redial that connects is the result, and a redial carries the options as
    `member["ssh_options"]`. `run_ssh(member, key, command)` -> CompletedProcess, dialling `member["alias"]`; `fetch_receipts(session_id,
    since)` -> rows. The poll budget is `timeout / interval` receipts reads, never a clock deadline. The target
    is addressed by an ordered chain inside the one far command: `<name>.<local_box>` (a far box that mirrors
    two same-named sessions treats the bare name as ambiguous), the bare name, `<repo>-<id>-<local_box>`, then
    the session id; the first the far box resolves sends. `send_command` None runs `far_send_command()`."""
    box = member["box"]
    name, sid = target
    since = now() - 1
    baseline = _digests(fetch_receipts(sid, since))
    # Legacy spellings first (the oldest published sender resolves only these), the session id last: a far
    # router resolves a bare session id only for some vendors' rows. A far box may also know this box under
    # another label (an address, `<box>-lan`), hence the bare name before the id.
    addresses = list(dict.fromkeys([*([f"{name}.{_fold(local_box)}"] if local_box else []), name,
                                    _listed_name(name, local_box), sid]))
    addresses = [a for a in addresses if a]
    probe = new_probe(box)
    if send_command is None and _sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux").far_platform(box) == "win32":
        command = _windows_probe_command(addresses, probe)
    else:
        text = shlex.quote(probe)
        base = send_command or far_send_command()
        again = "s" if send_command is None else base
        command = f"{base} --to {shlex.quote(addresses[0])} --engine-notice {text}"
        for address in addresses[1:]:
            command += f" || {again} --to {shlex.quote(address)} --engine-notice {text}"
    res = run_ssh(member, key, command)
    retried = False
    reached = None
    tried: list[str] = []
    if live_routes is not None and res.returncode == 255 and _NOT_CONNECTED.search(_text(res.stderr)):
        for address, options in live_routes(member):
            tried.append(address)
            attempt = run_ssh({**member, "ssh_options": list(options)}, key, command)
            if not (attempt.returncode == 255 and _NOT_CONNECTED.search(_text(attempt.stderr))):
                res, reached = attempt, address
                break
    if reached is None and res.returncode == 255 and _CONNECT_TIMEOUT.search(_text(res.stderr)):
        retried = True
        res = run_ssh(member, key, command)
    note = RETRY_NOTE if retried else ""
    if reached is not None:
        old = member.get("pinned_hostname")
        note = f"reached at {reached}" + (f" (pinned HostName {old} stale)" if old else "")
    if res.returncode == 255:
        detail = _text(res.stderr).strip()[:200] or "ssh failed"
        if tried and reached is None:
            detail += f"; live addresses tried: {', '.join(tried)}"
        return box, MISSING, "ssh", detail + (f"; {note}" if note else "")
    send_failed = res.returncode != 0
    polls = max(1, int(timeout // interval)) if interval > 0 else 1
    for n in range(polls):
        if _digests(fetch_receipts(sid, since)) - baseline:
            return box, (ARRIVED if n == 0 else QUEUED), "relay-in", note
        if n + 1 < polls:
            sleep(interval)
    tail = f"; {note}" if note else ""
    if send_failed:
        err, outp = decode_clixml(_text(res.stderr)), decode_clixml(_text(res.stdout))
        said = (err or outp).strip()
        if _ENGINE_NOTICE_SKEW.search(err + "\n" + outp):
            return box, MISSING, "send", f"{SKEW_NOTE}: {said[:120]}" + tail
        return box, MISSING, "send", (said[:200] or f"rc {res.returncode}") + tail
    return box, MISSING, "relay-in", f"no receipt for {sid} within {timeout:g}s{tail}"


def run_gate(members: Any, target: tuple[str, str], *, run_ssh: Any, fetch_receipts: Any, route_for: Any, out: Any,
             required: set[str] | None = None, routes: dict | None = None, **kw: Any) -> list[str]:
    """Probe each member in order, print one line per box, return the missing REQUIRED box names.

    `route_for(member)` -> (alias, key) or a reason string (missing at hop route). A box outside `required`
    (None = every box) is probed and printed but never counted. `routes`, when given, is filled with each
    box's `route_for` result so a caller never resolves a route twice."""
    missing = []
    for m in members:
        box = m["box"]
        route = route_for(m)
        if routes is not None:
            routes[box] = route
        if isinstance(route, str):
            status, hop, detail = MISSING, "route", route
        else:
            _, status, hop, detail = probe_box({**m, "alias": route[0]}, target, run_ssh=run_ssh,
                                               fetch_receipts=fetch_receipts, key=route[1], **kw)
        needed = required is None or _fold(box) in required
        line = f"{box}: {status}" + (f" (hop {hop}{': ' + detail if detail else ''})" if status == MISSING
                                     else f" ({detail})" if detail else "")
        print(line + ("" if needed else " [not required]") if status == MISSING else line, file=out)
        if status == MISSING and needed:
            missing.append(box)
    return missing


def live_routes(member: dict, limit: int = ROUTES_TRIED) -> Any:
    """Yield `(address, [ssh option, ...])` for each live address of far `member`, at most `limit`.

    Runs only after the alias's dial failed. `ssh -G` supplies the pinned HostName, port and host-key identity once
    (a failure yields nothing: no identity, nothing to verify). Sources in order: fresh mDNS A records of each
    `.local` name, the machine-local address list (IPv4), the `<box>-lan` alias HostName, the `.local` names, the
    roster host; the pinned HostName is skipped as a literal. A failing source drops only itself. Each address
    passes a TCP connect first. Options pin `HostName`, strict host-key checking and the identity: another
    machine at the address is refused. Sets `member["pinned_hostname"]` for the box line."""
    try:
        fields = _sibling("unimatrix-roster.py", "unimatrix_inbound_gate_roster").ssh_fields(member["alias"])
        pinned = (fields.get("hostname") or "").strip()
        port = int(fields.get("port") or 22)
    except Exception:
        return
    if not pinned:
        return
    member["pinned_hostname"] = pinned
    identity = fields.get("hostkeyalias") or (pinned.lower() if port == 22 else f"[{pinned.lower()}]:{port}")
    try:
        box_id = _sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux").box_of(member["box"])
    except Exception:
        return
    host = str(member.get("host") or "").rpartition("@")[2]
    local_names: list[str] = []
    for name in (pinned, host, f"{box_id}.local"):
        if name.lower().endswith(".local") and name.lower() not in (n.lower() for n in local_names):
            local_names.append(name)

    def mdns() -> Any:
        autolink = _sibling("unimatrix-autolink.py", "unimatrix_inbound_gate_autolink")
        for name in local_names:
            yield from autolink.mdns_a_records(name)

    def listed() -> Any:
        import ipaddress
        mux = _sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
        far = _sibling("lib/unimatrix_far_addresses.py", "unimatrix_inbound_gate_far")
        for address in far.box_addresses(box_id, mux.machine_local_value):
            if ipaddress.ip_address(address.split("%", 1)[0]).version == 4:
                yield address

    def lan_alias() -> Any:
        autolink = _sibling("unimatrix-autolink.py", "unimatrix_inbound_gate_autolink")
        roster = _sibling("unimatrix-roster.py", "unimatrix_inbound_gate_roster")
        found = autolink.ssh_hostname(roster, f"{box_id}-lan")
        if found:
            yield found

    sources = (mdns, listed, lan_alias, lambda: iter(local_names), lambda: iter([host] if host else []))
    seen = {pinned.lower()}
    yielded = 0
    for source in sources:
        try:
            for address in source():
                address = str(address).strip()
                if not address or address.lower() in seen:
                    continue
                seen.add(address.lower())
                far = _sibling("lib/unimatrix_far_addresses.py", "unimatrix_inbound_gate_far")
                if not far.tcp_connect(address, port):
                    continue
                yield address, [f"HostName={address}", "StrictHostKeyChecking=yes", f"HostKeyAlias={identity}"]
                yielded += 1
                if yielded >= limit:
                    return
        except (OSError, ValueError, subprocess.SubprocessError):
            continue


_DEFAULT_LIVE_ROUTES = live_routes


def _ssh_runner(timeout: int = SSH_TIMEOUT_S) -> Any:
    def run(member: dict, key: str, command: str) -> subprocess.CompletedProcess:
        extra = [arg for opt in member.get("ssh_options", ()) for arg in ("-o", opt)]
        argv = ["ssh", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10", *extra, member["alias"], command]
        try:
            return subprocess.run(argv, capture_output=True, timeout=timeout, creationflags=_no_window())
        except Exception as ex:
            return subprocess.CompletedProcess(argv, 255, b"", f"{type(ex).__name__}: {ex}".encode())
    return run


def _roster_ctx() -> tuple[Any, Any]:
    roster = _sibling("unimatrix-roster.py", "unimatrix_inbound_gate_roster")
    mem = _sibling("unimatrix-membership.py", "unimatrix_inbound_gate_membership")
    return roster, mem


def main(argv=None, out=None, run_ssh=None, fetch_receipts=None, route_for=None, members=None, entries=None,
         local_box=None, sleep=time.sleep, required=READ_KEY, live_routes=None) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-inbound-gate.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--to", help="local session name the probes address (default: first live local session)")
    p.add_argument("--session-id", help="that session's id (default: its registry sessionId)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="per-box receipts poll budget, seconds")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="seconds between receipts polls")
    p.add_argument("--send-command", default=None,
                   help="command that runs unimatrix-send on the far box (default: the installed script by path "
                        "under a python >= 3.11 the far box resolves)")
    p.add_argument("--key", default=None, help="ssh identity replacing the control key of every box that has a control alias (default: the box's control key)")
    a = p.parse_args(argv)
    out = out or sys.stdout
    try:
        roster, mem = _roster_ctx()
        if members is None and roster._core_module("cloud_door").configured():
            print("inbound gate: no far box can be asked to send to a cloud session; run `unimatrix-https check`", file=out)
            return 0
        roster.export_settings_home()  # an ssh login session carries no env: pin the delivery default before any strict read
        if members is None:
            members = mem.verified_members(roster.settings_home())
        if entries is None:
            entries = roster.session_entries()
        if local_box is None:
            local_box = _sibling("unimatrix-peer-contract.py", "unimatrix_inbound_gate_contract").local_box()
    except Exception as ex:
        print(f"inbound gate: membership unusable: {type(ex).__name__}: {ex}", file=sys.stderr)
        return 2
    far = [m for m in members if _fold(m.get("box")) != _fold(local_box)]
    if not far:
        print("inbound gate: no far box is enrolled; nothing to probe", file=out)
        return 0
    target = local_target(entries, a.to, a.session_id)
    if target is None:
        print("inbound gate: no live local session to receive probes (pass --to NAME --session-id SID)",
              file=sys.stderr)
        return 2
    if fetch_receipts is None:
        relay = _sibling("unimatrix-relay.py", "unimatrix_inbound_gate_relay")
        fetch_receipts = lambda sid, since: relay.receipts(sid, since)["rows"]
    if required is READ_KEY:
        required = required_boxes()
        if required is None:
            print(f"inbound gate: machine-local key {REQUIRED_KEY} is unset; requiring any one enrolled far box "
                  f"(set the key to the comma-separated boxes that must pass)", file=sys.stderr)
    if route_for is None:
        def route_for(m: dict) -> tuple[str, str] | str:
            found = control_route(m["box"])
            if a.key and not isinstance(found, str):
                return found[0], a.key
            return found
    missing = [n for n in sorted(required or ()) if n != _fold(local_box) and not any(_fold(m["box"]) == n for m in far)]
    for n in missing:
        print(f"{n}: missing (hop roster: required box is not enrolled)", file=out)
    routes: dict[str, Any] = {}
    probed = run_gate(far, target, run_ssh=run_ssh or _ssh_runner(), fetch_receipts=fetch_receipts,
                      route_for=route_for, out=out, required=required, routes=routes, send_command=a.send_command,
                      timeout=a.timeout, interval=a.interval, sleep=sleep, local_box=local_box,
                      live_routes=live_routes or _DEFAULT_LIVE_ROUTES)
    missing += probed
    # One required far box that delivered passes the gate; the others (no control key, host down) stay printed.
    delivered = any(b not in probed for b in (m["box"] for m in far) if required is None or _fold(b) in required)
    if delivered or not missing:
        if missing:
            print(f"inbound gate: passed on a delivering box; missing required: {', '.join(missing)}", file=sys.stderr)
        return 0
    enrollable = [b for b, r in routes.items() if not isinstance(r, str)]
    print(f"inbound gate FAILED: no probe arrived from {', '.join(missing)}; enrollable far boxes (control route "
          f"present): {', '.join(enrollable) or 'none'}; set {REQUIRED_KEY} to the boxes that must pass", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
