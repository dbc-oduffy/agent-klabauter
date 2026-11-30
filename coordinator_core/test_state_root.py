
from __future__ import annotations

import json
import os

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core import state_root as sr
from coordinator_core.artifact_subject import Subject
from coordinator_core.meta_repo_identity import MetaRepoResolutionError

_DOE = "/repos/coordinator-content-repo"
_AGENT_KLABAUTER = "/repos/agent-klabauter"
_SIBLING = "/repos/some-sibling"


def _state(root: str) -> str:
    return os.path.join(root, "state")


@pytest.fixture
def stub_peers(monkeypatch: pytest.MonkeyPatch):
    """Default happy-path stubs for all four composed peers; each test overrides
    only what it needs.

    ``coordinator_engine_root_with_class`` is stubbed to the
    RESOLUTION_LIVE_WORKING_TREE class by default — the overwhelming common
    case, and the class this module must remain byte-identical for.
    ``print_map`` now also routes through ``coordinator_engine_root_with_class``
    (Gap 1, review-integrator 2026-08-12) rather than the class-less
    ``coordinator_engine_root`` — the latter is stubbed too since it is
    still used elsewhere in this module (``_doe_state``/``_agent_klabauter_state``
    peers), even though ``print_map`` no longer calls it.
    """
    monkeypatch.setattr(sr, "_content_repo_root", lambda: _DOE)
    monkeypatch.setattr(sr, "coordinator_engine_root", lambda: _AGENT_KLABAUTER)
    monkeypatch.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (_AGENT_KLABAUTER, "live-working-tree"),
    )
    monkeypatch.setattr(sr, "classify", lambda _p: Subject.DOCTRINE)
    monkeypatch.setattr(sr, "is_meta_repo", lambda _g: False)
    monkeypatch.setattr(sr, "_resolve_git_root", lambda: _SIBLING)
    monkeypatch.setattr(sr, "published_engine_mirror_path", lambda: None)
    monkeypatch.setattr(sr, "_live_engine_source_root", lambda _refused: None)
    return monkeypatch


def test_rule1_doctrine_routes_to_doe_state(stub_peers) -> None:
    assert sr.coordinator_state_root(central=True, subject="doctrine") == _state(_DOE)


def test_rule1_doctrine_fail_loud_no_agent_klabauter_fallback(stub_peers) -> None:
    stub_peers.setattr(sr, "_content_repo_root", lambda: None)
    with pytest.raises(sr.StateRootError) as exc:
        sr.coordinator_state_root(central=True, subject="doctrine")
    assert "content_root" in str(exc.value)
    assert _AGENT_KLABAUTER not in str(exc.value)


def test_rule2_engine_routes_to_agent_klabauter_state(stub_peers) -> None:
    assert sr.coordinator_state_root(central=True, subject="engine") == _state(_AGENT_KLABAUTER)


def test_rule2_engine_fail_loud_when_agent_klabauter_unresolvable(stub_peers) -> None:
    def _boom():
        raise RuntimeError("cannot resolve AGENT_KLABAUTER_ROOT")

    stub_peers.setattr(sr, "coordinator_engine_root_with_class", _boom)
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root(central=True, subject="engine")


# --- Published-mirror guard: RESOLUTION_RESOLVED_ENGINE must never become
# --- a state parent (the defect under test in this dispatch) ---------------


def test_rule2_engine_fail_loud_when_resolved_engine_is_published_mirror(stub_peers) -> None:
    _PUBLISHED_MIRROR = "/repos/agent-klabauter"
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (_PUBLISHED_MIRROR, "resolved-engine"),
    )
    with pytest.raises(sr.StateRootError) as exc:
        sr.coordinator_state_root(central=True, subject="engine")
    assert _PUBLISHED_MIRROR in str(exc.value)
    assert not str(exc.value).startswith(_state(_PUBLISHED_MIRROR))


_LIVE_TREE = "/repos/agent-klabauter-live"

_REAL_LIVE_ENGINE_SOURCE_ROOT = sr._live_engine_source_root


def test_resolved_engine_falls_back_to_registered_live_tree(stub_peers) -> None:
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: ("/repos/agent-klabauter", "resolved-engine"),
    )
    stub_peers.setattr(sr, "_live_engine_source_root", lambda _refused: _LIVE_TREE)
    assert sr.coordinator_state_root(central=True) == _state(_LIVE_TREE)
    assert (
        sr.coordinator_state_root(central=True, subject="engine")
        == _state(_LIVE_TREE)
    )


