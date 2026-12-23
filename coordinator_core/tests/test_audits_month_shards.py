"""state/audits writers put new files in a month folder; readers find flat, sharded and moved files."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core import claude_md_budget
from coordinator_core.contract import emit_record_registry
from coordinator_core.environment_story import guard_enforcement_join
from coordinator_core.hooks import claude_md_ledger
from coordinator_core.ops import (
    baton_drift_sweep,
    extract_cited_sidecars,
    fleet_machinery_sweep,
    reap_orphaned_agent_dirs,
)
from coordinator_core.ops.session import guard_concrete_path_citations as path_guard
from coordinator_core.orientation import regenerate_cache
from coordinator_core.session import output_tree_layout

_REPO = Path(__file__).resolve().parents[2]
_MONTH = datetime.now(timezone.utc).strftime("%Y-%m")


def _script(rel: str):
    spec = importlib.util.spec_from_file_location(Path(rel).stem.replace("-", "_"), _REPO / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _put(root: Path, rel: str, text: str = "x\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _place(root: Path, layout: str, name: str, text: str = "x\n") -> Path:
    """Put `state/audits/<name>` flat, in a month folder, or moved with a REDIRECTS.md row."""
    if layout == "flat":
        return _put(root, f"state/audits/{name}", text)
    if layout == "moved":
        _put(root, "state/audits/REDIRECTS.md", f"| state/audits/{name} | state/audits/2025-01/{name} |\n")
        return _put(root, f"state/audits/2025-01/{name}", text)
    month = name[:7] if name[:4].isdigit() else "2026-03"
    return _put(root, f"state/audits/{month}/{name}", text)


LAYOUTS = ("flat", "sharded", "moved")


def test_inbox_blitz_report_goes_to_the_month_folder(tmp_path, monkeypatch):
    mod = _script("coordinator/bin/workday-start-inbox-blitz-assemble.py")
    monkeypatch.chdir(tmp_path)
    first = "state/audits/2026-04/2026-04-05-inbox-blitz-all.md"
    assert mod._unused_report_path("2026-04-05", "all") == first
    _put(tmp_path, "state/audits/2026-04-05-inbox-blitz-all.md")
    assert mod._unused_report_path("2026-04-05", "all") == first.replace(".md", "-run2.md")


def test_extract_cited_sidecars_writes_shard_or_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(extract_cited_sidecars, "_resolve_root", lambda _r: str(tmp_path))
    monkeypatch.setattr(extract_cited_sidecars, "run_extraction", lambda _r: ("u\n", "s\n"))
    flat = _put(tmp_path, extract_cited_sidecars._SHA_AUDIT_PATH)

    assert extract_cited_sidecars.main([]) == 0

    name = Path(extract_cited_sidecars._UUID_AUDIT_PATH).name
    assert (tmp_path / "state/audits/2026-09" / name).read_text(encoding="utf-8") == "u\n"
    assert flat.read_text(encoding="utf-8") == "s\n"


def test_fleet_sweep_audit_is_sharded(tmp_path):
    monkeypatch_entry = fleet_machinery_sweep._render_audit_entry
    fleet_machinery_sweep._render_audit_entry = lambda _r: "entry\n"
    try:
        path = fleet_machinery_sweep.append_audit(str(tmp_path), {})
    finally:
        fleet_machinery_sweep._render_audit_entry = monkeypatch_entry
    assert Path(path).parent == tmp_path / "state/audits/2026-09"


def test_reap_default_audit_is_sharded(tmp_path, monkeypatch):
    monkeypatch.setattr(reap_orphaned_agent_dirs, "_classify_all", lambda _r: [])
    reap_orphaned_agent_dirs.main(["--repo-root", str(tmp_path)])
    assert len(list((tmp_path / "state/audits/2026-08").glob("*.dry-run-*.md"))) == 1


def test_emit_guard_join_and_reader_use_the_located_folder():
    emit = _script("coordinator/bin/emit-guard-enforcement-join.py")
    rel = "state/audits/2026-09-07-guard-enforcement-join"
    expected = _REPO / output_tree_layout.locate(str(_REPO), rel)
    assert Path(emit.SHARD_DIR) == expected
    assert Path(guard_enforcement_join.DEFAULT_JOIN_PATH) == expected / "guard-enforcement-join.yaml"


def test_windows_probe_and_acceptance_names_are_sharded():
    for name in ("20260405T000000Z-windows-install-probe.json", "20260405T000000Z-windows-install-acceptance.json"):
        assert output_tree_layout.shard_path("state/audits", name) == f"state/audits/2026-04/{name}"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_windows_phase1_record_is_located(tmp_path, monkeypatch, layout):
    mod = _script("scripts/windows_install_acceptance.py")
    monkeypatch.setattr(mod, "_REPO_ROOT", tmp_path)
    assert mod._phase1_state() == tmp_path / "state/audits" / _MONTH / Path(mod._PHASE1_REL).name
    placed = _place(tmp_path, layout, Path(mod._PHASE1_REL).name, json.dumps({}))
    assert mod._phase1_state() == placed


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module", [claude_md_budget, claude_md_ledger], ids=["budget", "ledger"])
def test_classification_ledger_is_found(tmp_path, layout, module):
    surface = "some/CLAUDE.md"
    placed = _place(tmp_path, layout, f"{module.surface_slug(surface)}-classification.md")
    assert module.resolve_ledger_path(tmp_path, surface) == placed


@pytest.mark.parametrize("layout", LAYOUTS)
def test_baton_drift_sweep_lists_reconciled_audits(tmp_path, layout):
    _place(
        tmp_path, layout, "2026-04-05-baton-reconciled-closed.md",
        "---\nkind: audit-record\n---\nhnd-x-123456\n",
    )
    found = baton_drift_sweep._reconciled_no_successor_basenames
    calls = []
    original = baton_drift_sweep.split_frontmatter
    baton_drift_sweep.split_frontmatter = lambda text: calls.append(text) or original(text)
    try:
        found(tmp_path)
    finally:
        baton_drift_sweep.split_frontmatter = original
    assert len(calls) == 1


@pytest.mark.parametrize("layout", LAYOUTS)
def test_audit_record_globs_match_every_layout(tmp_path, layout):
    placed = _place(tmp_path, layout, "2026-04-05-a.md")
    globs = emit_record_registry._AUTHORED_TYPES["audit"]["path_globs"]
    assert placed in {p for g in globs for p in tmp_path.glob(g)}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_orientation_points_at_audits(tmp_path, layout):
    _place(tmp_path, layout, "2026-04-05-a.md")
    assert regenerate_cache.emit_audits_index(tmp_path / "state")


def test_capture_data_exemption_follows_the_month_folder():
    exempt = path_guard._is_evidence_artifact
    assert exempt("state/audits/data/x.jsonl")
    assert exempt("state/audits/2026-04/data/x.jsonl")
    assert not exempt("state/audits/2026-04/data/x.py")


@pytest.mark.parametrize("layout", LAYOUTS)
def test_fixed_folder_readers_follow_a_move(tmp_path, layout):
    _place(tmp_path, layout, "doe-script-arrivals/a.yaml")
    rel = output_tree_layout.locate(str(tmp_path), "state/audits/doe-script-arrivals")
    assert list((tmp_path / rel).glob("*.yaml"))
