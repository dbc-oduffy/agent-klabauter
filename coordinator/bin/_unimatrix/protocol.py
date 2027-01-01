"""Peer contract and cross-session wire protocol shared by Unimatrix router and adapters.

Defines the peers.json schema, cross-session frame build/parse, reply label, provenance stamp,
and box/agent row helpers. Stdlib-only and inert on import.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

from _unimatrix.addressing import box_slug
from _unimatrix.paths import box_id, is_ip_literal, local_box, safe_alias, settings_home

VENDORS = ("codex", "agy", "grok", "mistral", "muse")
NATIVE_ALIAS_VENDORS = ("mistral", "muse", "agy")
MUSE_ID_PREFIX_LEN = 8
VENDOR_FIELD = "unimatrixVendor"
BOX_FIELD = "unimatrixBox"
FAR_LIVE_AT_FIELD = "unimatrixFarLiveAt"
FAR_LIVE_TTL_S = 90
PROVENANCE_FIELDS = ("peer", "vendor", "target", "router_pid", "msg_id")

_RE_CACHE = {}


def _memo_re(key, pattern, flags: int = 0):
    if key not in _RE_CACHE:
        _RE_CACHE[key] = re.compile(pattern, flags)
    return _RE_CACHE[key]


def wrapper_re():
    """The cross-session wrapper pattern, compiled on first use so import stays inert."""
    return _memo_re("wrapper", r"^<cross-session-message[^>]*>\n?(.*?)\n?</cross-session-message>$", re.S)


def _from_name_re():
    return _memo_re("from_name", r'\sfrom-name="([^"]*)"')


def _to_name_re():
    return _memo_re("to_name", r'^<cross-session-message[^>]*?\sto-name="([^"]*)"')


def inbound_box(frame):
    """The box in the outer sender header, excluding quoted message content."""
    content = frame.get("message", {}).get("content", "")
    match = _memo_re("from_box", r'^<cross-session-message(?=\s)[^>]*?\sfrom-box="([^"]*)"').match(content)
    return match.group(1) if match else ""


class PeerConfigError(ValueError):
    """peers.json is malformed, names an unknown vendor, or repeats a peer name."""


def canonical_session_uuid(value):
    """Whether a value is the full canonical native session UUID."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


CODEX_REPO_COMPONENT_CAP = 20


def capped_codex_name(name) -> "str | object":
    """`name` with the repo component of a `<repo>-codex-<rest>` name cut to CODEX_REPO_COMPONENT_CAP, else `name`."""
    if not isinstance(name, str):
        return name
    match = re.fullmatch(r"([a-z0-9][a-z0-9-]*?)-codex-(.+)", name)
    if not match or len(match[1]) <= CODEX_REPO_COMPONENT_CAP:
        return name
    return f"{match[1][:CODEX_REPO_COMPONENT_CAP]}-codex-{match[2]}"


def owned_codex_address(row, target, expected_box=None):
    """Validate/project the engine's address; never allocate or reconstruct it."""
    if not isinstance(row, dict) or "address_version" not in row:
        return None
    name, box = row.get("name"), row.get("box")
    match = (re.fullmatch(
        rf"[a-z0-9][a-z0-9-]{{0,{CODEX_REPO_COMPONENT_CAP - 1}}}-codex-[a-z0-9][a-z0-9-]{{0,11}}-"
        r"(?:[a-z0-9]{3}|(?P<legacy>[1-9][0-9]{0,18}))", name)
             if isinstance(name, str) else None)
    if not (type(row.get("schema_version")) is int and row["schema_version"] == 1
            and row.get("provider") == "codex" and canonical_session_uuid(target) and row.get("session_id") == target
            and type(row.get("address_version")) is int and row["address_version"] == 1
            and isinstance(box, str) and box.strip() and match and len(name) <= 64
            and (match['legacy'] is None or int(match['legacy']) <= (1 << 63) - 1)
            and (expected_box is None or box.casefold() == expected_box.casefold())):
        raise PeerConfigError(f"invalid engine-owned Codex address for {target!r}")
    return {key: row[key] for key in ("schema_version", "provider", "session_id", "address_version", "name", "box")}


