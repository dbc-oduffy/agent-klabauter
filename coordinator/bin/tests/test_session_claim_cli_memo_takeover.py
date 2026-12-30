"""session-claim-cli take-over-claim memo: dispatch to fleet_memo_claim.take_over, grant and refusal exits."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import types
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("_claim_path_never_reaches_real_origin")]

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "session_claim_cli_memo_takeover", str(_BIN_DIR / "session-claim-cli.py")
    )
    spec = importlib.util.spec_from_loader("session_claim_cli_memo_takeover", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


_cli = _load_cli_module()


def _install(monkeypatch, *, fleet_take_over, sid="sess-new"):
    from coordinator_core.session import fleet_memo_claim as real

    calls = []

    def _take_over(basename, repo_root, session_id, justification):
        calls.append((basename, repo_root, session_id, justification))
        return fleet_take_over(basename, repo_root, session_id, justification)

    fleet = types.SimpleNamespace(take_over=_take_over, refusal_text=real.refusal_text)
    core = types.SimpleNamespace(resolve_session_id=lambda cwd=None: sid)
    monkeypatch.setattr(_cli, "_import_fleet_memo_claim", lambda: fleet)
    monkeypatch.setattr(_cli, "_import_session_core", lambda: core)
    plan_calls = []
    claims = types.SimpleNamespace(
        take_over_claim=lambda *a, **k: plan_calls.append(a) or True,
        take_over_handoff_claim=lambda *a, **k: plan_calls.append(a) or True,
    )
    monkeypatch.setattr(_cli, "_import_module", lambda: claims)
    return calls, plan_calls


def _claim(**kw):
    from coordinator_core.session.fleet_memo_claim import FleetClaim

    return FleetClaim(**kw)


_ARGV = ["take-over-claim", "memo", "m.md", "--justification", "holder died", "/repo"]


def test_dead_holder_granted_exit_0(monkeypatch):
    calls, plan_calls = _install(
        monkeypatch,
        fleet_take_over=lambda *a: _claim(admitted=True, holder_sid="sess-new", holder_box="boxA", claim_sha="abc"),
    )
    assert _cli.main(list(_ARGV)) == 0
    assert calls == [("m.md", "/repo", "sess-new", "holder died")]
    assert plan_calls == []


def test_live_or_recency_only_holder_refused_exit_1_naming_holder(monkeypatch, capsys):
    _install(
        monkeypatch,
        fleet_take_over=lambda *a: _claim(
            admitted=False,
            holder_sid="sess-old",
            holder_box="boxA",
            claim_sha="deadbeef",
            reason="no positive host-gone witness for the holder; recency alone never grants a takeover",
        ),
    )
    assert _cli.main(list(_ARGV)) == 1
    err = capsys.readouterr().err
    assert "sess-old" in err and "boxA" in err and "deadbeef" in err and "recency alone" in err


def test_far_box_holder_refused_naming_box(monkeypatch, capsys):
    _install(
        monkeypatch,
        fleet_take_over=lambda *a: _claim(
            admitted=False,
            holder_sid="sess-old",
            holder_box="boxFar",
            claim_sha="f00",
            reason="holder is on box boxFar; run the takeover on that box",
        ),
    )
    assert _cli.main(list(_ARGV)) == 1
    assert "boxFar" in capsys.readouterr().err


def test_empty_justification_refused_without_calling_take_over(monkeypatch):
    calls, _ = _install(monkeypatch, fleet_take_over=lambda *a: _claim(admitted=True))
    assert _cli.main(["take-over-claim", "memo", "m.md", "--justification", "  ", "/repo"]) == 1
    assert _cli.main(["take-over-claim", "memo", "m.md", "/repo"]) == 1
    assert calls == []


def test_unresolvable_session_id_refused(monkeypatch):
    calls, _ = _install(monkeypatch, fleet_take_over=lambda *a: _claim(admitted=True), sid="")
    assert _cli.main(list(_ARGV)) == 1
    assert calls == []


def test_other_class_token_still_usage_error(monkeypatch, capsys):
    _install(monkeypatch, fleet_take_over=lambda *a: _claim(admitted=True))
    assert _cli.main(["take-over-claim", "bogus", "m.md", "--justification", "x"]) != 0
    assert "memo" in capsys.readouterr().err


def test_plan_token_still_dispatches_to_plan_verb(monkeypatch):
    calls, plan_calls = _install(monkeypatch, fleet_take_over=lambda *a: _claim(admitted=True))
    assert _cli.main(["take-over-claim", "plan", "p.md", "--justification", "x"]) == 0
    assert len(plan_calls) == 1
    assert calls == []


_GIT_FLAGS = ("-c", "user.name=t", "-c", "user.email=t@localhost")


def _git(cwd, *args):
    return git_setup.run(
        ["git", *_GIT_FLAGS, *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def local_remote(tmp_path):
    """A clone whose only remote is a local bare repo under tmp_path."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q")
    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "-q")
    _git(clone, "commit", "--allow-empty", "-q", "-m", "seed")
    _git(clone, "remote", "add", "origin", str(bare))
    return clone, bare, tmp_path