def test_live_tree_fallback_prefers_transform_proof_key(stub_peers) -> None:
    stub_peers.setattr(sr, "engine_source_root", lambda: _LIVE_TREE)
    stub_peers.setattr(sr, "is_published_engine_mirror", lambda _r: False)
    assert _REAL_LIVE_ENGINE_SOURCE_ROOT("/repos/agent-klabauter") == _LIVE_TREE


def test_live_tree_fallback_refuses_a_mirror_valued_registry_key(stub_peers) -> None:
    mirror = "/repos/agent-klabauter"
    stub_peers.setattr(sr, "engine_source_root", lambda: None)
    stub_peers.setattr(sr, "is_published_engine_mirror", lambda r: r == mirror)
    import coordinator_core.machine_resolver as mr

    stub_peers.setattr(mr, "registry_get", lambda _k: mirror)
    assert _REAL_LIVE_ENGINE_SOURCE_ROOT(mirror) is None


def test_rule4_fail_loud_when_resolved_engine_is_published_mirror(stub_peers) -> None:
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: ("/repos/agent-klabauter", "resolved-engine"),
    )
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root(central=True)


def test_rule5_meta_repo_fail_loud_when_resolved_engine_is_published_mirror(
    stub_peers,
) -> None:
    stub_peers.setattr(sr, "_resolve_git_root", lambda: "/home/user/.claude")
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: True)
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: ("/repos/agent-klabauter", "resolved-engine"),
    )
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root()


def test_rule2_engine_live_working_tree_unchanged(stub_peers) -> None:
    # RESOLUTION_LIVE_WORKING_TREE (the default stub_peers class) resolves
    # exactly as before -- no regression for the common case.
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (_AGENT_KLABAUTER, "live-working-tree"),
    )
    assert sr.coordinator_state_root(central=True, subject="engine") == _state(_AGENT_KLABAUTER)


def test_rule3_artifact_doctrine_routes_to_doe(stub_peers) -> None:
    stub_peers.setattr(sr, "classify", lambda _p: Subject.DOCTRINE)
    assert (
        sr.coordinator_state_root(central=True, artifact="docs/wiki/foo.md")
        == _state(_DOE)
    )


def test_rule3_artifact_engine_routes_to_agent_klabauter(stub_peers) -> None:
    stub_peers.setattr(sr, "classify", lambda _p: Subject.ENGINE)
    assert (
        sr.coordinator_state_root(central=True, artifact="coordinator_core/x.py")
        == _state(_AGENT_KLABAUTER)
    )


def test_rule3_artifact_cross_cutting_fail_loud(stub_peers) -> None:
    stub_peers.setattr(sr, "classify", lambda _p: Subject.CROSS_CUTTING)
    with pytest.raises(sr.CrossCuttingStateRoot) as exc:
        sr.coordinator_state_root(central=True, artifact="docs/plans/DR-207-x.md")
    assert exc.value.artifact == "docs/plans/DR-207-x.md"
    assert "cross-cutting" in exc.value.message


def test_rule3_uses_real_classifier_end_to_end(stub_peers) -> None:
    stub_peers.undo()
    stub_peers.setattr(sr, "_content_repo_root", lambda: _DOE)
    stub_peers.setattr(sr, "coordinator_engine_root", lambda: _AGENT_KLABAUTER)
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (_AGENT_KLABAUTER, "live-working-tree"),
    )
    assert (
        sr.coordinator_state_root(central=True, artifact="coordinator_core/ipc.py")
        == _state(_AGENT_KLABAUTER)
    )
    with pytest.raises(sr.CrossCuttingStateRoot):
        sr.coordinator_state_root(central=True, artifact="docs/plans/DR-207-foo.md")


# --- Rule 4: central only (no subject/artifact) -> agent-klabauter [BACKWARD-COMPAT] -


def test_rule4_central_default_routes_to_agent_klabauter(stub_peers) -> None:
    assert sr.coordinator_state_root(central=True) == _state(_AGENT_KLABAUTER)


def test_rule5_meta_repo_redirects_to_agent_klabauter_central_state(stub_peers) -> None:
    stub_peers.setattr(sr, "_resolve_git_root", lambda: "/home/user/.claude")
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: True)
    assert sr.coordinator_state_root() == _state(_AGENT_KLABAUTER)


def test_rule5_sibling_repo_uses_own_state(stub_peers) -> None:
    stub_peers.setattr(sr, "_resolve_git_root", lambda: _SIBLING)
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: False)
    assert sr.coordinator_state_root() == _state(_SIBLING)


