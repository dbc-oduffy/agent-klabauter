"""Resolve a grantee box token against the verified Unimatrix membership into a box.json ssh row.

A member box absent from ``box.json`` is still reachable: the signed membership snapshot names its
host, user and box id, and autolink's ``resolve_key`` names the relay key. The resolved row is
materialised through ``box_registry.register`` so ``box_transport._relay_registered`` admits it.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import ipaddress
import os
import re
import subprocess
from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.group_em import box_registry

BOX_UNKNOWN = "BOX_UNKNOWN"
_BIN = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
_MODULES: dict = {}
# The Group EM identity predates the Mini's signed Unimatrix membership name.
_MEMBER_ID_ALIASES = {"box-65fdb5b0": "mac-mini"}


def _load(name: str, filename: str):
    if name not in _MODULES:
        spec = importlib.util.spec_from_file_location(name, _BIN / filename)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MODULES[name] = mod
    return _MODULES[name]


def _membership():
    return _load("unimatrix_membership", "unimatrix-membership.py")


def _autolink():
    return _load("unimatrix_autolink", "unimatrix-autolink.py")


def _roster():
    return _load("unimatrix_roster", "unimatrix-roster.py")


def _registry_name_sets(home_path: Path) -> list[set]:
    """Folded names of each registered box row: its stable ``box_id``, ``capability.name`` and prior ``names``."""
    fold = box_registry.fold_box_id
    sets = []
    for row in box_registry.read_boxes(box_registry._group_em_dir(home_path)):
        cap = row.get("capability")
        raw = [row.get("box_id"), cap.get("name") if isinstance(cap, dict) else None]
        prior = row.get("names")
        raw += prior if isinstance(prior, list) else []
        sets.append({fold(n) for n in raw if isinstance(n, str) and n})
    return sets


def _matches(member: dict, user: Optional[str], name: str, registry: tuple = ()) -> bool:
    """True when ``name`` names ``member``: by its roster box/host or signed ``box_id``, or by any name set of a registry
    row that shares one of those names (a box renamed since the roster was signed)."""
    fold = box_registry.fold_box_id
    names = {fold(member["box"]), fold(member["host"]), fold(member["host"].split(".")[0])}
    if member.get("box_id"):
        names.add(fold(member["box_id"]))
    canonical = _MEMBER_ID_ALIASES.get(fold(name))
    if canonical is not None:
        return canonical == fold(member["box"]) and (user is None or user == member["user"])
    for row in registry:
        if names & row:
            names |= row
    return fold(name) in names and (user is None or user == member["user"])


def _split_token(token: str) -> Optional[tuple[Optional[str], str]]:
    """``(user, name)`` for ``[user@]name``; None for a blank token or an empty user/name part."""
    if not isinstance(token, str) or not token.strip():
        return None
    user, at, name = token.rpartition("@")
    if not at:
        return None, name
    return (user, name) if user and name else None


def member_box_id(token: str, home=None, run=None) -> Optional[str]:
    """The verified membership's box id naming ``token`` (box id in any case, member host, ``.local`` form,
    optional ``user@``), else None. Spawns nothing on a cache-hit snapshot; never registers a row."""
    parts = _split_token(token)
    if parts is None:
        return None
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
    except Exception:  # noqa: BLE001 - an unverifiable membership leaves the token as typed
        return None
    registry = tuple(_registry_name_sets(home_path))
    member = next((m for m in members or () if _matches(m, *parts, registry)), None)
    return member["box"] if member else None


def listed_ids(home=None, run=None) -> set:
    """Folded box ids the verified member list names, member name and signed id alike; empty when it cannot be verified."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
    except Exception:  # noqa: BLE001 - an unverifiable membership ranks no row
        return set()
    fold = box_registry.fold_box_id
    ids = {fold(m[key]) for m in members or () for key in ("box", "box_id") if m.get(key)}
    return ids | {alias for alias, name in _MEMBER_ID_ALIASES.items() if name in ids}


def member_name_for_issuer(members, box_id: object) -> Optional[str]:
    """The verified member's box name that ``box_id`` names: by name fold, then by signed ``box_id``.
    None for an unlisted id."""
    if not isinstance(box_id, str) or not box_id:
        return None
    same = box_registry.same_box
    for key in ("box", "box_id"):
        found = next((m["box"] for m in members or () if same(m.get(key), box_id)), None)
        if found is not None:
            return found
    return None


