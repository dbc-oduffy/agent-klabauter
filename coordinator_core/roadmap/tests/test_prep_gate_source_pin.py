"""coordinator_core/roadmap/tests/test_prep_gate_source_pin.py — the SOURCE_PIN class.

A declared `local_source_identity` is re-hashed at gate time; an absent key
leaves the gate unchanged. Drives `gate_plan` over plans built in `tmp_path`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate import (
    _CLEAN_FM,
    _CLEAN_SPINE,
    _write_plan,
)


def _identity(tmp_path: Path) -> tuple[Path, dict]:
    root = tmp_path / "engine"
    root.mkdir()
    files = []
    for name in ("a.h", "sub/b.cpp", "c.txt"):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"content of {name}".encode())
        files.append({"path": name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    return root, {"root": str(root), "files": files}


def _gate(tmp_path: Path, identity: dict | None) -> dict:
    (tmp_path / "coordinator_core").mkdir(parents=True, exist_ok=True)
    fm = _CLEAN_FM
    if identity is not None:
        fm += "local_source_identity: " + json.dumps(identity) + "\n"
    plan = _write_plan(tmp_path, frontmatter=fm, spine=_CLEAN_SPINE)
    return pg.gate_plan(tmp_path, plan)


def test_source_pin_follows_capabilities_in_class_order() -> None:
    order = pg.CLASS_ORDER
    assert order.index("SOURCE_PIN") == order.index("CAPABILITIES") + 1


def test_absent_key_leaves_behaviour_unchanged(tmp_path: Path) -> None:
    report = _gate(tmp_path, None)
    cls = report["classes"]["SOURCE_PIN"]
    assert cls["status"] == "PASS"
    assert "no local_source_identity declared" in cls["detail"]
    assert report["verdict"] == pg.PREPPED


def test_matching_fingerprints_without_git_revision_pass(tmp_path: Path) -> None:
    root, identity = _identity(tmp_path)
    report = _gate(tmp_path, identity)
    cls = report["classes"]["SOURCE_PIN"]
    assert cls["status"] == "PASS"
    assert f"3 files under {root}" in cls["detail"]
    assert report["verdict"] == pg.PREPPED


def test_changed_byte_is_a_mismatch_naming_the_file(tmp_path: Path) -> None:
    root, identity = _identity(tmp_path)
    (root / "sub" / "b.cpp").write_bytes(b"content of sub/b.cppX")
    report = _gate(tmp_path, identity)
    cls = report["classes"]["SOURCE_PIN"]
    assert cls["status"] == "DEFECT"
    assert cls["kind"] == "source-identity-mismatch"
    assert "sub/b.cpp" in cls["detail"]
    assert "a.h" not in cls["detail"]
    assert report["verdict"] == pg.NOT_PREPPED
    assert "SOURCE_PIN" in report["message"]
    assert "sub/b.cpp" in report["message"]


def test_fix_catalogue_names_the_source_pin_repair() -> None:
    lines = pg._authoring_fix_lines({"SOURCE_PIN"})
    assert any("re-record `local_source_identity`" in line for line in lines)


def test_missing_file_names_it(tmp_path: Path) -> None:
    root, identity = _identity(tmp_path)
    (root / "c.txt").unlink()
    report = _gate(tmp_path, identity)
    cls = report["classes"]["SOURCE_PIN"]
    assert cls["status"] == "DEFECT"
    assert cls["kind"] == "source-identity-missing-file"
    assert "c.txt" in cls["detail"]


def test_malformed_identity_is_a_defect_not_an_engine_error(tmp_path: Path) -> None:
    report = _gate(tmp_path, {"root": "relative/path", "files": []})
    cls = report["classes"]["SOURCE_PIN"]
    assert cls["status"] == "DEFECT"
    assert cls["kind"] == "source-identity-malformed"
