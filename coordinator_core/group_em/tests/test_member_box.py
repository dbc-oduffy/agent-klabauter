import base64

import pytest

from coordinator_core.group_em import box_registry, box_transport, member_box
from pathlib import Path


class _Mem:
    class MembershipError(Exception):
        pass

    def __init__(self, members=None, error=None) -> None:
        self.members, self.error = members or [], error
        self.calls = 0

    def verified_members(self, home, run=None):
        self.calls += 1
        if self.error:
            raise self.MembershipError(self.error)
        return list(self.members)


class _Autolink:
    def __init__(self, key: str = "/keys/relay") -> None:
        self.key = key

    def machine_local_key(self, roster, alias, run=None) -> None:
        return None

    def ssh_identity_file(self, roster, alias, run=None) -> None:
        return None

    def resolve_key(self, roster, alias, local_fn=None, ssh_fn=None) -> str:
        assert alias == "example-operator@machine-b.local"
        return self.key


MEMBER = {"box": "machine-b", "host": "machine-b.local", "user": "example-operator"}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    def wire(members=(MEMBER,), error=None, key: str = "/keys/relay") -> _Mem:
        mem = _Mem(list(members), error)
        monkeypatch.setattr(member_box, "_membership", lambda: mem)
        monkeypatch.setattr(member_box, "_autolink", lambda: _Autolink(key))
        monkeypatch.setattr(member_box, "_roster", lambda: object())
        return mem

    return wire


@pytest.mark.parametrize(
    ("name", "folded"),
    [
        ("Machine-b", "machine-b"),
        ("machine-b.local", "machine-b"),
        ("Machine-b-LAN", "machine-b"),
        ("machine-b-lan.local", "machine-b"),
        ("mac-mini", "mac-mini"),
        ("machine-b-lan2", "machine-b-lan2"),
        ("-lan", "-lan"),
        (".local", ".local"),
    ],
)
def test_fold_box_id_strips_only_case_dot_local_and_dash_lan(name, folded) -> None:
    assert box_registry.fold_box_id(name) == folded


def test_same_box_is_the_fold_equality() -> None:
    assert box_registry.same_box("Machine-b.local", "machine-b-lan")
    assert not box_registry.same_box("machine-b", "machine_b2")
    assert not box_registry.same_box("machine-b", None)


@pytest.mark.parametrize("token", ["machine-b-lan", "Machine-b-LAN", "example-operator@machine-b-lan"])
def test_lan_spelling_resolves_to_the_member_box_id(tmp_path: Path, wired, token) -> None:
    wired()
    assert member_box.member_box_id(token, home=tmp_path) == "machine-b"


@pytest.mark.parametrize("token", ["machine-b", "example-operator@machine-b", "machine-b.local", "example-operator@machine-b.local", "Machine-b"])
def test_member_token_forms_register_an_ssh_row(tmp_path: Path, wired, token) -> None:
    wired()
    out = member_box.resolve_member_box(token, home=tmp_path)
    assert out["ok"] is True
    assert out["box"]["box_id"] == "machine-b"
    assert out["box"]["transport"] == {"kind": "ssh", "host": "example-operator@machine-b.local", "relay_key": "/keys/relay"}
    directory = box_registry._group_em_dir(tmp_path)
    assert [b["box_id"] for b in box_registry.read_boxes(directory)] == ["machine-b"]


def test_registered_row_is_admitted_by_relay_registered(tmp_path: Path, wired, monkeypatch: pytest.MonkeyPatch) -> None:
    wired()
    box = member_box.resolve_member_box("machine-b", home=tmp_path)["box"]
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [box])
    assert box_transport._relay_registered(box, "example-operator@machine-b.local", "/keys/relay") is True


def test_unlisted_token_is_box_unknown_and_writes_nothing(tmp_path: Path, wired) -> None:
    wired()
    out = member_box.resolve_member_box("nobody", home=tmp_path)
    assert out == {"ok": False, "reason": member_box.BOX_UNKNOWN}
    assert box_registry.read_boxes(box_registry._group_em_dir(tmp_path)) == []


def test_wrong_user_is_box_unknown(tmp_path: Path, wired) -> None:
    wired()
    assert member_box.resolve_member_box("mallory@machine-b", home=tmp_path)["reason"] == member_box.BOX_UNKNOWN


