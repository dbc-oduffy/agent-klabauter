"""
coordinator_core.subagent_sandbox.tests.test_provision_report -- decision-matrix
pytest harness for the spawn-time report-sidecar provisioner.

Purpose: drives coordinator_core.subagent_sandbox.provision_report's CLI
surface (main()) with synthetic spawn-payload dicts piped on stdin, a
fixture policy yaml (tmp_path), and a real `git init`'d tmp_path repo (so
resolve_git_root behaves like production) -- mirrors test_engine.py's
git_repo/policy_path fixture conventions and _write_backpointer helper for
the subagent_type back-pointer leg.

Spec backlink: pln-agent-klabauter-subagent-run-report-aut-f51428 (C4)
Module under test: coordinator_core/subagent_sandbox/provision_report.py
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest
import yaml

from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_passthrough_kwargs
from coordinator_core.frontmatter.schema_validate import parse_frontmatter
from coordinator_core.frontmatter.schema_validate import parse_yaml
from coordinator_core.subagent_sandbox.provision_report import _build_doc_text
from coordinator_core.subagent_sandbox.provision_report import _build_run_report_doc_text
from coordinator_core.subagent_sandbox.provision_report import _build_review_findings_doc_text
from coordinator_core.subagent_sandbox.provision_report import (
    _build_run_report_legacy_doc_text,
)
from coordinator_core.subagent_sandbox.provision_report import (
    _build_staff_eng_review_doc_text,
)
from coordinator_core.subagent_sandbox.provision_report import (
    _PLAN_COVERAGE_CHECK_SKELETON,
    _build_plan_coverage_check_doc_text,
)
from coordinator_core.subagent_sandbox.provision_report import _frontmatter
from coordinator_core.subagent_sandbox.engine import _canonical_agent_id
from coordinator_core.subagent_sandbox.provision_report import _sidecar_pointer_path
from coordinator_core.subagent_sandbox.provision_report import _PLAN_DERIVABLE_LENS
from coordinator_core.subagent_sandbox.provision_report import _TEMPLATE_REGISTRY
from coordinator_core.subagent_sandbox.provision_report import _provision
from coordinator_core.subagent_sandbox.provision_report import main as provision_main
from coordinator_core.subagent_sandbox.provision_report import _INTEGRATOR_AGENT_TYPE
from coordinator_core.subagent_sandbox.provision_report import _splice_review_receipt
from coordinator_core.subagent_sandbox.provision_report import _splice_review_completion
from coordinator_core.testing.content_root import content_root_and_present

# Real git repo is load-bearing: resolve_git_root() is asserted against a
# real `git init`'d tree per this file's own module docstring so it behaves
# exactly as it does against a production checkout -- mirrors
# test_engine.py's git_repo fixture convention.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

REPORT_SIDECAR_TYPE = "coordinator:code-reviewer"
INELIGIBLE_TYPE = "coordinator:executor"

BARE_HEX_AGENT_ID = "abc123def4567890"
NAMED_AGENT_ID = "aReviewBot-0123456789abcdef"

_EMIT_RE = re.compile(
    r'^\.coordinator-local/subagent-share/(?P<session>[^/]+)/(?P<label>[^/]+)-(?P<nonce>[0-9a-f]{8})\.md$'
)


def _derived_path(session_id: str, label: str, agent_id: str = BARE_HEX_AGENT_ID) -> str:
    """The path a payload carrying a sanitize-stable ``agent_id`` resolves to.

    NOT the `_EMIT_RE` nonce shape. Since the 2026-08-15 anonymous-provision
    fix, a payload with a usable ``agent_id`` and no explicit ``provision_key``
    DERIVES a deterministic key (`<label>.<agent_id>`) rather than falling back
    to a random nonce -- so the nonce shape is now reached only by a payload
    with no usable agent id, and asserting it anywhere else pins behaviour the
    module deliberately stopped having. `_EMIT_RE` is kept for the tests that
    genuinely exercise that fallback.

    ``agent_id`` here is the CANONICAL id (`engine._canonical_agent_id`), which
    for an unnamed agent is the raw one unchanged and for a named teammate is
    `<name>@session-<short>`.
    """
    return (
        f".coordinator-local/subagent-share/{_sanitize_expected(session_id)}/"
        f"{_sanitize_expected(label)}.{agent_id}.md"
    )


def _sanitize_expected(seg: str) -> str:
    """Mirror provision_report._sanitize_segment's whitelist for test
    expectations -- the module collapses each run outside [A-Za-z0-9._-] to a
    single '-' and trims the result."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", seg).strip("-")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A real, empty git repo rooted at tmp_path (so resolve_git_root behaves
    exactly as it does against a production checkout)."""
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True,
        **no_console_passthrough_kwargs(),
    )
    git_setup.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    return tmp_path


@pytest.fixture
def policy_path(tmp_path: Path) -> Path:
    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [REPORT_SIDECAR_TYPE],
    }
    path = tmp_path / "subagent-sandbox-policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    return path


@pytest.fixture
def plan_derivable_policy_path(tmp_path: Path) -> Path:
    """A policy fixture eligible for BOTH a plan-derivable emitter
    (docs-checker) and the untouched session-keyed REPORT_SIDECAR_TYPE, so
    tests can prove the two homes coexist without one starving the other."""
    # Driven off _PLAN_DERIVABLE_LENS's own keys (not a hand-copied literal)
    # so a new plan-derivable emitter is automatically eligible here too --
    # this fixture's `report_sidecar` list must list every _PLAN_DERIVABLE_LENS
    # entry or test_all_registered_emitters_resolve_expected_lens's map-driven
    # parametrize (below) fails eligibility for the untested entry instead of
    # silently under-covering it.
    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [REPORT_SIDECAR_TYPE, *_PLAN_DERIVABLE_LENS.keys()],
    }
    path = tmp_path / "subagent-sandbox-policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    return path


def _write_backpointer(
    git_root: Path,
    agent_id: str,
    em_session_id: str,
    subagent_type: str,
) -> None:
    """Fake <session hub>/.agents/<agent_id>/em-session-id.txt +
    <session hub>/<em_session_id>/dispatched-agents.txt back-pointer
    chain, mirroring engine.resolve_effective_types' on-disk layout (see
    test_engine.py's identical helper)."""
    agents_dir = hub_for_common(git_root / ".git") / ".agents" / agent_id
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "em-session-id.txt").write_text(em_session_id + "\n", encoding="utf-8")

    session_dir = hub_for_common(git_root / ".git") / em_session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    dispatch_file = session_dir / "dispatched-agents.txt"
    row = f"{agent_id}\t2026-07-13T00:00:00Z\t{subagent_type}\n"
    if dispatch_file.exists():
        with dispatch_file.open("a", encoding="utf-8") as fh:
            fh.write(row)
    else:
        dispatch_file.write_text(row, encoding="utf-8")


def _payload(
    *,
    agent_id: Optional[str] = None,
    agent_type: Optional[str] = None,
    session_id: Optional[str] = None,
    provision_key: Optional[str] = None,
    doc_type: Optional[str] = None,
    plan_path: Optional[str] = None,
) -> dict:
    payload: dict = {}
    if agent_id is not None:
        payload["agent_id"] = agent_id
    if agent_type is not None:
        payload["agent_type"] = agent_type
    if session_id is not None:
        payload["session_id"] = session_id
    if provision_key is not None:
        payload["provision_key"] = provision_key
    if doc_type is not None:
        payload["type"] = doc_type
    if plan_path is not None:
        payload["plan_path"] = plan_path
    return payload


