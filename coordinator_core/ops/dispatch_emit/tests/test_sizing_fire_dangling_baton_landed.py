"""A from-sizing mint whose baton edge resolves to no file proceeds when a bound run carries landed rows."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

_CLI_PATH = Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "coordinator-doc-new.py"
_SIZING_REL = "state/sizings/2026-10-01-fixture.yaml"
_DANGLING = "state/handoffs/2026-10-01-fixture.md"
_RUN = "ask-20261001T000000-abc123"
_PLAN = "docs/plans/p.md"
_SHA = "a" * 40


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("cdn_dangling_baton_test", str(_CLI_PATH))
    spec = importlib.util.spec_from_loader("cdn_dangling_baton_test", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


_cli = _load_cli()


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git_setup.run(["git", "init", "-q", str(tmp_path)], capture_output=True, **no_console_creationflags())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    _write(
        tmp_path, _SIZING_REL,
        "\n".join([
            "schema: sizing-object", 'name: "fixture"', 'intent: "Ship the fixture"',
            "estimate:", "  tshirt: M", "  provisional: true", "route: plan", "detents: []",
            "fork: null", "xl_exit: null", "status: sized", "premise:",
            "  provenance: not-applicable", "  evidence: fixture",
            'deliverable_id: "dlv-fixture-abc123"', f'baton: "{_DANGLING}"',
        ]) + "\n",
    )
    return tmp_path


def _halted_run(root: Path, *, rows: str) -> None:
    _write(root, f"state/warp/{_RUN}/halted.json", json.dumps({"status": "halted", "sizing_rel": _SIZING_REL}))
    _write(root, f"state/warp/{_RUN}/resume.json", json.dumps({"resume_plan_rel": _PLAN}))
    _write(
        root, _PLAN,
        f"---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n{rows}\n```\n",
    )


def test_dangling_edge_with_landed_rows_mints_and_replaces_the_edge(repo):
    _halted_run(repo, rows=f"- {{id: N1, disposition: coded, disposition_ref: {_SHA}}}")

    result = _cli.mint_baton_from_sizing(_SIZING_REL, str(repo))

    assert result["created"] is True
    assert (repo / result["path"]).is_file()
    assert yaml.safe_load((repo / _SIZING_REL).read_text(encoding="utf-8"))["baton"] == result["path"]


def test_dangling_edge_with_no_landed_rows_still_refuses(repo):
    _halted_run(repo, rows="- {id: N1, disposition: open}")
    before = (repo / _SIZING_REL).read_bytes()

    with pytest.raises(_cli.SizingMintRefused) as exc:
        _cli.mint_baton_from_sizing(_SIZING_REL, str(repo))

    assert exc.value.fields == ["baton"]
    assert "resolves to no file" in str(exc.value)
    assert (repo / _SIZING_REL).read_bytes() == before


def test_dangling_edge_with_no_bound_run_still_refuses(repo):
    with pytest.raises(_cli.SizingMintRefused) as exc:
        _cli.mint_baton_from_sizing(_SIZING_REL, str(repo))

    assert exc.value.fields == ["baton"]