def test_unverifiable_membership_is_named_and_writes_nothing(tmp_path: Path, wired) -> None:
    wired(error="bad signature")
    out = member_box.resolve_member_box("machine-b", home=tmp_path)
    assert out == {"ok": False, "reason": "membership_unverified:bad signature"}
    assert box_registry.read_boxes(box_registry._group_em_dir(tmp_path)) == []


def test_no_snapshot_is_membership_unverified(tmp_path: Path, wired) -> None:
    wired(members=())
    assert member_box.resolve_member_box("machine-b", home=tmp_path)["reason"] == "membership_unverified:no_snapshot"


def test_blank_token_is_box_unknown(tmp_path: Path, wired) -> None:
    wired()
    assert member_box.resolve_member_box("  ", home=tmp_path)["reason"] == member_box.BOX_UNKNOWN
    assert member_box.resolve_member_box("@box", home=tmp_path)["reason"] == member_box.BOX_UNKNOWN


def test_reresolve_keeps_row_and_preserves_remote_shell(tmp_path: Path, wired) -> None:
    wired()
    first = member_box.resolve_member_box("machine-b", home=tmp_path)["box"]
    again = member_box.resolve_member_box("machine-b", home=tmp_path)["box"]
    assert again["registered_at"] == first["registered_at"]
    directory = box_registry._group_em_dir(tmp_path)
    box_registry.register(
        tmp_path, {}, directory=directory, box_id="machine-b",
        transport={**first["transport"], "remote_shell": "cmd"},
    )
    third = member_box.resolve_member_box("machine-b", home=tmp_path)["box"]
    assert third["transport"]["remote_shell"] == "cmd"


RENAMED = {"box": "machine-a", "host": "machine-a.local", "user": "example-operator"}


def _registry_row(home: Path, box_id: str, name: str, prior: list) -> None:
    box_registry._write(
        box_registry._boxes_dir(box_registry._group_em_dir(home)) / (box_id + ".json"),
        {"schema_version": 1, "kind": box_registry.KIND, "box_id": box_id, "root": str(home),
         "capability": {"name": name}, "registered_at": 1.0, "names": prior},
    )


@pytest.mark.parametrize("token", ["box-df624266", "Gypsy", "example-operator@gypsy", "machine-a", "MACHINE-A.local"])
def test_renamed_box_resolves_by_stable_id_current_and_prior_name(tmp_path: Path, wired, monkeypatch, token) -> None:
    mem = wired(members=(RENAMED,))
    monkeypatch.setattr(member_box, "_autolink", lambda: _Autolink())
    monkeypatch.setattr(_Autolink, "resolve_key", lambda self, roster, alias, local_fn=None, ssh_fn=None: "/keys/relay")
    _registry_row(tmp_path, "box-df624266", "Gypsy", ["machine-a"])
    assert member_box.member_box_id(token, home=tmp_path) == "machine-a"
    out = member_box.resolve_member_box(token, home=tmp_path)
    assert out["ok"] is True and out["box"]["box_id"] == "machine-a"
    assert mem.calls == 2


def test_renamed_box_tokens_stay_unknown_without_a_linking_registry_row(tmp_path: Path, wired) -> None:
    wired(members=(RENAMED,))
    _registry_row(tmp_path, "box-65fdb5b0", "Mac-mini", [])
    for token in ("box-df624266", "Gypsy", "box-65fdb5b0", "Mac-mini"):
        assert member_box.member_box_id(token, home=tmp_path) is None
        assert member_box.resolve_member_box(token, home=tmp_path)["reason"] == member_box.BOX_UNKNOWN


def test_mini_legacy_id_requires_signed_member_and_matching_user(tmp_path: Path, wired) -> None:
    mini = {"box": "Mac-mini", "host": "Mac-mini.local", "user": "example-operator"}
    wired(members=(mini,))
    assert member_box.member_box_id("box-65fdb5b0", home=tmp_path) == "Mac-mini"
    assert member_box.member_box_id("mallory@box-65fdb5b0", home=tmp_path) is None


def test_a_signed_box_id_names_its_member(tmp_path: Path, wired) -> None:
    wired(members=({**MEMBER, "box_id": "box-0000beef"},))
    assert member_box.member_box_id("box-0000beef", home=tmp_path) == "machine-b"
    assert member_box.member_box_id("mallory@box-0000beef", home=tmp_path) is None
    assert member_box.member_box_id("box-0000dead", home=tmp_path) is None
    assert member_box.resolve_member_box("box-0000beef", home=tmp_path)["box"]["box_id"] == "machine-b"