def test_rule5_sibling_repo_fail_loud_when_it_is_the_published_mirror(stub_peers) -> None:
    _MIRROR = "/repos/agent-klabauter"
    stub_peers.setattr(sr, "_resolve_git_root", lambda: _MIRROR)
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: False)
    stub_peers.setattr(sr, "published_engine_mirror_path", lambda: _MIRROR)
    with pytest.raises(sr.StateRootError) as exc:
        sr.coordinator_state_root()
    assert _MIRROR in str(exc.value)
    assert not str(exc.value).startswith(_state(_MIRROR))


def test_rule5_sibling_repo_unaffected_when_mirror_registered_elsewhere(stub_peers) -> None:
    stub_peers.setattr(sr, "_resolve_git_root", lambda: _SIBLING)
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: False)
    stub_peers.setattr(
        sr, "published_engine_mirror_path", lambda: "/repos/agent-klabauter"
    )
    assert sr.coordinator_state_root() == _state(_SIBLING)


def test_rule5_sibling_repo_fail_loud_mirror_trailing_separator_real_realpath(
    stub_peers, tmp_path: Path
) -> None:
    mirror = tmp_path / "agent-klabauter"
    mirror.mkdir()
    mirror_with_trailing_sep = str(mirror) + os.sep
    stub_peers.setattr(sr, "_resolve_git_root", lambda: str(mirror))
    stub_peers.setattr(sr, "is_meta_repo", lambda _g: False)
    stub_peers.setattr(
        sr, "published_engine_mirror_path", lambda: mirror_with_trailing_sep
    )
    with pytest.raises(sr.StateRootError) as exc:
        sr.coordinator_state_root()
    assert str(mirror) in str(exc.value)


def test_rule5_fail_loud_on_unresolvable_git_root(stub_peers) -> None:
    def _boom():
        raise sr.StateRootError("not a git repo")

    stub_peers.setattr(sr, "_resolve_git_root", _boom)
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root()


def test_rule5_meta_resolution_error_surfaces_as_state_root_error(stub_peers) -> None:
    stub_peers.setattr(sr, "_resolve_git_root", lambda: _SIBLING)

    def _boom(_g):
        raise MetaRepoResolutionError("home dir unresolvable")

    stub_peers.setattr(sr, "is_meta_repo", _boom)
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root()


def test_subject_and_artifact_mutually_exclusive(stub_peers) -> None:
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root(central=True, subject="engine", artifact="x")


def test_unknown_subject_value_fail_loud(stub_peers) -> None:
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root(central=True, subject="nonsense")


def test_resolve_git_root_raises_outside_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(sr.StateRootError):
        sr._resolve_git_root()


def test_print_map_both_resolvable(stub_peers) -> None:
    out = sr.print_map()
    parsed = json.loads(out)
    assert parsed["schema"] == "coordinator-state-root-map/v1"
    assert parsed["subjects"]["doctrine"] == _state(_DOE)
    assert parsed["subjects"]["engine"] == _state(_AGENT_KLABAUTER)


