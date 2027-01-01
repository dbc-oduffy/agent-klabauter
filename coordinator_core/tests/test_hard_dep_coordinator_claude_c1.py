"""Regression pin for AC1 — coordinator-claude flipped soft -> hard.

PM ruling 2026-08-03, verbatim: "klabauter-agent-klabauter is useless without
DoE/coordinator-claude to wire into, it's a 100% hard dep for us." No DR
ever ratified `soft` — it traced only to the prose of
docs/plans/2026-07-04-agent-klabauter-install-and-doctor-system.md, which authored
docs/install/agent-install-manifest.json. This chunk SETTLES that open
question rather than reversing a ratified one.

TWO sites, tested independently here because they do not share an
implementation:
  (a) docs/install/agent-install-manifest.json declares
      direct_deps[coordinator-claude].severity: hard — checked by
      `test_manifest_declares_coordinator_claude_severity_hard` below (a
      thin data-shape assertion; the interesting behavior is (b)).
  (b) coordinator_core.ops.setup_chain_walker.consent_gate — asserted by
      test on the CODE (90/93), never merely non-zero, per the contract:
      a test accepting any failure would pass on an unrelated crash.

ALSO covers the divergent-resolution gap: `setup_chain_walker.dep_probe` must
consult the manifest's own `configurable_locations[].override.{flag,env}`
ladder. Case 3 below pins it: coordinator-claude resolvable ONLY via
COORDINATOR_CLAUDE_ROOT / --coordinator-root (no sibling clone present) must
exit 0 (i.e. not land in the hard set) from the walker.

Spec backlink: pln-install-chain-install-md-for-m-c6fd94
  chunk C1 (AC1)

Negative-spec: does not touch project-rag's or example-game-repo's severity for
their own agent-klabauter dep declarations — different repos, different owners.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import setup_chain_walker as scw

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_MANIFEST_PATH = _REPO_ROOT / "docs" / "install" / "agent-install-manifest.json"


@pytest.fixture(autouse=True)
def _drop_settings_home_override(monkeypatch):
    """Neutralise ``COORDINATOR_SETTINGS_HOME`` for every test in this module.

    The dep probe resolves through settings-home (the ladder's content-root
    pointer rung). ``_settings_home.settings_home()`` prefers
    ``COORDINATOR_SETTINGS_HOME`` over USERPROFILE and the suite-root home
    quarantine (``coordinator_core/conftest.py::_quarantine_real_home``) does
    not clear it, so on a box where an operator exports it these cases probe
    against the operator's REAL settings home.
    """
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)


# ---------------------------------------------------------------------------
# (a) manifest declaration
# ---------------------------------------------------------------------------


def test_manifest_declares_coordinator_claude_severity_hard():
    data = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    dep = next(d for d in data["direct_deps"] if d["id"] == "coordinator-claude")
    assert dep["severity"] == "hard"


# ---------------------------------------------------------------------------
# (b) coordinator_core.ops.setup_chain_walker.consent_gate — the walker's
# own enforcement site. Uses a synthetic manifest (not the real one) so the
# fixture controls sibling-dir presence/absence deterministically — never
# moves/creates/deletes a real clone anywhere on this machine.
# ---------------------------------------------------------------------------


def _ladder_manifest(tmp_path: Path) -> tuple[Path, Path]:
    """A synthetic manifest declaring coordinator-claude as a hard dep with
    the SAME configurable_locations shape the real manifest carries — the
    ladder `dep_probe` must consult: --coordinator-root flag ->
    COORDINATOR_CLAUDE_ROOT env -> ../agent-coordinator sibling default."""
    coord_dep = {
        "id": "coordinator-claude",
        "severity": "hard",
        "sibling_dir_name": "agent-coordinator",
        "upstream_url": "https://github.com/dbc-oduffy/agent-coordinator",
        "functional_probe": {
            "kind": "file_exists_any",
            "paths": [".claude-plugin/plugin.json", "coordinator/.claude-plugin/plugin.json"],
        },
    }
    manifest = {
        "direct_deps": [coord_dep],
        "configurable_locations": [
            {
                "name": "coordinator_root",
                "dependency_id": "coordinator-claude",
                "default": "../agent-coordinator",
                "override": {
                    "flag": "--coordinator-root",
                    "env": "COORDINATOR_CLAUDE_ROOT",
                },
            }
        ],
    }
    repo_root = tmp_path / "agent-klabauter-repo"
    manifest_dir = repo_root / "docs" / "install"
    manifest_dir.mkdir(parents=True)
    manifest_path = manifest_dir / "agent-install-manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    return repo_root, manifest_path


def test_walker_consent_gate_hard_dep_missing_exits_90(tmp_path, monkeypatch):
    """Case 1: coordinator-claude missing (no sibling clone, no override) —
    consent_gate must raise the walker's own _SetupError(90), asserted on
    the CODE, not merely on non-zero."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog"])
    repo_root, manifest_path = _ladder_manifest(tmp_path)
    with pytest.raises(scw._SetupError) as exc_info:
        scw.consent_gate(False, False, True, manifest_path, repo_root, tmp_path)
    assert exc_info.value.code == 90