def test_registry_alias_does_not_bypass_the_user_check(tmp_path: Path, wired) -> None:
    wired(members=(RENAMED,))
    _registry_row(tmp_path, "box-df624266", "Gypsy", ["machine-a"])
    assert member_box.member_box_id("mallory@gypsy", home=tmp_path) is None


def test_key_change_rewrites_row(tmp_path: Path, wired) -> None:
    wired()
    member_box.resolve_member_box("machine-b", home=tmp_path)
    wired(key="/keys/other")
    box = member_box.resolve_member_box("machine-b", home=tmp_path)["box"]
    assert box["transport"]["relay_key"] == "/keys/other"


@pytest.mark.parametrize(
    "name",
    ["Machine-b", "machine-b.local", "Machine-b-LAN", "machine-b-lan.local", "mac-mini", "machine-b-lan2", "-lan", ".local", "box-931C698E"],
)
def test_membership_fold_equals_box_registry_fold(name) -> None:
    assert member_box._membership()._fold(name) == box_registry.fold_box_id(name)


def test_member_for_issuer_resolves_name_and_signed_id_and_refuses_others(tmp_path, monkeypatch) -> None:
    members = [
        {"box": "machine-a", "box_id": "box-931c698e", "host": "s.local", "user": "u"},
        {"box": "mac-mini", "host": "m.local", "user": "u"},
    ]
    mem = _Mem(members)
    monkeypatch.setattr(member_box, "_membership", lambda: mem)
    for claimed, expected in [
        ("machine-a", "machine-a"),
        ("MACHINE-A.local", "machine-a"),
        ("box-931c698e", "machine-a"),
        ("box-65fdb5b0", None),
        ("box-evil", None),
        ("", None),
    ]:
        assert member_box.member_for_issuer(claimed, tmp_path) == expected
    assert mem.calls == 6
    mem.error = "bad"
    assert member_box.member_for_issuer("machine-a", tmp_path) is None


def test_issuer_pin_name_prefers_a_name_pin_then_a_raw_pin_then_the_raw_id(tmp_path, monkeypatch) -> None:
    from coordinator_core.group_em import box_key

    mem = _Mem([{"box": "machine-a", "box_id": "box-931c698e", "host": "s.local", "user": "u"}])
    monkeypatch.setattr(member_box, "_membership", lambda: mem)
    key = base64.b64encode(b"k" * 32).decode()
    assert member_box.issuer_pin_name("box-931c698e", tmp_path) == "box-931c698e"
    box_key.pin_peer_key("box-931c698e", key, tmp_path)
    assert member_box.issuer_pin_name("box-931c698e", tmp_path) == "box-931c698e"
    box_key.pin_peer_key("machine-a", key, tmp_path)
    assert member_box.issuer_pin_name("box-931c698e", tmp_path) == "machine-a"
    assert member_box.issuer_pin_name("box-evil", tmp_path) == "box-evil"


def test_issuer_pin_name_skips_the_membership_read_for_a_named_issuer_pinned_under_its_name(tmp_path, monkeypatch) -> None:
    from coordinator_core.group_em import box_key

    mem = _Mem([{"box": "machine-a", "box_id": "box-931c698e", "host": "s.local", "user": "u"}])
    monkeypatch.setattr(member_box, "_membership", lambda: mem)
    box_key.pin_peer_key("machine-a", base64.b64encode(b"k" * 32).decode(), tmp_path)
    assert member_box.issuer_pin_name("machine-a", tmp_path) == "machine-a"
    assert mem.calls == 0
    assert member_box.issuer_pin_name("box-931c698e", tmp_path) == "machine-a"
    assert mem.calls == 1
    assert member_box.issuer_pin_name("mac-mini", tmp_path) == "mac-mini"
    assert mem.calls == 2


GIPSY = {"box": "gipsy", "host": "gipsy.local", "user": "example-operator"}
GIPSY_WIN = {"box": "gipsy-windows", "host": "gipsy.local", "user": "example-operator"}
MINI = {"box": "Mac-mini", "host": "Mac-mini.local", "user": "example-operator"}


