from __future__ import annotations

import json
import random
from pathlib import Path

import coordinator_core.learn_lessons_assemble as lla
import coordinator_core.learn_lessons_assemble.batch as batch
import pytest


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestEnvelopeShape:
    def test_brief_returns_exactly_the_8_canonical_keys(self, tmp_path: Path) -> None:
        target = _write(tmp_path / "wiki.md", "# Heading\n\nSome unrelated body text.\n")
        result = lla.brief(str(target), "totally unrelated incoming text")
        assert set(result.decision_object.keys()) == {
            "artifact",
            "preflight",
            "gates",
            "directives",
            "judgment_points",
            "decisions",
            "narration",
            "next_move",
        }
        assert result.exit_code == lla.EXIT_OK


class TestPhraseOverlapSignal:
    def test_fires_on_a_shared_phrase(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Some Doctrine\n\n"
                "Every session must scope its commits to the paths it touched.\n\n"
                "Unrelated trailer line.\n"
            ),
        )
        incoming = "New rule: every session must scope its commits to the paths it touched, always."
        candidates, meta = lla.generate_candidates(str(target), incoming)
        signals = {c["signal"] for c in candidates}
        assert "phrase-overlap" in signals
        hit = next(c for c in candidates if c["signal"] == "phrase-overlap")
        assert hit["line"] >= 1
        assert "scope its commits" in hit["excerpt"]
        assert meta["phrase_overlap_count"] >= 1

    def test_does_not_fire_below_the_ngram_size(self, tmp_path: Path) -> None:
        target = _write(tmp_path / "wiki.md", "# Heading\n\nShort match: the paths it.\n")
        # Shares only a 3-token run ("the paths it"), below _PHRASE_NGRAM_SIZE=5.
        candidates, _ = lla.generate_candidates(str(target), "somewhere the paths it elsewhere")
        assert not any(c["signal"] == "phrase-overlap" for c in candidates)


class TestPhraseOverlapPrecisionRegression:
    def test_does_not_fire_on_a_generic_recurring_phrase_alone(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Memo Hygiene\n\nA cross-repo memo must name its receiver explicitly.\n\n"
                "## Receiver Verification\n\nA cross-repo memo should be verified before acting.\n\n"
                "## Outbox Discipline\n\nA cross-repo memo sits in the outbox until sent.\n\n"
                "## Inbound Handling\n\nA cross-repo memo lands in the inbox for triage.\n\n"
                "## Unrelated Topic\n\nBody text about something else entirely.\n"
            ),
        )
        incoming = (
            "When accepting a cross-repo memo whose ask includes inheritance or "
            "propagation semantics, require a worked N-node example before signing "
            "off on the commitment."
        )
        candidates, meta = lla.generate_candidates(str(target), incoming)
        assert not any(c["signal"] == "phrase-overlap" for c in candidates)
        assert meta["phrase_overlap_count"] == 0

    def test_still_fires_when_a_genuinely_long_run_is_shared(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Memo Hygiene\n\nA cross-repo memo must name its receiver explicitly.\n\n"
                "## Propagation Rule\n\nEvery inheritance or propagation ask needs a worked "
                "N-node example before it is accepted.\n\n"
                "## Outbox Discipline\n\nA cross-repo memo sits in the outbox until sent.\n"
            ),
        )
        incoming = (
            "New finding: every inheritance or propagation ask needs a worked N-node "
            "example before it is accepted, no exceptions."
        )
        candidates, meta = lla.generate_candidates(str(target), incoming)
        assert meta["phrase_overlap_count"] >= 1
        hit = next(c for c in candidates if c["signal"] == "phrase-overlap")
        assert "propagation ask needs a worked" in hit["excerpt"]

    # The two tests above pin the exact anecdote
    # ("a cross-repo memo") that motivated the 4->5 n-gram size change. This pair
    # generalizes the assertion to the PROPERTY the fix is meant to hold, using a
    # different recurring generic phrase built from actual coordinator jargon (not
    # the anecdote's vocabulary), and a distinct rare long shared run -- so passing
    # both is evidence the fix generalizes rather than evidence it fits one file.

    def test_does_not_fire_on_generic_coordinator_jargon_alone(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Dispatch Hygiene\n\nThe acting agent should verify the target wiki "
                "file before writing.\n\n"
                "## Sequencing\n\nThe acting agent should verify the target wiki file "
                "against the dispatch brief.\n\n"
                "## Overlap\n\nThe acting agent should verify the target wiki file for "
                "prior claims by another chunk.\n\n"
                "## Rollback\n\nThe acting agent should verify the target wiki file was "
                "not already reverted.\n\n"
                "## Unrelated Topic\n\nBody text about something else entirely.\n"
            ),
        )
        incoming = (
            "When a chunk's dispatch brief names a shared-memory eviction policy, the "
            "executor must confirm the eviction watermark before touching cache state."
        )
        candidates, meta = lla.generate_candidates(str(target), incoming)
        assert not any(c["signal"] == "phrase-overlap" for c in candidates)
        assert meta["phrase_overlap_count"] == 0

    def test_still_fires_on_a_rare_shared_long_run_amid_generic_jargon(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Dispatch Hygiene\n\nThe acting agent should verify the target wiki "
                "file before writing.\n\n"
                "## Eviction Policy\n\nA shared-memory eviction watermark must be "
                "confirmed before touching cache state.\n\n"
                "## Sequencing\n\nThe acting agent should verify the target wiki file "
                "against the dispatch brief.\n"
            ),
        )
        incoming = (
            "New rule: a shared-memory eviction watermark must be confirmed before "
            "touching cache state, no exceptions."
        )
        candidates, meta = lla.generate_candidates(str(target), incoming)
        assert meta["phrase_overlap_count"] >= 1
        hit = next(c for c in candidates if c["signal"] == "phrase-overlap")
        assert "eviction watermark must be confirmed" in hit["excerpt"]


