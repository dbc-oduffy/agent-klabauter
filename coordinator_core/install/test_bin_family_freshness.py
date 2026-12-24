from __future__ import annotations

import filecmp
from pathlib import Path

from coordinator_core.install import substrate
from coordinator_core.install.substrate import (
    _CH_FAMILY_FILES,
    _RM_FAMILY_FILES,
    _install_bin_resolvers,
    _load_bin_templates_manifest,
    _resolve_bin_templates_manifest_root,
    _static_bin_family_names,
)
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_every_static_family_member_is_byte_identical_to_its_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ml_bin = tmp_path / "ml_bin"
    ch_bin = tmp_path / "ch_bin"
    bin_dst = tmp_path / "bin_dst"
    bin_dst.mkdir()

    bin_manifest = _load_bin_templates_manifest(_resolve_bin_templates_manifest_root())
    src_by_name: "dict[str, Path]" = {}
    for entry in bin_manifest.install_bin_resolvers_entries():
        f = entry.name
        src = ml_bin / f
        _write(src, f"ml-source-content::{f}\n")
        src_by_name[f] = src
    # The one ml_bin member the installer takes from the engine tree instead.
    src_by_name["_machine_local.py"] = substrate.ENGINE_MACHINE_LOCAL_PY
    for f, _exec_bit in _CH_FAMILY_FILES:
        src = ch_bin / f
        _write(src, f"ch-source-content::{f}\n")
        src_by_name[f] = src
    # _resolve_agent_klabauter.py's source is fixed by _install_bin_resolvers to the
    # REAL repo tree (coordinator/lib/resolve-agent-klabauter/), not a synthetic
    # fixture — resolved via AGENT_KLABAUTER_ROOT below, exactly like a real install.
    for f in _RM_FAMILY_FILES:
        src_by_name[f] = _REPO_ROOT / "coordinator" / "lib" / "resolve-agent-klabauter" / f

    # coordinator_agent_klabauter_root() Rung 1 short-circuits on COORDINATOR_ENGINE_ROOT
    # being set — this repo checkout IS the agent-klabauter root, so this is a
    # same-repo self-reference, not a cross-repo dependency. C14 retired the
    # AGENT_KLABAUTER_ROOT name from Rung 1; it is deleted rather than left alone so an
    # inherited ancestor-process value cannot reintroduce the retired-name
    # advisory.
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(_REPO_ROOT))
    # The env var only answers for a stamped published engine; a agent-klabauter checkout
    # carries no stamp, so resolve the root directly for this same-repo test.
    monkeypatch.setattr(substrate, "_engine_root_or_raise", lambda: (str(_REPO_ROOT), "test"))

    _install_bin_resolvers(
        ml_bin, ch_bin, bin_dst,
        check_only=False,
        python3_cmd_resolved_bin="/usr/bin/python3",
    )

    family_names = _static_bin_family_names()
    assert family_names, "the static family set must be non-empty for this test to assert anything"

    for name in sorted(family_names):
        dst = bin_dst / name
        src = src_by_name[name]
        assert dst.is_file(), f"{name}: expected in bin_dst post-install, missing"
        assert filecmp.cmp(src, dst, shallow=False), (
            f"{name}: bin_dst copy is not byte-identical to its OWN source {src} "
            "(never compare a .cmd/.ps1 twin against its extensionless sibling)"
        )
