"""Tests for coordinator_core.bash_guards.block_noncanonical_branch_creation.

Covers the canonical-shape deny predicate (`is_canonical_branch`, never the
looser `is_allowed_branch`), the `git branch` create-vs-rename/delete/list
discrimination by FLAG PRESENCE, compound/env-prefixed shell shapes via
`resolve_command_positions`, the "fail open on a name never actually seen"
leg (unexpanded variable, command substitution, unterminated quote), the
sanctioned-longlived-prefix carve-out, and the repo-scoping gate
(`_is_hazard_repo`).

Pure Python -- no shell spawns, no real git repo required. `resolve_git_root`
and `_is_hazard_repo` are monkeypatched on THIS module's own imported
attributes (never the upstream definitions) per this package's injection
convention.

Spec backlink: coordinator_core/bash_guards/block_noncanonical_branch_creation.py
"""

from __future__ import annotations

import subprocess
import pytest


from coordinator_core.bash_guards import block_noncanonical_branch_creation as guard
from coordinator_core.testing import git_setup
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(command, cwd="/repo"):
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": cwd,
    }


def _reason(out):
    assert out is not None, "expected a deny envelope, got a bare allow"
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


@pytest.fixture(autouse=True)
def _hazard_repo_by_default(monkeypatch):
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: "/repo")
    monkeypatch.setattr(guard, "_is_hazard_repo", lambda git_root: True)
    monkeypatch.setattr(guard, "_machine_local_registry", lambda: {})


class TestNonBashOrEmpty:
    def test_non_bash_tool_allows(self):
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "x"}}
        assert _enveloped(guard.check)(payload) is None

    def test_empty_command_allows(self):
        assert _enveloped(guard.check)(_payload("")) is None

    def test_malformed_tool_input_allows(self):
        payload = {"tool_name": "Bash", "tool_input": "not-a-dict"}
        assert _enveloped(guard.check)(payload) is None

    def test_no_creation_verb_mention_allows(self):
        assert _enveloped(guard.check)(_payload("git status && ls -la")) is None


class TestSubstrateTable:

    def test_canonical_daily_branch_passes(self):
        assert _enveloped(guard.check)(_payload("git checkout -b work/machine-b/2026-07-13")) is None

    def test_closeout_suffix_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b work/machine-b/2026-07-13-closeout")))

    def test_numeric_suffix_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b work/machine-b/2026-07-13-2")))

    def test_ci_green_suffix_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b work/machine-b/2026-07-13-ci-green")))

    def test_fix_prefix_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b fix/open-or-create-build-index-optout")))

    def test_docs_prefix_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b docs/scoped-to-memo-pins")))

    def test_mixed_case_daily_branch_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -b work/MACHINE-B/2026-07-13")))


class TestGitBranchRenameVsCreate:
    def test_branch_rename_lowercase_m_passes(self):
        assert _enveloped(guard.check)(_payload("git branch -m a b")) is None

    def test_branch_rename_uppercase_m_passes(self):
        assert _enveloped(guard.check)(_payload("git branch -M a b")) is None

    def test_branch_creation_no_start_point_denies(self):
        _reason(_enveloped(guard.check)(_payload("git branch bad-name")))

    def test_branch_creation_with_start_point_denies(self):
        _reason(_enveloped(guard.check)(_payload("git branch bad-name main")))

    def test_bare_git_branch_list_allows(self):
        assert _enveloped(guard.check)(_payload("git branch")) is None

    @pytest.mark.parametrize(
        "command",
        [
            "git branch --delete stray-fix-branch",
            "git branch --delete --force stray-fix-branch",
            "git branch --move a b",
            "git branch --copy a b",
            "git branch -c a b",
            "git branch -C a b",
            "git branch --list",
            "git branch --all",
        ],
    )
    def test_long_form_non_create_flags_allow(self, command):
        # pre-fix, the
        # short-flags-only `_BRANCH_NON_CREATE_FLAGS` set missed every
        # long-form spelling, so e.g. `git branch --delete
        # stray-fix-branch` was misclassified as a CREATION of
        # `stray-fix-branch` and denied a legitimate delete.
        assert _enveloped(guard.check)(_payload(command)) is None

    def test_branch_creation_with_force_flag_still_denies(self):
        _reason(_enveloped(guard.check)(_payload("git branch --force bad-name")))