class TestHeadingDuplicateSignal:
    def test_fires_on_near_duplicate_headings(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Scoped Safety Commits\n\nBody one.\n\n"
                "## Doing Scoped Safety Commits\n\nBody two.\n\n"
                "## Totally Different Topic\n\nBody three.\n"
            ),
        )
        candidates, meta = lla.generate_candidates(str(target), "irrelevant incoming text with no overlap")
        heading_hits = [c for c in candidates if c["signal"] == "heading-duplicate"]
        assert len(heading_hits) == 2
        assert meta["heading_duplicate_count"] == 2
        lines = {c["line"] for c in heading_hits}
        assert lines == {1, 5}

    def test_does_not_fire_on_dissimilar_headings(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            "# Alpha Topic\n\nBody.\n\n## Something Entirely Else\n\nBody.\n",
        )
        candidates, meta = lla.generate_candidates(str(target), "")
        assert not any(c["signal"] == "heading-duplicate" for c in candidates)
        assert meta["heading_duplicate_count"] == 0

    def test_does_not_fire_on_generic_repeated_headings(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Topic One\n\n## Overview\n\nBody about topic one.\n\n"
                "# Topic Two\n\n## Overview\n\nCompletely different body about topic two.\n"
            ),
        )
        candidates, meta = lla.generate_candidates(str(target), "")
        assert not any(c["signal"] == "heading-duplicate" for c in candidates)
        assert meta["heading_duplicate_count"] == 0

    def test_still_fires_when_one_heading_has_topical_content(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Scoped Safety Commits\n\nBody one.\n\n"
                "## Scoped Safety Commits Overview\n\nBody two.\n"
            ),
        )
        candidates, meta = lla.generate_candidates(str(target), "")
        heading_hits = [c for c in candidates if c["signal"] == "heading-duplicate"]
        assert len(heading_hits) == 2
        assert meta["heading_duplicate_count"] == 2


class TestNoCandidatesCase:
    def test_unrelated_text_and_no_duplicate_headings_yields_empty(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            "# Alpha Topic\n\nCompletely unrelated body content here.\n",
        )
        result = lla.brief(str(target), "zebra giraffe elephant unrelated fauna words")
        assert result.decision_object["gates"]["candidates"] == []
        assert result.decision_object["next_move"] == "Proceed; no adjacent passages were surfaced."