def test_walker_consent_gate_hard_dep_broken_exits_90(tmp_path, monkeypatch):
    """coordinator-claude sibling present but functional probe fails
    (present-but-broken) is ALSO a hard-set entry — the walker's own
    severity-driven contract (no code change expected here; confirmed by
    test rather than by reading, per the chunk body)."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog"])
    repo_root, manifest_path = _ladder_manifest(tmp_path)
    (repo_root.parent / "agent-coordinator").mkdir(parents=True)
    # sibling dir exists but neither functional-probe file is present.
    with pytest.raises(scw._SetupError) as exc_info:
        scw.consent_gate(False, False, True, manifest_path, repo_root, tmp_path)
    assert exc_info.value.code == 90


def test_walker_consent_gate_half_passed_override_exits_93(tmp_path, monkeypatch):
    """Case 2: only one of the override-flag pair supplied -> exit 93,
    regardless of dep status."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog"])
    repo_root, manifest_path = _ladder_manifest(tmp_path)
    with pytest.raises(scw._SetupError) as exc_info:
        scw.consent_gate(True, False, True, manifest_path, repo_root, tmp_path)
    assert exc_info.value.code == 93
    with pytest.raises(scw._SetupError) as exc_info:
        scw.consent_gate(False, True, True, manifest_path, repo_root, tmp_path)
    assert exc_info.value.code == 93


def test_walker_consent_gate_ladder_env_override_no_sibling_passes(tmp_path, monkeypatch):
    """Case 3: coordinator-claude resolvable ONLY via COORDINATOR_CLAUDE_ROOT
    (no sibling clone present) must NOT land in the hard set — this failed
    before dep_probe's ladder fix (it resolved purely on
    repo_root.parent / sibling_dir_name)."""
    repo_root, manifest_path = _ladder_manifest(tmp_path)
    override_root = tmp_path / "elsewhere-coord-env"
    (override_root / ".claude-plugin").mkdir(parents=True)
    (override_root / ".claude-plugin" / "plugin.json").write_text("{}")
    monkeypatch.setenv("COORDINATOR_CLAUDE_ROOT", str(override_root))
    monkeypatch.setattr(sys, "argv", ["prog"])
    assert not (repo_root.parent / "agent-coordinator").is_dir()

    scw.consent_gate(False, False, True, manifest_path, repo_root, tmp_path)  # must not raise
    assert scw.dep_probe("coordinator-claude", manifest_path, repo_root) == "present"


def test_walker_consent_gate_ladder_flag_override_no_sibling_passes(tmp_path, monkeypatch):
    """Case 3, flag form: --coordinator-root, no sibling clone present."""
    repo_root, manifest_path = _ladder_manifest(tmp_path)
    override_root = tmp_path / "elsewhere-coord-flag"
    (override_root / "coordinator" / ".claude-plugin").mkdir(parents=True)
    (override_root / "coordinator" / ".claude-plugin" / "plugin.json").write_text("{}")
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog", "--coordinator-root", str(override_root)])
    assert not (repo_root.parent / "agent-coordinator").is_dir()

    scw.consent_gate(False, False, True, manifest_path, repo_root, tmp_path)  # must not raise
    assert scw.dep_probe("coordinator-claude", manifest_path, repo_root) == "present"