class _RouteAutolink:
    """autolink stand-in: ``matching`` maps a member host to the aliases it finds; ``log`` records the lookups."""

    ALIAS_RE = __import__("re").compile(r"[A-Za-z0-9_][A-Za-z0-9._@-]{0,63}")

    def __init__(self, far=(), config=(), matching=None, keys=None) -> None:
        self.far, self.config, self.matching = list(far), list(config), matching or {}
        self.keys = keys or {}
        self.log: list = []

    def machine_local_key(self, roster, alias, run=None):
        return None

    def ssh_identity_file(self, roster, alias, run=None):
        return None

    def far_boxes_status(self, roster, guard=False):
        return self.far, None

    def ssh_config_aliases(self, path=None, depth=0):
        return self.config

    def matching_aliases(self, roster, host, aliases, hosts=None, run=None, entries=None):
        self.log.append(("matching", host, list(aliases)))
        for alias in aliases:
            if alias in self.matching.get(host, ()):
                yield alias

    def resolve_key(self, roster, alias, local_fn=None, ssh_fn=None, via=None):
        self.log.append(("key", alias))
        return self.keys.get(alias, "/keys/relay")


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch):
    def wire(members, **kw):
        mem, al = _Mem(list(members)), _RouteAutolink(**kw)
        monkeypatch.setattr(member_box, "_membership", lambda: mem)
        monkeypatch.setattr(member_box, "_autolink", lambda: al)
        monkeypatch.setattr(member_box, "_roster", lambda: object())
        return mem, al

    return wire


def test_member_roster_folds_members_sharing_a_dial_name_into_one_box(tmp_path: Path, routed) -> None:
    routed([GIPSY, GIPSY_WIN, MEMBER])
    roster = member_box.member_roster(home=tmp_path)
    assert [r["box_id"] for r in roster] == ["gipsy-windows", "machine-b"]
    assert set(roster[0]["names"]) == {"gipsy", "gipsy-windows", "gipsy.local"}


def test_member_roster_carries_the_legacy_mini_id_and_is_empty_when_unverifiable(tmp_path: Path, routed) -> None:
    routed([MINI])
    (row,) = member_box.member_roster(home=tmp_path)
    assert "box-65fdb5b0" in row["names"] and "Mac-mini" in row["names"]
    routed([], )
    assert member_box.member_roster(home=tmp_path) == []
    mem, _ = routed([MINI])
    mem.error = "bad signature"
    assert member_box.member_roster(home=tmp_path) == []


def test_routes_are_membership_name_then_alias_and_alias_lookup_is_lazy(tmp_path: Path, routed) -> None:
    _, al = routed([GIPSY, GIPSY_WIN], config=["gipsy"], matching={"gipsy.local": ["gipsy"]})
    routes = member_box.member_routes(["gipsy-windows", "gipsy"], home=tmp_path)
    first = next(routes)
    assert first == {"host": "example-operator@gipsy.local", "key": "/keys/relay", "names": ["gipsy-windows", "gipsy"]}
    assert not [e for e in al.log if e[0] == "matching"]
    second = next(routes)
    assert second["host"] == "example-operator@gipsy" and second["key"] == "/keys/relay"
    assert ("key", "gipsy") in al.log
    assert list(routes) == []


def test_unverifiable_membership_and_unlisted_name_raise_lookup_error(tmp_path: Path, routed) -> None:
    mem, _ = routed([MEMBER])
    with pytest.raises(LookupError, match="not_a_member"):
        next(member_box.member_routes(["nobody"], home=tmp_path))
    mem.error = "bad signature"
    with pytest.raises(LookupError, match="membership_unverified:bad signature"):
        next(member_box.member_routes(["machine-b"], home=tmp_path))
    routed([])
    with pytest.raises(LookupError, match="no_snapshot"):
        next(member_box.member_routes(["machine-b"], home=tmp_path))


def test_ip_literal_host_and_option_like_or_control_key_give_no_route(tmp_path: Path, routed) -> None:
    routed([{"box": "lit", "host": "192.168.0.144", "user": "example-operator"}])
    with pytest.raises(LookupError, match="no_usable_route"):
        next(member_box.member_routes(["lit"], home=tmp_path))
    routed([MEMBER], keys={"example-operator@machine-b.local": "-oProxyCommand=x"})
    with pytest.raises(LookupError, match="no_usable_route"):
        next(member_box.member_routes(["machine-b"], home=tmp_path))
    routed([MEMBER], keys={"example-operator@machine-b.local": "/k/unimatrix_control_machine_b"})
    with pytest.raises(LookupError, match="no_usable_route"):
        next(member_box.member_routes(["machine-b"], home=tmp_path))


