"""Install-integration check: every ``docs/install/bin-inventory.json`` entry
that is still live in ``coordinator/bin/`` (no relocation-ledger disposition)
actually LANDS in ``bin_dst`` after a real ``_install_bin_resolvers`` pass.

Spec backlink: dispatch 2026-08-07 "check-auto-memory-drained installer
gap" — `bin_inventory_gate.check_bin_inventory_gate` only diffs the
inventory against SOURCE-TREE presence (`coordinator/bin/`, via
`oracle_surface.live_oracle_names`), never against what the installer
actually WRITES to `<settings-home>/bin`. That left a real class of defect
invisible: an inventory entry present on disk in `coordinator/bin/` but
silently skipped by `_install_bin_resolvers`'s selection/exclusion logic
(exec-bit filtering, a stale exclusion rule, a manifest/scan divergence)
would pass `bin_inventory_gate` cleanly while still 127-ing at its
documented settings-home invocation. This test closes that gap by running
the SAME real, on-disk install pass `test_bin_family_freshness.py` already
exercises (`_install_bin_resolvers` against this repo's own
`coordinator/bin/`, not a synthetic fixture) and asserting every live
inventory name is present in the resulting `bin_dst` — no code-path
inference, an actual install output.

Scope: `bin_inventory_gate` diffs against a WIDER three-directory oracle
surface (`coordinator/bin/`, `<repo-root>/bin/`, `coordinator/lib/`) than
`_install_bin_resolvers` ever forwards — a `<repo-root>/bin/` bootstrap
script like `install-substrate` or `bootstrap-repo` is invoked directly,
never installed as a settings-home forwarder, so it is out of scope for
"would the installer install this". This test therefore intersects the
inventory with `_derive_agent_helper_target_map(coordinator/bin)`'s own
key set — precisely the candidate set `_install_bin_resolvers`'s Step 3b
loop iterates — rather than the full inventory, so it asserts install-time
parity only for entries the installer is actually responsible for landing.

Negative-spec: an inventory entry that has moved/retired (a matching
relocation-ledger disposition, `bin_inventory_gate`'s own
`_stem_of_old_path`/`disposed_stems` logic) is correctly expected to be
ABSENT from a live install and is excluded here the same way
`check_bin_inventory_gate` excludes it — this test is install-time parity
for LIVE, forwarder-eligible entries only, not a second copy of the
disappearance gate and not an assertion over the wider three-directory
oracle surface.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from coordinator_core.install import door_install, substrate
from coordinator_core.install.substrate import (
    _derive_agent_helper_target_map,
    _install_bin_resolvers,
    _load_bin_templates_manifest,
    _resolve_bin_templates_manifest_root,
)
from coordinator_core.plugin_health import bin_inventory_gate as big
from coordinator_core.plugin_health import relocation_ledger as rl
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _run_real_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    ml_bin = tmp_path / "ml_bin"
    ch_bin = tmp_path / "ch_bin"
    bin_dst = tmp_path / "bin_dst"
    bin_dst.mkdir()

    bin_manifest = _load_bin_templates_manifest(_resolve_bin_templates_manifest_root())
    for entry in bin_manifest.install_bin_resolvers_entries():
        _write(ml_bin / entry.name, f"ml-source-content::{entry.name}\n")
    from coordinator_core.install.substrate import _CH_FAMILY_FILES

    for f, _exec_bit in _CH_FAMILY_FILES:
        _write(ch_bin / f, f"ch-source-content::{f}\n")

    # COORDINATOR_ENGINE_ROOT points at THIS real checkout -- `_derive_agent_helper_target_map`
    # (called inside `_install_bin_resolvers`) scans the real `coordinator/bin/`,
    # exactly the tree `bin-inventory.json` was seeded from, matching
    # `test_bin_family_freshness.py`'s own precedent for this same reason.
    # C14 retired AGENT_KLABAUTER_ROOT from Rung 1; deleted rather than left alone so
    # an inherited ancestor-process value cannot reintroduce the
    # retired-name advisory.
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
    return bin_dst


def test_every_live_bin_inventory_entry_lands_in_a_real_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    forwarder_candidates = set(_derive_agent_helper_target_map(_REPO_ROOT / "coordinator" / "bin"))
    assert forwarder_candidates, (
        "the forwarder-candidate scan must be non-empty for this test to assert anything"
    )

    bin_dst = _run_real_install(monkeypatch, tmp_path)

    # Windows cannot run an extensionless forwarder by bare name, so a
    # publish-renamed name has no launcher there under its source spelling.
    door_root = substrate._door_engine_root()
    unlaunchable = {
        name for name in forwarder_candidates
        if sys.platform == "win32" and door_root and door_install.renamed_script(door_root, name)
    }

    inventory = big.load_bin_inventory()
    assert inventory.ok, f"bin-inventory.json failed to load: {inventory.error}"

    ledger_entries = rl.load_relocation_ledger()
    disposed_stems = {
        big._stem_of_old_path(entry.old_path)
        for entry in ledger_entries
        if entry.old_repo == big._SELF_OLD_REPO_ID
    }

    installed_names = {p.name for p in bin_dst.iterdir()}

    missing = [
        name for name in inventory.names
        if name in forwarder_candidates
        and name.lower() not in disposed_stems
        and name not in installed_names
        and name not in unlaunchable
    ]
    assert not missing, (
        f"{len(missing)} bin-inventory.json entr(y/ies) are forwarder-eligible "
        f"(present in coordinator/bin/'s _derive_agent_helper_target_map scan, no "
        f"relocation-ledger disposition) but did NOT land in a real "
        f"_install_bin_resolvers pass: {sorted(missing)}"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="renamed names get no launcher on Windows")
def test_renamed_launchers_run_the_published_script_with_an_empty_name_map(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    table = door_install.publish_rename_table()
    renamed = {
        name: table[target]
        for name, target in _derive_agent_helper_target_map(_REPO_ROOT / "coordinator" / "bin").items()
        if target in table
    }
    assert {"check-agent-klabauter-doctor-sentinel", "probe-cwd-example-retrieval-repo-relevance"} <= set(renamed)
    engine = tmp_path / "engine"
    (engine / "coordinator" / "bin").mkdir(parents=True)
    (engine / "coordinator_core").mkdir()
    (engine / "coordinator_core" / "_engine_stamp").write_text("stamp\n", encoding="utf-8")
    _write(engine / "coordinator" / "bin" / "published-name-map.json", "{}\n")
    # The resolver accepts a root only when this sentinel CLI is present.
    _write(engine / "coordinator" / "bin" / "archive-stamp-cli.py", "")
    for published in renamed.values():
        _write(engine / "coordinator" / "bin" / published, f"print('ran {published}')\n")
    monkeypatch.setattr(substrate, "_door_engine_root", lambda: engine)

    bin_dst = _run_real_install(monkeypatch, tmp_path)

    assert not (bin_dst / "publish").exists()
    env = {**os.environ, "COORDINATOR_ENGINE_ROOT": str(engine)}
    for name, published in renamed.items():
        done = subprocess.run(
            [str(bin_dst / name)],
            capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert done.returncode == 0, done.stderr
        assert f"ran {published}" in done.stdout
