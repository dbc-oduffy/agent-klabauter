from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_MODULE_PATH = os.path.join(_THIS_DIR, "check-doctrine-citations.py")

_spec = importlib.util.spec_from_file_location("check_doctrine_citations", _MODULE_PATH)
_module = importlib.util.module_from_spec(_spec)
sys.modules["check_doctrine_citations"] = _module
_spec.loader.exec_module(_module)

DOE_VS_AGENT_KLABAUTER_COLLISIONS = [
    "baton-lifecycle.md",
    "cockpit-contract.md",
    "code-review.md",
    "cross-repo.md",
    "guard-messaging.md",
    "test-infrastructure.md",
    "write-confinement.md",
]
DOE_VS_AGENT_KLABAUTER_PLANS_COLLISION = "INDEX.md"
INTRA_DOE_COLLISIONS = ["DIRECTORY_GUIDE.md", "doctor-proportionality.md"]


def _write(path: str, content: str = "placeholder\n") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


class FixtureCorpus:

    def __init__(self, tmp: str):
        self.tmp = tmp
        self.content_root = os.path.join(tmp, "content_root")
        self.doe_coordinator = os.path.join(tmp, "doe_coordinator")
        self.engine_repo = os.path.join(tmp, "agent-klabauter")
        self.corpus = os.path.join(tmp, "corpus")
        os.makedirs(self.corpus, exist_ok=True)

        for name in DOE_VS_AGENT_KLABAUTER_COLLISIONS:
            _write(os.path.join(self.content_root, "docs", "wiki", name))
            _write(os.path.join(self.engine_repo, "docs", "wiki", name))

        _write(os.path.join(self.content_root, "docs", "plans", DOE_VS_AGENT_KLABAUTER_PLANS_COLLISION))
        _write(os.path.join(self.engine_repo, "docs", "plans", DOE_VS_AGENT_KLABAUTER_PLANS_COLLISION))

        for name in INTRA_DOE_COLLISIONS:
            _write(os.path.join(self.content_root, "docs", "wiki", name))
            _write(os.path.join(self.doe_coordinator, "docs", "wiki", name))

        _write(os.path.join(self.doe_coordinator, "docs", "wiki", "only-in-coordinator.md"))
        _write(os.path.join(self.engine_repo, "docs", "wiki", "only-in-agent-klabauter.md"))

    @property
    def tree_roots(self) -> dict[str, str]:
        return {
            "content_root": self.content_root,
            "doe_coordinator": self.doe_coordinator,
            "agent-klabauter": self.engine_repo,
        }

    def write_corpus_file(self, name: str, content: str) -> str:
        path = os.path.join(self.corpus, name)
        _write(path, content)
        return path


class ResolvableCitationTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_uniquely_resolvable_bare_citation_is_still_flagged_unanchored(self):
        self.fixture.write_corpus_file(
            "doc.md", "See docs/wiki/only-in-agent-klabauter.md for detail.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("only-in-agent-klabauter.md", findings[0])
        self.assertIn("unanchored", findings[0])

    def test_prefixed_citation_resolves_only_against_its_named_tree(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/docs/wiki/only-in-coordinator.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)

    def test_unresolvable_bare_citation_exits_nonzero_and_names_it_unanchored(self):
        self.fixture.write_corpus_file(
            "doc.md", "See docs/wiki/does-not-exist-anywhere.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(findings), 1)
        self.assertIn("does-not-exist-anywhere.md", findings[0])
        self.assertIn("unanchored", findings[0])

    def test_anchored_citation_missing_everywhere_is_unresolvable(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/docs/wiki/does-not-exist-anywhere.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(findings), 1)
        self.assertIn("does-not-exist-anywhere.md", findings[0])
        self.assertIn("unresolvable", findings[0])

    def test_prefixed_citation_missing_in_its_named_tree_is_unresolvable_never_a_fallback(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/docs/wiki/only-in-agent-klabauter.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1)
        self.assertIn("unresolvable", findings[0])


class AmbiguousCitationTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_each_doe_vs_agent_klabauter_collision_is_reported_unanchored(self):
        for name in DOE_VS_AGENT_KLABAUTER_COLLISIONS:
            with self.subTest(name=name):
                fixture = FixtureCorpus(os.path.join(self._tmpdir.name, "sub-" + name))
                fixture.write_corpus_file("doc.md", f"See docs/wiki/{name} for detail.\n")
                code, findings, excluded, unresolved = _module.run(
                    [fixture.corpus], fixture.tree_roots, use_default_trees=False
                )
                self.assertEqual(code, 1, msg=f"{name}: {findings}")
                self.assertEqual(len(findings), 1)
                self.assertIn(name, findings[0])
                self.assertIn("unanchored", findings[0])
                self.assertIn("content_root", findings[0])
                self.assertIn("agent-klabauter", findings[0])

    def test_each_doe_vs_agent_klabauter_collision_anchored_is_still_ambiguous(self):
        for name in DOE_VS_AGENT_KLABAUTER_COLLISIONS:
            with self.subTest(name=name):
                fixture = FixtureCorpus(os.path.join(self._tmpdir.name, "sub-" + name))
                fixture.write_corpus_file("doc.md", f"See /docs/wiki/{name} for detail.\n")
                code, findings, excluded, unresolved = _module.run(
                    [fixture.corpus], fixture.tree_roots, use_default_trees=False
                )
                self.assertEqual(code, 1, msg=f"{name}: {findings}")
                self.assertEqual(len(findings), 1)
                self.assertIn(name, findings[0])
                self.assertIn("ambiguous", findings[0])
                self.assertIn("content_root", findings[0])
                self.assertIn("agent-klabauter", findings[0])

    def test_plans_index_collision_bare_is_reported_unanchored(self):
        self.fixture.write_corpus_file("doc.md", "See docs/plans/INDEX.md.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1)
        self.assertIn("unanchored", findings[0])

    def test_each_intra_doe_collision_is_reported_unanchored(self):
        for name in INTRA_DOE_COLLISIONS:
            with self.subTest(name=name):
                fixture = FixtureCorpus(os.path.join(self._tmpdir.name, "sub-" + name))
                fixture.write_corpus_file("doc.md", f"See docs/wiki/{name}.\n")
                code, findings, excluded, unresolved = _module.run(
                    [fixture.corpus], fixture.tree_roots, use_default_trees=False
                )
                self.assertEqual(code, 1, msg=f"{name}: {findings}")
                self.assertEqual(len(findings), 1)
                self.assertIn(name, findings[0])
                self.assertIn("unanchored", findings[0])
                self.assertIn("content_root", findings[0])
                self.assertIn("doe_coordinator", findings[0])

    def test_silence_on_a_bad_citation_is_a_test_failure(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/cross-repo.md.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertNotEqual(
            (code, findings),
            (0, []),
            msg="lint went silent on a known-ambiguous citation (cross-repo.md)",
        )
        self.assertEqual(code, 1)
        self.assertTrue(findings, msg="exit code was non-zero but no findings were named")


class DuplicateCitationOnOneLineTests(unittest.TestCase):
    """A markdown link whose text and target are the same path
    (`[docs/wiki/x.md](docs/wiki/x.md)`) makes `_CITATION_RE` match the
    same citation site twice on one line -- that must produce exactly one
    finding, not two, per (source_file, line_no, prefix+core_path)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_markdown_self_link_produces_one_finding_not_two(self):
        self.fixture.write_corpus_file(
            "doc.md",
            "See [`docs/wiki/only-in-agent-klabauter.md`](docs/wiki/only-in-agent-klabauter.md) for detail.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1, msg=findings)
        self.assertIn("only-in-agent-klabauter.md", findings[0])
        self.assertIn("unanchored", findings[0])

    def test_two_distinct_citations_on_one_line_still_produce_two_findings(self):
        self.fixture.write_corpus_file(
            "doc.md",
            "See docs/wiki/only-in-agent-klabauter.md and docs/wiki/only-in-coordinator.md.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 2, msg=findings)
        self.assertTrue(any("only-in-agent-klabauter.md" in f for f in findings), msg=findings)
        self.assertTrue(any("only-in-coordinator.md" in f for f in findings), msg=findings)

    def test_duplicated_illustrative_citation_on_one_line_tallies_excluded_once(self):
        self.fixture.write_corpus_file(
            "doc.md",
            "See [docs/plans/*.md](docs/plans/*.md) for the family.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])
        self.assertEqual(excluded, 1)


class CliEntrypointTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_main_returns_nonzero_and_prints_finding_for_ambiguous_citation(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/cross-repo.md.\n")
        tree_args = [f"--tree={name}={path}" for name, path in self.fixture.tree_roots.items()]
        argv = [
            "check-doctrine-citations.py",
            "--corpus",
            self.fixture.corpus,
            "--no-default-trees",
            *tree_args,
        ]
        code = _module.main(argv)
        self.assertEqual(code, 1)


class IllustrativeFormExclusionTests(unittest.TestCase):
    """Matches the census's own definition (state/audits/2026-07-23-doctrine-
    doc-reference-resolution-census.md): a glob metacharacter, a `{...}`
    template slot, a literal `YYYY-MM-DD-`/`path/to/` segment, or an
    `<...>` angle placeholder is illustrative, not a real citation, and must
    be excluded rather than folded into dangling/unresolvable."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_glob_star_citation_is_excluded_not_reported(self):
        self.fixture.write_corpus_file("doc.md", "See docs/plans/*.md for the family.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])
        self.assertEqual(excluded, 1)

    def test_brace_template_slot_citation_is_excluded_not_reported(self):
        self.fixture.write_corpus_file(
            "doc.md", "See docs/plans/YYYY-MM-DD-{topic-slug}.md for the family.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])
        self.assertEqual(excluded, 1)

    def test_run_stem_template_citation_is_excluded_not_reported(self):
        self.fixture.write_corpus_file(
            "doc.md", "See docs/research/{run-stem}-gap-report.md for the family.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])
        self.assertEqual(excluded, 1)

    def test_illustrative_exclusion_is_reported_in_summary_not_silent(self):
        self.fixture.write_corpus_file("doc.md", "See docs/plans/*.md.\n")
        tree_args = [f"--tree={name}={path}" for name, path in self.fixture.tree_roots.items()]
        argv = [
            "check-doctrine-citations.py",
            "--corpus",
            self.fixture.corpus,
            "--no-default-trees",
            *tree_args,
        ]
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            code = _module.main(argv)
        self.assertEqual(code, 0)
        self.assertIn("1 illustrative citation(s) excluded", buf.getvalue())

    def test_genuine_citation_alongside_illustrative_ones_still_resolves_correctly(self):
        self.fixture.write_corpus_file(
            "research-sweep.md",
            "Template: docs/research/YYYY-MM-DD-{topic-slug}-nlm.md\n"
            "Real: coordinator/docs/wiki/only-in-coordinator.md\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(excluded, 1)


class ConsumerRootModeTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_citation_resolving_only_in_doe_is_reported_dead_from_consumer(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/docs/wiki/only-in-coordinator.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(findings), 1)
        self.assertIn("only-in-coordinator.md", findings[0])
        self.assertIn("dead-from-consumer", findings[0])
        self.assertIn("doe_coordinator", findings[0])

    def test_citation_that_resolves_under_consumer_root_as_written_passes(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/only-in-agent-klabauter.md.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_citation_dead_everywhere_is_not_reported_as_dead_from_consumer(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/docs/wiki/does-not-exist-anywhere.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_illustrative_forms_are_excluded_in_consumer_mode_too(self):
        self.fixture.write_corpus_file("doc.md", "See docs/plans/*.md.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(excluded, 1)

    def test_anchored_plugin_root_citation_is_never_dead_from_consumer(self):
        # ${CLAUDE_PLUGIN_ROOT}/ is harness-expanded, cwd-independent by
        # construction -- the consumer-cwd question this mode asks does not
        # apply to it, even though its target exists only in a DoE tree and
        # is absent under consumer_root (self.fixture.engine_repo) verbatim.
        self.fixture.write_corpus_file(
            "doc.md", "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/only-in-coordinator.md.\n"
        )
        tree_roots = dict(self.fixture.tree_roots)
        tree_roots["plugin_root"] = self.fixture.doe_coordinator
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_unanchored_citation_alongside_anchored_one_is_still_reported(self):
        self.fixture.write_corpus_file(
            "doc.md",
            "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/only-in-coordinator.md "
            "and coordinator/docs/wiki/only-in-coordinator.md.\n",
        )
        tree_roots = dict(self.fixture.tree_roots)
        tree_roots["plugin_root"] = self.fixture.doe_coordinator
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("coordinator/docs/wiki/only-in-coordinator.md", findings[0])
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", findings[0])


class DefaultTreeResolutionFailureTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)
        self._orig_resolver = _module._resolve_repo_path_shortname
        self.addCleanup(setattr, _module, "_resolve_repo_path_shortname", self._orig_resolver)

    def _fail_every_shortname(self, shortname):
        return "", f"resolve-repo-path.py exited 1: unregistered shortname '{shortname}'"

    def test_failed_default_tree_forces_nonzero_even_with_zero_citations(self):
        _module._resolve_repo_path_shortname = self._fail_every_shortname
        self.fixture.write_corpus_file("doc.md", "No citations here.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], {}, use_default_trees=True
        )
        self.assertEqual(code, 1)
        self.assertGreaterEqual(unresolved, 1)
        self.assertTrue(any("unresolved" in line for line in findings), msg=findings)

    def test_failed_default_tree_names_the_tree_and_surfaces_the_reason(self):
        _module._resolve_repo_path_shortname = self._fail_every_shortname
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], {}, use_default_trees=True
        )
        self.assertTrue(any("content_root" in line for line in findings), msg=findings)
        self.assertTrue(any("unregistered shortname" in line for line in findings), msg=findings)

    def test_tree_override_fills_the_gap_and_suppresses_the_failure(self):
        _module._resolve_repo_path_shortname = self._fail_every_shortname
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            {
                "content_root": self.fixture.content_root,
                "doe_coordinator": self.fixture.doe_coordinator,
                "plugin_root": self.fixture.doe_coordinator,
            },
            use_default_trees=True,
        )
        self.assertEqual(unresolved, 0, msg=findings)

    def test_healthy_default_resolution_reports_zero_unresolved(self):
        _module._resolve_repo_path_shortname = lambda shortname: (self.fixture.content_root, "")
        self.fixture.write_corpus_file("doc.md", "No citations here.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], {}, use_default_trees=True
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(unresolved, 0)


class ConfigErrorTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_no_default_trees_with_no_tree_override_exits_2(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/only-in-agent-klabauter.md.\n")
        argv = [
            "check-doctrine-citations.py",
            "--corpus",
            self.fixture.corpus,
            "--no-default-trees",
        ]
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            code = _module.main(argv)
        self.assertEqual(code, 2)
        self.assertNotIn("citation(s) failed to resolve unambiguously", buf.getvalue())

    def test_no_default_trees_with_a_tree_override_does_not_hit_the_config_error(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/only-in-agent-klabauter.md.\n")
        argv = [
            "check-doctrine-citations.py",
            "--corpus",
            self.fixture.corpus,
            "--no-default-trees",
            f"--tree=agent-klabauter={self.fixture.engine_repo}",
        ]
        code = _module.main(argv)
        self.assertNotEqual(code, 2)


class ConsumerModeDotDotTraversalTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(os.path.join(self._tmpdir.name, "fixture"))

    def test_dotdot_citation_does_not_silently_pass_via_traversal_outside_consumer_root(self):
        decoy_root = os.path.dirname(os.path.dirname(self.fixture.engine_repo))
        _write(os.path.join(decoy_root, "docs", "wiki", "only-in-coordinator.md"))
        self.fixture.write_corpus_file(
            "doc.md", "See ../../docs/wiki/only-in-coordinator.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("only-in-coordinator.md", findings[0])
        self.assertIn("dead-from-consumer", findings[0])

    def test_dotdot_citation_that_genuinely_only_lives_in_doe_is_still_reported(self):
        self.fixture.write_corpus_file(
            "doc.md", "See ../../docs/wiki/only-in-coordinator.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus],
            self.fixture.tree_roots,
            use_default_trees=False,
            consumer_root=self.fixture.engine_repo,
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertIn("dead-from-consumer", findings[0])


class UnscannableCorpusPathTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_missing_corpus_dir_exits_2_and_names_the_path(self):
        missing = os.path.join(self._tmpdir.name, "does-not-exist-corpus")
        code, findings, excluded, unresolved = _module.run(
            [missing], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 2)
        self.assertTrue(
            any("does not exist" in line and repr(missing) in line for line in findings),
            msg=findings,
        )

    def test_corpus_path_naming_a_file_exits_2(self):
        file_path = os.path.join(self._tmpdir.name, "not-a-directory.md")
        _write(file_path)
        code, findings, excluded, unresolved = _module.run(
            [file_path], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 2)
        self.assertTrue(
            any(
                "is a file, not a directory" in line and repr(file_path) in line
                for line in findings
            ),
            msg=findings,
        )

    def test_one_bad_corpus_path_refuses_even_alongside_a_good_one(self):
        missing = os.path.join(self._tmpdir.name, "does-not-exist-corpus")
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/only-in-agent-klabauter.md.\n")
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus, missing], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 2, msg=findings)
        self.assertTrue(any("does not exist" in line for line in findings), msg=findings)
        self.assertEqual(excluded, 0, msg="a partial scan must not report a result")


class PluginRootAnchorTests(unittest.TestCase):
    """${CLAUDE_PLUGIN_ROOT}/ is a first-class anchor, resolved against a
    dedicated `plugin_root` tree -- never mis-parsed as a leading-slash-
    absolute citation, and never assumed to equal the repo root."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_anchored_plugin_root_citation_passes(self):
        self.fixture.write_corpus_file(
            "doc.md", "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/only-in-coordinator.md.\n"
        )
        tree_roots = dict(self.fixture.tree_roots)
        tree_roots["plugin_root"] = self.fixture.doe_coordinator
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_plugin_root_anchor_is_never_reported_as_leading_slash_absolute(self):
        self.fixture.write_corpus_file(
            "doc.md", "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/only-in-coordinator.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("unresolvable", findings[0])
        self.assertNotIn("ambiguous", findings[0])
        self.assertIn("only-in-coordinator.md", findings[0])

    def test_plugin_root_need_not_equal_repo_root(self):
        install_dir = os.path.join(self._tmpdir.name, "some-marketplace-install", "plugin")
        os.makedirs(os.path.join(install_dir, "docs", "wiki"), exist_ok=True)
        with open(os.path.join(install_dir, "docs", "wiki", "installed-only.md"), "w", encoding="utf-8") as fh:
            fh.write("placeholder\n")
        self.fixture.write_corpus_file(
            "doc.md", "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/installed-only.md.\n"
        )
        tree_roots = dict(self.fixture.tree_roots)
        tree_roots["plugin_root"] = install_dir
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertNotEqual(install_dir, self.fixture.tmp)

    def test_cli_plugin_root_flag_resolves_the_anchor(self):
        self.fixture.write_corpus_file(
            "doc.md", "See ${CLAUDE_PLUGIN_ROOT}/docs/wiki/only-in-coordinator.md.\n"
        )
        tree_args = [
            f"--tree={name}={path}"
            for name, path in self.fixture.tree_roots.items()
        ]
        argv = [
            "check-doctrine-citations.py",
            "--corpus",
            self.fixture.corpus,
            "--no-default-trees",
            *tree_args,
            f"--plugin-root={self.fixture.doe_coordinator}",
        ]
        code = _module.main(argv)
        self.assertEqual(code, 0)


class TestFixtureTreeExclusionTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_citation_inside_tests_fixtures_is_not_scanned(self):
        self.fixture.write_corpus_file(
            os.path.join("tests", "fixtures", "expected-manifest.md"),
            "See docs/wiki/does-not-exist-anywhere.md.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])
        self.assertEqual(excluded, 0)

    def test_citation_inside_tests_but_not_fixtures_is_still_scanned(self):
        self.fixture.write_corpus_file(
            os.path.join("tests", "some_test_doc.md"),
            "See docs/wiki/does-not-exist-anywhere.md.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)

    def test_nested_path_under_tests_fixtures_is_not_scanned(self):
        self.fixture.write_corpus_file(
            os.path.join("tests", "fixtures", "lesson-triage", "expected-manifest.md"),
            "See docs/wiki/does-not-exist-anywhere.md.\n",
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])


class TemplateCorpusWideningTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)

    def test_dot_template_file_is_scanned(self):
        self.fixture.write_corpus_file(
            "README.md.template", "See docs/wiki/does-not-exist-anywhere.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("does-not-exist-anywhere.md", findings[0])

    def test_non_template_non_md_file_is_still_ignored(self):
        self.fixture.write_corpus_file(
            "notes.txt", "See docs/wiki/does-not-exist-anywhere.md.\n"
        )
        code, findings, excluded, unresolved = _module.run(
            [self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False
        )
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])


class RepoRelativeNonDocsCitationTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)
        _write(os.path.join(self.fixture.doe_coordinator, "snippets", "resolve-coordinator-bin.md"))
        _write(os.path.join(self.fixture.doe_coordinator, "pipelines", "bug-sweep", "chunk.md"))
        _write(os.path.join(self.fixture.doe_coordinator, "templates", "onboarding.md"))

    def _run(self):
        return _module.run([self.fixture.corpus], self.fixture.tree_roots, use_default_trees=False)

    def test_bare_snippets_citation_is_reported_unanchored(self):
        self.fixture.write_corpus_file("doc.md", "See snippets/resolve-coordinator-bin.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("snippets/resolve-coordinator-bin.md", findings[0])
        self.assertIn("unanchored", findings[0])

    def test_repo_relative_snippets_citation_resolves_against_its_named_tree(self):
        self.fixture.write_corpus_file(
            "doc.md", "See coordinator/snippets/resolve-coordinator-bin.md.\n"
        )
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)

    def test_repo_relative_snippets_citation_missing_in_its_tree_is_unresolvable(self):
        self.fixture.write_corpus_file("doc.md", "See coordinator/snippets/absent.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(len(findings), 1)
        self.assertIn("snippets/absent.md", findings[0])
        self.assertIn("unresolvable", findings[0])

    def test_nested_pipelines_citation_is_matched(self):
        self.fixture.write_corpus_file("doc.md", "See pipelines/bug-sweep/chunk.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("pipelines/bug-sweep/chunk.md", findings[0])

    def test_templates_citation_is_matched(self):
        self.fixture.write_corpus_file("doc.md", "See coordinator/templates/onboarding.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)

    def test_dot_md_followed_by_a_further_extension_is_not_a_citation(self):
        # `templates/<name>.md.tmpl` names a TEMPLATE, not the document --
        # without the extension boundary the core backtracks to `.md` and
        # reports a dead citation to a file nobody wrote (this fired live on
        # coordinator-content-repo's commands/install.md:175 render-template invocation).
        self.fixture.write_corpus_file(
            "doc.md", "render-template coordinator/templates/onboarding.md.tmpl -o out\n"
        )
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_trailing_sentence_punctuation_still_ends_a_citation(self):
        self.fixture.write_corpus_file("doc.md", "See snippets/absent.md, then stop.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 1, msg=findings)
        self.assertEqual(len(findings), 1)
        self.assertIn("snippets/absent.md", findings[0])

    def test_unrelated_top_level_directory_is_not_matched(self):
        self.fixture.write_corpus_file("doc.md", "Edit hooks/scripts/does-not-exist.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)

    def test_word_ending_in_templates_is_not_matched(self):
        self.fixture.write_corpus_file("doc.md", "See ci-templates/foo.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_word_ending_in_pipelines_is_not_matched(self):
        self.fixture.write_corpus_file("doc.md", "See azure-pipelines/foo.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_word_ending_in_snippets_is_not_matched(self):
        self.fixture.write_corpus_file("doc.md", "See custom_snippets/foo.md.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])

    def test_dotless_extension_run_on_is_not_a_citation(self):
        self.fixture.write_corpus_file("doc.md", "See docs/wiki/foo.mdx for details.\n")
        code, findings, excluded, unresolved = self._run()
        self.assertEqual(code, 0, msg=findings)
        self.assertEqual(findings, [])


class InProcessResolveRepoPathTests(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.fixture = FixtureCorpus(self._tmpdir.name)
        self._orig_module = _module._RESOLVE_REPO_PATH_MODULE
        self.addCleanup(setattr, _module, "_RESOLVE_REPO_PATH_MODULE", self._orig_module)

    def test_no_subprocess_module_imported_by_this_file(self):
        with open(_MODULE_PATH, "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("import subprocess", source)

    def test_loads_resolve_repo_path_module_in_process_not_via_subprocess(self):
        _module._RESOLVE_REPO_PATH_MODULE = None
        rrp = _module._load_resolve_repo_path_module()
        self.assertTrue(hasattr(rrp, "_resolve_registry_value"))
        self.assertIs(_module._load_resolve_repo_path_module(), rrp)

    def test_unregistered_shortname_still_fails_loud_via_in_process_call(self):
        _module._RESOLVE_REPO_PATH_MODULE = None
        rrp = _module._load_resolve_repo_path_module()
        rrp._resolve_registry_value = lambda key: ""
        resolved, err = _module._resolve_repo_path_shortname("definitely-unregistered-shortname")
        self.assertEqual(resolved, "")
        self.assertTrue(err, msg="a failed resolution must still name a reason")

    def test_healthy_resolution_returns_path_with_no_error(self):
        _module._RESOLVE_REPO_PATH_MODULE = None
        rrp = _module._load_resolve_repo_path_module()
        rrp._resolve_registry_value = lambda key: self.fixture.content_root
        resolved, err = _module._resolve_repo_path_shortname("coordinator-content-repo")
        self.assertEqual(resolved, self.fixture.content_root)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