class TestNonexistentTargetPath:
    def test_missing_file_returns_gracefully_not_an_exception(self, tmp_path: Path) -> None:
        missing = tmp_path / "does" / "not" / "exist.md"
        candidates, meta = lla.generate_candidates(str(missing), "some incoming text")
        assert candidates == []
        assert meta["target_exists"] is False

    def test_missing_file_brief_still_produces_a_valid_envelope(self, tmp_path: Path) -> None:
        missing = tmp_path / "nope.md"
        result = lla.brief(str(missing), "some incoming text")
        assert result.exit_code == lla.EXIT_OK
        assert result.decision_object["gates"]["candidates"] == []
        assert result.decision_object["gates"]["target_exists"] is False


_VERDICT_SHAPED_KEYS = {
    "contradicts",
    "is_duplicate",
    "is_contradiction",
    "verdict",
    "severity",
    "should_fix",
    "disposition",
    "recommendation",
}

_ALLOWED_CANDIDATE_KEYS = {
    "line",
    "excerpt",
    "signal",
    "shared_ngrams",
    "matched_line",
    "matched_excerpt",
    "heading_jaccard",
}


class TestGeneratorNeverAdjudicates:
    def test_no_directives_and_no_judgment_points_ever(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            "# Scoped Safety Commits\n\nEvery session must scope its commits to the paths it touched.\n",
        )
        incoming = "every session must scope its commits to the paths it touched"
        result = lla.brief(str(target), incoming)
        assert result.decision_object["directives"] == []
        assert result.decision_object["judgment_points"] == []

    def test_no_candidate_record_carries_a_verdict_shaped_field(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            (
                "# Scoped Safety Commits\n\nEvery session must scope its commits to the paths it touched.\n\n"
                "## Doing Scoped Safety Commits\n\nBody.\n"
            ),
        )
        incoming = "every session must scope its commits to the paths it touched, no exceptions"
        candidates, _ = lla.generate_candidates(str(target), incoming)
        assert candidates, "expected at least one candidate for this fixture"
        for candidate in candidates:
            assert set(candidate.keys()).isdisjoint(_VERDICT_SHAPED_KEYS)
            assert set(candidate.keys()) <= _ALLOWED_CANDIDATE_KEYS, (
                f"candidate carries an unexpected key not in the allowlist: "
                f"{set(candidate.keys()) - _ALLOWED_CANDIDATE_KEYS}"
            )
            assert "line" in candidate
            assert "excerpt" in candidate

    def test_envelope_contains_no_verdict_shaped_key_anywhere_in_gates(self, tmp_path: Path) -> None:
        target = _write(
            tmp_path / "wiki.md",
            "# Scoped Safety Commits\n\nEvery session must scope its commits to the paths it touched.\n",
        )
        result = lla.brief(str(target), "every session must scope its commits to the paths it touched")
        gates = result.decision_object["gates"]
        assert set(gates.keys()).isdisjoint(_VERDICT_SHAPED_KEYS)


