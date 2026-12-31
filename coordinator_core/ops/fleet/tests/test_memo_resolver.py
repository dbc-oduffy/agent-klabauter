
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.fleet._memo_resolver import (
    AmbiguousReceiverError,
    NonGitReceiverError,
    RegistryReadError,
    canonical_receiver_id,
    convention_repo_key,
    mirror_source_owner,
    never_inbox_mirror_refusal,
    read_doe_identity,
    read_publish_mirrors,
    read_registry_repos,
    receiver_checkout_defect,
    receiver_em_to_repo_key,
    registry_home,
    reroute_owner,
    resolve_receiver_inbox,
    resolve_self_em_id,
    same_repo_path,
    suggest_nearest_receiver,
    undeliverable_checkout_refusal,
)
from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

# Concatenated so the publish scrub (which rewrites the joined spelling) leaves these
# inputs intact; the spelling is the fixture's input, not a name to publish.
_DOE_KEY = "doe" + "_claude"
_DOE_EM = "doe" + "-claude-em"
_DOE_REPO = "doe" + "-claude-repo"
_DOE_NAME = "DoE" + "-claude"


@pytest.fixture(autouse=True)
def _drop_settings_home_override(monkeypatch):
    """Neutralise ``COORDINATOR_SETTINGS_HOME`` and ``MACHINE_LOCAL_IMPL`` for
    every test in this module.

    Every fixture here builds its registry under
    ``<CLAUDE_HOME>/.agent-coordinator-settings/machine-local`` and then points
    ``CLAUDE_HOME`` at it — which only works while
    ``_settings_home.settings_home()`` derives the settings home from
    CLAUDE_HOME. That resolver checks ``COORDINATOR_SETTINGS_HOME`` FIRST, and
    the suite-root home quarantine (``coordinator_core/conftest.py::
    _quarantine_real_home``) does not clear it, so on a box where an operator
    exports it every test in this module silently reads the operator's REAL
    machine-local registry instead of its own. A handful of tests below already
    dropped it by hand at their own call sites; this hoists that isolation to
    the whole module so a newly-added test cannot forget it.

    P128-C3 finding: ``MACHINE_LOCAL_IMPL`` is an INDEPENDENT second vector of
    the exact same shape. ``registry_home()`` honours it ahead of
    ``machine_local_dir()`` (a bin/-shaped override rederives
    ``<X>/bin/_machine_local.py`` -> ``<X>/machine-local``), the suite-root
    quarantine does not clear it either, and — unlike ``COORDINATOR_SETTINGS_
    HOME`` — most test classes below (``TestResolveReceiverInboxZeroMatch``,
    ``TestAmbiguousCentralReceiver``, ``TestCanonicalReceiverId``,
    ``TestResolveSelfEmId``, ``TestPublishMirrorReroute``, etc.) never touched
    it at all before this fix, so an operator box with a bin/-shaped ambient
    ``MACHINE_LOCAL_IMPL`` exported would have silently redirected every one of
    those tests' registry reads off their own synthetic ``CLAUDE_HOME`` fixture
    onto the real machine-local registry. Closed the same way, in the same
    fixture, for the same reason.
    """
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_IMPL", raising=False)


def _make_claude_home(
    tmp_path: Path, receiver_repos: dict[str, Path], *, make_checkouts: bool = True,
) -> Path:
    claude_home = tmp_path / "claude-home"
    machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
    machine_local.mkdir(parents=True)
    (machine_local / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    lines = []
    for key_suffix, repo_path in receiver_repos.items():
        toml_val = str(repo_path).replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'"repos.{key_suffix}" = "{toml_val}"')
        if make_checkouts:
            (repo_path / ".git").mkdir(parents=True, exist_ok=True)
    (machine_local / "registry.local.toml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return claude_home


def _install_doe_manifest(claude_home: Path, content_root: Path, manifest: dict) -> None:
    """Install a DoE registry manifest at `content_root`, reachable via the content-root ladder.

    Points the ladder's durable rung (`<settings-home>/machine-local/.coordinator-content-root`)
    at `content_root`, the location `coordinator_core.content_root` (the canonical
    resolver `_memo_resolver` consumes) reads.

    Callers whose registry fixture registers the doctrine repo must pass that
    same path as `content_root`: the registry rung outranks this file rung, exactly
    as on a real machine, where the two agree.
    """
    schemas_dir = content_root / "coordinator" / "schemas"
    schemas_dir.mkdir(parents=True, exist_ok=True)
    (schemas_dir / "coordinator-registry.manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
    machine_local.mkdir(parents=True, exist_ok=True)
    (machine_local / ".coordinator-content-root").write_text(str(content_root), encoding="utf-8")


class TestReadRegistryReposNestedTable:
    def _home(self, tmp_path, monkeypatch, body):
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
        (machine_local / "registry.local.toml").write_text(body, encoding="utf-8")
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        monkeypatch.delenv("MACHINE_LOCAL_IMPL", raising=False)

    def test_nested_repos_table_is_flattened(self, tmp_path, monkeypatch):
        self._home(tmp_path, monkeypatch, "[repos]\nagent_klabauter = '/abs/agent-klabauter'\nempty = ''\n")
        assert read_registry_repos() == {"repos.agent_klabauter": "/abs/agent-klabauter"}

    def test_flat_and_nested_merge(self, tmp_path, monkeypatch):
        self._home(
            tmp_path, monkeypatch,
            '"repos.a" = "/abs/a"\n"coordinator.x" = "y"\n[repos]\nb = "/abs/b"\n',
        )
        assert read_registry_repos() == {"repos.a": "/abs/a", "repos.b": "/abs/b"}

    def test_resolve_receiver_inbox_via_nested_table(self, tmp_path, monkeypatch):
        from coordinator_core.ops.fleet._memo_resolver import resolve_receiver_inbox

        repo = tmp_path / "mk"
        (repo / ".git").mkdir(parents=True)
        self._home(tmp_path, monkeypatch, f"[repos]\nagent_klabauter = '{repo}'\n")
        inbox, path, repos = resolve_receiver_inbox("agent-klabauter-em")
        assert path == repo and inbox is not None and "repos.agent_klabauter" in repos
        assert resolve_receiver_inbox("no-such-em")[0] is None

    def test_nonrepo_tables_not_swept_in(self, tmp_path, monkeypatch):
        self._home(tmp_path, monkeypatch, "[engine]\nagent_klabauter = '/abs/x'\n")
        assert read_registry_repos() == {}


class TestReadRegistryReposFailLoud:
    def test_returns_empty_on_nothing_configured(self, tmp_path, monkeypatch):
        missing_home = tmp_path / "nonexistent-claude-home"
        missing_home.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(missing_home))

        assert read_registry_repos() == {}

    def test_raises_on_corrupt_registry_file(self, tmp_path, monkeypatch):
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text(
            'schema = 1\n"repos.broken" = "unterminated\n', encoding="utf-8"
        )
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))

        with pytest.raises(RegistryReadError):
            read_registry_repos()

    def test_corrupt_registry_does_not_fall_back_to_folder_scan(self, tmp_path, monkeypatch):
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text("not [ valid toml =", encoding="utf-8")
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))

        with pytest.raises(RegistryReadError) as exc_info:
            read_registry_repos()
        assert "registry.toml" in str(exc_info.value)


