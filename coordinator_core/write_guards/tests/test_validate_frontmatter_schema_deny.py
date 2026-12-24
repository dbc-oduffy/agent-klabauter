"""Behavioral tests for
coordinator_core.write_guards.validate_frontmatter_schema_deny — the
CLASS=hard-deny leg of the fan-in split of DoE's
validate-frontmatter-schema.py PreToolUse hook.

Requires the sibling coordinator-content-repo checkout (for coordinator/schemas/ and the
registry manifest) — skipped entirely when absent, mirroring the advisory
sibling's suite and the coordinator_core.testing.content_root convention.

`read_content_root` is monkeypatched to the resolved sibling root for
every test (rather than relying on REPO_CONTENT_ROOT / machine-local at test
time) so the suite is deterministic regardless of this machine's registry
state.

Covers: non-write-tool/non-dict-tool_input passthrough, content-root-unresolvable
fail-open, the four UNCONDITIONAL denies (own-inbox misplacement, lineage-
reachability hard-reject, grouping-approval scope-cut, D3 out-of-enum
handoff `kind`) firing regardless of COORDINATOR_SCHEMA_STRICT, every
warn-by-default path (schema validation, mislocated-memo offer,
routing-mismatch offer, scaffold offer) staying silent by default (the
advisory sibling renders it) and — per the 2026-08-06 warn-not-block ruling
(docs/plans/2026-08-06-apply-guard-class-census.md C15) — rendering an
`additionalContext` WARNING of its own (never a deny) under
COORDINATOR_SCHEMA_STRICT=1, exactly when the advisory sibling stands down
for that same finding, a mutual-exclusivity smoke test against the advisory
sibling across a representative payload set, and the module contract
(CLASS/MATCHERS/PRIORITY).

Spec backlink: coordinator-content-repo:pln-hook-fan-in-fold-the-pretoolus-27c1e9 § C10
Source: coordinator-content-repo coordinator/hooks/scripts/validate-frontmatter-schema.py
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import os

import pytest

import yaml

from coordinator_core.frontmatter.schema_validate import compute_grouping_digest
from coordinator_core.testing import git_setup
from coordinator_core.testing.content_root import content_root_and_present
from coordinator_core.write_guards import _schema_cache as schema_cache
from coordinator_core.write_guards import validate_frontmatter_schema_advisory as advisory_guard
from coordinator_core.write_guards import validate_frontmatter_schema_deny as guard
from coordinator_core.win_portability import no_console_creationflags

_content_root, _doe_present = content_root_and_present()

# Real-git spawn is load-bearing: `_init_repo` builds a real git repo whose
# lineage-reachability the deny guard's unconditional hard-reject reads
# directly -- a mocked git would not prove the reachability check fires
# against real commit ancestry. Per-test isolation via tmp_path fixtures,
# not hoisted. The spawn ratchet's `_BASELINE` is shrink-only pre-existing
# residue and is explicitly not the route for this file --
# coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


@pytest.fixture(autouse=True)
def _fresh_schema_cache():
    schema_cache.clear()
    yield
    schema_cache.clear()


@pytest.fixture(autouse=True)
def _pin_content_root(monkeypatch):
    if not _doe_present:
        pytest.skip("sibling coordinator-content-repo checkout not found")
    monkeypatch.setattr(guard, "read_content_root", lambda: _content_root)
    monkeypatch.setattr(advisory_guard, "read_content_root", lambda: _content_root)


def _payload(tool_name, file_path, cwd, **tool_input_extra):
    tool_input = {"file_path": file_path}
    tool_input.update(tool_input_extra)
    return {"tool_name": tool_name, "tool_input": tool_input, "cwd": cwd}


def _assert_deny_shape(result: dict) -> str:
    hso = result["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    assert "additionalContext" not in hso
    assert set(hso.keys()) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    return hso["permissionDecisionReason"]


def _assert_advisory_shape(result: dict) -> str:
    """2026-08-06 ruling (docs/plans/2026-08-06-apply-guard-class-census.md
    C15): every formerly COORDINATOR_SCHEMA_STRICT=1-upgraded deny leg now
    renders this shape instead — an `additionalContext` warning, never a
    `permissionDecision`, so a strict-mode schema-shaped finding never
    throws away the write attempt that triggered it.
    """
    hso = result["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hso
    assert set(hso.keys()) == {"hookEventName", "additionalContext"}
    return hso["additionalContext"]


class TestModuleContract:
    def test_class_matchers_priority(self):
        assert guard.CLASS == "hard-deny"
        assert guard.MATCHERS == ["Write", "Edit", "MultiEdit"]
        assert guard.PRIORITY == 5


class TestGateOnToolAndPayloadShape:
    def test_non_guarded_tool_passes_through(self, tmp_path):
        assert guard.check(_payload("Read", str(tmp_path / "x.md"), str(tmp_path))) is None

    def test_tool_input_not_dict_passes_through(self):
        assert guard.check({"tool_name": "Write", "tool_input": "nope"}) is None

    def test_missing_file_path_passes_through(self, tmp_path):
        assert guard.check({"tool_name": "Write", "tool_input": {}, "cwd": str(tmp_path)}) is None

    def test_content_root_unresolvable_fails_open(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "read_content_root", lambda: None)
        result = guard.check(
            _payload("Write", str(tmp_path / "state" / "handoffs" / "x.md"), str(tmp_path),
                     content="---\ntitle: t\n---\nbody")
        )
        assert result is None


class TestSchemaCorpusResolutionWithDoeSiblingAbsent:
    """AC2 (docs/plans/2026-08-06-repoint-write-enforcement-at-vendored-corpus.md):
    the deny guard still validates against the schema corpus with the DoE
    sibling completely unreachable — closing the fail-open-on-missing-
    sibling hole the plan's Problem section names, because the schema
    corpus now ships in-repo (vendored) rather than being read from DoE-
    claude's live working tree. Only manifest-DERIVED behaviour (memo
    routing, scaffold offers) is expected to degrade when the sibling is
    absent — schema-shape validation, lineage-reachability, and the other
    unconditional denies must not.
    """

    def _absent_content_root(self, monkeypatch):
        # Simulate absence via the resolver, never by touching/moving the
        # real sibling checkout — see plan C2's "never by moving the real
        # clone" instruction.
        monkeypatch.setattr(guard, "read_content_root", lambda: None)

    def test_schema_shape_violation_still_warns_under_strict_with_sibling_absent(
        self, tmp_path, monkeypatch
    ):
        """2026-08-06 ruling: a schema-shape violation warns, never blocks —
        this still exercises the vendored-corpus-with-sibling-absent property
        (AC2), just against the new advisory shape."""
        self._absent_content_root(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "handoff:" in reason

    def test_fully_conformant_handoff_still_passes_with_sibling_absent(self, tmp_path, monkeypatch):
        self._absent_content_root(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fm = (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: none\ncategory: infra\nsummary: a one-line summary\n---\nold"
        )
        fp.write_text(fm, encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old", new_string="new")
        )
        assert result is None

    def test_context_still_resolves_vendored_schemas_dir_with_sibling_absent(self, monkeypatch):
        self._absent_content_root(monkeypatch)
        ctx = guard._load_context()
        assert ctx is not None
        assert ctx.schemas_dir == guard._VENDORED_SCHEMAS_DIR
        # Manifest-derived fields degrade to empty defaults, never a crash.
        assert ctx.manifest == {}
        assert ctx.central_em_ids == set()
        assert ctx.central_canonical_id is None


class TestSchemaCorpusSourcePinned:
    """AC3: pins the resolution SOURCE, not just behaviour — a behavioural
    test alone would silently pass again the moment DoE's live corpus and
    agent-klabauter's vendored copy happen to agree, exactly the trap the plan names.
    Asserts the guard's resolved schemas directory is the in-repo vendored
    path and is never derived from `read_content_root()`.
    """

    def test_resolved_schemas_dir_is_the_vendored_in_repo_path(self):
        ctx = guard._load_context()
        assert ctx is not None
        expected = (
            Path(guard.__file__).resolve().parents[1] / "frontmatter" / "schemas"
        )
        assert ctx.schemas_dir == expected
        assert ctx.schemas_dir.is_dir()

    def test_resolved_schemas_dir_does_not_move_when_content_root_changes(self, tmp_path, monkeypatch):
        # A re-point at ANY content_root value (real, fake, or absent) must never
        # change the resolved schema corpus -- pinning the SOURCE, not merely
        # today's behavioural agreement between the two corpora.
        fake_content_root = str(tmp_path / "not-a-real-coordinator-content-repo-checkout")
        monkeypatch.setattr(guard, "read_content_root", lambda: fake_content_root)
        ctx = guard._load_context()
        assert ctx is not None
        assert ctx.schemas_dir == guard._VENDORED_SCHEMAS_DIR
        assert "coordinator" not in ctx.schemas_dir.parts

    def test_resolved_schemas_dir_is_never_derived_from_read_content_root(self):
        ctx = guard._load_context()
        assert ctx is not None
        # The vendored corpus lives under agent-klabauter's own frontmatter/ tree,
        # never under the coordinator-content-repo sibling's coordinator/schemas/.
        assert str(ctx.schemas_dir) != str(Path(_content_root) / "coordinator" / "schemas")
        assert ctx.schemas_dir.resolve().is_relative_to(
            Path(guard.__file__).resolve().parents[1]
        )


class TestTornWriteRetry:
    """DoE's schema corpus and registry manifest are read from the sibling
    checkout's LIVE working tree on every check() — a concurrent session can
    leave a torn/partial JSON file mid-write. `_retry_on_transient_read_failure`
    narrows that race without changing the guard's fail-open contract once
    every attempt is exhausted.
    """

    def _present_path(self, tmp_path):
        """A path that exists, so the retry loop is in play (presence is
        the discriminator the helper checks — the retry tests below are
        exercising the "present but unparseable" branch, not the absent
        one)."""
        p = tmp_path / "present.json"
        p.write_text("{}", encoding="utf-8")
        return p

    def test_recovers_from_a_transient_failure_within_budget(self, tmp_path):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < guard._TORN_WRITE_RETRY_ATTEMPTS:
                raise ValueError("Expecting value: line 1 column 1 (char 0)")
            return "ok"

        assert guard._retry_on_transient_read_failure(flaky, exists_path=self._present_path(tmp_path)) == "ok"
        assert calls["n"] == guard._TORN_WRITE_RETRY_ATTEMPTS

    def test_reraises_the_last_exception_once_attempts_are_exhausted(self, tmp_path):
        calls = {"n": 0}

        def always_broken():
            calls["n"] += 1
            raise ValueError(f"torn write #{calls['n']}")

        with pytest.raises(ValueError, match="torn write #3"):
            guard._retry_on_transient_read_failure(always_broken, exists_path=self._present_path(tmp_path))
        assert calls["n"] == guard._TORN_WRITE_RETRY_ATTEMPTS

    def test_succeeds_immediately_without_extra_calls(self, tmp_path):
        calls = {"n": 0}

        def works_first_try():
            calls["n"] += 1
            return "ok"

        assert guard._retry_on_transient_read_failure(works_first_try, exists_path=self._present_path(tmp_path)) == "ok"
        assert calls["n"] == 1

    def test_absent_path_calls_once_and_never_sleeps_or_retries(self, tmp_path, monkeypatch):
        """A missing path (partial install, no schemas tree, permissions
        problem) is a STEADY STATE, not a race — no number of retries makes
        it appear. Assert the attempt count and that time.sleep is never
        invoked — never assert on wall-time, that's flaky by construction.
        """
        calls = {"n": 0}
        sleep_calls = {"n": 0}
        monkeypatch.setattr(guard.time, "sleep", lambda secs: sleep_calls.__setitem__("n", sleep_calls["n"] + 1))

        def always_broken():
            calls["n"] += 1
            raise FileNotFoundError("no such file")

        missing = tmp_path / "does-not-exist.json"
        assert not missing.exists()

        with pytest.raises(FileNotFoundError):
            guard._retry_on_transient_read_failure(always_broken, exists_path=missing)
        assert calls["n"] == 1
        assert sleep_calls["n"] == 0

    def test_transient_schema_load_failure_still_denies_like_today(self, tmp_path, monkeypatch):
        """A schema corpus read that fails once (torn write) then succeeds
        must produce the SAME deny it would have with no torn-write at all —
        the retry must never surface a weaker verdict than a clean read.
        """
        real_load_schemas = guard._load_schemas
        calls = {"n": 0}

        def flaky_load_schemas(schemas_dir):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("torn write on first read")
            return real_load_schemas(schemas_dir)

        monkeypatch.setattr(guard, "_load_schemas", flaky_load_schemas)

        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text(
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: 2099-01-01-this-handoff-never-existed-anywhere.md\n"
            "category: infra\nsummary: a one-line summary\n---\nold body",
            encoding="utf-8",
        )
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        reason = _assert_deny_shape(result)
        assert "Lineage-reachability check failed" in reason
        assert calls["n"] >= 1

    def test_permanently_malformed_schema_corpus_still_fails_open(self, tmp_path, monkeypatch):
        """Once every retry attempt is exhausted, behavior must be identical
        to today: `check()` returns None (fail-open on infra), never a deny
        manufactured from partial state.
        """

        def always_broken(schemas_dir):
            raise ValueError("schemas dir is permanently malformed")

        monkeypatch.setattr(guard, "_load_schemas", always_broken)

        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text(
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\ncategory: infra\n"
            "summary: a one-line summary\n---\nold body",
            encoding="utf-8",
        )
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is None

    def test_missing_manifest_still_fails_open_with_no_sleep(self, tmp_path, monkeypatch):
        """An unresolvable/missing manifest (the corpus never loads at all,
        distinct from a torn-write mid-load) is untouched by the retry and
        must keep returning None — AND must not pay any retry-sleep cost,
        since a PreToolUse hook firing on every guarded Write/Edit/MultiEdit
        cannot afford dead sleep on a steady-state absent path."""
        sleep_calls = {"n": 0}
        monkeypatch.setattr(guard.time, "sleep", lambda secs: sleep_calls.__setitem__("n", sleep_calls["n"] + 1))
        fake_root = str(tmp_path / "nonexistent-coordinator-content-repo-root")
        monkeypatch.setattr(guard, "read_content_root", lambda: fake_root)
        result = guard.check(
            _payload("Write", "/tmp/state/handoffs/x.md", "/tmp", content="---\ntitle: t\n---\nbody")
        )
        assert result is None
        assert sleep_calls["n"] == 0


class TestOwnInboxUnconditionalDeny:
    """The own-inbox misplacement guard fires regardless of
    COORDINATOR_SCHEMA_STRICT — this is the deny module's exclusive
    territory (the advisory sibling always returns None for it).
    """

    def _memo_content(self):
        return (
            "---\nfrom: coordinator-content-repo-em\nto: example-game-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )

    def test_own_inbox_misplacement_denies_in_default_mode(self):
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-own-inbox-test.md"
        result = guard.check(_payload("Write", fp, _content_root, content=self._memo_content()))
        assert result is not None
        reason = _assert_deny_shape(result)
        assert "cross-repo/inbox/" in reason
        # 2026-08-13 (audience-gated operator_override_note reshape, C1a/
        # DECISIONS.md D1): the override-keys doc pointer is now emitted
        # ONLY for a positively-resolved EM audience -- this test's bare
        # `_payload(...)` dict carries no real agent envelope, so it
        # resolves NOT-EM and the doc pointer is correctly absent here
        # (never echoing the bare key either way — register rule B6).
        assert "guard-override-keys.md" not in reason
        assert "COORDINATOR_OVERRIDE_OWN_INBOX" not in reason

    def test_own_inbox_misplacement_denies_under_strict_too(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-own-inbox-strict-test.md"
        result = guard.check(_payload("Write", fp, _content_root, content=self._memo_content()))
        assert result is not None
        _assert_deny_shape(result)

    def test_override_env_var_suppresses_the_deny(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_OVERRIDE_OWN_INBOX", "1")
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-own-inbox-override-test.md"
        result = guard.check(_payload("Write", fp, _content_root, content=self._memo_content()))
        assert result is None

    def test_correct_inbound_memo_passes_through_silent(self):
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-correct-inbound-test.md"
        memo_content = (
            "---\nfrom: example-game-repo-em\nto: coordinator-content-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        result = guard.check(_payload("Write", fp, _content_root, content=memo_content))
        assert result is None


class TestOwnInboxCasefoldBypass:
    """Casefold bypass-proof for the `this_repo_is_central`/
    `landing_repo_is_central` identity check (2026-08-05 fast-follow to
    `test_casefold_bypass_lint.py`, commit `223e04b7bf2e`).

    Reproduces the bug WITHOUT depending on the host filesystem's own
    case sensitivity: both `repo_root_realpath` and `content_root_realpath`
    are `Path(...).resolve()` outputs, and `.resolve()` is lexical (no
    on-disk lookup, hence no case correction) for any path COMPONENT that
    does not exist on disk -- true on every platform, not only a
    case-insensitive one. Using a real (existing) `tmp_path` parent with a
    NONEXISTENT, differently-cased leaf reproduces the exact shape a real
    case-insensitive-but-case-preserving filesystem (macOS APFS, Windows)
    would alias, deterministically, in CI.
    """

    def _memo_content(self, from_id: str, to_id: str) -> str:
        return (
            f"---\nfrom: {from_id}\nto: {to_id}\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )

    def test_differently_cased_central_repo_own_inbox_misplacement_now_denied(self, tmp_path, monkeypatch):
        ctx = guard._load_context()
        central_id = ctx.central_canonical_id

        canonical_content_root = str(tmp_path / "content-root-casefold-proof")
        aliased_repo_root = str(tmp_path / "CONTENT-ROOT-CASEFOLD-PROOF")

        monkeypatch.setattr(guard, "read_content_root", lambda: canonical_content_root)

        repo_rel = "cross-repo/inbox/2099-01-01-fake-casefold-bypass-test.md"
        abs_file_path = f"{aliased_repo_root}/{repo_rel}"
        tool_input = {
            "file_path": abs_file_path,
            "content": self._memo_content(central_id, "some-other-repo-em"),
        }

        result = guard._memo_guard_step(
            ctx, "Write", tool_input, aliased_repo_root, abs_file_path, repo_rel
        )
        assert result is not None, (
            "casefold bypass reopened: a differently-cased alias of the "
            "central repo was not recognized as central, so the own-inbox "
            "misplacement (from central, to elsewhere) went undetected"
        )
        assert result[0] == "deny"

    def test_matching_case_control_still_denies(self, tmp_path, monkeypatch):
        """Control: the same scenario with matching case was already denied
        before this fix -- proves the test setup itself is sound."""
        ctx = guard._load_context()
        central_id = ctx.central_canonical_id

        canonical_content_root = str(tmp_path / "content-root-casefold-proof-control")
        monkeypatch.setattr(guard, "read_content_root", lambda: canonical_content_root)

        repo_rel = "cross-repo/inbox/2099-01-01-fake-casefold-control-test.md"
        abs_file_path = f"{canonical_content_root}/{repo_rel}"
        tool_input = {
            "file_path": abs_file_path,
            "content": self._memo_content(central_id, "some-other-repo-em"),
        }

        result = guard._memo_guard_step(
            ctx, "Write", tool_input, canonical_content_root, abs_file_path, repo_rel
        )
        assert result is not None and result[0] == "deny"


class TestLineageReachabilityUnconditionalDeny:
    def _handoff_path(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        return d / "existing.md"

    def _unresolvable_frontmatter(self):
        return (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: 2099-01-01-this-handoff-never-existed-anywhere.md\n"
            "category: infra\nsummary: a one-line summary\n---\nold body"
        )

    def test_unresolvable_predecessor_denies_in_default_mode(self, tmp_path):
        fp = self._handoff_path(tmp_path)
        fp.write_text(self._unresolvable_frontmatter(), encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        reason = _assert_deny_shape(result)
        assert "Lineage-reachability check failed" in reason
        assert "predecessor" in reason

    def test_unresolvable_predecessor_denies_under_strict_too(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._handoff_path(tmp_path)
        fp.write_text(self._unresolvable_frontmatter(), encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        _assert_deny_shape(result)


class TestLineageResolvesAgainstNestedFixtureRoot:
    _FIXTURE_HANDOFFS = ("coordinator_core", "ops", "emit", "tests", "fixtures", "root", "state", "handoffs")

    def _frontmatter(self, predecessor):
        return (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            f"predecessor: {predecessor}\nkind: session-handoff\n"
            "category: infra\nsummary: a one-line summary\n---\nold body"
        )

    def _write_fixture(self, tmp_path, predecessor):
        d = tmp_path.joinpath(*self._FIXTURE_HANDOFFS)
        d.mkdir(parents=True, exist_ok=True)
        (d / "alpha.md").write_text("---\ntitle: a\n---\n", encoding="utf-8")
        fp = d / "beta.md"
        fp.write_text(self._frontmatter(predecessor), encoding="utf-8")
        return fp

    def _edit(self, fp, tmp_path):
        return guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )

    def test_predecessor_present_in_fixture_root_is_not_denied(self, tmp_path):
        fp = self._write_fixture(tmp_path, "state/handoffs/alpha.md")
        result = self._edit(fp, tmp_path)
        if result is not None:
            hso = result["hookSpecificOutput"]
            assert "permissionDecision" not in hso, hso

    def test_predecessor_absent_from_fixture_root_still_denies(self, tmp_path):
        fp = self._write_fixture(tmp_path, "state/handoffs/2099-01-01-never-existed.md")
        result = self._edit(fp, tmp_path)
        assert result is not None
        assert "Lineage-reachability check failed" in _assert_deny_shape(result)

    def test_lineage_root_for_non_fixture_path_is_repo_root(self):
        assert guard._lineage_root_for("state/handoffs/x.md", "/r") == "/r"

    def test_lineage_root_for_fixture_path_is_fixture_root(self):
        rel = "coordinator_core/ops/emit/tests/fixtures/root/state/handoffs/x.md"
        expected = os.path.join("/r", "coordinator_core", "ops", "emit", "tests", "fixtures", "root")
        assert guard._lineage_root_for(rel, "/r") == expected


class TestDenyForensicsCapture:
    """`_capture_guard_forensics` — the forensic snapshot fired on the DENY
    branch, and on the genuine-torn-read fail-open branch, of `check()` (see
    its docstring and `_is_torn_read_signature`). Reuses
    `TestLineageReachabilityUnconditionalDeny`'s unresolvable-predecessor
    fixture as a cheap, unconditional (no COORDINATOR_SCHEMA_STRICT needed)
    deny trigger; `tmp_path` doubles as this guard's own repo root
    (`_resolve_repo_root` falls back to `cwd` when `git rev-parse` finds no
    repo there), so the forensics dump lands under
    `tmp_path/state/scratch/write-guard-forensics/` fully isolated per test.
    """

    def _handoff_path(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        return d / "existing.md"

    def _unresolvable_frontmatter(self):
        return (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: 2099-01-01-this-handoff-never-existed-anywhere.md\n"
            "category: infra\nsummary: a one-line summary\n---\nold body"
        )

    def _forensics_dir(self, tmp_path):
        return tmp_path / "state" / "scratch" / "write-guard-forensics"

    def _deny_payload(self, tmp_path):
        fp = self._handoff_path(tmp_path)
        fp.write_text(self._unresolvable_frontmatter(), encoding="utf-8")
        return _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")

    def test_capture_fires_on_deny_with_expected_fields(self, tmp_path):
        payload = self._deny_payload(tmp_path)
        result = guard.check(payload)
        reason = _assert_deny_shape(result)

        forensics_dir = self._forensics_dir(tmp_path)
        assert forensics_dir.is_dir(), "a deny must write a forensics capture under state/scratch/"
        dumps = list(forensics_dir.glob("validate_frontmatter_schema_deny-*.json"))
        assert len(dumps) == 1, f"expected exactly one capture file, found {dumps}"

        record = json.loads(dumps[0].read_text(encoding="utf-8"))
        assert record["guard"] == "validate_frontmatter_schema_deny"
        assert record["capture_reason"] == "deny"
        assert record["deny_reason"] == reason
        assert record["matched_schema_name"] == "handoff"
        assert record["content_root"] == _content_root
        # Repointed at the vendored corpus (AC1/AC3) -- no longer DoE's live
        # working tree -- so the forensics capture must reflect that too.
        assert record["schema_corpus_path"] == str(guard._VENDORED_SCHEMAS_DIR)
        # plan-tasks.schema.json exists in the real DoE checkout this suite
        # requires (see module docstring's skip-if-absent condition), and
        # this deny's own walk reached the schema-corpus load (it fires
        # AFTER that load, from `_reachability_and_schema_step`) -- so the
        # status must be "hashed", the real thing, not a re-read guess.
        assert record["plan_tasks_schema_status"] == "hashed"
        assert isinstance(record["plan_tasks_schema_sha256"], str)
        assert len(record["plan_tasks_schema_sha256"]) == 64
        assert record["schema_corpus_retry"]["path_existed"] is True
        assert record["schema_corpus_retry"]["succeeded"] is True
        assert record["doe_tree_dirty_at_capture"] in (True, False)

    def test_capture_hashes_the_object_that_produced_the_verdict_not_a_fresh_reread(
        self, tmp_path, monkeypatch
    ):
        """Regression for the fidelity defect this replaces: a re-read taken
        AFTER the verdict can land cleanly even when the read that actually
        produced a deny was torn, making a hash of "whatever's on disk now"
        actively misleading. Proven by swapping in a synthetic `plan-tasks`
        schema at load time and confirming the capture reflects THAT
        content's hash — not whatever plan-tasks.schema.json holds on disk
        right now, which this test never touches.
        """
        payload = self._deny_payload(tmp_path)

        synthetic_plan_tasks = {"type": "object", "marker": "synthetic-test-schema"}
        real_load_schemas = guard._load_schemas

        def _fake_load_schemas(schemas_dir):
            loaded = real_load_schemas(schemas_dir)
            loaded["plan-tasks"] = synthetic_plan_tasks
            return loaded

        monkeypatch.setattr(guard, "_load_schemas", _fake_load_schemas)

        result = guard.check(payload)
        _assert_deny_shape(result)

        dumps = list(self._forensics_dir(tmp_path).glob("validate_frontmatter_schema_deny-*.json"))
        assert len(dumps) == 1
        record = json.loads(dumps[0].read_text(encoding="utf-8"))

        expected_hash = hashlib.sha256(
            json.dumps(synthetic_plan_tasks, sort_keys=True).encode("utf-8")
        ).hexdigest()
        assert record["plan_tasks_schema_status"] == "hashed"
        assert record["plan_tasks_schema_sha256"] == expected_hash

    def test_capture_records_not_loaded_when_an_earlier_guard_step_denies_first(self, tmp_path):
        """The own-inbox misplacement deny fires inside `_memo_guard_step`,
        BEFORE the schema corpus is ever read for this call.
        `plan_tasks_schema_status` must say so explicitly (`not_loaded`) —
        a bare `None` here would be indistinguishable from "we looked and
        found nothing", which is a different (and wrong) forensic claim.
        """
        inbox_dir = tmp_path / "cross-repo" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        fp = inbox_dir / "2099-01-01-fake-own-inbox-forensics-test.md"

        # tmp_path is not the central DoE checkout, so its EM id is derived
        # from its own basename -- compute it the same way the guard does.
        ctx = guard._load_context()
        this_em_id = guard._em_id_for_basename(ctx, tmp_path.name)

        memo_content = (
            f"---\nfrom: {this_em_id}\nto: example-game-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        payload = _payload("Write", str(fp), str(tmp_path), content=memo_content)
        result = guard.check(payload)
        _assert_deny_shape(result)

        dumps = list(self._forensics_dir(tmp_path).glob("validate_frontmatter_schema_deny-*.json"))
        assert len(dumps) == 1
        record = json.loads(dumps[0].read_text(encoding="utf-8"))
        assert record["plan_tasks_schema_status"] == "not_loaded"
        assert record["plan_tasks_schema_sha256"] is None
        assert record["schema_corpus_retry"] is None

    def test_capture_fires_on_fail_open_torn_read_not_just_deny(self, tmp_path, monkeypatch):
        """A schema-corpus read that exists on disk but never parses
        cleanly (every retry attempt fails) is exactly the torn-read shape
        this task exists to make legible — and it resolves as an ALLOW
        (fail-open), not a deny. `check()` must still capture it, labeled
        distinctly, so a future investigator doesn't read a missing capture
        as "nothing happened" when a real corpus-load failure occurred.
        """
        def _always_torn(schemas_dir):
            raise ValueError("simulated torn schema-corpus read")

        monkeypatch.setattr(guard, "_load_schemas", _always_torn)

        fp = tmp_path / "docs" / "note.md"
        fp.parent.mkdir(parents=True, exist_ok=True)
        payload = _payload("Write", str(fp), str(tmp_path), content="hello")

        result = guard.check(payload)
        assert result is None, "a corpus load failure must fail OPEN, never deny"

        dumps = list(self._forensics_dir(tmp_path).glob("validate_frontmatter_schema_deny-*.json"))
        assert len(dumps) == 1, "a genuine torn read must still leave a forensics capture"
        record = json.loads(dumps[0].read_text(encoding="utf-8"))
        assert record["capture_reason"] == "load_failure_fail_open"
        assert record["deny_reason"] is None
        assert record["plan_tasks_schema_status"] == "load_failed"
        assert record["schema_corpus_retry"]["exhausted"] is True
        assert record["schema_corpus_retry"]["path_existed"] is True

    def test_capture_does_not_fire_on_allow(self, tmp_path):
        result = guard.check(_payload("Read", str(tmp_path / "x.md"), str(tmp_path)))
        assert result is None
        assert not self._forensics_dir(tmp_path).exists()

    def test_capture_does_not_fire_on_absent_content_root_steady_state(self, tmp_path, monkeypatch):
        """An unresolvable DoE root is the ABSENT steady state this module's
        docstring calls out (partial install, no sibling checkout) — NOT a
        failure, and potentially true on EVERY guarded write on such a
        machine. It must never trigger a forensics write, or this capture
        would reintroduce a per-write tax on exactly the machines least able
        to afford one.
        """
        monkeypatch.setattr(guard, "read_content_root", lambda: None)
        fp = tmp_path / "state" / "handoffs" / "x.md"
        fp.parent.mkdir(parents=True, exist_ok=True)
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody"))
        assert result is None
        assert not self._forensics_dir(tmp_path).exists()

    def test_broken_capture_target_leaves_verdict_byte_identical_and_does_not_raise(
        self, tmp_path, monkeypatch
    ):
        payload = self._deny_payload(tmp_path)
        baseline = guard.check(payload)
        assert baseline is not None
        # A fresh capture-dir mkdir already happened for `baseline` above;
        # remove it so this second call exercises capture from a clean slate
        # and isn't just re-finding the first dump.
        import shutil

        forensics_dir = self._forensics_dir(tmp_path)
        if forensics_dir.exists():
            shutil.rmtree(forensics_dir)

        def _boom(*args, **kwargs):
            raise OSError("simulated unwritable forensics target")

        # C6-migrated: the forensics dump now routes through
        # session/claimed_write.py::replace_text (the seam), not a bare
        # Path.write_text call on this module's own Path import -- patch the
        # seam entry point itself to simulate the same unwritable-target
        # failure.
        monkeypatch.setattr(
            "coordinator_core.session.claimed_write.replace_text", _boom
        )

        result = guard.check(payload)

        assert result == baseline, "a broken forensics capture must not alter the deny verdict"
        assert not forensics_dir.exists() or not list(forensics_dir.glob("*.json"))


class TestSchemaValidationDeny:
    def _handoff_path(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        return d / "existing.md"

    def test_missing_required_fields_stays_silent_by_default(self, tmp_path):
        fp = self._handoff_path(tmp_path)
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is None

    def test_missing_required_fields_warns_under_strict(self, tmp_path, monkeypatch):
        """2026-08-06 ruling: strict mode no longer escalates a schema-shape
        violation to a deny -- this leg now renders the advisory itself
        (the sibling stands down under strict)."""
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._handoff_path(tmp_path)
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "handoff:" in reason

    def test_fully_conformant_handoff_passes_through_silent_even_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._handoff_path(tmp_path)
        fm = (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: none\ncategory: infra\nsummary: a one-line summary\n---\nold"
        )
        fp.write_text(fm, encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old", new_string="new")
        )
        assert result is None


class TestWholeDocumentRecordsMatchMode:
    """C6 (docs/plans/2026-09-11-vendored-schemas-and-the-work-state-contract.md):
    `match_mode: "whole-document-records"` validates a top-level YAML array,
    element by element, against the same schema -- opt-in, no vendored
    schema declares it yet (C10), so every existing schema's behaviour is
    unchanged. Exercises `_evaluate_schema_validation` directly (a pure
    function, no DoE sibling / manifest needed) rather than going through
    `check()`, since this is schema-shape logic, not routing.
    """

    _schema = {
        "match_mode": "whole-document-records",
        "type": "object",
        "required": ["id", "title"],
        "properties": {
            "id": {"type": "string"},
            "title": {"type": "string"},
        },
    }

    def test_three_records_one_bad_names_its_index(self):
        content = (
            "- id: a\n  title: A\n"
            "- id: b\n"
            "- id: c\n  title: C\n"
        )
        message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert message is not None
        assert "[1]." in message

    def test_non_dict_element_reports_not_an_object(self):
        content = "- id: a\n  title: A\n- just a string\n"
        message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert message is not None
        assert "record 1 is not an object" in message

    def test_bare_object_reports_expected_array(self):
        content = "id: a\ntitle: A\n"
        message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert message is not None
        assert "expected an array of records" in message

    def test_empty_list_is_valid(self):
        # The restricted YAML parser this branch shares with `whole-document-
        # yaml` (`_parse_yaml`) has no top-level-empty-list representation --
        # it always degrades a listless/blank document to `{}`. `.json` goes
        # through `json.loads` instead, which parses `[]` as an actual empty
        # list, so that extension exercises the real empty-list path.
        message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, "[]\n", "fixture.json", {},
        )
        assert message is None

    def test_all_conformant_records_pass(self):
        content = "- id: a\n  title: A\n- id: b\n  title: B\n"
        message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert message is None

    def test_whole_document_yaml_over_top_level_list_keeps_todays_message(self):
        """A `whole-document-yaml` schema fed the same top-level-list content
        keeps its EXISTING message shape (validates the whole list as one
        object against the schema, producing today's ordinary
        `_validate_frontmatter_obj` errors) -- untouched by this mode."""
        yaml_schema = dict(self._schema, match_mode="whole-document-yaml")
        content = "- id: a\n  title: A\n"
        message = guard._evaluate_schema_validation(
            "fixture-yaml", yaml_schema, None, content, "fixture.yaml", {},
        )
        assert message is not None
        assert "[1]." not in message
        assert "fm_dict must be a dict or None, got list" in message

    def test_mutual_exclusivity_advisory_fires_default_stands_down_strict(self, monkeypatch):
        """Mirrors the existing differential cases: the advisory sibling
        renders this finding by default and stands down under strict
        (`build_violation_payload_advisory`'s own `_is_strict()` gate) --
        for this new match_mode too. The deny leg's `_evaluate_schema_
        validation` has no strict-awareness of its own (that gating lives
        one layer up, in `check()`); it always reports a bad record."""
        content = "- id: a\n  title: A\n- id: b\n"
        deny_message = guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert deny_message is not None

        advisory_default = advisory_guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert advisory_default is not None

        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        advisory_strict = advisory_guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert advisory_strict is None


class TestMemoOffersDeny:
    def test_mislocated_memo_path_silent_by_default(self, tmp_path):
        d = tmp_path / "state" / "memos"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "hand-rolled.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="To: someone\nFrom: me\n\nhi")
        )
        assert result is None

    def test_mislocated_memo_path_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "memos"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "hand-rolled.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="To: someone\nFrom: me\n\nhi")
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "cross-repo-memo draft" in reason
        assert "cross-repo-memo send" in reason
        # The one-shot flag form this line used to pin was RETIRED from the CLI
        # (argparse rejects it outright). A guard that catches a hand-rolled memo
        # and then offers a command that errors is worse than one that says nothing,
        # so the retired shape is pinned ABSENT rather than left untested.
        assert "--topic" not in reason


class TestRoutingMismatchDeny:
    def _memo_content(self):
        return (
            "---\nfrom: example-game-repo-em\nto: example-retrieval-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )

    def test_routing_mismatch_silent_by_default(self):
        fp = f"{_content_root}/cross-repo/2099-01-01-fake-routing-mismatch-test.md"
        result = guard.check(_payload("Write", fp, _content_root, content=self._memo_content()))
        assert result is None

    def test_routing_mismatch_warns_under_strict(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = f"{_content_root}/cross-repo/2099-01-01-fake-routing-mismatch-strict-test.md"
        result = guard.check(_payload("Write", fp, _content_root, content=self._memo_content()))
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "example-retrieval-repo-em" in reason


class TestScaffoldOfferDeny:
    def test_new_schema_matching_file_silent_by_default(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "brand-new.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is None

    def test_new_schema_matching_file_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "brand-new.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "coordinator-doc-new --type handoff" in reason

    def test_existing_file_does_not_trigger_scaffold_offer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old", new_string="new")
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "coordinator-doc-new" not in reason
        assert "handoff:" in reason


class TestNonMemoPathUntouched:
    def test_unrelated_path_with_no_schema_match_passes_through(self, tmp_path):
        fp = tmp_path / "README.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="# hello\n\nnothing schema-shaped here")
        )
        assert result is None


class TestPlanTasksSpineDeny:
    """STRICT-mode shape of the plan `## Tasks` task-spine row validation —
    mirrors the advisory sibling's TestPlanTasksSpineWarn exactly (same
    fixtures, same findings), since both legs share _plan_tasks_spine_errors
    and must report identically, only differing in warn-vs-deny shape.
    """

    _FRONTMATTER = (
        "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\nstatus: draft\n---\n\n"
        "# Plan\n\n## Tasks\n"
    )

    def _plan_path(self, tmp_path):
        d = tmp_path / "docs" / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return d / "2026-07-29-test-plan.md"

    def _write_and_check(self, tmp_path, tasks_block):
        """Drives the DENY leg (guard.check) — the module under test in this file."""
        fp = self._plan_path(tmp_path)
        old_content = self._FRONTMATTER
        fp.write_text(old_content, encoding="utf-8")
        new_content = self._FRONTMATTER + tasks_block
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content
        )
        return guard.check(payload)

    def test_bad_change_kind_silent_by_default(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-port\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        assert self._write_and_check(tmp_path, tasks_block) is None

    def test_bad_change_kind_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-port\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        fp = self._plan_path(tmp_path)
        old_content = self._FRONTMATTER
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content + tasks_block
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content)
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "tasks[C1].change_kind" in reason
        assert 'invalid enum value "script-port"' in reason

    def test_valid_spine_passes_silent_even_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        fp = self._plan_path(tmp_path)
        old_content = self._FRONTMATTER
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content + tasks_block
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content)
        )
        assert result is None

    def test_governed_closed_row_without_pm_approved_passes_schema_layer(self, tmp_path, monkeypatch):
        """Gap 1 regression (2026-07-29 grouping-approval contract,
        write-guard-bypass fix): on a GOVERNED plan a closed row carries NO
        `pm_approved` key by design — authorization lives in the plan's
        `grouping_approvals` block, not the row. Before the fix, this write
        guard validated every row against the raw, UNFILTERED vendored
        schema (whose `deferred=>pm_approved` and `CLOSED-dispositions=>
        pm_approved` allOf/if-then branches ARE evaluated by
        `_validate_json_schema_node` — contrary to a since-corrected belief
        in `plan_tasks_mutate.py`'s own docstring that those branches were
        "silently ignored by design") regardless of governed status, so a
        fully-approved governed plan's closed row was rejected at the
        schema layer even though `check_plan_tasks_grouping_approval` had
        already cleared it. This is the test that would have caught that:
        it drives `guard.check` directly (the write-guard path), not the
        mutate op (whose own path already filtered correctly before this
        fix landed).

        STRICT IS LOAD-BEARING HERE, and this test did not set it when first
        written (2026-07-29) — which made it a tautology for one commit.
        Schema-shaped messages resolve `shape = "deny" if _is_strict() else
        "advisory"`, and `check` returns None for anything that is not
        `"deny"`. So without `COORDINATOR_SCHEMA_STRICT=1` this assertion
        read None whether or not the pm_approved bug was present: verified
        by forcing the pre-fix condition (`_is_governed_plan -> False`) and
        watching the test still pass in default mode, then fail once strict
        was forced. That is the same defect class as the bug under test — an
        assertion satisfied for a reason unrelated to what it claims — so
        the env var is the whole point of the test, not boilerplate copied
        from its neighbours.
        """
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        # `change_kind` and `surface` are schema-required on every row and were
        # absent when this test was first written. They went unnoticed because
        # non-strict mode swallowed the resulting messages along with the one
        # the test exists to catch; under strict they surface and would mask
        # `pm_approved` as the thing under test. Present here so the ONLY
        # variable this test isolates is the pm_approved-required branch.
        rows_yaml = (
            "- id: C1\n"
            "  title: live\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "- id: C2\n"
            "  title: declined\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "  disposition: wont_do\n"
            "  disposition_detail: PM said no, out of scope\n"
            # Required by plan-tasks 1.6.0's allOf conditional on the two scope-cut
            # dispositions. Present so the ONLY variable this test isolates stays the
            # pm_approved-required branch. NOTE: this fixture tracks DoE's LIVE tree,
            # not agent-klabauter's vendored copy -- these guards resolve schemas_dir from
            # read_content_root(), so a DoE-side bump reaches them with no re-vendor.
            "  case_against: Superseded by the C4 rewrite; carrying it forward would\n"
            "    duplicate that surface.\n"
        )
        rows = yaml.safe_load(rows_yaml)
        digest = compute_grouping_digest(rows, "ruled_out")
        frontmatter = (
            "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\nstatus: draft\n"
            "grouping_approvals:\n"
            "  ruled_out:\n"
            "    status: approved\n"
            "    approver: pm\n"
            "    approved_at: 2026-07-29\n"
            "    pm_utterance: 'yes, drop C2'\n"
            f"    digest: '{digest}'\n"
            "---\n\n"
            "# Plan\n\n## Tasks\n"
        )
        fp = self._plan_path(tmp_path)
        fp.write_text(frontmatter, encoding="utf-8")
        tasks_block = f"```yaml plan-tasks\n{rows_yaml}```\n"
        new_content = frontmatter + tasks_block
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=frontmatter, new_string=new_content)
        )
        if result is not None:
            reason = result.get("hookSpecificOutput", {}).get(
                "permissionDecisionReason", "<no permissionDecisionReason in result>"
            )
            # `reason` is the byte-for-byte deny message (see INTERFACE.md rule 2):
            # for a schema-shape deny it already leads with the matched schema
            # name and the per-row field/error that fired (see
            # `_violation_message`), which is the "which schema, why" a reader
            # needs on this test's ONE failure — a raw `result` dict makes them
            # decode envelope shape first. If this ever fires, also check
            # state/scratch/write-guard-forensics/ for a
            # validate_frontmatter_schema_deny-*.json capture (DoE root, schema
            # corpus path, plan-tasks schema content hash, sibling-tree dirty
            # flag at capture time) written by `_capture_deny_forensics`.
            pytest.fail(
                "a governed, approved plan's closed row without pm_approved must "
                f"not be denied at the schema layer.\ndeny reason: {reason}"
            )

    def test_zero_fences_is_silent_even_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._plan_path(tmp_path)
        old_content = self._FRONTMATTER
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content + "\nNo spine yet.\n"
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content)
        )
        assert result is None

    # `_cf_plan_tasks_writes_declared`
    # was registered in `_PLAN_TASKS_CROSS_FIELD_RULES` but this guard never
    # forwarded `plan_created`, so the rule's own safe-default ("cannot
    # confirm post-cutoff") stood down unconditionally on every write -- a
    # hand-edited plan could omit `writes` on an open row and still save
    # cleanly. Fixed 2026-08-19: `_plan_tasks_spine_errors` now forwards
    # `frontmatter.get('created')`, matching `check_plan_tasks_source`.
    #
    # `writes` is a schema-shape finding, never one of the four UNCONDITIONAL
    # denies -- like `test_bad_change_kind_*` above, it is silent by default
    # (the advisory sibling renders it) and surfaces on THIS module only
    # under COORDINATOR_SCHEMA_STRICT=1.

    _POST_CUTOFF_FRONTMATTER = (
        "---\ntitle: Test plan\ncreated: 2026-08-19\nauthor: test\nstatus: draft\n---\n\n"
        "# Plan\n\n## Tasks\n"
    )

    def _write_and_check_with_frontmatter(self, tmp_path, frontmatter, tasks_block):
        fp = self._plan_path(tmp_path)
        fp.write_text(frontmatter, encoding="utf-8")
        new_content = frontmatter + tasks_block
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string=frontmatter, new_string=new_content
        )
        return guard.check(payload)

    def test_writes_declared_post_cutoff_open_row_missing_writes_warns_under_strict(
        self, tmp_path, monkeypatch
    ):
        """The regression this fix closes: before it, this assertion read
        None regardless of whether `writes` enforcement actually worked --
        `_cf_plan_tasks_writes_declared` never fired on this guard at all."""
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(
            tmp_path, self._POST_CUTOFF_FRONTMATTER, tasks_block
        )
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "tasks[C1].writes" in reason
        assert "'writes' is required on a non-deferred open row" in reason

    def test_writes_declared_post_cutoff_open_row_missing_writes_silent_by_default(
        self, tmp_path
    ):
        """Non-strict mode: this guard stays silent (the advisory sibling
        renders the finding instead) -- mirrors `test_bad_change_kind_
        silent_by_default` above."""
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(
            tmp_path, self._POST_CUTOFF_FRONTMATTER, tasks_block
        )
        assert result is None

    def test_writes_declared_pre_cutoff_open_row_missing_writes_passes_even_under_strict(
        self, tmp_path, monkeypatch
    ):
        """Retro-safety: a plan `created` before the 2026-08-19 cutoff is
        never enforced -- `self._FRONTMATTER` carries `created: 2026-07-29`."""
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(tmp_path, self._FRONTMATTER, tasks_block)
        assert result is None

    def test_writes_declared_epistemic_premise_carveout_passes_even_under_strict(
        self, tmp_path, monkeypatch
    ):
        """A row gated on a predecessor's epistemic-premise verdict has no
        interface to declare `writes` against yet -- the carve-out must
        survive the round trip through this guard, not just the rule in
        isolation (the entire point of this regression: unit-testing
        `_cf_plan_tasks_writes_declared` directly proved nothing about
        whether the guard actually forwards `plan_created` to it)."""
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C0\n"
            "  title: Decide whether C1 is needed\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "- id: C1\n"
            "  title: Do a thing, if C0 says so\n"
            "  change_kind: code-edit\n"
            "  surface: coordinator_core/frontmatter/schema_validate.py\n"
            "  depends_on:\n"
            "    - chunk: C0\n"
            "      gate_kind: epistemic-premise\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(
            tmp_path, self._POST_CUTOFF_FRONTMATTER, tasks_block
        )
        # C0 has no depends_on and no writes -- it must still fire; only C1's
        # carve-out is under test.
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "tasks[C0].writes" in reason
        assert "tasks[C1]" not in reason


class TestPlanStatusOffEnumWarn:
    """C5 (2026-09-11-vendored-schemas-and-the-work-state-contract.md): a
    plan write that sets `status` off the vendored plan schema's enum, or
    drops it entirely, warns in both modes and never denies — modelled on
    the grouping-approval finding for the same PM-ruling reason. Fires only
    when the write CHANGES the status from what is on disk.
    """

    def _plan_dir(self, tmp_path):
        d = tmp_path / "docs" / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _assert_warn(self, result):
        assert result is not None
        out = result["hookSpecificOutput"]
        assert "permissionDecision" not in out
        return out["additionalContext"]

    @pytest.mark.parametrize("strict", [None, "1"])
    def test_off_enum_write_to_new_plan_warns_never_denies(self, tmp_path, monkeypatch, strict):
        if strict:
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._plan_dir(tmp_path) / "2026-09-11-test-plan.md"
        # Pre-created empty so the write-guard's own new-file scaffold offer
        # (a DIFFERENT finding, gated on `not os.path.exists`) does not fire
        # first and mask the plan-status finding under test -- this still
        # models "new" for THIS evaluator's own purposes (an empty prior file
        # carries no prior status, so `prior_status` resolves to the sentinel
        # exactly as a genuinely nonexistent path would).
        fp.write_text("", encoding="utf-8")
        content = (
            "---\ntitle: Test plan\ncreated: 2026-09-11\nauthor: test\n"
            "status: bogus\n---\n\n# Plan\n\n## Tasks\n"
        )
        payload = _payload("Write", str(fp), str(tmp_path), content=content)
        reason = self._assert_warn(guard.check(payload))
        assert "not a plan status" in reason
        assert "draft" in reason
        assert advisory_guard.check(payload) is None, "advisory must stand down in lockstep"

    def test_absent_status_on_new_plan_warns(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-09-11-test-plan.md"
        fp.write_text("", encoding="utf-8")
        content = "---\ntitle: Test plan\ncreated: 2026-09-11\nauthor: test\n---\n\n# Plan\n\n## Tasks\n"
        payload = _payload("Write", str(fp), str(tmp_path), content=content)
        reason = self._assert_warn(guard.check(payload))
        assert "has no `status:`" in reason
        assert advisory_guard.check(payload) is None

    def test_edit_of_unrelated_line_in_legacy_off_enum_plan_does_not_fire(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-07-29-test-plan.md"
        old_content = (
            "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\n"
            "status: bogus-legacy\n---\n\n# Plan\n\nbody\n"
        )
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content.replace("body", "body edited")
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string="body", new_string="body edited"
        )
        result = guard.check(payload)
        if result is not None:
            reason = result["hookSpecificOutput"].get("additionalContext", "")
            assert "is not a plan status" not in reason
            assert "has no `status:`" not in reason

    def test_edit_that_changes_status_to_off_enum_warns(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-07-29-test-plan.md"
        old_content = (
            "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\n"
            "status: draft\n---\n\n# Plan\n\n## Tasks\n"
        )
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content.replace("status: draft", "status: bogus")
        payload = _payload(
            "Edit", str(fp), str(tmp_path),
            old_string="status: draft", new_string="status: bogus",
        )
        reason = self._assert_warn(guard.check(payload))
        assert "not a plan status" in reason
        assert advisory_guard.check(payload) is None

    def test_write_to_plans_index_with_no_frontmatter_never_fires(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "INDEX.md"
        payload = _payload("Write", str(fp), str(tmp_path), content="# Plans index\n\nbody\n")
        assert guard.check(payload) is None

    def test_plan_sidecar_never_fires(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-07-29-test-plan.sizing.md"
        content = "---\ntitle: Sizing\n---\n\nbody\n"
        payload = _payload("Write", str(fp), str(tmp_path), content=content)
        assert guard.check(payload) is None


class TestEveryFiringResultIsDenyOrAdvisoryShaped:
    """This module is CLASS=hard-deny; the engine's hard-deny phase returns
    on the first non-None DENY result regardless of shape, so a *deny*
    envelope here that is really an advisory-shaped finding would corrupt
    the engine's deny-vs-advisory split. Historically this module could
    ONLY ever emit `permissionDecision` (never `additionalContext`) — the
    2026-08-06 warn-not-block ruling (docs/plans/2026-08-06-apply-guard-
    class-census.md C15) changed that deliberately: the genuinely
    UNCONDITIONAL findings (own-inbox, lineage-reachability, and — not
    included in this payload set, see its own dedicated test class — the D3
    kind-enum) still deny in every mode; the grouping-approval finding is no
    longer among them (2026-09-03 ruling: it warns in both modes); every
    other finding now renders `additionalContext` under
    COORDINATOR_SCHEMA_STRICT=1 and stays silent (None) otherwise, never a
    `permissionDecision`. This asserts BOTH halves of that split, not just
    "never advisory" as the pre-ruling version of this test did.
    """

    def _unconditional_deny_payloads(self, tmp_path):
        """Fire regardless of COORDINATOR_SCHEMA_STRICT — must ALWAYS deny."""
        handoff_dir = tmp_path / "state" / "handoffs"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        unresolvable = handoff_dir / "unresolvable.md"
        unresolvable.write_text(
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: 2099-01-01-never-existed.md\ncategory: infra\n"
            "summary: a one-line summary\n---\nold",
            encoding="utf-8",
        )
        return [
            _payload("Edit", str(unresolvable), str(tmp_path),
                     old_string="old", new_string="new"),
            _payload("Write", f"{_content_root}/cross-repo/inbox/2099-01-01-shape-test.md", _content_root,
                      content=(
                          "---\nfrom: coordinator-content-repo-em\nto: example-game-repo-em\ntopic: test\ntitle: t\n"
                          "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
                      )),
        ]

    def _formerly_strict_gated_payloads(self, tmp_path):
        """Silent by default, and — since the ruling — advisory-shaped
        (never a deny) under COORDINATOR_SCHEMA_STRICT=1."""
        handoff_dir = tmp_path / "state" / "handoffs"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        existing = handoff_dir / "existing.md"
        existing.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        brand_new = handoff_dir / "brand-new.md"
        memo_dir = tmp_path / "state" / "memos"
        memo_dir.mkdir(parents=True, exist_ok=True)
        hand_rolled_memo = memo_dir / "hand-rolled.md"

        return [
            _payload("Edit", str(existing), str(tmp_path),
                     old_string="old body", new_string="new body"),
            _payload("Write", str(brand_new), str(tmp_path), content="---\ntitle: t\n---\nbody"),
            _payload("Write", str(hand_rolled_memo), str(tmp_path),
                     content="To: someone\nFrom: me\n\nhi"),
        ]

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_unconditional_findings_always_deny(self, tmp_path, monkeypatch, strict):
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        for payload in self._unconditional_deny_payloads(tmp_path):
            result = guard.check(payload)
            assert result is not None
            _assert_deny_shape(result)

    def test_formerly_strict_gated_findings_silent_by_default(self, tmp_path):
        for payload in self._formerly_strict_gated_payloads(tmp_path):
            assert guard.check(payload) is None

    def test_formerly_strict_gated_findings_warn_never_deny_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        for payload in self._formerly_strict_gated_payloads(tmp_path):
            result = guard.check(payload)
            assert result is not None
            _assert_advisory_shape(result)


class TestMutualExclusivityWithAdvisorySibling:
    """The property the two-module split exists to guarantee: for any given
    payload, at most one of {deny, advisory} returns non-None.
    """

    def _representative_payloads(self, tmp_path):
        handoff_dir = tmp_path / "state" / "handoffs"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        existing = handoff_dir / "existing.md"
        existing.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        conformant = handoff_dir / "conformant.md"
        conformant.write_text(
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: none\ncategory: infra\nsummary: a one-line summary\n---\nold",
            encoding="utf-8",
        )
        unresolvable = handoff_dir / "unresolvable.md"
        unresolvable.write_text(
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: 2099-01-01-never-existed.md\ncategory: infra\n"
            "summary: a one-line summary\n---\nold",
            encoding="utf-8",
        )
        brand_new = handoff_dir / "brand-new.md"
        memo_dir = tmp_path / "state" / "memos"
        memo_dir.mkdir(parents=True, exist_ok=True)
        hand_rolled_memo = memo_dir / "hand-rolled.md"
        readme = tmp_path / "README.md"

        # Grouping-approval payload (2026-07-29 contract, downgraded to an
        # always-WARN finding by the 2026-09-03 PM ruling) — it needs its own
        # entry in this corpus, or the mutual-exclusivity property it shares
        # with the unconditional denies goes untested. A GOVERNED plan closing
        # a row whose `defer` grouping is still pending: the deny module warns,
        # the advisory sibling stands down.
        #
        # Uses `backlogged` rather than `spun_off` (2026-08-05): DoE's ruling
        # gave `spun_off` its own ungated grouping
        # (`_PLAN_TASKS_GROUPING_BY_DISPOSITION` maps it to `'spun_off'`, not
        # `'defer'`), so a `spun_off` row here would never touch the
        # `defer` grouping's pending-approval gate at all and this payload
        # would stop exercising the deny it exists to test. `backlogged`
        # still maps to `defer` and remains PM-gated.
        plans_dir = tmp_path / "docs" / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        ungoverned_cut = plans_dir / "2026-07-29-ungoverned-cut.md"
        ungoverned_cut_content = (
            "---\n"
            "title: A plan\n"
            "schema_version: '1.2.0'\n"
            "grouping_approvals:\n"
            "  defer:\n"
            "    status: pending\n"
            "    approver: null\n"
            "    approved_at: null\n"
            "    pm_utterance: null\n"
            "    digest: null\n"
            "---\n\n"
            "# A plan\n\n"
            "## Tasks\n\n"
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: cut without assent\n"
            "  disposition: backlogged\n"
            "  disposition_detail: because I felt like it\n"
            "  disposition_ref: docs/plans/2026-07-29-elsewhere.md\n"
            "```\n"
        )
        ungoverned_cut.write_text("---\ntitle: A plan\n---\nplaceholder\n", encoding="utf-8")

        # Out-of-enum handoff `kind` (2026-07-29 D3 contract) — the fourth
        # unconditional deny needs its own corpus entry too, same reasoning
        # as the grouping-approval entry above.
        off_enum_kind = handoff_dir / "off-enum-kind.md"
        off_enum_kind.write_text(
            "---\nkind: not-a-real-kind\ntitle: t\ncreated: 2026-07-29\nbranch: main\n"
            "status: open\npredecessor: none\ncategory: infra\n"
            "summary: a one-line summary\n---\nold",
            encoding="utf-8",
        )

        # Keyed by name, never positional: a test that reaches for one specific
        # payload must name it. Appending an entry here previously shifted a
        # negative index in `test_grouping_approval_denies_unconditionally` and
        # silently retargeted that assertion at a different payload — an
        # unconditional-deny invariant is exactly the wrong thing to leave
        # resting on list order.
        return {
            "existing": _payload("Edit", str(existing), str(tmp_path),
                                 old_string="old body", new_string="new body"),
            "conformant": _payload("Edit", str(conformant), str(tmp_path),
                                   old_string="old", new_string="new"),
            "unresolvable": _payload("Edit", str(unresolvable), str(tmp_path),
                                     old_string="old", new_string="new"),
            "brand_new": _payload("Write", str(brand_new), str(tmp_path),
                                  content="---\ntitle: t\n---\nbody"),
            "hand_rolled_memo": _payload("Write", str(hand_rolled_memo), str(tmp_path),
                                         content="To: someone\nFrom: me\n\nhi"),
            "readme": _payload("Write", str(readme), str(tmp_path),
                               content="# hello\n\nnot schema-shaped"),
            "own_inbox_misplacement": _payload(
                "Write", f"{_content_root}/cross-repo/inbox/2099-01-01-mutex-test.md", _content_root,
                content=(
                    "---\nfrom: coordinator-content-repo-em\nto: example-game-repo-em\ntopic: test\ntitle: t\n"
                    "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
                )),
            "cross_repo_routing": _payload(
                "Write", f"{_content_root}/cross-repo/2099-01-01-mutex-routing-test.md", _content_root,
                content=(
                    "---\nfrom: example-game-repo-em\nto: example-retrieval-repo-em\ntopic: test\ntitle: t\n"
                    "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
                )),
            "ungoverned_cut": _payload("Write", str(ungoverned_cut), str(tmp_path),
                                       content=ungoverned_cut_content),
            "off_enum_kind": _payload("Edit", str(off_enum_kind), str(tmp_path),
                                      old_string="old", new_string="new"),
        }

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_at_most_one_sibling_fires_per_payload(self, tmp_path, monkeypatch, strict):
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        for payload in self._representative_payloads(tmp_path).values():
            deny_result = guard.check(payload)
            advisory_result = advisory_guard.check(payload)
            fired = [r for r in (deny_result, advisory_result) if r is not None]
            assert len(fired) <= 1, (
                f"both deny and advisory fired for payload {payload!r}: "
                f"deny={deny_result!r} advisory={advisory_result!r}"
            )

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_grouping_approval_warns_unconditionally_and_never_denies(
        self, tmp_path, monkeypatch, strict
    ):
        """2026-09-03 PM ruling ("the block on write is too harsh, and it
        should just be a warn"): a governed plan closing a row under a
        pending grouping WARNS in both strict and non-strict trees and never
        denies. The mutual-exclusivity test above passes when NEITHER sibling
        fires, so it cannot on its own prove this branch is still reachable —
        that is what the positive assertion here is for, and it is the whole
        reason the downgrade uses shape "warn" rather than "advisory": under
        "advisory" this module would stay silent in default mode while the
        sibling was already standing down unconditionally, and the finding
        would vanish rather than soften.

        The warning must still NAME the grouping and the row: what the ruling
        removed is the refusal, not the obligation, and a warning that does
        not say which grouping is unassented is noise a reader learns to skip.
        """
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        payload = self._representative_payloads(tmp_path)["ungoverned_cut"]

        result = guard.check(payload)
        assert result is not None, (
            "governed plan with a pending grouping must still warn"
        )
        out = result["hookSpecificOutput"]
        assert "permissionDecision" not in out, (
            "the grouping-approval finding must never deny the write"
        )
        assert advisory_guard.check(payload) is None, "advisory must stand down in lockstep"

        rendered = out["additionalContext"]
        assert "PM" in rendered
        assert "defer" in rendered, "the warning must name the unassented grouping"
        assert "'C1'" in rendered, "the warning must name the row that fired it"
        for forbidden in ("--verb stamp", "--updates"):
            assert forbidden not in rendered, (
                "guard message must not print a command that satisfies the gate"
            )


class TestHandoffKindOffEnumUnconditionalDeny:
    """D3 (2026-07-29): an out-of-enum `kind` on a state/handoffs/** write is
    an unconditional deny — not COORDINATOR_SCHEMA_STRICT-gated — scoped
    only to schema_name == "handoff" (state/handoffs/**, never
    handoff-archived or any other record family).
    """

    _VALID_FM = (
        "---\nkind: {kind}\ntitle: t\ncreated: 2026-07-29\nbranch: main\n"
        "status: open\npredecessor: none\ncategory: infra\n"
        "summary: a one-line summary\n---\nbody"
    )

    def _write_handoff(self, tmp_path, name, kind):
        handoff_dir = tmp_path / "state" / "handoffs"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        fp = handoff_dir / name
        content = self._VALID_FM.format(kind=kind) if kind is not None else (
            "---\ntitle: t\ncreated: 2026-07-29\nbranch: main\nstatus: open\n"
            "predecessor: none\ncategory: infra\nsummary: a one-line summary\n---\nbody"
        )
        fp.write_text(content, encoding="utf-8")
        return fp

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_off_enum_kind_denies_unconditionally(self, tmp_path, monkeypatch, strict):
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._write_handoff(tmp_path, "off-enum.md", "not-a-real-kind")
        payload = _payload("Edit", str(fp), str(tmp_path), old_string="body", new_string="body2")

        result = guard.check(payload)
        assert result is not None, "off-enum kind must deny regardless of strict mode"
        reason = _assert_deny_shape(result)
        assert "not-a-real-kind" in reason

        assert advisory_guard.check(payload) is None, "advisory must stand down in lockstep"

    def test_off_enum_kind_outside_handoff_glob_is_not_denied(self, tmp_path):
        """The unrouted-kind fallback is scoped to the handoff glob: the same
        off-enum `kind` under another path never reaches the D3 deny."""
        other = tmp_path / "docs" / "notes"
        other.mkdir(parents=True)
        fp = other / "off-enum.md"
        fp.write_text(self._VALID_FM.format(kind="not-a-real-kind"), encoding="utf-8")
        payload = _payload("Edit", str(fp), str(tmp_path), old_string="body", new_string="body2")
        assert guard.check(payload) is None

    def test_absent_kind_stays_valid(self, tmp_path):
        """An ABSENT `kind` is valid (the emitter injects the
        `session-handoff` default) — this must never deny a missing field."""
        fp = self._write_handoff(tmp_path, "absent-kind.md", None)
        payload = _payload("Edit", str(fp), str(tmp_path), old_string="body", new_string="body2")
        assert guard.check(payload) is None

    def test_valid_kind_stays_valid(self, tmp_path):
        fp = self._write_handoff(tmp_path, "valid-kind.md", "roadmap-baton")
        payload = _payload("Edit", str(fp), str(tmp_path), old_string="body", new_string="body2")
        assert guard.check(payload) is None

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_legacy_alias_kind_stays_valid(self, tmp_path, monkeypatch, strict):
        """Retired pre-rename `kind` values (spinoff-roadmap -> roadmap-baton,
        etc.) never trigger the D3 kind-enum deny itself — that much holds in
        both modes. But this is NOT the same claim as "a legacy-alias write
        is accepted end-to-end": alias tolerance is a READER contract, not a
        writer one (the on-disk `kind` enum was deliberately narrowed to
        canonical values only), so under strict mode the base schema-shape
        check (unrelated to this deny, a few lines below it) still flags a
        legacy spelling as an invalid enum value — as of the 2026-08-06
        warn-not-block ruling that is now a WARNING this module itself
        renders under strict, never a deny.

        STRICT IS LOAD-BEARING HERE, same class of tautology risk as
        `test_governed_closed_row_without_pm_approved_passes_schema_layer`
        (review: code-reviewer -- Finding 1, ae407001): without parametrizing
        on strict, this test only ever exercised non-strict mode, where
        `guard.check()` returns `None` for any advisory-shaped first hit
        regardless of whether `canonical_kind()` de-aliasing works at all —
        it would have passed even if the D3 deny's alias handling were
        broken. Parametrizing on `strict` (mirroring
        `test_off_enum_kind_denies_unconditionally`) makes the honest
        behavior explicit: this deny stands down in both modes, but the
        schema-shape path still fires (as a warning) under strict.
        """
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._write_handoff(tmp_path, "legacy-alias-kind.md", "spinoff-roadmap")
        payload = _payload("Edit", str(fp), str(tmp_path), old_string="body", new_string="body2")
        result = guard.check(payload)
        if strict == "1":
            assert result is not None, (
                "a legacy-alias kind must still surface end-to-end under strict "
                "mode, via the schema-shape path (not the D3 kind-enum deny)"
            )
            reason = _assert_advisory_shape(result)
            assert "spinoff-roadmap" in reason
        else:
            assert result is None


def _git(root: str, *args: str) -> None:
    git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, **no_console_creationflags())


def _init_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(str(root), "init", "-q")
    _git(str(root), "config", "user.email", "t@example.com")
    _git(str(root), "config", "user.name", "Test")
    (root / "README.md").write_text("init\n", encoding="utf-8")
    _git(str(root), "add", "README.md")
    _git(str(root), "commit", "-q", "-m", "init")
    return root


class TestCrossRepoTargetReachesSchemaStepAdvisoryOnly:
    """2a: cwd-vs-target defect fix (`_first_result` now resolves `repo_root`
    from the TARGET FILE's own repo, not the session cwd) plus the
    advisory-only cross-repo rule (DR-277) it enables — see `check()`'s
    docstring.

    Uses TWO real git repos (mirrors `test_bump_out_of_repo_tool_write.py`'s
    pattern) so `repo_root` genuinely differs between the session's cwd and
    the write target, reproducing the real defect shape (a session in one
    repo writing into a sibling repo's cross-repo/inbox/) rather than a
    same-repo stand-in.
    """

    def test_cross_repo_own_inbox_write_reaches_schema_step_and_warns(self, tmp_path):
        session_repo = _init_repo(tmp_path, "session-repo")
        target_repo = _init_repo(tmp_path, "target-repo")

        ctx = guard._load_context()
        # Resolve the em-id `_memo_guard_step` would derive for target_repo's
        # own basename, so the own-inbox misplacement predicate (from ==
        # landing repo, to != landing repo) genuinely fires for this write.
        target_em_id = guard._em_id_for_basename(ctx, target_repo.name)

        fp = target_repo / "cross-repo" / "inbox" / "2099-01-01-cross-repo-test.md"
        fp.parent.mkdir(parents=True)
        content = (
            f"---\nfrom: {target_em_id}\nto: some-other-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        payload = _payload("Write", str(fp), str(session_repo), content=content)

        # Same finding, evaluated IN-REPO (cwd == target repo), still denies
        # exactly as before this fix — in-repo behavior is byte-identical.
        in_repo_payload = _payload("Write", str(fp), str(target_repo), content=content)
        in_repo_result = guard.check(in_repo_payload)
        assert in_repo_result is not None
        _assert_deny_shape(in_repo_result)

        # Cross-repo (cwd == session_repo, target under target_repo): the
        # SAME own-inbox misplacement finding now reaches the schema step
        # (previously `_to_repo_relative` returned None here and the guard
        # produced nothing at all) but is advisory-only, never a deny.
        result = guard.check(payload)
        assert result is not None, (
            "cross-repo write must reach the schema/deny walk, not silently "
            "short-circuit before any validation runs"
        )
        reason = _assert_advisory_shape(result)
        assert "cross-repo/inbox/" in reason
        assert "cross-repo target" in reason

    def test_cross_repo_off_enum_handoff_kind_warns_not_denies(self, tmp_path):
        session_repo = _init_repo(tmp_path, "session-repo-2")
        target_repo = _init_repo(tmp_path, "target-repo-2")

        handoff_dir = target_repo / "state" / "handoffs"
        handoff_dir.mkdir(parents=True)
        fp = handoff_dir / "off-enum.md"
        content = (
            "---\nkind: not-a-real-kind\ntitle: t\ncreated: 2026-07-29\nbranch: main\n"
            "status: open\npredecessor: none\ncategory: infra\n"
            "summary: a one-line summary\n---\nold"
        )
        fp.write_text(content, encoding="utf-8")

        in_repo_payload = _payload("Edit", str(fp), str(target_repo),
                                    old_string="old", new_string="new")
        in_repo_result = guard.check(in_repo_payload)
        assert in_repo_result is not None
        reason = _assert_deny_shape(in_repo_result)
        assert "not-a-real-kind" in reason

        cross_repo_payload = _payload("Edit", str(fp), str(session_repo),
                                       old_string="old", new_string="new")
        result = guard.check(cross_repo_payload)
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "not-a-real-kind" in reason
        assert "cross-repo target" in reason


_GRANTED_QUEUE_RECORD = {
    "created": "2026-08-29",
    "title": "a parked entry carrying the grant that parked it",
    "body": "Body text.",
    "status": "deferred",
    "source": "A triage ceremony.",
    "risk": "r",
    "proposed_action": "p",
    "pm_approved": True,
    "deferred_by": "PM (ruling recorded in session)",
    "deferred_until": "2026-12-31",
    "case_against": "Acting now costs more than the defect does.",
    "why_blocked": "Parked pending a third consumer.",
}

_QUEUE_REL = "state/debt-backlog/2026-08-29-a-parked-entry.yaml"


def _queue_fm(**over) -> dict:
    fm = dict(_GRANTED_QUEUE_RECORD)
    fm.update(over)
    return fm


def _session_payload(session_id: str = "sess-abc123") -> dict:
    return {"session_id": session_id, "tool_name": "Write", "tool_input": {}}


class TestQueueDeferralGrantDeny:
    """C4's own independent evaluator — the chunk the plan exists for.

    Covers the three cases the chunk's TEST SURFACE names: the mutual-exclusivity
    differential against the advisory mirror, a positive (ungranted -> deny naming
    only the absent grant) and a negative (granted -> neither fires).

    Authored by the EM after the fact: this test file was never in C4's declared
    `writes:` scope, so the executor correctly declined to write it and said so.
    That is the THIRD row in this plan whose `writes:` omitted its own test file
    (C2 and C3 were the others) — recorded here because the pattern, not the
    instance, is the defect.
    """

    def test_granted_record_denies_nothing(self):
        assert guard._evaluate_queue_deferral_grant(
            _queue_fm(), _QUEUE_REL, _session_payload()
        ) is None

    @pytest.mark.parametrize(
        "over,expected_field",
        [
            ({"pm_approved": False}, "pm_approved"),
            ({"pm_approved": None}, "pm_approved"),
            ({"case_against": "   "}, "case_against"),
            ({"deferred_until": "   "}, "deferred_until"),
            ({"deferred_by": ""}, "deferred_by"),
        ],
    )
    def test_hollow_grant_denies_naming_only_the_absent_grant(self, over, expected_field):
        message = guard._evaluate_queue_deferral_grant(
            _queue_fm(**over), _QUEUE_REL, _session_payload()
        )
        assert message is not None, f"{over!r} should have denied"
        assert expected_field in message
        # The whole point of the independent evaluator (eng-director finding 3):
        # the message names the absent grant, never the unrelated required fields
        # a schema_message-derived deny would have named.
        for unrelated in ("surface", "from_repo", "change_kind"):
            assert unrelated not in message, (
                f"deny message names {unrelated!r}, which is not the violation: {message!r}"
            )

    def test_self_granted_deferral_is_refused(self):
        message = guard._evaluate_queue_deferral_grant(
            _queue_fm(deferred_by="sess-abc123"), _QUEUE_REL, _session_payload("sess-abc123")
        )
        assert message is not None and "deferred_by" in message

    def test_ceremony_identity_is_not_a_self_grant(self):
        """The carve-out that keeps this deny from breaking the ceremony whose
        landing unblocked it.

        DoE's `/debt-triage` Step 6b class 4 (`19f6b1551`, `SKILL.md:148-150`)
        writes `deferred_by: /debt-triage <session-id>` — a CEREMONY identity that
        CONTAINS the session id. A substring-based discriminator would refuse the
        ceremony's own park and break Queue Terminus outcome class 4 on the day
        this shipped, which is precisely what C4's external gate was waiting on.
        Exact equality is therefore load-bearing, not incidental — do not
        "harden" this to a substring or prefix match.
        """
        assert guard._evaluate_queue_deferral_grant(
            _queue_fm(deferred_by="/debt-triage sess-abc123"),
            _QUEUE_REL,
            _session_payload("sess-abc123"),
        ) is None

    def test_non_queue_path_is_somebody_elses_surface(self):
        assert guard._evaluate_queue_deferral_grant(
            _queue_fm(pm_approved=False), "docs/plans/whatever.md", _session_payload()
        ) is None

    def test_non_deferred_status_does_not_fire(self):
        assert guard._evaluate_queue_deferral_grant(
            _queue_fm(status="open", pm_approved=False), _QUEUE_REL, _session_payload()
        ) is None

    def test_absent_session_id_fails_open_on_the_discriminator(self):
        """A missing session signal must never manufacture a self-grant finding."""
        assert guard._evaluate_queue_deferral_grant(
            _queue_fm(), _QUEUE_REL, {"tool_name": "Write", "tool_input": {}}
        ) is None

    @pytest.mark.parametrize(
        "over",
        [
            {},
            {"pm_approved": False},
            {"case_against": "   "},
            {"deferred_until": "not-a-date"},
            {"deferred_by": ""},
            {"status": "open"},
        ],
    )
    def test_deny_and_advisory_mirror_are_mutually_exclusive(self, over):
        """The invariant the whole deny/advisory pairing rests on: the two modules
        must never both return non-None for one payload. Every existing deny
        carries such a mirror; without this one the advisory module would compute
        its own schema-shape failure for a payload the deny already refused.
        """
        fm = _queue_fm(**over)
        payload = _session_payload()
        denied = guard._evaluate_queue_deferral_grant(fm, _QUEUE_REL, payload)
        stood_down = advisory_guard._queue_deferral_grant_fires(fm, _QUEUE_REL, payload)
        assert not (denied is not None and not stood_down), (
            f"both modules non-None for {over!r}: deny={denied!r} advisory_fires={stood_down!r}"
        )
        assert bool(denied) == bool(stood_down), (
            f"deny and its advisory mirror disagree for {over!r}: "
            f"deny={denied!r} fires={stood_down!r}"
        )


class TestQueueDeferralDenyFiresThroughCheck:
    """The deny must fire through the REAL `check()`, not merely when its
    evaluator is called directly with a dict.

    This class exists because the unit tests above did not catch a shipped
    silent no-op, and could not have. Queue records are bare YAML documents
    (`match_mode: whole-document-yaml`); `parse_frontmatter` returns None for
    any content lacking a `---` fence, so the `frontmatter` argument
    `check()` hands this evaluator is STRUCTURALLY ALWAYS None for the exact
    file class the deny guards. Every direct-call test passed while the guard
    denied nothing in production.

    The plan's own falsifier caught it, reporting WARNED ONLY at a HEAD where
    the deny was written, correctly ordered, and green. Two lessons worth more
    than the fix: a test that constructs the evaluator's input by hand cannot
    prove the caller constructs it the same way, and an executable falsifier
    outranks a passing suite as delivery evidence.

    These tests drive `check()` end-to-end with a real bare-YAML payload, which
    is the shape the falsifier uses and the shape production writes.
    """

    _PROBE = (
        "created: 2026-08-29\n"
        "title: an ungranted park\n"
        "body: Body text.\n"
        "status: deferred\n"
        "source: probe\n"
        "proposed_action: none\n"
        "severity: P3\n"
    )

    def _write_payload(self, content: str, repo_root, session_id="sess-abc123"):
        return {
            "session_id": session_id,
            "tool_name": "Write",
            "cwd": str(repo_root),
            "tool_input": {
                "file_path": str(
                    Path(repo_root)
                    / "state"
                    / "improvement-queue"
                    / "2026-08-29-probe-deferred.yaml"
                ),
                "content": content,
            },
        }

    def test_bare_yaml_ungranted_deferral_is_denied_through_check(self):
        result = guard.check(self._write_payload(self._PROBE, Path.cwd()))
        assert result is not None, (
            'check() returned None for an ungranted bare-YAML deferral — the deny '
            'is a no-op on the exact file class it guards'
        )
        reason = _assert_deny_shape(result)
        assert "pm_approved" in reason
        for unrelated in ("surface", "from_repo", "change_kind"):
            assert unrelated not in reason, (
                f'deny names {unrelated!r}, which is not the violation: {reason!r}'
            )

    def test_advisory_stands_down_on_the_same_bare_yaml_payload(self):
        """Mutual exclusivity, exercised through both real entry points rather
        than through the two helpers in isolation."""
        payload = self._write_payload(self._PROBE, Path.cwd())
        assert guard.check(payload) is not None
        assert advisory_guard.check(payload) is None, (
            'both guards fired for one payload — the invariant the deny/advisory '
            'pairing rests on'
        )

    def test_fully_granted_bare_yaml_deferral_passes_check(self):
        granted = self._PROBE + (
            "pm_approved: true\n"
            'deferred_by: "PM (ruling recorded in session)"\n'
            "deferred_until: '2026-12-31'\n"
            'case_against: "Acting now costs more than the defect does."\n'
            'why_blocked: "Parked pending a third consumer."\n'
            "surface: coordinator_core/\n"
            "from_repo: agent-klabauter-em\n"
            "change_kind: script-edit\n"
        )
        assert guard.check(self._write_payload(granted, Path.cwd())) is None


class TestQueueDeferralDenyIsAgentKlabauterScoped:
    """The deny must not reach into a sibling repo's corpus.

    C3's cross-field rule was scoped on SCHEMA provenance, which a write guard
    never consults — so scoping C3 did nothing for this one, which keys on path
    pattern plus content. Nothing about `state/debt-backlog/**` says whose repo
    it is, and the guard fires in whatever session invokes the shared hook chain.

    Measured before the fix: a `/debt-triage` Step 6b class 4 park written into
    DoE's own tree — `pm_approved`, `deferred_by: /debt-triage <session-id>`,
    `deferred_until`, `why_blocked`, exactly as their `SKILL.md:148-150` writes
    one — was HARD-DENIED on the absent `case_against` their ceremony does not
    stamp. Queue Terminus outcome class 4, refused in a sibling repo by this
    repo's rule, while this chunk's own `external_gate` was certified discharged.

    Both directions matter, which is why the advisory half is pinned here too: a
    deny correctly silenced in DoE's tree while its advisory mirror still
    reported "fires" would suppress the ordinary schema warning as well, leaving
    them with neither a refusal nor a warning where they previously had a
    warning. Silence is the worse failure, not the safer one.
    """

    _CEREMONY_PARK = (
        "created: 2026-08-29\n"
        "title: a ceremony park\n"
        "body: Body text.\n"
        "status: deferred\n"
        "source: s\n"
        "risk: r\n"
        "proposed_action: p\n"
        "pm_approved: true\n"
        "deferred_by: '/debt-triage 23eee8e4'\n"
        "deferred_until: '2026-12-31'\n"
        "why_blocked: Parked at triage.\n"
    )

    def _payload(self, root):
        return {
            "session_id": "sess-abc123",
            "tool_name": "Write",
            "cwd": str(root),
            "tool_input": {
                "file_path": str(Path(root) / "state" / "debt-backlog" / "park.yaml"),
                "content": self._CEREMONY_PARK,
            },
        }

    def test_a_sibling_repos_ceremony_park_is_not_denied(self, tmp_path, monkeypatch):
        sibling = tmp_path / "coordinator-content-repo"
        (sibling / "state" / "debt-backlog").mkdir(parents=True)
        monkeypatch.setattr(guard, "read_content_root", lambda: str(sibling))
        monkeypatch.setattr(advisory_guard, "read_content_root", lambda: str(sibling))
        assert guard.check(self._payload(sibling)) is None

    def test_the_same_payload_is_denied_in_our_own_tree(self, tmp_path, monkeypatch):
        """The other half — scoping must not have disabled the rule at home."""
        sibling = tmp_path / "coordinator-content-repo"
        (sibling / "state" / "debt-backlog").mkdir(parents=True)
        monkeypatch.setattr(guard, "read_content_root", lambda: str(sibling))
        result = guard.check(self._payload(Path.cwd()))
        assert result is not None
        assert "case_against" in _assert_deny_shape(result)

    def test_evaluator_declines_on_a_doe_owned_root(self, tmp_path, monkeypatch):
        sibling = tmp_path / "coordinator-content-repo"
        sibling.mkdir(parents=True)
        monkeypatch.setattr(guard, "read_content_root", lambda: str(sibling))
        fm = {"status": "deferred", "pm_approved": True, "deferred_by": "/debt-triage x",
              "deferred_until": "2026-12-31", "why_blocked": "w"}
        assert guard._evaluate_queue_deferral_grant(
            fm, "state/debt-backlog/park.yaml", {"session_id": "s"}, "", str(sibling)
        ) is None

    def test_an_unresolvable_content_root_keeps_enforcing_locally(self, monkeypatch):
        """Fail-safe direction: a resolver that raises must not silently disable
        the guard. Under-enforcing at home is recoverable; reaching into a
        sibling is not, and neither is a rule that quietly stops working."""
        def _boom():
            raise RuntimeError("registry unavailable")
        monkeypatch.setattr(guard, "read_content_root", _boom)
        assert guard._is_doe_owned_repo(str(Path.cwd())) is False
        result = guard.check(self._payload(Path.cwd()))
        assert result is not None, "guard stopped enforcing when DoE root was unresolvable"


NL = chr(10)


class TestQueueDeferralLayersAgree:
    """The three copies of the truthiness floor must give the same verdict.

    `_cf_queue_disposition_shape` (cross-field), `_evaluate_queue_deferral_grant`
    (deny) and `_queue_deferral_grant_fires` (advisory mirror) each implement the
    floor separately and on purpose — the deny must not surface through the
    C15-governed `schema_message` leg. The cost of that deliberate duplication is
    drift, and it is not hypothetical: when the ISO-date-only rule was withdrawn on
    2026-08-29 the cross-field copy was updated and the two guard copies were not,
    so a record the validator accepted was still refused at the write. Caught by
    checking the record, not by the suite.

    This pins the three together on the cases that distinguish them.
    """

    _CASES = [
        ("2026-12-31", False),                       # calendar date
        ("revisit when a THIRD consumer appears", False),  # condition form
        ("", True),                                  # blank
        ("   ", True),                               # whitespace-only
    ]

    def _record(self, deferred_until: str) -> str:
        return (
            "created: 2026-08-29" + NL +
            "title: a park" + NL +
            "body: b" + NL +
            "status: deferred" + NL +
            "source: s" + NL +
            "risk: r" + NL +
            "proposed_action: p" + NL +
            "pm_approved: true" + NL +
            "deferred_by: PM" + NL +
            "case_against: the argument that lost" + NL +
            "why_blocked: parked" + NL +
            "deferred_until: '" + deferred_until + "'" + NL
        )

    @pytest.mark.parametrize("value,should_refuse", _CASES)
    def test_all_three_layers_agree(self, value, should_refuse):
        import yaml as _yaml
        from coordinator_core.frontmatter.schema_validate import (
            _cf_queue_disposition_shape,
        )
        text = self._record(value)
        fm = _yaml.safe_load(text)
        rel = "state/debt-backlog/park.yaml"
        payload = {"session_id": "sess-1", "tool_name": "Write", "tool_input": {}}

        cross = _cf_queue_disposition_shape(fm, local_queue_corpus=True)
        cross_refuses = cross is not None and cross.get("field") == "deferred_until"
        deny = guard._evaluate_queue_deferral_grant(fm, rel, payload, text)
        deny_refuses = deny is not None and "deferred_until" in deny
        mirror_fires = advisory_guard._queue_deferral_grant_fires(fm, rel, payload, text)

        assert cross_refuses == should_refuse, (
            f"cross-field layer disagrees for {value!r}: {cross!r}"
        )
        assert deny_refuses == should_refuse, (
            f"deny layer disagrees for {value!r}: {deny!r}"
        )
        assert mirror_fires == deny_refuses, (
            f"advisory mirror disagrees with the deny for {value!r}: "
            f"fires={mirror_fires} deny={deny!r}"
        )


class TestUnparseableFrontmatterWarns:
    """A document that OPENS a frontmatter block whose YAML does not parse
    is a FINDING, not a stand-down.

    The seam: with no parseable frontmatter there is no doc `type` to match
    a schema on, `_match_schema` returns nothing, and both siblings used to
    fall silent — the write landed and every downstream reader
    (`split_frontmatter` + `yaml.safe_load`) then saw the file as having no
    frontmatter at all rather than as a record whose keys failed to parse.
    43 such records exist across two repos, each one written past this
    guard.

    The three ways this could become a menace instead of a guard are
    covered below as first-class cases: prose with no block, a legal
    multi-document body, and an infrastructure failure in the guard's own
    machinery.
    """

    _MALFORMED = (
        "---\n"
        "title: t\n"
        "summary: [unclosed\n"
        "created: 2026-09-08\n"
        "---\n"
        "body\n"
    )

    def _unmatched_path(self, tmp_path, name):
        """A path no vendored schema claims — the stand-down seam itself.
        (On a schema-MATCHING path the existing `(missing frontmatter)`
        schema-validation finding already fires and the advisory sibling
        renders it; this branch is scoped to the no-match case so exactly
        one module ever speaks.)
        """
        docs = tmp_path / "docs"
        docs.mkdir(parents=True, exist_ok=True)
        return docs / name

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_unparseable_frontmatter_produces_a_finding(self, tmp_path, monkeypatch, strict):
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        target = self._unmatched_path(tmp_path, "malformed.md")
        payload = _payload("Write", str(target), str(tmp_path), content=self._MALFORMED)

        result = guard.check(payload)
        assert result is not None, "unparseable frontmatter must not stand down"
        rendered = _assert_advisory_shape(result)
        assert "does not parse as YAML" in rendered
        # The author cannot fix what the message does not name: kind + line.
        assert "ParserError" in rendered
        assert "line 4" in rendered, rendered
        assert "docs/malformed.md" in rendered
        # Warn, never block — 2026-08-06 ruling; and the sibling stands down.
        assert "permissionDecision" not in result["hookSpecificOutput"]
        assert advisory_guard.check(payload) is None, "advisory must stand down in lockstep"

    def test_file_with_no_frontmatter_block_produces_nothing(self, tmp_path):
        for content in (
            "# hello\n\njust prose\n",
            "# hello\n\nprose with a --- rule\n\n---\n\nmore prose\n",
            "---\n\nan opening rule that never closes\n",
        ):
            target = self._unmatched_path(tmp_path, "prose.md")
            payload = _payload("Write", str(target), str(tmp_path), content=content)
            assert guard.check(payload) is None, content
            assert advisory_guard.check(payload) is None, content

    def test_legal_multi_document_record_produces_nothing(self, tmp_path):
        """The 595-file overcount shape: `yaml.safe_load` over content
        carrying more than one `---`-separated document raises
        ComposerError. Legal YAML is not a finding.
        """
        content = (
            "---\n"
            "title: t\n"
            "type: notes\n"
            "---\n"
            "\n"
            "body\n"
            "\n"
            "---\n"
            "foo: 1\n"
            "---\n"
            "\n"
            "more\n"
        )
        # Proves the payload really is the trap shape, not a benign file.
        with pytest.raises(yaml.composer.ComposerError):
            yaml.safe_load(content)

        target = self._unmatched_path(tmp_path, "multi.md")
        payload = _payload("Write", str(target), str(tmp_path), content=content)
        assert guard.check(payload) is None
        assert advisory_guard.check(payload) is None
        assert guard._malformed_frontmatter_detail(content) is None

    def test_multi_document_frontmatter_block_is_not_a_finding(self, tmp_path):
        """Same property asserted directly on the detector, on a block that
        `safe_load` would reject and `safe_load_all` accepts.
        """
        assert guard._malformed_frontmatter_detail("---\na: 1\n") is None

    def test_infrastructure_failure_still_fails_open(self, tmp_path, monkeypatch):
        """Only the AUTHOR's malformed YAML is a finding. When the guard's
        own machinery raises, it stays silent — never a warning, never a
        block, on infra.
        """
        target = self._unmatched_path(tmp_path, "malformed.md")
        payload = _payload("Write", str(target), str(tmp_path), content=self._MALFORMED)
        assert guard.check(payload) is not None, "precondition: this payload does fire"

        def _boom(_content):
            raise RuntimeError("splitter exploded")

        monkeypatch.setattr(guard, "_split_frontmatter", _boom)
        assert guard.check(payload) is None, "an internal error must fail open"

        def _unreadable(_content):
            raise OSError("cannot read")

        monkeypatch.setattr(guard, "_split_frontmatter", _unreadable)
        assert guard.check(payload) is None, "an I/O error must fail open"


class TestRunReportGlobFallbackIsNotAClassifier:
    """Mirrors the advisory sibling's own class of the same name.
    `run-report.schema.json`'s `applies_to` is the directory-wide catch-all
    `.coordinator-local/subagent-share/*/*.md`; an undeclared-kind `.md`
    dropped there with no run-report-shaped frontmatter must draw nothing
    from either sibling.
    """

    def _sidecar_dir(self, tmp_path):
        d = tmp_path / ".coordinator-local" / "subagent-share" / "sess1"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @pytest.mark.parametrize("strict", ["0", "1"])
    def test_no_frontmatter_non_run_report_note_draws_nothing(
        self, tmp_path, monkeypatch, strict
    ):
        if strict == "1":
            monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._sidecar_dir(tmp_path) / "staff-eng-review.md"
        payload = _payload(
            "Write",
            str(fp),
            str(tmp_path),
            content="# Staff Eng Review\n\nSome free-form review notes.\n",
        )
        assert guard.check(payload) is None
        assert advisory_guard.check(payload) is None

    def test_genuine_run_report_still_warns(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._sidecar_dir(tmp_path) / "report.md"
        payload = _payload(
            "Write",
            str(fp),
            str(tmp_path),
            content="---\nstatus: not-a-real-status\n---\n\n## Observations\nbody\n",
        )
        result = guard.check(payload)
        assert result is not None
        rendered = _assert_advisory_shape(result)
        assert "run-report:" in rendered
        assert "status" in rendered
        assert advisory_guard.check(payload) is None, "strict mode is the deny sibling's turn"


class TestPlanTasksSpineIntegrityDeny:
    """The three spine defects a per-ROW loop structurally cannot see.

    Before `plan_tasks_spine_integrity_errors`, all three passed the write
    guards SILENTLY while a single out-of-enum field in one row was reported —
    enforcement was inverted, weakest on the worst class. Each test below is a
    real corpus shape, not an invented one:

      * `## Spine` instead of `## Tasks` — agent-klabauter
        docs/plans/2026-09-07-dispatch-emit-runtime-pathspec-and-test-locator.md,
        authored the day before this landed, with both guards live.
      * an unparseable block — coordinator-content-repo
        docs/plans/2026-08-20-make-the-atlas-mechanical.md, where the lenient
        `parse_yaml` returned 9 rows of a 15-row spine and the guard validated
        the 9 it invented.
      * a dangling `depends_on[].chunk` — agent-klabauter
        docs/plans/2026-08-28-the-currency-signal-stops-one-hop-short-of-the-door.md.

    Mirrors TestPlanTasksSpineDeny's fixtures and drives `guard.check`, so the
    warn-vs-deny shape is the existing one and only the finding is new.
    """

    _HEAD = (
        "---\ntitle: Test plan\ncreated: 2026-09-08\nauthor: test\nstatus: draft\n---\n\n"
        "# Plan\n\n"
    )

    def _plan_path(self, tmp_path):
        d = tmp_path / "docs" / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return d / "2026-09-08-test-plan.md"

    def _check(self, tmp_path, body):
        fp = self._plan_path(tmp_path)
        old_content = self._HEAD
        fp.write_text(old_content, encoding="utf-8")
        new_content = old_content + body
        return guard.check(
            _payload(
                "Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content
            )
        )

    _GOOD_ROW = (
        "- id: C1\n"
        "  title: Do a thing\n"
        "  change_kind: script-edit\n"
        "  surface: coordinator/bin/foo\n"
        "  writes: []\n"
    )

    def test_absent_spine_stays_silent_even_under_strict(self, tmp_path, monkeypatch):
        """A plan mid-authoring has no spine yet. ABSENT is a legitimate state
        and never becomes a finding — the whole reason the door discriminates
        it from MALFORMED rather than collapsing both into one falsy status.
        """
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        assert self._check(tmp_path, "## Tasks\n\nTo be written.\n") is None

    def test_fence_outside_tasks_heading_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        body = "## Spine\n\n```yaml plan-tasks\n" + self._GOOD_ROW + "```\n"
        result = self._check(tmp_path, body)
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "(plan-tasks block)" in reason
        assert "`## Tasks`" in reason

    def test_unparseable_spine_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        body = (
            "## Tasks\n\n```yaml plan-tasks\n"
            + self._GOOD_ROW
            + "  note: an unquoted scalar that then\n"
            "    runs on: like a mapping key\n"
            "```\n"
        )
        result = self._check(tmp_path, body)
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "does not parse" in reason

    def test_unparseable_fixture_is_non_vacuous(self):
        """Pins the TRAP, not a description of it: the repo's lenient
        `parse_yaml` must NOT raise on this fixture (that leniency is why the
        guards' own except-branch never fired), while PyYAML — what every real
        spine consumer asks — must refuse it outright.
        """
        import yaml as _yaml

        from coordinator_core.frontmatter.schema_validate import parse_yaml

        block = (
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "  note: an unquoted scalar that then\n"
            "    runs on: like a mapping key\n"
        )
        parse_yaml(block)  # lenient: returns, does not raise — the trap
        with pytest.raises(_yaml.YAMLError):
            _yaml.safe_load(block)

    def test_dangling_depends_on_chunk_warns_under_strict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        body = (
            "## Tasks\n\n```yaml plan-tasks\n"
            + self._GOOD_ROW
            + "- id: C2\n"
            "  title: Do another thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/bar\n"
            "  writes: []\n"
            "  depends_on:\n"
            "    - chunk: C7\n"
            "      gate_kind: epistemic-premise\n"
            "```\n"
        )
        result = self._check(tmp_path, body)
        assert result is not None
        reason = _assert_advisory_shape(result)
        assert "tasks[C2].depends_on[0].chunk" in reason
        assert "C7" in reason

    def test_resolvable_depends_on_stays_silent_under_strict(self, tmp_path, monkeypatch):
        """The negative half of the dangling test — an edge onto a row that IS
        in this spine is the ordinary case and must never fire.
        """
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        body = (
            "## Tasks\n\n```yaml plan-tasks\n"
            + self._GOOD_ROW
            + "- id: C2\n"
            "  title: Do another thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/bar\n"
            "  writes: []\n"
            "  depends_on:\n"
            "    - chunk: C1\n"
            "      gate_kind: epistemic-premise\n"
            "```\n"
        )
        assert self._check(tmp_path, body) is None

    def test_siblings_report_the_identical_finding(self, tmp_path):
        """Both guards share the `plan_tasks_spine_errors` driver (P084-C2),
        but each declares its OWN leg subset — the deny guard omits
        "ordering", the advisory guard includes it — so the two no longer
        report the identical finding for every spine. This fixture's single
        clean row exercises only the legs both sides declare (integrity,
        per_row), so it still proves identical per-row findings there; a
        spine that violates ordering would diverge (see
        `test_plan_tasks_spine_sequence_parity.py` for that assertion).
        """
        import coordinator_core.frontmatter.schema_validate as sv
        from coordinator_core.write_guards import (
            validate_frontmatter_schema_advisory as advisory_mod,
        )

        schemas = {"plan-tasks": sv._PLAN_TASKS_SCHEMA_DICT}
        source = self._HEAD + "## Spine\n\n```yaml plan-tasks\n" + self._GOOD_ROW + "```\n"
        fm = sv.parse_frontmatter(source).get("frontmatter")
        assert guard._plan_tasks_spine_errors(
            source, schemas, fm
        ) == advisory_mod._plan_tasks_spine_errors(source, schemas, fm)


class TestUnvendoredOfferableAdvisory:
    """C7 (docs/plans/2026-09-11-vendored-schemas-and-the-work-state-contract.md):
    the baton's item 3 — `_unvendored_offerable_doc_type` and
    `_unvendored_offerable_message` already exist (the loud path Census row 4
    found a live gap of 0 for) but no test referenced either. Pins the
    non-blocking `[unvendored-schema gap]` advisory across the three shapes
    the manifest itself declares (applies_to glob, sidecar suffix, `kind:`
    fallback) plus the negative case where the schema IS vendored.

    No production change (row body) -- these tests exercise the existing
    `_load_context`-derived manifest path with a synthetic `docTypes` list
    swapped in, since the real vendored corpus's gap is 0 and cannot exhibit
    the finding on its own.
    """

    def _ctx_with_doc_types(self, doc_types):
        ctx = guard._load_context()
        ctx.manifest = {"docTypes": doc_types}
        return ctx

    def _patch_context(self, monkeypatch, doc_types):
        ctx = self._ctx_with_doc_types(doc_types)
        monkeypatch.setattr(guard, "_load_context", lambda _forensics=None: ctx)

    def _assert_gap_shape(self, result: dict, schema_name: str, type_: str) -> None:
        assert result is not None
        hso = result["hookSpecificOutput"]
        assert hso["hookEventName"] == "PreToolUse"
        assert "permissionDecision" not in hso
        assert set(hso.keys()) == {"hookEventName", "additionalContext"}
        message = hso["additionalContext"]
        assert message.startswith("[unvendored-schema gap]")
        assert type_ in message
        assert schema_name in message

    def test_applies_to_glob_gap_fires_advisory(self, tmp_path, monkeypatch):
        self._patch_context(
            monkeypatch,
            [
                {
                    "offerable": True,
                    "schemaName": "zzz-test-unvendored-glob",
                    "type": "zzz-test-glob-type",
                    "applies_to": "zzz-unvendored/*.md",
                }
            ],
        )
        d = tmp_path / "zzz-unvendored"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "foo.md"
        fp.write_text("plain body, no frontmatter block", encoding="utf-8")
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content="plain body"))
        self._assert_gap_shape(result, "zzz-test-unvendored-glob", "zzz-test-glob-type")

    def test_sidecar_suffix_gap_fires_advisory(self, tmp_path, monkeypatch):
        self._patch_context(
            monkeypatch,
            [
                {
                    "offerable": True,
                    "schemaName": "zzz-test-unvendored-sidecar",
                    "type": "zzz-test-sidecar-type",
                    "isSidecar": True,
                    "suffix": "zzz-test-suffix",
                }
            ],
        )
        fp = tmp_path / "some-plan.zzz-test-suffix.md"
        fp.write_text("plain body, no frontmatter block", encoding="utf-8")
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content="plain body"))
        self._assert_gap_shape(result, "zzz-test-unvendored-sidecar", "zzz-test-sidecar-type")

    def test_kind_fallback_gap_fires_advisory(self, tmp_path, monkeypatch):
        self._patch_context(
            monkeypatch,
            [
                {
                    "offerable": True,
                    "schemaName": "zzz-test-unvendored-kind",
                    "type": "zzz-test-kind-type",
                }
            ],
        )
        fp = tmp_path / "some-doc.md"
        fm = "---\nkind: zzz-test-kind-type\n---\nbody"
        fp.write_text(fm, encoding="utf-8")
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content=fm))
        self._assert_gap_shape(result, "zzz-test-unvendored-kind", "zzz-test-kind-type")

    def test_schema_already_vendored_yields_nothing(self, tmp_path, monkeypatch):
        self._patch_context(
            monkeypatch,
            [
                {
                    "offerable": True,
                    "schemaName": "handoff",
                    "type": "zzz-test-vendored-type",
                    "applies_to": "zzz-vendored/*.md",
                }
            ],
        )
        d = tmp_path / "zzz-vendored"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "foo.md"
        fp.write_text("plain body, no frontmatter block", encoding="utf-8")
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content="plain body"))
        assert result is None


class TestMemoContractInViolationMessage:
    def _memo_fixture(self, tmp_path):
        d = tmp_path / "cross-repo" / "inbox"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "2099-01-01-memo-contract-test.md"
        content = "---\ntitle: t\nkind: reply\n---\nbody"
        fp.write_text(content, encoding="utf-8")
        return fp, content

    def test_memo_contract_appended_to_strict_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp, content = self._memo_fixture(tmp_path)
        result = guard.check(_payload("Write", str(fp), str(tmp_path), content=content))
        assert result is not None
        hso = result["hookSpecificOutput"]
        text = hso.get("permissionDecisionReason") or hso.get("additionalContext")
        assert "Full contract:" in text
        assert "picked_up_by" in text

    def test_memo_contract_absent_from_non_memo_message(self):
        msg = guard._violation_message("handoff", [{"field": "title", "error": "required"}])
        assert "Full contract" not in msg

    def test_memo_contract_evaluate_appends_for_memo_schema_only(self):
        schema = json.loads(
            (Path(guard.__file__).resolve().parents[1] / "contract" / "cross-repo-memo.schema.json")
            .read_text(encoding="utf-8")
        )
        msg = guard._evaluate_schema_validation("cross-repo-memo", schema, {"title": "t"}, "", "x.md", {})
        assert msg and "Full contract:" in msg and "picked_up_by" in msg