def member_for_issuer(box_id: object, home=None, run=None) -> Optional[str]:
    """The verified member box name for an issuer's ``box_id`` (a member name or its opaque ``box-<hex>`` id),
    else None. One snapshot read; an unverifiable membership is None."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
        return member_name_for_issuer(members, box_id)
    except Exception:  # noqa: BLE001 - an unverifiable membership resolves nothing
        return None


def _own_relay_bodies() -> set:
    """Public key bodies in ``~/.ssh`` whose private half lies beside them. A lone ``.pub`` is a peer's, not ours."""
    bodies = set()
    try:
        found = sorted((Path.home() / ".ssh").glob("*.pub"))
    except (OSError, RuntimeError):
        return bodies
    for pub in found:
        try:
            if pub.with_suffix("").is_file():
                parts = pub.read_text(encoding="utf-8").split()
                if len(parts) > 1 and parts[0] == "ssh-ed25519":
                    bodies.add(parts[1])
        except (OSError, ValueError):
            continue
    return bodies


def own_member_name(home=None, run=None) -> Optional[str]:
    """This box's own member name in the verified membership, proven by the relay keys it holds; else None.

    The member with a relay key held here that no other member lists. Failing that, the member whose every relay
    key is held here (two members can list the same keys). More than one candidate is None. Never the hostname."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        mem = _membership()
        members = mem.verified_members(home_path, run=run or subprocess.run)
        held = _own_relay_bodies() if members else set()
        if not held:
            return None
        keys = {m["box"]: set(mem.member_key_bodies(m)) for m in members}
    except Exception:  # noqa: BLE001 - an unverifiable membership names nothing
        return None
    sole = [b for b, own in keys.items() if (own & held) - set().union(*(k for o, k in keys.items() if o != b))]
    named = sole or [b for b, own in keys.items() if own <= held]
    return named[0] if len(named) == 1 else None


def wire_name(home=None) -> str:
    """The name this box puts on a signed envelope: its verified member name, else its ``local_box_id``."""
    return own_member_name(home) or box_registry.local_box_id(home)


def peer_member(peer: object, home=None, run=None) -> tuple[Optional[str], Optional[str]]:
    """``(member box name, None)`` when ``peer`` is the name of a verified member, else ``(None, refusal reason)``.

    By member name only: ``peer`` is what the relay proved from the caller's key, never a payload field."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
    except Exception as exc:  # noqa: BLE001 - an unverifiable membership proves no peer
        return None, f"membership_unverified:{str(exc)[:120]}"
    if not members:
        return None, "membership_unverified:no_snapshot"
    found = next((m["box"] for m in members if box_registry.same_box(m["box"], peer)), None)
    return (found, None) if found else (None, "not_member")


def issuer_pin_name(box_id: object, home=None, run=None) -> str:
    """The name ``box_key`` looks the issuer's pin up under: the resolved member name when a key is pinned
    there, else the raw ``box_id`` (an unresolved id, or a key pinned under the opaque id)."""
    from coordinator_core.group_em import box_key

    raw = str(box_id)
    if not raw.lower().startswith("box-") and box_key.pinned_fingerprint(raw, home) is not None:
        return raw
    name = member_for_issuer(box_id, home, run)
    if name is not None and box_key.pinned_fingerprint(name, home) is not None:
        return name
    return raw


def _registered_alias(al, roster, member: dict, run) -> Optional[str]:
    """The ``unimatrix.far_boxes`` ssh alias this box's links dial for ``member``, else None.

    The membership host is an mDNS name that need not resolve from here; the registered alias carries the
    working route. An absent registry, no match or any lookup failure is None: the caller dials the member host."""
    if not (callable(getattr(al, "far_boxes_status", None)) and callable(getattr(al, "member_alias", None))):
        return None
    try:
        aliases = al.far_boxes_status(roster)[0]
        alias = al.member_alias(roster, member["box"], member["host"], aliases, run=run)
    except Exception:  # noqa: BLE001 - the lookup is best effort; the member host is the fallback route
        return None
    return alias if alias in aliases else None


_CONTROL_ALIAS_PREFIX = "unimatrix-control-"
_CONTROL_KEY_PREFIX = "unimatrix_control_"