class TestCompoundAndEnvPrefixedShapes:
    def test_compound_command_denies(self):
        _reason(_enveloped(guard.check)(_payload("cmd && git checkout -b bad")))

    def test_env_prefixed_denies(self):
        _reason(_enveloped(guard.check)(_payload("FOO=1 git checkout -b bad")))


class TestSwitchAndUppercaseFlags:
    def test_switch_lowercase_c_denies(self):
        _reason(_enveloped(guard.check)(_payload("git switch -c bad")))

    def test_switch_uppercase_c_denies(self):
        _reason(_enveloped(guard.check)(_payload("git switch -C bad")))

    def test_checkout_uppercase_b_denies(self):
        _reason(_enveloped(guard.check)(_payload("git checkout -B bad")))

    def test_switch_long_form_create_denies(self):
        # pre-fix,
        # `_SWITCH_CREATE_FLAGS` was `{-c, -C}` only, so `git switch
        # --create bad-name` bypassed the guard entirely.
        _reason(_enveloped(guard.check)(_payload("git switch --create bad-name")))

    def test_switch_long_form_force_create_denies(self):
        _reason(_enveloped(guard.check)(_payload("git switch --force-create bad-name")))


class TestSanctionedLonglivedPrefixes:
    def test_feature_prefix_passes(self):
        assert _enveloped(guard.check)(_payload("git checkout -b feature/x")) is None

    def test_release_prefix_passes(self):
        assert _enveloped(guard.check)(_payload("git checkout -b release/x")) is None

    def test_migration_prefix_passes(self):
        assert _enveloped(guard.check)(_payload("git checkout -b migration/x")) is None

    def test_prefixes_exported_for_sibling_guard(self):
        assert guard.SANCTIONED_LONGLIVED_PREFIXES == ("migration/", "release/", "feature/")