def test_control_aliases_and_foreign_user_aliases_never_become_routes(tmp_path: Path, routed) -> None:
    aliases = ["unimatrix-control-machine-b", "example-operator@unimatrix-control-machine-b", "mallory@machine-b", "example-operator@dp"]
    _, al = routed([MEMBER], config=aliases, matching={"machine-b.local": aliases})
    hosts = [r["host"] for r in member_box.member_routes(["machine-b"], home=tmp_path)]
    assert hosts == ["example-operator@machine-b.local", "example-operator@dp"]
    (_, _, offered), = [e for e in al.log if e[0] == "matching"]
    assert all("unimatrix-control-" not in a and not a.startswith("mallory@") for a in offered)


def test_routes_do_not_write_the_registry(tmp_path: Path, routed) -> None:
    routed([MEMBER], config=["dp"], matching={"machine-b.local": ["dp"]})
    directory = box_registry._group_em_dir(tmp_path)
    before = box_registry.read_boxes(directory)
    list(member_box.member_routes(["machine-b"], home=tmp_path))
    member_box.member_roster(home=tmp_path)
    assert box_registry.read_boxes(directory) == before == []


def test_a_legacy_member_id_resolves_to_its_member_route(tmp_path: Path, routed) -> None:
    routed([MINI])
    (route,) = list(member_box.member_routes(["box-65fdb5b0"], home=tmp_path))
    assert route["host"] == "example-operator@Mac-mini.local"


@pytest.mark.parametrize("include, asked", [('"my keys/*"', False), ("my*/boxes", False), ('"my keys/*', True)])
def test_config_identity_follows_quoted_and_wildcard_includes_or_asks_ssh(include, asked, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(member_box, "_system_ssh_config", lambda: tmp_path / "no-system-config")
    ssh = tmp_path / ".ssh"
    (ssh / "my keys").mkdir(parents=True)
    key = ssh / "box_key"
    key.write_text("k", encoding="utf-8")
    (ssh / "config").write_text(f"Include {include}\n", encoding="utf-8")
    (ssh / "my keys" / "boxes").write_text(f'Host nobox\n  IdentityFile "{key}"\n', encoding="utf-8")
    got = member_box._config_identity_file(member_box._autolink(), "pm@nobox", ask=lambda: "from-ssh")
    assert got == ("from-ssh" if asked else str(key))


class _KeyedMem(_Mem):
    def member_key_bodies(self, m):
        return m["keys"]


@pytest.mark.parametrize(
    ("held", "own"),
    [
        ({"g1"}, "gipsy"),
        ({"g1", "both1", "both2"}, "gipsy"),  # a key no other member lists decides
        ({"both1", "both2"}, "gipsy-windows"),  # no such key: the member whose every key is here
        ({"both1"}, None),
        ({"g1", "s1"}, None),  # keys of two members: no answer
        ({"unknown"}, None),
        (set(), None),
    ],
)
def test_own_member_name_is_proven_by_the_relay_keys_held_here(monkeypatch, tmp_path, held, own) -> None:
    mem = _KeyedMem([
        {"box": "gipsy", "keys": ["g1", "both1", "both2"]},
        {"box": "gipsy-windows", "keys": ["both1", "both2"]},
        {"box": "machine-a", "keys": ["s1"]},
    ])
    monkeypatch.setattr(member_box, "_membership", lambda: mem)
    monkeypatch.setattr(member_box, "_own_relay_bodies", lambda: held)
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-00000001")
    assert member_box.own_member_name(tmp_path) == own
    assert member_box.wire_name(tmp_path) == (own or "box-00000001")


def test_own_member_name_is_none_when_the_membership_does_not_verify(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(member_box, "_membership", lambda: _KeyedMem(error="bad signature"))
    monkeypatch.setattr(member_box, "_own_relay_bodies", lambda: {"g1"})
    assert member_box.own_member_name(tmp_path) is None
    assert member_box.peer_member("gipsy", tmp_path)[0] is None


def test_a_public_key_without_its_private_half_is_not_this_box(monkeypatch, tmp_path) -> None:
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "mine.pub").write_text("ssh-ed25519 AAAAmine unimatrix\n", encoding="utf-8")
    (ssh / "mine").write_text("private", encoding="utf-8")
    (ssh / "peer.pub").write_text("ssh-ed25519 AAAApeer unimatrix\n", encoding="utf-8")
    monkeypatch.setattr(member_box.Path, "home", classmethod(lambda cls: tmp_path))
    assert member_box._own_relay_bodies() == {"AAAAmine"}