def member_roster(home=None, run=None) -> list[dict]:
    """One ``{box_id, names}`` per ``user@host`` of the verified membership; ``[]`` when it is absent or unverifiable.

    ``names`` holds every member name at that dial name, the host, and each ``_MEMBER_ID_ALIASES`` id that maps
    to one of those members. ``box_id`` is the last member listed there. Reads only; never writes the registry."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
    except Exception:  # noqa: BLE001 - an unverifiable membership names no peers
        return []
    fold = box_registry.fold_box_id
    groups: dict = {}
    for m in members or ():
        group = groups.setdefault(f"{m['user']}@{m['host']}", {"box_id": m["box"], "names": []})
        group["box_id"] = m["box"]
        for name in (m["box"], m["host"]):
            if name not in group["names"]:
                group["names"].append(name)
    for group in groups.values():
        folded = {fold(n) for n in group["names"]}
        for alias_id, canonical in _MEMBER_ID_ALIASES.items():
            if fold(canonical) in folded and alias_id not in group["names"]:
                group["names"].append(alias_id)
    return list(groups.values())


def roster_problem(home=None, run=None) -> Optional[str]:
    """Why ``member_roster`` is empty: ``membership_unverified:<why>``, else None when the membership verifies."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = _membership().verified_members(home_path, run=run or subprocess.run)
    except Exception as exc:  # noqa: BLE001 - the cause is the return value
        return f"membership_unverified:{type(exc).__name__}:{str(exc)[:120]}"
    return None if members else "membership_unverified:no_snapshot"


def _usable_key(key: object) -> bool:
    """True for a relay key path that is not option-like and not an ``unimatrix_control_*`` (full-shell) key."""
    if not isinstance(key, str) or not key or key.startswith("-"):
        return False
    return not re.split(r"[\\/]", key)[-1].startswith(_CONTROL_KEY_PREFIX)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _system_ssh_config() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("ProgramData") or os.environ.get("SystemDrive", "C:") + os.sep + "ProgramData") / "ssh" / "ssh_config"
    return Path("/etc/ssh/ssh_config")


def _config_identity_file(al, alias: str, ask=None) -> Optional[str]:
    """``al.ssh_identity_file`` read from the ssh config files, without ``ssh -G``.

    ``ask()`` (the ``ssh -G`` read) answers instead wherever the files alone cannot give its answer:
    a ``Match`` block, a system-wide ``IdentityFile``, an ``Include`` not followed for sure, or a token or
    variable not expanded here."""
    def ssh_answer() -> Optional[str]:
        return ask() if ask else None

    if any(k in ("match", "identityfile", "unsure") for k, _ in al._ssh_config_lines(_system_ssh_config())):
        return ssh_answer()
    host = alias.rpartition("@")[2]
    live, hostname, declared = True, None, []
    for key, val in al._ssh_config_lines(Path(os.path.expanduser("~/.ssh")) / "config"):
        if key == "host":
            pats = val.split()
            live = any(fnmatch.fnmatchcase(host, p) for p in pats if not p.startswith("!")) and not any(
                fnmatch.fnmatchcase(host, p[1:]) for p in pats if p.startswith("!"))
        elif key in ("match", "unsure"):
            return ssh_answer()
        elif key == "hostname" and live and hostname is None:
            hostname = val.strip('"').replace("%h", host)
        elif key == "identityfile" and live:
            declared.append(val.strip('"'))
    for raw in declared:
        text = raw.replace("%d", "~").replace("%h", hostname or host)
        if "%" in text or "$" in text:
            return ssh_answer()
        path = Path(os.path.expanduser(text))
        if (path.name not in al.SSH_DEFAULT_IDENTITIES and path.suffix.lower() != ".pub"
                and not al.hands_on_key(path) and path.is_file()):
            return str(path)
    return None