class TestDenyMessageRemediation:
    def test_remediation_names_owner_machine_date(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
        monkeypatch.setenv("COORDINATOR_MACHINE", "box1")
        reason = _reason(_enveloped(guard.check)(_payload("git checkout -b bad-name")))
        assert "git checkout -b alice/box1/" in reason

    def test_owner_prefixed_branch_passes_beside_legacy(self):
        assert _enveloped(guard.check)(_payload("git checkout -b alice/box1/2026-07-13")) is None
        assert _enveloped(guard.check)(_payload("git checkout -b work/box1/2026-07-13")) is None

    def test_remediation_offers_checkout_dash_b(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
        # pre-fix, the
        # message offered bare `git checkout <name>`, which errors with
        # "did not match any file(s) known to git" in the common case:
        # this deny fires while the user is CREATING a branch, so today's
        # canonical branch usually doesn't exist as a ref yet either.
        reason = _reason(_enveloped(guard.check)(_payload("git checkout -b bad-name")))
        assert "git checkout -b alice/" in reason


class TestRepoScoping:
    def test_out_of_scope_repo_allows_unconditionally(self, monkeypatch):
        monkeypatch.setattr(guard, "_is_hazard_repo", lambda git_root: False)
        assert _enveloped(guard.check)(_payload("git checkout -b fix/foo")) is None


class TestPowerShellIdiomDialectNeutral:
    """C4a (guard-dialect-coverage.md row 1): this guard gates on
    `token_matches_binary(tokens[0], "git")` -- the external `git` exe,
    byte-identical in both shell dialects. A PowerShell-typed caller invokes
    the SAME `git checkout -b <name>`/`git switch -c <name>` argv; the
    dialect-flavored surface is the STATEMENT SEPARATOR (`;`, PowerShell's
    idiomatic chain operator, vs bash's `&&`) and the env-assignment prefix
    shape (`$env:NAME = 'value';`, vs bash `NAME=value`). Both route through
    the SAME `resolve_command_positions` tokenizer today (no `_dialect.py`
    wiring exists in this module -- confirmed by grep), so this pins that
    the verdict does not change when the surrounding shell idiom does.

    Spec backlink: docs/reference/guard-dialect-coverage.md row 1 (C4a).
    """

    def test_semicolon_chained_powershell_style_denies(self):
        _reason(_enveloped(guard.check)(_payload("Get-Location; git checkout -b bad-name")))

    def test_dollar_env_prefix_powershell_style_fails_open_same_as_bash(self):
        assert _enveloped(guard.check)(_payload('git checkout -b "$env:BRANCH_NAME"')) is None

    def test_canonical_daily_branch_still_passes_under_semicolon_chain(self):
        assert _enveloped(guard.check)(
            _payload("Get-Location; git checkout -b work/machine-b/2026-07-13")
        ) is None


class TestActualPowerShellToolName:
    """2026-08-19 subagent-boundary MATCHERS widening: the class above
    issues PowerShell-shaped text through `tool_name: "Bash"`, which per
    docs/reference/guard-tool-name-membership.md proves detection only, not
    that this guard is reached at all under a genuine PowerShell-tool
    payload -- the exact bypass this widening closes. This pins the real
    gate with `tool_name` actually set to `"PowerShell"`.
    """

    def test_denies_via_actual_powershell_tool_name(self):
        p = _payload("git checkout -b bad-name")
        p["tool_name"] = "PowerShell"
        _reason(_enveloped(guard.check)(p))


class TestFailOpenOnUnreadableName:
    def test_unexpanded_shell_variable_passes(self):
        assert _enveloped(guard.check)(_payload('git checkout -b "$BRANCH"')) is None

    def test_command_substitution_passes(self):
        assert _enveloped(guard.check)(_payload('git checkout -b "$(date +%F)"')) is None

    def test_unterminated_quote_passes(self):
        assert _enveloped(guard.check)(_payload('git checkout -b "unterminated')) is None

    def test_partial_substitution_quoted_form_passes(self):
        assert _enveloped(guard.check)(
            _payload('git checkout -b "work/machine-b/$(date +%F)"')
        ) is None

    def test_partial_substitution_unquoted_form_passes(self):
        assert _enveloped(guard.check)(
            _payload("git checkout -b work/machine-b/$(date +%F)")
        ) is None


class TestDesignatedDayBranch:

    def test_designated_branch_name_passes_whatever_its_shape(self, monkeypatch):
        import coordinator_core.daily_branch as daily_branch

        monkeypatch.setattr(
            daily_branch, "read_configured_day_branch",
            lambda root: "claude/compassionate-pascal-98ncw7",
        )
        assert _enveloped(guard.check)(
            _payload("git checkout -b claude/compassionate-pascal-98ncw7")
        ) is None

    def test_non_designated_noncanonical_name_still_denied(self, monkeypatch):
        import coordinator_core.daily_branch as daily_branch

        monkeypatch.setattr(
            daily_branch, "read_configured_day_branch",
            lambda root: "claude/compassionate-pascal-98ncw7",
        )
        out = _enveloped(guard.check)(_payload("git checkout -b fix/some-bug"))
        assert "not canonical" in _reason(out)


class TestDenies:
    def test_letter_suffixed_day_branch_is_denied(self):
        out = _enveloped(guard.check)(_payload("git checkout -b work/machine-b/2026-10-02k"))
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "deny"
        assert "work/machine-b/2026-10-02k" in hso["permissionDecisionReason"]

    def test_canonical_day_branch_is_not_denied(self):
        assert _enveloped(guard.check)(_payload("git branch feature/thing")) is None


def _git_init(path, origin=None):
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    git_setup.run(["git", "init", "-q", str(path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if origin:
        git_setup.run(
            ["git", "-C", str(path), "remote", "add", "origin", origin], check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return path


class TestPublishMirrorReleaseBranch:
    COMMANDS = ("git switch -c candidate", "git checkout -b candidate")

    def test_admitted_in_registered_mirror(self, monkeypatch, tmp_path):
        mirror = _git_init(tmp_path / "mirror")
        dest = mirror / "dist" / "toplevel"
        dest.mkdir(parents=True)
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(mirror))
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [str(dest)])
        for cmd in self.COMMANDS:
            assert _enveloped(guard.check)(_payload(cmd, cwd=str(mirror))) is None

    def test_admitted_in_isolated_clone_sharing_mirror_origin(self, monkeypatch, tmp_path):
        url = "https://example.invalid/pub.git"
        mirror = _git_init(tmp_path / "mirror", origin=url)
        clone = _git_init(tmp_path / "clone", origin=url)
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(clone) if cwd == str(clone) else str(mirror))
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [str(mirror)])
        assert _enveloped(guard.check)(
            _payload("git switch -c candidate", cwd=str(clone))
        ) is None

    def test_refused_in_ordinary_tree_with_route_named(self, monkeypatch, tmp_path):
        mirror = _git_init(tmp_path / "mirror", origin="https://example.invalid/pub.git")
        ordinary = _git_init(tmp_path / "work", origin="https://example.invalid/other.git")
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(ordinary) if cwd == str(ordinary) else str(mirror))
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [str(mirror)])
        for cmd in self.COMMANDS:
            reason = _reason(_enveloped(guard.check)(_payload(cmd, cwd=str(ordinary))))
            assert "registered publish mirror or isolated release clone" in reason

    def test_unresolvable_registry_keeps_refusal(self, monkeypatch, tmp_path):
        mirror = _git_init(tmp_path / "mirror")
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(mirror))
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [])
        assert "not canonical" in _reason(
            _enveloped(guard.check)(_payload("git switch -c candidate", cwd=str(mirror)))
        )

    def test_other_branch_still_refused_in_mirror(self, monkeypatch, tmp_path):
        mirror = _git_init(tmp_path / "mirror")
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(mirror))
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [str(mirror)])
        assert "not canonical" in _reason(
            _enveloped(guard.check)(_payload("git switch -c fix/foo", cwd=str(mirror)))
        )

    def test_candidate_not_in_longlived_prefixes(self):
        assert not any(
            "candidate".startswith(p) for p in guard.SANCTIONED_LONGLIVED_PREFIXES
        )

    def test_dest_in_nested_repo_does_not_admit_enclosing_tree(self, monkeypatch, tmp_path):
        ordinary = _git_init(tmp_path / "work", origin="https://example.invalid/other.git")
        nested = _git_init(tmp_path / "work" / "nested", origin="https://example.invalid/pub.git")
        monkeypatch.setattr(
            guard,
            "resolve_git_root",
            lambda cwd=None: str(nested) if cwd == str(nested) else str(ordinary),
        )
        monkeypatch.setattr(guard, "_registered_publish_dests", lambda: [str(nested)])
        assert "not canonical" in _reason(
            _enveloped(guard.check)(_payload("git switch -c candidate", cwd=str(ordinary)))
        )

    def test_registry_load_failure_fails_to_refusal(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("registry unreadable")

        import coordinator.lib.percolate.resolve_target as rt

        monkeypatch.undo()
        guard._percolate_module("targets")  # trap: targets binds resolve_machine_local_bin at first import; importing it under the patch leaks boom into later tests
        monkeypatch.setattr(rt, "resolve_machine_local_bin", boom)
        assert guard._machine_local_registry() == {}
        assert guard._registered_publish_dests() == []

    def test_published_engine_shape_admits_other_repo_same_origin_clone(
        self, monkeypatch, tmp_path
    ):
        engine = tmp_path / "engine" / "coordinator_core" / "bash_guards"
        engine.mkdir(parents=True)
        assert not (engine.parents[1] / "setup").exists()
        monkeypatch.setattr(guard, "__file__", str(engine / "block_noncanonical_branch_creation.py"))
        url = "https://github.com/example/agent-coordinator.git"
        mirror = _git_init(tmp_path / "agent-coordinator", origin=url)
        clone = _git_init(tmp_path / "release-clone", origin="https://github.com/Example/agent-coordinator")
        other = _git_init(tmp_path / "other", origin="https://github.com/example/unrelated.git")
        monkeypatch.setattr(
            guard,
            "_machine_local_registry",
            lambda: {
                "publish.mirrors.agent_klabauter.path": str(tmp_path / "absent"),
                "publish.mirrors.agent_coordinator.path": str(mirror),
                "publish.mirrors.agent_coordinator.remote": url,
            },
        )
        roots = {str(clone): str(clone), str(other): str(other)}
        monkeypatch.setattr(
            guard, "resolve_git_root", lambda cwd=None: roots.get(cwd, cwd)
        )
        assert guard._registered_publish_dests() == [
            str(tmp_path / "absent"),
            str(mirror),
        ]
        assert _enveloped(guard.check)(
            _payload("git switch -c candidate", cwd=str(clone))
        ) is None
        assert "not canonical" in _reason(
            _enveloped(guard.check)(_payload("git switch -c candidate", cwd=str(other)))
        )

    def test_registered_remote_admits_without_local_mirror_checkout(
        self, monkeypatch, tmp_path
    ):
        clone = _git_init(tmp_path / "clone", origin="git@github.com:example/pub.git")
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(clone))
        monkeypatch.setattr(
            guard,
            "_machine_local_registry",
            lambda: {"publish.mirrors.pub.remote": "https://github.com/example/pub.git"},
        )
        assert _enveloped(guard.check)(
            _payload("git switch -c candidate", cwd=str(clone))
        ) is None

    @pytest.mark.parametrize(
        "a,b",
        [
            ("https://github.com/o/r.git", "git@github.com:o/r"),
            ("HTTPS://GitHub.com/o/r/", "ssh://git@github.com/o/r.git"),
        ],
    )
    def test_origin_normalisation_equates_url_forms(self, a, b):
        assert guard._normalize_origin(a) == guard._normalize_origin(b) != ""

    def test_setup_dirs_resolved_with_explicit_portable_despite_env_override(
        self, monkeypatch, tmp_path
    ):
        engine = tmp_path / "engine" / "coordinator_core" / "bash_guards"
        engine.mkdir(parents=True)
        monkeypatch.setattr(guard, "__file__", str(engine / "block_noncanonical_branch_creation.py"))
        doe = tmp_path / "doe"
        (doe / "setup").mkdir(parents=True)
        (doe / "setup" / "publish-targets.portable").write_text(
            "ac|flat-mirror|dist|%s|\n" % (tmp_path / "ac")
        )
        mak = tmp_path / "mak"
        (mak / "setup").mkdir(parents=True)
        override = mak / "setup" / "publish-targets.portable"
        override.write_text("ak|flat-mirror|dist|%s|\n" % (tmp_path / "ak"))
        monkeypatch.setenv("PORTABLE_TARGETS_FILE", str(override))
        monkeypatch.setattr(
            guard,
            "_machine_local_registry",
            lambda: {"repos.content_root": str(doe), "repos.agent_klabauter": str(mak)},
        )
        dests = guard._registered_publish_dests()
        assert str(tmp_path / "ac") in dests
        assert str(tmp_path / "ak") in dests
        assert len(dests) == len(set(dests))

    def test_verdict_dumps_registry_once(self, monkeypatch, tmp_path):
        calls = []
        mirror = _git_init(tmp_path / "m", origin="https://github.com/o/r.git")
        clone = _git_init(tmp_path / "c", origin="git@github.com:o/r")
        monkeypatch.setattr(
            guard,
            "_machine_local_registry",
            lambda: calls.append(1) or {
                "publish.mirrors.r.path": str(mirror),
                "publish.mirrors.r.remote": "https://github.com/o/r.git",
            },
        )
        monkeypatch.setattr(guard, "resolve_git_root", lambda cwd=None: str(cwd))
        assert guard._is_publish_mirror(str(clone)) is True
        assert len(calls) == 1

    def test_origin_normalisation_keeps_distinct_repos_apart(self):
        assert guard._normalize_origin("https://github.com/o/r.git") != guard._normalize_origin(
            "https://github.com/o/r2.git"
        )