class TestCliSmoke:

    def test_cli_prints_a_valid_decision_object(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        target = _write(tmp_path / "wiki.md", "# Heading\n\nSome body text.\n")
        exit_code = lla.main([str(target), "unrelated text"])
        assert exit_code == lla.EXIT_OK
        decision = json.loads(capsys.readouterr().out)
        assert decision["directives"] == []

    def test_cli_usage_error_on_no_args(self) -> None:
        exit_code = lla.main([])
        assert exit_code == lla.EXIT_USAGE

    def test_cli_text_file_flag(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        target = _write(tmp_path / "wiki.md", "# Heading\n\nSome body text.\n")
        text_file = _write(tmp_path / "incoming.txt", "some incoming text")
        exit_code = lla.main([str(target), "--text-file", str(text_file)])
        assert exit_code == lla.EXIT_OK
        decision = json.loads(capsys.readouterr().out)
        assert decision["preflight"]["incoming_text_length"] == len("some incoming text")


class TestIndexedHeadings:
    @staticmethod
    def _assert_parity(lines: list[str]) -> list[dict]:
        got = lla._heading_duplicate_candidates(lines)
        assert got == lla._heading_duplicate_candidates_scalar(lines)
        return got

    def test_indexed_headings_dense_shared_tokens(self) -> None:
        lines = [
            "# Alpha beta gamma",
            "## Alpha beta gamma delta",
            "## Beta gamma delta",
            "### alpha beta gamma",
            "## Unrelated thing",
        ]
        got = self._assert_parity(lines)
        assert got

    def test_indexed_headings_repeated_and_generic(self) -> None:
        lines = ["# Overview", "## Overview", "## Notes", "## The", "## Overview of caching", "## Caching overview"]
        got = self._assert_parity(lines)
        assert all(c["line"] not in (1, 2, 3, 4) for c in got)
        assert {c["line"] for c in got} == {5, 6}

    def test_indexed_headings_stable_ties(self) -> None:
        lines = ["# one two three", "## one two four", "## one two five", "## one two three"]
        got = self._assert_parity(lines)
        first = next(c for c in got if c["line"] == 1)
        assert first["matched_line"] == 4
        tie = ["# a b c d", "## a b c e", "## a b c f"]
        got = self._assert_parity(tie)
        by_line = {c["line"]: c for c in got}
        assert by_line[1]["matched_line"] == 2

    def test_indexed_headings_none_flagged(self) -> None:
        assert self._assert_parity(["# alpha", "", "text", "## beta"]) == []
        assert self._assert_parity([]) == []

    def test_indexed_headings_seeded_controls(self) -> None:
        rng = random.Random(20261211)
        vocab = ["alpha", "beta", "Gamma", "delta", "overview", "notes", "the", "x.y", "ünï"]
        for _ in range(200):
            lines = []
            for _ in range(rng.randint(0, 30)):
                if rng.random() < 0.7:
                    lines.append("#" * rng.randint(1, 6) + " " + " ".join(rng.choice(vocab) for _ in range(rng.randint(1, 5))))
                else:
                    lines.append("plain text")
            self._assert_parity(lines)

    def test_indexed_headings_end_to_end_decision(self, tmp_path: Path) -> None:
        body = "\n".join(["# Commit scoping rules", "text", "## Commit scoping rules", "## Other"])
        target = _write(tmp_path / "wiki.md", body)
        candidates, meta = lla.generate_candidates(str(target), "")
        assert meta["heading_duplicate_count"] == 2
        assert [c["line"] for c in candidates] == [1, 3]


class TestIndexedWindows:
    @staticmethod
    def _assert_parity(lines: list[str], incoming: str) -> None:
        grams = lla._ngrams(lla._tokenize(incoming), lla._PHRASE_NGRAM_SIZE)
        assert lla._window_hits(lines, grams) == lla._window_hits_scalar(lines, grams)

    def test_indexed_windows_cross_line_match(self) -> None:
        lines = ["alpha beta gamma", "delta epsilon zeta", "", "eta theta"]
        self._assert_parity(lines, "gamma delta epsilon zeta eta")
        self._assert_parity(lines, "beta gamma delta epsilon zeta")
        grams = lla._ngrams(lla._tokenize("beta gamma delta epsilon zeta"), 5)
        assert lla._window_hits(lines, grams) == {1: 1}

    def test_indexed_windows_blanks_punctuation_unicode(self) -> None:
        lines = ["", "  ", "Ünï-code, Straße! ΣΑΣ", "", "x.y.z one two", "", "", "three four five"]
        for incoming in (
            "ünï code straße σας x y",
            "straße σας x y z",
            "y z one two three four five",
            "",
        ):
            self._assert_parity(lines, incoming)

    def test_indexed_windows_repeated_phrase_counts_distinct(self) -> None:
        phrase = "one two three four five"
        lines = [phrase, phrase, phrase, "tail"]
        incoming = phrase + " six seven eight nine ten"
        grams = lla._ngrams(lla._tokenize(incoming), 5)
        hits = lla._window_hits(lines, grams)
        assert hits == lla._window_hits_scalar(lines, grams)
        assert hits[1] == 1

    def test_indexed_windows_long_dense_seeded(self) -> None:
        rng = random.Random(20261210)
        vocab = ["a", "b", "c", "d", "Ee", "f.", "g,", "h"]
        for _ in range(120):
            lines = [
                " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 12)))
                for _ in range(rng.randint(1, 40))
            ]
            incoming = " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 30)))
            self._assert_parity(lines, incoming)

    def test_indexed_windows_candidates_unchanged_end_to_end(self, tmp_path: Path) -> None:
        body = "\n".join(["# T", "", "every session must scope its commits to the paths", "it touched today"] * 3)
        target = _write(tmp_path / "wiki.md", body)
        incoming = "every session must scope its commits to the paths it touched today"
        candidates, _ = lla.generate_candidates(str(target), incoming)
        grams = lla._ngrams(lla._tokenize(incoming), 5)
        lines = body.splitlines()
        assert lla._window_hits(lines, grams) == lla._window_hits_scalar(lines, grams)
        assert any(c["signal"] == "phrase-overlap" for c in candidates)

    def test_indexed_windows_fan_out_input_shape_parity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """external-constraint: fan-out-dispatch calls generate_candidates(cwd-relative path, row text, repo_root=None)
        and keeps only {line, excerpt}; the indexed route must project identically to the oracle."""
        phrase = "every session must scope its commits to the paths it touched"
        body = "\n".join(
            ["# Commit scoping rules", "", phrase, "second line of the rule", "", "## Commit scoping rules"]
            + ["filler line"] * 4
            + [phrase.upper(), "ünï straße tail"]
        )
        _write(tmp_path / "wiki.md", body + "\r\n")
        monkeypatch.chdir(tmp_path)
        incoming = f"Row: add guidance. {phrase}, second line of the rule!"

        def project(candidates: list[dict]) -> list[dict]:
            return [{"line": c["line"], "excerpt": c["excerpt"]} for c in candidates]

        indexed, _ = lla.generate_candidates("wiki.md", incoming, repo_root=None)
        assert indexed
        monkeypatch.setattr(lla, "_window_hits", lla._window_hits_scalar)
        monkeypatch.setattr(lla, "_heading_duplicate_candidates", lla._heading_duplicate_candidates_scalar)
        oracle, _ = lla.generate_candidates("wiki.md", incoming, repo_root=None)
        assert project(indexed) == project(oracle)


_PHRASE = "every session must scope its commits to the paths it touched"
_WIKI_BODY = f"# Commit scoping rules\n\n{_PHRASE}\n\n## Commit scoping rules\nfiller\n"


def _spec(path: Path, rows: list) -> str:
    _write(path, json.dumps(rows))
    return str(path)


def _run_batch(spec: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = batch.main([spec])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


class TestBatchDoor:
    def test_rows_match_the_single_topic_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", f"Row: {_PHRASE}, always.")
        monkeypatch.chdir(tmp_path)
        spec = _spec(
            tmp_path / "spec.json",
            [
                {"topic_key": "t1", "wiki_path": "wiki.md", "text_file": "text.txt"},
                {"topic_key": "t2", "wiki_path": "absent.md", "text_file": "no-such-text.txt"},
            ],
        )
        code, out, err = _run_batch(spec, capsys)
        assert (code, err) == (0, "")
        rows = json.loads(out)
        candidates, _ = lla.generate_candidates("wiki.md", f"Row: {_PHRASE}, always.")
        assert candidates
        assert rows["t1"] == {
            "wiki_path": "wiki.md",
            "status": "ok",
            "candidate_restatements": [{"line": c["line"], "excerpt": c["excerpt"]} for c in candidates],
        }
        assert rows["t2"] == {"wiki_path": "absent.md", "status": "ok", "candidate_restatements": []}
        assert lla.main(["wiki.md", "--text-file", "text.txt"]) == 0

    def test_validation_precedes_every_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", "x")
        monkeypatch.chdir(tmp_path)

        def boom(*_a: object, **_k: object) -> str:
            raise AssertionError("a topic file was read before the spec validated")

        monkeypatch.setattr(batch, "_read_bounded", boom)
        good = {"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"}
        bad_specs = [
            "not json",
            json.dumps({"topic_key": "a"}),
            json.dumps([good, {**good, "text_file": None}]),
            json.dumps([good, {**good, "topic_key": 3}]),
            json.dumps([good, "row"]),
            json.dumps([good] * (batch.MAX_ROWS + 1)),
        ]
        for text in bad_specs:
            spec = _write(tmp_path / "spec.json", text)
            code, out, err = _run_batch(str(spec), capsys)
            assert (code, out) == (2, "")
            assert err

    def test_oversize_and_missing_spec_are_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(batch, "MAX_SPEC_BYTES", 10)
        spec = _write(tmp_path / "spec.json", json.dumps([{"topic_key": "a"}]))
        assert _run_batch(str(spec), capsys)[:2] == (2, "")
        assert _run_batch(str(tmp_path / "missing.json"), capsys)[:2] == (2, "")
        assert batch.main([]) == 2
        assert batch.main(["a", "b"]) == 2

    def test_topic_failure_is_isolated_and_sets_exit_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", _PHRASE)
        monkeypatch.chdir(tmp_path)
        spec = _spec(
            tmp_path / "spec.json",
            [
                {"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"},
                {"topic_key": "b", "wiki_path": "wiki.md", "text_file": "unavailable.txt"},
                {"topic_key": "c", "wiki_path": "absent.md", "text_file": "unavailable.txt"},
                {"topic_key": "d", "wiki_path": "wiki.md", "text_file": "text.txt"},
            ],
        )
        code, out, _ = _run_batch(spec, capsys)
        rows = json.loads(out)
        assert code == 1
        assert rows["b"]["status"] == "error" and "unavailable.txt" in rows["b"]["error"]
        assert "candidate_restatements" not in rows["b"]
        assert rows["a"] == rows["d"] and rows["a"]["candidate_restatements"]
        assert rows["c"]["status"] == "ok"

    def test_duplicate_key_last_result_decides_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", _PHRASE)
        monkeypatch.chdir(tmp_path)
        failing = {"topic_key": "k", "wiki_path": "wiki.md", "text_file": "unavailable.txt"}
        passing = {"topic_key": "k", "wiki_path": "wiki.md", "text_file": "text.txt"}
        code, out, _ = _run_batch(_spec(tmp_path / "s1.json", [failing, passing]), capsys)
        assert code == 0 and json.loads(out)["k"]["status"] == "ok"
        code, out, _ = _run_batch(_spec(tmp_path / "s2.json", [passing, failing]), capsys)
        assert code == 1 and json.loads(out)["k"]["status"] == "error"

    def test_encoding_and_wiki_spelling_are_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wiki = tmp_path / "sub" / "wiki.md"
        _write(wiki, _WIKI_BODY + "ünï straße\n")
        (tmp_path / "text.txt").write_bytes(f"{_PHRASE}\xff\xfe".encode("latin-1"))
        monkeypatch.chdir(tmp_path)
        spelling = "./sub/../sub/wiki.md"
        spec = _spec(tmp_path / "spec.json", [{"topic_key": "u", "wiki_path": spelling, "text_file": "text.txt"}])
        code, out, _ = _run_batch(spec, capsys)
        row = json.loads(out)["u"]
        assert code == 0 and row["wiki_path"] == spelling and row["candidate_restatements"]
        incoming = (tmp_path / "text.txt").read_text(encoding="utf-8", errors="replace")
        oracle, _ = lla.generate_candidates("sub/wiki.md", incoming)
        assert [c["line"] for c in row["candidate_restatements"]] == [c["line"] for c in oracle]

    def test_existing_non_file_target_is_ok_and_reads_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "adir").mkdir()
        _write(tmp_path / "text.txt", "x")
        monkeypatch.chdir(tmp_path)
        spec = _spec(
            tmp_path / "spec.json",
            [
                {"topic_key": "dir", "wiki_path": "adir", "text_file": "text.txt"},
                {"topic_key": "dir-bad", "wiki_path": "adir", "text_file": "unavailable.txt"},
            ],
        )
        code, out, _ = _run_batch(spec, capsys)
        rows = json.loads(out)
        assert rows["dir"] == {"wiki_path": "adir", "status": "ok", "candidate_restatements": []}
        assert rows["dir-bad"]["status"] == "error" and code == 1

    def test_relative_paths_resolve_from_the_caller_cwd_not_the_spec_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        caller, spec_dir, server = tmp_path / "caller", tmp_path / "spec", tmp_path / "server"
        _write(caller / "wiki.md", _WIKI_BODY)
        _write(caller / "text.txt", _PHRASE)
        _write(spec_dir / "wiki.md", "# Decoy\n")
        _write(spec_dir / "text.txt", "decoy")
        _write(server / "wiki.md", "# Decoy\n")
        spec = _spec(
            spec_dir / "spec.json",
            [{"topic_key": "c", "wiki_path": "wiki.md", "text_file": "text.txt"}],
        )
        monkeypatch.chdir(server)
        outcome = batch.reconcile_batch(spec, cwd=str(caller))
        assert outcome.exit_code == 0 and outcome.rows is not None
        assert outcome.rows["c"]["candidate_restatements"]
        monkeypatch.chdir(caller)
        code, out, _ = _run_batch(spec, capsys)
        assert code == 0 and json.loads(out)["c"]["candidate_restatements"]

    def test_file_and_aggregate_bounds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "big.txt", "a" * 400)
        _write(tmp_path / "text.txt", "a" * 8)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(batch, "MAX_FILE_BYTES", 200)
        rows = [
            {"topic_key": "big", "wiki_path": "wiki.md", "text_file": "big.txt"},
            {"topic_key": "ok", "wiki_path": "wiki.md", "text_file": "text.txt"},
        ]
        code, out, _ = _run_batch(_spec(tmp_path / "s.json", rows), capsys)
        parsed = json.loads(out)
        assert code == 1 and parsed["big"]["status"] == "error" and parsed["ok"]["status"] == "ok"
        monkeypatch.setattr(batch, "MAX_AGGREGATE_BYTES", 250)
        code, out, err = _run_batch(_spec(tmp_path / "s.json", rows), capsys)
        assert (code, out) == (2, "") and "aggregate" in err

    def test_read_never_exceeds_the_bound_when_a_file_grows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(batch, "MAX_FILE_BYTES", 16)
        growing = _write(tmp_path / "grow.txt", "z" * 4096)
        budget = batch._Budget(1 << 20, float("inf"))
        with pytest.raises(batch._FileTooLarge):
            batch._read_bounded(growing, budget)
        assert budget.remaining == (1 << 20) - 16

    def test_response_and_deadline_bounds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", _PHRASE)
        monkeypatch.chdir(tmp_path)
        spec = _spec(
            tmp_path / "s.json", [{"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"}]
        )
        monkeypatch.setattr(batch, "MAX_RESPONSE_BYTES", 10)
        assert _run_batch(spec, capsys)[:2] == (2, "")
        monkeypatch.setattr(batch, "MAX_RESPONSE_BYTES", 1 << 20)
        monkeypatch.setattr(batch, "DEADLINE_SECONDS", -1.0)
        code, out, err = _run_batch(spec, capsys)
        assert (code, out) == (2, "") and "deadline" in err

    def test_candidate_order_matches_the_single_topic_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        body = "\n".join(["# Commit scoping rules", "", _PHRASE, ""] + ["pad"] * 8 + ["## Commit scoping rules", _PHRASE])
        _write(tmp_path / "wiki.md", body)
        _write(tmp_path / "text.txt", _PHRASE)
        monkeypatch.chdir(tmp_path)
        spec = _spec(
            tmp_path / "s.json", [{"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"}]
        )
        _, out, _ = _run_batch(spec, capsys)
        got = json.loads(out)["a"]["candidate_restatements"]
        oracle, _meta = lla.generate_candidates("wiki.md", _PHRASE)
        assert [c["line"] for c in got] == [c["line"] for c in oracle]
        assert [c["line"] for c in got] == sorted(c["line"] for c in got)
        assert len(got) >= 2


class TestBatchDoorNegativeArms:
    def test_native_negative_arms_malformed_null_text_file_reconciles_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", _PHRASE)
        monkeypatch.chdir(tmp_path)
        calls: list[str] = []
        monkeypatch.setattr(batch, "candidates_for_text", lambda *a, **k: calls.append("c") or ([], {}))
        monkeypatch.setattr(batch, "_read_bounded", lambda *a, **k: calls.append("r") or "")
        good = {"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"}
        spec = _spec(tmp_path / "spec.json", [good, {**good, "topic_key": "b", "text_file": None}])
        code, out, err = _run_batch(spec, capsys)
        assert (code, out) == (2, "")
        assert "string text_file" in err
        assert calls == []

    def test_native_negative_arms_isolated_error_keeps_four_rows_and_no_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(tmp_path / "wiki.md", _WIKI_BODY)
        _write(tmp_path / "text.txt", f"Row: {_PHRASE}, always.")
        monkeypatch.chdir(tmp_path)
        scalar_calls: list[object] = []
        monkeypatch.setattr(lla, "main", lambda *a, **k: scalar_calls.append(a) or 0)
        missing = "unavailable-input"
        rows = [
            {"topic_key": "first", "wiki_path": "wiki.md", "text_file": "text.txt"},
            {"topic_key": "broken", "wiki_path": "wiki.md", "text_file": missing},
            {"topic_key": "absent-wiki", "wiki_path": "absent.md", "text_file": missing},
            {"topic_key": "last", "wiki_path": "wiki.md", "text_file": "text.txt"},
        ]
        code, out, err = _run_batch(_spec(tmp_path / "spec.json", rows), capsys)
        assert (code, err) == (1, "")
        parsed = json.loads(out)
        assert list(parsed) == ["first", "broken", "absent-wiki", "last"]
        assert scalar_calls == []
        assert parsed["first"] == parsed["last"] and parsed["first"]["candidate_restatements"]
        assert parsed["absent-wiki"] == {"wiki_path": "absent.md", "status": "ok", "candidate_restatements": []}
        broken = parsed["broken"]
        assert set(broken) == {"wiki_path", "status", "error"}
        assert broken["status"] == "error" and broken["wiki_path"] == "wiki.md"
        with pytest.raises(OSError) as raised:
            (tmp_path / missing).read_text(encoding="utf-8")
        expected = f"learn-lessons-reconcile-candidates: could not read --text-file {missing!r}: {raised.value}"
        assert broken["error"] == expected


class TestBatchDoorInstalled:
    _BIN = Path(__file__).resolve().parents[1] / "coordinator" / "bin"
    _NAME = "learn-lessons-reconcile-candidates-batch"

    def test_registered_on_both_warm_keys_and_in_the_inventory(self) -> None:
        root = Path(__file__).resolve().parents[1]
        allowlist = json.loads((root / "coordinator_core/ops/warm_entrypoint_allowlist.json").read_text(encoding="utf-8"))
        inventory = json.loads((root / "docs/install/bin-inventory.json").read_text(encoding="utf-8"))
        assert self._NAME in allowlist["entrypoints"]
        assert self._NAME in allowlist["door_eligible_entrypoints"]
        assert self._NAME in inventory["entries"]
        assert "learn-lessons-reconcile-candidates" in allowlist["entrypoints"]

    def test_warm_classifier_serves_the_door(self) -> None:
        from coordinator_core.warm import serve_classifier

        verdict = serve_classifier.classify_entrypoint(self._NAME, self._BIN)
        assert verdict.servable, verdict

    def test_windows_launchers_exist_beside_the_door(self) -> None:
        for suffix in (".py", ".cmd", ".ps1"):
            assert (self._BIN / f"{self._NAME}{suffix}").is_file()

    def test_door_trampoline_delegates_and_maps_transport_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import importlib.util

        door_spec = importlib.util.spec_from_file_location("batch_door", self._BIN / f"{self._NAME}.py")
        assert door_spec is not None and door_spec.loader is not None
        door = importlib.util.module_from_spec(door_spec)
        door_spec.loader.exec_module(door)
        monkeypatch.setattr(door, "_import_module", lambda: batch)

        caller = tmp_path / "caller"
        _write(caller / "wiki.md", _WIKI_BODY)
        _write(caller / "text.txt", _PHRASE)
        spec = _spec(
            tmp_path / "spec.json",
            [
                {"topic_key": "a", "wiki_path": "wiki.md", "text_file": "text.txt"},
                {"topic_key": "b", "wiki_path": "wiki.md", "text_file": "unavailable.txt"},
            ],
        )
        monkeypatch.chdir(caller)
        assert door.main([spec]) == 1
        rows = json.loads(capsys.readouterr().out)
        assert rows["a"]["candidate_restatements"] and rows["b"]["status"] == "error"
        assert door.main([str(tmp_path / "missing.json")]) == 2
        assert capsys.readouterr().out == ""

        def unresolved() -> object:
            raise RuntimeError("no engine")

        monkeypatch.setattr(door, "_import_module", unresolved)
        assert door.main([spec]) == 3
        assert capsys.readouterr().out == ""