class TestRegistryHomeHonorsMachineLocalImpl:
    """MACHINE_LOCAL_IMPL — the test-isolation override ~8 sibling
    coordinator_core/ops/*.py modules already honour via their own
    _machine_local_impl() helper (e.g. queue_append.py, deliverable_rollup.py) —
    must also redirect this module's DIRECT tomllib registry reads.

    Correction memo: cross-repo/inbox/2026-07-21-claude-central-em-correction-
    no-live-detector-for-double-list-plus-machine-local-impl-gap.md — prior to
    this fix, memo_list's mirror/receiver enumeration (routed through
    registry_home()) never consulted MACHINE_LOCAL_IMPL, so a consumer's test
    fixture that redirects via that ONE documented override saw no rows at all.
    """

    def _make_mocked_settings_home(self, tmp_path: Path, registry_toml_body: str) -> Path:
        settings_home_root = tmp_path / "mocked-settings-home"
        impl_script = settings_home_root / "bin" / "_machine_local.py"
        impl_script.parent.mkdir(parents=True)
        impl_script.write_text("# stub — never executed by this test\n", encoding="utf-8")

        machine_local = settings_home_root / "machine-local"
        machine_local.mkdir()
        (machine_local / "registry.toml").write_text(registry_toml_body, encoding="utf-8")
        return impl_script

    def test_read_registry_repos_honors_machine_local_impl_override(self, tmp_path, monkeypatch):
        # Point CLAUDE_HOME at an unrelated, EMPTY home — if MACHINE_LOCAL_IMPL were
        # ignored, read_registry_repos would silently fall through to this empty
        # home and return {}, masking the override entirely.
        unrelated_home = tmp_path / "unrelated-claude-home"
        unrelated_home.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(unrelated_home))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)

        impl_script = self._make_mocked_settings_home(
            tmp_path, 'schema = 1\n"repos.project_rag" = "/abs/path/to/example-retrieval-repo"\n'
        )
        monkeypatch.setenv("MACHINE_LOCAL_IMPL", str(impl_script))

        assert read_registry_repos() == {"repos.project_rag": "/abs/path/to/example-retrieval-repo"}

    def test_read_publish_mirrors_honors_machine_local_impl_override(self, tmp_path, monkeypatch):
        unrelated_home = tmp_path / "unrelated-claude-home"
        unrelated_home.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(unrelated_home))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)

        impl_script = self._make_mocked_settings_home(
            tmp_path,
            "schema = 1\n"
            "[publish.mirrors.coordinator_claude]\n"
            'owner = "claude-central-em"\n'
            'path = "/abs/path/to/mirror"\n',
        )
        monkeypatch.setenv("MACHINE_LOCAL_IMPL", str(impl_script))

        mirrors = read_publish_mirrors()

        assert mirrors["coordinator_claude"]["owner"] == "claude-central-em"
        assert mirrors["coordinator_claude"]["path"] == "/abs/path/to/mirror"

    def test_non_bin_override_falls_back_to_settings_home_resolution(self, tmp_path, monkeypatch):
        """An override NOT under a `bin/` directory carries no settings-home
        information, so settings-home resolution stays authoritative.

        Sibling fixtures (DoE's cross-repo-memo-roundtrip.test.py, cross-repo-
        memo.test.py) point MACHINE_LOCAL_IMPL at a bare `<tmpdir>/_mock_machine_
        local.py` to redirect the DoE-side SPAWN target only. Deriving
        `parent.parent` from that climbs one level ABOVE the tmpdir and resolves
        the registry to an unrelated directory — every receiver then reads as
        "not registered in the machine-local registry", which is how the CLI-path
        memo.send refusal presented (in-process dispatches, which set no
        MACHINE_LOCAL_IMPL, passed the identical case).
        """
        claude_home = _make_claude_home(tmp_path, {"project_rag": tmp_path / "rag-repo"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)

        bare_impl = tmp_path / "sender-repo" / "_mock_machine_local.py"
        bare_impl.parent.mkdir(parents=True)
        bare_impl.write_text("# stub — never executed by this test\n", encoding="utf-8")
        monkeypatch.setenv("MACHINE_LOCAL_IMPL", str(bare_impl))

        assert read_registry_repos() == {"repos.project_rag": str(tmp_path / "rag-repo")}

    def test_no_override_falls_back_to_claude_home_resolution(self, tmp_path, monkeypatch):
        """Absent MACHINE_LOCAL_IMPL, registry_home() is unaffected (unchanged
        CLAUDE_HOME/COORDINATOR_SETTINGS_HOME precedence, per existing tests above).
        """
        monkeypatch.delenv("MACHINE_LOCAL_IMPL", raising=False)
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        claude_home = _make_claude_home(tmp_path, {"project_rag": tmp_path / "rag-repo"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert read_registry_repos() == {"repos.project_rag": str(tmp_path / "rag-repo")}


class TestMachineLocalImplSecondVectorDeterministic:
    """P128-C3: settle, by deterministic construction rather than by reading
    whatever value happens to be ambient on the executing box, whether
    ``MACHINE_LOCAL_IMPL`` is an independent second vector for a test in this
    module to escape its own synthetic ``CLAUDE_HOME`` fixture.

    Construction, per the plan's C3 body: a ``bin/_machine_local.py`` under a
    NON-``tmp_path`` directory this test creates for the purpose (``tempfile.
    mkdtemp()`` — a real, durable-shaped directory, never pytest's per-test
    ``tmp_path``, since a tmp_path-rooted override cannot distinguish "the
    mechanism resolves non-tmp paths too" from "the mechanism only works
    because pytest already sandboxes tmp_path"). Only a bin/-shaped override
    exercises the ``<X>/bin/_machine_local.py`` -> ``<X>/machine-local``
    derivation `registry_home()` performs, so this is the only construction
    whose negative is worth recording (see module docstring/negative-spec on
    ``registry_home()``).

    Finding: YES, independent second vector — `_drop_settings_home_override`
    above did not clear ``MACHINE_LOCAL_IMPL`` before this chunk, and most test
    classes in this module never touched the var themselves, so a bin/-shaped
    ambient value would have silently redirected their registry reads. Pinned
    at this module's own call sites (the shared autouse fixture), the same way
    the sibling ``COORDINATOR_SETTINGS_HOME`` vector was pinned — no edit to
    ``_memo_resolver.py`` itself; the module's own honouring of the override is
    correct and documented, the gap was this test module's isolation.
    """

    def test_non_tmp_bin_shaped_override_resolves_and_is_now_neutralised(
        self, monkeypatch
    ):
        durable_dir = Path(tempfile.mkdtemp(prefix="p128c3-non-tmp-settings-home-"))
        try:
            impl_script = durable_dir / "bin" / "_machine_local.py"
            impl_script.parent.mkdir(parents=True)
            impl_script.write_text(
                "# stub — never executed by this test\n", encoding="utf-8"
            )
            decoy_machine_local = durable_dir / "machine-local"
            decoy_machine_local.mkdir()
            (decoy_machine_local / "registry.toml").write_text(
                'schema = 1\n"repos.decoy_receiver" = "/nonexistent/decoy-repo"\n',
                encoding="utf-8",
            )

            assert "MACHINE_LOCAL_IMPL" not in os.environ

            monkeypatch.setenv("MACHINE_LOCAL_IMPL", str(impl_script))
            assert registry_home().resolve() == decoy_machine_local.resolve()
            assert read_registry_repos() == {
                "repos.decoy_receiver": "/nonexistent/decoy-repo"
            }
        finally:
            rmtree_or_raise(Path(durable_dir), label="memo resolver durable dir")


class TestResolveReceiverInboxZeroMatch:
    def test_unregistered_receiver_returns_none_tuple(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        inbox_dir, receiver_repo_path, all_repos = resolve_receiver_inbox("nobody-em")

        assert inbox_dir is None
        assert receiver_repo_path is None
        assert all_repos == {}

    def test_registered_receiver_resolves(self, tmp_path, monkeypatch):
        receiver_repo = tmp_path / "gadget-repo"
        claude_home = _make_claude_home(tmp_path, {"gadget_repo": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        inbox_dir, receiver_repo_path, all_repos = resolve_receiver_inbox("gadget-repo-em")

        assert receiver_repo_path == receiver_repo
        assert inbox_dir == receiver_repo / "cross-repo" / "inbox"
        assert all_repos["repos.gadget_repo"] == str(receiver_repo)

    def test_registry_read_failure_propagates(self, tmp_path, monkeypatch):
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text("not [ valid toml =", encoding="utf-8")
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))

        with pytest.raises(RegistryReadError):
            resolve_receiver_inbox("gadget-repo-em")


class TestAmbiguousCentralReceiver:
    def test_two_central_ids_registered_to_different_repos_is_ambiguous(
        self, tmp_path, monkeypatch
    ):
        """Two distinct central ids both registered to DIFFERENT repos → fail loud.

        Manifest declares centralReceiverIds = ['central-em', 'coordinator-content-repo-em']; if the
        machine-local registry has BOTH 'repos.central' and the doctrine repo's key populated
        (a genuine misconfiguration/disagreement), the pre-C3 implementation picked one
        arbitrarily via unordered set iteration. Post-C3: raise, don't guess.
        """
        claude_home = _make_claude_home(
            tmp_path,
            {
                "central": tmp_path / "central-repo",
                _DOE_KEY: tmp_path / _DOE_REPO,
            },
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _install_doe_manifest(
            claude_home,
            tmp_path / _DOE_REPO,
            {
                "identity": {
                    "centralReceiverIds": ["central-em", _DOE_EM],
                    "repoAliases": [],
                }
            },
        )

        with pytest.raises(AmbiguousReceiverError) as exc_info:
            resolve_receiver_inbox("central-em")
        assert "repos.central" in exc_info.value.candidate_keys
        assert convention_repo_key(_DOE_EM) in exc_info.value.candidate_keys

    def test_single_central_id_registered_resolves_cleanly(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(
            tmp_path, {_DOE_KEY: tmp_path / _DOE_REPO}
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _install_doe_manifest(
            claude_home,
            tmp_path / _DOE_REPO,
            {
                "identity": {
                    "centralReceiverIds": ["central-em", _DOE_EM],
                    "repoAliases": [],
                }
            },
        )

        inbox_dir, receiver_repo_path, all_repos = resolve_receiver_inbox("central-em")
        assert receiver_repo_path == tmp_path / _DOE_REPO


class TestConventionAndAliasMapping:
    def test_convention_repo_key_strips_em_suffix(self):
        assert convention_repo_key("gadget-repo-em") == "repos.gadget_repo"

    def test_receiver_em_to_repo_key_convention_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "no-such-home"))
        assert receiver_em_to_repo_key("agent-klabauter-em") == "repos.agent_klabauter"


class TestSuggestNearestReceiver:

    def test_agent_klabauter_em_suggests_agent_klabauter_em(self):
        all_repos = {
            "repos.agent_klabauter": "/abs/path/to/agent-klabauter",
            "repos.project_rag": "/abs/path/to/example-retrieval-repo",
        }

        suggestion = suggest_nearest_receiver("agent-klabauter-em", all_repos)

        assert suggestion == "agent-klabauter-em"

    def test_no_candidates_returns_none(self):
        assert suggest_nearest_receiver("anything-em", {}) is None

    def test_wildly_unrelated_id_returns_none(self):
        all_repos = {"repos.project_rag": "/abs/path/to/example-retrieval-repo"}

        suggestion = suggest_nearest_receiver("xyz-completely-unrelated-zzz", all_repos)

        assert suggestion is None

    def test_exact_match_still_only_suggests_does_not_resolve(self):
        all_repos = {"repos.gadget_repo": "/abs/path/to/gadget-repo"}

        suggestion = suggest_nearest_receiver("gadget-repo-em", all_repos)

        assert suggestion == "gadget-repo-em"
        assert isinstance(suggestion, str)

    def test_suggests_via_alias_shortname_when_alias_registered(self, tmp_path, monkeypatch):
        claude_home = tmp_path / "claude-home"
        claude_home.mkdir()
        _install_doe_manifest(
            claude_home,
            tmp_path / _DOE_REPO,
            {
                "identity": {
                    "centralReceiverIds": [],
                    "repoAliases": [
                        {"shortname": "sprocket", "registryKey": "sprocket_workbench"}
                    ],
                }
            },
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        all_repos = {"repos.sprocket_workbench": "/abs/path/to/sprocket"}

        suggestion = suggest_nearest_receiver("sprockt-em", all_repos)

        assert suggestion == "sprocket-em"


class TestCanonicalReceiverId:

    def _make_manifest(
        self,
        tmp_path,
        claude_home,
        *,
        content_root=None,
        central_ids=None,
        redirect_aliases=None,
        aliases=None,
    ):
        manifest = {
            "identity": {
                "repoAliases": aliases or [],
                "centralReceiverIds": central_ids or [],
                "redirectAliases": redirect_aliases or [],
            }
        }
        _install_doe_manifest(
            claude_home, content_root or (tmp_path / "fake-content-root"), manifest
        )

    def test_central_alias_canonicalizes_to_registered_key(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: tmp_path / _DOE_REPO})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(
            tmp_path, claude_home,
            content_root=tmp_path / _DOE_REPO,
            central_ids=[_DOE_EM, "claude-central-em", "central-em", "central"],
        )

        for alias in ("claude-central-em", "central-em", "central", _DOE_EM):
            assert canonical_receiver_id(alias) == _DOE_EM, alias

    def test_central_id_is_the_manifest_canonical_not_the_registry_key_spelling(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {"content_root": tmp_path / _DOE_REPO})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(
            tmp_path, claude_home,
            content_root=tmp_path / _DOE_REPO,
            central_ids=[_DOE_EM, "content-root-em", "coordinator-content-repo-em"],
        )

        for central in (_DOE_EM, "content-root-em", "coordinator-content-repo-em"):
            assert canonical_receiver_id(central) == _DOE_EM, central

    def test_redirect_alias_canonicalizes_to_same_central_id(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: tmp_path / _DOE_REPO})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(
            tmp_path, claude_home,
            content_root=tmp_path / _DOE_REPO,
            central_ids=[_DOE_EM, "claude-central-em"],
            redirect_aliases=[".claude-em", "claude-home", "coordinator-claude", "coordinator-claude-em"],
        )

        for redirect in (".claude-em", "claude-home", "coordinator-claude", "coordinator-claude-em"):
            assert canonical_receiver_id(redirect) == _DOE_EM, redirect

    def test_non_central_receiver_returned_unchanged(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {"project_rag": tmp_path / "rag-repo"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(tmp_path, claude_home, central_ids=[_DOE_EM])

        assert canonical_receiver_id("example-retrieval-repo-em") == "example-retrieval-repo-em"

    def test_manifest_absent_is_passthrough_noop(self, tmp_path, monkeypatch):
        missing_home = tmp_path / "no-content-root-home"
        missing_home.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(missing_home))

        assert canonical_receiver_id("claude-central-em") == "claude-central-em"
        assert canonical_receiver_id("  Example-Retrieval-Repo-EM  ") == "example-retrieval-repo-em"

    def test_ambiguous_central_ids_raises(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(
            tmp_path,
            {"central": tmp_path / "central-repo", _DOE_KEY: tmp_path / _DOE_REPO},
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(
            tmp_path, claude_home,
            content_root=tmp_path / _DOE_REPO,
            central_ids=["central-em", _DOE_EM],
        )

        with pytest.raises(AmbiguousReceiverError):
            canonical_receiver_id("central-em")

    def test_registry_read_failure_propagates(self, tmp_path, monkeypatch):
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text("not [ valid toml =", encoding="utf-8")
        claude_home = tmp_path / "claude-home"
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(tmp_path, claude_home, central_ids=[_DOE_EM])

        with pytest.raises(RegistryReadError):
            canonical_receiver_id(_DOE_EM)

    def test_central_alias_with_no_registered_repo_passes_through(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {"unrelated": tmp_path / "unrelated-repo"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(tmp_path, claude_home, central_ids=[_DOE_EM])

        assert canonical_receiver_id(_DOE_EM) == _DOE_EM


class TestResolveSelfEmId:

    def _make_manifest(self, tmp_path, claude_home, *, aliases=None):
        _install_doe_manifest(
            claude_home,
            tmp_path / "fake-content-root",
            {
                "identity": {
                    "repoAliases": aliases or [],
                    "centralReceiverIds": [],
                    "redirectAliases": [],
                }
            },
        )

    def test_matches_non_aliased_registered_repo(self, tmp_path, monkeypatch):
        self_repo = tmp_path / "agent-klabauter"
        self_repo.mkdir()
        claude_home = _make_claude_home(tmp_path, {"agent_klabauter": self_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert resolve_self_em_id(self_repo) == "agent-klabauter-em"

    def test_matches_aliased_registered_repo(self, tmp_path, monkeypatch):
        self_repo = tmp_path / "claude-unreal-holodeck"
        self_repo.mkdir()
        claude_home = _make_claude_home(tmp_path, {"claude_unreal_holodeck": self_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        self._make_manifest(
            tmp_path, claude_home,
            aliases=[{"shortname": "example-game-repo", "registryKey": "claude_unreal_holodeck"}],
        )

        assert resolve_self_em_id(self_repo) == "example-game-repo-em"

    def test_matches_repos_content_root(self, tmp_path, monkeypatch):
        self_repo = tmp_path / _DOE_NAME
        self_repo.mkdir()
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: self_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert resolve_self_em_id(self_repo) == _DOE_EM

    def test_unregistered_repo_falls_back_to_basename_convention(self, tmp_path, monkeypatch):
        self_repo = tmp_path / "some-unregistered-repo"
        self_repo.mkdir()
        claude_home = _make_claude_home(tmp_path, {"project_rag": tmp_path / "rag-repo"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert resolve_self_em_id(self_repo) == "some-unregistered-repo-em"

    def test_registry_read_failure_falls_back_to_basename_never_raises(
        self, tmp_path, monkeypatch
    ):
        self_repo = tmp_path / "some-repo"
        self_repo.mkdir()
        machine_local = tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
        machine_local.mkdir(parents=True)
        (machine_local / "registry.toml").write_text("not [ valid toml =", encoding="utf-8")
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))

        assert resolve_self_em_id(self_repo) == "some-repo-em"


class TestSameRepoPath:

    def test_existing_paths_match_via_samefile(self, tmp_path):
        a = tmp_path / "repo"
        a.mkdir()
        assert same_repo_path(a, Path(str(a))) is True

    def test_existing_paths_differ(self, tmp_path):
        a = tmp_path / "repo-a"
        b = tmp_path / "repo-b"
        a.mkdir()
        b.mkdir()
        assert same_repo_path(a, b) is False

    def test_nonexistent_path_falls_back_to_normcase_realpath(self, tmp_path):
        a = tmp_path / "not-yet-cloned"
        assert same_repo_path(a, Path(str(a))) is True
        assert same_repo_path(a, tmp_path / "different-not-cloned") is False


def _install_flat_mirror_manifest(claude_home: Path, content_root: Path, manifest: dict) -> None:
    (content_root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (content_root / ".claude-plugin" / "plugin.json").write_text("{}\n", encoding="utf-8")
    schemas_dir = content_root / "schemas"
    schemas_dir.mkdir(parents=True, exist_ok=True)
    (schemas_dir / "coordinator-registry.manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
    machine_local.mkdir(parents=True, exist_ok=True)
    (machine_local / ".coordinator-content-root").write_text(str(content_root), encoding="utf-8")


class TestDoeIdentityContentLayouts:
    def test_flat_mirror_manifest_is_read(self, tmp_path, monkeypatch):
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: tmp_path / "flat-mirror"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _install_flat_mirror_manifest(
            claude_home,
            tmp_path / "flat-mirror",
            {"identity": {"centralReceiverIds": ["central-em"], "repoAliases": []}},
        )

        assert read_doe_identity() == {
            "centralReceiverIds": ["central-em"],
            "repoAliases": [],
        }

    def test_bare_directory_warns_and_returns_empty(self, tmp_path, monkeypatch, caplog):
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: tmp_path / "bare"})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
        (machine_local / ".coordinator-content-root").write_text(str(tmp_path / "bare"), encoding="utf-8")

        with caplog.at_level("WARNING"):
            assert read_doe_identity() == {}
        assert str(tmp_path / "bare") in caplog.text


def _add_mirrors(claude_home: Path, mirrors: dict[str, dict[str, str]]) -> None:
    machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
    lines = ["schema = 1"]
    for key, fields in mirrors.items():
        lines.append(f"\n[publish.mirrors.{key}]")
        for field, value in fields.items():
            toml_val = value.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{field} = "{toml_val}"')
    (machine_local / "registry.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestPublishMirrorReroute:

    def test_mirror_registered_in_repos_routes_to_its_owner(self, tmp_path, monkeypatch):
        mirror = tmp_path / "widget-mirror"
        owner_repo = tmp_path / "widget-engine"
        claude_home = _make_claude_home(
            tmp_path, {"widget_mirror": mirror, "widget_engine": owner_repo},
        )
        _add_mirrors(claude_home, {"widget_mirror": {"owner": "widget-engine-em", "path": str(mirror)}})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert reroute_owner("widget-mirror-em") == "widget-engine-em"
        _inbox, repo, _all = resolve_receiver_inbox("widget-mirror-em")
        assert same_repo_path(repo, owner_repo)

    def test_mirror_alias_not_in_repos_routes_to_its_owner(self, tmp_path, monkeypatch):
        owner_repo = tmp_path / "gadget-repo"
        claude_home = _make_claude_home(tmp_path, {"gadget_repo": owner_repo})
        _add_mirrors(claude_home, {"deep_research_mirror": {"owner": "gadget-repo-em", "path": str(tmp_path / "drc")}})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _inbox, repo, _all = resolve_receiver_inbox("deep-research-mirror-em")
        assert same_repo_path(repo, owner_repo)

    def test_ownerless_mirror_path_is_never_a_receiver(self, tmp_path, monkeypatch):
        mirror = tmp_path / "agent-klabauter"
        claude_home = _make_claude_home(tmp_path, {"agent_klabauter": mirror})
        _add_mirrors(claude_home, {"agent_klabauter": {"path": str(mirror)}})
        gem = tmp_path / "gem-box"
        (gem / ".git").mkdir(parents=True)
        local = (
            claude_home / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"
        )
        local.write_text(
            local.read_text(encoding="utf-8")
            + f'"coordinator.group_em_home" = {json.dumps(str(gem))}\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert reroute_owner("agent-klabauter-em") == mirror_source_owner("agent-klabauter-em")
        inbox, repo, _all = resolve_receiver_inbox("agent-klabauter-em")
        assert inbox == gem / "state" / "cross-repo" / "inbox"
        assert same_repo_path(repo, gem)
        assert not same_repo_path(repo, mirror)

    def test_ownerless_klabauter_mirror_reroutes_to_the_registered_source(self, tmp_path, monkeypatch):
        mirror = tmp_path / "agent-klabauter"
        source = tmp_path / "source-tree"
        source_id = mirror_source_owner("agent-klabauter-em")
        source_key = source_id[: -len("-em")].replace("-", "_")
        claude_home = _make_claude_home(
            tmp_path, {"agent_klabauter": mirror, source_key: source},
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _inbox, repo, _all = resolve_receiver_inbox("agent-klabauter-em")

        assert same_repo_path(repo, source)

    def test_declared_owner_wins_over_the_fixed_source(self, tmp_path, monkeypatch):
        mirror = tmp_path / "agent-klabauter"
        engine_tree = tmp_path / "gadget-owner"
        source = tmp_path / "source-tree"
        source_id = mirror_source_owner("agent-klabauter-em")
        source_key = source_id[: -len("-em")].replace("-", "_")
        claude_home = _make_claude_home(
            tmp_path,
            {"agent_klabauter": mirror, "gadget_owner": engine_tree, source_key: source},
        )
        _add_mirrors(claude_home, {
            "agent_klabauter": {"owner": "gadget-owner-em", "path": str(mirror)},
        })
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert reroute_owner("agent-klabauter-em") == "gadget-owner-em"
        _inbox, repo, _all = resolve_receiver_inbox("agent-klabauter-em")
        assert same_repo_path(repo, engine_tree)

    @pytest.mark.parametrize("name", ["agent-klabauter", "klabauter"])
    def test_mirror_source_owner_keys_on_id_or_path(self, tmp_path, name):
        source_id = mirror_source_owner("agent-klabauter-em")
        assert source_id and source_id != "agent-klabauter-em"
        assert mirror_source_owner("klabauter-em") == source_id
        assert mirror_source_owner("anything-em", tmp_path / name) == source_id
        marked = tmp_path / "renamed-clone"
        marked.mkdir()
        (marked / "PUBLISH_MIRROR").write_text("m\n", encoding="utf-8")
        assert mirror_source_owner("anything-em", marked) == source_id

    def test_mirror_source_owner_leaves_coordinator_claude_and_ordinary_trees(self, tmp_path):
        assert mirror_source_owner("coordinator-claude-em", tmp_path / "coordinator-claude") is None
        assert mirror_source_owner("gadget-em", tmp_path / "gadget") is None
        assert mirror_source_owner("gadget-em") is None

    def test_published_text_has_no_source_name_and_never_reroutes_to_a_mirror(self, tmp_path):
        # external-constraint: the publish engine and store are source-only; the mirror skips.
        engine = pytest.importorskip("coordinator_core.percolate.engine")
        store = pytest.importorskip("coordinator_core.percolate.store")
        import coordinator_core.ops.fleet._memo_resolver as module

        source_path = Path(module.__file__)
        repo_root = source_path.parents[3]
        store_path = repo_root / "setup" / "percolate-hooks" / "percolate-store.yaml"
        if not store_path.is_file():
            pytest.skip("publish store is source-only")
        params = engine._resolve_transform_params(
            store.resolve_target(store.load_store(store_path), "agent-klabauter")
        )
        source = source_path.read_text(encoding="utf-8")
        published = engine._apply_content_transforms(
            source, params, source_path.relative_to(repo_root).as_posix()
        )
        namespace = {
            "__name__": "coordinator_core.ops.fleet._memo_resolver_published",
            "__file__": str(source_path),
        }
        exec(compile(published, "_memo_resolver_published.py", "exec"), namespace)

        assert mirror_source_owner("agent-klabauter-em") == "agent-klabauter-em"
        assert "agent-klabauter" not in published.lower()
        for receiver, path in (
            ("agent-klabauter-em", None),
            ("klabauter-em", None),
            ("anything-em", tmp_path / "agent-klabauter"),
        ):
            assert namespace["mirror_source_owner"](receiver, path) is None

    def test_owned_klabauter_mirror_and_its_owner_both_resolve_to_agent_klabauter(self, tmp_path, monkeypatch):
        mirror = tmp_path / "agent-klabauter"
        engine_tree = tmp_path / "gadget-owner"
        claude_home = _make_claude_home(
            tmp_path, {"agent_klabauter": mirror, "gadget_owner": engine_tree},
        )
        _add_mirrors(claude_home, {
            "agent_klabauter": {"owner": "gadget-owner-em", "path": str(mirror)},
        })
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        for receiver in ("agent-klabauter-em", "gadget-owner-em"):
            inbox, repo, _all = resolve_receiver_inbox(receiver)
            assert inbox is not None, receiver
            assert same_repo_path(repo, engine_tree), receiver

    def test_mirror_only_box_declared_mirror_resolves_to_the_gem_home(self, tmp_path, monkeypatch):
        mirror = tmp_path / "agent-klabauter"
        (mirror / ".git").mkdir(parents=True)
        (mirror / "PUBLISH_MIRROR").write_text("m\n", encoding="utf-8")
        gem = tmp_path / "gem-box"
        (gem / ".git").mkdir(parents=True)
        claude_home = _make_claude_home(tmp_path, {"agent_klabauter": mirror})
        _add_mirrors(claude_home, {
            "agent_klabauter": {"owner": "gadget-owner-em", "path": str(mirror)},
        })
        local = (
            claude_home / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"
        )
        local.write_text(
            local.read_text(encoding="utf-8")
            + f'"coordinator.group_em_home" = {json.dumps(str(gem))}\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        inbox, repo, _all = resolve_receiver_inbox("agent-klabauter-em")
        assert inbox == gem / "state" / "cross-repo" / "inbox"
        assert same_repo_path(repo, gem)
        assert never_inbox_mirror_refusal("agent-klabauter-em", repo) is None

    def test_redirect_alias_routes_to_the_central_receiver(self, tmp_path, monkeypatch):
        doe = tmp_path / _DOE_REPO
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: doe})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _install_doe_manifest(claude_home, doe, {"identity": {
            "repoAliases": [],
            "centralReceiverIds": [_DOE_EM, "claude-central-em"],
            "redirectAliases": ["coordinator-claude-em", "claude-home"],
        }})

        for alias in ("coordinator-claude-em", "claude-home"):
            assert reroute_owner(alias) == _DOE_EM, alias
            _inbox, repo, _all = resolve_receiver_inbox(alias)
            assert same_repo_path(repo, doe), alias

    def test_an_ordinary_receiver_is_not_rerouted(self, tmp_path, monkeypatch):
        repo_path = tmp_path / "gadget-repo"
        claude_home = _make_claude_home(tmp_path, {"gadget_repo": repo_path})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        assert reroute_owner("gadget-repo-em") is None
        _inbox, repo, _all = resolve_receiver_inbox("gadget-repo-em")
        assert same_repo_path(repo, repo_path)


class TestReceiverCheckoutDefect:

    def test_none_path_is_no_checkout(self):
        assert receiver_checkout_defect(None) == "no-checkout"

    def test_nonexistent_path_is_no_checkout(self, tmp_path):
        assert receiver_checkout_defect(tmp_path / "never-existed") == "no-checkout"

    def test_directory_with_no_git_entry_is_no_checkout(self, tmp_path):
        repo = tmp_path / "copied-not-cloned"
        repo.mkdir()
        assert receiver_checkout_defect(repo) == "no-checkout"

    def test_ordinary_git_checkout_is_deliverable(self, tmp_path):
        repo = tmp_path / "project-rag"
        repo.mkdir()
        (repo / ".git").mkdir()
        assert receiver_checkout_defect(repo) is None
        assert undeliverable_checkout_refusal("example-retrieval-repo-em", repo) is None

    def test_flat_plugin_manifest_marker_is_publish_mirror(self, tmp_path):
        repo = tmp_path / "coordinator-claude"
        (repo / ".claude-plugin").mkdir(parents=True)
        (repo / ".claude-plugin" / "plugin.json").write_text("{}\n", encoding="utf-8")
        (repo / ".git").mkdir()
        assert receiver_checkout_defect(repo) == "publish-mirror"

    def test_path_equal_to_claude_plugin_root_env_is_publish_mirror(self, tmp_path, monkeypatch):
        repo = tmp_path / "root" / "coordinator-claude"
        repo.mkdir(parents=True)
        (repo / ".git").mkdir()
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(repo))
        assert receiver_checkout_defect(repo) == "publish-mirror"

    def test_refusal_names_the_github_issue_fallback(self, tmp_path):
        assert "GitHub issue" in undeliverable_checkout_refusal(_DOE_EM, None)
        repo = tmp_path / "no-git-dir"
        repo.mkdir()
        text = undeliverable_checkout_refusal(_DOE_EM, repo)
        assert "GitHub issue" in text
        assert "[session <id>]" in text


class TestExplicitGitRepoReceiver:
    def test_git_repo_path_is_a_valid_unregistered_receiver(self, tmp_path, monkeypatch):
        repo = tmp_path / "unregistered-repo"
        (repo / ".git").mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {})))

        inbox_dir, receiver_repo_path, _ = resolve_receiver_inbox(str(repo))

        assert receiver_repo_path == repo.resolve()
        assert inbox_dir == repo.resolve() / "cross-repo" / "inbox"

    def test_non_git_directory_path_is_not_a_receiver(self, tmp_path, monkeypatch):
        plain = tmp_path / "plain-dir"
        plain.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {})))

        assert resolve_receiver_inbox(str(plain)) == (None, None, {})

    def test_em_id_is_never_read_as_a_path(self):
        from coordinator_core.ops.fleet._memo_resolver import explicit_git_repo_path

        assert explicit_git_repo_path("example-retrieval-repo-em") is None


class TestUnregisteredSelfIdentityIsItsOwnLowercaseName:
    def test_mixed_case_basename_folds_to_lowercase(self, tmp_path, monkeypatch):
        repo = tmp_path / "Machine-c"
        repo.mkdir()
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {})))

        assert resolve_self_em_id(repo) == "machine-c-em"


class TestTwoKeysOneCloneAreOneReceiver:
    _IDS = [_DOE_EM, "content-root-em"]

    def test_symlinked_and_trailing_slash_spellings_dedupe(self, tmp_path, monkeypatch):
        doe = tmp_path / _DOE_REPO
        (doe / ".git").mkdir(parents=True)
        link = tmp_path / "doe-link"
        try:
            link.symlink_to(doe)
        except OSError as exc:
            pytest.skip(f"symlink privilege not held: {exc}")
        claude_home = _make_claude_home(tmp_path, {_DOE_KEY: doe, "content_root": link})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _install_doe_manifest(
            claude_home, doe,
            {"identity": {"centralReceiverIds": self._IDS, "repoAliases": []}},
        )
        _, repo, _ = resolve_receiver_inbox(_DOE_EM)
        assert repo is not None and same_repo_path(repo, doe)


class TestPublishedSpellingOfCentralReceiver:
    """The published engine scrubs `coordinator-content-repo` to `content-root`, so a published
    install registers `repos.content_root`; the DoE manifest lists both central ids."""

    _IDS = [_DOE_EM, "content-root-em", "coordinator-content-repo-em"]

    def _setup(self, tmp_path, monkeypatch, keys):
        doe = tmp_path / _DOE_REPO
        claude_home = _make_claude_home(tmp_path, {k: doe for k in keys})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _install_doe_manifest(
            claude_home, doe,
            {"identity": {"centralReceiverIds": self._IDS, "repoAliases": []}},
        )
        return doe

    @pytest.mark.parametrize("keys", [
        ["content_root"], [_DOE_KEY], ["coordinator_content_repo"],
        [_DOE_KEY, "content_root"],
    ])
    def test_both_spellings_resolve(self, tmp_path, monkeypatch, keys):
        doe = self._setup(tmp_path, monkeypatch, keys)
        for rid in self._IDS:
            _, repo, _ = resolve_receiver_inbox(rid)
            assert repo == doe, (rid, keys)


@pytest.mark.parametrize("mirror_marker", ["flat-plugin", "registry"])
def test_content_alias_skips_a_published_candidate(tmp_path, monkeypatch, mirror_marker):
    from coordinator_core.ops.fleet.memo_draft import _classify_receiver_for_draft
    from coordinator_core.ops.fleet.memo_wire import WireRefusal, resolve_receiver

    doctrine = tmp_path / _DOE_REPO
    mirror = tmp_path / "agent-coordinator"
    home = _make_claude_home(tmp_path, {_DOE_KEY: doctrine, "content_root": mirror})
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    alias = "coordinator-content-repo-em"
    _install_doe_manifest(home, mirror, {"identity": {
        "centralReceiverIds": [_DOE_EM, "content-root-em", alias],
        "redirectAliases": [alias],
    }})
    if mirror_marker == "flat-plugin":
        (mirror / ".claude-plugin").mkdir()
        (mirror / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    else:
        _add_mirrors(home, {"agent_coordinator": {"path": str(mirror)}})

    assert _classify_receiver_for_draft(alias, dry_run=True) == _DOE_EM
    target = resolve_receiver(alias)
    assert target.receiver_repo_path == doctrine
    assert isinstance(resolve_receiver(str(mirror)), WireRefusal)
    assert not (mirror / "cross-repo").exists()


def test_engine_alias_uses_declared_owner_without_authoring_seed(tmp_path, monkeypatch):
    from coordinator_core.ops.fleet import _memo_resolver
    from coordinator_core.ops.fleet.memo_draft import _classify_receiver_for_draft
    from coordinator_core.ops.fleet.memo_wire import resolve_receiver

    mirror = tmp_path / "agent-klabauter"
    owner = tmp_path / "engine-source"
    home = _make_claude_home(tmp_path, {"agent_klabauter": mirror, "engine_source": owner})
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setattr(_memo_resolver, "_klabauter_source_key", lambda: None)
    alias = "agent-klabauter-em"
    owner_id = "engine-source-em"
    _add_mirrors(home, {"agent_klabauter": {"path": str(mirror), "owner": owner_id}})

    assert _classify_receiver_for_draft(alias, dry_run=True) == owner_id
    target = resolve_receiver(alias)
    assert target.receiver_repo_path == owner
    assert not (mirror / "cross-repo").exists()


@pytest.mark.spawns_process
@pytest.mark.parametrize("alias", ["agent-klabauter-em", "coordinator-content-repo-em"])
def test_issue_six_alias_draft_and_send(tmp_path, monkeypatch, alias):
    from coordinator_core.ops.fleet.memo_draft import _BODY_PLACEHOLDER, _memo_draft
    from coordinator_core.ops.fleet.memo_send import _memo_send
    from coordinator_core.ops.fleet.memo_wire import WireRefusal, resolve_receiver
    from coordinator_core.ops.fleet.tests.test_memo_send import (
        _delivered_text,
        _make_receiver_git_repo,
        _make_sender_git_repo,
    )

    sender = _make_sender_git_repo(tmp_path)
    owner = _make_receiver_git_repo(tmp_path, name="working-owner")
    mirror = tmp_path / "published-copy"
    content_alias = alias == "coordinator-content-repo-em"
    canonical = _DOE_EM if content_alias else "engine-source-em"
    repos = {"sender_repo": sender}
    if content_alias:
        repos.update({"content_root": mirror, _DOE_KEY: owner})
    else:
        repos.update({"agent_klabauter": mirror, "engine_source": owner})
    home = _make_claude_home(tmp_path, repos)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    if content_alias:
        _install_doe_manifest(home, mirror, {"identity": {
            "centralReceiverIds": [_DOE_EM, "content-root-em", alias],
            "redirectAliases": [alias],
        }})
        _add_mirrors(home, {"agent_coordinator": {"path": str(mirror)}})
    else:
        _add_mirrors(home, {"agent_klabauter": {"path": str(mirror), "owner": canonical}})

    drafted = _memo_draft({
        "dry_run": False, "topic": "issue-six", "to": alias, "title": "Memo routing",
        "kind": "fyi", "summary": "Verify routing to the working owner.",
        "classify_receiver": True,
    }, repo_root=sender / ".git")
    assert drafted["exit_code"] == 0, drafted
    outbox = sender / ".coordinator-local" / "memo-outbox"
    draft = outbox / "issue-six.md"
    body = "Disposable memo for the working owner's inbox.\n"
    draft.write_text(draft.read_text(encoding="utf-8").replace(_BODY_PLACEHOLDER, body),
                     encoding="utf-8")

    sent = _memo_send({"dry_run": False, "topic": "issue-six"}, repo_root=sender)

    assert sent["exit_code"] == 0 and not sent["failed"], sent
    assert sent["acted"][0]["delivery_commit_sha"]
    assert body.strip() in _delivered_text(owner)
    assert not draft.exists()
    receipt = (outbox / "sent" / "issue-six.md").read_text(encoding="utf-8")
    assert "status: sent" in receipt and canonical in receipt
    assert isinstance(resolve_receiver(str(mirror)), WireRefusal)
    assert not (mirror / "cross-repo").exists()
    mirror_link = tmp_path / "mirror-link"
    try:
        mirror_link.symlink_to(mirror, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    assert isinstance(resolve_receiver(str(mirror_link)), WireRefusal)
    assert not (mirror / "cross-repo").exists()


class TestExternalWorkspaceReceiverRefused:
    """A receiver whose repo root is inside a registered external workspace is refused."""

    def _setup(self, tmp_path, monkeypatch, repos):
        home = _make_claude_home(tmp_path, repos)
        ws = tmp_path / "ws"
        (ws / "sub" / ".git").mkdir(parents=True)
        local = home / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"
        local.write_text(
            local.read_text(encoding="utf-8")
            + f'[external_workspaces.p4_x]\npath = "{ws.as_posix()}"\n'
            + 'kind = "external-readonly"\nvcs = "p4"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CLAUDE_HOME", str(home))
        return ws

    def test_repos_alias_into_workspace_raises_naming_key(self, tmp_path, monkeypatch):
        from coordinator_core.ops.fleet._memo_resolver import ExternalWorkspaceReceiverError

        ws = self._setup(tmp_path, monkeypatch, {})
        home = Path(os.environ["CLAUDE_HOME"])
        local = home / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"
        local.write_text(
            f'"repos.gadget_repo" = "{(ws / "sub").as_posix()}"\n'
            + local.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        with pytest.raises(ExternalWorkspaceReceiverError) as exc:
            resolve_receiver_inbox("gadget-repo-em")
        assert "p4_x" in str(exc.value)
        assert exc.value.workspace_key == "p4_x"

    def test_explicit_path_inside_workspace_raises(self, tmp_path, monkeypatch):
        from coordinator_core.ops.fleet._memo_resolver import ExternalWorkspaceReceiverError

        ws = self._setup(tmp_path, monkeypatch, {})
        with pytest.raises(ExternalWorkspaceReceiverError, match="p4_x"):
            resolve_receiver_inbox(str(ws / "sub"))

    def test_ordinary_receiver_resolves_unchanged(self, tmp_path, monkeypatch):
        repo = tmp_path / "gadget"
        (repo / ".git").mkdir(parents=True)
        self._setup(tmp_path, monkeypatch, {"gadget_repo": repo})
        _, receiver_repo, _ = resolve_receiver_inbox("gadget-repo-em")
        assert receiver_repo == repo


class TestNonGitRegisteredReceiverRefused:
    def test_existing_directory_without_git_raises_naming_receiver_and_path(
        self, tmp_path, monkeypatch
    ):
        stale = tmp_path / "stale-clone"
        stale.mkdir()
        home = _make_claude_home(tmp_path, {"gadget_repo": stale}, make_checkouts=False)
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        with pytest.raises(NonGitReceiverError) as exc:
            resolve_receiver_inbox("gadget-repo-em")

        assert isinstance(exc.value, RegistryReadError)
        assert exc.value.receiver == "gadget-repo-em"
        assert exc.value.path == stale
        assert "gadget-repo-em" in str(exc.value)
        assert str(stale) in str(exc.value)
        assert "repos.gadget_repo" in str(exc.value)

    def test_missing_directory_raises(self, tmp_path, monkeypatch):
        home = _make_claude_home(
            tmp_path, {"gadget_repo": tmp_path / "never-existed"}, make_checkouts=False
        )
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        with pytest.raises(NonGitReceiverError):
            resolve_receiver_inbox("gadget-repo-em")

    def test_no_inbox_directory_is_created_under_the_non_git_root(self, tmp_path, monkeypatch):
        stale = tmp_path / "stale-clone"
        stale.mkdir()
        home = _make_claude_home(tmp_path, {"gadget_repo": stale}, make_checkouts=False)
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        with pytest.raises(NonGitReceiverError):
            resolve_receiver_inbox("gadget-repo-em")

        assert list(stale.iterdir()) == []

    def test_git_checkout_resolves_unchanged(self, tmp_path, monkeypatch):
        live = tmp_path / "live-clone"
        (live / ".git").mkdir(parents=True)
        home = _make_claude_home(tmp_path, {"gadget_repo": live}, make_checkouts=False)
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        inbox, repo, _all = resolve_receiver_inbox("gadget-repo-em")

        assert repo == live
        assert inbox == live / "cross-repo" / "inbox"

    def test_git_worktree_file_counts_as_a_checkout(self, tmp_path, monkeypatch):
        live = tmp_path / "linked-clone"
        live.mkdir()
        (live / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        home = _make_claude_home(tmp_path, {"gadget_repo": live}, make_checkouts=False)
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        _inbox, repo, _all = resolve_receiver_inbox("gadget-repo-em")

        assert repo == live

    def test_never_inbox_mirror_basename_is_left_to_the_mirror_refusal(
        self, tmp_path, monkeypatch
    ):
        mirror = tmp_path / "agent-klabauter"
        mirror.mkdir()
        home = _make_claude_home(tmp_path, {"agent_klabauter": mirror}, make_checkouts=False)
        monkeypatch.setenv("CLAUDE_HOME", str(home))

        _inbox, repo, _all = resolve_receiver_inbox("agent-klabauter-em")

        assert repo is None or not same_repo_path(repo, mirror)
        assert never_inbox_mirror_refusal("agent-klabauter-em", mirror) is not None