def test_percolate_module_falls_back_to_engine_lib_when_source_tree_import_fails(
    monkeypatch, tmp_path
):
    import importlib
    import sys
    import types

    engine = tmp_path / "engine"
    (engine / "lib" / "percolate").mkdir(parents=True)
    (engine / "lib" / "percolate" / "__init__.py").write_text("")
    (engine / "lib" / "percolate" / "probe_mod.py").write_text("MARK = 'lib-fallback'\n")
    fake_file = engine / "coordinator_core" / "bash_guards" / "guard.py"
    monkeypatch.setattr(guard, "__file__", str(fake_file))

    real_import = importlib.import_module
    seen = []

    def fake_import(name, *args, **kwargs):
        seen.append(name)
        if name.startswith("coordinator.lib.percolate."):
            raise ImportError("source tree absent")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for stale in [m for m in sys.modules if m == "percolate" or m.startswith("percolate.")]:
        monkeypatch.delitem(sys.modules, stale)
    for name in ("percolate", "percolate.probe_mod"):  # recorded, so the teardown drops the fake package
        monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.delitem(sys.modules, name)

    mod = guard._percolate_module("probe_mod")

    assert mod.MARK == "lib-fallback"
    assert seen[0] == "coordinator.lib.percolate.probe_mod"
    assert str((engine / "lib").resolve()) in sys.path
    assert isinstance(mod, types.ModuleType)