def _run(
    payload: dict,
    policy_path: Path,
    git_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> tuple[int, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    exit_code = provision_main(["--policy", str(policy_path), "--cwd", str(git_root)])
    captured = capsys.readouterr()
    return exit_code, captured.out


# ---------------------------------------------------------------------------
# Core matrix
# ---------------------------------------------------------------------------

def test_eligible_agent_type_creates_doc_and_emits_json(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-eligible-1"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["report_sidecar"] == _derived_path(session_id, REPORT_SIDECAR_TYPE)

    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()
    assert doc_path.parent == git_repo / ".coordinator-local" / "subagent-share" / session_id


def test_eligible_via_subagent_type_backpointer_leg(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    em_session_id = "em-session-backpointer-1"
    # Keyed by the CANONICAL id, never the raw one: `_canonical_agent_id`
    # rewrites `a<name>-<16hex>` through `<name>@session-<session_id[:8]>`
    # before the back-pointer directory is read (see
    # test_canonical_agent_id_adopts_named_form.py), so a raw-keyed fixture
    # resolves nothing and the leg under test never engages.
    canonical = _canonical_agent_id(NAMED_AGENT_ID, em_session_id)
    _write_backpointer(git_repo, canonical, em_session_id, REPORT_SIDECAR_TYPE)
    payload = _payload(agent_id=NAMED_AGENT_ID, session_id=em_session_id)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["report_sidecar"] == _derived_path(
        em_session_id, REPORT_SIDECAR_TYPE, canonical
    )

    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()


def _assert_no_sidecar_anywhere(git_repo: Path) -> None:
    """No sidecar was written under `git_repo`, at ANY root.

    Deliberately names no bucket. The predecessor of this helper was
    `assert not (git_repo / "state" / "subagent-share").exists()`, which
    stopped meaning anything the moment the bucket relocated: a negative
    assertion anchored on a path nothing writes goes green at the exact
    moment it stops being true, and reads as a passing test rather than as a
    check that no longer fires (review: coordinator:code-reviewer / a8, on
    46bd404f9a). Repointing it to `.coordinator-local` would only re-arm the
    same trap for the next move.

    A sidecar is `.md`; the only other file these callers put in the tree is
    the policy `.yaml`. So this is exact, and it is strictly stronger than
    the path check it replaces -- it also catches a write to a root that does
    not exist yet.
    """
    stray = sorted(
        path.relative_to(git_repo).as_posix()
        for path in git_repo.rglob("*.md")
        if ".git" not in path.relative_to(git_repo).parts
    )
    assert stray == [], f"expected no sidecar to be written anywhere; found {stray}"


def test_ineligible_type_no_doc_empty_stdout_exit_zero(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=INELIGIBLE_TYPE, session_id="sess-ineligible"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)


def test_fail_open_on_absent_policy(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    missing_policy = git_repo / "does-not-exist-policy.yaml"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-no-policy"
    )
    exit_code, out = _run(payload, missing_policy, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""


def test_fail_open_on_malformed_policy_non_dict(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    bad_policy_path = git_repo / "subagent-sandbox-policy.yaml"
    bad_policy_path.write_text(
        yaml.safe_dump(["confined", "exempt", "sanctioned_dirs"]), encoding="utf-8"
    )
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-bad-policy"
    )
    exit_code, out = _run(payload, bad_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""


def test_fail_open_on_malformed_policy_bad_yaml(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    bad_policy_path = git_repo / "subagent-sandbox-policy.yaml"
    bad_policy_path.write_text("confined: [unterminated\n  - foo\nbar: {", encoding="utf-8")
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-bad-yaml"
    )
    exit_code, out = _run(payload, bad_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""


def test_missing_session_id_emits_nothing(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    payload = _payload(agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)


def test_unhashable_agent_type_fails_open(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """agent_type as an unhashable value (e.g. a list) raises TypeError on
    the `agent_type in policy.report_sidecar` membership test in
    _provision -- policy.report_sidecar is set-backed (Policy.__init__:
    `set(report_sidecar or ())`), so an unhashable element cannot even be
    tested for membership. Must fail open (exit 0, empty stdout, no doc)
    via main()'s blanket except, independently of the outer try/except
    moving in a future refactor. Review: the Staff Engineer -- pins the caught-TypeError
    fail-open leg he exercised manually."""
    payload = _payload(agent_id=BARE_HEX_AGENT_ID, session_id="sess-unhashable-agent-type")
    payload["agent_type"] = ["x"]
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)


# ---------------------------------------------------------------------------
# Path-sanitization / traversal edges
# ---------------------------------------------------------------------------

def test_label_with_traversal_segments_sanitized_stays_inside_session_dir(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """label containing '../' or '/' must be sanitized down (character
    whitelist drops '/'), and the resulting doc must land ONLY under the
    intended session dir -- never escape it."""
    dangerous_label = "../../evil/type"
    policy_data = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [dangerous_label],
    }
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(yaml.safe_dump(policy_data), encoding="utf-8")

    session_id = "sess-traversal-label"
    payload = _payload(agent_id=BARE_HEX_AGENT_ID, agent_type=dangerous_label, session_id=session_id)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    emitted_path = envelope["report_sidecar"]

    # No path separators survive anywhere in the emitted path's filename --
    # the label component is exactly the whitelist-sanitized label, dots and
    # all (the whitelist preserves '.', only '/' is what could smuggle a
    # directory separator, and that is what this test locks in as gone).
    assert "/" not in Path(emitted_path).name
    assert emitted_path == _derived_path(session_id, dangerous_label)

    doc_path = git_repo / emitted_path
    assert doc_path.is_file()
    assert doc_path.parent == git_repo / ".coordinator-local" / "subagent-share" / session_id
    # Nothing escaped the share root -- only the one session dir exists.
    share_root = git_repo / ".coordinator-local" / "subagent-share"
    all_files = list(share_root.rglob("*.md"))
    assert all_files == [doc_path]


def test_label_exactly_dotdot_emits_nothing(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """label == '..' exactly survives the character whitelist untouched and
    must be explicitly rejected -- must NOT produce a doc at
    subagent-share/../<session>/....md (i.e. one level ABOVE subagent-share)."""
    policy_data = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [".."],
    }
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(yaml.safe_dump(policy_data), encoding="utf-8")

    payload = _payload(agent_id=BARE_HEX_AGENT_ID, agent_type="..", session_id="sess-dotdot-label")
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)
    # Nothing was written one level above subagent-share/ either.
    assert not (git_repo / ".coordinator-local" / "sess-dotdot-label").exists()


def test_malicious_session_id_traversal_confined_single_segment_no_escape(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """session_id='../escape' whitelist-sanitizes ('/' is dropped, dots
    survive) down to the single segment '..-escape' -- NOT the degenerate
    '..' the module explicitly rejects, so a doc IS provisioned, but the
    key safety property holds: the sanitized session_id is one literal path
    segment with no '/' in it, so the doc can only land directly under
    the share root, never escape upward or into a sibling tree."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="../escape"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    emitted_path = envelope["report_sidecar"]

    assert emitted_path == _derived_path("../escape", REPORT_SIDECAR_TYPE)
    session_segment = emitted_path.split("/")[2]
    assert session_segment == "..-escape"
    assert "/" not in session_segment

    share_root = git_repo / ".coordinator-local" / "subagent-share"
    doc_path = git_repo / emitted_path
    assert doc_path.is_file()
    assert doc_path.parent == share_root / "..-escape"
    # Confined to a direct child of subagent-share/ -- nothing escaped
    # upward past it (no writes outside share_root's own subtree).
    assert doc_path.resolve().is_relative_to(share_root.resolve())
    assert not (git_repo.parent / "escape").exists()


def test_session_id_sanitizes_to_empty_emits_nothing(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """session_id == '///' whitelist-sanitizes down to '' -- rejected."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="///"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)


def test_label_sanitizes_to_empty_emits_nothing(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """label == '###' whitelist-sanitizes down to '' -- rejected.

    Was '@@@' until '@' was admitted to the whitelist so the canonical
    ``<name>@session-<short8>`` agent id survives sanitization unchanged; the
    fixture needs a character the whitelist still drops, not a character that
    happened to be dropped when it was written."""
    dangerous_label = "###"
    policy_data = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [dangerous_label],
    }
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(yaml.safe_dump(policy_data), encoding="utf-8")

    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=dangerous_label, session_id="sess-empty-label"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    _assert_no_sidecar_anywhere(git_repo)


# ---------------------------------------------------------------------------
# Nonce uniqueness
# ---------------------------------------------------------------------------

def test_two_provisions_same_type_session_distinct_nonces_both_exist(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-double-provision"
    # NO agent_id: the nonce fallback this test is about is reached only by a
    # payload with no usable agent id. With one, the 2026-08-15 fix derives a
    # deterministic key and BOTH provisions resolve to the same path on
    # purpose -- which is the idempotent-re-dispatch behaviour covered
    # elsewhere, not a nonce collision.
    payload = _payload(agent_type=REPORT_SIDECAR_TYPE, session_id=session_id)

    exit_code_1, out_1 = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    exit_code_2, out_2 = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code_1 == 0 and exit_code_2 == 0
    envelope_1 = json.loads(out_1.splitlines()[0])
    envelope_2 = json.loads(out_2.splitlines()[0])
    path_1 = envelope_1["report_sidecar"]
    path_2 = envelope_2["report_sidecar"]

    assert path_1 != path_2
    nonce_1 = _EMIT_RE.match(path_1).group("nonce")
    nonce_2 = _EMIT_RE.match(path_2).group("nonce")
    assert nonce_1 != nonce_2

    assert (git_repo / path_1).is_file()
    assert (git_repo / path_2).is_file()


# ---------------------------------------------------------------------------
# SUBSUME amendment: provision_key deterministic + idempotent path mode
# ---------------------------------------------------------------------------

def test_provision_key_deterministic_path_not_nonce(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-provkey-1"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key="myplan.C1",
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope == {
        "report_sidecar": f".coordinator-local/subagent-share/{session_id}/myplan.C1.md"
    }

    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()


def test_provision_key_idempotent_reopen_same_path_preserves_content(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-provkey-idempotent"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key="myplan.C2",
    )

    exit_code_1, out_1 = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_1 == 0
    envelope_1 = json.loads(out_1.splitlines()[0])
    path_1 = envelope_1["report_sidecar"]

    doc_path = git_repo / path_1
    assert doc_path.is_file()
    modified_content = "---\nstatus: modified-by-test\n---\n\nEDITED CONTENT\n"
    doc_path.write_text(modified_content, encoding="utf-8")

    exit_code_2, out_2 = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_2 == 0
    envelope_2 = json.loads(out_2.splitlines()[0])
    path_2 = envelope_2["report_sidecar"]

    assert path_1 == path_2

    share_root = git_repo / ".coordinator-local" / "subagent-share"
    all_files = list(share_root.rglob("*.md"))
    assert all_files == [doc_path]

    assert doc_path.read_text(encoding="utf-8") == modified_content


def test_provision_key_traversal_sanitized_confined_single_segment(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-provkey-traversal"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key="../escape",
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    emitted_path = envelope["report_sidecar"]

    assert emitted_path == f".coordinator-local/subagent-share/{session_id}/..-escape.md"
    assert "/" not in Path(emitted_path).name

    doc_path = git_repo / emitted_path
    assert doc_path.is_file()
    share_root = git_repo / ".coordinator-local" / "subagent-share"
    assert doc_path.resolve().is_relative_to(share_root.resolve())
    all_files = list(share_root.rglob("*.md"))
    assert all_files == [doc_path]


def test_provision_key_exactly_dotdot_fails_open(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    session_id = "sess-provkey-dotdot"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key="..",
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    # The session dir itself is mkdir'd unconditionally upstream of the
    # provision_key branch (pre-existing D1 behavior) -- what matters here
    # is that NO doc got written for the rejected provision_key.
    share_root = git_repo / ".coordinator-local" / "subagent-share"
    if share_root.exists():
        assert list(share_root.rglob("*.md")) == []


@pytest.mark.parametrize("bad_provision_key", ["///", "###"])
def test_provision_key_sanitizes_to_empty_fails_open(
    git_repo: Path,
    policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    bad_provision_key: str,
) -> None:
    session_id = "sess-provkey-empty"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key=bad_provision_key,
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    assert out == ""
    # Same mkdir-happens-before-provision_key-check caveat as the
    # exactly-'..' case above -- assert no doc, not "no directory tree".
    share_root = git_repo / ".coordinator-local" / "subagent-share"
    if share_root.exists():
        assert list(share_root.rglob("*.md")) == []


def test_absent_provision_key_and_no_agent_id_regresses_to_nonce_path(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """BOTH absences are load-bearing, which is why the name carries both. An
    absent `provision_key` alone no longer reaches the nonce path: since the
    2026-08-15 anonymous-provision fix it derives a deterministic key from
    `agent_id` instead, and only a payload with neither falls all the way back
    to a nonce."""
    session_id = "sess-provkey-absent"
    payload = _payload(agent_type=REPORT_SIDECAR_TYPE, session_id=session_id)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    match = _EMIT_RE.match(envelope["report_sidecar"])
    assert match is not None
    assert match.group("session") == session_id
    assert match.group("label") == _sanitize_expected(REPORT_SIDECAR_TYPE)

    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()


@pytest.mark.parametrize("use_provision_key", [False, True])
def test_provisioned_doc_contains_superset_scaffold_fields(
    git_repo: Path,
    policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    use_provision_key: bool,
) -> None:
    session_id = f"sess-superset-{use_provision_key}"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        provision_key="myplan.C3" if use_provision_key else None,
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()

    text = doc_path.read_text(encoding="utf-8")
    assert "commits: []" in text
    assert "dispatch_feed:  # forward-declared, INERT until pcli-04 emitter" in text
    assert "  gate_kind: none" in text
    assert "## Run notes" in text
    assert "## Observations" in text
    assert "## Exit interview" in text
    assert "What did you have to work out that the brief could have told you?" in text
    assert (
        "What did you grep, read, or probe that turned out to be a dead end "
        "— and what were you actually looking for?"
    ) in text
    assert (
        "Where did your tool access, permissions, or output contract fight you? "
        "What was missing that isn't deliberately withheld from this role — a "
        "guard denial is not a gap."
    ) in text
    assert "Anything you wanted to say and had nowhere to put?" in text


def test_lead_session_id_stamped_and_distinct_from_agent_id(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """SUBSUME: `lead_session_id` frontmatter field carries the REQUESTING
    EM's session id (payload['session_id']) verbatim -- a distinct
    identity from the spawned agent's own `agent_id` (payload['agent_id'],
    resolve_effective_types' first return leg). The two must never
    collapse to the same value in the written doc."""
    session_id = "em-lead-session-42"
    assert session_id != BARE_HEX_AGENT_ID

    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0

    envelope = json.loads(out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    text = doc_path.read_text(encoding="utf-8")

    assert f"lead_session_id: {session_id}" in text
    assert f"lead_session_id: {BARE_HEX_AGENT_ID}" not in text


def test_target_plan_renders_payload_plan_path_and_null_when_absent(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """SUBSUME: `target_plan` frontmatter field carries the payload's
    `plan_path` verbatim when supplied, and renders the literal `null`
    when absent -- docs/plans/2026-09-11-emit-target-plan-in-the-
    provision-report-frontmatter.md (C3)."""
    plan_path = "docs/plans/2026-01-01-x.md"
    payload_with_plan = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id="sess-target-plan-present",
        plan_path=plan_path,
    )
    exit_code, out = _run(payload_with_plan, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    text = (git_repo / envelope["report_sidecar"]).read_text(encoding="utf-8")
    assert f"target_plan: {plan_path}" in text

    payload_without_plan = _payload(
        agent_id="fedcba9876543210",
        agent_type=REPORT_SIDECAR_TYPE,
        session_id="sess-target-plan-absent",
    )
    exit_code, out = _run(payload_without_plan, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    text = (git_repo / envelope["report_sidecar"]).read_text(encoding="utf-8")
    assert "target_plan: null" in text


@pytest.mark.parametrize(
    "raw_plan_path",
    [
        "docs\\plans\\x.md",
        "docs/plans/x.md",
    ],
    ids=["windows-separator", "posix-separator"],
)
def test_target_plan_renders_raw_no_separator_normalization(raw_plan_path: str) -> None:
    """C3 step 3: the value is rendered RAW -- no `Path`, no separator
    rewrite, no stem reduction -- proven on both a Windows-shaped and a
    POSIX-shaped input, each byte-identical to what was supplied."""
    text = _frontmatter("coordinator:code-reviewer", "2026-01-01T00:00:00Z", target_plan=raw_plan_path)
    assert f"target_plan: {raw_plan_path}" in text


def test_target_plan_field_order_between_lead_session_id_and_divergence() -> None:
    """C3 step 4: on a non-legacy type (`review-findings`), `target_plan`
    sits between `lead_session_id` and `divergence`, so a future reorder
    is caught on a template the two frozen legacy constants do not cover."""
    text = _build_review_findings_doc_text(
        "coordinator:code-reviewer",
        "2026-01-01T00:00:00Z",
        lead_session_id="sess-order",
        target_plan="docs/plans/2026-01-01-x.md",
    )
    lines = text.splitlines()
    lead_idx = next(i for i, line in enumerate(lines) if line.startswith("lead_session_id:"))
    target_idx = next(i for i, line in enumerate(lines) if line.startswith("target_plan:"))
    divergence_idx = next(i for i, line in enumerate(lines) if line.startswith("divergence:"))
    assert lead_idx < target_idx < divergence_idx


@pytest.mark.parametrize(
    "doc_type",
    [*_TEMPLATE_REGISTRY.keys(), None],
    ids=[*_TEMPLATE_REGISTRY.keys(), "no-type-key"],
)
def test_target_plan_renders_across_every_template_type(doc_type: Optional[str]) -> None:
    """C3 step 5 (F2 falsifier): a builder left unthreaded for `target_plan`
    would satisfy AC2's grep-count proxy while silently failing to render
    the value -- parametrized over every registry entry plus the
    no-`type`-key legacy leg to catch it."""
    plan_path = "docs/plans/2026-01-01-x.md"
    extra = {"plan_path": plan_path} if doc_type == "plan-coverage-check" else {}

    text_with_plan = _build_doc_text(
        "coordinator:code-reviewer",
        "2026-01-01T00:00:00Z",
        doc_type,
        "sess-across-types",
        target_plan=plan_path,
        **extra,
    )
    assert f"target_plan: {plan_path}" in text_with_plan

    text_without_plan = _build_doc_text(
        "coordinator:code-reviewer",
        "2026-01-01T00:00:00Z",
        doc_type,
        "sess-across-types",
        target_plan=None,
        **extra,
    )
    assert "target_plan: null" in text_without_plan


def test_contract_starter_doc_block_lists_the_emitted_frontmatter_keys() -> None:
    """C4: CONTRACT.md's `Starter-doc scaffold` fenced YAML block is the
    documented contract for the wire shape `_frontmatter` emits -- census
    row 5 established no test bound the two together. Keys only, in
    order -- the block's values are deliberately human-facing placeholders
    and asserting them would pin prose."""
    contract_path = Path(__file__).parent.parent / "CONTRACT.md"
    contract_text = contract_path.read_text(encoding="utf-8")
    fence_match = re.search(
        r"Starter-doc scaffold.*?```yaml\n(.*?)\n```", contract_text, re.DOTALL
    )
    assert fence_match is not None, "Starter-doc scaffold fenced yaml block not found"
    block_lines = fence_match.group(1).splitlines()
    documented_keys = [
        line.split(":", 1)[0]
        for line in block_lines
        if line and not line.startswith((" ", "-", "#", "---"))
    ]

    emitted_text = _frontmatter("t", "2026-01-01T00:00:00Z")
    emitted_frontmatter = emitted_text.split("---\n")[1]
    emitted_lines = emitted_frontmatter.splitlines()
    emitted_keys = [
        line.split(":", 1)[0]
        for line in emitted_lines
        if line and not line.startswith((" ", "-", "#"))
    ]

    assert documented_keys == emitted_keys


def test_build_doc_text_divergence_is_object_not_array() -> None:
    text = _build_doc_text(agent_type=REPORT_SIDECAR_TYPE, spawned_at="2026-07-13T00:00:00Z")
    frontmatter = text.split("---\n")[1]
    parsed = yaml.safe_load(frontmatter)

    assert isinstance(parsed["divergence"], dict)
    assert not isinstance(parsed["divergence"], list)
    assert parsed["divergence"] == {"diverged": False}


# ---------------------------------------------------------------------------
# divergence-field flow-style regression (cross-repo/inbox/
# 2026-07-25-coordinator-content-repo-em-provision-report-divergence-flow-style.md)
# ---------------------------------------------------------------------------

#: Each entry is (label, doc_text_producer, divergence_field_name). The
#: producer takes no args and returns the full frontmatter+body doc text.
#: Single-entry as of docs/plans/2026-08-31-the-provisioner-nothing-calls.md
#: C1: the register used to close the class of "both provisioners that write
#: a divergence-shaped field", but the deleted per-package provisioner's own
#: sidecar-text builder's module was deleted as an unreachable duplicate of
#: `provision_report`, not repointed -- `provision_report` is now the only
#: provisioner that writes a divergence-shaped field, so one row correctly
#: closes the class.
#: Declaration for the register-aging sweep (C5,
#: `docs/plans/2026-08-26-every-register-either-derives-or-fails-on-its-dead-rows.md`):
#: every dotted-shaped row in `_DIVERGENCE_EMITTERS` names a symbol living inside a parent
#: module (e.g. `provision_report._build_doc_text`), not a whole importable module of its own.
_DIVERGENCE_EMITTERS__SUBJECT_CLASS = "symbol"

_DIVERGENCE_EMITTERS = [
    (
        "provision_report._build_doc_text",
        lambda: _build_doc_text(agent_type=REPORT_SIDECAR_TYPE, spawned_at="2026-07-13T00:00:00Z"),
        "divergence",
    ),
]


@pytest.mark.parametrize(
    ("label", "doc_text_fn", "field_name"),
    _DIVERGENCE_EMITTERS,
    ids=[e[0] for e in _DIVERGENCE_EMITTERS],
)
def test_divergence_field_parses_as_object_under_restricted_yaml_parser(
    label: str, doc_text_fn, field_name: str
) -> None:
    """Regression net for the flow-style ``divergence: {diverged: false}``
    defect (cross-repo/inbox/2026-07-25-coordinator-content-repo-em-provision-report-
    divergence-flow-style.md): this repo's restricted YAML parser
    (``coordinator_core.frontmatter.schema_validate.parse_yaml``) does NOT
    support flow-style mappings -- it parses ``{diverged: false}`` as a raw
    string rather than a dict, tripping DoE's run-report schema's
    object-shaped ``divergence``/``divergence_from_plan`` check
    (``type: object``, ``required: [diverged]``) on every spawn-provisioned
    sidecar. Block style (key on its own line, nested ``diverged:`` indented
    below) is the only shape that round-trips through ``parse_yaml`` as a
    dict -- see that module's docstring negative-spec. Parametrized over
    every emitter that writes a divergence-shaped field -- today only
    ``provision_report`` (the sibling per-package provisioner module was
    deleted as an unreachable duplicate of this same writer, see
    docs/plans/2026-08-31-the-provisioner-nothing-calls.md C1) -- so a
    future emitter reintroducing flow style fails here too, closing the
    class rather than just this one instance.

    NOTE: ``test_build_doc_text_divergence_is_object_not_array`` above uses
    ``yaml.safe_load`` (full-spec PyYAML), which DOES support flow-style
    mappings and would pass even on the pre-fix flow-style emission -- it was
    not exercising the restricted parser that actually gates DoE's schema
    validation. This test uses ``parse_yaml`` directly instead.
    """
    text = doc_text_fn()
    frontmatter = text.split("---\n")[1]
    parsed = parse_yaml(frontmatter)

    divergence = parsed[field_name]
    assert isinstance(divergence, dict), (
        f"{label}: {field_name!r} parsed as {type(divergence).__name__} "
        f"({divergence!r}), not dict -- flow-style mapping regression"
    )
    assert divergence["diverged"] is False


def test_dispatch_feed_field_is_block_style_and_parses_as_object() -> None:
    """AC7 companion to the divergence-flow-style regression net above:
    ``dispatch_feed`` is a real, block-style YAML object placeholder now
    (no longer the literal ``dispatch_feed: null`` scalar), and must round
    -trip through the SAME restricted parser (``schema_validate.parse_yaml``,
    which does not support flow-style mappings). Assert block style
    explicitly (no ``{`` on the ``dispatch_feed:`` line) rather than merely
    that the field parses -- a flow-style ``dispatch_feed: {...}`` would
    still happen to parse under full-spec ``yaml.safe_load`` but silently
    fail the restricted parser, exactly the defect class recorded at
    cross-repo/archive/2026-07-25-coordinator-content-repo-em-provision-report-
    divergence-flow-style.md.
    """
    text = _build_doc_text(agent_type=REPORT_SIDECAR_TYPE, spawned_at="2026-07-13T00:00:00Z")

    dispatch_feed_line = next(
        line for line in text.splitlines() if line.startswith("dispatch_feed:")
    )
    assert "{" not in dispatch_feed_line, (
        f"dispatch_feed header line is flow-style, not block-style: {dispatch_feed_line!r}"
    )

    frontmatter = text.split("---\n")[1]
    parsed = parse_yaml(frontmatter)
    dispatch_feed = parsed["dispatch_feed"]
    assert isinstance(dispatch_feed, dict), (
        f"dispatch_feed parsed as {type(dispatch_feed).__name__} ({dispatch_feed!r}), "
        "not dict -- flow-style mapping regression"
    )
    assert dispatch_feed["gate_kind"] == "none"
    assert dispatch_feed["write_files"] == []


def test_dispatch_feed_frontmatter_validates_against_run_report_schema() -> None:
    """AC7's own out-of-band gap: a shape assertion (block-style, parses as
    a dict, gate_kind/write_files present) passes even when the emitted
    object is schema-INVALID -- exactly how a prior revision of this
    function shipped ``label: null``/``agent_type: null``/``model: null``/
    ``effort: null``/``schema_ref: null``/``brief_ref: null``/
    ``est_min: null`` (seven fields none of which admit null in
    run-report.schema.json's declared sub-property types) with every shape
    test above still green. This test runs the actual emitted frontmatter
    through the real validator (``coordinator_core.frontmatter.
    schema_validate``) against the agent-klabauter-owned
    ``coordinator_core/frontmatter/schemas/run-report.schema.json`` and
    asserts it is schema-VALID, not merely shape-plausible.

    Spec backlink: C6 (commit 8571f7f22273) shipped the schema-invalid
    all-null-subfields shape; corrected in C6b after a staff review caught
    it downstream in coordinator/tests/test_flight_recorder_scaffolder.py.
    """
    from coordinator_core.frontmatter.schema_validate import (
        load_schemas,
        match_schema_for_path,
        parse_frontmatter,
        validate_frontmatter_obj,
    )

    schemas_dir = Path(__file__).resolve().parents[2] / "frontmatter" / "schemas"
    text = _build_doc_text(agent_type=REPORT_SIDECAR_TYPE, spawned_at="2026-07-13T00:00:00Z")
    frontmatter = parse_frontmatter(text)["frontmatter"]

    from coordinator_core.session.machinery_paths import share_dir

    schemas = load_schemas(schemas_dir)
    # Probe path derived from the WRITER's own seam, never spelled here: a
    # hardcoded root makes this test assert that the schema matches a path
    # production may no longer write, which is how run-report's glob came to
    # match zero of 11,327 live records while this test stayed green. Derived,
    # it follows the bucket if it moves again. Not circular -- `share_dir` is
    # the write side, the schema glob is the read side, and the point is that
    # the two agree.
    probe_path = (Path(share_dir("", "probe-session")) / "probe.md").as_posix().lstrip("/")
    match = match_schema_for_path(probe_path, schemas)
    assert match is not None, f"no schema matched {probe_path}"

    result = validate_frontmatter_obj(frontmatter, match["schema"])
    assert result["ok"], (
        f"provision_report._frontmatter's emitted dispatch_feed failed schema "
        f"validation: {result.get('errors')!r}"
    )


# ---------------------------------------------------------------------------
# --type axis + template registry
# ---------------------------------------------------------------------------

#: The ORIGINAL (pre-``--type``) run-report shape, frozen verbatim -- the
#: byte-for-byte back-compat target for a payload with no ``type`` key.
_LEGACY_RUN_REPORT_TEMPLATE = (
    "---\n"
    "status: open\n"
    "agent_type: {agent_type}\n"
    "spawned_at: {spawned_at}\n"
    "lead_session_id: {lead_session_id}\n"
    "target_plan: {target_plan}\n"
    "divergence:\n"
    "  diverged: false\n"
    "commits: []\n"
    "dispatch_feed:  # forward-declared, INERT until pcli-04 emitter\n"
    "  gate_kind: none\n"
    "  write_files: []\n"
    "---\n\n"
    "## Run notes\n\n"
    "## Observations\n\n"
    "## Exit interview\n\n"
    "- What did you have to work out that the brief could have told you?\n\n"
    "- What did you grep, read, or probe that turned out to be a dead end — and what were you actually looking for?\n\n"
    "- Where did your tool access, permissions, or output contract fight you? What was missing that isn't deliberately withheld from this role — a guard denial is not a gap.\n\n"
    "- Anything you wanted to say and had nowhere to put?\n\n"
)


def test_build_doc_text_no_doc_type_matches_frozen_legacy_shape_byte_for_byte() -> None:
    """``_build_doc_text(agent_type, spawned_at)`` -- called with the OLD
    2-positional-arg shape, exactly as any pre-existing caller (like
    fan-out-dispatch.py's indirect path via _provision) would -- must
    still produce the exact pre-refactor bytes for the BODY (no
    'Divergence from plan' or 'Completion' additions leak into the
    no-type-key path). The frontmatter now carries the SUBSUME
    `lead_session_id` field too -- omitted-arg here renders as the
    literal `null`, since this 2-arg call predates and doesn't
    supply that field."""
    agent_type = REPORT_SIDECAR_TYPE
    spawned_at = "2026-07-13T00:00:00Z"

    text = _build_doc_text(agent_type, spawned_at)

    assert text == _LEGACY_RUN_REPORT_TEMPLATE.format(
        agent_type=agent_type, spawned_at=spawned_at, lead_session_id="null", target_plan="null"
    )
    assert "## Divergence from plan" not in text
    assert "## Completion" not in text


#: C10 (docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md):
#: the legacy template PLUS AC1's review receipt, which ``_provision`` splices
#: in before the frontmatter's closing ``---`` for a delegate-reviewer dispatch.
#: Kept as a separate frozen template rather than folded into
#: ``_LEGACY_RUN_REPORT_TEMPLATE``, because that constant is the pre-``--type``
#: shape and the direct ``_build_doc_text`` test above still has to prove those
#: body bytes never moved. Two templates is the honest shape here: one asserts
#: "the legacy bytes are untouched", the other "the receipt's bytes are exactly
#: these". Spelled out in full rather than string-concatenated at assert time so
#: that a receipt-shape change has to edit a visible expectation.
_LEGACY_RUN_REPORT_TEMPLATE_WITH_REVIEW_RECEIPT = (
    "---\n"
    "status: open\n"
    "agent_type: {agent_type}\n"
    "spawned_at: {spawned_at}\n"
    "lead_session_id: {lead_session_id}\n"
    "target_plan: {target_plan}\n"
    "divergence:\n"
    "  diverged: false\n"
    "commits: []\n"
    "dispatch_feed:  # forward-declared, INERT until pcli-04 emitter\n"
    "  gate_kind: none\n"
    "  write_files: []\n"
    "review_receipt:\n"
    "  session_id: '{lead_session_id}'\n"
    "  agent_id: '{agent_id}'\n"
    "  agent_type: '{agent_type}'\n"
    "  stamped_at: '{spawned_at}'\n"
    "---\n\n"
    "## Run notes\n\n"
    "## Observations\n\n"
    "## Exit interview\n\n"
    "- What did you have to work out that the brief could have told you?\n\n"
    "- What did you grep, read, or probe that turned out to be a dead end — and what were you actually looking for?\n\n"
    "- Where did your tool access, permissions, or output contract fight you? What was missing that isn't deliberately withheld from this role — a guard denial is not a gap.\n\n"
    "- Anything you wanted to say and had nowhere to put?\n\n"
)


def test_provision_direct_call_no_type_key_in_payload_matches_legacy_shape(
    git_repo: Path, policy_path: Path
) -> None:
    """Mirrors fan-out-dispatch.py's real call shape: _provision() invoked
    directly (never through main()/argparse), with a payload that has no
    'type' key at all. The written doc must byte-match the frozen legacy
    run-report template (spawned_at substituted for the actual value).
    Via _provision(), `lead_session_id` IS always available (it's the
    payload's own `session_id`, required for eligibility in the first
    place) -- unlike the direct 2-arg `_build_doc_text` call above, so
    this byte-match substitutes the real session_id, not `null`.

    C10: ``REPORT_SIDECAR_TYPE`` is ``coordinator:code-reviewer``, a member of
    the delegate-reviewer vocabulary, so AC1's receipt is spliced into this
    doc's frontmatter and these bytes legitimately changed. The assertion stays
    a full byte-match against a frozen template that now carries the receipt --
    deliberately NOT relaxed to a substring or key-subset check. Byte-parity is
    this test's entire job: a change to what ``_provision`` writes should have
    to come and edit a visible expectation, which is exactly what caught the
    receipt here."""
    session_id = "sess-direct-no-type"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    assert "type" not in payload

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None

    doc_path = git_repo / report_sidecar
    text = re.sub(r"^freshness_token: [0-9a-f]{16}\n", "", doc_path.read_text(encoding="utf-8"), flags=re.M)

    # spawned_at is a live UTC timestamp we don't control -- strip it via
    # the same template, substituting the actual emitted value. The receipt's
    # `stamped_at` is the SAME value by construction (both are `_provision`'s
    # one `spawned_at`), which this byte-match also pins: a receipt that
    # re-derived its own clock would drift from the header and fail here.
    spawned_at_line = next(line for line in text.splitlines() if line.startswith("spawned_at: "))
    spawned_at = spawned_at_line[len("spawned_at: "):]
    assert text == _LEGACY_RUN_REPORT_TEMPLATE_WITH_REVIEW_RECEIPT.format(
        agent_type=REPORT_SIDECAR_TYPE,
        spawned_at=spawned_at,
        lead_session_id=session_id,
        target_plan="null",
        agent_id=BARE_HEX_AGENT_ID,
    )
    assert "## Divergence from plan" not in text
    assert "## Completion" not in text
    # The integrator receipt is the OTHER branch of _provision's elif; a
    # reviewer dispatch must never carry both keys (AC2's distinguishability
    # read from the consuming side).
    assert "integrator_receipt:" not in text


# ---------------------------------------------------------------------------
# Reviewer finding F2 (nit): the reviewer/integrator `if`/`elif` exclusivity
# in `_provision` is asserted only by this vocabulary fact, not by the
# `if`/`elif` shape itself -- pin it so a future `DELEGATE_REVIEWERS` edit
# that collides with the integrator persona fails loudly here.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C6 (docs/plans/2026-09-07-doctrine-enforcement-surfaces.md § Approach C6,
# AC10/AC11): `_provision` resolves `policy.report_type_map` for the
# `effective_label` it already computed, rather than never consulting it on
# this path -- RESOLVE, never decline, and an empty/absent map falls open to
# the same legacy shape reached today.
# ---------------------------------------------------------------------------


def test_report_type_map_entry_resolves_template_when_payload_has_no_type(
    git_repo: Path, tmp_path: Path
) -> None:
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "report_sidecar": [REPORT_SIDECAR_TYPE],
                "report_type_map": {REPORT_SIDECAR_TYPE: "review-findings"},
            }
        ),
        encoding="utf-8",
    )
    session_id = "sess-type-map-entry"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    assert "type" not in payload

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None
    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Findings" in text
    assert "## Run notes" not in text


def test_payload_type_wins_over_report_type_map_entry(git_repo: Path, tmp_path: Path) -> None:
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "report_sidecar": [REPORT_SIDECAR_TYPE],
                "report_type_map": {REPORT_SIDECAR_TYPE: "review-findings"},
            }
        ),
        encoding="utf-8",
    )
    session_id = "sess-type-map-wins"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        doc_type="assessment",
    )

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None
    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Questions" in text
    assert "## Findings" not in text


def test_report_type_map_absent_entry_falls_open_to_legacy_no_decline(
    git_repo: Path, tmp_path: Path
) -> None:
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "report_sidecar": [REPORT_SIDECAR_TYPE],
                "report_type_map": {"coordinator:some-other-reviewer": "review-findings"},
            }
        ),
        encoding="utf-8",
    )
    session_id = "sess-type-map-miss"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None
    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Run notes" in text


def test_report_type_map_empty_policy_allows_dispatch_no_decline(
    git_repo: Path, policy_path: Path
) -> None:
    """`policy_path` fixture here carries no `report_type_map` key at all --
    the non-DoE-consumer / unresolved-config case. Must still allow (legacy
    shape), never decline the spawn."""
    session_id = "sess-type-map-empty-policy"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None
    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Run notes" in text


def test_integrator_agent_type_is_not_a_delegate_reviewer() -> None:
    from coordinator_core.reviewer_vocabulary import DELEGATE_REVIEWERS

    assert _INTEGRATOR_AGENT_TYPE not in DELEGATE_REVIEWERS


# ---------------------------------------------------------------------------
# Reviewer findings F5/F3/F4 -- the collapsed `_receipt_block`/
# `_splice_receipt_block` builder: YAML-quoted fields survive colon-space
# and embedded newlines, and a missing frontmatter fence degrades to an
# unspliced doc rather than raising.
# ---------------------------------------------------------------------------


def test_receipt_block_agent_type_with_colon_space_stays_parseable_and_bare_reads_correctly() -> None:
    """A dispatch-payload-controlled `agent_type` containing a colon-space
    must not corrupt the frontmatter block or get misread by the gate's
    `rpartition(":")`-based bare-type stripping.

    Asserted through
    ``schema_validate.parse_frontmatter``, the RESTRICTED loader the
    close-time gate (``workstream_complete/__init__.py::
    _compute_review_receipt_gate``) actually reads with, not
    ``yaml.safe_load``. The reviewer hand-walked this case against the real
    reader and found it correct; this pins that walk in the suite instead of
    leaving it as sidecar prose. See
    ``test_receipt_block_round_trips_through_the_gates_own_parser`` below for
    the full class of cases the reviewer hand-walked.
    """
    dangerous_agent_type = "coordinator: code-reviewer"
    doc = _splice_review_receipt(
        "---\nstatus: open\n---\n\n## Findings\n\n", "sid1", "agent1", dangerous_agent_type, "2026-08-27T00:00:00Z"
    )
    parsed = parse_frontmatter(doc)["frontmatter"]
    receipt = parsed["review_receipt"]
    assert receipt["agent_type"] == dangerous_agent_type
    # The gate's own bare-stripping convention (rpartition on the LAST colon).
    bare = receipt["agent_type"].rpartition(":")[2] if ":" in receipt["agent_type"] else receipt["agent_type"]
    assert bare == " code-reviewer"


def test_receipt_block_agent_type_with_newline_folds_to_a_space_and_stays_single_line() -> None:
    """Asserted through
    the restricted ``parse_frontmatter`` reader, not ``yaml.safe_load``; see
    the colon-space test above for why."""
    dangerous_agent_type = "coordinator:code-reviewer\nsession_id: injected"
    doc = _splice_review_receipt(
        "---\nstatus: open\n---\n\n## Findings\n\n", "sid1", "agent1", dangerous_agent_type, "2026-08-27T00:00:00Z"
    )
    frontmatter = doc.split("---\n")[1]
    # A newline inside a YAML single-quoted scalar is illegal; this must not
    # emit a raw newline that would smuggle an extra key into the block.
    assert "\ninjected" not in frontmatter.lower()
    parsed = parse_frontmatter(doc)["frontmatter"]
    receipt = parsed["review_receipt"]
    assert receipt["agent_type"] == "coordinator:code-reviewer session_id: injected"
    assert receipt["session_id"] == "sid1"


#: F1/F2's full round-trip class, hand-walked by the reviewer against
#: ``schema_validate._parse_scalar``/``_strip_inline_comment``/
#: ``_parse_yaml_lines`` rather than run -- suite-enforced here so a future
#: edit to ``_yaml_quoted_scalar`` or to the restricted parser breaks a test
#: instead of only breaking prose in an archived sidecar. Each entry is
#: (label, input_value, expected_value_after_round_trip); the newline case's
#: expected value is the documented fold-to-space contract, not the input
#: verbatim.
_RECEIPT_ROUND_TRIP_CASES = [
    ("empty_string", "", ""),
    ("lone_single_quote", "'", "'"),
    ("already_single_quoted", "'quoted already'", "'quoted already'"),
    ("colon_space", "coordinator: code-reviewer", "coordinator: code-reviewer"),
    ("newline_folds_to_space", "coordinator:code-reviewer\ninjected", "coordinator:code-reviewer injected"),
    ("hash_surrounded_by_space", "coordinator #tag reviewer", "coordinator #tag reviewer"),
    ("tab", "coordinator\tcode-reviewer", "coordinator\tcode-reviewer"),
    ("non_ascii", "coordinator:code-reviewér", "coordinator:code-reviewér"),
]


@pytest.mark.parametrize(
    ("label", "value", "expected"),
    _RECEIPT_ROUND_TRIP_CASES,
    ids=[c[0] for c in _RECEIPT_ROUND_TRIP_CASES],
)
def test_receipt_block_round_trips_through_the_gates_own_parser(
    label: str, value: str, expected: str
) -> None:
    """Suite-enforced version of the reviewer's hand-walk (coordinatorcode-
    reviewer findings 1+2): every case the reviewer traced by hand against
    ``schema_validate._parse_scalar``/``_strip_inline_comment``/
    ``_parse_yaml_lines``, now proven through ``parse_frontmatter`` -- the
    restricted loader the close-time gate actually reads with -- rather than
    asserted only via ``yaml.safe_load`` (full-spec PyYAML, not the reader in
    the loop). The two parsers happen to agree on all these inputs today;
    this test proves that against the real reader instead of assuming it.
    """
    doc = _splice_review_receipt(
        "---\nstatus: open\n---\n\n## Findings\n\n", "sid1", "agent1", value, "2026-08-27T00:00:00Z"
    )
    parsed = parse_frontmatter(doc)["frontmatter"]
    assert parsed["review_receipt"]["agent_type"] == expected


def test_splice_with_no_frontmatter_fence_returns_doc_unspliced_no_raise() -> None:
    doc_text_no_fence = "## Findings\n\nno frontmatter fence in this doc at all\n"
    result = _splice_review_receipt(
        doc_text_no_fence, "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T00:00:00Z"
    )
    assert result == doc_text_no_fence
    assert "review_receipt:" not in result


def test_splice_review_completion_parses_alongside_review_receipt() -> None:
    """AC1: the wrapper's output parses via ``parse_frontmatter`` with both
    ``review_receipt`` and ``review_completion`` as dicts, and the
    ``review_receipt`` block's bytes are identical before and after."""
    doc = _splice_review_receipt(
        "---\nstatus: open\n---\n\n## Findings\n\n", "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T00:00:00Z"
    )
    review_receipt_line = next(line for line in doc.split("\n") if line.strip() == "review_receipt:")
    before = doc

    result = _splice_review_completion(doc, "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T01:00:00Z")

    parsed = parse_frontmatter(result)["frontmatter"]
    assert isinstance(parsed["review_receipt"], dict)
    assert isinstance(parsed["review_completion"], dict)
    assert review_receipt_line in result
    # review_receipt block bytes unchanged: the same five lines survive verbatim.
    def _receipt_block_text(text: str) -> str:
        lines = text.split("\n")
        start = lines.index("review_receipt:")
        return "\n".join(lines[start : start + 5])

    assert _receipt_block_text(before) == _receipt_block_text(result)


def test_splice_review_completion_already_stamped_returns_unchanged() -> None:
    """Case (a): a doc whose frontmatter already carries a top-level
    ``review_completion:`` key is returned unchanged (`is`/`==`)."""
    doc = (
        "---\n"
        "status: open\n"
        "review_completion:\n"
        "  session_id: 'sid1'\n"
        "  agent_id: 'agent1'\n"
        "  agent_type: 'coordinator:code-reviewer'\n"
        "  stamped_at: '2026-08-27T00:00:00Z'\n"
        "---\n\n"
        "## Findings\n\n"
    )
    result = _splice_review_completion(doc, "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T01:00:00Z")
    assert result is doc
    assert result == doc


def test_splice_review_completion_mis_anchored_fence_returns_unchanged() -> None:
    """Case (b): the first ``---\\n\\n`` in doc_text is not the frontmatter's
    closing fence (it lands in the body) -- returned unchanged (`is`/`==`)."""
    doc = (
        "---\n"
        "status: open\n"
        "review_receipt:\n"
        "  session_id: 'sid1'\n"
        "---\n\n"
        "## Findings\n\n"
        "a rendered rule follows\n\n"
        "---\n\n"
        "more body\n"
    )
    # Sanity: this doc's first "---\n\n" IS the real frontmatter close (idx 0
    # case doesn't apply here) -- craft a doc where the closing fence itself
    # is NOT immediately followed by a blank line, so the first "---\n\n"
    # match in the string lands in the body instead.
    mis_anchored = (
        "---\n"
        "status: open\n"
        "review_receipt:\n"
        "  session_id: 'sid1'\n"
        "---\n"
        "## Findings\n\n"
        "a body section with its own fence follows\n\n"
        "---\n\n"
        "more body\n"
    )
    result = _splice_review_completion(mis_anchored, "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T01:00:00Z")
    assert result is mis_anchored
    assert result == mis_anchored
    assert "review_completion:" not in result


def test_splice_review_completion_no_frontmatter_fence_returns_doc_unspliced_no_raise() -> None:
    doc_text_no_fence = "## Findings\n\nno frontmatter fence in this doc at all\n"
    result = _splice_review_completion(
        doc_text_no_fence, "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T00:00:00Z"
    )
    assert result == doc_text_no_fence
    assert "review_completion:" not in result


@pytest.mark.parametrize(
    ("doc_type", "expected_sections"),
    [
        ("run-report", ["## Divergence from plan", "## Completion"]),
        ("review-findings", ["## Execution capability", "## Findings"]),
        ("assessment", ["## Questions"]),
        ("staff-eng-review", ["## Verdict", "## Rationale", "## Execution capability", "## Findings"]),
    ],
)
def test_type_argument_selects_expected_template_shape(
    git_repo: Path,
    policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    doc_type: str,
    expected_sections: list,
) -> None:
    session_id = f"sess-type-{doc_type}"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    exit_code = provision_main(
        ["--policy", str(policy_path), "--cwd", str(git_repo), "--type", doc_type]
    )
    captured = capsys.readouterr()
    assert exit_code == 0

    envelope = json.loads(captured.out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    text = doc_path.read_text(encoding="utf-8")

    for section in expected_sections:
        assert section in text
    # Every template inherits the universal Exit interview (c50cf8ac).
    assert "## Exit interview" in text
    assert "What did you have to work out that the brief could have told you?" in text
    # No new frontmatter fields -- same seven-field superset scaffold as run-report.
    assert "commits: []" in text
    assert "dispatch_feed:  # forward-declared, INERT until pcli-04 emitter" in text
    assert "  gate_kind: none" in text
    assert "divergence:\n  diverged: false" in text
    assert f"lead_session_id: {session_id}" in text


def test_staff_eng_review_emits_findings_last_so_the_extractor_scopes_correctly() -> None:
    """Section ORDER, not just presence — `## Findings` must come last.

    `append_integrator_dispositions._extract_findings_section` carves from
    `## Findings` to the exit-interview heading and deliberately does not stop
    at an intervening `## ` heading, so Verdict/Rationale emitted after Findings
    would be folded into the findings body — a reviewer writing only a verdict
    would then read as having filled in findings. Presence assertions alone
    cannot catch that; this one can.
    """
    text = _build_staff_eng_review_doc_text(
        "coordinator:staff-eng", "2026-08-10T00:00:00Z", "sess-order"
    )
    assert (
        text.index("## Verdict")
        < text.index("## Rationale")
        < text.index("## Findings")
        < text.index("## Exit interview")
    )


def test_review_findings_emits_execution_capability_before_findings() -> None:
    """`## Execution capability` must precede `## Findings` -- the same
    ordering hazard as staff-eng-review's Verdict/Rationale (C6, extending
    the review-trail-carries-execution-basis convention)."""
    text = _build_review_findings_doc_text(
        "coordinator:code-reviewer", "2026-08-11T00:00:00Z", "sess-order-rf"
    )
    assert text.index("## Execution capability") < text.index("## Findings")
    assert "none — this verdict rests on reading only" in text


def test_staff_eng_review_emits_execution_capability_before_findings() -> None:
    text = _build_staff_eng_review_doc_text(
        "coordinator:staff-eng", "2026-08-11T00:00:00Z", "sess-order-ser"
    )
    assert (
        text.index("## Verdict")
        < text.index("## Rationale")
        < text.index("## Execution capability")
        < text.index("## Findings")
    )
    assert "none — this verdict rests on reading only" in text


def test_run_report_emits_execution_capability_after_observations() -> None:
    text = _build_run_report_doc_text(
        "coordinator:executor", "2026-08-11T00:00:00Z", "sess-order-rr"
    )
    assert (
        text.index("## Observations")
        < text.index("## Execution capability")
        < text.index("## Divergence from plan")
    )
    assert "none — this verdict rests on reading only" in text


def test_run_report_legacy_shape_excludes_execution_capability() -> None:
    """The frozen legacy back-compat shape must NOT gain the new heading."""
    text = _build_run_report_legacy_doc_text(
        "coordinator:executor", "2026-08-11T00:00:00Z", "sess-legacy-untouched"
    )
    assert "## Execution capability" not in text


def test_run_report_emits_literal_run_report_heading_before_exit_interview() -> None:
    """run-report-citizenship obligation: the deliverable lands under a
    literal ``## Run Report`` heading, before ``## Exit interview``."""
    text = _build_run_report_doc_text(
        "coordinator:executor", "2026-08-11T00:00:00Z", "sess-run-report-heading"
    )
    assert text.index("## Completion") < text.index("## Run Report") < text.index(
        "## Exit interview"
    )


def test_run_report_templates_are_untouched_by_the_findings_convergence() -> None:
    """Negative-spec guard (inbound memo item 3, adopted): `## Observations` is
    right for a run report. The defect was never that run-report says
    Observations — only that reviewers could reach it by default."""
    for builder in (_build_run_report_doc_text, _build_run_report_legacy_doc_text):
        text = builder("coordinator:executor", "2026-08-10T00:00:00Z", "sess-untouched")
        assert "## Observations" in text
        assert "## Findings" not in text


def test_type_key_already_in_payload_wins_over_cli_default(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A payload that already stamps its own 'type' field keeps it -- the
    CLI --type default ('run-report') must not clobber it."""
    session_id = "sess-payload-type-wins"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        doc_type="assessment",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    exit_code = provision_main(["--policy", str(policy_path), "--cwd", str(git_repo)])
    captured = capsys.readouterr()
    assert exit_code == 0

    envelope = json.loads(captured.out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    text = doc_path.read_text(encoding="utf-8")
    assert "## Questions" in text
    assert "## Divergence from plan" not in text


def test_unknown_type_falls_back_to_run_report_template(
    git_repo: Path, policy_path: Path
) -> None:
    """A direct _provision() call (bypassing argparse's choices=) with an
    unrecognized 'type' value must fail open into the run-report template,
    never raise -- consistent with this module's fail-open posture."""
    session_id = "sess-unknown-type"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        doc_type="not-a-real-type",
    )
    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None

    doc_path = git_repo / report_sidecar
    text = doc_path.read_text(encoding="utf-8")
    assert "## Divergence from plan" in text
    assert "## Completion" in text


# ---------------------------------------------------------------------------
# C6: policy.report_type_map resolution at the cater_subagent_start ->
# _provision seam (no payload["type"] key at all -- the ordinary SubagentStart
# hook shape, distinct from provision-sidecar.py's CLI --type default and
# fan-out-dispatch.py's own explicit type).
# ---------------------------------------------------------------------------

def test_report_type_map_resolves_template_for_a_no_type_payload(
    git_repo: Path, tmp_path: Path
) -> None:
    """A reviewer-typed dispatch reaching `_provision` with no `type` key at
    all (the real cater_subagent_start.compose_catering shape) must resolve
    its template from `policy.report_type_map`, not fall through to the
    legacy run-report shape -- mirroring provision-sidecar.py's own
    resolution order (explicit type > report_type_map hit > no type key)."""
    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [REPORT_SIDECAR_TYPE],
        "report_type_map": {REPORT_SIDECAR_TYPE: "review-findings"},
    }
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(yaml.safe_dump(policy), encoding="utf-8")

    session_id = "sess-report-type-map"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None

    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Findings" in text
    assert "## Divergence from plan" not in text  # not the run-report shape


def test_explicit_payload_type_wins_over_report_type_map(
    git_repo: Path, tmp_path: Path
) -> None:
    """An explicit payload["type"] still wins over a report_type_map hit --
    resolution order is explicit type first, matching provision-sidecar.py."""
    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [REPORT_SIDECAR_TYPE],
        "report_type_map": {REPORT_SIDECAR_TYPE: "review-findings"},
    }
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(yaml.safe_dump(policy), encoding="utf-8")

    session_id = "sess-report-type-map-explicit-wins"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        doc_type="assessment",
    )
    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None

    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Questions" in text
    assert "## Findings" not in text


def test_report_type_map_miss_still_resolves_to_legacy_shape(
    git_repo: Path, policy_path: Path
) -> None:
    """`policy_path` fixture carries no `report_type_map` key at all (empty
    mapping) -- a lookup-miss RESOLVES to the existing no-type behavior
    (the frozen legacy run-report shape), it never declines the dispatch."""
    session_id = "sess-report-type-map-miss"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id=session_id
    )
    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None

    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Run notes" in text
    assert "## Findings" not in text


# ---------------------------------------------------------------------------
# Plan-derivable report_sidecar for the five plan-scoped-durable emitters
# (canonical spec § 2.7)
# ---------------------------------------------------------------------------

def test_plan_derivable_emitter_with_plan_path_routes_to_plan_sidecars(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    session_id = "sess-plan-derivable-1"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:prior-art-checker",
        session_id=session_id,
        plan_path="docs/plans/2026-07-24-some-plan.md",
        doc_type="assessment",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    assert envelope["report_sidecar"] == (
        ".coordinator-local/plan-sidecars/2026-07-24-some-plan.prior-art-check.md"
    )

    doc_path = git_repo / envelope["report_sidecar"]
    assert doc_path.is_file()
    assert doc_path.parent == git_repo / ".coordinator-local" / "plan-sidecars"
    text = doc_path.read_text(encoding="utf-8")
    assert "## Exit interview" in text
    assert "## Questions" in text  # assessment template


@pytest.mark.parametrize(
    ("agent_type", "lens"),
    sorted(_PLAN_DERIVABLE_LENS.items()),
)
def test_all_registered_emitters_resolve_expected_lens(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    agent_type: str,
    lens: str,
) -> None:
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=agent_type,
        session_id="sess-lens-matrix",
        plan_path="my-plan.md",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    assert envelope["report_sidecar"] == (
        f".coordinator-local/plan-sidecars/my-plan.{lens}.md"
    )


def test_docs_checker_without_plan_path_keeps_session_keyed_home(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """docs-checker's code-review dispatch shape carries no plan_path (D4
    split-brain reconciliation, canonical spec § 2.7) -- it must be
    completely unaffected by the plan-derivable leg."""
    session_id = "sess-docs-checker-code-review"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:docs-checker",
        session_id=session_id,
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    assert envelope["report_sidecar"] == _derived_path(session_id, "coordinator:docs-checker")


def test_reviewer_persona_with_plan_path_still_session_keyed(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A non-plan-derivable subagent_type must ignore plan_path entirely
    even if a caller mistakenly sends one -- only the named emitters
    are keyed off _PLAN_DERIVABLE_LENS."""
    session_id = "sess-persona-with-plan-path"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id=session_id,
        plan_path="docs/plans/irrelevant.md",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    assert envelope["report_sidecar"] == _derived_path(session_id, REPORT_SIDECAR_TYPE)


def test_plan_derivable_idempotent_reopen_preserves_content(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:plan-coverage-checker",
        session_id="sess-plan-idempotent",
        plan_path="docs/plans/idempotent-plan.md",
    )

    exit_code_1, out_1 = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_1 == 0
    path_1 = json.loads(out_1.splitlines()[0])["report_sidecar"]

    doc_path = git_repo / path_1
    modified_content = "---\nstatus: modified-by-test\n---\n\nEDITED CONTENT\n"
    doc_path.write_text(modified_content, encoding="utf-8")

    exit_code_2, out_2 = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_2 == 0
    path_2 = json.loads(out_2.splitlines()[0])["report_sidecar"]

    assert path_1 == path_2
    assert doc_path.read_text(encoding="utf-8") == modified_content

    plan_sidecars_root = git_repo / ".coordinator-local" / "plan-sidecars"
    assert list(plan_sidecars_root.glob("*.md")) == [doc_path]


def test_plan_path_traversal_stem_confined_single_segment(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:external-pattern-checker",
        session_id="sess-plan-traversal",
        plan_path="../../etc/passwd",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    emitted_path = envelope["report_sidecar"]
    assert emitted_path == ".coordinator-local/plan-sidecars/passwd.external-pattern.md"

    doc_path = git_repo / emitted_path
    plan_sidecars_root = git_repo / ".coordinator-local" / "plan-sidecars"
    assert doc_path.resolve().is_relative_to(plan_sidecars_root.resolve())


def test_plan_path_stem_sanitizes_to_empty_falls_back_to_session_keyed(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A plan_path whose stem sanitizes to a rejected segment (here,
    literally '..') fails open to the ordinary session-keyed path rather
    than dropping the sidecar."""
    session_id = "sess-plan-path-empty-stem"
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:docs-checker",
        session_id=session_id,
        plan_path="..",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    assert envelope["report_sidecar"] == _derived_path(session_id, "coordinator:docs-checker")


# ---------------------------------------------------------------------------
# plan-coverage-check lens-owned sidecar skeleton (docs/plans/2026-08-21-the-
# provisioner-writes-the-sidecar-skeleton.md, C1)
# ---------------------------------------------------------------------------

_CONTENT_ROOT, _DOE_PRESENT = content_root_and_present()


def _plan_coverage_checker_agent_path() -> Path:
    return Path(_CONTENT_ROOT) / "coordinator" / "agents" / "plan-coverage-checker.md"


def test_plan_coverage_check_skeleton_emits_ten_headings_and_the_counts_line() -> None:
    """AC1: the emitted bytes carry all ten mandated `### ` headings and the
    thirteen-bucket counts line.

    THIS ENGINE IS THE SOURCE OF TRUTH for these strings, and the assertion
    is deliberately against ``_PLAN_COVERAGE_CHECK_SKELETON`` rather than
    against coordinator-content-repo's ``coordinator/agents/plan-coverage-checker.md``.

    The first revision of this test read the headings live out of that agent
    file, on the reasoning that the consumer prompt stayed canonical and any
    DoE-side edit would surface here rather than drift. That reasoning was
    self-defeating: deleting those strings from the agent prompt IS the
    deliverable this chunk exists to enable (they are the ~1,500 B of recited
    template the whole change removes), so a guard reading them would have
    gone red the moment the trim landed, and keeping them to satisfy the
    guard would have cancelled the saving. The two were mutually exclusive.
    Caught by coordinator-content-repo-em on receipt of the emitted bytes, before either
    side trimmed anything.

    Ownership follows emission: the provisioner is now the component that
    actually writes these strings, so it holds them. The inverse direction is
    what still needs guarding -- see
    ``test_agent_prompt_does_not_re_add_the_emitted_skeleton`` below."""
    text = _build_plan_coverage_check_doc_text(
        "coordinator:plan-coverage-checker",
        "2026-08-21T00:00:00+00:00",
        lead_session_id="sess-ac1",
        plan_path="docs/plans/2026-08-21-example-plan.md",
    )

    headings = re.findall(r"^### .+$", _PLAN_COVERAGE_CHECK_SKELETON, flags=re.MULTILINE)
    assert len(headings) == 10, "the skeleton constant must carry exactly ten `### ` headings"
    for heading in headings:
        assert heading in text

    counts_line = next(
        line
        for line in _PLAN_COVERAGE_CHECK_SKELETON.splitlines()
        if line.startswith("**Missed:**")
    )
    assert counts_line in text
    assert counts_line.count("**") == 26, "thirteen labelled buckets, each bold-delimited"


@pytest.mark.pending_fix
def test_agent_prompt_does_not_re_add_the_emitted_skeleton() -> None:
    """The inverse of AC1, guarding the direction drift can now actually go.

    Once the provisioner emits the skeleton, the failure mode is no longer
    "the agent mistyped a heading" -- it is a future author re-adding the
    section skeleton to `plan-coverage-checker.md` on the reasonable-looking
    grounds that an agent should describe its own output shape. Both sides
    would then emit, and the two copies would diverge silently, which is
    exactly the DEGRADED-for-an-unwatched-heading failure this work removed.

    Asserts on `### ` HEADING LINES only, never substring presence: the
    agent's phase prose legitimately names these sections in running text
    (\"promote to explicit slate citation\", the Phase 4.5/4.6 references),
    and that prose is instruction which stays. Only a re-added heading is a
    defect.

    MARKED ``pending_fix`` DELIBERATELY, and this is not a broken test: it is
    red until coordinator-content-repo-em lands the trim this engine change exists to
    enable, which is their commit to make in their own repo on their own
    schedule (no cross-repo commit grant exists -- DR-127 retired it). Remove
    this marker once their trim lands; a green run before that means someone
    trimmed without telling us, which is itself worth knowing."""
    if not _DOE_PRESENT or not _plan_coverage_checker_agent_path().exists():
        pytest.skip(
            "sibling coordinator-content-repo checkout with coordinator/agents/plan-coverage-checker.md "
            "not found"
        )
    agent_text = _plan_coverage_checker_agent_path().read_text(encoding="utf-8")
    agent_headings = set(re.findall(r"^### .+$", agent_text, flags=re.MULTILINE))
    emitted_headings = set(
        re.findall(r"^### .+$", _PLAN_COVERAGE_CHECK_SKELETON, flags=re.MULTILINE)
    )

    both = sorted(agent_headings & emitted_headings)
    assert not both, (
        "plan-coverage-checker.md carries heading(s) the provisioner already emits: "
        f"{both} -- two emitters of the same skeleton diverge silently. Delete them "
        "from the prompt; the engine owns these strings now."
    )


def test_plan_coverage_check_frontmatter_lens_keys_appended_after_pinned() -> None:
    """AC2/AC3: the seven pinned `_frontmatter` keys are emitted unrenamed,
    unreordered, and undropped (asserted as an exact prefix match against
    `_frontmatter`'s own output -- never edited to produce this shape); the
    five lens-owned keys are appended strictly AFTER them, never inside or
    before; `status:` stays the pinned `open`, never `implemented`."""
    lead_session_id = "sess-ac2"
    spawned_at = "2026-08-21T12:34:56+00:00"
    agent_type = "coordinator:plan-coverage-checker"
    plan_path = "docs/plans/2026-08-21-example-plan.md"

    pinned = _frontmatter(agent_type, spawned_at, lead_session_id)
    pinned_prefix = pinned[: -len("---\n\n")]
    assert "status: open" in pinned_prefix

    text = _build_plan_coverage_check_doc_text(
        agent_type, spawned_at, lead_session_id=lead_session_id, plan_path=plan_path
    )

    assert text.startswith(pinned_prefix)
    lens_block, sep, _rest = text[len(pinned_prefix) :].partition("---\n\n")
    assert sep == "---\n\n"
    assert lens_block == (
        "title: Plan Coverage Check — 2026-08-21-example-plan\n"
        "created: 2026-08-21\n"
        "author: plan-coverage-checker\n"
        "kind: plan-coverage-check\n"
        f"plan: {plan_path}\n"
    )
    assert "status: implemented" not in text


def test_plan_coverage_checker_payload_type_is_overridden_by_lens(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """AC5: the exact probe from § Problem, re-run and asserted -- a
    plan-coverage-checker dispatch typed "review-findings" now yields the
    lens-owned skeleton, not the review-findings body. The payload key that
    resolves a foreground dispatch is `agent_type`, not `subagent_type`
    (`engine.resolve_effective_types`) -- a `subagent_type`-keyed payload
    resolves to empty and fails open to no sidecar at all, so this probe
    deliberately keys on `agent_type`."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:plan-coverage-checker",
        session_id="sess-ac5",
        plan_path="docs/plans/2026-08-21-ac5-plan.md",
        doc_type="review-findings",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    text = doc_path.read_text(encoding="utf-8")

    assert "## Plan Coverage Verification" in text
    assert "### Hook registration liveness (Phase 4.6, Lens 5)" in text
    assert "## Findings" not in text


@pytest.mark.parametrize(
    "agent_type",
    sorted(t for t in _PLAN_DERIVABLE_LENS if t != "coordinator:plan-coverage-checker"),
)
def test_other_plan_derivable_lenses_still_resolve_payload_type(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    agent_type: str,
) -> None:
    """AC4: the lens-wins rule is narrow by construction -- only a
    `_TEMPLATE_REGISTRY`-registered lens name overrides `payload["type"]`.
    None of the other four `_PLAN_DERIVABLE_LENS` entries are registered
    there, so each must still resolve its payload-supplied template
    untouched."""
    assert _PLAN_DERIVABLE_LENS[agent_type] not in _TEMPLATE_REGISTRY
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=agent_type,
        session_id="sess-ac4",
        plan_path="docs/plans/2026-08-21-ac4-plan.md",
        doc_type="assessment",
    )
    exit_code, out = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    doc_path = git_repo / envelope["report_sidecar"]
    text = doc_path.read_text(encoding="utf-8")
    assert "## Questions" in text
    assert "## Plan Coverage Verification" not in text


@pytest.mark.parametrize(
    "agent_type",
    sorted(t for t in _PLAN_DERIVABLE_LENS if t != "coordinator:plan-coverage-checker"),
)
def test_unregistered_lens_falls_back_to_report_type_map_when_payload_has_no_type(
    git_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    agent_type: str,
) -> None:
    """state/improvement-queue/2026-07-26-sidecar-provisioning-resolves-the-
    wrong-cc6c87e34c8d.yaml: the `else` leg of the plan-derivable branch used
    to stop at `payload.get("type") or None`, never falling back to
    `policy.report_type_map` the way the session-keyed leg already does (the
    C6 fix above). The ordinary SubagentStart hook path never sets
    `payload["type"]`, so a plan-scoped dispatch of one of the four
    unregistered lenses landed on the legacy run-report shape instead of its
    mapped template -- observed live 2026-07-26 on
    `coordinator:prior-art-checker`. This pins the fixed resolution order
    (explicit type > report_type_map hit > no type key) for that leg too."""
    assert _PLAN_DERIVABLE_LENS[agent_type] not in _TEMPLATE_REGISTRY
    policy_path = tmp_path / "subagent-sandbox-policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "report_sidecar": [agent_type],
                "report_type_map": {agent_type: "assessment"},
            }
        ),
        encoding="utf-8",
    )
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=agent_type,
        session_id="sess-plan-derivable-type-map-fallback",
        plan_path="docs/plans/2026-09-22-plan-derivable-type-map-fallback.md",
    )
    assert "type" not in payload

    report_sidecar = _provision(payload, str(policy_path), str(git_repo))
    assert report_sidecar is not None
    assert report_sidecar.startswith(".coordinator-local/plan-sidecars/")

    text = (git_repo / report_sidecar).read_text(encoding="utf-8")
    assert "## Questions" in text  # assessment template, from report_type_map
    assert "## Run notes" not in text  # not the legacy run-report shape
    assert "## Plan Coverage Verification" not in text


def test_plan_coverage_check_idempotent_reopen_never_clobbers_filled_body(
    git_repo: Path,
    plan_derivable_policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """AC7: a re-dispatch against the same (plan_stem, lens) still re-opens
    the existing plan-coverage-check sidecar and never clobbers a filled
    body -- the same idempotent-hit discipline every other plan-derivable
    lens gets, now exercised against the new lens-owned template itself."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type="coordinator:plan-coverage-checker",
        session_id="sess-ac7",
        plan_path="docs/plans/2026-08-21-ac7-plan.md",
    )

    exit_code_1, out_1 = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_1 == 0
    path_1 = json.loads(out_1.splitlines()[0])["report_sidecar"]

    doc_path = git_repo / path_1
    filled_content = doc_path.read_text(encoding="utf-8").replace(
        "**Verdict:** COMPLETE | INCOMPLETE | BLOCKED-SURFACE-TO-PM | SCOPE-MISMATCH | DEGRADED",
        "**Verdict:** COMPLETE",
    )
    doc_path.write_text(filled_content, encoding="utf-8")

    exit_code_2, out_2 = _run(payload, plan_derivable_policy_path, git_repo, monkeypatch, capsys)
    assert exit_code_2 == 0
    path_2 = json.loads(out_2.splitlines()[0])["report_sidecar"]

    assert path_1 == path_2
    assert doc_path.read_text(encoding="utf-8") == filled_content


# ---------------------------------------------------------------------------
# Header/filename agreement -- the frontmatter `agent_type:` stamp reads the
# same resolved label the filename and the eligibility test read
# ---------------------------------------------------------------------------

def test_header_agent_type_matches_filename_on_backpointer_only_leg(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Back-pointer-only eligibility: no `agent_type` on the payload at all.

    The filename has always carried the real type (it is built from
    `effective_label`); the header read the raw `agent_type` leg and so
    stamped an EMPTY value. Both now read the same label.
    """
    em_session_id = "em-session-header-backpointer"
    # Keyed by the CANONICAL id, never the raw one: `_canonical_agent_id`
    # rewrites `a<name>-<16hex>` through `<name>@session-<session_id[:8]>`
    # before the back-pointer directory is read (see
    # test_canonical_agent_id_adopts_named_form.py), so a raw-keyed fixture
    # resolves nothing and the leg under test never engages.
    _write_backpointer(
        git_repo,
        _canonical_agent_id(NAMED_AGENT_ID, em_session_id),
        em_session_id,
        REPORT_SIDECAR_TYPE,
    )
    payload = _payload(agent_id=NAMED_AGENT_ID, session_id=em_session_id)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    text = (git_repo / envelope["report_sidecar"]).read_text(encoding="utf-8")
    assert f"agent_type: {REPORT_SIDECAR_TYPE}\n" in text
    assert "agent_type: \n" not in text


def test_header_agent_type_prefers_resolved_type_over_a_masking_raw_label(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The live 2026-08-29 shape: a RESUMED agent, whose payload `agent_type`
    the harness reports as `general-purpose` while the back-pointer row still
    holds the type it was actually dispatched as. The header used to claim the
    masking label -- on the one field a consumer filters by -- while the
    filename beside it recorded the truth."""
    em_session_id = "em-session-header-resumed"
    _write_backpointer(
        git_repo,
        _canonical_agent_id(NAMED_AGENT_ID, em_session_id),
        em_session_id,
        REPORT_SIDECAR_TYPE,
    )
    payload = _payload(
        agent_id=NAMED_AGENT_ID, agent_type="general-purpose", session_id=em_session_id
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    # Derived-key path shape (`<label>.<canonical agent_id>.md`), not the nonce
    # shape `_EMIT_RE` describes -- a resolvable agent_id takes the
    # deterministic branch. Asserted here because the filename is the half of
    # this pair that was ALREADY right; the point of the test is that the
    # header no longer disagrees with it.
    leaf = envelope["report_sidecar"].split("/")[-1]
    assert leaf.startswith(_sanitize_expected(REPORT_SIDECAR_TYPE) + ".")

    text = (git_repo / envelope["report_sidecar"]).read_text(encoding="utf-8")
    assert f"agent_type: {REPORT_SIDECAR_TYPE}\n" in text
    assert "agent_type: general-purpose\n" not in text


def test_header_agent_type_is_the_raw_label_verbatim_when_it_is_what_qualified(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Negative spec, and the reason this can never cost a workflow-spawned
    agent its only identity: with no back-pointer row to resolve through, the
    payload `agent_type` is both what made the spawn eligible and what gets
    stamped -- byte-identical to the pre-change behaviour."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID,
        agent_type=REPORT_SIDECAR_TYPE,
        session_id="sess-header-verbatim",
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)

    assert exit_code == 0
    envelope = json.loads(out.splitlines()[0])
    text = (git_repo / envelope["report_sidecar"]).read_text(encoding="utf-8")
    assert f"agent_type: {REPORT_SIDECAR_TYPE}\n" in text


# ---------------------------------------------------------------------------
# Continuity across a session-id change -- the sidecar follows the AGENT, not
# the session id the agent happened to be spawned under
# ---------------------------------------------------------------------------

def test_sidecar_is_adopted_when_the_session_id_changes_under_a_live_agent(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The live 2026-08-29 defect: `/clear` mints a fresh session id without
    ending the process, so a subagent that outlives one re-fires SubagentStart
    under a new session id. It used to miss the FileExistsError branch and get
    a second, EMPTY sidecar while its populated one was orphaned under the old
    id."""
    first = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-before-clear"
    )
    exit_code, out = _run(first, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    original = json.loads(out.splitlines()[0])["report_sidecar"]

    # The agent does its work.
    doc = git_repo / original
    doc.write_text(doc.read_text(encoding="utf-8") + "the findings\n", encoding="utf-8")

    # Same agent, same process, new session id.
    second = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-after-clear"
    )
    exit_code, out = _run(second, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    resumed = json.loads(out.splitlines()[0])["report_sidecar"]

    assert resumed == original, "the resumed spawn must be handed its own sidecar back"
    assert "the findings" in (git_repo / resumed).read_text(encoding="utf-8")
    # And no empty second sidecar -- not even an empty session directory for it.
    assert not (
        git_repo / ".coordinator-local" / "subagent-share" / "sess-after-clear"
    ).exists()


def test_a_different_agent_under_the_same_session_never_adopts(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Adoption is keyed on the agent, so a second, genuinely different agent
    gets its own sidecar rather than being handed the first one's."""
    other_agent_id = "fedcba9876543210"
    first = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-two-agents"
    )
    _, out = _run(first, policy_path, git_repo, monkeypatch, capsys)
    first_path = json.loads(out.splitlines()[0])["report_sidecar"]

    second = _payload(
        agent_id=other_agent_id, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-two-agents"
    )
    _, out = _run(second, policy_path, git_repo, monkeypatch, capsys)
    second_path = json.loads(out.splitlines()[0])["report_sidecar"]

    assert first_path != second_path
    assert (git_repo / first_path).is_file()
    assert (git_repo / second_path).is_file()


def test_a_pointer_naming_a_reaped_sidecar_provisions_fresh(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The reaper is entitled to have swept the file the pointer names. A
    pointer to nothing must cost a wasted read, never the sidecar."""
    first = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-before-reap"
    )
    _, out = _run(first, policy_path, git_repo, monkeypatch, capsys)
    original = json.loads(out.splitlines()[0])["report_sidecar"]
    (git_repo / original).unlink()

    second = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-after-reap"
    )
    exit_code, out = _run(second, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    fresh = json.loads(out.splitlines()[0])["report_sidecar"]
    assert fresh != original
    assert (git_repo / fresh).is_file()


@pytest.mark.parametrize(
    "hostile",
    [
        "../../../../etc/passwd",
        # Live root deliberately: on the OLD root this would be discarded
        # for being foreign as well as for traversing, and would stop
        # isolating the `..` component as the reason.
        ".coordinator-local/subagent-share/../../../etc/passwd",
        "/etc/passwd",
        "docs/plans/not-a-sidecar.md",
        "",
    ],
)
def test_a_hostile_pointer_value_is_never_followed(
    hostile: str,
    git_repo: Path,
    policy_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The pointer file is the only input to this module that is neither the
    policy nor the spawn payload, so it is read as untrusted: anything not
    under the sidecar share root, or carrying a `..` component, is discarded
    rather than followed."""
    pointer = _sidecar_pointer_path(str(git_repo), BARE_HEX_AGENT_ID)
    assert pointer is not None
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(hostile + "\n", encoding="utf-8")

    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-hostile-ptr"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    emitted = json.loads(out.splitlines()[0])["report_sidecar"]
    assert emitted.startswith(".coordinator-local/subagent-share/sess-hostile-ptr/")
    assert (git_repo / emitted).is_file()


def test_pointer_is_keyed_on_the_raw_agent_id_not_the_canonical_one(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The whole point of the index. `_canonical_agent_id`'s named-teammate leg
    returns `build_canonical_agent_id(name, session_id[:8])`, so the canonical
    id has the session id baked into it and moves in exact lockstep with the
    instability the index exists to survive. Keyed on the raw id, one pointer
    serves the same agent across the change."""
    em_session_id = "em-session-raw-key-1"
    canonical = _canonical_agent_id(NAMED_AGENT_ID, em_session_id)
    assert canonical != NAMED_AGENT_ID, "fixture must exercise the named leg"

    _write_backpointer(git_repo, canonical, em_session_id, REPORT_SIDECAR_TYPE)
    _, out = _run(
        _payload(agent_id=NAMED_AGENT_ID, session_id=em_session_id),
        policy_path,
        git_repo,
        monkeypatch,
        capsys,
    )
    emitted = json.loads(out.splitlines()[0])["report_sidecar"]

    raw_pointer = _sidecar_pointer_path(str(git_repo), NAMED_AGENT_ID)
    assert raw_pointer is not None and raw_pointer.is_file()
    assert raw_pointer.read_text(encoding="utf-8").strip() == emitted

    canonical_pointer = _sidecar_pointer_path(str(git_repo), canonical)
    assert canonical_pointer is not None and not canonical_pointer.exists()


def test_the_pointer_index_is_untracked_and_outside_the_reaped_tree(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The index is a rebuildable cache, not a record. It lives under
    `.coordinator-local/coordinator-sessions/` beside the `.agents/` back-pointer chain, so
    it adds no commit churn and never enters the tree
    `reap-stale-subagent-sidecars.py` sweeps."""
    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=REPORT_SIDECAR_TYPE, session_id="sess-index-home"
    )
    _run(payload, policy_path, git_repo, monkeypatch, capsys)

    pointer = _sidecar_pointer_path(str(git_repo), BARE_HEX_AGENT_ID)
    assert pointer is not None and pointer.is_file()
    # Namespaced by producer: the deleted per-package provisioner module used to
    # write the same agent a sidecar with a different leaf suffix, and a
    # shared flat key would have handed one producer's spawn the other's
    # document -- kept namespaced by producer rather than flattened now that
    # `provision_report` is the sole producer, so a future re-introduction of
    # a second producer does not silently collide.
    assert (
        pointer.parent
        == hub_for_common(git_repo / ".git") / ".agent-sidecars" / "report"
    )
    assert not (
        git_repo / ".coordinator-local" / "subagent-share" / ".agent-sidecars"
    ).exists()


# ---------------------------------------------------------------------------
# Eligibility recovery -- a named teammate whose back-pointer moved out from
# under it is not ineligible, it is unrecognizable
# ---------------------------------------------------------------------------

def test_named_teammate_recovers_its_sidecar_when_the_backpointer_key_moves(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The quieter half of the defect. `.agents/<canonical_id>/` is keyed by
    `<name>@session-<session_id[:8]>`, so a session-id change moves the key and
    the back-pointer lookup misses. A dispatch admitted to `report_sidecar`
    through that leg ALONE then fails eligibility outright -- not a second
    empty sidecar, but no sidecar and no emitted path at all."""
    # The short session is `session_id[:8]`, so the two fixtures must differ
    # inside those 8 characters -- real session ids are UUIDs and do.
    first_session = "aaaaaaaa-1111-4000-8000-before00cafe"
    _write_backpointer(
        git_repo,
        _canonical_agent_id(NAMED_AGENT_ID, first_session),
        first_session,
        REPORT_SIDECAR_TYPE,
    )
    _, out = _run(
        _payload(agent_id=NAMED_AGENT_ID, session_id=first_session),
        policy_path,
        git_repo,
        monkeypatch,
        capsys,
    )
    original = json.loads(out.splitlines()[0])["report_sidecar"]
    doc = git_repo / original
    doc.write_text(doc.read_text(encoding="utf-8") + "the findings\n", encoding="utf-8")

    # Same teammate, same process, new session id -- and NO back-pointer under
    # the new canonical key, exactly as the live shape leaves it.
    second_session = "bbbbbbbb-2222-4000-8000-after00cafe"
    assert _canonical_agent_id(NAMED_AGENT_ID, second_session) != _canonical_agent_id(
        NAMED_AGENT_ID, first_session
    )
    exit_code, out = _run(
        _payload(agent_id=NAMED_AGENT_ID, session_id=second_session),
        policy_path,
        git_repo,
        monkeypatch,
        capsys,
    )

    assert exit_code == 0
    lines = out.splitlines()
    assert len(lines) == 1, "the resumed teammate must still be handed a sidecar"
    assert json.loads(lines[0])["report_sidecar"] == original
    assert "the findings" in (git_repo / original).read_text(encoding="utf-8")


def test_recovery_never_invents_eligibility_for_an_agent_that_never_had_it(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A pointer is only ever written AFTER the policy admitted a spawn, so
    recovery reads one as proof of past eligibility. With no pointer there is
    no proof, and an ineligible named teammate stays ineligible."""
    payload = _payload(
        agent_id=NAMED_AGENT_ID, agent_type=INELIGIBLE_TYPE, session_id="em-session-never-eligible"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    assert out == ""


def test_recovery_does_not_fire_for_an_unnamed_agent(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Gated to the population that can actually suffer this. The bare-hex leg
    of `resolve_subagent_identity` ignores `session_id` entirely, so an unnamed
    agent's canonical id never moves and its back-pointer never misses for this
    reason -- an ineligible bare-hex spawn must stay a plain miss even with a
    pointer sitting there from an earlier eligible life."""
    pointer = _sidecar_pointer_path(str(git_repo), BARE_HEX_AGENT_ID)
    assert pointer is not None
    pointer.parent.mkdir(parents=True, exist_ok=True)
    stale = ".coordinator-local/subagent-share/old-session/coordinatorcode-reviewer.abc.md"
    (git_repo / stale).parent.mkdir(parents=True, exist_ok=True)
    (git_repo / stale).write_text("prior life\n", encoding="utf-8")
    pointer.write_text(stale + "\n", encoding="utf-8")

    payload = _payload(
        agent_id=BARE_HEX_AGENT_ID, agent_type=INELIGIBLE_TYPE, session_id="sess-unnamed-ineligible"
    )
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    assert out == ""


def test_recovery_does_not_fire_when_the_backpointer_still_resolves(
    git_repo: Path, policy_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """`subagent_type` non-empty means eligibility resolved normally and there
    is nothing to recover -- the ordinary ineligible-named-teammate case must
    still be a plain miss, and must not read the index at all."""
    em_session_id = "em-session-resolves-fine"
    _write_backpointer(
        git_repo,
        _canonical_agent_id(NAMED_AGENT_ID, em_session_id),
        em_session_id,
        INELIGIBLE_TYPE,
    )
    payload = _payload(agent_id=NAMED_AGENT_ID, session_id=em_session_id)
    exit_code, out = _run(payload, policy_path, git_repo, monkeypatch, capsys)
    assert exit_code == 0
    assert out == ""