def test_guard_trips_on_a_non_fixture_remote(tmp_path):
    from coordinator_core.session import fleet_memo_claim as fleet

    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", "https://example.invalid/x.git")
    with pytest.raises(AssertionError, match="non-fixture remote"):
        fleet._ls_remote("origin", fleet.ref_name("m.md"), repo)


def _real_fleet_with_homes(monkeypatch, tmp_path, *, host_gone):
    """The real fleet module behind the CLI seam, box identity pinned to a tmp home, host liveness stubbed."""
    from coordinator_core.session import external_registry
    from coordinator_core.session import fleet_memo_claim as real

    home = tmp_path / "home-here"
    home.mkdir()
    fleet = types.SimpleNamespace(
        take_over=lambda b, r, s, j: real.take_over(b, r, s, j, box_home=home),
        refusal_text=real.refusal_text,
    )
    monkeypatch.setattr(_cli, "_import_fleet_memo_claim", lambda: fleet)
    monkeypatch.setattr(_cli, "_import_session_core", lambda: types.SimpleNamespace(resolve_session_id=lambda cwd=None: "sess-new"))
    monkeypatch.setattr(external_registry, "host_gone", lambda sid: host_gone)
    return real, home


def _ref_oid(bare, ref):
    return _git(bare, "rev-parse", ref)


def test_e2e_same_box_dead_holder_taken_over_against_local_bare_remote(monkeypatch, local_remote):
    clone, bare, tmp_path = local_remote
    real, home = _real_fleet_with_homes(monkeypatch, tmp_path, host_gone=True)
    held = real.acquire("m.md", clone, "sess-old", box_home=home)
    assert held.admitted and held.created
    ref = real.ref_name("m.md")
    assert _ref_oid(bare, ref) == held.claim_sha
    assert _cli.main(["take-over-claim", "memo", "m.md", "--justification", "holder died", str(clone)]) == 0
    assert real.read_holder("m.md", clone).holder_sid == "sess-new"
    assert _ref_oid(bare, ref) != held.claim_sha


def test_e2e_live_holder_refused_and_ref_unchanged(monkeypatch, local_remote, capsys):
    clone, bare, tmp_path = local_remote
    real, home = _real_fleet_with_homes(monkeypatch, tmp_path, host_gone=False)
    held = real.acquire("m.md", clone, "sess-old", box_home=home)
    assert _cli.main(["take-over-claim", "memo", "m.md", "--justification", "x", str(clone)]) == 1
    err = capsys.readouterr().err
    assert "sess-old" in err and held.claim_sha in err and "recency alone" in err
    assert _ref_oid(bare, real.ref_name("m.md")) == held.claim_sha


def test_e2e_far_box_holder_refused_naming_box(monkeypatch, local_remote, capsys):
    clone, bare, tmp_path = local_remote
    real, home = _real_fleet_with_homes(monkeypatch, tmp_path, host_gone=True)
    far_home = tmp_path / "home-far"
    far_home.mkdir()
    held = real.acquire("m.md", clone, "sess-old", box_home=far_home)
    assert held.holder_box
    assert _cli.main(["take-over-claim", "memo", "m.md", "--justification", "x", str(clone)]) == 1
    err = capsys.readouterr().err
    assert held.holder_box in err and "run the takeover on that box" in err
    assert _ref_oid(bare, real.ref_name("m.md")) == held.claim_sha