def read_codex_address(directory, target, expected_box=None):
    """Read only the canonical UUID's engine binding; missing legacy data is absent."""
    if not canonical_session_uuid(target):
        return None
    try:
        row = json.loads((Path(directory) / f"{target}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise PeerConfigError(f"cannot read engine address for {target}: {exc}") from exc
    if isinstance(row, dict) and "ended_at" in row:
        raise PeerConfigError(f"engine Codex binding is ended: {target}")
    return owned_codex_address(row, target, expected_box)


MINTED_MEMO_FILE = "minted-names.json"
MINTED_MEMO_MAX_ENTRIES = 2000


def _is_claude_row(row) -> bool:
    return isinstance(row, dict) and row.get("vendor") in (None, "claude")


def _folder_hex_projection(row) -> str:
    hexes = re.sub(r"[^0-9a-f]", "", str(row.get("sessionId") or "").lower())[:4]
    cwd = str(row.get("cwd") or "").rstrip("\\/")
    folder = re.sub(r"[^a-z0-9]+", "-", re.split(r"[\\/]", cwd)[-1].lower()).strip("-")[:59]
    address = f"{folder}-{hexes}" if folder and len(hexes) == 4 else ""
    return address if safe_alias(address) else ""


def _process_key(row) -> str:
    """Memo key of the live process a session row belongs to, else "" (a resume keeps it).

    `proc:<pid>:<procStart>@<cwd>` when the row records procStart, else `proc:<pid>@<cwd>`."""
    pid, cwd = row.get("pid"), str(row.get("cwd") or "")
    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and cwd):
        return ""
    started = row.get("procStart")
    return f"proc:{pid}:{started}@{cwd}" if started else f"proc:{pid}@{cwd}"


def minted_name(row, memo=None) -> str:
    """The Unimatrix roster name of a session row: a Claude row's minted `<repo>-<id>`, any other row's own name.

    A Claude row with nameSource `derived` or absent keeps `name`. Any other nameSource (auto, user, a title) means
    `name` is a display title: the answer is `memo[sessionId]` (the derived name seen earlier), else the same name
    remembered for the row's live process (a resume brings a new sessionId in the same process), else the
    `<folder>-<4 hex of sessionId>` projection, else `name` when neither is available.

    invariant: the harness owns the registry `name` and this never writes it; the Unimatrix roster name of a
    non-derived Claude row is this value, and the title is display only."""
    if not isinstance(row, dict):
        return ""
    name = row.get("name")
    name = name if isinstance(name, str) else ""
    from _unimatrix import cloud_door

    if _is_claude_row(row) and not row.get("unimatrixRemote") and not row.get("unimatrixMirror") and cloud_door.configured():
        # The harness makes a new name after each restart of a cloud VM; the session id stays.
        return _folder_hex_projection(row) or name
    if not _is_claude_row(row) or row.get("nameSource") in (None, "derived"):
        return name
    projection = _folder_hex_projection(row)
    process_key = _process_key(row)
    for key in (str(row.get("sessionId") or ""), process_key):
        remembered = memo.get(key) if isinstance(memo, dict) and key else None
        if not (isinstance(remembered, str) and safe_alias(remembered)):
            continue
        # invariant: only a procStart-stamped process key proves the same process; a bare pid can be recycled.
        same_process = key == process_key and bool(row.get("procStart"))
        if same_process or not _minted_for_another_session(remembered, row, projection):
            return remembered
    return projection or name


def _minted_for_another_session(remembered, row, projection) -> bool:
    """True when `remembered` ends in 4 hex digits that are not this row's sessionId prefix while the row has a computed projection: a stored name minted for another session id never beats the computed `<folder>-<4 hex>`."""
    hexes = re.sub(r"[^0-9a-f]", "", str(row.get("sessionId") or "").lower())[:4]
    tail = re.search(r"-([0-9a-f]{4})$", remembered)
    return bool(projection and tail and len(hexes) == 4 and tail.group(1) != hexes)


def auto_title_address(row) -> str:
    """The `<folder>-<4 hex>` projection for a Claude row whose harness name is an auto title (a /bg job), else "".

    A thin wrapper over the projection `minted_name` falls back to; it never consults the memo."""
    if not _is_claude_row(row) or row.get("nameSource") != "auto" or safe_alias(row.get("name")):
        return ""
    return _folder_hex_projection(row)


def router_state_dir() -> Path:
    """The router state directory (`<settings home>/unimatrix/router`) that holds footer-routes.json and the minted-names memo; never raises."""
    return settings_home() / "unimatrix" / "router"


def read_minted_memo(state_dir) -> dict:
    """The sessionId -> derived-name map at `<state_dir>/minted-names.json`; any read or shape failure gives {}."""
    try:
        data = json.loads((Path(state_dir) / MINTED_MEMO_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def record_minted(state_dir, rows) -> dict:
    """Remember each derived Claude row's name by sessionId so a later retitle maps back; returns the memo.

    A sessionId no live row carries is never dropped (an exited session resumes later under the same sessionId); the
    memo is bounded by MINTED_MEMO_MAX_ENTRIES, evicting the oldest-recorded first. The write is atomic and skipped
    when nothing changed; a write failure leaves the prior memo and never raises."""
    memo = read_minted_memo(state_dir)
    changed = False
    for row in rows or ():
        if not _is_claude_row(row) or row.get("nameSource") not in (None, "derived"):
            continue
        sid, name = row.get("sessionId"), row.get("name")
        if not (isinstance(name, str) and safe_alias(name)):
            continue
        if _minted_for_another_session(name, row, _folder_hex_projection(row)):
            continue
        for key in (sid if isinstance(sid, str) else "", _process_key(row)):
            if key and memo.get(key) != name:
                memo.pop(key, None)
                memo[key] = name
                changed = True
    while len(memo) > MINTED_MEMO_MAX_ENTRIES:
        del memo[next(iter(memo))]
        changed = True
    if changed:
        path = Path(state_dir) / MINTED_MEMO_FILE
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(memo), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            tmp.unlink(missing_ok=True)
    return memo


def mirror_addresses(row) -> list:
    """Addresses carried by a mirror, including a short Machine-a hostname."""
    own = row.get("name")
    far = row.get("unimatrixFarName")
    addresses = [own, far]
    if row.get("unimatrixMirror") and isinstance(row.get("unimatrixMirrorName"), str):
        # A pushed mirror (relay register_name) carries no far name; its bare registered name is the
        # session's address, or a bare send fails whenever the roster's own mirror row is absent.
        addresses.append(row["unimatrixMirrorName"])
    if isinstance(own, str) and "." in own and any(row.get(key) for key in ("unimatrixRemote", "macSocketPath", "unimatrixBox")):
        # A box restart flips the label between `<name>.<box>.local` and `<name>.<box>`; both reach the session.
        addresses.append(own[:-len(".local")] if own.lower().endswith(".local") else own + ".local")
        # A pushed mirror named before the `.local` strip carries `<name>.<box>-local`; that still reaches the session.
        stem, dot, label = own.partition(".")
        # The same holds for a `-lan` label, the form a peer's from= address drops.
        for suffix in ("-local", "-lan"):
            if dot and label.lower().endswith(suffix) and len(label) > len(suffix):
                addresses.append(f"{stem}.{label[:-len(suffix)]}")
    return addresses


def address_matches(wanted, address) -> bool:
    """True when `wanted` is `address`, or differs from it only in the case of the box label after the first dot.

    The stem never case-folds: two session names differing in case stay two sessions."""
    if wanted == address:
        return True
    if not (isinstance(wanted, str) and isinstance(address, str)):
        return False
    stem, dot, box = wanted.partition(".")
    other_stem, other_dot, other_box = address.partition(".")
    return bool(dot and other_dot and box) and stem == other_stem and box.casefold() == other_box.casefold()


def spell_address(name, listed) -> str:
    """`name` spelled as the one name in `listed` it matches by `address_matches`; unchanged when `listed` holds it
    verbatim, matches none, or matches several spellings."""
    if not isinstance(name, str) or name in listed:
        return name
    spellings = {n for n in listed if isinstance(n, str) and address_matches(name, n)}
    return next(iter(spellings)) if len(spellings) == 1 else name


def projected_addresses(row) -> list:
    """Extra pickable addresses only from a validated owned projection, including mirrors.

    Muse, Vibe and Agy rows project their safe aliases plus the canonical session UUID target; a bad shape projects nothing."""
    auto = auto_title_address(row)
    if auto:
        return [auto]
    if isinstance(row, dict) and row.get("vendor") in NATIVE_ALIAS_VENDORS:
        aliases = row.get("aliases", [])
        if (canonical_session_uuid(row.get("target")) and isinstance(aliases, list)
                and all(safe_alias(alias) for alias in aliases)):
            prefix = [f"muse-{row['target'][:MUSE_ID_PREFIX_LEN]}"] if row.get("vendor") == "muse" else []
            return list(dict.fromkeys([row["target"], *aliases, *prefix]))
        return []
    if not isinstance(row, dict) or row.get("vendor") != "codex":
        return []
    try:
        owned = owned_codex_address({**row, "name": row.get("unimatrixFarName") or row.get("name")}, row.get("target"))
    except PeerConfigError:
        return []
    aliases = row.get("aliases", [])
    if not owned or not isinstance(aliases, list) or not all(safe_alias(alias) for alias in aliases):
        return []
    return [row["target"], f"codex-{row['target']}", *aliases]


def load_peers(path, *, unsupported=None) -> list:
    """Read peers.json into [{name, vendor, target}], keeping a string role and a valid codexPid/codexProcStart."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    rows = data.get("peers") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise PeerConfigError(f'{path}: expected a list of peers or {{"peers": [...]}}')
    peers, seen, addresses = [], set(), {}
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise PeerConfigError(f"{path}: peer #{i} is not an object")
        peer = {}
        for key in ("name", "vendor", "target"):
            val = row.get(key)
            if not isinstance(val, str) or not val.strip():
                raise PeerConfigError(f"{path}: peer #{i} needs a non-empty string {key!r}")
            peer[key] = val
        known = peer["vendor"] in VENDORS
        if not known and unsupported is None:
            raise PeerConfigError(f"{path}: peer {peer['name']!r} has unknown vendor {peer['vendor']!r}")
        if "address_version" in row:
            if peer["vendor"] != "codex":
                raise PeerConfigError("engine-owned Codex address requires vendor codex")
            peer.update(owned_codex_address(row, peer["target"]))
        if "aliases" in row:
            aliases = row["aliases"]
            if not isinstance(aliases, list) or not all(safe_alias(alias) for alias in aliases):
                raise PeerConfigError(f"{path}: invalid peer aliases")
            peer["aliases"] = list(dict.fromkeys(aliases))
        if isinstance(row.get("role"), str):
            peer["role"] = row["role"]
        pid, started = row.get("codexPid"), row.get("codexProcStart")
        if type(pid) is int and pid > 0:
            peer["codexPid"] = pid
            if isinstance(started, str) and started:
                peer["codexProcStart"] = started
        if peer["name"] in seen:
            raise PeerConfigError(f"{path}: duplicate peer name {peer['name']!r}")
        seen.add(peer["name"])
        claims = [peer["name"], *peer.get("aliases", [])]
        if unsupported is not None:
            claims.append(peer["target"])
            if peer["vendor"] == "codex":
                claims.append("codex-" + peer["target"])
        for address in claims:
            owner = (peer["vendor"], peer["target"])
            if address in addresses and addresses[address] != owner:
                raise PeerConfigError(f"{path}: alias conflict for {address!r}")
            addresses[address] = owner
        if known:
            peers.append(peer)
        else:
            unsupported.append(f"unsupported vendor {peer['vendor']!r} for peer {peer['name']!r}")
    return peers


def parse_inbound(frame, *, with_reply_to=False):
    """Read the socket, display name and body; optionally include the outer wrapper's reply address."""
    sender = str(frame.get("from", "")).removeprefix("uds:")
    content = frame.get("message", {}).get("content", "")
    m = wrapper_re().match(content)
    body = m.group(1) if m else content
    header = content.partition(">")[0] if m else ""
    name = _from_name_re().search(header)
    display = name.group(1) if name else sender
    if not with_reply_to:
        return sender, display, body
    addr = _memo_re("from_address", r'\sfrom="([^"]*)"').search(header)
    reply_to = None
    if addr and "." in addr.group(1) and not addr.group(1).startswith("uds:") and addr.group(1) != display:
        box = inbound_box(frame)
        origin = display
        stamp = frame.get("provenance")
        consistent = (stamp is None or isinstance(stamp, dict) and stamp.get("peer") == display
                      and box and stamp.get("box") == box and isinstance(frame.get("msg_id"), str)
                      and frame["msg_id"] and stamp.get("msg_id") == frame["msg_id"])
        if consistent and isinstance(stamp, dict) and stamp.get("vendor") == "transport":
            origin = stamp.get("target")
        # invariant: an inconsistent named return must never fall back to an alias on another box.
        # A sender spells its box as the roster does ("Mac-mini"); the two name one box when their ids match.
        named = addr.group(1).removeprefix(f"{origin}.")
        reply_to = (f"{origin}.{box}" if consistent and safe_alias(origin) and safe_alias(box)
                    and named != addr.group(1) and box_id(named) == box_id(box) else "")
    return sender, display, body, reply_to


def intended_receiver(frame):
    """The receiver (a session name or role) a frame names in its wrapper's `to-name`, else ''."""
    m = _to_name_re().match(str(frame.get("message", {}).get("content", "")))
    return m.group(1) if m else ""


def role_of(name) -> str:
    """The role a session name carries: its name without box label and trailing id segment."""
    base = str(name).partition(".")[0]
    head, sep, _ = base.rpartition("-")
    return head if sep and head else base


def holds_receiver(session_name, receiver) -> bool:
    """True when the session called `session_name` is `receiver`, by name (box label ignored) or by role."""
    base = str(session_name).partition(".")[0]
    want = str(receiver).partition(".")[0]
    return bool(want) and want in (base, role_of(base))


def label(peer, text) -> str:
    """Prefix a reply with the peer that produced it."""
    return f"[{peer}] {text}"


def build_frame(from_endpoint, from_name, text, msg_id=None, from_box=None, to_name=None, from_repo=None):
    """Cross-session user frame carrying `text` from `from_endpoint` (a socket path or pipe).

    `from_repo` adds a from-repo attribute: the sender's repo, beside its route name."""
    from_name = from_name.replace('"', "'")
    box_attr = f' from-box="{str(from_box).replace(chr(34), chr(39))}"' if from_box else ""
    if from_repo:
        box_attr += f' from-repo="{str(from_repo).replace(chr(34), chr(39))}"'
    if to_name:
        box_attr += f' to-name="{str(to_name).replace(chr(34), chr(39))}"'
    content = (f'<cross-session-message from="uds:{from_endpoint}" from-name="{from_name}"{box_attr}>\n'
               f"{text}\n</cross-session-message>")
    return {"msgV": 1, "msg_id": msg_id or str(uuid.uuid4()), "type": "user",
            "message": {"role": "user", "content": content}, "priority": "next",
            "from": f"uds:{from_endpoint}"}


def stamp(frame, peer, vendor, target, router_pid, from_box=None):
    """Return a copy of `frame` with a `provenance` object and `from_name` set to the peer name."""
    out = dict(frame)
    out["provenance"] = {"peer": peer, "vendor": vendor, "target": target,
                         "router_pid": router_pid, "msg_id": frame.get("msg_id")}
    if from_box:
        out["provenance"]["box"] = from_box
    out["from_name"] = peer
    return out


BOX_QUALIFIED_MARK = "-on-"  # a name a box minted for itself (grok's `...-on-<box>`) already carries its box


def listed_name(name, box) -> str:
    """The roster NAME of a Claude row: `<stem>-<box slug>`, the stem being `name` minus a `.<box>` mirror suffix.

    `name` comes back unchanged when `box` has no slug, the stem already ends in it, or the result is no safe alias."""
    slug = box_slug(box)
    if not isinstance(name, str) or not name or not slug:
        return name
    parts = name.split(".")
    stem = next((".".join(parts[:cut]) for cut in range(1, len(parts)) if box_slug(box_id(".".join(parts[cut:]))) == slug), name)
    if stem.casefold().endswith(f"-{slug}"):
        return stem
    return f"{stem}-{slug}" if safe_alias(f"{stem}-{slug}") else name


def agent_row(entry, local_box_name, memo=None) -> dict:
    """Roster row {name, box, vendor, this_box} from one session entry; a Claude row's `name` is
    `listed_name(minted_name(entry, memo), box)`, local or mirrored (the bare minted name and the mirror's
    `<name>.<Box>` still resolve as send addresses).

    title: carried only when the harness name differs from the minted name.
    leg_mode: carried only when the entry stamps `pending` (a spool-only agy face).
    leg_served: carried with a pending leg_mode when the entry stamps it true (the leg runs its PreInvocation or PreToolUse hook)."""
    sid = str(entry.get("sessionId") or "")
    vendor = entry.get(VENDOR_FIELD) or entry.get("vendor") or ("peer" if sid.startswith("peer-") else "claude")
    box = entry.get(BOX_FIELD) or entry.get("box") or local_box_name
    minted = minted_name(entry, memo) if vendor == "claude" else ""
    listed = listed_name(minted, box) if minted and BOX_QUALIFIED_MARK not in minted else minted
    row = {"name": listed or entry.get("name"), "box": box, "vendor": vendor, "this_box": box == local_box_name}
    if minted and minted != entry.get("name"):
        row["title"] = entry.get("name")
    if entry.get("leg_mode") == "pending":
        row["leg_mode"] = "pending"
        if entry.get("leg_served") is True:
            row["leg_served"] = True
    return row


def self_row(entries, session_id, local_box_name):
    """The agent_row of the entry whose `sessionId` equals `session_id` exactly, else None."""
    if not session_id:
        return None
    for entry in entries:
        if entry.get("sessionId") == session_id:
            return agent_row(entry, local_box_name)
    return None


def split_by_box(rows, local_box_name, self_name=None):
    """Split agent_rows into (same, other): rows on `local_box_name` and rows elsewhere."""
    same, other = [], []
    for row in rows:
        if self_name is not None and row.get("name") == self_name:
            continue
        (same if row.get("box") == local_box_name else other).append(row)
    return same, other


def far_liveness_fresh(entry, now=None) -> bool:
    """True when the relay's epoch-second stamp on `entry` is within FAR_LIVE_TTL_S of `now` (default: this box's clock).

    Absent, non-numeric, expired and future-dated (more than the TTL ahead) stamps are not fresh."""
    stamp = entry.get(FAR_LIVE_AT_FIELD) if isinstance(entry, dict) else None
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp != stamp:
        return False
    return abs((time.time() if now is None else now) - stamp) <= FAR_LIVE_TTL_S


ORIGIN_STAMPED_VENDORS = ("mistral", "vibe")


def origin_unverified(entry, now=None) -> bool:
    """True for a far or mirror row of a vendor whose origin liveness only a fresh FAR_LIVE_AT stamp proves.

    Scoped to ORIGIN_STAMPED_VENDORS: every other vendor's far-liveness semantics are unchanged."""
    if not isinstance(entry, dict) or entry.get("vendor") not in ORIGIN_STAMPED_VENDORS:
        return False
    if not (entry.get("unimatrixMirror") or entry.get("unimatrixRemote") or entry.get("macSocketPath")):
        return False
    return not far_liveness_fresh(entry, now)


__all__ = [
    "BOX_FIELD", "FAR_LIVE_AT_FIELD", "FAR_LIVE_TTL_S", "ORIGIN_STAMPED_VENDORS", "PROVENANCE_FIELDS", "PeerConfigError", "VENDOR_FIELD", "VENDORS",
    "address_matches", "agent_row", "box_id", "build_frame", "far_liveness_fresh", "holds_receiver", "inbound_box", "intended_receiver",
    "is_ip_literal", "label", "listed_name", "load_peers", "local_box", "minted_name", "mirror_addresses", "origin_unverified", "owned_codex_address",
    "parse_inbound", "projected_addresses", "read_codex_address", "read_minted_memo", "record_minted", "role_of", "router_state_dir",
    "safe_alias", "self_row", "spell_address", "split_by_box", "stamp", "wrapper_re",
]