def test_print_map_doctrine_null_when_doe_unresolvable(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    stub_peers.setattr(sr, "_content_repo_root", lambda: None)
    parsed = json.loads(sr.print_map())
    assert parsed["subjects"]["doctrine"] is None
    assert parsed["subjects"]["engine"] == _state(_AGENT_KLABAUTER)
    assert "doctrine root unresolvable" in capsys.readouterr().err


def test_print_map_engine_null_when_agent_klabauter_unresolvable(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    def _boom():
        raise RuntimeError("no agent-klabauter")

    stub_peers.setattr(sr, "coordinator_engine_root_with_class", _boom)
    parsed = json.loads(sr.print_map())
    assert parsed["subjects"]["engine"] is None
    assert parsed["subjects"]["doctrine"] == _state(_DOE)
    assert "engine root unresolvable" in capsys.readouterr().err


def test_print_map_engine_null_when_resolved_engine_is_published_mirror(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    """Gap 1 (review-integrator, 2026-08-12): ``print_map`` previously called
    the class-LESS ``coordinator_engine_root()``, bypassing the published-
    mirror guard ``_agent_klabauter_state()`` applies (Rule 2/4/5) — the diagnostic
    surface would report a path the resolver itself refuses to hand out for
    writing. Now routed through ``coordinator_engine_root_with_class()`` so
    a ``RESOLUTION_RESOLVED_ENGINE`` class nulls the engine subject too."""
    _PUBLISHED_MIRROR = "/repos/agent-klabauter"
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (_PUBLISHED_MIRROR, "resolved-engine"),
    )
    parsed = json.loads(sr.print_map())
    assert parsed["subjects"]["engine"] is None
    assert parsed["subjects"]["doctrine"] == _state(_DOE)
    err = capsys.readouterr().err
    assert "published" in err.lower()


def test_main_success_prints_path_rc0(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    rc = sr.main(["--central", "--subject", "engine"])
    assert rc == 0
    assert capsys.readouterr().out == _state(_AGENT_KLABAUTER)


def test_main_cross_cutting_rc2(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    stub_peers.setattr(sr, "classify", lambda _p: Subject.CROSS_CUTTING)
    rc = sr.main(["--central", "--artifact", "docs/plans/DR-207.md"])
    assert rc == 2
    assert "cross-cutting" in capsys.readouterr().err


def test_main_unknown_flag_rc1(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    rc = sr.main(["--bogus"])
    assert rc == 1
    assert "unknown flag" in capsys.readouterr().err


def test_main_print_map_rejects_subject_rc1(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    rc = sr.main(["--print-map", "--subject", "engine"])
    assert rc == 1
    assert "cannot be combined" in capsys.readouterr().err


def test_main_print_map_rc0(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    rc = sr.main(["--print-map"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["subjects"]["engine"] == _state(_AGENT_KLABAUTER)


def test_main_subject_missing_arg_rc1(stub_peers, capsys: pytest.CaptureFixture[str]) -> None:
    rc = sr.main(["--central", "--subject"])
    assert rc == 1
    assert "--subject requires an argument" in capsys.readouterr().err


def test_resolved_engine_class_from_env_rung_is_refused_for_state_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sr, "coordinator_engine_root_with_class",
        lambda: ("/repos/publish-mirror", sr._RESOLUTION_RESOLVED_ENGINE_LITERAL),
    )
    monkeypatch.setattr(sr, "_live_engine_source_root", lambda _refused: None)
    with pytest.raises(sr.StateRootError) as exc:
        sr._agent_klabauter_state()
    assert "PUBLISHED engine mirror" in str(exc.value)


def test_live_working_tree_class_still_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sr, "coordinator_engine_root_with_class",
        lambda: (_AGENT_KLABAUTER, "live-working-tree"),
    )
    assert sr._agent_klabauter_state() == _state(_AGENT_KLABAUTER)


def test_print_map_refuses_mirror_reached_through_the_env_rung(
    stub_peers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sr, "coordinator_engine_root_with_class",
        lambda: ("/repos/publish-mirror", sr._RESOLUTION_RESOLVED_ENGINE_LITERAL),
    )
    rc = sr.main(["--print-map"])
    assert rc == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["subjects"]["engine"] is None
    assert "PUBLISHED engine mirror" in out.err


def test_engine_source_root_refuses_a_key_pointed_at_the_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import engine_root as er

    monkeypatch.setattr(er, "is_published_engine_mirror", lambda root: True)

    class _Shim:
        @staticmethod
        def _ml_dir() -> str:
            return "/ml"

        @staticmethod
        def _registry_value(ml_dir, key) -> str:
            return "/repos/publish-mirror"

    monkeypatch.setattr(er, "_load_shim", lambda: _Shim)
    assert er.engine_source_root() is None


def test_live_tree_fallback_survives_a_fail_open_mirror_predicate(stub_peers) -> None:
    mirror = "/repos/agent-klabauter"
    stub_peers.setattr(sr, "engine_source_root", lambda: None)
    stub_peers.setattr(sr, "is_published_engine_mirror", lambda _r: False)
    import coordinator_core.machine_resolver as mr

    stub_peers.setattr(mr, "registry_get", lambda _k: mirror)
    assert _REAL_LIVE_ENGINE_SOURCE_ROOT(mirror) is None


def test_resolved_engine_still_refuses_when_only_the_mirror_is_registered(stub_peers) -> None:
    mirror = "/repos/agent-klabauter"
    stub_peers.setattr(
        sr,
        "coordinator_engine_root_with_class",
        lambda: (mirror, "resolved-engine"),
    )
    stub_peers.setattr(sr, "engine_source_root", lambda: None)
    stub_peers.setattr(sr, "is_published_engine_mirror", lambda _r: False)
    stub_peers.setattr(sr, "_live_engine_source_root", _REAL_LIVE_ENGINE_SOURCE_ROOT)
    import coordinator_core.machine_resolver as mr

    stub_peers.setattr(mr, "registry_get", lambda _k: mirror)
    with pytest.raises(sr.StateRootError):
        sr.coordinator_state_root(central=True)