def member_routes(names, home=None, run=None) -> Iterator[dict]:
    """Lazily yield ``{host, key, names}`` for the first verified member that any of ``names`` matches.

    Order: ``user@host`` from the membership, then ``user@<alias>`` for each ssh alias (``unimatrix.far_boxes``
    and the ssh config, control aliases dropped) that ``matching_aliases`` finds for the member host. The key is
    ``resolve_key`` on the dial name, or on the bare alias; a route whose key is option-like or an
    ``unimatrix_control_*`` key is skipped, as is a dial name failing ``ALIAS_RE`` or an IP-literal host.
    Reads only; never writes the registry. Raises ``LookupError(<why>)`` when the membership cannot be verified,
    no member matches, or no usable route exists."""
    home_path = Path(home) if home is not None else box_registry.settings_home()
    run = run or subprocess.run
    mem = _membership()
    try:
        members = mem.verified_members(home_path, run=run)
    except mem.MembershipError as exc:
        raise LookupError(f"membership_unverified:{str(exc)[:120]}") from None
    if not members:
        raise LookupError("membership_unverified:no_snapshot")
    wanted = [n for n in (names or ()) if isinstance(n, str) and n]
    registry = tuple(_registry_name_sets(home_path))
    member = next((m for m in members if any(_matches(m, None, n, registry) for n in wanted)), None)
    if member is None:
        raise LookupError("not_a_member")
    al, roster = _autolink(), _roster()
    user, host = member["user"], member["host"]
    local_fn = lambda r, a: al.machine_local_key(r, a, run=run)  # noqa: E731
    ssh_fn = lambda r, a: al.ssh_identity_file(r, a, run=run)  # noqa: E731
    if run is subprocess.run and hasattr(al, "_ssh_config_lines"):
        ssh_g = ssh_fn
        ssh_fn = lambda r, a: _config_identity_file(al, a, ask=lambda: ssh_g(r, a))  # noqa: E731
    seen: set = set()

    def route(target: str, alias: str) -> Optional[dict]:
        if target in seen:
            return None
        key = al.resolve_key(roster, alias, local_fn=local_fn, ssh_fn=ssh_fn)
        if not _usable_key(key):
            return None
        seen.add(target)
        return {"host": target, "key": key, "names": list(wanted)}

    dial = f"{user}@{host}"
    if al.ALIAS_RE.fullmatch(dial) and not _is_ip_literal(host):
        first = route(dial, dial)
        if first is not None:
            yield first
    yielded = bool(seen)
    try:  # alias lookup runs only after the dial-name route was consumed
        aliases = list(al.far_boxes_status(roster)[0]) + list(al.ssh_config_aliases())
    except Exception:  # noqa: BLE001 - the alias lookup is best effort; the dial name was the first route
        aliases = []
    aliases = [
        a for a in dict.fromkeys(aliases)
        if isinstance(a, str) and not a.rpartition("@")[2].startswith(_CONTROL_ALIAS_PREFIX)
        and (("@" not in a) or a.partition("@")[0] == user)
    ]
    try:
        for alias in al.matching_aliases(roster, host, aliases, run=run):
            target = alias if "@" in alias else f"{user}@{alias}"
            found = route(target, alias)
            if found is not None:
                yielded = True
                yield found
    except Exception:  # noqa: BLE001 - a failing alias lookup ends the alias routes
        pass
    if not yielded:
        raise LookupError("no_usable_route")


def resolve_member_box(token: str, home=None, run=None) -> dict:
    """Resolve ``token`` (box id, ``user@box``, member host, or a registered row's stable id, current or prior name) to a registered ssh box row.

    Returns ``{"ok": True, "box": <box.json row>}`` or ``{"ok": False, "reason": BOX_UNKNOWN |
    "membership_unverified:<why>"}``. An unverifiable, absent or unpinned snapshot is
    ``membership_unverified``; a verified snapshot that does not list the token is ``BOX_UNKNOWN``.
    A cache-hit ``verified_members`` spawns nothing; the relay key lookup is the only other spawn.
    """
    if not isinstance(token, str) or not token.strip():
        return {"ok": False, "reason": BOX_UNKNOWN}
    run = run or subprocess.run
    user, at, name = token.rpartition("@")
    if not at:
        user = None
    elif not user or not name:
        return {"ok": False, "reason": BOX_UNKNOWN}
    try:
        mem = _membership()
    except OSError as exc:
        return {"ok": False, "reason": f"membership_unverified:library_absent:{type(exc).__name__}"}
    home_path = Path(home) if home is not None else box_registry.settings_home()
    try:
        members = mem.verified_members(home_path, run=run)
    except mem.MembershipError as exc:
        return {"ok": False, "reason": f"membership_unverified:{str(exc)[:120]}"}
    if not members:
        return {"ok": False, "reason": "membership_unverified:no_snapshot"}
    registry = tuple(_registry_name_sets(home_path))
    member = next((m for m in members if _matches(m, user, name, registry)), None)
    if member is None:
        return {"ok": False, "reason": BOX_UNKNOWN}
    al, roster = _autolink(), _roster()
    remote = _registered_alias(al, roster, member, run) or f"{member['user']}@{member['host']}"
    key = al.resolve_key(
        roster,
        remote,
        local_fn=lambda r, a: al.machine_local_key(r, a, run=run),
        ssh_fn=lambda r, a: al.ssh_identity_file(r, a, run=run),
    )
    if not isinstance(key, str) or not key:
        return {"ok": False, "reason": "membership_unverified:no_relay_key"}
    directory = box_registry._group_em_dir(home_path)
    box_id = member["box"]
    existing = next((b for b in box_registry.read_boxes(directory) if b.get("box_id") == box_id), None)
    prior = existing.get("transport") if isinstance(existing, dict) else None
    transport = {"kind": "ssh", "host": remote, "relay_key": key}
    if isinstance(prior, dict):
        for extra in ("remote_shell", "ssh"):
            if extra in prior:
                transport[extra] = prior[extra]
        if prior == transport:
            return {"ok": True, "box": existing}
    row = box_registry.register(
        home_path, existing["capability"] if existing else {}, directory=directory,
        box_id=box_id, transport=transport,
    )
    return {"ok": True, "box": row}
