from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.session import core as session_core
from coordinator_core.testing import git_setup
from coordinator_core.subagent_sandbox import sidecar_freshness as sf
from coordinator_core.subagent_sandbox.provision_report import main as provision_main
from coordinator_core.win_portability import no_console_passthrough_kwargs

REPORT_TYPE = "coordinator:code-reviewer"


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    kw = no_console_passthrough_kwargs()
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **kw)
    git_setup.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, **kw)
    git_setup.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True, **kw)
    return tmp_path


@pytest.fixture
def policy_path(tmp_path: Path) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(
        yaml.safe_dump({"confined": [], "exempt": [], "sanctioned_dirs": [], "report_sidecar": [REPORT_TYPE]}),
        encoding="utf-8",
    )
    return path


def _provision(git_repo: Path, policy_path: Path, monkeypatch, capsys, session_id: str, provision_key: str,
               agent_id: str = "abc123def4567890") -> Path:
    session_core.init(session_id, cwd=str(git_repo))
    payload = {
        "agent_id": agent_id,
        "agent_type": REPORT_TYPE,
        "session_id": session_id,
        "provision_key": provision_key,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert provision_main(["--policy", str(policy_path), "--cwd", str(git_repo)]) == 0
    envelope = json.loads(capsys.readouterr().out.splitlines()[0])
    return git_repo / envelope["report_sidecar"]


def test_provisioned_sidecar_carries_engine_token(git_repo, policy_path, monkeypatch, capsys) -> None:
    path = _provision(git_repo, policy_path, monkeypatch, capsys, "sess-fresh-a", "plan.C1")
    token = sf.read_token(path)
    assert token is not None and re.fullmatch(r"[0-9a-f]{16}", token)


def test_two_provisionings_get_distinct_tokens(git_repo, policy_path, monkeypatch, capsys) -> None:
    a = _provision(git_repo, policy_path, monkeypatch, capsys, "sess-fresh-b", "plan.C1")
    b = _provision(git_repo, policy_path, monkeypatch, capsys, "sess-fresh-b", "plan.C2", "fedcba9876543210")
    assert sf.read_token(a) != sf.read_token(b)


def test_matching_token_reads_verdict_and_stale_token_is_refused(tmp_path: Path) -> None:
    token = sf.issue_token()
    fresh = tmp_path / "fresh.md"
    fresh.write_text(f"---\n{sf.token_line(token)}verdict: pass\n---\n\nbody\n", encoding="utf-8")
    assert sf.read_fresh_verdict(fresh, token) == "pass"

    with pytest.raises(sf.StaleSidecarError):
        sf.read_fresh_verdict(fresh, sf.issue_token())


def test_sidecar_without_token_or_empty_expected_is_refused(tmp_path: Path) -> None:
    bare = tmp_path / "bare.md"
    bare.write_text("---\nverdict: pass\n---\n\nbody\n", encoding="utf-8")
    with pytest.raises(sf.StaleSidecarError):
        sf.read_fresh_verdict(bare, sf.issue_token())

    stamped = tmp_path / "stamped.md"
    stamped.write_text(f"---\n{sf.token_line(sf.issue_token())}verdict: pass\n---\n\n", encoding="utf-8")
    with pytest.raises(sf.StaleSidecarError):
        sf.read_fresh_verdict(stamped, "")


def test_malformed_token_is_not_stamped() -> None:
    with pytest.raises(ValueError):
        sf.token_line("not-a-token")


def test_issue_token_has_one_production_caller() -> None:
    root = Path(__file__).resolve().parents[2]
    callers = []
    for py in root.rglob("*.py"):
        if "tests" in py.parts or py.name.startswith("test_") or py.name == "sidecar_freshness.py":
            continue
        if "issue_token(" in py.read_text(encoding="utf-8", errors="ignore"):
            callers.append(py.name)
    assert callers == ["provision_report.py"]


def test_non_ascii_token_is_stale_not_a_type_error(tmp_path: Path) -> None:
    sidecar = tmp_path / "r.md"
    sidecar.write_text("---\nfreshness_token: 0123456789abcdef\nverdict: PASS\n---\n\nbody\n", encoding="utf-8")
    assert sf.read_fresh_verdict(sidecar, "0123456789abcdef") == "PASS"
    with pytest.raises(sf.StaleSidecarError):
        sf.read_fresh_verdict(sidecar, "0123456789abcdé")
    sidecar.write_text("---\nfreshness_token: 0123456789abcdé\n---\n\nbody\n", encoding="utf-8")
    with pytest.raises(sf.StaleSidecarError):
        sf.read_fresh_verdict(sidecar, "0123456789abcdef")


def test_token_is_spliced_only_inside_the_frontmatter() -> None:
    from coordinator_core.subagent_sandbox.provision_report import _splice_freshness_token

    doc = "---\nstatus: open\n---\n\nbody\n---\n\nrule\n"
    out = _splice_freshness_token(doc)
    assert out.index("freshness_token:") < out.index("\n---\n", 3)
    assert out.count("freshness_token:") == 1
    no_fm = "intro\n---\n\nbody\n"
    assert _splice_freshness_token(no_fm) == no_fm
