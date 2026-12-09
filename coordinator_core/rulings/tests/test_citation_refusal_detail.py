"""Citation-defect refusals name span, path:line, record, mismatch and the question or remedy."""

from __future__ import annotations

import hashlib

from coordinator_core.rulings.contract import Ruling
from coordinator_core.rulings.detect import detect

BUILD_GATE = Ruling(
    id="2026-12-01-build-gate",
    pm_turn="state/sizings/s.yaml R1",
    scope=("build", "gate"),
    text="The build gate must run before every merge; never skip the build gate.",
    recorded="2026-12-01",
)
PLAN = "docs/plans/2026-12/2026-12-09-hnd-datatable-and-cleanup-nits-ddde03.md"

# N1 L154 shape: an EM-drafted K item that re-asks a standing ruling.
PARAPHRASE = (
    "## Questions\n"
    "\n"
    "K1 build gate before merge: confirm with the PM that the build gate must run before every merge?\n"
)
# N1 L203 shape: a claim citing a record that does not exist (no record to quote).
UNCITED = "lesson_id: 2026-12-01-no-such-lesson\n"


def test_k_decision_rewrite_names_span_path_line_record_mismatch_and_question(tmp_path):
    out = detect(PARAPHRASE, [BUILD_GATE], tmp_path, path=PLAN)
    assert out["verdict"] == "refuse"
    d = out["citation_defects"][0]
    assert d["kind"] == "k_decision_rewrite"
    assert d["line"] == 3
    assert d["path"] == PLAN
    assert d["record"] == "2026-12-01-build-gate"
    assert d["span"].startswith("K1 build gate before merge")
    assert d["mismatch"].startswith(f'"{d["span"]}" vs 2026-12-01-build-gate: "The build gate must run')
    assert d["question"] and PLAN + ":3" in d["question"] and "2026-12-01-build-gate" in d["question"]
    assert "remedy" not in d
    assert f"{PLAN}:3 k_decision_rewrite [2026-12-01-build-gate]" in out["message"]
    assert "the named question" not in out["message"]


def test_uncited_claim_has_no_record_and_a_remedy_with_path_line(tmp_path):
    out = detect(UNCITED, [BUILD_GATE], tmp_path, path=PLAN)
    assert out["verdict"] == "refuse"
    d = out["citation_defects"][0]
    assert d["kind"] == "missing_lesson"
    assert d["record"] is None
    assert d["line"] == 1 and d["path"] == PLAN
    assert d["remedy"] and f"{PLAN}:1" in d["remedy"]
    assert "question" not in d
    assert f"{PLAN}:1 missing_lesson [no record]" in out["message"]
    assert "fix: " in out["message"]
    assert "the named question" not in out["message"]


def test_missing_pm_turn_records_the_cited_ref_and_a_remedy(tmp_path):
    text = "pm_turn: state/nope.md 2026-12-03 2026-12-01-build-gate\n"
    d = detect(text, [BUILD_GATE], tmp_path, path=PLAN)["citation_defects"][0]
    assert d["kind"] == "missing_pm_turn"
    assert d["record"] == "state/nope.md"
    assert d["line"] == 1
    assert "pm_turn:" in d["remedy"]


def test_pathless_call_renders_the_bare_line_and_every_reply_carries_the_text_hash(tmp_path):
    out = detect(PARAPHRASE, [BUILD_GATE], tmp_path)
    assert out["citation_defects"][0]["path"] == ""
    assert " L3 k_decision_rewrite" in out["message"]
    assert out["text_sha256"] == hashlib.sha256(PARAPHRASE.encode("utf-8")).hexdigest()
    clean = detect("Nothing to see.\n", [BUILD_GATE], tmp_path)
    assert clean["verdict"] == "pass"
    assert clean["text_sha256"] == hashlib.sha256(b"Nothing to see.\n").hexdigest()


def test_a_refusal_without_defects_keeps_its_wording(tmp_path):
    out = detect("The 2026-12-01-build-gate threshold is pending a PM ruling on what to block?\n", [BUILD_GATE], tmp_path)
    assert out["verdict"] == "refuse"
    assert "citation_defects" not in out
    assert "Ask coordinator:apm the named question" in out["message"]


# a64b4f witness, plan ddde03 row C1 (L202): a worker's own re-measurement, not a decision re-ask.
WITNESS_C1_LINE = (
    "    Pre-measured at review (read-only sqlite3, 2026-12-09): `select count(*) from data_table_rows` "
    "returns 0 in both `data/engine-structural/5.8/structural_index_ue5.8.sqlite3` and the served "
    "`project_rag_ue_addon/data/corpus-v0.6.0-ue5.8-engine-structural/engine-structural/structural_index_ue5.8.sqlite3`. "
    "No authority is populated. C1 re-confirms this and records it; run it before C3 touches the legacy sqlite.\n"
)
HOST_GONE = Ruling(
    id="2026-12-02-a-positive-host-gone-witness-is-a-death-verdict",
    pm_turn="docs/decisions/x.md",
    scope=("claim", "liveness"),
    text=(
        "deciding a claim holder's liveness from a recency window isn't good enough. Liveness has to be based "
        "on whether the session is actually alive, not on time. recorded 2026-12-02 authority populated sqlite"
    ),
    recorded="2026-12-02",
)


def test_a_worker_re_confirming_its_own_measurement_is_no_defect(tmp_path):
    out = detect(WITNESS_C1_LINE, [HOST_GONE, BUILD_GATE], tmp_path, path=PLAN)
    assert "citation_defects" not in out, out.get("message")


def test_a_request_to_the_pm_to_re_confirm_a_ruling_still_refuses(tmp_path):
    text = "K1 claim liveness window: re-confirm that liveness must be based on whether the session is actually alive?\n"
    out = detect(text, [HOST_GONE], tmp_path, path=PLAN)
    assert out["citation_defects"][0]["kind"] == "k_decision_rewrite"
