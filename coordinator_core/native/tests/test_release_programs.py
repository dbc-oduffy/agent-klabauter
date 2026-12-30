"""Every native engine this release carries matches its routes.txt, and all systems route the same."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from coordinator_core.install.native_engine import _TARGETS, read_release

_NATIVE = Path(__file__).resolve().parents[1]
_RELEASES = {f.parent.name: read_release(f.parent) for f in _NATIVE.glob("*/routes.txt")}


def test_all_systems_are_carried():
    assert set(_RELEASES) == set(_TARGETS.values())


def test_each_program_matches_its_hash():
    for release in _RELEASES.values():
        assert hashlib.sha256(release.program.read_bytes()).hexdigest() == release.sha256, release.program
        if release.starter:
            assert hashlib.sha256(release.starter.read_bytes()).hexdigest() == release.starter_sha256


def test_all_systems_come_from_one_committed_source_and_route_the_same_ops():
    assert len({(r.source, r.routes, r.commands, r.serves) for r in _RELEASES.values()}) == 1
    assert all(re.fullmatch(r"[0-9a-f]{40}", r.source) for r in _RELEASES.values())


def test_no_program_names_the_machine_that_built_it():
    # Four texts are the engine's own: cloud_setup.py and the program itself in the help for a cloud box, /home/user, where
    # such a box has its checkouts, and an index of example-retrieval-repo, `<name>/root/graph.db`.
    # trap: a program holds its texts without a gap, so "/home/" may be followed by the next one. A path goes on with a slash.
    named = re.compile(rb"/root/(?!cloud_setup\.py|agent-klabauter\b|graph\.db)|/(?:home|Users)/(?!user/)[\w.-]+/|[A-Z]:\\Users\\")
    assert named.search(b"x/home/anna/dev") and named.search(b"/Users/anna/dev") and named.search(b"/root/dev/x")
    assert not named.search(b"/home/user/x") and not named.search(b"/root/agent-klabauter cloud-setup")
    for release in _RELEASES.values():
        assert not (found := named.search(release.program.read_bytes())), (release.program, found)


def test_the_door_names_the_same_folders():
    header = (_NATIVE.parent / "warm" / "door" / "door_core.h").read_text(encoding="utf-8")
    assert set(re.findall(r'#define DOOR_NATIVE_TARGET "([^"]+)"', header)) == set(_TARGETS.values())


def test_the_publish_withholds_every_program_and_sends_its_hash():
    """The publish in Python rewrites private names in text only; a program would carry them out."""
    publish = pytest.importorskip("coordinator_core.percolate.round", reason="a published copy has no publish")
    withheld = publish._percolate_ignore_matcher(_NATIVE.parent)
    programs = {f.relative_to(_NATIVE.parent).as_posix() for r in _RELEASES.values() for f in (r.program, r.starter) if f}
    assert [name for name in sorted(programs) if not withheld.matches(name)] == []
    assert not [name for name in _RELEASES if withheld.matches(f"native/{name}/routes.txt")]
