"""test_coordinator_doc_new_plan_template_disposition.py -- pins the plan
scaffold's task-spine sample rows to the LIVE `disposition`/`case_against`
vocabulary, not the legacy `deferred`/`pm_approved` shape.

Purpose: `coordinator-doc-new --type plan`'s sample `## Tasks` rows are the
first thing every plan author sees. Before this change they emitted
`deferred: true` / `pm_approved: false` -- the shape coordinator-content-repo coordinator/docs/wiki/planning/writing-plans.md
§ 378 marks LEGACY, read-tolerance only, no live authoring path -- so the
scaffold taught authors the retired vocabulary before they could read the
doctrine that would tell them otherwise. This suite asserts the scaffold now
emits `disposition` rows, mentions `case_against` (the strongest-honest-case
field required on `backlogged`/`wont_do`), and that the emitted sample rows
still validate against the vendored plan-tasks schema (2.1.0).

Spec backlink: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-deferral-both-sides-adopted-three-legs-for-you.md
Spec backlink: coordinator_core/frontmatter/schemas/plan-tasks.schema.json (x-schema-version 2.1.0)

Loaded by file path (`importlib.machinery.SourceFileLoader`) since
`coordinator-doc-new` is an extensionless polyglot entrypoint, not a `.py`
module -- same load idiom as test_coordinator_doc_new_predecessor.py.

Negative-spec: does NOT assert an interactive-prompt flow exists -- the
scaffolder is non-interactive/template-emitting (verified by reading main()),
so "prompt for case_against" is satisfied by a commented-in field at the point
of authoring, not a stdin prompt.

Run:
    pytest coordinator/bin/tests/test_coordinator_doc_new_plan_template_disposition.py -v

Note: `test_sample_rows_validate_against_vendored_schema` pins the vendored
schema's `x-schema-version` by equality, not `>=`. That pin is a deliberate
tripwire, not a stray constant -- when the schema is re-vendored, the pin
mismatch forces a re-look at this scaffold's sample rows against the new
schema shape before the pin is bumped. Bump the pin when re-vendoring is
verified additive to these rows; never relax it to a range or delete the
assertion.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
import unittest
from pathlib import Path

import jsonschema
import yaml

_BIN_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _BIN_DIR.parent.parent
_SCHEMA_PATH = (
    _REPO_ROOT
    / "coordinator_core"
    / "frontmatter"
    / "schemas"
    / "plan-tasks.schema.json"
)


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "coordinator_doc_new_plan_disposition_test", str(_BIN_DIR / "coordinator-doc-new.py")
    )
    spec = importlib.util.spec_from_loader(
        "coordinator_doc_new_plan_disposition_test", loader
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


_MOD = _load_cli_module()


def _scaffolded_plan_text() -> str:
    return _MOD._scaffold_plan(
        title="Sample plan for disposition template test",
        branch="main",
        author="test-author",
    )


def _extract_task_spine_rows(plan_text: str) -> list[dict]:
    match = re.search(r"```yaml plan-tasks\n(.*?)```", plan_text, re.DOTALL)
    assert match is not None, "expected exactly one `yaml plan-tasks` fenced block"
    return yaml.safe_load(match.group(1))


class TestPlanTemplateEmitsLiveDispositionVocabulary(unittest.TestCase):
    def test_no_legacy_deferred_row_shape(self):
        text = _scaffolded_plan_text()
        self.assertNotIn("deferred:", text)
        self.assertNotIn("pm_approved:", text)

    def test_emits_disposition(self):
        text = _scaffolded_plan_text()
        self.assertIn("disposition:", text)

    def test_mentions_case_against(self):
        text = _scaffolded_plan_text()
        self.assertIn("case_against", text)

    def test_case_against_is_commented_not_live_on_sample_row(self):
        rows = _extract_task_spine_rows(_scaffolded_plan_text())
        for row in rows:
            self.assertNotIn(
                "case_against",
                row,
                "sample row should not carry a live case_against -- "
                "expected an open/coded disposition needing none",
            )

    def test_sample_rows_validate_against_vendored_schema(self):
        rows = _extract_task_spine_rows(_scaffolded_plan_text())
        schema = json.loads(_SCHEMA_PATH.read_text())
        # Pin bumped 1.13.1 -> 2.0.0 (DoE 1f0001b0c, class major). The re-look
        # the module docstring's tripwire demands was performed across the
        # whole span, 7bd0e6c267 (1.13.1) -> d086e4e003 (1.14.0) -> 2.0.0: NO
        # required set changed in either direction, one optional property was
        # added (`writes_under`), and `writes` items now refuse a trailing
        # `/` or `\`. That narrowing is the only way these sample rows could
        # have become invalid; the validate() below re-proves they did not.
        # (The 1.14.0 hop had left this pin unmoved and red.) 2.0.0 -> 2.1.0
        # (a5ed12bdf7) re-looked: one optional property added
        # (`external_reads_ungated`), no `required` delta, no existing property
        # changed. 2.1.0 -> 3.5.0 (4650d6c273) re-looked: no row-level `required`
        # delta; the new required sets are conditional (`reads` /
        # `reads_at_head` / `consumes` in an allOf if/then) and the new
        # `depends_on_plan` item shape, none of which a sample row carries.
        # 3.5.0 -> 3.6.0 (208c9d61e6) re-looked: `depends_on_plan` items may
        # take `status` instead of `chunk`; no row-level `required` delta.
        # 3.6.0 -> 3.7.0 (708e50df4b) re-looked: optional `deferred_until`
        # only, valid on an open row; no `required` delta.
        # 3.7.0 -> 3.10.0 (cc3ebdf1ed) re-looked: `voided` disposition, the
        # `memo-send` row kind and an optional `receipt` object (its own
        # `required` applies only when present); no row-level `required` delta.
        # 3.10.0 -> 3.11.0 (20413076fd) re-looked: optional `appends` only; no
        # `required` delta.
        # 3.11.0 -> 3.12.0 (54b741624f) re-looked: optional `signoff` (under defs, its
        # own `required` applies only when present); no row-level `required` delta.
        # 3.12.0 -> 3.13.0 (755313987b) re-looked: `signoff.source` widened to
        # g-em|uhura; no row-level `required` delta.
        # 3.13.0 -> 3.14.0 (f7ace43dfb) re-looked: `signoff.history` item shape
        # only; no row-level `required` delta.
        # 3.14.0 -> 3.15.0 (d971f6537a) re-looked: optional `register_rows`; no
        # `required` delta.
        # 3.15.0 -> 3.16.0 (534d3e47e1) re-looked: optional `authorization`; no
        # `required` delta.
        # 3.16.0 -> 3.17.0 (9c96a747e6) re-looked: `delivered_elsewhere`
        # disposition and optional `delivered_via`; the new conditional
        # `required` fires only on that disposition, never on an open row.
        # 3.17.0 -> 3.18.0 (356a632daa) re-looked: version and bump-note only
        # (re-vendor of the 3.17.0 shape); no property or `required` delta.
        # 3.18.0 -> 3.19.0 (6688a29e07) re-looked: no row-level `required` delta.
        # 3.19.0 -> 3.20.0 (c7faca5846) re-looked: `closed` added to
        # depends_on_plan[].status, signoff arms loosened; no row-level
        # `required` delta.
        # 3.20.0 -> 3.21.0 (4b95982bf6) re-looked: optional `acceptance`; no
        # row-level `required` delta.
        # 3.21.0 -> 3.22.0 (2d7c60d082) re-looked: optional `effort`; no
        # row-level `required` delta.
        # 3.22.0 -> 3.23.0 (900eac166a) re-looked: optional `premise_close`; a
        # wont_do row carrying it is exempt from the legacy pm_approved rule;
        # no row-level `required` delta.
        # 3.23.0 -> 3.24.0 (086111d644) re-looked: optional boolean
        # `expect_partial`, and `register_rows` loses `minItems: 1` (a pure
        # loosening); no row-level `required` delta.
        # 3.24.0 -> 3.28.0 re-looked: optional `test_criterion`, `box_requires`,
        # `scratch_outputs` and `runtime_writes`; no row-level `required` delta.
        # Two optional properties landed with no version bump: `disjoint_parallel`
        # (aa613642fd) and `em_run` (29de62970c); no row-level `required` delta.
        # 3.24.0 -> 3.27.0 re-looked: optional `artifact_outputs`, `box_requires`,
        # `runtime_writes`, `scratch_outputs`, `test_criterion`; no row-level
        # `required` delta.
        # Equality, never a range -- see the docstring note.
        self.assertEqual(schema.get("x-schema-version"), "3.28.0")
        for row in rows:
            jsonschema.validate(instance=row, schema=schema)

    def test_sample_rows_use_open_disposition_needing_no_case_against(self):
        rows = _extract_task_spine_rows(_scaffolded_plan_text())
        for row in rows:
            self.assertEqual(row.get("disposition"), "open")


def test_plan_out_naming_a_month_dir_is_written_verbatim(tmp_path, monkeypatch):
    import sys

    flat = tmp_path / "docs" / "plans" / "2026-11-12-x.md"
    flat.parent.mkdir(parents=True)
    flat.write_text("twin\n", encoding="utf-8")
    shard = flat.parent / "2026-11" / flat.name
    monkeypatch.setattr(
        sys, "argv", ["coordinator-doc-new", "--type", "plan", "--title", "X", "--no-sizing-object", "--out", str(shard)]
    )
    monkeypatch.chdir(tmp_path)
    # Containment is not under test: the run's temp layout decides whether pytest's tmp_path is an allowed root.
    monkeypatch.setattr(_MOD, "_safe_output_roots", lambda: [str(tmp_path)])
    try:
        code = int(_MOD.main() or 0)
    except SystemExit as exc:
        code = int(exc.code or 0)
    assert code == 0
    assert shard.is_file()
    assert flat.read_text(encoding="utf-8") == "twin\n"


def test_plan_default_path_still_shards_into_a_month_dir(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["coordinator-doc-new", "--type", "plan", "--title", "Y", "--no-sizing-object"])
    monkeypatch.chdir(tmp_path)
    # Containment is not under test: the run's temp layout decides whether pytest's tmp_path is an allowed root.
    monkeypatch.setattr(_MOD, "_safe_output_roots", lambda: [str(tmp_path)])
    try:
        code = int(_MOD.main() or 0)
    except SystemExit as exc:
        code = int(exc.code or 0)
    assert code == 0
    written = [p for p in (tmp_path / "docs" / "plans").rglob("*.md")]
    assert written and all(re.fullmatch(r"\d{4}-\d{2}", p.parent.name) for p in written)


if __name__ == "__main__":
    unittest.main()
