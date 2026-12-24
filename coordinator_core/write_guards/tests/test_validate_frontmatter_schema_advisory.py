"""Behavioral tests for
coordinator_core.write_guards.validate_frontmatter_schema_advisory — the
warn-mode (default) leg of the fan-in split of DoE's
validate-frontmatter-schema.py PreToolUse hook.

Requires the sibling coordinator-content-repo checkout (for coordinator/schemas/ and the
registry manifest) — skipped entirely when absent, per the
coordinator_core.testing.content_root convention (parity-oracle tests that need
real schema content, not a synthetic stand-in, follow this same pattern
elsewhere in this tree; see the `orient-assemble brief` envelope-schema
conformance test).

`read_content_root` is monkeypatched to the resolved sibling root for
every test (rather than relying on REPO_CONTENT_ROOT / machine-local at test
time) so the suite is deterministic regardless of this machine's registry
state.

Covers: non-write-tool/non-dict-tool_input passthrough, content-root-unresolvable
fail-open, the four warn-by-default payloads (schema-validation warning,
mislocated-memo offer, routing-mismatch offer, scaffold offer) firing in
default (non-strict) mode and going silent (None) under
COORDINATOR_SCHEMA_STRICT=1 (that shape belongs to the deny sibling), the
own-inbox misplacement guard staying silent here (unconditional-deny,
exclusively the deny sibling's territory) even though a schema-valid memo
would otherwise warn, a fully schema-conformant handoff/memo write passing
through silently, and the module contract (CLASS/MATCHERS/PRIORITY).

Spec backlink: coordinator-content-repo:pln-hook-fan-in-fold-the-pretoolus-27c1e9 § C11
Source: coordinator-content-repo coordinator/hooks/scripts/validate-frontmatter-schema.py
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import yaml

from coordinator_core.bash_guards._override_doc import OVERRIDE_KEYS_DOC_DISPLAY
from coordinator_core.frontmatter.schema_validate import compute_grouping_digest
from coordinator_core.testing.content_root import content_root_and_present
from coordinator_core.testing import git_setup
from coordinator_core.write_guards import _schema_cache as schema_cache
from coordinator_core.write_guards import validate_frontmatter_schema_advisory as guard
from coordinator_core.write_guards import validate_frontmatter_schema_deny as deny_guard

pytestmark = pytest.mark.complete

_content_root, _doe_present = content_root_and_present()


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


def _payload(tool_name, file_path, cwd, **tool_input_extra):
    tool_input = {"file_path": file_path}
    tool_input.update(tool_input_extra)
    return {"tool_name": tool_name, "tool_input": tool_input, "cwd": cwd}


def _advisory_text(result: dict) -> str:
    hso = result["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hso
    assert "additionalContext" in hso
    return hso["additionalContext"]


class TestModuleContract:
    def test_class_matchers_priority(self):
        assert guard.CLASS == "advisory"
        assert guard.MATCHERS == ["Write", "Edit", "MultiEdit"]
        assert guard.PRIORITY == 100


class TestGateOnToolAndPayloadShape:
    def test_non_guarded_tool_passes_through(self, tmp_path):
        assert guard.check(_payload("Read", str(tmp_path / "x.md"), str(tmp_path))) is None

    def test_tool_input_not_dict_passes_through(self):
        assert guard.check({"tool_name": "Write", "tool_input": "nope"}) is None

    def test_missing_file_path_passes_through(self, tmp_path):
        assert guard.check({"tool_name": "Write", "tool_input": {}, "cwd": str(tmp_path)}) is None

    def test_content_root_unresolvable_still_warns_via_vendored_schemas(self, tmp_path, monkeypatch):
        # Pre-repoint this fully fail-opened (registry unresolvable -> zero
        # enforcement). Post-repoint (AC2), schema-shape advisories no
        # longer depend on the DoE sibling at all -- the corpus is vendored
        # in-repo, so a title-only handoff still warns even with the
        # sibling unreachable. Manifest-derived behaviour (scaffold offers,
        # which need the offerable-doc-types map) still degrades silently,
        # which is why this hits the schema-warning path rather than the
        # scaffold-offer path for a brand-new file.
        monkeypatch.setattr(guard, "read_content_root", lambda: None)
        result = guard.check(
            _payload("Write", str(tmp_path / "state" / "handoffs" / "x.md"), str(tmp_path),
                     content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "handoff:" in text


class TestSchemaCorpusResolutionWithDoeSiblingAbsent:
    """AC2 twin (docs/plans/2026-08-06-repoint-write-enforcement-at-vendored-
    corpus.md): the advisory guard still validates against the schema
    corpus with the DoE sibling completely unreachable, because the corpus
    is vendored in-repo now instead of read from coordinator-content-repo's live working
    tree. Only manifest-DERIVED behaviour (memo routing, scaffold offers)
    is expected to degrade.
    """

    def _absent_content_root(self, monkeypatch):
        monkeypatch.setattr(guard, "read_content_root", lambda: None)

    def test_schema_shape_warning_still_fires_with_sibling_absent(self, tmp_path, monkeypatch):
        self._absent_content_root(monkeypatch)
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "handoff:" in text

    def test_fully_conformant_handoff_still_passes_with_sibling_absent(self, tmp_path, monkeypatch):
        self._absent_content_root(monkeypatch)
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

    def test_registry_still_resolves_vendored_schemas_dir_with_sibling_absent(self, monkeypatch):
        self._absent_content_root(monkeypatch)
        registry = guard._load_doe_registry()
        assert registry is not None
        # Manifest-derived fields degrade to empty defaults, never a crash.
        assert registry["manifest"] == {}
        assert registry["central_em_ids"] == set()
        assert registry["central_canonical_id"] is None


class TestSchemaCorpusSourcePinned:
    """AC3 twin: pins the resolution SOURCE, not just behaviour — asserts
    the guard's resolved schemas directory is the in-repo vendored path and
    is never derived from `read_content_root()`.
    """

    def test_resolved_schemas_dir_is_the_vendored_in_repo_path(self):
        assert guard._VENDORED_SCHEMAS_DIR == (
            Path(guard.__file__).resolve().parents[1] / "frontmatter" / "schemas"
        )
        assert guard._VENDORED_SCHEMAS_DIR.is_dir()

    def test_resolved_schemas_dir_does_not_move_when_content_root_changes(self, tmp_path, monkeypatch):
        fake_content_root = str(tmp_path / "not-a-real-coordinator-content-repo-checkout")
        monkeypatch.setattr(guard, "read_content_root", lambda: fake_content_root)
        # _VENDORED_SCHEMAS_DIR is a module-level constant -- re-pointing
        # read_content_root() cannot move it, unlike the old
        # content_root-derived schemas_dir it replaces.
        assert guard._VENDORED_SCHEMAS_DIR == (
            Path(guard.__file__).resolve().parents[1] / "frontmatter" / "schemas"
        )
        repo_root = Path(guard.__file__).resolve().parents[2]
        assert "coordinator" not in guard._VENDORED_SCHEMAS_DIR.relative_to(repo_root).parts

    def test_resolved_schemas_dir_is_never_derived_from_read_content_root(self):
        assert str(guard._VENDORED_SCHEMAS_DIR) != str(Path(_content_root) / "coordinator" / "schemas")
        assert guard._VENDORED_SCHEMAS_DIR.resolve().is_relative_to(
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
        the discriminator the helper checks)."""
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

    def test_absent_path_calls_once_and_never_sleeps_or_retries(self, tmp_path, monkeypatch):
        """A missing path (partial install, no schemas tree, permissions
        problem) is a STEADY STATE, not a race — assert the attempt count
        and that time.sleep is never invoked, never wall-time."""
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

    def test_transient_schema_load_failure_still_warns_like_today(self, tmp_path, monkeypatch):
        """A schema corpus read that fails once (torn write) then succeeds
        must produce the SAME warning it would have with no torn-write at
        all — the retry must never surface a weaker verdict than a clean
        read (and never a STRONGER one either — this module never denies).
        """
        real_load_schemas = guard.load_schemas
        calls = {"n": 0}

        def flaky_load_schemas(schemas_dir):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("torn write on first read")
            return real_load_schemas(schemas_dir)

        monkeypatch.setattr(guard, "load_schemas", flaky_load_schemas)

        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert calls["n"] >= 1

    def test_permanently_malformed_schema_corpus_still_fails_open(self, tmp_path, monkeypatch):
        """Once every retry attempt is exhausted, behavior must be identical
        to today: `check()` returns None (fail-open on infra), never an
        advisory manufactured from partial state.
        """

        def always_broken(schemas_dir):
            raise ValueError("schemas dir is permanently malformed")

        monkeypatch.setattr(guard, "load_schemas", always_broken)

        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is None

    def test_missing_manifest_degrades_manifest_only_with_no_sleep(self, tmp_path, monkeypatch):
        # Pre-repoint this fully fail-opened (missing manifest -> zero
        # enforcement, registry unresolvable). Post-repoint (AC2), the
        # schema corpus is vendored in-repo and no longer coupled to the
        # manifest read, so a missing manifest degrades ONLY the
        # manifest-derived behaviour (scaffold offers, memo routing) --
        # schema-shape validation still fires. The "no sleep" assertion
        # (an absent manifest path is never retried) still holds.
        sleep_calls = {"n": 0}
        monkeypatch.setattr(guard.time, "sleep", lambda secs: sleep_calls.__setitem__("n", sleep_calls["n"] + 1))
        fake_root = str(tmp_path / "nonexistent-coordinator-content-repo-root")
        monkeypatch.setattr(guard, "read_content_root", lambda: fake_root)
        result = guard.check(
            _payload("Write", "/tmp/state/handoffs/x.md", "/tmp", content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "handoff:" in text
        assert sleep_calls["n"] == 0


class TestSchemaValidationWarn:
    def _handoff_path(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        return d / "existing.md"

    def test_missing_required_fields_warns(self, tmp_path, monkeypatch):
        from coordinator_core.bash_guards import _helpers

        monkeypatch.setattr(_helpers, "_override_keys_doc_reachable", lambda: True)
        fp = self._handoff_path(tmp_path)
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        # The override-key pointer is
        # now audience-gated via `operator_override_note`
        # (`session.identity.resolves_em_audience`), which requires a
        # real envelope (a `session_id`, no `agent_id`) to positively
        # resolve EM before rendering the pointer at all -- see that
        # function's own docstring. This EM-shaped payload exercises the
        # positive branch; audience-gating itself (subagent -> "") is
        # covered by `operator_override_note`'s own tests.
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body"
        )
        payload["session_id"] = "test-session-em"
        result = guard.check(payload)
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "handoff:" in text
        # AC9 remediation (chunk C9, agent-facing-messages-not-apology plan):
        # the override key itself is no longer named in agent-facing text --
        # only that an override route exists, routed to the doc.
        assert "COORDINATOR_SCHEMA_STRICT" not in text
        # DR-290 form 2: the pointer a MESSAGE reader sees is the
        # settings-root form (`_override_doc.OVERRIDE_KEYS_DOC_DISPLAY`),
        # not the repo-root-relative resolution form
        # (`OVERRIDE_KEYS_DOC`) a caller joins to a repo root. Asserted
        # against the constant so the two forms cannot drift apart here
        # again -- a literal copy of either one re-opens that gap.
        assert OVERRIDE_KEYS_DOC_DISPLAY in text

    def test_missing_required_fields_subagent_audience_no_pointer(self, tmp_path):
        # This module used to hand-roll
        # the override-doc pointer for EVERY audience,
        # a dispatched subagent included. A subagent-shaped payload (an
        # `agent_id`) must now degrade to no pointer at all.
        fp = self._handoff_path(tmp_path)
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body"
        )
        payload["session_id"] = "test-session-subagent"
        payload["agent_id"] = "a" * 16
        result = guard.check(payload)
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        # Against the constant, not a literal: the literal this test used
        # to name is the resolution form, which the rendered pointer never
        # contains -- a negative assertion on it passes whether or not the
        # pointer was suppressed, which is no assertion at all.
        assert OVERRIDE_KEYS_DOC_DISPLAY not in text
        assert "COORDINATOR_SCHEMA_STRICT" not in text

    def test_strict_mode_yields_none_not_mine(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = self._handoff_path(tmp_path)
        fp.write_text("---\ntitle: t\n---\nold body", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old body", new_string="new body")
        )
        assert result is None

    def test_fully_conformant_handoff_passes_through_silent(self, tmp_path):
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


class TestRunReportGlobFallbackIsNotAClassifier:
    """`run-report.schema.json`'s `applies_to` is the directory-wide
    catch-all `.coordinator-local/subagent-share/*/*.md`. An undeclared-kind
    `.md` dropped in that shared sidecar directory with no run-report-shaped
    frontmatter is unclassified noise, not a malformed run-report, and must
    draw no warning.
    """

    def _sidecar_dir(self, tmp_path):
        d = tmp_path / ".coordinator-local" / "subagent-share" / "sess1"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_no_frontmatter_non_run_report_note_draws_no_warning(self, tmp_path):
        fp = self._sidecar_dir(tmp_path) / "staff-eng-review.md"
        payload = _payload(
            "Write",
            str(fp),
            str(tmp_path),
            content="# Staff Eng Review\n\nSome free-form review notes.\n",
        )
        assert guard.check(payload) is None

    def test_genuine_run_report_still_validates(self, tmp_path):
        fp = self._sidecar_dir(tmp_path) / "report.md"
        payload = _payload(
            "Write",
            str(fp),
            str(tmp_path),
            content="---\nstatus: not-a-real-status\n---\n\n## Observations\nbody\n",
        )
        result = guard.check(payload)
        assert result is not None
        text = _advisory_text(result)
        assert "run-report:" in text
        assert "status" in text


class TestWholeDocumentRecordsMatchMode:
    """C6 (docs/plans/2026-09-11-vendored-schemas-and-the-work-state-contract.md):
    `match_mode: "whole-document-records"`, mirrored here on the advisory
    leg. `_validate_whole_document_records` is defined once in the deny
    module and imported here -- this class exercises this module's own
    `_evaluate_schema_validation_advisory` wiring of it directly (a pure
    function, no DoE sibling / manifest needed), same as the deny sibling's
    equivalent class.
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
        result = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[1]." in text

    def test_non_dict_element_reports_not_an_object(self):
        content = "- id: a\n  title: A\n- just a string\n"
        result = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert result is not None
        text = _advisory_text(result)
        assert "record 1 is not an object" in text

    def test_bare_object_reports_expected_array(self):
        content = "id: a\ntitle: A\n"
        result = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert result is not None
        text = _advisory_text(result)
        assert "expected an array of records" in text

    def test_empty_list_is_valid(self):
        # See the deny sibling's identically-named test for why `.json` is
        # needed to exercise a real top-level empty list through the shared
        # restricted-YAML parser.
        result = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, "[]\n", "fixture.json", {},
        )
        assert result is None

    def test_all_conformant_records_pass(self):
        content = "- id: a\n  title: A\n- id: b\n  title: B\n"
        result = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert result is None

    def test_whole_document_yaml_over_top_level_list_keeps_todays_message(self):
        yaml_schema = dict(self._schema, match_mode="whole-document-yaml")
        content = "- id: a\n  title: A\n"
        result = guard._evaluate_schema_validation_advisory(
            "fixture-yaml", yaml_schema, None, content, "fixture.yaml", {},
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[1]." not in text
        assert "fm_dict must be a dict or None, got list" in text

    def test_mutual_exclusivity_advisory_fires_default_stands_down_strict(self, monkeypatch):
        content = "- id: a\n  title: A\n- id: b\n"
        deny_message = deny_guard._evaluate_schema_validation(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert deny_message is not None

        advisory_default = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert advisory_default is not None

        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        advisory_strict = guard._evaluate_schema_validation_advisory(
            "fixture-records", self._schema, None, content, "fixture.yaml", {},
        )
        assert advisory_strict is None


class TestMemoOffers:
    def test_mislocated_memo_path_offers_cli(self, tmp_path):
        d = tmp_path / "state" / "memos"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "hand-rolled.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="To: someone\nFrom: me\n\nhi")
        )
        assert result is not None
        assert "[cross-repo-memo offer]" in _advisory_text(result)

    def test_mislocated_memo_strict_mode_yields_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "memos"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "hand-rolled.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="To: someone\nFrom: me\n\nhi")
        )
        assert result is None

    def test_canonical_cross_repo_write_is_not_mislocated(self, tmp_path):
        d = tmp_path / "cross-repo" / "archive"
        d.mkdir(parents=True, exist_ok=True)
        assert guard.is_memo_path_mislocated("cross-repo/archive/2026-01-01-x.md") is False


class TestOwnInboxIsDenySiblingTerritory:
    """The own-inbox guard is an UNCONDITIONAL deny in the source hook —
    never gated on COORDINATOR_SCHEMA_STRICT. This module must never emit an
    advisory for it (that would violate the mutual-exclusivity contract with
    the deny sibling), even when the memo itself is otherwise fully
    schema-conformant (i.e. would silently pass schema validation on its
    own merits).
    """

    def test_own_inbox_misplacement_yields_none(self):
        # Uses the real coordinator-content-repo checkout as both cwd (repo root) and the
        # REPO_CONTENT_ROOT-resolved central path, so the guard's
        # this-repo-is-central branch engages. No file is ever opened for a
        # Write payload's own content (see _memo_guards_decision), so this
        # never touches disk.
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-own-inbox-test.md"
        memo_content = (
            "---\nfrom: coordinator-content-repo-em\nto: example-game-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        result = guard.check(_payload("Write", fp, _content_root, content=memo_content))
        assert result is None

    def test_correct_inbound_memo_passes_through_silent(self):
        fp = f"{_content_root}/cross-repo/inbox/2099-01-01-fake-correct-inbound-test.md"
        memo_content = (
            "---\nfrom: example-game-repo-em\nto: coordinator-content-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        result = guard.check(_payload("Write", fp, _content_root, content=memo_content))
        assert result is None


class TestRoutingMismatchOffer:
    def test_routing_mismatch_offers_redirect(self):
        fp = f"{_content_root}/cross-repo/2099-01-01-fake-routing-mismatch-test.md"
        memo_content = (
            "---\nfrom: example-game-repo-em\nto: example-retrieval-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        result = guard.check(_payload("Write", fp, _content_root, content=memo_content))
        assert result is not None
        text = _advisory_text(result)
        assert "[cross-repo-memo routing offer]" in text
        assert "example-retrieval-repo-em" in text

    def test_routing_mismatch_strict_mode_yields_none(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        fp = f"{_content_root}/cross-repo/2099-01-01-fake-routing-mismatch-strict-test.md"
        memo_content = (
            "---\nfrom: example-game-repo-em\nto: example-retrieval-repo-em\ntopic: test\ntitle: t\n"
            "created: 2026-07-29\nstatus: open\ndelivery_mode: receiver-repo\n---\nbody"
        )
        result = guard.check(_payload("Write", fp, _content_root, content=memo_content))
        assert result is None


class TestScaffoldOffer:
    def test_new_schema_matching_file_offers_scaffolder(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "brand-new.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        text = _advisory_text(result)
        assert "[scaffold offer]" in text
        assert "coordinator-doc-new --type handoff" in text

    def test_scaffold_offer_names_the_adopt_command_with_the_flagged_path(self, tmp_path):
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "brand-new.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        assert (
            "coordinator-doc-new --type handoff --from-body state/handoffs/brand-new.md"
            in _advisory_text(result)
        )

    def test_scaffold_offer_strict_mode_yields_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "brand-new.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is None

    def test_existing_file_does_not_trigger_scaffold_offer(self, tmp_path):
        # New-file-only discriminator (C0a): an Edit against an
        # already-existing schema-matching file must never re-trigger the
        # scaffold offer -- it falls through to schema validation instead.
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "existing.md"
        fp.write_text("---\ntitle: t\n---\nold", encoding="utf-8")
        result = guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string="old", new_string="new")
        )
        assert result is not None
        assert "[scaffold offer]" not in _advisory_text(result)
        assert "[frontmatter-schema warning]" in _advisory_text(result)


class TestNonMemoPathUntouched:
    def test_unrelated_path_with_no_schema_match_passes_through(self, tmp_path):
        fp = tmp_path / "README.md"
        result = guard.check(
            _payload("Write", str(fp), str(tmp_path), content="# hello\n\nnothing schema-shaped here")
        )
        assert result is None


class TestPlanTasksSpineWarn:
    """Write-time row validation of a plan's `## Tasks` task-spine fenced
    block against coordinator/schemas/plan-tasks.schema.json — closed enums
    (change_kind/disposition/queue_scope) were previously enforced only by
    agent-klabauter's mutation verb, which sees only rows a mutation touches; a
    hand-authored row bypassed it entirely (the incident this covers).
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
        fp = self._plan_path(tmp_path)
        old_content = self._FRONTMATTER
        fp.write_text(old_content, encoding="utf-8")
        new_content = self._FRONTMATTER + tasks_block
        return guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=old_content, new_string=new_content)
        )

    def test_valid_spine_passes_silent(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        assert self._write_and_check(tmp_path, tasks_block) is None

    def test_bad_change_kind_warns_naming_row_and_field(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-port\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        result = self._write_and_check(tmp_path, tasks_block)
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "tasks[C1].change_kind" in text
        assert 'invalid enum value "script-port"' in text
        assert "Schema: coordinator_core/frontmatter/schemas/plan.schema.json" in text
        assert len(text.encode("utf-8")) <= 300

    def test_bad_disposition_warns(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "  disposition: done\n"
            "```\n"
        )
        result = self._write_and_check(tmp_path, tasks_block)
        assert result is not None
        text = _advisory_text(result)
        assert "tasks[C1].disposition" in text
        assert 'invalid enum value "done"' in text

    def test_bad_queue_scope_warns(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "  queue_scope: global\n"
            "```\n"
        )
        result = self._write_and_check(tmp_path, tasks_block)
        assert result is not None
        text = _advisory_text(result)
        assert "tasks[C1].queue_scope" in text
        assert 'invalid enum value "global"' in text

    def test_zero_fences_is_silent_noop(self, tmp_path):
        # No spine yet -- legitimate mid-authoring state, not a finding.
        assert self._write_and_check(tmp_path, "\nNo spine yet.\n") is None

    def test_two_fences_is_reported_not_delegated(self, tmp_path):
        """MALFORMED (>1 fence) is a finding here now.

        This test previously asserted silence, on the stated grounds that
        MALFORMED "is plan-coverage-checker's fail-loud, not duplicated here."
        That delegation named no artifact that could discharge it:
        `coordinator/agents/plan-coverage-checker.md` is an EM-dispatched
        review-time SUBAGENT with no Edit tool, so it cannot see a write, and a
        plan edited after its review — or never reviewed — was covered by
        nothing. The corpus is the evidence: agent-klabauter
        docs/plans/2026-09-07-dispatch-emit-runtime-pathspec-and-test-locator.md
        landed a spine under a `## Spine` heading, with both guards live, and
        neither said a word.

        `test_zero_fences_is_silent_noop` above is unchanged and is the half
        that matters for false positives: ABSENT stays silent, because a plan
        mid-authoring legitimately has no spine.
        """
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n  title: a\n  change_kind: script-edit\n  surface: x\n"
            "```\n"
            "```yaml plan-tasks\n"
            "- id: C2\n  title: b\n  change_kind: script-edit\n  surface: y\n"
            "```\n"
        )
        result = self._write_and_check(tmp_path, tasks_block)
        assert result is not None
        assert "(plan-tasks block)" in _advisory_text(result)

    def test_row_missing_id_names_zero_based_index(self, tmp_path):
        tasks_block = (
            "```yaml plan-tasks\n"
            "- title: Do a thing\n"
            "  change_kind: bogus\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        result = self._write_and_check(tmp_path, tasks_block)
        assert result is not None
        text = _advisory_text(result)
        assert "tasks[index 0]" in text

    def test_strict_mode_yields_none_not_mine(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-port\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        assert self._write_and_check(tmp_path, tasks_block) is None

    def test_governed_closed_row_without_pm_approved_passes_schema_layer(self, tmp_path):
        """Gap 1 regression (2026-07-29 grouping-approval contract,
        write-guard-bypass fix), advisory-guard mirror of the deny sibling's
        `test_governed_closed_row_without_pm_approved_passes_schema_layer`
        (test_validate_frontmatter_schema_deny.py). On a GOVERNED plan a
        closed row carries NO `pm_approved` key by design -- authorization
        lives in the plan's `grouping_approvals` block, not the row. Before
        the fix, this advisory guard's `_plan_tasks_spine_errors` validated
        every row against the raw, UNFILTERED vendored schema (whose
        `deferred=>pm_approved` and CLOSED-dispositions=>pm_approved
        allOf/if-then branches ARE evaluated) regardless of governed status,
        so a fully-approved governed plan's closed row would have warned at
        the schema layer even though the plan's grouping approval had
        already cleared it. This is the test that would have caught that on
        the advisory side specifically -- it drives `guard.check` directly,
        exercising the same governed-aware filtering path the deny sibling's
        test exercises, but asserting silence (None) rather than a deny,
        matching this guard's warn-not-block contract.
        """
        rows_yaml = (
            "- id: C1\n"
            "  title: live\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "- id: C2\n"
            "  title: declined\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/bar\n"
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
        assert result is None, (
            "a governed, approved plan's closed row without pm_approved must not "
            f"warn at the schema layer: {result}"
        )

    # `_cf_plan_tasks_writes_declared`
    # was registered in `_PLAN_TASKS_CROSS_FIELD_RULES` but this guard never
    # forwarded `plan_created`, so it never fired here either -- mirrors the
    # deny sibling's identical fix (2026-08-19): `_plan_tasks_spine_errors`
    # now forwards `frontmatter.get('created')`.

    _POST_CUTOFF_FRONTMATTER = (
        "---\ntitle: Test plan\ncreated: 2026-08-19\nauthor: test\nstatus: draft\n---\n\n"
        "# Plan\n\n## Tasks\n"
    )

    def _write_and_check_with_frontmatter(self, tmp_path, frontmatter, tasks_block):
        fp = self._plan_path(tmp_path)
        fp.write_text(frontmatter, encoding="utf-8")
        new_content = frontmatter + tasks_block
        return guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=frontmatter, new_string=new_content)
        )

    def test_writes_declared_post_cutoff_open_row_missing_writes_warns(self, tmp_path):
        """The regression this fix closes: before it, this assertion read
        None regardless of whether `writes` enforcement actually worked --
        `_cf_plan_tasks_writes_declared` never fired on this guard at all."""
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(
            tmp_path, self._POST_CUTOFF_FRONTMATTER, tasks_block
        )
        assert result is not None
        text = _advisory_text(result)
        assert "tasks[C1].writes" in text
        assert "'writes' is required on a non-deferred open row" in text

    def test_writes_declared_post_cutoff_open_row_missing_writes_silent_under_strict(
        self, tmp_path, monkeypatch
    ):
        """This module stands down under strict -- the deny sibling renders
        the finding instead (mirrors `test_strict_mode_yields_none_not_mine`
        above)."""
        monkeypatch.setenv("COORDINATOR_SCHEMA_STRICT", "1")
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        result = self._write_and_check_with_frontmatter(
            tmp_path, self._POST_CUTOFF_FRONTMATTER, tasks_block
        )
        assert result is None

    def test_writes_declared_pre_cutoff_open_row_missing_writes_passes(self, tmp_path):
        """Retro-safety: a plan `created` before the 2026-08-19 cutoff is
        never enforced -- `self._FRONTMATTER` carries `created: 2026-07-29`."""
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C1\n"
            "  title: Do a thing\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "```\n"
        )
        assert self._write_and_check(tmp_path, tasks_block) is None

    def test_writes_declared_epistemic_premise_carveout_passes(self, tmp_path):
        """A row gated on a predecessor's epistemic-premise verdict has no
        interface to declare `writes` against yet -- the carve-out must
        survive the round trip through this guard, not just the rule in
        isolation."""
        tasks_block = (
            "```yaml plan-tasks\n"
            "- id: C0\n"
            "  title: Decide whether C1 is needed\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
            "- id: C1\n"
            "  title: Do a thing, if C0 says so\n"
            "  change_kind: script-edit\n"
            "  surface: coordinator/bin/foo\n"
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
        text = _advisory_text(result)
        assert "tasks[C0].writes" in text
        assert "tasks[C1]" not in text


class TestPlanStatusOffEnumIsDenySiblingTerritory:
    """C5 (2026-09-11-vendored-schemas-and-the-work-state-contract.md): a
    plan write that sets `status` off the vendored plan schema's enum, or
    drops it entirely, is the deny sibling's territory (it warns there, in
    both modes) — this module stands down unconditionally, mirroring the
    grouping-approval and handoff-kind stand-downs above.
    """

    def _plan_dir(self, tmp_path):
        d = tmp_path / "docs" / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_off_enum_write_to_new_plan_stands_down(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-09-11-test-plan.md"
        fp.write_text("", encoding="utf-8")
        content = (
            "---\ntitle: Test plan\ncreated: 2026-09-11\nauthor: test\n"
            "status: bogus\n---\n\n# Plan\n\n## Tasks\n"
        )
        payload = _payload("Write", str(fp), str(tmp_path), content=content)
        assert guard.check(payload) is None
        assert deny_guard.check(payload) is not None, "the deny sibling must still fire"

    def test_absent_status_on_new_plan_stands_down(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-09-11-test-plan.md"
        fp.write_text("", encoding="utf-8")
        content = "---\ntitle: Test plan\ncreated: 2026-09-11\nauthor: test\n---\n\n# Plan\n\n## Tasks\n"
        payload = _payload("Write", str(fp), str(tmp_path), content=content)
        assert guard.check(payload) is None

    def test_edit_that_changes_status_to_off_enum_stands_down(self, tmp_path):
        fp = self._plan_dir(tmp_path) / "2026-07-29-test-plan.md"
        old_content = (
            "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\n"
            "status: draft\n---\n\n# Plan\n\n## Tasks\n"
        )
        fp.write_text(old_content, encoding="utf-8")
        payload = _payload(
            "Edit", str(fp), str(tmp_path),
            old_string="status: draft", new_string="status: bogus",
        )
        assert guard.check(payload) is None

    def test_edit_of_unrelated_line_in_legacy_off_enum_plan_does_not_stand_down_for_this(
        self, tmp_path
    ):
        """Legacy off-enum status untouched by the edit is not THIS finding
        on either side — this module may still warn (e.g. the always-on
        schema-shape advisory) but never because of the plan-status branch,
        so it must not be forced silent by the stand-down predicate here."""
        fp = self._plan_dir(tmp_path) / "2026-07-29-test-plan.md"
        old_content = (
            "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\n"
            "status: bogus-legacy\n---\n\n# Plan\n\nbody\n"
        )
        fp.write_text(old_content, encoding="utf-8")
        payload = _payload(
            "Edit", str(fp), str(tmp_path), old_string="body", new_string="body edited"
        )
        result = guard.check(payload)
        if result is not None:
            text = _advisory_text(result)
            assert "is not a plan status" not in text
            assert "has no `status:`" not in text


class TestReviewedRangeOffer:
    """docs/plans/2026-08-14-the-write-time-offer-for-reviewed-range.md — the
    write-time offer for `reviewed_range` on the two schemas that carry it
    (`run-report`, `review-findings`). Covers AC1-AC7.
    """

    def _sidecar_path(self, tmp_path):
        d = tmp_path / ".coordinator-local" / "subagent-share" / "sess1"
        d.mkdir(parents=True, exist_ok=True)
        return d / "report.md"

    def _content(self, reviewed_range_value):
        return (
            "---\nstatus: complete\nreviewed_range:\n"
            f"  - {reviewed_range_value}\n---\n\n## Observations\nnotes\n"
        )

    def _write_and_check(self, tmp_path, reviewed_range_value):
        fp = self._sidecar_path(tmp_path)
        old = "---\nstatus: complete\n---\n\n## Observations\nold\n"
        fp.write_text(old, encoding="utf-8")
        new = self._content(reviewed_range_value)
        return guard.check(
            _payload("Edit", str(fp), str(tmp_path), old_string=old, new_string=new)
        )

    def test_ac1_symbolic_endpoint_offers_resolved_40_hex_range(self, tmp_path, monkeypatch):
        # `left_token` is deliberately NOT a hex-looking string (unlike an
        # abbreviated SHA) — `_hex_fast_path` intercepts any hex-prefixed
        # token, real or short, before `_resolve_refs_to_sha_batch` is ever
        # called (see that function's own contract), so a hex-shaped
        # fixture here would never reach the mock below at all.
        left_sha = "a" * 40
        right_sha = "b" * 40

        def fake_resolve_batch(tokens, cwd):
            out = {}
            for token in tokens:
                if token == "some-branch^":
                    out[token] = left_sha
                elif token == "HEAD":
                    out[token] = right_sha
                else:
                    raise ValueError(f"unexpected token {token!r}")
            return out

        monkeypatch.setattr(guard, "_resolve_refs_to_sha_batch", fake_resolve_batch)

        result = self._write_and_check(tmp_path, "some-branch^..HEAD")
        assert result is not None
        text = _advisory_text(result)
        assert f"{left_sha}..{right_sha}" in text

    def test_ac2_bare_sha_is_valid_and_offers_nothing(self, tmp_path):
        """A bare fully-resolved hex SHA is VALID and draws no advisory --
        the same class as `test_ac5` below, not an offer case.

        This used to assert the branch-(b) offer `<sha>~1..<sha>`, and that
        premise was retired deliberately: run-report.schema.json 2.2.0 ->
        2.3.0 (DR-190 § 21, 2026-09-02) widened `reviewed_range.items`'s
        pattern to admit a bare SHA, on the reasoning that it "is the same
        inert class as the already-admitted `~N`-suffixed left endpoint (one
        immutable commit, not a re-resolving ref)". A value that validates
        produces no error, and `_reviewed_range_offer` rewrites errors IN
        PLACE -- it can only speak where validation already spoke. So the
        offer did not regress; the case it answered stopped existing.

        Branch (b) of `_reviewed_range_offer`'s own docstring table is
        therefore unreachable for a bare SHA on this schema version. Left in
        place rather than deleted here: this test is a write-guard test and
        the branch belongs to the guard's author to retire, with the vendored
        schema version in hand.
        """
        sha = "c" * 40
        assert self._write_and_check(tmp_path, sha) is None

    def test_ac3_unresolvable_value_states_plainly_and_offers_no_substitute(self, tmp_path):
        # Genuinely no `reviewed_targets` destination derivable (C3):
        # no ratified prefix, not a bare .diff/.patch path.
        value = "notes.txt"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" not in text
        assert "~1.." not in text

    def test_ac4_every_branch_is_an_advisory_never_a_deny_or_mutation(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            guard,
            "_resolve_refs_to_sha_batch",
            lambda tokens, cwd: {t: "d" * 40 for t in tokens},
        )
        # A bare 40-hex SHA ("e" * 40) was the second member here and is
        # removed, not fixed: it VALIDATES since run-report.schema.json 2.3.0
        # (DR-190 § 21), so it draws no advisory at all and cannot demonstrate
        # "this branch is an advisory, never a deny" -- see
        # `test_ac2_bare_sha_is_valid_and_offers_nothing`. The two survivors
        # are the branches that still produce one: a resolvable separator
        # range (a) and an unresolvable value (c).
        for value in ("a65e39850^..HEAD", "working-tree:some/path"):
            fp = self._sidecar_path(tmp_path)
            old = "---\nstatus: complete\n---\n\n## Observations\nold\n"
            fp.write_text(old, encoding="utf-8")
            new = self._content(value)
            payload = _payload(
                "Edit", str(fp), str(tmp_path), old_string=old, new_string=new
            )
            tool_input_before = dict(payload["tool_input"])
            result = guard.check(payload)
            assert result is not None
            assert "permissionDecision" not in result["hookSpecificOutput"]
            assert payload["tool_input"] == tool_input_before

    def test_ac5_already_valid_reviewed_range_produces_no_advisory(self, tmp_path):
        result = self._write_and_check(tmp_path, ("f" * 40) + "^.." + ("1" * 40))
        assert result is None

    def test_ac6_resolver_failure_degrades_to_pre_existing_advisory_text(
        self, tmp_path, monkeypatch
    ):
        def broken_resolve_batch(tokens, cwd):
            raise RuntimeError("git binary not found")

        monkeypatch.setattr(guard, "_resolve_refs_to_sha_batch", broken_resolve_batch)

        result = self._write_and_check(tmp_path, "a65e39850^..HEAD")
        assert result is not None
        text = _advisory_text(result)
        assert "[frontmatter-schema warning]" in text
        assert "required shape: Value must match pattern:" in text
        assert "This check will not block the write." in text

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_reviewed_range_offer_process_count_does_not_grow_with_the_set(
        self, tmp_path, monkeypatch
    ):
        """PROCESS COUNT DOES NOT GROW WITH N (amplification hitlist,
        2026-08-19): `_reviewed_range_offer` must issue ONE `git cat-file
        --batch-check` spawn for the whole `reviewed_range` list's
        separator-form endpoints, not one `git rev-parse --verify` spawn per
        endpoint — regardless of how many separator-form entries the list
        carries."""
        import subprocess as _sp

        from coordinator_core.win_portability import no_console_creationflags

        _no_console = no_console_creationflags()

        def _git(*args):
            git_setup.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, **_no_console)

        _git("init", "-q")
        _git("config", "user.email", "t@example.com")
        _git("config", "user.name", "tester")
        (tmp_path / "f.txt").write_text("x\n", encoding="utf-8")
        _git("add", "f.txt")
        _git("commit", "-q", "-m", "seed")

        import coordinator_core.git.run as _git_run_mod

        real_run_git = _git_run_mod.run_git
        cat_file_calls: list[list[str]] = []

        def _counting_run_git(args, **kwargs):
            if args and args[0] == "cat-file":
                cat_file_calls.append(list(args))
            return real_run_git(args, **kwargs)

        monkeypatch.setattr(_git_run_mod, "run_git", _counting_run_git)

        errors_one = [{"field": "reviewed_range[0]", "error": "bad", "hint": "x"}]
        fm_one = {"reviewed_range": ["main^..main"]}
        guard._reviewed_range_offer(errors_one, fm_one, str(tmp_path))
        calls_for_one = len(cat_file_calls)
        assert calls_for_one == 1

        cat_file_calls.clear()
        errors_three = [
            {"field": "reviewed_range[0]", "error": "bad", "hint": "x"},
            {"field": "reviewed_range[1]", "error": "bad", "hint": "x"},
            {"field": "reviewed_range[2]", "error": "bad", "hint": "x"},
        ]
        fm_three = {
            "reviewed_range": ["main^..main", "main~1..HEAD", "some-branch..main"]
        }
        guard._reviewed_range_offer(errors_three, fm_three, str(tmp_path))
        assert len(cat_file_calls) == calls_for_one, (
            f"3 separator-form entries cost {len(cat_file_calls)} `git "
            f"cat-file` spawns against {calls_for_one} for 1: {cat_file_calls}"
        )

    def test_ac7_review_trail_write_not_imported_at_module_scope(self):
        # Parses the module with `ast` rather than matching text prefixes —
        # the invariant under test is "no module-scope import of
        # review_trail_write by any spelling" (e.g. also catching an
        # unindented `import coordinator_core.ops.review_trail_write as
        # rtw`, which a literal-prefix check would miss).
        source = Path(guard.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=guard.__file__)
        for node in tree.body:  # module-level statements only
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "review_trail_write" in alias.name:
                        raise AssertionError(
                            f"review_trail_write imported at module scope: {ast.dump(node)}"
                        )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if "review_trail_write" in module or any(
                    "review_trail_write" in alias.name for alias in node.names
                ):
                    raise AssertionError(
                        f"review_trail_write imported at module scope: {ast.dump(node)}"
                    )

    def test_double_separator_splits_on_first_and_malformed_right_falls_to_no_range(
        self, tmp_path
    ):
        # Pins by hand-tracing (no bug found): `_RANGE_SEPARATOR_RE` is
        # non-greedy on the left, so `a..b..c` splits `left="a"`,
        # `right="b..c"`; `right` is not a real ref, so `_resolve_ref_to_sha`
        # rejects it and the value falls to the "names no commit range"
        # branch rather than silently accepting a truncated range.
        result = self._write_and_check(tmp_path, "a..b..c")
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" not in text

    # -- C3: branch (c) names reviewed_targets instead of naming nothing --
    # docs/plans/2026-08-14-the-write-time-offer-for-reviewed-range.md § C3.

    def test_c3_already_valid_reviewed_targets_form_offered_unchanged(self, tmp_path):
        value = "uncommitted:coordinator_core/archive_stamp.py"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" in text
        assert f'"{value}"' in text
        assert "reviewed_targets" in text

    def test_c3_bare_diff_path_offers_diff_artifact_prefix(self, tmp_path):
        value = "state/review-trail/diffs/wsc-E.diff"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" in text
        assert f'"diff-artifact:{value}"' in text
        assert "reviewed_targets" in text

    def test_c3_bare_patch_path_offers_diff_artifact_prefix(self, tmp_path):
        value = "state/review-trail/diffs/wsc-E.patch"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert f'"diff-artifact:{value}"' in text

    def test_c3_packed_comma_separated_prefix_offers_one_target_per_path(self, tmp_path):
        value = (
            "working-tree: coordinator_core/archive_stamp.py, "
            "coordinator_core/pickup_assemble/apply.py"
        )
        # YAML-quoted in the fixture only — `value: ...` unquoted parses as a
        # mapping key inside the list item, not the string this test targets.
        result = self._write_and_check(tmp_path, f'"{value}"')
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" in text
        assert '"working-tree:coordinator_core/archive_stamp.py"' in text
        assert '"working-tree:coordinator_core/pickup_assemble/apply.py"' in text
        assert "reviewed_targets" in text

    def test_c3_hybrid_range_endpoint_unresolvable_still_offers_nothing(self, tmp_path):
        # Negative case (mandatory per C3 body): a hybrid `<40hex>..working-tree`
        # value re-resolves on every read via its right endpoint — the same
        # `..HEAD` hazard in other clothes — and must NOT be split across
        # reviewed_range/reviewed_targets even though `working-tree:` alone
        # would otherwise be offerable.
        value = ("a" * 40) + "..working-tree"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" not in text
        assert "reviewed_targets" not in text

    def test_c3_uncorrelated_value_still_offers_nothing(self, tmp_path):
        value = "design.py"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" not in text
        assert "reviewed_targets" not in text

    def test_c3_ratified_prefix_single_path_with_incidental_whitespace_recovers(
        self, tmp_path
    ):
        # A space after the colon, no comma -- should still strip/recover to
        # a pattern-satisfying offer, unlike the whitespace-inside-path case
        # below.
        value = "working-tree: single/path.py"
        result = self._write_and_check(tmp_path, f'"{value}"')
        assert result is not None
        text = _advisory_text(result)
        assert "required shape:" in text
        assert '"working-tree:single/path.py"' in text

    def test_c3_ratified_prefix_single_path_with_internal_whitespace_offers_nothing(
        self, tmp_path
    ):
        # Whitespace INSIDE the path (not around it) must keep offering
        # nothing -- offering it would itself fail the vendored item
        # pattern.
        value = "working-tree:a b.py"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" not in text
        assert "reviewed_targets" not in text

    def test_c3_working_tree_prefixed_already_valid_form_offered_unchanged(
        self, tmp_path
    ):
        # The commit's own claim: a `working-tree:`-prefixed value against
        # the already-valid item-regex branch, using the original AC3
        # fixture value.
        value = "working-tree:state/review-trail/diffs/wsc-E.diff"
        result = self._write_and_check(tmp_path, value)
        assert result is not None
        text = _advisory_text(result)
        assert "names no commit range" in text
        assert "required shape:" in text
        assert f'"{value}"' in text
        assert "reviewed_targets" in text


class TestMemoContract:
    def _memo_check(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "read_content_root", lambda: None)
        d = tmp_path / "cross-repo" / "inbox"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "2026-10-20-x.md"
        content = (
            "---\ntitle: t\nfrom: a-em\nto: b-em\ncreated: 2026-10-20\nkind: reply\n---\nbody"
        )
        return guard.check(_payload("Write", str(fp), str(tmp_path), content=content))

    def test_memo_contract_appended_once_to_memo_warning(self, tmp_path, monkeypatch):
        import time

        t0 = time.process_time()
        result = self._memo_check(tmp_path, monkeypatch)
        elapsed_ms = (time.process_time() - t0) * 1000
        assert result is not None
        text = _advisory_text(result)
        assert text.count("Contract: coordinator_core/contract/cross-repo-memo.schema.json") == 1
        assert len(text.encode("utf-8")) <= 300
        print(f"memo_contract check() process time: {elapsed_ms:.1f}ms")
        assert elapsed_ms < 200

    def test_memo_contract_absent_from_non_memo_warning(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "read_content_root", lambda: None)
        d = tmp_path / "state" / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        result = guard.check(
            _payload("Write", str(d / "x.md"), str(tmp_path), content="---\ntitle: t\n---\nbody")
        )
        assert result is not None
        assert "Contract:" not in _advisory_text(result)