def test_walker_dep_probe_no_configurable_location_falls_back_to_sibling(tmp_path, monkeypatch):
    """Negative-spec: a dep the manifest declares no configurable_locations
    entry for (e.g. an ordinary plugin-to-plugin dep) still resolves via the
    old sibling-dir-only behaviour — the ladder generalization must not
    special-case "coordinator-claude" in walker code, and must not break a
    dep with no override surface of its own."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog"])
    dep = {
        "id": "some-other-dep",
        "severity": "hard",
        "sibling_dir_name": "sib-no-ladder",
        "functional_probe": {"kind": "sibling_dir_exists"},
    }
    manifest = {
        "direct_deps": [dep],
        "configurable_locations": [
            {
                "name": "coordinator_root",
                "dependency_id": "coordinator-claude",
                "override": {"flag": "--coordinator-root", "env": "COORDINATOR_CLAUDE_ROOT"},
            }
        ],
    }
    repo_root = tmp_path / "agent-klabauter-repo2"
    manifest_dir = repo_root / "docs" / "install"
    manifest_dir.mkdir(parents=True)
    manifest_path = manifest_dir / "agent-install-manifest.json"
    manifest_path.write_text(json.dumps(manifest))

    assert scw.dep_probe("some-other-dep", manifest_path, repo_root) == "missing"
    (tmp_path / "sib-no-ladder").mkdir()
    assert scw.dep_probe("some-other-dep", manifest_path, repo_root) == "present"


class TestUpstreamUrlSiblingFallback:
    """The repoint-is-one-field property C7/C9/C10 ask sibling repos to rely on.

    `dep_probe` resolves on `sibling_dir_name`; `upstream_url` only builds the
    remediation hint. Without the URL-basename fallback, a consumer who
    repoints `upstream_url` alone leaves an external adopter cloning
    `<url-basename>` while the walker hunts the stale `sibling_dir_name` —
    missing, with a hint looping them back to the URL they already cloned.
    """

    @staticmethod
    def _manifest(tmp_path, sibling_dir_name, upstream_url):
        import json

        repo_root = tmp_path / "consumer"
        (repo_root / "docs" / "install").mkdir(parents=True)
        manifest_path = repo_root / "docs" / "install" / "agent-install-manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "agent_install_contract_version": 3,
                    "repo_id": "consumer",
                    "direct_deps": [
                        {
                            "id": "the-engine",
                            "severity": "hard",
                            "sibling_dir_name": sibling_dir_name,
                            "upstream_url": upstream_url,
                            "functional_probe_kind": "sibling_dir_exists",
                        }
                    ],
                }
            )
        )
        return repo_root, manifest_path

    def test_declared_sibling_dir_still_wins_when_present(self, tmp_path):
        from coordinator_core.ops.setup_chain_walker import dep_probe

        repo_root, manifest_path = self._manifest(
            tmp_path, "agent-klabauter", "https://github.com/dbc-oduffy/agent-klabauter"
        )
        (tmp_path / "agent-klabauter").mkdir()
        assert dep_probe("the-engine", manifest_path, repo_root) == "present"

    def test_upstream_url_basename_resolves_when_declared_name_absent(self, tmp_path):
        from coordinator_core.ops.setup_chain_walker import dep_probe

        repo_root, manifest_path = self._manifest(
            tmp_path, "agent-klabauter", "https://github.com/dbc-oduffy/agent-klabauter"
        )
        (tmp_path / "agent-klabauter").mkdir()
        assert dep_probe("the-engine", manifest_path, repo_root) == "present"

    def test_dot_git_suffix_is_stripped(self, tmp_path):
        from coordinator_core.ops.setup_chain_walker import dep_probe

        repo_root, manifest_path = self._manifest(
            tmp_path, "agent-klabauter", "https://github.com/dbc-oduffy/agent-klabauter.git"
        )
        (tmp_path / "agent-klabauter").mkdir()
        assert dep_probe("the-engine", manifest_path, repo_root) == "present"

    def test_still_missing_when_neither_name_is_on_disk(self, tmp_path):
        from coordinator_core.ops.setup_chain_walker import dep_probe

        repo_root, manifest_path = self._manifest(
            tmp_path, "agent-klabauter", "https://github.com/dbc-oduffy/agent-klabauter"
        )
        assert dep_probe("the-engine", manifest_path, repo_root) == "missing"

    def test_no_upstream_url_falls_back_to_prior_behaviour(self, tmp_path):
        from coordinator_core.ops.setup_chain_walker import dep_probe

        repo_root, manifest_path = self._manifest(tmp_path, "agent-klabauter", "")
        assert dep_probe("the-engine", manifest_path, repo_root) == "missing"
        (tmp_path / "agent-klabauter").mkdir()
        assert dep_probe("the-engine", manifest_path, repo_root) == "present"
