"""artifact_outputs parse and destination resolution."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import artifact_outputs as ao

AUTH = {"sizing": "state/sizings/x.yaml", "row": "R1", "quote": "to my Desktop", "destination": "desktop:r/report.html"}


def _entry(**over):
    e = {"produce": "run_dir:out/report.html", "deliver_to": "desktop:r/report.html", "authority": dict(AUTH)}
    e.update(over)
    return e


def test_parse_none_is_empty() -> None:
    assert ao.parse("C0", None) == ()


def test_parse_valid_entry() -> None:
    (out,) = ao.parse("C1", [_entry()])
    assert (out.produce.root, out.produce.rel) == ("run_dir", "out/report.html")
    assert (out.root, out.rel) == ("desktop", "r/report.html")
    assert out.authority.row == "R1" and out.authority.destination == "desktop:r/report.html"


@pytest.mark.parametrize(
    "entry",
    [
        "not-a-mapping",
        _entry(produce="scratch_root:x.html"),
        _entry(produce="out.html"),
        _entry(deliver_to="r/report.html"),
        _entry(deliver_to="other:r.html"),
        _entry(deliver_to="desktop:../x.html"),
        _entry(deliver_to="desktop:/abs.html"),
        _entry(deliver_to="desktop:dir/"),
        _entry(extra=1),
        _entry(authority=None),
        _entry(authority={}),
        _entry(authority={**AUTH, "quote": ""}),
        _entry(authority={k: v for k, v in AUTH.items() if k != "row"}),
        _entry(authority={**AUTH, "destination": "desktop:../x"}),
        _entry(authority={**AUTH, "bonus": "x"}),
    ],
)
def test_parse_refuses_naming_row(entry: object) -> None:
    with pytest.raises(ao.ArtifactOutputError) as ei:
        ao.parse("C9", [entry])
    assert "C9" in str(ei.value)


def test_missing_authority_is_named() -> None:
    e = _entry()
    del e["authority"]
    with pytest.raises(ao.ArtifactOutputError, match="authority-missing"):
        ao.parse("C9", [e])


def test_parse_refuses_a_non_list() -> None:
    with pytest.raises(ao.ArtifactOutputError):
        ao.parse("C0", _entry())


def test_resolve_destination_under_fake_desktop(tmp_path: Path) -> None:
    (out,) = ao.parse("C1", [_entry()])
    got = ao.resolve_destination(out, get=lambda k: str(tmp_path) if k == "paths.desktop_root" else None)
    assert got == tmp_path.resolve() / "r" / "report.html"
    assert ao.resolve_authorised_destination(out, get=lambda k: str(tmp_path)) == got


def test_resolve_unset_key_is_typed_refusal() -> None:
    (out,) = ao.parse("C1", [_entry()])
    with pytest.raises(ao.ArtifactOutputError, match="settings-key-missing: paths.desktop_root"):
        ao.resolve_destination(out, get=lambda k: None)


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privilege on Windows")
def test_resolve_refuses_a_symlink_escaping_the_root(tmp_path: Path) -> None:
    desk = tmp_path / "desk"
    desk.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (desk / "r").symlink_to(outside, target_is_directory=True)
    (out,) = ao.parse("C1", [_entry()])
    with pytest.raises(ao.ArtifactOutputError, match="outside"):
        ao.resolve_destination(out, get=lambda k: str(desk))


def test_authorised_and_delivery_destinations_differ_for_a_sibling(tmp_path: Path) -> None:
    (out,) = ao.parse("C1", [_entry(deliver_to="desktop:r/other.html")])
    get = lambda k: str(tmp_path)  # noqa: E731
    assert ao.resolve_destination(out, get=get) != ao.resolve_authorised_destination(out, get=get)


def test_build_destination_requires_its_configured_root(tmp_path: Path) -> None:
    destination = "build:reports/launcher.py"
    (out,) = ao.parse("C2", [_entry(deliver_to=destination, authority={**AUTH, "destination": destination})])
    assert ao.resolve_destination(out, get=lambda key: str(tmp_path) if key == "paths.build_root" else None) == (
        tmp_path.resolve() / "reports/launcher.py"
    )
    with pytest.raises(ao.ArtifactOutputError, match="settings-key-missing: paths.build_root"):
        ao.resolve_destination(out, get=lambda key: str(tmp_path) if key == "paths.scratch_root" else None)


@pytest.mark.parametrize("relative", ["../launcher.py", "D:" + "/launcher.py", "/launcher.py"])
def test_build_destination_refuses_escaping_paths(relative: str) -> None:
    with pytest.raises(ao.ArtifactOutputError, match="deliver_to"):
        ao.parse("C2", [_entry(deliver_to=f"build:{relative}")])


@pytest.mark.parametrize(
    ("destination", "digests"),
    [
        ("desktop:launcher.py", {"preimage_sha256": "a" * 64, "reviewed_sha256": "b" * 64}),
        ("build:launcher.py", {"preimage_sha256": "a" * 64}),
        ("build:launcher.py", {"preimage_sha256": "bad", "reviewed_sha256": "b" * 64}),
        ("build:launcher.py", {"preimage_sha256": "a" * 64, "reviewed_sha256": "bad"}),
    ],
)
def test_replacement_requires_a_build_destination_and_two_digests(destination, digests) -> None:
    with pytest.raises(ao.ArtifactOutputError, match="sha256"):
        ao.parse("C2", [_entry(deliver_to=destination, authority={**AUTH, "destination": destination}, **digests)])
