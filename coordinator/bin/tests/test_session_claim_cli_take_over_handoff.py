"""session-claim-cli take-over-claim handoff: dispatch, usage and exit codes."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("_claim_path_never_reaches_real_origin")]

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "session_claim_cli_handoff_takeover", str(_BIN_DIR / "session-claim-cli.py")
    )
    spec = importlib.util.spec_from_loader("session_claim_cli_handoff_takeover", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


_cli = _load_cli_module()


class _StubClaims:
    def __init__(self, *, handoff=None, plan=None):
        self.take_over_handoff_claim = handoff or (lambda *a, **k: True)
        self.take_over_claim = plan or (lambda *a, **k: True)


@pytest.fixture
def stub(monkeypatch):
    def _install(claims):
        monkeypatch.setattr(_cli, "_import_module", lambda: claims)

    return _install


def test_handoff_true_exits_0(stub):
    stub(_StubClaims(handoff=lambda *a, **k: True))
    assert _cli.main(["take-over-claim", "handoff", "h.md", "--justification", "PM ordered"]) == 0


def test_handoff_false_exits_1(stub):
    stub(_StubClaims(handoff=lambda *a, **k: False))
    assert _cli.main(["take-over-claim", "handoff", "h.md", "--justification", "PM ordered"]) == 1


def test_handoff_dispatches_to_handoff_verb_not_plan_verb(stub):
    handoff_calls, plan_calls = [], []
    stub(
        _StubClaims(
            handoff=lambda *a, **k: handoff_calls.append(a) or True,
            plan=lambda *a, **k: plan_calls.append(a) or True,
        )
    )
    rc = _cli.main(
        ["take-over-claim", "handoff", "h.md", "--justification", "PM ordered", "/some/repo"]
    )
    assert rc == 0
    assert handoff_calls == [("h.md", "PM ordered", "/some/repo")]
    assert plan_calls == []


def test_plan_still_dispatches_to_plan_verb(stub):
    handoff_calls, plan_calls = [], []
    stub(
        _StubClaims(
            handoff=lambda *a, **k: handoff_calls.append(a) or True,
            plan=lambda *a, **k: plan_calls.append(a) or True,
        )
    )
    assert _cli.main(["take-over-claim", "plan", "p", "--justification", "why"]) == 0
    assert plan_calls == [("p", "why", "")]
    assert handoff_calls == []


@pytest.mark.parametrize("token", ["row", "artifact"])
def test_other_class_is_usage_error_and_imports_nothing(monkeypatch, token):
    def _boom():
        raise AssertionError("take-over-claim must not import claims for an unsupported class")

    monkeypatch.setattr(_cli, "_import_module", _boom)
    assert _cli.main(["take-over-claim", token, "x", "--justification", "y"]) == 2


def test_memo_class_against_a_local_bare_remote_lands_its_claim_ref_only_on_the_local_bare_remote(monkeypatch, tmp_path):
    import subprocess
    import types

    from coordinator_core.session import fleet_memo_claim as real

    flags = ["-c", "user.name=t", "-c", "user.email=t@localhost"]

    def git(cwd, *args):
        git_setup.run(
            ["git", *flags, *args], cwd=str(cwd), check=True, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "--bare", "-q")
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q")
    git(clone, "commit", "--allow-empty", "-q", "-m", "seed")
    git(clone, "remote", "add", "origin", str(bare))
    monkeypatch.setattr(_cli, "_import_session_core", lambda: types.SimpleNamespace(resolve_session_id=lambda cwd=None: "sess-new"))
    monkeypatch.setattr(_cli, "_import_fleet_memo_claim", lambda: real)
    assert _cli.main(["take-over-claim", "memo", "x.md", "--justification", "y", str(clone)]) == 0
    refs = subprocess.run(
        ["git", "ls-remote", str(bare), real.ref_name("x.md")], capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    assert real.ref_name("x.md") in refs


def test_handoff_missing_justification_value_exits_2(stub):
    stub(_StubClaims())
    assert _cli.main(["take-over-claim", "handoff", "h.md", "--justification"]) == 2


def test_handoff_missing_basename_exits_2(stub):
    stub(_StubClaims())
    assert _cli.main(["take-over-claim", "handoff", "--justification", "why"]) == 2


def test_handoff_without_justification_reaches_verb_with_empty_string(stub):
    calls = []
    stub(_StubClaims(handoff=lambda *a, **k: calls.append(a) or False))
    assert _cli.main(["take-over-claim", "handoff", "h.md"]) == 1
    assert calls == [("h.md", "", "")]
